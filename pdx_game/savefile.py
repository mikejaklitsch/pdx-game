"""Read EU5 text saves (.eu5) without loading the whole file.

A save is 600 MB of Paradox script. This module indexes the top-level sections once (byte ranges, cached next
to the tool state), cuts out the records or blocks a question needs, and parses only those with the shared
parser (pdx_utilities.script_parser, keyless mode for the save's unnamed lists).

Layout facts (EU5 1.4):
- Top-level sections start at column 0 (`countries={`). Their database records also start at column 0
  (`4={`), so section ends come from brace counting, not from indentation.
- `countries={ tags={ <id>=<TAG> ... } database={ <id>={ ... } } }`.
- A country's AI building queue: `ai_memory={ building_candidates={ { location= utility= building_type= } ... } }`.
  utility is the engine value x 2^30.
- `construction_manager={ database={ <id>={ country= [estate=] [building=<building id>] [road_target=]
  location= progress= total= ... } } }`.
- `building_manager={ database={ <id>={ type= level= location= owner= ... } } }`.
"""
import hashlib
import statistics
import json
import os
import re
from pathlib import Path

from pdx_utilities import script_parser as sp

INDEX_DIR = Path.home() / ".cache" / "pdx-game" / "save-index"
SECTION = re.compile(rb"^([A-Za-z_][A-Za-z0-9_]*)=\{")
RECORD = re.compile(r"^(\d+)=\{")
RECORD_ANY = re.compile(r"^(\t*)(\d+)=\{")
UTILITY_SCALE = 2 ** 30


def _brace_delta(line: bytes) -> int:
    if b'"' in line:
        line = re.sub(rb'"[^"]*"', b"", line)
    return line.count(b"{") - line.count(b"}")


class SaveFile:
    def __init__(self, path):
        self.path = Path(path)
        self._index = None
        self._cache = {}

    # ------------------------------------------------------------------ sections
    def _index_path(self) -> Path:
        st = self.path.stat()
        key = hashlib.sha1(f"{self.path}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:16]
        return INDEX_DIR / f"{self.path.stem}-{key}.json"

    def sections(self) -> dict:
        """{name: [start byte, end byte]} of the top-level sections."""
        if self._index is not None:
            return self._index
        ip = self._index_path()
        if ip.exists():
            self._index = json.loads(ip.read_text())
            return self._index
        index = {}
        depth, name, start, pos = 0, None, 0, 0
        with open(self.path, "rb") as fh:
            for line in fh:
                if depth == 0:
                    m = SECTION.match(line)
                    if m:
                        name, start = m.group(1).decode(), pos
                if name is not None:
                    depth += _brace_delta(line)
                    if depth <= 0:
                        key = name
                        n = 2
                        while key in index:
                            key, n = f"{name}#{n}", n + 1
                        index[key] = [start, pos + len(line)]
                        name, depth = None, 0
                pos += len(line)
        INDEX_DIR.mkdir(parents=True, exist_ok=True)
        ip.write_text(json.dumps(index))
        self._index = index
        return index

    def section_text(self, name: str) -> str:
        if name not in self._cache:
            start, end = self.sections()[name]
            with open(self.path, "rb") as fh:
                fh.seek(start)
                self._cache[name] = fh.read(end - start).decode("utf-8", "replace")
        return self._cache[name]

    # ------------------------------------------------------------------ records
    def records(self, section: str):
        """Yield (id, text) for each database record (`<id>={ ... }`) of a section. The records' indentation is taken
        from the first record line (column 0 in most managers, two tabs in `locations`)."""
        text = self.section_text(section)
        indent = None
        rid, buf, depth = None, [], 0
        for line in text.splitlines(keepends=True):
            if rid is None:
                m = RECORD_ANY.match(line)
                if not m or (indent is not None and m.group(1) != indent):
                    continue
                if indent is None:
                    if m.group(1) == "" or line.startswith("\t\t"):
                        indent = m.group(1)
                    else:
                        continue
                rid, buf, depth = int(m.group(2)), [], 0
            buf.append(line)
            depth += _brace_delta(line.encode()) if '"' in line else line.count("{") - line.count("}")
            if depth <= 0:
                yield rid, "".join(buf)
                rid = None

    def record(self, section: str, rid: int):
        for i, text in self.records(section):
            if i == rid:
                return text
        return None


# ---------------------------------------------------------------------- parsing helpers
def block(text: str, key: str):
    """The text of the first `key={ ... }` block at any depth, or None."""
    m = re.search(r"(^|[\s{])" + re.escape(key) + r"=\{", text, re.M)
    if not m:
        return None
    i = m.end() - 1
    depth = 0
    for j in range(i, len(text)):
        c = text[j]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[m.start(1) if m.group(1) else m.start():j + 1].strip()
    return None


def parse(text: str):
    """Shared-parser nodes of a save fragment."""
    return sp.parse(sp.tokenize(text), text, keyless=True)


def to_py(nodes):
    """Nodes to Python: a keyed block becomes a dict (a repeated key becomes a list), an unkeyed list a list."""
    if not isinstance(nodes, list):
        return nodes
    if nodes and all(n.get("key") is None for n in nodes if isinstance(n, dict)):
        return [to_py(n["val"]) if isinstance(n, dict) else n for n in nodes]
    out = {}
    for n in nodes:
        if not isinstance(n, dict) or n.get("type") != "node":
            continue
        k, v = n.get("key"), to_py(n.get("val"))
        if k in out:
            if not isinstance(out[k], list) or not out.get(f"__multi_{k}"):
                out[k] = [out[k]]
                out[f"__multi_{k}"] = True
            out[k].append(v)
        else:
            out[k] = v
    return {k: v for k, v in out.items() if not str(k).startswith("__multi_")}


def fields(text: str, keys, depth: int = 1) -> dict:
    """Fast scalar fields `key=value` at one indentation depth inside a record, without a full parse."""
    want = set(keys)
    out = {}
    tabs = "\t" * depth
    for line in text.splitlines():
        if line.startswith(tabs) and not line.startswith(tabs + "\t"):
            k, eq, v = line[depth:].partition("=")
            if eq and k in want and not v.startswith("{"):
                out[k] = v.strip().strip('"')
    return out


# ---------------------------------------------------------------------- game objects
def location_keys(save: SaveFile) -> dict:
    """{location id: location key}. The save's metadata lists the keys in id order (id = 1-based position); the
    order is not that of map_data/definitions.txt."""
    m = re.search(r"locations=\{([^}]*)\}", save.section_text("metadata"))
    return {i + 1: k for i, k in enumerate(m.group(1).split())} if m else {}


def tags(save: SaveFile) -> dict:
    """{country id: tag}"""
    t = block(save.section_text("countries"), "tags") or ""
    return {int(m.group(1)): m.group(2) for m in re.finditer(r"(\d+)=([A-Z0-9_]+)", t)}


def queues(save: SaveFile, only=None) -> dict:
    """{country id: [{location, utility, building_type}]} of the AI building queues; utility in engine units."""
    out = {}
    for cid, text in save.records("countries"):
        if only is not None and cid not in only:
            continue
        b = block(text, "building_candidates")
        if not b:
            continue
        rows = to_py(parse(b)).get("building_candidates") or []
        entries = []
        for r in rows if isinstance(rows, list) else [rows]:
            if isinstance(r, dict):
                e = dict(r)
                if "utility" in e:
                    e["utility"] = int(e["utility"]) / UTILITY_SCALE
                entries.append(e)
        out[cid] = entries
    return out


def buildings(save: SaveFile) -> dict:
    """{building id: {type, level, location, owner}}"""
    out = {}
    for bid, text in save.records("building_manager"):
        out[bid] = fields(text, ("type", "level", "location", "owner"))
    return out


def constructions(save: SaveFile) -> dict:
    """{construction id: fields}; building constructions carry the building's id in `building`. `spent` is the gold
    paid so far (actual_currency_spent): the payer pays the price over the construction time."""
    out = {}
    for cid, text in save.records("construction_manager"):
        out[cid] = fields(text, ("type", "country", "payer", "estate", "building", "location", "road_target",
                                 "road_type", "progress", "total", "price", "unit"))
        paid = block(text, "actual_currency_spent")
        if paid:
            out[cid].update({"spent": v for k, v in fields(paid, ("gold",), depth=2).items()})
    return out


def locations(save: SaveFile, keys=("owner", "controller", "tax", "possible_tax", "control", "development",
                                       "rank", "market")) -> dict:
    """{location id: {key: value}} of scalar fields of each location record. Fields that are 0 are often absent."""
    return {lid: fields(text, keys, depth=3) for lid, text in save.records("locations")}


def tax_base(save: SaveFile, locs=None) -> dict:
    """{country id: sum of location tax}: the tax base the AI uses (country+0x3200 in 1.4)."""
    locs = locs if locs is not None else locations(save, ("owner", "tax"))
    out = {}
    for l in locs.values():
        if l.get("owner"):
            o = int(l["owner"])
            out[o] = out.get(o, 0.0) + float(l.get("tax", 0) or 0)
    return out


ECONOMY = ("income", "expense", "loan_capacity", "total_debt", "bankrupt", "creditworthiness", "minting_efficiency")
ECONOMY_LISTS = ("recent_balance", "monthly_gold")


def number_list(text: str, key: str):
    """The numbers of an inline list `key={ 1 2 3 }`, or None."""
    m = re.search(r"(^|\s)" + re.escape(key) + r"=\{([^{}]*)\}", text, re.M)
    return [float(x) for x in m.group(2).split()] if m else None


def economy(save: SaveFile) -> dict:
    """{country id: gold, economy fields, ai_personality, country_type, level, rank}"""
    out = {}
    for cid, text in save.records("countries"):
        row = fields(text, ("ai_personality", "country_type", "level", "great_power_rank"))
        # The current rank is the last entry of country_rank_history
        ranks = re.findall(r"country_rank=(\w+)", text)
        if ranks:
            row["rank"] = ranks[-1]
        cd = block(text, "currency_data")
        if cd:
            row.update(fields(cd, ("gold", "inflation"), depth=2))
        ec = block(text, "economy")
        if ec:
            row.update(fields(ec, ECONOMY, depth=2))
            for k in ECONOMY_LISTS:
                v = number_list(ec, k)
                if v is not None:
                    row[k] = v
                    row[k + "_median"] = statistics.median(v) if v else 0.0
        out[cid] = row
    return out


AI_MEMORY = ("saving_mode", "building_ai_next_update", "building_ai_next_clear", "ai_best_proximity_candidate",
             "military_stance", "last_privilege_check_failed")


def ai_memory(save: SaveFile) -> dict:
    """{country id: AI memory scalars, proximity_road_path (location ids), queue size}. Dates as day numbers stay raw."""
    out = {}
    for cid, text in save.records("countries"):
        b = block(text, "ai_memory")
        if not b:
            continue
        row = fields(b, AI_MEMORY, depth=2)
        path = number_list(b, "proximity_road_path")
        if path is not None:
            row["proximity_road_path"] = [int(x) for x in path]
        q = block(b, "building_candidates")
        row["queue"] = len(re.findall(r"utility=", q)) if q else 0
        out[cid] = row
    return out


MARKET_GOOD = ("price", "supply", "demand", "stockpile", "possible", "impact")


def markets(save: SaveFile) -> dict:
    """{market id: {center (location id), goods {good: {price, supply, demand, stockpile, possible,
    impact, demanded {source: amount}, supplied {source: amount}}}}}. Demand source `Temporary` is construction
    demand; `Building` is building inputs and upkeep."""
    out = {}
    for mid, text in save.records("market_manager"):
        top = fields(text, ("center",))
        if "center" not in top:
            continue
        goods = {}
        g = block(text, "goods")
        if g:
            for name, gtext in _child_blocks(g, depth=2):
                row = {k: float(v) for k, v in fields(gtext, MARKET_GOOD, depth=3).items()}
                for sub in ("demanded", "supplied"):
                    b = block(gtext, sub)
                    if b:
                        row[sub] = {k: float(v) for k, v in re.findall(r"^\t{4}(\w+)=(\S+)$", b, re.M)}
                goods[name] = row
        out[mid] = {"center": int(top["center"]), "goods": goods}
    return out


def _child_blocks(text: str, depth: int):
    """Yield (key, text) of each `key={ ... }` block at one tab depth."""
    tabs = "\t" * depth
    key, buf = None, []
    for line in text.splitlines(keepends=True):
        if key is None:
            m = re.match(tabs + r"(\w+)=\{\s*$", line)
            if m:
                key, buf = m.group(1), [line]
            continue
        buf.append(line)
        if line.rstrip("\n") == tabs + "}":
            yield key, "".join(buf)
            key = None


def countries(save: SaveFile, keys) -> dict:
    """{country id: {key: value}} of scalar fields at the top of each country record."""
    return {cid: fields(text, keys) for cid, text in save.records("countries")}
