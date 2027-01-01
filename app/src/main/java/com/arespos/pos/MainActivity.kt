package com.arespos.pos

import android.annotation.SuppressLint
import android.app.Activity
import android.app.AlertDialog
import android.app.NotificationManager
import android.content.ComponentName
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Rect
import android.graphics.Typeface
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.os.Message
import android.os.PowerManager
import android.os.SystemClock
import android.print.PrintAttributes
import android.print.PrintManager
import android.provider.MediaStore
import android.provider.Settings
import android.util.Base64
import android.util.Log
import android.util.TypedValue
import android.view.Gravity
import android.view.KeyEvent
import android.view.View
import android.view.ViewGroup
import android.view.ViewTreeObserver
import android.view.WindowManager
import android.webkit.JavascriptInterface
import android.webkit.PermissionRequest
import android.webkit.RenderProcessGoneDetail
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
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
import org.json.JSONArray
import java.io.ByteArrayInputStream
import java.io.File
import java.io.FileOutputStream
import java.io.OutputStream
import java.net.HttpURLConnection
import java.net.URL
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
    private var lastLoaded: String? = null
    private var mainFrameFailed = false
    private var kitchenWatch: Thread? = null
    private var loadFailures = 0
    private var keyboardWatch: ViewTreeObserver.OnGlobalLayoutListener? = null
    private val pageCamera by lazy { PageCamera(applicationContext, { inFront }, { runOnUiThread { askCamera() } }) }
    private val pageJs by lazy { assets.open("ares-page.js").use { it.readBytes().toString(Charsets.UTF_8) } }
    @Volatile private var pageUrl = ""                    // the page on screen (read from the WebView's own threads)
    private var permissionBox = false                     // Android shows one permission box at a time
    private var cameraNext = false
    private var cameraRequest: PermissionRequest? = null  // the browser is waiting for the answer

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = Prefs(this)
        root = FrameLayout(this).apply { setBackgroundColor(Color.BLACK) }
        setContentView(root)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        immersive()
        watchKeyboard()
        HardwareBridge.listeners += this
        val mode = prefs.mode
        val chrome = webViewChrome()
        if (chrome in 1 until WEBVIEW_GOOD && prefs.webViewWarned != chrome) showOldWebView(chrome, mode)
        else start(mode)
    }

    private fun start(mode: Mode?) {
        when {
            mode == null -> showSetup()
            mode == Mode.KITCHEN && prefs.mainUrl.isBlank() -> pickMain()   // half-done setup: ask again
            else -> run(mode)
        }
    }

    // ================================================================== old tablets: the built-in browser
    /** Chromium version of the tablet's WebView (0 when unknown). Android 7.1 tablets ship 52-58 and only
     *  reach 119 with an updated Android System WebView. The build rewrites the pages for 52+. */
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
        addPlayStoreButton(col)
        col.addView(bigButton("Check again") { recreate() })
        col.addView(bigButton(if (chrome < WEBVIEW_MIN) "Try anyway" else "Continue (don't ask again for this version)") {
            prefs.webViewWarned = chrome
            start(mode)
        })
        root.addView(ScrollView(this).apply { addView(col) })
    }

    private fun addPlayStoreButton(col: LinearLayout) {
        val market = Intent(Intent.ACTION_VIEW, Uri.parse("market://details?id=com.google.android.webview"))
        if (market.resolveActivity(packageManager) != null) {
            col.addView(bigButton("Open Android System WebView in the Play Store") {
                try { startActivity(market) } catch (e: Exception) { toast("Could not open the Play Store: ${e.message}") }
            })
        } else {
            col.addView(text("No Play Store on this tablet: install the WebView update by hand (ask your POS provider)."))
        }
    }

    /** `WebView()` itself failed: the system WebView is disabled, missing or being updated right now. */
    private fun showNoWebView(error: Throwable?) {
        root.removeAllViews()
        status = null
        val col = column()
        col.addView(title("The tablet's browser is being updated or is missing"))
        col.addView(text(
            "ARES POS draws its screens with Android System WebView, and it can't be opened right now" +
                (error?.message?.let { ": $it" } ?: "") + ".\n\nIf the Play Store is updating it, wait a minute. " +
                "If it is turned off, turn \"Android System WebView\" on in the tablet's Settings → Apps."
        ))
        addPlayStoreButton(col)
        col.addView(bigButton("Try again") { recreate() })
        root.addView(ScrollView(this).apply { addView(col) })
        root.postDelayed({ if (!isFinishing && !isDestroyed) recreate() }, 15_000)
    }

    override fun onDestroy() {
        HardwareBridge.listeners -= this
        keyboardWatch?.let { root.viewTreeObserver.removeOnGlobalLayoutListener(it) }
        pageCamera.quit()
        dropWebView()
        printView?.let { printView = null; try { it.destroy() } catch (_: Throwable) { } }
        super.onDestroy()
    }

    override fun onResume() {
        super.onResume()
        inFront = true
        pageCamera.resume()
        try { (getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager)?.cancel(AresApp.ALERT_ID) } catch (_: Throwable) { }
    }

    override fun onPause() {
        inFront = false
        pageCamera.pause()                                // another app may need it
        super.onPause()
    }

    override fun onTrimMemory(level: Int) {
        super.onTrimMemory(level)
        if (level >= TRIM_MEMORY_RUNNING_CRITICAL) try { web?.clearCache(false) } catch (_: Throwable) { }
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

    /** Full-screen windows don't shrink for the soft keyboard (adjustResize is ignored), so the page can't
     *  scroll the field being typed into view. Pad the bottom by the keyboard's height ourselves. */
    private fun watchKeyboard() {
        val l = ViewTreeObserver.OnGlobalLayoutListener {
            try {
                val r = Rect()
                window.decorView.getWindowVisibleDisplayFrame(r)
                val covered = window.decorView.height - r.bottom
                val pad = if (covered > dp(100)) covered else 0
                if (root.paddingBottom != pad) root.setPadding(0, 0, 0, pad)
            } catch (_: Throwable) { }
        }
        keyboardWatch = l
        root.viewTreeObserver.addOnGlobalLayoutListener(l)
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
            val typed = addr.text.toString()
            thread {
                try {
                    val boot = Py.module(this, "android_platform.boot")
                        ?: throw IllegalStateException(Py.startError ?: "Python did not start")
                    val url = boot.callAttr("normalize_address", typed).toString()
                    val ok = url.isNotEmpty() && boot.callAttr("answers", url).toBoolean()
                    runOnUiThread {
                        if (ok) useMain(url) else toast("No ARES POS answered at $typed. Check the address and the Wi-Fi.")
                    }
                } catch (e: Throwable) {
                    Log.w(TAG, "connect failed", e)
                    toast("Could not check $typed: ${e.message}")
                }
            }
        })
        col.addView(bigButton("Back") { showSetup() })
        root.addView(ScrollView(this).apply { addView(col) })
        thread {
            try {
                val arr = findMains()
                val hits = (0 until arr.length()).mapNotNull { i ->
                    val o = arr.optJSONObject(i) ?: return@mapNotNull null
                    val url = o.optString("url")
                    if (url.isBlank()) null else (o.optString("name").ifBlank { "ARES POS" }) to url
                }
                runOnUiThread {
                    if (isFinishing || isDestroyed) return@runOnUiThread
                    found.text = if (hits.isEmpty()) "No main tablet answered. Type its address below." else "Found:"
                    for ((name, url) in hits) list.addView(bigButton("$name  ($url)") { useMain(url) })
                }
            } catch (e: Throwable) {
                Log.w(TAG, "discovery failed", e)
                runOnUiThread { found.text = "Search failed (${e.message}). Type the address below." }
            }
        }
    }

    /** Main tablets that answered the discovery broadcast (worker thread only). */
    private fun findMains(): JSONArray {
        val boot = Py.module(this, "android_platform.boot")
            ?: throw IllegalStateException(Py.startError ?: "Python did not start")
        val json = withMulticast { boot.callAttr("find_mains", 3.0).toString() }
        return JSONArray(json)
    }

    private fun useMain(url: String) {
        prefs.mainUrl = url
        prefs.mainStore = ""                 // picked by a person: this is the store from now on
        prefs.mode = Mode.KITCHEN
        run(Mode.KITCHEN)
    }

    private fun <T> withMulticast(block: () -> T): T {
        val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as? android.net.wifi.WifiManager
            ?: return block()                                            // no Wi-Fi hardware: plain sockets
        val lock = try { wm.createMulticastLock("ares:setup").apply { acquire() } } catch (_: Throwable) { null }
        try { return block() } finally { try { lock?.release() } catch (_: Throwable) { } }
    }

    private fun askBatteryExemption() {
        val pm = getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return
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
        dropWebView()
        // The server first: a main tablet whose browser is being updated must still serve the other screens.
        if (mode != Mode.KITCHEN) PosService.start(this)
        val w = makeWebView() ?: run { showNoWebView(webViewError); return }
        root.addView(w, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        status = text("Starting ARES POS…").apply {
            gravity = Gravity.CENTER; setTextSize(TypedValue.COMPLEX_UNIT_SP, 28f); setBackgroundColor(Color.BLACK)
        }
        root.addView(status, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            permissionBox = true
            requestPermissions(arrayOf(android.Manifest.permission.POST_NOTIFICATIONS), 1)
        }
        if (mode == Mode.KITCHEN) {
            // Nothing runs locally: the kitchen page lives on the main tablet.
            load(kitchenUrl())
            watchKitchen()
        } else {
            HardwareBridge.lastUrl?.let { load(it) }      // the service was already running
        }
        if (prefs.pinned) try { startLockTask() } catch (_: Exception) { }
        // Every mode runs all day: ask once per role to be left out of battery optimisation (Doze).
        if (prefs.askedBattery != mode.key) {
            prefs.askedBattery = mode.key
            askBatteryExemption()
        }
    }

    // ================================================================== the camera while a guest signs
    private fun cameraAllowed() =
        checkSelfPermission(android.Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED

    private fun askCamera() {
        if (cameraAllowed() || isFinishing || isDestroyed) return cameraAnswered()
        if (permissionBox) { cameraNext = true; return }
        permissionBox = true
        requestPermissions(arrayOf(android.Manifest.permission.CAMERA), ASK_CAMERA)
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        permissionBox = false
        if (requestCode == ASK_CAMERA) cameraAnswered()
        else if (cameraNext) { cameraNext = false; askCamera() }
    }

    private fun cameraAnswered() {
        cameraRequest?.let { answerBrowser(it, cameraAllowed()) }
        cameraRequest = null
        pageCamera.permissionAnswered()
    }

    private fun answerBrowser(req: PermissionRequest, yes: Boolean) = try {
        if (yes) req.grant(arrayOf(PermissionRequest.RESOURCE_VIDEO_CAPTURE)) else req.deny()
    } catch (e: Throwable) { Log.w(TAG, "camera answer: $e") }

    private fun isThisTablet(host: String?) = host == "127.0.0.1" || host == "localhost"

    /** Only the store's own POS pages may use the app's camera: this tablet's, or the main computer's. */
    private fun isPosPage(): Boolean {
        val host = Uri.parse(pageUrl).host ?: return false
        if (isThisTablet(host)) return true
        val main = try {
            Py.module(this, "android_platform.boot")?.callAttr("main_url")?.toString() ?: ""
        } catch (e: Throwable) { Log.w(TAG, "main address: $e"); "" }
        return host == Uri.parse(main).host
    }

    /** The guest's signing screen from another computer, with assets/ares-page.js put in front of its own scripts: it
     *  is a frame inside the POS page (evaluateJavascript doesn't reach those) and asks for the camera straight away.
     *  Null = load it the normal way (also whenever anything goes wrong). Runs on a WebView thread. */
    private fun signingPage(req: WebResourceRequest): WebResourceResponse? {
        val u = req.url
        val path = u.path ?: return null
        if (req.method != "GET" || u.scheme != "http" || isThisTablet(u.host) ||
            !(path.endsWith("/display.html") || path.trimEnd('/') == "/display")) return null
        return try {
            val c = URL(u.toString()).openConnection() as HttpURLConnection
            c.connectTimeout = 4000; c.readTimeout = 8000
            try {
                if (c.responseCode != 200) return null
                val html = c.inputStream.use { it.readBytes().toString(Charsets.UTF_8) }
                val at = html.indexOf("<head>").let { if (it < 0) return null else it + 6 }
                val out = html.substring(0, at) + "<script>" + pageJs + "</script>" + html.substring(at)
                WebResourceResponse("text/html", "utf-8", 200, "OK", mapOf("Cache-Control" to "no-store"),
                    ByteArrayInputStream(out.toByteArray(Charsets.UTF_8)))
            } finally { c.disconnect() }
        } catch (e: Throwable) { Log.w(TAG, "signing page: $e"); null }
    }

    private fun kitchenUrl() = "${prefs.mainUrl.trimEnd('/')}/kds.html"

    private fun load(url: String) {
        lastLoaded = url
        web?.loadUrl(url)
    }

    override fun onShowUrl(url: String) = load(url)

    override fun onProblem(text: String) = toast(text)

    override fun onCloseApp() { moveTaskToBack(true) }

    /** A barcode from a scanner the app reads itself: type it into the page the way a keyboard scanner would.
     *  Into the focused text box when there is one (the ID-check box), else as key presses for badge.js /
     *  order barcodes. Chromium 52+ (KeyboardEvent with `key`). */
    override fun onScan(text: String) {
        val w = web ?: return
        val js = """
            (function(t){var a=document.activeElement;
            function key(el,k){el.dispatchEvent(new KeyboardEvent('keydown',{key:k,bubbles:true,cancelable:true}));}
            if(a&&/^(INPUT|TEXTAREA)$/.test(a.tagName)&&!a.readOnly&&!a.disabled){
              var s=a.selectionStart==null?a.value.length:a.selectionStart,e=a.selectionEnd==null?s:a.selectionEnd;
              a.value=a.value.slice(0,s)+t+a.value.slice(e);
              try{a.setSelectionRange(s+t.length,s+t.length);}catch(_){}
              a.dispatchEvent(new Event('input',{bubbles:true}));
              key(a,'Enter');a.dispatchEvent(new Event('change',{bubbles:true}));return;}
            var el=a||document.body;for(var i=0;i<t.length;i++)key(el,t[i]);key(el,'Enter');})(${q(text)});
        """.trimIndent()
        try { w.evaluateJavascript(js, null) } catch (e: Throwable) { Log.w(TAG, "scan inject: $e") }
    }

    private fun dropWebView() {
        val w = web ?: return
        web = null
        try { (w.parent as? ViewGroup)?.removeView(w) } catch (_: Throwable) { }
        try { w.destroy() } catch (_: Throwable) { }
    }

    /** Replace a WebView whose renderer died (Android 8+) or that is otherwise unusable, keep the page. */
    private fun rebuildWebView(dead: WebView?) {
        if (dead != null && dead !== web) {
            try { (dead.parent as? ViewGroup)?.removeView(dead) } catch (_: Throwable) { }
            try { dead.destroy() } catch (_: Throwable) { }
        }
        dropWebView()
        val w = makeWebView() ?: run { showNoWebView(webViewError); return }
        root.addView(w, 0, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        (lastLoaded ?: HardwareBridge.lastUrl)?.let { load(it) }
    }

    private var webViewError: Throwable? = null

    /** Null when the system WebView can't be created right now (being updated, disabled, missing). */
    @SuppressLint("SetJavaScriptEnabled")
    private fun makeWebView(): WebView? = try {
        buildWebView().also { webViewError = null }
    } catch (e: Throwable) {
        Log.e(TAG, "no WebView", e)
        AresApp.logCrash(this, "WebView could not be created: $e")
        webViewError = e
        null
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun buildWebView(): WebView {
        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG)     // never inspectable over USB in a release
        val w = WebView(this)
        web = w
        w.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            @Suppress("DEPRECATION") databaseEnabled = true
            mediaPlaybackRequiresUserGesture = false      // order-ready chimes on kitchen screens
            setSupportZoom(false); builtInZoomControls = false; displayZoomControls = false
            setSupportMultipleWindows(true)               // window.open / target=_blank open in this screen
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

            override fun onPageStarted(view: WebView, url: String?, favicon: android.graphics.Bitmap?) {
                mainFrameFailed = false
                pageUrl = url ?: ""
            }

            override fun shouldInterceptRequest(view: WebView, req: WebResourceRequest): WebResourceResponse? = signingPage(req)

            override fun onPageFinished(view: WebView, url: String) {
                if (!mainFrameFailed) {
                    kitchenMoved(url)
                    status?.visibility = View.GONE
                    loadFailures = 0
                }
                // window.print() does nothing in a WebView: send it to Android's print screen instead. Pages the POS
                // writes into a print window (gift certificates, staff badges) are collected and printed the same way.
                view.evaluateJavascript(PRINT_JS, null)
                view.evaluateJavascript(pageJs, null)             // camera on plain http, named downloads
            }

            override fun onReceivedError(view: WebView, req: WebResourceRequest, err: WebResourceError) {
                if (req.isForMainFrame) pageFailed(view, req.url, "${err.description}")
            }

            override fun onReceivedHttpError(view: WebView, req: WebResourceRequest, resp: WebResourceResponse) {
                if (req.isForMainFrame && resp.statusCode >= 500) pageFailed(view, req.url, "HTTP ${resp.statusCode}")
            }

            // Android 8+: the renderer is a separate process. If it dies (out of memory, a Chromium bug) the
            // app is killed too, unless we drop the dead WebView here and make a new one.
            override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
                if (Build.VERSION.SDK_INT < 26) return false
                val why = "renderer gone: crashed=${detail.didCrash()} priority=${detail.rendererPriorityAtExit()}"
                Log.e(TAG, why)
                AresApp.logCrash(this@MainActivity, "WebView $why")
                val now = SystemClock.elapsedRealtime()
                if (now - lastRendererCrash < 60_000) rendererCrashes++ else rendererCrashes = 1
                lastRendererCrash = now
                root.postDelayed({
                    if (isFinishing || isDestroyed) return@postDelayed
                    rebuildWebView(view)
                    toast("The screen restarted")
                }, if (rendererCrashes >= 3) 10_000L else 300L)       // crashing again and again: slow down
                return true
            }
        }
        w.webChromeClient = object : WebChromeClient() {
            override fun onShowFileChooser(
                view: WebView, cb: ValueCallback<Array<Uri>>, params: FileChooserParams
            ): Boolean {
                fileCallback?.onReceiveValue(null)
                if (prefs.pinned) {
                    // The file picker is another app: a pinned screen can't open it.
                    cb.onReceiveValue(null)
                    toast("Unpin the POS (Back five times) to pick a file")
                    return true
                }
                fileCallback = cb
                return try {
                    startActivityForResult(params.createIntent(), PICK_FILE); true
                } catch (_: Exception) { fileCallback = null; false }
            }

            /** The browser's own camera, on the main tablet itself (127.0.0.1): the picture only, never the microphone. */
            override fun onPermissionRequest(req: PermissionRequest) {
                val camera = req.resources.contentEquals(arrayOf(PermissionRequest.RESOURCE_VIDEO_CAPTURE))
                if (!camera || !isThisTablet(req.origin?.host)) { answerBrowser(req, false); return }
                if (cameraAllowed()) { answerBrowser(req, true); return }
                cameraRequest?.let { answerBrowser(it, false) }
                cameraRequest = req
                askCamera()
            }

            override fun onPermissionRequestCanceled(req: PermissionRequest) { if (cameraRequest === req) cameraRequest = null }

            /** window.open(): the page asks for a new window; show it in this one instead. */
            override fun onCreateWindow(view: WebView, isDialog: Boolean, isUserGesture: Boolean, resultMsg: Message?): Boolean {
                val transport = resultMsg?.obj as? WebView.WebViewTransport ?: return false
                return try {
                    val catcher = WebView(this@MainActivity)
                    var done = false
                    catcher.webViewClient = object : WebViewClient() {
                        override fun shouldOverrideUrlLoading(v: WebView, req: WebResourceRequest): Boolean {
                            val u = req.url
                            if (u.scheme == "http" || u.scheme == "https") load(u.toString())
                            done = true
                            root.post { try { catcher.destroy() } catch (_: Throwable) { } }
                            return true
                        }

                        override fun onRenderProcessGone(v: WebView, detail: RenderProcessGoneDetail): Boolean {
                            if (Build.VERSION.SDK_INT < 26) return false
                            done = true
                            root.post { try { catcher.destroy() } catch (_: Throwable) { } }
                            return true                       // the popup is gone; the POS screen stays
                        }
                    }
                    transport.webView = catcher
                    resultMsg.sendToTarget()
                    // window.open("") with no navigation (the print shim's path): don't keep the popup for ever
                    root.postDelayed({ if (!done) try { catcher.destroy() } catch (_: Throwable) { } }, 60_000)
                    true
                } catch (_: Throwable) { false }
            }
        }
        w.setDownloadListener { url, _, disposition, mime, _ ->
            val name = URLUtil.guessFileName(url, disposition, mime)
            // CSV exports, templates and backups: the page fetches it (keeps the log-in) and hands the bytes over.
            val js = "window.aresSaveUrl ? aresSaveUrl(${q(url)}, ${q(name)}, ${q(mime ?: "")}) : AresAndroid.saveFailed('the page is still loading');"
            w.evaluateJavascript(js, null)
        }
        return w
    }

    /** A main-frame load failed (main tablet still booting, Wi-Fi not up yet): keep retrying, back off a little. */
    private fun pageFailed(view: WebView, url: Uri, why: String) {
        mainFrameFailed = true
        loadFailures += 1
        Log.w(TAG, "page failed ($loadFailures): $url $why")
        status?.apply {
            text = "Waiting for the main tablet…\n${url.host ?: url}\n($why, retrying)"
            visibility = View.VISIBLE
        }
        val delay = (3000L * loadFailures).coerceAtMost(15_000L)
        val mode = prefs.mode
        if (loadFailures % 5 == 0 && mode == Mode.KITCHEN) {
            rediscoverMain()
            return
        }
        val next = if (loadFailures % 5 == 0 && (mode == Mode.STATION || mode == Mode.DISPLAY)) {
            // Back to the station's own page, which has its own reconnect loop.
            if (PosService.port != 0) "http://127.0.0.1:${PosService.port}/lost" else (HardwareBridge.lastUrl ?: url.toString())
        } else url.toString()
        view.postDelayed({ if (web === view && !isDestroyed) view.loadUrl(next) }, delay)
    }

    /** Kitchen screen: the page itself followed a takeover to another tablet (kds.js). Start there next time. */
    private fun kitchenMoved(url: String) {
        if (prefs.mode != Mode.KITCHEN || !url.contains("/kds.html")) return
        val base = url.substringBefore("/kds.html")
        if (base.startsWith("http") && base != prefs.mainUrl.trimEnd('/')) prefs.mainUrl = base
    }

    /** Kitchen screen, while it is showing: a page that is already open never fails to load, it only shows NO
     *  CONNECTION. So the app asks the main tablet for an answer itself, and looks for it after about 45 seconds of
     *  silence: a backup took over, or the router gave it another address. */
    private fun watchKitchen() {
        if (kitchenWatch?.isAlive == true) return
        kitchenWatch = thread(name = "ares-kitchen-watch", isDaemon = true) {
            var misses = 0
            while (!isDestroyed && prefs.mode == Mode.KITCHEN) {
                try { Thread.sleep(15_000) } catch (_: InterruptedException) { return@thread }
                try {
                    val boot = Py.module(this, "android_platform.boot") ?: continue
                    val base = prefs.mainUrl.trimEnd('/')
                    if (boot.callAttr("answers", base, 4.0).toBoolean()) {
                        misses = 0
                        if (prefs.mainStore.isEmpty()) prefs.mainStore = boot.callAttr("store_of", base).toString()
                    } else if (++misses >= 3) {
                        misses = 0
                        val next = myMain()
                        if (next.isNotBlank() && next != base) {
                            prefs.mainUrl = next
                            toast("Main tablet found at $next")
                            runOnUiThread { if (!isDestroyed) load(kitchenUrl()) }
                        }
                    }
                } catch (e: Throwable) { Log.w(TAG, "kitchen watch: $e") }
            }
        }
    }

    /** This store's main tablet on the network now ("" = none, or more than one and no way to tell). Worker thread. */
    private fun myMain(): String {
        val boot = Py.module(this, "android_platform.boot") ?: return ""
        return withMulticast { boot.callAttr("find_my_main", prefs.mainStore).toString() }
    }

    /** Kitchen screen that could not load its page: the main tablet may have a new address. */
    private fun rediscoverMain() {
        thread(name = "ares-rediscover") {
            try {
                val url = myMain()
                if (url.isNotBlank() && url != prefs.mainUrl) {
                    prefs.mainUrl = url
                    toast("Main tablet found at $url")
                }
            } catch (e: Throwable) {
                Log.w(TAG, "rediscovery failed", e)
            }
            runOnUiThread { if (!isDestroyed) load(kitchenUrl()) }
        }
    }

    private fun q(s: String) = org.json.JSONObject.quote(s)

    @Deprecated("Activity result API is not needed for one picker")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (requestCode == PICK_FILE) {
            fileCallback?.onReceiveValue(WebChromeClient.FileChooserParams.parseResult(resultCode, data))
            fileCallback = null
            return
        }
        if (requestCode == SCAN_QR) {
            val text = if (resultCode == RESULT_OK) data?.getStringExtra(ScanActivity.EXTRA_TEXT) ?: "" else ""
            try { web?.evaluateJavascript("window.aresCameraResult&&aresCameraResult(${q(text)});", null) }
            catch (e: Throwable) { Log.w(TAG, "camera result: $e") }
            return
        }
        if (requestCode == PICK_BACKUP_TREE) {
            val uri = data?.data
            if (resultCode == RESULT_OK && uri != null) {
                try {
                    val usb = UsbBackup(this)
                    usb.set(uri)
                    toast("Backup drive: ${usb.label()}. Now in the POS: Admin → Backups → Set up USB drive.")
                    thread(name = "ares-usb-first") { usb.sync() }
                } catch (e: Throwable) { toast("Could not keep access to that drive: ${e.message}") }
            }
            return
        }
        super.onActivityResult(requestCode, resultCode, data)
    }

    /** Called from the page (on a WebView thread, not the UI thread). */
    inner class JsBridge {
        private var part: FileOutputStream? = null
        private var partFile: File? = null
        private var partName = ""
        private var partMime = ""

        /** Gift cards from another POS (the release's giftscan.js): is there a camera, and scan one code with it. */
        @JavascriptInterface
        fun hasCamera(): Boolean = ScanActivity.available(this@MainActivity)

        @JavascriptInterface
        fun scanQr(hint: String) = runOnUiThread {
            try {
                startActivityForResult(Intent(this@MainActivity, ScanActivity::class.java)
                    .putExtra(ScanActivity.EXTRA_HINT, hint), SCAN_QR)
            } catch (e: Throwable) { toast("Could not open the camera: ${e.message}") }
        }

        /** The app's camera for a POS page on a plain http address (assets/ares-page.js, PageCamera.kt). */
        @JavascriptInterface
        fun camOpen(facing: String): Int = if (isPosPage()) pageCamera.open(facing) else -1

        @JavascriptInterface
        fun camFrame(id: Int, seen: Int): String = if (id < 0) "E:NotAllowedError" else pageCamera.frame(id, seen)

        @JavascriptInterface
        fun camClose(id: Int) = pageCamera.close(id)

        /** Chargeback protection is on in this store: ask for the camera now, not in front of the first guest. */
        @JavascriptInterface
        fun camAsk() {
            if (askedCamera || !hasCamera() || !isPosPage()) return
            askedCamera = true
            runOnUiThread { askCamera() }
        }

        @JavascriptInterface
        fun save(dataUrl: String, name: String, mime: String) {
            try {
                val bytes = Base64.decode(dataUrl.substringAfter(","), Base64.DEFAULT)
                val (out, where) = openDownload(name, mime.ifBlank { "application/octet-stream" })
                out.use { it.write(bytes) }
                toast("Saved $name to $where")
            } catch (e: Throwable) { toast("Could not save $name: ${e.message}") }
        }

        @JavascriptInterface
        fun saveFailed(msg: String) = toast("Download failed: $msg")

        @JavascriptInterface
        @Synchronized
        fun begin(name: String, mime: String): Boolean = try {
            abortPart()
            val f = File(cacheDir, "dl-" + name.replace(Regex("[^A-Za-z0-9._-]"), "_"))
            part = FileOutputStream(f)
            partFile = f; partName = name; partMime = mime.ifBlank { "application/octet-stream" }
            true
        } catch (e: Throwable) { toast("Could not save $name: ${e.message}"); false }

        @JavascriptInterface
        @Synchronized
        fun append(b64: String) {
            try { part?.write(Base64.decode(b64, Base64.DEFAULT)) }
            catch (e: Throwable) { abortPart(); toast("Could not save $partName: ${e.message}") }
        }

        @JavascriptInterface
        @Synchronized
        fun end() {
            val f = partFile ?: return
            try {
                part?.close(); part = null
                val (out, where) = openDownload(partName, partMime)
                out.use { o -> f.inputStream().use { it.copyTo(o) } }
                toast("Saved $partName to $where")
            } catch (e: Throwable) { toast("Could not save $partName: ${e.message}") }
            finally { abortPart() }
        }

        @JavascriptInterface
        @Synchronized
        fun abort(msg: String) { abortPart(); toast("Download failed: $msg") }

        private fun abortPart() {
            try { part?.close() } catch (_: Throwable) { }
            part = null
            try { partFile?.delete() } catch (_: Throwable) { }
            partFile = null
        }

        /** window.open("") + document.write(html) + print: the gift certificate (v1.98/v1.99) and the staff badge sheet. */
        @JavascriptInterface
        fun printHtml(html: String) = runOnUiThread { printPage(html) }

        @JavascriptInterface
        fun print(title: String) = runOnUiThread {
            val w = web ?: return@runOnUiThread
            val pm = getSystemService(Context.PRINT_SERVICE) as? PrintManager
            if (pm == null) { toast("This tablet has no print service"); return@runOnUiThread }
            try {
                pm.print(title, w.createPrintDocumentAdapter(title), PrintAttributes.Builder().build())
            } catch (e: Throwable) { toast("This tablet can't print from the screen: ${e.message}") }
        }
    }

    private var printView: WebView? = null

    /** A page the POS wrote into a print window: render it in a WebView of its own (not on screen) and hand it to
     *  Android's print screen, so it goes to a Wi-Fi/office printer or "Save as PDF", never the receipt printer.
     *  PrintManager + createPrintDocumentAdapter are API 19+, fine from Android 7. */
    private fun printPage(html: String) {
        val pm = getSystemService(Context.PRINT_SERVICE) as? PrintManager
        if (pm == null) { toast("This tablet has no print service"); return }
        val title = Regex("<title>(.*?)</title>", RegexOption.IGNORE_CASE).find(html)?.groupValues?.get(1)
            ?.replace(Regex("<[^>]*>"), "")?.trim()?.ifBlank { null } ?: "ARES POS"
        try {
            printView?.let { old -> printView = null; try { old.destroy() } catch (_: Throwable) { } }
            val pv = WebView(this)
            printView = pv
            pv.settings.javaScriptEnabled = false        // the page's own window.print() is not needed here
            pv.webViewClient = object : WebViewClient() {
                private var printed = false
                override fun onPageFinished(view: WebView, url: String) {
                    if (printed || view !== printView) return
                    printed = true
                    try {
                        pm.print(title, view.createPrintDocumentAdapter(title), PrintAttributes.Builder().build())
                    } catch (e: Throwable) { toast("This tablet can't print from the screen: ${e.message}") }
                }
            }
            val base = web?.url ?: HardwareBridge.lastUrl ?: "http://127.0.0.1/"
            pv.loadDataWithBaseURL(base, html, "text/html", "utf-8", null)
        } catch (e: Throwable) {
            Log.w(TAG, "print page", e)
            toast("Could not open the print screen: ${e.message}")
        }
    }

    /** Where downloads go: the Downloads folder on Android 10+, the app's own folder before that. */
    private fun openDownload(name: String, mime: String): Pair<OutputStream, String> {
        if (Build.VERSION.SDK_INT >= 29) {
            val v = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, name)
                put(MediaStore.Downloads.MIME_TYPE, mime)
            }
            val uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, v)
                ?: throw IllegalStateException("no Downloads folder")
            val out = contentResolver.openOutputStream(uri) ?: throw IllegalStateException("Downloads not writable")
            return out to "Downloads"
        }
        val dir = getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS) ?: filesDir
        return FileOutputStream(File(dir, name)) to dir.absolutePath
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
        if (isFinishing || isDestroyed) return
        val items = arrayOf(
            "Reload the POS",
            (if (prefs.autostart) "✓ " else "") + "Start with the tablet",
            (if (prefs.pinned) "✓ " else "") + "Pin the POS (staff can't leave it)",
            (if (isHome()) "✓ " else "") + "Use ARES POS as the home screen",
            "Allow running in the background (battery)",
            "Backup USB drive" + (UsbBackup(this).takeIf { it.isSetUp() }?.let { ": ${it.label()}" } ?: " (none picked)"),
            "Show the crash log",
            "Printer and barcode scanner on this tablet",
            "Change what this tablet is (${prefs.mode?.label ?: "-"})",
        )
        AlertDialog.Builder(this).setTitle("ARES POS on this tablet").setItems(items) { _, which ->
            when (which) {
                0 -> { loadFailures = 0; web?.reload() ?: prefs.mode?.let { start(it) } }
                1 -> prefs.autostart = !prefs.autostart
                2 -> {
                    prefs.pinned = !prefs.pinned
                    try { if (prefs.pinned) startLockTask() else stopLockTask() } catch (_: Exception) { }
                }
                3 -> setHome(!isHome())
                4 -> askBatteryExemption()
                5 -> showBackupDrive()
                6 -> showCrashLog()
                7 -> showPeripherals()
                8 -> AlertDialog.Builder(this)
                    .setMessage("Change this tablet's role? The app restarts. A main tablet keeps its data.")
                    .setPositiveButton("Change") { _, _ ->
                        prefs.mode = null
                        prefs.relaunch = true
                        stopService(Intent(this, PosService::class.java))
                        android.os.Process.killProcess(android.os.Process.myPid())
                    }
                    .setNegativeButton("Cancel", null).show()
            }
        }.show()
    }

    /** What the app found on the tablet's USB: the Elo PayPoint built-ins or plugged-in printers and scanners. */
    private fun showPeripherals() {
        val printers = try { Printers.list(this) } catch (_: Throwable) { emptyList() }
        val ip = Printers.lanAddress()
        val sb = StringBuilder()
        sb.append("Printers on this tablet\n")
        if (printers.isEmpty()) sb.append("  none found (USB). On an Elo PayPoint, check the printer has paper and its cover is closed.\n")
        printers.forEachIndexed { i, p ->
            sb.append("  • ${p.name} (${if (p.star) "Star raster" else "ESC/POS"})\n")
            sb.append("    In the POS: Admin → Hardware → USB printers → add it.\n")
            if (ip != null) sb.append("    From other tablets or a PC: network printer $ip port ${Printers.PORT + i}.\n")
        }
        sb.append("\nBarcode scanner\n  ${Scanner.status}\n")
        if (Scanner.lastScan.isNotBlank()) sb.append("  Last read: ${Scanner.lastScan.take(40)}\n")
        sb.append("\nThe cash drawer opens through the receipt printer (Admin → Hardware → Cash drawer → Test).")
        val always = prefs.scannerAlwaysOn
        AlertDialog.Builder(this).setTitle("Printer and scanner").setMessage(sb.toString())
            .setPositiveButton("OK", null)
            .setNeutralButton(if (always) "Scanner: use its button" else "Scanner: always on") { _, _ ->
                prefs.scannerAlwaysOn = !always
                thread(isDaemon = true) { try { Scanner.applyMode(this) } catch (_: Throwable) { } }
                toast(if (!always) "Scanner reads all the time (presentation mode)" else "Scanner reads when its button is pressed")
            }
            .setNegativeButton("Look again") { _, _ ->
                thread(isDaemon = true) {
                    try { Printers.serve(this); Scanner.refresh() } catch (_: Throwable) { }
                    runOnUiThread { if (!isFinishing && !isDestroyed) try { showPeripherals() } catch (_: Throwable) { } }
                }
            }
            .show()
    }

    /** Backups on a USB stick / SD card: pick the drive with Android's folder picker (works from Android 7 up),
     *  then the POS copies every night's backup to it (Admin -> Backups -> Set up USB drive). */
    private fun showBackupDrive() {
        val usb = UsbBackup(this)
        val pick = {
            try {
                val i = Intent(Intent.ACTION_OPEN_DOCUMENT_TREE)
                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION or
                              Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION)
                toast("Choose the USB drive itself (its top folder), then tap Allow / Use this folder.")
                startActivityForResult(i, PICK_BACKUP_TREE)
            } catch (e: Throwable) { toast("This tablet has no folder picker: ${e.message}") }
        }
        if (!usb.isSetUp()) {
            AlertDialog.Builder(this).setTitle("Backup USB drive")
                .setMessage("Plug a USB drive (or SD card) into this tablet, then pick it. Every night's backup is " +
                            "copied to it and checked. After picking it: in the POS, Admin → Backups → Set up USB drive.")
                .setPositiveButton("Pick the drive") { _, _ -> pick() }
                .setNegativeButton("Cancel", null).show()
            return
        }
        val plugged = usb.pluggedIn()
        val items = arrayOf("Copy backups to it now", "Pick another drive", "Forget this drive", "Bring guest photos back from it")
        AlertDialog.Builder(this)
            .setTitle("Backup USB drive: ${usb.label()}" + if (plugged) " (plugged in)" else " (not plugged in)")
            .setItems(items) { _, which ->
                when (which) {
                    0 -> thread(name = "ares-usb-now") {
                        val r = usb.sync(checkAll = true)
                        toast(when {
                            r.isNotBlank() -> r
                            !usb.pluggedIn() -> "The backup drive isn't plugged in."
                            else -> "The drive already has every backup."
                        })
                    }
                    1 -> pick()
                    2 -> { usb.forget(); toast("Forgotten. The POS will say no USB backup drive is set up.") }
                    3 -> thread(name = "ares-usb-photos") { toast(usb.restorePhotos()) }
                }
            }.setNegativeButton("Close", null).show()
    }

    private fun showCrashLog() {
        val f = AresApp.crashLog(this)
        val body = try {
            if (!f.exists()) "No crashes recorded on this tablet."
            else {
                val all = f.readText()
                if (all.length > 8000) "…" + all.takeLast(8000) else all
            }
        } catch (e: Exception) { "Could not read the log: ${e.message}" }
        val tv = TextView(this).apply {
            text = body; setTextIsSelectable(true); typeface = Typeface.MONOSPACE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f); val p = dp(16); setPadding(p, p, p, p)
        }
        AlertDialog.Builder(this).setTitle("ARES POS crash log")
            .setView(ScrollView(this).apply { addView(tv) })
            .setPositiveButton("Close", null)
            .setNegativeButton("Clear") { _, _ -> try { f.delete() } catch (_: Exception) { } }
            .show()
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

    private fun toast(s: String) = runOnUiThread {
        try { Toast.makeText(this, s, Toast.LENGTH_LONG).show() } catch (_: Throwable) { }   // Android 7.1 BadTokenException
    }

    companion object {
        /** True while the POS screen is the one in front (the service uses it after a restart). */
        @Volatile private var rendererCrashes = 0
        @Volatile private var lastRendererCrash = 0L
        @Volatile var inFront = false
        private const val TAG = "AresScreen"
        private const val SCAN_QR = 9
        private const val ASK_CAMERA = 2
        @Volatile private var askedCamera = false
        private const val PICK_FILE = 7
        private const val PICK_BACKUP_TREE = 8
        private const val WEBVIEW_MIN = 57       // the JS is rewritten for Chromium 52+, but the screens are laid out with CSS Grid (Chromium 57+)
        private const val WEBVIEW_GOOD = 84      // flex gap: below this, spacing on some screens is off

        /** Run in every page once loaded (ES5, Chromium 52+). window.print() -> Android's print screen. The POS prints
         *  gift certificates and staff badges by opening a blank window, writing HTML into it and calling print():
         *  in a WebView that window is never shown, so collect the HTML and hand it to printHtml instead. A
         *  window.open with a real URL still goes through onCreateWindow. */
        private val PRINT_JS = """
            (function(){
              window.print = function(){ AresAndroid.print(document.title || 'ARES POS'); };
              if (window.__aresOpen) return;
              window.__aresOpen = true;
              var real = window.open;
              window.open = function(u){
                var s = u == null ? '' : String(u).trim();
                if (s && s !== 'about:blank') return real.apply(window, arguments);
                var buf = [];
                var doc = {
                  write: function(){ for (var i = 0; i < arguments.length; i++) buf.push(String(arguments[i])); },
                  writeln: function(){ for (var i = 0; i < arguments.length; i++) buf.push(String(arguments[i]) + '\n'); },
                  open: function(){ buf = []; return doc; },
                  close: function(){ var h = buf.join(''); buf = []; if (h) AresAndroid.printHtml(h); }
                };
                var w = { document: doc, closed: false, focus: function(){}, close: function(){ w.closed = true; },
                          print: function(){ doc.close(); }, addEventListener: function(){}, removeEventListener: function(){} };
                w.window = w; w.self = w;
                return w;
              };
            })();
        """.trimIndent()
    }
}
