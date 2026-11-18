from datetime import UTC, datetime

from l10n_platform.adapters.updates.common import safe_filename, sha512_b64


def build_latest_yml(
    *, version: str, url: str, data: bytes, filename: str, release_date: int
) -> str:
    """Versioned Windows feed bound to the exact installer bytes; no blockmap in v1."""
    digest = sha512_b64(data)
    name = safe_filename(filename)
    released = datetime.fromtimestamp(release_date, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    lines = [
        f"version: {version}",
        "files:",
        f"  - url: {url}",
        f"    sha512: {digest}",
        f"    size: {len(data)}",
        f"path: {name}",
        f"sha512: {digest}",
        f"releaseDate: '{released}'",
    ]
    return "\n".join(lines) + "\n"
