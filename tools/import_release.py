#!/usr/bin/env python3
"""Bring one ARES POS release into the Android build, read-only.

    python3 tools/import_release.py path/to/AresPOS-v1.96.zip      (a source release zip)
    python3 tools/import_release.py path/to/AresPOS                (or the folder that holds pos/)

    --public-key FILE   the licence PUBLIC key (licence-public.json, made by tools/export_public_key.py on the
                        seller's computer). Default: licence-public.json at the top of this repository.
    --dev               no public key: licensing is OFF in this build. For tests only; never give it out.

What it does, in order, and it stops at the first problem:
  1. finds pos/server.py inside the zip or folder (the Windows files are only read, never changed);
  2. copies pos/ to build/release/python/pos (no __pycache__, *.orig, data/), WITHOUT the release's
     installer_key.py (it holds the sealed licence-signing key) or _build.py, and writes Android ones: the public
     licence key only, RELEASE = True;
  2b. strips docstrings and comments from the copied Python (the app ships it compiled, but .pyc keeps docstrings);
  3. checks every file parses with the app's Python version (gradle.properties: ares.python);
  4. checks every Windows-only function Android replaces is still there with the same signature
     (app/src/main/python/android_platform/patches.py), so a new Windows release can't silently break Android;
  3b. makes the web pages run on old tablets' built-in browsers (Android 7-9 WebViews, Chrome 52-79): the
      JavaScript is rewritten to older syntax with esbuild (needs node; ESBUILD=path, or esbuild on PATH, or npx)
      and a small polyfill script is added to each page in the build copy only. Skipped with a warning if there
      is no esbuild: the app then needs Android System WebView 80 or newer on the tablet.
  4b. scans the result for anything secret (a sealed or PEM private key, live API keys) and stops if found;
  5. writes release.properties (version, source, sha256) for the Gradle build.

Exit code 0 = ready to build.
"""
import ast
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "build", "release", "python")
SKIP_DIRS = {"__pycache__", "data", ".git"}
SKIP_SUFFIX = (".pyc", ".orig", ".bak", ".tmp")
SKIP_FILES = {"installer_key.py", "_build.py"}       # never ship the release's licence key or build marker
SECRET_PATTERNS = [
    (r"SEALED\s*=\s*\{\s*['\"]kdf['\"]", "a sealed private licence key"),
    (r"['\"]ct['\"]\s*:\s*['\"][A-Za-z0-9+/=]{200,}", "a sealed private licence key"),
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "a PEM private key"),
    (r"\bm360_live_[A-Za-z0-9]{8,}", "a live Merchant360 API key"),
    (r"\bsk_live_[A-Za-z0-9]{8,}", "a live API secret key"),
    (r"\bAIza[0-9A-Za-z_\-]{30,}", "a Google API key"),
]
STRIP = (
    "import ast,os,sys\n"
    "class S(ast.NodeTransformer):\n"
    "  def _doc(self,node):\n"
    "    self.generic_visit(node)\n"
    "    b=node.body\n"
    "    if b and isinstance(b[0],ast.Expr) and isinstance(getattr(b[0],'value',None),ast.Constant) and isinstance(b[0].value.value,str):\n"
    "      node.body=b[1:] or [ast.Pass()]\n"
    "    return node\n"
    "  visit_Module=visit_FunctionDef=visit_AsyncFunctionDef=visit_ClassDef=_doc\n"
    "n=0\n"
    "for d,_,fs in os.walk(sys.argv[1]):\n"
    "  for f in fs:\n"
    "    if f.endswith('.py'):\n"
    "      p=os.path.join(d,f)\n"
    "      t=ast.parse(open(p,encoding='utf-8').read(),p)\n"
    "      src=ast.unparse(ast.fix_missing_locations(S().visit(t)))\n"
    "      compile(src,p,'exec')\n"
    "      open(p,'w',encoding='utf-8').write(src+'\\n'); n+=1\n"
    "print(f'{n} Python files stripped of docstrings and comments')\n"
)


def fail(msg):
    print(f"IMPORT FAILED: {msg}", file=sys.stderr)
    sys.exit(1)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def find_pos(folder):
    """Shallowest pos/ folder with server.py (source), else None."""
    best = None
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        if os.path.basename(dirpath) == "pos" and "server.py" in filenames:
            depth = dirpath.count(os.sep)
            if best is None or depth < best[0]:
                best = (depth, dirpath)
    return best[1] if best else None


def python_version():
    with open(os.path.join(ROOT, "gradle.properties"), encoding="utf-8") as f:
        m = re.search(r"^ares\.python\s*=\s*([0-9.]+)", f.read(), re.M)
    return m.group(1) if m else "3.11"


def build_python(ver):
    for exe in (f"python{ver}", "python3"):
        p = shutil.which(exe)
        if p:
            out = subprocess.run([p, "-I", "-c", "import sys;print('%d.%d'%sys.version_info[:2])"],
                                 capture_output=True, text=True).stdout.strip()
            if out == ver:
                return p
    return None


def copy_pos(src, dst):
    if os.path.isdir(dst):
        shutil.rmtree(dst)
    n = 0
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        rel = os.path.relpath(dirpath, src)
        os.makedirs(os.path.join(dst, rel), exist_ok=True)
        for fn in filenames:
            if fn.endswith(SKIP_SUFFIX) or (rel == "." and fn in SKIP_FILES):
                continue
            shutil.copy2(os.path.join(dirpath, fn), os.path.join(dst, rel, fn))
            n += 1
    return n


def write_licence_files(pos_dir, public_key, version):
    """pos/installer_key.py with the PUBLIC key only, and pos/_build.py marking a release build."""
    import json
    import secrets
    from datetime import datetime
    if public_key:
        with open(public_key, encoding="utf-8") as f:
            k = json.load(f)
        n, e, kid = int(k["PUB_N"]), int(k["PUB_E"]), str(k["KEY_ID"])
        if n.bit_length() < 2048 or set(k) - {"PUB_N", "PUB_E", "KEY_ID"}:
            fail(f"{public_key} must hold only PUB_N (2048+ bits), PUB_E and KEY_ID")
        with open(os.path.join(pos_dir, "installer_key.py"), "w", encoding="utf-8") as f:
            f.write(f"PUB_N = {n}\nPUB_E = {e}\nKEY_ID = {kid!r}\nSEALED = None\n")
        build_id = f"android-{version}-{datetime.now():%Y%m%d}-{secrets.token_hex(4)}"
        with open(os.path.join(pos_dir, "_build.py"), "w", encoding="utf-8") as f:
            f.write(f"RELEASE = True\nBUILD_ID = {build_id!r}\n")
        return kid
    return None


POLYFILLS = r"""/* ARES POS Android build: small fills for old tablet browsers (Android 7-9 stock WebView). */
(function(){
  if (!Object.fromEntries) Object.fromEntries = function(it){ var o={}; for (var e of it) o[e[0]]=e[1]; return o; };
  if (!Array.prototype.flat) Array.prototype.flat = function(d){ d = d===undefined?1:d; var out=[]; (function f(a,n){ for (var x of a){ if (Array.isArray(x) && n>0) f(x,n-1); else out.push(x);} })(this,d); return out; };
  if (!Array.prototype.flatMap) Array.prototype.flatMap = function(fn,t){ return this.map(fn,t).flat(1); };
  if (!Array.prototype.at) Array.prototype.at = function(i){ i=Math.trunc(i)||0; if (i<0) i+=this.length; return this[i]; };
  if (!String.prototype.at) String.prototype.at = Array.prototype.at;
  if (!String.prototype.replaceAll) String.prototype.replaceAll = function(a,b){ return a instanceof RegExp ? this.replace(a,b) : this.split(a).join(typeof b==="function"? b(a) : b); };
  if (!Array.prototype.findLast) Array.prototype.findLast = function(fn,t){ for (var i=this.length-1;i>=0;i--) if (fn.call(t,this[i],i,this)) return this[i]; };
  if (!Promise.allSettled) Promise.allSettled = function(ps){ return Promise.all(Array.from(ps, function(p){ return Promise.resolve(p).then(function(v){return {status:"fulfilled",value:v};}, function(e){return {status:"rejected",reason:e};}); })); };
  if (typeof globalThis === "undefined") window.globalThis = window;
  if (!window.AbortController) { window.AbortController = function(){ this.signal={aborted:false,addEventListener:function(){},removeEventListener:function(){}}; }; window.AbortController.prototype.abort=function(){ this.signal.aborted=true; }; }
  if (!window.ResizeObserver) { window.ResizeObserver = function(cb){ this.cb=cb; this.els=[]; var self=this; window.addEventListener("resize", function(){ self.cb(self.els.map(function(e){return {target:e, contentRect:e.getBoundingClientRect()};}), self); }); }; window.ResizeObserver.prototype.observe=function(e){ this.els.push(e); var self=this; setTimeout(function(){ self.cb([{target:e, contentRect:e.getBoundingClientRect()}], self); },0); }; window.ResizeObserver.prototype.unobserve=function(e){ this.els=this.els.filter(function(x){return x!==e;}); }; window.ResizeObserver.prototype.disconnect=function(){ this.els=[]; }; }
  if (!navigator.clipboard) navigator.clipboard = { writeText: function(t){ try { var ta=document.createElement("textarea"); ta.value=t; document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove(); return Promise.resolve(); } catch(e){ return Promise.reject(e); } }, readText: function(){ return Promise.reject(new Error("not available")); } };
})();
"""
WEB_TARGET = "chrome60"       # Android 7.1's stock WebView is Chromium 52-58; async/await is native from 55


def find_esbuild():
    env = os.environ.get("ESBUILD")
    if env and os.path.isfile(env):
        return [env]
    p = shutil.which("esbuild")
    if p:
        return [p]
    npx = shutil.which("npx")
    if npx:
        return [npx, "--yes", "esbuild@0.24.2"]
    return None


def lower_web(static_dir):
    """Old tablets: rewrite JS/CSS for WEB_TARGET and add the polyfill script to every page. Build copy only."""
    esb = find_esbuild()
    if not esb:
        print("WARNING: no esbuild (node) here: web pages were not rewritten for old WebViews. Tablets then need "
              "Android System WebView 80 or newer.")
        return 0
    files = [os.path.join(d, f) for d, _, fs in os.walk(static_dir) for f in fs
             if f.endswith((".js", ".css")) and os.sep + "vendor" + os.sep not in os.path.join(d, f) + os.sep]
    n = 0
    for f in files:
        r = subprocess.run(esb + [f, f"--target={WEB_TARGET}", "--charset=utf8", "--log-level=error",
                                  f"--outfile={f}", "--allow-overwrite"], capture_output=True, text=True)
        if r.returncode:
            fail(f"esbuild could not rewrite {os.path.relpath(f, static_dir)}:\n{r.stderr[-1500:]}")
        n += 1
    with open(os.path.join(static_dir, "android-polyfills.js"), "w", encoding="utf-8") as fh:
        fh.write(POLYFILLS)
    pages = 0
    for d, _, fs in os.walk(static_dir):
        for f in fs:
            if f.endswith(".html"):
                p = os.path.join(d, f)
                with open(p, encoding="utf-8") as fh:
                    html = fh.read()
                if "android-polyfills.js" in html:
                    continue
                rel = os.path.relpath(os.path.join(static_dir, "android-polyfills.js"), d).replace(os.sep, "/")
                tag = f'<script src="{rel}"></script>'
                new = re.sub(r"(<head[^>]*>)", lambda m: m.group(1) + tag, html, count=1, flags=re.I)
                if new == html:
                    new = tag + html
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(new)
                pages += 1
    print(f"{n} JS/CSS files rewritten for {WEB_TARGET}, polyfills added to {pages} pages")
    return n


def scan_secrets(folder):
    found = []
    for dirpath, _, filenames in os.walk(folder):
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            try:
                with open(p, encoding="utf-8", errors="ignore") as f:
                    text = f.read()
            except OSError:
                continue
            for pat, what in SECRET_PATTERNS:
                if re.search(pat, text):
                    found.append(f"{os.path.relpath(p, folder)}: {what}")
    return found


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("source")
    ap.add_argument("--public-key", default=os.path.join(ROOT, "licence-public.json"))
    ap.add_argument("--dev", action="store_true")
    try:
        a = ap.parse_args(argv)
    except SystemExit:
        print(__doc__)
        return 2
    public_key = None if a.dev else a.public_key
    if public_key and not os.path.isfile(public_key):
        fail(f"no licence public key at {public_key}. Run tools/export_public_key.py on the seller's computer "
             "(or --dev for a test build with licensing off).")
    source = os.path.abspath(a.source)
    if not os.path.exists(source):
        fail(f"{source} not found")
    digest = sha256(source) if os.path.isfile(source) else ""

    with tempfile.TemporaryDirectory() as tmp:
        if os.path.isfile(source):
            with zipfile.ZipFile(source) as z:
                for name in z.namelist():                       # no paths that climb out of the temp folder
                    if name.startswith(("/", "\\")) or ".." in name.replace("\\", "/").split("/"):
                        fail(f"unsafe path in zip: {name}")
                z.extractall(tmp)
            folder = tmp
        else:
            folder = source
        pos_dir = find_pos(folder)
        if not pos_dir:
            fail("no pos/server.py found. A compiled Windows build (AresPOS.exe) has no Python source: "
                 "use the source release zip.")
        print(f"pos/ found at {os.path.relpath(pos_dir, folder)}")
        n = copy_pos(pos_dir, os.path.join(OUT, "pos"))
        print(f"copied {n} files to {os.path.relpath(os.path.join(OUT, 'pos'), ROOT)}")

    with open(os.path.join(OUT, "pos", "server.py"), encoding="utf-8") as f:
        m = re.search(r'^VERSION\s*=\s*"([^"]+)"', f.read(), re.M)
    version = m.group(1) if m else fail("VERSION not found in pos/server.py")

    kid = write_licence_files(os.path.join(OUT, "pos"), public_key, version)
    print(f"licence: public key {kid} only" if kid else "licence: OFF (--dev test build, never give it out)")

    ver = python_version()
    py = build_python(ver)
    problems = []
    if py is None:
        print(f"WARNING: python{ver} not found here; syntax checked with {sys.version.split()[0]} only")
        py = sys.executable
    check = (
        "import ast,os,sys\n"
        "bad=[]\n"
        "for d,_,fs in os.walk(sys.argv[1]):\n"
        "  for f in fs:\n"
        "    if f.endswith('.py'):\n"
        "      p=os.path.join(d,f)\n"
        "      try: ast.parse(open(p,encoding='utf-8').read(),p)\n"
        "      except SyntaxError as e: bad.append(f'{p}: {e}')\n"
        "print('\\n'.join(bad)); sys.exit(1 if bad else 0)\n"
    )
    r = subprocess.run([py, "-I", "-c", check, os.path.join(OUT, "pos")], capture_output=True, text=True)
    if r.returncode:
        problems.append(f"does not parse with Python {ver}:\n{r.stdout}{r.stderr}")

    patch_check = (
        "import sys\n"
        "sys.path[:0]=[sys.argv[1],sys.argv[2]]\n"
        "from android_platform import patches\n"
        "p=patches.check()\n"
        "print('\\n'.join(p)); print(f'{len(patches.PATCHES)} replaced functions checked', file=sys.stderr)\n"
        "sys.exit(1 if p else 0)\n"
    )
    r = subprocess.run([py, "-I", "-c", patch_check, OUT, os.path.join(ROOT, "app", "src", "main", "python")],
                       capture_output=True, text=True, cwd=tempfile.gettempdir())
    print(r.stderr.strip())
    if r.returncode:
        problems.append("Windows functions Android replaces have changed:\n" + r.stdout)

    if not problems:
        r = subprocess.run([py, "-I", "-c", STRIP, os.path.join(OUT, "pos")], capture_output=True, text=True)
        if r.returncode:
            problems.append("stripping docstrings failed:\n" + r.stderr[-2000:])
        else:
            print(r.stdout.strip())
    if not problems:
        lower_web(os.path.join(OUT, "pos", "static"))
    leaks = scan_secrets(os.path.join(OUT, "pos"))
    if leaks:
        problems.append("secrets would ship in the app:\n" + "\n".join(leaks))

    if problems:
        fail("\n".join(problems) + "\nNothing was built. Fix the above (android_platform/patches.py for changed functions), then import again.")

    with open(os.path.join(ROOT, "release.properties"), "w", encoding="utf-8") as f:
        f.write(f"version={version}\nsource={os.path.basename(source)}\nsha256={digest}\n"
                f"licence={'public:' + kid if kid else 'off'}\n")
    print(f"ARES POS {version} is ready to build (Android version {version}-android).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
