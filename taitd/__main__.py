"""Run one passive reader, or replay an existing recording offline."""

import argparse
import json
import sys
from collections.abc import Iterator
from contextlib import ExitStack, closing
from dataclasses import asdict
from pathlib import Path

from .ccdi import Channel, ProgressReader, RadioState
from .reader import Radio, capture, replay, serial_chunks


def label(name: str, channel: Channel) -> str:
    if channel.channel is None:
        return f"{name}- ({channel.mode})"
    return f"{name}- Ch: {channel.channel}"


def reports(chunks: Iterator[bytes], eof: bool, reader: ProgressReader) -> Iterator[str]:
    for chunk in chunks:
        yield from reader.feed(chunk)
    if eof:
        yield from reader.finish()


def output(radio_id: str, radio: Radio, messages: Iterator[str], metadata: bool):
    state = RadioState(radio.model)
    previous = None
    for message in messages:
        event = state.update(message)
        if not event:
            continue
        if metadata:
            if event.startswith("channel.") and state.channel:
                text = label(radio.name, state.channel)
                if text != previous:
                    yield text
                    previous = text
        else:
            yield json.dumps({"radio": radio_id, "event": event, **asdict(state)})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("radio", help="TOML section name")
    parser.add_argument("--config", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--replay", type=Path, help="binary capture or grabserial3.py log")
    source.add_argument("--live", action="store_true", help="open the configured serial device")
    parser.add_argument("--capture", type=Path, help="new file for exact serial bytes")
    parser.add_argument("--metadata", action="store_true", help="print changed legacy labels only")
    args = parser.parse_args()
    if args.capture and not args.live:
        parser.error("--capture requires --live")

    reader = ProgressReader()
    try:
        radio = Radio.load(args.config, args.radio)
        with ExitStack() as stack:
            if args.live:
                chunks = stack.enter_context(closing(serial_chunks(radio)))
                if args.capture:
                    chunks = stack.enter_context(closing(capture(chunks, args.capture)))
            else:
                chunks = replay(stack.enter_context(args.replay.open("rb")))
            messages = reports(chunks, not args.live, reader)
            for line in output(args.radio, radio, messages, args.metadata):
                print(line, flush=True)
    except KeyboardInterrupt:
        return 130
    except (ValueError, TypeError, OSError, RuntimeError) as exc:
        print(f"taitd: {exc}", file=sys.stderr)
        return 1
    finally:
        if reader.rejected:
            print(f"Rejected {reader.rejected} malformed frames or records", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
