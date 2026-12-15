import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.request import urlopen

from taitd.metadata import ConfigurationError, Output, destination, render, snapshots
from taitd.monitor import Monitor
from taitd.reader import Radio

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config/radios.example.toml"


class MetadataTests(unittest.TestCase):
    def setUp(self):
        self.radio = Radio.load(CONFIG, "radio3")

    def test_comments_and_multiple_sse_records(self):
        data = b': heartbeat\r\n\r\nid: 5\r\ndata: {"a":\r\ndata: 1}\r\n\r\ndata: {"b":2}\n\n'
        events = snapshots(io.BytesIO(data))
        self.assertEqual(next(events), {"a": 1})
        self.assertEqual(next(events), {"b": 2})
        with self.assertRaises(ConnectionError):
            next(events)

    def test_invalid_stream(self):
        with self.assertRaises(ValueError):
            next(snapshots(io.BytesIO(b'data: []\n\n')))
        with self.assertRaises(ValueError):
            next(snapshots(io.BytesIO(b'data: ' + b'x' * 65536)))

    def test_identity_and_source(self):
        m = Monitor("radio3", self.radio, "replay")
        m.feed(b"p0921202023863\r")
        item = m.snapshot()
        self.assertEqual(render(item, "radio3", self.radio, False), "VHF Hi- Ch: 238")
        with self.assertRaises(ConfigurationError):
            render(item, "radio3", self.radio, True)
        with self.assertRaises(ConfigurationError):
            render(item, "radio2", self.radio, False)
        item.update(source="serial", connected=False)
        self.assertIsNone(render(item, "radio3", self.radio, True))

    def test_invalid_channel_cannot_become_text(self):
        item = {"radio": "radio3", "model": "TM8200", "source": "serial",
                "connected": True, "channel": {"mode": "selected", "channel": "8\n9"}}
        with self.assertRaises(ValueError):
            render(item, "radio3", self.radio, True)

    def test_output(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ConfigurationError):
                destination(Path(directory), "../wrong", False)
            target = destination(Path(directory), "VHF Hi", False)
            old = Path(directory) / "existing"
            old.write_bytes(b"untouched")
            target.symlink_to(old)
            out = Output(target)
            out.write("VHF Hi- Ch: 238")
            self.assertEqual(old.read_bytes(), b"untouched")
            self.assertEqual(target.read_bytes(), b"VHF Hi- Ch: 238\n")
            with target.open("rb") as opened:
                out.write("VHF Hi- Ch: 238")
                self.assertTrue(os.path.samestat(os.fstat(opened.fileno()), target.stat()))
                out.write(None)
                self.assertEqual(target.read_bytes(), b"")
                self.assertEqual(opened.read(), b"VHF Hi- Ch: 238\n")

    @unittest.skipUnless(shutil.which("php"), "requires PHP CLI")
    def test_php_parity(self):
        for radio_id, fixture in (("radio2", "mid"), ("radio2", "mid-scan"),
                                  ("radio3", "high"), ("radio4", "uhf")):
            with self.subTest(fixture=fixture):
                radio = Radio.load(CONFIG, radio_id)
                data = (ROOT / "tests/fixtures" / (fixture + ".txt")).read_bytes()
                expected = subprocess.check_output(
                    ["php", ROOT / "cddi_channel.php", radio.name, "--debug"], input=data
                ).decode().splitlines()
                monitor = Monitor(radio_id, radio)
                monitor.transition("connected")
                monitor.feed(data)
                actual = []
                for item in monitor.recent(["channel.*"]):
                    line = "DEBUG: " + render(item, radio_id, radio, True)
                    if not actual or actual[-1] != line:
                        actual.append(line)
                self.assertEqual(actual, expected)


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux serial service")
class EndToEndTests(unittest.TestCase):
    def wait_until(self, check):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.03)
        self.fail(f"Timeout waiting for {check}")

    def launch(self, *args):
        proc = subprocess.Popen([sys.executable, "-m", *args], cwd=ROOT,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        def cleanup():
            proc.terminate()
            try:
                proc.wait(6)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            stderr = proc.stderr.read()
            proc.stderr.close()
            self.assertNotIn("Traceback", stderr)
        self.addCleanup(cleanup)
        return proc

    def test_live_daemon_restart(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        config = root / "radios.toml"
        config.write_text(f'[radio3]\nname="VHF Hi"\nmodel="TM8200"\n'
                          f'device="{os.ttyname(slave)}"\nport={port}\n')
        target = root / "VHF Hi.log"
        base = ["radio3", "--config", config]

        def start_server():
            proc = self.launch("taitd.server", *base, "--live")
            def ready():
                self.assertIsNone(proc.poll())
                try:
                    with urlopen(f"http://127.0.0.1:{port}/api/v1/status", timeout=2) as res:
                        return json.load(res)["channel"] is not None
                except OSError:
                    return False
            def send():
                os.write(master, b".p092110200126E\r")
                return ready()
            self.wait_until(send)
            return proc

        def expect(label):
            self.wait_until(lambda: target.exists() and target.read_bytes() == label)

        server = start_server()
        client = self.launch("taitd.metadata", *base, "--outdir", root)
        expect(b"VHF Hi- (scanning)\n")
        os.write(master, b"p0205C9\r.p0921202023863\r")
        expect(b"VHF Hi- Ch: 238\n")
        server.kill()
        server.wait(5)
        expect(b"")
        start_server()
        expect(b"VHF Hi- (scanning)\n")
        client.terminate()
        self.assertEqual(client.wait(5), 0)
        expect(b"")
