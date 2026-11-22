from types import SimpleNamespace

from l10n_platform.application.cleanup import cleanup_run_workspace


def test_cleanup_removes_terminal_sources_but_preserves_mirrors(tmp_path):
    project = "a" * 36
    sources = tmp_path / project / "sources"
    sources.mkdir(parents=True)
    (sources / ".incomplete-test").mkdir()
    (sources / ".incomplete-test/file").write_text("temporary")
    (tmp_path / project / "mirrors").mkdir()
    (tmp_path / project / "mirrors" / "keep.git").mkdir()
    run = SimpleNamespace(id="run", project_id=project, state="SUCCEEDED")
    db = SimpleNamespace(scalar=lambda query: None)
    cleanup_run_workspace(db, SimpleNamespace(workspace_root=tmp_path), run)
    assert not (sources / ".incomplete-test").exists()
    assert (tmp_path / project / "mirrors" / "keep.git").is_dir()


def test_cleanup_skips_sources_when_another_run_is_active(tmp_path):
    project = "b" * 36
    sources = tmp_path / project / "sources"
    sources.mkdir(parents=True)
    (sources / "abcdef0123456789").mkdir()
    run = SimpleNamespace(id="run", project_id=project, state="SUCCEEDED")
    db = SimpleNamespace(scalar=lambda query: "active")
    cleanup_run_workspace(db, SimpleNamespace(workspace_root=tmp_path), run)
    assert (sources / "abcdef0123456789").is_dir()
