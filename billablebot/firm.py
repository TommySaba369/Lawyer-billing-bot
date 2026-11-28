"""Firm-wide setup: a shared matter list, and optional files placed next to the program.

If these files sit in the same folder as BillableBot.exe they are read every time the program starts:

  BillableBot-matters.csv   the firm's matter list (columns: Client, Matter, Keywords, Rate)
  BillableBot-firm.json     {"client_id": "...", "tenant_id": "..."} for the Outlook calendar link
"""

import csv
import io
import json
import re
import sys
from pathlib import Path

MATTERS_FILE = "BillableBot-matters.csv"
FIRM_FILE = "BillableBot-firm.json"
_GUID = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")


class MatterListError(Exception):
    pass


def app_dir():
    return Path(sys.executable).parent if getattr(sys, "frozen", False) else Path.cwd()


def _column(headers, words):
    return next((i for i, h in enumerate(headers) if any(w in h for w in words)), None)


def parse_matters(text):
    rows = [r for r in csv.reader(io.StringIO(text.lstrip("﻿"))) if any(c.strip() for c in r)]
    if not rows:
        raise MatterListError("The file is empty.")
    headers = [c.strip().lower() for c in rows[0]]
    client = _column(headers, ("client",))
    matter = next((i for i, h in enumerate(headers) if ("matter" in h or h in ("name", "case")) and i != client), None)
    if client is None or matter is None:
        raise MatterListError("The first row needs a Client column and a Matter column.")
    keywords, rate = _column(headers, ("keyword",)), _column(headers, ("rate",))

    def cell(row, i):
        return row[i].strip() if i is not None and i < len(row) else ""

    matters = []
    for row in rows[1:]:
        if not cell(row, client) or not cell(row, matter):
            continue
        try:
            amount = float(cell(row, rate).replace("$", "").replace(",", "")) if cell(row, rate) else None
        except ValueError:
            amount = None
        matters.append({
            "client": cell(row, client)[:200], "name": cell(row, matter)[:200],
            "keywords": cell(row, keywords)[:500], "rate": amount if amount is None or amount >= 0 else None,
        })
    return matters


def import_matters(store, text):
    """Add matters that are not already on this computer. Never changes or removes existing ones."""
    have = {(m["client"].lower(), m["name"].lower()) for m in store.matters(include_inactive=True)}
    added = 0
    matters = parse_matters(text)
    for m in matters:
        key = (m["client"].lower(), m["name"].lower())
        if key not in have:
            store.add_matter(m["client"], m["name"], m["keywords"], m["rate"])
            have.add(key)
            added += 1
    return {"found": len(matters), "added": added, "skipped": len(matters) - added}


def export_matters(store):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Client", "Matter", "Keywords", "Rate"])
    for m in store.matters():
        writer.writerow([m["client"], m["name"], m["keywords"], "" if m["rate"] is None else f"{m['rate']:.2f}"])
    return out.getvalue()


def load_firm_files(store, folder=None):
    """Apply the optional firm files found next to the program. Problems in them are ignored."""
    folder = Path(folder) if folder else app_dir()
    try:
        store_text = (folder / MATTERS_FILE).read_text(encoding="utf-8-sig")
        import_matters(store, store_text)
    except (OSError, UnicodeError, MatterListError):
        pass
    try:
        firm = json.loads((folder / FIRM_FILE).read_text(encoding="utf-8-sig"))
        client, tenant = str(firm.get("client_id", "")).strip(), str(firm.get("tenant_id", "")).strip()
        if _GUID.match(client) and _GUID.match(tenant) and not store.get_setting("cal_refresh", ""):
            store.set_setting("cal_client", client)
            store.set_setting("cal_tenant", tenant)
    except (OSError, UnicodeError, ValueError, AttributeError):
        pass
