"""Read-only, single-radio HTTP service for Linux."""

import argparse
import asyncio
import logging
import re
from contextlib import asynccontextmanager, nullcontext, suppress
from pathlib import Path

import serial
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .monitor import Monitor
from .reader import Radio, open_capture

LOG = logging.getLogger("uvicorn.error")


async def serial_input(monitor, recording, retry=3):
    """Keep the API up during unplug/replug and resolve the USB path afresh."""
    radio = monitor.radio
    while True:
        try:
            device = radio.resolve()
            with serial.Serial(device, radio.baud, timeout=0, exclusive=True) as port:
                loop = asyncio.get_running_loop()
                readable = asyncio.Event()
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
                    if recording:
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


def create_app(radio_id, radio, *, replay_path=None, capture_path=None):
    if replay_path is not None and capture_path is not None:
        raise ValueError("Capture requires live input")
    monitor = Monitor(radio_id, radio, "replay" if replay_path is not None else "serial")

    @asynccontextmanager
    async def lifespan(app):
        # Fail startup if the operator's requested capture cannot be created.
        with (open_capture(capture_path) if capture_path else nullcontext()) as recording:
            task = asyncio.create_task(supervise(monitor, replay_path, recording))
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(title="Tait passive monitor", version="1", lifespan=lifespan,
                  docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    @app.get("/api/v1/info")
    async def info():
        return monitor.info()

    @app.get("/api/v1/status")
    async def status():
        return monitor.snapshot()

    @app.get("/api/v1/health")
    async def health():
        code = 503 if monitor.phase in ("starting", "disconnected") else 200
        return JSONResponse(monitor.health(), status_code=code)

    @app.get("/api/v1/channel")
    async def channel():
        return {"radio": radio_id, "channel": monitor.snapshot()["channel"]}

    def parse_filters(types):
        filters = types.split(",") if types else []
        if len(filters) > 16 or any(
            not re.fullmatch(r"(radio|channel|receiver)\.(\*|[a-z_]+)", f) for f in filters
        ):
            raise HTTPException(400, "Use comma-separated event names or channel.*,receiver.*,radio.*")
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
    args = parser.parse_args()
    try:
        radio = Radio.load(args.config, args.radio)
        port = args.port if args.port is not None else radio.port
        if port is None or not 1 <= port <= 65535:
            parser.error("Configure port or supply --port (1-65535)")
        if args.replay and not args.replay.is_file():
            parser.error("--replay requires an existing regular file")
        app = create_app(args.radio, radio, replay_path=args.replay, capture_path=args.capture)
    except (TypeError, ValueError, OSError) as exc:
        parser.error(str(exc))
    uvicorn.run(app, host="127.0.0.1", port=port, workers=1, proxy_headers=False,
                timeout_graceful_shutdown=3, access_log=False)


if __name__ == "__main__":
    main()
