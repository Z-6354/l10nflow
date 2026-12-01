import hashlib
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from l10n_platform.adapters.github.project_release import ProjectRelease
from l10n_platform.domain.errors import DomainError


def tag(order, slug="example"):
    return f"{slug}/v-l10nflow-{order:012d}-11111111-1111-1111-1111-111111111111"


@pytest.mark.parametrize("fail_upload", [False, True])
def test_release_switches_after_all_uploads_and_scopes_cleanup(fail_upload):
    client = Mock(base_url="https://api.github.com")
    old, current, orphan, unrelated = tag(2), tag(3), tag(1), tag(1, "another-project")
    client.pages.side_effect = [
        [
            {"id": 1, "tag_name": old, "draft": False},
            {"id": 9, "tag_name": unrelated, "draft": False},
        ],
        [],
    ]
    client.json.side_effect = [
        {"id": 2, "draft": True},
        {"id": 2, "draft": False},
        [{"ref": "refs/tags/" + t} for t in (current, orphan, unrelated, old)],
    ]
    assets = {}
    for filename in ("app.exe", "app.AppImage", "web.zip", "app.apk"):
        data = filename.encode()
        assets[filename] = BytesIO(data), len(data), hashlib.sha256(data).hexdigest()

    def transport(method, url, **kwargs):
        if method == "DELETE":
            return SimpleNamespace(status_code=204)
        digest = hashlib.sha256(b"".join(kwargs["content"])).hexdigest()
        if fail_upload and url.endswith("app.apk"):
            digest = "0" * 64
        return SimpleNamespace(status_code=201, json=lambda: {"digest": f"sha256:{digest}"})

    client.network.request.side_effect = transport
    publication = ProjectRelease(client, "owner/shared", "token", "example")
    if fail_upload:
        with pytest.raises(DomainError, match="ARTIFACT_MISMATCH"):
            publication.reconcile(current, "a" * 40, assets)
        assert [call.args[0] for call in client.json.call_args_list] == ["POST"]
        assert [call.args[0] for call in client.network.request.call_args_list] == ["POST"] * 4
        return

    publication.reconcile(current, "a" * 40, assets)
    writes = [
        (call[0], *call.args[:2])
        for call in client.mock_calls
        if call[0] in {"json", "network.request"}
    ]
    assert [(name, method) for name, method, _ in writes] == [
        ("json", "POST"),
        *([("network.request", "POST")] * 4),
        ("json", "PATCH"),
        ("network.request", "DELETE"),
        ("json", "GET"),
        ("network.request", "DELETE"),
        ("network.request", "DELETE"),
    ]
    assert [
        url.rsplit("/repos/owner/shared", 1)[1] for _, method, url in writes if method == "DELETE"
    ] == [
        "/releases/1",
        f"/git/refs/tags/{orphan}",
        f"/git/refs/tags/{old}",
    ]
    assert client.json.call_args_list[0].kwargs["body"]["target_commitish"] == "a" * 40


def test_older_candidate_cannot_replace_newer_public_release():
    client = Mock()
    client.pages.return_value = [{"id": 9, "tag_name": tag(3), "draft": False}]
    ProjectRelease(client, "owner/shared", "token", "example").reconcile(tag(2), "a" * 40, {})
    client.json.assert_not_called()
    client.network.request.assert_not_called()
