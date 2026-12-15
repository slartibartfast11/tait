import unittest

from taitd.monitor import Monitor
from taitd.reader import Radio


# Synthetic unit, timestamp, coordinates and speed.
GPS = bytes.fromhex("80 00 12 81 82 83 93 1b 99 19 b1 68 21 40 95 00 73")


def monitor(mode="enabled"):
    return Monitor("test", Radio("test", "TM8100", "unused", capabilities={"position": mode}))


class PositionTests(unittest.TestCase):
    def test_fragmented(self):
        m = monitor()
        for b in b".." + GPS + b"\r\n":
            m.feed(bytes([b]))
        event, = m.recent(["position.*"])
        p = event["position"]
        self.assertEqual(event["event"], "position.report")
        self.assertEqual((p["unit_id"], p["time_utc"], p["day"]), ("0012", "01:02:03", 15))
        self.assertAlmostEqual(p["latitude"], -(31 + 39.919 / 60))
        self.assertAlmostEqual(p["longitude"], 116 + 2.140 / 60)
        self.assertEqual(p["speed_kmh"], 13.5)
        self.assertTrue(m.health()["last_position_at"])
        self.assertIsNone(m.health()["last_progress_at"])

    def test_other_flags_and_progress(self):
        m = monitor()
        m.feed(b"p0205C9" + b"\x81" + GPS[1:6] + b"\x8b" + GPS[7:] + b"\r")
        busy, report = m.recent()
        self.assertEqual(busy["event"], "receiver.busy")
        self.assertNotIn("position", busy)
        p = report["position"]
        self.assertEqual(p["status"], 1)
        self.assertGreater(p["latitude"], 0)
        self.assertLess(p["longitude"], 0)

    def test_partial_and_ani(self):
        m = monitor()
        m.feed(b"\x82\x00\x12\r" + GPS[:7])
        m.feed(b"", final=True)
        self.assertEqual(m.recent(["ani.*"])[0]["ani"]["unit_id"], "0012")
        item, = m.recent(["position.partial"])
        self.assertEqual(item["position"]["north_south"], "S")
        self.assertNotIn("latitude", item["position"])
        self.assertIsNone(m.health()["last_position_at"])

    def test_invalid_and_reconnect(self):
        m = monitor()
        m.feed(GPS[:-1] + b"\xff\r" + GPS[:6])
        m.transition("disconnected")
        m.transition("connected")
        m.feed(GPS[6:] + b"\r")
        self.assertFalse(m.recent(["position.report"]))
        m.feed(GPS + b"\r")
        self.assertEqual(len(m.recent(["position.report"])), 1)

    def test_disabled(self):
        m = monitor("disabled")
        m.feed(GPS + b"\r")
        self.assertFalse(m.recent())
