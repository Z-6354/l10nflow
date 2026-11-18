import pytest

from l10n_platform.adapters.github.client import GithubClient
from l10n_platform.domain.errors import DomainError


def client_with(permissions, repository_permissions):
    client = GithubClient(network=None)
    calls = []

    def fake_json(method, path, token, *, body=None, missing_ok=False):
        calls.append((method, path, body))
        if path.endswith("/access_tokens"):
            return {"token": "installation-token", "permissions": permissions}
        return {
            "id": 1462497571,
            "private": True,
            "full_name": "Z-6354/t3code-localization",
            "permissions": repository_permissions,
        }

    client.json = fake_json
    return client, calls


def test_verify_repository_accepts_installation_contents_write():
    client, calls = client_with({"contents": "write"}, {"push": False, "pull": False})
    assert (
        client.verify_repository("Z-6354", "t3code-localization", 1462497571, 183227464, "app-jwt")
        == "installation-token"
    )
    assert calls[0][0:2] == ("POST", "/app/installations/183227464/access_tokens")
    assert calls[0][2] == {"repository_ids": [1462497571]}
    assert calls[1][0:2] == ("GET", "/repos/Z-6354/t3code-localization")


def test_verify_repository_rejects_without_push_capability():
    client, _ = client_with({"contents": "read"}, {"push": False, "pull": True})
    with pytest.raises(DomainError) as error:
        client.verify_repository("Z-6354", "t3code-localization", 1462497571, 183227464, "app-jwt")
    assert error.value.code == "CAPABILITY_MISSING"


def test_verify_repository_rejects_explicit_read_even_if_push_true():
    client, _ = client_with({"contents": "read"}, {"push": True})
    with pytest.raises(DomainError) as error:
        client.verify_repository("Z-6354", "t3code-localization", 1462497571, 183227464, "app-jwt")
    assert error.value.code == "CAPABILITY_MISSING"


def test_verify_repository_uses_push_when_contents_metadata_is_missing():
    client, _ = client_with({}, {"push": True})
    assert (
        client.verify_repository("Z-6354", "t3code-localization", 1462497571, 183227464, "app-jwt")
        == "installation-token"
    )
    client, _ = client_with({}, {"push": False})
    with pytest.raises(DomainError):
        client.verify_repository("Z-6354", "t3code-localization", 1462497571, 183227464, "app-jwt")
