import asyncio
import unittest
from dataclasses import replace

from taitd.ccdi import encode_frame, ProgressReader
from taitd.ctl import screen, status_line
from taitd.monitor import Monitor
from taitd.queries import QUERIES, QueryError
from taitd.reader import Radio

RADIO = Radio("VHF Hi", "TM8200", "/unused", allow_queries=True)
# Protocol examples and checksums are independent of the implementation.
DISPLAY = b".d0100B\r.d0E107803E005Menu85\r.d0C200800B00744BE\r.d02F0C4\r."


class Port:
    def __init__(self):
        self.writes = asyncio.Queue()

    def write(self, packet):
        self.writes.put_nowait(packet)
        return len(packet)


class ProtocolTests(unittest.TestCase):
    def test_known_commands(self):
        expected = {"rssi": b"q0450635D\r", "rssi-raw": b"q0450645C\r",
                    "temperature": b"q0450475B\r", "model": b"q010FE\r", "versions": b"q013FB\r", "serial": b"q014FA\r",
                    "channel": b"f03052A0\r", "display": b"q0270C6\r"}
        self.assertEqual({name: encode_frame(command, params)
                          for name, (command, params, _) in QUERIES.items()}, expected)

    def test_untrusted_lcd_control_characters(self):
        from taitd.queries import display_object
        self.assertEqual(display_object("1000000001Hi\x1b[0m")["text"], "Hi [0m")

    def test_display_frame_owns_its_payload(self):
        reader = ProgressReader()
        raw = encode_frame("d", "1000000001VHF .p0205C9") + b".p0206C8\r"
        self.assertEqual(list(reader.feed(raw)), ["06"])

    def test_watch_state(self):
        monitor = Monitor("radio3", RADIO)
        monitor.transition("connected")
        self.assertIn("channel unknown | RX unknown", status_line(monitor.snapshot()))
        monitor.feed(encode_frame("p", "211020000"))
        self.assertIn("scanning | zone 2 | group 0 | RX unknown", status_line(monitor.snapshot()))
        monitor.transition("disconnected")
        self.assertEqual(status_line(monitor.snapshot()), "radio3 | serial | disconnected")

    def test_watch_carrier_only(self):
        monitor = Monitor("radio4", replace(RADIO, model="TM8100"))
        monitor.transition("connected")
        monitor.feed(b".p0205C9\r")
        self.assertIn("channel unknown | RX busy", status_line(monitor.snapshot()))


class QueryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.monitor = Monitor("radio3", RADIO)
        self.q = self.monitor.queries
        self.port = Port()
        self.q.attach(self.port)
        self.monitor.transition("connected")

    async def begin(self, name):
        task = asyncio.create_task(self.q.run(name, trace=True))
        request = await asyncio.wait_for(self.port.writes.get(), 1)
        self.assertEqual(request, encode_frame(*QUERIES[name][:2]))
        return task

    def use_tm8100(self):
        self.monitor = Monitor("radio1", replace(RADIO, model="TM8100",
                                                capabilities={"position": "enabled"}))
        self.q = self.monitor.queries
        self.q.attach(self.port)
        self.monitor.transition("connected")

    async def test_cctm_model_gate(self):
        for name in ("rssi", "rssi-raw", "temperature"):
            self.assertEqual(self.q.info()["queries"][name], "unavailable")
            with self.assertRaises(QueryError):
                await self.q.run(name)
        self.assertTrue(self.port.writes.empty())

    async def test_tm8200_explicit_cctm_opt_in(self):
        radio = replace(RADIO, capabilities={"cctm": "enabled"})
        self.monitor = Monitor("radio3", radio)
        self.q = self.monitor.queries
        self.q.attach(self.port)
        task = await self.begin("rssi-raw")
        self.monitor.feed(b".j07064-784C5\r.")
        self.assertEqual((await task)["rssi_db"], -78.4)

    async def test_average_ignores_unrelated_and_corrupt_frames(self):
        self.use_tm8100()
        task = await self.begin("rssi")
        for b in b".j07064-784C5\r.j07063-82300\r.j07063-823CC\r.":
            self.monitor.feed(bytes([b]))
        result = await task
        self.assertEqual((result["raw"], result["rssi_db"]), (-823, -82.3))
        self.assertEqual(result["trace"], [{"tx": "q0450635D\r"}, {"rx": "j07063-823CC"}])

    async def test_bad_rssi(self):
        self.use_tm8100()
        for payload in ("064", "064-3.2", "06432768"):
            task = await self.begin("rssi-raw")
            self.monitor.feed(encode_frame("j", payload))
            with self.assertRaises(QueryError) as error:
                await task
            self.assertEqual(error.exception.status, 502)
            self.assertEqual(len(error.exception.trace), 2)

    async def test_temperature_examples(self):
        self.use_tm8100()
        task = await self.begin("temperature")
        self.monitor.feed(b".j050472331\r.j06047481F8\r")
        self.assertEqual((await task)["values"], [23, 481])
        task = await self.begin("temperature")
        self.monitor.feed(b".j050472331\r")
        self.assertEqual((await task)["values"], [23])

    async def test_fragmented_model_with_progress(self):
        task = await self.begin("model")
        for b in b".p0205C9\r.n08190011898D\r.m0813102.03A3\r.":
            self.monitor.feed(bytes([b]))
        result = await task
        self.assertTrue(self.monitor.state.busy)
        self.assertEqual(result["model"], "TM8100")
        self.assertEqual(result["ccdi_version"], "02.03")
        self.assertEqual(result["trace"], [{"tx": "q010FE\r"}, {"rx": "m0813102.03A3"}])

    async def test_versions(self):
        task = await self.begin("versions")
        self.monitor.feed(b".v1200TMAB12-H500_010115\r.v070103.03CE\r.p0206C8\r"
                          b".v05021.232\r.v05032.131\r")
        result = await task
        self.assertEqual(result["firmware"], "03.03")
        self.assertEqual(result["records"]["00"], "TMAB12-H500_0101")
        self.assertEqual(result["missing"], [])

    async def test_versions_short_set(self):
        task = await self.begin("versions")
        self.monitor.feed(b"v070103.03CE\r.")
        self.assertEqual((await task)["missing"], ["00", "02", "03"])

    async def test_channel_report_also_reaches_sse(self):
        task = await self.begin("channel")
        self.monitor.feed(b".p0205C9\r.p0921202023863\r.")
        result = await task
        self.assertEqual(result["channel"]["channel"], 238)
        self.assertEqual(self.monitor.recent()[-1]["event"], "channel.captured")

    async def test_selected_channel_survives_display_error(self):
        task = await self.begin("channel")
        self.monitor.feed(b".p0921002065364\r.")
        result = await task
        expected = {"mode": "selected", "zone": 2, "channel": 653, "group": None}
        self.assertEqual(result["trace"], [{"tx": "f03052A0\r"}, {"rx": "p0921002065364"}])
        self.assertEqual(result["channel"], expected)
        self.assertEqual(result["match"], "first_channel_report")

        task = await self.begin("display")
        self.monitor.feed(b".e03003A5\r.")
        with self.assertRaisesRegex(QueryError, "CCDI 003"):
            await task
        self.assertEqual(self.monitor.snapshot()["channel"], expected)
        self.assertEqual(self.q.info()["queries"]["channel"], "observed")
        self.assertEqual(self.monitor.recent()[-1]["event"], "channel.selected")

    async def test_complete_display_only(self):
        task = await self.begin("display")
        for byte in DISPLAY[:-8]:
            self.monitor.feed(bytes([byte]))
        self.assertIsNone(self.q.display)
        self.monitor.feed(DISPLAY[-8:])
        result = await task
        self.assertEqual(result["objects"], [
            {"type": "text", "x": 120, "y": 62, "font": 5, "text": "Menu"},
            {"type": "icon", "x": 8, "y": 11, "font": 7, "icon_id": 68}])
        self.assertEqual(screen(result["objects"]), "[icon 44]\nMenu")
        self.assertNotIn("trace", self.q.display)
        self.q.detach()
        self.assertIsNone(self.q.display)

    async def test_corrupt_display(self):
        task = await self.begin("display")
        self.monitor.feed(DISPLAY.replace(b"Menu85", b"Menu86"))
        with self.assertRaisesRegex(QueryError, "Corrupt"):
            await task
        self.assertIsNone(self.q.display)
        self.assertEqual(self.monitor.rejected, 1)

    async def test_display_spaces(self):
        task = await self.begin("display")
        self.monitor.feed(b".d0100B\r" + encode_frame("d", "1000000001VHF Hi") + b".d02F0C4\r")
        self.assertEqual(screen((await task)["objects"]), "VHF Hi")

    async def test_missing_end_never_publishes_partial_display(self):
        self.q.timeout = 0.05
        task = await self.begin("display")
        self.monitor.feed(b".d0100B\r.d0E107803E005Menu85\r.")
        with self.assertRaises(QueryError) as err:
            await task
        self.assertEqual(err.exception.status, 504)
        self.assertIsNone(self.q.display)

    async def test_display_busy(self):
        task = await self.begin("display")
        self.monitor.feed(b".d0100B\r.d02F2C2\r.")
        with self.assertRaisesRegex(QueryError, "Display busy"):
            await task
        self.assertEqual(self.q.info()["queries"]["display"], "unknown")

    async def test_unsupported_command(self):
        task = await self.begin("display")
        self.monitor.feed(b".e03001A7\r.")
        with self.assertRaisesRegex(QueryError, "unsupported command") as err:
            await task
        self.assertEqual(err.exception.trace[-1], {"rx": "e03001A7"})
        self.assertEqual(self.q.info()["queries"]["display"], "unsupported")

    async def test_tm8200_display_parameter_rejection(self):
        task = await self.begin("model")
        self.monitor.feed(b".m0842103.069D\r.")
        self.assertEqual((await task)["ccdi_version"], "03.06")
        task = await self.begin("display")
        self.monitor.feed(b".e03003A5\r.")
        with self.assertRaisesRegex(QueryError, "CCDI 003: parameter error") as err:
            await task
        self.assertEqual(err.exception.status, 502)
        self.assertEqual(err.exception.trace, [{"tx": "q0270C6\r"}, {"rx": "e03003A5"}])
        self.assertEqual(self.q.info()["queries"]["display"], "unknown")
        self.assertIsNone(self.q.display)
        self.assertTrue(self.port.writes.empty())

    async def test_timeout_does_not_lose_progress(self):
        self.q.timeout = 0.05
        task = await self.begin("serial")
        self.monitor.feed(b".n081900118900\r.p0206C8\r.")
        with self.assertRaises(QueryError) as err:
            await task
        self.assertEqual(err.exception.status, 504)
        self.assertIn("RX bytes", str(err.exception))
        self.assertFalse(self.monitor.state.busy)
        self.assertEqual(self.q.depth, 0)

    async def test_queued_disconnect(self):
        first = await self.begin("model")
        queued = [asyncio.create_task(self.q.run("serial")) for _ in range(3)]
        await asyncio.sleep(0)
        with self.assertRaises(QueryError) as err:
            await self.q.run("versions")
        self.assertEqual(err.exception.status, 429)
        self.q.detach()
        replacement = Port()
        self.q.attach(replacement)
        for task in [first, *queued]:
            with self.assertRaises(QueryError) as failure:
                await task
            self.assertEqual(failure.exception.status, 503)
        self.assertTrue(replacement.writes.empty())

    async def test_serialisation(self):
        first = await self.begin("model")
        second = asyncio.create_task(self.q.run("serial"))
        await asyncio.sleep(0)
        self.assertTrue(self.port.writes.empty())
        self.monitor.feed(b".m0812103.03A3\r.")
        self.assertEqual((await first)["model"], "TM8200")
        self.assertEqual(await asyncio.wait_for(self.port.writes.get(), 1), b"q014FA\r")
        self.monitor.feed(b".n08190011898D\r.")
        self.assertEqual((await second)["serial"], "19001189")

    async def test_guards(self):
        for radio, name in [(replace(RADIO, allow_queries=False), "model"),
                            (replace(RADIO, model="TM8100"), "display"),
                            (replace(RADIO, capabilities={"display": "disabled"}), "display"),
                            (RADIO, "arbitrary")]:
            q = Monitor("test", radio).queries
            q.attach(self.port)
            with self.assertRaises(QueryError):
                await q.run(name)
        self.assertTrue(self.port.writes.empty())
