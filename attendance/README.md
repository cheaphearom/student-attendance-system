# RFID University Attendance System (with Telegram)

Students tap an RFID card or key fob. The reader shows a greeting on the LCD, beeps, opens the servo gate, and the
server records check-in / check-out and messages the lecturer group (and optionally the student) on Telegram.

```
 ┌──────────────┐  USB serial   ┌───────────┐   HTTPS    ┌──────────────────────┐   ┌──────────────┐
 │ Arduino UNO  │──────────────▶│ bridge.py │──────────▶│  Flask app on Vercel │──▶│ Neon Postgres│
 │ + RC522, LCD │◀──────────────│  (on PC)  │◀──────────│   /api/scan          │   └──────────────┘
 └──────────────┘               └───────────┘           │   dashboard          │──▶ Telegram Bot API
 ┌──────────────┐          HTTPS over Wi-Fi              │                      │
 │ ESP32        │──────────────────────────────────────▶│                      │
 └──────────────┘                                        └──────────────────────┘
```

You can run the same server in two ways:

| | **Hosted (Vercel + Neon)** | **Local (`python app.py`)** |
|---|---|---|
| Database | Neon Postgres (`DATABASE_URL`) | SQLite file `attendance.db` |
| Arduino UNO | via `bridge.py` on the PC | server reads the serial port directly |
| ESP32 | `https://your-app.vercel.app/api/scan` | `http://<PC_IP>:5000/api/scan` |
| Dashboard | from anywhere | on the campus LAN |

```
attendance/
  server/
    app.py            Flask server: routes, attendance rules, Telegram, reports (Vercel entrypoint)
    templates/        dashboard pages (Jinja HTML): base, today, students, student, history, ...
    static/           app.css (all styles), logo.png, favicon.png
    bridge.py         UNO serial -> hosted server forwarder (runs on your PC)
    test_app.py       acceptance tests
    requirements.txt  .env.example  vercel.json  .python-version
  firmware/
    uno_attendance/uno_attendance.ino
    esp32_attendance/esp32_attendance.ino
```

---

## 1. Wiring

> ⚠️ The RC522 is a **3.3 V** module. Never connect its VCC to 5 V.

### Arduino UNO

| Part | Pin on part | UNO pin |
|---|---|---|
| RC522 | SDA (SS) | D10 |
| | SCK | D13 |
| | MOSI | D11 |
| | MISO | D12 |
| | RST | D9 |
| | 3.3V / GND | 3.3V / GND |
| | IRQ | not connected |
| LCD I2C | SDA / SCL | A4 / A5 |
| | VCC / GND | 5V / GND |
| SG90 servo | signal (orange) | D3 |
| | red / brown | 5V / GND |
| Green LED | anode → 220 Ω → | D4 (cathode → GND) |
| Red LED | anode → 220 Ω → | D5 (cathode → GND) |
| Passive buzzer | + / − | D7 / GND |

### ESP32 Dev Module

| Part | Pin on part | ESP32 GPIO |
|---|---|---|
| RC522 | SDA (SS) | 5 |
| | SCK | 18 |
| | MOSI | 23 |
| | MISO | 19 |
| | RST | 27 |
| | 3.3V / GND | 3V3 / GND |
| LCD I2C | SDA / SCL | 21 / 22 |
| | VCC / GND | 5V (VIN) / GND |
| SG90 servo | signal | 13 (power from 5V/VIN, common GND) |
| Green LED | via 220 Ω | 25 |
| Red LED | via 220 Ω | 26 |
| Passive buzzer | + | 14 |

Every pin is a `#define` at the top of each `.ino`. Change them there.

**Libraries** (Arduino IDE → Library Manager): `MFRC522` (GithubCommunity), `LiquidCrystal I2C` (Frank de Brabander),
`Servo` (built in, UNO) / `ESP32Servo` (Kevin Harrington, ESP32). Board package for ESP32: *esp32 by Espressif Systems*.

---

## 2. Telegram bot setup

1. In Telegram, open **@BotFather** → `/newbot` → choose a name and username. Copy the **token**
   (looks like `123456789:AAH...`). This is the **bot token**.
2. **Lecturer / department group:** create a group, add your bot, and send any message in the group
   (e.g. `/start@YourBot`). For a private chat, just open the bot and press **Start**.
3. Open this URL in a browser (put your token in it):
   `https://api.telegram.org/bot<TOKEN>/getUpdates`
   Find `"chat":{"id": ... }`. Group IDs are negative, like `-1001234567890`. That is the **chat ID**.
   *If `result` is empty, send another message and reload. If a group still shows nothing, in BotFather run
   `/setprivacy` → Disable, or make the bot an admin.*
4. **Students (optional):** each student opens your bot and presses **Start**. Their ID appears in `getUpdates`.
   Put it in the student's *Student's Telegram chat ID* field, so they get their own check-in/out messages.
5. On the dashboard open **Settings → Telegram**, paste the bot token and the chat ID, click **Save**, then
   **Send test message**.

Who gets what:

| Message | Lecturer group / channel | Student (own chat ID) |
|---|---|---|
| Gate check-in / check-out | short text (switch in Settings → Telegram, on by default) | short text |
| Classroom tap | — | short text |
| Unknown card | short text | — |
| Class summary (after each class) | **image card** + names (or the subject's lecturer chat) | — |
| Daily summary | **image card** + per-class details | — |
| Below the minimum in a subject | — | short text warning |

Only the summaries are images, so the chats don't fill up with pictures. Cards are drawn on the server with Pillow
and the bundled Kantumruy Pro font (`server/static/fonts`, SIL Open Font License). If Telegram rejects an image,
the same text is sent on its own.

**Bot and channel picture.** Use `server/static/telegram-avatar.png` (also at `https://<your-site>/static/telegram-avatar.png`):
- Bot: @BotFather → `/setuserpic` → choose your bot → send the image as a photo.
- Channel or group: open it → name at the top → **Edit** (pencil) → **Set photo** → choose the image → **Save**.

---

## 3a. Deploy on Vercel + Neon Postgres (hosted)

1. Push this repo to GitHub (already done if you're reading this there).
2. Go to [vercel.com/new](https://vercel.com/new) → import the repository.
   - **Root Directory:** `attendance/server` ← important
   - Framework preset: leave auto-detected (Flask / Python). No build command needed.
3. **Add the database:** Project → **Storage** → **Create Database** → **Neon** (Serverless Postgres) →
   region **Singapore (aws-ap-southeast-1)** → connect it to the project. This sets `DATABASE_URL` automatically.
   (CLI alternative: `npm i -g vercel`, `vercel link`, then `vercel integration add neon`.)
4. **That's it for environment variables.** `DATABASE_URL` (added by Neon) is the only one. Everything else is
   stored in the database. If you connected Neon after the first deploy, **Redeploy** (Deployments → ⋯ → Redeploy).
5. Open `https://<your-app>.vercel.app`. The first visit shows **Welcome! → Create the administrator account**:
   enter the university name, a username and a password (min. 8 characters). Do this right after deploying, because the
   setup page closes for good once the first admin exists.
6. You land on **Settings**. Paste the Telegram bot token and chat ID, adjust the late time if needed, and copy the
   **Device API key** for your ESP32 / UNO bridge.

`vercel.json` pins the function to `sin1` (Singapore), next to the Neon database and close to Cambodia.

**Notes for hosting**
- Your **production** URL must be public for devices to reach it. Vercel's *Deployment Protection* only protects
  preview URLs by default. Point devices at the production domain, not at a preview URL.
- On Vercel, Telegram messages are sent inside the scan request, in parallel and capped at 3 s
  (usually ~0.3 s). Serverless functions can be paused after they reply, so background threads aren't reliable there.
  Locally they run fully in the background.
- Two readers scanning the same card at once are serialized with a Postgres advisory lock, so a card can't be checked in twice.
- If `DATABASE_URL` is missing on Vercel, the dashboard shows a red warning. Data would then go to a temporary file and be lost.
- Admin passwords are stored hashed (scrypt, via Werkzeug), never in plain text. The Telegram token is never shown
  again on the page after saving.

### Arduino UNO with the hosted server: `bridge.py`

Vercel can't read your PC's USB port, so run the bridge on the PC the UNO is plugged into:

```bash
cd attendance/server
pip install pyserial requests
python bridge.py --port COM3 --url https://your-app.vercel.app --key YOUR_DEVICE_API_KEY
```

`YOUR_DEVICE_API_KEY` is shown on **Settings → Device API key**.
The bridge pings the server every 4 minutes to avoid slow cold starts, because the UNO only waits 4 s for a reply.
Use `--keepalive 0` to turn this off. If the internet is down, the LCD shows "Server offline".

### ESP32 with the hosted server

In `esp32_attendance.ino` set `WIFI_SSID`, `WIFI_PASSWORD`,
`SERVER_URL = "https://your-app.vercel.app/api/scan"` and `API_KEY` = the key from **Settings → Device API key**. Upload.
HTTPS uses `WiFiClientSecure` (encrypted, certificate not pinned; see comment in the sketch).

---

## 3b. Run locally (no internet needed except for Telegram)

```bash
cd attendance/server
python -m venv .venv
.venv\Scripts\activate        # Windows   (Linux/macOS: source .venv/bin/activate)
pip install -r requirements.txt
python app.py
```

Open <http://localhost:5000>. The first visit asks you to create the admin account; after that, log in with it.
No `.env` file is needed for SQLite.

- **UNO:** in **Settings → Arduino UNO**, enter the port (`COM3`; Device Manager → Ports shows the number), save, and
  restart `python app.py`. The server reads the port itself, so **don't** also run `bridge.py`. Close the Arduino
  Serial Monitor, because only one program can open the port.
- **ESP32:** find your PC's IP (`ipconfig` → IPv4, e.g. `192.168.1.50`) and set
  `SERVER_URL = "http://192.168.1.50:5000/api/scan"`. Allow Python through Windows Firewall (Private networks).
  The server listens on `0.0.0.0`.
- To use the same Neon cloud database locally, copy `.env.example` to `.env` and paste your Neon connection
  string into `DATABASE_URL`. You can also run a local server port other than 5000 with `PORT=8000 python app.py`.

Run the tests: `python test_app.py`

---

## 4. Who can see what

| Page | Without login | Admin |
|---|---|---|
| **Today** (counts, student table, live scan log) | ✅ view | ✅ + simulate scan, Telegram test |
| **History** | ✅ view | ✅ + download CSV |
| **Students**, **Export**, **Settings** | ❌ | ✅ |

Anyone with the link can watch attendance, for example on a TV in the office or on a lecturer's phone. Unknown card
UIDs are hidden from the public view. Registering cards, changing settings and exporting need the admin login
(top right **Admin login**).

## 4b. Registering cards

1. Tap a new card. The LCD shows **Unknown card / 31C1BA75** with a red LED and a long beep.
2. On **Today**, the live scan log shows the UID with **Register this card →**. On **Students**, recent unknown UIDs
   appear as red chips. Click one to fill the UID field.
3. Enter name (Khmer is fine), student ID, **major** and **year**, and optionally the student's Telegram chat ID →
   **Register card**. Students are grouped on the dashboard by major and year (e.g. *Computer Science, Year 2*).
4. Tap again → **Hi Sokha / IN 07:12 OK**.

No hardware yet? Use **Simulate scan** on the Today page with any UID.

## 5. Attendance rules

All times and limits below are edited in **Settings → University and rules**.

| Situation | Result | LCD |
|---|---|---|
| First scan of the day, at or before *Late after* | IN, Present | `Hi Sokha` / `IN 07:12 OK` |
| First scan, after *Late after* | IN, Late | `Hi Sokha` / `IN 07:45 LATE` |
| Again at least *Minimum minutes before check-out* later | OUT | `Bye Sokha` / `OUT 16:05` |
| Again too soon | INFO | `Already IN 07:12` |
| After check-out | INFO | `Done for today` |
| Same card within the repeat-tap window (10 s) | INFO | `Already scanned` |
| Unregistered card | DENY | `Unknown card` / UID |
| No reply in time | DENY (firmware) | `Server offline` |

Names on the LCD are ASCII-only. Khmer characters and `|` are removed, and a fully Khmer name shows as `Student`.
Use e.g. `សុខា Sokha` so the LCD gets the Latin part, while Telegram and the dashboard show the full name.

**Device protocol:** reply is one line `RESULT|line1|line2` (RESULT ∈ IN, OUT, INFO, DENY; lines ≤ 16 ASCII chars).
`POST /api/scan` with form `uid`, `device` and header `X-API-Key` returns `401` for a wrong key.

**CSV export:** Export → pick a date range. The file is UTF-8 with BOM, so Excel shows Khmer correctly. Every student
appears for every day, and missing days are marked Absent.

---

## Import students from Excel

**Students → Import** accepts an `.xlsx` file or a UTF-8 `.csv` file (comma, semicolon or tab), one row per student.
Columns: **Card UID** and **Name** (required), plus Student ID, Major, Year (1–6) and Telegram chat ID. Headers are
matched loosely (`UID`, `Full name`, `ជំនាញ`, etc. work). Click **Download template** for a ready file. A row whose
card UID already exists updates that student. Rows with errors are skipped and listed after the import.

## Holidays

**Holidays** (sidebar) lists upcoming and past holidays. Add one day or a range (e.g. Khmer New Year, 3 days). Holiday
dates never count as absent: they are left out of class days in the student record, the monthly report, the daily
summary and the trend chart; the CSV shows `Holiday`; Today/History show a holiday banner.

## Monthly Excel report

**Export → Monthly report** downloads `attendance_YYYY-MM.xlsx` with two sheets:
- **Summary** — one row per student: class days, on time, late, absent, attendance % (green ≥ 90 %, amber ≥ 80 %,
  red below) and average arrival time; filters and frozen headers.
- **Daily grid** — students × days of the month with **P** on time, **L** late, **A** absent, **H** holiday.

A *class day* is a day on which at least one student scanned, minus holidays; days before a student was registered
are not counted.

## When the internet is down (offline mode)

- **ESP32:** if Wi-Fi or the server is unreachable, the reader saves the scan in its flash memory (up to 200, kept
  through power cuts) with the real time from the internet clock (NTP), shows **Saved offline / Will sync later**,
  blinks both LEDs and keeps the gate closed (the card can't be checked). The idle screen shows **Unsent: n**. Every
  20 seconds it retries and sends saved scans oldest first; the server records them at the original tap time and the
  Telegram message says "Saved offline by the reader, sent later".
- **UNO + bridge.py:** same idea on the PC: offline scans go to `bridge_queue.jsonl` and the UNO shows
  **Saved offline**; they are sent automatically when the server answers again.
- The server accepts a saved tap time up to 7 days old.

## Daily Telegram summary

Once a day, after the time set in **Settings → Telegram → Daily summary** (default 09:00), the lecturer group gets one
message: arrived / on time / late / absent, then each major and year with the names of absent and late students.
Days when nobody scanned (weekends, holidays) are skipped. **Send summary now** sends it immediately.

- **On Vercel:** `vercel.json` has a schedule that calls `/api/daily-summary` every hour. The endpoint sends at most
  once per day and only after the configured time, so it is safe to be public. (Optionally set a `CRON_SECRET`
  environment variable to require `Authorization: Bearer <secret>`.)
- **Locally:** `python app.py` checks once a minute in the background.

## Login protection

After 5 wrong passwords for one username within 15 minutes, that username is locked for 5 minutes (30 wrong attempts
from one IP address locks that address). The lock is stored in the database, so it works on Vercel too.

## Departments (faculties)

Majors can be grouped into departments, e.g. **IT**: Software Engineering, Network Engineering, Information
Technology. Open **Departments → Add department**, give it a name, tick its majors (or type new ones), and
optionally a Telegram chat ID for that department. A student only needs a major; the department follows from it.

- **Subjects** (Timetable) are for a **whole department** (e.g. *Database Systems: all of IT, Year 2*), for
  **chosen majors** (e.g. *Routing and Switching: Network Engineering, Year 2*), or for everyone.
- Today, History and the daily summary group students as *IT · Software Engineering, Year 2*.
- **Telegram:** a department with a chat ID gets its own daily summary (only its students) and the class
  summaries of its subjects. The main channel still gets the whole university's daily summary.
  Class summaries go to the lecturer's chat if set, else the department chat, else the main channel.

## Class attendance (a reader in each classroom)

The gate reader records when a student arrives at and leaves the campus. Class attendance is separate: it records
which **classes** each student attends.

1. **Timetable → Add subject**: code, name, who takes it (a whole department, chosen majors, or everyone) and the
   year, lecturer, and optionally the lecturer's Telegram chat ID.
2. **Timetable → Add class**: subject, day of the week, start and end time, and room (e.g. `R201`). It repeats every
   week. Two classes can't be in the same room at the same time.
3. In each classroom ESP32, set `ROOM` to that room name (`const char *ROOM = "R201";`). Leave the gate reader's
   `ROOM` empty. (`bridge.py --room R201` and `device_sim.py --room R201` do the same without an ESP32.)

When a student taps in a classroom:

| Tap | Result | LCD |
|---|---|---|
| From 15 min before the start until start + 10 min | On time | `CS201 07:32 OK` |
| Later, until the class ends | Late | `CS201 07:46 LATE` |
| Already tapped for this class | Nothing changes | `CS201 at 07:32` |
| The student's major/year doesn't take this subject | Refused | `Not your class` |
| No class in this room right now | Nothing | `No class R201` |

When a class ends, every student in its group who didn't tap is marked **Absent**. The lecturer then gets one
Telegram card with the result and the absent and late names (the main group gets it if the subject has no
lecturer chat ID). Students with a chat ID get a short message for each class tap, and a **warning** when their rate in a
subject drops below the minimum (80% by default, checked once they have had 3 classes in it).

- **Classes** (menu) shows the day's sessions live: on time, late and absent counts, and who is below the minimum.
  Click a class to see its students. Anyone can view it, like Today.
- The **student page** shows the rate per subject this term.
- **Export → Class attendance (CSV)**: one row per student per class.
- **Settings → Class attendance**: minutes before the start, late minutes, minimum %, and the **term start date**
  (rates count from that day; set it each new term).
- Classes are closed within a minute whenever anyone opens a page or a reader scans, and at least once an hour
  by the Vercel schedule. Holidays are skipped. Removing a class from the timetable keeps its past attendance.

## Running a term (lecturers, permissions, changes, exams)

**Lecturer accounts.** Settings → Accounts → *Add an account* → role **Lecturer**. Then on Timetable, edit a
subject and pick the **Lecturer account**. A lecturer logs in with the same login page and only sees **My classes**,
**Exam eligibility** and History. On a class page they can:
- check faces against the list (with photos) and **change a status** by hand: on time, late, absent or excused
  (forgot the card, card shared, permission). Changes show "by Mr. Dara".
- **Cancel this class** (nobody is marked absent) or **Reschedule** it to another date, time or room, just once.

**Leave / permission.** On a student's page, *Add leave* with dates and a reason (sick, family, letter). Every class
in those days becomes **Excused**, including ones already marked absent. Excused classes don't count against the
80% (they are left out of the rate).

**Make-up classes.** Timetable → Add class → *Only on this date*.

**Repeaters and electives.** Timetable → click a subject → add students who also take it (a Year 3 student
repeating a Year 2 subject, an elective from another major), or mark one **Exempt**.

**Exam eligibility.** *Exam eligibility* shows each subject's students with classes, absences, excused and rate, and
**Eligible / Not eligible** (80% by default, Settings → Class attendance). *Excel* gives one sheet per subject with a
signature line, ready to print.

**Terms.** *Terms* → add e.g. "2026–2027 Semester 1" with its first and last day. Rates, warnings and eligibility
count per term, and outside a term no absences are counted. At the start of a new academic year, **Promote students
to the next year** moves everyone up one year (students in the final year are not changed).

**Photos (against card sharing).** Add a photo when editing a student. It shows on the class list, the gate display
and the **classroom display**: open `/display?room=R201` on a screen or tablet in the room (the class page has a
*Room display* button). Each tap shows the student's photo, so the lecturer sees if the face matches.

**Telegram bot for students.** Settings → Telegram → **Connect bot commands** (once, after deploying). Students open
your bot and send:
- `/start` → the bot replies with their chat ID (to give to the office for their student record);
- `/me` → their attendance in each subject this term, and whether they are below the minimum.

## Gate display (TV at the entrance)

Open **Gate display** in the sidebar (or `https://<your-site>/display`) on a TV or monitor next to the reader and
press the full-screen button. It shows a big clock, today's numbers and the latest arrivals; every tap appears as a
large card for a few seconds — **green** "Welcome · On time 07:12", **amber** late, **blue** goodbye, **red** unknown
card. It updates every 3 seconds, needs no login (it shows the same names as the public Today page) and supports
ខ្មែរ / EN. Tip: in Chrome, the TV's browser can start straight into it with `--kiosk https://<your-site>/display`.

## Language and dark mode

The header has a **ខ្មែរ / EN** switch and a sun/moon button. The language is remembered per browser (cookie), and the
theme follows the device setting until you pick one. Khmer covers the whole dashboard: menus, buttons, messages and
dates. The reader's LCD, Telegram messages and the CSV column names stay in English (the 16×2 LCD cannot show Khmer).

## Testing without hardware

`server/device_sim.py` behaves like the ESP32 reader: it sends taps to `/api/scan` with the device key and prints
what the LCD, LEDs, buzzer and gate would do.

```bash
cd attendance/server
pip install requests
python device_sim.py --url http://localhost:5000 --key YOUR_DEVICE_KEY
```

Type a card UID (e.g. `31C1BA75`) and press Enter to tap it, Enter on an empty line to tap the same card again, `q`
to quit. Use `--url https://your-app.vercel.app` to test the hosted server, or `--tap UID --tap UID` to tap without
the prompt. The device key is on **Settings → Device key**. Taps appear in the Arrivals feed as *simulator* and send
real Telegram messages.

## Speed

- The server keeps a small **pool of open database connections** and reuses them. Opening a new connection to
  Neon costs ~0.3–1 s, and a page used to open 3–6 of them. Set `DB_POOL_MAX` (default 8) to change the pool size.
- **Keep Vercel and Neon in the same region.** `vercel.json` runs the server in `sin1` (Singapore). Check your Neon
  project's region (Neon console → project → Settings). If Neon is in Singapore (`aws-ap-southeast-1`), it matches.
  If it is somewhere else (e.g. US East), every query crosses the ocean: either move the Neon project, or change
  `"regions"` in `vercel.json` to the Vercel region next to your database (US East = `iad1`).
- The first visit after a quiet period is slower (~1–2 s) because Neon wakes up from sleep (free plan).

## 6. Troubleshooting

| Problem | Fix |
|---|---|
| LCD lit but blank / squares | Turn the blue contrast pot on the I2C backpack. Check SDA/SCL. Firmware tries 0x27 then 0x3F; run an I2C scanner sketch if neither works. |
| `RC522 not found` | VCC must be 3.3 V. Check SDA→D10 (UNO) / GPIO5 (ESP32) and RST. Loose jumper wires are the usual cause. |
| Card never reads | Hold it flat within ~3 cm. Some phone NFC / bank cards are not MIFARE and won't read. |
| UNO always "Server offline" | Is `app.py` (local, serial port set in Settings) or `bridge.py` (hosted) running? Wrong COM port? Serial Monitor open? Baud must be 9600. |
| `PermissionError` / `Access is denied` on COM port | Another program (Serial Monitor, Cura, a second server) has the port. Close it. |
| ESP32 "WiFi failed" | ESP32 supports **2.4 GHz only**. Check SSID/password (case-sensitive). |
| ESP32 "Server offline" (local) | Use the PC's LAN IP, not `localhost`. Allow port 5000 in Windows Firewall. Both must be on the same network. |
| ESP32 "Bad API key" | `API_KEY` in the sketch must equal **Settings → Device API key** exactly. |
| ESP32 brown-out resets when the servo moves | Power the servo from a separate 5 V supply with common GND, or add a 470 µF capacitor across servo power. |
| Buzzer silent / servo jitters on ESP32 | Use a **passive** buzzer. ESP32Servo and `tone()` share LEDC timers; the sketch allocates timers 0–1 for the servo. Update the ESP32 core and ESP32Servo if they conflict. |
| No Telegram messages | Press **Send test message**. "chat not found" means wrong chat ID, or the user/group never messaged the bot. Group IDs start with `-`. |
| Forgot the admin password | Ask another admin to reset it: they delete your account and add it again in Settings. If you are the only admin, run in a SQL console (Neon dashboard → SQL Editor): `DELETE FROM admins;` then open the site to see the setup page again. |
| Vercel: red "DATABASE_URL is not set" banner | Connect the Neon database under Storage, then redeploy. |
| First scan of the morning is slow | That's a cold start (function + Neon waking up). `bridge.py` keeps it warm. ESP32 waits up to 8 s. |
| Wrong times / everyone Late | In **Settings → University and rules**, set the time zone to `Asia/Phnom_Penh` and check *Late after*. On Windows, install `tzdata` (it's in requirements.txt). |
| Khmer looks garbled in Excel | Use the dashboard's CSV export (it has a BOM). Open it by double-clicking, not via "Import text" with another encoding. |
