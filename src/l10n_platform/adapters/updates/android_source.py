"""Inject a signed, streaming Android channel checker into a source tree."""

# ruff: noqa: E501

import base64
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from inspect import getsource
from pathlib import Path
from urllib.parse import urlsplit

from l10n_platform.application.display_name import localized_name
from l10n_platform.domain.errors import DomainError
from l10n_platform.package_data import render_template, template_text
from l10n_platform.toolchains import Toolchains, default_toolchains

ANDROID_NS = "http://schemas.android.com/apk/res/android"
KOTLIN_PATH = Path("app/src/main/java/com/l10nflow/update/L10nFlowUpdate.kt")
VALUES_PATH = Path("app/src/main/res/values/l10nflow_update.xml")
PROVIDER_PATH = Path("app/src/main/res/xml/l10nflow_paths.xml")


@dataclass(frozen=True)
class AndroidUpdateConfig:
    channel_url: str
    public_key_pem: str | None = None
    max_download_bytes: int = 2 * 1024 * 1024 * 1024
    application_name: str = "T3 Code"
    project_id: str | None = None
    build_version: str | None = None
    toolchains: Toolchains = field(default_factory=default_toolchains)

    @property
    def channel_arch(self):
        match = re.search(
            r"/channels/android/([A-Za-z0-9_-]{1,32})/stable\.json$",
            urlsplit(self.channel_url).path,
        )
        return match.group(1) if match else None

    def validate(self):
        parsed = urlsplit(self.channel_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise DomainError("CONFIG_INVALID", 422, "Android 更新渠道必须是无凭据的 HTTPS URL")
        localized_name(self.application_name)
        if not 0 < self.max_download_bytes <= 2 * 1024 * 1024 * 1024:
            raise DomainError("CONFIG_INVALID", 422, "Android 下载上限无效")
        if self.public_key_pem is not None:
            if self.project_id is None or not re.fullmatch(r"[a-zA-Z0-9-]+", self.project_id):
                raise DomainError("CONFIG_INVALID", 422, "Android 签名更新缺少有效的项目 ID")
            if self.channel_arch is None:
                raise DomainError("CONFIG_INVALID", 422, "Android 签名更新渠道路径无效")
            if (
                not re.fullmatch(
                    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.[1-9][0-9]{0,8}", self.build_version or ""
                )
                or len(self.build_version) > 32
            ):
                raise DomainError("CONFIG_INVALID", 422, "Android 构建版本无效")
            lines = self.public_key_pem.strip().splitlines()
            try:
                if lines[:1] != ["-----BEGIN PUBLIC KEY-----"] or lines[-1:] != [
                    "-----END PUBLIC KEY-----"
                ]:
                    raise ValueError
                der = base64.b64decode("".join(lines[1:-1]), validate=True)
                # RFC 8410 SubjectPublicKeyInfo with OID 1.3.101.112 and a 32-byte key.
                if len(der) != 44 or not der.startswith(bytes.fromhex("302a300506032b6570032100")):
                    raise ValueError
            except ValueError:
                raise DomainError(
                    "CONFIG_INVALID", 422, "Android 公钥不是有效 Ed25519 PEM"
                ) from None
        return self


def _safe_output(root: Path, relative: Path) -> Path:
    root = root.resolve()
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise DomainError("SOURCE_INVALID", 409, "Android 输出路径包含符号链接")
    if not current.parent.resolve().is_relative_to(root):
        raise DomainError("SOURCE_INVALID", 409, "Android 输出路径越界")
    return current


def patch_android_source(root: Path, config: AndroidUpdateConfig):
    config.validate()
    root = root.resolve()
    manifest_path = _safe_output(root, Path("app/src/main/AndroidManifest.xml"))
    if not manifest_path.is_file():
        raise DomainError("SOURCE_INVALID", 409, "Android Manifest 不存在")
    try:
        tree = ET.parse(manifest_path)
        manifest = tree.getroot()
    except ET.ParseError:
        raise DomainError("SOURCE_INVALID", 409, "Android Manifest XML 无效") from None
    name = f"{{{ANDROID_NS}}}name"
    permission = "android.permission.REQUEST_INSTALL_PACKAGES"
    if not any(node.tag == "uses-permission" and node.get(name) == permission for node in manifest):
        ET.SubElement(manifest, "uses-permission", {name: permission})
    application = next((node for node in manifest if node.tag == "application"), None)
    if application is None:
        raise DomainError("SOURCE_INVALID", 409, "Android Application 节点无效")
    label_attr = f"{{{ANDROID_NS}}}label"
    application.set(label_attr, "@string/l10nflow_app_name")
    startup = _startup_hook(root, application) if config.public_key_pem else None
    gradle = _gradle_patch(root, config) if startup is not None else None
    value_attr = f"{{{ANDROID_NS}}}value"
    for metadata in application.findall("meta-data"):
        if metadata.get(name) == "expo.modules.updates.EXPO_UPDATE_URL":
            application.remove(metadata)
        elif metadata.get(name) == "expo.modules.updates.ENABLED":
            metadata.set(value_attr, "false")
    provider_name = "com.l10nflow.update.L10nFlowFileProvider"
    if not any(
        node.tag == "provider"
        and node.get(name) == provider_name
        and node.get(f"{{{ANDROID_NS}}}authorities") == "${applicationId}.l10nflow.updates"
        for node in application
    ):
        provider = ET.SubElement(
            application,
            "provider",
            {
                name: provider_name,
                f"{{{ANDROID_NS}}}authorities": "${applicationId}.l10nflow.updates",
                f"{{{ANDROID_NS}}}exported": "false",
                f"{{{ANDROID_NS}}}grantUriPermissions": "true",
            },
        )
        ET.SubElement(
            provider,
            "meta-data",
            {
                name: "android.support.FILE_PROVIDER_PATHS",
                f"{{{ANDROID_NS}}}resource": "@xml/l10nflow_paths",
            },
        )
    ET.register_namespace("android", ANDROID_NS)
    tree.write(manifest_path, encoding="utf-8", xml_declaration=True)
    paths = _safe_output(root, PROVIDER_PATH)
    paths.parent.mkdir(parents=True, exist_ok=True)
    paths.write_text(
        template_text("android/l10nflow_paths.xml"),
        encoding="utf-8",
    )
    values = _safe_output(root, VALUES_PATH)
    values.parent.mkdir(parents=True, exist_ok=True)
    try:
        values_tree = (
            ET.parse(values) if values.is_file() else ET.ElementTree(ET.Element("resources"))
        )
        resources = values_tree.getroot()
        if resources.tag != "resources":
            raise ET.ParseError("resources root required")
    except ET.ParseError:
        raise DomainError("SOURCE_INVALID", 409, "Android values XML 无效") from None
    names = {
        "l10nflow_app_name": localized_name(config.application_name),
        "l10nflow_channel_url": config.channel_url,
        "l10nflow_channel_arch": config.channel_arch or "",
        "l10nflow_public_key": config.public_key_pem or "",
        "l10nflow_project_id": config.project_id or "",
    }
    for resource_name, value in names.items():
        node = next(
            (
                item
                for item in resources
                if item.tag == "string" and item.get("name") == resource_name
            ),
            None,
        )
        if node is None:
            node = ET.SubElement(resources, "string", {"name": resource_name})
        node.text = value
        if resource_name != "app_name":
            node.set("translatable", "false")
    values_tree.write(values, encoding="utf-8", xml_declaration=True)
    source = _safe_output(root, KOTLIN_PATH)
    source.parent.mkdir(parents=True, exist_ok=True)
    kotlin = _kotlin(config.toolchains)
    source.write_text(
        kotlin.replace("__MAX_DOWNLOAD_BYTES__", str(config.max_download_bytes)),
        encoding="utf-8",
    )
    for patch in (startup, gradle):
        if patch is not None:
            path, content = patch
            path.write_text(content, encoding="utf-8")
    return {"manifest": str(manifest_path), "config": str(values), "source": str(source)}


def _gradle_patch(root, config):
    version = config.build_version
    tink_dependency = render_template(
        "android/tink.gradle", tink_version=config.toolchains.tink_version
    ).rstrip("\n")
    path = _safe_output(root, Path("app/build.gradle"))
    if not path.is_file():
        raise DomainError("SOURCE_INVALID", 409, "Expo build.gradle 不存在")
    text = path.read_text(encoding="utf-8")
    updates = [
        (r"(?m)^([ \t]*versionCode)[ \t]+[0-9]+[ \t]*$", " " + version.rsplit(".", 1)[1]),
        (r'(?m)^([ \t]*versionName)[ \t]+"[^"\n]+"[ \t]*$', f' "{version}"'),
    ]
    if tink_dependency not in text:
        updates.append((r"(?m)^(dependencies[ \t]*\{)[ \t]*$", "\n" + tink_dependency))
    for pattern, suffix in updates:
        text, count = re.subn(pattern, r"\g<1>" + suffix, text)
        if count != 1:
            raise DomainError("SOURCE_INVALID", 409, "未识别 Expo Gradle 更新配置")
    return path, text


def _startup_hook(root, application):
    android_name = f"{{{ANDROID_NS}}}name"
    launchers = [
        activity.get(android_name, "")
        for activity in application.findall("activity")
        if any(
            any(
                action.get(android_name) == "android.intent.action.MAIN"
                for action in intent.findall("action")
            )
            and any(
                category.get(android_name) == "android.intent.category.LAUNCHER"
                for category in intent.findall("category")
            )
            for intent in activity.findall("intent-filter")
        )
    ]
    if len(launchers) == 1 and (name := launchers[0]) and name.rsplit(".", 1)[-1] == "MainActivity":
        java = _safe_output(root, Path("app/src/main/java"))
        candidates = list(java.rglob("MainActivity.kt"))
        if "." in name and not name.startswith("."):
            candidates = [
                path
                for path in candidates
                if path.relative_to(java).as_posix() == name.replace(".", "/") + ".kt"
            ]
        if len(candidates) == 1:
            path = _safe_output(root, candidates[0].relative_to(root))
            text = path.read_text(encoding="utf-8")
            anchor = re.compile(
                r"(?m)^([ \t]*)super\.onCreate\((?:null|savedInstanceState)\)[ \t]*$"
            )
            call = "com.l10nflow.update.L10nFlowUpdate.check(this)"
            if len(anchor.findall(text)) == 1:
                return path, text if call in text else anchor.sub(
                    lambda m: f"{m[0]}\n{m[1]}{call}", text
                )
    raise DomainError("SOURCE_INVALID", 409, "无法识别 Expo MainActivity 启动入口")


def _kotlin(toolchains: Toolchains) -> str:
    return render_template("android/L10nFlowUpdate.kt", android_arch=toolchains.android_arch)


def android_patch_script(toolchains: Toolchains | None = None) -> str:
    """Embed the reviewed patcher and resources into the standard-library-only workflow."""
    toolchains = toolchains or default_toolchains()
    # Preserve the historical standalone source representation for immutable workflow hashes.
    # The local adapter uses the same functions, with external resources supplied at runtime.
    config = (
        getsource(AndroidUpdateConfig)
        .rstrip()
        .replace("    toolchains: Toolchains = field(default_factory=default_toolchains)\n", "")
    )
    patcher = (
        getsource(patch_android_source)
        .rstrip()
        .replace(
            "_gradle_patch(root, config)",
            "_gradle_patch(root, config.build_version)",
        )
        .replace(
            'template_text("android/l10nflow_paths.xml")',
            repr(template_text("android/l10nflow_paths.xml")),
        )
        .replace("    kotlin = _kotlin(config.toolchains)\n", "")
        .replace("kotlin.replace(", "KOTLIN.replace(")
    )
    gradle = getsource(_gradle_patch).split("    path = _safe_output", 1)[1]
    gradle = ("def _gradle_patch(root, version):\n    path = _safe_output" + gradle).replace(
        "tink_dependency", "TINK_DEPENDENCY"
    )
    return render_template(
        "android/update-patch.py.tmpl",
        AndroidUpdateConfig=config,
        safe_output=getsource(_safe_output).rstrip(),
        patch_android_source=patcher,
        gradle_patch=gradle.rstrip(),
        startup_hook=getsource(_startup_hook).rstrip(),
        kotlin=_kotlin(toolchains),
        localized_name=getsource(localized_name).rstrip(),
        tink_dependency=render_template(
            "android/tink.gradle", tink_version=toolchains.tink_version
        ).rstrip("\n"),
    )
