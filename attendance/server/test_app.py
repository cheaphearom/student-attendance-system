"""Acceptance tests. Run:  python test_app.py   (uses a temporary database)"""
import os
import tempfile
import unittest

_tmp = tempfile.mkdtemp()
os.environ.update(DB_PATH=os.path.join(_tmp, "test.db"), DEVICE_API_KEY="test-key",
                  ADMIN_PASSWORD="pw", TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="",
                  SERIAL_PORT="", SCAN_COOLDOWN_SECONDS="10", CHECKOUT_AFTER_MINUTES="60")

import app as appmod  # noqa: E402

UID = "31C1BA75"
KEY = {"X-API-Key": "test-key"}


class AttendanceTest(unittest.TestCase):
    def setUp(self):
        self.c = appmod.app.test_client()

    def scan(self, uid=UID, headers=KEY):
        return self.c.post("/api/scan", data={"uid": uid, "device": "test"}, headers=headers)

    def login(self):
        self.c.post("/login", data={"password": "pw"})

    def test_flow(self):
        r = self.scan()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data.decode(), f"DENY|Unknown card|{UID}\n")

        self.login()
        r = self.c.get("/students")
        self.assertIn(UID.encode(), r.data)  # unknown UID offered as chip

        self.c.post("/students/save", data={"uid": "31 c1 ba 75", "name": "សុខា Sokha",
                                             "student_code": "S001", "class_name": "12A"})

        r = self.scan()
        reply = r.data.decode().strip()
        self.assertTrue(reply.startswith("IN|Hi Sokha|IN "), reply)
        res, l1, l2 = reply.split("|")
        self.assertTrue(len(l1) <= 16 and len(l2) <= 16 and l1.isascii() and l2.isascii())

        r = self.scan()
        self.assertEqual(r.data.decode().split("|")[0], "INFO")
        self.assertIn("Already scanned", r.data.decode())

        r = self.scan(headers={"X-API-Key": "wrong"})
        self.assertEqual(r.status_code, 401)
        r = self.scan(headers={})
        self.assertEqual(r.status_code, 401)

        for page in ["/", "/students", "/history", "/history?date=2020-01-01", "/export", "/api/scans"]:
            self.assertEqual(self.c.get(page).status_code, 200, page)

        day = appmod.now().date().isoformat()
        r = self.c.get(f"/export.csv?start={day}&end={day}")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data.startswith(b"\xef\xbb\xbf"))  # UTF-8 BOM
        text = r.data.decode("utf-8-sig")
        self.assertIn("សុខា Sokha", text)
        self.assertIn("S001", text)
        self.assertIn(day, text)

    def test_checkout_and_concurrency(self):
        import threading
        self.login()
        self.c.post("/students/save", data={"uid": "AABBCCDD", "name": "Dara"})
        replies = []
        threads = [threading.Thread(target=lambda: replies.append(
            appmod.app.test_client().post("/api/scan", data={"uid": "AABBCCDD"}, headers=KEY).data.decode()))
            for _ in range(5)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(r.startswith("IN|") for r in replies), 1, replies)

        old = appmod.CHECKOUT_AFTER_MINUTES, appmod.SCAN_COOLDOWN_SECONDS
        appmod.CHECKOUT_AFTER_MINUTES, appmod.SCAN_COOLDOWN_SECONDS = 0, 0
        try:
            self.assertTrue(self.scan("AABBCCDD").data.decode().startswith("OUT|Bye Dara|OUT "))
            self.assertIn("Done for today", self.scan("AABBCCDD").data.decode())
        finally:
            appmod.CHECKOUT_AFTER_MINUTES, appmod.SCAN_COOLDOWN_SECONDS = old

    def test_lcd_sanitize(self):
        self.assertEqual(appmod.lcd_name("សុខា"), "Student")
        self.assertEqual(appmod.lcd_text("a|b" + "x" * 30), ("ab" + "x" * 30)[:16])

    def test_requires_login(self):
        c = appmod.app.test_client()
        self.assertEqual(c.get("/").status_code, 302)


if __name__ == "__main__":
    unittest.main(verbosity=2)
