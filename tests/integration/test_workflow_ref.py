from unittest.mock import Mock

import pytest

from l10n_platform.adapters.github.workflow_ref import (
    BRANCH_RULESET,
    RULESET,
    trusted_workflow_tag,
)
from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings


@pytest.mark.parametrize(
    "scenario",
    [
        "existing",
        "create",
        "moved",
        "bypass",
        "unprotected",
        "same_name",
        "branch_creation_allowed",
    ],
)
def test_managed_workflow_ref_requires_an_active_non_bypass_ruleset(scenario):
    client = Mock()
    repo, head = "owner/builds", "a" * 40
    settings = Settings(workflow_ref_prefix="custom-build-")
    prefix = settings.workflow_ref_prefix
    name = prefix + head
    full = f"refs/tags/{name}"
    rule = {
        "id": 8,
        "name": RULESET,
        "target": "tag",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": [f"refs/tags/{prefix}*"], "exclude": []}},
        "rules": [{"type": "update"}, {"type": "deletion"}],
    }
    branch_rule = {
        **rule,
        "id": 9,
        "name": BRANCH_RULESET,
        "target": "branch",
        "conditions": {"ref_name": {"include": [f"refs/heads/{prefix}*"], "exclude": []}},
        "rules": [{"type": rule} for rule in ("creation", "update", "deletion")],
    }
    ref = {"ref": full, "object": {"type": "commit", "sha": head}}
    client.pages.side_effect = (
        [[], []] if scenario in {"create", "unprotected"} else [[rule], [branch_rule]]
    )
    if scenario == "create":
        client.json.side_effect = [
            rule,
            rule,
            branch_rule,
            branch_rule,
            None,
            None,
            {"ref": full},
            ref,
        ]
    elif scenario == "bypass":
        client.json.side_effect = [{**rule, "bypass_actors": [{"actor_type": "RepositoryRole"}]}]
    elif scenario == "branch_creation_allowed":
        client.json.side_effect = [rule, {**branch_rule, "rules": rule["rules"]}]
    elif scenario == "same_name":
        client.json.side_effect = [rule, branch_rule, {"ref": f"refs/heads/{name}"}]
    else:
        if scenario == "moved":
            ref["object"]["sha"] = "b" * 40
        client.json.side_effect = [rule, branch_rule, None, ref]
    if scenario in {"existing", "create"}:
        assert (
            trusted_workflow_tag(
                client,
                repo,
                "test",
                head,
                create=scenario == "create",
                guard=Mock(),
                settings=settings,
            )
            == name
        )
        if scenario == "create":
            assert client.json.call_args_list[6].kwargs["body"] == {"ref": full, "sha": head}
            created_branch_rule = client.json.call_args_list[2].kwargs["body"]
            assert created_branch_rule["bypass_actors"] == []
            assert {item["type"] for item in created_branch_rule["rules"]} >= {"creation"}
    else:
        with pytest.raises(DomainError) as caught:
            trusted_workflow_tag(
                client, repo, "test", head, create=False, guard=Mock(), settings=settings
            )
        assert caught.value.code == (
            "SOURCE_CONFLICT" if scenario in {"moved", "same_name"} else "CONFIG_BLOCKED"
        )
        assert all(call.args[0] != "POST" for call in client.json.call_args_list)


def test_unavailable_rulesets_report_configuration_block_before_writing():
    client = Mock()
    client.pages.side_effect = DomainError("CAPABILITY_MISSING", 409, "unavailable")
    with pytest.raises(DomainError) as error:
        trusted_workflow_tag(client, "owner/builds", "test", "a" * 40, create=True, guard=Mock())
    assert error.value.code == "WINDOWS_RULESETS_UNAVAILABLE"
    client.json.assert_not_called()
