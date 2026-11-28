"""Local dashboard. Listens on 127.0.0.1 only, so nothing is reachable from outside this computer."""

import csv
import io
import json
import re
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__, autostart, calls, tracker as tracker_mod
from .drafts import build_day

PORT = 47615
WEB_DIR = Path(__file__).parent / "web"
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class BadRequest(Exception):
    pass


def _date(value):
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise BadRequest("Bad date")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise BadRequest("Bad date")
    return value


def _hours(value):
    try:
        hours = round(float(value), 2)
    except (TypeError, ValueError):
        raise BadRequest("Hours must be a number")
    if not 0 < hours <= 24:
        raise BadRequest("Hours must be between 0 and 24")
    return hours


def _rate(value):
    if value in (None, ""):
        return None
    try:
        rate = float(value)
    except (TypeError, ValueError):
        raise BadRequest("Rate must be a number")
    if rate < 0:
        raise BadRequest("Rate must be a number")
    return rate


def _text(value, name, required=True, limit=2000):
    text = str(value or "").strip()
    if required and not text:
        raise BadRequest(f"{name} is required")
    return text[:limit]


class Api:
    def __init__(self, store, tracker, on_quit=None):
        self.store = store
        self.tracker = tracker
        self.on_quit = on_quit

    def _matter_id(self, value):
        if value not in {m["id"] for m in self.store.matters()}:
            raise BadRequest("Pick a matter")
        return value

    def day(self, date_str):
        date_str = _date(date_str)
        matters = self.store.matters()
        drafts, unassigned = build_day(self.store.segments_for_day(date_str), matters)
        for draft in drafts:
            del draft["segment_ids"]
        return {
            "date": date_str,
            "version": __version__,
            "supported": tracker_mod.SUPPORTED,
            "paused": self.tracker.paused,
            "autostart": autostart.is_enabled(),
            "matters": matters,
            "drafts": drafts,
            "unassigned": unassigned,
            "entries": self.store.entries(date_str, date_str),
        }

    def post(self, path, body):
        store = self.store
        if path == "/api/assign":
            target = body.get("matter_id")
            ignored = target == "ignore"
            matter_id = None if ignored or target is None else self._matter_id(target)
            store.assign_activity(_date(body.get("date")), str(body.get("app")), str(body.get("title")), matter_id, ignored)
        elif path == "/api/entries":
            date_str = _date(body.get("date"))
            matter_id = self._matter_id(body.get("matter_id"))
            segment_ids = []
            if body.get("from_draft"):
                drafts, _ = build_day(store.segments_for_day(date_str), store.matters())
                segment_ids = next((d["segment_ids"] for d in drafts if d["matter_id"] == matter_id), [])
            entry_id = store.add_entry(date_str, matter_id, _hours(body.get("hours")), _text(body.get("description"), "Description", False))
            store.mark_billed(segment_ids, entry_id)
        elif path == "/api/entries/update":
            store.update_entry(int(body.get("id")), _hours(body.get("hours")), _text(body.get("description"), "Description", False))
        elif path == "/api/entries/delete":
            store.delete_entry(int(body.get("id")))
        elif path in ("/api/matters", "/api/matters/update"):
            args = (
                _text(body.get("client"), "Client", limit=200),
                _text(body.get("name"), "Matter", limit=200),
                _text(body.get("keywords"), "Keywords", False, 500),
                _rate(body.get("rate")),
                _text(body.get("phones"), "Phone numbers", False, 500),
            )
            if path == "/api/matters":
                store.add_matter(*args)
            else:
                store.update_matter(int(body.get("id")), *args)
        elif path == "/api/matters/delete":
            store.archive_matter(int(body.get("id")))
        elif path == "/api/calls/import":
            try:
                return calls.import_calls(store, str(body.get("csv") or ""))
            except calls.CallLogError as exc:
                raise BadRequest(str(exc))
        elif path == "/api/pause":
            self.tracker.set_paused(bool(body.get("paused")))
        elif path == "/api/autostart":
            autostart.set_enabled(bool(body.get("enabled")))
        elif path == "/api/quit":
            if self.on_quit:
                threading.Timer(0.3, self.on_quit).start()
        else:
            return None
        return {"ok": True}

    def export_csv(self, date_from, date_to):
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Date", "Client", "Matter", "Hours", "Description", "Rate", "Amount"])
        for e in self.store.entries(_date(date_from), _date(date_to)):
            rate = e["rate"]
            writer.writerow([
                e["date"], e["client"], e["matter"], f"{e['hours']:.1f}", e["description"],
                "" if rate is None else f"{rate:.2f}", "" if rate is None else f"{rate * e['hours']:.2f}",
            ])
        return out.getvalue()


def make_handler(api):
    allowed_hosts = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, body, content_type="application/json", extra=None):
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def _json(self, status, payload):
            self._send(status, json.dumps(payload))

        def _guard(self):
            # Refuse requests that arrive under any other host name (DNS rebinding).
            if self.headers.get("Host") not in allowed_hosts:
                self._json(403, {"error": "Forbidden"})
                return False
            return True

        def do_GET(self):
            if not self._guard():
                return
            url = urlparse(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                if url.path in ("/", "/index.html"):
                    self._send(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
                elif url.path == "/api/day":
                    self._json(200, api.day(query.get("date") or date.today().isoformat()))
                elif url.path == "/api/export":
                    start, end = query.get("from"), query.get("to")
                    data = api.export_csv(start, end)
                    name = f"time-entries-{start}-to-{end}.csv"
                    self._send(200, "﻿" + data, "text/csv; charset=utf-8",
                               {"Content-Disposition": f'attachment; filename="{name}"'})
                else:
                    self._json(404, {"error": "Not found"})
            except BadRequest as exc:
                self._json(400, {"error": str(exc)})

        def do_POST(self):
            if not self._guard():
                return
            # A custom header cannot be sent by another website without permission, which blocks forged requests.
            if self.headers.get("X-Billable-Bot") != "1":
                self._json(403, {"error": "Forbidden"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise BadRequest("Bad request")
                result = api.post(urlparse(self.path).path, body)
                if result is None:
                    self._json(404, {"error": "Not found"})
                else:
                    self._json(200, result)
            except (BadRequest, ValueError, TypeError) as exc:
                message = str(exc) if isinstance(exc, BadRequest) else "Bad request"
                self._json(400, {"error": message})

    return Handler


def make_server(api, port=PORT):
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(api))


def url(port=PORT):
    return f"http://127.0.0.1:{port}/"
