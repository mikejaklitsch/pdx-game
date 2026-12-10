"""pdx-game: drive a running EU5 game from WSL.

The game has no remote-control API. This tool uses two file channels that the
engine already watches:

- A bridge GUI file, injected into the live folder of a mod in the active
  playset. Its widgets run console commands when the file hot-reloads, poll a
  run file every 2 seconds, and press pause when a global variable asks for it.
  The scripted-widget registry is read only at game start, so a new bridge
  needs one restart. After that, a deleted bridge comes back on re-inject.
- run/agent_cmd.txt in the user dir. The `run` console command executes it as
  an effect file. Each command gets an ID guard so a second poll does not run
  it again.

Results come back through debug.log. The game writes debug.log in batches, so
every ack line carries padding to force a flush.
"""
import argparse
import csv
import fcntl
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field, replace
from pathlib import Path

from pdx_game import battlecmd, markup, savecmd

STATE_DIR = Path.home() / ".local" / "state" / "pdx-game"
PATHS_CACHE = STATE_DIR / "paths.json"
GAME_FOLDER = "Europa Universalis V"


def win_to_wsl(p: str) -> Path:
    p = p.replace("\\", "/")
    m = re.match(r"^([A-Za-z]):/(.*)$", p)
    return Path(f"/mnt/{m.group(1).lower()}/{m.group(2)}") if m else Path(p)


def detect_paths() -> dict:
    """Ask Windows for the Documents folder, TEMP and the Steam path, then find
    the Steam library that holds the game. PowerShell costs about 0.5 s, so the
    result goes into PATHS_CACHE. Delete that file to detect again."""
    try:
        return json.loads(PATHS_CACHE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command",
         "[Environment]::GetFolderPath('MyDocuments'); $env:TEMP; "
         "(Get-ItemProperty -Path 'HKCU:\\Software\\Valve\\Steam' -ErrorAction SilentlyContinue).SteamPath"],
        capture_output=True, text=True, cwd="/mnt/c").stdout.splitlines()
    out = [ln.strip() for ln in out] + ["", "", ""]
    docs, temp, steam = out[:3]
    paths = {
        "user_dir": str(win_to_wsl(docs) / "Paradox Interactive" / GAME_FOLDER) if docs else "",
        "win_temp": str(win_to_wsl(temp) / "pdx-game") if temp else "",
        "game_root": "",
    }
    libraries = []
    if steam:
        vdf = win_to_wsl(steam) / "steamapps" / "libraryfolders.vdf"
        try:
            libraries = [m.replace("\\\\", "\\") for m in
                         re.findall(r'"path"\s+"([^"]+)"', vdf.read_text(errors="replace"))]
        except FileNotFoundError:
            pass
        libraries.append(steam)
    for lib in libraries:
        root = win_to_wsl(lib) / "steamapps" / "common" / GAME_FOLDER
        if (root / "binaries" / "eu5.exe").exists():
            paths["game_root"] = str(root)
            break
    if all(paths.values()):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        PATHS_CACHE.write_text(json.dumps(paths, indent=2))
    return paths


def _path_setting(env: str, key: str, suffix: str = "") -> Path:
    if os.environ.get(env):
        return Path(os.environ[env])
    value = detect_paths().get(key)
    if not value:
        sys.exit(f"pdx-game: cannot detect {key}; set {env}")
    return Path(value) / suffix if suffix else Path(value)


# Each path comes from its environment variable, else from detection.
USER_DIR = _path_setting("PDX_USER_DIR", "user_dir")
GAME_DIR = _path_setting("PDX_GAME_DIR", "game_root", "game")
GAME_BIN = _path_setting("PDX_GAME_BIN", "game_root", "binaries")
WIN_TEMP = _path_setting("PDX_GAME_WIN_TEMP", "win_temp")

LAUNCH_ARGS = ["-debug_mode", "-nosounds"]
# Without -play the game stops at the main menu, where the bridge does not exist.
# With it the game stops at the in-game lobby, where the bridge runs.
LOBBY_ARGS = ["-play=FRA"]
LAUNCH_COOLDOWN = 600
# Seconds that start_game waits for the eu5.exe process to appear
GAME_START_WAIT = 180
PADDING = "x" * 4096

RUN_DIR = USER_DIR / "run"
CMD_FILE = RUN_DIR / "agent_cmd.txt"
ACK_FILE = RUN_DIR / "agent_ack.txt"
START_FILE = RUN_DIR / "agent_start.txt"
# run-to writes its stop marker here; agent_stop_marker runs it once after the run-to pause
STOP_FILE = RUN_DIR / "agent_stop.txt"
# The injected lobby widget runs this file first, so its log line proves that the
# game reloaded the lobby copy.
LOBBY_MARK_FILE = RUN_DIR / "agent_lobby.txt"
# The lobby-closed ack retries, so it has its own ack file. A retry that fires after its ack
# then runs a no-op; through the shared ack file it would ack the next command before it ran.
LOBBY_ACK_FILE = RUN_DIR / "agent_lobby_ack.txt"
LOG_DIR = USER_DIR / "logs"
DEBUG_LOG = LOG_DIR / "debug.log"
ERROR_LOG = LOG_DIR / "error.log"
SAVE_DIR = USER_DIR / "save games"

# pdx_utilities holds the bridge file paths, so pdx-deploy can protect the same files.
# LOBBY_GUI is a temporary copy of the vanilla lobby file. It exists only during a launch.
from pdx_utilities.constants import (BRIDGE_GUI, BRIDGE_CMD_GUI as CMD_GUI,
                                     BRIDGE_REGISTRY as REGISTRY, BRIDGE_LOBBY_GUI as LOBBY_GUI,
                                     BRIDGE_POPUP_GUIS as POPUP_GUIS)
LOBBY_ANCHOR = "\t\t# start - MP when game already started and SP\n"

# Lines 1-3 of a wrapped command are the guard; the caller's line 1 is file line 4.
WRAP_HEADER_LINES = 3

ALWAYS_VISIBLE = "[Not(IsGameSpeedEqualOrGreaterThan('(int32)99'))]"

# The game can miss a hot reload of the one-shot file. The start marker proves
# that a reload happened; without it after NUDGE_AFTER seconds, pdx-game
# writes the file again, NUDGES times at most.
NUDGE_AFTER = 8.0
NUDGES = 3
# The same for the lobby copy, which is a large file and reloads more slowly.
LOBBY_NUDGE_AFTER = 15.0
LOBBY_NUDGES = 4

# Extra seconds for the game to hot-reload a bridge that was asleep or wiped
WAKE_GRACE = 30.0


def oneshot_guard(cid: str) -> str:
    """Visible expression for an armed one-shot. The ack sets the variable, so a
    rewrite of the same command cannot run it twice. The id in the expression
    also makes each armed text unique: identical text written twice in a row
    can read as unchanged to the game, which then skips the reload."""
    return f"[Not(GetGlobalVariable('agent_cack_{cid}').IsSet)]"

# A run-to pause is armed and its timer has run out
PAUSE_TIMER_FIRED = "And(GetGlobalVariable('agent_pause_armed').IsSet, Not(GetGlobalVariable('agent_pause_timer').IsSet))"

# The bridge text has a version on its first line. pdx-game rewrites an older or changed bridge, and refuses
# to replace a newer one: a newer pdx-game wrote it, and an older process would undo it on every command.
BRIDGE_VERSION = 4
BRIDGE_VERSION_RE = re.compile(r"pdx-game bridge v(\d+)")

# Poll tiers: seconds between runs of run/agent_cmd.txt. The global variable agent_poll_<tier> selects one;
# with none set, the game polls every DEFAULT_POLL seconds. An effect sets the variable through the polling
# bridge, so a tier change rides on an effect that runs anyway and needs no hot reload. (A GUI variable set
# by a one-shot needed a hot reload, and a game running at speed 5 missed it: 2026-10-07.)
POLL_TIERS = (1, 2, 5, 10, 30, 60)
DEFAULT_POLL = 2
POLL_GLOBALS = tuple(f"agent_poll_{t}" for t in POLL_TIERS if t != DEFAULT_POLL)


def poll_set(tier: int) -> str:
    return f"GetGlobalVariable('agent_poll_{tier}').IsSet"


def poll_widget(tier: int) -> str:
    """One poll tier. Only the selected tier is visible, and only a visible widget runs its loop."""
    if tier == DEFAULT_POLL:
        others = [f"Not({poll_set(t)})" for t in POLL_TIERS if t != DEFAULT_POLL]
        shown = others[-1]
        for cond in reversed(others[:-1]):
            shown = f"And({cond}, {shown})"
    else:
        shown = poll_set(tier)
    return f"""	widget = {{
		name = "agent_poll_{tier}"
		size = {{ 0 0 }}
		visible_at_creation = no
		visible = "[{shown}]"
		state = {{ name = _show on_start = "[PdxGuiWidget.TriggerAnimation('agent_poll_{tier}')]" }}
		state = {{
			name = agent_poll_{tier}
			duration = {tier}
			on_finish = "[ExecuteConsoleCommand('run agent_cmd.txt')]"
			next = agent_poll_{tier}
		}}
	}}
"""


BRIDGE_TEXT = f"""# pdx-game bridge v{BRIDGE_VERSION}. pdx-game injects and repairs this file; do not edit it.

# Runs run/agent_cmd.txt at the selected poll tier, also while the game is paused.
# A constant visible = yes never fires _show, so the expression must be bound.
widget = {{
	name = "agent_bridge"
	size = {{ 0 0 }}
	visible_at_creation = no
	visible = "{ALWAYS_VISIBLE}"
""" + "".join(poll_widget(t) for t in POLL_TIERS) + f"""
	# run-to: logs the stop marker once, after agent_bridge_pause_at paused the game. run-to waits for this
	# line, so it reads the date only at the slow poll tier while the game runs.
	widget = {{
		name = "agent_stop_marker"
		size = {{ 0 0 }}
		visible_at_creation = no
		visible = "[And({PAUSE_TIMER_FIRED}, IsGameUserPaused)]"
		state = {{ name = _show on_start = "[ExecuteConsoleCommandsForced('run agent_stop.txt')]" }}
	}}
}}

# OnPause toggles. Each widget shows only in the state it must leave, so it
# presses once and hides.
widget = {{
	name = "agent_bridge_pause"
	size = {{ 0 0 }}
	visible_at_creation = no
	visible = "[And(GetGlobalVariable('agent_want_pause').IsSet, Not(IsGameUserPaused))]"
	state = {{ name = _show on_start = "[OnPause]" }}
}}

widget = {{
	name = "agent_bridge_unpause"
	size = {{ 0 0 }}
	visible_at_creation = no
	visible = "[And(GetGlobalVariable('agent_want_unpause').IsSet, And(IsGameUserPaused, Not({PAUSE_TIMER_FIRED})))]"
	state = {{ name = _show on_start = "[OnPause]" }}
}}

# run-to: pauses when the timer variable expires. The game expires it on its daily
# tick. Speed 5 has no tick cap, so there the GUI sees it some days late; run-to
# never slows down for an exact day. --speed 4 (5 days a second) stops on the day.
widget = {{
	name = "agent_bridge_pause_at"
	size = {{ 0 0 }}
	visible_at_creation = no
	visible = "[And({PAUSE_TIMER_FIRED}, Not(IsGameUserPaused))]"
	state = {{ name = _show on_start = "[OnPause]" }}
}}
"""

REGISTRY_TEXT = f"""# pdx-game bridge v{BRIDGE_VERSION}
gui/agent_bridge.gui = agent_bridge
gui/agent_bridge.gui = agent_bridge_pause
gui/agent_bridge.gui = agent_bridge_unpause
gui/agent_bridge.gui = agent_bridge_pause_at
gui/agent_bridge_cmd.gui = agent_bridge_cmd
"""

REGISTRY_ASLEEP_TEXT = "# pdx-game: the bridge sleeps. The next pdx-game command writes the entries back.\n"

CMD_IDLE_TEXT = """# pdx-game one-shot console bridge (idle).
widget = {
	name = "agent_bridge_cmd"
	size = { 0 0 }
}
"""


def cmd_armed_text(commands: str, cid: str) -> str:
    """One console call: the start marker, the commands, then the ack."""
    chain = ";".join(["run agent_start.txt", commands, "run agent_ack.txt"])
    return f"""# pdx-game one-shot console bridge (armed, command {cid}).
widget = {{
	name = "agent_bridge_cmd"
	size = {{ 0 0 }}
	visible_at_creation = no
	visible = "{oneshot_guard(cid)}"
	state = {{ name = _show on_start = "[ExecuteConsoleCommandsForced('{chain}')]" }}
}}
"""


# The single-player Start button's calls. They need the lobby window's data
# context, so they run from a widget inside a copy of the vanilla lobby file.
# ControlSelected takes the preselected country (launch: -play=FRA); `observe` follows in game.
LOBBY_START_CALLS = ["[HideGameRules]", "[HideModsView]", "[GameLobby.Vars.Clear('tab')]",
                     "[LobbyView.ControlSelected]", "[GameLobby.Ready]"]
# A save from -continuelastsave opens the lobby with no country selected, so ControlSelected and Ready
# start nothing. Observer mode comes first (see LOBBY_OBSERVE_WIDGET); then the calls of the Start button
# itself, which end with StartLobbyGame (2026-10-07: without it the observer lobby stayed open).
# The game starts in observer mode, and a console `observe` afterwards would turn it off again.
LOBBY_OBSERVE_CALLS = ["[HideGameRules]", "[HideModsView]", "[GameLobby.Vars.Clear('tab')]",
                       "[LobbyView.ControlSelected]", "[GameLobby.Ready]", "[StartLobbyGame]"]
# The Observe button toggles. An observer save opens its lobby with Observe on, so a plain ToggleObserve
# turned it off, and Start then left run4_1637 on the country select screen (2026-12-02). This widget
# shows only while Observe is off, so it presses the button only then. It shows at once with the lobby
# copy, and the Start calls follow 0.2 s apart, so Observe is on before StartLobbyGame.
LOBBY_OBSERVE_WIDGET = (
    '\t\twidget = {\n\t\t\tname = "agent_lobby_observe"\n\t\t\tsize = { 0 0 }\n'
    '\t\t\tvisible_at_creation = no\n\t\t\tvisible = "[Not(LobbyView.IsObserver)]"\n'
    '\t\t\tstate = { name = _show on_start = "[GameLobby.ToggleObserve]" }\n\t\t}\n\n')


def lobby_start_text(calls: list[str] = LOBBY_START_CALLS, observe: bool = False) -> str:
    """A copy of the vanilla lobby file with a widget that presses Start. Its
    first call runs agent_lobby.txt, whose log line proves the reload. With
    observe, the copy also turns Observe on when it is off."""
    vanilla = (GAME_DIR / LOBBY_GUI).read_text(encoding="utf-8-sig")
    if vanilla.count(LOBBY_ANCHOR) != 1:
        raise GameError(f"the Start button anchor is not unique in vanilla {LOBBY_GUI}; "
                        "a patch changed the file")
    states = []
    for i, call in enumerate(["[ExecuteConsoleCommandsForced('run agent_lobby.txt')]"] + calls):
        name = "_show" if i == 0 else f"agent_s{i}"
        nxt = (f"\n\t\t\t\tduration = 0.2\n\t\t\t\tnext = agent_s{i + 1}"
               if i < len(calls) else "")
        states.append(f'\t\t\tstate = {{\n\t\t\t\tname = {name}\n'
                      f'\t\t\t\ton_start = "{call}"{nxt}\n\t\t\t}}\n')
    widget = ('\t\twidget = {\n\t\t\tname = "agent_lobby_start"\n\t\t\tsize = { 0 0 }\n'
              f'\t\t\tvisible_at_creation = no\n\t\t\tvisible = "{ALWAYS_VISIBLE}"\n'
              + "".join(states) + "\t\t}\n\n")
    observe_widget = LOBBY_OBSERVE_WIDGET if observe else ""
    return vanilla.replace(LOBBY_ANCHOR, observe_widget + widget + lobby_screen_widgets() + LOBBY_ANCHOR)


# The screens of an open lobby. Each one gets a widget in the lobby copy that runs its report file every
# LOBBY_REPORT_EVERY seconds while the lobby shows that screen. The parent widget hides while the game
# starts, so the reports stop when Start works; reports that go on name the screen the lobby is stuck on.
LOBBY_SCREENS = {
    "observer": ("[LobbyView.IsObserver]",
                 "the lobby with Observe on, where Start did not start the game"),
    "country": ("[And(Not(LobbyView.IsObserver), LobbyView.HasSelectedPlayable)]",
                "the lobby with a country selected and Observe off, where Start did not start the game"),
    "select": ("[And(Not(LobbyView.IsObserver), Not(LobbyView.HasSelectedPlayable))]",
               "the country select screen: no country is selected and Observe is off"),
}
LOBBY_REPORT_EVERY = 2


def lobby_screen_file(key: str) -> Path:
    return RUN_DIR / f"agent_lobby_screen_{key}.txt"


def lobby_screen_widgets() -> str:
    out = []
    for key, (visible, _) in LOBBY_SCREENS.items():
        out.append(
            f'\t\twidget = {{\n\t\t\tname = "agent_lobby_screen_{key}"\n\t\t\tsize = {{ 0 0 }}\n'
            f'\t\t\tvisible_at_creation = no\n\t\t\tvisible = "{visible}"\n'
            "\t\t\tstate = { name = _show on_start = \"[PdxGuiWidget.TriggerAnimation('agent_report')]\" }\n"
            f"\t\t\tstate = {{\n\t\t\t\tname = agent_report\n\t\t\t\tduration = {LOBBY_REPORT_EVERY}\n"
            f"\t\t\t\ton_finish = \"[ExecuteConsoleCommandsForced('run {lobby_screen_file(key).name}')]\"\n"
            "\t\t\t\tnext = agent_report\n\t\t\t}\n\t\t}\n\n")
    return "".join(out)


def lobby_stuck_check(lid: str):
    """A check for the lobby-closed ack wait. Two reports of the same screen in a row mean that the lobby
    stays open after Start, so the wait ends at once and names that screen."""
    pattern = re.compile(rf"AGENT_LOBBY_SCREEN {lid} (\w+)")

    def check(text: str) -> None:
        keys = pattern.findall(text)
        if len(keys) >= 2 and keys[-1] == keys[-2]:
            raise GameError(f"the lobby did not start the game. It stays on {LOBBY_SCREENS[keys[-1]][1]}. "
                            "The game still runs in the lobby; quit it with `pdx-game quit --approved`")
    return check


def lobby_closed_ack_text(cid: str) -> str:
    # The parent runs the start marker as soon as the game loads the file, so a
    # missed reload is nudged like any one-shot. The child shows only after the
    # lobby closes, so its ack proves the start. The ack retries every second:
    # when the lobby is already closed, the start marker and the ack fall in one
    # frame, and the console rejects the second command (see gui_calls_text).
    return f"""# pdx-game one-shot lobby-closed ack (armed, command {cid}).
widget = {{
	name = "agent_bridge_cmd"
	size = {{ 0 0 }}
	visible_at_creation = no
	visible = "{oneshot_guard(cid)}"
	state = {{ name = _show on_start = "[ExecuteConsoleCommandsForced('run agent_start.txt')]" }}
	widget = {{
		size = {{ 0 0 }}
		visible_at_creation = no
		visible = "[Not(IsLobbyOpen)]"
		state = {{ name = _show on_start = "[PdxGuiWidget.TriggerAnimation('agent_ack_retry')]" }}
		state = {{
			name = agent_ack_retry
			duration = 1
			on_finish = "[ExecuteConsoleCommandsForced('run agent_lobby_ack.txt')]"
			next = agent_ack_retry
		}}
	}}
}}
"""


# ---------------------------------------------------------------- popup auto-answer
# A played game opens event windows and message popups, and each one pauses the game until the player
# answers it. The bridge keeps copies of the two vanilla files that define these windows. Each copy has a
# hidden widget at the root of every window. While the global variable AUTO_POPUPS_GLOBAL is set, the
# widget answers its window every POPUP_RETRY seconds until the window closes. An event takes its default
# option. A message takes OK, except the popups in POPUP_DECLINE, which ask for a decision that changes the
# game (peace, loans); those are declined, so a test never accepts a peace by accident.
AUTO_POPUPS_GLOBAL = "agent_auto_popups"
POPUP_RETRY = 0.3
POPUP_DECLINE = ("peace_message_popup", "ask_repay_loan_message_popup")
POPUP_MARK = "# pdx-game popup copy"
# A root block that holds a window: `window = {` or an instance of a window type such as `AgeEventWindow = {`
POPUP_ROOT_RE = re.compile(r"^(?!template\b|types\b|type\b)([A-Za-z_][A-Za-z0-9_]*)\s*=\s*\{\s*(#.*)?$")
POPUP_NAME_RE = re.compile(r'^\s*name\s*=\s*"([^"]+)"')


def brace_delta(line: str) -> int:
    """Braces opened minus braces closed on one line. Braces in a string or a comment do not count."""
    depth, quoted = 0, False
    for ch in line:
        if ch == '"':
            quoted = not quoted
        elif quoted:
            continue
        elif ch == "#":
            break
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
    return depth


def popup_answer(window: str) -> str:
    if window.endswith("_window"):
        return "[EventWindow.SelectDefaultOption]"
    return "[MessagePopup.OnDecline]" if window in POPUP_DECLINE else "[MessagePopup.OnAccept]"


def popup_hook(window: str) -> str:
    gate = f"GetGlobalVariable('{AUTO_POPUPS_GLOBAL}').IsSet"
    if window.endswith("_window"):
        # An event window can stay open for a moment after the click; do not click it twice
        gate = f"And({gate}, Not(EventWindow.IsOptionClicked))"
    return (f'\t# pdx-game: answers this window while {AUTO_POPUPS_GLOBAL} is set\n'
            '\twidget = {\n\t\tname = "agent_auto_answer"\n\t\tsize = { 0 0 }\n'
            f'\t\tvisible_at_creation = no\n\t\tvisible = "[{gate}]"\n'
            "\t\tstate = { name = _show on_start = \"[PdxGuiWidget.TriggerAnimation('agent_auto_answer')]\" }\n"
            f'\t\tstate = {{\n\t\t\tname = agent_auto_answer\n\t\t\tduration = {POPUP_RETRY}\n'
            f'\t\t\ton_finish = "{popup_answer(window)}"\n\t\t\tnext = agent_auto_answer\n\t\t}}\n\t}}\n')


def popup_copy_text(vanilla: str) -> tuple[str, list[str]]:
    """A copy of a vanilla window file with the auto-answer hook after the name line of every root
    window. Returns the text and the names of the hooked windows."""
    out, hooked = [], []
    depth, root, named = 0, False, False
    for line in vanilla.splitlines(keepends=True):
        if depth == 0:
            root, named = bool(POPUP_ROOT_RE.match(line)), False
        elif depth == 1 and root and not named:
            m = POPUP_NAME_RE.match(line)
            if m and (m.group(1).endswith("_window") or m.group(1).endswith("_popup")):
                out.append(line)
                if not line.endswith("\n"):
                    out.append("\n")
                out.append(popup_hook(m.group(1)))
                hooked.append(m.group(1))
                named = True
                depth += brace_delta(line)
                continue
        out.append(line)
        depth += brace_delta(line)
    return f"{POPUP_MARK} (bridge v{BRIDGE_VERSION}). pdx-game writes and removes it.\n" + "".join(out), hooked


def ensure_popup_copies(target: Path) -> list[str]:
    """Write any missing or stale popup copy into the bridge mod. A file that the mod itself owns (no
    copy marker) stays untouched, with a warning: the auto-answer then does not cover those windows."""
    written = []
    for rel in POPUP_GUIS:
        vanilla = read_text(GAME_DIR / rel)
        if vanilla is None:
            continue
        path = target / rel
        current = read_text(path)
        if current is not None and POPUP_MARK not in current.lstrip("﻿").split("\n", 1)[0]:
            print(f"pdx-game: mod '{target.name}' has its own {rel}; popups from it are not auto-answered",
                  file=sys.stderr)
            continue
        text = popup_copy_text(vanilla.lstrip("﻿"))[0]
        if current != "﻿" + text:
            write_bom(path, text)
            written.append(rel)
    return written


def is_popup_copy(path: Path) -> bool:
    text = read_text(path)
    return text is not None and POPUP_MARK in text.lstrip("﻿").split("\n", 1)[0]


NOOP_TEXT = "# pdx-game: no command pending.\n"


class GameError(Exception):
    pass


class Timeout(GameError):
    pass


# ---------------------------------------------------------------- files and state
def write_bom(path: Path, text: str) -> None:
    """Write via a temp file and rename, so the polling game never reads half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\ufeff" + text, encoding="utf-8")
    os.replace(tmp, path)


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def load_state() -> dict:
    try:
        return json.loads((STATE_DIR / "state.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    # Write and rename, so stall-watch never reads half a file
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_DIR / f"state.json.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(state, indent=2))
    os.replace(tmp, STATE_DIR / "state.json")


def record_wish(state: dict, want: str) -> None:
    """Record the last pause wish (pause, unpause or release). stall-watch reads
    it when the game gives no answer."""
    state["wish"] = {"want": want, "time": time.time(), "pid": os.getpid()}


class LockBusy(GameError):
    pass


class CommandLock:
    """Serializes pdx-game commands, so two agents cannot interleave writes.
    wait is the number of seconds to wait for a busy lock. The lock is reentrant within one process:
    a chain (`run`) holds it for all its steps, and each step takes it again without a wait."""

    depth = 0   # how many CommandLock blocks of this process are open

    def __init__(self, wait: float = 60):
        self.wait = wait
        self.fh = None

    def __enter__(self):
        if CommandLock.depth:
            CommandLock.depth += 1
            return self
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        # "a+" and not "w": a waiter must not empty the holder's line
        self.fh = open(STATE_DIR / "lock", "a+")
        deadline = time.time() + self.wait
        while True:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # The holder line lets `status` and a waiting command name the command that holds the lock
                command = " ".join(sys.argv[1:]).replace("\n", " ")[:120]
                self.fh.seek(0)
                self.fh.truncate()
                job = os.environ.get(JOB_ENV)
                self.fh.write((f"job {job}, " if job else "") + f"pid {os.getpid()}, command '{command}', "
                              f"started {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                self.fh.flush()
                CommandLock.depth = 1
                return self
            except BlockingIOError:
                if time.time() >= deadline:
                    self.fh.close()
                    raise LockBusy(busy_text(f"for over {self.wait:.0f} s"))
                time.sleep(min(0.5, max(0.05, deadline - time.time())))

    def __exit__(self, *exc):
        CommandLock.depth -= 1
        if self.fh is None:
            return
        self.fh.seek(0)
        self.fh.truncate()
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


# Commands that hold the lock from start to end and can take minutes. A command that finds one of them
# in the lock fails at once instead of waiting.
LONG_HOLDERS = {"run", "launch", "load", "quit"}


def holder_job(holder: str | None) -> tuple[str | None, str | None]:
    """(job id, subcommand) of a lock holder line; None for each part that the line lacks."""
    if not holder:
        return None, None
    job = re.match(r"job (\S+),", holder)
    cmd = re.search(r"command '(\S+)", holder)
    return (job[1] if job else None), (cmd[1] if cmd else None)


def busy_text(how_long: str = "") -> str:
    """The message for a busy lock: who holds it and the one next step."""
    holder = lock_holder()
    job, _ = holder_job(holder)
    text = f"another pdx-game command holds the lock {how_long}".rstrip() + f": {holder or 'holder unknown'}."
    if job:
        text += f"\nNext: {wait_hint(job)}. When that wait ends, run this command again."
    return text + ("\nTo run several commands in order, put them in one chain instead of separate calls: "
                   "pdx-game run \"run-to 1337-04-16; effect f.txt\"")


def lock_busy_at_once() -> None:
    """At a command's start: raise LockBusy when a long command holds the lock, and say so when a short one
    does (this command then waits for it)."""
    holder = lock_holder()
    if not holder:
        return
    _, cmd = holder_job(holder)
    if cmd in LONG_HOLDERS:
        raise LockBusy(busy_text())
    print(f"waiting for the lock (held by {holder})", file=sys.stderr, flush=True)


def lock_holder() -> str | None:
    """The holder line of the command lock, or None when the lock is free. Does not wait."""
    try:
        fh = open(STATE_DIR / "lock", "a+")
    except FileNotFoundError:
        return None
    with fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.seek(0)
            return fh.read().strip() or "holder unknown"
        fcntl.flock(fh, fcntl.LOCK_UN)
        return None


def locked_step(fn):
    """Run fn(state) under the lock with a fresh state, then save the state.
    A long command runs each step this way, so other commands can run between steps."""
    with CommandLock():
        state = load_state()
        try:
            return fn(state)
        finally:
            note_use(state)
            save_state(state)


# ---------------------------------------------------------------- idle auto-sleep
# The awake bridge polls every few seconds, and each poll makes the game stutter.
# So the bridge sleeps by itself when no pdx-game command used it for
# IDLE_SLEEP seconds: a detached watcher does what `release` does (drop the
# pause wishes, remove the bridge files). The next command wakes it as usual.
# PDX_GAME_IDLE_SLEEP sets the seconds; 0 turns the auto-sleep off.
IDLE_SLEEP = float(os.environ.get("PDX_GAME_IDLE_SLEEP", "120"))


def note_use(state: dict) -> None:
    """Record that a command used pdx-game now, and make sure a watcher counts
    the idle time while the bridge is awake. Call it under the lock."""
    state["last_use"] = time.time()
    if IDLE_SLEEP <= 0 or state.get("asleep") or not state.get("target"):
        return
    pid = state.get("idle_watcher")
    if pid and pid_alive(pid):
        return
    if game_pid() is None:
        return
    proc = subprocess.Popen([sys.executable, "-m", "pdx_game.cli", "idle-sleep"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    state["idle_watcher"] = proc.pid


def idle_sleep_step(state: dict, now: float) -> float | None:
    """One check of the idle watcher, under the lock. Returns the seconds to
    wait before the next check, or None when the watcher can stop."""
    if (state.get("idle_watcher") != os.getpid() or state.get("asleep") or IDLE_SLEEP <= 0
            or not state.get("target")):
        return None
    left = state.get("last_use", 0) + IDLE_SLEEP - now
    if left > 0:
        return left
    state.pop("idle_watcher", None)
    if not (bridge_target(state) / BRIDGE_GUI).exists():
        # The bridge files are gone (`remove`, or a deploy that does not keep them); an effect would put
        # them back. Mark the bridge asleep only.
        sleep_bridge(state)
        return None
    if game_pid() is None:
        # The game quit or crashed. Sleep the bridge anyway: a game that the
        # user starts later reads the files at start and polls for the whole
        # session (2026-10-19: about 1200 error.log lines every 2 seconds).
        sleep_bridge(state)
        return None
    # A not-responding game cannot answer, and the wait would hold the lock for about 30 s
    if game_responds():
        try:
            run_effect(RELEASE_EFFECT, 30, state)
        except GameError:
            pass  # the game did not answer; sleeping the bridge still stops the poll
    record_wish(state, "release")
    sleep_bridge(state)
    return None


def cmd_idle_sleep(args, state):
    """Internal: the detached watcher that note_use starts."""
    while True:
        with CommandLock(wait=600):
            st = load_state()
            try:
                wait = idle_sleep_step(st, time.time())
            finally:
                save_state(st)
        if wait is None:
            return 0
        time.sleep(min(wait + 1, IDLE_SLEEP))


# ---------------------------------------------------------------- game process
def game_pid() -> int | None:
    rows = game_rows()
    return int(rows[0][1]) if rows else None


def game_rows(verbose: bool = False) -> list[list[str]]:
    """The tasklist rows of eu5.exe without the headless games, so only the user's game remains."""
    skip = headless_pids()
    return [r for r in tasklist_rows("eu5.exe", verbose) if int(r[1]) not in skip]


def require_running() -> int:
    pid = game_pid()
    if not pid:
        raise GameError("the game is not running (pdx-game launch starts it)")
    return pid


def require_responsive() -> int:
    """require_running for a command that writes to the bridge. It waits while a busy game shows progress.
    A game that fails the ping rule still gets the command: the ping reports the state to watchers,
    and the command's own timeout ends the wait and clears the command."""
    pid = require_running()
    ping_until_answer()
    return pid


def game_responds() -> bool:
    """False only when the game fails the ping rule."""
    try:
        return not ping_until_answer()
    except GameError:
        return False


# ---------------------------------------------------------------- liveness probe
# A probe reads the game process from Windows, without the bridge and without the lock.
# Windows marks a process "Not Responding" when its main thread does not read window
# messages for 5 s. A long script does that too, so "not responding" alone is not a hang.
CRASH_DIR = USER_DIR / "crashes"
CRASH_REPORTER = "CrashReporter.exe"


@dataclass
class Probe:
    time: float
    state: str                  # responsive, not-responding, crashed or not-running
    pid: int | None
    responding: bool | None
    cpu_seconds: int | None     # CPU time of eu5.exe; tasklist gives whole seconds
    log_size: int
    log_age: float | None       # seconds since debug.log last changed
    crash_reporter: bool
    crash_folder: str           # name of the newest crash folder


def tasklist_rows(image: str, verbose: bool = False) -> list[list[str]]:
    # Always filter by image: an unfiltered /V took 29 s on 2026-11-27 while the game hung.
    cmd = ["tasklist.exe"] + (["/V"] if verbose else []) + ["/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH"]
    out = subprocess.run(cmd, capture_output=True, text=True, cwd="/mnt/c").stdout
    return [r for r in csv.reader(out.splitlines()) if len(r) > 1 and r[0].lower() == image.lower()]


def newest_crash_folder() -> str:
    try:
        return max((p.name for p in CRASH_DIR.iterdir() if p.is_dir()), default="")
    except FileNotFoundError:
        return ""


def probe() -> Probe:
    """One reading of the game process, debug.log and the crash reporter. Costs about 0.3 s."""
    now = time.time()
    pid = responding = cpu = None
    rows = game_rows(verbose=True)
    if rows:
        # Columns: image, pid, session, session number, memory, status, user, CPU time, window title
        row = rows[0]
        pid = int(row[1])
        responding = row[5] != "Not Responding"
        h, m, s = (int(x) for x in row[7].split(":"))
        cpu = h * 3600 + m * 60 + s
    reporter = bool(tasklist_rows(CRASH_REPORTER))
    try:
        st = DEBUG_LOG.stat()
        # The game can write the log during the 0.3 s of tasklist calls after `now`,
        # so read the clock again. Small clock skew between WSL and Windows remains; clamp it at 0.
        size, age = st.st_size, max(0.0, time.time() - st.st_mtime)
    except FileNotFoundError:
        size, age = 0, None
    if reporter:
        state = "crashed"
    elif pid is None:
        state = "not-running"
    else:
        state = "responsive" if responding else "not-responding"
    return Probe(now, state, pid, responding, cpu, size, age, reporter, newest_crash_folder())


# The ping rule: the game counts as not responding only after `failures` probes in a row report
# "Not Responding", `interval` seconds apart, with no progress. A responding probe sets the count back to 0.
# A long tick also reports "Not Responding", but the game still uses CPU and writes debug.log.
# So a probe that shows progress since the previous probe also sets the count back to 0.
# A game that fails the rule does not stop a command. The ping reports the change to watchers,
# and the caller decides what to do.
PING_DEFAULTS = {"interval": 5.0, "failures": 3}
PING_OVERRIDE: dict = {}   # --ping-interval and --ping-failures of this command


def ping_file() -> Path:
    return STATE_DIR / "ping.json"


def ping_settings() -> dict:
    try:
        saved = json.loads(ping_file().read_text())
    except (FileNotFoundError, ValueError):
        saved = {}
    return {**PING_DEFAULTS, **saved, **PING_OVERRIDE}


def liveness_file() -> Path:
    """The last liveness change that a command reported. `status` shows it."""
    return STATE_DIR / "liveness.json"


def liveness_text(p: Probe) -> str:
    parts = [f"pid {p.pid}"]
    if p.cpu_seconds is not None:
        parts.append(f"CPU time {p.cpu_seconds} s")
    parts.append(f"debug.log {p.log_size} bytes"
                 + (f", last changed {p.log_age:.0f} s ago" if p.log_age is not None else ""))
    return ", ".join(parts)


def progressed(before: Probe | None, after: Probe) -> bool:
    """True when the same process gained CPU time or debug.log changed size between two probes."""
    if before is None or before.pid != after.pid:
        return False
    if before.cpu_seconds is not None and after.cpu_seconds is not None and after.cpu_seconds > before.cpu_seconds:
        return True
    return after.log_size != before.log_size


class Pinger:
    """Counts the not-responding probes in a row that show no progress."""

    # The probe that made this process report the game as not responding; None while it responds.
    # It is shared by all pingers of the process, so each change prints once in the command output.
    reported: Probe | None = None

    def __init__(self):
        s = ping_settings()
        self.interval, self.failures = float(s["interval"]), int(s["failures"])
        self.failed: list[Probe] = []
        self.last: Probe | None = None

    def add(self, p: Probe) -> bool:
        """Count one probe. Returns True when the count reaches the failure limit."""
        # The first probe has nothing to compare with, so it counts when it reports Not Responding
        stalled = p.responding is False and not progressed(self.last, p)
        self.last = p
        if stalled:
            self.failed.append(p)
        else:
            self.failed = []
        self.report(p)
        return len(self.failed) >= self.failures

    def report(self, p: Probe) -> None:
        """Tell watchers when the game starts not responding and when it recovers.
        The line goes to the command output (the job file) and to liveness.json for `status`."""
        r = Pinger.reported
        if r is not None and r.pid != p.pid:
            # A new game process; the old report does not apply to it
            Pinger.reported = r = None
        # Report only a change: the first failure of the rule, or the first good probe after a report
        if (r is None and len(self.failed) < self.failures) or (r is not None and self.failed):
            return
        clock = time.strftime('%H:%M:%S', time.localtime(p.time))
        if r is None:
            text = (f"game NOT RESPONDING at {clock}: no new CPU time and no debug.log change in "
                    f"{len(self.failed)} probes, {self.interval:g} s apart; {liveness_text(p)}")
            Pinger.reported = p
        else:
            how = "responding" if p.responding is not False else "busy, with progress"
            cpu = ("" if p.cpu_seconds is None or r.cpu_seconds is None
                   else f"CPU time +{p.cpu_seconds - r.cpu_seconds} s, ")
            text = (f"game recovered at {clock} ({how}), {p.time - r.time:.0f} s after the report: "
                    f"{cpu}debug.log +{p.log_size - r.log_size} bytes; {liveness_text(p)}")
            Pinger.reported = None
        print(text, flush=True)
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = liveness_file().with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"pid": p.pid, "time": p.time, "text": text}))
        os.replace(tmp, liveness_file())

    def text(self) -> str:
        lines = [f"{len(self.failed)} probes in a row, {self.interval:g} s apart, reported Not Responding "
                 "with no new CPU time and no change in debug.log:"]
        for p in self.failed:
            lines.append(f"  {time.strftime('%H:%M:%S', time.localtime(p.time))} " + probe_text(p))
        return "\n".join(lines)


def ping_until_answer() -> str:
    """Probe until the game responds or fails the ping rule. Returns "" when it responds, or the
    list of failed probes. A busy game with progress keeps the loop going. Raises GameError when the game crashed."""
    ping = Pinger()
    while True:
        p = probe()
        if p.state == "crashed":
            raise GameError(f"the game crashed: {probe_text(p)}")
        if ping.add(p):
            return ping.text()
        if p.responding is not False:
            return ""
        time.sleep(ping.interval)


class Liveness:
    """Collects the probes that one wait takes, for the timeout message."""

    def __init__(self):
        self.crash_folder = newest_crash_folder()
        self.ping = Pinger()
        self.first: Probe | None = None
        self.last: Probe | None = None
        self.not_responding = 0.0          # seconds of the wait in the not-responding state
        self.since: float | None = None    # first probe of the current not-responding run
        self.saw_not_responding = False    # any probe of the wait reported Not Responding

    def check(self) -> Probe:
        """Take a probe. Raises GameError when the game crashed or quit."""
        p = probe()
        if p.state == "crashed":
            raise GameError(f"the game crashed: {CRASH_REPORTER} is running (crash folder {p.crash_folder or 'none'})")
        if p.crash_folder != self.crash_folder:
            raise GameError(f"the game crashed: new crash folder {CRASH_DIR / p.crash_folder}")
        if p.state == "not-running":
            raise GameError("the game is not running (pdx-game launch starts it)")
        # A game that fails the ping rule does not end the wait; the ping reports it
        self.ping.add(p)
        self.saw_not_responding = self.saw_not_responding or p.responding is False
        if self.last and self.last.responding is False:
            self.not_responding += p.time - self.last.time
        if p.responding is False:
            self.since = self.since or p.time
        else:
            self.since = None
        self.first = self.first or p
        self.last = p
        return p

    def text(self) -> str:
        p = self.last
        if p is None:
            return ""
        parts = [f"eu5.exe is {'responding' if p.responding else 'NOT RESPONDING'}"]
        if self.since:
            parts.append(f"not responding for the last {p.time - self.since:.0f} s")
        if self.not_responding:
            parts.append(f"{self.not_responding:.0f} s not responding during the wait")
        if self.first is not p and p.cpu_seconds is not None and self.first.cpu_seconds is not None:
            parts.append(f"CPU time +{p.cpu_seconds - self.first.cpu_seconds} s in {p.time - self.first.time:.0f} s")
        if p.log_age is not None:
            parts.append(f"debug.log last changed {p.log_age:.0f} s ago")
        return "game: " + ", ".join(parts)


# ---------------------------------------------------------------- bridge target
def local_playset_mods() -> list[Path]:
    """Enabled mods of the active playset that live in the user mod folder."""
    try:
        data = json.loads((USER_DIR / "playsets.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise GameError(f"no playsets.json in {USER_DIR}")
    mod_root = (USER_DIR / "mod").resolve()
    mods = []
    for ps in data.get("playsets", []):
        if not ps.get("isActive"):
            continue
        for m in ps.get("orderedListMods", []):
            if not m.get("isEnabled", True) or not m.get("path"):
                continue
            p = win_to_wsl(m["path"].rstrip("/"))
            if p.is_dir() and mod_root in p.resolve().parents:
                mods.append(p)
    return mods


def bridge_target(state: dict, requested: str | None = None) -> Path:
    mods = local_playset_mods()
    if requested:
        for p in mods:
            if p.name.lower() == requested.lower():
                return p
        raise GameError(f"'{requested}' is not an enabled local mod in the active playset: "
                        + ", ".join(p.name for p in mods))
    for p in mods:
        if p.name == state.get("target"):
            return p
    if not mods:
        raise GameError("the active playset has no enabled local mod to hold the bridge")
    return mods[0]


def bridge_version(text: str | None) -> int:
    """The version on a bridge file's first line; 0 for a missing file or a bridge from before versions."""
    m = BRIDGE_VERSION_RE.search((text or "").lstrip("﻿").split("\n", 1)[0])
    return int(m.group(1)) if m else 0


def ensure_bridge(state: dict, requested: str | None = None) -> list[str]:
    """Write any missing or changed bridge file. Returns the repaired paths."""
    target = bridge_target(state, requested)
    old = state.get("target")
    if old and old != target.name:
        remove_bridge_files(USER_DIR / "mod" / old)
    state["target"] = target.name
    found = bridge_version(read_text(target / BRIDGE_GUI))
    if found > BRIDGE_VERSION:
        raise GameError(f"the bridge in mod '{target.name}' is v{found}, newer than this pdx-game (v{BRIDGE_VERSION}). "
                        "A newer pdx-game wrote it; update this one, or stop the process that runs the old version")
    repaired = []
    for rel, text in ((BRIDGE_GUI, BRIDGE_TEXT), (REGISTRY, REGISTRY_TEXT)):
        path = target / rel
        if read_text(path) != "\ufeff" + text:
            write_bom(path, text)
            repaired.append(rel)
    if not (target / CMD_GUI).exists():
        write_bom(target / CMD_GUI, CMD_IDLE_TEXT)
        repaired.append(CMD_GUI)
    repaired += ensure_popup_copies(target)
    for run_file in (CMD_FILE, STOP_FILE):
        if read_text(run_file) is None:
            write_bom(run_file, NOOP_TEXT)
    state.pop("asleep", None)
    return repaired


def ensure_awake(state: dict) -> bool:
    """ensure_bridge for a command that uses the bridge. Returns True when the
    poll file was missing (asleep or wiped), so the game must reload it first."""
    asleep = state.get("asleep")
    woke = BRIDGE_GUI in ensure_bridge(state)
    if woke:
        print("pdx-game: " + ("woke the sleeping bridge" if asleep else "re-injected the bridge")
              + "; waiting for the game to reload it", file=sys.stderr, flush=True)
    return woke


def remove_bridge_files(target: Path, keep: tuple[str, ...] = ()) -> list[str]:
    removed = []
    for rel in (BRIDGE_GUI, CMD_GUI, REGISTRY, LOBBY_GUI):
        if rel not in keep and (target / rel).exists():
            (target / rel).unlink()
            removed.append(rel)
    # Only our own copies; a window file that the mod owns stays
    for rel in POPUP_GUIS:
        if rel not in keep and is_popup_copy(target / rel):
            (target / rel).unlink()
            removed.append(rel)
    return removed


def sleep_bridge(state: dict) -> list[str]:
    """Remove the bridge files, so the game stops its 2-second poll. Each poll
    runs a console command that revalidates script, and the game stutters.
    The state keeps the target mod; the next command that needs the bridge
    writes it back (ensure_awake)."""
    target = bridge_target(state)
    # Empty the registry before the GUI files go, and keep the file. A deleted
    # registry makes the game log "VFSOpen Error ... not found" and a BOM warning.
    if (target / REGISTRY).exists():
        write_bom(target / REGISTRY, REGISTRY_ASLEEP_TEXT)
    removed = remove_bridge_files(target, keep=(REGISTRY,))
    write_bom(CMD_FILE, NOOP_TEXT)
    state["target"] = target.name
    state["asleep"] = time.time()
    return removed


# ---------------------------------------------------------------- log reading
class LogTail:
    """Reads only what a log gained since creation; follows a new game session."""

    HEAD = 256

    def __init__(self, path: Path):
        self.path = path
        self.head = self._head()
        self.offset = self._size()
        self.text = ""

    def _size(self) -> int:
        try:
            return self.path.stat().st_size
        except FileNotFoundError:
            return 0

    def _head(self) -> bytes:
        try:
            with open(self.path, "rb") as f:
                return f.read(self.HEAD)
        except FileNotFoundError:
            return b""

    def poll(self) -> str:
        head = self._head()
        if head[:64] != self.head[:64] or self._size() < self.offset:
            self.offset, self.head = 0, head
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read()
        except FileNotFoundError:
            return self.text
        self.offset += len(data)
        self.text += data.decode("utf-8", errors="replace")
        return self.text


class LogScan:
    """Looks for one token in what a log gains, without keeping the text. A long wait on debug.log would
    otherwise hold every line the game writes."""

    CHUNK = 1 << 20

    def __init__(self, path: Path, token: str):
        self.path, self.token = path, token.encode()
        self.head = self._head()
        self.offset = self._size()
        self.carry = b""
        self.seen = False

    def _size(self) -> int:
        try:
            return self.path.stat().st_size
        except FileNotFoundError:
            return 0

    def _head(self) -> bytes:
        try:
            with open(self.path, "rb") as f:
                return f.read(64)
        except FileNotFoundError:
            return b""

    def found(self) -> bool:
        if self.seen:
            return True
        head = self._head()
        if head != self.head or self._size() < self.offset:
            # A new game session started the log again
            self.offset, self.head, self.carry = 0, head, b""
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                while not self.seen:
                    data = f.read(self.CHUNK)
                    if not data:
                        break
                    self.offset += len(data)
                    data = self.carry + data
                    self.seen = self.token in data
                    # Keep the end, so a token cut between two reads is still found
                    self.carry = data[-len(self.token):]
        except FileNotFoundError:
            pass
        return self.seen


LOG_PREFIX = re.compile(r"^\[[\d:]+\]\[[^\]]+\]: ")


def lines_from(text: str, needle: str) -> list[str]:
    """Log lines that contain needle, without the log prefix. A multi-line
    message keeps its continuation lines: they have no log prefix of their own."""
    out, inside = [], False
    for ln in text.splitlines():
        if LOG_PREFIX.match(ln):
            inside = needle in ln
            if inside:
                out.append(LOG_PREFIX.sub("", ln))
        elif inside:
            out.append(ln)
    return out


def wait_for(tail: LogTail, token: str, timeout: float, check=None, live: "Liveness | None" = None) -> str:
    """Wait for token in the log. check(text), when given, raises GameError to end the wait early.
    live, when given, collects the probes of the wait for the caller."""
    start = time.time()
    last_pid_check = start
    live = live or Liveness()
    while True:
        text = tail.poll()
        if token in text:
            return text
        if check:
            check(text)
        now = time.time()
        if now - start > timeout:
            live.check()
            raise Timeout(f"no ack within {timeout:.0f} s. {live.text()}")
        if now - last_pid_check >= live.ping.interval:
            # Stops early for a crash. A not-responding game only gets reported.
            live.check()
            last_pid_check = now
        time.sleep(0.5)


def parse_ack(text: str, token: str) -> str:
    """Return the game date that the ack line carries."""
    for ln in text.splitlines():
        if token in ln:
            # The engine cuts a long line and ends it with a NUL byte, so the padding
            # left after the date varies; strip it all.
            rest = ln.split(token, 1)[1].replace(PADDING, "")
            return re.sub(r"[\sx\x00]+$", "", rest).strip()
    return "?"


# ---------------------------------------------------------------- commands into the game
def new_id() -> str:
    return str(int(time.time() * 1000))


# Variables that pdx-game sets or reads in script. The GUI reads and the
# localization reads do not count for the engine.
BRIDGE_GLOBALS = ("agent_want_pause", "agent_want_unpause", "agent_pause_armed",
                  "agent_pause_timer", "agent_gui_location") + POLL_GLOBALS
BRIDGE_LOCALS = ("agent_y", "agent_m", "agent_d")

# The engine warns in error.log about a variable that its script only reads or
# only sets, and lists "Possible match" names under it. Each `run` adds its
# effects to that script for the session. So a branch that never runs, but sets
# and reads every bridge variable, stops the warnings. It goes after the
# caller's lines, so their line numbers do not move.
VARIABLE_TOUCH = (
    "\tif = {\n\t\tlimit = {\n\t\t\talways = no\n"
    + "".join(f"\t\t\thas_global_variable = {v}\n" for v in BRIDGE_GLOBALS)
    + "".join(f"\t\t\thas_local_variable = {v}\n" for v in BRIDGE_LOCALS)
    + "\t\t}\n"
    + "".join(f"\t\tset_global_variable = {v}\n" for v in BRIDGE_GLOBALS)
    + "".join(f"\t\tset_local_variable = {v}\n" for v in BRIDGE_LOCALS)
    + "\t}\n")


# Variable names in a caller's effect, by kind. The engine logs a "set but never used" or "used but
# never set" warning for each after every later console run. A test effect often sets a variable only to
# print it in debug_log, and a localization read does not count, so the wrapper touches every name too.
EFFECT_VAR_PATTERNS = {
    "local": re.compile(r"(?:set|change)_local_variable\s*=\s*(?:\{\s*name\s*=\s*)?([A-Za-z0-9_]+)"
                        r"|local_var:([A-Za-z0-9_]+)|GetLocalVariable\('([A-Za-z0-9_]+)'\)"),
    "global": re.compile(r"(?:set|change)_global_variable\s*=\s*(?:\{\s*name\s*=\s*)?([A-Za-z0-9_]+)"
                         r"|global_var:([A-Za-z0-9_]+)|GetGlobalVariable\('([A-Za-z0-9_]+)'\)"),
    "scope": re.compile(r"(?<![a-z_])(?:set|change)_variable\s*=\s*(?:\{\s*name\s*=\s*)?([A-Za-z0-9_]+)"
                        r"|(?<![a-z_])var:([A-Za-z0-9_]+)|GetVariable\('([A-Za-z0-9_]+)'\)"),
}
TOUCH_EFFECTS = {"local": ("has_local_variable", "set_local_variable"),
                 "global": ("has_global_variable", "set_global_variable"),
                 "scope": ("has_variable", "set_variable")}


def effect_variable_touch(body: str) -> str:
    """A never-run branch that sets and reads every variable the effect names."""
    reads, sets = [], []
    for kind, pattern in EFFECT_VAR_PATTERNS.items():
        names = {g for m in pattern.findall(body) for g in m if g and g != "name"}
        has, set_ = TOUCH_EFFECTS[kind]
        reads += [f"\t\t\t{has} = {n}" for n in sorted(names)]
        sets += [f"\t\t{set_} = {n}" for n in sorted(names)]
    if not reads:
        return ""
    return "\tif = {\n\t\tlimit = {\n\t\t\talways = no\n" + "\n".join(reads) + "\n\t\t}\n" + "\n".join(sets) + "\n\t}\n"


def run_once_guard(state: dict, key: str, name: str) -> str:
    """Effect lines that remove the run-once guard of the previous command of this kind (key), and record
    name as the current one. The guard variable has no expiry. A 30-day guard let the bridge run a
    command twice: at speed 5 the game passes 30 days in about 3 s, before pdx-game rewrites the command
    file. A run-to arm effect that ran again 30 days later restarted the pause timer, so
    `run-to 1337-05-02` paused at 1337-06-02 (2026-12-02). The next command removes the guard instead,
    after its own text has replaced the old command."""
    prev = state.get(key)
    state[key] = name
    if not prev or prev == name:
        return ""
    return f"if = {{ limit = {{ has_global_variable = {prev} }} remove_global_variable = {prev} }}\n"


def run_effect(body: str, timeout: float, state: dict) -> tuple[str, list[str], list[str]]:
    """Run an effect through the polling bridge. Returns (date, debug lines, error lines)."""
    pid = require_responsive()
    woke = ensure_awake(state)
    if not woke:
        quiet_once(pid, state)
    if woke:
        # The poll runs the command as soon as the game reloads the bridge
        timeout += WAKE_GRACE
    # The command runs at a coming poll; a slow tier makes that wait longer
    timeout += poll_wait(state)
    cid = new_id()
    token = f"AGENT_ACK {cid} "
    inner = "\n".join("\t" + ln for ln in body.strip("\n").splitlines())
    wrapped = (
        "if = {\n"
        f"\tlimit = {{ NOT = {{ has_global_variable = agent_cmd_{cid} }} }}\n"
        f"\tset_global_variable = {{ name = agent_cmd_{cid} value = yes }}\n"
        f"\t{run_once_guard(state, 'cmd_guard', f'agent_cmd_{cid}')}"
        f"{inner}\n"
        f"{VARIABLE_TOUCH}"
        f"{effect_variable_touch(body)}"
        f'\tdebug_log = "AGENT_ACK {cid} [GetDateString] {PADDING}"\n'
        "}\n")
    dtail, etail = LogTail(DEBUG_LOG), LogTail(ERROR_LOG)
    write_bom(CMD_FILE, wrapped)
    try:
        text = wait_for(dtail, token, timeout)
    except Timeout as e:
        errors = [shift_lines(ln) for ln in lines_from(etail.poll(), "agent_cmd.txt")]
        write_bom(CMD_FILE, NOOP_TEXT)
        raise Timeout(f"the effect gave no ack: {e}\nIf the game started before the bridge "
                      "existed, it needs one restart."
                      + (" The bridge was asleep or missing, and the game did not reload it. "
                         "release --keep-bridge avoids the sleep." if woke else "")
                      + ("\nerror.log:\n  " + "\n  ".join(errors[:20]) if errors else ""))
    write_bom(CMD_FILE, NOOP_TEXT)
    date = parse_ack(text, token)
    out = [shift_lines(ln) for ln in lines_from(text, "run/agent_cmd.txt") if token not in ln]
    errors = [shift_lines(ln) for ln in lines_from(etail.poll(), "agent_cmd.txt")]
    return date, out, errors


def shift_lines(line: str) -> str:
    """Map a wrapped-file line number back to the caller's line number."""
    return re.sub(r"(?:run/)?agent_cmd\.txt:(\d+)",
                  lambda m: f"line {int(m.group(1)) - WRAP_HEADER_LINES}", line)


def run_console(commands: list[str], timeout: float, state: dict) -> str:
    """Run console commands through the one-shot bridge. Returns the game date."""
    for c in commands:
        if re.search(r"['\"\[\]\n;]", c):
            raise GameError(f"console command has a quote, bracket, newline or ';': {c!r}")
    return run_oneshot(lambda cid: cmd_armed_text(";".join(commands), cid), timeout, state)


def run_oneshot(build, timeout: float, state: dict, nudge: bool = True, ack_file: Path = ACK_FILE,
                check=None) -> str:
    """Arm the one-shot bridge and wait for its ack. Returns the game date.

    build(cid) returns the armed text. It runs agent_start.txt first and
    agent_ack.txt last, and uses oneshot_guard(cid) as its visible expression.
    With nudge, a missing start marker means the game missed the reload, so
    the file is written again. nudge=False is for text without a start marker.
    check goes to the ack wait (see wait_for).
    """
    pid = require_responsive()
    if ensure_awake(state):
        # An empty effect proves that the game reloaded the bridge files
        run_effect("", WAKE_GRACE, state)
    quiet_once(pid, state)
    target = bridge_target(state)
    cid = new_id()
    start_token = f"AGENT_CSTART {cid} "
    token = f"AGENT_CACK {cid} "
    write_bom(START_FILE, f'debug_log = "AGENT_CSTART {cid} {PADDING}"\n')
    # The ack reads the variable it sets: a variable that no script reads
    # puts a "set but never used" line in error.log on every command.
    write_bom(ack_file,
              f"set_global_variable = {{ name = agent_cack_{cid} value = yes }}\n"
              + run_once_guard(state, "cack_guard", f"agent_cack_{cid}")
              + f"if = {{\n\tlimit = {{ has_global_variable = agent_cack_{cid} }}\n"
              f'\tdebug_log = "AGENT_CACK {cid} [GetDateString] {PADDING}"\n}}\n')
    dtail = LogTail(DEBUG_LOG)
    armed = build(cid)
    write_bom(target / CMD_GUI, armed)
    try:
        if nudge:
            wait_for_reload(dtail, start_token, target, armed, timeout)
        text = wait_for(dtail, token, timeout, check=check)
    finally:
        write_bom(target / CMD_GUI, CMD_IDLE_TEXT)
        write_bom(ack_file, NOOP_TEXT)
        write_bom(START_FILE, NOOP_TEXT)
    return parse_ack(text, token)


def wait_for_reload(tail: LogTail, start_token: str, target: Path, armed: str, timeout: float) -> None:
    """Wait for the start marker. Write the armed file again when it is late.
    The game reloads the file only when its main thread is free. So a wait in which a probe saw
    Not Responding is a busy game, not a missed reload. Only a responsive game uses up the NUDGES writes;
    a busy game gets up to the command's timeout."""
    misses = writes = 0
    told = False
    end = time.time() + timeout
    while True:
        live = Liveness()
        try:
            wait_for(tail, start_token, NUDGE_AFTER, live=live)
            return
        except Timeout:
            pass
        if live.saw_not_responding:
            if not told:
                print(f"the game is busy and has not reloaded {CMD_GUI} yet; pdx-game keeps waiting", flush=True)
                told = True
            if time.time() > end:
                raise Timeout(f"the game was busy and did not reload {CMD_GUI} within {timeout:.0f} s. "
                              + live.text())
        else:
            misses += 1
            if misses == NUDGES:
                # 2026-12-04: a one-shot that failed this way worked on its first write a few minutes later,
                # with no restart. So the message does not call the bridge broken.
                raise GameError(
                    f"the game did not reload {CMD_GUI} after {NUDGES} writes, so this console "
                    "command did not run. The polling bridge still works (effect, date). A busy game "
                    "reloads late, so try the command again. If one-shot commands keep failing "
                    "while the game responds, a game restart recovers the one-shot bridge; ask the user first.")
        writes += 1
        write_bom(target / CMD_GUI, armed + f"# rewrite {writes}: the game missed a reload\n")


def wait_for_lobby_reload(tail: LogTail, mark: str, lobby: Path, text: str) -> None:
    """Wait for the lobby widget's marker. Write the lobby copy again when it is late."""
    for attempt in range(1, LOBBY_NUDGES + 1):
        try:
            wait_for(tail, mark, LOBBY_NUDGE_AFTER)
            return
        except Timeout:
            if attempt == LOBBY_NUDGES:
                raise GameError(
                    f"the game did not reload the lobby copy {LOBBY_GUI} after {LOBBY_NUDGES} writes, "
                    "so the Start button was not pressed. Quit the game and launch again.")
            write_bom(lobby, text + f"# rewrite {attempt}: the game missed a reload\n")


def gui_calls_text(calls: list[str], cid: str) -> str:
    """One-shot bridge text that runs the start marker, GUI data functions in
    order, then the ack. Each call runs in its own child widget, so a failed
    call does not stop the ack.

    The ack retries every second. In the same frame as the start marker, the
    console rejects it: "You can't add new commands while the console is still
    running commands." The ack sets the guard variable, so the parent hides,
    and run_oneshot writes the idle text after the ack."""
    child = ('\twidget = {\n\t\tsize = { 0 0 }\n\t\tvisible_at_creation = no\n'
             '\t\tvisible = "' + ALWAYS_VISIBLE + '"\n'
             '\t\tstate = { name = _show on_start = "%s" }\n\t}\n')
    children = "".join(child % c for c in
                       ["[ExecuteConsoleCommandsForced('run agent_start.txt')]"] + calls)
    ack = ('\twidget = {\n\t\tsize = { 0 0 }\n\t\tvisible_at_creation = no\n'
           '\t\tvisible = "' + ALWAYS_VISIBLE + '"\n'
           "\t\tstate = { name = _show on_start = \"[PdxGuiWidget.TriggerAnimation('agent_ack_retry')]\" }\n"
           '\t\tstate = {\n\t\t\tname = agent_ack_retry\n\t\t\tduration = 1\n'
           "\t\t\ton_finish = \"[ExecuteConsoleCommandsForced('run agent_ack.txt')]\"\n"
           '\t\t\tnext = agent_ack_retry\n\t\t}\n\t}\n')
    return (f'# pdx-game one-shot GUI calls (armed, command {cid}).\nwidget = {{\n'
            '\tname = "agent_bridge_cmd"\n'
            '\tsize = { 0 0 }\n\tvisible_at_creation = no\n'
            '\tvisible = "' + oneshot_guard(cid) + '"\n'
            + children + ack + '}\n')


def run_gui_calls(calls: list[str], timeout: float, state: dict) -> tuple[str, list[str]]:
    """Run GUI data functions, e.g. [OpenLateralView('x')]. Returns (date, GUI error lines)."""
    calls = [c if c.startswith("[") else f"[{c}]" for c in calls]
    for c in calls:
        if '"' in c or "\n" in c:
            raise GameError(f"a GUI call cannot hold a double quote or a newline: {c!r}")
    etail = LogTail(ERROR_LOG)
    date = run_oneshot(lambda cid: gui_calls_text(calls, cid), timeout, state)
    errors = [ln for ln in etail.poll().splitlines()
              if "agent_bridge_cmd.gui" in ln or "pdx_data_factory" in ln or "pdx_data_callstack" in ln]
    return date, errors


# ---------------------------------------------------------------- poll tier
# state["poll"] = {"base": tier, "requests": {pid: tier}, "applied": tier}. The base is what an agent set
# with `poll`. A long command (run-to, stall-watch) adds a request for its own run, and the game polls at
# the fastest request; with no request it polls at the base. "applied" is what the game was last told.

def tier_at_most(seconds: float) -> int:
    """The slowest poll tier that is not slower than seconds."""
    return max([t for t in POLL_TIERS if t <= seconds] or [POLL_TIERS[0]])


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def effective_poll(state: dict) -> int:
    """The tier the game should poll at. Drops the requests of processes that ended."""
    poll = state.setdefault("poll", {})
    requests = {p: t for p, t in poll.get("requests", {}).items() if pid_alive(int(p))}
    poll["requests"] = requests
    return min(requests.values()) if requests else poll.get("base", DEFAULT_POLL)


def poll_effect(tier: int) -> str:
    """Effect lines that select one poll tier: at most one agent_poll_<tier> global is set."""
    return "".join(f"set_global_variable = {v}\n" if v == f"agent_poll_{tier}"
                   else f"if = {{ limit = {{ has_global_variable = {v} }} remove_global_variable = {v} }}\n"
                   for v in POLL_GLOBALS)


def apply_poll(state: dict, timeout: float = 60) -> int:
    """Tell the game the effective tier when it changed, with one effect through the polling bridge."""
    tier = effective_poll(state)
    poll = state["poll"]
    if poll.get("applied", DEFAULT_POLL) != tier:
        run_effect(poll_effect(tier), timeout, state)
        poll["applied"] = tier
    return tier


def set_request(state: dict, tier: int | None) -> int:
    """Record this process's request (None drops it) without telling the game. Returns the effective tier."""
    requests = state.setdefault("poll", {}).setdefault("requests", {})
    if tier is None:
        requests.pop(str(os.getpid()), None)
    else:
        requests[str(os.getpid())] = tier
    return effective_poll(state)


def request_poll(state: dict, tier: int | None) -> int:
    """Add this process's request (None drops it) and apply the result."""
    set_request(state, tier)
    return apply_poll(state)


def poll_wait(state: dict) -> int:
    """Seconds a command can wait for its poll at the tier the game was last told. Two intervals: a poll
    right after the write can still read the old file (seen at tier 10 on 2026-10-07), so the next one runs it."""
    return 2 * state.get("poll", {}).get("applied", DEFAULT_POLL)


def cmd_poll(args, state):
    poll = state.setdefault("poll", {})
    if args.tier is not None:
        if args.tier not in POLL_TIERS:
            raise GameError(f"the poll tier must be one of {', '.join(map(str, POLL_TIERS))} seconds")
        poll["base"] = args.tier
        apply_poll(state)
    tier = effective_poll(state)
    others = ", ".join(f"pid {p}: {t} s" for p, t in poll["requests"].items())
    print(f"poll every {tier} s (base {poll.get('base', DEFAULT_POLL)} s"
          + (f"; requests {others}" if others else "") + ")")


# ---------------------------------------------------------------- screenshot and input
# The game reads the mouse through raw input (SDL, RegisterRawInputDevices), so mouse
# messages posted to its window do nothing, also with the window in front (tested
# 2026-10-19). Only real input reaches it. Each input command therefore borrows the
# cursor and the foreground window, acts, takes its screenshot while the game is in
# front, and gives both back to the user (about half a second). A plain screenshot tries
# PrintWindow first, which reads the window also when other windows cover it, and copies
# the screen only when PrintWindow returns a black image.

# PowerShell needs param() as the first statement, so each script puts its own
# param line before this header.
WIN_PS1_HEADER = r"""Add-Type -AssemblyName System.Drawing
Add-Type @'
using System; using System.Runtime.InteropServices;
public class PdxWin {
  [StructLayout(LayoutKind.Sequential)] public struct R { public int L,T,Ri,B; }
  [StructLayout(LayoutKind.Sequential)] public struct P { public int X,Y; }
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out R r);
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
  [DllImport("user32.dll")] public static extern bool GetCursorPos(out P p);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr h, IntPtr dc, uint flags);
  [DllImport("user32.dll")] public static extern void keybd_event(byte k, byte s, uint f, UIntPtr e);
  [DllImport("user32.dll")] public static extern void mouse_event(uint f, uint x, uint y, int d, UIntPtr e);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, IntPtr pid);
  [DllImport("user32.dll")] public static extern bool AttachThreadInput(uint a, uint b, bool attach);
  [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
  // SetForegroundWindow could not give focus back to the user's window, also
  // with joined input; SwitchToThisWindow can (tested 2026-10-19).
  [DllImport("user32.dll")] public static extern void SwitchToThisWindow(IntPtr h, bool alt);
  // Windows lets only the foreground thread give the foreground away, so this
  // thread joins the input of the current foreground window for the switch.
  public static void Front(IntPtr target) {
    uint me = GetCurrentThreadId();
    uint fg = GetWindowThreadProcessId(GetForegroundWindow(), IntPtr.Zero);
    bool joined = fg != 0 && fg != me && AttachThreadInput(me, fg, true);
    SetForegroundWindow(target);
    if (joined) { AttachThreadInput(me, fg, false); }
  }
}
'@
[PdxWin]::SetProcessDPIAware() | Out-Null
$h = (Get-Process eu5).MainWindowHandle; $r = New-Object PdxWin+R
[PdxWin]::GetWindowRect($h, [ref]$r) | Out-Null
$w = $r.Ri - $r.L; $ht = $r.B - $r.T

function Save-Screen([string]$Out) {
  $bmp = New-Object System.Drawing.Bitmap $w, $ht
  $g = [System.Drawing.Graphics]::FromImage($bmp)
  $g.CopyFromScreen($r.L, $r.T, 0, 0, $bmp.Size)
  $g.Dispose(); $bmp.Save($Out, [System.Drawing.Imaging.ImageFormat]::Png); $bmp.Dispose()
}
"""

SHOT_PS1 = "param([string]$Out)\n" + WIN_PS1_HEADER + r"""
# PW_RENDERFULLCONTENT (2) reads a window that other windows cover. A window it
# cannot read comes back black, so a grid of 81 pixels decides.
$done = $false
if (-not [PdxWin]::IsIconic($h)) {
  $bmp = New-Object System.Drawing.Bitmap $w, $ht
  $g = [System.Drawing.Graphics]::FromImage($bmp); $dc = $g.GetHdc()
  $ok = [PdxWin]::PrintWindow($h, $dc, 2)
  $g.ReleaseHdc($dc); $g.Dispose()
  $lit = 0
  for ($i = 1; $i -lt 10; $i++) { for ($j = 1; $j -lt 10; $j++) {
    $c = $bmp.GetPixel([int]($w * $i / 10), [int]($ht * $j / 10))
    if ($c.R + $c.G + $c.B -gt 30) { $lit++ } } }
  if ($ok -and $lit -gt 5) { $bmp.Save($Out, [System.Drawing.Imaging.ImageFormat]::Png); $done = $true; "printwindow" }
  $bmp.Dispose()
}
if (-not $done) {
  Save-Screen $Out
  if ([PdxWin]::GetForegroundWindow() -eq $h) { "screen" } else { "screen-covered" }
}
"""

INPUT_PS1 = ('param([string]$Mode = "hover", [int]$X = -1, [int]$Y = -1, [int]$Steps = 0, '
             '[int]$Ctrl = 0, [int]$Shift = 0, [int]$Hold = 0, [string]$Shot = "", [int]$Keep = 0)\n'
             + WIN_PS1_HEADER + r"""
$cur = New-Object PdxWin+P; [PdxWin]::GetCursorPos([ref]$cur) | Out-Null
$fg = [PdxWin]::GetForegroundWindow()
if ($X -lt 0) { $X = [int]($w / 2); $Y = [int]($ht / 2) }
try {
  [PdxWin]::Front($h)
  # Two moves: the game shows a tooltip only after the cursor moves onto the widget.
  [PdxWin]::SetCursorPos($r.L + $X - 3, $r.T + $Y - 3) | Out-Null
  Start-Sleep -Milliseconds 100
  [PdxWin]::SetCursorPos($r.L + $X, $r.T + $Y) | Out-Null
  Start-Sleep -Milliseconds 150
  # Key down 0, key up 2. Ctrl 0x11, Shift 0x10.
  if ($Ctrl) { [PdxWin]::keybd_event(0x11, 0, 0, [UIntPtr]::Zero) }
  if ($Shift) { [PdxWin]::keybd_event(0x10, 0, 0, [UIntPtr]::Zero) }
  if ($Ctrl -or $Shift) { Start-Sleep -Milliseconds 100 }
  # Left button: down 0x0002, up 0x0004. Right button: down 0x0008, up 0x0010. Wheel 0x0800.
  switch ($Mode) {
    "left" {
      [PdxWin]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero); Start-Sleep -Milliseconds 80
      [PdxWin]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero) }
    "right" {
      [PdxWin]::mouse_event(0x0008, 0, 0, 0, [UIntPtr]::Zero); Start-Sleep -Milliseconds 80
      [PdxWin]::mouse_event(0x0010, 0, 0, 0, [UIntPtr]::Zero) }
    "wheel" {
      $d = if ($Steps -gt 0) { 120 } else { -120 }
      for ($i = 0; $i -lt [Math]::Abs($Steps); $i++) {
        [PdxWin]::mouse_event(0x0800, 0, 0, $d, [UIntPtr]::Zero); Start-Sleep -Milliseconds 120 } }
  }
  if ($Ctrl -or $Shift) { Start-Sleep -Milliseconds 100 }
  if ($Shift) { [PdxWin]::keybd_event(0x10, 0, 2, [UIntPtr]::Zero) }
  if ($Ctrl) { [PdxWin]::keybd_event(0x11, 0, 2, [UIntPtr]::Zero) }
  if ($Hold -gt 0) { Start-Sleep -Milliseconds $Hold }
  if ($Shot) { Save-Screen $Shot }
} finally {
  # Give the cursor and the foreground window back.
  if (-not $Keep) {
    [PdxWin]::SetCursorPos($cur.X, $cur.Y) | Out-Null
    if ($fg -ne [IntPtr]::Zero -and $fg -ne $h) { [PdxWin]::SwitchToThisWindow($fg, $true) }
  }
}
""")


def to_win(path: Path) -> str:
    return subprocess.run(["wslpath", "-w", str(path)], capture_output=True, text=True).stdout.strip()


def run_ps1(name: str, text: str, args: list[str], what: str) -> str:
    """Write the script to WIN_TEMP when it changed, run it, return its output."""
    require_running()
    WIN_TEMP.mkdir(parents=True, exist_ok=True)
    ps1 = WIN_TEMP / name
    if read_text(ps1) != text:
        ps1.write_text(text, encoding="utf-8")
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", to_win(ps1)] + args,
        capture_output=True, text=True, cwd="/mnt/c")
    if proc.returncode:
        raise GameError(f"{what} failed: " + (proc.stderr or proc.stdout).strip()[:400])
    return proc.stdout


def new_shot_path() -> Path:
    WIN_TEMP.mkdir(parents=True, exist_ok=True)
    return WIN_TEMP / f"shot_{time.strftime('%Y%m%d_%H%M%S')}.png"


def shrink(out: Path, max_width: int | None) -> Path:
    if max_width:
        try:
            from PIL import Image
            im = Image.open(out)
            if im.width > max_width:
                im.thumbnail((max_width, max_width * 4))
                im.save(out)
        except ImportError:
            pass
    return out


def screenshot(max_width: int | None) -> Path:
    """Capture the game window. Covered windows work through PrintWindow; a
    window PrintWindow cannot read is copied from the screen, with a warning
    when other windows cover it."""
    out = new_shot_path()
    method = run_ps1("shot.ps1", SHOT_PS1, ["-Out", to_win(out)], "screenshot").strip()
    if not out.exists():
        raise GameError("screenshot failed: no image")
    if method.endswith("screen-covered"):
        print("warning: the game window is not in front and PrintWindow could not read it, "
              "so the shot shows what covers it", file=sys.stderr)
    return shrink(out, max_width)


def send_input(mode: str, x: int = -1, y: int = -1, steps: int = 0, ctrl: bool = False,
               shift: bool = False, hold: float = 0.0, shot: bool = False, keep: bool = False,
               max_width: int | None = None) -> Path | None:
    """Real mouse input at (x, y) in window pixels (the pixels of a full-size
    screenshot; -1 is the centre). mode: hover, left, right or wheel. The cursor
    and the foreground window go back to the user afterwards, unless keep. With
    shot, the screenshot is taken after hold seconds, before they go back."""
    out = new_shot_path() if shot else None
    args = ["-Mode", mode, "-X", str(x), "-Y", str(y), "-Steps", str(steps),
            "-Ctrl", "1" if ctrl else "0", "-Shift", "1" if shift else "0",
            "-Hold", str(int(hold * 1000)), "-Keep", "1" if keep else "0"]
    if out:
        args += ["-Shot", to_win(out)]
    run_ps1("input.ps1", INPUT_PS1, args, mode)
    if out:
        if not out.exists():
            raise GameError(f"{mode}: the screenshot failed")
        return shrink(out, max_width)
    return None


def hover(x: int, y: int, wait: float, shot: bool = True, keep: bool = False,
          max_width: int | None = None) -> Path | None:
    """Move the cursor to (x, y), wait for the tooltip and capture it."""
    return send_input("hover", x, y, hold=wait, shot=shot, keep=keep, max_width=max_width)


def click(x: int, y: int, right: bool, ctrl: bool = False, shift: bool = False, wait: float = 0.5,
          shot: bool = False, keep: bool = False, max_width: int | None = None) -> Path | None:
    """Click at (x, y) in window pixels, with Ctrl or Shift held when asked."""
    return send_input("right" if right else "left", x, y, ctrl=ctrl, shift=shift, hold=wait,
                      shot=shot, keep=keep, max_width=max_width)


def zoom(steps: int):
    """Scroll the mouse wheel over the centre of the game window. Positive steps zoom in."""
    send_input("wheel", steps=steps)


# ---------------------------------------------------------------- playsets
# The game reads playsets.json and continue_game.json at start. Each function
# looks up USER_DIR when it runs, so a test can point it at a copy.
WORKSHOP_APP_ID = "3450310"
CONTINUE_DESC = "Save description not implemented"


def playsets_path() -> Path:
    return USER_DIR / "playsets.json"


def continue_path() -> Path:
    return USER_DIR / "continue_game.json"


def workshop_dir() -> Path:
    """The Steam workshop folder of the game. PDX_WORKSHOP_DIR overrides it."""
    if os.environ.get("PDX_WORKSHOP_DIR"):
        return Path(os.environ["PDX_WORKSHOP_DIR"])
    # GAME_BIN is <library>/steamapps/common/<game>/binaries
    return GAME_BIN.parents[2] / "workshop" / "content" / WORKSHOP_APP_ID


def load_playsets() -> dict:
    try:
        return json.loads(playsets_path().read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise GameError(f"no playsets.json in {USER_DIR}")


def write_playsets(data: dict) -> None:
    # The game writes the file without a BOM. A rename keeps a half-written file away from the game.
    path = playsets_path()
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent="\t", ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def playset_names(data: dict) -> list[str]:
    return [ps.get("name", "") for ps in data.get("playsets", [])]


def find_playset(data: dict, name: str) -> dict:
    """The playset with this name. An exact match wins over a case-insensitive one."""
    sets = data.get("playsets", [])
    for ps in sets:
        if ps.get("name") == name:
            return ps
    folded = [ps for ps in sets if ps.get("name", "").lower() == name.lower()]
    if len(folded) == 1:
        return folded[0]
    raise GameError(f"no playset named {name!r}. Known playsets:\n  "
                    + "\n  ".join(playset_names(data)))


def active_playset(data: dict) -> dict | None:
    return next((ps for ps in data.get("playsets", []) if ps.get("isActive")), None)


def set_active_playset(data: dict, name: str) -> str:
    """Make one playset the only active one. Returns its exact name.
    The active entry has "name" first and "isActive" second; the other keys keep their order."""
    target = find_playset(data, name)
    sets = data.get("playsets", [])
    for i, ps in enumerate(sets):
        if ps is target:
            rest = {k: v for k, v in ps.items() if k not in ("name", "isActive")}
            sets[i] = {"name": ps.get("name"), "isActive": True, **rest}
        else:
            ps.pop("isActive", None)
    return target.get("name")


def mod_display_name(path: str) -> str:
    """The name in the mod's .metadata/metadata.json, else the folder name."""
    folder = win_to_wsl(path.rstrip("/\\"))
    try:
        meta = json.loads((folder / ".metadata" / "metadata.json").read_text(encoding="utf-8-sig"))
        if meta.get("name"):
            return meta["name"]
    except (OSError, ValueError):
        pass
    return folder.name


def game_mod_path(folder: Path) -> str:
    """The playsets.json form of a folder: a drive path with '/' and a trailing '/'."""
    m = re.match(r"^/mnt/([a-z])/(.*)$", str(folder))
    text = f"{m.group(1).upper()}:/{m.group(2)}" if m else str(folder)
    return text.rstrip("/") + "/"


def same_mod_path(a: str, b: str) -> bool:
    def norm(p):
        return p.replace("\\", "/").rstrip("/").lower()
    return norm(a) == norm(b)


def resolve_mod(spec: str) -> str:
    """Turn a mod path or name into its playsets.json path. A name matches the
    folder name, the metadata name or the metadata id of a local or workshop mod."""
    if "/" in spec or "\\" in spec:
        folder = win_to_wsl(spec.rstrip("/\\"))
        if not folder.is_dir():
            raise GameError(f"mod folder not found: {spec}")
        return game_mod_path(folder)
    found = []
    for root in (USER_DIR / "mod", workshop_dir()):
        try:
            folders = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError:
            continue
        for folder in folders:
            keys = {folder.name.lower()}
            try:
                meta = json.loads((folder / ".metadata" / "metadata.json").read_text(encoding="utf-8-sig"))
                keys |= {str(meta.get("name", "")).lower(), str(meta.get("id", "")).lower()}
            except (OSError, ValueError):
                pass
            if spec.lower() in keys:
                found.append(folder)
    if not found:
        raise GameError(f"no local or workshop mod has the folder name, name or id {spec!r}")
    if len(found) > 1:
        raise GameError(f"{spec!r} matches more than one mod; pass a path:\n  "
                        + "\n  ".join(str(p) for p in found))
    return game_mod_path(found[0])


def playset_mod_index(ps: dict, spec: str) -> int:
    """The index of the playset mod that the path or name names."""
    mods = ps.get("orderedListMods", [])
    if "/" in spec or "\\" in spec:
        hits = [i for i, m in enumerate(mods) if same_mod_path(m.get("path", ""), spec)]
    else:
        hits = [i for i, m in enumerate(mods)
                if spec.lower() in (win_to_wsl(m.get("path", "").rstrip("/")).name.lower(),
                                    mod_display_name(m.get("path", "")).lower())]
    if len(hits) != 1:
        listed = "\n  ".join(f"{mod_display_name(m.get('path', ''))}: {m.get('path')}" for m in mods)
        raise GameError(f"{spec!r} matches {len(hits)} mods of playset {ps.get('name')!r}. Its mods:\n  " + listed)
    return hits[0]


def set_dlc(ps: dict, dlc_id: str, enabled: bool) -> None:
    for d in ps.get("DLC", []):
        if d.get("paradoxAppId") == dlc_id:
            d["isEnabled"] = enabled
            return
    raise GameError(f"playset {ps.get('name')!r} has no DLC {dlc_id!r}. Its DLC ids:\n  "
                    + "\n  ".join(d.get("paradoxAppId", "") for d in ps.get("DLC", [])))


def refuse_while_running(what: str) -> None:
    # The game reads these files at start and can write them back, so a change while it runs is lost.
    if game_pid():
        raise GameError(f"the game is running; {what} needs a stopped game")


def read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def push_playset(state: dict) -> dict:
    """Put the active playset name and the continue_game.json text on the stack in the state."""
    active = active_playset(load_playsets())
    raw = read_bytes(continue_path())
    entry = {"playset": active.get("name") if active else None,
             "continue_game": raw.decode("utf-8", errors="surrogateescape") if raw is not None else None,
             "time": time.time()}
    state.setdefault("playset_stack", []).append(entry)
    return entry


def pop_playset(state: dict) -> dict:
    """Restore the newest stack entry and drop it. The entry stays when its playset no longer exists."""
    stack = state.get("playset_stack", [])
    if not stack:
        raise GameError("the playset stack is empty")
    entry = stack[-1]
    data = load_playsets()
    if entry["playset"] is not None:
        set_active_playset(data, entry["playset"])
        write_playsets(data)
    if entry["continue_game"] is None:
        continue_path().unlink(missing_ok=True)
    else:
        continue_path().write_bytes(entry["continue_game"].encode("utf-8", errors="surrogateescape"))
    stack.pop()
    return entry


def switch_playset(name: str, state: dict) -> None:
    """Push the current state, then make the playset active. The caller checks that the game is stopped."""
    data = load_playsets()
    find_playset(data, name)
    entry = push_playset(state)
    exact = set_active_playset(data, name)
    write_playsets(data)
    print(f"active playset: {exact} (was {entry['playset']}). "
          "`pdx-game playset pop` restores the previous playset and continue_game.json", flush=True)


def continue_game_text(title: str, date: str, version: str) -> str:
    """continue_game.json as the game writes it: tab-indented, a tab after each colon."""
    rows = [("title", title), ("desc", CONTINUE_DESC), ("date", date), ("rawGameVersion", version)]
    body = ",\n".join(f"\t{json.dumps(k)}:\t{json.dumps(v, ensure_ascii=False)}" for k, v in rows)
    return "{\n" + body + "\n}\n"


def cmd_playset_list(args, state):
    data = load_playsets()
    for ps in data.get("playsets", []):
        mark = "*" if ps.get("isActive") else " "
        print(f"{mark} {ps.get('name')}" + (" (active)" if ps.get("isActive") else ""))
        mods = [mod_display_name(m["path"]) for m in ps.get("orderedListMods", [])
                if m.get("isEnabled", True) and m.get("path")]
        dlc = [d["paradoxAppId"] for d in ps.get("DLC", []) if d.get("isEnabled") and d.get("paradoxAppId")]
        print("    mods: " + (", ".join(mods) if mods else "none"))
        print("    dlc:  " + (", ".join(dlc) if dlc else "none"))
    stack = state.get("playset_stack", [])
    if stack:
        print(f"stack: {len(stack)} entr{'y' if len(stack) == 1 else 'ies'}, newest {stack[-1]['playset']}")


def cmd_playset_activate(args, state):
    refuse_while_running("playset activate")
    data = load_playsets()
    old = active_playset(data)
    exact = set_active_playset(data, args.name)
    write_playsets(data)
    print(f"active playset: {exact} (was {old.get('name') if old else 'none'})")


def cmd_playset_push(args, state):
    refuse_while_running("playset push")
    entry = push_playset(state)
    print(f"pushed playset {entry['playset']} and continue_game.json; "
          f"stack depth {len(state['playset_stack'])}")


def cmd_playset_pop(args, state):
    refuse_while_running("playset pop")
    entry = pop_playset(state)
    title = "none"
    if entry["continue_game"]:
        try:
            title = json.loads(entry["continue_game"]).get("title", "?")
        except ValueError:
            title = "?"
    print(f"restored playset {entry['playset']} and continue_game.json (title {title}); "
          f"stack depth {len(state.get('playset_stack', []))}")


def cmd_playset_create(args, state):
    refuse_while_running("playset create")
    data = load_playsets()
    if any(n.lower() == args.name.lower() for n in playset_names(data)):
        raise GameError(f"a playset named {args.name!r} exists")
    source = find_playset(data, args.source)
    rest = {k: v for k, v in source.items() if k not in ("name", "isActive")}
    new = json.loads(json.dumps({"name": args.name, **rest}))
    for dlc_id in args.dlc_on:
        set_dlc(new, dlc_id, True)
    for dlc_id in args.dlc_off:
        set_dlc(new, dlc_id, False)
    mods = new.setdefault("orderedListMods", [])
    for spec in args.remove_mod:
        mods.pop(playset_mod_index(new, spec))
    for spec in args.add_mod:
        path = resolve_mod(spec)
        hit = next((m for m in mods if same_mod_path(m.get("path", ""), path)), None)
        if hit:
            hit["isEnabled"] = True
        else:
            mods.append({"path": path, "isEnabled": True})
    data.setdefault("playsets", []).append(new)
    write_playsets(data)
    print(f"created playset {args.name} from {source.get('name')} (not active)")
    print("    mods: " + ", ".join(mod_display_name(m["path"]) for m in mods if m.get("isEnabled", True)))
    print("    dlc:  " + ", ".join(d["paradoxAppId"] for d in new.get("DLC", []) if d.get("isEnabled")))


def game_start_refusal(what: str, args, command: str = "") -> str:
    """Why launch or load cannot start the game now, or "". main runs it before it starts the job, and the
    command runs it again when it starts, so a chain step sees the game as a quit step before it left it.
    what: launch or load. command: the command line for the hint (default: the bare command)."""
    if not args.approved:
        return f"{what} needs --approved. Ask the user first, then pass it."
    pid = game_pid()
    if pid:
        command = command or ("launch --approved" if what == "launch" else f"load {shlex.quote(args.save)} --approved")
        return (f"the game is already running (pid {pid}), and {what} needs a stopped game. "
                f"Quit it first, in one chain: pdx-game run \"quit --approved; {command}\"")
    return ""


def cmd_load(args, state):
    refusal = game_start_refusal("load", args)
    if refusal:
        raise GameError(refusal)
    if args.play and not args.observe:
        raise GameError("--play enters observer mode first and then takes the country; drop --no-observe")
    warn_save_folder()
    name = args.save[:-4] if args.save.endswith(".eu5") else args.save
    save = SAVE_DIR / f"{name}.eu5"
    if not save.is_file():
        raise GameError(f"no save {save}")
    if args.playset:
        switch_playset(args.playset, state)
    # The new file keeps the game version of the old one; the game writes the same value back.
    version = ""
    old = read_text(continue_path())
    if old:
        try:
            version = json.loads(old.lstrip("﻿")).get("rawGameVersion", "")
        except ValueError:
            pass
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(save.stat().st_mtime))
    continue_path().write_text(continue_game_text(name, stamp, version), encoding="utf-8")
    ensure_bridge(state)
    # An armed one-shot left from an old session must not fire in the loaded game
    cmd_gui = bridge_target(state) / CMD_GUI
    if read_text(cmd_gui) != "﻿" + CMD_IDLE_TEXT:
        write_bom(cmd_gui, CMD_IDLE_TEXT)
    print(f"loading {save.name} ({save.stat().st_size / 1e6:.0f} MB) with bridge in mod '{state['target']}'",
          flush=True)
    start_game(LAUNCH_ARGS + ["-continuelastsave"], args.timeout, state)
    # -continuelastsave opens the lobby on a save with no player country. With --observe the lobby copy turns
    # Observe on (only when it is off) before Start; without it, Start takes the save's preselected country.
    in_game = player_in_game(state)
    if not in_game:
        press_lobby_start(state, observe=args.observe)
    # The game runs at the default speed 3 once the lobby closes; hold it before anything else
    set_pause_wish("agent_want_pause", 30, state)
    if args.observe:
        if in_game:
            # No lobby, so no Observe button: the console command enters observer mode
            run_console(["observe"], 60, state)
            print("entered observer mode", flush=True)
        else:
            print("entered observer mode (lobby Observe)", flush=True)
    if args.play:
        # An observer save has no country to preselect in the lobby, so the console command
        # `tag` takes the country after the start (eu5.exe 1.4.9 registers it at 0x1498315a6).
        tag = args.play.upper()
        run_console([f"tag {tag}"], 60, state)
        _, lines, _ = run_effect(f'if = {{ limit = {{ c:{tag} = {{ is_ai = no }} }} debug_log = "AGENT_PLAYING" }}',
                                 30, state)
        if not any("AGENT_PLAYING" in ln for ln in lines):
            raise GameError(f"the console command `tag {tag}` did not make {tag} the player country")
        print(f"playing as {tag}", flush=True)
    if (args.play or not args.observe) and not getattr(args, "keep_popups", False):
        set_auto_popups(True, state)
    # The engine repeats its variable warnings after every command that follows; silence them first.
    quiet_warnings(state)
    set_pause_wish("agent_want_pause", 30, state)
    d1 = run_effect("", 30, state)[0]
    time.sleep(4)
    d2 = run_effect("", 30, state)[0]
    print(f"paused at {d2}" if d1 == d2 else f"WARNING: pause did not hold ({d1} -> {d2})")
    run_gui_calls([f"[OnSetGameSpeed('(int32){args.speed}')]"], 30, state)
    print(f"speed set to {args.speed}", flush=True)


# ---------------------------------------------------------------- CLI handlers
def cmd_status(args, state):
    # status takes no lock, so it answers while a long command waits on the game
    p = probe()
    print(f"game: {probe_text(p)}")
    holder = lock_holder()
    print(f"lock: {'held by ' + holder if holder else 'free'}")
    print(f"ping: {ping_rule_text(ping_settings())}")
    try:
        change = json.loads(liveness_file().read_text())
    except (FileNotFoundError, ValueError):
        change = {}
    if change and change.get("pid") == p.pid:
        print(f"liveness: last change {(time.time() - change['time']) / 60:.0f} min ago: {change['text']}")
    if state.get("asleep"):
        ago = (time.time() - state["asleep"]) / 60
        print(f"bridge: asleep for {ago:.0f} min in mod '{state.get('target')}'; "
              "the next command that needs it wakes it")
    else:
        try:
            target = bridge_target(state)
            ok = all(read_text(target / r) == "\ufeff" + t
                     for r, t in ((BRIDGE_GUI, BRIDGE_TEXT), (REGISTRY, REGISTRY_TEXT)))
            found = bridge_version(read_text(target / BRIDGE_GUI))
            print(f"bridge: {'present' if ok else 'missing or changed'} in mod '{target.name}' "
                  f"(file v{found}, this pdx-game v{BRIDGE_VERSION})")
            print(f"poll: every {effective_poll(state)} s, the game was last told "
                  f"{state['poll'].get('applied', DEFAULT_POLL)} s")
        except GameError as e:
            print(f"bridge: {e}")
    wish = state.get("wish")
    if wish:
        print(f"last wish: {wish['want']}, {(time.time() - wish['time']) / 60:.0f} min ago")
    launches = state.get("launches", [])
    if launches:
        ago = time.time() - launches[-1]
        print(f"last launch: {ago / 60:.0f} min ago ({len(launches)} recorded)")


def probe_text(p: Probe) -> str:
    if p.state == "not-running":
        return "not running" + (f"; newest crash folder {p.crash_folder}" if p.crash_folder else "")
    parts = [f"{p.state}, pid {p.pid}" if p.pid else p.state]
    if p.cpu_seconds is not None:
        parts.append(f"CPU time {p.cpu_seconds} s")
    if p.log_age is not None:
        parts.append(f"debug.log last changed {p.log_age:.0f} s ago")
    if p.crash_reporter:
        parts.append(f"{CRASH_REPORTER} is open; newest crash folder {p.crash_folder}")
    return ", ".join(parts)


class AckScan:
    """Finds the log time of the last bridge ack in what debug.log gains. Reads only new bytes."""

    START = 8 << 20  # the first read looks at the last 8 MB only
    ACK = re.compile(rb"\[(\d\d:\d\d:\d\d)\]\[[^\]]*\]: [^\n]*AGENT_C?ACK ")

    def __init__(self, path: Path):
        self.path = path
        self.offset = max(0, self._size() - self.START)
        self.last = ""

    def _size(self) -> int:
        try:
            return self.path.stat().st_size
        except FileNotFoundError:
            return 0

    def poll(self) -> str:
        size = self._size()
        if size < self.offset:
            self.offset = 0  # a new game session started the log again
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                while data := f.read(1 << 22):
                    # Stop at the last full line, so a line cut between two reads is read whole next time
                    cut = (data.rfind(b"\n") + 1 if len(data) == 1 << 22 else 0) or len(data)
                    found = self.ACK.findall(data[:cut])
                    if found:
                        self.last = found[-1].decode()
                    self.offset += cut
                    f.seek(self.offset)
        except FileNotFoundError:
            pass
        return self.last


PROBE_FIELDS = ["time", "state", "responding", "cpu_seconds", "cpu_delta", "debug_log_size",
                "debug_log_age", "crash_reporter", "crash_folder", "last_ack"]


def cmd_probe(args, state):
    """One liveness reading, or one CSV row per interval. Uses no lock and no bridge."""
    acks = AckScan(DEBUG_LOG)
    if not args.watch:
        p = probe()
        print(f"game: {probe_text(p)}")
        print(f"last bridge ack: {acks.poll() or 'none in the last 8 MB of debug.log'}")
        return 0
    out = Path(args.out) if args.out else None
    if out and not out.exists():
        out.write_text(",".join(PROBE_FIELDS) + "\n")
    prev = None
    while True:
        p = probe()
        delta = (p.cpu_seconds - prev.cpu_seconds
                 if prev and p.cpu_seconds is not None and prev.cpu_seconds is not None else "")
        row = [time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(p.time)), p.state,
               "" if p.responding is None else int(p.responding),
               "" if p.cpu_seconds is None else p.cpu_seconds, delta, p.log_size,
               "" if p.log_age is None else f"{p.log_age:.1f}", int(p.crash_reporter),
               p.crash_folder, acks.poll()]
        line = ",".join(str(v) for v in row)
        if out:
            with open(out, "a") as f:
                f.write(line + "\n")
        else:
            print(line, flush=True)
        prev = p
        time.sleep(max(0.0, args.watch - (time.time() - p.time)))


def cmd_inject(args, state):
    repaired = ensure_bridge(state, args.mod)
    # A one-shot left armed means the game missed a reload. Writing the idle
    # text changes the file, so the game reloads it.
    cmd_gui = bridge_target(state) / CMD_GUI
    if read_text(cmd_gui) != "\ufeff" + CMD_IDLE_TEXT:
        write_bom(cmd_gui, CMD_IDLE_TEXT)
        repaired.append(CMD_GUI + " (reset to idle)")
    print(f"bridge in mod '{state['target']}': "
          + ("wrote " + ", ".join(repaired) if repaired else "already current"))
    if repaired and game_pid():
        print("note: a game that started without the bridge needs one restart to load it")


def cmd_remove(args, state):
    target = state.get("target")
    if not target:
        print("no bridge recorded")
        return
    removed = remove_bridge_files(USER_DIR / "mod" / target)
    write_bom(CMD_FILE, NOOP_TEXT)
    state.pop("target", None)
    state.pop("asleep", None)
    print(f"removed from '{target}': " + (", ".join(removed) if removed else "nothing"))


def cmd_watch(args, state):
    end = time.time() + args.duration
    print(f"watching the bridge for {args.duration:.0f} s", flush=True)
    while time.time() < end:
        with CommandLock():
            # Read the state again: another command can put the bridge to sleep
            state = load_state()
            repaired = [] if state.get("asleep") else ensure_bridge(state)
            save_state(state)
        if repaired:
            print(time.strftime("%H:%M:%S"), "re-injected", ", ".join(repaired), flush=True)
        time.sleep(2)


def dev_mod_root() -> Path | None:
    """The mod folder (it holds .metadata) that contains the working directory."""
    p = Path.cwd().resolve()
    while not (p / ".metadata").is_dir():
        if p.parent == p:
            return None
        p = p.parent
    return p


def lint_gate():
    """Run pdx-lint on the dev mod that holds the working directory. A launch
    takes several minutes, so a lint failure stops it before the game starts."""
    p = dev_mod_root()
    if p is None:
        print("lint skipped: the working directory is not inside a mod", flush=True)
        return
    if not shutil.which("pdx-lint"):
        raise GameError("pdx-lint is not on PATH. Pass --no-lint to launch without it.")
    proc = subprocess.run(["pdx-lint", str(p)], capture_output=True, text=True)
    if proc.returncode != 0:
        raise GameError(f"{proc.stdout.rstrip()}\nlaunch blocked by lint errors. Pass --no-lint to skip.")
    print(f"lint passed: {p.name}", flush=True)


EU5_APP_ID = "3450310"


def steam_exe() -> Path | None:
    """steam.exe of the Steam library that holds the game (<steam>/steamapps/common/<game>/binaries)."""
    exe = GAME_BIN.parent.parent.parent.parent / "steam.exe"
    return exe if exe.is_file() else None


def launch_command(argv: list[str]) -> list[str]:
    """Start the game through Steam when the game sits in a Steam library. A direct start of eu5.exe
    does not initialize Steam: the game then cannot verify the DLC that the store backend checks
    (Sacred Sites, Fate of the Phoenix) and turns them off in every playset in playsets.json.
    Steam adds the game's own launch options in front of argv."""
    exe = steam_exe()
    if exe is None:
        return ["cmd.exe", "/c", "start", "", "/D", to_win(GAME_BIN), "eu5.exe", *argv]
    return ["cmd.exe", "/c", "start", "", to_win(exe), "-applaunch", EU5_APP_ID, *argv]


def start_game(argv: list[str], timeout: float, state: dict) -> str:
    """Start eu5.exe with argv, record the launch and wait for the bridge to ack.
    Returns the game date of the ack."""
    if tasklist_rows(CRASH_REPORTER):
        # Steam does not start the game while the reporter of the last crash is open
        raise GameError(f"{CRASH_REPORTER} is still open from a crash. Close it, then launch again")
    cid = new_id()
    token = f"AGENT_ACK {cid} "
    write_bom(CMD_FILE,
              "if = {\n"
              f"\tlimit = {{ NOT = {{ has_global_variable = agent_cmd_{cid} }} }}\n"
              f"\tset_global_variable = {{ name = agent_cmd_{cid} value = yes }}\n"
              f"\t{run_once_guard(state, 'cmd_guard', f'agent_cmd_{cid}')}"
              # A save keeps the globals: a save made at a slow tier would load at that tier
              + "".join("\t" + ln + "\n" for ln in poll_effect(DEFAULT_POLL).splitlines())
              + f'\tdebug_log = "AGENT_ACK {cid} [GetDateString] {PADDING}"\n'
              "}\n")
    dtail = LogTail(DEBUG_LOG)
    subprocess.run(launch_command(argv), cwd="/mnt/c", capture_output=True)
    launches = [t for t in state.get("launches", []) if time.time() - t < 86400]
    launches.append(time.time())
    state["launches"] = launches
    # The ack effect below clears the tier variables a save may carry, so the game polls at the default tier.
    # The base goes back to the default too; the requests of running commands stay and apply at their next step.
    state["poll"] = {"requests": state.get("poll", {}).get("requests", {})}
    save_state(state)
    t0 = time.time()
    print(f"launched with {' '.join(argv)}; waiting for the bridge", flush=True)
    # Right after a quit, Steam can take more than a minute to start eu5.exe again.
    # On 2026-11-24 one check after 5 s failed three loads whose games did start.
    while not game_pid():
        if time.time() - t0 > GAME_START_WAIT:
            raise GameError(f"eu5.exe did not start within {GAME_START_WAIT} s")
        time.sleep(2)
    try:
        text = wait_for(dtail, token, timeout)
    finally:
        write_bom(CMD_FILE, NOOP_TEXT)
    date = parse_ack(text, token)
    print(f"bridge up after {time.time() - t0:.0f} s, date {date}", flush=True)
    return date


def player_in_game(state: dict) -> bool:
    """True when a player country exists, so the game started without a lobby.
    Since the 1.4.1 patch (2026-10-13) -play=<TAG> starts the game directly as that country;
    before, it opened the lobby first. A lobby has no player country yet."""
    _, lines, _ = run_effect('if = { limit = { any_country = { is_ai = no } } debug_log = "AGENT_IN_GAME" }',
                             30, state)
    return any("AGENT_IN_GAME" in ln for ln in lines)


def press_lobby_start(state: dict, observe: bool = False) -> None:
    """Press the single-player Start button through a copy of the lobby file, and wait for the
    lobby-closed ack. A new game (-play) and a loaded save (-continuelastsave) both open the lobby.
    With observe, the copy turns Observe on first, and Start enters observer mode."""
    lobby = bridge_target(state) / LOBBY_GUI
    t1 = time.time()
    lobby_text = lobby_start_text(LOBBY_OBSERVE_CALLS if observe else LOBBY_START_CALLS, observe)
    lid = new_id()
    write_bom(LOBBY_MARK_FILE, f'debug_log = "AGENT_LOBBY {lid} {PADDING}"\n')
    for key in LOBBY_SCREENS:
        write_bom(lobby_screen_file(key), f'debug_log = "AGENT_LOBBY_SCREEN {lid} {key} {PADDING}"\n')
    ltail = LogTail(DEBUG_LOG)
    write_bom(lobby, lobby_text)
    try:
        wait_for_lobby_reload(ltail, f"AGENT_LOBBY {lid} ", lobby, lobby_text)
        run_oneshot(lobby_closed_ack_text, 120, state, ack_file=LOBBY_ACK_FILE, check=lobby_stuck_check(lid))
    finally:
        lobby.unlink(missing_ok=True)
        write_bom(LOBBY_MARK_FILE, NOOP_TEXT)
        for key in LOBBY_SCREENS:
            write_bom(lobby_screen_file(key), NOOP_TEXT)
    print(f"lobby closed after {time.time() - t1:.0f} s", flush=True)


def cmd_launch(args, state):
    refusal = game_start_refusal("launch", args)
    if refusal:
        raise GameError(refusal)
    warn_save_folder()
    if not args.no_lint:
        lint_gate()
    launches = [t for t in state.get("launches", []) if time.time() - t < 86400]
    if launches and time.time() - launches[-1] < LAUNCH_COOLDOWN and not args.reason:
        mins = (time.time() - launches[-1]) / 60
        raise GameError(
            f"last launch was {mins:.0f} min ago. Prefer console commands, effects and "
            "hot reload over restarts. Pass --reason to launch anyway.")
    if args.playset:
        switch_playset(args.playset, state)
    ensure_bridge(state)
    # -observe starts a hands-off mode that overrides pause, also a manual click.
    # The lobby route enters the same observer mode as the Observe button.
    # --play TAG plays that country: the same lobby route, but no observer mode afterwards.
    lobby_args = [f"-play={args.play.upper()}"] if args.play else LOBBY_ARGS
    argv = LAUNCH_ARGS + (["-observe"] if args.observe_flag else lobby_args)
    start_game(argv, args.timeout, state)
    if args.observe_flag:
        if not args.running:
            print("WARNING: pause does not hold under -observe; the game keeps running")
        return
    if player_in_game(state):
        print("no lobby: the game started as the -play country", flush=True)
    else:
        press_lobby_start(state)
    # The game runs at the default speed 3 once the lobby closes; hold it before anything else
    set_pause_wish("agent_want_pause", 30, state)
    if args.play:
        print(f"playing as {args.play.upper()}", flush=True)
        if not getattr(args, "keep_popups", False):
            set_auto_popups(True, state)
    else:
        run_console(["observe"], 60, state)
        print("entered observer mode", flush=True)
    # The engine repeats its variable warnings after every command that follows. The first bridge
    # command of this game already silenced them (quiet_once); this call only covers a failure there.
    quiet_once(require_running(), state)
    # The speed goes first, so the game never runs at the default speed 3
    run_gui_calls([f"[OnSetGameSpeed('(int32){args.speed}')]"], 30, state)
    # The date is frozen in the lobby too, so only a moving date proves the start.
    start = script_date(state)
    if args.running:
        set_pause_wish("agent_want_unpause", 30, state)
    else:
        # The run-to timer pauses on the next day, so the start moves by one day at any speed
        arm_run_to(1, state)
    deadline, last = time.time() + 60, None
    while True:
        time.sleep(1)
        now = script_date(state)
        moved = day_number(*now) > day_number(*start)
        if moved and (args.running or now == last):
            break
        if time.time() > deadline:
            raise GameError("the date did not move after unpause ({}-{:02d}-{:02d}); take a screenshot".format(*now))
        last = now
    shown = "{}-{:02d}-{:02d}".format(*now)
    kind = f"played game ({args.play.upper()})" if args.play else "observer game"
    if args.running:
        print(f"{kind} running at {shown}", flush=True)
        return
    set_pause_wish("agent_want_pause", 30, state)
    run_gui_calls([f"[OnSetGameSpeed('(int32){args.speed}')]"], 30, state)
    print(f"{kind} started; paused at {shown}, speed {args.speed}", flush=True)


def set_auto_popups(on: bool, state: dict) -> None:
    """Switch the popup auto-answer of the bridge copies on or off. The switch is a global variable, so it
    lives in the game and in its saves, and needs no reload."""
    body = (f"set_global_variable = {{ name = {AUTO_POPUPS_GLOBAL} value = yes }}" if on
            else f"remove_global_variable = {AUTO_POPUPS_GLOBAL}")
    run_effect(body, 30, state)
    print("popups: auto-answered (events take the default option, messages OK, peace and loan offers declined)"
          if on else "popups: left for the player", flush=True)


def cmd_popups(args, state):
    target = bridge_target(state)
    if args.mode == "status":
        _, lines, _ = run_effect(f'if = {{ limit = {{ has_global_variable = {AUTO_POPUPS_GLOBAL} }} '
                                 f'debug_log = "AGENT_POPUPS on" }}', 30, state)
        on = any("AGENT_POPUPS on" in ln for ln in lines)
        copies = [rel for rel in POPUP_GUIS if is_popup_copy(target / rel)]
        print(f"popups: {'auto-answered' if on else 'left for the player'}; "
              f"hooked files in mod '{target.name}': {', '.join(copies) if copies else 'none'}")
        return
    set_auto_popups(args.mode == "on", state)


def quit_sleeps_bridge(state: dict) -> None:
    """Sleep the bridge when no game runs. The next game then starts without
    the poll; `launch` writes the bridge back before it starts the game."""
    if state.get("target") and not state.get("asleep"):
        sleep_bridge(state)


def cmd_quit(args, state):
    if not args.approved:
        raise GameError("quit needs --approved. Ask the user first, then pass it.")
    pid = game_pid()
    write_bom(CMD_FILE, NOOP_TEXT)
    if not pid:
        quit_sleeps_bridge(state)
        print("the game is not running")
        return
    subprocess.run(["taskkill.exe", "/F", "/PID", str(pid)], capture_output=True, cwd="/mnt/c")
    for _ in range(20):
        if not game_pid():
            quit_sleeps_bridge(state)
            print(f"game stopped (pid {pid})")
            return
        time.sleep(0.5)
    raise GameError(f"pid {pid} is still running")


def print_effect_result(date, out, errors, decode_markup=False):
    print(f"ok, game date {date}")
    if decode_markup:
        out = [d for ln in out for d in markup.decode_line(ln)]
    for ln in out:
        print("  " + ln)
    if errors:
        print("error.log:")
        for ln in errors[:40]:
            print("  " + ln)


def missing_effect_file(script: str) -> None:
    """Raise GameError when script looks like a file name but no such file exists. Without this check the
    file name ran as effect text and gave only an error.log line."""
    if re.fullmatch(r"[^{}=\"'\n]+\.txt", script.strip()) and not Path(script.strip()).is_file():
        raise GameError(f"there is no effect file '{script}' (a relative path starts at {os.getcwd()})")


def cmd_effect(args, state):
    def is_file(text):
        try:
            return Path(text).is_file()
        except OSError:          # effect text longer than a path may be
            return False
    missing_effect_file(args.script)
    body = sys.stdin.read() if args.script == "-" else (
        Path(args.script).read_text(encoding="utf-8-sig") if is_file(args.script)
        else args.script)
    print_effect_result(*run_effect(body, args.timeout, state), decode_markup=args.decode)


# After each console run that carries effects, the engine checks variable use again and logs every
# "used but never set" and "set but never used" warning again, each with its "Possible match" lines.
# A name that a never-run branch sets and reads drops out of that check for the rest of the session.
WARNING_RE = re.compile(r"(Variable|Flag) '([A-Za-z0-9_.]+)' is (?:used but is never set|set but is never used)")
FLAG_TOUCH_VAR = "agent_flag_touch"


def warned_names(text: str) -> tuple[set[str], set[str]]:
    """(variables, flags) that the error log warns about."""
    variables, flags = set(), set()
    for kind, name in WARNING_RE.findall(text):
        (flags if kind == "Flag" else variables).add(name)
    return variables, flags


def names_in_mod(names: set[str], mod: Path | None) -> set[str]:
    """The names that the mod's own script uses. Their warnings stay visible: they are the mod's to fix.
    A generated copy of a vanilla file (first line AUTO-GENERATED) does not count: its names are vanilla's."""
    if mod is None or not names:
        return set()
    if (mod / ".git").exists():
        cmd = ["git", "-C", str(mod), "grep", "-l", "-w", "--untracked", "-I"]
        for n in sorted(names):
            cmd += ["-e", n]
        out = subprocess.run(cmd + ["--", "*.txt"], capture_output=True, text=True, errors="replace").stdout
        files = [mod / rel for rel in out.splitlines()]
    else:
        files = list(mod.rglob("*.txt"))
    pattern = re.compile(r"\b(" + "|".join(re.escape(n) for n in sorted(names)) + r")\b")
    found = set()
    for path in files:
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        if "AUTO-GENERATED" in text.split("\n", 1)[0]:
            continue
        found.update(pattern.findall(text))
    return found

def touch_text(variables: set[str], flags: set[str]) -> str:
    """A branch that never runs, but sets and reads each name."""
    reads = [f"\t\thas_variable = {v}" for v in sorted(variables)]
    sets = [f"\tset_variable = {v}" for v in sorted(variables)]
    if flags:
        reads.append(f"\t\thas_variable = {FLAG_TOUCH_VAR}")
        reads += [f"\t\tvar:{FLAG_TOUCH_VAR} = flag:{f}" for f in sorted(flags)]
        sets += [f"\tset_variable = {{ name = {FLAG_TOUCH_VAR} value = flag:{f} }}" for f in sorted(flags)]
    return "if = {\n\tlimit = {\n\t\talways = no\n" + "\n".join(reads) + "\n\t}\n" + "\n".join(sets) + "\n}\n"


def quiet_warnings(state: dict) -> None:
    """Silence the repeated variable warnings for names that the dev mod does not use."""
    try:
        log = ERROR_LOG.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        log = ""
    variables, flags = warned_names(log)
    keep = names_in_mod(variables | flags, dev_mod_root())
    variables, flags = variables - keep, flags - keep
    if variables or flags:
        run_effect(touch_text(variables, flags), 30, state)
    print(f"silenced {len(variables) + len(flags)} repeated variable warnings"
          + (f"; kept {len(keep)} that the mod uses: {', '.join(sorted(keep))}" if keep else ""), flush=True)


def quiet_once(pid: int, state: dict) -> None:
    """Run quiet_warnings once per game process. `launch` quiets its own game,
    but a game that the user started never got it, so every bridge command
    there logged the full warning lists again (2026-10-19)."""
    if state.get("quiet_pid") == pid:
        return
    state["quiet_pid"] = pid
    try:
        quiet_warnings(state)
    except GameError as e:
        print(f"pdx-game: could not silence the variable warnings: {e}", file=sys.stderr)


def cmd_quiet(args, state):
    quiet_warnings(state)


DISARM = "".join(f"if = {{ limit = {{ has_global_variable = {v} }} remove_global_variable = {v} }}\n"
                 for v in ("agent_pause_armed",))


def set_pause_wish(want: str, timeout: float, state: dict):
    drop = "agent_want_unpause" if want == "agent_want_pause" else "agent_want_pause"
    result = run_effect(
        DISARM
        + f"if = {{ limit = {{ has_global_variable = {drop} }} remove_global_variable = {drop} }}\n"
        f"set_global_variable = {want}", timeout, state)
    record_wish(state, want.replace("agent_want_", ""))
    return result


def cmd_pause(args, state):
    want = "agent_want_pause" if args.cmd == "pause" else "agent_want_unpause"
    date, _, errors = set_pause_wish(want, args.timeout, state)
    print(f"{args.cmd}d at {date}")
    if errors:
        print("error.log:\n  " + "\n  ".join(errors))


RELEASE_EFFECT = (DISARM
                  + "if = { limit = { has_global_variable = agent_want_pause } remove_global_variable = agent_want_pause }\n"
                  "if = { limit = { has_global_variable = agent_want_unpause } remove_global_variable = agent_want_unpause }")


def cmd_release(args, state):
    """Drop both pause wishes, so the bridge stops pressing pause and the
    player controls it again. pause/unpause/launch set a wish again. Then the
    bridge sleeps, unless --keep-bridge. `sleep` is the same command."""
    date, _, errors = run_effect(RELEASE_EFFECT, args.timeout, state)
    record_wish(state, "release")
    if getattr(args, "keep_bridge", False):
        print(f"released at {date}; the player controls pause")
    else:
        sleep_bridge(state)
        print(f"released at {date}; the player controls pause. The bridge sleeps; "
              "the next pdx-game command that needs it wakes it")
    if errors:
        print("error.log:\n  " + "\n  ".join(errors))


def cmd_wake(args, state):
    date, _, _ = run_effect("", args.timeout, state)
    print(f"bridge awake at {date}")


def cmd_speed(args, state):
    # The same GUI one-shot as `gui`, with its retried ack
    date, _ = run_gui_calls([f"[OnSetGameSpeed('(int32){args.speed}')]"], args.timeout, state)
    print(f"speed set to {args.speed} at {date}")


def cmd_date(args, state):
    date, _, _ = run_effect("", args.timeout, state)
    print(date)


def cmd_console(args, state):
    # Game time moves only through pause and unpause (user rule).
    if any(c.split()[0].lower() == "tick_day" for c in args.commands if c.split()):
        raise GameError("tick_day is not allowed: move game time with unpause/pause or run-to")
    date = run_console(args.commands, args.timeout, state)
    print(f"ran {len(args.commands)} command(s), game date {date}")


def save_game(name: str, timeout: float, state: dict, purpose: str = "", source: str = "save",
              keep: bool = False) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise GameError("save names may use letters, digits, '_' and '-' only")
    start = time.time()
    date = run_console([f"save {name}"], timeout, state)
    # The game writes <name>.eu5.tmp and renames it when done.
    p = SAVE_DIR / f"{name}.eu5"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            st = p.stat()
        except FileNotFoundError:
            st = None
        if st and st.st_mtime >= start - 2 and not p.with_name(p.name + ".tmp").exists():
            record_save(name, st.st_size, date, source, purpose, "keep" if keep else "delete")
            return f"saved at {date}: {p} ({st.st_size / 1e6:.1f} MB)"
        time.sleep(1)
    raise Timeout(f"{p} did not appear")


def cmd_save(args, state):
    print(save_game(args.name, args.timeout, state, args.purpose, "save", args.keep))


# ---------------------------------------------------------------- save manifest
# Every save that pdx-game writes gets a row here, so test saves can be pruned
# later. prune acts only on rows of this file: it never touches a save that
# pdx-game did not write.
MANIFEST = STATE_DIR / "test_saves.tsv"
MANIFEST_FIELDS = ["save", "size_mb", "game_date", "created", "source", "purpose", "status", "reason"]
SAVE_STATUSES = ("keep", "delete", "review")
# launch and load warn when the save folder is larger than this
SAVE_WARN_GB = 20


def read_manifest() -> list[dict]:
    text = read_text(MANIFEST)
    if not text:
        return []
    lines = text.splitlines()
    header = lines[0].split("\t")
    rows = []
    for line in lines[1:]:
        if line.strip():
            row = dict(zip(header, line.split("\t")))
            rows.append({f: row.get(f, "") for f in MANIFEST_FIELDS})
    return rows


def write_manifest(rows: list[dict]) -> None:
    # Write and rename: save (under the command lock) and saves (without it) can overlap
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    clean = lambda v: str(v).replace("\t", " ").replace("\n", " ")
    text = "\n".join(["\t".join(MANIFEST_FIELDS)]
                     + ["\t".join(clean(r[f]) for f in MANIFEST_FIELDS) for r in rows]) + "\n"
    tmp = MANIFEST.with_name(f"{MANIFEST.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, MANIFEST)


def record_save(name: str, size: int, date: str, source: str, purpose: str, status: str) -> None:
    """Add the save to the manifest. A save under a name already listed replaces its row."""
    rows = [r for r in read_manifest() if r["save"] != name]
    rows.append({"save": name, "size_mb": f"{size / 1e6:.1f}", "game_date": date,
                 "created": time.strftime("%Y-%m-%d %H:%M"), "source": source,
                 "purpose": purpose, "status": status, "reason": ""})
    write_manifest(rows)


def save_path(name: str) -> Path:
    return SAVE_DIR / f"{name}.eu5"


def folder_bytes(folder: Path) -> int:
    try:
        return sum(f.stat().st_size for f in folder.iterdir() if f.is_file())
    except FileNotFoundError:
        return 0


def warn_save_folder() -> None:
    total = folder_bytes(SAVE_DIR)
    if total > SAVE_WARN_GB * 1e9:
        marked = sum(save_path(r["save"]).stat().st_size for r in read_manifest()
                     if r["status"] == "delete" and save_path(r["save"]).is_file())
        print(f"WARNING: the save folder holds {total / 1e9:.1f} GB (limit {SAVE_WARN_GB} GB); "
              f"{marked / 1e9:.1f} GB of test saves are marked delete. "
              "Show them with `pdx-game saves`; the user approves `saves prune --approved`.")


def cmd_saves_list(args, state):
    rows = [r for r in read_manifest() if not args.status or r["status"] == args.status]
    if not rows:
        print("no saves in the manifest" + (f" with status {args.status}" if args.status else ""))
        return
    totals: dict[str, float] = {}
    for r in rows:
        p = save_path(r["save"])
        mb = p.stat().st_size / 1e6 if p.is_file() else 0.0
        status = r["status"] if p.is_file() else "gone"
        totals[status] = totals.get(status, 0.0) + mb
        line = f"{status:<6} {mb:8.1f} MB  {r['game_date']:<14} {r['created']}  {r['save']}"
        extra = "; ".join(x for x in (r["purpose"], r["reason"]) if x)
        print(line + (f"  ({extra})" if extra else ""))
    print("total: " + ", ".join(f"{k} {v / 1e3:.2f} GB" for k, v in sorted(totals.items())))


def cmd_saves_mark(args, state):
    rows = read_manifest()
    known = {r["save"] for r in rows}
    missing = [n for n in args.names if n not in known]
    if missing:
        raise GameError("not in the manifest: " + ", ".join(missing) + ". pdx-game tracks only its own saves")
    for r in rows:
        if r["save"] in args.names:
            r["status"] = args.saves_cmd
            r["reason"] = args.reason or r["reason"]
    write_manifest(rows)
    print(f"marked {len(args.names)} save(s) {args.saves_cmd}")


def recycle(paths: list[Path]) -> None:
    """Send files to the Windows Recycle Bin, so a prune can be undone until the bin is emptied."""
    for i in range(0, len(paths), 40):
        calls = "; ".join(
            "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile('{}', 'OnlyErrorDialogs', 'SendToRecycleBin')"
            .format(to_win(p).replace("'", "''")) for p in paths[i:i + 40])
        proc = subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                               "$ErrorActionPreference = 'Stop'; Add-Type -AssemblyName Microsoft.VisualBasic; " + calls],
                              capture_output=True, text=True, cwd="/mnt/c")
        if proc.returncode != 0:
            raise GameError("recycle failed: " + (proc.stderr or proc.stdout).strip()[:400])


def cmd_saves_prune(args, state):
    rows = read_manifest()
    doomed = [r for r in rows if r["status"] == "delete" and save_path(r["save"]).is_file()]
    gone = [r for r in rows if not save_path(r["save"]).is_file()]
    total = sum(save_path(r["save"]).stat().st_size for r in doomed)
    for r in doomed:
        print(f"  {save_path(r['save']).stat().st_size / 1e6:8.1f} MB  {r['save']}")
    if not args.approved:
        print(f"would send {len(doomed)} save(s), {total / 1e9:.2f} GB, to the Recycle Bin. "
              "Ask the user, then run `pdx-game saves prune --approved`.")
        return
    recycle([save_path(r["save"]) for r in doomed])
    drop = {r["save"] for r in doomed + gone}
    write_manifest([r for r in rows if r["save"] not in drop])
    print(f"sent {len(doomed)} save(s), {total / 1e9:.2f} GB, to the Recycle Bin; "
          f"dropped {len(drop)} row(s) from the manifest")


# EU5 dates have no leap years
MONTH_DAYS = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]


def day_number(year: int, month: int, day: int) -> int:
    return year * 365 + sum(MONTH_DAYS[:month - 1]) + day - 1


DATE_PROBE = (
    "set_local_variable = { name = agent_y value = current_year }\n"
    "set_local_variable = { name = agent_m value = current_month }\n"
    "set_local_variable = { name = agent_d value = current_day }\n"
    "debug_log = \"AGENT_DATE|[SCOPE.GetLocalVariable('agent_y').GetValue|0]|"
    "[SCOPE.GetLocalVariable('agent_m').GetValue|0]|[SCOPE.GetLocalVariable('agent_d').GetValue|0]\"\n")

# The pause wish as the game holds it. run-to-stop: a run-to timer fired, so a still game is expected.
WISH_PROBE = (
    "if = { limit = { has_global_variable = agent_want_unpause } debug_log = \"AGENT_WISH unpause\" }\n"
    "if = { limit = { has_global_variable = agent_want_pause } debug_log = \"AGENT_WISH pause\" }\n"
    "if = { limit = { has_global_variable = agent_pause_armed NOT = { has_global_variable = agent_pause_timer } } "
    "debug_log = \"AGENT_WISH run-to-stop\" }\n")
WISH_ORDER = ("run-to-stop", "pause", "unpause")


def game_probe(state: dict, timeout: float = 60) -> tuple[str, tuple[int, int, int] | None, str]:
    """One effect that reads the game date and the pause wish. Returns (date
    text, (year, month, day) or None, wish). The wish is release when no wish
    variable is set."""
    date, out, _ = run_effect(DATE_PROBE + WISH_PROBE, timeout, state)
    ymd, found = None, set()
    for line in out:
        m = re.search(r"AGENT_DATE\|(\d+)\|(\d+)\|(\d+)", line)
        if m:
            ymd = tuple(int(part) for part in m.groups())
        m = re.search(r"AGENT_WISH (\S+)", line)
        if m:
            found.add(m.group(1))
    return date, ymd, next((w for w in WISH_ORDER if w in found), "release")


def script_date(state: dict, timeout: float = 60) -> tuple[int, int, int]:
    """The game date from script (current_year, current_month, current_day)."""
    ymd = game_probe(state, timeout)[1]
    if ymd is None:
        raise GameError("the date read gave no AGENT_DATE line")
    return ymd


def parse_checkpoint(text: str) -> tuple[tuple[int, int, int], str | None]:
    date, _, name = text.partition(":")
    found = re.fullmatch(r"(\d{1,4})[-.](\d{1,2})[-.](\d{1,2})", date)
    if not found:
        raise GameError("a checkpoint is DATE or DATE:SAVE, with DATE like 1342-01-01 or a span like "
                        f"+30d, +6m, +2y: {text!r}")
    return tuple(int(part) for part in found.groups()), name or None


def add_span(ymd: tuple[int, int, int], amount: int, unit: str) -> tuple[int, int, int]:
    """The date amount days (d), months (m) or years (y) after ymd. A month or year step keeps
    the day of the month, cut to the length of the target month."""
    y, m, d = ymd
    if unit == "d":
        y, rest = divmod(day_number(y, m, d) + amount, 365)
        m = 1
        while rest >= MONTH_DAYS[m - 1]:
            rest -= MONTH_DAYS[m - 1]
            m += 1
        return y, m, rest + 1
    months = m - 1 + amount * (12 if unit == "y" else 1)
    y, m = y + months // 12, months % 12 + 1
    return y, m, min(d, MONTH_DAYS[m - 1])


def resolve_checkpoints(texts: list[str], start: tuple[int, int, int]) -> list[tuple[tuple[int, int, int], str | None]]:
    """The checkpoints as dates, sorted. A span (+30d, +6m, +2y) counts from the checkpoint before it
    in the argument order, and the first one from start, so +1y:a +1y:b gives two yearly stops."""
    out, base = [], start
    for text in texts:
        date, _, name = text.partition(":")
        span = re.fullmatch(r"\+(\d+)([dmy])", date)
        if span:
            target, name = add_span(base, int(span[1]), span[2]), name or None
        else:
            target, name = parse_checkpoint(text)
        out.append((target, name))
        base = target
    return sorted(out)


def cmd_run_to(args, state):
    """Runs the game to each checkpoint in turn. A timer variable that expires on the target day makes the bridge
    pause there (agent_bridge_pause_at). At speed 5 the pause lands some days late; the stop line prints the real
    date. The bridge then logs the stop marker (agent_stop_marker), and run-to holds the pause and saves when asked.
    While the game runs, run-to asks for its slow poll tier and reads the date only every --poll seconds, to see
    that no other command took control. Each step takes the lock on its own, so other commands run between steps."""
    # Check every checkpoint before the first game contact: a word that is not a date fails here
    for text in args.checkpoints:
        if not re.fullmatch(r"\+\d+[dmy](:.*)?", text):
            try:
                parse_checkpoint(text)
            except GameError:
                raise GameError(f"run-to takes only checkpoint dates, and '{text}' is not one. A checkpoint is "
                                "DATE or DATE:SAVE, with DATE like 1342-01-01 or a span like +30d, +6m, +2y.\n"
                                f"To run other commands after a run-to, use one chain: {CHAIN_EXAMPLE}")
    # One run-to at a time. A second run-to replaces the first one's pause timer and stop marker, so the first
    # one ran on to the second one's date (2026-12-02: run-to 1337-04-16 stopped at 1337-05-01).
    claim, owner = claim_single(STATE_DIR / RUN_TO_PID)
    if claim is None:
        job, _ = holder_job(owner)
        raise GameError(f"another run-to is running ({owner}). Two run-tos at once overrun each other's dates.\n"
                        + (f"Next: {wait_hint(job)}. When that wait ends, run this run-to again.\n"
                           if job else "")
                        + "One call can stop at several dates: pdx-game run-to 1337-04-16 1337-05-01, or a chain: "
                        "pdx-game run \"run-to 1337-04-16; effect f.txt; run-to 1337-05-01; effect f.txt\"")
    try:
        run_to_checkpoints(args)
    finally:
        free_single(claim)


RUN_TO_PID = "run-to.pid"


def run_to_checkpoints(args) -> None:
    slow = tier_at_most(args.poll)
    try:
        start = locked_step(lambda st: (request_poll(st, DEFAULT_POLL), script_date(st))[1])
        checkpoints = resolve_checkpoints(args.checkpoints, start)
        for i, (target, name) in enumerate(checkpoints):
            today = start if i == 0 else locked_step(script_date)
            days = day_number(*target) - day_number(*today)
            label = "{}-{:02d}-{:02d}".format(*target)
            if days > 0:
                run_leg(args, days, target, label, slow)

            def stop(st):
                request_poll(st, DEFAULT_POLL)
                set_pause_wish("agent_want_pause", 60, st)
                line = f"{label}: paused at " + "{}-{:02d}-{:02d}".format(*script_date(st))
                if name:
                    line += "; " + save_game(name, 300, st, args.purpose, "run-to")
                return line
            print(locked_step(stop), flush=True)
    finally:
        locked_step(lambda st: request_poll(st, None))


def run_leg(args, days: int, target: tuple[int, int, int], label: str, slow: int) -> None:
    """Run the game to one checkpoint. Returns when the stop marker shows, or when two date reads in a row
    stand at or after the target (a missed marker)."""
    # Each checkpoint sets the speed again, in case the player changed it. A lost speed ack is not an error:
    # the speed lands.
    if args.speed is not None:
        try:
            locked_step(lambda st: cmd_speed(argparse.Namespace(speed=args.speed, timeout=20), st))
        except Timeout:
            pass
    cid = new_id()
    token = f"AGENT_STOP {cid} "

    def arm(st):
        # The tier after the stop: this run-to back at the default, other requests unchanged
        after = set_request(st, DEFAULT_POLL)
        # The stop marker also selects that tier, so the stop and the save run at it
        write_bom(STOP_FILE, f'debug_log = "{token}[GetDateString] {PADDING}"\n' + poll_effect(after))
        tier = set_request(st, slow)
        # The slow tier goes in the arm effect itself: no hot reload and no extra round trip
        arm_run_to(days, st, poll_effect(tier))
        st["poll"]["applied"] = tier
        return after
    marker = LogScan(DEBUG_LOG, token)
    try:
        after = locked_step(arm)
        deadline = time.time() + args.timeout
        next_read, last = time.time() + args.poll, None
        while not marker.found():
            time.sleep(1)
            if time.time() > deadline:
                raise Timeout(f"not at {label} after {args.timeout:.0f} s; last read {last}")
            if time.time() < next_read:
                continue
            try:
                now = locked_step(lambda st: run_to_poll(st, label))
            except LockBusy:
                # A long command holds the lock; read again at the next poll
                continue
            if day_number(*now) >= day_number(*target) and now == last:
                break
            last, next_read = now, time.time() + args.poll
        if marker.found():
            # The marker file ran, so the game polls at the tier it selected
            def stopped(st):
                set_request(st, DEFAULT_POLL)
                st["poll"]["applied"] = after
            locked_step(stopped)
    finally:
        write_bom(STOP_FILE, NOOP_TEXT)


def arm_run_to(days: int, state: dict, extra: str = "") -> None:
    """Unpause with the run-to timer set: the bridge presses pause when the timer expires, days days later.
    extra: more effect lines for the same effect, before the unpause (run-to: the poll tier)."""
    # One effect: the flags must be set before the unpause. Set one bridge round trip later, they come
    # after a short timer has already expired, and the pause lands days late.
    run_effect("".join(f"if = {{ limit = {{ has_global_variable = {v} }} remove_global_variable = {v} }}\n"
                       for v in ("agent_pause_timer", "agent_want_pause"))
               + f"set_global_variable = {{ name = agent_pause_timer value = yes days = {days} }}\n"
               + extra
               + "set_global_variable = agent_pause_armed\n"
               "set_global_variable = agent_want_unpause", 60, state)
    record_wish(state, "unpause")


def run_to_poll(state: dict, label: str) -> tuple[int, int, int]:
    """One date read of run-to. Another command can change the pause wish between
    the reads; then run-to stops instead of waiting for its timeout."""
    if state.get("asleep"):
        raise GameError(f"another pdx-game command released the game while run-to waited for {label}")
    _, ymd, wish = game_probe(state)
    if wish not in ("unpause", "run-to-stop"):
        raise GameError(f"the pause wish changed to {wish} while run-to waited for {label}; "
                        "another pdx-game command took control")
    if ymd is None:
        raise GameError("the date read gave no AGENT_DATE line")
    return ymd


# ---------------------------------------------------------------- stall-watch
STALL_PID = "stall-watch.pid"
# Seconds that one stall-watch poll waits for the lock, and for the game's answer
STALL_LOCK_WAIT = 2.0
STALL_PROBE_TIMEOUT = 15.0


@dataclass(frozen=True)
class Watch:
    """What stall-watch knows between polls. Times are time.time() seconds."""
    date: str | None = None            # the last date read
    date_since: float = 0.0            # when that date was first read
    wish: str | None = None            # unpause, pause, run-to-stop, release; None when not known
    wish_since: float = 0.0
    busy_since: float | None = None    # first poll of the current run of busy-lock polls
    skips: int = 0                     # polls that the busy lock skipped
    stalled: bool = False
    lock_alert: bool = False


def stall_step(w: Watch, now: float, after: float, busy: bool = False,
               date: str | None = None, wish: str | None = None) -> tuple[Watch, list[str], bool]:
    """One stall-watch poll, as a pure function.

    busy: the lock was busy, so the poll read nothing. date: the game date, or
    None when the game gave no answer. wish: the pause wish, or None when not
    known. Only the unpause wish makes a still date a stall. The stall clock
    starts at the later of the last date change and the last wish change.
    Returns (new state, lines to print, True when a line is an alert)."""
    if busy:
        since = now if w.busy_since is None else w.busy_since
        w = replace(w, busy_since=since, skips=w.skips + 1)
        if not w.lock_alert and now - since >= after:
            return (replace(w, lock_alert=True),
                    [f"LOCK-BUSY {now - since:.0f} s: another pdx-game command holds the lock"], True)
        return w, [], False
    lines = []
    if w.lock_alert:
        lines.append(f"LOCK-FREE after {now - w.busy_since:.0f} s")
    w = replace(w, busy_since=None, lock_alert=False)
    if wish is not None and wish != w.wish:
        w = replace(w, wish=wish, wish_since=now)
    if date is not None and date != w.date:
        if w.date is None:
            lines.append(f"READY date {date}, wish {w.wish}")
        elif w.stalled:
            lines.append(f"RESUMED date {date}")
        return replace(w, date=date, date_since=now, stalled=False), lines, False
    if w.wish != "unpause":
        if w.stalled:
            lines.append(f"CLEARED the wish is now {w.wish}, so a still game is expected")
            w = replace(w, stalled=False)
        return w, lines, False
    stuck = now - max(w.date_since, w.wish_since)
    if w.stalled or stuck < after:
        return w, lines, False
    if date is None:
        last = f"last date {w.date}" if w.date else "no date read yet"
        lines.append(f"STALL no answer from the game for {stuck:.0f} s while unpause is wanted ({last})")
    else:
        lines.append(f"STALL game date stuck at {date} for {stuck:.0f} s while unpause is wanted")
    return replace(w, stalled=True), lines, True


def claim_single(path: Path):
    """Take the single-instance pid file. Returns (open file, "") on success, or
    (None, owner text). The flock ends with the process, so a dead owner
    leaves no stale claim."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.seek(0)
        owner = fh.read().strip()
        fh.close()
        return None, owner or "owner unknown"
    fh.seek(0)
    fh.truncate()
    job = os.environ.get(JOB_ENV)
    fh.write((f"job {job}, " if job else "") + f"pid {os.getpid()}, command '{' '.join(sys.argv[1:])[:120]}', "
             f"started {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    fh.flush()
    return fh, ""


def free_single(fh) -> None:
    # Empty the file but keep it: an unlink can let two instances lock two inodes
    fh.seek(0)
    fh.truncate()
    fcntl.flock(fh, fcntl.LOCK_UN)
    fh.close()


def watch_poll(lock_wait: float = STALL_LOCK_WAIT,
               timeout: float = STALL_PROBE_TIMEOUT) -> tuple[str, str | None, str | None]:
    """One stall-watch read. Returns (outcome, date, wish). The outcome is busy
    (the lock stayed busy for lock_wait s), asleep, date, or no-answer.
    A sleeping bridge stays asleep: the poll does not read the game then."""
    try:
        lock = CommandLock(wait=lock_wait).__enter__()
    except LockBusy:
        return "busy", None, None
    try:
        state = load_state()
        if state.get("asleep"):
            return "asleep", None, "release"
        try:
            date, _, wish = game_probe(state, timeout)
            return "date", date, wish
        except GameError:
            return "no-answer", None, (state.get("wish") or {}).get("want")
        finally:
            save_state(state)
    finally:
        lock.__exit__()


def cmd_stall_watch(args, state):
    """Report once when the game date stops while a command wants the game to
    run. Run it as one background process per machine."""
    fh, owner = claim_single(STATE_DIR / STALL_PID)
    if fh is None:
        print(f"stall-watch already runs ({owner}); this one exits", flush=True)
        return 0

    def say(text):
        print(f"{text} [{time.strftime('%H:%M:%S')}]", flush=True)

    # A stop from the task runner ends the loop through the finally block
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    start, polls, w, end = time.time(), 0, Watch(), "stopped"
    tier = tier_at_most(args.poll)
    requested = False
    try:
        # Started together with launch, it waits for the game process instead of failing
        if not game_pid():
            say("WAITING for the game process")
            while not game_pid():
                if time.time() - start >= args.max_duration:
                    end = "max duration"
                    return 0
                time.sleep(5)
        say(f"WATCHING after={args.after:.0f}s poll={args.poll:.0f}s (tier {tier} s) "
            f"max-duration={args.max_duration:.0f}s "
            f"exit-on-alert={'yes' if args.exit_on_alert else 'no'} pid={os.getpid()}")
        while True:
            if not game_pid():
                say("GAME-EXITED")
                end = "game exited"
                return 0
            outcome, date, wish = watch_poll(timeout=max(STALL_PROBE_TIMEOUT, tier + 10))
            if outcome == "date" and not requested:
                # Ask for this watch's tier only once the bridge answers: a launch may still be in the lobby
                try:
                    with CommandLock(wait=STALL_LOCK_WAIT):
                        st = load_state()
                        try:
                            request_poll(st, tier)
                            requested = True
                        finally:
                            save_state(st)
                except GameError:
                    pass
            polls += 1
            w, lines, alert = stall_step(w, time.time(), args.after,
                                         busy=outcome == "busy", date=date, wish=wish)
            for line in lines:
                say(line)
            if alert and args.exit_on_alert:
                end = "first alert"
                return 3
            if time.time() - start >= args.max_duration:
                end = "max duration"
                return 0
            time.sleep(args.poll)
    finally:
        if polls:
            say(f"WATCH-END {end} after {time.time() - start:.0f} s; {polls} polls, "
                f"{w.skips} skipped for a busy lock")
        if requested and game_pid():
            try:
                locked_step(lambda st: request_poll(st, None))
            except GameError:
                pass
        free_single(fh)


def cmd_profile(args, state):
    if args.action == "start":
        date = run_console(["Script.Profiling.Start"], args.timeout, state)
        print(f"profiling started at {date}")
        return
    dump = LOG_DIR / "profiling_roots.csv"
    before = dump.stat().st_mtime if dump.exists() else 0
    date = run_console(["Script.Profiling.Stop", "Script.Profiling.DumpAll"], args.timeout, state)
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        if dump.exists() and dump.stat().st_mtime > before:
            print(f"profiling stopped at {date}; dump {dump}")
            return
        time.sleep(1)
    raise Timeout("the profiling dump did not update")


def cmd_screenshot(args, state):
    if args.at:
        run_console([f"goto {args.at}"], 60, state)
        time.sleep(1.5)          # the camera glides; wheel input during the glide is lost
    if args.zoom:
        zoom(args.zoom)
    if args.at or args.zoom:
        time.sleep(1.5)
    print(screenshot(args.max_width))


def cmd_goto(args, state):
    date = run_console([f"goto {args.location}"], args.timeout, state)
    print(f"camera on {args.location}, game date {date}")


def cmd_zoom(args, state):
    zoom(args.steps)
    print(f"zoomed {'in' if args.steps > 0 else 'out'} {abs(args.steps)} steps")


def print_gui_result(date, errors):
    print(f"ran at {date}")
    if errors:
        print("error.log:\n  " + "\n  ".join(errors[:20]))


def cmd_gui(args, state):
    date, errors = run_gui_calls(args.calls, args.timeout, state)
    print_gui_result(date, errors)


def cmd_select(args, state):
    if not re.fullmatch(r"[a-z0-9_]+", args.location):
        raise GameError("a location key uses lowercase letters, digits and '_' only")
    # The GUI has no lookup by key, so an effect saves the location in a global variable first.
    _, _, errors = run_effect(
        f"set_global_variable = {{ name = agent_gui_location value = location:{args.location} }}",
        args.timeout, state)
    if errors:
        raise GameError(f"location:{args.location} failed:\n  " + "\n  ".join(errors[:10]))
    date, gui_errors = run_gui_calls(["[SelectLocation(GetGlobalVariable('agent_gui_location').Location)]"],
                                     args.timeout, state)
    print(f"opened the location window of {args.location}")
    print_gui_result(date, gui_errors)


def cmd_hover(args, state):
    out = hover(args.x, args.y, args.wait, shot=not args.keep, keep=args.keep, max_width=args.max_width)
    if args.keep:
        print(f"cursor at {args.x},{args.y} (window pixels); the cursor and focus stay with the game")
    else:
        print(out)


def cmd_click(args, state):
    out = click(args.x, args.y, args.right, ctrl=args.ctrl, shift=args.shift, wait=args.wait,
                shot=args.shot, keep=args.keep, max_width=args.max_width)
    mods = "".join(m for m, on in (("ctrl+", args.ctrl), ("shift+", args.shift)) if on)
    print(f"{mods}{'right' if args.right else 'left'} click at {args.x},{args.y} (window pixels)")
    if out:
        print(out)


def cmd_action(args, state):
    # PerformGenericAction takes no actor or target: it runs the action as a
    # click on a plain action button, which opens its picker when it has one.
    if not re.fullmatch(r"[A-Za-z0-9_]+", args.key):
        raise GameError("an action key uses letters, digits and '_' only")
    # Without .Self the call does not convert (tested 2026-10-19).
    date, errors = run_gui_calls([f"[PerformGenericAction(GetGenericAction('{args.key}').Self)]"],
                                 args.timeout, state)
    print_gui_result(date, errors)


# ---------------------------------------------------------------- headless runs
# A headless run starts eu5.exe directly, with no graphics, sound or lobby, as an observer game that runs a set
# number of months and then exits. The bridge, console and GUI commands do not apply to it.
# A direct start without Steam turns off the store-checked DLC in playsets.json (see launch_command). So each
# run gets its own user folder with its own playsets.json, and the real user folder is never touched.
# The registry in STATE_DIR/headless holds one record per run. game_pid and probe skip the pids of running
# headless games, so the commands for the user's game never pick a headless game.
HEADLESS_ROOT = (Path(os.environ["PDX_HEADLESS_ROOT"]) if os.environ.get("PDX_HEADLESS_ROOT")
                 else USER_DIR.parents[1] / "eu5_headless")
HEADLESS_MOD = Path(os.environ.get("PDX_HEADLESS_MOD") or USER_DIR / "mod" / "MEIOU and Taxes")
# No -skip_checksum: with it the game reports an incorrect DLC checksum and turns every DLC off.
HEADLESS_FLAGS = ["-nographics", "-nosounds", "-nopopup", "-force_text_save"]
# Steam reads the app id from the environment, so the game finds Steam without a Steam launch.
STEAM_APP_ID = "3450310"
HEADLESS_DLC = ["d000_shared", "d017_sacred_sites_pack", "d008_fate_of_the_phoenix",
                "d015_ancient_monuments_pack", "d009_across_the_pillars"]
HEADLESS_SETTINGS = {
    "Game": {"autosave": "never", "skip_welcome_new_game": True, "first_time_playing": False,
             "save_when_exiting": False},
    "Graphics": {"maximize_tick_speed": True, "setting_framerate_cap": "off"},
}
# A run has no lobby, so the game takes its rules from the "LastAppliedRules" preset in
# player/game_rules/presets.txt of the run's user folder. A rule left out keeps its default.
# Vanilla prohibits country change, so a save from a run could not be played as any country.
HEADLESS_RULES = {"country_change": "country_change_allowed"}
HEADLESS_POLL = 10
NEW_YEAR = "NEW YEAR:"
AFTER_LOBBY_ERROR = "jomini_scriptvalue.cpp:1965"


def headless_registry() -> Path:
    return STATE_DIR / "headless"


def read_runs() -> list[dict]:
    """All run records, oldest first."""
    folder = headless_registry()
    if not folder.is_dir():
        return []
    runs = []
    for p in sorted(folder.glob("*.json")):
        try:
            runs.append(json.loads(p.read_text()))
        except ValueError:
            continue
    return runs


def write_run(run: dict) -> None:
    folder = headless_registry()
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"{run['name']}.tmp"
    tmp.write_text(json.dumps(run, indent=1))
    tmp.replace(folder / f"{run['name']}.json")


def find_run(name: str) -> dict:
    for run in read_runs():
        if run["name"] == name:
            return run
    raise GameError(f"no headless run '{name}' (pdx-game headless list shows them)")


def headless_pids() -> set[int]:
    """The Windows pids of headless games that have not ended."""
    return {run["pid"] for run in read_runs() if run.get("pid") and "ended" not in run}


def win_dir(folder: Path) -> str:
    """A WSL path on a Windows drive as a Windows path with backslashes and no trailing slash."""
    if not re.match(r"^/mnt/[a-z]/", str(folder) + "/"):
        raise GameError(f"{folder} is not on a Windows drive (/mnt/<drive>/...); eu5.exe cannot read it")
    return game_mod_path(folder).rstrip("/").replace("/", "\\")


def headless_mod_path(spec: str | Path) -> str:
    """The playsets.json form of a mod folder given as a WSL or a Windows path."""
    folder = win_to_wsl(str(spec))
    if not folder.is_absolute():
        folder = folder.resolve()
    win_dir(folder)
    return game_mod_path(folder)


def headless_playsets(mod_paths: list[str], dlc: list[str]) -> dict:
    return {"file_version": "1.0.0", "playsets": [{
        "name": "Headless", "isActive": True, "isAutomaticallySorted": True,
        "orderedListMods": [{"path": p, "isEnabled": True} for p in mod_paths],
        "DLC": [{"paradoxAppId": d, "isEnabled": True} for d in dlc]}]}


def headless_rules(specs: list[str]) -> dict[str, str]:
    """The default rules with each RULE=SETTING from --rule on top."""
    rules = dict(HEADLESS_RULES)
    for spec in specs:
        key, sep, value = spec.partition("=")
        if not (sep and key.strip() and value.strip()):
            raise GameError(f"--rule takes RULE=SETTING, like country_change=country_change_allowed; got {spec!r}")
        rules[key.strip()] = value.strip()
    return rules


def headless_rules_preset(rules: dict[str, str]) -> str:
    """presets.txt with one "LastAppliedRules" preset. The game reads each setting by its own name."""
    return ('game_rules_preset={\n\tname="LastAppliedRules"\n'
            f'\tsetting={{ {" ".join(rules.values())} }}\n\tironman=no\n}}\n')


def write_headless_config(userdir: Path, mod_paths: list[str], dlc: list[str], rules: dict[str, str]) -> None:
    """Write pdx_settings.json, playsets.json and the rule preset into a run's user folder.
    The game writes the json files without a BOM and presets.txt with one."""
    userdir.mkdir(parents=True, exist_ok=True)
    (userdir / "pdx_settings.json").write_text(json.dumps(HEADLESS_SETTINGS, indent=2), encoding="utf-8")
    (userdir / "playsets.json").write_text(json.dumps(headless_playsets(mod_paths, dlc), indent="\t"),
                                           encoding="utf-8")
    presets = userdir / "player" / "game_rules" / "presets.txt"
    presets.parent.mkdir(parents=True, exist_ok=True)
    presets.write_text(headless_rules_preset(rules), encoding="utf-8-sig")


def save_dates_arg(dates: list[str]) -> str:
    """-handsoff_save_at_dates takes dates as 1347.04.01 or a bare year, joined by '|'."""
    return "|".join(d.replace("-", ".") for d in dates)


def headless_args(userdir_win: str, months: int, seed: int, save_at: list[str], extra: list[str]) -> list[str]:
    argv = [*HEADLESS_FLAGS, f"-seed={seed}", f"-timed_handsoff={months}"]
    if save_at:
        argv.append(f"-handsoff_save_at_dates={save_dates_arg(save_at)}")
    return [*argv, f"-userdir={userdir_win}", *extra]


def start_headless_process(argv: list[str]) -> int:
    """Start eu5.exe directly with Start-Process and return its Windows pid."""
    def ps(text: str) -> str:
        return "'" + text.replace("'", "''") + "'"
    exe = win_dir(GAME_BIN) + "\\eu5.exe"
    command = (f"(Start-Process -FilePath {ps(exe)} -WorkingDirectory {ps(win_dir(GAME_BIN))} "
               f"-ArgumentList {ps(subprocess.list2cmdline(argv))} -PassThru).Id")
    env = dict(os.environ, SteamAppId=STEAM_APP_ID, SteamGameId=STEAM_APP_ID)
    env["WSLENV"] = ":".join(filter(None, ["SteamAppId:SteamGameId", os.environ.get("WSLENV")]))
    proc = subprocess.run(["powershell.exe", "-NoProfile", "-Command", command],
                          capture_output=True, text=True, cwd="/mnt/c", env=env)
    out = proc.stdout.strip()
    if proc.returncode or not out.isdigit():
        raise GameError("eu5.exe did not start: " + (proc.stderr or proc.stdout).strip()[:400])
    return int(out)


def win_pid_alive(pid: int) -> bool:
    out = subprocess.run(["tasklist.exe", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True, cwd="/mnt/c").stdout
    return f'"{pid}"' in out


def run_state(run: dict) -> str:
    if "ended" in run:
        return "stopped" if run.get("stopped") else "ended"
    return "running" if win_pid_alive(run["pid"]) else "gone"


def grep_lines(path: Path, needle: str) -> list[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return [ln.rstrip("\n") for ln in fh if needle in ln]
    except FileNotFoundError:
        return []


def run_saves(userdir: Path) -> list[Path]:
    folder = userdir / "save games"
    return sorted(folder.glob("*.eu5")) if folder.is_dir() else []


def headless_report(run: dict) -> str:
    """Where a run keeps its saves and logs, and the checks of a clean start."""
    userdir = Path(run["userdir"])
    logs = userdir / "logs"
    matched = grep_lines(logs / "debug.log", "successfully matched")
    mounted = grep_lines(logs / "debug.log", "Mounted Data:")
    years = grep_lines(logs / "game.log", NEW_YEAR)
    errors = grep_lines(logs / "error.log", "")
    lobby = [ln for ln in errors if AFTER_LOBBY_ERROR in ln]
    crashes = sorted(p.name for p in (userdir / "crashes").glob("*")) if (userdir / "crashes").is_dir() else []
    lines = [f"run {run['name']}: {run_state(run)}, {run['months']} months, seed {run['seed']}",
             f"  user folder: {userdir}",
             f"  logs:        {logs}",
             f"  saves:       {userdir / 'save games'}"]
    lines += [f"    {p.name} ({p.stat().st_size / 1e6:.0f} MB)" for p in run_saves(userdir)]
    lines += [f"  mod matched: {LOG_PREFIX.sub('', ln)}" for ln in matched] or ["  mod matched: NO 'successfully matched' line"]
    mod_mounts = dict.fromkeys(LOG_PREFIX.sub("", ln) for ln in mounted
                               if any(m.rstrip("/").lower() in ln.lower() for m in run.get("mods", [])))
    lines += [f"  mounted:     {ln}" for ln in mod_mounts] or ["  mounted:     NO 'Mounted Data' line for the mods"]
    try:
        dlc = json.loads((userdir / "playsets.json").read_text(encoding="utf-8-sig"))["playsets"][0].get("DLC", [])
        on = sum(1 for d in dlc if d.get("isEnabled"))
        # eu5.exe without Steam turns the DLC off in its playsets.json at start (seen 2026-12-09)
        lines.append(f"  DLC enabled: {on} of {len(dlc)} in the run's playsets.json")
    except (OSError, ValueError, KeyError, IndexError):
        pass
    lines.append(f"  last year:   {LOG_PREFIX.sub('', years[-1]) if years else 'no NEW YEAR line yet'}")
    lines.append(f"  error.log:   {len(errors)} lines, {len(lobby)} with {AFTER_LOBBY_ERROR}")
    if crashes:
        lines.append(f"  crashes:     {', '.join(crashes)}")
    return "\n".join(lines)


def cmd_headless_start(args, state):
    root = Path(args.root) if args.root else HEADLESS_ROOT
    name = args.name or f"{time.strftime('%Y%m%d-%H%M%S')}-s{args.seed}"
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        raise GameError("a run name uses letters, digits, '_', '.' and '-' only")
    if any(r["name"] == name for r in read_runs()):
        raise GameError(f"a headless run named {name} already exists")
    userdir = root / name
    if userdir.exists():
        raise GameError(f"{userdir} already exists")
    mods = []
    for spec in args.mod or [HEADLESS_MOD]:
        path = headless_mod_path(spec)
        if not (win_to_wsl(path) / ".metadata" / "metadata.json").is_file():
            raise GameError(f"{path} has no .metadata/metadata.json")
        mods.append(path)
    rules = headless_rules(args.rule or [])
    write_headless_config(userdir, mods, args.dlc or HEADLESS_DLC, rules)
    argv = headless_args(win_dir(userdir), args.months, args.seed, args.save_at or [], args.extra or [])
    run = {"name": name, "userdir": str(userdir), "months": args.months, "seed": args.seed, "mods": mods,
           "rules": rules, "argv": argv, "job": os.environ.get(JOB_ENV, ""), "started": time.time()}
    write_run(run)
    run["pid"] = start_headless_process(argv)
    write_run(run)
    print(f"headless run {name} started: eu5.exe pid {run['pid']}\n  {' '.join(argv)}", flush=True)
    t0, seen = time.time(), 0
    while True:
        alive = win_pid_alive(run["pid"])
        years = grep_lines(userdir / "logs" / "game.log", NEW_YEAR)
        for line in years[seen:]:
            print(f"[{(time.time() - t0) / 60:5.1f} min] {LOG_PREFIX.sub('', line)}", flush=True)
        seen = len(years)
        if not alive:
            break
        time.sleep(HEADLESS_POLL)
    run = find_run(name)
    run["ended"] = time.time()
    write_run(run)
    print(f"eu5.exe exited after {(run['ended'] - run['started']) / 60:.1f} min", flush=True)
    print(headless_report(run))


def cmd_headless_list(args, state):
    runs = read_runs()
    if not runs:
        print(f"no headless runs. Runs go to {HEADLESS_ROOT}")
        return
    for run in runs:
        years = grep_lines(Path(run["userdir"]) / "logs" / "game.log", NEW_YEAR)
        last = LOG_PREFIX.sub("", years[-1]) if years else "no NEW YEAR yet"
        print(f"{run['name']}  {run_state(run)}  {run['months']} months  seed {run['seed']}  "
              f"saves {len(run_saves(Path(run['userdir'])))}  {last}  {run['userdir']}")


def cmd_headless_show(args, state):
    print(headless_report(find_run(args.name)))


def cmd_headless_stop(args, state):
    run = find_run(args.name)
    if run_state(run) != "running":
        raise GameError(f"run {args.name} is not running")
    subprocess.run(["taskkill.exe", "/PID", str(run["pid"]), "/F"], capture_output=True, cwd="/mnt/c")
    run.update({"ended": time.time(), "stopped": True})
    write_run(run)
    print(f"stopped run {args.name} (eu5.exe pid {run['pid']})")


def cmd_headless_clean(args, state):
    runs = read_runs()
    names = set(args.names)
    unknown = names - {r["name"] for r in runs}
    if unknown:
        raise GameError(f"no headless run named {', '.join(sorted(unknown))}")
    doomed = [r for r in runs if r["name"] in names or (args.ended and "ended" in r)]
    if not doomed:
        print("nothing to clean. Name runs, or pass --ended for every run that ended")
        return
    running = [r["name"] for r in doomed if run_state(r) == "running"]
    if running:
        raise GameError(f"run {', '.join(running)} has not ended; pdx-game headless stop NAME ends it first")
    for r in doomed:
        print(f"{r['name']}  {r['userdir']}")
    if not args.approved:
        print(f"{len(doomed)} run folder(s). Add --approved to send them to the Recycle Bin")
        return
    for r in doomed:
        if Path(r["userdir"]).exists():
            path = to_win(Path(r["userdir"])).replace("'", "''")
            proc = subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                                   "$ErrorActionPreference = 'Stop'; Add-Type -AssemblyName Microsoft.VisualBasic; "
                                   f"[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory('{path}', "
                                   "'OnlyErrorDialogs', 'SendToRecycleBin')"],
                                  capture_output=True, text=True, cwd="/mnt/c")
            if proc.returncode:
                raise GameError("recycle failed: " + (proc.stderr or proc.stdout).strip()[:400])
        (headless_registry() / f"{r['name']}.json").unlink(missing_ok=True)
    print(f"sent {len(doomed)} run folder(s) to the Recycle Bin")


# ---------------------------------------------------------------- background jobs
# Every command that can hang runs as a detached job. The caller gets the job id and the one next step at
# once, so no caller sits in a long command. Only one game job runs at a time: a command that finds one
# still running starts nothing and names it. Several commands in order go in one `run` chain, which is
# one job. The job writes its output and exit code to files under STATE_DIR/jobs. The job process finds its job id in JOB_ENV and runs the command in place.
# FOREGROUND holds the commands that take no command lock and do not wait on the bridge or the game.
# idle-sleep is here because note_use already starts it as a detached process.
FOREGROUND = {"status", "probe", "ping", "wait", "job", "jobs", "saves", "savedata", "battle-sim", "idle-sleep"}
JOB_ENV = "PDX_GAME_JOB"


def add_ping_overrides(parser) -> None:
    """The flags of every command that can hang: the ping overrides."""
    parser.add_argument("--ping-interval", type=float, metavar="SECONDS",
                        help="seconds between liveness probes for this command (default: `pdx-game ping`)")
    parser.add_argument("--ping-failures", type=int, metavar="N",
                        help="probes in a row with Not Responding and no progress before this command reports "
                             "the game as not responding; the command keeps waiting (default: `pdx-game ping`)")


def cmd_ping(args, state):
    """Show or set the ping rule. It writes its own file, so it needs no lock."""
    s = ping_settings()
    if args.interval is not None or args.failures is not None:
        if (args.interval is not None and args.interval <= 0) or (args.failures is not None and args.failures < 1):
            raise GameError("--interval must be above 0 and --failures at least 1")
        try:
            saved = json.loads(ping_file().read_text())
        except (FileNotFoundError, ValueError):
            saved = {}
        if args.interval is not None:
            saved["interval"] = args.interval
        if args.failures is not None:
            saved["failures"] = args.failures
        ping_file().parent.mkdir(parents=True, exist_ok=True)
        tmp = ping_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(saved))
        tmp.replace(ping_file())
        s = ping_settings()
    print(f"ping: {ping_rule_text(s)}")


def ping_rule_text(s: dict) -> str:
    return (f"reported as not responding after {s['failures']} failed probes in a row, {s['interval']:g} s apart "
            f"(defaults {PING_DEFAULTS['failures']} and {PING_DEFAULTS['interval']:g} s)")
JOB_RUNNING = 3   # the exit code of `wait` and `job` while the job still runs


def wait_hint(job_id: str) -> str:
    """The one way to wait for a job to end. A plain `wait` returns within 60 s, and a shell loop around it
    spun forever on a job that had failed (2026-12-02), so the hint never says to repeat a wait."""
    return (f"run `pdx-game wait {job_id} --until-done` as a background command. It ends when the job ends "
            "and exits with the job's own exit code. Do not repeat `wait` in a shell loop")


def jobs_dir() -> Path:
    return STATE_DIR / "jobs"


def read_job(job_id: str) -> dict:
    try:
        return json.loads((jobs_dir() / f"{job_id}.json").read_text())
    except FileNotFoundError:
        raise GameError(f"no job '{job_id}' (pdx-game jobs lists them)")


def write_job(job: dict) -> None:
    path = jobs_dir() / f"{job['id']}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(job, indent=1))
    tmp.replace(path)


def job_ids() -> list[str]:
    """Job ids, oldest first. An id starts with the start time, so the name order is the time order."""
    if not jobs_dir().is_dir():
        return []
    return sorted(p.stem for p in jobs_dir().glob("*.json"))


def job_status(job: dict) -> str:
    if "exit" in job:
        return f"done, exit {job['exit']}"
    if pid_alive(job["pid"]):
        return f"running for {time.time() - job['started']:.0f} s"
    return "ended without an exit code (the job process was killed)"


# Commands that watch the game beside other jobs. They take the lock only for a short read, so they
# neither block nor wait for a game job.
MONITORS = {"watch", "stall-watch"}
# Commands that run beside game jobs: the monitors, and headless runs, which never use the user's game.
NOT_GAME_JOBS = MONITORS | {"headless"}


def start_job(args, argv: list[str]) -> str:
    """Start the command in a detached child. Returns the job id."""
    jobs_dir().mkdir(parents=True, exist_ok=True)
    base = f"{time.strftime('%Y%m%d-%H%M%S')}-{args.cmd}"
    job_id, n = base, 1
    while (jobs_dir() / f"{job_id}.json").exists():
        n += 1
        job_id = f"{base}-{n}"
    out = jobs_dir() / f"{job_id}.out"
    if args.cmd == "effect" and args.script == "-":
        # The child cannot read the caller's stdin after the caller returns
        script = jobs_dir() / f"{job_id}.effect.txt"
        script.write_text(sys.stdin.read(), encoding="utf-8")
        argv[len(argv) - 1 - argv[::-1].index("-")] = str(script)
    with open(out, "w") as fh:
        proc = subprocess.Popen([sys.executable, "-m", "pdx_game.cli", *argv],
                                stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                start_new_session=True,
                                env={**os.environ, JOB_ENV: job_id, "PYTHONUNBUFFERED": "1"})
    write_job({"id": job_id, "command": " ".join(argv), "pid": proc.pid,
               "started": time.time(), "out": str(out)})
    return job_id


def job_trailer(job_id: str) -> str:
    return f"[pdx-game job {job_id}] exit "


def follow_job(job_id: str, deadline: float | None = None) -> int | None:
    """Print the job's output as it grows, until the job ends or the deadline passes. Leaves out the
    exit-code line. Returns the exit code, 1 for a job killed without one, or None at the deadline."""
    job = read_job(job_id)
    trailer = job_trailer(job_id)
    offset, rest = 0, b""

    def drain():
        nonlocal offset, rest
        try:
            with open(job["out"], "rb") as f:
                f.seek(offset)
                data = f.read()
        except FileNotFoundError:
            return
        offset += len(data)
        lines = (rest + data).split(b"\n")
        rest = lines.pop()
        for line in lines:
            text = line.decode("utf-8", errors="replace")
            if not text.startswith(trailer):
                print(text, flush=True)
    while True:
        drain()
        job = read_job(job_id)
        if "exit" in job or not pid_alive(job["pid"]):
            drain()
            if rest and not rest.decode(errors="replace").startswith(trailer):
                print(rest.decode("utf-8", errors="replace"), flush=True)
            return job.get("exit", 1)
        if deadline is not None and time.time() >= deadline:
            return None
        time.sleep(0.2)


def running_game_job() -> dict | None:
    """The newest job that still runs and is not a monitor, or None."""
    for job_id in reversed(job_ids()):
        try:
            job = read_job(job_id)
        except (GameError, ValueError):
            continue
        if "exit" not in job and job["command"].split()[0] not in NOT_GAME_JOBS and pid_alive(job["pid"]):
            return job
    return None


def run_as_job(args, argv: list[str]) -> int:
    """The caller side of every command that can hang: refuse while a game job runs, else start the job and
    print its id and the one next step. The check and the start run under one file lock, so two callers
    at the same moment cannot both start."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "start.lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        busy = None if args.cmd in NOT_GAME_JOBS else running_game_job()
        if busy:
            print(f"error: job {busy['id']} (`{busy['command'][:80]}`) still runs and holds the game, "
                  "so pdx-game started nothing.\n"
                  f"Next: {wait_hint(busy['id'])}. When that wait ends, run this command again.\n"
                  f"To run several commands in order, put them in one chain: {CHAIN_EXAMPLE}", file=sys.stderr)
            return 1
        job_id = start_job(args, argv)
    print(f"job {job_id} started: {' '.join(argv)[:100]}\n"
          f"Next: {wait_hint(job_id)}.")
    if args.cmd not in ("run", "headless"):
        print(f"Start no other game command until then. To run several commands in order, use one chain: "
              f"{CHAIN_EXAMPLE}")
    return 0


def finish_job(job_id: str, code: int) -> None:
    """Called in the job process: record the exit code after the command's own output."""
    print(f"{job_trailer(job_id)}{code}", flush=True)
    try:
        job = read_job(job_id)
    except GameError:
        return
    job.update({"exit": code, "ended": time.time()})
    write_job(job)


def cmd_wait(args, state):
    """Print a job's output and state. `wait` waits up to 60 s, `job` not at all, and `wait --until-done` until
    the job ends."""
    ids = job_ids()
    if not ids:
        raise GameError("there are no jobs yet")
    job_id = args.id
    if not job_id and args.until_done:
        # A wait with no end must not guess its job
        raise GameError("wait --until-done needs the job id: pdx-game wait ID --until-done. "
                        f"The newest job is {ids[-1]}; `pdx-game jobs` lists them")
    if not job_id:
        job_id = ids[-1]
        print(f"no job id given; showing the newest job, {job_id} (`{read_job(job_id)['command'][:80]}`)",
              file=sys.stderr, flush=True)
    elif job_id not in ids:
        raise GameError(f"there is no job '{job_id}'. The newest job is {ids[-1]}; `pdx-game jobs` lists them")
    code = follow_job(job_id, None if args.until_done else time.time() + args.timeout)
    if code is None:
        job = read_job(job_id)
        print(f"job {job_id} is STILL RUNNING ({job_status(job)}); it has not finished.\n"
              f"Next: {wait_hint(job_id)}.")
        return JOB_RUNNING
    print(f"job {job_id}: {job_status(read_job(job_id))}")
    return code


def cmd_jobs(args, state):
    for job_id in job_ids()[-args.n:]:
        job = read_job(job_id)
        print(f"{job_id}  pid {job['pid']}  {job_status(job)}  {job['command'][:80]}")


# ---------------------------------------------------------------- chains
# `pdx-game run "STEP; STEP; ..."` runs pdx-game commands in order in one job that holds the command lock
# from the first step to the last. So no other command can come between two steps, and the caller writes
# no shell loop. Steps split at ";" and at line ends. `every SPAN until DATE { STEPS }` repeats STEPS after
# a run-to to each date SPAN apart. Each step's output goes to its own file, named by the game date.
CHAIN_DENY = {"run", "headless", "watch", "stall-watch", "status", "probe", "ping", "wait", "job", "jobs", "idle-sleep"}
CHAIN_PUNCT = ";{}\n"
EVERY_SPAN = re.compile(r"\+?(\d+)([dmy])")
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")
DATE_PATTERN = r"(?:(\d{3,4})-(\d\d)-(\d\d)|(\d{1,2}) (" + "|".join(MONTHS) + r"),? (\d{3,4}))\b"
# The game date that a step reports: "ok, game date 3 April, 1337", "paused at 1337-05-01", "saved at ..."
STEP_DATE = re.compile(r"(?:\bat|game date) " + DATE_PATTERN)
CHAIN_EXAMPLE = 'pdx-game run "run-to 1337-04-16; effect f.txt; run-to +14d; effect f.txt"'


class UsageError(Exception):
    """A command line that argparse rejects. Carries the parser that rejected it."""

    def __init__(self, parser, message: str):
        super().__init__(message)
        self.parser = parser


class Parser(argparse.ArgumentParser):
    """Raises UsageError instead of printing the usage and exiting, so main can say which commands take a flag."""

    def error(self, message):
        raise UsageError(self, message)


@dataclass
class Every:
    amount: int
    unit: str
    until: tuple[int, int, int]
    body: list
    run_to_options: list = field(default_factory=list)   # flags for each run-to of the block, e.g. --speed 4


def chain_tokens(text: str) -> list[str]:
    """Shell-style words of a chain. ; { } and line ends come out as single-character words.
    A line that starts with # is a comment."""
    text = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    lex = shlex.shlex(text, posix=True, punctuation_chars=CHAIN_PUNCT)
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    try:
        words = list(lex)
    except ValueError as e:
        raise GameError(f"the chain has an open quote ({e})")
    out = []
    for w in words:
        out.extend(w if w and set(w) <= set(CHAIN_PUNCT) else [w])
    return out


def parse_chain(text: str) -> list:
    """The chain as a list of steps (lists of words) and Every blocks. Checks every step before any runs."""
    words = iter(chain_tokens(text))
    nodes = parse_block(words, closed=False)
    if not nodes:
        raise GameError(f"the chain has no steps. Example: {CHAIN_EXAMPLE}")
    return nodes


def parse_block(words, closed: bool) -> list:
    nodes, cur = [], []

    def flush():
        if cur:
            check_step(cur)
            nodes.append(list(cur))
            cur.clear()
    for w in words:
        if w in (";", "\n"):
            flush()
        elif w == "{":
            header = list(cur)
            cur.clear()
            nodes.append(parse_every(header, parse_block(words, closed=True)))
        elif w == "}":
            if not closed:
                raise GameError("the chain has a } without its {")
            flush()
            return nodes
        else:
            cur.append(w)
    if closed:
        raise GameError("the chain has a { without its }")
    flush()
    return nodes


def parse_every(header: list[str], body: list) -> Every:
    form = "every SPAN until DATE [RUN-TO FLAGS] { STEPS }, e.g. every +1d until 1337-06-01 --speed 4 { effect f.txt }"
    if len(header) < 4 or header[0] != "every" or header[2] != "until":
        raise GameError(f"a {{ block needs the form {form}; got: {' '.join(header) or 'nothing'} {{")
    span = EVERY_SPAN.fullmatch(header[1])
    if not span or int(span[1]) < 1:
        raise GameError(f"the span of every must be like +14d, +1m or +1y; got {header[1]!r}")
    until, name = parse_checkpoint(header[3])
    if name:
        raise GameError(f"until takes a date without a save name; got {header[3]!r}")
    if not body:
        raise GameError(f"the every block has no steps: {form}")
    options = header[4:]
    if options and len(parse_step(["run-to", header[3], *options]).checkpoints) > 1:
        raise GameError(f"after the date, every takes only run-to flags such as --speed 4; got {' '.join(options)!r}")
    return Every(int(span[1]), span[2], until, body, options)


def parse_step(words: list[str]) -> argparse.Namespace:
    try:
        return build_parser().parse_args(words)
    except UsageError as e:
        raise GameError(f"step `{shlex.join(words)}`: {usage_text(e, words)}")


def check_step(words: list[str]) -> None:
    if words[0] in CHAIN_DENY:
        raise GameError(f"step `{shlex.join(words)}`: {words[0]} cannot be a chain step")
    args = parse_step(words)
    if args.cmd == "effect":
        if args.script == "-":
            raise GameError("a chain step cannot read stdin (effect -); put the effect in a file")
        missing_effect_file(args.script)


def date_in_text(text: str) -> str:
    """The game date that a step's output reports last, as YYYY-MM-DD, or "". `date` prints the bare date.
    The last one counts: run-to prints its start date ("speed set to 5 at ...") before "paused at"."""
    m = ([None] + list(STEP_DATE.finditer(text)))[-1] or re.match(DATE_PATTERN, text)
    if not m:
        return ""
    g = m.groups()
    if g[0]:
        return f"{int(g[0])}-{g[1]}-{g[2]}"
    return f"{int(g[5])}-{MONTHS.index(g[4]) + 1:02d}-{int(g[3]):02d}"


class Tee(io.TextIOBase):
    def __init__(self, *streams):
        self.streams = streams

    def write(self, text):
        for s in self.streams:
            s.write(text)
        return len(text)

    def flush(self):
        for s in self.streams:
            s.flush()


class ChainStop(GameError):
    def __init__(self, message: str, code: int):
        super().__init__(message)
        self.code = code


class Chain:
    def __init__(self, out_dir: Path):
        self.out_dir = out_dir
        self.n = 0
        self.date = ""   # the game date that the last step reported, as YYYY-MM-DD, or ""

    def run(self, nodes: list) -> None:
        for node in nodes:
            if isinstance(node, Every):
                self.every(node)
            else:
                self.step(node)

    def every(self, node: Every) -> None:
        """The dates are start + SPAN, start + 2 SPAN and so on, so a late pause does not shift the later
        dates. A date that the game already reached is skipped: at speed 5 a one-day run-to pauses a day late,
        and the next run-to then had nothing to run, which gave every sample twice (2026-12-02)."""
        start = locked_step(script_date)
        now, k = start, 0
        while True:
            k += 1
            target = add_span(start, k * node.amount, node.unit)
            if day_number(*target) > day_number(*node.until):
                return
            if day_number(*target) <= day_number(*now):
                print(f"every: skipped {'{}-{:02d}-{:02d}'.format(*target)}; the game is already at "
                      f"{'{}-{:02d}-{:02d}'.format(*now)}. For exact days, put --speed 4 after the until date",
                      flush=True)
                continue
            self.step(["run-to", "{}-{:02d}-{:02d}".format(*target), *node.run_to_options])
            self.run(node.body)
            reported = re.fullmatch(r"(\d+)-(\d+)-(\d+)", self.date)
            now = tuple(int(x) for x in reported.groups()) if reported else locked_step(script_date)

    def step(self, words: list[str]) -> None:
        self.n += 1
        label = shlex.join(words)
        args = parse_step(words)
        print(f"== step {self.n}: {label}", flush=True)
        out, err = io.StringIO(), io.StringIO()
        saved = dict(PING_OVERRIDE)
        for key in ("interval", "failures"):
            if getattr(args, f"ping_{key}", None) is not None:
                PING_OVERRIDE[key] = getattr(args, f"ping_{key}")
        try:
            with redirect_stdout(Tee(sys.stdout, out)), redirect_stderr(Tee(sys.stderr, out, err)):
                try:
                    code = run_command(args)
                except Exception as e:  # a bug in one step must still stop the chain with a report
                    print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
                    code = 1
        finally:
            PING_OVERRIDE.clear()
            PING_OVERRIDE.update(saved)
        text = out.getvalue()
        date = self.date = date_in_text(text)
        path = self.out_dir / (f"{self.n:02d}-{args.cmd}" + (f"-{date}" if date else "") + ".txt")
        path.write_text(text, encoding="utf-8")
        if code:
            reason = (err.getvalue().strip().splitlines() or [f"exit code {code}"])[-1]
            raise ChainStop(f"the chain stopped at step {self.n}, `{label}`: {reason}\n"
                            f"The later steps did not run. Step outputs: {self.out_dir}", code)


def cmd_run(args, state):
    """Run the chain under one hold of the command lock."""
    text = "\n".join(args.steps)
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8-sig") + "\n" + text
    try:
        nodes = parse_chain(text)
    except GameError as e:
        if len(args.steps) > 1:
            raise GameError(f"{e}\nThe shell gave the chain as {len(args.steps)} arguments. "
                            f"Put the whole chain in one quoted argument: {CHAIN_EXAMPLE}")
        raise
    job = os.environ.get(JOB_ENV) or time.strftime("%Y%m%d-%H%M%S-run")
    out_dir = Path(args.out) if args.out else jobs_dir() / f"{job}.steps"
    out_dir.mkdir(parents=True, exist_ok=True)
    chain = Chain(out_dir)
    with CommandLock():
        try:
            chain.run(nodes)
        except ChainStop as e:
            print(f"error: {e}", file=sys.stderr)
            return e.code
    print(f"chain done: {chain.n} steps. Step outputs: {out_dir}")
    return 0


def build_parser() -> "Parser":
    ap = Parser(
        prog="pdx-game", description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Every command that uses the game starts a job and returns at once with the job id.\n"
        "Then run `pdx-game wait ID --until-done` as a background command. It prints the result when the job\n"
        "ends and exits with the job's own exit code. Do not repeat `wait` in a shell loop.\n"
        "Only one game job runs at a time; a command started while one runs fails and names it.\n"
        "To run more than one command, use ONE chain. It is one job that runs the steps in order:\n"
        f"  {CHAIN_EXAMPLE}\n"
        "Do not chain pdx-game calls with && or a shell loop. See `pdx-game run --help`.")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def add(name, fn, help, timeout=None):
        p = sub.add_parser(name, help=help, description=help)
        p.set_defaults(fn=fn)
        if timeout is not None:
            p.add_argument("--timeout", type=float, default=timeout,
                           help=f"seconds to wait for the game to answer (default {timeout:g})")
        if name not in FOREGROUND:
            add_ping_overrides(p)
        return p

    add("status", cmd_status, "game process, lock holder, bridge and launch history (takes no lock)")
    p = add("run", cmd_run, "run several pdx-game commands in order as one job. Each step starts when the "
            "one before it is done, and no other command can come between two steps. The first failed "
            "step stops the chain. Each step's output is printed and saved to its own file, named by step "
            "number, command and game date")
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.epilog = ("Steps split at ';' and at line ends. Quote an effect text inside a step with single quotes.\n"
                "  pdx-game run \"run-to 1337-04-16; effect f.txt; run-to 1337-04-30; effect f.txt\"\n"
                "Repeat steps at each date SPAN apart (it runs to the date, then the steps), up to DATE:\n"
                "  pdx-game run \"every +14d until 1337-06-01 { effect f.txt }\"\n"
                "Run-to flags after the date apply to each run-to of the block. Speed 4 stops on each exact day:\n"
                "  pdx-game run \"every +1d until 1337-04-30 --speed 4 { effect f.txt }\"\n"
                "A steps file takes one step per line; a line that starts with # is a comment:\n"
                "  pdx-game run --file steps.txt")
    p.add_argument("steps", nargs="*", metavar="STEPS", help="the steps, in one quoted argument")
    p.add_argument("--file", metavar="FILE", help="read the steps from this file")
    p.add_argument("--out", metavar="DIR",
                   help="folder for the step output files (default: the job folder, printed at the end)")
    p = add("wait", cmd_wait, "print a job's output when it ends; waits up to 60 s. Exit code: the job's "
            "own, or 3 with STILL RUNNING when the job has not ended. To wait for the end, run "
            "`pdx-game wait ID --until-done` as a background command")
    p.add_argument("id", nargs="?", help="job id (default: the newest job; --until-done needs it)")
    p.add_argument("--until-done", action="store_true",
                   help="wait until the job ends, with no time limit, and exit with the job's own exit code. "
                   "Run it as a background command, not in the foreground")
    p.add_argument("--timeout", type=float, default=60, metavar="SECONDS", help=argparse.SUPPRESS)
    p = add("job", cmd_wait, "print a job's output so far, without waiting. "
            "Exit code: the job's own, or 3 while it still runs")
    p.add_argument("id", nargs="?", help="job id (default: the newest job)")
    p.set_defaults(timeout=0, until_done=False)
    p = add("ping", cmd_ping, "show or set the ping rule: the game counts as not responding only after "
            "FAILURES probes in a row show Not Responding and no new CPU time or debug.log change, INTERVAL s "
            "apart. A responding probe or one with progress resets the count. A command reports the change "
            "and keeps waiting. Commands take --ping-interval and --ping-failures to override it")
    p.add_argument("--interval", type=float, metavar="SECONDS", help="seconds between probes (default 5)")
    p.add_argument("--failures", type=int, metavar="N", help="failed probes in a row (default 3)")
    p = add("jobs", cmd_jobs, "list the background jobs, newest last")
    p.add_argument("-n", type=int, default=20, help="how many jobs to list (default 20)")
    p = add("probe", cmd_probe, "read the game process, debug.log and crash reporter (no lock, no bridge)")
    p.add_argument("--watch", type=float, metavar="SECONDS", help="take one reading every SECONDS until stopped")
    p.add_argument("--out", help="with --watch: append CSV rows to this file instead of printing them")
    p = add("inject", cmd_inject, "write the bridge into a local mod of the active playset")
    p.add_argument("--mod", help="mod folder name (default: first local enabled mod)")
    add("remove", cmd_remove, "delete the bridge files")
    p = add("watch", cmd_watch, "re-inject the bridge whenever something removes it")
    p.add_argument("--duration", type=float, default=3600)
    p = add("launch", cmd_launch, "start a new observer game (or, with --play, a played game) and pause it. "
            "To start from a save, use `pdx-game load <save>`", timeout=600)
    p.add_argument("--play", metavar="TAG",
                   help="play this country instead of observing, to test GUI that needs a player (example: FRA)")
    p.add_argument("--approved", action="store_true", help="the user approved this launch")
    p.add_argument("--reason", help="why a restart is needed within the cooldown")
    p.add_argument("--running", action="store_true", help="leave the game unpaused")
    p.add_argument("--speed", type=int, default=5,
                   help="game speed to set before the first unpause (OnSetGameSpeed value); default 5, the fastest")
    p.add_argument("--observe-flag", action="store_true",
                   help="use -observe (faster, but pause does not hold)")
    p.add_argument("--no-lint", action="store_true",
                   help="skip the pdx-lint check on the dev mod in the working directory")
    p.add_argument("--playset", help="push the current playset, then make this playset active before the launch "
                   "(playset pop restores the old one)")
    p.add_argument("--keep-popups", action="store_true",
                   help="with --play: leave event windows and message popups for the player to answer "
                   "(default: the bridge answers them, so they never stop the clock)")
    p = add("load", cmd_load, "start the game on an existing save, enter observer mode and pause it", timeout=1800)
    p.add_argument("save", help="save file name in 'save games', with or without .eu5")
    p.add_argument("--playset", help="push the current playset, then make this playset active before the load")
    p.add_argument("--approved", action="store_true", help="the user approved this game start")
    p.add_argument("--speed", type=int, default=5,
                   help="game speed to set after the load (OnSetGameSpeed value); default 5, the fastest")
    p.add_argument("--observe", action=argparse.BooleanOptionalAction, default=True,
                   help="enter observer mode through the lobby Observe button (default: yes). --no-observe "
                   "presses Start, which plays the country that the save preselects")
    p.add_argument("--play", metavar="TAG",
                   help="play this country: enter observer mode, then run the console command `tag TAG`")
    p.add_argument("--keep-popups", action="store_true",
                   help="with --play or --no-observe: leave event windows and message popups for the player")
    p = add("popups", cmd_popups, "answer event windows and message popups automatically in a played game, "
            "or leave them to the player")
    p.add_argument("mode", choices=["on", "off", "status"],
                   help="on: events take the default option, messages OK, peace and loan offers are declined")
    ps = sub.add_parser("playset", help="list, activate, create, push and pop playsets in playsets.json",
                        description="List, activate, create, push and pop playsets. "
                        "The commands that change files refuse while the game runs.")
    pss = ps.add_subparsers(dest="playset_cmd", required=True)

    def add_ps(name, fn, help):
        q = pss.add_parser(name, help=help, description=help)
        q.set_defaults(fn=fn)
        add_ping_overrides(q)
        return q
    add_ps("list", cmd_playset_list, "print each playset with its enabled mods and DLC; * marks the active one")
    q = add_ps("activate", cmd_playset_activate, "make this playset the only active one")
    q.add_argument("name")
    add_ps("push", cmd_playset_push, "save the active playset name and continue_game.json on the stack")
    add_ps("pop", cmd_playset_pop, "restore the newest stack entry: the active playset and continue_game.json")
    q = add_ps("create", cmd_playset_create, "copy a playset under a new name, not active, with changes")
    q.add_argument("name", help="name of the new playset")
    q.add_argument("--from", dest="source", required=True, metavar="EXISTING", help="playset to copy")
    q.add_argument("--dlc-on", action="extend", nargs="+", default=[], metavar="ID", help="paradoxAppId values to enable")
    q.add_argument("--dlc-off", action="extend", nargs="+", default=[], metavar="ID", help="paradoxAppId values to disable")
    q.add_argument("--add-mod", action="extend", nargs="+", default=[], metavar="PATH_OR_NAME",
                   help="mod folder path, or a folder name, metadata name or id of a local or workshop mod")
    q.add_argument("--remove-mod", action="extend", nargs="+", default=[], metavar="PATH_OR_NAME",
                   help="mod path, folder name or display name in the copied playset")
    add("quiet",cmd_quiet, "silence the repeated variable warnings for names the dev mod does not use")
    p = add("quit", cmd_quit, "stop the game process")
    p.add_argument("--approved", action="store_true", help="the user approved this quit")
    p = add("effect", cmd_effect, "run an effect; prints its debug_log lines", timeout=30)
    p.add_argument("script", help="effect text, a file path, or - for stdin")
    p.add_argument("--decode", action="store_true",
                   help="strip text markup and expand STRINGPAIRLIST tooltip bodies (factor breakdowns)")
    add("pause", cmd_pause, "pause the game and keep it paused", timeout=30)
    add("unpause", cmd_pause, "unpause the game and keep it running", timeout=30)
    p = add("release", cmd_release, "stop holding pause or unpause; the player controls it. "
            "The bridge then sleeps until the next command", timeout=30)
    p.add_argument("--keep-bridge", action="store_true",
                   help="keep the bridge awake (it polls at its tier, and the game can stutter)")
    add("sleep", cmd_release, "the same as release: drop the wishes and put the bridge to sleep", timeout=30)
    add("wake", cmd_wake, "wake a sleeping bridge now (any command that needs it also does)", timeout=30)
    add("date", cmd_date, "print the game date", timeout=30)
    p = add("poll", cmd_poll, "show or set how often the bridge runs its command file (seconds); "
            "run-to and stall-watch ask for their own tier while they run", timeout=60)
    p.add_argument("tier", type=int, nargs="?", choices=POLL_TIERS,
                   help=f"seconds between polls; one of {', '.join(map(str, POLL_TIERS))} (default {DEFAULT_POLL})")
    p = add("speed", cmd_speed, "set the game speed (OnSetGameSpeed value)", timeout=60)
    p.add_argument("speed", type=int)
    p = add("console", cmd_console, "run console commands", timeout=60)
    p.add_argument("commands", nargs="+", help="one argument per console command")
    p = add("save", cmd_save, "save the game under a name and record it in the save manifest", timeout=300)
    p.add_argument("name")
    p.add_argument("--purpose", default="", help="why the save exists; shown by `saves`")
    p.add_argument("--keep", action="store_true", help="record it as keep (default: delete, for test saves)")
    sv = sub.add_parser("saves", help="list, mark and prune the saves that pdx-game wrote",
                        description="List, mark and prune the saves that pdx-game wrote (the save manifest). "
                        "prune sends the saves marked delete to the Recycle Bin, and only with --approved.")
    svs = sv.add_subparsers(dest="saves_cmd")
    sv.set_defaults(fn=cmd_saves_list, status=None)
    q = svs.add_parser("list", help="print each save with status, size and game date, and the totals")
    q.set_defaults(fn=cmd_saves_list)
    q.add_argument("--status", choices=SAVE_STATUSES)
    for status in SAVE_STATUSES:
        q = svs.add_parser(status, help=f"mark saves {status}")
        q.set_defaults(fn=cmd_saves_mark)
        q.add_argument("names", nargs="+", metavar="NAME")
        q.add_argument("--reason", default="")
    q = svs.add_parser("prune", help="send the saves marked delete to the Recycle Bin (needs --approved)")
    q.set_defaults(fn=cmd_saves_prune)
    q.add_argument("--approved", action="store_true", help="the user approved this prune")
    savecmd.register(sub, SAVE_DIR)
    battlecmd.register(sub)
    hl = sub.add_parser("headless", help="run eu5.exe with no graphics in its own user folder for a set number of "
                        "months, and list, show, stop and clean those runs",
                        description="Headless runs: eu5.exe with -nographics as an observer game that runs a set "
                        "number of months and exits. Each run gets its own user folder, pdx_settings.json and "
                        "playsets.json, so the real playsets.json is never touched. Several runs can go at once. "
                        "The bridge, console, effect and GUI commands do not apply to headless runs. "
                        f"Runs go to {HEADLESS_ROOT} (PDX_HEADLESS_ROOT or --root changes it).")
    hls = hl.add_subparsers(dest="headless_cmd", required=True, metavar="ACTION")
    q = hls.add_parser("start", help="start a run as a job; the job prints each NEW YEAR line and a report at the end",
                       description="Start a headless run as a job. It does not block or use the user's game. "
                       "The job prints each NEW YEAR line of game.log and, when eu5.exe exits, the paths of the "
                       "saves and logs and the mod mount checks.")
    q.set_defaults(fn=cmd_headless_start)
    q.add_argument("--months", type=int, default=12, help="months to run before the game exits (default 12)")
    q.add_argument("--seed", type=int, default=101, help="random seed, for repeatable A/B runs (default 101)")
    q.add_argument("--save-at", action="append", metavar="DATE",
                   help="save on this date: 1347-04-01, 1347.04.01 or a bare year like 1400. Repeatable")
    q.add_argument("--mod", action="append", metavar="PATH",
                   help="mod folder (WSL or Windows path) with .metadata/metadata.json. Repeatable, in load "
                   f"order (default {HEADLESS_MOD}, or PDX_HEADLESS_MOD)")
    q.add_argument("--dlc", action="append", metavar="ID",
                   help=f"paradoxAppId to enable. Repeatable; it replaces the default list ({', '.join(HEADLESS_DLC)})")
    q.add_argument("--extra", action="append", metavar="ARG",
                   help="one more eu5.exe argument. Write it with '=': --extra=-profile_ticktasks. Repeatable")
    q.add_argument("--rule", action="append", metavar="RULE=SETTING",
                   help="game rule for the run, like ai_aggression=ai_high_aggression. Repeatable. "
                   f"Default {', '.join(f'{k}={v}' for k, v in HEADLESS_RULES.items())}; other rules keep the "
                   "game's default")
    q.add_argument("--name", help="run name and folder name (default: start time and seed)")
    q.add_argument("--root", help=f"folder for the run folders (default {HEADLESS_ROOT})")
    q = hls.add_parser("list", help="list the runs: state, months, seed, saves, last NEW YEAR line, folder")
    q.set_defaults(fn=cmd_headless_list, foreground=True)
    q = hls.add_parser("show", help="print where a run keeps its saves and logs, and its mount and error checks")
    q.set_defaults(fn=cmd_headless_show, foreground=True)
    q.add_argument("name")
    q = hls.add_parser("stop", help="kill the eu5.exe of a running headless run (never the user's game)")
    q.set_defaults(fn=cmd_headless_stop, foreground=True)
    q.add_argument("name")
    q = hls.add_parser("clean", help="send run folders to the Recycle Bin (lists them unless --approved)")
    q.set_defaults(fn=cmd_headless_clean, foreground=True)
    q.add_argument("names", nargs="*", metavar="NAME")
    q.add_argument("--ended", action="store_true", help="every run that ended or was stopped")
    q.add_argument("--approved", action="store_true", help="the user approved this clean")
    p = add("run-to", cmd_run_to, "run to each checkpoint date, pause there and save when named. One run-to "
            "at a time; to run effects between dates, use `pdx-game run`", timeout=3600)
    p.add_argument("checkpoints", nargs="+", metavar="DATE[:SAVE]", help="a date like 1342-01-01, or a span like +30d, +6m or +2y that counts from the "
                   "checkpoint before it (the first from today); :NAME saves there")
    p.add_argument("--speed", type=int, default=5,
                   help="set the game speed first (OnSetGameSpeed value); default 5, the fastest")
    p.add_argument("--poll", type=float, default=30,
                   help="seconds between date reads while the game runs (default 30); run-to asks for the "
                   "slowest poll tier not above it, and the stop marker ends a leg at once")
    p.add_argument("--purpose", default="", help="recorded with each checkpoint save in the save manifest")
    p = add("stall-watch", cmd_stall_watch,
            "report once when the game date stops while unpause is wanted; run one in the background")
    p.add_argument("--after", type=float, default=60,
                   help="seconds the date may stay still while unpause is wanted (default 60)")
    p.add_argument("--poll", type=float, default=10, help="seconds between reads (default 10)")
    p.add_argument("--max-duration", type=float, default=7200, help="seconds before it exits (default 7200)")
    p.add_argument("--exit-on-alert", action="store_true", help="exit with code 3 on the first alert")
    p = add("profile", cmd_profile, "start, or stop and dump, the script profiler", timeout=120)
    p.add_argument("action", choices=["start", "stop"])
    p = add("screenshot", cmd_screenshot, "capture the game window; prints the PNG path")
    p.add_argument("--max-width", type=int, default=1600)
    p.add_argument("--at", metavar="LOCATION", help="move the camera to this location key first")
    p.add_argument("--zoom", type=int, default=0, help="wheel steps before the shot; positive zooms in")
    p = add("goto", cmd_goto, "move the camera to a location (console goto)", timeout=60)
    p.add_argument("location", help="location key, e.g. mainz")
    p = add("zoom", cmd_zoom, "scroll the mouse wheel over the game; positive zooms in")
    p.add_argument("steps", type=int)
    p = add("gui", cmd_gui, "run GUI data functions, e.g. [OpenLateralView('country_culture')]. "
            "It runs actions and does not print return values; for a value use "
            "effect --decode with debug_log = \"[...]\"", timeout=60)
    p.add_argument("calls", nargs="+", help="one argument per call; the brackets are optional")
    p = add("select", cmd_select, "open the location window of a location", timeout=60)
    p.add_argument("location", help="location key, e.g. paris")
    p = add("hover", cmd_hover, "point at window pixels, capture the tooltip and print the PNG path. "
            "The cursor and the foreground window go back to the user")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("--wait", type=float, default=1.0, help="seconds to wait for the tooltip")
    p.add_argument("--keep", action="store_true",
                   help="leave the cursor and focus on the game and take no shot (the old behaviour)")
    p.add_argument("--max-width", type=int, default=1600)
    p = add("click", cmd_click, "click at window pixels; --right gives a map order to the selected unit. "
            "The cursor and the foreground window go back to the user")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("--right", action="store_true", help="right button")
    p.add_argument("--ctrl", action="store_true", help="hold Ctrl during the click")
    p.add_argument("--shift", action="store_true", help="hold Shift during the click")
    p.add_argument("--wait", type=float, default=0.5, help="seconds to wait after the click")
    p.add_argument("--shot", action="store_true",
                   help="capture the window after the wait, before the cursor goes back; prints the PNG path")
    p.add_argument("--keep", action="store_true", help="leave the cursor and focus on the game")
    p.add_argument("--max-width", type=int, default=1600)
    p = add("action", cmd_action, "run a generic action as the player, as a click on a plain action "
            "button (no recipient or target; an action with a picker opens it)", timeout=60)
    p.add_argument("key", help="generic action key, e.g. call_parliament")

    add("idle-sleep", cmd_idle_sleep, "internal: sleep the bridge after IDLE_SLEEP idle seconds "
        "(started by every command; PDX_GAME_IDLE_SLEEP=0 turns it off)")

    return ap


def flag_owners(ap: argparse.ArgumentParser) -> dict[str, list[str]]:
    """Each option string, with the commands that take it."""
    owners: dict[str, list[str]] = {}

    def walk(parser, name):
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for sub_name, sub in action.choices.items():
                    walk(sub, f"{name} {sub_name}".strip())
            elif name:
                for opt in action.option_strings:
                    if opt not in ("-h", "--help"):
                        owners.setdefault(opt, []).append(name)
    walk(ap, "")
    return owners


def usage_text(e: UsageError, argv: list[str]) -> str:
    """A usage error in plain words: for a flag that this command does not take, the commands that take it."""
    ap = build_parser()
    cmd = next((a for a in argv if not a.startswith("-")), None)
    names = sub_names(ap)
    if cmd not in names:
        if cmd is None:
            return f"give a command. `pdx-game --help` lists them. To run several in order: {CHAIN_EXAMPLE}"
        return f"there is no command '{cmd}'. `pdx-game --help` lists them"
    msg = str(e)
    m = re.match(r"unrecognized arguments: (.*)", msg)
    if m:
        owners = flag_owners(ap)
        lines = []
        for word in m[1].split():
            flag = word.split("=")[0]
            if not flag.startswith("-"):
                lines.append(f"`pdx-game {cmd}` does not take the extra argument '{word}'")
                continue
            takers = [n for n in owners.get(flag, []) if n != cmd]
            lines.append(f"`pdx-game {cmd}` does not take {flag}. "
                         + (f"{flag} belongs to: {', '.join(takers)}" if takers
                            else f"no pdx-game command takes {flag}"))
        if cmd == "run" or any(w in names for w in m[1].split()):
            lines.append(f"Several commands go in one quoted chain: {CHAIN_EXAMPLE}")
        return "\n".join(lines) + f"\n`pdx-game {cmd} --help` lists its options"
    return f"{e.parser.prog}: {msg}\n{e.parser.format_usage().strip()}\n`{e.parser.prog} --help` explains it"


def sub_names(ap: argparse.ArgumentParser) -> set[str]:
    for action in ap._actions:
        if isinstance(action, argparse._SubParsersAction):
            return set(action.choices)
    return set()


def main(argv=None):
    ap = build_parser()
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = ap.parse_args(argv)
    except UsageError as e:
        print(f"error: {usage_text(e, argv)}", file=sys.stderr)
        return 2
    job_id = os.environ.get(JOB_ENV)
    if args.cmd in ("launch", "load") and not job_id:
        # A job that only fails inside reports the mistake one wait later, so check before the job starts
        refusal = game_start_refusal(args.cmd, args, shlex.join(argv))
        if refusal:
            print(f"error: {refusal}\npdx-game started no job.", file=sys.stderr)
            return 1
    if args.cmd not in FOREGROUND and not getattr(args, "foreground", False) and not job_id:
        return run_as_job(args, argv)
    for key in ("interval", "failures"):
        if getattr(args, f"ping_{key}", None) is not None:
            PING_OVERRIDE[key] = getattr(args, f"ping_{key}")
    code = run_command(args)
    if job_id and args.cmd not in FOREGROUND:
        finish_job(job_id, code)
    return code


def run_command(args) -> int:
    try:
        if CommandLock.depth == 0 and (args.cmd not in UNLOCKED or args.cmd in ("run", "run-to")):
            lock_busy_at_once()
        if args.cmd in UNLOCKED:
            # These commands run long. They take the lock per step and save their own state.
            return args.fn(args, load_state()) or 0
        with CommandLock():
            # Read the state under the lock, so a waiting command sees what the holder wrote
            state = load_state()
            try:
                return args.fn(args, state) or 0
            finally:
                note_use(state)
                save_state(state)
    except Timeout as e:
        print(f"timeout: {e}", file=sys.stderr)
        return 2
    except GameError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


UNLOCKED = {"run", "headless", "watch", "run-to", "stall-watch", "saves", "savedata", "battle-sim", "idle-sleep", "status", "probe",
            "ping", "wait", "job", "jobs"}


if __name__ == "__main__":
    sys.exit(main())
