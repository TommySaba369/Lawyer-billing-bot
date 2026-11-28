# Billable Bot

Automatic time tracking for lawyers on Windows. It runs quietly in the background, notices which
documents, emails, and web pages are in front of you, files that time under the right client matter,
and drafts time entries in 6-minute (0.1 hour) increments for you to approve.

![Dashboard](docs/screenshot.png)

## How it works

1. **Add clients and matters** once, each with a few keywords (a party name, a case number).
2. **Work normally.** When a keyword shows up in a window title, such as
   `Hartwell - Motion to Compel.docx - Word`, that time is filed under the matter.
3. **Review at the end of the day.** Each matter gets a draft entry with rounded hours and a
   description. Edit if needed and click **Save entry**. Anything the bot could not match is listed
   so you can file it or mark it not billable. Calls, meetings, and court time can be added by hand.
4. **Teams meetings.** Meeting time is tracked by the meeting name. If the Outlook calendar is connected
   (optional, read-only), the bot also knows the attendees, writes entries like
   "Conference with Dana Hartwell re: settlement", and files them by attendee name.
5. **Export** saved entries as a CSV file that opens in Excel and imports into most billing software.

## Install (Windows)

1. Download [BillableBot.exe](../../releases/latest/download/BillableBot.exe) (no account needed).
2. Put it somewhere permanent, such as Documents, and double-click it. The dashboard opens in your browser.
3. Windows may show "Windows protected your PC" because the app is not code-signed.
   Click **More info**, then **Run anyway**.
4. In **Settings**, tick "Start automatically when I sign in to Windows".

Double-clicking the app again at any time reopens the dashboard.

## Privacy

This matters for client confidentiality, so the design is deliberately narrow:

- Records only the program name and window title, plus how long it was in front.
- No keystrokes, no screenshots, no reading of documents or emails.
- Everything is stored in one file on the computer (`%APPDATA%\BillableBot\billablebot.db`).
- Nothing is sent over the internet. The dashboard is only reachable from the same computer.
- The one exception is optional: if you connect the Outlook calendar, the bot contacts Microsoft to read
  your own calendar. Access is read-only and the sign-in token is encrypted on disk.
- Tracking pauses after 5 minutes without keyboard or mouse activity (2 hours in a Teams, Zoom, or
  Webex meeting), and can be paused by hand.

Window titles can contain client names, so treat the data file like any other client file.

## Connecting the Outlook calendar

The new Outlook only allows calendar access through a Microsoft 365 sign-in, so the office's Microsoft 365
administrator has to register the app once. Give them `docs/Setup for IT Administrator.docx`.
They send back two IDs, which go into **Settings**, then click **Connect calendar**.

## Using it across a firm

Each person runs their own copy and their data stays under their own Windows account. Two optional files
placed in the same folder as `BillableBot.exe` set everyone up without typing:

- `BillableBot-matters.csv`: the firm's matter list (columns `Client, Matter, Keywords, Rate`). New
  matters are added at each start. The same file can be loaded by hand on the **Clients & matters** tab,
  and **Download my list** produces one from an existing setup.
- `BillableBot-firm.json`: `{"client_id": "...", "tenant_id": "..."}` for the Outlook calendar link.

See `docs/Setup for IT Administrator.docx` for the full rollout notes.

## Running from source

Requires Python 3.9 or newer. No third-party packages are needed.

```
python -m billablebot          # start and open the dashboard
python -m billablebot --demo   # same, with sample data loaded (first run only)
python -m unittest discover -s tests
```

Automatic tracking only works on Windows. On other systems the dashboard runs with manual entry only.
