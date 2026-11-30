"""
USB-serial bridge for the Arduino UNO when the server is hosted on Vercel.

Vercel cannot open your PC's COM port, so this small script runs on the PC the
UNO is plugged into. It reads "UID:XXXXXXXX" lines from the UNO, POSTs them to
<SERVER_URL>/api/scan (same API the ESP32 uses) and writes the reply line back.

    pip install pyserial requests
    python bridge.py --port COM3 --url https://your-app.vercel.app --key YOUR_KEY

YOUR_KEY is the "Device API key" shown on the dashboard's Settings page.

Offline mode: if the server can't be reached, the scan is saved in
bridge_queue.jsonl (next to this file) with the real tap time, the UNO shows
"Saved offline", and the saved scans are sent automatically - oldest first -
as soon as the server answers again.

Not needed when you run app.py locally with the UNO serial port set in Settings: the local server
reads the serial port itself.
"""
import argparse
import json
import os
import threading
import time

import requests
import serial  # pyserial

ap = argparse.ArgumentParser(description="UNO serial <-> attendance server bridge")
ap.add_argument("--port", required=True, help="e.g. COM3 or /dev/ttyUSB0")
ap.add_argument("--baud", type=int, default=9600)
ap.add_argument("--url", required=True, help="server base URL, e.g. https://your-app.vercel.app")
ap.add_argument("--key", required=True, help="Device API key from the dashboard's Settings page")
ap.add_argument("--device", default="uno-bridge")
ap.add_argument("--room", default="", help="classroom name from the Timetable (empty = gate reader)")
ap.add_argument("--timeout", type=float, default=3.5,
                help="seconds to wait for the server (UNO gives up after 4 s)")
ap.add_argument("--queue", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "bridge_queue.jsonl"),
                help="file for scans saved while the server is offline")
ap.add_argument("--keepalive", type=int, default=240,
                help="ping the server every N seconds to avoid cold starts (0 = off)")
args = ap.parse_args()

SCAN_URL = args.url.rstrip("/") + "/api/scan"
PING_URL = args.url.rstrip("/") + "/api/ping"
http = requests.Session()
http.headers["X-API-Key"] = args.key


def keepalive():
    while True:
        try:
            http.get(PING_URL, timeout=10)
        except Exception:
            pass
        time.sleep(args.keepalive)


send_lock = threading.Lock()  # keeps saved scans and new scans in order


def post(uid, ts=None):
    """One scan to the server. Returns the reply line, or None if unreachable."""
    data = {"uid": uid, "device": args.device}
    if args.room:
        data["room"] = args.room
    if ts:
        data["ts"] = str(int(ts))
    try:
        r = http.post(SCAN_URL, data=data, timeout=args.timeout)
    except Exception as e:
        print(f"[bridge] server unreachable: {e}")
        return None
    line = r.text.strip().splitlines()[0] if r.text.strip() else ""
    if line.split("|")[0] in ("IN", "OUT", "INFO", "DENY"):
        return line
    print(f"[bridge] unexpected reply HTTP {r.status_code}: {r.text[:100]!r}")
    return None if r.status_code >= 500 else "DENY|Server error|"


def load_queue():
    try:
        with open(args.queue, encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]
    except FileNotFoundError:
        return []


def save_queue(items):
    tmp = args.queue + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for it in items:
            f.write(json.dumps(it) + "\n")
    os.replace(tmp, args.queue)


def flush_queue():
    """Send saved scans oldest first; stop at the first failure. True when empty."""
    items = load_queue()
    while items:
        reply = post(items[0]["uid"], items[0]["ts"])
        if reply is None:
            save_queue(items)
            return False
        print(f"[bridge] synced {items[0]['uid']} ({time.strftime('%H:%M:%S', time.localtime(items[0]['ts']))}) -> {reply}")
        items.pop(0)
        save_queue(items)
    return True


def forward(uid):
    with send_lock:
        tap = time.time()
        reply = post(uid) if flush_queue() else None
        if reply is None:
            items = load_queue()
            items.append({"uid": uid, "ts": int(tap)})
            save_queue(items)
            print(f"[bridge] saved offline ({len(items)} waiting)")
            return "INFO|Saved offline|Will sync later"
        return reply


def sync_worker():
    while True:
        time.sleep(20)
        if load_queue():
            with send_lock:
                flush_queue()


if args.keepalive > 0:
    threading.Thread(target=keepalive, daemon=True).start()
threading.Thread(target=sync_worker, daemon=True).start()
if load_queue():
    print(f"[bridge] {len(load_queue())} saved offline scans waiting to be sent")

print(f"[bridge] {args.port} @ {args.baud}  ->  {SCAN_URL}")
while True:
    try:
        with serial.Serial(args.port, args.baud, timeout=1) as ser:
            time.sleep(2)  # the UNO resets when the port opens
            ser.reset_input_buffer()
            print("[bridge] connected, waiting for cards...")
            while True:
                line = ser.readline().decode("ascii", errors="ignore").strip()
                if not line.startswith("UID:"):
                    continue
                uid = line[4:].strip()
                t0 = time.monotonic()
                reply = forward(uid)
                ser.write((reply + "\n").encode("ascii", errors="ignore"))
                print(f"[bridge] {uid} -> {reply}  ({(time.monotonic() - t0) * 1000:.0f} ms)")
    except serial.SerialException as e:
        print(f"[bridge] serial error: {e} - retrying in 5 s")
        time.sleep(5)
    except KeyboardInterrupt:
        break
