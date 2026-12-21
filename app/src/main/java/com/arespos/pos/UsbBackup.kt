package com.arespos.pos

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.storage.StorageManager
import android.provider.DocumentsContract
import android.util.Log
import androidx.documentfile.provider.DocumentFile
import org.json.JSONArray
import java.io.File
import java.io.InputStream
import java.security.MessageDigest

/**
 * Backups on a USB stick or SD card, on every Android from 7.0 up, with no cloud.
 *
 * Android lets an app write to a removable drive only through the system's folder picker (storage access
 * framework), as a content: URI, never as a plain path, and the release's backups.py works on paths. So:
 *  - the manager picks the drive once in the app's settings (Back five times -> Backup USB drive); the grant
 *    is kept across restarts and is tied to that one drive (its volume id);
 *  - while that drive is plugged in, bridge.backupDirs() returns a STAGING folder in the app's own storage.
 *    The POS treats it as "the USB drive": it writes its marker file there, copies each night's backup into it
 *    and checks the copies, exactly as on Windows;
 *  - this class mirrors the staging folder onto the drive (new or changed files are copied and read back,
 *    files the POS pruned are removed), every minute while the POS runs and when a drive is plugged in.
 *  A different stick has a different volume id, so it is never written to: same protection as the marker file.
 */
class UsbBackup(private val ctx: Context) {
    private val prefs = Prefs(ctx)

    /** The folder the POS sees as the drive. */
    val staging: File get() = File(ctx.filesDir, "usb-backup-mirror").apply { mkdirs() }

    fun treeUri(): Uri? = prefs.backupTreeUri.takeIf { it.isNotBlank() }?.let { Uri.parse(it) }

    fun isSetUp() = treeUri() != null

    /** The drive's root document: non-null only while the drive is plugged in and the grant still holds. */
    fun root(): DocumentFile? {
        val uri = treeUri() ?: return null
        val granted = try {
            ctx.contentResolver.persistedUriPermissions.any { it.uri == uri && it.isWritePermission }
        } catch (_: Throwable) { false }
        if (!granted) return null
        return try {
            DocumentFile.fromTreeUri(ctx, uri)?.takeIf { it.isDirectory && it.canWrite() }
        } catch (e: Throwable) { Log.w(TAG, "backup drive not reachable: $e"); null }
    }

    fun pluggedIn() = root() != null

    /** JSON list of "drives" for bridge.backupDirs(): the staging folder while the drive is plugged in. */
    fun dirsJson(): String = JSONArray().apply { if (pluggedIn()) put(staging.absolutePath) }.toString()

    /** 'SanDisk USB drive (1234-ABCD)' style name for the picked drive. */
    fun label(): String {
        val uri = treeUri() ?: return ""
        val docId = try { DocumentsContract.getTreeDocumentId(uri) } catch (_: Throwable) { "" }
        val volId = docId.substringBefore(':')
        val vol = try {
            (ctx.getSystemService(Context.STORAGE_SERVICE) as? StorageManager)?.storageVolumes
                ?.firstOrNull { v -> v.uuid?.equals(volId, ignoreCase = true) == true }
        } catch (_: Throwable) { null }
        val desc = try { vol?.getDescription(ctx)?.takeIf { it.isNotBlank() } } catch (_: Throwable) { null }
        return when {
            desc != null -> "$desc ($volId)"
            volId.equals("primary", true) -> "Tablet storage"
            volId.isNotBlank() -> "USB drive ($volId)"
            else -> "USB drive"
        }
    }

    fun set(uri: Uri) {
        val flags = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION
        ctx.contentResolver.takePersistableUriPermission(uri, flags)
        prefs.backupTreeUri = uri.toString()
        lastError = ""
    }

    fun forget() {
        treeUri()?.let {
            try {
                ctx.contentResolver.releasePersistableUriPermission(
                    it, Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION)
            } catch (_: Throwable) { }
        }
        prefs.backupTreeUri = ""
    }

    /**
     * Mirror the staging folder onto the drive. Returns what happened for the log: "" when nothing was needed
     * or the drive isn't plugged in, "USB backup: n copied, m removed", or "USB backup problem: ...".
     */
    @Synchronized
    fun sync(): String {
        val root = root() ?: return ""
        val src = File(staging, FOLDER)
        if (!src.isDirectory) return ""
        val local = src.listFiles()?.filter { it.isFile && !it.name.endsWith(".part") && !it.name.endsWith(".tmp") }
            ?: return ""
        return try {
            val dest = root.findFile(FOLDER)?.takeIf { it.isDirectory }
                ?: root.createDirectory(FOLDER)
                ?: return problem("could not make the $FOLDER folder on the drive")
            val there = dest.listFiles().filter { it.isFile && it.name != null }.associateBy { it.name!! }
            var copied = 0
            var removed = 0
            for (f in local.sortedBy { it.lastModified() }) {
                val existing = there[f.name]
                if (existing != null && existing.length() == f.length() && f.name != MARKER) continue
                existing?.delete()
                val doc = dest.createFile(OCTET, f.name)
                    ?: return problem("could not create ${f.name} on the drive")
                if (doc.name != f.name) {                       // the provider renamed it: not what the POS expects
                    doc.delete()
                    return problem("the drive would not take the name ${f.name}")
                }
                ctx.contentResolver.openOutputStream(doc.uri, "w")?.use { out ->
                    f.inputStream().use { it.copyTo(out, 1 shl 20) }
                } ?: run { doc.delete(); return problem("could not write ${f.name} to the drive") }
                val back = ctx.contentResolver.openInputStream(doc.uri)?.use { sha256(it) }
                if (back == null || back != f.inputStream().use { sha256(it) }) {
                    doc.delete()
                    return problem("${f.name} did not read back correctly from the drive. The drive may be failing")
                }
                copied++
            }
            val keep = local.map { it.name }.toSet()
            for ((name, doc) in there) {
                if (name !in keep && BACKUP_NAME.matches(name) && doc.delete()) removed++
            }
            lastError = ""
            if (copied + removed == 0) "" else "USB backup: $copied copied, $removed removed"
        } catch (e: Throwable) {
            problem("copying to the drive failed: ${e.message ?: e}")
        }
    }

    private fun problem(msg: String): String {
        Log.w(TAG, msg)
        lastError = msg
        return "USB backup problem: $msg"
    }

    private fun sha256(input: InputStream): String {
        val md = MessageDigest.getInstance("SHA-256")
        val buf = ByteArray(1 shl 16)
        while (true) {
            val n = input.read(buf)
            if (n < 0) break
            md.update(buf, 0, n)
        }
        return md.digest().joinToString("") { "%02x".format(it) }
    }

    companion object {
        private const val TAG = "AresUsbBackup"
        const val FOLDER = "RestaurantPOS-backups"            // backups.USB_FOLDER in the release
        const val MARKER = "backup-drive.id"                  // backups.MARKER
        private const val OCTET = "application/octet-stream"  // keeps the file name exactly as given
        private val BACKUP_NAME = Regex("""^(daily|pos|manual|before-restore|uploaded)-\d{4}-\d{2}-\d{2}[\w\-]*\.db(\.gz)?$""")
        @Volatile var lastError = ""
    }
}
