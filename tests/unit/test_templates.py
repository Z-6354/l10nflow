import os
import subprocess
from types import SimpleNamespace

import pytest

from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.transactions import write_transaction
from l10n_platform.templates.context import build, changes_digest, changes_from_git
from l10n_platform.templates.renderer import render

PROJECT = SimpleNamespace(
    id="project-1",
    name="T3 *Code*",
    slug="t3code",
    upstream_url="https://github.com/pingdotgg/t3code",
)


def context(**overrides):
    values = {
        "release_version": "1.0.1",
        "source_version": "v0.1.10",
        "repo_url": "https://github.com/example/t3code-localization",
        "downloads": [],
        "changes": [],
        "template_id": "localization-readme",
        "template_version": "1.0.0",
        "template_digest": "sha256:body",
    }
    values.update(overrides)
    return build(PROJECT, **values)


def test_builtin_template_renders_deterministically(app):
    ctx = context(
        downloads=[{"label": "Web", "url": "https://downloads.example.test/x"}],
        changes=[{"path": "src/locales/zh.json", "kind": "translation"}],
        feedback_url="https://example.test/feedback",
    )
    with write_transaction(app.state.sessions) as db:
        first = app.state.templates.render(db, "localization-readme", "1.0.0", ctx)
        second = app.state.templates.render(db, "localization-readme", "1.0.0", ctx)
    assert first["text"] == second["text"]
    assert first["digest"] == second["digest"]
    assert "T3 \\*Code\\* 汉化说明" in first["text"]
    assert "https://downloads.example.test/x" in first["text"]
    assert "`src/locales/zh.json`：translation" in first["text"]
    assert "反馈入口：https://example.test/feedback" in first["text"]
    assert "localization-readme@1.0.0" in first["text"]


def test_optional_blocks_are_omitted_when_empty(app):
    with write_transaction(app.state.sessions) as db:
        text = app.state.templates.render(db, "localization-readme", "1.0.0", context())["text"]
    assert "当前暂无可用公开下载" in text
    assert "反馈入口" not in text


def test_missing_required_field_is_rejected(app):
    ctx = context()
    ctx["release"]["version"] = ""
    with write_transaction(app.state.sessions) as db, pytest.raises(DomainError) as error:
        app.state.templates.render(db, "localization-readme", "1.0.0", ctx)
    assert error.value.code == "TEMPLATE_FIELD_MISSING"


def test_renderer_rejects_functions_and_broken_blocks():
    with pytest.raises(DomainError):
        render("{{ now() }}", {})
    with pytest.raises(DomainError):
        render("{{#each items}}x{{/if}}", {"items": []})
    with pytest.raises(DomainError):
        render("{{ missing.field }}", {})
    with pytest.raises(DomainError):
        render("{{#each items}}{{ this.missing }}{{/each}}", {"items": [{}]})


def test_renderer_each_and_markdown_escaping():
    assert render("{{#each xs}}{{this}}{{/each}}", {"xs": ["a", "b"]}) == "ab"
    assert render("{{ v }}", {"v": "[x](y)"}) == "\\[x\\](y)"
    assert render("{{ v }}", {"v": "https://example.test/a_b"}) == "https://example.test/a_b"


def test_changes_from_git_excludes_readme_and_is_stable(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "f@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "f@example.invalid",
    }

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    (repo / "README.md").write_text("upstream\n")
    git("add", ".")
    git("commit", "-m", "initial")
    base = git("rev-parse", "HEAD")
    (repo / "src/locales").mkdir(parents=True)
    (repo / "src/locales/zh.json").write_text("{}\n")
    (repo / "汉化.md").write_text("generated\n")
    git("add", ".")
    git("commit", "-m", "localize")
    head = git("rev-parse", "HEAD")
    changes = changes_from_git(repo, base, head)
    assert [item["path"] for item in changes] == ["src/locales/zh.json"]
    assert changes[0]["kind"] == "translation"
    assert changes_digest(changes) == changes_digest(changes_from_git(repo, base, head))


def test_settings_require_absolute_https_public_base():
    from pydantic import ValidationError

    from l10n_platform.settings import Settings

    with pytest.raises(ValidationError):
        Settings(public_base_url="http://downloads.example.test")
    with pytest.raises(ValidationError):
        Settings(public_base_url="https://user:pass@downloads.example.test/base")
    assert Settings(public_base_url="https://downloads.example.test/base/").public_base_url == (
        "https://downloads.example.test/base"
    )
