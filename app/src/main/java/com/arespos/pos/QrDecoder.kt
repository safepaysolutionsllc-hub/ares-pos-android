package com.arespos.pos

import com.google.zxing.BarcodeFormat
import com.google.zxing.BinaryBitmap
import com.google.zxing.DecodeHintType
import com.google.zxing.LuminanceSource
import com.google.zxing.MultiFormatReader
import com.google.zxing.NotFoundException
import com.google.zxing.PlanarYUVLuminanceSource
import com.google.zxing.common.HybridBinarizer

/** Reads a QR code (or a Code 128 barcode) in one camera frame. No Android classes, so it can be tested on a PC. */
class QrDecoder {
    private val reader = MultiFormatReader().apply {
        setHints(mapOf(
            DecodeHintType.POSSIBLE_FORMATS to listOf(BarcodeFormat.QR_CODE, BarcodeFormat.CODE_128),
            DecodeHintType.TRY_HARDER to true,
        ))
    }

    /** `yuv` is an NV21 frame: its first width*height bytes are the grey picture, which is all a code needs. */
    fun decode(yuv: ByteArray, width: Int, height: Int): String? {
        if (width <= 0 || height <= 0 || yuv.size < width * height) return null
        val src = PlanarYUVLuminanceSource(yuv, width, height, 0, 0, width, height, false)
        return read(src) ?: read(src.invert())             // light code on a dark card
    }

    private fun read(src: LuminanceSource): String? = try {
        reader.decodeWithState(BinaryBitmap(HybridBinarizer(src))).text?.takeIf { it.isNotBlank() }
    } catch (_: NotFoundException) { null } finally { reader.reset() }
}
