"""Alert self-check (switch notifications:alerts-self-check, wizard-agent-service issue 940): a "needs you" alert is
checked by the owner's agent before it reaches the inbox or the phone, and again when it is opened or replayed."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from test_readable import FakeNtfy, verdict

ROOT = Path(__file__).resolve().parent.parent
PARTS = ("front.py", "tools.py", "minimal_assets.py", "relay.py", "phone.py", "readable.py", "selfcheck.py")

# James's Inbox on 13 Dec 2026: five stale alerts (the agent archives each) and one real blocker.
JAMES_13_DEC = [
    ("Firecrawl credits running low", "Firecrawl has used 4900 of 5000 credits. What to do: top up credits.",
     "Checked 13 Dec: Firecrawl has 5113/5000 credits; this warning was from the last billing period.", "stale"),
    ("Manager app update needs your decision", "Wizard App Manager 0.8.31 is ready. Approve the update.",
     "Checked 13 Dec: App Manager is already on 0.8.31; the decision was made on 12 Nov.", "resolved"),
    ("Code backed up, approval needed", "The code backup finished. Approve the new backup target.",
     "Checked 13 Dec: the backup target was approved on 12 Nov; nothing waits.", "resolved"),
    ("New Google flag needs redeploy", "A new Google flag needs a redeploy.",
     "Checked 13 Dec: today's custody check found nothing to redeploy.", "stale"),
    ("GitHub roundup stuck", "The GitHub roundup job has not finished for 3 hours.",
     "Checked 13 Dec: the GitHub roundup ran fine at 08:00 today.", "fixed"),
]


def load(data):
    env = {"INBOX_STATE": str(data / "inbox.json"), "INBOX_TOPICS": "wizard,cron", "WIZARD_GRANTS_FILE": str(data / "grants.json")}
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        ns: dict = {"__name__": "selfcheck_test"}
        exec(compile("\n\n".join((ROOT / "mcp" / n).read_text() for n in PARTS), "notifications", "exec"), ns)
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return ns


class AlertSelfCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.ns = load(self.data)
        self.ntfy = FakeNtfy()
        self.ns["http"] = self.ntfy
        self.wakes = []
        self.ns["ALERT_WAKE"].append(lambda reason, waiting: self.wakes.append((reason, waiting)))

    def tearDown(self):
        self.tmp.cleanup()

    def on(self):
        self.ns["set_switch"]("alerts-self-check", on=True)

    def woke(self, n=1):
        for _ in range(200):
            if len(self.wakes) >= n:
                return self.wakes
            time.sleep(0.01)
        self.fail("the agent was not woken")

    def waiting(self):
        return self.ns["notifications_alert_checks"]()["checks"]

    def items(self, view="inbox"):
        return self.ns["inbox_items"](view)["items"]

    def test_switch_off_changes_nothing(self):
        sw = [s for s in self.ns["switches_doc"]()["switches"] if s["id"] == "alerts-self-check"][0]
        self.assertEqual((sw["on"], sw["default"], sw["issues"]), (False, False, ["humanitylabs-org/wizard-agent-service#940"]))
        self.ns["notify"]("Disk is full. What to do: approve the new disk.", title="Disk full", priority="high")
        self.assertEqual(len(self.ntfy.msgs), 1)                    # pushed at once, as before
        self.assertEqual(self.wakes, [])
        self.assertFalse((self.data / "alert-checks.json").exists())

    def test_james_13_dec_list_all_archived_with_notes_no_push(self):
        self.on()
        for title, message, _, _ in JAMES_13_DEC:
            r = self.ns["notify"](message, title=title, priority="high")
            self.assertTrue(r["held"])
        self.woke()
        self.assertEqual(self.ntfy.msgs, [])                        # nothing reached the phone
        self.assertEqual(self.items(), [])                          # nor the Inbox while the agent checks
        checks = self.waiting()
        self.assertEqual(len(checks), 5)
        by_title = {c["title"]: c for c in checks}
        for title, _, note, v in JAMES_13_DEC:
            self.assertEqual(by_title[title]["reason"], "arrival")
            self.ns["notifications_alert_verdict"](by_title[title]["id"], v, note)
        self.assertEqual(self.waiting(), [])
        self.assertEqual(self.ntfy.msgs, [])                        # still no push
        self.assertEqual(self.items(), [])                          # no Inbox row
        self.assertEqual(self.ns["inbox_items"]("inbox", 1)["counts"]["needs"], 0)
        archived = self.items("archive")
        self.assertEqual(len(archived), 5)                          # all findable in Archive
        for title, _, note, _ in JAMES_13_DEC:
            row = [i for i in archived if i["title"] == title][0]
            self.assertIn("What I did: " + note, row["message"])
            self.assertEqual(row["check"]["note"], note)
            self.assertLess(abs(row["time"] - time.time()), 60)    # its original time

    def test_real_blocker_stays_with_one_action(self):
        self.on()
        self.ns["notify"]("Your card payment to Hetzner was declined.", title="Card declined", priority="urgent")
        self.woke()
        cid = self.waiting()[0]["id"]
        with self.assertRaises(ValueError):
            self.ns["notifications_alert_verdict"](cid, "needs_owner", "Checked 13 Dec: the payment is still declined.")
        self.ns["notifications_alert_verdict"](cid, "needs_owner", "Checked 13 Dec: the invoice is still unpaid.",
                                               "Update the card on the Hetzner billing page.")
        self.assertEqual(len(self.ntfy.msgs), 1)                    # shown and pushed once
        msg = self.ntfy.msgs[0]["message"]
        self.assertIn("What to do: Update the card on the Hetzner billing page.", msg)
        self.assertIn("Already checked: Checked 13 Dec: the invoice is still unpaid.", msg)
        inbox = self.items()
        self.assertEqual([i["title"] for i in inbox], ["Card declined"])
        self.assertEqual(self.items("archive"), [])
        self.assertEqual(self.ns["alert_recheck"](inbox[0]["id"], "open"), "")   # just checked: not again at once

    def test_unknown_or_no_answer_shows_as_today_with_reason(self):
        self.on()
        self.ns["notify"]("Backup failed twice.", title="Backup failed", priority="high")
        self.woke()
        self.assertEqual(self.ns["alert_expire_once"](time.time() + 601), 1)
        self.assertEqual(len(self.ntfy.msgs), 1)
        self.assertIn("Couldn't verify: your agent did not answer within 10 minutes", self.ntfy.msgs[0]["message"])

    def test_agent_unreachable_shows_with_reason(self):
        self.ns["ALERT_WAKE"].clear()
        self.ns["ALERT_WAKE"].append(lambda reason, waiting: (_ for _ in ()).throw(RuntimeError("your agent answered 503")))
        self.on()
        self.ns["notify"]("Backup failed twice.", title="Backup failed", priority="high")
        for _ in range(200):
            if self.ntfy.msgs:
                break
            time.sleep(0.01)
        self.assertIn("Couldn't verify: your agent answered 503", self.ntfy.msgs[0]["message"])

    def test_open_checks_again_and_archives_a_cleared_alert(self):
        self.ns["notify"]("Firecrawl credits running low. What to do: top up.", title="Firecrawl credits low", priority="high")
        item = self.items()[0]["id"]                                # shown before the switch was on
        self.on()
        status, _, _ = self.ns["inbox_route"]("POST", "/notifications/api/mark", "", {"content-type": "application/json"},
                                              json.dumps({"ids": [item], "read": True}).encode())
        self.assertEqual(status, 200)
        self.woke()
        self.assertEqual(self.wakes[0][0], "open")
        check = self.waiting()[0]
        self.assertEqual((check["reason"], check["title"]), ("open", "Firecrawl credits low"))
        self.ns["notifications_alert_verdict"](check["id"], "stale", "Checked 13 Dec: 5113/5000 credits; new billing period.")
        self.assertEqual(self.items(), [])
        row = self.items("archive")[0]
        self.assertEqual(row["id"], item)
        self.assertIn("What I did: Checked 13 Dec", row["message"])
        self.assertEqual(len(self.ntfy.msgs), 1)                    # never pushed again

    def test_replayed_old_alert_is_archived_not_pushed(self):
        """The relay's 'Still failing' reminder and a readable rewrite retry are replays: checked, never pushed new."""
        self.on()
        self.assertTrue(self.ns["_cron_post"]("Still failing: GitHub roundup", "Failing for 24 hours.", 4, ["cron", "warning"]))
        self.woke()
        check = self.waiting()[0]
        self.assertEqual(check["reason"], "replay")
        self.ns["notifications_alert_verdict"](check["id"], "stale", "Checked 13 Dec: the roundup ran fine at 08:00 today.")
        self.assertEqual(self.ntfy.msgs, [])
        self.assertEqual(self.items(), [])
        self.assertEqual(len(self.items("archive")), 1)

    def test_other_apps_publishing_through_the_front_are_checked(self):
        """An app (backups, App Manager) publishing straight to ntfy with the readable inbox off is held too."""
        hook = self.ns["selfcheck_publish_hook"]
        self.assertIsNone(hook("POST", "/"))                        # switch off: the raw proxy, as before
        self.on()
        fn = hook("POST", "/")
        self.assertIsNotNone(fn)
        self.assertIsNone(hook("GET", "/wizard/json"))              # reading is never taken over
        alert = {"topic": "wizard", "title": "Code backed up, approval needed", "message": "Approve the new target.", "priority": 4}
        status, _, raw = fn("POST", "/", "", {"content-type": "application/json"}, json.dumps(alert).encode())
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["held"])
        self.assertEqual(self.ntfy.msgs, [])
        self.woke()
        quiet = {"topic": "wizard", "title": "Backup done", "message": "All fine.", "priority": 3}
        status, _, raw = fn("POST", "/", "", {"content-type": "application/json", ":peer": "10.0.0.2", "host": "x"}, json.dumps(quiet).encode())
        self.assertEqual((status, len(self.ntfy.msgs), self.ntfy.msgs[0]["title"]), (200, 1, "Backup done"))   # unchanged
        self.ns["set_switch"]("readable-inbox", on=True)
        self.assertIsNone(hook("POST", "/"))                        # the readable inbox's own hook holds it then

    def test_readable_retry_is_a_replay_and_holds(self):
        self.on()
        self.ns["set_switch"]("readable-inbox", on=True)
        self.ns["router_rewrite"] = lambda payload: (_ for _ in ()).throw(OSError("router down"))
        r = self.ns["notify"]("Disk at 99%.", title="Disk", priority="high")
        self.assertTrue(r["pending"])
        self.ns["router_rewrite"] = verdict("needs_you")
        self.ns["readable_retry_once"](now=time.time() + 400)
        self.woke()
        check = self.waiting()[0]
        self.assertEqual(check["reason"], "replay")
        self.assertEqual(self.ntfy.msgs, [])
        self.assertEqual([i["title"] for i in self.items()], [])    # not in the Inbox while it is checked
        self.ns["notifications_alert_verdict"](check["id"], "resolved", "Checked 13 Dec: the disk is at 40% after cleanup.")
        self.assertEqual(self.ntfy.msgs, [])
        self.assertEqual(self.items(), [])
        self.assertEqual(len(self.items("archive")), 1)


if __name__ == "__main__":
    unittest.main()
