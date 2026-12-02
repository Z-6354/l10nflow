"""Bounded parallel collection of a version-pinned Kaggle APK."""

import json
import os
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from threading import Event
from urllib.parse import urlsplit

import httpx

from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings


def unavailable():
    return DomainError("KAGGLE_UNAVAILABLE", 503, "Kaggle 制品传输未完成", retryable=True)


def read_bounded(response, limit, guard):
    data = bytearray()
    for block in response.iter_raw():
        guard()
        if len(data) + len(block) > limit:
            raise ValueError
        data.extend(block)
    return data


def apk_url(
    owner, slug, token, guard, *, settings: Settings | None = None, client_factory=httpx.Client
):
    settings = settings or Settings()
    guard()
    try:
        with (
            client_factory(
                trust_env=False,
                timeout=settings.kaggle_http_timeout_seconds,
                follow_redirects=False,
            ) as client,
            client.stream(
                "POST",
                settings.kaggle_output_api_url,
                headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"},
                json={
                    "userName": owner,
                    "kernelSlug": slug,
                    "versionLabel": "v1",
                    "pageSize": settings.kaggle_output_page_size,
                },
            ) as response,
        ):
            response.raise_for_status()
            listing = json.loads(read_bounded(response, settings.kaggle_listing_max_bytes, guard))
        (address,) = [
            item["url"] for item in listing["files"] if item["fileName"] == "app-release.apk"
        ]
        parsed = urlsplit(address)
        url = httpx.URL(address)
        if (
            url.scheme != "https"
            or url.host != settings.kaggle_allowed_download_host
            or parsed.port not in (None, 443)
            or url.userinfo
            or url.path == "/"
            or "#" in address
            or any(c.isspace() or ord(c) < 32 for c in address)
        ):
            raise ValueError
        return url
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError, AttributeError):
        raise unavailable() from None


def download_apk(
    url,
    destination,
    size,
    guard,
    *,
    proxy=None,
    settings: Settings | None = None,
    client_factory=httpx.Client,
):
    """Write each verified range at its own offset with bounded concurrency."""
    settings = settings or Settings()
    with (
        destination.open("xb") as output,
        client_factory(
            proxy=proxy,
            trust_env=False,
            timeout=settings.kaggle_http_timeout_seconds,
            follow_redirects=False,
        ) as client,
        ThreadPoolExecutor(max_workers=settings.kaggle_download_concurrency) as workers,
    ):
        fd = output.fileno()
        stop = Event()

        def check():
            if stop.is_set():
                raise unavailable()
            guard()

        def fetch(start):
            end = min(start + settings.kaggle_download_chunk_bytes, size) - 1
            length = end - start + 1
            for _ in range(settings.kaggle_chunk_max_retries):
                check()
                try:
                    with client.stream(
                        "GET",
                        url,
                        headers={"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"},
                    ) as response:
                        if (
                            response.status_code != 206
                            or response.headers.get("content-range")
                            != f"bytes {start}-{end}/{size}"
                            or response.headers.get("content-encoding", "identity") != "identity"
                        ):
                            raise ValueError
                        data = read_bounded(response, length, check)
                    if len(data) != length:
                        raise ValueError
                except (httpx.HTTPError, ValueError):
                    continue
                check()
                if os.pwrite(fd, data, start) != length:
                    raise unavailable()
                return
            raise unavailable()

        offsets = iter(range(0, size, settings.kaggle_download_chunk_bytes))
        pending = set()
        try:
            while True:
                for _ in range(settings.kaggle_download_concurrency - len(pending)):
                    start = next(offsets, None)
                    if start is None:
                        break
                    pending.add(workers.submit(fetch, start))
                if not pending:
                    break
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for part in done:
                    part.result()
        finally:
            stop.set()
            for part in pending:
                part.cancel()
