import asyncio
import http.client
import json
import os
import select
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from taitd.monitor import Monitor
from taitd.reader import Radio

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config/radios.example.toml"


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.monitor = Monitor("radio3", Radio.load(CONFIG, "radio3"), history=3)

    async def test_resume_filter_and_heartbeat(self):
        m = self.monitor
        m.transition("connected")
        stream = m.events(filters=["channel.*"], heartbeat=0.01)
        self.assertIn("event: radio.snapshot", await anext(stream))
        last = m.snapshot()["id"]
        m.feed(b"p0205C9\r.p0921202023863\r")
        self.assertIn("event: channel.captured", await anext(stream))
        self.assertEqual(await anext(stream), ": heartbeat\n\n")
        resumed = m.events(last, ["receiver.busy"])
        self.assertIn("event: receiver.busy", await anext(resumed))

    async def test_gap_or_restart_resets(self):
        m = self.monitor
        m.transition("connected")
        old = m.snapshot()["id"]
        slow = m.events(old)
        m.feed(b"p0205C9\r")
        self.assertIn("receiver.busy", await anext(slow))
        m.feed(b"p0206C8\rp0205C9\r" * 4)
        self.assertIn("event: radio.reset", await anext(slow))
        for last_id in (old, "previous:2", "bad", f"{m.session}:9999"):
            self.assertIn("event: radio.reset", await anext(m.events(last_id)))
        self.assertEqual(len(m.history), 3)

    async def test_health_for_position_only_input(self):
        m = Monitor("radio1", Radio.load(CONFIG, "radio1"))
        m.transition("connected")
        m.feed(b"\x80\x00\xff\r")
        self.assertTrue(m.health()["connected"])
        self.assertIsNotNone(m.health()["last_byte_at"])
        self.assertIsNone(m.health()["last_progress_at"])
        self.assertIsNone(m.snapshot()["channel"])
        self.assertEqual(m.info()["capabilities"]["position"], "enabled")

    async def test_partial_data_cannot_cross_reconnect(self):
        m = self.monitor
        m.transition("connected")
        m.feed(b"p0205C9\rp092120")
        m.transition("disconnected")
        m.transition("connected")
        m.feed(b"2023863\r")
        self.assertIsNone(m.state.channel)
        self.assertIsNone(m.state.busy)


class ServerTests(unittest.TestCase):
    """Exercise real loopback HTTP including a streaming client and USB replacement."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]

    def start(self, radio, *args, config=CONFIG):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "taitd.server", radio, "--config", config,
             "--port", str(self.port), *args], cwd=ROOT,
            stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.stop)

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=7)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
            self.proc.stderr.close()

    def request(self, path, headers=None, method="GET", body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        streaming = False
        try:
            conn.request(method, "/api/v1/" + path, headers=headers or {}, body=body)
            response = conn.getresponse()
            if response.getheader("Content-Type", "").startswith("text/event-stream"):
                streaming = True
                self.addCleanup(conn.close)
                self.addCleanup(response.close)
                return response
            return response.status, json.loads(response.read())
        finally:
            if not streaming:
                conn.close()

    def wait_for(self, path, key, value):
        deadline = time.monotonic() + 9
        last = None
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                self.fail(self.proc.stderr.read())
            try:
                code, last = self.request(path)
                if last[key] == value:
                    return code, last
            except ConnectionRefusedError:
                pass
            time.sleep(0.03)
        self.fail(f"Waiting for {key}={value}, last reply {last}")

    def event(self, stream):
        lines = []
        while True:
            line = stream.readline()
            self.assertTrue(line)
            if line == b"\n":
                break
            lines.append(line.decode().strip())
        item = json.loads(lines[2].removeprefix("data: "))
        self.assertEqual(lines[:2], ["id: " + item["id"], "event: " + item["event"]])
        return item

    def test_offline_http(self):
        self.start("radio3", "--replay", ROOT / "tests/fixtures/high.txt")
        code, health = self.wait_for("health", "phase", "complete")
        self.assertEqual(code, 200)
        self.assertFalse(health["connected"])
        self.assertEqual(self.request("query/model", {"X-Tait-Radio": "radio3"}, "POST")[0], 409)
        self.assertEqual(self.request("control/hold", {"X-Tait-Radio": "radio3",
            "Content-Type": "application/json"}, "POST", "{}")[0], 409)
        self.assertEqual(self.request("info")[1]["model"], "TM8200")
        self.assertEqual(self.request("channel")[1]["channel"]["mode"], "invalid")
        self.assertEqual(self.request("events?types=bad")[0], 400)
        status, recent = self.request("events/recent?types=channel.*&limit=2")
        self.assertEqual(status, 200)
        self.assertEqual([e["event"] for e in recent], ["channel.temporary", "channel.invalid"])
        self.assertEqual(self.request("events/recent?limit=999")[0], 422)
        self.assertEqual(self.request("status", method="POST")[0], 405)
        stream = self.request("events?types=channel.*", {"Last-Event-ID": "0"})
        first = self.event(stream)
        self.assertEqual(first["event"], "channel.scanning")
        stream.close()
        resumed = self.request("events?types=channel.*", {"Last-Event-ID": first["id"]})
        self.assertEqual(self.event(resumed)["event"], "channel.captured")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux serial service")
    def test_passive_watch(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        config = self.directory / "watch.toml"
        config.write_text(f'[radio3]\nname="VHF Hi"\nmodel="TM8200"\n'
                          f'device="{os.ttyname(slave)}"\nport={self.port}\n')
        self.start("radio3", "--live", config=config)
        self.wait_for("health", "connected", True)
        with subprocess.Popen(
            [sys.executable, "-m", "taitd.ctl", "radio3", "watch", "--config", config],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=ROOT, text=True,
        ) as proc:
            try:
                for frame, expected in [
                    (b"", "channel unknown | RX unknown"),
                    (b".p0205C9\r", "channel unknown | RX busy"),
                    (b".p0921202023863\r", "captured | zone 2 | channel 238 | RX busy"),
                    (b".p0206C8\r", "captured | zone 2 | channel 238 | RX idle"),
                ]:
                    if frame:
                        os.write(master, frame)
                    self.assertTrue(select.select([proc.stdout], [], [], 3)[0])
                    self.assertEqual(proc.stdout.readline().strip(),
                                     "radio3 | serial | connected | " + expected)
                self.assertFalse(select.select([master], [], [], 0.1)[0])
            finally:
                proc.terminate()
                proc.communicate(timeout=5)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux serial service")
    def test_cli_channel_control(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        config = self.directory / "control.toml"
        config.write_text(f'[radio3]\nname="VHF Hi"\nmodel="TM8200"\n'
                          f'device="{os.ttyname(slave)}"\nport={self.port}\n'
                          'allow_queries=true\nallow_control=true\n')
        self.start("radio3", "--live", config=config)
        self.wait_for("health", "connected", True)
        headers = {"Content-Type": "application/json", "X-Tait-Radio": "radio2"}
        self.assertEqual(self.request("control/select", headers, "POST", '{"channel":652}')[0], 403)
        headers["X-Tait-Radio"] = "radio3"
        self.assertEqual(self.request("control/select", headers, "POST", '{"channel":true}')[0], 422)
        self.assertEqual(self.request("control/raw", headers, "POST", '{}')[0], 404)
        self.assertFalse(select.select([master], [], [], 0.1)[0])
        with subprocess.Popen(
            [sys.executable, "-m", "taitd.ctl", "radio3", "select", "652", "--zone", "2",
             "--config", config, "--trace"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=ROOT, text=True,
        ) as proc:
            try:
                for packet, response in [
                    (b"f03052A0\r", b".p0921002065364\r."),
                    (b"g0602065204\r", b".p0205C9\r."),
                    (b"f03052A0\r", b".p0921002065265\r."),
                ]:
                    self.assertTrue(select.select([master], [], [], 3)[0])
                    self.assertEqual(os.read(master, 256), packet)
                    os.write(master, response)
                out, err = proc.communicate(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        self.assertEqual(proc.returncode, 0, err)
        result = json.loads(out)
        self.assertEqual(result["before"]["channel"], 653)
        self.assertEqual(result["channel"]["channel"], 652)
        self.assertEqual(result["trace"][2], {"tx": "g0602065204\r"})
        status = self.request("status")[1]
        self.assertTrue(status["busy"])
        self.assertEqual(status["channel"], result["channel"])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux serial service")
    def test_rssi_watch_preserves_gps_and_carrier(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        config = self.directory / "rssi.toml"
        config.write_text(f'[radio1]\nname="6AR"\nmodel="TM8100"\ndevice="{os.ttyname(slave)}"\n'
                          f'port={self.port}\nallow_queries=true\ncapabilities={{position="enabled"}}\n')
        self.start("radio1", "--live", config=config)
        self.wait_for("health", "connected", True)
        gps = bytes.fromhex("80 00 12 81 82 83 93 1b 99 19 b1 68 21 40 95 00 73")
        cmd = [sys.executable, "-m", "taitd.ctl", "radio1", "rssi-watch", "--config", config,
               "--json", "--trace", "--interval", "250"]
        with subprocess.Popen(cmd + ["--count", "2"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, cwd=ROOT, text=True) as proc:
            try:
                for data in (b".p0205C9\r" + gps + b"\r", b".p0206C8\r"):
                    self.assertTrue(select.select([master], [], [], 3)[0])
                    self.assertEqual(os.read(master, 256), b"q0450645C\r")
                    os.write(master, data + b".j07064-784C5\r.")
                out, err = proc.communicate(timeout=6)
                self.assertEqual(proc.returncode, 0, err)
            finally:
                if proc.poll() is None:
                    proc.kill()
        samples = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([s["busy"] for s in samples], [True, False])
        self.assertEqual(samples[0]["rssi_db"], -78.4)
        self.assertEqual(samples[1]["trace"][-1]["rx"], "j07064-784C5")
        self.assertTrue(self.request("health")[1]["last_position_at"])
        self.assertFalse(select.select([master], [], [], 0.3)[0])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux serial service")
    def test_background_rssi_archives_reception(self):
        from contextlib import closing
        from taitd.panel import ActivityArchive

        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        config = self.directory / "rssi.toml"
        config.write_text(f'[radio1]\nname="6AR"\nmodel="TM8100"\ndevice="{os.ttyname(slave)}"\n'
                          f'port={self.port}\nallow_queries=true\nrssi_busy_ms=250\n')
        self.start("radio1", "--live", config=config)
        self.wait_for("health", "connected", True)
        self.assertFalse(select.select([master], [], [], 0.1)[0])
        os.write(master, b".p04210762\r.p0205C9\r")
        for _ in range(2):
            self.assertTrue(select.select([master], [], [], 2)[0])
            self.assertEqual(os.read(master, 128), b"q0450645C\r")
            os.write(master, b".j07064-784C5\r")
        self.wait_for("status", "rssi_dbm", -78.4)
        # Wait for the second sample to reach the stream before ending reception.
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if len(self.request("events/recent?types=signal.rssi")[1]) >= 2:
                break
            time.sleep(0.01)
        os.write(master, b".p0206C8\r")
        self.wait_for("status", "busy", False)
        deadline = time.monotonic() + 2
        reports = []
        while time.monotonic() < deadline:
            reports = self.request("events/recent?types=receiver.reception")[1]
            if reports:
                break
            time.sleep(0.02)
        self.assertEqual(len(reports), 1)
        path = self.directory / "archive.sqlite3"
        archive = ActivityArchive(path)
        with closing(archive.db):
            archive.record_reception(reports[0])
        archive = ActivityArchive(path)
        with closing(archive.db):
            row, = archive.recent_receptions(0, 4000000000)
        self.assertEqual((row["channel"], row["samples"], row["average_dbm"]), (7, 2, -78.4))

    def test_late_capture_report_tags_samples_at_reception_start(self):
        from dataclasses import replace

        monitor = Monitor("radio3", replace(
            Radio("VHF Hi", "TM8200", "/unused"),
            rssi_busy_ms=250))
        monitor.transition("connected")
        monitor.feed(b".p0205C9\r")
        monitor.reception.update(initial_dbm=-101.5, min_dbm=-101.5,
                                 peak_dbm=-101.5, sum_dbm=-101.5, samples=1)
        original = monitor.reception
        monitor.feed(b".p0206C8\r")
        monitor.feed(b".p0921202064462\r")
        self.assertIs(monitor.reception, original)
        self.assertEqual(monitor.reception["channel"], {"zone": 2, "channel": 644})
        self.assertEqual(monitor.reception["samples"], 1)
        self.assertEqual(monitor.recent()[-1]["event"], "channel.captured")
        monitor.feed(b".p0206C8\r")
        self.assertEqual(monitor.recent(["receiver.reception"]), [])
        record = monitor.reception
        monitor.finish_reception("idle")
        saved = monitor.recent(["receiver.reception"])[0]["reception"]
        self.assertEqual(saved["channel"], {"zone": 2, "channel": 644})
        self.assertEqual(record["sum_dbm"], -101.5)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux serial service")
    def test_cli_to_radio_with_interleaved_progress(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        config = self.directory / "interrogate.toml"
        config.write_text(f'[radio3]\nname="VHF Hi"\nmodel="TM8200"\n'
                          f'device="{os.ttyname(slave)}"\nport={self.port}\nallow_queries=true\n')
        self.start("radio3", "--live", config=config)
        self.wait_for("health", "connected", True)
        self.assertEqual(self.request("query/display", method="POST")[0], 403)
        self.assertEqual(self.request("control/select", {"Content-Type": "application/json",
            "X-Tait-Radio": "radio3"}, "POST", '{"channel":652}')[0], 403)
        self.assertEqual(self.request("query/raw", {"X-Tait-Radio": "radio3"}, "POST")[0], 404)
        self.assertIsNone(self.request("display")[1]["display"])
        self.assertFalse(select.select([master], [], [], 0.1)[0])
        stream = self.request("events?types=channel.*", {})
        self.event(stream)

        def query(name, command, reply):
            with subprocess.Popen(
                [sys.executable, "-m", "taitd.ctl", "radio3", name, "--config", config,
                 "--trace", "--json"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=ROOT, text=True,
            ) as proc:
                self.assertTrue(select.select([master], [], [], 3)[0])
                self.assertEqual(os.read(master, 256), command)
                os.write(master, reply)
                out, err = proc.communicate(timeout=6)
                self.assertEqual(proc.returncode, 0, err)
                return json.loads(out)

        model = query("model", b"q010FE\r", b".m0812103.03A3\r.")
        self.assertEqual(model["model"], "TM8200")
        display = query("display", b"q0270C6\r",
                        b".d0100B\r.p0205C9\r.d0E107803E005Menu85\r.p0921202023863\r.d02F0C4\r.")
        self.assertEqual(display["objects"][0]["text"], "Menu")
        self.assertEqual(self.event(stream)["channel"]["channel"], 238)
        self.assertEqual(self.request("display")[1]["display"]["objects"], display["objects"])
        self.assertEqual(self.request("queries")[1]["queries"]["display"], "confirmed")
        self.assertTrue(self.request("status")[1]["busy"])
        self.assertFalse(select.select([master], [], [], 0.1)[0])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux serial service")
    def test_daily_capture_and_health(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        config = self.directory / "daily.toml"
        config.write_text(f'[test]\nname="Test"\nmodel="TM8100"\ndevice="{os.ttyname(slave)}"\n'
                          'retention_days=3\n')
        old = self.directory / "ccdi-2004-12-15.bin"
        old.touch()
        self.start("test", "--live", "--capture-dir", self.directory, config=config)
        _, initial = self.wait_for("health", "connected", True)
        self.assertFalse(old.exists())
        self.assertEqual(self.request("query/model", {"X-Tait-Radio": "test"}, "POST")[0], 403)
        self.assertFalse(select.select([master], [], [], 0.1)[0])
        self.assertEqual(initial["capture"]["retention_days"], 3)
        self.assertIsNone(initial["capture"]["file"])
        data = b"\x00\xff\x81\r\np0205C9\r"
        os.write(master, data)
        self.wait_for("status", "busy", True)
        capture = self.request("health")[1]["capture"]
        self.assertEqual(capture["mode"], "daily")
        self.assertEqual(capture["bytes_written"], len(data))
        self.assertEqual(capture["bytes_dropped"], 0)
        self.assertEqual((self.directory / capture["file"]).read_bytes(), data)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux serial service")
    def test_unplug_and_reconnect(self):
        device = self.directory / "port"
        config = self.directory / "config.toml"
        config.write_text(f'[test]\nname="UHF"\nmodel="TM8100"\ndevice="{device}"\n')
        recording = self.directory / "test.bin"
        self.start("test", "--live", "--capture", recording, config=config)
        self.assertEqual(self.wait_for("health", "phase", "disconnected")[0], 503)

        def plug():
            master, slave = os.openpty()
            self.addCleanup(os.close, slave)
            device.symlink_to(os.ttyname(slave))
            self.wait_for("health", "connected", True)
            return master

        master = plug()
        stream = self.request("events", {})
        self.assertEqual(self.event(stream)["event"], "radio.snapshot")
        payload = b"\xff\x00\rp0205C9\r"
        os.write(master, payload)
        first = self.event(stream)
        self.assertTrue(first["busy"])
        self.assertIsNone(first["channel"])
        self.assertEqual(recording.read_bytes(), payload)
        device.unlink()
        os.close(master)
        self.assertEqual(self.event(stream)["event"], "radio.disconnected")
        self.assertIsNone(self.request("status")[1]["busy"])
        new = plug()
        self.addCleanup(os.close, new)
        os.write(new, b"p0206C8\r")
        self.wait_for("status", "busy", False)
        self.assertEqual(recording.read_bytes(), payload + b"p0206C8\r")
        self.assertEqual(recording.stat().st_mode & 0o077, 0)
