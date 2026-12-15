"""Single-event-loop state and bounded event history for one radio."""

import asyncio
import json
from collections import deque
from dataclasses import asdict
from datetime import datetime, timezone
from uuid import uuid4

from .ccdi import ProgressReader, RadioState
from .reader import Radio
from .position import decode
from .queries import Queries


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Monitor:
    def __init__(self, radio_id: str, radio: Radio, source="serial", history=512):
        self.radio_id = radio_id
        self.radio = radio
        self.source = source
        self.phase = "starting"
        self.state = RadioState(radio.model)
        self.queries = Queries(radio)
        self.reader = self.new_reader()
        self.started = now()
        self.last_byte = self.last_progress = None
        self.last_receiver = self.last_channel = self.last_position = None
        self.bytes_seen = self.rejected = 0
        self.error = None
        self.session = uuid4().hex
        self.sequence = 0
        self.history = deque(maxlen=history)
        self.changed = asyncio.Event()

    def new_reader(self):
        enabled = self.radio.capabilities.get("position") == "enabled"
        return ProgressReader(self.queries.receive, self.queries.invalid,
                              self.burst if enabled else None)

    def burst(self, payload):
        result = decode(payload)
        if result is None:
            self.rejected += 1
            return
        event, fields = result
        if event == "position.report":
            self.last_position = now()
        self.publish(event, **{event.split(".")[0]: fields})

    def info(self):
        return {
            "radio": self.radio_id, "name": self.radio.name, "model": self.radio.model,
            "source": self.source,
            "capabilities": {
                key: self.radio.capabilities.get(key, "unknown")
                for key in ("receiver_activity", "channel_reporting", "display", "position", "cctm")
            },
        }

    def health(self):
        return {
            "radio": self.radio_id, "source": self.source, "phase": self.phase,
            "connected": self.phase == "connected", "started_at": self.started,
            "bytes_seen": self.bytes_seen, "rejected": self.rejected,
            "last_byte_at": self.last_byte, "last_progress_at": self.last_progress,
            "last_receiver_change_at": self.last_receiver,
            "last_channel_change_at": self.last_channel,
            "last_position_at": self.last_position, "error": self.error,
        }

    def snapshot(self):
        return {
            "radio": self.radio_id, "source": self.source, "phase": self.phase,
            "connected": self.phase == "connected",
            "id": f"{self.session}:{self.sequence}", **asdict(self.state),
        }

    def publish(self, event, **details):
        self.sequence += 1
        record = dict(self.snapshot(), event=event, timestamp=now(), **details)
        self.history.append((self.sequence, record))
        self.changed.set()
        self.changed = asyncio.Event()

    def transition(self, phase, error=None):
        if self.phase == phase and self.error == error:
            return
        self.phase, self.error = phase, error
        if phase == "disconnected":
            self.state = RadioState(self.radio.model)
            self.reader = self.new_reader()
        self.publish("radio." + phase)

    def feed(self, chunk: bytes, *, final=False):
        if chunk:
            self.bytes_seen += len(chunk)
            if self.queries.pending:
                self.queries.pending.bytes_seen += len(chunk)
            self.last_byte = now()
        before = self.reader.rejected
        frames = self.reader.finish() if final else self.reader.feed(chunk)
        for message in frames:
            self.last_progress = now()
            event = self.state.update(message)
            if event:
                if event.startswith("receiver."):
                    self.last_receiver = self.last_progress
                else:
                    self.last_channel = self.last_progress
                self.publish(event)
        self.rejected += self.reader.rejected - before

    def cursor(self, last_id):
        if last_id == "0":
            return 0
        prefix, _, number = (last_id or "").partition(":")
        if prefix == self.session and number.isascii() and number.isdigit() and len(number) <= 20:
            return int(number)
        return -1

    def recent(self, filters=(), after=0):
        return [
            item for seq, item in self.history if seq > after and (
                not filters or any(
                    item["event"].startswith(f[:-1]) if f.endswith(".*")
                    else item["event"] == f for f in filters
                )
            )
        ]

    async def events(self, last_id=None, filters=(), heartbeat=15):
        cursor = self.cursor(last_id)
        initial = not last_id
        clock = asyncio.get_running_loop().time
        deadline = clock() + heartbeat
        while True:
            # Capture a consistent batch before yielding control to a slow client.
            wake = self.changed
            end = self.sequence
            if not end - len(self.history) <= cursor <= end:
                kind = "snapshot" if initial else "reset"
                batch = [dict(self.snapshot(), event="radio." + kind, timestamp=now())]
            else:
                batch = self.recent(filters, after=cursor)
            cursor = end
            initial = False
            for item in batch:
                yield f"id: {item['id']}\nevent: {item['event']}\ndata: {json.dumps(item)}\n\n"
            if batch:
                deadline = clock() + heartbeat
            if clock() >= deadline:
                yield ": heartbeat\n\n"
                deadline = clock() + heartbeat
            try:
                await asyncio.wait_for(wake.wait(), timeout=max(0, deadline - clock()))
            except asyncio.TimeoutError:
                pass
