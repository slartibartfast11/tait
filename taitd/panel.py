"""Loopback web control head. Only the existing daemons touch serial ports."""

import argparse
import asyncio
import http.client
import json
import re
import threading
import time
import tomllib
from collections import deque
from contextlib import asynccontextmanager, closing
from datetime import datetime
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .metadata import snapshots
from .reader import Radio

ASSETS = Path(__file__).with_name("panel_assets")
HISTORY = 30
ACTIVITY_LIMIT = 10000
ACTIVITY_BACKFILL = 512
ACTIVITY_WINDOWS = (1, 5, 15, 60)


def load_radios(path, port):
    with path.open("rb") as stream:
        names = list(tomllib.load(stream))
    if not names or any(not re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in names):
        raise ValueError("Expected radio sections with simple IDs")
    radios = {name: Radio.load(path, name) for name in names}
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


def activity_intervals(events, start, end):
    """Build clipped receiver intervals from ordered, observed transitions.

    A captured channel is usable only after a fresh capture event. Never
    carry a captured channel across an idle transition into the next burst.
    """
    busy = None
    channel = None
    pending = None
    cursor = start
    result = []

    def emit(until):
        nonlocal cursor
        until = max(cursor, min(end, until))
        if until > cursor:
            label = channel if busy is True else None
            state = "busy" if busy is True else "idle" if busy is False else "unknown"
            entry = {"start": cursor, "end": until, "state": state, "channel": label}
            if result and result[-1]["state"] == state and result[-1]["channel"] == label:
                result[-1]["end"] = until
            else:
                result.append(entry)
        cursor = until

    for item in events:
        stamp, kind, observed, c, live = item
        if stamp > end:
            break
        emit(stamp)
        if not live:
            busy = channel = pending = None
            continue
        mode = (c or {}).get("mode")
        label = ({"number": c["channel"], "zone": c.get("zone")}
                 if mode in ("selected", "captured", "temporary") and c.get("channel") is not None
                 else None)
        if kind.startswith("channel."):
            if mode == "captured":
                pending = label if busy is not True else None
                if busy is True:
                    channel = label
            else:
                pending = None
                if busy is True:
                    channel = label
            if busy is None and observed is not None:
                busy = observed
                if busy is True:
                    channel = label
                    pending = None
        elif kind == "receiver.busy":
            busy = True
            channel = label if mode in ("selected", "temporary") else pending if mode == "captured" else None
            pending = None
        elif kind == "receiver.idle":
            busy = False
            channel = pending = None
        elif kind.startswith("radio."):
            if observed != busy:
                busy = observed
                channel = label if busy is True and mode in ("selected", "temporary") else None
                pending = None
    emit(end)
    return result


class ReceiverActivity:
    """Panel-owned, bounded history, independent of browser connections."""

    def __init__(self):
        self.lock = threading.Lock()
        self.events = deque(maxlen=ACTIVITY_LIMIT)

    @staticmethod
    def record(item):
        return (datetime.fromisoformat(item["timestamp"]).timestamp(), item["event"],
                item.get("busy"), item.get("channel"),
                item.get("connected") is True and item.get("source") == "serial")

    def reset(self, history, snapshot):
        with self.lock:
            self.events.clear()
            self.events.extend(self.record(item) for item in history)
            self.events.append(self.record(snapshot))

    def append(self, item):
        with self.lock:
            self.events.append(self.record(item))
            cutoff = self.events[-1][0] - 3600
            while len(self.events) > 1 and self.events[1][0] < cutoff:
                self.events.popleft()

    def offline(self):
        with self.lock:
            if self.events and self.events[-1][4]:
                self.events.append((time.time(), "radio.offline", None, None, False))

    def view(self, minutes, end=None):
        end = time.time() if end is None else end
        start = end - minutes * 60
        with self.lock:
            events = list(self.events)
        intervals = activity_intervals(events, start, end)
        known = sum(e["end"] - e["start"] for e in intervals if e["state"] != "unknown")
        busy = sum(e["end"] - e["start"] for e in intervals if e["state"] == "busy")
        return {"start": start, "end": end, "intervals": intervals,
                "known_seconds": known, "busy_seconds": busy}


class Station:
    """One subscriber per daemon, shared by all browser sessions."""

    def __init__(self, key, radio):
        self.key = key
        self.radio = radio
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.info = {"radio": key, "name": radio.name, "model": radio.model,
                     "capabilities": radio.capabilities, "preferred": radio.allow_control}
        self.state = self.offline("connecting")
        self.activity = ReceiverActivity()

    def offline(self, phase):
        return dict(self.info, phase=phase, connected=False, channel=None, busy=None,
                    history=[], reports=[], query=False, control=False, scan=None, session=None)

    def run(self):
        while not self.stop.is_set():
            try:
                self.listen()
            except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
                self.activity.offline()
                if self.state["phase"] != "offline":
                    self.state = self.offline("offline")
            self.stop.wait(2)

    def listen(self):
        with closing(http.client.HTTPConnection("127.0.0.1", self.radio.port, timeout=35)) as conn:
            avl = self.radio.capabilities.get("position") == "enabled"
            types = "channel.*,receiver.*,radio.*" + (",position.*,ani.*" if avl else "")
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
                        # Subscribe first. Later events are buffered in the socket.
                        def recent(filters, limit=HISTORY):
                            _, events = request_json(self.radio.port,
                                f"events/recent?types={filters}&limit={limit}")
                            return [e for e in events if e["radio"] == self.key and
                                    e["id"].startswith(prefix + ":") and
                                    int(e["id"].split(":")[1]) <= int(sequence)]

                        history = recent("channel.*")
                        reports = recent("position.*,ani.*") if avl else []
                        self.activity.reset(recent("channel.*,receiver.*,radio.*", ACTIVITY_BACKFILL), item)
                    elif avl and item["event"].startswith(("position.", "ani.")):
                        reports = (reports + [item])[-HISTORY:]
                    elif item["event"].startswith("channel."):
                        history = (history + [item])[-HISTORY:]
                    if not rebuilding and item["event"].startswith(("receiver.", "channel.", "radio.")):
                        self.activity.append(item)
                    live = item["source"] == "serial" and item["connected"] is True
                    query = (live and self.radio.allow_queries and policy["enabled"]
                             and policy["queries"]["channel"] not in ("unsupported", "unavailable"))
                    control = query and self.radio.allow_control and policy.get("control", False)
                    # Publish immutable snapshots. Receiver chatter never displaces channel history.
                    self.state = dict(self.info, phase=item["phase"], source=item["source"],
                        connected=live, session=session, channel=item["channel"], busy=item["busy"],
                        query=query, control=control, scan=policy.get("scan_target") if control else None,
                        history=history, reports=reports)

    def command(self, action, body):
        if not self.lock.acquire(blocking=False):
            raise HTTPException(409, "Another command is running")
        try:
            state = self.state
            if not state["connected"] or body.get("session") != state["session"]:
                raise HTTPException(409, "Radio disconnected or restarted. Check its current state.")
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
            elif args:
                raise HTTPException(422, "Unexpected command arguments")
            if action == "hold":
                channel = state["channel"]
                if not channel or channel["mode"] != "captured" or body.get("capture") != channel:
                    raise HTTPException(409, "The scan capture has changed")
            if action == "resume" and not state["scan"]:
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


def create_app(radios):
    stations = {key: Station(key, radio) for key, radio in radios.items()}

    @asynccontextmanager
    async def lifespan(app):
        for station in stations.values():
            threading.Thread(target=station.run, daemon=True, name=station.key).start()
        try:
            yield
        finally:
            for station in stations.values():
                station.stop.set()

    app = FastAPI(lifespan=lifespan, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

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

    @app.get("/assets/{filename}")
    async def asset(filename: str):
        if filename not in ("panel.js", "panel.css"):
            raise HTTPException(404)
        return FileResponse(ASSETS / filename)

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
        return stations[key].activity.view(minutes)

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
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Invalid panel port")
    try:
        radios = load_radios(args.config, args.port)
    except (TypeError, ValueError, OSError) as exc:
        parser.error(str(exc))
    uvicorn.run(create_app(radios), host="127.0.0.1", port=args.port, proxy_headers=False,
                timeout_graceful_shutdown=2, access_log=False)


if __name__ == "__main__":
    main()
