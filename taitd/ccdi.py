"""Incremental decoding of the observed Tait channel and carrier reports."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal

Model = Literal["TM8100", "TM8200"]

# This reader only recognises ASCII progress messages. Keep the binary
# capture intact for later SDM decoding, even across CR/LF inside payloads.
_PROGRESS = re.compile(rb"(?<![A-Za-z0-9])p([0-9a-fA-F]{2})([0-9a-fA-F]+)")
_MODES = {"0": "selected", "1": "scanning", "2": "captured",
          "3": "temporary", "9": "invalid"}


class ProgressReader:
    """Extract checked progress parameters from serial or grabserial records."""

    def __init__(self):
        self._pending = bytearray()
        self._overflow = False
        self.rejected = 0

    def feed(self, chunk: bytes) -> Iterator[str]:
        for byte in chunk:
            if byte in (10, 13):
                yield from self.finish()
            elif not self._overflow:
                if len(self._pending) >= 4096:
                    self.rejected += 1
                    self._overflow = True
                    self._pending.clear()
                else:
                    self._pending.append(byte)

    def finish(self) -> Iterator[str]:
        """Flush one record at a delimiter or the end of a replay."""
        record = bytes(self._pending)
        self._pending.clear()
        self._overflow = False
        for match in _PROGRESS.finditer(record):
            frame = match[0]
            size = int(match[1], 16)
            if len(frame) != size + 5 or (sum(frame[:-2]) + int(frame[-2:], 16)) % 256:
                self.rejected += 1
                continue
            yield frame[3:-2].decode("ascii")


@dataclass(frozen=True)
class Channel:
    mode: str
    zone: int | None = None
    channel: int | None = None
    group: int | None = None


def decode_channel(model: Model, data: str) -> Channel | None:
    if not data.startswith("21") or len(data) < 4 or not data.isdecimal():
        return None
    mode = _MODES.get(data[2])
    if mode is None:
        return None
    if model == "TM8200" and len(data) == 9:
        zone, number = int(data[3:5]), int(data[5:])
    elif model == "TM8100" and len(data) in (4, 5):
        # The short TM8100 form is ambiguous. Only the scanning and
        # invalid markers are established by the existing metadata parser.
        if len(data) == 4 and mode not in ("scanning", "invalid"):
            return None
        zone, number = None, None if len(data) == 4 else int(data[3:])
    else:
        return None

    if mode == "invalid":
        return Channel(mode)
    if mode == "scanning":
        return Channel(mode, zone, group=number)
    return Channel(mode, zone, channel=number)


@dataclass
class RadioState:
    model: Model
    channel: Channel | None = None
    busy: bool | None = None

    def update(self, data: str) -> str | None:
        """Return an event name only for an observed state transition."""
        if data in ("05", "06"):
            busy = data == "05"
            if self.busy == busy:
                return None
            self.busy = busy
            return "receiver.busy" if busy else "receiver.idle"
        channel = decode_channel(self.model, data)
        if channel is None or channel == self.channel:
            return None
        self.channel = channel
        return "channel." + channel.mode
