"""Single-event-loop state and bounded event history for one radio."""

import asyncio
import json
import time
from collections import deque
from dataclasses import asdict
from datetime import datetime, timezone
from uuid import uuid4
from statistics import median

from .ccdi import ProgressReader, RadioState
from .reader import Radio
from .position import decode
from .queries import Queries, QueryError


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
        self.rssi = None
        self.idle_samples = deque(maxlen=30)
        self.reception = None
        self.reception_number = 0
        self.reception_idle_deadline = None

    def finish_reception(self, reason):
        reception, self.reception = self.reception, None
        self.reception_idle_deadline = None
        if reception and reception["samples"]:
            self.publish("receiver.reception", reception=dict(
                reception, end=now(), complete=reason == "idle", reason=reason))

    def begin_reception(self):
        self.reception_number += 1
        channel = self.state.channel
        self.reception = {
            "start": now(),
            "channel": {"zone": channel.zone if channel and channel.channel is not None else None,
                        "channel": channel.channel if channel else None},
            "samples": 0, "sum_dbm": 0,
        }

    async def sample_rssi(self):
        """Poll through the serial arbiter while the configured interval is active."""
        clock = time.monotonic
        last_context = None
        due = 0
        while True:
            wake = self.changed
            if (self.reception_idle_deadline is not None
                    and clock() >= self.reception_idle_deadline):
                self.finish_reception("idle")
            busy = self.state.busy is True
            period = self.radio.rssi_busy_ms if busy else self.radio.rssi_idle_ms
            context = (self.queries.port, busy, self.state.channel, self.reception_number)
            if context != last_context:
                last_context, due = context, 0
            delay = 1
            if period and self.phase == "connected" and self.queries.available("rssi-raw"):
                if clock() >= due and not self.queries.depth:
                    reception = self.reception
                    started = clock()
                    try:
                        result = await self.queries.run("rssi-raw", timeout=0.25)
                    except QueryError as exc:
                        due = float("inf") if busy or exc.status == 422 else clock() + 10
                    else:
                        due = started + period / 1000
                        if (context == (self.queries.port, self.state.busy is True,
                                        self.state.channel, self.reception_number)
                                and reception is self.reception):
                            self.rssi = result["rssi_db"]
                            if (self.state.busy is False and self.state.channel
                                    and self.state.channel.mode == "selected"):
                                self.idle_samples.append(self.rssi)
                            if reception is not None and reception["samples"] < 100000000:
                                value = self.rssi
                                if not reception["samples"]:
                                    reception.update(initial_dbm=value, min_dbm=value, peak_dbm=value)
                                reception["min_dbm"] = min(reception["min_dbm"], value)
                                reception["peak_dbm"] = max(reception["peak_dbm"], value)
                                reception["sum_dbm"] += value
                                reception["samples"] += 1
                            self.publish("signal.rssi")
                    continue
                delay = min(0.1 if self.queries.depth else 1, max(0.01, due - clock()))
            if self.reception_idle_deadline is not None:
                delay = min(delay, max(0.01, self.reception_idle_deadline - clock()))
            try:
                await asyncio.wait_for(wake.wait(), delay)
            except asyncio.TimeoutError:
                pass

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
            **({"rssi_dbm": self.rssi,
                "idle_rssi_db": median(self.idle_samples) if self.idle_samples else None}
               if self.radio.rssi_idle_ms or self.radio.rssi_busy_ms else {}),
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
            self.finish_reception("link_lost")
            self.rssi = None
            self.idle_samples.clear()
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
                    self.idle_samples.clear()
                if self.radio.rssi_busy_ms:
                    if event == "receiver.idle":
                        self.reception_idle_deadline = time.monotonic() + 0.5
                    elif event == "receiver.busy":
                        if self.reception_idle_deadline is None:
                            self.begin_reception()
                        self.reception_idle_deadline = None
                    elif event.startswith("channel.") and self.state.busy is True:
                        channel = self.state.channel
                        reception = self.reception
                        tagged = False
                        if (channel.mode == "captured" and reception is not None
                                and reception["channel"]["channel"] is None):
                            age = (datetime.fromisoformat(self.last_progress)
                                   - datetime.fromisoformat(reception["start"])).total_seconds()
                            if 0 <= age <= 2:
                                reception["channel"] = {
                                    "zone": channel.zone, "channel": channel.channel,
                                }
                                tagged = True
                        if not tagged:
                            self.finish_reception("channel_change")
                            self.begin_reception()
                    elif (event.startswith("channel.") and self.reception_idle_deadline is not None
                          and self.state.channel.mode == "captured" and self.reception is not None
                          and self.reception["channel"]["channel"] is None):
                        age = (datetime.fromisoformat(self.last_progress)
                               - datetime.fromisoformat(self.reception["start"])).total_seconds()
                        if 0 <= age <= 2:
                            self.reception["channel"] = {
                                "zone": self.state.channel.zone,
                                "channel": self.state.channel.channel,
                            }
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
        clock = time.monotonic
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
