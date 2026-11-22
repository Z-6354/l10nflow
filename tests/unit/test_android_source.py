from pathlib import Path

import pytest

from l10n_platform.adapters.updates.android_source import AndroidUpdateConfig, patch_android_source
from l10n_platform.domain.errors import DomainError


def test_android_source_patch_injects_https_config_and_permission(tmp_path):
    manifest = tmp_path / "app/src/main/AndroidManifest.xml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        '<manifest xmlns:android="http://schemas.android.com/apk/res/android">'
        '<application android:label="App" /></manifest>'
    )
    result = patch_android_source(
        tmp_path,
        AndroidUpdateConfig(
            "https://l10nflow.example/projects/p/channels/android/arm64/stable.json"
        ),
    )
    assert "REQUEST_INSTALL_PACKAGES" in manifest.read_text()
    assert "FileProvider" in manifest.read_text()
    assert (tmp_path / "app/src/main/res/xml/l10nflow_paths.xml").is_file()
    assert Path(result["source"]).is_file()
    assert "https://l10nflow.example" in Path(result["config"]).read_text()


@pytest.mark.parametrize("url", ["http://example.test/feed", "https://user:pass@example.test/feed"])
def test_android_source_patch_rejects_unsafe_channel(url):
    with pytest.raises(DomainError):
        AndroidUpdateConfig(url).validate()
