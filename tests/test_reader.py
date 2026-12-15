import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path

from taitd.ccdi import Channel, ProgressReader, RadioState, decode_channel
from taitd.reader import Radio, capture

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config/radios.example.toml"
FIXTURES = ROOT / "tests/fixtures"


def run_cli(radio, filename, *options):
    return subprocess.check_output(
        [sys.executable, "-m", "taitd", radio, "--config", CONFIG,
         "--replay", FIXTURES / filename, *options], cwd=ROOT, text=True
    ).splitlines()


class DecoderTests(unittest.TestCase):
    def test_every_split_and_binary_noise(self):
        raw = b"\x80\xff\x00.p052122331\r\np0205C9.p0206C8\r.p04211167"
        for offset in range(len(raw) + 1):
            reader = ProgressReader()
            items = [*reader.feed(raw[:offset]), *reader.feed(raw[offset:]), *reader.finish()]
            self.assertEqual(items, ["21223", "05", "06", "2111"])

    def test_bad_checksum_and_wrong_length(self):
        reader = ProgressReader()
        # Second frame has a valid checksum but claims three bytes for two.
        self.assertEqual(list(reader.feed(b"p0205FF\rp0305C8\rp0205c9\n")), ["05"])
        self.assertEqual(reader.rejected, 2)

    def test_oversize_record_recovers(self):
        reader = ProgressReader()
        self.assertEqual(list(reader.feed(b"x" * 5000 + b".p0205C9\rp0206C8\r")), ["06"])
        self.assertEqual(reader.rejected, 1)

    def test_model_and_zone(self):
        self.assertEqual(decode_channel("TM8200", "211020012"), Channel("scanning", 2, group=12))
        self.assertEqual(decode_channel("TM8200", "210011234"), Channel("selected", 1, 1234))
        self.assertEqual(decode_channel("TM8100", "21223"), Channel("captured", channel=23))
        self.assertIsNone(decode_channel("TM8100", "210011234"))
        self.assertIsNone(decode_channel("TM8200", "21223"))

    def test_short_tm8100_markers(self):
        self.assertEqual(decode_channel("TM8100", "2111"), Channel("scanning"))
        self.assertEqual(decode_channel("TM8100", "2101"), Channel("selected", channel=1))
        self.assertEqual(decode_channel("TM8100", "2110"), Channel("scanning"))
        self.assertIsNone(decode_channel("TM8100", "2121"))
        self.assertIsNone(decode_channel("TM8200", "2109"))

    def test_device_resolution(self):
        with tempfile.TemporaryDirectory() as temp:
            radio = Radio("Test", "TM8100", temp + "/tty*")
            with self.assertRaises(ValueError):
                radio.resolve()
            (Path(temp) / "tty1").symlink_to("/dev/null")
            self.assertEqual(radio.resolve(), "/dev/null")
            (Path(temp) / "tty2").symlink_to("/dev/null")
            with self.assertRaises(ValueError):
                radio.resolve()

    def test_state_retained_on_unknown_and_duplicate(self):
        state = RadioState("TM8100")
        self.assertIsNone(state.busy)
        self.assertEqual(state.update("21223"), "channel.captured")
        self.assertEqual(state.update("05"), "receiver.busy")
        for message in ["05", "21423", "21", "2A", "21223"]:
            self.assertIsNone(state.update(message))
        self.assertEqual(state.channel.channel, 23)
        self.assertTrue(state.busy)
        self.assertEqual(state.update("06"), "receiver.idle")

    def test_fleet(self):
        for i in range(1, 5):
            radio = Radio.load(CONFIG, f"radio{i}")
            self.assertEqual(radio.model, "TM8200" if i == 3 else "TM8100")
            self.assertEqual(radio.baud, 19200)
            self.assertTrue(radio.device.endswith(f"?410{i-1}"))

    def test_replay_preserves_mode_change(self):
        data = [json.loads(line) for line in run_cli("radio3", "high.txt")]
        self.assertEqual([event["event"] for event in data], [
            "channel.scanning", "channel.captured", "channel.selected",
            "channel.selected", "channel.temporary", "channel.invalid"])
        self.assertEqual(data[1]["channel"]["channel"], 238)
        self.assertEqual(data[2]["channel"]["channel"], 238)

    def test_uhf_carrier_only(self):
        events = [json.loads(line) for line in run_cli("radio4", "uhf.txt")]
        self.assertEqual(
            [(e["event"], e["busy"], e["channel"]) for e in events],
            [("receiver.busy", True, None), ("receiver.idle", False, None)] * 2,
        )
        self.assertEqual(run_cli("radio4", "uhf.txt", "--metadata"), [])

    def test_synthetic_mid_scan(self):
        # Exercise both possible orderings without assuming a firmware timing rule.
        events = [json.loads(line) for line in run_cli("radio2", "mid-scan.txt")]
        self.assertEqual(
            [(e["event"], e["channel"]["channel"], e["busy"]) for e in events],
            [
                ("channel.scanning", None, None),
                ("receiver.busy", None, True),
                ("channel.captured", 23, True),
                ("receiver.idle", 23, False),
                ("receiver.busy", 23, True),
                ("receiver.idle", 23, False),
                ("channel.scanning", None, False),
                ("channel.captured", 24, False),
                ("receiver.busy", 24, True),
                ("receiver.idle", 24, False),
                ("channel.scanning", None, False),
            ],
        )
        self.assertEqual(run_cli("radio2", "mid-scan.txt", "--metadata"), [
            "VHF Mid- (scanning)", "VHF Mid- Ch: 23", "VHF Mid- (scanning)",
            "VHF Mid- Ch: 24", "VHF Mid- (scanning)",
        ])

    def test_mid_labels(self):
        self.assertEqual(run_cli("radio2", "mid.txt", "--metadata"), [
            "VHF Mid- (scanning)", "VHF Mid- Ch: 23", "VHF Mid- Ch: 24", "VHF Mid- (invalid)"])

    @unittest.skipUnless(shutil.which("php"), "requires PHP CLI")
    def test_legacy_parity(self):
        for radio_id, filename in [
            ("radio2", "mid.txt"), ("radio2", "mid-scan.txt"),
            ("radio3", "high.txt"), ("radio4", "uhf.txt"),
        ]:
            with self.subTest(radio=radio_id):
                name = Radio.load(CONFIG, radio_id).name
                lines = subprocess.check_output(
                    ["php", ROOT / "cddi_channel.php", name, "--debug"],
                    input=(FIXTURES / filename).read_bytes()
                ).decode().splitlines()
                self.assertEqual(run_cli(radio_id, filename, "--metadata"),
                                 [line.removeprefix("DEBUG: ") for line in lines])

    def test_capture_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "radio.bin"
            path.write_bytes(b"keep")
            with self.assertRaises(FileExistsError):
                list(capture(iter([b"other"]), path))
            self.assertEqual(path.read_bytes(), b"keep")

    @unittest.skipUnless(sys.platform.startswith("linux") and find_spec("serial"),
                         "requires Linux and pyserial")
    def test_live_serial(self):
        import serial
        import time

        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        with tempfile.TemporaryDirectory() as temp:
            device = os.ttyname(slave)
            config = Path(temp) / "test.toml"
            config.write_text(f'[test]\nname="Test"\nmodel="TM8200"\ndevice="{device}"\n')
            dest = Path(temp) / "test.bin"
            with subprocess.Popen(
                [sys.executable, "-m", "taitd", "test", "--config", config,
                 "--live", "--capture", dest], cwd=ROOT, stdout=subprocess.PIPE
            ) as proc:
                try:
                    import termios
                    deadline = time.monotonic() + 5
                    while termios.tcgetattr(slave)[3] & termios.ICANON:
                        self.assertIsNone(proc.poll())
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.01)
                    with self.assertRaises(serial.SerialException):
                        serial.Serial(device, exclusive=True)
                    raw = b"\x00\xff\x80\r\n.p0921202023863\r"
                    os.write(master, raw)
                    self.assertTrue(select.select([proc.stdout], [], [], 3)[0])
                    self.assertEqual(json.loads(proc.stdout.readline())["event"], "channel.captured")
                    self.assertEqual(dest.read_bytes(), raw)
                    self.assertEqual(dest.stat().st_mode & 0o077, 0)
                    self.assertFalse(select.select([master], [], [], 0.1)[0])
                finally:
                    proc.terminate()
