"""Single-radio monitoring with optional CCDI queries and channel control."""

import argparse
import asyncio
import logging
import re
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path

import serial
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .control import control
from .mdc1200 import Listener as MDCListener
from .monitor import Monitor, now
from .queries import CCTM, QueryError
from .recording import DailyCapture
from .reader import Radio, open_capture

LOG = logging.getLogger("uvicorn.error")


async def serial_input(monitor, recording, retry=3):
    """Keep the API up during unplug/replug and resolve the USB path afresh."""
    radio = monitor.radio
    while True:
        try:
            device = radio.resolve()
            with serial.Serial(device, radio.baud, timeout=0, write_timeout=0.2, exclusive=True) as port:
                loop = asyncio.get_running_loop()
                readable = asyncio.Event()
                monitor.queries.attach(port)
                monitor.transition("connected")
                while True:
                    readable.clear()
                    loop.add_reader(port.fileno(), readable.set)
                    try:
                        await readable.wait()
                    finally:
                        loop.remove_reader(port.fileno())
                    chunk = port.read(4096)
                    if not chunk:
                        raise serial.SerialException("Serial device closed")
                    if isinstance(recording, DailyCapture):
                        recording.write(chunk)
                    elif recording:
                        try:
                            recording.write(chunk)
                            recording.flush()
                        except OSError as exc:
                            raise RuntimeError("Cannot write serial capture") from exc
                    monitor.feed(chunk)
        except (OSError, ValueError) as exc:
            if monitor.error != str(exc):
                LOG.warning("Serial input unavailable: %s", exc)
            monitor.transition("disconnected", str(exc))
        finally:
            monitor.queries.detach()
        await asyncio.sleep(retry)


async def replay_input(monitor, path):
    monitor.transition("replaying")
    with path.open("rb") as stream:
        while chunk := await asyncio.to_thread(stream.read, 4096):
            monitor.feed(chunk)
    monitor.feed(b"", final=True)
    monitor.transition("complete")


async def supervise(monitor, replay_path, recording):
    try:
        if replay_path is not None:
            await replay_input(monitor, replay_path)
        else:
            await serial_input(monitor, recording)
    except Exception as exc:
        LOG.exception("Input stopped")
        monitor.transition("disconnected", str(exc))


async def maintain_capture(daily):
    while True:
        daily.maintain()
        await asyncio.sleep(60)


async def cancel_task(task):
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


def create_app(radio_id, radio, *, replay_path=None, capture_path=None, capture_dir=None):
    if sum(p is not None for p in (replay_path, capture_path, capture_dir)) > 1:
        raise ValueError("Choose one live capture mode or replay alone")
    monitor = Monitor(radio_id, radio, "replay" if replay_path is not None else "serial")
    daily = None
    if capture_dir is not None:
        if not capture_dir.is_dir() or capture_dir.stat().st_mode & 0o077:
            raise ValueError("Use a dedicated private capture directory (mode 0700)")
        daily = DailyCapture(capture_dir, radio.retention_days, radio.capture_timezone)

    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            if replay_path is None and radio.mdc1200_port is not None:
                address = ("127.0.0.1", radio.mdc1200_port)
                transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                    lambda: MDCListener(monitor), local_addr=address)
                stack.callback(transport.close)
                LOG.info("MDC1200 listening on %s:%d", *address)
            recording = daily
            if daily:
                stack.callback(daily.close)
                stack.push_async_callback(cancel_task, asyncio.create_task(maintain_capture(daily)))
            elif capture_path:
                recording = stack.enter_context(open_capture(capture_path))
            task = asyncio.create_task(supervise(monitor, replay_path, recording))
            stack.push_async_callback(cancel_task, task)
            if (replay_path is None and radio.allow_queries
                    and (radio.rssi_busy_ms or radio.rssi_idle_ms)):
                stack.push_async_callback(cancel_task, asyncio.create_task(monitor.sample_rssi()))
            yield

    app = FastAPI(title="Tait radio monitor", version="1", lifespan=lifespan,
                  docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    @app.get("/api/v1/info")
    async def info():
        return monitor.info()

    @app.get("/api/v1/queries")
    async def queries():
        return {"radio": radio_id, "connected": monitor.phase == "connected",
                **monitor.queries.info()}

    @app.get("/api/v1/display")
    async def display():
        return {"radio": radio_id, "display": monitor.queries.display}

    @app.post("/api/v1/query/{name}")
    async def query(name: str, trace: bool = False, x_tait_radio: str | None = Header(default=None)):
        # Require an explicit target and a non-simple header. Cross-origin
        # browser forms must never cause serial writes.
        if x_tait_radio != radio_id:
            raise HTTPException(403, "Set X-Tait-Radio to the configured radio ID")
        if replay_path is not None:
            raise HTTPException(409, "Queries are unavailable in replay")
        try:
            result = await monitor.queries.run(name, trace)
            if name in CCTM:
                result.update(busy=monitor.state.busy, read_at=now())
        except QueryError as exc:
            body = {"detail": str(exc), "radio": radio_id, "query": name}
            if trace:
                body["trace"] = exc.trace
            return JSONResponse(body, status_code=exc.status, headers={"Cache-Control": "no-store"})
        return JSONResponse({"radio": radio_id, "query": name, **result},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/status")
    async def status():
        return monitor.snapshot()

    @app.post("/api/v1/control/{action}")
    async def change(action: str, args: dict, trace: bool = False,
                     x_tait_radio: str | None = Header(default=None)):
        if x_tait_radio != radio_id:
            raise HTTPException(403, "Set X-Tait-Radio to the configured radio ID")
        body = {"radio": radio_id, "action": action}
        status = 200
        try:
            body.update(await control(monitor, action, args, trace))
        except QueryError as exc:
            status = exc.status
            body["detail"] = str(exc)
            body["change_attempted"] = exc.change_attempted
            if trace:
                body["trace"] = exc.trace
        return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/health")
    async def health():
        code = 503 if monitor.phase in ("starting", "disconnected") else 200
        data = monitor.health()
        data["capture"] = daily.health() if daily else {"mode": "single" if capture_path else "off"}
        return JSONResponse(data, status_code=code)

    @app.get("/api/v1/channel")
    async def channel():
        return {"radio": radio_id, "channel": monitor.snapshot()["channel"]}

    def parse_filters(types):
        filters = types.split(",") if types else []
        if len(filters) > 16 or any(
            not re.fullmatch(r"(radio|channel|receiver|position|ani|signal)\.(\*|[a-z_]+)", f) for f in filters
        ):
            raise HTTPException(400, "Use comma-separated event names or channel.*,receiver.*,radio.*,position.*,ani.*")
        return filters

    @app.get("/api/v1/events/recent")
    async def recent(types: str = "", limit: int = Query(default=20, ge=1, le=512)):
        return monitor.recent(parse_filters(types))[-limit:]

    @app.get("/api/v1/events")
    async def events(types: str = "", last_event_id: str | None = Header(default=None)):
        filters = parse_filters(types)
        return StreamingResponse(
            monitor.events(last_event_id, filters), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("radio")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--port", type=int, help="override configured loopback port")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--live", action="store_true")
    source.add_argument("--replay", type=Path)
    parser.add_argument("--capture", type=Path, help="new private binary file for live input")
    parser.add_argument("--capture-dir", type=Path, help="rotate daily in a private per-radio directory")
    args = parser.parse_args()
    try:
        radio = Radio.load(args.config, args.radio)
        port = args.port if args.port is not None else radio.port
        if port is None or not 1 <= port <= 65535:
            parser.error("Configure port or supply --port (1-65535)")
        if args.replay and not args.replay.is_file():
            parser.error("--replay requires an existing regular file")
        app = create_app(args.radio, radio, replay_path=args.replay, capture_path=args.capture,
                         capture_dir=args.capture_dir)
    except (TypeError, ValueError, OSError) as exc:
        parser.error(str(exc))
    uvicorn.run(app, host="127.0.0.1", port=port, workers=1, proxy_headers=False,
                timeout_graceful_shutdown=3, access_log=False)


if __name__ == "__main__":
    main()
