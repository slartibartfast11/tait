"""Private daily binary captures in a dedicated directory for one radio."""

import logging
import os
import re
import stat
from datetime import date, datetime
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

LOG = logging.getLogger("uvicorn.error")
DAILY = re.compile(r"ccdi-([0-9]{4}-[0-9]{2}-[0-9]{2})\.bin")


class DailyCapture:
    def __init__(self, directory: Path, days: int, timezone: str):
        self.directory = directory
        self.days = days
        self.zone = ZoneInfo(timezone)
        self.day = self.fd = None
        self.error = self.prune_error = None
        self.written = self.dropped = 0
        self.retry_at = 0.0

    def today(self):
        return datetime.now(self.zone).date()

    def health(self):
        return {
            "mode": "daily",
            "timezone": self.zone.key,
            "retention_days": self.days,
            "file": f"ccdi-{self.day}.bin" if self.fd is not None else None,
            "bytes_written": self.written,
            "bytes_dropped": self.dropped,
            "error": self.error,
            "retention_error": self.prune_error,
        }

    def close(self):
        if self.fd is not None:
            fd, self.fd = self.fd, None
            os.close(fd)

    def prune(self, today):
        for path in self.directory.iterdir():
            match = DAILY.fullmatch(path.name)
            if not match:
                continue
            try:
                day = date.fromisoformat(match[1])
            except ValueError:
                continue
            if (today - day).days < self.days:
                continue
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid():
                path.unlink()

    def maintain(self):
        """Also run on a timer so silent radios age out their recordings."""
        today = self.today()
        if today == self.day and self.prune_error is None:
            return
        try:
            if today != self.day:
                self.close()
                self.day = today
            self.prune(today)
            self.prune_error = None
        except OSError as exc:
            if self.prune_error != str(exc):
                LOG.error("Capture maintenance failed: %s", exc)
            self.prune_error = str(exc)

    def open_today(self):
        path = self.directory / f"ccdi-{self.day}.bin"
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path, flags, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise OSError(f"Expected private, singly linked capture: {path}")
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd

    def write(self, data):
        # A full disk should not stop receiver events or the metadata feed.
        if self.today() != self.day:
            self.maintain()
        if monotonic() < self.retry_at:
            self.dropped += len(data)
            return
        remaining = memoryview(data)
        try:
            if self.fd is None:
                self.open_today()
            while remaining:
                count = os.write(self.fd, remaining)
                if not count:
                    raise OSError("zero-length capture write")
                self.written += count
                remaining = remaining[count:]
            if self.error:
                LOG.info("Daily capture resumed")
            self.error = None
        except OSError as exc:
            self.dropped += len(remaining)
            if self.error != str(exc):
                LOG.error("Daily capture failed, retrying in 30 seconds: %s", exc)
            self.error = str(exc)
            self.retry_at = monotonic() + 30
            try:
                self.close()
            except OSError:
                LOG.exception("Closing failed capture")
