"""Replacements for the Windows-only functions in `pos`, applied from the outside at start-up.

Each entry names a module, an attribute (dotted for a class method), the signature the Windows release
is expected to have, and a factory that builds the Android version. `check()` compares the release
against this table; the build runs it (tools/check_release.py) and stops on any mismatch, so a Windows
release that renames or changes one of these can't silently break the tablet app.

The targets were drafted from the handoff plan and must be confirmed against the v1.95 release zip;
`required=False` marks modules that may not exist in every release.
"""
import hashlib
import importlib
import inspect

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
@patch("pos.printing", "_windows_raw_print", "(printer, data)",
       why="winspool.drv; USB / Bluetooth / built-in printers go through the Android bridge")
def _raw_print(ctx, original):
    def _windows_raw_print(printer, data):
        from pos.printing import PrinterError
        msg = bridge.print_raw(printer["conn_type"], printer["address"] or printer["windows_name"] or "", data)
        if msg:
            raise PrinterError(msg)
    return _windows_raw_print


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


@patch("pos.licensing", "LicenseManager.install", "(self, password, store, stations, expires=None)",
       why="signs on the device with the sealed private key; tablets carry only the public key")
def _install(ctx, original):
    def install(self, password, store, stations, expires=None):
        import time
        from pos.errors import POSError
        with self.lock:
            self._check_wait()
        lic = decode_activation(password)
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
            self._write({"license": lic, "last_seen_utc": now, "rewound_s": 0})
            self._cache = (None, None)
        return self.status()
    return install


@patch("pos.licensing", "LicenseManager.status", "(self)", why="messages say 'installer password'")
def _status(ctx, original):
    def status(self):
        r = original(self)
        msg = r.get("message")
        if isinstance(msg, str) and "installer password" in msg:
            r = dict(r, message=msg.replace("Enter the installer password", "Enter this tablet's activation code")
                     .replace("installer password", "activation code"))
        return r
    return status
