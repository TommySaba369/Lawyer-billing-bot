import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime

from billablebot import server
from billablebot.db import Store
from billablebot.drafts import build_day, clean_title, describe, match_matter, round_hours
from billablebot.tracker import Tracker, idle_limit_for

DAY = "2026-03-02"
T0 = datetime(2026, 3, 2, 9, 0).timestamp()


def new_store():
    return Store(os.path.join(tempfile.mkdtemp(), "t.db"))


class DraftTests(unittest.TestCase):
    def test_rounding_up_to_six_minutes(self):
        self.assertEqual(round_hours(1), 0.1)
        self.assertEqual(round_hours(360), 0.1)
        self.assertEqual(round_hours(361), 0.2)
        self.assertEqual(round_hours(3600), 1.0)
        self.assertEqual(round_hours(52 * 60), 0.9)

    def test_titles(self):
        self.assertEqual(clean_title("Motion.docx - Word"), "Motion.docx")
        self.assertEqual(clean_title("Westlaw - Personal - Microsoft Edge"), "Westlaw")
        self.assertEqual(describe("WINWORD.EXE", "Motion.docx - Word"), "Draft/revise Motion.docx")
        self.assertEqual(describe("outlook.exe", "RE: Depo dates - Message (HTML)"), "Email RE: Depo dates")
        self.assertEqual(describe("ms-teams.exe", "Hartwell settlement call | Microsoft Teams"), "Conference: Hartwell settlement call")

    def test_meetings_get_a_longer_idle_allowance(self):
        self.assertEqual(idle_limit_for("ms-teams.exe"), 7200)
        self.assertEqual(idle_limit_for("WINWORD.EXE"), 300)

    def test_longest_keyword_wins(self):
        matters = [
            {"id": 1, "client": "Smith", "keywords": ""},
            {"id": 2, "client": "Jones", "keywords": "Smith Family Trust"},
        ]
        self.assertEqual(match_matter("smith family trust.docx", matters), 2)
        self.assertEqual(match_matter("Smith lease.docx", matters), 1)
        self.assertIsNone(match_matter("ESPN", matters))

    def test_build_day(self):
        store = new_store()
        mid = store.add_matter("Hartwell", "Hartwell v. Mason", "Mason Supply")
        store.add_segment(T0, T0 + 1800, "winword.exe", "Hartwell motion.docx - Word")
        store.add_segment(T0 + 1800, T0 + 2400, "chrome.exe", "ESPN - Google Chrome")
        store.add_segment(T0 + 2400, T0 + 3000, "winword.exe", "Hartwell motion.docx - Word")
        drafts, loose = build_day(store.segments_for_day(DAY), store.matters())
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["matter_id"], mid)
        self.assertEqual(drafts[0]["hours"], 0.7)
        self.assertEqual(drafts[0]["description"], "Draft/revise Hartwell motion.docx")
        self.assertEqual([u["seconds"] for u in loose], [600])


class TrackerTests(unittest.TestCase):
    def test_segments_extend_and_split(self):
        store = new_store()
        tracker = Tracker(store, poll=5)
        for i in range(3):
            tracker.record(T0 + i * 5, "winword.exe", "A.docx")
        tracker.record(T0 + 15, "outlook.exe", "Inbox")
        tracker.record(T0 + 600, "outlook.exe", "Inbox")  # after a break: new segment
        segs = store.segments_for_day(DAY)
        self.assertEqual([(s["app"], s["end"] - s["start"]) for s in segs],
                         [("winword.exe", 15), ("outlook.exe", 5), ("outlook.exe", 5)])


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.store = new_store()
        self.api = server.Api(self.store, Tracker(self.store))
        self.mid = self.store.add_matter("Hartwell", "Hartwell v. Mason", "", 400)
        self.store.add_segment(T0, T0 + 1800, "winword.exe", "Hartwell motion.docx - Word")
        self.store.add_segment(T0 + 1800, T0 + 2700, "msedge.exe", "Westlaw - Microsoft Edge")

    def test_full_flow(self):
        day = self.api.day(DAY)
        self.assertEqual(len(day["drafts"]), 1)
        self.assertEqual(len(day["unassigned"]), 1)

        self.api.post("/api/assign", {"date": DAY, "app": "msedge.exe", "title": "Westlaw - Microsoft Edge", "matter_id": self.mid})
        day = self.api.day(DAY)
        self.assertEqual(day["unassigned"], [])
        self.assertEqual(day["drafts"][0]["hours"], 0.8)

        self.api.post("/api/entries", {"date": DAY, "matter_id": self.mid, "hours": 0.8, "description": "Work", "from_draft": True})
        day = self.api.day(DAY)
        self.assertEqual(day["drafts"], [])
        self.assertEqual(len(day["entries"]), 1)

        csv_text = self.api.export_csv(DAY, DAY)
        self.assertIn("2026-03-02,Hartwell,Hartwell v. Mason,0.8,Work,400.00,320.00", csv_text)

        self.api.post("/api/entries/delete", {"id": day["entries"][0]["id"]})
        day = self.api.day(DAY)
        self.assertEqual(len(day["drafts"]), 1)  # tracked time returns

    def test_ignore_and_validation(self):
        self.api.post("/api/assign", {"date": DAY, "app": "msedge.exe", "title": "Westlaw - Microsoft Edge", "matter_id": "ignore"})
        self.assertEqual(self.api.day(DAY)["unassigned"], [])
        with self.assertRaises(server.BadRequest):
            self.api.post("/api/entries", {"date": DAY, "matter_id": self.mid, "hours": "abc"})
        with self.assertRaises(server.BadRequest):
            self.api.post("/api/entries", {"date": DAY, "matter_id": 999, "hours": 1})
        with self.assertRaises(server.BadRequest):
            self.api.post("/api/matters", {"client": "", "name": "x"})

    def test_http_guards(self):
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.api))
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)

        def call(path, host, data=None, headers=None):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers={"Host": host, **(headers or {})})
            try:
                with urllib.request.urlopen(req) as res:
                    return res.status, res.read()
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read()

        good = f"127.0.0.1:{server.PORT}"
        self.assertEqual(call(f"/api/day?date={DAY}", "evil.example")[0], 403)
        status, body = call(f"/api/day?date={DAY}", good)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["date"], DAY)
        self.assertEqual(call("/", good)[0], 200)
        self.assertEqual(call("/api/pause", good, b'{"paused": true}')[0], 403)  # missing custom header
        self.assertEqual(call("/api/pause", good, b'{"paused": true}', {"X-Billable-Bot": "1"})[0], 200)
        self.assertEqual(call("/api/day?date=nope", good)[0], 400)


if __name__ == "__main__":
    unittest.main()
