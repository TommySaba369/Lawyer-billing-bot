"""Turns raw window activity into draft time entries. Pure functions, no I/O."""

import math
import re

# Trailing " - App Name" pieces that programs add to their window titles.
_APP_SUFFIXES = [
    "Word", "Excel", "PowerPoint", "Outlook", "Microsoft Word", "Microsoft Excel", "Microsoft Outlook",
    "Microsoft Edge", "Google Chrome", "Mozilla Firefox", "Adobe Acrobat", "Adobe Acrobat Reader",
    "Adobe Acrobat Pro", "Adobe Acrobat Reader (64-bit)", "Adobe Acrobat Pro (64-bit)", "Message (HTML)",
    "Compatibility Mode", "Protected View", "Read-Only", "Saved", "Personal", "Profile 1",
]
_SUFFIX_RE = re.compile(
    r"(\s+[-–—|]\s+(" + "|".join(re.escape(s) for s in _APP_SUFFIXES) + r"))+\s*$", re.IGNORECASE
)

_VERBS = [
    (("winword", "wordpad", "pages"), "Draft/revise {}"),
    (("outlook", "thunderbird", "olk", "hxoutlook"), "Email re: {}"),
    (("acrobat", "acrord32", "foxit", "sumatrapdf"), "Review {}"),
    (("excel",), "Prepare/review {}"),
    (("chrome", "msedge", "firefox", "brave", "opera", "iexplore"), "Research/review: {}"),
    (("teams", "zoom", "webex"), "Conference: {}"),
]


def round_hours(seconds, increment_minutes=6):
    """Round up to the billing increment (6 minutes = 0.1 hour), with one increment as the minimum."""
    step = increment_minutes * 60
    units = max(1, math.ceil(seconds / step - 1e-9))
    return round(units * increment_minutes / 60, 2)


def clean_title(title):
    title = _SUFFIX_RE.sub("", title.strip())
    title = re.sub(r"^\(\d+\)\s*", "", title)  # "(3) Inbox" unread counters
    return title.strip(" -|") or title.strip()


def describe(app, title):
    if app == "Phone call":
        return re.sub(r"^Call with", "Telephone conference with", title)
    name = clean_title(title)
    base = app.lower().rsplit(".", 1)[0]
    for apps, phrase in _VERBS:
        if base in apps:
            if phrase.startswith("Email") and re.match(r"(?i)^(re|fw|fwd):", name):
                return "Email " + name
            return phrase.format(name)
    return name


def _keywords(matter):
    words = [matter["client"]] + matter["keywords"].split(",")
    return [w.strip().lower() for w in words if len(w.strip()) >= 3]


def match_matter(title, matters):
    """Return the id of the matter whose longest keyword appears in the window title."""
    haystack = title.lower()
    numbers = re.sub(r"\D", "", title)
    best_id, best_len = None, 0
    for matter in matters:
        for phone in (matter.get("phones") or "").split(","):
            phone = re.sub(r"\D", "", phone)[-10:]
            if len(phone) >= 7 and phone in numbers:
                return matter["id"]
        for word in _keywords(matter):
            if len(word) > best_len and word in haystack:
                best_id, best_len = matter["id"], len(word)
    return best_id


def build_day(segments, matters, increment_minutes=6, max_lines=4):
    """Split a day's unbilled segments into per-matter drafts and a list still needing a matter."""
    by_id = {m["id"]: m for m in matters}
    grouped, loose = {}, {}
    for seg in segments:
        if seg["entry_id"] is not None or seg["ignored"]:
            continue
        seconds = seg["end"] - seg["start"]
        matter_id = seg["matter_id"] if seg["matter_id"] in by_id else match_matter(seg["title"], matters)
        key = (seg["app"], seg["title"])
        if matter_id is None:
            loose[key] = loose.get(key, 0) + seconds
            continue
        draft = grouped.setdefault(matter_id, {"seconds": 0, "activities": {}, "segment_ids": []})
        draft["seconds"] += seconds
        draft["activities"][key] = draft["activities"].get(key, 0) + seconds
        draft["segment_ids"].append(seg["id"])

    drafts = []
    for matter_id, draft in grouped.items():
        matter = by_id[matter_id]
        ranked = sorted(draft["activities"].items(), key=lambda kv: -kv[1])
        lines = []
        for (app, title), _ in ranked:
            line = describe(app, title)
            if line and line not in lines:
                lines.append(line)
            if len(lines) == max_lines:
                break
        drafts.append({
            "matter_id": matter_id,
            "client": matter["client"],
            "matter": matter["name"],
            "seconds": round(draft["seconds"]),
            "hours": round_hours(draft["seconds"], increment_minutes),
            "description": "; ".join(lines),
            "activities": [{"app": a, "title": t, "seconds": round(s)} for (a, t), s in ranked],
            "segment_ids": draft["segment_ids"],
        })
    drafts.sort(key=lambda d: -d["seconds"])
    unassigned = [
        {"app": a, "title": t, "seconds": round(s)} for (a, t), s in sorted(loose.items(), key=lambda kv: -kv[1])
    ]
    return drafts, unassigned
