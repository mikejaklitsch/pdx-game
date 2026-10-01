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
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path

from pdx_game import markup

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
PADDING = "x" * 4096

RUN_DIR = USER_DIR / "run"
CMD_FILE = RUN_DIR / "agent_cmd.txt"
ACK_FILE = RUN_DIR / "agent_ack.txt"
START_FILE = RUN_DIR / "agent_start.txt"
LOG_DIR = USER_DIR / "logs"
DEBUG_LOG = LOG_DIR / "debug.log"
ERROR_LOG = LOG_DIR / "error.log"
SAVE_DIR = USER_DIR / "save games"

BRIDGE_GUI = "in_game/gui/agent_bridge.gui"
CMD_GUI = "in_game/gui/agent_bridge_cmd.gui"
REGISTRY = "in_game/gui/scripted_widgets/agent_bridge.txt"
# A temporary copy of the vanilla lobby file. It exists only during a launch.
LOBBY_GUI = "in_game/gui/multiplayer_lobby.gui"
LOBBY_ANCHOR = "\t\t# start - MP when game already started and SP\n"

# Lines 1-3 of a wrapped command are the guard; the caller's line 1 is file line 4.
WRAP_HEADER_LINES = 3

ALWAYS_VISIBLE = "[Not(IsGameSpeedEqualOrGreaterThan('(int32)99'))]"

# The game can miss a hot reload of the one-shot file. The start marker proves
# that a reload happened; without it after NUDGE_AFTER seconds, pdx-game
# writes the file again, NUDGES times at most.
NUDGE_AFTER = 8.0
NUDGES = 3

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

BRIDGE_TEXT = f"""# pdx-game bridge. pdx-game injects and repairs this file; do not edit it.

# Runs run/agent_cmd.txt every 2 seconds, also while the game is paused.
# A constant visible = yes never fires _show, so the expression must be bound.
widget = {{
	name = "agent_bridge"
	size = {{ 0 0 }}
	visible_at_creation = no
	visible = "{ALWAYS_VISIBLE}"
	state = {{ name = _show on_start = "[PdxGuiWidget.TriggerAnimation('agent_poll')]" }}
	state = {{
		name = agent_poll
		duration = 2
		on_finish = "[ExecuteConsoleCommand('run agent_cmd.txt')]"
		next = agent_poll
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

# run-to: pauses on the day the timer variable expires. The game expires it on its
# daily tick, so the pause lands on the exact day, however fast the game runs.
widget = {{
	name = "agent_bridge_pause_at"
	size = {{ 0 0 }}
	visible_at_creation = no
	visible = "[And({PAUSE_TIMER_FIRED}, Not(IsGameUserPaused))]"
	state = {{ name = _show on_start = "[OnPause]" }}
}}
"""

REGISTRY_TEXT = """gui/agent_bridge.gui = agent_bridge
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
# ControlSelected takes the preselected country; `observe` follows in game.
LOBBY_START_CALLS = ["[HideGameRules]", "[HideModsView]", "[GameLobby.Vars.Clear('tab')]",
                     "[LobbyView.ControlSelected]", "[GameLobby.Ready]"]


def lobby_start_text() -> str:
    vanilla = (GAME_DIR / LOBBY_GUI).read_text(encoding="utf-8-sig")
    if vanilla.count(LOBBY_ANCHOR) != 1:
        raise GameError(f"the Start button anchor is not unique in vanilla {LOBBY_GUI}; "
                        "a patch changed the file")
    states = []
    for i, call in enumerate(LOBBY_START_CALLS):
        name = "_show" if i == 0 else f"agent_s{i}"
        nxt = (f"\n\t\t\t\tduration = 0.2\n\t\t\t\tnext = agent_s{i + 1}"
               if i + 1 < len(LOBBY_START_CALLS) else "")
        states.append(f'\t\t\tstate = {{\n\t\t\t\tname = {name}\n'
                      f'\t\t\t\ton_start = "{call}"{nxt}\n\t\t\t}}\n')
    widget = ('\t\twidget = {\n\t\t\tname = "agent_lobby_start"\n\t\t\tsize = { 0 0 }\n'
              f'\t\t\tvisible_at_creation = no\n\t\t\tvisible = "{ALWAYS_VISIBLE}"\n'
              + "".join(states) + "\t\t}\n\n")
    return vanilla.replace(LOBBY_ANCHOR, widget + LOBBY_ANCHOR)


def lobby_closed_ack_text(cid: str) -> str:
    # The child shows only after the lobby closes, so its ack proves the start.
    return f"""# pdx-game one-shot lobby-closed ack (armed, command {cid}).
widget = {{
	name = "agent_bridge_cmd"
	size = {{ 0 0 }}
	visible_at_creation = no
	visible = "{ALWAYS_VISIBLE}"
	widget = {{
		size = {{ 0 0 }}
		visible_at_creation = no
		visible = "[Not(IsLobbyOpen)]"
		state = {{ name = _show on_start = "[ExecuteConsoleCommandsForced('run agent_ack.txt')]" }}
	}}
}}
"""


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
    wait is the number of seconds to wait for a busy lock."""

    def __init__(self, wait: float = 60):
        self.wait = wait

    def __enter__(self):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.fh = open(STATE_DIR / "lock", "w")
        deadline = time.time() + self.wait
        while True:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.time() >= deadline:
                    self.fh.close()
                    raise LockBusy(f"another pdx-game command holds the lock for over {self.wait:.0f} s")
                time.sleep(min(0.5, max(0.05, deadline - time.time())))

    def __exit__(self, *exc):
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


def locked_step(fn):
    """Run fn(state) under the lock with a fresh state, then save the state.
    A long command runs each step this way, so other commands can run between steps."""
    with CommandLock():
        state = load_state()
        try:
            return fn(state)
        finally:
            save_state(state)


# ---------------------------------------------------------------- game process
def game_pid() -> int | None:
    out = subprocess.run(
        ["tasklist.exe", "/FI", "IMAGENAME eq eu5.exe", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, cwd="/mnt/c").stdout
    m = re.search(r'"eu5\.exe","(\d+)"', out)
    return int(m.group(1)) if m else None


def require_running() -> int:
    pid = game_pid()
    if not pid:
        raise GameError("the game is not running (pdx-game launch starts it)")
    return pid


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


def ensure_bridge(state: dict, requested: str | None = None) -> list[str]:
    """Write any missing or changed bridge file. Returns the repaired paths."""
    target = bridge_target(state, requested)
    old = state.get("target")
    if old and old != target.name:
        remove_bridge_files(USER_DIR / "mod" / old)
    state["target"] = target.name
    repaired = []
    for rel, text in ((BRIDGE_GUI, BRIDGE_TEXT), (REGISTRY, REGISTRY_TEXT)):
        path = target / rel
        if read_text(path) != "\ufeff" + text:
            write_bom(path, text)
            repaired.append(rel)
    if not (target / CMD_GUI).exists():
        write_bom(target / CMD_GUI, CMD_IDLE_TEXT)
        repaired.append(CMD_GUI)
    if read_text(CMD_FILE) is None:
        write_bom(CMD_FILE, NOOP_TEXT)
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


def wait_for(tail: LogTail, token: str, timeout: float) -> str:
    start = time.time()
    last_pid_check = start
    while True:
        text = tail.poll()
        if token in text:
            return text
        now = time.time()
        if now - start > timeout:
            raise Timeout(f"no ack within {timeout:.0f} s")
        if now - last_pid_check > 10:
            require_running()
            last_pid_check = now
        time.sleep(0.5)


def parse_ack(text: str, token: str) -> str:
    """Return the game date that the ack line carries."""
    for ln in text.splitlines():
        if token in ln:
            rest = ln.split(token, 1)[1].replace(PADDING, "").replace("x" * 64, "")
            return rest.strip().rstrip("x").strip()
    return "?"


# ---------------------------------------------------------------- commands into the game
def new_id() -> str:
    return str(int(time.time() * 1000))


# Variables that pdx-game sets or reads in script. The GUI reads and the
# localization reads do not count for the engine.
BRIDGE_GLOBALS = ("agent_want_pause", "agent_want_unpause", "agent_pause_armed",
                  "agent_pause_timer", "agent_gui_location")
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


def run_effect(body: str, timeout: float, state: dict) -> tuple[str, list[str], list[str]]:
    """Run an effect through the polling bridge. Returns (date, debug lines, error lines)."""
    require_running()
    woke = ensure_awake(state)
    if woke:
        # The poll runs the command as soon as the game reloads the bridge
        timeout += WAKE_GRACE
    cid = new_id()
    token = f"AGENT_ACK {cid} "
    inner = "\n".join("\t" + ln for ln in body.strip("\n").splitlines())
    wrapped = (
        "if = {\n"
        f"\tlimit = {{ NOT = {{ has_global_variable = agent_cmd_{cid} }} }}\n"
        f"\tset_global_variable = {{ name = agent_cmd_{cid} value = yes days = 30 }}\n"
        f"{inner}\n"
        f"{VARIABLE_TOUCH}"
        f'\tdebug_log = "AGENT_ACK {cid} [GetDateString] {PADDING}"\n'
        "}\n")
    dtail, etail = LogTail(DEBUG_LOG), LogTail(ERROR_LOG)
    write_bom(CMD_FILE, wrapped)
    try:
        text = wait_for(dtail, token, timeout)
    except Timeout:
        errors = [shift_lines(ln) for ln in lines_from(etail.poll(), "agent_cmd.txt")]
        write_bom(CMD_FILE, NOOP_TEXT)
        raise Timeout("the effect gave no ack. If the game started before the bridge "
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


def run_oneshot(build, timeout: float, state: dict, nudge: bool = True) -> str:
    """Arm the one-shot bridge and wait for its ack. Returns the game date.

    build(cid) returns the armed text. It runs agent_start.txt first and
    agent_ack.txt last, and uses oneshot_guard(cid) as its visible expression.
    With nudge, a missing start marker means the game missed the reload, so
    the file is written again. nudge=False is for text without a start marker.
    """
    require_running()
    if ensure_awake(state):
        # An empty effect proves that the game reloaded the bridge files
        run_effect("", WAKE_GRACE, state)
    target = bridge_target(state)
    cid = new_id()
    start_token = f"AGENT_CSTART {cid} "
    token = f"AGENT_CACK {cid} "
    write_bom(START_FILE, f'debug_log = "AGENT_CSTART {cid} {PADDING}"\n')
    # The ack reads the variable it sets: a variable that no script reads
    # puts a "set but never used" line in error.log on every command.
    write_bom(ACK_FILE,
              f"set_global_variable = {{ name = agent_cack_{cid} value = yes days = 30 }}\n"
              f"if = {{\n\tlimit = {{ has_global_variable = agent_cack_{cid} }}\n"
              f'\tdebug_log = "AGENT_CACK {cid} [GetDateString] {PADDING}"\n}}\n')
    dtail = LogTail(DEBUG_LOG)
    armed = build(cid)
    write_bom(target / CMD_GUI, armed)
    try:
        if nudge:
            wait_for_reload(dtail, start_token, target, armed)
        text = wait_for(dtail, token, timeout)
    finally:
        write_bom(target / CMD_GUI, CMD_IDLE_TEXT)
        write_bom(ACK_FILE, NOOP_TEXT)
        write_bom(START_FILE, NOOP_TEXT)
    return parse_ack(text, token)


def wait_for_reload(tail: LogTail, start_token: str, target: Path, armed: str) -> None:
    """Wait for the start marker. Write the armed file again when it is late."""
    for attempt in range(1, NUDGES + 1):
        try:
            wait_for(tail, start_token, NUDGE_AFTER)
            return
        except Timeout:
            if attempt == NUDGES:
                raise GameError(
                    f"the game did not reload {CMD_GUI} after {NUDGES} writes, so console "
                    "commands cannot run. The polling bridge still works (effect, date). "
                    "A game restart recovers the one-shot bridge; ask the user first.")
            write_bom(target / CMD_GUI, armed + f"# rewrite {attempt}: the game missed a reload\n")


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


# ---------------------------------------------------------------- screenshot
SHOT_PS1 = r"""param([string]$Out)
Add-Type -AssemblyName System.Drawing
Add-Type @'
using System; using System.Runtime.InteropServices;
public class PdxWin { [StructLayout(LayoutKind.Sequential)] public struct R { public int L,T,Ri,B; }
[DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out R r);
[DllImport("user32.dll")] public static extern bool SetProcessDPIAware(); }
'@
[PdxWin]::SetProcessDPIAware() | Out-Null
$h = (Get-Process eu5).MainWindowHandle; $r = New-Object PdxWin+R
[PdxWin]::GetWindowRect($h, [ref]$r) | Out-Null
$w = $r.Ri - $r.L; $ht = $r.B - $r.T
$bmp = New-Object System.Drawing.Bitmap $w, $ht
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($r.L, $r.T, 0, 0, $bmp.Size)
$bmp.Save($Out, [System.Drawing.Imaging.ImageFormat]::Png)
"""


def to_win(path: Path) -> str:
    return subprocess.run(["wslpath", "-w", str(path)], capture_output=True, text=True).stdout.strip()


def screenshot(max_width: int | None) -> Path:
    require_running()
    WIN_TEMP.mkdir(parents=True, exist_ok=True)
    ps1 = WIN_TEMP / "shot.ps1"
    if read_text(ps1) != SHOT_PS1:
        ps1.write_text(SHOT_PS1, encoding="utf-8")
    out = WIN_TEMP / f"shot_{time.strftime('%Y%m%d_%H%M%S')}.png"
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", to_win(ps1), "-Out", to_win(out)],
        capture_output=True, text=True, cwd="/mnt/c")
    if not out.exists():
        raise GameError("screenshot failed: " + (proc.stderr or proc.stdout).strip()[:400])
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


ZOOM_PS1 = r"""param([int]$Steps)
Add-Type @'
using System; using System.Runtime.InteropServices;
public class PdxZoom { [StructLayout(LayoutKind.Sequential)] public struct R { public int L,T,Ri,B; }
[DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out R r);
[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
[DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
[DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
[DllImport("user32.dll")] public static extern void mouse_event(uint f, uint x, uint y, int d, UIntPtr e); }
'@
[PdxZoom]::SetProcessDPIAware() | Out-Null
$h = (Get-Process eu5).MainWindowHandle; $r = New-Object PdxZoom+R
[PdxZoom]::GetWindowRect($h, [ref]$r) | Out-Null
[PdxZoom]::SetForegroundWindow($h) | Out-Null
[PdxZoom]::SetCursorPos([int](($r.L + $r.Ri) / 2), [int](($r.T + $r.B) / 2)) | Out-Null
Start-Sleep -Milliseconds 150
$d = if ($Steps -gt 0) { 120 } else { -120 }
for ($i = 0; $i -lt [Math]::Abs($Steps); $i++) {
  [PdxZoom]::mouse_event(0x0800, 0, 0, $d, [UIntPtr]::Zero); Start-Sleep -Milliseconds 120 }
# park the cursor on the top bar so no map tooltip covers the next screenshot
[PdxZoom]::SetCursorPos([int](($r.L + $r.Ri) / 2), [int]($r.T + 50)) | Out-Null
"""


HOVER_PS1 = r"""param([int]$X, [int]$Y)
Add-Type @'
using System; using System.Runtime.InteropServices;
public class PdxHover { [StructLayout(LayoutKind.Sequential)] public struct R { public int L,T,Ri,B; }
[DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out R r);
[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
[DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
[DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y); }
'@
[PdxHover]::SetProcessDPIAware() | Out-Null
$h = (Get-Process eu5).MainWindowHandle; $r = New-Object PdxHover+R
[PdxHover]::GetWindowRect($h, [ref]$r) | Out-Null
[PdxHover]::SetForegroundWindow($h) | Out-Null
# Two moves: the game shows a tooltip only after the cursor moves onto the widget.
[PdxHover]::SetCursorPos($r.L + $X - 3, $r.T + $Y - 3) | Out-Null
Start-Sleep -Milliseconds 100
[PdxHover]::SetCursorPos($r.L + $X, $r.T + $Y) | Out-Null
"""


def hover(x: int, y: int):
    """Move the cursor to (x, y) in window pixels, the pixels of a full-size screenshot."""
    require_running()
    WIN_TEMP.mkdir(parents=True, exist_ok=True)
    ps1 = WIN_TEMP / "hover.ps1"
    if read_text(ps1) != HOVER_PS1:
        ps1.write_text(HOVER_PS1, encoding="utf-8")
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", to_win(ps1), "-X", str(x), "-Y", str(y)],
        capture_output=True, text=True, cwd="/mnt/c")
    if proc.returncode:
        raise GameError("hover failed: " + (proc.stderr or proc.stdout).strip()[:400])


def zoom(steps: int):
    """Scroll the mouse wheel over the centre of the game window.
    Positive steps zoom in. The game window takes focus."""
    require_running()
    WIN_TEMP.mkdir(parents=True, exist_ok=True)
    ps1 = WIN_TEMP / "zoom.ps1"
    if read_text(ps1) != ZOOM_PS1:
        ps1.write_text(ZOOM_PS1, encoding="utf-8")
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", to_win(ps1), "-Steps", str(steps)],
        capture_output=True, text=True, cwd="/mnt/c")
    if proc.returncode:
        raise GameError("zoom failed: " + (proc.stderr or proc.stdout).strip()[:400])


# ---------------------------------------------------------------- CLI handlers
def cmd_status(args, state):
    pid = game_pid()
    print(f"game: {'running, pid ' + str(pid) if pid else 'not running'}")
    if state.get("asleep"):
        ago = (time.time() - state["asleep"]) / 60
        print(f"bridge: asleep for {ago:.0f} min in mod '{state.get('target')}'; "
              "the next command that needs it wakes it")
    else:
        try:
            target = bridge_target(state)
            ok = all(read_text(target / r) == "\ufeff" + t
                     for r, t in ((BRIDGE_GUI, BRIDGE_TEXT), (REGISTRY, REGISTRY_TEXT)))
            print(f"bridge: {'present' if ok else 'missing or changed'} in mod '{target.name}'")
        except GameError as e:
            print(f"bridge: {e}")
    wish = state.get("wish")
    if wish:
        print(f"last wish: {wish['want']}, {(time.time() - wish['time']) / 60:.0f} min ago")
    launches = state.get("launches", [])
    if launches:
        ago = time.time() - launches[-1]
        print(f"last launch: {ago / 60:.0f} min ago ({len(launches)} recorded)")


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


def cmd_launch(args, state):
    if not args.approved:
        raise GameError("launch needs --approved. Ask the user first, then pass it.")
    if game_pid():
        raise GameError("the game is already running")
    launches = [t for t in state.get("launches", []) if time.time() - t < 86400]
    if launches and time.time() - launches[-1] < LAUNCH_COOLDOWN and not args.reason:
        mins = (time.time() - launches[-1]) / 60
        raise GameError(
            f"last launch was {mins:.0f} min ago. Prefer console commands, effects and "
            "hot reload over restarts. Pass --reason to launch anyway.")
    ensure_bridge(state)
    cid = new_id()
    token = f"AGENT_ACK {cid} "
    write_bom(CMD_FILE,
              "if = {\n"
              f"\tlimit = {{ NOT = {{ has_global_variable = agent_cmd_{cid} }} }}\n"
              f"\tset_global_variable = {{ name = agent_cmd_{cid} value = yes days = 30 }}\n"
              f'\tdebug_log = "AGENT_ACK {cid} [GetDateString] {PADDING}"\n'
              "}\n")
    # -observe starts a hands-off mode that overrides pause, also a manual click.
    # The lobby route enters the same observer mode as the Observe button.
    argv = LAUNCH_ARGS + (["-observe"] if args.observe_flag else LOBBY_ARGS)
    dtail = LogTail(DEBUG_LOG)
    subprocess.run(["cmd.exe", "/c", "start", "", "/D", to_win(GAME_BIN), "eu5.exe", *argv],
                   cwd="/mnt/c", capture_output=True)
    launches.append(time.time())
    state["launches"] = launches
    save_state(state)
    t0 = time.time()
    print(f"launched with {' '.join(argv)}; waiting for the bridge", flush=True)
    time.sleep(5)
    require_running()
    try:
        text = wait_for(dtail, token, args.timeout)
    finally:
        write_bom(CMD_FILE, NOOP_TEXT)
    print(f"bridge up after {time.time() - t0:.0f} s, date {parse_ack(text, token)}", flush=True)
    if args.observe_flag:
        if not args.running:
            print("WARNING: pause does not hold under -observe; the game keeps running")
        return
    lobby = bridge_target(state) / LOBBY_GUI
    t1 = time.time()
    write_bom(lobby, lobby_start_text())
    try:
        run_oneshot(lobby_closed_ack_text, 120, state, nudge=False)
    finally:
        lobby.unlink(missing_ok=True)
    print(f"lobby closed after {time.time() - t1:.0f} s", flush=True)
    run_console(["observe"], 60, state)
    print("entered observer mode", flush=True)
    # The date is frozen in the lobby too, so only a moving date proves the start.
    set_pause_wish("agent_want_unpause", 30, state)
    d1 = run_effect("", 30, state)[0]
    time.sleep(4)
    d2 = run_effect("", 30, state)[0]
    if d1 == d2:
        raise GameError(f"the date did not move after unpause ({d1}); take a screenshot")
    print(f"observer game running at {d2}", flush=True)
    if args.running:
        return
    set_pause_wish("agent_want_pause", 30, state)
    d1 = run_effect("", 30, state)[0]
    time.sleep(4)
    d2 = run_effect("", 30, state)[0]
    print(f"paused at {d2}" if d1 == d2 else f"WARNING: pause did not hold ({d1} -> {d2})")


def cmd_quit(args, state):
    if not args.approved:
        raise GameError("quit needs --approved. Ask the user first, then pass it.")
    pid = game_pid()
    write_bom(CMD_FILE, NOOP_TEXT)
    if not pid:
        print("the game is not running")
        return
    subprocess.run(["taskkill.exe", "/F", "/PID", str(pid)], capture_output=True, cwd="/mnt/c")
    for _ in range(20):
        if not game_pid():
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


def cmd_effect(args, state):
    def is_file(text):
        try:
            return Path(text).is_file()
        except OSError:          # effect text longer than a path may be
            return False
    body = sys.stdin.read() if args.script == "-" else (
        Path(args.script).read_text(encoding="utf-8-sig") if is_file(args.script)
        else args.script)
    print_effect_result(*run_effect(body, args.timeout, state), decode_markup=args.decode)


DISARM = "if = { limit = { has_global_variable = agent_pause_armed } remove_global_variable = agent_pause_armed }\n"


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


def cmd_release(args, state):
    """Drop both pause wishes, so the bridge stops pressing pause and the
    player controls it again. pause/unpause/launch set a wish again. Then the
    bridge sleeps, unless --keep-bridge. `sleep` is the same command."""
    date, _, errors = run_effect(
        DISARM
        + "if = { limit = { has_global_variable = agent_want_pause } remove_global_variable = agent_want_pause }\n"
        "if = { limit = { has_global_variable = agent_want_unpause } remove_global_variable = agent_want_unpause }",
        args.timeout, state)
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
    date = run_console(args.commands, args.timeout, state)
    print(f"ran {len(args.commands)} command(s), game date {date}")


def cmd_tick(args, state):
    date = run_console([f"tick_day {args.days}"], args.timeout, state)
    print(f"ticked {args.days} day(s), game date {date}")


def save_game(name: str, timeout: float, state: dict) -> str:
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
            return f"saved at {date}: {p} ({st.st_size / 1e6:.1f} MB)"
        time.sleep(1)
    raise Timeout(f"{p} did not appear")


def cmd_save(args, state):
    print(save_game(args.name, args.timeout, state))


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
        raise GameError(f"a checkpoint is DATE or DATE:SAVE, with DATE like 1342-01-01: {text!r}")
    return tuple(int(part) for part in found.groups()), name or None


def cmd_run_to(args, state):
    """Runs the game to each checkpoint in turn. A timer variable that expires on the target day makes the bridge
    pause there (agent_bridge_pause_at), so the stop is exact at any speed and no command polls while the game runs
    fast. The command then waits for the date to stop at the target, holds the pause and saves when asked.
    Each step takes the lock on its own, so other commands can run while run-to waits."""
    checkpoints = sorted(parse_checkpoint(text) for text in args.checkpoints)
    if args.speed is not None:
        # A lost speed ack is not an error here: the speed lands without it
        try:
            locked_step(lambda st: cmd_speed(argparse.Namespace(speed=args.speed, timeout=20), st))
        except Timeout:
            pass
    for target, name in checkpoints:
        today = locked_step(script_date)
        days = day_number(*target) - day_number(*today)
        label = "{}-{:02d}-{:02d}".format(*target)
        if days > 0:
            def arm(st):
                run_effect("if = { limit = { has_global_variable = agent_pause_timer } remove_global_variable = agent_pause_timer }\n"
                           f"set_global_variable = {{ name = agent_pause_timer value = yes days = {days} }}\n"
                           "set_global_variable = agent_pause_armed", 60, st)
                set_pause_wish("agent_want_unpause", 60, st)
                # set_pause_wish disarms; arm again after it
                run_effect("set_global_variable = agent_pause_armed", 60, st)
            locked_step(arm)
            deadline = time.time() + args.timeout
            last = None
            while True:
                time.sleep(args.poll)
                if time.time() > deadline:
                    raise Timeout(f"not at {label} after {args.timeout:.0f} s; last read {last}")
                try:
                    now = locked_step(lambda st: run_to_poll(st, label))
                except LockBusy:
                    # A long command holds the lock; read again at the next poll
                    continue
                if day_number(*now) >= day_number(*target) and now == last:
                    break
                last = now

        def stop(st):
            set_pause_wish("agent_want_pause", 60, st)
            line = f"{label}: paused at " + "{}-{:02d}-{:02d}".format(*script_date(st))
            if name:
                line += "; " + save_game(name, 300, st)
            return line
        print(locked_step(stop), flush=True)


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
    fh.write(f"pid {os.getpid()}, started {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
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
    try:
        require_running()
        say(f"WATCHING after={args.after:.0f}s poll={args.poll:.0f}s max-duration={args.max_duration:.0f}s "
            f"exit-on-alert={'yes' if args.exit_on_alert else 'no'} pid={os.getpid()}")
        while True:
            if not game_pid():
                say("GAME-EXITED")
                end = "game exited"
                return 0
            outcome, date, wish = watch_poll()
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
    hover(args.x, args.y)
    time.sleep(args.wait)
    print(f"cursor at {args.x},{args.y} (window pixels)")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pdx-game", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help, timeout=None):
        p = sub.add_parser(name, help=help, description=help)
        p.set_defaults(fn=fn)
        if timeout is not None:
            p.add_argument("--timeout", type=float, default=timeout, help="seconds to wait")
        return p

    add("status", cmd_status, "game process, bridge and launch history")
    p = add("inject", cmd_inject, "write the bridge into a local mod of the active playset")
    p.add_argument("--mod", help="mod folder name (default: first local enabled mod)")
    add("remove", cmd_remove, "delete the bridge files")
    p = add("watch", cmd_watch, "re-inject the bridge whenever a deploy removes it")
    p.add_argument("--duration", type=float, default=3600)
    p = add("launch", cmd_launch, "start a new observer game and pause it", timeout=600)
    p.add_argument("--approved", action="store_true", help="the user approved this launch")
    p.add_argument("--reason", help="why a restart is needed within the cooldown")
    p.add_argument("--running", action="store_true", help="leave the game unpaused")
    p.add_argument("--observe-flag", action="store_true",
                   help="use -observe (faster, but pause does not hold)")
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
                   help="keep the bridge awake (it polls every 2 s, and the game can stutter)")
    add("sleep", cmd_release, "the same as release: drop the wishes and put the bridge to sleep", timeout=30)
    add("wake", cmd_wake, "wake a sleeping bridge now (any command that needs it also does)", timeout=30)
    add("date", cmd_date, "print the game date", timeout=30)
    p = add("speed", cmd_speed, "set the game speed (OnSetGameSpeed value)", timeout=60)
    p.add_argument("speed", type=int)
    p = add("console", cmd_console, "run console commands", timeout=60)
    p.add_argument("commands", nargs="+", help="one argument per console command")
    p = add("tick", cmd_tick, "advance N days with tick_day", timeout=600)
    p.add_argument("days", type=int)
    p = add("save", cmd_save, "save the game under a name", timeout=300)
    p.add_argument("name")
    p = add("run-to", cmd_run_to, "run to each checkpoint date, pause there exactly and save when named", timeout=3600)
    p.add_argument("checkpoints", nargs="+", metavar="DATE[:SAVE]", help="like 1342-01-01 or 1342-01-01:my_save")
    p.add_argument("--speed", type=int, help="set the game speed first (OnSetGameSpeed value)")
    p.add_argument("--poll", type=float, default=5, help="seconds between date reads while waiting")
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
    p = add("hover", cmd_hover, "move the cursor to window pixels, so the next screenshot shows a tooltip")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("--wait", type=float, default=1.0, help="seconds to wait for the tooltip")

    args = ap.parse_args(argv)
    try:
        if args.cmd in UNLOCKED:
            # These commands run long. They take the lock per step and save their own state.
            return args.fn(args, load_state()) or 0
        with CommandLock():
            # Read the state under the lock, so a waiting command sees what the holder wrote
            state = load_state()
            try:
                return args.fn(args, state) or 0
            finally:
                save_state(state)
    except Timeout as e:
        print(f"timeout: {e}", file=sys.stderr)
        return 2
    except GameError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


UNLOCKED = {"watch", "run-to", "stall-watch"}


if __name__ == "__main__":
    sys.exit(main())
