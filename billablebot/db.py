"""SQLite storage. One file on the local disk; nothing is ever sent anywhere."""

import json
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS matters (
    id INTEGER PRIMARY KEY,
    client TEXT NOT NULL,
    name TEXT NOT NULL,
    keywords TEXT NOT NULL DEFAULT '',
    rate REAL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL,
    matter_id INTEGER NOT NULL REFERENCES matters(id),
    hours REAL NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS segments (
    id INTEGER PRIMARY KEY,
    start REAL NOT NULL,
    end REAL NOT NULL,
    app TEXT NOT NULL,
    title TEXT NOT NULL,
    matter_id INTEGER,
    ignored INTEGER NOT NULL DEFAULT 0,
    entry_id INTEGER
);
CREATE INDEX IF NOT EXISTS segments_start ON segments(start);
CREATE INDEX IF NOT EXISTS entries_date ON entries(date);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    start REAL NOT NULL,
    end REAL NOT NULL,
    subject TEXT NOT NULL,
    attendees TEXT NOT NULL DEFAULT '[]',
    online INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS events_start ON events(start);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def data_dir():
    override = os.environ.get("BILLABLEBOT_HOME")
    if override:
        path = Path(override)
    elif sys.platform == "win32":
        path = Path(os.environ.get("APPDATA") or Path.home()) / "BillableBot"
    else:
        path = Path.home() / ".billablebot"
    path.mkdir(parents=True, exist_ok=True)
    return path


def day_bounds(date_str):
    """Local-time [start, end) epoch seconds for a YYYY-MM-DD date."""
    day = datetime.strptime(date_str, "%Y-%m-%d")
    return day.timestamp(), (day + timedelta(days=1)).timestamp()


class Store:
    def __init__(self, path=None):
        self.path = str(path or data_dir() / "billablebot.db")
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(SCHEMA)
            self._db.commit()

    def _run(self, sql, args=()):
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur

    def _all(self, sql, args=()):
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    # settings
    def get_setting(self, key, default=None):
        rows = self._all("SELECT value FROM settings WHERE key=?", (key,))
        return rows[0]["value"] if rows else default

    def set_setting(self, key, value):
        self._run(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    # matters
    def matters(self, include_inactive=False):
        where = "" if include_inactive else "WHERE active=1"
        return self._all(f"SELECT * FROM matters {where} ORDER BY client COLLATE NOCASE, name COLLATE NOCASE")

    def add_matter(self, client, name, keywords="", rate=None):
        return self._run(
            "INSERT INTO matters(client, name, keywords, rate) VALUES(?,?,?,?)",
            (client.strip(), name.strip(), keywords.strip(), rate),
        ).lastrowid

    def update_matter(self, matter_id, client, name, keywords, rate):
        self._run(
            "UPDATE matters SET client=?, name=?, keywords=?, rate=? WHERE id=?",
            (client.strip(), name.strip(), keywords.strip(), rate, matter_id),
        )

    def archive_matter(self, matter_id):
        self._run("UPDATE matters SET active=0 WHERE id=?", (matter_id,))

    # segments
    def add_segment(self, start, end, app, title):
        return self._run(
            "INSERT INTO segments(start, end, app, title) VALUES(?,?,?,?)", (start, end, app, title)
        ).lastrowid

    def extend_segment(self, segment_id, end):
        self._run("UPDATE segments SET end=? WHERE id=?", (end, segment_id))

    def segments_for_day(self, date_str):
        start, end = day_bounds(date_str)
        return self._all("SELECT * FROM segments WHERE start>=? AND start<? ORDER BY start", (start, end))

    def assign_activity(self, date_str, app, title, matter_id, ignored):
        """Manually file every unbilled segment of one activity (app + window title) on a day."""
        start, end = day_bounds(date_str)
        self._run(
            "UPDATE segments SET matter_id=?, ignored=? "
            "WHERE start>=? AND start<? AND app=? AND title=? AND entry_id IS NULL",
            (matter_id, 1 if ignored else 0, start, end, app, title),
        )

    def mark_billed(self, segment_ids, entry_id):
        with self._lock:
            self._db.executemany(
                "UPDATE segments SET entry_id=? WHERE id=?", [(entry_id, sid) for sid in segment_ids]
            )
            self._db.commit()

    # calendar events (a local copy of recent meetings)
    def replace_events(self, start, end, events):
        with self._lock:
            self._db.execute("DELETE FROM events WHERE start>=? AND start<?", (start, end))
            self._db.executemany(
                "INSERT OR REPLACE INTO events(id, start, end, subject, attendees, online) VALUES(?,?,?,?,?,?)",
                [(e["id"], e["start"], e["end"], e["subject"], json.dumps(e["attendees"]), e["online"]) for e in events],
            )
            self._db.commit()

    def events_between(self, start, end):
        rows = self._all("SELECT * FROM events WHERE start>=? AND start<? ORDER BY start", (start, end))
        for row in rows:
            row["attendees"] = json.loads(row["attendees"])
        return rows

    # entries
    def add_entry(self, date_str, matter_id, hours, description):
        return self._run(
            "INSERT INTO entries(date, matter_id, hours, description, created) VALUES(?,?,?,?,?)",
            (date_str, matter_id, hours, description.strip(), time.time()),
        ).lastrowid

    def update_entry(self, entry_id, hours, description):
        self._run("UPDATE entries SET hours=?, description=? WHERE id=?", (hours, description.strip(), entry_id))

    def delete_entry(self, entry_id):
        """Delete an entry and put its tracked time back on the 'ready to bill' list."""
        with self._lock:
            self._db.execute("UPDATE segments SET entry_id=NULL WHERE entry_id=?", (entry_id,))
            self._db.execute("DELETE FROM entries WHERE id=?", (entry_id,))
            self._db.commit()

    def entries(self, date_from, date_to):
        return self._all(
            "SELECT e.*, m.client, m.name AS matter, m.rate FROM entries e "
            "JOIN matters m ON m.id=e.matter_id WHERE e.date>=? AND e.date<=? "
            "ORDER BY e.date, m.client COLLATE NOCASE, e.id",
            (date_from, date_to),
        )
