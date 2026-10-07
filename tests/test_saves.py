import argparse

import pytest

from pdx_game import cli


@pytest.fixture
def saves(tmp_path, monkeypatch):
    """A save folder and a manifest in tmp_path; recycle only records its paths."""
    monkeypatch.setattr(cli, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(cli, "MANIFEST", tmp_path / "state" / "test_saves.tsv")
    monkeypatch.setattr(cli, "SAVE_DIR", tmp_path / "save games")
    (tmp_path / "save games").mkdir()
    recycled = []
    monkeypatch.setattr(cli, "recycle", lambda paths: recycled.extend(paths) or [p.unlink() for p in paths])
    return recycled


def make_save(name, size=1000):
    cli.save_path(name).write_bytes(b"x" * size)


def test_record_replaces_a_row_with_the_same_name(saves):
    cli.record_save("a", 5_000_000, "1 April 1337", "save", "first", "delete")
    cli.record_save("b", 1_000_000, "1 May 1337", "run-to", "", "keep")
    cli.record_save("a", 6_000_000, "1 June 1337", "save", "again", "delete")
    rows = cli.read_manifest()
    assert [r["save"] for r in rows] == ["b", "a"]
    assert rows[1]["size_mb"] == "6.0" and rows[1]["purpose"] == "again"


def test_mark_refuses_saves_outside_the_manifest(saves):
    cli.record_save("a", 1, "d", "save", "", "delete")
    with pytest.raises(cli.GameError, match="not in the manifest: other"):
        cli.cmd_saves_mark(argparse.Namespace(saves_cmd="keep", names=["a", "other"], reason=""), {})
    cli.cmd_saves_mark(argparse.Namespace(saves_cmd="keep", names=["a"], reason="seed for I17"), {})
    assert cli.read_manifest()[0]["status"] == "keep"
    assert cli.read_manifest()[0]["reason"] == "seed for I17"


def test_prune_needs_approval_and_touches_only_delete_rows(saves, capsys):
    for name, status in (("t1", "delete"), ("t2", "delete"), ("k", "keep"), ("r", "review")):
        make_save(name)
        cli.record_save(name, 1000, "d", "save", "", status)
    make_save("users_own_game")
    cli.record_save("vanished", 1000, "d", "save", "", "delete")

    cli.cmd_saves_prune(argparse.Namespace(approved=False), {})
    assert saves == [] and "would send 2 save(s)" in capsys.readouterr().out

    cli.cmd_saves_prune(argparse.Namespace(approved=True), {})
    assert sorted(p.name for p in saves) == ["t1.eu5", "t2.eu5"]
    assert sorted(r["save"] for r in cli.read_manifest()) == ["k", "r"]
    assert cli.save_path("users_own_game").is_file()


def test_tabs_in_text_do_not_break_the_manifest(saves):
    cli.record_save("a", 1, "d", "save", "why\tthis\nsave", "delete")
    assert cli.read_manifest()[0]["purpose"] == "why this save"
