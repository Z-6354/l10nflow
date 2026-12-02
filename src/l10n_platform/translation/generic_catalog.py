"""Read and render supported source catalogs without executing repository code."""

import json
import re
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

import polib
import yaml

from l10n_platform.domain.catalog import ExtractedUnit, OccurrenceInput
from l10n_platform.domain.errors import DomainError
from l10n_platform.policies import LOCALE_PATTERN, LOCALIZATION

RULES = LOCALIZATION.generic_catalog
MAX_CATALOG_BYTES = RULES.max_bytes
MAX_CATALOGS = RULES.max_catalogs
PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
EXTENSIONS = {".json", ".yaml", ".yml", ".po"}
LOCALE_DIRS = tuple(tuple(directory.split("/")) for directory in RULES.directories)
SOURCE_LOCALES = frozenset(RULES.source_locales)


def target_path(path, locale=LOCALIZATION.default_locale):
    if len(locale) > 63 or not re.fullmatch(LOCALE_PATTERN, locale):
        return None
    # Never replace a source catalog with the selected target locale.
    if locale.casefold() in {code.replace("_", "-").casefold() for code in SOURCE_LOCALES}:
        return None
    if len(path) > 512 or not PATH.fullmatch(path):
        return None
    parts = path.split("/")
    if any(part.startswith(".") for part in parts):
        return None
    source = PurePosixPath(path)
    parents = tuple(parts[:-1])
    if source.suffix not in EXTENSIONS or not any(
        parents[start : start + len(directory)] == directory
        for directory in LOCALE_DIRS
        for start in range(len(parents) - len(directory) + 1)
    ):
        return None
    if source.stem in SOURCE_LOCALES:
        return str(source.with_name(locale + source.suffix))
    positions = [index for index, part in enumerate(parts[:-1]) if part in SOURCE_LOCALES]
    if len(positions) == 1:
        parts[positions[0]] = locale
        return "/".join(parts)
    return None


def _unique_mapping(pairs):
    data = {}
    for key, value in pairs:
        if not isinstance(key, str) or key in data:
            raise ValueError("invalid or duplicate catalog key")
        data[key] = value
    return data


class CatalogLoader(yaml.SafeLoader):
    pass


def _yaml_mapping(loader, node):
    return _unique_mapping(loader.construct_pairs(node))


CatalogLoader.add_constructor("tag:yaml.org,2002:map", _yaml_mapping)


def parse(path, raw):
    if len(raw.encode("utf-8")) > MAX_CATALOG_BYTES:
        raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "语言文件超过大小限制")
    suffix = PurePosixPath(path).suffix
    try:
        if suffix == ".po":
            with TemporaryDirectory() as directory:
                source = Path(directory) / "catalog.po"
                source.write_text(raw, encoding="utf-8")
                entries = polib.pofile(str(source), encoding="utf-8", check_for_duplicates=True)
            texts = {}
            for entry in entries:
                if entry.obsolete:
                    continue
                if entry.msgid_plural:
                    raise ValueError("plural PO entries require a dedicated adapter")
                key = json.dumps(
                    [entry.msgctxt, entry.msgid], ensure_ascii=False, separators=(",", ":")
                )
                texts[key] = entry.msgid
            return entries, texts
        if suffix == ".json":
            document = json.loads(raw, object_pairs_hook=_unique_mapping)
        else:
            for token in yaml.scan(raw):
                if isinstance(token, (yaml.AliasToken, yaml.AnchorToken, yaml.TagToken)):
                    raise ValueError("YAML aliases and explicit tags are unsupported")
            document = yaml.load(raw, Loader=CatalogLoader)
        texts = {}

        def walk(value, parts=()):
            if isinstance(value, dict) and len(parts) < RULES.max_depth:
                for key, child in value.items():
                    walk(child, (*parts, key))
            elif isinstance(value, str) and parts:
                key = "/" + "/".join(p.replace("~", "~0").replace("/", "~1") for p in parts)
                if value.strip():
                    texts[key] = value
            else:
                raise ValueError("catalog must be a nested string map")

        walk(document)
        return document, texts
    except (ValueError, TypeError, OSError, yaml.YAMLError, RecursionError):
        raise DomainError("SOURCE_INVALID", 409, "语言目录格式不受支持或内容无效") from None


def extract(root, paths, locale=LOCALIZATION.default_locale):
    units = []
    for path in paths:
        if target_path(path, locale) is None:
            raise DomainError("SOURCE_INVALID", 409, "语言路径不在允许范围内")
        source = root / path
        if (
            not source.resolve().is_relative_to(root.resolve())
            or source.is_symlink()
            or not source.is_file()
        ):
            raise DomainError("SOURCE_CATALOG_UNAVAILABLE", 409, "已识别的语言文件已移除")
        with source.open("rb") as stream:
            raw = stream.read(MAX_CATALOG_BYTES + 1)
        try:
            _, texts = parse(path, raw.decode("utf-8"))
            for key, text in texts.items():
                units.append(
                    ExtractedUnit(
                        source=text,
                        context=f"{path}:{key}"[:200],
                        format="icu" if "{" in text else "plain",
                        occurrences=[OccurrenceInput(platform="web", path=path, runtime_key=key)],
                    )
                )
                if len(units) > RULES.max_units:
                    raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "语言目录条目过多")
        except ValueError:
            raise DomainError("SOURCE_INVALID", 409, "语言文件编码或条目超限") from None
    if not units:
        raise DomainError("SOURCE_CATALOG_UNAVAILABLE", 409, "语言文件未包含可翻译文本")
    return units


def render(path, raw, translations, locale=LOCALIZATION.default_locale):
    document, texts = parse(path, raw)
    if translations.keys() != texts.keys() or any(
        not value.strip() for value in translations.values()
    ):
        raise DomainError("SOURCE_CONFLICT", 409, "译文与锁定语言文件不匹配")
    suffix = PurePosixPath(path).suffix
    if suffix == ".po":
        document.metadata["Language"] = locale.replace("-", "_")
        for entry in document:
            if not entry.obsolete:
                key = json.dumps(
                    [entry.msgctxt, entry.msgid], ensure_ascii=False, separators=(",", ":")
                )
                entry.msgstr = translations[key]
                entry.flags = [flag for flag in entry.flags if flag != "fuzzy"]
        return str(document)
    for key, value in translations.items():
        parts = [part.replace("~1", "/").replace("~0", "~") for part in key[1:].split("/")]
        node = document
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value
    if suffix == ".json":
        return json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    return yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
