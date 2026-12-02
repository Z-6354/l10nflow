"""Verify a GitHub Actions archive without extracting untrusted paths."""

import hashlib
import re
import stat
import struct
import zipfile

from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings

VERSION = re.compile(r"(0|[1-9][0-9]{0,4})\.(0|[1-9][0-9]{0,4})\.(0|[1-9][0-9]{0,4})")


EOCD = struct.Struct("<4s4H2IH")
CENTRAL_HEADER = struct.Struct("<4s6H3I5H2I")


def _preflight_directory(source, archive_size, expected, max_central_bytes):
    # Actions emits an ordinary, comment-free, single-disk ZIP. This format
    # needs no ZIP64 with our size cap. Bound reads before ZipFile constructs entries.
    invalid = DomainError("BUILD_INVALID", 409, "Actions 归档目录必须是单件标准 ZIP")
    if archive_size < EOCD.size + CENTRAL_HEADER.size:
        raise invalid
    source.seek(archive_size - EOCD.size)
    signature, disk, start_disk, disk_rows, rows, size, offset, comment = EOCD.unpack(
        source.read(EOCD.size)
    )
    if (
        signature != b"PK\x05\x06"
        or (disk, start_disk, disk_rows, rows, comment) != (0, 0, 1, 1, 0)
        or not CENTRAL_HEADER.size <= size <= max_central_bytes
        or offset + size + EOCD.size != archive_size
    ):
        raise invalid
    source.seek(archive_size - EOCD.size - 20)
    if source.read(4) == b"PK\x06\x07":  # Do not let ZipFile override the bounded EOCD with ZIP64.
        raise invalid
    source.seek(offset)
    header = CENTRAL_HEADER.unpack(source.read(CENTRAL_HEADER.size))
    name_length, extra_length, comment_length, member_disk = header[10:14]
    if (
        header[0] != b"PK\x01\x02"
        or member_disk != 0
        or CENTRAL_HEADER.size + name_length + extra_length + comment_length != size
        or source.read(name_length) != expected.encode("ascii")
    ):
        raise invalid


def verify_installer_archive(
    archive, destination, receipt, version, *, guard=lambda: None, settings: Settings | None = None
):
    """Verify the ZIP identity and write only the sole installer to an exclusive path."""
    match = VERSION.fullmatch(version)
    if not match or any(int(v) > 65535 for v in match.groups()):
        raise DomainError("BUILD_INVALID", 409, "Windows 安装包版本无效")
    expected = f"T3-Code-{version}-x64.exe"
    return verify_single_file_archive(
        archive, destination, receipt, expected, guard=guard, settings=settings
    )


def verify_single_file_archive(
    archive, destination, receipt, expected, *, guard, settings: Settings | None = None
):
    settings = settings or Settings()
    if (
        not 0
        < archive.stat().st_size
        == receipt["archive_size"]
        <= settings.github_artifact_max_bytes
    ):
        raise DomainError("ARTIFACT_MISMATCH", 409, "Actions 归档大小不一致")
    archive_hash = hashlib.sha256()
    with archive.open("rb") as source:
        for chunk in iter(lambda: source.read(settings.archive_chunk_bytes), b""):
            guard()
            archive_hash.update(chunk)
        if f"sha256:{archive_hash.hexdigest()}" != receipt["archive_digest"]:
            raise DomainError("ARTIFACT_MISMATCH", 409, "Actions 归档摘要不一致")
        _preflight_directory(
            source, receipt["archive_size"], expected, settings.zip_max_central_bytes
        )
        created = False
        try:
            with zipfile.ZipFile(source) as zipped:
                files = zipped.infolist()
                if len(files) != 1 or files[0].orig_filename != expected:
                    raise DomainError("BUILD_INVALID", 409, "Actions 归档必须仅含锁定版本安装包")
                info = files[0]
                mode = stat.S_IFMT(info.external_attr >> 16)
                if mode not in (0, stat.S_IFREG) or info.external_attr & (0x10 | 0x400):
                    raise DomainError("BUILD_INVALID", 409, "Actions 归档不包含普通安装包文件")
                if (
                    not 0 < info.file_size <= settings.github_artifact_max_bytes
                    or info.flag_bits & 1
                ):
                    raise DomainError("BUILD_INVALID", 409, "安装包尺寸或归档编码无效")
                digest = hashlib.sha256()
                size = 0
                with zipped.open(info) as installer, destination.open("xb") as output:
                    created = True
                    for chunk in iter(lambda: installer.read(settings.archive_chunk_bytes), b""):
                        guard()
                        size += len(chunk)
                        if size > info.file_size:
                            raise DomainError("ARTIFACT_MISMATCH", 409, "安装包实际大小越界")
                        digest.update(chunk)
                        output.write(chunk)
                if size != info.file_size:
                    raise DomainError("ARTIFACT_MISMATCH", 409, "安装包大小不一致")
                return {"logical_name": expected, "sha256": digest.hexdigest(), "size": size}
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as exc:
            if created:
                destination.unlink(missing_ok=True)
            raise DomainError("ARTIFACT_MISMATCH", 409, "Actions 安装包归档损坏") from exc
        except BaseException:
            if created:
                destination.unlink(missing_ok=True)
            raise
