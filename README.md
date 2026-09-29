# pdx-game

Drive a running Europa Universalis V game from WSL: run effects and console
commands, pause and unpause, set the speed, save, run the script profiler, and
take screenshots. It is built for scripted testing and for AI coding agents,
but it works fine by hand.

EU5 has no remote-control API. pdx-game uses two file channels that the game
already watches:

1. A small "bridge" GUI file inside one of your local mods. Its widgets poll a
   command file every 2 seconds and press pause or unpause on request.
2. `run/agent_cmd.txt` in the EU5 user folder. The `run` console command
   executes it as an effect file.

Results come back through `logs/debug.log`.

## Requirements

- Windows with WSL2. The tool calls `powershell.exe`, `cmd.exe`, `tasklist.exe`
  and `taskkill.exe` from WSL.
- Python 3.10 or newer inside WSL. There are no required dependencies.
  Pillow is optional; without it, screenshots are not shrunk.
- EU5 installed through Steam.
- At least one **local** mod (in `Documents/Paradox Interactive/Europa Universalis V/mod/`)
  enabled in the active playset. The bridge files go into that mod's folder.
- The game running with `-debug_mode`. `pdx-game launch` adds it for you.

## Install

```bash
pipx install ./pdx-game          # or: pip install --user ./pdx-game
pdx-game --help
```

You can also run it without installing: `python3 -m pdx_game --help` from
inside this folder.

## Paths

On first use, pdx-game asks Windows for your Documents folder, `%TEMP%` and
the Steam path, then finds the Steam library that holds EU5. It caches the
result in `~/.local/state/pdx-game/paths.json`. Delete that file to detect
again. To override a path, set one of these environment variables:

| Variable | Default |
|---|---|
| `PDX_USER_DIR` | `<Documents>/Paradox Interactive/Europa Universalis V` (WSL path) |
| `PDX_GAME_DIR` | `<Steam library>/steamapps/common/Europa Universalis V/game` |
| `PDX_GAME_BIN` | `<Steam library>/steamapps/common/Europa Universalis V/binaries` |
| `PDX_GAME_WIN_TEMP` | `<%TEMP%>/pdx-game` (screenshot scripts and PNGs) |

## First run

```bash
pdx-game inject            # writes the bridge into the first local enabled mod
                           # (--mod "<folder name>" picks another one)
```

The game reads the bridge's widget registry only at startup. Restart the game
once after the first `inject`. After that, the bridge survives hot reloads.

If a mod deploy script wipes the mod folder, run `pdx-game watch` in a second
terminal. It puts the bridge back every 2 seconds.

## Commands

| Command | What it does |
|---|---|
| `status` | Game process, bridge state, launch history |
| `launch --approved` | Start a new observer game through the lobby (`-play=FRA`, then `observe`) and pause it. `--running` leaves it unpaused |
| `quit --approved` | Kill the game process |
| `effect '<script>'` | Run an effect. Also takes a file path, or `-` for stdin. Prints its `debug_log` lines (with the continuation lines of multi-line text) and any error.log lines. `--decode` strips text markup and expands `STRINGPAIRLIST` tooltip bodies, so a breakdown such as `[THIS.GetPop.GetGoodsInformation]` prints its factor lines |
| `console <cmd> [<cmd> ...]` | Run console commands, one argument per command |
| `pause` / `unpause` | Pause or unpause, and keep that state |
| `speed N` | Set the game speed |
| `date` | Print the game date |
| `tick N` | Advance N days with `tick_day` |
| `save <name>` | Save the game and wait until the file is written |
| `profile start` / `profile stop` | Start the script profiler, or stop it and dump `logs/profiling_roots.csv` |
| `screenshot [--at <location>] [--zoom N]` | Capture the game window; prints the PNG path |
| `goto <location>` / `zoom N` | Move the camera, or scroll the mouse wheel over the map |
| `select <location>` | Open the location window of a location |
| `gui '<call>' [...]` | Run GUI data functions in order, e.g. `"[SetMapMode('development')]"` or `"[OpenLateralView('country_culture')]"` |
| `hover X Y` | Move the cursor to window pixels (the pixels of a full-size screenshot), so the next screenshot shows that tooltip |
| `release` | Stop holding pause or unpause; the player controls it again |
| `inject` / `remove` / `watch` | Manage the bridge files |

Examples:

```bash
pdx-game effect 'debug_log = "[GetDateString]"'
pdx-game effect my_test.txt
pdx-game console "tick_day 30"
pdx-game screenshot --at paris --zoom 5
pdx-game select paris                       # open the location window
pdx-game hover 150 677 && pdx-game screenshot  # capture a tooltip
pdx-game gui "[SetMapMode('development')]"
```

`launch` and `quit` need `--approved`. This stops an agent from restarting
your game without asking. `launch` also refuses a second launch within 10
minutes unless you pass `--reason "..."`.

## Notes

- Commands take a file lock, so two callers cannot interleave.
- `launch` edits a temporary copy of the vanilla `multiplayer_lobby.gui` to
  press Start. If a patch changes that file, `launch` stops with an error.
  Start the game by hand in that case.
- `pdx-game remove` deletes every bridge file from the mod folder.
- `console`, `tick`, `speed`, `gui` and the other one-shot commands hot-reload
  `gui/agent_bridge_cmd.gui`. The game can miss a reload. Each armed text
  carries its command id, so two writes of the same command never look
  unchanged to the game. Each one-shot first logs a start marker. With no
  marker after 8 seconds, pdx-game writes the file again, up to three times,
  and then stops with an error instead of waiting for the full timeout. The
  ack sets a global variable that the armed widget checks, so a rewrite never
  runs a command twice. `pdx-game inject` also resets a one-shot file that a
  missed reload left armed.
- `gui` writes each call into a one-shot widget in the bridge GUI file, so it can
  call any global GUI function the game's own buttons use. A call cannot hold a
  double quote. GUI functions take objects, not keys: `select` first saves the
  location in a global variable with an effect, then calls
  `[SelectLocation(GetGlobalVariable('agent_gui_location').Location)]`.
  `ShowLocation` only moves the camera.
- `hover` takes window focus and moves the real cursor.
