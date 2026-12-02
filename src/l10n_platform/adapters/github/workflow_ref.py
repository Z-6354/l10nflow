"""Create and verify a non-movable tag for a trusted Actions workflow commit."""

from l10n_platform.adapters.sources.git_https import SHA
from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings

RULESET = "L10nFlow immutable workflow refs"
RULES = {"update", "deletion"}
BRANCH_RULESET = "L10nFlow reserved workflow branch names"
BRANCH_RULES = {"creation", "update", "deletion"}


def _blocked():
    return DomainError(
        "CONFIG_BLOCKED", 409, "构建仓必须支持无绕过权限的不可变工作流标签及保留分支名称"
    )


def _ruleset(client, repo, token, target, *, create, guard, prefix):
    name, namespace, rules = (
        (RULESET, "tags", RULES) if target == "tag" else (BRANCH_RULESET, "heads", BRANCH_RULES)
    )
    scope = {"include": [f"refs/{namespace}/{prefix}*"], "exclude": []}
    base = f"/repos/{repo}/rulesets"
    try:
        rows = client.pages(base + f"?includes_parents=false&targets={target}", token)
    except DomainError as error:
        if error.code != "CAPABILITY_MISSING":
            raise
        raise DomainError(
            "WINDOWS_RULESETS_UNAVAILABLE", 409, "GitHub 未向构建仓提供 Rulesets 访问权限"
        ) from None
    matches = [row for row in rows if row.get("name") == name]
    if not matches and create:
        guard()
        try:
            matches = [
                client.json(
                    "POST",
                    base,
                    token,
                    body={
                        "name": name,
                        "target": target,
                        "enforcement": "active",
                        "bypass_actors": [],
                        "conditions": {"ref_name": scope},
                        "rules": [{"type": value} for value in sorted(rules)],
                    },
                )
            ]
        except DomainError as error:
            if error.code != "REPOSITORY_CONFLICT":
                raise
            # Another project may have installed the shared repository ruleset first.
            rows = client.pages(base + f"?includes_parents=false&targets={target}", token)
            matches = [row for row in rows if row.get("name") == name]
    if len(matches) != 1 or type(matches[0].get("id")) is not int:
        raise _blocked()
    rule = client.json("GET", f"{base}/{matches[0]['id']}", token)
    if (
        rule.get("target") != target
        or rule.get("enforcement") != "active"
        or rule.get("bypass_actors") != []
        or (rule.get("conditions") or {}).get("ref_name") != scope
        or not {row.get("type") for row in rule.get("rules", [])} >= rules
    ):
        raise _blocked()


def trusted_workflow_tag(client, repo, token, head, *, create, guard, settings=None):
    settings = settings if settings is not None else Settings()
    prefix = settings.workflow_ref_prefix
    if not isinstance(head, str) or not SHA.fullmatch(head):
        raise _blocked()
    guard()
    _ruleset(client, repo, token, "tag", create=create, guard=guard, prefix=prefix)
    # GitHub's dispatch API accepts short branch or tag names. Reserve the full
    # corresponding branch namespace before proving that no same-name branch exists.
    _ruleset(client, repo, token, "branch", create=create, guard=guard, prefix=prefix)
    name = prefix + head
    base = f"/repos/{repo}/git"
    if client.json("GET", f"{base}/ref/heads/{name}", token, missing_ok=True) is not None:
        raise DomainError("SOURCE_CONFLICT", 409, "工作流标签与现有分支同名，拒绝触发")
    ref = client.json("GET", f"{base}/ref/tags/{name}", token, missing_ok=True)
    full = f"refs/tags/{name}"
    if ref is None and create:
        guard()
        try:
            client.json("POST", f"{base}/refs", token, body={"ref": full, "sha": head})
        except DomainError as error:
            if error.code != "REPOSITORY_CONFLICT":
                raise
        ref = client.json("GET", f"{base}/ref/tags/{name}", token, missing_ok=True)
    if (
        not isinstance(ref, dict)
        or ref.get("ref") != full
        or (ref.get("object") or {}).get("type") != "commit"
        or ref["object"].get("sha") != head
    ):
        raise DomainError("SOURCE_CONFLICT", 409, "不可变构建工作流标签已变化或不存在")
    guard()
    return name
