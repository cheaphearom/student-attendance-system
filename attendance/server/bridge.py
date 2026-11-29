"""
USB-serial bridge for the Arduino UNO when the server is hosted on Vercel.

Vercel cannot open your PC's COM port, so this small script runs on the PC the
UNO is plugged into. It reads "UID:XXXXXXXX" lines from the UNO, POSTs them to
<SERVER_URL>/api/scan (same API the ESP32 uses) and writes the reply line back.

    pip install pyserial requests
    python bridge.py --port COM3 --url https://your-app.vercel.app --key YOUR_KEY

YOUR_KEY is the "Device API key" shown on the dashboard's Settings page.

Not needed when you run app.py locally with the UNO serial port set in Settings: the local server
reads the serial port itself.
"""
import argparse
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
ap.add_argument("--timeout", type=float, default=3.5,
                help="seconds to wait for the server (UNO gives up after 4 s)")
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


def forward(uid):
    try:
        r = http.post(SCAN_URL, data={"uid": uid, "device": args.device}, timeout=args.timeout)
        line = r.text.strip().splitlines()[0] if r.text.strip() else ""
        if line.split("|")[0] in ("IN", "OUT", "INFO", "DENY"):
            return line
        print(f"[bridge] unexpected reply HTTP {r.status_code}: {r.text[:100]!r}")
        return "DENY|Server error|"
    except Exception as e:
        print(f"[bridge] server unreachable: {e}")
        return "DENY|Server offline|"


if args.keepalive > 0:
    threading.Thread(target=keepalive, daemon=True).start()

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
