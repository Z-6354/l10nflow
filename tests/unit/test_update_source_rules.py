import json
import os
import subprocess
import sys

import pytest
import yaml

from l10n_platform.adapters.updates import source_rules
from l10n_platform.builtin_resources import load_yaml

UPSTREAM = "https://github.com/example/upstream"
FEED = "https://updates.example/api/public/v1/projects/demo/updates/${os}"


def put(root, path, content):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content, encoding="utf-8")


def test_scan_known_sources_without_executing_or_modifying_files(tmp_path):
    files = {
        "electron-builder.yml": (
            "publish:\n  provider: github\n  owner: example\n  repo: upstream\n"
        ),
        "src/main.ts": (
            'import {autoUpdater} from "electron-updater";\n'
            f'autoUpdater.setFeedURL({{provider: "generic", url: "{UPSTREAM}"}});\n'
            '// autoUpdater.setFeedURL("https://docs.example");\n'
            'const help = `autoUpdater.setFeedURL("https://docs.example")`;\n'
        ),
        source_rules.DESKTOP_PACKAGER: (
            'Config.String("T3CODE_DESKTOP_UPDATE_REPOSITORY");\n'
            'Config.String("GITHUB_REPOSITORY");\nreturn {provider: "github"};\n'
        ),
        "apps/mobile/app.config.ts": (
            'throw new Error("must not execute");\n'
            'export default {updates: {enabled: repoEnv.T3CODE_MOBILE_UPDATES_ENABLED !== "0", '
            'url: "https://u.expo.dev/project"}, extra: {url: "https://docs.example"}};\n'
        ),
        "apps/mobile/android/settings.gradle": "not evaluated",
        "src-tauri/tauri.conf.json": json.dumps(
            {
                "plugins": {"updater": {"endpoints": ["https://api.example/{{target}}/{{arch}}"]}},
                "bundle": {"homepage": UPSTREAM},
            }
        ),
        "update.json": json.dumps(
            {
                "updateCheckUrl": "https://api.github.com/repos/example/upstream/releases/latest",
                "homepage": UPSTREAM + "/releases/latest",
            }
        ),
        "README.md": f"[Release notes]({UPSTREAM}/releases/latest)\n",
        "src/about.ts": f'export const about = "{UPSTREAM}/releases/latest";',
    }
    for path, contents in reversed(list(files.items())):
        put(tmp_path, path, contents)
    rows = source_rules.scan(tmp_path)
    assert rows == source_rules.scan(tmp_path)
    assert [(row["rule"], row["path"]) for row in rows] == [
        ("expo-ota", "apps/mobile/app.config.ts"),
        ("electron-publish", "electron-builder.yml"),
        ("electron-packager-env", source_rules.DESKTOP_PACKAGER),
        ("tauri-updater", "src-tauri/tauri.conf.json"),
        ("electron-feed-call", "src/main.ts"),
        ("releases-latest", "update.json"),
        ("android-native", "apps/mobile/android"),
    ]
    assert rows[0]["environment"] == ["T3CODE_MOBILE_UPDATES_ENABLED"]
    assert rows[1]["repository"] == "example/upstream"
    assert rows[2]["environment"] == ["T3CODE_DESKTOP_UPDATE_REPOSITORY", "GITHUB_REPOSITORY"]
    assert all((tmp_path / path).read_text() == value for path, value in files.items())
    for row in rows:
        if row["rule"] in {"tauri-updater", "releases-latest", "electron-feed-call"}:
            path = row["path"]
            assert source_rules.rewrite(path, files[path], rows, electron_url=FEED) == files[path]


@pytest.mark.parametrize(
    ("path", "source", "rule", "field", "provider", "url"),
    [
        (
            "app.config.ts",
            'export default { updates: { url: "https://u.expo.dev/project" } }',
            "expo-ota",
            "updates.url",
            "expo",
            "https://u.expo.dev/project",
        ),
        (
            "main.ts",
            'autoUpdater.setFeedURL({ provider: "generic", url: "https://updates.example" })',
            "electron-feed-call",
            "autoUpdater.setFeedURL",
            "generic",
            "https://updates.example",
        ),
    ],
)
def test_scan_script_object_at_eof(tmp_path, path, source, rule, field, provider, url):
    put(tmp_path, path, source)
    assert source_rules.scan(tmp_path) == [
        {"path": path, "rule": rule, "field": field, "provider": provider, "url": url}
    ]


@pytest.mark.parametrize(
    ("path", "original", "lookup"),
    [
        (
            "electron-builder.yml",
            f"homepage: {UPSTREAM}\npublish:\n  - provider: github\n    owner: example\n"
            "    repo: upstream\n    releaseType: release\n",
            lambda config: config["publish"][0],
        ),
        (
            "package.json",
            '{"homepage":"https://github.com/example/upstream",'
            '"build":{"publish":{"provider":"generic","url":'
            '"https://github.com/example/upstream"}}}\n',
            lambda config: config["build"]["publish"],
        ),
    ],
)
def test_rewrite_only_electron_publish_span(tmp_path, path, original, lookup):
    put(tmp_path, path, original)
    rows = source_rules.scan(tmp_path)
    assert len(rows) == 1
    final = source_rules.rewrite(path, original, rows, electron_url=FEED)
    assert lookup(yaml.safe_load(final)) == {"provider": "generic", "url": FEED}
    assert final.split("publish", 1)[0] == original.split("publish", 1)[0]
    assert yaml.safe_load(final)["homepage"] == UPSTREAM
    assert source_rules.rewrite(path, original, [], electron_url=FEED) == original
    assert source_rules.rewrite("README.md", original, rows, electron_url=FEED) == original
    assert source_rules.rewrite(path, final, rows, electron_url=FEED) == final


@pytest.mark.parametrize("enabled", [None, True, False])
def test_disable_expo_ota_only_for_android_policy(tmp_path, enabled):
    value = {"expo": {"updates": {"url": "https://u.expo.dev/demo"}, "extra": {"url": UPSTREAM}}}
    if enabled is not None:
        value["expo"]["updates"]["enabled"] = enabled
    original = json.dumps(value)
    put(tmp_path, "app.json", original)
    rows = source_rules.scan(tmp_path)
    assert rows == [
        {
            "path": "app.json",
            "rule": "expo-ota",
            "field": "expo.updates.url",
            "provider": "expo",
            "url": "https://u.expo.dev/demo",
        }
    ]
    assert source_rules.rewrite("app.json", original, rows) == original
    final = source_rules.rewrite("app.json", original, rows, disable_expo=True)
    value["expo"]["updates"]["enabled"] = False
    assert json.loads(final) == value


def test_skip_ambiguous_configs_and_links(tmp_path):
    put(
        tmp_path,
        "package.json",
        '{"build":{"publish":{"provider":"generic","url":'
        '"https://first.example","url":"https://second.example"}}}',
    )
    put(tmp_path, "electron-builder.yml", "publish: &alias {provider: github}\nother: *alias\n")
    put(tmp_path, "unrelated.json", '{"expo":{"updates":{"url":"https://u.expo.dev/x"}}}')
    (tmp_path / "app.json").symlink_to(tmp_path / "unrelated.json")
    assert source_rules.scan(tmp_path) == []


def test_generic_url_query_and_fragment_do_not_enter_detections(tmp_path):
    path = "electron-builder.json"
    put(
        tmp_path,
        path,
        '{"publish":{"provider":"generic","url":"https://updates.example/feed?key=x#secret"}}',
    )
    assert source_rules.scan(tmp_path)[0]["url"] == "https://updates.example/feed"
    with pytest.raises(ValueError):
        source_rules.rewrite(path, "{}", [], electron_url="https://updates.example?token=x")


def test_explicit_rule_file_drives_scan_and_rewrite(tmp_path):
    policy = load_yaml("config/update_rules.yaml")
    policy["build_configs"] = {"custom/builder.yaml": ["release", "publish"]}
    configuration = tmp_path / "update-rules.yaml"
    configuration.write_text(yaml.safe_dump(policy), encoding="utf-8")
    put(
        tmp_path,
        "custom/builder.yaml",
        "release:\n  publish: {provider: generic, url: https://old.example/feed}\n",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import json
from pathlib import Path
from l10n_platform.adapters.updates.source_rules import rewrite, scan
path = "custom/builder.yaml"
rows = scan(Path.cwd())
print(json.dumps([rows, rewrite(path, Path(path).read_text(), rows, electron_url="https://new.example/feed")]))
""",
        ],
        cwd=tmp_path,
        env={**os.environ, "L10NFLOW_UPDATE_RULES": str(configuration)},
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    rows, rewritten = json.loads(result.stdout)
    assert rows == [
        {
            "rule": "electron-publish",
            "path": "custom/builder.yaml",
            "field": "release.publish",
            "provider": "generic",
            "url": "https://old.example/feed",
        }
    ]
    assert yaml.safe_load(rewritten)["release"]["publish"]["url"] == "https://new.example/feed"
