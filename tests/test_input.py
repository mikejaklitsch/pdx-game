"""Borrowed input and screenshots (cli.send_input, cli.screenshot)."""
from pdx_game import cli


def test_scripts_start_with_param():
    # PowerShell accepts param() only as the first statement.
    assert cli.SHOT_PS1.startswith("param(")
    assert cli.INPUT_PS1.startswith("param(")


def test_input_script_gives_cursor_and_focus_back():
    assert "finally" in cli.INPUT_PS1
    assert "SetCursorPos($cur.X, $cur.Y)" in cli.INPUT_PS1
    assert "SwitchToThisWindow($fg, $true)" in cli.INPUT_PS1


def test_ctrl_click_arguments(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(cli, "WIN_TEMP", tmp_path)
    monkeypatch.setattr(cli, "run_ps1", lambda name, text, args, what: calls.append((name, args)) or "")
    monkeypatch.setattr(cli, "to_win", lambda p: str(p))
    cli.click(50, 698, right=False, ctrl=True, wait=0.25)
    name, args = calls[0]
    assert name == "input.ps1"
    opts = dict(zip(args[::2], args[1::2]))
    assert opts["-Mode"] == "left" and opts["-Ctrl"] == "1" and opts["-Shift"] == "0"
    assert opts["-X"] == "50" and opts["-Y"] == "698" and opts["-Hold"] == "250"
    assert opts["-Keep"] == "0" and "-Shot" not in opts


def test_hover_takes_a_shot_unless_keep(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(cli, "WIN_TEMP", tmp_path)
    monkeypatch.setattr(cli, "to_win", lambda p: str(p))

    def fake(name, text, args, what):
        calls.append(args)
        opts = dict(zip(args[::2], args[1::2]))
        if "-Shot" in opts:
            (tmp_path / opts["-Shot"].split("/")[-1]).write_bytes(b"png")
        return ""

    monkeypatch.setattr(cli, "run_ps1", fake)
    out = cli.hover(10, 20, 1.0)
    assert out is not None and out.exists()
    assert cli.hover(10, 20, 1.0, shot=False, keep=True) is None
    assert dict(zip(calls[1][::2], calls[1][1::2]))["-Keep"] == "1"
