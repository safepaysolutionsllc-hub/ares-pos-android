package com.arespos.pos

import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Typeface
import com.google.zxing.BarcodeFormat
import com.google.zxing.EncodeHintType
import com.google.zxing.MultiFormatWriter
import com.google.zxing.common.BitMatrix
import com.google.zxing.qrcode.decoder.ErrorCorrectionLevel
import java.io.ByteArrayOutputStream
import java.nio.charset.Charset

/**
 * Turns the ESC/POS bytes the POS builds (pos/printing.py: text sizes, bold, alignment, feeds, logo, QR, Code 39,
 * cut, drawer pulse) into a 1-bit picture, for printers that only take pictures. The Elo PayPoint's built-in
 * Star TSP100III is one: it understands Star raster commands, not ESC/POS text. Pure drawing, no Android API
 * newer than 7.0.
 */
object EscPosRender {

    class Job(val bitmap: Bitmap?, val cut: Boolean, val drawer: Int, val beep: Boolean) {
        val empty get() = bitmap == null
    }

    private class Seg(val text: String, val bold: Boolean, val w: Int, val h: Int)
    private sealed class Op {
        class Line(val segs: List<Seg>, val align: Int) : Op()
        class Blank(val px: Int) : Op()
        class Pic(val bmp: Bitmap, val align: Int) : Op()
    }

    private val CP858: Charset = listOf("IBM00858", "IBM850", "ISO-8859-1").firstNotNullOf {
        try { Charset.forName(it) } catch (_: Throwable) { null }
    }

    /** `cols` = the POS printer's paper width in characters (48 for 80 mm, 32 for 58 mm). */
    fun render(data: ByteArray, cols: Int, dotsWide: Int = 576): Job {
        val ops = parse(data, cols.coerceIn(16, 96), dotsWide)
        val cw = dotsWide / cols.coerceIn(16, 96)
        val lineH = cw * 2
        val paint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
            typeface = Typeface.MONOSPACE
            color = Color.BLACK
            textSize = 100f
        }
        val base = 100f * cw / paint.measureText("0")
        var height = 0
        for (op in ops.ops) height += when (op) {
            is Op.Line -> lineH * (op.segs.maxOfOrNull { it.h } ?: 1)
            is Op.Blank -> op.px
            is Op.Pic -> op.bmp.height + 4
        }
        if (height == 0) return Job(null, ops.cut, ops.drawer, ops.beep)
        val bmp = Bitmap.createBitmap(dotsWide, height, Bitmap.Config.ARGB_8888)
        val c = Canvas(bmp)
        c.drawColor(Color.WHITE)
        var y = 0
        for (op in ops.ops) when (op) {
            is Op.Blank -> y += op.px
            is Op.Pic -> {
                val x = when (op.align) { 1 -> (dotsWide - op.bmp.width) / 2; 2 -> dotsWide - op.bmp.width; else -> 0 }
                c.drawBitmap(op.bmp, x.coerceAtLeast(0).toFloat(), (y + 2).toFloat(), null)
                y += op.bmp.height + 4
            }
            is Op.Line -> {
                val hMul = op.segs.maxOfOrNull { it.h } ?: 1
                val total = op.segs.sumOf { it.text.length * cw * it.w }
                var x = when (op.align) { 1 -> (dotsWide - total) / 2; 2 -> dotsWide - total; else -> 0 }.coerceAtLeast(0)
                val bottom = y + lineH * hMul
                for (s in op.segs) {
                    paint.textSize = base * s.h
                    paint.textScaleX = s.w.toFloat() / s.h
                    paint.isFakeBoldText = s.bold
                    val fm = paint.fontMetrics
                    // sit on the bottom of the cell, leaving the font's own descent room
                    val baseline = bottom - (lineH * s.h - (fm.descent - fm.ascent)) / 2f - fm.descent
                    c.drawText(s.text, x.toFloat(), baseline, paint)
                    x += s.text.length * cw * s.w
                }
                y = bottom
            }
        }
        return Job(bmp, ops.cut, ops.drawer, ops.beep)
    }

    private class Parsed(val ops: List<Op>, val cut: Boolean, val drawer: Int, val beep: Boolean)

    private fun parse(d: ByteArray, cols: Int, dotsWide: Int): Parsed {
        val ops = ArrayList<Op>()
        var cut = false
        var drawer = 0
        var beep = false
        var align = 0
        var bold = false
        var wMul = 1
        var hMul = 1
        var bcHeight = 60
        var bcWidth = 2
        var qrSize = 6
        var qrData = ByteArray(0)
        val segs = ArrayList<Seg>()
        val text = ByteArrayOutputStream()
        val cw = dotsWide / cols
        val lineH = cw * 2

        fun flushText() {
            if (text.size() == 0) return
            segs += Seg(String(text.toByteArray(), CP858), bold, wMul, hMul)
            text.reset()
        }
        fun endLine() {
            flushText()
            if (segs.isEmpty()) ops += Op.Blank(lineH * hMul) else ops += Op.Line(ArrayList(segs), align)
            segs.clear()
        }
        fun picture(b: Bitmap?) {
            flushText()
            if (segs.isNotEmpty()) endLine()
            if (b != null) ops += Op.Pic(b, align)
        }

        var i = 0
        val n = d.size
        fun b(k: Int) = if (k < n) d[k].toInt() and 0xff else 0
        while (i < n) {
            val c = b(i)
            when (c) {
                0x0a -> { endLine(); i++ }
                0x0d, 0x0c -> i++
                0x09 -> { text.write(' '.code); i++ }
                0x1b -> {
                    val cmd = b(i + 1)
                    when (cmd) {
                        '@'.code -> { flushText(); bold = false; wMul = 1; hMul = 1; align = 0; i += 2 }
                        'a'.code -> { align = b(i + 2).let { if (it in 48..50) it - 48 else it }.coerceIn(0, 2); i += 3 }
                        'E'.code, 'G'.code -> { flushText(); bold = b(i + 2) and 1 == 1; i += 3 }
                        '!'.code -> { flushText(); val v = b(i + 2); bold = v and 0x08 != 0; hMul = if (v and 0x10 != 0) 2 else 1; wMul = if (v and 0x20 != 0) 2 else 1; i += 3 }
                        'd'.code -> { endLine(); repeat(b(i + 2).coerceAtMost(20)) { ops += Op.Blank(lineH) }; i += 3 }
                        'J'.code -> { endLine(); ops += Op.Blank(b(i + 2)); i += 3 }
                        'p'.code -> { drawer = if (b(i + 2) and 1 == 0) 1 else 2; i += 5 }
                        'B'.code -> { beep = true; i += 4 }
                        't'.code, 'r'.code, 'M'.code, '-'.code, '{'.code, 'V'.code, 'U'.code, 'c'.code, '2'.code, '3'.code, 'R'.code, 'S'.code, 'T'.code, 'W'.code -> {
                            i += when (cmd) { '2'.code -> 2; 'c'.code -> 4; 'W'.code -> 10; else -> 3 }
                        }
                        '*'.code -> { // bit image ESC * m nL nH: skip
                            val m = b(i + 2); val k = b(i + 3) + 256 * b(i + 4)
                            i += 5 + k * (if (m >= 32) 3 else 1)
                        }
                        else -> i += 2
                    }
                }
                0x1d -> {
                    val cmd = b(i + 1)
                    when (cmd) {
                        '!'.code -> { flushText(); val v = b(i + 2); wMul = ((v shr 4) and 7) + 1; hMul = (v and 7) + 1; i += 3 }
                        'V'.code -> { val m = b(i + 2); cut = true; i += if (m == 65 || m == 66 || m == 97 || m == 98) 4 else 3; endLine() }
                        'v'.code -> {
                            val xb = b(i + 4) + 256 * b(i + 5); val h = b(i + 6) + 256 * b(i + 7)
                            val start = i + 8; val len = xb * h
                            picture(rasterBitmap(d, start, xb, h, dotsWide))
                            i = start + len
                        }
                        '('.code -> {
                            val pL = b(i + 3) + 256 * b(i + 4); val sub = b(i + 2); val fn = b(i + 6)
                            if (sub == 'k'.code && b(i + 5) == 0x31) {
                                when (fn) {
                                    0x43 -> qrSize = b(i + 7).coerceIn(2, 12)
                                    0x50 -> qrData = d.copyOfRange(minOf(i + 8, n), minOf(i + 5 + pL, n))
                                    0x51 -> picture(qr(qrData, qrSize, dotsWide))
                                }
                            }
                            i += 5 + pL
                        }
                        'h'.code -> { bcHeight = b(i + 2).coerceIn(20, 255); i += 3 }
                        'w'.code -> { bcWidth = b(i + 2).coerceIn(1, 6); i += 3 }
                        'k'.code -> {
                            val m = b(i + 2)
                            val start: Int; val end: Int
                            if (m <= 6) { start = i + 3; var e = start; while (e < n && d[e].toInt() != 0) e++; end = e; i = e + 1 }
                            else { val len = b(i + 3); start = i + 4; end = minOf(start + len, n); i = end }
                            picture(barcode(m, d.copyOfRange(start, end), bcWidth, bcHeight, dotsWide))
                        }
                        'H'.code, 'f'.code, 'B'.code, 'a'.code, 'E'.code, 'b'.code, 'r'.code, 'I'.code, 'T'.code -> i += 3
                        'L'.code, 'W'.code, 'P'.code, '$'.code, '\\'.code -> i += 4
                        '*'.code -> { val x = b(i + 2); val y = b(i + 3); i += 4 + x * y * 8 }
                        '/'.code -> i += 3
                        else -> i += 2
                    }
                }
                0x1c -> { // FS: Kanji and friends, not used by the POS
                    val cmd = b(i + 1)
                    i += when (cmd) { '.'.code, '&'.code -> 2; 'p'.code -> 4; else -> 3 }
                }
                0x10 -> i += if (b(i + 1) == 0x14) 5 else 2     // DLE DC4: real-time pulse (drawer on some printers)
                0x1e, 0x1f, 0x11, 0x12, 0x13, 0x14, 0x15, 0x16, 0x17, 0x18, 0x19, 0x1a -> i++
                else -> {
                    if (c >= 0x20 || c == 0x00) { if (c != 0) text.write(c) }
                    i++
                }
            }
        }
        flushText()
        if (segs.isNotEmpty()) endLine()
        // trailing blank lines are paper: keep at most what the cutter needs
        while (ops.size > 1 && ops.last() is Op.Blank && ops[ops.size - 2] is Op.Blank) ops.removeAt(ops.size - 1)
        return Parsed(ops, cut, drawer, beep)
    }

    /** GS v 0 data: rows of `xb` bytes, MSB first, 1 = black. */
    private fun rasterBitmap(d: ByteArray, start: Int, xb: Int, h: Int, dotsWide: Int): Bitmap? {
        if (xb <= 0 || h <= 0 || xb * 8 > 2048 || h > 4096) return null
        val w = minOf(xb * 8, dotsWide)
        val px = IntArray(w * h) { Color.WHITE }
        for (y in 0 until h) for (x in 0 until w) {
            val k = start + y * xb + x / 8
            if (k < d.size && (d[k].toInt() shr (7 - x % 8)) and 1 == 1) px[y * w + x] = Color.BLACK
        }
        return Bitmap.createBitmap(px, w, h, Bitmap.Config.ARGB_8888)
    }

    private fun qr(data: ByteArray, module: Int, dotsWide: Int): Bitmap? = try {
        val text = String(data, Charsets.ISO_8859_1)
        val hints = mapOf(EncodeHintType.MARGIN to 0, EncodeHintType.ERROR_CORRECTION to ErrorCorrectionLevel.M)
        val m = MultiFormatWriter().encode(text, BarcodeFormat.QR_CODE, 0, 0, hints)
        var scale = module
        while (scale > 1 && m.width * scale > dotsWide) scale--
        matrixBitmap(m, scale, scale)
    } catch (_: Throwable) { null }

    private fun barcode(m: Int, data: ByteArray, narrow: Int, height: Int, dotsWide: Int): Bitmap? = try {
        val fmt = when (m) {
            0, 65 -> BarcodeFormat.UPC_A
            1, 66 -> BarcodeFormat.UPC_E
            2, 67 -> BarcodeFormat.EAN_13
            3, 68 -> BarcodeFormat.EAN_8
            4, 69 -> BarcodeFormat.CODE_39
            5, 70 -> BarcodeFormat.ITF
            6, 71 -> BarcodeFormat.CODABAR
            72 -> BarcodeFormat.CODE_93
            73 -> BarcodeFormat.CODE_128
            else -> BarcodeFormat.CODE_39
        }
        var text = String(data, Charsets.ISO_8859_1)
        if (fmt == BarcodeFormat.CODE_128 && text.length > 2 && text[0] == '{') text = text.substring(2)
        val matrix = MultiFormatWriter().encode(text, fmt, 0, 1, mapOf(EncodeHintType.MARGIN to 0))
        var scale = narrow
        while (scale > 1 && matrix.width * scale > dotsWide) scale--
        matrixBitmap(matrix, scale, height)
    } catch (_: Throwable) { null }

    private fun matrixBitmap(m: BitMatrix, sx: Int, sy: Int): Bitmap {
        val w = m.width * sx
        val h = if (m.height == 1) sy else m.height * sy
        val px = IntArray(w * h) { Color.WHITE }
        for (y in 0 until h) {
            val my = if (m.height == 1) 0 else y / sy
            for (x in 0 until w) if (m[x / sx, my]) px[y * w + x] = Color.BLACK
        }
        return Bitmap.createBitmap(px, w, h, Bitmap.Config.ARGB_8888)
    }

    /** The picture as rows of packed bits (MSB first, 1 = black), `bytesPerRow` each. */
    fun packRows(bmp: Bitmap, bytesPerRow: Int): Array<ByteArray> {
        val w = minOf(bmp.width, bytesPerRow * 8)
        val row = IntArray(bmp.width)
        return Array(bmp.height) { y ->
            bmp.getPixels(row, 0, bmp.width, 0, y, bmp.width, 1)
            val out = ByteArray(bytesPerRow)
            for (x in 0 until w) {
                val p = row[x]
                val lum = (Color.red(p) * 299 + Color.green(p) * 587 + Color.blue(p) * 114) / 1000
                if (lum < 128) out[x / 8] = (out[x / 8].toInt() or (0x80 shr (x % 8))).toByte()
            }
            out
        }
    }
}
