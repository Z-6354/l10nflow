import base64
import hashlib
import re

SAFE = re.compile(r"[^A-Za-z0-9._-]")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha512_b64(data: bytes) -> str:
    return base64.b64encode(hashlib.sha512(data).digest()).decode()


def safe_filename(value: str) -> str:
    cleaned = SAFE.sub("_", value)
    return cleaned or "artifact"
