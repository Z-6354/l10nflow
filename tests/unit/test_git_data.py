import httpx

from l10n_platform.adapters.github.git_data import GithubGitData


class Network:
    def __init__(self):
        self.calls = []

    def request(self, method, url, json=None):
        self.calls.append((method, url, json))
        if method == "GET":
            return httpx.Response(
                404 if len(self.calls) == 4 else 200, json={"object": {"sha": "d" * 40}}
            )
        return httpx.Response(201, json={"sha": "a" * 40})


def test_git_data_candidate_sequence_is_configurable():
    network = Network()
    api = GithubGitData(network, "https://api.example")
    assert api.blob("owner/repo", "text") == "a" * 40
    api.tree(
        "owner/repo", "b" * 40, [{"path": "x", "mode": "100644", "type": "blob", "sha": "a" * 40}]
    )
    api.commit("owner/repo", "candidate", "c" * 40, "b" * 40)
    api.update_ref("owner/repo", "heads/main", "d" * 40)
    assert all(url.startswith("https://api.example/") for _, url, _ in network.calls)


def test_ref_readback_404_is_retryable():
    from l10n_platform.domain.errors import DomainError

    class Missing(Network):
        def request(self, method, url, json=None):
            if method == "GET":
                return httpx.Response(404, json={})
            return httpx.Response(201, json={"sha": "a" * 40})

    try:
        GithubGitData(Missing(), "https://api.example").update_ref("o/r", "heads/x", "d" * 40)
    except DomainError as error:
        assert error.retryable


def test_ref_readback_different_sha_is_conflict():
    from l10n_platform.domain.errors import DomainError

    class Different(Network):
        def request(self, method, url, json=None):
            if method == "GET":
                return httpx.Response(200, json={"object": {"sha": "e" * 40}})
            return httpx.Response(201, json={"sha": "a" * 40})

    try:
        GithubGitData(Different(), "https://api.example").update_ref("o/r", "heads/x", "d" * 40)
    except DomainError as error:
        assert not error.retryable
