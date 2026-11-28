"""Background tracker: notes which window is in front and for how long.

It records only the program name and window title (for example "Motion to Dismiss.docx - Word").
It never records keystrokes, screenshots, or the contents of documents or emails.
"""

import sys
import threading
import time

from . import APP_NAME

POLL_SECONDS = 5
IDLE_SECONDS = 300  # stop counting after 5 minutes with no keyboard or mouse input
MEETING_IDLE_SECONDS = 7200  # in a meeting you listen without typing, so allow up to 2 hours
MEETING_APPS = {"ms-teams", "teams", "zoom", "webex", "webexhost", "cpthost"}
SKIP_APPS = {"lockapp.exe", "logonui.exe", "searchhost.exe", "shellexperiencehost.exe", "startmenuexperiencehost.exe"}

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.GetTickCount.restype = wintypes.DWORD

    class _LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    def active_window():
        """Return (program, window title) for the window in front, or None."""
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return None
        length = _user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        _user32.GetWindowTextW(hwnd, buf, length + 1)
        pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        app = "unknown"
        handle = _kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if handle:
            try:
                path = ctypes.create_unicode_buffer(1024)
                size = wintypes.DWORD(1024)
                if _kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
                    app = path.value.replace("/", "\\").rsplit("\\", 1)[-1].lower()
            finally:
                _kernel32.CloseHandle(handle)
        return app, buf.value

    def idle_seconds():
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        if not _user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        return ((_kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0

    SUPPORTED = True
else:
    def active_window():
        return None

    def idle_seconds():
        return 0.0

    SUPPORTED = False


def idle_limit_for(app, normal=IDLE_SECONDS):
    """How long the window in front may sit untouched before the clock stops."""
    return MEETING_IDLE_SECONDS if app.lower().rsplit(".", 1)[0] in MEETING_APPS else normal


class Tracker:
    def __init__(self, store, poll=POLL_SECONDS, idle_limit=IDLE_SECONDS, calendar=None):
        self.store = store
        self.calendar = calendar
        self.poll = poll
        self.idle_limit = idle_limit
        self.paused = store.get_setting("paused", "0") == "1"
        self._last = None  # (segment id, app, title, end)
        self._stop = threading.Event()

    def set_paused(self, paused):
        self.paused = bool(paused)
        self.store.set_setting("paused", "1" if paused else "0")

    def record(self, now, app, title):
        """Credit one poll interval to this window, extending the previous segment when unchanged."""
        end = now + self.poll
        last = self._last
        if last and last[1] == app and last[2] == title and now - last[3] <= self.poll * 2:
            self.store.extend_segment(last[0], end)
            self._last = (last[0], app, title, end)
        else:
            self._last = (self.store.add_segment(now, end, app, title), app, title, end)

    def label(self, now, app, title):
        """In a meeting app, swap the window title for the calendar meeting happening now, with its attendees."""
        if self.calendar and app.lower().rsplit(".", 1)[0] in MEETING_APPS:
            event = self.calendar.current_event(now)
            if event:
                from .outlook import meeting_title
                return meeting_title(event)
        return title

    def tick(self, now=None):
        if self.paused:
            return
        window = active_window()
        if not window:
            return
        app, title = window
        if idle_seconds() >= idle_limit_for(app, self.idle_limit):
            return
        title = title.strip()
        if not title or app in SKIP_APPS or title.startswith(APP_NAME):
            return
        now = time.time() if now is None else now
        self.record(now, app, self.label(now, app, title)[:300])

    def run(self):
        while not self._stop.wait(self.poll):
            try:
                self.tick()
            except Exception:
                pass  # never let one bad reading stop the tracker

    def start(self):
        threading.Thread(target=self.run, name="tracker", daemon=True).start()

    def stop(self):
        self._stop.set()
