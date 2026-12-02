import base64
import os
import re
import signal
import subprocess
import time
from contextlib import suppress
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from l10n_platform.domain.config import digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings

SHA = re.compile(r"^[0-9a-f]{40}$")
REPOSITORY = re.compile(r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?$")


def command_runner(arguments, *, cwd=None, env=None, timeout=None, guard=None, settings=None):
    settings = settings if settings is not None else Settings()
    timeout = settings.git_timeout_seconds if timeout is None else timeout
    try:
        with subprocess.Popen(
            arguments,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as process:
            deadline = time.monotonic() + timeout
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(arguments, timeout)
                    try:
                        stdout, _ = process.communicate(
                            timeout=min(remaining, settings.git_guard_poll_seconds)
                            if guard
                            else remaining
                        )
                    except subprocess.TimeoutExpired:
                        if guard and time.monotonic() < deadline:
                            guard()
                            continue
                        raise
                    break
            except BaseException:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                raise
    except (OSError, subprocess.TimeoutExpired):
        raise DomainError("NETWORK_UNAVAILABLE", 503, "Git 命令未能完成", retryable=True) from None
    if process.returncode:
        # Never expose stderr: Git may include proxy credentials or remote diagnostics.
        raise DomainError(
            "GIT_OPERATION_FAILED", 503, "Git 操作失败，请核对网络与仓库权限", retryable=True
        )
    if len(stdout) > settings.git_max_stdout_bytes:
        raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "Git 引用清单超过处理范围")
    # Raw tree paths are byte strings. Keep invalid UTF-8 reversible for
    # local path lookups; only allowlisted paths can enter the source lock.
    if arguments[1:3] == ["ls-tree", "-rz"]:
        return os.fsdecode(stdout)
    return stdout.decode("utf-8")


class GitHttpsSource:
    contract_version = "source.v1"

    def __init__(
        self,
        root: Path,
        network,
        *,
        timeout=None,
        runner=None,
        settings: Settings | None = None,
        guard=lambda: None,
        allowed_gitlinks=(),
    ):
        self.settings = settings if settings is not None else Settings()
        self.root, self.network = root, network
        self.timeout = self.settings.git_timeout_seconds if timeout is None else timeout
        self.runner = runner or partial(command_runner, settings=self.settings)
        self.guard = guard
        self.allowed_gitlinks = frozenset(allowed_gitlinks)

    def environment(self, proxy, token=None, target=None):
        settings = {
            "core.hooksPath": "/dev/null",
            "protocol.allow": "never",
            "protocol.https.allow": "always",
            "http.followRedirects": "false",
            "http.sslVerify": "true",
            "http.proxy": proxy or "",
            "credential.helper": "",
            "core.askPass": "",
            "init.templateDir": "",
        }
        if token:
            if not target or not REPOSITORY.fullmatch(target):
                raise DomainError("DESTINATION_DENIED", 422, "Git 凭据目标无效")
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            settings[f"http.{target}.extraHeader"] = f"AUTHORIZATION: basic {basic}"
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "https",
            "GIT_LFS_SKIP_SMUDGE": "1",
            "GIT_CONFIG_COUNT": str(len(settings)),
        }
        for index, (key, value) in enumerate(settings.items()):
            env[f"GIT_CONFIG_KEY_{index}"] = key
            env[f"GIT_CONFIG_VALUE_{index}"] = value
        return env

    def run(self, args, *, cwd=None, token=None, target=None):
        last = None
        for egress in self.network.egresses():
            self.guard()
            try:
                return self.runner(
                    ["git", *args],
                    cwd=cwd,
                    env=self.environment(egress.proxy, token, target),
                    timeout=self.timeout,
                    guard=self.guard,
                )
            except DomainError as exc:
                last = exc
                if exc.code not in {"GIT_OPERATION_FAILED", "NETWORK_UNAVAILABLE"}:
                    raise
        raise last or DomainError("NETWORK_UNAVAILABLE", 503, "无可用 Git 出口", retryable=True)

    def fetch_release(
        self,
        directory,
        upstream_url,
        tag,
        expected_sha,
        *,
        branch=False,
        paths=None,
        by_sha=False,
    ):
        """Fetch one tag into a fresh directory and reject a moved or non-commit tag."""
        if not REPOSITORY.fullmatch(upstream_url) or not SHA.fullmatch(expected_sha):
            raise DomainError("SOURCE_INVALID", 409, "发行来源锁无效")
        ref = f"refs/heads/{tag}" if branch else f"refs/tags/{tag}"
        self.parse_refs(f"{expected_sha} {ref}")
        try:
            self.run(["check-ref-format", ref], cwd=directory)
        except DomainError as error:
            if error.code == "GIT_OPERATION_FAILED":
                raise DomainError("SOURCE_INVALID", 409, "Git 发行标签无效") from None
            raise
        self.run(["init", "--bare"], cwd=directory)
        remote = upstream_url
        filters = []
        if paths is not None:
            self.run(["remote", "add", "upstream", upstream_url], cwd=directory)
            self.run(["config", "remote.upstream.promisor", "true"], cwd=directory)
            filters = ["--filter=blob:none"]
            remote = "upstream"
        self.run(
            [
                "-c",
                "protocol.version=2",
                "fetch",
                "--depth=1",
                "--no-tags",
                "--no-recurse-submodules",
                *filters,
                "--",
                remote,
                expected_sha if (branch or by_sha) else ref,
            ],
            cwd=directory,
        )
        actual = self.run(["rev-parse", "--verify", "FETCH_HEAD^{commit}"], cwd=directory).strip()
        if actual != expected_sha:
            raise DomainError("SOURCE_CONFLICT", 409, "拉取的发行标签与锁定提交不一致")
        snapshot = self.inspect_snapshot(directory, {"refs": {ref: expected_sha}, "head": ref})
        if paths:
            listing = self.run(["ls-tree", "-rz", expected_sha], cwd=directory)
            blobs = []
            for row in listing.split("\0"):
                meta, _, path = row.partition("\t")
                fields = meta.split()
                if len(fields) != 3 or fields[1] != "blob":
                    continue
                if any(
                    path == scope or path.startswith(scope.rstrip("/") + "/") for scope in paths
                ):
                    blobs.append(fields[2])
            # Explicitly hydrate only the selected blobs. Subsequent archive and index
            # operations do not need network credentials or lazy fetches.
            for start in range(0, len(blobs), self.settings.git_fetch_blob_batch_size):
                self.run(
                    [
                        "-c",
                        "protocol.version=2",
                        "fetch",
                        "--filter=blob:none",
                        "--no-tags",
                        "--no-recurse-submodules",
                        "--no-write-fetch-head",
                        "upstream",
                        *blobs[start : start + self.settings.git_fetch_blob_batch_size],
                    ],
                    cwd=directory,
                )
        return snapshot

    @staticmethod
    def parse_refs(text):
        result = {}
        for line in text.splitlines():
            pieces = line.split()
            if len(pieces) != 2:
                raise DomainError("SOURCE_INVALID", 409, "Git 引用格式无效")
            sha, name = pieces
            if name.endswith("^{}"):
                continue
            if not SHA.fullmatch(sha) or not name.startswith(("refs/heads/", "refs/tags/")):
                raise DomainError("SOURCE_INVALID", 409, "Git 引用格式无效")
            if any(c.isspace() or c in ":~^?*[\\" or ord(c) < 32 for c in name):
                raise DomainError("SOURCE_INVALID", 409, "Git 引用名称无效")
            result[name] = sha
        return result

    def inspect_snapshot(self, directory, expected=None, *, cached=False):
        if expected:
            snapshot = {"refs": dict(expected["refs"]), "head": expected["head"]}
        else:
            refs = self.parse_refs(
                self.run(
                    [
                        "for-each-ref",
                        "--format=%(objectname) %(refname)",
                        "refs/heads",
                        "refs/tags",
                    ],
                    cwd=directory,
                )
            )
            snapshot = {
                "refs": refs,
                "head": self.run(["symbolic-ref", "HEAD"], cwd=directory).strip(),
            }
        if not snapshot["refs"] or snapshot["head"] not in snapshot["refs"]:
            raise DomainError("SOURCE_INVALID", 409, "来源锁没有有效的默认分支")
        # Validate the persisted lock as well as newly discovered remote refs.
        self.parse_refs("\n".join(f"{sha} {name}" for name, sha in snapshot["refs"].items()))
        for sha in set(snapshot["refs"].values()):
            self.run(["cat-file", "-e", sha], cwd=directory)
        if cached:
            # Prove the cached reachable object graph is intact, not just the tip object.
            self.run(
                ["fsck", "--full", "--no-reflogs", *set(snapshot["refs"].values())], cwd=directory
            )
        default_sha = snapshot["refs"][snapshot["head"]]
        tree = self.run(["ls-tree", "-rz", default_sha], cwd=directory)
        submodules, attributes = {}, []
        for entry in tree.split("\0"):
            meta, separator, path = entry.partition("\t")
            fields = meta.split()
            if not entry:
                continue
            if not separator or len(fields) != 3 or not path:
                raise DomainError("SOURCE_INVALID", 409, "Git 树记录无效")
            if fields[0] == "160000":
                if fields[1] != "commit" or not SHA.fullmatch(fields[2]):
                    raise DomainError("SOURCE_INVALID", 409, "来源包含无效的子模块引用")
                submodules[path] = fields[2]
            elif path.endswith(".gitattributes"):
                attributes.append(path)
        if submodules.keys() - self.allowed_gitlinks:
            raise DomainError("CAPABILITY_MISSING", 409, "来源包含尚未核验内容的子模块")
        if submodules:
            snapshot["submodules"] = submodules
        for path in attributes:
            content = self.run(["show", f"{default_sha}:{path}"], cwd=directory)
            if re.search(r"filter\s*=\s*lfs", content):
                raise DomainError(
                    "CAPABILITY_MISSING", 409, "该来源包含 LFS，需核验对象导入后才能就绪"
                )
        return snapshot

    def prepare(
        self,
        project_id,
        operation_id,
        lease_token,
        upstream_url,
        expected=None,
        *,
        recovery_target=None,
        recovery_token=None,
    ):
        if not REPOSITORY.fullmatch(upstream_url) or urlsplit(upstream_url).username:
            raise DomainError("DESTINATION_DENIED", 422, "仅支持批准的 GitHub HTTPS 源码")
        if recovery_target and not REPOSITORY.fullmatch(recovery_target):
            raise DomainError("DESTINATION_DENIED", 422, "恢复目标不在批准范围内")
        for identity in (project_id, operation_id):
            if not re.fullmatch(r"[0-9a-f-]{36}", identity):
                raise DomainError("SOURCE_INVALID", 409, "工作区身份无效")
        root = self.root.resolve()
        parent = root / project_id / "mirrors"
        if not parent.resolve().is_relative_to(root):
            raise DomainError("SOURCE_CONFLICT", 409, "候选工作区超出允许目录")
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if expected:
            # Reuse verified local objects first; the upstream may have rewritten history.
            pattern = re.compile(rf"{re.escape(operation_id)}-([0-9]+)-[0-9]+\.git")
            for candidate in sorted(parent.glob(f"{operation_id}-*.git"), reverse=True):
                match = pattern.fullmatch(candidate.name)
                if (
                    not match
                    or int(match[1]) >= lease_token
                    or candidate.is_symlink()
                    or not candidate.is_dir()
                    or not candidate.resolve().is_relative_to(root)
                ):
                    continue
                try:
                    snapshot = self.inspect_snapshot(candidate, expected, cached=True)
                    return candidate, snapshot, digest(snapshot)
                except DomainError as exc:
                    if exc.code not in {"GIT_OPERATION_FAILED", "NETWORK_UNAVAILABLE"}:
                        raise
        # If local cache is lost, recover the locked history from the bound destination.
        remotes = []
        if expected and recovery_target and recovery_token:
            remotes.append((recovery_target, recovery_token))
        remotes.append((upstream_url, None))
        last_error, index = None, 0
        for remote, remote_token in remotes:
            for egress in self.network.egresses():
                directory = parent / f"{operation_id}-{lease_token}-{index}.git"
                index += 1
                if directory.exists() or directory.is_symlink():
                    raise DomainError("SOURCE_CONFLICT", 409, "候选工作目录已存在")
                self.guard()
                try:
                    self.runner(
                        ["git", "clone", "--bare", "--no-local", "--", remote, str(directory)],
                        env=self.environment(
                            egress.proxy, remote_token, remote if remote_token else None
                        ),
                        timeout=self.timeout,
                        guard=self.guard,
                    )
                    snapshot = self.inspect_snapshot(directory, expected, cached=bool(expected))
                    return directory, snapshot, digest(snapshot)
                except DomainError as exc:
                    if exc.code not in {"GIT_OPERATION_FAILED", "NETWORK_UNAVAILABLE"}:
                        raise
                    last_error = exc
        raise last_error or DomainError(
            "NETWORK_UNAVAILABLE", 503, "批准的来源均未能恢复锁定对象", retryable=True
        )

    def push_patch(self, target, token, run_id, patch, timestamp):
        """Publish one patch blob in an isolated object database with no upstream objects."""
        with TemporaryDirectory(prefix="l10nflow-patch-", dir=self.root) as temporary:
            repo = Path(temporary)
            self.run(["init", "--bare"], cwd=repo)
            payload = repo / "translations.json.gz"
            payload.write_bytes(patch)
            blob = self.run(["hash-object", "-w", "--no-filters", str(payload)], cwd=repo).strip()
            self.run(
                ["update-index", "--add", "--cacheinfo", f"100644,{blob},{payload.name}"],
                cwd=repo,
            )
            tree = self.run(["write-tree"], cwd=repo).strip()
            self.guard()
            sha = self.runner(
                ["git", "commit-tree", tree, "-m", "Deliver locked L10nFlow translations"],
                cwd=repo,
                env={
                    **self.environment(None),
                    "GIT_AUTHOR_NAME": self.settings.git_commit_author_name,
                    "GIT_AUTHOR_EMAIL": self.settings.git_commit_author_email,
                    "GIT_COMMITTER_NAME": self.settings.git_commit_author_name,
                    "GIT_COMMITTER_EMAIL": self.settings.git_commit_author_email,
                    "GIT_AUTHOR_DATE": f"@{timestamp} +0000",
                    "GIT_COMMITTER_DATE": f"@{timestamp} +0000",
                },
                timeout=self.timeout,
                guard=self.guard,
            ).strip()
            return sha, self.push_candidate(repo, target, token, run_id, sha)

    def push_candidate(self, directory, target, token, run_id, sha):
        if (
            not REPOSITORY.fullmatch(target)
            or not re.fullmatch(r"[0-9a-f-]{36}", run_id)
            or not SHA.fullmatch(sha)
            or not token
        ):
            raise DomainError("DESTINATION_DENIED", 422, "构建提交的 Git 目的地无效")
        ref = f"refs/heads/l10nflow/candidate/{run_id}"

        def remote_sha():
            refs = self.parse_refs(
                self.run(["ls-remote", "--refs", "--", target, ref], token=token, target=target)
            )
            return refs.get(ref)

        existing = remote_sha()
        if existing is None:
            try:
                self.run(
                    [
                        "push",
                        "--porcelain",
                        f"--force-with-lease={ref}:",
                        "--",
                        target,
                        f"{sha}:{ref}",
                    ],
                    cwd=directory,
                    token=token,
                    target=target,
                )
            except DomainError as error:
                if error.code not in {"GIT_OPERATION_FAILED", "NETWORK_UNAVAILABLE"}:
                    raise
                actual = remote_sha()
                if actual is None:
                    raise
                existing = actual
            else:
                existing = remote_sha()
        if existing is None:
            raise DomainError(
                "NETWORK_UNAVAILABLE", 503, "尚未读回候选分支，等待重试确认", retryable=True
            )
        if existing != sha:
            raise DomainError("SOURCE_CONFLICT", 409, "候选分支不是本轮锁定提交，禁止覆盖")
        return ref

    def import_and_verify(self, directory, target, token, snapshot):
        if not REPOSITORY.fullmatch(target):
            raise DomainError("DESTINATION_DENIED", 422, "目标 Git 仓库无效")
        existing = self.parse_refs(
            self.run(["ls-remote", "--heads", "--tags", target], token=token, target=target)
        )
        expected = snapshot["refs"]
        if any(name not in expected or expected[name] != sha for name, sha in existing.items()):
            raise DomainError("SOURCE_CONFLICT", 409, "目标仓库已有不同历史，禁止强推或覆盖")
        # A restricted installation token is held only by Git; no upstream scripts are executed.
        refspecs = [f"{sha}:{name}" for name, sha in sorted(expected.items())]
        if len(refspecs) > self.settings.git_max_refspecs:
            raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "来源引用过多")
        for start in range(0, len(refspecs), self.settings.git_push_batch_size):
            self.run(
                [
                    "push",
                    "--porcelain",
                    target,
                    *refspecs[start : start + self.settings.git_push_batch_size],
                ],
                cwd=directory,
                token=token,
                target=target,
            )
        actual = self.parse_refs(
            self.run(["ls-remote", "--heads", "--tags", target], token=token, target=target)
        )
        if actual != expected:
            raise DomainError("SOURCE_CONFLICT", 409, "远端引用与锁定来源不一致")
        return actual
