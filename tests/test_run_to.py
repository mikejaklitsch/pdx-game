import pytest

from pdx_game.cli import GameError, day_number, parse_checkpoint


def test_day_number_has_no_leap_years():
    assert day_number(1340, 3, 1) - day_number(1340, 2, 28) == 1
    assert day_number(1338, 1, 1) - day_number(1337, 1, 1) == 365


def test_parse_checkpoint():
    assert parse_checkpoint("1342-01-01:seed_1342") == ((1342, 1, 1), "seed_1342")
    assert parse_checkpoint("1337.8.1") == ((1337, 8, 1), None)
    with pytest.raises(GameError):
        parse_checkpoint("August 1337")
