"""Scheduled-job relay: silent runs, failure dedupe, reminders, recovery, quiet jobs, retry, lookback, state."""
import json, os, tempfile, time, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(env=None):
    for k, v in (env or {}).items():
        os.environ[k] = v
    src = "\n".join((ROOT / "mcp" / n).read_text() for n in ("front.py", "tools.py", "minimal_assets.py", "relay.py"))
    ns = {"__name__": "relay_test"}
    exec(compile(src, "front+tools+relay", "exec"), ns)
    for k in (env or {}):
        os.environ.pop(k, None)
    return ns


def run_md(status="ok", response="", error=""):
    t = "# Cron Job: Demo\n\n**Status:** %s\n\n" % status
    if error:
        t += "## Error\n\n```\n%s\n```\n" % error
    if response:
        t += "## Response\n\n%s\n" % response
    return t


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self.cron = self.root / "cron"; (self.cron / "output").mkdir(parents=True)
        (self.cron / "jobs.json").write_text(json.dumps({"jobs": [{"id": "job1", "name": "Backup check"},
                                                                  {"id": "morning", "name": "Morning briefing"}]}))
        self.state = str(self.root / "state.json")
        self.ns = load({"CRON_QUIET_JOBS": "morning"})
        self.posts = []; self.fail_posts = False
        self.t0 = time.time() - 3600

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, title, message, priority, tags):
        if self.fail_posts:
            return False
        self.posts.append((title, message, priority, tags)); return True

    def add(self, job, name, text, t):
        d = self.cron / "output" / job; d.mkdir(exist_ok=True)
        p = d / name; p.write_text(text); os.utime(p, (t, t)); return p

    def run_once(self, now=None):
        return self.ns["cron_relay_once"](str(self.cron), self.state, self.post, now or time.time())

    def test_success_posts_once_with_job_name(self):
        self.add("job1", "2026-10-24_01-00-00.md", run_md(response="All 3 backups fresh."), self.t0)
        self.assertEqual(self.run_once()["sent"], 1)
        self.assertEqual(self.posts[0][0], "Backup check"); self.assertEqual(self.posts[0][2], 2)
        self.assertEqual(self.run_once()["sent"], 0)   # never twice

    def test_silent_runs_post_nothing(self):
        self.add("job1", "a.md", run_md(response="[SILENT]"), self.t0)
        self.add("job1", "b.md", run_md(status="silent"), self.t0 + 1)
        self.assertEqual(self.run_once()["sent"], 0); self.assertEqual(self.posts, [])

    def test_silent_marker_on_its_own_last_or_first_line_posts_nothing(self):
        # Hermes delivers nothing for these (autonomous silence rule); they reached the inbox as unreadable badges.
        for i, r in enumerate(("Already logged; the change is just Unread to Read.\n\n[SILENT]",
                               "Both already logged; watcher recovered.\n\n[SILENT]",
                               "[SILENT]\nNothing new.", "[SILENT] no changes", "silent")):
            self.add("job1", f"s{i}.md", run_md(response=r), self.t0 + i)
        self.assertEqual(self.run_once()["sent"], 0); self.assertEqual(self.posts, [])

    def hermes_doc(self, response, prompt="Check the meter.\n\n---\n\n## Script Output\n\nmeter 1234"):
        # Hermes' own run document (cron/scheduler.py run_job): framed prompt, then the framed response.
        return ("# Cron Job: Backup check\n\n**Job ID:** job1\n**Run Time:** 2026-12-15 04:00:00\n**Schedule:** every 1h\n\n"
                "**Prompt Characters:** %d\n## Prompt\n\n%s\n\n**Response Characters:** %d\n## Response\n\n%s\n"
                % (len(prompt), prompt, len(response), response))

    def test_empty_agent_turn_posts_nothing(self):
        # Issue 65: Hermes logs an empty turn as "(No response generated)" and delivers nothing; nor may the inbox.
        for i, r in enumerate(("(No response generated)", "", "  (No response generated)  \n", "\n\n")):
            self.add("job1", f"e{i}.md", self.hermes_doc(r), self.t0 + i)
        self.assertEqual(self.run_once(), {"sent": 0, "skipped": 4}); self.assertEqual(self.posts, [])
        self.add("job1", "real.md", self.hermes_doc("Meter reading 1234 kWh."), self.t0 + 10)
        self.assertEqual(self.run_once()["sent"], 1)
        self.assertEqual(self.posts[0][1].split("\n\n")[0], "Meter reading 1234 kWh.")

    def test_success_arrives_read_unless_it_needs_the_owner(self):
        # Issue 65: a success is kept as read history; a failure or a "needs you" reply is a new unread item.
        self.add("job1", "ok.md", self.hermes_doc("Hourly run finished: nothing needs James. Nothing needed from you."), self.t0)
        self.add("job1", "need.md", self.hermes_doc("The card expired: needs you to approve the renewal."), self.t0 + 1)
        self.add("job1", "bad.md", run_md(status="error", error="disk full"), self.t0 + 2)
        self.run_once()
        tags = {m[:12]: t for _, m, _, t in self.posts}
        self.assertIn("history", tags["Hourly run f"])
        self.assertNotIn("history", tags["The card exp"]); self.assertNotIn("history", tags["disk full\n\n1"])
        ns = self.ns
        msgs = [{"id": "a%d" % i, "time": i, "title": t, "message": m, "priority": pr, "tags": tg}
                for i, (t, m, pr, tg) in enumerate(self.posts)]
        ns["_messages"] = lambda since="all": list(msgs)
        ns["STATE_FILE"] = str(self.root / "inbox.json")
        items = {i["message"][:12]: i for i in ns["inbox_items"]()["items"]}
        self.assertTrue(items["Hourly run f"]["read"])
        self.assertFalse(items["The card exp"]["read"]); self.assertFalse(items["disk full\n\n1"]["read"])
        self.assertEqual(ns["inbox_items"]()["counts"]["unread"], 2)
        ns["inbox_mark"](["a0"], read=False)            # the owner can still mark it unread
        self.assertEqual(ns["inbox_items"]()["counts"]["unread"], 3)

    def test_nothing_needed_receipts_are_read_history_not_failures(self):
        # Issue 65: a receipt that says nothing is needed is a plain success, whatever words it denies.
        for i, r in enumerate(("Backup done. No action required.", "All good today. Nothing needs you today.",
                               "Swept 12 messages. Nothing needed from you.", "No errors or failures today.",
                               "Errors: 0, warnings: 2", "Nothing here needs your attention.", "No further action needed.",
                               "0 failed, 12 ok", "Ran error-free.", "Nothing failed.")):
            self.add("job1", f"ok{i}.md", self.hermes_doc(r), self.t0 + i)
        self.assertEqual(self.run_once()["sent"], 10)
        self.assertEqual({(t, p, "history" in tg) for t, _, p, tg in self.posts}, {("Backup check", 2, True)})

    def test_real_failures_keep_failing(self):
        for i, r in enumerate(("No connection, backup failed", "Couldn't log in to the bank: authentication failed",
                               "Sync not completed: 3 errors", "Index is stale since Monday")):
            self.add("job1", f"f{i}.md", self.hermes_doc(r), self.t0 + i * 60)
        self.run_once()
        self.assertEqual([(t, p) for t, _, p, _ in self.posts], [("Failed: Backup check", 4)] * 4)

    def test_run_that_needs_the_owner_is_unread_but_not_a_failure(self):
        cases = {"n0.md": "Needs you: the invoice from Acme must be approved by you today.",
                 "n1.md": "Payment pending. Action required: approve it.",
                 "n2.md": "[NEEDS_YOU]\nRenew the passport by Friday.", "n3.md": "Report written.\n\n[NEEDS_YOU]"}
        for i, (fn, r) in enumerate(sorted(cases.items())):
            self.add("job1", fn, self.hermes_doc(r), self.t0 + i)
        self.run_once()
        self.assertEqual([(t, p, tg) for t, _, p, tg in self.posts], [("Backup check", 4, ["cron", "bell"])] * 4)
        self.assertEqual(self.posts[2][1].split("\n\n")[0], "Renew the passport by Friday.")   # marker taken out
        self.assertEqual(self.posts[3][1].split("\n\n")[0], "Report written.")

    def test_needs_the_owner_reaches_him_with_a_responder_and_in_a_quiet_job(self):
        self.responder_box()
        self.add("job1", "1.md", self.hermes_doc("Needs you: approve the renewal."), self.t0)
        self.add("morning", "2.md", self.hermes_doc("[NEEDS_YOU] Pick a date for the dentist."), self.t0 + 1)
        self.add("morning", "3.md", self.hermes_doc("Your briefing is ready. Nothing needs you."), self.t0 + 2)
        self.run_once()
        self.assertEqual([(t, p) for t, _, p, _ in self.posts], [("Backup check", 4), ("Morning briefing", 4)])
        self.assertEqual(self.openf(), {})              # not queued as a failure for the agent

    def test_failed_run_with_empty_reply_still_alerts(self):
        for i, r in enumerate(("", "(No response generated)")):
            self.add("job1", f"f{i}.md", run_md(status="failed", response="x").replace("x", r), self.t0 + i * 600)
        self.run_once()
        self.assertEqual([(t, m.split("\n\n")[0]) for t, m, _, _ in self.posts], [("Failed: Backup check", "The job failed.")])
        self.add("job1", "g.md", self.hermes_doc("").replace("**Job ID:**", "## Error\n\n```\nboom\n```\n\n**Job ID:**"), self.t0 + 1200)
        self.run_once()
        self.assertEqual(self.posts[-1][:2][0], "Failed: Backup check"); self.assertIn("boom", self.posts[-1][1])

    def test_marker_mid_sentence_still_posts(self):
        self.add("job1", "m.md", run_md(response="Buyer asked whether to stay [SILENT] on price; reply drafted."), self.t0)
        self.assertEqual(self.run_once()["sent"], 1)

    def test_same_failure_quiet_for_a_day_then_reminds(self):
        self.add("job1", "1.md", run_md(status="error", error="disk full"), self.t0)
        self.add("job1", "2.md", run_md(status="error", error="disk full"), self.t0 + 600)
        self.run_once()
        self.assertEqual(len(self.posts), 1); self.assertTrue(self.posts[0][0].startswith("Failed: "))
        self.assertEqual(self.posts[0][2], 4)
        self.add("job1", "3.md", run_md(status="error", error="disk full"), self.t0 + 86400 + 60)
        self.run_once(now=self.t0 + 86400 + 120)
        self.assertEqual(len(self.posts), 2)          # daily safety reminder

    def test_changed_error_and_recurrence_alert(self):
        self.add("job1", "1.md", run_md(status="error", error="disk full"), self.t0)
        self.add("job1", "2.md", run_md(status="error", error="network down"), self.t0 + 60)
        self.add("job1", "3.md", run_md(response="All good now."), self.t0 + 120)
        self.add("job1", "4.md", run_md(status="error", error="disk full"), self.t0 + 180)
        self.run_once()
        self.assertEqual([p[0] for p in self.posts],
                         ["Failed: Backup check", "Failed: Backup check", "Backup check", "Failed: Backup check"])

    def test_dated_outcomes_are_not_merged(self):
        self.add("job1", "1.md", run_md(response="Report for 23 Oct: 4 items."), self.t0)
        self.add("job1", "2.md", run_md(response="Report for 24 Oct: 4 items."), self.t0 + 60)
        self.run_once(); self.assertEqual(len(self.posts), 2)

    def test_quiet_job_success_is_badge_only_but_failure_alerts(self):
        self.add("morning", "2026-10-24_02-00-00.md", run_md(response="Your briefing is ready."), self.t0)
        self.run_once(); self.assertEqual(self.posts, [])
        st = json.loads(Path(self.state).read_text()); self.assertIn("2026-10-24", st["quiet_days"])
        self.add("morning", "2026-10-25_02-00-00.md", run_md(status="error", error="model timeout"), self.t0 + 60)
        self.run_once(); self.assertEqual(self.posts[0][0], "Failed: Morning briefing")

    def test_quiet_by_name(self):
        ns = load({"CRON_QUIET_JOBS": "Backup Check"})
        self.add("job1", "1.md", run_md(response="fine"), self.t0)
        ns["cron_relay_once"](str(self.cron), self.state, self.post, time.time()); self.assertEqual(self.posts, [])

    def test_failed_post_is_retried_and_keeps_fingerprint(self):
        self.add("job1", "1.md", run_md(status="error", error="disk full"), self.t0)
        self.fail_posts = True; self.assertEqual(self.run_once()["sent"], 0)
        st = json.loads(Path(self.state).read_text())
        self.assertEqual(st["done"], []); self.assertNotIn("job1", st["failure_alerts"])
        self.fail_posts = False; self.assertEqual(self.run_once()["sent"], 1)

    def test_first_pass_ignores_old_history_and_fresh_files(self):
        self.add("job1", "old.md", run_md(response="ancient"), time.time() - 3 * 86400)
        self.add("job1", "writing.md", run_md(response="half written"), time.time() - 2)
        self.assertEqual(self.run_once()["sent"], 0)
        self.assertEqual(self.run_once(now=time.time() + 60)["sent"], 1)   # the fresh one, once it settled

    def test_no_cron_folder_is_reported_not_raised(self):
        r = self.ns["cron_relay_once"](str(self.root / "nope"), self.state, self.post)
        self.assertIn("off", r)

    def test_reads_existing_state_from_the_old_host_script(self):
        p = self.add("job1", "1.md", run_md(response="done"), self.t0)
        Path(self.state).write_text(json.dumps({"since": self.t0 - 10, "done": ["job1/1.md"], "failure_alerts": {}}))
        self.assertEqual(self.run_once()["sent"], 0)

    # ---- failures go to the agent's responder ----
    def responder_box(self):
        (self.cron / "jobs.json").write_text(json.dumps({"jobs": [
            {"id": "job1", "name": "Backup check"}, {"id": "morning", "name": "Morning briefing"},
            {"id": "resp", "name": "Failure responder", "enabled": True}]}))

    def openf(self):
        p = self.root / "cron-failures.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def test_without_responder_failures_still_post(self):
        self.add("job1", "1.md", run_md(status="error", error="disk full"), self.t0)
        self.run_once(); self.assertEqual(self.posts[0][0], "Failed: Backup check")
        self.assertFalse((self.root / "cron-failures.json").exists())

    def test_with_responder_failures_are_queued_not_posted(self):
        self.responder_box()
        self.add("job1", "1.md", run_md(status="error", error="disk full"), self.t0)
        self.add("job1", "2.md", run_md(response="Standby has not synced for 8 hours (last error: low disk)"), self.t0 + 60)
        self.add("job1", "3.md", run_md(response="Failed again: standby 10 hours"), self.t0 + 120)
        self.run_once()
        self.assertEqual(self.posts, [])
        o = self.openf()["job1"]; self.assertEqual(o["runs"], 3); self.assertIn("10 hours", o["body"])
        self.assertEqual(o["first_seen"], self.t0)

    def test_success_closes_the_open_failure_and_still_posts_success(self):
        self.responder_box()
        self.add("job1", "1.md", run_md(status="error", error="disk full"), self.t0)
        self.run_once(); self.assertIn("job1", self.openf())
        self.add("job1", "2.md", run_md(response="All 3 backups fresh."), self.t0 + 60)
        self.run_once(now=self.t0 + 200)
        self.assertNotIn("job1", self.openf()); self.assertEqual([p[0] for p in self.posts], ["Backup check"])

    def test_silent_success_closes_too(self):
        self.responder_box()
        self.add("job1", "1.md", run_md(status="error", error="disk full"), self.t0)
        self.add("job1", "2.md", run_md(response="[SILENT]"), self.t0 + 60)
        self.run_once(); self.assertEqual(self.openf(), {}); self.assertEqual(self.posts, [])

    def test_responder_output_and_failures_always_post(self):
        self.responder_box()
        self.add("resp", "1.md", run_md(response="Needs you: add Codex credits. Failed to fix."), self.t0)
        self.add("resp", "2.md", run_md(status="error", error="provider down"), self.t0 + 60)
        self.run_once()
        self.assertEqual([(p[0], p[2]) for p in self.posts], [("Failure responder", 4), ("Failed: Failure responder", 4)])
        self.assertEqual(self.openf(), {})

    def test_escalates_once_after_a_day_unless_acknowledged(self):
        self.responder_box()
        t = time.time() - 30 * 3600
        self.add("job1", "1.md", run_md(status="error", error="disk full"), t)
        self.run_once(now=t + 3600); self.assertEqual(self.posts, [])
        self.run_once(now=t + 25 * 3600)
        self.assertEqual(len(self.posts), 1); self.assertTrue(self.posts[0][0].startswith("Still failing: Backup check"))
        self.run_once(now=t + 50 * 3600); self.assertEqual(len(self.posts), 1)   # once per episode

    def test_acknowledged_failure_never_escalates(self):
        self.responder_box()
        t = time.time() - 30 * 3600
        self.add("job1", "1.md", run_md(status="error", error="disk full"), t)
        self.run_once(now=t + 3600)
        (self.root / "cron-failures-ack.json").write_text(json.dumps({"job1": t}))
        self.run_once(now=t + 25 * 3600); self.assertEqual(self.posts, [])

    def test_owner_mode_overrides_responder(self):
        self.responder_box(); ns = load({"CRON_FAILURES": "owner"})
        self.add("job1", "1.md", run_md(status="error", error="disk full"), self.t0)
        ns["cron_relay_once"](str(self.cron), self.state, self.post, time.time())
        self.assertEqual(self.posts[0][0], "Failed: Backup check")

    def test_paused_responder_means_owner_gets_failures(self):
        (self.cron / "jobs.json").write_text(json.dumps({"jobs": [{"id": "job1", "name": "Backup check"},
                                                                  {"id": "resp", "name": "Failure responder", "enabled": False}]}))
        self.add("job1", "1.md", run_md(status="error", error="disk full"), self.t0)
        self.run_once(); self.assertEqual(self.posts[0][0], "Failed: Backup check")

    def test_job_apps_tag_posts_with_their_app(self):
        ns = load({"CRON_JOB_APPS": "job1=backup, Morning briefing = morning-report, bad=Not An Id"})
        self.assertEqual(ns["CRON_JOB_APPS"], {"job1": "backup", "morning briefing": "morning-report"})
        self.add("job1", "2026-10-24_01-00-00.md", run_md(response="All 3 backups fresh."), self.t0)
        self.add("other", "2026-10-24_01-00-00.md", run_md(response="Something of the agent's own."), self.t0)
        self.add("morning", "2026-10-24_02-00-00.md", run_md(status="failed", error="boom"), self.t0)
        ns["cron_relay_once"](str(self.cron), self.state, self.post, time.time())
        tags = {p[0]: p[3] for p in self.posts}
        self.assertEqual(tags["Backup check"], ["cron", "clock", "app:backup", "history"])
        self.assertEqual(tags["Demo"], ["cron", "clock", "history"])                       # unlisted: the agent's own
        self.assertEqual(tags["Failed: Morning briefing"], ["cron", "warning", "app:morning-report"])  # by name

    def test_escalation_keeps_the_app_tag(self):
        ns = load({"CRON_JOB_APPS": "job1=backup", "CRON_FAILURES": "agent"})
        now = time.time()
        self.add("job1", "2026-10-24_01-00-00.md", run_md(status="failed", error="disk full"), now - 3600 * 30)
        st = self.root / "state.json"; st.write_text(json.dumps({"since": now - 3600 * 40, "done": []}))
        ns["cron_relay_once"](str(self.cron), self.state, self.post, now)
        self.assertEqual([p[0] for p in self.posts], ["Still failing: Backup check"])
        self.assertIn("app:backup", self.posts[0][3])

    def test_item_app_and_route(self):
        ns = self.ns
        self.assertEqual(ns["item_app"](["cron", "app:sniper"]), "sniper")
        self.assertEqual(ns["item_app"](["app:Bad Id", "cron"]), "")
        self.assertEqual(ns["item_route_id"]({"tags": ["cron", "app:sniper"], "priority": 2}), "sniper")
        # needs you: follows Notifications' own choice, like System notices do
        self.assertEqual(ns["item_route_id"]({"tags": ["cron", "app:sniper"], "priority": 4}), "notifications")
        self.assertEqual(ns["item_route_id"]({"tags": ["cron"], "priority": 2}), "notifications")

    def test_notify_app_param_tags_the_post(self):
        ns = self.ns; sent = []
        ns["REQUEST"].set({})
        ns["http"] = lambda m, path, body=None, headers=None, timeout=0: (sent.append(json.loads(body)) or (200, b'{"id":"x"}'))
        ns["notify"].__globals__["http"] = ns["http"]
        ns["notify"]("Aree replied", title="Aree", app="second-hand", tags="wave,app:spoof")
        self.assertEqual(sent[-1]["tags"], ["wave", "app:second-hand"])
        ns["notify"]("plain")
        self.assertNotIn("tags", sent[-1])
        with self.assertRaises(ValueError):
            ns["notify"]("x", app="../etc")

    def test_trusted_job_reply_mentioning_failures_is_not_a_failure(self):
        cs = load({"CRON_TRUSTED_JOBS": "rev1"})["cron_summarize"]
        ok = run_md(response='I passed #524 ("failed updates file a bug"); #528 reports failed OS updates.')
        self.assertEqual(cs(ok, "rev1")[0], False)
        self.assertEqual(cs(ok, "job1")[0], True)            # untrusted jobs keep the keyword rule
        self.assertEqual(cs(run_md(response="[CRON_FAILURE]\nchild crashed"), "rev1")[0], True)
        self.assertEqual(cs(run_md(status="failed", response="it broke"), "rev1")[0], True)

    def test_compose_is_generated_and_has_no_dollar_in_front(self):
        self.assertNotIn("$", (ROOT / "mcp" / "relay.py").read_text())


if __name__ == "__main__":
    unittest.main()


class NoChangeMarker(unittest.TestCase):
    def test_no_change_is_silent(self):
        R = load()
        self.assertTrue(R["cron_silent"]("Last message is from Miguel.\n\nNO_CHANGE  14 Nov 11:21 UTC".split("  14")[0]))
        self.assertTrue(R["cron_silent"]("NO_CHANGE"))
        self.assertIsNone(R["cron_summarize"](run_md(response="Nothing needs a draft.\n\nNO_CHANGE")))
        self.assertFalse(R["cron_silent"]("Drafted a reply to the car-rental chat."))
