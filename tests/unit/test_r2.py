from urllib.parse import parse_qs, urlsplit

import httpx

from l10n_platform.adapters.storage.r2 import R2Client
from l10n_platform.settings import Settings


def test_r2_is_configuration_driven_and_builds_public_key():
    client = R2Client(
        Settings(
            r2_endpoint="https://object.example",
            r2_bucket="bucket",
            r2_access_key_id="key",
            r2_secret_access_key="secret",
            r2_public_base_url="https://download.example",
            r2_prefix="flow",
        )
    )
    assert client.enabled
    assert (
        client.public_url("flow/artifacts/sha256/abc/app.apk")
        == "https://download.example/flow/artifacts/sha256/abc/app.apk"
    )


def test_r2_disabled_without_credentials():
    client = R2Client(
        Settings(
            r2_endpoint=None,
            r2_bucket=None,
            r2_access_key_id=None,
            r2_secret_access_key=None,
            r2_public_base_url=None,
            r2_prefix="flow",
        )
    )
    assert not client.enabled


def test_r2_uses_configured_signing_and_cache_settings():
    settings = Settings(
        r2_endpoint="https://object.example",
        r2_bucket="bucket",
        r2_access_key_id="key",
        r2_secret_access_key="secret",
        r2_public_base_url="https://download.example",
        r2_region="test-region",
        r2_timeout_seconds=7,
        r2_cache_control="no-cache",
        r2_presign_ttl_seconds=42,
    )
    with R2Client(settings).http as http:
        assert http.timeout.read == 7
    received = []

    def handle(request):
        received.append(request)
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = R2Client(settings, client=http)
        client.put_object("abc", b"payload")
        url, headers = client.presign_put("abc")
        assert headers == {"content-type": "application/octet-stream"}
        query = parse_qs(urlsplit(url).query)
    assert received[0].headers["cache-control"] == "no-cache"
    assert "/test-region/s3/aws4_request" in received[0].headers["authorization"]
    assert query["X-Amz-Expires"] == ["42"]
    assert query["X-Amz-Credential"][0].endswith("/test-region/s3/aws4_request")
