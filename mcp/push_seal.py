

# ---- Sealed push previews: what an outside push service may carry (wizard-ux issue 3063) ----
# The Android app reads this box over Tailscale (phone.py) and needs none of this. Any push that has to go through an
# outside service (Apple APNs for the iPhone app, Google FCM if Android ever uses it) must be built by
# outside_push_payload(): the preview (title, words, app) is sealed with AES-256-GCM under a key only this box and the
# paired phone hold, so Apple or Google carry an unreadable blob plus random or HMAC'd ids, never a name or a word.
#
# Pairing: the phone calls POST /notifications/api/phone/pair once, from the owner's own device (the same Tailscale
# gate as the phone stream), and keeps the answer in its secure storage (iOS Keychain):
#   {"pair": 1, "seal": "aes-256-gcm/1", "install": <random id>, "install_key": <b64 32 bytes>,
#    "preview_key": <b64 32 bytes>}
# The box keeps the same keys in push-keys.json beside the inbox state, mode 0600. No restart.
#
# Sealing (wire format "wizard-push/1"): nonce = 12 fresh random bytes per notification; associated data =
# "wizard-push/1|<install>"; sealed text = JSON {"title", "body", "app"}. The payload:
#   {"aps": {"alert": {"title": "Wizard", "body": "New message"}, "mutable-content": 1, "thread-id": <hmac>},
#    "wz": {"v": 1, "i": <install>, "n": <b64 nonce>, "c": <b64 ciphertext + 16-byte tag>, "t": <hmac of the item>}}
# The phone's Notification Service Extension opens "wz" and shows the real words; if it can't, the generic alert
# above is what shows. With no key for the install, or any sealing error, the payload is that generic alert alone.
# HMAC ids: HMAC-SHA256(install_key, value), first 32 hex characters.
#
# The container has the Python standard library only, so AES-256-GCM is implemented below (NIST SP 800-38D) and
# checked against the published test vectors in tests/test_push_seal.py. It only ever handles a few hundred bytes.
import base64
import hmac
import secrets

PUSH_KEYS = os.environ.get("PUSH_KEYS", os.path.join(os.path.dirname(STATE_FILE) or "/data", "push-keys.json"))
PUSH_PAIR = INBOX + "api/phone/pair"
PUSH_WIRE = "wizard-push/1"
PUSH_INSTALLS_MAX = 20
PUSH_GENERIC = {"title": "Wizard", "body": "New message"}
_push_lock = threading.Lock()


# -- AES-256 (FIPS 197) --

def _aes_tables():
    sbox = [0] * 256
    p = q = 1
    while True:                                   # walk GF(2^8) by 3 (p) and by its inverse (q)
        p = (p ^ (p << 1) ^ (0x1B if p & 0x80 else 0)) & 0xFF
        q ^= q << 1
        q ^= q << 2
        q ^= q << 4
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q ^ ((q << 1) | (q >> 7)) ^ ((q << 2) | (q >> 6)) ^ ((q << 3) | (q >> 5)) ^ ((q << 4) | (q >> 4))
        sbox[p] = (x ^ 0x63) & 0xFF
        if p == 1:
            break
    sbox[0] = 0x63
    return sbox


_SBOX = _aes_tables()


def _xtime(b):
    return ((b << 1) ^ 0x1B) & 0xFF if b & 0x80 else b << 1


def _aes_expand(key):
    if len(key) != 32:
        raise ValueError("AES-256 needs a 32-byte key")
    w = [list(key[i:i + 4]) for i in range(0, 32, 4)]
    rcon = 1
    for i in range(8, 60):
        t = list(w[i - 1])
        if i % 8 == 0:
            t = [_SBOX[b] for b in t[1:] + t[:1]]
            t[0] ^= rcon
            rcon = _xtime(rcon)
        elif i % 8 == 4:
            t = [_SBOX[b] for b in t]
        w.append([a ^ b for a, b in zip(w[i - 8], t)])
    return [sum(w[r * 4:r * 4 + 4], []) for r in range(15)]


def _aes_block(rounds, block):
    s = [a ^ b for a, b in zip(block, rounds[0])]
    for r in range(1, 15):
        s = [_SBOX[b] for b in s]
        s = [s[(i + 4 * (i % 4)) % 16] for i in range(16)]          # ShiftRows (column-major state)
        if r < 14:
            m = []
            for c in range(4):
                a = s[4 * c:4 * c + 4]
                x = a[0] ^ a[1] ^ a[2] ^ a[3]
                m += [a[i] ^ x ^ _xtime(a[i] ^ a[(i + 1) % 4]) for i in range(4)]
            s = m
        s = [a ^ b for a, b in zip(s, rounds[r])]
    return bytes(s)


# -- GCM (NIST SP 800-38D), 96-bit nonce, 128-bit tag --

def _gf_mul(x, y):
    z = 0
    for i in range(127, -1, -1):
        if (x >> i) & 1:
            z ^= y
        y = (y >> 1) ^ (0xE1 << 120) if y & 1 else y >> 1
    return z


def _ghash(h, aad, ct):
    y = 0
    for data in (aad, ct):
        for i in range(0, len(data), 16):
            y = _gf_mul(y ^ int.from_bytes(data[i:i + 16].ljust(16, b"\0"), "big"), h)
    return _gf_mul(y ^ ((len(aad) * 8) << 64 | len(ct) * 8), h)


def _gctr(rounds, nonce, first, data):
    out = bytearray()
    for n, i in enumerate(range(0, len(data), 16)):
        ks = _aes_block(rounds, nonce + (first + n).to_bytes(4, "big"))
        out += bytes(a ^ b for a, b in zip(data[i:i + 16], ks))
    return bytes(out)


def aes_gcm_seal(key, nonce, plain, aad=b""):
    """AES-256-GCM: ciphertext followed by the 16-byte tag."""
    if len(nonce) != 12:
        raise ValueError("the nonce must be 12 bytes")
    rounds = _aes_expand(key)
    h = int.from_bytes(_aes_block(rounds, bytes(16)), "big")
    ct = _gctr(rounds, nonce, 2, plain)
    tag = int.from_bytes(_aes_block(rounds, nonce + b"\0\0\0\1"), "big") ^ _ghash(h, aad, ct)
    return ct + tag.to_bytes(16, "big")


def aes_gcm_open(key, nonce, sealed, aad=b""):
    """The phone's side, here so the box can prove a payload opens (tests, the pairing self-test)."""
    if len(nonce) != 12 or len(sealed) < 16:
        raise ValueError("not a sealed preview")
    rounds = _aes_expand(key)
    ct, tag = sealed[:-16], sealed[-16:]
    h = int.from_bytes(_aes_block(rounds, bytes(16)), "big")
    want = int.from_bytes(_aes_block(rounds, nonce + b"\0\0\0\1"), "big") ^ _ghash(h, aad, ct)
    if not hmac.compare_digest(want.to_bytes(16, "big"), tag):
        raise ValueError("the sealed preview does not open with this key")
    return _gctr(rounds, nonce, 2, ct)


# -- keys --

def _b64(b):
    return base64.b64encode(b).decode()


def push_keys():
    try:
        with open(PUSH_KEYS) as f:
            data = json.load(f)
        return data if isinstance(data, dict) and isinstance(data.get("installs"), dict) else {"installs": {}}
    except (OSError, ValueError):
        return {"installs": {}}


def _save_push_keys(data):
    tmp = PUSH_KEYS + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, PUSH_KEYS)


def push_pair(name=""):
    """A new install for one phone: its own key plus the box's shared preview key (made on first pairing)."""
    with _push_lock:
        data = push_keys()
        if not data.get("preview_key"):
            data["preview_key"] = _b64(secrets.token_bytes(32))
        install = secrets.token_urlsafe(16)
        data["installs"][install] = {"key": _b64(secrets.token_bytes(32)), "at": time.time(),
                                     "name": _txt(name, 60)}
        while len(data["installs"]) > PUSH_INSTALLS_MAX:              # the oldest pairing goes first
            del data["installs"][min(data["installs"], key=lambda k: data["installs"][k].get("at", 0))]
        _save_push_keys(data)
        return {"pair": 1, "seal": "aes-256-gcm/1", "install": install,
                "install_key": data["installs"][install]["key"], "preview_key": data["preview_key"]}


def push_id(install_key, value):
    return hmac.new(install_key, str(value).encode(), "sha256").hexdigest()[:32]


# -- the only way to build what an outside push service carries --

def outside_push_payload(install, item):
    """The payload for one notification to `install`: the preview sealed, or the generic alert alone."""
    generic = {"aps": {"alert": dict(PUSH_GENERIC), "sound": "default"}}
    try:
        data = push_keys()
        entry = data["installs"].get(install) if isinstance(install, str) else None
        if not entry or not data.get("preview_key"):
            return generic
        preview_key, install_key = base64.b64decode(data["preview_key"]), base64.b64decode(entry["key"])
        plain = json.dumps({"title": _txt(item.get("title"), 200), "body": _txt(item.get("text"), 1000),
                            "app": _txt(item.get("app"), 80)}, separators=(",", ":"), ensure_ascii=False).encode()
        nonce = secrets.token_bytes(12)
        sealed = aes_gcm_seal(preview_key, nonce, plain, (PUSH_WIRE + "|" + install).encode())
        aps = dict(generic["aps"], **{"mutable-content": 1, "thread-id": push_id(install_key, item.get("app") or "")})
        return {"aps": aps, "wz": {"v": 1, "i": install, "n": _b64(nonce), "c": _b64(sealed),
                                   "t": push_id(install_key, "%s/%s" % (item.get("app") or "", item.get("key") or ""))}}
    except Exception as e:                                            # never plain text, whatever went wrong
        print("push seal: generic alert (%s)" % type(e).__name__, flush=True)
        return generic


@route(PUSH_PAIR)
def push_pair_route(method, path, query, headers, body):
    if path != PUSH_PAIR:
        return _json(404, {"error": "not found"})
    if method != "POST":
        return _json(405, {"error": "POST to pair this phone"})
    if not phone_reader_ok(headers):
        return _json(403, {"error": "pair from the owner's own device"})
    if not headers.get("content-type", "").startswith("application/json"):    # a form on another site can't send this
        return _json(415, {"error": "send application/json"})
    try:
        req = json.loads(body or b"{}")
    except ValueError:
        return _json(400, {"error": "send JSON"})
    return _json(200, push_pair(req.get("name", "") if isinstance(req, dict) else ""))
