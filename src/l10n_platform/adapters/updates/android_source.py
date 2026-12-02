"""Inject a signed, streaming Android channel checker into a source tree."""

# ruff: noqa: E501

import base64
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

if __name__ == "__main__":
    # The immutable workflow executes this module with only the Python standard library.
    class DomainError(ValueError):
        def __init__(self, _code, _status, message):
            super().__init__(message)
else:
    from l10n_platform.application.display_name import localized_name
    from l10n_platform.domain.errors import DomainError

ANDROID_NS = "http://schemas.android.com/apk/res/android"
KOTLIN_PATH = Path("app/src/main/java/com/l10nflow/update/L10nFlowUpdate.kt")
VALUES_PATH = Path("app/src/main/res/values/l10nflow_update.xml")
PROVIDER_PATH = Path("app/src/main/res/xml/l10nflow_paths.xml")
TINK_DEPENDENCY = '    implementation("com.google.crypto.tink:tink-android:1.18.0")'


@dataclass(frozen=True)
class AndroidUpdateConfig:
    channel_url: str
    public_key_pem: str | None = None
    max_download_bytes: int = 2 * 1024 * 1024 * 1024
    application_name: str = "T3 Code"
    project_id: str | None = None
    build_version: str | None = None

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


KOTLIN = r"""package com.l10nflow.update

import android.app.Activity
import android.app.AlertDialog
import android.content.Context
import android.content.Intent
import androidx.core.content.FileProvider
import com.google.crypto.tink.subtle.Ed25519Verify
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest
import android.util.Base64
import kotlin.concurrent.thread
import org.json.JSONArray
import org.json.JSONObject

class L10nFlowFileProvider : FileProvider()

/** Generated signed-channel updater. */
object L10nFlowUpdate {
    private fun quote(value: String): String {
        val out = StringBuilder("\"")
        value.forEach { ch ->
            when (ch) {
                '\\' -> out.append("\\\\")
                '"' -> out.append("\\\"")
                '\b' -> out.append("\\b")
                '\u000c' -> out.append("\\f")
                '\n' -> out.append("\\n")
                '\r' -> out.append("\\r")
                '\t' -> out.append("\\t")
                else -> if (ch.code < 0x20) out.append("\\u%04x".format(ch.code)) else out.append(ch)
            }
        }
        return out.append("\"").toString()
    }
    private fun canonical(value: Any?): String = when (value) {
        is JSONObject -> value.keys().asSequence().toList().sorted().joinToString(",", "{", "}") { key -> quote(key) + ":" + canonical(value.get(key)) }
        is JSONArray -> (0 until value.length()).joinToString(",", "[", "]") { canonical(value.get(it)) }
        JSONObject.NULL -> "null"
        is String -> quote(value)
        is Number, is Boolean -> value.toString()
        else -> throw SecurityException("unsupported manifest value")
    }
    private fun publicKey(context: Context): ByteArray {
        val id = context.resources.getIdentifier("l10nflow_public_key", "string", context.packageName)
        val pem = context.resources.getString(id)
        val encoded = pem.replace("-----BEGIN PUBLIC KEY-----", "").replace("-----END PUBLIC KEY-----", "")
        return Base64.decode(encoded, Base64.DEFAULT).copyOfRange(12, 44)
    }
    private fun verify(context: Context, manifest: JSONObject): JSONObject {
        if (manifest.getInt("schema_version") != 1) throw SecurityException("unsupported channel schema")
        val signed = manifest.getJSONObject("signed")
        val signature = manifest.getJSONArray("signatures").getJSONObject(0)
        if (signature.getString("alg") != "Ed25519") throw SecurityException("unsupported signature")
        val bytes = Base64.decode(signature.getString("sig"), Base64.URL_SAFE)
        Ed25519Verify(publicKey(context)).verify(bytes, canonical(signed).toByteArray(Charsets.UTF_8))
        if (signed.getLong("expires_at") <= System.currentTimeMillis() / 1000) throw SecurityException("expired channel")
        val project = context.resources.getIdentifier("l10nflow_project_id", "string", context.packageName)
        val arch = context.resources.getIdentifier("l10nflow_channel_arch", "string", context.packageName)
        if (signed.getString("project_id") != context.resources.getString(project) ||
            signed.getString("platform") != "android" || signed.getString("arch") != context.resources.getString(arch) ||
            signed.getString("channel") != "stable") throw SecurityException("wrong channel")
        return signed
    }

    private val checking = java.util.concurrent.atomic.AtomicBoolean()

    fun check(activity: Activity) {
        if (!checking.compareAndSet(false, true)) return
        thread { checkInBackground(activity) }
    }

    private val releaseVersion = Regex("(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)\\.([1-9][0-9]{0,8})")

    private fun open(value: String): HttpURLConnection {
        val url = URL(value)
        if (url.protocol != "https" || url.userInfo != null) throw SecurityException("HTTPS required")
        return (url.openConnection() as HttpURLConnection).apply {
            instanceFollowRedirects = false
            connectTimeout = 15000
            readTimeout = 15000
        }
    }

    private fun checkInBackground(activity: Activity) {
        val context = activity.applicationContext
        try {
            val endpoint = context.resources.getIdentifier("l10nflow_channel_url", "string", context.packageName)
            val connection = open(context.resources.getString(endpoint))
            val manifestBytes = try {
                if (connection.responseCode != 200) return
                connection.inputStream.use { input ->
                    val output = java.io.ByteArrayOutputStream()
                    val buffer = ByteArray(8192)
                    while (true) {
                        val count = input.read(buffer)
                        if (count < 0) break
                        if (output.size() + count > 1048576) throw SecurityException("manifest too large")
                        output.write(buffer, 0, count)
                    }
                    output.toByteArray()
                }
            } finally { connection.disconnect() }
            val signed = verify(context, JSONObject(manifestBytes.toString(Charsets.UTF_8)))
            val versionName = context.packageManager.getPackageInfo(context.packageName, 0).versionName ?: return
            val current = releaseVersion.matchEntire(versionName)?.groupValues ?: return
            val latest = releaseVersion.matchEntire(signed.getJSONObject("release").getString("version"))?.groupValues ?: return
            if (current[1] != latest[1] || current[2] != latest[2] || latest[3].toInt() <= current[3].toInt()) return
            val prefs = context.getSharedPreferences("l10nflow-update", Context.MODE_PRIVATE)
            val sequence = signed.getLong("sequence")
            if (sequence < prefs.getLong("sequence", 1)) return
            val artifact = signed.getJSONArray("artifacts").let { array -> (0 until array.length()).map { array.getJSONObject(it) }.single { it.getString("kind") == "installer" } }
            val url = artifact.getString("url")
            val expectedSize = artifact.getLong("size")
            if (expectedSize <= 0 || expectedSize > __MAX_DOWNLOAD_BYTES__L) throw SecurityException("invalid APK size")
            val directory = File(context.cacheDir, "l10nflow-updates").apply { mkdirs() }
            val apk = open(url)
            val file = File(directory, "$sequence.apk")
            val digest = MessageDigest.getInstance("SHA-256")
            var total = 0L
            try {
                if (apk.responseCode != 200) return
                apk.inputStream.use { input -> file.outputStream().use { output ->
                    val buffer = ByteArray(1024 * 1024)
                    while (true) {
                        val count = input.read(buffer)
                        if (count < 0) break
                        total += count
                        if (total > expectedSize) throw SecurityException("APK size limit")
                        digest.update(buffer, 0, count)
                        output.write(buffer, 0, count)
                    }
                } }
                if (total != expectedSize || digest.digest().joinToString("") { "%02x".format(it) } != artifact.getString("sha256")) throw SecurityException("APK digest mismatch")
            } catch (error: Exception) {
                file.delete()
                throw error
            } finally { apk.disconnect() }
            prefs.edit().putLong("sequence", sequence).apply()
            activity.runOnUiThread {
                if (!activity.isDestroyed && !activity.isFinishing) {
                    AlertDialog.Builder(activity).setTitle("发现新版本")
                        .setMessage("是否安装已验证的更新？")
                        .setNegativeButton(android.R.string.cancel, null)
                        .setPositiveButton("安装") { _, _ ->
                            val uri = FileProvider.getUriForFile(context, context.packageName + ".l10nflow.updates", file)
                            val intent = Intent(Intent.ACTION_VIEW).setDataAndType(uri, "application/vnd.android.package-archive")
                                .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                            activity.startActivity(intent)
                        }.show()
                }
            }
        } catch (_: Exception) {
            // A failed update check must not prevent app startup.
        } finally { checking.set(false) }
    }
}
"""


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
    gradle = _gradle_patch(root, config.build_version) if startup is not None else None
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
        '<paths xmlns:android="http://schemas.android.com/apk/res/android"><cache-path name="updates" path="l10nflow-updates/" /></paths>\n',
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
    source.write_text(
        KOTLIN.replace("__MAX_DOWNLOAD_BYTES__", str(config.max_download_bytes)),
        encoding="utf-8",
    )
    for patch in (startup, gradle):
        if patch is not None:
            path, content = patch
            path.write_text(content, encoding="utf-8")
    return {"manifest": str(manifest_path), "config": str(values), "source": str(source)}


def _gradle_patch(root, version):
    path = _safe_output(root, Path("app/build.gradle"))
    if not path.is_file():
        raise DomainError("SOURCE_INVALID", 409, "Expo build.gradle 不存在")
    text = path.read_text(encoding="utf-8")
    updates = [
        (r"(?m)^([ \t]*versionCode)[ \t]+[0-9]+[ \t]*$", " " + version.rsplit(".", 1)[1]),
        (r'(?m)^([ \t]*versionName)[ \t]+"[^"\n]+"[ \t]*$', f' "{version}"'),
    ]
    if TINK_DEPENDENCY not in text:
        updates.append((r"(?m)^(dependencies[ \t]*\{)[ \t]*$", "\n" + TINK_DEPENDENCY))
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


def android_patch_script() -> str:
    from inspect import getsource

    # The template itself carries the reviewed patcher. No upstream or mutable download
    # supplies code for the native changes, and `python3 -I` isolates the working tree.
    return (
        Path(__file__).read_text(encoding="utf-8").rstrip()
        + "\n\n"
        + getsource(localized_name)
        + "\n_main()"
    )


def _main():
    patch_android_source(
        Path("android"),
        AndroidUpdateConfig(
            channel_url=os.environ["L10NFLOW_UPDATE_URL"],
            public_key_pem=os.environ["L10NFLOW_UPDATE_PUBLIC_KEY"],
            project_id=os.environ["L10NFLOW_UPDATE_PROJECT_ID"],
            build_version=os.environ["BUILD_VERSION"],
        ),
    )
