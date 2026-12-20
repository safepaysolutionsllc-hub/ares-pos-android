package com.arespos.pos

import android.app.AlarmManager
import android.app.Notification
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
import com.chaquo.python.Python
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
        val mode = Prefs(this).mode
        if (mode == null) {
            stopSelf()
            return START_NOT_STICKY
        }
        goForeground(mode)
        holdLocks()
        if (!started) {
            started = true
            thread(name = "ares-start") { startPython(mode) }
        }
        return START_STICKY
    }

    private fun goForeground(mode: Mode) {
        val open = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE
        )
        val n: Notification = Notification.Builder(this).apply {
            if (Build.VERSION.SDK_INT >= 26) setChannelId(AresApp.CHANNEL)
            setContentTitle("ARES POS is running")
            setContentText(
                if (mode == Mode.MAIN) "Main tablet: keep it plugged in and on the store's Wi-Fi."
                else "${mode.label}: connected to the main tablet."
            )
            setSmallIcon(android.R.drawable.stat_sys_upload_done)
            setOngoing(true)
            setContentIntent(open)
        }.build()
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(NOTE_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
        } else {
            startForeground(NOTE_ID, n)
        }
    }

    private fun holdLocks() {
        if (wake == null) {
            wake = (getSystemService(Context.POWER_SERVICE) as PowerManager)
                .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "ares:server").apply { setReferenceCounted(false); acquire() }
        }
        val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
        if (wifi == null) {
            @Suppress("DEPRECATION")
            val kind = if (Build.VERSION.SDK_INT >= 29) WifiManager.WIFI_MODE_FULL_LOW_LATENCY
                       else WifiManager.WIFI_MODE_FULL_HIGH_PERF
            wifi = wm.createWifiLock(kind, "ares:wifi").apply { setReferenceCounted(false); acquire() }
        }
        if (multicast == null) {
            // Without it many tablets drop the UDP broadcasts stations use to find the main tablet.
            multicast = wm.createMulticastLock("ares:discovery").apply { setReferenceCounted(false); acquire() }
        }
    }

    private fun startPython(mode: Mode) {
        val bridge = HardwareBridge(this)
        val cfg = JSONObject()
            .put("mode", mode.key)
            .put("home", filesDir.absolutePath)
            .put("device_id", bridge.deviceId())
            .put("device_name", bridge.deviceName())
        try {
            val boot = Python.getInstance().getModule("android_platform.boot")
            val status = JSONObject(boot.callAttr("start", cfg.toString(), bridge).toString())
            Log.i(TAG, "started: $status")
            port = status.optInt("port", 0)
            status.optJSONArray("problems")?.let { a ->
                for (i in 0 until a.length()) bridge.reportProblem(a.getString(i))
            }
            if (mode == Mode.MAIN) {
                waitUntilAnswering(port)
                bridge.showUrl("http://127.0.0.1:$port/")
            }
            watch(mode)
        } catch (e: Throwable) {
            Log.e(TAG, "ARES POS failed to start", e)
            bridge.reportProblem("ARES POS could not start: ${e.message}")
        }
    }

    private fun waitUntilAnswering(port: Int) {
        val until = SystemClock.elapsedRealtime() + 60_000
        while (SystemClock.elapsedRealtime() < until) {
            if (answers(port)) return
            Thread.sleep(250)
        }
    }

    /** Main tablet: three missed checks in a row (stuck, not just busy) and the app restarts itself. */
    private fun watch(mode: Mode) {
        val checkPort = if (mode == Mode.MAIN) port else 0
        if (checkPort == 0) return
        thread(name = "ares-watch", isDaemon = true) {
            var misses = 0
            while (true) {
                Thread.sleep(20_000)
                misses = if (answers(checkPort)) 0 else misses + 1
                if (misses >= 3) {
                    Log.e(TAG, "server stopped answering: restarting the app")
                    restartSoon()
                    android.os.Process.killProcess(android.os.Process.myPid())
                }
            }
        }
    }

    private fun answers(port: Int): Boolean = try {
        (URL("http://127.0.0.1:$port/api/license").openConnection() as HttpURLConnection).run {
            connectTimeout = 5000; readTimeout = 10000
            val ok = responseCode in 200..499
            disconnect(); ok
        }
    } catch (_: Exception) { false }

    private fun restartSoon() {
        val i = Intent(this, PosService::class.java)
        val pi = if (Build.VERSION.SDK_INT >= 26)
            PendingIntent.getForegroundService(this, 1, i, PendingIntent.FLAG_IMMUTABLE)
        else PendingIntent.getService(this, 1, i, PendingIntent.FLAG_IMMUTABLE)
        (getSystemService(Context.ALARM_SERVICE) as AlarmManager)
            .set(AlarmManager.ELAPSED_REALTIME_WAKEUP, SystemClock.elapsedRealtime() + 3000, pi)
    }

    override fun onDestroy() {
        wake?.release(); wifi?.release(); multicast?.release()
        super.onDestroy()
    }

    companion object {
        private const val TAG = "AresService"
        private const val NOTE_ID = 1
        @Volatile var started = false
        @Volatile var port = 0

        fun start(ctx: Context) {
            val i = Intent(ctx, PosService::class.java)
            if (Build.VERSION.SDK_INT >= 26) ctx.startForegroundService(i) else ctx.startService(i)
        }
    }
}
