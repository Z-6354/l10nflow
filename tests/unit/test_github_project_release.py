import hashlib
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from l10n_platform.adapters.github.project_release import ProjectRelease
from l10n_platform.domain.errors import DomainError

COMMIT = "a" * 40
REPO = "/repos/owner/shared"


def tag(order, slug="example"):
    return f"{slug}/v-l10nflow-{order:012d}-11111111-1111-1111-1111-111111111111"


@pytest.fixture
def github_release():
    client = Mock(base_url="https://api.github.com")
    current = {"id": 2, "tag_name": tag(3), "draft": True}
    old = {"id": 1, "tag_name": tag(2), "draft": False}
    unrelated = {"id": 9, "tag_name": tag(1, "another-project"), "draft": False}
    releases = [old, unrelated]
    refs = {f"refs/tags/{row['tag_name']}": "b" * 40 for row in releases}
    refs[f"refs/tags/{tag(1)}"] = "b" * 40
    uploaded, assets = {}, {}
    for name in ("app.exe", "app.AppImage", "web.zip", "app.apk"):
        data = name.encode()
        assets[name] = BytesIO(data), len(data), hashlib.sha256(data).hexdigest()

    def git_ref(ref):
        return {"ref": ref, "object": {"type": "commit", "sha": refs[ref]}}

    def pages(path, token):
        if path == f"{REPO}/releases":
            return releases.copy()
        assert path == f"{REPO}/releases/2/assets"
        return list(uploaded.values())

    def api(method, path, token, *, body=None, missing_ok=False):
        if method == "POST" and path == f"{REPO}/releases":
            assert body["target_commitish"] == COMMIT
            releases.append(current)
            return current.copy()
        if method == "POST" and path == f"{REPO}/git/refs":
            assert body["ref"] not in refs
            refs[body["ref"]] = body["sha"]
            return git_ref(body["ref"])
        if path == f"{REPO}/releases/2":
            if method == "PATCH":
                current.update(body)
            return current.copy()
        if path == f"{REPO}/git/ref/tags/{tag(3)}":
            ref = f"refs/tags/{tag(3)}"
            return git_ref(ref) if ref in refs else None
        assert path == f"{REPO}/git/matching-refs/tags/example/"
        return [git_ref(ref) for ref in refs]

    def transport(method, url, **kwargs):
        if method == "DELETE":
            return SimpleNamespace(status_code=204)
        name = url.split("name=", 1)[1]
        data = b"".join(kwargs["content"])
        row = {
            "name": name,
            "size": len(data),
            "state": "uploaded",
            "digest": f"sha256:{hashlib.sha256(data).hexdigest()}",
        }
        uploaded[name] = row
        return SimpleNamespace(status_code=201, json=lambda: row)

    client.pages.side_effect = pages
    client.json.side_effect = api
    client.network.request.side_effect = transport
    return SimpleNamespace(
        client=client,
        current=current,
        releases=releases,
        refs=refs,
        uploaded=uploaded,
        assets=assets,
        publication=ProjectRelease(client, "owner/shared", "token", "example"),
    )


def deleted(client):
    return [
        call.args[1].split(REPO, 1)[1]
        for call in client.network.request.call_args_list
        if call.args[0] == "DELETE"
    ]


def test_release_reads_back_draft_and_public_before_scoped_cleanup(github_release):
    g = github_release
    g.publication.reconcile(tag(3), COMMIT, g.assets)
    assert deleted(g.client) == [
        "/releases/1",
        f"/git/refs/tags/{tag(2)}",
        f"/git/refs/tags/{tag(1)}",
    ]
    calls = [(call[0], *call.args[:2]) for call in g.client.mock_calls]
    draft, published = [
        idx for idx, call in enumerate(calls) if call == ("json", "GET", f"{REPO}/releases/2")
    ]
    patch = calls.index(("json", "PATCH", f"{REPO}/releases/2"))
    create_tag = calls.index(("json", "POST", f"{REPO}/git/refs"))
    first_delete = calls.index(
        ("network.request", "DELETE", f"https://api.github.com{REPO}/releases/1")
    )
    assert draft < create_tag < patch < published < first_delete
    tag_read = ("json", "GET", f"{REPO}/git/ref/tags/{tag(3)}")
    asset_read = ("pages", f"{REPO}/releases/2/assets", "token")
    assert tag_read in calls[create_tag + 1 : patch]
    assert tag_read in calls[patch + 1 : first_delete]
    assert asset_read in calls[draft + 1 : patch]
    assert asset_read in calls[published + 1 : first_delete]


@pytest.mark.parametrize("draft", [True, False])
@pytest.mark.parametrize("fault", ["wrong_tag", "missing_asset", "bad_digest", "bad_size"])
def test_release_refuses_cleanup_when_remote_readback_differs(github_release, draft, fault):
    g = github_release
    g.current["draft"] = draft
    g.releases.append(g.current)
    g.refs[f"refs/tags/{tag(3)}"] = "b" * 40 if fault == "wrong_tag" else COMMIT
    for name, (_, size, sha256) in g.assets.items():
        g.uploaded[name] = {
            "name": name,
            "size": size,
            "digest": f"sha256:{sha256}",
            "state": "uploaded",
        }
    original = g.client.pages.side_effect
    reads = 0

    def pages(path, token):
        nonlocal reads
        rows = original(path, token)
        if path.endswith("/assets"):
            reads += 1
            if reads > int(draft):
                if fault == "missing_asset":
                    return rows[1:]
                if fault == "bad_digest":
                    return [{**rows[0], "digest": "sha256:" + "0" * 64}, *rows[1:]]
                if fault == "bad_size":
                    return [{**rows[0], "size": 0}, *rows[1:]]
        return rows

    g.client.pages.side_effect = pages
    code = "SOURCE_CONFLICT" if fault == "wrong_tag" else "ARTIFACT_MISMATCH"
    with pytest.raises(DomainError, match=code):
        g.publication.reconcile(tag(3), COMMIT, g.assets)
    assert deleted(g.client) == []
    assert all(call.args[0] != "PATCH" for call in g.client.json.call_args_list)


def test_release_reads_status_after_patch_before_cleanup(github_release):
    g = github_release
    api = g.client.json.side_effect

    def delayed_patch(method, path, token, **kwargs):
        if method == "PATCH":
            return {**g.current, "draft": False}
        return api(method, path, token, **kwargs)

    g.client.json.side_effect = delayed_patch
    with pytest.raises(DomainError, match="SOURCE_CONFLICT"):
        g.publication.reconcile(tag(3), COMMIT, g.assets)
    assert deleted(g.client) == []


def test_published_retry_verifies_assets_before_resuming_cleanup(github_release):
    g = github_release
    g.publication.reconcile(tag(3), COMMIT, g.assets)
    g.client.reset_mock()
    g.publication.reconcile(tag(3), COMMIT, g.assets)
    assert [call.args[0] for call in g.client.json.call_args_list] == ["GET"] * 3
    assert deleted(g.client) == [
        "/releases/1",
        f"/git/refs/tags/{tag(2)}",
        f"/git/refs/tags/{tag(1)}",
    ]


def test_older_candidate_cannot_replace_newer_public_release():
    client = Mock()
    client.pages.return_value = [{"id": 9, "tag_name": tag(3), "draft": False}]
    ProjectRelease(client, "owner/shared", "token", "example").reconcile(tag(2), COMMIT, {})
    client.json.assert_not_called()
    client.network.request.assert_not_called()
