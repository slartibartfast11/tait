import unittest
from taitd.channelmap import ChannelMap
from taitd.feed_metadata import FeedState, Receiver, ascii_title


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.map = ChannelMap.parse("[h]\n7,100,High,H\n[t]\n3,225,Test,SPX,s,166\n[s]\n166,225,Test,SPX")
        radios = {k: Receiver("test", 1, k, k == "t") for k in ("h", "t", "s")}
        self.state = FeedState("Test", {"left": ["h"], "right": ["t", "s"]}, radios)

    def event(self, key, busy, number=None, mode="captured", stamp="2026-01-01T00:00:00+00:00", now=1):
        self.state.update(key, {"radio": key, "model": "test", "source": "serial",
                          "connected": True, "busy": busy, "event": "receiver.busy" if busy else "receiver.idle",
                          "timestamp": stamp, "channel": {"mode": mode, "channel": number}}, now)

    def test_native_hold_and_link(self):
        self.event("h", True, 7)
        self.event("s", True, 166)
        self.event("t", True)
        self.assertEqual(self.state.title(self.map, 1), "L: 100 H | R: 225 SPX")
        self.event("s", False, 166)
        self.event("t", False, now=2)
        self.assertEqual(self.state.title(self.map, 5), "L: 100 H | R: 225 SPX")
        self.event("s", False, mode="scanning")
        self.assertEqual(self.state.title(self.map, 5), "L: 100 H")

    def test_offline_and_unknown(self):
        self.event("t", True)
        self.assertEqual(self.state.title(self.map, 1), "R: t")
        self.state.update("t", None, 2)
        self.assertEqual(self.state.title(self.map, 2), "Test - Receivers unavailable")
        self.event("h", False, mode="scanning")
        self.assertEqual(self.state.title(self.map, 3), "Test - Scanning")

    def test_different_start_not_linked(self):
        self.event("s", True, 166)
        self.event("t", True, stamp="2026-01-01T00:00:05+00:00")
        self.assertEqual(self.state.title(self.map, 1), "R: t + 225 SPX")

    def test_ascii_metadata(self):
        self.assertEqual(ascii_title("Café · A–B ≈ 7\n\x00"), "Cafe - A-B ~ 7")
        self.map = ChannelMap.parse("[h]\n7,100,Test,Café")
        self.event("h", True, 7)
        title = self.state.title(self.map, 1)
        self.assertEqual(title, "L: 100 Cafe")
        self.assertTrue(all(32 <= ord(c) <= 126 for c in title))
        self.assertEqual(ascii_title("📻"), "Radio feed")
