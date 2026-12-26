#!/usr/bin/env python3
"""One simulated device for the stress test: a main tablet, a register (station), a customer display, or a
Windows main computer. Started as its own process by stress.py so it can be frozen (SIGSTOP), killed (SIGKILL:
a power cut) and started again, like a real device.

    role.py --mode main|station|display --home DIR --port 8765 [--control-port 8767] [--main http://host:port]
            --release DIR (folder holding pos/, e.g. build/release/python) [--android-src app/src/main/python]
    role.py --mode winmain --home DIR --port 8765 --release /path/to/AresPOS   (the Windows program as it is)

Android roles go through android_platform.boot exactly as the app does (patches, supervisor, database check),
with a stand-in for the Kotlin bridge that writes what the app would show to stdout. Licensing is off (dev build).
"""
import argparse
import json
import os
import resource
import signal
import sys
import threading
import time


class FakeBridge:
    """What Kotlin's HardwareBridge gives Python, on a desktop. Printers are 'this tablet' USB printers that
    always succeed, so receipts print; a name that contains 'dead' fails like an unplugged printer."""

    def __init__(self):
        self.printed = 0

    def showUrl(self, u):
        print(f"[bridge] showUrl {u}", flush=True)

    def deviceId(self):
        return os.environ.get("ARES_DEVICE_ID", "stress-device")

    def deviceName(self):
        return os.environ.get("ARES_DEVICE_NAME", "Stress tablet")

    def printRaw(self, kind, addr, data, cols):
        self.printed += 1
        if "dead" in str(addr):
            return "The tablet could not reach this printer."
        return ""

    def printers(self):
        return json.dumps([{"name": "Elo built-in printer", "port": "USB", "driver": "star", "tcp_port": 9100}])

    def backupDirs(self):
        return "[]"

    def backupLabel(self, p):
        return ""

    def backupDrivePicked(self):
        return False

    def backupSync(self):
        pass

    def getAutostart(self):
        return True

    def setAutostart(self, on):
        pass

    def reportProblem(self, text):
        print(f"[bridge] PROBLEM {text}", flush=True)

    def closeApp(self):
        print("[bridge] closeApp", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True)
    ap.add_argument("--home", required=True)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--control-port", type=int, default=0)
    ap.add_argument("--main", default="", help="station/display: the main computer's address to start with")
    ap.add_argument("--release", required=True)
    ap.add_argument("--android-src", default=os.path.join(os.path.dirname(__file__), "..", "..", "app", "src", "main", "python"))
    ap.add_argument("--max-file-kb", type=int, default=0, help="disk-full drill: RLIMIT_FSIZE for this process")
    a = ap.parse_args()

    os.makedirs(os.path.join(a.home, "data"), exist_ok=True)
    os.environ["POS_DEV_NO_LICENSE"] = "1"
    os.environ["HOME"] = a.home
    sys.path.insert(0, os.path.abspath(a.release))
    if a.max_file_kb:
        resource.setrlimit(resource.RLIMIT_FSIZE, (a.max_file_kb * 1024, a.max_file_kb * 1024))

    if a.main and a.mode in ("station", "display"):
        p = os.path.join(a.home, "data", "station.json")
        if not os.path.exists(p):
            with open(p, "w") as f:
                json.dump({"main": a.main}, f)

    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))

    if a.mode == "winmain":
        # the Windows program, unchanged: what moe's office PC runs
        from pos import server
        server.main(["--lan", "--no-open", "--port", str(a.port), "--db", os.path.join(a.home, "data", "pos.db")])
        return
    if a.mode == "winstation":
        from pos import station_app
        if a.control_port:
            station_app.CONTROL_PORT[a.mode.replace("win", "")] = a.control_port
        os.environ["BROWSER"] = "true"              # webbrowser.open() runs /bin/true instead of a browser
        station_app.main("station", os.path.join(a.home, "data"), os.path.abspath(a.release))
        return

    sys.path.insert(0, os.path.abspath(a.android_src))
    from android_platform import boot
    if a.control_port:
        from pos import station_app
        station_app.CONTROL_PORT[a.mode] = a.control_port
    cfg = {"mode": a.mode, "home": a.home, "port": a.port, "device_id": os.environ.get("ARES_DEVICE_ID", "stress"),
           "device_name": os.environ.get("ARES_DEVICE_NAME", "Stress tablet")}
    print(boot.start(json.dumps(cfg), FakeBridge()), flush=True)
    status_path = os.path.join(a.home, "status.json")
    while True:
        try:
            with open(status_path + ".tmp", "w") as f:
                f.write(boot.status())
            os.replace(status_path + ".tmp", status_path)
        except OSError:
            pass
        time.sleep(1)


if __name__ == "__main__":
    main()
