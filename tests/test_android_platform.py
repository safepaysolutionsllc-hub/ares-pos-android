"""Tests for android_platform on a desktop Python. Run:  python3 -m unittest discover -s tests

Optional: ARES_RELEASE=/path/to/folder-holding-pos also checks a real release and starts its server."""
import json
import os
import sys
import tempfile
import textwrap
import time
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app", "src", "main", "python"))

from android_platform import bridge, patches  # noqa: E402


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
        "printing.py": "class PrinterError(Exception):\n    pass\ndef _windows_raw_print(printer, data):\n    raise OSError\n",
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
    def printRaw(self, kind, addr, data): self.printed.append((kind, addr, data)); return ""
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
        pos.printing._windows_raw_print({"conn_type": "usb", "address": "", "windows_name": "Sunmi"}, b"\x1b@")
        self.assertEqual(fb.printed, [("usb", "Sunmi", b"\x1b@")])
        self.assertEqual(pos.backups.removable_drives(), ["/sdcard/ares"])
        self.assertEqual(pos.backups.drive_label("/sdcard/ares"), "SD card")

    def test_print_error_reaches_staff(self):
        sys.path.insert(0, fake_pos(self.tmp))
        fb = FakeBridge()
        fb.printRaw = lambda *a: "Printer cover open"
        bridge.attach(fb)
        patches.apply(Ctx())
        import pos.printing
        with self.assertRaises(pos.printing.PrinterError) as e:
            pos.printing._windows_raw_print({"conn_type": "usb", "address": "x", "windows_name": ""}, b"")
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


if __name__ == "__main__":
    unittest.main()
