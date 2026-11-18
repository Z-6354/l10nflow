import re

from l10n_platform.domain.catalog import ICU, TOKENS, placeholders, tag_sequence

VALIDATION_REVISION = "validator-2"
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _rules(item, text):
    codes = []
    if not text.strip():
        return ["EMPTY"]
    if CONTROL.search(text):
        codes.append("CONTROL_CHAR")
    if placeholders(text) != placeholders(item.source):
        codes.append("PLACEHOLDER_MISMATCH")
    if tag_sequence(text) != tag_sequence(item.source):
        codes.append("TAG_MISMATCH")
    source_tokens = {
        token
        for token in TOKENS.findall(item.source)
        if token.startswith(("`", "http://", "https://"))
    }
    if any(token not in text for token in source_tokens):
        codes.append("TOKEN_LOST")
    if text.count("\n") != item.source.count("\n"):
        codes.append("NEWLINE_MISMATCH")
    if text.count("{") != text.count("}"):
        codes.append("ICU_UNBALANCED")
    if item.format == "icu" and not ICU.search(item.source) and ICU.search(text):
        codes.append("ICU_ADDED")
    return codes


def rules_for(source, text, fmt="plain"):
    """Apply the current structural rules to any stored or newly returned text."""
    from types import SimpleNamespace

    return _rules(SimpleNamespace(source=source, format=fmt), text)


def validate(items, payload):
    """Return accepted {id: text} and rejected {id: [rule codes]} for one model response."""
    accepted, rejected = {}, {}
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        return {}, {item.id: ["SCHEMA"] for item in items}
    rows = payload.get("translations")
    if not isinstance(rows, list):
        return {}, {item.id: ["SCHEMA"] for item in items}
    expected = {item.id for item in items}
    by_id = {}
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("id"), str)
            or not isinstance(row.get("text"), str)
        ):
            continue
        if row["id"] in by_id:
            rejected[row["id"]] = ["DUPLICATE_ID"]
        by_id[row["id"]] = row["text"]
    for item in items:
        if item.id not in by_id:
            rejected[item.id] = ["MISSING_ID"]
            continue
        if item.id in rejected:
            continue
        codes = _rules(item, by_id[item.id])
        if codes:
            rejected[item.id] = codes
        else:
            accepted[item.id] = by_id[item.id]
    for identity in set(by_id) - expected:
        rejected[identity] = ["UNEXPECTED_ID"]
    return accepted, rejected
