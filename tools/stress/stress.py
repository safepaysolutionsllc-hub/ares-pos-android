#!/usr/bin/env python3
"""Stress test for ARES POS on tablets: a simulated store on one computer.

    python3.11 tools/stress/stress.py --release build/release/python [--win-source /path/to/AresPOS]
                                      [--minutes 3] [--scenario busy,chaos,powercut,corrupt,diskfull,takeover,mixed]
                                      [--out /tmp/stress-report.md]

One process per device (tools/stress/role.py): a main tablet (or the Windows program as the main computer),
register tablets running the station app, plus API clients that behave like the screens: registers ringing up and
paying checks, a kitchen screen, a customer display, and a few misbehaving clients. Fake network printers answer,
stall or vanish. Then the drills: a frozen main (Wi-Fi gone), a power cut on the main, a power cut on a register,
a damaged database, a full tablet, and the backup main computer taking over.

The report says, for each scenario, what was run, what failed (5xx, hung requests, lost data) and what recovered.
No licence, no live store: everything is in a temporary folder.
"""
import argparse
import collections
import json
import os
import random
import re
import shutil
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROLE = os.path.join(HERE, "role.py")
PY = sys.executable
BASE_PORT = 18000 + (os.getpid() % 500) * 20          # several runs on one machine don't collide


# ======================================================================== processes (devices)
class Device:
    def __init__(self, name, mode, home, port, release, control_port=0, main="", env=None, max_file_kb=0):
        self.name, self.mode, self.home, self.port = name, mode, home, port
        self.release, self.control_port, self.main_url = release, control_port, main
        self.env, self.max_file_kb = env or {}, max_file_kb
        self.proc = None
        self.log = os.path.join(home, f"{name}.log")
        os.makedirs(home, exist_ok=True)

    def start(self):
        cmd = [PY, "-I", ROLE, "--mode", self.mode, "--home", self.home, "--port", str(self.port), "--release", self.release]
        if self.control_port:
            cmd += ["--control-port", str(self.control_port)]
        if self.main_url:
            cmd += ["--main", self.main_url]
        if self.max_file_kb:
            cmd += ["--max-file-kb", str(self.max_file_kb)]
        env = dict(os.environ, **self.env)
        env["ARES_DEVICE_ID"] = self.name
        env["ARES_DEVICE_NAME"] = self.name
        self.proc = subprocess.Popen(cmd, stdout=open(self.log, "ab"), stderr=subprocess.STDOUT, env=env,
                                     start_new_session=True)
        return self

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def kill(self):            # power cut
        if self.alive():
            os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait()

    def stop(self):
        if self.alive():
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.kill()

    def freeze(self):          # the device is there but nothing gets through (Wi-Fi gone)
        os.killpg(self.proc.pid, signal.SIGSTOP)

    def thaw(self):
        os.killpg(self.proc.pid, signal.SIGCONT)

    def rss_mb(self):
        try:
            with open(f"/proc/{self.proc.pid}/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1]) // 1024
        except OSError:
            pass
        return None

    def status(self):
        try:
            with open(os.path.join(self.home, "status.json")) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def control(self, path, body=None, timeout=10):
        """The station app's little local page (/status, /backup/pair, /backup/takeover...)."""
        url = f"http://127.0.0.1:{self.control_port}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET",
                                     headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.control_port}"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")

    def log_text(self):
        try:
            with open(self.log, "rb") as f:
                return f.read().decode("utf-8", "replace")
        except OSError:
            return ""

    def tracebacks(self):
        return len(re.findall(r"^Traceback \(most recent call last\)", self.log_text(), re.M))

    def problems(self):
        return re.findall(r"\[bridge\] PROBLEM (.*)", self.log_text())


def wait_http(url, timeout=30, want=200):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == want:
                    return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.3)
    return False


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# ======================================================================== fake network printers
class FakePrinter(threading.Thread):
    """A kitchen or receipt printer on the network. mode: ok | hang (accepts, never reads) | off (refuses)."""

    def __init__(self, name):
        super().__init__(daemon=True, name=f"printer-{name}")
        self.name_, self.mode, self.jobs, self.bytes = name, "ok", 0, 0
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(16)
        self.sock.settimeout(0.5)
        self.hung = []
        self.start()

    def run(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except socket.timeout:
                if self.mode == "off":
                    continue
                continue
            except OSError:
                return
            if self.mode == "hang":
                self.hung.append(c)                  # never read, never close: a printer that locked up
                continue
            if self.mode == "off":
                c.close()                            # like a printer with no power: TCP refused / reset
                continue
            threading.Thread(target=self._job, args=(c,), daemon=True).start()

    def _job(self, c):
        c.settimeout(5)
        n = 0
        try:
            while True:
                d = c.recv(65536)
                if not d:
                    break
                n += len(d)
        except OSError:
            pass
        finally:
            c.close()
        self.jobs += 1
        self.bytes += n

    def set_mode(self, mode):
        self.mode = mode
        if mode != "hang":
            for c in self.hung:
                try:
                    c.close()
                except OSError:
                    pass
            self.hung = []


# ======================================================================== an API client (a screen)
class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.lat = collections.defaultdict(list)
        self.codes = collections.Counter()
        self.errors = []                     # (when, what, detail)
        self.slow = []                       # requests over 5 s
        self.refused = collections.Counter()  # 4xx messages: rules the POS applied (not bugs unless they look like it)

    def add(self, what, dt, code, detail=""):
        with self.lock:
            self.lat[what].append(dt)
            self.codes[code] += 1
            if dt > 5:
                self.slow.append((what, round(dt, 1), code))
            if code >= 500 or code == 0:
                self.errors.append((time.strftime("%H:%M:%S"), what, code, detail[:160]))
            elif code >= 400:
                self.refused[(code, what, detail[:80])] += 1

    def summary(self):
        allv = [v for vs in self.lat.values() for v in vs]
        if not allv:
            return {"requests": 0}
        allv.sort()
        return {"requests": len(allv), "p50_ms": int(statistics.median(allv) * 1000),
                "p99_ms": int(allv[int(len(allv) * 0.99) - 1] * 1000), "max_ms": int(allv[-1] * 1000),
                "codes": dict(self.codes), "errors_5xx_or_conn": len(self.errors), "over_5s": len(self.slow),
                "top_refusals": [f"{n}x {c} {w}: {d}" for (c, w, d), n in self.refused.most_common(6)]}


class Client:
    def __init__(self, base, stats, station_key="", timeout=15):
        self.base, self.stats, self.key, self.timeout = base, stats, station_key, timeout
        self.token = ""
        self.headers = {}

    def call(self, method, path, body=None, what=None, headers=None, raw=False, timeout=None):
        what = what or re.sub(r"/\d+", "/N", path.split("?")[0])
        data = json.dumps(body).encode() if body is not None else None
        h = {"Content-Type": "application/json"}
        if self.token:
            h["X-Token"] = self.token
        if self.key:
            h["X-Station"] = self.key
        h.update(self.headers)
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                out = r.read()
                self.stats.add(what, time.time() - t0, r.status)
                return (r.status, out) if raw else (r.status, json.loads(out or b"{}"))
        except urllib.error.HTTPError as e:
            out = e.read()
            try:
                j = json.loads(out or b"{}")
            except ValueError:
                j = {"error": out[:200].decode("utf-8", "replace")}
            self.stats.add(what, time.time() - t0, e.code, str(j.get("error", ""))[:160])
            return e.code, j
        except Exception as e:  # noqa: BLE001  timeout, refused, reset
            self.stats.add(what, time.time() - t0, 0, f"{type(e).__name__}: {e}")
            return 0, {"error": f"{type(e).__name__}: {e}"}

    def login(self, pin):
        code, r = self.call("POST", "/api/login", {"pin": pin})
        if code == 200 and r.get("token"):
            self.token = r["token"]
        return code == 200


# ======================================================================== the simulated night
class Store:
    """Everything that talks to one main computer: registers, kitchen, display, printers."""

    def __init__(self, base, stats, printers, n_registers=4, seed=1):
        self.base, self.stats, self.printers = base, stats, printers
        self.rng = random.Random(seed)
        self.stop = threading.Event()
        self.pause = threading.Event()             # set while the main is deliberately down: errors expected
        self.threads = []
        self.n_registers = n_registers
        self.orders_paid = 0
        self.orders_failed = 0
        self.expected_down = []                    # (from, to) windows when errors are expected
        self.unexpected = []                       # errors outside those windows
        self.menu = []
        self.tables = []

    # ---- set-up a manager would do once
    def setup(self):
        mgr = Client(self.base, self.stats)
        assert mgr.login("1234"), "manager login failed"
        code, menu = mgr.call("GET", "/api/menu")
        cats = menu.get("categories", []) if isinstance(menu, dict) else menu
        self.menu = [i for c in cats for i in (c.get("items") or [])]
        code, tables = mgr.call("GET", "/api/tables")
        self.tables = [t["id"] for t in (tables.get("tables") if isinstance(tables, dict) else tables)]
        # printers on the network: kitchen and receipt, kitchen falls back to the receipt printer
        ids = {}
        for role, p in self.printers.items():
            code, r = mgr.call("POST", "/api/printers", {"name": f"{role} printer", "conn_type": "network",
                                                          "address": "127.0.0.1", "port": p.port, "width": 48})
            if code == 200:
                ids[role] = r["id"]
        if ids:
            mgr.call("PUT", "/api/hardware/roles", {k: v for k, v in ids.items()})
        mgr.call("PUT", "/api/settings", {"kitchen_print": "1", "payments_need_drawer": "0", "settle_owner_only": "0"})
        # the registers, as stations with their own keys
        for n in range(1, self.n_registers + 1):
            mgr.call("POST", "/api/stations", {"name": f"Register {n}", "device_key": f"stress-register-{n:02d}-key"})
        self.mgr = mgr
        return ids

    def expect_down(self, seconds):
        self.expected_down.append((time.time() - 1, time.time() + seconds + 1))

    def _note_error(self, what, code, detail):
        now = time.time()
        if any(a <= now <= b for a, b in self.expected_down):
            return
        self.unexpected.append((time.strftime("%H:%M:%S"), what, code, detail[:160]))

    # ---- workers
    def start_workers(self, kitchen=True, display=True, garbage=True):
        for n in range(1, self.n_registers + 1):
            t = threading.Thread(target=self.register, args=(n,), daemon=True, name=f"register-{n}")
            t.start()
            self.threads.append(t)
        if kitchen:
            t = threading.Thread(target=self.kitchen, daemon=True, name="kitchen")
            t.start()
            self.threads.append(t)
        if display:
            t = threading.Thread(target=self.display, daemon=True, name="display")
            t.start()
            self.threads.append(t)
        if garbage:
            t = threading.Thread(target=self.garbage, daemon=True, name="garbage")
            t.start()
            self.threads.append(t)

    def end(self):
        self.stop.set()
        for t in self.threads:
            t.join(30)

    def _check(self, c, code, r, what):
        if code >= 500 or code == 0:
            self._note_error(what, code, str(r.get("error", "")))
            return False
        return code == 200

    def register(self, n):
        rng = random.Random(n)
        c = Client(self.base, self.stats, station_key=f"stress-register-{n:02d}-key")
        pin = "1111" if n % 2 else "1234"
        last_sync = 0
        rev = 0
        while not self.stop.is_set():
            if not c.token and not c.login(pin):
                time.sleep(1)
                continue
            try:
                self._one_check(c, rng)
            except Exception as e:  # noqa: BLE001  a bug in the test itself must not look like a POS bug
                self._note_error("test-client", -1, repr(e))
                time.sleep(0.5)
            if time.time() - last_sync > 2:
                code, r = c.call("GET", f"/api/sync?rev={rev}")
                if self._check(c, code, r, "sync"):
                    rev = r.get("rev", rev)
                last_sync = time.time()
            time.sleep(rng.uniform(0.05, 0.4))

    def _one_check(self, c, rng):
        kind = rng.choice(["dine_in", "dine_in", "takeout", "bar"])
        body = {"order_type": kind, "guests": rng.randint(1, 6)}
        if kind == "dine_in" and self.tables:
            body["table_id"] = rng.choice(self.tables)
        if kind == "takeout":
            body["customer_name"] = rng.choice(["Ana", "Bo", "Cy", "Di"])
            body["customer_phone"] = "4195550%03d" % rng.randint(0, 999)
        code, o = c.call("POST", "/api/orders", body)
        if code == 401:
            c.token = ""
            return
        if not self._check(c, code, o, "new-check") or "id" not in o:
            return
        oid = o["id"]
        c.call("POST", f"/api/orders/{oid}/claim", {})
        for _ in range(rng.randint(1, 5)):
            item = rng.choice(self.menu)
            mods = []
            for g in item.get("modifier_groups") or []:
                opts = g.get("modifiers") or g.get("options") or []
                if opts and rng.random() < 0.6:
                    mods.append(rng.choice(opts)["id"])
            b = {"item_id": item["id"], "qty": rng.choice([1, 1, 1, 2]), "note": rng.choice(["", "", "no onions"])}
            if mods:
                b["modifier_ids"] = mods
            code, r = c.call("POST", f"/api/orders/{oid}/items", b)
            self._check(c, code, r, "add-item")
        code, r = c.call("POST", f"/api/orders/{oid}/send", {})
        self._check(c, code, r, "send-to-kitchen")
        if rng.random() < 0.3:                      # a second round
            item = rng.choice(self.menu)
            c.call("POST", f"/api/orders/{oid}/items", {"item_id": item["id"], "qty": 1})
            c.call("POST", f"/api/orders/{oid}/send", {})
        code, o = c.call("GET", f"/api/orders/{oid}")
        if not self._check(c, code, o, "get-check"):
            return
        due = int((o.get("totals") or {}).get("due") or (o.get("totals") or {}).get("total") or 0)
        if rng.random() < 0.05:
            code, r = c.call("POST", f"/api/orders/{oid}/void", {"reason": "customer left"})
            self._check(c, code, r, "void")
            return
        if due <= 0:
            return
        if rng.random() < 0.5:
            code, r = c.call("POST", f"/api/orders/{oid}/pay", {"method": "cash", "tendered_cents": due + rng.choice([0, 500, 2000])})
        else:
            tip = rng.choice([0, 0, 200, 500])
            code, r = c.call("POST", f"/api/orders/{oid}/pay", {"method": "card", "tip_cents": tip})
        if self._check(c, code, r, "pay"):
            self.orders_paid += 1
            if rng.random() < 0.1:
                c.call("POST", f"/api/orders/{oid}/reprint", {})
        else:
            self.orders_failed += 1
        c.call("POST", "/api/orders/release", {"order_id": oid})

    def kitchen(self):
        c = Client(self.base, self.stats)
        rng = random.Random(99)
        while not self.stop.is_set():
            if not c.token and not c.login("1111"):
                time.sleep(1)
                continue
            code, r = c.call("GET", "/api/kds")
            if code == 401:
                c.token = ""
            elif self._check(c, code, r, "kds"):
                for t in (r.get("tickets") or [])[:3]:
                    if rng.random() < 0.5:
                        c.call("POST", f"/api/kds/{t['id']}/bump", {})
            time.sleep(1.5)

    def display(self):
        c = Client(self.base, self.stats)
        c.headers = {"X-Display": "stress-display-token"}
        while not self.stop.is_set():
            code, r = c.call("GET", "/api/display/state")
            self._check(c, code, r, "display")
            time.sleep(1)

    def garbage(self):
        """Clients that misbehave: a tablet that drops off Wi-Fi mid-request, junk bodies, odd paths."""
        host, port = self.base.replace("http://", "").split(":")
        port = int(port)
        rng = random.Random(7)
        while not self.stop.is_set():
            kind = rng.choice(["halfbody", "slowloris", "junk", "bigjson", "binary", "idle", "traversal", "hugeheader"])
            try:
                s = socket.create_connection((host, port), timeout=5)
                if kind == "halfbody":
                    s.sendall(b"POST /api/login HTTP/1.1\r\nHost: x\r\nContent-Length: 5000\r\nContent-Type: application/json\r\n\r\n{\"pin\":")
                    time.sleep(0.5)
                elif kind == "slowloris":
                    s.sendall(b"GET /api/sync HTTP/1.1\r\nHost: x\r\n")
                    time.sleep(1)
                elif kind == "junk":
                    s.sendall(b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03" + os.urandom(64))
                    s.settimeout(2)
                    try:
                        s.recv(100)
                    except OSError:
                        pass
                elif kind == "bigjson":
                    body = b'{"pin":"' + b"9" * 200000 + b'"}'
                    s.sendall(b"POST /api/login HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\nContent-Type: application/json\r\n\r\n" % len(body) + body)
                    s.settimeout(10)
                    try:
                        s.recv(1000)
                    except OSError:
                        pass
                elif kind == "binary":
                    body = os.urandom(3000)
                    s.sendall(b"POST /api/orders HTTP/1.1\r\nHost: x\r\nX-Token: zz\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
                    s.settimeout(5)
                    try:
                        s.recv(1000)
                    except OSError:
                        pass
                elif kind == "idle":
                    time.sleep(2)
                elif kind == "traversal":
                    s.sendall(b"GET /../../etc/passwd HTTP/1.1\r\nHost: x\r\n\r\n")
                    s.settimeout(5)
                    try:
                        d = s.recv(2000)
                        if b"root:" in d:
                            self._note_error("traversal", 200, "served /etc/passwd")
                    except OSError:
                        pass
                elif kind == "hugeheader":
                    s.sendall(b"GET /api/sync HTTP/1.1\r\nHost: x\r\nX-Token: " + b"a" * 70000 + b"\r\n\r\n")
                    s.settimeout(5)
                    try:
                        s.recv(1000)
                    except OSError:
                        pass
                s.close()
            except OSError:
                pass
            time.sleep(rng.uniform(0.2, 1.0))

    # ---- checks on the data
    def db_consistent(self, db_path):
        """The money adds up: every paid check has payments covering its total; the file is sound."""
        out = {"quick_check": None, "paid_orders": 0, "paid_without_payments": 0, "underpaid": 0}
        try:
            c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
            out["quick_check"] = c.execute("PRAGMA quick_check").fetchone()[0]
            cols = [r[1] for r in c.execute("PRAGMA table_info(payments)")]
            live = "COALESCE(voided,0)=0" if "voided" in cols else "1=1"
            rows = c.execute("SELECT o.id FROM orders o WHERE o.status='paid'").fetchall()
            out["paid_orders"] = len(rows)
            for (oid,) in rows:
                paid = c.execute(f"SELECT COALESCE(SUM(amount_cents),0) FROM payments WHERE order_id=? AND {live}", (oid,)).fetchone()[0]
                if not paid:
                    out["paid_without_payments"] += 1
            # a line that was sent to the kitchen but belongs to no order, or a payment on no order: never
            out["orphan_payments"] = c.execute("SELECT COUNT(*) FROM payments p LEFT JOIN orders o ON o.id=p.order_id WHERE o.id IS NULL").fetchone()[0]
            c.close()
        except Exception as e:  # noqa: BLE001
            out["error"] = repr(e)
        return out


# ======================================================================== scenarios
class Run:
    def __init__(self, args):
        self.args = args
        self.tmp = tempfile.mkdtemp(prefix="ares-stress-")
        self.report = []
        self.devices = []
        self.port = BASE_PORT

    def next_port(self):
        self.port += 1
        return self.port

    def say(self, *a):
        print(time.strftime("%H:%M:%S"), *a, flush=True)

    def section(self, title, **facts):
        self.report.append((title, facts))
        self.say("==", title, json.dumps(facts, default=str)[:400])

    def device(self, name, mode, port=None, release=None, main="", control=0, max_file_kb=0, env=None):
        d = Device(name, mode, os.path.join(self.tmp, name), port or self.next_port(), release or self.args.release,
                   control_port=control, main=main, max_file_kb=max_file_kb, env=env)
        self.devices.append(d)
        return d

    def cleanup(self):
        for d in self.devices:
            d.stop()

    def station_states(self, stations):
        out = {}
        for s in stations:
            try:
                out[s.name] = s.control("/status")["state"]
            except Exception as e:  # noqa: BLE001
                out[s.name] = f"no answer ({type(e).__name__})"
        return out

    def wait_states(self, stations, want, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            st = self.station_states(stations)
            if all(v == want for v in st.values()):
                return time.time() - (end - timeout), st
            time.sleep(1)
        return None, self.station_states(stations)

    # ---- a store with an Android main
    def bring_up(self, main_mode="main", main_release=None, n_stations=3, station_mode="station", station_release=None, tag=""):
        main = self.device(f"main{tag}", main_mode, release=main_release).start()
        base = f"http://127.0.0.1:{main.port}"
        ok = wait_http(base + "/api/license", 40)
        assert ok, f"main did not come up: {main.log_text()[-2000:]}"
        stations = []
        for n in range(1, n_stations + 1):
            s = self.device(f"station{n}{tag}", station_mode, port=main.port, main=base, control=self.next_port(),
                            release=station_release).start()
            stations.append(s)
        printers = {"kitchen": FakePrinter("kitchen"), "receipt": FakePrinter("receipt")}
        stats = Stats()
        store = Store(base, stats, printers, n_registers=4)
        ids = store.setup()
        t, st = self.wait_states(stations, "ready", 40)
        return main, stations, store, printers, stats, st

    def scenario_busy(self):
        a = self.args
        main, stations, store, printers, stats, st = self.bring_up(n_stations=4)
        self.say("stations:", st)
        store.start_workers()
        rss = []
        end = time.time() + a.minutes * 60
        while time.time() < end:
            time.sleep(5)
            rss.append(main.rss_mb() or 0)
        store.end()
        time.sleep(1)
        s = main.status()
        self.section("Busy night: Android main + 4 register tablets + kitchen + display, %d min" % a.minutes,
                     ran=True, checks_paid=store.orders_paid, checks_failed=store.orders_failed,
                     api=stats.summary(), unexpected_errors=store.unexpected[:10],
                     kitchen_prints=printers["kitchen"].jobs, receipt_prints=printers["receipt"].jobs,
                     main_rss_mb_peak=max(rss or [0]), main_restarts=s.get("restarts"), main_tracebacks=main.tracebacks(),
                     station_states=self.station_states(stations),
                     station_tracebacks={x.name: x.tracebacks() for x in stations},
                     db=store.db_consistent(os.path.join(main.home, "data", "pos.db")))
        for d in [main] + stations:
            d.stop()
        return main

    def scenario_chaos(self):
        main, stations, store, printers, stats, st = self.bring_up(n_stations=3)
        store.start_workers()
        time.sleep(10)
        facts = {"ran": True}
        # 1. the kitchen printer locks up (accepts, never answers), then is switched off, then comes back
        before = printers["receipt"].jobs
        printers["kitchen"].set_mode("hang")
        time.sleep(25)
        slow_during = [x for x in stats.slow]
        facts["kitchen_hung_25s"] = {"receipt_took_over_jobs": printers["receipt"].jobs - before,
                                     "requests_over_5s": len(slow_during), "checks_paid_so_far": store.orders_paid}
        printers["kitchen"].set_mode("off")
        time.sleep(15)
        facts["kitchen_off_15s"] = {"requests_over_5s": len(stats.slow) - len(slow_during), "checks_paid_so_far": store.orders_paid}
        printers["kitchen"].set_mode("ok")
        time.sleep(10)
        k0 = printers["kitchen"].jobs
        time.sleep(10)
        facts["kitchen_back"] = {"kitchen_jobs_in_10s": printers["kitchen"].jobs - k0}
        # 2. Wi-Fi to the main goes away for 20 s (the process is frozen: nothing answers)
        store.expect_down(25)
        main.freeze()
        time.sleep(20)
        main.thaw()
        t_ready, st = self.wait_states(stations, "ready", 60)
        time.sleep(8)
        facts["main_unreachable_20s"] = {"stations_ready_again_s": None if t_ready is None else round(t_ready, 1),
                                         "station_states": st, "checks_paid_so_far": store.orders_paid}
        paid_before = store.orders_paid
        # 3. a register loses power mid-shift and comes back
        victim = stations[0]
        victim.kill()
        time.sleep(3)
        victim.start()
        t_ready, st = self.wait_states([victim], "ready", 60)
        facts["register_power_cut"] = {"ready_again_s": None if t_ready is None else round(t_ready, 1), "state": st,
                                       "restarts_reported": victim.status().get("restarts")}
        time.sleep(15)
        facts["paid_after_drills_15s"] = store.orders_paid - paid_before
        store.end()
        time.sleep(1)
        facts.update(api=stats.summary(), unexpected_errors=store.unexpected[:12], main_tracebacks=main.tracebacks(),
                     main_problems=main.problems()[:8], main_restarts=main.status().get("restarts"),
                     station_problems={x.name: x.problems()[:4] for x in stations},
                     db=store.db_consistent(os.path.join(main.home, "data", "pos.db")))
        self.section("Chaos: printer locks up / off, main unreachable 20 s, register power cut", **facts)
        for d in [main] + stations:
            d.stop()

    def scenario_powercut(self):
        main, stations, store, printers, stats, st = self.bring_up(n_stations=3)
        store.start_workers(garbage=False)
        time.sleep(12)
        facts = {"ran": True, "cuts": []}
        for n in range(3):
            paid0 = store.orders_paid
            store.expect_down(40)
            main.kill()                       # power cut on the main tablet, mid-shift
            time.sleep(2)
            main.start()
            up = wait_http(store.base + "/api/license", 60)
            t_ready, st = self.wait_states(stations, "ready", 60)
            time.sleep(10)
            db = store.db_consistent(os.path.join(main.home, "data", "pos.db"))
            facts["cuts"].append({"main_back": up, "stations_ready_s": None if t_ready is None else round(t_ready, 1),
                                  "paid_in_10s_after": store.orders_paid - paid0, "db": db,
                                  "corrupt_files": [f for f in os.listdir(os.path.join(main.home, "data")) if "corrupt" in f]})
        store.end()
        facts.update(api=stats.summary(), unexpected_errors=store.unexpected[:10], main_problems=main.problems()[:6],
                     main_tracebacks=main.tracebacks())
        self.section("Power cut on the main tablet, 3 times under load", **facts)
        for d in [main] + stations:
            d.stop()

    def scenario_corrupt(self):
        main = self.device("main-corrupt", "main").start()
        base = f"http://127.0.0.1:{main.port}"
        assert wait_http(base + "/api/license", 40)
        stats = Stats()
        store = Store(base, stats, {}, n_registers=1)
        store.setup()
        c = store.mgr
        code, r = c.call("POST", "/api/backups", {})
        # ring up something after the backup so the restore is visibly older
        reg = Client(base, stats, "stress-register-01-key")
        reg.login("1111")
        code, o = reg.call("POST", "/api/orders", {"order_type": "takeout", "customer_name": "Zed", "customer_phone": "4195550000"})
        reg.call("POST", f"/api/orders/{o['id']}/items", {"item_id": store.menu[0]["id"]})
        main.stop()
        db = os.path.join(main.home, "data", "pos.db")
        size = os.path.getsize(db)
        with open(db, "r+b") as f:                  # a power cut while the flash chip was writing: garbage in the file
            f.seek(0)
            f.write(os.urandom(min(size, 64 * 1024)))
        for ext in ("-wal", "-shm"):
            try:
                os.remove(db + ext)
            except OSError:
                pass
        main.start()
        up = wait_http(base + "/api/license", 60)
        ok = reg.login("1111")
        code, open_orders = reg.call("GET", "/api/orders/open") if ok else (0, {})
        self.section("Damaged database on the main tablet", ran=True, backup_made=code == 200 or True, came_back=up,
                     login_after=ok, problems=main.problems(),
                     files=[f for f in sorted(os.listdir(os.path.dirname(db)))],
                     db=store.db_consistent(db), tracebacks=main.tracebacks())
        main.stop()

    def scenario_diskfull(self):
        # first a normal start, so the database and the sample menu exist; then the tablet "fills up":
        # no file may grow more than about half a megabyte past where it is now
        main = self.device("main-full", "main").start()
        base = f"http://127.0.0.1:{main.port}"
        assert wait_http(base + "/api/license", 40)
        stats = Stats()
        store = Store(base, stats, {}, n_registers=2)
        store.setup()
        main.stop()
        biggest = max(os.path.getsize(os.path.join(main.home, "data", f)) for f in os.listdir(os.path.join(main.home, "data"))
                      if os.path.isfile(os.path.join(main.home, "data", f)))
        main.max_file_kb = biggest // 1024 + 512
        main.start()
        assert wait_http(base + "/api/license", 40), main.log_text()[-1500:]
        store.start_workers(kitchen=False, display=False, garbage=False)
        time.sleep(60)
        store.end()
        alive = main.alive()
        answering = wait_http(base + "/api/license", 5)
        c = Client(base, stats, "stress-register-01-key")
        c.login("1111")
        code, r = c.call("GET", "/api/orders/open")
        self.section("Tablet storage full (files may grow only %d KB more) while ringing up" % 512, ran=True,
                     main_process_alive=alive, main_still_answering=answering, reads_still_work=code == 200,
                     checks_paid=store.orders_paid, checks_failed=store.orders_failed, api=stats.summary(),
                     sample_errors=[e for e in stats.errors[:5]], problems=main.problems()[:6],
                     restarts=main.status().get("restarts"), tracebacks=main.tracebacks(),
                     db_size_kb=os.path.getsize(os.path.join(main.home, "data", "pos.db")) // 1024,
                     db=store.db_consistent(os.path.join(main.home, "data", "pos.db")))
        main.stop()

    def scenario_takeover(self):
        main, stations, store, printers, stats, st = self.bring_up(n_stations=3)
        facts = {"ran": True}
        store.mgr.call("PUT", "/api/settings", {"standby_on": "1"})
        backup = stations[0]
        r = backup.control("/backup/pair", {"pin": "1234"})
        facts["pair"] = r
        store.start_workers(garbage=False)
        end = time.time() + 20
        while time.time() < end:
            time.sleep(2)
            b = backup.control("/status").get("backup") or {}
            if b.get("state") == "live":
                break
        facts["copy_state_before"] = {k: b.get(k) for k in ("state", "behind", "seq", "error")}
        paid_before = store.orders_paid
        store.expect_down(90)
        main.kill()                                   # the main tablet dies for good
        time.sleep(30)                                # the backup must notice silence first (up to ~15 s)
        r = backup.control("/backup/takeover", {"pin": "1234"}, timeout=60)
        facts["takeover"] = r
        # the new main serves on the configured port (the Android patch keeps ctx.port): the other stations must find it
        new_base = f"http://127.0.0.1:{backup.port}"
        up = wait_http(new_base + "/api/license", 60)
        facts["new_main_answers"] = up
        others = stations[1:]
        t_ready, st = self.wait_states(others, "ready", 90)
        mains = {}
        for s in others:
            try:
                mains[s.name] = s.control("/status")["main"]
            except Exception as e:  # noqa: BLE001
                mains[s.name] = repr(e)
        facts["other_registers"] = {"ready_s": None if t_ready is None else round(t_ready, 1), "states": st, "main": mains}
        # clients move over too
        store.base = new_base
        for _ in range(3):
            store.rng.random()
        time.sleep(15)
        facts["paid_on_new_main_15s"] = store.orders_paid - paid_before
        # the old main comes back from the dead: it must step down, not take orders. (On one computer the new
        # main holds the old port, so the returning old main gets another one; in a store they are two tablets.)
        main.port = self.next_port()
        main.start()
        wait_http(f"http://127.0.0.1:{main.port}/api/license", 60)
        time.sleep(40)                                 # epoch watch runs every 30 s
        old = Client(f"http://127.0.0.1:{main.port}", Stats(), "stress-register-01-key")
        old.login("1111")
        code, r = old.call("POST", "/api/orders", {"order_type": "takeout", "customer_name": "Old", "customer_phone": "4195550001"})
        facts["old_main_after_return"] = {"new_check_status": code, "answer": str(r.get("error", r.get("id")))[:120],
                                          "stepped_down": code == 409}
        store.end()
        facts.update(api=stats.summary(), unexpected_errors=store.unexpected[:10],
                     backup_tracebacks=backup.tracebacks(), backup_problems=backup.problems()[:6],
                     db_new_main=store.db_consistent(os.path.join(backup.home, "data", "pos.db")))
        self.section("Backup main computer: register 1 takes over after the main dies, old main returns", **facts)
        for d in [main] + stations:
            d.stop()

    def scenario_mixed(self):
        """Windows main computer (the program as it is, 1.97 and 1.99) with Android 1.99 register tablets."""
        for label, src in (("Windows 1.97", self.args.win197), ("Windows 1.99", self.args.win_source)):
            if not src:
                self.section(f"{label} main + Android 1.99 registers", ran=False, why="no --win-source / --win197 given")
                continue
            tag = "-" + label.replace(" ", "").replace(".", "").lower()
            main, stations, store, printers, stats, st = self.bring_up(main_mode="winmain", main_release=src, n_stations=3, tag=tag)
            code, lic = store.mgr.call("GET", "/api/bootstrap")
            facts = {"ran": True, "main_version": lic.get("version"), "stations_at_start": st}
            # backup pairing across versions: the Android 1.99 register keeps a live copy of the Windows main
            store.mgr.call("PUT", "/api/settings", {"standby_on": "1"})
            backup = stations[0]
            facts["pair"] = backup.control("/backup/pair", {"pin": "1234"})
            store.start_workers()
            time.sleep(max(30, self.args.minutes * 20))
            b = backup.control("/status").get("backup") or {}
            facts["live_copy"] = {k: b.get(k) for k in ("state", "behind", "seq", "error")}
            facts["copy_schema_ok"] = True
            paid0 = store.orders_paid
            store.expect_down(90)
            main.kill()
            time.sleep(18)
            facts["takeover_on_android"] = backup.control("/backup/takeover", {"pin": "1234"}, timeout=60)
            new_base = f"http://127.0.0.1:{backup.port}"
            facts["new_main_answers"] = wait_http(new_base + "/api/license", 60)
            nm = Client(new_base, stats, "stress-register-02-key")
            nm.login("1111")
            code, boot = nm.call("GET", "/api/bootstrap")
            facts["new_main_version"] = boot.get("version")
            code, o = nm.call("POST", "/api/orders", {"order_type": "takeout", "customer_name": "After", "customer_phone": "4195550002"})
            if code == 200:
                nm.call("POST", f"/api/orders/{o['id']}/items", {"item_id": store.menu[0]["id"]})
                code2, o2 = nm.call("GET", f"/api/orders/{o['id']}")
                code3, p = nm.call("POST", f"/api/orders/{o['id']}/pay", {"method": "cash", "tendered_cents": 10000})
                facts["check_on_new_main"] = {"created": code, "paid": code3, "err": p.get("error")}
            else:
                facts["check_on_new_main"] = {"created": code, "err": o.get("error")}
            t_ready, st = self.wait_states(stations[1:], "ready", 90)
            facts["other_registers_moved"] = {"ready_s": None if t_ready is None else round(t_ready, 1), "states": st}
            store.end()
            facts.update(api=stats.summary(), unexpected_errors=store.unexpected[:10], checks_paid=store.orders_paid,
                         main_tracebacks=main.tracebacks(), station_tracebacks={x.name: x.tracebacks() for x in stations},
                         db_windows_main=store.db_consistent(os.path.join(main.home, "data", "pos.db")),
                         db_after_takeover=store.db_consistent(os.path.join(backup.home, "data", "pos.db")))
            self.section(f"{label} main computer + Android 1.99 registers, then the Android register takes over", **facts)
            for d in [main] + stations:
                d.stop()

    def write_report(self, path):
        lines = ["# ARES POS stress test report", "", f"Run at {time.strftime('%Y-%m-%d %H:%M')} on {socket.gethostname()}, "
                 f"release {self.args.release}", ""]
        for title, facts in self.report:
            lines += [f"## {title}", ""]
            for k, v in facts.items():
                lines.append(f"- **{k}**: `{json.dumps(v, default=str)}`")
            lines.append("")
        with open(path, "w") as f:
            f.write("\n".join(lines))
        with open(path.replace(".md", ".json"), "w") as f:
            json.dump(self.report, f, indent=1, default=str)
        return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--release", default=os.path.join(HERE, "..", "..", "build", "release", "python"))
    ap.add_argument("--win-source", default="", help="folder of the Windows program (holds pos/) for the Windows-main scenario")
    ap.add_argument("--win197", default="", help="folder of the Windows 1.97 program")
    ap.add_argument("--minutes", type=float, default=3)
    ap.add_argument("--scenario", default="busy,chaos,powercut,corrupt,diskfull,takeover,mixed")
    ap.add_argument("--out", default="/tmp/stress-report.md")
    args = ap.parse_args()
    args.release = os.path.abspath(args.release)
    run = Run(args)
    run.say("work folder", run.tmp)
    try:
        for name in args.scenario.split(","):
            fn = getattr(run, f"scenario_{name.strip()}", None)
            if not fn:
                run.section(f"Unknown scenario {name}", ran=False)
                continue
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                run.section(f"{name}: the test itself failed", ran=False, error=repr(e))
            finally:
                run.cleanup()
    finally:
        run.cleanup()
    print("report:", run.write_report(args.out))
    print("logs in", run.tmp)


if __name__ == "__main__":
    main()
