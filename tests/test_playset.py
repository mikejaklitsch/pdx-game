"""Playset and load commands. Each test works on a copy of the real playsets.json
in a temp folder. No test starts or talks to the game."""
import argparse
import json
import shutil
from pathlib import Path

import pytest

from pdx_game import cli

REAL_USER_DIR = Path("/mnt/c/Users/Mjaklitsch/Documents/Paradox Interactive/Europa Universalis V")
REAL_PLAYSETS = REAL_USER_DIR / "playsets.json"
REAL_CONTINUE = REAL_USER_DIR / "continue_game.json"

pytestmark = pytest.mark.skipif(not REAL_PLAYSETS.exists(), reason="no real playsets.json to copy")


@pytest.fixture
def user(tmp_path, monkeypatch):
    """A temp user dir with copies of playsets.json and continue_game.json, a temp
    state dir, and a stopped game."""
    udir = tmp_path / "user"
    udir.mkdir()
    shutil.copyfile(REAL_PLAYSETS, udir / "playsets.json")
    if REAL_CONTINUE.exists():
        shutil.copyfile(REAL_CONTINUE, udir / "continue_game.json")
    else:
        (udir / "continue_game.json").write_text(cli.continue_game_text("x", "2026-01-01 00:00:00", "1.4.0"))
    monkeypatch.setattr(cli, "USER_DIR", udir)
    monkeypatch.setattr(cli, "SAVE_DIR", udir / "save games")
    monkeypatch.setattr(cli, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(cli, "game_pid", lambda: None)
    return udir


def read_playsets(udir):
    return json.loads((udir / "playsets.json").read_text(encoding="utf-8"))


def ns(**kw):
    return argparse.Namespace(**kw)


def other_playset(data):
    """The first playset that is not active."""
    return next(ps["name"] for ps in data["playsets"] if not ps.get("isActive"))


def test_activate_leaves_exactly_one_active_and_keeps_key_order(user):
    before = read_playsets(user)
    name = other_playset(before)
    cli.cmd_playset_activate(ns(name=name), {})
    after = read_playsets(user)
    active = [ps for ps in after["playsets"] if ps.get("isActive")]
    assert [ps["name"] for ps in active] == [name]
    assert list(active[0])[:2] == ["name", "isActive"]
    assert list(after) == list(before)
    assert [ps["name"] for ps in after["playsets"]] == [ps["name"] for ps in before["playsets"]]
    for old, new in zip(before["playsets"], after["playsets"]):
        old_keys = [k for k in old if k != "isActive"]
        new_keys = [k for k in new if k != "isActive"]
        assert old_keys == new_keys
        # Only isActive changes; the mods and DLC stay the same.
        assert {k: v for k, v in old.items() if k != "isActive"} == {k: v for k, v in new.items() if k != "isActive"}


def test_written_file_is_tab_indented_without_bom(user):
    cli.cmd_playset_activate(ns(name=other_playset(read_playsets(user))), {})
    raw = (user / "playsets.json").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert raw.startswith(b'{\n\t"file_version"')


def test_activate_unknown_name_lists_known_names(user):
    before = (user / "playsets.json").read_bytes()
    with pytest.raises(cli.GameError) as e:
        cli.cmd_playset_activate(ns(name="no such playset 123"), {})
    assert "Known playsets" in str(e.value)
    assert read_playsets(user)["playsets"][0]["name"] in str(e.value)
    assert (user / "playsets.json").read_bytes() == before


@pytest.mark.parametrize("fn,args", [
    (cli.cmd_playset_activate, {"name": "x"}),
    (cli.cmd_playset_push, {}),
    (cli.cmd_playset_pop, {}),
    (cli.cmd_playset_create, {"name": "n", "source": "x", "dlc_on": [], "dlc_off": [],
                              "add_mod": [], "remove_mod": []}),
])
def test_file_changes_refuse_while_the_game_runs(user, monkeypatch, fn, args):
    monkeypatch.setattr(cli, "game_pid", lambda: 1234)
    before = (user / "playsets.json").read_bytes()
    with pytest.raises(cli.GameError, match="game is running"):
        fn(ns(**args), {"playset_stack": [{"playset": "x", "continue_game": None, "time": 0}]})
    assert (user / "playsets.json").read_bytes() == before


def test_push_pop_round_trip_restores_name_and_continue_game_bytes(user):
    state = {}
    data = read_playsets(user)
    old_active = cli.active_playset(data)["name"]
    old_continue = (user / "continue_game.json").read_bytes()
    cli.cmd_playset_push(ns(), state)
    assert len(state["playset_stack"]) == 1
    cli.cmd_playset_activate(ns(name=other_playset(data)), state)
    (user / "continue_game.json").write_text(cli.continue_game_text("other", "2026-01-01 00:00:00", "1.4.0"))
    cli.cmd_playset_pop(ns(), state)
    assert cli.active_playset(read_playsets(user))["name"] == old_active
    assert (user / "continue_game.json").read_bytes() == old_continue
    assert state["playset_stack"] == []
    # The stack survives a save and a load of the state file, as between two commands.
    cli.cmd_playset_push(ns(), state)
    cli.save_state(state)
    assert cli.load_state()["playset_stack"][0]["playset"] == old_active


def test_pop_on_empty_stack_refuses(user):
    with pytest.raises(cli.GameError, match="empty"):
        cli.cmd_playset_pop(ns(), {})


def test_pop_keeps_entry_when_its_playset_is_gone(user):
    state = {"playset_stack": [{"playset": "deleted playset 123", "continue_game": None, "time": 0}]}
    with pytest.raises(cli.GameError, match="no playset named"):
        cli.cmd_playset_pop(ns(), state)
    assert len(state["playset_stack"]) == 1
    assert (user / "continue_game.json").exists()


def create_args(**kw):
    base = {"dlc_on": [], "dlc_off": [], "add_mod": [], "remove_mod": []}
    base.update(kw)
    return ns(**base)


def test_create_copies_mods_and_dlc_and_is_not_active(user):
    data = read_playsets(user)
    source = max(data["playsets"], key=lambda ps: len(ps["orderedListMods"]))
    cli.cmd_playset_create(create_args(name="pdx test copy", source=source["name"]), {})
    after = read_playsets(user)
    new = cli.find_playset(after, "pdx test copy")
    assert "isActive" not in new
    assert list(new)[0] == "name"
    assert [k for k in new if k != "name"] == [k for k in source if k not in ("name", "isActive")]
    assert new["orderedListMods"] == source["orderedListMods"]
    assert new["DLC"] == source["DLC"]
    assert len([ps for ps in after["playsets"] if ps.get("isActive")]) == 1
    assert after["playsets"][:-1] == data["playsets"]


def test_create_applies_dlc_and_mod_changes(user, tmp_path, monkeypatch):
    data = read_playsets(user)
    source = next((ps for ps in data["playsets"]
                   if len(ps["orderedListMods"]) >= 2 and len(ps["DLC"]) >= 2), None)
    if source is None:
        # The real file can hold only single-mod playsets; give the copy one with two mods.
        source = next(ps for ps in data["playsets"] if ps["orderedListMods"] and len(ps["DLC"]) >= 2)
        source["orderedListMods"].append({"path": "C:/pdx-test/second mod/", "isEnabled": True})
        (user / "playsets.json").write_text(json.dumps(data, indent="\t"), encoding="utf-8")
    dlc_on = source["DLC"][0]["paradoxAppId"]
    dlc_off = source["DLC"][1]["paradoxAppId"]
    removed = source["orderedListMods"][0]["path"]
    # A local mod with metadata, found by its metadata name
    mod = user / "mod" / "Pdx Test Mod"
    (mod / ".metadata").mkdir(parents=True)
    (mod / ".metadata" / "metadata.json").write_text('{"name": "Pdx Test Display", "id": "pdx_test_mod"}')
    monkeypatch.setattr(cli, "workshop_dir", lambda: tmp_path / "no workshop")
    cli.cmd_playset_create(create_args(name="pdx test changed", source=source["name"],
                                       dlc_on=[dlc_on], dlc_off=[dlc_off],
                                       add_mod=["Pdx Test Display"], remove_mod=[removed]), {})
    new = cli.find_playset(read_playsets(user), "pdx test changed")
    dlc = {d["paradoxAppId"]: d["isEnabled"] for d in new["DLC"]}
    assert dlc[dlc_on] is True and dlc[dlc_off] is False
    paths = [m["path"] for m in new["orderedListMods"]]
    assert not any(cli.same_mod_path(p, removed) for p in paths)
    assert paths[-1] == cli.game_mod_path(mod)
    assert new["orderedListMods"][-1]["isEnabled"] is True
    assert len(paths) == len(source["orderedListMods"])
    # The source playset does not change.
    assert cli.find_playset(read_playsets(user), source["name"]) == source


def test_create_refuses_existing_name_and_unknown_items(user):
    data = read_playsets(user)
    name = data["playsets"][0]["name"]
    before = (user / "playsets.json").read_bytes()
    with pytest.raises(cli.GameError, match="exists"):
        cli.cmd_playset_create(create_args(name=name.upper(), source=name), {})
    with pytest.raises(cli.GameError, match="no playset named"):
        cli.cmd_playset_create(create_args(name="pdx new", source="no such playset 123"), {})
    with pytest.raises(cli.GameError, match="has no DLC"):
        cli.cmd_playset_create(create_args(name="pdx new", source=name, dlc_on=["no_such_dlc"]), {})
    with pytest.raises(cli.GameError, match="matches 0 mods"):
        cli.cmd_playset_create(create_args(name="pdx new", source=name, remove_mod=["no such mod"]), {})
    with pytest.raises(cli.GameError, match="not found"):
        cli.cmd_playset_create(create_args(name="pdx new", source=name, add_mod=["/mnt/c/no/such/mod"]), {})
    assert (user / "playsets.json").read_bytes() == before


def test_game_mod_path_matches_the_playsets_form():
    assert (cli.game_mod_path(Path("/mnt/d/Program Files (x86)/Steam/steamapps/workshop/content/3450310/123"))
            == "D:/Program Files (x86)/Steam/steamapps/workshop/content/3450310/123/")
    assert cli.same_mod_path("C:\\Mods\\A\\", "c:/mods/a")


def test_continue_game_text_matches_the_game_layout():
    text = cli.continue_game_text("my_save", "2026-10-04 19:40:54", "1.4.0")
    assert text == ('{\n\t"title":\t"my_save",\n\t"desc":\t"Save description not implemented",\n'
                    '\t"date":\t"2026-10-04 19:40:54",\n\t"rawGameVersion":\t"1.4.0"\n}\n')
    if REAL_CONTINUE.exists():
        real = json.loads(REAL_CONTINUE.read_text(encoding="utf-8"))
        same = cli.continue_game_text(real["title"], real["date"], real["rawGameVersion"])
        assert same.encode() == REAL_CONTINUE.read_bytes()


# ---------------------------------------------------------------- load and launch --playset
@pytest.fixture
def no_game(user, monkeypatch):
    """Record the game start and each call into the game instead of making it."""
    calls = []
    monkeypatch.setattr(cli, "CMD_FILE", user / "run" / "agent_cmd.txt")
    monkeypatch.setattr(cli, "ensure_bridge", lambda state, requested=None: calls.append(("bridge", state.setdefault("target", "m"))) or [])
    monkeypatch.setattr(cli, "bridge_target", lambda state, requested=None: user / "mod" / "m")
    monkeypatch.setattr(cli, "subprocess", type("S", (), {"run": staticmethod(lambda argv, **kw: calls.append(("start", argv)))}))
    monkeypatch.setattr(cli, "to_win", lambda p: str(p))
    monkeypatch.setattr(cli, "require_running", lambda: 1)
    # The game process appears only after the start, as start_game expects
    monkeypatch.setattr(cli, "game_pid", lambda: 1 if any(c[0] == "start" for c in calls) else None)
    monkeypatch.setattr(cli, "wait_for", lambda tail, token, timeout: f"{token}1337.1.1")
    monkeypatch.setattr(cli, "run_console", lambda cmds, timeout, state: calls.append(("console", cmds)) or "d")
    monkeypatch.setattr(cli, "quiet_warnings", lambda state: calls.append(("quiet",)))
    monkeypatch.setattr(cli, "set_pause_wish", lambda want, timeout, state: calls.append(("wish", want)))
    monkeypatch.setattr(cli, "run_effect", lambda body, timeout, state: ("1337.1.1", [], []))
    monkeypatch.setattr(cli, "run_gui_calls", lambda calls_, timeout, state: calls.append(("gui", calls_)) or ("d", []))
    monkeypatch.setattr(cli, "press_lobby_start", lambda state, observe=False: calls.append(("lobby", observe)))
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    return calls


def load_args(**kw):
    base = {"save": "pdx_test_save", "playset": None, "approved": True, "observe": True, "play": None,
            "speed": 5, "timeout": 5}
    base.update(kw)
    return ns(**base)


def make_save(user, name="pdx_test_save"):
    (user / "save games").mkdir(exist_ok=True)
    (user / "save games" / f"{name}.eu5").write_bytes(b"save")


def test_load_writes_continue_game_starts_with_continuelastsave_and_pauses(user, no_game):
    make_save(user)
    old_version = json.loads((user / "continue_game.json").read_text())["rawGameVersion"]
    state = {}
    cli.cmd_load(load_args(), state)
    cont = json.loads((user / "continue_game.json").read_text())
    assert cont["title"] == "pdx_test_save"
    assert cont["rawGameVersion"] == old_version
    start = next(c[1] for c in no_game if c[0] == "start")
    assert start[-3:] == ["-debug_mode", "-nosounds", "-continuelastsave"]
    assert not any(a.startswith("-play") or a == "-observe" for a in start)
    kinds = [c[0] for c in no_game]
    # The save opens in the lobby with no country: Observe and Start there, then hold the pause.
    # A console observe after that would turn observer mode off again.
    assert kinds.index("bridge") < kinds.index("start") < kinds.index("lobby") < kinds.index("wish")
    assert ("lobby", True) in no_game
    assert not any(c[0] == "console" for c in no_game)
    assert ("wish", "agent_want_pause") in no_game
    assert no_game[-1] == ("gui", ["[OnSetGameSpeed('(int32)5')]"])
    assert len(state["launches"]) == 1
    assert "playset_stack" not in state


def test_load_no_observe_skips_the_console_command(user, no_game):
    make_save(user)
    cli.cmd_load(load_args(observe=False, save="pdx_test_save.eu5"), {})
    assert not any(c[0] == "console" for c in no_game)
    assert ("lobby", False) in no_game


def test_load_play_observes_then_takes_the_country(user, no_game, monkeypatch):
    make_save(user)
    effects = []

    def effect(body, timeout, state):
        effects.append(body)
        return "1337.1.1", ["AGENT_PLAYING"] if "c:SWE" in body else [], []
    monkeypatch.setattr(cli, "run_effect", effect)
    cli.cmd_load(load_args(play="swe"), {})
    kinds = [c[0] for c in no_game]
    assert ("lobby", True) in no_game
    assert ("console", ["tag SWE"]) in no_game
    assert kinds.index("lobby") < kinds.index("console")
    assert any(cli.AUTO_POPUPS_GLOBAL in b for b in effects)


def test_load_play_refuses_no_observe_and_a_missed_tag(user, no_game):
    make_save(user)
    with pytest.raises(cli.GameError, match="drop --no-observe"):
        cli.cmd_load(load_args(play="SWE", observe=False), {})
    assert not any(c[0] == "start" for c in no_game)
    # The fixture's effects print nothing, so the player check fails
    with pytest.raises(cli.GameError, match="did not make SWE the player country"):
        cli.cmd_load(load_args(play="SWE"), {})


def test_start_game_waits_for_a_slow_process(user, no_game, monkeypatch):
    # Steam can start eu5.exe late after a quit: the third check finds it
    checks = iter([None, None, 7])
    monkeypatch.setattr(cli, "game_pid", lambda: next(checks))
    assert cli.start_game(["-x"], 5, {}) == "1337.1.1"
    monkeypatch.setattr(cli, "game_pid", lambda: None)
    monkeypatch.setattr(cli, "GAME_START_WAIT", 0)
    with pytest.raises(cli.GameError, match="did not start"):
        cli.start_game(["-x"], 5, {})


def test_load_with_playset_pushes_then_activates(user, no_game, monkeypatch):
    make_save(user)
    data = read_playsets(user)
    old = cli.active_playset(data)["name"]
    name = other_playset(data)
    old_continue = (user / "continue_game.json").read_bytes()
    state = {}
    cli.cmd_load(load_args(playset=name), state)
    assert cli.active_playset(read_playsets(user))["name"] == name
    assert state["playset_stack"][-1]["playset"] == old
    monkeypatch.setattr(cli, "game_pid", lambda: None)   # the game quit
    cli.cmd_playset_pop(ns(), state)
    assert cli.active_playset(read_playsets(user))["name"] == old
    assert (user / "continue_game.json").read_bytes() == old_continue


def test_load_refusals_change_nothing(user, no_game, monkeypatch):
    make_save(user)
    before = (user / "playsets.json").read_bytes(), (user / "continue_game.json").read_bytes()
    with pytest.raises(cli.GameError, match="--approved"):
        cli.cmd_load(load_args(approved=False), {})
    with pytest.raises(cli.GameError, match="no save"):
        cli.cmd_load(load_args(save="no_such_save", playset=other_playset(read_playsets(user))), {})
    monkeypatch.setattr(cli, "game_pid", lambda: 1234)
    with pytest.raises(cli.GameError, match="already running"):
        cli.cmd_load(load_args(), {})
    assert not any(c[0] == "start" for c in no_game)
    assert ((user / "playsets.json").read_bytes(), (user / "continue_game.json").read_bytes()) == before


def launch_args(**kw):
    base = {"approved": True, "no_lint": True, "reason": None, "observe_flag": True, "running": True,
            "speed": 5, "timeout": 5, "playset": None, "play": None}
    base.update(kw)
    return ns(**base)


def test_launch_with_playset_pushes_and_activates_before_the_start(user, no_game, capsys):
    data = read_playsets(user)
    old = cli.active_playset(data)["name"]
    name = other_playset(data)
    state = {}
    cli.cmd_launch(launch_args(playset=name), state)
    assert cli.active_playset(read_playsets(user))["name"] == name
    assert state["playset_stack"][-1]["playset"] == old
    assert "playset pop" in capsys.readouterr().out
    start = next(c[1] for c in no_game if c[0] == "start")
    assert "-observe" in start and "-continuelastsave" not in start


def test_launch_without_playset_leaves_playsets_alone(user, no_game):
    before = (user / "playsets.json").read_bytes()
    state = {}
    cli.cmd_launch(launch_args(), state)
    assert (user / "playsets.json").read_bytes() == before
    assert "playset_stack" not in state
    assert any(c[0] == "start" for c in no_game)


def test_launch_cooldown_refusal_keeps_the_playset(user, no_game):
    import time
    before = (user / "playsets.json").read_bytes()
    state = {"launches": [time.time()]}
    with pytest.raises(cli.GameError, match="--reason"):
        cli.cmd_launch(launch_args(playset=other_playset(read_playsets(user))), state)
    assert (user / "playsets.json").read_bytes() == before
    assert "playset_stack" not in state
