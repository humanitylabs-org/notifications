# Phone notifications (Wizard OS Android app, no Google push)

Notifications is the box's router for instant phone notifications. Nothing passes through Google (no FCM) or any
other third party: the Wizard OS Android app holds one connection to this box over the owner's Tailscale.

```
app on the box ──POST its inbox feed──▶ Notifications router ──one SSE stream over Tailscale──▶ Android app
   (uses: [notifications])                (routes: Chats · Badge ·                              (one channel per app,
                                            Morning report · Off)                                tap = that app's session)
```

## For apps: send your feed

Declare `uses: [notifications]` in `wizard.md`. The App Manager then puts the app on the link network
`wizard-link-<app>--notifications`, where Notifications answers as `notifications`. Whenever the app's inbox feed
changes (and once at start), POST the whole feed:

```
POST http://notifications:8080/notifications/api/app-feed
Content-Type: application/json

{"inbox": 1, "items": [{"key": "chat:abc", "title": "Carlos", "text": "See you at 5", "time": 1761893000,
  "priority": 3, "actions": [{"id": "reply", "label": "Reply", "input": true}, {"id": "read", "label": "Mark as read"}]}]}
→ 200 {"ok": true, "app": "<your id>", "events": <n>, "route": "chats|badge|daily|off"}
```

- The body is exactly the Wizard OS inbox feed (`GET /<app>/api/inbox`): one item per thing that needs the owner;
  an item leaves the feed when the owner handles it anywhere. Re-sending the same feed is free (it is diffed).
- The app is identified by the link network the request arrives on (Docker names it), never by the body. Requests
  through Tailscale Serve or from any other network get 403.
- Actions: `input` actions become an inline reply on the phone, plain actions a notification button; both are posted
  back by the phone to the app's own `POST /<app>/api/inbox/act` (`{key, action, text}`) as the owner. `ask` actions
  (agent) are not offered on the phone.

## Routing (the owner's choice, saved on the box)

`GET/POST /notifications/api/routes` (Settings › Notifications). Only **Chats** reaches the phone as a notification:

| Route | Phone |
|---|---|
| Chats | `notify` on new or newer activity (`alert: true`), quiet update when only the words change, `clear` when it leaves the feed |
| Badge (default for apps) | `count` only; no words are stored or sent |
| Morning report | not offered for apps (greyed out); nothing |
| Off | nothing |

Moving an app out of Chats sends `clear` for its notifications and forgets their words.

Phone levels (wizard-os issue 1197, shell switch `wizard/phone-notify-choice`, off by default): the same file also
keeps what buzzes the owner's Android phone per source, `{"phone": {"<source>": "all"|"needs"|"none"}}`, where a
source is `chats` (agent replies), `notifications` (the agent's own notes) or an app id. `GET /api/routes` returns it
as `phone` (saved levels only) with `phone_levels`; `POST /api/routes` takes `phone`, `routes` or both, one source at a
time. Only the Android app's own reader (below) reads it, and only while the owner's switch is on.

## For the phone: one stream, nothing lost

```
GET /notifications/api/phone              → {"phone": 1, "stream": "api/phone/stream", "events": "api/phone/events"}
GET /notifications/api/phone/stream?since=<last id>&sid=<server id>      (text/event-stream)
GET /notifications/api/phone/events?since=<last id>&sid=<server id>      (same catch-up as one JSON answer)
```

- First `hello {v, sid, latest}`; then either every event after `since`, or one `reset {items, counts}` snapshot when
  the phone has no cursor, the cursor is older than what is kept (7 days / 5000 events) or the store is new (`sid`
  changed). Then live events as they happen (`id:` = cursor), and `: ping` every 25 s.
- Readers come through Tailscale Serve with a user identity (`Tailscale-User-Login`), never from an app container.
  Set `PHONE_OWNER_LOGIN` to accept only the owner's login.
- Store: `/data/phone.sqlite3` (events, current Chats items, Badge counts).

## For the phone's own reader: a wake-up line

The Android app also reads Notifications' items itself (`GET /notifications/api/items`, per-app channels, its own
rules and watermark; wizard-ux issue 1567). On its own it reads every 30 s while it runs and every 15 minutes after
that, so a locked, dozing phone could see an item late. With the phone switch `wizard/phone-push` on, it keeps one
more connection open (wizard-ux issue 1618):

```
GET /notifications/api/phone/inbox        (text/event-stream)
event: hello   data: {"type":"hello","v":1}                         read once now
event: inbox   data: {"type":"inbox","id":"<item id>","time":<s>}   a new item: read once now
: ping                                                               while quiet: every ?ping= s (20-300), else 50 s
```

- `?ping=<seconds>` (wizard-ux issue 2333): how often the phone wants a ping on a quiet line. The Android app asks for
  240 s and gives up after 720 s, and redials itself when its network changes; each ping wakes the phone's radio, so
  50 s cost about 72 wake-ups an hour. Without it (Phone 0.10.105 and older, which wait 150 s) the box pings every
  `PHONE_INBOX_PING_S` (50) s.

- It follows ntfy's own live subscription of the inbox topics (`INBOX_TOPICS`), so an item is told the moment it is
  published; after the box loses ntfy for a moment it asks ntfy for everything since the last item it saw.
- It carries no words: the phone reads the item through `api/items` as before, so Off and quiet items stay off it.
- Same readers as the phone stream: through Tailscale Serve with a user identity, never another app's container.

Tests: `python -m unittest tests.test_phone` (diff rules, routes, catch-up, sender/reader identity, the real SSE
endpoint on a socket).

## Sealed previews for outside push services (wizard-ux issue 3063)

The Android app needs none of this: it reads the box over Tailscale. Anything that must reach a phone through an
outside push service (Apple APNs for the iPhone app, Google FCM if Android ever uses it) is built only by
`outside_push_payload(install, item)` (`mcp/push_seal.py`), so Apple or Google never carry a readable word.

```
POST /notifications/api/phone/pair   {"name": "iPhone"}        (the owner's own device, same gate as the stream)
→ 200 {"pair": 1, "seal": "aes-256-gcm/1", "install": "<random id>", "install_key": "<b64 32 bytes>",
       "preview_key": "<b64 32 bytes>"}
```

The phone keeps the answer in its secure storage (iOS Keychain); the box keeps it in `push-keys.json` beside the
inbox state, mode 0600 (at most 20 pairings, the oldest goes first). No restart.

What the push service gets (wire format `wizard-push/1`):

```
{"aps": {"alert": {"title": "Wizard", "body": "New message"}, "sound": "default", "mutable-content": 1,
         "thread-id": "<hmac>"},
 "wz": {"v": 1, "i": "<install>", "n": "<b64 12-byte nonce>", "c": "<b64 ciphertext + 16-byte tag>", "t": "<hmac>"}}
```

- `c` is AES-256-GCM under `preview_key`, a fresh random nonce `n` per notification, associated data
  `wizard-push/1|<install>`; it opens to `{"title", "body", "app"}`.
- `thread-id` = HMAC-SHA256(install_key, app) and `t` = HMAC-SHA256(install_key, "<app>/<item key>"), first 32 hex
  characters: grouping and replacing work without a name in clear.
- The phone opens `wz` before showing it (iOS: Notification Service Extension, `mutable-content`). If it can't, the
  generic alert shows. With no key for the install, or any error while sealing, the box sends only the generic alert.
