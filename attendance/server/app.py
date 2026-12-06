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

import atexit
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
    created_at    TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'admin',   -- 'admin' or 'lecturer'
    full_name     TEXT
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
    left_early TEXT,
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
CREATE TABLE IF NOT EXISTS departments (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    chat_id    TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS majors (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL UNIQUE,
    department_id INTEGER REFERENCES departments(id) ON DELETE SET NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subjects (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    code             TEXT NOT NULL UNIQUE,
    name             TEXT NOT NULL,
    lecturer         TEXT,
    lecturer_chat_id TEXT,
    major            TEXT,     -- old single-major field (kept for old databases)
    year             INTEGER,
    department_id    INTEGER,  -- whole department takes it ...
    majors           TEXT,     -- ... or these majors, 'A|B|C' (both empty = everyone)
    lecturer_id      INTEGER,  -- lecturer account (admins.id, role 'lecturer')
    created_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS timetable (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    weekday    INTEGER NOT NULL,
    start_time TEXT NOT NULL,
    end_time   TEXT NOT NULL,
    room       TEXT NOT NULL,
    active     INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    on_day     TEXT            -- set = a one-off (make-up) class on that date only
);
CREATE INDEX IF NOT EXISTS idx_timetable_room ON timetable(room, weekday);
CREATE TABLE IF NOT EXISTS class_attendance (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    timetable_id INTEGER NOT NULL REFERENCES timetable(id) ON DELETE CASCADE,
    student_id   INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    day          TEXT NOT NULL,
    time         TEXT,
    status       TEXT NOT NULL,   -- Present / Late / Absent / Excused
    note         TEXT,
    marked_by    TEXT,            -- who changed it by hand
    UNIQUE(timetable_id, student_id, day)
);
CREATE INDEX IF NOT EXISTS idx_class_att_day ON class_attendance(day);
CREATE INDEX IF NOT EXISTS idx_class_att_student ON class_attendance(student_id);
CREATE TABLE IF NOT EXISTS class_cancel (
    timetable_id INTEGER NOT NULL REFERENCES timetable(id) ON DELETE CASCADE,
    day          TEXT NOT NULL,
    reason       TEXT,
    PRIMARY KEY (timetable_id, day)
);
CREATE TABLE IF NOT EXISTS leaves (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    first_day  TEXT NOT NULL,
    last_day   TEXT NOT NULL,
    reason     TEXT,
    created_by TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_leaves_student ON leaves(student_id, first_day);
CREATE TABLE IF NOT EXISTS subject_students (
    subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    mode       TEXT NOT NULL,   -- 'add' (repeater / elective) or 'remove' (exempt)
    PRIMARY KEY (subject_id, student_id)
);
CREATE TABLE IF NOT EXISTS terms (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    start_day  TEXT NOT NULL,
    end_day    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS student_photos (
    student_id INTEGER PRIMARY KEY REFERENCES students(id) ON DELETE CASCADE,
    data       TEXT NOT NULL,   -- base64 JPEG, 320x320
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS class_closed (
    timetable_id INTEGER NOT NULL REFERENCES timetable(id) ON DELETE CASCADE,
    day          TEXT NOT NULL,
    closed_at    TEXT NOT NULL,
    PRIMARY KEY (timetable_id, day)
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


_pool = None
_pool_lock = threading.Lock()


def pg_pool():
    """A small pool of open Postgres connections, reused across requests.

    Opening a connection to Neon (TCP + TLS + login, often across the internet)
    costs ~0.3-1 s; a page used to open 3-6 of them. Reusing open connections
    makes that almost free. Stale connections (Neon sleeps after idle) are
    checked and replaced automatically. Returns None if psycopg_pool is missing."""
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                try:
                    from psycopg_pool import ConnectionPool
                except ImportError:
                    return None
                _pool = ConnectionPool(
                    DATABASE_URL, min_size=1, max_size=int(os.environ.get("DB_POOL_MAX") or 8),
                    # prepare_threshold=None: safe with Neon's pooled (PgBouncer) endpoint
                    kwargs={"row_factory": dict_row, "prepare_threshold": None, "connect_timeout": 10},
                    check=ConnectionPool.check_connection,   # replace connections Neon has closed
                    max_idle=240, timeout=20, name="attendance", open=True)
    return _pool


def _close_pool():
    if _pool is not None:
        try:
            _pool.close(timeout=1)
        except Exception:
            pass


atexit.register(_close_pool)


@contextmanager
def db():
    pool = None
    if USE_PG:
        pool = pg_pool()
        raw = pool.getconn() if pool else psycopg.connect(
            DATABASE_URL, row_factory=dict_row, prepare_threshold=None, connect_timeout=10)
    else:
        raw = sqlite3.connect(DB_PATH, timeout=10)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys = ON")
    try:
        yield Conn(raw)
        raw.commit()
    except Exception:
        try:
            raw.rollback()
        except Exception:
            pass   # broken connection: the pool throws it away
        raise
    finally:
        if pool:
            pool.putconn(raw)
        else:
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
    "notify_group_scans": "1",   # 1 = the lecturer group also gets every gate check-in / check-out
    # class (per-session) attendance with a reader in each classroom
    "class_open_before": "15",   # minutes before the start a tap already counts
    "class_late_minutes": "10",  # minutes after the start a tap is still on time
    "class_min_percent": "80",   # warn the student below this attendance rate
    "term_start": "",            # count class attendance from this day (empty = all) - when no terms are set up
    "final_year": "4",           # "promote students" stops here
}
GENERATED = {  # created once with random values
    "secret_key": lambda: secrets.token_hex(32),
    "device_api_key": lambda: secrets.token_urlsafe(18),
    "telegram_webhook_secret": lambda: secrets.token_urlsafe(24),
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


def table_columns(conn, table):
    if USE_PG:
        return {r["column_name"] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = ?", (table,)).fetchall()}
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def migrate_students(conn):
    """Older databases had class_name / parent_chat_id. Add the university columns
    (major, year, chat_id) and copy the old values over once. Scans get a `room`
    column (empty = gate reader, else the classroom the reader is in)."""
    scan_cols = table_columns(conn, "scans")
    if scan_cols and "room" not in scan_cols:
        conn.execute("ALTER TABLE scans ADD COLUMN room TEXT")
    subj_cols = table_columns(conn, "subjects")
    if subj_cols and "majors" not in subj_cols:
        conn.execute("ALTER TABLE subjects ADD COLUMN department_id INTEGER")
        conn.execute("ALTER TABLE subjects ADD COLUMN majors TEXT")
        conn.execute("UPDATE subjects SET majors = major WHERE major IS NOT NULL AND major != ''")
    for table, col, typ in (("subjects", "lecturer_id", "INTEGER"), ("timetable", "on_day", "TEXT"),
                            ("class_attendance", "note", "TEXT"), ("class_attendance", "marked_by", "TEXT"),
                            ("attendance", "left_early", "TEXT"),
                            ("admins", "role", "TEXT NOT NULL DEFAULT 'admin'"), ("admins", "full_name", "TEXT")):
        cols = table_columns(conn, table)
        if cols and col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    cols = table_columns(conn, "students")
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
            if table_columns(conn, "majors"):
                sync_majors(conn)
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
    "{a} of {b} in": "មក {a}/{b}", "Student": "និស្សិត", "Time in": "ម៉ោងចូល", "Time out": "ម៉ោងចេញ", "Left early": "ចេញមុនម៉ោង",
    "Classes until {t}": "មានថ្នាក់រហូតដល់ {t}",
    "Status": "ស្ថានភាព", "Recent scans": "ការស្កេនថ្មីៗ", "Live": "ផ្ទាល់", "Offline": "ដាច់ការតភ្ជាប់",
    "Loading…": "កំពុងផ្ទុក…", "Try a card": "សាកល្បងកាត",
    "Card UID, without a reader": "លេខ UID កាត (មិនចាំបាច់ម៉ាស៊ីនអាន)", "Scan": "ស្កេន",
    "Reader would show:": "អេក្រង់ម៉ាស៊ីននឹងបង្ហាញ៖",
    "Students get their own messages. The lecturer group gets unknown cards and the summaries.":
        "និស្សិតទទួលបានសាររបស់ខ្លួន។ ក្រុមសាស្ត្រាចារ្យទទួលបានតែកាតមិនស្គាល់ និងសេចក្ដីសង្ខេប។",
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
    "24-hour time, e.g. 07:30": "ម៉ោង ២៤ ឧ. 07:30",
    "Only on days without classes. With classes: first class start + late minutes": "សម្រាប់តែថ្ងៃគ្មានថ្នាក់។ ថ្ងៃមានថ្នាក់៖ ម៉ោងចាប់ផ្តើមថ្នាក់ដំបូង + នាទីយឺត", "Time zone": "តំបន់ម៉ោង", "e.g. Asia/Phnom_Penh": "ឧ. Asia/Phnom_Penh",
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
# class attendance
KM.update({
    "A class that repeats every week.": "ថ្នាក់ដែលមានរៀងរាល់សប្ដាហ៍។",
    "A tap counts from {b} min before the start; on time until {l} min after the start. Change this in Settings.":
        "ស្កេនបានចាប់ពី {b} នាទីមុនម៉ោងចូល ហើយទាន់ម៉ោងរហូតដល់ {l} នាទីក្រោយម៉ោងចូល។ អាចប្ដូរនៅក្នុងការកំណត់។",
    "Add class": "បន្ថែមម៉ោងរៀន",
    "Add subject": "បន្ថែមមុខវិជ្ជា",
    "Add subjects and weekly classes, and put a reader in each room.": "បន្ថែមមុខវិជ្ជា និងម៉ោងរៀនប្រចាំសប្ដាហ៍ ហើយដាក់ម៉ាស៊ីនអានកាតនៅបន្ទប់នីមួយៗ។",
    "Below minimum": "ទាបជាងកម្រិត",
    "Below {p}%": "ក្រោម {p}%",
    "Came": "បានមក",
    "Choose a subject, a day and a room.": "សូមជ្រើសរើសមុខវិជ្ជា ថ្ងៃ និងបន្ទប់។",
    "Class attendance": "វត្តមានក្នុងថ្នាក់",
    "Class attendance (CSV)": "វត្តមានក្នុងថ្នាក់ (CSV)",
    "Class attendance settings saved.": "បានរក្សាទុកការកំណត់វត្តមានក្នុងថ្នាក់។",
    "Class group": "ក្រុមថ្នាក់",
    "Class removed from the timetable.": "បានដកម៉ោងរៀនចេញពីកាលវិភាគ។",
    "Class saved.": "បានរក្សាទុកម៉ោងរៀន។",
    "Classes": "ថ្នាក់រៀន",
    "Classes this term": "ថ្នាក់រៀនឆមាសនេះ",
    "Classroom readers": "ម៉ាស៊ីនអានកាតក្នុងថ្នាក់",
    "Counted after {n} classes in a subject. Students with a Telegram chat ID get a warning when they drop below.":
        "គិតបន្ទាប់ពីរៀនបាន {n} ដងក្នុងមុខវិជ្ជាមួយ។ និស្សិតដែលមាន Telegram chat ID នឹងទទួលបានការព្រមាន ពេលធ្លាក់ក្រោមកម្រិត។",
    "Delete {c}?": "លុប {c}?",
    "Edit class": "កែម៉ោងរៀន",
    "Edit subject": "កែមុខវិជ្ជា",
    "Empty = all majors": "ទុកទទេ = គ្រប់ជំនាញ",
    "End": "ម៉ោងចេញ",
    "Every student is above the minimum.": "និស្សិតទាំងអស់លើសកម្រិតអប្បបរមា។",
    "Finished": "បានបញ្ចប់",
    "First add a subject, then add the days and times it is taught.": "បន្ថែមមុខវិជ្ជាជាមុនសិន បន្ទាប់មកបន្ថែមថ្ងៃ និងម៉ោងបង្រៀន។",
    "Gate": "ច្រកចូល",
    "Gets one summary after each class. Empty = the main group.": "ទទួលបានសេចក្ដីសង្ខេបមួយ ក្រោយថ្នាក់នីមួយៗ។ ទុកទទេ = ក្រុមធំ។",
    "Late after (minutes after start)": "យឺតក្រោយ (នាទីក្រោយម៉ោងចូល)",
    "Late after start + {m} min": "យឺតក្រោយម៉ោងចូល + {m} នាទី",
    "Lecturer": "សាស្ត្រាចារ្យ",
    "Lecturer's Telegram chat ID": "Telegram chat ID របស់សាស្ត្រាចារ្យ",
    "Minimum": "អប្បបរមា",
    "Minimum attendance (%)": "វត្តមានអប្បបរមា (%)",
    "Minutes and percent must be whole numbers.": "នាទី និងភាគរយ ត្រូវតែជាលេខគត់។",
    "No class attendance yet.": "មិនទាន់មានវត្តមានក្នុងថ្នាក់នៅឡើយ។",
    "No classes on this day.": "គ្មានថ្នាក់រៀននៅថ្ងៃនេះទេ។",
    "No classes yet": "មិនទាន់មានម៉ោងរៀន",
    "No students in this class group yet.": "មិនទាន់មាននិស្សិតក្នុងក្រុមថ្នាក់នេះទេ។",
    "No subjects yet.": "មិនទាន់មានមុខវិជ្ជា។",
    "No timetable yet": "មិនទាន់មានកាលវិភាគ",
    "Not yet": "មិនទាន់មក",
    "One row per student per class: subject, room, tap time and on time / late / absent.":
        "មួយជួរសម្រាប់និស្សិតម្នាក់ក្នុងថ្នាក់មួយ៖ មុខវិជ្ជា បន្ទប់ ម៉ោងស្កេន និងទាន់ម៉ោង / យឺត / អវត្តមាន។",
    "Past attendance for this class is kept.": "វត្តមានចាស់របស់ថ្នាក់នេះនៅតែរក្សាទុក។",
    "Put one ESP32 reader in each room and set its ROOM to the same name as here, e.g. R201. A reader with no room is the gate reader.":
        "ដាក់ម៉ាស៊ីន ESP32 មួយនៅបន្ទប់នីមួយៗ ហើយកំណត់ ROOM ដូចឈ្មោះនៅទីនេះ ឧ. R201។ ម៉ាស៊ីនដែលគ្មាន ROOM គឺជាម៉ាស៊ីននៅច្រកចូល។",
    "Rates count from this day. Set it each new term.": "អត្រាគិតចាប់ពីថ្ងៃនេះ។ កំណត់ឡើងវិញរាល់ឆមាសថ្មី។",
    "Remove {c} on {d}?": "ដក {c} {d}?",
    "Room": "បន្ទប់",
    "Room {r} already has {c} at that time.": "បន្ទប់ {r} មាន {c} នៅម៉ោងនោះរួចហើយ។",
    "Rooms": "បន្ទប់",
    "Sessions": "ម៉ោងរៀន",
    "Set up timetable": "រៀបចំកាលវិភាគ",
    "Start": "ម៉ោងចូល",
    "Start and end must be HH:MM, and the end after the start.": "ម៉ោងចូល និងចេញត្រូវជា HH:MM ហើយម៉ោងចេញក្រោយម៉ោងចូល។",
    "Subject": "មុខវិជ្ជា",
    "Subject code": "លេខកូដមុខវិជ្ជា",
    "Subject code and name are required.": "ត្រូវការលេខកូដ និងឈ្មោះមុខវិជ្ជា។",
    "Subject code {c} already exists.": "លេខកូដមុខវិជ្ជា {c} មានរួចហើយ។",
    "Subject deleted.": "បានលុបមុខវិជ្ជា។",
    "Subject name": "ឈ្មោះមុខវិជ្ជា",
    "Subject saved.": "បានរក្សាទុកមុខវិជ្ជា។",
    "Subjects": "មុខវិជ្ជា",
    "Tap opens (minutes before start)": "ចាប់ផ្ដើមស្កេន (នាទីមុនម៉ោងចូល)",
    "Tap time": "ម៉ោងស្កេន",
    "Term starts": "ចាប់ផ្ដើមឆមាស",
    "The gate check-in above still works on its own. Classroom readers send their room name.":
        "ការស្កេននៅច្រកចូលនៅតែដំណើរការដដែល។ ម៉ាស៊ីនក្នុងថ្នាក់ផ្ញើឈ្មោះបន្ទប់របស់វា។",
    "This also deletes its classes and all their attendance records. This can't be undone.":
        "វានឹងលុបម៉ោងរៀន និងវត្តមានទាំងអស់របស់វាផងដែរ។ មិនអាចត្រឡប់វិញបានទេ។",
    "Time": "ម៉ោង",
    "Timetable": "កាលវិភាគ",
    "Weekly classes": "ម៉ោងរៀនប្រចាំសប្ដាហ៍",
    "Which class group takes it, and who teaches it.": "ក្រុមថ្នាក់ណារៀន និងអ្នកណាបង្រៀន។",
    "become absent when the class ends": "នឹងក្លាយជាអវត្តមាន ពេលថ្នាក់បញ្ចប់",
    "counted when a class ends": "គិតពេលថ្នាក់បញ្ចប់",
    "taps before the late time": "ស្កេនមុនម៉ោងយឺត",
    "{a} of {h} classes": "{a} ក្នុងចំណោម {h} ដង",
    "{n} live now": "{n} កំពុងរៀន",
    "{s} subjects · {n} classes a week": "{s} មុខវិជ្ជា · {n} ម៉ោងក្នុងមួយសប្ដាហ៍",
    "A student only needs a major; the department follows from it. A subject can be for a whole department or for chosen majors (Timetable).":
        "និស្សិតត្រូវការតែជំនាញ ហើយដេប៉ាតឺម៉ង់កំណត់តាមជំនាញ។ មុខវិជ្ជាអាចសម្រាប់ដេប៉ាតឺម៉ង់ទាំងមូល ឬជំនាញដែលបានជ្រើស (កាលវិភាគ)។",
    "Add department": "បន្ថែមដេប៉ាតឺម៉ង់",
    "Add one": "បន្ថែមមួយ",
    "Add one, e.g. IT, and tick its majors.": "បន្ថែមមួយ ឧ. IT ហើយធីកជំនាញរបស់វា។",
    "All of {d}": "{d} ទាំងអស់",
    "All students": "និស្សិតទាំងអស់",
    "Choose a department.": "សូមជ្រើសរើសដេប៉ាតឺម៉ង់។",
    "Choose at least one major.": "សូមជ្រើសរើសជំនាញយ៉ាងហោចណាស់មួយ។",
    "Chosen majors": "ជំនាញដែលបានជ្រើស",
    "Delete {d}?": "លុប {d}?",
    "Department Telegram chat ID": "Telegram chat ID របស់ដេប៉ាតឺម៉ង់",
    "Department deleted. Its majors and students are kept.": "បានលុបដេប៉ាតឺម៉ង់។ ជំនាញ និងនិស្សិតនៅតែរក្សាទុក។",
    "Department name": "ឈ្មោះដេប៉ាតឺម៉ង់",
    "Department name is required.": "ត្រូវការឈ្មោះដេប៉ាតឺម៉ង់។",
    "Department saved.": "បានរក្សាទុកដេប៉ាតឺម៉ង់។",
    "Department {d} already exists.": "ដេប៉ាតឺម៉ង់ {d} មានរួចហើយ។",
    "Departments": "ដេប៉ាតឺម៉ង់",
    "Edit department": "កែដេប៉ាតឺម៉ង់",
    "Every major is in a department.": "គ្រប់ជំនាញស្ថិតក្នុងដេប៉ាតឺម៉ង់។",
    "Everyone": "គ្រប់គ្នា",
    "Gets this department's daily and class summaries.": "ទទួលសេចក្ដីសង្ខេបប្រចាំថ្ងៃ និងប្រចាំថ្នាក់របស់ដេប៉ាតឺម៉ង់នេះ។",
    "Group majors into departments (faculties), e.g. IT: Software Engineering, Network Engineering.":
        "ដាក់ជំនាញជាក្រុមតាមដេប៉ាតឺម៉ង់ (មហាវិទ្យាល័យ) ឧ. IT៖ Software Engineering, Network Engineering។",
    "Its majors and students are kept; they just won't belong to a department.": "ជំនាញ និងនិស្សិតនៅតែរក្សាទុក គ្រាន់តែមិននៅក្នុងដេប៉ាតឺម៉ង់។",
    "Major removed.": "បានដកជំនាញចេញ។",
    "Majors in this department": "ជំនាញក្នុងដេប៉ាតឺម៉ង់នេះ",
    "Majors without a department": "ជំនាញដែលគ្មានដេប៉ាតឺម៉ង់",
    "Name, Telegram chat and its majors.": "ឈ្មោះ Telegram chat និងជំនាញរបស់វា។",
    "New majors, comma separated: Software Engineering, Network Engineering": "ជំនាញថ្មី ដាក់សញ្ញាក្បៀស៖ Software Engineering, Network Engineering",
    "No Telegram chat: summaries go to the main channel": "គ្មាន Telegram chat៖ សេចក្ដីសង្ខេបទៅឆានែលធំ",
    "No departments yet": "មិនទាន់មានដេប៉ាតឺម៉ង់",
    "No departments yet.": "មិនទាន់មានដេប៉ាតឺម៉ង់។",
    "No majors yet. Edit to add some.": "មិនទាន់មានជំនាញ។ ចុចកែដើម្បីបន្ថែម។",
    "No student has this major.": "គ្មាននិស្សិតណារៀនជំនាញនេះទេ។",
    "Other majors, comma separated": "ជំនាញផ្សេងទៀត ដាក់សញ្ញាក្បៀស",
    "Remove {m}?": "ដក {m}?",
    "Who takes it": "អ្នកណារៀន",
    "Whole department": "ដេប៉ាតឺម៉ង់ទាំងមូល",
    "summaries go to this department chat": "សេចក្ដីសង្ខេបទៅ chat របស់ដេប៉ាតឺម៉ង់នេះ",
    "{m} still has students. Change their major first.": "{m} នៅមាននិស្សិត។ សូមប្ដូរជំនាញរបស់ពួកគេជាមុន។",
    "{n} students": "និស្សិត {n} នាក់",
    "1 student": "និស្សិត 1 នាក់",
    "Send every check-in and check-out to this group": "ផ្ញើរាល់ការចូល និងចេញ ទៅក្រុមនេះ",
    "Messages go to the lecturer group, and to students who have a chat ID.":
        "សារត្រូវផ្ញើទៅក្រុមសាស្ត្រាចារ្យ និងទៅនិស្សិតដែលមាន Chat ID។",
    "Off: the group only gets unknown cards and the summaries. Students with a chat ID always get their own messages.":
        "បិទ៖ ក្រុមទទួលបានតែកាតមិនស្គាល់ និងសេចក្ដីសង្ខេប។ និស្សិតដែលមាន chat ID តែងតែទទួលសាររបស់ខ្លួន។",
    "Gets one summary after each class. Empty = the department chat, or the main group.":
        "ទទួលសេចក្ដីសង្ខេបមួយក្រោយថ្នាក់នីមួយៗ។ ទុកទទេ = chat របស់ដេប៉ាតឺម៉ង់ ឬក្រុមធំ។",
    "Monday": "ថ្ងៃច័ន្ទ", "Tuesday": "ថ្ងៃអង្គារ", "Wednesday": "ថ្ងៃពុធ", "Thursday": "ថ្ងៃព្រហស្បតិ៍",
    "Friday": "ថ្ងៃសុក្រ", "Saturday": "ថ្ងៃសៅរ៍", "Sunday": "ថ្ងៃអាទិត្យ",
})

KM.update({
    "Account deleted.": "បានលុបគណនី។",
    "Accounts": "គណនី",
    "Add an account": "បន្ថែមគណនី",
    "Add leave": "បន្ថែមច្បាប់ឈប់",
    "Add lecturer accounts in Settings → Accounts.": "បន្ថែមគណនីសាស្ត្រាចារ្យនៅ ការកំណត់ → គណនី។",
    "Add selected": "បន្ថែមអ្នកដែលបានជ្រើស",
    "Add students": "បន្ថែមនិស្សិត",
    "Add term": "បន្ថែមឆមាស",
    "Add the Telegram bot token first.": "សូមបញ្ចូល Telegram bot token ជាមុនសិន។",
    "Added by hand": "បន្ថែមដោយដៃ",
    "All classes": "ថ្នាក់ទាំងអស់",
    "All classes in these days are excused, including ones already marked absent.": "ថ្នាក់ទាំងអស់ក្នុងថ្ងៃទាំងនេះមានច្បាប់ រួមទាំងថ្នាក់ដែលបានកត់អវត្តមានរួចហើយ។",
    "Attendance rates, warnings and exam eligibility count per term. Outside a term, no absences are counted.":
        "អត្រាវត្តមាន ការព្រមាន និងសិទ្ធិប្រឡង គិតតាមឆមាស។ ក្រៅឆមាស មិនគិតអវត្តមានទេ។",
    "Attendance records are kept.": "កំណត់ត្រាវត្តមាននៅតែរក្សាទុក។",
    "Attendance updated.": "បានកែវត្តមាន។",
    "Back": "ត្រឡប់",
    "Bot commands for students": "ពាក្យបញ្ជា Bot សម្រាប់និស្សិត",
    "Bot connected. Students can now send /me to the bot.": "បានភ្ជាប់ Bot។ និស្សិតអាចផ្ញើ /me ទៅ Bot បានហើយ។",
    "Cancel this class": "លុបចោលថ្នាក់នេះ",
    "Cancel {c} on {d}?": "លុបចោល {c} នៅ {d}?",
    "Cancelled": "បានលុបចោល",
    "Check the faces in the room against this list. Change a status if a card was forgotten, shared or the student has permission.":
        "ពិនិត្យមុខនិស្សិតក្នុងបន្ទប់ជាមួយបញ្ជីនេះ។ ប្ដូរស្ថានភាព បើភ្លេចកាត ខ្ចីកាតគ្នា ឬមានច្បាប់។",
    "Choose a new date, and a start before the end.": "ជ្រើសថ្ងៃថ្មី ហើយម៉ោងចូលមុនម៉ោងចេញ។",
    "Choose the first and last day of the leave.": "ជ្រើសថ្ងៃដំបូង និងថ្ងៃចុងក្រោយនៃច្បាប់។",
    "Class cancelled for {d}. Nobody is marked absent.": "បានលុបចោលថ្នាក់ថ្ងៃ {d}។ គ្មាននរណាត្រូវកត់អវត្តមានទេ។",
    "Class is back on.": "ថ្នាក់ដំណើរការវិញ។",
    "Class moved to {d} {t}, room {r}.": "បានប្ដូរថ្នាក់ទៅ {d} {t} បន្ទប់ {r}។",
    "Connect bot commands": "ភ្ជាប់ពាក្យបញ្ជា Bot",
    "Current": "បច្ចុប្បន្ន",
    "Delete {t}?": "លុប {t}?",
    "Edit term": "កែឆមាស",
    "Eligible": "មានសិទ្ធិប្រឡង",
    "Every student already takes it.": "និស្សិតទាំងអស់រៀនមុខវិជ្ជានេះរួចហើយ។",
    "Every student below the final year moves up one year. This can't be undone automatically.":
        "និស្សិតទាំងអស់ដែលមិនទាន់ឆ្នាំចុងក្រោយ នឹងឡើងមួយឆ្នាំ។ មិនអាចត្រឡប់វិញដោយស្វ័យប្រវត្តិទេ។",
    "Exam eligibility": "សិទ្ធិប្រឡង",
    "Excel: all subjects": "Excel៖ គ្រប់មុខវិជ្ជា",
    "Excel: this subject": "Excel៖ មុខវិជ្ជានេះ",
    "Excused": "មានច្បាប់",
    "Excused classes in these days become absent again.": "ថ្នាក់មានច្បាប់ក្នុងថ្ងៃទាំងនេះ នឹងក្លាយជាអវត្តមានវិញ។",
    "Exempt": "លើកលែង",
    "Final year": "ឆ្នាំចុងក្រោយ",
    "From the class group": "តាមក្រុមថ្នាក់",
    "Full name, e.g. Mr. Dara": "ឈ្មោះពេញ ឧ. លោក ដារា",
    "Give the term a name, a start and an end after the start.": "ដាក់ឈ្មោះឆមាស ថ្ងៃចាប់ផ្ដើម និងថ្ងៃបញ្ចប់។",
    "In class": "ក្នុងថ្នាក់",
    "Late after {t}": "យឺតក្រោយ {t}",
    "Leave and permission": "ច្បាប់ឈប់សម្រាក",
    "Leave empty for a class that repeats every week.": "ទុកទទេសម្រាប់ថ្នាក់ដែលមានរៀងរាល់សប្ដាហ៍។",
    "Leave removed.": "បានលុបច្បាប់។",
    "Leave saved. {n} past absence(s) changed to excused.": "បានរក្សាទុកច្បាប់។ អវត្តមានចាស់ {n} ត្រូវបានប្ដូរជាមានច្បាប់។",
    "Lecturer account": "គណនីសាស្ត្រាចារ្យ",
    "Lecturer accounts can only open their own classes.": "គណនីសាស្ត្រាចារ្យអាចបើកបានតែថ្នាក់របស់ខ្លួន។",
    "Lecturer name": "ឈ្មោះសាស្ត្រាចារ្យ",
    "Lecturer {u} added. Link them to subjects on the Timetable page.": "បានបន្ថែមសាស្ត្រាចារ្យ {u}។ ភ្ជាប់ទៅមុខវិជ្ជានៅទំព័រកាលវិភាគ។",
    "Make-up": "សង",
    "Make-up classes": "ថ្នាក់សង",
    "Move class": "ប្ដូរថ្នាក់",
    "Move every student up one year (Year 1 → Year 2 ...). Do this once, before the first term of the new year.":
        "ដំឡើងនិស្សិតទាំងអស់មួយឆ្នាំ (ឆ្នាំទី១ → ឆ្នាំទី២ ...)។ ធ្វើតែម្ដង មុនឆមាសដំបូងនៃឆ្នាំសិក្សាថ្មី។",
    "Moves only this one class ({d}). The weekly timetable stays the same.": "ប្ដូរតែថ្នាក់មួយនេះ ({d})។ កាលវិភាគប្រចាំសប្ដាហ៍នៅដដែល។",
    "My account": "គណនីរបស់ខ្ញុំ",
    "My classes": "ថ្នាក់របស់ខ្ញុំ",
    "My subjects": "មុខវិជ្ជារបស់ខ្ញុំ",
    "Name": "ឈ្មោះ",
    "New academic year": "ឆ្នាំសិក្សាថ្មី",
    "New date": "ថ្ងៃថ្មី",
    "No class now": "គ្មានថ្នាក់ឥឡូវនេះ",
    "No leave. Classes missed with permission (sick, family, letter) are marked excused and don't count against the minimum.":
        "គ្មានច្បាប់។ ថ្នាក់ដែលខកខានដោយមានច្បាប់ (ឈឺ គ្រួសារ លិខិត) ត្រូវកត់ថាមានច្បាប់ ហើយមិនគិតបញ្ចុះអត្រាទេ។",
    "No students yet.": "មិនទាន់មាននិស្សិត។",
    "No subjects are linked to your account yet. An admin links them on the Timetable page.":
        "មិនទាន់មានមុខវិជ្ជាភ្ជាប់នឹងគណនីរបស់អ្នកទេ។ អ្នកគ្រប់គ្រងភ្ជាប់វានៅទំព័រកាលវិភាគ។",
    "No terms yet. Until you add one, rates count from the \"term starts\" date in Settings.":
        "មិនទាន់មានឆមាស។ មុនពេលបន្ថែម អត្រាគិតពីថ្ងៃ \"ចាប់ផ្ដើមឆមាស\" ក្នុងការកំណត់។",
    "Nobody is marked absent for a cancelled class.": "ថ្នាក់ដែលបានលុបចោល គ្មាននរណាត្រូវកត់អវត្តមានទេ។",
    "None": "គ្មាន",
    "Not eligible": "គ្មានសិទ្ធិប្រឡង",
    "Not taking this subject (exempt / already passed)": "មិនរៀនមុខវិជ្ជានេះ (លើកលែង / ជាប់រួចហើយ)",
    "Not your class": "មិនមែនថ្នាក់របស់អ្នក",
    "Only on this date (make-up class)": "តែថ្ងៃនេះប៉ុណ្ណោះ (ថ្នាក់សង)",
    "Only the lecturer of this subject or an admin can change attendance.": "មានតែសាស្ត្រាចារ្យមុខវិជ្ជានេះ ឬអ្នកគ្រប់គ្រង ទើបអាចកែវត្តមានបាន។",
    "Only used when no terms are set up.": "ប្រើតែពេលមិនទាន់មានឆមាសប៉ុណ្ណោះ។",
    "Photo": "រូបថត",
    "Photo removed.": "បានលុបរូបថត។",
    "Promote": "ដំឡើងឆ្នាំ",
    "Promote all students?": "ដំឡើងឆ្នាំនិស្សិតទាំងអស់?",
    "Promote students to the next year": "ដំឡើងនិស្សិតទៅឆ្នាំបន្ទាប់",
    "Reason": "មូលហេតុ",
    "Remove this leave?": "លុបច្បាប់នេះ?",
    "Repeaters, electives or students from another year who also take this subject.": "និស្សិតរៀនឡើងវិញ មុខវិជ្ជាជ្រើសរើស ឬនិស្សិតឆ្នាំផ្សេងដែលរៀនមុខវិជ្ជានេះដែរ។",
    "Reschedule": "ប្ដូរម៉ោង",
    "Reschedule {c}": "ប្ដូរម៉ោង {c}",
    "Result": "លទ្ធផល",
    "Role": "តួនាទី",
    "Search": "ស្វែងរក",
    "Shown in reports. Empty = the account name.": "បង្ហាញក្នុងរបាយការណ៍។ ទុកទទេ = ឈ្មោះគណនី។",
    "Shown on the displays and the class list, so lecturers can check who tapped.": "បង្ហាញលើអេក្រង់ និងបញ្ជីថ្នាក់ ដើម្បីឲ្យសាស្ត្រាចារ្យពិនិត្យថាអ្នកណាស្កេន។",
    "Students in the final year are not changed (graduating).": "និស្សិតឆ្នាំចុងក្រោយមិនប្ដូរទេ (បញ្ចប់ការសិក្សា)។",
    "Students need {p}% attendance in a subject to sit its final exam. Excused classes don't count.":
        "និស្សិតត្រូវមានវត្តមាន {p}% ក្នុងមុខវិជ្ជា ដើម្បីប្រឡងបញ្ចប់។ ថ្នាក់មានច្បាប់មិនរាប់ទេ។",
    "Students open your bot and send /me to see their own attendance, or /start to get their chat ID. Click once after deploying (needs the public https address).":
        "និស្សិតបើក Bot ហើយផ្ញើ /me ដើម្បីមើលវត្តមានរបស់ខ្លួន ឬ /start ដើម្បីយក chat ID។ ចុចម្ដងក្រោយ deploy (ត្រូវការអាសយដ្ឋាន https)។",
    "Students updated.": "បានកែបញ្ជីនិស្សិត។",
    "Telegram error: {e}": "កំហុស Telegram៖ {e}",
    "Term": "ឆមាស",
    "Term deleted. Attendance records are kept.": "បានលុបឆមាស។ កំណត់ត្រាវត្តមាននៅតែរក្សាទុក។",
    "Term saved.": "បានរក្សាទុកឆមាស។",
    "Terms": "ឆមាស",
    "That photo could not be read. Use a JPG or PNG.": "មិនអាចអានរូបថតនោះបានទេ។ សូមប្រើ JPG ឬ PNG។",
    "These dates overlap with {t}.": "កាលបរិច្ឆេទទាំងនេះជាន់នឹង {t}។",
    "This class is cancelled on this day. Nobody is marked absent.": "ថ្នាក់នេះត្រូវបានលុបចោលនៅថ្ងៃនេះ។ គ្មាននរណាត្រូវកត់អវត្តមានទេ។",
    "This lecturer can log in and manage the class.": "សាស្ត្រាចារ្យនេះអាចចូល និងគ្រប់គ្រងថ្នាក់បាន។",
    "Undo": "មិនធ្វើវិញ",
    "Undo cancel": "បើកថ្នាក់វិញ",
    "You can't mark a class that hasn't happened yet.": "មិនអាចកត់វត្តមានថ្នាក់ដែលមិនទាន់ដល់ម៉ោងបានទេ។",
    "below {p}%": "ក្រោម {p}%",
    "by {u}": "ដោយ {u}",
    "don't count against the 80%": "មិនគិតបញ្ចុះ 80% ទេ",
    "e.g. lecturer at a conference": "ឧ. សាស្ត្រាចារ្យទៅសិក្ខាសាលា",
    "e.g. sick, with a doctor's letter": "ឧ. ឈឺ មានលិខិតពេទ្យ",
    "{n} excused": "មានច្បាប់ {n}",
    "{n} students moved up one year. {m} are in the final year (Year {f}) and were not changed.":
        "និស្សិត {n} នាក់បានឡើងមួយឆ្នាំ។ {m} នាក់នៅឆ្នាំចុងក្រោយ (ឆ្នាំទី{f}) មិនបានប្ដូរទេ។",
    "{n} students take it": "និស្សិត {n} នាក់រៀនមុខវិជ្ជានេះ",
    "{p}% or more": "{p}% ឬច្រើនជាង",
    "Lecturer": "សាស្ត្រាចារ្យ",
    "Full name": "ឈ្មោះពេញ",
    "Room display": "អេក្រង់បន្ទប់",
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


def msg_check_out(cfg, st, day, t, check_in, classes_until=None):
    """`classes_until` ('HH:MM') is set when the student left before their last class ended."""
    e = html.escape
    code = f" ({e(st['student_code'])})" if st["student_code"] else ""
    early = f"\nLeft early: classes until {classes_until}" if classes_until else ""
    return (f"<b>Check-out{' · Left early' if classes_until else ''}</b>\n"
            f"{e(st['name'])}{code}\n"
            f"{e(study_label(st))}\n"
            f"{day} {t[:5]} · arrived {check_in} · {e(cfg['school_name'])}{early}")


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
                    "SELECT ts FROM scans WHERE uid = ? AND result != 'DENY' AND (room IS NULL OR room = '') "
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
                    late = hm > gate_late_after(conn, cfg, st, day)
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
                        # Linked to the timetable: leaving before the student's last class
                        # of the day has ended is saved, but flagged as "Left early".
                        until = last_class_end(conn, st, day)
                        early = until if until and hm < until else None
                        conn.execute("UPDATE attendance SET check_out = ?, left_early = ? WHERE id = ?",
                                     (hms, early, att["id"]))
                        result = "OUT"
                        reply = fmt_reply("OUT", f"Bye {name}", f"OUT {hm} EARLY" if early else f"OUT {hm}")
                        notify = (msg_check_out(cfg, st, day, hms, att["check_in"][:5], early), st["chat_id"],
                                  ("out", st["name"], card_sub(st), hm,
                                   f"Arrived {att['check_in'][:5]}  ·  {english_date(day)}",
                                   "Left early" if early else "Check-out", "Check-out"))
                    else:
                        result = "INFO"
                        reply = fmt_reply("INFO", f"Hi {name}", f"Already IN {att['check_in'][:5]}")

            conn.execute("INSERT INTO scans (uid, ts, result, source) VALUES (?, ?, ?, ?)",
                         (uid, ts.isoformat(timespec="seconds"), result, source))

    if notify:
        text, chat, card = notify
        if at:
            text += "\n<i>Saved offline by the reader, sent later</i>"
        # Scans are short text messages (images only for summaries). The student
        # gets their own check-in/out; the lecturer group only hears about unknown cards.
        # The student gets their own check-in/out. The lecturer group always gets unknown cards,
        # and every check-in/out too when "Send every check-in to the group" is on (Settings).
        # Unknown cards and early leavers always reach the staff group.
        telegram_notify(cfg, text, chat, staff=card[0] == "unknown" or card[5] == "Left early"
                        or cfg.get("notify_group_scans") == "1")
    print(f"[scan] {hms} {source:<8} {uid:<16} -> {reply}" + (" (offline)" if at else ""))
    return reply


# ---------------------------------------------------------------------------
# Class attendance: a reader in each classroom, a weekly timetable
# ---------------------------------------------------------------------------
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def normalize_room(room):
    """' r 201 ' -> 'R201'. Empty, 'gate' or 'GATE' means the gate reader."""
    r = re.sub(r"[^0-9A-Za-z\-_.]", "", (room or "")).upper()[:20]
    return "" if r == "GATE" else r


def hm_minutes(hm):
    h, m = hm[:5].split(":")
    return int(h) * 60 + int(m)


def minutes_hm(n):
    n = max(0, min(n, 24 * 60 - 1))
    return f"{n // 60:02d}:{n % 60:02d}"


def mkey(name):
    return (name or "").strip().casefold()


def subject_majors(subj):
    return [m.strip() for m in (subj["majors"] or "").split("|") if m.strip()]


def dept_map(conn):
    """{major (casefolded): {"id", "name", "chat_id"}} for majors that belong to a department."""
    return {mkey(r["major"]): {"id": r["id"], "name": r["name"], "chat_id": r["chat_id"]}
            for r in conn.execute("SELECT m.name AS major, d.id, d.name, d.chat_id FROM majors m "
                                  "JOIN departments d ON d.id = m.department_id").fetchall()}


def subject_id_of(subj):
    """Timetable rows carry subject_id; subject rows carry id."""
    try:
        return subj["subject_id"]
    except (KeyError, IndexError):
        return subj["id"]


def in_group(subj, st, dmap, ov=None):
    """Does student `st` take subject `subj`? Students added to / removed from the
    subject by hand (repeaters, electives) come first. Otherwise a subject is for a
    whole department, for chosen majors, or (neither set) for everyone; plus a year."""
    mode = (ov or {}).get(subject_id_of(subj), {}).get(st["id"])
    if mode:
        return mode == "add"
    if subj["year"] and subj["year"] != st["year"]:
        return False
    if subj["department_id"]:
        d = dmap.get(mkey(st["major"]))
        return bool(d) and d["id"] == subj["department_id"]
    ms = {mkey(m) for m in subject_majors(subj)}
    return not ms or mkey(st["major"]) in ms


def subject_label(subj, t=None):
    """'All of IT, Year 1' / 'Software Engineering + Network Engineering, Year 2'.
    `t` translates (UI); Telegram uses English."""
    t = t or (lambda text, **kw: text.format(**kw) if kw else text)
    if subj["department_id"] and subj["dept_name"]:
        who = t("All of {d}", d=subj["dept_name"])
    else:
        ms = subject_majors(subj)
        who = " + ".join(ms) if ms else t("All students")
    return f"{who}, {t('Year {n}', n=subj['year'])}" if subj["year"] else who


def subject_chat(c, dmap):
    """Where the class summary goes: lecturer, else the subject's department chat, else None (main group)."""
    chat = (c["lecturer_chat_id"] or "").strip()
    if chat:
        return chat
    if c["department_id"]:
        return (c["dept_chat"] or "").strip() or None
    chats = {(dmap.get(mkey(m)) or {}).get("chat_id") or "" for m in subject_majors(c)}
    return chats.pop().strip() or None if len(chats) == 1 else None


def ensure_major(conn, name):
    name = (name or "").strip()[:80]
    if name and not conn.execute("SELECT 1 FROM majors WHERE LOWER(name) = LOWER(?)", (name,)).fetchone():
        conn.execute("INSERT INTO majors (name, created_at) VALUES (?, ?) ON CONFLICT DO NOTHING",
                     (name, datetime.now(timezone.utc).isoformat(timespec="seconds")))


def sync_majors(conn):
    """Every major typed on a student also exists in the majors list."""
    for r in conn.execute("SELECT DISTINCT major FROM students WHERE major IS NOT NULL AND major != ''").fetchall():
        ensure_major(conn, r["major"])


def group_label(major, year, dmap, t=_):
    """Report heading for a major + year, with its department: 'IT · Software Engineering, Year 2'."""
    major = (major or "").strip()
    yr = t("Year {n}", n=year) if year else ""
    label = ", ".join(x for x in (major, yr) if x) or t("No major set")
    d = dmap.get(mkey(major))
    return f"{d['name']} · {label}" if d else label


def group_key(major, year, dmap):
    d = dmap.get(mkey(major))
    return (d["name"].casefold() if d else "~", mkey(major) or "~", year or 99)


def class_late_after(cfg, start):
    return minutes_hm(hm_minutes(start) + cfg.int("class_late_minutes"))


TT_COLS = ("t.id, t.subject_id, t.weekday, t.start_time, t.end_time, t.room, t.active, t.created_at, t.on_day, "
           "s.code, s.name AS subject, s.lecturer, s.lecturer_chat_id, s.lecturer_id, s.year, s.department_id, "
           "s.majors, d.name AS dept_name, d.chat_id AS dept_chat")
TT_FROM = ("FROM timetable t JOIN subjects s ON s.id = t.subject_id "
           "LEFT JOIN departments d ON d.id = s.department_id ")
TT_SELECT = f"SELECT {TT_COLS} {TT_FROM}"
SUBJ_SELECT = ("SELECT s.*, d.name AS dept_name, d.chat_id AS dept_chat FROM subjects s "
               "LEFT JOIN departments d ON d.id = s.department_id ")
# Sessions on one day: weekly classes on that weekday + one-off (make-up) classes on that date,
# each with its cancellation (if any). Params: (day, weekday, day).
DAY_SQL = (f"SELECT {TT_COLS}, cx.reason AS cancel_reason, cx.day AS cancel_day {TT_FROM}"
           "LEFT JOIN class_cancel cx ON cx.timetable_id = t.id AND cx.day = ? "
           "WHERE t.active = 1 AND ((t.on_day IS NULL AND t.weekday = ?) OR t.on_day = ?) ")


def day_sessions(conn, ds, extra="", params=()):
    return conn.execute(DAY_SQL + extra, (ds, date.fromisoformat(ds).weekday(), ds) + tuple(params)).fetchall()


def subject_overrides(conn):
    """{subject_id: {student_id: 'add' | 'remove'}} - repeaters, electives, exemptions."""
    ov = {}
    for r in conn.execute("SELECT subject_id, student_id, mode FROM subject_students").fetchall():
        ov.setdefault(r["subject_id"], {})[r["student_id"]] = r["mode"]
    return ov


def class_span(conn, st, ds):
    """('HH:MM' first class start, 'HH:MM' last class end) for the student on day `ds`,
    from the timetable (weekly classes, make-up classes, minus cancelled ones).
    (None, None) on a holiday or a day without classes."""
    if conn.execute("SELECT 1 FROM holidays WHERE day = ?", (ds,)).fetchone():
        return None, None
    dmap, ov = dept_map(conn), subject_overrides(conn)
    mine = [c for c in day_sessions(conn, ds) if not c["cancel_day"] and in_group(c, st, dmap, ov)]
    if not mine:
        return None, None
    return min(c["start_time"][:5] for c in mine), max(c["end_time"][:5] for c in mine)


def last_class_end(conn, st, ds):
    """'HH:MM' when the student's last class on day `ds` ends. None on a holiday or
    a day without classes; then check-out follows only checkout_after_minutes."""
    return class_span(conn, st, ds)[1]


def gate_late_after(conn, cfg, st, ds):
    """Linked to the timetable: late = after the student's first class today starts
    + class_late_minutes. On a day without classes, the fixed 'Late after' time."""
    first = class_span(conn, st, ds)[0]
    return class_late_after(cfg, first) if first else cfg.late_after


def leave_on(conn, student_id, ds):
    return conn.execute("SELECT reason FROM leaves WHERE student_id = ? AND first_day <= ? AND last_day >= ?",
                        (student_id, ds, ds)).fetchone()


# ----- terms (semesters) -----
def current_term(conn, cfg, term_id=None):
    """The chosen term, else the one running today, else the latest one that started.
    None when no terms are set up (then the old 'term_start' setting is used)."""
    if term_id:
        t = conn.execute("SELECT * FROM terms WHERE id = ?", (term_id,)).fetchone()
        if t:
            return t
    today_ = cfg.now().date().isoformat()
    t = conn.execute("SELECT * FROM terms WHERE start_day <= ? AND end_day >= ? ORDER BY start_day DESC LIMIT 1",
                     (today_, today_)).fetchone()
    return t or conn.execute("SELECT * FROM terms WHERE start_day <= ? ORDER BY start_day DESC LIMIT 1",
                             (today_,)).fetchone()


def term_window(conn, cfg, term_id=None):
    """(first day, last day) that rates count over."""
    t = current_term(conn, cfg, term_id)
    if t:
        return t["start_day"], t["end_day"]
    return cfg.get("term_start") or "", "9999-12-31"


def in_any_term(conn, ds):
    """Classes are only closed (absences counted) inside a term - if terms exist."""
    if not conn.execute("SELECT 1 FROM terms LIMIT 1").fetchone():
        return True
    return conn.execute("SELECT 1 FROM terms WHERE start_day <= ? AND end_day >= ?", (ds, ds)).fetchone() is not None


RATE_SQL = ("COUNT(CASE WHEN ca.status != 'Excused' THEN 1 END) AS held, "
            "SUM(CASE WHEN ca.status = 'Present' THEN 1 ELSE 0 END) AS present, "
            "SUM(CASE WHEN ca.status = 'Late' THEN 1 ELSE 0 END) AS late, "
            "SUM(CASE WHEN ca.status = 'Absent' THEN 1 ELSE 0 END) AS absent, "
            "SUM(CASE WHEN ca.status = 'Excused' THEN 1 ELSE 0 END) AS excused ")


def rate_row(r):
    held = int(r["held"] or 0)
    att = int(r["present"] or 0) + int(r["late"] or 0)
    return {"held": held, "att": att, "present": int(r["present"] or 0), "late": int(r["late"] or 0),
            "absent": int(r["absent"] or 0), "excused": int(r["excused"] or 0),
            "pct": round(100 * att / held) if held else None}


def subject_rate(conn, cfg, subject_id, student_id):
    """(attended, held) for one student in one subject this term. Excused classes don't count."""
    a, b = term_window(conn, cfg)
    r = conn.execute(f"SELECT {RATE_SQL} FROM class_attendance ca JOIN timetable t ON t.id = ca.timetable_id "
                     "WHERE t.subject_id = ? AND ca.student_id = ? AND ca.day BETWEEN ? AND ?",
                     (subject_id, student_id, a, b)).fetchone()
    x = rate_row(r)
    return x["att"], x["held"]


def process_class_scan(raw_uid, room, source="unknown", at=None):
    """A tap on a classroom reader. Marks the student Present / Late for the
    session that is on in `room` right now. Reply format as process_scan."""
    uid = normalize_uid(raw_uid)
    if not uid:
        return fmt_reply("DENY", "Invalid card", "")
    ensure_db()
    with scan_lock:
        notify = None
        with db() as conn:
            conn.lock("scan:" + uid)
            cfg = load_settings(conn)
            ts = at.astimezone(cfg.tz) if at else cfg.now()
            day, hm, hms = ts.strftime("%Y-%m-%d"), ts.strftime("%H:%M"), ts.strftime("%H:%M:%S")
            st = conn.execute("SELECT * FROM students WHERE uid = ?", (uid,)).fetchone()
            if st is None:
                result, reply = "DENY", fmt_reply("DENY", "Unknown card", uid)
                notify = (msg_unknown(cfg, uid, day, hms) + f"\nRoom {html.escape(room)}", None, True)
            else:
                name = lcd_name(st["name"])
                hol = conn.execute("SELECT name FROM holidays WHERE day = ?", (day,)).fetchone()
                now_min, before = hm_minutes(hm), cfg.int("class_open_before")
                cands = [] if hol else [
                    c for c in day_sessions(conn, day, "AND t.room = ? ORDER BY t.start_time", (room,))
                    if hm_minutes(c["start_time"]) - before <= now_min <= hm_minutes(c["end_time"])]
                live = [c for c in cands if not c["cancel_day"]]
                dmap, ov = dept_map(conn), subject_overrides(conn)
                mine = [c for c in live if in_group(c, st, dmap, ov)]
                if hol:
                    result, reply = "INFO", fmt_reply("INFO", f"Hi {name}", "Holiday today")
                elif cands and not live:
                    result, reply = "INFO", fmt_reply("INFO", f"Hi {name}", "Class cancelled")
                elif not live:
                    result, reply = "INFO", fmt_reply("INFO", f"Hi {name}", f"No class {room}")
                elif not mine:
                    result, reply = "DENY", fmt_reply("DENY", name, "Not your class")
                else:
                    c = mine[0]
                    code = lcd_text(c["code"], 7)
                    rec = conn.execute("SELECT time, status FROM class_attendance WHERE timetable_id = ? "
                                       "AND student_id = ? AND day = ?", (c["id"], st["id"], day)).fetchone()
                    if rec and (rec["status"] in ("Present", "Late") or conn.execute(
                            "SELECT 1 FROM class_closed WHERE timetable_id = ? AND day = ?", (c["id"], day)).fetchone()):
                        result = "INFO"
                        reply = fmt_reply("INFO", f"Hi {name}", f"{code} at {rec['time'][:5]}" if rec["time"]
                                          else f"{code} ended")
                    else:
                        late = hm > class_late_after(cfg, c["start_time"])
                        status = "Late" if late else "Present"
                        conn.execute("INSERT INTO class_attendance (timetable_id, student_id, day, time, status) "
                                     "VALUES (?, ?, ?, ?, ?) ON CONFLICT (timetable_id, student_id, day) DO UPDATE "
                                     "SET time = excluded.time, status = excluded.status, note = NULL",
                                     (c["id"], st["id"], day, hms, status))
                        result = "IN"
                        reply = fmt_reply("IN", name, f"{code} {hm} {'LATE' if late else 'OK'}")
                        e = html.escape
                        text = (f"<b>Class · {'Late' if late else 'On time'}</b>\n"
                                f"{e(st['name'])}\n{e(c['code'])} {e(c['subject'])} · Room {e(room)}\n"
                                f"{day} {hm} · class starts {c['start_time']} · {e(cfg['school_name'])}")
                        notify = (text, st["chat_id"], False)
            conn.execute("INSERT INTO scans (uid, ts, result, source, room) VALUES (?, ?, ?, ?, ?)",
                         (uid, ts.isoformat(timespec="seconds"), result, source, room))
    if notify:
        text, chat, staff = notify
        if at:
            text += "\n<i>Saved offline by the reader, sent later</i>"
        if chat or staff:
            telegram_notify(cfg, text, chat, staff=staff)  # text only: images are for summaries
    print(f"[class] {hms} {room:<6} {uid:<16} -> {reply}" + (" (offline)" if at else ""))
    return reply


def session_roster(c, students, dmap, ov, ds):
    starts = f"{ds}T{c['start_time']}"
    return [st for st in students if in_group(c, st, dmap, ov) and (st["created_at"] or "") <= starts]


WARN_MIN_HELD = 3  # don't warn after the very first missed class


def close_due_sessions():
    """Close every session that has ended (today and yesterday): students who
    didn't tap become Absent (or Excused when on leave), the lecturer gets one
    summary, students whose rate just fell below the minimum get a warning.
    Cancelled classes and days outside a term are skipped. Idempotent."""
    ensure_db()
    outbox = []  # (text, chat_id, staff, card_args or None)
    with db() as conn:
        conn.lock("class-close")
        cfg = load_settings(conn)
        now = cfg.now()
        today_ = now.date()
        min_pct = cfg.int("class_min_percent")
        students = conn.execute("SELECT * FROM students").fetchall()
        dmap, ov = dept_map(conn), subject_overrides(conn)
        for d in (today_ - timedelta(days=1), today_):
            ds = d.isoformat()
            if ds < (cfg.get("term_start") or "") or not in_any_term(conn, ds) or \
                    conn.execute("SELECT 1 FROM holidays WHERE day = ?", (ds,)).fetchone():
                continue
            due = day_sessions(conn, ds, "AND NOT EXISTS (SELECT 1 FROM class_closed cc WHERE cc.timetable_id = t.id "
                                         "AND cc.day = ?) ORDER BY t.start_time", (ds,))
            for c in due:
                if c["cancel_day"] or (d == today_ and c["end_time"] > now.strftime("%H:%M")):
                    continue
                starts = f"{ds}T{c['start_time']}"
                if (c["created_at"] or "") > starts:
                    continue  # added to the timetable after this session started
                conn.execute("INSERT INTO class_closed (timetable_id, day, closed_at) VALUES (?, ?, ?)",
                             (c["id"], ds, now.isoformat(timespec="seconds")))
                marked = {r["student_id"]: r for r in conn.execute(
                    "SELECT student_id, time, status FROM class_attendance WHERE timetable_id = ? AND day = ?",
                    (c["id"], ds)).fetchall()}
                roster = session_roster(c, students, dmap, ov, ds)
                absent, excused = [], []
                for st in roster:
                    if st["id"] in marked:
                        continue
                    lv = leave_on(conn, st["id"], ds)
                    status = "Excused" if lv else "Absent"
                    (excused if lv else absent).append(st)
                    conn.execute("INSERT INTO class_attendance (timetable_id, student_id, day, status, note) "
                                 "VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                                 (c["id"], st["id"], ds, status, lv["reason"] if lv else None))
                if not roster and not marked:
                    continue
                by_id = {st["id"]: st for st in students}
                came_ids = [i for i, r in marked.items() if r["status"] in ("Present", "Late")]
                late = [by_id[i] for i, r in marked.items() if r["status"] == "Late" and i in by_id]
                absent += [by_id[i] for i, r in marked.items() if r["status"] == "Absent" and i in by_id]
                excused += [by_id[i] for i, r in marked.items() if r["status"] == "Excused" and i in by_id]
                total = len({st["id"] for st in roster} | set(marked)) - len(excused)
                outbox.append(class_summary_msg(cfg, c, ds, len(came_ids), total, late, absent, marked, dmap, excused))
                for st in absent:
                    att, held = subject_rate(conn, cfg, c["subject_id"], st["id"])
                    if not st["chat_id"] or held < WARN_MIN_HELD:
                        continue
                    pct, prev = 100 * att / held, (100 * att / (held - 1))
                    if pct < min_pct and (held - 1 < WARN_MIN_HELD or prev >= min_pct):
                        outbox.append(class_warning_msg(cfg, c, st, att, held, min_pct))
    for text, chat, staff, card in outbox:
        photo = card_png(card[0], cfg, *card[1:]) if card and cfg.get("telegram_bot_token") else None
        telegram_notify(cfg, text, chat, staff=staff, photo=photo)
    return len(outbox)


def class_summary_msg(cfg, c, ds, came, total, late, absent, marked, dmap, excused=()):
    e = html.escape

    def names(rs, with_time=False):
        out = [e(x["name"]) + (f" ({(marked[x['id']]['time'] or '')[:5]})" if with_time and x["id"] in marked
                               and marked[x["id"]]["time"] else "") for x in rs[:25]]
        return ", ".join(out) + (f" +{len(rs) - 25}" if len(rs) > 25 else "")

    lines = [f"<b>Class summary · {e(c['code'])} {e(c['subject'])}</b>",
             f"{e(subject_label(c))} · Room {e(c['room'])} · {c['start_time']}–{c['end_time']}",
             f"{english_date(ds)}" + (f" · {e(c['lecturer'])}" if c["lecturer"] else ""),
             f"Came <b>{came}/{total}</b> · On time {came - len(late)} · Late {len(late)} · Absent {len(absent)}"
             + (f" · Excused {len(excused)}" if excused else "")]
    if absent:
        lines.append(f"Absent: {names(absent)}")
    if late:
        lines.append(f"Late: {names(late, True)}")
    if excused:
        lines.append(f"Excused: {names(excused)}")
    text = "\n".join(lines)
    text = text if len(text) < 1000 else text[:990] + "…"  # photo captions max 1024
    kind = "ontime" if not absent and not late else ("late" if not absent else "unknown" if came == 0 else "info")
    card = (kind, f"{c['code']}  {c['subject']}", f"{subject_label(c)}  ·  Room {c['room']}",
            f"{came}/{total}", f"On time {came - len(late)}  ·  Late {len(late)}  ·  Absent {len(absent)}",
            f"{c['start_time']}–{c['end_time']}", "Class summary")
    chat = subject_chat(c, dmap)  # lecturer, else department chat, else the main group
    return text, chat, not chat, card


def class_warning_msg(cfg, c, st, att, held, min_pct):
    e = html.escape
    pct = round(100 * att / held)
    text = (f"<b>Attendance warning · {e(c['code'])} {e(c['subject'])}</b>\n"
            f"{e(st['name'])}: you attended {att} of {held} classes ({pct}%).\n"
            f"The minimum is {min_pct}%. Please talk to your lecturer.")
    return text, st["chat_id"], False, None  # text only


_close_at = 0.0


def maybe_close_sessions():
    """Cheap to call often: runs close_due_sessions at most once a minute per process."""
    global _close_at
    if time.monotonic() - _close_at < 60:
        return
    _close_at = time.monotonic()
    try:
        close_due_sessions()
    except Exception as ex:
        print(f"[class] closing sessions failed: {ex}")


def session_state(cfg, c, ds):
    if c["cancel_day"]:
        return "cancelled"
    now = cfg.now()
    today_ = now.date().isoformat()
    if ds < today_:
        return "done"
    if ds > today_:
        return "upcoming"
    hm = now.strftime("%H:%M")
    if hm > c["end_time"]:
        return "done"
    return "live" if hm >= minutes_hm(hm_minutes(c["start_time"]) - cfg.int("class_open_before")) else "upcoming"


def sessions_for_day(conn, cfg, ds, lecturer_id=None, room=None):
    """Sessions on one day with present / late / absent / excused / expected counts."""
    extra, params = "", []
    if lecturer_id:
        extra += "AND s.lecturer_id = ? "
        params.append(lecturer_id)
    if room:
        extra += "AND t.room = ? "
        params.append(room)
    rows = [r for r in day_sessions(conn, ds, extra + "ORDER BY t.start_time, t.room", params)]
    # inactive weekly classes that still have records on this day (removed from the timetable later)
    rows += conn.execute(f"SELECT {TT_COLS}, NULL AS cancel_reason, NULL AS cancel_day {TT_FROM}"
                         "WHERE t.active = 0 AND EXISTS (SELECT 1 FROM class_attendance ca "
                         "WHERE ca.timetable_id = t.id AND ca.day = ?) " + extra, [ds] + params).fetchall()
    students = conn.execute("SELECT id, major, year, created_at FROM students").fetchall()
    dmap, ov = dept_map(conn), subject_overrides(conn)
    counts = {}
    for r in conn.execute("SELECT timetable_id, status, COUNT(*) AS n FROM class_attendance WHERE day = ? "
                          "GROUP BY timetable_id, status", (ds,)).fetchall():
        counts.setdefault(r["timetable_id"], {})[r["status"]] = r["n"]
    out = []
    for c in sorted(rows, key=lambda r: (r["start_time"], r["room"])):
        k = counts.get(c["id"], {})
        expected = len(session_roster(c, students, dmap, ov, ds))
        state = session_state(cfg, c, ds)
        present, late, excused = k.get("Present", 0), k.get("Late", 0), k.get("Excused", 0)
        absent = k.get("Absent", 0) if state == "done" else 0
        out.append({"c": c, "state": state, "present": present, "late": late, "absent": absent,
                    "excused": excused, "expected": max(expected - excused, present + late + absent),
                    "group": subject_label(c, _)})
    return out


def low_attendance(conn, cfg, limit=200, lecturer_id=None):
    """Students under the minimum in a subject this term (after WARN_MIN_HELD classes)."""
    min_pct = cfg.int("class_min_percent")
    a, b = term_window(conn, cfg)
    extra, params = "", [a, b]
    if lecturer_id:
        extra, params = "AND s.lecturer_id = ? ", params + [lecturer_id]
    rows = conn.execute(
        f"SELECT ca.student_id, t.subject_id, {RATE_SQL} FROM class_attendance ca "
        "JOIN timetable t ON t.id = ca.timetable_id JOIN subjects s ON s.id = t.subject_id "
        f"WHERE ca.day BETWEEN ? AND ? {extra}GROUP BY ca.student_id, t.subject_id", params).fetchall()
    low = [(r, rate_row(r)) for r in rows]
    low = [(r, x) for r, x in low if x["held"] >= WARN_MIN_HELD and x["pct"] < min_pct]
    if not low:
        return []
    st = {r["id"]: r for r in conn.execute("SELECT id, name, student_code FROM students").fetchall()}
    sj = {r["id"]: r for r in conn.execute("SELECT id, code, name FROM subjects").fetchall()}
    out = [{"student": st[r["student_id"]], "subject": sj[r["subject_id"]], "att": x["att"], "held": x["held"],
            "pct": x["pct"]} for r, x in low if r["student_id"] in st and r["subject_id"] in sj]
    return sorted(out, key=lambda x: (x["pct"], x["student"]["name"]))[:limit]


def student_subjects(conn, cfg, sid, term_id=None):
    """Per-subject attendance for the student page / Telegram /me."""
    a, b = term_window(conn, cfg, term_id)
    rows = conn.execute(
        f"SELECT s.id, s.code, s.name, {RATE_SQL} FROM class_attendance ca "
        "JOIN timetable t ON t.id = ca.timetable_id JOIN subjects s ON s.id = t.subject_id "
        "WHERE ca.student_id = ? AND ca.day BETWEEN ? AND ? GROUP BY s.id, s.code, s.name ORDER BY s.code",
        (sid, a, b)).fetchall()
    return [dict(code=r["code"], name=r["name"], **rate_row(r)) for r in rows]


def eligibility(conn, cfg, subject, term_id=None):
    """Exam eligibility for one subject: every student on its roster with their rate this term."""
    a, b = term_window(conn, cfg, term_id)
    min_pct = cfg.int("class_min_percent")
    students = conn.execute("SELECT * FROM students ORDER BY name").fetchall()
    dmap, ov = dept_map(conn), subject_overrides(conn)
    recs = {r["student_id"]: rate_row(r) for r in conn.execute(
        f"SELECT ca.student_id, {RATE_SQL} FROM class_attendance ca JOIN timetable t ON t.id = ca.timetable_id "
        "WHERE t.subject_id = ? AND ca.day BETWEEN ? AND ? GROUP BY ca.student_id", (subject["id"], a, b)).fetchall()}
    out = []
    for st in students:
        if not (in_group(subject, st, dmap, ov) or st["id"] in recs):
            continue
        x = recs.get(st["id"]) or rate_row({"held": 0, "present": 0, "late": 0, "absent": 0, "excused": 0})
        ok = x["pct"] is None or x["pct"] >= min_pct
        out.append({"st": st, "eligible": ok, **x})
    return out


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
                    "today", "history", "api_scans", "api_summary", "display", "classes_today", "class_session",
                    "api_telegram", "student_photo", "api_room"}
# A lecturer account can also use these (their own classes only - checked in each route).
LECTURER_ENDPOINTS = {"mark_attendance", "cancel_class", "uncancel_class", "reschedule_class", "eligibility_report",
                      "eligibility_xlsx", "account", "change_password", "student_detail"}


app.jinja_env.globals["_"] = _
with open(os.path.join(BASE_DIR, "static", "app.css"), "rb") as _css:
    app.jinja_env.globals["asset_v"] = hashlib.sha1(_css.read()).hexdigest()[:10]


@app.before_request
def load_user():
    g.lang = request.cookies.get("lang") if request.cookies.get("lang") in LANGS else "en"
    g.admin = g.lecturer = g.user = None
    if request.endpoint in ("api_scan", "api_ping", "static", "api_daily_summary", "api_telegram", "student_photo"):
        return  # devices and static files (logo): no session / settings needed here
    cfg = get_cfg()
    with db() as conn:
        has_admin = conn.execute("SELECT 1 FROM admins LIMIT 1").fetchone() is not None
        if session.get("admin_id"):
            g.user = conn.execute("SELECT id, username, role, full_name FROM admins WHERE id = ?",
                                  (session["admin_id"],)).fetchone()
    if g.user is not None:
        if g.user["role"] == "lecturer":
            g.lecturer = g.user
        else:
            g.admin = g.user
    if not has_admin and request.endpoint != "setup":
        return redirect(url_for("setup"))
    if g.user is None and request.endpoint not in PUBLIC_ENDPOINTS:
        session.pop("admin_id", None)
        return redirect(url_for("login", next=request.path))
    if g.lecturer is not None and request.endpoint not in PUBLIC_ENDPOINTS | LECTURER_ENDPOINTS:
        flash(_("Lecturer accounts can only open their own classes."), "error")
        return redirect(url_for("classes_today"))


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
            "SELECT s.id, s.name, s.student_code, s.major, s.year, a.check_in, a.check_out, a.left_early, "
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
    with db() as conn:
        dmap = dept_map(conn)
    groups = {}
    for r in rows:
        key = group_key(r["major"], r["year"], dmap)
        groups.setdefault(key, (group_label(r["major"], r["year"], dmap), []))[1].append(r)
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
                "SELECT id, password_hash, role FROM admins WHERE username = ?", (username,)).fetchone()
        if minutes:
            flash(_("Too many failed logins. Try again in {m} minutes.", m=minutes), "error")
            return render_template("login.html"), 429
        if a and check_password_hash(a["password_hash"], request.form.get("password") or ""):
            with db() as conn:
                conn.execute("DELETE FROM login_failures WHERE key = ?", (keys[0][0],))
            session.clear()
            session["admin_id"] = a["id"]
            if a["role"] == "lecturer" and not request.args.get("next"):
                return redirect(url_for("classes_today"))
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
    maybe_close_sessions()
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
    """Today's taps: the gate (default) or one classroom (?room=R201). Newest first."""
    day = get_cfg().now().date().isoformat()
    room = normalize_room(request.args.get("room"))
    where = "sc.room = ?" if room else "(sc.room IS NULL OR sc.room = '')"
    with db() as conn:
        rows = conn.execute(
            "SELECT sc.id, sc.uid, sc.ts, sc.result, sc.source, st.id AS sid, st.name, a.status, a.check_in, "
            "ca.status AS cstatus, ph.student_id AS has_photo FROM scans sc "
            "LEFT JOIN students st ON st.uid = sc.uid "
            "LEFT JOIN attendance a ON a.student_id = st.id AND a.day = ? "
            "LEFT JOIN student_photos ph ON ph.student_id = st.id "
            "LEFT JOIN (SELECT student_id, MAX(status) AS status FROM class_attendance WHERE day = ? "
            "GROUP BY student_id) ca ON ca.student_id = st.id AND sc.room IS NOT NULL AND sc.room != '' "
            f"WHERE sc.ts LIKE ? AND {where} ORDER BY sc.ts DESC, sc.id DESC LIMIT 30",
            (day, day, day + "%") + ((room,) if room else ())).fetchall()
    admin = g.admin is not None
    return jsonify([{"id": r["id"], "uid": r["uid"] if admin else None, "time": r["ts"][11:19], "result": r["result"],
                     "source": r["source"], "name": r["name"], "registered": r["name"] is not None,
                     "status": (r["cstatus"] if room else r["status"]), "check_in": (r["check_in"] or "")[:5],
                     "photo": photo_url(r["sid"]) if r["has_photo"] else None}
                    for r in rows])


@app.route("/api/summary")
def api_summary():
    """Today's counts for the live KPI cards and the gate display."""
    day = get_cfg().now().date().isoformat()
    maybe_close_sessions()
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
    return render_template("display.html", room=normalize_room(request.args.get("room")))


@app.route("/simulate", methods=["POST"])
def simulate():
    room = normalize_room(request.form.get("room"))
    uid = request.form.get("uid", "")
    session["last_reply"] = process_class_scan(uid, room, source="web") if room else process_scan(uid, source="web")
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
        r = telegram_post(token, chat_id, caption)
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
        dmap = dept_map(conn)
        edit = None
        if (request.args.get("edit") or "").isdigit():
            edit = conn.execute("SELECT * FROM students WHERE id = ?", (int(request.args["edit"]),)).fetchone()
    depts = {mk: d["name"] for mk, d in dmap.items()}
    return render_template("students.html", active="students", rows=rows, edit=edit, majors=majors, depts=depts,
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
    with db() as conn:
        sync_majors(conn)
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
            ensure_major(conn, f.get("major"))
            if (f.get("id") or "").isdigit():
                sid = int(f["id"])
                conn.execute("UPDATE students SET uid=?, student_code=?, name=?, major=?, year=?, "
                             "chat_id=? WHERE id=?", vals + (sid,))
                flash(_("Updated {name}.", name=name), "ok")
            else:
                conn.execute("INSERT INTO students (uid, student_code, name, major, year, chat_id, "
                             "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                             vals + (get_cfg().now().isoformat(timespec="seconds"),))
                sid = conn.execute("SELECT id FROM students WHERE uid = ?", (uid,)).fetchone()["id"]
                flash(_("Registered {name} ({uid}).", name=name, uid=uid), "ok")
            up = request.files.get("photo")
            if up and up.filename:
                try:
                    save_photo(conn, sid, up)
                except Exception as ex:
                    print(f"[photo] {ex}")
                    flash(_("That photo could not be read. Use a JPG or PNG."), "error")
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
            "SELECT day, check_in, check_out, left_early, status FROM attendance WHERE student_id = ? AND day BETWEEN ? AND ?",
            (sid, first.isoformat(), nxt.isoformat())).fetchall()}
        subjects = student_subjects(conn, cfg, sid)
        leaves = conn.execute("SELECT * FROM leaves WHERE student_id = ? ORDER BY first_day DESC", (sid,)).fetchall()
        has_photo = conn.execute("SELECT 1 FROM student_photos WHERE student_id = ?", (sid,)).fetchone() is not None
        term = current_term(conn, cfg)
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
                         "check_in": r["check_in"] if r else None, "check_out": r["check_out"] if r else None,
                         "left_early": r["left_early"] if r else None})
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
                           cur_m=first.strftime("%Y-%m"), since=since, subjects=subjects, leaves=leaves,
                           photo=photo_url(sid) if has_photo else None, term=term,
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
    w.writerow(["Date", "Student ID", "Name", "Major", "Year", "Card UID", "Check-in", "Check-out", "Status",
                "Left early (classes until)"])
    d = start
    while d <= end:
        ds = d.isoformat()
        for s in studs:
            a = att.get((s["id"], ds))
            w.writerow([ds, s["student_code"] or "", s["name"], s["major"] or "", s["year"] or "", s["uid"],
                        a["check_in"] if a else "", (a["check_out"] or "") if a else "",
                        ("Holiday" if ds in hols else a["status"] if a else "Absent"),
                        (a["left_early"] or "") if a else ""])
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


# ----- class attendance pages -----
TIME_RE = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")


def parse_hm(v):
    m = TIME_RE.fullmatch((v or "").strip())
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else None


def user_lecturer_id():
    """Lecturers only see their own subjects; admins see everything (None)."""
    return g.lecturer["id"] if g.get("lecturer") else None


def can_edit_class(c):
    return bool(g.get("admin")) or bool(g.get("lecturer") and c["lecturer_id"] == g.lecturer["id"])


def one_session(conn, tid, day):
    rows = conn.execute(f"SELECT {TT_COLS}, cx.reason AS cancel_reason, cx.day AS cancel_day {TT_FROM}"
                        "LEFT JOIN class_cancel cx ON cx.timetable_id = t.id AND cx.day = ? WHERE t.id = ?",
                        (day, tid)).fetchall()
    return rows[0] if rows else None


@app.route("/classes")
def classes_today():
    cfg = get_cfg()
    maybe_close_sessions()
    day = parse_day(request.args.get("date"))
    lid = user_lecturer_id()
    with db() as conn:
        sessions = sessions_for_day(conn, cfg, day, lecturer_id=lid)
        low = low_attendance(conn, cfg, lecturer_id=lid)
        has_tt = conn.execute("SELECT 1 FROM timetable WHERE active = 1 LIMIT 1").fetchone() is not None
        hol = conn.execute("SELECT name FROM holidays WHERE day = ?", (day,)).fetchone()
        term = current_term(conn, cfg)
    live = [x for x in sessions if x["state"] != "cancelled"]
    tot = {k: sum(x[k] for x in live) for k in ("present", "late", "absent", "excused", "expected")}
    return render_template("class_sessions.html", active="classes", day=day, sessions=sessions, low=low,
                           has_tt=has_tt, holiday=hol["name"] if hol else None, tot=tot, term=term,
                           day_label=long_date(date.fromisoformat(day)),
                           is_today=day == cfg.now().date().isoformat())


@app.route("/classes/<int:tid>/<day>")
def class_session(tid, day):
    cfg = get_cfg()
    day = parse_day(day)
    with db() as conn:
        c = one_session(conn, tid, day)
        if c is None:
            return redirect(url_for("classes_today"))
        recs = {r["student_id"]: r for r in conn.execute(
            "SELECT student_id, time, status, note, marked_by FROM class_attendance WHERE timetable_id = ? AND day = ?",
            (tid, day)).fetchall()}
        all_students = conn.execute("SELECT * FROM students ORDER BY name").fetchall()
        roster = {st["id"] for st in session_roster(c, all_students, dept_map(conn), subject_overrides(conn), day)}
        students = [st for st in all_students if st["id"] in roster or st["id"] in recs]
        leaves = {st["id"]: leave_on(conn, st["id"], day) for st in students}
        photos = photo_ids(conn)
    state = session_state(cfg, c, day)
    order = {"Present": 0, "Late": 1, "Excused": 2, "Absent": 3, "Waiting": 4}
    rows = []
    for st in students:
        r = recs.get(st["id"])
        lv = leaves.get(st["id"])
        if r:
            status = r["status"]
        elif lv:
            status = "Excused"
        else:
            status = "Absent" if state == "done" else "Waiting"
        rows.append({"st": st, "status": status, "time": (r["time"] or "")[:5] if r else "",
                     "note": (r["note"] if r else None) or (lv["reason"] if lv and not r else None),
                     "by": r["marked_by"] if r else None,
                     "photo": photo_url(st["id"]) if st["id"] in photos else None})
    rows.sort(key=lambda x: (order.get(x["status"], 9), x["time"], x["st"]["name"]))
    cnt = {k: sum(x["status"] == k for x in rows) for k in order}
    return render_template("class_session.html", active="classes", c=c, day=day, rows=rows, cnt=cnt, state=state,
                           day_label=long_date(date.fromisoformat(day)), group=subject_label(c, _),
                           late_after=class_late_after(cfg, c["start_time"]), can_edit=can_edit_class(c),
                           is_past=day <= cfg.now().date().isoformat())


@app.route("/classes/<int:tid>/<day>/mark", methods=["POST"])
def mark_attendance(tid, day):
    """A lecturer (of this subject) or an admin sets one student's status by hand."""
    cfg = get_cfg()
    day = parse_day(day)
    back = url_for("class_session", tid=tid, day=day)
    status = request.form.get("status")
    note = (request.form.get("note") or "").strip()[:200] or None
    try:
        sid = int(request.form.get("student_id") or 0)
    except ValueError:
        sid = 0
    if status not in ("Present", "Late", "Absent", "Excused", "clear") or not sid:
        return redirect(back)
    if day > cfg.now().date().isoformat():
        flash(_("You can't mark a class that hasn't happened yet."), "error")
        return redirect(back)
    with db() as conn:
        c = one_session(conn, tid, day)
        if c is None or not can_edit_class(c):
            flash(_("Only the lecturer of this subject or an admin can change attendance."), "error")
            return redirect(back)
        who = g.user["full_name"] or g.user["username"]
        if status == "clear":
            conn.execute("DELETE FROM class_attendance WHERE timetable_id = ? AND student_id = ? AND day = ?",
                         (tid, sid, day))
        else:
            old = conn.execute("SELECT time FROM class_attendance WHERE timetable_id = ? AND student_id = ? AND day = ?",
                               (tid, sid, day)).fetchone()
            t = (old["time"] if old else None) or (c["start_time"] + ":00" if status in ("Present", "Late") else None)
            if status in ("Absent", "Excused"):
                t = None
            conn.execute("INSERT INTO class_attendance (timetable_id, student_id, day, time, status, note, marked_by) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (timetable_id, student_id, day) DO UPDATE SET "
                         "time = excluded.time, status = excluded.status, note = excluded.note, "
                         "marked_by = excluded.marked_by", (tid, sid, day, t, status, note, who))
    flash(_("Attendance updated."), "ok")
    return redirect(back)


@app.route("/classes/<int:tid>/<day>/cancel", methods=["POST"])
def cancel_class(tid, day):
    day = parse_day(day)
    with db() as conn:
        c = one_session(conn, tid, day)
        if c is None or not can_edit_class(c):
            return redirect(url_for("classes_today", date=day))
        if conn.execute("SELECT 1 FROM class_closed WHERE timetable_id = ? AND day = ?", (tid, day)).fetchone():
            # already counted: undo the absences it created
            conn.execute("DELETE FROM class_attendance WHERE timetable_id = ? AND day = ?", (tid, day))
        conn.execute("INSERT INTO class_cancel (timetable_id, day, reason) VALUES (?, ?, ?) "
                     "ON CONFLICT (timetable_id, day) DO UPDATE SET reason = excluded.reason",
                     (tid, day, (request.form.get("reason") or "").strip()[:200] or None))
    flash(_("Class cancelled for {d}. Nobody is marked absent.", d=day), "ok")
    return redirect(url_for("classes_today", date=day))


@app.route("/classes/<int:tid>/<day>/uncancel", methods=["POST"])
def uncancel_class(tid, day):
    day = parse_day(day)
    with db() as conn:
        c = one_session(conn, tid, day)
        if c is not None and can_edit_class(c):
            conn.execute("DELETE FROM class_cancel WHERE timetable_id = ? AND day = ?", (tid, day))
            conn.execute("DELETE FROM class_closed WHERE timetable_id = ? AND day = ?", (tid, day))
            flash(_("Class is back on."), "ok")
    return redirect(url_for("classes_today", date=day))


@app.route("/classes/<int:tid>/<day>/reschedule", methods=["POST"])
def reschedule_class(tid, day):
    """Move one session: cancel it on `day` and add a one-off class at the new date / time / room."""
    day = parse_day(day)
    f = request.form
    new_day = parse_day(f.get("new_day"), "x")
    start, end = parse_hm(f.get("start_time")), parse_hm(f.get("end_time"))
    with db() as conn:
        c = one_session(conn, tid, day)
        if c is None or not can_edit_class(c):
            return redirect(url_for("classes_today", date=day))
        room = normalize_room(f.get("room")) or c["room"]
        if new_day == "x" or not (start and end and start < end):
            flash(_("Choose a new date, and a start before the end."), "error")
            return redirect(url_for("class_session", tid=tid, day=day))
        err = slot_clash(conn, room, date.fromisoformat(new_day).weekday(), start, end, on_day=new_day)
        if err:
            flash(err, "error")
            return redirect(url_for("class_session", tid=tid, day=day))
        conn.execute("INSERT INTO class_cancel (timetable_id, day, reason) VALUES (?, ?, ?) "
                     "ON CONFLICT (timetable_id, day) DO UPDATE SET reason = excluded.reason",
                     (tid, day, f"Moved to {new_day} {start} {room}"))
        conn.execute("DELETE FROM class_attendance WHERE timetable_id = ? AND day = ?", (tid, day))
        conn.execute("INSERT INTO timetable (subject_id, weekday, start_time, end_time, room, created_at, on_day) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)", (c["subject_id"], date.fromisoformat(new_day).weekday(), start,
                                                      end, room, "2000-01-01T00:00:00", new_day))
    flash(_("Class moved to {d} {t}, room {r}.", d=new_day, t=start, r=room), "ok")
    return redirect(url_for("classes_today", date=new_day))


@app.route("/timetable")
def timetable():
    with db() as conn:
        sync_majors(conn)
        subjects = conn.execute(SUBJ_SELECT + "ORDER BY s.code").fetchall()
        slots = conn.execute(TT_SELECT + "WHERE t.active = 1 AND t.on_day IS NULL "
                             "ORDER BY t.weekday, t.start_time, t.room").fetchall()
        departments = conn.execute("SELECT id, name FROM departments ORDER BY name").fetchall()
        lecturers = conn.execute("SELECT id, username, full_name FROM admins WHERE role = 'lecturer' "
                                 "ORDER BY COALESCE(full_name, username)").fetchall()
        oneoffs = conn.execute(TT_SELECT + "WHERE t.active = 1 AND t.on_day IS NOT NULL AND t.on_day >= ? ORDER BY t.on_day, "
                               "t.start_time", (get_cfg().now().date().isoformat(),)).fetchall()
        majors = conn.execute("SELECT m.name, d.name AS dept FROM majors m LEFT JOIN departments d "
                              "ON d.id = m.department_id ORDER BY COALESCE(d.name, '~'), m.name").fetchall()
    days = [{"n": i, "name": WEEKDAYS[i], "slots": [s for s in slots if s["weekday"] == i]} for i in range(7)]
    rooms = sorted({s["room"] for s in slots})
    labels = {s["id"]: subject_label(s, _) for s in subjects}
    return render_template("timetable.html", active="timetable", subjects=subjects, days=days, majors=majors,
                           departments=departments, labels=labels, rooms=rooms, weekdays=WEEKDAYS, n_slots=len(slots),
                           lecturers=lecturers, oneoffs=oneoffs,
                           today=get_cfg().now().date().isoformat())


@app.route("/subjects/save", methods=["POST"])
def save_subject():
    f = request.form
    code = re.sub(r"\s+", "", (f.get("code") or "")).upper()[:20]
    name = (f.get("name") or "").strip()[:120]
    if not code or not name:
        flash(_("Subject code and name are required."), "error")
        return redirect(url_for("timetable"))
    try:
        year = int(f.get("year") or 0) or None
    except ValueError:
        year = None
    audience = f.get("audience") or "all"
    dept_id, majors = None, None
    if audience == "dept":
        dept_id = int(f.get("department_id") or 0) or None
        if not dept_id:
            flash(_("Choose a department."), "error")
            return redirect(url_for("timetable"))
    elif audience == "majors":
        chosen = [m.strip()[:80] for m in f.getlist("majors") if m.strip()]
        chosen += [m.strip()[:80] for m in (f.get("new_majors") or "").split(",") if m.strip()]
        if not chosen:
            flash(_("Choose at least one major."), "error")
            return redirect(url_for("timetable"))
        majors = "|".join(dict.fromkeys(chosen))
    try:
        lecturer_id = int(f.get("lecturer_id") or 0) or None
    except ValueError:
        lecturer_id = None
    lecturer = (f.get("lecturer") or "").strip()[:80] or None
    try:
        with db() as conn:
            if lecturer_id and not lecturer:
                acc = conn.execute("SELECT username, full_name FROM admins WHERE id = ?", (lecturer_id,)).fetchone()
                lecturer = (acc["full_name"] or acc["username"]) if acc else None
            vals = (code, name, lecturer, (f.get("lecturer_chat_id") or "").strip()[:40] or None, year, dept_id,
                    majors, lecturer_id)
            for m in (majors or "").split("|"):
                ensure_major(conn, m)
            if f.get("id"):
                conn.execute("UPDATE subjects SET code = ?, name = ?, lecturer = ?, lecturer_chat_id = ?, year = ?, "
                             "department_id = ?, majors = ?, lecturer_id = ?, major = NULL WHERE id = ?",
                             vals + (int(f["id"]),))
            else:
                conn.execute("INSERT INTO subjects (code, name, lecturer, lecturer_chat_id, year, department_id, "
                             "majors, lecturer_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             vals + (get_cfg().now().isoformat(timespec="seconds"),))
    except IntegrityErrors:
        flash(_("Subject code {c} already exists.", c=code), "error")
        return redirect(url_for("timetable"))
    flash(_("Subject saved."), "ok")
    return redirect(url_for("timetable"))


@app.route("/subjects/<int:sid>/delete", methods=["POST"])
def delete_subject(sid):
    with db() as conn:
        conn.execute("DELETE FROM subjects WHERE id = ?", (sid,))
    flash(_("Subject deleted."), "ok")
    return redirect(url_for("timetable"))


def slot_clash(conn, room, weekday, start, end, on_day=None, exclude_id=0):
    """Error message if `room` is taken at that time (weekly classes, or on one date), else None."""
    if on_day:
        rows = [r for r in day_sessions(conn, on_day, "AND t.room = ? AND t.id != ?", (room, exclude_id))
                if not r["cancel_day"]]
    else:
        rows = conn.execute(TT_SELECT + "WHERE t.active = 1 AND t.on_day IS NULL AND t.room = ? AND t.weekday = ? "
                            "AND t.id != ?", (room, weekday, exclude_id)).fetchall()
    for r in rows:
        if r["start_time"] < end and r["end_time"] > start:
            return _("Room {r} already has {c} at that time.", r=room, c=r["code"])
    return None


@app.route("/timetable/save", methods=["POST"])
def save_slot():
    f = request.form
    start, end = parse_hm(f.get("start_time")), parse_hm(f.get("end_time"))
    room = normalize_room(f.get("room"))
    on_day = parse_day(f.get("on_day"), "x") if f.get("on_day") else None   # one-off / make-up class
    try:
        subject_id, weekday = int(f.get("subject_id") or 0), int(f.get("weekday") or -1)
    except ValueError:
        subject_id, weekday = 0, -1
    if on_day and on_day != "x":
        weekday = date.fromisoformat(on_day).weekday()
    if not (start and end and start < end):
        flash(_("Start and end must be HH:MM, and the end after the start."), "error")
        return redirect(url_for("timetable"))
    if not room or not subject_id or not 0 <= weekday <= 6 or on_day == "x":
        flash(_("Choose a subject, a day and a room."), "error")
        return redirect(url_for("timetable"))
    now = get_cfg().now().isoformat(timespec="seconds")
    with db() as conn:
        clash = slot_clash(conn, room, weekday, start, end, on_day=on_day, exclude_id=int(f.get("id") or 0))
        if clash:
            flash(clash, "error")
            return redirect(url_for("timetable"))
        if f.get("id"):
            old = int(f["id"])
            used = conn.execute("SELECT 1 FROM class_attendance WHERE timetable_id = ? LIMIT 1", (old,)).fetchone()
            if used:  # keep the old slot for history, start a new one
                conn.execute("UPDATE timetable SET active = 0 WHERE id = ?", (old,))
            else:
                conn.execute("DELETE FROM timetable WHERE id = ?", (old,))
        # a make-up class is usually added before its date; count it from its own start
        conn.execute("INSERT INTO timetable (subject_id, weekday, start_time, end_time, room, created_at, on_day) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)", (subject_id, weekday, start, end, room,
                                                      "2000-01-01T00:00:00" if on_day else now, on_day))
    flash(_("Class saved."), "ok")
    return redirect(url_for("timetable"))


@app.route("/timetable/<int:tid>/delete", methods=["POST"])
def delete_slot(tid):
    with db() as conn:
        used = conn.execute("SELECT 1 FROM class_attendance WHERE timetable_id = ? LIMIT 1", (tid,)).fetchone()
        if used:  # keep past attendance
            conn.execute("UPDATE timetable SET active = 0 WHERE id = ?", (tid,))
        else:
            conn.execute("DELETE FROM timetable WHERE id = ?", (tid,))
    flash(_("Class removed from the timetable."), "ok")
    return redirect(url_for("timetable"))


@app.route("/settings/classes", methods=["POST"])
def save_class_settings():
    f = request.form
    try:
        before = max(0, min(120, int(f.get("class_open_before") or 0)))
        late = max(0, min(180, int(f.get("class_late_minutes") or 0)))
        pct = max(0, min(100, int(f.get("class_min_percent") or 0)))
    except ValueError:
        flash(_("Minutes and percent must be whole numbers."), "error")
        return redirect(url_for("settings"))
    term = (f.get("term_start") or "").strip()
    if term:
        try:
            term = date.fromisoformat(term).isoformat()
        except ValueError:
            term = ""
    with db() as conn:
        save_settings(conn, {"class_open_before": before, "class_late_minutes": late,
                             "class_min_percent": pct, "term_start": term})
    flash(_("Class attendance settings saved."), "ok")
    return redirect(url_for("settings"))


@app.route("/export/classes.csv")
def export_classes_csv():
    cfg = get_cfg()
    today_ = cfg.now().date()
    start = parse_day(request.args.get("start"), (today_ - timedelta(days=30)).isoformat())
    end = parse_day(request.args.get("end"), today_.isoformat())
    with db() as conn:
        rows = conn.execute(
            "SELECT ca.day, t.start_time, t.end_time, t.room, s.code, s.name AS subject, s.lecturer, "
            "st.student_code, st.name, st.major, st.year, ca.time, ca.status "
            "FROM class_attendance ca JOIN timetable t ON t.id = ca.timetable_id JOIN subjects s ON s.id = t.subject_id "
            "JOIN students st ON st.id = ca.student_id WHERE ca.day BETWEEN ? AND ? "
            "ORDER BY ca.day, t.start_time, s.code, st.name", (start, end)).fetchall()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Date", "Start", "End", "Room", "Subject code", "Subject", "Lecturer", "Student ID", "Name",
                "Major", "Year", "Tap time", "Status"])
    for r in rows:
        w.writerow([r["day"], r["start_time"], r["end_time"], r["room"], r["code"], r["subject"], r["lecturer"] or "",
                    r["student_code"] or "", r["name"], r["major"] or "", r["year"] or "", r["time"] or "",
                    "On time" if r["status"] == "Present" else r["status"]])
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=class-attendance_{start}_{end}.csv"})


# ----- departments (faculties) and their majors -----
@app.route("/departments")
def departments():
    with db() as conn:
        sync_majors(conn)
        depts = conn.execute("SELECT * FROM departments ORDER BY name").fetchall()
        majors = conn.execute(
            "SELECT m.id, m.name, m.department_id, (SELECT COUNT(*) FROM students s WHERE LOWER(s.major) = LOWER(m.name)) "
            "AS students FROM majors m ORDER BY m.name").fetchall()
    by_dept = {d["id"]: [m for m in majors if m["department_id"] == d["id"]] for d in depts}
    loose = [m for m in majors if m["department_id"] not in by_dept]
    return render_template("departments.html", active="departments", depts=depts, by_dept=by_dept,
                           loose=loose, majors=majors)


@app.route("/departments/save", methods=["POST"])
def save_department():
    f = request.form
    name = (f.get("name") or "").strip()[:80]
    if not name:
        flash(_("Department name is required."), "error")
        return redirect(url_for("departments"))
    chat = (f.get("chat_id") or "").strip()[:40] or None
    chosen = [m.strip() for m in f.getlist("majors") if m.strip()]
    chosen += [m.strip()[:80] for m in (f.get("new_majors") or "").split(",") if m.strip()]
    try:
        with db() as conn:
            if (f.get("id") or "").isdigit():
                did = int(f["id"])
                conn.execute("UPDATE departments SET name = ?, chat_id = ? WHERE id = ?", (name, chat, did))
            else:
                conn.execute("INSERT INTO departments (name, chat_id, created_at) VALUES (?, ?, ?)",
                             (name, chat, get_cfg().now().isoformat(timespec="seconds")))
                did = conn.execute("SELECT id FROM departments WHERE name = ?", (name,)).fetchone()["id"]
            conn.execute("UPDATE majors SET department_id = NULL WHERE department_id = ?", (did,))
            for m in chosen:
                ensure_major(conn, m)
                conn.execute("UPDATE majors SET department_id = ? WHERE LOWER(name) = LOWER(?)", (did, m))
    except IntegrityErrors:
        flash(_("Department {d} already exists.", d=name), "error")
        return redirect(url_for("departments"))
    flash(_("Department saved."), "ok")
    return redirect(url_for("departments"))


@app.route("/departments/<int:did>/delete", methods=["POST"])
def delete_department(did):
    with db() as conn:
        conn.execute("UPDATE majors SET department_id = NULL WHERE department_id = ?", (did,))
        conn.execute("UPDATE subjects SET department_id = NULL WHERE department_id = ?", (did,))
        conn.execute("DELETE FROM departments WHERE id = ?", (did,))
    flash(_("Department deleted. Its majors and students are kept."), "ok")
    return redirect(url_for("departments"))


@app.route("/majors/<int:mid>/delete", methods=["POST"])
def delete_major(mid):
    with db() as conn:
        m = conn.execute("SELECT name FROM majors WHERE id = ?", (mid,)).fetchone()
        if m and conn.execute("SELECT 1 FROM students WHERE LOWER(major) = LOWER(?)", (m["name"],)).fetchone():
            flash(_("{m} still has students. Change their major first.", m=m["name"]), "error")
        else:
            conn.execute("DELETE FROM majors WHERE id = ?", (mid,))
            flash(_("Major removed."), "ok")
    return redirect(url_for("departments"))


# ----- my account (admins and lecturers) -----
@app.route("/account")
def account():
    with db() as conn:
        subjects = conn.execute(SUBJ_SELECT + "WHERE s.lecturer_id = ? ORDER BY s.code", (g.user["id"],)).fetchall()
    return render_template("account.html", active="account", subjects=subjects)


# ----- exam eligibility -----
def eligibility_ctx(conn, cfg):
    lid = user_lecturer_id()
    subjects = conn.execute(SUBJ_SELECT + ("WHERE s.lecturer_id = ? " if lid else "") + "ORDER BY s.code",
                            (lid,) if lid else ()).fetchall()
    terms = conn.execute("SELECT * FROM terms ORDER BY start_day DESC").fetchall()
    try:
        term_id = int(request.args.get("term") or 0) or None
    except ValueError:
        term_id = None
    term = current_term(conn, cfg, term_id)
    try:
        sid = int(request.args.get("subject") or 0)
    except ValueError:
        sid = 0
    chosen = [s for s in subjects if s["id"] == sid] or subjects[:1]
    return subjects, terms, term, chosen


@app.route("/reports/eligibility")
def eligibility_report():
    cfg = get_cfg()
    with db() as conn:
        subjects, terms, term, chosen = eligibility_ctx(conn, cfg)
        subj = chosen[0] if chosen else None
        rows = eligibility(conn, cfg, subj, term["id"] if term else None) if subj else []
    return render_template("eligibility.html", active="eligibility", subjects=subjects, terms=terms, term=term,
                           subj=subj, rows=rows, label=subject_label(subj, _) if subj else "",
                           ok=sum(r["eligible"] for r in rows), not_ok=sum(not r["eligible"] for r in rows))


@app.route("/reports/eligibility.xlsx")
def eligibility_xlsx():
    """One sheet per subject (all subjects, or the lecturer's): rate and Eligible / Not eligible."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    cfg = get_cfg()
    min_pct = cfg.int("class_min_percent")
    wb = Workbook()
    wb.remove(wb.active)
    with db() as conn:
        subjects, _terms, term, chosen = eligibility_ctx(conn, cfg)
        todo = chosen if request.args.get("subject") else subjects
        tname = term["name"] if term else _("All classes")
        for subj in todo:
            rows = eligibility(conn, cfg, subj, term["id"] if term else None)
            ws = wb.create_sheet(re.sub(r"[\[\]:*?/\\]", "", subj["code"])[:31] or "Subject")
            ws.append([f"{cfg['school_name']} · Exam eligibility"])
            ws.append([f"{subj['code']} {subj['name']} · {subject_label(subj)} · {tname} · minimum {min_pct}%"])
            ws.append([])
            ws.append(["Student ID", "Name", "Major", "Year", "Classes", "On time", "Late", "Absent", "Excused",
                       "Attendance", "Result"])
            for c in ws[4]:
                c.font = Font(bold=True, color="FFFFFF")
                c.fill = PatternFill("solid", fgColor="3B82F6")
            ws["A1"].font = Font(bold=True, size=14)
            for r in rows:
                st = r["st"]
                ws.append([st["student_code"] or "", st["name"], st["major"] or "", st["year"] or "", r["held"],
                           r["present"], r["late"], r["absent"], r["excused"],
                           (r["pct"] / 100) if r["pct"] is not None else None,
                           "Eligible" if r["eligible"] else "Not eligible"])
                row = ws.max_row
                ws.cell(row, 10).number_format = "0%"
                ws.cell(row, 11).fill = PatternFill("solid", fgColor="DCFCE7" if r["eligible"] else "FEE2E2")
            ws.append([])
            ws.append(["Lecturer:", subj["lecturer"] or "", "", "", "Signature:", "", "", "Date:"])
            for col, w in zip("ABCDEFGHIJK", (12, 28, 24, 6, 9, 9, 7, 8, 9, 11, 13)):
                ws.column_dimensions[col].width = w
            ws.freeze_panes = "A5"
            for c in ws["J"]:
                c.alignment = Alignment(horizontal="right")
    if not wb.sheetnames:
        wb.create_sheet("Empty")
    buf = io.BytesIO()
    wb.save(buf)
    name = f"eligibility_{(term['name'] if term else 'all').replace(' ', '-')}.xlsx"
    return Response(buf.getvalue(), headers={"Content-Disposition": f"attachment; filename={name}"},
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ----- one subject's students: repeaters, electives, exemptions -----
@app.route("/subjects/<int:sid>")
def subject_students(sid):
    with db() as conn:
        subj = conn.execute(SUBJ_SELECT + "WHERE s.id = ?", (sid,)).fetchone()
        if subj is None:
            return redirect(url_for("timetable"))
        students = conn.execute("SELECT * FROM students ORDER BY name").fetchall()
        dmap = dept_map(conn)
        ov = subject_overrides(conn).get(sid, {})
    rows, others = [], []
    for st in students:
        base = in_group(subj, st, dmap)
        mode = ov.get(st["id"])
        if (base and mode != "remove") or mode == "add":
            rows.append({"st": st, "why": "added" if mode == "add" else "group"})
        elif base and mode == "remove":
            rows.append({"st": st, "why": "removed"})
        else:
            others.append(st)
    rows.sort(key=lambda x: (x["why"] == "removed", x["st"]["name"]))
    return render_template("subject_students.html", active="timetable", subj=subj, rows=rows, others=others,
                           label=subject_label(subj, _),
                           n_in=sum(r["why"] != "removed" for r in rows))


@app.route("/subjects/<int:sid>/students", methods=["POST"])
def subject_students_save(sid):
    """mode=add: add students (repeaters / electives); remove: exempt one; reset: back to the group rule."""
    f = request.form
    mode = f.get("mode")
    ids = [int(x) for x in f.getlist("student_id") if x.isdigit()]
    with db() as conn:
        for st_id in ids:
            conn.execute("DELETE FROM subject_students WHERE subject_id = ? AND student_id = ?", (sid, st_id))
            if mode in ("add", "remove"):
                conn.execute("INSERT INTO subject_students (subject_id, student_id, mode) VALUES (?, ?, ?)",
                             (sid, st_id, mode))
    flash(_("Students updated."), "ok")
    return redirect(url_for("subject_students", sid=sid))


# ----- leave / permission (excused absence) -----
@app.route("/students/<int:sid>/leave", methods=["POST"])
def add_leave(sid):
    f = request.form
    first = parse_day(f.get("first_day"), "x")
    last = parse_day(f.get("last_day") or f.get("first_day"), "x")
    back = url_for("student_detail", sid=sid)
    if "x" in (first, last) or last < first:
        flash(_("Choose the first and last day of the leave."), "error")
        return redirect(back)
    reason = (f.get("reason") or "").strip()[:200] or None
    with db() as conn:
        conn.execute("INSERT INTO leaves (student_id, first_day, last_day, reason, created_by, created_at) "
                     "VALUES (?, ?, ?, ?, ?, ?)", (sid, first, last, reason, g.user["username"],
                                                   get_cfg().now().isoformat(timespec="seconds")))
        # classes already counted in that range: Absent -> Excused
        n = conn.execute("UPDATE class_attendance SET status = 'Excused', note = ? WHERE student_id = ? "
                         "AND day BETWEEN ? AND ? AND status = 'Absent'", (reason, sid, first, last)).rowcount
    flash(_("Leave saved. {n} past absence(s) changed to excused.", n=max(n, 0)), "ok")
    return redirect(back)


@app.route("/leaves/<int:lid>/delete", methods=["POST"])
def delete_leave(lid):
    with db() as conn:
        lv = conn.execute("SELECT * FROM leaves WHERE id = ?", (lid,)).fetchone()
        if lv:
            conn.execute("DELETE FROM leaves WHERE id = ?", (lid,))
            conn.execute("UPDATE class_attendance SET status = 'Absent', note = NULL WHERE student_id = ? "
                         "AND day BETWEEN ? AND ? AND status = 'Excused' AND marked_by IS NULL",
                         (lv["student_id"], lv["first_day"], lv["last_day"]))
    flash(_("Leave removed."), "ok")
    return redirect(url_for("student_detail", sid=lv["student_id"]) if lv else url_for("students"))


# ----- terms (semesters) and promoting students -----
@app.route("/terms")
def terms():
    cfg = get_cfg()
    with db() as conn:
        rows = conn.execute("SELECT * FROM terms ORDER BY start_day DESC").fetchall()
        cur = current_term(conn, cfg)
        years = conn.execute("SELECT year, COUNT(*) AS n FROM students WHERE year IS NOT NULL "
                             "GROUP BY year ORDER BY year").fetchall()
    return render_template("terms.html", active="terms", rows=rows, cur=cur, years=years,
                           today=cfg.now().date().isoformat())


@app.route("/terms/save", methods=["POST"])
def save_term():
    f = request.form
    name = (f.get("name") or "").strip()[:80]
    a, b = parse_day(f.get("start_day"), "x"), parse_day(f.get("end_day"), "x")
    if not name or "x" in (a, b) or b < a:
        flash(_("Give the term a name, a start and an end after the start."), "error")
        return redirect(url_for("terms"))
    with db() as conn:
        clash = conn.execute("SELECT name FROM terms WHERE start_day <= ? AND end_day >= ? AND id != ?",
                             (b, a, int(f.get("id") or 0))).fetchone()
        if clash:
            flash(_("These dates overlap with {t}.", t=clash["name"]), "error")
            return redirect(url_for("terms"))
        if (f.get("id") or "").isdigit():
            conn.execute("UPDATE terms SET name = ?, start_day = ?, end_day = ? WHERE id = ?", (name, a, b, int(f["id"])))
        else:
            conn.execute("INSERT INTO terms (name, start_day, end_day, created_at) VALUES (?, ?, ?, ?)",
                         (name, a, b, get_cfg().now().isoformat(timespec="seconds")))
    flash(_("Term saved."), "ok")
    return redirect(url_for("terms"))


@app.route("/terms/<int:tid>/delete", methods=["POST"])
def delete_term(tid):
    with db() as conn:
        conn.execute("DELETE FROM terms WHERE id = ?", (tid,))
    flash(_("Term deleted. Attendance records are kept."), "ok")
    return redirect(url_for("terms"))


@app.route("/students/promote", methods=["POST"])
def promote_students():
    """New academic year: every student moves up one year, except those already in the final year."""
    try:
        final = max(1, min(8, int(request.form.get("final_year") or 4)))
    except ValueError:
        final = 4
    with db() as conn:
        save_settings(conn, {"final_year": final})
        left = conn.execute("SELECT COUNT(*) AS n FROM students WHERE year >= ?", (final,)).fetchone()["n"]
        n = conn.execute("SELECT COUNT(*) AS n FROM students WHERE year IS NOT NULL AND year < ?", (final,)).fetchone()["n"]
        conn.execute("UPDATE students SET year = year + 1 WHERE year IS NOT NULL AND year < ?", (final,))
    flash(_("{n} students moved up one year. {m} are in the final year (Year {f}) and were not changed.",
            n=n, m=left, f=final), "ok")
    return redirect(url_for("terms"))


# ----- student photos (shown on the displays and the class list, against card sharing) -----
def photo_ids(conn):
    return {r["student_id"] for r in conn.execute("SELECT student_id FROM student_photos").fetchall()}


def photo_sig(sid):
    ensure_db()
    return hmac.new(_secret_key.encode(), f"photo:{sid}".encode(), hashlib.sha256).hexdigest()[:20]


def photo_url(sid):
    """Signed URL: public pages and displays can show it, but ids can't be guessed."""
    return url_for("student_photo", sid=sid, sig=photo_sig(sid))


def save_photo(conn, sid, upload):
    from PIL import Image, ImageOps
    import base64
    img = ImageOps.exif_transpose(Image.open(upload.stream)).convert("RGB")
    side = min(img.size)
    left, top = (img.width - side) // 2, max(0, (img.height - side) // 3)  # faces sit high in portraits
    img = img.crop((left, top, left + side, top + side)).resize((320, 320), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=82)
    data = base64.b64encode(buf.getvalue()).decode()
    conn.execute("INSERT INTO student_photos (student_id, data, updated_at) VALUES (?, ?, ?) "
                 "ON CONFLICT (student_id) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at",
                 (sid, data, datetime.now(timezone.utc).isoformat(timespec="seconds")))


@app.route("/photo/<int:sid>/<sig>.jpg")
def student_photo(sid, sig):
    import base64
    if not hmac.compare_digest(sig, photo_sig(sid)):
        return Response(status=404)
    with db() as conn:
        r = conn.execute("SELECT data FROM student_photos WHERE student_id = ?", (sid,)).fetchone()
    if not r:
        return Response(status=404)
    return Response(base64.b64decode(r["data"]), mimetype="image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})


@app.route("/students/<int:sid>/photo/delete", methods=["POST"])
def delete_photo(sid):
    with db() as conn:
        conn.execute("DELETE FROM student_photos WHERE student_id = ?", (sid,))
    flash(_("Photo removed."), "ok")
    return redirect(url_for("student_detail", sid=sid))


# ----- classroom display: /display?room=R201 -----
@app.route("/api/room")
def api_room():
    """The class on now in a room, with counts, for the classroom display."""
    cfg = get_cfg()
    room = normalize_room(request.args.get("room"))
    day = cfg.now().date().isoformat()
    with db() as conn:
        maybe_close_sessions()
        xs = [x for x in sessions_for_day(conn, cfg, day, room=room) if x["state"] in ("live", "upcoming")]
    if not xs:
        return jsonify({"room": room, "session": None})
    x = xs[0]
    c = x["c"]
    return jsonify({"room": room, "session": {
        "code": c["code"], "subject": c["subject"], "start": c["start_time"], "end": c["end_time"],
        "lecturer": c["lecturer"], "state": x["state"], "group": x["group"],
        "present": x["present"], "late": x["late"], "expected": x["expected"],
        "late_after": class_late_after(cfg, c["start_time"])}})


# ----- Telegram bot: students send /me to see their own attendance -----
def bot_reply(cfg, chat_id, text):
    token = cfg.get("telegram_bot_token", "").strip()
    if token:
        try:
            telegram_post(token, chat_id, text, timeout=5)
        except Exception as ex:
            print(f"[bot] {ex}")


def me_text(conn, cfg, st):
    e = html.escape
    term = current_term(conn, cfg)
    subs = student_subjects(conn, cfg, st["id"])
    min_pct = cfg.int("class_min_percent")
    today_ = cfg.now().date().isoformat()
    gate = conn.execute("SELECT check_in, status FROM attendance WHERE student_id = ? AND day = ?",
                        (st["id"], today_)).fetchone()
    lines = [f"<b>{e(st['name'])}</b>" + (f" ({e(st['student_code'])})" if st["student_code"] else ""),
             f"{e(study_label(st))} · {e(term['name']) if term else 'this term'}", ""]
    if subs:
        for x in subs:
            mark = "" if x["pct"] is None else (" · OK" if x["pct"] >= min_pct else f" · BELOW {min_pct}%")
            pct = "—" if x["pct"] is None else f"{x['pct']}%"
            lines.append(f"<b>{e(x['code'])}</b> {e(x['name'])}: {pct} ({x['att']}/{x['held']}"
                         + (f", {x['excused']} excused" if x["excused"] else "") + f"){mark}")
    else:
        lines.append("No class attendance yet this term.")
    lines += ["", f"Today at the gate: {gate['check_in'][:5] + (' (late)' if gate['status'] == 'Late' else '')}"
              if gate else "Today at the gate: not yet"]
    return "\n".join(lines)


@app.route("/api/telegram/<secret>", methods=["POST"])
def api_telegram(secret):
    """Telegram calls this for every message to the bot (set up from Settings -> Telegram)."""
    with db() as conn:
        cfg = load_settings(conn)
        if not hmac.compare_digest(secret, cfg.get("telegram_webhook_secret") or "x"):
            return Response("no\n", status=404)
        upd = request.get_json(silent=True) or {}
        msg = upd.get("message") or {}
        chat = msg.get("chat") or {}
        text = (msg.get("text") or "").strip().split("@")[0].split(" ")[0].lower()
        if chat.get("type") != "private" or not text.startswith("/"):
            return jsonify(ok=True)  # only private chats with the bot
        cid = str(chat.get("id"))
        sts = conn.execute("SELECT * FROM students WHERE chat_id = ?", (cid,)).fetchall()
        if text in ("/me", "/attendance"):
            reply = ("\n\n".join(me_text(conn, cfg, st) for st in sts) if sts else
                     f"This Telegram account isn't linked to a student yet.\nYour chat ID is <code>{cid}</code> - "
                     "give it to the office so they can add it to your student record.")
        else:  # /start, /help, anything else
            hello = f"Hi {html.escape(sts[0]['name'])}! " if sts else ""
            reply = (f"{hello}This is the attendance bot of {html.escape(cfg['school_name'])}.\n"
                     f"Your chat ID is <code>{cid}</code>" + (" (linked)." if sts else
                                                              " - give it to the office to link your student record.")
                     + "\n\nSend /me to see your attendance.")
    bot_reply(cfg, cid, reply)
    return jsonify(ok=True)


@app.route("/settings/telegram-bot", methods=["POST"])
def connect_bot():
    """Point the bot's webhook at this site and register the /me command."""
    cfg = get_cfg()
    token = cfg.get("telegram_bot_token", "").strip()
    if not token:
        flash(_("Add the Telegram bot token first."), "error")
        return redirect(url_for("settings"))
    base = request.url_root.rstrip("/")
    if ON_VERCEL:
        base = "https://" + request.host
    hook = f"{base}/api/telegram/{cfg['telegram_webhook_secret']}"
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/setWebhook",
                          data={"url": hook, "allowed_updates": '["message"]'}, timeout=8)
        requests.post(f"https://api.telegram.org/bot{token}/setMyCommands", timeout=8, json={"commands": [
            {"command": "me", "description": "My attendance"},
            {"command": "start", "description": "Show my chat ID"}]})
        ok = r.ok and r.json().get("ok")
        flash(_("Bot connected. Students can now send /me to the bot.") if ok else
              _("Telegram error: {e}", e=r.text[:200]), "ok" if ok else "error")
    except Exception as ex:
        flash(_("Could not reach Telegram: {e}", e=ex), "error")
    return redirect(url_for("settings"))


# ----- settings -----
@app.route("/settings")
def settings():
    with db() as conn:
        admins = conn.execute("SELECT id, username, created_at, role, full_name FROM admins "
                              "ORDER BY role, id").fetchall()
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
    values = {"telegram_chat_id": (f.get("telegram_chat_id") or "").strip(),
              "notify_group_scans": "1" if f.get("notify_group_scans") else "0"}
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
    role = "lecturer" if request.form.get("role") == "lecturer" else "admin"
    full_name = (request.form.get("full_name") or "").strip()[:80] or None
    if not username or len(pw) < 8:
        flash(_("Username is required and the password must be at least 8 characters."), "error")
        return redirect(url_for("settings"))
    try:
        with db() as conn:
            conn.execute("INSERT INTO admins (username, password_hash, created_at, role, full_name) "
                         "VALUES (?, ?, ?, ?, ?)", (username, generate_password_hash(pw),
                                                    get_cfg().now().isoformat(timespec="seconds"), role, full_name))
        flash(_("Lecturer {u} added. Link them to subjects on the Timetable page.", u=username) if role == "lecturer"
              else _("Admin {u} added.", u=username), "ok")
    except IntegrityErrors:
        flash(_("Username {u} already exists.", u=username), "error")
    return redirect(url_for("settings"))


@app.route("/settings/admins/<int:aid>/delete", methods=["POST"])
def delete_admin(aid):
    if aid == g.admin["id"]:
        flash(_("You can't delete your own account."), "error")
    else:
        with db() as conn:
            conn.execute("UPDATE subjects SET lecturer_id = NULL WHERE lecturer_id = ?", (aid,))
            conn.execute("DELETE FROM admins WHERE id = ?", (aid,))
        flash(_("Account deleted."), "ok")
    return redirect(url_for("settings"))


@app.route("/settings/password", methods=["POST"])
def change_password():
    new = request.form.get("new") or ""
    with db() as conn:
        a = conn.execute("SELECT password_hash FROM admins WHERE id = ?", (g.user["id"],)).fetchone()
        if not check_password_hash(a["password_hash"], request.form.get("current") or ""):
            flash(_("Current password is wrong."), "error")
        elif len(new) < 8:
            flash(_("New password must be at least 8 characters."), "error")
        else:
            conn.execute("UPDATE admins SET password_hash = ? WHERE id = ?",
                         (generate_password_hash(new), g.user["id"]))
            flash(_("Password changed."), "ok")
    return redirect(url_for("settings") if g.admin else url_for("account"))



# ---------------------------------------------------------------------------
# Daily Telegram summary (to the lecturer group)
# ---------------------------------------------------------------------------
EN = lambda text, **kw: text.format(**kw) if kw else text  # noqa: E731  (Telegram messages are English)


def build_summary(cfg, day, dept=None):
    """(HTML message, card) for one day - the whole university, or one department
    (`dept` = {"id", "name"}). None when nobody scanned (no class day) or it's a holiday."""
    with db() as conn:
        if conn.execute("SELECT 1 FROM holidays WHERE day = ?", (day,)).fetchone():
            return None
        rows = conn.execute(
            "SELECT s.name, s.major, s.year, a.check_in, COALESCE(a.status, 'Absent') AS status FROM students s "
            "LEFT JOIN attendance a ON a.student_id = s.id AND a.day = ? "
            "WHERE s.created_at <= ? ORDER BY s.major, s.year, s.name", (day, day + "T99")).fetchall()
        dmap = dept_map(conn)
    if dept:
        rows = [r for r in rows if (dmap.get(mkey(r["major"])) or {}).get("id") == dept["id"]]
    arrived = [r for r in rows if r["status"] != "Absent"]
    if not arrived:
        return None
    e = html.escape
    d = date.fromisoformat(day)
    late = [r for r in rows if r["status"] == "Late"]
    absent = [r for r in rows if r["status"] == "Absent"]
    lines = [f"<b>Daily attendance · {e(dept['name'] if dept else cfg['school_name'])}</b>",
             f"{d:%A}, {d.day} {d:%B %Y}",
             f"Arrived <b>{len(arrived)}/{len(rows)}</b> · On time {len(arrived) - len(late)} · "
             f"Late {len(late)} · Absent {len(absent)}"]
    with db() as conn:
        cl = conn.execute("SELECT COUNT(DISTINCT ca.timetable_id) AS n, COUNT(*) AS seats, "
                          "SUM(CASE WHEN status != 'Absent' THEN 1 ELSE 0 END) AS came "
                          "FROM class_attendance ca JOIN class_closed cc ON cc.timetable_id = ca.timetable_id "
                          "AND cc.day = ca.day WHERE ca.day = ?", (day,)).fetchone()
    if cl and cl["n"] and not dept:
        lines.append(f"Classes so far: {cl['n']} · attendance {round(100 * (cl['came'] or 0) / cl['seats'])}%")
    lines.append("")
    groups = {}
    for r in rows:
        groups.setdefault(group_key(r["major"], r["year"], dmap),
                          (group_label(r["major"], r["year"], {} if dept else dmap, EN), []))[1].append(r)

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
    text = text if len(text) < 4000 else text[:3990] + "…"
    card = ("ontime" if not absent and not late else "info", f"Daily attendance · {dept['name']}" if dept
            else "Daily attendance", f"{d:%A}, {d.day} {d:%B %Y}",
            f"{len(arrived)}/{len(rows)}", f"On time {len(arrived) - len(late)}  ·  Late {len(late)}  ·  Absent {len(absent)}",
            "Summary", "Daily summary")
    return text, card


def send_summary_photo(cfg, token, chat, text, card):
    """Image card with the summary as its caption. Captions max 1024 chars, so a
    long summary goes as the image with the first lines, then the full text."""
    png = card_png(card[0], cfg, *card[1:])
    if png:
        short = len(text) <= 1024
        caption = text if short else "\n".join(text.split("\n")[:3])
        r = telegram_post_photo(token, chat, png, caption, timeout=8)
        if r.ok:
            return telegram_post(token, chat, text, timeout=8) if not short else r
    return telegram_post(token, chat, text, timeout=8)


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
        depts = conn.execute("SELECT id, name, chat_id FROM departments WHERE chat_id IS NOT NULL AND chat_id != '' "
                             "ORDER BY name").fetchall()
        if not token or not (chat or depts):
            return "telegram not set up"
        built = build_summary(cfg, day)
        if built is None:
            if not force:
                save_settings(conn, {"summary_sent_day": day})  # no class today: don't check again
            return "no class"
        sent, errors = 0, []

        def push(chat_id, part):
            nonlocal sent
            try:
                r = send_summary_photo(cfg, token, chat_id, *part)
                if r.ok:
                    sent += 1
                else:
                    errors.append(r.status_code)
            except Exception as ex:
                errors.append(str(ex))

        if chat:  # the whole university to the main channel
            push(chat, built)
        for dp in depts:  # each department's own part to its own group
            part = build_summary(cfg, day, dept=dp)
            if part:
                push(dp["chat_id"].strip(), part)
        if not sent:
            return f"telegram error {errors[0] if errors else ''}".strip()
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
        closed = close_due_sessions()
    except Exception as ex:
        print(f"[class] {ex}")
        closed = 0
    try:
        result = send_daily_summary()
    except Exception as ex:  # never fail the scheduler loudly
        print(f"[summary] {ex}")
        result = "error"
    if closed:
        print(f"[class] {closed} class message(s) sent")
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
            close_due_sessions()
        except Exception as ex:
            print(f"[class] {ex}")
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
    room = normalize_room(request.form.get("room") or request.args.get("room", ""))
    at = offline_time(request.form.get("ts"))
    reply = process_class_scan(uid, room, source=device, at=at) if room else process_scan(uid, source=device, at=at)
    maybe_close_sessions()
    return Response(reply + "\n", mimetype="text/plain")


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
