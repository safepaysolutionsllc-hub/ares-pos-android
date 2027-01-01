"""Tests for android_platform on a desktop Python. Run:  python3 -m unittest discover -s tests

Optional: ARES_RELEASE=/path/to/folder-holding-pos also checks a real release and starts its server."""
import gzip
import http.server
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import types
import unittest
import unittest.mock
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app", "src", "main", "python"))

from android_platform import boot, bridge, patches  # noqa: E402


def fake_pos(tmp, licensing_sig="()"):
    """A tiny stand-in for the release's pos package with the functions Android replaces."""
    pos = os.path.join(tmp, "pos")
    os.makedirs(pos)
    files = {
        "__init__.py": "",
        "licensing.py": f"def machine_fingerprint{licensing_sig}:\n    return 'windows'\n"
                        "def machine_name():\n    return 'PC'\n"
                        "class LicenseManager:\n"
                        "    def install(self, password, store, stations, expires=None): pass\n"
                        "    def status(self): return {}\n",
        "server.py": "OPENED=[]\ndef open_window(url):\n    OPENED.append(url)\n",
        "station_app.py": textwrap.dedent("""
            class Station:
                port = 8767
                def open_window(self): return 'edge'
                def autostart(self, on=None): return 'cmd'
                def exit(self): raise SystemExit
                def rename_startup(self): return True
            def second_monitor(): return (1920, 0)
        """),
        "printing.py": textwrap.dedent("""
            class PrinterError(Exception):
                pass
            def _windows_raw_print(printer, data):
                raise OSError
            def list_windows_printers():
                return {"supported": False, "printers": [], "message": "Windows only"}
            def windows_printer_names():
                return []
            def describe(p):
                return "USB/Windows: " + p["windows_name"]
            def check_status(printer, timeout=2, windows_names=None):
                return {"online": False, "message": "Not found in Windows"}
        """),
        "backups.py": "def removable_drives():\n    return ['E:\\\\']\ndef drive_label(root):\n    return 'USB (E:)'\n",
    }
    for name, body in files.items():
        with open(os.path.join(pos, name), "w") as f:
            f.write(body)
    return tmp


class Ctx:
    device_id = "abc"
    device_name = "Sunmi T2"
    applied = []


class FakeBridge:
    def __init__(self):
        self.urls, self.printed, self.problems = [], [], []

    def showUrl(self, u): self.urls.append(u)
    def deviceId(self): return "abc"
    def deviceName(self): return "Sunmi T2"
    def printRaw(self, kind, addr, data, cols): self.printed.append((kind, addr, data, cols)); return ""
    def printers(self): return json.dumps([{"name": "Star TSP143IIIU", "port": "USB", "driver": "Star raster", "tcp_port": 9100}])
    def backupDirs(self): return json.dumps(["/sdcard/ares"])
    def backupLabel(self, p): return "SD card"
    def getAutostart(self): return True
    def setAutostart(self, on): pass
    def reportProblem(self, t): self.problems.append(t)
    def closeApp(self): pass


def _forget_pos():
    for k in list(sys.modules):
        if k == "pos" or k.startswith("pos."):
            del sys.modules[k]


class PatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        _forget_pos()

    def tearDown(self):
        _forget_pos()
        while self.tmp in sys.path:
            sys.path.remove(self.tmp)
        bridge.attach(None)

    def test_check_passes_on_matching_release(self):
        sys.path.insert(0, fake_pos(self.tmp))
        self.assertEqual(patches.check(), [])

    def test_changed_signature_is_reported_and_left_alone(self):
        sys.path.insert(0, fake_pos(self.tmp, licensing_sig="(salt)"))
        problems = patches.check()
        self.assertEqual(len(problems), 1)
        self.assertIn("pos.licensing.machine_fingerprint", problems[0])
        with self.assertRaises(patches.PatchError):
            patches.apply(Ctx(), strict=True)
        fb = FakeBridge()
        bridge.attach(fb)
        patches.apply(Ctx())
        import pos.licensing
        self.assertEqual(pos.licensing.machine_fingerprint("x"), "windows")   # original kept
        self.assertTrue(fb.problems)

    def test_applied_functions_use_the_bridge(self):
        sys.path.insert(0, fake_pos(self.tmp))
        fb = FakeBridge()
        bridge.attach(fb)
        self.assertEqual(patches.apply(Ctx()), [])
        import pos.backups
        import pos.licensing
        import pos.printing
        import pos.server
        import pos.station_app
        fp = pos.licensing.machine_fingerprint()
        self.assertEqual(len(fp), 32)
        self.assertNotEqual(fp, "windows")
        self.assertEqual(pos.licensing.machine_name(), "Sunmi T2")
        pos.server.open_window("http://127.0.0.1:8765/")
        self.assertEqual(pos.server.OPENED, [])
        st = pos.station_app.Station()
        self.assertIsNone(st.open_window())
        self.assertEqual(fb.urls, ["http://127.0.0.1:8765/", "http://127.0.0.1:8767/"])
        self.assertTrue(st.autostart())
        self.assertFalse(st.rename_startup())
        self.assertEqual(pos.station_app.second_monitor(), (0, 0))
        pos.printing._windows_raw_print({"conn_type": "windows", "address": "", "windows_name": "Star TSP143IIIU",
                                         "width": 32}, b"\x1b@")
        self.assertEqual(fb.printed, [("windows", "Star TSP143IIIU", b"\x1b@", 32)])
        self.assertEqual(pos.backups.removable_drives(), ["/sdcard/ares"])
        self.assertEqual(pos.backups.drive_label("/sdcard/ares"), "SD card")

    def test_local_printers_replace_the_windows_list(self):
        sys.path.insert(0, fake_pos(self.tmp))
        fb = FakeBridge()
        bridge.attach(fb)
        patches.apply(Ctx())
        import pos.printing
        r = pos.printing.list_windows_printers()
        self.assertTrue(r["supported"])
        self.assertEqual([p["name"] for p in r["printers"]], ["Star TSP143IIIU"])
        self.assertEqual(pos.printing.windows_printer_names(), ["Star TSP143IIIU"])
        local = {"conn_type": "windows", "windows_name": "Star TSP143IIIU", "address": "", "port": 9100}
        self.assertEqual(pos.printing.describe(local), "this tablet: Star TSP143IIIU")
        self.assertTrue(pos.printing.check_status(local)["online"])
        self.assertFalse(pos.printing.check_status(dict(local, windows_name="Epson"))["online"])
        fb.printers = lambda: "[]"
        self.assertIn("No printer is plugged into this tablet", pos.printing.list_windows_printers()["message"])
        # the Windows path is kept for network printers
        self.assertEqual(pos.printing.describe({"conn_type": "network", "address": "10.0.0.5", "port": 9100,
                                                "windows_name": ""}), "USB/Windows: ")

    def test_print_error_reaches_staff(self):
        sys.path.insert(0, fake_pos(self.tmp))
        fb = FakeBridge()
        fb.printRaw = lambda *a: "Printer cover open"
        bridge.attach(fb)
        patches.apply(Ctx())
        import pos.printing
        with self.assertRaises(pos.printing.PrinterError) as e:
            pos.printing._windows_raw_print({"conn_type": "windows", "address": "x", "windows_name": ""}, b"")
        self.assertIn("cover", str(e.exception))

    def test_same_device_same_fingerprint(self):
        sys.path.insert(0, fake_pos(self.tmp))
        patches.apply(Ctx())
        import pos.licensing
        a = pos.licensing.machine_fingerprint()
        patches.apply(Ctx())                       # applying twice changes nothing
        self.assertEqual(pos.licensing.machine_fingerprint(), a)


class ActivationCodeTests(unittest.TestCase):
    def test_round_trip_and_junk(self):
        lic = {"payload": "eyJhIjoxfQ==", "sig": "c2ln"}
        code = patches.encode_activation(lic)
        self.assertTrue(code.startswith("ARES1-"))
        self.assertEqual(patches.decode_activation(code), lic)
        spaced = " " + code[:20] + "\n " + code[20:] + " "          # pasted with line breaks
        self.assertEqual(patches.decode_activation(spaced), lic)
        for junk in ("", "hello", "ARES1-!!!", None, "ARES1-" + "e30"):
            self.assertIsNone(patches.decode_activation(junk))


    def test_setup_screen_shows_the_tablet_id(self):
        """The set-up screen says 'activation code' and shows the id the seller needs, before any code is typed."""
        factory = next(p.factory for p in patches.PATCHES if p.name == "pos.licensing.LicenseManager.status")
        status = factory(Ctx(), lambda self: {"state": "unlicensed",
                                               "message": "This computer isn't set up yet. Enter the installer password."})

        class M:
            fingerprint = "ab" * 16
            key = None
        msg = status(M())["message"]
        self.assertNotIn("installer password", msg)
        self.assertIn("activation code", msg)
        self.assertIn("This tablet's id is " + "ab" * 16, msg)
        active = factory(Ctx(), lambda self: {"state": "active", "message": "Licensed"})(M())
        self.assertEqual(active["message"], "Licensed")


    def test_installer_password_activates_when_the_sealed_key_ships(self):
        """Default build: the release's own install() runs with the typed password, like Windows. A build with the
        public key only still takes an ARES1- code."""
        factory = next(p.factory for p in patches.PATCHES if p.name == "pos.licensing.LicenseManager.install")
        calls = []
        install = factory(Ctx(), lambda self, pw, store, st, exp=None: calls.append((pw, store, st, exp)) or {"ok": 1})

        class SealedKey:
            SEALED = {"kdf": "scrypt"}
            KEY_ID = "ab"

        class M:
            key = SealedKey
        self.assertEqual(install(M(), "my installer password", "dealer demo", 1), {"ok": 1})
        self.assertEqual(calls, [("my installer password", "dealer demo", 1, None)])

        class Public:
            SEALED = None
            KEY_ID = "ab"
        import threading
        m = M()
        m.key = Public
        m.lock = threading.Lock()
        m.wrong = []
        m.fingerprint = "ab" * 16
        m._check_wait = lambda: None
        m._decode = lambda lic: None
        import types
        errors = types.ModuleType("pos.errors")

        class POSError(Exception):
            def __init__(self, msg, code=400, field=None):
                super().__init__(msg)
        errors.POSError = POSError
        saved = {k: sys.modules.get(k) for k in ("pos", "pos.errors")}
        sys.modules["pos"] = types.ModuleType("pos")
        sys.modules["pos.errors"] = errors
        try:
            with self.assertRaises(POSError) as cm:
                install(m, "my installer password", "dealer demo", 1)
        finally:
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
        self.assertIn("activation code", str(cm.exception))
        self.assertEqual(len(calls), 1, "the original is not used for a public-key-only build")

class SupervisorTests(unittest.TestCase):
    """boot._run starts the server again whenever it stops; _check_db sets a damaged database aside."""

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.fb = FakeBridge()
        bridge.attach(self.fb)
        boot._state["restarts"] = 0

    def tearDown(self):
        bridge.attach(None)

    def _ctx(self, mode="kitchen"):
        return boot.Context({"mode": mode, "home": self.home, "port": 18798, "app_dir": self.home})

    def test_run_restarts_after_a_clean_return_and_after_an_error(self):
        calls = []

        def run_once(ctx):
            calls.append(1)
            if len(calls) == 1:
                return None                      # "port busy": the release just returns
            raise RuntimeError("boom")
        real_once, real_sleep = boot._run_once, boot.time.sleep
        boot._run_once, boot.time.sleep = run_once, lambda s: None
        try:
            boot._run(self._ctx(), attempts=3)
        finally:
            boot._run_once, boot.time.sleep = real_once, real_sleep
        self.assertEqual(len(calls), 3)
        self.assertEqual(boot._state["restarts"], 3)
        self.assertIn("boom", boot._state["error"])
        self.assertTrue(any("starting again" in p for p in self.fb.problems))

    def test_busy_port_is_reported_not_started(self):
        import socket
        s = socket.socket()
        s.bind(("0.0.0.0", 18798))
        s.listen(1)
        calls = []
        real_once, real_sleep = boot._run_once, boot.time.sleep
        boot._run_once, boot.time.sleep = lambda ctx: calls.append(1), lambda x: None
        try:
            boot._run(self._ctx("main"), attempts=1)
        finally:
            s.close()
            boot._run_once, boot.time.sleep = real_once, real_sleep
        self.assertEqual(calls, [])
        self.assertIn("in use", boot._state["error"])

    def test_damaged_database_is_set_aside_and_restored(self):
        ctx = self._ctx("main")
        os.makedirs(os.path.join(ctx.data_dir, "backups"))
        good = os.path.join(self.home, "good.db")
        c = sqlite3.connect(good)
        c.execute("CREATE TABLE t(x)")
        c.execute("INSERT INTO t VALUES (42)")
        c.commit()
        c.close()
        with open(good, "rb") as f, gzip.open(os.path.join(ctx.data_dir, "backups", "daily-2026-12-19.db.gz"), "wb") as g:
            g.write(f.read())
        with open(os.path.join(ctx.data_dir, "backups", "daily-2026-12-20.db.gz"), "wb") as f:
            f.write(b"not a backup at all")                      # newer but useless
        db = os.path.join(ctx.data_dir, "pos.db")
        with open(db, "wb") as f:
            f.write(b"SQLite format 3\x00" + b"\xff" * 4000)       # right magic, garbage inside
        self.assertEqual(boot._check_db(ctx), "daily-2026-12-19.db.gz")
        self.assertEqual(sqlite3.connect(db).execute("SELECT x FROM t").fetchone(), (42,))
        self.assertTrue([n for n in os.listdir(ctx.data_dir) if n.startswith("pos.db.corrupt-")])
        self.assertTrue(any("restored" in p for p in self.fb.problems))
        self.assertIsNone(boot._check_db(ctx))                   # sound now: nothing to do

    def test_damaged_database_without_backups_starts_empty(self):
        ctx = self._ctx("main")
        os.makedirs(ctx.data_dir)
        db = os.path.join(ctx.data_dir, "pos.db")
        with open(db, "wb") as f:
            f.write(b"garbage")
        self.assertEqual(boot._check_db(ctx), "")
        self.assertFalse(os.path.exists(db))
        self.assertTrue(any("starts empty" in p for p in self.fb.problems))

    def test_space_watch_warns_once_then_again_and_clears(self):
        import threading
        fb = FakeBridge()
        bridge.attach(fb)
        try:
            values = iter([10] * 6 + [9000, 9000])
            stop = threading.Event()
            free = lambda: next(values, 9000)  # noqa: E731
            t = boot.space_watch(Ctx(), stop=stop, every=0.05, nag=0.12, free=free)
            time.sleep(0.5)
            stop.set()
            t.join(2)
        finally:
            bridge.attach(None)
        full = [p for p in fb.problems if "almost full" in p]
        self.assertGreaterEqual(len(full), 2)            # first warning, then the reminder after `nag`
        self.assertLessEqual(len(full), 3)
        self.assertTrue(any("fine again" in p for p in fb.problems))
        self.assertEqual(sum("fine again" in p for p in fb.problems), 1)

    def test_space_watch_warns_early_and_rarely(self):
        import threading
        fb = FakeBridge()
        bridge.attach(fb)
        try:
            stop = threading.Event()
            t = boot.space_watch(Ctx(), stop=stop, every=0.02, free=lambda: 700)
            time.sleep(0.3)
            stop.set()
            t.join(2)
        finally:
            bridge.attach(None)
        self.assertEqual([("filling up" in p) for p in fb.problems], [True])

    def test_a_locked_database_is_not_damaged(self):
        ctx = self._ctx("main")
        os.makedirs(ctx.data_dir)
        db = os.path.join(ctx.data_dir, "pos.db")
        c = sqlite3.connect(db, isolation_level=None)
        c.execute("CREATE TABLE t(x)")
        c.execute("BEGIN EXCLUSIVE")
        real = sqlite3.connect
        with unittest.mock.patch.object(boot.sqlite3, "connect", lambda p, timeout=0: real(p, timeout=0.1)):
            self.assertTrue(boot._quick_check(db))
        c.close()

    def test_a_register_that_took_over_is_watched_like_a_main(self):
        ctx = self._ctx("station")
        ctx.port = 8765
        self.assertEqual(boot._main_port(ctx), 0)
        ctx.station = types.SimpleNamespace(server_thread=types.SimpleNamespace(is_alive=lambda: True))
        self.assertEqual(boot._main_port(ctx), 8765)
        ctx.station.server_thread = types.SimpleNamespace(is_alive=lambda: False)
        self.assertEqual(boot._main_port(ctx), 0)
        self.assertEqual(boot._main_port(None), 0)

    def test_kitchen_finds_only_its_own_store(self):
        import pos.station_app as sa
        found = [("http://a", {"store": "s1", "epoch": "1"}), ("http://b", {"store": "s1", "epoch": "2"}),
                 ("http://c", {"store": "s2", "epoch": "9"})]
        with unittest.mock.patch.object(sa, "find_main_info", lambda timeout=2.0: found):
            self.assertEqual(boot.find_my_main("s1"), "http://b")
            self.assertEqual(boot.find_my_main("s3"), "")

    def test_housekeeping_prunes_and_caps(self):
        ctx = self._ctx("main")
        os.makedirs(os.path.join(ctx.data_dir, "logs"))
        old = time.time() - 10 * 86400
        for i in range(4):
            p = os.path.join(ctx.data_dir, f"pos-before-takeover-{i}.db")
            open(p, "w").close()
            os.utime(p, (old + i, old + i))
        stale = os.path.join(ctx.data_dir, "pax-lookup-test-1.txt")
        open(stale, "w").close()
        os.utime(stale, (old, old))
        big = os.path.join(ctx.data_dir, "logs", "freezes.log")
        with open(big, "wb") as f:
            f.write(b"x" * (3 << 20))
        self.assertIsNotNone(boot._housekeeping(ctx))
        self.assertFalse(os.path.exists(stale))
        self.assertEqual(sorted(n for n in os.listdir(ctx.data_dir) if "takeover" in n),
                         ["pos-before-takeover-2.db", "pos-before-takeover-3.db"])
        self.assertLessEqual(os.path.getsize(big), 1 << 20)


class HardeningPatchTests(unittest.TestCase):
    def test_request_handler_rejects_oversized_and_bad_bodies(self):
        class Base(http.server.BaseHTTPRequestHandler):
            def __init__(self):            # no socket: feed the request line by hand
                self.rfile = io.BytesIO(self.raw)
                self.wfile = io.BytesIO()
                self.client_address = ("127.0.0.1", 1)
                self.raw_requestline = self.rfile.readline()
                self.request_version = "HTTP/1.0"

            def log_message(self, *a):
                pass
        H = patches.harden_handler(Base)
        self.assertEqual(H.timeout, patches.HANDLER_TIMEOUT)

        def answer(raw):
            class R(H):
                pass
            R.raw = raw
            h = R()
            ok = h.parse_request()
            return ok, h.wfile.getvalue().split(b"\r\n")[0]
        self.assertEqual(answer(b"POST /api/x HTTP/1.0\r\nContent-Length: 10\r\n\r\n")[0], True)
        ok, status = answer(b"POST /api/x HTTP/1.0\r\nContent-Length: 99999999999\r\n\r\n")
        self.assertFalse(ok)
        self.assertIn(b"413", status)
        ok, status = answer(b"POST /api/x HTTP/1.0\r\nContent-Length: ten\r\n\r\n")
        self.assertFalse(ok)
        self.assertIn(b"400", status)
        # a negative length would make the release's rfile.read(length) read to EOF and hold the thread
        ok, status = answer(b"POST /api/x HTTP/1.0\r\nContent-Length: -5\r\n\r\n")
        self.assertFalse(ok)
        self.assertIn(b"400", status)
        self.assertEqual(answer(b"POST /api/x HTTP/1.0\r\nContent-Length: 0\r\n\r\n")[0], True)
        self.assertEqual(answer(b"GET /api/x HTTP/1.0\r\n\r\n")[0], True)

    def test_discovery_adds_the_subnet_broadcast(self):
        seen = {}
        f = patches._find_main_info(Ctx(), lambda timeout, udp_port, targets: seen.setdefault("t", targets))
        real = patches._subnet_broadcast
        patches._subnet_broadcast = lambda: "192.168.1.255"
        try:
            f()
        finally:
            patches._subnet_broadcast = real
        self.assertEqual(seen["t"], ["255.255.255.255", "192.168.1.255"])
        f(targets=["10.0.0.255"])
        self.assertEqual(seen["t"], ["255.255.255.255", "192.168.1.255"])   # setdefault kept the first

    def test_report_range_is_clamped(self):
        calls = []
        f = patches._report_range(Ctx(), lambda self, a, b, max_days=732: calls.append(max_days))
        f(None, "2026-01-01", "2026-12-01")
        f(None, "2026-01-01", "2026-12-01", max_days=31)
        self.assertEqual(calls, [93, 31])

    def test_big_change_log_entries_force_a_full_copy(self):
        class Log:
            enabled = True
            bumped = 0
            def bump(self): self.bumped += 1
        kept = []
        cap = patches._capture(Ctx(), lambda self, sql, args: kept.append(sql))
        log = Log()
        cap(log, "INSERT INTO t VALUES (?)", (b"x" * 10,))
        cap(log, "INSERT INTO pics VALUES (?)", {"blob": b"x" * (2 << 20)})
        self.assertEqual(kept, ["INSERT INTO t VALUES (?)"])
        self.assertEqual(log.bumped, 1)

    def test_snapshot_round_trip_streams(self):
        """The streaming snapshot and load_snapshot replace the in-memory ones and agree with each other."""
        tmp = tempfile.mkdtemp()
        src = os.path.join(tmp, "live.db")
        c = sqlite3.connect(src)
        c.execute("CREATE TABLE t(x)")
        c.execute("INSERT INTO t VALUES (7)")
        c.commit()
        c.close()
        with open(src, "rb") as f:
            raw = f.read()
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb") as g:
            g.write(raw)

        class Rep:
            path = os.path.join(tmp, "copy.db")
            lock = __import__("threading").Lock()
            conn = None
            def _open(self): self.conn = sqlite3.connect(self.path)
        load = patches._load_snapshot(Ctx(), None)
        r = Rep()
        load(r, "g1", 5, buf.getvalue())
        self.assertEqual(r.conn.execute("SELECT x FROM t").fetchone(), (7,))
        self.assertEqual(r.conn.execute("SELECT gen, seq FROM _standby_meta").fetchone(), ("g1", 5))
        with self.assertRaises(ValueError):
            load(r, "g2", 6, gzip.compress(b"hello"))

    def test_usb_warning_tells_the_tablet_steps(self):
        f = patches._backup_warnings(Ctx(), lambda self: ["No nightly backup has been made yet",
                                                         "No USB backup drive is set up. Set one up in Admin"])
        bridge.attach(None)
        self.assertEqual(f(None), ["No nightly backup has been made yet", patches.USB_HINT_PICK])

        class B:
            def backupDrivePicked(self): return True
        bridge.attach(B())
        try:
            self.assertEqual(f(None)[1], patches.USB_HINT_ADMIN)
        finally:
            bridge.attach(None)

    def test_usb_sync_asks_the_app_to_mirror(self):
        calls = []

        class B:
            def backupSync(self): calls.append("sync")
        bridge.attach(B())
        try:
            class Svc:
                def marked_id(self): return "abc"
            f = patches._sync_usb(Ctx(), lambda self: {"ok": True})
            self.assertEqual(f(Svc()), {"ok": True})
            self.assertEqual(calls, ["sync"])
        finally:
            bridge.attach(None)


class SigningCameraTests(unittest.TestCase):
    def test_main_url_is_the_stations_main_computer(self):
        class St:
            port, main = 8767, "http://192.168.1.20:8765"
        ctx = Ctx()
        old = boot._state["ctx"]
        try:
            boot._state["ctx"] = ctx
            self.assertEqual(boot.main_url(), "")                      # the main tablet itself
            p = next(x for x in patches.PATCHES if x.name == "pos.station_app.Station.open_window")
            p.factory(ctx, None)(St())
            self.assertEqual(boot.main_url(), "http://192.168.1.20:8765")
        finally:
            boot._state["ctx"] = old

    def test_a_restarted_server_takes_the_secure_port_over(self):
        log = []

        class Srv:
            def __init__(self, n): self.n = n
            def shutdown(self): log.append(("shutdown", self.n))
            def server_close(self): log.append(("close", self.n))
        made = iter([Srv(1), Srv(2)])
        p = next(x for x in patches.PATCHES if x.name == "pos.securecam.serve")
        serve = p.factory(Ctx(), lambda *a: next(made))
        serve("h", "f", 8765)
        self.assertEqual(log, [])
        serve("h", "f", 8765)
        self.assertEqual(log, [("shutdown", 1), ("close", 1)])


@unittest.skipUnless(shutil.which("node"), "needs node")
class PageScriptTests(unittest.TestCase):
    def test_page_script_runs_on_the_oldest_supported_browser(self):
        """assets/ares-page.js isn't rewritten by the import: it must be plain ES5 as it is."""
        path = os.path.join(HERE, "..", "app", "src", "main", "assets", "ares-page.js")
        with open(path, encoding="utf-8") as f:
            js = f.read()
        self.assertNotIn("</script", js)                               # MainActivity puts it in an inline <script>
        self.assertNotRegex(js, r"=>|`|\\b(let|const|class|async|await)\\s|\\?\\.\\w")
        r = subprocess.run(["node", "--check", path], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


@unittest.skipUnless(os.environ.get("ARES_RELEASE"), "set ARES_RELEASE to a folder holding a release's pos/")
class RealReleaseTests(unittest.TestCase):
    def test_release_matches_and_main_server_starts(self):
        _forget_pos()
        sys.path.insert(0, os.environ["ARES_RELEASE"])
        self.assertEqual(patches.check(), [])
        from android_platform import boot
        home = tempfile.mkdtemp()
        fb = FakeBridge()
        r = json.loads(boot.start(json.dumps({"mode": "main", "home": home, "port": 18799}), fb))
        self.assertEqual(r["problems"], [])
        for _ in range(100):
            try:
                with urllib.request.urlopen("http://127.0.0.1:18799/api/license", timeout=1) as x:
                    self.assertEqual(x.status, 200)
                    break
            except OSError:
                time.sleep(0.2)
        else:
            self.fail("server did not answer")
        self.assertTrue(os.path.isfile(os.path.join(home, "data", "pos.db")))
        st = json.loads(boot.status())
        self.assertTrue(st["running"])
        self.assertEqual(st["restarts"], 0)
        self.assertTrue(os.path.isfile(os.path.join(home, "data", "logs", "python.log")))
        # an upload bigger than the tablet can hold is refused before it is read
        req = urllib.request.Request("http://127.0.0.1:18799/api/license", data=b"{}", method="POST",
                                     headers={"Content-Length": str(100 << 20), "Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("oversized body accepted")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 413)


if __name__ == "__main__":
    unittest.main()
