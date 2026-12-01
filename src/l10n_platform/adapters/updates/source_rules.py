"""Read only known update settings. Upstream configuration is data, never executed."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

MAX_CONFIG_BYTES = 1024 * 1024
DESKTOP_PACKAGER = "scripts/build-desktop-artifact.ts"
DESKTOP_REPOSITORY_ENV = "T3CODE_DESKTOP_UPDATE_REPOSITORY"
EXPO_ENABLED_ENV = "T3CODE_MOBILE_UPDATES_ENABLED"
_DESKTOP_ROOTS = ("", "apps/desktop/")
_MOBILE_ROOTS = ("", "apps/mobile/")
_SCRIPT_EXTS = ("js", "cjs", "mjs", "ts", "cts", "mts")
_BUILD_CONFIGS = {
    root + name: ("build", "publish") if name == "package.json" else ("publish",)
    for root in _DESKTOP_ROOTS
    for name in (
        "package.json",
        "electron-builder.json",
        "electron-builder.yml",
        "electron-builder.yaml",
    )
}
_ELECTRON_MAIN = {
    f"{root}{name}.{ext}"
    for root in _DESKTOP_ROOTS
    for name in (
        "main",
        "electron/main",
        "electron/updater",
        "src/main",
        "src/updater",
        "src/main/index",
        "src/main/updater",
        "src/main/autoUpdater",
    )
    for ext in ("js", "cjs", "ts")
}
_EXPO_JSON = {root + "app.json" for root in _MOBILE_ROOTS}
_EXPO_SCRIPT = {f"{root}app.config.{ext}" for root in _MOBILE_ROOTS for ext in _SCRIPT_EXTS}
_TAURI = {root + "src-tauri/tauri.conf.json" for root in _DESKTOP_ROOTS} | {"tauri.conf.json"}
_LATEST = {
    root + name
    for root in _DESKTOP_ROOTS
    for name in ("update.json", "updater.json", "package.json")
}
_ANDROID = {
    root + marker: root + "android"
    for root in _MOBILE_ROOTS
    for marker in (
        "android/settings.gradle",
        "android/settings.gradle.kts",
        "android/app/build.gradle",
        "android/app/build.gradle.kts",
        "android/app/src/main/AndroidManifest.xml",
    )
}
REWRITE_PATHS = frozenset(_BUILD_CONFIGS.keys() | _EXPO_JSON)
SCAN_PATHS = tuple(
    sorted(
        REWRITE_PATHS
        | _ELECTRON_MAIN
        | _EXPO_SCRIPT
        | _TAURI
        | _LATEST
        | _ANDROID.keys()
        | {DESKTOP_PACKAGER}
    )
)
_NATIVE_KIND = "android-native"


@dataclass(frozen=True)
class _Edit:
    start: int
    end: int
    replacement: str


@dataclass(frozen=True)
class _Match:
    rule: str
    field: str
    provider: str | None = None
    url: str | None = None
    repository: str | None = None
    environment: tuple[str, ...] = ()
    edit: _Edit | None = None

    def record(self, path):
        result = {"rule": self.rule, "path": path, "field": self.field}
        for key in ("provider", "url", "repository"):
            if (value := getattr(self, key)) is not None:
                result[key] = value
        if self.environment:
            result["environment"] = list(self.environment)
        return result


def _literal_url(value):
    if not isinstance(value, str) or not value or any(ord(char) <= 32 for char in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme in {"https", "http"} and url.hostname and url.username is None:
            return url._replace(query="", fragment="").geturl()
    except ValueError:
        pass
    return None


class _ConfigLoader(yaml.BaseLoader):
    def compose_node(self, parent, index):
        event = self.peek_event()
        if getattr(event, "anchor", None) is not None or getattr(event, "tag", None) is not None:
            raise ValueError("Only literal config nodes are supported")
        return super().compose_node(parent, index)


def _config(path, text):
    try:
        if path.endswith(".json"):
            json.loads(text)  # JSON paths use strict JSON syntax, not YAML's extensions.
        return yaml.compose(text, Loader=_ConfigLoader)
    except (yaml.YAMLError, ValueError, RecursionError):
        return None


def _fields(node):
    if not isinstance(node, MappingNode):
        return {}
    fields = {}
    for key, value in node.value:
        if not isinstance(key, ScalarNode) or key.value in fields or key.value == "<<":
            return {}
        fields[key.value] = value
    return fields


def _at(node, *parts):
    for part in parts:
        node = _fields(node).get(part)
    return node


def _scalar(node):
    return node.value if isinstance(node, ScalarNode) else None


def _edit(node, replacement):
    return _Edit(node.start_mark.index, node.end_mark.index, replacement)


def _publish(root, parts, electron_url):
    publish = _at(root, *parts)
    entries = publish.value if isinstance(publish, SequenceNode) else [publish]
    for index, node in enumerate(entries):
        fields = _fields(node)
        provider = _scalar(fields.get("provider"))
        field = ".".join(parts) + (f"[{index}]" if isinstance(publish, SequenceNode) else "")
        if provider == "generic":
            url_node = fields.get("url")
            if url := _literal_url(_scalar(url_node)):
                edit = (
                    _edit(url_node, json.dumps(electron_url))
                    if electron_url and len(entries) == 1 and url_node.style not in {"|", ">"}
                    else None
                )
                yield _Match("electron-publish", field, provider, url, edit=edit)
        elif provider == "github":
            owner, repo = (_scalar(fields.get(key)) for key in ("owner", "repo"))
            repository = "/".join((owner, repo)) if owner and repo else None
            if repository and not re.fullmatch(r"[\w.-]+/[\w.-]+", repository, re.ASCII):
                repository = None
            edit = None
            # GitHub-specific options cannot accompany the generic provider. Leave mixed,
            # custom or multi-provider builds for the trusted build adapter to handle.
            github_keys = {
                "provider",
                "owner",
                "repo",
                "releaseType",
                "private",
                "host",
                "protocol",
            }
            if electron_url and len(entries) == 1 and fields.keys() <= github_keys:
                replacement = json.dumps({"provider": "generic", "url": electron_url})
                end = max(value.end_mark.index for value in fields.values())
                if node.flow_style:
                    end = node.end_mark.index
                edit = _Edit(node.start_mark.index, end, replacement)
            yield _Match("electron-publish", field, provider, repository=repository, edit=edit)


def _structured(path, text, electron_url):
    root = _config(path, text)
    if path in _BUILD_CONFIGS:
        yield from _publish(root, _BUILD_CONFIGS[path], electron_url)
    if path in _EXPO_JSON:
        updates = _at(root, "expo", "updates")
        if url := _literal_url(_scalar(_at(updates, "url"))):
            enabled = _at(updates, "enabled")
            edit = None
            if enabled is None:
                start = updates.start_mark.index + 1
                edit = _Edit(start, start, '"enabled": false, ')
            elif _scalar(enabled) == "true":
                edit = _edit(enabled, "false")
            yield _Match("expo-ota", "expo.updates.url", "expo", url, edit=edit)
    if path in _TAURI:
        endpoints = _at(root, "plugins", "updater", "endpoints")
        if isinstance(endpoints, SequenceNode):
            for index, item in enumerate(endpoints.value):
                if url := _literal_url(_scalar(item)):
                    yield _Match("tauri-updater", f"plugins.updater.endpoints[{index}]", url=url)
    if path in _LATEST:
        for keys in (("updateCheckUrl",), ("updates", "checkUrl"), ("updater", "url")):
            if path == "package.json" or path.endswith("/package.json"):
                keys = ("config", *keys)
            if (url := _literal_url(_scalar(_at(root, *keys)))) and urlsplit(url).path.endswith(
                "/releases/latest"
            ):
                yield _Match("releases-latest", ".".join(keys), url=url)


# Recognize literal declarations in fixed script paths without importing any JS.
# Consume comments, strings and templates as whole tokens to avoid matching inside them.
_TOKEN = re.compile(
    r"\s+|//[^\r\n]*|/\*[\s\S]*?\*/|"
    r""""(?:\\[\s\S]|[^"\\\r\n])*"|'(?:\\[\s\S]|[^'\\\r\n])*'|"""
    r"`(?:\\[\s\S]|[^`\\])*`|[\w$]+|[^\s]"
)


def _script_tokens(text):
    return [
        token
        for token in _TOKEN.finditer(text)
        if not token[0].isspace() and not token[0].startswith(("//", "/*"))
    ]


def _quoted(token):
    if token[:1] in {'"', "'"} and token[-1:] == token[:1] and "\\" not in token:
        return token[1:-1]
    return None


def _object_fields(tokens, start):
    """Return immediate object property value tokens for the supported literal syntax."""
    depth, fields = 0, {}
    for index in range(start, len(tokens)):
        word = tokens[index][0]
        if word in {"{", "(", "["}:
            depth += 1
        elif word in {"}", ")", "]"}:
            depth -= 1
            if depth == 0:
                return fields
        elif (
            depth == 1
            and index + 2 < len(tokens)
            and tokens[index - 1][0] in {"{", ","}
            and tokens[index + 1][0] == ":"
        ):
            key = _quoted(word) or word
            if key in fields:
                return {}
            fields[key] = index + 2
    return {}


def _script(path, text):
    tokens = _script_tokens(text)
    words = [token[0] for token in tokens]
    if path == DESKTOP_PACKAGER:
        environment = tuple(
            name
            for name in (DESKTOP_REPOSITORY_ENV, "GITHUB_REPOSITORY")
            if any(_quoted(word) == name or word == name for word in words)
        )
        if DESKTOP_REPOSITORY_ENV in environment and any(
            words[i] == ":" and _quoted(words[i + 1]) == "github"
            for i in range(1, len(words) - 1)
            if words[i - 1] == "provider"
        ):
            yield _Match("electron-packager-env", "publish", "github", environment=environment)
        return
    if path in _EXPO_SCRIPT:
        for index in range(1, len(words) - 3):
            if (
                words[index - 1] not in {"{", ","}
                or (words[index] != "updates" and _quoted(words[index]) != "updates")
                or words[index + 1 : index + 3] != [":", "{"]
            ):
                continue
            fields = _object_fields(tokens, index + 2)
            url_index = fields.get("url")
            if url_index is None or words[url_index + 1 : url_index + 2] not in ([","], ["}"]):
                continue
            if url := _literal_url(_quoted(words[url_index])):
                environment = (EXPO_ENABLED_ENV,) if EXPO_ENABLED_ENV in words else ()
                yield _Match("expo-ota", "updates.url", "expo", url, environment=environment)
        return
    for index in range(len(words) - 5):
        if words[index : index + 4] != ["autoUpdater", ".", "setFeedURL", "("]:
            continue
        value = index + 4
        if words[value] == "{":
            fields = _object_fields(tokens, value)
            provider = _quoted(words[fields["provider"]]) if "provider" in fields else None
            if provider == "github":
                yield _Match("electron-feed-call", "autoUpdater.setFeedURL", provider)
            if provider != "generic" or "url" not in fields:
                continue
            value = fields["url"]
        if words[value + 1 : value + 2] not in ([")"], [","], ["}"]):
            continue
        if url := _literal_url(_quoted(words[value])):
            # Script matches are advisory unless the source is a parsed config file.
            # A lexer cannot establish that a setFeedURL call refers to Electron's object.
            yield _Match("electron-feed-call", "autoUpdater.setFeedURL", "generic", url)


def _matches(path, text, electron_url=None):
    if path not in SCAN_PATHS or path in _ANDROID:
        return []
    script = path in _ELECTRON_MAIN or path in _EXPO_SCRIPT or path == DESKTOP_PACKAGER
    return list(_script(path, text) if script else _structured(path, text, electron_url))


def scan(root: Path):
    """Return JSON-ready detections in stable path/config order, without writing to root."""
    rows, android_dirs = [], set()
    for path in SCAN_PATHS:
        file = root / path
        if any((root / parent).is_symlink() for parent in Path(path).parents) or file.is_symlink():
            continue
        try:
            if not file.is_file() or file.stat().st_size > MAX_CONFIG_BYTES:
                continue
            if path in _ANDROID:
                android_dirs.add(_ANDROID[path])
            else:
                text = file.read_bytes().decode("utf-8")
                rows.extend(match.record(path) for match in _matches(path, text))
        except (OSError, UnicodeError):
            continue
    return rows + [
        {"rule": _NATIVE_KIND, "path": path, "field": "gradle-project"}
        for path in sorted(android_dirs)
    ]


def rewrite_paths(detections):
    return sorted({row["path"] for row in detections if row["path"] in REWRITE_PATHS})


def rewrite(path, text, detections, *, electron_url=None, disable_expo=False):
    """Re-parse and apply only exact detections from the locked source config."""
    if electron_url is not None and (
        _literal_url(electron_url) != electron_url or not electron_url.startswith("https://")
    ):
        raise ValueError("Electron generic feed must be an HTTPS URL without query or fragment")
    edits = []
    for match in _matches(path, text, electron_url):
        if (
            match.edit
            and match.record(path) in detections
            and (match.rule != "expo-ota" or disable_expo)
        ):
            edits.append(match.edit)
    for edit in sorted(edits, key=lambda edit: edit.start, reverse=True):
        text = text[: edit.start] + edit.replacement + text[edit.end :]
    return text
