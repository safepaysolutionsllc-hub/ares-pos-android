"""Start ARES POS inside the Android app. Called from Kotlin (PosService / MainActivity) through Chaquopy.

Modes
  main     this tablet runs the server for the whole store (and is a register too)
  station  a register that joins the main tablet; runs the release's own station app (finding the main,
           backup main computer, takeover) and the WebView shows its local page
  display  customer display, same as station but in display mode
  kitchen  kitchen screen: the WebView opens the main tablet's kitchen page directly
"""
import glob
import json
import os
import shutil
import signal
import socket
import sqlite3
import sys
import threading
import time
import traceback

from . import bridge, patches

MODES = ("main", "station", "display", "kitchen")


class Context:
    def __init__(self, cfg):
        self.mode = cfg.get("mode") or "main"
        if self.mode not in MODES:
            raise ValueError(f"unknown mode {self.mode!r}")
        self.home = cfg.get("home") or os.environ.get("HOME") or os.getcwd()
        self.data_dir = os.path.join(self.home, "data")
        self.port = int(cfg.get("port") or 0)
        self.device_id = cfg.get("device_id") or ""
        self.device_name = cfg.get("device_name") or ""
        self.app_dir = cfg.get("app_dir") or _app_dir()
        self.applied = []
        self.station = None         # the running station app (register, customer display)


_state = {"thread": None, "ctx": None, "problems": [], "error": "", "started": 0.0, "restarts": 0,
          "last_error": ""}

LOG_CAP = 2 << 20            # python.log and the release's own logs are kept under 2 MB each
LOW_SPACE_MB = 100           # checks may stop saving: said every ten minutes
EARLY_SPACE_MB = 1024        # filling up: said twice a day, with weeks left to do something about it
SPACE_CHECK_S = 60           # how often the running tablet's free space is looked at
SPACE_NAG_S = 600            # and how often staff are reminded while it stays low
EARLY_NAG_S = 12 * 3600


def _app_dir():
    """Where the release's files are (the folder that holds pos/). Read-only on Android."""
    import pos
    return os.path.dirname(os.path.dirname(os.path.abspath(pos.__file__)))


def _quiet_signals():
    """The server runs in a worker thread; signal.signal() only works on Python's main thread.
    Make it a no-op there instead of crashing start-up."""
    real = signal.signal

    def safe(sig, handler):
        if threading.current_thread() is threading.main_thread():
            return real(sig, handler)
        return signal.getsignal(sig)
    if not getattr(signal.signal, "__android_safe__", False):
        safe.__android_safe__ = True
        signal.signal = safe


def default_port():
    from pos import server
    return int(getattr(server, "DEFAULT_PORT", 8765))


def release_version():
    from pos import server
    return str(getattr(server, "VERSION", "?"))


def argv_for(ctx):
    """Command line the Windows start files would use, with Android paths."""
    db = os.path.join(ctx.data_dir, "pos.db")
    return ["--lan", "--no-open", "--port", str(ctx.port), "--db", db]


def _run_once(ctx):
    """One attempt at the mode's main function. Returns normally when it ends on its own."""
    if ctx.mode == "main":
        from pos import server
        server.main(argv_for(ctx))
    elif ctx.mode in ("station", "display"):
        from pos import station_app
        station_app.main(ctx.mode, ctx.data_dir, ctx.app_dir)
    else:
        while True:                 # kitchen: nothing to run locally, the WebView talks to the main tablet
            time.sleep(3600)


def _port_free(port):
    """True if nothing else holds the server port on this tablet (SO_REUSEADDR like the server itself)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _run(ctx, attempts=None):
    """Supervised: the server (or station app) is started again whenever it stops, for any reason.
    A Windows PC has start.cmd for that; on the tablet this loop is it. attempts=None runs forever (tests cap it)."""
    delay, n = 2, 0
    while attempts is None or n < attempts:
        n += 1
        msg = ""
        _state["error"] = ""
        try:
            if ctx.mode == "main":
                _check_db(ctx)
                if not _port_free(ctx.port):
                    raise OSError(f"Port {ctx.port} is in use on this tablet")
            _run_once(ctx)
            msg = "ARES POS stopped on its own (port busy or exited)"
        except SystemExit:
            msg = "ARES POS exited"
        except BaseException as e:  # noqa: BLE001
            msg = f"ARES POS stopped: {type(e).__name__}: {e}"
            traceback.print_exc()
        _state["error"] = _state["last_error"] = msg
        _state["restarts"] += 1
        print(f"[android] {ctx.mode} stopped: {msg}")
        if attempts is not None and n >= attempts:
            break
        bridge.problem(f"{msg}; starting again in {delay} s")
        time.sleep(delay)
        delay = min(delay * 2, 60)


# ======================================================================== the database and the tablet's storage
def _quick_check(path):
    """True when SQLite can open the file and finds it sound."""
    try:
        c = sqlite3.connect(path, timeout=5)
        try:
            ok = c.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            c.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            return ok
        finally:
            c.close()
    except sqlite3.OperationalError as e:
        return "malformed" not in str(e).lower()      # busy, locked or full: not damage, leave the file alone
    except sqlite3.DatabaseError:
        return False


def _check_db(ctx):
    """A damaged pos.db would stop the server at every start. Set it aside and bring back the newest local
    backup that is sound (the release keeps nightly copies in data/backups). Never raises."""
    db = os.path.join(ctx.data_dir, "pos.db")
    try:
        from pos import uptime                  # v2.06 and later: the release does this itself, the same on Windows
    except ImportError:
        uptime = None
    try:
        if uptime is not None:
            note = uptime.repair(db)
            if note is None:
                return None
            bridge.problem(f"Database restored from the backup {note['restored']}. Sales since then are missing."
                           if note["restored"] else
                           "The database was damaged and no backup could be read. ARES POS starts empty; "
                           "the damaged file is kept next to it.")
            return note["restored"]
        if not os.path.exists(db) or _quick_check(db):
            return None
        stamp = time.strftime("%Y%m%d-%H%M%S")
        bad = f"{db}.corrupt-{stamp}"
        for ext in ("", "-wal", "-shm"):
            try:
                os.replace(db + ext, bad + ext)
            except OSError:
                pass
        bridge.problem("The database on this tablet was damaged; looking for a backup")
        try:
            from pos import backups
        except ImportError:
            backups = None
        folder = os.path.join(ctx.data_dir, "backups")
        try:
            names = os.listdir(folder)
        except OSError:
            names = []
        if backups is not None:
            names = [n for n in names if backups.kind_of(n)]
        else:
            names = [n for n in names if n.endswith((".db", ".db.gz"))]
        names.sort(key=lambda n: os.path.getmtime(os.path.join(folder, n)), reverse=True)
        for n in names:
            p = os.path.join(folder, n)
            if backups is not None and not backups.is_backup_file(p):
                continue
            tmp = db + ".restore"
            try:
                if backups is not None:
                    backups.unpack_to(p, tmp)
                elif n.endswith(".gz"):
                    import gzip
                    with gzip.open(p, "rb") as src, open(tmp, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                else:
                    shutil.copyfile(p, tmp)
                if _quick_check(tmp):
                    os.replace(tmp, db)
                    bridge.problem(f"Database restored from the backup {n}. Sales since then are missing.")
                    return n
            except (OSError, ValueError):
                pass
            try:
                os.remove(tmp)
            except OSError:
                pass
        bridge.problem("The database was damaged and no backup could be read. ARES POS starts empty; "
                       "the damaged file is kept next to it.")
        return ""
    except Exception as e:  # noqa: BLE001
        print(f"[android] database check failed: {e}")
        return None


def _old(path, days):
    try:
        return time.time() - os.path.getmtime(path) > days * 86400
    except OSError:
        return False


def _cap_file(path, cap=LOG_CAP):
    """Keep the tail of a log that grew past cap."""
    try:
        if os.path.getsize(path) <= cap:
            return
        with open(path, "rb") as f:
            f.seek(-cap // 2, os.SEEK_END)
            tail = f.read()
        with open(path, "wb") as f:
            f.write(tail)
    except OSError:
        pass


def _housekeeping(ctx):
    """Free space the release never reclaims, and warn when the tablet is nearly full. Never raises."""
    d = ctx.data_dir
    try:
        for p in glob.glob(os.path.join(d, "pax-lookup-test-*.txt")):
            if _old(p, 7):
                os.remove(p)
        copies = sorted(glob.glob(os.path.join(d, "*-before-takeover-*.db")), key=os.path.getmtime, reverse=True)
        for p in copies[2:]:
            os.remove(p)
        for p in glob.glob(os.path.join(d, "*.corrupt-*")):
            if _old(p, 30):
                os.remove(p)
        for p in glob.glob(os.path.join(d, "logs", "*.log")):
            _cap_file(p)
    except OSError as e:
        print(f"[android] housekeeping: {e}")
    try:
        free_mb = shutil.disk_usage(ctx.home).free // (1 << 20)
        if free_mb < LOW_SPACE_MB:
            bridge.problem(f"This tablet's storage is almost full ({free_mb} MB free). "
                           "Free some space or ARES POS may stop saving.")
        return free_mb
    except OSError:
        return None


def _free_mb(path):
    try:
        return shutil.disk_usage(path).free // (1 << 20)
    except OSError:
        return None


def space_watch(ctx, stop=None, every=SPACE_CHECK_S, nag=SPACE_NAG_S, free=None, early_nag=EARLY_NAG_S):
    """A tablet that fills up during the shift: SQLite answers every write with "disk I/O error" and the POS
    keeps running, but nobody is told why nothing saves. Look every minute and say so on screen (repeated every
    ten minutes while it lasts, once more when it clears). Runs in its own thread; never raises."""
    free = free or (lambda: _free_mb(ctx.home))
    last_warned, last_early, low = 0.0, 0.0, False

    def loop():
        nonlocal last_warned, last_early, low
        while not (stop and stop.is_set()):
            try:
                mb = free()
                if mb is not None and mb < LOW_SPACE_MB:
                    if time.time() - last_warned >= nag:
                        bridge.problem(f"This tablet's storage is almost full ({mb} MB free). ARES POS can't save "
                                       "new checks until space is freed: delete photos, videos or unused apps.")
                        last_warned = time.time()
                    low = True
                elif mb is not None and mb < EARLY_SPACE_MB:
                    if time.time() - last_early >= early_nag:
                        bridge.problem(f"This tablet's storage is filling up ({mb} MB free). Delete photos, videos or "
                                       "unused apps soon, before ARES POS can't save.")
                        last_early = time.time()
                elif low and mb is not None:
                    bridge.problem(f"Storage is fine again ({mb} MB free).")
                    low, last_warned = False, 0.0
            except Exception as e:  # noqa: BLE001
                print(f"[android] space watch: {e}")
            if stop:
                stop.wait(every)
            else:
                time.sleep(every)
    t = threading.Thread(target=loop, name="ares-space", daemon=True)
    t.start()
    return t


# ======================================================================== logging
class _Tee:
    """Writes to the original stream (logcat) and to data/logs/python.log, kept under LOG_CAP."""
    def __init__(self, orig, path):
        self.orig, self.path, self.lock = orig, path, threading.Lock()

    def write(self, s):
        try:
            self.orig.write(s)
        except Exception:  # noqa: BLE001
            pass
        try:
            with self.lock:
                with open(self.path, "a", encoding="utf-8", errors="replace") as f:
                    f.write(s)
                if os.path.getsize(self.path) > LOG_CAP:
                    os.replace(self.path, self.path + ".1")
        except OSError:
            pass
        return len(s)

    def flush(self):
        try:
            self.orig.flush()
        except Exception:  # noqa: BLE001
            pass

    def __getattr__(self, name):
        return getattr(self.orig, name)


def _log_to_file(ctx):
    logs = os.path.join(ctx.data_dir, "logs")
    try:
        os.makedirs(logs, exist_ok=True)
        path = os.path.join(logs, "python.log")
        if not isinstance(sys.stdout, _Tee):
            sys.stdout = _Tee(sys.stdout, path)
        if not isinstance(sys.stderr, _Tee):
            sys.stderr = _Tee(sys.stderr, path)
        print(f"[android] ---- start {time.strftime('%Y-%m-%d %H:%M:%S')} mode={ctx.mode}")
    except OSError:
        pass

    def hook(args):
        traceback.print_exception(args.exc_type, args.exc_value, args.exc_traceback)
        name = getattr(args.thread, "name", "?")
        bridge.problem(f"A background task stopped ({name}): {args.exc_value}")
    threading.excepthook = hook


def _check_static():
    """The pages must have been unpacked next to pos/ (Chaquopy does that on first start)."""
    try:
        from pos import server
        static = getattr(server, "STATIC_DIR", "")
        if not os.path.isfile(os.path.join(static, "index.html")):
            bridge.problem("The POS screens are missing from this install (static/index.html). Reinstall the app.")
        elif not os.path.isdir(os.path.join(static, "vendor", "pdfjs")):
            bridge.problem("The PDF reader files are missing from this install; PDF slides won't work.")
    except Exception as e:  # noqa: BLE001
        print(f"[android] static check: {e}")


def start(config_json, bridge_obj=None):
    """Start once per process. Returns JSON: {mode, port, version, problems, applied}."""
    if _state["thread"] is not None and _state["thread"].is_alive():
        return status()
    cfg = json.loads(config_json) if isinstance(config_json, str) else dict(config_json)
    bridge.attach(bridge_obj)
    ctx = Context(cfg)
    if not ctx.port:
        ctx.port = default_port()
    os.makedirs(ctx.data_dir, exist_ok=True)
    os.chdir(ctx.home)                  # anything the release writes relative to the cwd lands in app storage
    os.environ.setdefault("HOME", ctx.home)
    _log_to_file(ctx)
    _housekeeping(ctx)
    _quiet_signals()
    sys.argv = ["ares-pos"]
    _state["problems"] = patches.apply(ctx)
    if ctx.mode != "kitchen":
        _check_static()
    _state["ctx"] = ctx
    _state["error"] = ""
    _state["started"] = time.time()
    t = threading.Thread(target=_run, args=(ctx,), name=f"ares-{ctx.mode}", daemon=True)
    _state["thread"] = t
    t.start()
    space_watch(ctx)
    return status()


def _main_port(ctx):
    """The port this tablet serves the whole store on: the main tablet, and a register that took over. 0 = it doesn't.
    The app's watchdog asks this port for an answer."""
    if ctx is None:
        return 0
    if ctx.mode == "main":
        return ctx.port
    server = getattr(ctx.station, "server_thread", None)
    return ctx.port if server is not None and server.is_alive() else 0


def status():
    ctx = _state["ctx"]
    t = _state["thread"]
    return json.dumps({
        "mode": ctx.mode if ctx else None,
        "port": ctx.port if ctx else None,
        "main_port": _main_port(ctx),
        "running": bool(t and t.is_alive()),
        "error": _state["error"],
        "last_error": _state["last_error"],
        "restarts": _state["restarts"],
        "problems": _state["problems"],
        "applied": ctx.applied if ctx else [],
        "version": release_version() if ctx else None,
    })


def main_url():
    """The main computer this register or customer display uses ("" on the main tablet itself)."""
    st = getattr(_state["ctx"], "station", None)
    return str(st.main or "") if st else ""


def find_mains(timeout=2.0):
    """For the setup screen: main tablets that answered the release's own discovery broadcast.
    JSON list of {url, name, store, epoch}. The app holds a Wi-Fi multicast lock while this runs."""
    from pos import station_app
    found = station_app.find_main_info(timeout=float(timeout))
    return json.dumps([dict(info, url=url) for url, info in found])


def store_of(url):
    """The store id of the main computer at this address; "" when it doesn't answer or is older than v2.06."""
    from pos import station_app
    f = getattr(station_app, "store_of", None)
    return f(url.rstrip("/")) if f else ""


def find_my_main(store="", timeout=3.0):
    """Kitchen screens: this store's main computer on the network now, the newest one after a takeover. "" = none."""
    from pos import station_app
    found = station_app.find_main_info(timeout=float(timeout))
    if store:
        found = [f for f in found if f[1].get("store") == store]
    elif len({f[1].get("store") for f in found}) > 1:
        return ""                       # several stores and no way to tell which is ours: a person picks
    return station_app.pick_main(found, store)


def normalize_address(text):
    from pos import station_app
    return station_app.normalize_address(text)


def answers(url, timeout=2.5):
    """True if an ARES POS main answers at this address (for the typed-address and QR routes)."""
    import urllib.request
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/", timeout=float(timeout)) as r:
            return 200 <= r.status < 500
    except Exception:  # noqa: BLE001
        return False
