"""Start ARES POS inside the Android app. Called from Kotlin (PosService / MainActivity) through Chaquopy.

Modes
  main     this tablet runs the server for the whole store (and is a register too)
  station  a register that joins the main tablet; runs the release's own station app (finding the main,
           backup main computer, takeover) and the WebView shows its local page
  display  customer display, same as station but in display mode
  kitchen  kitchen screen: the WebView opens the main tablet's kitchen page directly
"""
import json
import os
import signal
import sys
import threading
import time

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


_state = {"thread": None, "ctx": None, "problems": [], "error": "", "started": 0.0}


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


def _run(ctx):
    try:
        if ctx.mode == "main":
            from pos import server
            server.main(argv_for(ctx))
        elif ctx.mode in ("station", "display"):
            from pos import station_app
            station_app.main(ctx.mode, ctx.data_dir, ctx.app_dir)
        else:
            while True:                 # kitchen: nothing to run locally, the WebView talks to the main tablet
                time.sleep(3600)
    except SystemExit:
        pass
    except BaseException as e:  # noqa: BLE001
        import traceback
        _state["error"] = f"{type(e).__name__}: {e}"
        traceback.print_exc()
        bridge.problem(f"ARES POS stopped: {_state['error']}")
    finally:
        print(f"[android] {ctx.mode} stopped")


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
    _quiet_signals()
    sys.argv = ["ares-pos"]
    _state["problems"] = patches.apply(ctx)
    _state["ctx"] = ctx
    _state["error"] = ""
    _state["started"] = time.time()
    t = threading.Thread(target=_run, args=(ctx,), name=f"ares-{ctx.mode}", daemon=True)
    _state["thread"] = t
    t.start()
    return status()


def status():
    ctx = _state["ctx"]
    t = _state["thread"]
    return json.dumps({
        "mode": ctx.mode if ctx else None,
        "port": ctx.port if ctx else None,
        "running": bool(t and t.is_alive()),
        "error": _state["error"],
        "problems": _state["problems"],
        "applied": ctx.applied if ctx else [],
        "version": release_version() if ctx else None,
    })


def find_mains(timeout=2.0):
    """For the setup screen: main tablets that answered the release's own discovery broadcast.
    JSON list of {url, name, store, epoch}. The app holds a Wi-Fi multicast lock while this runs."""
    from pos import station_app
    found = station_app.find_main_info(timeout=float(timeout))
    return json.dumps([dict(info, url=url) for url, info in found])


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
