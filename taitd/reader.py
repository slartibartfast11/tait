"""Configuration and byte sources shared by replay and live monitoring."""

import glob
import os
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .ccdi import Model


@dataclass(frozen=True)
class Radio:
    name: str
    model: Model
    device: str
    baud: int = 19200
    port: int | None = None
    capabilities: dict[str, str] = field(default_factory=dict)
    allow_queries: bool = False
    retention_days: int = 14
    capture_timezone: str = "Australia/Perth"
    allow_control: bool = False
    rssi_idle_ms: int = 0
    rssi_busy_ms: int = 0
    scan_target: dict[str, int] | None = None
    mdc1200_port: int | None = None
    scan_targets: list[dict[str, int | str]] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path, radio_id: str):
        with path.open("rb") as stream:
            config = tomllib.load(stream)
        if not isinstance(config.get(radio_id), dict):
            raise ValueError(f"Missing radio section [{radio_id}] in {path}")
        radio = cls(**config[radio_id])
        if radio.mdc1200_port is not None and (
                type(radio.mdc1200_port) is not int or not 1 <= radio.mdc1200_port <= 65535):
            raise ValueError("Invalid MDC1200 UDP port")
        if type(radio.allow_queries) is not bool:
            raise ValueError("allow_queries must be true or false")
        if type(radio.allow_control) is not bool:
            raise ValueError("allow_control must be true or false")
        if radio.allow_control and not radio.allow_queries:
            raise ValueError("allow_control requires allow_queries for channel verification")
        for period in (radio.rssi_idle_ms, radio.rssi_busy_ms):
            if type(period) is not int or (period != 0 and not 250 <= period <= 60000):
                raise ValueError("RSSI intervals must be 0 or 250..60000 ms")
        scan = radio.scan_target
        if scan is not None:
            limits = {"selector": 9999}
            if radio.model == "TM8200":
                limits.update(zone=99, group=9999)
            if (not isinstance(scan, dict)
                    or scan.keys() != limits.keys()
                    or any(type(scan[k]) is not int or not 0 <= scan[k] <= limit
                           for k, limit in limits.items())):
                raise ValueError(f"Expected {radio.model} scan_target with {', '.join(limits)}")
        targets = radio.scan_targets
        if not isinstance(targets, list) or (targets and (radio.model != "TM8200" or scan is not None)):
            raise ValueError("scan_targets requires TM8200 and replaces scan_target")
        names, selectors = set(), set()
        for target in targets:
            if (not isinstance(target, dict) or target.keys() != {"name", "zone", "selector", "group"}
                    or not isinstance(target["name"], str) or not target["name"].strip()
                    or any(type(target[key]) is not int or not 0 <= target[key] <= limit
                           for key, limit in (("zone", 99), ("selector", 9999), ("group", 9999)))):
                raise ValueError("Expected scan target with name, zone, selector and group")
            selector = (target["zone"], target["selector"])
            if target["name"] in names or selector in selectors:
                raise ValueError("Scan targets must have unique names and zone/selector pairs")
            names.add(target["name"])
            selectors.add(selector)
        if radio.model not in ("TM8100", "TM8200"):
            raise ValueError(f"Unsupported model {radio.model!r}")
        if type(radio.baud) is not int or radio.baud <= 0:
            raise ValueError("Expected a positive integer baud rate")
        if not all(isinstance(s, str) and s.strip() for s in (radio.name, radio.device)):
            raise ValueError("Expected non-empty name and device")
        if radio.port is not None and (type(radio.port) is not int or not 1 <= radio.port <= 65535):
            raise ValueError("Invalid HTTP port")
        if not isinstance(radio.capabilities, dict) or any(
            key not in ("receiver_activity", "channel_reporting", "display", "position", "cctm")
            or value not in ("enabled", "disabled", "unsupported", "unknown")
            for key, value in radio.capabilities.items()
        ):
            raise ValueError("Invalid radio capabilities")
        if type(radio.retention_days) is not int or not 1 <= radio.retention_days <= 36500:
            raise ValueError("retention_days must be a positive integer up to 36500")
        try:
            ZoneInfo(radio.capture_timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown capture timezone: {radio.capture_timezone}") from exc
        return radio

    def resolve(self) -> str:
        paths = glob.glob(self.device)
        if len(paths) != 1 or not Path(paths[0]).is_char_device():
            raise ValueError(f"Expected exactly one character device for {self.device!r}")
        return os.path.realpath(paths[0])


def serial_chunks(radio: Radio) -> Iterator[bytes]:
    try:
        import serial
    except ImportError as exc:
        raise RuntimeError("Install pyserial for live capture") from exc
    with serial.Serial(radio.resolve(), radio.baud, timeout=0.2, exclusive=True) as port:
        while True:
            chunk = port.read(min(port.in_waiting or 1, 4096))
            if chunk:
                yield chunk


def capture(chunks: Iterator[bytes], path: Path) -> Iterator[bytes]:
    """Create a private recording. Never truncate or append to an existing log."""
    with open_capture(path) as output:
        for chunk in chunks:
            output.write(chunk)
            output.flush()
            yield chunk


def replay(stream: BinaryIO) -> Iterator[bytes]:
    return iter(lambda: stream.read(4096), b"")


def open_capture(path: Path) -> BinaryIO:
    def private_open(name, flags):
        return os.open(name, flags, 0o600)

    return open(path, "xb", opener=private_open)
