package com.arespos.pos

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/** After a reboot or an app update: start ARES POS again (unless "Start with the tablet" is off). */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(ctx: Context, intent: Intent) {
        val prefs = Prefs(ctx)
        if (prefs.mode != null && prefs.autostart) {
            // The screen is gone too after a reboot or an update: the service brings it back (directly on
            // Android 9 and older, with the "tap to reopen" notice on 10+; as the home screen it comes back anyway).
            prefs.relaunch = true
            PosService.start(ctx)
        }
    }
}
