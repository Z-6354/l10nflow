import pytest
from sqlalchemy import func, select

from l10n_platform.domain.catalog import ExtractedUnit, OccurrenceInput, TranslationItem
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Occurrence, SourceUnit
from l10n_platform.storage.transactions import write_transaction
from l10n_platform.translation import catalog_builder
from l10n_platform.translation.batcher import batches
from l10n_platform.translation.validator import validate


def item(identity, source, placeholders=None, fmt="plain"):
    return TranslationItem(
        id=identity,
        source=source,
        format=fmt,
        placeholders=placeholders if placeholders is not None else [],
    )


def payload(*pairs):
    return {"schema_version": 1, "translations": [{"id": i, "text": t} for i, t in pairs]}


def test_validator_requires_exact_ids_and_never_silently_accepts():
    items = [item("a", "Settings"), item("b", "Workspace")]
    accepted, rejected = validate(items, payload(("a", "设置"), ("a", "设置2"), ("c", "多余")))
    assert "a" not in accepted and rejected["a"] == ["DUPLICATE_ID"]
    assert rejected["b"] == ["MISSING_ID"]
    assert rejected["c"] == ["UNEXPECTED_ID"]


def test_validator_rejects_broken_placeholders_tags_tokens_and_newlines():
    items = [
        item("p", "Hello {name}", ["{name}"], "icu"),
        item("t", "<b>Hi</b>"),
        item("k", "Run `git status`"),
        item("n", "line one\nline two"),
    ]
    accepted, rejected = validate(
        items,
        payload(
            ("p", "你好"),
            ("t", "你好"),
            ("k", "运行"),
            ("n", "第一行第二行"),
        ),
    )
    assert accepted == {}
    assert rejected["p"] == ["PLACEHOLDER_MISMATCH"]
    assert rejected["t"] == ["TAG_MISMATCH"]
    assert rejected["k"] == ["TOKEN_LOST"]
    assert rejected["n"] == ["NEWLINE_MISMATCH"]


def test_validator_preserves_counts_structure_and_newlines():
    cases = [
        ("<b>Hello</b>", "<b>你好<b>", "TAG_MISMATCH"),
        ("{name} and {name}", "{name}", "PLACEHOLDER_MISMATCH"),
        ("one\ntwo\nthree", "一\n二三", "NEWLINE_MISMATCH"),
    ]
    for source, text, rule in cases:
        accepted, rejected = validate([item("x", source)], payload(("x", text)))
        assert accepted == {} and rejected["x"] == [rule], (source, rejected)
    accepted, rejected = validate(
        [item("a", "<br/>Hi"), item("b", "<b><i>x</i></b>")],
        payload(("a", "<br/>你好"), ("b", "<b><i>你好</i></b>")),
    )
    assert rejected == {} and set(accepted) == {"a", "b"}


def test_validator_rejects_unbalanced_braces():
    accepted, rejected = validate([item("x", "Hello")], payload(("x", "你好 {")))
    assert accepted == {} and rejected["x"] == ["ICU_UNBALANCED"]


def test_validator_accepts_faithful_translation():
    items = [item("p", "Hello {name}", ["{name}"], "icu"), item("t", "<b>Hi</b>")]
    accepted, rejected = validate(items, payload(("p", "你好 {name}"), ("t", "<b>你好</b>")))
    assert accepted == {"p": "你好 {name}", "t": "<b>你好</b>"}
    assert rejected == {}


def test_icu_branch_text_can_be_translated_without_changing_structure():
    source = (
        "{count, plural, offset:1 =0 {No files} one {{name} and # file} other {{name} and # files}}"
    )
    chinese = (
        "{count, plural, offset:1 other {{name} 和 # 个文件} "
        "=0 {没有文件} one {{name} 和 # 个文件}}"
    )
    accepted, rejected = validate([item("x", source, fmt="icu")], payload(("x", chinese)))
    assert accepted == {"x": chinese} and rejected == {}


@pytest.mark.parametrize("changed", ["selector", "offset", "move_argument", "pound", "nested"])
def test_icu_translation_rejects_structural_changes(changed):
    source = (
        "{count, plural, offset:1 =0 {{count} none} "
        "other {{term, select, one {# {name}} other {#}}}}"
    )
    edits = {
        "selector": ("=0", "=1"),
        "offset": ("offset:1", "offset:2"),
        "move_argument": ("one {# {name}} other {#}", "one {#} other {# {name}}"),
        "pound": ("# {name}", "{name}"),
        "nested": ("select", "plural"),
    }
    invalid = source.replace(*edits[changed])
    accepted, rejected = validate([item("x", source, fmt="icu")], payload(("x", invalid)))
    assert accepted == {} and "PLACEHOLDER_MISMATCH" in rejected["x"]


@pytest.mark.parametrize("fmt", ["plain", "icu"])
def test_validator_preserves_a_url_containing_template_arguments(fmt):
    if fmt == "icu":
        source = "{n, plural, one {Open https://example.test/{id}/download} other {No link}}"
    else:
        source = "Open https://example.test/{id}/download"
    translated = source.replace("Open", "打开").replace("No link", "没有链接")
    accepted, rejected = validate([item("a", source, fmt=fmt)], payload(("a", translated)))
    assert accepted == {"a": translated} and rejected == {}
    accepted, rejected = validate(
        [item("a", source, fmt=fmt)], payload(("a", translated.replace("download", "other")))
    )
    assert not accepted and "TOKEN_LOST" in rejected["a"]


@pytest.mark.parametrize("suffix", ["help", "{id}/download"])
def test_validator_preserves_urls_in_the_rendered_icu_branch(suffix):
    url = f"https://example.test/{suffix}"
    source = f"{{n, plural, one {{See {url}}} other {{Several}}}}"
    valid = f"{{n, plural, one {{查看 {url}}} other {{多项}}}}"
    moved = f"{{n, plural, one {{一项}} other {{多项 {url}}}}}"
    assert validate([item("a", source, fmt="icu")], payload(("a", valid))) == ({"a": valid}, {})
    accepted, rejected = validate([item("a", source, fmt="icu")], payload(("a", moved)))
    assert not accepted and "PLACEHOLDER_MISMATCH" in rejected["a"]


def test_validator_preserves_printf_in_each_icu_branch():
    source = "{n, plural, one {Use %s} other {Several}}"
    translated = "{n, plural, one {一项} other {多项 %s}}"
    accepted, rejected = validate([item("a", source, fmt="icu")], payload(("a", translated)))
    assert not accepted and "PLACEHOLDER_MISMATCH" in rejected["a"]


def test_icu_quoted_pound_does_not_become_plural_argument():
    source = "{n, plural, other {Merge '#'{number} ({kind, select, other {{n} requests}})}}"
    translated = "{n, plural, other {合并 '#'{number}（{kind, select, other {{n} 个请求}}）}}"
    assert validate([item("a", source, fmt="icu")], payload(("a", translated))) == (
        {"a": translated},
        {},
    )
    unquoted = translated.replace("'#'", "#")
    assert validate([item("a", source, fmt="icu")], payload(("a", unquoted))) == (
        {},
        {"a": ["PLACEHOLDER_MISMATCH"]},
    )


def test_icu_quote_can_contain_a_literal_brace():
    source = "{n, plural, one {One file} other {Many files}}"
    translated = "{n, plural, one {一个文件} other {多个文件 '{'}}"
    assert validate([item("a", source, fmt="icu")], payload(("a", translated))) == (
        {"a": translated},
        {},
    )


@pytest.mark.parametrize(
    "source,translated",
    [
        ("{used}% used", "已使用 {used}%"),
        ("↻ +{percent}% in {duration}", "↻ {duration}内 +{percent}%"),
        ("Open https://gateway.example.ts.net:4700.", "打开 https://gateway.example.ts.net:4700。"),
        ("Address without https://, or ID", "不含 https:// 的地址或 ID"),
    ],
)
def test_prose_percent_and_origin_punctuation_are_not_runtime_tokens(source, translated):
    accepted, rejected = validate([item("x", source, fmt="icu")], payload(("x", translated)))
    assert accepted == {"x": translated} and rejected == {}


@pytest.mark.parametrize(
    ("source", "translation", "error"),
    [
        ("Output % i", "输出数字", "PLACEHOLDER_MISMATCH"),
        ("Output %02dms", "输出毫秒", "PLACEHOLDER_MISMATCH"),
        (
            "{n, plural, one {Output %02dms} other {No value}}",
            "{n, plural, one {输出毫秒} other {无值}}",
            "PLACEHOLDER_MISMATCH",
        ),
        (
            "Open https://gateway.example.ts.net.",
            "打开 https://gateway.example.ts.net.evil.test。",
            "TOKEN_LOST",
        ),
    ],
)
def test_format_width_and_complete_url_identity_remain_protected(source, translation, error):
    accepted, rejected = validate([item("x", source, fmt="icu")], payload(("x", translation)))
    assert not accepted and error in rejected["x"]


def test_same_english_different_context_is_not_shared(app, project):
    pid = project["project_id"]
    units = [
        ExtractedUnit(
            source="Open",
            context="menu",
            occurrences=[OccurrenceInput(platform="web", path="a.json", runtime_key="menu.open")],
        ),
        ExtractedUnit(
            source="Open",
            context="button",
            occurrences=[OccurrenceInput(platform="web", path="a.json", runtime_key="button.open")],
        ),
    ]
    with write_transaction(app.state.sessions) as db:
        result = catalog_builder.build(db, pid, units, "extractor-1")
    assert len(result["unit_ids"]) == 2
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(SourceUnit)) == 2
        assert db.scalar(select(func.count()).select_from(Occurrence)) == 2


def test_duplicate_occurrence_mapping_is_rejected(app, project):
    pid = project["project_id"]
    units = [
        ExtractedUnit(
            source="One",
            context="",
            occurrences=[OccurrenceInput(platform="web", path="a.json", runtime_key="k")],
        ),
        ExtractedUnit(
            source="Two",
            context="",
            occurrences=[OccurrenceInput(platform="web", path="a.json", runtime_key="k")],
        ),
    ]
    with pytest.raises(DomainError) as error, write_transaction(app.state.sessions) as db:
        catalog_builder.build(db, pid, units, "extractor-1")
    assert error.value.code == "SOURCE_CONFLICT"


@pytest.mark.parametrize("path", ["../secret", "/etc/passwd", "a/../../b", "a\\b"])
def test_path_traversal_is_blocked(app, project, path):
    units = [
        ExtractedUnit(
            source="One",
            context="",
            occurrences=[OccurrenceInput(platform="web", path=path, runtime_key="k")],
        )
    ]
    with pytest.raises(DomainError) as error, write_transaction(app.state.sessions) as db:
        catalog_builder.build(db, project["project_id"], units, "extractor-1")
    assert error.value.code == "SOURCE_INVALID"


def row(identity, source):
    from types import SimpleNamespace

    return SimpleNamespace(
        id=identity, source_text=source, semantic_context="", format="plain", placeholders=[]
    )


def test_batching_respects_item_and_token_limits():
    items = [row(str(index), "x" * 30) for index in range(5)]
    assert [
        len(batch)
        for batch in batches(items, max_items=2, max_input_tokens=10000, max_output_tokens=10000)
    ] == [2, 2, 1]
    with pytest.raises(DomainError) as error:
        batches(
            [row("big", "x" * 5000)], max_items=10, max_input_tokens=1000, max_output_tokens=10000
        )
    assert error.value.code == "CAPABILITY_MISSING"


def test_extractor_bridge_protocol_and_path_validation(tmp_path):
    import json

    from l10n_platform.translation.extractor import ExtractorBridge

    root = tmp_path / "source"
    root.mkdir()
    bridge = tmp_path / "cli.js"
    bridge.write_text("// pinned bridge")
    seen = {}

    def runner(command, *, input_text, timeout, cwd):
        seen.update(json.loads(input_text))
        return json.dumps(
            {
                "units": [
                    {
                        "source": "Settings",
                        "context": "navigation",
                        "format": "plain",
                        "placeholders": [],
                        "occurrences": [
                            {"platform": "web", "path": "a.json", "runtime_key": "settings"}
                        ],
                    }
                ]
            }
        )

    units = ExtractorBridge(bridge, runner=runner).extract(root, "sha256:source", ["web"])
    assert seen["protocol"] == "extractor.v1"
    assert seen["source_root"] == str(root.resolve())
    assert units[0].source == "Settings"

    def bad_runner(command, *, input_text, timeout, cwd):
        return json.dumps(
            {
                "units": [
                    {
                        "source": "Settings",
                        "context": "",
                        "format": "plain",
                        "placeholders": [],
                        "occurrences": [
                            {"platform": "web", "path": "../escape", "runtime_key": "k"}
                        ],
                    }
                ]
            }
        )

    with pytest.raises(DomainError) as error:
        ExtractorBridge(bridge, runner=bad_runner).extract(root, "sha256:source", ["web"])
    assert error.value.code == "SOURCE_INVALID"


def test_batching_takes_the_smaller_model_window():
    items = [row(str(index), "x" * 300) for index in range(3)]
    wide = batches(items, max_items=10, max_input_tokens=100000, max_output_tokens=100000)
    narrow = batches(
        items, max_items=10, max_input_tokens=100000, max_output_tokens=100000, model_context=600
    )
    assert len(wide) == 1
    assert len(narrow) > 1
    assert sum(len(batch) for batch in narrow) == 3


def test_oversized_item_later_in_list_is_blocked():
    items = [row("ok", "Hi"), row("big", "x" * 9000)]
    with pytest.raises(DomainError) as error:
        batches(items, max_items=10, max_input_tokens=1000, max_output_tokens=100000)
    assert error.value.code == "CAPABILITY_MISSING"


def test_late_success_cannot_clear_active_isolation(app):
    import time

    from l10n_platform.storage.models import ResourceHealth
    from l10n_platform.storage.transactions import write_transaction
    from l10n_platform.translation import health

    key = health.quota_key("group")
    with write_transaction(app.state.sessions) as db:
        health.mark(db, key, "quota", "group", "ISOLATED", "QUOTA", int(time.time()) + 1800)
        health.clear(db, [key])
    with app.state.sessions() as db:
        assert db.get(ResourceHealth, key).state == "ISOLATED"
    with write_transaction(app.state.sessions) as db:
        health.mark(db, key, "quota", "group", "ISOLATED", "QUOTA", int(time.time()) - 1)
        health.clear(db, [key])
    with app.state.sessions() as db:
        assert db.get(ResourceHealth, key).state == "HEALTHY"
