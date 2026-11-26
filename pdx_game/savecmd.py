"""pdx-game savedata: read EU5 text saves offline (no running game needed).

  pdx-game savedata sections SAVE
  pdx-game savedata record SAVE SECTION ID [--block KEY]
  pdx-game savedata queues SAVE [--tag TAG ...] [--top N] [--kind building|road|all]
  pdx-game savedata constructions SAVE [--since OLD] [--tag TAG ...] [--builder country|estate|all]
  pdx-game savedata starts OLD NEW [--tag TAG ...]
  pdx-game savedata countries SAVE [--tag TAG ...] [--sort KEY] [--top N]
  pdx-game savedata buildings SAVE [--type TYPE ...] [--tag TAG ...] [--by-country] [--top N]
  pdx-game savedata ai SAVE [--tag TAG ...]

SAVE is a name in 'save games' (with or without .eu5) or a path. Add --json for machine output.
"""
import collections
import json
import statistics
from pathlib import Path

from pdx_game import savefile as sf


def _save(name, save_dir):
    p = Path(name)
    if p.exists():
        return sf.SaveFile(p)
    p = save_dir / (name if name.endswith(".eu5") else f"{name}.eu5")
    if not p.exists():
        raise SystemExit(f"no save {p}")
    return sf.SaveFile(p)


def _ids(tags, wanted):
    if not wanted:
        return None
    inv = {t: i for i, t in tags.items()}
    out = set()
    for w in wanted:
        if w.upper() in inv:
            out.add(inv[w.upper()])
        elif w.isdigit():
            out.add(int(w))
        else:
            raise SystemExit(f"unknown tag {w}")
    return out


def _out(args, obj, text_lines):
    if args.json:
        print(json.dumps(obj, indent=1, default=str))
    else:
        for line in text_lines:
            print(line)


def cmd_sections(args, save_dir):
    s = _save(args.save, save_dir)
    sec = s.sections()
    rows = sorted(((e - b, n) for n, (b, e) in sec.items()), reverse=True)
    _out(args, {n: e - b for n, (b, e) in sec.items()},
         [f"{size / 1e6:9.2f} MB  {name}" for size, name in rows])


def cmd_record(args, save_dir):
    s = _save(args.save, save_dir)
    text = s.record(args.section, args.id)
    if text is None:
        raise SystemExit(f"no record {args.id} in {args.section}")
    if args.block:
        text = sf.block(text, args.block)
        if text is None:
            raise SystemExit(f"no block {args.block}")
    if args.json:
        print(json.dumps(sf.to_py(sf.parse(text)), indent=1, default=str))
    else:
        print(text)


def _kind(e):
    return "road" if "road_type" in e else "building" if "building_type" in e else "other"


def cmd_queues(args, save_dir):
    s = _save(args.save, save_dir)
    tags = sf.tags(s)
    q = sf.queues(s, _ids(tags, args.tag))
    out, lines = {}, []
    for cid, entries in sorted(q.items(), key=lambda x: -len(x[1])):
        entries = [e for e in entries if args.kind == "all" or _kind(e) == args.kind]
        if not entries:
            continue
        entries.sort(key=lambda e: -e.get("utility", 0))
        tag = tags.get(cid, str(cid))
        out[tag] = entries[:args.top] if args.top else entries
        kinds = collections.Counter(_kind(e) for e in entries)
        lines.append(f"{tag} ({cid}): {len(entries)} entries " + " ".join(f"{k}={v}" for k, v in kinds.items()))
        for e in out[tag]:
            what = e.get("building_type") or f"{e.get('road_type')} -> {e.get('location_to')}"
            it = f" iteration {e['iteration']}" if "iteration" in e else ""
            lines.append(f"   {e.get('utility', 0):12.4f}  {what:32} location {e.get('location')}{it}")
    _out(args, out, lines)


def _constructions(s, tags, wanted, builder):
    blds = sf.buildings(s)
    rows = {}
    for cid, c in sf.constructions(s).items():
        country = int(c["country"]) if c.get("country", "").lstrip("-").isdigit() else None
        if wanted and country not in wanted:
            continue
        who = c.get("estate") or "country"
        if builder == "country" and who != "country":
            continue
        if builder == "estate" and who == "country":
            continue
        b = blds.get(int(c["building"]), {}) if c.get("building") else {}
        rows[cid] = {"country": tags.get(country, country), "country_id": country, "builder": who,
                     "kind": ("road" if c.get("road_target") else "building" if c.get("building")
                              else (c.get("type") or "other").lower()),
                     "what": b.get("type") or c.get("road_type") or c.get("unit") or c.get("price"),
                     "location": int(c["location"]) if c.get("location") else None,
                     "road_target": c.get("road_target"), "progress": c.get("progress"), "total": c.get("total")}
    return rows


def cmd_constructions(args, save_dir):
    s = _save(args.save, save_dir)
    tags = sf.tags(s)
    rows = _constructions(s, tags, _ids(tags, args.tag), args.builder)
    if args.since:
        old = _save(args.since, save_dir).sections() and set(sf.constructions(_save(args.since, save_dir)))
        rows = {k: v for k, v in rows.items() if k not in old}
    summary = collections.Counter((r["builder"], r["kind"]) for r in rows.values())
    lines = [f"{len(rows)} constructions" + (f" new since {args.since}" if args.since else "") + ": " +
             ", ".join(f"{b}/{k} {n}" for (b, k), n in summary.most_common())]
    types = collections.Counter(r["what"] for r in rows.values())
    lines.append("most common: " + ", ".join(f"{k} {v}" for k, v in types.most_common(15)))
    if args.list:
        for cid, r in sorted(rows.items(), key=lambda x: str(x[1]["country"])):
            lines.append(f"   {str(r['country']):6} {r['builder']:16} {r['kind']:8} {str(r['what']):32} "
                         f"location {r['location']}")
    _out(args, rows, lines)


def cmd_starts(args, save_dir):
    """New country constructions in NEW, and their rank in OLD's queue of the same country."""
    old, new = _save(args.old, save_dir), _save(args.new, save_dir)
    tags = sf.tags(new)
    wanted = _ids(tags, args.tag)
    before = set(sf.constructions(old))
    rows = {k: v for k, v in _constructions(new, tags, wanted, "country").items() if k not in before}
    q = sf.queues(old, wanted)
    ranks, lines, per = [], [], []
    for cid, r in rows.items():
        entries = sorted(q.get(r["country_id"], []), key=lambda e: -e.get("utility", 0))
        rank = None
        for i, e in enumerate(entries):
            same = (r["kind"] == "building" and e.get("building_type") == r["what"]) or \
                   (r["kind"] == "road" and e.get("road_type") == r["what"])
            if same and int(e.get("location", -1)) == r["location"]:
                rank = i + 1
                break
        ranks.append(rank)
        per.append({**r, "rank_in_old_queue": rank, "old_queue_size": len(entries)})
    found = [x for x in ranks if x is not None]
    lines.append(f"{len(rows)} new country constructions; {len(found)} were in the old queue"
                 + (f"; rank median {statistics.median(found)}, rank 1 in {sum(1 for x in found if x == 1)}"
                    if found else ""))
    by_kind = collections.Counter((p["kind"], p["rank_in_old_queue"] is not None) for p in per)
    lines.append("by kind (kind, in old queue): " + ", ".join(f"{k} {v}" for k, v in sorted(by_kind.items(), key=str)))
    if args.list:
        for p in sorted(per, key=lambda p: str(p["country"])):
            lines.append(f"   {str(p['country']):6} {p['kind']:8} {str(p['what']):32} location {p['location']}  "
                         f"rank {p['rank_in_old_queue']} of {p['old_queue_size']}")
    _out(args, per, lines)


def cmd_countries(args, save_dir):
    """Economy and AI inputs per landed country."""
    s = _save(args.save, save_dir)
    tags = sf.tags(s)
    wanted = _ids(tags, args.tag)
    eco = sf.economy(s)
    tb = sf.tax_base(s)
    q = sf.queues(s, wanted)
    rows = {}
    for cid, tax in tb.items():
        if wanted and cid not in wanted:
            continue
        e = eco.get(cid, {})
        num = lambda k: float(e.get(k, 0) or 0)
        rows[tags.get(cid, cid)] = {
            "id": cid, "gold": num("gold"), "tax_base": round(tax, 3), "loan_capacity": num("loan_capacity"),
            "income": num("income"), "expense": num("expense"), "balance": float(e.get("recent_balance_median", 0) or 0),
            "debt": num("total_debt"), "personality": e.get("ai_personality"), "rank": e.get("level"),
            "queue": len(q.get(cid, [])),
            "queue_roads": sum(1 for x in q.get(cid, []) if "road_type" in x)}
    order = sorted(rows.items(), key=lambda x: -float(x[1].get(args.sort) or 0))
    if args.top:
        order = order[:args.top]
    lines = [f"{'tag':6}{'gold':>10}{'tax':>9}{'loancap':>10}{'income':>9}{'expense':>9}{'balance':>9}"
             f"{'queue':>7}{'roads':>6}  personality   (balance = median of the 12 recent months)"]
    for tag, r in order:
        lines.append(f"{str(tag):6}{r['gold']:>10.1f}{r['tax_base']:>9.2f}{r['loan_capacity']:>10.0f}"
                     f"{r['income']:>9.2f}{r['expense']:>9.2f}{r['balance']:>9.2f}{r['queue']:>7}"
                     f"{r['queue_roads']:>6}  {r['personality']}")
    _out(args, dict(order), lines)


def cmd_buildings(args, save_dir):
    """Building levels by type (and by owner)."""
    s = _save(args.save, save_dir)
    tags = sf.tags(s)
    wanted = _ids(tags, args.tag)
    types = set(args.type or [])
    count, levels = collections.Counter(), collections.Counter()
    per = collections.defaultdict(collections.Counter)
    for b in sf.buildings(s).values():
        t = b.get("type")
        owner = int(b["owner"]) if b.get("owner", "").lstrip("-").isdigit() else None
        if types and t not in types:
            continue
        if wanted and owner not in wanted:
            continue
        lv = float(b.get("level", 1) or 1)
        count[t] += 1
        levels[t] += lv
        per[t][tags.get(owner, owner)] += lv
    lines = [f"{'building':40}{'count':>8}{'levels':>10}"]
    out = {}
    for t, n in levels.most_common(args.top or None):
        lines.append(f"{str(t):40}{count[t]:>8}{n:>10.0f}")
        out[t] = {"count": count[t], "levels": n}
        if args.by_country:
            out[t]["by_country"] = dict(per[t])
            lines.append("    " + ", ".join(f"{k} {v:g}" for k, v in per[t].most_common(15)))
    _out(args, out, lines)


def cmd_ai(args, save_dir):
    """AI memory per country: saving mode, building AI timers, governor (proximity) candidate and road path."""
    s = _save(args.save, save_dir)
    tags = sf.tags(s)
    wanted = _ids(tags, args.tag)
    mem = sf.ai_memory(s)
    rows = {tags.get(c, c): m for c, m in mem.items() if not wanted or c in wanted}
    modes = collections.Counter(m.get("saving_mode", "none") for m in rows.values())
    cand = sum(1 for m in rows.values() if m.get("ai_best_proximity_candidate"))
    lines = [f"{len(rows)} countries with AI memory; saving mode: " + ", ".join(f"{k} {v}" for k, v in modes.most_common()),
             f"with a governor (proximity) candidate: {cand}"]
    if args.tag or args.list:
        lines.append(f"{'tag':8}{'saving':>8}{'queue':>7}{'next_update':>13}{'next_clear':>12}  candidate (road path length)")
        for tag, m in sorted(rows.items(), key=lambda x: str(x[0])):
            path = m.get("proximity_road_path")
            lines.append(f"{str(tag):8}{m.get('saving_mode', '-'):>8}{m.get('queue', 0):>7}"
                         f"{m.get('building_ai_next_update', '-'):>13}{m.get('building_ai_next_clear', '-'):>12}  "
                         f"{m.get('ai_best_proximity_candidate', '-')}" + (f" ({len(path)})" if path else ""))
    _out(args, rows, lines)


def register(sub, save_dir):
    sd = sub.add_parser("savedata", help="read EU5 text saves offline: sections, records, AI queues, constructions",
                        description=__doc__.split("\n\n")[0])
    sds = sd.add_subparsers(dest="savedata_cmd", required=True)

    def add(name, fn, help):
        q = sds.add_parser(name, help=help, description=help)
        q.set_defaults(fn=lambda args, state, fn=fn: fn(args, save_dir))
        q.add_argument("--json", action="store_true", help="print JSON")
        return q

    q = add("sections", cmd_sections, "list the top-level sections and their sizes (indexes the save once)")
    q.add_argument("save")
    q = add("record", cmd_record, "print one database record of a section, or one block of it")
    q.add_argument("save")
    q.add_argument("section", help="e.g. countries, building_manager, construction_manager")
    q.add_argument("id", type=int)
    q.add_argument("--block", help="print only this block of the record, e.g. ai_memory")
    q = add("queues", cmd_queues, "AI building queues per country, highest utility first (engine units)")
    q.add_argument("save")
    q.add_argument("--tag", nargs="+", help="country tags or ids")
    q.add_argument("--top", type=int, default=10, help="entries per country (0 = all)")
    q.add_argument("--kind", choices=["building", "road", "all"], default="all")
    q = add("constructions", cmd_constructions, "running constructions: builder, building type, location")
    q.add_argument("save")
    q.add_argument("--since", metavar="OLD", help="only constructions that are not in this older save")
    q.add_argument("--tag", nargs="+")
    q.add_argument("--builder", choices=["country", "estate", "all"], default="all")
    q.add_argument("--list", action="store_true", help="print every construction")
    q = add("countries", cmd_countries, "economy and AI inputs per landed country: gold, tax base (sum of location "
            "tax), loan capacity, income, expense, balance, AI queue size, personality")
    q.add_argument("save")
    q.add_argument("--tag", nargs="+")
    q.add_argument("--sort", default="tax_base", help="column to sort by, highest first (default tax_base)")
    q.add_argument("--top", type=int, default=25, help="rows to print (0 = all)")
    q = add("buildings", cmd_buildings, "building counts and levels by type; --by-country lists the owners")
    q.add_argument("save")
    q.add_argument("--type", nargs="+", help="building types")
    q.add_argument("--tag", nargs="+", help="owners")
    q.add_argument("--by-country", action="store_true")
    q.add_argument("--top", type=int, default=40, help="types to print (0 = all)")
    q = add("ai", cmd_ai, "AI memory: saving mode, building AI update/clear days, governor (proximity) candidate")
    q.add_argument("save")
    q.add_argument("--tag", nargs="+")
    q.add_argument("--list", action="store_true", help="print every country")
    q = add("starts", cmd_starts, "new country constructions between two saves and their rank in the older "
            "save's AI queue")
    q.add_argument("old")
    q.add_argument("new")
    q.add_argument("--tag", nargs="+")
    q.add_argument("--list", action="store_true")
