import json
import os
import sys
import urllib.parse
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone

from billablebot import firm, server
from billablebot.db import Store
from billablebot.outlook import Calendar, CalendarError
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


class FakeMicrosoft:
    """Stands in for the Microsoft sign-in and calendar services."""

    def __init__(self):
        self.posts, self.gets = [], []

    def post(self, url, fields):
        self.posts.append((url, fields))
        return {"access_token": "AT", "refresh_token": "RT%d" % len(self.posts), "expires_in": 3600}

    def get(self, url, token):
        self.gets.append(url)
        assert token == "AT"
        if "/me?" in url:
            return {"displayName": "Pat Lawyer", "mail": "pat@firm.example"}
        if "page2" in url:
            return {"value": [self.event("e3", "2026-03-02T20:00:00.0000000", "Lunch", [], online=False, all_day=True)]}
        return {
            "value": [
                self.event("e1", "2026-03-02T15:00:00.0000000", "Settlement call",
                           [("Dana Hartwell", "dana@hartwell.example"), ("Pat Lawyer", "PAT@firm.example"), ("", "jm@mason.example")]),
                self.event("e2", "2026-03-02T18:00:00.0000000", "Cancelled thing", [], cancelled=True),
            ],
            "@odata.nextLink": "https://graph.microsoft.com/v1.0/page2",
        }

    @staticmethod
    def event(eid, start, subject, people, online=True, cancelled=False, all_day=False):
        end = start[:11] + "%02d" % (int(start[11:13]) + 1) + start[13:]
        return {
            "id": eid, "subject": subject, "start": {"dateTime": start, "timeZone": "UTC"},
            "end": {"dateTime": end, "timeZone": "UTC"}, "isOnlineMeeting": online, "isCancelled": cancelled,
            "isAllDay": all_day, "organizer": {"emailAddress": {"name": "Pat Lawyer", "address": "pat@firm.example"}},
            "attendees": [{"emailAddress": {"name": n, "address": a}} for n, a in people],
        }


GUID_A, GUID_B = "11111111-2222-3333-4444-555555555555", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
MEETING_START = datetime(2026, 3, 2, 15, 0, tzinfo=timezone.utc).timestamp()


class CalendarTests(unittest.TestCase):
    def connect(self):
        self.store = new_store()
        self.ms = FakeMicrosoft()
        self.cal = Calendar(self.store, "http://localhost:47615/auth/callback", post=self.ms.post, get=self.ms.get)
        url = self.cal.begin(GUID_A, GUID_B)
        self.query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.assertIn(f"/{GUID_B}/oauth2/v2.0/authorize", url)
        self.cal.finish("CODE", self.query["state"])

    def test_sign_in_and_sync(self):
        self.connect()
        self.assertEqual(self.query["code_challenge_method"], "S256")
        self.assertIn("Calendars.Read", self.query["scope"])
        self.assertNotIn("Write", self.query["scope"])
        token_url, fields = self.ms.posts[0]
        self.assertEqual((fields["grant_type"], fields["code"]), ("authorization_code", "CODE"))
        self.assertTrue(fields["code_verifier"])
        status = self.cal.status()
        self.assertTrue(status["connected"])
        self.assertEqual(status["account"], "pat@firm.example")
        events = self.store.events_between(0, 10 ** 11)
        self.assertEqual([e["subject"] for e in events], ["Settlement call"])  # cancelled and all-day dropped
        self.assertEqual(events[0]["attendees"], ["Dana Hartwell", "jm@mason.example"])  # the user is left out
        self.assertEqual(events[0]["start"], MEETING_START)

    def test_bad_state_is_rejected(self):
        self.store = new_store()
        cal = Calendar(self.store, "http://localhost/x", post=None, get=None)
        cal.begin(GUID_A, GUID_B)
        with self.assertRaises(CalendarError):
            cal.finish("CODE", "wrong")
        with self.assertRaises(CalendarError):
            cal.begin("not-an-id", GUID_B)

    def test_token_is_refreshed_after_restart(self):
        self.connect()
        again = Calendar(self.store, "http://localhost/x", post=self.ms.post, get=self.ms.get)
        again.sync(now=MEETING_START)
        self.assertEqual(self.ms.posts[-1][1]["grant_type"], "refresh_token")
        self.assertEqual(self.ms.posts[-1][1]["refresh_token"], "RT1")

    def test_teams_time_is_labelled_with_the_meeting_and_matched_by_attendee(self):
        self.connect()
        mid = self.store.add_matter("Hartwell Industries", "Hartwell v. Mason", "Dana Hartwell")
        tracker = Tracker(self.store, poll=5, calendar=self.cal)
        now = MEETING_START + 600
        self.assertEqual(tracker.label(now, "ms-teams.exe", "Microsoft Teams"),
                         "Meeting: Settlement call (with Dana Hartwell, jm@mason.example)")
        self.assertEqual(tracker.label(now, "WINWORD.EXE", "Brief.docx - Word"), "Brief.docx - Word")
        self.assertEqual(tracker.label(MEETING_START + 7200, "ms-teams.exe", "Chat | Microsoft Teams"), "Chat | Microsoft Teams")
        tracker.record(now, "ms-teams.exe", tracker.label(now, "ms-teams.exe", "Microsoft Teams"))
        day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        drafts, loose = build_day(self.store.segments_for_day(day), self.store.matters())
        self.assertEqual((drafts[0]["matter_id"], loose), (mid, []))
        self.assertEqual(drafts[0]["description"], "Conference with Dana Hartwell, jm@mason.example re: Settlement call")

    def test_day_view_lists_meetings_and_disconnect_clears(self):
        self.connect()
        api = server.Api(self.store, Tracker(self.store), calendar=self.cal)
        day = datetime.fromtimestamp(MEETING_START).strftime("%Y-%m-%d")
        meetings = api.day(day)["meetings"]
        self.assertEqual((meetings[0]["subject"], meetings[0]["hours"]), ("Settlement call", 1.0))
        api.post("/api/calendar/disconnect", {})
        self.assertFalse(api.day(day)["calendar"]["connected"])
        self.assertEqual(api.day(day)["meetings"], [])

    def test_token_protection_round_trip(self):
        from billablebot import secret
        stored = secret.protect("refresh-token-value")
        self.assertEqual(secret.unprotect(stored), "refresh-token-value")
        if sys.platform == "win32":
            self.assertNotIn("refresh-token-value", stored)


class FirmTests(unittest.TestCase):
    LIST = "Client,Matter Name,Keywords,Hourly Rate\nHartwell,Hartwell v. Mason,\"Mason Supply, 24-CV-1187\",$425\nOkafor,Estate planning,,\n,,,\n"

    def test_matter_list_import_adds_only_new(self):
        store = new_store()
        store.add_matter("hartwell", "HARTWELL V. MASON", "mine")
        self.assertEqual(firm.import_matters(store, self.LIST), {"found": 2, "added": 1, "skipped": 1})
        matters = store.matters()
        self.assertEqual([(m["client"], m["keywords"]) for m in matters], [("hartwell", "mine"), ("Okafor", "")])
        store.archive_matter(matters[1]["id"])
        self.assertEqual(firm.import_matters(store, self.LIST)["added"], 0)  # a removed matter stays removed
        with self.assertRaises(firm.MatterListError):
            firm.parse_matters("a,b\n1,2\n")

    def test_export_round_trips(self):
        store, other = new_store(), new_store()
        firm.import_matters(store, self.LIST)
        firm.import_matters(other, firm.export_matters(store))
        strip = lambda ms: [(m["client"], m["name"], m["keywords"], m["rate"]) for m in ms]
        self.assertEqual(strip(other.matters()), strip(store.matters()))
        self.assertEqual(strip(store.matters())[0], ("Hartwell", "Hartwell v. Mason", "Mason Supply, 24-CV-1187", 425.0))

    def test_files_next_to_the_program(self):
        store, folder = new_store(), tempfile.mkdtemp()
        firm.load_firm_files(store, folder)  # no files: nothing happens
        with open(os.path.join(folder, firm.MATTERS_FILE), "w") as f:
            f.write(self.LIST)
        with open(os.path.join(folder, firm.FIRM_FILE), "w") as f:
            json.dump({"client_id": GUID_A, "tenant_id": GUID_B}, f)
        firm.load_firm_files(store, folder)
        firm.load_firm_files(store, folder)
        self.assertEqual(len(store.matters()), 2)
        self.assertEqual((store.get_setting("cal_client"), store.get_setting("cal_tenant")), (GUID_A, GUID_B))
        with open(os.path.join(folder, firm.FIRM_FILE), "w") as f:
            f.write("{broken")
        firm.load_firm_files(store, folder)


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
        self.assertIn("2026-03-02,,Hartwell,Hartwell v. Mason,0.8,Work,400.00,320.00", csv_text)
        self.api.post("/api/timekeeper", {"name": "P. Lawyer"})
        self.assertIn("2026-03-02,P. Lawyer,Hartwell,", self.api.export_csv(DAY, DAY))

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
