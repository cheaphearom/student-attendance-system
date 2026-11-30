# Test the ESP32 firmware with your real system — no hardware

This is `esp32_attendance.ino` adapted for the free **Wokwi** simulator (https://wokwi.com).
Wokwi simulates the ESP32 **with internet**, so this talks to your real site: scans are recorded,
the dashboard and gate display update, and Telegram messages are sent.
Only the RC522 is missing in Wokwi, so you **type a card UID** in the Serial Monitor instead of tapping a card.

## Steps
1. wokwi.com → **New project → ESP32**.
2. Replace `sketch.ino` and `diagram.json` with the files in this folder, and add `libraries.txt`
   (or Library Manager → add **LiquidCrystal I2C** and **ESP32Servo**).
3. In `sketch.ino` set `API_KEY` to your key (site → **Settings → Device key → Copy**). Check `SERVER_URL`.
4. Press **▶ Start**. The LCD shows *Connecting WiFi*, then *WiFi connected*, then *Put your card*.
5. Click the Serial Monitor input and type a UID, then Enter.

## What to type
| Type | LCD / outputs | Website / Telegram |
|---|---|---|
| a registered UID, e.g. `31C1BA75` | `Hi Sokha / IN 08:05 OK` (or LATE), green LED, 2 beeps, servo opens | check-in on Today + gate display, ✅ Telegram |
| the same UID again | `Already scanned` | – |
| `E3D2C1B0` (not registered) | `Unknown card`, red LED, long beep | red chip on Students, 🚫 Telegram |
| `offline`, then a UID | `Saved offline / Will sync later`, idle shows `Unsent: 1`, gate stays closed | nothing yet |
| `online` | within ~20 s the saved scan is sent | appears with the **original tap time**, Telegram says "sent later" |
| `queue` | prints how many scans are waiting | – |

The first request after a quiet period can take a few seconds (Vercel + Neon waking up); the sketch waits up to 8 s.
