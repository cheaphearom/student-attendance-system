"""
RFID Student Attendance System - Flask server
=============================================

Receives RFID scans from:
  * Arduino UNO over USB serial (line "UID:31C1BA75\\n", reply "RESULT|line1|line2\\n")
  * ESP32 over Wi-Fi (POST /api/scan, form fields uid + device, header X-API-Key)

Records attendance, sends Telegram notifications, and serves a web dashboard.

Configuration
-------------
The ONLY environment variable is DATABASE_URL (Postgres / Neon). When it is
empty a local SQLite file is used. Everything else - university name, Telegram,
rules, device API key, admin accounts - lives in the database and is edited
on the dashboard's Settings page. On first visit you create the admin account.

Run locally:  python app.py
"""

import csv
import hashlib
import hmac
import html
import io
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from zoneinfo import ZoneInfo

import requests
from flask import (Flask, Response, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)
from markupsafe import Markup
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------------------
# Environment: only DATABASE_URL (optionally from a local .env file)
# ---------------------------------------------------------------------------
def load_dotenv(path):
    """Minimal .env loader. Real environment variables take priority."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            os.environ.setdefault(key, value)


load_dotenv(os.path.join(BASE_DIR, ".env"))

DATABASE_URL = (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or "").strip()
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
ON_VERCEL = bool(os.environ.get("VERCEL"))  # set by the Vercel platform itself
# Not user configuration: SQLite path for local runs and tests.
DB_PATH = os.environ.get("DB_PATH") or ("/tmp/attendance.db" if ON_VERCEL else os.path.join(BASE_DIR, "attendance.db"))


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
SCHEMA_SQLITE = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS admins (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS students (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    uid            TEXT NOT NULL UNIQUE,
    student_code   TEXT,
    name           TEXT NOT NULL,
    major          TEXT,
    year           INTEGER,
    chat_id        TEXT,
    created_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attendance (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    day        TEXT NOT NULL,
    check_in   TEXT,
    check_out  TEXT,
    status     TEXT,
    UNIQUE(student_id, day)
);
CREATE TABLE IF NOT EXISTS scans (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    uid    TEXT NOT NULL,
    ts     TEXT NOT NULL,
    result TEXT NOT NULL,
    source TEXT
);
CREATE INDEX IF NOT EXISTS idx_scans_uid_ts ON scans(uid, ts);
CREATE INDEX IF NOT EXISTS idx_scans_ts ON scans(ts);
CREATE INDEX IF NOT EXISTS idx_attendance_day ON attendance(day);
CREATE TABLE IF NOT EXISTS holidays (
    day  TEXT PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS login_failures (
    key          TEXT PRIMARY KEY,
    count        INTEGER NOT NULL,
    first_at     TEXT NOT NULL,
    locked_until TEXT
);
"""
# Same schema for Postgres. Dates/times stay TEXT so both backends behave identically.
SCHEMA_PG = SCHEMA_SQLITE.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")

if USE_PG:
    import psycopg
    from psycopg.rows import dict_row
    IntegrityErrors = (sqlite3.IntegrityError, psycopg.IntegrityError)
else:
    IntegrityErrors = (sqlite3.IntegrityError,)


class Conn:
    """Tiny wrapper so the rest of the code can use '?' placeholders on both backends."""

    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params=()):
        if USE_PG:
            sql = sql.replace("?", "%s")
        return self.raw.execute(sql, params)

    def lock(self, key):
        """Serialize work on `key` across serverless instances (Postgres only)."""
        if USE_PG:
            self.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (key,))


@contextmanager
def db():
    if USE_PG:
        # prepare_threshold=None: safe with Neon's pooled (PgBouncer) endpoint
        raw = psycopg.connect(DATABASE_URL, row_factory=dict_row, prepare_threshold=None,
                              connect_timeout=10)
    else:
        raw = sqlite3.connect(DB_PATH, timeout=10)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys = ON")
    try:
        yield Conn(raw)
        raw.commit()
    except Exception:
        raw.rollback()
        raise
    finally:
        raw.close()


# ---------------------------------------------------------------------------
# Settings (stored in the `settings` table)
# ---------------------------------------------------------------------------
DEFAULTS = {
    "school_name": "My University",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "timezone": "Asia/Phnom_Penh",
    "late_after": "07:30",
    "checkout_after_minutes": "60",
    "scan_cooldown_seconds": "10",
    "telegram_max_wait": "3",
    "serial_port": "",      # local server only (Arduino UNO over USB)
    "serial_baud": "9600",
    "summary_enabled": "1",   # daily Telegram summary to the lecturer group
    "summary_time": "09:00",
    "summary_sent_day": "",
}
GENERATED = {  # created once with random values
    "secret_key": lambda: secrets.token_hex(32),
    "device_api_key": lambda: secrets.token_urlsafe(18),
}


class Settings(dict):
    def int(self, key):
        try:
            return int(self.get(key) or DEFAULTS.get(key, 0))
        except ValueError:
            return int(DEFAULTS.get(key, 0))

    def float(self, key):
        try:
            return float(self.get(key) or DEFAULTS.get(key, 0))
        except ValueError:
            return float(DEFAULTS.get(key, 0))

    @property
    def tz(self):
        try:
            return ZoneInfo(self.get("timezone") or "Asia/Phnom_Penh")
        except Exception:
            return timezone(timedelta(hours=7))

    @property
    def late_after(self):
        try:
            h, m = (self.get("late_after") or "07:30").split(":")
            return f"{int(h):02d}:{int(m):02d}"
        except ValueError:
            return "07:30"

    def now(self):
        return datetime.now(self.tz)


def load_settings(conn):
    cfg = Settings(DEFAULTS)
    for r in conn.execute("SELECT key, value FROM settings").fetchall():
        cfg[r["key"]] = r["value"]
    return cfg


def save_settings(conn, values):
    for k, v in values.items():
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (k, str(v)))


def migrate_students(conn):
    """Older databases had class_name / parent_chat_id. Add the university columns
    (major, year, chat_id) and copy the old values over once."""
    if USE_PG:
        cols = {r["column_name"] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'students'").fetchall()}
    else:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(students)").fetchall()}
    for col, typ in (("major", "TEXT"), ("year", "INTEGER"), ("chat_id", "TEXT")):
        if col not in cols:
            conn.execute(f"ALTER TABLE students ADD COLUMN {col} {typ}")
            if col == "major" and "class_name" in cols:
                conn.execute("UPDATE students SET major = class_name")
            if col == "chat_id" and "parent_chat_id" in cols:
                conn.execute("UPDATE students SET chat_id = parent_chat_id")


_db_ready = False
_db_ready_lock = threading.Lock()
_secret_key = None


def ensure_db():
    """Create tables and generated secrets once per process."""
    global _db_ready, _secret_key
    if _db_ready:
        return
    with _db_ready_lock:
        if _db_ready:
            return
        with db() as conn:
            if USE_PG:
                conn.lock("schema-init")  # avoid concurrent DDL on parallel cold starts
                for stmt in SCHEMA_PG.split(";"):
                    if stmt.strip():
                        conn.raw.execute(stmt)
            else:
                conn.raw.executescript(SCHEMA_SQLITE)
            migrate_students(conn)
            for key, make in GENERATED.items():
                # DO NOTHING keeps the first value if two instances race
                conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                             "ON CONFLICT(key) DO NOTHING", (key, make()))
            _secret_key = conn.execute("SELECT value FROM settings WHERE key = 'secret_key'").fetchone()["value"]
        _db_ready = True


def get_cfg():
    """Settings for the current request (loaded once per request)."""
    if "cfg" not in g:
        ensure_db()
        with db() as conn:
            g.cfg = load_settings(conn)
    return g.cfg



# ---------------------------------------------------------------------------
# Languages: English (default) and Khmer. English text is the key.
# ---------------------------------------------------------------------------
LANGS = ("en", "km")
KM = {
    # navigation / layout
    "Today": "ថ្ងៃនេះ", "History": "ប្រវត្តិ", "Students": "និស្សិត", "Export": "នាំចេញ",
    "Settings": "ការកំណត់", "Log out": "ចាកចេញ", "Admin login": "ចូលសម្រាប់អ្នកគ្រប់គ្រង",
    "Menu": "ម៉ឺនុយ", "Attendance": "វត្តមាន", "Administrator": "អ្នកគ្រប់គ្រង",
    "Change password": "ប្តូរពាក្យសម្ងាត់", "Are you sure?": "តើអ្នកប្រាកដទេ?", "Cancel": "បោះបង់",
    "Confirm": "បញ្ជាក់", "Open menu": "បើកម៉ឺនុយ", "Close": "បិទ", "Dark mode": "ផ្ទៃងងឹត",
    "Light mode": "ផ្ទៃភ្លឺ", "Language": "ភាសា", "University time": "ម៉ោងសាកលវិទ្យាល័យ",
    # setup / login
    "Set up": "រៀបចំ", "First-time setup": "ការរៀបចំលើកដំបូង",
    "Create the admin account": "បង្កើតគណនីអ្នកគ្រប់គ្រង",
    "You only do this once. After that, this page is closed and admins sign in with the account below.":
        "អ្នកធ្វើវាតែម្តងប៉ុណ្ណោះ។ បន្ទាប់មក ទំព័រនេះនឹងបិទ ហើយអ្នកគ្រប់គ្រងចូលដោយប្រើគណនីខាងក្រោម។",
    "University name": "ឈ្មោះសាកលវិទ្យាល័យ", "Username": "ឈ្មោះអ្នកប្រើ", "Password": "ពាក្យសម្ងាត់",
    "At least 8 characters.": "យ៉ាងតិច ៨ តួអក្សរ។", "Repeat password": "បញ្ចូលពាក្យសម្ងាត់ម្តងទៀត",
    "Create account": "បង្កើតគណនី", "Sign in to manage students and settings.": "ចូលដើម្បីគ្រប់គ្រងនិស្សិត និងការកំណត់។",
    "Log in": "ចូល", "View today's attendance without logging in": "មើលវត្តមានថ្ងៃនេះដោយមិនចាំបាច់ចូល",
    # today / history
    "Attendance report": "របាយការណ៍វត្តមាន", "Date": "កាលបរិច្ឆេទ", "Download CSV": "ទាញយក CSV",
    "Arrived": "បានមកដល់", "Arrived so far": "មកដល់ហើយ", "of {n} students": "ក្នុងចំណោម {n} នាក់",
    "On time": "ទាន់ម៉ោង", "Late": "យឺត", "Absent": "អវត្តមាន", "Present": "ទាន់ម៉ោង",
    "No students registered yet": "មិនទាន់មាននិស្សិតចុះឈ្មោះនៅឡើយ", "Register students": "ចុះឈ្មោះនិស្សិត",
    "An admin needs to register the students' cards first.": "អ្នកគ្រប់គ្រងត្រូវចុះឈ្មោះកាតរបស់និស្សិតជាមុនសិន។",
    "{a} of {b} in": "មក {a}/{b}", "Student": "និស្សិត", "Time in": "ម៉ោងចូល", "Time out": "ម៉ោងចេញ",
    "Status": "ស្ថានភាព", "Recent scans": "ការស្កេនថ្មីៗ", "Live": "ផ្ទាល់", "Offline": "ដាច់ការតភ្ជាប់",
    "Loading…": "កំពុងផ្ទុក…", "Try a card": "សាកល្បងកាត",
    "Card UID, without a reader": "លេខ UID កាត (មិនចាំបាច់ម៉ាស៊ីនអាន)", "Scan": "ស្កេន",
    "Reader would show:": "អេក្រង់ម៉ាស៊ីននឹងបង្ហាញ៖",
    "Messages go to the lecturer group, and to students who have a chat ID.":
        "សារត្រូវផ្ញើទៅក្រុមសាស្ត្រាចារ្យ និងទៅនិស្សិតដែលមាន Chat ID។",
    "Not set up yet. Add the bot token and chat ID in": "មិនទាន់រៀបចំនៅឡើយ។ បញ្ចូល Bot token និង Chat ID នៅក្នុង",
    "Send test message": "ផ្ញើសារសាកល្បង", "In": "ចូល", "Out": "ចេញ", "Again": "ម្តងទៀត",
    "Denied": "បដិសេធ", "Unknown card": "កាតមិនស្គាល់", "Register": "ចុះឈ្មោះ",
    "No cards scanned yet today.": "ថ្ងៃនេះមិនទាន់មានការស្កេនកាតនៅឡើយ។", "No major set": "មិនទាន់កំណត់ជំនាញ",
    # students
    "{n} registered": "បានចុះឈ្មោះ {n} នាក់", "Add student": "បន្ថែមនិស្សិត",
    "Unknown cards scanned recently: {n}. Click one to register it.":
        "មានកាតមិនស្គាល់ {n} ត្រូវបានស្កេនថ្មីៗនេះ។ ចុចលើកាតដើម្បីចុះឈ្មោះ។",
    "Last scanned {t}": "ស្កេនចុងក្រោយ {t}",
    "Search by name, student ID or card UID": "ស្វែងរកតាមឈ្មោះ អត្តលេខ ឬលេខកាត",
    "Search students": "ស្វែងរកនិស្សិត", "Filter by major": "ច្រោះតាមជំនាញ", "Filter by year": "ច្រោះតាមឆ្នាំ",
    "All majors": "គ្រប់ជំនាញ", "All years": "គ្រប់ឆ្នាំ", "Year {n}": "ឆ្នាំទី {n}", "Major": "ជំនាញ",
    "Year": "ឆ្នាំ", "Card UID": "លេខកាត (UID)", "Yes": "មាន", "Edit": "កែប្រែ", "Delete": "លុប",
    "Delete {name}?": "លុប {name}?",
    "This also deletes all of their attendance records. This can't be undone.":
        "វានឹងលុបកំណត់ត្រាវត្តមានទាំងអស់របស់និស្សិតនេះដែរ។ មិនអាចត្រឡប់វិញបានទេ។",
    "Delete student": "លុបនិស្សិត", "No students match your search.": "រកមិនឃើញនិស្សិតដែលត្រូវនឹងការស្វែងរក។",
    "No students yet": "មិនទាន់មាននិស្សិត",
    "Tap a new card on the reader, or add a student by hand.": "ស្កេនកាតថ្មីនៅម៉ាស៊ីនអាន ឬបន្ថែមនិស្សិតដោយដៃ។",
    "Register a new RFID card.": "ចុះឈ្មោះកាត RFID ថ្មី។", "Register card {uid}.": "ចុះឈ្មោះកាត {uid}។",
    "Full name": "ឈ្មោះពេញ",
    "Write Khmer and Latin. The reader's screen only shows the Latin part.":
        "សរសេរជាអក្សរខ្មែរ និងឡាតាំង។ អេក្រង់ម៉ាស៊ីនអានបង្ហាញតែអក្សរឡាតាំងប៉ុណ្ណោះ។",
    "Student ID": "អត្តលេខនិស្សិត", "Student's Telegram chat ID": "Telegram Chat ID របស់និស្សិត",
    "Optional": "មិនបង្ខំ",
    "If set, the student also gets their own check-in and check-out messages.":
        "បើបញ្ចូល និស្សិតក៏នឹងទទួលបានសារចូល និងចេញផ្ទាល់ខ្លួនដែរ។",
    "Edit student": "កែប្រែព័ត៌មាននិស្សិត", "Save changes": "រក្សាទុកការផ្លាស់ប្តូរ",
    # export
    "Export to Excel": "នាំចេញទៅ Excel", "From": "ពី", "To": "ដល់",
    "One row per student per day, including absences. The file opens directly in Excel with Khmer names shown correctly.":
        "មួយជួរសម្រាប់និស្សិតម្នាក់ក្នុងមួយថ្ងៃ រួមទាំងអវត្តមាន។ ឯកសារបើកក្នុង Excel បានភ្លាមៗ ហើយបង្ហាញឈ្មោះជាអក្សរខ្មែរបានត្រឹមត្រូវ។",
    # settings
    "University and rules": "សាកលវិទ្យាល័យ និងច្បាប់", "Late after": "យឺតបន្ទាប់ពីម៉ោង",
    "24-hour time, e.g. 07:30": "ម៉ោង ២៤ ឧ. 07:30", "Time zone": "តំបន់ម៉ោង", "e.g. Asia/Phnom_Penh": "ឧ. Asia/Phnom_Penh",
    "Earliest check-out": "ចេញបានឆាប់បំផុត", "Minutes after arriving": "នាទីក្រោយពេលមកដល់",
    "Ignore repeat taps": "មិនរាប់ការស្កេនដដែលៗ", "Seconds": "វិនាទី", "Save": "រក្សាទុក",
    "Saved, ends in {x}. Leave empty to keep it.": "បានរក្សាទុក (ចុងបញ្ចប់ {x})។ ទុកទទេដើម្បីរក្សាដដែល។",
    "From @BotFather, e.g. 123456789:AAH…": "ពី @BotFather ឧ. 123456789:AAH…",
    "Remove the saved token": "លុប token ដែលបានរក្សាទុក",
    "Lecturer or department group chat ID": "Chat ID ក្រុមសាស្ត្រាចារ្យ ឬដេប៉ាតឺម៉ង់",
    "Device key": "សោឧបករណ៍",
    "Readers use this key to send scans. Copy it into {a} in the ESP32 sketch, or pass it to {b} for the Arduino UNO.":
        "ម៉ាស៊ីនអានប្រើសោនេះដើម្បីផ្ញើការស្កេន។ ចម្លងវាទៅ {a} ក្នុង ESP32 sketch ឬប្រើជាមួយ {b} សម្រាប់ Arduino UNO។",
    "Save the new device key?": "រក្សាទុកសោឧបករណ៍ថ្មី?",
    "Readers using the old key stop working until you put the new key in the ESP32 sketch and the UNO bridge.":
        "ម៉ាស៊ីនអានដែលប្រើសោចាស់នឹងឈប់ដំណើរការ រហូតដល់អ្នកដាក់សោថ្មីក្នុង ESP32 sketch និង UNO bridge។",
    "Save key": "រក្សាទុកសោ", "Copy": "ចម្លង", "Copied": "បានចម្លង", "New key": "សោថ្មី",
    "Admins": "អ្នកគ្រប់គ្រង", "(you)": "(អ្នក)", "Since {d}": "ចាប់ពី {d}",
    "Remove admin {u}?": "ដកអ្នកគ្រប់គ្រង {u} ចេញ?", "They will no longer be able to log in.": "គាត់នឹងមិនអាចចូលបានទៀតទេ។",
    "Remove": "ដកចេញ", "Add an admin": "បន្ថែមអ្នកគ្រប់គ្រង", "Password, 8+ characters": "ពាក្យសម្ងាត់ ៨ តួអក្សរឡើង",
    "Add": "បន្ថែម", "Change your password": "ប្តូរពាក្យសម្ងាត់របស់អ្នក", "Current password": "ពាក្យសម្ងាត់បច្ចុប្បន្ន",
    "New password": "ពាក្យសម្ងាត់ថ្មី", "Change": "ប្តូរ", "Arduino UNO on this computer": "Arduino UNO នៅលើកុំព្យូទ័រនេះ",
    "Serial port": "ច្រក Serial", "Leave empty if no UNO is plugged in": "ទុកទទេ បើមិនបានដោត UNO",
    "Restart python app.py after changing this.": "ចាប់ផ្តើម python app.py ឡើងវិញក្រោយផ្លាស់ប្តូរ។",
    # flash messages
    "Username is required and the password must be at least 8 characters.":
        "ត្រូវការឈ្មោះអ្នកប្រើ ហើយពាក្យសម្ងាត់ត្រូវមានយ៉ាងតិច ៨ តួអក្សរ។",
    "Passwords do not match.": "ពាក្យសម្ងាត់មិនដូចគ្នា។",
    "Admin account created. Next: add Telegram details and copy the device API key.":
        "បានបង្កើតគណនីអ្នកគ្រប់គ្រង។ បន្ទាប់៖ បញ្ចូលព័ត៌មាន Telegram និងចម្លងសោឧបករណ៍។",
    "Wrong username or password.": "ឈ្មោះអ្នកប្រើ ឬពាក្យសម្ងាត់មិនត្រឹមត្រូវ។",
    "Add the Telegram bot token and chat ID in Settings first.": "សូមបញ្ចូល Telegram bot token និង Chat ID ក្នុងការកំណត់ជាមុនសិន។",
    "Test message sent ✔": "បានផ្ញើសារសាកល្បង ✔", "Telegram error {code}: {desc}": "កំហុស Telegram {code}៖ {desc}",
    "Could not reach Telegram: {e}": "មិនអាចភ្ជាប់ទៅ Telegram៖ {e}",
    "UID and name are required.": "ត្រូវការលេខកាត និងឈ្មោះ។", "Updated {name}.": "បានកែប្រែ {name}។",
    "Registered {name} ({uid}).": "បានចុះឈ្មោះ {name} ({uid})។",
    "Card {uid} is already registered to another student.": "កាត {uid} ត្រូវបានចុះឈ្មោះឱ្យនិស្សិតផ្សេងរួចហើយ។",
    "Student deleted.": "បានលុបនិស្សិត។",
    "Unknown time zone. Use an IANA name like Asia/Phnom_Penh.": "តំបន់ម៉ោងមិនត្រឹមត្រូវ។ សូមប្រើឈ្មោះ IANA ដូចជា Asia/Phnom_Penh។",
    "Late-after time must be HH:MM, e.g. 07:30.": "ម៉ោងយឺតត្រូវជាទម្រង់ HH:MM ឧ. 07:30។",
    "Minutes and seconds must be whole numbers.": "នាទី និងវិនាទីត្រូវជាចំនួនគត់។",
    "Settings saved.": "បានរក្សាទុកការកំណត់។", "Telegram settings saved.": "បានរក្សាទុកការកំណត់ Telegram។",
    "API key must be at least 8 characters: letters, digits, - or _.": "សោត្រូវមានយ៉ាងតិច ៨ តួ៖ អក្សរ លេខ - ឬ _។",
    "Device API key saved. Update it on your ESP32 / bridge.": "បានរក្សាទុកសោឧបករណ៍។ សូមកែវានៅលើ ESP32 / bridge។",
    "Serial settings saved. Restart python app.py to apply.": "បានរក្សាទុកការកំណត់ Serial។ ចាប់ផ្តើម python app.py ឡើងវិញដើម្បីប្រើ។",
    "Admin {u} added.": "បានបន្ថែមអ្នកគ្រប់គ្រង {u}។", "Username {u} already exists.": "ឈ្មោះអ្នកប្រើ {u} មានរួចហើយ។",
    "You can't delete your own account.": "អ្នកមិនអាចលុបគណនីផ្ទាល់ខ្លួនបានទេ។", "Admin deleted.": "បានលុបអ្នកគ្រប់គ្រង។",
    "Current password is wrong.": "ពាក្យសម្ងាត់បច្ចុប្បន្នមិនត្រឹមត្រូវ។",
    "New password must be at least 8 characters.": "ពាក្យសម្ងាត់ថ្មីត្រូវមានយ៉ាងតិច ៨ តួអក្សរ។",
    "Password changed.": "បានប្តូរពាក្យសម្ងាត់។",
    "DATABASE_URL is not set: data is stored in a temporary file and WILL BE LOST. Connect a Neon database in Vercel → Storage, then redeploy.":
        "មិនទាន់កំណត់ DATABASE_URL៖ ទិន្នន័យត្រូវបានរក្សាទុកក្នុងឯកសារបណ្តោះអាសន្ន ហើយនឹងបាត់បង់។ សូមភ្ជាប់ Neon នៅ Vercel → Storage រួច Redeploy។",
}
KM.update({
    "Overview": "ទិដ្ឋភាពទូទៅ", "Manage": "គ្រប់គ្រង", "System": "ប្រព័ន្ធ",
    "Hello, {name}": "សួស្តី {name}", "vs yesterday": "ធៀបនឹងម្សិលមិញ", "vs previous day": "ធៀបនឹងថ្ងៃមុន",
    "same as yesterday": "ដូចម្សិលមិញ", "same as previous day": "ដូចថ្ងៃមុន",
    "Attendance, last 30 days": "វត្តមាន ៣០ ថ្ងៃចុងក្រោយ", "students": "នាក់",
    "Arrived students": "និស្សិតបានមកដល់",
})
KM.update({
    "Attendance record": "កំណត់ត្រាវត្តមាន", "All students": "និស្សិតទាំងអស់", "Attendance rate": "អត្រាវត្តមាន",
    "{n} of {m} class days": "{n} ក្នុងចំណោម {m} ថ្ងៃសិក្សា", "days": "ថ្ងៃ", "Average arrival": "ម៉ោងមកដល់ជាមធ្យម",
    "No class": "គ្មានការសិក្សា", "Not registered yet": "មិនទាន់ចុះឈ្មោះ", "Previous month": "ខែមុន",
    "Next month": "ខែបន្ទាប់", "This month": "ខែនេះ", "Day by day": "ប្រចាំថ្ងៃ",
    "No class days in this month yet.": "ខែនេះមិនទាន់មានថ្ងៃសិក្សានៅឡើយ។",
    "A class day is a day when at least one student scanned a card.": "ថ្ងៃសិក្សា គឺជាថ្ងៃដែលមាននិស្សិតយ៉ាងហោចណាស់ម្នាក់បានស្កេនកាត។",
    "View attendance": "មើលវត្តមាន", "Registered": "ចុះឈ្មោះ", "Day": "ថ្ងៃ",
    "Mon": "ច", "Tue": "អ", "Wed": "ពុ", "Thu": "ព្រ", "Fri": "សុ", "Sat": "ស", "Sun": "អា",
})
KM.update({
    # import
    "Import": "នាំចូល", "Import students": "នាំចូលនិស្សិត",
    "Upload an Excel (.xlsx) or CSV file. One row per student.": "បញ្ចូលឯកសារ Excel (.xlsx) ឬ CSV។ មួយជួរសម្រាប់និស្សិតម្នាក់។",
    "Columns": "ជួរឈរ", "required": "ចាំបាច់", "optional": "មិនបង្ខំ",
    "If a card UID already exists, that student is updated.": "បើលេខកាតមានរួចហើយ ព័ត៌មាននិស្សិតនោះនឹងត្រូវកែប្រែ។",
    "Download template": "ទាញយកគំរូ", "File": "ឯកសារ", "Import file": "នាំចូលឯកសារ",
    "Choose a file to import.": "សូមជ្រើសរើសឯកសារដើម្បីនាំចូល។",
    "Could not read the file. Use .xlsx or a UTF-8 .csv file.": "មិនអាចអានឯកសារបានទេ។ សូមប្រើ .xlsx ឬ .csv (UTF-8)។",
    "The file needs a header row with at least the columns: card UID, name.": "ឯកសារត្រូវមានជួរក្បាលដែលមានយ៉ាងហោចណាស់ជួរឈរ៖ card UID, name។",
    "Import finished: {a} added, {u} updated, {s} skipped.": "នាំចូលរួចរាល់៖ បន្ថែម {a} កែប្រែ {u} រំលង {s}។",
    "Skipped rows": "ជួរដែលបានរំលង", "row {n}": "ជួរ {n}", "missing card UID": "ខ្វះលេខកាត",
    "missing name": "ខ្វះឈ្មោះ", "year must be 1–6": "ឆ្នាំត្រូវជា 1–6", "duplicate card UID in file": "លេខកាតស្ទួនក្នុងឯកសារ",
    "too many rows (max {n})": "ជួរច្រើនពេក (អតិបរមា {n})",
    # lockout
    "Too many failed logins. Try again in {m} minutes.": "ចូលខុសច្រើនដងពេក។ សូមព្យាយាមម្តងទៀតក្នុងរយៈពេល {m} នាទី។",
    # summary
    "Daily summary": "សង្ខេបប្រចាំថ្ងៃ",
    "Send a daily attendance summary to the lecturer group": "ផ្ញើសង្ខេបវត្តមានប្រចាំថ្ងៃទៅក្រុមសាស្ត្រាចារ្យ",
    "Send at": "ផ្ញើនៅម៉ោង", "Send summary now": "ផ្ញើសង្ខេបឥឡូវនេះ",
    "Sent once a day after this time, with absent and late students per major and year.":
        "ផ្ញើម្តងក្នុងមួយថ្ងៃបន្ទាប់ពីម៉ោងនេះ ជាមួយនិស្សិតអវត្តមាន និងយឺត តាមជំនាញ និងឆ្នាំ។",
    "Summary settings saved.": "បានរក្សាទុកការកំណត់សង្ខេប។", "Summary sent ✔": "បានផ្ញើសង្ខេប ✔",
    "No summary today: nobody has scanned yet.": "គ្មានសង្ខេបថ្ងៃនេះ៖ មិនទាន់មាននរណាម្នាក់ស្កេនកាត។",
    "Last sent: {d}": "ផ្ញើចុងក្រោយ៖ {d}", "Not sent yet": "មិនទាន់ផ្ញើ",
    "Time must be HH:MM, e.g. 09:00.": "ម៉ោងត្រូវជាទម្រង់ HH:MM ឧ. 09:00។",
    "Last 7 class days": "៧ ថ្ងៃសិក្សាចុងក្រោយ",
})
KM.update({
    "Holidays": "ថ្ងៃឈប់សម្រាក", "Holiday": "ថ្ងៃឈប់សម្រាក", "Add holiday": "បន្ថែមថ្ងៃឈប់សម្រាក",
    "Holiday name": "ឈ្មោះថ្ងៃឈប់សម្រាក", "First day": "ថ្ងៃដំបូង", "Last day": "ថ្ងៃចុងក្រោយ",
    "Leave empty for a single day": "ទុកទទេ បើតែមួយថ្ងៃ",
    "Holidays never count as absent, even if some students scan a card.":
        "ថ្ងៃឈប់សម្រាកមិនរាប់ជាអវត្តមានទេ ទោះបីមាននិស្សិតខ្លះស្កេនកាតក៏ដោយ។",
    "No holidays added yet.": "មិនទាន់មានថ្ងៃឈប់សម្រាកនៅឡើយ។", "Upcoming": "ខាងមុខ", "Past": "កន្លងមក",
    "Added {n} holiday day(s).": "បានបន្ថែមថ្ងៃឈប់សម្រាក {n} ថ្ងៃ។", "Holiday removed.": "បានលុបថ្ងៃឈប់សម្រាក។",
    "Enter a name and a valid date range (max 60 days).": "សូមបញ្ចូលឈ្មោះ និងចន្លោះកាលបរិច្ឆេទត្រឹមត្រូវ (អតិបរមា ៦០ ថ្ងៃ)។",
    "Remove holiday {d}?": "លុបថ្ងៃឈប់សម្រាក {d}?", "Holiday: {name}": "ថ្ងៃឈប់សម្រាក៖ {name}",
    "No attendance is counted today.": "ថ្ងៃនេះមិនរាប់វត្តមានទេ។",
    "No attendance is counted on this day.": "ថ្ងៃនេះមិនរាប់វត្តមានទេ។",
    "Monthly report": "របាយការណ៍ប្រចាំខែ", "Month": "ខែ", "Download Excel report": "ទាញយករបាយការណ៍ Excel",
    "Daily records (CSV)": "កំណត់ត្រាប្រចាំថ្ងៃ (CSV)",
    "One Excel file: a summary sheet with each student's class days, on time, late, absent, attendance rate and average arrival, and a daily grid sheet.":
        "ឯកសារ Excel មួយ៖ សន្លឹកសង្ខេបដែលមានថ្ងៃសិក្សា ទាន់ម៉ោង យឺត អវត្តមាន អត្រាវត្តមាន និងម៉ោងមកដល់ជាមធ្យម របស់និស្សិតម្នាក់ៗ និងសន្លឹកតារាងប្រចាំថ្ងៃ។",
})
KM.update({
    "Gate display": "អេក្រង់ច្រកចូល", "Tap your card": "សូមស្កេនកាតរបស់អ្នក", "Welcome": "សូមស្វាគមន៍",
    "Goodbye": "លាហើយ", "Left at {t}": "ចេញម៉ោង {t}", "Already scanned": "បានស្កេនរួចហើយ",
    "Please see the office": "សូមទាក់ទងការិយាល័យ", "Full screen": "ពេញអេក្រង់", "Recent": "ថ្មីៗ",
    "Hello": "សួស្តី", "Open the gate display on a TV at the entrance.": "បើកអេក្រង់នេះនៅលើទូរទស្សន៍នៅច្រកចូល។",
})
KM_DAYS = ["ច័ន្ទ", "អង្គារ", "ពុធ", "ព្រហស្បតិ៍", "សុក្រ", "សៅរ៍", "អាទិត្យ"]
KM_MONTHS = ["មករា", "កុម្ភៈ", "មីនា", "មេសា", "ឧសភា", "មិថុនា", "កក្កដា", "សីហា", "កញ្ញា", "តុលា", "វិច្ឆិកា", "ធ្នូ"]


def current_lang():
    try:
        return g.get("lang", "en")
    except RuntimeError:  # outside a request
        return "en"


def _(text, **kw):
    """Translate an English UI string to the visitor's language."""
    if current_lang() == "km":
        text = KM.get(text, text)
    return text.format(**kw) if kw else text


def long_date(d):
    if current_lang() == "km":
        return f"ថ្ងៃ{KM_DAYS[d.weekday()]} ទី{d.day} ខែ{KM_MONTHS[d.month - 1]} ឆ្នាំ{d.year}"
    return f"{d:%A}, {d.day} {d:%B %Y}"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def normalize_uid(uid):
    """'31 c1:ba-75' -> '31C1BA75'. Keeps only hex digits."""
    return re.sub(r"[^0-9A-F]", "", (uid or "").upper())


def lcd_text(text, limit=16):
    """ASCII-only, no '|', no control chars, max 16 chars."""
    text = "".join(ch for ch in (text or "") if 32 <= ord(ch) < 127 and ch != "|")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def lcd_name(name):
    return lcd_text(name) or "Student"


def fmt_reply(result, line1, line2=""):
    return f"{result}|{lcd_text(line1)}|{lcd_text(line2)}"


# ---------------------------------------------------------------------------
# Telegram (never blocks the scan for long, never crashes)
# ---------------------------------------------------------------------------
def telegram_post(token, chat_id, text, timeout=10):
    return requests.post(f"https://api.telegram.org/bot{token}/sendMessage", data={
        "chat_id": chat_id, "text": text,
        "parse_mode": "HTML", "disable_web_page_preview": "true",
    }, timeout=timeout)


def telegram_post_photo(token, chat_id, png, caption, timeout=10):
    return requests.post(f"https://api.telegram.org/bot{token}/sendPhoto", data={
        "chat_id": chat_id, "caption": caption, "parse_mode": "HTML",
    }, files={"photo": ("attendance.png", png, "image/png")}, timeout=timeout)


def _telegram_send_one(token, chat_id, text, timeout, photo=None):
    """Send a photo card with `text` as caption (or plain text if no photo).
    Falls back to a text message if the photo upload fails."""
    try:
        if photo:
            r = telegram_post_photo(token, chat_id, photo, text, timeout)
            if r.status_code == 200:
                return
            print(f"[telegram] {chat_id}: photo HTTP {r.status_code} {r.text[:200]} - sending text instead")
        r = telegram_post(token, chat_id, text, timeout)
        if r.status_code != 200:
            print(f"[telegram] {chat_id}: HTTP {r.status_code} {r.text[:200]}")
    except Exception as e:
        print(f"[telegram] {chat_id}: {e}")


def telegram_notify(cfg, text, student_chat_id=None, staff=True, photo=None):
    """Fire-and-forget. Never raises.

    Local server: pure background threads, the scan reply is never delayed.
    Vercel: there is no long-lived process and threads may be frozen once the
    response is sent, so we send in parallel and wait at most
    `telegram_max_wait` seconds before replying (usually ~0.3 s).
    """
    token = cfg.get("telegram_bot_token", "").strip()
    if not token:
        return
    chat_ids = []
    staff_id = cfg.get("telegram_chat_id", "").strip()  # lecturer / department group
    if staff and staff_id:
        chat_ids.append(staff_id)
    if student_chat_id and student_chat_id.strip() and student_chat_id.strip() not in chat_ids:
        chat_ids.append(student_chat_id.strip())
    threads = [threading.Thread(target=_telegram_send_one, daemon=True,
                                args=(token, cid, text, (2, 4) if ON_VERCEL else 10, photo)) for cid in chat_ids]
    for t in threads:
        t.start()
    if ON_VERCEL:
        deadline = time.monotonic() + cfg.float("telegram_max_wait")
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))


def study_label(st):
    """'Computer Science, Year 2'"""
    major = (st["major"] or "").strip()
    year = st["year"]
    if major and year:
        return f"{major}, Year {year}"
    return major or (f"Year {year}" if year else "-")


# Telegram messages are image cards (cards.py) with a short plain-text caption.
def msg_check_in(cfg, st, day, t, late):
    e = html.escape
    code = f" ({e(st['student_code'])})" if st["student_code"] else ""
    return (f"<b>Check-in · {'Late' if late else 'On time'}</b>\n"
            f"{e(st['name'])}{code}\n"
            f"{e(study_label(st))}\n"
            f"{day} {t[:5]} · {e(cfg['school_name'])}")


def msg_check_out(cfg, st, day, t, check_in):
    e = html.escape
    code = f" ({e(st['student_code'])})" if st["student_code"] else ""
    return (f"<b>Check-out</b>\n"
            f"{e(st['name'])}{code}\n"
            f"{e(study_label(st))}\n"
            f"{day} {t[:5]} · arrived {check_in} · {e(cfg['school_name'])}")


def msg_unknown(cfg, uid, day, t):
    return (f"<b>Unknown card</b>\n"
            f"UID <code>{html.escape(uid)}</code> is not registered\n"
            f"{day} {t[:5]} · {html.escape(cfg['school_name'])}")


def card_png(kind, cfg, name, sub, hm, date_line, status, header):
    """Image card for Telegram, or None if it can't be drawn (then text is sent)."""
    try:
        import cards
        return cards.render_card(kind, cfg["school_name"], name, sub, hm, date_line, status, header=header)
    except Exception as ex:
        print(f"[telegram] card not drawn: {ex}")
        return None


def card_sub(st):
    parts = [st["student_code"] or "", study_label(st) if (st["major"] or st["year"]) else ""]
    return "  ·  ".join(p for p in parts if p)


def english_date(day):
    d = date.fromisoformat(day)
    return f"{d:%A}, {d.day} {d:%B %Y}"


# ---------------------------------------------------------------------------
# Scan processing (shared by serial + HTTP + dashboard simulator)
# ---------------------------------------------------------------------------
scan_lock = threading.Lock()  # serial thread + HTTP threads in one process


def process_scan(raw_uid, source="unknown", at=None):
    """Returns the reply line 'RESULT|line1|line2' (without newline).

    `at` (aware datetime) is the real tap time for scans a reader saved while
    offline and sends later; None means "now"."""
    uid = normalize_uid(raw_uid)
    if not uid:
        return fmt_reply("DENY", "Invalid card", "")
    ensure_db()

    with scan_lock:
        notify = None  # (text, student_chat_id)
        with db() as conn:
            # Serverless: several instances may handle scans at once.
            conn.lock("scan:" + uid)
            cfg = load_settings(conn)
            ts = at.astimezone(cfg.tz) if at else cfg.now()
            day, hm, hms = ts.strftime("%Y-%m-%d"), ts.strftime("%H:%M"), ts.strftime("%H:%M:%S")

            st = conn.execute("SELECT * FROM students WHERE uid = ?", (uid,)).fetchone()
            if st is None:
                result, reply = "DENY", fmt_reply("DENY", "Unknown card", uid)
                notify = (msg_unknown(cfg, uid, day, hms), None,
                          ("unknown", "Unknown card", f"Card UID  {uid}  ·  not registered", hm, english_date(day), "Unknown", "Security"))
            else:
                name = lcd_name(st["name"])
                last = conn.execute(
                    "SELECT ts FROM scans WHERE uid = ? AND result != 'DENY' "
                    "ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
                recent = False
                if last:
                    try:
                        age = (ts - datetime.fromisoformat(last["ts"])).total_seconds()
                        recent = 0 <= age < cfg.int("scan_cooldown_seconds")
                    except ValueError:
                        pass

                att = conn.execute("SELECT * FROM attendance WHERE student_id = ? AND day = ?",
                                   (st["id"], day)).fetchone()

                if recent:
                    result, reply = "INFO", fmt_reply("INFO", f"Hi {name}", "Already scanned")
                elif att is None or not att["check_in"]:
                    late = hm > cfg.late_after
                    conn.execute(
                        "INSERT INTO attendance (student_id, day, check_in, status) "
                        "VALUES (?, ?, ?, ?) ON CONFLICT(student_id, day) DO UPDATE "
                        "SET check_in = excluded.check_in, status = excluded.status",
                        (st["id"], day, hms, "Late" if late else "Present"))
                    result = "IN"
                    reply = fmt_reply("IN", f"Hi {name}", f"IN {hm} {'LATE' if late else 'OK'}")
                    notify = (msg_check_in(cfg, st, day, hms, late), st["chat_id"],
                              ("late" if late else "ontime", st["name"], card_sub(st), hm, english_date(day),
                               "Late" if late else "On time", "Check-in"))
                elif att["check_out"]:
                    result, reply = "INFO", fmt_reply("INFO", f"Hi {name}", "Done for today")
                else:
                    cin = datetime.combine(ts.date(), datetime.strptime(att["check_in"], "%H:%M:%S").time(), ts.tzinfo)
                    if ts - cin >= timedelta(minutes=cfg.int("checkout_after_minutes")):
                        conn.execute("UPDATE attendance SET check_out = ? WHERE id = ?", (hms, att["id"]))
                        result = "OUT"
                        reply = fmt_reply("OUT", f"Bye {name}", f"OUT {hm}")
                        notify = (msg_check_out(cfg, st, day, hms, att["check_in"][:5]), st["chat_id"],
                                  ("out", st["name"], card_sub(st), hm,
                                   f"Arrived {att['check_in'][:5]}  ·  {english_date(day)}", "Check-out", "Check-out"))
                    else:
                        result = "INFO"
                        reply = fmt_reply("INFO", f"Hi {name}", f"Already IN {att['check_in'][:5]}")

            conn.execute("INSERT INTO scans (uid, ts, result, source) VALUES (?, ?, ?, ?)",
                         (uid, ts.isoformat(timespec="seconds"), result, source))

    if notify:
        text, chat, card = notify
        if at:
            text += "\n<i>Saved offline by the reader, sent later</i>"
        photo = card_png(card[0], cfg, *card[1:]) if cfg.get("telegram_bot_token") else None
        telegram_notify(cfg, text, chat, photo=photo)
    print(f"[scan] {hms} {source:<8} {uid:<16} -> {reply}" + (" (offline)" if at else ""))
    return reply


# ---------------------------------------------------------------------------
# Serial bridge for Arduino UNO (local server only)
# ---------------------------------------------------------------------------
serial_status = {"enabled": False, "port": "", "connected": False, "error": ""}


def serial_worker(port, baud):
    try:
        import serial  # pyserial
    except ImportError:
        serial_status["error"] = "pyserial not installed"
        print("[serial] pyserial is not installed: pip install pyserial")
        return

    while True:
        try:
            print(f"[serial] opening {port} @ {baud}")
            with serial.Serial(port, baud, timeout=1) as ser:
                serial_status.update(connected=True, error="")
                time.sleep(2)  # UNO resets when the port opens
                ser.reset_input_buffer()
                print(f"[serial] connected to {port}")
                while True:
                    line = ser.readline().decode("ascii", errors="ignore").strip()
                    if not line.startswith("UID:"):
                        continue
                    reply = process_scan(line[4:], source="serial")
                    ser.write((reply + "\n").encode("ascii", errors="ignore"))
                    ser.flush()
        except Exception as e:
            serial_status.update(connected=False, error=str(e))
            print(f"[serial] {e} - retrying in 5 s")
            time.sleep(5)


# ---------------------------------------------------------------------------
# Templates live in templates/*.html, styles in static/app.css
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------
class AttendanceApp(Flask):
    """secret_key comes from the database (generated on first start), so
    sessions work across all serverless instances with no env variable."""

    @property
    def secret_key(self):
        ensure_db()
        return _secret_key

    @secret_key.setter
    def secret_key(self, value):
        pass


app = AttendanceApp(__name__)
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SECURE=ON_VERCEL)

try:
    ensure_db()
except Exception as e:  # e.g. database unreachable; retried on first request
    print(f"[db] init failed: {e}")

# Anyone can VIEW today's attendance and history. Everything that changes data,
# shows card UIDs / settings, or exports files needs an admin login.
PUBLIC_ENDPOINTS = {"login", "logout", "setup", "api_scan", "api_ping", "static", "set_lang", "api_daily_summary",
                    "today", "history", "api_scans", "api_summary", "display"}


app.jinja_env.globals["_"] = _
with open(os.path.join(BASE_DIR, "static", "app.css"), "rb") as _css:
    app.jinja_env.globals["asset_v"] = hashlib.sha1(_css.read()).hexdigest()[:10]


@app.before_request
def load_user():
    g.lang = request.cookies.get("lang") if request.cookies.get("lang") in LANGS else "en"
    g.admin = None
    if request.endpoint in ("api_scan", "api_ping", "static", "api_daily_summary"):
        return  # devices and static files (logo): no session / settings needed here
    cfg = get_cfg()
    with db() as conn:
        has_admin = conn.execute("SELECT 1 FROM admins LIMIT 1").fetchone() is not None
        if session.get("admin_id"):
            g.admin = conn.execute("SELECT id, username FROM admins WHERE id = ?",
                                   (session["admin_id"],)).fetchone()
    if not has_admin and request.endpoint != "setup":
        return redirect(url_for("setup"))
    if g.admin is None and request.endpoint not in PUBLIC_ENDPOINTS:
        session.pop("admin_id", None)
        return redirect(url_for("login", next=request.path))


@app.context_processor
def inject_globals():
    warn = ""
    if ON_VERCEL and not USE_PG:
        warn = _("DATABASE_URL is not set: data is stored in a temporary file and WILL BE LOST. "
                 "Connect a Neon database in Vercel → Storage, then redeploy.")
    cfg = g.get("cfg") or Settings(DEFAULTS)
    return {"school": cfg.get("school_name"), "db_warning": warn, "cfg": cfg, "on_vercel": ON_VERCEL}


def parse_day(s, default=None):
    try:
        return date.fromisoformat(s).isoformat()
    except (TypeError, ValueError):
        return default or get_cfg().now().date().isoformat()


def day_report(day):
    with db() as conn:
        rows = conn.execute(
            "SELECT s.id, s.name, s.student_code, s.major, s.year, a.check_in, a.check_out, "
            "COALESCE(a.status, 'Absent') AS status FROM students s "
            "LEFT JOIN attendance a ON a.student_id = s.id AND a.day = ? "
            "ORDER BY s.major, s.year, s.name", (day,)).fetchall()
    counts = {"total": len(rows),
              "present": sum(r["status"] == "Present" for r in rows),
              "late": sum(r["status"] == "Late" for r in rows),
              "absent": sum(r["status"] == "Absent" for r in rows)}
    return rows, counts


def report_ctx(day):
    """Template context for the hero + per-class tables (Today and History)."""
    rows, counts = day_report(day)
    groups = {}
    for r in rows:
        key = ((r["major"] or "").strip().lower() or "~", r["year"] or 99)
        major = (r["major"] or "").strip()
        yr = _("Year {n}", n=r["year"]) if r["year"] else ""
        label = ", ".join(x for x in (major, yr) if x) or _("No major set")
        groups.setdefault(key, (label, []))[1].append(r)
    d = date.fromisoformat(day)
    prev = (d - timedelta(days=1)).isoformat()
    first = (d - timedelta(days=29)).isoformat()
    with db() as conn:
        per_day = {r["day"]: r for r in conn.execute(
            "SELECT day, SUM(CASE WHEN status = 'Present' THEN 1 ELSE 0 END) AS present, "
            "SUM(CASE WHEN status = 'Late' THEN 1 ELSE 0 END) AS late "
            "FROM attendance WHERE day BETWEEN ? AND ? GROUP BY day", (first, day)).fetchall()}
    with db() as conn:
        hol = holidays_between(conn, first, day)
    for h in hol:
        per_day.pop(h, None)  # holidays don't count in the chart or the "vs yesterday" numbers
    total = counts["total"]
    pr = per_day.get(prev)
    p_present, p_late = (int(pr["present"] or 0), int(pr["late"] or 0)) if pr else (0, 0)
    prev_counts = {"arrived": p_present + p_late, "present": p_present, "late": p_late,
                   "absent": max(total - p_present - p_late, 0)}
    trend = []
    for i in range(30):
        di = d - timedelta(days=29 - i)
        r = per_day.get(di.isoformat())
        trend.append({"day": di.isoformat(), "label": f"{di.day}/{di.month}",
                      "present": int(r["present"] or 0) if r else 0, "late": int(r["late"] or 0) if r else 0})
    is_today = day == get_cfg().now().date().isoformat()
    return {"day": day, "rows": rows, "counts": counts, "groups": [groups[k] for k in sorted(groups)],
            "day_label": long_date(d), "prev": prev_counts, "trend": trend, "holiday": hol.get(day),
            "trend_max": max([total] + [t["present"] + t["late"] for t in trend] + [1]),
            "spark": spark_series(trend, total),
            "vs": _("vs yesterday") if is_today else _("vs previous day"),
            "same": _("same as yesterday") if is_today else _("same as previous day"),
            "past": day < get_cfg().now().date().isoformat()}


def holidays_between(conn, start, end):
    """{day: name} for holidays between two ISO dates (inclusive)."""
    return {r["day"]: r["name"] for r in conn.execute(
        "SELECT day, name FROM holidays WHERE day BETWEEN ? AND ?", (start, end)).fetchall()}


def class_days_between(conn, start, end):
    """Days anyone scanned, minus holidays (ISO strings)."""
    days = {r["day"] for r in conn.execute(
        "SELECT DISTINCT day FROM attendance WHERE day BETWEEN ? AND ?", (start, end)).fetchall()}
    return days - set(holidays_between(conn, start, end))


def spark_series(trend, total):
    """Last 7 class days (days anyone scanned) for the KPI sparklines."""
    days = [t for t in trend if t["present"] + t["late"] > 0][-7:]
    return {"arrived": [t["present"] + t["late"] for t in days], "present": [t["present"] for t in days],
            "late": [t["late"] for t in days], "absent": [max(total - t["present"] - t["late"], 0) for t in days]}


def spark_svg(values, color):
    """Tiny inline SVG trend line (no chart library)."""
    if len(values) < 2:
        return ""
    w, h, pad = 84, 30, 3
    hi = max(max(values), 1)
    step = (w - 2 * pad) / (len(values) - 1)
    pts = [(pad + i * step, h - pad - (v / hi) * (h - 2 * pad)) for i, v in enumerate(values)]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    area = f"{pad},{h - pad} " + line + f" {pts[-1][0]:.1f},{h - pad}"
    lx, ly = pts[-1]
    return Markup(f'<svg class="spark" viewBox="0 0 {w} {h}" width="{w}" height="{h}" aria-hidden="true">'
                  f'<polygon points="{area}" fill="{color}" opacity=".12"/>'
                  f'<polyline points="{line}" fill="none" stroke="{color}" stroke-width="2" '
                  f'stroke-linecap="round" stroke-linejoin="round"/>'
                  f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="2.6" fill="{color}"/></svg>')


app.jinja_env.globals["spark_svg"] = spark_svg


def safe_next(nxt):
    return nxt if nxt and nxt.startswith("/") and not nxt.startswith("//") else url_for("today")


@app.route("/lang/<code>")
def set_lang(code):
    """Switch the dashboard language (remembered in a cookie for a year)."""
    back = request.referrer or url_for("today")
    if not back.startswith(request.host_url):
        back = url_for("today")
    resp = redirect(back)
    if code in LANGS:
        resp.set_cookie("lang", code, max_age=365 * 24 * 3600, samesite="Lax")
    return resp


# ----- first-run setup / auth -----
@app.route("/setup", methods=["GET", "POST"])
def setup():
    with db() as conn:
        if conn.execute("SELECT 1 FROM admins LIMIT 1").fetchone():
            return redirect(url_for("login"))
    if request.method == "POST":
        f = request.form
        username = (f.get("username") or "").strip()
        pw = f.get("password") or ""
        if not username or len(pw) < 8:
            flash(_("Username is required and the password must be at least 8 characters."), "error")
        elif pw != f.get("password2"):
            flash(_("Passwords do not match."), "error")
        else:
            with db() as conn:
                conn.lock("admin-setup")
                if conn.execute("SELECT 1 FROM admins LIMIT 1").fetchone():
                    return redirect(url_for("login"))  # someone finished setup first
                conn.execute("INSERT INTO admins (username, password_hash, created_at) VALUES (?, ?, ?)",
                             (username, generate_password_hash(pw), get_cfg().now().isoformat(timespec="seconds")))
                save_settings(conn, {"school_name": (f.get("school_name") or "").strip() or "My University"})
                aid = conn.execute("SELECT id FROM admins WHERE username = ?", (username,)).fetchone()["id"]
            session.clear()
            session["admin_id"] = aid
            flash(_("Admin account created. Next: add Telegram details and copy the device API key."), "ok")
            return redirect(url_for("settings"))
    return render_template("setup.html")



# ---------------------------------------------------------------------------
# Login lockout (stored in the database so it works across serverless instances)
# ---------------------------------------------------------------------------
LOCK_USER_FAILS = 5      # wrong passwords for one username ...
LOCK_IP_FAILS = 30       # ... or from one IP (higher: a whole campus can share one IP)
LOCK_WINDOW = timedelta(minutes=15)
LOCK_TIME = timedelta(minutes=5)


def client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    return (fwd.split(",")[0].strip() or request.remote_addr or "?")[:64]


def lock_keys(username):
    return [("user:" + username.lower()[:64], LOCK_USER_FAILS), ("ip:" + client_ip(), LOCK_IP_FAILS)]


def locked_minutes(conn, keys):
    now = datetime.now(timezone.utc)
    worst = 0
    for key, _limit in keys:
        r = conn.execute("SELECT locked_until FROM login_failures WHERE key = ?", (key,)).fetchone()
        if r and r["locked_until"]:
            until = datetime.fromisoformat(r["locked_until"])
            if until > now:
                worst = max(worst, int((until - now).total_seconds() // 60) + 1)
    return worst


def register_failure(conn, keys):
    now = datetime.now(timezone.utc)
    for key, limit in keys:
        conn.lock("login:" + key)
        r = conn.execute("SELECT count, first_at FROM login_failures WHERE key = ?", (key,)).fetchone()
        if r is None or now - datetime.fromisoformat(r["first_at"]) > LOCK_WINDOW:
            count, first = 1, now
        else:
            count, first = r["count"] + 1, datetime.fromisoformat(r["first_at"])
        locked = (now + LOCK_TIME).isoformat() if count >= limit else None
        if locked:
            count, first = 0, now  # start counting again after the lock
        conn.execute("INSERT INTO login_failures (key, count, first_at, locked_until) VALUES (?, ?, ?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET count = excluded.count, first_at = excluded.first_at, "
                     "locked_until = COALESCE(excluded.locked_until, login_failures.locked_until)",
                     (key, count, first.isoformat(), locked))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        keys = lock_keys(username)
        with db() as conn:
            minutes = locked_minutes(conn, keys)
            a = None if minutes else conn.execute(
                "SELECT id, password_hash FROM admins WHERE username = ?", (username,)).fetchone()
        if minutes:
            flash(_("Too many failed logins. Try again in {m} minutes.", m=minutes), "error")
            return render_template("login.html"), 429
        if a and check_password_hash(a["password_hash"], request.form.get("password") or ""):
            with db() as conn:
                conn.execute("DELETE FROM login_failures WHERE key = ?", (keys[0][0],))
            session.clear()
            session["admin_id"] = a["id"]
            return redirect(safe_next(request.args.get("next")))
        with db() as conn:
            register_failure(conn, keys)
        time.sleep(0.5)  # slow down guessing
        flash(_("Wrong username or password."), "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ----- dashboard -----
@app.route("/")
def today():
    cfg = get_cfg()
    day = cfg.now().date().isoformat()
    serial_text = ""
    if serial_status["enabled"]:
        serial_text = f"{serial_status['port']} " + ("connected" if serial_status["connected"]
                                                     else f"not connected ({serial_status['error'] or 'waiting'})")
    return render_template("today.html", active="today", **report_ctx(day),
                           tg_ok=bool(cfg.get("telegram_bot_token") and cfg.get("telegram_chat_id")),
                           serial_text=serial_text, last_reply=session.pop("last_reply", None))


@app.route("/api/scans")
def api_scans():
    day = get_cfg().now().date().isoformat()
    with db() as conn:
        rows = conn.execute(
            "SELECT sc.id, sc.uid, sc.ts, sc.result, sc.source, st.name, a.status, a.check_in FROM scans sc "
            "LEFT JOIN students st ON st.uid = sc.uid "
            "LEFT JOIN attendance a ON a.student_id = st.id AND a.day = ? "
            "WHERE sc.ts LIKE ? ORDER BY sc.ts DESC, sc.id DESC LIMIT 30", (day, day + "%")).fetchall()
    admin = g.admin is not None
    return jsonify([{"id": r["id"], "uid": r["uid"] if admin else None, "time": r["ts"][11:19], "result": r["result"],
                     "source": r["source"], "name": r["name"], "registered": r["name"] is not None,
                     "status": r["status"], "check_in": (r["check_in"] or "")[:5]}
                    for r in rows])


@app.route("/api/summary")
def api_summary():
    """Today's counts for the live KPI cards and the gate display."""
    day = get_cfg().now().date().isoformat()
    _rows, c = day_report(day)
    with db() as conn:
        hol = conn.execute("SELECT name FROM holidays WHERE day = ?", (day,)).fetchone()
    t = c["total"] or 1
    return jsonify({"total": c["total"], "arrived": c["present"] + c["late"], "present": c["present"],
                    "late": c["late"], "absent": c["absent"],
                    "present_pct": round(100 * c["present"] / t), "late_pct": round(100 * c["late"] / t),
                    "absent_pct": round(100 * c["absent"] / t), "holiday": hol["name"] if hol else None})


@app.route("/display")
def display():
    """Full-screen gate display for a TV at the entrance (no login, like the public Today page)."""
    get_cfg()
    return render_template("display.html")


@app.route("/simulate", methods=["POST"])
def simulate():
    session["last_reply"] = process_scan(request.form.get("uid", ""), source="web")
    return redirect(url_for("today"))


@app.route("/test-telegram", methods=["POST"])
def test_telegram():
    cfg = get_cfg()
    token, chat_id = cfg.get("telegram_bot_token"), cfg.get("telegram_chat_id")
    back = request.referrer if request.referrer and "/settings" in request.referrer else url_for("today")
    if not token or not chat_id:
        flash(_("Add the Telegram bot token and chat ID in Settings first."), "error")
        return redirect(url_for("settings"))
    try:
        now = cfg.now()
        caption = (f"<b>Test message</b>\nThe attendance bot is connected.\n"
                   f"{now:%Y-%m-%d %H:%M} · {html.escape(cfg['school_name'])}")
        png = card_png("info", cfg, "Telegram is connected", "Check-in and check-out messages will look like this",
                       now.strftime("%H:%M"), english_date(now.date().isoformat()), "Test", "Test message")
        r = (telegram_post_photo(token, chat_id, png, caption) if png
             else telegram_post(token, chat_id, caption))
        if r.ok:
            flash(_("Test message sent ✔"), "ok")
        else:
            try:
                desc = r.json().get("description", r.text)
            except ValueError:
                desc = r.text
            flash(_("Telegram error {code}: {desc}", code=r.status_code, desc=desc[:200]), "error")
    except Exception as e:
        flash(_("Could not reach Telegram: {e}", e=e), "error")
    return redirect(back)


# ----- students -----
@app.route("/students")
def students():
    with db() as conn:
        rows = conn.execute("SELECT * FROM students ORDER BY major, year, name").fetchall()
        majors = [r["major"] for r in conn.execute(
            "SELECT DISTINCT major FROM students WHERE major IS NOT NULL AND major != '' ORDER BY major").fetchall()]
        unknown = conn.execute(
            "SELECT uid, MAX(ts) AS last FROM scans WHERE uid NOT IN (SELECT uid FROM students) "
            "GROUP BY uid ORDER BY last DESC LIMIT 12").fetchall()
        edit = None
        if (request.args.get("edit") or "").isdigit():
            edit = conn.execute("SELECT * FROM students WHERE id = ?", (int(request.args["edit"]),)).fetchone()
    return render_template("students.html", active="students", rows=rows, edit=edit, majors=majors,
                           unknown=unknown, prefill=normalize_uid(request.args.get("uid", "")))



# ----- bulk import -----
IMPORT_MAX_ROWS = 5000
IMPORT_COLUMNS = {  # normalised header -> field
    "uid": "uid", "carduid": "uid", "card": "uid", "cardid": "uid", "rfid": "uid", "លេខកាត": "uid",
    "name": "name", "fullname": "name", "studentname": "name", "ឈ្មោះ": "name", "ឈ្មោះពេញ": "name",
    "studentid": "student_code", "id": "student_code", "code": "student_code", "studentcode": "student_code",
    "អត្តលេខ": "student_code", "អត្តលេខនិស្សិត": "student_code",
    "major": "major", "department": "major", "ជំនាញ": "major",
    "year": "year", "yearlevel": "year", "ឆ្នាំ": "year", "ឆ្នាំទី": "year",
    "telegram": "chat_id", "chatid": "chat_id", "telegramchatid": "chat_id", "studentstelegramchatid": "chat_id",
}


def read_table(filename, data):
    """Rows (lists of strings) from an .xlsx or .csv upload."""
    if filename.lower().endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        rows = []
        for r in wb.worksheets[0].iter_rows(values_only=True):
            cells = []
            for v in r:
                if v is None:
                    v = ""
                elif isinstance(v, float) and v.is_integer():
                    v = int(v)  # Excel stores 55443322 as 55443322.0
                cells.append(str(v).strip())
            rows.append(cells)
        return rows
    for enc in ("utf-8-sig", "utf-16"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("encoding")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    return [[c.strip() for c in r] for r in csv.reader(io.StringIO(text), dialect)]


@app.route("/students/import", methods=["POST"])
def import_students():
    f = request.files.get("file")
    if not f or not f.filename:
        flash(_("Choose a file to import."), "error")
        return redirect(url_for("students"))
    try:
        rows = read_table(f.filename, f.read())
    except Exception:
        flash(_("Could not read the file. Use .xlsx or a UTF-8 .csv file."), "error")
        return redirect(url_for("students"))
    rows = [r for r in rows if any(c for c in r)]
    if not rows:
        flash(_("The file needs a header row with at least the columns: card UID, name."), "error")
        return redirect(url_for("students"))
    header = [IMPORT_COLUMNS.get(re.sub(r"[\s_\-'’().]", "", h.lower())) for h in rows[0]]
    if "uid" not in header or "name" not in header:
        flash(_("The file needs a header row with at least the columns: card UID, name."), "error")
        return redirect(url_for("students"))
    body = rows[1:]
    if len(body) > IMPORT_MAX_ROWS:
        flash(_("too many rows (max {n})", n=IMPORT_MAX_ROWS), "error")
        return redirect(url_for("students"))

    added = updated = 0
    errors, seen = [], set()
    now_s = get_cfg().now().isoformat(timespec="seconds")
    with db() as conn:
        for n, r in enumerate(body, start=2):
            rec = {}
            for i, field in enumerate(header):
                if field and i < len(r) and field not in rec:
                    rec[field] = r[i].strip()
            uid = normalize_uid(rec.get("uid"))
            name = rec.get("name", "")
            year_s = rec.get("year", "")
            year_m = re.search(r"\d+", year_s)
            if not uid:
                errors.append((n, _("missing card UID")))
                continue
            if not name:
                errors.append((n, _("missing name")))
                continue
            if year_s and not (year_m and 1 <= int(year_m.group()) <= 6):
                errors.append((n, _("year must be 1–6")))
                continue
            if uid in seen:
                errors.append((n, _("duplicate card UID in file")))
                continue
            seen.add(uid)
            year = int(year_m.group()) if year_s else None
            cur = conn.execute("SELECT * FROM students WHERE uid = ?", (uid,)).fetchone()
            if cur:
                conn.execute("UPDATE students SET name = ?, student_code = ?, major = ?, year = ?, chat_id = ? "
                             "WHERE id = ?",
                             (name, rec.get("student_code", cur["student_code"]) or "",
                              rec.get("major", cur["major"]) or "",
                              year if "year" in rec else cur["year"],
                              rec.get("chat_id", cur["chat_id"]) or "", cur["id"]))
                updated += 1
            else:
                conn.execute("INSERT INTO students (uid, student_code, name, major, year, chat_id, created_at) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (uid, rec.get("student_code", ""), name, rec.get("major", ""), year,
                              rec.get("chat_id", ""), now_s))
                added += 1
    flash(_("Import finished: {a} added, {u} updated, {s} skipped.", a=added, u=updated, s=len(errors)),
          "ok" if not errors else "info")
    if errors:
        shown = "; ".join(f"{_('row {n}', n=n)}: {msg}" for n, msg in errors[:10])
        more = f" (+{len(errors) - 10})" if len(errors) > 10 else ""
        flash(f"{_('Skipped rows')}: {shown}{more}", "error")
    return redirect(url_for("students"))


@app.route("/students/import-template.csv")
def import_template():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Card UID", "Name", "Student ID", "Major", "Year", "Telegram chat ID"])
    w.writerow(["31C1BA75", "សុខា Sokha", "CS24001", "Computer Science", "2", ""])
    w.writerow(["A1B2C3D4", "ដារ៉ា Dara", "CS24002", "Computer Science", "2", ""])
    return Response(buf.getvalue().encode("utf-8-sig"), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="students_template.csv"'})


@app.route("/students/save", methods=["POST"])
def save_student():
    f = request.form
    back = f.get("next") if (f.get("next") or "").startswith("/students/") else url_for("students")
    uid = normalize_uid(f.get("uid"))
    name = (f.get("name") or "").strip()
    if not uid or not name:
        flash(_("UID and name are required."), "error")
        return redirect(back)
    year = int(f["year"]) if (f.get("year") or "").isdigit() else None
    vals = (uid, (f.get("student_code") or "").strip(), name,
            (f.get("major") or "").strip(), year, (f.get("chat_id") or "").strip())
    try:
        with db() as conn:
            if (f.get("id") or "").isdigit():
                conn.execute("UPDATE students SET uid=?, student_code=?, name=?, major=?, year=?, "
                             "chat_id=? WHERE id=?", vals + (int(f["id"]),))
                flash(_("Updated {name}.", name=name), "ok")
            else:
                conn.execute("INSERT INTO students (uid, student_code, name, major, year, chat_id, "
                             "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                             vals + (get_cfg().now().isoformat(timespec="seconds"),))
                flash(_("Registered {name} ({uid}).", name=name, uid=uid), "ok")
    except IntegrityErrors:
        flash(_("Card {uid} is already registered to another student.", uid=uid), "error")
    return redirect(back)


@app.route("/students/<int:sid>")
def student_detail(sid):
    """One student's attendance for a month: rate, counts, calendar and day list."""
    cfg = get_cfg()
    today_ = cfg.now().date()
    try:
        y, m = (int(x) for x in (request.args.get("month") or "").split("-"))
        first = date(y, m, 1)
    except ValueError:
        first = today_.replace(day=1)
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    last = min(nxt - timedelta(days=1), today_)
    with db() as conn:
        st = conn.execute("SELECT * FROM students WHERE id = ?", (sid,)).fetchone()
        if st is None:
            return redirect(url_for("students"))
        class_days = class_days_between(conn, first.isoformat(), last.isoformat()) if first <= last else set()
        hols = holidays_between(conn, first.isoformat(), nxt.isoformat())
        recs = {r["day"]: r for r in conn.execute(
            "SELECT day, check_in, check_out, status FROM attendance WHERE student_id = ? AND day BETWEEN ? AND ?",
            (sid, first.isoformat(), nxt.isoformat())).fetchall()}
    since = (st["created_at"] or "")[:10]

    def status_of(ds):
        if ds in hols:
            return "Holiday"
        if ds in recs:
            return recs[ds]["status"]
        if ds > today_.isoformat():
            return "future"
        if ds < since:
            return "before"
        return "Absent" if ds in class_days else "none"

    days = []
    for ds in sorted((class_days | set(recs)) - set(hols)):
        stt = status_of(ds)
        if stt in ("Present", "Late", "Absent"):
            r = recs.get(ds)
            days.append({"day": ds, "label": long_date(date.fromisoformat(ds)), "status": stt,
                         "check_in": r["check_in"] if r else None, "check_out": r["check_out"] if r else None})
    days.reverse()
    c = {k: sum(d["status"] == k for d in days) for k in ("Present", "Late", "Absent")}
    counted = len(days)
    rate = round(100 * (c["Present"] + c["Late"]) / counted) if counted else None
    ins = [d["check_in"] for d in days if d["check_in"]]
    avg = None
    if ins:
        secs = sum(int(h) * 3600 + int(mi) * 60 + int(se) for h, mi, se in (t.split(":") for t in ins)) // len(ins)
        avg = f"{secs // 3600:02d}:{secs % 3600 // 60:02d}"

    weeks, cur = [], first - timedelta(days=first.weekday())  # calendar starts on Monday
    while cur < nxt:
        week = []
        for _i in range(7):
            ds = cur.isoformat()
            week.append({"n": cur.day, "day": ds, "in_month": cur.month == first.month,
                         "status": status_of(ds), "time": (recs[ds]["check_in"] or "")[:5] if ds in recs else ""})
            cur += timedelta(days=1)
        weeks.append(week)

    prev_m = (first - timedelta(days=1)).strftime("%Y-%m")
    next_m = nxt.strftime("%Y-%m") if nxt <= today_ else None
    month_label = (f"ខែ{KM_MONTHS[first.month - 1]} {first.year}" if current_lang() == "km"
                   else f"{first:%B %Y}")
    return render_template("student.html", active="students", st=st, weeks=weeks, days=days, c=c,
                           counted=counted, rate=rate, avg=avg, month_label=month_label,
                           prev_m=prev_m, next_m=next_m, this_m=today_.strftime("%Y-%m"),
                           cur_m=first.strftime("%Y-%m"), since=since,
                           study=", ".join(x for x in ((st["major"] or "").strip(),
                                                       _("Year {n}", n=st["year"]) if st["year"] else "") if x))


@app.route("/students/<int:sid>/delete", methods=["POST"])
def delete_student(sid):
    with db() as conn:
        conn.execute("DELETE FROM students WHERE id = ?", (sid,))
    flash(_("Student deleted."), "ok")
    return redirect(url_for("students"))


# ----- history / export -----
@app.route("/history")
def history():
    day = parse_day(request.args.get("date"))
    return render_template("history.html", active="history", **report_ctx(day))


@app.route("/export")
def export():
    today_ = get_cfg().now().date()
    return render_template("export.html", active="export", month=today_.strftime("%Y-%m"),
                           start=today_.replace(day=1).isoformat(), end=today_.isoformat())


@app.route("/export.csv")
def export_csv():
    end = date.fromisoformat(parse_day(request.args.get("end")))
    start = date.fromisoformat(parse_day(request.args.get("start"), end.isoformat()))
    if start > end:
        start, end = end, start
    if (end - start).days > 366:
        start = end - timedelta(days=366)

    with db() as conn:
        studs = conn.execute("SELECT * FROM students ORDER BY major, year, name").fetchall()
        att = {(r["student_id"], r["day"]): r for r in conn.execute(
            "SELECT * FROM attendance WHERE day BETWEEN ? AND ?",
            (start.isoformat(), end.isoformat())).fetchall()}
        hols = holidays_between(conn, start.isoformat(), end.isoformat())

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Student ID", "Name", "Major", "Year", "Card UID", "Check-in", "Check-out", "Status"])
    d = start
    while d <= end:
        ds = d.isoformat()
        for s in studs:
            a = att.get((s["id"], ds))
            w.writerow([ds, s["student_code"] or "", s["name"], s["major"] or "", s["year"] or "", s["uid"],
                        a["check_in"] if a else "", (a["check_out"] or "") if a else "",
                        ("Holiday" if ds in hols else a["status"] if a else "Absent")])
        d += timedelta(days=1)

    data = buf.getvalue().encode("utf-8-sig")  # BOM so Excel detects UTF-8 (Khmer)
    return Response(data, mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="attendance_{start}_{end}.csv"'})



# ----- holidays -----
@app.route("/holidays")
def holidays():
    today_ = get_cfg().now().date().isoformat()
    with db() as conn:
        rows = conn.execute("SELECT day, name FROM holidays ORDER BY day").fetchall()
    items = [{"day": r["day"], "name": r["name"], "label": long_date(date.fromisoformat(r["day"]))} for r in rows]
    return render_template("holidays.html", active="holidays",
                           upcoming=[i for i in items if i["day"] >= today_],
                           past=list(reversed([i for i in items if i["day"] < today_]))[:60])


@app.route("/holidays/add", methods=["POST"])
def add_holiday():
    name = (request.form.get("name") or "").strip()[:80]
    try:
        first = date.fromisoformat(request.form.get("first") or "")
        last = date.fromisoformat(request.form.get("last") or "") if request.form.get("last") else first
    except ValueError:
        first = last = None
    if not name or not first or last < first or (last - first).days > 60:
        flash(_("Enter a name and a valid date range (max 60 days)."), "error")
        return redirect(url_for("holidays"))
    n = 0
    with db() as conn:
        d = first
        while d <= last:
            conn.execute("INSERT INTO holidays (day, name) VALUES (?, ?) "
                         "ON CONFLICT(day) DO UPDATE SET name = excluded.name", (d.isoformat(), name))
            n += 1
            d += timedelta(days=1)
    flash(_("Added {n} holiday day(s).", n=n), "ok")
    return redirect(url_for("holidays"))


@app.route("/holidays/<day>/delete", methods=["POST"])
def delete_holiday(day):
    with db() as conn:
        conn.execute("DELETE FROM holidays WHERE day = ?", (day,))
    flash(_("Holiday removed."), "ok")
    return redirect(url_for("holidays"))


# =====================================================================
# 6. Monthly Excel report
# =====================================================================
@app.route("/export/monthly.xlsx")
def export_monthly():
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    cfg = get_cfg()
    today_ = cfg.now().date()
    try:
        y, m = (int(x) for x in (request.args.get("month") or "").split("-"))
        first = date(y, m, 1)
    except ValueError:
        first = today_.replace(day=1)
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    last = nxt - timedelta(days=1)
    upto = min(last, today_)
    f_s, l_s = first.isoformat(), last.isoformat()
    with db() as conn:
        studs = conn.execute("SELECT * FROM students ORDER BY major, year, name").fetchall()
        att = {(r["student_id"], r["day"]): r for r in conn.execute(
            "SELECT * FROM attendance WHERE day BETWEEN ? AND ?", (f_s, l_s)).fetchall()}
        cdays = sorted(class_days_between(conn, f_s, upto.isoformat())) if first <= upto else []
        hols = holidays_between(conn, f_s, l_s)

    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="1D4ED8")
    thin = Side(style="thin", color="E2E8F0")
    border = Border(bottom=thin)
    fills = {"P": PatternFill("solid", fgColor="DCFCE7"), "L": PatternFill("solid", fgColor="FEF3C7"),
             "A": PatternFill("solid", fgColor="FEE2E2"), "H": PatternFill("solid", fgColor="E0E7FF")}
    fonts = {"P": Font(color="15803D", bold=True), "L": Font(color="B45309", bold=True),
             "A": Font(color="B91C1C", bold=True), "H": Font(color="4338CA")}

    ws["A1"] = f"{cfg['school_name']} — Attendance report {first:%B %Y}"
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = (f"Class days counted: {len(cdays)} (days anyone scanned, excluding holidays, up to {upto}). "
                f"Generated {cfg.now():%Y-%m-%d %H:%M}")
    ws["A2"].font = Font(color="64748B")
    headers = ["Student ID", "Name", "Major", "Year", "Card UID", "Class days", "On time", "Late",
               "Absent", "Attendance %", "Average arrival"]
    ws.append([])
    ws.append(headers)
    for c in ws[4]:
        c.font, c.fill, c.alignment = head_font, head_fill, Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[4].height = 22

    grid_marks = {}
    for st in studs:
        since = (st["created_at"] or "")[:10]
        days = [d for d in cdays if d >= since]
        p = l_ = a = 0
        secs = []
        for d in days:
            r = att.get((st["id"], d))
            if r and r["status"] in ("Present", "Late"):
                if r["status"] == "Present":
                    p += 1
                else:
                    l_ += 1
                if r["check_in"]:
                    hh, mm, ss = (int(x) for x in r["check_in"].split(":"))
                    secs.append(hh * 3600 + mm * 60 + ss)
            else:
                a += 1
        rate = (p + l_) / len(days) if days else None
        avg = (f"{(sum(secs) // len(secs)) // 3600:02d}:{(sum(secs) // len(secs)) % 3600 // 60:02d}"
               if secs else "")
        ws.append([st["student_code"] or "", st["name"], st["major"] or "", st["year"] or "", st["uid"],
                   len(days), p, l_, a, rate, avg])
        row = ws.max_row
        ws.cell(row, 10).number_format = "0%"
        if rate is not None:
            ws.cell(row, 10).fill = PatternFill("solid", fgColor="DCFCE7" if rate >= 0.9 else
                                                "FEF3C7" if rate >= 0.8 else "FEE2E2")
        for c in ws[row]:
            c.border = border
        marks = []
        for i in range(1, last.day + 1):
            ds = date(first.year, first.month, i).isoformat()
            if ds in hols:
                marks.append("H")
            elif ds > upto.isoformat() or ds < since:
                marks.append("")
            else:
                r = att.get((st["id"], ds))
                if r and r["status"] == "Present":
                    marks.append("P")
                elif r and r["status"] == "Late":
                    marks.append("L")
                elif ds in cdays:
                    marks.append("A")
                else:
                    marks.append("")
        grid_marks[st["id"]] = marks
    for col, width in zip("ABCDEFGHIJK", (13, 28, 22, 7, 13, 11, 9, 8, 9, 13, 15)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "C5"
    if studs:
        ws.auto_filter.ref = f"A4:K{ws.max_row}"

    g = wb.create_sheet("Daily grid")
    g.append(["Student ID", "Name"] + [str(i) for i in range(1, last.day + 1)])
    g.append(["", ""] + [date(first.year, first.month, i).strftime("%a")[:2] for i in range(1, last.day + 1)])
    for c in list(g[1]) + list(g[2]):
        c.font, c.fill, c.alignment = head_font, head_fill, Alignment(horizontal="center")
    for st in studs:
        g.append([st["student_code"] or "", st["name"]] + grid_marks[st["id"]])
        row = g.max_row
        for i, mark in enumerate(grid_marks[st["id"]], start=3):
            c = g.cell(row, i)
            c.alignment = Alignment(horizontal="center")
            if mark:
                c.fill, c.font = fills[mark], fonts[mark]
    g.column_dimensions["A"].width = 13
    g.column_dimensions["B"].width = 28
    for i in range(3, last.day + 3):
        g.column_dimensions[get_column_letter(i)].width = 4.2
    g.freeze_panes = "C3"
    g.append([])
    g.append(["", "P = on time · L = late · A = absent · H = holiday · empty = no class"])

    out = io.BytesIO()
    wb.save(out)
    return Response(out.getvalue(),
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="attendance_{first:%Y-%m}.xlsx"'})


# ----- settings -----
@app.route("/settings")
def settings():
    with db() as conn:
        admins = conn.execute("SELECT id, username, created_at FROM admins ORDER BY id").fetchall()
    return render_template("settings.html", active="settings", admins=admins)


@app.route("/settings/general", methods=["POST"])
def save_general():
    f = request.form
    try:
        ZoneInfo(f.get("timezone", "").strip())
    except Exception:
        flash(_("Unknown time zone. Use an IANA name like Asia/Phnom_Penh."), "error")
        return redirect(url_for("settings"))
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", (f.get("late_after") or "").strip())
    if not m:
        flash(_("Late-after time must be HH:MM, e.g. 07:30."), "error")
        return redirect(url_for("settings"))
    try:
        checkout = max(0, int(f.get("checkout_after_minutes") or 0))
        cooldown = max(0, int(f.get("scan_cooldown_seconds") or 0))
    except ValueError:
        flash(_("Minutes and seconds must be whole numbers."), "error")
        return redirect(url_for("settings"))
    with db() as conn:
        save_settings(conn, {
            "school_name": (f.get("school_name") or "").strip() or "My University",
            "timezone": f["timezone"].strip(),
            "late_after": f"{int(m.group(1)):02d}:{m.group(2)}",
            "checkout_after_minutes": checkout,
            "scan_cooldown_seconds": cooldown,
        })
    flash(_("Settings saved."), "ok")
    return redirect(url_for("settings"))


@app.route("/settings/telegram", methods=["POST"])
def save_telegram():
    f = request.form
    values = {"telegram_chat_id": (f.get("telegram_chat_id") or "").strip()}
    token = (f.get("telegram_bot_token") or "").strip()
    if f.get("clear_token"):
        values["telegram_bot_token"] = ""
    elif token:
        values["telegram_bot_token"] = token
    with db() as conn:
        save_settings(conn, values)
    flash(_("Telegram settings saved."), "ok")
    return redirect(url_for("settings"))


@app.route("/settings/device-key", methods=["POST"])
def save_device_key():
    key = (request.form.get("device_api_key") or "").strip()
    if len(key) < 8 or not re.fullmatch(r"[A-Za-z0-9_\-]+", key):
        flash(_("API key must be at least 8 characters: letters, digits, - or _."), "error")
        return redirect(url_for("settings"))
    with db() as conn:
        save_settings(conn, {"device_api_key": key})
    flash(_("Device API key saved. Update it on your ESP32 / bridge."), "ok")
    return redirect(url_for("settings"))


@app.route("/settings/serial", methods=["POST"])
def save_serial():
    try:
        baud = int(request.form.get("serial_baud") or 9600)
    except ValueError:
        baud = 9600
    with db() as conn:
        save_settings(conn, {"serial_port": (request.form.get("serial_port") or "").strip(), "serial_baud": baud})
    flash(_("Serial settings saved. Restart python app.py to apply."), "ok")
    return redirect(url_for("settings"))


@app.route("/settings/admins/add", methods=["POST"])
def add_admin():
    username = (request.form.get("username") or "").strip()
    pw = request.form.get("password") or ""
    if not username or len(pw) < 8:
        flash(_("Username is required and the password must be at least 8 characters."), "error")
        return redirect(url_for("settings"))
    try:
        with db() as conn:
            conn.execute("INSERT INTO admins (username, password_hash, created_at) VALUES (?, ?, ?)",
                         (username, generate_password_hash(pw), get_cfg().now().isoformat(timespec="seconds")))
        flash(_("Admin {u} added.", u=username), "ok")
    except IntegrityErrors:
        flash(_("Username {u} already exists.", u=username), "error")
    return redirect(url_for("settings"))


@app.route("/settings/admins/<int:aid>/delete", methods=["POST"])
def delete_admin(aid):
    if aid == g.admin["id"]:
        flash(_("You can't delete your own account."), "error")
    else:
        with db() as conn:
            conn.execute("DELETE FROM admins WHERE id = ?", (aid,))
        flash(_("Admin deleted."), "ok")
    return redirect(url_for("settings"))


@app.route("/settings/password", methods=["POST"])
def change_password():
    new = request.form.get("new") or ""
    with db() as conn:
        a = conn.execute("SELECT password_hash FROM admins WHERE id = ?", (g.admin["id"],)).fetchone()
        if not check_password_hash(a["password_hash"], request.form.get("current") or ""):
            flash(_("Current password is wrong."), "error")
        elif len(new) < 8:
            flash(_("New password must be at least 8 characters."), "error")
        else:
            conn.execute("UPDATE admins SET password_hash = ? WHERE id = ?",
                         (generate_password_hash(new), g.admin["id"]))
            flash(_("Password changed."), "ok")
    return redirect(url_for("settings"))



# ---------------------------------------------------------------------------
# Daily Telegram summary (to the lecturer group)
# ---------------------------------------------------------------------------
def build_summary(cfg, day):
    """HTML message for one day, or None when nobody scanned (no class day) or it's a holiday."""
    with db() as conn:
        if conn.execute("SELECT 1 FROM holidays WHERE day = ?", (day,)).fetchone():
            return None
        rows = conn.execute(
            "SELECT s.name, s.major, s.year, a.check_in, COALESCE(a.status, 'Absent') AS status FROM students s "
            "LEFT JOIN attendance a ON a.student_id = s.id AND a.day = ? "
            "WHERE s.created_at <= ? ORDER BY s.major, s.year, s.name", (day, day + "T99")).fetchall()
    arrived = [r for r in rows if r["status"] != "Absent"]
    if not arrived:
        return None
    e = html.escape
    d = date.fromisoformat(day)
    late = [r for r in rows if r["status"] == "Late"]
    absent = [r for r in rows if r["status"] == "Absent"]
    lines = [f"<b>Daily attendance · {e(cfg['school_name'])}</b>",
             f"{d:%A}, {d.day} {d:%B %Y}",
             f"Arrived <b>{len(arrived)}/{len(rows)}</b> · On time {len(arrived) - len(late)} · "
             f"Late {len(late)} · Absent {len(absent)}", ""]
    groups = {}
    for r in rows:
        key = ((r["major"] or "").strip().lower() or "~", r["year"] or 99)
        groups.setdefault(key, (study_label(r) if (r["major"] or r["year"]) else "No major set", []))[1].append(r)

    def names(rs, with_time=False):
        out = [e(x["name"]) + (f" ({x['check_in'][:5]})" if with_time and x["check_in"] else "") for x in rs[:15]]
        return ", ".join(out) + (f" +{len(rs) - 15}" if len(rs) > 15 else "")

    for k in sorted(groups):
        label, rs = groups[k]
        g_abs = [r for r in rs if r["status"] == "Absent"]
        g_late = [r for r in rs if r["status"] == "Late"]
        ok = "" if (g_abs or g_late) else " · all on time"
        lines.append(f"<b>{e(label)}</b> — {len(rs) - len(g_abs)}/{len(rs)}{ok}")
        if g_abs:
            lines.append(f"   Absent: {names(g_abs)}")
        if g_late:
            lines.append(f"   Late: {names(g_late, True)}")
    text = "\n".join(lines)
    return text if len(text) < 4000 else text[:3990] + "…"


def send_daily_summary(force=False):
    """Send today's summary once. Safe to call often: it only sends after the
    configured time, at most once per day (unless force=True from Settings)."""
    ensure_db()
    with db() as conn:
        conn.lock("daily-summary")
        cfg = load_settings(conn)
        now = cfg.now()
        day = now.date().isoformat()
        if not force:
            if cfg.get("summary_enabled") != "1":
                return "disabled"
            if now.strftime("%H:%M") < (cfg.get("summary_time") or "09:00"):
                return "too early"
            if cfg.get("summary_sent_day") == day:
                return "already sent"
        token, chat = cfg.get("telegram_bot_token", "").strip(), cfg.get("telegram_chat_id", "").strip()
        if not token or not chat:
            return "telegram not set up"
        text = build_summary(cfg, day)
        if text is None:
            if not force:
                save_settings(conn, {"summary_sent_day": day})  # no class today: don't check again
            return "no class"
        r = telegram_post(token, chat, text, timeout=8)
        if not r.ok:
            return f"telegram error {r.status_code}"
        save_settings(conn, {"summary_sent_day": day})
        return "sent"


@app.route("/api/daily-summary", methods=["GET", "POST"])
def api_daily_summary():
    """Called every hour by the Vercel schedule (vercel.json). Public on purpose:
    it can only send today's summary once, after the configured time."""
    secret = os.environ.get("CRON_SECRET")
    if secret and not hmac.compare_digest(request.headers.get("Authorization", ""), f"Bearer {secret}"):
        return Response("unauthorized\n", status=401, mimetype="text/plain")
    try:
        result = send_daily_summary()
    except Exception as ex:  # never fail the scheduler loudly
        print(f"[summary] {ex}")
        result = "error"
    return Response(result + "\n", mimetype="text/plain")


@app.route("/settings/summary", methods=["POST"])
def save_summary():
    t = (request.form.get("summary_time") or "").strip()
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", t)
    if not m:
        flash(_("Time must be HH:MM, e.g. 09:00."), "error")
        return redirect(url_for("settings"))
    with db() as conn:
        save_settings(conn, {"summary_enabled": "1" if request.form.get("summary_enabled") else "0",
                             "summary_time": f"{int(m.group(1)):02d}:{m.group(2)}"})
    flash(_("Summary settings saved."), "ok")
    return redirect(url_for("settings"))


@app.route("/settings/summary-now", methods=["POST"])
def summary_now():
    try:
        result = send_daily_summary(force=True)
    except Exception as ex:
        result = str(ex)
    if result == "sent":
        flash(_("Summary sent ✔"), "ok")
    elif result == "no class":
        flash(_("No summary today: nobody has scanned yet."), "info")
    elif result == "telegram not set up":
        flash(_("Add the Telegram bot token and chat ID in Settings first."), "error")
    else:
        flash(_("Could not reach Telegram: {e}", e=result), "error")
    return redirect(url_for("settings"))


def summary_worker():
    """Local server only: check once a minute (on Vercel the schedule does this)."""
    while True:
        try:
            send_daily_summary()
        except Exception as ex:
            print(f"[summary] {ex}")
        time.sleep(60)


# ----- device API (ESP32 / bridge.py) -----
def device_key_ok():
    ensure_db()
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = 'device_api_key'").fetchone()
    expected = row["value"] if row else ""
    return bool(expected) and hmac.compare_digest(request.headers.get("X-API-Key", ""), expected)


@app.route("/api/scan", methods=["POST"])
def api_scan():
    if not device_key_ok():
        return Response("DENY|Bad API key|\n", status=401, mimetype="text/plain")
    uid = request.form.get("uid") or request.args.get("uid", "")
    device = lcd_text(request.form.get("device", "") or "esp32", 32) or "esp32"
    return Response(process_scan(uid, source=device, at=offline_time(request.form.get("ts"))) + "\n",
                    mimetype="text/plain")


def offline_time(ts):
    """Tap time (Unix seconds) sent by a reader for a scan it saved while offline.
    Accepted from 7 days ago up to 5 minutes ahead; anything else means 'now'."""
    try:
        t = datetime.fromtimestamp(int(ts), timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    now = datetime.now(timezone.utc)
    if now - timedelta(days=7) <= t <= now - timedelta(seconds=30):
        return t
    return None


@app.route("/api/ping")
def api_ping():
    """Health check. With a valid X-API-Key it also touches the DB (keeps Neon warm)."""
    if request.headers.get("X-API-Key"):
        device_key_ok()
    return Response("OK\n", mimetype="text/plain")


# ---------------------------------------------------------------------------
if __name__ == "__main__":
    ensure_db()
    with db() as conn:
        cfg = load_settings(conn)
        has_admin = conn.execute("SELECT 1 FROM admins LIMIT 1").fetchone() is not None
    port = int(os.environ.get("PORT") or 5000)
    print(f"== {cfg['school_name']} attendance server ==")
    print(f"   DB: {'Postgres (DATABASE_URL)' if USE_PG else DB_PATH}   TZ: {cfg['timezone']}   late after {cfg.late_after}")
    print(f"   Telegram: {'on' if cfg.get('telegram_bot_token') else 'off (set it in Settings)'}")
    if cfg.get("serial_port"):
        serial_status.update(enabled=True, port=cfg["serial_port"])
        threading.Thread(target=serial_worker, args=(cfg["serial_port"], cfg.int("serial_baud")),
                         daemon=True).start()
    else:
        print("   Serial: off (set the UNO serial port in Settings, then restart)")
    threading.Thread(target=summary_worker, daemon=True).start()
    print(f"   Dashboard: http://localhost:{port}" + ("" if has_admin else "  -> first visit creates the admin account"))
    print(f"   Devices:   http://<this-PC-IP>:{port}/api/scan")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
