package com.arespos.pos

import android.app.Application
import android.app.NotificationChannel
import android.app.NotificationManager
import android.os.Build
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform

class AresApp : Application() {
    override fun onCreate() {
        super.onCreate()
        if (!Python.isStarted()) Python.start(AndroidPlatform(this))
        if (Build.VERSION.SDK_INT >= 26) {
            val nm = getSystemService(NotificationManager::class.java)
            nm.createNotificationChannel(
                NotificationChannel(CHANNEL, "ARES POS running", NotificationManager.IMPORTANCE_LOW).apply {
                    description = "Shown while ARES POS runs on this tablet"
                    setShowBadge(false)
                }
            )
        }
    }

    companion object {
        const val CHANNEL = "pos"
    }
}
