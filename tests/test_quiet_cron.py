"""Quiet successes (switch notifications:quiet-cron-successes, issue 66): a successful scheduled run reaches the
unread inbox only when it says the owner must act; other successes are kept as read history. Off = as before."""
import json, os, tempfile, time, unittest
from pathlib import Path

from test_relay import load, run_md


class QuietCronTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self.cron = self.root / "cron"; (self.cron / "output").mkdir(parents=True)
        (self.cron / "jobs.json").write_text(json.dumps({"jobs": [{"id": "job1", "name": "Hourly check"},
                                                                  {"id": "morning", "name": "Morning briefing"}]}))
        self.state = str(self.root / "state.json")
        os.environ["WIZARD_SWITCHES_DIR"] = str(self.root)
        self.ns = load({"CRON_QUIET_JOBS": "morning"})
        self.posts, self.kept = [], []
        self.t0 = time.time() - 3600

    def tearDown(self):
        os.environ.pop("WIZARD_SWITCHES_DIR", None)
        self.tmp.cleanup()

    def on(self):
        self.ns["set_switch"]("quiet-cron-successes", on=True)

    def post(self, title, message, priority, tags):
        self.posts.append((title, message, priority, tags)); return True

    def keep(self, title, message, tags):
        self.kept.append((title, message, tags)); return True

    def add(self, job, name, text, t):
        d = self.cron / "output" / job; d.mkdir(exist_ok=True)
        p = d / name; p.write_text(text); os.utime(p, (t, t)); return p

    def run_once(self, ns=None):
        return (ns or self.ns)["cron_relay_once"](str(self.cron), self.state, self.post, time.time(), self.keep)

    def receipts(self):
        for i, r in enumerate(("Meter snapshot ok", "Inbox triaged. Nothing needed from you.",
                               "Hourly run finished: nothing needs James", "Posted the summary in the Sales thread.")):
            self.add("job1", "s%d.md" % i, run_md(response=r), self.t0 + i)

    def test_switch_is_declared_off_and_linked(self):
        sw = next(s for s in self.ns["switches_doc"]()["switches"] if s["id"] == "quiet-cron-successes")
        self.assertFalse(sw["default"]); self.assertFalse(sw["on"]); self.assertNotIn("cloud", sw)
        self.assertEqual(sw["issues"], ["humanitylabs-org/notifications#66"])

    def test_off_posts_every_success_as_before(self):
        self.receipts()
        r = self.run_once()
        self.assertEqual(r, {"sent": 4, "skipped": 0}); self.assertEqual(self.kept, [])
        self.assertEqual({p[2] for p in self.posts}, {2})

    def test_off_marker_changes_nothing(self):
        self.add("job1", "a.md", run_md(response="[NEEDS_YOU]\nApprove the invoice."), self.t0)
        self.run_once()
        self.assertEqual(self.posts[0][1].split("\n")[0], "[NEEDS_YOU]")

    def test_on_success_receipts_are_kept_read_not_posted(self):
        self.on(); self.receipts()
        r = self.run_once()
        self.assertEqual((r["sent"], r["kept"]), (0, 4)); self.assertEqual(self.posts, [])
        self.assertEqual(self.kept[0][0], "Hourly check"); self.assertEqual(self.kept[0][2], ["cron", "clock"])
        self.assertEqual(self.run_once()["kept"], 0)        # never twice

    def test_on_marked_run_reaches_the_owner_as_needs_you(self):
        self.on()
        self.add("job1", "a.md", run_md(response="[NEEDS_YOU] Approve the 40 EUR invoice from Hetzner."), self.t0)
        self.add("job1", "b.md", run_md(response="Car rental asks for a pickup time.\n\n[NEEDS YOU]"), self.t0 + 1)
        self.add("job1", "c.md", run_md(status="needs_you", response="Sign the lease today."), self.t0 + 2)
        self.run_once()
        self.assertEqual([(p[0], p[2], p[1].split("\n")[0]) for p in self.posts],
                         [("Hourly check", 4, "Approve the 40 EUR invoice from Hetzner."),
                          ("Hourly check", 4, "Car rental asks for a pickup time."),
                          ("Hourly check", 4, "Sign the lease today.")])
        self.assertTrue(all("bell" in p[3] for p in self.posts)); self.assertEqual(self.kept, [])

    def test_on_denied_words_are_kept_not_failed(self):
        # The tester's receipt: these came in as "Failed: ..." (and with a responder, escalated as "Still failing").
        self.on()
        for i, r in enumerate(("Daily sweep done. Nothing needs you today.",
                               "Feeds checked, 3 new posts saved. No action required.", "All good. 0 errors.",
                               "Backups fresh; no failures, nothing stale.", "Checked mail: nothing needs your attention.",
                               "Sweep done. Doesn't need your approval.", "Inbox checked; nothing failed.",
                               "Hourly run: no new errors. The owner needs nothing.")):
            self.add("job1", "d%d.md" % i, run_md(response=r), self.t0 + i)
        r = self.run_once()
        self.assertEqual(self.posts, []); self.assertEqual(r["kept"], 8)

    def test_on_real_failures_with_a_negation_earlier_stay_failures(self):
        self.on()
        for i, r in enumerate(("Couldn't log in to the bank: authentication failed",
                               "No connection, backup failed", "Sync not completed: 3 errors",
                               "0 errors on mail, but the backup failed", "Feed is stale since Monday")):
            self.add("job1", "f%d.md" % i, run_md(response=r), self.t0 + i)
        self.run_once()
        self.assertEqual([(p[0], p[2]) for p in self.posts], [("Failed: Hourly check", 4)] * 5)

    def test_on_a_quiet_job_that_needs_the_owner_still_reaches_him(self):
        self.on()
        self.add("morning", "m.md", run_md(response="Good morning."), self.t0)
        self.add("morning", "n.md", run_md(response="[NEEDS_YOU]\nYour flight moved to 7:05; confirm the new seat."), self.t0 + 1)
        self.add("morning", "o.md", run_md(response="Action required: renew the passport."), self.t0 + 2)
        self.run_once()
        self.assertEqual([(p[0], p[2]) for p in self.posts], [("Morning briefing", 4)] * 2)
        self.assertEqual(self.kept, [])

    def test_on_only_explicit_signals_reach_the_owner(self):
        # An opening heading asks for him; words elsewhere are not guessed at (the Rethink of issue 66).
        self.on()
        self.add("job1", "a.md", run_md(response="Action required: renew the domain before Friday."), self.t0)
        self.add("job1", "b.md", run_md(response="**Needs your approval:** the 40 EUR invoice."), self.t0 + 1)
        self.add("job1", "c.md", run_md(response="Backup failed: disk full."), self.t0 + 2)
        self.add("job1", "d.md", run_md(response="Swept mail. Nobody said action required or needs you."), self.t0 + 3)
        self.run_once()
        self.assertEqual([(p[0], p[2], p[3][1]) for p in self.posts],
                         [("Hourly check", 4, "bell"), ("Hourly check", 4, "bell"), ("Failed: Hourly check", 4, "warning")])
        self.assertEqual(len(self.kept), 1)

    def test_on_denied_words_never_reach_the_responder_lane(self):
        (self.cron / "jobs.json").write_text(json.dumps({"jobs": [{"id": "job1", "name": "Daily sweep"},
                                                                  {"id": "resp", "name": "Failure responder"}]}))
        self.on()
        self.add("job1", "a.md", run_md(response="Daily sweep done. Nothing needs you today."), self.t0)
        self.run_once()
        self.assertEqual(json.loads((self.root / "cron-failures.json").read_text()), {})
        self.assertEqual((self.posts, len(self.kept)), ([], 1))

    def test_off_keyword_rule_is_unchanged(self):
        R = self.ns
        self.assertTrue(R["cron_summarize"](run_md(response="Daily sweep done. Nothing needs you today."))[0])
        self.assertFalse(R["cron_summarize"](run_md(response="Daily sweep done. Nothing needs you today."), quiet=True)[0])

    def test_on_marker_mid_sentence_is_just_words(self):
        self.on()
        self.add("job1", "a.md", run_md(response="Checked; nobody wrote [NEEDS_YOU] anywhere today."), self.t0)
        self.run_once()
        self.assertEqual(self.posts, []); self.assertEqual(len(self.kept), 1)

    def test_on_failures_post_as_before(self):
        self.on()
        self.add("job1", "f.md", run_md(status="error", error="disk full"), self.t0)
        self.add("job1", "g.md", run_md(status="error", error="[NEEDS_YOU] disk full"), self.t0 + 1)
        self.run_once()
        self.assertEqual([(p[0], p[2]) for p in self.posts], [("Failed: Hourly check", 4)] * 2)
        self.assertEqual(self.kept, [])

    def test_on_failures_still_go_to_the_responder(self):
        (self.cron / "jobs.json").write_text(json.dumps({"jobs": [{"id": "job1", "name": "Hourly check"},
                                                                  {"id": "resp", "name": "Failure responder"}]}))
        self.on()
        self.add("job1", "f.md", run_md(status="error", error="disk full"), self.t0)
        self.add("resp", "r.md", run_md(response="Fixed the disk; nothing needed."), self.t0 + 1)
        self.run_once()
        self.assertEqual([p[0] for p in self.posts], ["Failure responder"])      # the responder always speaks
        self.assertIn("job1", json.loads((self.root / "cron-failures.json").read_text()))
        # a marked success of the failing job reaches the owner and closes the agent's open failure
        self.add("job1", "n.md", run_md(response="[NEEDS_YOU]\nThe disk is full of your videos; pick what to delete."), self.t0 + 2)
        self.run_once()
        self.assertEqual(self.posts[-1][:3:2], ("Hourly check", 4))
        self.assertNotIn("job1", json.loads((self.root / "cron-failures.json").read_text()))

    def test_on_quiet_jobs_and_silent_runs_stay_out(self):
        self.on()
        self.add("morning", "m.md", run_md(response="Good morning."), self.t0)
        self.add("job1", "s.md", run_md(response="[SILENT]"), self.t0 + 1)
        self.run_once()
        self.assertEqual((self.posts, self.kept), ([], []))

    def test_keep_failure_is_retried(self):
        self.on(); self.add("job1", "a.md", run_md(response="ok"), self.t0)
        r = self.ns["cron_relay_once"](str(self.cron), self.state, self.post, time.time(), lambda *a: False)
        self.assertEqual(r["kept"], 0)
        self.assertEqual(self.run_once()["kept"], 1)

    def test_keep_read_publishes_min_priority_and_marks_read(self):
        os.environ["INBOX_STATE"] = str(self.root / "inbox.json")
        try:
            ns = load()
        finally:
            os.environ.pop("INBOX_STATE", None)
        calls = []
        ns["http"] = lambda method, path, body=None, headers=None, timeout=0: (calls.append(json.loads(body)) or (200, b'{"id":"abc123"}'))
        self.assertTrue(ns["_cron_keep_read"]("Hourly check", "ok", ["cron", "clock"]))
        self.assertEqual((calls[0]["priority"], calls[0]["topic"]), (1, "cron"))
        self.assertTrue(json.loads((self.root / "inbox.json").read_text())["abc123"]["read"])


if __name__ == "__main__":
    unittest.main()
