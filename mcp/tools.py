# Notifications tools: the agent sends the owner a notification and reads recent ones.
# Everything goes to one topic on the box's own ntfy server (the engine behind this front), which the owner
# subscribes to once in the ntfy phone app or the web app. Nothing leaves the box unless the owner points
# their phone at it.

TOPIC = os.environ.get("NOTIFY_TOPIC", "wizard")
# A notification about one app carries the tag `app:<app id>`: the inbox files it under that app (its name, mark and
# Chats / Badge / Off choice) instead of the agent's own group. Untagged = the agent's own.
import re as _re
APP_TAG = "app:"
APP_ID_RX = _re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


def item_app(tags):
    """The app a notification is about (its `app:<id>` tag), or ''."""
    for t in tags or []:
        t = str(t)
        if t.startswith(APP_TAG) and APP_ID_RX.fullmatch(t[len(APP_TAG):]):
            return t[len(APP_TAG):]
    return ""
PRIORITIES = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5}
# Later parts may take over an alert before it is published (alert self-check, wizard-agent-service issue 940):
HOLD = []             # fn(payload, reason=, at=, quiet=) -> held result or None (None: publish as today)
RECHECK = []          # fn(item id, reason) -> an existing item came back (opened): check it again
MESSAGE_SOURCES = []  # fn() -> (messages not in ntfy, {item id: note}) for the inbox
KEEP_MARK = []        # fn(mark key) -> True keeps that mark although ntfy does not list it


def held(payload, **kw):
    """The first part that holds this alert back (its result), or None."""
    for hook in HOLD:
        r = hook(payload, **kw)
        if r:
            return r
    return None


def _box_only():
    """Only apps on this box (e.g. the agent through the Wizard hub) can use these tools, never a request that
    came in through Tailscale Serve, a tunnel or a proxy."""
    h = REQUEST.get()
    if any(h.get(k) for k in ("tailscale-user-login", "x-forwarded-for", "forwarded", "cf-connecting-ip",
                              "cf-access-jwt-assertion", "x-real-ip")):
        raise PermissionError("the Notifications tools are only for apps on this box")


def _clean(text, limit):
    text = " ".join(str(text or "").split()) if limit <= 250 else str(text or "").strip()
    return text[:limit]


@tool("notify", "Send the owner a notification on their phone and in the Notifications app. Use it for things "
      "they asked to be told about, finished long jobs, or problems that need them. Keep it short and plain.",
      {"message": {"type": "string", "description": "What happened, in one or two sentences"},
       "title": {"type": "string", "description": "Short title, e.g. 'Video ready' (optional)"},
       "priority": {"type": "string", "enum": list(PRIORITIES), "description": "default unless it is urgent"},
       "link": {"type": "string", "description": "https link to open when tapped (optional)"},
       "tags": {"type": "string", "description": "Comma-separated emoji short codes, e.g. 'white_check_mark' (optional)"},
       "app": {"type": "string", "description": "Id of the installed app this is about, e.g. 'sniper' (optional): it is "
               "then listed under that app and follows that app's notification choice; leave empty for your own"}},
      ["message"])
def notify(message, title="", priority="default", link="", tags="", app=""):
    _box_only()
    body = _clean(message, 4000)
    if not body:
        raise ValueError("say what to tell the owner")
    payload = {"topic": TOPIC, "message": body, "priority": PRIORITIES.get(str(priority or "default"), 3)}
    if title:
        payload["title"] = _clean(title, 250)
    if link:
        url = str(link).strip()
        if not url.startswith("https://") or any(c.isspace() for c in url):
            raise ValueError("link must be an https:// address")
        payload["click"] = url[:2000]
    if tags:
        payload["tags"] = [t for t in (_clean(x, 40) for x in str(tags).split(",")) if t and not t.startswith(APP_TAG)][:5]
    app = str(app or "").strip().lower()
    if app:
        if not APP_ID_RX.fullmatch(app):
            raise ValueError("app is an app id like 'sniper'")
        payload["tags"] = payload.get("tags", []) + [APP_TAG + app]
    if switch_on(READABLE_SWITCH):
        return readable_notify(payload)          # readable inbox (issue 45): plain words, only "needs you" pushes
    h = held(payload)
    if h:
        return {"sent": True, "id": h.get("id"), "topic": TOPIC, "time": h.get("time"), "held": True}
    status, raw = http("POST", "/", json.dumps(payload).encode(), {"Content-Type": "application/json"}, timeout=20)
    sent = json.loads(raw or b"{}")
    return {"sent": True, "id": sent.get("id"), "topic": TOPIC, "time": sent.get("time")}


@tool("notifications_recent", "Read the notifications sent to the owner recently, newest last.",
      {"since": {"type": "string", "description": "How far back: e.g. '30m', '12h', '2d' (default 24h)"},
       "limit": {"type": "integer", "description": "Max notifications, default 20, up to 100"}})
def notifications_recent(since="24h", limit=20):
    _box_only()
    window = str(since or "24h").strip()
    if not window or len(window) > 6 or not window[:-1].isdigit() or window[-1] not in "smhd":
        raise ValueError("since looks like 30m, 12h or 2d")
    cap = max(1, min(int(limit or 20), 100))
    # ntfy takes s/m/h durations but answers 400 to days, so a day window goes as hours (2d -> 48h).
    engine_since = "%dh" % (int(window[:-1]) * 24) if window[-1] == "d" else window
    status, raw = http("GET", "/%s/json?poll=1&since=%s" % (urllib.parse.quote(TOPIC), engine_since), timeout=20)
    items = []
    for line in raw.decode("utf-8", "replace").splitlines():
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if m.get("event") != "message":
            continue
        items.append({"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(m.get("time", 0))),
                      "title": m.get("title", ""), "message": m.get("message", ""),
                      "priority": m.get("priority", 3), "link": m.get("click", "")})
    return {"topic": TOPIC, "since": window, "count": len(items), "notifications": items[-cap:]}


# ---- Inbox: the owner's view of everything sent here, with read / flag / archive ----
# The page and its API live on this front at /notifications/ (the Wizard shell opens it at the same path on its own
# origin). ntfy keeps the messages (30 days); this keeps only the owner's marks, in a small JSON file.
import tempfile
import threading

INBOX = "/notifications/"
STATE_FILE = os.environ.get("INBOX_STATE", "/data/inbox.json")
# A box that ran an owner-local front kept that front's state in the engine's folder (${APP_DATA_DIR}/data, mounted
# here at INBOX_LEGACY_DIR) instead of /data (issue 52). When that folder holds such state and /data holds none, the
# front keeps using it in place: nothing is copied, moved or deleted, so the box keeps its rows, marks and unread count
# (and could go back). Every other file beside the marks (readable store, relay, phone, switches) follows STATE_FILE.
LEGACY_FRONT_FILES = ("inbox.json", "readable.sqlite3", "cron-relay.json")
DATA_FILES = LEGACY_FRONT_FILES + ("switches.json", "phone.sqlite3", "sources.json", "routes.json")


def adopted_state_file(state_file, legacy_dir):
    data_dir = os.path.dirname(state_file) or "."
    if not legacy_dir or os.path.realpath(legacy_dir) == os.path.realpath(data_dir):
        return state_file
    def has(folder, names):
        return any(os.path.exists(os.path.join(folder, n)) for n in names)
    if has(data_dir, DATA_FILES) or not has(legacy_dir, LEGACY_FRONT_FILES):
        return state_file
    path = os.path.join(legacy_dir, os.path.basename(state_file))
    # Adoption only points at the earlier state; it never writes a switch on (issue 60, DECISIONS #118).
    print("adopt: using the earlier front's state in place at %s" % legacy_dir, flush=True)
    return path


STATE_FILE = adopted_state_file(STATE_FILE, os.environ.get("INBOX_LEGACY_DIR", ""))
TOPICS = [t for t in os.environ.get("INBOX_TOPICS", TOPIC).split(",") if t.strip()]
_lock = threading.Lock()


def _load_state():
    try:
        with open(STATE_FILE) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(d):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, STATE_FILE)


# ---- Feature switches (wizard.app-switches/1, wizard-os docs/APP_SWITCHES.md) ----
# Every new feature ships behind one, off by default, kept on the box (switches.json beside the marks), served at
# /notifications/api/switches for the Tracker's Try it and the App Manager's catalog. Owner only: X-Wizard-Switch: 1
# plus the box's Tailscale Serve owner login (this app has no owner-proof key), never a box-local host or a bearer.
READABLE_SWITCH = "readable-inbox"
SWITCHES = [
    {"id": READABLE_SWITCH, "name": "Readable inbox",
     "description": "Every notification is rewritten in plain words and kept in the inbox; only what needs you buzzes "
                    "your phone. A scheduled job's runs share one row.",
     "default": False, "issues": ["humanitylabs-org/notifications#45"],
     "cloud": {"sends": "notification text", "to": "Connection Router readable route"}},
]
SWITCHES_CONTRACT = "wizard.app-switches/1"
_sw_lock = threading.Lock()


def _sw_file():
    return os.path.join(os.environ.get("WIZARD_SWITCHES_DIR") or os.path.dirname(STATE_FILE) or ".", "switches.json")


def _sw_saved():
    try:
        with open(_sw_file()) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _owner_flips(saved):
    """id -> {by, at}: who turned a switch on through the owner-only POST and when (unix seconds). Releases up to
    2.29.0-wizard41 stored only the time as an ISO string; it still counts, by the owner."""
    d = saved.get("_on_by_owner")
    out = {}
    for k, v in (d.items() if isinstance(d, dict) else ()):
        if isinstance(v, str) and v:
            try:
                v = {"by": "owner", "at": calendar.timegm(time.strptime(v, "%Y-%m-%dT%H:%M:%SZ"))}
            except ValueError:
                continue
        if isinstance(v, dict) and isinstance(v.get("by"), str) and v["by"].strip() \
                and isinstance(v.get("at"), int) and not isinstance(v.get("at"), bool) and v["at"] > 0:
            out[k] = {"by": v["by"], "at": v["at"]}
    return out


def _saved_on(s, saved):
    """A switch that sends personal data to a cloud (`cloud` in its entry) is on only when the owner turned it on
    himself through the owner-only POST (recorded in `_on_by_owner`); an update, migration or adoption never can
    (issue 60, wizard-os DECISIONS #118)."""
    on = saved[s["id"]] if isinstance(saved.get(s["id"]), bool) else bool(s.get("default"))
    if s.get("cloud") and on and s["id"] not in _owner_flips(saved):
        return False
    return on


def switches_doc():
    saved = _sw_saved()
    tried = saved.get("_tried") if isinstance(saved.get("_tried"), dict) else {}
    votes = saved.get("_votes") if isinstance(saved.get("_votes"), dict) else {}

    flips = _owner_flips(saved)

    def row(s):
        on = _saved_on(s, saved)
        vote = votes.get(s["id"])
        out = dict(s, on=on, tried=tried.get(s["id"]) is True or (on and not s.get("default")),
                   vote=vote if vote in ("up", "down") else None)
        if s.get("cloud") and on:
            out["owner_flip"] = flips[s["id"]]  # the App Manager's nightly check keeps an owner-flipped cloud switch on
        return out
    return {"contract": SWITCHES_CONTRACT, "switches": [row(s) for s in SWITCHES]}


def switch_on(switch_id):
    return next((s["on"] for s in switches_doc()["switches"] if s["id"] == switch_id), False)


def set_switch(switch_id, on=None, vote=False, by="owner"):
    """Save a flip (`on`) or a vote ('up', 'down' or None; False leaves it alone). `by`: the owner's login."""
    ids = {s["id"] for s in SWITCHES}
    with _sw_lock:
        old = _sw_saved()
        saved = {k: v for k, v in old.items() if k in ids and isinstance(v, bool)}
        tried = {k: True for k, v in (old.get("_tried") or {}).items() if k in ids and v is True}
        votes = {k: v for k, v in (old.get("_votes") or {}).items() if k in ids and v in ("up", "down")}
        flips = {k: v for k, v in _owner_flips(old).items() if k in ids}
        if isinstance(on, bool):
            saved[switch_id] = on
            if on:
                tried[switch_id] = True
                flips[switch_id] = {"by": by, "at": int(time.time())}
            else:
                flips.pop(switch_id, None)
        if vote is None:
            votes.pop(switch_id, None)
        elif vote in ("up", "down"):
            votes[switch_id] = vote
        if tried:
            saved["_tried"] = tried
        if votes:
            saved["_votes"] = votes
        if flips:
            saved["_on_by_owner"] = flips
        tmp = _sw_file() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(saved, f)
        os.replace(tmp, _sw_file())
    return switches_doc()


def cloud_switch_reset():
    """Startup: a cloud switch saved on with no record of the owner's own flip (an earlier update wrote it, issue 60)
    is written back off, so the box's file says what the app does. Everything else in the file is kept."""
    with _sw_lock:
        saved = _sw_saved()
        reset = [s["id"] for s in SWITCHES if s.get("cloud") and saved.get(s["id"]) is True
                 and s["id"] not in _owner_flips(saved)]
        if not reset:
            return []
        for k in reset:
            saved[k] = False
        try:
            tmp = _sw_file() + ".tmp"
            with open(tmp, "w") as f:
                json.dump(saved, f)
            os.replace(tmp, _sw_file())
        except OSError as e:
            print("switches: could not save %s off (still treated as off): %s" % (", ".join(reset), e), flush=True)
            return reset
    print("switches: turned off %s: on without the owner's own choice; it sends data to a cloud" % ", ".join(reset), flush=True)
    return reset


cloud_switch_reset()


_SW_LOCAL = {"localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0"}


def _gateway():
    """This container's default gateway: where the host's own requests (Tailscale Serve, the published port) come from."""
    try:
        with open("/proc/net/route") as f:
            for line in f.read().splitlines()[1:]:
                p = line.split()
                if len(p) > 2 and p[1] == "00000000" and p[2] != "00000000":
                    return socket.inet_ntoa(struct.pack("<L", int(p[2], 16)))
    except (OSError, ValueError):
        pass
    return ""


def _container_peer(ip):
    """True when a request comes from another container on the box (phone.py's peer_name names it). The host's own
    address can resolve to the host's name too, so a peer named like the gateway is the host, not a container."""
    name = peer_name(ip) if ip and "peer_name" in globals() else ""
    if not name:
        return False
    gw = _gateway()
    return not gw or name != peer_name(gw)


def _sw_owner(headers, write):
    """The owner's own browser through the box's Tailscale Serve (or the App Manager calling as it), never a bearer,
    an agent grant or a box-local host."""
    if _container_peer(headers.get(":peer", "")):
        return False                     # another app's container on the box can send any header it likes
    site = (headers.get("sec-fetch-site") or "").lower()
    page_read = not write and site == "same-origin"
    if headers.get("authorization") or headers.get("x-wizard-grant") or (headers.get("x-wizard-switch") != "1" and not page_read):
        return False
    if (site or "same-origin") not in ("same-origin", "none"):
        return False
    host = (headers.get("host") or "").strip().lower()
    name = host.split("]")[0] + "]" if host.startswith("[") else host.rsplit(":", 1)[0]
    if not name or name in _SW_LOCAL or "." not in name:
        return False
    origin = headers.get("origin")
    if origin and urllib.parse.urlsplit(origin).netloc.lower() != host:
        return False
    if write and not origin:
        return False
    login = (headers.get("tailscale-user-login") or "").strip().lower()
    owners = {x.strip().lower() for x in (os.environ.get("WIZARD_OWNER_LOGINS") or PHONE_OWNER_LOGIN or "").split(",") if x.strip()}
    return "@" in login and "," not in login and (not owners or login in owners)


PHONE_OWNER_LOGIN = os.environ.get("PHONE_OWNER_LOGIN", "").strip().lower()


def switches_route(method, headers, body):
    if method in ("GET", "HEAD"):
        if not _sw_owner(headers, False):
            return _json(403, {"error": "Only this Wizard's owner can see these switches.", "code": "owner_only"})
        return _json(200, switches_doc())
    if method != "POST":
        return _json(405, {"error": "use GET or POST"})
    if not _sw_owner(headers, True):
        return _json(403, {"error": "Only this Wizard's owner can change these switches.", "code": "owner_only"})
    try:
        if headers.get("content-type", "").split(";")[0].strip() != "application/json" or not 0 < len(body or b"") <= 4096:
            raise ValueError
        d = json.loads(body)
        if not isinstance(d, dict) or not isinstance(d.get("id"), str) or set(d) not in ({"id", "on"}, {"id", "vote"}) \
                or ("on" in d and not isinstance(d["on"], bool)) or ("vote" in d and d["vote"] not in ("up", "down", None)):
            raise ValueError
    except (ValueError, TypeError):
        return _json(400, {"error": 'Send JSON {"id": "...", "on": true|false} or {"id": "...", "vote": "up"|"down"|null}',
                           "code": "invalid_input"})
    if d["id"] not in {s["id"] for s in SWITCHES}:
        return _json(404, {"error": "No such switch", "code": "unknown_switch"})
    try:
        return _json(200, set_switch(d["id"], on=d.get("on"), vote=d["vote"] if "vote" in d else False,
                                     by=(headers.get("tailscale-user-login") or "").strip().lower() or "owner"))
    except OSError:
        return _json(500, {"error": "storage_failure"})


def _messages(since="all"):
    out = []
    for t in TOPICS:
        status, raw = http("GET", "/%s/json?poll=1&since=%s" % (urllib.parse.quote(t.strip()), since), timeout=20)
        for line in raw.decode("utf-8", "replace").splitlines():
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("event") == "message":
                out.append(m)
            elif m.get("error") or m.get("http"):
                # ntfy can stop a poll part-way with HTTP 200 and an error line (e.g. its daily bandwidth limit).
                # A cut-off list is not the inbox: fail loudly instead of returning half of it.
                raise RuntimeError("ntfy stopped the %s list part-way: %s" % (t.strip(), m.get("error") or m.get("http")))
    if switch_on(READABLE_SWITCH):
        out = readable_merge(out)                # the quiet rows live only in the readable store (issue 45)
    for source in MESSAGE_SOURCES:
        out = out + source()[0]                  # alerts the agent archived before they were ever shown
    out.sort(key=lambda m: m.get("time", 0), reverse=True)
    return out


# A scheduled job's successful run that does not say it needs the owner arrives already read (issue 65): kept as
# history in the inbox, never counted as unread. The owner can still mark it unread; a high-priority item never is.
HISTORY_TAG = "history"


def arrives_read(m):
    return HISTORY_TAG in (m.get("tags") or []) and int(m.get("priority") or 3) < 4


def inbox_items(view="inbox", limit=200):
    st = _load_state()
    readable = switch_on(READABLE_SWITCH)
    notes = {}
    for source in MESSAGE_SOURCES:
        notes.update(source()[1])
    items = []
    for m in _messages():
        s = st.get(m["id"], {})
        tags = m.get("tags") or []
        it = {"id": m["id"], "time": m.get("time", 0), "title": m.get("title", ""), "message": m.get("message", ""),
              "priority": m.get("priority", 3), "link": m.get("click", ""), "tags": tags,
              "source": "cron" if "cron" in tags else "agent",
              **({"from": item_app(tags)} if item_app(tags) else {}),
              "read": bool(s.get("read", arrives_read(m))), "flag": bool(s.get("flag")), "archived": bool(s.get("archived"))}
        if readable:
            it.update(details=m.get("details", ""), thread_title=m.get("thread_title", it["title"]))
        n = notes.get(m["id"])
        if n:
            # The agent's check (issue 940): what it did, shown with the item and kept in Archive.
            it["check"] = n
            line = ("What I did: " if n["verdict"] in ("stale", "resolved", "fixed") else
                    "Already checked: " if n["verdict"] == "needs_owner" else "Couldn't verify: ") + n["note"]
            if line not in it["message"]:
                it["message"] = (it["message"].rstrip() + "\n\n" + line).strip()
        items.append(it)
    if readable:
        return readable_inbox(items, view, limit)   # one row per scheduled job, counted the same way
    counts = {"unread": sum(1 for i in items if not i["read"] and not i["archived"]),
              "needs": sum(1 for i in items if not i["read"] and not i["archived"] and i["priority"] >= 4),
              "flagged": sum(1 for i in items if i["flag"] and not i["archived"])}
    if view == "flagged":
        items = [i for i in items if i["flag"] and not i["archived"]]
    elif view == "archive":
        items = [i for i in items if i["archived"]]
    elif view == "all":
        pass
    else:
        items = [i for i in items if not i["archived"]]
    return {"view": view, "counts": counts, "items": items[:max(1, min(int(limit or 200), 500))]}


APP_ID = "a-"          # app inbox feed items (Wizard OS inbox feed v1): "a-<app id>-<key hash>", kept by the shell
APP_KEEP = 60 * 86400   # an app item's mark outlives ntfy's 30 days; dropped 60 days after the activity it covers


def _app_id(i):
    return isinstance(i, str) and i.startswith(APP_ID) and 3 < len(i) <= 128 and all(c.isalnum() or c in "-_" for c in i)


MARK_GONE_GRACE = 3 * 86400   # a notification mark is forgotten only after ntfy has stopped listing it for 3 days


def _prune_marks(st, now):
    """Forget marks for messages ntfy has expired. Never on a partial or failed read: one bad poll must not wipe
    the owner's read/archived state (that brought weeks of old items back as unread)."""
    try:
        live = {m["id"] for m in _messages()}
    except Exception:
        return st
    out = {}
    for k, v in st.items():
        if _app_id(k):
            if now - float(v.get("at") or 0) < APP_KEEP:
                out[k] = v
        elif k in live or _store_mark(k):
            v.pop("gone", None)
            out[k] = v
        else:
            try:
                gone = float(v.get("gone") or now)
            except (TypeError, ValueError):
                gone = now
            if now - gone < MARK_GONE_GRACE:
                v["gone"] = gone
                out[k] = v
    return out


def _store_mark(k):
    """A mark on a readable-inbox store row (issue 45) is kept whatever the switch says: those rows are not in ntfy,
    and turning the switch off for a while must not cost them their read and archived state."""
    if any(keep(k) for keep in KEEP_MARK):
        return True
    return k.startswith("r-") and os.path.exists(os.environ.get("READABLE_DB") or os.path.join(os.path.dirname(STATE_FILE) or ".", "readable.sqlite3"))


def inbox_mark(ids, at=None, **marks):
    ids = [str(i)[:128] if _app_id(str(i)) else str(i)[:40] for i in (ids or [])][:500]
    keep = {k: bool(v) for k, v in marks.items() if k in ("read", "flag", "archived") and v is not None}
    if not ids or not keep:
        raise ValueError("give ids and at least one of read, flag, archived")
    at = at if isinstance(at, dict) else {}
    if switch_on(READABLE_SWITCH):
        ids = readable_expand_ids(ids, keep)[:2000]   # a job's row stands for all of its runs
    now = time.time()
    with _lock:
        st = _load_state()
        for i in ids:
            cur = st.get(i, {})
            cur.update(keep)
            if keep.get("archived"):
                cur["read"] = True
            if _app_id(i):
                # The mark covers the item as it was (its latest activity): newer activity in the app brings it back.
                try:
                    cur["at"] = max(0, min(float(at.get(i, now)), now + 60))
                except (TypeError, ValueError):
                    cur["at"] = now
            st[i] = cur
        st = _prune_marks(st, now)
        _save_state(st)
    return {"ok": True, "changed": len(ids)}


def app_marks():
    st = _load_state()
    return {"marks": {k: {"read": bool(v.get("read")), "archived": bool(v.get("archived")), "at": float(v.get("at") or 0)}
                      for k, v in st.items() if _app_id(k)}}


# ---- Inbox sources: per app, whether its "needs you" items show in the Chats inbox (and, later, on the phone) ----
# One small JSON file beside the marks (never inside inbox.json: marks pruning would drop it). An app that is not
# listed shows in Chats (chats: true). "phone" is reserved for phone notifications; nothing reads it yet.
SOURCES_FILE = os.environ.get("INBOX_SOURCES", os.path.join(os.path.dirname(STATE_FILE) or ".", "sources.json"))
SOURCES_MAX_APPS = 200
SOURCES_MAX_BODY = 4096
_SOURCE_FLAGS = ("chats", "phone")


def _source_app(a):
    return isinstance(a, str) and 0 < len(a) <= 64 and a[0].isalnum() and all(c.islower() or c.isdigit() or c == "-" for c in a)


def _clean_sources(d):
    out = {}
    if isinstance(d, dict):
        for app, v in d.items():
            if _source_app(app) and isinstance(v, dict):
                out[app] = {k: bool(v.get(k, True)) for k in _SOURCE_FLAGS}
            if len(out) >= SOURCES_MAX_APPS:
                break
    return out


def inbox_sources():
    try:
        with open(SOURCES_FILE) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    return {"sources": _clean_sources(d.get("sources") if isinstance(d, dict) else None)}


def set_inbox_source(app, chats=None, phone=None):
    if not _source_app(app):
        raise ValueError("give an app id")
    patch = {k: v for k, v in (("chats", chats), ("phone", phone)) if v is not None}
    if not patch or any(not isinstance(v, bool) for v in patch.values()):
        raise ValueError("give chats and/or phone as true or false")
    with _lock:
        cur = inbox_sources()["sources"]
        if app not in cur and len(cur) >= SOURCES_MAX_APPS:
            raise ValueError("too many apps")
        cur[app] = {**{k: True for k in _SOURCE_FLAGS}, **cur.get(app, {}), **patch}
        # Atomic: a temp file in the same folder, flushed to disk, then renamed over the old one.
        folder = os.path.dirname(SOURCES_FILE) or "."
        fd, tmp = tempfile.mkstemp(prefix=".sources-", suffix=".tmp", dir=folder)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"sources": cur}, f)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o666)
            os.replace(tmp, SOURCES_FILE)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    return {"ok": True, "sources": cur}


# ---- Routes: where each source's notifications go, ONE place each (Miguel, 2 Nov 2026) ----
# Chats (a thread that waits), Badge (a count on its icon), Morning report ("daily": one line in tomorrow's report) or Off (only
# this app's history). Stored on the box, so every device shows the same choice. Sources: an app id, "notifications"
# (the agent's own alerts) or "system:<kind>" for notices about Wizard itself. Daily is for System only: an app's own
# items (Mail, Messenger) would lose their point if they waited a day. The agent's own alerts (about no app) only ever
# wait in Chats (Miguel, 5 Nov 2026): no Badge, Daily or Off, so the owner fixes their cause or gives the noise an app.
ROUTES_FILE = os.environ.get("INBOX_ROUTES", os.path.join(os.path.dirname(STATE_FILE) or ".", "routes.json"))
ROUTE_TO = ("chats", "badge", "daily", "off")
SYSTEM_KINDS = {
    "app-updates": ("App updates", r"(\d+ apps? updated|App updates need a look)"),
    "connections": ("App connections", r"(App connection added|Connection needs your OK)"),
    "wizard-updates": ("Wizard updates", r"(App Manager updated|Wizard OS updated|Your release needs you to finish an update)"),
}
ROUTE_DEFAULTS = {"notifications": "chats", **{"system:" + k: "daily" for k in SYSTEM_KINDS}}
ROUTES_MAX = 300
ROUTE_HOOKS = []   # fn(changes) after a saved change (the phone router takes an app's notifications away)
# What a source is called (the Morning Report's Overnight lines use these, so its picker knows which line is which).
ROUTE_NAMES = {"notifications": "Notifications", **{"system:" + k: v[0] for k, v in SYSTEM_KINDS.items()}}


# Morning Report sections (format wizard.report-section/1): "report:<section id>", e.g. report:wizard-health or
# report:wizard-calendar.today. A section lives in the Morning report (default) or is Off; Chats and Badge are refused
# until an app can send its section on its own, so a section is never lost between places.
REPORT_TO = ("daily", "off")
REPORT_ROUTES = {"prefix": "report:", "default": "daily", "allowed": list(REPORT_TO)}


def _report_id(i):
    import re
    return isinstance(i, str) and bool(re.fullmatch(r"report:[a-z0-9][a-z0-9-]{0,47}(\.[a-z0-9][a-z0-9-]{0,31})?", i))


def _route_id(i):
    if not isinstance(i, str):
        return False
    if i.startswith("system:"):
        return i[7:] in SYSTEM_KINDS
    if i.startswith("report:"):
        return _report_id(i)
    return _source_app(i)


def _daily_ok(i):
    return i == "notifications" or i.startswith("system:") or _report_id(i)


CHATS_ONLY = ("notifications",)
CHATS_ONLY_MSG = "The agent's own notifications always wait in Chats"


def _route_ok(k, v):
    if k in CHATS_ONLY:
        return v == "chats"
    if v not in ROUTE_TO or (v == "daily" and not _daily_ok(k)):
        return False
    return v in REPORT_TO if k.startswith("report:") else True


def _clean_routes(d):
    out = {}
    if isinstance(d, dict):
        for k, v in d.items():
            if _route_id(k) and _route_ok(k, v):
                out[k] = v
            if len(out) >= ROUTES_MAX:
                break
    return out


def inbox_routes():
    try:
        with open(ROUTES_FILE) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    raw = d.get("routes") if isinstance(d, dict) else None
    saved = _clean_routes(raw)
    for k in CHATS_ONLY:   # an old saved Badge/Daily/Off for them reads as Chats
        if isinstance(raw, dict) and k in raw:
            saved[k] = "chats"
    return {"routes": saved, "defaults": dict(ROUTE_DEFAULTS), "names": ROUTE_NAMES, "report": REPORT_ROUTES,
            "phone": _clean_phone(d.get("phone") if isinstance(d, dict) else None), "phone_levels": list(PHONE_LEVELS),
            "saved": bool(saved) or bool(isinstance(d, dict) and d.get("saved"))}


# What buzzes the owner's phone, per source (wizard-os issue 1197, shell switch wizard/phone-notify-choice, off by
# default): "all", "needs" (only what needs the owner) or "none". Sources: "chats" (agent replies), "notifications"
# (the agent's own notes) or an app id. Kept beside the routes, so every device and the Android app's background reader
# (it already reads api/routes on every pass) see the same choice. Only the Android app reads it, and only while the
# owner's switch is on; a source with no saved level uses the phone's own default. Nothing else here reads it.
PHONE_LEVELS = ("all", "needs", "none")


def _clean_phone(d):
    out = {}
    if isinstance(d, dict):
        for k, v in d.items():
            if _source_app(k) and v in PHONE_LEVELS:
                out[k] = v
            if len(out) >= ROUTES_MAX:
                break
    return out


def set_inbox_routes(changes, phone=None):
    """changes: {source id: chats|badge|daily|off}. Unknown ids, values or a Daily an app can't take are refused.
    phone: {source id: all|needs|none}, the phone levels (either may be left out, not both)."""
    if phone is not None:
        if not isinstance(phone, dict) or not phone:
            raise ValueError("give phone as {source: all|needs|none}")
        for k, v in phone.items():
            if not _source_app(k):
                raise ValueError("unknown source: %s" % str(k)[:70])
            if v not in PHONE_LEVELS:
                raise ValueError("phone must be all, needs or none")
        if changes is None:
            changes = {}
    if not isinstance(changes, dict) or (not changes and not phone):
        raise ValueError("give routes as {source: chats|badge|daily|off}")
    for k, v in changes.items():
        if not _route_id(k):
            raise ValueError("unknown source: %s" % str(k)[:70])
        if v not in ROUTE_TO:
            raise ValueError("route must be chats, badge, daily or off")
        if k in CHATS_ONLY and v != "chats":
            raise ValueError(CHATS_ONLY_MSG)
        if v == "daily" and not _daily_ok(k):
            raise ValueError("%s can't wait for the morning report" % k)
        if k.startswith("report:") and v not in REPORT_TO:
            raise ValueError("a report section is in the Morning report or Off")
    with _lock:
        now = inbox_routes()
        cur, levels = now["routes"], now["phone"]
        cur.update(changes)
        levels.update(phone or {})
        if len(cur) > ROUTES_MAX or len(levels) > ROUTES_MAX:
            raise ValueError("too many sources")
        folder = os.path.dirname(ROUTES_FILE) or "."
        fd, tmp = tempfile.mkstemp(prefix=".routes-", suffix=".tmp", dir=folder)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"routes": cur, "phone": levels, "saved": bool(cur) or now["saved"]}, f)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o666)
            os.replace(tmp, ROUTES_FILE)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    for hook in ROUTE_HOOKS if changes else ():
        try:
            hook(changes)
        except Exception as e:   # the choice is saved; a hook never undoes it
            print("route hook error: %s: %s" % (type(e).__name__, e), flush=True)
    return {"ok": True, "routes": cur, "defaults": dict(ROUTE_DEFAULTS), "phone": levels, "saved": True}


def system_kind(it):
    """Which System kind an item is: its sender's tags (wizard-system + kind), else its known title. None if not System."""
    import re
    tags = [str(t) for t in (it.get("tags") or [])]
    if "wizard-system" in tags:
        for k in SYSTEM_KINDS:
            if k in tags:
                return k
    title = str(it.get("title") or "").strip()
    for k, (_, rx) in SYSTEM_KINDS.items():
        if re.fullmatch(rx, title, re.I):
            return k
    return None


def needs_you(it):
    import re
    return "needs-you" in (it.get("tags") or []) or int(it.get("priority") or 3) >= 4 or \
        bool(re.search(r"need(s)? (a look|your OK|you)", str(it.get("title") or ""), re.I))


def item_route_id(it):
    app = item_app(it.get("tags"))
    if app and not needs_you(it):
        return app
    k = system_kind(it)
    return "system:" + k if k and not needs_you(it) else "notifications"


def daily_items(hours=24, now=None):
    """What waits for the Morning Report: items of the last `hours` whose source is set to Daily, grouped by source.
    Something that needs the owner is never here (it follows Notifications' own choice)."""
    now = now or time.time()
    try:
        hours = max(1, min(int(hours), 72))
    except (TypeError, ValueError):
        hours = 24
    r = inbox_routes()
    routes = {**r["defaults"], **r["routes"]}
    groups = {}
    for it in inbox_items("all", 500)["items"]:
        if now - float(it.get("time") or 0) > hours * 3600:
            continue
        rid = item_route_id(it)
        if routes.get(rid) != "daily":
            continue
        g = groups.setdefault(rid, {"source": rid, "name": SYSTEM_KINDS[rid[7:]][0] if rid.startswith("system:") else "Notifications", "items": []})
        g["items"].append({"id": it["id"], "time": it["time"], "title": it["title"], "message": it["message"][:500]})
    return {"hours": hours, "groups": list(groups.values())}


@tool("notifications_inbox", "Read the owner's notification inbox (agent notes and scheduled-job results) with what they "
      "have read, flagged or archived. Use it to answer 'what came in', 'what failed overnight' or 'what did I flag'.",
      {"view": {"type": "string", "enum": ["inbox", "flagged", "archive", "all"], "description": "default inbox"},
       "unread_only": {"type": "boolean", "description": "only unread items"},
       "limit": {"type": "integer", "description": "max items, default 30"}})
def notifications_inbox(view="inbox", unread_only=False, limit=30):
    _box_only()
    d = inbox_items(view, 500)
    items = [i for i in d["items"] if not (unread_only and i["read"])][:max(1, min(int(limit or 30), 200))]
    for i in items:
        i["time"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(i["time"]))
        i["message"] = i["message"][:600]
        if "runs" in i:
            i["runs"] = [{"id": r["id"], "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["time"])),
                          "failed": r["priority"] >= 4, "read": r["read"]} for r in i["runs"][:20]]
    return {"counts": d["counts"], "items": items}


@tool("notifications_mark", "Mark inbox items read, unread, flagged or archived for the owner, when they ask.",
      {"ids": {"type": "array", "items": {"type": "string"}, "description": "item ids from notifications_inbox"},
       "read": {"type": "boolean"}, "flag": {"type": "boolean"}, "archived": {"type": "boolean"}},
      ["ids"])
def notifications_mark(ids, read=None, flag=None, archived=None):
    _box_only()
    return inbox_mark(ids, read=read, flag=flag, archived=archived)


def _json(code, obj):
    return code, "application/json", json.dumps(obj).encode()


# ---- Notification pictures: MEDIA:/abs/path lines in a body show as thumbnails ----
# Read-only, image files only, under an explicit allowlist of roots (mounted read-only at the same paths).
# Every path is resolved with realpath first, so ../ and symlinks that leave a root are refused.
MEDIA_ROOTS = [os.path.realpath(r) for r in os.environ.get("INBOX_MEDIA_ROOTS", "").split(":") if r.strip().startswith("/")]
MEDIA_MAX = int(os.environ.get("INBOX_MEDIA_MAX", str(8 << 20)))
MEDIA_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}


def _sniff(head):
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return ""


def media_file(raw):
    """(status, content_type, bytes) for one allowed image; never a listing, never a non-image."""
    raw = str(raw or "")
    if not raw.startswith("/") or len(raw) > 1000 or "\x00" in raw:
        return _json(400, {"error": "bad path"})
    real = os.path.realpath(raw)
    if not any(real.startswith(root.rstrip("/") + "/") for root in MEDIA_ROOTS):
        return _json(404, {"error": "not found"})
    want = MEDIA_TYPES.get(os.path.splitext(real)[1].lower())
    if not want:
        return _json(404, {"error": "not found"})
    try:
        fd = os.open(real, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return _json(404, {"error": "not found"})
    try:
        st = os.fstat(fd)
        if (st.st_mode & 0o170000) != 0o100000:  # regular files only
            return _json(404, {"error": "not found"})
        if st.st_size > MEDIA_MAX:
            return _json(413, {"error": "image too large"})
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read(MEDIA_MAX + 1)
    finally:
        os.close(fd)
    if len(data) > MEDIA_MAX:
        return _json(413, {"error": "image too large"})
    if _sniff(data[:16]) != want:
        return _json(415, {"error": "not an image"})
    return 200, want, data


@route(INBOX)
def inbox_route(method, path, query, headers, body):
    sub = path[len(INBOX):] if path.startswith(INBOX) else ""
    q = urllib.parse.parse_qs(query)
    if method == "GET" and sub in ("", "index.html"):
        html = MINIMAL_HTML if (q.get("layout") or [""])[0] == "minimal" else PAGE_HTML.replace('<script defer', '<script src="layout.js"></script><script defer')
        return 200, "text/html; charset=utf-8", html.encode()
    if method == "GET" and sub in MINIMAL_ASSETS:
        mime, content = MINIMAL_ASSETS[sub]
        return 200, mime + "; charset=utf-8", content.encode()
    if method == "GET" and sub == "inbox.js":
        return 200, "text/javascript; charset=utf-8", PAGE_JS.encode()
    if method == "GET" and sub == "inbox.css":
        return 200, "text/css; charset=utf-8", PAGE_CSS.encode()
    if method == "GET" and sub == "api/items":
        return _json(200, inbox_items((q.get("view") or ["inbox"])[0], (q.get("limit") or [200])[0]))
    if method == "GET" and sub == "api/count":
        return _json(200, inbox_items("inbox", 1)["counts"])
    if method == "POST" and sub == "api/mark":
        # JSON only: a form on another site cannot send this without a CORS preflight, which is never granted.
        if not headers.get("content-type", "").startswith("application/json"):
            return _json(415, {"error": "send application/json"})
        d = json.loads(body or b"{}")
        r = inbox_mark(d.get("ids"), at=d.get("at"), read=d.get("read"), flag=d.get("flag"), archived=d.get("archived"))
        if d.get("read") is True and RECHECK and isinstance(d.get("ids"), list):
            opened = [str(i)[:128] for i in d["ids"][:20]]
            # The owner opened it: the agent checks it again (issue 940), in the background so the tap never waits.
            threading.Thread(target=lambda: [hook(i, "open") for i in opened for hook in RECHECK], daemon=True).start()
        return _json(200, r)
    if sub == "api/switches":
        return switches_route(method, headers, body)
    if method == "GET" and sub == "api/marks":
        return _json(200, app_marks())
    if method == "GET" and sub == "api/sources":
        return _json(200, inbox_sources())
    if method == "POST" and sub == "api/sources":
        # JSON only and small: { "app": "<id>", "chats": true|false, "phone": true|false }.
        if not headers.get("content-type", "").startswith("application/json"):
            return _json(415, {"error": "send application/json"})
        if len(body or b"") > SOURCES_MAX_BODY:
            return _json(413, {"error": "request too large"})
        try:
            d = json.loads(body or b"{}")
        except ValueError:
            return _json(400, {"error": "bad json"})
        if not isinstance(d, dict):
            return _json(400, {"error": "send an object"})
        try:
            return _json(200, set_inbox_source(d.get("app"), chats=d.get("chats"), phone=d.get("phone")))
        except ValueError as e:
            return _json(400, {"error": str(e)})
    if method == "GET" and sub == "api/routes":
        return _json(200, inbox_routes())
    if method == "POST" and sub == "api/routes":
        # JSON only and small: { "routes": { "<source>": "chats"|"badge"|"daily"|"off" },
        #                         "phone": { "<source>": "all"|"needs"|"none" } } (either one, or both).
        if not headers.get("content-type", "").startswith("application/json"):
            return _json(415, {"error": "send application/json"})
        if len(body or b"") > SOURCES_MAX_BODY * 4:
            return _json(413, {"error": "request too large"})
        try:
            d = json.loads(body or b"{}")
        except ValueError:
            return _json(400, {"error": "bad json"})
        try:
            if not isinstance(d, dict):
                return _json(400, {"error": "send an object"})
            return _json(200, set_inbox_routes(d.get("routes"), phone=d.get("phone")))
        except ValueError as e:
            return _json(400, {"error": str(e)})
    if method == "GET" and sub == "api/daily":
        return _json(200, daily_items((q.get("hours") or [24])[0]))
    if method == "GET" and sub.startswith("media/"):
        # /notifications/media/<absolute path>: the path keeps its image extension so the shell's viewer opens it.
        return media_file("/" + urllib.parse.unquote(sub[len("media/"):]))
    if method == "GET" and sub == "healthz":
        return _json(200, {"ok": True, "view_revision": MINIMAL_REVISION})
    return _json(404, {"error": "not found"})


PAGE_HTML = """<!doctype html>
<html lang="en" data-app="notifications">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark light">
<title>Notifications</title>
<script>try { if (window.parent !== window) document.documentElement.classList.add('wz-hosted'); } catch (e) { document.documentElement.classList.add('wz-hosted'); }</script>
<link rel="stylesheet" href="inbox.css">
<script src="/wizard-os-home/core/app-client.js" onerror="this.remove()"></script>
<script defer src="inbox.js"></script>
</head>
<body>
<div class="wz-app">
  <header class="wz-head"><h1>Notifications</h1></header>
  <nav class="nt-tabs" role="tablist">
    <button role="tab" data-view="inbox" aria-selected="true">Inbox <small id="c-inbox"></small></button>
    <button role="tab" data-view="flagged" aria-selected="false">Flagged <small id="c-flagged"></small></button>
    <button role="tab" data-view="archive" aria-selected="false">Archive</button>
    <button class="nt-allread" id="allread" type="button">Mark all read</button>
  </nav>
  <main class="wz-scroll" id="scroll"><ul class="wz-list" id="list"></ul>
    <div class="wz-empty" id="empty" hidden><div class="wz-tile">&#128276;</div><strong>Nothing here</strong><p id="empty-p">Scheduled jobs and your Wizard's notes land here.</p></div>
  </main>
  <p class="wz-status" id="status" role="status" aria-live="polite"></p>
</div>
</body>
</html>
"""

PAGE_CSS = """
:root { --ink: var(--wz-text, #f3efff); --ink-2: var(--wz-text-secondary, #b9b0d8); --ink-3: var(--wz-text-muted, #a59abf);
  --line-2: var(--wz-border, rgba(205,190,255,.24)); --line: color-mix(in srgb, var(--line-2) 55%, transparent);
  --fill: color-mix(in srgb, var(--ink) 6%, transparent); --fill-2: color-mix(in srgb, var(--ink) 10%, transparent);
  --accent: var(--wz-accent, #b99bff); --on-accent: var(--wz-on-accent, #160b32); --canvas: var(--wz-canvas, #05030c);
  --danger: #ff8f8f; --amber: #ffbe55; --font: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; color-scheme: dark; }
html[data-color-scheme="light"] { color-scheme: light; --danger: #b42318; --amber: #a15c00; }
*, *::before, *::after { box-sizing: border-box; }
html, body { height: 100%; margin: 0; }
body { font: 15px/1.4 var(--font); color: var(--ink); background: transparent; -webkit-font-smoothing: antialiased; overscroll-behavior: none; }
html:not(.wz-hosted) body { background: var(--canvas); }
button { font: inherit; color: inherit; cursor: pointer; border: 0; background: none; padding: 0; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.wz-app { display: flex; flex-direction: column; height: 100%; max-width: 680px; margin: 0 auto; }
.wz-head { flex: none; padding: 18px 18px 4px; }
.wz-head h1 { margin: 0; font-size: 26px; font-weight: 750; letter-spacing: -.02em; }
html.wz-hosted .wz-head { display: none; }
.nt-tabs { flex: none; display: flex; gap: 6px; align-items: center; padding: 10px 10px 6px; overflow-x: auto; scrollbar-width: none; }
.nt-tabs::-webkit-scrollbar { display: none; }
.nt-tabs [role=tab] { flex: none; white-space: nowrap; height: 32px; padding: 0 12px; border-radius: 99px; font-size: 14px; font-weight: 600; color: var(--ink-2); background: var(--fill); }
.nt-tabs [role=tab][aria-selected=true] { color: var(--on-accent); background: var(--accent); }
.nt-tabs small { font-size: 12px; font-weight: 700; opacity: .8; margin-left: 2px; }
.nt-allread { flex: none; white-space: nowrap; margin-left: auto; font-size: 13px; color: var(--ink-3); padding: 6px 8px; border-radius: 8px; }
.wz-scroll { flex: 1; min-height: 0; overflow-y: auto; padding: 2px 10px 16px; scrollbar-width: none; }
.wz-list { list-style: none; margin: 0; padding: 0; }
.nt-item { border-radius: 14px; }
.nt-item + .nt-item { margin-top: 2px; }
.nt-row { display: flex; gap: 12px; width: 100%; padding: 10px 8px; border-radius: 14px; text-align: left; align-items: flex-start; }
.nt-row:active { background: var(--fill); }
@media (hover: hover) { .nt-row:hover { background: var(--fill); } }
.nt-dot { flex: none; width: 8px; height: 8px; margin-top: 7px; border-radius: 50%; background: transparent; }
.nt-item.unread .nt-dot { background: var(--accent); }
.nt-item.unread.p4 .nt-dot, .nt-item.unread.p5 .nt-dot { background: var(--danger); }
.nt-main { flex: 1; min-width: 0; }
.nt-top { display: flex; gap: 8px; align-items: baseline; }
.nt-top b { flex: 1; min-width: 0; font-size: 15px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.nt-item:not(.unread) .nt-top b { font-weight: 500; color: var(--ink-2); }
.nt-top time { flex: none; font-size: 12px; color: var(--ink-3); }
.nt-src { display: inline-block; font-weight: 800; color: var(--danger); margin-right: 5px; }
.nt-flag { color: var(--amber); font-size: 13px; }
.nt-msg { margin: 2px 0 0; font-size: 13.5px; color: var(--ink-3); display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; }
.nt-item.open .nt-msg { display: block; white-space: pre-wrap; color: var(--ink-2); -webkit-line-clamp: none; }
.nt-acts { display: none; gap: 6px; padding: 0 8px 10px 28px; flex-wrap: wrap; }
.nt-item.open .nt-acts { display: flex; }
.nt-acts button, .nt-acts a { height: 30px; padding: 0 12px; border-radius: 99px; font-size: 13px; font-weight: 600; background: var(--fill); color: var(--ink); display: inline-flex; align-items: center; text-decoration: none; }
.nt-acts .on { color: var(--amber); }
.wz-empty { padding: 44px 24px; text-align: center; color: var(--ink-3); }
.wz-tile { margin: 0 auto 14px; width: 52px; height: 52px; border-radius: 18px; display: grid; place-items: center; font-size: 24px; background: var(--fill); }
.wz-empty strong { display: block; margin-bottom: 4px; font-size: 16px; color: var(--ink); }
.wz-empty p { margin: 0 auto; max-width: 32ch; font-size: 14px; }
.wz-status { flex: none; margin: 0; padding: 0 18px 6px; font-size: 13px; color: var(--danger); }
.wz-status:empty { padding: 0; }
html[data-skin="signal"] .nt-row, html[data-skin="signal"] .nt-tabs [role=tab], html[data-skin="signal"] .nt-acts button { border-radius: 2px; }
"""

PAGE_JS = r"""'use strict';
(() => {
  const el = id => document.getElementById(id);
  let view = 'inbox', items = [], open = '';
  const ago = t => { const s = Date.now() / 1000 - t; if (s < 60) return 'now'; if (s < 3600) return Math.floor(s / 60) + 'm';
    if (s < 86400) return Math.floor(s / 3600) + 'h'; const d = new Date(t * 1000); return d.toLocaleDateString(undefined, { day: 'numeric', month: 'short' }); };
  const say = t => { el('status').textContent = t || ''; };
  async function api(path, data) {
    const r = await fetch('api/' + path, data ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) } : { cache: 'no-store' });
    const b = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(b.error || 'Notifications are not reachable right now.');
    return b;
  }
  const plain = t => String(t || '').replace(/\[([^\]]+)\]\((https?:[^)]+)\)/g, (m, t) => t).replace(/^\s*[-*]\s+/gm, '').replace(/\*\*|`/g, '').trim();
  function node(tag, cls, text) { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; }
  function row(it) {
    const li = node('li', 'nt-item p' + it.priority + (it.read ? '' : ' unread') + (open === it.id ? ' open' : ''));
    li.dataset.id = it.id;
    const b = node('button', 'nt-row'); b.type = 'button'; b.dataset.act = 'toggle'; b.setAttribute('aria-expanded', String(open === it.id));
    b.appendChild(node('span', 'nt-dot'));
    const m = node('span', 'nt-main'), top = node('span', 'nt-top');
    const title = node('b'); if (it.priority >= 4) title.appendChild(node('span', 'nt-src', '!'));
    title.appendChild(document.createTextNode((it.title || it.message.split('\n')[0]).replace(/^Failed: /, '')));
    top.appendChild(title); if (it.flag) top.appendChild(node('span', 'nt-flag', '\u2691'));
    const tm = node('time', '', ago(it.time)); tm.dateTime = new Date(it.time * 1000).toISOString(); top.appendChild(tm);
    m.appendChild(top); m.appendChild(node('p', 'nt-msg', plain(it.message))); b.appendChild(m); li.appendChild(b);
    const acts = node('div', 'nt-acts');
    const btn = (act, label, on) => { const x = node('button', on ? 'on' : '', label); x.type = 'button'; x.dataset.act = act; acts.appendChild(x); };
    btn('flag', it.flag ? '\u2691 Flagged' : '\u2690 Flag', it.flag);
    btn('read', it.read ? 'Mark unread' : 'Mark read');
    btn('archive', it.archived ? 'Move to inbox' : 'Archive');
    if (/^https:\/\//.test(it.link || '')) { const a = node('a', '', 'Open'); a.href = it.link; a.target = '_blank'; a.rel = 'noopener'; acts.appendChild(a); }
    li.appendChild(acts);
    return li;
  }
  function paint(d) {
    items = d.items; const c = d.counts;
    el('c-inbox').textContent = c.unread ? String(c.unread) : '';
    el('c-flagged').textContent = c.flagged ? String(c.flagged) : '';
    el('list').replaceChildren(...items.map(row));
    el('empty').hidden = items.length > 0;
    el('empty-p').textContent = view === 'flagged' ? 'Flag a notification to keep it here.' : view === 'archive' ? 'Archived notifications stay here for 30 days.' : 'Scheduled jobs and your Wizard\u2019s notes land here.';
    el('allread').hidden = view !== 'inbox' || !c.unread;
    try { parent !== window && parent.postMessage({ type: 'wizard:notifications:count', unread: c.unread, needs: c.needs }, location.origin); } catch (e) {}
  }
  async function load() { try { paint(await api('items?view=' + view)); say(''); } catch (e) { say(e.message); } }
  async function mark(ids, marks) { try { await api('mark', Object.assign({ ids }, marks)); await load(); } catch (e) { say(e.message); } }
  document.addEventListener('click', e => {
    const tab = e.target.closest('[role=tab]');
    if (tab) { view = tab.dataset.view; open = ''; document.querySelectorAll('[role=tab]').forEach(t => t.setAttribute('aria-selected', String(t === tab))); el('scroll').scrollTop = 0; return load(); }
    if (e.target.closest('#allread')) return mark(items.filter(i => !i.read).map(i => i.id), { read: true });
    const a = e.target.closest('[data-act]'); const li = e.target.closest('.nt-item'); if (!a || !li) return;
    const it = items.find(i => i.id === li.dataset.id); if (!it) return;
    if (a.dataset.act === 'toggle') { open = open === it.id ? '' : it.id; if (open && !it.read) return mark([it.id], { read: true }); return paint({ items, counts: countsNow() }); }
    if (a.dataset.act === 'flag') return mark([it.id], { flag: !it.flag });
    if (a.dataset.act === 'read') return mark([it.id], { read: !it.read });
    if (a.dataset.act === 'archive') { open = ''; return mark([it.id], { archived: !it.archived }); }
  });
  function countsNow() { return { unread: Number(el('c-inbox').textContent || 0), flagged: Number(el('c-flagged').textContent || 0), needs: 0 }; }
  // Back inside the shell: an open item closes first.
  window.__wizardCloseOverlay = () => { if (!open) return false; open = ''; paint({ items, counts: countsNow() }); return true; };
  document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
  setInterval(() => { if (!document.hidden) load(); }, 60000);
  load();
})();
"""
