#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""The heartbeat registry and its hook: the deterministic half of the heartbeat skill (SKILL.md is the other half).

A heartbeat is a session-only cron job that fires a fixed prompt into one Claude Code session, plus a plain-text file
holding that work's goal, checks, constraints and queue. Session-only jobs die with the session and recurring jobs
expire after 7 days, so this registry remembers each heartbeat and the hook tells its session to re-create the job
after a resume or a compaction. Nothing here creates cron jobs itself: only the session can (CronCreate).

  heartbeat.py start NAME --session ID --file PATH [--cron EXPR ...] [--log PATH] [--zoom-every N] [--at WHEN] [--exact]
                                         --cron repeats: a heartbeat may fire on several schedules (hourly by day,
                                         every half hour by night), one cron job per schedule, all with one prompt.
                                         --at queues the start: paused until WHEN, its first fire at WHEN.
                                         --exact fires on the schedule's minutes on the dot (below)
  heartbeat.py pause NAME [--until WHEN] | resume NAME | stop NAME | status
                                         --until: paused until WHEN, then the first fire at WHEN resumes it
  heartbeat.py cadence NAME --cron EXPR ... [--exact | --no-exact]
                                         change only the schedules (the session re-creates the jobs with them)
  heartbeat.py next EXPR [--after WHEN]  the next time a cron expression matches (a check of the matcher)
  heartbeat.py renewed NAME [--job ID ...]
                                         the session re-created the jobs today (records their ids for CronDelete)
  heartbeat.py tick NAME [--today DATE]  one fire: its number, whether a zoom-out is due, whether the job needs renewal
                                         (a paused heartbeat's fire is not counted)
  heartbeat.py idle NAME [--blocked KEY=REASON ...]
                                         pause by the agent's own decision, refused unless nothing is left: every
                                         queue item (q1, q2, ...) is named blocked with a reason, and every command
                                         under the file's "Fallback work" section ran cleanly and printed no item
                                         that is not named blocked. Prints the open items when it refuses (exit 1)
  heartbeat.py prompt NAME               the cron prompt to create
  heartbeat.py notify TITLE [--body TEXT]
                                         reach the operator through the channels in $HEARTBEAT_HOME/notify.json, in
                                         order, stopping at the first that delivers (exit 1 when none did)
  heartbeat.py hook                      SessionStart / PreCompact hook (reads the hook's JSON on stdin)

WHEN is "YYYY-MM-DD HH:MM" or "HH:MM" (the next such time), local time.

Timing. The scheduler offsets a recurring job by up to half its period (an hourly job on minute 0 fired at :11), so a
recurring heartbeat fires near its schedule, not on it. An --exact heartbeat holds one one-shot job at a time, at the
schedule's next minute (a one-shot runs at most 90 s early); each fire's `tick` names the next one-shot (`create`),
and the session creates it before anything else, so the chain is kept by code, not by memory. A paused heartbeat with
an end (`--until`, `--at`) holds a one-shot at that time; the fire it starts resumes the heartbeat (`tick`).

Restarts. Jobs are session-only and die with the session. The SessionStart hook reads this registry and tells the
session that registered a heartbeat which jobs to create: the recurring jobs, the next exact one-shot, or the
one-shot at a pause's end (at once, when that time passed while the session was down). So a heartbeat survives a
restart that resumes its session; a new session does not take over another session's heartbeats.

The registry lives in $HEARTBEAT_HOME (default ~/.claude/heartbeats)/registry.json. $HEARTBEAT_NOW, when set, is the
time every command takes as now (for the checks).
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SKILL = Path(__file__).resolve().parent
PROTOCOL = SKILL / "protocol.md"
HOME = Path(os.environ.get("HEARTBEAT_HOME", Path.home() / ".claude" / "heartbeats"))
REGISTRY = HOME / "registry.json"
NOTIFY = HOME / "notify.json"  # {"channels": [{"name", "argv", "ok"?, "max"?}, ...]}, first is preferred
TITLE_CHARS, BODY_CHARS = 80, 240  # refused up front, so an overlong message never falls through to a paid channel
DEFAULT_CRON = "7,27,47 * * * *"
RENEW_AFTER_DAYS = 6  # recurring cron jobs expire after 7 days; renew a day early
# A one-shot on minute 0 or 30 may run up to 90 s early: the next exact fire is computed past this margin, so an early
# fire does not schedule its own slot again, and a pause ending within it counts as ended.
EARLY = dt.timedelta(minutes=2)


def now() -> dt.datetime:
    given = os.environ.get("HEARTBEAT_NOW")
    t = dt.datetime.fromisoformat(given) if given else dt.datetime.now()
    return t.replace(second=0, microsecond=0)


def when(text: str, base: dt.datetime | None = None) -> dt.datetime:
    """"YYYY-MM-DD HH:MM" (or ISO), or "HH:MM": the next such time after `base`."""
    base = base or now()
    if re.fullmatch(r"\d{1,2}:\d{2}", text.strip()):
        h, m = map(int, text.split(":"))
        t = base.replace(hour=h, minute=m)
        return t if t > base else t + dt.timedelta(days=1)
    return dt.datetime.fromisoformat(text.strip()).replace(second=0, microsecond=0)


def _field(spec: str, lo: int, hi: int) -> set[int]:
    out: set[int] = set()
    for part in spec.split(","):
        rng, _, step = part.partition("/")
        if rng == "*":
            a, b = lo, hi
        elif "-" in rng:
            a, b = map(int, rng.split("-"))
        else:
            a = b = int(rng)
            if step:
                b = hi
        if not (lo <= a <= b <= hi) or (step and int(step) < 1):
            raise ValueError(f"cron field {spec!r} out of {lo}-{hi}")
        out |= set(range(a, b + 1, int(step) if step else 1))
    return out


def next_match(expr: str, after: dt.datetime) -> dt.datetime:
    """The first minute strictly after `after` that the five-field cron expression matches. Day of month and day of
    week, when both are restricted, match either (as cron does); 0 and 7 are Sunday."""
    f = expr.split()
    if len(f) != 5:
        raise ValueError(f"a cron expression has five fields: {expr!r}")
    mins, hours, doms, months = _field(f[0], 0, 59), _field(f[1], 0, 23), _field(f[2], 1, 31), _field(f[3], 1, 12)
    dows = {d % 7 for d in _field(f[4], 0, 7)}
    start = after.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    for d in range(5 * 366):
        day = start.date() + dt.timedelta(days=d)
        dom_ok, dow_ok = day.day in doms, (day.weekday() + 1) % 7 in dows
        both = f[2] != "*" and f[4] != "*"
        if day.month not in months or not ((dom_ok or dow_ok) if both else (dom_ok and dow_ok)):
            continue
        for h in sorted(hours):
            for m in sorted(mins):
                t = dt.datetime.combine(day, dt.time(h, m))
                if t >= start:
                    return t
    raise ValueError(f"{expr!r} matches no time in five years")


def oneshot(t: dt.datetime) -> str:
    """The cron expression of a one-shot job at `t`."""
    return f"{t.minute} {t.hour} {t.day} {t.month} *"


def until(e: dict) -> dt.datetime | None:
    return dt.datetime.fromisoformat(e["until"]) if e.get("until") else None


def holds(e: dict, at: dt.datetime) -> list[dict]:
    """The jobs the heartbeat should hold at `at`: none while paused with no end; a one-shot at the end of a timed
    pause (at once when it has passed); else the next exact one-shot, or one recurring job per schedule."""
    end = until(e)
    if e["paused"]:
        if end is None:
            return []
        t = end if end > at else at + dt.timedelta(minutes=1)
        return [{"cron": oneshot(t), "recurring": False, "at": t.isoformat(timespec="minutes")}]
    if e.get("exact"):
        t = min(next_match(c, at) for c in crons(e))
        return [{"cron": oneshot(t), "recurring": False, "at": t.isoformat(timespec="minutes")}]
    return [{"cron": c, "recurring": True} for c in crons(e)]


def load() -> dict:
    return json.loads(REGISTRY.read_text()) if REGISTRY.exists() else {}


def save(reg: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    tmp = REGISTRY.with_suffix(".tmp")
    tmp.write_text(json.dumps(reg, indent=1, sort_keys=True))
    tmp.replace(REGISTRY)


def today(given: str | None = None) -> dt.date:
    return dt.date.fromisoformat(given) if given else dt.date.today()


def prompt(name: str, entry: dict, on: dt.date) -> str:
    return (f"Heartbeat ({name}, created {on.isoformat()}). Read {PROTOCOL} and then {entry['file']}, "
            f"and follow them.")


def crons(e: dict) -> list[str]:
    """The heartbeat's schedules (an entry written before several were allowed holds one string)."""
    return [e["cron"]] if isinstance(e["cron"], str) else list(e["cron"])


def jobs(e: dict) -> list[str]:
    """The ids of its cron jobs, one per schedule once renewed."""
    j = e.get("job")
    return [] if not j else [j] if isinstance(j, str) else list(j)


def entry_of(reg: dict, name: str) -> dict:
    if name not in reg:
        sys.exit(f"no heartbeat named {name!r}; registered: {', '.join(sorted(reg)) or 'none'}")
    return reg[name]


def cmd_start(a) -> None:
    f = Path(a.file).expanduser().resolve()
    if not f.exists():
        sys.exit(f"the heartbeat file {f} does not exist; write it from {SKILL / 'template.md'} first")
    if a.log and not Path(a.log).expanduser().exists():
        sys.exit(f"the knowledge log {a.log} does not exist")
    reg = load()
    for c in a.cron or [DEFAULT_CRON]:
        next_match(c, now())  # refuse a malformed schedule now, not at the first fire
    start = when(a.at) if a.at else None
    reg[a.name] = {"session": a.session, "file": str(f), "cron": a.cron or [DEFAULT_CRON], "log": str(Path(a.log).expanduser().resolve()) if a.log else None,
                   "zoom_every": a.zoom_every, "paused": start is not None, "fires": 0, "created": today().isoformat(), "job": None,
                   "exact": a.exact, "until": start.isoformat(timespec="minutes") if start else None}
    save(reg)
    e = reg[a.name]
    print(json.dumps({"name": a.name, "cron": crons(e), "exact": a.exact, "until": e["until"], "create": holds(e, now()),
                      "prompt": prompt(a.name, e, today())}))


def cmd_flag(a, paused: bool) -> None:
    """Pause (with --until, until a time: the heartbeat then holds a one-shot at that time) or resume. The output's
    `create` is what the session creates after deleting the jobs in `job`."""
    reg = load()
    e = entry_of(reg, a.name)
    e["paused"] = paused
    end = when(a.until) if paused and getattr(a, "until", None) else None
    e["until"] = end.isoformat(timespec="minutes") if end else None
    save(reg)
    print(json.dumps({"name": a.name, "paused": paused, "until": e["until"], "job": jobs(e), "create": holds(e, now())}))


def cmd_stop(a) -> None:
    reg = load()
    gone = reg.pop(a.name, None) or entry_of(reg, a.name)
    save(reg)
    print(json.dumps({"stopped": a.name, "job": jobs(gone)}))


def cmd_status(a) -> None:
    print(json.dumps(load(), indent=1, sort_keys=True))


def cmd_cadence(a) -> None:
    """New schedules for a running heartbeat, keeping its fires, log and zoom-out interval
    (starting it again would reset them). The session then replaces the jobs and runs
    `renewed` with the new jobs' ids."""
    for c in a.cron:
        next_match(c, now())
    reg = load()
    e = entry_of(reg, a.name)
    old, e["cron"] = crons(e), a.cron
    if a.exact is not None:
        e["exact"] = a.exact
    save(reg)
    print(json.dumps({"name": a.name, "cron": a.cron, "exact": bool(e.get("exact")), "was": old, "job": jobs(e),
                      "create": holds(e, now()), "prompt": prompt(a.name, e, today())}))


def cmd_renewed(a) -> None:
    reg = load()
    e = entry_of(reg, a.name)
    e["created"], e["job"] = today().isoformat(), a.job or jobs(e)
    save(reg)
    print(json.dumps({"name": a.name, "created": e["created"], "job": jobs(e)}))


def cmd_tick(a) -> None:
    """One fire. A timed pause whose end has come (within the early margin of a one-shot) is ended here. `create`
    lists the jobs the session creates before anything else: an exact heartbeat's next one-shot (computed past the
    early margin, so an early fire does not schedule its own slot), or, on resuming from a timed pause, the recurring
    jobs."""
    reg = load()
    e = entry_of(reg, a.name)
    t, resumed = now(), False
    end = until(e)
    if e["paused"] and end is not None and end <= t + EARLY:
        e["paused"], e["until"], resumed = False, None, True
    if not e["paused"]:  # a fire of a job left running during a pause is not one of the work's
        e["fires"] += 1
    save(reg)
    if e["paused"]:
        create = []
    elif e.get("exact"):
        create = holds(e, t + EARLY)
    else:
        create = holds(e, t) if resumed else []
    age = (today(a.today) - dt.date.fromisoformat(e["created"])).days
    print(json.dumps({"fire": e["fires"], "zoom_out": e["fires"] % e["zoom_every"] == 0,
                      "renew": age >= RENEW_AFTER_DAYS and not e.get("exact") and not e["paused"] and not resumed,
                      "paused": e["paused"], "resumed": resumed, "create": create, "file": e["file"], "log": e["log"]}))


def cmd_next(a) -> None:
    try:
        print(next_match(a.expr, when(a.after) if a.after else now()).isoformat(timespec="minutes"))
    except ValueError as exc:
        sys.exit(str(exc))


FALLBACK = re.compile(r"-\s+([\w.-]+):\s+`?(.+?)`?\s*$")
SHOWN = 5  # open items printed per source; the rest are counted


def sections(text: str) -> dict:
    """The file's "## Title" sections as lists of their lines."""
    out, cur = {}, None
    for line in text.splitlines():
        if line.startswith("## "):
            cur = out.setdefault(line[3:].strip(), [])
        elif cur is not None:
            cur.append(line)
    return out


def cmd_idle(a) -> None:
    """The agent's self-pause. Whether work is left is decided by running the file's fallback sources and naming
    each queue item's blocker, not by the agent's impression, and the STATE line it prints records the evidence."""
    reg = load()
    e = entry_of(reg, a.name)
    secs = sections(Path(e["file"]).read_text())
    sources = [m.groups() for line in secs.get("Fallback work", []) if (m := FALLBACK.match(line.strip()))]
    if not sources:
        sys.exit(f"{e['file']} has no command under '## Fallback work' ('- NAME: COMMAND', one item per output line); "
                 "a heartbeat cannot pause itself without them, only the operator can pause it")
    blocked = {}
    for b in a.blocked:
        key, sep, reason = b.partition("=")
        if not sep or not reason.strip():
            sys.exit(f"--blocked takes KEY=REASON with a reason, got {b!r}")
        blocked[key] = reason.strip()
    queue = [line.strip() for line in secs.get("Queue", []) if re.match(r"\d+\.\s", line)]
    keys = {f"q{i}" for i in range(1, len(queue) + 1)} | {n for n, _ in sources}
    if unknown := sorted(set(blocked) - keys):
        sys.exit(f"--blocked names {unknown}, which are neither queue items ({len(queue)}) nor sources")
    open_ = [f"q{i}: {item}" for i, item in enumerate(queue, 1) if f"q{i}" not in blocked]
    counts = {}
    for name, cmd in sources:
        try:
            p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=a.timeout)
        except subprocess.TimeoutExpired:
            open_.append(f"{name}: the command did not finish in {a.timeout} s")
            continue
        if p.returncode:  # a source that cannot be read is not an empty one
            open_.append(f"{name}: the command failed (exit {p.returncode}): {(p.stderr or p.stdout).strip()[-200:]}")
            continue
        items = [line.strip() for line in p.stdout.splitlines() if line.strip()]
        counts[name] = len(items)
        if items and name not in blocked:
            open_ += [f"{name}: {i}" for i in items[:SHOWN]] + ([f"{name}: and {len(items) - SHOWN} more"] if len(items) > SHOWN else [])
    if open_:
        print(json.dumps({"paused": False, "open": open_}, indent=1))
        sys.exit(1)
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    e["paused"], e["idle_pause"] = True, {"at": now, "sources": counts, "blocked": blocked}
    save(reg)
    state = (f"{now} paused itself, no independent work left. Sources: "
             + ", ".join(f"{n} {c}" for n, c in counts.items())
             + (". Blocked: " + "; ".join(f"{k} ({v})" for k, v in blocked.items()) if blocked else "") + ".")
    print(json.dumps({"paused": True, "job": jobs(e), "state_line": state}))


def _delivered(channel: dict, title: str, body: str) -> tuple[bool, str]:
    """Run one channel: delivered when it exits 0 and, if it names an `ok` field, prints JSON whose field is at
    least 1 (a push that reached no device has not reached the operator)."""
    limit = channel.get("max")
    short = f"{title}: {body}" if body else title
    short = short if not limit or len(short) <= limit else short[: limit - 1] + "…"
    argv = [arg.replace("{title}", title).replace("{body}", body).replace("{short}", short) for arg in channel["argv"]]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if p.returncode != 0:
        return False, f"exit {p.returncode}: {(p.stderr or p.stdout).strip()[-200:]}"
    if "ok" in channel:
        try:
            got = json.loads(p.stdout).get(channel["ok"], 0)
        except (ValueError, AttributeError):
            return False, f"output not JSON with {channel['ok']!r}: {p.stdout.strip()[-200:]}"
        if not isinstance(got, int) or got < 1:
            return False, f"{channel['ok']} = {got}"
    return True, p.stdout.strip()[-200:]


def cmd_notify(a) -> None:
    if not a.title.strip() or len(a.title) > TITLE_CHARS or len(a.body) > BODY_CHARS:
        sys.exit(f"a title of 1-{TITLE_CHARS} characters and a body of at most {BODY_CHARS}")
    if not NOTIFY.exists():
        sys.exit(f"no notification channels: write {NOTIFY} (see SKILL.md)")
    tried = []
    for channel in json.loads(NOTIFY.read_text())["channels"]:
        ok, detail = _delivered(channel, a.title, a.body)
        tried.append({"channel": channel["name"], "delivered": ok, "detail": detail})
        if ok:
            print(json.dumps({"delivered_by": channel["name"], "tried": tried}))
            return
    print(json.dumps({"delivered_by": None, "tried": tried}))
    sys.exit(1)


def cmd_prompt(a) -> None:
    reg = load()
    print(prompt(a.name, entry_of(reg, a.name), today()))


def cmd_hook(a) -> None:
    """Never fails the session: bad input or no match prints nothing."""
    try:
        data = json.loads(sys.stdin.read())
        sid, event = data.get("session_id", ""), data.get("hook_event_name", "")
        mine = {n: e for n, e in load().items() if e["session"] == sid and (not e["paused"] or e.get("until"))}
    except Exception:
        return
    if not mine:
        return
    if event == "SessionStart":
        lines = ["Heartbeats registered for this session. Before anything else, silently: run CronList, and for each "
                 "job of each heartbeat below with no job on that cron whose prompt starts with 'Heartbeat (NAME,', "
                 "CronCreate it (durable false, recurring or one-shot as stated, that cron and the prompt given; a "
                 "heartbeat with several recurring crons has one job per cron), then run "
                 f"`python3 {SKILL / 'heartbeat.py'} renewed NAME --job JOB_ID` with one --job per job of that heartbeat. "
                 "Then read each heartbeat's file before other work on it."]
        at = now()
        for n, e in mine.items():
            held = holds(e, at)
            what = ", ".join(f"recurring cron '{j['cron']}'" if j["recurring"] else f"one-shot cron '{j['cron']}' (at {j['at']})"
                             for j in held)
            state = (f" (paused until {e['until']}; its first fire resumes it)" if e["paused"] else
                     " (exact: each fire's tick names the next one-shot)" if e.get("exact") else "")
            lines.append(f"- {n}: {what}{state}, prompt: {prompt(n, e, today())}"
                         + (f" Knowledge log: {e['log']}." if e["log"] else ""))
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "\n".join(lines)}}))
    elif event == "PreCompact":
        for n, e in mine.items():
            print(f'Heartbeat {n} (required section of the summary). Add a section titled "HEARTBEAT STATE ({n})": what was '
                  f"done since the last STATE line in {e['file']} that the file does not record, what is running or "
                  "waiting (names, ids, expected end), and the next step, in plain language.")
            if e["log"]:
                print(f'Also add a section titled "UNRECORDED ({n})": every result, refutation, insight or change of '
                      f"direction from this conversation that {e['log']} does not already state, one line each, with "
                      "its evidence (run, commit or file), and the reason the work is being done.")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("name")
    s.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID"))
    s.add_argument("--file", required=True)
    s.add_argument("--cron", action="append")
    s.add_argument("--log")
    s.add_argument("--zoom-every", type=int, default=6)
    s.add_argument("--at")
    s.add_argument("--exact", action="store_true")
    pz = sub.add_parser("pause")
    pz.add_argument("name")
    pz.add_argument("--until")
    for c in ("resume", "stop", "prompt"):
        sub.add_parser(c).add_argument("name")
    nx = sub.add_parser("next")
    nx.add_argument("expr")
    nx.add_argument("--after")
    sub.add_parser("status")
    c = sub.add_parser("cadence")
    c.add_argument("name")
    c.add_argument("--cron", action="append", required=True)
    c.add_argument("--exact", action=argparse.BooleanOptionalAction, default=None)
    r = sub.add_parser("renewed")
    r.add_argument("name")
    r.add_argument("--job", action="append")
    i = sub.add_parser("idle")
    i.add_argument("name")
    i.add_argument("--blocked", action="append", default=[], metavar="KEY=REASON")
    i.add_argument("--timeout", type=int, default=120)
    t = sub.add_parser("tick")
    t.add_argument("name")
    t.add_argument("--today")
    n = sub.add_parser("notify")
    n.add_argument("title")
    n.add_argument("--body", default="")
    sub.add_parser("hook")
    a = p.parse_args()
    if a.cmd == "start" and not a.session:
        sys.exit("no session id: pass --session or run inside Claude Code (CLAUDE_CODE_SESSION_ID)")
    {"start": cmd_start, "pause": lambda a: cmd_flag(a, True), "resume": lambda a: cmd_flag(a, False), "stop": cmd_stop,
     "status": cmd_status, "cadence": cmd_cadence, "renewed": cmd_renewed, "tick": cmd_tick, "idle": cmd_idle, "prompt": cmd_prompt, "notify": cmd_notify, "hook": cmd_hook,
     "next": cmd_next}[a.cmd](a)


if __name__ == "__main__":
    main()
