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
