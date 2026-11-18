import re

SAFE = re.compile(r"[^A-Za-z0-9._-]")


def safe_filename(value: str) -> str:
    cleaned = SAFE.sub("_", value)
    return cleaned or "artifact"
