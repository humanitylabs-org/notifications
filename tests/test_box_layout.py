"""A box laid out like one that ran an owner-local front (issue 52): its state in the engine's folder, a router on the
host network, an engine locked to one publishing user. The release must run there with no override."""
import base64
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PARTS = ("front.py", "tools.py", "minimal_assets.py", "relay.py", "phone.py", "readable.py")


def load(env):
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        ns: dict = {"__name__": "box_layout_test"}
        exec(compile("\n\n".join((ROOT / "mcp" / n).read_text() for n in PARTS), "notifications", "exec"), ns)
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return ns


def seed_store(folder, rows=5, read=2):
    db = sqlite3.connect(folder / "readable.sqlite3")
    db.execute("CREATE TABLE updates (id TEXT PRIMARY KEY, at INTEGER, raw TEXT, result TEXT, receipt TEXT, pending INTEGER, "
               "retry_at INTEGER, sent TEXT)")
    now = int(time.time())
    for n in range(rows):
        db.execute("INSERT INTO updates VALUES (?,?,?,?,?,?,?,?)", (
            "r-old%d" % n, now - 600 * n, json.dumps({"topic": "wizard", "title": "Old %d" % n, "message": "old"}),
            json.dumps({"verdict": "fyi", "title": "Old %d" % n, "body": "Nothing to do."}), "{}", 0, 0,
            json.dumps({"id": "r-old%d" % n, "pushed": False})))
    db.commit()
    db.close()
    (folder / "inbox.json").write_text(json.dumps({"r-old%d" % n: {"read": True} for n in range(read)}))


class BoxLayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.data, self.legacy = base / "inbox", base / "data"
        self.data.mkdir()
        self.legacy.mkdir()
        (self.legacy / "cache.db").write_bytes(b"")              # the engine's own file lives there too

    def tearDown(self):
        self.tmp.cleanup()

    def load(self, **extra):
        env = {"INBOX_STATE": str(self.data / "inbox.json"), "INBOX_LEGACY_DIR": str(self.legacy),
               "INBOX_TOPICS": "wizard,cron", "WIZARD_GRANTS_FILE": str(self.legacy / "grants.json")}
        env.update(extra)
        ns = load(env)
        ns["http"] = lambda *a, **k: (200, b"")                     # an empty engine
        return ns

    def test_earlier_front_state_is_used_in_place_and_the_readable_inbox_stays_off(self):
        seed_store(self.legacy)
        before = (self.legacy / "readable.sqlite3").read_bytes()
        ns = self.load()
        self.assertEqual(ns["STATE_FILE"], str(self.legacy / "inbox.json"))
        self.assertEqual(ns["READABLE_DB"], str(self.legacy / "readable.sqlite3"))
        self.assertEqual(ns["CRON_STATE"], str(self.legacy / "cron-relay.json"))
        self.assertFalse(ns["switch_on"]("readable-inbox"))                 # issue 60: adoption never turns it on
        self.assertFalse((self.legacy / "switches.json").exists())
        ns["set_switch"]("readable-inbox", on=True)                       # the owner turns it on: the old rows are there
        d = ns["inbox_items"]()
        self.assertEqual((len(d["items"]), d["counts"]["unread"]), (5, 3))
        self.assertEqual((self.legacy / "readable.sqlite3").read_bytes(), before)   # nothing rewritten or moved
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), [])        # and nothing written to /data
        ns["inbox_mark"](["r-old4"], read=True)
        self.assertTrue(json.loads((self.legacy / "inbox.json").read_text())["r-old4"]["read"])

    def test_adoption_of_a_store_alone_leaves_the_cloud_switch_off(self):
        (self.legacy / "readable.sqlite3").write_bytes(b"")         # the issue's case: only the store, no switches.json
        ns = self.load()
        self.assertEqual(ns["STATE_FILE"], str(self.legacy / "inbox.json"))
        self.assertFalse(ns["switch_on"]("readable-inbox"))
        self.assertFalse((self.legacy / "switches.json").exists())
        sw = ns["switches_doc"]()["switches"][0]
        self.assertEqual(sw["cloud"], {"sends": "notification text", "to": "Connection Router readable route"})

    def test_unrecorded_on_is_reset_at_startup_and_an_owner_flip_survives(self):
        seed_store(self.legacy)
        written = {"readable-inbox": True, "_tried": {"readable-inbox": True}, "_votes": {"readable-inbox": "up"}}
        (self.legacy / "switches.json").write_text(json.dumps(written))  # what an earlier update wrote
        ns = self.load()
        self.assertFalse(ns["switch_on"]("readable-inbox"))
        saved = json.loads((self.legacy / "switches.json").read_text())
        self.assertEqual(saved, dict(written, **{"readable-inbox": False}))  # off on disk, nothing else lost
        ns["set_switch"]("readable-inbox", on=True)                      # the owner's own flip (owner-only POST)
        saved = json.loads((self.legacy / "switches.json").read_text())
        flip = saved["_on_by_owner"]["readable-inbox"]
        self.assertEqual(flip["by"], "owner")
        self.assertAlmostEqual(flip["at"], time.time(), delta=60)
        ns = self.load()                                                 # a restart keeps the owner's choice
        self.assertTrue(ns["switch_on"]("readable-inbox"))
        row = next(s for s in ns["switches_doc"]()["switches"] if s["id"] == "readable-inbox")
        self.assertEqual(row["owner_flip"], flip)                        # the listing shows it (wam doctor keeps it on)
        ns["set_switch"]("readable-inbox", on=False)
        self.assertNotIn("_on_by_owner", json.loads((self.legacy / "switches.json").read_text()))
        self.assertFalse(self.load()["switch_on"]("readable-inbox"))

    def test_an_owner_flip_from_an_older_release_is_still_the_owners(self):
        seed_store(self.legacy)                                          # 2.29.0-wizard41 stored only the time
        (self.legacy / "switches.json").write_text(json.dumps(
            {"readable-inbox": True, "_on_by_owner": {"readable-inbox": "2026-12-14T07:00:00Z"}}))
        ns = self.load()
        self.assertTrue(ns["switch_on"]("readable-inbox"))
        row = next(s for s in ns["switches_doc"]()["switches"] if s["id"] == "readable-inbox")
        self.assertEqual(row["owner_flip"], {"by": "owner", "at": 1797231600})

    def test_the_owner_only_post_records_who_turned_it_on(self):
        seed_store(self.legacy)
        ns = self.load()
        headers = {"x-wizard-switch": "1", "sec-fetch-site": "same-origin", "host": "box.example.ts.net",
                   "origin": "https://box.example.ts.net", "tailscale-user-login": "Owner@Example.com",
                   "content-type": "application/json"}
        ns["switches_route"]("POST", headers, json.dumps({"id": "readable-inbox", "on": True}).encode())
        row = next(s for s in ns["switches_doc"]()["switches"] if s["id"] == "readable-inbox")
        self.assertTrue(row["on"])
        self.assertEqual(row["owner_flip"]["by"], "owner@example.com")

    def test_owner_choice_to_keep_the_switch_off_is_kept(self):
        seed_store(self.legacy)
        (self.legacy / "switches.json").write_text(json.dumps({"readable-inbox": False}))
        ns = self.load()
        self.assertEqual(ns["STATE_FILE"], str(self.legacy / "inbox.json"))
        self.assertFalse(ns["switch_on"]("readable-inbox"))

    def test_fresh_box_and_a_box_already_on_the_release_keep_data(self):
        ns = self.load()                                             # engine folder only: a fresh box
        self.assertEqual(ns["STATE_FILE"], str(self.data / "inbox.json"))
        self.assertFalse(ns["switch_on"]("readable-inbox"))
        self.assertFalse((self.legacy / "switches.json").exists())
        seed_store(self.legacy)
        (self.data / "inbox.json").write_text("{}")                  # the release already keeps its marks in /data
        self.assertEqual(self.load()["STATE_FILE"], str(self.data / "inbox.json"))
        self.assertFalse((self.legacy / "switches.json").exists())
        self.assertEqual(load({"INBOX_STATE": str(self.data / "inbox.json")})["STATE_FILE"], str(self.data / "inbox.json"))

    def test_router_on_the_host_network_is_reached_through_the_host_gateway(self):
        ns = self.load()
        ns["_resolves"] = lambda host: host in ("host.docker.internal", "wizard-connection-router-up")
        self.assertEqual(ns["router_reachable_url"]("http://wizard-connection-router:8802"), "http://host.docker.internal:8802")
        self.assertEqual(ns["router_reachable_url"]("http://wizard-connection-router-up:8802"),
                         "http://wizard-connection-router-up:8802")
        (self.legacy / "grants.json").write_text(json.dumps({"outgoing": {"slot:connection-router": "g-1"},
                                                             "provider_endpoints": {"slot:connection-router": "http://wizard-connection-router:8802/"}}))
        self.assertEqual(ns["router_config"](), ("http://host.docker.internal:8802", "g-1"))
        ns["_resolves"] = lambda host: False                         # no host gateway either: the address is left alone
        self.assertEqual(ns["router_config"](), ("http://wizard-connection-router:8802", "g-1"))
        ns["_resolves"] = lambda host: host == "host.docker.internal"
        ns["ROUTER_HOST_FALLBACK"] = "host.docker.internal"

        def refused(*a, **k):
            raise ConnectionRefusedError()
        ns["urllib"].request.build_opener, real = (lambda *h: type("O", (), {"open": staticmethod(refused)})()), ns["urllib"].request.build_opener
        try:
            status = ns["router_status"]()                           # a router bound to the host's loopback only
        finally:
            ns["urllib"].request.build_opener = real
        self.assertEqual((status["url"], status["reachable"]), ("http://host.docker.internal:8802", False))
        self.assertIn("Connection Router to 0.1.10", status["hint"])

    def test_publish_password_only_when_set(self):
        seen = []

        class Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"{}"

        def fake_open(req, timeout=60):
            seen.append(req.get_header("Authorization"))
            return Resp()
        for setting in ("", str(self.legacy / "publish-password")):
            (self.legacy / "publish-password").write_text("s3cret\n")
            ns = load({"UPSTREAM_PASSWORD_FILE": setting, "UPSTREAM_HOST": "127.0.0.1",
                       "INBOX_STATE": str(self.data / "inbox.json")})
            ns["urllib"].request.urlopen, real = fake_open, ns["urllib"].request.urlopen
            try:
                ns["http"]("POST", "/", b"{}")
                ns["http"]("GET", "/wizard/json?poll=1")
            finally:
                ns["urllib"].request.urlopen = real
        self.assertEqual(seen, [None, None, "Basic " + base64.b64encode(b"readable:s3cret").decode(), None])
        ns = load({"UPSTREAM_PASSWORD_FILE": str(self.legacy / "missing"), "INBOX_STATE": str(self.data / "inbox.json")})
        with self.assertRaisesRegex(OSError, "cannot read UPSTREAM_PASSWORD_FILE"):
            ns["http"]("POST", "/", b"{}")

    def test_compose_wires_the_box_layout(self):
        text = (ROOT / "runtipi/docker-compose.yml").read_text()
        front = text.split("\n  notifications:\n", 1)[1].split("\n  notifications-engine:\n", 1)[0]
        for line in ("    - ${APP_DATA_DIR}/inbox:/data\n", "    - ${APP_DATA_DIR}/data:/legacy-data\n",
                     "      INBOX_LEGACY_DIR: /legacy-data\n", "      WIZARD_ROUTER_URL: ${WIZARD_ROUTER_URL:-}\n",
                     "      UPSTREAM_PASSWORD_FILE: ${UPSTREAM_PASSWORD_FILE:-}\n",
                     "    extra_hosts:\n    - host.docker.internal:host-gateway\n"):
            self.assertIn(line, front)


if __name__ == "__main__":
    unittest.main()
