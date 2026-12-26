package com.arespos.pos

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.hardware.usb.UsbDevice
import android.hardware.usb.UsbDeviceConnection
import android.hardware.usb.UsbManager
import android.os.Build
import android.util.Log
import java.io.ByteArrayOutputStream
import kotlin.concurrent.thread

/**
 * Barcode scanners in serial (virtual COM) mode, which is how the Elo PayPoint's built-in Honeywell N3680 comes
 * from the factory. The app reads the scans over USB and types them into the POS page exactly as a keyboard-mode
 * scanner would (badge.js, the ID-check box and order barcodes read them unchanged). A scanner already in keyboard
 * mode needs nothing from here: Android delivers its keys to the page.
 *
 * Honeywell serial commands: SYN M CR <menu command> '.' sets a setting until the next power cycle;
 * TRGMOD0 = trigger button, TRGMOD3 = presentation (always on). The scanner answers with ACK (0x06).
 */
object Scanner {
    private const val TAG = "AresScanner"
    private val lock = Any()
    @Volatile private var ctx: Context? = null
    @Volatile private var reader: Reader? = null
    @Volatile private var receiverOn = false
    @Volatile var status: String = "No serial barcode scanner found on this tablet"
        private set
    @Volatile var lastScan: String = ""
        private set

    /** Find a serial scanner and start reading it; watch for USB attach/detach to do it again. Safe to repeat. */
    fun start(c: Context) {
        val app = c.applicationContext
        ctx = app
        listen(app)
        thread(name = "ares-scanner-start", isDaemon = true) { safeConnect(app) }
    }

    fun refresh() { ctx?.let { c -> thread(name = "ares-scanner-start", isDaemon = true) { safeConnect(c) } } }

    /** The scanner is a convenience: a USB surprise (device gone mid-call, a driver quirk) must never end the app. */
    private fun safeConnect(app: Context) {
        try { connect(app) } catch (e: Throwable) { Log.w(TAG, "scanner: $e"); status = "Scanner: ${e.message ?: e}" }
    }

    /** Called when the manager flips "scanner always on" in the app's settings. */
    fun applyMode(c: Context) {
        val r = reader ?: return
        r.sendMode(Prefs(c).scannerAlwaysOn)
    }

    @Synchronized
    private fun listen(app: Context) {
        if (receiverOn) return
        val f = IntentFilter().apply {
            addAction(UsbManager.ACTION_USB_DEVICE_ATTACHED)
            addAction(UsbManager.ACTION_USB_DEVICE_DETACHED)
        }
        val r = object : BroadcastReceiver() {
            override fun onReceive(c: Context, i: Intent) {
                Log.i(TAG, "USB ${i.action}")
                thread(name = "ares-usb-change", isDaemon = true) {
                    try { Thread.sleep(1500) } catch (_: InterruptedException) { }   // let Android finish enumerating
                    safeConnect(c.applicationContext)
                    try { Printers.serve(c.applicationContext) } catch (_: Throwable) { }
                }
            }
        }
        if (Build.VERSION.SDK_INT >= 33) app.registerReceiver(r, f, Context.RECEIVER_EXPORTED) else app.registerReceiver(r, f)
        receiverOn = true
    }

    private fun connect(app: Context) {
        synchronized(lock) {
            val current = reader
            val devices = UsbHost.devices(app)
            val serial = devices.firstOrNull { UsbHost.isSerialScanner(it) }
            val keyboard = devices.firstOrNull { UsbHost.isKeyboardScanner(it) }
            if (current != null) {
                if (current.alive && serial != null && current.device.deviceName == serial.deviceName) return
                current.stop()
                reader = null
            }
            if (serial == null) {
                status = if (keyboard != null) "${UsbHost.label(keyboard)}: keyboard mode (types into the screen by itself)"
                else "No barcode scanner found on this tablet"
                return
            }
            if (!UsbHost.ensurePermission(app, serial, 30_000)) {
                status = "${UsbHost.label(serial)}: waiting for USB permission (tap OK on the tablet, tick \"Use by default\")"
                return
            }
            val cdc = UsbHost.cdcData(serial) ?: run { status = "${UsbHost.label(serial)}: no serial channel"; return }
            val conn = UsbHost.open(app, serial) ?: run { status = "${UsbHost.label(serial)}: could not open"; return }
            val r = Reader(app, serial, conn, cdc)
            if (!r.open()) { status = "${UsbHost.label(serial)}: could not start reading"; conn.close(); return }
            reader = r
            status = "${UsbHost.label(serial)}: connected (serial mode, read by the app)"
            r.sendMode(Prefs(app).scannerAlwaysOn)
            r.start()
        }
    }

    private class Reader(val app: Context, val device: UsbDevice, val conn: UsbDeviceConnection, val cdc: UsbHost.Cdc) {
        @Volatile var alive = false

        fun open(): Boolean {
            cdc.control?.let { if (!conn.claimInterface(it, true)) Log.w(TAG, "control interface busy") }
            if (!conn.claimInterface(cdc.data, true)) return false
            // CDC-ACM: 115200 8N1, then raise DTR and RTS so the device starts sending
            val lineCoding = byteArrayOf(0x00, 0xc2.toByte(), 0x01, 0x00, 0, 0, 8)
            val ci = cdc.control?.id ?: cdc.data.id
            conn.controlTransfer(0x21, 0x20, 0, ci, lineCoding, lineCoding.size, 1000)
            conn.controlTransfer(0x21, 0x22, 0x03, ci, null, 0, 1000)
            return true
        }

        fun sendMode(alwaysOn: Boolean) {
            val out = cdc.output ?: return
            val cmd = (if (alwaysOn) "\u0016M\rTRGMOD3." else "\u0016M\rTRGMOD0.").toByteArray(Charsets.US_ASCII)
            try { conn.bulkTransfer(out, cmd, cmd.size, 1000) } catch (e: Throwable) { Log.w(TAG, "mode: $e") }
        }

        fun start() {
            alive = true
            thread(name = "ares-scanner", isDaemon = true) {
                val buf = ByteArray(maxOf(64, cdc.input.maxPacketSize))
                val frame = ByteArrayOutputStream()
                var lastByteAt = 0L
                var misses = 0
                while (alive) {
                    val n = try { conn.bulkTransfer(cdc.input, buf, buf.size, 150) } catch (_: Throwable) { -2 }
                    val now = System.currentTimeMillis()
                    if (n > 0) {
                        frame.write(buf, 0, n)
                        lastByteAt = now
                        misses = 0
                        if (frame.size() > 8192) emit(frame)
                    } else {
                        if (n == -2) break
                        if (frame.size() > 0 && now - lastByteAt > 80) emit(frame)
                        if (++misses >= 200) {                   // ~30 s quiet: is the scanner still there?
                            misses = 0
                            if (!stillThere()) break
                        }
                    }
                }
                alive = false
                try { conn.releaseInterface(cdc.data) } catch (_: Throwable) { }
                try { conn.close() } catch (_: Throwable) { }
                status = "${UsbHost.label(device)}: disconnected"
                Log.i(TAG, "scanner reader ended")
            }
        }

        private fun stillThere() = UsbHost.devices(app).any { it.deviceName == device.deviceName }

        private fun emit(frame: ByteArrayOutputStream) {
            val raw = frame.toByteArray()
            frame.reset()
            if (raw.any { it.toInt() == 0x06 || it.toInt() == 0x15 || it.toInt() == 0x05 }) return    // the scanner answering a command
            val text = String(raw, Charsets.ISO_8859_1).trimEnd('\r', '\n', '\u0000')
            if (text.isEmpty()) return
            lastScan = text
            HardwareBridge.scan(text)
        }

        fun stop() {
            alive = false
        }
    }
}
