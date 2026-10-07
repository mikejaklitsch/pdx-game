import argparse
import os

import pytest

from pdx_game import cli


@pytest.fixture
def mod(tmp_path, monkeypatch):
    mod = tmp_path / "mod" / "Mod"
    mod.mkdir(parents=True)
    monkeypatch.setattr(cli, "local_playset_mods", lambda: [mod])
    return mod


def test_bridge_has_one_poll_widget_per_tier_and_the_default_covers_no_value():
    text = cli.BRIDGE_TEXT
    for tier in cli.POLL_TIERS:
        assert f'name = "agent_poll_{tier}"' in text
        assert f"duration = {tier}\n" in text
    # The default tier shows when no tier variable is set; every other tier shows on its own variable
    for v in cli.POLL_GLOBALS:
        assert f"visible = \"[GetGlobalVariable('{v}').IsSet]\"" in text
        assert f"Not(GetGlobalVariable('{v}').IsSet)" in text
    assert "GetVariableSystem" not in text
    assert text.count("{") == text.count("}")
    assert "agent_slow" not in text and "agent_bridge_slow_at" not in cli.REGISTRY_TEXT


def test_poll_effect_sets_at_most_one_tier_variable():
    for tier in cli.POLL_TIERS:
        body = cli.poll_effect(tier)
        sets = [ln for ln in body.splitlines() if ln.startswith("set_global_variable")]
        assert sets == ([] if tier == cli.DEFAULT_POLL else [f"set_global_variable = agent_poll_{tier}"])
        assert body.count("remove_global_variable") == len(cli.POLL_GLOBALS) - len(sets)


def test_bridge_version_reads_the_first_line():
    assert cli.bridge_version(cli.BRIDGE_TEXT) == cli.BRIDGE_VERSION
    assert cli.bridge_version("﻿# pdx-game bridge. pdx-game injects and repairs this file") == 0
    assert cli.bridge_version(None) == 0


def test_ensure_bridge_replaces_an_older_bridge(mod):
    (mod / cli.BRIDGE_GUI).parent.mkdir(parents=True)
    cli.write_bom(mod / cli.BRIDGE_GUI, "# pdx-game bridge. pdx-game injects and repairs this file\n")
    assert cli.BRIDGE_GUI in cli.ensure_bridge({})
    assert cli.bridge_version(cli.read_text(mod / cli.BRIDGE_GUI)) == cli.BRIDGE_VERSION
    assert cli.STOP_FILE.exists()


def test_ensure_bridge_refuses_a_newer_bridge(mod):
    (mod / cli.BRIDGE_GUI).parent.mkdir(parents=True)
    newer = f"# pdx-game bridge v{cli.BRIDGE_VERSION + 1}. pdx-game injects and repairs this file\n"
    cli.write_bom(mod / cli.BRIDGE_GUI, newer)
    with pytest.raises(cli.GameError, match="newer than this pdx-game"):
        cli.ensure_bridge({})
    assert cli.read_text(mod / cli.BRIDGE_GUI) == "﻿" + newer


def test_tier_at_most():
    assert cli.tier_at_most(0) == 1
    assert cli.tier_at_most(5) == 5
    assert cli.tier_at_most(29) == 10
    assert cli.tier_at_most(30) == 30
    assert cli.tier_at_most(3600) == 60


def test_requests_override_the_base_and_dead_requests_drop(monkeypatch):
    state = {"poll": {"base": 2, "requests": {str(os.getpid()): 30, "999999999": 10}}}
    monkeypatch.setattr(cli, "pid_alive", lambda pid: pid == os.getpid())
    assert cli.effective_poll(state) == 30
    assert list(state["poll"]["requests"]) == [str(os.getpid())]
    state["poll"]["requests"] = {}
    assert cli.effective_poll(state) == 2
    assert cli.effective_poll({}) == cli.DEFAULT_POLL


def test_apply_poll_runs_one_effect_only_on_a_change(monkeypatch):
    bodies = []
    monkeypatch.setattr(cli, "run_effect", lambda body, timeout, state: bodies.append(body) or ("d", [], []))
    monkeypatch.setattr(cli, "run_gui_calls", lambda *a: pytest.fail("a tier change needs no GUI one-shot"))
    state = {}
    cli.request_poll(state, 30)
    cli.request_poll(state, 30)
    assert bodies == [cli.poll_effect(30)]
    assert cli.poll_wait(state) == 60
    cli.request_poll(state, None)
    assert bodies[-1] == cli.poll_effect(cli.DEFAULT_POLL)
    assert cli.poll_wait(state) == 2 * cli.DEFAULT_POLL


def test_poll_command_sets_the_base(monkeypatch, capsys):
    monkeypatch.setattr(cli, "run_effect", lambda body, timeout, state: ("d", [], []))
    state = {}
    cli.cmd_poll(argparse.Namespace(tier=10, timeout=60), state)
    assert state["poll"]["base"] == 10 and state["poll"]["applied"] == 10
    assert "poll every 10 s (base 10 s)" in capsys.readouterr().out


def test_log_scan_finds_a_token_cut_between_reads(tmp_path, monkeypatch):
    log = tmp_path / "debug.log"
    log.write_bytes(b"[head of this session]\n" + b"x" * 100)
    monkeypatch.setattr(cli.LogScan, "CHUNK", 8)
    scan = cli.LogScan(log, "AGENT_STOP 42 ")
    assert not scan.found()
    with open(log, "ab") as f:
        f.write(b"noise AGENT_STOP 42 2 April, 1437\n")
    assert scan.found()


def test_run_leg_sets_the_slow_tier_in_the_arm_effect_and_the_marker_resets_it(monkeypatch):
    state = {}
    monkeypatch.setattr(cli, "locked_step", lambda fn: fn(state))
    armed = []
    monkeypatch.setattr(cli, "arm_run_to", lambda days, st, extra="": armed.append(extra))
    monkeypatch.setattr(cli, "run_effect", lambda *a: pytest.fail("no separate tier effect"))
    monkeypatch.setattr(cli, "run_gui_calls", lambda *a: pytest.fail("no GUI one-shot"))
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    monkeypatch.setattr(cli, "run_to_poll", lambda st, label: pytest.fail("no date read before the next poll"))
    marks = iter([False, False, True, True])
    stop_text = []

    class Scan:
        def __init__(self, path, token):
            stop_text.append(cli.read_text(cli.STOP_FILE))

        def found(self):
            return next(marks)
    monkeypatch.setattr(cli, "LogScan", Scan)
    args = argparse.Namespace(speed=None, poll=30, timeout=60)
    cli.run_leg(args, 1000, (1342, 4, 1), "1342-04-01", 30)
    assert armed == [cli.poll_effect(30)]
    # The marker file selects the default tier again, and run-to records that the game polls at it
    assert stop_text == [None]  # LogScan is made before arm writes the file
    assert state["poll"]["applied"] == cli.DEFAULT_POLL
    assert state["poll"]["requests"] == {str(cli.os.getpid()): cli.DEFAULT_POLL}
    assert cli.read_text(cli.STOP_FILE) == "\ufeff" + cli.NOOP_TEXT


def test_stop_marker_file_resets_the_tier(monkeypatch):
    state = {}
    monkeypatch.setattr(cli, "locked_step", lambda fn: fn(state))
    written = []

    def arm(days, st, extra=""):
        written.append(cli.read_text(cli.STOP_FILE))
    monkeypatch.setattr(cli, "arm_run_to", arm)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    monkeypatch.setattr(cli, "LogScan", lambda path, token: type("S", (), {"found": lambda self: True})())
    cli.run_leg(argparse.Namespace(speed=None, poll=30, timeout=60), 10, (1337, 4, 11), "1337-04-11", 30)
    assert "AGENT_STOP" in written[0] and cli.poll_effect(cli.DEFAULT_POLL) in written[0]
