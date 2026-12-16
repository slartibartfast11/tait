import tempfile
import unittest
from pathlib import Path
from taitd.channelmap import ChannelMap, ReloadingMap


class ChannelMapTests(unittest.TestCase):
    def test_lookup_links_and_zone(self):
        m = ChannelMap.parse('[a]\n3,225,"Simplex, five",SPX,b,2/166\n'
                             '2/3,226,Other,OTHER\n[b]\n2/166,225,Simplex,SPX')
        self.assertEqual(m.lookup("a", 3).official, "225")
        self.assertEqual(m.lookup("a", 3, 2).official, "226")
        self.assertEqual(m.linked("a", "b", 166, 2)[0].local, 3)
        self.assertEqual(m.linked("a", "b", 166, 3), [])
        self.assertIsNone(m.lookup("a", 4))

    def test_invalid(self):
        for text in ("3,2,N,B", "[a]\n3,2,N,B,b,",
                     "[a]\n3,2,N,B\n3,4,N,B", "[a]\n3,2,N,B,a,3"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                ChannelMap.parse(text)

    def test_reload(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "channels.conf"
            loader = ReloadingMap(p)
            self.assertIsNone(loader.get().lookup("a", 3))
            p.write_text("[a]\n3,2,N,B")
            self.assertEqual(loader.get().lookup("a", 3).brief, "B")
            p.write_text("invalid")
            with self.assertLogs("taitd.channelmap", level="WARNING") as logs:
                self.assertEqual(loader.get().lookup("a", 3).brief, "B")
            self.assertIn("Cannot reload channel map", logs.output[0])
            p.unlink()
            self.assertIsNone(loader.get().lookup("a", 3))
