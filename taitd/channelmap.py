"""Optional local CSV channel names and receiver links."""
import csv
import logging
import re
from dataclasses import asdict, dataclass
from pathlib import Path

DEFAULT = Path("/etc/tait/channels.conf")
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChannelEntry:
    radio: str
    local: int
    zone: int | None
    official: str
    name: str
    brief: str
    link_radio: str | None = None
    link_channel: int | None = None
    link_zone: int | None = None


def local_key(value):
    parts = value.split("/")
    if len(parts) not in (1, 2) or any(not re.fullmatch(r"[0-9]{1,5}", p) for p in parts):
        raise ValueError("expected local channel or zone/channel")
    numbers = list(map(int, parts))
    if any(n > 65535 for n in numbers):
        raise ValueError("channel or zone out of range")
    return (None, numbers[0]) if len(numbers) == 1 else tuple(numbers)


class ChannelMap:
    def __init__(self, entries=()):
        self.entries = {(e.radio, e.zone, e.local): e for e in entries}

    def lookup(self, radio, channel, zone=None):
        return self.entries.get((radio, zone, channel)) or self.entries.get((radio, None, channel))

    def linked(self, radio, source, channel, zone=None):
        return [e for e in self.entries.values()
                if e.radio == radio and e.link_radio == source and e.link_channel == channel
                and (e.link_zone is None or e.link_zone == zone)]

    def serialise(self):
        return [asdict(e) for e in self.entries.values()]

    @classmethod
    def parse(cls, text):
        entries = {}
        radio = None
        for n, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                if line.startswith("["):
                    if not re.fullmatch(r"\[[A-Za-z0-9_-]+\]", line):
                        raise ValueError("invalid radio section")
                    radio = line[1:-1]
                    continue
                if radio is None:
                    raise ValueError("missing radio section")
                fields = [v.strip() for v in next(csv.reader([line], strict=True))]
                if len(fields) not in (4, 6):
                    raise ValueError("expected four or six CSV fields")
                local, official, name, brief, source, target = fields + [""] * (6-len(fields))
                if not official or not name or not brief or any(
                        any(ord(c) < 32 for c in v) for v in fields):
                    raise ValueError("missing label or control character")
                zone, channel = local_key(local)
                if bool(source) != bool(target) or (source and (
                        not re.fullmatch(r"[A-Za-z0-9_-]+", source) or source == radio)):
                    raise ValueError("invalid linked receiver")
                lzone, lchannel = local_key(target) if target else (None, None)
                key = (radio, zone, channel)
                if key in entries:
                    raise ValueError("duplicate local channel")
                entries[key] = ChannelEntry(radio, channel, zone, official, name, brief,
                                            source or None, lchannel, lzone)
            except (ValueError, csv.Error) as exc:
                raise ValueError(f"channel map line {n}: {exc}") from exc
        return cls(entries.values())


class ReloadingMap:
    """Keep last valid map on a bad edit; a missing file is an empty map."""
    def __init__(self, path=DEFAULT):
        self.path = Path(path)
        self.current = ChannelMap()
        self.signature = None

    def get(self):
        try:
            stat = self.path.stat()
            sig = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            if sig != self.signature:
                self.current = ChannelMap.parse(self.path.read_text(encoding="utf-8"))
                self.signature = sig
        except FileNotFoundError:
            self.current, self.signature = ChannelMap(), None
        except (OSError, ValueError) as exc:
            LOG.warning("Cannot reload channel map: %s", exc)
        return self.current
