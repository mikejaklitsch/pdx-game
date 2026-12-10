from pdx_game import cli


def test_armed_console_text_is_unique_and_ordered():
    a = cli.cmd_armed_text("tick_day 30", "111")
    b = cli.cmd_armed_text("tick_day 30", "222")
    # The same command twice in a row must still change the file.
    assert a != b
    assert "GetGlobalVariable('agent_cack_111').IsSet" in a
    assert "'run agent_start.txt;tick_day 30;run agent_ack.txt'" in a


def test_gui_calls_run_start_first_and_ack_last():
    text = cli.gui_calls_text(["[OpenLateralView('x')]"], "333")
    start = text.index("run agent_start.txt")
    call = text.index("OpenLateralView")
    ack = text.index("run agent_ack.txt")
    assert start < call < ack
    assert cli.oneshot_guard("333") in text


def test_missed_reload_is_rewritten_then_reported(tmp_path, monkeypatch):
    writes = []
    monkeypatch.setattr(cli, "NUDGE_AFTER", 0.01)
    monkeypatch.setattr(cli, "write_bom", lambda path, text: writes.append(text))

    def never(tail, token, timeout, live=None):
        raise cli.Timeout("no marker")
    monkeypatch.setattr(cli, "wait_for", never)
    try:
        cli.wait_for_reload(None, "AGENT_CSTART 1 ", tmp_path, "armed\n", 60)
    except cli.GameError as e:
        assert "did not reload" in str(e)
    else:
        raise AssertionError("expected GameError")
    assert len(writes) == cli.NUDGES - 1
    assert all(w.startswith("armed\n# rewrite ") for w in writes)
    assert len(set(writes)) == len(writes)


def test_reload_seen_needs_no_rewrite(tmp_path, monkeypatch):
    writes = []
    monkeypatch.setattr(cli, "write_bom", lambda path, text: writes.append(text))
    monkeypatch.setattr(cli, "wait_for", lambda tail, token, timeout, live=None: token)
    cli.wait_for_reload(None, "AGENT_CSTART 1 ", tmp_path, "armed\n", 60)
    assert writes == []


def test_a_busy_game_delays_the_reload_without_using_up_the_writes(tmp_path, monkeypatch, capsys):
    # 2026-12-04: a game busy in a long tick missed 3 writes, and the console command failed
    writes = []
    monkeypatch.setattr(cli, "write_bom", lambda path, text: writes.append(text))
    busy = [True] * 5

    def late(tail, token, timeout, live=None):
        if busy:
            busy.pop()
            live.saw_not_responding = True
            raise cli.Timeout("no marker")
        return token
    monkeypatch.setattr(cli, "wait_for", late)
    cli.wait_for_reload(None, "AGENT_CSTART 1 ", tmp_path, "armed\n", 60)
    assert len(writes) == 5
    assert "keeps waiting" in capsys.readouterr().out


def test_a_busy_game_that_never_reloads_ends_at_the_command_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "write_bom", lambda path, text: None)

    def busy(tail, token, timeout, live=None):
        live.saw_not_responding = True
        raise cli.Timeout("no marker")
    monkeypatch.setattr(cli, "wait_for", busy)
    try:
        cli.wait_for_reload(None, "AGENT_CSTART 1 ", tmp_path, "armed\n", 0)
    except cli.Timeout as e:
        assert "busy" in str(e)
    else:
        raise AssertionError("expected Timeout")


def test_lobby_widget_marks_the_reload_before_start():
    text = cli.lobby_start_text()
    mark = text.index("run agent_lobby.txt")
    ready = text.index("[GameLobby.Ready]")
    assert mark < ready
    # The last state has no next, so the chain stops after Ready.
    assert "next = agent_s" + str(len(cli.LOBBY_START_CALLS) + 1) not in text


def test_lobby_closed_ack_has_start_marker_and_guard():
    text = cli.lobby_closed_ack_text("444")
    assert cli.oneshot_guard("444") in text
    assert text.index("run agent_start.txt") < text.index("run agent_lobby_ack.txt")
    # The ack retries, so a frame shared with the start marker does not lose it.
    assert "agent_ack_retry" in text
    # The retry must never run the shared ack file: it would ack the next command early.
    assert "run agent_ack.txt" not in text


def test_lobby_copy_reports_each_screen():
    text = cli.lobby_start_text(cli.LOBBY_OBSERVE_CALLS, observe=True)
    for key in cli.LOBBY_SCREENS:
        assert f"run agent_lobby_screen_{key}.txt" in text
    # The reporters sit in the Start button type, which hides while the game starts
    assert text.index("agent_lobby_screen_select") < text.index(cli.LOBBY_ANCHOR)


def test_observe_presses_the_toggle_only_while_observe_is_off():
    # An observer save opens the lobby with Observe on; a plain ToggleObserve turned it off
    text = cli.lobby_start_text(cli.LOBBY_OBSERVE_CALLS, observe=True)
    assert "[GameLobby.ToggleObserve]" not in cli.LOBBY_OBSERVE_CALLS
    observe = text.index('name = "agent_lobby_observe"')
    assert text.index('visible = "[Not(LobbyView.IsObserver)]"', observe) < text.index("[GameLobby.ToggleObserve]", observe)
    assert text.count("[GameLobby.ToggleObserve]") == vanilla_toggles() + 1
    assert observe < text.index("[StartLobbyGame]", observe)
    # Start in a launch or a --no-observe load never touches Observe
    plain = cli.lobby_start_text()
    assert "agent_lobby_observe" not in plain
    assert plain.count("[GameLobby.ToggleObserve]") == vanilla_toggles()


def vanilla_toggles() -> int:
    return (cli.GAME_DIR / cli.LOBBY_GUI).read_text(encoding="utf-8-sig").count("[GameLobby.ToggleObserve]")


def test_stuck_lobby_fails_at_once_and_names_the_screen():
    check = cli.lobby_stuck_check("7")
    check("AGENT_LOBBY_SCREEN 7 select xxx\n")
    # Reports of an older lobby copy do not count
    check("AGENT_LOBBY_SCREEN 6 select xxx\nAGENT_LOBBY_SCREEN 6 select xxx\nAGENT_LOBBY_SCREEN 7 select xxx\n")
    try:
        check("AGENT_LOBBY_SCREEN 7 select xxx\nAGENT_LOBBY_SCREEN 7 select xxx\n")
    except cli.GameError as e:
        assert "country select screen" in str(e)
    else:
        raise AssertionError("expected GameError")


def test_wait_check_ends_the_wait_before_the_timeout(monkeypatch):
    tail = type("T", (), {"poll": lambda self: "AGENT_LOBBY_SCREEN 7 observer\nAGENT_LOBBY_SCREEN 7 observer\n"})()
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    try:
        cli.wait_for(tail, "AGENT_CACK 1 ", 3600, check=cli.lobby_stuck_check("7"))
    except cli.Timeout:
        raise AssertionError("the check did not end the wait")
    except cli.GameError as e:
        assert "Observe on" in str(e)
    else:
        raise AssertionError("expected GameError")


def test_missed_lobby_reload_is_rewritten_then_reported(tmp_path, monkeypatch):
    writes = []
    monkeypatch.setattr(cli, "write_bom", lambda path, text: writes.append(text))

    def never(tail, token, timeout):
        raise cli.Timeout("no marker")
    monkeypatch.setattr(cli, "wait_for", never)
    try:
        cli.wait_for_lobby_reload(None, "AGENT_LOBBY 1 ", tmp_path / "lobby.gui", "lobby\n")
    except cli.GameError as e:
        assert "did not reload the lobby copy" in str(e)
    else:
        raise AssertionError("expected GameError")
    assert len(writes) == cli.LOBBY_NUDGES - 1
    assert len(set(writes)) == len(writes)


def test_warned_names_split_variables_and_flags():
    log = ("[x][jomini_effect.cpp:1165]: Variable 'healer_location' is used but is never set. Setting it ...\n"
           "[x][jomini_effect.cpp:1160]: Variable 'fe_disabled' is set but is never used. Note that ...\n"
           "[x][jomini_effect.cpp:1165]: Flag 'tanto_monta' is used but is never set. Setting it ...\n"
           "[x][jomini_effect.cpp:1207]:  Possible match: 'healer_location_x'\n")
    variables, flags = cli.warned_names(log)
    assert variables == {"healer_location", "fe_disabled"}
    assert flags == {"tanto_monta"}


def test_touch_text_never_runs_and_sets_and_reads_each_name():
    text = cli.touch_text({"healer_location"}, {"tanto_monta"})
    assert "always = no" in text
    assert "has_variable = healer_location" in text and "set_variable = healer_location" in text
    assert f"var:{cli.FLAG_TOUCH_VAR} = flag:tanto_monta" in text
    assert f"value = flag:tanto_monta" in text
    # The scratch variable is read too, so it raises no warning of its own.
    assert f"has_variable = {cli.FLAG_TOUCH_VAR}" in text
    assert text.count("{") == text.count("}")


def test_names_in_mod_keeps_only_names_the_mod_uses(tmp_path):
    (tmp_path / "common").mkdir()
    (tmp_path / "common" / "a.txt").write_text("set_variable = fe_disabled\n", encoding="utf-8")
    assert cli.names_in_mod({"fe_disabled", "healer_location"}, tmp_path) == {"fe_disabled"}
    assert cli.names_in_mod({"x"}, None) == set()


def test_names_in_generated_copies_do_not_count(tmp_path):
    (tmp_path / "a.txt").write_text("# AUTO-GENERATED by x from vanilla\nset_variable = healer_location\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("set_variable = fe_disabled\n", encoding="utf-8")
    assert cli.names_in_mod({"healer_location", "fe_disabled"}, tmp_path) == {"fe_disabled"}


def test_effect_variable_touch_covers_each_kind():
    body = ("set_local_variable = { name = t_bgt value = 0 }\n"
            "change_local_variable = { name = t_c add = 1 }\n"
            "set_global_variable = g1\n"
            "location:paris = { set_variable = { name = s1 value = 1 } }\n"
            "debug_log = \"[SCOPE.GetLocalVariable('t_bgt').GetValue|0] [GetGlobalVariable('g2').GetValue]\"\n"
            "if = { limit = { var:s2 > 0 global_var:g3 = 1 local_var:t_d = 2 } }\n")
    text = cli.effect_variable_touch(body)
    assert "always = no" in text
    for n in ("t_bgt", "t_c", "t_d"):
        assert f"has_local_variable = {n}" in text and f"set_local_variable = {n}" in text
    for n in ("g1", "g2", "g3"):
        assert f"has_global_variable = {n}" in text and f"set_global_variable = {n}" in text
    for n in ("s1", "s2"):
        assert f"has_variable = {n}" in text and f"set_variable = {n}" in text
    # A local variable is not also touched as a scope variable.
    assert "has_variable = t_bgt" not in text
    assert text.count("{") == text.count("}")


def test_effect_without_variables_adds_nothing():
    assert cli.effect_variable_touch('debug_log = "x"') == ""


def test_parse_ack_strips_padding_cut_by_a_nul_byte():
    tok = "AGENT_ACK 1 "
    a = cli.parse_ack("x: AGENT_ACK 1 8 May, 1337 xxxxx\x00", tok)
    b = cli.parse_ack("x: AGENT_ACK 1 8 May, 1337 xx\x00\n", tok)
    assert a == b == "8 May, 1337"
