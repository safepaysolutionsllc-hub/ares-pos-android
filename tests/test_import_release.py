"""tools/import_release.py: the parts that make the web pages run on old tablet browsers (offline, no esbuild)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import import_release as ir  # noqa: E402


class DynamicImportTests(unittest.TestCase):
    def test_rewrites_dynamic_import(self):
        self.assertEqual(ir.route_dynamic_import('const m = await import("x.mjs");'),
                         'const m = await window.__aresImport("x.mjs");')
        self.assertEqual(ir.route_dynamic_import("import ('y')"), "window.__aresImport('y')")
        self.assertEqual(ir.route_dynamic_import("(import(u))"), "(window.__aresImport(u))")

    def test_leaves_other_names_alone(self):
        for src in ("foo.import(1)", "$import(1)", "reimport(1)", "_import(1)", "import x from 'y';"):
            self.assertEqual(ir.route_dynamic_import(src), src)

    def test_polyfill_defines_loader(self):
        self.assertIn("__aresImport = function", ir.POLYFILLS)
        self.assertIn("if (!SP.padStart)", ir.POLYFILLS)

    def test_polyfills_the_kitchen_and_guest_screens_need(self):
        for name in ("Promise.prototype.finally", "if (!W.AbortController)"):       # Chromium 63 and 66
            self.assertIn(name, ir.POLYFILLS)

    def test_clamp_gets_a_value_old_browsers_know(self):
        self.assertEqual(ir.clamp_fallback(".s { height: clamp(180px, 34vh, 300px); width: 100%; }"),
                         ".s { height: 34vh; height: clamp(180px, 34vh, 300px); width: 100%; }")
        self.assertEqual(ir.clamp_fallback("a { width: min(5px, 2vw); }"), "a { width: min(5px, 2vw); }")

    def test_target_is_the_oldest_tablet_browser(self):
        self.assertEqual(ir.WEB_TARGET, "chrome52")


class InlineScriptTests(unittest.TestCase):
    HTML = ('<html><head><script src="a.js"></script><script type="application/json">{"a":1}</script>'
            '<script>var a = b ?? 1;</script><script>  </script></head>'
            '<body><SCRIPT type="text/javascript">x();</SCRIPT></body></html>')

    def test_only_inline_code_is_rewritten(self):
        out, n = ir.lower_inline_scripts(self.HTML, lambda t: t.upper())
        self.assertEqual(n, 2)
        self.assertIn('<script src="a.js"></script>', out)
        self.assertIn('{"a":1}', out)
        self.assertIn("VAR A = B ?? 1;", out)
        self.assertIn("X();", out)
        self.assertIn("<script>  </script>", out)

    def test_identity_keeps_page(self):
        out, n = ir.lower_inline_scripts("<p>no scripts</p>", lambda t: t)
        self.assertEqual((out, n), ("<p>no scripts</p>", 0))


class LookbehindTests(unittest.TestCase):
    def test_finds_lookbehind_outside_vendor(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "vendor", "x"))
            with open(os.path.join(d, "ok.js"), "w") as f:
                f.write("var r = /(?:a|b)(?=c)/;")
            with open(os.path.join(d, "bad.js"), "w") as f:
                f.write("var r = /(?<=\\$)\\d+/;")
            with open(os.path.join(d, "bad2.html"), "w") as f:
                f.write("<script>/(?<!a)b/</script>")
            with open(os.path.join(d, "vendor", "x", "lib.js"), "w") as f:
                f.write("/(?<=a)b/")
            self.assertEqual(sorted(ir.find_lookbehind(d)), ["bad.js", "bad2.html"])


if __name__ == "__main__":
    unittest.main()


class AndroidWordingTests(unittest.TestCase):
    def test_windows_wording_is_replaced_in_the_build_copy(self):
        import tempfile
        d = tempfile.mkdtemp()
        src = ('<button id="hw-usb">USB / Windows printers</button>'
               "<li>USB printers need their Windows driver first; then they appear under <b>USB / Windows printers</b>.</li>"
               "<button data-t=\"windows\">USB / Windows printer</button> `USB / Windows &middot; ${esc(p.windows_name)}`"
               "'Windows has no printers installed. Install your USB printer\\'s driver first, then try again.'")
        with open(os.path.join(d, "hardware.js"), "w", encoding="utf-8") as f:
            f.write(src)
        self.assertEqual(ir.android_wording(d), 5)
        with open(os.path.join(d, "hardware.js"), encoding="utf-8") as f:
            out = f.read()
        self.assertNotIn("Windows", out)
        self.assertIn("USB / built-in printers", out)
        self.assertIn("built-in printer (on this tablet)", out)
        self.assertIn("port 9100", out)

    def test_other_releases_are_left_alone(self):
        import tempfile
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "hardware.js"), "w", encoding="utf-8") as f:
            f.write("nothing to do with printers")
        self.assertEqual(ir.android_wording(d), 0)
        self.assertEqual(ir.android_wording(os.path.join(d, "missing")), 0)


class PasswordLicensingTests(unittest.TestCase):
    """Default since 2026-12-24: the release's sealed installer key ships, so the installer password activates
    a tablet like a Windows computer. --activation-codes keeps the public-key-only scheme."""
    SEALED = ('PUB_N = 12345\nPUB_E = 65537\nKEY_ID = "a87b9c52ac5c8e66"\n'
              'SEALED = {"kdf": "scrypt", "salt": "AA==", "nonce": "AA==", "ct": "' + "Q" * 240 + '", "mac": "AA=="}\n')

    def test_sealed_key_id(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "installer_key.py")
            with open(p, "w", encoding="utf-8") as f:
                f.write(self.SEALED)
            self.assertEqual(ir.sealed_key_id(p), "a87b9c52ac5c8e66")
            with open(p, "w", encoding="utf-8") as f:
                f.write('PUB_N = 1\nPUB_E = 3\nKEY_ID = "ab"\nSEALED = None\n')
            self.assertIsNone(ir.sealed_key_id(p), "a public-only key is not a sealed key")
            self.assertIsNone(ir.sealed_key_id(os.path.join(tmp, "missing.py")))

    def test_password_mode_ships_the_sealed_key_and_passes_the_secret_scan(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "installer_key.sealed")
            with open(src, "w", encoding="utf-8") as f:
                f.write(self.SEALED)
            pos = os.path.join(tmp, "pos")
            os.makedirs(pos)
            kid = ir.write_licence_files(pos, None, "1.99", sealed_key=src)
            self.assertEqual(kid, "a87b9c52ac5c8e66")
            with open(os.path.join(pos, "installer_key.py"), encoding="utf-8") as f:
                self.assertIn('SEALED = {"kdf"', f.read())
            with open(os.path.join(pos, "_build.py"), encoding="utf-8") as f:
                self.assertIn("RELEASE = True", f.read())
            self.assertEqual(ir.scan_secrets(pos, sealed_key_ok=True), [])
            self.assertTrue(ir.scan_secrets(pos), "without the flag the sealed key is still caught")
            # the same key anywhere else still stops the build
            os.makedirs(os.path.join(pos, "sub"))
            with open(os.path.join(pos, "sub", "installer_key.py"), "w", encoding="utf-8") as f:
                f.write(self.SEALED)
            self.assertTrue(ir.scan_secrets(pos, sealed_key_ok=True))
