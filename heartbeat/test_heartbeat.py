# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Checks for heartbeat.py (the registry and the hook). Run: python3 ~/.claude/skills/heartbeat/test_heartbeat.py
Each check uses its own temporary registry (HEARTBEAT_HOME), never the real one."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).parent
SCRIPT = HERE / "heartbeat.py"


def run(home, *args, stdin=None, now=None):
    env = dict(os.environ, HEARTBEAT_HOME=str(home))
    env.pop("HEARTBEAT_NOW", None)
    if now:
        env["HEARTBEAT_NOW"] = now
    p = subprocess.run([sys.executable, str(SCRIPT), *args], input=stdin, capture_output=True, text=True, env=env)
    return p.returncode, p.stdout, p.stderr


def hook(home, event, sid, source="compact", now=None):
    return run(home, "hook", stdin=json.dumps({"hook_event_name": event, "session_id": sid, "source": source}), now=now)


def check_start_registers_and_the_hook_recreates_only_for_its_session():
    with tempfile.TemporaryDirectory() as h:
        f = Path(h) / "work.md"
        f.write_text("# goal\n")
        rc, out, err = run(h, "start", "work", "--session", "S1", "--file", str(f), "--cron", "7,27,47 * * * *")
        assert rc == 0, err
        reg = json.loads((Path(h) / "registry.json").read_text())
        assert reg["work"]["session"] == "S1" and reg["work"]["file"] == str(f) and not reg["work"]["paused"]
        _, out, _ = hook(h, "SessionStart", "S1")
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        assert "CronCreate" in ctx and "Heartbeat (work" in ctx and "7,27,47 * * * *" in ctx
        _, out, _ = hook(h, "SessionStart", "OTHER")
        assert out.strip() == "", "another session gets nothing"


def check_a_paused_heartbeat_is_not_recreated_and_resume_brings_it_back():
    with tempfile.TemporaryDirectory() as h:
        f = Path(h) / "work.md"
        f.write_text("x")
        run(h, "start", "work", "--session", "S1", "--file", str(f))
        assert run(h, "pause", "work")[0] == 0
        _, out, _ = hook(h, "SessionStart", "S1")
        assert out.strip() == "", "paused: nothing to recreate"
        run(h, "resume", "work")
        _, out, _ = hook(h, "SessionStart", "S1")
        assert "Heartbeat (work" in out


def check_precompact_asks_the_summary_for_state_and_for_the_log_when_one_is_set():
    with tempfile.TemporaryDirectory() as h:
        f, log = Path(h) / "work.md", Path(h) / "findings.md"
        f.write_text("x")
        log.write_text("y")
        run(h, "start", "work", "--session", "S1", "--file", str(f), "--log", str(log))
        _, out, _ = hook(h, "PreCompact", "S1")
        assert "HEARTBEAT STATE (work)" in out and "UNRECORDED (work)" in out and str(log) in out
        run(h, "start", "plain", "--session", "S2", "--file", str(f))
        _, out, _ = hook(h, "PreCompact", "S2")
        assert "HEARTBEAT STATE (plain)" in out and "UNRECORDED (plain)" not in out


def check_tick_counts_fires_and_calls_a_zoom_out_every_n():
    with tempfile.TemporaryDirectory() as h:
        f = Path(h) / "work.md"
        f.write_text("x")
        run(h, "start", "work", "--session", "S1", "--file", str(f), "--zoom-every", "3")
        got = [json.loads(run(h, "tick", "work")[1]) for _ in range(6)]
        assert [g["fire"] for g in got] == [1, 2, 3, 4, 5, 6]
        assert [g["zoom_out"] for g in got] == [False, False, True, False, False, True]


def check_a_paused_heartbeat_does_not_count_fires():
    with tempfile.TemporaryDirectory() as h:
        f = Path(h) / "work.md"
        f.write_text("x")
        run(h, "start", "work", "--session", "S1", "--file", str(f), "--zoom-every", "2")
        run(h, "tick", "work")
        run(h, "pause", "work")
        got = json.loads(run(h, "tick", "work")[1])
        assert got["paused"] is True and got["fire"] == 1 and got["zoom_out"] is False
        run(h, "resume", "work")
        assert json.loads(run(h, "tick", "work")[1])["fire"] == 2


def check_cadence_changes_only_the_cron():
    with tempfile.TemporaryDirectory() as h:
        f, log = Path(h) / "work.md", Path(h) / "findings.md"
        f.write_text("x")
        log.write_text("y")
        run(h, "start", "work", "--session", "S1", "--file", str(f), "--log", str(log), "--zoom-every", "4")
        run(h, "tick", "work")
        run(h, "renewed", "work", "--job", "J1")
        rc, out, err = run(h, "cadence", "work", "--cron", "17 * * * *")
        assert rc == 0, err
        assert json.loads(out)["was"] == ["7,27,47 * * * *"] and "Heartbeat (work" in json.loads(out)["prompt"]
        e = json.loads((Path(h) / "registry.json").read_text())["work"]
        assert (e["cron"], e["fires"], e["log"], e["zoom_every"], e["job"]) == (["17 * * * *"], 1, str(log), 4, ["J1"])
        assert run(h, "cadence", "nothing", "--cron", "17 * * * *")[0] != 0


NIGHT = ["0 * * * *", "30 0-6,19-23 * * 1-5", "30 * * * 0,6"]


def check_a_heartbeat_with_several_schedules_has_one_job_per_schedule():
    with tempfile.TemporaryDirectory() as h:
        f = Path(h) / "work.md"
        f.write_text("x")
        rc, out, err = run(h, "start", "work", "--session", "S1", "--file", str(f),
                           *[x for c in NIGHT for x in ("--cron", c)])
        assert rc == 0 and json.loads(out)["cron"] == NIGHT, err
        _, out, _ = hook(h, "SessionStart", "S1")
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        assert all(f"cron '{c}'" in ctx for c in NIGHT) and "one job per cron" in ctx
        run(h, "renewed", "work", "--job", "J1", "--job", "J2", "--job", "J3")
        _, out, _ = run(h, "pause", "work")
        assert json.loads(out)["job"] == ["J1", "J2", "J3"], "pausing names every job to CronDelete"
        _, out, _ = run(h, "cadence", "work", "--cron", "17 * * * *")
        assert json.loads(out)["was"] == NIGHT and json.loads(out)["job"] == ["J1", "J2", "J3"]
        run(h, "cadence", "work", "--cron", NIGHT[0], "--cron", NIGHT[1])
        assert json.loads((Path(h) / "registry.json").read_text())["work"]["cron"] == NIGHT[:2]
        _, out, _ = run(h, "stop", "work")
        assert json.loads(out)["job"] == ["J1", "J2", "J3"]


def check_an_entry_written_with_one_schedule_string_still_reads():
    with tempfile.TemporaryDirectory() as h:
        f = Path(h) / "work.md"
        f.write_text("x")
        (Path(h) / "registry.json").write_text(json.dumps({"old": {
            "session": "S1", "file": str(f), "cron": "7,27,47 * * * *", "log": None, "zoom_every": 6,
            "paused": False, "fires": 3, "created": "2026-11-20", "job": "ece549b1"}}))
        _, out, _ = hook(h, "SessionStart", "S1")
        assert "cron '7,27,47 * * * *'" in json.loads(out)["hookSpecificOutput"]["additionalContext"]
        _, out, _ = run(h, "pause", "old")
        assert json.loads(out)["job"] == ["ece549b1"]
        _, out, _ = run(h, "renewed", "old")
        assert json.loads(out)["job"] == ["ece549b1"], "renewed without --job keeps the recorded id"
        _, out, _ = run(h, "start", "new", "--session", "S2", "--file", str(f))
        assert json.loads(out)["cron"] == ["7,27,47 * * * *"], "no --cron gives the default schedule"


def check_a_job_six_days_old_is_due_for_renewal():
    with tempfile.TemporaryDirectory() as h:
        f = Path(h) / "work.md"
        f.write_text("x")
        run(h, "start", "work", "--session", "S1", "--file", str(f))
        reg_path = Path(h) / "registry.json"
        reg = json.loads(reg_path.read_text())
        reg["work"]["created"] = "2026-01-01"
        reg_path.write_text(json.dumps(reg))
        _, out, _ = run(h, "tick", "work", "--today", "2026-01-07")
        assert json.loads(out)["renew"] is True
        _, out, _ = run(h, "tick", "work", "--today", "2026-01-06")
        assert json.loads(out)["renew"] is False


def check_start_refuses_a_missing_file_and_an_unknown_name_fails():
    with tempfile.TemporaryDirectory() as h:
        rc, _, err = run(h, "start", "work", "--session", "S1", "--file", str(Path(h) / "absent.md"))
        assert rc != 0 and "absent.md" in err
        assert run(h, "pause", "nothing")[0] != 0


def check_the_hook_never_fails_a_session_on_bad_input():
    with tempfile.TemporaryDirectory() as h:
        rc, out, _ = run(h, "hook", stdin="not json")
        assert rc == 0 and out.strip() == ""


def _idle_file(h, sources, queue=("Wait for the operator's answer on X.",)):
    f = Path(h) / "work.md"
    f.write_text("## Queue\n\n" + "".join(f"{i}. {q}\n   detail line, not an item\n" for i, q in enumerate(queue, 1))
                 + "\n## Fallback work\n\n" + "".join(f"- {n}: `{c}`\n" for n, c in sources) + "\n## STATE\n")
    run(h, "start", "work", "--session", "S1", "--file", str(f))
    return f


def _paused(h):
    return json.loads((Path(h) / "registry.json").read_text())["work"]["paused"]


def check_idle_refuses_without_fallback_sources():
    with tempfile.TemporaryDirectory() as h:
        f = Path(h) / "work.md"
        f.write_text("## Queue\n\n1. x\n")
        run(h, "start", "work", "--session", "S1", "--file", str(f))
        rc, _, err = run(h, "idle", "work", "--blocked", "q1=waiting")
        assert rc != 0 and "Fallback work" in err and not _paused(h)


def check_idle_refuses_while_a_source_has_an_item_or_a_queue_item_is_unexplained():
    with tempfile.TemporaryDirectory() as h:
        _idle_file(h, [("review", "echo 27 commits since the last review"), ("index", "true")])
        rc, out, _ = run(h, "idle", "work", "--blocked", "q1=waiting on the operator")
        assert rc == 1 and "review: 27 commits" in out and not _paused(h)
        rc, out, _ = run(h, "idle", "work", "--blocked", "review=the operator is mid-deploy")
        assert rc == 1 and "q1: 1. Wait" in out and not _paused(h), "an unexplained queue item stays open"


def check_idle_refuses_when_a_source_fails_or_a_key_is_unknown():
    with tempfile.TemporaryDirectory() as h:
        _idle_file(h, [("broken", "exit 3")])
        rc, out, _ = run(h, "idle", "work", "--blocked", "q1=waiting")
        assert rc == 1 and "exit 3" in out and not _paused(h), "a source that cannot be read is not empty"
    with tempfile.TemporaryDirectory() as h:
        _idle_file(h, [("index", "true")])
        rc, _, err = run(h, "idle", "work", "--blocked", "q1=waiting", "--blocked", "q2=typo")
        assert rc != 0 and "q2" in err and not _paused(h)
        rc, _, err = run(h, "idle", "work", "--blocked", "q1=")
        assert rc != 0 and not _paused(h), "a block needs a reason"


def check_idle_pauses_with_its_evidence_when_nothing_is_left():
    with tempfile.TemporaryDirectory() as h:
        _idle_file(h, [("index", "true"), ("review", "echo one item")])
        rc, out, err = run(h, "idle", "work", "--blocked", "q1=waiting on the operator's answer",
                           "--blocked", "review=needs the operator's pick of scope")
        assert rc == 0, err + out
        res = json.loads(out)
        assert res["paused"] and _paused(h)
        assert "index 0" in res["state_line"] and "review 1" in res["state_line"] and "q1 (waiting" in res["state_line"]
        _, hk, _ = hook(h, "SessionStart", "S1")
        assert hk.strip() == "", "a self-paused heartbeat is not re-created"


def _channels(h, *channels):
    (Path(h) / "notify.json").write_text(json.dumps({"channels": list(channels)}))


def _recorder(h, name, code, out):
    """A channel that records its arguments and exits with code after printing out."""
    log = Path(h) / f"{name}.args"
    return {"name": name, "argv": [sys.executable, "-c",
            f"import sys,json; open({str(log)!r},'w').write(json.dumps(sys.argv[1:])); print({out!r}); sys.exit({code})",
            "{title}", "{body}", "{short}"]}, log


def check_notify_uses_the_first_channel_that_delivers_and_stops_there():
    with tempfile.TemporaryDirectory() as h:
        push, push_log = _recorder(h, "push", 0, '{"sent": 1}')
        sms, sms_log = _recorder(h, "sms", 0, "queued")
        _channels(h, {**push, "ok": "sent"}, sms)
        rc, out, err = run(h, "notify", "Deploy needed", "--body", "run the deploy")
        assert rc == 0, err
        assert json.loads(out)["delivered_by"] == "push"
        assert json.loads(push_log.read_text())[:2] == ["Deploy needed", "run the deploy"]
        assert not sms_log.exists(), "the fallback is not run when the first channel delivered"


def check_notify_falls_back_when_the_push_fails_or_reaches_no_device():
    for code, printed in ((1, '{"sent": 1}'), (0, '{"sent": 0}'), (0, "not json")):
        with tempfile.TemporaryDirectory() as h:
            push, _ = _recorder(h, "push", code, printed)
            sms, sms_log = _recorder(h, "sms", 0, "queued")
            _channels(h, {**push, "ok": "sent"}, {**sms, "max": 20})
            rc, out, err = run(h, "notify", "Deploy needed", "--body", "run the deploy now please")
            assert rc == 0, err
            assert json.loads(out)["delivered_by"] == "sms", (code, printed, out)
            short = json.loads(sms_log.read_text())[2]
            assert len(short) == 20 and short.startswith("Deploy needed: ") and short.endswith("…"), short


def check_notify_refuses_an_overlong_message_before_any_channel():
    with tempfile.TemporaryDirectory() as h:
        push, push_log = _recorder(h, "push", 0, '{"sent": 1}')
        _channels(h, {**push, "ok": "sent"})
        assert run(h, "notify", "t" * 80, "--body", "b" * 240)[0] == 0  # the last valid lengths
        push_log.unlink()
        for args in (("t" * 81,), ("t", "--body", "b" * 241), (" ",)):
            rc, _, err = run(h, "notify", *args)
            assert rc != 0 and "title of 1-80" in err and not push_log.exists()


def check_notify_fails_when_no_channel_delivers_or_none_is_configured():
    with tempfile.TemporaryDirectory() as h:
        rc, _, err = run(h, "notify", "t")
        assert rc != 0 and "notify.json" in err
        push, _ = _recorder(h, "push", 1, "")
        sms, _ = _recorder(h, "sms", 2, "")
        _channels(h, push, sms)
        rc, out, _ = run(h, "notify", "t")
        assert rc == 1 and json.loads(out)["delivered_by"] is None
        assert [t["channel"] for t in json.loads(out)["tried"]] == ["push", "sms"]


def _nxt(expr, after):
    rc, out, err = run(tempfile.gettempdir(), "next", expr, "--after", after)
    assert rc == 0, err
    return out.strip()


def check_next_match_reads_cron_fields_as_cron_does():
    assert _nxt("0 * * * *", "2026-11-25 18:58") == "2026-11-25T19:00"
    assert _nxt("0 * * * *", "2026-11-25 19:00") == "2026-11-25T20:00"  # strictly after
    assert _nxt("0 * * * *", "2026-11-25 18:59") == "2026-11-25T19:00"  # the very next minute
    assert _nxt("7,27,47 * * * *", "2026-11-25 09:07") == "2026-11-25T09:27"
    assert _nxt("*/15 9-17 * * *", "2026-11-25 17:45") == "2026-11-26T09:00"
    assert _nxt("0 9 * * 1", "2026-11-25 10:00") == "2026-11-30T09:00"  # 2026-11-25 is a Wednesday
    assert _nxt("0 0 * * 7", "2026-11-25 10:00") == "2026-11-29T00:00"  # 7 is Sunday, as 0
    assert _nxt("0 0 1 * 1", "2026-11-25 10:00") == "2026-11-30T00:00"  # both day fields restricted: either matches
    assert _nxt("0 0 1 * *", "2026-11-25 10:00") == "2026-12-01T00:00"
    for bad, why in (("60 * * * *", "out of 0-59"), ("0 * * *", "five fields"), ("0 24 * * *", "out of 0-23"),
                     ("*/0 * * * *", "out of 0-59")):
        rc, _, err = run(tempfile.gettempdir(), "next", bad, "--after", "2026-11-25 10:00")
        assert rc != 0 and why in err, (bad, err)


def _started(h, *extra, now="2026-11-25 09:00"):
    f = Path(h) / "work.md"
    f.write_text("x")
    rc, out, err = run(h, "start", "work", "--session", "S1", "--file", str(f), *extra, now=now)
    assert rc == 0, err
    return json.loads(out)


def _reg(h):
    return json.loads((Path(h) / "registry.json").read_text())["work"]


def check_a_timed_pause_survives_a_restart_and_its_first_fire_resumes_it():
    with tempfile.TemporaryDirectory() as h:
        _started(h, "--cron", "0 * * * *", "--exact")
        rc, out, _ = run(h, "pause", "work", "--until", "19:00", now="2026-11-25 09:02")
        assert rc == 0 and json.loads(out)["create"] == [{"cron": "0 19 25 11 *", "recurring": False, "at": "2026-11-25T19:00"}]
        _, out, _ = hook(h, "SessionStart", "S1", now="2026-11-25 12:00")  # a restart while paused
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        assert "one-shot cron '0 19 25 11 *'" in ctx and "paused until 2026-11-25T19:00" in ctx
        _, out, _ = run(h, "tick", "work", now="2026-11-25 18:50")  # a stray fire before the end: still paused
        t = json.loads(out)
        assert t["paused"] and t["fire"] == 0 and t["create"] == []
        _, out, _ = run(h, "tick", "work", now="2026-11-25 18:59")  # the one-shot ran up to 90 s early
        t = json.loads(out)
        assert not t["paused"] and t["resumed"] and t["fire"] == 1
        assert t["create"] == [{"cron": "0 20 25 11 *", "recurring": False, "at": "2026-11-25T20:00"}]
        assert _reg(h)["until"] is None


def check_a_pause_that_ended_while_the_session_was_down_fires_at_once():
    with tempfile.TemporaryDirectory() as h:
        _started(h, "--cron", "0 * * * *")
        run(h, "pause", "work", "--until", "2026-11-25 19:00", now="2026-11-25 09:00")
        _, out, _ = hook(h, "SessionStart", "S1", now="2026-11-25 21:14")
        assert "one-shot cron '15 21 25 11 *'" in json.loads(out)["hookSpecificOutput"]["additionalContext"]


def check_an_exact_heartbeat_chains_one_shots_and_an_early_fire_does_not_repeat_its_slot():
    with tempfile.TemporaryDirectory() as h:
        out = _started(h, "--cron", "0 * * * *", "--exact")
        assert out["create"] == [{"cron": "0 10 25 11 *", "recurring": False, "at": "2026-11-25T10:00"}]
        _, out, _ = run(h, "tick", "work", now="2026-11-25 09:59")  # 60 s early for 10:00
        assert json.loads(out)["create"][0]["cron"] == "0 11 25 11 *"
        _, out, _ = run(h, "tick", "work", now="2026-11-25 11:00")
        assert json.loads(out)["create"][0]["cron"] == "0 12 25 11 *"
        _, out, _ = run(h, "tick", "work", "--today", "2026-12-25", now="2026-12-25 11:00")
        assert not json.loads(out)["renew"], "one-shots do not expire"
        _, out, _ = hook(h, "SessionStart", "S1", now="2026-11-25 13:30")  # a restart: the next slot, not a missed one
        assert "one-shot cron '0 14 25 11 *'" in json.loads(out)["hookSpecificOutput"]["additionalContext"]


def check_a_queued_start_waits_then_resumes_onto_its_recurring_jobs():
    with tempfile.TemporaryDirectory() as h:
        out = _started(h, "--cron", "7,27,47 * * * *", "--at", "2026-11-26 08:00")
        assert _reg(h)["paused"] and out["create"] == [{"cron": "0 8 26 11 *", "recurring": False, "at": "2026-11-26T08:00"}]
        _, out, _ = run(h, "tick", "work", now="2026-11-26 08:00")
        t = json.loads(out)
        assert t["resumed"] and t["fire"] == 1 and t["create"] == [{"cron": "7,27,47 * * * *", "recurring": True}]
        _, out, _ = run(h, "tick", "work", now="2026-11-26 08:07")
        assert json.loads(out)["create"] == [], "recurring jobs are already held"


def check_hh_mm_is_the_next_such_time_and_cadence_toggles_exact():
    with tempfile.TemporaryDirectory() as h:
        _started(h, "--cron", "0 * * * *")
        _, out, _ = run(h, "pause", "work", "--until", "08:30", now="2026-11-25 09:00")
        assert json.loads(out)["until"] == "2026-11-26T08:30"
        run(h, "resume", "work")
        assert _reg(h)["until"] is None
        _, out, _ = run(h, "cadence", "work", "--cron", "30 * * * *", "--exact", now="2026-11-25 09:00")
        assert json.loads(out)["create"][0]["cron"] == "30 9 25 11 *" and _reg(h)["exact"]
        _, out, _ = run(h, "cadence", "work", "--cron", "30 * * * *", "--no-exact", now="2026-11-25 09:00")
        assert json.loads(out)["create"] == [{"cron": "30 * * * *", "recurring": True}] and not _reg(h)["exact"]
        assert run(h, "cadence", "work", "--cron", "61 * * * *")[0] != 0


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("check_"):
            try:
                fn()
                print("ok  ", name)
            except Exception as e:  # report every check, then fail
                failed += 1
                print("FAIL", name, "-", type(e).__name__, e)
    sys.exit(1 if failed else 0)
