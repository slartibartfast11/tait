"""Shared CCDI transaction queue and fixed read-only queries."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import re
from time import monotonic

from .ccdi import decode_channel, encode_frame

# No caller-supplied identifiers, arguments or arbitrary serial writes.
CCTM = {"rssi": "063", "rssi-raw": "064", "temperature": "047"}
QUERIES = {
    **{name: ("q", "5" + code, "j") for name, code in CCTM.items()},
    "model": ("q", "0", "m"),
    "versions": ("q", "3", "v"),
    "serial": ("q", "4", "n"),
    "channel": ("f", "052", "p"),
    "display": ("q", "70", "d"),
}
ERRORS = {"01": "unsupported command", "02": "checksum error", "03": "parameter error",
          "05": "radio not ready", "06": "command rejected"}


class QueryError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.trace = []
        self.change_attempted = False


def display_object(payload):
    if not re.fullmatch(r"[12][0-9a-fA-F]{9}.*", payload):
        raise ValueError("Invalid display object")
    obj = {"x": int(payload[1:4], 16), "y": int(payload[4:7], 16),
           "font": int(payload[7:10], 16)}
    if payload[0] == "1":
        # Do not pass embedded terminal control sequences to CLI users.
        text = "".join(c if c.isprintable() else " " for c in payload[10:])
        return dict(obj, type="text", text=text)
    if not re.fullmatch(r"[0-9a-fA-F]{2}", payload[10:]):
        raise ValueError("Invalid icon ID")
    return dict(obj, type="icon", icon_id=int(payload[10:], 16))


class Reply:
    """Collect matched messages only. A prompt alone never constitutes success."""

    def __init__(self, name, model, *, errors_only=False):
        self.name = name
        self.errors_only = errors_only
        self.model = model
        self.future = asyncio.get_running_loop().create_future()
        self.bytes_seen = 0
        self.versions = {}
        self.temperatures = []
        self.objects = None
        self.timer = None
        self.trace = []

    def record(self, direction, frame):
        if len(self.trace) < 80:
            self.trace.append({direction: frame.decode("ascii")})

    def finish_versions(self):
        if not self.future.done():
            self.future.set_result({
                "records": dict(self.versions), "firmware": self.versions.get("01"),
                "missing": sorted({"00", "01", "02", "03"} - self.versions.keys()),
            })

    def finish_temperature(self):
        # 047 can return a second result. The wire format has no unit tag.
        if not self.future.done():
            self.future.set_result({"command": "047", "values": list(self.temperatures)})

    def receive(self, ident, data, frame):
        if self.future.done():
            return
        if ident == "e" and re.fullmatch("0[0-9A-Fa-f]{2}", data):
            self.record("rx", frame)
            code = data[1:].upper()
            self.future.set_exception(QueryError(
                422 if code == "01" else 502, f"CCDI {data}: {ERRORS.get(code, 'transaction error')}"))
            return
        if ident != QUERIES[self.name][2] or (ident == "p" and not data.startswith("21")):
            return
        if ident == "j" and data[:3] != CCTM[self.name]:
            return
        self.record("rx", frame)
        if self.errors_only:
            return
        try:
            result = self.decode(data)
        except ValueError as exc:
            self.future.set_exception(QueryError(502, str(exc)))
            return
        if result is not None:
            self.future.set_result(result)

    def decode(self, data):
        if self.name in CCTM:
            if not re.fullmatch(r"[+-]?[0-9]{1,5}", data[3:]):
                raise ValueError("Invalid CCTM numeric result")
            value = int(data[3:])
            if self.name == "temperature":
                if not -1200 <= value <= 1200:
                    raise ValueError("Invalid temperature result")
                self.temperatures.append(value)
                if len(self.temperatures) == 2:
                    self.finish_temperature()
                else:
                    self.timer = asyncio.get_running_loop().call_later(0.4, self.finish_temperature)
                return None
            if not -32768 <= value <= 32767:
                raise ValueError("Invalid RSSI result")
            return {"command": data[:3], "raw": value, "rssi_db": value / 10}
        if self.name == "model":
            if not re.fullmatch(r"\d{5}\.\d{2}", data):
                raise ValueError("Invalid model response")
            family = {"2": "TM8200", "3": "TM8100"}.get(data[1])
            return {"type": data[0], "model_code": data[1], "model": family,
                    "tier": data[2], "ccdi_version": data[3:]}
        if self.name == "serial":
            if not data.isprintable() or not data.strip():
                raise ValueError("Invalid serial number")
            return {"serial": data}
        if self.name == "versions":
            if not re.fullmatch(r"[0-9]{2}[ -~]*", data):
                raise ValueError("Invalid version record")
            self.versions[data[:2]] = data[2:]
            if self.timer:
                self.timer.cancel()
            # There is no version end marker. Label missing records explicitly.
            if {"00", "01", "02", "03"} <= self.versions.keys():
                self.finish_versions()
            else:
                self.timer = asyncio.get_running_loop().call_later(0.4, self.finish_versions)
            return None
        if self.name == "channel":
            channel = decode_channel(self.model, data)
            if channel is None:
                raise ValueError("Unknown channel report layout")
            return {"channel": asdict(channel), "match": "first_channel_report"}
        if data == "0":
            if self.objects is not None:
                raise ValueError("Unexpected second display start")
            self.objects = []
            return None
        if self.objects is None:
            return None
        if data[:1].upper() == "F":
            if data[1:] != "0":
                raise ValueError({"1": "Display refresh disabled", "2": "Display busy"}.get(
                    data[1:], "Invalid display end"))
            return {"objects": self.objects}
        if len(self.objects) >= 256:
            raise ValueError("Display object limit exceeded")
        self.objects.append(display_object(data))
        return None


class Queries:
    """One bounded FIFO per port. Queued work may never cross a reconnect."""

    def __init__(self, radio, *, timeout=4):
        self.radio = radio
        self.timeout = timeout
        self.port = self.pending = None
        self.lock = asyncio.Lock()
        self.depth = 0
        self.next_write = 0.0
        self.observed = {}
        self.display = None

    def attach(self, port):
        self.port = port
        self.observed.clear()
        self.display = None

    def detach(self):
        self.port = None
        self.display = None
        self.observed.clear()
        if self.pending and not self.pending.future.done():
            self.pending.future.set_exception(QueryError(503, "Radio disconnected"))

    def receive(self, ident, data, frame):
        if self.pending:
            self.pending.receive(ident, data, frame)

    def invalid(self, ident):
        reply = self.pending
        if reply and not reply.future.done() and ident == QUERIES[reply.name][2]:
            if ident in ("d", "v"):
                reply.future.set_exception(QueryError(502, "Corrupt multi-frame CCDI response"))

    def available(self, name):
        if name in CCTM:
            setting = self.radio.capabilities.get("cctm")
            if self.radio.model == "TM8200":
                return setting == "enabled"
            return setting not in ("disabled", "unsupported")
        if name == "display" and self.radio.model != "TM8200":
            return False
        capability = {"display": "display", "channel": "channel_reporting"}.get(name)
        return self.radio.capabilities.get(capability) not in ("disabled", "unsupported")

    def info(self):
        return {"enabled": self.radio.allow_queries, "queue_depth": self.depth,
                "control": self.radio.allow_control and self.radio.allow_queries
                           and self.available("channel"),
                "scan_target": self.radio.scan_target,
                "scan_targets": self.radio.scan_targets,
                "queries": {name: self.observed.get(name, "unknown") if self.available(name)
                            else "unavailable" for name in QUERIES}}

    async def run(self, name, trace=False, *, timeout=None):
        if name not in QUERIES:
            raise QueryError(404, "Unknown query")
        if not self.radio.allow_queries or not self.available(name):
            raise QueryError(403, "Query disabled for this radio")
        async with self.session() as port:
            return await self.transaction(port, name, trace, timeout=timeout)

    @asynccontextmanager
    async def session(self):
        """Reserve the port for a query or a whole read/change/read sequence."""
        port = self.port
        if port is None:
            raise QueryError(503, "No live serial connection")
        if self.depth >= 4:
            raise QueryError(429, "Query queue full")
        self.depth += 1
        try:
            async with self.lock:
                await asyncio.sleep(max(0, self.next_write - monotonic()))
                if port is not self.port:
                    raise QueryError(503, "Connection changed while waiting")
                yield port
        finally:
            self.depth -= 1

    async def transaction(self, port, name, trace, *, history=None, change=None, timeout=None):
        packet = change if change is not None else encode_frame(*QUERIES[name][:2])
        reply = self.pending = Reply(name, self.radio.model, errors_only=change is not None)
        if history is not None:
            reply.trace = history
        gap = 0.05
        try:
            reply.record("tx", packet)
            try:
                if port.write(packet) != len(packet):
                    raise OSError("Short serial write")
            except OSError as exc:
                raise QueryError(502, f"Serial write failed: {exc}") from exc
            try:
                # A channel change may only produce a prompt. Allow time for
                # rejection, then require a separate channel query for evidence.
                timeout = 0.35 if change is not None else (self.timeout if timeout is None else timeout)
                result = await asyncio.wait_for(reply.future, timeout=timeout)
            except asyncio.TimeoutError as exc:
                if change is not None:
                    gap = 0
                    return None
                raise QueryError(
                    504, f"No complete matching CCDI response ({reply.bytes_seen} RX bytes "
                         "including unrelated traffic)"
                ) from exc
            if self.port is not port:
                raise QueryError(503, "Radio disconnected during query")
            self.observed[name] = "observed" if name == "channel" else "confirmed"
            if name == "display":
                result["read_at"] = datetime.now(timezone.utc).isoformat()
                self.display = result
            return dict(result, trace=reply.trace) if trace else result
        except (QueryError, asyncio.CancelledError) as exc:
            gap = 0.5
            if isinstance(exc, QueryError):
                if exc.status == 422 and self.port is port and change is None:
                    self.observed[name] = "unsupported"
                if trace:
                    exc.trace = reply.trace
            raise
        finally:
            if reply.timer:
                reply.timer.cancel()
            self.pending = None
            self.next_write = monotonic() + gap
