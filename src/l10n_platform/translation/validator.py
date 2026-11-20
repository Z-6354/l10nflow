import re

from l10n_platform.domain.catalog import ICU, placeholders, tag_sequence
from l10n_platform.translation.icu_structure import (
    COMPLEX,
    ICU_URL,
    PRINTF,
    protected_token,
    same_complex_structure,
)

VALIDATION_REVISION = "validator-2"
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
PROTECTED_TEXT = re.compile(r"`[^`]+`|https?://[^\s<>]*")
ICU_PROTECTED_TEXT = re.compile(r"`[^`]+`|" + ICU_URL.pattern)


def _rules(item, text):
    codes = []
    if not text.strip():
        return ["EMPTY"]
    if CONTROL.search(text):
        codes.append("CONTROL_CHAR")
    complex_icu = item.format == "icu" and COMPLEX.search(item.source)
    structure = same_complex_structure(item.source, text) if complex_icu else None

    def fallback_tokens(value):
        tokens = placeholders(value)
        if item.format != "icu":
            return tokens
        # The legacy catalog tokenizer treats prose such as "% used" as a printf directive.
        return sorted([part for part in tokens if not part.startswith("%")] + PRINTF.findall(value))

    if structure is False or (
        structure is None and fallback_tokens(text) != fallback_tokens(item.source)
    ):
        codes.append("PLACEHOLDER_MISMATCH")
    if tag_sequence(text) != tag_sequence(item.source):
        codes.append("TAG_MISMATCH")
    protected = ICU_PROTECTED_TEXT if structure is not None else PROTECTED_TEXT

    source_tokens = {protected_token(token) for token in protected.findall(item.source)}
    translated_tokens = {protected_token(token) for token in protected.findall(text)}
    if not source_tokens <= translated_tokens:
        codes.append("TOKEN_LOST")
    if text.count("\n") != item.source.count("\n"):
        codes.append("NEWLINE_MISMATCH")
    if structure is None and text.count("{") != text.count("}"):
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
