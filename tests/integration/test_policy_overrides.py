"""Exercise startup policies together in a fresh process with real Git and Node."""

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

from l10n_platform.builtin_resources import load_yaml

ROOT = Path(__file__).resolve().parents[2]


def test_deployment_policy_files_drive_runtime_flows(tmp_path):
    localization = load_yaml("config/localization.yaml")
    localization.update(
        default_locale="ja-JP",
        locale_names={"ja-JP": "Japanese"},
        locale_display_names={"ja-JP": "日本語"},
        writeback_directory="translated",
    )
    localization["generic_catalog"]["directories"] = ["custom/messages"]
    release = load_yaml("config/release_rules.yaml")
    release["version_series"] = "7.12"
    release["platforms"]["windows"]["cloud_asset"] = "custom-win.exe"
    release["platforms"]["android"].update(channel_arch="aarch64", version_series="8.5")
    update = load_yaml("config/update_rules.yaml")
    update["build_configs"] = {"custom/builder.yaml": ["release", "publish"]}
    catalogs = json.loads((ROOT / "config/t3code_catalogs.json").read_text())
    source, target = "custom/en.json", "custom/fr-FR.json"
    catalogs.update(
        locale="fr-FR",
        catalogs={source: target},
        contexts={source: "Custom context"},
        platform_catalogs={"web": [source]},
    )
    env = {**os.environ, "TMPDIR": str(tmp_path)}
    for name, filename, content in (
        ("LOCALIZATION_CONFIG", "localization.yaml", yaml.safe_dump(localization)),
        ("RELEASE_RULES", "release_rules.yaml", yaml.safe_dump(release)),
        ("UPDATE_RULES", "update_rules.yaml", yaml.safe_dump(update)),
        ("T3CODE_CATALOGS", "t3code_catalogs.json", json.dumps(catalogs)),
    ):
        path = tmp_path / filename
        path.write_text(content, encoding="utf-8")
        env[f"L10NFLOW_{name}"] = str(path)

    # Exercise the repository controller, scheduler, model transport, candidate push
    # and artifact publication with a file-backed non-default localization policy.
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "tests/integration/test_onboarding.py",
            "tests/integration/test_cloud_release_service.py",
            "tests/unit/test_hosted_workflow.py",
            "-k",
            "onboard_runs or (single_platform_cloud_publish and verified) "
            "or android_workflow_executes",
            f"--basetemp={tmp_path / 'pytest-child'}",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=100,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    probe = subprocess.run(
        [sys.executable, str(ROOT / "tests/integration/policy_override_probe.py")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr
