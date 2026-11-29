"""Acceptance tests. Run:  python test_app.py

Uses a temporary SQLite file, or the database in DATABASE_URL if set
(point it at an EMPTY test database - tables are created and filled)."""
import os
import tempfile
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
        # before setup, everything redirects to /setup
        r = c.get("/")
        assert r.status_code == 302 and "/setup" in r.headers["Location"], r.headers.get("Location")
        r = c.post("/setup", data={"school_name": "Test School", "username": "admin",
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
                                             "student_code": "S001", "class_name": "12A"})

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

    def test_lcd_sanitize(self):
        self.assertEqual(appmod.lcd_name("សុខា"), "Student")
        self.assertEqual(appmod.lcd_text("a|b" + "x" * 30), ("ab" + "x" * 30)[:16])

    def test_public_view(self):
        c = appmod.app.test_client()  # not logged in
        self.scan("DEADBEEF")
        r = c.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Admin login", r.data)
        self.assertNotIn(b"Simulate scan", r.data)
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
