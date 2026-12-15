import subprocess
import shlex
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

from taitd.reader import Radio
from taitd.recording import DailyCapture

ROOT = Path(__file__).resolve().parents[1]


class DailyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.capture = DailyCapture(self.root, 2, "Australia/Perth")
        self.addCleanup(self.capture.close)

    def test_perth_midnight_and_restart(self):
        first = self.root / "ccdi-2026-12-15.bin"
        second = self.root / "ccdi-2026-12-16.bin"
        with patch("taitd.recording.datetime") as clock:
            for hour, chunk in ((15, b"\x80\r\xff"), (16, b"\n\x00")):
                clock.now.return_value = datetime(2026, 12, 15, hour, tzinfo=timezone.utc).astimezone(self.capture.zone)
                self.capture.write(chunk)
            clock.now.assert_called_with(self.capture.zone)
            self.capture.close()
            restarted = DailyCapture(self.root, 2, "Australia/Perth")
            self.addCleanup(restarted.close)
            restarted.write(b"tail")
        self.assertEqual(first.read_bytes(), b"\x80\r\xff")
        self.assertEqual(second.read_bytes(), b"\n\x00tail")
        self.assertEqual(second.stat().st_mode & 0o077, 0)

    def test_retention_without_traffic(self):
        names = ["ccdi-2026-12-13.bin", "ccdi-2026-12-14.bin", "ccdi-2026-12-31.bin",
                 "ccdi-2025-02-30.bin", "other.bin", "ccdi-2021-01-01.bin.bak"]
        for name in names:
            (self.root / name).touch()
        (self.root / "ccdi-2026-12-01.bin").symlink_to(self.root / "other.bin")
        (self.root / "ccdi-2026-12-02.bin").mkdir()
        with patch.object(self.capture, "today", return_value=date(2026, 12, 15)):
            self.capture.maintain()
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                         sorted(names[1:] + ["ccdi-2026-12-01.bin", "ccdi-2026-12-02.bin"]))

    def test_refuses_link(self):
        dest = self.root / "other"
        dest.touch(mode=0o600)
        (self.root / f"ccdi-{self.capture.today()}.bin").symlink_to(dest)
        with self.assertLogs("uvicorn.error", level="ERROR"):
            self.capture.write(b"data")
        self.assertEqual(dest.read_bytes(), b"")
        self.assertEqual(self.capture.health()["bytes_dropped"], 4)

    def test_write_failure_and_recovery(self):
        with patch("taitd.recording.monotonic", return_value=10):
            with patch("taitd.recording.os.write", side_effect=OSError("disk full")):
                with self.assertLogs("uvicorn.error", level="ERROR"):
                    self.capture.write(b"123")
            self.capture.write(b"45")
        self.assertIn("disk full", self.capture.health()["error"])
        with patch("taitd.recording.monotonic", return_value=41):
            self.capture.write(b"ok")
        self.assertEqual(self.capture.dropped, 5)
        self.assertEqual(self.capture.written, 2)
        self.assertIsNone(self.capture.error)
        self.assertEqual((self.root / self.capture.health()["file"]).read_bytes(), b"ok")

    def test_options(self):
        config = self.root / "radio.toml"
        for option in ["retention_days = 0", "retention_days = true", 'capture_timezone = "Bogus"']:
            config.write_text('[r]\nname="Test"\nmodel="TM8100"\ndevice="/dev/null"\n' + option)
            with self.assertRaises(ValueError):
                Radio.load(config, "r")

    def test_uploader_preserves_existing_labels(self):
        unit = (ROOT / "systemd/tait-uploader.service").read_text()
        pre = next(line for line in unit.splitlines() if line.startswith("ExecStartPre="))
        command = shlex.split(pre.split("=", 1)[1].replace("$$", "$").replace("/run/shm", str(self.root)))
        label = self.root / "VHF Hi.log"
        label.write_text("VHF Hi- Ch: 238\n")
        for _ in range(2):
            subprocess.run(command, check=True)
        self.assertEqual(label.read_text(), "VHF Hi- Ch: 238\n")
        for name in ["6AR", "VHF Mid", "UHF"]:
            self.assertEqual((self.root / (name + ".log")).read_bytes(), b"")

    def test_legacy_launcher_skips_managed_uploader(self):
        script = (ROOT / "taitgrab").read_text().replace('mkdir -p "${PID_DIR}"', ':')
        script = script.split('main "$@"')[0]
        script += """
systemctl() { [[ $3 == tait-uploader.service ]]; }
stop_pidfile() { echo "stop $2"; }
stop_all
start_update_vps
"""
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
        self.assertNotIn("stop update-vps", result.stdout)
        self.assertIn("Skipping update-vps: managed by systemd", result.stdout)

    def test_legacy_launcher_skips_managed_slots(self):
        # Stub out all external actions, including the original PID handling.
        script = (ROOT / "taitgrab").read_text().replace('mkdir -p "${PID_DIR}"', ':')
        script = script.split('main "$@"')[0]
        script += """
require_file() { :; }
stop_pidfile() { echo "stop $2"; }
systemctl() {
    [[ $1 == is-enabled && $3 == tait@radio3.service ]] ||
    [[ $1 == is-active && $3 == tait@radio2.service ]]
}
resolve_device_glob() { echo /dev/null; }
start_update_vps() { echo uploader; }
OUT_DIR="$1"
PID_DIR="$1"
PYTHON_BIN=/bin/true
main
"""
        for name in ["VHF Mid", "VHF Hi"]:
            (self.root / (name + ".log")).write_text("keep")
        result = subprocess.run(["bash", "-c", script, "test", self.root], capture_output=True,
                                text=True, check=True)
        for name in ["VHF Mid", "VHF Hi"]:
            self.assertEqual((self.root / (name + ".log")).read_text(), "keep")
        self.assertIn("stop radio1", result.stdout)
        self.assertIn("stop radio4", result.stdout)
        self.assertNotIn("stop radio3", result.stdout)
        self.assertNotIn("stop radio2", result.stdout)
        self.assertIn("uploader", result.stdout)
