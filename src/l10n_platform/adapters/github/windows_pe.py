"""Read the fixed Windows product version from an NSIS bootstrap executable."""

import struct

from l10n_platform.adapters.github.windows_artifact import VERSION
from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings


def verify_windows_installer(path, version, *, guard, settings: Settings | None = None):
    expected = VERSION.fullmatch(version)
    settings = settings or Settings()
    invalid = DomainError("BUILD_INVALID", 409, "Windows 安装包 PE 产品版本或资源结构无效")
    if expected is None:
        raise invalid
    guard()
    with path.open("rb") as stream:
        size = stream.seek(0, 2)

        def read(offset, length):
            if offset < 0 or length < 0 or offset + length > size:
                raise invalid
            stream.seek(offset)
            data = stream.read(length)
            if len(data) != length:
                raise invalid
            return data

        dos = read(0, 64)
        if dos[:2] != b"MZ":
            raise invalid
        pe = struct.unpack_from("<I", dos, 60)[0]
        header = read(pe, 24)
        machine, count = struct.unpack_from("<HH", header, 4)
        optional_size, flags = struct.unpack_from("<HH", header, 20)
        # NSIS can wrap an x64 payload in a 32-bit bootstrap executable.
        if (
            header[:4] != b"PE\0\0"
            or machine not in (0x14C, 0x8664)
            or not flags & 2
            or flags & 0x2000
            or not 1 <= count <= 96
            or not 2 <= optional_size <= 512
        ):
            raise invalid
        optional = read(pe + 24, optional_size)
        magic = struct.unpack_from("<H", optional)[0]
        directory = {(0x14C, 0x10B): 96, (0x8664, 0x20B): 112}.get((machine, magic))
        if directory is None or optional_size < directory + 24:
            raise invalid
        if struct.unpack_from("<I", optional, directory - 4)[0] < 3:
            raise invalid
        rva, length = struct.unpack_from("<II", optional, directory + 16)
        if not rva or not 16 <= length <= settings.pe_max_resource_bytes:
            raise invalid
        offsets = []
        for index in range(count):
            section = read(pe + 24 + optional_size + index * 40, 40)
            _, start, raw_size, raw_start = struct.unpack_from("<4I", section, 8)
            if start <= rva and rva + length <= start + raw_size:
                offsets.append(raw_start + rva - start)
        if len(offsets) != 1:
            raise invalid
        resource = read(offsets[0], length)

    def unpack(fmt, offset):
        if offset < 0 or offset + struct.calcsize(fmt) > len(resource):
            raise invalid
        return struct.unpack_from(fmt, resource, offset)

    def children(offset):
        named, numeric = unpack("<HH", offset + 12)
        if named + numeric > 1024:
            raise invalid
        return [unpack("<II", offset + 16 + 8 * i) for i in range(named + numeric)]

    types = [child for identifier, child in children(0) if identifier == 16]
    if len(types) != 1 or not types[0] & 0x80000000:
        raise invalid
    names = children(types[0] & 0x7FFFFFFF)
    if len(names) != 1 or not names[0][1] & 0x80000000:
        raise invalid
    languages = children(names[0][1] & 0x7FFFFFFF)
    if not 1 <= len(languages) <= 32:
        raise invalid
    key = "VS_VERSION_INFO\0".encode("utf-16-le")
    value_offset = (6 + len(key) + 3) & ~3
    for _, offset in languages:
        guard()
        address, count, _, _ = unpack("<4I", offset)
        start = address - rva
        if (
            not value_offset + 52 <= count <= settings.pe_max_version_bytes
            or not 0 <= start <= length - count
        ):
            raise invalid
        total, value_length, value_type = unpack("<3H", start)
        if (
            not value_offset + 52 <= total <= count
            or value_length != 52
            or value_type != 0
            or resource[start + 6 : start + 6 + len(key)] != key
        ):
            raise invalid
        signature, structure_version, _, _, product_ms, product_ls = unpack(
            "<6I", start + value_offset
        )
        product = (product_ms >> 16, product_ms & 65535, product_ls >> 16)
        if (
            signature != 0xFEEF04BD
            # NSIS ResourceVersionInfo.cpp emits zero; ordinary VS resources use 1.0.
            or structure_version not in (0, 0x00010000)
            or product != tuple(map(int, expected.groups()))
        ):
            raise invalid
    return True
