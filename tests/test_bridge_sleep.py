import argparse
import re
from types import SimpleNamespace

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
    # The popup copies exist only where the vanilla source files do
    copies = sum((cli.GAME_DIR / rel).is_file() for rel in cli.POPUP_GUIS)
    assert len(files) == 4 + copies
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


def test_idle_watcher_waits_while_the_bridge_was_used_recently(sandbox, monkeypatch):
    state = {}
    cli.ensure_bridge(state)
    monkeypatch.setattr(cli, "IDLE_SLEEP", 120)
    state["idle_watcher"] = cli.os.getpid()
    state["last_use"] = 1000.0
    assert cli.idle_sleep_step(state, 1030.0) == 90
    assert "asleep" not in state and bridge_files(sandbox) != [cli.REGISTRY]


def test_idle_watcher_sleeps_an_idle_bridge_like_release(sandbox, monkeypatch):
    state = {}
    cli.ensure_bridge(state)
    monkeypatch.setattr(cli, "IDLE_SLEEP", 120)
    monkeypatch.setattr(cli, "game_pid", lambda: 1)
    monkeypatch.setattr(cli, "probe", lambda: SimpleNamespace(state="responsive", responding=True))
    effects = []
    monkeypatch.setattr(cli, "run_effect", lambda body, timeout, st: effects.append(body) or ("1 May, 1340", [], []))
    state["idle_watcher"] = cli.os.getpid()
    state["last_use"] = 1000.0
    assert cli.idle_sleep_step(state, 1200.0) is None
    assert effects == [cli.RELEASE_EFFECT]
    assert state["asleep"] and state["wish"]["want"] == "release"
    assert bridge_files(sandbox) == [cli.REGISTRY]
    assert "idle_watcher" not in state


def test_idle_watcher_skips_the_release_effect_when_the_game_does_not_respond(sandbox, monkeypatch):
    state = {}
    cli.ensure_bridge(state)
    monkeypatch.setattr(cli, "IDLE_SLEEP", 120)
    monkeypatch.setattr(cli, "game_pid", lambda: 1)
    monkeypatch.setattr(cli, "probe", lambda: cli.Probe(0, "not-responding", 1, False, 0, 0, 0.0, False, ""))
    effects = []
    monkeypatch.setattr(cli, "run_effect", lambda body, timeout, st: effects.append(body))
    state["idle_watcher"] = cli.os.getpid()
    state["last_use"] = 1000.0
    assert cli.idle_sleep_step(state, 1200.0) is None
    assert effects == []
    assert state["asleep"] and bridge_files(sandbox) == [cli.REGISTRY]


def test_idle_watcher_does_not_put_removed_bridge_files_back(sandbox, monkeypatch):
    state = {}
    cli.ensure_bridge(state)
    cli.remove_bridge_files(sandbox)
    monkeypatch.setattr(cli, "IDLE_SLEEP", 120)
    monkeypatch.setattr(cli, "game_pid", lambda: 1)
    monkeypatch.setattr(cli, "run_effect", lambda *a: pytest.fail("no effect may run"))
    state["idle_watcher"] = cli.os.getpid()
    state["last_use"] = 0.0
    assert cli.idle_sleep_step(state, 1000.0) is None
    assert state["asleep"] and not (sandbox / cli.BRIDGE_GUI).exists()


def test_a_replaced_watcher_stops(sandbox, monkeypatch):
    state = {"target": "Mod", "idle_watcher": cli.os.getpid() + 1, "last_use": 0.0}
    monkeypatch.setattr(cli, "IDLE_SLEEP", 120)
    assert cli.idle_sleep_step(state, 1000.0) is None


def test_note_use_starts_no_watcher_without_a_game(sandbox, monkeypatch):
    state = {}
    cli.ensure_bridge(state)
    monkeypatch.setattr(cli, "IDLE_SLEEP", 120)
    monkeypatch.setattr(cli.subprocess, "Popen", lambda *a, **k: pytest.fail("no watcher without a game"))
    cli.note_use(state)
    assert state["last_use"] > 0 and "idle_watcher" not in state


def test_idle_watcher_sleeps_the_bridge_when_the_game_is_gone(sandbox, monkeypatch):
    """A game that the user starts later must not find an awake bridge."""
    state = {}
    cli.ensure_bridge(state)
    monkeypatch.setattr(cli, "IDLE_SLEEP", 120)
    monkeypatch.setattr(cli, "run_effect", lambda *a: pytest.fail("no game, no effect"))
    state["idle_watcher"] = cli.os.getpid()
    state["last_use"] = 0.0
    assert cli.idle_sleep_step(state, 1000.0) is None
    assert state["asleep"] and bridge_files(sandbox) == [cli.REGISTRY]


def test_quit_sleeps_the_bridge(sandbox, monkeypatch):
    state = {}
    cli.ensure_bridge(state)
    cli.cmd_quit(argparse.Namespace(approved=True), state)
    assert state["asleep"] and bridge_files(sandbox) == [cli.REGISTRY]


def test_quiet_runs_once_per_game_process(sandbox, monkeypatch):
    runs = []
    monkeypatch.setattr(cli, "quiet_warnings", lambda st: runs.append(1))
    state = {}
    cli.quiet_once(7, state)
    cli.quiet_once(7, state)
    assert runs == [1]
    cli.quiet_once(8, state)
    assert runs == [1, 1]
