package com.arespos.pos

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/** After a reboot or an app update: start ARES POS again (unless "Start with the tablet" is off). */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(ctx: Context, intent: Intent) {
        val prefs = Prefs(ctx)
        if (prefs.mode != null && prefs.autostart) PosService.start(ctx)
    }
}
