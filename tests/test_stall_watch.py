import argparse
import fcntl
import time

import pytest

from pdx_game import cli
from pdx_game.cli import Watch, stall_step


def run(steps, after=60):
    """Feed (now, kwargs) polls to stall_step. Returns every (now, line, alert)."""
    w, out = Watch(), []
    for now, kw in steps:
        w, lines, alert = stall_step(w, now, after, **kw)
        out += [(now, line, alert) for line in lines]
    return w, out


def test_moving_date_gives_only_ready():
    _, out = run([(t, {"date": f"d{t}", "wish": "unpause"}) for t in range(0, 300, 10)])
    assert [line for _, line, _ in out] == ["READY date d0, wish unpause"]


def test_still_date_with_unpause_alerts_once_then_resumes():
    steps = [(t, {"date": "1 April, 1337", "wish": "unpause"}) for t in range(0, 200, 10)]
    steps.append((200, {"date": "2 April, 1337", "wish": "unpause"}))
    w, out = run(steps)
    alerts = [(t, line) for t, line, alert in out if alert]
    assert alerts == [(60, "STALL game date stuck at 1 April, 1337 for 60 s while unpause is wanted")]
    assert out[-1][1] == "RESUMED date 2 April, 1337"
    assert not w.stalled


@pytest.mark.parametrize("wish", ["pause", "release", "run-to-stop"])
def test_still_date_is_expected_without_unpause(wish):
    _, out = run([(t, {"date": "same", "wish": wish}) for t in range(0, 600, 10)])
    assert not any(alert for _, _, alert in out)


def test_stall_clock_starts_at_the_wish_change():
    # Paused for 10 minutes, then unpause is wanted: no alert until 60 s after the change
    steps = [(t, {"date": "same", "wish": "pause"}) for t in range(0, 600, 10)]
    steps += [(t, {"date": "same", "wish": "unpause"}) for t in range(600, 700, 10)]
    _, out = run(steps)
    assert [t for t, _, alert in out if alert] == [660]


def test_wish_change_clears_a_stall():
    steps = [(t, {"date": "same", "wish": "unpause"}) for t in range(0, 80, 10)]
    steps.append((80, {"date": "same", "wish": "pause"}))
    _, out = run(steps)
    assert out[-1][1].startswith("CLEARED the wish is now pause")


def test_no_answer_counts_as_stuck_with_its_own_text():
    steps = [(0, {"date": "d0", "wish": "unpause"})]
    steps += [(t, {"date": None, "wish": "unpause"}) for t in range(10, 100, 10)]
    _, out = run(steps)
    alerts = [line for _, line, alert in out if alert]
    assert alerts == ["STALL no answer from the game for 60 s while unpause is wanted (last date d0)"]


def test_busy_lock_alerts_after_the_limit_and_does_not_stall():
    steps = [(0, {"date": "d0", "wish": "unpause"})]
    steps += [(t, {"busy": True}) for t in range(10, 100, 10)]
    steps.append((100, {"date": "d1", "wish": "unpause"}))
    w, out = run(steps)
    lines = [line for _, line, _ in out]
    assert "LOCK-BUSY 60 s: another pdx-game command holds the lock" in lines
    assert "LOCK-FREE after 90 s" in lines
    assert not any(line.startswith("STALL") for line in lines)
    assert w.skips == 9


def test_short_busy_runs_do_not_add_up():
    steps = []
    for start in range(0, 600, 50):
        steps += [(start + t, {"busy": True}) for t in (0, 10, 20, 30)]
        steps.append((start + 40, {"date": f"d{start}", "wish": "unpause"}))
    _, out = run(steps)
    assert not any(alert for _, _, alert in out)


# ---------------------------------------------------------------- single instance
def test_second_claim_reports_the_owner_and_free_releases(tmp_path):
    path = tmp_path / "stall-watch.pid"
    fh, owner = cli.claim_single(path)
    assert fh is not None and owner == ""
    second, owner = cli.claim_single(path)
    assert second is None and f"pid {cli.os.getpid()}" in owner
    cli.free_single(fh)
    third, owner = cli.claim_single(path)
    assert third is not None
    cli.free_single(third)


def test_second_stall_watch_exits_zero(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "STATE_DIR", tmp_path)
    fh, _ = cli.claim_single(tmp_path / cli.STALL_PID)
    args = argparse.Namespace(after=60, poll=10, max_duration=10, exit_on_alert=False)
    try:
        assert cli.cmd_stall_watch(args, {}) == 0
    finally:
        cli.free_single(fh)
    assert "already runs (pid" in capsys.readouterr().out


def test_stall_watch_exits_3_on_first_alert(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "STATE_DIR", tmp_path)
    monkeypatch.setattr(cli, "require_running", lambda: 1)
    monkeypatch.setattr(cli, "game_pid", lambda: 1)
    monkeypatch.setattr(cli, "watch_poll", lambda **kw: ("date", "same", "unpause"))
    tiers = []
    monkeypatch.setattr(cli, "request_poll", lambda state, tier: tiers.append(tier))
    args = argparse.Namespace(after=0, poll=0, max_duration=60, exit_on_alert=True)
    assert cli.cmd_stall_watch(args, {}) == 3
    # It asks for its tier after the first date read, and drops the request at the end
    assert tiers == [cli.POLL_TIERS[0], None]
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("WATCHING after=0s")
    assert any(line.startswith("STALL game date stuck at same") for line in out)
    assert out[-1].startswith("WATCH-END first alert")
    # The pid file is free again
    fh, _ = cli.claim_single(tmp_path / cli.STALL_PID)
    assert fh is not None
    cli.free_single(fh)


# ---------------------------------------------------------------- lock
def hold_lock(tmp_path):
    fh = open(tmp_path / "lock", "w")
    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fh


def test_short_lock_wait_gives_up_fast(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "STATE_DIR", tmp_path)
    fh = hold_lock(tmp_path)
    t0 = time.time()
    with pytest.raises(cli.LockBusy):
        with cli.CommandLock(wait=0.2):
            pass
    assert time.time() - t0 < 1.0
    fh.close()
    with cli.CommandLock(wait=0.2):
        pass


def test_watch_poll_skips_a_busy_lock_without_reading(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "STATE_DIR", tmp_path)

    def must_not_read(*a):
        raise AssertionError("the poll read the game under a busy lock")
    monkeypatch.setattr(cli, "game_probe", must_not_read)
    fh = hold_lock(tmp_path)
    t0 = time.time()
    assert cli.watch_poll(lock_wait=0.2) == ("busy", None, None)
    assert time.time() - t0 < 1.0
    fh.close()


def test_watch_poll_reads_date_and_wish(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "STATE_DIR", tmp_path)
    monkeypatch.setattr(cli, "game_probe", lambda state, timeout: ("1 May, 1340", (1340, 5, 1), "unpause"))
    assert cli.watch_poll(lock_wait=0.2) == ("date", "1 May, 1340", "unpause")


def test_watch_poll_leaves_a_sleeping_bridge_asleep(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "STATE_DIR", tmp_path)
    cli.save_state({"asleep": 1.0, "target": "Mod"})
    monkeypatch.setattr(cli, "game_probe", lambda *a: (_ for _ in ()).throw(AssertionError("woke it")))
    assert cli.watch_poll(lock_wait=0.2) == ("asleep", None, "release")


def test_watch_poll_falls_back_to_the_recorded_wish(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "STATE_DIR", tmp_path)
    state = {}
    cli.record_wish(state, "unpause")
    cli.save_state(state)

    def no_answer(state, timeout):
        raise cli.Timeout("no ack")
    monkeypatch.setattr(cli, "game_probe", no_answer)
    assert cli.watch_poll(lock_wait=0.2) == ("no-answer", None, "unpause")


def test_game_probe_parses_date_and_wish(monkeypatch):
    out = ["line 4: AGENT_DATE|1340|5|1", "line 9: AGENT_WISH unpause", "line 11: AGENT_WISH run-to-stop"]
    monkeypatch.setattr(cli, "run_effect", lambda body, timeout, state: ("1 May, 1340", out, []))
    assert cli.game_probe({}) == ("1 May, 1340", (1340, 5, 1), "run-to-stop")
    monkeypatch.setattr(cli, "run_effect", lambda body, timeout, state: ("1 May, 1340", [], []))
    assert cli.game_probe({})[2] == "release"


def test_main_does_not_hold_the_lock_for_long_commands():
    assert {"run-to", "stall-watch", "watch"} <= cli.UNLOCKED


def test_stall_watch_waits_for_the_game(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "STATE_DIR", tmp_path)
    pids = iter([None, None, None, 1, 1, 1, 1])
    monkeypatch.setattr(cli, "game_pid", lambda: next(pids, 1))
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    monkeypatch.setattr(cli, "watch_poll", lambda **kw: ("date", "same", "unpause"))
    monkeypatch.setattr(cli, "request_poll", lambda state, tier: tier)
    args = argparse.Namespace(after=0, poll=10, max_duration=60, exit_on_alert=True)
    assert cli.cmd_stall_watch(args, {}) == 3
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("WAITING for the game process")
    assert out[1].startswith("WATCHING after=0s poll=10s (tier 10 s)")
