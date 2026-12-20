# Python (android_platform/bridge.py) calls these by name through Chaquopy.
-keep class com.arespos.pos.HardwareBridge { public *; }
# The page calls these through window.AresAndroid.
-keepclassmembers class com.arespos.pos.MainActivity$JsBridge {
    @android.webkit.JavascriptInterface <methods>;
}
