"""Incremental decoding of the observed Tait channel and carrier reports."""

import re

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Literal

from .position import START

Model = Literal["TM8100", "TM8200"]

# Match known reply types at a record boundary, after the command prompt
# or after a grabserial timestamp. Payloads (especially LCD text) may
# contain spaces, punctuation and even strings resembling other frames.
_HEADER = re.compile(rb"(?<![A-Za-z0-9])([pemvnd])([0-9a-fA-F]{2})")


def checksum(body: bytes) -> bytes:
    return f"{-sum(body) & 255:02X}".encode("ascii")


def encode_frame(ident: str, payload: str) -> bytes:
    data = payload.encode("ascii")
    if not re.fullmatch("[a-z]", ident) or len(data) > 255 or not payload.isprintable():
        raise ValueError("Invalid CCDI packet")
    body = f"{ident}{len(data):02X}".encode("ascii") + data
    return body + checksum(body) + b"\r"


_MODES = {"0": "selected", "1": "scanning", "2": "captured",
          "3": "temporary", "9": "invalid"}


class ProgressReader:
    """Extract checked progress parameters from serial or grabserial records."""

    def __init__(self, on_frame: Callable[[str, str, bytes], None] | None = None,
                 on_invalid: Callable[[str], None] | None = None,
                 on_burst: Callable[[bytes], None] | None = None):
        self.on_burst = on_burst
        self.on_invalid = on_invalid
        self.on_frame = on_frame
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
        burst = START.search(record) if self.on_burst else None
        if burst:
            record, binary = record[:burst.start()], record[burst.start():]
        offset = 0
        while match := _HEADER.search(record, offset):
            ident = match[1].decode("ascii")
            end = match.end() + int(match[2], 16) + 2
            frame = record[match.start():end]
            offset = match.end()
            if (end > len(record) or checksum(frame[:-2]) != frame[-2:].upper()
                    or (end < len(record) and record[end] in b"0123456789abcdefABCDEF")):
                if ident == "p" or self.on_invalid:
                    self.rejected += 1
                if self.on_invalid:
                    self.on_invalid(ident)
                continue
            offset = end
            try:
                payload = frame[3:-2].decode("ascii")
            except UnicodeDecodeError:
                if self.on_invalid:
                    self.on_invalid(ident)
                self.rejected += 1
                continue
            if self.on_frame:
                self.on_frame(ident, payload, frame)
            if ident == "p":
                yield payload
        if burst:
            self.on_burst(binary)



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
        # TM8110 P04 210n reports a one-digit selection. Keep the short
        # scan marker separate and avoid inferring captures from it.
        if len(data) == 4:
            if mode == "scanning":
                return Channel("scanning")
            if mode not in ("selected", "invalid"):
                return None
        zone, number = None, int(data[3:])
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
