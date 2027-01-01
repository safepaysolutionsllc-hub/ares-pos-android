# ARES POS for Android

The ARES POS restaurant release, running on Android tablets. One APK; on first start the tablet becomes one of:

| Mode | What runs on the tablet |
|---|---|
| **Main tablet** | The release's own server (`pos.server.main --lan`) in a foreground service, plus a register screen. |
| **Register** | The release's own station app (`pos.station_app`): finds the main tablet, backup main tablet, takeover. |
| **Customer display** | Same station app in display mode. |
| **Kitchen screen** | The main tablet's `kds.html` in a WebView. |

The Windows product is never changed. The build reads a release (zip or folder) and copies `pos/` in.
Windows-only functions are replaced from the outside at start-up by `android_platform/patches.py`.

## Build

```
python3 tools/import_release.py path/to/AresPOS-source.zip   # or a folder that holds pos/
./gradlew assembleDebug                                       # app/build/outputs/apk/debug/app-debug.apk
python3.11 -m unittest discover -s tests                     # ARES_RELEASE=build/release/python to also start the real server
```

Needs JDK 17+, the Android SDK (platform 36, build-tools 36) in `local.properties`, Python 3.11 on the
build machine (the app's Python version, `ares.python` in `gradle.properties`), and node (esbuild for the
old-WebView rewrite). On Windows set `PYTHONUTF8=1` and run `.\gradlew.bat assembleRelease`.

`import_release.py` stops the build if any replaced Windows function is missing or has a new signature, so a new
Windows release can't silently break the tablets.

## Choices

- **Chaquopy 17.2, Python 3.11.** 3.11 is the newest Python Chaquopy ships for 32-bit ARM, which older Sunmi
  T2 / T2 Lite terminals need. Raise it (and drop `armeabi-v7a`) once every target tablet is 64-bit.
- **minSdk 24 (Android 7.0)**, target 36. Sunmi T2 runs Android 7.1.
- **Foreground service, type `specialUse`**: no time limit, allowed to start at boot on Android 15+.
  Google Play asks for a one-line justification of `specialUse`; sideloaded and MDM installs don't.
- **Licences** are tied to `ANDROID_ID` (stable per device and signing key). Re-signing the APK with a different
  key changes it.

## Replaced Windows functions (checked against v2.06)

| Function | Android version |
|---|---|
| `licensing.machine_fingerprint`, `machine_name` | from `ANDROID_ID` and the device name |
| `server.open_window`, `Station.open_window` | the app's WebView shows the page |
| `Station.autostart`, `Station.rename_startup` | app setting "Start with the tablet" |
| `Station.exit` | sends the app to the background instead of ending the process |
| `station_app.second_monitor` | (0, 0); dual-screen terminals will use Android's Presentation API |
| `printing._windows_raw_print`, `list_windows_printers`, `windows_printer_names`, `describe`, `check_status` | the tablet's own printers (built-in / USB) through the Kotlin bridge, see below |
| `backups.removable_drives`, `drive_label`, `BackupService._sync_usb`, `warnings` | USB stick / SD card picked once in the app's settings; the POS writes to a staging folder the app mirrors onto the drive (see Backups) |

Network printers (port 9100), PAX / Dejavoo / Merchant360 terminals, caller ID over UDP and keyboard-style scanners
need no Android code.

## Printers, cash drawer and barcode scanners on the tablet

- **"USB / built-in printer" = a printer on this tablet.** The POS's "USB / Windows printer" type is reused: its
  name is the USB device's name as the app lists it (Admin → Hardware → *USB / built-in printers* shows them; the
  import step changes the Windows wording on that page). `HardwareBridge.printRaw` hands the ESC/POS bytes to
  `Printers.kt`: Star printers (vendor 0x0519, e.g. the **Elo PayPoint's built-in TSP100III**, which only takes
  pictures) get the ticket drawn by `EscPosRender.kt` (text sizes, bold, alignment, logo, QR, Code 39, cut) and sent
  as Star raster (`StarRaster.kt`); every other USB printer gets the ESC/POS bytes as they are.
- **Cash drawer.** The POS kicks the drawer through the receipt printer (`ESC p`); on Star printers that becomes the
  Star drawer command (pin 2 = drawer 1, pin 5 = drawer 2, the Elo's second RJ12 port). Nothing to set up beyond
  choosing the receipt printer.
- **Other tablets use a register's printer as a network printer.** Each local printer is also served on TCP port
  9100 (+1 per extra printer); the main tablet or a Windows main computer adds it by IP (*Search network* finds it).
  Back five times → *Printer and barcode scanner on this tablet* shows the names, addresses and the scanner's state.
- **Barcode scanners.** A scanner in keyboard mode types into the page (nothing to do). A scanner in **serial
  (virtual COM) mode**, which is how the Elo PayPoint's Honeywell N3680 ships, is read by the app over USB
  (`Scanner.kt`, CDC-ACM) and typed into the page the same way, so staff badges, order barcodes and the ID-check box
  work unchanged. It reads on its trigger button; *Scanner: always on* in the app's settings puts it in presentation
  mode (Honeywell `TRGMOD3`, until the next power cycle).
- **Camera.** The POS's *Scan with camera* button (gift cards from the store's old POS) opens `ScanActivity.kt`:
  Android's original camera API and ZXing, so it runs from Android 7.1 up and on pages served by another computer.
  Tablets without a camera don't show the button; a barcode scanner reads the same cards.
- **The guest's photo while signing** (strip club mode / chargeback protection, Windows v2.05). Browsers give a page the
  camera only on https or on the device itself, so there are two ways in, and the POS page sees no difference:
  - *Main tablet* (`127.0.0.1`): the WebView's own camera; `onPermissionRequest` grants the picture, never the microphone.
  - *Register or customer display* (`http://<main>:8765`): the app's camera, `PageCamera.kt`, behind a stand-in for
    `getUserMedia` in `assets/ares-page.js`. Not the main computer's `https://…:8443` address: another address is another
    origin, and the screen would lose its station and display pairing. That address stays for iPads and other browsers.
    It works the same against a Windows main computer.
  - Android's camera question comes up as soon as the store has chargeback protection on, not in front of a guest. No
    camera, or refused: the guest still signs and the POS notes why there is no photo.
- **USB permission.** Android asks once per device ("Allow ARES POS to access …"); tick *Use by default*. The app
  also registers for USB attach events (`res/xml/usb_devices.xml`) so plugged-in printers and scanners are granted
  without the box where Android allows it. All of this is Android 7.0 USB host API: no newer Android needed.
- Not done: Bluetooth printers, the Elo's 2x16 customer display and MSR (card data never enters the POS).

## App settings on the tablet

Press **Back five times quickly**: reload, start with the tablet, pin the POS (screen pinning), use ARES POS as
the home screen, change what this tablet is.

## Not done yet

- Tested on a desktop Python 3.11 only; needs a first run on a real tablet (no emulator acceleration here).
- QR pairing, Sunmi built-in printer (AIDL) and dual screen, Bluetooth printers.
- The signing camera (`PageCamera.kt`) and the photo copy to USB have not run on a real tablet yet.
- The printer, drawer and scanner code has not run on a real Elo PayPoint yet (no unit here).

## Crash-proofing on the tablet

A tablet in a kitchen has nobody to restart it, so the app looks after itself:

- **The server is supervised.** If the POS server or the station app stops for any reason (an error, a busy port,
  a return the Windows start script would have caught), `android_platform/boot.py` reports it and starts it again
  with a growing pause (2 s up to 60 s). The app's own watchdog restarts the whole process if it stops answering.
- **A damaged database never blocks the start.** Before each start the main tablet checks `data/pos.db`; a damaged
  file is set aside as `pos.db.corrupt-<time>` and the newest sound hourly or nightly backup from `data/backups` is brought
  back (staff are told what happened and that sales since the backup are missing).
- **Housekeeping.** Stale terminal test files, old takeover copies and over-large logs are pruned at start, and a
  nearly full tablet (under 100 MB free) is reported on screen.
- **Logs on the tablet.** Python output and tracebacks go to `data/logs/python.log` (capped at 2 MB, one rotation);
  the app side writes `crash.log` next to it. A thread that dies unexpectedly is reported, and the station app's
  reconnect and backup-copy loops are restarted instead of staying dead.
- **Memory on 3 GB / 32-bit tablets.** Uploads over 48 MB are refused with a message (restore such backups from a
  file on the tablet instead), reports are limited to 93 days at a time, and the backup-main copy is streamed instead
  of held in memory.
- **A takeover is followed and watched.** A kitchen screen asks its main tablet for an answer every 15 seconds and, after
  three misses, looks for its own store's main tablet on the network (never another store's). A register that took over
  is watched like a main tablet: no answer for a minute and the app restarts itself.
- **Storage** is reported twice a day under 1 GB free and every ten minutes under 100 MB.
- **The screen recovers.** A WebView that crashes, a page that could not load (main tablet still booting, Wi-Fi not
  up yet) or a browser that is being updated is retried by the app instead of leaving an error page.

## Backups (nightly, USB drive, export)

The release's own nightly backup runs unchanged on the main tablet (Admin → Backups sets the time; it also runs at
start-up when the last one is a day old), and the Backups page's download buttons save a backup to the tablet's
Downloads folder (Android 10+) or the app's own folder (older). No cloud is involved.

USB stick / SD card: Android only lets an app write to a removable drive through the system folder picker, as a
content URI, while the release's `backups.py` works on paths. So the manager picks the drive once in the app's
settings (press **Back five times** → **Backup USB drive** → pick the drive's top folder). While that drive is
plugged in, `bridge.backupDirs()` hands the POS a staging folder in the app's storage; the POS marks it, copies
and checks backups there as on Windows (Admin → Backups → **Set up USB drive**), and `UsbBackup.kt` mirrors the
staging folder onto the drive (copy, read back, prune) right after each POS copy, every minute, and when a
drive is plugged in. The grant is tied to that drive's volume id, so another stick is never written to.

Guest photos (chargeback protection) are files in `data/evidence`, not in the database backup. `UsbBackup.kt` copies them
straight to `RestaurantPOS-backups/evidence` on the picked drive (the same place as on Windows) and checks each one.
**Back five times** → **Backup USB drive** → **Bring guest photos back from it** puts them on a replacement tablet after its
database was restored. The backup main tablet doesn't hold them, as on Windows.

## Release signing

`keystore.properties` at the top of the repository (never committed) names the keystore; without it Gradle
makes an unsigned release APK. **Keep the keystore safe and use it for every build:** licences are tied to
`ANDROID_ID`, which changes with the signing key, and Android won't update an installed app with an APK signed
by another key (a tablet that had the debug test build must uninstall it first).

## Licences on tablets (the installer password, like Windows)

The Windows release's `pos/installer_key.py` holds the licence-signing key, sealed with the installer password.
Since 2026-12-24 (moe's decision) the Android build ships that same file, so **typing the installer password on
the tablet's set-up screen activates it**, exactly like a Windows main computer. Nothing to do on the seller's PC
per tablet. Trade-off, same as Windows: anyone who knows the password can activate any tablet, and the sealed key
can be pulled out of the APK and attacked offline, so the password must be long and private. The import writes
`_build.py` (RELEASE = True, so licensing can't be off) and must be run from the Windows source folder that holds
`installer_key.py` (it is git-ignored, so not from a plain clone).

The older scheme is still there with `import_release.py --activation-codes`: only the **public** key ships
(`licence-public.json` from `tools\export_public_key.py`) and each tablet needs an `ARES1-…` code from
`tools\sign_tablet_licence.py` (tablet id + installer password on the seller's PC), pasted into the same box.
A password build also accepts those codes.

`--dev` imports have licensing off and Gradle refuses to build a release APK from them. The import also strips
docstrings and comments and stops if a private key or live API key is found in what would ship (the sealed
installer key in `pos/installer_key.py` is the one allowed exception in a password build).

## Old tablets (Android 7.1, e.g. Elo PayPoint for Android)

- The APK installs on Android 7.0+ (minSdk 24) and carries 32-bit and 64-bit ARM Python.
- The screens run in the tablet's **Android System WebView**. Stock Android 7.1 ships Chromium 52-58; the import
  step rewrites the pages' JavaScript for Chromium 60+ (esbuild) and adds `android-polyfills.js` to each page,
  build copy only. Below 84 the flex `gap` spacing is missing on some screens; the app shows a warning once per
  WebView version with the fix: update Android System WebView (Play Store, or the newest WebView for that
  Android version: 119 is the last one for Android 7). From 84 up everything renders as on Windows.
- Elo PayPoint peripherals: see *Printers, cash drawer and barcode scanners on the tablet* above. The 2x16
  customer display and the MSR are not used (card data never enters the POS).
- **A Register tablet shows the main computer's pages, not the APK's.** With an Android main the pages come
  rewritten for old WebViews. With a Windows main computer they come as the Windows release ships them
  (async/await, `??`), which Chromium 52-58 can't parse: a register on a stock Android 7.1 / 8.1 WebView against a
  Windows main shows a blank screen until Android System WebView is updated (60+). Newer tablets are fine.

## Signing screen test (real browsers, old and new)

`node tools/browser/signing_check.js /path/to/chrome` runs the release's server and signs a card payment in a real Chromium,
with the app's camera, without one, refused, and with the browser's own; then it checks the stored photo, the dispute PDF
and the kitchen screen. Passed on Chromium 58, 63 and current with v2.05. The Kotlin camera itself needs a real tablet.

## Stress test (a simulated store on one computer)

```
python3.11 tools/stress/stress.py --release build/release/python \
    --win-source /path/to/AresPOS [--win197 /path/to/AresPOS-1.97] [--minutes 3] [--out /tmp/stress-report.md]
```

One process per device (`tools/stress/role.py`, through `android_platform.boot` like the app, licensing off):
a main tablet or the Windows program as the main computer, register tablets running the station app, and API
clients that act as the screens (registers ringing up and paying, a kitchen screen, a customer display, clients
that send junk or drop mid-request). Fake network printers answer, lock up or vanish. Scenarios (`--scenario`):
`busy` (a busy night), `chaos` (printer lock-up / off, main unreachable, register power cut), `powercut` (the main
killed three times under load), `corrupt` (garbage written over `pos.db`), `diskfull` (no file may grow),
`takeover` (backup main computer takes over, old main returns) and `mixed` (Windows 1.97 / 1.99 main with Android
registers, pairing and takeover across versions). The report lists requests, errors, recovery times and whether the
money in the database still adds up.
