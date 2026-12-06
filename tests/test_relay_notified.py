"""Issue 39: a scheduled run that already told the owner with notify is not posted again by the relay.

The agent's wizard-os Hermes plugin notes each notify call a scheduled run made in
<cron>/wizard-notified/<job id>.jsonl (by that run's own job id); the relay reads those notes."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from test_relay import load, run_md


class NotifiedRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self.cron = self.root / "cron"; (self.cron / "output").mkdir(parents=True)
        (self.cron / "jobs.json").write_text(json.dumps({"jobs": [
            {"id": "watch1", "name": "Mac freeze hotfix watch"}, {"id": "digest", "name": "Daily digest"},
            {"id": "sniper", "name": "Sniper", "no_agent": True}]}))
        self.state = str(self.root / "state.json")
        self.ns = load({})
        self.posts = []
        self.t0 = time.time() - 3600

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, title, message, priority, tags):
        self.posts.append((title, message, priority, tags)); return True

    def add(self, job, name, text, t):
        d = self.cron / "output" / job; d.mkdir(exist_ok=True)
        p = d / name; p.write_text(text); os.utime(p, (t, t)); return p

    def note(self, job, *times):
        d = self.cron / "wizard-notified"; d.mkdir(exist_ok=True)
        with open(d / (job + ".jsonl"), "a") as f:
            for at in times:
                f.write(json.dumps({"at": at, "session": "cron_%s_20261206_052400" % job}) + "\n")

    def run_once(self):
        return self.ns["cron_relay_once"](str(self.cron), self.state, self.post, time.time())

    def titles(self):
        return [p[0] for p in self.posts]

    def test_run_that_called_notify_is_not_posted_again(self):
        self.note("watch1", self.t0 - 30)                      # notify during the run, before its file was written
        self.add("watch1", "2026-12-06_05-28-00.md", run_md(response="Status changed; owner notified."), self.t0)
        self.assertEqual(self.run_once(), {"sent": 0, "skipped": 1})
        self.assertEqual(self.posts, [])

    def test_other_runs_of_the_same_job_still_post(self):
        self.add("watch1", "2026-12-06_05-13-00.md", run_md(response="No change yet, checked 3 feeds."), self.t0 - 900)
        self.note("watch1", self.t0 - 30)                      # only the second run notified
        self.add("watch1", "2026-12-06_05-28-00.md", run_md(response="Release watch: v3.0 found, alerted."), self.t0)
        self.add("watch1", "2026-12-06_05-43-00.md", run_md(response="Nothing new on the release page."), self.t0 + 900)
        self.run_once()
        self.assertEqual(len(self.posts), 2)
        self.assertIn("No change yet", self.posts[0][1]); self.assertIn("Nothing new", self.posts[1][1])

    def test_a_note_from_another_job_never_silences_a_run(self):
        self.note("watch1", self.t0 - 30)
        self.add("digest", "2026-12-06_05-28-00.md", run_md(response="Sales report: 12 orders."), self.t0)
        self.run_once()
        self.assertEqual(self.titles(), ["Daily digest"])

    def test_failure_still_follows_the_failure_rules(self):
        self.note("watch1", self.t0 - 30)
        self.add("watch1", "2026-12-06_05-28-00.md", run_md(status="error", error="model timeout"), self.t0)
        self.run_once()
        self.assertEqual(self.titles(), ["Failed: Mac freeze hotfix watch"])

    def test_silent_quiet_tagging_and_script_jobs_unchanged(self):
        ns = load({"CRON_QUIET_JOBS": "digest", "CRON_JOB_APPS": "sniper=sniper"})
        self.add("digest", "a.md", run_md(response="Your digest is ready."), self.t0)
        self.add("watch1", "b.md", run_md(response="[SILENT]"), self.t0)
        self.add("sniper", "c.md", "# Cron Job: Sniper\n\n**Mode:** no_agent\n\n---\n\n2 new listings under 400\n", self.t0)
        ns["cron_relay_once"](str(self.cron), self.state, self.post, time.time())
        self.assertEqual(self.titles(), ["Sniper"]); self.assertIn("app:sniper", self.posts[0][3])

    def test_no_notes_folder_posts_as_before(self):
        self.add("watch1", "2026-12-06_05-28-00.md", run_md(response="Mac app updated."), self.t0)
        self.run_once()
        self.assertEqual(self.titles(), ["Mac freeze hotfix watch"])

    def test_old_and_broken_notes_are_ignored(self):
        d = self.cron / "wizard-notified"; d.mkdir()
        (d / "watch1.jsonl").write_text("not json\n{\"at\": \"x\"}\n" + json.dumps({"at": self.t0 - 2 * 86400}) + "\n")
        (d / "..jsonl").write_text(json.dumps({"at": self.t0}) + "\n")
        self.add("watch1", "2026-12-06_05-28-00.md", run_md(response="Mac app updated."), self.t0)
        self.run_once()
        self.assertEqual(self.titles(), ["Mac freeze hotfix watch"])


if __name__ == "__main__":
    unittest.main()
