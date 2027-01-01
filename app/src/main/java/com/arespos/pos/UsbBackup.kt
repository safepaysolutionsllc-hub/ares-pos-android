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
 *  - the guest photos (chargeback protection) are files beside the database, not inside it. They go straight from
 *    data/evidence to the drive, without a second copy in the staging folder (a busy night is hundreds of photos).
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
     * checkAll: look at the drive again instead of trusting the list of photos already copied.
     */
    fun sync(checkAll: Boolean = false): String = synchronized(LOCK) { syncNow(checkAll) }

    private fun syncNow(checkAll: Boolean): String {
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
            val photos = copyPhotos(dest, checkAll)
            dropErasedPhotos(dest)
            lastError = ""
            if (copied + removed + photos == 0) "" else "USB backup: $copied copied, $removed removed" +
                if (photos > 0) ", $photos guest photos copied" else ""
        } catch (e: Throwable) {
            problem("copying to the drive failed: ${e.message ?: e}")
        }
    }

    // ------------------------------------------------------------------ guest photos: evidence/<month>/<name>.jpg
    private val photoDir get() = File(ctx.filesDir, "data/evidence")
    /** Photos known to be on the drive (first line: which drive), so a minute without new ones costs nothing. */
    private val photoList get() = File(ctx.filesDir, "evidence-on-drive.txt")

    private fun copyPhotos(dest: DocumentFile, checkAll: Boolean): Int {
        val local = photoDir.listFiles()?.filter { it.isDirectory }.orEmpty()
            .associate { d -> d.name to d.listFiles()?.filter { it.name.endsWith(".jpg") }.orEmpty() }
        val seen = if (checkAll || !photoList.exists()) emptyList() else photoList.readLines()
        val done = if (seen.firstOrNull() == prefs.backupTreeUri) seen.drop(1).toHashSet() else HashSet()
        if (local.all { (month, files) -> files.all { "$month/${it.name}" in done } }) return 0
        val top = folder(dest, PHOTOS)
        var copied = 0
        try {
            for ((month, files) in local) {
                val todo = files.filter { "$month/${it.name}" !in done }
                if (todo.isEmpty()) continue
                val dir = folder(top, month)
                val there = children(dir)
                for (f in todo) {
                    if (!f.exists()) continue                          // past the time the owner keeps photos
                    val old = there[f.name]
                    if (old == null || old.second != f.length()) {
                        old?.let { DocumentsContract.deleteDocument(ctx.contentResolver, it.first) }
                        copyPhoto(f, dir)
                        copied++
                    }
                    done += "$month/${f.name}"
                }
            }
        } finally {
            val keep = local.flatMap { (month, files) -> files.map { "$month/${it.name}" } }.filter { it in done }
            photoList.writeText((listOf(prefs.backupTreeUri) + keep).joinToString("\n"))
        }
        return copied
    }

    /**
     * The POS erased old years (pos/retention.py, v2.07) and wrote the last one down: their photos go from the drive
     * too, when the tablet doesn't have that month any more. Once per year and drive.
     */
    private fun dropErasedPhotos(dest: DocumentFile) {
        val note = File(photoDir, "erased-through.txt")
        val through = (if (note.exists()) note.readText().trim().toIntOrNull() else null) ?: return
        val done = File(ctx.filesDir, "evidence-erased-on-drive.txt")
        val mark = "$through ${prefs.backupTreeUri}"
        if (done.exists() && done.readText() == mark) return
        val top = dest.findFile(PHOTOS)?.takeIf { it.isDirectory }
        for ((name, doc) in if (top == null) emptyMap() else children(top)) {
            if (!MONTH.matches(name) || name.take(4).toInt() > through || File(photoDir, name).isDirectory) continue
            DocumentsContract.deleteDocument(ctx.contentResolver, doc.first)
        }
        done.writeText(mark)
    }

    private fun copyPhoto(f: File, dir: DocumentFile) {
        val doc = dir.createFile(OCTET, f.name) ?: throw IllegalStateException("no room for the guest photo ${f.name}")
        try {
            (ctx.contentResolver.openOutputStream(doc.uri, "w") ?: throw IllegalStateException("could not write ${f.name}"))
                .use { out -> f.inputStream().use { it.copyTo(out) } }
            val back = ctx.contentResolver.openInputStream(doc.uri)?.use { sha256(it) }
            if (back != f.inputStream().use { sha256(it) }) throw IllegalStateException("${f.name} did not read back correctly")
        } catch (e: Throwable) {
            try { doc.delete() } catch (_: Throwable) { }
            throw e
        }
    }

    /** After a new tablet got the store's backup: the photos too. Never replaces one that is here already. */
    fun restorePhotos(): String = synchronized(LOCK) {
        try {
            val top = root()?.findFile(FOLDER)?.findFile(PHOTOS) ?: return "There are no guest photos on this drive."
            var n = 0
            for (month in top.listFiles().filter { it.isDirectory && MONTH.matches(it.name ?: "") }) {
                val dir = File(photoDir, month.name!!).apply { mkdirs() }
                for ((name, doc) in children(month)) {
                    val to = File(dir, name)
                    if (!PHOTO.matches(name) || to.exists()) continue
                    val part = File(dir, "$name.part")
                    ctx.contentResolver.openInputStream(doc.first)?.use { i -> part.outputStream().use { i.copyTo(it) } } ?: continue
                    if (part.renameTo(to)) n++
                }
            }
            if (n == 0) "Every photo on the drive is on this tablet already." else "$n guest photos brought back."
        } catch (e: Throwable) {
            "The photos could not be brought back: ${e.message ?: e}"
        }
    }

    private fun folder(parent: DocumentFile, name: String): DocumentFile =
        parent.findFile(name)?.takeIf { it.isDirectory } ?: parent.createDirectory(name)
            ?: throw IllegalStateException("could not make the $name folder on the drive")

    /** name -> (uri, size), with one question to the drive instead of several per file. */
    private fun children(dir: DocumentFile): Map<String, Pair<Uri, Long>> {
        val out = HashMap<String, Pair<Uri, Long>>()
        val id = DocumentsContract.getDocumentId(dir.uri)
        ctx.contentResolver.query(
            DocumentsContract.buildChildDocumentsUriUsingTree(dir.uri, id),
            arrayOf(DocumentsContract.Document.COLUMN_DOCUMENT_ID, DocumentsContract.Document.COLUMN_DISPLAY_NAME,
                    DocumentsContract.Document.COLUMN_SIZE), null, null, null
        )?.use { c ->
            while (c.moveToNext())
                out[c.getString(1) ?: continue] = DocumentsContract.buildDocumentUriUsingTree(dir.uri, c.getString(0)) to c.getLong(2)
        } ?: throw IllegalStateException("the drive did not answer")
        return out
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
        private const val PHOTOS = "evidence"                 // the same place on the drive as on Windows
        private val LOCK = Any()                              // one copy at a time, whoever asks
        private val MONTH = Regex("\\d{4}-\\d{2}")
        private val PHOTO = Regex("[\\w-]+\\.jpg")
        const val MARKER = "backup-drive.id"                  // backups.MARKER
        private const val OCTET = "application/octet-stream"  // keeps the file name exactly as given
        private val BACKUP_NAME = Regex("""^(daily|hourly|pos|manual|before-restore|uploaded)-\d{4}-\d{2}-\d{2}[\w\-]*\.db(\.gz)?$""")
        @Volatile var lastError = ""
    }
}
