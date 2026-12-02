"""Validate build repositories and register reviewed dispatch workflows."""

import base64
import hashlib
from urllib.parse import quote, urlencode

import yaml

from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.adapters.github.trusted_hosted_workflow import (
    BUILD_KINDS,
    render_hosted_workflow,
)
from l10n_platform.adapters.github.trusted_windows_workflow import WORKFLOW_PATH
from l10n_platform.adapters.sources.git_https import SHA
from l10n_platform.domain.errors import DomainError
from l10n_platform.package_data import read_data, template_text
from l10n_platform.settings import Settings
from l10n_platform.toolchains import Toolchains, default_toolchains

WORKFLOW_PATHS = {
    platform: WORKFLOW_PATH
    if platform == "windows"
    else f".github/workflows/l10nflow-{platform}.yml"
    for platform in BUILD_KINDS
}


def trusted_workflows(toolchains: Toolchains) -> dict[str, str]:
    return {
        path: render_hosted_workflow(platform, toolchains)
        for platform, path in WORKFLOW_PATHS.items()
    }


TRUSTED_WORKFLOWS = trusted_workflows(default_toolchains())


def _load_legacy_blobs():
    # This allowlist ships with the program and is independent of operator overrides.
    entries = yaml.safe_load(
        read_data("_legacy-workflow-blobs.yaml", "config/legacy-workflow-blobs.yaml")
    )
    if not isinstance(entries, dict) or entries.keys() != {*WORKFLOW_PATHS, "previous_dispatch"}:
        raise ValueError("Invalid legacy workflow blob allowlist")
    if any(
        not isinstance(blobs, list)
        or any(not isinstance(blob, str) or not SHA.fullmatch(blob) for blob in blobs)
        for blobs in entries.values()
    ):
        raise ValueError("Invalid legacy workflow blob SHA")
    return {key: frozenset(blobs) for key, blobs in entries.items()}


def _blob_sha(workflow):
    content = workflow.encode()
    return hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()


_legacy_blobs = _load_legacy_blobs()
PREVIOUS_DISPATCH_BLOBS = _legacy_blobs["previous_dispatch"]
PREVIOUS_WORKFLOWS = {
    path: _legacy_blobs[platform] | {_blob_sha(TRUSTED_WORKFLOWS[path])}
    for platform, path in WORKFLOW_PATHS.items()
}
PREVIOUS_WORKFLOWS[WORKFLOW_PATH] |= PREVIOUS_DISPATCH_BLOBS


def check_build_repository(
    client,
    repository,
    token,
    *,
    repository_id,
    source_repository_ids,
    allow_dispatch=False,
    allow_public=False,
    require_public=False,
    workflow=None,
    previous_blobs=None,
    workflow_path=WORKFLOW_PATH,
    trusted_workflows=None,
    settings: Settings | None = None,
):
    """Reject the localization mirror and default-branch or registered foreign workflows.

    The operator must also restrict writers to this dedicated repository and configure it
    without repository, organization, or environment secrets exposed to the build.
    This snapshot is a preflight, not a repository lock or a sandbox for build code.
    """
    repo = repository_name(f"https://github.com/{repository}")
    if (
        repo is None
        or repo != repository.casefold()
        or type(repository_id) is not int
        or repository_id <= 0
        or repository_id in source_repository_ids
    ):
        raise DomainError("CONFIG_INVALID", 409, "Windows 构建必须使用独立构建仓库")
    base = f"/repos/{repo}"
    info = client.json("GET", base, token)
    if (
        not isinstance(info, dict)
        or type(info.get("id")) is not int
        or info["id"] != repository_id
        or not isinstance(info.get("full_name"), str)
        or info["full_name"].casefold() != repo
        or not (
            info.get("private") is True or (allow_public and info.get("visibility") == "public")
        )
        or (require_public and info.get("visibility") != "public")
        or info.get("archived") is not False
        or info.get("disabled") is not False
    ):
        raise DomainError("CONFIG_BLOCKED", 409, "Windows 构建仓库身份或可见性未通过核验")
    settings = settings if settings is not None else Settings()
    branch = info.get("default_branch")
    if (
        not isinstance(branch, str)
        or not branch
        or branch.startswith(("l10nflow/candidate/", "projects/", settings.workflow_ref_prefix))
    ):
        raise DomainError("CONFIG_BLOCKED", 409, "构建仓库必须有独立的默认分支")
    ref = quote(f"refs/heads/{branch}", safe="")
    head = client.json("GET", f"{base}/commits/{ref}", token)
    sha = head.get("sha") if isinstance(head, dict) else None
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise DomainError("CONFIG_BLOCKED", 409, "无法锁定构建仓库默认分支")
    query = urlencode({"ref": sha})
    paths = client.json("GET", f"{base}/contents/.github/workflows?{query}", token, missing_ok=True)
    if workflow is None:
        workflow = render_hosted_workflow("windows", settings.toolchains)
    curated = {**(trusted_workflows or {}), workflow_path: workflow}
    expected = {path: _blob_sha(template) for path, template in curated.items()}
    history = {path: set(blobs) for path, blobs in PREVIOUS_WORKFLOWS.items()}
    if previous_blobs is not None:
        history[workflow_path] = set(previous_blobs)
    for key, blobs in (getattr(settings, "legacy_workflow_blobs", None) or {}).items():
        target_path = WORKFLOW_PATHS.get(key, key)
        if target_path in expected:
            for blob in blobs:
                if not isinstance(blob, str) or not SHA.fullmatch(blob):
                    raise DomainError("CONFIG_INVALID", 422, "legacy_workflow_blobs 含无效 SHA")
                history.setdefault(target_path, set()).add(blob)
    pinned_paths = {}
    if paths is not None and paths != []:
        if not allow_dispatch or not isinstance(paths, list):
            raise DomainError("CONFIG_BLOCKED", 409, "构建仓默认分支含未批准的工作流")
        for entry in paths:
            path = entry.get("path") if isinstance(entry, dict) else None
            blob = entry.get("sha") if isinstance(entry, dict) else None
            if (
                not isinstance(path, str)
                or path not in expected
                or path in pinned_paths
                or entry.get("type") != "file"
                or not isinstance(blob, str)
                or not SHA.fullmatch(blob)
                or (blob != expected[path] and blob not in history.get(path, ()))
            ):
                raise DomainError("CONFIG_BLOCKED", 409, "构建仓默认分支含未批准的工作流")
            pinned_paths[path] = blob
    # One bounded page suffices only when the count proves it is complete.
    response = client.json(
        "GET", f"{base}/actions/workflows?per_page={settings.github_per_page}&page=1", token
    )
    rows = response.get("workflows") if isinstance(response, dict) else None
    total = response.get("total_count") if isinstance(response, dict) else None
    if not isinstance(rows, list) or type(total) is not int or total != len(rows):
        raise DomainError("CONFIG_BLOCKED", 409, "无法核验完整的构建仓库工作流列表")
    active = {}
    workflow_ids = set()
    for entry in rows:
        path = entry.get("path") if isinstance(entry, dict) else None
        workflow_id = entry.get("id") if isinstance(entry, dict) else None
        if (
            not isinstance(path, str)
            or path not in expected
            or path in active
            or (trusted_workflows is not None and path not in pinned_paths)
            or type(workflow_id) is not int
            or workflow_id <= 0
            or workflow_id in workflow_ids
            or entry.get("state") != "active"
        ):
            raise DomainError("CONFIG_BLOCKED", 409, "构建仓存在非预期或未启用的工作流")
        active[path] = workflow_id
        workflow_ids.add(workflow_id)
    result = {"repository_id": repository_id, "default_branch_sha": sha}
    if allow_dispatch:
        result.update(
            default_branch=branch,
            dispatch_registered=pinned_paths.get(workflow_path) == expected[workflow_path],
            dispatch_upgrade_allowed=(
                workflow_path in pinned_paths
                and pinned_paths[workflow_path] != expected[workflow_path]
            ),
        )
    if workflow_path in active:
        result["workflow_id"] = active[workflow_path]
    return result


REGISTER_WORKFLOW = template_text("graphql/register-workflow.graphql")


def register_dispatch_workflow(
    client,
    repository,
    token,
    preflight,
    *,
    guard,
    workflow=None,
    workflow_path=WORKFLOW_PATH,
    settings: Settings | None = None,
):
    """Add the workflow only if the branch still points to its audited commit."""
    if preflight["dispatch_registered"]:
        return
    expected = preflight["default_branch_sha"]
    if not SHA.fullmatch(expected):
        raise DomainError("CONFIG_INVALID", 409, "构建仓默认分支锁无效")
    if workflow is None:
        workflow = render_hosted_workflow("windows", (settings or Settings()).toolchains)
    guard()
    response = client.json(
        "POST",
        "/graphql",
        token,
        body={
            "query": REGISTER_WORKFLOW,
            "variables": {
                "input": {
                    "branch": {
                        "repositoryNameWithOwner": repository,
                        "branchName": preflight["default_branch"],
                    },
                    "expectedHeadOid": expected,
                    "message": {"headline": "Register trusted L10nFlow dispatch workflow"},
                    "fileChanges": {
                        "additions": [
                            {
                                "path": workflow_path,
                                "contents": base64.b64encode(workflow.encode()).decode("ascii"),
                            }
                        ]
                    },
                }
            },
        },
    )
    guard()
    data = response.get("data") if isinstance(response, dict) else None
    result = data.get("createCommitOnBranch") if isinstance(data, dict) else None
    commit = result.get("commit") if isinstance(result, dict) else None
    oid = commit.get("oid") if isinstance(commit, dict) else None
    if not isinstance(oid, str) or not SHA.fullmatch(oid) or response.get("errors"):
        raise DomainError("CONFIG_BLOCKED", 409, "构建仓分支已变更或无登记权限，请重新预检")
    return oid
