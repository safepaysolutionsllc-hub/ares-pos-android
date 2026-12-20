package com.arespos.pos

import android.app.Application
import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import android.os.Build
import android.util.Log
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.io.File
import java.io.RandomAccessFile
import kotlin.system.exitProcess

class AresApp : Application() {
    override fun onCreate() {
        super.onCreate()
        // Python is started lazily (Py.ensure) from worker threads: a cold start must not block the main
        // thread, and a failed start must not take every process start (receiver, service, screen) down.
        installCrashHandler()
        if (Build.VERSION.SDK_INT >= 26) {
            val nm = getSystemService(NotificationManager::class.java)
            nm.createNotificationChannel(
                NotificationChannel(CHANNEL, "ARES POS running", NotificationManager.IMPORTANCE_LOW).apply {
                    description = "Shown while ARES POS runs on this tablet"
                    setShowBadge(false)
                }
            )
            nm.createNotificationChannel(
                NotificationChannel(ALERT_CHANNEL, "ARES POS alerts", NotificationManager.IMPORTANCE_HIGH).apply {
                    description = "ARES POS restarted and needs to be reopened"
                }
            )
        }
    }

    /** No "ARES POS keeps stopping" dialog on a register: write the trace to a file staff can show, restart. */
    private fun installCrashHandler() {
        Thread.setDefaultUncaughtExceptionHandler { t, e ->
            try {
                Log.e(TAG, "uncaught on ${t.name}", e)
                logCrash(this, "Thread ${t.name}: ${Log.getStackTraceString(e)}")
            } catch (_: Throwable) { }
            // Come back by itself, but not in a tight loop: after three restarts in ten minutes the next
            // start waits for the sticky service, boot or a tap on the icon.
            try {
                val prefs = Prefs(this)
                if (prefs.recentRestarts() < 3) {
                    prefs.noteRestart()
                    prefs.relaunch = true
                    PosService.scheduleRestart(this, 3000)
                }
            } catch (_: Throwable) { }
            android.os.Process.killProcess(android.os.Process.myPid())
            exitProcess(10)
        }
    }

    companion object {
        const val CHANNEL = "pos"
        const val ALERT_CHANNEL = "pos_alerts"
        const val ALERT_ID = 2
        private const val TAG = "AresApp"
        private const val LOG_MAX = 512 * 1024L
        private const val LOG_KEEP = 256 * 1024L

        fun crashLog(ctx: Context) = File(ctx.filesDir, "crash.log")

        /** Append one entry; keep the file small (the tablet may be nearly full). */
        @Synchronized
        fun logCrash(ctx: Context, text: String) {
            try {
                val f = crashLog(ctx)
                val version = try {
                    ctx.packageManager.getPackageInfo(ctx.packageName, 0).versionName
                } catch (_: Throwable) { "?" }
                val stamp = java.text.SimpleDateFormat("yyyy-MM-dd HH:mm:ss", java.util.Locale.US)
                    .format(java.util.Date())
                f.appendText("\n=== $stamp  ${Build.MANUFACTURER} ${Build.MODEL}  Android ${Build.VERSION.RELEASE}  ARES $version\n$text\n")
                if (f.length() > LOG_MAX) {
                    val keep = ByteArray(LOG_KEEP.toInt())
                    RandomAccessFile(f, "r").use { r -> r.seek(f.length() - LOG_KEEP); r.readFully(keep) }
                    f.writeBytes(keep)
                }
            } catch (_: Throwable) { }
        }
    }
}

/** Chaquopy start, once per process, off the main thread, never fatal. */
object Py {
    @Volatile var startError: String? = null
        private set

    @Synchronized
    fun ensure(ctx: Context): Boolean {
        if (Python.isStarted()) return true
        return try {
            Python.start(AndroidPlatform(ctx.applicationContext))
            startError = null
            true
        } catch (e: Throwable) {
            Log.e("AresApp", "Python could not start", e)
            startError = "${e.javaClass.simpleName}: ${e.message}"
            AresApp.logCrash(ctx, "Python start failed: ${Log.getStackTraceString(e)}")
            false
        }
    }

    fun module(ctx: Context, name: String) =
        if (ensure(ctx)) Python.getInstance().getModule(name) else null
}
