# ARES POS for Android: standing rules

- **One APK for old and new tablets.** It must install and run on Android 7.1 / 8 units (Elo PayPoint for Android,
  stock WebView Chromium 52-58) and on current Lenovo Idea Tabs. minSdk stays 24. Nothing may depend on a newer
  Android or a newer WebView: every new feature gets an older-Android path or a graceful "not on this tablet".
- The import step's page rewrite for Chromium 60+ and the polyfills stay in. Keep Python 3.11 and 32-bit ARM
  until every target tablet is confirmed 64-bit.
- Never edit the Windows `pos/` code. Android changes go through `tools/import_release.py` and `android_platform/`.
- No cloud of our own. Tablets activate with the installer password, like Windows: the release's sealed
  `installer_key.py` ships in the app (moe, 2026-12-24, "installer password only, like every other software we
  made"; before that only signed activation codes worked, still available with `--activation-codes`). The
  unsealed private key never ships.
