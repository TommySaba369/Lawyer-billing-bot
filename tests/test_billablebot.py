import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime

from billablebot import server
from billablebot.calls import CallLogError, digits, import_calls, parse_call_log, parse_duration, parse_when
from billablebot.db import Store
from billablebot.drafts import build_day, clean_title, describe, match_matter, round_hours
from billablebot.tracker import Tracker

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


class CallTests(unittest.TestCase):
    def test_durations_and_dates(self):
        self.assertEqual(parse_duration("4:32"), 272)
        self.assertEqual(parse_duration("0:04:32"), 272)
        self.assertEqual(parse_duration("272"), 272)
        self.assertEqual(parse_duration("5", "Minutes"), 300)
        self.assertEqual(parse_duration("4m 32s"), 272)
        self.assertEqual(parse_when("03/02/2026 9:15 AM"), datetime(2026, 3, 2, 9, 15))
        self.assertEqual(parse_when("2026-03-02 14:05:00"), datetime(2026, 3, 2, 14, 5))

    def test_office_system_export_with_from_and_to(self):
        text = (
            "Call Log Report\n\n"
            "Start Time,From,To,Direction,Duration,Contact Name\n"
            "03/02/2026 9:15 AM,+15552014410,+15557770000,Inbound,0:12:30,Dana Hartwell\n"
            "03/02/2026 10:40 AM,+15557770000,(555) 318-2299,Outbound,0:03:10,\n"
            "03/02/2026 11:00 AM,+15557770000,555-201-4410,Outbound,0:00:00,Dana Hartwell\n"
            "03/02/2026 1:05 PM,+15559990000,+15557770000,Inbound,0:20:00,\n"
        )
        calls = parse_call_log(text)
        self.assertEqual([c["seconds"] for c in calls], [750, 190, 1200])  # missed call dropped
        self.assertEqual([digits(c["number"]) for c in calls], ["5552014410", "5553182299", "5559990000"])

    def test_carrier_export_with_separate_date_and_time(self):
        text = "Date,Time,Number,Minutes\n3/2/26,9:15 AM,555-201-4410,13\n"
        calls = parse_call_log(text)
        self.assertEqual(calls[0]["start"], datetime(2026, 3, 2, 9, 15))
        self.assertEqual(calls[0]["seconds"], 780)
        with self.assertRaises(CallLogError):
            parse_call_log("a,b\n1,2\n")

    def test_carrier_bill_style_with_preamble_and_min_column(self):
        text = (
            "Wireless number,555-777-0000\nBill cycle,Feb 10 - Mar 09\n\n"
            "Date,Time,Number,Rate,Usage Type,Origination,Destination,Min.,Airtime Charges,Total\n"
            "03/02/2026,9:15 AM,555-201-4410,Peak,PlanAllow,Tampa FL,Orlando FL,13,--,--\n"
            "03/02/2026,4:45 PM,555-318-2299,Peak,PlanAllow,Tampa FL,Incoming CL,2,--,--\n"
        )
        calls = parse_call_log(text)
        self.assertEqual([(c["start"].hour, c["seconds"], digits(c["number"])) for c in calls],
                         [(9, 780, "5552014410"), (16, 120, "5553182299")])

    def test_import_matches_by_phone_and_dedupes(self):
        store = new_store()
        mid = store.add_matter("Hartwell", "Hartwell v. Mason", "", None, "(555) 201-4410")
        text = "Date,Time,Number,Minutes\n3/2/26,9:15 AM,+1 555-201-4410,13\n3/2/26,2:00 PM,555-000-1111,4\n"
        self.assertEqual(import_calls(store, text), {"found": 2, "imported": 2, "duplicates": 0})
        self.assertEqual(import_calls(store, text)["imported"], 0)
        drafts, loose = build_day(store.segments_for_day(DAY), store.matters())
        self.assertEqual(drafts[0]["matter_id"], mid)
        self.assertEqual(drafts[0]["hours"], 0.3)
        self.assertEqual(drafts[0]["description"], "Telephone conference with (555) 201-4410")
        self.assertEqual(loose[0]["title"], "Call with (555) 000-1111")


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
