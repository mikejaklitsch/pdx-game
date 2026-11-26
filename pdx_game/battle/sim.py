"""
EU5 1.4 land battle simulator, rebuilt from eu5.exe (combat.cpp).

The day loop, targeting, initiative, reserves, damage chain, damage
application, side morale and end rules follow the engine code. All math uses
the engine fixed point (value * 100000, results cut toward zero), so a battle
with known dice and known engagements reproduces the engine numbers exactly.
The reverse-engineering notes with function addresses live in pdx-maint
(topic combat, "1.4 engine combat model").

Validation data and test harness: .dev-mods/archive/combat-tests-2026-10-05/
(README.md). It holds the SUL sampler events, the replay scripts, the eu5.exe
RE scripts and gzipped game logs; see pdx-maint notes #243, #244, #246.

Inputs the engine computes elsewhere, which this tool takes as scenario
values: country modifiers (discipline, military tactics, category power,
combined arms, initiative, combat speed, frontage, morale), the levy factor,
the side dice modifiers and the formation flank of each regiment.

Vanilla mode (--vanilla) reads combat_config_vanilla.json (stat_scraper.py
--vanilla-only), the vanilla defines and the vanilla subunit statics only, and
turns SUL overcrowding off unless --overcrowding on. Every mode reads vanilla
files from a vanilla-tracker commit (--vanilla-ref, default
fe_core.DEFAULT_VANILLA_REF), because the D: install can hold another version.

Usage:
  python3 eu5_battle.py scenario.json [--seed N] [--runs N] [--log]
                        [--vanilla] [--vanilla-ref REF] [--overcrowding on|off]
  python3 eu5_battle.py --example        # print an example scenario
"""

import argparse
import functools
import json
import random
import sys
from pathlib import Path

from pdx_utilities.script_parser import parse, tokenize

from . import core as fe_core

FP = 100000

# Set by configure(): True reads vanilla defines and subunit statics only.
VANILLA_ONLY = False
VANILLA_SHA = None


def configure(vanilla_only=False, vanilla_ref=fe_core.DEFAULT_VANILLA_REF):
    """Select the input set. Call before Defines() and before the first battle."""
    global VANILLA_ONLY, VANILLA_SHA, SUBUNIT_STATICS
    VANILLA_ONLY = vanilla_only
    VANILLA_SHA = fe_core.use_vanilla_ref(vanilla_ref) if vanilla_ref else None
    SUBUNIT_STATICS = None
    return VANILLA_SHA


def load_config():
    """Unit stats scraped from the unit and category files the game loads
    (vanilla only, or the mod over vanilla)."""
    from . import scraper
    return scraper.scrape(vanilla_only=VANILLA_ONLY or fe_core.MOD_ROOT is None, vanilla_sha=VANILLA_SHA)

# Flank rule for is_flank: "user" (default) or "engine". See Battle.is_flank.
FLANK_RULE = "user"
# AI retreat from battle (Battle.ai_retreats); a scenario "ai_retreat" overrides it.
AI_RETREAT = True

# Box types, as the engine numbers them.
LEFT, CENTER, RIGHT, RETREATING, RESERVES, CAPTURED = range(6)
FRONT = (CENTER, LEFT, RIGHT)          # engine processing order
OPPOSITE = {LEFT: RIGHT, CENTER: CENTER, RIGHT: LEFT}


# ── Fixed point ──────────────────────────────────────────────────

def fx(x):
    return int(round(float(x) * FP))


def fmul(a, b):
    p = a * b
    q = abs(p) // FP
    return q if p >= 0 else -q


def fdiv(a, b):
    if b == 0:
        return 0
    p = a * FP
    q = abs(p) // abs(b)
    return q if (p >= 0) == (b > 0) else -q


def ffloat(a):
    return a / FP


# ── Defines ──────────────────────────────────────────────────────

def _flatten(nodes, out, prefix=""):
    for n in nodes:
        key, val = n.get("key"), n.get("val")
        if key is None:
            continue
        if isinstance(val, list):
            _flatten(val, out, f"{key}.")
        elif val is not None:
            out[prefix + key] = val


def load_defines():
    """Vanilla defines, then the mod define files in load order (vanilla mode:
    vanilla only)."""
    files = [fe_core.VANILLA_GAME / "loading_screen/common/defines/00_defines.txt"]
    if not VANILLA_ONLY and fe_core.MOD_ROOT is not None:
        files += sorted((fe_core.MOD_ROOT / "loading_screen/common/defines").glob("*.txt"))
    out = {}
    for f in files:
        text = f.read_text(encoding="utf-8-sig")
        _flatten(parse(tokenize(text), text), out)
    return out


def load_subunit_statics():
    """Discipline from the hardcoded subunit static modifiers (is_army_levy etc.),
    mod file over vanilla."""
    out = {}
    files = [fe_core.VANILLA_GAME / "main_menu/common/static_modifiers/subunit.txt"]
    if not VANILLA_ONLY and fe_core.MOD_ROOT is not None:
        files.append(fe_core.MOD_ROOT / "main_menu/common/static_modifiers/subunit.txt")
    for f in files:
        if not f.exists():
            continue
        text = f.read_text(encoding="utf-8-sig")
        for n in parse(tokenize(text), text):
            if isinstance(n.get("val"), list):
                for c in n["val"]:
                    if c.get("key") == "discipline":
                        out[n["key"]] = float(c["val"])
    return out


SUBUNIT_STATICS = None


@functools.lru_cache(maxsize=None)
def load_overcrowding_caps():
    """SUL combat overcrowding caps per category (fe_base_values.txt). Vanilla
    mode with overcrowding on also uses these: overcrowding is a SUL system."""
    out = {}
    if fe_core.MOD_ROOT is None:
        return out
    f = fe_core.MOD_ROOT / "in_game/common/auto_modifiers/fe_base_values.txt"
    if f.exists():
        text = f.read_text(encoding="utf-8-sig")
        for n in parse(tokenize(text), text):
            for c in n.get("val") or []:
                k = c.get("key") or ""
                if k.startswith("fe_overcrowding_"):
                    out["army_" + k[len("fe_overcrowding_"):]] = float(c["val"])
    return out


# fe_frontage_penalty_<category>: army_<category>_power per unit of size.
OVERCROWDING_POWER = -0.65
# Where the overcrowding unit modifier joins the hit chain (battle_fit.py tests
# the choices against game logs): "power" adds it to the category power term
# (1 + power + oc), "cp" adds it to combat_power (cp + oc), "mult" is its own
# factor (1 + power) * (1 + oc), "none" leaves it out.
OC_MODEL = "power"


class Defines:
    def __init__(self, raw):
        def g(name):
            for ns in ("NCombat", "NUnit", "NMilitary", "NLocation"):
                if f"{ns}.{name}" in raw:
                    return raw[f"{ns}.{name}"]
            hits = [v for k, v in raw.items() if k.endswith("." + name)]
            if not hits:
                raise KeyError(name)
            return hits[-1]
        self.raw = raw
        self.dice_side = int(float(g("COMBAT_DICE_SIDE")))
        self.base = int(float(g("COMBAT_BASE")))
        self.max = fx(g("COMBAT_MAX"))
        self.cdm = fx(g("COMBAT_DAMAGE_MULT"))
        self.lsdm = fx(g("LAND_STRENGTH_DAMAGE_MODIFIER"))
        self.lmdm = fx(g("LAND_MORALE_DAMAGE_MODIFIER"))
        self.size_ratio_max = fx(g("MORALE_SIZE_RATIO_MAX"))
        self.exp_red = fx(g("LAND_EXPERIENCE_DAMAGE_REDUCTION"))
        self.ne_str = fx(g("NOT_ENGAGED_STRENGTH_DAMAGE_MODIFIER"))
        self.ne_mor = fx(g("NOT_ENGAGED_MORALE_DAMAGE_MODIFIER"))
        self.morale_tick = fx(g("COMBAT_DAILY_MORALE_TICK"))
        self.collapse = fx(g("MORALE_COLLAPSE_THRESHOLD"))
        self.days_per_phase = int(float(g("DAYS_PER_PHASE")))
        self.bombard_days = int(float(g("BOMBARD_DAYS")))
        self.min_days = int(float(g("MINIMUM_COMBAT_DAYS")))
        self.init_base = fx(g("INITIATIVE_BASE_CHANCE"))
        self.init_each = fx(g("INITIATIVE_CHANCE_EACH"))
        self.init_max = fx(g("INITIATIVE_CHANCE_MAX"))
        self.init_day = fx(g("INITIATIVE_CHANCE_PER_DAY"))
        self.speed_scale = fx(g("COMBAT_SPEED_SCALE"))
        self.overstack = fx(g("MAX_FRONTAGE_OVERSTACKING"))
        self.min_frontage = fx(g("MIN_FRONTAGE_AFTER_TERRAIN"))
        self.initial_overrun = int(float(g("INITIAL_OVERRUN_FACTOR")))
        self.morale_overrun = int(float(g("MORALE_OVERRUN_FACTOR")))
        self.bombard_base = fx(g("BOMBARD_BASE_CHANCE"))
        self.imprisoned_death = fx(g("COMBAT_IMPRISONED_UNIT_DEATH_RATE"))
        self.regiment_size = int(float(g("REGIMENT_SIZE")))
        self.land_morale = fx(g("LAND_MORALE"))
        self.levy_impact = fx(g("LAND_LEVY_COMBAT_IMPACT"))
        self.ai_dice_margin = int(float(g("AI_RETREAT_DICE_MARGIN")))
        self.ai_dice_margin_raider = int(float(g("AI_RETREAT_DICE_MARGIN_SIEGE_RAIDER")))
        self.ai_dice_morale = fx(g("AI_RETREAT_DICE_MORALE_THRESHOLD"))
        self.ai_flank_morale = fx(g("AI_RETREAT_FLANK_MORALE_THRESHOLD"))
        self.ai_terrain = fx(g("AI_TERRAIN_RETREAT_THRESHOLD"))
        self.ai_frontage_ratio = fx(g("AI_FLANK_ADVANTAGE_FRONTAGE_RATIO"))


# ── Battle objects ───────────────────────────────────────────────

class Regiment:
    _next_id = 1

    def __init__(self, utype, stats, side, strength_frac=1.0, morale_frac=1.0,
                 flank=None, experience=0.0, levy=False):
        self.id = Regiment._next_id
        Regiment._next_id += 1
        self.utype = utype
        self.s = stats
        self.side = side
        self.max_str = fx(stats["max_strength"])
        self.cur = fmul(self.max_str, fx(strength_frac))
        self.max_mor = side.max_morale
        self.morale = fmul(self.max_mor, fx(morale_frac))
        self.flank = flank
        self.exp = fx(experience)
        self.levy = levy or stats.get("levy", False)
        global SUBUNIT_STATICS
        if SUBUNIT_STATICS is None:
            SUBUNIT_STATICS = load_subunit_statics()
        key = "is_army_levy" if self.levy else "is_army_regular"
        self.extra_discipline = fx(SUBUNIT_STATICS.get(key, 0.0))
        self.engaged = False
        self.target = None
        self.box = None
        self.pend_str = 0
        self.pend_mor = 0
        self.start_cur = self.cur
        self.break_day = None    # battle day the regiment left the front broken

    def stat(self, key):
        return fx(self.s.get(key, 0.0))

    @property
    def category(self):
        return self.s["category"]


class Box:
    def __init__(self, btype):
        self.type = btype
        self.all = []        # box list (+0x00)
        self.engaged = []    # engaged list (+0x28)
        self.waiting = []    # not engaged yet (+0x40)

    def add(self, r):
        r.box = self
        self.all.append(r)
        if r.engaged:
            self.engaged.append(r)
        else:
            self.waiting.append(r)

    def remove(self, r):
        for lst in (self.all, self.engaged, self.waiting):
            if r in lst:
                lst.remove(r)
        r.box = None


class Side:
    def __init__(self, name, spec, config, defines, location, is_attacker):
        self.name = name
        self.is_attacker = is_attacker
        mods = spec.get("modifiers", {})
        self.discipline = fx(mods.get("discipline", 0.0))
        self.mil_tac = fx(mods.get("military_tactics", 0.0))
        self.power = {k: fx(v) for k, v in mods.get("category_power", {}).items()}
        self.combined_arms_fixed = mods.get("combined_arms")
        self.ca_threshold = fx(mods.get("combined_arms_max_threshold", 0.5))
        self.ca_min_share = fx(mods.get("combined_arms_min_percent_for_bonus", 0.1))
        self.ca_per_type = fx(mods.get("combined_bonus_per_type", 0.025))
        # Categories the engine leaves out of the count (type flag +0x1dd, not decoded yet).
        self.ca_exclude = set(spec.get("combined_arms_exclude", ["army_auxiliary"]))
        self.combined_arms = 0
        self.initiative_mod = fx(mods.get("initiative", 0.0))
        self.speed_mod = fx(mods.get("combat_speed", 0.0))
        self.frontage_mod = fx(mods.get("frontage", 0.0))
        # 0x42daf70: LAND_LEVY_COMBAT_IMPACT + efficiency * (1 - impact), at least 0.05.
        impact = defines.levy_impact
        lce = fx(mods.get("levy_combat_efficiency", 0.0))
        self.levy_factor = max(5000, impact + fmul(lce, FP - impact))
        # Measured 2026-10-03 (fixed dice, Ourique): the topography `defender` value
        # raises the defending side's dice; the attacker keeps its roll.
        self.dice_mod = int(spec.get("dice_modifier", 0 if is_attacker else location["defender"]))
        # Commander dice bonus (dice list entry type 7), user-confirmed in game 2026-10-03.
        self.dice_mod += int(spec.get("commander_dice", 0))
        if "max_morale" in spec:
            self.max_morale = fx(spec["max_morale"])
        else:
            base = defines.land_morale + fx(mods.get("morale_flat", 0.0))
            self.max_morale = fmul(fmul(base, FP + fx(mods.get("morale", 0.0))),
                                   fx(mods.get("maintenance", 1.0)))
        # AI retreat (0x577a810, pdx-maint note 244): AI armies only; a country
        # retreat_delay adds to the minimum days; siege-raider stance lowers the margin.
        self.ai = bool(spec.get("ai", True))
        self.retreat_delay = int(spec.get("retreat_delay", 0))
        self.siege_raider = bool(spec.get("siege_raider", False))
        caps = load_overcrowding_caps()
        steps = int(spec.get("overcrowding_advances", 0))
        # fe_frontage_advances.txt: one -0.05 step per age; artillery skips ages 1-2.
        self.oc_caps = {k: fx(max(0.0, v - 0.05 * (max(0, steps - 2) if k == "army_artillery" else steps)))
                        for k, v in caps.items()}
        self.oc_penalty = 0
        self.boxes = {t: Box(t) for t in range(6)}
        self.regiments = []
        for entry in spec["regiments"]:
            stats = config["units"][entry["type"]]
            for _ in range(int(entry.get("count", 1))):
                self.regiments.append(Regiment(
                    entry["type"], stats, self,
                    entry.get("strength", 1.0), entry.get("morale", 1.0),
                    entry.get("flank"), entry.get("experience", 0.0),
                    entry.get("levy", False)))
        self.dice = 0
        self.side_morale = 0

    def update_combined_arms(self):
        """0x436dbd0: per-type bonus for each category holding at least the minimum
        share of regiments, unless one category reaches the maximum share."""
        if self.combined_arms_fixed is not None:
            self.combined_arms = fx(self.combined_arms_fixed)
            return
        counts = {}
        for r in self.regiments:
            if r.box is not None and r.box.type != CAPTURED and r.category not in self.ca_exclude:
                counts[r.category] = counts.get(r.category, 0) + FP
        total = sum(counts.values())
        if total <= 0:
            self.combined_arms = 0
            return
        shares = [fdiv(c, total) for c in counts.values()]
        if max(shares) >= self.ca_threshold:
            self.combined_arms = 0
            return
        self.combined_arms = sum(self.ca_per_type for sh in shares if sh >= self.ca_min_share)

    def front_has_units(self):
        return any(sum(r.max_str for r in self.boxes[t].all) >= 1000 for t in FRONT)

    def total_strength(self):
        return sum(r.cur for r in self.regiments if r.box is not None and r.box.type != CAPTURED)

    def recompute_morale(self):
        side_max = max((r.max_mor for r in self.regiments), default=0)
        cur = sum(r.morale for t in FRONT for r in self.boxes[t].all)
        mx = sum(r.max_mor for t in FRONT for r in self.boxes[t].all)
        self.side_morale = fmul(side_max, fdiv(cur, mx)) if mx > 0 else 0


class Battle:
    def __init__(self, scenario, config, defines, rng, log=False, overcrowding=None):
        self.d = defines
        self.rng = rng
        self.log_on = log
        self.lines = []
        self.location = {
            "topography": scenario.get("topography", "flatland"),
            "apply_topography": scenario.get("apply_topography", False),
            "vegetation": scenario.get("vegetation"),
            "climate": scenario.get("climate"),
            "river": scenario.get("river", False),
            "coastal": scenario.get("coastal", False),
            "defender": int(scenario.get("terrain_defender_dice", 0)),
            "frontage": fx(scenario.get("location_frontage", 10)),
        }
        self.att = Side("attacker", scenario["attacker"], config, defines, self.location, True)
        self.dfn = Side("defender", scenario["defender"], config, defines, self.location, False)
        # Test runs fix the dice (COMBAT_DICE_SIDE = 1 gives roll 0 every time).
        self.dice_side = int(scenario.get("dice_side", defines.dice_side))
        if overcrowding is None:
            # pdx-game: overcrowding is a SUL system, so it is off unless asked for.
            overcrowding = scenario.get("overcrowding", False)
        self.overcrowding = bool(overcrowding)
        self.ai_retreat = bool(scenario.get("ai_retreat", AI_RETREAT))
        self.days = 0
        self.main_start = None   # first main-phase (fighting) day
        self.phase = -1
        # The bombard phase only runs when a regiment in the battle can bombard
        # (user-confirmed in game 2026-10-03); otherwise fighting starts on day 1.
        self.main_phase = not any(r.s.get("bombard") for r in self.att.regiments + self.dfn.regiments)
        if self.main_phase:
            self.main_start = 1
        self.result = None
        for side in (self.att, self.dfn):
            self.place_initial(side)

    # ── helpers ──
    def rand_fixed(self):
        return self.rng.randrange(FP)

    def frontage(self, side):
        f = max(self.location["frontage"], self.d.min_frontage)
        return fmul(f, FP + side.frontage_mod)

    def log(self, msg):
        if self.log_on:
            self.lines.append(f"d{self.days:>3} {msg}")

    def place_initial(self, side):
        """AddUnit: formation flank until the box holds F * overstack, then reserves."""
        cap = fmul(self.frontage(side), self.d.overstack)
        default_cycle = [CENTER, LEFT, RIGHT]
        for i, r in enumerate(self.deploy_order(side.regiments)):
            flank = {"left": LEFT, "center": CENTER, "right": RIGHT,
                     "reserves": RESERVES}.get(r.flank, default_cycle[i % 3])
            if flank != RESERVES:
                used = sum(x.stat("frontage") for x in side.boxes[flank].all)
                if used < cap:
                    side.boxes[flank].add(r)
                    continue
            side.boxes[RESERVES].add(r)

    @staticmethod
    def deploy_order(regs):
        """Engine sort (0x1149110): combat_power x current strength, highest first; ties by id."""
        return sorted(regs, key=lambda r: (-fmul(r.stat("combat_power"), r.cur), r.id))

    def roll(self, side):
        side.dice = self.rng.randrange(self.dice_side)

    def dice_mult(self, side):
        v = (side.dice + side.dice_mod) * FP + self.d.base * FP
        v = FP if v < FP else min(v, self.d.max)
        return fmul(v, self.d.cdm)

    def terrain(self, r, key):
        if key is None:
            return 0
        return fx(r.s.get("combat", {}).get(key, 0.0))

    # ── damage (0x42ddf20) ──
    def hit_damage(self, a, t, flank, n_secured):
        d = self.d
        mult = self.dice_mult(a.side)
        s = fmul(mult, d.lsdm)
        m = fmul(mult, d.lmdm)

        def both(f):
            nonlocal s, m
            s = fmul(s, f)
            m = fmul(m, f)

        # Discipline per regiment: side (country + general) plus subunit statics
        # (is_army_levy -0.20 in vanilla), measured 2026-10-03 on 1015 single hits.
        both(FP + a.side.discipline + a.extra_discipline)
        both(fdiv(FP, FP + t.side.discipline + t.extra_discipline))
        sd = a.side
        oc = 0
        if getattr(a, "oc_on", True):
            oc = fmul(fmul(getattr(sd, "oc_penalty", 0), getattr(sd, "oc_caps", {}).get(a.category, 0)),
                      fx(OVERCROWDING_POWER))
        both(a.stat("combat_power") + (oc if OC_MODEL == "cp" else 0))
        diff = t.side.mil_tac - a.side.mil_tac
        if diff > 0:
            both(fdiv(FP, FP + diff))
        s = fmul(s, a.cur)
        m = fmul(m, fdiv(a.cur, a.max_str))
        ratio = FP
        if t.max_str > 0:
            ratio = fdiv(a.max_str, t.max_str)
            lo = fdiv(FP, d.size_ratio_max)
            ratio = max(lo, min(ratio, d.size_ratio_max))
        m = fmul(m, ratio)
        # getattr: battle_fit.FitBattle builds sides without Side.__init__.
        both(FP + a.side.power.get(a.category, 0) + (oc if OC_MODEL == "power" else 0))
        if OC_MODEL == "mult":
            both(FP + oc)
        if flank:
            both(a.stat("flanking_ability"))
        if a.levy and not t.levy:
            both(a.side.levy_factor)
        red = fmul(d.exp_red, t.exp) // 100
        both(FP - red)
        both(t.stat("damage_taken"))
        both(FP + a.side.combined_arms)
        if n_secured:
            both(max(5000, FP - t.stat("secure_flanks_defense") * n_secured))
        loc = self.location
        # Measured 2026-10-03: the unit `combat` value for the location topography
        # (flatland +0.05) did not apply in game, the vegetation value did. The
        # engine reads a per-topography array (type +0x60); why it stays empty is open.
        if loc.get("apply_topography"):
            both(FP + self.terrain(a, loc["topography"]))
        both(FP + self.terrain(a, loc["vegetation"]))
        both(FP + self.terrain(a, loc["climate"]))
        both(FP + self.terrain(a, "coastal" if loc["coastal"] else "inland"))
        if loc["river"]:
            both(FP + self.terrain(a, "river"))
        s = fmul(s, FP + a.stat("strength_damage_done"))
        s = fmul(s, FP + t.stat("strength_damage_taken"))
        m = fmul(m, FP + a.stat("morale_damage_done"))
        m = fmul(m, FP + t.stat("morale_damage_taken"))
        if not t.engaged:
            s = fmul(s, d.ne_str)
            m = fmul(m, d.ne_mor)
        return s, m

    def apply_hit(self, a, t, flank, n):
        s, m = self.hit_damage(a, t, flank, n)
        t.pend_mor += m
        room = t.cur - t.pend_str
        t.pend_str += min(s, room) if room > 0 else 0
        self.log(f"hit {a.side.name[0]}{a.id}({a.utype}) -> {t.side.name[0]}{t.id}({t.utype}) "
                 f"str {ffloat(s) * self.d.regiment_size:.2f} men, mor {ffloat(m):.4f}")

    # ── targeting (CalcEnemy 0x39f4090) ──
    def calc_enemy(self, a, box, engaged_only):
        if a.target is not None and a.target in box.all:
            return a.target
        pool = box.engaged if engaged_only else box.all
        if not pool:
            return None
        return pool[self.rng.randrange(len(pool))]

    @staticmethod
    def is_flank(side, enemy, own_type, tbox_type, attacker=None, target=None):
        """A flank attack hits an enemy front box other than the facing one.
        FLANK_RULE "user" (default, user 2026-10-05): it is not a flank when the
        target regiment attacks back into the attacker's box. "engine": the partial
        decode of 0x39f5f30 (jump table not fully read): the enemy box facing the
        attacker is empty and the attacker's own box facing the target holds
        regiments. Neither rule is confirmed in game."""
        if tbox_type not in FRONT or tbox_type == OPPOSITE[own_type]:
            return False
        if FLANK_RULE == "user" and attacker is not None and target is not None:
            return Battle.fight_box(target, side) is not attacker.box
        if not side.boxes[OPPOSITE[tbox_type]].all:
            return False
        return not enemy.boxes[OPPOSITE[own_type]].all

    @staticmethod
    def fight_box(r, enemy):
        """The enemy box regiment r attacks: its current target's box, else the box
        CalcEnemy would fall back to (the facing box, else the first non-empty box
        in CENTER, LEFT, RIGHT order)."""
        if r.target is not None and r.target.box is not None:
            return r.target.box
        if r.box is None or r.box.type not in FRONT:
            return None
        facing = enemy.boxes[OPPOSITE[r.box.type]]
        if facing.all:
            return facing
        return next((enemy.boxes[t] for t in FRONT if enemy.boxes[t].all), None)

    def secured_count(self, enemy, tbox_type):
        b = enemy.boxes
        if tbox_type in (LEFT, RIGHT):
            return 1 if b[CENTER].all else 0
        if tbox_type == CENTER:
            return (1 if b[LEFT].all else 0) + (1 if b[RIGHT].all else 0)
        return 0

    def tick(self, side, enemy):
        for bt in FRONT:
            for a in list(side.boxes[bt].engaged):
                opp = enemy.boxes[OPPOSITE[bt]]
                t = self.calc_enemy(a, opp, True)
                tbox = opp
                if t is None:
                    if not opp.all:
                        for ft in (CENTER, LEFT, RIGHT, RESERVES, RETREATING):
                            if enemy.boxes[ft].all:
                                tbox = enemy.boxes[ft]
                                break
                        t = self.calc_enemy(a, tbox, True)
                    else:
                        t = self.calc_enemy(a, opp, False)
                if t is None:
                    continue
                a.target = t
                flank = self.is_flank(side, enemy, bt, tbox.type, a, t)
                n = self.secured_count(enemy, tbox.type)
                self.apply_hit(a, t, flank, n)

    def bombard(self, side, enemy):
        f = self.frontage(side)
        for bt in FRONT:
            budget = f
            for a in list(side.boxes[bt].all):
                if not a.s.get("bombard"):
                    continue
                fr = a.stat("frontage")
                if fr > budget:
                    continue
                budget -= fr
                chance = fmul(self.d.bombard_base, FP + a.stat("bombard_efficiency"))
                if self.rand_fixed() > chance:
                    a.target = None
                    continue
                opp = enemy.boxes[OPPOSITE[bt]]
                t = self.calc_enemy(a, opp, False)
                if t is None:
                    continue
                a.target = t
                self.apply_hit(a, t, False, 0)

    # ── reserves and initiative (0x39f38d0, 0x39f5d30) ──
    def box_score(self, side, enemy, bt, r, cap):
        room = fmul(cap, self.d.overstack) - sum(x.stat("frontage") for x in side.boxes[bt].engaged)
        if room <= 0 or r.stat("frontage") > room:
            return 0
        return room + sum(x.stat("frontage") for x in enemy.boxes[OPPOSITE[bt]].engaged)

    def handle_reserves(self, side, enemy):
        f = self.frontage(side)
        budget = f
        for r in self.deploy_order(side.boxes[RESERVES].all):
            if r.engaged:
                continue
            if r.cur < 100 or r.morale < self.d.collapse:
                self.retreat(r)
                continue
            sc = self.box_score(side, enemy, CENTER, r, f)
            sl = self.box_score(side, enemy, LEFT, r, f)
            sr = self.box_score(side, enemy, RIGHT, r, f)
            target = None
            if sc > sl and sc > sr:
                target = CENTER
            elif sl > sr:
                target = LEFT
            elif sr > 0:
                target = RIGHT
            if target is not None:
                speed = fmul(fmul(r.stat("combat_speed"), FP + side.speed_mod), self.d.speed_scale)
                if self.rand_fixed() <= speed:
                    side.boxes[RESERVES].remove(r)
                    side.boxes[target].add(r)
                    self.log(f"deploy {side.name[0]}{r.id} -> {('L', 'C', 'R')[target]}")
            budget -= r.stat("frontage")
            if budget <= 0:
                break

    def initiative(self, side):
        # AttemptInitiative 0x39f5d30 with its candidate list 0x39f49c0 (read
        # 2026-10-08). Budget = side frontage - frontage of the engaged regiments.
        # The box list is walked in order: a waiting regiment that does not fit
        # the budget is skipped and the walk goes on; one that fits takes its
        # frontage from the budget and becomes a candidate. Then each candidate
        # rolls, so a failed roll does not free its frontage that day.
        f = self.frontage(side)
        for bt in FRONT:
            box = side.boxes[bt]
            budget = f - sum(x.stat("frontage") for x in box.engaged)
            cands = []
            for r in box.all:
                if r.engaged:
                    continue
                w = r.stat("frontage")
                if w > budget:
                    continue
                budget -= w
                cands.append(r)
            for r in cands:
                init = fmul(r.stat("initiative"), FP + side.initiative_mod)
                chance = self.d.init_base + min(fmul(init, self.d.init_each), self.d.init_max) \
                    + self.days * self.d.init_day
                if self.rand_fixed() <= chance:
                    r.engaged = True
                    box.waiting.remove(r)
                    box.engaged.append(r)

    def retreat(self, r):
        if r.box is not None:
            r.box.remove(r)
        r.engaged = False
        r.target = None
        r.side.boxes[RETREATING].add(r)

    # ── AI retreat (0x577a810, pdx-maint note 244) ──
    def terrain_effectiveness(self, side):
        """1 + the average over the army's regiments of the unit topography,
        vegetation and climate values. The engine floors it with a define that
        is not decoded (0x8c44548); no floor here."""
        regs = [r for r in side.regiments if r.box is not None and r.box.type != CAPTURED]
        if not regs:
            return FP
        loc = self.location
        total = sum(self.terrain(r, loc["topography"]) + self.terrain(r, loc["vegetation"])
                    + self.terrain(r, loc["climate"]) for r in regs)
        return FP + total // len(regs)

    def ai_retreats(self, side, enemy):
        if not getattr(side, "ai", False) or not side.front_has_units():
            return False
        if self.days < max(1, self.d.min_days + getattr(side, "retreat_delay", 0)):
            return False
        d = self.d
        margin = d.ai_dice_margin_raider if getattr(side, "siege_raider", False) else d.ai_dice_margin
        if (enemy.dice + enemy.dice_mod) - (side.dice + side.dice_mod) >= margin \
                and side.side_morale < d.ai_dice_morale:
            return "dice"
        # The engine adds one more list check to this rule that is not decoded.
        if not side.boxes[LEFT].all and not side.boxes[RIGHT].all and side.side_morale < d.ai_flank_morale:
            return "flank"
        if self.terrain_effectiveness(side) < d.ai_terrain \
                and not self.frontage(side) > fmul(self.frontage(enemy), d.ai_frontage_ratio):
            return "terrain"
        return False

    # ── end rules ──
    def update_overcrowding(self):
        """1 - smaller/larger front frontage, applied to the larger side
        (scaled per category by fe_overcrowding_<category>). The daily war loop
        (fe_combat_daily_countries_at_war) runs it for every battle, with or
        without a commander. Its modifiers use recalculate_immediately, so they
        act in the next combat day (pdx-maint note 332)."""
        if not self.overcrowding:
            return
        a, d = self.att, self.dfn
        ca = sum(r.stat("frontage") for t in FRONT for r in a.boxes[t].all)
        cd = sum(r.stat("frontage") for t in FRONT for r in d.boxes[t].all)
        large, small = (a, d) if ca >= cd else (d, a)
        lc, sc = max(ca, cd), min(ca, cd)
        pen = max(0, FP - fdiv(sc, lc)) if lc > 0 else 0
        large.oc_penalty, small.oc_penalty = pen, 0

    def overrun(self, factor, flag):
        a, d = self.att, self.dfn
        at, dt = a.total_strength(), d.total_strength()
        a_front = at if a.front_has_units() else 0
        d_front = dt if d.front_has_units() else 0
        if not (flag and d.side_morale > self.d.collapse):
            if fdiv(at, factor * FP) > d_front:
                return self.finish("attacker", "defender overrun", capture=True)
        if not (flag and a.side_morale > self.d.collapse):
            if fdiv(dt, factor * FP) > a_front:
                return self.finish("defender", "attacker overrun", capture=True)
        return False

    def finish(self, winner, reason, capture=False):
        self.result = {"winner": winner, "reason": reason, "days": self.days, "captured": capture}
        loser = self.dfn if winner == "attacker" else self.att
        if capture:
            for r in loser.regiments:
                r.cur -= fmul(r.cur, self.d.imprisoned_death)
        return True

    # ── one combat day (0x39f89b0) ──
    def day(self):
        a, d = self.att, self.dfn
        if not any(r.box for r in a.regiments) or not any(r.box for r in d.regiments):
            return self.finish("defender" if any(r.box for r in d.regiments) else "attacker", "no units")
        a.recompute_morale()
        d.recompute_morale()
        a.update_combined_arms()
        d.update_combined_arms()
        self.update_overcrowding()
        self.days += 1
        if self.phase == -1:
            self.roll(a)
            self.roll(d)
            self.phase = 0
            if self.overrun(self.d.initial_overrun, False):
                return True
        started = False
        if self.days > self.d.bombard_days and not self.main_phase:
            self.main_phase = True
            self.main_start = self.days
            started = True
            for r in a.regiments + d.regiments:
                r.target = None
        if self.phase >= self.d.days_per_phase or started:
            if self.phase >= self.d.days_per_phase:
                self.phase = 0
            self.roll(a)
            self.roll(d)
        self.log(f"dice att {a.dice}{a.dice_mod:+d} def {d.dice}{d.dice_mod:+d}")
        if not self.main_phase:
            self.bombard(a, d)
            self.bombard(d, a)
        else:
            self.handle_reserves(a, d)
            self.initiative(a)
            self.handle_reserves(d, a)
            self.initiative(d)
            self.tick(a, d)
            self.tick(d, a)
        for side in (a, d):
            for bt in (LEFT, CENTER, RIGHT, RESERVES):
                for r in side.boxes[bt].all:
                    r.pend_mor += self.d.morale_tick
            for r in side.regiments:
                ps = max(0, min(r.pend_str, r.cur))
                pm = max(0, min(r.pend_mor, r.morale))
                r.cur -= ps
                r.morale -= pm
                r.pend_str = r.pend_mor = 0
            for bt in FRONT:
                for r in list(side.boxes[bt].all):
                    if r.cur < 100 or r.morale < self.d.collapse:
                        self.retreat(r)
                        r.break_day = self.days
                        self.log(f"broken {side.name[0]}{r.id}")
            side.recompute_morale()
        if self.days >= max(1, self.d.min_days):
            if not a.front_has_units():
                return self.finish("defender", "attacker broke")
            if not d.front_has_units():
                return self.finish("attacker", "defender broke")
            if self.overrun(self.d.initial_overrun, True):
                return True
        else:
            if self.overrun(self.d.morale_overrun, True):
                return True
            if self.overrun(self.d.initial_overrun, True):
                return True
        if getattr(self, "ai_retreat", False):
            for side, enemy, winner in ((a, d, "defender"), (d, a, "attacker")):
                why = self.ai_retreats(side, enemy)
                if why:
                    return self.finish(winner, f"{side.name} AI retreat ({why})")
        self.phase += 1
        return False

    def run(self, max_days=400):
        while self.days < max_days:
            if self.day():
                break
        return self.result


# ── Reporting ────────────────────────────────────────────────────

def summarize(battle):
    rs = battle.d.regiment_size
    out = dict(battle.result or {"winner": None, "days": battle.days})
    for side in (battle.att, battle.dfn):
        start = sum(r.start_cur for r in side.regiments)
        end = sum(r.cur for r in side.regiments)
        out[side.name] = {"men_start": round(ffloat(start) * rs), "men_end": round(ffloat(end) * rs),
                          "loss_pct": round(100 * (start - end) / start, 1) if start else 0.0}
    return out


EXAMPLE = {
    "topography": "flatland", "vegetation": "grasslands", "climate": None,
    "terrain_defender_dice": 0, "location_frontage": 10,
    "attacker": {"regiments": [{"type": "a_footmen", "count": 10}],
                 "modifiers": {"discipline": 0.0}},
    "defender": {"regiments": [{"type": "a_footmen", "count": 10}],
                 "modifiers": {"discipline": 0.0}},
}


