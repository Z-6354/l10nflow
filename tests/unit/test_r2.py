from types import SimpleNamespace

from pydantic import SecretStr

from l10n_platform.adapters.storage.r2 import R2Client


def test_r2_is_configuration_driven_and_builds_public_key():
    client = R2Client(
        SimpleNamespace(
            r2_endpoint="https://object.example",
            r2_bucket="bucket",
            r2_access_key_id="key",
            r2_secret_access_key=SecretStr("secret"),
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
        SimpleNamespace(
            r2_endpoint=None,
            r2_bucket=None,
            r2_access_key_id=None,
            r2_secret_access_key=None,
            r2_public_base_url=None,
            r2_prefix="flow",
        )
    )
    assert not client.enabled
