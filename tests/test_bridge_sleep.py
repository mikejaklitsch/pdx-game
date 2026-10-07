import argparse
import re

import pytest

from pdx_game import cli


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """A fake user dir with one local mod, and no game process."""
    mod = tmp_path / "user" / "mod" / "Mod"
    mod.mkdir(parents=True)
    monkeypatch.setattr(cli, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(cli, "USER_DIR", tmp_path / "user")
    monkeypatch.setattr(cli, "CMD_FILE", tmp_path / "user" / "run" / "agent_cmd.txt")
    monkeypatch.setattr(cli, "local_playset_mods", lambda: [mod])
    monkeypatch.setattr(cli, "require_running", lambda: 1)
    return mod


def bridge_files(mod):
    return sorted(p.relative_to(mod).as_posix() for p in mod.rglob("*") if p.is_file())


def test_release_sleeps_the_bridge_and_keeps_the_target(sandbox, monkeypatch):
    state = {}
    cli.ensure_bridge(state)
    assert bridge_files(sandbox)
    monkeypatch.setattr(cli, "run_effect", lambda body, timeout, st: ("1 May, 1340", [], []))
    cli.cmd_release(argparse.Namespace(timeout=30, keep_bridge=False), state)
    # The registry stays as an empty file, so the game logs no "not found" line
    assert bridge_files(sandbox) == [cli.REGISTRY]
    assert (sandbox / cli.REGISTRY).read_text(encoding="utf-8-sig") == cli.REGISTRY_ASLEEP_TEXT
    assert state["target"] == "Mod" and state["asleep"]
    assert state["wish"]["want"] == "release"


def test_release_keep_bridge_keeps_it(sandbox, monkeypatch):
    state = {}
    cli.ensure_bridge(state)
    before = bridge_files(sandbox)
    monkeypatch.setattr(cli, "run_effect", lambda body, timeout, st: ("1 May, 1340", [], []))
    cli.cmd_release(argparse.Namespace(timeout=30, keep_bridge=True), state)
    assert bridge_files(sandbox) == before
    assert "asleep" not in state


def test_next_command_wakes_the_bridge_with_extra_time(sandbox, monkeypatch, capsys):
    state = {}
    cli.ensure_bridge(state)
    cli.sleep_bridge(state)
    seen = {}

    def fake_wait(tail, token, timeout):
        seen["timeout"] = timeout
        return token + "1 May, 1340"
    monkeypatch.setattr(cli, "wait_for", fake_wait)
    monkeypatch.setattr(cli, "LogTail", lambda path: type("T", (), {"poll": lambda self: ""})())
    date, _, _ = cli.run_effect("", 30, state)
    assert date == "1 May, 1340"
    # The wake grace, plus two poll intervals at the tier the game was last told
    assert seen["timeout"] == 30 + cli.WAKE_GRACE + 2 * cli.DEFAULT_POLL
    assert cli.BRIDGE_GUI in bridge_files(sandbox)
    assert "asleep" not in state
    assert "woke the sleeping bridge" in capsys.readouterr().err


def test_awake_bridge_adds_no_wait(sandbox):
    state = {}
    cli.ensure_bridge(state)
    assert cli.ensure_awake(state) is False


def test_watch_does_not_wake_a_sleeping_bridge(sandbox, monkeypatch):
    state = {}
    cli.ensure_bridge(state)
    cli.sleep_bridge(state)
    cli.save_state(state)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    cli.cmd_watch(argparse.Namespace(duration=0.01), {})
    assert bridge_files(sandbox) == [cli.REGISTRY]


def test_every_bridge_variable_is_set_and_read_in_the_wrapper():
    """The engine warns about a variable that script only sets or only reads."""
    touch = cli.VARIABLE_TOUCH
    assert "always = no" in touch
    for v in cli.BRIDGE_GLOBALS:
        assert f"has_global_variable = {v}\n" in touch and f"set_global_variable = {v}\n" in touch
    for v in cli.BRIDGE_LOCALS:
        assert f"has_local_variable = {v}\n" in touch and f"set_local_variable = {v}\n" in touch
    assert touch.count("{") == touch.count("}")


def test_bridge_variable_lists_cover_the_source():
    """A new agent_* variable in the source must join the touch lists."""
    src = open(cli.__file__, encoding="utf-8").read()
    names = set(re.findall(r"(?:global_variable|GetGlobalVariable\(')\s*=?\s*(?:\{ name = )?(agent_[a-z_]+)\b", src))
    names |= set(re.findall(r"local_variable = \{ name = (agent_[a-z_]+)", src))
    # Per-command guards are set and read in the same file; the poll tier names are built per tier
    names = {n for n in names if n not in ("agent_cmd_", "agent_cack_", "agent_poll_")}
    assert names <= set(cli.BRIDGE_GLOBALS) | set(cli.BRIDGE_LOCALS), names
    assert set(cli.POLL_GLOBALS) <= set(cli.BRIDGE_GLOBALS)


def test_gui_ack_retries_and_comes_last():
    text = cli.gui_calls_text(["[OnSetGameSpeed('(int32)3')]"], "444")
    assert text.index("run agent_start.txt") < text.index("OnSetGameSpeed") < text.index("run agent_ack.txt")
    assert "next = agent_ack_retry" in text and "TriggerAnimation('agent_ack_retry')" in text
    assert text.count("{") == text.count("}")


def test_every_bridge_file_has_a_bom_awake_and_asleep(sandbox):
    """The game logs "should be in utf8-bom encoding" for a file without one."""
    state = {}
    cli.ensure_bridge(state)
    files = [sandbox / rel for rel in bridge_files(sandbox)] + [cli.CMD_FILE]
    assert len(files) == 4
    for path in files:
        assert path.read_bytes().startswith(b"\xef\xbb\xbf"), path
    cli.sleep_bridge(state)
    assert (sandbox / cli.REGISTRY).read_bytes().startswith(b"\xef\xbb\xbf")
    assert cli.CMD_FILE.read_bytes().startswith(b"\xef\xbb\xbf")


def test_wake_writes_the_registry_entries_back(sandbox):
    state = {}
    cli.ensure_bridge(state)
    cli.sleep_bridge(state)
    repaired = cli.ensure_bridge(state)
    assert cli.REGISTRY in repaired and cli.BRIDGE_GUI in repaired
    assert (sandbox / cli.REGISTRY).read_bytes() == ("\ufeff" + cli.REGISTRY_TEXT).encode()


def test_remove_still_deletes_every_file(sandbox):
    state = {}
    cli.ensure_bridge(state)
    cli.cmd_remove(argparse.Namespace(), state)
    assert bridge_files(sandbox) == []
