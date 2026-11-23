import httpx

from l10n_platform.adapters.github.incremental import GithubIncrementalSource


def test_incremental_head_uses_etag_and_supports_304():
    calls = []

    class Network:
        def request(self, method, url, headers=None):
            calls.append((url, headers))
            return httpx.Response(304, headers={})

    result = GithubIncrementalSource(Network(), "https://api.example").head("o/r", "main", '"old"')
    assert result.not_modified and calls[0][1]["If-None-Match"] == '"old"'
