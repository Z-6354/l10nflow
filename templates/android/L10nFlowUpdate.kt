package com.l10nflow.update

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
