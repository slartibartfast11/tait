#!/usr/bin/env python3
# This file is 7-bit clean ASCII only.
#
# grabserial3.py
#
# Byte-faithful serial logger with optional tee to stdout.
#
# Typical use for Tait CCDI + SDM/FFSK:
#   - Write a timestamped log file for later analysis
#   - Simultaneously stream the same records to stdout for a downstream decoder
#
# Example:
#   python grabserial3.py -d /dev/ttyUSB0 -b 19200 -T --split lf --crtonewline --tee-stdout -o /tmp/radio2.log | php cddi_channel.php "VHF Mid"

import argparse
import sys
import time
from datetime import datetime

try:
    import serial
except ImportError:
    serial = None


def now_stamp():
    return datetime.now().strftime("%H:%M:%S.%f")


def open_serial(port, baud, timeout_s):
    if serial is None:
        raise RuntimeError("pyserial is not installed. Install with: pip install pyserial")

    return serial.Serial(
        port=port,
        baudrate=baud,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        timeout=timeout_s,
        write_timeout=timeout_s,
    )


def write_record(sinks, stamp, delta_s, payload_bytes):
    prefix = "[%s %.6f] " % (stamp, delta_s)
    prefix_b = prefix.encode("ascii", errors="strict")

    for sink in sinks:
        sink.write(prefix_b)
        sink.write(payload_bytes)
        sink.write(b"\n")
        sink.flush()


def main():
    parser = argparse.ArgumentParser(
        description="Timestamped byte-faithful serial logger for Tait CCDI + SDM/FFSK payloads."
    )
    parser.add_argument("-d", "--device", required=True, help="Serial device (e.g. /dev/ttyUSB0 or COM3)")
    parser.add_argument("-b", "--baud", type=int, default=19200, help="Baud rate (default: 19200)")
    parser.add_argument("-T", "--timestamps", action="store_true", help="Prefix each record with [time delta]")
    parser.add_argument("--split", choices=["lf", "cr", "crlf"], default="lf",
                        help="Record delimiter used for splitting (default: lf)")
    parser.add_argument("--crtonewline", action="store_true",
                        help="Treat CR as a delimiter too (legacy compatibility; may not suit pure binary)")
    parser.add_argument("-o", "--output", default="-",
                        help="Output path for log (default: '-' for stdout only)")
    parser.add_argument("--tee-stdout", action="store_true",
                        help="Also write the same records to stdout (useful for piping to a decoder)")
    parser.add_argument("--timeout", type=float, default=0.2, help="Serial read timeout seconds (default: 0.2)")
    args = parser.parse_args()

    if not args.timestamps:
        args.timestamps = True

    ser = open_serial(args.device, args.baud, args.timeout)

    if args.split == "lf":
        delims = {0x0A}
    elif args.split == "cr":
        delims = {0x0D}
    else:
        delims = {0x0D, 0x0A}

    if args.crtonewline:
        delims.add(0x0D)

    sinks = []

    out_file = None
    if args.output == "-":
        sinks.append(sys.stdout.buffer)
    else:
        out_file = open(args.output, "ab", buffering=0)
        sinks.append(out_file)
        if args.tee_stdout:
            sinks.append(sys.stdout.buffer)

    start_monotonic = time.monotonic()
    buffer_bytes = bytearray()

    try:
        while True:
            chunk = ser.read(256)
            if not chunk:
                continue

            for b in chunk:
                if b in delims:
                    stamp = now_stamp()
                    delta_s = time.monotonic() - start_monotonic
                    write_record(sinks, stamp, delta_s, bytes(buffer_bytes))
                    buffer_bytes.clear()
                else:
                    buffer_bytes.append(b)
    except KeyboardInterrupt:
        return 0
    finally:
        try:
            ser.close()
        except Exception:
            pass

        if out_file is not None:
            try:
                out_file.close()
            except Exception:
                pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
