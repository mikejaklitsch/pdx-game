"""
Stat Scraper: reads the unit/category files the game loads (mod files plus
unshadowed vanilla files), resolves inheritance,
writes tools/combat_config.json for use by combat_sim.py.

The config file is fully managed by this tool. Never hand-edit it.

Usage:
  python3 stat_scraper.py           # generate combat_config.json
  python3 stat_scraper.py --check   # compare current config vs fresh scrape
  python3 stat_scraper.py --dump    # print resolved stats to stdout
  python3 stat_scraper.py --vanilla-ref fcd7301f
      # read vanilla from a vanilla-tracker commit, not the D: install
  python3 stat_scraper.py --vanilla-only [--vanilla-ref REF]
      # vanilla unit and category files only -> combat_config_vanilla.json
      # (the tracker ref defaults to fe_core.DEFAULT_VANILLA_REF here)
"""

import json
import re
import sys
from pathlib import Path

from . import core as hc
from .core import (
    parse_blocks, extract_scalar, extract_string, extract_bool, get_copy_chain,
)


STAT_KEYS = [
    "max_strength", "combat_power", "frontage",
    "damage_taken",
    "strength_damage_taken", "strength_damage_done",
    "morale_damage_taken", "morale_damage_done",
    "flanking_ability", "secure_flanks_defense",
    "initiative", "combat_speed",
    "bombard_efficiency",
]

CATEGORY_SHORTHAND = hc.CATEGORY_SHORTHAND
SHORTHAND_REVERSE = hc.SHORTHAND_REVERSE

OVERCROWDING_CAPS = {
    "army_heavy_infantry": 0.90,
    "army_light_infantry": 0.25,
    "army_heavy_cavalry": 0.80,
    "army_light_cavalry": 0.30,
    "army_artillery": 0.25,
    "army_auxiliary": 0.25,
}

AGE_ORDER = hc.AGE_ORDER


# ── Parsing (tokenizer primitives come from fe_core) ────────────

def extract_combat(body):
    """The `combat = { terrain = value }` table (topography, vegetation, climate keys)."""
    sub = parse_blocks(body).get("combat")
    if sub is None:
        return None
    return {k: float(v) for k, v in re.findall(r"(\w+)\s*=\s*(-?[0-9.]+)", sub)}


def parse_categories(text):
    blocks = parse_blocks(text)
    cats = {}
    for name, body in blocks.items():
        if not name.startswith("army_"):
            continue
        c = {}
        for k in STAT_KEYS:
            v = extract_scalar(body, k)
            if v is not None:
                c[k] = v
        combat = extract_combat(body)
        if combat:
            c["combat"] = combat
        if extract_bool(body, "bombard"):
            c["bombard"] = True
        cats[name] = c
    return cats


def parse_units(text):
    blocks = parse_blocks(text)
    units = {}
    for name, body in blocks.items():
        u = {"name": name}
        for k in STAT_KEYS:
            v = extract_scalar(body, k)
            if v is not None:
                u[k] = v
        u["category"] = extract_string(body, "category")
        u["copy_from"] = extract_string(body, "copy_from")
        u["upgrades_to"] = extract_string(body, "upgrades_to")
        u["age"] = extract_string(body, "age")
        combat = extract_combat(body)
        if combat:
            u["combat"] = combat
        for flag in ("default", "levy", "buildable", "empty", "hide", "is_special"):
            val = extract_bool(body, flag)
            if val is not None:
                u[flag] = val
        units[name] = u
    return units


# ── Resolution ───────────────────────────────────────────────────

def resolve_category(units, name):
    for n in get_copy_chain(units, name):
        cat = units[n].get("category")
        if cat:
            return cat
    return None


def resolve_age(units, name):
    for n in get_copy_chain(units, name):
        age = units[n].get("age")
        if age:
            return age
    return None


def resolve_unit(units, categories, name):
    """Resolve full stats: category baseline + all copy_from layers summed."""
    chain = get_copy_chain(units, name)
    cat_name = resolve_category(units, name)
    age = resolve_age(units, name)
    cat_stats = categories.get(cat_name, {}) if cat_name else {}

    resolved = {k: cat_stats.get(k, 0.0) for k in STAT_KEYS}
    # Terrain values add up along the chain like the scalar stats.
    combat = dict(cat_stats.get("combat", {}))

    for n in reversed(chain):
        for k in STAT_KEYS:
            if k in units[n]:
                resolved[k] += units[n][k]
        for t, v in units[n].get("combat", {}).items():
            combat[t] = combat.get(t, 0.0) + v

    u = units[name]
    result = {
        "category": cat_name,
        "age": age,
        "levy": u.get("levy", False),
        "buildable": u.get("buildable", True),
        "is_special": u.get("is_special", False),
        # is_special anywhere in the copy_from chain (levies readme: such a unit is not generic)
        "special_chain": any(units[n].get("is_special") for n in chain),
        "upgrades_to": u.get("upgrades_to"),
    }
    if u.get("empty") or u.get("hide"):
        result["template"] = True

    for k, v in resolved.items():
        result[k] = round(v, 4)
    result["combat"] = {t: round(v, 4) for t, v in sorted(combat.items()) if v}
    result["bombard"] = bool(cat_stats.get("bombard"))

    return result


# ── Standard unit chains ─────────────────────────────────────────

STANDARD_CHAINS = {
    "army_heavy_infantry": [
        "a_footmen", "a_men_at_arms", "a_halberdiers",
        "a_pikemen", "a_musketeers", "a_fusiliers",
    ],
    "army_light_infantry": [
        "a_archers", "a_crossbowmen", "a_early_arquebusiers",
        "a_arquebusiers", "a_hunters", "a_sharpshooters",
    ],
    "army_heavy_cavalry": [
        "a_armored_horsemen", "a_heavy_cavalrymen", "a_lancers",
        "a_heavy_lancers", "a_gallop_cavalry", "a_cuirassiers",
    ],
    "army_light_cavalry": [
        "a_horsemen", "a_cavalrymen", "a_light_lancers",
        "a_pistoleers", "a_hussars", "a_light_dragoons",
    ],
    "army_artillery": [
        None, "a_houfnice", "a_falconet",
        "a_chambered_cannon", "a_royal_mortar", "a_flying_battery",
    ],
    "army_auxiliary": [
        "a_camp_followers", "a_supply_carts", "a_supply_convoy",
        "a_baggage_train", "a_wagon_train", "a_logistics_corps",
    ],
}


def get_standard_units():
    return dict(STANDARD_CHAINS)


# ── Main ─────────────────────────────────────────────────────────

def source_files(rel, vanilla_only):
    if vanilla_only or hc.MOD_ROOT is None:
        return hc.vanilla_files(rel)
    return hc.live_files(rel)


def apply_deltas(blocks, deltas, kind):
    """Add a delta table section to parsed blocks before inheritance resolves.
    Stat lines are additive in the game, so a delta on an age template reaches
    every unit that copies it."""
    for name, d in (deltas or {}).items():
        if name not in blocks:
            raise KeyError(f"delta target {kind} {name} not found")
        b = blocks[name]
        for k, v in d.items():
            if k == "combat":
                c = b.setdefault("combat", {})
                for t, tv in v.items():
                    c[t] = c.get(t, 0.0) + tv
            elif k in STAT_KEYS:
                b[k] = b.get(k, 0.0) + v
            else:
                raise KeyError(f"delta key {k} on {name} is not a combat stat")


def scrape(vanilla_only=False, vanilla_sha=None, deltas=None):
    """deltas: {"categories": {name: {stat: add}}, "units": {name: {stat: add}}}."""
    cats_text = "\n".join(
        f.read_text(encoding="utf-8-sig", errors="replace")
        for f in source_files(hc.CATEGORIES_REL, vanilla_only)
    )
    categories = parse_categories(cats_text)

    units_text = "\n".join(
        f.read_text(encoding="utf-8-sig", errors="replace")
        for f in source_files(hc.UNIT_TYPES_REL, vanilla_only)
    )
    all_units = parse_units(units_text)
    if deltas:
        apply_deltas(categories, deltas.get("categories"), "category")
        apply_deltas(all_units, deltas.get("units"), "unit")

    army_names = [
        name for name in all_units
        if (resolve_category(all_units, name) or "").startswith("army_")
    ]

    resolved = {}
    for name in army_names:
        try:
            resolved[name] = resolve_unit(all_units, categories, name)
        except Exception as e:
            print(f"  WARN: {name}: {e}", file=sys.stderr)

    standard = get_standard_units()

    config = {
        "_meta": {
            "generated_by": "stat_scraper.py",
            "note": "Auto-generated. Do not hand-edit.",
            "sources": "vanilla only" if vanilla_only else "mod + unshadowed vanilla",
            "vanilla": f"vanilla-tracker {vanilla_sha}" if vanilla_sha else str(hc.VANILLA_GAME),
        },
        "constants": {
            "base_morale": 3.0,
            "morale_per_age": 0.31,  # vanilla advance curve, linearized (axis_baseline.md)
            "frontage_per_age": 10,
            "overcrowding_base_power": 0.65,
            "overcrowding_tech_reduction_per_age": 0.05,
            "combined_arms_threshold": 0.50,
            "combined_arms_min_share": 0.10,
            "combined_arms_per_type": 0.025,
            "combined_arms_age5_per_type": 0.035,
            "dice_sides": 10,
            "dice_interval": 14,
            # Dice anchors for combat_sim.py, from the land defines
            # the game loads (vanilla 1.4 since 2026-10-05): per roll point
            # = damage modifier x COMBAT_DAMAGE_MULT (strength per 1000 men),
            # base = COMBAT_BASE roll points (eu5_battle dice multiplier).
            **dice_anchors(vanilla_only),
        },
        "overcrowding_caps": OVERCROWDING_CAPS,
        "category_shorthand": CATEGORY_SHORTHAND,
        "categories": {
            name: stats
            for name, stats in categories.items()
            if name.startswith("army_")
        },
        "units": {
            name: data
            for name, data in resolved.items()
            if not data.get("template")
        },
        "standard_units": standard,
    }

    return config


def dice_anchors(vanilla_only=False):
    from . import sim as eb
    saved, eb.VANILLA_ONLY = eb.VANILLA_ONLY, vanilla_only
    try:
        d = eb.Defines(eb.load_defines())
    finally:
        eb.VANILLA_ONLY = saved
    s_roll = eb.ffloat(d.lsdm) * eb.ffloat(d.cdm) * 1000
    m_roll = eb.ffloat(d.lmdm) * eb.ffloat(d.cdm)
    return {"dice_str_base": round(d.base * s_roll, 5), "dice_str_per_roll": round(s_roll, 5),
            "dice_mor_base": round(d.base * m_roll, 5), "dice_mor_per_roll": round(m_roll, 5),
            "dice_baseline_roll": 4}


