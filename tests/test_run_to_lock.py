import argparse

import pytest

from pdx_game import cli


@pytest.fixture
def fake_game(tmp_path, monkeypatch):
    """run-to against a fake game: game_probe answers from a list of reads."""
    monkeypatch.setattr(cli, "STATE_DIR", tmp_path)
    monkeypatch.setattr(cli, "run_effect", lambda body, timeout, state: ("d", [], []))
    reads = []

    def probe(state, timeout=60):
        ymd, wish = reads.pop(0)
        return "d", ymd, wish
    monkeypatch.setattr(cli, "game_probe", probe)
    # No poll tier changes and no stop marker: the date reads alone end each leg
    monkeypatch.setattr(cli, "request_poll", lambda state, tier: tier)
    monkeypatch.setattr(cli, "LogScan", lambda path, token: type("S", (), {"found": lambda self: False})())
    return reads


def args(*checkpoints):
    return argparse.Namespace(checkpoints=list(checkpoints), speed=None, poll=0, timeout=60)


def test_run_to_frees_the_lock_while_it_waits(fake_game, monkeypatch, capsys):
    fake_game += [((1337, 1, 1), "release"),                       # start date
                  ((1337, 1, 2), "unpause"), ((1337, 1, 3), "run-to-stop"),
                  ((1337, 1, 3), "run-to-stop"),                   # still: the stop holds
                  ((1337, 1, 3), "pause")]                         # date for the result line
    free = []

    def sleep(seconds):
        # Another command must get the lock while run-to waits
        with cli.CommandLock(wait=0.1):
            free.append(True)
    monkeypatch.setattr(cli.time, "sleep", sleep)
    cli.cmd_run_to(args("1337-01-03"), {})
    assert len(free) == 3
    assert capsys.readouterr().out.strip() == "1337-01-03: paused at 1337-01-03"
    assert cli.load_state()["wish"]["want"] == "pause"


def test_run_to_stops_when_another_command_takes_control(fake_game, monkeypatch):
    fake_game += [((1337, 1, 1), "release"), ((1337, 1, 2), "pause")]
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    with pytest.raises(cli.GameError, match="changed to pause"):
        cli.cmd_run_to(args("1337-02-01"), {})


def test_run_to_skips_a_poll_when_the_lock_is_busy(fake_game, monkeypatch, capsys):
    fake_game += [((1337, 1, 1), "release"), ((1337, 1, 2), "run-to-stop"),
                  ((1337, 1, 2), "run-to-stop"), ((1337, 1, 2), "pause")]
    real = cli.locked_step
    calls = []

    def flaky(fn):
        calls.append(fn)
        if len(calls) == 3:
            raise cli.LockBusy("busy")
        return real(fn)
    monkeypatch.setattr(cli, "locked_step", flaky)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    cli.cmd_run_to(args("1337-01-02"), {})
    assert "paused at 1337-01-02" in capsys.readouterr().out
