"""
fe_core: the single home for HWO combat-tooling shared data.

Everything that used to be copy-pasted across morale_normalization,
strength_normalization, stat_scraper, combat_sim and balance_report lives
here: the category size tables, age vocabulary, fold constants, the balance
flavor tables, the fold/normalization math, and the low-level unit-file
tokenizer + copy_from chain walker.

Import this; do NOT re-declare any of it locally. Drift between duplicated
copies is exactly what made strength_normalization stale (see
tools/TOOLS_REFACTOR_PLAN.md).

Two fold conventions (both verified exact against the live unit files):
  Morale  — multiplicative, /FOLD_MDT (=10). Norm x tmpl_flavor x cat_flavor
            all fold into the template value; category morale_damage_taken = 0.
  Strength — additive, /FOLD_SDT (=5). norm + armor. For per-age norm the
            template carries (1+norm)/5-1 and the category carries armor/5;
            for a category whose norm is age-constant the template carries the
            baseline 1/5-1 and the category carries (norm+armor)/5.
The LSDM/LMDM static modifiers multiply the folded values back at runtime.
"""

import re
from pathlib import Path

# pdx-game: the mod root is set at run time with set_mod_root(). None means vanilla only.
MOD_ROOT = None
UNIT_TYPES_REL = "in_game/common/unit_types"
CATEGORIES_REL = "in_game/common/unit_categories"
VANILLA_INSTALL = Path("/mnt/d/Program Files (x86)/Steam/steamapps/common/Europa Universalis V/game")
VANILLA_GAME = VANILLA_INSTALL
VANILLA_TRACKER = Path("/mnt/c/Users/Mjaklitsch/Documents/Paradox Interactive/Europa Universalis V/mod/"
                       ".dev-mods/vanilla-tracker/repo.git")
VANILLA_CACHE = Path.home() / ".cache" / "pdx-game" / "vanilla"


def set_mod_root(path):
    """Read mod files from this mod folder, or vanilla only with None."""
    global MOD_ROOT
    MOD_ROOT = Path(path) if path else None


def use_vanilla_install():
    """Read vanilla from the D: install."""
    global VANILLA_GAME
    VANILLA_GAME = VANILLA_INSTALL
# The vanilla dirs the combat tools read. use_vanilla_ref extracts only these.
VANILLA_REF_DIRS = [
    "in_game/common/unit_types", "in_game/common/unit_categories",
    "in_game/common/auto_modifiers", "in_game/common/advances",
    "in_game/common/levies",
    "loading_screen/common/defines", "main_menu/common/static_modifiers",
]
# 1.4.0-beta Rio Salado. The D: install can hold another version (the user
# switches Steam branches for playtests).
DEFAULT_VANILLA_REF = "fcd7301f"


def use_vanilla_ref(ref=DEFAULT_VANILLA_REF):
    """Point VANILLA_GAME at a vanilla-tracker commit instead of the D: install.
    The commit's combat dirs are extracted once into tools/.vanilla_cache/<sha>.
    Returns the full commit sha."""
    import subprocess
    global VANILLA_GAME
    git = ["git", f"--git-dir={VANILLA_TRACKER}"]
    sha = subprocess.run(git + ["rev-parse", "--verify", f"{ref}^{{commit}}"],
                         check=True, capture_output=True, text=True).stdout.strip()
    out = VANILLA_CACHE / sha
    stamp = "\n".join([sha] + VANILLA_REF_DIRS) + "\n"
    marker = out / ".complete"
    # The marker lists the extracted dirs, so a longer VANILLA_REF_DIRS re-extracts.
    if not marker.exists() or marker.read_text() != stamp:
        out.mkdir(parents=True, exist_ok=True)
        archive = subprocess.run(git + ["archive", sha] + VANILLA_REF_DIRS,
                                 check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", str(out)], input=archive, check=True)
        marker.write_text(stamp)
    VANILLA_GAME = out
    return sha


def vanilla_files(rel):
    """The vanilla files of one content dir (relative to the game root)."""
    return sorted(f for f in (VANILLA_GAME / rel).glob("*.txt") if f.name != "readme.txt")


def live_files(rel):
    """The files the game loads for one content dir: every mod file, plus each
    vanilla file that no mod file of the same name shadows."""
    mod = {f.name: f for f in (MOD_ROOT / rel).glob("*.txt")}
    vanilla = {f.name: f for f in vanilla_files(rel) if f.name not in mod}
    return [f for _, f in sorted({**vanilla, **mod}.items())]

# ── Age vocabulary ───────────────────────────────────────────────
AGE_NAMES = [
    "age_1_traditions", "age_2_renaissance", "age_3_discovery",
    "age_4_reformation", "age_5_absolutism", "age_6_revolutions",
]
AGE_ORDER = AGE_NAMES  # alias used by stat_scraper / combat_sim
AGE_LABELS = ["Age 1", "Age 2", "Age 3", "Age 4", "Age 5", "Age 6"]
AGE_SHORT = ["A1", "A2", "A3", "A4", "A5", "A6"]

# ── Fold + reference constants (verified) ────────────────────────
FOLD_MDT = 1.0                  # morale fold RETIRED: land defines are vanilla 1.4 (2026-10-05)
FOLD_SDT = 1.0                  # strength fold RETIRED by the axis migration (2026-07-18)
REFERENCE_PER_FRONTAGE = 0.5    # 500 men = 0.5 game units, per frontage point
MORALE_REFERENCE = 1.0          # 1000 men = 1.0, baseline regiment (morale)
FRONTAGES = [1, 2, 3, 4, 5, 6]
REFERENCES = [REFERENCE_PER_FRONTAGE * f for f in FRONTAGES]

# max_strength per category per age (authoritative)
# Axis ladders: flat men per frontage point x frontage(=age index)
STRENGTHS = {
    "heavy_infantry": [0.50, 1.00, 1.50, 2.00, 2.50, 3.00],
    "light_infantry": [0.50, 1.00, 1.50, 2.00, 2.50, 3.00],
    "heavy_cavalry":  [0.20, 0.40, 0.60, 0.80, 1.00, 1.20],
    "light_cavalry":  [0.20, 0.40, 0.60, 0.80, 1.00, 1.20],
    "artillery":      [0.20, 0.40, 0.60, 0.80, 1.00, 1.20],
}

# ── Balance flavor tables (the clean, editable design knobs) ──────
# Morale-taken flavor, folded multiplicatively into the template.
# Axis flavors (flat by design): infantry discipline 0.85, light morale
# taken 1.40, cavalry credit 0.5, artillery crew discipline 0.70.
TEMPLATE_EXISTING_MDT = {
    "heavy_infantry": [-0.15] * 6,
    "light_infantry": [0.19] * 6,      # 0.85 x 1.40 - 1
    "heavy_cavalry":  [-0.50] * 6,
    "light_cavalry":  [-0.30] * 6,     # 0.50 x 1.40 - 1
    "artillery":      [-0.30] * 6,
}
CATEGORY_EXISTING_MDT = {c: 0.0 for c in STRENGTHS}

# Strength-taken armor (design value, per category); folded /FOLD_SDT.
# Strength roles now live in category damage_taken (dt = size ratio x role);
# per-category role product for display decomposition:
CATEGORY_EXISTING_SDT = {
    "heavy_infantry": -0.25,
    "light_infantry":  0.30,
    "heavy_cavalry":  -0.25,
    "light_cavalry":   0.30,
    "artillery":       0.25,
}

# ── Category name maps ───────────────────────────────────────────
CATEGORY_SHORTHAND = {
    "HI": "army_heavy_infantry",
    "LI": "army_light_infantry",
    "HC": "army_heavy_cavalry",
    "LC": "army_light_cavalry",
    "ART": "army_artillery",
    "AUX": "army_auxiliary",
}
SHORTHAND_REVERSE = {v: k for k, v in CATEGORY_SHORTHAND.items()}

# short key (heavy_infantry) ↔ block name (army_heavy_infantry)
CATEGORY_BLOCK_NAMES = {c: f"army_{c}" for c in STRENGTHS}
CAT_KEY_FROM_BLOCK = {v: k for k, v in CATEGORY_BLOCK_NAMES.items()}

DISPLAY_NAMES = {
    "heavy_infantry": "Heavy Inf",
    "light_infantry": "Light Inf",
    "heavy_cavalry":  "Heavy Cav",
    "light_cavalry":  "Light Cav",
    "artillery":      "Artillery",
}
TEMPLATE_NAMES = {
    cat: [f"a_{a}_{cat}" for a in AGE_NAMES] for cat in STRENGTHS
}


# ── Rounding + normalization + fold math ─────────────────────────

def round4(x):
    """Round to 4 decimals — the file-value precision (verified exact)."""
    return round(x, 4)


def morale_norm(strength):
    """Morale size-normalization: (reference / strength) - 1."""
    return MORALE_REFERENCE / strength - 1.0


def strength_norm(strength, frontage):
    """Strength size-normalization: strength / (0.5 * frontage) - 1."""
    return strength / (REFERENCE_PER_FRONTAGE * frontage) - 1.0


def fold_mdt(norm, tmpl_flavor=0.0, cat_flavor=0.0):
    """Folded morale_damage_taken written to a template (multiplicative)."""
    return round4((1.0 + norm) * (1.0 + tmpl_flavor) * (1.0 + cat_flavor) / FOLD_MDT - 1.0)


def fold_sdt(norm, armor=0.0):
    """Folded strength_damage_taken (additive norm + armor)."""
    return round4((1.0 + norm + armor) / FOLD_SDT - 1.0)


def is_constant(vals, tol=0.005):
    return (max(vals) - min(vals)) < tol


# ── Unit-file tokenizer (single parse path) ──────────────────────

BLOCK_RE = re.compile(r"(?:REPLACE:)?(\w+)\s*=\s*\{")


def parse_blocks(text):
    """Return {block_name: body_text} for every top-level `name = { ... }`,
    honoring `REPLACE:` prefixes and skipping `#` comments so braces hidden in
    comments never miscount."""
    blocks = {}
    i = 0
    while i < len(text):
        if text[i] == "#":
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        m = BLOCK_RE.match(text, i)
        if not m:
            i += 1
            continue
        name = m.group(1)
        start = m.end()
        depth = 1
        j = start
        while j < len(text) and depth > 0:
            c = text[j]
            if c == "#":
                while j < len(text) and text[j] != "\n":
                    j += 1
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
            j += 1
        blocks[name] = text[start:j - 1]
        i = j
    return blocks


def extract_scalar(body, key):
    m = re.search(rf"^\s*{key}\s*=\s*(-?[0-9.]+)", body, re.MULTILINE)
    return float(m.group(1)) if m else None


def extract_string(body, key):
    m = re.search(rf"^\s*{key}\s*=\s*([\w\"]+)", body, re.MULTILINE)
    return m.group(1).strip('"') if m else None


def extract_bool(body, key):
    m = re.search(rf"^\s*{key}\s*=\s*(yes|no)", body, re.MULTILINE)
    if not m:
        return None
    return m.group(1) == "yes"


def get_copy_chain(units, name):
    """Walk copy_from from `name` up its inheritance chain (cycle-safe)."""
    chain = []
    cur = name
    seen = set()
    while cur and cur not in seen:
        seen.add(cur)
        if cur not in units:
            break
        chain.append(cur)
        cur = units[cur].get("copy_from")
    return chain


def find_block_span(content, block_name):
    """Locate a top-level block by name in raw text; return (start, end) byte
    offsets of the whole `name = { ... }` span, or None. Used by writers that
    edit a single field in place."""
    pattern = re.compile(rf'(?:^|(?<=[^\w]))(?:REPLACE:)?{re.escape(block_name)}\s*=\s*\{{', re.MULTILINE)
    m = pattern.search(content)
    if not m:
        return None
    brace_start = content.index('{', m.start())
    depth = 1
    pos = brace_start + 1
    while pos < len(content) and depth > 0:
        if content[pos] == '{':
            depth += 1
        elif content[pos] == '}':
            depth -= 1
        pos += 1
    return (m.start(), pos)
