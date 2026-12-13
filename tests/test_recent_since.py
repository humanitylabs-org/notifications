"""notifications_recent: every window it accepts reaches ntfy in a form ntfy takes (no day suffix)."""
import json, unittest, urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load():
    src = "\n".join((ROOT / "mcp" / n).read_text() for n in ("front.py", "tools.py"))
    ns = {"__name__": "recent_test"}
    exec(compile(src, "front+tools", "exec"), ns)
    return ns


class RecentSinceTests(unittest.TestCase):
    def setUp(self):
        self.ns = load()
        self.paths = []

        def fake_http(method, path, body=None, headers=None, timeout=10):
            self.paths.append(path)
            msg = {"event": "message", "time": 1797177019, "title": "t", "message": "hi"}
            return 200, json.dumps(msg).encode()

        self.ns["http"] = fake_http

    def since_sent(self, window):
        self.paths.clear()
        out = self.ns["notifications_recent"](since=window, limit=100)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.paths[0]).query)
        return out, query["since"][0]

    def test_windows_reach_engine_without_days(self):
        for window, expected in (("30m", "30m"), ("12h", "12h"), ("2d", "48h"), ("10d", "240h"), ("45s", "45s")):
            out, sent = self.since_sent(window)
            self.assertEqual(sent, expected, window)
            self.assertFalse(sent.endswith("d"), window)
            self.assertEqual(out["since"], window)
            self.assertEqual(out["count"], 1)

    def test_invalid_window_still_rejected(self):
        for bad in ("2w", "d", "abc", "1234567d"):
            with self.assertRaises(ValueError):
                self.ns["notifications_recent"](since=bad)


if __name__ == "__main__":
    unittest.main()
