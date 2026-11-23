"""Inject a signed, streaming Android channel checker into a source tree."""

# ruff: noqa: E501

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from l10n_platform.application.display_name import localized_name
from l10n_platform.domain.errors import DomainError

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
            try:
                key = serialization.load_pem_public_key(self.public_key_pem.encode())
            except (ValueError, TypeError):
                raise DomainError(
                    "CONFIG_INVALID", 422, "Android 公钥不是有效 Ed25519 PEM"
                ) from None
            if not isinstance(key, Ed25519PublicKey):
                raise DomainError("CONFIG_INVALID", 422, "Android 公钥算法无效")
        return self


KOTLIN = r"""package com.l10nflow.update

import android.content.Context
import android.content.Intent
import androidx.core.content.FileProvider
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.security.KeyFactory
import java.security.MessageDigest
import java.security.Signature
import java.security.spec.X509EncodedKeySpec
import java.util.Base64
import kotlin.concurrent.thread
import org.json.JSONArray
import org.json.JSONObject

/** Generated signed-channel updater. Call check from an Activity or startup coordinator. */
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
    private fun publicKey(context: Context): java.security.PublicKey {
        val id = context.resources.getIdentifier("l10nflow_public_key", "string", context.packageName)
        val pem = context.resources.getString(id)
        val bytes = Base64.getMimeDecoder().decode(pem.replace("-----BEGIN PUBLIC KEY-----", "").replace("-----END PUBLIC KEY-----", ""))
        return KeyFactory.getInstance("Ed25519").generatePublic(X509EncodedKeySpec(bytes))
    }
    private fun verify(context: Context, manifest: JSONObject): JSONObject {
        val signed = manifest.getJSONObject("signed")
        val signature = manifest.getJSONArray("signatures").getJSONObject(0)
        if (signature.getString("alg") != "Ed25519") throw SecurityException("unsupported signature")
        val verifier = Signature.getInstance("Ed25519")
        verifier.initVerify(publicKey(context))
        verifier.update(canonical(signed).toByteArray(Charsets.UTF_8))
        val encoded = signature.getString("sig").replace('-', '+').replace('_', '/')
        if (!verifier.verify(Base64.getDecoder().decode(encoded + "=".repeat((4 - encoded.length % 4) % 4)))) throw SecurityException("invalid channel signature")
        if (signed.getLong("expires_at") <= System.currentTimeMillis() / 1000) throw SecurityException("expired channel")
        return signed
    }
    fun check(context: Context, onResult: (String?) -> Unit) = thread {
        try {
            val endpoint = context.resources.getIdentifier("l10nflow_channel_url", "string", context.packageName)
            val connection = URL(context.resources.getString(endpoint)).openConnection() as HttpURLConnection
            connection.instanceFollowRedirects = false
            if (connection.url.protocol != "https") throw SecurityException("HTTPS required")
            val manifestBytes = connection.inputStream.use { it.readNBytes(1048577) }
            if (manifestBytes.size > 1048576) throw SecurityException("manifest too large")
            val signed = verify(context, JSONObject(manifestBytes.toString(Charsets.UTF_8)))
            val saved = context.getSharedPreferences("l10nflow-update", Context.MODE_PRIVATE).getLong("sequence", 0)
            val sequence = signed.getLong("sequence")
            if (sequence <= saved) return@thread onResult(null)
            val artifact = signed.getJSONArray("artifacts").let { array -> (0 until array.length()).map { array.getJSONObject(it) }.single { it.getString("kind") == "installer" } }
            val url = artifact.getString("url")
            if (!url.startsWith("https://")) throw SecurityException("HTTPS required")
            val expectedSize = artifact.getLong("size")
            if (expectedSize <= 0 || expectedSize > __MAX_DOWNLOAD_BYTES__L) throw SecurityException("invalid APK size")
            val apk = URL(url).openConnection() as HttpURLConnection
            apk.instanceFollowRedirects = false
            if (apk.url.protocol != "https") throw SecurityException("HTTPS required")
            val file = File(context.cacheDir, "l10nflow-update.apk")
            val digest = MessageDigest.getInstance("SHA-256")
            var total = 0L
            apk.inputStream.use { input -> file.outputStream().use { output ->
                val buffer = ByteArray(1024 * 1024)
                while (true) { val count = input.read(buffer); if (count < 0) break; total += count; if (total > expectedSize || total > __MAX_DOWNLOAD_BYTES__L) throw SecurityException("APK size limit"); digest.update(buffer, 0, count); output.write(buffer, 0, count) }
            } }
            if (total != expectedSize || digest.digest().joinToString("") { "%02x".format(it) } != artifact.getString("sha256")) throw SecurityException("APK digest mismatch")
            context.getSharedPreferences("l10nflow-update", Context.MODE_PRIVATE).edit().putLong("sequence", sequence).apply()
            context.startActivity(Intent(Intent.ACTION_VIEW, FileProvider.getUriForFile(context, context.packageName + ".fileprovider", file)).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK))
            onResult(url)
        } catch (_: Exception) { onResult(null) }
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
    provider_name = "androidx.core.content.FileProvider"
    if not any(
        node.tag == "provider"
        and node.get(name) == provider_name
        and node.get(f"{{{ANDROID_NS}}}authorities") == "${applicationId}.fileprovider"
        for node in application
    ):
        provider = ET.SubElement(
            application,
            "provider",
            {
                name: provider_name,
                f"{{{ANDROID_NS}}}authorities": "${applicationId}.fileprovider",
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
        '<paths xmlns:android="http://schemas.android.com/apk/res/android"><cache-path name="updates" path="." /></paths>\n',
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
        "l10nflow_public_key": config.public_key_pem or "",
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
    return {"manifest": str(manifest_path), "config": str(values), "source": str(source)}
