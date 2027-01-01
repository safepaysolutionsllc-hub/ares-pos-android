package com.arespos.pos

import android.app.AlarmManager
import android.app.Notification
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.os.SystemClock
import android.util.Log
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import kotlin.concurrent.thread

/**
 * Keeps ARES POS running: the release's server (main tablet) or station app (register, customer display)
 * runs inside this foreground service, so it keeps serving the other screens while the WebView is closed,
 * the screen is off or another app is in front. Restarted by Android if killed (START_STICKY) and on boot.
 */
class PosService : Service() {

    private var wake: PowerManager.WakeLock? = null
    private var wifi: WifiManager.WifiLock? = null
    private var multicast: WifiManager.MulticastLock? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val prefs = Prefs(this)
        val mode = prefs.mode
        if (mode == null) {
            // Android 8+: a service started with startForegroundService must call startForeground even when
            // it has nothing to do, or the process is killed with "did not then call startForeground".
            try { goForeground(null) } catch (_: Throwable) { }
            @Suppress("DEPRECATION") stopForeground(true)
            stopSelf()
            return START_NOT_STICKY
        }
        try {
            goForeground(mode)
        } catch (e: Throwable) {
            // Android 12+: a start from the background (the restart alarm, a sticky restart Android refused)
            // throws ForegroundServiceStartNotAllowedException here. Crashing would only loop; stop quietly and
            // the screen starts the service again (from the foreground) the next time it is opened.
            Log.e(TAG, "could not go foreground", e)
            AresApp.logCrash(this, "service could not start in the foreground: $e")
            stopSelf()
            return START_NOT_STICKY
        }
        holdLocks()
        if (prefs.relaunch || (intent == null && !MainActivity.inFront)) {
            // relaunch: our own crash handler asked for it. intent == null: Android brought the sticky service
            // back after the process died some other way (a native crash, low memory); nothing else reopens the screen.
            prefs.relaunch = false
            bringScreenBack()
        }
        if (!started) {
            started = true
            thread(name = "ares-start") { startPython(mode) }
        }
        startPeripherals()
        return START_STICKY
    }

    /** The tablet's own printer and barcode scanner (Elo PayPoint built-ins, USB). Never fatal, never blocking. */
    private fun startPeripherals() {
        thread(name = "ares-peripherals", isDaemon = true) {
            try { Printers.serve(this) } catch (e: Throwable) { Log.w(TAG, "local printers: $e") }
            try { Scanner.start(this) } catch (e: Throwable) { Log.w(TAG, "scanner: $e") }
        }
    }

    private fun goForeground(mode: Mode?) {
        val open = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE
        )
        val n: Notification = Notification.Builder(this).apply {
            if (Build.VERSION.SDK_INT >= 26) setChannelId(AresApp.CHANNEL)
            setContentTitle("ARES POS is running")
            setContentText(
                when (mode) {
                    null -> "ARES POS"
                    Mode.MAIN -> "Main tablet: keep it plugged in and on the store's Wi-Fi."
                    else -> "${mode.label}: connected to the main tablet."
                }
            )
            setSmallIcon(android.R.drawable.stat_sys_upload_done)
            setOngoing(true)
            setContentIntent(open)
        }.build()
        try {
            if (Build.VERSION.SDK_INT >= 34) {
                startForeground(NOTE_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
            } else {
                startForeground(NOTE_ID, n)
            }
        } catch (e: Throwable) {
            // Android 12+ refuses a foreground start from the background (ForegroundServiceStartNotAllowed).
            // Python keeps running in this process either way; the next tap on the icon puts the service in front.
            Log.w(TAG, "startForeground refused: $e")
            AresApp.logCrash(this, "startForeground refused: $e")
        }
    }

    private fun holdLocks() {
        if (wake == null) try {
            wake = (getSystemService(Context.POWER_SERVICE) as? PowerManager)
                ?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "ares:server")?.apply { setReferenceCounted(false); acquire() }
        } catch (e: Throwable) { Log.w(TAG, "no wake lock: $e") }
        // Ethernet-only or Wi-Fi-less tablets have no WifiManager: run without the locks.
        val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager ?: return
        if (wifi == null) try {
            @Suppress("DEPRECATION")
            val kind = if (Build.VERSION.SDK_INT >= 34) WifiManager.WIFI_MODE_FULL_LOW_LATENCY
                       else WifiManager.WIFI_MODE_FULL_HIGH_PERF      // keeps Wi-Fi up with the screen off
            wifi = wm.createWifiLock(kind, "ares:wifi").apply { setReferenceCounted(false); acquire() }
        } catch (e: Throwable) { Log.w(TAG, "no wifi lock: $e") }
        if (multicast == null) try {
            // Without it many tablets drop the UDP broadcasts stations use to find the main tablet.
            multicast = wm.createMulticastLock("ares:discovery").apply { setReferenceCounted(false); acquire() }
        } catch (e: Throwable) { Log.w(TAG, "no multicast lock: $e") }
    }

    /** After a self-restart the screen is gone too: bring it back (directly where Android allows, otherwise
     *  with a notification the staff can tap; as the home screen it comes back by itself). */
    private fun bringScreenBack() {
        val i = Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        try { startActivity(i) } catch (e: Throwable) { Log.w(TAG, "could not reopen the screen: $e") }
        if (Build.VERSION.SDK_INT >= 29) try {
            val pi = PendingIntent.getActivity(this, 2, i, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
            val n = Notification.Builder(this).apply {
                setChannelId(AresApp.ALERT_CHANNEL)
                setContentTitle("ARES POS restarted. Tap to reopen.")
                setContentText("The POS kept running; the screen needs to be opened again.")
                setSmallIcon(android.R.drawable.stat_notify_error)
                setContentIntent(pi)
                setAutoCancel(true)
                setFullScreenIntent(pi, true)
            }.build()
            (getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager)?.notify(AresApp.ALERT_ID, n)
        } catch (e: Throwable) { Log.w(TAG, "no reopen notification: $e") }
    }

    private fun startPython(mode: Mode) {
        val bridge = HardwareBridge(this)
        val cfg = JSONObject()
            .put("mode", mode.key)
            .put("home", filesDir.absolutePath)
            .put("device_id", bridge.deviceId())
            .put("device_name", bridge.deviceName())
        try {
            val boot = Py.module(this, "android_platform.boot")
                ?: throw IllegalStateException(Py.startError ?: "Python did not start")
            val status = JSONObject(boot.callAttr("start", cfg.toString(), bridge).toString())
            Log.i(TAG, "started: $status")
            port = status.optInt("port", 0)
            status.optJSONArray("problems")?.let { a ->
                for (i in 0 until a.length()) bridge.reportProblem(a.getString(i))
            }
            if (!status.optBoolean("running", true)) {
                lastError = status.optString("error").ifBlank { "ARES POS did not start" }
                bridge.reportProblem(lastError)
            }
            if (mode == Mode.MAIN) {
                waitUntilAnswering(port)
                bridge.showUrl("http://127.0.0.1:$port/")
            }
            watch(mode)
            mirrorBackups()
        } catch (e: Throwable) {
            Log.e(TAG, "ARES POS failed to start", e)
            AresApp.logCrash(this, "ARES POS failed to start: ${Log.getStackTraceString(e)}")
            lastError = "ARES POS could not start: ${e.message}"
            bridge.reportProblem(lastError)
            started = false
            restartWithBackoff(bridge)
        }
    }

    private fun waitUntilAnswering(port: Int) {
        val until = SystemClock.elapsedRealtime() + 60_000
        while (SystemClock.elapsedRealtime() < until) {
            if (answers(port)) return
            Thread.sleep(250)
        }
    }

    /** Every mode: Python's own status plus, on the main tablet, an HTTP check. Three misses in a row
     *  (stuck, not just busy) and the app restarts itself; after three restarts in ten minutes it waits. */
    private fun watch(mode: Mode) {
        thread(name = "ares-watch", isDaemon = true) {
            var misses = 0
            val bridge = HardwareBridge(this)
            while (true) {
                Thread.sleep(20_000)
                // mainPort: the main tablet, and a register that took over from it (asked each time: it changes while running)
                val ok = pythonRunning() && (mainPort == 0 || answers(mainPort))
                misses = if (ok) 0 else misses + 1
                if (misses >= 3) {
                    Log.e(TAG, "ARES POS stopped answering: restarting the app ($lastError)")
                    AresApp.logCrash(this, "watchdog: ARES POS stopped answering ($lastError)")
                    restartWithBackoff(bridge)
                    misses = 0
                }
            }
        }
    }

    /** Every minute, and when a drive is plugged in: copy what the POS put in the backup staging folder onto the
     *  picked USB drive (see UsbBackup). Cheap when nothing changed. Problems are shown once, not every minute. */
    private fun mirrorBackups() {
        if (mirroring) return
        mirroring = true
        try {
            val f = android.content.IntentFilter().apply {
                addAction(Intent.ACTION_MEDIA_MOUNTED)
                addDataScheme("file")
            }
            registerReceiver(object : android.content.BroadcastReceiver() {
                override fun onReceive(c: Context?, i: Intent?) { thread(name = "ares-usb-mount") { syncOnce() } }
            }, f)
        } catch (e: Throwable) { Log.w(TAG, "no media receiver: $e") }
        thread(name = "ares-usb-mirror", isDaemon = true) {
            while (true) {
                Thread.sleep(60_000)
                syncOnce()
            }
        }
    }

    private fun syncOnce() {
        try {
            val usb = UsbBackup(this)
            if (!usb.isSetUp()) return
            val r = usb.sync()
            if (r.isNotBlank()) Log.i(TAG, r)
            if (r.startsWith("USB backup problem") && r != lastUsbProblem) {
                lastUsbProblem = r
                HardwareBridge(this).reportProblem(r)
            } else if (!r.startsWith("USB backup problem")) lastUsbProblem = ""
        } catch (e: Throwable) { Log.w(TAG, "usb mirror: $e") }
    }

    private fun pythonRunning(): Boolean {
        // Asked on its own thread with a time limit: a Python side that is wedged (GIL held, a native call that
        // never returns) would otherwise wedge the watchdog too, and nothing would restart the app.
        var result = false
        val t = thread(name = "ares-watch-ask", isDaemon = true) {
            result = try {
                val boot = Py.module(this, "android_platform.boot")
                val st = JSONObject(boot!!.callAttr("status").toString())
                st.optString("error").takeIf { it.isNotBlank() }?.let { lastError = it }
                mainPort = st.optInt("main_port", 0)
                st.optBoolean("running", false)
            } catch (e: Throwable) { lastError = e.message ?: e.toString(); false }
        }
        t.join(15_000)
        if (t.isAlive) { lastError = "Python did not answer the watchdog within 15 s"; return false }
        return result
    }

    /** Restart the process (Python can't be restarted inside it). Blocks (in its thread) while backing off. */
    private fun restartWithBackoff(bridge: HardwareBridge) {
        val prefs = Prefs(this)
        if (prefs.recentRestarts() >= 3) {
            bridge.reportProblem("ARES POS keeps stopping: $lastError. Trying again in 10 minutes.")
            try { Thread.sleep(Prefs.RESTART_WINDOW) } catch (_: InterruptedException) { }
            // Another start (a tap on the icon, the sticky service) may have brought it back in the meantime.
            if (pythonRunning() && (mainPort == 0 || answers(mainPort))) {
                Log.i(TAG, "ARES POS is answering again; no restart")
                return
            }
        }
        prefs.noteRestart()
        prefs.relaunch = true
        scheduleRestart(this, 3000)
        android.os.Process.killProcess(android.os.Process.myPid())
    }

    private fun answers(port: Int): Boolean = try {
        (URL("http://127.0.0.1:$port/api/license").openConnection() as HttpURLConnection).run {
            connectTimeout = 5000; readTimeout = 10000
            val ok = responseCode in 200..499
            disconnect(); ok
        }
    } catch (_: Exception) { false }

    override fun onDestroy() {
        try { wake?.release() } catch (_: Throwable) { }
        try { wifi?.release() } catch (_: Throwable) { }
        try { multicast?.release() } catch (_: Throwable) { }
        super.onDestroy()
    }

    companion object {
        private const val TAG = "AresService"
        private const val NOTE_ID = 1
        @Volatile var started = false
        @Volatile var port = 0
        @Volatile var lastError = ""
        /** The port this tablet serves the store on (main tablet, or a register after a takeover); 0 = it doesn't. */
        @Volatile private var mainPort = 0
        @Volatile private var mirroring = false
        @Volatile private var lastUsbProblem = ""

        /** Never throws: Android 12+ may refuse a start from the background; the sticky restart, boot or the
         *  next tap on the icon covers it then. Returns false when refused. */
        fun start(ctx: Context): Boolean = try {
            val i = Intent(ctx, PosService::class.java)
            if (Build.VERSION.SDK_INT >= 26) ctx.startForegroundService(i) else ctx.startService(i)
            true
        } catch (e: Throwable) {
            Log.w(TAG, "could not start the service now: $e")
            false
        }

        /** Start the service again in a moment (used right before the process ends itself). An allow-while-idle
         *  alarm (Android 6+) is one of the few things that may start a foreground service from the background
         *  on Android 12+; a plain set() alarm is not, and the start would be refused there. */
        fun scheduleRestart(ctx: Context, delayMs: Long = 3000) {
            try {
                val i = Intent(ctx, PosService::class.java)
                val pi = if (Build.VERSION.SDK_INT >= 26)
                    PendingIntent.getForegroundService(ctx, 1, i, PendingIntent.FLAG_IMMUTABLE)
                else PendingIntent.getService(ctx, 1, i, PendingIntent.FLAG_IMMUTABLE)
                (ctx.getSystemService(Context.ALARM_SERVICE) as? AlarmManager)
                    ?.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, SystemClock.elapsedRealtime() + delayMs, pi)
            } catch (e: Throwable) { Log.w(TAG, "could not schedule a restart: $e") }
        }
    }
}
