import pytest

from pdx_game import cli

EU5 = ["eu5.exe", "10800", "Console", "1", "7,694,188 K", "{status}", "PC\\user", "0:46:{s:02d}", "Europa Universalis V"]


def fake_tasklist(monkeypatch, status="Running", cpu=[49], reporter=False):
    def rows(image, verbose=False):
        if image == "eu5.exe" and status:
            return [[c.format(status=status, s=cpu[0]) for c in EU5]]
        if image == cli.CRASH_REPORTER and reporter:
            return [[cli.CRASH_REPORTER, "1"]]
        return []
    monkeypatch.setattr(cli, "tasklist_rows", rows)


def test_probe_reads_not_responding_and_cpu_time(monkeypatch):
    fake_tasklist(monkeypatch, status="Not Responding")
    p = cli.probe()
    assert (p.state, p.pid, p.responding, p.cpu_seconds) == ("not-responding", 10800, False, 46 * 60 + 49)


def test_probe_calls_an_open_crash_reporter_a_crash(monkeypatch):
    fake_tasklist(monkeypatch, status=None, reporter=True)
    assert cli.probe().state == "crashed"


def test_liveness_stops_on_a_new_crash_folder(monkeypatch):
    fake_tasklist(monkeypatch)
    live = cli.Liveness()
    (cli.CRASH_DIR / "Europa Universalis V20261127_121802").mkdir(parents=True)
    with pytest.raises(cli.GameError, match="new crash folder"):
        live.check()


def test_liveness_text_reports_the_facts_of_a_not_responding_wait(monkeypatch):
    cpu = [10]
    fake_tasklist(monkeypatch, status="Not Responding", cpu=cpu)
    live = cli.Liveness()
    live.check()
    cpu[0] = 40
    live.check()
    text = live.text()
    assert "NOT RESPONDING" in text and "CPU time +30 s" in text


def test_lock_holder_names_the_command_that_holds_the_lock(monkeypatch):
    monkeypatch.setattr(cli.sys, "argv", ["pdx-game", "effect", "debug_log = x"])
    assert cli.lock_holder() is None
    with cli.CommandLock():
        assert "command 'effect debug_log = x'" in cli.lock_holder()
    assert cli.lock_holder() is None


def probes(monkeypatch, answers):
    """Patch probe to return one reading per answer: True responds, False does not."""
    seq = iter(answers)
    taken = []

    def fake():
        taken.append(next(seq))
        return cli.Probe(len(taken), "responsive" if taken[-1] else "not-responding", 1, taken[-1],
                         100, 5, 2.0, False, "")
    monkeypatch.setattr(cli, "probe", fake)
    return taken


def test_ping_rule_needs_three_failed_probes_in_a_row(monkeypatch):
    probes(monkeypatch, [False, False, False])
    failed = cli.ping_until_answer()
    assert failed.startswith("3 probes in a row") and failed.count("not-responding") == 3


def test_ping_rule_passes_when_the_game_answers_before_the_limit(monkeypatch):
    taken = probes(monkeypatch, [False, False, True])
    assert cli.ping_until_answer() == ""
    assert len(taken) == 3


def test_a_responding_probe_resets_the_count(monkeypatch):
    ping = cli.Pinger()
    p = lambda ok: cli.Probe(0, "", 1, ok, 0, 0, 0.0, False, "")
    assert [ping.add(p(x)) for x in (False, False, True, False, False)] == [False] * 5
    assert ping.add(p(False)) is True


def test_a_crash_stops_the_ping_at_once(monkeypatch):
    monkeypatch.setattr(cli, "probe", lambda: cli.Probe(0, "crashed", None, None, None, 0, None, True, "x"))
    with pytest.raises(cli.GameError, match="crashed"):
        cli.ping_until_answer()


def test_ping_command_saves_the_rule_and_a_command_flag_overrides_it(monkeypatch, capsys):
    monkeypatch.setattr(cli, "PING_OVERRIDE", {})
    assert cli.ping_settings() == cli.PING_DEFAULTS
    cli.main(["ping", "--interval", "2", "--failures", "5"])
    assert "after 5 failed probes in a row, 2 s apart" in capsys.readouterr().out
    monkeypatch.setattr(cli, "run_command", lambda args: 0)
    monkeypatch.setenv(cli.JOB_ENV, "20261127-120000-date")
    cli.main(["date", "--ping-failures", "7"])
    assert cli.ping_settings() == {"interval": 2, "failures": 7}


def test_the_wait_reports_a_game_that_fails_the_ping_rule_and_keeps_waiting(monkeypatch, tmp_path, capsys):
    probes(monkeypatch, [False] * 3 + [True] * 20)
    clock = [0]

    def tick():
        clock[0] += 1
        return clock[0]
    monkeypatch.setattr(cli.time, "time", tick)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    tail = cli.LogTail(tmp_path / "debug.log")
    with pytest.raises(cli.Timeout):
        cli.wait_for(tail, "AGENT_ACK 1 ", 6)
    out = capsys.readouterr().out
    assert "game NOT RESPONDING" in out and "game recovered" in out and "(responding)" in out


def reading(ok, cpu, size, pid=1):
    return cli.Probe(0, "responsive" if ok else "not-responding", pid, ok, cpu, size, 0.0, False, "")


def test_a_busy_game_that_gains_cpu_time_does_not_fail_the_ping_rule():
    # 2026-12-04: a long tick reported Not Responding while CPU time rose 16 s per probe
    ping = cli.Pinger()
    assert [ping.add(reading(False, 100 + 16 * i, 5)) for i in range(6)] == [False] * 6


def test_a_busy_game_that_writes_debug_log_does_not_fail_the_ping_rule():
    ping = cli.Pinger()
    assert [ping.add(reading(False, 100, 5 + i)) for i in range(6)] == [False] * 6


def test_a_game_with_no_progress_for_the_whole_window_fails_the_ping_rule():
    ping = cli.Pinger()
    assert [ping.add(reading(False, 100 + i, 5)) for i in range(3)] == [False] * 3
    assert [ping.add(reading(False, 102, 5)) for _ in range(3)] == [False, False, True]


def test_a_new_pid_is_not_progress():
    ping = cli.Pinger()
    ping.add(reading(False, 100, 5, pid=1))
    ping.add(reading(False, 900, 9, pid=2))
    assert ping.add(reading(False, 900, 9, pid=2)) is True


def test_probe_never_reports_a_negative_debug_log_age(monkeypatch):
    fake_tasklist(monkeypatch)
    cli.DEBUG_LOG.parent.mkdir(parents=True, exist_ok=True)
    cli.DEBUG_LOG.write_text("x")
    future = cli.time.time() + 5
    cli.os.utime(cli.DEBUG_LOG, (future, future))
    assert cli.probe().log_age == 0.0


def test_status_shows_the_last_liveness_change_of_the_running_game(monkeypatch, capsys):
    ping = cli.Pinger()
    for _ in range(3):
        ping.add(reading(False, 100, 5, pid=10800))
    ping.add(reading(False, 120, 9, pid=10800))
    out = capsys.readouterr().out
    assert "game NOT RESPONDING" in out
    assert "game recovered" in out and "busy, with progress" in out and "CPU time +20 s, debug.log +4 bytes" in out
    fake_tasklist(monkeypatch)
    cli.cmd_status(cli.argparse.Namespace(), {"asleep": 1})
    assert "liveness: last change" in capsys.readouterr().out
