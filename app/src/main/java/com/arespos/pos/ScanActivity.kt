@file:Suppress("DEPRECATION")   // android.hardware.Camera: the one camera API that works the same from Android 7 to today

package com.arespos.pos

import android.Manifest
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.ImageFormat
import android.hardware.Camera
import android.os.Bundle
import android.os.Handler
import android.os.HandlerThread
import android.os.Looper
import android.util.Log
import android.view.Gravity
import android.view.Surface
import android.view.SurfaceHolder
import android.view.SurfaceView
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.view.WindowManager
import android.widget.Button
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView

/**
 * The tablet's camera, looking for one QR code (a gift card from the store's old POS). Opened by the page through
 * AresAndroid.scanQr; gives the text back and closes. Pictures are never saved. "Switch camera" is remembered, because
 * a tablet in a stand often has its back camera covered.
 */
class ScanActivity : Activity(), SurfaceHolder.Callback, Camera.PreviewCallback {
    private val ui = Handler(Looper.getMainLooper())
    private val decoder = QrDecoder()
    private lateinit var prefs: Prefs
    private lateinit var root: FrameLayout
    private lateinit var view: SurfaceView
    private lateinit var hint: TextView
    private var worker: HandlerThread? = null
    private var camera: Camera? = null
    private var cameraId = 0
    private var frameW = 0
    private var frameH = 0
    private var surfaceReady = false
    private var asked = false
    private var autoFocus = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = Prefs(this)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON or WindowManager.LayoutParams.FLAG_FULLSCREEN)
        asked = savedInstanceState?.getBoolean("asked") ?: false
        cameraId = pickCamera()
        root = FrameLayout(this).apply { setBackgroundColor(Color.BLACK) }
        view = SurfaceView(this).also { it.holder.addCallback(this) }
        root.addView(view, FrameLayout.LayoutParams(MATCH_PARENT, MATCH_PARENT, Gravity.CENTER))
        hint = TextView(this).apply {
            text = intent.getStringExtra(EXTRA_HINT) ?: "Hold the code in front of the camera"
            textSize = 22f; setTextColor(Color.WHITE); setBackgroundColor(0xB0000000.toInt())
            gravity = Gravity.CENTER; setPadding(32, 32, 32, 32)
        }
        root.addView(hint, FrameLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT, Gravity.TOP))
        val bar = LinearLayout(this).apply { gravity = Gravity.CENTER; setPadding(24, 24, 24, 48) }
        if (Camera.getNumberOfCameras() > 1) bar.addView(button("Switch camera") {
            cameraId = (cameraId + 1) % Camera.getNumberOfCameras()
            prefs.scanCamera = cameraId
            closeCamera(); openCamera()
        })
        bar.addView(button("Cancel") { finish() })
        root.addView(bar, FrameLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT, Gravity.BOTTOM))
        setContentView(root)
    }

    private fun button(label: String, tap: () -> Unit) = Button(this).apply {
        text = label; textSize = 20f; setPadding(48, 28, 48, 28); setOnClickListener { tap() }
    }

    private fun pickCamera(): Int {
        val n = Camera.getNumberOfCameras()
        if (prefs.scanCamera in 0 until n) return prefs.scanCamera
        val info = Camera.CameraInfo()
        return (0 until n).firstOrNull {
            try { Camera.getCameraInfo(it, info); info.facing == Camera.CameraInfo.CAMERA_FACING_BACK } catch (_: Throwable) { false }
        } ?: 0
    }

    override fun onSaveInstanceState(out: Bundle) { super.onSaveInstanceState(out); out.putBoolean("asked", asked) }

    override fun onResume() {
        super.onResume()
        ui.postDelayed(giveUp, GIVE_UP_MS)
        if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) openCamera()
        else if (!asked) { asked = true; requestPermissions(arrayOf(Manifest.permission.CAMERA), 1) }
        else hint.text = NO_PERMISSION
    }

    override fun onPause() {
        ui.removeCallbacksAndMessages(null)
        closeCamera()
        super.onPause()
    }

    override fun surfaceCreated(h: SurfaceHolder) { surfaceReady = true; openCamera() }
    override fun surfaceChanged(h: SurfaceHolder, format: Int, w: Int, hgt: Int) { }
    override fun surfaceDestroyed(h: SurfaceHolder) { surfaceReady = false; closeCamera() }

    private val giveUp = Runnable { finish() }            // forgotten on screen: don't leave the camera running
    private val refocus = object : Runnable {
        override fun run() {
            try { if (autoFocus) camera?.autoFocus { _, _ -> } } catch (_: Throwable) { }
            ui.postDelayed(this, 2000)
        }
    }

    private fun openCamera() {
        if (camera != null || !surfaceReady || isFinishing ||
            checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) return
        try {
            val c = Camera.open(cameraId)
            camera = c
            val info = Camera.CameraInfo().also { Camera.getCameraInfo(cameraId, it) }
            val turn = when (windowManager.defaultDisplay.rotation) {
                Surface.ROTATION_90 -> 90; Surface.ROTATION_180 -> 180; Surface.ROTATION_270 -> 270; else -> 0
            }
            val angle = if (info.facing == Camera.CameraInfo.CAMERA_FACING_FRONT) (360 - (info.orientation + turn) % 360) % 360
                        else (info.orientation - turn + 360) % 360
            c.setDisplayOrientation(angle)
            val p = c.parameters
            // Enough detail for a dense code, small enough for an old tablet to read several frames a second.
            val size = p.supportedPreviewSizes.minByOrNull { Math.abs(it.width * it.height - 1280 * 720) }!!
            p.setPreviewSize(size.width, size.height)
            p.previewFormat = ImageFormat.NV21
            val modes = p.supportedFocusModes ?: emptyList()
            autoFocus = false
            when {
                Camera.Parameters.FOCUS_MODE_CONTINUOUS_PICTURE in modes -> p.focusMode = Camera.Parameters.FOCUS_MODE_CONTINUOUS_PICTURE
                Camera.Parameters.FOCUS_MODE_AUTO in modes -> { p.focusMode = Camera.Parameters.FOCUS_MODE_AUTO; autoFocus = true }
            }
            c.parameters = p
            frameW = size.width; frameH = size.height
            fit(if (angle % 180 == 0) size.width else size.height, if (angle % 180 == 0) size.height else size.width)
            c.setPreviewDisplay(view.holder)
            c.setErrorCallback { _, e -> Log.w(TAG, "camera error $e"); closeCamera(); hint.text = NO_CAMERA }
            worker = HandlerThread("ares-qr").also { it.start() }
            c.addCallbackBuffer(ByteArray(size.width * size.height * ImageFormat.getBitsPerPixel(ImageFormat.NV21) / 8))
            c.setPreviewCallbackWithBuffer(this)
            c.startPreview()
            if (autoFocus) ui.postDelayed(refocus, 500)
        } catch (e: Throwable) {
            Log.w(TAG, "camera: $e")
            closeCamera()
            hint.text = NO_CAMERA
        }
    }

    /** The picture keeps its shape: as large as fits on the screen. */
    private fun fit(w: Int, h: Int) {
        val rw = root.width; val rh = root.height
        if (rw == 0 || rh == 0) return
        val k = minOf(rw.toFloat() / w, rh.toFloat() / h)
        view.layoutParams = FrameLayout.LayoutParams((w * k).toInt(), (h * k).toInt(), Gravity.CENTER)
    }

    /** One buffer: the next frame only comes once this one has been looked at, so slow tablets don't pile up work. */
    override fun onPreviewFrame(data: ByteArray?, c: Camera) {
        val w = worker ?: return
        if (data == null) return
        val fw = frameW; val fh = frameH
        Handler(w.looper).post {
            val text = try { decoder.decode(data, fw, fh) } catch (e: Throwable) { Log.w(TAG, "decode: $e"); null }
            ui.post {
                if (camera !== c || isFinishing) return@post
                if (text == null) try { c.addCallbackBuffer(data) } catch (_: Throwable) { }
                else { setResult(RESULT_OK, Intent().putExtra(EXTRA_TEXT, text)); finish() }
            }
        }
    }

    private fun closeCamera() {
        ui.removeCallbacks(refocus)
        val c = camera; camera = null
        try { c?.setPreviewCallbackWithBuffer(null); c?.stopPreview() } catch (_: Throwable) { }
        try { c?.release() } catch (_: Throwable) { }
        worker?.quit(); worker = null
    }

    companion object {
        private const val TAG = "AresScan"
        private const val GIVE_UP_MS = 60_000L
        private const val NO_CAMERA = "This camera can't be used right now. Try the other camera, or type the card number."
        private const val NO_PERMISSION = "ARES POS isn't allowed to use the camera. Allow it in the tablet's Settings, Apps, ARES POS, Permissions."
        const val EXTRA_HINT = "hint"
        const val EXTRA_TEXT = "text"

        fun available(ctx: Context): Boolean = try {
            ctx.packageManager.hasSystemFeature(PackageManager.FEATURE_CAMERA_ANY) && Camera.getNumberOfCameras() > 0
        } catch (_: Throwable) { false }
    }
}
