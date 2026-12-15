#!/usr/bin/env python3
# 7-bit clean ASCII only.

import argparse
import sys
import time

try:
    import serial
except ImportError:
    serial = None


def open_serial(port, baud, timeout_s):
    if serial is None:
        raise RuntimeError("pyserial is not installed. Install with: pip install pyserial")

    ser = serial.Serial(
        port=port,
        baudrate=baud,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        timeout=timeout_s,
        write_timeout=timeout_s,
    )
    return ser


def send_ascii_command(ser, command, eol):
    payload = command + eol
    ser.write(payload.encode("ascii", errors="strict"))
    ser.flush()


def read_lines_forever(ser):
    # Reads and prints whatever comes back. CCDI prompt/output often arrives as line-ish chunks.
    while True:
        line = ser.readline()
        if not line:
            continue
        # Preserve raw-ish ASCII; replace undecodable bytes conservatively.
        try:
            text = line.decode("ascii", errors="replace").rstrip("\r\n")
        except Exception:
            text = repr(line)
        print(text)
        sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser(description="Send a Tait TM8000 CCDI ASCII command and print replies.")
    parser.add_argument("--port", required=True, help="Serial port (e.g. /dev/ttyUSB0 or COM3)")
    parser.add_argument("--baud", type=int, default=9600, help="Baud rate (default: 9600)")
    parser.add_argument("--timeout", type=float, default=0.5, help="Serial read timeout seconds (default: 0.5)")
    parser.add_argument("--eol", default="\\r", help="Line ending: \\r or \\n or \\r\\n (default: \\r)")
    parser.add_argument("--command", default="f03051A1", help="CCDI command to send (default: f03051A1)")
    parser.add_argument("--no-read", action="store_true", help="Send command then exit (do not read replies)")
    args = parser.parse_args()

    if args.eol == "\\r":
        eol = "\r"
    elif args.eol == "\\n":
        eol = "\n"
    elif args.eol == "\\r\\n":
        eol = "\r\n"
    else:
        # Allow literal strings too.
        eol = args.eol

    ser = open_serial(args.port, args.baud, args.timeout)
    try:
        # A short settle can help if the USB-serial adapter toggles DTR/RTS and the radio reacts.
        time.sleep(0.1)
        send_ascii_command(ser, args.command, eol)
        if args.no_read:
            return 0
        read_lines_forever(ser)
    finally:
        try:
            ser.close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
