"""Translate one local Tait event stream into a legacy status file."""

import argparse
import http.client
import json
import logging
import os
import signal
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

from .ccdi import Channel
from .labels import label
from .reader import Radio

LOG = logging.getLogger("tait.metadata")
LIVE = Path("/run/shm")
EVENTS = "/api/v1/events?types=channel.*,radio.*"


def snapshots(response):
    """Read the daemon's UTF-8 SSE data fields, ignoring comments and IDs."""
    data = bytearray()
    while True:
        line = response.readline(65537)
        if not line:
            raise ConnectionError("event stream closed")
        if len(line) > 65536:
            raise ValueError("oversized SSE line")
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            data.extend(line[5:] + b"\n")
            if len(data) > 65536:
                raise ValueError("oversized event")
        elif not line and data:
            item = json.loads(data)
            data.clear()
            if not isinstance(item, dict):
                raise ValueError("expected an event object")
            yield item


def subscribe(port, *, include_receiver=False):
    # A fresh snapshot is authoritative. Never backfill stale labels after downtime.
    path = EVENTS + (",receiver.*" if include_receiver else "")
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=45)) as conn:
        conn.request("GET", path, headers={"Accept": "text/event-stream"})
        with conn.getresponse() as response:
            if response.status != 200 or response.headers.get_content_type() != "text/event-stream":
                raise ConnectionError(f"unexpected SSE response: HTTP {response.status}")
            yield from snapshots(response)


class ConfigurationError(Exception):
    pass


def render(item, radio_id, radio, live):
    if item.get("radio") != radio_id or item.get("model") != radio.model:
        raise ConfigurationError("radio ID or model mismatch, check config and port")
    source = item.get("source")
    if source not in ("serial", "replay") or (live and source != "serial"):
        raise ConfigurationError("refusing this source for the selected output")
    if source == "serial" and item.get("connected") is not True:
        return None
    channel = item.get("channel")
    if channel is None:
        return None
    if not isinstance(channel, dict):
        raise ValueError("invalid channel object")
    mode = channel.get("mode")
    if mode in ("scanning", "invalid"):
        return label(radio.name, Channel(mode))
    number = channel.get("channel")
    if (mode not in ("selected", "captured", "temporary")
            or type(number) is not int or not 0 <= number <= 9999):
        raise ValueError("invalid channel state")
    return label(radio.name, Channel(mode, channel=number))


class Output:
    def __init__(self, path):
        self.path = path
        self.previous = object()

    def write(self, text):
        if text == self.previous:
            return
        if self.path is None:
            print("DEBUG:", text if text is not None else "<empty>", flush=True)
        else:
            self.replace(text)
        self.previous = text

    def replace(self, text):
        # Same directory for atomic rename, including on tmpfs. No fixed temp
        # filename in the shared directory and no following destination symlinks.
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as tmp:
            path = Path(tmp.name)
            try:
                if text is not None:
                    tmp.write((text + "\n").encode("utf-8"))
                tmp.flush()
                os.fchmod(tmp.fileno(), 0o644)
                os.replace(path, self.path)
            finally:
                path.unlink(missing_ok=True)


def run(port, radio_id, radio, output, live, once):
    delay = 1
    received = False
    try:
        while True:
            with closing(subscribe(port)) as stream:
                while True:
                    try:
                        item = next(stream)
                        text = render(item, radio_id, radio, live)
                    except (OSError, http.client.HTTPException, ValueError) as exc:
                        if once:
                            raise
                        LOG.warning("%s: %s, retrying in %ds", radio_id, exc, delay)
                        output.write(None)
                        break
                    # File failures must reach the service supervisor.
                    output.write(text)
                    received = True
                    if once:
                        return
                    delay = 1
            time.sleep(delay)
            delay = min(15, 2 * delay)
    finally:
        if received and not once and output.path is not None:
            output.write(None)


def destination(directory, name, publish):
    if not name.strip() or "/" in name or any(ord(c) < 32 for c in name):
        raise ConfigurationError("invalid radio label")
    if directory is None:
        return None
    if not directory.is_dir():
        raise ConfigurationError(f"output directory does not exist: {directory}")
    if not publish and any(p.is_dir() and p.samefile(directory) for p in (LIVE, Path("/dev/shm"))):
        raise ConfigurationError("use --publish for the live shared-memory directory")
    return directory / (name + ".log")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("radio")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--port", type=int, help="override the configured loopback port")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--debug", action="store_true", help="print changes only")
    target.add_argument("--outdir", type=Path, help="existing directory for a test file")
    target.add_argument("--publish", action="store_true", help="write live serial status to /run/shm")
    parser.add_argument("--once", action="store_true", help="process the initial snapshot then exit")
    args = parser.parse_args()
    if args.publish and args.once:
        parser.error("--once is for --debug or --outdir only")
    logging.basicConfig(format="%(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        radio = Radio.load(args.config, args.radio)
        port = args.port if args.port is not None else radio.port
        if port is None or not 1 <= port <= 65535:
            parser.error("configure port or supply --port")
        path = destination(LIVE if args.publish else args.outdir, radio.name, args.publish)
        run(port, args.radio, radio, Output(path), args.publish, args.once)
    except KeyboardInterrupt:
        return 0
    except (ConfigurationError, OSError, ValueError, TypeError, http.client.HTTPException) as exc:
        LOG.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
