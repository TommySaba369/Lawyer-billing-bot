"""Import phone call logs (CSV exports from an office phone system or a cell carrier).

Each call becomes a tracked activity, so it flows through the same review screen as computer work.
"""

import csv
import io
import re
from collections import Counter
from datetime import datetime

CALL_APP = "Phone call"

_DATE_FORMATS = [
    "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y",
    "%m/%d/%y %I:%M:%S %p", "%m/%d/%y %I:%M %p", "%m/%d/%y %H:%M:%S", "%m/%d/%y %H:%M", "%m/%d/%y",
    "%Y-%m-%d %I:%M:%S %p", "%Y-%m-%d %I:%M %p", "%b %d, %Y %I:%M:%S %p", "%b %d, %Y %I:%M %p",
    "%b %d, %Y", "%B %d, %Y %I:%M %p", "%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M",
]


class CallLogError(Exception):
    pass


def digits(number):
    """Last 10 digits of a phone number, so +1 (555) 123-4567 and 555.123.4567 compare equal."""
    return re.sub(r"\D", "", number or "")[-10:]


def pretty(number):
    d = digits(number)
    return f"({d[:3]}) {d[3:6]}-{d[6:]}" if len(d) == 10 else (number or "").strip()


def parse_when(text):
    text = re.sub(r"\s+", " ", (text or "").strip()).replace(" at ", " ")
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone().replace(tzinfo=None) \
            if re.search(r"(Z|[+-]\d\d:?\d\d)$", text) else datetime.fromisoformat(text)
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def parse_duration(text, header=""):
    """Seconds from '4:32', '0:04:32', '272', '5 min', or '4m 32s'."""
    text = (text or "").strip().lower()
    if not text:
        return 0
    if re.fullmatch(r"\d+(:\d{1,2}){1,2}(\.\d+)?", text):
        parts = [float(p) for p in text.split(":")]
        while len(parts) < 3:
            parts.insert(0, 0)
        return int(parts[0] * 3600 + parts[1] * 60 + parts[2])
    units = re.findall(r"(\d+(?:\.\d+)?)\s*(h|m|s)", text)
    if units:
        return int(sum(float(n) * {"h": 3600, "m": 60, "s": 1}[u] for n, u in units))
    try:
        value = float(text)
    except ValueError:
        return 0
    return int(value * 60) if "min" in header.lower() else int(value)


def _find(headers, include, exclude=()):
    for i, h in enumerate(headers):
        if any(w in h for w in include) and not any(w in h for w in exclude):
            return i
    return None


def parse_call_log(text):
    """Return a list of calls: {start: datetime, seconds, number, name}. Raises CallLogError if unreadable."""
    rows = [r for r in csv.reader(io.StringIO(text.lstrip("﻿"))) if any(c.strip() for c in r)]
    not_time = ("duration", "length", "talk", "zone", "ring", "wait", "hold", "end")
    for start_row, row in enumerate(rows[:20]):
        headers = [c.strip().lower() for c in row]
        when = _find(headers, ("date", "start", "time", "when"), not_time)
        length = _find(headers, ("duration", "length", "talk time", "minutes", "mins"))
        if length is None:
            length = next((i for i, h in enumerate(headers) if re.fullmatch(r"min\.?|billed min\.?", h)), None)
        if when is not None and length is not None:
            break
    else:
        raise CallLogError("Could not find the columns. The file needs a date/time column and a duration column.")

    clock = None
    if "time" not in headers[when] and "start" not in headers[when]:
        clock = _find(headers, ("time",), not_time + ("date",))
    number_cols = [i for i, h in enumerate(headers)
                   if any(w in h for w in ("number", "phone", "from", "to", "caller", "called", "destination", "source", "dialed"))
                   and not any(w in h for w in ("name", "type", "total", "duration", "date", "time"))
                   and i not in (when, length, clock)]
    name = _find(headers, ("name", "contact"), ("user", "extension", "agent"))

    def cell(r, i):
        return r[i].strip() if i is not None and i < len(r) else ""

    data = rows[start_row + 1:]
    # With separate From and To columns, the number on nearly every row is the user's own line.
    own = None
    if len(number_cols) > 1:
        counts = Counter(digits(cell(r, i)) for r in data for i in number_cols if len(digits(cell(r, i))) >= 7)
        if counts:
            top, hits = counts.most_common(1)[0]
            if hits >= max(2, len(data) * 0.6):
                own = top

    calls = []
    for r in data:
        stamp = cell(r, when) + (" " + cell(r, clock) if clock is not None else "")
        start = parse_when(stamp)
        seconds = parse_duration(cell(r, length), headers[length])
        if start is None or seconds <= 0:
            continue
        candidates = [cell(r, i) for i in number_cols if len(digits(cell(r, i))) >= 7 and digits(cell(r, i)) != own]
        calls.append({"start": start, "seconds": seconds, "number": candidates[0] if candidates else "", "name": cell(r, name)})
    return calls


def call_title(call):
    who = " ".join(p for p in (call["name"], pretty(call["number"])) if p)
    return f"Call with {who or 'unknown number'}"


def import_calls(store, text):
    calls = parse_call_log(text)
    added = 0
    for call in calls:
        start = call["start"].timestamp()
        title = call_title(call)
        if not store.segment_exists(start, CALL_APP, title):
            store.add_segment(start, start + call["seconds"], CALL_APP, title)
            added += 1
    return {"found": len(calls), "imported": added, "duplicates": len(calls) - added}
