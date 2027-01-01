"""Serve the radio console and relay commands to local radio daemons."""

import argparse
import asyncio
import http.client
import ipaddress
import json
import math
import os
import sqlite3
import re
import threading
import time
import tomllib
from collections import deque
from contextlib import asynccontextmanager, closing, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .channelmap import DEFAULT, ReloadingMap
from .correlation import correlate, report as correlation_report
from .metadata import snapshots
from .reader import Radio
from .streamstats import read_stats

ASSETS = Path(__file__).with_name("panel_assets")
HISTORY = 30
ACTIVITY_LIMIT = 10000
ACTIVITY_BACKFILL = 512
ACTIVITY_WINDOWS = (1, 5, 15, 60)


@dataclass(frozen=True)
class SimocoPanelRadio:
    """External MAP27 daemon; never pass this configuration to a CCDI driver."""
    name: str
    model: str
    port: int
    capabilities: dict
    allow_volume_control: bool = False
    allow_queries: bool = False
    allow_control: bool = False

    @classmethod
    def load(cls, section):
        radio = cls(**section)
        if radio.model != "SRM9000" or not isinstance(radio.name, str) or not radio.name.strip():
            raise ValueError("Invalid Simoco identity")
        if type(radio.port) is not int or not 1 <= radio.port <= 65535:
            raise ValueError("Invalid Simoco port")
        if type(radio.allow_volume_control) is not bool or radio.allow_queries is not False or radio.allow_control is not False:
            raise ValueError("Simoco permits only explicit volume control")
        if not isinstance(radio.capabilities, dict) or any(
            k not in ("receiver_activity", "channel_reporting", "display", "position")
            or v not in ("enabled", "disabled", "unsupported", "unknown")
            for k, v in radio.capabilities.items()
        ) or radio.capabilities.get("position") == "enabled":
            raise ValueError("Invalid Simoco capabilities")
        return radio


def load_radios(path, port):
    with path.open("rb") as stream:
        sections = tomllib.load(stream)
        names = list(sections)
    if not names or any(not re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in names):
        raise ValueError("Expected radio sections with simple IDs")
    radios = {name: SimocoPanelRadio.load(sections[name])
              if isinstance(sections[name], dict) and sections[name].get("model") == "SRM9000"
              else Radio.load(path, name) for name in names}
    ports = [r.port for r in radios.values()]
    if None in ports or len(set(ports)) != len(ports) or port in ports:
        raise ValueError("Each radio and the panel need a distinct port")
    return radios


def request_json(port, endpoint, radio_id=None, data=None):
    # No redirects, proxy environment, caller-supplied host or arbitrary URL.
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=26 if radio_id else 3)) as conn:
        headers = {}
        body = None
        if radio_id:
            headers = {"X-Tait-Radio": radio_id, "Content-Type": "application/json"}
            body = json.dumps(data)
        conn.request("POST" if radio_id else "GET", "/api/v1/" + endpoint, body, headers)
        with conn.getresponse() as response:
            if not radio_id and response.status != 200:
                raise ConnectionError("Cannot read radio state")
            return response.status, json.load(response)


class ReceiverState:
    """Attribution shared by the live graph and durable utilisation."""
    def __init__(self):
        self.busy = self.channel = None
        self.busy_since = None

    def observe(self, item):
        stamp, kind, observed, c, live = item
        if not live:
            self.busy = self.channel = None
            self.busy_since = None
            return
        mode = (c or {}).get("mode")
        label = ({"number": c["channel"], "zone": c.get("zone")}
                 if mode in ("selected", "captured", "temporary") and c.get("channel") is not None
                 else None)
        if kind.startswith("channel."):
            if self.busy is None and observed is not None:
                self.busy = observed
                if self.busy is True:
                    self.busy_since = stamp
            if self.busy is True:
                self.channel = label
        elif kind == "receiver.busy":
            self.busy = True
            self.busy_since = stamp
            # The channel can remain captured through several carrier bursts.
            self.channel = label
        elif kind.startswith("radio."):
            if observed != self.busy:
                self.busy = observed
                self.busy_since = stamp if self.busy is True else None
                self.channel = label if self.busy is True else None
        elif kind == "receiver.idle":
            self.busy = False
            self.busy_since = None
            self.channel = None

    def value(self):
        return ("busy", self.channel) if self.busy is True else (
            "idle" if self.busy is False else "unknown", None)


def activity_intervals(events, start, end):
    """Build clipped receiver intervals from ordered observed transitions."""
    receiver = ReceiverState()
    cursor = start
    result = []

    def emit(until):
        nonlocal cursor
        until = max(cursor, min(end, until))
        if until > cursor:
            state, channel = receiver.value()
            entry = {"start": cursor, "end": until, "state": state, "channel": channel}
            if result and result[-1]["state"] == state and result[-1]["channel"] == channel:
                result[-1]["end"] = until
            else:
                result.append(entry)
        cursor = until

    for item in events:
        if item[0] > end:
            break
        emit(item[0])
        before = receiver.value()
        receiver.observe(item)
        after = receiver.value()
        if (item[1] == "channel.captured" and before == ("busy", None)
                and after[0] == "busy" and after[1] is not None
                and receiver.busy_since is not None
                and 0 <= item[0] - receiver.busy_since <= 2 and result):
            previous = result[-1]
            if (previous["state"] == "busy" and previous["channel"] is None
                    and previous["end"] == item[0]
                    and previous["start"] >= receiver.busy_since):
                previous["channel"] = after[1]
                if (len(result) > 1 and result[-2]["state"] == "busy"
                        and result[-2]["channel"] == after[1]
                        and result[-2]["end"] == previous["start"]):
                    result[-2]["end"] = previous["end"]
                    result.pop()
    emit(end)
    return result


class ActivityArchive:
    """SQLite interval archive. Caller holds the ReceiverActivity lock.

    Only known intervals are stored. Adjacent checkpoint pieces of the
    same segment are extended in place, not counted as additional RXs.
    """
    def __init__(self, path=None):
        self.db = sqlite3.connect(str(path) if path else ":memory:", check_same_thread=False)
        if path:
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS intervals (
                id INTEGER PRIMARY KEY, start REAL NOT NULL, end REAL NOT NULL,
                busy INTEGER NOT NULL, zone INTEGER, channel INTEGER
            );
            CREATE INDEX IF NOT EXISTS interval_end ON intervals(end);
            CREATE TABLE IF NOT EXISTS receptions (
                event_id TEXT PRIMARY KEY, start REAL NOT NULL, end REAL NOT NULL,
                zone INTEGER, channel INTEGER, initial_dbm INTEGER NOT NULL,
                min_dbm INTEGER NOT NULL, peak_dbm INTEGER NOT NULL,
                sum_dbm INTEGER NOT NULL, samples INTEGER NOT NULL,
                complete INTEGER NOT NULL, reason TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS reception_end ON receptions(end);
        """)
        self.receiver = ReceiverState()
        self.cursor = None
        self.row = None

    def record_reception(self, item):
        """Archive an RF summary independently of observed airtime intervals."""
        if item.get("event") != "receiver.reception" or item.get("source") != "serial":
            return
        try:
            r = item["reception"]
            identity = item["id"]
            start = datetime.fromisoformat(r["start"]).timestamp()
            end = datetime.fromisoformat(r["end"]).timestamp()
            channel, zone = r["channel"]["channel"], r["channel"]["zone"]
            initial, minimum, peak, total, count = (r[k] for k in
                ("initial_dbm", "min_dbm", "peak_dbm", "sum_dbm", "samples"))
            if (not isinstance(identity, str) or not identity or len(identity) > 128
                    or not math.isfinite(start) or not math.isfinite(end) or end < start
                    or any(v is not None and (type(v) is not int or not 0 <= v <= 65535)
                           for v in (channel, zone))
                    or type(count) is not int
                    or any(type(v) not in (int, float) or not math.isfinite(v)
                           for v in (initial, minimum, peak, total))
                    or not 1 <= count <= 100000000
                    or not -3276.8 <= minimum <= initial <= peak <= 3276.7
                    or not minimum * count - 1e-6 <= total <= peak * count + 1e-6
                    or type(r["complete"]) is not bool
                    or r["reason"] not in ("idle", "channel_change", "tx", "link_lost")):
                return
        except (KeyError, TypeError, ValueError, OverflowError):
            return
        with self.db:
            self.db.execute("""INSERT OR IGNORE INTO receptions
                (event_id,start,end,zone,channel,initial_dbm,min_dbm,peak_dbm,sum_dbm,samples,complete,reason)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (identity,start,end,zone,channel,initial,minimum,peak,total,count,int(r["complete"]),r["reason"]))

    def recent_receptions(self, start, end):
        # Whole-burst summaries, not clipped samples. Include bursts ending in the window.
        return [{"start":a,"end":b,"zone":z,"channel":ch,"initial_dbm":i,
                 "min_dbm":lo,"peak_dbm":hi,"average_dbm":total/n,"samples":n,
                 "complete":bool(complete),"reason":reason}
                for a,b,z,ch,i,lo,hi,total,n,complete,reason in self.db.execute(
                    """SELECT start,end,zone,channel,initial_dbm,min_dbm,peak_dbm,sum_dbm,samples,complete,reason
                       FROM receptions WHERE end>=? AND end<=? ORDER BY end DESC LIMIT 100""", (start,end))]

    def advance(self, stamp):
        if self.cursor is None:
            self.cursor = stamp
            return
        if stamp <= self.cursor:
            return
        state, channel = self.receiver.value()
        if state != "unknown":
            with self.db:
                if self.row is None:
                    self.row = self.db.execute(
                        "INSERT INTO intervals(start,end,busy,zone,channel) VALUES (?,?,?,?,?)",
                        (self.cursor, stamp, state == "busy", (channel or {}).get("zone"),
                         (channel or {}).get("number"))).lastrowid
                else:
                    self.db.execute("UPDATE intervals SET end=? WHERE id=?", (stamp, self.row))
        self.cursor = stamp

    def observe(self, item):
        stamp = item[0]
        # A delayed transition can arrive just after a periodic checkpoint.
        # Trim the last persisted interval to the observation time, where
        # possible, instead of assigning it to the old state.
        before = self.receiver.value()
        self.receiver.observe(item)
        after = self.receiver.value()
        if before == after:
            return
        late_capture = (item[1] == "channel.captured" and before == ("busy", None)
                       and after[0] == "busy" and after[1] is not None
                       and self.receiver.busy_since is not None
                       and 0 <= stamp - self.receiver.busy_since <= 2)
        new_receiver = self.receiver
        # advance with the *previous* state, then switch to the new one
        self.receiver = ReceiverState()
        self.receiver.busy = {"busy": True, "idle": False, "unknown": None}[before[0]]
        self.receiver.busy_since = new_receiver.busy_since if late_capture else None
        self.receiver.channel = after[1] if late_capture else before[1]
        if late_capture and self.row is not None:
            with self.db:
                self.db.execute("UPDATE intervals SET zone=?,channel=? WHERE id=? AND busy=1 AND channel IS NULL",
                                (after[1]["zone"], after[1]["number"], self.row))
        if self.cursor is not None and stamp < self.cursor and self.row is not None:
            with self.db:
                self.db.execute("UPDATE intervals SET end=MAX(start,?) WHERE id=?", (stamp, self.row))
                self.db.execute("DELETE FROM intervals WHERE id=? AND end<=start", (self.row,))
            self.cursor = stamp
        self.advance(stamp)
        self.receiver = new_receiver
        if not late_capture:
            self.row = None

    def reset(self, history, snapshot):
        # Never bridge an unobserved outage or replay already archived
        # events. Only a new archive can seed from daemon history.
        existing = self.db.execute("SELECT 1 FROM intervals LIMIT 1").fetchone()
        self.receiver = ReceiverState()
        self.cursor = self.row = None
        if not existing:
            for item in history:
                self.observe(item)
        self.observe(snapshot)

    def summary(self, days, end):
        start = end - days * 86400 if days else 0
        # The checkpoint worker persists open intervals every 30 seconds.
        # Include their live tail in the response without writing on GET.
        known, busy = self.db.execute(
            """SELECT COALESCE(SUM(MIN(end,?)-MAX(start,?)),0),
                      COALESCE(SUM(CASE WHEN busy THEN MIN(end,?)-MAX(start,?) ELSE 0 END),0)
               FROM intervals WHERE end>? AND start<?""",
            (end,start,end,start,start,end)).fetchone()
        rows = {}
        for zone, channel, seconds, count, last in self.db.execute(
            """SELECT zone,channel,SUM(MIN(end,?)-MAX(start,?)),COUNT(*),MAX(MIN(end,?))
               FROM intervals WHERE busy=1 AND end>? AND start<? GROUP BY zone,channel""",
            (end,start,end,start,end)):
            rows[(zone,channel)] = {"zone":zone,"channel":channel,"seconds":seconds,
                                    "segments":count,"last_rx":last}
        for zone, channel, last in self.db.execute(
            "SELECT zone,channel,MAX(end) FROM intervals WHERE busy=1 GROUP BY zone,channel"):
            row = rows.setdefault((zone,channel), {"zone":zone,"channel":channel,"seconds":0,
                                                    "segments":0,"last_rx":None})
            row["last_rx"] = last
        state, label = self.receiver.value()
        if self.cursor is not None and state != "unknown":
            tail = max(0, end-max(start,self.cursor))
            known += tail
            if state == "busy":
                busy += tail
                key = ((label or {}).get("zone"), (label or {}).get("number"))
                row = rows.setdefault(key, {"zone":key[0],"channel":key[1],"seconds":0,
                                             "segments":0,"last_rx":None})
                row["seconds"] += tail
                if tail and (self.row is None or not row["segments"]):
                    row["segments"] += 1
                row["last_rx"] = end
        for zone, channel, total, count, peak, minimum in self.db.execute(
            """SELECT zone,channel,SUM(sum_dbm),SUM(samples),MAX(peak_dbm),MIN(min_dbm)
               FROM receptions WHERE complete=1 AND end>=? AND end<=?
               GROUP BY zone,channel""", (start,end)):
            row = rows.setdefault((zone,channel), {"zone":zone,"channel":channel,"seconds":0,
                                                    "segments":0,"last_rx":None})
            row.update(average_rssi_dbm=total/count, rssi_samples=count,
                       peak_rssi_dbm=peak, min_rssi_dbm=minimum)
        for row in rows.values():
            row.setdefault("average_rssi_dbm", None)
            row.setdefault("rssi_samples", 0)
            row.setdefault("peak_rssi_dbm", None)
            row.setdefault("min_rssi_dbm", None)
        earliest = self.db.execute("SELECT MIN(start) FROM intervals").fetchone()[0]
        if earliest is None:
            earliest = self.cursor
        return {"start": max(start,earliest) if earliest is not None else None, "end":end,
                "known_seconds":known,"busy_seconds":busy,
                "channels":sorted(rows.values(),key=lambda r:(-r["seconds"],-(r["last_rx"] or 0)))}


class ReceiverActivity:
    """Panel-owned, bounded history, independent of browser connections."""

    def __init__(self, path=None):
        self.lock = threading.Lock()
        self.events = deque(maxlen=ACTIVITY_LIMIT)
        self.archive = ActivityArchive(path)
        self.closed = False

    @staticmethod
    def record(item):
        return (datetime.fromisoformat(item["timestamp"]).timestamp(), item["event"],
                item.get("busy"), item.get("channel"),
                item.get("connected") is True and item.get("source") == "serial")

    def reset(self, history, snapshot):
        with self.lock:
            if self.closed:
                return
            self.events.clear()
            self.events.extend(self.record(item) for item in history)
            self.events.append(self.record(snapshot))
            self.archive.reset(list(self.events)[:-1], self.events[-1])
            for item in (*history, snapshot):
                self.archive.record_reception(item)

    def append(self, item):
        with self.lock:
            if self.closed:
                return
            self.events.append(self.record(item))
            self.archive.observe(self.events[-1])
            self.archive.record_reception(item)
            cutoff = self.events[-1][0] - 3600
            while len(self.events) > 1 and self.events[1][0] < cutoff:
                self.events.popleft()

    def offline(self):
        with self.lock:
            if not self.closed and self.events and self.events[-1][4]:
                self.events.append((time.time(), "radio.offline", None, None, False))
                self.archive.observe(self.events[-1])

    def checkpoint(self):
        with self.lock:
            if not self.closed and self.archive.receiver.value()[0] != "unknown":
                self.archive.advance(time.time())

    def close(self):
        # Subscriber threads can still be unwinding an HTTP read at shutdown.
        # Serialize the final interval and close with their writes, and ignore
        # any late observations once the archive has been closed.
        with self.lock:
            if self.closed:
                return
            self.closed = True
            try:
                self.archive.observe((time.time(), "radio.offline", None, None, False))
            finally:
                self.archive.db.close()

    def summary(self, days):
        with self.lock:
            return self.archive.summary(days, time.time())

    def archived_bursts(self, start, end):
        with self.lock:
            return [{"start": a, "end": b, "channel": None if ch is None else
                     {"number": ch, "zone": z}}
                    for a, b, z, ch in self.archive.db.execute(
                        "SELECT start,end,zone,channel FROM intervals "
                        "WHERE busy=1 AND start>=? AND end<=? AND id!=? ORDER BY start",
                        (start, end, self.archive.row or -1))]

    def view(self, minutes, end=None):
        end = time.time() if end is None else end
        start = end - minutes * 60
        with self.lock:
            events = list(self.events)
            receptions = self.archive.recent_receptions(start, end)
        intervals = activity_intervals(events, start, end)
        known = sum(e["end"] - e["start"] for e in intervals if e["state"] != "unknown")
        busy = sum(e["end"] - e["start"] for e in intervals if e["state"] == "busy")
        return {"start": start, "end": end, "intervals": intervals,
                "known_seconds": known, "busy_seconds": busy, "receptions": receptions}


class RadioJournal:
    """Recent actual carrier starts and AVL/ANI reports, not sampled UI state."""
    LIMIT = 500

    def __init__(self):
        self.lock = threading.Lock()
        self.rows = {}
        self.active = None

    @staticmethod
    def channel(item):
        c = item.get("channel") or {}
        if c.get("mode") in ("selected", "captured", "temporary") and c.get("channel") is not None:
            return {"number": c["channel"], "zone": c.get("zone")}
        return None

    def _observe(self, item):
        kind = item["event"]
        if item.get("source") != "serial" or item.get("connected") is not True:
            self.active = None
            return
        identity = item["id"]
        stamp = datetime.fromisoformat(item["timestamp"]).timestamp()
        channel = self.channel(item)
        if kind == "receiver.busy":
            row = self.rows.get(identity)
            if row is None:
                row = {"id": identity, "timestamp": stamp, "event": "carrier", "channel": channel}
                self.rows[identity] = row
            self.active = identity
        elif kind in ("receiver.idle", "channel.scanning", "radio.reset"):
            self.active = None
        elif kind == "channel.captured" and self.active is not None and item.get("busy") is True:
            row = self.rows.get(self.active)
            if (row and row["channel"] is None and channel is not None
                    and 0 <= stamp - row["timestamp"] <= 2):
                self.rows[self.active] = dict(row, channel=channel)
        elif kind.startswith(("position.", "ani.")):
            data = item.get("position") or item.get("ani")
            if isinstance(data, dict):
                if data.get("protocol") == "MDC1200":
                    label = "MDC1200"
                elif item.get("ani"):
                    label = "ANI"
                else:
                    label = "AVL" if kind == "position.report" else "Partial AVL"
                self.rows[identity] = {
                    "id": identity, "timestamp": stamp,
                    "event": label,
                    "channel": channel,
                    "report": data if label == "MDC1200" else {k: data.get(k) for k in ("unit_id", "status", "latitude", "longitude", "speed_kmh")},
                }
        if len(self.rows) > self.LIMIT:
            oldest = min(self.rows, key=lambda k: self.rows[k]["timestamp"])
            del self.rows[oldest]

    def observe(self, item):
        with self.lock:
            self._observe(item)

    def rebuild(self, history, snapshot):
        with self.lock:
            self.active = None
            # The two history queries overlap in time, not event identity.
            for item in sorted(history, key=lambda e: int(e["id"].split(":")[1])):
                self._observe(item)
            self._observe(snapshot)

    def offline(self):
        with self.lock:
            self.active = None

    def view(self):
        with self.lock:
            return list(self.rows.values())


def journal_view(stations, mapping):
    rows = []
    for key, station in stations.items():
        for event in station.journal.view():
            row = dict(event, radio=key, name=station.info["name"])
            channel = row["channel"]
            if channel is not None:
                entry = mapping.lookup(key, channel["number"], channel.get("zone"))
                if entry is not None:
                    row["channel_name"] = entry.name
                    row["official_channel"] = entry.official
            rows.append(row)
    rows.sort(key=lambda r: (r["timestamp"], r["radio"], int(r["id"].split(":")[1])), reverse=True)
    return {"entries": rows[:RadioJournal.LIMIT],
            "sources": [{"radio": key, "name": station.info["name"],
                         "connected": station.state["connected"]} for key, station in stations.items()]}


def radio_health(stations):
    """Report the same live connection state used by the browser."""
    radios = []
    for key, station in stations.items():
        state = station.state
        radios.append({"radio": key, "name": station.info["name"],
                       "connected": state["connected"] is True,
                       "phase": state["phase"]})
    connected = sum(radio["connected"] for radio in radios)
    total = len(radios)
    return {"status": "ok" if total and connected == total else "degraded",
            "connected": connected, "total": total, "radios": radios}


class Station:
    """One subscriber per daemon, shared by all browser sessions."""

    def __init__(self, key, radio, state_dir=None):
        self.key = key
        self.radio = radio
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.info = {"radio": key, "name": radio.name, "model": radio.model,
                     "capabilities": radio.capabilities,
                     "mdc1200": getattr(radio, "mdc1200_port", None) is not None,
                     "preferred": radio.allow_control}
        self.state = self.offline("connecting")
        self.activity = ReceiverActivity(state_dir / (key + '.sqlite3') if state_dir else None)
        self.journal = RadioJournal()

    def offline(self, phase):
        return dict(self.info, phase=phase, connected=False, channel=None, busy=None,
                    history=[], reports=[], query=False, control=False, scan=None, session=None,
                    volume_control=False, volume=None, firmware=None, rssi_dbm=None,
                    reported_channel=None, flags=None, rx_rssi=None)

    def run(self):
        while not self.stop.is_set():
            try:
                self.listen()
                self.activity.offline()
                self.journal.offline()
                self.state = self.offline("offline")
            except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
                self.activity.offline()
                self.journal.offline()
                if self.state["phase"] != "offline":
                    self.state = self.offline("offline")
            self.stop.wait(2)

    def listen(self):
        with closing(http.client.HTTPConnection("127.0.0.1", self.radio.port, timeout=35)) as conn:
            avl = self.info["mdc1200"] or self.radio.capabilities.get("position") == "enabled"
            types = "channel.*,receiver.*,radio.*" + (",position.*,ani.*" if avl else "")
            if self.radio.model != "SRM9000" and (self.radio.rssi_idle_ms or self.radio.rssi_busy_ms):
                types += ",signal.*"
            conn.request("GET", "/api/v1/events?types=" + types,
                         headers={"Accept": "text/event-stream"})
            with conn.getresponse() as response:
                if response.status != 200 or response.headers.get_content_type() != "text/event-stream":
                    raise ConnectionError("Unexpected radio stream")
                session = None
                for item in snapshots(response):
                    if self.stop.is_set():
                        return
                    if item["radio"] != self.key or item["model"] != self.radio.model:
                        raise ValueError("Wrong radio for this port")
                    prefix, sequence = item["id"].split(":")
                    rebuilding = session != prefix or item["event"] == "radio.reset"
                    if rebuilding:
                        session = prefix
                        _, policy = request_json(self.radio.port, "queries")
                        if policy["radio"] != self.key:
                            raise ValueError("Wrong radio policy")
                        volume_enabled = False
                        if self.radio.model == "SRM9000":
                            _, info = request_json(self.radio.port, "info")
                            if info.get("radio") != self.key or info.get("model") != self.radio.model:
                                raise ValueError("Wrong radio info")
                            volume_enabled = (self.radio.allow_volume_control and
                                              info.get("controls", {}).get("volume") is True)
                        # The open stream buffers events while history loads.
                        def recent(filters, limit=HISTORY):
                            _, events = request_json(self.radio.port,
                                f"events/recent?types={filters}&limit={limit}")
                            return [e for e in events if e["radio"] == self.key and
                                    e["id"].startswith(prefix + ":") and
                                    int(e["id"].split(":")[1]) <= int(sequence)]

                        history = recent("channel.*")
                        reports = recent("position.*,ani.*") if avl else []
                        activity_history = recent("channel.*,receiver.*,radio.*", ACTIVITY_BACKFILL)
                        self.activity.reset(activity_history, item)
                        self.journal.rebuild(activity_history + reports, item)
                    elif avl and item["event"].startswith(("position.", "ani.")):
                        reports = (reports + [item])[-HISTORY:]
                    elif item["event"].startswith("channel."):
                        history = (history + [item])[-HISTORY:]
                    if not rebuilding and item["event"].startswith(("receiver.", "channel.", "radio.")):
                        self.activity.append(item)
                    if not rebuilding:
                        self.journal.observe(item)
                    live = item["source"] == "serial" and item["connected"] is True
                    query = (live and self.radio.allow_queries and policy["enabled"]
                             and policy["queries"]["channel"] not in ("unsupported", "unavailable"))
                    control = query and self.radio.allow_control and policy.get("control", False)
                    # Receiver updates share unchanged history with the preceding snapshot.
                    self.state = dict(self.info, phase=item["phase"], source=item["source"],
                        connected=live, session=session, channel=item["channel"], busy=item["busy"],
                        query=query, control=control, scan=policy.get("scan_target") if control else None,
                        scan_targets=policy.get("scan_targets", []) if control else [],
                        history=history, reports=reports,
                        volume_control=live and volume_enabled, event_id=item['id'],
                        **{k: item.get(k) if live else None for k in
                           ('volume', 'firmware', 'rssi_dbm', 'reported_channel', 'flags', 'rx_rssi', 'idle_rssi_db')})

    def command(self, action, body):
        if not self.lock.acquire(blocking=False):
            raise HTTPException(409, "Another command is running")
        try:
            state = self.state
            if not state["connected"] or body.get("session") != state["session"]:
                raise HTTPException(409, "Radio disconnected or restarted. Check its current state.")
            if action == "volume":
                if self.radio.model != "SRM9000" or not state.get("volume_control"):
                    raise HTTPException(403, "Volume control disabled for this radio")
                args = body.get("args")
                if (not isinstance(args, dict) or set(args) != {"volume"} or
                        type(args["volume"]) is not int or not 0 <= args["volume"] <= 31):
                    raise HTTPException(422, "Expected integer volume 0–31")
                try:
                    status, result = request_json(self.radio.port, "control/volume", self.key, args)
                    if status == 200 and (result.get("radio") != self.key or
                            result.get("action") != "volume" or result.get("verified") is not True
                            or result.get("volume") != args["volume"]):
                        raise ValueError("Unexpected volume reply")
                    return JSONResponse(result, status_code=status)
                except (OSError, http.client.HTTPException, ValueError, AttributeError) as exc:
                    raise HTTPException(502, "No reliable reply. Check volume before retrying.") from exc
            if not state["query"] or (action != "channel" and not state["control"]):
                raise HTTPException(403, "Command disabled for this radio")
            args = body.get("args")
            if not isinstance(args, dict):
                raise HTTPException(422, "Expected command arguments")
            if action == "select":
                if set(args) not in ({"channel"}, {"channel", "zone"}):
                    raise HTTPException(422, "Expected channel and optional zone")
                for key, value in args.items():
                    if type(value) is not int or not 0 <= value <= (99 if key == "zone" else 9999):
                        raise HTTPException(422, "Invalid channel or zone")
                if "zone" in args and self.radio.model != "TM8200":
                    raise HTTPException(422, "This radio does not support zones")
            elif action == "resume" and args:
                if set(args) != {"target"} or not any(
                    entry["name"] == args["target"] for entry in state.get("scan_targets", [])
                ):
                    raise HTTPException(422, "Unknown scan target")
            elif args:
                raise HTTPException(422, "Unexpected command arguments")
            if action == "hold":
                channel = state["channel"]
                if not channel or channel["mode"] != "captured" or body.get("capture") != channel:
                    raise HTTPException(409, "The scan capture has changed")
            if action == "resume" and not (state["scan"] or state.get("scan_targets")):
                raise HTTPException(409, "No scan target configured")
            if action not in ("select", "hold", "resume", "channel"):
                raise HTTPException(404, "Unknown command")
            path = "query/channel" if action == "channel" else "control/" + action
            try:
                status, result = request_json(self.radio.port, path, self.key, args)
                if status == 200 and (result.get("radio") != self.key or
                        result.get("action" if action != "channel" else "query") != action):
                    raise ValueError("Unexpected response")
                return JSONResponse(result, status_code=status)
            except (OSError, http.client.HTTPException, ValueError, AttributeError) as exc:
                raise HTTPException(502, "No reliable reply. Check the channel before retrying.") from exc
        finally:
            self.lock.release()


async def stream(stations):
    previous = {}
    deadline = 0
    while True:
        current = {key: station.state for key, station in stations.items()}
        changes = []
        for key, state in current.items():
            old = previous.get(key)
            if state is old:
                continue
            # Carrier changes can be frequent. Send channel history once per revision.
            update = state.copy()
            if old and old["history"] is state["history"]:
                del update["history"]
            if old and old["reports"] is state["reports"]:
                del update["reports"]
            changes.append(update)
        if changes or time.monotonic() >= deadline:
            yield "data: " + json.dumps({"radios": changes}, separators=(",", ":")) + "\n\n"
            deadline = time.monotonic() + 6
        previous = current
        await asyncio.sleep(0.1)


def create_app(radios, state_dir=None, channel_map_path=DEFAULT, trusted_hosts=()):
    # The proxy may run on another host, but its backend Host must still
    # be explicitly allowed. Never trust a wildcard or forwarded Host.
    if any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", host)
           for host in trusted_hosts):
        raise ValueError("Trusted hosts must be exact hostnames or IPv4 addresses (no port or wildcard)")
    channel_map = ReloadingMap(channel_map_path)
    if state_dir is not None:
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    stations = {key: Station(key, radio, state_dir) for key, radio in radios.items()}

    async def checkpoint():
        while True:
            await asyncio.sleep(30)
            for station in stations.values():
                await asyncio.to_thread(station.activity.checkpoint)

    @asynccontextmanager
    async def lifespan(app):
        for station in stations.values():
            threading.Thread(target=station.run, daemon=True, name=station.key).start()
        task = asyncio.create_task(checkpoint())
        try:
            yield
        finally:
            for station in stations.values():
                station.stop.set()
            task.cancel()
            try:
                with suppress(asyncio.CancelledError):
                    await task
            finally:
                for station in stations.values():
                    station.activity.close()

    app = FastAPI(lifespan=lifespan, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware,
                       allowed_hosts=["localhost", "127.0.0.1", *trusted_hosts])

    @app.middleware("http")
    async def protect(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/")
    async def index():
        return FileResponse(ASSETS / "index.html")

    @app.get("/journal")
    async def journal_page():
        return FileResponse(ASSETS / "journal.html")

    @app.get("/journal-data")
    def journal_data():
        return journal_view(stations, channel_map.get())

    @app.get("/health")
    def health():
        result = radio_health(stations)
        return JSONResponse(result, status_code=200 if result["status"] == "ok" else 503)

    @app.get("/streamstats")
    def stream_listener_stats():
        return read_stats()

    @app.get("/assets/{filename}")
    async def asset(filename: str):
        if filename not in ("panel.js", "panel.css", "journal.js", "streamstats.js", "streamstats.css", "theme.js"):
            raise HTTPException(404)
        return FileResponse(ASSETS / filename)

    @app.get("/channel-map")
    def channel_names():
        return channel_map.get().serialise()

    @app.get("/events")
    async def events():
        return StreamingResponse(stream(stations), media_type="text/event-stream",
                                 headers={"X-Accel-Buffering": "no"})

    @app.get("/activity/{key}")
    def activity(key: str, minutes: int = 1):
        if key not in stations:
            raise HTTPException(404, "Unknown radio")
        if minutes not in ACTIVITY_WINDOWS:
            raise HTTPException(422, "Choose 1, 5, 15 or 60 minutes")
        data = stations[key].activity.view(minutes)
        mapping = channel_map.get()
        linked = {e.link_radio for e in mapping.entries.values() if e.radio == key and e.link_radio}
        sources = {k: [e for e in stations[k].activity.view(minutes, data["end"])["intervals"]
                       if e["state"] == "busy"] for k in linked if k in stations}
        bursts = [e for e in data["intervals"] if e["state"] == "busy"]
        for b, match in zip(bursts, correlate(key, bursts, sources, mapping)):
            if match:
                b["channel"] = match
        receptions = data["receptions"]
        candidates = [{"start": r["start"], "end": r["end"], "channel": r["channel"]}
                      for r in receptions]
        for r, match in zip(receptions, correlate(key, candidates, sources, mapping)):
            if match:
                r.update(channel=match["number"], zone=match["zone"], inferred=True)
        return data

    @app.get("/correlation/{key}")
    def correlation(key: str, days: int = 1):
        if key not in stations:
            raise HTTPException(404, "Unknown radio")
        if days not in (1, 7, 30):
            raise HTTPException(422, "Choose 1, 7 or 30 days")
        end = time.time()
        start = end - days * 86400
        mapping = channel_map.get()
        linked = {e.link_radio for e in mapping.entries.values() if e.radio == key and e.link_radio}
        sources = {k: stations[k].activity.archived_bursts(start, end)
                   for k in linked if k in stations}
        return correlation_report(key, stations[key].activity.archived_bursts(start, end),
                                  sources, mapping)

    @app.get("/utilisation/{key}")
    def utilisation(key: str, days: int = 7):
        if key not in stations:
            raise HTTPException(404, "Unknown radio")
        if days not in (0, 1, 7, 30):
            raise HTTPException(422, "Choose 1, 7, 30 days or 0 for all recorded")
        return stations[key].activity.summary(days)

    @app.get("/diagnostics/{key}")
    def diagnostics(key: str):
        station = stations.get(key)
        if station is None or station.radio.model != "SRM9000":
            raise HTTPException(404, "No Simoco diagnostics for this radio")
        state = station.state
        if not state["connected"]:
            raise HTTPException(503, "Radio offline")
        try:
            _, item = request_json(station.radio.port, "status")
            if (item.get("radio") != key or item.get("model") != "SRM9000" or
                    item.get("connected") is not True or item.get("source") != "serial" or
                    item["id"].split(":")[0] != state["session"] or
                    station.state.get("session") != state["session"] or not station.state["connected"]):
                raise ValueError("Stale or incorrect radio status")
            return {"radio": key, "session": state["session"], "id": item["id"],
                    **{k: item.get(k) for k in ("rssi_dbm", "volume", "firmware", "flags",
                                               "reported_channel", "rx_rssi")}}
        except (OSError, http.client.HTTPException, ValueError, KeyError, AttributeError) as exc:
            raise HTTPException(503, "Simoco diagnostics unavailable") from exc

    @app.post("/command/{key}/{action}")
    def command(key: str, action: str, body: dict, request: Request):
        if (request.headers.get("origin") != "http://" + request.headers["host"]
                or request.headers.get("x-tait-radio") != key):
            raise HTTPException(403, "Use the local radio panel")
        if key not in stations:
            raise HTTPException(404, "Unknown radio")
        return stations[key].command(action, body)

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("/etc/tait/radios.toml"))
    parser.add_argument("--port", type=int, default=8210)
    parser.add_argument("--host", type=ipaddress.IPv4Address, default="127.0.0.1",
                        help="IPv4 listen address (default: loopback)")
    parser.add_argument("--trusted-host", action="append", default=[],
                        help="Additional exact trusted backend hostname/IP; repeat as needed")
    parser.add_argument("--state-dir", type=Path, default=os.environ.get("STATE_DIRECTORY"))
    parser.add_argument("--channel-map", type=Path, default=DEFAULT)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Invalid panel port")
    try:
        radios = load_radios(args.config, args.port)
        app = create_app(radios, args.state_dir, args.channel_map, args.trusted_host)
    except (TypeError, ValueError, OSError) as exc:
        parser.error(str(exc))
    uvicorn.run(app, host=str(args.host), port=args.port, proxy_headers=False,
                timeout_graceful_shutdown=2, access_log=False)


if __name__ == "__main__":
    main()
