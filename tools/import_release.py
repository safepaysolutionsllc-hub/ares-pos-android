#!/usr/bin/env python3
"""Bring one ARES POS release into the Android build, read-only.

    python3 tools/import_release.py path/to/AresPOS-v1.96.zip      (a source release zip)
    python3 tools/import_release.py path/to/AresPOS                (or the folder that holds pos/)

    (default)           the installer password activates a tablet, like Windows: the release's own sealed
                        pos/installer_key.py ships in the app (moe, 2026-12-24). The source must hold that file.
    --activation-codes  the older scheme: only the PUBLIC key ships (licence-public.json, made by
                        tools/export_public_key.py); each tablet needs an ARES1- code from tools/sign_tablet_licence.py.
    --public-key FILE   the public key file for --activation-codes. Default: licence-public.json in this repository.
    --dev               no key at all: licensing is OFF in this build. For tests only; never give it out.
    --no-web-rewrite    skip the JavaScript rewrite for old tablets (needs node/esbuild). Marks the build
                        web_rewrite=off: Gradle then refuses a release APK, like --dev.

What it does, in order, and it stops at the first problem:
  1. finds pos/server.py inside the zip or folder (the Windows files are only read, never changed);
  2. copies pos/ to build/release/python/pos (no __pycache__, *.orig, data/) without _build.py, and writes
     RELEASE = True; pos/installer_key.py is the release's own (sealed key, password activation) or, with
     --activation-codes, a copy holding the public key only;
  2b. strips docstrings and comments from the copied Python (the app ships it compiled, but .pyc keeps docstrings);
  3. checks every file parses with the app's Python version (gradle.properties: ares.python);
  4. checks every Windows-only function Android replaces is still there with the same signature
     (app/src/main/python/android_platform/patches.py), so a new Windows release can't silently break Android;
  3b. makes the web pages run on old tablets' built-in browsers (Android 7-9 WebViews, Chrome 52-79): the
      JavaScript (files and the pages' inline <script> blocks) is rewritten to older syntax with esbuild (needs
      node; ESBUILD=path, or esbuild on PATH, or npx), dynamic import() goes through a loader that old browsers
      can parse, and a polyfill script is added to each page, in the build copy only. The import stops if there
      is no esbuild (unless --no-web-rewrite), and if a regex uses lookbehind, which esbuild can't lower.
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
                                 capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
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


def sealed_key_id(path):
    """KEY_ID of a release's pos/installer_key.py when it holds the sealed signing key, else None."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None
    if not re.search(r"^SEALED\s*=\s*\{", text, re.M):
        return None
    m = re.search(r"^KEY_ID\s*=\s*['\"]([0-9a-f]+)['\"]", text, re.M)
    return m.group(1) if m else None


def write_licence_files(pos_dir, public_key, version, sealed_key=None):
    """pos/installer_key.py (the release's sealed key, or the PUBLIC key only) and pos/_build.py marking a
    release build. Returns the key id, or None with licensing off."""
    import json
    import secrets
    from datetime import datetime
    build_id = f"android-{version}-{datetime.now():%Y%m%d}-{secrets.token_hex(4)}"
    if sealed_key:
        kid = sealed_key_id(sealed_key)
        if not kid:
            fail(f"{sealed_key} holds no sealed installer key. Run tools/set_installer_password.py in the Windows "
                 "source first, or import with --activation-codes.")
        shutil.copy2(sealed_key, os.path.join(pos_dir, "installer_key.py"))
        with open(os.path.join(pos_dir, "_build.py"), "w", encoding="utf-8") as f:
            f.write(f"RELEASE = True\nBUILD_ID = {build_id!r}\n")
        return kid
    if public_key:
        with open(public_key, encoding="utf-8") as f:
            k = json.load(f)
        n, e, kid = int(k["PUB_N"]), int(k["PUB_E"]), str(k["KEY_ID"])
        if n.bit_length() < 2048 or set(k) - {"PUB_N", "PUB_E", "KEY_ID"}:
            fail(f"{public_key} must hold only PUB_N (2048+ bits), PUB_E and KEY_ID")
        with open(os.path.join(pos_dir, "installer_key.py"), "w", encoding="utf-8") as f:
            f.write(f"PUB_N = {n}\nPUB_E = {e}\nKEY_ID = {kid!r}\nSEALED = None\n")
        with open(os.path.join(pos_dir, "_build.py"), "w", encoding="utf-8") as f:
            f.write(f"RELEASE = True\nBUILD_ID = {build_id!r}\n")
        return kid
    return None


POLYFILLS = r"""/* ARES POS Android build: small fills for old tablet browsers (Android 7-9 stock WebView, Chromium 52+). ES5 only. */
(function(){
  var W = window, SP = String.prototype, AP = Array.prototype;
  if (!Object.fromEntries) Object.fromEntries = function(it){ var o={}; var a=Array.from(it); for (var i=0;i<a.length;i++) o[a[i][0]]=a[i][1]; return o; };
  if (!Object.entries) Object.entries = function(o){ return Object.keys(o).map(function(k){ return [k, o[k]]; }); };
  if (!Object.values) Object.values = function(o){ return Object.keys(o).map(function(k){ return o[k]; }); };
  if (!Object.hasOwn) Object.hasOwn = function(o,k){ return Object.prototype.hasOwnProperty.call(Object(o), k); };
  if (!AP.flat) AP.flat = function(d){ d = d===undefined?1:d; var out=[]; (function f(a,n){ for (var i=0;i<a.length;i++){ var x=a[i]; if (Array.isArray(x) && n>0) f(x,n-1); else out.push(x);} })(this,d); return out; };
  if (!AP.flatMap) AP.flatMap = function(fn,t){ return this.map(fn,t).flat(1); };
  if (!AP.at) AP.at = function(i){ i=Math.trunc(i)||0; if (i<0) i+=this.length; return this[i]; };
  if (!SP.at) SP.at = AP.at;
  if (!SP.replaceAll) SP.replaceAll = function(a,b){ return a instanceof RegExp ? this.replace(a,b) : this.split(a).join(typeof b==="function"? b(a) : b); };
  if (!SP.padStart) SP.padStart = function(n,s){ s = s===undefined ? " " : String(s); var t=String(this); if (!s) return t; while (t.length<n) t=s+t; return t.slice(t.length-Math.max(n,String(this).length)); };
  if (!SP.padEnd) SP.padEnd = function(n,s){ s = s===undefined ? " " : String(s); var t=String(this); if (!s) return t; while (t.length<n) t+=s; return t.slice(0,Math.max(n,String(this).length)); };
  if (!SP.trimStart) SP.trimStart = SP.trimLeft || function(){ return this.replace(/^\s+/, ""); };
  if (!SP.trimEnd) SP.trimEnd = SP.trimRight || function(){ return this.replace(/\s+$/, ""); };
  if (!SP.matchAll) SP.matchAll = function(re){ if (!(re instanceof RegExp)) re = new RegExp(String(re), "g"); if (re.flags.indexOf("g")<0) throw new TypeError("matchAll needs a global RegExp"); var r = new RegExp(re.source, re.flags), s=String(this), out=[], m; while ((m = r.exec(s)) !== null){ out.push(m); if (m[0]==="") r.lastIndex++; } return out[Symbol.iterator](); };
  if (!AP.findLast) AP.findLast = function(fn,t){ for (var i=this.length-1;i>=0;i--) if (fn.call(t,this[i],i,this)) return this[i]; };
  if (!AP.findLastIndex) AP.findLastIndex = function(fn,t){ for (var i=this.length-1;i>=0;i--) if (fn.call(t,this[i],i,this)) return i; return -1; };
  if (!Promise.allSettled) Promise.allSettled = function(ps){ return Promise.all(Array.from(ps, function(p){ return Promise.resolve(p).then(function(v){return {status:"fulfilled",value:v};}, function(e){return {status:"rejected",reason:e};}); })); };
  if (!Promise.any) Promise.any = function(ps){ var a=Array.from(ps); return new Promise(function(res,rej){ var left=a.length, errs=new Array(a.length); if (!left) return rej(new Error("All promises were rejected")); a.forEach(function(p,i){ Promise.resolve(p).then(res, function(e){ errs[i]=e; if (--left===0){ var er=new Error("All promises were rejected"); er.errors=errs; rej(er); } }); }); }); };
  if (typeof globalThis === "undefined") W.globalThis = W;
  if (!W.queueMicrotask) W.queueMicrotask = function(fn){ Promise.resolve().then(fn); };
  if (!W.structuredClone) W.structuredClone = function(v){ return v===undefined ? v : JSON.parse(JSON.stringify(v)); };
  if (W.crypto && !W.crypto.randomUUID) W.crypto.randomUUID = function(){ var b = new Uint8Array(16); if (W.crypto.getRandomValues) W.crypto.getRandomValues(b); else for (var i=0;i<16;i++) b[i]=Math.floor(Math.random()*256); b[6]=(b[6]&15)|64; b[8]=(b[8]&63)|128; var h=""; for (var j=0;j<16;j++){ h+=(b[j]<16?"0":"")+b[j].toString(16); if (j===3||j===5||j===7||j===9) h+="-"; } return h; };
  if (W.Element && !Element.prototype.toggleAttribute) Element.prototype.toggleAttribute = function(n,force){ if (force!==undefined) force=!!force; if (this.hasAttribute(n)){ if (force===true) return true; this.removeAttribute(n); return false; } if (force===false) return false; this.setAttribute(n,""); return true; };
  if (W.Element && !Element.prototype.replaceChildren) { var rc = function(){ while (this.lastChild) this.removeChild(this.lastChild); for (var i=0;i<arguments.length;i++) this.appendChild(typeof arguments[i]==="string" ? document.createTextNode(arguments[i]) : arguments[i]); }; Element.prototype.replaceChildren = rc; if (W.DocumentFragment) DocumentFragment.prototype.replaceChildren = rc; }
  /* ChildNode / ParentNode (Chromium 54): before, after, replaceWith, append, prepend (pizza.js "add size" uses .before). */
  if (W.Element && W.Node && W.document) {
    var frag = function(args){ var f=document.createDocumentFragment(); for (var i=0;i<args.length;i++) f.appendChild(args[i] instanceof Node ? args[i] : document.createTextNode(String(args[i]))); return f; };
    var childProtos = [Element.prototype]; if (W.CharacterData) childProtos.push(CharacterData.prototype); if (W.DocumentType) childProtos.push(DocumentType.prototype);
    for (var cp=0; cp<childProtos.length; cp++) (function(p){
      if (!p.before) p.before = function(){ if (this.parentNode) this.parentNode.insertBefore(frag(arguments), this); };
      if (!p.after) p.after = function(){ if (this.parentNode) this.parentNode.insertBefore(frag(arguments), this.nextSibling); };
      if (!p.replaceWith) p.replaceWith = function(){ if (this.parentNode) this.parentNode.replaceChild(frag(arguments), this); };
      if (!p.remove) p.remove = function(){ if (this.parentNode) this.parentNode.removeChild(this); };
    })(childProtos[cp]);
    var parentProtos = [Element.prototype, Document.prototype]; if (W.DocumentFragment) parentProtos.push(DocumentFragment.prototype);
    for (var pp=0; pp<parentProtos.length; pp++) (function(p){
      if (!p.append) p.append = function(){ this.appendChild(frag(arguments)); };
      if (!p.prepend) p.prepend = function(){ this.insertBefore(frag(arguments), this.firstChild); };
    })(parentProtos[pp]);
  }
  /* Fullscreen API without the webkit prefix (Chromium 71): the KDS page's full-screen button calls requestFullscreen(). */
  if (W.Element && !Element.prototype.requestFullscreen && Element.prototype.webkitRequestFullscreen) {
    Element.prototype.requestFullscreen = function(){ var el=this; return new Promise(function(res,rej){ try { el.webkitRequestFullscreen(); res(); } catch(e){ rej(e); } }); };
    if (!document.exitFullscreen && document.webkitExitFullscreen) document.exitFullscreen = function(){ return new Promise(function(res,rej){ try { document.webkitExitFullscreen(); res(); } catch(e){ rej(e); } }); };
    if (!("fullscreenElement" in document)) { try { Object.defineProperty(document, "fullscreenElement", { configurable:true, get: function(){ return document.webkitFullscreenElement || null; } }); } catch(e){} }
  }
  if (W.Blob && !Blob.prototype.arrayBuffer) Blob.prototype.arrayBuffer = function(){ var b=this; return new Promise(function(res,rej){ var r=new FileReader(); r.onload=function(){ res(r.result); }; r.onerror=function(){ rej(r.error); }; r.readAsArrayBuffer(b); }); };
  if (W.Blob && !Blob.prototype.text) Blob.prototype.text = function(){ var b=this; return new Promise(function(res,rej){ var r=new FileReader(); r.onload=function(){ res(r.result); }; r.onerror=function(){ rej(r.error); }; r.readAsText(b); }); };
  if (!Promise.prototype.finally) Promise.prototype.finally = function(fn){ return this.then(function(v){ return Promise.resolve(fn()).then(function(){ return v; }); }, function(e){ return Promise.resolve(fn()).then(function(){ throw e; }); }); };
  /* AbortController (Chromium 66): fetch() there ignores `signal`, so a call that hangs is given up on here. */
  if (!W.AbortController) {
    W.AbortController = function(){ var fns=[]; this.signal={aborted:false,addEventListener:function(t,fn){ if (t==="abort") fns.push(fn); },removeEventListener:function(t,fn){ fns=fns.filter(function(x){ return x!==fn; }); },__fire:function(){ fns.slice().forEach(function(fn){ fn(); }); }}; };
    W.AbortController.prototype.abort=function(){ if (this.signal.aborted) return; this.signal.aborted=true; this.signal.__fire(); };
    var realFetch = W.fetch;
    if (realFetch) W.fetch = function(u,o){
      var s = o && o.signal, p = realFetch.apply(W, arguments);
      if (!s) return p;
      return new Promise(function(res,rej){
        var stop = function(){ var e=new Error("The request took too long"); e.name="AbortError"; rej(e); };
        if (s.aborted) return stop();
        s.addEventListener("abort", stop); p.then(res, rej);
      });
    };
  }
  if (!W.ResizeObserver) { W.ResizeObserver = function(cb){ this.cb=cb; this.els=[]; var self=this; W.addEventListener("resize", function(){ self.cb(self.els.map(function(e){return {target:e, contentRect:e.getBoundingClientRect()};}), self); }); }; W.ResizeObserver.prototype.observe=function(e){ this.els.push(e); var self=this; setTimeout(function(){ self.cb([{target:e, contentRect:e.getBoundingClientRect()}], self); },0); }; W.ResizeObserver.prototype.unobserve=function(e){ this.els=this.els.filter(function(x){return x!==e;}); }; W.ResizeObserver.prototype.disconnect=function(){ this.els=[]; }; }
  if (!navigator.clipboard) navigator.clipboard = { writeText: function(t){ try { var ta=document.createElement("textarea"); ta.value=t; document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove(); return Promise.resolve(); } catch(e){ return Promise.reject(e); } }, readText: function(){ return Promise.reject(new Error("not available")); } };
  /* dynamic import(): the build routes every import(x) here, so files still parse on browsers without it. */
  W.__aresImport = function(u){ try { return new Function("u", "return import(u)")(u); } catch(e){ return Promise.reject(e); } };
  /* Pointer Events (Chromium 55): on 52-54 make touch and mouse look like pointerdown/up/move/cancel. */
  if (!W.PointerEvent && W.CustomEvent && W.document) {
    var map = { touchstart:"pointerdown", touchend:"pointerup", touchcancel:"pointercancel", touchmove:"pointermove",
                mousedown:"pointerdown", mouseup:"pointerup", mousemove:"pointermove" };
    var fire = function(src){
      if (src.__aresPointer) return;
      var kind = map[src.type], touch = src.changedTouches ? src.changedTouches[0] : null;
      if (!kind || (!touch && src.changedTouches)) return;
      var ev = new CustomEvent(kind, { bubbles:true, cancelable:true });
      var from = touch || src;
      ev.clientX = from.clientX; ev.clientY = from.clientY; ev.pageX = from.pageX; ev.pageY = from.pageY;
      ev.screenX = from.screenX; ev.screenY = from.screenY;
      ev.pointerId = touch ? (touch.identifier || 0) + 2 : 1; ev.pointerType = touch ? "touch" : "mouse";
      ev.isPrimary = true; ev.button = src.button || 0; ev.buttons = src.buttons || (kind==="pointerdown" ? 1 : 0);
      ev.width = 1; ev.height = 1; ev.pressure = kind==="pointerup" || kind==="pointercancel" ? 0 : 0.5;
      ev.__aresPointer = true; ev.__aresSource = src;
      var ok = (touch ? (src.target || document) : src.target).dispatchEvent(ev);
      if (!ok && src.cancelable) src.preventDefault();
    };
    var kinds = Object.keys(map);
    for (var k=0;k<kinds.length;k++) document.addEventListener(kinds[k], fire, true);
    var proto = W.HTMLElement ? HTMLElement.prototype : Element.prototype;
    var names = ["pointerdown","pointerup","pointermove","pointercancel"];
    for (var n=0;n<names.length;n++) (function(name){
      if (("on"+name) in proto) return;
      Object.defineProperty(proto, "on"+name, {
        configurable: true,
        get: function(){ return this.__aresOn && this.__aresOn[name] || null; },
        set: function(fn){ var cur = this.__aresOn && this.__aresOn[name]; if (cur) this.removeEventListener(name, cur); this.__aresOn = this.__aresOn || {}; this.__aresOn[name] = typeof fn==="function" ? fn : null; if (this.__aresOn[name]) this.addEventListener(name, fn); }
      });
    })(names[n]);
    Element.prototype.setPointerCapture = Element.prototype.setPointerCapture || function(){};
    Element.prototype.releasePointerCapture = Element.prototype.releasePointerCapture || function(){};
    Element.prototype.hasPointerCapture = Element.prototype.hasPointerCapture || function(){ return false; };
  }
})();
"""
WEB_TARGET = "chrome52"       # the oldest stock WebView on the tablets (Android 7.1 Elo units ship Chromium 52-58)
IMPORT_CALL = re.compile(r"(?<![\w.$])import\s*\(")      # dynamic import(): goes through window.__aresImport
LOOKBEHIND = re.compile(r"\(\?<[=!]")                    # regex lookbehind: Chromium 62, esbuild can't lower it
INLINE_SCRIPT = re.compile(r"(<script\b[^>]*>)(.*?)(</script\s*>)", re.I | re.S)
SCRIPT_TYPES = ("", "text/javascript", "application/javascript", "module")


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


def route_dynamic_import(src):
    """import(x) -> window.__aresImport(x): the call still works on new browsers and parses on old ones."""
    return IMPORT_CALL.sub("window.__aresImport(", src)


def esbuild_text(esb, text, name):
    """Run one piece of JavaScript through esbuild (stdin -> stdout). Returns the rewritten text or fails."""
    r = subprocess.run(esb + ["--loader=js", f"--target={WEB_TARGET}", "--charset=utf8", "--log-level=warning",
                              f"--sourcefile={name}"], input=text, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode:
        fail(f"esbuild could not rewrite {name}:\n{r.stderr[-1500:]}")
    if r.stderr.strip():
        print(r.stderr.strip())
    return r.stdout


def lower_inline_scripts(html, rewrite):
    """Rewrite every inline <script> (no src) of a page with rewrite(text) and return (html, count)."""
    count = 0

    def one(m):
        nonlocal count
        tag, body = m.group(1), m.group(2)
        if re.search(r"\bsrc\s*=", tag, re.I) or not body.strip():
            return m.group(0)
        t = re.search(r"\btype\s*=\s*['\"]?([^'\"\s>]*)", tag, re.I)
        if t and t.group(1).strip().lower() not in SCRIPT_TYPES:
            return m.group(0)                         # JSON, templates: not code
        count += 1
        return m.group(1) + "\n" + rewrite(body).rstrip("\n") + "\n" + m.group(3)
    return INLINE_SCRIPT.sub(one, html), count


CLAMP = re.compile(r"([\w-]+)(\s*:\s*)clamp\(\s*[^,()]+,\s*([^,()]+?)\s*,\s*[^,()]+\)")


def clamp_fallback(css):
    """clamp() needs Chromium 79; before that the whole line is ignored (the signature box then grew until Done was
    off the screen). Put the middle value in front of it: old browsers use that, newer ones the clamp()."""
    return CLAMP.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}; {m.group(0)}", css)


def find_lookbehind(static_dir):
    """Files (outside vendor/) that would be a SyntaxError on Chromium < 62 because of regex lookbehind."""
    bad = []
    for d, _, fs in os.walk(static_dir):
        if os.sep + "vendor" in d + os.sep:
            continue
        for f in fs:
            if f.endswith((".js", ".html", ".mjs")):
                p = os.path.join(d, f)
                with open(p, encoding="utf-8", errors="ignore") as fh:
                    if LOOKBEHIND.search(fh.read()):
                        bad.append(os.path.relpath(p, static_dir))
    return bad


def lower_web(static_dir):
    """Old tablets: rewrite JS/CSS and inline scripts for WEB_TARGET, route import(), add the polyfills. Build copy only."""
    esb = find_esbuild()
    if not esb:
        fail("no esbuild here (node/npx, esbuild on PATH, or ESBUILD=path). Install node, or run with "
             "--no-web-rewrite for a test build that needs Android System WebView 80+ on the tablet.")
    files = [os.path.join(d, f) for d, _, fs in os.walk(static_dir) for f in fs
             if f.endswith((".js", ".css")) and os.sep + "vendor" + os.sep not in os.path.join(d, f) + os.sep]
    n = 0
    for f in files:
        if f.endswith(".js"):
            with open(f, encoding="utf-8") as fh:
                src = fh.read()
            routed = route_dynamic_import(src)
            if routed != src:
                with open(f, "w", encoding="utf-8") as fh:
                    fh.write(routed)
        r = subprocess.run(esb + [f, f"--target={WEB_TARGET}", "--charset=utf8", "--log-level=warning",
                                  f"--outfile={f}", "--allow-overwrite"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode:
            fail(f"esbuild could not rewrite {os.path.relpath(f, static_dir)}:\n{r.stderr[-1500:]}")
        if r.stderr.strip():
            print(r.stderr.strip())
        if f.endswith(".css"):
            with open(f, encoding="utf-8") as fh:
                css = fh.read()
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(clamp_fallback(css))
        n += 1
    with open(os.path.join(static_dir, "android-polyfills.js"), "w", encoding="utf-8") as fh:
        fh.write(POLYFILLS)
    pages = inline = 0
    for d, _, fs in os.walk(static_dir):
        if os.sep + "vendor" in d + os.sep:
            continue
        for f in fs:
            if f.endswith(".html"):
                p = os.path.join(d, f)
                with open(p, encoding="utf-8") as fh:
                    html = fh.read()
                if "android-polyfills.js" in html:
                    continue
                rel_name = os.path.relpath(p, static_dir)
                new, k = lower_inline_scripts(
                    html, lambda text: esbuild_text(esb, route_dynamic_import(text), rel_name + " (inline script)"))
                inline += k
                rel = os.path.relpath(os.path.join(static_dir, "android-polyfills.js"), d).replace(os.sep, "/")
                tag = f'<script src="{rel}"></script>'
                tagged = re.sub(r"(<head[^>]*>)", lambda m: m.group(1) + tag, new, count=1, flags=re.I)
                new = tagged if tagged != new else tag + new
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(new)
                pages += 1
    bad = find_lookbehind(static_dir)
    if bad:
        fail("regex lookbehind (?<= / (?<! needs Chromium 62 and can't be rewritten; change it in the Windows "
             "release: " + ", ".join(bad))
    print(f"{n} JS/CSS files and {inline} inline scripts rewritten for {WEB_TARGET}, polyfills added to {pages} pages")
    return n


# Wording on the Hardware page that says "Windows" where the tablet's own printers are listed. Build copy only;
# a release that words it differently is left alone (no match, no change).
ANDROID_WORDING = {
    "hardware.js": [        # whole sentences first: the short pairs below would change them half-way
        ("USB printers need their Windows driver first; then they appear under <b>USB / Windows printers</b>.",
         "The tablet\\'s built-in printer and USB printers appear under <b>USB / built-in printers</b>; other tablets "
         "reach them as network printers (port 9100)."),
        ("USB / Windows printers", "USB / built-in printers"),
        ("USB / Windows printer", "USB / built-in printer (on this tablet)"),
        ("USB / Windows &middot;", "This tablet &middot;"),
        ("Asking Windows for its printers", "Looking for printers on this tablet"),
        ("Windows has no printers installed. Install your USB printer\\'s driver first, then try again.",
         "No printer is plugged into this tablet. On an Elo PayPoint the built-in printer appears once it has paper "
         "and its cover is closed; other printers go into the tablet\\'s USB port."),
        ("e.g. EPSON TM-T20III Receipt", "e.g. Star TSP143IIIU"),
        ("Windows printer name (exactly as in Windows Settings &rarr; Printers)",
         "Printer name (exactly as listed under USB / built-in printers)"),
    ],
    "settings.js": [
        ("Tablets and iPads need a secure address for the camera.",
         "Only for iPads and other browsers: they need a secure address for the camera. Tablets with this app don\'t."),
    ],
}


def android_wording(static_dir):
    """Replace Windows-only wording on the pages in the build copy. Returns how many strings changed."""
    n = 0
    for name, pairs in ANDROID_WORDING.items():
        p = os.path.join(static_dir, name)
        if not os.path.isfile(p):
            continue
        with open(p, encoding="utf-8") as fh:
            text = fh.read()
        new = text
        for old, rep in pairs:
            if old in new:
                new = new.replace(old, rep)
                n += 1
        if new != text:
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(new)
    return n


def scan_secrets(folder, sealed_key_ok=False):
    """Secrets found under folder. With sealed_key_ok the release's own pos/installer_key.py may hold the sealed
    signing key (password activation); anything else that looks secret still stops the build."""
    found = []
    for dirpath, _, filenames in os.walk(folder):
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            if sealed_key_ok and dirpath == folder and fn == "installer_key.py":
                continue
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
    ap.add_argument("--activation-codes", action="store_true")
    ap.add_argument("--no-web-rewrite", action="store_true")
    try:
        a = ap.parse_args(argv)
    except SystemExit:
        print(__doc__)
        return 2
    public_key = a.public_key if a.activation_codes and not a.dev else None
    password_mode = not a.dev and not a.activation_codes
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
        sealed_key = os.path.join(pos_dir, "installer_key.py") if password_mode else None
        if sealed_key and not os.path.isfile(sealed_key):
            fail("the source has no pos/installer_key.py, so the installer password can't activate tablets. Import "
                 "from the Windows source folder that holds it (the one you build the Windows release from), or use "
                 "--activation-codes / --dev.")
        if sealed_key:
            sealed_key = os.path.join(OUT, "installer_key.sealed")    # the temp folder is gone after this block
            shutil.copy2(os.path.join(pos_dir, "installer_key.py"), sealed_key)

    with open(os.path.join(OUT, "pos", "server.py"), encoding="utf-8") as f:
        m = re.search(r'^VERSION\s*=\s*"([^"]+)"', f.read(), re.M)
    version = m.group(1) if m else fail("VERSION not found in pos/server.py")

    kid = write_licence_files(os.path.join(OUT, "pos"), public_key, version, sealed_key)
    if sealed_key:
        os.remove(sealed_key)
        print(f"licence: installer password activates the tablet (sealed key {kid}, like Windows)")
    else:
        print(f"licence: public key {kid} only (activation codes)" if kid else "licence: OFF (--dev test build, never give it out)")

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
    r = subprocess.run([py, "-I", "-c", check, os.path.join(OUT, "pos")], capture_output=True, text=True, encoding="utf-8", errors="replace")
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
                       capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=tempfile.gettempdir())
    print(r.stderr.strip())
    if r.returncode:
        problems.append("Windows functions Android replaces have changed:\n" + r.stdout)

    if not problems:
        r = subprocess.run([py, "-I", "-c", STRIP, os.path.join(OUT, "pos")], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode:
            problems.append("stripping docstrings failed:\n" + r.stderr[-2000:])
        else:
            print(r.stdout.strip())
    if not problems:
        n = android_wording(os.path.join(OUT, "pos", "static"))
        print(f"{n} Windows-only wordings changed for the tablet")
    if not problems:
        if a.no_web_rewrite:
            print("WARNING: --no-web-rewrite: pages were not rewritten for old WebViews; this build is marked "
                  "web_rewrite=off and can't become a release APK.")
        else:
            lower_web(os.path.join(OUT, "pos", "static"))
    leaks = scan_secrets(os.path.join(OUT, "pos"), sealed_key_ok=bool(sealed_key))
    if leaks:
        problems.append("secrets would ship in the app:\n" + "\n".join(leaks))

    if problems:
        fail("\n".join(problems) + "\nNothing was built. Fix the above (android_platform/patches.py for changed functions), then import again.")

    with open(os.path.join(ROOT, "release.properties"), "w", encoding="utf-8") as f:
        f.write(f"version={version}\nsource={os.path.basename(source)}\nsha256={digest}\n"
                f"licence={('password:' if sealed_key else 'public:') + kid if kid else 'off'}\n"
                f"web_rewrite={'off' if a.no_web_rewrite else WEB_TARGET}\n")
    print(f"ARES POS {version} is ready to build (Android version {version}-android).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
