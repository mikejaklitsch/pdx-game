"""pdx-game battle-sim: run the EU5 1.4 land battle simulator offline.

The simulator (pdx_game/battle) is vendored from Specialized Urban Locations
tools/eu5_battle.py. It follows the engine day loop, targeting, initiative,
reserves, damage and end rules in engine fixed point. It reads vanilla from a
vanilla-tracker commit (--vanilla-ref) or the D: install, and the mod in the
working directory on top unless --vanilla. Overcrowding is a SUL system, so it
is off unless --overcrowding.

Scenario file: JSON with topography, location_frontage and attacker/defender
regiment lists. `pdx-game battle-sim --example` prints one.
"""

import json
import random
import sys
from pathlib import Path

from pdx_utilities.paths import find_mod_root

from pdx_game.battle import core, sim


def _defines(args):
    raw = sim.load_defines()
    for item in args.define or []:
        key, sep, val = item.partition("=")
        if not sep or not key:
            raise SystemExit(f"--define needs NAMESPACE.KEY=VALUE, got {item!r}")
        if "." not in key:
            key = f"NCombat.{key}"
        raw[key] = val
    return sim.Defines(raw)


def cmd_battle_sim(args, state=None):
    if args.example or not args.scenario:
        print(json.dumps(sim.EXAMPLE, indent=2))
        return
    if args.vanilla:
        mod = None
    else:
        mod = Path(args.mod).resolve() if args.mod else find_mod_root()
    core.set_mod_root(mod)
    if args.vanilla_ref == "install":
        core.use_vanilla_install()
        sim.configure(args.vanilla, None)
    else:
        sim.configure(args.vanilla, args.vanilla_ref)
    sim.FLANK_RULE = args.flank_rule
    sim.AI_RETREAT = not args.no_ai_retreat
    scenario = json.loads(Path(args.scenario).read_text())
    if args.overcrowding:
        scenario["overcrowding"] = True
        if not sim.load_overcrowding_caps():
            raise SystemExit("--overcrowding needs a mod with SUL overcrowding caps "
                             "(in_game/common/auto_modifiers/fe_base_values.txt)")
    config = json.loads(Path(args.config).read_text()) if args.config else sim.load_config()
    defines = _defines(args)
    source = "vanilla only" if mod is None else f"mod {mod.name} over vanilla"
    print(f"inputs: {source}, vanilla {'install' if args.vanilla_ref == 'install' else sim.VANILLA_SHA[:8]}, "
          f"overcrowding {'on' if args.overcrowding else 'off'}", file=sys.stderr)
    results = []
    wins = 0
    for i in range(args.runs):
        b = sim.Battle(scenario, config, defines, random.Random(args.seed + i),
                       log=args.log and args.runs == 1)
        b.run()
        s = sim.summarize(b)
        results.append(s)
        wins += s.get("winner") == "attacker"
        if args.runs == 1:
            if b.lines:
                print("\n".join(b.lines))
            print(json.dumps(s, indent=2))
    if args.runs > 1:
        n = len(results)
        days = sum(r["days"] for r in results) / n
        aloss = sum(r["attacker"]["loss_pct"] for r in results) / n
        dloss = sum(r["defender"]["loss_pct"] for r in results) / n
        print(f"{n} runs: attacker wins {100 * wins / n:.1f}%  avg days {days:.1f}  "
              f"att loss {aloss:.1f}%  def loss {dloss:.1f}%")


def register(sub):
    p = sub.add_parser("battle-sim", help="simulate an EU5 1.4 land battle offline (no game needed)",
                       description=__doc__.split("\n\n")[0])
    p.set_defaults(fn=cmd_battle_sim)
    p.add_argument("scenario", nargs="?", help="scenario JSON file")
    p.add_argument("--example", action="store_true", help="print an example scenario")
    p.add_argument("--runs", type=int, default=1, help="battles to run with seeds seed..seed+runs-1")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--log", action="store_true", help="day-by-day log (one run only)")
    p.add_argument("--mod", help="mod folder to read over vanilla (default: the mod in the working directory)")
    p.add_argument("--vanilla", action="store_true", help="vanilla files only, no mod")
    p.add_argument("--vanilla-ref", default=core.DEFAULT_VANILLA_REF,
                   help="vanilla-tracker commit for vanilla files; 'install' reads the D: install")
    p.add_argument("--overcrowding", action="store_true",
                   help="turn on SUL overcrowding (off by default; needs a mod with the SUL caps)")
    p.add_argument("--define", action="append", metavar="NS.KEY=VALUE",
                   help="override a define after the files load; a bare KEY means NCombat.KEY. Repeatable")
    p.add_argument("--config", help="unit stats JSON instead of scraping the unit files")
    p.add_argument("--no-ai-retreat", action="store_true", help="turn off the AI retreat rules")
    p.add_argument("--flank-rule", choices=("user", "engine"), default="user",
                   help="flank attack rule (see sim.Battle.is_flank)")
