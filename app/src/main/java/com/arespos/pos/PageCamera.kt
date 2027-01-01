@file:Suppress("DEPRECATION")   // android.hardware.Camera: the one camera API that works the same from Android 7 to today

package com.arespos.pos

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.graphics.ImageFormat
import android.graphics.Rect
import android.graphics.SurfaceTexture
import android.graphics.YuvImage
import android.hardware.Camera
import android.os.Handler
import android.os.HandlerThread
import android.os.SystemClock
import android.util.Base64
import android.util.Log
import android.view.Surface
import android.view.WindowManager
import java.io.ByteArrayOutputStream

/**
 * The tablet's camera for a POS page that came over plain http (assets/ares-page.js): the browser itself gives the
 * camera only to https and to 127.0.0.1. The page opens it while a guest signs, asks for the newest picture several
 * times a second, and closes it. Nothing is saved here; the POS on the main computer keeps the photo.
 *
 * Never throws and never blocks the page: whatever is wrong becomes the error name a browser would give
 * (NotFoundError, NotAllowedError, NotReadableError), and the POS writes that down as the reason there is no photo.
 * A page that stops asking (closed, crashed, reloaded) loses the camera after a few seconds.
 */
class PageCamera(private val ctx: Context, private val inFront: () -> Boolean, private val askPermission: () -> Unit) {
    private val thread = HandlerThread("ares-page-camera").also { it.start() }
    private val h = Handler(thread.looper)
    private val lock = Any()

    // guarded by lock
    private var session = 0
    private var front = true
    private var error = ""
    private var permissionAsked = false
    private var permissionWait = false
    private var frame = ""
    private var frameNo = 0
    private var askedAt = 0L

    // used on the camera thread only
    private var camera: Camera? = null
    private var texture: SurfaceTexture? = null
    private var openFor = 0

    /** A page wants the camera. The newest request wins (the signing screen over whatever was open before). */
    fun open(facing: String): Int = synchronized(lock) {
        session += 1
        front = facing != "environment"
        error = ""; frame = ""; frameNo = 0; permissionAsked = false; permissionWait = false
        askedAt = SystemClock.elapsedRealtime()
        val id = session
        h.post { start(id) }
        id
    }

    /** "" = nothing newer than [seen] yet, "E:Name" = it can't be used, else "number:degrees:base64 JPEG". */
    fun frame(id: Int, seen: Int): String = synchronized(lock) {
        if (id != session) return "E:AbortError"
        askedAt = SystemClock.elapsedRealtime()
        if (error.isNotEmpty()) return "E:$error"
        if (frameNo > seen) return frame
        ""
    }

    fun close(id: Int) {
        synchronized(lock) { if (id != session) return; session += 1; frame = "" }
        h.post { stop() }
    }

    /** The app went to the background or its screen is closing: let go of the camera at once. */
    fun pause() { h.post { stop() } }

    /** Back in front: a page that is still asking gets the camera again. */
    fun resume() {
        val id = synchronized(lock) { session }
        h.post { if (wanted(id)) start(id) }
    }

    fun quit() { h.post { stop(); thread.quitSafely() } }

    fun permissionAnswered() {
        val id = synchronized(lock) { permissionWait = false; session }
        h.post { if (wanted(id)) start(id) }
    }

    private fun wanted(id: Int) = synchronized(lock) {
        id == session && id > 0 && error.isEmpty() && SystemClock.elapsedRealtime() - askedAt < IDLE_MS
    }

    private fun fail(id: Int, name: String) {
        synchronized(lock) { if (id == session) error = name }
        stop()
    }

    private fun start(id: Int) {
        if (!synchronized(lock) { id == session }) return
        if (camera != null && openFor == id) return
        stop()
        if (!inFront()) return                                    // resume() tries again
        if (!ScanActivity.available(ctx)) return fail(id, "NotFoundError")
        if (ctx.checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            val ask = synchronized(lock) {
                if (permissionWait) return                        // the box is on screen
                if (permissionAsked) false else { permissionAsked = true; permissionWait = true; true }
            }
            if (ask) askPermission() else fail(id, "NotAllowedError")
            return
        }
        try {
            val which = pick(synchronized(lock) { front })
            val c = Camera.open(which)
            camera = c; openFor = id
            val info = Camera.CameraInfo().also { Camera.getCameraInfo(which, it) }
            val p = c.parameters
            val size = p.supportedPreviewSizes.minByOrNull { Math.abs(it.width * it.height - 1280 * 720) }!!
            p.setPreviewSize(size.width, size.height)
            p.previewFormat = ImageFormat.NV21
            val modes = p.supportedFocusModes ?: emptyList()
            if (Camera.Parameters.FOCUS_MODE_CONTINUOUS_PICTURE in modes) p.focusMode = Camera.Parameters.FOCUS_MODE_CONTINUOUS_PICTURE
            c.parameters = p
            texture = SurfaceTexture(0).also { c.setPreviewTexture(it) }
            c.setErrorCallback { _, e -> Log.w(TAG, "camera error $e"); fail(id, "NotReadableError") }
            val buf = ByteArray(size.width * size.height * ImageFormat.getBitsPerPixel(ImageFormat.NV21) / 8)
            var last = 0L
            c.setPreviewCallbackWithBuffer { data, cam ->
                if (cam !== camera || data == null) return@setPreviewCallbackWithBuffer
                val now = SystemClock.elapsedRealtime()
                if (!wanted(id)) { stop(); return@setPreviewCallbackWithBuffer }
                if (now - last >= FRAME_MS) {
                    last = now
                    try { keep(id, data, size.width, size.height, info) } catch (e: Throwable) { Log.w(TAG, "frame: $e") }
                }
                try { cam.addCallbackBuffer(data) } catch (_: Throwable) { }
            }
            c.addCallbackBuffer(buf)
            c.startPreview()
            h.postDelayed({ checkAlive(id) }, IDLE_MS)
        } catch (e: Throwable) {
            Log.w(TAG, "camera: $e")
            fail(id, "NotReadableError")
        }
    }

    /** The preview can stall without an error, so a page that is gone is noticed without counting on frames. */
    private fun checkAlive(id: Int) {
        if (camera == null || openFor != id) return
        if (!wanted(id)) stop() else h.postDelayed({ checkAlive(id) }, IDLE_MS)
    }

    private fun keep(id: Int, data: ByteArray, w: Int, hgt: Int, info: Camera.CameraInfo) {
        val out = ByteArrayOutputStream(200_000)
        YuvImage(data, ImageFormat.NV21, w, hgt, null).compressToJpeg(Rect(0, 0, w, hgt), 85, out)
        val text = Base64.encodeToString(out.toByteArray(), Base64.NO_WRAP)
        val turn = degrees(info.facing == Camera.CameraInfo.CAMERA_FACING_FRONT, info.orientation, screenTurn())
        synchronized(lock) {
            if (id != session) return
            frameNo += 1
            frame = "$frameNo:$turn:$text"
        }
    }

    private fun screenTurn(): Int = when ((ctx.getSystemService(Context.WINDOW_SERVICE) as WindowManager).defaultDisplay.rotation) {
        Surface.ROTATION_90 -> 90; Surface.ROTATION_180 -> 180; Surface.ROTATION_270 -> 270; else -> 0
    }

    private fun pick(front: Boolean): Int {
        val want = if (front) Camera.CameraInfo.CAMERA_FACING_FRONT else Camera.CameraInfo.CAMERA_FACING_BACK
        val info = Camera.CameraInfo()
        return (0 until Camera.getNumberOfCameras()).firstOrNull {
            try { Camera.getCameraInfo(it, info); info.facing == want } catch (_: Throwable) { false }
        } ?: 0
    }

    private fun stop() {
        val c = camera; camera = null; openFor = 0
        try { c?.setPreviewCallbackWithBuffer(null); c?.stopPreview() } catch (_: Throwable) { }
        try { c?.release() } catch (_: Throwable) { }
        try { texture?.release() } catch (_: Throwable) { }
        texture = null
    }

    companion object {
        private const val TAG = "AresPageCamera"
        private const val IDLE_MS = 5000L
        private const val FRAME_MS = 150L

        /** Clockwise turn that puts the camera's picture upright (not mirrored) for the way the tablet is held. */
        fun degrees(front: Boolean, sensor: Int, screen: Int): Int =
            if (front) (sensor + screen) % 360 else (sensor - screen + 360) % 360
    }
}
