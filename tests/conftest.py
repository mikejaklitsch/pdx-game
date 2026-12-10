import pytest

from pdx_game import cli


@pytest.fixture(autouse=True)
def no_live_game(tmp_path, monkeypatch):
    """Point every game path at a temporary folder and hide the game process. Without this, a test that
    reaches the bridge writes into the real mod folder and commands a running game."""
    user = tmp_path / "live_guard" / "user"
    run = user / "run"
    logs = user / "logs"
    for name, path in {"USER_DIR": user, "RUN_DIR": run, "CMD_FILE": run / "agent_cmd.txt",
                       "ACK_FILE": run / "agent_ack.txt", "START_FILE": run / "agent_start.txt",
                       "STOP_FILE": run / "agent_stop.txt", "LOBBY_MARK_FILE": run / "agent_lobby.txt",
                       "LOBBY_ACK_FILE": run / "agent_lobby_ack.txt", "LOG_DIR": logs,
                       "DEBUG_LOG": logs / "debug.log", "ERROR_LOG": logs / "error.log",
                       "SAVE_DIR": user / "save games", "STATE_DIR": tmp_path / "live_guard" / "state",
                       "MANIFEST": tmp_path / "live_guard" / "state" / "test_saves.tsv",
                       "CRASH_DIR": user / "crashes"}.items():
        monkeypatch.setattr(cli, name, path)
    monkeypatch.setattr(cli, "local_playset_mods", lambda: [])
    monkeypatch.setattr(cli, "game_pid", lambda: None)
    # The liveness probe sees no process; a test that needs a live game patches probe
    monkeypatch.setattr(cli, "tasklist_rows", lambda image, verbose=False: [])
    # Probes in tests do not wait between them
    monkeypatch.setattr(cli, "PING_OVERRIDE", {"interval": 0})
    # A liveness report of one test must not carry into the next
    monkeypatch.setattr(cli.Pinger, "reported", None)
