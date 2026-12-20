#!/usr/bin/env python3
"""Run on YOUR computer: make the activation code for one tablet. Nothing goes over the internet.

    py -3 sign_tablet_licence.py "C:\\path\\to\\ARES RESTAURANT POS SOURCE"

It asks for the tablet's id (on the tablet: the licence screen, "This tablet's id is ..." or Admin -> License,
Computer id), the store name, how many stations, an optional end date, and your installer password. It prints an
activation code (ARES1-...) and saves it to a .txt file. On the tablet, paste or type the code into the
"Installer password" box and press Set up.

The private key is unsealed here for a moment, the same way the Windows POS does it, and never leaves this computer.
"""
import base64
import getpass
import json
import os
import re
import sys
from datetime import date, datetime, timezone

PREFIX = "ARES1-"


def ask(label, check=None, default=None):
    while True:
        v = input(f"{label}{f' [{default}]' if default else ''}: ").strip() or (default or "")
        err = check(v) if check else None
        if not err:
            return v
        print("  " + err)


def main(argv):
    if len(argv) != 1:
        print(__doc__)
        return 2
    folder = os.path.abspath(argv[0])
    if not os.path.isfile(os.path.join(folder, "pos", "installer_key.py")):
        print(f"No pos\\installer_key.py in {folder}.")
        return 1
    sys.path.insert(0, folder)
    from pos import installer_key as ik
    from pos import licensing, rsasig

    machine = ask("Tablet id (32 letters/numbers)",
                  lambda v: None if re.fullmatch(r"[0-9a-f]{32}", v.lower()) else "That doesn't look like a tablet id.").lower()
    name = ask("Tablet name (optional, shown in Admin -> License)", default="Android tablet")[:60]
    store = " ".join(ask("Store name", lambda v: None if v.strip() else "Enter the store's name.").split())[:80]
    stations = int(ask("Stations allowed (1-99)",
                       lambda v: None if v.isdigit() and 1 <= int(v) <= 99 else "A number from 1 to 99."))

    def check_date(v):
        if not v:
            return None
        try:
            return None if date.fromisoformat(v) >= date.today() else "That date is in the past."
        except ValueError:
            return "Use the form 2027-12-31, or leave it empty."
    expires = ask("End date (optional, 2027-12-31)", check_date) or None

    secret = licensing.unseal(ik.SEALED, getpass.getpass("Installer password: "))
    if secret is None:
        print("Wrong installer password.")
        return 1
    k = json.loads(secret)
    payload = {"v": 2, "store": store, "stations": stations, "expires": expires, "machine": machine,
               "machine_name": name, "issued": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "key_id": ik.KEY_ID, "build": "android-licence"}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    sig = rsasig.sign(raw, ik.PUB_N, int(k["d"]), int(k["p"]), int(k["q"]))
    del k, secret
    if not rsasig.verify(raw, sig, ik.PUB_N, ik.PUB_E):
        print("The signature did not check out. Nothing was saved.")
        return 1
    lic = {"payload": base64.b64encode(raw).decode(), "sig": base64.b64encode(sig).decode()}
    code = PREFIX + base64.urlsafe_b64encode(json.dumps(lic, separators=(",", ":")).encode()).decode().rstrip("=")
    fn = re.sub(r"[^A-Za-z0-9]+", "-", store).strip("-")[:40] or "store"
    path = os.path.join(os.getcwd(), f"activation-{fn}-{machine[:8]}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(code + "\n")
    print(f"\nActivation code for {store} ({stations} stations{', until ' + expires if expires else ''}):\n\n{code}\n")
    print(f"Saved to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
