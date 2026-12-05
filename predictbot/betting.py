"""Open-exposure guard and betting-pattern analysis over Bet9ja ticket
captures (operator, 5 Dec 2026).

The rulebook prices selections; this module looks at what the operator then
did with them. Two parts, both deterministic and read-only:

- open_exposure: from the newest open-bets capture, what is at stake per
  fixture across every open ticket (singles, doubles and longer folds all
  counted), fixtures where opposing selections are held on different
  tickets, fixtures on more open tickets than the cap, and duplicate slips.
  Fixtures are matched on team names plus kickoff date (never Bet9ja's
  fixture id, which changes once a score appears in the fixture text).
- patterns: over every captured ticket, realised results with the stake-
  weighted closing line value (CLV) of the legs beside them, split by ticket
  shape, by fold and leg tier, by tier staked, by time of day (as a
  discipline measure, not a results one), self-hedging cost, and staking
  after a losing day against after a winning day.

Stake on one leg of a system ticket: each fold-k bucket puts
C(N-1, k-1) x unit stake on every combination that contains the leg, so
that is what the leg carries. A one-leg ticket or a plain accumulator puts
its whole stake on each leg.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from math import comb

import pcbf
import tickets
from storage import DataFolder

GUARD_FILE = "guard.json"                          # optional, in the data folder
DEFAULT_GUARD = {"max_open_tickets_per_fixture": 3, "max_open_stake_per_fixture": None}
WAT = tickets.WAT
BLOCK_HOURS = 4                                    # time-of-day blocks, Bet9ja page time
LEAK_TIERS = ("WATCH", "RESEARCH", "REJECTED", "unpriced")   # legs the rulebook never offered as bets
FOLD_LABEL = {1: "singles", 2: "doubles"}


def guard_settings(df: DataFolder) -> dict:
    out = dict(DEFAULT_GUARD)
    try:
        data = json.loads((df.root / GUARD_FILE).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            out.update({k: data[k] for k in DEFAULT_GUARD if k in data})
    except (OSError, ValueError):
        pass
    return out


def norm(s) -> str:
    return tickets.norm_name(s)


def leg_stakes(t: dict) -> list[dict]:
    """Per leg: {'total': stake carried, 'by_fold': {k: stake}} (Decimal)."""
    legs, buckets = t.get("legs") or [], t.get("buckets") or []
    n = len(legs)
    if not n:
        return []
    if not buckets:
        whole = t.get("stake") or Decimal(0)
        return [{"total": whole, "by_fold": {n: whole}} for _ in legs]
    by_fold: dict = {}
    for b in buckets:
        k, unit = b.get("fold_size"), tickets.dec(b.get("unit_stake"))
        if not k or unit is None or k > n:
            continue
        by_fold[k] = by_fold.get(k, Decimal(0)) + unit * comb(n - 1, k - 1)
    total = sum(by_fold.values(), Decimal(0))
    return [{"total": total, "by_fold": dict(by_fold)} for _ in legs]


def fold_label(k: int) -> str:
    return FOLD_LABEL.get(k, "trebles and longer")


def shape(t: dict) -> str:
    legs, buckets = t.get("legs") or [], t.get("buckets") or []
    if len(legs) <= 1:
        return "single"
    ks = {b.get("fold_size") for b in buckets if b.get("fold_size")}
    if not ks:
        return "accumulator"
    if ks == {1}:
        return "singles only"
    if ks <= {1, 2}:
        return "singles and doubles" if 1 in ks else "doubles only"
    return "with trebles or longer"


def fixture_of(leg: dict, placed):
    """(key, home, away, kickoff) for a ticket leg; key is team names plus
    the kickoff date, with any leading score stripped by split_fixture."""
    home, away, kick = tickets.split_fixture(leg.get("fixture_and_time_raw"), placed)
    if not home:
        return None, None, None, None
    return (norm(home), norm(away), kick.date().isoformat() if kick else ""), home, away, kick


# ------------------------------------------------------------ open exposure

def open_exposure(df: DataFolder, now: datetime, captures, settings: dict | None = None) -> dict:
    """What is open on Bet9ja right now, per fixture, from the newest
    open-bets capture (a ticket a later settled capture shows settled is
    not counted)."""
    settings = settings or guard_settings(df)
    opens = [(p, d) for p, d in captures if str(d.get("schema_version", "")).startswith("bet9ja-ticket-capture")]
    empty = {"captured": None, "age_hours": None, "open_tickets": 0, "open_stake": Decimal(0), "fixtures": [],
             "duplicates": [], "settings": settings, "lookup": {}}
    if not opens:
        return empty
    _, data = max(opens, key=lambda pd: pd[1].get("captured_at_utc") or "")
    captured = data.get("captured_at_utc") or ""
    all_t = {t["id"]: t for t in tickets.all_tickets(captures)}
    ids = [t.get("bet9ja_ticket_id") for t in data.get("tickets") or []]
    open_t = [all_t[i] for i in ids if i in all_t and all_t[i]["status"] == "OPEN"]
    fixtures: dict = {}
    for t in open_t:
        placed = tickets.placed_utc(t["placed_raw"])
        for leg, st in zip(t["legs"], leg_stakes(t)):
            key, home, away, kick = fixture_of(leg, placed)
            if key is None:
                continue
            f = fixtures.setdefault(key, {"key": key, "game": f"{home} v {away}", "kick": kick, "tickets": set(),
                                          "stake": Decimal(0), "sides": {}})
            f["tickets"].add(t["id"])
            f["stake"] += st["total"]
            mk = tickets.market_key(leg.get("market_raw"))
            side = f["sides"].setdefault((mk, norm(leg.get("selection"))),
                                         {"market": leg.get("market_raw") or "", "selection": leg.get("selection") or "",
                                          "stake": Decimal(0), "tickets": set()})
            side["stake"] += st["total"]
            side["tickets"].add(t["id"])
    cap_t, cap_s = settings.get("max_open_tickets_per_fixture"), settings.get("max_open_stake_per_fixture")
    for f in fixtures.values():
        by_market: dict = {}
        for (mk, _), side in f["sides"].items():
            by_market.setdefault(mk, []).append(side)
        f["opposing"] = [sides for sides in by_market.values() if len(sides) > 1]
        flags = []
        if f["opposing"]:
            flags.append("opposing selections held: " + "; ".join(
                " / ".join(f"{s['selection']} ({num(s['stake'])})" for s in sides) for sides in f["opposing"]))
        if cap_t and len(f["tickets"]) >= cap_t:
            flags.append(f"on {len(f['tickets'])} open tickets (cap {cap_t})")
        if cap_s and f["stake"] >= Decimal(str(cap_s)):
            flags.append(f"open stake {num(f['stake'])} at or over the cap {num(Decimal(str(cap_s)))}")
        f["flags"] = flags
    groups: dict = {}
    for t in open_t:
        sig = (tuple(sorted((fixture_of(l, None)[0] or (l.get("fixture_and_time_raw"),), tickets.market_key(l.get("market_raw")),
                             norm(l.get("selection")), str(l.get("odds") or "")) for l in t["legs"])),
               tuple(sorted((b.get("fold_size"), str(b.get("unit_stake"))) for b in t["buckets"])) or ("whole", str(t["stake"])))
        groups.setdefault(sig, []).append(t)
    dups = [sorted(g, key=lambda t: (t["placed"] or datetime.min, t["id"])) for g in groups.values() if len(g) > 1]
    lookup: dict = {}
    for f in fixtures.values():
        lookup.setdefault(f["key"][:2], []).append(f)
    taken = pcbf.parse_time(captured)
    return {"captured": captured, "age_hours": (now - taken).total_seconds() / 3600 if taken else None,
            "open_tickets": len(open_t), "open_stake": sum((t["stake"] for t in open_t), Decimal(0)),
            "fixtures": sorted(fixtures.values(), key=lambda f: (-f["stake"], f["game"])),
            "duplicates": dups, "settings": settings, "lookup": lookup}


def exposure_for(guard: dict, event_name: str, kickoff_utc: str) -> dict | None:
    """The open-exposure entry for a logged selection's game, if any."""
    home, _, away = (event_name or "").partition(" v ")
    cands = guard.get("lookup", {}).get((norm(home), norm(away)), [])
    if not cands:
        return None
    kick = pcbf.parse_time(kickoff_utc)
    for f in cands:
        if not kick or not f["kick"] or abs(f["kick"] - kick) <= timedelta(hours=36):
            return f
    return None


def opposes(fixture: dict, market: str, selection_index, outcomes: int) -> bool:
    """True when an open side on this fixture is a different outcome of the
    same market as the logged selection."""
    idx = int(selection_index or 0)
    home, _, away = fixture["game"].partition(" v ")
    for (mk, _), side in fixture["sides"].items():
        if mk not in pcbf.MAIN_KEYS:
            continue
        side_idx = tickets.side_index(side["selection"], home, away, outcomes)
        if side_idx is not None and side_idx != idx:
            return True
    return False


# ---------------------------------------------------------------- patterns

def num(x) -> str:
    return f"{float(x):,.0f}"


def _wclv(pairs) -> tuple[float | None, float]:
    """Stake-weighted CLV over (stake, clv or None) pairs, and the share of
    stake that had a CLV at all."""
    total = sum(float(s) for s, _ in pairs)
    with_ = [(float(s), c) for s, c in pairs if c is not None]
    cover = sum(s for s, _ in with_)
    if not cover:
        return None, 0.0
    return sum(s * c for s, c in with_) / cover, cover / total if total else 0.0


def _row(key):
    return {"key": key, "tickets": 0, "settled": 0, "won": 0, "staked": Decimal(0), "returned": Decimal(0),
            "open": 0, "pairs": [], "leak": Decimal(0), "leg_stake": Decimal(0)}


def _finish(r: dict) -> dict:
    r["pnl"] = r["returned"] - r["staked"]
    r["roi"] = float(r["pnl"] / r["staked"]) if r["staked"] else None
    r["wclv"], r["clv_cover"] = _wclv(r["pairs"])
    r["leak_share"] = float(r["leak"] / r["leg_stake"]) if r["leg_stake"] else None
    del r["pairs"]
    return r


def patterns(df: DataFolder, tks: list[dict], legs_rows: list[dict], now: datetime) -> dict:
    """See the module docstring. legs_rows: sync_tickets' per-leg rows,
    which carry the logged selection a leg was linked to."""
    sels = {s["selection_record_id"]: s for s in df.read("selection")}
    st = {s["selection_record_id"]: s for s in df.read("settlement")}
    cl = {c["selection_record_id"]: c for c in df.read("closing")
          if not pcbf.seeded_close(c) and not pcbf.cancelled_close(c)}
    record = {(r["ticket"], r["game"], r["market"], r["selection"]): r["record"] for r in legs_rows if r.get("record")}

    def leg_info(t, leg, placed):
        _, home, away, _ = fixture_of(leg, placed)
        game = f"{home} v {away}" if home else leg.get("fixture_and_time_raw", "")
        rid = record.get((t["id"], game, leg.get("market_raw", ""), leg.get("selection", "")))
        tier = sels[rid]["tier"] if rid in sels else "unpriced"
        clv = float(cl[rid]["clv_pct"]) if rid in cl else None
        return rid, tier, clv

    by_shape: dict = {}
    by_fold_tier: dict = {}
    by_block: dict = {}
    by_day: dict = {}
    hedged: dict = {}
    for t in tks:
        placed = tickets.placed_utc(t["placed_raw"])
        settled = t["returned"] is not None
        rows = [by_shape.setdefault(shape(t), _row(shape(t)))]
        if placed:
            h = placed.astimezone(WAT).hour // BLOCK_HOURS * BLOCK_HOURS
            rows.append(by_block.setdefault(h, _row(f"{h:02d}-{h + BLOCK_HOURS - 1:02d} WAT")))
            day = by_day.setdefault(placed.astimezone(WAT).date(), {"tickets": [], "pnl": Decimal(0), "settled": 0})
            day["tickets"].append(t)
            if settled:
                day["pnl"] += t["returned"] - t["stake"]
                day["settled"] += 1
        for r in rows:
            r["tickets"] += 1
            if settled:
                r["settled"] += 1
                r["won"] += t["status"] == "WON"
                r["staked"] += t["stake"]
                r["returned"] += t["returned"]
            elif t["status"] == "OPEN":
                r["open"] += 1
        single_unit = tickets.single_stake(t)
        for leg, stake in zip(t["legs"], leg_stakes(t)):
            rid, tier, clv = leg_info(t, leg, placed)
            for r in rows:
                r["pairs"].append((stake["total"], clv))
                r["leg_stake"] += stake["total"]
                if tier in LEAK_TIERS:
                    r["leak"] += stake["total"]
            for k, s in stake["by_fold"].items():
                fr = by_fold_tier.setdefault((fold_label(k), tier), {"fold": fold_label(k), "tier": tier,
                                                                     "stake": Decimal(0), "pairs": []})
                fr["stake"] += s
                fr["pairs"].append((s, clv))
            key, home, away, _ = fixture_of(leg, placed)
            if key:
                mk = tickets.market_key(leg.get("market_raw"))
                hf = hedged.setdefault(key + (mk,), {"game": f"{home} v {away}", "market": leg.get("market_raw") or "",
                                                     "sides": {}, "tickets": set(), "stake": Decimal(0),
                                                     "singles_pnl": Decimal(0), "singles_settled": False})
                hf["sides"].setdefault(norm(leg.get("selection")), leg.get("selection") or "")
                hf["tickets"].add(t["id"])
                hf["stake"] += stake["total"]
                res = tickets.leg_result(leg)
                if single_unit is not None and settled and res:
                    odds = tickets.dec(leg.get("odds")) or Decimal(0)
                    back = single_unit * odds if res == "WON" else (single_unit if res == "VOID" else Decimal(0))
                    hf["singles_pnl"] += back - single_unit
                    hf["singles_settled"] = True
    hedges = [h for h in hedged.values() if len(h["sides"]) > 1 and len(h["tickets"]) > 1]
    hedges.sort(key=lambda h: -h["stake"])
    hedge_total = {"fixtures": len(hedges), "stake": sum((h["stake"] for h in hedges), Decimal(0)),
                   "singles_pnl": sum((h["singles_pnl"] for h in hedges if h["singles_settled"]), Decimal(0)),
                   "singles_settled": sum(1 for h in hedges if h["singles_settled"])}

    # linked singles (the bets ledger) by the tier staked, with CLV
    by_tier: dict = {}
    for b in df.read("bet"):
        sel = sels.get(b["selection_record_id"])
        tier = (sel or {}).get("tier") or "unknown"
        r = by_tier.setdefault(tier, _row(tier))
        r["tickets"] += 1
        stake, odds = Decimal(b["stake"]), float(b["bookmaker_odds"])
        r["leg_stake"] += stake
        r["pairs"].append((stake, float(cl[b["selection_record_id"]]["clv_pct"]) if b["selection_record_id"] in cl else None))
        res = st.get(b["selection_record_id"], {}).get("result")
        if res:
            r["settled"] += 1
            r["staked"] += stake
            r["returned"] += (stake * Decimal(str(odds)) if res == "WIN" else (stake if res == "VOID" else Decimal(0)))
            r["won"] += res == "WIN"

    # staking after a losing day against after a winning day (Bet9ja page days)
    after: dict = {}
    days = sorted(by_day)
    for i, d in enumerate(days):
        prev = next((p for p in reversed(days[:i]) if by_day[p]["settled"] and d - p <= timedelta(days=3)), None)
        label = ("no settled day just before" if prev is None else
                 "after a losing day" if by_day[prev]["pnl"] < 0 else "after a winning day")
        r = after.setdefault(label, {"key": label, "days": 0, "tickets": 0, "stake": Decimal(0), "pairs": [],
                                     "leak": Decimal(0), "leg_stake": Decimal(0)})
        r["days"] += 1
        for t in by_day[d]["tickets"]:
            r["tickets"] += 1
            r["stake"] += t["stake"]
            placed = tickets.placed_utc(t["placed_raw"])
            for leg, stake in zip(t["legs"], leg_stakes(t)):
                _, tier, clv = leg_info(t, leg, placed)
                r["pairs"].append((stake["total"], clv))
                r["leg_stake"] += stake["total"]
                if tier in LEAK_TIERS:
                    r["leak"] += stake["total"]
    for r in after.values():
        r["mean_stake"] = r["stake"] / r["tickets"] if r["tickets"] else Decimal(0)
        r["wclv"], r["clv_cover"] = _wclv(r["pairs"])
        r["leak_share"] = float(r["leak"] / r["leg_stake"]) if r["leg_stake"] else None
        del r["pairs"]
    for fr in by_fold_tier.values():
        fr["wclv"], fr["clv_cover"] = _wclv(fr["pairs"])
        del fr["pairs"]
    order = ["single", "singles only", "singles and doubles", "doubles only", "with trebles or longer", "accumulator"]
    return {"by_shape": [_finish(by_shape[k]) for k in order if k in by_shape],
            "by_fold_tier": sorted(by_fold_tier.values(), key=lambda r: (["singles", "doubles"].index(r["fold"])
                                                                       if r["fold"] in ("singles", "doubles") else 2,
                                                                       -float(r["stake"]))),
            "by_tier": sorted((_finish(r) for r in by_tier.values()), key=lambda r: -float(r["leg_stake"])),
            "by_block": [_finish(by_block[h]) for h in sorted(by_block)],
            "hedges": hedges[:15], "hedge_total": hedge_total,
            "after": [after[k] for k in ("after a losing day", "after a winning day", "no settled day just before") if k in after],
            "clv_note": "CLV: stake-weighted closing line value of the legs the app had priced and closed; cover is the "
                        "share of stake those legs carried."}
