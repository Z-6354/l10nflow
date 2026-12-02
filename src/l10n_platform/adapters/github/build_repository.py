"""Validate build repositories and register reviewed dispatch workflows."""

import base64
import hashlib
from urllib.parse import quote, urlencode

from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.adapters.github.trusted_hosted_workflow import WORKFLOWS
from l10n_platform.adapters.github.trusted_windows_workflow import DISPATCH_WORKFLOW, WORKFLOW_PATH
from l10n_platform.adapters.sources.git_https import SHA
from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings

# Reviewed templates superseded by checkout without submodule recursion.
PREVIOUS_DISPATCH_BLOBS = {
    "b961ee73db54237265a7013b64afd46a9ddd99fe",
    "ffb33c3c97ff2e507a9d4ffe8fabf885442e3c41",
    "8dd6604ceb533cd1e14c1dc4f01efbe038358d85",
    "5b6251aa2baf6ca64760b1fb357ea6f89551d4eb",
    "d4351c57ce1a69d539509011c6cea96cfd1f4d85",
    "8b5bd878ac7d260061ddfbddd1900a1370b97f56",
    "8955cb25b6d95ca369f937598bb61224ba86c4cf",
    "a56c2635f208ae83dfcd0c6b7847a9863c115a5d",
    "d47e6e344507fdb27defea92b1a633b84f4c0a6f",
    "b96ae9659dd27f2d91bf53bcb978a2804cf2d4ba",
    "334082905f3a41de8c9faef1f2144eb30ffc8150",
    "6740640b429bbcda65f6c1a5603718be6504ad28",
    "56a0a2933e2269d302a061209328c86379292239",
    "e22fef619aaba1988002d0f1db076679b01ad17e",
    "d1667c2c947180e3ff6fea12a98b0a96fc552ce8",
    "669398f3fc8df6c75d7bbdf7d11b94a8b2633b4d",
    "4f3ca7c1211992dac6aa755068768f9fdabe15bc",
    "67d517e86c9e674816e3346fcdc6d0941202d2dc",
    "b2d8950ac16ed0c54a5c89d3540f417e1474a2aa",
    "6453b60b572b2b92de76b62b5db9a504146032d8",
    "c9ad38013481654048d82d806bc1813d0fc17641",
    "8d26db921c052c99a2c2e31f807085c73e68352",
    "8a5a326d5b1eb1eeb67671b54e22793e1bf71522",
    "f4f9079dcc89fc0d0a8d69e293e6d74f57d683e6",
    "76dbf0ec486253e7e701209fc4eef1792833da52",
    "8d26db921c052c99a2c2e31f807085c73e68352d",
    "c2995a5adcf35e3675508ff9309aca367b926449",
    "56589bed651b65ae43022635d778686094204c8a",
}


WORKFLOW_PATHS = {
    platform: WORKFLOW_PATH
    if platform == "windows"
    else f".github/workflows/l10nflow-{platform}.yml"
    for platform in WORKFLOWS
}
TRUSTED_WORKFLOWS = {WORKFLOW_PATHS[platform]: workflow for platform, workflow in WORKFLOWS.items()}
LEGACY_PLATFORM_BLOBS = {
    "windows": "e22fef619aaba1988002d0f1db076679b01ad17e",
    "web": "d1667c2c947180e3ff6fea12a98b0a96fc552ce8",
    "linux": "c9ad38013481654048d82d806bc1813d0fc17641",
    "android": "56589bed651b65ae43022635d778686094204c8a",
}
# Templates shipped immediately before the build-time update source injection.
PRE_UPDATE_BLOBS = {
    "windows": "16a3fec0a4edd7cb6e17af3cb463f36120aa5de2",
    "web": "cd696e3fe8947580851a6ef8624084232d3d4c63",
    "linux": "c2d63bb2dd0acbcd64a232002d1577600192a2cb",
    "android": "8334d2560c027919c58b89b9046cc3de67e76ce9",
}
# Templates shipped before the snapshot policy was read from the dispatch lock.
PRE_SNAPSHOT_POLICY_BLOBS = {
    "windows": "69d66790ba999f1325acac06ff597c2a42b531d9",
    "web": "e47da02db68e2af4aedf6cf589943398333f4aa2",
    "linux": "5e0689628ffa787388a3025798b978fc85fe869b",
    "android": "608dae57784693dd89b2f03c34d0a3377156486f",
}
PREVIOUS_WORKFLOWS = {
    WORKFLOW_PATHS[platform]: {
        blob,
        PRE_UPDATE_BLOBS[platform],
        PRE_SNAPSHOT_POLICY_BLOBS[platform],
    }
    for platform, blob in LEGACY_PLATFORM_BLOBS.items()
}
PREVIOUS_WORKFLOWS[WORKFLOW_PATH].update(PREVIOUS_DISPATCH_BLOBS)
# Signed Android updates previously used a fixed release series and architecture.
PREVIOUS_WORKFLOWS[WORKFLOW_PATHS["android"]].add("ad20bc8a13ecbb065ad3a542a6a5fec3db17d748")


def _blob_sha(workflow):
    content = workflow.encode()
    return hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()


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
    workflow=DISPATCH_WORKFLOW,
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
    curated = {**(trusted_workflows or {}), workflow_path: workflow}
    expected = {path: _blob_sha(template) for path, template in curated.items()}
    history = PREVIOUS_WORKFLOWS
    if previous_blobs is not None:
        history = {**history, workflow_path: previous_blobs}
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


REGISTER_WORKFLOW = """
mutation RegisterWorkflow($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) { commit { oid } }
}
"""


def register_dispatch_workflow(
    client,
    repository,
    token,
    preflight,
    *,
    guard,
    workflow=DISPATCH_WORKFLOW,
    workflow_path=WORKFLOW_PATH,
):
    """Add the workflow only if the branch still points to its audited commit."""
    if preflight["dispatch_registered"]:
        return
    expected = preflight["default_branch_sha"]
    if not SHA.fullmatch(expected):
        raise DomainError("CONFIG_INVALID", 409, "构建仓默认分支锁无效")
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
