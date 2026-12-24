import asyncio
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from taitd.ccdi import encode_frame
from taitd.control import control, goto_frame
from taitd.monitor import Monitor
from taitd.queries import QueryError
from taitd.reader import Radio

RADIO = Radio("VHF Hi", "TM8200", "/unused", allow_queries=True, allow_control=True)
READ = b"f03052A0\r"
PARKED = b".p0921002065364\r."
SCAN = b".p0921102000170\r."
SCAN_ZERO = b".p0921102000071\r."
CAPTURE = b".p0921202023863\r."


class Port:
    def __init__(self):
        self.writes = asyncio.Queue()

    def write(self, packet):
        self.writes.put_nowait(packet)
        return len(packet)


class EncodingTests(unittest.TestCase):
    def test_tait_examples(self):
        self.assertEqual(goto_frame(23), b"g0223D2\r")
        self.assertEqual(goto_frame(1499), b"g0414995E\r")
        self.assertEqual(goto_frame(12, 1), b"g060100120F\r")
        self.assertEqual(goto_frame(0, 2), b"g0602000011\r")

    def test_tm8100_selector_only(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mid.toml"
            for value in ("selector=0", "selector=true", "selector=1,zone=2,group=1", "selector=-1"):
                path.write_text('[r]\nname="Mid"\nmodel="TM8100"\ndevice="dummy"\nscan_target={' + value + '}')
                if value == "selector=0":
                    self.assertEqual(Radio.load(path, "r").scan_target, {"selector": 0})
                else:
                    with self.assertRaises(ValueError):
                        Radio.load(path, "r")

    def test_control_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "radio.toml"

            def load(options):
                path.write_text('[r]\nname="test"\nmodel="TM8200"\ndevice="unused"\n' + options)
                return Radio.load(path, "r")

            self.assertFalse(load("").allow_control)
            for bad in ["allow_control=true", "allow_control=1",
                        "scan_target={zone=2,group=1}", "scan_target={zone=2,group=true,selector=0}",
                        "scan_target={zone=100,group=1,selector=0}"]:
                with self.assertRaises(ValueError):
                    load(bad)
            self.assertEqual(load("scan_target={zone=2,group=0,selector=0}").scan_target["group"], 0)


class ControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.port = Port()
        self.setup_radio(RADIO)

    def setup_radio(self, radio, source="serial"):
        self.m = Monitor("radio3", radio, source)
        self.q = self.m.queries
        self.q.attach(self.port)
        self.m.transition("connected")

    def start(self, action="select", **args):
        return asyncio.create_task(control(self.m, action, args, trace=True))

    async def expect(self, packet, response=b""):
        self.assertEqual(await asyncio.wait_for(self.port.writes.get(), 1), packet)
        self.m.feed(response)

    async def test_disabled_or_invalid_no_writes(self):
        for radio, source in [(replace(RADIO, allow_control=False), "serial"),
                              (replace(RADIO, allow_queries=False), "serial"),
                              (replace(RADIO, capabilities={"channel_reporting": "disabled"}), "serial"),
                              (RADIO, "replay")]:
            self.setup_radio(radio, source)
            with self.assertRaises(QueryError):
                await self.start(channel=653)
        self.setup_radio(RADIO)
        for action, args in [("select", {}), ("select", {"channel": True}),
                             ("select", {"channel": 10000}), ("select", {"channel": -1}),
                             ("select", {"channel": "0\rg"}), ("select", {"channel": 1, "zone": None}),
                             ("select", {"channel": 1, "zone": 100}),
                             ("select", {"channel": 1, "extra": 0}),
                             ("resume", {}), ("hold", {}), ("raw", {})]:
            with self.assertRaises(QueryError):
                await self.start(action, **args)
        self.setup_radio(replace(RADIO, model="TM8100"))
        with self.assertRaises(QueryError):
            await self.start(channel=23, zone=2)
        self.assertTrue(self.port.writes.empty())

    async def test_already_selected(self):
        task = self.start(channel=653)
        await self.expect(READ, PARKED)
        self.assertFalse((await task)["change_sent"])
        self.assertTrue(self.port.writes.empty())

    async def test_tm8110_one_digit_read_and_change(self):
        self.setup_radio(replace(RADIO, model="TM8100"))
        task = self.start(channel=2)
        await self.expect(READ, b".p04210960\r.")  # Live radio4 report
        await self.expect(b"g01206\r", b".p04210267\r.")  # Simulated change
        await self.expect(READ, b".p04210267\r.")
        result = await task
        self.assertEqual(result["before"]["channel"], 9)
        self.assertEqual(result["channel"]["channel"], 2)
        self.assertEqual(result["match"], "observed_target")
        self.assertEqual([r["channel"]["channel"] for r in self.m.recent(["channel.*"])],
                         [9, 2])

    async def test_ambiguous_short_capture_blocks_change(self):
        self.setup_radio(replace(RADIO, model="TM8100"))
        task = self.start(channel=23)
        await self.expect(READ, encode_frame("p", "2121"))
        with self.assertRaises(QueryError) as err:
            await task
        self.assertFalse(err.exception.change_attempted)
        self.assertTrue(self.port.writes.empty())

    async def test_tm8100_resume_and_repeat(self):
        self.setup_radio(replace(RADIO, model="TM8100", scan_target={"selector": 0}))
        task = self.start("resume")
        await self.expect(READ, b".p052104331\r.")
        await self.expect(b"g01008\r", b".")
        await self.expect(READ, b".p04211068\r.")
        result = await task
        self.assertEqual(result["match"], "observed_scan_mode")
        self.assertIsNone(result["channel"]["group"])
        task = self.start("resume")
        await self.expect(READ, b".p04211068\r.")
        self.assertFalse((await task)["change_sent"])
        self.assertTrue(self.port.writes.empty())

    async def test_select_zero_uses_configured_scan_and_skips_repeat(self):
        self.setup_radio(replace(RADIO, model="TM8100", scan_target={"selector": 0}))
        task = self.start(channel=0)
        await self.expect(READ, b".p052104331\r.")
        await self.expect(b"g01008\r", b".p04211068\r.")
        await self.expect(READ, b".p04211068\r.")
        result = await task
        self.assertEqual(result["match"], "observed_scan_mode")
        self.assertEqual(result["channel"]["mode"], "scanning")
        task = self.start(channel=0)
        await self.expect(READ, b".p04211068\r.")
        self.assertFalse((await task)["change_sent"])
        self.assertTrue(self.port.writes.empty())

    async def test_zero_without_scan_mapping_is_still_a_channel(self):
        self.setup_radio(replace(RADIO, model="TM8100"))
        task = self.start(channel=0)
        await self.expect(READ, b".p052104331\r.")
        await self.expect(b"g01008\r", b".")
        await self.expect(READ, encode_frame("p", "2100"))
        self.assertEqual((await task)["channel"]["mode"], "selected")

    async def test_selector_is_scoped_to_zone_and_checks_group(self):
        self.setup_radio(replace(RADIO, scan_target={"zone": 2, "selector": 1, "group": 1}))
        task = self.start(channel=1, zone=3)
        await self.expect(READ, PARKED)
        await self.expect(goto_frame(1, 3), b".")
        await self.expect(READ, encode_frame("p", "210030001"))
        self.assertEqual((await task)["channel"]["mode"], "selected")
        task = self.start(channel=1, zone=2)
        await self.expect(READ, encode_frame("p", "210030001"))
        await self.expect(goto_frame(1, 2), b".")
        await self.expect(READ, SCAN_ZERO)
        with self.assertRaisesRegex(QueryError, "unverified"):
            await task
        task = self.start(channel=1)
        await self.expect(READ, SCAN)
        self.assertFalse((await task)["change_sent"])

    async def test_tm8100_resume_rejects_selected(self):
        self.setup_radio(replace(RADIO, model="TM8100", scan_target={"selector": 0}))
        task = self.start("resume")
        await self.expect(READ, b".p052104331\r.")
        await self.expect(b"g01008\r", b".")
        await self.expect(READ, encode_frame("p", "2100"))
        with self.assertRaisesRegex(QueryError, "unverified"):
            await task
        self.assertTrue(self.port.writes.empty())

    async def test_midband_change_without_zone(self):
        self.setup_radio(replace(RADIO, model="TM8100"))
        task = self.start(channel=23)
        await self.expect(READ, encode_frame("p", "2110"))
        await self.expect(b"g0223D2\r", b".")
        await self.expect(READ, encode_frame("p", "21023"))
        self.assertEqual((await task)["channel"]["channel"], 23)

    async def test_select_with_interleaved_progress_and_query(self):
        task = self.start(channel=653)
        await self.expect(READ, SCAN)
        await self.expect(b"g0365398\r", b".p0205C9\r" + PARKED)
        with self.assertRaisesRegex(QueryError, "in progress"):
            await self.start(channel=652)
        other = asyncio.create_task(self.q.run("model"))
        await self.expect(READ, PARKED)
        result = await task
        self.assertEqual(result["channel"]["channel"], 653)
        self.assertEqual(result["before"]["group"], 1)
        self.assertTrue(self.m.state.busy)
        self.assertEqual([r["tx"] for r in result["trace"] if "tx" in r],
                         ["f03052A0\r", "g0365398\r", "f03052A0\r"])
        await self.expect(b"q010FE\r", b".m0842103.069D\r.")
        self.assertEqual((await other)["model"], "TM8200")

    async def test_tm8200_live_scan_to_selected_trace(self):
        task = self.start(channel=653, zone=2)
        await self.expect(READ, SCAN)
        await self.expect(b"g0602065303\r", PARKED)
        await self.expect(READ, PARKED)
        result = await task
        self.assertEqual(result["before"], {"mode": "scanning", "zone": 2,
                                            "channel": None, "group": 1})
        self.assertEqual(result["channel"], {"mode": "selected", "zone": 2,
                                             "channel": 653, "group": None})
        self.assertTrue(result["change_sent"])
        self.assertEqual(result["match"], "observed_target")
        self.assertEqual(result["trace"], [
            {"tx": "f03052A0\r"}, {"rx": "p0921102000170"},
            {"tx": "g0602065303\r"}, {"rx": "p0921002065364"},
            {"tx": "f03052A0\r"}, {"rx": "p0921002065364"},
        ])
        # The readback should not generate a second metadata change.
        self.assertEqual([event["event"] for event in self.m.recent(["channel.*"])],
                         ["channel.scanning", "channel.selected"])

    async def test_select_does_not_confuse_scan_group_with_channel(self):
        # The live TM8200 reported group 0 immediately, then group 1 on readback.
        task = self.start(channel=1, zone=2)
        await self.expect(READ, PARKED)
        await self.expect(b"g0602000110\r", SCAN_ZERO)
        await self.expect(READ, SCAN)
        with self.assertRaises(QueryError) as err:
            await task
        self.assertEqual(err.exception.status, 409)
        self.assertTrue(err.exception.change_attempted)
        self.assertEqual(err.exception.trace[-1], {"rx": "p0921102000170"})
        self.assertEqual(self.m.state.channel.mode, "scanning")
        self.assertEqual(self.m.state.channel.group, 1)
        self.assertTrue(self.port.writes.empty())

    async def test_resume_uses_tm8200_readback_after_group_zero_report(self):
        self.setup_radio(replace(RADIO, scan_target={"zone": 2, "selector": 1, "group": 1}))
        task = self.start("resume")
        await self.expect(READ, PARKED)
        await self.expect(b"g0602000110\r", SCAN_ZERO)
        self.assertEqual(self.m.state.channel.group, 0)
        await self.expect(READ, SCAN)
        result = await task
        self.assertTrue(result["change_sent"])
        self.assertEqual(result["match"], "observed_target")
        self.assertEqual(result["channel"], {"mode": "scanning", "zone": 2,
                                             "channel": None, "group": 1})
        self.assertEqual(result["trace"], [
            {"tx": "f03052A0\r"}, {"rx": "p0921002065364"},
            {"tx": "g0602000110\r"}, {"rx": "p0921102000071"},
            {"tx": "f03052A0\r"}, {"rx": "p0921102000170"},
        ])

    async def test_resume_already_scanning_avoids_second_retune(self):
        self.setup_radio(replace(RADIO, scan_target={"zone": 2, "selector": 1, "group": 1}))
        task = self.start("resume")
        await self.expect(READ, SCAN)
        self.assertFalse((await task)["change_sent"])
        self.assertTrue(self.port.writes.empty())

    async def test_resume_named_target_with_shared_readback(self):
        self.setup_radio(replace(RADIO, scan_targets=[
            {"name": "Summer", "zone": 2, "selector": 1, "group": 1},
            {"name": "Winter", "zone": 2, "selector": 2, "group": 1},
        ]))
        task = self.start("resume", target="Winter")
        await self.expect(READ, SCAN)
        await self.expect(goto_frame(2, 2), SCAN_ZERO)
        await self.expect(READ, SCAN)
        result = await task
        self.assertTrue(result["change_sent"])
        self.assertEqual(result["match"], "observed_scan_group")

    async def test_hold(self):
        self.m.feed(CAPTURE)
        task = self.start("hold")
        await self.expect(READ, CAPTURE)
        await self.expect(b"g0602023804\r", b".")
        await self.expect(READ, b".p0921002023865\r.")
        self.assertEqual((await task)["channel"]["mode"], "selected")

    async def test_capture_moved_before_hold(self):
        self.m.feed(CAPTURE)
        task = self.start("hold")
        await self.expect(READ, CAPTURE + SCAN)
        with self.assertRaisesRegex(QueryError, "preflight"):
            await task
        self.assertTrue(self.port.writes.empty())

    async def test_resume_mapping_preserves_group_zero(self):
        self.setup_radio(replace(RADIO, scan_target={"zone": 2, "selector": 1, "group": 0}))
        task = self.start("resume")
        await self.expect(READ, PARKED)
        await self.expect(b"g0602000110\r", b".")
        await self.expect(READ, b".p0921102000071\r.")
        self.assertEqual((await task)["channel"]["group"], 0)

    async def test_wrong_mode_is_not_resume(self):
        self.setup_radio(replace(RADIO, scan_target={"zone": 2, "selector": 1, "group": 1}))
        task = self.start("resume")
        await self.expect(READ, PARKED)
        await self.expect(b"g0602000110\r", SCAN)
        await self.expect(READ, b".p0921002000171\r.")
        with self.assertRaisesRegex(QueryError, "unverified") as error:
            await task
        self.assertEqual(error.exception.status, 409)
        self.assertTrue(self.port.writes.empty())
        self.assertEqual(self.m.state.channel.mode, "selected")

    async def test_rejection_no_retry(self):
        task = self.start(channel=653, zone=2)
        await self.expect(READ, SCAN)
        await self.expect(b"g0602065303\r", b".e03001A7\r.")
        with self.assertRaisesRegex(QueryError, "unsupported") as err:
            await task
        self.assertEqual(err.exception.trace[-1], {"rx": "e03001A7"})
        self.assertEqual(self.q.observed["channel"], "observed")
        self.assertTrue(self.port.writes.empty())

    async def test_disconnect_between_read_and_change(self):
        task = self.start(channel=653)
        await self.expect(READ, SCAN)
        self.q.detach()
        replacement = Port()
        self.q.attach(replacement)
        with self.assertRaises(QueryError) as err:
            await task
        self.assertEqual(err.exception.status, 503)
        self.assertTrue(replacement.writes.empty())
        self.assertTrue(self.port.writes.empty())

    async def test_prompt_and_progress_without_readback(self):
        self.q.timeout = 0.08
        task = self.start(channel=653)
        await self.expect(READ, SCAN)
        await self.expect(b"g0365398\r", PARKED)
        await self.expect(READ, b".")
        with self.assertRaises(QueryError) as err:
            await task
        self.assertEqual(err.exception.status, 504)
        self.assertTrue(err.exception.change_attempted)
        self.assertTrue(self.port.writes.empty())
