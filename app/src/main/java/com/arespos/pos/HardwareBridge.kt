package com.arespos.pos

import android.annotation.SuppressLint
import android.content.Context
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.util.Log
import java.util.concurrent.CopyOnWriteArrayList

/**
 * What Python (android_platform/bridge.py) can ask of the Android side. Chaquopy calls these methods by name,
 * so renaming one here means renaming it in bridge.py too.
 */
class HardwareBridge(private val ctx: Context) {

    /** The WebView shows this address (replaces "open an Edge window"). */
    fun showUrl(url: String) {
        Log.i(TAG, "showUrl $url")
        lastUrl = url
        main.post { listeners.forEach { it.onShowUrl(url) } }
    }

    /** Stable per device and signing key. Licences are tied to it on Android. */
    @SuppressLint("HardwareIds")
    fun deviceId(): String =
        Settings.Secure.getString(ctx.contentResolver, Settings.Secure.ANDROID_ID) ?: ""

    fun deviceName(): String {
        val named = try {
            Settings.Global.getString(ctx.contentResolver, "device_name")
        } catch (_: Exception) { null }
        return named?.takeIf { it.isNotBlank() } ?: "${Build.MANUFACTURER} ${Build.MODEL}".trim()
    }

    /**
     * ESC/POS bytes for a printer only this tablet can reach (the Elo PayPoint's built-in printer, a USB printer).
     * `address` is the printer's name from [printers]; `cols` the POS paper width in characters. Returns "" when
     * printed, else a message for staff. Network printers never come here.
     */
    fun printRaw(kind: String, address: String, data: ByteArray, cols: Int): String = try {
        Printers.print(ctx, address, data, cols)
    } catch (e: Throwable) {
        Log.e(TAG, "printRaw failed", e)
        "This tablet could not print to '$address': ${e.message}"
    }

    /** JSON list of the printers on this tablet: [{name, port, driver, tcp_port}]. */
    fun printers(): String = try { Printers.listJson(ctx) } catch (e: Throwable) { Log.w(TAG, "printers: $e"); "[]" }

    /** Folders mirrored to the USB stick / SD card the manager picked. Phase 1: storage access. */
    fun backupDirs(): String = "[]"

    fun backupLabel(path: String): String = ""

    fun getAutostart(): Boolean = Prefs(ctx).autostart

    fun setAutostart(on: Boolean) { Prefs(ctx).autostart = on }

    fun reportProblem(text: String) {
        Log.w(TAG, text)
        problems += text
        main.post { listeners.forEach { it.onProblem(text) } }
    }

    fun closeApp() {
        main.post { listeners.forEach { it.onCloseApp() } }
    }

    interface Listener {
        fun onShowUrl(url: String)
        fun onProblem(text: String) {}
        fun onCloseApp() {}
        /** A barcode read by a scanner the app reads itself (serial mode): type it into the page. */
        fun onScan(text: String) {}
    }

    companion object {
        private const val TAG = "AresBridge"
        private val main = Handler(Looper.getMainLooper())
        val listeners = CopyOnWriteArrayList<Listener>()
        val problems = CopyOnWriteArrayList<String>()
        @Volatile var lastUrl: String? = null

        fun scan(text: String) {
            main.post { listeners.forEach { it.onScan(text) } }
        }
    }
}
