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
     * ESC/POS bytes for a printer only Android can reach. Returns "" when printed, else a message for staff.
     * Phase 2: Sunmi built-in printer (AIDL), USB host, Bluetooth. Network printers never come here.
     */
    fun printRaw(kind: String, address: String, data: ByteArray): String {
        Log.w(TAG, "printRaw($kind, $address, ${data.size} bytes): no Android printer driver yet")
        return "This tablet can't print to '$address' yet. Use a network printer (Hardware → Printers → Find)."
    }

    /** "Drives" for backups.removable_drives(): the staging folder mirrored to the USB stick / SD card the
     *  manager picked in the app's settings, while that drive is plugged in (see UsbBackup). */
    fun backupDirs(): String = try { UsbBackup(ctx).dirsJson() } catch (e: Throwable) { Log.w(TAG, "backupDirs: $e"); "[]" }

    fun backupLabel(path: String): String = try { UsbBackup(ctx).label() } catch (_: Throwable) { "" }

    /** True once a drive was picked in the app's settings (even if it isn't plugged in right now). */
    fun backupDrivePicked(): Boolean = try { UsbBackup(ctx).isSetUp() } catch (_: Throwable) { false }

    /** The POS just wrote to the staging folder: mirror it onto the drive now (in the background). */
    fun backupSync() {
        Thread({
            try {
                val r = UsbBackup(ctx).sync()
                if (r.isNotBlank()) Log.i(TAG, r)
            } catch (e: Throwable) { Log.w(TAG, "backupSync: $e") }
        }, "ares-usb-sync").start()
    }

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
    }

    companion object {
        private const val TAG = "AresBridge"
        private val main = Handler(Looper.getMainLooper())
        val listeners = CopyOnWriteArrayList<Listener>()
        val problems = CopyOnWriteArrayList<String>()
        @Volatile var lastUrl: String? = null
    }
}
