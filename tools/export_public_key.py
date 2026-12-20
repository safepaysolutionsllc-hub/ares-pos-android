#!/usr/bin/env python3
"""Run on YOUR computer, once: copy only the PUBLIC half of your licence key for the Android build.

    py -3 export_public_key.py "C:\\path\\to\\ARES RESTAURANT POS SOURCE"

Reads pos/installer_key.py there and writes licence-public.json next to this script: PUB_N, PUB_E and KEY_ID only.
The sealed private key is never read out or copied. Send licence-public.json for the Android build; it is safe to
share (it can only CHECK licences, not make them). Tablets then accept licences made with your installer password,
the same key your Windows installs use.
"""
import json
import os
import sys


def main(argv):
    if len(argv) != 1:
        print(__doc__)
        return 2
    folder = os.path.abspath(argv[0])
    if not os.path.isfile(os.path.join(folder, "pos", "installer_key.py")):
        print(f"No pos\\installer_key.py in {folder}. Point this at the folder you build Windows releases from.")
        return 1
    sys.path.insert(0, folder)
    from pos import installer_key as ik
    out = {"PUB_N": int(ik.PUB_N), "PUB_E": int(ik.PUB_E), "KEY_ID": str(ik.KEY_ID)}
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "licence-public.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
    print(f"Wrote {path} (key {out['KEY_ID']}). It holds no secret: send it for the Android build.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
