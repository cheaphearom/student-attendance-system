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
empty a local SQLite file is used. Everything else - school name, Telegram,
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
    class_name     TEXT,
    parent_chat_id TEXT,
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
    "school_name": "My School",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "timezone": "Asia/Phnom_Penh",
    "late_after": "07:30",
    "checkout_after_minutes": "60",
    "scan_cooldown_seconds": "10",
    "telegram_max_wait": "3",
    "serial_port": "",      # local server only (Arduino UNO over USB)
    "serial_baud": "9600",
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


def telegram_notify(cfg, text, parent_chat_id=None, teacher=True):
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
    teacher_id = cfg.get("telegram_chat_id", "").strip()
    if teacher and teacher_id:
        chat_ids.append(teacher_id)
    if parent_chat_id and parent_chat_id.strip() and parent_chat_id.strip() not in chat_ids:
        chat_ids.append(parent_chat_id.strip())
    threads = [threading.Thread(target=_telegram_send_one, daemon=True,
                                args=(token, cid, text, (2, 3) if ON_VERCEL else 10)) for cid in chat_ids]
    for t in threads:
        t.start()
    if ON_VERCEL:
        deadline = time.monotonic() + cfg.float("telegram_max_wait")
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))


def msg_check_in(cfg, st, day, t, late):
    e = html.escape
    code = f" ({e(st['student_code'])})" if st["student_code"] else ""
    status = "⚠️ <b>LATE</b>" if late else "🟢 On time"
    return (f"✅ <b>Check-in</b> — {e(cfg['school_name'])}\n"
            f"👤 {e(st['name'])}{code}\n"
            f"🏫 Class: {e(st['class_name'] or '-')}\n"
            f"🕒 {day} {t}\n"
            f"{status}")


def msg_check_out(cfg, st, day, t, check_in):
    e = html.escape
    code = f" ({e(st['student_code'])})" if st["student_code"] else ""
    return (f"🏠 <b>Check-out</b> — {e(cfg['school_name'])}\n"
            f"👤 {e(st['name'])}{code}\n"
            f"🏫 Class: {e(st['class_name'] or '-')}\n"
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


def process_scan(raw_uid, source="unknown"):
    """Returns the reply line 'RESULT|line1|line2' (without newline)."""
    uid = normalize_uid(raw_uid)
    if not uid:
        return fmt_reply("DENY", "Invalid card", "")
    ensure_db()

    with scan_lock:
        notify = None  # (text, parent_chat_id)
        with db() as conn:
            # Serverless: several instances may handle scans at once.
            conn.lock("scan:" + uid)
            cfg = load_settings(conn)
            ts = cfg.now()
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
                    notify = (msg_check_in(cfg, st, day, hms, late), st["parent_chat_id"])
                elif att["check_out"]:
                    result, reply = "INFO", fmt_reply("INFO", f"Hi {name}", "Done for today")
                else:
                    cin = datetime.combine(ts.date(), datetime.strptime(att["check_in"], "%H:%M:%S").time(), ts.tzinfo)
                    if ts - cin >= timedelta(minutes=cfg.int("checkout_after_minutes")):
                        conn.execute("UPDATE attendance SET check_out = ? WHERE id = ?", (hms, att["id"]))
                        result = "OUT"
                        reply = fmt_reply("OUT", f"Bye {name}", f"OUT {hm}")
                        notify = (msg_check_out(cfg, st, day, hms, att["check_in"][:5]), st["parent_chat_id"])
                    else:
                        result = "INFO"
                        reply = fmt_reply("INFO", f"Hi {name}", f"Already IN {att['check_in'][:5]}")

            conn.execute("INSERT INTO scans (uid, ts, result, source) VALUES (?, ?, ?, ?)",
                         (uid, ts.isoformat(timespec="seconds"), result, source))

    if notify:
        telegram_notify(cfg, *notify)
    print(f"[scan] {hms} {source:<8} {uid:<16} -> {reply}")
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
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{% block title %}Attendance{% endblock %} · {{ school }}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Noto+Sans+Khmer:wght@400;600&display=swap" rel="stylesheet">
<style>
:root{--bg:#f5f6f8;--card:#fff;--ink:#1d2433;--mute:#6b7383;--line:#e3e6eb;--pri:#2457d6;
--ok:#18864b;--okbg:#e3f5ea;--late:#a15c00;--latebg:#fff1d6;--bad:#c0262d;--badbg:#fde5e6;--info:#3d5a99;--infobg:#e6ecf8}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans Khmer","Khmer OS",sans-serif}
a{color:var(--pri);text-decoration:none} a:hover{text-decoration:underline}
header{background:#1d2433;color:#fff}
header .in{max-width:1100px;margin:auto;padding:10px 16px;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
header b{font-size:16px;margin-right:auto}
header a{color:#c9d3ea;padding:4px 2px} header a.on{color:#fff;border-bottom:2px solid #fff}
main{max-width:1100px;margin:auto;padding:16px}
h1{font-size:20px;margin:4px 0 14px} h2{font-size:16px;margin:0 0 10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px;margin-bottom:16px}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:16px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}
.stat .n{font-size:28px;font-weight:600;line-height:1.1} .stat .l{color:var(--mute);font-size:13px}
.stat.ok .n{color:var(--ok)} .stat.late .n{color:var(--late)} .stat.bad .n{color:var(--bad)}
.grid2{display:grid;grid-template-columns:2fr 1fr;gap:16px}
.cols2{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.tw{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
th{color:var(--mute);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.03em}
td.name{white-space:normal}
.pill{display:inline-block;padding:1px 9px;border-radius:99px;font-size:12px;font-weight:600}
.p-Present,.p-IN,.p-OUT{background:var(--okbg);color:var(--ok)}
.p-Late{background:var(--latebg);color:var(--late)}
.p-Absent,.p-DENY{background:var(--badbg);color:var(--bad)}
.p-INFO{background:var(--infobg);color:var(--info)}
form.row{display:flex;gap:8px;flex-wrap:wrap;align-items:end}
form.stack .fld{margin-bottom:10px}
label{display:block;font-size:13px;color:var(--mute);margin-bottom:3px}
input,select{font:inherit;padding:7px 9px;border:1px solid #cbd0d8;border-radius:7px;background:#fff;width:100%}
input[type=checkbox]{width:auto}
.f{flex:1 1 160px}
button,.btn{font:inherit;cursor:pointer;padding:7px 14px;border-radius:7px;border:1px solid var(--pri);background:var(--pri);color:#fff;display:inline-block}
.btn.sec,button.sec{background:#fff;color:var(--pri)} button.danger{background:#fff;color:var(--bad);border-color:var(--bad);padding:3px 10px;font-size:13px}
.flash{padding:9px 12px;border-radius:8px;margin-bottom:12px;background:var(--infobg);color:var(--info)}
.flash.error{background:var(--badbg);color:var(--bad)} .flash.ok{background:var(--okbg);color:var(--ok)}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chip{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:13px;padding:3px 10px;border-radius:99px;border:1px dashed var(--bad);color:var(--bad);background:#fff;cursor:pointer}
.mono{font-family:ui-monospace,Menlo,Consolas,monospace}
.mute{color:var(--mute);font-size:13px}
.hint{color:var(--mute);font-size:12px;margin-top:3px}
.log td{padding:5px 6px;font-size:13px}
@media(max-width:800px){.stats{grid-template-columns:repeat(2,1fr)}.grid2,.cols2{grid-template-columns:1fr}}
</style></head><body>
{% if active %}
<header><div class="in"><b>📇 {{ school }}</b>
<a href="{{ url_for('today') }}" class="{{ 'on' if active=='today' }}">Today</a>
<a href="{{ url_for('history') }}" class="{{ 'on' if active=='history' }}">History</a>
{% if g.get('admin') %}
<a href="{{ url_for('students') }}" class="{{ 'on' if active=='students' }}">Students</a>
<a href="{{ url_for('export') }}" class="{{ 'on' if active=='export' }}">Export</a>
<a href="{{ url_for('settings') }}" class="{{ 'on' if active=='settings' }}">Settings</a>
<a href="{{ url_for('logout') }}">Logout ({{ g.admin.username }})</a>
{% else %}<a href="{{ url_for('login', next=request.path) }}">Admin login</a>{% endif %}</div></header>
{% endif %}
<main>
{% if db_warning %}<div class="flash error">⚠️ {{ db_warning }}</div>{% endif %}
{% for cat, msg in get_flashed_messages(with_categories=true) %}<div class="flash {{ cat }}">{{ msg }}</div>{% endfor %}
{% block body %}{% endblock %}
</main></body></html>""",

"setup.html": """{% extends 'base.html' %}{% block title %}Setup{% endblock %}{% block body %}
<div class="card" style="max-width:420px;margin:40px auto">
<h1>📇 Welcome!</h1><p class="mute">Create the administrator account for the attendance dashboard.
This page is shown only once, until the first admin exists.</p>
<form method="post" class="stack">
<div class="fld"><label>School name</label><input name="school_name" required value="{{ cfg.school_name }}"></div>
<div class="fld"><label>Admin username</label><input name="username" required autocomplete="username" value="admin"></div>
<div class="fld"><label>Password (min. 8 characters)</label><input type="password" name="password" required minlength="8" autocomplete="new-password"></div>
<div class="fld"><label>Repeat password</label><input type="password" name="password2" required minlength="8" autocomplete="new-password"></div>
<button style="width:100%">Create admin &amp; continue</button></form></div>{% endblock %}""",

"login.html": """{% extends 'base.html' %}{% block title %}Login{% endblock %}{% block body %}
<div class="card" style="max-width:360px;margin:60px auto">
<h1>📇 {{ school }}</h1><p class="mute">Attendance dashboard</p>
<form method="post" class="stack">
<div class="fld"><label>Username</label><input name="username" required autofocus autocomplete="username"></div>
<div class="fld"><label>Password</label><input type="password" name="password" required autocomplete="current-password"></div>
<button style="width:100%">Log in</button></form></div>{% endblock %}""",

"report.html": """<div class="stats">
<div class="stat"><div class="n">{{ counts.total }}</div><div class="l">Students</div></div>
<div class="stat ok"><div class="n">{{ counts.present }}</div><div class="l">On time</div></div>
<div class="stat late"><div class="n">{{ counts.late }}</div><div class="l">Late</div></div>
<div class="stat bad"><div class="n">{{ counts.absent }}</div><div class="l">Absent</div></div>
</div>
<div class="card"><h2>Students · {{ day }}</h2><div class="tw"><table>
<tr><th>Name</th><th>ID</th><th>Class</th><th>Check-in</th><th>Check-out</th><th>Status</th></tr>
{% for r in rows %}<tr><td class="name">{{ r.name }}</td><td>{{ r.student_code or '' }}</td><td>{{ r.class_name or '' }}</td>
<td>{{ r.check_in or '–' }}</td><td>{{ r.check_out or '–' }}</td><td><span class="pill p-{{ r.status }}">{{ r.status }}</span></td></tr>
{% else %}<tr><td colspan="6" class="mute">No students yet — <a href="{{ url_for('students') }}">register one</a>.</td></tr>{% endfor %}
</table></div></div>""",

"today.html": """{% extends 'base.html' %}{% block title %}Today{% endblock %}{% block body %}
<h1>Today · {{ day }}</h1>
<div class="grid2"><div>{% include 'report.html' %}</div>
<div>
{% if g.admin %}
<div class="card"><h2>Simulate scan</h2>
<form class="row" method="post" action="{{ url_for('simulate') }}">
<div class="f"><input name="uid" placeholder="Card UID e.g. 31C1BA75" required class="mono"></div><button>Scan</button></form>
{% if last_reply %}<p class="mono mute" style="margin:8px 0 0">→ {{ last_reply }}</p>{% endif %}</div>
<div class="card"><h2>Telegram</h2>
<form method="post" action="{{ url_for('test_telegram') }}"><button class="sec">Send test message</button></form>
<p class="mute" style="margin:8px 0 0">{% if tg_ok %}Bot configured.{% else %}Not configured — add the bot token and chat ID in <a href="{{ url_for('settings') }}">Settings</a>.{% endif %}
{% if serial_text %}<br>Serial: {{ serial_text }}{% endif %}</p></div>
{% endif %}
<div class="card"><h2>Live scan log <span class="mute" id="upd"></span></h2>
<div class="tw"><table class="log" id="log"><tr><td class="mute">Loading…</td></tr></table></div></div>
</div></div>
<script>
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function refresh(){
  try{
    const r = await fetch('{{ url_for('api_scans') }}', {cache:'no-store'});
    if(!r.ok) throw 0;
    const data = await r.json();
    document.getElementById('log').innerHTML = data.length ? data.map(s =>
      `<tr><td>${esc(s.time)}</td><td><span class="pill p-${esc(s.result)}">${esc(s.result)}</span></td>
       <td>${s.name ? esc(s.name) : (s.uid ? `<span class="mono">${esc(s.uid)}</span>` : '<span class="mute">Unknown card</span>')}
       ${s.registered || !s.uid ? '' : `<br><a href="{{ url_for('students') }}?uid=${encodeURIComponent(s.uid)}">Register this card →</a>`}</td>
       <td class="mute">${esc(s.source)}</td></tr>`).join('') : '<tr><td class="mute">No scans yet today.</td></tr>';
    document.getElementById('upd').textContent = '· updated ' + new Date().toLocaleTimeString();
  }catch(e){ document.getElementById('upd').textContent = '· offline'; }
}
refresh(); setInterval(refresh, 8000);
</script>{% endblock %}""",

"students.html": """{% extends 'base.html' %}{% block title %}Students{% endblock %}{% block body %}
<h1>Students</h1>
<div class="card"><h2>{{ 'Edit student' if edit else 'Register student' }}</h2>
{% if unknown %}<p class="mute" style="margin:0 0 6px">Recently scanned unregistered cards (click to fill):</p>
<div class="chips" style="margin-bottom:12px">{% for u in unknown %}
<button type="button" class="chip" onclick="document.getElementById('uid').value='{{ u.uid }}';document.getElementById('name').focus()" title="last seen {{ u.last }}">{{ u.uid }}</button>{% endfor %}</div>{% endif %}
<form class="row" method="post" action="{{ url_for('save_student') }}">
<input type="hidden" name="id" value="{{ edit.id if edit else '' }}">
<div class="f"><label>Card UID *</label><input id="uid" name="uid" class="mono" required value="{{ edit.uid if edit else prefill }}" placeholder="31C1BA75"></div>
<div class="f"><label>Name *</label><input id="name" name="name" required value="{{ edit.name if edit else '' }}"></div>
<div class="f"><label>Student ID</label><input name="student_code" value="{{ edit.student_code or '' if edit else '' }}"></div>
<div class="f"><label>Class</label><input name="class_name" value="{{ edit.class_name or '' if edit else '' }}"></div>
<div class="f"><label>Parent Telegram chat ID</label><input name="parent_chat_id" value="{{ edit.parent_chat_id or '' if edit else '' }}" placeholder="optional"></div>
<div><button>{{ 'Save' if edit else 'Register' }}</button>{% if edit %} <a class="btn sec" href="{{ url_for('students') }}">Cancel</a>{% endif %}</div>
</form></div>
<div class="card"><h2>All students ({{ rows|length }})</h2><div class="tw"><table>
<tr><th>UID</th><th>Name</th><th>ID</th><th>Class</th><th>Parent chat</th><th></th></tr>
{% for s in rows %}<tr><td class="mono">{{ s.uid }}</td><td class="name">{{ s.name }}</td><td>{{ s.student_code or '' }}</td>
<td>{{ s.class_name or '' }}</td><td class="mono">{{ s.parent_chat_id or '' }}</td>
<td><a href="{{ url_for('students', edit=s.id) }}">Edit</a>
<form method="post" action="{{ url_for('delete_student', sid=s.id) }}" style="display:inline" onsubmit="return confirm('Delete {{ s.name|e }} and their attendance records?')">
<button class="danger">Delete</button></form></td></tr>
{% else %}<tr><td colspan="6" class="mute">No students yet.</td></tr>{% endfor %}
</table></div></div>{% endblock %}""",

"history.html": """{% extends 'base.html' %}{% block title %}History{% endblock %}{% block body %}
<h1>History</h1>
<div class="card"><form class="row" method="get">
<div class="f" style="flex:0 1 220px"><label>Date</label><input type="date" name="date" value="{{ day }}"></div>
<button>Show</button>
{% if g.admin %}<a class="btn sec" href="{{ url_for('export_csv', start=day, end=day) }}">Download CSV</a>{% endif %}</form></div>
{% include 'report.html' %}{% endblock %}""",

"export.html": """{% extends 'base.html' %}{% block title %}Export{% endblock %}{% block body %}
<h1>Export CSV</h1>
<div class="card"><form class="row" method="get" action="{{ url_for('export_csv') }}">
<div class="f" style="flex:0 1 200px"><label>From</label><input type="date" name="start" value="{{ start }}" required></div>
<div class="f" style="flex:0 1 200px"><label>To</label><input type="date" name="end" value="{{ end }}" required></div>
<button>Download CSV</button></form>
<p class="mute">UTF-8 with BOM — opens directly in Excel with Khmer names intact. Absent students are included for each day.</p></div>
{% endblock %}""",

"settings.html": """{% extends 'base.html' %}{% block title %}Settings{% endblock %}{% block body %}
<h1>Settings</h1>
<div class="cols2">
<div>
<div class="card"><h2>School &amp; rules</h2>
<form method="post" action="{{ url_for('save_general') }}" class="stack">
<div class="fld"><label>School name</label><input name="school_name" required value="{{ cfg.school_name }}"></div>
<div class="fld"><label>Time zone</label><input name="timezone" required value="{{ cfg.timezone }}"><div class="hint">IANA name, e.g. Asia/Phnom_Penh</div></div>
<div class="fld"><label>Late after (HH:MM)</label><input name="late_after" required pattern="[0-2]?[0-9]:[0-5][0-9]" value="{{ cfg.late_after }}"></div>
<div class="fld"><label>Minimum minutes before check-out</label><input type="number" min="0" max="1440" name="checkout_after_minutes" value="{{ cfg.checkout_after_minutes }}"></div>
<div class="fld"><label>Ignore repeat taps within (seconds)</label><input type="number" min="0" max="3600" name="scan_cooldown_seconds" value="{{ cfg.scan_cooldown_seconds }}"></div>
<button>Save</button></form></div>

<div class="card"><h2>Telegram</h2>
<form method="post" action="{{ url_for('save_telegram') }}" class="stack">
<div class="fld"><label>Bot token</label><input type="password" name="telegram_bot_token" autocomplete="off"
 placeholder="{{ 'Saved (…' ~ cfg.telegram_bot_token[-4:] ~ ') — leave empty to keep' if cfg.telegram_bot_token else '123456789:AAH…' }}">
<div class="hint">From @BotFather. {% if cfg.telegram_bot_token %}<label style="display:inline"><input type="checkbox" name="clear_token" value="1"> remove saved token</label>{% endif %}</div></div>
<div class="fld"><label>Teacher / class group chat ID</label><input name="telegram_chat_id" value="{{ cfg.telegram_chat_id }}" placeholder="-1001234567890"></div>
<button>Save</button></form>
<form method="post" action="{{ url_for('test_telegram') }}" style="margin-top:8px"><button class="sec">Send test message</button></form></div>
</div>

<div>
<div class="card"><h2>Device API key</h2>
<p class="mute" style="margin-top:0">Put this in <span class="mono">API_KEY</span> in the ESP32 sketch, and use it with <span class="mono">bridge.py --key</span> for the Arduino UNO.</p>
<form method="post" action="{{ url_for('save_device_key') }}" class="stack">
<div class="fld"><input id="apikey" name="device_api_key" class="mono" required minlength="8" value="{{ cfg.device_api_key }}"></div>
<button type="button" class="sec" onclick="document.getElementById('apikey').value=Array.from(crypto.getRandomValues(new Uint8Array(18)),b=>'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789'[b%56]).join('')">Generate new</button>
<button onclick="return confirm('Devices using the old key will stop working until you update them. Save?')">Save</button></form></div>

<div class="card"><h2>Admin accounts</h2>
<div class="tw"><table><tr><th>Username</th><th>Created</th><th></th></tr>
{% for a in admins %}<tr><td>{{ a.username }}{% if a.id == g.admin.id %} <span class="mute">(you)</span>{% endif %}</td><td class="mute">{{ a.created_at[:10] }}</td>
<td>{% if a.id != g.admin.id %}<form method="post" action="{{ url_for('delete_admin', aid=a.id) }}" onsubmit="return confirm('Delete admin {{ a.username|e }}?')"><button class="danger">Delete</button></form>{% endif %}</td></tr>{% endfor %}
</table></div>
<h2 style="margin-top:14px">Add admin</h2>
<form method="post" action="{{ url_for('add_admin') }}" class="row">
<div class="f"><input name="username" placeholder="username" required autocomplete="off"></div>
<div class="f"><input type="password" name="password" placeholder="password (min. 8)" required minlength="8" autocomplete="new-password"></div>
<button>Add</button></form>
<h2 style="margin-top:14px">Change my password</h2>
<form method="post" action="{{ url_for('change_password') }}" class="stack">
<div class="fld"><input type="password" name="current" placeholder="current password" required autocomplete="current-password"></div>
<div class="fld"><input type="password" name="new" placeholder="new password (min. 8)" required minlength="8" autocomplete="new-password"></div>
<button>Change password</button></form></div>

{% if not on_vercel %}<div class="card"><h2>Arduino UNO (local server only)</h2>
<form method="post" action="{{ url_for('save_serial') }}" class="stack">
<div class="fld"><label>Serial port</label><input name="serial_port" value="{{ cfg.serial_port }}" placeholder="COM3 or /dev/ttyUSB0 (empty = off)"></div>
<div class="fld"><label>Baud</label><input type="number" name="serial_baud" value="{{ cfg.serial_baud }}"></div>
<button>Save</button><div class="hint">Restart <span class="mono">python app.py</span> to apply.</div></form></div>{% endif %}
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
PUBLIC_ENDPOINTS = {"login", "logout", "setup", "api_scan", "api_ping", "static",
                    "today", "history", "api_scans"}


@app.before_request
def load_user():
    g.admin = None
    if request.endpoint in ("api_scan", "api_ping"):
        return  # devices: no session / settings needed here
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
        warn = ("DATABASE_URL is not set: data is stored in a temporary file and WILL BE LOST. "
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
            "SELECT s.id, s.name, s.student_code, s.class_name, a.check_in, a.check_out, "
            "COALESCE(a.status, 'Absent') AS status FROM students s "
            "LEFT JOIN attendance a ON a.student_id = s.id AND a.day = ? "
            "ORDER BY s.class_name, s.name", (day,)).fetchall()
    counts = {"total": len(rows),
              "present": sum(r["status"] == "Present" for r in rows),
              "late": sum(r["status"] == "Late" for r in rows),
              "absent": sum(r["status"] == "Absent" for r in rows)}
    return rows, counts


def safe_next(nxt):
    return nxt if nxt and nxt.startswith("/") and not nxt.startswith("//") else url_for("today")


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
            flash("Username is required and the password must be at least 8 characters.", "error")
        elif pw != f.get("password2"):
            flash("Passwords do not match.", "error")
        else:
            with db() as conn:
                conn.lock("admin-setup")
                if conn.execute("SELECT 1 FROM admins LIMIT 1").fetchone():
                    return redirect(url_for("login"))  # someone finished setup first
                conn.execute("INSERT INTO admins (username, password_hash, created_at) VALUES (?, ?, ?)",
                             (username, generate_password_hash(pw), get_cfg().now().isoformat(timespec="seconds")))
                save_settings(conn, {"school_name": (f.get("school_name") or "").strip() or "My School"})
                aid = conn.execute("SELECT id FROM admins WHERE username = ?", (username,)).fetchone()["id"]
            session.clear()
            session["admin_id"] = aid
            flash("Admin account created. Next: add Telegram details and copy the device API key.", "ok")
            return redirect(url_for("settings"))
    return render_template("setup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        with db() as conn:
            a = conn.execute("SELECT id, password_hash FROM admins WHERE username = ?", (username,)).fetchone()
        if a and check_password_hash(a["password_hash"], request.form.get("password") or ""):
            session.clear()
            session["admin_id"] = a["id"]
            return redirect(safe_next(request.args.get("next")))
        time.sleep(0.5)  # slow down guessing
        flash("Wrong username or password.", "error")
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
    rows, counts = day_report(day)
    serial_text = ""
    if serial_status["enabled"]:
        serial_text = f"{serial_status['port']} " + ("connected" if serial_status["connected"]
                                                     else f"not connected ({serial_status['error'] or 'waiting'})")
    return render_template("today.html", active="today", day=day, rows=rows, counts=counts,
                           tg_ok=bool(cfg.get("telegram_bot_token") and cfg.get("telegram_chat_id")),
                           serial_text=serial_text, last_reply=session.pop("last_reply", None))


@app.route("/api/scans")
def api_scans():
    day = get_cfg().now().date().isoformat()
    with db() as conn:
        rows = conn.execute(
            "SELECT sc.uid, sc.ts, sc.result, sc.source, st.name FROM scans sc "
            "LEFT JOIN students st ON st.uid = sc.uid WHERE sc.ts LIKE ? "
            "ORDER BY sc.id DESC LIMIT 30", (day + "%",)).fetchall()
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
        flash("Add the Telegram bot token and chat ID in Settings first.", "error")
        return redirect(url_for("settings"))
    try:
        r = telegram_post(token, chat_id,
                          f"🔔 <b>Test message</b> — {html.escape(cfg['school_name'])}\n"
                          f"Attendance bot is working! 🕒 {cfg.now():%Y-%m-%d %H:%M:%S}")
        if r.ok:
            flash("Test message sent ✔", "ok")
        else:
            try:
                desc = r.json().get("description", r.text)
            except ValueError:
                desc = r.text
            flash(f"Telegram error {r.status_code}: {desc[:200]}", "error")
    except Exception as e:
        flash(f"Could not reach Telegram: {e}", "error")
    return redirect(back)


# ----- students -----
@app.route("/students")
def students():
    with db() as conn:
        rows = conn.execute("SELECT * FROM students ORDER BY class_name, name").fetchall()
        unknown = conn.execute(
            "SELECT uid, MAX(ts) AS last FROM scans WHERE uid NOT IN (SELECT uid FROM students) "
            "GROUP BY uid ORDER BY last DESC LIMIT 12").fetchall()
        edit = None
        if (request.args.get("edit") or "").isdigit():
            edit = conn.execute("SELECT * FROM students WHERE id = ?", (int(request.args["edit"]),)).fetchone()
    return render_template("students.html", active="students", rows=rows, edit=edit,
                           unknown=unknown, prefill=normalize_uid(request.args.get("uid", "")))


@app.route("/students/save", methods=["POST"])
def save_student():
    f = request.form
    uid = normalize_uid(f.get("uid"))
    name = (f.get("name") or "").strip()
    if not uid or not name:
        flash("UID and name are required.", "error")
        return redirect(url_for("students"))
    vals = (uid, (f.get("student_code") or "").strip(), name,
            (f.get("class_name") or "").strip(), (f.get("parent_chat_id") or "").strip())
    try:
        with db() as conn:
            if (f.get("id") or "").isdigit():
                conn.execute("UPDATE students SET uid=?, student_code=?, name=?, class_name=?, "
                             "parent_chat_id=? WHERE id=?", vals + (int(f["id"]),))
                flash(f"Updated {name}.", "ok")
            else:
                conn.execute("INSERT INTO students (uid, student_code, name, class_name, parent_chat_id, "
                             "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                             vals + (get_cfg().now().isoformat(timespec="seconds"),))
                flash(f"Registered {name} ({uid}).", "ok")
    except IntegrityErrors:
        flash(f"Card {uid} is already registered to another student.", "error")
    return redirect(url_for("students"))


@app.route("/students/<int:sid>/delete", methods=["POST"])
def delete_student(sid):
    with db() as conn:
        conn.execute("DELETE FROM students WHERE id = ?", (sid,))
    flash("Student deleted.", "ok")
    return redirect(url_for("students"))


# ----- history / export -----
@app.route("/history")
def history():
    day = parse_day(request.args.get("date"))
    rows, counts = day_report(day)
    return render_template("history.html", active="history", day=day, rows=rows, counts=counts)


@app.route("/export")
def export():
    today_ = get_cfg().now().date()
    return render_template("export.html", active="export",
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
        studs = conn.execute("SELECT * FROM students ORDER BY class_name, name").fetchall()
        att = {(r["student_id"], r["day"]): r for r in conn.execute(
            "SELECT * FROM attendance WHERE day BETWEEN ? AND ?",
            (start.isoformat(), end.isoformat())).fetchall()}

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Student ID", "Name", "Class", "Card UID", "Check-in", "Check-out", "Status"])
    d = start
    while d <= end:
        ds = d.isoformat()
        for s in studs:
            a = att.get((s["id"], ds))
            w.writerow([ds, s["student_code"] or "", s["name"], s["class_name"] or "", s["uid"],
                        a["check_in"] if a else "", (a["check_out"] or "") if a else "",
                        a["status"] if a else "Absent"])
        d += timedelta(days=1)

    data = buf.getvalue().encode("utf-8-sig")  # BOM so Excel detects UTF-8 (Khmer)
    return Response(data, mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="attendance_{start}_{end}.csv"'})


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
        flash("Unknown time zone. Use an IANA name like Asia/Phnom_Penh.", "error")
        return redirect(url_for("settings"))
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", (f.get("late_after") or "").strip())
    if not m:
        flash("Late-after time must be HH:MM, e.g. 07:30.", "error")
        return redirect(url_for("settings"))
    try:
        checkout = max(0, int(f.get("checkout_after_minutes") or 0))
        cooldown = max(0, int(f.get("scan_cooldown_seconds") or 0))
    except ValueError:
        flash("Minutes and seconds must be whole numbers.", "error")
        return redirect(url_for("settings"))
    with db() as conn:
        save_settings(conn, {
            "school_name": (f.get("school_name") or "").strip() or "My School",
            "timezone": f["timezone"].strip(),
            "late_after": f"{int(m.group(1)):02d}:{m.group(2)}",
            "checkout_after_minutes": checkout,
            "scan_cooldown_seconds": cooldown,
        })
    flash("Settings saved.", "ok")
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
    flash("Telegram settings saved.", "ok")
    return redirect(url_for("settings"))


@app.route("/settings/device-key", methods=["POST"])
def save_device_key():
    key = (request.form.get("device_api_key") or "").strip()
    if len(key) < 8 or not re.fullmatch(r"[A-Za-z0-9_\-]+", key):
        flash("API key must be at least 8 characters: letters, digits, - or _.", "error")
        return redirect(url_for("settings"))
    with db() as conn:
        save_settings(conn, {"device_api_key": key})
    flash("Device API key saved. Update it on your ESP32 / bridge.", "ok")
    return redirect(url_for("settings"))


@app.route("/settings/serial", methods=["POST"])
def save_serial():
    try:
        baud = int(request.form.get("serial_baud") or 9600)
    except ValueError:
        baud = 9600
    with db() as conn:
        save_settings(conn, {"serial_port": (request.form.get("serial_port") or "").strip(), "serial_baud": baud})
    flash("Serial settings saved. Restart python app.py to apply.", "ok")
    return redirect(url_for("settings"))


@app.route("/settings/admins/add", methods=["POST"])
def add_admin():
    username = (request.form.get("username") or "").strip()
    pw = request.form.get("password") or ""
    if not username or len(pw) < 8:
        flash("Username is required and the password must be at least 8 characters.", "error")
        return redirect(url_for("settings"))
    try:
        with db() as conn:
            conn.execute("INSERT INTO admins (username, password_hash, created_at) VALUES (?, ?, ?)",
                         (username, generate_password_hash(pw), get_cfg().now().isoformat(timespec="seconds")))
        flash(f"Admin {username} added.", "ok")
    except IntegrityErrors:
        flash(f"Username {username} already exists.", "error")
    return redirect(url_for("settings"))


@app.route("/settings/admins/<int:aid>/delete", methods=["POST"])
def delete_admin(aid):
    if aid == g.admin["id"]:
        flash("You can't delete your own account.", "error")
    else:
        with db() as conn:
            conn.execute("DELETE FROM admins WHERE id = ?", (aid,))
        flash("Admin deleted.", "ok")
    return redirect(url_for("settings"))


@app.route("/settings/password", methods=["POST"])
def change_password():
    new = request.form.get("new") or ""
    with db() as conn:
        a = conn.execute("SELECT password_hash FROM admins WHERE id = ?", (g.admin["id"],)).fetchone()
        if not check_password_hash(a["password_hash"], request.form.get("current") or ""):
            flash("Current password is wrong.", "error")
        elif len(new) < 8:
            flash("New password must be at least 8 characters.", "error")
        else:
            conn.execute("UPDATE admins SET password_hash = ? WHERE id = ?",
                         (generate_password_hash(new), g.admin["id"]))
            flash("Password changed.", "ok")
    return redirect(url_for("settings"))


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
    return Response(process_scan(uid, source=device) + "\n", mimetype="text/plain")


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
    print(f"   Dashboard: http://localhost:{port}" + ("" if has_admin else "  -> first visit creates the admin account"))
    print(f"   Devices:   http://<this-PC-IP>:{port}/api/scan")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
