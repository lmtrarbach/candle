"""Anonymous usage statistics, only for writers who agree to share them, and the time
spent writing that decides when Candle asks for a donation.

Candle asks once, after its window first opens: share anonymous usage statistics, yes or
no (Help → Share usage statistics changes the answer). With a yes, it sends the Candle
service one row per day:

    {"date": "2026-11-30", "minutes": 42, "words": 512, "opens": 2}

with a random install id (made here, tied to nothing else), the version, the system, how
Candle was installed and its language. Never a name, an account, a title, a path or a word
of the writing. With a no, or before the question is answered, nothing is sent.

Minutes count while Candle's window is in front and the writer has typed, clicked or
scrolled in the last two minutes, so a window left open overnight doesn't count. Words
are the words added to the open project (deleting doesn't subtract).

All of it is kept in Candle's settings (`usage/…`). Total minutes are kept even without a
yes: they never leave the computer, and decide when the donation strip shows.
"""

import datetime
import json
import os
import platform
import sys
import uuid
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtWidgets import QApplication

from . import __version__, cloud, i18n

IDLE_SECONDS = 120          # no input for this long: not writing any more
KEEP_DAYS = 31              # days kept waiting to be sent, at most
SEND_EVERY_MINUTES = 60
BANNER_AFTER_MINUTES = 10 * 60
BANNER_AGAIN_DAYS = 30

YES, NO = "yes", "no"
INPUT_EVENTS = {QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress, QEvent.Type.Wheel}


def channel():
    """How this copy of Candle was installed."""
    if os.environ.get("SNAP_NAME") == "candle-writer":    # not $SNAP: snap apps like VS Code leak theirs
        return "snap"
    if not getattr(sys, "frozen", False):
        return "source"
    exe = Path(sys.executable)
    if sys.platform == "win32":
        if "WindowsApps" in exe.parts:
            return "store"
        return "installer" if (exe.parent / "unins000.exe").exists() else "portable"
    if sys.platform == "darwin":
        return "dmg"
    return "binary"


def system():
    return {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")


def today():
    return datetime.date.today().isoformat()


class Usage:
    """What's recorded, in the settings; no Qt events here, so it's easy to test."""

    def __init__(self, settings):
        self.settings = settings
        if not self.settings.value("usage/install"):
            self.settings.setValue("usage/install", uuid.uuid4().hex)
            self.settings.setValue("usage/installed", today())

    # -- the writer's answer ------------------------------------------------
    @property
    def consent(self):
        """YES, NO, or "" before Candle has asked."""
        return self.settings.value("usage/consent", "") or ""

    @consent.setter
    def consent(self, answer):
        self.settings.setValue("usage/consent", answer)
        if answer != YES:
            self.settings.remove("usage/days")     # nothing waiting to be sent

    @property
    def sharing(self):
        return self.consent == YES and cloud.configured()

    # -- counting -------------------------------------------------------------
    def _days(self):
        try:
            days = json.loads(self.settings.value("usage/days", "{}") or "{}")
        except ValueError:
            days = {}
        return days if isinstance(days, dict) else {}

    def _add(self, field, amount):
        if self.consent != YES:
            return
        days = self._days()
        day = days.setdefault(today(), {"minutes": 0, "words": 0, "opens": 0})
        day[field] = day.get(field, 0) + amount
        for old in sorted(days)[:-KEEP_DAYS]:
            del days[old]
        self.settings.setValue("usage/days", json.dumps(days))

    def opened(self):
        self._add("opens", 1)

    def minute(self):
        self.settings.setValue("usage/minutes", self.total_minutes + 1)
        self._add("minutes", 1)

    def words(self, added):
        if added > 0:
            self._add("words", added)

    @property
    def total_minutes(self):
        return int(self.settings.value("usage/minutes", 0) or 0)

    # -- sending --------------------------------------------------------------
    def report(self):
        """What would be sent now, or None when there's nothing to send."""
        days = self._days()
        if not self.sharing or not days:
            return None
        return {
            "install": self.settings.value("usage/install"),
            "installed": self.settings.value("usage/installed"),
            "version": __version__,
            "os": system(),
            "channel": channel(),
            "language": i18n.lang,
            "days": [{"date": d, **days[d]} for d in sorted(days)],
        }

    def sent(self, report):
        """The report arrived: forget the days that are over (today is sent again, as it grows)."""
        sent_days = {d["date"] for d in report["days"]}
        days = {d: v for d, v in self._days().items() if d == today() or d not in sent_days}
        self.settings.setValue("usage/days", json.dumps(days))

    # -- the donation strip -----------------------------------------------------
    def banner_due(self, now=None):
        if self.total_minutes < BANNER_AFTER_MINUTES:
            return False
        closed = self.settings.value("usage/banner_closed", "")
        if not closed:
            return True
        now = now or datetime.date.today()
        return (now - datetime.date.fromisoformat(closed)).days >= BANNER_AGAIN_DAYS

    def banner_closed(self):
        self.settings.setValue("usage/banner_closed", today())


def send(report, timeout=20):
    """Blocking: POST the report to the Candle service (run it off the UI thread)."""
    status, _ = cloud._http("POST", f"{cloud.API_URL}/v1/usage", json_body=report, timeout=timeout)
    if status >= 300:
        raise cloud.CloudError(f"usage report refused ({status})", status)
    return report


class Tracker(QObject):
    """Watches the window for input, adds up minutes and words, and sends a report each hour."""

    def __init__(self, window, usage, run_async):
        super().__init__(window)
        self.window, self.usage, self.run_async = window, usage, run_async
        self._last_input = None
        self._words = None           # the open project's word count at the last minute
        self._sending = False
        self._minutes_since_send = 0
        QApplication.instance().installEventFilter(self)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(60_000)

    def eventFilter(self, obj, event):
        if event.type() in INPUT_EVENTS:
            self._last_input = datetime.datetime.now()
        return False

    def project_opened(self, project):
        self._words = project.total_words() if project else None

    def count_words(self):
        """Add the words written in the open project since the last count."""
        project = self.window.project
        if project is not None:
            words = project.total_words()
            if self._words is not None:
                self.usage.words(words - self._words)
            self._words = words

    def tick(self):
        now = datetime.datetime.now()
        active = (QApplication.activeWindow() is not None and self._last_input is not None
                  and (now - self._last_input).total_seconds() <= IDLE_SECONDS)
        if active:
            self.usage.minute()
            self.window.usage_minute()
        self.count_words()
        self._minutes_since_send += 1
        if self._minutes_since_send >= SEND_EVERY_MINUTES:
            self.send()

    def send(self, timeout=20):
        """Send what's waiting, in the background; `timeout` is short when Candle is closing."""
        report = self.usage.report()
        if report is None or self._sending:
            return
        self._sending = True
        self._minutes_since_send = 0

        def done(sent):
            self._sending = False
            self.usage.sent(sent)

        def failed(_exc):            # offline, or the service is down: try again next hour
            self._sending = False

        self.run_async(lambda: send(report, timeout), done, failed)
