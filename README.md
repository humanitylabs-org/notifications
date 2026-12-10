# Notifications

Your Wizard's own notification server: unmodified [ntfy](https://ntfy.sh) on your box. The agent tells you when something is done or needs you.

A [Wizard app](https://www.aiwizards.com/wizard-apps): install it from the Wizard Apps screen, or with the Wizard App Manager on any box running stock [Runtipi](https://runtipi.io). It fills the `notifications` system spot.

- `wizard.md`: what the app is and what it gives the agent (spec: wizard.md v0.2).
- `runtipi/`: stock Runtipi `config.json` and `docker-compose.yml`. The engine is the official `binwiederhier/ntfy` image, pinned by digest, unchanged.
- `mcp/`: the app's MCP front (`front.py` + `tools.py`), run from the app's read-only source copy (`runtime.package: source`, `python /app/mcp/run.py`). It serves `/mcp` (tools `notify`, `notifications_recent`, `notifications_inbox`, `notifications_mark`, box-only), the inbox at `/notifications/`, the scheduled-job relay (`mcp/relay.py`), the readable inbox behind its switch (`mcp/readable.py`), and passes everything else unchanged to ntfy.
- `SKILL.md`: the skill the agent loads when this app is installed.
- `.github/workflows/publish.yml`: every push to `main` re-publishes to the index at apps.aiwizards.com.

## Scheduled jobs

Set **Hermes scheduled jobs folder** in the app's settings to your agent's cron folder (e.g. `/home/you/.hermes/cron`, mounted read-only) and every scheduled-job result lands in the inbox on its own, no Hermes changes. Silent runs stay quiet. A run that failed inside the engine (a traceback, file paths, job ids, `hermes cron` commands) is never posted as it is: it stays on the box, the job's next good run drops it, and only a failure that keeps going (no good run within an hour, `CRON_FAIL_HOLD_MIN`, or 3 failed runs in a row, `CRON_FAIL_RUNS`) posts once, in plain words ("Backup check hasn't worked since 09 Dec 23:41 UTC (3 tries in a row): it couldn't reach a service it needs."), then at most once a day. A failure the agent wrote itself alerts once and then once a day, a changed one or one after a success at once, and a post the server doesn't confirm is retried. The first pass looks back 24 hours only. Optional: **Jobs to keep quiet when they succeed** (names or ids) for jobs that show their own badge, such as a morning report. **Which app each job is about** (`CRON_JOB_APPS`, `job=app` pairs such as `Backup check=backup`) tags a job's posts `app:<id>`, so Wizard lists them under that app, with its mark and its own Chats / Badge / Off choice, instead of under your agent; until that app is installed they stay your agent's. The agent's own `notify` takes the same `app` argument. A run that already told you with `notify` (a watcher job: "tell me when X happens") posts nothing more for its final reply, so each event reaches you once: the agent's `wizard-os` Hermes plugin (Wizard Agent Service) notes each `notify` call a scheduled run makes, by that job's id, in `cron/wizard-notified/`, and the relay reads it from the same folder. Notes from chats and apps don't exist, so they never silence a run; failures, script-only jobs and an agent without the plugin post as before. `CRON_RELAY=off` turns it off.

**Failures go to your agent, not to you.** Add a Hermes cron job named `Failure responder` (deliver `local`) and the relay stops posting failed runs. It keeps them in `cron-failures.json` in the app's inbox folder, where the responder picks them up, fixes the cause and marks each one handled in `cron-failures-ack.json`. The job's next success closes it. You hear about a failure only when the responder says you must act, or as a safety net once per episode if a failure is still open and unhandled after 24 hours (`CRON_ESCALATE_H`). The responder's own runs and crashes always post. Pause or remove the responder and failures post to you again. `CRON_FAILURES=owner` keeps the old behaviour.

## Readable inbox (try it: switch `notifications:readable-inbox`, off by default)

With the switch on, every notification (the agent's `notify`, scheduled-job results and anything published to ntfy through this app) is first kept in `readable.sqlite3` in the app's inbox folder, then rewritten in plain words through the Connection Router (`POST /v1/models/readable/run`, declared in `wizard.md` under `requires.models.readable`; the router address and this app's grant come from the App Manager's `/wizard/grants.json`). Only a "needs you" rewrite is published to ntfy, so only that reaches your phone; "fyi" stays quiet in the inbox (its original words under Details) and routine noise is kept but not shown. A rewrite that fails becomes a quiet, readable copy and is retried (after five minutes, then less often, at most every six hours); a retry of something older than 24 hours never buzzes the phone. Publishing through the app carries text, title, priority, tags and link only (no ntfy attachments or actions), like the owner-local front. A scheduled job's runs share one row. `GET /v1/readable/health` says whether the retry loop and the relay run and how many rewrites wait. With `CRON_FAILURES` left at `auto`, a `cron-relay-settings.json` beside the relay state that says `{"failures": "off"}` stops failed runs from posting (your agent's own recovery lane owns them; warning-sign alerts still post). The switch lives on the box (`switches.json`) at `/notifications/api/switches` (wizard.app-switches/1). With it off nothing changes.

**Moving a box from an owner-local front (the `python /front/front.py` override) to this release.** The store, marks and relay state are read in place; nothing is moved or reset.

1. Check the files: `readable.sqlite3`, `inbox.json` and `cron-relay.json` (and `cron-relay-settings.json` if you have one) must be in the folder this app mounts at `/data`, `<runtipi>/app-data/<store>/notifications/inbox/`. If the override mounted another host folder at `/data`, stop the app and copy those files there first.
2. Update Notifications to this release (2.29.0-wizard36 or later) in the App Manager, so `wizard.md` declares `requires.models.readable` and the App Manager gives the app its Connection Router grant.
3. Take the override out: delete the `notifications` service's `command`, `/front` volume and `WIZARD_ROUTER_*` lines from the app's user-config compose (`<runtipi>/user-config/<store>/notifications/docker-compose.yml`; keep a copy), or the whole file if it holds nothing else.
4. Turn the switch on: the Tracker's Try it on humanitylabs-org/notifications#45, or `POST /notifications/api/switches` `{"id": "readable-inbox", "on": true}` from the owner's browser.
5. Restart the app, then check: `GET /v1/readable/health` says `"enabled": true` and `"rewrite_retry_running": true`, the inbox shows the same rows and unread count as before, and `pending` goes down as the router answers.

To go back, turn the switch off (the store stays as it is) or put the override file back.

## On your phone

Install the free ntfy app, add this server's private address (for example `https://mybox.tail1234.ts.net:8790`), and subscribe to the topic `wizard`. On iPhone, set the optional relay (`https://ntfy.sh`) in the app's settings on the box if you want notifications instantly; it forwards only a wake-up ping, never the text.

## License

ntfy is Apache-2.0 (LICENSE). The packaging in this repo is Apache-2.0 as well.
