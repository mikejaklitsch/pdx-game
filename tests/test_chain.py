import argparse

import pytest

from pdx_game import cli


def steps(nodes):
    """The chain nodes in a short form: steps as text, Every blocks as tuples."""
    out = []
    for n in nodes:
        if isinstance(n, cli.Every):
            out.append(("every", n.amount, n.unit, n.until, steps(n.body)))
        else:
            out.append(" ".join(n))
    return out


@pytest.fixture
def effect_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "f.txt").write_text("debug_log = x\n")
    return "f.txt"


def test_steps_split_at_semicolons_and_line_ends(effect_file):
    nodes = cli.parse_chain("run-to 1337-04-16; effect f.txt\nrun-to +14d:half ;effect f.txt")
    assert steps(nodes) == ["run-to 1337-04-16", "effect f.txt", "run-to +14d:half", "effect f.txt"]


def test_quoted_effect_text_keeps_its_braces_and_semicolons(effect_file):
    nodes = cli.parse_chain("effect 'c:FRA = { debug_log = \"a;b\" }'; date")
    assert nodes == [["effect", 'c:FRA = { debug_log = "a;b" }'], ["date"]]


def test_comment_lines_and_blank_steps_are_skipped(effect_file):
    assert steps(cli.parse_chain("# setup\n\neffect f.txt;;\n  # done\n")) == ["effect f.txt"]


def test_every_block(effect_file):
    nodes = cli.parse_chain("effect f.txt; every +14d until 1337-06-01 { effect f.txt; save x }")
    assert steps(nodes) == ["effect f.txt", ("every", 14, "d", (1337, 6, 1), ["effect f.txt", "save x"])]


@pytest.mark.parametrize("text, message", [
    ("run-to 1337-04-16; efect f.txt", "no command 'efect'"),
    ("run-to 1337-04-16; effect missing.txt", "no effect file 'missing.txt'"),
    ("effect -", "cannot read stdin"),
    ("run-to 1337-04-16; wait", "wait cannot be a chain step"),
    ("run x", "run cannot be a chain step"),
    ("date --decode", "does not take --decode"),
    ("every 14d until 1337-06-01 { date", "without its }"),
    ("date }", "without its {"),
    ("repeat { date }", "needs the form every SPAN until DATE"),
    ("every 0d until 1337-06-01 { date }", "span of every"),
    ("every +1m until 1337-06-01 { }", "no steps"),
    ("every +1d until 1337-06-01 --sped 4 { date }", "does not take --sped"),
    ("every +1d until 1337-06-01 1337-07-01 { date }", "only run-to flags"),
    ("effect 'open", "open quote"),
    ("", "no steps"),
])
def test_a_bad_chain_fails_before_any_step_runs(effect_file, text, message):
    with pytest.raises(cli.GameError, match=message):
        cli.parse_chain(text)


def test_date_in_text():
    assert cli.date_in_text("ok, game date 3 April, 1337\n  line 1: 1400-01-01") == "1337-04-03"
    assert cli.date_in_text("1337-04-16: paused at 1337-04-17") == "1337-04-17"
    # run-to prints its start date first; the step file takes the date where it paused
    assert cli.date_in_text("speed set to 5 at 30 August, 1345\n1345-08-31: paused at 1345-09-01") == "1345-09-01"
    assert cli.date_in_text("1 May, 1337\n") == "1337-05-01"
    assert cli.date_in_text("bridge files written") == ""


@pytest.fixture
def fake_steps(monkeypatch, tmp_path, effect_file):
    """run_command answers from a script: each call returns (exit code, output) for its step."""
    ran = []
    answers = {}
    held = []

    def run_command(args):
        held.append(cli.lock_holder() is not None)
        words = [args.cmd] + [str(v) for v in vars(args).get("checkpoints", [])]
        key = " ".join(words)
        ran.append(key)
        code, text = answers.get(key, answers.get(args.cmd, (0, "ok, game date 3 April, 1337\n")))
        if code:
            print(text, file=cli.sys.stderr)
        else:
            print(text, end="")
        return code
    monkeypatch.setattr(cli, "run_command", run_command)
    return ran, answers, held


def chain_args(text, out):
    return argparse.Namespace(steps=[text], file=None, out=str(out))


def test_a_chain_runs_each_step_in_order_under_one_lock_and_saves_each_output(fake_steps, tmp_path, capsys):
    ran, answers, held = fake_steps
    answers["run-to 1337-04-16"] = (0, "1337-04-16: paused at 1337-04-17\n")
    out = tmp_path / "steps"
    assert cli.cmd_run(chain_args("run-to 1337-04-16; effect f.txt", out), {}) == 0
    assert ran == ["run-to 1337-04-16", "effect"]
    assert held == [True, True]
    assert sorted(p.name for p in out.iterdir()) == ["01-run-to-1337-04-17.txt", "02-effect-1337-04-03.txt"]
    printed = capsys.readouterr().out
    assert "== step 1: run-to 1337-04-16" in printed and "chain done: 2 steps" in printed


def test_a_failed_step_stops_the_chain_and_names_the_step(fake_steps, tmp_path, capsys):
    ran, answers, _ = fake_steps
    answers["run-to 1337-04-30"] = (1, "error: the game is not responding")
    code = cli.cmd_run(chain_args("run-to 1337-04-16; run-to 1337-04-30; effect f.txt", tmp_path / "o"), {})
    assert code == 1
    assert ran == ["run-to 1337-04-16", "run-to 1337-04-30"]
    err = capsys.readouterr().err
    assert "stopped at step 2, `run-to 1337-04-30`: error: the game is not responding" in err
    assert "later steps did not run" in err


def test_every_runs_to_each_date_then_its_steps(fake_steps, tmp_path, monkeypatch):
    ran, _, _ = fake_steps
    monkeypatch.setattr(cli, "script_date", lambda state, timeout=60: (1337, 4, 3))
    monkeypatch.setattr(cli, "locked_step", lambda fn: fn({}))
    cli.cmd_run(chain_args("every +14d until 1337-05-01 { effect f.txt }", tmp_path / "o"), {})
    # The dates count from the start date in steps of 14 days, not from where each pause landed
    assert ran == ["run-to 1337-04-17", "effect", "run-to 1337-05-01", "effect"]


def test_every_skips_a_date_that_a_late_pause_already_passed(fake_steps, tmp_path, monkeypatch, capsys):
    # At speed 5 a one-day run-to pauses one day late (2026-12-02: run-to 1345-08-31 paused at 1345-09-01)
    ran, answers, _ = fake_steps
    monkeypatch.setattr(cli, "script_date", lambda state, timeout=60: (1345, 8, 30))
    monkeypatch.setattr(cli, "locked_step", lambda fn: fn({}))
    answers["run-to 1345-08-31"] = (0, "1345-08-31: paused at 1345-09-01\n")
    answers["run-to 1345-09-02"] = (0, "1345-09-02: paused at 1345-09-03\n")
    answers["run-to 1345-09-04"] = (0, "1345-09-04: paused at 1345-09-04\n")
    dates = iter(["1 September, 1345", "3 September, 1345", "4 September, 1345"])
    monkeypatch.setattr(cli, "run_command", _with_effect_dates(cli.run_command, ran, dates))
    cli.cmd_run(chain_args("every +1d until 1345-09-04 { effect f.txt }", tmp_path / "o"), {})
    # No run-to to a date the game already passed, so no sample twice
    assert ran == ["run-to 1345-08-31", "effect", "run-to 1345-09-02", "effect", "run-to 1345-09-04", "effect"]
    out = capsys.readouterr().out
    assert "every: skipped 1345-09-01; the game is already at 1345-09-01" in out
    assert "every: skipped 1345-09-03; the game is already at 1345-09-03" in out


def _with_effect_dates(inner, ran, dates):
    """run_command of fake_steps, but each effect step reports the next game date of dates."""
    def run_command(args):
        if args.cmd != "effect":
            return inner(args)
        ran.append("effect")
        print(f"ok, game date {next(dates)}")
        return 0
    return run_command


def test_every_passes_its_run_to_flags_to_each_run_to(fake_steps, tmp_path, monkeypatch):
    ran, _, _ = fake_steps
    seen = []
    inner = cli.run_command

    def run_command(args):
        if args.cmd == "run-to":
            seen.append(args.speed)
        return inner(args)
    monkeypatch.setattr(cli, "run_command", run_command)
    monkeypatch.setattr(cli, "script_date", lambda state, timeout=60: (1337, 4, 3))
    monkeypatch.setattr(cli, "locked_step", lambda fn: fn({}))
    nodes = cli.parse_chain("every +1d until 1337-04-05 --speed 4 { date }")
    assert nodes[0].run_to_options == ["--speed", "4"]
    cli.cmd_run(chain_args("every +1d until 1337-04-05 --speed 4 { date }", tmp_path / "o"), {})
    assert ran == ["run-to 1337-04-04", "date", "run-to 1337-04-05", "date"]
    assert seen == [4, 4]


def test_every_counts_months_from_the_start_date(fake_steps, tmp_path, monkeypatch):
    # From the 31st, each month date keeps the 31st where the month has one, so the dates do not drift
    ran, answers, _ = fake_steps
    answers["date"] = (0, "")   # no date in the output, so every reads the game date
    monkeypatch.setattr(cli, "script_date", lambda state, timeout=60: (1337, 1, 31))
    monkeypatch.setattr(cli, "locked_step", lambda fn: fn({}))
    cli.cmd_run(chain_args("every +1m until 1337-04-30 { date }", tmp_path / "o"), {})
    assert [r for r in ran if r != "date"] == ["run-to 1337-02-28", "run-to 1337-03-31", "run-to 1337-04-30"]


def test_a_chain_from_a_file(fake_steps, tmp_path):
    ran, _, _ = fake_steps
    f = tmp_path / "steps.txt"
    f.write_text("# test\nrun-to 1337-04-16\neffect f.txt\n")
    cli.cmd_run(argparse.Namespace(steps=[], file=str(f), out=str(tmp_path / "o")), {})
    assert ran == ["run-to 1337-04-16", "effect"]


def test_a_chain_step_takes_the_lock_again_without_a_wait(effect_file, monkeypatch, tmp_path):
    # The real run_command of a locked command inside the chain's lock must not deadlock
    monkeypatch.setattr(cli, "cmd_date", lambda args, state: print("1 May, 1337"))
    out = tmp_path / "o"
    assert cli.cmd_run(chain_args("date; date", out), {}) == 0
    assert len(list(out.iterdir())) == 2


def test_run_to_rejects_a_word_that_is_not_a_date_before_it_reads_the_game(monkeypatch):
    touched = []
    monkeypatch.setattr(cli, "locked_step", lambda fn: touched.append(fn))
    with pytest.raises(cli.GameError, match="(?s)'effect' is not one.*one chain"):
        cli.cmd_run_to(argparse.Namespace(checkpoints=["1337-05-01", "effect", "f.txt"], speed=None, poll=0,
                                          timeout=60), {})
    assert touched == []


def test_a_chain_split_by_the_shell_says_to_quote_it(effect_file, tmp_path):
    with pytest.raises(cli.GameError, match="one quoted argument"):
        cli.cmd_run(argparse.Namespace(steps=["run-to", "1337-04-16"], file=None, out=str(tmp_path)), {})


def test_a_load_step_checks_the_game_when_it_runs(effect_file, monkeypatch, tmp_path, capsys):
    running = [4242]
    monkeypatch.setattr(cli, "game_pid", lambda: running[0])
    monkeypatch.setattr(cli, "cmd_quit", lambda args, state: running.__setitem__(0, None))
    # The step after the check: reaching it proves that the check passed
    monkeypatch.setattr(cli, "warn_save_folder", lambda: (_ for _ in ()).throw(cli.GameError("load went on")))
    assert cli.cmd_run(chain_args("quit --approved; load x --approved", tmp_path / "a"), {}) == 1
    assert "step 2, `load x --approved`: error: load went on" in capsys.readouterr().err
    running[0] = 4242
    assert cli.cmd_run(chain_args("load x --approved", tmp_path / "b"), {}) == 1
    err = capsys.readouterr().err
    assert ("step 1, `load x --approved`: error: the game is already running (pid 4242), and load needs a "
            'stopped game. Quit it first, in one chain: pdx-game run "quit --approved; load x --approved"') in err
