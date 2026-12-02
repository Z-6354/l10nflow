import pytest

from l10n_platform.application.onboarding import canonical_repository
from l10n_platform.domain.errors import DomainError
from l10n_platform.translation.generic_catalog import parse, render, target_path


@pytest.mark.parametrize(
    "path, source",
    [
        ("locales/en.yaml", 'labels:\n  "save/as": Save\n'),
        ("locales/en.json", '{"labels":{"save/as":"Save"}}'),
        ("locale/en/LC_MESSAGES/app.po", 'msgctxt "button"\nmsgid "Save"\nmsgstr ""\n'),
    ],
)
def test_catalog_render_keeps_runtime_structure(path, source):
    _, texts = parse(path, source)
    assert list(texts.values()) == ["Save"]
    output = render(path, source, dict.fromkeys(texts, "保存"))
    assert "保存" in output
    assert target_path(path) is not None
    if path.endswith(".po"):
        entries, _ = parse(path, output)
        assert entries[0].msgctxt == "button"
        assert entries[0].msgstr == "保存"
    else:
        assert parse(path, output)[1] == dict.fromkeys(texts, "保存")


@pytest.mark.parametrize("source", ["a: &anchor text\nb: *anchor\n", "a: text\na: shadow\n"])
def test_yaml_rejects_aliases_and_duplicate_keys(source):
    with pytest.raises(DomainError, match="SOURCE_INVALID"):
        parse("locales/en.yaml", source)


@pytest.mark.parametrize(
    "source",
    [
        "https://github.com@localhost/x/y",
        "owner/../x",
        "https://example.com/x/y",
        "owner/repo?key=x",
    ],
)
def test_inspector_accepts_only_github_repository_addresses(source):
    with pytest.raises(DomainError, match="SOURCE_INVALID"):
        canonical_repository(source)


@pytest.mark.parametrize(
    "path", ["../locales/en.json", "locales/.hidden/en.json", "locales\\en.json", "/locale/en.po"]
)
def test_translation_target_rejects_unsafe_paths(path):
    assert target_path(path) is None


def test_po_metadata_uses_target_locale():
    path = "locale/en/LC_MESSAGES/app.po"
    source = 'msgid "Save"\nmsgstr ""\n'
    _, texts = parse(path, source)
    rendered = render(path, source, dict.fromkeys(texts, "Enregistrer"), "fr-CA")
    entries, _ = parse(path, rendered)
    assert target_path(path, "fr-CA") == "locale/fr-CA/LC_MESSAGES/app.po"
    assert entries.metadata["Language"] == "fr_CA"
    assert entries[0].msgstr == "Enregistrer"
