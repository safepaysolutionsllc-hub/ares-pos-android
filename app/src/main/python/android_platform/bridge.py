"""Calls from Python into the Android app.

The Kotlin side passes in an object (com.arespos.pos.HardwareBridge) when it starts Python. On a desktop
(tests, the build check) there is no such object and every call falls back to something harmless.
"""
import json
import threading

_lock = threading.Lock()
_bridge = [None]
_shown = []          # URLs asked for while no bridge was attached (tests read this)


def attach(obj):
    _bridge[0] = obj


def attached():
    return _bridge[0] is not None


def _call(name, *args, default=None):
    b = _bridge[0]
    if b is None:
        return default
    try:
        return getattr(b, name)(*args)
    except Exception as e:  # noqa: BLE001  a bridge problem must never stop the POS
        print(f"[android] bridge.{name} failed: {e}")
        return default


def show_url(url):
    """Ask the app's WebView to show this address (replaces opening an Edge window)."""
    with _lock:
        _shown.append(url)
    _call("showUrl", str(url))


def device_id():
    return str(_call("deviceId", default="") or "")


def device_name():
    return str(_call("deviceName", default="") or "")


def print_raw(kind, address, data, cols=48):
    """Send ESC/POS bytes to a printer only this tablet can reach (the Elo PayPoint's built-in printer, a USB
    printer). `cols` is the paper width in characters (the app draws the ticket for picture-only printers).
    Returns "" when printed, otherwise a message staff can act on."""
    if _bridge[0] is None:
        return "This printer can only be used on the tablet it is attached to."
    try:
        cols = int(cols or 48)
    except (TypeError, ValueError):
        cols = 48
    return str(_call("printRaw", str(kind), str(address), bytes(data), cols,
                     default="The tablet could not reach this printer.") or "")


def printers():
    """Printers on this tablet (built-in / USB): [{"name", "port", "driver", "tcp_port"}]. [] off the tablet."""
    raw = _call("printers", default="[]") or "[]"
    try:
        out = json.loads(str(raw))
    except ValueError:
        return []
    return [p for p in out if isinstance(p, dict) and p.get("name")] if isinstance(out, list) else []


def backup_dirs():
    """Folders the app mirrors to a USB stick or SD card the manager picked (Android storage access)."""
    raw = _call("backupDirs", default="[]") or "[]"
    try:
        out = json.loads(str(raw))
        return [str(p) for p in out] if isinstance(out, list) else []
    except ValueError:
        return []


def backup_label(path):
    return str(_call("backupLabel", str(path), default="") or "")


def backup_drive_picked():
    """True once the manager picked a USB drive in the app's settings (it may be unplugged right now)."""
    return bool(_call("backupDrivePicked", default=False))


def backup_sync():
    """The POS finished writing to the backup staging folder: the app mirrors it onto the drive."""
    _call("backupSync")


def autostart(on=None):
    """Start with the tablet (boot). None = ask, True/False = set. Returns the current value."""
    if on is None:
        return bool(_call("getAutostart", default=True))
    _call("setAutostart", bool(on))
    return bool(on)


def problem(text):
    """Something staff or the installer should see (shown by the app as a banner)."""
    print(f"[android] {text}")
    _call("reportProblem", str(text))


def close_app():
    """Exit from the station's settings page: the app goes to the background, Python keeps running."""
    _call("closeApp")
