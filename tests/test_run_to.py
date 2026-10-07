import pytest

from pdx_game.cli import GameError, add_span, day_number, parse_checkpoint, resolve_checkpoints


def test_day_number_has_no_leap_years():
    assert day_number(1340, 3, 1) - day_number(1340, 2, 28) == 1
    assert day_number(1338, 1, 1) - day_number(1337, 1, 1) == 365


def test_parse_checkpoint():
    assert parse_checkpoint("1342-01-01:seed_1342") == ((1342, 1, 1), "seed_1342")
    assert parse_checkpoint("1337.8.1") == ((1337, 8, 1), None)
    with pytest.raises(GameError):
        parse_checkpoint("August 1337")


def test_add_span():
    assert add_span((1337, 4, 1), 30, "d") == (1337, 5, 1)
    assert add_span((1337, 12, 31), 1, "d") == (1338, 1, 1)
    assert add_span((1337, 1, 31), 1, "m") == (1337, 2, 28)
    assert add_span((1337, 11, 15), 3, "m") == (1338, 2, 15)
    assert add_span((1337, 4, 1), 2, "y") == (1339, 4, 1)
    for n in (1, 59, 365, 1000):
        assert day_number(*add_span((1337, 4, 1), n, "d")) - day_number(1337, 4, 1) == n


def test_resolve_checkpoints_chains_spans():
    start = (1337, 4, 1)
    assert resolve_checkpoints(["+1y:a", "+1y:b"], start) == [((1338, 4, 1), "a"), ((1339, 4, 1), "b")]
    assert resolve_checkpoints(["1340-01-01", "+6m:x"], start) == [((1340, 1, 1), None), ((1340, 7, 1), "x")]
    assert resolve_checkpoints(["+10d"], start) == [((1337, 4, 11), None)]
    with pytest.raises(GameError):
        resolve_checkpoints(["+3w"], start)


def test_arm_sets_every_flag_in_one_effect_before_the_unpause(monkeypatch):
    from pdx_game import cli
    bodies = []
    monkeypatch.setattr(cli, "run_effect", lambda body, timeout, state: bodies.append(body) or ("d", [], []))
    monkeypatch.setattr(cli, "set_pause_wish", lambda *a: pytest.fail("a separate wish effect disarms the timer"))
    cli.arm_run_to(90, {})
    cli.arm_run_to(5, {})
    assert len(bodies) == 2
    long, short = bodies
    for body in bodies:
        assert body.index("agent_pause_armed") < body.index("set_global_variable = agent_want_unpause")
    assert "agent_pause_timer value = yes days = 90" in long
    assert "agent_pause_timer value = yes days = 5" in short
    assert "agent_slow" not in long + short
