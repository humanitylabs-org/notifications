"""Sealed push previews (wizard-ux issue 3063): what an outside push service (Apple APNs, Google FCM) may carry.

AES-256-GCM (the container has no crypto library, so push_seal.py has its own) against the NIST GCM test vectors;
the payload handed to a push service holds no readable preview and opens to the real one with the paired keys; a
missing key or a broken key gives the content-free alert; nonces never repeat over many sends; pairing is the owner's
own device only (and only as JSON, so a page on another site can't pair), and keys are kept 0600.
"""
import base64
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from test_phone import load

ROOT = Path(__file__).resolve().parents[1]


def seal_ns(tmp):
    ns = load(tmp)
    exec(compile((ROOT / "mcp" / "push_seal.py").read_text(), "push_seal", "exec"), ns)
    return ns


H = bytes.fromhex
OWNER = {"tailscale-user-login": "owner@example.com", ":peer": "", "content-type": "application/json"}


class Vectors(unittest.TestCase):
    """NIST SP 800-38D / McGrew-Viega GCM spec, AES-256 test cases 13-16."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.ns = seal_ns(self.tmp)

    def test_nist_vectors(self):
        seal, open_ = self.ns["aes_gcm_seal"], self.ns["aes_gcm_open"]
        k0, iv0 = bytes(32), bytes(12)
        self.assertEqual(seal(k0, iv0, b"").hex(), "530f8afbc74536b9a963b4f1c4cb738b")
        self.assertEqual(seal(k0, iv0, bytes(16)).hex(),
                         "cea7403d4d606b6e074ec5d3baf39d18" "d0d1c8a799996bf0265b98b5d48ab919")
        key = H("feffe9928665731c6d6a8f9467308308feffe9928665731c6d6a8f9467308308")
        iv = H("cafebabefacedbaddecaf888")
        p = H("d9313225f88406e5a55909c5aff5269a86a7a9531534f7da2e4c303d8a318a72"
              "1c3c0c95956809532fcf0e2449a6b525b16aedf5aa0de657ba637b391aafd255")
        c = ("522dc1f099567d07f47f37a32a84427d643a8cdcbfe5c0c97598a2bd2555d1aa"
             "8cb08e48590dbb3da7b08b1056828838c5f61e6393ba7a0abcc9f662898015ad")
        self.assertEqual(seal(key, iv, p).hex(), c + "b094dac5d93471bdec1a502270e3cc6c")
        aad = H("feedfacedeadbeeffeedfacedeadbeefabaddad2")
        self.assertEqual(seal(key, iv, p[:60], aad).hex(), c[:120] + "76fc6ece0f4e1768cddf8853bb2d551b")
        self.assertEqual(open_(key, iv, H(c[:120] + "76fc6ece0f4e1768cddf8853bb2d551b"), aad), p[:60])
        with self.assertRaises(ValueError):                         # a changed byte or other aad never opens
            open_(key, iv, H(c[:120] + "76fc6ece0f4e1768cddf8853bb2d551c"), aad)
        with self.assertRaises(ValueError):
            open_(key, iv, H(c[:120] + "76fc6ece0f4e1768cddf8853bb2d551b"), b"other")


class Payload(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.ns = seal_ns(self.tmp)
        self.item = {"app": "messenger", "key": "chat:carlos", "title": "Carlos Mendes",
                     "text": "Dinner at Luigi's at 7, bring the contract"}

    def open_payload(self, pair, payload):
        wz = payload["wz"]
        plain = self.ns["aes_gcm_open"](base64.b64decode(pair["preview_key"]), base64.b64decode(wz["n"]),
                                        base64.b64decode(wz["c"]), ("wizard-push/1|" + wz["i"]).encode())
        return json.loads(plain)

    def test_sealed_payload_has_no_readable_preview_and_opens_on_the_phone(self):
        pair = self.ns["push_pair"]("iPhone")
        payload = self.ns["outside_push_payload"](pair["install"], self.item)
        wire = json.dumps(payload)
        for word in ("Carlos", "Mendes", "Dinner", "Luigi", "contract", "messenger", "chat:carlos"):
            self.assertNotIn(word.lower(), wire.lower())
        self.assertEqual(payload["aps"]["alert"], {"title": "Wizard", "body": "New message"})
        self.assertEqual(payload["aps"]["mutable-content"], 1)          # iOS runs the service extension first
        self.assertEqual(self.open_payload(pair, payload),
                         {"title": "Carlos Mendes", "body": "Dinner at Luigi's at 7, bring the contract", "app": "messenger"})
        ik = base64.b64decode(pair["install_key"])                     # ids in clear are HMAC digests
        self.assertEqual(payload["aps"]["thread-id"], self.ns["push_id"](ik, "messenger"))
        self.assertEqual(payload["wz"]["t"], self.ns["push_id"](ik, "messenger/chat:carlos"))
        self.assertRegex(payload["aps"]["thread-id"], r"^[0-9a-f]{32}$")

    def test_missing_or_broken_key_gives_the_content_free_alert(self):
        generic = {"aps": {"alert": {"title": "Wizard", "body": "New message"}, "sound": "default"}}
        self.assertEqual(self.ns["outside_push_payload"]("never-paired", self.item), generic)
        pair = self.ns["push_pair"]()
        keys = Path(self.ns["PUSH_KEYS"])
        data = json.loads(keys.read_text())
        data["preview_key"] = "not base64!"
        keys.write_text(json.dumps(data))
        self.assertEqual(self.ns["outside_push_payload"](pair["install"], self.item), generic)
        keys.unlink()
        self.assertEqual(self.ns["outside_push_payload"](pair["install"], self.item), generic)

    def test_another_install_cannot_open_it(self):
        a, b = self.ns["push_pair"](), self.ns["push_pair"]()
        payload = self.ns["outside_push_payload"](a["install"], self.item)
        payload["wz"]["i"] = b["install"]                                 # the aad ties it to install a
        with self.assertRaises(ValueError):
            self.open_payload(b, payload)

    def test_nonce_is_fresh_for_every_send(self):
        pair = self.ns["push_pair"]()
        payloads = [self.ns["outside_push_payload"](pair["install"], self.item) for _ in range(2000)]
        nonces = {p["wz"]["n"] for p in payloads}
        self.assertEqual(len(nonces), 2000)
        self.assertEqual(len({p["wz"]["c"] for p in payloads}), 2000)    # same words, never the same blob
        self.assertTrue(all(len(base64.b64decode(n)) == 12 for n in nonces))


class Pairing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.ns = seal_ns(self.tmp)

    def call(self, headers, method="POST", body=b"{}"):
        code, _, data = self.ns["push_pair_route"](method, "/notifications/api/phone/pair", "", headers, body)
        return code, json.loads(data)

    def test_owner_pairs_and_keys_are_kept_0600(self):
        code, a = self.call(OWNER, body=b'{"name": "iPhone"}')
        self.assertEqual(code, 200)
        self.assertEqual(len(base64.b64decode(a["preview_key"])), 32)
        self.assertEqual(len(base64.b64decode(a["install_key"])), 32)
        _, b = self.call(OWNER)
        self.assertEqual(a["preview_key"], b["preview_key"])               # one shared preview key per box
        self.assertNotEqual(a["install"], b["install"])
        self.assertNotEqual(a["install_key"], b["install_key"])
        mode = stat.S_IMODE(os.stat(self.ns["PUSH_KEYS"]).st_mode)
        self.assertEqual(mode, 0o600)
        self.assertIn("outside_push_payload", self.ns)                     # no restart: the next send uses them
        self.assertIn("wz", self.ns["outside_push_payload"](a["install"], {"title": "x"}))

    def test_only_the_owner_device_may_pair(self):
        plain = {k: v for k, v in OWNER.items() if k != "content-type"}       # a cross-site form post (text/plain)
        self.assertEqual(self.call(dict(plain, **{"content-type": "text/plain"}))[0], 415)
        self.assertEqual(self.call(plain)[0], 415)
        self.assertEqual(self.call({":peer": ""})[0], 403)                 # no Tailscale identity
        self.ns["peer_name"] = lambda ip: "wizard-mail.wizard-link-mail--notifications"
        self.assertEqual(self.call(dict(OWNER, **{":peer": "172.18.0.5"}))[0], 403)   # another app's container
        self.assertFalse(Path(self.ns["PUSH_KEYS"]).exists())
        self.assertEqual(self.call(OWNER, method="GET")[0], 405)

    def test_oldest_pairing_goes_past_the_limit(self):
        first = self.ns["push_pair"]()
        for _ in range(self.ns["PUSH_INSTALLS_MAX"]):
            self.ns["push_pair"]()
        installs = json.loads(Path(self.ns["PUSH_KEYS"]).read_text())["installs"]
        self.assertEqual(len(installs), self.ns["PUSH_INSTALLS_MAX"])
        self.assertNotIn(first["install"], installs)
        self.assertEqual(self.ns["outside_push_payload"](first["install"], {"title": "x"})["aps"]["alert"]["body"],
                         "New message")


if __name__ == "__main__":
    unittest.main()
