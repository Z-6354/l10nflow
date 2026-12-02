"""Build a T3 localization commit without checking out or executing upstream code."""

import base64
import binascii
import gzip
import hashlib
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from l10n_platform.adapters.github.trusted_snapshot import (
    snapshot_policy as default_snapshot_policy,
)
from l10n_platform.adapters.github.trusted_windows_workflow import WORKFLOW_PATH, render_workflow
from l10n_platform.adapters.sources.git_https import SHA, command_runner
from l10n_platform.adapters.updates import source_rules
from l10n_platform.application.source_workspace import _environment
from l10n_platform.domain.errors import DomainError
from l10n_platform.policies import LOCALIZATION, T3
from l10n_platform.settings import Settings
from l10n_platform.translation import generic_catalog

CATALOGS = T3.catalogs
KEY = re.compile(r"[0-9a-f]{8,64}")
WINDOWS_PACKAGER = T3.windows_packager
# Keep all reviewed policy IDs available for existing checkpoints.
WINDOWS_PACKAGER_LIMITS = T3.windows_packager_policies
CURRENT_WINDOWS_PACKAGER_POLICY = T3.current_windows_packager_policy


def _apply_windows_compatibility(git, read_blob, head, directory, policy, rendered=None):
    entry = git("ls-tree", head, "--", WINDOWS_PACKAGER)
    prefix, separator, path = entry.partition("\t")
    fields = prefix.split()
    if not separator or path != WINDOWS_PACKAGER or len(fields) != 3:
        return
    mode, object_type, blob = fields
    limits = WINDOWS_PACKAGER_LIMITS[policy].get(blob)
    if limits is None:
        return
    if (mode, object_type) != ("100644", "blob"):
        raise DomainError("SOURCE_INVALID", 409, "Windows 打包脚本必须是普通文件")
    old, new = (f"export const WINDOWS_PACKAGED_PAYLOAD_FILE_LIMIT = {limit};" for limit in limits)
    code = read_blob(blob)
    if code.count(old) != 1:
        raise DomainError("SOURCE_CONFLICT", 409, "Windows 载荷兼容补丁未匹配唯一声明")
    payload = Path(directory) / "windows-packager.ts"
    content = code.replace(old, new)
    payload.write_bytes(content.encode("utf-8"))
    if rendered is not None:
        rendered[WINDOWS_PACKAGER] = content
    patched = git("hash-object", "-w", "--no-filters", str(payload))
    git("update-index", "--add", "--cacheinfo", f"100644,{patched},{WINDOWS_PACKAGER}")


def write_candidate(
    mirror: Path,
    head: str,
    catalogs: dict,
    timestamp: int,
    *,
    guard=None,
    windows_version=None,
    strip_workflows=False,
    windows_packager_policy=None,
    generic=False,
    locale=None,
    rendered=None,
    orphan=False,
    detected_update_sources=(),
    electron_update_url=None,
    disable_expo_ota=False,
    settings: Settings | None = None,
):
    settings = settings if settings is not None else Settings()
    if locale is None:
        locale = LOCALIZATION.default_locale if generic else T3.locale
    targets = (
        {path: generic_catalog.target_path(path, locale) for path in catalogs}
        if generic
        else CATALOGS
    )
    if (
        not SHA.fullmatch(head)
        or (not generic and locale != T3.locale)
        or not catalogs
        or not catalogs.keys() <= targets.keys()
        or (generic and (None in targets.values() or len(set(targets.values())) != len(targets)))
    ):
        raise DomainError("SOURCE_INVALID", 409, "汉化候选的 Git 提交或目录无效")
    env = {
        **_environment(),
        "GIT_AUTHOR_NAME": settings.git_commit_author_name,
        "GIT_AUTHOR_EMAIL": settings.git_commit_author_email,
        "GIT_COMMITTER_NAME": settings.git_commit_author_name,
        "GIT_COMMITTER_EMAIL": settings.git_commit_author_email,
        "GIT_AUTHOR_DATE": f"@{timestamp} +0000",
        "GIT_COMMITTER_DATE": f"@{timestamp} +0000",
        # No checkout, filters, signing or hooks from the upstream tree.
        "GIT_CONFIG_COUNT": "3",
        "GIT_CONFIG_KEY_0": "core.hooksPath",
        "GIT_CONFIG_VALUE_0": "/dev/null",
        "GIT_CONFIG_KEY_1": "commit.gpgSign",
        "GIT_CONFIG_VALUE_1": "false",
        "GIT_CONFIG_KEY_2": "i18n.commitEncoding",
        "GIT_CONFIG_VALUE_2": "UTF-8",
    }

    def run_git(*args):
        if guard is not None:
            guard()
        return command_runner(["git", *args], cwd=mirror, env=env, guard=guard, settings=settings)

    def git(*args):
        return run_git(*args).strip()

    def catalog_at(path, *, optional=False):
        entry = git("ls-tree", head, "--", path)
        if not entry and optional:
            return {}
        if not entry.startswith("100644 blob ") or not entry.endswith(f"\t{path}"):
            raise DomainError("SOURCE_INVALID", 409, "汉化目录必须包含普通 JSON 文件")
        try:
            value = json.loads(git("show", f"{head}:{path}"))
        except (ValueError, UnicodeError):
            raise DomainError("SOURCE_INVALID", 409, "源语言目录 JSON 无效") from None
        if not isinstance(value, dict):
            raise DomainError("SOURCE_INVALID", 409, "源语言目录不是 JSON 对象")
        return value

    with TemporaryDirectory(prefix="l10nflow-candidate-index-") as temp:
        env["GIT_INDEX_FILE"] = str(Path(temp) / "index")
        git("read-tree", head)
        for source_path, translations in sorted(catalogs.items()):
            if generic:
                destination = targets[source_path]
                entry = git("ls-tree", head, "--", source_path)
                if not entry.startswith("100644 blob ") or not entry.endswith(f"\t{source_path}"):
                    raise DomainError("SOURCE_INVALID", 409, "源语言文件必须是普通文件")
                if (
                    int(git("cat-file", "-s", f"{head}:{source_path}"))
                    > generic_catalog.MAX_CATALOG_BYTES
                ):
                    raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "语言文件超过大小限制")
                for parent in Path(destination).parents:
                    if str(parent) == ".":
                        break
                    existing = git("ls-tree", head, "--", str(parent))
                    if existing and not existing.startswith("040000 tree "):
                        raise DomainError("SOURCE_CONFLICT", 409, "目标语言目录被文件占用")
                existing = git("ls-tree", head, "--", destination)
                if existing and not existing.startswith("100644 blob "):
                    raise DomainError("SOURCE_CONFLICT", 409, "目标语言路径不是普通文件")
                content = generic_catalog.render(
                    source_path, run_git("show", f"{head}:{source_path}"), translations, locale
                )
                payload = Path(temp) / "catalog"
                payload.write_text(content, encoding="utf-8")
                blob = git("hash-object", "-w", "--no-filters", str(payload))
                git("update-index", "--add", "--cacheinfo", f"100644,{blob},{destination}")
                if rendered is not None:
                    rendered[destination] = content
                continue
            source = catalog_at(source_path)
            target_path = CATALOGS[source_path]
            target = catalog_at(target_path, optional=True)
            if not translations or any(
                not isinstance(key, str)
                or not KEY.fullmatch(key)
                or not isinstance(source.get(key), str)
                or not isinstance(text, str)
                or not text.strip()
                for key, text in translations.items()
            ):
                raise DomainError("SOURCE_CONFLICT", 409, "译文不属于锁定提交的语言目录")
            target.update(translations)
            payload = Path(temp) / "catalog.json"
            try:
                payload.write_text(
                    json.dumps(target, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                    encoding="utf-8",
                )
            except (ValueError, UnicodeError):
                raise DomainError("SOURCE_INVALID", 409, "译文目录编码无效") from None
            blob = git("hash-object", "-w", "--no-filters", str(payload))
            git("update-index", "--add", "--cacheinfo", f"100644,{blob},{target_path}")
            if rendered is not None:
                rendered[target_path] = payload.read_text(encoding="utf-8")
        if electron_update_url or disable_expo_ota:
            for path in source_rules.rewrite_paths(detected_update_sources):
                entry = git("ls-tree", head, "--", path)
                if not entry.startswith("100644 blob ") or not entry.endswith(f"\t{path}"):
                    continue
                if int(git("cat-file", "-s", f"{head}:{path}")) > source_rules.MAX_CONFIG_BYTES:
                    continue
                original = run_git("show", f"{head}:{path}")
                updated = source_rules.rewrite(
                    path,
                    original,
                    detected_update_sources,
                    electron_url=electron_update_url,
                    disable_expo=disable_expo_ota,
                )
                if updated == original:
                    continue
                if path in targets.values():
                    raise DomainError("SOURCE_CONFLICT", 409, "更新配置与语言目录目标冲突")
                payload = Path(temp) / "update-config"
                payload.write_bytes(updated.encode("utf-8"))
                blob = git("hash-object", "-w", "--no-filters", str(payload))
                git("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
                if rendered is not None:
                    rendered[path] = updated
        if strip_workflows or windows_version is not None:
            to_remove = []
            for entry in git("ls-tree", "-rz", head).split("\0"):
                if not entry:
                    continue
                _, separator, path = entry.partition("\t")
                if not separator:
                    raise DomainError("SOURCE_INVALID", 409, "Git 树记录无效")
                folded = path.casefold()
                if folded in (".github", ".github/workflows"):
                    raise DomainError("SOURCE_INVALID", 409, "上游工作流目录被文件占用")
                if folded.startswith(".github/workflows/"):
                    to_remove.append(path)
            # update-index --force-remove requires a work-tree path even though it only
            # removes entries from the index. Point it at our empty scratch directory.
            for start in range(0, len(to_remove), settings.git_index_batch_size):
                git(
                    f"--work-tree={temp}",
                    "--literal-pathspecs",
                    "update-index",
                    "--force-remove",
                    "--",
                    *to_remove[start : start + settings.git_index_batch_size],
                )
        if windows_packager_policy is not None:
            _apply_windows_compatibility(
                git,
                lambda oid: run_git("cat-file", "blob", oid),
                head,
                temp,
                windows_packager_policy,
                rendered,
            )
        if windows_version is not None:
            payload = Path(temp) / "workflow.yml"
            payload.write_text(
                render_workflow(windows_version, toolchains=settings.toolchains), encoding="utf-8"
            )
            blob = git("hash-object", "-w", "--no-filters", str(payload))
            git("update-index", "--add", "--cacheinfo", f"100644,{blob},{WORKFLOW_PATH}")
        tree = git("write-tree", *(["--missing-ok"] if orphan else []))
        return git(
            "commit-tree",
            tree,
            *([] if orphan else ["-p", head]),
            "-m",
            "Apply verified L10nFlow translations",
        )


def _git_commit_env(
    timestamp: int,
    settings: Settings,
    *,
    author_name: str | None = None,
    author_email: str | None = None,
) -> dict[str, str]:
    name = author_name or settings.git_commit_author_name
    email = author_email or settings.git_commit_author_email
    return {
        **_environment(),
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
        "GIT_AUTHOR_DATE": f"@{timestamp} +0000",
        "GIT_COMMITTER_DATE": f"@{timestamp} +0000",
        "GIT_CONFIG_COUNT": "3",
        "GIT_CONFIG_KEY_0": "core.hooksPath",
        "GIT_CONFIG_VALUE_0": "/dev/null",
        "GIT_CONFIG_KEY_1": "commit.gpgSign",
        "GIT_CONFIG_VALUE_1": "false",
        "GIT_CONFIG_KEY_2": "i18n.commitEncoding",
        "GIT_CONFIG_VALUE_2": "UTF-8",
    }


def _reconstruct_patch_commit(
    mirror: Path,
    head: str,
    files: dict[str, str],
    timestamp: int,
    *,
    guard=None,
    settings: Settings,
    snapshot_policy: dict | None = None,
) -> str:
    policy = snapshot_policy if snapshot_policy is not None else default_snapshot_policy()
    env = _git_commit_env(
        timestamp,
        settings,
        author_name=policy.get("git_commit_author_name"),
        author_email=policy.get("git_commit_author_email"),
    )

    def git(*args):
        if guard is not None:
            guard()
        return command_runner(
            ["git", *args], cwd=mirror, env=env, guard=guard, settings=settings
        ).strip()

    with TemporaryDirectory(prefix="l10nflow-upgrade-index-") as temp:
        env["GIT_INDEX_FILE"] = str(Path(temp) / "index")
        git("read-tree", head)
        raw_paths = command_runner(
            ["git", "ls-files", "-z"], cwd=mirror, env=env, guard=guard, settings=settings
        )
        workflows = [
            path
            for path in raw_paths.rstrip("\0").split("\0")
            if path and path.lower().startswith(".github/workflows/")
        ]
        for start in range(0, len(workflows), settings.git_index_batch_size):
            git(
                f"--work-tree={temp}",
                "--literal-pathspecs",
                "update-index",
                "--force-remove",
                "--",
                *workflows[start : start + settings.git_index_batch_size],
            )
        payload = Path(temp) / "patch-file"
        for path, content in sorted(files.items()):
            payload.write_bytes(content.encode("utf-8"))
            blob = git("hash-object", "-w", "--no-filters", str(payload))
            git("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
        tree = git("write-tree", "--missing-ok")
        return git("commit-tree", tree, "-m", "Apply verified L10nFlow translations")


def upgrade_windows_patch(
    encoded_patch: str,
    policy: str,
    *,
    repo: Path | None = None,
    head: str | None = None,
    timestamp: int | None = None,
    guard=None,
    settings: Settings | None = None,
    snapshot_policy: dict | None = None,
) -> tuple[str, str, str | None] | None:
    """Upgrade a frozen Windows translation_patch to the target packager policy when needed."""
    if policy not in WINDOWS_PACKAGER_LIMITS:
        return None
    try:
        files = json.loads(gzip.decompress(base64.b64decode(encoded_patch or "", validate=True)))
    except (ValueError, OSError, binascii.Error):
        return None
    if not isinstance(files, dict) or WINDOWS_PACKAGER not in files:
        return None
    settings = settings if settings is not None else Settings()
    script = files[WINDOWS_PACKAGER]
    if not isinstance(script, str):
        return None

    candidate_blobs: list[tuple[str, tuple[int, int]]] = []
    if repo is not None and head is not None:
        env = _git_commit_env(timestamp or 0, settings)
        entry = command_runner(
            ["git", "ls-tree", head, "--", WINDOWS_PACKAGER],
            cwd=repo,
            env=env,
            guard=guard,
            settings=settings,
        ).strip()
        prefix, separator, path = entry.partition("\t")
        fields = prefix.split()
        if separator and path == WINDOWS_PACKAGER and len(fields) == 3:
            limits = WINDOWS_PACKAGER_LIMITS[policy].get(fields[2])
            if limits is not None:
                candidate_blobs.append((fields[2], tuple(limits)))
    else:
        for blob, limits in WINDOWS_PACKAGER_LIMITS[policy].items():
            candidate_blobs.append((blob, tuple(limits)))

    updated_script = None
    for blob, (old_limit, target_limit) in candidate_blobs:
        target_decl = f"export const WINDOWS_PACKAGED_PAYLOAD_FILE_LIMIT = {target_limit};"
        if target_decl in script:
            return None
        prior_limits = {
            old_limit,
            *(
                other[blob][1]
                for other in WINDOWS_PACKAGER_LIMITS.values()
                if blob in other and other[blob][1] != target_limit
            ),
        }
        for prev_limit in prior_limits:
            prev_decl = f"export const WINDOWS_PACKAGED_PAYLOAD_FILE_LIMIT = {prev_limit};"
            if script.count(prev_decl) == 1:
                updated_script = script.replace(prev_decl, target_decl)
                break
        if updated_script is not None:
            break

    if updated_script is None:
        return None
    upgraded_files = {**files, WINDOWS_PACKAGER: updated_script}
    raw = json.dumps(
        upgraded_files, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    patch_bytes = gzip.compress(raw, mtime=0)
    new_encoded = base64.b64encode(patch_bytes).decode("ascii")
    new_sha256 = hashlib.sha256(patch_bytes).hexdigest()
    new_candidate_sha = (
        _reconstruct_patch_commit(
            repo,
            head,
            upgraded_files,
            timestamp,
            guard=guard,
            settings=settings,
            snapshot_policy=snapshot_policy,
        )
        if repo is not None and head is not None and timestamp is not None
        else None
    )
    return new_encoded, new_sha256, new_candidate_sha
