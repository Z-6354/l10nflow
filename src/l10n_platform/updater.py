"""Database-free Ed25519 channel updater for local Linux and Web targets."""

import ctypes
import hashlib
import json
import os
import time
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def unb64url(value):
    import base64

    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class UpdateError(RuntimeError):
    pass


class _HttpsRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        if parsed.scheme != "https" or parsed.hostname != urlsplit(request.full_url).hostname:
            raise UpdateError("insecure update redirect rejected")
        return super().redirect_request(request, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_HttpsRedirect())


def _open(url, timeout, accept="application/json"):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise UpdateError("update endpoint must use HTTPS")
    request = urllib.request.Request(
        url, headers={"Accept": accept, "User-Agent": "L10nFlow-Updater/1"}
    )
    try:
        return _OPENER.open(request, timeout=timeout)
    except Exception as error:
        if isinstance(error, UpdateError):
            raise
        raise UpdateError("update endpoint unavailable") from error


def _get(url, timeout, limit=1024 * 1024):
    try:
        with _open(url, timeout) as response:
            length = response.headers.get("Content-Length")
            if length is not None and int(length) > limit:
                raise UpdateError("metadata response is too large")
            data = response.read(limit + 1)
            if len(data) > limit:
                raise UpdateError("metadata response is too large")
            return data, response.headers.get("Content-Type", "")
    except UpdateError:
        raise
    except Exception as error:
        raise UpdateError("metadata response is invalid") from error


def _download_stream(artifact, destination, timeout=120, max_bytes=2 * 1024 * 1024 * 1024):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    total = 0
    digest = hashlib.sha256()
    try:
        with (
            _open(artifact["url"], timeout, "application/octet-stream") as response,
            temporary.open("wb") as output,
        ):
            while block := response.read(1024 * 1024):
                total += len(block)
                if total > max_bytes or total > artifact["size"]:
                    raise UpdateError("download exceeds manifest or service limit")
                digest.update(block)
                output.write(block)
            output.flush()
            os.fsync(output.fileno())
        if total != artifact["size"] or digest.hexdigest() != artifact["sha256"]:
            raise UpdateError("download digest or size does not match manifest")
        os.replace(temporary, destination)
        return destination
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def verify_manifest(raw, public_key, *, current_sequence=0, platform=None, now=None):
    try:
        envelope = json.loads(raw)
        signed = envelope["signed"]
        signature = next(item for item in envelope["signatures"] if item["alg"] == "Ed25519")
        key = serialization.load_pem_public_key(Path(public_key).read_bytes())
        key.verify(unb64url(signature["sig"]), canonical(signed))
    except (OSError, ValueError, KeyError, TypeError, StopIteration, InvalidSignature) as error:
        raise UpdateError("channel manifest signature is invalid") from error
    now = int(time.time() if now is None else now)
    if (
        signed.get("schema_version", envelope.get("schema_version")) != 1
        or signed.get("expires_at", 0) <= now
    ):
        raise UpdateError("channel manifest is expired or unsupported")
    if type(signed.get("sequence")) is not int or signed["sequence"] <= current_sequence:
        raise UpdateError("channel manifest is not newer")
    if not isinstance(signed.get("release"), dict) or not isinstance(
        signed["release"].get("version"), str
    ):
        raise UpdateError("channel release metadata is invalid")
    if not isinstance(signed.get("artifacts"), list) or not signed["artifacts"]:
        raise UpdateError("channel manifest artifact set is invalid")
    if platform is not None and signed.get("platform") != platform:
        raise UpdateError("channel manifest platform is invalid")
    wanted_kind = "web_bundle" if platform == "web" else "installer"
    matches = [
        item
        for item in signed["artifacts"]
        if isinstance(item, dict) and item.get("kind") == wanted_kind
    ]
    if len(matches) != 1:
        raise UpdateError("channel manifest has no unique installable artifact")
    artifact = matches[0]
    if not isinstance(artifact.get("url"), str) or not isinstance(artifact.get("sha256"), str):
        raise UpdateError("channel artifact metadata is invalid")
    if (
        not isinstance(artifact["size"], int)
        or artifact["size"] <= 0
        or len(artifact["sha256"]) != 64
        or any(c not in "0123456789abcdef" for c in artifact["sha256"].lower())
    ):
        raise UpdateError("channel artifact metadata is invalid")
    return signed


def installable_artifact(signed, platform):
    wanted_kind = "web_bundle" if platform == "web" else "installer"
    matches = [
        item
        for item in signed["artifacts"]
        if isinstance(item, dict) and item.get("kind") == wanted_kind
    ]
    if len(matches) != 1:
        raise UpdateError("channel manifest has no unique installable artifact")
    return matches[0]


def download_verified(artifact, destination, timeout=120):
    return _download_stream(artifact, destination, timeout)


def atomic_link(root, destination, previous):
    """Atomically switch a symlink, exchanging an existing entity when needed."""
    root = Path(root)
    link = root.with_name(f".{root.name}.{os.getpid()}.link")
    link.unlink(missing_ok=True)
    os.symlink(os.path.relpath(destination, root.parent), link)
    old_entity = None
    if previous.exists():
        link.unlink(missing_ok=True)
        raise UpdateError("unique previous update target already exists")
    libc = ctypes.CDLL(None, use_errno=True)
    exchange = getattr(libc, "renameat2", None)
    if exchange is None:
        link.unlink(missing_ok=True)
        raise UpdateError("atomic link exchange is unavailable")
    if root.exists() and not root.is_symlink():
        old_entity = Path(previous)
        old_entity.parent.mkdir(parents=True, exist_ok=True)
        result = exchange(-100, str(root).encode(), -100, str(link).encode(), 2)
        if result != 0:
            link.unlink(missing_ok=True)
            raise OSError(ctypes.get_errno(), "atomic entity exchange failed")
        try:
            os.replace(link, old_entity)
        except Exception:
            rollback = root.with_name(f".{root.name}.{os.getpid()}.rollback")
            rollback.unlink(missing_ok=True)
            result = exchange(-100, str(root).encode(), -100, str(link).encode(), 2)
            if result == 0:
                link.unlink(missing_ok=True)
            raise
    else:
        os.replace(link, root)
    return old_entity


def _trim_history(directory, prefix, retain_history):
    if retain_history < 0:
        raise UpdateError("history retention must be non-negative")
    current_link = directory.parent / prefix
    protected = set()
    if current_link.is_symlink():
        protected.add(current_link.resolve())
    protected.update(
        path.resolve() for path in directory.glob(f"{prefix}-previous-*") if path.exists()
    )
    rows = sorted(
        (path for path in directory.glob(f"{prefix}-*") if path.resolve() not in protected),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for old in rows[retain_history + 1 :]:
        if old.is_symlink():
            old.unlink()
        elif old.is_dir():
            import shutil

            shutil.rmtree(old)
        elif old.is_file():
            old.unlink()


def update_linux(
    manifest_url, public_key, current, target, *, idle=lambda: True, retain_history=1, timeout=120
):
    if not idle():
        return {"state": "BUSY"}
    signed = verify_manifest(
        _get(manifest_url, timeout)[0],
        public_key,
        current_sequence=current.get("sequence", 0),
        platform="linux",
    )
    target = Path(target)
    versions = target.parent / ".l10nflow-versions"
    versions.mkdir(exist_ok=True)
    versioned = versions / f"{target.name}-{signed['release']['version']}-{signed['sequence']}"
    artifact = download_verified(installable_artifact(signed, "linux"), versioned, timeout)
    artifact.chmod(artifact.stat().st_mode | 0o111)
    previous = versions / f"{target.name}-previous-{signed['sequence']}-{os.getpid()}"
    old_entity = atomic_link(target, artifact, previous)
    if old_entity is not None and old_entity != previous:
        old_entity.unlink(missing_ok=True)
    _trim_history(versions, target.name, retain_history)
    return {
        "state": "UPDATED",
        "sequence": signed["sequence"],
        "version": signed["release"]["version"],
        "target": str(target),
    }


def update_web(
    manifest_url,
    public_key,
    current,
    target_root,
    *,
    idle=lambda: True,
    reload=None,
    retain_history=1,
    timeout=120,
):
    if not idle():
        return {"state": "BUSY"}
    signed = verify_manifest(
        _get(manifest_url, timeout)[0],
        public_key,
        current_sequence=current.get("sequence", 0),
        platform="web",
    )
    root = Path(target_root)
    versions = root.parent / ".l10nflow-web-versions"
    versions.mkdir(exist_ok=True)
    version = versions / f"{root.name}-{signed['release']['version']}-{signed['sequence']}"
    archive = download_verified(
        installable_artifact(signed, "web"), versions / f".{root.name}.zip", timeout
    )
    staging = versions / f".{root.name}.{os.getpid()}.staging"
    if staging.exists():
        raise UpdateError("web update staging directory already exists")
    staging.mkdir()
    total = files = 0
    old = None
    old_dir = None
    switched = False
    try:
        with zipfile.ZipFile(archive) as bundle:
            if len(bundle.infolist()) > 10000:
                raise UpdateError("web archive has too many files")
            for item in bundle.infolist():
                name = Path(item.filename)
                if item.is_dir() or name.is_absolute() or ".." in name.parts:
                    raise UpdateError("web archive contains an unsafe path")
                if (
                    item.file_size > 512 * 1024 * 1024
                    or total + item.file_size > 2 * 1024 * 1024 * 1024
                ):
                    raise UpdateError("web archive exceeds extraction limits")
                item_path = staging / name
                item_path.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(item) as source, item_path.open("wb") as output:
                    while block := source.read(1024 * 1024):
                        total += len(block)
                        if total > 2 * 1024 * 1024 * 1024:
                            raise UpdateError("web archive exceeds extraction limits")
                        output.write(block)
                files += 1
        if not (staging / "index.html").is_file():
            raise UpdateError("web archive has no index.html")
        os.replace(staging, version)
        old = os.readlink(root) if root.is_symlink() else None
        old_dir = versions / f"{root.name}-previous-{signed['sequence']}-{os.getpid()}"
        if old_dir.exists() and old_dir.is_dir():
            import shutil

            shutil.rmtree(old_dir)
        atomic_link(root, version, old_dir)
        switched = True
        if reload is not None:
            reload()
    except Exception:
        if staging.exists():
            import shutil

            shutil.rmtree(staging)
        if switched:
            rollback = root.with_name(f".{root.name}.{os.getpid()}.rollback")
            rollback.unlink(missing_ok=True)
            if old is not None:
                os.symlink(old, rollback)
                os.replace(rollback, root)
            elif old_dir is not None and old_dir.exists():
                atomic_link(root, old_dir, old_dir)
            else:
                root.unlink(missing_ok=True)
        raise
    archive.unlink(missing_ok=True)
    _trim_history(versions, root.name, retain_history)
    return {
        "state": "UPDATED",
        "sequence": signed["sequence"],
        "version": signed["release"]["version"],
        "target": str(root),
    }
