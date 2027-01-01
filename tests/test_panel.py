import asyncio
import http.client
import json
import os
import re
import select
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urljoin

from fastapi import HTTPException

from taitd.metadata import snapshots
from taitd.panel import ActivityArchive, ReceiverActivity, SimocoPanelRadio, Station, activity_intervals, create_app, load_radios, stream
from taitd.reader import Radio

ROOT = Path(__file__).resolve().parents[1]


class PanelTests(unittest.TestCase):
    def setUp(self):
        self.station = Station("radio3", Radio("VHF Hi", "TM8200", "/unused", port=8213,
                                               allow_control=True, allow_queries=True))
        self.addCleanup(self.station.activity.close)
        self.station.state.update(connected=True, session="one", query=True, control=True,
                                  channel={"mode": "captured", "zone": 2, "channel": 354, "group": None})

    def test_trusted_hosts_reject_wildcard_and_port(self):
        for host in ("*", "*.example.org", "127.0.0.1:8210", ""):
            with self.subTest(host=host), self.assertRaises(ValueError):
                create_app({}, trusted_hosts=[host])

    def test_activity_channel_capture_order_and_stale_capture(self):
        def ch(n, mode="captured"):
            return {"channel": n, "zone": 2, "mode": mode}

        events = [
            (1, "radio.connected", None, None, True),
            (2, "receiver.idle", False, None, True),
            (3, "channel.captured", False, ch(351), True),
            (4, "receiver.busy", True, ch(351), True),
            (6, "channel.captured", True, ch(644), True),
            (8, "receiver.idle", False, ch(644), True),
            (8.5, "channel.scanning", False, {"mode": "scanning", "zone": 2}, True),
            (9, "receiver.busy", True, {"mode": "scanning", "zone": 2}, True),
            (10, "channel.captured", True, ch(351), True),
            (12, "radio.disconnected", None, None, False),
        ]
        intervals = activity_intervals(events, 0, 15)
        self.assertEqual([(e["start"], e["end"], e["channel"]["number"] if e["channel"] else None)
                          for e in intervals if e["state"] == "busy"],
                         [(4, 6, 351), (6, 8, 644), (9, 12, 351)])
        self.assertEqual(intervals[-1]["state"], "unknown")
        self.assertEqual(intervals[0]["state"], "unknown")

    def test_capture_labels_each_carrier_burst_until_scanning_resumes(self):
        captured = {"mode": "captured", "zone": 2, "channel": 644}
        scanning = {"mode": "scanning", "zone": 2}
        events = [
            (1, "channel.captured", False, captured, True),
            (2, "receiver.busy", True, captured, True),
            (4, "receiver.idle", False, captured, True),
            (5, "receiver.busy", True, captured, True),
            (8, "receiver.idle", False, captured, True),
            (9, "channel.scanning", False, scanning, True),
            (10, "receiver.busy", True, scanning, True),
            (11, "receiver.idle", False, scanning, True),
        ]
        expected = [(2, 4, 644), (5, 8, 644), (10, 11, None)]
        intervals = activity_intervals(events, 0, 12)
        self.assertEqual([
            (e["start"], e["end"], (e["channel"] or {}).get("number"))
            for e in intervals if e["state"] == "busy"
        ], expected)

        archive = ActivityArchive()
        with closing(archive.db) as db:
            for event in events:
                archive.observe(event)
            self.assertEqual(db.execute(
                "SELECT start,end,channel FROM intervals WHERE busy=1 ORDER BY start"
            ).fetchall(), expected)

    def test_late_capture_tags_initial_busy_interval(self):
        channel = {"number": 644, "zone": 2}
        events = [
            (100, "radio.connected", None, None, True),
            (101, "receiver.idle", False, None, True),
            (110, "receiver.busy", True, None, True),
            (110.12, "channel.captured", True,
             {"channel": 644, "zone": 2, "mode": "captured"}, True),
            (111, "receiver.idle", False, channel, True),
        ]
        intervals = activity_intervals(events, 100, 112)
        busy = [e for e in intervals if e["state"] == "busy"]
        self.assertEqual([(e["start"], e["end"], e["channel"])
                          for e in busy], [(110, 111, channel)])

        archive = ActivityArchive()
        self.addCleanup(archive.db.close)
        for event in events[:4]:
            archive.observe(event)
        archive.advance(110.12)
        archive.advance(111)
        row, = archive.db.execute(
            "SELECT start,end,zone,channel FROM intervals WHERE busy=1")
        self.assertEqual(row, (110, 111, 2, 644))

    def test_activity_fixed_radio_window_and_coverage(self):
        history = ReceiverActivity()
        self.addCleanup(history.close)
        c = {"channel": 7, "zone": None, "mode": "selected"}
        history.events.extend([(10, "receiver.busy", True, c, True),
                               (20, "receiver.idle", False, c, True),
                               (30, "radio.disconnected", None, None, False)])
        data = history.view(1, end=65)
        self.assertEqual(data["known_seconds"], 20)
        self.assertEqual(data["busy_seconds"], 10)
        self.assertEqual(data["intervals"][1]["channel"]["number"], 7)
        self.assertEqual(data["intervals"][-1]["state"], "unknown")

    def test_activity_close_ignores_late_subscriber_events(self):
        history = ReceiverActivity()
        self.addCleanup(history.close)
        item = {"timestamp": "2026-12-15T12:00:00+00:00", "event": "receiver.busy",
                "busy": True, "channel": None, "connected": True, "source": "serial"}
        history.append(item)
        history.close()
        history.close()
        history.append(item)
        history.reset([], item)
        history.checkpoint()
        history.offline()
        with self.assertRaises(sqlite3.ProgrammingError):
            history.archive.db.execute("SELECT 1")

    def test_archive_persistence_and_unidentified(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rx.sqlite3"
            a = ActivityArchive(path)
            c = {"channel": 55, "zone": 2, "mode": "selected"}
            a.observe((100, "receiver.busy", True, c, True))
            a.advance(102)
            a.observe((105, "receiver.idle", False, c, True))
            a.observe((110, "receiver.busy", True, None, True))
            a.observe((112, "radio.disconnected", None, None, False))
            a.db.close()
            b = ActivityArchive(path)
            b.reset([], (120, "radio.snapshot", False, None, True))
            result = b.summary(0, 125)
            self.assertEqual(result["busy_seconds"], 7)
            self.assertEqual(result["known_seconds"], 17)
            self.assertEqual(result["channels"][0]["channel"], 55)
            self.assertEqual(result["channels"][0]["last_rx"], 105)
            self.assertEqual(result["channels"][0]["segments"], 1)
            self.assertIsNone(result["channels"][1]["channel"])
            b.db.close()

    def test_reception_archive_migration_dedup_and_weighting(self):
        def event(identity, values, complete=True, channel=155):
            return {"id":identity,"source":"serial","event":"receiver.reception",
                    "timestamp":"2026-12-16T00:00:02+00:00","connected":True,
                    "channel":{"mode":"captured","channel":channel,"zone":None},"busy":True,
                    "reception":{"start":"2026-12-16T00:00:01+00:00",
                    "end":"2026-12-16T00:00:02+00:00","channel":{"channel":channel,"zone":None},
                    "initial_dbm":values[0],"min_dbm":min(values),"peak_dbm":max(values),
                    "sum_dbm":sum(values),"samples":len(values),"complete":complete,
                    "reason":"idle" if complete else "link_lost"}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rx.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE intervals (id INTEGER PRIMARY KEY,start REAL NOT NULL,end REAL NOT NULL,busy INTEGER NOT NULL,zone INTEGER,channel INTEGER)")
                db.execute("INSERT INTO intervals VALUES (1,1765843200,1765843201,1,NULL,155)")
                db.commit()
            activity = ReceiverActivity(path)
            first = event("one:1", [-90,-80])
            second = event("one:2", [-100])
            partial = event("one:3", [-50], False)
            for item in (first,second,partial,first):
                activity.append(item)
            activity.close()
            archive = ActivityArchive(path)
            try:
                rows = archive.recent_receptions(0, 2000000000)
                self.assertEqual(len(rows), 3)
                result = archive.summary(0, 2000000000)
                row = next(r for r in result["channels"] if r["channel"] == 155)
                self.assertEqual(row["average_rssi_dbm"], -90)
                self.assertEqual(row["rssi_samples"], 3)
                self.assertEqual(row["peak_rssi_dbm"], -80)
                self.assertEqual(row["seconds"], 1)
            finally:
                archive.db.close()

    def test_rssi_backfill_is_independent_of_existing_airtime(self):
        history = ReceiverActivity()
        self.addCleanup(history.close)
        history.archive.db.execute("INSERT INTO intervals(start,end,busy) VALUES (1,2,0)")
        item = {"id":"one:1","source":"serial","connected":True,"busy":True,
                "event":"receiver.reception","timestamp":"2026-12-16T00:00:02+00:00",
                "reception":{"start":"2026-12-16T00:00:01+00:00","end":"2026-12-16T00:00:02+00:00",
                "channel":{"channel":155,"zone":None},"initial_dbm":-90,"min_dbm":-90,
                "peak_dbm":-90,"sum_dbm":-90,"samples":1,"complete":True,"reason":"idle"}}
        snapshot = dict(item, id="one:2",event="radio.snapshot",busy=False)
        history.reset([item], snapshot)
        history.reset([item], snapshot)
        self.assertEqual(len(history.archive.recent_receptions(0,2000000000)),1)

    def test_panel_urls_support_reverse_proxy_prefix(self):
        assets = ROOT / "taitd" / "panel_assets"
        html = (assets / "index.html").read_text()
        js = (assets / "panel.js").read_text()
        # Inspect the actual browser request literals, not the backend
        # route definitions. Root-relative paths would escape /tait/.
        urls = re.findall(r'<(?:link|script)\b[^>]*\b(?:href|src)="([^"]+)"', html)
        urls += re.findall(r'\b(?:fetch|EventSource)\(\s*"([^"]+)"', js)
        self.assertCountEqual(urls, [
            "./assets/panel.css", "./assets/panel.js", "./assets/theme.js", "./events",
            "./assets/streamstats.css", "./assets/streamstats.js",
            "./command/", "./activity/", "./utilisation/", "./diagnostics/", "./channel-map",
        ])
        for prefix in ("/", "/tait/", "/nested/radios/"):
            page = "https://radio.example.invalid" + prefix
            for url in urls:
                with self.subTest(prefix=prefix, url=url):
                    self.assertEqual(urljoin(page, url), page + url[2:])
            self.assertEqual(urljoin(page, "#radio3"), page + "#radio3")
        self.assertIn('window.history.replaceState(null, "", "#" + id)', js)

    def test_theme_is_shared_by_console_and_journal(self):
        assets = ROOT / "taitd" / "panel_assets"
        for name in ("index.html", "journal.html"):
            html = (assets / name).read_text()
            with self.subTest(page=name):
                self.assertIn('id="themeToggle"', html)
                self.assertLess(html.index("./assets/theme.js"),
                                html.index("./assets/panel.css"))
        self.assertIn(":root{color-scheme:dark;", (assets / "panel.css").read_text())
        self.assertIn("theme.js", (ROOT / "scripts" / "install-panel").read_text())

    def test_config(self):
        path = ROOT / "config/radios.example.toml"
        radios = load_radios(path, 8210)
        self.assertEqual(len(radios), 4)
        self.assertFalse(any(r.allow_control for r in radios.values()))
        with self.assertRaises(ValueError):
            load_radios(path, 8213)

    def test_simoco_panel_only_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "radios.toml"
            path.write_text('[simoco]\nname="UHF Omni"\nmodel="SRM9000"\nport=8215\n'
                            'allow_volume_control=true\ncapabilities={receiver_activity="enabled"}\n')
            radio = load_radios(path, 8210)["simoco"]
            self.assertIsInstance(radio, SimocoPanelRadio)
            self.assertTrue(radio.allow_volume_control)
            with self.assertRaises(ValueError):
                load_radios(path, 8215)
            with self.assertRaises((TypeError, ValueError)):
                Radio.load(path, "simoco")

    @patch("taitd.panel.request_json")
    def test_simoco_volume_command(self, send):
        station = Station("simoco", SimocoPanelRadio("UHF Omni", "SRM9000", 8215, {}, True))
        self.addCleanup(station.activity.close)
        station.state.update(connected=True, session="one", volume_control=True)
        send.return_value = 200, {"radio":"simoco", "action":"volume", "volume":20, "verified":True}
        station.command("volume", {"session":"one", "args":{"volume":20}})
        send.assert_called_once_with(8215, "control/volume", "simoco", {"volume":20})
        send.reset_mock()
        for volume in (True, 32, -1, "20"):
            with self.assertRaises(HTTPException):
                station.command("volume", {"session":"one", "args":{"volume":volume}})
        for action in ("select", "channel", "resume"):
            with self.assertRaises(HTTPException):
                station.command(action, {"session":"one", "args":{}})
        station.state["volume_control"] = False
        with self.assertRaises(HTTPException):
            station.command("volume", {"session":"one", "args":{"volume":20}})
        send.assert_not_called()

    @patch("taitd.panel.request_json")
    def test_policy_and_stale_capture(self, send):
        for action, args in [("select", {"channel": True}), ("select", {"channel": "653"}),
                             ("select", {"channel": 1, "raw": "g"}), ("select", {"channel": 10000}),
                             ("select", {"channel": 2, "zone": -1}), ("raw", {}),
                             ("hold", {}), ("resume", {}), ("channel", {"extra": 1})]:
            with self.subTest(action=action, args=args), self.assertRaises(HTTPException):
                self.station.command(action, {"session": "one", "args": args})
        with self.assertRaises(HTTPException):
            self.station.command("hold", {"session": "one", "args": {},
                "capture": dict(self.station.state["channel"], channel=123)})
        with self.assertRaises(HTTPException):
            self.station.command("select", {"session": "old", "args": {"channel": 653}})
        self.station.state["control"] = False
        with self.assertRaises(HTTPException):
            self.station.command("select", {"session": "one", "args": {"channel": 653}})
        send.assert_not_called()

    @patch("taitd.panel.request_json")
    def test_hold_only_for_current_capture(self, send):
        send.return_value = 200, {"radio": "radio3", "action": "hold"}
        self.station.command("hold", {"session": "one", "args": {},
                                      "capture": self.station.state["channel"]})
        send.assert_called_once_with(8213, "control/hold", "radio3", {})

    @patch("taitd.panel.request_json")
    def test_no_retry_on_lost_reply(self, send):
        send.side_effect = ConnectionResetError()
        with self.assertRaises(HTTPException) as error:
            self.station.command("select", {"session": "one", "args": {"channel": 0}})
        self.assertEqual(error.exception.status_code, 502)
        send.assert_called_once_with(8213, "control/select", "radio3", {"channel": 0})

    def test_receiver_changes_do_not_resend_history(self):
        async def check():
            feed = stream({"radio3": self.station})
            self.assertIn("history", await anext(feed))
            self.station.state = dict(self.station.state, busy=True)
            change = await anext(feed)
            self.assertNotIn("history", change)
            self.assertIn('"busy":true', change)
            await feed.aclose()
        asyncio.run(check())


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux pseudo-terminal")
class LivePanelTests(unittest.TestCase):
    """Use real HTTP, SSE, daemon and serial paths without a physical radio."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Path(tmp.name) / "radios.toml"
        self.master, slave = os.openpty()
        self.addCleanup(os.close, self.master)
        self.addCleanup(os.close, slave)
        with socket.socket() as a, socket.socket() as b:
            a.bind(("127.0.0.1", 0))
            b.bind(("127.0.0.1", 0))
            self.port, self.serial_port = a.getsockname()[1], b.getsockname()[1]
        self.config.write_text(
            f'[radio3]\nname="VHF Hi"\nmodel="TM8200"\ndevice="{os.ttyname(slave)}"\n'
            f'port={self.serial_port}\nallow_queries=true\nallow_control=true\n'
            'scan_target={zone=2,group=1,selector=1}\n')
        self.headers = {"Content-Type": "application/json", "X-Tait-Radio": "radio3",
                        "Origin": f"http://127.0.0.1:{self.port}"}

    def start(self, module, *args):
        proc = subprocess.Popen([sys.executable, "-m", "taitd." + module, *args, "--config", self.config],
                                cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop, proc)
        port, path = (self.port, "/") if module == "panel" else (self.serial_port, "/api/v1/status")
        deadline = time.monotonic() + 9
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                self.fail(proc.stderr.read())
            try:
                with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
                    conn.request("GET", path)
                    with conn.getresponse() as response:
                        data = response.read()
                        if module == "panel" or json.loads(data)["phase"] in ("connected", "complete"):
                            return proc
            except ConnectionRefusedError:
                pass
            time.sleep(.04)
        self.fail("Startup timed out")

    @staticmethod
    def stop(proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        proc.stderr.close()

    def client(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=9)
        self.addCleanup(conn.close)
        return conn

    def open_feed(self):
        client = self.client()
        client.request("GET", "/events")
        self.response = client.getresponse()
        self.addCleanup(self.response.close)
        self.assertEqual(self.response.status, 200)
        self.events = snapshots(self.response)

    def until(self, field, value):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            for state in next(self.events)["radios"]:
                if state.get(field) == value:
                    return state
        self.fail(f"No {field}={value}")

    def test_health_without_radio_daemon(self):
        self.start("panel", "--port", str(self.port))
        client = self.client()
        client.request("GET", "/health")
        with client.getresponse() as response:
            self.assertEqual(response.status, 503)
            data = json.load(response)
            self.assertEqual((data["status"], data["connected"], data["total"]),
                             ("degraded", 0, 1))
            self.assertEqual(data["radios"][0]["radio"], "radio3")
            self.assertFalse(data["radios"][0]["connected"])

    def test_default_rejects_external_host(self):
        self.start("panel", "--port", str(self.port))
        client = self.client()
        client.request("GET", "/", headers={"Host": f"10.5.44.101:{self.port}"})
        with client.getresponse() as response:
            self.assertEqual(response.status, 400)
            response.read()

    def test_remote_proxy_host_preserves_loopback_and_origin_checks(self):
        self.start("panel", "--port", str(self.port), "--host", "0.0.0.0",
                   "--trusted-host", "10.5.44.101")
        client = self.client()
        host = f"10.5.44.101:{self.port}"
        for trusted in ("127.0.0.1", "10.5.44.101"):
            client.request("GET", "/health", headers={"Host": f"{trusted}:{self.port}"})
            with client.getresponse() as response:
                self.assertEqual(response.status, 503)  # Panel works, radio offline
                response.read()
        client.request("GET", "/", headers={"Host": "untrusted.example"})
        with client.getresponse() as response:
            self.assertEqual(response.status, 400)
            response.read()
        for origin, expected in (("http://" + host, 409), ("https://foreign.example", 403), (None, 403)):
            headers = {"Host": host, "Content-Type": "application/json", "X-Tait-Radio": "radio3"}
            if origin is not None:
                headers["Origin"] = origin
            client.request("POST", "/command/radio3/channel", "{}", headers=headers)
            with client.getresponse() as response:
                self.assertEqual(response.status, expected)
                response.read()

    def test_mdc1200_without_position(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            address = probe.getsockname()
        with self.config.open("a") as config:
            config.write(f"mdc1200_port={address[1]}\n")
        self.start("server", "radio3", "--live")
        self.start("panel", "--port", str(self.port))
        self.open_feed()
        self.until("connected", True)
        os.write(self.master, b".p0921202023863\r.")
        captured = {"mode": "captured", "zone": 2, "channel": 238, "group": None}
        self.until("channel", captured)
        packet = (b'{"type":"MDC1200","timestamp":"1798076869","op":"01","arg":"00",'
                  b'"unitID":"0389","ex0":"00","ex1":"00","ex2":"00","ex3":"00"}')
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            for bad in (b"bad", b"[]", packet.replace(b"0389", b"xxxx"), packet * 10):
                sender.sendto(bad, address)
            sender.sendto(packet, address)
        for _ in range(5):
            radios = next(self.events)["radios"]
            if radios and radios[0].get("reports"):
                break
        report, = radios[0]["reports"]
        self.assertEqual(report["channel"], captured)
        self.assertEqual(report["ani"]["unit_id"], "0389")
        self.assertEqual(report["ani"]["decoder_timestamp"], 1798076869)
        client = self.client()
        client.request("GET", "/journal-data")
        entry = json.load(client.getresponse())["entries"][0]
        self.assertEqual(entry["event"], "MDC1200")
        self.assertEqual(entry["report"]["op"], "01")

    def test_avl_history_and_live_reports(self):
        self.config.write_text(self.config.read_text() + 'capabilities={position="enabled"}\n')
        self.start("server", "radio3", "--live")
        gps = bytes.fromhex("80 00 12 81 82 83 93 1b 99 19 b1 68 21 40 95 00 73")
        os.write(self.master, b".p0921202023863\r." + gps + b"\r")
        self.start("panel", "--port", str(self.port))
        self.open_feed()
        state = self.until("connected", True)
        self.assertEqual(state["reports"][0]["position"]["unit_id"], "0012")
        captured = {"mode": "captured", "zone": 2, "channel": 238, "group": None}
        self.assertEqual(state["reports"][0]["channel"], captured)
        self.assertEqual(state["history"][-1]["channel"], captured)
        os.write(self.master, b".p0921002065364\r.")
        selected = {"mode": "selected", "zone": 2, "channel": 653, "group": None}
        self.until("channel", selected)
        os.write(self.master, gps[:6] + b"\r\x82\x00\x34\r")
        for _ in range(3):
            update = next(self.events)["radios"]
            if update and len(update[0].get("reports", [])) == 3:
                break
        self.assertNotIn("history", update[0])
        self.assertEqual([e["event"] for e in update[0]["reports"]],
                         ["position.report", "position.partial", "ani.report"])
        self.assertEqual([e["channel"] for e in update[0]["reports"]],
                         [captured, selected, selected])

    def test_live_panel_and_restart(self):
        daemon = self.start("server", "radio3", "--live")
        os.write(self.master, b".p0921102000170\r.p0921202023863\r.")
        self.start("panel", "--port", str(self.port))
        self.open_feed()
        state = self.until("connected", True)
        self.assertTrue(state["control"])
        self.assertEqual(state["history"][-1]["channel"]["channel"], 238)
        self.assertEqual(state["scan"]["group"], 1)
        client = self.client()
        for path in ("/", "/journal", "/assets/panel.js", "/assets/panel.css", "/assets/theme.js"):
            client.request("GET", path)
            with client.getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertIn("frame-ancestors 'none'", response.getheader("Content-Security-Policy"))
                self.assertTrue(response.read())
        body = json.dumps({"session": state["session"], "args": {"zone": 2, "channel": 653}})
        path = "/command/radio3/select"
        for headers in ({"Origin": "http://example.net"}, {"X-Tait-Radio": "radio4"}):
            client.request("POST", path, body, self.headers | headers)
            with client.getresponse() as response:
                self.assertEqual(response.status, 403)
                response.read()
        self.assertFalse(select.select([self.master], [], [], .1)[0])
        client.request("POST", path, body, self.headers)
        for command, reply in [(b"f03052A0\r", b".p0921202023863\r."),
                               (b"g0602065303\r", b".p0921002065364\r."),
                               (b"f03052A0\r", b".p0921002065364\r.")]:
            self.assertTrue(select.select([self.master], [], [], 3)[0])
            self.assertEqual(os.read(self.master, 256), command)
            os.write(self.master, reply)
        with client.getresponse() as response:
            self.assertEqual(response.status, 200)
            result = json.load(response)
            self.assertEqual(result["match"], "observed_target")
        self.until("channel", result["channel"])
        client.request("GET", "/health")
        with client.getresponse() as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(json.load(response)["connected"], 1)
        self.stop(daemon)
        self.assertFalse(self.until("phase", "offline")["control"])
        client.request("GET", "/health")
        with client.getresponse() as response:
            self.assertEqual(response.status, 503)
            self.assertEqual(json.load(response)["connected"], 0)
        self.start("server", "radio3", "--live")
        new = self.until("connected", True)
        self.assertNotEqual(new["session"], state["session"])
        self.assertIsNone(new["channel"])
        client = self.client()
        client.request("POST", path, body, self.headers)
        with client.getresponse() as response:
            self.assertEqual(response.status, 409)
        self.assertFalse(select.select([self.master], [], [], .1)[0])

    def test_replay_cannot_control(self):
        self.start("server", "radio3", "--replay", ROOT / "tests/fixtures/high.txt")
        self.start("panel", "--port", str(self.port))
        self.open_feed()
        state = self.until("phase", "complete")
        self.assertEqual(state["source"], "replay")
        self.assertFalse(state["control"])
        self.assertFalse(state["query"])
        client = self.client()
        client.request("POST", "/command/radio3/resume",
                       json.dumps({"session": state["session"], "args": {}}), self.headers)
        with client.getresponse() as response:
            self.assertEqual(response.status, 409)
