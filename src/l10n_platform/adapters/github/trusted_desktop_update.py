"""Single allowlisted rewrite of the T3 Electron builder's publish config."""

DESKTOP_UPDATE_SCRIPT = r"""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

url = os.environ['L10NFLOW_UPDATE_URL']
parsed = urlsplit(url)
if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
        or parsed.password is not None or parsed.query or parsed.fragment
        or any(c.isspace() or ord(c) < 32 for c in url)):
    raise SystemExit('Expected a public HTTPS desktop update URL')
path = Path('scripts/build-desktop-artifact.ts')
if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
    raise SystemExit('Missing trusted desktop packager path')
original = path.read_bytes()
anchor = b'const publishConfig = yield* resolveGitHubPublishConfig(updateChannel);'
if original.count(anchor) != 1:
    raise SystemExit('Unrecognized desktop publish configuration')
replacement = (
    'const publishConfig = { provider: "generic" as const, url: '
    + json.dumps(url) + ', channel: "latest" };'
)
path.write_bytes(original.replace(anchor, replacement.encode()))
""".strip()
