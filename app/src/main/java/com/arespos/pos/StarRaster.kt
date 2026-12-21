package com.arespos.pos

import java.io.ByteArrayOutputStream

/**
 * Star raster mode (TSP100 / TSP100III "futurePRNT" printers, such as the one built into the Elo PayPoint Plus):
 * the printer takes a picture one dot row at a time and cuts at the end. Commands from Star's "Graphic Mode
 * Command Specifications": ESC * r A enter, ESC * r P page length, ESC * r E end-of-job cut, ESC * r D drawer,
 * b n1 n2 data = one dot row, ESC * r B quit (prints and cuts). Numbers are sent as decimal text ended by NUL.
 */
object StarRaster {
    private const val ESC = 0x1b
    const val DOTS = 576            // 72 mm print width at 203 dpi
    private const val ROW_BYTES = DOTS / 8

    /** The bytes for one ESC/POS job rendered by [EscPosRender]. */
    fun encode(job: EscPosRender.Job): ByteArray {
        val out = ByteArrayOutputStream()
        fun w(vararg b: Int) { for (x in b) out.write(x and 0xff) }
        fun cmd(letter: Char, value: String) {
            w(ESC, '*'.code, 'r'.code, letter.code)
            for (ch in value) w(ch.code)
            w(0)
        }
        w(ESC, '*'.code, 'r'.code, 'A'.code)        // raster mode (also resets its settings)
        cmd('P', "0")                                // continuous paper
        cmd('Q', "1")                                // normal quality
        cmd('E', if (job.cut) "13" else "1")         // end of job: feed and partial cut, or feed only
        if (job.drawer != 0) cmd('D', job.drawer.coerceIn(1, 2).toString())   // before any picture data
        job.bitmap?.let { bmp ->
            for (row in EscPosRender.packRows(bmp, ROW_BYTES)) {
                var k = row.size
                while (k > 0 && row[k - 1].toInt() == 0) k--
                if (k == 0) w('b'.code, 1, 0, 0) else { w('b'.code, k and 0xff, k shr 8); out.write(row, 0, k) }
            }
        }
        w(ESC, '*'.code, 'r'.code, 'B'.code)        // quit: print, feed, cut
        if (job.drawer != 0 && job.bitmap == null) {
            // kick-only job: the line-mode pulse as well, for firmware that ignores ESC * r D
            w(ESC, 0x07, 20, 20)                     // 200 ms on, 200 ms delay
            w(if (job.drawer == 2) 0x1a else 0x07)
        }
        return out.toByteArray()
    }
}
