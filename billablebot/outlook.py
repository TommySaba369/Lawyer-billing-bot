"""Read-only link to the Outlook calendar through Microsoft 365 (Microsoft Graph).

Used to learn the subject and attendees of meetings, so Teams time can be described and filed.
The bot asks for permission to read the calendar only. It cannot change or send anything.
"""

import base64
import hashlib
import json
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from . import secret
from .db import day_bounds

SCOPES = "offline_access User.Read Calendars.Read"
LOGIN = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/{endpoint}"
GRAPH = "https://graph.microsoft.com/v1.0"
SYNC_EVERY = 900
DAYS_BACK, DAYS_AHEAD = 14, 2
_GUID = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")


class CalendarError(Exception):
    pass


def _request(req):
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            return json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8"))
        except ValueError:
            detail = {}
        err = detail.get("error")
        message = detail.get("error_description") or (err.get("message") if isinstance(err, dict) else err) or f"HTTP {exc.code}"
        raise CalendarError(str(message).splitlines()[0][:300])
    except (urllib.error.URLError, OSError, ValueError):
        raise CalendarError("Could not reach Microsoft. Check the internet connection.")


def post_form(url, fields):
    data = urllib.parse.urlencode(fields).encode("ascii")
    return _request(urllib.request.Request(url, data=data))


def get_json(url, token):
    headers = {"Authorization": "Bearer " + token, "Prefer": 'outlook.timezone="UTC"'}
    return _request(urllib.request.Request(url, headers=headers))


def _epoch(graph_time):
    """Graph returns '2026-03-02T14:00:00.0000000' in UTC because of the Prefer header."""
    stamp = datetime.strptime(graph_time["dateTime"][:19], "%Y-%m-%dT%H:%M:%S")
    return stamp.replace(tzinfo=timezone.utc).timestamp()


def meeting_title(event):
    """Window-title style label that carries the people, so keywords can match on their names."""
    subject = event["subject"] or "Untitled meeting"
    people = event["attendees"]
    if not people:
        return f"Meeting: {subject}"[:300]
    names = ", ".join(people[:5]) + (f" +{len(people) - 5} more" if len(people) > 5 else "")
    return f"Meeting: {subject} (with {names})"[:300]


class Calendar:
    def __init__(self, store, redirect_uri, post=post_form, get=get_json):
        self.store = store
        self.redirect_uri = redirect_uri
        self._post, self._get = post, get
        self._lock = threading.Lock()
        self._access = None  # (token, expires at)
        self._pending = None  # (state, verifier) while the user is on the Microsoft sign-in page
        self._stop = threading.Event()

    # configuration and status
    def _url(self, endpoint):
        return LOGIN.format(tenant=self.store.get_setting("cal_tenant", ""), endpoint=endpoint)

    def connected(self):
        return bool(self.store.get_setting("cal_refresh", ""))

    def status(self):
        return {
            "client_id": self.store.get_setting("cal_client", ""),
            "tenant_id": self.store.get_setting("cal_tenant", ""),
            "connected": self.connected(),
            "account": self.store.get_setting("cal_account", ""),
            "last_sync": float(self.store.get_setting("cal_last_sync", "0")),
            "error": self.store.get_setting("cal_error", ""),
        }

    def disconnect(self):
        for key in ("cal_refresh", "cal_account", "cal_error"):
            self.store.set_setting(key, "")
        self.store.set_setting("cal_last_sync", "0")
        self.store.replace_events(0, 10 ** 11, [])
        self._access = None

    # sign-in (authorization code with PKCE; the bot holds no password and no client secret)
    def begin(self, client_id, tenant_id):
        client_id, tenant_id = (client_id or "").strip(), (tenant_id or "").strip()
        if not _GUID.match(client_id) or not _GUID.match(tenant_id):
            raise CalendarError("Both IDs should look like 1a2b3c4d-1234-1234-1234-1a2b3c4d5e6f.")
        self.store.set_setting("cal_client", client_id)
        self.store.set_setting("cal_tenant", tenant_id)
        state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(64)
        self._pending = (state, verifier)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        query = urllib.parse.urlencode({
            "client_id": client_id, "response_type": "code", "redirect_uri": self.redirect_uri,
            "response_mode": "query", "scope": SCOPES, "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "select_account",
        })
        return self._url("authorize") + "?" + query

    def finish(self, code, state):
        pending, self._pending = self._pending, None
        if not pending or not code or not secrets.compare_digest(pending[0], state or ""):
            raise CalendarError("The sign-in did not complete. Please try Connect again.")
        self._save_tokens(self._post(self._url("token"), {
            "client_id": self.store.get_setting("cal_client"), "grant_type": "authorization_code", "code": code,
            "redirect_uri": self.redirect_uri, "code_verifier": pending[1], "scope": SCOPES,
        }))
        me = self._get(GRAPH + "/me?$select=displayName,mail,userPrincipalName", self._token())
        self.store.set_setting("cal_account", me.get("mail") or me.get("userPrincipalName") or "")
        self.store.set_setting("cal_name", me.get("displayName") or "")
        self.sync()

    def _save_tokens(self, tokens):
        if "access_token" not in tokens:
            raise CalendarError("Microsoft did not return a sign-in token.")
        self._access = (tokens["access_token"], time.time() + int(tokens.get("expires_in", 3600)) - 120)
        if tokens.get("refresh_token"):
            self.store.set_setting("cal_refresh", secret.protect(tokens["refresh_token"]))

    def _token(self):
        with self._lock:
            if self._access and time.time() < self._access[1]:
                return self._access[0]
            try:
                refresh = secret.unprotect(self.store.get_setting("cal_refresh", ""))
            except OSError:
                refresh = ""
            if not refresh:
                raise CalendarError("Calendar is not connected.")
            self._save_tokens(self._post(self._url("token"), {
                "client_id": self.store.get_setting("cal_client"), "grant_type": "refresh_token",
                "refresh_token": refresh, "scope": SCOPES,
            }))
            return self._access[0]

    # calendar
    def sync(self, now=None):
        """Fetch recent and upcoming meetings and replace the local copy for that window."""
        now = time.time() if now is None else now
        start, end = now - DAYS_BACK * 86400, now + DAYS_AHEAD * 86400
        iso = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            token = self._token()
            mine = (self.store.get_setting("cal_account", "") or "").lower()
            my_name = (self.store.get_setting("cal_name", "") or "").lower()
            url = GRAPH + "/me/calendarView?" + urllib.parse.urlencode({
                "startDateTime": iso(start), "endDateTime": iso(end), "$top": "100",
                "$select": "id,subject,start,end,attendees,organizer,isOnlineMeeting,isCancelled,isAllDay",
            })
            events, pages = [], 0
            while url and pages < 20:
                page = self._get(url, token)
                pages += 1
                for item in page.get("value", []):
                    if item.get("isCancelled") or item.get("isAllDay"):
                        continue
                    people = []
                    contacts = [a.get("emailAddress") or {} for a in item.get("attendees") or []]
                    contacts.append((item.get("organizer") or {}).get("emailAddress") or {})
                    for who in contacts:
                        address, name = (who.get("address") or "").lower(), (who.get("name") or "").strip()
                        label = name or address
                        if label and address != mine and label.lower() != my_name and label not in people:
                            people.append(label)
                    events.append({
                        "id": item["id"], "start": _epoch(item["start"]), "end": _epoch(item["end"]),
                        "subject": (item.get("subject") or "").strip(), "attendees": people,
                        "online": 1 if item.get("isOnlineMeeting") else 0,
                    })
                url = page.get("@odata.nextLink")
            self.store.replace_events(start, end, events)
            self.store.set_setting("cal_last_sync", str(now))
            self.store.set_setting("cal_error", "")
        except CalendarError as exc:
            self.store.set_setting("cal_error", str(exc))
            raise

    def current_event(self, now):
        """The meeting happening right now, preferring online (Teams) meetings and the latest to start."""
        live = self.store.events_between(now - 12 * 3600, now + 300)
        live = [e for e in live if e["start"] - 300 <= now < e["end"] + 300]
        if not live:
            return None
        return max(live, key=lambda e: (e["online"], e["start"]))

    def events_for_day(self, date_str):
        start, end = day_bounds(date_str)
        return self.store.events_between(start, end)

    def run(self):
        while not self._stop.wait(SYNC_EVERY):
            if self.connected():
                try:
                    self.sync()
                except Exception:
                    pass

    def start(self):
        def first():
            if self.connected():
                try:
                    self.sync()
                except Exception:
                    pass
            self.run()
        threading.Thread(target=first, name="calendar", daemon=True).start()

    def stop(self):
        self._stop.set()
