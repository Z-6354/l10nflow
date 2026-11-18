from pathlib import Path
from types import SimpleNamespace

import l10n_platform.cli as cli


def test_cli_write_reuses_the_snapshot_selected_by_translate(monkeypatch):
    calls = {}

    class FakeService:
        def __init__(self, *args, **kwargs):
            pass

        def translate(self, project, pool, snapshot_id=None):
            calls["translate"] = (project, pool, snapshot_id)
            return {"state": "SUCCEEDED", "snapshot_id": f"selected-{snapshot_id or 'latest'}"}

        def write_files(self, project, platform, locale="zh-CN", snapshot_id=None):
            calls["write"] = (project, platform, snapshot_id)
            return {"path": "locales/zh-CN.json"}

    class Engine:
        def dispose(self):
            pass

    monkeypatch.setattr(cli, "make_engine", lambda url: Engine())
    monkeypatch.setattr(cli, "check_schema", lambda engine: None)
    monkeypatch.setattr(cli, "session_factory", lambda engine: None)
    monkeypatch.setattr(
        "l10n_platform.application.translation_service.TranslationService", FakeService
    )
    monkeypatch.setattr(
        cli,
        "Settings",
        lambda: SimpleNamespace(
            database_url="sqlite:///unused", master_key_file=Path("/tmp/unused-key")
        ),
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "l10nflow",
            "translate",
            "--project",
            "p",
            "--pool",
            "q",
            "--snapshot",
            "A",
            "--write",
            "web",
        ],
    )
    cli.main()
    assert calls["translate"] == ("p", "q", "A")
    assert calls["write"] == ("p", "web", "selected-A")

    monkeypatch.setattr(
        "sys.argv",
        [
            "l10nflow",
            "translate",
            "--project",
            "p",
            "--pool",
            "q",
            "--write",
            "web",
        ],
    )
    cli.main()
    assert calls["translate"] == ("p", "q", None)
    assert calls["write"] == ("p", "web", "selected-latest")


def test_artifacts_rejects_negative_retention_hours(monkeypatch):
    import pytest

    monkeypatch.setattr(
        "sys.argv",
        ["l10nflow", "artifacts", "--prune", "--older-than-hours", "-1"],
    )
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
