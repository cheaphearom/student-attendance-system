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
from jinja2 import DictLoader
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


def _telegram_send_one(token, chat_id, text, timeout):
    try:
        r = telegram_post(token, chat_id, text, timeout)
        if r.status_code != 200:
            print(f"[telegram] {chat_id}: HTTP {r.status_code} {r.text[:200]}")
    except Exception as e:
        print(f"[telegram] {chat_id}: {e}")


def telegram_notify(cfg, text, student_chat_id=None, staff=True):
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
                                args=(token, cid, text, (2, 3) if ON_VERCEL else 10)) for cid in chat_ids]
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


def msg_check_in(cfg, st, day, t, late):
    e = html.escape
    code = f" ({e(st['student_code'])})" if st["student_code"] else ""
    status = "⚠️ <b>LATE</b>" if late else "🟢 On time"
    return (f"✅ <b>Check-in</b> — {e(cfg['school_name'])}\n"
            f"👤 {e(st['name'])}{code}\n"
            f"🎓 {e(study_label(st))}\n"
            f"🕒 {day} {t}\n"
            f"{status}")


def msg_check_out(cfg, st, day, t, check_in):
    e = html.escape
    code = f" ({e(st['student_code'])})" if st["student_code"] else ""
    return (f"🏠 <b>Check-out</b> — {e(cfg['school_name'])}\n"
            f"👤 {e(st['name'])}{code}\n"
            f"🎓 {e(study_label(st))}\n"
            f"🕒 {day} {t}\n"
            f"Arrived at {check_in}")


def msg_unknown(cfg, uid, day, t):
    return (f"🚫 <b>Unknown card scanned</b> — {html.escape(cfg['school_name'])}\n"
            f"UID: <code>{html.escape(uid)}</code>\n"
            f"🕒 {day} {t}")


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
                notify = (msg_unknown(cfg, uid, day, hms), None)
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
                    notify = (msg_check_in(cfg, st, day, hms, late), st["chat_id"])
                elif att["check_out"]:
                    result, reply = "INFO", fmt_reply("INFO", f"Hi {name}", "Done for today")
                else:
                    cin = datetime.combine(ts.date(), datetime.strptime(att["check_in"], "%H:%M:%S").time(), ts.tzinfo)
                    if ts - cin >= timedelta(minutes=cfg.int("checkout_after_minutes")):
                        conn.execute("UPDATE attendance SET check_out = ? WHERE id = ?", (hms, att["id"]))
                        result = "OUT"
                        reply = fmt_reply("OUT", f"Bye {name}", f"OUT {hm}")
                        notify = (msg_check_out(cfg, st, day, hms, att["check_in"][:5]), st["chat_id"])
                    else:
                        result = "INFO"
                        reply = fmt_reply("INFO", f"Hi {name}", f"Already IN {att['check_in'][:5]}")

            conn.execute("INSERT INTO scans (uid, ts, result, source) VALUES (?, ?, ?, ?)",
                         (uid, ts.isoformat(timespec="seconds"), result, source))

    if notify:
        text, chat = notify
        if at:
            text += "\n📶 <i>Saved offline by the reader, sent later</i>"
        telegram_notify(cfg, text, chat)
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
# Templates
# ---------------------------------------------------------------------------
TEMPLATES = {
"base.html": """<!doctype html>
<html lang="{{ 'km' if g.get('lang') == 'km' else 'en' }}"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{% block title %}{{ _('Attendance') }}{% endblock %} – {{ school }}</title>
<link rel="icon" type="image/png" href="{{ url_for('static', filename='favicon.png') }}">
<link rel="apple-touch-icon" href="{{ url_for('static', filename='apple-touch-icon.png') }}">
<script>(function(){var t;try{t=localStorage.getItem('theme')}catch(e){}if(t!=='dark'&&t!=='light')t=window.matchMedia&&matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light';document.documentElement.dataset.theme=t;})();</script>
<script>const T = {{ {'In': _('In'), 'Out': _('Out'), 'Again': _('Again'), 'Denied': _('Denied'), 'Unknown card': _('Unknown card'),
  'Register': _('Register'), 'No cards scanned yet today.': _('No cards scanned yet today.'), 'Live': _('Live'), 'Offline': _('Offline'),
  'Add student': _('Add student'), 'Edit student': _('Edit student'), 'Save changes': _('Save changes'),
  'Register a new RFID card.': _('Register a new RFID card.'), 'Register card {uid}.': _('Register card {uid}.'),
  'Are you sure?': _('Are you sure?'), 'Confirm': _('Confirm'), 'Copied': _('Copied')}|tojson }};</script>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Kantumruy+Pro:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
:root{
  --primary:#3B82F6; --primary-600:#2563EB; --primary-700:#1D4ED8; --primary-50:#EFF6FF; --primary-100:#DBEAFE;
  --grad:linear-gradient(135deg,#3B82F6 0%,#2563EB 60%,#1D4ED8 100%);
  --grad-hover:linear-gradient(135deg,#2F74EC 0%,#1D4ED8 60%,#1E40AF 100%);
  --grad-glow:0 4px 14px rgba(59,130,246,.35);
  --side:#0F1A35; --side-2:#16244A; --side-ink:#C7D0E2; --side-mute:#6F7FA3;
  --paper:#F8FAFC; --surface:#FFFFFF; --line:#E2E8F0; --line-2:#F1F5F9;
  --ink:#0F172A; --ink-2:#334155; --mute:#64748B; --faint:#94A3B8;
  --ok:#15803D; --ok-bg:#DCFCE7; --ok-bar:#22C55E;
  --late:#B45309; --late-bg:#FEF3C7; --late-bar:#F59E0B;
  --bad:#B91C1C; --bad-bg:#FEE2E2; --bad-bar:#F87171;
  --info:#1D4ED8; --info-bg:#DBEAFE;
  --shadow:0 1px 2px rgba(15,23,42,.04),0 1px 3px rgba(15,23,42,.06);
  --input-line:#CBD5E1; --hover:#FBFCFE; --topbar:rgba(255,255,255,.92); --notice-line:#FECACA; --notice-bg:#FFFBFB;
  color-scheme:light;
  --font:"Kantumruy Pro","Noto Sans Khmer","Khmer OS",system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--paper);color:var(--ink);font:15px/1.55 var(--font)}
a{color:var(--primary-600);text-decoration:none}
a:hover{text-decoration:underline;text-underline-offset:3px}
:focus-visible{outline:2px solid var(--primary);outline-offset:2px;border-radius:6px}
.num,td.t,.time{font-variant-numeric:tabular-nums}

/* sidebar: dark navy in both themes */
.shell{display:grid;grid-template-columns:248px minmax(0,1fr);min-height:100vh;background:linear-gradient(to right,var(--side) 248px,var(--paper) 248px)}
.side{background:var(--side);position:sticky;top:0;height:100vh;display:flex;flex-direction:column;padding:18px 14px;overflow-y:auto}
.brand{display:flex;align-items:center;gap:11px;font-weight:700;font-size:16px;line-height:1.25;color:#fff;text-decoration:none;padding:2px 8px 16px;margin:0 -14px 6px;padding-left:22px;border-bottom:1px solid rgba(255,255,255,.07)}
.brand:hover{text-decoration:none}
.mark{width:36px;height:36px;border-radius:9px;background:var(--grad);box-shadow:var(--grad-glow);display:grid;place-items:center;flex:none}
.logo{width:36px;height:36px;flex:none;display:block;border-radius:22%;box-shadow:0 4px 14px rgba(59,130,246,.3)}
.auth .logo{width:40px;height:40px}
.mark svg{width:20px;height:20px;stroke:#fff;fill:none;stroke-width:2.4;stroke-linecap:round;stroke-linejoin:round}
.brand small{display:block;font-size:12px;font-weight:500;color:var(--side-mute);max-width:160px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.nav{display:flex;flex-direction:column;gap:2px}
.nav-label{font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--side-mute);padding:16px 12px 6px}
.nav a{position:relative;display:flex;align-items:center;gap:12px;color:var(--side-ink);text-decoration:none;padding:9px 12px;border-radius:8px;font-size:14.5px;font-weight:500;white-space:nowrap}
.nav a svg{width:18px;height:18px;flex:none;stroke:currentColor;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round;opacity:.85}
.nav a:hover{background:rgba(255,255,255,.05);color:#fff;text-decoration:none}
.nav a.on{background:var(--side-2);color:#fff;font-weight:700}
.nav a.on svg{stroke:#60A5FA;opacity:1}
.nav a.on::before{content:"";position:absolute;left:-14px;top:6px;bottom:6px;width:3px;border-radius:0 3px 3px 0;background:var(--grad)}

main{width:100%;max-width:none;padding:28px 36px 60px}
h1{font-size:24px;line-height:1.25;margin:0;font-weight:700;letter-spacing:-.01em}
h2{font-size:16px;margin:0;font-weight:600}
.page-h{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;flex-wrap:wrap;margin:0 0 22px}
.page-h p{margin:4px 0 0;color:var(--mute)}
.mute{color:var(--mute);font-size:14px}
.hint{color:var(--mute);font-size:13px;margin-top:4px}
.panel{background:var(--surface);border:1px solid transparent;border-radius:16px;box-shadow:var(--card-shadow)}
.panel-h{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:15px 20px;border-bottom:1px solid var(--line)}
.panel-b{padding:18px 20px}
.stack-gap>*+*{margin-top:20px}

/* summary */
.summary{display:grid;grid-template-columns:minmax(0,1.4fr) repeat(3,minmax(0,1fr));margin:0 0 22px}
.summary>div{padding:20px 22px}
.summary>div+div{border-left:1px solid var(--line)}
.sum-label{font-size:13.5px;color:var(--mute);margin:0 0 6px;font-weight:500;display:flex;align-items:center;gap:8px}
.sum-label i{width:8px;height:8px;border-radius:50%;display:inline-block}
.sum-big{margin:0;font-size:30px;font-weight:700;line-height:1.1;letter-spacing:-.02em}
.sum-big span{font-size:15px;font-weight:500;color:var(--mute);letter-spacing:0;margin-left:4px}
.sum-pct{font-size:13px;color:var(--mute);margin-top:4px}
.meter{display:flex;height:8px;border-radius:99px;overflow:hidden;background:var(--line-2);margin-top:14px}
.meter span{display:block;height:100%}
.meter .s-ok{background:var(--ok-bar)} .meter .s-late{background:var(--late-bar)} .meter .s-bad{background:var(--bad-bar)}

.layout{display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:22px;align-items:start}

/* class tables */
.cls+.cls{border-top:1px solid var(--line)}
.cls-h{display:flex;justify-content:space-between;align-items:center;padding:14px 20px 10px}
.cls-h h2{font-size:15px}
.badge{font-size:12.5px;font-weight:500;color:var(--ink-2);background:var(--line-2);border-radius:99px;padding:2px 10px}
table{width:100%;border-collapse:collapse}
table.roll{table-layout:fixed}
table.roll td:first-child{overflow-wrap:break-word}
th{font-size:12.5px;font-weight:500;color:var(--mute);text-align:left;padding:8px 20px;background:var(--paper);border-top:1px solid var(--line);border-bottom:1px solid var(--line)}
td{padding:11px 20px;border-top:1px solid var(--line-2);vertical-align:middle;color:var(--ink-2)}
tbody tr:first-child td{border-top:0}
tbody tr:hover td{background:var(--hover)}
td.t{white-space:nowrap;color:var(--ink)}
td.t.empty{color:var(--faint)}
.who{display:flex;align-items:center;gap:12px;color:var(--ink);font-weight:500}
.av{width:32px;height:32px;border-radius:50%;display:grid;place-items:center;font-weight:600;font-size:14px;flex:none;background:var(--primary-50);color:var(--primary-700)}
.av.Absent{background:var(--line-2);color:var(--faint)}
.who small{display:block;color:var(--mute);font-size:12.5px;font-weight:400;line-height:1.2}
.pill{display:inline-flex;align-items:center;gap:6px;padding:2px 9px;border-radius:6px;font-size:12.5px;font-weight:600;white-space:nowrap}
.pill::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}
.p-Present,.p-IN,.p-OUT{background:var(--ok-bg);color:var(--ok)}
.p-Late{background:var(--late-bg);color:var(--late)}
.p-Absent,.p-DENY{background:var(--bad-bg);color:var(--bad)}
.p-INFO{background:var(--info-bg);color:var(--info)}
.empty-state{padding:36px 20px;text-align:center;color:var(--mute)}

/* arrivals feed */
.live{display:inline-flex;align-items:center;gap:7px;font-size:12.5px;color:var(--ok);font-weight:500;background:var(--ok-bg);padding:2px 9px;border-radius:99px}
.live i{width:7px;height:7px;border-radius:50%;background:var(--ok-bar);box-shadow:0 0 0 0 rgba(34,197,94,.6);animation:pulse 2s infinite}
.live.off{color:var(--mute);background:var(--line-2)}
.live.off i{background:var(--faint);animation:none}
@keyframes pulse{70%{box-shadow:0 0 0 6px rgba(34,197,94,0)}100%{box-shadow:0 0 0 0 rgba(34,197,94,0)}}
@media (prefers-reduced-motion:reduce){.live i{animation:none}}
.feed{list-style:none;margin:0;padding:4px 0;max-height:560px;overflow-y:auto}
.feed li{display:grid;grid-template-columns:48px 1fr auto;gap:10px;align-items:center;padding:10px 20px}
.feed li+li{border-top:1px solid var(--line-2)}
.feed .time{color:var(--mute);font-size:13.5px}
.feed .nm{min-width:0;overflow-wrap:anywhere;font-weight:500}
.feed .nm small{display:block;font-size:12.5px;color:var(--mute);font-weight:400}
.feed .uid{font-family:ui-monospace,Consolas,monospace;font-size:12.5px}

/* forms */
label{display:block;font-size:13.5px;font-weight:500;margin-bottom:6px;color:var(--ink-2)}
input,select{font:inherit;font-size:14.5px;color:var(--ink);padding:9px 12px;border:1px solid var(--input-line);border-radius:8px;background:var(--surface);width:100%;box-shadow:0 1px 2px rgba(15,23,42,.04)}
input::placeholder{color:var(--faint)}
input:focus{border-color:var(--primary);outline:3px solid rgba(59,130,246,.2);outline-offset:0}
input[type=checkbox]{width:auto;accent-color:var(--primary);box-shadow:none}
.field{margin-bottom:16px}
.fgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:16px;align-items:start}
.row{display:flex;gap:10px;align-items:end;flex-wrap:wrap}
.row>.grow{flex:1 1 180px}
.btn,button{font:inherit;font-size:14.5px;font-weight:600;cursor:pointer;padding:9px 16px;border-radius:8px;border:1px solid transparent;background:var(--grad);color:#fff;display:inline-flex;align-items:center;justify-content:center;gap:8px;text-decoration:none;line-height:1.3;box-shadow:0 1px 2px rgba(15,23,42,.08)}
.btn:hover,button:hover{background:var(--grad-hover);text-decoration:none}
.btn.ghost,button.ghost{background:var(--surface);color:var(--ink-2);border-color:var(--input-line)}
.btn.ghost:hover,button.ghost:hover{background:var(--paper);border-color:var(--faint);color:var(--ink)}
button.link-danger{background:none;border:0;box-shadow:none;color:var(--bad);padding:0;font-weight:500;font-size:14px}
button.link-danger:hover{text-decoration:underline;background:none}
.actions{display:flex;gap:16px;align-items:center;justify-content:flex-end}
.actions a{font-size:14px;font-weight:500}
.flash{padding:11px 16px;border-radius:10px;margin-bottom:18px;background:var(--info-bg);color:var(--info);border:1px solid #BFDBFE}
.flash.error{background:var(--bad-bg);color:var(--bad);border-color:#FECACA}
.flash.ok{background:var(--ok-bg);color:var(--ok);border-color:#BBF7D0}
.chips{display:flex;flex-wrap:wrap;gap:8px}
.chip{font:13px ui-monospace,Consolas,monospace;padding:5px 12px;border-radius:99px;border:1px dashed #FCA5A5;color:var(--bad);background:var(--surface);cursor:pointer;box-shadow:none}
.chip:hover{background:var(--bad-bg);border-color:var(--bad)}
.mono{font-family:ui-monospace,Consolas,monospace}
.key{font:14.5px ui-monospace,Consolas,monospace;background:var(--primary-50);border-color:var(--primary-100);color:var(--primary-700)}
.result{margin-top:12px;padding:10px 12px;border-radius:8px;background:var(--paper);border:1px solid var(--line);font-size:14px}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:22px;align-items:start}
.tw{overflow-x:auto}

/* auth pages */
.auth{min-height:100vh;display:grid;place-items:center;padding:24px;background:var(--paper)}
.auth .panel{width:100%;max-width:400px;padding:32px;box-shadow:0 10px 30px rgba(15,23,42,.08)}
.auth .brand{color:var(--ink);margin:0;padding:0 0 20px;border:0}
.auth .brand small{color:var(--mute)}

/* top header */
.main-col{min-width:0;display:flex;flex-direction:column}
.topbar{position:sticky;top:0;z-index:20;height:64px;display:flex;align-items:center;gap:14px;padding:0 36px;background:var(--topbar);backdrop-filter:saturate(1.4) blur(8px);border-bottom:1px solid var(--line)}
.crumbs{display:flex;align-items:center;gap:8px;font-size:14px;color:var(--mute);min-width:0;margin-right:auto}
.crumbs b{color:var(--ink);font-weight:600;white-space:nowrap}
.crumbs span{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.crumbs svg{width:14px;height:14px;stroke:var(--faint);fill:none;stroke-width:2;flex:none}
.clock{font-size:14px;color:var(--ink-2);font-variant-numeric:tabular-nums;white-space:nowrap;display:flex;align-items:center;gap:7px}
.clock svg{width:16px;height:16px;stroke:var(--faint);fill:none;stroke-width:1.8}
.icon-btn{width:38px;height:38px;padding:0;border-radius:9px;background:var(--surface);border:1px solid var(--line);color:var(--ink-2);box-shadow:none;display:inline-grid;place-items:center}
.icon-btn:hover{background:var(--paper);border-color:var(--input-line)}
.icon-btn svg{width:19px;height:19px;stroke:currentColor;fill:none;stroke-width:1.9;stroke-linecap:round}
.menu-btn{display:none}
.user-menu{position:relative}
.user-btn{display:flex;align-items:center;gap:10px;background:none;border:1px solid transparent;box-shadow:none;color:var(--ink-2);padding:4px 4px 4px 10px;font-weight:500;text-align:right}
.user-btn:hover{background:var(--line-2);border-color:transparent}
.user-btn b{width:36px;height:36px;border-radius:50%;background:var(--side);color:#fff;display:grid;place-items:center;font-size:14px;text-transform:uppercase;box-shadow:0 0 0 2px var(--surface),0 0 0 3px var(--line)}
.user-btn .who{display:flex;flex-direction:column;align-items:flex-end;line-height:1.2}
.user-btn .who strong{color:var(--ink);font-size:14px}
.user-btn .who small{color:var(--mute);font-size:12px}
.hdr-cta{padding:8px 14px}
.hdr-cta svg{width:17px;height:17px;stroke:#fff;fill:none;stroke-width:2;stroke-linecap:round}
.icon-btn.plain{border-color:transparent;background:transparent}
.icon-btn.plain:hover{background:var(--line-2)}
.menu-pop{position:absolute;right:0;top:calc(100% + 6px);min-width:200px;background:var(--surface);border:1px solid var(--line);border-radius:10px;box-shadow:0 12px 32px rgba(15,23,42,.12);padding:6px;display:none}
.menu-pop.open{display:block}
.menu-pop .mp-head{padding:8px 10px 10px;border-bottom:1px solid var(--line-2);margin-bottom:4px;font-size:13px;color:var(--mute)}
.menu-pop .mp-head b{display:block;color:var(--ink);font-size:14px}
.menu-pop a{display:flex;align-items:center;gap:10px;padding:8px 10px;border-radius:7px;color:var(--ink-2);font-size:14px}
.menu-pop a:hover{background:var(--line-2);text-decoration:none}
.menu-pop a.danger{color:var(--bad)}
.backdrop{display:none}

/* modal dialogs */
dialog.modal{border:0;background:var(--surface);padding:0;border-radius:14px;width:min(600px,calc(100vw - 32px));max-height:calc(100vh - 48px);box-shadow:0 24px 64px rgba(15,23,42,.25);color:var(--ink)}
dialog.modal.sm{width:min(420px,calc(100vw - 32px))}
dialog.modal::backdrop{background:rgba(15,23,42,.45);backdrop-filter:blur(2px)}
dialog.modal[open]{animation:pop .16s ease-out}
@keyframes pop{from{opacity:0;transform:translateY(8px) scale(.98)}to{opacity:1;transform:none}}
@media (prefers-reduced-motion:reduce){dialog.modal[open]{animation:none}}
.m-h{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;padding:20px 22px 0}
.m-h h2{font-size:18px}
.m-h p{margin:4px 0 0;color:var(--mute);font-size:14px}
.m-b{padding:18px 22px}
.m-f{display:flex;justify-content:flex-end;gap:10px;padding:14px 22px;border-top:1px solid var(--line);background:var(--paper);border-radius:0 0 14px 14px}
.m-x{width:34px;height:34px;flex:none}
.danger-ic{width:44px;height:44px;border-radius:50%;background:var(--bad-bg);display:grid;place-items:center;margin-bottom:12px}
.danger-ic svg{width:22px;height:22px;stroke:var(--bad);fill:none;stroke-width:2;stroke-linecap:round}
button.danger,.btn.danger{background:#DC2626;border-color:#DC2626}
button.danger:hover{background:#B91C1C;border-color:#B91C1C}
.f2{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.f2 .full{grid-column:1/-1}

/* list toolbar */
.toolbar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;padding:14px 20px;border-bottom:1px solid var(--line)}
.search{position:relative;flex:1 1 240px}
.search svg{position:absolute;left:11px;top:50%;width:17px;height:17px;transform:translateY(-50%);stroke:var(--faint);fill:none;stroke-width:2}
.search input{padding-left:36px}
.toolbar select{width:auto;min-width:150px}
select{font:inherit;font-size:14.5px;color:var(--ink);padding:9px 12px;border:1px solid var(--input-line);border-radius:8px;background:var(--surface);box-shadow:0 1px 2px rgba(15,23,42,.04)}
.icon-act{background:none;border:1px solid transparent;box-shadow:none;color:var(--mute);width:34px;height:34px;padding:0;display:inline-grid;place-items:center;border-radius:8px}
.icon-act svg{width:17px;height:17px;stroke:currentColor;fill:none;stroke-width:1.9;stroke-linecap:round;stroke-linejoin:round}
.icon-act:hover{background:var(--line-2);color:var(--ink)}
.icon-act.del:hover{background:var(--bad-bg);color:var(--bad)}
.notice{display:flex;gap:14px;align-items:center;flex-wrap:wrap;padding:14px 20px;margin-bottom:20px;border:1px solid var(--notice-line);background:var(--notice-bg);box-shadow:none}
.notice p{margin:0;font-size:14.5px}

@media (max-width:1100px){.layout{grid-template-columns:1fr}.summary{grid-template-columns:repeat(3,1fr)}.summary>div:first-child{grid-column:1/-1;border-bottom:1px solid var(--line)}.summary>div:nth-child(2){border-left:0}}
@media (max-width:900px){.cols{grid-template-columns:1fr}}
@media (max-width:900px){
  .shell{display:block;background:none}
  .side{position:fixed;left:0;top:0;bottom:0;width:260px;z-index:50;transform:translateX(-100%);transition:transform .2s ease;box-shadow:none}
  .shell.nav-open .side{transform:none;box-shadow:0 0 40px rgba(15,23,42,.25)}
  .shell.nav-open .backdrop{display:block;position:fixed;inset:0;z-index:40;background:rgba(15,23,42,.4)}
  .menu-btn{display:inline-grid}
  .topbar{padding:0 16px}
  main{padding:22px 16px 48px}
}
@media (max-width:560px){.clock{display:none}.f2{grid-template-columns:1fr}.user-btn span{display:none}}
@media (max-width:560px){
  main{padding:20px 14px 48px}
  .summary>div{padding:16px}
  .sum-big{font-size:24px}
  .hide-sm{display:none}
  table.roll col:nth-child(2){width:62px} table.roll col:nth-child(4){width:92px}
  table.roll .av{display:none}
  table.roll .pill{padding:2px 7px;font-size:12px}
  th,td,.cls-h,.panel-h,.panel-b,.feed li{padding-left:14px;padding-right:14px}
}

/* dark mode */
:root[data-theme=dark]{
  --primary-50:rgba(59,130,246,.16); --primary-100:rgba(59,130,246,.28); --primary-700:#93C5FD; --primary-600:#60A5FA;
  --paper:#0B1220; --surface:#111A2E; --line:#22304D; --line-2:#1A2640;
  --ink:#E5EAF3; --ink-2:#C3CCDB; --mute:#8D99AE; --faint:#5F6C84;
  --ok:#4ADE80; --ok-bg:rgba(34,197,94,.16); --late:#FBBF24; --late-bg:rgba(245,158,11,.16);
  --bad:#F87171; --bad-bg:rgba(239,68,68,.16); --info:#93C5FD; --info-bg:rgba(59,130,246,.16);
  --shadow:0 1px 2px rgba(0,0,0,.3); --input-line:#334155; --hover:#15203A; --topbar:rgba(17,26,46,.9);
  --notice-line:rgba(248,113,113,.35); --notice-bg:rgba(239,68,68,.07);
  color-scheme:dark;
}
:root[data-theme=dark] .flash{border-color:transparent}
:root[data-theme=dark] .key{border-color:var(--primary-100)}
:root[data-theme=dark] .chip{border-color:rgba(248,113,113,.5)}
:root[data-theme=dark] .meter{background:var(--line)}
:root[data-theme=dark] .auth .panel{box-shadow:0 10px 30px rgba(0,0,0,.4)}
.theme-btn .i-sun{display:none}
:root[data-theme=dark] .theme-btn .i-sun{display:block}
:root[data-theme=dark] .theme-btn .i-moon{display:none}

/* language switch */
.seg{display:inline-flex;border:1px solid var(--line);border-radius:9px;padding:2px;background:var(--surface)}
.seg a{padding:5px 10px;border-radius:7px;font-size:13px;font-weight:600;color:var(--mute);text-decoration:none;line-height:1.3}
.seg a:hover{color:var(--ink);text-decoration:none}
.seg a.on{background:var(--grad);color:#fff}
.auth{position:relative}
.auth-tools{position:absolute;top:16px;right:16px;display:flex;gap:8px;align-items:center}
@media (max-width:560px){.seg a{padding:5px 8px}}

/* KPI cards */
.kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:18px;margin:0 0 22px}
.kpi{padding:18px 20px}
.kpi-h{display:flex;align-items:center;gap:10px;font-size:14px;font-weight:600;color:var(--ink-2)}
.kpi-ic{width:34px;height:34px;border-radius:9px;display:grid;place-items:center;flex:none}
.kpi-ic svg{width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:1.9;stroke-linecap:round;stroke-linejoin:round}
.ic-blue{background:var(--primary-50);color:var(--primary-600)}
.ic-green{background:var(--ok-bg);color:var(--ok)}
.ic-amber{background:var(--late-bg);color:var(--late)}
.ic-red{background:var(--bad-bg);color:var(--bad)}
.kpi-v{margin:14px 0 4px;font-size:30px;font-weight:800;line-height:1.1;letter-spacing:-.02em;color:var(--ink)}
.kpi-v span{font-size:15px;font-weight:500;color:var(--mute);letter-spacing:0}
.kpi-d{margin:0;font-size:12.5px;font-weight:600;color:var(--mute)}
.kpi-d.good{color:var(--ok)} .kpi-d.bad{color:var(--bad)}

/* 30-day chart */
.legend-s{display:flex;gap:14px;font-size:13px;color:var(--mute)}
.legend-s span{display:inline-flex;align-items:center;gap:6px}
.legend-s i{width:10px;height:10px;border-radius:3px;display:inline-block}
.lg-ok,.b-ok{background:var(--primary)} .lg-late,.b-late{background:var(--late-bar)}
.chart{display:grid;grid-template-columns:34px 1fr;grid-template-rows:200px auto;gap:6px 8px;padding:18px 20px 16px}
.chart .y{display:flex;flex-direction:column;justify-content:space-between;align-items:flex-end;font-size:11.5px;color:var(--mute);margin:-7px 0}
.plot{position:relative;border-bottom:1px solid var(--line)}
.plot .grid{position:absolute;left:0;right:0;height:0;border-top:1px dashed var(--line-2)}
.bars{position:absolute;inset:0;display:flex;align-items:flex-end;gap:4px}
.bar{flex:1;height:100%;display:flex;flex-direction:column;justify-content:flex-end;min-width:0}
.bar span{display:block;width:100%}
.bar .b-ok{border-radius:0 0 3px 3px}
.bar span:first-child{border-radius:3px 3px 0 0}
.bar.cur .b-ok{background:var(--primary-600)}
.bar:hover{filter:brightness(1.1)}
.chart .x{grid-column:2;display:flex;gap:4px;font-size:11px;color:var(--mute)}
.chart .x span{flex:1;text-align:center;white-space:nowrap;min-width:0;overflow:visible}
.chart .x span:last-child{text-align:right;direction:rtl}
.feed.short{max-height:262px}
:root[data-theme=dark]{--side:#0A1228;--side-2:#15213F}

@media (max-width:1100px){.kpis{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (max-width:900px){.hdr-cta span{display:none}.user-btn .who{display:none}}
@media (max-width:560px){.topbar{gap:8px}.topbar .crumbs{visibility:hidden;min-width:0}.icon-btn.plain{display:none}.user-btn b{width:32px;height:32px}.kpis{gap:12px}.kpi{padding:14px}.kpi-v{font-size:24px}.chart{grid-template-rows:150px auto;padding:14px}}

/* student record */
.back{display:inline-flex;align-items:center;gap:4px;font-size:14px;font-weight:500;color:var(--mute);margin-bottom:12px}
.back svg{width:16px;height:16px;stroke:currentColor;fill:none;stroke-width:2}
.plain-link{color:inherit}
.plain-link:hover{color:var(--primary-600)}
.who.big .av{width:52px;height:52px;font-size:20px}
.who.big h1{font-size:24px}
.meta{display:flex;flex-wrap:wrap;gap:6px 14px;margin:6px 0 0;color:var(--mute);font-size:14px;font-weight:400}
.meta span+span::before{content:"·";margin-right:14px;color:var(--faint)}
.month-nav{display:flex;align-items:center;gap:10px}
.month-nav b{min-width:130px;text-align:center;font-size:15px}
.icon-btn.disabled{opacity:.35;pointer-events:none}
.lg-bad{background:var(--bad-bar)} .lg-none{background:var(--line)} .lg-green{background:var(--ok-bar)}
.cal-legend{flex-wrap:wrap;justify-content:flex-end}
.cal{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:6px;padding:16px 20px}
.cal-wd{font-size:12px;font-weight:600;color:var(--mute);text-align:center;padding-bottom:2px}
.cal-d{min-height:62px;border-radius:9px;padding:7px 8px;display:flex;flex-direction:column;justify-content:space-between;background:var(--line-2);color:var(--faint);font-size:13px}
.cal-d .n{font-weight:600}
.cal-d .t{font-size:12px;font-weight:600}
.cal-d.st-Present{background:var(--ok-bg);color:var(--ok)}
.cal-d.st-Late{background:var(--late-bg);color:var(--late)}
.cal-d.st-Absent{background:var(--bad-bg);color:var(--bad)}
.cal-d.st-future,.cal-d.st-before{background:transparent;border:1px dashed var(--line)}
.cal-d.out{opacity:.35}
.daylist{list-style:none;margin:0;padding:4px 0;max-height:520px;overflow-y:auto}
.daylist li{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:10px 20px}
.daylist li+li{border-top:1px solid var(--line-2)}
.daylist b{display:block;font-size:14px;font-weight:600}
.daylist small{color:var(--mute);font-size:12.5px}
@media (max-width:560px){.panel-h:has(.cal-legend){flex-direction:column;align-items:flex-start}.cal-legend{justify-content:flex-start;gap:4px 12px}.cal{gap:4px;padding:12px}.cal-d{min-height:46px;padding:5px}.cal-d .t{font-size:10.5px}.month-nav b{min-width:0}}

/* softer, elevated cards */
:root{--card-shadow:0 1px 2px rgba(15,23,42,.04),0 8px 24px -6px rgba(15,23,42,.08)}
:root[data-theme=dark]{--card-shadow:none}
:root[data-theme=dark] .panel{border-color:var(--line)}
.panel-h{border-bottom-color:var(--line-2)}
.panel>.panel-h:first-child{border-radius:16px 16px 0 0}
.kpi{padding:20px 22px;transition:transform .15s ease,box-shadow .15s ease}
.kpi:hover{transform:translateY(-2px);box-shadow:0 2px 4px rgba(15,23,42,.05),0 14px 32px -8px rgba(15,23,42,.14)}
@media (prefers-reduced-motion:reduce){.kpi{transition:none}.kpi:hover{transform:none}}
.kpi-ic{border-radius:11px}
.kpi-row{display:flex;align-items:flex-end;justify-content:space-between;gap:8px}
.spark{display:block;margin-bottom:6px;flex:none}
dialog.modal{border-radius:18px}
.m-f{border-radius:0 0 18px 18px}
th:first-child{border-left:0}
/* import dialog */
.drop{position:relative;display:flex;flex-direction:column;align-items:center;gap:4px;padding:26px 16px;border:2px dashed var(--input-line);border-radius:14px;background:var(--paper);cursor:pointer;text-align:center}
.drop:hover{border-color:var(--primary)}
.drop input{position:absolute;inset:0;opacity:0;cursor:pointer}
.drop svg{width:34px;height:34px;stroke:var(--primary);fill:none;stroke-width:1.6;stroke-linecap:round;stroke-linejoin:round;margin-bottom:4px}
.drop-name{font-size:13.5px;font-weight:600;color:var(--primary-600)}
.cols-list{display:flex;flex-wrap:wrap;gap:6px}
.cols-list span{font-size:13px;padding:3px 10px;border-radius:99px;background:var(--line-2);color:var(--ink-2)}
.cols-list b{font-weight:600}
/* settings sub-section */
.sub-sec{margin-top:20px;padding-top:18px;border-top:1px solid var(--line-2)}
.sub-sec h3{font-size:15px;margin:0 0 10px}
label.check{display:flex;gap:8px;align-items:center;font-weight:500;color:var(--ink-2)}
@media (max-width:560px){.spark{width:64px}}

/* holidays */
.holiday-banner{display:flex;gap:14px;align-items:center;padding:14px 18px;margin:0 0 20px;border-radius:14px;background:#EEF2FF;color:#3730A3;border:1px solid #C7D2FE}
.holiday-banner svg{width:26px;height:26px;stroke:currentColor;fill:none;stroke-width:1.8;stroke-linecap:round;flex:none}
.holiday-banner b{display:block}
.holiday-banner span{font-size:14px;opacity:.85}
:root[data-theme=dark] .holiday-banner{background:rgba(99,102,241,.14);color:#C7D2FE;border-color:rgba(99,102,241,.35)}
.cal-d.st-Holiday{background:#E0E7FF;color:#4338CA}
:root[data-theme=dark] .cal-d.st-Holiday{background:rgba(99,102,241,.2);color:#C7D2FE}
.lg-hol{background:#818CF8}
.p-Holiday{background:#E0E7FF;color:#4338CA}
</style></head><body>
{% if active %}
<div class="shell" id="shell">
<aside class="side" id="side">
<a class="brand" href="{{ url_for('today') }}"><img class="logo" src="{{ url_for('static', filename='logo.png') }}" alt="" width="36" height="36"><span>{{ _('Attendance') }}<small>{{ school }}</small></span></a>
<nav class="nav" aria-label="{{ _('Menu') }}">
<div class="nav-label">{{ _('Overview') }}</div>
<a href="{{ url_for('today') }}" class="{{ 'on' if active=='today' }}"><svg aria-hidden="true" viewBox="0 0 24 24"><path d="M3 10.5L12 3l9 7.5V20a1 1 0 0 1-1 1h-5v-6h-6v6H4a1 1 0 0 1-1-1z"/></svg> {{ _('Today') }}</a>
<a href="{{ url_for('history') }}" class="{{ 'on' if active=='history' }}"><svg aria-hidden="true" viewBox="0 0 24 24"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/></svg> {{ _('History') }}</a>
{% if g.get('admin') %}
<div class="nav-label">{{ _('Manage') }}</div>
<a href="{{ url_for('students') }}" class="{{ 'on' if active=='students' }}"><svg aria-hidden="true" viewBox="0 0 24 24"><circle cx="9" cy="8" r="4"/><path d="M2 21a7 7 0 0 1 14 0M17 4a4 4 0 0 1 0 8M22 21a7 7 0 0 0-4-6.3"/></svg> {{ _('Students') }}</a>
<a href="{{ url_for('holidays') }}" class="{{ 'on' if active=='holidays' }}"><svg aria-hidden="true" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="17" rx="2"/><path d="M3 9h18M8 2v4M16 2v4"/><path d="M12 12.5l1 2 2.2.3-1.6 1.5.4 2.2-2-1-2 1 .4-2.2-1.6-1.5 2.2-.3z"/></svg> {{ _('Holidays') }}</a>
<a href="{{ url_for('export') }}" class="{{ 'on' if active=='export' }}"><svg aria-hidden="true" viewBox="0 0 24 24"><path d="M12 3v12M7 10l5 5 5-5M4 21h16"/></svg> {{ _('Export') }}</a>
<div class="nav-label">{{ _('System') }}</div>
<a href="{{ url_for('settings') }}" class="{{ 'on' if active=='settings' }}"><svg aria-hidden="true" viewBox="0 0 24 24"><path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0"/><circle cx="16" cy="6" r="2"/><circle cx="10" cy="12" r="2"/><circle cx="18" cy="18" r="2"/></svg> {{ _('Settings') }}</a>
{% endif %}
</nav>
</aside>
<div class="backdrop" onclick="toggleNav(false)"></div>
<div class="main-col">
<header class="topbar">
<button type="button" class="icon-btn menu-btn" aria-label="{{ _('Open menu') }}" onclick="toggleNav(true)"><svg viewBox="0 0 24 24"><path d="M4 6h16M4 12h16M4 18h16"/></svg></button>
<div class="crumbs"><span>{{ school }}</span><svg aria-hidden="true" viewBox="0 0 24 24"><path d="M9 6l6 6-6 6"/></svg><b>{{ _({'today':'Today','history':'History','students':'Students','holidays':'Holidays','export':'Export','settings':'Settings'}[active]) }}</b></div>
<div class="clock" title="{{ _('University time') }} ({{ cfg.timezone }})"><svg aria-hidden="true" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg><span id="clock"></span></div>
<div class="seg" role="group" aria-label="{{ _('Language') }}"><a href="{{ url_for('set_lang', code='km') }}" class="{{ 'on' if g.get('lang') == 'km' }}" lang="km">ខ្មែរ</a><a href="{{ url_for('set_lang', code='en') }}" class="{{ 'on' if g.get('lang') != 'km' }}" lang="en">EN</a></div>
<button type="button" class="icon-btn theme-btn" onclick="toggleTheme()" aria-label="{{ _('Dark mode') }}" title="{{ _('Dark mode') }} / {{ _('Light mode') }}"><svg class="i-moon" viewBox="0 0 24 24"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg><svg class="i-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg></button>
{% if g.get('admin') %}<a class="btn hdr-cta" href="{{ url_for('students', add=1) }}"><svg aria-hidden="true" viewBox="0 0 24 24"><circle cx="9" cy="8" r="4"/><path d="M2 21a7 7 0 0 1 14 0M19 8v6M16 11h6"/></svg><span>{{ _('Add student') }}</span></a>{% endif %}
{% if g.get('admin') %}<div class="user-menu">
<button type="button" class="user-btn" aria-haspopup="true" aria-expanded="false" onclick="toggleUserMenu(this)"><span class="who"><strong>{{ g.admin.username }}</strong><small>{{ _('Administrator') }}</small></span><b>{{ g.admin.username[:1] }}</b></button>
<div class="menu-pop" id="user-pop">
<div class="mp-head"><b>{{ g.admin.username }}</b>{{ _('Administrator') }}</div>
<a href="{{ url_for('settings') }}#admins">{{ _('Change password') }}</a>
<a href="{{ url_for('logout') }}" class="danger">{{ _('Log out') }}</a>
</div></div>
<a class="icon-btn plain" href="{{ url_for('logout') }}" title="{{ _('Log out') }}" aria-label="{{ _('Log out') }}"><svg viewBox="0 0 24 24"><path d="M9 4H5a1 1 0 0 0-1 1v14a1 1 0 0 0 1 1h4M14 17l5-5-5-5M19 12H9"/></svg></a>
{% else %}<a class="btn" href="{{ url_for('login', next=request.path) }}">{{ _('Admin login') }}</a>{% endif %}
</header>
<main>
{% if db_warning %}<div class="flash error">{{ db_warning }}</div>{% endif %}
{% for cat, msg in get_flashed_messages(with_categories=true) %}<div class="flash {{ cat }}">{{ msg }}</div>{% endfor %}
{% block body %}{% endblock %}
</main>
</div>
</div>

<dialog class="modal sm" id="confirm-dlg" aria-labelledby="confirm-title">
<div class="m-b" style="padding-top:24px">
<div class="danger-ic"><svg aria-hidden="true" viewBox="0 0 24 24"><path d="M12 9v4M12 17h.01M10.3 3.9L2 18a2 2 0 0 0 1.7 3h16.6a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/></svg></div>
<h2 id="confirm-title" style="margin-bottom:6px">{{ _('Are you sure?') }}</h2><p class="mute" id="confirm-text" style="margin:0"></p></div>
<div class="m-f"><button type="button" class="ghost" onclick="this.closest('dialog').close()">{{ _('Cancel') }}</button><button type="button" class="danger" id="confirm-ok">{{ _('Confirm') }}</button></div>
</dialog>

<script>

function toggleTheme(){const t=document.documentElement.dataset.theme==='dark'?'light':'dark';document.documentElement.dataset.theme=t;try{localStorage.setItem('theme',t)}catch(e){}}
function toggleNav(open){document.getElementById('shell').classList.toggle('nav-open', open);}
function toggleUserMenu(btn){const p=document.getElementById('user-pop');const o=!p.classList.contains('open');p.classList.toggle('open',o);btn.setAttribute('aria-expanded',o);}
document.addEventListener('click',e=>{const p=document.getElementById('user-pop');if(p&&!e.target.closest('.user-menu'))p.classList.remove('open');});
document.addEventListener('keydown',e=>{if(e.key==='Escape'){toggleNav(false);const p=document.getElementById('user-pop');if(p)p.classList.remove('open');}});
(function clock(){const el=document.getElementById('clock');if(!el)return;
  const o={timeZone:{{ cfg.timezone|tojson }},weekday:'short',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'};
  const mk=l=>{try{const f=new Intl.DateTimeFormat(l,o);return f.format(new Date())?f:null}catch(e){return null}};
  const f=mk({{ ('km-KH' if g.get('lang') == 'km' else 'en-GB')|tojson }})||mk('en-GB');
  const tick=()=>{try{el.textContent=f.format(new Date());}catch(e){}};if(f){tick();setInterval(tick,15000);}})();
/* Forms with data-confirm="message" ask in a dialog before submitting. */
document.addEventListener('submit',e=>{const f=e.target;if(!f.dataset.confirm||f.dataset.confirmed)return;e.preventDefault();
  const d=document.getElementById('confirm-dlg');document.getElementById('confirm-title').textContent=f.dataset.confirmTitle||T['Are you sure?'];
  document.getElementById('confirm-text').textContent=f.dataset.confirm;const ok=document.getElementById('confirm-ok');
  ok.textContent=f.dataset.confirmButton||T['Confirm'];ok.onclick=()=>{f.dataset.confirmed='1';d.close();f.requestSubmit?f.requestSubmit():f.submit();};d.showModal();});
</script>
{% else %}
<div class="auth"><div class="auth-tools"><div class="seg" role="group" aria-label="{{ _('Language') }}"><a href="{{ url_for('set_lang', code='km') }}" class="{{ 'on' if g.get('lang') == 'km' }}" lang="km">ខ្មែរ</a><a href="{{ url_for('set_lang', code='en') }}" class="{{ 'on' if g.get('lang') != 'km' }}" lang="en">EN</a></div>
<button type="button" class="icon-btn theme-btn" onclick="toggleTheme()" aria-label="{{ _('Dark mode') }}" title="{{ _('Dark mode') }} / {{ _('Light mode') }}"><svg class="i-moon" viewBox="0 0 24 24"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg><svg class="i-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg></button></div><div class="panel">
{% if db_warning %}<div class="flash error">{{ db_warning }}</div>{% endif %}
{% for cat, msg in get_flashed_messages(with_categories=true) %}<div class="flash {{ cat }}">{{ msg }}</div>{% endfor %}
{% block auth %}{% endblock %}
</div></div>
<script>function toggleTheme(){const t=document.documentElement.dataset.theme==='dark'?'light':'dark';document.documentElement.dataset.theme=t;try{localStorage.setItem('theme',t)}catch(e){}}</script>
{% endif %}
</body></html>""",

"setup.html": """{% extends 'base.html' %}{% block title %}{{ _('Set up') }}{% endblock %}{% block auth %}
<p class="brand"><img class="logo" src="{{ url_for('static', filename='logo.png') }}" alt="" width="36" height="36"><span>{{ _('Attendance') }}<small>{{ _('First-time setup') }}</small></span></p>
<h1 style="font-size:22px;margin:0 0 6px">{{ _('Create the admin account') }}</h1>
<p class="mute" style="margin:0 0 20px">{{ _('You only do this once. After that, this page is closed and admins sign in with the account below.') }}</p>
<form method="post">
<div class="field"><label for="school_name">{{ _('University name') }}</label><input id="school_name" name="school_name" required value="{{ cfg.school_name }}"></div>
<div class="field"><label for="username">{{ _('Username') }}</label><input id="username" name="username" required autocomplete="username" value="admin"></div>
<div class="field"><label for="password">{{ _('Password') }}</label><input id="password" type="password" name="password" required minlength="8" autocomplete="new-password"><div class="hint">{{ _('At least 8 characters.') }}</div></div>
<div class="field"><label for="password2">{{ _('Repeat password') }}</label><input id="password2" type="password" name="password2" required minlength="8" autocomplete="new-password"></div>
<button style="width:100%;margin-top:6px">{{ _('Create account') }}</button></form>{% endblock %}""",

"login.html": """{% extends 'base.html' %}{% block title %}{{ _('Admin login') }}{% endblock %}{% block auth %}
<p class="brand"><img class="logo" src="{{ url_for('static', filename='logo.png') }}" alt="" width="36" height="36"><span>{{ school }}<small>{{ _('Attendance') }}</small></span></p>
<h1 style="font-size:20px;margin:0 0 4px">{{ _('Admin login') }}</h1>
<p class="mute" style="margin:0 0 22px">{{ _('Sign in to manage students and settings.') }}</p>
<form method="post">
<div class="field"><label for="username">{{ _('Username') }}</label><input id="username" name="username" required autofocus autocomplete="username"></div>
<div class="field"><label for="password">{{ _('Password') }}</label><input id="password" type="password" name="password" required autocomplete="current-password"></div>
<button style="width:100%;margin-top:6px">{{ _('Log in') }}</button></form>
<p style="margin:18px 0 0;text-align:center"><a href="{{ url_for('today') }}">{{ _("View today's attendance without logging in") }}</a></p>{% endblock %}""",

"hero.html": """<div class="page-h">
<div><h1>{% if active == 'today' and g.admin %}{{ _('Hello, {name}', name=g.admin.username) }}{% elif active == 'today' %}{{ _('Today') }}{% else %}{{ _('Attendance report') }}{% endif %}</h1><p>{{ day_label }} · {{ school }}</p></div>
{% if active == 'history' %}<form class="row" method="get">
<input aria-label="{{ _('Date') }}" type="date" name="date" value="{{ day }}" onchange="this.form.submit()" style="width:auto">
{% if g.admin %}<a class="btn ghost" href="{{ url_for('export_csv', start=day, end=day) }}">{{ _('Download CSV') }}</a>{% endif %}
</form>{% endif %}
</div>
{% if holiday %}<div class="holiday-banner"><svg aria-hidden="true" viewBox="0 0 24 24"><path d="M12 3v2M12 19v2M5 12H3M21 12h-2M6.3 6.3L4.9 4.9M19.1 19.1l-1.4-1.4M6.3 17.7l-1.4 1.4M19.1 4.9l-1.4 1.4"/><circle cx="12" cy="12" r="4"/></svg>
<div><b>{{ _('Holiday: {name}', name=holiday) }}</b><span>{{ _('No attendance is counted today.') if not past else _('No attendance is counted on this day.') }}</span></div></div>{% endif %}
{% if counts.total %}
{% macro delta(now, before, up_is_good=True) -%}
{%- set d = now - before -%}
{%- if d == 0 %}<p class="kpi-d flat">= {{ same }}</p>
{%- else %}<p class="kpi-d {{ 'good' if (d > 0) == up_is_good else 'bad' }}">{{ '↑' if d > 0 else '↓' }} {{ d|abs }} {{ vs }}</p>{% endif -%}
{%- endmacro %}
<section class="kpis">
<div class="panel kpi"><div class="kpi-h"><span class="kpi-ic ic-blue"><svg viewBox="0 0 24 24"><circle cx="9" cy="8" r="4"/><path d="M2 21a7 7 0 0 1 14 0M16 11l2 2 4-4"/></svg></span>{{ _('Arrived') if past else _('Arrived so far') }}</div>
<div class="kpi-row"><p class="kpi-v num">{{ counts.present + counts.late }}<span> / {{ counts.total }}</span></p><span title="{{ _('Last 7 class days') }}">{{ spark_svg(spark.arrived, "#3B82F6") }}</span></div>
{{ delta(counts.present + counts.late, prev.arrived) }}</div>
<div class="panel kpi"><div class="kpi-h"><span class="kpi-ic ic-green"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M8 12.5l2.5 2.5L16 9.5"/></svg></span>{{ _('On time') }}</div>
<div class="kpi-row"><p class="kpi-v num">{{ counts.present }}<span> {{ (100 * counts.present / counts.total)|round|int }}%</span></p><span title="{{ _('Last 7 class days') }}">{{ spark_svg(spark.present, "#22C55E") }}</span></div>
{{ delta(counts.present, prev.present) }}</div>
<div class="panel kpi"><div class="kpi-h"><span class="kpi-ic ic-amber"><svg viewBox="0 0 24 24"><circle cx="12" cy="13" r="8"/><path d="M12 9v4l2 2M5 3L2 6M19 3l3 3"/></svg></span>{{ _('Late') }}</div>
<div class="kpi-row"><p class="kpi-v num">{{ counts.late }}<span> {{ (100 * counts.late / counts.total)|round|int }}%</span></p><span title="{{ _('Last 7 class days') }}">{{ spark_svg(spark.late, "#F59E0B") }}</span></div>
{{ delta(counts.late, prev.late, False) }}</div>
<div class="panel kpi"><div class="kpi-h"><span class="kpi-ic ic-red"><svg viewBox="0 0 24 24"><circle cx="9" cy="8" r="4"/><path d="M2 21a7 7 0 0 1 14 0M17 9l5 5M22 9l-5 5"/></svg></span>{{ _('Absent') }}</div>
<div class="kpi-row"><p class="kpi-v num">{{ counts.absent }}<span> {{ (100 * counts.absent / counts.total)|round|int }}%</span></p><span title="{{ _('Last 7 class days') }}">{{ spark_svg(spark.absent, "#F87171") }}</span></div>
{{ delta(counts.absent, prev.absent, False) }}</div>
</section>
{% else %}<div class="panel empty-state"><p style="margin:0 0 12px;font-size:16px;color:var(--ink)">{{ _('No students registered yet') }}</p>
{% if g.admin %}<a class="btn" href="{{ url_for('students') }}">{{ _('Register students') }}</a>{% else %}<p class="mute" style="margin:0">{{ _("An admin needs to register the students' cards first.") }}</p>{% endif %}</div>
{% endif %}""",

"trend.html": """{% if counts.total %}<div class="panel">
<div class="panel-h"><h2>{{ _('Attendance, last 30 days') }}</h2>
<div class="legend-s"><span><i class="lg-ok"></i>{{ _('On time') }}</span><span><i class="lg-late"></i>{{ _('Late') }}</span></div></div>
<div class="chart" role="img" aria-label="{{ _('Attendance, last 30 days') }}">
<div class="y">{% for f in [1, 0.75, 0.5, 0.25, 0] %}<span>{{ (trend_max * f)|round|int }}</span>{% endfor %}</div>
<div class="plot">
{% for f in [0, 25, 50, 75, 100] %}<i class="grid" style="bottom:{{ f }}%"></i>{% endfor %}
<div class="bars">{% for t in trend %}<div class="bar{{ ' cur' if t.day == day }}" title="{{ t.day }} · {{ _('On time') }} {{ t.present }} · {{ _('Late') }} {{ t.late }}">
<span class="b-late" style="height:{{ 100 * t.late / trend_max }}%"></span><span class="b-ok" style="height:{{ 100 * t.present / trend_max }}%"></span></div>{% endfor %}</div>
</div>
<div class="x">{% for t in trend %}<span>{{ t.label if loop.index0 % 5 == 4 or loop.last else '' }}</span>{% endfor %}</div>
</div></div>{% endif %}""",

"classes.html": """{% if groups %}<div class="panel">
{% for g_name, g_rows in groups %}<section class="cls">
<div class="cls-h"><h2>{{ g_name }}</h2><span class="badge num">{{ _('{a} of {b} in', a=g_rows|rejectattr('status','equalto','Absent')|list|length, b=g_rows|length) }}</span></div>
<div class="tw"><table class="roll">
<colgroup><col><col style="width:110px"><col class="hide-sm" style="width:110px"><col style="width:120px"></colgroup>
<thead><tr><th>{{ _('Student') }}</th><th>{{ _('Time in') }}</th><th class="hide-sm">{{ _('Time out') }}</th><th>{{ _('Status') }}</th></tr></thead>
<tbody>{% for r in g_rows %}<tr>
<td><div class="who"><span class="av {{ r.status }}" aria-hidden="true">{{ r.name[:1] }}</span><div>{% if g.admin %}<a class="plain-link" href="{{ url_for('student_detail', sid=r.id) }}">{{ r.name }}</a>{% else %}{{ r.name }}{% endif %}{% if r.student_code %}<small>{{ r.student_code }}</small>{% endif %}</div></div></td>
<td class="t{{ ' empty' if not r.check_in }}">{{ r.check_in[:5] if r.check_in else '—' }}</td>
<td class="t hide-sm{{ ' empty' if not r.check_out }}">{{ r.check_out[:5] if r.check_out else '—' }}</td>
<td><span class="pill p-{{ r.status }}">{{ _('On time') if r.status == 'Present' else _(r.status) }}</span></td>
</tr>{% endfor %}</tbody></table></div></section>{% endfor %}
</div>{% endif %}""",

"today.html": """{% extends 'base.html' %}{% block title %}{{ _('Today') }}{% endblock %}{% block body %}
{% include 'hero.html' %}
<div class="layout" style="margin-bottom:22px">
<div>{% include 'trend.html' %}</div>
<div class="panel">
<div class="panel-h"><h2>{{ _('Recent scans') }}</h2><span class="live" id="live"><i></i><span>{{ _('Live') }}</span></span></div>
<ul class="feed short" id="feed"><li><span></span><span class="mute">{{ _('Loading…') }}</span><span></span></li></ul>
</div></div>
<div class="layout">
<div>{% include 'classes.html' %}</div>
<aside class="stack-gap">
{% if g.admin %}
<div class="panel"><div class="panel-h"><h2>{{ _('Try a card') }}</h2></div><div class="panel-b">
<form class="row" method="post" action="{{ url_for('simulate') }}">
<div class="grow"><label for="uid" class="mute" style="font-weight:400">{{ _('Card UID, without a reader') }}</label><input id="uid" name="uid" placeholder="31C1BA75" required class="mono"></div><button>{{ _('Scan') }}</button></form>
{% if last_reply %}<div class="result">{{ _('Reader would show:') }} <b>{{ last_reply.split('|')[1] }}</b> / <b>{{ last_reply.split('|')[2] }}</b> <span class="pill p-{{ last_reply.split('|')[0] }}">{{ _({'IN':'In','OUT':'Out','INFO':'Again','DENY':'Denied'}.get(last_reply.split('|')[0], 'Denied')) }}</span></div>{% endif %}
</div></div>
<div class="panel"><div class="panel-h"><h2>Telegram</h2></div><div class="panel-b">
<p class="mute" style="margin:0 0 12px">{% if tg_ok %}{{ _('Messages go to the lecturer group, and to students who have a chat ID.') }}{% else %}{{ _('Not set up yet. Add the bot token and chat ID in') }} <a href="{{ url_for('settings') }}">{{ _('Settings') }}</a>.{% endif %}
{% if serial_text %}<br>Arduino UNO: {{ serial_text }}{% endif %}</p>
<form method="post" action="{{ url_for('test_telegram') }}"><button class="ghost">{{ _('Send test message') }}</button></form>
</div></div>
{% endif %}
</aside></div>
<script>
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const LABEL = {IN:T['In'], OUT:T['Out'], INFO:T['Again'], DENY:T['Denied']};
async function refresh(){
  const live = document.getElementById('live');
  try{
    const r = await fetch('{{ url_for('api_scans') }}', {cache:'no-store'});
    if(!r.ok) throw 0;
    const data = await r.json();
    document.getElementById('feed').innerHTML = data.length ? data.map(s => {
      let who;
      if (s.name) who = esc(s.name);
      else if (s.uid) who = `${T['Unknown card']}<small><span class="uid">${esc(s.uid)}</span> · <a href="{{ url_for('students') }}?uid=${encodeURIComponent(s.uid)}">${T['Register']}</a></small>`;
      else who = `<span class="mute">${T['Unknown card']}</span>`;
      return `<li><span class="time">${esc(s.time.slice(0,5))}</span><span class="nm">${who}</span><span class="pill p-${esc(s.result)}">${LABEL[s.result] || esc(s.result)}</span></li>`;
    }).join('') : `<li style="display:block" class="mute">${T['No cards scanned yet today.']}</li>`;
    live.className = 'live'; live.lastElementChild.textContent = T['Live'];
  }catch(e){ live.className = 'live off'; live.lastElementChild.textContent = T['Offline']; }
}
refresh(); setInterval(refresh, 8000);
</script>{% endblock %}""",

"students.html": """{% extends 'base.html' %}{% block title %}{{ _('Students') }}{% endblock %}{% block body %}
<div class="page-h"><div><h1>{{ _('Students') }}</h1><p>{{ _('{n} registered', n=rows|length) }}</p></div>
<div class="row"><button type="button" class="ghost" onclick="document.getElementById('import-dlg').showModal()"><svg aria-hidden="true" viewBox="0 0 24 24" style="width:17px;height:17px;stroke:currentColor;fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round"><path d="M12 15V3M7 8l5-5 5 5M4 21h16"/></svg>{{ _('Import') }}</button>
<button type="button" onclick="openStudent()"><svg aria-hidden="true" viewBox="0 0 24 24" style="width:17px;height:17px;stroke:#fff;fill:none;stroke-width:2.4;stroke-linecap:round"><path d="M12 5v14M5 12h14"/></svg>{{ _('Add student') }}</button></div></div>

<dialog class="modal" id="import-dlg" aria-labelledby="im-title">
<form method="post" action="{{ url_for('import_students') }}" enctype="multipart/form-data">
<div class="m-h"><div><h2 id="im-title">{{ _('Import students') }}</h2><p>{{ _('Upload an Excel (.xlsx) or CSV file. One row per student.') }}</p></div>
<button type="button" class="icon-btn m-x" aria-label="{{ _('Close') }}" onclick="this.closest('dialog').close()"><svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg></button></div>
<div class="m-b">
<label class="drop" id="drop"><input type="file" name="file" accept=".xlsx,.csv" required onchange="document.getElementById('drop-name').textContent=this.files[0]?this.files[0].name:''">
<svg aria-hidden="true" viewBox="0 0 24 24"><path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6M12 18v-6M9 15l3-3 3 3"/></svg>
<b>{{ _('Import file') }}</b><span class="mute">.xlsx · .csv</span><span id="drop-name" class="drop-name"></span></label>
<p style="margin:16px 0 6px;font-weight:600;font-size:14px">{{ _('Columns') }}</p>
<div class="cols-list"><span><b>Card UID</b> {{ _('required') }}</span><span><b>Name</b> {{ _('required') }}</span><span>Student ID</span><span>Major</span><span>Year</span><span>Telegram chat ID</span></div>
<p class="hint" style="margin-top:10px">{{ _('If a card UID already exists, that student is updated.') }}</p>
</div>
<div class="m-f" style="justify-content:space-between"><a class="btn ghost" href="{{ url_for('import_template') }}">{{ _('Download template') }}</a>
<div class="row"><button type="button" class="ghost" onclick="this.closest('dialog').close()">{{ _('Cancel') }}</button><button>{{ _('Import') }}</button></div></div>
</form></dialog>

{% if unknown %}<div class="panel notice">
<p>{{ _('Unknown cards scanned recently: {n}. Click one to register it.', n=unknown|length) }}</p>
<div class="chips">{% for u in unknown %}<button type="button" class="chip" onclick="openStudent({uid: '{{ u.uid }}'})" title="{{ _('Last scanned {t}', t=u.last[:16]|replace('T',' ')) }}">{{ u.uid }}</button>{% endfor %}</div>
</div>{% endif %}

<div class="panel">
{% if rows %}
<div class="toolbar">
<label class="search"><svg aria-hidden="true" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/></svg>
<input id="q" type="search" placeholder="{{ _('Search by name, student ID or card UID') }}" aria-label="{{ _('Search students') }}" oninput="filterRows()"></label>
<select id="fm" aria-label="{{ _('Filter by major') }}" onchange="filterRows()"><option value="">{{ _('All majors') }}</option>{% for m in majors %}<option>{{ m }}</option>{% endfor %}</select>
<select id="fy" aria-label="{{ _('Filter by year') }}" onchange="filterRows()"><option value="">{{ _('All years') }}</option>{% for y in range(1, 7) %}<option value="{{ y }}">{{ _('Year {n}', n=y) }}</option>{% endfor %}</select>
</div>
<div class="tw"><table>
<thead><tr><th>{{ _('Student') }}</th><th>{{ _('Major') }}</th><th>{{ _('Year') }}</th><th class="hide-sm">{{ _('Card UID') }}</th><th class="hide-sm">Telegram</th><th style="width:132px"></th></tr></thead>
<tbody id="rows">{% for s in rows %}<tr data-major="{{ s.major or '' }}" data-year="{{ s.year or '' }}" data-q="{{ (s.name ~ ' ' ~ (s.student_code or '') ~ ' ' ~ s.uid)|lower }}">
<td><div class="who"><span class="av" aria-hidden="true">{{ s.name[:1] }}</span><div><a class="plain-link" href="{{ url_for('student_detail', sid=s.id) }}">{{ s.name }}</a>{% if s.student_code %}<small>{{ s.student_code }}</small>{% endif %}</div></div></td>
<td>{{ s.major or '—' }}</td><td>{{ s.year or '—' }}</td><td class="mono hide-sm" style="font-size:14px">{{ s.uid }}</td>
<td class="hide-sm">{{ _('Yes') if s.chat_id else '—' }}</td>
<td><div class="actions" style="gap:2px">
<a class="icon-act" href="{{ url_for('student_detail', sid=s.id) }}" title="{{ _('View attendance') }}" aria-label="{{ _('View attendance') }} {{ s.name }}"><svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="17" rx="2"/><path d="M3 9h18M8 2v4M16 2v4M8 14l2.5 2.5L16 12"/></svg></a>
<button type="button" class="icon-act" title="{{ _('Edit') }}" aria-label="{{ _('Edit') }} {{ s.name }}" onclick='openStudent({{ {"id": s.id, "uid": s.uid, "name": s.name, "student_code": s.student_code or "", "major": s.major or "", "year": s.year or "", "chat_id": s.chat_id or ""}|tojson }})'><svg viewBox="0 0 24 24"><path d="M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/></svg></button>
<form method="post" action="{{ url_for('delete_student', sid=s.id) }}" data-confirm-title="{{ _('Delete {name}?', name=s.name) }}" data-confirm="{{ _("This also deletes all of their attendance records. This can't be undone.") }}" data-confirm-button="{{ _('Delete student') }}">
<button class="icon-act del" title="{{ _('Delete') }}" aria-label="{{ _('Delete') }} {{ s.name }}"><svg viewBox="0 0 24 24"><path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/></svg></button></form>
</div></td></tr>{% endfor %}</tbody></table></div>
<p class="empty-state" id="no-match" hidden>{{ _('No students match your search.') }}</p>
{% else %}<div class="empty-state"><p style="margin:0 0 14px;color:var(--ink);font-size:16px">{{ _('No students yet') }}</p>
<p style="margin:0 0 16px">{{ _('Tap a new card on the reader, or add a student by hand.') }}</p><button type="button" onclick="openStudent()">{{ _('Add student') }}</button></div>{% endif %}
</div>

<dialog class="modal" id="student-dlg" aria-labelledby="sd-title">
<form method="post" action="{{ url_for('save_student') }}">
<div class="m-h"><div><h2 id="sd-title">{{ _('Add student') }}</h2><p id="sd-sub">{{ _('Register a new RFID card.') }}</p></div>
<button type="button" class="icon-btn m-x" aria-label="{{ _('Close') }}" onclick="this.closest('dialog').close()"><svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg></button></div>
<div class="m-b">
<input type="hidden" name="id" id="sd-id">
<div class="f2">
<div class="full"><label for="sd-name">{{ _('Full name') }}</label><input id="sd-name" name="name" required placeholder="សុខា Sokha"><div class="hint">{{ _("Write Khmer and Latin. The reader's screen only shows the Latin part.") }}</div></div>
<div><label for="sd-uid">{{ _('Card UID') }}</label><input id="sd-uid" name="uid" class="mono" required placeholder="31C1BA75"></div>
<div><label for="sd-code">{{ _('Student ID') }}</label><input id="sd-code" name="student_code" placeholder="CS24001"></div>
<div><label for="sd-major">{{ _('Major') }}</label><input id="sd-major" name="major" list="majors" placeholder="Computer Science">
<datalist id="majors">{% for m in majors %}<option value="{{ m }}">{% endfor %}</datalist></div>
<div><label for="sd-year">{{ _('Year') }}</label><select id="sd-year" name="year" style="width:100%"><option value="">—</option>{% for y in range(1, 7) %}<option value="{{ y }}">{{ _('Year {n}', n=y) }}</option>{% endfor %}</select></div>
<div class="full"><label for="sd-chat">{{ _("Student's Telegram chat ID") }}</label><input id="sd-chat" name="chat_id" placeholder="{{ _('Optional') }}"><div class="hint">{{ _('If set, the student also gets their own check-in and check-out messages.') }}</div></div>
</div></div>
<div class="m-f"><button type="button" class="ghost" onclick="this.closest('dialog').close()">{{ _('Cancel') }}</button><button id="sd-save">{{ _('Add student') }}</button></div>
</form></dialog>

<script>
function openStudent(s){
  s = s || {};
  const d = document.getElementById('student-dlg'), edit = !!s.id;
  document.getElementById('sd-title').textContent = edit ? T['Edit student'] : T['Add student'];
  document.getElementById('sd-sub').textContent = edit ? s.name : (s.uid ? T['Register card {uid}.'].replace('{uid}', s.uid) : T['Register a new RFID card.']);
  document.getElementById('sd-save').textContent = edit ? T['Save changes'] : T['Add student'];
  for (const [k, id] of [['id','sd-id'],['uid','sd-uid'],['name','sd-name'],['student_code','sd-code'],['major','sd-major'],['year','sd-year'],['chat_id','sd-chat']])
    document.getElementById(id).value = s[k] ?? '';
  d.showModal();
  document.getElementById(s.uid && !edit ? 'sd-name' : (edit ? 'sd-name' : 'sd-uid')).focus();
}
function filterRows(){
  const q = (document.getElementById('q').value || '').trim().toLowerCase(),
        m = document.getElementById('fm').value, y = document.getElementById('fy').value;
  let shown = 0;
  for (const tr of document.querySelectorAll('#rows tr')) {
    const ok = (!q || tr.dataset.q.includes(q)) && (!m || tr.dataset.major === m) && (!y || tr.dataset.year === y);
    tr.hidden = !ok; shown += ok;
  }
  document.getElementById('no-match').hidden = shown > 0;
}
{% if edit %}openStudent({{ {"id": edit.id, "uid": edit.uid, "name": edit.name, "student_code": edit.student_code or "", "major": edit.major or "", "year": edit.year or "", "chat_id": edit.chat_id or ""}|tojson }});
{% elif prefill %}openStudent({uid: {{ prefill|tojson }}});
{% elif request.args.get('add') %}openStudent();{% endif %}
</script>{% endblock %}""",

"student.html": """{% extends 'base.html' %}{% block title %}{{ st.name }}{% endblock %}{% block body %}
<a class="back" href="{{ url_for('students') }}"><svg aria-hidden="true" viewBox="0 0 24 24"><path d="M15 6l-6 6 6 6"/></svg>{{ _('All students') }}</a>
<div class="page-h">
<div class="who big"><span class="av" aria-hidden="true">{{ st.name[:1] }}</span><div><h1>{{ st.name }}</h1>
<p class="meta">{% if st.student_code %}<span>{{ st.student_code }}</span>{% endif %}{% if study %}<span>{{ study }}</span>{% endif %}<span class="mono">{{ st.uid }}</span>{% if st.chat_id %}<span>Telegram ✓</span>{% endif %}</p></div></div>
<div class="row">
<div class="month-nav">
<a class="icon-btn" href="{{ url_for('student_detail', sid=st.id, month=prev_m) }}" aria-label="{{ _('Previous month') }}" title="{{ _('Previous month') }}"><svg viewBox="0 0 24 24"><path d="M15 6l-6 6 6 6"/></svg></a>
<b>{{ month_label }}</b>
{% if next_m %}<a class="icon-btn" href="{{ url_for('student_detail', sid=st.id, month=next_m) }}" aria-label="{{ _('Next month') }}" title="{{ _('Next month') }}"><svg viewBox="0 0 24 24"><path d="M9 6l6 6-6 6"/></svg></a>{% else %}<span class="icon-btn disabled" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M9 6l6 6-6 6"/></svg></span>{% endif %}
</div>
{% if cur_m != this_m %}<a class="btn ghost" href="{{ url_for('student_detail', sid=st.id) }}">{{ _('This month') }}</a>{% endif %}
<button type="button" class="ghost" onclick='openStudent({{ {"id": st.id, "uid": st.uid, "name": st.name, "student_code": st.student_code or "", "major": st.major or "", "year": st.year or "", "chat_id": st.chat_id or ""}|tojson }})'>{{ _('Edit') }}</button>
</div></div>

<section class="kpis">
<div class="panel kpi"><div class="kpi-h"><span class="kpi-ic ic-blue"><svg viewBox="0 0 24 24"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/></svg></span>{{ _('Attendance rate') }}</div>
<p class="kpi-v num">{{ rate if rate is not none else '—' }}{% if rate is not none %}<span>%</span>{% endif %}</p>
<div class="meter" style="margin:8px 0 6px"><span class="s-ok" style="width:{{ (100 * c.Present / counted) if counted else 0 }}%"></span><span class="s-late" style="width:{{ (100 * c.Late / counted) if counted else 0 }}%"></span></div>
<p class="kpi-d">{{ _('{n} of {m} class days', n=c.Present + c.Late, m=counted) }}</p></div>
<div class="panel kpi"><div class="kpi-h"><span class="kpi-ic ic-green"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M8 12.5l2.5 2.5L16 9.5"/></svg></span>{{ _('On time') }}</div>
<p class="kpi-v num">{{ c.Present }}<span> {{ _('days') }}</span></p>
<p class="kpi-d">{{ _('Average arrival') }}: <b class="num">{{ avg or '—' }}</b></p></div>
<div class="panel kpi"><div class="kpi-h"><span class="kpi-ic ic-amber"><svg viewBox="0 0 24 24"><circle cx="12" cy="13" r="8"/><path d="M12 9v4l2 2M5 3L2 6M19 3l3 3"/></svg></span>{{ _('Late') }}</div>
<p class="kpi-v num">{{ c.Late }}<span> {{ _('days') }}</span></p><p class="kpi-d">{{ _('Late after') }} {{ cfg.late_after }}</p></div>
<div class="panel kpi"><div class="kpi-h"><span class="kpi-ic ic-red"><svg viewBox="0 0 24 24"><circle cx="9" cy="8" r="4"/><path d="M2 21a7 7 0 0 1 14 0M17 9l5 5M22 9l-5 5"/></svg></span>{{ _('Absent') }}</div>
<p class="kpi-v num">{{ c.Absent }}<span> {{ _('days') }}</span></p><p class="kpi-d">{{ _('Registered') }} {{ since }}</p></div>
</section>

<div class="layout">
<div class="panel">
<div class="panel-h"><h2>{{ month_label }}</h2>
<div class="legend-s cal-legend"><span><i class="lg-green"></i>{{ _('On time') }}</span><span><i class="lg-late"></i>{{ _('Late') }}</span><span><i class="lg-bad"></i>{{ _('Absent') }}</span><span><i class="lg-hol"></i>{{ _('Holiday') }}</span><span><i class="lg-none"></i>{{ _('No class') }}</span></div></div>
<div class="cal">
{% for wd in ['Mon','Tue','Wed','Thu','Fri','Sat','Sun'] %}<div class="cal-wd">{{ _(wd) }}</div>{% endfor %}
{% for week in weeks %}{% for d in week %}
<div class="cal-d st-{{ d.status }}{{ ' out' if not d.in_month }}" title="{{ d.day }}{% if d.status in ('Present','Late','Absent') %} · {{ _('On time') if d.status == 'Present' else _(d.status) }}{% endif %}{% if d.time %} · {{ d.time }}{% endif %}">
<span class="n">{{ d.n }}</span>{% if d.time %}<span class="t num">{{ d.time }}</span>{% elif d.status == 'Absent' %}<span class="t">✕</span>{% endif %}</div>
{% endfor %}{% endfor %}
</div>
<p class="hint" style="padding:0 20px 16px;margin:0">{{ _('A class day is a day when at least one student scanned a card.') }}</p>
</div>

<div class="panel">
<div class="panel-h"><h2>{{ _('Day by day') }}</h2></div>
{% if days %}<ul class="daylist">{% for d in days %}<li>
<div><b>{{ d.label }}</b><small class="num">{% if d.check_in %}{{ _('Time in') }} {{ d.check_in[:5] }}{% endif %}{% if d.check_out %} · {{ _('Time out') }} {{ d.check_out[:5] }}{% endif %}</small></div>
<span class="pill p-{{ d.status }}">{{ _('On time') if d.status == 'Present' else _(d.status) }}</span></li>{% endfor %}</ul>
{% else %}<p class="empty-state">{{ _('No class days in this month yet.') }}</p>{% endif %}
</div>
</div>

<dialog class="modal" id="student-dlg" aria-labelledby="sd-title">
<form method="post" action="{{ url_for('save_student') }}">
<div class="m-h"><div><h2 id="sd-title">{{ _('Edit student') }}</h2><p id="sd-sub">{{ st.name }}</p></div>
<button type="button" class="icon-btn m-x" aria-label="{{ _('Close') }}" onclick="this.closest('dialog').close()"><svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg></button></div>
<div class="m-b"><input type="hidden" name="id" id="sd-id"><input type="hidden" name="next" value="{{ request.path }}">
<div class="f2">
<div class="full"><label for="sd-name">{{ _('Full name') }}</label><input id="sd-name" name="name" required></div>
<div><label for="sd-uid">{{ _('Card UID') }}</label><input id="sd-uid" name="uid" class="mono" required></div>
<div><label for="sd-code">{{ _('Student ID') }}</label><input id="sd-code" name="student_code"></div>
<div><label for="sd-major">{{ _('Major') }}</label><input id="sd-major" name="major"></div>
<div><label for="sd-year">{{ _('Year') }}</label><select id="sd-year" name="year" style="width:100%"><option value="">—</option>{% for y in range(1, 7) %}<option value="{{ y }}">{{ _('Year {n}', n=y) }}</option>{% endfor %}</select></div>
<div class="full"><label for="sd-chat">{{ _("Student's Telegram chat ID") }}</label><input id="sd-chat" name="chat_id" placeholder="{{ _('Optional') }}"></div>
</div></div>
<div class="m-f"><button type="button" class="ghost" onclick="this.closest('dialog').close()">{{ _('Cancel') }}</button><button>{{ _('Save changes') }}</button></div>
</form></dialog>
<script>
function openStudent(s){
  for (const [k, id] of [['id','sd-id'],['uid','sd-uid'],['name','sd-name'],['student_code','sd-code'],['major','sd-major'],['year','sd-year'],['chat_id','sd-chat']])
    document.getElementById(id).value = s[k] ?? '';
  document.getElementById('student-dlg').showModal();
}
</script>{% endblock %}""",

"holidays.html": """{% extends 'base.html' %}{% block title %}{{ _('Holidays') }}{% endblock %}{% block body %}
<div class="page-h"><div><h1>{{ _('Holidays') }}</h1><p>{{ _('Holidays never count as absent, even if some students scan a card.') }}</p></div></div>
<div class="layout">
<div class="panel">
<div class="panel-h"><h2>{{ _('Upcoming') }}</h2><span class="badge num">{{ upcoming|length }}</span></div>
{% if upcoming %}<ul class="daylist">{% for h in upcoming %}<li><div><b>{{ h.name }}</b><small>{{ h.label }}</small></div>
<form method="post" action="{{ url_for('delete_holiday', day=h.day) }}" data-confirm-title="{{ _('Remove holiday {d}?', d=h.day) }}" data-confirm="{{ h.name }}" data-confirm-button="{{ _('Remove') }}"><button class="icon-act del" title="{{ _('Delete') }}" aria-label="{{ _('Delete') }} {{ h.day }}"><svg viewBox="0 0 24 24"><path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/></svg></button></form></li>{% endfor %}</ul>
{% else %}<p class="empty-state">{{ _('No holidays added yet.') }}</p>{% endif %}
{% if past %}<div class="panel-h" style="border-top:1px solid var(--line-2)"><h2>{{ _('Past') }}</h2></div>
<ul class="daylist">{% for h in past %}<li><div><b>{{ h.name }}</b><small>{{ h.label }}</small></div>
<form method="post" action="{{ url_for('delete_holiday', day=h.day) }}" data-confirm-title="{{ _('Remove holiday {d}?', d=h.day) }}" data-confirm="{{ h.name }}" data-confirm-button="{{ _('Remove') }}"><button class="icon-act del" title="{{ _('Delete') }}" aria-label="{{ _('Delete') }} {{ h.day }}"><svg viewBox="0 0 24 24"><path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/></svg></button></form></li>{% endfor %}</ul>{% endif %}
</div>
<div class="panel"><div class="panel-h"><h2>{{ _('Add holiday') }}</h2></div><div class="panel-b">
<form method="post" action="{{ url_for('add_holiday') }}">
<div class="field"><label for="hn">{{ _('Holiday name') }}</label><input id="hn" name="name" required maxlength="80" placeholder="Khmer New Year"></div>
<div class="field"><label for="hf">{{ _('First day') }}</label><input id="hf" type="date" name="first" required></div>
<div class="field"><label for="hl">{{ _('Last day') }}</label><input id="hl" type="date" name="last"><div class="hint">{{ _('Leave empty for a single day') }}</div></div>
<button style="width:100%">{{ _('Add holiday') }}</button></form></div></div>
</div>{% endblock %}""",

"history.html": """{% extends 'base.html' %}{% block title %}{{ _('History') }}{% endblock %}{% block body %}
{% include 'hero.html' %}
<div style="margin-bottom:22px">{% include 'trend.html' %}</div>
{% include 'classes.html' %}{% endblock %}""",

"export.html": """{% extends 'base.html' %}{% block title %}{{ _('Export') }}{% endblock %}{% block body %}
<div class="page-h"><div><h1>{{ _('Export to Excel') }}</h1></div></div>
<div class="panel" style="margin-bottom:22px"><div class="panel-h"><h2>{{ _('Monthly report') }}</h2></div><div class="panel-b">
<form class="row" method="get" action="{{ url_for('export_monthly') }}">
<div><label for="month">{{ _('Month') }}</label><input id="month" type="month" name="month" value="{{ month }}" required></div>
<button><svg aria-hidden="true" viewBox="0 0 24 24" style="width:17px;height:17px;stroke:#fff;fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round"><path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6M9 13l3 3 3-3M12 16V10"/></svg>{{ _('Download Excel report') }}</button></form>
<p class="mute" style="margin:16px 0 0">{{ _("One Excel file: a summary sheet with each student's class days, on time, late, absent, attendance rate and average arrival, and a daily grid sheet.") }}</p>
</div></div>
<div class="panel"><div class="panel-h"><h2>{{ _('Daily records (CSV)') }}</h2></div><div class="panel-b">
<form class="row" method="get" action="{{ url_for('export_csv') }}">
<div><label for="start">{{ _('From') }}</label><input id="start" type="date" name="start" value="{{ start }}" required></div>
<div><label for="end">{{ _('To') }}</label><input id="end" type="date" name="end" value="{{ end }}" required></div>
<button>{{ _('Download CSV') }}</button></form>
<p class="mute" style="margin:16px 0 0">{{ _('One row per student per day, including absences. The file opens directly in Excel with Khmer names shown correctly.') }}</p>
</div></div>{% endblock %}""",

"settings.html": """{% extends 'base.html' %}{% block title %}{{ _('Settings') }}{% endblock %}{% block body %}
<div class="page-h"><div><h1>{{ _('Settings') }}</h1></div></div>
<div class="cols">
<div class="stack-gap">
<div class="panel"><div class="panel-h"><h2>{{ _('University and rules') }}</h2></div><div class="panel-b">
<form method="post" action="{{ url_for('save_general') }}">
<div class="field"><label for="school_name">{{ _('University name') }}</label><input id="school_name" name="school_name" required value="{{ cfg.school_name }}"></div>
<div class="fgrid" style="margin-bottom:14px">
<div><label for="late_after">{{ _('Late after') }}</label><input id="late_after" name="late_after" required pattern="[0-2]?[0-9]:[0-5][0-9]" value="{{ cfg.late_after }}"><div class="hint">{{ _('24-hour time, e.g. 07:30') }}</div></div>
<div><label for="timezone">{{ _('Time zone') }}</label><input id="timezone" name="timezone" required value="{{ cfg.timezone }}"><div class="hint">{{ _('e.g. Asia/Phnom_Penh') }}</div></div>
<div><label for="co">{{ _('Earliest check-out') }}</label><input id="co" type="number" min="0" max="1440" name="checkout_after_minutes" value="{{ cfg.checkout_after_minutes }}"><div class="hint">{{ _('Minutes after arriving') }}</div></div>
<div><label for="cd">{{ _('Ignore repeat taps') }}</label><input id="cd" type="number" min="0" max="3600" name="scan_cooldown_seconds" value="{{ cfg.scan_cooldown_seconds }}"><div class="hint">{{ _('Seconds') }}</div></div>
</div>
<button>{{ _('Save') }}</button></form></div></div>

<div class="panel"><div class="panel-h"><h2>Telegram</h2></div><div class="panel-b">
<form method="post" action="{{ url_for('save_telegram') }}">
<div class="field"><label for="tok">Bot token</label><input id="tok" type="password" name="telegram_bot_token" autocomplete="off"
 placeholder="{{ _('Saved, ends in {x}. Leave empty to keep it.', x=cfg.telegram_bot_token[-4:]) if cfg.telegram_bot_token else _('From @BotFather, e.g. 123456789:AAH…') }}">
{% if cfg.telegram_bot_token %}<label class="hint" style="display:flex;gap:6px;align-items:center;font-weight:400"><input type="checkbox" name="clear_token" value="1"> {{ _('Remove the saved token') }}</label>{% endif %}</div>
<div class="field"><label for="chat">{{ _('Lecturer or department group chat ID') }}</label><input id="chat" name="telegram_chat_id" value="{{ cfg.telegram_chat_id }}" placeholder="-1001234567890"></div>
<div class="row"><button>{{ _('Save') }}</button></div></form>
<form method="post" action="{{ url_for('test_telegram') }}" style="margin-top:10px"><button class="ghost">{{ _('Send test message') }}</button></form>
<div class="sub-sec">
<h3>{{ _('Daily summary') }}</h3>
<form method="post" action="{{ url_for('save_summary') }}">
<label class="check"><input type="checkbox" name="summary_enabled" value="1"{{ ' checked' if cfg.summary_enabled == '1' }}> {{ _('Send a daily attendance summary to the lecturer group') }}</label>
<div class="row" style="margin-top:12px"><div><label for="st">{{ _('Send at') }}</label><input id="st" type="time" name="summary_time" value="{{ cfg.summary_time }}" required style="width:auto"></div><button>{{ _('Save') }}</button></div>
<p class="hint">{{ _('Sent once a day after this time, with absent and late students per major and year.') }}
{{ _('Last sent: {d}', d=cfg.summary_sent_day) if cfg.summary_sent_day else _('Not sent yet') }}</p>
</form>
<form method="post" action="{{ url_for('summary_now') }}" style="margin-top:8px"><button class="ghost">{{ _('Send summary now') }}</button></form>
</div>
</div></div>
</div>

<div class="stack-gap">
<div class="panel"><div class="panel-h"><h2>{{ _('Device key') }}</h2></div><div class="panel-b">
<p class="mute" style="margin:0 0 12px">{{ _('Readers use this key to send scans. Copy it into {a} in the ESP32 sketch, or pass it to {b} for the Arduino UNO.', a='<span class="mono">API_KEY</span>', b='<span class="mono">bridge.py --key</span>')|safe }}</p>
<form method="post" action="{{ url_for('save_device_key') }}" data-confirm-title="{{ _('Save the new device key?') }}" data-confirm="{{ _('Readers using the old key stop working until you put the new key in the ESP32 sketch and the UNO bridge.') }}" data-confirm-button="{{ _('Save key') }}">
<div class="field"><input id="apikey" name="device_api_key" class="key" required minlength="8" value="{{ cfg.device_api_key }}" aria-label="{{ _('Device key') }}"></div>
<div class="row">
<button type="button" class="ghost" onclick="navigator.clipboard&&navigator.clipboard.writeText(document.getElementById('apikey').value);this.textContent=T['Copied']">{{ _('Copy') }}</button>
<button type="button" class="ghost" onclick="document.getElementById('apikey').value=Array.from(crypto.getRandomValues(new Uint8Array(18)),b=>'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789'[b%56]).join('')">{{ _('New key') }}</button>
<button>{{ _('Save') }}</button></div></form></div></div>

<div class="panel" id="admins"><div class="panel-h"><h2>{{ _('Admins') }}</h2></div>
<table><tbody>{% for a in admins %}<tr><td>{{ a.username }}{% if a.id == g.admin.id %} <span class="mute">{{ _('(you)') }}</span>{% endif %}</td><td class="mute">{{ _('Since {d}', d=a.created_at[:10]) }}</td>
<td>{% if a.id != g.admin.id %}<div class="actions"><form method="post" action="{{ url_for('delete_admin', aid=a.id) }}" data-confirm-title="{{ _('Remove admin {u}?', u=a.username) }}" data-confirm="{{ _('They will no longer be able to log in.') }}" data-confirm-button="{{ _('Remove') }}"><button class="link-danger">{{ _('Remove') }}</button></form></div>{% endif %}</td></tr>{% endfor %}</tbody></table>
<div class="panel-b" style="border-top:1px solid var(--line-2)">
<form method="post" action="{{ url_for('add_admin') }}">
<label>{{ _('Add an admin') }}</label>
<div class="row"><div class="grow"><input name="username" placeholder="{{ _('Username') }}" required autocomplete="off" aria-label="{{ _('Add an admin') }}: {{ _('Username') }}"></div>
<div class="grow"><input type="password" name="password" placeholder="{{ _('Password, 8+ characters') }}" required minlength="8" autocomplete="new-password" aria-label="{{ _('Add an admin') }}: {{ _('Password') }}"></div>
<button>{{ _('Add') }}</button></div></form>
<form method="post" action="{{ url_for('change_password') }}" style="margin-top:18px">
<label>{{ _('Change your password') }}</label>
<div class="row"><div class="grow"><input type="password" name="current" placeholder="{{ _('Current password') }}" required autocomplete="current-password" aria-label="{{ _('Current password') }}"></div>
<div class="grow"><input type="password" name="new" placeholder="{{ _('New password') }}" required minlength="8" autocomplete="new-password" aria-label="{{ _('New password') }}"></div>
<button>{{ _('Change') }}</button></div></form>
</div></div>

{% if not on_vercel %}<div class="panel"><div class="panel-h"><h2>{{ _('Arduino UNO on this computer') }}</h2></div><div class="panel-b">
<form method="post" action="{{ url_for('save_serial') }}">
<div class="fgrid" style="margin-bottom:14px">
<div><label for="sp">{{ _('Serial port') }}</label><input id="sp" name="serial_port" value="{{ cfg.serial_port }}" placeholder="COM3"><div class="hint">{{ _('Leave empty if no UNO is plugged in') }}</div></div>
<div><label for="sb">Baud</label><input id="sb" type="number" name="serial_baud" value="{{ cfg.serial_baud }}"></div>
</div>
<button>{{ _('Save') }}</button><p class="hint">{{ _('Restart python app.py after changing this.') }}</p></form></div></div>{% endif %}
</div></div>{% endblock %}""",
}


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
app.jinja_loader = DictLoader(TEMPLATES)
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SECURE=ON_VERCEL)

try:
    ensure_db()
except Exception as e:  # e.g. database unreachable; retried on first request
    print(f"[db] init failed: {e}")

# Anyone can VIEW today's attendance and history. Everything that changes data,
# shows card UIDs / settings, or exports files needs an admin login.
PUBLIC_ENDPOINTS = {"login", "logout", "setup", "api_scan", "api_ping", "static", "set_lang", "api_daily_summary",
                    "today", "history", "api_scans"}


app.jinja_env.globals["_"] = _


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
            "SELECT sc.uid, sc.ts, sc.result, sc.source, st.name FROM scans sc "
            "LEFT JOIN students st ON st.uid = sc.uid WHERE sc.ts LIKE ? "
            "ORDER BY sc.ts DESC, sc.id DESC LIMIT 30", (day + "%",)).fetchall()
    admin = g.admin is not None
    return jsonify([{"uid": r["uid"] if admin else None, "time": r["ts"][11:19], "result": r["result"],
                     "source": r["source"], "name": r["name"], "registered": r["name"] is not None}
                    for r in rows])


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
        r = telegram_post(token, chat_id,
                          f"🔔 <b>Test message</b> — {html.escape(cfg['school_name'])}\n"
                          f"Attendance bot is working! 🕒 {cfg.now():%Y-%m-%d %H:%M:%S}")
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
    lines = [f"📊 <b>Daily attendance</b> — {e(cfg['school_name'])}",
             f"🗓 {d:%A}, {d.day} {d:%B %Y}",
             f"✅ Arrived {len(arrived)}/{len(rows)} · 🟢 On time {len(arrived) - len(late)} · "
             f"⚠️ Late {len(late)} · ❌ Absent {len(absent)}", ""]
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
        ok = "" if (g_abs or g_late) else " ✓"
        lines.append(f"🎓 <b>{e(label)}</b> — {len(rs) - len(g_abs)}/{len(rs)}{ok}")
        if g_abs:
            lines.append(f"   ❌ Absent: {names(g_abs)}")
        if g_late:
            lines.append(f"   ⚠️ Late: {names(g_late, True)}")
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
