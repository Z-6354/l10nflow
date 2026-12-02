"""Trusted Actions job that turns a locked translation package into a source snapshot."""

from textwrap import indent

from l10n_platform.settings import Settings

_POLICY_FIELDS = (
    "git_commit_author_name",
    "git_commit_author_email",
    "max_patch_bytes",
    "max_patch_expanded_bytes",
    "max_patch_files",
)


def snapshot_policy(settings: Settings | None = None) -> dict:
    if settings is None:
        # Locks written before snapshot_policy used the built-in defaults.
        return {field: Settings.model_fields[field].default for field in _POLICY_FIELDS}
    return {field: getattr(settings, field) for field in _POLICY_FIELDS}


# The snapshot job never checks out or executes upstream files. Its write token
# is scoped to the build repository and is unavailable in the read-only build job.
SNAPSHOT_SCRIPT = r"""
import base64
import gzip
import hashlib
import io
import json
import os
import re
import subprocess


def require(condition, message):
    if not condition:
        raise SystemExit(message)


lock = json.loads(os.environ['PATCH_LOCK'])
expected = os.environ['CANDIDATE_SHA']
sha = r'[0-9a-f]{40}'
repo_name = r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+'
require(all(re.fullmatch(sha, value) for value in (
    expected, lock['source_sha'], lock['patch_commit']
)), 'Invalid locked commit.')
repository = os.environ['GITHUB_REPOSITORY']
upstream = lock['source_repository']
require(re.fullmatch(repo_name, upstream) and re.fullmatch(repo_name, repository)
        and upstream.casefold() != repository.casefold(), 'Invalid snapshot repositories.')
require(re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', lock['project_slug']), 'Invalid project slug.')
require(re.fullmatch(r'refs/heads/l10nflow/candidate/[0-9a-f-]{36}', lock['patch_ref']),
        'Invalid patch ref.')
require(type(lock['timestamp']) is int and lock['timestamp'] > 0, 'Invalid timestamp.')
require(re.fullmatch(r'[0-9a-f]{64}', lock['patch_sha256']), 'Invalid patch hash.')
policy = lock.get('snapshot_policy', __DEFAULT_SNAPSHOT_POLICY__)
require(isinstance(policy, dict), 'Invalid snapshot policy.')
author_name = policy.get('git_commit_author_name')
author_email = policy.get('git_commit_author_email')
require(all(isinstance(value, str) and value.strip()
            and not re.search(r'[<>\x00-\x1f\x7f]', value)
            for value in (author_name, author_email)), 'Invalid snapshot Git identity.')
max_bytes = policy.get('max_patch_bytes')
max_expanded_bytes = policy.get('max_patch_expanded_bytes')
max_files = policy.get('max_patch_files')
require(all(type(value) is int and value > 0
            for value in (max_bytes, max_expanded_bytes, max_files)), 'Invalid patch limits.')

base_env = dict(os.environ, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                GIT_TERMINAL_PROMPT='0', GIT_ALLOW_PROTOCOL='https',
                GIT_NO_REPLACE_OBJECTS='1', GIT_LFS_SKIP_SMUDGE='1')
token = base_env.pop('SNAPSHOT_TOKEN')
url = f'https://github.com/{repository}.git'
credential = base64.b64encode(f'x-access-token:{token}'.encode()).decode()
print(f'::add-mask::{credential}', flush=True)


def git(*args, cwd=None, auth=False, data=None, check=True):
    config = ['-c', 'core.hooksPath=/dev/null', '-c', 'http.followRedirects=false']
    env = base_env.copy()
    if auth:
        env.update(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0=f'http.{url}.extraHeader',
                   GIT_CONFIG_VALUE_0=f'AUTHORIZATION: basic {credential}')
    result = subprocess.run(['git', *config, *args], cwd=cwd, env=env, input=data,
                            stdout=subprocess.PIPE, check=check)
    return result.stdout if check else result.returncode


git('init', '--bare', 'patch')
git('fetch', '--depth=1', '--no-tags', '--no-recurse-submodules', '--', url,
    lock['patch_ref'], cwd='patch', auth=True)
require(git('rev-parse', 'FETCH_HEAD', cwd='patch').decode().strip() == lock['patch_commit'],
        'Patch branch moved.')
size = int(git('cat-file', '-s', 'FETCH_HEAD:translations.json.gz', cwd='patch'))
require(0 < size <= max_bytes, 'Patch exceeds size limit.')
patch = git('show', 'FETCH_HEAD:translations.json.gz', cwd='patch')
require(hashlib.sha256(patch).hexdigest() == lock['patch_sha256'], 'Patch hash mismatch.')
with gzip.GzipFile(fileobj=io.BytesIO(patch)) as archive:
    raw = archive.read(max_expanded_bytes + 1)
require(len(raw) <= max_expanded_bytes, 'Expanded patch exceeds size limit.')
files = json.loads(raw)
require(isinstance(files, dict) and 0 < len(files) <= max_files,
        'Invalid patch file list.')

git('init', '--bare', 'snapshot')


def snapshot(*args, **kwargs):
    return git(*args, cwd='snapshot', **kwargs)


snapshot('fetch', '--depth=1', '--no-tags', '--no-recurse-submodules', '--',
         f'https://github.com/{upstream}.git', lock['source_sha'])
require(snapshot('rev-parse', 'FETCH_HEAD^{commit}').decode().strip() == lock['source_sha'],
        'Upstream commit differs from lock.')
snapshot('read-tree', lock['source_sha'])
paths = snapshot('ls-files', '-z').rstrip(b'\0').split(b'\0')
workflows = [path for path in paths if path.lower().startswith(b'.github/workflows/')]
if workflows:
    snapshot('--work-tree=.', 'update-index', '--force-remove', '-z', '--stdin',
             data=b'\0'.join(workflows) + b'\0')
for path, content in sorted(files.items()):
    require(re.fullmatch(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*', path)
            and all(not part.startswith('.') for part in path.split('/'))
            and isinstance(content, str), 'Invalid patch path or file content.')
    blob = snapshot('hash-object', '-w', '--stdin', data=content.encode('utf-8')).decode().strip()
    snapshot('update-index', '--add', '--cacheinfo', f'100644,{blob},{path}')

tree = snapshot('write-tree').decode().strip()
for role in ('AUTHOR', 'COMMITTER'):
    base_env[f'GIT_{role}_NAME'] = author_name
    base_env[f'GIT_{role}_EMAIL'] = author_email
    base_env[f'GIT_{role}_DATE'] = f'@{lock["timestamp"]} +0000'
message = 'Apply verified L10nFlow translations'
commit = snapshot('commit-tree', tree, '-m', message).decode().strip()
require(commit == expected, 'Reconstructed snapshot differs from frozen candidate.')
ref = f'refs/heads/projects/{lock["project_slug"]}'


def remote_head():
    value = snapshot('ls-remote', '--refs', '--', url, ref, auth=True).decode().split()
    return value[0] if value else ''


previous = remote_head()
if previous != commit:
    if previous:
        snapshot('fetch', '--depth=1', '--no-tags', '--no-recurse-submodules', '--',
                 url, previous, auth=True)
        previous_time = int(snapshot('show', '-s', '--format=%ct', previous))
        require(previous_time <= lock['timestamp'], 'A newer project snapshot exists.')
    status = snapshot('push', f'--force-with-lease={ref}:{previous}', '--', url,
                      f'{commit}:{ref}', auth=True, check=False)
    require(status == 0 or remote_head() == commit, 'Snapshot push failed.')
""".strip().replace("__DEFAULT_SNAPSHOT_POLICY__", ascii(snapshot_policy()))


SNAPSHOT_JOB = (
    """\
  snapshot:
    if: ${{ inputs.patch_lock != '' }}
    runs-on: ubuntu-24.04
    timeout-minutes: 15
    permissions:
      contents: write
    steps:
      - name: Rebuild and publish the locked orphan snapshot
        shell: bash
        env:
          SNAPSHOT_TOKEN: ${{ github.token }}
          PATCH_LOCK: ${{ inputs.patch_lock }}
          CANDIDATE_SHA: ${{ inputs.candidate_sha }}
        run: |
          python3 - <<'PY'
"""
    + indent(SNAPSHOT_SCRIPT, "          ")
    + "\n          PY\n"
)

SNAPSHOT_BUILD = """\
    needs: snapshot
    if: >-
      ${{ !cancelled() && (needs.snapshot.result == 'success' ||
      (needs.snapshot.result == 'skipped' && inputs.patch_lock == '')) }}
"""
