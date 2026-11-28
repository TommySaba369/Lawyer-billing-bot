"""Start Billable Bot: background tracker plus the local dashboard."""

import argparse
import sys
import time
import webbrowser
from datetime import date, datetime

from . import firm, server
from .db import Store
from .outlook import Calendar
from .tracker import Tracker


def seed_demo(store):
    """Fill today with sample activity so the dashboard can be tried without waiting."""
    if store.matters(include_inactive=True):
        return
    store.add_matter("Hartwell Industries", "Hartwell v. Mason Supply", "Hartwell, Mason Supply, 24-CV-1187", 425)
    store.add_matter("Okafor", "Estate planning", "Okafor trust, Okafor will", 350)
    store.add_matter("Riverbend HOA", "General counsel", "Riverbend", 300)
    t = datetime.combine(date.today(), datetime.min.time()).timestamp() + 9 * 3600
    sample = [
        ("winword.exe", "Hartwell - Motion to Compel (draft 3).docx - Word", 52),
        ("outlook.exe", "RE: Hartwell deposition schedule - Message (HTML)", 9),
        ("msedge.exe", "Westlaw Precision - discovery sanctions Rule 37 - Personal - Microsoft Edge", 31),
        ("acrobat.exe", "Okafor trust - signed amendment.pdf - Adobe Acrobat Pro (64-bit)", 22),
        ("winword.exe", "Okafor will - revisions.docx - Word", 37),
        ("outlook.exe", "Inbox - Outlook", 14),
        ("excel.exe", "Riverbend 2026 assessment schedule.xlsx - Excel", 18),
        ("chrome.exe", "ESPN: Scores and Highlights - Google Chrome", 6),
        ("winword.exe", "Hartwell - Motion to Compel (draft 3).docx - Word", 41),
    ]
    for app, title, minutes in sample:
        store.add_segment(t, t + minutes * 60, app, title)
        t += minutes * 60 + 120


def main(argv=None):
    parser = argparse.ArgumentParser(description="Automatic time tracking for lawyers.")
    parser.add_argument("--background", action="store_true", help="start without opening the dashboard")
    parser.add_argument("--demo", action="store_true", help="load sample data for a quick look around")
    args = parser.parse_args(argv)

    store = Store()
    calendar = Calendar(store, f"http://localhost:{server.PORT}/auth/callback")
    tracker = Tracker(store, calendar=calendar)
    api = server.Api(store, tracker, calendar=calendar)
    try:
        httpd = server.make_server(api)
    except OSError:
        # Already running: just bring up the dashboard.
        if not args.background:
            webbrowser.open(server.url())
        return 0
    api.on_quit = httpd.shutdown

    if args.demo:
        seed_demo(store)
    firm.load_firm_files(store)
    tracker.start()
    calendar.start()
    if not args.background:
        webbrowser.open(server.url())
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    tracker.stop()
    time.sleep(0.1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
