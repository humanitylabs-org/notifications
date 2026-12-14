# Notifications

Your Wizard's own notification server: unmodified [ntfy](https://ntfy.sh) on your box. The agent tells you when something is done or needs you.

A [Wizard app](https://www.aiwizards.com/wizard-apps): install it from the Wizard Apps screen, or with the Wizard App Manager on any box running stock [Runtipi](https://runtipi.io). It fills the `notifications` system spot.

- `wizard.md`: what the app is and what it gives the agent (spec: wizard.md v0.2).
- `runtipi/`: stock Runtipi `config.json` and `docker-compose.yml`. The engine is the official `binwiederhier/ntfy` image, pinned by digest, unchanged.
- `mcp/`: the app's MCP front (`front.py` + `tools.py`), run from the app's read-only source copy (`runtime.package: source`, `python /app/mcp/run.py`). It serves `/mcp` (tools `notify`, `notifications_recent`, `notifications_inbox`, `notifications_mark`, box-only), the inbox at `/notifications/`, the scheduled-job relay (`mcp/relay.py`), the readable inbox behind its switch (`mcp/readable.py`), and passes everything else unchanged to ntfy.
- `SKILL.md`: the skill the agent loads when this app is installed.
- `.github/workflows/publish.yml`: every push to `main` re-publishes to the index at apps.aiwizards.com.

## Scheduled jobs

Set **Hermes scheduled jobs folder** in the app's settings to your agent's cron folder (e.g. `/home/you/.hermes/cron`, mounted read-only) and every scheduled-job result lands in the inbox on its own, no Hermes changes. Silent runs stay quiet, an unchanged failure alerts once and then once a day, a changed error or a failure after a success alerts at once, and a post the server doesn't confirm is retried. The first pass looks back 24 hours only. Optional: **Jobs to keep quiet when they succeed** (names or ids) for jobs that show their own badge, such as a morning report. **Which app each job is about** (`CRON_JOB_APPS`, `job=app` pairs such as `Backup check=backup`) tags a job's posts `app:<id>`, so Wizard lists them under that app, with its mark and its own Chats / Badge / Off choice, instead of under your agent; until that app is installed they stay your agent's. The agent's own `notify` takes the same `app` argument. A run that already told you with `notify` (a watcher job: "tell me when X happens") posts nothing more for its final reply, so each event reaches you once: the agent's `wizard-os` Hermes plugin (Wizard Agent Service) notes each `notify` call a scheduled run makes, by that job's id, in `cron/wizard-notified/`, and the relay reads it from the same folder. Notes from chats and apps don't exist, so they never silence a run; failures, script-only jobs and an agent without the plugin post as before. `CRON_RELAY=off` turns it off.

**Failures go to your agent, not to you.** Add a Hermes cron job named `Failure responder` (deliver `local`) and the relay stops posting failed runs. It keeps them in `cron-failures.json` in the app's inbox folder, where the responder picks them up, fixes the cause and marks each one handled in `cron-failures-ack.json`. The job's next success closes it. You hear about a failure only when the responder says you must act, or as a safety net once per episode if a failure is still open and unhandled after 24 hours (`CRON_ESCALATE_H`). The responder's own runs and crashes always post. Pause or remove the responder and failures post to you again. `CRON_FAILURES=owner` keeps the old behaviour.

## Readable inbox (try it: switch `notifications:readable-inbox`, off by default)

With the switch on, every notification (the agent's `notify`, scheduled-job results and anything published to ntfy through this app) is first kept in `readable.sqlite3` in the app's inbox folder, then rewritten in plain words through the Connection Router (`POST /v1/models/readable/run`, declared in `wizard.md` under `requires.models.readable`; the router address and this app's grant come from the App Manager's `/wizard/grants.json`). Only a "needs you" rewrite is published to ntfy, so only that reaches your phone; "fyi" stays quiet in the inbox (its original words under Details) and routine noise is kept but not shown. A rewrite that fails becomes a quiet, readable copy and is retried (after five minutes, then less often, at most every six hours); a retry of something older than 24 hours never buzzes the phone. Publishing through the app carries text, title, priority, tags and link only (no ntfy attachments or actions), like the owner-local front. A scheduled job's runs share one row. `GET /v1/readable/health` says whether the retry loop and the relay run and how many rewrites wait. With `CRON_FAILURES` left at `auto`, a `cron-relay-settings.json` beside the relay state that says `{"failures": "off"}` stops failed runs from posting (your agent's own recovery lane owns them; warning-sign alerts still post). The switch lives on the box (`switches.json`) at `/notifications/api/switches` (wizard.app-switches/1). With it off nothing changes.

**Moving a box from an owner-local front (the `python /front/front.py` override) to this release** (2.29.0-wizard39 or later, issue 52). The store, marks and relay state are used in place; nothing is copied, moved or reset.

1. Update Notifications to this release in the App Manager, so `wizard.md` declares `requires.models.readable` and the App Manager gives the app its Connection Router grant.
2. Move the override aside (`<runtipi>/user-config/<store>/notifications/docker-compose.yml`; keep a copy) and restart the app (`wam restart notifications`).
3. That's it. When the app's own folder (`inbox/`, mounted at `/data`) holds none of the front's files and the engine's folder (`data/`, also mounted at `/legacy-data`) holds the earlier front's `inbox.json`, `readable.sqlite3` or `cron-relay.json`, the app keeps using that folder in place. Taking over that folder never turns a switch on: the Readable inbox sends notification text to the Connection Router, so it is on only after the owner turns it on himself (each owner flip is recorded in `switches.json` as `_on_by_owner`; at startup a `readable-inbox: true` with no such record is turned back off). A Connection Router on the host network is reached on the same port at `host.docker.internal` (the host's Docker gateway) when its name does not resolve; a router listening on all addresses (`WIZARD_ROUTER_BIND=0.0.0.0`, its default) answers there, and from Connection Router 0.1.10 a router bound to 127.0.0.1 also listens on the Docker gateway for this. Otherwise set `WIZARD_ROUTER_URL` to an address the app's network reaches. An engine locked to one publishing user needs `UPSTREAM_PASSWORD_FILE=/legacy-data/publish-password` (the file in `data/`; user `UPSTREAM_USER`, default `readable`); the shipped engine needs neither.
4. Check: `GET /v1/readable/health` says `"enabled": true`, `"rewrite_retry_running": true` and `"router": {"reachable": true}`, the inbox shows the same rows and unread count as before, and `pending` goes down as the router answers.

To go back, turn the switch off (the store stays as it is) or put the override file back.

## On your phone

Install the free ntfy app, add this server's private address (for example `https://mybox.tail1234.ts.net:8790`), and subscribe to the topic `wizard`. On iPhone, set the optional relay (`https://ntfy.sh`) in the app's settings on the box if you want notifications instantly; it forwards only a wake-up ping, never the text.

## License

ntfy is Apache-2.0 (LICENSE). The packaging in this repo is Apache-2.0 as well.
