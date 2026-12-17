import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from taitd.streamstats import MAX_BYTES, fetch_stats, read_stats, validate


def sample():
    return {"schema": 1, "timestamp": 1000, "streams": {
        "warsug": {"direct": 10, "broadcastify": 99, "total": 109},
        "dfes": {"direct": 5, "broadcastify": 8, "total": 13},
        "railway": {"direct": 0, "broadcastify": 1, "total": 1}}}


class StreamStatsTests(unittest.TestCase):
    def test_validate_totals_and_zero(self):
        result = validate(sample(), now=1001)
        self.assertEqual(result["streams"]["warsug"]["total"], 109)
        self.assertEqual(result["streams"]["railway"]["direct"], 0)

    def test_missing_stream_is_not_zero(self):
        data = sample()
        del data["streams"]["dfes"]
        self.assertNotIn("dfes", validate(data, now=1001)["streams"])

    def test_bad_values_rejected(self):
        for value in (-1, True, "99", 1.5):
            data = sample()
            data["streams"]["warsug"]["total"] = value
            with self.assertRaises(ValueError):
                validate(data, now=1001)
        with self.assertRaises(ValueError):
            validate(sample(), now=1)

    def test_read_cache_stale_and_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stats.json"
            self.assertEqual(read_stats(path, 1001)["status"], "unavailable")
            path.write_text(json.dumps(sample()))
            self.assertEqual(read_stats(path, 1001)["status"], "ok")
            self.assertEqual(read_stats(path, 1300)["status"], "ok")
            self.assertEqual(read_stats(path, 1601)["status"], "stale")
            path.write_bytes(b"x" * (MAX_BYTES + 1))
            self.assertEqual(read_stats(path, 1001)["status"], "unavailable")

    @patch("taitd.streamstats.time.time", return_value=1001)
    @patch("taitd.streamstats.build_opener")
    def test_fetch_atomic_and_preserve_previous(self, opener, clock):
        response = opener.return_value.open.return_value.__enter__.return_value
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stats.json"
            response.read.return_value = json.dumps(sample()).encode()
            fetch_stats(path)
            previous = path.read_bytes()
            response.read.return_value = b"invalid JSON"
            with self.assertRaises(ValueError):
                fetch_stats(path)
            self.assertEqual(path.read_bytes(), previous)
            self.assertEqual(list(Path(tmp).iterdir()), [path])
