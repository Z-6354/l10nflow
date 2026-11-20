import json
import subprocess
from pathlib import Path

import pytest

from l10n_platform.domain.catalog import ExtractorResult
from l10n_platform.domain.errors import DomainError
from l10n_platform.translation.extractor import ExtractorBridge

BRIDGE = Path(__file__).resolve().parents[2] / "adapters" / "extractor" / "extractor.v1.mjs"


def run_bridge(root: Path, platforms):
    request = {
        "protocol": "extractor.v1",
        "request_id": "test-request",
        "source_root": str(root),
        "source_digest": "sha256:" + "0" * 64,
        "platforms": platforms,
        "adapter_revision": "t3code-1.0.0",
    }
    return subprocess.run(
        ["node", str(BRIDGE)],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        timeout=30,
        cwd=root,
        check=False,
    )


def write_catalog(root: Path, relative: str, entries: dict):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")


def test_bridge_extracts_hashed_t3_catalogs(tmp_path):
    write_catalog(
        tmp_path,
        "apps/desktop/src/i18n/translations/en.json",
        {
            "743bb98558dcdddf": "T3 Code failed to start",
            "dce25e68e60eb512": "Version {version} is available.",
            "not-a-hash": "ignored",
            "empty": "",
        },
    )
    write_catalog(
        tmp_path,
        "apps/web/src/i18n/translations/en.json",
        {"97665653aa9129ac": "Web hello"},
    )
    write_catalog(
        tmp_path,
        "apps/mobile/src/i18n/translations/en.json",
        {"97665653aa9129ad": "Checking for a newer version…"},
    )

    result = run_bridge(tmp_path, ["windows", "android"])
    assert result.returncode == 0, result.stderr
    parsed = ExtractorResult.model_validate_json(result.stdout)
    units = parsed.units
    assert len(units) == 4
    by_source = {unit.source: unit for unit in units}
    desktop = by_source["T3 Code failed to start"]
    assert desktop.format == "icu"
    assert desktop.context == "t3code.desktop"
    assert desktop.occurrences[0].platform == "windows"
    assert desktop.occurrences[0].runtime_key == "743bb98558dcdddf"
    assert desktop.occurrences[0].path == "apps/desktop/src/i18n/translations/en.json"
    versioned = by_source["Version {version} is available."]
    assert {item.platform for item in versioned.occurrences} == {"windows"}
    mobile = by_source["Checking for a newer version…"]
    assert mobile.occurrences[0].platform == "android"
    web = by_source["Web hello"]
    assert {item.platform for item in web.occurrences} == {"windows"}


def test_bridge_blocks_missing_requested_platform(tmp_path):
    write_catalog(
        tmp_path,
        "apps/desktop/src/i18n/translations/en.json",
        {"743bb98558dcdddf": "T3 Code failed to start"},
    )
    result = run_bridge(tmp_path, ["windows", "android"])
    assert result.returncode == 4
    assert "android" in result.stderr


def test_extractor_bridge_rejects_partial_platform_coverage(tmp_path):
    bridge = tmp_path / "bridge.mjs"
    bridge.write_text("", encoding="utf-8")
    payload = (
        '{"units":[{"source":"Hello","format":"icu",'
        '"occurrences":[{"platform":"web","path":"catalog.json","runtime_key":"k"}]}]}'
    )

    def runner(command, *, input_text, timeout, cwd):
        return payload

    extractor = ExtractorBridge(bridge, runner=runner, timeout=5)
    with pytest.raises(DomainError) as error:
        extractor.extract(tmp_path, "sha256:" + "0" * 64, ["web", "android"])
    assert error.value.code == "SOURCE_INVALID"
    assert "android" in error.value.title


def test_bridge_blocks_when_no_catalog_matches(tmp_path):
    write_catalog(
        tmp_path,
        "apps/desktop/src/i18n/translations/en.json",
        {"743bb98558dcdddf": "T3 Code failed to start"},
    )
    result = run_bridge(tmp_path, ["android"])
    assert result.returncode == 4
    assert "required catalog missing" in result.stderr


def test_bridge_requires_web_and_desktop_for_windows(tmp_path):
    write_catalog(
        tmp_path,
        "apps/web/src/i18n/translations/en.json",
        {"97665653aa9129ac": "Web hello"},
    )
    result = run_bridge(tmp_path, ["windows"])
    assert result.returncode == 4
    assert "apps/desktop/src/i18n/translations/en.json" in result.stderr
    with pytest.raises(DomainError, match="SOURCE_CATALOG_UNAVAILABLE"):
        ExtractorBridge(BRIDGE).extract(tmp_path, "sha256:" + "0" * 64, ["windows"])


def test_bridge_blocks_required_catalog_without_usable_entries(tmp_path):
    write_catalog(
        tmp_path,
        "apps/web/src/i18n/translations/en.json",
        {"97665653aa9129ac": "Web hello"},
    )
    write_catalog(
        tmp_path,
        "apps/desktop/src/i18n/translations/en.json",
        {"not-a-hash": "ignored"},
    )
    result = run_bridge(tmp_path, ["windows"])
    assert result.returncode == 4
    assert "apps/desktop/src/i18n/translations/en.json" in result.stderr
    assert "no usable entries" in result.stderr
