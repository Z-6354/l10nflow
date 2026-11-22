"""Database-free Ed25519 channel updater for local Linux and Web targets."""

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


def _get(url, timeout):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise UpdateError("update endpoint must use HTTPS")
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "L10nFlow-Updater/1"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read(64 * 1024 * 1024), response.headers.get("Content-Type", "")
    except Exception as error:
        raise UpdateError("update endpoint unavailable") from error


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
    data, _ = _get(artifact["url"], timeout)
    if len(data) != artifact["size"] or hashlib.sha256(data).hexdigest() != artifact["sha256"]:
        raise UpdateError("download digest or size does not match manifest")
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    temporary.write_bytes(data)
    os.replace(temporary, destination)
    return destination


def update_linux(manifest_url, public_key, current, target, *, idle=lambda: True, timeout=120):
    if not idle():
        return {"state": "BUSY"}
    signed = verify_manifest(
        _get(manifest_url, timeout)[0],
        public_key,
        current_sequence=current.get("sequence", 0),
        platform="linux",
    )
    artifact = download_verified(
        installable_artifact(signed, "linux"),
        Path(target).with_name(f".{Path(target).name}.download"),
        timeout,
    )
    artifact.chmod(artifact.stat().st_mode | 0o111)
    target = Path(target)
    backup = target.with_name(f".{target.name}.previous")
    if target.exists():
        os.replace(target, backup)
    try:
        os.replace(artifact, target)
    except Exception:
        if backup.exists():
            os.replace(backup, target)
        raise
    return {
        "state": "UPDATED",
        "sequence": signed["sequence"],
        "version": signed["release"]["version"],
        "target": str(target),
    }


def update_web(
    manifest_url, public_key, current, target_root, *, idle=lambda: True, reload=None, timeout=120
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
    archive = download_verified(
        installable_artifact(signed, "web"), root.with_name(f".{root.name}.download"), timeout
    )
    version = root.with_name(f"{root.name}.{signed['release']['version']}.{signed['sequence']}")
    staging = root.with_name(f".{root.name}.{os.getpid()}.staging")
    if staging.exists():
        raise UpdateError("web update staging directory already exists")
    staging.mkdir(parents=True)
    try:
        with zipfile.ZipFile(archive) as bundle:
            for item in bundle.infolist():
                name = Path(item.filename)
                if item.is_dir() or name.is_absolute() or ".." in name.parts:
                    raise UpdateError("web archive contains an unsafe path")
                item_path = staging / name
                item_path.parent.mkdir(parents=True, exist_ok=True)
                item_path.write_bytes(bundle.read(item))
        if not (staging / "index.html").is_file():
            raise UpdateError("web archive has no index.html")
        os.replace(staging, version)
        previous = root.with_name(f"{root.name}.previous")
        if root.exists():
            os.replace(root, previous)
        os.replace(version, root)
        if reload is not None:
            reload()
    except Exception:
        if staging.exists():
            import shutil

            shutil.rmtree(staging)
        raise
    archive.unlink(missing_ok=True)
    return {
        "state": "UPDATED",
        "sequence": signed["sequence"],
        "version": signed["release"]["version"],
        "target": str(root),
    }
