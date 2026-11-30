"""
Card reader simulator - test the whole system without any hardware.

Behaves like the ESP32 firmware: sends each "card tap" to <URL>/api/scan with
the device key, waits for the "RESULT|line1|line2" reply, and shows what the
16x2 LCD, LEDs, buzzer and gate would do.

    pip install requests
    python device_sim.py --url http://localhost:5000 --key YOUR_DEVICE_KEY
    python device_sim.py --url https://your-app.vercel.app --key YOUR_DEVICE_KEY
    python device_sim.py --url ... --key ... --tap 31C1BA75 --tap E3D2C1B0   (no prompt)
    python device_sim.py --url ... --key ... --room R201                     (classroom reader)

The device key is on the dashboard: Settings -> Device key.
Interactive mode: type a card UID and press Enter to "tap" it. Enter on an
empty line repeats the last card. Type q to quit.
"""
import argparse
import re
import sys
import time

import requests

LED = {"IN": "GREEN LED on", "OUT": "GREEN LED on", "INFO": "GREEN LED on", "DENY": "RED LED on"}
SOUND = {"IN": "beep-beep (2 short, high)", "OUT": "beep-beep (2 short, high)",
         "INFO": "beep (1 short)", "DENY": "beeeeep (1 long, low)"}


def lcd(line1, line2):
    l1, l2 = line1[:16].ljust(16), line2[:16].ljust(16)
    print("    +----------------+")
    print(f"    |{l1}|")
    print(f"    |{l2}|")
    print("    +----------------+")


def tap(session, url, uid, device, timeout, room=""):
    uid = re.sub(r"[^0-9A-Fa-f]", "", uid).upper()
    if not uid:
        print("  (not a card UID - use hex digits, e.g. 31C1BA75)")
        return
    print(f"\n[tap] Card UID: {uid}")
    lcd("Card read", uid)
    t0 = time.monotonic()
    try:
        data = {"uid": uid, "device": device}
        if room:
            data["room"] = room
        r = session.post(url, data=data, timeout=timeout)
        ms = (time.monotonic() - t0) * 1000
        line = (r.text.strip().splitlines() or [""])[0]
        print(f"  server: HTTP {r.status_code} in {ms:.0f} ms -> {line!r}")
        parts = line.split("|")
        if parts[0] not in LED:
            raise ValueError("unexpected reply")
        result, l1, l2 = (parts + ["", ""])[:3]
    except Exception as e:
        print(f"  no valid reply ({e.__class__.__name__}) - firmware treats this as DENY")
        result, l1, l2 = "DENY", "Server offline", uid

    lcd(l1, l2)
    print(f"    {LED[result]}, {SOUND[result]}")
    if result in ("IN", "OUT"):
        print("    gate: servo -> 90 deg (open) ... 2.5 s ... -> 0 deg (closed)")
    print("    then back to:  Put your card / Attendance")
    if r_status_hint(result, l1):
        print("  hint:", r_status_hint(result, l1))


def r_status_hint(result, l1):
    if l1 == "Bad API key":
        return "the --key does not match Settings -> Device key."
    if l1 == "Unknown card":
        return "register this UID on the Students page, then tap again."
    if l1 == "Server offline":
        return "is the server running and the --url correct?"
    return ""


def main():
    ap = argparse.ArgumentParser(description="RFID reader simulator for the attendance server")
    ap.add_argument("--url", required=True, help="server address, e.g. http://localhost:5000")
    ap.add_argument("--key", required=True, help="device key from Settings -> Device key")
    ap.add_argument("--device", default="simulator", help="name shown in the Arrivals feed")
    ap.add_argument("--room", default="", help="act as the reader in this classroom, e.g. R201 (empty = gate)")
    ap.add_argument("--timeout", type=float, default=8, help="seconds to wait (ESP32 waits 8, UNO 4)")
    ap.add_argument("--tap", action="append", default=[], metavar="UID",
                    help="tap these cards and exit (can be repeated)")
    ap.add_argument("--gap", type=float, default=1.0, help="seconds between --tap cards")
    args = ap.parse_args()

    url = args.url.rstrip("/")
    if not url.endswith("/api/scan"):
        url += "/api/scan"
    s = requests.Session()
    s.headers["X-API-Key"] = args.key

    print(f"Simulated reader '{args.device}'" + (f" in room {args.room}" if args.room else " at the gate") + f" -> {url}")
    lcd("Put your card", "Attendance")

    if args.tap:
        for i, uid in enumerate(args.tap):
            if i:
                time.sleep(args.gap)
            tap(s, url, uid, args.device, args.timeout, args.room)
        return

    print("\nType a card UID and press Enter to tap it (Enter = same card again, q = quit).")
    last = ""
    while True:
        try:
            uid = input("\ncard> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if uid.lower() in ("q", "quit", "exit"):
            break
        uid = uid or last
        if uid:
            last = uid
            tap(s, url, uid, args.device, args.timeout, args.room)


if __name__ == "__main__":
    sys.exit(main())
