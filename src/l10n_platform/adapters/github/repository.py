import re

GITHUB_REPOSITORY_URL = re.compile(r"https://github\.com/([a-z0-9_.-]+)/([a-z0-9_.-]+)")


def repository_name(url: str) -> str | None:
    """Return the canonical owner/repo identifier for a GitHub HTTPS clone URL."""
    match = GITHUB_REPOSITORY_URL.fullmatch(url.lower())
    if match is None:
        return None
    owner, repo = match.groups()
    repo = repo.removesuffix(".git")
    if owner in (".", "..") or repo in ("", ".", ".."):
        return None
    return f"{owner}/{repo}"
