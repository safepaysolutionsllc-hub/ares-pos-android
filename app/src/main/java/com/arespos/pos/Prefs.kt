package com.arespos.pos

import android.content.Context

/** What this tablet is, chosen once on the setup screen. */
enum class Mode(val key: String, val label: String, val help: String) {
    MAIN("main", "Main tablet",
        "Runs the POS for the whole store and is a register too. Keep it plugged in. Only one per store."),
    STATION("station", "Register",
        "A register that joins the main tablet. Can be the backup main tablet."),
    KITCHEN("kitchen", "Kitchen screen", "Shows kitchen tickets from the main tablet."),
    DISPLAY("display", "Customer display", "Faces the customer: the order, the total, tips and sign-up.");

    companion object {
        fun of(key: String?) = entries.firstOrNull { it.key == key }
    }
}

class Prefs(ctx: Context) {
    private val sp = ctx.getSharedPreferences("ares", Context.MODE_PRIVATE)

    var mode: Mode?
        get() = Mode.of(sp.getString("mode", null))
        set(v) = sp.edit().putString("mode", v?.key).apply()

    /** Kitchen screens only: the main tablet's address (http://192.168.1.20:8765). Registers and displays keep
     *  theirs in the release's own station.json. */
    var mainUrl: String
        get() = sp.getString("main_url", "") ?: ""
        set(v) = sp.edit().putString("main_url", v).apply()

    /** Kitchen screens only: which store that main tablet is, so a takeover or a new address is followed but another
     *  store on the same network never is. */
    var mainStore: String
        get() = sp.getString("main_store", "") ?: ""
        set(v) = sp.edit().putString("main_store", v).apply()

    var autostart: Boolean
        get() = sp.getBoolean("autostart", true)
        set(v) = sp.edit().putBoolean("autostart", v).apply()

    /** The camera that scans gift cards, once staff have switched to one (-1: the back camera). */
    var scanCamera: Int
        get() = sp.getInt("scan_camera", -1)
        set(v) = sp.edit().putInt("scan_camera", v).apply()

    /** Serial-mode barcode scanner (Elo PayPoint): keep it reading all the time instead of on its button. */
    var scannerAlwaysOn: Boolean
        get() = sp.getBoolean("scanner_always_on", false)
        set(v) = sp.edit().putBoolean("scanner_always_on", v).apply()

    /** The USB stick / SD card the manager picked for backups (a storage-access tree URI), "" = none. */
    var backupTreeUri: String
        get() = sp.getString("backup_tree", "") ?: ""
        set(v) = sp.edit().putString("backup_tree", v).apply()

    var pinned: Boolean
        get() = sp.getBoolean("pinned", false)
        set(v) = sp.edit().putBoolean("pinned", v).apply()

    /** Chromium version of the WebView the manager said "continue" on, so the warning shows once per version. */
    var webViewWarned: Int
        get() = sp.getInt("webview_warned", 0)
        set(v) = sp.edit().putInt("webview_warned", v).apply()

    var warnedUninstall: Boolean
        get() = sp.getBoolean("warned_uninstall", false)
        set(v) = sp.edit().putBoolean("warned_uninstall", v).apply()

    /** The battery-optimisation exemption was offered for this mode already. */
    var askedBattery: String
        get() = sp.getString("asked_battery", "") ?: ""
        set(v) = sp.edit().putString("asked_battery", v).apply()

    /** Set before the app restarts itself: the service brings the screen back. Written with commit() because
     *  the process ends right after. */
    var relaunch: Boolean
        get() = sp.getBoolean("relaunch", false)
        set(v) { sp.edit().putBoolean("relaunch", v).commit() }

    /** Epoch millis of the last self-restarts, comma separated (for back-off). */
    var restartTimes: String
        get() = sp.getString("restart_times", "") ?: ""
        set(v) { sp.edit().putString("restart_times", v).commit() }

    /** Record a restart now; returns how many happened in the last ten minutes (this one included). */
    fun noteRestart(): Int {
        val now = System.currentTimeMillis()
        val recent = restartTimes.split(",").mapNotNull { it.toLongOrNull() }.filter { now - it < RESTART_WINDOW } + now
        restartTimes = recent.takeLast(10).joinToString(",")
        return recent.size
    }

    fun recentRestarts(): Int {
        val now = System.currentTimeMillis()
        return restartTimes.split(",").mapNotNull { it.toLongOrNull() }.count { now - it < RESTART_WINDOW }
    }

    companion object {
        const val RESTART_WINDOW = 10 * 60_000L
    }
}
