import unittest
from taitd.channelmap import ChannelMap
from taitd.correlation import correlate, report


def burst(start, end, channel=None):
    return {"start": start, "end": end,
            "channel": None if channel is None else {"number": channel, "zone": None}}


class CorrelationTests(unittest.TestCase):
    def setUp(self):
        self.mapping = ChannelMap.parse("[a]\n3,225,Test,T,b,166\n[b]\n166,225,Test,T")

    def test_flutter(self):
        target = [burst(1.1, 2), burst(3, 4), burst(8, 9)]
        source = {"b": [burst(1, 5, 166)]}
        result = correlate("a", target, source, self.mapping)
        self.assertEqual([m and m["number"] for m in result], [3, 3, None])
        stats = report("a", target, source, self.mapping)["channels"]["225"]
        self.assertAlmostEqual(stats["source_seconds"], 4)
        self.assertAlmostEqual(stats["overlap_seconds"], 1.9)

    def test_competing_and_unlinked(self):
        for source in ([burst(1, 2, 166), burst(2, 3, 167)], [burst(1, 3, 167)]):
            self.assertEqual(correlate("a", [burst(1, 3)], {"b": source}, self.mapping), [None])

    def test_no_overlap_or_native(self):
        self.assertEqual(correlate("a", [burst(1, 2), burst(3, 4, 3)],
                         {"b": [burst(2, 4, 166)]}, self.mapping), [None, None])
