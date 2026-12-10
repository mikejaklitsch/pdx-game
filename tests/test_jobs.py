import argparse
import io
from types import SimpleNamespace

import pytest

from pdx_game import cli


def fake_popen(monkeypatch, pid=None):
    """Records the child command instead of starting it. The pid defaults to this test process,
    so the job counts as running until it records an exit code."""
    calls = []

    def popen(cmd, **kw):
        calls.append((cmd, kw))
        return SimpleNamespace(pid=pid or cli.os.getpid())
    monkeypatch.setattr(cli.subprocess, "Popen", popen)
    return calls


def test_a_command_starts_a_job_and_prints_the_one_next_step(monkeypatch, capsys):
    calls = fake_popen(monkeypatch, pid=999999)
    ran = []
    monkeypatch.setattr(cli, "run_command", lambda args: ran.append(args) or 0)
    monkeypatch.setattr(cli, "pid_alive", lambda pid: False)
    assert cli.main(["effect", "debug_log = hello"]) == 0
    assert ran == []
    cmd, kw = calls[0]
    assert cmd[-2:] == ["effect", "debug_log = hello"] and kw["start_new_session"]
    job_id = kw["env"][cli.JOB_ENV]
    assert cli.read_job(job_id)["command"] == "effect debug_log = hello"
    out = capsys.readouterr().out
    assert f"job {job_id} started" in out
    assert f"Next: run `pdx-game wait {job_id} --until-done` as a background command" in out
    # The hint must not invite a repeated wait: a shell loop around `wait` spun on a failed job
    assert "again" not in out.split("Next:")[1].split("\n")[0] and "shell loop" in out
    # No number for the caller to copy or invent, and the chain is the way to sequence
    assert "--timeout" not in out and "SECONDS" not in out and "pdx-game run \"" in out


def test_a_command_fails_at_once_while_a_game_job_runs(monkeypatch, capsys):
    calls = fake_popen(monkeypatch)
    assert cli.main(["run-to", "1337-04-16"]) == 0
    first = calls[0][1]["env"][cli.JOB_ENV]
    capsys.readouterr()
    assert cli.main(["effect", "debug_log = x"]) == 1
    assert len(calls) == 1
    err = capsys.readouterr().err
    assert f"job {first} (`run-to 1337-04-16`) still runs" in err
    assert f"Next: run `pdx-game wait {first} --until-done` as a background command" in err
    assert "pdx-game run \"" in err


def test_a_monitor_neither_blocks_nor_waits_for_game_jobs(monkeypatch, capsys):
    calls = fake_popen(monkeypatch)
    assert cli.main(["stall-watch"]) == 0
    assert cli.main(["run-to", "+6m"]) == 0
    assert cli.main(["stall-watch"]) == 0
    assert len(calls) == 3


def test_a_finished_or_killed_job_does_not_block(monkeypatch):
    calls = fake_popen(monkeypatch)
    cli.main(["date"])
    cli.finish_job(cli.job_ids()[-1], 0)
    assert cli.main(["date"]) == 0
    monkeypatch.setattr(cli, "pid_alive", lambda pid: False)
    assert cli.main(["date"]) == 0
    assert len(calls) == 3


def test_the_job_process_runs_the_command_in_place(monkeypatch):
    calls = fake_popen(monkeypatch)
    monkeypatch.setenv(cli.JOB_ENV, "20261127-120000-run-to")
    monkeypatch.setattr(cli, "run_command", lambda args: 0)
    assert cli.main(["run-to", "+6m"]) == 0
    assert calls == []


def test_a_command_without_lock_or_bridge_stays_in_the_foreground(monkeypatch):
    calls = fake_popen(monkeypatch)
    monkeypatch.setattr(cli, "run_command", lambda args: 0)
    assert cli.main(["status"]) == 0
    assert calls == []


def test_only_foreground_commands_lack_fg_and_skip_the_lock():
    # A foreground command must not take the lock, so it must be in UNLOCKED too
    assert cli.FOREGROUND <= cli.UNLOCKED
    # run, run-to, watch and stall-watch take the lock themselves, so they are jobs
    assert not {"run", "run-to", "watch", "stall-watch"} & cli.FOREGROUND


def test_no_command_takes_a_foreground_or_background_flag(capsys):
    for flag in ("--fg", "--background"):
        assert cli.main(["run-to", "+6m", flag]) == 2
        assert f"no pdx-game command takes {flag}" in capsys.readouterr().err


def test_a_bridge_command_reports_a_game_that_does_not_respond_and_goes_on(monkeypatch, capsys):
    monkeypatch.setattr(cli, "game_pid", lambda: 10800)
    monkeypatch.setattr(cli, "probe", lambda: cli.Probe(0, "not-responding", 10800, False, 100, 5, 30.0, False, ""))
    assert cli.require_responsive() == 10800
    assert "game NOT RESPONDING" in capsys.readouterr().out


def test_an_effect_from_stdin_goes_to_a_file_for_the_job(monkeypatch):
    calls = fake_popen(monkeypatch)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("debug_log = hello\n"))
    cli.main(["effect", "-"])
    cmd, _ = calls[0]
    script = cmd[cmd.index("effect") + 1]
    assert script != "-" and cli.Path(script).read_text() == "debug_log = hello\n"


def test_job_prints_the_output_so_far_and_exits_3_while_the_job_runs(monkeypatch, capsys):
    fake_popen(monkeypatch)
    cli.main(["save", "probe_test"])
    job_id = cli.job_ids()[-1]
    out = cli.Path(cli.read_job(job_id)["out"])
    out.write_text("saved probe_test\n")
    capsys.readouterr()
    assert cli.main(["job", job_id]) == cli.JOB_RUNNING
    text = capsys.readouterr().out
    assert "saved probe_test" in text and "STILL RUNNING" in text
    assert f"Next: run `pdx-game wait {job_id} --until-done` as a background command" in text
    out.write_text(f"saved probe_test\n[pdx-game job {job_id}] exit 2\n")
    cli.finish_job(job_id, 2)
    assert cli.main(["wait", job_id]) == 2
    assert capsys.readouterr().out.endswith(f"saved probe_test\njob {job_id}: done, exit 2\n")


def test_wait_with_a_timeout_never_exits_0_for_a_running_job(monkeypatch, capsys):
    fake_popen(monkeypatch)
    cli.main(["launch", "--approved"])
    job_id = cli.job_ids()[-1]
    assert cli.main(["wait", job_id, "--timeout", "0.3"]) == cli.JOB_RUNNING
    assert "STILL RUNNING" in capsys.readouterr().out


def test_wait_until_done_waits_past_its_timeout_and_returns_the_job_exit_code(monkeypatch, capsys):
    fake_popen(monkeypatch)
    cli.main(["load", "x", "--approved"])
    job_id = cli.job_ids()[-1]
    out = cli.Path(cli.read_job(job_id)["out"])
    out.write_text("error: the save is broken\n")

    def end_job():
        cli.time.sleep(0.6)
        # What finish_job does in the job process
        out.write_text(f"error: the save is broken\n[pdx-game job {job_id}] exit 1\n")
        cli.write_job({**cli.read_job(job_id), "exit": 1})
    import threading
    threading.Thread(target=end_job).start()
    capsys.readouterr()
    # The timeout is the cap of a plain wait; --until-done ignores it and never returns 3 for a running job
    assert cli.main(["wait", job_id, "--until-done", "--timeout", "0.1"]) == 1
    text = capsys.readouterr().out
    assert "STILL RUNNING" not in text
    assert text.endswith(f"error: the save is broken\njob {job_id}: done, exit 1\n")


def test_wait_until_done_needs_the_job_id(monkeypatch, capsys):
    fake_popen(monkeypatch)
    cli.main(["date"])
    job_id = cli.job_ids()[-1]
    capsys.readouterr()
    assert cli.main(["wait", "--until-done"]) == 1
    err = capsys.readouterr().err
    assert "--until-done needs the job id" in err and job_id in err


def test_job_takes_no_until_done_flag(capsys):
    assert cli.main(["job", "x", "--until-done"]) == 2
    assert "--until-done belongs to: wait" in capsys.readouterr().err


@pytest.mark.parametrize("argv, hint", [
    (["load", "run4_1487", "--approved"], 'pdx-game run "quit --approved; load run4_1487 --approved"'),
    (["launch", "--approved", "--speed", "4"], 'pdx-game run "quit --approved; launch --approved --speed 4"'),
])
def test_launch_and_load_fail_before_a_job_starts_while_the_game_runs(monkeypatch, capsys, argv, hint):
    calls = fake_popen(monkeypatch)
    monkeypatch.setattr(cli, "game_pid", lambda: 4242)
    assert cli.main(argv) == 1
    assert calls == [] and cli.job_ids() == []
    err = capsys.readouterr().err
    assert f"the game is already running (pid 4242), and {argv[0]} needs a stopped game" in err
    assert hint in err and "started no job" in err


def test_launch_and_load_without_approval_fail_before_a_job_starts(monkeypatch, capsys):
    calls = fake_popen(monkeypatch)
    for argv in (["load", "x"], ["launch"]):
        assert cli.main(argv) == 1
        assert f"{argv[0]} needs --approved" in capsys.readouterr().err
    assert calls == []


def test_a_chain_with_a_load_starts_while_the_game_runs(monkeypatch):
    # The chain's own quit step stops the game first, so only the step checks the game, when it runs
    calls = fake_popen(monkeypatch)
    monkeypatch.setattr(cli, "game_pid", lambda: 4242)
    assert cli.main(["run", "quit --approved; load x --approved"]) == 0
    assert len(calls) == 1


def test_wait_without_an_id_names_the_newest_job(monkeypatch, capsys):
    fake_popen(monkeypatch)
    cli.main(["quit"])
    job_id = cli.job_ids()[-1]
    cli.finish_job(job_id, 0)
    capsys.readouterr()
    for argv in (["wait"], ["wait", ""]):
        assert cli.main(argv) == 0
        assert f"no job id given; showing the newest job, {job_id}" in capsys.readouterr().err


def test_wait_with_no_jobs_or_an_unknown_id_says_so(capsys):
    assert cli.main(["wait"]) == 1
    assert "there are no jobs" in capsys.readouterr().err


def test_the_job_process_records_its_exit_code(monkeypatch, capsys):
    fake_popen(monkeypatch)
    cli.main(["quit"])
    job_id = cli.job_ids()[-1]
    monkeypatch.setenv(cli.JOB_ENV, job_id)
    monkeypatch.setattr(cli, "run_command", lambda args: 1)
    assert cli.main(["quit"]) == 1
    assert cli.read_job(job_id)["exit"] == 1
    assert f"[pdx-game job {job_id}] exit 1" in capsys.readouterr().out


def test_the_lock_holder_names_the_job(monkeypatch):
    monkeypatch.setenv(cli.JOB_ENV, "20261127-120000-run-to")
    with cli.CommandLock():
        assert cli.lock_holder().startswith("job 20261127-120000-run-to, pid ")


# ---------------------------------------------------------------- usage errors
def test_a_flag_on_the_wrong_command_names_the_commands_that_take_it(capsys):
    assert cli.main(["date", "--decode"]) == 2
    err = capsys.readouterr().err
    assert "`pdx-game date` does not take --decode. --decode belongs to: effect" in err


def test_an_unknown_flag_says_no_command_takes_it(capsys):
    assert cli.main(["effect", "x", "--fg"]) == 2
    assert "no pdx-game command takes --fg" in capsys.readouterr().err


def test_a_missing_argument_gives_the_command_usage(capsys):
    assert cli.main(["effect"]) == 2
    err = capsys.readouterr().err
    assert "required: script" in err and "pdx-game effect --help" in err


def test_no_command_points_at_help_and_the_chain(capsys):
    assert cli.main([]) == 2
    assert "pdx-game run" in capsys.readouterr().err


# ---------------------------------------------------------------- lock
def hold_lock_as(monkeypatch, job, command):
    """Hold the lock from another open file, with the holder line of another process."""
    cli.STATE_DIR.mkdir(parents=True, exist_ok=True)
    fh = open(cli.STATE_DIR / "lock", "a+")
    cli.fcntl.flock(fh, cli.fcntl.LOCK_EX | cli.fcntl.LOCK_NB)
    fh.write(f"job {job}, pid 1, command '{command}', started now\n")
    fh.flush()
    return fh


def test_a_command_fails_at_once_while_a_long_command_holds_the_lock(monkeypatch, capsys):
    fh = hold_lock_as(monkeypatch, "20261202-181941-launch", "launch --approved")
    monkeypatch.setenv(cli.JOB_ENV, "20261202-181950-date")
    t0 = cli.time.time()
    assert cli.run_command(cli.build_parser().parse_args(["date"])) == 1
    assert cli.time.time() - t0 < 1
    err = capsys.readouterr().err
    assert "launch --approved" in err and "`pdx-game wait 20261202-181941-launch --until-done`" in err
    fh.close()


def test_the_lock_is_reentrant_within_one_process():
    with cli.CommandLock(wait=0.1):
        with cli.CommandLock(wait=0.1):
            assert cli.lock_holder()
        assert cli.lock_holder()
    assert cli.lock_holder() is None


def test_a_second_run_to_fails_at_once_and_names_the_first(monkeypatch):
    fh, _ = cli.claim_single(cli.STATE_DIR / cli.RUN_TO_PID)
    # claim_single keeps the claim per open file, so a second claim in this process sees it held
    with pytest.raises(cli.GameError, match="another run-to is running"):
        cli.cmd_run_to(argparse.Namespace(checkpoints=["1337-05-01"], speed=None, poll=0, timeout=60), {})
    cli.free_single(fh)


# ---------------------------------------------------------------- run-once guard
def test_an_effect_guard_never_expires_and_the_next_effect_removes_the_last_one(monkeypatch):
    monkeypatch.setattr(cli, "game_pid", lambda: 10800)
    monkeypatch.setattr(cli, "probe", lambda: cli.Probe(0, "responsive", 10800, True, 1, 1, 1.0, False, ""))
    monkeypatch.setattr(cli, "ensure_awake", lambda state: False)
    monkeypatch.setattr(cli, "quiet_once", lambda pid, state: None)
    written = []
    monkeypatch.setattr(cli, "write_bom", lambda path, text: written.append(text))
    ids = iter(["111", "222"])
    monkeypatch.setattr(cli, "new_id", lambda: next(ids))
    monkeypatch.setattr(cli, "wait_for", lambda tail, token, timeout: f"x: {token}1 May, 1337 xxx")
    state = {}
    cli.run_effect("debug_log = a", 30, state)
    cli.run_effect("debug_log = b", 30, state)
    first, second = written[0], written[2]
    # A guard with days = 30 ran a run-to arm effect again 30 game days later, at speed 5 within 3 s
    assert "days" not in first.split("debug_log = a")[0]
    assert "remove_global_variable = agent_cmd_111" in second
    assert second.index("has_global_variable = agent_cmd_222") < second.index("remove_global_variable = agent_cmd_111")
