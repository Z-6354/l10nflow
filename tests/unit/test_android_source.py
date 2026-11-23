import xml.etree.ElementTree as ET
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
    assert "T3 Code中文版" in Path(result["config"]).read_text()
    kotlin = Path(result["source"]).read_text()
    assert "JSONObject.quote" not in kotlin
    assert "ch.code > 0x7f" not in kotlin
    assert "private fun quote" in kotlin
    assert "instanceFollowRedirects = false" in kotlin
    assert "manifest too large" in kotlin
    assert "1048576" in kotlin
    assert "2147483648" in kotlin


def test_android_source_updates_existing_app_name_without_duplicate(tmp_path):
    manifest = tmp_path / "app/src/main/AndroidManifest.xml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        '<manifest xmlns:android="http://schemas.android.com/apk/res/android">'
        "<application /></manifest>"
    )
    values = tmp_path / "app/src/main/res/values"
    values.mkdir(parents=True)
    (values / "strings.xml").write_text(
        '<resources><string name="app_name">Old</string></resources>'
    )
    result = patch_android_source(tmp_path, AndroidUpdateConfig("https://example.test/feed"))
    values_root = tmp_path / "app/src/main/res/values"
    names = [
        node.get("name")
        for path in values_root.glob("*.xml")
        for node in ET.parse(path).getroot()
        if node.tag == "string"
    ]
    assert len(names) == len(set(names))
    assert names.count("app_name") == 1
    assert names.count("l10nflow_app_name") == 1
    assert "T3 Code中文版" in Path(result["config"]).read_text()
    assert 'android:label="@string/l10nflow_app_name"' in manifest.read_text()


def test_android_source_rejects_dangling_output_symlink(tmp_path):
    manifest = tmp_path / "app/src/main/AndroidManifest.xml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        '<manifest xmlns:android="http://schemas.android.com/apk/res/android">'
        "<application /></manifest>"
    )
    values = tmp_path / "app/src/main/res/values"
    values.parent.mkdir(parents=True, exist_ok=True)
    values.symlink_to(tmp_path / "outside", target_is_directory=True)
    with pytest.raises(DomainError):
        patch_android_source(tmp_path, AndroidUpdateConfig("https://example.test/feed"))


@pytest.mark.parametrize("url", ["http://example.test/feed", "https://user:pass@example.test/feed"])
def test_android_source_patch_rejects_unsafe_channel(url):
    with pytest.raises(DomainError):
        AndroidUpdateConfig(url).validate()
