"""Run the real T3 extractor and candidate writer under file-backed overrides."""

import json
import subprocess
from pathlib import Path

import yaml

from l10n_platform.adapters.updates.source_rules import scan
from l10n_platform.application.candidate_commit import write_candidate
from l10n_platform.application.windows_build import build_update_inputs
from l10n_platform.release.service import initialize_signing_key
from l10n_platform.settings import Settings
from l10n_platform.translation.extractor import ExtractorBridge
from l10n_platform.translation.writer import emit_json_catalog


def main():
    root = Path.cwd()
    upstream = root / "upstream"
    upstream.mkdir()

    def git(*args, cwd=upstream):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    git("init", "-b", "main")
    (upstream / "custom").mkdir()
    source = "custom/en.json"
    target = "custom/fr-FR.json"
    update_path = "custom/builder.yaml"
    (upstream / source).write_text('{"aaaaaaaa":"Save"}', encoding="utf-8")
    (upstream / update_path).write_text(
        "release:\n  publish: {provider: generic, url: https://old.example/feed}\n",
        encoding="utf-8",
    )
    git("add", ".")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "source",
    )
    head = git("rev-parse", "HEAD")
    mirror = root / "mirror.git"
    git("clone", "--bare", str(upstream), str(mirror))

    bridge = Path(__file__).resolve().parents[2] / "adapters/extractor/extractor.v1.mjs"
    (unit,) = ExtractorBridge(bridge).extract(upstream, "sha256:" + "a" * 64, ["web"])
    assert unit.context == "Custom context" and unit.source == "Save"
    (occurrence,) = unit.occurrences
    assert occurrence.path == source and occurrence.runtime_key == "aaaaaaaa"
    detections = scan(upstream)
    assert [row["path"] for row in detections] == [update_path]
    candidate = write_candidate(
        mirror,
        head,
        {source: {occurrence.runtime_key: "Enregistrer"}},
        1700000000,
        detected_update_sources=detections,
        electron_update_url="https://new.example/feed",
    )
    assert git("rev-parse", f"{candidate}^", cwd=mirror) == head
    assert set(git("diff", "--name-only", head, candidate, cwd=mirror).splitlines()) == {
        target,
        update_path,
    }
    assert json.loads(git("show", f"{candidate}:{target}", cwd=mirror)) == {
        "aaaaaaaa": "Enregistrer"
    }
    config = yaml.safe_load(git("show", f"{candidate}:{update_path}", cwd=mirror))
    assert config["release"]["publish"]["url"] == "https://new.example/feed"

    written = emit_json_catalog(root, "web", "ja-JP", [("save", "保存")])
    assert written["path"] == "translated/ja-JP.json"
    assert json.loads((root / written["path"]).read_text()) == {"save": "保存"}

    key_path = root / "signing.pem"
    initialize_signing_key(key_path)
    settings = Settings(public_base_url="https://release.example", signing_key_file=key_path)
    android = build_update_inputs(settings, "android", "app", "probe-project", "8.5.7")
    assert android["update_url"].endswith("/channels/android/aarch64/stable.json")


if __name__ == "__main__":
    main()
