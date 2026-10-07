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
| `launch --approved` | Start a new observer game through the lobby (`-play=FRA`, then `observe`) and pause it. It sets speed 5 (`--speed N` for another) before the first unpause, so the game never runs at the default speed 3. The run-to timer then pauses it on the next day (2 April 1337). `--running` leaves it unpaused |
| `launch --approved --playset <name>` | The same launch, but it first pushes the current playset and `continue_game.json` (see `playset push`) and makes `<name>` active |
| `load <save> --approved [--playset <name>] [--no-observe] [--speed N]` | Start the game on an existing save in `save games` (`-continuelastsave`), enter observer mode (unless `--no-observe`) and pause it. It writes `continue_game.json` to point at the save. `--playset` pushes the current playset first. Default `--timeout` is 1800 s, for large saves |
| `playset list` | Print each playset with its enabled mods (metadata names) and DLC ids; `*` marks the active one |
| `playset activate <name>` | Make one playset the only active one |
| `playset push` / `playset pop` | Save the active playset name and `continue_game.json` on a stack in the pdx-game state, or restore the newest entry byte for byte |
| `playset create <name> --from <existing>` | Copy a playset under a new name, not active. `--dlc-on ID`, `--dlc-off ID`, `--add-mod PATH_OR_NAME` and `--remove-mod PATH_OR_NAME` change the copy. A mod name matches a folder name, metadata name or metadata id of a local or workshop mod |
| `quit --approved` | Kill the game process |
| `quiet` | Silence the engine's repeated variable warnings for names the dev mod does not use (`launch` runs it). Warnings for names the mod's own, non-generated files use stay visible and are listed |
| `effect '<script>'` | Run an effect. Also takes a file path, or `-` for stdin. Prints its `debug_log` lines (with the continuation lines of multi-line text) and any error.log lines. `--decode` strips text markup and expands `STRINGPAIRLIST` tooltip bodies, so a breakdown such as `[THIS.GetPop.GetGoodsInformation]` prints its factor lines |
| `console <cmd> [<cmd> ...]` | Run console commands, one argument per command |
| `pause` / `unpause` | Pause or unpause, and keep that state |
| `release` / `sleep` | Stop holding pause or unpause; the player controls it again. Then the bridge sleeps (see below). `release --keep-bridge` keeps the bridge awake |
| `wake` | Wake a sleeping bridge now. Every command that needs the bridge also wakes it |
| `speed N` | Set the game speed |
| `date` | Print the game date |
| `save <name> [--purpose TEXT] [--keep]` | Save the game, wait until the file is written, and record it in the save manifest (`~/.local/state/pdx-game/test_saves.tsv`) as delete, or keep with `--keep`. `run-to` records its checkpoint saves the same way (`--purpose`) |
| `saves [list] [--status S]` | Print the saves that pdx-game wrote: status, size, game date, purpose, and the totals. A file that no longer exists shows as `gone` |
| `saves keep\|delete\|review NAME... [--reason R]` | Change the status of saves in the manifest. Names outside the manifest are refused |
| `saves prune [--approved]` | Without `--approved`, list the saves marked delete and their total. With it, send them to the Windows Recycle Bin and drop their rows. It never touches a save outside the manifest. `launch` and `load` warn when the save folder passes 20 GB |
| `run-to DATE[:SAVE] ...` | Run to each checkpoint date, pause on that exact day and save when a name is given. A checkpoint is a date (`1342-01-01`) or a span (`+30d`, `+6m`, `+2y`) that counts from the checkpoint before it, the first from today: `run-to +1y:y1 +1y:y2` stops one and two years ahead. It sets speed 5 (the fastest) first; `--speed N` sets another speed. A game-side timer variable that expires on the target day makes the bridge press pause. One effect sets the timer, its arm flag and the unpause wish before the game moves, so even a one-day run stops on time. Speed 5 has no tick cap, and there the pause lands about one day late, so a second timer drops the game to speed 4 for the last 60 days, and a run of 60 days or less goes at speed 4 from the start. Each checkpoint sets speed 5 again. The stop is exact; the command reads the date from script (`current_year`/`current_month`/`current_day`) only to confirm the stop. `pause`, `unpause` and `release` clear a pending run-to pause. Needs one game restart after updating pdx-game, because the game reads the bridge widget list only at start. run-to takes the lock only for each step, so other commands run while it waits. It stops with an error when another command changes the pause wish |
| `stall-watch` | Report once when the game date stops while unpause is wanted. See [Stall watch](#stall-watch) |
| `profile start` / `profile stop` | Start the script profiler, or stop it and dump `logs/profiling_roots.csv` |
| `screenshot [--at <location>] [--zoom N]` | Capture the game window; prints the PNG path |
| `goto <location>` / `zoom N` | Move the camera, or scroll the mouse wheel over the map |
| `select <location>` | Open the location window of a location |
| `gui '<call>' [...]` | Run GUI data functions in order, e.g. `"[SetMapMode('development')]"` or `"[OpenLateralView('country_culture')]"`. It runs actions and does not print return values (see Notes) |
| `hover X Y` | Move the cursor to window pixels (the pixels of a full-size screenshot), so the next screenshot shows that tooltip |
| `inject` / `remove` / `watch` | Manage the bridge files |

Examples:

```bash
pdx-game effect 'debug_log = "[GetDateString]"'
pdx-game effect my_test.txt
pdx-game console "observe"
pdx-game screenshot --at paris --zoom 5
pdx-game select paris                       # open the location window
pdx-game hover 150 677 && pdx-game screenshot  # capture a tooltip
pdx-game gui "[SetMapMode('development')]"
```

`launch`, `load` and `quit` need `--approved`. This stops an agent from restarting
your game without asking. The `playset` commands that change files refuse while
the game runs, because the game reads `playsets.json` at start and can write it back. `launch` also refuses a second launch within 10
minutes unless you pass `--reason "..."`.

## Stall watch

During a test, an agent unpauses the game and expects it to run. `stall-watch`
tells that agent when the game date stops. Start one right after `launch`, as
a background task of the session that owns the test. Only that session sees
its output, so other sessions get no messages.

```bash
pdx-game stall-watch --exit-on-alert     # Claude Code: run_in_background
```

It reads the game date and the pause wish every `--poll` seconds (default 10).
Only the `unpause` wish makes a still date a stall. After `pause`, `release` or
a run-to stop, a still game is expected. It prints one line for each change,
never one line for each read:

| Line | Meaning |
|---|---|
| `WATCHING ...` | The settings, at start |
| `READY date D, wish W` | The first read worked |
| `STALL game date stuck at D for N s while unpause is wanted` | Alert. The date did not move for `--after` seconds (default 60) |
| `STALL no answer from the game for N s ...` | Alert. The game gave no date |
| `RESUMED date D` / `CLEARED ...` | The date moves again, or the wish is no longer unpause |
| `LOCK-BUSY N s: ...` / `LOCK-FREE after N s` | Alert. Another pdx-game command held the lock for `--after` seconds |
| `GAME-EXITED` | The game process ended |
| `WATCH-END reason ...` | The last line. Reasons: game exited, max duration, first alert, stopped |

- A read waits at most 2 s for the lock. With a busy lock, it skips that read.
- `--exit-on-alert` exits with code 3 on the first alert. A background task
  then notifies its session. Without it, the watch continues until the game
  exits or `--max-duration` (default 7200 s) ends.
- One stall-watch runs per machine. The pid file is
  `~/.local/state/pdx-game/stall-watch.pid`. A second one prints the owner and
  exits with code 0.
- A sleeping bridge stays asleep: stall-watch does not wake it.

## Bridge sleep

The bridge runs `run agent_cmd.txt` every 2 seconds. Each run revalidates
script in the game, and the game can stutter. So `release` (and `sleep`, the
same command) removes the bridge files after it drops the pause wishes. The
game stops the poll when the file goes. The state file keeps the target mod.
The widget registry (`gui/scripted_widgets/agent_bridge.txt`) stays as an
empty file with a BOM. A deleted registry makes the game log two lines in
`error.log`: "VFSOpen Error ... agent_bridge.txt not found" and "should be in
utf8-bom encoding". `pdx-game remove` deletes the registry, so it causes these
two lines once. They are expected.

The next command that needs the bridge (`effect`, `date`, `pause`, `console`,
`speed`, `gui` and the others) writes the files back. Then it waits up to 30 s
more for the game to reload them before it gives up. A one-shot command first
runs an empty effect to prove the reload. `status` shows a sleeping bridge.
`watch` does not wake a sleeping bridge.

The game reloads a removed bridge only if it started with the bridge. This is
the same rule as for a deploy that wipes the mod folder.

## Notes

- After every console run that carries effects, the engine checks variable use
  again and logs each "used but never set" and "set but never used" warning
  again, with dozens of "Possible match" lines. A name that a never-run branch
  sets and reads drops out of that check for the session. So `effect` wraps
  each caller's effect with such a branch for every variable the effect names
  (local, scope and global), and `quiet` does the same once for the vanilla
  and other-mod names in error.log. A check effect that sets a variable only
  to print it in debug_log therefore adds no warnings: a read in localization
  does not count for the engine.

- Commands take a file lock, so two callers cannot interleave. `run-to` and
  `stall-watch` take it only for each step, so other commands run between steps.
- `launch` edits a temporary copy of the vanilla `multiplayer_lobby.gui` to
  press Start. If a patch changes that file, `launch` stops with an error.
  Start the game by hand in that case. The copy's widget first runs
  `run/agent_lobby.txt`, whose log line proves the reload. With no line after
  15 seconds, `launch` writes the copy again, up to four times. The
  lobby-closed ack is a one-shot with a start marker, so a missed reload of
  it is rewritten like any other one-shot. A launch that cannot confirm the
  closed lobby exits non-zero and never sends `observe`: check the exit code
  in scripts, or the game keeps running as the lobby country.
- `pdx-game remove` deletes every bridge file from the mod folder.
- `console`, `speed`, `gui` and the other one-shot commands hot-reload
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
- `gui` runs actions. It does not print the value that a function returns. To
  read a value, use an effect with `debug_log` and `--decode`:

  ```bash
  pdx-game effect --decode - <<'EOF'
  c:TPS = { debug_log = "X [THIS.GetCountry.GetDescriptionFor('monthly_war_exhaustion')]" }
  EOF
  ```

  A failed GUI function shows in the `error.log` lines that `gui` prints.
- `gui` and `speed` run the start marker and the ack as two console calls. The
  console rejects a second call in the same frame ("You can't add new commands
  while the console is still running commands"). So the ack retries every
  second until it lands. Before this retry, `speed` and `gui` always timed out
  with "no ack within 60 s", although the speed and the calls worked.
- Each effect file adds its script to the game for the session. The game warns
  in `error.log` about a variable that this script only sets or only reads,
  with "Possible match" lines under it. So each effect carries a branch that
  never runs and that sets and reads every bridge variable.
- `hover` takes window focus and moves the real cursor.
