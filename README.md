# pdx-game

> Part of **[pdx-toolkit](https://github.com/mikejaklitsch/pdx-toolkit)**, developer tooling and AI-agent integration for *Europa Universalis V* modding.
>
> **In plain English:** remote-controls the running game (run code, pause, save, profile, screenshot), although the game has no remote API.

Drive a running Europa Universalis V game from WSL: run effects and console
commands, pause and unpause, set the speed, save, run the script profiler, and
take screenshots. It is built for scripted testing and for AI coding agents,
but it works fine by hand.

EU5 has no remote-control API. pdx-game uses two file channels that the game
already watches:

1. A small "bridge" GUI file inside one of your local mods. Its widgets poll a
   command file (every 2 seconds by default, see [Poll tiers](#poll-tiers)) and
   press pause or unpause on request.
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

`pdx-deploy` keeps the bridge files, in a plain deploy and with `--full`. If
another deploy script wipes the mod folder, run `pdx-game watch` in a second
terminal. It puts the bridge back every 2 seconds.

## Commands

| Command | What it does |
|---|---|
| `status` | Game process, bridge state, launch history |
| `launch --approved` | Start a new observer game through the lobby (`-play=FRA`, then `observe`) and pause it. It sets speed 5 (`--speed N` for another) before the first unpause, so the game never runs at the default speed 3. A one-day run-to timer then pauses it once the date moves; at speed 5 that is some days after 1 April 1337. `--running` leaves it unpaused |
| `launch --approved --playset <name>` | The same launch, but it first pushes the current playset and `continue_game.json` (see `playset push`) and makes `<name>` active |
| `load <save> --approved [--playset <name>] [--no-observe] [--speed N]` | Start the game on an existing save in `save games` (`-continuelastsave`), press Observe and Start in the lobby that the save opens (the lobby copy of `launch`; the save has no preselected country, so `--no-observe` needs one), which enters observer mode (unless `--no-observe`) and pause it. It writes `continue_game.json` to point at the save. `--playset` pushes the current playset first. Default `--timeout` is 1800 s, for large saves |
| `playset list` | Print each playset with its enabled mods (metadata names) and DLC ids; `*` marks the active one |
| `playset activate <name>` | Make one playset the only active one |
| `playset push` / `playset pop` | Save the active playset name and `continue_game.json` on a stack in the pdx-game state, or restore the newest entry byte for byte |
| `playset create <name> --from <existing>` | Copy a playset under a new name, not active. `--dlc-on ID`, `--dlc-off ID`, `--add-mod PATH_OR_NAME` and `--remove-mod PATH_OR_NAME` change the copy. A mod name matches a folder name, metadata name or metadata id of a local or workshop mod |
| `quit --approved` | Kill the game process |
| `quiet` | Silence the engine's repeated variable warnings for names the dev mod does not use. The first bridge command in each game process runs it, also in a game that the user started. Warnings for names the mod's own, non-generated files use stay visible and are listed |
| `effect '<script>'` | Run an effect. Also takes a file path, or `-` for stdin. Prints its `debug_log` lines (with the continuation lines of multi-line text) and any error.log lines. `--decode` strips text markup and expands `STRINGPAIRLIST` tooltip bodies, so a breakdown such as `[THIS.GetPop.GetGoodsInformation]` prints its factor lines |
| `console <cmd> [<cmd> ...]` | Run console commands, one argument per command |
| `pause` / `unpause` | Pause or unpause, and keep that state |
| `release` / `sleep` | Stop holding pause or unpause; the player controls it again. Then the bridge sleeps (see below). `release --keep-bridge` keeps the bridge awake |
| `wake` | Wake a sleeping bridge now. Every command that needs the bridge also wakes it |
| `speed N` | Set the game speed |
| `date` | Print the game date |
| `poll [N]` | Show the poll tier, or set the base tier to N seconds (1, 2, 5, 10, 30 or 60). See [Poll tiers](#poll-tiers) |
| `save <name> [--purpose TEXT] [--keep]` | Save the game, wait until the file is written, and record it in the save manifest (`~/.local/state/pdx-game/test_saves.tsv`) as delete, or keep with `--keep`. `run-to` records its checkpoint saves the same way (`--purpose`) |
| `saves [list] [--status S]` | Print the saves that pdx-game wrote: status, size, game date, purpose, and the totals. A file that no longer exists shows as `gone` |
| `saves keep\|delete\|review NAME... [--reason R]` | Change the status of saves in the manifest. Names outside the manifest are refused |
| `saves prune [--approved]` | Without `--approved`, list the saves marked delete and their total. With it, send them to the Windows Recycle Bin and drop their rows. It never touches a save outside the manifest. `launch` and `load` warn when the save folder passes 20 GB |
| `run-to DATE[:SAVE] ...` | Run to each checkpoint date, pause there and save when a name is given. A checkpoint is a date (`1342-01-01`) or a span (`+30d`, `+6m`, `+2y`) that counts from the checkpoint before it, the first from today: `run-to +1y:y1 +1y:y2` stops one and two years ahead. It sets speed 5 (the fastest) first; `--speed N` sets another speed. A game-side timer variable that expires on the target day makes the bridge press pause. One effect sets the timer, its arm flag and the unpause wish before the game moves, so the timer always starts before the first day passes. run-to never slows down to hit an exact day. Speed 5 has no tick cap, so there the GUI sees the expired timer late and the pause lands some days after the target; the stop line prints the real date. For an exact day, pass `--speed 4` (capped at 5 days a second) for that run. Each checkpoint sets the speed again. After the pause, a bridge widget runs `run/agent_stop.txt` once, and its log line ends the wait at once. While the game runs, run-to reads the date only every `--poll` seconds (default 30), to see that no other command took control; two reads at or after the target also end the wait if the marker is missed. The command reads the date from script (`current_year`/`current_month`/`current_day`) to confirm the stop. `pause`, `unpause` and `release` clear a pending run-to pause. Needs one game restart after updating pdx-game, because the game reads the bridge widget list only at start. run-to takes the lock only for each step, so other commands run while it waits. It stops with an error when another command changes the pause wish |
| `stall-watch` | Report once when the game date stops while unpause is wanted. See [Stall watch](#stall-watch) |
| `popups on\|off\|status` | Answer event windows and message popups in a played game. See [Popups](#popups) |
| `profile start` / `profile stop` | Start the script profiler, or stop it and dump `logs/profiling_roots.csv` |
| `screenshot [--at <location>] [--zoom N]` | Capture the game window; prints the PNG path. It reads the window with PrintWindow, so other windows may cover the game. Only when PrintWindow returns a black image does it copy the screen, with a warning when the game is covered |
| `goto <location>` / `zoom N` | Move the camera, or scroll the mouse wheel over the map |
| `select <location>` | Open the location window of a location |
| `gui '<call>' [...]` | Run GUI data functions in order, e.g. `"[SetMapMode('development')]"` or `"[OpenLateralView('country_culture')]"`. It runs actions and does not print return values (see Notes) |
| `hover X Y [--wait S] [--keep]` | Point at window pixels (the pixels of a full-size screenshot), wait for the tooltip, capture it and print the PNG path. See [Mouse input](#mouse-input). `--keep` leaves the cursor on the game and takes no shot |
| `click X Y [--right] [--ctrl] [--shift] [--wait S] [--shot] [--keep]` | Click at window pixels, with Ctrl or Shift held when asked. `--shot` captures the window after the wait. See [Mouse input](#mouse-input) |
| `action KEY` | Run a generic action as the player, as a click on a plain action button: `PerformGenericAction`. It passes no recipient or target, so an action with a picker opens its window |
| `inject` / `remove` / `watch` | Manage the bridge files |

Examples:

```bash
pdx-game effect 'debug_log = "[GetDateString]"'
pdx-game effect my_test.txt
pdx-game console "observe"
pdx-game screenshot --at paris --zoom 5
pdx-game select paris                       # open the location window
pdx-game hover 150 677                       # capture a tooltip
pdx-game click 50 698 --ctrl --shot          # ctrl+click, then capture
pdx-game gui "[SetMapMode('development')]"
```

`launch`, `load` and `quit` need `--approved`. This stops an agent from restarting
your game without asking. The `playset` commands that change files refuse while
the game runs, because the game reads `playsets.json` at start and can write it back. `launch` also refuses a second launch within 10
minutes unless you pass `--reason "..."`.

## Save data

`pdx-game savedata` reads EU5 text saves offline. It needs no running game.

| Command | What it prints |
|---|---|
| `savedata sections SAVE` | the top-level sections and their sizes |
| `savedata record SAVE SECTION ID [--block KEY]` | one database record (e.g. a country), or one block of it |
| `savedata queues SAVE [--tag TAG ...] [--top N] [--kind building\|road\|all]` | AI building queues, highest utility first, in engine units (saved value / 2^30) |
| `savedata constructions SAVE [--since OLD] [--builder country\|estate\|all] [--list]` | running constructions: builder, building type, location |
| `savedata starts OLD NEW [--tag TAG ...] [--list]` | new country constructions and their rank in the older save's queue |
| `savedata buildings SAVE [--type TYPE ...] [--tag TAG ...] [--by-country]` | building counts and levels by type, optionally per owner |
| `savedata ai SAVE [--tag TAG ...] [--list]` | AI memory: saving mode, building AI update and clear days, governor (proximity) candidate and its road path |
| `savedata countries SAVE [--tag TAG ...] [--sort KEY] [--top N]` | gold, tax base, loan capacity, income, expense, balance, queue size and AI personality per landed country |

`SAVE` is a name in `save games` or a path. `--json` prints JSON. The first command on a save indexes its sections
(about 40 s for a 660 MB save); the index is cached in `~/.cache/pdx-game/save-index`. Records are parsed with
`pdx_utilities.script_parser`. The Python API is `pdx_game.savefile` (`SaveFile`, `tags`, `queues`, `buildings`,
`constructions`, `countries`, `locations`, `markets`, `tax_base`, `economy`, `ai_memory`, `block`, `parse`, `to_py`).
`economy` gives each country's current `rank` (the last entry of `country_rank_history`); `constructions` gives the
gold paid so far (`spent`); `markets` gives each market's goods with price, supply, demand and demand by source.

## Battle simulator

`pdx-game battle-sim` runs the EU5 1.4 land battle simulator offline. It needs no running game. The code in
`pdx_game/battle` is vendored from Specialized Urban Locations (`tools/eu5_battle.py`, `stat_scraper.py`,
`fe_core.py`). It follows the engine day loop, initiative, reserves, damage chain and end rules in engine fixed point.

| Command | What it does |
|---|---|
| `battle-sim --example` | print an example scenario JSON |
| `battle-sim SCENARIO [--runs N] [--seed N] [--log]` | run one battle (with `--log`, the day-by-day log) or N battles and print the averages |
| `--vanilla` | vanilla files only. Without it, the mod in the working directory (or `--mod PATH`) loads over vanilla |
| `--vanilla-ref REF` | vanilla-tracker commit for the vanilla files (default 1.4.0-beta); `install` reads the D: install |
| `--overcrowding` | turn on SUL overcrowding. It is off by default, and it needs a mod with the SUL caps |
| `--define NS.KEY=VALUE` | override a define after the files load; a bare `KEY` means `NCombat.KEY`. Repeatable |
| `--no-ai-retreat`, `--flank-rule user\|engine` | turn off the AI retreat rules; choose the flank attack rule |

Unit stats are scraped from the unit and category files at each run. Vanilla files from a tracker commit are cached
in `~/.cache/pdx-game/vanilla`. The Python API is `pdx_game.battle.sim` (`Battle`, `Defines`, `load_defines`,
`load_config`, `summarize`).

## Popups

A played game (`launch --play`, or `load --no-observe`) opens event windows and message popups. Each one
stops the clock until someone answers it. The bridge mod holds copies of the vanilla `eventwindow.gui` and
`messages.gui`. Each copy has a hidden widget at the root of every window, and the widget answers its window
while the global variable `agent_auto_popups` is set:

- an event takes its default option;
- a message takes OK;
- a peace offer or a loan request is declined, so a test does not accept a peace by accident.

`launch --play` and `load --no-observe` switch it on. `--keep-popups` leaves the windows to the player.
`pdx-game popups off` and `popups on` switch it in a running game with no reload, and `popups status`
reports the switch and the hooked files. The switch is a global variable, so it is also stored in saves.

The copies follow the bridge: `remove` and the idle sleep delete them, and the next command writes them back.
If the bridge mod has its own `eventwindow.gui` or `messages.gui`, pdx-game leaves that file alone and warns
that those windows are not answered.

## Stall watch

During a test, an agent unpauses the game and expects it to run. `stall-watch`
tells that agent when the game date stops. Start one right after `launch`, as
a background task of the session that owns the test. Only that session sees
its output, so other sessions get no messages.

```bash
pdx-game stall-watch --exit-on-alert     # Claude Code: run_in_background
```

It reads the game date and the pause wish every `--poll` seconds (default 10),
and asks for the slowest poll tier not above `--poll` after its first read.
Started before the game runs, it prints `WAITING for the game process` and
waits, so one background script can start it together with `launch`.
Only the `unpause` wish makes a still date a stall. After `pause`, `release` or
a run-to stop, a still game is expected. It prints one line for each change,
never one line for each read:

| Line | Meaning |
|---|---|
| `WAITING for the game process` | No game process yet; it checks every 5 s |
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

## Poll tiers

The bridge runs `run agent_cmd.txt` at one poll tier: every 1, 2, 5, 10, 30
or 60 seconds. Each run makes the engine revalidate script, which writes about
3,600 lines to `debug.log` (most of them "Adding trigger after
PostInitAndValidate"). At 2 seconds that is about 100,000 lines a minute.

- One widget per tier sits inside the `agent_bridge` widget, so new tiers need
  no game restart. The global variable `agent_poll_<tier>` selects the tier;
  with none set, the game polls every 2 seconds. Only the visible widget loops;
  a hidden one fires at most once more.
- An effect sets the variable through the polling bridge. `run-to` puts its slow
  tier into the arm effect, and its stop marker file selects the fast tier
  again, so a tier change costs no extra command. (A GUI variable set by a
  one-shot needed a hot reload, which a game at speed 5 missed.)
- A save keeps the variable, so `launch` and `load` clear it in their first
  effect.
- `poll N` sets the base tier. `launch` and `load` reset it to 2.
- A long command asks for its own tier while it runs, and the game polls at the
  fastest request; with no request it polls at the base. `run-to` asks for the
  slowest tier not above `--poll` (default 30) while the game runs, and for 2
  seconds while it arms, stops and saves. `stall-watch` asks for the tier of its
  `--poll`. A request ends with its process.
- A command waits for its poll, so at a slow tier `date` or `effect` can take up
  to two poll intervals. Each timeout grows by that time. A poll right after
  the write can still read the old file, so the second interval is the margin.
- `poll N` and the other tier changes outside `run-to` cost one effect.
- `sleep` stops the poll completely.

The bridge file has a version on its first line (`# pdx-game bridge vN`).
pdx-game rewrites an older or changed bridge, and refuses to replace a newer
one: an old process would undo the new bridge on each of its commands, and each
rewrite costs a hot reload.

## Bridge sleep

The bridge also sleeps by itself. Every pdx-game command records the time of
use and makes sure one detached watcher (`pdx-game idle-sleep`, internal)
runs while the bridge is awake. When no command used the bridge for 120
seconds, the watcher does what `release` does: it drops the pause wishes and
removes the bridge files. Long commands (run-to, stall-watch) record a use at
each step, so they keep it awake. `PDX_GAME_IDLE_SLEEP=<seconds>` changes the
delay; `0` turns the auto-sleep off. If the bridge files are already gone (a
`remove`, or a deploy that does not keep them), the watcher only marks the bridge asleep and never puts
the files back.

The bridge also sleeps when no game runs: `quit` sleeps it, and the watcher
sleeps it when it finds the game gone (a quit or a crash). Without this, a
game that the user starts by hand reads the awake bridge at start and polls
for the whole session. On 2026-10-19 that put about 1200 lines in error.log
every 2 seconds. `launch` writes the bridge back before it starts the game.

The bridge runs `run agent_cmd.txt` at its poll tier. Each run revalidates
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
the same rule as for a deploy script that wipes the mod folder.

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
- `hover`, `click` and `zoom` borrow the real cursor and the foreground window for
  about half a second, then give both back. See [Mouse input](#mouse-input).

## Mouse input

EU5 reads the mouse through raw input (SDL with `RegisterRawInputDevices`). Mouse
messages posted to its window do nothing, also when the game has focus (tested
2026-10-19). So `hover`, `click` and `zoom` send real input:

1. They save the cursor position and the foreground window.
2. They bring the game to the front and move the cursor, twice, because the game
   shows a tooltip only after the cursor moves onto a widget.
3. They press the button, with Ctrl or Shift held when asked, wait, and take the
   screenshot (`hover` always, `click --shot`) while the game is still in front.
4. They put the cursor back and give the foreground back with
   `SwitchToThisWindow`. `SetForegroundWindow` cannot give it back, also with
   joined thread input.

`--keep` skips step 4. A plain `screenshot` needs no input at all.
