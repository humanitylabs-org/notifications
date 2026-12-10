
# ---- Scheduled-job relay: the agent's cron results become notifications ----
# Reads the Hermes cron folder (mounted read-only at CRON_DIR) every few minutes and posts each new run to the
# `cron` topic, so the inbox shows what scheduled jobs did without the agent spending a turn on it. Rules:
# - silent runs ([SILENT], "no change") post nothing;
# - a run that failed in the engine (Hermes' Error section or failed status: tracebacks, paths, job ids, hermes
#   commands) is never posted as it is (wizard-os issue 1515): it is held on the box, the job's next good run drops it,
#   and only a failure that persists (CRON_FAIL_HOLD_MIN, default 60, with no good run, or CRON_FAIL_RUNS, default 3,
#   failed runs in a row) posts once in plain words, then at most once a day while it keeps failing;
# - a failure the agent wrote itself (a [CRON_FAILURE] reply, or a reply about a failure) posts as written: an identical
#   one alerts once, then at most once a day; a changed one, or one that comes back after a success, alerts at once;
# - dated outcomes are never merged (numbers and dates are kept), so each daily report is its own item;
# - jobs listed in CRON_QUIET_JOBS (ids or names) never post a success (an app badge covers them); their
#   failures still alert;
# - a post the server does not confirm is retried on the next pass; it never consumes the run.
# The first pass on a box only looks back CRON_LOOKBACK_H hours, so installing never floods the inbox.
#
# Failures go to the agent, not the owner, once the box has a failure responder: a Hermes cron job named
# CRON_RESPONDER (default "Failure responder", or its id). Then a failed run is not posted; it is kept in the open-
# failures file (cron-failures.json beside the relay state) that the responder watches, fixes and acknowledges in
# cron-failures-ack.json (written by the agent on the host: {"<job id>": <first_seen of the episode it handled>}). The next success of that job
# closes it. Safety net: a failure still open and unacknowledged after CRON_ESCALATE_H hours posts once per episode,
# and the responder's own runs always post (its failures included), so a broken responder is never silent.
# CRON_FAILURES=owner forces the old behaviour (every failure posts); =agent forces routing even without a responder.
#
# CRON_TRUSTED_JOBS (job ids): agent jobs whose replies discuss failures as their subject (e.g. AI reviews); their
# run counts as failed only from Hermes' Error/Status or a [CRON_FAILURE] first line, never from keywords.
# Which app a job is about: CRON_JOB_APPS = "<job id or name>=<app id>, ..." tags that job's posts `app:<app id>`
# (APP_TAG), so the inbox files them under that app (its name, its mark, its own Chats / Badge / Off choice) instead
# of the agent's catch-all group. Unlisted jobs are the agent's own. A shell without that app installed shows them as
# the agent's again, so naming an app that is not installed yet is harmless.
#
# A run that already told the owner with `notify` is not posted again (issue 39): the agent's wizard-os Hermes
# plugin (wizard-agent-service hermes-plugin/wizard-os/cron_notified.py) notes each notify call that a scheduled
# run made, by that run's own job id, in <cron>/wizard-notified/<job id>.jsonl. A success reply of a job with a
# note made during that run (after the job's previous run ended, before this one's file) is left out; its
# notification already said it. Failures, script-only runs and every run without such a note post as before, and
# notifications from chats or apps never write a note, so they can never silence a run.
import hashlib
import re

CRON_DIR = os.environ.get("CRON_DIR", "/hermes-cron")
CRON_TOPIC = os.environ.get("CRON_TOPIC", "cron")
CRON_RELAY = os.environ.get("CRON_RELAY", "on").strip().lower() not in ("off", "0", "false", "no")
CRON_EVERY = max(30, int(os.environ.get("CRON_EVERY_S", "300") or 300))
CRON_LOOKBACK_H = float(os.environ.get("CRON_LOOKBACK_H", "24") or 24)
CRON_TRUSTED = {x.strip().lower() for x in os.environ.get("CRON_TRUSTED_JOBS", "").split(",") if x.strip()}
CRON_QUIET = {x.strip().lower() for x in os.environ.get("CRON_QUIET_JOBS", "").split(",") if x.strip()}
CRON_STATE = os.environ.get("CRON_STATE", os.path.join(os.path.dirname(STATE_FILE) or "/data", "cron-relay.json"))
CRON_FAILURES = os.environ.get("CRON_FAILURES", "auto").strip().lower()
CRON_RESPONDER = {x.strip().lower() for x in os.environ.get("CRON_RESPONDER", "Failure responder").split(",") if x.strip()}
CRON_ESCALATE_H = float(os.environ.get("CRON_ESCALATE_H", "24") or 24)
# A run that failed in the engine (wizard-os issue 1515) is held on the box: the job's next good run drops it, and
# only a failure that persists (no good run CRON_FAIL_HOLD_MIN minutes after the first failed run, or
# CRON_FAIL_RUNS failed runs in a row) posts, once, in plain words. 0 minutes = post at the first failure.
CRON_FAIL_HOLD_S = max(0.0, float(os.environ.get("CRON_FAIL_HOLD_MIN", "60") or 0) * 60)
CRON_FAIL_RUNS = max(1, int(os.environ.get("CRON_FAIL_RUNS", "3") or 3))


def _job_apps(raw):
    out = {}
    for part in str(raw or "").split(","):
        job, _, app = part.partition("=")
        job, app = job.strip().lower(), app.strip().lower()
        if job and APP_ID_RX.fullmatch(app):
            out[job] = app
    return out


CRON_JOB_APPS = _job_apps(os.environ.get("CRON_JOB_APPS", ""))
_EOL = r"[ \t]*(?=\n|\Z)"   # end of line without a dollar sign (compose would interpolate one)
_relay_lock = threading.Lock()


def _jobs(cron_dir):
    try:
        with open(os.path.join(cron_dir, "jobs.json")) as f:
            d = json.load(f)
        jobs = d.get("jobs", d) if isinstance(d, dict) else d
        return [j for j in jobs if isinstance(j, dict) and j.get("id")]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _job_names(cron_dir):
    return {j["id"]: j.get("name") or j["id"] for j in _jobs(cron_dir)}


def _app_tags(job, name):
    app = CRON_JOB_APPS.get(str(job).lower()) or CRON_JOB_APPS.get(str(name).strip().lower())
    return [APP_TAG + app] if app else []


def _is_responder(job, name):
    return job.lower() in CRON_RESPONDER or str(name).strip().lower() in CRON_RESPONDER


def _route_to_agent(cron_dir):
    """True when failures go to the agent's responder instead of the owner."""
    if CRON_FAILURES in ("owner", "off", "no", "0"):
        return False
    if CRON_FAILURES == "agent":
        return True
    return any(_is_responder(j["id"], j.get("name") or "") and j.get("enabled", True) is not False
               and j.get("state", "") != "paused" for j in _jobs(cron_dir))


def _read_json(path, default):
    try:
        with open(path) as f:
            v = json.load(f)
        return v if isinstance(v, type(default)) else default
    except (OSError, ValueError):
        return default


def _write_json(path, value):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(value, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _section(text, name):
    m = list(re.finditer(r"^## %s%s" % (re.escape(name), _EOL), text, re.M))
    if not m:
        return ""
    rest = text[m[-1].end():]
    nxt = re.search(r"^## |^\*\*Response Characters", rest, re.M)
    return (rest[:nxt.start()] if nxt and name != "Response" else rest).strip()


_SILENT_LINE = re.compile(r"\[?\s*(SILENT|NO[_ ]REPLY|NO[_ ]CHANGE)\s*\]?[.!]?", re.I)


def cron_silent(body):
    """Hermes' own rule for autonomous runs (gateway.response_filters.is_autonomous_silence_response): the marker as
    the whole answer, on its own first or last line, or opening it as "[SILENT] ...". Agents often add a short note
    before it ("Already logged.\n\n[SILENT]"); Hermes delivers nothing then, so neither may the inbox."""
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    if not lines:
        return True
    if body.upper().startswith(("[SILENT]", "[NO_REPLY]", "[NO REPLY]")):
        return True
    return any(_SILENT_LINE.fullmatch(c) for c in (body.strip(), lines[0], lines[-1]))


def cron_summarize(text, job=None):
    """(failed, body) for a run worth telling the owner about, or None when the run is silent."""
    status = (re.search(r"^\*\*Status:\*\*[ \t]*(.+)", text, re.M) or [None, ""])[1].strip()
    if any(s in status for s in ("silent", "no_change")):
        return None
    err = _section(text, "Error")
    failed = bool(err) or any(w in status.lower() for w in ("failed", "blocked", "error"))
    if err:
        body = err.strip("`\n ") or "The job failed."
    else:
        resp = _section(text, "Response")
        body = resp or _section(text, "Script Output")
        if not body:
            parts = re.split(r"^---%s" % _EOL, text, maxsplit=1, flags=re.M)
            body = parts[1] if len(parts) > 1 else text.split(status, 1)[-1] if status else ""
    body = body.strip()
    if not body or cron_silent(body):
        return None
    if body.split("\n", 1)[0].strip().upper() == "[CRON_FAILURE]":
        return True, body
    if not err and resp and job and job.lower() in CRON_TRUSTED:
        # Trusted agent jobs (reviews, reports) mention "failed" as their subject; only Hermes' Error/Status or
        # [CRON_FAILURE] marks their run failed.
        return failed, body
    head = body[:240].lower()
    if re.search(r"\b(failed|failure|needs review|needs you|error|stale|not_started|action required)\b", head) and \
            not re.search(r"\b(no|0) (failures|errors)\b|all monitored checks passed", head):
        failed = True
    return failed, body


def engine_failed(text):
    """True when Hermes itself marked the run failed (an Error section or a failed/error/blocked status): the raw
    engine output, as opposed to a reply the agent wrote for the owner."""
    return bool(_section(text, "Error")) or bool(re.search(r"^\*\*Status:\*\*[ \t]*(error|failed|blocked)", text, re.M | re.I))


_REASONS = (
    (r"timed? ?out|timeout|stalled|inactiv|took too long|deadline", "it took too long and was stopped"),
    (r"\b(401|403)\b|unauthori[sz]ed|forbidden|api[ _-]?key|credential|sign[ -]?in|\bauth(?!or)", "the AI service refused its sign-in"),
    (r"\b429\b|rate[ _-]?limit|quota|usage limit|too many requests|insufficient[ _]credit|billing", "the AI service's usage limit was reached"),
    (r"no space|disk full|enospc|out of disk", "the disk is full"),
    (r"permission denied|eacces|not permitted", "it wasn't allowed to open something it needs"),
    (r"connection|network|unreachable|resolve host|dns|refused|temporar|unavailable|\b50[234]\b", "it couldn't reach a service it needs"),
    (r"not found|no such file|modulenotfound|importerror|cannot import|missing", "something it needs is missing"),
)


def plain_reason(text):
    """One plain phrase for why a run failed. Never the raw text: no traceback, paths, ids or commands (issue 1515)."""
    low = str(text or "").lower()
    for rx, phrase in _REASONS:
        if re.search(rx, low):
            return phrase
    return "it stopped with an error"


def failure_message(name, h, now):
    """The one owner post for a failure that persists: what, since when, why in plain words."""
    since = time.strftime("%d %b %H:%M UTC", time.gmtime(float(h.get("first_seen", now))))
    runs = int(h.get("runs", 1))
    tries = "1 try" if runs == 1 else "%d tries in a row" % runs
    return ("%s hasn't worked since %s (%s): %s. The details are kept on your Wizard; ask your agent to look into it "
            "if you need it to run." % (name, since, tries, h.get("reason") or "it stopped with an error"))


def _release_held(held, post, now):
    """Post each held failure that persisted: once per episode, then at most once a day while new runs keep failing."""
    sent = 0
    for job, h in sorted(held.items()):
        posted = float(h.get("posted", 0) or 0)
        if posted and now - float(h.get("last_seen", 0)) > 14 * 86400:
            held.pop(job, None)                     # a removed or long-stopped job: its told episode is forgotten
            continue
        if posted:
            if not (float(h.get("last_seen", 0)) > posted and now - posted >= 86400):
                continue
        elif not h.get("now") and now - float(h.get("first_seen", now)) < CRON_FAIL_HOLD_S \
                and int(h.get("runs", 1)) < CRON_FAIL_RUNS:
            continue
        name = h.get("name") or job
        try:
            ok = post("Failed: " + str(name), failure_message(name, h, now), 4, ["cron", "warning"] + _app_tags(job, name))
        except OSError:
            ok = False
        if not ok:
            break                                   # retried next pass
        h["posted"] = now
        sent += 1
    return sent


NOTIFIED_DIR = "wizard-notified"


def _notified_at(cron_dir, job):
    """Times (epoch s) at which a scheduled run of this job called notify, from the agent's plugin notes."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", job or ""):
        return []
    try:
        with open(os.path.join(cron_dir, NOTIFIED_DIR, job + ".jsonl"), errors="replace") as f:
            lines = f.read().splitlines()[-500:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(float(json.loads(line)["at"]))
        except (ValueError, KeyError, TypeError):
            pass
    return out


def run_notified(cron_dir, job, mt, other_mtimes, notes=None):
    """True when the run whose output file has mtime `mt` called notify itself. A job never runs alongside itself,
    so that run lies between its previous output file (or a day back) and its own file."""
    notes = _notified_at(cron_dir, job) if notes is None else notes
    if not notes:
        return False
    prev = max([m for m in other_mtimes if m < mt - 1] or [mt - 86400])
    return any(prev < at <= mt + 2 for at in notes)


def cron_failure_policy(job, body, failed, alerts, now):
    """(suppress, receipt). Exact-body repeats are quiet for 24 hours; anything else alerts."""
    if not failed:
        alerts.pop(job, None)
        return False, None
    digest = hashlib.sha256(body.encode()).hexdigest()
    prior = alerts.get(job, {})
    suppress = prior.get("digest") == digest and 0 <= now - prior.get("sent_at", 0) < 86400
    return suppress, {"digest": digest, "sent_at": now}


def _failures_off(state_path):
    """Readable inbox (switch notifications:readable-inbox): with CRON_FAILURES left at auto, the box-local
    cron-relay-settings.json {"failures": "off"} (beside the relay state) means the agent's own recovery lane owns failed
    runs, so the relay posts none of them; warning-sign alerts written for the owner still post."""
    if CRON_FAILURES not in ("", "auto", "default") or not switch_on(READABLE_SWITCH):
        return False
    v = _read_json(os.path.join(os.path.dirname(state_path) or ".", "cron-relay-settings.json"), {}).get("failures", "")
    return str(v).strip().lower() in ("off", "0", "false", "no", "agent")


def _cron_post(title, message, priority, tags):
    payload = {"topic": CRON_TOPIC, "title": title[:250], "message": message[:3800], "priority": priority, "tags": tags}
    if switch_on(READABLE_SWITCH):
        return readable_accept(payload)          # plain words; only "needs you" reaches the phone (issue 45)
    status, _ = http("POST", "/", json.dumps(payload).encode(), {"Content-Type": "application/json"}, timeout=20)
    return status == 200


def cron_relay_once(cron_dir=None, state_path=None, post=None, now=None):
    """One pass. Returns {"sent", "skipped"} (or {"off": reason})."""
    cron_dir = cron_dir or CRON_DIR
    state_path = state_path or CRON_STATE
    post = post or _cron_post
    out_dir = os.path.join(cron_dir, "output")
    if not os.path.isdir(out_dir):
        return {"off": "no cron output folder at %s" % out_dir}
    with _relay_lock:
        try:
            with open(state_path) as f:
                st = json.load(f)
        except (OSError, ValueError):
            st = {"since": (now or time.time()) - CRON_LOOKBACK_H * 3600, "done": []}
        done = set(st.get("done", []))
        alerts = st.get("failure_alerts", {})
        held = st.get("held_failures", {})
        quiet_days = st.get("quiet_days", {})
        since = float(st.get("since", 0))
        names = _job_names(cron_dir)
        to_agent = _route_to_agent(cron_dir)
        failures_off = _failures_off(state_path)
        failures_path = os.path.join(os.path.dirname(state_path) or ".", "cron-failures.json")
        open_f = _read_json(failures_path, {}) if to_agent else {}
        files = []
        for job in os.listdir(out_dir):
            d = os.path.join(out_dir, job)
            if os.path.isdir(d):
                for fn in os.listdir(d):
                    if fn.endswith(".md"):
                        p = os.path.join(d, fn)
                        try:
                            files.append((os.stat(p).st_mtime, job, fn, p))
                        except OSError:
                            pass
        mtimes = {}
        for mt, job, fn, p in files:
            mtimes.setdefault(job, []).append(mt)
        sent = skipped = 0
        for mt, job, fn, p in sorted(files):
            key = job + "/" + fn
            if key in done:
                continue
            clock = now or time.time()
            if mt < since or clock - mt < 20:     # older than the first pass, or still being written
                if mt < since:
                    done.add(key)
                continue
            try:
                with open(p, errors="replace") as f:
                    raw = f.read()
            except OSError:
                continue
            s = cron_summarize(raw, job)
            if s is None:
                if not re.search(r"^\*\*Status:\*\*[ \t]*(error|failed|blocked)", raw, re.M | re.I):
                    alerts.pop(job, None)
                    held.pop(job, None)                # the job works again: its held failure is never posted
                    open_f.pop(job, None)              # a clean run closes the agent's open failure
                skipped += 1
                done.add(key)
                continue
            failed, body = s
            name = names.get(job) or (re.search(r"^# Cron Job: (.+)", raw, re.M) or [0, job])[1]
            if failed and failures_off and not body.startswith(("\u26a0", "\U0001f6a8")):
                skipped += 1                       # the recovery lane owns it; the owner hears only its outcome
                done.add(key)
                continue
            if to_agent and not _is_responder(job, name):
                if failed:                             # the agent's job: queue it, tell the owner nothing
                    o = open_f.get(job) or {"first_seen": mt, "runs": 0}
                    o.update(name=str(name), body=body[:3800], last_seen=mt, runs=o.get("runs", 0) + 1,
                             digest=hashlib.sha256(body.encode()).hexdigest()[:16])
                    open_f[job] = o
                    skipped += 1
                    done.add(key)
                    continue
                open_f.pop(job, None)
            responder = to_agent and _is_responder(job, name)
            if responder:                              # it speaks only when the owner must act; its own crash is a failure
                failed = bool(_section(raw, "Error")) or bool(re.search(r"^\*\*Status:\*\*[ \t]*(error|failed)", raw, re.M | re.I))
            if not failed:
                held.pop(job, None)
            elif engine_failed(raw) and body.split("\n", 1)[0].strip().upper() != "[CRON_FAILURE]":
                # The engine's raw failure (traceback, paths, ids, hermes commands) never goes to the owner: it is
                # held here and posts later in plain words only if the job keeps failing (issue 1515).
                h = held.get(job) or {"first_seen": mt, "runs": 0}
                h.update(name=str(name), last_seen=mt, runs=int(h.get("runs", 0)) + 1, reason=plain_reason(body))
                if responder:
                    h["now"] = True                    # a broken responder is never silent: it posts at once
                held[job] = h
                skipped += 1
                done.add(key)
                continue
            suppress, receipt = cron_failure_policy(job, body, failed, alerts, mt)
            if suppress:
                skipped += 1
                done.add(key)
                continue
            if not failed and (job.lower() in CRON_QUIET or str(name).strip().lower() in CRON_QUIET):
                quiet_days.setdefault(fn[:10], key)
                skipped += 1
                done.add(key)
                continue
            if not failed and not responder and run_notified(cron_dir, job, mt, mtimes.get(job, [])):
                print("cron relay: %s already told the owner with notify; its reply is not posted again" % key, flush=True)
                skipped += 1
                done.add(key)
                continue
            when = time.strftime("%d %b %H:%M UTC", time.gmtime(mt))
            try:
                ok = post(("Failed: " if failed else "") + str(name), "%s\n\n%s" % (body, when),
                          4 if failed or responder else 2, ["cron", "warning" if failed or responder else "clock"] + _app_tags(job, name))
            except OSError:
                ok = False
            if not ok:
                break                              # retried next pass; the run and its fingerprint stay unconsumed
            done.add(key)
            if receipt is not None:
                alerts[job] = receipt
            sent += 1
        sent += _release_held(held, post, now or time.time())
        if to_agent:
            sent += _escalate(open_f, _read_json(os.path.join(os.path.dirname(state_path) or ".", "cron-failures-ack.json"), {}), post, now or time.time())
            _write_json(failures_path, open_f)
        keep = sorted(k for k in done if os.path.exists(os.path.join(out_dir, k)))
        quiet_days = dict(sorted(quiet_days.items())[-60:])
        tmp = state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"since": since, "done": keep, "failure_alerts": alerts, "held_failures": held, "quiet_days": quiet_days}, f)
        os.replace(tmp, state_path)
        return {"sent": sent, "skipped": skipped}


def _escalate(open_f, ack, post, now):
    """Safety net: one post per failure episode left open and unacknowledged for CRON_ESCALATE_H hours."""
    sent = 0
    for job, o in sorted(open_f.items()):
        handled = ack.get(job)
        if o.get("escalated") or (handled is not None and float(handled) >= float(o.get("first_seen", 0)) - 1):
            continue
        if now - float(o.get("first_seen", now)) < CRON_ESCALATE_H * 3600:
            continue
        hours = int((now - float(o["first_seen"])) // 3600)
        msg = "Failing for %d hours and the agent has not fixed it yet: %s." % (hours, plain_reason(o.get("body", "")))
        try:
            ok = post("Still failing: " + o.get("name", job), msg, 4, ["cron", "warning"] + _app_tags(job, o.get("name", job)))
        except OSError:
            ok = False
        if ok:
            o["escalated"] = now
            sent += 1
    return sent


def _cron_loop():
    time.sleep(20)                                 # let the engine start first
    while True:
        try:
            r = cron_relay_once()
            if r.get("sent"):
                print("cron relay: sent %d, skipped %d" % (r["sent"], r["skipped"]), flush=True)
        except Exception as e:                     # never take the front down; try again next pass
            print("cron relay error: %s: %s" % (type(e).__name__, e), flush=True)
        time.sleep(CRON_EVERY)


if __name__ == "__main__" and CRON_RELAY and os.path.isdir(CRON_DIR):
    threading.Thread(target=_cron_loop, name="cron-relay", daemon=True).start()
