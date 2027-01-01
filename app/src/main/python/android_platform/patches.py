"""Replacements for the Windows-only functions in `pos`, applied from the outside at start-up.

Each entry names a module, an attribute (dotted for a class method), the signature the Windows release
is expected to have, and a factory that builds the Android version. `check()` compares the release
against this table; the build runs it (tools/check_release.py) and stops on any mismatch, so a Windows
release that renames or changes one of these can't silently break the tablet app.

The targets were drafted from the handoff plan and must be confirmed against the v1.95 release zip;
`required=False` marks modules that may not exist in every release.
"""
import gzip
import hashlib
import importlib
import inspect
import io
import ipaddress
import os
import shutil
import tempfile
import threading
import time
import traceback

from . import bridge


class PatchError(RuntimeError):
    pass


class Patch:
    def __init__(self, module, attr, signature, factory, required=True, why=""):
        self.module, self.attr, self.signature = module, attr, signature
        self.factory, self.required, self.why = factory, required, why

    @property
    def name(self):
        return f"{self.module}.{self.attr}"

    def owner_and_original(self):
        """(object holding the attribute, current value). Raises ImportError / AttributeError."""
        owner = importlib.import_module(self.module)
        parts = self.attr.split(".")
        for p in parts[:-1]:
            owner = getattr(owner, p)
        return owner, getattr(owner, parts[-1])


PATCHES = []


def patch(module, attr, signature, required=True, why=""):
    def deco(factory):
        PATCHES.append(Patch(module, attr, signature, factory, required, why))
        return factory
    return deco


def _sig(fn):
    try:
        return str(inspect.signature(fn))
    except (TypeError, ValueError):
        return "?"


def check(patches=None):
    """Problems found in the release, as text. Empty list = every patch target is there and unchanged."""
    out = []
    for p in patches if patches is not None else PATCHES:
        try:
            _owner, original = p.owner_and_original()
        except ImportError as e:
            if p.required:
                out.append(f"{p.name}: module not found ({e})")
            continue
        except AttributeError:
            if p.required:
                out.append(f"{p.name}: not found in this release")
            continue
        if p.signature is not None and _sig(original) != p.signature:
            out.append(f"{p.name}: signature is {_sig(original)}, Android expects {p.signature}")
    return out


def apply(ctx, patches=None, strict=False):
    """Replace every target that is present. Returns the list of problems (also reported to the app).
    strict=True raises instead (used by tests and the build)."""
    problems = check(patches)
    if problems and strict:
        raise PatchError("; ".join(problems))
    applied = []
    for p in patches if patches is not None else PATCHES:
        try:
            owner, original = p.owner_and_original()
        except (ImportError, AttributeError):
            continue
        if getattr(original, "__android_patch__", False):
            continue                                     # already applied (Python restarted in-process)
        if p.signature is not None and _sig(original) != p.signature:
            continue                                     # changed: leave the original, it was reported
        new = p.factory(ctx, original)
        try:
            new.__android_patch__ = True
            new.__wrapped_original__ = original
        except (AttributeError, TypeError):
            pass
        setattr(owner, p.attr.split(".")[-1], new)
        applied.append(p.name)
    for text in problems:
        bridge.problem(f"Android patch skipped: {text}")
    ctx.applied = applied
    return problems


# ======================================================================== licensing
@patch("pos.licensing", "machine_fingerprint", "()",
       why="SMBIOS UUID, MachineGuid and volume serial are Windows-only")
def _fingerprint(ctx, original):
    def machine_fingerprint():
        did = ctx.device_id or bridge.device_id()
        if not did:                                     # no device id: keep the release's own fallback
            return original()
        return hashlib.sha256(("rpos2|android|" + did).encode()).hexdigest()[:32]
    return machine_fingerprint


@patch("pos.licensing", "machine_name", "()", why="platform.node() is 'localhost' on Android")
def _machine_name(ctx, original):
    def machine_name():
        return (ctx.device_name or bridge.device_name() or original() or "Android tablet")[:60]
    return machine_name


# ======================================================================== windows and screens
@patch("pos.server", "open_window", "(url)", why="opens Edge --app; on Android the app's WebView shows it")
def _open_window(ctx, original):
    def open_window(url):
        bridge.show_url(url)
    return open_window


@patch("pos.station_app", "Station.open_window", "(self)", why="starts Edge with subprocess")
def _station_window(ctx, original):
    def open_window(self):
        ctx.station = self                              # boot.main_url(): whose pages may use the app's camera
        bridge.show_url(f"http://127.0.0.1:{self.port}/")
        return None                                     # no browser process: Station.run waits on its stop flag
    return open_window


@patch("pos.station_app", "Station.autostart", "(self, on=None)", why="writes a Windows Startup folder .cmd")
def _station_autostart(ctx, original):
    def autostart(self, on=None):
        return bridge.autostart(on)
    return autostart


@patch("pos.station_app", "second_monitor", "()", why="EnumDisplayMonitors; Android uses the Presentation API")
def _second_monitor(ctx, original):
    def second_monitor():
        return (0, 0)
    return second_monitor


@patch("pos.station_app", "Station.exit", "(self)",
       why="without an Edge window it ends the whole process (os._exit), which would kill the Android app")
def _station_exit(ctx, original):
    def exit(self):
        self.stop.set()
        self.wake.set()
        bridge.close_app()
    return exit


@patch("pos.station_app", "Station.rename_startup", "(self)", why="Windows Startup folder clean-up")
def _rename_startup(ctx, original):
    def rename_startup(self):
        return False
    return rename_startup


# ======================================================================== printing
# "USB / Windows printer" on the tablet = a printer on this tablet: the Elo PayPoint's built-in Star TSP100III or
# a USB printer plugged into it. Its `windows_name` is the USB device's name as the app lists it. The app draws the
# ticket for picture-only (Star raster) printers and passes ESC/POS through to the others; the drawer pulse rides
# along inside the same bytes. Every local printer is also served on port 9100 for the other tablets.
@patch("pos.printing", "_windows_raw_print", "(printer, data)",
       why="winspool.drv; built-in and USB printers go through the Android bridge")
def _raw_print(ctx, original):
    def _windows_raw_print(printer, data):
        from pos.printing import PrinterError
        msg = bridge.print_raw(printer["conn_type"], printer["address"] or printer["windows_name"] or "", data,
                               _get(printer, "width") or 48)
        if msg:
            raise PrinterError(msg)
    return _windows_raw_print


def _get(printer, key, default=None):
    try:
        v = printer[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if v is None else v


NO_LOCAL_PRINTER = ("No printer is plugged into this tablet. On an Elo PayPoint the built-in printer shows up here "
                    "once it has paper and its cover is closed; other printers: plug them into the tablet's USB port.")


@patch("pos.printing", "list_windows_printers", "()", why="PowerShell Get-Printer; the app lists the tablet's USB printers")
def _list_local_printers(ctx, original):
    def list_windows_printers():
        found = bridge.printers()
        return {"supported": True, "message": "" if found else NO_LOCAL_PRINTER,
                "printers": [{"name": p["name"], "port": "USB", "driver": str(p.get("driver") or ""),
                              "usb": True, "virtual": False} for p in found]}
    return list_windows_printers


@patch("pos.printing", "windows_printer_names", "()", required=False, why="EnumPrinters; the tablet's USB printers")
def _local_printer_names(ctx, original):
    def windows_printer_names():
        return [p["name"] for p in bridge.printers()]
    return windows_printer_names


@patch("pos.printing", "describe", "(p)", required=False, why="says 'USB/Windows' on the tickets and messages")
def _describe(ctx, original):
    def describe(p):
        if _get(p, "conn_type") == "network":
            return original(p)
        return f"this tablet: {_get(p, 'windows_name') or 'USB printer'}"
    return describe


@patch("pos.printing", "check_status", "(printer, timeout=2, windows_names=None)", required=False,
       why="messages say 'Installed in Windows'")
def _check_status(ctx, original):
    def check_status(printer, timeout=2, windows_names=None):
        if _get(printer, "conn_type") == "network":
            return original(printer, timeout, windows_names)
        names = windows_names if windows_names is not None else [p["name"] for p in bridge.printers()]
        if _get(printer, "windows_name") in names:
            return {"online": True, "message": "Connected to this tablet"}
        return {"online": False, "message": "Not plugged into this tablet"}
    return check_status


# ======================================================================== backups
@patch("pos.backups", "removable_drives", "()", why="GetLogicalDrives; Android reaches USB/SD through storage access")
def _drives(ctx, original):
    def removable_drives():
        return bridge.backup_dirs()
    return removable_drives


@patch("pos.backups", "drive_label", "(root)", why="GetVolumeInformationW")
def _drive_label(ctx, original):
    def drive_label(root):
        return bridge.backup_label(root) or original(root)
    return drive_label


# ======================================================================== licensing without the signing key
# The tablet app ships only the PUBLIC licence key (the import step writes pos/installer_key.py without the sealed
# private key). Licences are signed on the seller's own computer (tools/sign_tablet_licence.py) and typed or pasted
# into the "installer password" box as an activation code.
ACTIVATION_PREFIX = "ARES1-"


def decode_activation(code):
    """Activation code text -> {"payload": ..., "sig": ...} or None."""
    import base64
    import json
    text = "".join(str(code or "").split())
    if text.upper().startswith(ACTIVATION_PREFIX):
        text = text[len(ACTIVATION_PREFIX):]
    try:
        d = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
    except (ValueError, TypeError):
        return None
    if not isinstance(d, dict) or not isinstance(d.get("payload"), str) or not isinstance(d.get("sig"), str):
        return None
    return {"payload": d["payload"], "sig": d["sig"]}


def encode_activation(lic):
    import base64
    import json
    raw = json.dumps({"payload": lic["payload"], "sig": lic["sig"]}, separators=(",", ":")).encode()
    return ACTIVATION_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def password_activation(key):
    """True when the build carries the release's sealed signing key: the installer password activates the
    tablet exactly as it does a Windows computer (moe, 2026-12-24). Builds with the public key only take
    ARES1- activation codes instead."""
    return bool(getattr(key, "SEALED", None))


@patch("pos.licensing", "LicenseManager.install", "(self, password, store, stations, expires=None)",
       why="a build with the public key only can't sign on the device; it takes an activation code instead")
def _install(ctx, original):
    def install(self, password, store, stations, expires=None):
        import time
        lic = decode_activation(password)
        if password_activation(self.key) and not lic:
            return original(self, password, store, stations, expires)   # the installer password, like Windows
        from pos.errors import POSError
        with self.lock:
            self._check_wait()
        data = self._decode(lic) if lic else None
        problem = None
        if not data:
            problem = "That isn't a valid activation code."
        elif data.get("key_id") != getattr(self.key, "KEY_ID", None):
            problem = "That activation code was made with another installer key."
        elif data.get("machine") != self.fingerprint:
            problem = "That activation code is for another tablet."
        if problem:
            with self.lock:
                self.wrong.append(time.time())
            raise POSError(f"{problem} This tablet's id is {self.fingerprint}. Ask your POS provider for its code.",
                           403, "installer_password")
        now = self.utc().isoformat(timespec="seconds")
        with self.lock:
            self.wrong = []
            try:
                self._write({"license": lic, "last_seen_utc": now, "rewound_s": 0})
            except OSError as e:
                raise POSError(f"Couldn't save the activation on this tablet: {e.strerror or e}. "
                               "Free some storage and try again.", 500, "installer_password")
            self._cache = (None, None)
        return self.status()
    return install


@patch("pos.licensing", "LicenseManager.status", "(self)", why="messages say 'installer password'")
def _status(ctx, original):
    def status(self):
        r = original(self)
        msg = r.get("message")
        if isinstance(msg, str) and "installer password" in msg and not password_activation(self.key):
            msg = (msg.replace("Enter the installer password", "Enter this tablet's activation code")
                   .replace("installer password", "activation code"))
            if r.get("state") in ("unlicensed", "locked") and "tablet's id" not in msg:
                msg = f"{msg.rstrip()} This tablet's id is {self.fingerprint} (the seller needs it for the code)."
            r = dict(r, message=msg)
        return r
    return status


# ======================================================================== keep running: threads that must not die
# On Windows a station that loses a thread is restarted by hand; a tablet in a kitchen is not. The station app's
# two long-lived loops end for good on an unexpected error (a full disk, a malformed discovery reply); here they
# are started again after a pause.
def _supervised(name, original, wait=10):
    def loop(self):
        while not self.stop.is_set():
            try:
                return original(self)
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                if name == "backup_loop" and isinstance(getattr(self, "backup", None), dict):
                    self.backup = dict(self.backup, state="error", error=str(e)[:200])
                bridge.problem(f"{name} stopped: {e}; starting again")
                self.stop.wait(wait)
    loop.__name__ = name
    return loop


@patch("pos.station_app", "Station.connect_loop", "(self)", required=False,
       why="an unexpected error ended the reconnect loop for good")
def _connect_loop(ctx, original):
    return _supervised("connect_loop", original)


@patch("pos.station_app", "Station.backup_loop", "(self)", required=False,
       why="a SQLite or disk error ended the backup-copy loop for good")
def _backup_loop(ctx, original):
    return _supervised("backup_loop", original)


@patch("pos.station_app", "Station.start_main_server", "(self)", required=False,
       why="after a takeover the server thread was unsupervised and used the Windows default port")
def _start_main_server(ctx, original):
    def start_main_server(self):
        if self.server_thread and self.server_thread.is_alive():
            return
        from pos.server import main as server_main
        db = os.path.join(self.data_dir, "pos.db")
        argv = ["--lan", "--no-open", "--port", str(ctx.port or 8765), "--db", db]

        def run():
            delay = 2
            while True:
                msg = ""
                try:
                    server_main(argv)
                    msg = "the main-computer server stopped on its own"
                except SystemExit:
                    msg = "the main-computer server exited"
                except Exception as e:  # noqa: BLE001
                    traceback.print_exc()
                    msg = f"the main-computer server stopped: {e}"
                bridge.problem(f"After the takeover {msg}; starting again in {delay} s")
                time.sleep(delay)
                delay = min(delay * 2, 60)
        self.server_thread = threading.Thread(target=run, daemon=True, name="main-computer")
        self.server_thread.start()
    return start_main_server


# ======================================================================== requests that would exhaust the tablet
MAX_BODY = 48 << 20          # a backup upload bigger than this is restored from a file on the tablet instead
HANDLER_TIMEOUT = 60         # (the release's own limit since v2.04) a register that drops off Wi-Fi mid-request must not hold a thread forever


def harden_handler(handler_cls):
    """Subclass of the release's request handler with a socket timeout and a body-size limit."""
    class Handler(handler_cls):
        timeout = HANDLER_TIMEOUT

        def parse_request(self):
            if not super().parse_request():
                return False
            raw = self.headers.get("Content-Length")
            if raw:
                try:
                    length = int(raw)
                except ValueError:
                    length = -1
                if length < 0:               # junk or negative: the release would read() to EOF and hang
                    self.send_error(400, "Bad Content-Length")
                    return False
                if length > MAX_BODY:
                    self.send_error(413, "Too big for this tablet: copy the backup onto the tablet "
                                         "and restore it from the list")
                    return False
            return True
    Handler.__name__ = handler_cls.__name__
    return Handler


@patch("pos.server", "make_handler", "(db, printer_sender=None, licensing=None)", required=False,
       why="no request timeout, and an oversized upload would be read whole into memory")
def _make_handler(ctx, original):
    def make_handler(db, printer_sender=None, licensing=None):
        return harden_handler(original(db, printer_sender, licensing))
    return make_handler


# ======================================================================== finding the main tablet
def _subnet_broadcast():
    from pos.printing import local_ipv4
    ip = local_ipv4()
    if not ip or ip.startswith("127."):
        return None
    return str(ipaddress.ip_network(ip + "/24", strict=False).broadcast_address)


@patch("pos.station_app", "find_main_info", "(timeout=2.0, udp_port=8766, targets=None)", required=False,
       why="some access points drop 255.255.255.255 but pass the subnet broadcast")
def _find_main_info(ctx, original):
    def find_main_info(timeout=2.0, udp_port=8766, targets=None):
        if targets is None:
            try:
                extra = _subnet_broadcast()
            except Exception:  # noqa: BLE001
                extra = None
            if extra and extra != "255.255.255.255":
                targets = ["255.255.255.255", extra]
        return original(timeout, udp_port, targets)
    return find_main_info


# ======================================================================== memory on a 32-bit tablet
REPORT_MAX_DAYS = 93


@patch("pos.reports", "ReportsMixin._range", "(self, date_from, date_to, max_days=732)", required=False,
       why="a two-year report loads hundreds of thousands of rows into a 3 GB tablet")
def _report_range(ctx, original):
    def _range(self, date_from, date_to, max_days=732):
        return original(self, date_from, date_to, min(max_days, REPORT_MAX_DAYS))
    return _range


@patch("pos.standby", "snapshot", "(db)", required=False, why="compressed the whole database in memory")
def _snapshot(ctx, original):
    def snapshot(db):
        repl = db.conn.repl
        fd, tmp = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            from pos.perf import copy_db
            gen, seq = copy_db(db, tmp, lambda: (repl.gen, repl.seq))
            buf = io.BytesIO()
            with open(tmp, "rb") as f, gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=6) as g:
                shutil.copyfileobj(f, g, 1 << 20)
            data = buf.getvalue()
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return gen, seq, data
    return snapshot


@patch("pos.standby", "Replica.load_snapshot", "(self, gen, seq, gz)", required=False,
       why="decompressed the whole database in memory")
def _load_snapshot(ctx, original):
    import sqlite3
    from datetime import datetime

    def load_snapshot(self, gen, seq, gz):
        tmp = self.path + ".part"
        with gzip.GzipFile(fileobj=io.BytesIO(gz), mode="rb") as g, open(tmp, "wb") as f:
            head = g.read(16)
            if not head.startswith(b"SQLite format 3"):
                raise ValueError("not a database")
            f.write(head)
            shutil.copyfileobj(g, f, 1 << 20)
            f.flush()
            os.fsync(f.fileno())
        c = sqlite3.connect(tmp)
        try:
            if c.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("copy is damaged")
            c.execute("CREATE TABLE IF NOT EXISTS _standby_meta (id INTEGER PRIMARY KEY CHECK (id=1), "
                      "gen TEXT, seq INTEGER, at TEXT)")
            c.execute("INSERT OR REPLACE INTO _standby_meta(id, gen, seq, at) VALUES(1,?,?,?)",
                      (gen, int(seq), datetime.now().isoformat(timespec="seconds")))
            c.commit()
        finally:
            c.close()
        with self.lock:
            if self.conn:
                self.conn.close()
            for ext in ("-wal", "-shm"):
                try:
                    os.remove(self.path + ext)
                except OSError:
                    pass
            os.replace(tmp, self.path)
            self._open()
    return load_snapshot


MAX_REPL_ENTRY = 1 << 20     # a picture in the change log stays in memory until 50 000 later writes push it out


@patch("pos.standby", "ReplLog.capture", "(self, sql, args)", required=False,
       why="large blobs were kept in the in-memory change log")
def _capture(ctx, original):
    def capture(self, sql, args):
        if self.enabled:
            size = 0
            for v in (args.values() if isinstance(args, dict) else (args or ())):
                if isinstance(v, (bytes, bytearray, memoryview, str)):
                    size += len(v)
            if size > MAX_REPL_ENTRY:
                self.bump()                     # the backup takes a full copy instead
                return
        return original(self, sql, args)
    return capture


USB_HINT_PICK = ("No USB backup drive is set up. On this tablet: plug in a USB drive, press Back five times, choose "
                 "Backup USB drive and pick it; then Admin → Backups → Set up USB drive")
USB_HINT_ADMIN = "No USB backup drive is set up. Plug the drive in, then Admin → Backups → Set up USB drive"


@patch("pos.backups", "BackupService.warnings", "(self)", required=False,
       why="the Windows wording says to plug a drive into 'this computer'; the tablet needs the picker step first")
def _backup_warnings(ctx, original):
    def warnings(self):
        out = []
        for w in original(self):
            if w.startswith("No USB backup drive is set up"):
                w = USB_HINT_ADMIN if bridge.backup_drive_picked() else USB_HINT_PICK
            out.append(w)
        return out
    return warnings


@patch("pos.backups", "BackupService._sync_usb", "(self)", required=False,
       why="the POS writes to a staging folder; the app then mirrors it onto the USB drive")
def _sync_usb(ctx, original):
    def _sync_usb(self):
        r = original(self)
        if self.marked_id():
            bridge.backup_sync()
        return r
    return _sync_usb


@patch("pos.backups", "BackupService._copy_photos", "(self, root, dest)", required=False,
       why="a second copy of every guest photo in the staging folder; the app copies them straight to the drive")
def _copy_photos(ctx, original):
    def _copy_photos(self, root, dest):
        return None                                     # UsbBackup.kt copyPhotos
    return _copy_photos


# ======================================================================== the secure address for iPads (v2.05)
@patch("pos.securecam", "serve", "(handler, folder, main_port, host='0.0.0.0', port=8443)", required=False,
       why="the app starts a stopped server again in the same process; the old one still held the port, and the old database")
def _secure_serve(ctx, original):
    last = []

    def serve(handler, folder, main_port, host="0.0.0.0", port=8443):
        while last:
            old = last.pop()
            old.shutdown()
            old.server_close()
        srv = original(handler, folder, main_port, host, port)
        last.append(srv)
        return srv
    return serve
