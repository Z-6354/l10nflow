import hashlib
import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from string import Template

from pydantic import Field, field_validator

from l10n_platform.builtin_resources import load_yaml
from l10n_platform.policies import LOCALIZATION, Rules, locale_name


class PromptTemplate(Rules):
    version: str = Field(pattern=r"^[A-Za-z0-9_.-]+$", max_length=64)
    system: str = Field(min_length=1, max_length=32768)
    user: str = Field(default="$payload", min_length=1, max_length=4096)

    @field_validator("user")
    @classmethod
    def include_payload_once(cls, value):
        template = Template(value)
        if not template.is_valid() or template.get_identifiers() != ["payload"]:
            raise ValueError("The user template must contain a $payload placeholder")
        marker = "\x00"
        if template.substitute(payload=marker).count(marker) != 1:
            raise ValueError("The user template must contain exactly one $payload placeholder")
        return value


@dataclass(frozen=True)
class TranslationPrompt:
    version: str
    system: str
    user: str


@cache
def _builtin_prompt():
    return PromptTemplate.model_validate(load_yaml("builtin/prompts/translation.yaml"))


def load_prompt(locale=LOCALIZATION.default_locale, *, directory: Path | None = None):
    template = _builtin_prompt()
    if directory is not None:
        path = directory.expanduser() / "translation.yaml"
        template = PromptTemplate.model_validate(
            load_yaml("builtin/prompts/translation.yaml", path)
        )
    system = Template(template.system).substitute(
        target_language=locale_name(locale), locale=locale
    )
    version = template.version
    if directory is not None:
        # A local override can change while a worker is running. Pin both its text and revision.
        version += "+" + hashlib.sha256(json.dumps([system, template.user]).encode()).hexdigest()
    return TranslationPrompt(version, system, template.user)


def user_prompt(items, glossary, *, template="$payload"):
    payload = {"items": items}
    if glossary:
        payload["glossary"] = glossary
    payload = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return Template(template).substitute(payload=payload)
