"""
RFID Student Attendance System - Flask server
=============================================

Receives RFID scans from:
  * Arduino UNO over USB serial (line "UID:31C1BA75\\n", reply "RESULT|line1|line2\\n")
  * ESP32 over Wi-Fi (POST /api/scan, form fields uid + device, header X-API-Key)

Records attendance in SQLite, sends Telegram notifications, and serves a
password-protected web dashboard.

Run:  python app.py
"""

import csv
import hashlib
import hmac
import html
import io
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

import requests
from flask import (Flask, Response, flash, jsonify, redirect, render_template,
                   request, session, url_for)
from jinja2 import DictLoader

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------------------
# Configuration (.env file + environment variables)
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


def env(name, default=""):
    return os.environ.get(name, default).strip()


def env_int(name, default):
    try:
        return int(env(name, str(default)))
    except ValueError:
        return default


SCHOOL_NAME = env("SCHOOL_NAME", "My School")
TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = env("TELEGRAM_CHAT_ID")
ADMIN_PASSWORD = env("ADMIN_PASSWORD", "admin123")
DEVICE_API_KEY = env("DEVICE_API_KEY", "change-me")
TIMEZONE = env("TIMEZONE", "Asia/Phnom_Penh")
LATE_AFTER = env("LATE_AFTER", "07:30")
CHECKOUT_AFTER_MINUTES = env_int("CHECKOUT_AFTER_MINUTES", 60)
SCAN_COOLDOWN_SECONDS = env_int("SCAN_COOLDOWN_SECONDS", 10)
SERIAL_PORT = env("SERIAL_PORT")
SERIAL_BAUD = env_int("SERIAL_BAUD", 9600)
PORT = env_int("PORT", 5000)
TELEGRAM_MAX_WAIT = float(env("TELEGRAM_MAX_WAIT", "3") or 3)
ON_VERCEL = bool(os.environ.get("VERCEL"))
# Neon (via the Vercel Marketplace) sets DATABASE_URL. Empty = local SQLite file.
DATABASE_URL = env("DATABASE_URL") or env("POSTGRES_URL")
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
DB_PATH = env("DB_PATH", "/tmp/attendance.db" if ON_VERCEL else os.path.join(BASE_DIR, "attendance.db"))
# Sessions must survive across serverless instances, so never use a random key
# there. Set SECRET_KEY; otherwise derive a stable one from the other secrets.
SECRET_KEY = env("SECRET_KEY") or hashlib.sha256(
    f"attendance|{ADMIN_PASSWORD}|{DEVICE_API_KEY}".encode()).hexdigest()

try:
    TZ = ZoneInfo(TIMEZONE)
except Exception:  # unknown zone or missing tzdata
    print(f"[config] Unknown TIMEZONE '{TIMEZONE}', falling back to UTC+7")
    from datetime import timezone
    TZ = timezone(timedelta(hours=7))

try:
    _h, _m = LATE_AFTER.split(":")
    LATE_AFTER_HM = f"{int(_h):02d}:{int(_m):02d}"
except ValueError:
    LATE_AFTER_HM = "07:30"


def now():
    return datetime.now(TZ)


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
SCHEMA_SQLITE = """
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

# Same schema for Postgres (Neon). Dates/times stay TEXT so both backends behave identically.
SCHEMA_PG = (SCHEMA_SQLITE
             .replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY"))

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
        raw.close()
        raise
    raw.close()


def init_db():
    with db() as conn:
        if USE_PG:
            conn.raw.execute("SELECT pg_advisory_xact_lock(424242)")  # avoid concurrent DDL on cold starts
            for stmt in SCHEMA_PG.split(";"):
                if stmt.strip():
                    conn.raw.execute(stmt)
        else:
            conn.raw.executescript(SCHEMA_SQLITE)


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
# Telegram (never blocks the scan, never crashes)
# ---------------------------------------------------------------------------
def _telegram_send_one(chat_id, text, timeout):
    try:
        r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage", data={
            "chat_id": chat_id, "text": text,
            "parse_mode": "HTML", "disable_web_page_preview": "true",
        }, timeout=timeout)
        if r.status_code != 200:
            print(f"[telegram] {chat_id}: HTTP {r.status_code} {r.text[:200]}")
    except Exception as e:
        print(f"[telegram] {chat_id}: {e}")


def telegram_notify(text, parent_chat_id=None, teacher=True):
    """Fire-and-forget. Never raises.

    Local server: pure background threads, the scan reply is never delayed.
    Vercel: there is no long-lived process, and threads may be frozen once the
    response is sent, so we send in parallel threads and wait at most
    TELEGRAM_MAX_WAIT seconds before replying (usually ~0.3 s).
    """
    if not TELEGRAM_BOT_TOKEN:
        return
    chat_ids = []
    if teacher and TELEGRAM_CHAT_ID:
        chat_ids.append(TELEGRAM_CHAT_ID)
    if parent_chat_id and parent_chat_id.strip() and parent_chat_id.strip() not in chat_ids:
        chat_ids.append(parent_chat_id.strip())
    threads = [threading.Thread(target=_telegram_send_one, daemon=True,
                                args=(cid, text, (2, 3) if ON_VERCEL else 10)) for cid in chat_ids]
    for t in threads:
        t.start()
    if ON_VERCEL:
        deadline = time.monotonic() + TELEGRAM_MAX_WAIT
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))


def msg_check_in(st, day, t, late):
    e = html.escape
    code = f" ({e(st['student_code'])})" if st["student_code"] else ""
    status = "⚠️ <b>LATE</b>" if late else "🟢 On time"
    return (f"✅ <b>Check-in</b> — {e(SCHOOL_NAME)}\n"
            f"👤 {e(st['name'])}{code}\n"
            f"🏫 Class: {e(st['class_name'] or '-')}\n"
            f"🕒 {day} {t}\n"
            f"{status}")


def msg_check_out(st, day, t, check_in):
    e = html.escape
    code = f" ({e(st['student_code'])})" if st["student_code"] else ""
    return (f"🏠 <b>Check-out</b> — {e(SCHOOL_NAME)}\n"
            f"👤 {e(st['name'])}{code}\n"
            f"🏫 Class: {e(st['class_name'] or '-')}\n"
            f"🕒 {day} {t}\n"
            f"Arrived at {check_in}")


def msg_unknown(uid, day, t):
    return (f"🚫 <b>Unknown card scanned</b> — {html.escape(SCHOOL_NAME)}\n"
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

    with scan_lock:
        ts = now()
        day = ts.strftime("%Y-%m-%d")
        hm = ts.strftime("%H:%M")
        hms = ts.strftime("%H:%M:%S")
        notify = None  # (text, parent_chat_id, teacher)

        with db() as conn:
            if USE_PG:
                # Serverless: several instances may handle scans at once.
                # Serialize per card UID for the duration of this transaction.
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (uid,))
            st = conn.execute("SELECT * FROM students WHERE uid = ?", (uid,)).fetchone()

            if st is None:
                result, reply = "DENY", fmt_reply("DENY", "Unknown card", uid)
                notify = (msg_unknown(uid, day, hms), None, True)
            else:
                name = lcd_name(st["name"])
                last = conn.execute(
                    "SELECT ts FROM scans WHERE uid = ? AND result != 'DENY' "
                    "ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
                recent = False
                if last:
                    try:
                        age = (ts - datetime.fromisoformat(last["ts"])).total_seconds()
                        recent = 0 <= age < SCAN_COOLDOWN_SECONDS
                    except ValueError:
                        pass

                att = conn.execute(
                    "SELECT * FROM attendance WHERE student_id = ? AND day = ?",
                    (st["id"], day)).fetchone()

                if recent:
                    result, reply = "INFO", fmt_reply("INFO", f"Hi {name}", "Already scanned")
                elif att is None or not att["check_in"]:
                    late = hm > LATE_AFTER_HM
                    status = "Late" if late else "Present"
                    conn.execute(
                        "INSERT INTO attendance (student_id, day, check_in, status) "
                        "VALUES (?, ?, ?, ?) ON CONFLICT(student_id, day) DO UPDATE "
                        "SET check_in = excluded.check_in, status = excluded.status",
                        (st["id"], day, hms, status))
                    result = "IN"
                    reply = fmt_reply("IN", f"Hi {name}", f"IN {hm} {'LATE' if late else 'OK'}")
                    notify = (msg_check_in(st, day, hms, late), st["parent_chat_id"], True)
                elif att["check_out"]:
                    result, reply = "INFO", fmt_reply("INFO", f"Hi {name}", "Done for today")
                else:
                    cin = datetime.combine(ts.date(), datetime.strptime(att["check_in"], "%H:%M:%S").time(), TZ)
                    if ts - cin >= timedelta(minutes=CHECKOUT_AFTER_MINUTES):
                        conn.execute("UPDATE attendance SET check_out = ? WHERE id = ?", (hms, att["id"]))
                        result = "OUT"
                        reply = fmt_reply("OUT", f"Bye {name}", f"OUT {hm}")
                        notify = (msg_check_out(st, day, hms, att["check_in"][:5]), st["parent_chat_id"], True)
                    else:
                        result = "INFO"
                        reply = fmt_reply("INFO", f"Hi {name}", f"Already IN {att['check_in'][:5]}")

            conn.execute("INSERT INTO scans (uid, ts, result, source) VALUES (?, ?, ?, ?)",
                         (uid, ts.isoformat(timespec="seconds"), result, source))

    if notify:
        telegram_notify(*notify)
    print(f"[scan] {hms} {source:<8} {uid:<16} -> {reply}")
    return reply


# ---------------------------------------------------------------------------
# Serial bridge for Arduino UNO
# ---------------------------------------------------------------------------
serial_status = {"enabled": bool(SERIAL_PORT), "connected": False, "error": ""}


def serial_worker():
    try:
        import serial  # pyserial
    except ImportError:
        serial_status["error"] = "pyserial not installed"
        print("[serial] pyserial is not installed: pip install pyserial")
        return

    while True:
        try:
            print(f"[serial] opening {SERIAL_PORT} @ {SERIAL_BAUD}")
            with serial.Serial(SERIAL_PORT, SERIAL_BAUD, timeout=1) as ser:
                serial_status.update(connected=True, error="")
                time.sleep(2)  # UNO resets when the port opens
                ser.reset_input_buffer()
                print(f"[serial] connected to {SERIAL_PORT}")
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
label{display:block;font-size:13px;color:var(--mute);margin-bottom:3px}
input,select{font:inherit;padding:7px 9px;border:1px solid #cbd0d8;border-radius:7px;background:#fff;width:100%}
.f{flex:1 1 160px}
button,.btn{font:inherit;cursor:pointer;padding:7px 14px;border-radius:7px;border:1px solid var(--pri);background:var(--pri);color:#fff;display:inline-block}
.btn.sec,button.sec{background:#fff;color:var(--pri)} button.danger{background:#fff;color:var(--bad);border-color:var(--bad);padding:3px 10px;font-size:13px}
.flash{padding:9px 12px;border-radius:8px;margin-bottom:12px;background:var(--infobg);color:var(--info)}
.flash.error{background:var(--badbg);color:var(--bad)} .flash.ok{background:var(--okbg);color:var(--ok)}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chip{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:13px;padding:3px 10px;border-radius:99px;border:1px dashed var(--bad);color:var(--bad);background:#fff;cursor:pointer}
.mono{font-family:ui-monospace,Menlo,Consolas,monospace}
.mute{color:var(--mute);font-size:13px}
.log td{padding:5px 6px;font-size:13px}
@media(max-width:800px){.stats{grid-template-columns:repeat(2,1fr)}.grid2{grid-template-columns:1fr}}
</style></head><body>
{% if session.get('admin') %}
<header><div class="in"><b>📇 {{ school }}</b>
<a href="{{ url_for('today') }}" class="{{ 'on' if active=='today' }}">Today</a>
<a href="{{ url_for('students') }}" class="{{ 'on' if active=='students' }}">Students</a>
<a href="{{ url_for('history') }}" class="{{ 'on' if active=='history' }}">History</a>
<a href="{{ url_for('export') }}" class="{{ 'on' if active=='export' }}">Export</a>
<a href="{{ url_for('logout') }}">Logout</a></div></header>
{% endif %}
<main>
{% if db_warning %}<div class="flash error">⚠️ {{ db_warning }}</div>{% endif %}
{% for cat, msg in get_flashed_messages(with_categories=true) %}<div class="flash {{ cat }}">{{ msg }}</div>{% endfor %}
{% block body %}{% endblock %}
</main></body></html>""",

"login.html": """{% extends 'base.html' %}{% block title %}Login{% endblock %}{% block body %}
<div class="card" style="max-width:360px;margin:60px auto">
<h1>📇 {{ school }}</h1><p class="mute">Attendance dashboard</p>
<form method="post"><label>Admin password</label>
<input type="password" name="password" autofocus required>
<p><button style="width:100%">Log in</button></p></form></div>{% endblock %}""",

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
<div class="card"><h2>Simulate scan</h2>
<form class="row" method="post" action="{{ url_for('simulate') }}">
<div class="f"><input name="uid" placeholder="Card UID e.g. 31C1BA75" required class="mono"></div><button>Scan</button></form>
{% if last_reply %}<p class="mono mute" style="margin:8px 0 0">→ {{ last_reply }}</p>{% endif %}</div>
<div class="card"><h2>Telegram</h2>
<form method="post" action="{{ url_for('test_telegram') }}"><button class="sec">Send test message</button></form>
<p class="mute" style="margin:8px 0 0">{{ 'Bot token set' if tg_ok else 'TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set in .env' }}.
Serial: {{ serial_text }}</p></div>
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
       <td>${s.name ? esc(s.name) : `<span class="mono">${esc(s.uid)}</span>`}
       ${s.registered ? '' : `<br><a href="{{ url_for('students') }}?uid=${encodeURIComponent(s.uid)}">Register this card →</a>`}</td>
       <td class="mute">${esc(s.source)}</td></tr>`).join('') : '<tr><td class="mute">No scans yet today.</td></tr>';
    document.getElementById('upd').textContent = '· ' + new Date().toLocaleTimeString();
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
<a class="btn sec" href="{{ url_for('export_csv', start=day, end=day) }}">Download CSV</a></form></div>
{% include 'report.html' %}{% endblock %}""",

"export.html": """{% extends 'base.html' %}{% block title %}Export{% endblock %}{% block body %}
<h1>Export CSV</h1>
<div class="card"><form class="row" method="get" action="{{ url_for('export_csv') }}">
<div class="f" style="flex:0 1 200px"><label>From</label><input type="date" name="start" value="{{ start }}" required></div>
<div class="f" style="flex:0 1 200px"><label>To</label><input type="date" name="end" value="{{ end }}" required></div>
<button>Download CSV</button></form>
<p class="mute">UTF-8 with BOM — opens directly in Excel with Khmer names intact. Absent students are included for each day.</p></div>
{% endblock %}""",
}


# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------
app = Flask(__name__)
app.secret_key = SECRET_KEY
app.jinja_loader = DictLoader(TEMPLATES)
try:
    init_db()
except Exception as e:  # e.g. Neon unreachable at cold start; retried on next import
    print(f"[db] init failed: {e}")


@app.context_processor
def inject_globals():
    warn = ""
    if ON_VERCEL and not USE_PG:
        warn = ("DATABASE_URL is not set: data is stored in a temporary file and WILL BE LOST. "
                "Connect a Neon database in Vercel → Storage.")
    return {"school": SCHOOL_NAME, "db_warning": warn}


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not session.get("admin"):
            return redirect(url_for("login", next=request.path))
        return fn(*a, **kw)
    return wrapper


def parse_day(s, default=None):
    try:
        return date.fromisoformat(s).isoformat()
    except (TypeError, ValueError):
        return default or now().date().isoformat()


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


# ----- auth -----
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if hmac.compare_digest(request.form.get("password", ""), ADMIN_PASSWORD):
            session["admin"] = True
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("today"))
        flash("Wrong password", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ----- dashboard -----
@app.route("/")
@login_required
def today():
    day = now().date().isoformat()
    rows, counts = day_report(day)
    if serial_status["enabled"]:
        serial_text = f"{SERIAL_PORT} " + ("connected" if serial_status["connected"] else f"not connected ({serial_status['error'] or 'waiting'})")
    else:
        serial_text = "disabled"
    return render_template("today.html", active="today", day=day, rows=rows, counts=counts,
                           tg_ok=bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID),
                           serial_text=serial_text, last_reply=session.pop("last_reply", None))


@app.route("/api/scans")
@login_required
def api_scans():
    day = now().date().isoformat()
    with db() as conn:
        rows = conn.execute(
            "SELECT sc.uid, sc.ts, sc.result, sc.source, st.name FROM scans sc "
            "LEFT JOIN students st ON st.uid = sc.uid WHERE sc.ts LIKE ? "
            "ORDER BY sc.id DESC LIMIT 30", (day + "%",)).fetchall()
    return jsonify([{"uid": r["uid"], "time": r["ts"][11:19], "result": r["result"],
                     "source": r["source"], "name": r["name"], "registered": r["name"] is not None}
                    for r in rows])


@app.route("/simulate", methods=["POST"])
@login_required
def simulate():
    session["last_reply"] = process_scan(request.form.get("uid", ""), source="web")
    return redirect(url_for("today"))


@app.route("/test-telegram", methods=["POST"])
@login_required
def test_telegram():
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        flash("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env, then restart the server.", "error")
        return redirect(url_for("today"))
    try:
        r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage", data={
            "chat_id": TELEGRAM_CHAT_ID, "parse_mode": "HTML",
            "text": f"🔔 <b>Test message</b> — {html.escape(SCHOOL_NAME)}\nAttendance bot is working! 🕒 {now():%Y-%m-%d %H:%M:%S}",
        }, timeout=10)
        if r.ok:
            flash("Test message sent ✔", "ok")
        else:
            flash(f"Telegram error {r.status_code}: {r.json().get('description', r.text)[:200]}", "error")
    except Exception as e:
        flash(f"Could not reach Telegram: {e}", "error")
    return redirect(url_for("today"))


# ----- students -----
@app.route("/students")
@login_required
def students():
    with db() as conn:
        rows = conn.execute("SELECT * FROM students ORDER BY class_name, name").fetchall()
        unknown = conn.execute(
            "SELECT uid, MAX(ts) AS last FROM scans WHERE uid NOT IN (SELECT uid FROM students) "
            "GROUP BY uid ORDER BY last DESC LIMIT 12").fetchall()
        edit = None
        if request.args.get("edit"):
            edit = conn.execute("SELECT * FROM students WHERE id = ?", (request.args["edit"],)).fetchone()
    return render_template("students.html", active="students", rows=rows, edit=edit,
                           unknown=unknown, prefill=normalize_uid(request.args.get("uid", "")))


@app.route("/students/save", methods=["POST"])
@login_required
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
            if f.get("id"):
                conn.execute("UPDATE students SET uid=?, student_code=?, name=?, class_name=?, "
                             "parent_chat_id=? WHERE id=?", vals + (f["id"],))
                flash(f"Updated {name}.", "ok")
            else:
                conn.execute("INSERT INTO students (uid, student_code, name, class_name, parent_chat_id, "
                             "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                             vals + (now().isoformat(timespec="seconds"),))
                flash(f"Registered {name} ({uid}).", "ok")
    except IntegrityErrors:
        flash(f"Card {uid} is already registered to another student.", "error")
    return redirect(url_for("students"))


@app.route("/students/<int:sid>/delete", methods=["POST"])
@login_required
def delete_student(sid):
    with db() as conn:
        conn.execute("DELETE FROM students WHERE id = ?", (sid,))
    flash("Student deleted.", "ok")
    return redirect(url_for("students"))


# ----- history / export -----
@app.route("/history")
@login_required
def history():
    day = parse_day(request.args.get("date"))
    rows, counts = day_report(day)
    return render_template("history.html", active="history", day=day, rows=rows, counts=counts)


@app.route("/export")
@login_required
def export():
    today_ = now().date()
    return render_template("export.html", active="export",
                           start=today_.replace(day=1).isoformat(), end=today_.isoformat())


@app.route("/export.csv")
@login_required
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
            (start.isoformat(), end.isoformat()))}

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Student ID", "Name", "Class", "Card UID", "Check-in", "Check-out", "Status"])
    d = start
    while d <= end:
        ds = d.isoformat()
        for s in studs:
            a = att.get((s["id"], ds))
            w.writerow([ds, s["student_code"] or "", s["name"], s["class_name"] or "", s["uid"],
                        a["check_in"] if a else "", a["check_out"] or "" if a else "",
                        a["status"] if a else "Absent"])
        d += timedelta(days=1)

    data = buf.getvalue().encode("utf-8-sig")  # BOM so Excel detects UTF-8 (Khmer)
    fname = f"attendance_{start}_{end}.csv"
    return Response(data, mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


# ----- device API (ESP32) -----
@app.route("/api/scan", methods=["POST"])
def api_scan():
    key = request.headers.get("X-API-Key", "")
    if not hmac.compare_digest(key, DEVICE_API_KEY):
        return Response("DENY|Bad API key|\n", status=401, mimetype="text/plain")
    uid = request.form.get("uid") or request.args.get("uid", "")
    device = lcd_text(request.form.get("device", "") or "esp32", 32) or "esp32"
    return Response(process_scan(uid, source=device) + "\n", mimetype="text/plain")


@app.route("/api/ping")
def api_ping():
    """Health check. With a valid X-API-Key it also touches the DB (keeps Neon warm)."""
    if hmac.compare_digest(request.headers.get("X-API-Key", ""), DEVICE_API_KEY):
        with db() as conn:
            conn.execute("SELECT 1").fetchone()
    return Response("OK\n", mimetype="text/plain")


# ---------------------------------------------------------------------------
if __name__ == "__main__":
    print(f"== {SCHOOL_NAME} attendance server ==")
    print(f"   DB: {'Postgres (DATABASE_URL)' if USE_PG else DB_PATH}   TZ: {TIMEZONE}   late after {LATE_AFTER_HM}")
    print(f"   Telegram: {'on' if TELEGRAM_BOT_TOKEN else 'off (no token)'}")
    if SERIAL_PORT:
        threading.Thread(target=serial_worker, daemon=True).start()
    else:
        print("   Serial: disabled (set SERIAL_PORT in .env for the Arduino UNO)")
    print(f"   Dashboard: http://localhost:{PORT}  (ESP32: http://<this-PC-IP>:{PORT}/api/scan)")
    app.run(host="0.0.0.0", port=PORT, debug=False, threaded=True)
