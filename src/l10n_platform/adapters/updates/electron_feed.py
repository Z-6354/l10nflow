from datetime import UTC, datetime

from l10n_platform.adapters.updates.common import safe_filename


def build_latest_yml(
    *, version: str, url: str, sha512: str, size: int, filename: str, release_date: int
) -> str:
    """Versioned Windows feed bound to the exact installer bytes; no blockmap in v1."""
    name = safe_filename(filename)
    released = datetime.fromtimestamp(release_date, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    lines = [
        f"version: {version}",
        "files:",
        f"  - url: {url}",
        f"    sha512: {sha512}",
        f"    size: {size}",
        f"path: {name}",
        f"sha512: {sha512}",
        f"releaseDate: '{released}'",
    ]
    return "\n".join(lines) + "\n"
