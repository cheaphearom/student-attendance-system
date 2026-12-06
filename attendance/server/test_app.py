"""Acceptance tests. Run:  python test_app.py

Uses a temporary SQLite file, or the database in DATABASE_URL if set
(point it at an EMPTY test database - tables are created and filled)."""
import os
import tempfile
import datetime as datetime_mod
import threading
import unittest

os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test.db")

import app as appmod  # noqa: E402

UID = "31C1BA75"


def setting(key):
    with appmod.db() as conn:
        return appmod.load_settings(conn)[key]


def set_settings(**values):
    with appmod.db() as conn:
        appmod.save_settings(conn, values)


class AttendanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        c = appmod.app.test_client()
        # the logo loads even before setup (the setup page shows it)
        assert c.get("/static/logo.png").status_code == 200
        # before setup, everything redirects to /setup
        r = c.get("/")
        assert r.status_code == 302 and "/setup" in r.headers["Location"], r.headers.get("Location")
        r = c.post("/setup", data={"school_name": "Test University", "username": "admin",
                                   "password": "secret123", "password2": "secret123"})
        assert r.status_code == 302 and "/settings" in r.headers["Location"]
        # setup page is closed once an admin exists
        assert c.get("/setup").status_code == 302

    def setUp(self):
        self.c = appmod.app.test_client()
        self.key = {"X-API-Key": setting("device_api_key")}

    def scan(self, uid=UID, headers=None):
        return self.c.post("/api/scan", data={"uid": uid, "device": "test"},
                           headers=self.key if headers is None else headers)

    def login(self, c=None):
        r = (c or self.c).post("/login", data={"username": "admin", "password": "secret123"})
        self.assertEqual(r.status_code, 302)

    def test_flow(self):
        r = self.scan()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data.decode(), f"DENY|Unknown card|{UID}\n")

        self.login()
        r = self.c.get("/students")
        self.assertIn(UID.encode(), r.data)  # unknown UID offered as chip

        self.c.post("/students/save", data={"uid": "31 c1 ba 75", "name": "សុខា Sokha",
                                             "student_code": "S001", "major": "Computer Science",
                                             "year": "2", "chat_id": "555"})

        reply = self.scan().data.decode().strip()
        self.assertTrue(reply.startswith("IN|Hi Sokha|IN "), reply)
        _, l1, l2 = reply.split("|")
        self.assertTrue(len(l1) <= 16 and len(l2) <= 16 and l1.isascii() and l2.isascii())

        r = self.scan()
        self.assertEqual(r.data.decode().split("|")[0], "INFO")
        self.assertIn("Already scanned", r.data.decode())

        self.assertEqual(self.scan(headers={"X-API-Key": "wrong"}).status_code, 401)
        self.assertEqual(self.scan(headers={}).status_code, 401)

        for page in ["/", "/students", "/history", "/history?date=2020-01-01", "/export",
                     "/settings", "/api/scans"]:
            self.assertEqual(self.c.get(page).status_code, 200, page)

        day = appmod.Settings(appmod.DEFAULTS).now().date().isoformat()
        r = self.c.get(f"/export.csv?start={day}&end={day}")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data.startswith(b"\xef\xbb\xbf"))  # UTF-8 BOM
        text = r.data.decode("utf-8-sig")
        self.assertIn("សុខា Sokha", text)
        self.assertIn("S001", text)
        self.assertIn("Computer Science,2,31C1BA75", text)  # Major, Year, UID columns
        self.assertIn(b"Computer Science, Year 2", self.c.get("/").data)  # grouped by major + year
        self.assertIn(day, text)

    def test_checkout_and_concurrency(self):
        self.login()
        self.c.post("/students/save", data={"uid": "AABBCCDD", "name": "Dara"})
        replies = []
        threads = [threading.Thread(target=lambda: replies.append(
            appmod.app.test_client().post("/api/scan", data={"uid": "AABBCCDD"}, headers=self.key).data.decode()))
            for _ in range(5)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(r.startswith("IN|") for r in replies), 1, replies)

        set_settings(checkout_after_minutes=0, scan_cooldown_seconds=0)
        try:
            self.assertTrue(self.scan("AABBCCDD").data.decode().startswith("OUT|Bye Dara|OUT "))
            self.assertIn("Done for today", self.scan("AABBCCDD").data.decode())
        finally:
            set_settings(checkout_after_minutes=60, scan_cooldown_seconds=10)

    def test_checkin_follows_timetable(self):
        """Gate check-in is late after the student's first class today starts (+ class_late_minutes);
        on a day without classes the fixed 'Late after' time is used."""
        self.login()
        self.c.post("/students/save", data={"uid": "FF00FF01", "name": "Kanha", "major": "Late Major", "year": "4"})
        self.c.post("/students/save", data={"uid": "FF00FF02", "name": "Nita", "major": "No Class Major", "year": "4"})
        self.c.post("/students/save", data={"uid": "FF00FF03", "name": "Rith", "major": "Late Major", "year": "4"})
        with appmod.db() as conn:
            day = appmod.load_settings(conn).now().date().isoformat()
            conn.execute("INSERT INTO subjects (code, name, year, majors, created_at) "
                         "VALUES ('LATE1', 'Late Subject', 4, 'Late Major', 'x')")
            sid = conn.execute("SELECT id FROM subjects WHERE code = 'LATE1'").fetchone()["id"]
            # first class today starts 23:58 -> a tap now is before start + 10 min = on time
            conn.execute("INSERT INTO timetable (subject_id, weekday, start_time, end_time, room, created_at, on_day) "
                         "VALUES (?, 0, '23:58', '23:59', 'LATE', 'x', ?)", (sid, day))
        set_settings(late_after="00:00", class_late_minutes=1)
        try:
            # has a class later today: on time, even though the fixed gate time (00:00) has passed
            self.assertTrue(self.scan("FF00FF01").data.decode().strip().endswith(" OK"))
            # no class today: fixed 'Late after' 00:00 -> late
            self.assertTrue(self.scan("FF00FF02").data.decode().strip().endswith(" LATE"))
            # class started at 00:00 -> late after 00:01
            with appmod.db() as conn:
                conn.execute("UPDATE timetable SET start_time = '00:00' WHERE subject_id = ?", (sid,))
            reply = self.scan("FF00FF03").data.decode().strip()
            with appmod.db() as conn:
                now_hm = appmod.load_settings(conn).now().strftime("%H:%M")
            if now_hm > "00:01":
                self.assertTrue(reply.endswith(" LATE"), reply)
        finally:
            set_settings(late_after="07:30", class_late_minutes=10)
            with appmod.db() as conn:
                conn.execute("DELETE FROM timetable WHERE subject_id = ?", (sid,))

    def test_checkout_follows_timetable(self):
        """Check-out before the student's last class of the day ends is flagged 'Left early'."""
        self.login()
        self.c.post("/students/save", data={"uid": "EE00EE01", "name": "Vanna", "major": "Early Major", "year": "4"})
        self.c.post("/students/save", data={"uid": "EE00EE02", "name": "Bopha", "major": "Early Major", "year": "4"})
        day = appmod.Settings(appmod.DEFAULTS).now().date().isoformat()
        with appmod.db() as conn:
            cfg = appmod.load_settings(conn)
            day = cfg.now().date().isoformat()
            conn.execute("INSERT INTO subjects (code, name, year, majors, created_at) "
                         "VALUES ('EARLY1', 'Early Subject', 4, 'Early Major', 'x')")
            sid = conn.execute("SELECT id FROM subjects WHERE code = 'EARLY1'").fetchone()["id"]
            # a make-up class today until 23:59 (still on), and a cancelled one that would end later
            conn.execute("INSERT INTO timetable (subject_id, weekday, start_time, end_time, room, created_at, on_day) "
                         "VALUES (?, 0, '00:00', '23:59', 'EARLY', 'x', ?)", (sid, day))
        sent = []
        orig = appmod._telegram_send_one
        appmod._telegram_send_one = lambda token, chat_id, text, timeout, photo=None: sent.append((chat_id, text))
        set_settings(checkout_after_minutes=0, scan_cooldown_seconds=0,
                     telegram_bot_token="T", telegram_chat_id="-100staff", notify_group_scans="0")
        try:
            self.assertTrue(self.scan("EE00EE01").data.decode().startswith("IN|"))
            reply = self.scan("EE00EE01").data.decode().strip()
            self.assertTrue(reply.startswith("OUT|Bye Vanna|OUT ") and reply.endswith(" EARLY"), reply)
            self.assertLessEqual(len(reply.split("|")[2]), 16)   # fits the LCD
            with appmod.db() as conn:
                row = conn.execute("SELECT a.left_early FROM attendance a JOIN students s ON s.id = a.student_id "
                                   "WHERE s.uid = 'EE00EE01' AND a.day = ?", (day,)).fetchone()
            self.assertEqual(row["left_early"], "23:59")
            import time; time.sleep(0.3)
            early_msgs = [c for c, t in sent if "Left early" in t]
            self.assertIn("-100staff", early_msgs)           # staff group hears about early leavers
            self.assertIn(b"Left early", self.c.get("/").data)
            self.assertIn("23:59", self.c.get(f"/export.csv?start={day}&end={day}").data.decode("utf-8-sig"))

            # class already over (ends 00:00) -> a normal check-out
            with appmod.db() as conn:
                conn.execute("UPDATE timetable SET end_time = '00:00' WHERE subject_id = ?", (sid,))
            self.assertTrue(self.scan("EE00EE02").data.decode().startswith("IN|"))
            reply = self.scan("EE00EE02").data.decode().strip()
            self.assertTrue(reply.startswith("OUT|Bye Bopha|OUT ") and not reply.endswith("EARLY"), reply)
        finally:
            appmod._telegram_send_one = orig
            set_settings(checkout_after_minutes=60, scan_cooldown_seconds=10, telegram_bot_token="", telegram_chat_id="")
            with appmod.db() as conn:
                conn.execute("DELETE FROM timetable WHERE subject_id = ?", (sid,))
                conn.execute("DELETE FROM subjects WHERE id = ?", (sid,))

    def test_settings_pages(self):
        self.login()
        r = self.c.post("/settings/general", data={"school_name": "Sunrise", "timezone": "Asia/Phnom_Penh",
                                                    "late_after": "7:45", "checkout_after_minutes": "60",
                                                    "scan_cooldown_seconds": "10"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(setting("school_name"), "Sunrise")
        self.assertEqual(setting("late_after"), "07:45")
        self.c.post("/settings/general", data={"school_name": "X", "timezone": "Mars/Base",
                                               "late_after": "07:30"})
        self.assertEqual(setting("school_name"), "Sunrise")  # rejected

        self.c.post("/settings/telegram", data={"telegram_bot_token": "123:ABC", "telegram_chat_id": "-100"})
        self.assertEqual(setting("telegram_bot_token"), "123:ABC")
        self.c.post("/settings/telegram", data={"telegram_bot_token": "", "telegram_chat_id": "-100"})
        self.assertEqual(setting("telegram_bot_token"), "123:ABC")  # empty keeps the token
        self.assertNotIn(b"123:ABC", self.c.get("/settings").data)  # token never shown
        self.c.post("/settings/telegram", data={"clear_token": "1", "telegram_chat_id": ""})
        self.assertEqual(setting("telegram_bot_token"), "")

        old = setting("device_api_key")
        self.c.post("/settings/device-key", data={"device_api_key": "new-device-key-1"})
        self.assertEqual(self.scan(headers={"X-API-Key": old}).status_code, 401)
        self.assertEqual(self.scan(headers={"X-API-Key": "new-device-key-1"}).status_code, 200)
        set_settings(device_api_key=old)

    def test_admins(self):
        self.login()
        self.c.post("/settings/admins/add", data={"username": "teacher", "password": "teach1234"})
        c2 = appmod.app.test_client()
        r = c2.post("/login", data={"username": "teacher", "password": "teach1234"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(c2.get("/").status_code, 200)
        # password is stored hashed
        with appmod.db() as conn:
            h = conn.execute("SELECT password_hash FROM admins WHERE username = 'teacher'").fetchone()["password_hash"]
        self.assertNotIn("teach1234", h)
        # change own password
        c2.post("/settings/password", data={"current": "teach1234", "new": "teach5678"})
        c3 = appmod.app.test_client()
        self.assertEqual(c3.post("/login", data={"username": "teacher", "password": "teach1234"}).status_code, 200)
        self.assertEqual(c3.post("/login", data={"username": "teacher", "password": "teach5678"}).status_code, 302)
        # delete it again (as admin), then its session no longer works
        with appmod.db() as conn:
            tid = conn.execute("SELECT id FROM admins WHERE username = 'teacher'").fetchone()["id"]
        self.c.post(f"/settings/admins/{tid}/delete")
        self.assertEqual(c3.get("/settings").status_code, 302)

    def test_telegram_recipients(self):
        sent = []
        orig = appmod._telegram_send_one
        appmod._telegram_send_one = lambda token, chat_id, text, timeout, photo=None: sent.append((chat_id, text))
        try:
            set_settings(telegram_bot_token="T", telegram_chat_id="-100staff")
            st = {"name": "សុខា Sokha", "student_code": "S001", "major": "Computer Science", "year": 2}
            with appmod.db() as conn:
                cfg = appmod.load_settings(conn)
            appmod.telegram_notify(cfg, appmod.msg_check_in(cfg, st, "2026-11-30", "07:10:00", False), "777")
            import time; time.sleep(0.2)
            self.assertEqual(sorted(c for c, _ in sent), ["-100staff", "777"])  # lecturer group + student
            self.assertIn("Computer Science, Year 2", sent[0][1])
            self.assertNotIn("🎓", sent[0][1])  # plain captions, no emoji
        finally:
            appmod._telegram_send_one = orig
            set_settings(telegram_bot_token="", telegram_chat_id="")

    def test_migrates_old_school_columns(self):
        import sqlite3
        path = os.path.join(tempfile.mkdtemp(), "old.db")
        old = sqlite3.connect(path)
        old.execute("CREATE TABLE students (id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT NOT NULL UNIQUE, "
                    "student_code TEXT, name TEXT NOT NULL, class_name TEXT, parent_chat_id TEXT, created_at TEXT NOT NULL)")
        old.execute("INSERT INTO students (uid, name, class_name, parent_chat_id, created_at) "
                    "VALUES ('AA11', 'Old', 'Physics', '42', 'x')")
        old.commit(); old.close()
        if appmod.USE_PG:
            self.skipTest("SQLite migration check")
        saved = appmod.DB_PATH
        appmod.DB_PATH = path
        try:
            with appmod.db() as conn:
                appmod.migrate_students(conn)
                r = conn.execute("SELECT major, year, chat_id FROM students").fetchone()
            self.assertEqual((r["major"], r["year"], r["chat_id"]), ("Physics", None, "42"))
        finally:
            appmod.DB_PATH = saved

    def test_khmer_language(self):
        self.login()
        r = self.c.get("/lang/km", headers={"Referer": "http://localhost/students"})
        self.assertEqual(r.status_code, 302)
        self.assertIn("lang=km", r.headers.get("Set-Cookie", ""))
        for page, word in [("/", "ថ្ងៃនេះ"), ("/students", "បន្ថែមនិស្សិត"), ("/settings", "ការកំណត់"),
                           ("/history", "របាយការណ៍វត្តមាន"), ("/export", "នាំចេញទៅ Excel")]:
            html = self.c.get(page).data.decode()
            self.assertIn(word, html, page)
            self.assertIn('lang="km"', html)
        r = self.c.post("/settings/general", data={"school_name": "X", "timezone": "Mars/Base", "late_after": "07:30"},
                        follow_redirects=True)
        self.assertIn("តំបន់ម៉ោងមិនត្រឹមត្រូវ", r.data.decode())  # translated flash message
        self.c.get("/lang/en")
        self.assertIn(b"Add student", self.c.get("/students").data)
        self.assertEqual(self.c.get("/lang/xx").status_code, 302)  # unknown language ignored

    def test_student_record_page(self):
        self.login()
        self.c.post("/students/save", data={"uid": "D1D2D3D4", "name": "Record Test", "major": "Law", "year": "1"})
        with appmod.db() as conn:
            sid = conn.execute("SELECT id FROM students WHERE uid = 'D1D2D3D4'").fetchone()["id"]
            conn.execute("UPDATE students SET created_at = '2000-01-01' WHERE id = ?", (sid,))
            other = conn.execute("SELECT id FROM students WHERE id != ? LIMIT 1", (sid,)).fetchone()
            # 2001-03: two class days; the student was on time on one and absent on the other
            conn.execute("INSERT INTO attendance (student_id, day, check_in, status) VALUES (?, '2001-03-05', '07:10:00', 'Present')", (sid,))
            if other:
                conn.execute("INSERT INTO attendance (student_id, day, check_in, status) VALUES (?, '2001-03-06', '07:00:00', 'Present')", (other["id"],))
            else:
                conn.execute("INSERT INTO students (uid, name, created_at) VALUES ('OTHER1', 'Other', '2000-01-01')")
        r = self.c.get(f"/students/{sid}?month=2001-03")
        self.assertEqual(r.status_code, 200)
        html = r.data.decode()
        self.assertIn("Record Test", html)
        self.assertIn("Law, Year 1", html)
        self.assertIn("1 of 2 class days", html)  # on time 1 day, absent 1 day
        self.assertIn("07:10", html)               # average arrival
        self.assertIn("st-Absent", html)           # calendar marks the absent day
        # editing from the record page returns to it
        r = self.c.post("/students/save", data={"id": sid, "uid": "D1D2D3D4", "name": "Record Test",
                                                 "major": "Law", "year": "2", "next": f"/students/{sid}"})
        self.assertEqual(r.headers["Location"].split("?")[0][-len(f"/students/{sid}"):], f"/students/{sid}")
        self.assertEqual(appmod.app.test_client().get(f"/students/{sid}").status_code, 302)  # admin only
        self.assertEqual(self.c.get("/students/999999").status_code, 302)

    def test_import_csv_and_xlsx(self):
        import io as _io
        self.login()
        self.c.post("/students/save", data={"uid": "E1E1E1E1", "name": "Old Name", "major": "Old"})
        csv_text = ("Card UID;Name;Student ID;Major;Year\n"
                    "e1 e1 e1 e1;New Name;X1;Biology;3\n"      # existing UID -> update
                    "F2F2F2F2;សុភា Sophea;X2;Biology;1\n"       # new
                    "F3F3F3F3;;X3;Biology;1\n"                  # missing name -> skipped
                    "F4F4F4F4;Bad Year;X4;Biology;9\n")         # bad year -> skipped
        r = self.c.post("/students/import", data={"file": (_io.BytesIO(csv_text.encode("utf-8-sig")), "s.csv")},
                        content_type="multipart/form-data", follow_redirects=True)
        html = r.data.decode()
        self.assertIn("1 added, 1 updated, 2 skipped", html)
        self.assertIn("missing name", html)
        with appmod.db() as conn:
            row = conn.execute("SELECT name, major, year FROM students WHERE uid = 'E1E1E1E1'").fetchone()
            self.assertEqual((row["name"], row["major"], row["year"]), ("New Name", "Biology", 3))
            self.assertIsNotNone(conn.execute("SELECT 1 FROM students WHERE uid = 'F2F2F2F2'").fetchone())

        from openpyxl import Workbook
        wb = Workbook(); ws = wb.active
        ws.append(["UID", "Full name", "Major", "Year"])
        ws.append([55667788, "Excel Student", "Law", 2])   # numeric UID cell
        buf = _io.BytesIO(); wb.save(buf); buf.seek(0)
        r = self.c.post("/students/import", data={"file": (buf, "s.xlsx")}, content_type="multipart/form-data",
                        follow_redirects=True)
        self.assertIn("1 added, 0 updated, 0 skipped", r.data.decode())
        with appmod.db() as conn:
            self.assertIsNotNone(conn.execute("SELECT 1 FROM students WHERE uid = '55667788' AND year = 2").fetchone())
        # bad header
        r = self.c.post("/students/import", data={"file": (_io.BytesIO(b"a,b\n1,2\n"), "x.csv")},
                        content_type="multipart/form-data", follow_redirects=True)
        self.assertIn("header row", r.data.decode())
        self.assertIn(b"Card UID", self.c.get("/students/import-template.csv").data)
        self.assertEqual(appmod.app.test_client().post("/students/import").status_code, 302)  # admin only

    def test_login_lockout(self):
        self.login()
        self.c.post("/settings/admins/add", data={"username": "locky", "password": "goodpass1"})
        c = appmod.app.test_client()
        for _ in range(5):
            self.assertEqual(c.post("/login", data={"username": "locky", "password": "wrong"}).status_code, 200)
        r = c.post("/login", data={"username": "locky", "password": "goodpass1"})
        self.assertEqual(r.status_code, 429)                       # locked even with the right password
        self.assertIn("Too many failed logins", r.data.decode())
        with appmod.db() as conn:
            conn.execute("UPDATE login_failures SET locked_until = '2000-01-01T00:00:00+00:00' WHERE key = 'user:locky'")
        self.assertEqual(c.post("/login", data={"username": "locky", "password": "goodpass1"}).status_code, 302)
        with appmod.db() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM login_failures WHERE key = 'user:locky'").fetchone())
            conn.execute("DELETE FROM login_failures")

    def test_daily_summary(self):
        sent = []

        class R:
            ok, status_code = True, 200
        orig = appmod.telegram_post
        orig_one = appmod._telegram_send_one
        orig_photo = appmod.telegram_post_photo
        appmod.telegram_post = lambda token, chat, text, timeout=10: sent.append((chat, text)) or R()
        appmod.telegram_post_photo = lambda token, chat, png, caption, timeout=10: sent.append((chat, caption, png)) or R()
        appmod._telegram_send_one = lambda *a, **k: None    # scan notifications: don't touch the network
        try:
            self.login()
            self.c.post("/students/save", data={"uid": "A9A9A9A9", "name": "Summary Here", "major": "Music", "year": "1"})
            self.c.post("/students/save", data={"uid": "B9B9B9B9", "name": "Summary Away", "major": "Music", "year": "1"})
            set_settings(telegram_bot_token="T", telegram_chat_id="-100staff", summary_enabled="1",
                         summary_time="00:00", summary_sent_day="")
            self.scan("A9A9A9A9")
            r = appmod.app.test_client().post("/api/daily-summary")   # public, like the Vercel schedule
            self.assertEqual(r.data.decode().strip(), "sent")
            self.assertEqual(len(sent), 1)                           # one message: image + caption
            chat, text, png = sent[-1]
            self.assertEqual(png[:4], b"\x89PNG")
            self.assertEqual(chat, "-100staff")
            self.assertIn("Music, Year 1", text)
            self.assertIn("Absent: Summary Away", text)
            n = len(sent)
            self.assertEqual(appmod.app.test_client().post("/api/daily-summary").data.decode().strip(), "already sent")
            self.assertEqual(len(sent), n)                             # only once per day
            set_settings(summary_sent_day="", summary_time="23:59")
            if appmod.Settings(appmod.DEFAULTS).now().strftime("%H:%M") < "23:59":
                self.assertEqual(appmod.app.test_client().get("/api/daily-summary").data.decode().strip(), "too early")
            r = self.c.post("/settings/summary-now", follow_redirects=True)   # manual send ignores the time
            self.assertIn("Summary sent", r.data.decode())
        finally:
            appmod.telegram_post = orig
            appmod.telegram_post_photo = orig_photo
            appmod._telegram_send_one = orig_one
            set_settings(telegram_bot_token="", telegram_chat_id="", summary_sent_day="")

    def test_offline_scan_with_tap_time(self):
        import time as _t
        self.login()
        self.c.post("/students/save", data={"uid": "0FF11AE0", "name": "Offline Tap", "major": "Art", "year": "1"})
        cfg = appmod.Settings(appmod.DEFAULTS)
        tap = datetime_mod.datetime.now(cfg.tz).replace(hour=7, minute=5, second=0, microsecond=0) - datetime_mod.timedelta(days=2)
        r = self.c.post("/api/scan", data={"uid": "0FF11AE0", "device": "gate", "ts": str(int(tap.timestamp()))},
                        headers=self.key)
        self.assertTrue(r.data.decode().startswith("IN|Hi Offline Tap|IN 07:05 OK"), r.data)
        with appmod.db() as conn:
            a = conn.execute("SELECT a.day, a.check_in FROM attendance a JOIN students s ON s.id = a.student_id "
                             "WHERE s.uid = '0FF11AE0'").fetchone()
        self.assertEqual((a["day"], a["check_in"]), (tap.date().isoformat(), "07:05:00"))
        # a time too far in the past or in the future is ignored (treated as now)
        self.assertIsNone(appmod.offline_time(str(int(_t.time()) - 9 * 86400)))
        self.assertIsNone(appmod.offline_time(str(int(_t.time()) + 3600)))
        self.assertIsNone(appmod.offline_time("abc"))

    def test_holidays(self):
        self.login()
        r = self.c.post("/holidays/add", data={"name": "Water Festival", "first": "2002-03-04", "last": "2002-03-05"},
                        follow_redirects=True)
        self.assertIn("Added 2 holiday day(s)", r.data.decode())
        self.assertIn("Water Festival", self.c.get("/holidays").data.decode())
        self.assertIn("2 holiday", r.data.decode())
        with appmod.db() as conn:
            sid = conn.execute("SELECT id FROM students ORDER BY id LIMIT 1").fetchone()["id"]
            conn.execute("UPDATE students SET created_at = '2000-01-01' WHERE id = ?", (sid,))
            other = conn.execute("INSERT INTO students (uid, name, created_at) VALUES ('H0L1DA11', 'Other', '2000-01-01')")
            oid = conn.execute("SELECT id FROM students WHERE uid = 'H0L1DA11'").fetchone()["id"]
            # someone scanned on the holiday (2002-03-04) and on a normal day (2002-03-06)
            for d in ("2002-03-04", "2002-03-06"):
                conn.execute("INSERT INTO attendance (student_id, day, check_in, status) VALUES (?, ?, '07:00:00', 'Present')", (oid, d))
        html = self.c.get(f"/students/{sid}?month=2002-03").data.decode()
        self.assertIn("0 of 1 class days", html)          # only 2002-03-06 counts; the holiday doesn't
        self.assertIn("st-Holiday", html)
        self.assertIn("Holiday: Water Festival", self.c.get("/history?date=2002-03-04").data.decode())
        csv_text = self.c.get("/export.csv?start=2002-03-04&end=2002-03-04").data.decode("utf-8-sig")
        self.assertIn("Holiday", csv_text)
        self.assertNotIn("Absent", csv_text)
        r = self.c.post("/holidays/2002-03-05/delete", follow_redirects=True)
        self.assertIn("Holiday removed", r.data.decode())
        self.assertEqual(appmod.app.test_client().get("/holidays").status_code, 302)  # admin only
        with appmod.db() as conn:
            conn.execute("DELETE FROM attendance WHERE student_id = ?", (oid,))
            conn.execute("DELETE FROM students WHERE id = ?", (oid,))

    def test_monthly_excel_report(self):
        import io as _io
        from openpyxl import load_workbook
        self.login()
        self.c.post("/students/save", data={"uid": "4E9047A1", "name": "Report Student", "student_code": "RP1",
                                             "major": "Math", "year": "2"})
        with appmod.db() as conn:
            sid = conn.execute("SELECT id FROM students WHERE uid = '4E9047A1'").fetchone()["id"]
            conn.execute("UPDATE students SET created_at = '2000-01-01' WHERE id = ?", (sid,))
            conn.execute("INSERT INTO attendance (student_id, day, check_in, status) VALUES (?, '2003-05-05', '07:10:00', 'Present')", (sid,))
            conn.execute("INSERT INTO attendance (student_id, day, check_in, status) VALUES (?, '2003-05-06', '07:50:00', 'Late')", (sid,))
            conn.execute("INSERT INTO students (uid, name, created_at) VALUES ('4E9047A2', 'Peer', '2000-01-01')")
            pid = conn.execute("SELECT id FROM students WHERE uid = '4E9047A2'").fetchone()["id"]
            conn.execute("INSERT INTO attendance (student_id, day, check_in, status) VALUES (?, '2003-05-07', '07:00:00', 'Present')", (pid,))
        r = self.c.get("/export/monthly.xlsx?month=2003-05")
        self.assertEqual(r.status_code, 200)
        wb = load_workbook(_io.BytesIO(r.data))
        ws = wb["Summary"]
        row = next(rw for rw in ws.iter_rows(min_row=5, values_only=True) if rw[1] == "Report Student")
        # class days 3 (5th, 6th, 7th) -> on time 1, late 1, absent 1, rate 2/3, average arrival 07:30
        self.assertEqual(row[5:9], (3, 1, 1, 1))
        self.assertAlmostEqual(row[9], 2 / 3, places=3)
        self.assertEqual(row[10], "07:30")
        grid = wb["Daily grid"]
        g = next(rw for rw in grid.iter_rows(min_row=3, values_only=True) if rw[1] == "Report Student")
        self.assertEqual(g[2 + 4:2 + 7], ("P", "L", "A"))   # 5th, 6th, 7th of May
        self.assertIn(b"Download Excel report", self.c.get("/export").data)
        self.assertEqual(appmod.app.test_client().get("/export/monthly.xlsx").status_code, 302)  # admin only
        with appmod.db() as conn:
            conn.execute("DELETE FROM attendance WHERE student_id IN (?, ?)", (sid, pid))
            conn.execute("DELETE FROM students WHERE id IN (?, ?)", (sid, pid))

    def test_gate_display_and_live_api(self):
        pub = appmod.app.test_client()                      # no login
        r = pub.get("/display")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Tap your card", r.data.decode())
        self.login()
        self.c.post("/students/save", data={"uid": "D15D15D1", "name": "Display Student"})
        self.scan("D15D15D1")
        c = pub.get("/api/summary").get_json()
        self.assertEqual(set(c) >= {"total", "arrived", "present", "late", "absent", "present_pct", "holiday"}, True)
        self.assertEqual(c["arrived"], c["present"] + c["late"])
        self.assertEqual(c["absent"], c["total"] - c["arrived"])
        scans = pub.get("/api/scans").get_json()
        top = next(x for x in scans if x["name"] == "Display Student")
        self.assertIsInstance(top["id"], int)
        self.assertIn(top["status"], ("Present", "Late"))
        self.assertIsNone(top["uid"])                       # still hidden from the public
        self.c.set_cookie("lang", "km")
        self.assertIn("សូមស្កេនកាតរបស់អ្នក", self.c.get("/display").data.decode())
        self.c.set_cookie("lang", "en")

    def test_telegram_scan_messages(self):
        """Scans are short text (no images). The student gets check-in/out; the
        lecturer group only gets unknown cards (it gets summaries separately)."""
        sent = []
        orig = appmod._telegram_send_one
        appmod._telegram_send_one = lambda token, chat_id, text, timeout, photo=None: sent.append((chat_id, text, photo))
        try:
            self.login()
            self.c.post("/students/save", data={"uid": "CA4DCA4D", "name": "ស្រីនាង Card Test", "student_code": "CT1",
                                                 "major": "Design", "year": "1", "chat_id": "4242"})
            set_settings(telegram_bot_token="T", telegram_chat_id="-100staff", notify_group_scans="0")
            self.scan("CA4DCA4D")
            self.scan("0BADCA4D")                              # unknown card
            import time as _t; _t.sleep(0.5)
            checkin = [x for x in sent if "Card Test" in x[1]]
            unknown = [x for x in sent if "Unknown card" in x[1]]
            self.assertEqual([x[0] for x in checkin], ["4242"])        # student only, not the group
            self.assertEqual([x[0] for x in unknown], ["-100staff"])
            for _chat, text, photo in checkin + unknown:
                self.assertIsNone(photo)                               # text, no image
                self.assertFalse(any(ch in text for ch in "✅👤🎓🕒🚫"))
            # the card renderer still works (used for the summaries)
            from PIL import Image
            import io as _io
            png = appmod.card_png("info", appmod.Settings(appmod.DEFAULTS), "Daily attendance", "Monday", "5/6",
                                  "On time 4", "Summary", "Daily summary")
            self.assertEqual(Image.open(_io.BytesIO(png)).size, (1000, 460))
            # switch on (default): the group also gets every check-in / check-out
            sent.clear()
            set_settings(notify_group_scans="1")
            with appmod.db() as conn:
                conn.execute("DELETE FROM attendance WHERE student_id = (SELECT id FROM students WHERE uid = 'CA4DCA4D')")
                conn.execute("DELETE FROM scans WHERE uid = 'CA4DCA4D'")
            self.scan("CA4DCA4D")
            _t.sleep(0.5)
            self.assertEqual(sorted(x[0] for x in sent if "Card Test" in x[1]), ["-100staff", "4242"])
            # and the switch is saved from the Settings form
            self.c.post("/settings/telegram", data={"telegram_chat_id": "-100staff"})
            self.assertEqual(setting("notify_group_scans"), "0")
            self.c.post("/settings/telegram", data={"telegram_chat_id": "-100staff", "notify_group_scans": "1"})
            self.assertEqual(setting("notify_group_scans"), "1")
        finally:
            appmod._telegram_send_one = orig
            set_settings(telegram_bot_token="", telegram_chat_id="", notify_group_scans="1")

    def test_class_attendance(self):
        """Classroom reader: on time / late / wrong class / no class, closing a
        session marks absentees, lecturer summary, warning under the minimum."""
        from datetime import date as _d, datetime as _dt, timedelta as _td
        sent = []
        orig_send, orig_now = appmod._telegram_send_one, appmod.Settings.now
        appmod._telegram_send_one = lambda token, chat_id, text, timeout, photo=None: sent.append((chat_id, text, photo))
        tz = appmod.load_settings.__globals__["ZoneInfo"]("Asia/Phnom_Penh")
        monday = _d(2026, 11, 30) - _td(days=_d(2026, 11, 30).weekday())
        clock = {"now": _dt.combine(monday, _dt.min.time(), tz)}
        appmod.Settings.now = lambda self: clock["now"]

        def at(day, hm):
            return _dt.combine(day, _dt.strptime(hm, "%H:%M").time(), tz)
        try:
            self.login()
            set_settings(telegram_bot_token="T", telegram_chat_id="-100staff", timezone="Asia/Phnom_Penh")
            people = {"DA0001A1": ("Anna DS", "111"), "DB0002B2": ("Bora DS", "222"),
                      "DC0003C3": ("Chan DS", "333"), "DD0004D4": ("Dara Other", "")}
            for uid, (name, chat) in people.items():
                self.c.post("/students/save", data={"uid": uid, "name": name, "major": "Data Science" if "DS" in name else "Law",
                                                     "year": "3", "chat_id": chat})
            r = self.c.post("/subjects/save", data={"code": "ds 301", "name": "Machine Learning", "audience": "majors", "majors": "data science",
                                                    "year": "3", "lecturer": "Mr. Dara", "lecturer_chat_id": "-100lect"})
            self.assertEqual(r.status_code, 302)
            with appmod.db() as conn:
                sid = conn.execute("SELECT id FROM subjects WHERE code = 'DS301'").fetchone()["id"]
            self.c.post("/timetable/save", data={"subject_id": sid, "weekday": "0", "start_time": "07:30",
                                                 "end_time": "09:00", "room": "r301"})
            # a clash in the same room is refused
            self.c.post("/timetable/save", data={"subject_id": sid, "weekday": "0", "start_time": "08:00",
                                                 "end_time": "10:00", "room": "R301"})
            with appmod.db() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM timetable WHERE subject_id = ?", (sid,)).fetchone()["n"], 1)
                tid = conn.execute("SELECT id FROM timetable WHERE subject_id = ?", (sid,)).fetchone()["id"]
                conn.execute("UPDATE timetable SET created_at = '2020-01-01T00:00:00' WHERE id = ?", (tid,))
                conn.execute("UPDATE students SET created_at = '2020-01-01T00:00:00' WHERE uid IN ('DA0001A1','DB0002B2','DC0003C3','DD0004D4')")

            # two earlier weeks: Anna and Chan come, Bora doesn't
            for weeks_ago in (2, 1):
                day = monday - _td(weeks=weeks_ago)
                for uid in ("DA0001A1", "DC0003C3"):
                    self.assertTrue(appmod.process_class_scan(uid, "R301", "test", at=at(day, "07:25")).startswith("IN|"))
                clock["now"] = at(day + _td(days=1), "08:00")   # next morning: yesterday's class closes
                self.assertEqual(appmod.close_due_sessions(), 1)   # lecturer summary

            sent.clear()
            day = monday
            def tap(uid, hm, room="r301"):
                clock["now"] = at(day, hm)
                return self.c.post("/api/scan", data={"uid": uid, "device": "room", "room": room}, headers=self.key).data.decode().strip()
            self.assertEqual(tap("DA0001A1", "07:10").split("|")[2], "No class R301")  # opens 15 min before
            self.assertEqual(tap("DA0001A1", "07:20"), "IN|Anna DS|DS301 07:20 OK")
            self.assertEqual(tap("DB0002B2", "07:45"), "IN|Bora DS|DS301 07:45 LATE")
            self.assertEqual(tap("DD0004D4", "07:50"), "DENY|Dara Other|Not your class")
            self.assertEqual(tap("DA0001A1", "07:52", "R999"), "INFO|Hi Anna DS|No class R999")
            self.assertEqual(tap("DA0001A1", "07:53"), "INFO|Hi Anna DS|DS301 at 07:20")
            self.assertEqual(tap("DA0001A1", "08:59").split("|")[0], "INFO")  # same session, already marked
            # the gate reader still works on its own
            clock["now"] = at(day, "07:54")
            self.assertTrue(self.scan("DA0001A1").data.decode().startswith("IN|Hi Anna DS|IN "))
            import time as _t; _t.sleep(0.3)
            anna = [x for x in sent if x[0] == "111" and "Class" in x[1]]
            self.assertTrue(anna and anna[0][2] is None, "student gets a short text message")
            self.assertFalse(any(x[0] in ("-100staff", "-100lect") and "Class ·" in x[1] for x in sent))

            # live page before the class ends: Chan is "not yet", not absent
            r = appmod.app.test_client().get(f"/classes/{tid}/{day}")
            self.assertEqual(r.status_code, 200)
            self.assertIn(b"Chan DS", r.data)
            with appmod.db() as conn:
                self.assertIsNone(conn.execute("SELECT 1 FROM class_attendance WHERE status = 'Absent' AND day = ?",
                                               (day.isoformat(),)).fetchone())

            sent.clear()
            clock["now"] = at(day, "09:05")
            self.assertGreaterEqual(appmod.close_due_sessions(), 2)
            self.assertEqual(appmod.close_due_sessions(), 0)   # only once
            _t.sleep(0.3)
            lect = [x for x in sent if x[0] == "-100lect"]
            self.assertEqual(len(lect), 1)
            self.assertIn("Came <b>2/3</b>", lect[0][1])
            self.assertEqual(lect[0][2][:4], b"\x89PNG")             # the summary is an image card
            self.assertIn("Absent: Chan DS", lect[0][1])
            self.assertIn("Late: Bora DS (07:45)", lect[0][1])
            # Chan: 2 of 3 = 67% < 80% -> warned once; Bora was late (attended) -> no warning
            warn = [x for x in sent if "Attendance warning" in x[1]]
            self.assertEqual([x[0] for x in warn], ["333"])
            self.assertIn("2 of 3", warn[0][1])
            self.assertIsNone(warn[0][2])
            self.assertFalse(any(x[0] == "-100staff" for x in sent))

            pub = appmod.app.test_client()
            r = pub.get(f"/classes?date={day}")
            self.assertEqual(r.status_code, 200)
            for txt in (b"DS301", b"Machine Learning", b"R301", b"Bora DS"):
                self.assertIn(txt, r.data)          # Bora: 1 of 3 -> listed below the minimum
            self.assertEqual(pub.get("/timetable").status_code, 302)          # admin only
            self.assertEqual(self.c.get("/timetable").status_code, 200)
            with appmod.db() as conn:
                chan = conn.execute("SELECT id FROM students WHERE uid = 'DC0003C3'").fetchone()["id"]
            r = self.c.get(f"/students/{chan}")
            self.assertIn(b"DS301", r.data)
            self.assertIn(b"67%", r.data)
            r = self.c.get(f"/export/classes.csv?start={monday - _td(weeks=3)}&end={day}")
            body = r.data.decode("utf-8-sig")
            self.assertIn("DS301", body)
            self.assertEqual(body.count("Chan DS"), 3)
            self.assertIn("Absent", body)
            # simulator with a room
            clock["now"] = at(day, "07:40")
            self.c.post("/simulate", data={"uid": "DC0003C3", "room": "R301"})
            with self.c.session_transaction() as sess:
                self.assertEqual(sess.get("last_reply"), "INFO|Hi Chan DS|DS301 ended")  # already closed
            # removing the slot keeps its history
            self.c.post(f"/timetable/{tid}/delete")
            with appmod.db() as conn:
                self.assertEqual(conn.execute("SELECT active FROM timetable WHERE id = ?", (tid,)).fetchone()["active"], 0)
                self.assertGreater(conn.execute("SELECT COUNT(*) AS n FROM class_attendance WHERE timetable_id = ?", (tid,)).fetchone()["n"], 0)
        finally:
            appmod._telegram_send_one, appmod.Settings.now = orig_send, orig_now
            set_settings(telegram_bot_token="", telegram_chat_id="")
            with appmod.db() as conn:
                conn.execute("DELETE FROM subjects WHERE code = 'DS301'")
                conn.execute("DELETE FROM students WHERE uid IN ('DA0001A1','DB0002B2','DC0003C3','DD0004D4')")

    def test_departments(self):
        """IT department = Software Engineering + Network Engineering. A subject for
        the whole department, one for chosen majors, department Telegram chat."""
        from datetime import date as _d, datetime as _dt, timedelta as _td
        sent, photos = [], []
        orig_send, orig_now, orig_photo, orig_post = (appmod._telegram_send_one, appmod.Settings.now,
                                                      appmod.telegram_post_photo, appmod.telegram_post)

        class R:
            ok, status_code = True, 200
        appmod._telegram_send_one = lambda token, chat_id, text, timeout, photo=None: sent.append((chat_id, text, photo))
        appmod.telegram_post_photo = lambda token, chat, png, caption, timeout=10: photos.append((chat, caption)) or R()
        appmod.telegram_post = lambda token, chat, text, timeout=10: photos.append((chat, text)) or R()
        tz = appmod.ZoneInfo("Asia/Phnom_Penh")
        day = _d(2026, 11, 30) - _td(days=_d(2026, 11, 30).weekday()) + _td(days=2)   # a Wednesday
        clock = {"now": _dt.combine(day, _dt.min.time(), tz).replace(hour=7)}
        appmod.Settings.now = lambda self: clock["now"]
        uids = {"5E000001": ("Sok SE", "Software Engineering"), "4E000002": ("Nita NE", "Network Engineering"),
                "B1000003": ("Bopha Biz", "Banking")}
        try:
            self.login()
            set_settings(telegram_bot_token="T", telegram_chat_id="-100main", summary_sent_day="")
            for uid, (name, major) in uids.items():
                self.c.post("/students/save", data={"uid": uid, "name": name, "major": major, "year": "1"})
            with appmod.db() as conn:
                conn.execute("UPDATE students SET created_at = '2020-01-01T00:00:00' WHERE uid IN ('5E000001','4E000002','B1000003')")
            r = self.c.post("/departments/save", data={"name": "IT", "chat_id": "-100it",
                                                       "new_majors": "software engineering, Network Engineering"})
            self.assertEqual(r.status_code, 302)
            with appmod.db() as conn:
                it = conn.execute("SELECT id FROM departments WHERE name = 'IT'").fetchone()["id"]
                self.assertEqual(appmod.dept_map(conn)["software engineering"]["name"], "IT")
            self.c.post("/subjects/save", data={"code": "IT101", "name": "Programming Fundamentals", "year": "1",
                                                "audience": "dept", "department_id": it})
            self.c.post("/subjects/save", data={"code": "NE101", "name": "Routing Basics", "year": "1",
                                                "audience": "majors", "majors": "Network Engineering"})
            with appmod.db() as conn:
                ids = {r["code"]: r["id"] for r in conn.execute("SELECT id, code FROM subjects WHERE code IN ('IT101','NE101')").fetchall()}
            self.c.post("/timetable/save", data={"subject_id": ids["IT101"], "weekday": day.weekday(), "start_time": "07:30",
                                                 "end_time": "09:00", "room": "IT1"})
            self.c.post("/timetable/save", data={"subject_id": ids["NE101"], "weekday": day.weekday(), "start_time": "07:30",
                                                 "end_time": "09:00", "room": "NE1"})
            with appmod.db() as conn:
                conn.execute("UPDATE timetable SET created_at = '2020-01-01T00:00:00' WHERE subject_id IN (?, ?)",
                             (ids["IT101"], ids["NE101"]))

            def tap(uid, room):
                return self.c.post("/api/scan", data={"uid": uid, "device": "t", "room": room},
                                   headers=self.key).data.decode().strip().split("|")
            clock["now"] = clock["now"].replace(hour=7, minute=25)
            self.assertEqual(tap("5E000001", "IT1")[0], "IN")          # IT student, IT-wide subject
            self.assertEqual(tap("B1000003", "IT1")[2], "Not your class")
            self.assertEqual(tap("5E000001", "NE1")[2], "Not your class")  # NE only
            self.assertEqual(tap("4E000002", "NE1")[0], "IN")
            self.scan("5E000001"); self.scan("B1000003")             # gate check-ins for the daily summary

            r = self.c.get(f"/classes?date={day}")
            self.assertIn("All of IT, Year 1", r.data.decode())
            self.assertIn("Network Engineering, Year 1", r.data.decode())
            self.assertIn(b"IT \xc2\xb7 Software Engineering", self.c.get(f"/history?date={day}").data)  # grouped by department
            self.assertEqual(self.c.get("/departments").status_code, 200)

            sent.clear()
            clock["now"] = clock["now"].replace(hour=9, minute=5)
            appmod.close_due_sessions()
            import time as _t; _t.sleep(0.3)
            summaries = [x for x in sent if "Class summary" in x[1]]
            self.assertEqual(sorted(x[0] for x in summaries), ["-100it", "-100it"])   # department chat, not main
            it101 = next(x for x in summaries if "IT101" in x[1])
            self.assertIn("Came <b>1/2</b>", it101[1])                # Sok came, Nita absent; Banking not counted

            photos.clear()
            self.assertEqual(appmod.send_daily_summary(force=True), "sent")
            chats = [c for c, _x in photos]
            self.assertIn("-100main", chats)
            self.assertIn("-100it", chats)
            it_text = next(x for c, x in photos if c == "-100it")
            self.assertIn("Daily attendance · IT", it_text)
            self.assertNotIn("Bopha", it_text)                          # Banking isn't in IT
            main_text = next(x for c, x in photos if c == "-100main")
            self.assertIn("Banking, Year 1", main_text)                 # main channel: everyone

            # deleting the department keeps majors and students
            self.c.post(f"/departments/{it}/delete")
            with appmod.db() as conn:
                self.assertEqual(appmod.dept_map(conn), {})
                self.assertIsNotNone(conn.execute("SELECT 1 FROM majors WHERE name = 'Network Engineering'").fetchone())
        finally:
            appmod._telegram_send_one, appmod.Settings.now = orig_send, orig_now
            appmod.telegram_post_photo, appmod.telegram_post = orig_photo, orig_post
            set_settings(telegram_bot_token="", telegram_chat_id="", summary_sent_day="")
            with appmod.db() as conn:
                conn.execute("DELETE FROM subjects WHERE code IN ('IT101', 'NE101')")
                conn.execute("DELETE FROM students WHERE uid IN ('5E000001','4E000002','B1000003')")
                conn.execute("DELETE FROM departments")

    def test_university_features(self):
        """Lecturer accounts, excused leave, cancel / reschedule, eligibility, repeaters,
        terms + promote, photos, Telegram /me."""
        from datetime import date as _d, datetime as _dt, timedelta as _td
        import io as _io
        from PIL import Image
        sent, posts = [], []
        orig = (appmod._telegram_send_one, appmod.Settings.now, appmod.telegram_post)

        class R:
            ok, status_code = True, 200
            text = "{}"
        appmod._telegram_send_one = lambda token, chat_id, text, timeout, photo=None: sent.append((chat_id, text, photo))
        appmod.telegram_post = lambda token, chat, text, timeout=10: posts.append((chat, text)) or R()
        tz = appmod.ZoneInfo("Asia/Phnom_Penh")
        day = _d(2026, 11, 30)                     # Monday
        clock = {"now": _dt.combine(day, _dt.min.time(), tz).replace(hour=7)}
        appmod.Settings.now = lambda self: clock["now"]
        at = lambda d, h, m=0: _dt.combine(d, _dt.min.time(), tz).replace(hour=h, minute=m)  # noqa: E731
        uids = {"F1000001": ("Phy One", "Physics", "901"), "F1000002": ("Phy Two", "Physics", "902"),
                "F1000003": ("Phy Three", "Physics", "903"), "C4000004": ("Chem Repeat", "Chemistry", "904")}
        try:
            self.login()
            set_settings(telegram_bot_token="T", telegram_chat_id="-100main")
            for uid, (name, major, chat) in uids.items():
                self.c.post("/students/save", data={"uid": uid, "name": name, "major": major, "year": "1", "chat_id": chat})
            with appmod.db() as conn:
                conn.execute("UPDATE students SET created_at = '2020-01-01T00:00:00' WHERE uid IN ('F1000001', 'F1000002', 'F1000003', 'C4000004')")
                ids = {r["uid"]: r["id"] for r in conn.execute("SELECT id, uid FROM students WHERE uid IN ('F1000001', 'F1000002', 'F1000003', 'C4000004')").fetchall()}
            # 6. a term around the test days
            self.c.post("/terms/save", data={"name": "Test Semester", "start_day": "2026-11-01", "end_day": "2027-02-28"})
            # 1. lecturer accounts
            for u in ("lect1", "lect2"):
                self.c.post("/settings/admins/add", data={"role": "lecturer", "username": u, "full_name": u.upper(), "password": "lecturer123"})
            with appmod.db() as conn:
                l1 = conn.execute("SELECT id FROM admins WHERE username = 'lect1'").fetchone()["id"]
            self.c.post("/subjects/save", data={"code": "PH101", "name": "Mechanics", "year": "1", "audience": "majors",
                                                "majors": "Physics", "lecturer_id": l1})
            with appmod.db() as conn:
                sid = conn.execute("SELECT id, lecturer FROM subjects WHERE code = 'PH101'").fetchone()
                self.assertEqual(sid["lecturer"], "LECT1")            # name taken from the account
                sid = sid["id"]
            self.c.post("/timetable/save", data={"subject_id": sid, "weekday": "0", "start_time": "07:30", "end_time": "09:00", "room": "P1"})
            with appmod.db() as conn:
                tid = conn.execute("SELECT id FROM timetable WHERE subject_id = ?", (sid,)).fetchone()["id"]
                conn.execute("UPDATE timetable SET created_at = '2020-01-01T00:00:00' WHERE id = ?", (tid,))
            # 5. repeater added, one student exempt
            self.c.post(f"/subjects/{sid}/students", data={"mode": "add", "student_id": ids["C4000004"]})
            self.c.post(f"/subjects/{sid}/students", data={"mode": "remove", "student_id": ids["F1000003"]})
            self.assertIn(b"Chem Repeat", self.c.get(f"/subjects/{sid}").data)
            # 2. leave for Phy Two on that Monday
            self.c.post(f"/students/{ids['F1000002']}/leave", data={"first_day": str(day), "reason": "Sick"})

            def tap(uid, room, h, m=0, d=day):
                clock["now"] = at(d, h, m)
                return self.c.post("/api/scan", data={"uid": uid, "device": "t", "room": room}, headers=self.key).data.decode().strip()
            self.assertTrue(tap("F1000001", "P1", 7, 25).startswith("IN|"))
            self.assertTrue(tap("C4000004", "P1", 7, 26).startswith("IN|"))     # repeater accepted
            self.assertTrue(tap("F1000003", "P1", 7, 27).endswith("Not your class"))  # exempt
            sent.clear()
            clock["now"] = at(day, 9, 5)
            appmod.close_due_sessions()
            import time as _t; _t.sleep(0.3)
            summary = next(x for x in sent if "Class summary" in x[1])
            self.assertIn("Came <b>2/2</b>", summary[1])
            self.assertIn("Excused: Phy Two", summary[1])
            with appmod.db() as conn:
                st2 = conn.execute("SELECT status, note FROM class_attendance WHERE student_id = ?", (ids["F1000002"],)).fetchone()
            self.assertEqual((st2["status"], st2["note"]), ("Excused", "Sick"))

            # 1. lecturer logs in: own classes only, can mark, can't open admin pages
            lc = appmod.app.test_client()
            r = lc.post("/login", data={"username": "lect1", "password": "lecturer123"})
            self.assertIn("/classes", r.headers["Location"])
            self.assertIn(b"PH101", lc.get(f"/classes?date={day}").data)
            self.assertEqual(lc.get("/students").status_code, 302)
            self.assertEqual(lc.get("/settings").status_code, 302)
            lc.post(f"/classes/{tid}/{day}/mark", data={"student_id": ids["F1000001"], "status": "Late"})
            other = appmod.app.test_client()
            other.post("/login", data={"username": "lect2", "password": "lecturer123"})
            other.post(f"/classes/{tid}/{day}/mark", data={"student_id": ids["F1000001"], "status": "Absent"})
            with appmod.db() as conn:
                r1 = conn.execute("SELECT status, marked_by FROM class_attendance WHERE student_id = ? AND day = ?",
                                  (ids["F1000001"], str(day))).fetchone()
            self.assertEqual((r1["status"], r1["marked_by"]), ("Late", "LECT1"))  # lect2 was refused
            self.assertNotIn(b"PH101", other.get(f"/classes?date={day}").data)

            # 3. next Monday cancelled: taps refused, nobody absent
            nxt = day + _td(days=7)
            lc.post(f"/classes/{tid}/{nxt}/cancel", data={"reason": "Conference"})
            self.assertTrue(tap("F1000001", "P1", 7, 25, nxt).endswith("Class cancelled"))
            clock["now"] = at(nxt, 9, 5)
            appmod.close_due_sessions()
            with appmod.db() as conn:
                self.assertIsNone(conn.execute("SELECT 1 FROM class_attendance WHERE day = ?", (str(nxt),)).fetchone())
            # ... and the Monday after is moved to Tuesday 10:00 in room P9
            n2 = day + _td(days=14)
            lc.post(f"/classes/{tid}/{n2}/reschedule", data={"new_day": str(n2 + _td(days=1)), "start_time": "10:00",
                                                              "end_time": "11:00", "room": "p9"})
            self.assertTrue(tap("F1000001", "P1", 7, 25, n2).endswith("Class cancelled"))
            self.assertTrue(tap("F1000001", "P9", 10, 2, n2 + _td(days=1)).startswith("IN|"))

            # 4. eligibility (lecturer) + Excel
            clock["now"] = at(n2 + _td(days=1), 12)
            r = lc.get(f"/reports/eligibility?subject={sid}")
            self.assertEqual(r.status_code, 200)
            self.assertIn(b"Phy One", r.data)
            r = lc.get(f"/reports/eligibility.xlsx?subject={sid}")
            from openpyxl import load_workbook
            ws = load_workbook(_io.BytesIO(r.data)).active
            vals = [c.value for row in ws.iter_rows() for c in row]
            self.assertIn("Eligible", vals)

            # 7. photo
            img = Image.new("RGB", (600, 800), (200, 120, 90))
            buf = _io.BytesIO(); img.save(buf, "PNG"); buf.seek(0)
            self.c.post("/students/save", data={"id": ids["F1000001"], "uid": "F1000001", "name": "Phy One", "major": "Physics",
                                                "year": "1", "chat_id": "901", "photo": (buf, "me.png")},
                        content_type="multipart/form-data")
            with appmod.app.test_request_context():
                url = appmod.photo_url(ids["F1000001"])
            r = appmod.app.test_client().get(url)
            self.assertEqual((r.status_code, r.mimetype), (200, "image/jpeg"))
            self.assertEqual(Image.open(_io.BytesIO(r.data)).size, (320, 320))
            self.assertEqual(appmod.app.test_client().get(url.replace(url.split("/")[-1], "x" * 20 + ".jpg")).status_code, 404)
            scans = appmod.app.test_client().get("/api/scans?room=P9").get_json()
            self.assertTrue(scans and scans[0]["photo"])
            self.assertEqual(appmod.app.test_client().get("/display?room=P9").status_code, 200)
            self.assertIn("session", appmod.app.test_client().get("/api/room?room=P9").get_json())

            # 8. Telegram /me
            secret = setting("telegram_webhook_secret")
            hook = lambda chat, text: appmod.app.test_client().post(f"/api/telegram/{secret}", json={  # noqa: E731
                "message": {"chat": {"id": chat, "type": "private"}, "text": text}})
            posts.clear()
            hook(901, "/me")
            self.assertTrue(posts and posts[-1][0] == "901" and "PH101" in posts[-1][1] and "%" in posts[-1][1])
            hook(5555, "/start")
            self.assertIn("5555", posts[-1][1])
            self.assertEqual(appmod.app.test_client().post("/api/telegram/wrong", json={}).status_code, 404)

            # 6. promote
            self.c.post("/students/promote", data={"final_year": "4"})
            with appmod.db() as conn:
                self.assertEqual(conn.execute("SELECT year FROM students WHERE id = ?", (ids["F1000001"],)).fetchone()["year"], 2)
            for page in ("/terms", "/timetable", f"/students/{ids['F1000002']}", "/account", f"/classes/{tid}/{day}"):
                self.assertEqual(self.c.get(page).status_code, 200, page)
        finally:
            appmod._telegram_send_one, appmod.Settings.now, appmod.telegram_post = orig
            set_settings(telegram_bot_token="", telegram_chat_id="")
            with appmod.db() as conn:
                conn.execute("DELETE FROM subjects WHERE code = 'PH101'")
                conn.execute("DELETE FROM students WHERE uid IN ('F1000001', 'F1000002', 'F1000003', 'C4000004')")
                conn.execute("DELETE FROM terms")
                conn.execute("DELETE FROM admins WHERE username IN ('lect1', 'lect2')")

    def test_lcd_sanitize(self):
        self.assertEqual(appmod.lcd_name("សុខា"), "Student")
        self.assertEqual(appmod.lcd_text("a|b" + "x" * 30), ("ab" + "x" * 30)[:16])

    def test_public_view(self):
        c = appmod.app.test_client()  # not logged in
        self.scan("DEADBEEF")
        r = c.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Admin login", r.data)
        self.assertNotIn(b"Try a card", r.data)
        self.assertEqual(c.get("/history").status_code, 200)
        self.assertNotIn(b"Download CSV", c.get("/history").data)
        scans = c.get("/api/scans").get_json()
        self.assertTrue(scans and all(s["uid"] is None for s in scans))  # UIDs hidden
        self.login()
        self.assertTrue(any(s["uid"] == "DEADBEEF" for s in self.c.get("/api/scans").get_json()))

    def test_requires_login(self):
        c = appmod.app.test_client()
        for path in ["/students", "/settings", "/export", "/export.csv"]:
            r = c.get(path)
            self.assertEqual(r.status_code, 302, path)
            self.assertIn("/login", r.headers["Location"])
        for path in ["/simulate", "/test-telegram", "/students/save", "/settings/general",
                     "/settings/device-key", "/settings/admins/add", "/students/1/delete"]:
            self.assertEqual(c.post(path, data={"uid": "AA", "name": "x"}).status_code, 302, path)
        self.assertEqual(c.post("/login", data={"username": "admin", "password": "nope"}).status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
