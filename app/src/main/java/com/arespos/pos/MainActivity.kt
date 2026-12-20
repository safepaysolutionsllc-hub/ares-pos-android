package com.arespos.pos

import android.annotation.SuppressLint
import android.app.Activity
import android.app.AlertDialog
import android.content.ComponentName
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.os.PowerManager
import android.print.PrintAttributes
import android.print.PrintManager
import android.provider.MediaStore
import android.provider.Settings
import android.util.Base64
import android.util.TypedValue
import android.view.Gravity
import android.view.KeyEvent
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.webkit.JavascriptInterface
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import com.chaquo.python.Python
import org.json.JSONArray
import java.io.File
import kotlin.concurrent.thread

/**
 * The tablet's screen. First run: pick what this tablet is. After that: a full-screen WebView showing the
 * release's own pages, exactly as Edge shows them on Windows.
 */
class MainActivity : Activity(), HardwareBridge.Listener {

    private lateinit var prefs: Prefs
    private lateinit var root: FrameLayout
    private var web: WebView? = null
    private var status: TextView? = null
    private var fileCallback: ValueCallback<Array<Uri>>? = null
    private val backTaps = ArrayDeque<Long>()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = Prefs(this)
        root = FrameLayout(this).apply { setBackgroundColor(Color.BLACK) }
        setContentView(root)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        immersive()
        HardwareBridge.listeners += this
        val mode = prefs.mode
        val chrome = webViewChrome()
        if (chrome in 1 until WEBVIEW_GOOD && prefs.webViewWarned != chrome) showOldWebView(chrome, mode)
        else if (mode == null) showSetup() else run(mode)
    }

    // ================================================================== old tablets: the built-in browser
    /** Chromium version of the tablet's WebView (0 when unknown). Android 7.1 tablets ship 52-58 and only
     *  reach 119 with an updated Android System WebView. The build rewrites the pages for 60+. */
    private fun webViewChrome(): Int = try {
        Regex("Chrome/(\\d+)").find(WebSettings.getDefaultUserAgent(this))?.groupValues?.get(1)?.toInt() ?: 0
    } catch (_: Throwable) { 0 }

    private fun showOldWebView(chrome: Int, mode: Mode?) {
        root.removeAllViews()
        val col = column()
        col.addView(title("This tablet's browser is old"))
        col.addView(text(
            "ARES POS draws its screens with the tablet's built-in browser (Android System WebView). " +
                "This one is version $chrome; the POS looks right from $WEBVIEW_GOOD and needs at least $WEBVIEW_MIN.\n\n" +
                (if (chrome < WEBVIEW_MIN) "Below $WEBVIEW_MIN the POS screens will not work. "
                 else "Between $WEBVIEW_MIN and ${WEBVIEW_GOOD - 1} it works, but spacing on some screens is off. ") +
                "To fix it, update \"Android System WebView\": from the Play Store if this tablet has it, " +
                "otherwise install the newest WebView made for this Android version (119 is the last one for Android 7)."
        ))
        val market = Intent(Intent.ACTION_VIEW, Uri.parse("market://details?id=com.google.android.webview"))
        if (market.resolveActivity(packageManager) != null) {
            col.addView(bigButton("Open Android System WebView in the Play Store") { startActivity(market) })
        } else {
            col.addView(text("No Play Store on this tablet: install the WebView update by hand (ask your POS provider)."))
        }
        col.addView(bigButton("Check again") { recreate() })
        col.addView(bigButton(if (chrome < WEBVIEW_MIN) "Try anyway" else "Continue (don't ask again for this version)") {
            prefs.webViewWarned = chrome
            if (mode == null) showSetup() else run(mode)
        })
        root.addView(ScrollView(this).apply { addView(col) })
    }

    override fun onDestroy() {
        HardwareBridge.listeners -= this
        super.onDestroy()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) immersive()
    }

    private fun immersive() {
        WindowCompat.setDecorFitsSystemWindows(window, false)
        WindowInsetsControllerCompat(window, window.decorView).apply {
            hide(WindowInsetsCompat.Type.systemBars())
            systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        }
    }

    // ================================================================== first run
    private fun showSetup() {
        root.removeAllViews()
        val col = column()
        col.addView(title("Set up this tablet"))
        col.addView(text("What will this tablet be? You can change it later (press Back five times quickly)."))
        for (m in Mode.entries) {
            col.addView(bigButton("${m.label}\n${m.help}") { chooseMode(m) })
        }
        root.addView(ScrollView(this).apply { addView(col) })
    }

    private fun chooseMode(m: Mode) {
        if (m == Mode.KITCHEN) { pickMain(); return }
        if (m == Mode.MAIN && !prefs.warnedUninstall) {
            AlertDialog.Builder(this)
                .setTitle("This tablet will hold the store's data")
                .setMessage(
                    "Orders, menus and reports are kept inside this app.\n\n" +
                        "Uninstalling ARES POS or clearing its storage deletes them for good. Set up backups " +
                        "(Admin → Backups) to a USB stick or SD card, and set up a backup main tablet.\n\n" +
                        "Keep this tablet plugged in, and give it a fixed address on the router."
                )
                .setPositiveButton("I understand") { _, _ ->
                    prefs.warnedUninstall = true
                    askBatteryExemption()
                    prefs.mode = m; run(m)
                }
                .setNegativeButton("Back", null)
                .show()
            return
        }
        prefs.mode = m
        run(m)
    }

    /** Kitchen screens: find the main tablet by broadcast, or type its address. */
    private fun pickMain() {
        root.removeAllViews()
        val col = column()
        col.addView(title("Kitchen screen: find the main tablet"))
        val found = text("Looking for the main tablet…")
        col.addView(found)
        val list = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        col.addView(list)
        col.addView(text("Or type its address (shown on the main tablet under Admin → Hardware):"))
        val addr = EditText(this).apply {
            hint = "192.168.1.20"; setTextSize(TypedValue.COMPLEX_UNIT_SP, 24f); setTextColor(Color.WHITE)
            setHintTextColor(Color.GRAY)
        }
        col.addView(addr)
        col.addView(bigButton("Connect") {
            thread {
                val boot = Python.getInstance().getModule("android_platform.boot")
                val url = boot.callAttr("normalize_address", addr.text.toString()).toString()
                val ok = url.isNotEmpty() && boot.callAttr("answers", url).toBoolean()
                runOnUiThread {
                    if (ok) useMain(url) else toast("No ARES POS answered at ${addr.text}. Check the address and the Wi-Fi.")
                }
            }
        })
        col.addView(bigButton("Back") { showSetup() })
        root.addView(ScrollView(this).apply { addView(col) })
        thread {
            val json = withMulticast {
                Python.getInstance().getModule("android_platform.boot").callAttr("find_mains", 3.0).toString()
            }
            val arr = JSONArray(json)
            runOnUiThread {
                found.text = if (arr.length() == 0) "No main tablet answered. Type its address below."
                             else "Found:"
                for (i in 0 until arr.length()) {
                    val o = arr.getJSONObject(i)
                    val url = o.getString("url")
                    list.addView(bigButton("${o.optString("name").ifBlank { "ARES POS" }}  ($url)") { useMain(url) })
                }
            }
        }
    }

    private fun useMain(url: String) {
        prefs.mainUrl = url
        prefs.mode = Mode.KITCHEN
        run(Mode.KITCHEN)
    }

    private fun <T> withMulticast(block: () -> T): T {
        val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as android.net.wifi.WifiManager
        val lock = wm.createMulticastLock("ares:setup").apply { acquire() }
        try { return block() } finally { lock.release() }
    }

    private fun askBatteryExemption() {
        val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
        if (Build.VERSION.SDK_INT >= 23 && !pm.isIgnoringBatteryOptimizations(packageName)) {
            try {
                @SuppressLint("BatteryLife")
                val i = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName"))
                startActivity(i)
            } catch (_: Exception) { }
        }
    }

    // ================================================================== running
    private fun run(mode: Mode) {
        root.removeAllViews()
        val w = makeWebView()
        root.addView(w, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        status = text("Starting ARES POS…").apply {
            gravity = Gravity.CENTER; setTextSize(TypedValue.COMPLEX_UNIT_SP, 28f); setBackgroundColor(Color.BLACK)
        }
        root.addView(status, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(arrayOf(android.Manifest.permission.POST_NOTIFICATIONS), 1)
        }
        if (mode == Mode.KITCHEN) {
            // Nothing runs locally: the kitchen page lives on the main tablet.
            load("${prefs.mainUrl.trimEnd('/')}/kds.html")
        } else {
            PosService.start(this)
            HardwareBridge.lastUrl?.let { load(it) }      // the service was already running
        }
        if (prefs.pinned) try { startLockTask() } catch (_: Exception) { }
    }

    private fun load(url: String) {
        web?.loadUrl(url)
    }

    override fun onShowUrl(url: String) = load(url)

    override fun onProblem(text: String) = toast(text)

    override fun onCloseApp() { moveTaskToBack(true) }

    @SuppressLint("SetJavaScriptEnabled")
    private fun makeWebView(): WebView {
        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG)     // never inspectable over USB in a release
        val w = WebView(this)
        web = w
        w.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            @Suppress("DEPRECATION") databaseEnabled = true
            mediaPlaybackRequiresUserGesture = false      // order-ready chimes on kitchen screens
            setSupportZoom(false); builtInZoomControls = false; displayZoomControls = false
            textZoom = 100
            useWideViewPort = true; loadWithOverviewMode = true
            @Suppress("DEPRECATION") saveFormData = false          // v1.86 rule: no autofill or saved entries
            @Suppress("DEPRECATION") savePassword = false
            cacheMode = WebSettings.LOAD_DEFAULT
            allowFileAccess = false
        }
        if (Build.VERSION.SDK_INT >= 26) w.importantForAutofill = View.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS
        w.isHapticFeedbackEnabled = false
        w.overScrollMode = View.OVER_SCROLL_NEVER
        w.addJavascriptInterface(JsBridge(), "AresAndroid")
        w.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, req: WebResourceRequest): Boolean {
                val u = req.url
                return !(u.scheme == "http" || u.scheme == "https" || u.scheme == "blob" || u.scheme == "data")
            }

            override fun onPageFinished(view: WebView, url: String) {
                status?.visibility = View.GONE
                // window.print() does nothing in a WebView: send it to Android's print screen instead.
                view.evaluateJavascript("window.print=function(){AresAndroid.print(document.title||'ARES POS')};", null)
            }
        }
        w.webChromeClient = object : WebChromeClient() {
            override fun onShowFileChooser(
                view: WebView, cb: ValueCallback<Array<Uri>>, params: FileChooserParams
            ): Boolean {
                fileCallback?.onReceiveValue(null)
                fileCallback = cb
                return try {
                    startActivityForResult(params.createIntent(), PICK_FILE); true
                } catch (_: Exception) { fileCallback = null; false }
            }
        }
        w.setDownloadListener { url, _, disposition, mime, _ ->
            val name = URLUtil.guessFileName(url, disposition, mime)
            // CSV exports, templates and backups: fetch in the page (keeps the log-in) and hand the bytes over.
            val js = """
                (function(){fetch(${q(url)},{credentials:'include'}).then(r=>r.blob()).then(b=>{
                  var fr=new FileReader();fr.onload=function(){AresAndroid.save(fr.result,${q(name)},${q(mime ?: "")});};
                  fr.readAsDataURL(b);}).catch(e=>AresAndroid.saveFailed(String(e)));})();
            """.trimIndent()
            w.evaluateJavascript(js, null)
        }
        return w
    }

    private fun q(s: String) = org.json.JSONObject.quote(s)

    @Deprecated("Activity result API is not needed for one picker")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (requestCode == PICK_FILE) {
            fileCallback?.onReceiveValue(WebChromeClient.FileChooserParams.parseResult(resultCode, data))
            fileCallback = null
            return
        }
        super.onActivityResult(requestCode, resultCode, data)
    }

    /** Called from the page. */
    inner class JsBridge {
        @JavascriptInterface
        fun save(dataUrl: String, name: String, mime: String) {
            try {
                val bytes = Base64.decode(dataUrl.substringAfter(","), Base64.DEFAULT)
                val where = saveToDownloads(bytes, name, mime.ifBlank { "application/octet-stream" })
                toast("Saved $name to $where")
            } catch (e: Exception) { toast("Could not save $name: ${e.message}") }
        }

        @JavascriptInterface
        fun saveFailed(msg: String) = toast("Download failed: $msg")

        @JavascriptInterface
        fun print(title: String) = runOnUiThread {
            val w = web ?: return@runOnUiThread
            (getSystemService(Context.PRINT_SERVICE) as PrintManager)
                .print(title, w.createPrintDocumentAdapter(title), PrintAttributes.Builder().build())
        }
    }

    private fun saveToDownloads(bytes: ByteArray, name: String, mime: String): String {
        if (Build.VERSION.SDK_INT >= 29) {
            val v = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, name)
                put(MediaStore.Downloads.MIME_TYPE, mime)
            }
            val uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, v)
                ?: throw IllegalStateException("no Downloads folder")
            contentResolver.openOutputStream(uri)!!.use { it.write(bytes) }
            return "Downloads"
        }
        val dir = getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS) ?: filesDir
        File(dir, name).writeBytes(bytes)
        return dir.absolutePath
    }

    // ================================================================== the app's own settings
    @Deprecated("Back is handled here on purpose: a register must not leave the POS by accident")
    override fun onBackPressed() {
        val now = System.currentTimeMillis()
        backTaps.addLast(now)
        while (backTaps.isNotEmpty() && now - backTaps.first() > 3000) backTaps.removeFirst()
        if (backTaps.size >= 5) { backTaps.clear(); showAppSettings() }
    }

    override fun onKeyDown(keyCode: Int, event: KeyEvent?): Boolean {
        if (keyCode == KeyEvent.KEYCODE_BACK) {
            @Suppress("DEPRECATION") onBackPressed(); return true
        }
        return super.onKeyDown(keyCode, event)
    }

    private fun showAppSettings() {
        val items = arrayOf(
            "Reload the POS",
            (if (prefs.autostart) "✓ " else "") + "Start with the tablet",
            (if (prefs.pinned) "✓ " else "") + "Pin the POS (staff can't leave it)",
            (if (isHome()) "✓ " else "") + "Use ARES POS as the home screen",
            "Change what this tablet is (${prefs.mode?.label ?: "-"})",
        )
        AlertDialog.Builder(this).setTitle("ARES POS on this tablet").setItems(items) { _, which ->
            when (which) {
                0 -> web?.reload()
                1 -> prefs.autostart = !prefs.autostart
                2 -> {
                    prefs.pinned = !prefs.pinned
                    try { if (prefs.pinned) startLockTask() else stopLockTask() } catch (_: Exception) { }
                }
                3 -> setHome(!isHome())
                4 -> AlertDialog.Builder(this)
                    .setMessage("Change this tablet's role? The app restarts. A main tablet keeps its data.")
                    .setPositiveButton("Change") { _, _ ->
                        prefs.mode = null
                        stopService(Intent(this, PosService::class.java))
                        android.os.Process.killProcess(android.os.Process.myPid())
                    }
                    .setNegativeButton("Cancel", null).show()
            }
        }.show()
    }

    private fun homeAlias() = ComponentName(this, "$packageName.HomeLauncher")

    private fun isHome() =
        packageManager.getComponentEnabledSetting(homeAlias()) == PackageManager.COMPONENT_ENABLED_STATE_ENABLED

    private fun setHome(on: Boolean) {
        packageManager.setComponentEnabledSetting(
            homeAlias(),
            if (on) PackageManager.COMPONENT_ENABLED_STATE_ENABLED else PackageManager.COMPONENT_ENABLED_STATE_DISABLED,
            PackageManager.DONT_KILL_APP
        )
        if (on) toast("Press Home and choose ARES POS, Always.")
    }

    // ================================================================== small UI helpers
    private fun column() = LinearLayout(this).apply {
        orientation = LinearLayout.VERTICAL
        val p = dp(32); setPadding(p, p, p, p)
    }

    private fun title(s: String) = TextView(this).apply {
        text = s; setTextColor(Color.WHITE); setTextSize(TypedValue.COMPLEX_UNIT_SP, 34f); setTypeface(null, Typeface.BOLD)
        setPadding(0, 0, 0, dp(16))
    }

    private fun text(s: String) = TextView(this).apply {
        text = s; setTextColor(Color.LTGRAY); setTextSize(TypedValue.COMPLEX_UNIT_SP, 20f); setPadding(0, dp(8), 0, dp(8))
    }

    private fun bigButton(label: String, onClick: () -> Unit) = Button(this).apply {
        text = label; isAllCaps = false; setTextSize(TypedValue.COMPLEX_UNIT_SP, 22f); minHeight = dp(88)
        setOnClickListener { onClick() }
        layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
            .apply { topMargin = dp(12) }
    }

    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    private fun toast(s: String) = runOnUiThread { Toast.makeText(this, s, Toast.LENGTH_LONG).show() }

    companion object {
        private const val PICK_FILE = 7
        private const val WEBVIEW_MIN = 60       // the build rewrites the pages for Chromium 60+
        private const val WEBVIEW_GOOD = 84      // flex gap: below this, spacing on some screens is off
    }
}
