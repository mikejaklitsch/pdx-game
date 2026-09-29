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

    def never(tail, token, timeout):
        raise cli.Timeout("no marker")
    monkeypatch.setattr(cli, "wait_for", never)
    try:
        cli.wait_for_reload(None, "AGENT_CSTART 1 ", tmp_path, "armed\n")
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
    monkeypatch.setattr(cli, "wait_for", lambda tail, token, timeout: token)
    cli.wait_for_reload(None, "AGENT_CSTART 1 ", tmp_path, "armed\n")
    assert writes == []
