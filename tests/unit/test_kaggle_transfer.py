import json
from collections import Counter
from threading import Barrier, Lock

import httpx
import pytest

from l10n_platform.adapters import kaggle_transfer as transfer
from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings


def client_factory(handler):
    def create(**kwargs):
        return httpx.Client(transport=httpx.MockTransport(handler), **kwargs)

    return create


class Body(httpx.SyncByteStream):
    def __init__(self, data):
        self.data = data

    def __iter__(self):
        yield self.data


def test_parallel_ranges_retry_only_failed_part(tmp_path):
    settings = Settings(
        kaggle_download_chunk_bytes=4, kaggle_download_concurrency=2, kaggle_chunk_max_retries=2
    )
    payload = b"abcdefghij"
    requests = Counter()
    lock = Lock()
    active = Barrier(2, timeout=5)

    def serve(request):
        assert "Authorization" not in request.headers
        start, end = map(int, request.headers["Range"].removeprefix("bytes=").split("-"))
        with lock:
            requests[start] += 1
            attempt = requests[start]
        if start < 8 and attempt == 1:
            active.wait()
        if start == 4 and attempt == 1:
            return httpx.Response(503)
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(payload)}"},
            stream=Body(payload[start : end + 1]),
        )

    target = tmp_path / "apk"
    transfer.download_apk(
        "https://www.kaggleusercontent.com/fixture",
        target,
        len(payload),
        lambda: None,
        settings=settings,
        client_factory=client_factory(serve),
    )
    assert target.read_bytes() == payload
    assert requests == {0: 1, 4: 2, 8: 1}


@pytest.mark.parametrize(
    "status, range_header, body",
    [(200, "bytes 0-2/3", b"abc"), (206, "bytes 1-3/4", b"abc"), (206, "bytes 0-2/3", b"abcd")],
)
def test_rejects_invalid_or_oversize_ranges(tmp_path, status, range_header, body):
    def serve(request):
        return httpx.Response(status, headers={"Content-Range": range_header}, stream=Body(body))

    target = tmp_path / "apk"
    with pytest.raises(DomainError, match="KAGGLE_UNAVAILABLE"):
        transfer.download_apk(
            "https://www.kaggleusercontent.com/fixture",
            target,
            3,
            lambda: None,
            client_factory=client_factory(serve),
        )
    assert target.stat().st_size == 0


@pytest.mark.parametrize("host", ["cdn.example.test", "cdn.example.test.invalid"])
def test_listing_pins_version_and_limits_destination(host):
    settings = Settings(
        kaggle_output_api_url="https://api.example.test/list",
        kaggle_allowed_download_host="cdn.example.test",
        kaggle_output_page_size=7,
    )

    def serve(request):
        assert str(request.url) == settings.kaggle_output_api_url
        assert request.headers["Authorization"] == "Bearer fixture"
        assert json.loads(request.content)["versionLabel"] == "v1"
        assert json.loads(request.content)["pageSize"] == 7
        result = {"files": [{"fileName": "app-release.apk", "url": f"https://{host}/fixture"}]}
        return httpx.Response(200, stream=Body(json.dumps(result).encode()))

    def locate():
        return transfer.apk_url(
            "owner",
            "slug",
            "fixture",
            lambda: None,
            settings=settings,
            client_factory=client_factory(serve),
        )

    if host == settings.kaggle_allowed_download_host:
        assert locate().host == host
    else:
        with pytest.raises(DomainError, match="KAGGLE_UNAVAILABLE"):
            locate()


def test_deadline_checked_before_buffering_slow_stream(tmp_path):
    reads = []

    class SlowBody(httpx.SyncByteStream):
        def __iter__(self):
            for part in (b"a", b"b", b"c"):
                reads.append(part)
                yield part

    def guard():
        if reads:
            raise DomainError("BUILD_INVALID", 409, "deadline expired")

    def serve(request):
        return httpx.Response(206, headers={"Content-Range": "bytes 0-2/3"}, stream=SlowBody())

    target = tmp_path / "apk"
    with pytest.raises(DomainError, match="BUILD_INVALID"):
        transfer.download_apk(
            "https://www.kaggleusercontent.com/fixture",
            target,
            3,
            guard,
            client_factory=client_factory(serve),
        )
    assert reads == [b"a"]
    assert target.stat().st_size == 0
