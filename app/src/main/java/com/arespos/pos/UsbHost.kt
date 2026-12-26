package com.arespos.pos

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.hardware.usb.UsbConstants
import android.hardware.usb.UsbDevice
import android.hardware.usb.UsbDeviceConnection
import android.hardware.usb.UsbEndpoint
import android.hardware.usb.UsbInterface
import android.hardware.usb.UsbManager
import android.os.Build
import android.util.Log
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * The tablet's USB devices: the printer and scanner built into an Elo PayPoint (they sit on an internal USB hub and
 * look like any plugged-in USB device), and whatever is plugged into the tablet's USB ports. Android 7.0+ host API
 * only; nothing here needs a newer Android. Permission: Android asks once per device ("Use by default" keeps it).
 */
object UsbHost {
    private const val TAG = "AresUsb"
    private const val ACTION_PERMISSION = "com.arespos.pos.USB_PERMISSION"

    /** Vendor ids of receipt-printer makers whose printers don't always declare the USB printer class. */
    private val PRINTER_VENDORS = setOf(
        0x0519,   // Star Micronics (Elo PayPoint built-in TSP100III)
        0x04b8,   // Epson
        0x1504,   // Bixolon
        0x1d90, 0x2730,   // Citizen
        0x0dd4,   // Custom
        0x0fe6, 0x6868, 0x28e9, 0x0416, 0x4b43,   // Xprinter / Rongta / generic 58-80 mm printers
        0x1fc9,   // NXP-based generic printers
        0x154f,   // Wincor Nixdorf
        0x0922,   // Dymo
    )

    /** Vendor ids of barcode scanner makers (serial / virtual COM mode; keyboard mode needs nothing from us). */
    private val SCANNER_VENDORS = setOf(
        0x0c2e,   // Honeywell (Elo PayPoint built-in N3680)
        0x05e0,   // Zebra / Symbol
        0x05f9,   // Datalogic
        0x1eab,   // Newland
        0x0536,   // Hand Held Products (Honeywell)
        0x1a86, 0x2dd6,   // generic serial scanners
    )

    private val waiting = ConcurrentHashMap<String, CountDownLatch>()
    private val granted = ConcurrentHashMap<String, Boolean>()
    @Volatile private var receiverOn = false

    fun manager(ctx: Context): UsbManager? =
        try { ctx.getSystemService(Context.USB_SERVICE) as? UsbManager } catch (_: Throwable) { null }

    fun devices(ctx: Context): List<UsbDevice> = try {
        manager(ctx)?.deviceList?.values?.sortedBy { it.deviceName } ?: emptyList()
    } catch (e: Throwable) { Log.w(TAG, "no USB host: $e"); emptyList() }

    fun isPrinter(d: UsbDevice): Boolean {
        if (d.deviceClass == UsbConstants.USB_CLASS_PRINTER) return true
        for (i in 0 until d.interfaceCount) if (d.getInterface(i).interfaceClass == UsbConstants.USB_CLASS_PRINTER) return true
        return d.vendorId in PRINTER_VENDORS && bulkOut(d) != null
    }

    fun isStar(d: UsbDevice) = d.vendorId == 0x0519

    /** A scanner in serial (virtual COM) mode: a CDC data interface from a scanner maker. */
    fun isSerialScanner(d: UsbDevice): Boolean =
        d.vendorId in SCANNER_VENDORS && cdcData(d) != null

    /** A scanner in keyboard (HID) mode: Android types its scans into the page by itself. */
    fun isKeyboardScanner(d: UsbDevice): Boolean {
        if (d.vendorId !in SCANNER_VENDORS) return false
        for (i in 0 until d.interfaceCount) if (d.getInterface(i).interfaceClass == UsbConstants.USB_CLASS_HID) return true
        return false
    }

    /** A readable, stable name: "Star TSP143IIIU" / "Honeywell N3680" / "USB printer 0416:5011". */
    fun label(d: UsbDevice): String {
        val maker = safe { d.manufacturerName }?.trim().orEmpty()
        val product = safe { d.productName }?.trim().orEmpty()
        val name = listOf(maker, product).filter { it.isNotBlank() }.joinToString(" ")
            .replace(Regex("\\s+"), " ")
        return if (name.isNotBlank()) name else "USB device %04x:%04x".format(d.vendorId, d.productId)
    }

    private fun <T> safe(f: () -> T?): T? = try { f() } catch (_: Throwable) { null }

    /** First bulk OUT endpoint and its interface (printers). */
    fun bulkOut(d: UsbDevice): Pair<UsbInterface, UsbEndpoint>? {
        for (i in 0 until d.interfaceCount) {
            val itf = d.getInterface(i)
            if (itf.interfaceClass == UsbConstants.USB_CLASS_HID || itf.interfaceClass == UsbConstants.USB_CLASS_CDC_DATA) continue
            for (e in 0 until itf.endpointCount) {
                val ep = itf.getEndpoint(e)
                if (ep.type == UsbConstants.USB_ENDPOINT_XFER_BULK && ep.direction == UsbConstants.USB_DIR_OUT) return itf to ep
            }
        }
        return null
    }

    /** The CDC-ACM data interface (bulk IN + OUT) of a serial device, with its control interface. */
    class Cdc(val control: UsbInterface?, val data: UsbInterface, val input: UsbEndpoint, val output: UsbEndpoint?)

    fun cdcData(d: UsbDevice): Cdc? {
        var control: UsbInterface? = null
        for (i in 0 until d.interfaceCount) {
            val itf = d.getInterface(i)
            if (itf.interfaceClass == UsbConstants.USB_CLASS_COMM) control = itf
        }
        for (i in 0 until d.interfaceCount) {
            val itf = d.getInterface(i)
            if (itf.interfaceClass != UsbConstants.USB_CLASS_CDC_DATA && itf.interfaceClass != UsbConstants.USB_CLASS_VENDOR_SPEC) continue
            var inp: UsbEndpoint? = null
            var out: UsbEndpoint? = null
            for (e in 0 until itf.endpointCount) {
                val ep = itf.getEndpoint(e)
                if (ep.type != UsbConstants.USB_ENDPOINT_XFER_BULK) continue
                if (ep.direction == UsbConstants.USB_DIR_IN) inp = inp ?: ep else out = out ?: ep
            }
            if (inp != null) return Cdc(control, itf, inp, out)
        }
        return null
    }

    /** True when the app may open the device; asks Android (a box on the tablet's screen) and waits up to
     *  `waitMs` for the answer when it may not. Never throws. */
    fun ensurePermission(ctx: Context, d: UsbDevice, waitMs: Long = 0): Boolean {
        val um = manager(ctx) ?: return false
        if (safe { um.hasPermission(d) } == true) return true
        val key = d.deviceName
        if (granted[key] == false && waitMs == 0L) return false
        listen(ctx)
        val latch = waiting.getOrPut(key) { CountDownLatch(1) }
        try {
            val flags = if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0
            val pi = PendingIntent.getBroadcast(ctx, 0, Intent(ACTION_PERMISSION).setPackage(ctx.packageName), flags)
            um.requestPermission(d, pi)
        } catch (e: Throwable) {
            Log.w(TAG, "USB permission request failed: $e")
            return false
        }
        if (waitMs > 0) {
            try { latch.await(waitMs, TimeUnit.MILLISECONDS) } catch (_: InterruptedException) { }
        }
        return safe { um.hasPermission(d) } == true
    }

    @Synchronized
    private fun listen(ctx: Context) {
        if (receiverOn) return
        val r = object : BroadcastReceiver() {
            override fun onReceive(c: Context, i: Intent) {
                val d: UsbDevice? = @Suppress("DEPRECATION") i.getParcelableExtra(UsbManager.EXTRA_DEVICE)
                val ok = i.getBooleanExtra(UsbManager.EXTRA_PERMISSION_GRANTED, false)
                val key = d?.deviceName ?: return
                granted[key] = ok
                if (!ok) Log.w(TAG, "USB permission refused for ${label(d)}")
                waiting.remove(key)?.countDown()
            }
        }
        val app = ctx.applicationContext
        if (Build.VERSION.SDK_INT >= 33) app.registerReceiver(r, IntentFilter(ACTION_PERMISSION), Context.RECEIVER_NOT_EXPORTED)
        else app.registerReceiver(r, IntentFilter(ACTION_PERMISSION))
        receiverOn = true
    }

    /** Open a device that has permission. The caller closes the connection. */
    fun open(ctx: Context, d: UsbDevice): UsbDeviceConnection? = try { manager(ctx)?.openDevice(d) } catch (_: Throwable) { null }

    /** Write `data` to the printer's bulk OUT endpoint in pieces. Returns "" or a message for staff. */
    fun writeBulk(conn: UsbDeviceConnection, itf: UsbInterface, ep: UsbEndpoint, data: ByteArray, timeoutMs: Int = 10_000): String {
        if (!conn.claimInterface(itf, true)) return "the tablet could not take over the printer's USB connection"
        try {
            var at = 0
            var empty = 0
            val chunk = 4096
            val deadline = android.os.SystemClock.elapsedRealtime() + 90_000       // a whole ticket, however long
            while (at < data.size) {
                val n = minOf(chunk, data.size - at)
                val sent = conn.bulkTransfer(ep, data.copyOfRange(at, at + n), n, timeoutMs)
                if (sent < 0) return "the printer stopped taking data (is it out of paper, or its cover open?)"
                if (sent == 0) {                                         // some stacks answer 0 instead of -1
                    if (++empty >= 20) return "the printer is not taking data (is it out of paper, or its cover open?)"
                } else empty = 0
                if (android.os.SystemClock.elapsedRealtime() > deadline) return "the printer is too slow; the ticket was not finished"
                at += sent
            }
            return ""
        } finally {
            try { conn.releaseInterface(itf) } catch (_: Throwable) { }
        }
    }

    /** What a USB device is, for the app's settings screen. */
    fun describe(d: UsbDevice): String = when {
        isPrinter(d) -> "printer" + if (isStar(d)) " (Star, raster)" else " (ESC/POS)"
        isSerialScanner(d) -> "barcode scanner (serial mode: read by the app)"
        isKeyboardScanner(d) -> "barcode scanner (keyboard mode: types into the screen)"
        else -> "other"
    }
}
