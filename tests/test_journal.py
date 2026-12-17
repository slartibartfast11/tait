import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from taitd.channelmap import ChannelMap
from taitd.panel import RadioJournal, journal_view


def event(seq, kind, stamp, channel=None, **extra):
    return dict(id=f"session:{seq}", event=kind,
                timestamp=datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
                source="serial", connected=True, busy=kind != "receiver.idle",
                channel=channel, **extra)


class JournalTests(unittest.TestCase):
    def test_carrier_late_capture_and_no_scan_noise(self):
        journal = RadioJournal()
        capture = {"mode": "captured", "channel": 325, "zone": 2}
        journal.observe(event(1, "receiver.busy", 10))
        journal.observe(event(2, "channel.captured", 10.2, capture))
        journal.observe(event(3, "receiver.idle", 11))
        journal.observe(event(4, "channel.scanning", 12))
        journal.observe(event(5, "receiver.busy", 13))
        journal.observe(event(6, "receiver.idle", 14))
        journal.observe(event(7, "channel.captured", 14.1, capture))
        a, b = journal.view()
        self.assertEqual(a["channel"], {"number": 325, "zone": 2})
        self.assertIsNone(b["channel"])

    def test_rebuild_dedup_and_report_snapshot(self):
        journal = RadioJournal()
        channel = {"mode": "selected", "channel": 3}
        carrier = event(1, "receiver.busy", 10, channel)
        report = event(2, "position.report", 11, channel,
                       position={"unit_id": 4, "latitude": -31.9, "longitude": 115.8})
        snapshot = event(3, "radio.snapshot", 12)
        journal.rebuild([report, carrier], snapshot)
        journal.rebuild([carrier, report], snapshot)
        self.assertEqual(len(journal.view()), 2)
        self.assertEqual(journal.view()[1]["report"]["unit_id"], 4)
        self.assertEqual(journal.view()[1]["channel"]["number"], 3)

    def test_merge_order_names_and_replay_exclusion(self):
        stations = {}
        for key, stamp in (("radio1", 11), ("simoco", 9), ("radio3", 12)):
            journal = RadioJournal()
            journal.observe(event(1, "receiver.busy", stamp,
                            {"mode": "selected", "channel": 3}))
            replay = event(2, "receiver.busy", stamp + 20)
            replay["source"] = "replay"
            journal.observe(replay)
            stations[key] = SimpleNamespace(journal=journal, info={"name": key},
                                           state={"connected": True})
        mapping = ChannelMap.parse("[radio3]\n3,325,Test channel,Test")
        data = journal_view(stations, mapping)
        self.assertEqual([r["radio"] for r in data["entries"]], ["radio3", "radio1", "simoco"])
        self.assertEqual(data["entries"][0]["official_channel"], "325")
        self.assertEqual(len(data["sources"]), 3)

    def test_bound_and_disconnect(self):
        journal = RadioJournal()
        journal.LIMIT = 2
        for seq in range(1, 4):
            journal.observe(event(seq, "receiver.busy", seq))
        journal.offline()
        journal.observe(event(4, "channel.captured", 3.1,
                              {"mode": "captured", "channel": 7}))
        self.assertEqual([r["id"] for r in journal.view()], ["session:2", "session:3"])
        self.assertIsNone(journal.view()[-1]["channel"])


if __name__ == "__main__":
    unittest.main()
