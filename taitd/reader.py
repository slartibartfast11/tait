"""Configuration and byte sources shared by replay and live monitoring."""

import glob
import os
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from .ccdi import Model


@dataclass(frozen=True)
class Radio:
    name: str
    model: Model
    device: str
    baud: int = 19200

    @classmethod
    def load(cls, path: Path, radio_id: str):
        with path.open("rb") as stream:
            config = tomllib.load(stream)
        if not isinstance(config.get(radio_id), dict):
            raise ValueError(f"Missing radio section [{radio_id}] in {path}")
        radio = cls(**config[radio_id])
        if radio.model not in ("TM8100", "TM8200"):
            raise ValueError(f"Unsupported model {radio.model!r}")
        if type(radio.baud) is not int or radio.baud <= 0:
            raise ValueError("Expected a positive integer baud rate")
        if not all(isinstance(s, str) and s.strip() for s in (radio.name, radio.device)):
            raise ValueError("Expected non-empty name and device")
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
    def private_open(name, flags):
        return os.open(name, flags, 0o600)

    with open(path, "xb", opener=private_open) as output:
        for chunk in chunks:
            output.write(chunk)
            output.flush()
            yield chunk


def replay(stream: BinaryIO) -> Iterator[bytes]:
    return iter(lambda: stream.read(4096), b"")
