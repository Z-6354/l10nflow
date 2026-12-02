import re
import unicodedata
from typing import Literal

from pydantic import Field

from l10n_platform.domain.config import Contract, digest
from l10n_platform.policies import LOCALIZATION, Locale

RULES_VERSION = "catalog-rules-1"
FORMATS = ("plain", "icu", "gt_segments", "native_resource")

ICU = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*(?:,[^}]*)?\}")
PLACEHOLDER = re.compile(
    r"\{\{[^{}]+\}\}|\{[^{}]+\}|%(?:\d+\$)?[-+0 #]*\d*(?:\.\d+)?[sdifuxXeEgGc]"
)
TAG_TOKEN = re.compile(r"<\s*(/?)\s*([A-Za-z][A-Za-z0-9]*)([^>]*?)(/?)\s*>")
TOKENS = re.compile(r"`[^`]+`|https?://[^\s<>]+|\{\{[^{}]+\}\}|\{[^{}]+\}|%[sdifuxX]")


def normalize_source(text: str) -> str:
    """Only line-ending and Unicode form normalization; whitespace semantics stay intact."""
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))


def placeholders(text: str) -> list[str]:
    """Every placeholder occurrence, including duplicates, in sorted order."""
    return sorted(PLACEHOLDER.findall(text))


def tag_sequence(text: str) -> list[tuple[bool, str, bool]]:
    """Open/close/self-closing tag structure, preserving order and nesting."""
    return [
        (bool(close), name.lower(), bool(self_close))
        for close, name, _, self_close in TAG_TOKEN.findall(text)
    ]


def source_digest(text: str, fmt: str) -> str:
    return digest(
        {"source": text, "format": fmt, "placeholders": placeholders(text), "rules": RULES_VERSION}
    )


class ExtractedUnit(Contract):
    unit_id: str | None = Field(default=None, max_length=64)
    source: str = Field(min_length=1, max_length=20000)
    context: str = Field(default="", max_length=200)
    format: Literal["plain", "icu", "gt_segments", "native_resource"] = "plain"
    placeholders: list[str] = Field(default_factory=list, max_length=100)
    occurrences: list["OccurrenceInput"] = Field(min_length=1, max_length=2000)


class OccurrenceInput(Contract):
    platform: Literal["web", "windows", "android", "linux"]
    path: str = Field(min_length=1, max_length=512)
    runtime_key: str = Field(min_length=1, max_length=256)


class ExtractorRequest(Contract):
    protocol: Literal["extractor.v1"] = "extractor.v1"
    request_id: str
    source_root: str
    source_digest: str
    platforms: list[str]
    adapter_revision: str


class ExtractorResult(Contract):
    units: list[ExtractedUnit] = Field(max_length=100000)


class TranslationItem(Contract):
    id: str
    source: str
    context: str = ""
    format: str = "plain"
    placeholders: list[str] = Field(default_factory=list)


class TranslationRequest(Contract):
    schema_version: Literal[1] = 1
    job_id: str
    project_id: str
    source_digest: str
    locale: Locale = LOCALIZATION.default_locale
    policy_revision: str
    glossary_revision: str
    items: list[TranslationItem] = Field(min_length=1, max_length=200)


class TranslationResult(Contract):
    schema_version: Literal[1] = 1
    translations: list["TranslationOutput"] = Field(max_length=200)


class TranslationOutput(Contract):
    id: str
    text: str


ExtractedUnit.model_rebuild()
TranslationResult.model_rebuild()
