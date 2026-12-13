"""Readable inbox (switch notifications:readable-inbox, issue 45): store, plain-words rewrite, quiet default, retry,
health, the failures setting file, and an owner-local store read in place."""
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PARTS = ("front.py", "tools.py", "minimal_assets.py", "relay.py", "phone.py", "readable.py")


def load(data):
    env = {"INBOX_STATE": str(data / "inbox.json"), "INBOX_TOPICS": "wizard,cron", "WIZARD_GRANTS_FILE": str(data / "grants.json")}
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        ns: dict = {"__name__": "readable_test"}
        exec(compile("\n\n".join((ROOT / "mcp" / n).read_text() for n in PARTS), "notifications", "exec"), ns)
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return ns


class FakeNtfy:
    """The engine behind the front: keeps published messages per topic and answers polls."""
    def __init__(self):
        self.msgs = []

    def __call__(self, method, path, body=None, headers=None, timeout=60):
        if method == "POST":
            m = json.loads(body)
            m = dict(m, id="n%04d" % len(self.msgs), event="message", time=int(time.time()) + len(self.msgs))
            self.msgs.append(m)
            return 200, json.dumps(m).encode()
        topic = path.split("/")[1]
        return 200, "\n".join(json.dumps(m) for m in self.msgs if m["topic"] == topic).encode()


def verdict(v, title="Plain title", body=None):
    body = body or ("It finished. What to do: Approve the new disk." if v == "needs_you" else "It finished. Nothing to do.")
    return lambda payload: (json.dumps({"verdict": v, "title": title, "body": body}), {"provider": "claude"})


class ReadableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.ns = load(self.data)
        self.ntfy = FakeNtfy()
        self.ns["http"] = self.ntfy

    def tearDown(self):
        self.tmp.cleanup()

    def on(self):
        self.ns["set_switch"]("readable-inbox", on=True)

    def test_off_by_default_and_notify_unchanged(self):
        doc = self.ns["switches_doc"]()
        self.assertEqual(doc["contract"], "wizard.app-switches/1")
        sw = doc["switches"][0]
        self.assertEqual((sw["id"], sw["on"], sw["default"]), ("readable-inbox", False, False))
        self.assertEqual(sw["issues"], ["humanitylabs-org/notifications#45"])
        r = self.ns["notify"]("Backup finished, nothing to do")
        self.assertEqual(r["topic"], "wizard")
        self.assertEqual(self.ntfy.msgs[0]["message"], "Backup finished, nothing to do")   # raw, as before
        self.assertFalse((self.data / "readable.sqlite3").exists())
        self.assertIsNone(self.ns["readable_publish_hook"]("POST", "/wizard"))
        self.assertEqual(self.ns["readable_health"]("GET", "/v1/readable/health", "", {}, b"")[0], 404)
        items = self.ns["inbox_items"]()
        self.assertNotIn("details", items["items"][0])

    def test_fyi_stays_quiet_and_needs_you_pushes(self):
        self.on()
        self.ns["router_rewrite"] = verdict("fyi")
        r = self.ns["notify"]("Backup finished, nothing to do", title="Backup")
        self.assertFalse(r["pushed"])
        self.assertEqual(self.ntfy.msgs, [])                       # not on any phone
        self.ns["router_rewrite"] = verdict("needs_you")
        r = self.ns["notify"]("Disk 97% full. Approve the new disk.", title="Disk")
        self.assertTrue(r["pushed"])
        self.assertEqual(len(self.ntfy.msgs), 1)
        self.assertEqual(self.ntfy.msgs[0]["priority"], 4)
        self.assertIn("What to do:", self.ntfy.msgs[0]["message"])
        items = self.ns["inbox_items"]()["items"]
        self.assertEqual(len(items), 2)                            # the quiet one is in the inbox too
        self.assertTrue(any("Backup finished" in i["details"] for i in items))

    def test_router_down_falls_back_quietly_then_retries(self):
        self.on()
        def down(payload):
            raise OSError("404 Unknown feature")
        self.ns["router_rewrite"] = down
        r = self.ns["notify"]("The nightly report is ready.", title="Report")
        self.assertTrue(r["pending"])
        self.assertFalse(r["pushed"])
        status, _, body = self.ns["readable_health"]("GET", "/v1/readable/health", "", {}, b"")
        self.assertEqual((status, json.loads(body)["pending"]), (200, 1))
        self.ns["router_rewrite"] = verdict("fyi", title="Report ready")
        with self.ns["readable_db"]() as db:
            retry_at = db.execute("SELECT retry_at FROM updates").fetchone()[0]
        self.assertTrue(time.time() + 290 < retry_at < time.time() + 310)    # first retry after five minutes
        self.assertEqual(self.ns["_retry_delay"](time.time() - 10 * 86400), 6 * 3600)   # an old backlog: every 6 h
        self.assertEqual(self.ns["readable_retry_once"](now=time.time() + 400), 1)
        self.assertEqual(json.loads(self.ns["readable_health"]("GET", "", "", {}, b"")[2])["pending"], 0)
        items = self.ns["inbox_items"]()["items"]
        self.assertEqual([i["title"] for i in items], ["Report ready"])
        self.assertEqual(items[0]["id"], r["id"])                 # the same row, so its marks stay

    def seed(self, uid, age, result=None, sent=None, retry_at=0, receipt="{}"):
        result = result or {"verdict": "fyi", "title": "Mac mini offline", "body": "The Mac mini is offline. Nothing to do."}
        with self.ns["readable_db"]() as db:
            db.execute("INSERT INTO updates VALUES (?,?,?,?,?,?,?,?)", (uid, int(time.time()) - age,
                       json.dumps({"topic": "wizard", "title": "Mac mini offline", "message": "Mac mini is offline, needs physical check"}),
                       json.dumps(result), receipt, 1, retry_at, json.dumps(sent if sent is not None else {"id": uid, "pushed": False})))

    def row(self, uid):
        with self.ns["readable_db"]() as db:
            return db.execute("SELECT * FROM updates WHERE id=?", (uid,)).fetchone()

    def test_late_retry_never_buzzes(self):
        """Issue 51 ask 5: a held row two days old, router answering again: nothing reaches ntfy, the row is settled."""
        self.on()
        self.seed("r-old", 2 * 86400)
        calls = []
        self.ns["router_rewrite"] = lambda p: calls.append(p) or verdict("needs_you")(p)
        self.ns["readable_retry_once"]()
        self.assertEqual(self.ntfy.msgs, [])
        self.assertEqual(calls, [])                                  # past 24 hours: no more retries at all
        self.assertEqual(self.row("r-old")["pending"], 0)
        it = [i for i in self.ns["inbox_items"]()["items"] if i["id"] == "r-old"][0]
        self.assertEqual(it["time"], self.row("r-old")["at"])          # its own time, not the drain's

    def test_rewrite_after_six_hours_is_filed_quietly_with_one_summary(self):
        self.on()
        for n in range(12):                                          # held 7 to 18 hours, the router just came back
            self.seed("r-%02d" % n, (7 + n) * 3600)
        self.ns["router_rewrite"] = verdict("needs_you")
        self.ns["readable_retry_once"]()                             # 10 a pass, like a box draining its backlog
        self.ns["readable_retry_once"]()
        self.assertEqual(self.ntfy.msgs, [])
        with self.ns["readable_db"]() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM updates WHERE pending=1").fetchone()[0], 0)
            drains = db.execute("SELECT * FROM updates WHERE id LIKE 'r-drain-%'").fetchall()
        self.assertEqual(len(drains), 1)                             # at most one summary for the whole backlog
        items = self.ns["inbox_items"]()["items"]
        summary = [i for i in items if i["id"] == drains[0]["id"]][0]
        self.assertEqual(summary["message"], "12 older notifications were filed to your inbox without alerting. Nothing to do.")
        self.assertEqual(summary["priority"], 1)
        held = [i for i in items if i["id"] == "r-00"][0]
        self.assertEqual((held["priority"], held["time"]), (4, self.row("r-00")["at"]))   # still marked as needing you

    def test_stale_backlog_settles_without_the_router(self):
        """Older than 24 hours, also rows parked with a far-off retry time: settled quietly, fallback kept."""
        self.on()
        self.seed("r-parked", 30 * 86400, retry_at=4102444800,
                  result={"verdict": "needs_you", "title": "Mac mini offline", "body": "Offline. What to do: check it."})
        with self.ns["readable_db"]() as db:                         # stored but never rewritten
            db.execute("INSERT INTO updates VALUES (?,?,?,?,?,?,?,?)", ("r-bare", int(time.time()) - 3 * 86400,
                       json.dumps({"topic": "wizard", "title": "Report", "message": "The report is ready."}), "{}", "{}", 1, 0, ""))
        def boom(payload):
            raise AssertionError("router called")
        self.ns["router_rewrite"] = boom
        self.ns["readable_retry_once"]()
        self.assertEqual(self.ntfy.msgs, [])
        self.assertEqual((self.row("r-parked")["pending"], self.row("r-bare")["pending"]), (0, 0))
        titles = {i["id"]: i["title"] for i in self.ns["inbox_items"]()["items"]}
        self.assertEqual(titles["r-bare"], "Report")                 # the readable fallback, in the inbox
        self.assertIn("r-parked", titles)
        self.assertIn("1 older notification was filed", json.loads(self.row([k for k in titles if k.startswith("r-drain-")][0])["raw"])["message"])
        self.assertEqual(json.loads(self.ns["readable_health"]("GET", "", "", {}, b"")[2])["pending"], 0)

    def test_retries_stop_after_ten_failures(self):
        self.on()
        self.seed("r-flaky", 3600, receipt=json.dumps({"attempts": 9}))
        def down(payload):
            raise OSError("router down")
        self.ns["router_rewrite"] = down
        self.ns["readable_retry_once"]()
        row = self.row("r-flaky")
        self.assertEqual((row["pending"], json.loads(row["receipt"])["attempts"]), (0, 10))
        self.assertTrue(self.ns["inbox_items"]()["items"])           # the fallback stays in the inbox

    def test_late_push_says_when_it_happened(self):
        self.on()
        self.seed("r-late", 2 * 3600)
        self.ns["router_rewrite"] = verdict("needs_you")
        self.ns["readable_retry_once"]()
        self.assertEqual(len(self.ntfy.msgs), 1)                     # under 6 hours late: still pushed
        stamp = time.gmtime(self.row("r-late")["at"])
        self.assertTrue(self.ntfy.msgs[0]["message"].endswith("\n\nHappened at %d %s %02d:%02d UTC." % (
            stamp.tm_mday, time.strftime("%b", stamp), stamp.tm_hour, stamp.tm_min)))
        self.ns["router_rewrite"] = verdict("needs_you")
        self.ns["notify"]("Disk 97% full. Approve the new disk.", title="Disk")
        self.assertNotIn("Happened at", self.ntfy.msgs[1]["message"])  # on time: no extra line

    def test_router_call_uses_grant_and_the_declared_feature(self):
        (self.data / "grants.json").write_text(json.dumps({"outgoing": {"slot:connection-router": "g-123"},
                                                           "provider_endpoints": {"slot:connection-router": "http://router:8802/"}}))
        self.assertEqual(self.ns["router_config"](), ("http://router:8802", "g-123"))
        stream = [b'data: {"type":"delta","text":"{\\"verdict\\":"}\n', b"\n", b'data: {"type":"delta","text":"\\"fyi\\"}"}\n', b"\n"]
        with self.assertRaises(ValueError):                         # no done: the text is discarded
            self.ns["read_router_stream"](iter(stream))
        done = [b'data: {"type":"done","provider":"claude","model":"m","tier":"standard","tested_on":"m","chosen":"match"}\n', b"\n"]
        text, receipt = self.ns["read_router_stream"](iter(stream + done))
        self.assertEqual((json.loads(text), receipt["provider"]), ({"verdict": "fyi"}, "claude"))
        md = (ROOT / "wizard.md").read_text()
        self.assertIn("requires:\n  models:\n    readable:\n", md)
        self.assertIn('"/v1/models/%s/run" % READABLE_FEATURE', (ROOT / "mcp" / "readable.py").read_text())
        self.assertEqual(self.ns["READABLE_FEATURE"], "readable")

    def test_publish_through_the_front_is_rewritten(self):
        self.on()
        self.ns["router_rewrite"] = verdict("fyi")
        fn = self.ns["readable_publish_hook"]("POST", "/wizard")
        self.assertIsNotNone(fn)
        self.assertIsNone(self.ns["readable_publish_hook"]("POST", "/v1/webpush"))
        self.assertIsNone(self.ns["readable_publish_hook"]("GET", "/wizard/json"))
        status, _, body = fn("POST", "/wizard", "", {"title": "Hi", "priority": "high"}, b"Something happened")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["pushed"])
        self.assertEqual(self.ntfy.msgs, [])

    def test_copy_shaped_store_keeps_rows_and_unread(self):
        """A synthetic store shaped like the owner-local front's: same rows and unread count after switching."""
        now = int(time.time())
        rows, marks = [], {}
        for n in range(6):                                          # agent notes kept quiet (fyi)
            rows.append(("r-note%d" % n, now - 1000 * n, {"topic": "wizard", "title": "Note %d" % n, "message": "note"},
                         {"verdict": "fyi", "title": "Note %d" % n, "body": "Done. Nothing to do."}, {"id": "r-note%d" % n, "pushed": False}))
            if n % 2:
                marks["r-note%d" % n] = {"read": True}
        for job in ("Backup check", "Daily scan"):                 # cron runs of two jobs, fyi
            for n in range(4):
                uid = "r-%s%d" % (job[:3].lower(), n)
                rows.append((uid, now - 500 * n, {"topic": "cron", "title": job, "message": "ran\n\n0%d Dec 10:00 UTC" % (n + 1), "tags": ["cron", "clock"]},
                             {"verdict": "fyi", "title": job + " ran", "body": "It ran. Nothing to do."}, {"id": uid, "pushed": False}))
        rows.append(("r-noise", now, {"topic": "cron", "title": "Heartbeat", "message": "[SILENT]", "tags": ["cron"]},
                     {"verdict": "noise", "title": "Background update", "body": "Nothing to do."}, {"id": "r-noise", "pushed": False}))
        marks["r-bac0"] = {"read": True}
        marks["r-dai0"] = {"read": True}
        marks["r-dai1"] = {"read": True}
        marks["r-dai2"] = {"read": True}
        marks["r-dai3"] = {"read": True}
        db = sqlite3.connect(self.data / "readable.sqlite3")
        db.execute("CREATE TABLE updates (id TEXT PRIMARY KEY, at INTEGER, raw TEXT, result TEXT, receipt TEXT, pending INTEGER, retry_at INTEGER, sent TEXT)")
        for uid, at, raw, res, sent in rows:
            db.execute("INSERT INTO updates VALUES (?,?,?,?,?,?,?,?)", (uid, at, json.dumps(raw), json.dumps(res), "{}", 0, 0, json.dumps(sent)))
        db.commit(); db.close()
        self.ntfy.msgs = [{"id": "pushed1", "event": "message", "topic": "wizard", "time": now - 50, "title": "Renew the domain",
                           "message": "What to do: renew it.", "priority": 4}]
        (self.data / "inbox.json").write_text(json.dumps(marks))
        before_db = (self.data / "readable.sqlite3").read_bytes()
        self.on()
        d = self.ns["inbox_items"]()
        # 6 notes + 2 job rows + 1 pushed = 9 rows; unread: 3 notes + Backup check (3 unread runs) + the pushed one = 5.
        self.assertEqual((len(d["items"]), d["counts"]["unread"], d["counts"]["needs"]), (9, 5, 1))
        job = next(i for i in d["items"] if i.get("runs") and i["title"].startswith("Backup"))
        self.assertEqual((len(job["runs"]), job["unread_runs"]), (4, 3))
        self.assertEqual((self.data / "readable.sqlite3").read_bytes(), before_db)   # read in place, nothing rewritten
        # Marking a job row marks its runs; marks for store rows survive pruning.
        self.ns["inbox_mark"]([job["id"]], read=True)
        d = self.ns["inbox_items"]()
        self.assertEqual(d["counts"]["unread"], 4)
        self.assertTrue(json.loads((self.data / "inbox.json").read_text())["r-note1"]["read"])
        # The same store with the switch off: the release shows only ntfy, as before, and the store's marks survive
        # pruning (a mark made with the switch off would otherwise drop them three days later).
        self.ns["set_switch"]("readable-inbox", on=False)
        self.assertEqual(len(self.ns["inbox_items"]()["items"]), 1)
        self.ns["inbox_mark"](["pushed1"], read=True)
        later = self.ns["_prune_marks"](json.loads((self.data / "inbox.json").read_text()), time.time() + 5 * 86400)
        self.assertTrue(later["r-note1"]["read"])

    def test_failures_setting_file(self):
        cron = self.data / "cron"
        (cron / "output" / "job1").mkdir(parents=True)
        (cron / "jobs.json").write_text(json.dumps({"jobs": [{"id": "job1", "name": "Backup check"}]}))
        f = cron / "output" / "job1" / "2026-12-01_10-00-00.md"
        f.write_text("# Cron Job: Backup check\n\n**Status:** error\n\n## Error\n\n```\nboom\n```\n")
        old = time.time() - 600
        os.utime(f, (old, old))
        (self.data / "cron-relay-settings.json").write_text(json.dumps({"failures": "off"}))
        state = str(self.data / "cron-relay.json")
        (self.data / "cron-relay.json").write_text(json.dumps({"since": old - 100, "done": []}))
        posted = []
        post = lambda *a: posted.append(a) or True
        self.ns["cron_relay_once"](str(cron), state, post=post)
        self.assertEqual(len(posted), 1)                           # switch off: the file is not read, as before
        (self.data / "cron-relay.json").write_text(json.dumps({"since": old - 100, "done": []}))
        posted.clear()
        self.on()
        r = self.ns["cron_relay_once"](str(cron), state, post=post)
        self.assertEqual((posted, r["skipped"]), ([], 1))
        self.assertIn("job1/2026-12-01_10-00-00.md", json.loads(Path(state).read_text())["done"])   # never re-posted

    def test_relay_posts_go_through_the_rewrite(self):
        self.on()
        self.ns["router_rewrite"] = verdict("fyi")
        self.assertTrue(self.ns["_cron_post"]("Backup check", "All fine\n\n01 Dec 10:00 UTC", 2, ["cron", "clock"]))
        self.assertEqual(self.ntfy.msgs, [])
        def broken(*a, **k):
            raise OSError("engine down")
        self.ns["router_rewrite"] = verdict("needs_you")
        self.ns["http"] = broken
        self.assertTrue(self.ns["_cron_post"]("Disk", "Disk 99% full. Approve the new disk.", 4, ["cron", "warning"]))
        with self.ns["readable_db"]() as db:                     # kept for the retry loop, so the run is not re-posted
            self.assertEqual(db.execute("SELECT COUNT(*) FROM updates WHERE pending=1").fetchone()[0], 1)

    def test_switch_endpoint_is_owner_only(self):
        route = self.ns["switches_route"]
        owner = {"host": "box.tail1.ts.net", "origin": "https://box.tail1.ts.net", "x-wizard-switch": "1",
                 "tailscale-user-login": "owner@example.com", "content-type": "application/json"}
        body = json.dumps({"id": "readable-inbox", "on": True}).encode()
        self.assertEqual(route("POST", dict(owner, host="127.0.0.1:8790", origin="http://127.0.0.1:8790"), body)[0], 403)
        self.assertEqual(route("POST", {k: v for k, v in owner.items() if k != "tailscale-user-login"}, body)[0], 403)
        self.assertEqual(route("POST", dict(owner, authorization="Bearer x"), body)[0], 403)
        names = {"172.18.0.9": "other-app.wizard-link-x--notifications", "172.18.0.1": "boxhost", "10.0.0.5": "boxhost"}
        self.ns["peer_name"] = lambda ip: names.get(ip, "")
        self.ns["_gateway"] = lambda: "172.18.0.1"
        self.assertEqual(route("POST", dict(owner, **{":peer": "172.18.0.9"}), body)[0], 403)   # forged by a container
        self.assertTrue(self.ns["_container_peer"]("172.18.0.9"))
        self.assertFalse(self.ns["_container_peer"]("10.0.0.5"))        # the host under its own name
        self.assertFalse(self.ns["_container_peer"]("172.18.0.1"))
        self.assertEqual(route("POST", owner, json.dumps({"id": "nope", "on": True}).encode())[0], 404)
        status, _, out = route("POST", owner, body)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(out)["switches"][0]["on"])
        self.assertTrue(self.ns["switch_on"]("readable-inbox"))
        self.assertEqual(route("GET", {"host": "box.tail1.ts.net", "sec-fetch-site": "same-origin",
                                       "tailscale-user-login": "owner@example.com"}, b"")[0], 200)


if __name__ == "__main__":
    unittest.main()
