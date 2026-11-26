import pytest

from pdx_game import cli

EVENTS = '''types EventWindows {
	type AgeEventWindow = window {
		name = "age_event_window_type"
	}
}

template some_template {
	name = "not_a_root_popup"
}

window = {
	name = "event_window"
	visible = "[ShouldShowMessages]"   # a } in a comment
	vbox = {
		text = "a { brace in a string"
		name = "inner_window"
	}
}

AgeEventWindow = {
	name = "age_event_window"
}
'''

MESSAGES = '''window = {
	using = message_template
	name = "basic_message_popup"
}

window = {
	using = message_template
	name = "peace_message_popup"
}
'''


def total_depth(text):
    return sum(cli.brace_delta(line) for line in text.splitlines())


def test_hooks_only_root_windows_after_their_name():
    text, hooked = cli.popup_copy_text(EVENTS)
    assert hooked == ["event_window", "age_event_window"]
    assert text.startswith(cli.POPUP_MARK)
    assert total_depth(text) == 0
    root = text.index('name = "event_window"')
    assert text.index("agent_auto_answer", root) < text.index("vbox", root)
    assert text.count('name = "agent_auto_answer"') == 2


def test_events_pick_the_default_option_once():
    text, _ = cli.popup_copy_text(EVENTS)
    assert "[EventWindow.SelectDefaultOption]" in text
    assert "Not(EventWindow.IsOptionClicked)" in text
    assert f"GetGlobalVariable('{cli.AUTO_POPUPS_GLOBAL}').IsSet" in text


def test_messages_accept_but_decline_peace():
    text, hooked = cli.popup_copy_text(MESSAGES)
    assert hooked == ["basic_message_popup", "peace_message_popup"]
    basic, peace = text.split('name = "peace_message_popup"')
    assert "[MessagePopup.OnAccept]" in basic and "OnDecline" not in basic
    assert "[MessagePopup.OnDecline]" in peace


@pytest.fixture
def mod(tmp_path, monkeypatch):
    game = tmp_path / "game"
    for rel, body in zip(cli.POPUP_GUIS, (EVENTS, MESSAGES)):
        (game / rel).parent.mkdir(parents=True, exist_ok=True)
        (game / rel).write_text("﻿" + body, encoding="utf-8")
    monkeypatch.setattr(cli, "GAME_DIR", game)
    target = tmp_path / "Mod"
    target.mkdir()
    return target


def test_copies_are_written_once_and_removed(mod):
    assert cli.ensure_popup_copies(mod) == list(cli.POPUP_GUIS)
    assert cli.ensure_popup_copies(mod) == []
    assert all(cli.is_popup_copy(mod / rel) for rel in cli.POPUP_GUIS)
    removed = cli.remove_bridge_files(mod)
    assert set(cli.POPUP_GUIS) <= set(removed)
    assert not any((mod / rel).exists() for rel in cli.POPUP_GUIS)


def test_a_window_file_the_mod_owns_is_left_alone(mod, capsys):
    own = mod / cli.POPUP_GUIS[0]
    own.parent.mkdir(parents=True)
    own.write_text("﻿window = { name = \"event_window\" }\n", encoding="utf-8")
    assert cli.ensure_popup_copies(mod) == [cli.POPUP_GUIS[1]]
    assert "has its own" in capsys.readouterr().err
    cli.remove_bridge_files(mod)
    assert own.exists()
