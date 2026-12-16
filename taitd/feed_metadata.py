"""Publish a consolidated stereo feed title to a local file, never to a network destination."""
import argparse
import http.client
import logging
import queue
import re
import signal
import threading
import time
import tomllib
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .channelmap import DEFAULT, ReloadingMap
from .metadata import LIVE, Output, destination, subscribe

LOG = logging.getLogger(__name__)
ID = re.compile(r"[A-Za-z0-9_-]+")
ACQUISITION_GRACE = 0.5


def ascii_title(text):
    """Printable 7-bit metadata, preserving common punctuation and accents."""
    text = text.translate(str.maketrans({
        "\u00b7": "-", "\u2013": "-", "\u2014": "-", "\u2212": "-",
        "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
        "\u2026": "...", "\u2248": "~", "\u00df": "ss",
    }))
    text = unicodedata.normalize("NFKD", text)
    text = "".join(" " if c.isspace() else c for c in text
                   if not unicodedata.combining(c))
    text = "".join(c if 32 <= ord(c) <= 126 else " " for c in text)
    return " ".join(text.split()) or "Radio feed"


@dataclass
class Receiver:
    model: str
    port: int
    name: str
    carrier_only: bool


def configuration(radios_path, feed_path):
    with radios_path.open("rb") as stream:
        radios = tomllib.load(stream)
    with feed_path.open("rb") as stream:
        cfg = tomllib.load(stream)
    name = cfg["name"]
    groups = {side: cfg[side] for side in ("left", "right")}
    if not isinstance(name, str) or not name.strip() or len(name) > 64 or "/" in name or any(ord(c) < 32 for c in name):
        raise ValueError("invalid feed name")
    if any(not isinstance(g, list) or not g or any(
            not isinstance(k, str) or not ID.fullmatch(k) for k in g)
            for g in groups.values()):
        raise ValueError("left and right must be lists of configured radio IDs")
    keys = groups["left"] + groups["right"]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate radio in feed")
    receivers = {}
    for key in keys:
        r = radios[key]
        port = r["port"]
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("invalid receiver port")
        receivers[key] = Receiver(r["model"], port, r["name"],
                                  r.get("capabilities", {}).get("channel_reporting") != "enabled")
    if len({r.port for r in receivers.values()}) != len(receivers):
        raise ValueError("duplicate receiver port")
    return name, groups, receivers


class FeedState:
    def __init__(self, name, groups, radios):
        self.name, self.groups, self.radios = name, groups, radios
        self.items, self.busy_since, self.last_busy = {}, {}, {}
        self.acquired_at = {}

    def update(self, key, item, now):
        r = self.radios[key]
        if (not item or item.get("radio") != key or item.get("model") != r.model
                or item.get("source") != "serial" or item.get("connected") is not True):
            self.items.pop(key, None)
            self.busy_since.pop(key, None)
            self.last_busy.pop(key, None)
            self.acquired_at.pop(key, None)
            return
        previous = self.items.get(key)
        if previous and str(previous.get("id", "")).split(":")[0] != str(item.get("id", "")).split(":")[0]:
            previous = None
            self.busy_since.pop(key, None)
            self.last_busy.pop(key, None)
            self.acquired_at.pop(key, None)
        self.items[key] = item
        if item.get("busy") is True:
            if not previous or previous.get("busy") is not True:
                self.acquired_at[key] = now
                # A reconnect snapshot does not reveal when its reception began.
                self.busy_since[key] = (datetime.fromisoformat(item["timestamp"]).timestamp()
                                        if item.get("event") == "receiver.busy" else None)
            self.last_busy[key] = now
        else:
            self.busy_since.pop(key, None)
            if previous and previous.get("busy") is True:
                self.last_busy[key] = now

    def native(self, key):
        item = self.items.get(key, {})
        c = item.get("channel") or {}
        if c.get("mode") == "captured" or (c.get("mode") in ("selected", "temporary") and
                                           item.get("busy") is True):
            if type(c.get("channel")) is int:
                return c["channel"], c.get("zone")
        return None

    def inferred(self, key, group, mapping):
        item = self.items.get(key, {})
        start = self.busy_since.get(key)
        if item.get("busy") is not True or start is None:
            return None
        candidates = []
        for source in group:
            if source == key or self.items.get(source, {}).get("busy") is not True:
                continue
            native = self.native(source)
            other_start = self.busy_since.get(source)
            if native is None or other_start is None or abs(start - other_start) > 1.0:
                continue
            entries = mapping.linked(key, source, *native)
            src = mapping.lookup(source, *native)
            if len(entries) == 1 and (src is None or src.official == entries[0].official):
                candidates.append(entries[0])
        return candidates[0] if len(candidates) == 1 else None

    def title(self, mapping, now):
        sides = []
        for side, prefix in (("left", "L"), ("right", "R")):
            labels = {}
            for key in self.groups[side]:
                item = self.items.get(key)
                if not item:
                    continue
                native = self.native(key)
                entry = mapping.lookup(key, *native) if native else self.inferred(key, self.groups[side], mapping)
                if entry:
                    labels[("official", entry.official)] = entry.official + " " + entry.brief
                elif native:
                    labels[(key, native)] = self.radios[key].name + " Ch " + str(native[0])
                elif item.get("busy") is True or (self.radios[key].carrier_only and
                        now - self.last_busy.get(key, float("-inf")) <= 2):
                    # Allow a native capture or linked observation to arrive before
                    # publishing the generic label. Repeated busy snapshots do not
                    # restart the monotonic acquisition clock.
                    if now - self.acquired_at.get(key, now) >= ACQUISITION_GRACE:
                        labels[(key, "unknown")] = self.radios[key].name
            if labels:
                sides.append(prefix + ": " + " + ".join(labels.values()))
        if sides:
            return ascii_title(" | ".join(sides))
        return ascii_title(self.name + (" - Scanning" if self.items else " - Receivers unavailable"))


def listen(key, radio, events, stop):
    delay = 1
    while not stop.is_set():
        try:
            for item in subscribe(radio.port, include_receiver=True):
                if stop.is_set():
                    return
                if (item.get("radio") != key or item.get("model") != radio.model or
                        item.get("source") != "serial"):
                    raise ValueError("unexpected receiver identity or replay")
                events.put((key, item))
                delay = 1
        except (OSError, ValueError, http.client.HTTPException) as exc:
            LOG.warning("%s: %s", key, exc)
        events.put((key, None))
        stop.wait(delay)
        delay = min(15, delay * 2)


def run(state, mapping, output):
    stop = threading.Event()
    events = queue.Queue()
    for key, radio in state.radios.items():
        threading.Thread(target=listen, args=(key, radio, events, stop), daemon=True).start()
    try:
        while True:
            try:
                key, item = events.get(timeout=.1)
                state.update(key, item, time.monotonic())
                # Coalesce immediately queued state changes from the two streams.
                for _ in range(100):
                    try:
                        key, item = events.get_nowait()
                    except queue.Empty:
                        break
                    state.update(key, item, time.monotonic())
            except queue.Empty:
                pass
            output.write(state.title(mapping.get(), time.monotonic()))
    finally:
        stop.set()
        output.write(ascii_title(state.name + " - Receivers unavailable"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("/etc/tait/radios.toml"))
    parser.add_argument("--feed", type=Path, required=True)
    parser.add_argument("--channel-map", type=Path, default=DEFAULT)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--debug", action="store_true")
    target.add_argument("--outdir", type=Path)
    target.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        name, groups, radios = configuration(args.config, args.feed)
        path = destination(LIVE if args.publish else args.outdir, name, args.publish)
        run(FeedState(name, groups, radios), ReloadingMap(args.channel_map), Output(path))
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, TypeError, KeyError) as exc:
        LOG.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
