package com.arespos.pos

import android.content.Context
import android.hardware.usb.UsbDevice
import android.util.Log
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.net.SocketTimeoutException
import kotlin.concurrent.thread

/**
 * Printers only this tablet can reach: the Elo PayPoint's built-in Star TSP100III and USB printers plugged into
 * the tablet. The POS keeps them as "USB / Windows" printers whose name is the USB device's name; Python sends
 * ESC/POS bytes here (HardwareBridge.printRaw). Star printers get the bytes drawn into a picture and sent as Star
 * raster; others take ESC/POS as is. The drawer pulse (ESC p) travels inside the same bytes.
 *
 * Every local printer is also served on TCP port 9100 (+1 per extra printer), so the main tablet, a Windows main
 * computer or another register can use a register's built-in printer as an ordinary network printer.
 */
object Printers {
    private const val TAG = "AresPrinters"
    const val PORT = 9100
    private val lock = Any()
    @Volatile private var servers: List<RawServer> = emptyList()

    class Local(val device: UsbDevice, val name: String, val star: Boolean)

    /** The printers found right now, in a stable order with unique names. */
    fun list(ctx: Context): List<Local> {
        val found = UsbHost.devices(ctx).filter { UsbHost.isPrinter(it) }
        val names = HashMap<String, Int>()
        return found.map { d ->
            var name = UsbHost.label(d)
            val k = (names[name] ?: 0) + 1
            names[name] = k
            if (k > 1) name += " #$k"
            Local(d, name, UsbHost.isStar(d))
        }
    }

    fun listJson(ctx: Context): String {
        val arr = JSONArray()
        list(ctx).forEachIndexed { i, p ->
            arr.put(JSONObject().put("name", p.name).put("port", "USB")
                .put("driver", if (p.star) "Star raster" else "ESC/POS")
                .put("tcp_port", PORT + i))
        }
        return arr.toString()
    }

    fun find(ctx: Context, name: String): Local? {
        val all = list(ctx)
        return all.firstOrNull { it.name == name }
            ?: all.firstOrNull { it.name.equals(name, ignoreCase = true) }
            ?: all.firstOrNull { name.isBlank() || name.contains("built-in", true) || name.contains("this tablet", true) }
    }

    /** Send one ESC/POS job. `cols` is the POS paper width in characters. Returns "" or a message for staff. */
    fun print(ctx: Context, name: String, data: ByteArray, cols: Int): String {
        val p = find(ctx, name)
            ?: return if (list(ctx).isEmpty()) "No printer is plugged into this tablet (USB). Check the printer's cable and power, or use a network printer."
            else "The printer '$name' is not plugged into this tablet any more. Admin → Hardware → USB printers shows what is."
        return print(ctx, p, data, cols)
    }

    fun print(ctx: Context, p: Local, data: ByteArray, cols: Int): String = synchronized(lock) {
        if (!UsbHost.ensurePermission(ctx, p.device, 25_000))
            return "Android asked for permission to use '${p.name}'. Tap OK on the tablet (tick \"Use by default\") and print again."
        val bytes = if (p.star) {
            try {
                StarRaster.encode(EscPosRender.render(data, if (cols > 0) cols else 48, StarRaster.DOTS))
            } catch (e: Throwable) {
                Log.e(TAG, "could not draw the ticket", e)
                return "This tablet could not draw the ticket for '${p.name}': ${e.message}"
            }
        } else data
        val target = UsbHost.bulkOut(p.device) ?: return "'${p.name}' does not take print data over USB."
        val conn = UsbHost.open(ctx, p.device) ?: return "The tablet could not open '${p.name}' (unplug it and plug it back in)."
        try {
            val err = UsbHost.writeBulk(conn, target.first, target.second, bytes)
            return if (err.isEmpty()) "" else "'${p.name}': $err"
        } finally {
            try { conn.close() } catch (_: Throwable) { }
        }
    }

    // ------------------------------------------------------------------ port 9100: a local printer for the LAN
    /** Start (or refresh) the raw TCP listeners, one per local printer. Safe to call again. */
    fun serve(ctx: Context) {
        val app = ctx.applicationContext
        val n = list(app).size
        synchronized(lock) {
            if (servers.size == n && servers.all { it.alive }) return
            servers.forEach { it.stop() }
            servers = (0 until n).map { RawServer(app, PORT + it, it).also { s -> s.start() } }
        }
    }

    fun stopServing() = synchronized(lock) { servers.forEach { it.stop() }; servers = emptyList() }

    /** This tablet's LAN address, for the settings screen ("add as a network printer at ..."). */
    fun lanAddress(): String? = try {
        java.net.NetworkInterface.getNetworkInterfaces().toList().asSequence()
            .filter { it.isUp && !it.isLoopback }
            .flatMap { it.inetAddresses.toList().asSequence() }
            .filterIsInstance<java.net.Inet4Address>()
            .map { it.hostAddress ?: "" }.firstOrNull { it.isNotBlank() }
    } catch (_: Throwable) { null }

    private class RawServer(val ctx: Context, val port: Int, val index: Int) {
        @Volatile var alive = false
        @Volatile private var sock: ServerSocket? = null
        private var worker: Thread? = null

        fun start() {
            alive = true
            worker = thread(name = "ares-print-$port", isDaemon = true) {
                while (alive) {
                    try {
                        ServerSocket(port, 8, null as InetAddress?).use { ss ->
                            sock = ss
                            ss.soTimeout = 0
                            Log.i(TAG, "local printer $index served on port $port")
                            while (alive) {
                                val c = ss.accept()
                                thread(name = "ares-print-job", isDaemon = true) {
                                    try { handle(c) } catch (e: Throwable) { Log.w(TAG, "port $port job: $e") }
                                }
                            }
                        }
                    } catch (e: Throwable) {
                        if (alive) { Log.w(TAG, "port $port: $e; again in 15 s"); try { Thread.sleep(15_000) } catch (_: InterruptedException) { } }
                    }
                }
            }
        }

        private fun handle(c: Socket) {
            c.use { s ->
                s.soTimeout = 3000
                val buf = ByteArrayOutputStream()
                val tmp = ByteArray(8192)
                try {
                    val inp = s.getInputStream()
                    while (true) {
                        val n = inp.read(tmp)
                        if (n < 0) break
                        buf.write(tmp, 0, n)
                        if (buf.size() > 4 shl 20) break
                    }
                } catch (_: SocketTimeoutException) {
                    // a sender that holds the connection open after the job (some drivers do): print what came
                } catch (e: Throwable) {
                    // a register that dropped off Wi-Fi mid-job, a port scanner, a reset: never the app's end
                    Log.w(TAG, "port $port: connection ended early ($e); printing what came")
                }
                if (buf.size() == 0) return                 // the POS's "is it online?" check connects and leaves
                try {
                    val printers = list(ctx)
                    val p = printers.getOrNull(index) ?: return
                    val err = print(ctx, p, buf.toByteArray(), 48)
                    if (err.isNotEmpty()) Log.w(TAG, "port $port job failed: $err")
                } catch (e: Throwable) {
                    Log.w(TAG, "port $port job failed: $e")
                }
            }
        }

        fun stop() {
            alive = false
            try { sock?.close() } catch (_: Throwable) { }
        }
    }
}
