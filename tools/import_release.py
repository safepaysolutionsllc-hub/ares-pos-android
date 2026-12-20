#!/usr/bin/env python3
"""Bring one ARES POS release into the Android build, read-only.

    python3 tools/import_release.py path/to/AresPOS-v1.95.zip      (a source release zip)
    python3 tools/import_release.py path/to/AresPOS                (or the folder that holds pos/)

What it does, in order, and it stops at the first problem:
  1. finds pos/server.py inside the zip or folder (the Windows files are only read, never changed);
  2. copies pos/ to build/release/python/pos (no __pycache__, *.orig, data/);
  3. checks every file parses with the app's Python version (gradle.properties: ares.python);
  4. checks every Windows-only function Android replaces is still there with the same signature
     (app/src/main/python/android_platform/patches.py), so a new Windows release can't silently break Android;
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
            if fn.endswith(SKIP_SUFFIX):
                continue
            shutil.copy2(os.path.join(dirpath, fn), os.path.join(dst, rel, fn))
            n += 1
    return n


def main(argv):
    if len(argv) != 1:
        print(__doc__)
        return 2
    source = os.path.abspath(argv[0])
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

    if problems:
        fail("\n".join(problems) + "\nFix android_platform/patches.py for this release, then import again.")

    with open(os.path.join(ROOT, "release.properties"), "w", encoding="utf-8") as f:
        f.write(f"version={version}\nsource={os.path.basename(source)}\nsha256={digest}\n")
    print(f"ARES POS {version} is ready to build (Android version {version}-android).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
