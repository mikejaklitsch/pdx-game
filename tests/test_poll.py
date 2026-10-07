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
    assert "Not(GetVariableSystem.Exists('agent_poll'))" in text
    assert text.count("Not(GetVariableSystem.Exists('agent_poll'))") == 1
    assert text.count("{") == text.count("}")
    assert "agent_slow" not in text and "agent_bridge_slow_at" not in cli.REGISTRY_TEXT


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


def test_apply_poll_sets_the_gui_variable_only_on_a_change(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "run_gui_calls", lambda c, timeout, state: calls.append(c) or ("d", []))
    state = {}
    cli.request_poll(state, 30)
    cli.request_poll(state, 30)
    assert calls == [["[GetVariableSystem.Set('agent_poll', '30')]"]]
    assert cli.poll_wait(state) == 60
    cli.request_poll(state, None)
    assert calls[-1] == ["[GetVariableSystem.Set('agent_poll', '2')]"]
    assert cli.poll_wait(state) == 2 * cli.DEFAULT_POLL


def test_poll_command_sets_the_base(monkeypatch, capsys):
    monkeypatch.setattr(cli, "run_gui_calls", lambda c, timeout, state: ("d", []))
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


def test_run_leg_ends_on_the_stop_marker(monkeypatch):
    monkeypatch.setattr(cli, "locked_step", lambda fn: fn({}))
    monkeypatch.setattr(cli, "arm_run_to", lambda days, st: None)
    monkeypatch.setattr(cli, "request_poll", lambda st, tier: tier)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    monkeypatch.setattr(cli, "run_to_poll", lambda st, label: pytest.fail("no date read before the next poll"))
    marks = iter([False, False, True])
    monkeypatch.setattr(cli, "LogScan", lambda path, token: type("S", (), {"found": lambda self: next(marks)})())
    args = argparse.Namespace(speed=None, poll=30, timeout=60)
    cli.run_leg(args, 1000, (1342, 4, 1), "1342-04-01", 30)
    assert cli.read_text(cli.STOP_FILE) == "﻿" + cli.NOOP_TEXT
