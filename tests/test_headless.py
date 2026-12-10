"""Headless runs. No test starts eu5.exe: the process start and the pid check are patched."""
import argparse
import json
from types import SimpleNamespace

import pytest

from pdx_game import cli


def test_mod_paths_take_the_playsets_form_with_slashes_and_a_trailing_slash():
    assert cli.headless_mod_path("/mnt/c/Users/me/mod/MEIOU and Taxes") == "C:/Users/me/mod/MEIOU and Taxes/"
    assert cli.headless_mod_path("C:\\Users\\me\\mod\\MnT\\") == "C:/Users/me/mod/MnT/"
    assert cli.headless_mod_path("D:/git/MnT-EU5") == "D:/git/MnT-EU5/"


def test_a_folder_off_the_windows_drives_is_refused():
    with pytest.raises(cli.GameError, match="not on a Windows drive"):
        cli.headless_mod_path("/home/me/MnT")


def test_the_user_folder_argument_is_a_windows_path_with_backslashes():
    assert cli.win_dir(cli.Path("/mnt/d/Program Files (x86)/eu5/binaries")) == "D:\\Program Files (x86)\\eu5\\binaries"


def test_arguments_carry_the_headless_flags_dates_user_folder_and_extras():
    argv = cli.headless_args("C:\\runs\\r1", 24, 7, ["1337-06-01", "1338"], ["-profile_ticktasks"])
    assert argv[:4] == ["-nographics", "-nosounds", "-nopopup", "-force_text_save"]
    assert "-skip_checksum" not in argv
    assert "-seed=7" in argv and "-timed_handsoff=24" in argv
    assert "-handsoff_save_at_dates=1337.06.01|1338" in argv
    assert argv[-2:] == ["-userdir=C:\\runs\\r1", "-profile_ticktasks"]
    assert not any(a.startswith("-debug_mode") for a in argv)


def test_no_save_dates_means_no_save_argument():
    assert not any("handsoff_save_at_dates" in a for a in cli.headless_args("C:\\r", 2, 1, [], []))


def test_config_files_hold_the_settings_one_active_playset_the_mods_and_the_dlc(tmp_path):
    userdir = tmp_path / "run1"
    cli.write_headless_config(userdir, ["C:/a/", "D:/b/"], ["d000_shared", "d009_across_the_pillars"],
                              cli.HEADLESS_RULES)
    raw = (userdir / "playsets.json").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    playsets = json.loads(raw)["playsets"]
    assert len(playsets) == 1 and playsets[0]["isActive"]
    assert [m["path"] for m in playsets[0]["orderedListMods"]] == ["C:/a/", "D:/b/"]
    assert all(m["isEnabled"] for m in playsets[0]["orderedListMods"])
    assert [d["paradoxAppId"] for d in playsets[0]["DLC"]] == ["d000_shared", "d009_across_the_pillars"]
    settings = json.loads((userdir / "pdx_settings.json").read_text())
    assert settings["Game"]["autosave"] == "never" and settings["Game"]["save_when_exiting"] is False
    assert settings["Graphics"]["maximize_tick_speed"] is True
    presets = (userdir / "player" / "game_rules" / "presets.txt").read_bytes()
    assert presets.startswith(b"\xef\xbb\xbfgame_rules_preset={")
    assert b'name="LastAppliedRules"' in presets and b"setting={ country_change_allowed }" in presets


def test_rules_default_to_country_change_allowed_and_take_overrides():
    assert cli.headless_rules([]) == {"country_change": "country_change_allowed"}
    rules = cli.headless_rules(["ai_aggression=ai_high_aggression", "country_change = country_change_prohibited"])
    assert rules == {"country_change": "country_change_prohibited", "ai_aggression": "ai_high_aggression"}
    assert "setting={ country_change_prohibited ai_high_aggression }" in cli.headless_rules_preset(rules)
    for bad in ["country_change_allowed", "=x", "country_change="]:
        with pytest.raises(cli.GameError, match="RULE=SETTING"):
            cli.headless_rules([bad])


def test_the_user_game_never_resolves_to_a_headless_game(monkeypatch):
    rows = [["eu5.exe", "500", "Console"], ["eu5.exe", "600", "Console"]]
    monkeypatch.setattr(cli, "tasklist_rows", lambda image, verbose=False: rows)
    cli.write_run({"name": "r1", "userdir": "/x", "months": 2, "seed": 1, "pid": 500, "started": 0})
    assert [r[1] for r in cli.game_rows()] == ["600"]
    # An ended run gives its pid back
    cli.write_run({"name": "r1", "userdir": "/x", "months": 2, "seed": 1, "pid": 500, "started": 0, "ended": 1})
    assert [r[1] for r in cli.game_rows()] == ["500", "600"]


def test_list_runs_in_the_caller_and_starts_no_job(monkeypatch, capsys):
    monkeypatch.setattr(cli, "run_as_job", lambda args, argv: pytest.fail("list must not start a job"))
    assert cli.main(["headless", "list"]) == 0
    assert "no headless runs" in capsys.readouterr().out


def test_start_is_a_job_that_a_running_game_job_does_not_block(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(cli.subprocess, "Popen",
                        lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(pid=cli.os.getpid()))
    cli.jobs_dir().mkdir(parents=True)
    cli.write_job({"id": "20260101-000000-run-to", "command": "run-to +1y", "pid": cli.os.getpid(), "started": 0})
    assert cli.main(["headless", "start", "--months", "2"]) == 0
    assert calls and calls[0][-4:] == ["headless", "start", "--months", "2"]
    # A running headless job does not block a game command either
    cli.write_job({"id": "20260101-000000-run-to", "command": "run-to +1y", "pid": 1, "started": 0, "exit": 0})
    assert cli.running_game_job() is None
    assert "Start no other game command" not in capsys.readouterr().out


def test_start_writes_the_run_follows_new_year_lines_and_reports_at_exit(tmp_path, monkeypatch, capsys):
    mod = tmp_path / "mod"
    (mod / ".metadata").mkdir(parents=True)
    (mod / ".metadata" / "metadata.json").write_text("{}")
    monkeypatch.setattr(cli, "headless_mod_path", lambda spec: str(mod) + "/")
    monkeypatch.setattr(cli, "win_dir", lambda folder: "C:\\runs\\" + folder.name)
    monkeypatch.setattr(cli, "HEADLESS_POLL", 0)
    started = []
    monkeypatch.setattr(cli, "start_headless_process", lambda argv: started.append(argv) or 4242)
    userdir = tmp_path / "root" / "t1"
    alive = iter([True, False])

    def pid_alive(pid):
        logs = userdir / "logs"
        logs.mkdir(exist_ok=True)
        (logs / "game.log").write_text("[10:00:00][game.cpp:1]: NEW YEAR: 1338\n")
        (logs / "debug.log").write_text("[10:00:00][x.cpp:1]: Mod MEIOU and Taxes successfully matched\n")
        return next(alive, False)
    monkeypatch.setattr(cli, "win_pid_alive", pid_alive)
    args = argparse.Namespace(root=str(tmp_path / "root"), name="t1", seed=5, months=14, save_at=["1338"],
                              mod=None, dlc=None, extra=None, rule=None)
    cli.cmd_headless_start(args, {})
    assert started[0][-1] == "-userdir=C:\\runs\\t1"
    assert (userdir / "playsets.json").is_file()
    assert (userdir / "player" / "game_rules" / "presets.txt").is_file()
    run = cli.find_run("t1")
    assert run["pid"] == 4242 and "ended" in run
    assert run["rules"] == {"country_change": "country_change_allowed"}
    out = capsys.readouterr().out
    assert out.count("NEW YEAR: 1338") == 2   # once as progress, once in the report
    assert "successfully matched" in out and "0 with jomini_scriptvalue.cpp:1965" in out
    with pytest.raises(cli.GameError, match="already exists"):
        cli.cmd_headless_start(args, {})


def test_clean_lists_without_approval_and_refuses_a_running_run(monkeypatch, capsys):
    cli.write_run({"name": "done", "userdir": "/nowhere/done", "months": 2, "seed": 1, "pid": 1, "started": 0,
                   "ended": 1})
    cli.write_run({"name": "busy", "userdir": "/nowhere/busy", "months": 2, "seed": 1, "pid": 2, "started": 0})
    monkeypatch.setattr(cli, "win_pid_alive", lambda pid: True)
    cli.cmd_headless_clean(argparse.Namespace(names=[], ended=True, approved=False), {})
    out = capsys.readouterr().out
    assert "done" in out and "busy" not in out and "--approved" in out
    assert (cli.headless_registry() / "done.json").exists()
    with pytest.raises(cli.GameError, match="has not ended"):
        cli.cmd_headless_clean(argparse.Namespace(names=["busy"], ended=False, approved=True), {})
    # A folder that is already gone needs no recycle; only the record goes
    cli.cmd_headless_clean(argparse.Namespace(names=["done"], ended=False, approved=True), {})
    assert not (cli.headless_registry() / "done.json").exists()
