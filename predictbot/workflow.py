"""The daily loop, joining the pure core (pcbf.py) to the data folder
(storage.py). app.py calls only these functions, so the interface can be
replaced without touching model logic or records."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import statistics
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import odds_sources
import pcbf
import results
import schemas
import tickets
import storage
from storage import DataFolder


RECENT = timedelta(days=2)   # the daily views read captures from the last two days only


_CANDIDATE_CACHE: dict = {}   # (path, size, mtime) -> (content hash, schema, candidates): a capture is parsed once


def _capture_candidates(path: Path) -> tuple[str, str, list] | None:
    """(content hash, schema, candidates) for one Bet9ja capture, from the
    cache when the file is unchanged. None when the file cannot be read."""
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_size, st.st_mtime_ns)
    if key not in _CANDIDATE_CACHE:
        raw = storage.read_bytes(path)
        if raw is None:
            return None
        digest = hashlib.sha256(raw).hexdigest()
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            _CANDIDATE_CACHE[key] = (digest, "?", None)
        else:
            cands = pcbf.candidates_from_capture(data, pcbf.payload_hash(raw), path.name) if isinstance(data, dict) else []
            schema = data.get("schema_version", "?") if isinstance(data, dict) else "?"
            _CANDIDATE_CACHE[key] = (digest, schema, cands)
            if isinstance(data, dict) and str(schema).startswith("bet9ja-allsports-sport-walk"):
                _WALK_HEALTH[key] = _walk_summary(data, path.name)
    return _CANDIDATE_CACHE[key]


_WALK_HEALTH: dict = {}   # (path, size, mtime) -> summary of one Bet9ja sport walk (operator, 6 Dec 2026)


def _walk_summary(data: dict, name: str) -> dict:
    """What a sport walk reached and where it fell short, from the file's
    own counters: the operator reads this on Pending instead of opening the
    file (a soccer walk is megabytes)."""
    reasons: dict = {}

    def count(label):
        reasons[label] = reasons.get(label, 0) + 1
    # A competition that failed appears in results[] (with its failure_reason)
    # and again in failures[] (stage CONTENT_VALIDATION or MISSING_COMPETITION):
    # count it once, from results[]. Failures of other stages (the sport or a
    # group did not open) are only in failures[].
    for f in data.get("failures") or []:
        if f.get("stage") in ("CONTENT_VALIDATION", "MISSING_COMPETITION"):
            continue
        r = f.get("reason") or f.get("stage") or "?"
        count("sport not on the Bet9ja page (nothing to walk)" if r == "SPORT_TOGGLE_NOT_FOUND" else r)
    for r in data.get("results") or []:
        reason = r.get("failure_reason")
        if reason == "COMPETITION_LOAD_TIMEOUT" and "fixture_rows_in_document" in r:
            # walker 0.6.4 records what the page held when the wait ran out
            if not r.get("route_changed"):
                count("COMPETITION_LOAD_TIMEOUT, page did not move off the previous route")
            elif not r["fixture_rows_in_document"]:
                count("COMPETITION_LOAD_TIMEOUT, page showed no rows (slow site)")
            elif r["fixture_rows_in_document"] <= (r.get("fixture_rows_in_stale_tables") or 0):
                count("COMPETITION_LOAD_TIMEOUT, only the previous competition's rows")
            else:
                count("COMPETITION_LOAD_TIMEOUT, rows present but not admitted")
        elif reason:
            count(reason)
        elif r.get("parse_result") == "unknown_empty":
            count("page empty, no empty-state marker")
    started, ended = pcbf.parse_time(data.get("capture_started_at_utc")), pcbf.parse_time(data.get("captured_at_utc"))
    return {"sport": data.get("sport") or "?", "captured_at_utc": data.get("captured_at_utc") or "", "file": name,
            "status": data.get("capture_status") or "?", "seen": data.get("competitions_seen") or 0,
            "attempted": data.get("competitions_attempted") or 0, "validated": data.get("competitions_validated") or 0,
            "groups": f"{data.get('groups_seen') or 0}/{data.get('groups_discovered') or 0}",
            "fixtures": data.get("fixtures_total") or 0, "priced": data.get("fixtures_with_priced_market") or 0,
            "minutes": round((ended - started).total_seconds() / 60) if started and ended else None,
            "reasons": sorted(reasons.items(), key=lambda kv: -kv[1])}


def walk_health(df: DataFolder, extra_folders=(), now: datetime | None = None, days: int = 2) -> list[dict]:
    """The latest Bet9ja walk per sport (and the one before it) over the last
    days, summarised. Reads nothing that load_candidates has not already
    parsed and cached."""
    now = now or datetime.now(timezone.utc)
    rows = []
    for path in df.paths("bet9ja-allsports-walk-*.json", extra_folders, now - timedelta(days=days)):
        if _capture_candidates(path) is None:
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        h = _WALK_HEALTH.get((str(path), st.st_size, st.st_mtime_ns))
        if h:
            rows.append(h)
    rows.sort(key=lambda h: h["captured_at_utc"], reverse=True)
    out, seen = [], {}
    for h in rows:
        n = seen.get(h["sport"], 0)
        if n < 2:
            out.append({**h, "latest": n == 0})
            seen[h["sport"]] = n + 1
    return sorted(out, key=lambda h: (h["sport"], not h["latest"]))


def load_candidates(df: DataFolder, now: datetime, extra_folders=(), since: datetime | None = None) -> dict:
    """Read recent captures, merge by event, screen each candidate."""
    lists, files, seen = [], [], set()
    since = since or now - RECENT
    for path in df.paths("bet9ja-*.json", extra_folders, since):
        got = _capture_candidates(path)
        if got is None:
            continue
        digest, schema, cands = got
        if digest in seen:                   # the same bytes under another name (Downloads and captures/)
            continue
        seen.add(digest)
        if cands is None:
            files.append((path.name, "?", "unreadable JSON"))
            continue
        files.append((path.name, schema, f"{len(cands)} fixtures" if cands else "no fixtures (bets or other)"))
        if cands:
            lists.append([dict(c) for c in cands])
    merged, dups = pcbf.merge_candidates(lists)
    accepted, rejected = [], []
    cutoff = pcbf.utc(since)
    for c in sorted(merged.values(), key=lambda c: (c["kickoff_utc"] or "9", c["sport"], c["competition"])):
        if c["captured_at_utc"] and c["captured_at_utc"] < cutoff:
            continue
        reason = pcbf.screen(c, now)
        (rejected if reason else accepted).append((c, reason))
    return {"files": files, "duplicates": dups, "accepted": [c for c, _ in accepted], "rejected": rejected}


DURABILITY_DAYS = 14


def price_durability(df: DataFolder, now: datetime, extra_folders=(), days: int = DURABILITY_DAYS) -> dict:
    """Operator, 31 Oct 2026: does a priced edge survive until the operator
    can stake it? For each PICK, PM_PAPER and edge-there WATCH selection of
    the last `days`, Bet9ja's price for the same selection in later walker
    captures before kickoff: at the next capture (about 4h on) and at the
    last one before kickoff, against the selection's min odds. Returns per
    group: n with a later capture, how many still at or above min odds at
    each point, the median hours to the next capture and the median price
    change by the last one."""
    since = now - timedelta(days=days)
    later = {}                                   # (event_id, market) -> [(captured_at_utc, [odds...])]
    seen = set()
    for path in df.paths("bet9ja-*.json", extra_folders, since):
        got = _capture_candidates(path)
        if not got or got[2] is None or got[0] in seen:
            continue
        seen.add(got[0])
        for c in got[2]:
            if c.get("captured_at_utc") and c.get("odds"):
                later.setdefault((c["event_id"], c["market"]), []).append((pcbf.utc(pcbf.parse_time(c["captured_at_utc"])), c["odds"]))
    cutoff = pcbf.utc(since)
    groups = {}
    for s in df.read("selection"):
        if s["tier"] not in schemas.PRICED_TIERS or (s.get("priced_at_utc") or "") < cutoff or not s.get("fair_odds"):
            continue
        if s["tier"] == "WATCH" and not pcbf.watch_reason(s).startswith("edge there"):
            continue
        parts = s["selection_id"].split(":")
        event_id, market, idx = ":".join(parts[:-2]), parts[-2], int(parts[-1])
        kick = s.get("kickoff_utc") or "9"
        caps = sorted(t for t in later.get((event_id, market), []) if s["priced_at_utc"] < t[0] < kick)
        g = groups.setdefault("WATCH, edge there" if s["tier"] == "WATCH" else s["tier"],
                              {"n": 0, "with_later": 0, "ok_next": 0, "ok_last": 0, "hours": [], "drift": []})
        g["n"] += 1
        if not caps:
            continue
        try:
            min_odds = float(s["fair_odds"]) * (1 + pcbf.PICK_EDGE)
            first, last = float(caps[0][1][idx]), float(caps[-1][1][idx])
        except (IndexError, TypeError, ValueError):
            continue
        g["with_later"] += 1
        g["ok_next"] += first >= min_odds
        g["ok_last"] += last >= min_odds
        g["hours"].append((pcbf.parse_time(caps[0][0]) - pcbf.parse_time(s["priced_at_utc"])).total_seconds() / 3600)
        g["drift"].append(last / float(s["bookmaker_odds"]) - 1)
    out = {}
    for k, g in sorted(groups.items()):
        out[k] = {"n": g["n"], "with_later": g["with_later"], "ok_next": g["ok_next"], "ok_last": g["ok_last"],
                  "median_hours": statistics.median(g["hours"]) if g["hours"] else None,
                  "median_drift": statistics.median(g["drift"]) if g["drift"] else None}
    return out


FIRST_SIGHT_SLACK = timedelta(minutes=30)   # a capture this close to the earliest one of the game is the same walk


def first_sight(df: DataFolder, now: datetime, extra_folders=(), days: int = DURABILITY_DAYS) -> dict:
    """Operator, 7 Nov 2026: for each priced selection of the last `days`,
    whether the Bet9ja capture it was priced from came from the first walk
    that listed the game (True) or a later one (False). From the walk files
    themselves, since later captures of an already priced game are not
    recorded. Selections whose game the files do not cover are left out."""
    since = now - timedelta(days=days)
    earliest = {}                                 # (event_id, market) -> earliest capture time on file
    seen = set()
    for path in df.paths("bet9ja-*.json", extra_folders, since):
        got = _capture_candidates(path)
        if not got or got[2] is None or got[0] in seen:
            continue
        seen.add(got[0])
        for c in got[2]:
            t = pcbf.parse_time(c.get("captured_at_utc"))
            if t:
                key = (c["event_id"], c["market"])
                if key not in earliest or t < earliest[key]:
                    earliest[key] = t
    captured = {c["capture_id"]: pcbf.parse_time(c.get("captured_at_utc")) for c in df.read("capture")}
    out = {}
    cutoff = pcbf.utc(since)
    for s in df.read("selection"):
        if s["tier"] not in schemas.PRICED_TIERS or (s.get("priced_at_utc") or "") < cutoff:
            continue
        parts = s["selection_id"].split(":")
        key = (":".join(parts[:-2]), parts[-2])
        t = captured.get(s["capture_id"])
        if key in earliest and t:
            out[s["selection_record_id"]] = t <= earliest[key] + FIRST_SIGHT_SLACK
    return out


PACK_SIZE = 40
RESEND_AFTER = timedelta(hours=24)


def recently_sent(df: DataFolder, now: datetime) -> set:
    """Events already sent for benchmarking in the last 24h, or already priced."""
    sent = {r["event_id"] for r in df.read_screening()
            if r["status"] == "sent for benchmark" and (pcbf.parse_time(r["screened_at_utc"]) or now) + RESEND_AFTER > now}
    priced = {s["selection_id"].rsplit(":", 2)[0] for s in df.read("selection") if s["tier"] in schemas.PRICED_TIERS}
    return sent | priced


def create_pack(df: DataFolder, now: datetime, sports: set | None = None, extra_folders=(),
                limit: int = PACK_SIZE) -> dict:
    """Next batch of up to `limit` candidates, earliest kickoff first, skipping
    events sent in the last 24h or already priced."""
    loaded = load_candidates(df, now, extra_folders)
    skip = recently_sent(df, now)
    pool = [c for c in loaded["accepted"] if (not sports or c["sport"] in sports) and c["event_id"] not in skip]
    chosen = pool[:limit]
    pack = pcbf.build_pack(chosen, now)
    df.save_pack(pack)
    known = {r["capture_id"] for r in df.read("capture")}
    new_caps = [r for e in pack["entries"].values() for r in e["captures"] if r["capture_id"] not in known]
    df.append("capture", new_caps)
    rows = []
    for c in chosen:
        rows.append(_screen_row(now, pack["pack_id"], c, "sent for benchmark", ""))
    for c, reason in loaded["rejected"]:
        if not sports or c["sport"] in sports:
            rows.append(_screen_row(now, pack["pack_id"], c, "not sent", reason))
    df.append_screening(rows)
    pack["remaining"] = len(pool) - len(chosen)
    return pack


def _screen_row(now, pack_id, c, status, reason):
    return {"screened_at_utc": pcbf.utc(now), "pack_id": pack_id, "event_id": c["event_id"], "sport": c["sport"],
            "competition": c["competition"], "event_name": f"{c['home']} v {c['away']}",
            "kickoff_utc": c["kickoff_utc"], "status": status, "reason": reason, "capture_file": c["capture_file"]}


def apply_reply(df: DataFolder, reply: str, now: datetime) -> dict:
    """Validate the chat's reply against the pack, recompute edges and append
    one selection record per outcome. Nothing is trusted from the chat except
    the benchmark inputs, which are stored so the result can be re-checked."""
    m = re.search(r"\b(R-\d{8}-\d{6})\b", reply)
    pack = df.load_pack("research", m.group(1) if m else None)
    if not pack:
        return {"error": "No research pack found. Create one first."}
    existing = df.read("selection")
    already = {s["selection_id"] for s in existing if s["tier"] in schemas.PRICED_TIERS}
    have_ids = {s["selection_record_id"] for s in existing}
    rules, pm_ok = confirmed_rules(df), pm_picks_allowed(df)
    answered, records, unknown, repeated = set(), [], [], []
    for code, fields, _raw in pcbf.reply_lines(reply):
        entry = pack["entries"].get(code)
        if not entry:
            unknown.append(code)
            continue
        if code in answered:
            continue
        answered.add(code)
        # A line already processed (on this laptop or the other) yields the same
        # record IDs: skip it rather than log it again as a duplicate.
        first_time = pcbf.price_benchmark(entry["captures"], fields, now, pack["pack_id"], set(), rules=rules,
                                          pm_picks_allowed=pm_ok)
        if all(r["selection_record_id"] in have_ids for r in first_time):
            repeated.append(code)
            continue
        recs = pcbf.price_benchmark(entry["captures"], fields, now, pack["pack_id"], already, rules=rules,
                                    pm_picks_allowed=pm_ok)
        recs = [r for r in recs if r["selection_record_id"] not in have_ids]
        have_ids |= {r["selection_record_id"] for r in recs}
        records.extend(recs)
        already |= {r["selection_id"] for r in recs if r["tier"] in schemas.PRICED_TIERS}
    df.append("selection", records)
    missing = [c for c in pack["entries"] if c not in answered]
    return {"pack_id": pack["pack_id"], "records": records, "unknown_codes": unknown, "unanswered": missing,
            "already_recorded": repeated}


def record_bet(df: DataFolder, selection_record_id: str, stake: str, odds: str, placed_at: str,
               ticket: str, currency: str = "NGN", note: str = "") -> dict:
    """An actual wager can only reference a selection already in the ledger."""
    sel = next((s for s in df.read("selection") if s["selection_record_id"] == selection_record_id), None)
    if sel is None:
        raise schemas_error("unknown selection_record_id: price and log the selection first")
    if sel["tier"] == "REJECTED":
        raise schemas_error("that selection was REJECTED; it cannot carry a bet")
    rec = {"bet_id": schemas.stable_id("bet", selection_record_id, placed_at, stake, odds, ticket),
           "selection_record_id": selection_record_id, "placed_at_utc": placed_at, "stake": stake,
           "bookmaker_odds": odds, "currency": currency, "ticket_reference": ticket, "note": note}
    if any(b["bet_id"] == rec["bet_id"] for b in df.read("bet")):
        raise schemas_error("this bet is already recorded")
    df.append("bet", [rec])
    return rec


def schemas_error(msg):
    from storage import InvalidRecord
    return InvalidRecord(msg)


def create_settle_pack(df: DataFolder, now: datetime) -> dict | None:
    settled = {s["selection_record_id"] for s in df.read("settlement")}
    pack = pcbf.build_settle_pack(df.read("selection"), settled, now)
    if pack:
        df.save_pack(pack)
    return pack


def apply_settlement(df: DataFolder, reply: str, now: datetime) -> dict:
    m = re.search(r"\b(S-\d{8}-\d{6})\b", reply)
    pack = df.load_pack("settle", m.group(1) if m else None)
    if not pack:
        return {"error": "No settlement pack found. Create one first."}
    sels = {s["selection_record_id"]: s for s in df.read("selection")}
    settled = {s["selection_record_id"] for s in df.read("settlement")}
    closed = {c["selection_record_id"] for c in df.read("closing")}
    new_st, new_cl, problems, skipped = [], [], [], []
    for code, fields, raw in pcbf.reply_lines(reply):
        entry = pack["entries"].get(code)
        if not entry:
            continue
        if not fields or fields[0].upper() == "NONE":
            skipped.append((code, fields[1] if len(fields) > 1 else ""))
            continue
        closing = None
        if len(fields) >= 5 and fields[1].upper() != "NONE":
            first = sels.get(entry["selection_record_ids"][0])
            n = 3 if first and first["market"] == pcbf.THREE_WAY else 2
            prices = pcbf.parse_prices(fields[4], n)
            ts = pcbf.parse_time(fields[3])
            if prices is None or ts is None:
                problems.append((code, "closing prices or time unreadable", raw))
            else:
                closing = {"source": fields[1].lower(), "url": fields[2], "time": pcbf.utc(ts), "odds": prices}
        for rid in entry["selection_record_ids"]:
            sel = sels.get(rid)
            if not sel or rid in settled:
                continue
            st, cl, err = pcbf.settlement_and_closing(sel, fields[0], closing, now,
                                                      "chat: " + (closing["source"] if closing else "result only"))
            if err and st is None:
                problems.append((code, err, raw))
                break
            if err:
                problems.append((code, err, raw))
            new_st.append(st)
            if cl and rid not in closed:
                new_cl.append(cl)
    df.append("settlement", new_st)
    df.append("closing", new_cl)
    return {"settled": len(new_st), "closing": len(new_cl), "problems": problems, "skipped": skipped}


def import_pcbf_ledger(df: DataFolder, csv_path, now: datetime) -> dict:
    """Bring rows from a PCBF Mini v1.3 ledger CSV in, once each."""
    have = {s["selection_record_id"] for s in df.read("selection")}
    known_caps = {c["capture_id"] for c in df.read("capture")}
    caps, sels = [], []
    with Path(csv_path).open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if not row.get("record_id"):
                continue
            cap, sel = pcbf.from_pcbf_row(row, now)
            if sel["selection_record_id"] in have:
                continue
            if cap["capture_id"] not in known_caps:
                caps.append(cap)
                known_caps.add(cap["capture_id"])
            sels.append(sel)
            have.add(sel["selection_record_id"])
    df.append("capture", caps)
    df.append("selection", sels)
    return {"imported": sels}


_QUOTE_CACHE: dict = {}   # (path, size, mtime) -> quotes parsed from that file
QUOTE_CACHE_DIR = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "PredictBot" / "quotes"
# Bump when a parser in odds_sources changes what it reads from a file, so a
# cached parse from the old code is not reused (2: betfair rows from the feed).
QUOTE_PARSER_VERSION = 3


def _parse_quotes(path: Path, raw: bytes) -> list[dict]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    if path.name.startswith("polymarket-feed-"):
        return odds_sources.quotes_from_feed(data, path.name)
    if path.name.startswith("the-odds-api-"):
        return odds_sources.quotes_from_odds_api(data, path.name)
    return odds_sources.quotes_from_walk(data, path.name)


_LIST_CACHE: dict = {}   # {"sig": file keys, "list": QuoteList} of the last quote list built


def _quotes_in(paths) -> list[dict]:
    """Quotes from walker captures and feed files. Walk files run to tens of
    MB, so each file is parsed once: kept in memory for this run, and on
    this laptop (QUOTE_CACHE_DIR, keyed by the file's content hash) for the
    next start, so the first page load does not re-read a week of walks. A
    file that changes on disk is parsed again. The same file in Downloads
    and in captures/ counts once."""
    quotes, seen, keys = [], set(), []
    for path in paths:
        try:
            st = path.stat()
        except OSError:
            continue
        keys.append((str(path), st.st_size, st.st_mtime_ns))
        if (path.name, st.st_size) in seen:
            continue
        seen.add((path.name, st.st_size))
        key = (str(path), st.st_size, st.st_mtime_ns)
        if key not in _QUOTE_CACHE:
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            digest = hashlib.sha256(raw).hexdigest()
            cached = QUOTE_CACHE_DIR / f"{digest}-v{QUOTE_PARSER_VERSION}.json"
            parsed = None
            try:
                parsed = json.loads(cached.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            if not isinstance(parsed, list):
                parsed = _parse_quotes(path, raw)
                try:
                    QUOTE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                    tmp = cached.with_suffix(".tmp")
                    tmp.write_text(json.dumps(parsed), encoding="utf-8")
                    os.replace(tmp, cached)
                except OSError:
                    pass                                 # no cache is only slower, never wrong
            _QUOTE_CACHE[key] = parsed
        quotes.extend(_QUOTE_CACHE[key])            # shared, never mutated after parsing
    # The same set of files gives the same list: keep the one with its match
    # index built, so the index is not rebuilt for every pricing and picture.
    sig = tuple(keys)
    if _LIST_CACHE.get("sig") != sig:
        _LIST_CACHE.update(sig=sig, list=odds_sources.QuoteList(quotes))
    return _LIST_CACHE["list"]


def benchmark_quotes(df: DataFolder, extra_folders=(), now: datetime | None = None) -> list[dict]:
    """Quotes from walker captures and saved Polymarket feed fetches."""
    since = (now - RECENT) if now else None
    return _quotes_in(df.paths("public-odds-walk-*.json", extra_folders, since)
                      + df.paths("polymarket-feed-*.json", (), since) + df.paths("the-odds-api-*.json", (), since))


def rules_text(quotes: list[dict]) -> dict:
    """(source, sport) -> the newest rules text a quote carries (Polymarket
    markets state their own resolution rules)."""
    out = {}
    for q in sorted(quotes, key=lambda q: q["captured_at_utc"]):
        if q.get("rules"):
            out[(q["source"], q["sport"])] = q["rules"]
    return out


def confirmed_rules(df: DataFolder) -> dict:
    """rule_key -> latest status recorded by the operator."""
    out = {}
    for r in sorted(df.read("rule"), key=lambda r: r["confirmed_at_utc"]):
        out[r["rule_key"]] = r["status"]
    return out


def match_decisions(df: DataFolder) -> dict:
    out = {}
    for r in sorted(df.read("match_review"), key=lambda r: r["decided_at_utc"]):
        out[(r["event_id"], r["quote_key"])] = r["decision"]
    return out


def latest_review(df: DataFolder) -> dict | None:
    rows = sorted(df.read("evidence_review"), key=lambda r: r["reviewed_at_utc"])
    return rows[-1] if rows else None


def pm_picks_allowed(df: DataFolder) -> bool:
    r = latest_review(df)
    return bool(r and r.get("polymarket_picks_allowed") == "yes")


def _event(sel_id: str) -> str:
    return sel_id.rsplit(":", 1)[0]


def day_status(df: DataFolder, now: datetime, extra_folders=(), quotes=None, loaded=None) -> dict:
    """Read-only picture of every captured fixture: screened out, priced,
    researched, waiting for a match review, or with no benchmark quote."""
    loaded = loaded or load_candidates(df, now, extra_folders)
    quotes = benchmark_quotes(df, extra_folders, now) if quotes is None else quotes
    decisions = match_decisions(df)
    sels = df.read("selection")
    priced = {_event(s["selection_id"]) for s in sels if s["tier"] in schemas.PRICED_TIERS}
    researched = {}
    for s in sels:
        if s["tier"] in ("RESEARCH", "REJECTED"):
            researched[_event(s["selection_id"])] = s["rejection_reason"]
    rows = []
    for c, reason in loaded["rejected"]:
        rows.append({"c": c, "state": "screened out", "reason": reason})
    for c in loaded["accepted"]:
        ev = f"{c['event_id']}:{c['market']}"
        if ev in priced:
            rows.append({"c": c, "state": "benchmarked", "reason": ""})
            continue
        if ev in researched:
            rows.append({"c": c, "state": "unresolved", "reason": researched[ev]})
            continue
        choice = odds_sources.choose_quote(c, quotes, decisions)
        if choice["status"] == "review":
            rows.append({"c": c, "state": "match review", "reason": choice["review"][0]["why"], "review": choice["review"]})
        elif choice["status"] == "matched":
            rows.append({"c": c, "state": "quote waiting", "reason": "matched quote not yet priced (reload Opportunities)"})
        else:
            rows.append({"c": c, "state": "no benchmark", "reason": "no benchmark quote captured"})
    return {"loaded": loaded, "rows": rows, "quotes": quotes}


def coverage(df: DataFolder, status: dict, now: datetime) -> list[dict]:
    """Per sport: fixtures captured, with usable prices, screened out by the
    rulebook (started, youth, excluded...), benchmarked, unresolved (no
    quote, review, no usable benchmark; with reasons) and on the shortlist."""
    sels = df.read("selection")
    rcs = latest_rechecks(df)                      # the shortlist count follows the live view (6 Dec 2026)
    shortlist = {}
    for s in sels:
        if s["tier"] in ("PICK", "PM_PAPER") and bettable(s, now):
            rc = rcs.get(s["selection_record_id"])
            if rc and rc.get("origin") == AUTO_RECHECK and rc["tier"] not in ("PICK", "PM_PAPER"):
                continue
            shortlist.setdefault(s["sport"], set()).add(_event(s["selection_id"]))
    out = {}
    today = day_start(now)
    for r in status["rows"]:
        k = pcbf.parse_time(r["c"].get("kickoff_utc"))
        if k is not None and k < today:
            continue   # an earlier day's game from an older capture: not part of today's picture
        sp = r["c"]["sport"]
        d = out.setdefault(sp, {"sport": sp, "captured": 0, "usable": 0, "screened_out": 0, "benchmarked": 0,
                                "unresolved": 0, "reasons": {}, "screen_reasons": {},
                                "shortlist": len(shortlist.get(sp, ()))})
        d["captured"] += 1
        if not r["c"].get("problem"):
            d["usable"] += 1
        if r["state"] == "benchmarked":
            d["benchmarked"] += 1
            continue
        key = r["reason"] if r["state"] in ("screened out", "unresolved") else r["state"]
        key = re.sub(r"\(found: .*\)", "", key).strip()
        key = re.sub(r"(thin|wide|shallow) market:.*", r"\1 market", key)   # group by kind, not by amount
        key = re.sub(r"market depth unknown:.*", "market depth unknown", key)
        key = re.sub(r"only \d+ bookmakers listed.*", "too few bookmakers", key)
        bucket = "screen_reasons" if r["state"] == "screened out" else "reasons"
        d["screened_out" if r["state"] == "screened out" else "unresolved"] += 1
        d[bucket][key] = d[bucket].get(key, 0) + 1
    return [out[k] for k in sorted(out)]


def parse_kick(s: dict):
    return pcbf.parse_time(s.get("kickoff_utc"))


def bettable(s: dict, now: datetime) -> bool:
    """Still at least 60 minutes before kickoff, judged at `now` (when the page
    is shown), not when the row was priced. Unknown kickoff stays listed."""
    k = parse_kick(s)
    return k is None or k - now >= pcbf.MIN_LEAD


def day_start(now: datetime) -> datetime:
    return now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def earlier_captures(status: dict, now: datetime) -> dict:
    """Fixtures loaded from captures taken before today (UTC): how many, how
    many of those games were played on an earlier day, and the oldest file."""
    cutoff = pcbf.utc(day_start(now))
    old = [r["c"] for r in status["rows"] if (r["c"].get("captured_at_utc") or cutoff) < cutoff]
    today = day_start(now)
    played = sum(1 for c in old if (pcbf.parse_time(c.get("kickoff_utc")) or today) < today)
    oldest = min(old, key=lambda c: c["captured_at_utc"]) if old else None
    return {"fixtures": len(old), "earlier_games": played,
            "oldest_utc": oldest["captured_at_utc"] if oldest else "",
            "oldest_file": (oldest.get("capture_file") or "") if oldest else ""}


def auto_benchmark(df: DataFolder, now: datetime, extra_folders=()) -> dict:
    """Price screened-in candidates against captured benchmark pages without
    a chat. Each matched quote goes through the same validation as a chat
    reply line. Fuzzy or ambiguous matches wait for review; in-play and
    closed quotes are skipped; thin, wide or shallow ones are logged as
    RESEARCH."""
    import time as _time
    t0 = _time.perf_counter()
    quotes = benchmark_quotes(df, extra_folders, now)
    loaded = load_candidates(df, now, extra_folders)
    decisions, rules, pm_ok = match_decisions(df), confirmed_rules(df), pm_picks_allowed(df)
    existing = df.read("selection")
    t1 = _time.perf_counter()
    already = {s["selection_id"] for s in existing if s["tier"] in schemas.PRICED_TIERS}
    have_ids = {s["selection_record_id"] for s in existing}
    known_caps = {r["capture_id"] for r in df.read("capture")}
    caps, records, skipped, review, to_recheck = [], [], [], [], []
    for c in loaded["accepted"]:
        choice = odds_sources.choose_quote(c, quotes, decisions)
        name = f"{c['home']} v {c['away']}"
        if choice["status"] == "review":
            review.append((c, choice["review"]))
            continue
        if choice["status"] != "matched":
            continue
        q, order = choice["match"]["quote"], choice["match"]["order"]
        recs = pcbf.capture_records(c)
        problem = odds_sources.quote_problem(q)
        priced_before = any(r["selection_id"] in already for r in recs)
        if problem and (problem.startswith("captured after") or problem == "market closed"):
            skipped.append((name, problem, q["url"]))
            if priced_before and problem == "market closed":
                to_recheck.append((c, q, order, problem, recs))  # a market that shut before kickoff demotes the row
            continue
        if priced_before:
            to_recheck.append((c, q, order, problem, recs))      # priced before: re-evaluated, never re-priced
            continue
        caps.extend(r for r in recs if r["capture_id"] not in known_caps)
        known_caps |= {r["capture_id"] for r in recs}
        fields = ["NONE", f"{q['source']} {problem}"] if problem else odds_sources.reply_fields(q, order)
        out = pcbf.price_benchmark(recs, fields, now, f"auto-{q['source']}", already, meta=odds_sources.quote_meta(q),
                                   rules=rules, pm_picks_allowed=pm_ok)
        out = [r for r in out if r["selection_record_id"] not in have_ids]   # same quote seen again: nothing new
        for r in out:
            r["origin"] = f"auto: {q['source']} capture"
        have_ids |= {r["selection_record_id"] for r in out}
        records.extend(out)
        already |= {r["selection_id"] for r in out if r["tier"] in schemas.PRICED_TIERS}
    t2 = _time.perf_counter()
    df.append("capture", caps)
    df.append("selection", records)
    rechecks = auto_rechecks(df, now, to_recheck, existing, rules, pm_ok)
    closes = snapshot_closes(df, now, quotes)
    t3 = _time.perf_counter()
    return {"quotes": len(quotes), "records": records, "skipped": skipped, "review": review, "closes": closes,
            "rechecks": rechecks,
            "timing": f"load {t1 - t0:.1f}s, match {t2 - t1:.1f}s, closes {t3 - t2:.1f}s"}


AUTO_RECHECK = "auto"                 # origin of a recheck the update wrote (a hand recheck has origin "")


def auto_rechecks(df: DataFolder, now: datetime, items, existing: list[dict], rules, pm_ok) -> list[dict]:
    """Operator, 5 Dec 2026: a game is priced once (its first capture is the
    paper record and never changes), but every later Bet9ja capture of an
    upcoming priced game is run through the full rulebook again against the
    freshest benchmark, and the result is appended to the rechecks ledger
    when it differs from the last one for that selection (a new Bet9ja
    price, a moved benchmark, a tier or caution change). Until today a WATCH
    could never become a PICK, because nothing re-evaluated it: the page
    showed each game's first-ever price."""
    if not items:
        return []
    latest_priced: dict = {}
    for s in existing:
        if s["tier"] in schemas.PRICED_TIERS and s["priced_at_utc"] >= latest_priced.get(s["selection_id"], {}).get("priced_at_utc", ""):
            latest_priced[s["selection_id"]] = s
    last = latest_rechecks(df)
    state = lambda r: (str(r.get("rechecked_odds") or r.get("bookmaker_odds")), str(r.get("benchmark_odds") or ""),
                       str(r.get("tier") or ""), str(r.get("caution_flags") or ""))
    out = []
    for c, q, order, problem, recs in items:
        kick = parse_kick({"kickoff_utc": c.get("kickoff_utc")})
        if not kick or kick <= now:
            continue
        fields = ["NONE", f"{q['source']} {problem}"] if problem else odds_sources.reply_fields(q, order)
        priced = pcbf.price_benchmark(recs, fields, now, f"auto-{q['source']}", set(), meta=odds_sources.quote_meta(q),
                                      rules=rules, pm_picks_allowed=pm_ok)
        taken = {cap["selection_id"]: cap.get("captured_at_utc") or "" for cap in recs}   # the Bet9ja capture time
        for r in priced:
            orig = latest_priced.get(r["selection_id"])
            if not orig:
                continue
            prev = last.get(orig["selection_record_id"]) or orig
            dead = bool(problem) and ("cancellation" in problem or problem == "market closed")
            if not r.get("edge_pct") or not r.get("fair_odds"):
                # The fresh quote is unusable. A market that shut before kickoff or
                # prices a cancellation demotes the row at once (operator, 6 Dec
                # 2026): the game may not be played. A thin or missing quote with
                # Bet9ja unchanged leaves nothing to judge; a Bet9ja move is judged
                # against the last fair price, where a tier is kept or lowered,
                # never raised.
                if not dead and str(r["bookmaker_odds"]) == str(prev.get("rechecked_odds") or prev.get("bookmaker_odds")):
                    continue
                try:
                    held = pcbf.recheck({**orig, "fair_odds": prev.get("fair_odds") or orig["fair_odds"],
                                         "fair_prob": "", "tier": prev.get("tier") or orig["tier"]},
                                        float(r["bookmaker_odds"]), now)
                except (TypeError, ValueError, ZeroDivisionError):
                    continue
                r = {**r, "fair_odds": held["fair_odds"], "edge_pct": held["edge_pct"],
                     "tier": "WATCH" if dead else held["tier"],
                     "min_odds": held["min_odds"], "benchmark_source": prev.get("benchmark_source") or orig["benchmark_source"],
                     "benchmark_timestamp_utc": prev.get("benchmark_timestamp_utc") or orig["benchmark_timestamp_utc"],
                     "benchmark_odds": prev.get("benchmark_odds") or orig.get("benchmark_odds") or "",
                     "caution_flags": (f"benchmark {problem}: the game may not be played, not a bet" if dead else
                                       f"benchmark unusable now ({r.get('rejection_reason') or 'no usable quote'}); "
                                       "edge at the last fair price"),
                     "price_basis": prev.get("price_basis") or orig.get("price_basis") or "",
                     "benchmark_url": prev.get("benchmark_url") or orig.get("benchmark_url") or "",
                     "rejection_reason": ""}
            if state(r) == state(prev):
                continue                                          # nothing moved since the last evaluation
            cautions = r.get("caution_flags") or ""
            rec = {"recheck_id": schemas.stable_id("rck", orig["selection_record_id"], r["capture_id"],
                                                   r.get("benchmark_timestamp_utc") or "", r["tier"], cautions),
                   "selection_record_id": orig["selection_record_id"], "rechecked_at_utc": pcbf.utc(now),
                   "initial_odds": orig["bookmaker_odds"], "rechecked_odds": r["bookmaker_odds"],
                   "fair_odds": r.get("fair_odds") or orig["fair_odds"], "edge_pct": r.get("edge_pct") or "",
                   "tier": r["tier"], "min_odds": r.get("min_odds") or "",
                   "note": f"auto: Bet9ja capture {r.get('captured_at_utc') or ''} against {r.get('benchmark_source') or 'no benchmark'}"
                           + (f" quote {r.get('benchmark_timestamp_utc')}" if r.get("benchmark_timestamp_utc") else "")
                           + (f"; {cautions}" if cautions else "; no cautions")
                           + (f"; {r.get('rejection_reason')}" if r.get("rejection_reason") else ""),
                   "benchmark_source": r.get("benchmark_source") or "", "benchmark_timestamp_utc": r.get("benchmark_timestamp_utc") or "",
                   "benchmark_odds": r.get("benchmark_odds") or "", "caution_flags": cautions, "capture_id": r["capture_id"],
                   "rejection_reason": r.get("rejection_reason") or "", "origin": AUTO_RECHECK,
                   "price_basis": r.get("price_basis") or "", "benchmark_url": r.get("benchmark_url") or "",
                   "bet9ja_captured_utc": taken.get(r["selection_id"], "")}
            out.append(rec)
            last[orig["selection_record_id"]] = rec
    df.append("recheck", out)
    return out


def live_view(sel: dict, rc: dict | None) -> dict:
    """The selection as the latest automatic recheck sees it: the current
    Bet9ja price, benchmark, edge, tier and cautions. The stored row is
    untouched; this is for the Opportunities page and the stake sheet."""
    if not rc or rc.get("origin") != AUTO_RECHECK:
        return sel
    # 6 Dec 2026: every benchmark field moves together (source, quote time,
    # basis, url); the first page mixed a Polymarket recheck with the
    # original Odds API basis text and the original's capture time.
    ts = rc.get("benchmark_timestamp_utc") or sel["benchmark_timestamp_utc"]
    return {**sel, "bookmaker_odds": rc["rechecked_odds"], "fair_odds": rc.get("fair_odds") or sel["fair_odds"],
            "edge_pct": rc.get("edge_pct") or sel["edge_pct"], "min_odds": rc.get("min_odds") or sel.get("min_odds"),
            "caution_flags": rc.get("caution_flags") or "", "live_tier": rc["tier"], "live_at": rc["rechecked_at_utc"],
            "benchmark_source": rc.get("benchmark_source") or sel["benchmark_source"],
            "benchmark_timestamp_utc": ts, "benchmark_captured_utc": ts,
            "benchmark_odds": rc.get("benchmark_odds") or sel.get("benchmark_odds"),
            "price_basis": rc.get("price_basis") or ("" if rc.get("benchmark_source") else sel.get("price_basis", "")),
            "benchmark_url": rc.get("benchmark_url") or (sel.get("benchmark_url", "") if not rc.get("benchmark_source")
                                                         or rc["benchmark_source"] == sel["benchmark_source"] else ""),
            "bet9ja_captured_utc": rc.get("bet9ja_captured_utc") or ""}


def first_promotions(rechecks: list[dict]) -> dict:
    """For each selection not priced PICK at first, its first automatic
    recheck that came out PICK (counted once in Performance, however many
    later rechecks agreed)."""
    out: dict = {}
    for r in sorted(rechecks, key=lambda r: r["rechecked_at_utc"]):
        if r.get("origin") == AUTO_RECHECK and r["tier"] == "PICK" and r["selection_record_id"] not in out:
            out[r["selection_record_id"]] = r
    return out


def near_misses(status: dict, quotes, now: datetime, limit: int = 150) -> list[dict]:
    """Operator, 5 Dec 2026: for each fixture without a benchmark, a quote
    from any source within a day of its kickoff that shares one side's name
    with it, so a team-name mismatch can be told from a game no sharp
    market lists."""
    rows = []
    ql = quotes if isinstance(quotes, odds_sources.QuoteList) else odds_sources.QuoteList(quotes)
    for r in status["rows"]:
        if r["state"] not in ("no benchmark", "unresolved"):
            continue
        c = r["c"]
        n = len(c.get("outcomes") or [])
        kick = parse_kick({"kickoff_utc": c.get("kickoff_utc")})
        if n not in (2, 3) or not kick or kick <= now:
            continue
        best = None
        for group in ql.near(c["sport"], n, kick):
            q = group[0][1]
            a, b = q["outcomes"][0], q["outcomes"][-1]
            hits = [(side, name) for side in (c["home"], c["away"]) for name in (a, b) if odds_sources.side_match(side, name)]
            if hits and (best is None or q["captured_at_utc"] > best["captured_at_utc"]):
                best = {**q, "hit": hits[0]}
        if best:
            rows.append({"game": f"{c['home']} v {c['away']}", "sport": c["sport"], "kickoff_utc": c["kickoff_utc"],
                         "source": best["source"], "quote": " v ".join(x for x in (best["outcomes"][0], best["outcomes"][-1])),
                         "quote_start": best.get("start_utc") or "", "shared": best["hit"][0], "url": best["url"]})
            if len(rows) >= limit:
                break
    return rows


FINISHED_PAGE = "closing odds on the finished page:"


def snapshot_closes(df: DataFolder, now: datetime, quotes: list[dict]) -> list[dict]:
    """For priced selections whose game has started, store the last quote
    from the same source page captured before kickoff, labelled as the
    closing price or as a pre-kickoff snapshot."""
    stored = {}
    for c in df.read("closing"):
        stored[c["selection_record_id"]] = c                    # the last row for a selection is the one in force
    # Closes read off finished pages before 18 Oct 2026 were on the wrong
    # side (the page title names the teams away first). Those are read again
    # and, where the prices differ, a correction row is appended; the
    # original rows stay (records are append-only).
    recheck = {k for k, c in stored.items() if (c.get("origin") or "").startswith(FINISHED_PAGE)}
    # A close at Polymarket's seeded even price (6 Nov 2026) is no close:
    # those selections are closed again from a real quote when one exists.
    reseed = {k for k, c in stored.items() if pcbf.seeded_close(c) or pcbf.cancelled_close(c)}
    have = set(stored) - recheck - reseed
    by_url = {}
    for q in quotes:
        by_url.setdefault(q["url"], []).append(q)
    new, reversed_closes, corrected = [], 0, 0
    oldest = pcbf.utc(now - RESULT_LOOKBACK)[:10]      # a game older than this has no quote on file to close from
    for s in df.read("selection"):
        if s["tier"] not in schemas.PRICED_TIERS or s["selection_record_id"] in have:
            continue
        if (s.get("kickoff_utc") or "")[:10] < oldest and s["selection_record_id"] not in recheck:
            continue                                            # a correction may reach further back: its page is on file
        kick, bench_t = parse_kick(s), pcbf.parse_time(s["benchmark_timestamp_utc"])
        if not kick or kick > now or s["benchmark_url"] not in by_url:
            continue
        src = pcbf.canonical_source(s["benchmark_source"])
        same = [q for q in by_url[s["benchmark_url"]]
                if pcbf.canonical_source(q["source"]) == src            # an OddsPortal page also carries a Pinnacle row
                and all(0 < p < 1 for p in q["probs"])
                and not odds_sources.is_placeholder(q)                 # a seeded even split is no close
                and not odds_sources.priced_for_cancellation(q)]       # nor a draw priced as a cancellation
        # The closing odds read off the finished page (results walk) are the
        # true close; otherwise the last quote captured before kickoff.
        closing = [q for q in same if q.get("closing")]
        if s["selection_record_id"] in recheck and not closing:
            continue
        later = [q for q in same if not q.get("closing") and not q.get("closed")
                 and (pcbf.parse_time(q["captured_at_utc"]) or kick) < kick
                 and (not bench_t or pcbf.parse_time(q["captured_at_utc"]) > bench_t)]
        if closing:
            q = max(closing, key=lambda q: q["captured_at_utc"])
            quote_time = kick - timedelta(minutes=1)
        elif later:
            q = max(later, key=lambda q: q["captured_at_utc"])
            quote_time = pcbf.parse_time(q["captured_at_utc"])
        else:
            continue
        home, _, away = s["event_name"].partition(" v ")
        cand = {"event_id": s["selection_id"], "sport": s["sport"], "kickoff_utc": s["kickoff_utc"],
                "home": home, "away": away, "outcomes": [""] * (3 if s["market"] == pcbf.THREE_WAY else 2)}
        m = odds_sources.find_matches(cand, [q])
        if not m:
            continue
        prices = [1 / q["probs"][i] for i in m[0]["order"]]
        if q.get("closing") and _looks_reversed(prices, s.get("benchmark_odds")):
            # Seen 2026-10-18: closing odds read off finished OddsPortal pages
            # came out as the other side's price (Bet9ja 19.00 against a 1.16
            # "close"). Until the page layout is understood, a close whose
            # favourite is the opposite side from the pricing-time benchmark is
            # not stored; the selection stays open for a corrected read.
            reversed_closes += 1
            continue
        rec, err = pcbf.closing_record(s, q["source"], q["url"], quote_time, prices,
                                       (f"{FINISHED_PAGE} {q.get('file') or ''}" if q.get("closing")
                                        else f"auto: {q['source']} capture {q.get('file') or ''}").strip())
        if rec and s["selection_record_id"] in recheck:
            old_rec = stored[s["selection_record_id"]]
            if rec["closing_odds"] == old_rec["closing_odds"]:
                continue                                        # the same read as before: nothing to correct
            rec["origin"] = f"correction of a reversed close ({old_rec['closing_odds']}): {rec['origin']}"
            corrected += 1
        elif rec and s["selection_record_id"] in reseed:
            old_rec = stored[s["selection_record_id"]]
            if pcbf.seeded_close(rec) or pcbf.cancelled_close(rec):
                continue                                        # still only the seeded or cancellation price on file
            what = "cancellation-priced" if pcbf.cancelled_close(old_rec) else "seeded-market"
            rec["origin"] = f"correction of a {what} close ({old_rec['closing_odds']}): {rec['origin']}"
            corrected += 1
        if rec:
            new.append(rec)
            have.add(s["selection_record_id"])
    df.append("closing", new)
    if corrected:
        print(f"closing: {corrected} closes corrected (reversed finished-page reads, seeded or cancellation-priced Polymarket prices; a correction row appended for each)")
    if reversed_closes:
        print(f"closing: {reversed_closes} finished-page closes disagree with the pricing-time benchmark (favourite on the other side); not stored")
    return new


def _looks_reversed(prices: list, benchmark_odds: str | None) -> bool:
    """True when the closing prices, in Bet9ja order, sit far from the
    pricing-time benchmark but close to it read backwards: the favourite has
    swapped sides, which a real market move never does by this margin."""
    if not benchmark_odds:
        return False
    try:
        bench = [float(x) for x in str(benchmark_odds).split("/")]
    except ValueError:
        return False
    if len(bench) != len(prices) or any(b <= 1 for b in bench) or any(p <= 1 for p in prices):
        return False
    norm = lambda odds: [(1 / o) / sum(1 / x for x in odds) for o in odds]
    p, b = norm(prices), norm(bench)
    direct = sum(abs(x - y) for x, y in zip(p, b))
    back = sum(abs(x - y) for x, y in zip(p[::-1], b))
    return direct > 0.5 and back < direct / 2


def recheck_selection(df: DataFolder, selection_record_id: str, odds: str, now: datetime, note: str = "") -> dict:
    sel = next((s for s in df.read("selection") if s["selection_record_id"] == selection_record_id), None)
    if sel is None or sel["tier"] not in schemas.PRICED_TIERS:
        raise schemas_error("only a priced selection (PICK, PM_PAPER or WATCH) can be rechecked")
    price = pcbf.valid_decimal(odds)
    if price is None:
        raise schemas_error("enter the Bet9ja price as decimal odds, e.g. 2.15")
    rec = pcbf.recheck(sel, price, now, note)
    if not any(r["recheck_id"] == rec["recheck_id"] for r in df.read("recheck")):   # a resubmitted form
        df.append("recheck", [rec])
    return rec


def latest_rechecks(df: DataFolder) -> dict:
    out = {}
    for r in sorted(df.read("recheck"), key=lambda r: r["rechecked_at_utc"]):
        out[r["selection_record_id"]] = r
    return out


def record_match_review(df: DataFolder, event_id: str, quote_key: str, decision: str, now: datetime,
                        event_name: str = "", quote_event: str = "", source: str = "") -> None:
    df.append("match_review", [{"event_id": event_id, "quote_key": quote_key, "decision": decision,
                                "decided_at_utc": pcbf.utc(now), "event_name": event_name,
                                "quote_event": quote_event, "source": source}])


def record_rule(df: DataFolder, key: str, status: str, now: datetime, note: str = "") -> None:
    df.append("rule", [{"rule_key": key, "status": status, "confirmed_at_utc": pcbf.utc(now), "note": note}])


def unconfirmed_rules(df: DataFolder) -> dict:
    """rule_key -> number of selections held at WATCH by it."""
    out = {}
    rules = confirmed_rules(df)
    for s in df.read("selection"):
        if s.get("settlement_check") == "unconfirmed" and s.get("benchmark_source"):
            k = pcbf.rule_key(s["benchmark_source"], s["sport"], s["market"])
            if k not in rules:
                out[k] = out.get(k, 0) + 1
    return out


def record_evidence_review(df: DataFolder, decision: str, summary: str, now: datetime, pm_allowed: bool,
                           reviewer: str = "") -> dict:
    if len(summary.strip()) < 40:
        raise schemas_error("write the review: at least a few sentences on coverage, forecast quality, "
                            "selection results and effort")
    perf = pcbf.performance(df.read("selection"), df.read("settlement"), df.read("closing"), df.read("bet"))
    prob = pcbf.probability_metrics(df.read("selection"), df.read("settlement"))
    snap = {"settled_picks": perf["gate"]["settled_picks"], "pick_mean_clv": perf["by_tier"]["PICK"]["mean_clv"],
            "pick_notional_roi": perf["pick_notional_roi"], "brier": prob["benchmark"]["brier"],
            "events_scored": prob["benchmark"]["events"]}
    rec = {"review_id": schemas.stable_id("rev", pcbf.utc(now), decision, summary), "reviewed_at_utc": pcbf.utc(now),
           "decision": decision, "summary": summary.strip(), "polymarket_picks_allowed": "yes" if pm_allowed else "no",
           "metrics_snapshot": json.dumps(snap), "reviewer": reviewer}
    if not any(r["review_id"] == rec["review_id"] for r in df.read("evidence_review")):
        df.append("evidence_review", [rec])
    return rec


WALKER_SPORT = {"soccer": "football", "ice_hockey": "hockey", "table_tennis": "table-tennis",
                "american_football": "american-football"}


def walker_targets(df: DataFolder, now: datetime, status: dict | None = None, prepared: dict | None = None,
                   results: list | None = None) -> dict:
    """Read-only list for the odds walker: today's eligible Bet9ja fixtures
    that still have no benchmark, so it visits only games Bet9ja offers.
    Sports use the odds sites' URL names (soccer -> football)."""
    status = status or day_status(df, now)
    fixtures = [{"sport": WALKER_SPORT.get(r["c"]["sport"], r["c"]["sport"].replace("_", "-")),
                 "home": r["c"]["home"], "away": r["c"]["away"], "kickoff_utc": r["c"]["kickoff_utc"],
                 "competition": r["c"]["competition"]}
                for r in status["rows"] if r["state"] in ("no benchmark", "match review", "unresolved")]
    return {"schema_version": "predictbot-walker-targets.v1", "generated_at_utc": pcbf.utc(now),
            "fixtures": fixtures, "results": results if results is not None else result_targets(df, now, prepared)}


# ------------------------------------------------------ Bet9ja ticket sync

TICKET_SCHEMAS = ("bet9ja-ticket-capture", "bet9ja-settled-bets")
MAX_LEAD = timedelta(days=7)        # a bet is linked to a game kicking off within a week of placing it
PRICE_SLACK = timedelta(minutes=2)  # ticket times are whole minutes


_TICKET_CACHE: dict = {}   # content hash -> parsed ticket capture (or None): the files never change, only arrive


def ticket_captures(df: DataFolder, extra_folders=()) -> list:
    out = []
    for path, raw in df.ticket_files(extra_folders):
        key = hashlib.sha256(raw).hexdigest()
        if key not in _TICKET_CACHE:
            try:
                d = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                d = None
            _TICKET_CACHE[key] = d if isinstance(d, dict) and str(d.get("schema_version", "")).startswith(TICKET_SCHEMAS) else None
        if _TICKET_CACHE[key] is not None:
            out.append((path, _TICKET_CACHE[key]))
    return out


def _result_pos(res: str, idx: int, n: int, score) -> tuple[str | None, str | None]:
    """Leg outcome -> result position for settlement_and_closing, or a reason."""
    outcomes = ["1", "X", "2"] if n == 3 else ["1", "2"]
    if res == "VOID":
        return "VOID", None
    if res == "WON":
        return outcomes[idx], None
    if n == 2:
        return outcomes[1 - idx], None
    if not score:
        return None, "lost 1X2 leg without a score"
    pos = "1" if score[0] > score[1] else ("X" if score[0] == score[1] else "2")
    if pos == outcomes[idx]:
        return None, f"lost leg but score {score[0]}:{score[1]} says it won"
    return pos, None


def _bet_rank(s: dict, placed, now):
    """Prefer a priced row; then the latest priced before the bet, else the earliest after."""
    p = pcbf.parse_time(s["priced_at_utc"]) or now
    before = placed is None or p <= placed
    return (s["tier"] not in schemas.PRICED_TIERS, not before, -p.timestamp() if before else p.timestamp())


def sync_tickets(df: DataFolder, now: datetime, extra_folders=(), captures=None, write: bool = True) -> dict:
    """Link legs of captured Bet9ja tickets to logged selections and settle
    from settled legs, so nothing is entered by hand. A leg counts as a bet
    only when it is staked as a single (the rulebook is singles only); legs
    that are only in accumulators are reported, not recorded. Idempotent.
    write=False reports what would be linked without recording it."""
    tks = tickets.all_tickets(ticket_captures(df, extra_folders) if captures is None else captures)
    sels = [s for s in df.read("selection") if s["tier"] != "REJECTED"]
    by_names: dict = {}
    for s in sels:
        home, _, away = (s.get("event_name") or "").partition(" v ")
        by_names.setdefault((tickets.norm_name(home), tickets.norm_name(away)), []).append(s)
    bets = df.read("bet")
    linked = {(b["ticket_reference"], b["selection_record_id"]) for b in bets}
    settled = {s["selection_record_id"] for s in df.read("settlement")}
    new_bets, new_st, legs, problems = [], [], [], []
    for t in tks:
        placed = tickets.placed_utc(t["placed_raw"])
        single = tickets.single_stake(t)
        for leg in t["legs"]:
            home, away, kick = tickets.split_fixture(leg.get("fixture_and_time_raw"), placed)
            row = {"ticket": t["id"], "placed": pcbf.utc(placed), "game": f"{home} v {away}" if home else
                   leg.get("fixture_and_time_raw", ""), "market": leg.get("market_raw", ""),
                   "selection": leg.get("selection", ""), "odds": str(leg.get("odds") or ""),
                   "result": tickets.leg_result(leg) or "", "record": "", "status": ""}
            legs.append(row)
            key = tickets.market_key(leg.get("market_raw"))
            named = by_names.get((tickets.norm_name(home), tickets.norm_name(away)), [])
            pool = [s for s in named if pcbf.market_for(s["sport"], key, pcbf.MARKETS[s["market"]]["outcomes"])
                    == s["market"]]
            kicks = {}
            for s in pool:
                k = parse_kick(s)
                ok = k and (not placed or placed <= k <= placed + MAX_LEAD) and (not kick or abs(k - kick) <= timedelta(hours=3))
                if ok:
                    kicks.setdefault(_event(s["selection_id"]), (k, []))[1].append(s)
            if not kicks:
                row["status"] = ("other market" if (named and not pool) or key not in pcbf.MAIN_KEYS
                                 else "game not logged")
                continue
            ev, (k, group) = min(kicks.items(), key=lambda kv: kv[1][0])
            n = pcbf.MARKETS[group[0]["market"]]["outcomes"]
            idx = tickets.side_index(leg.get("selection"), home, away, n)
            if idx is None:
                row["status"] = "selection not understood"
                continue
            same = [s for s in group if str(s.get("selection_index")) == str(idx)]
            sel = min(same, key=lambda s: _bet_rank(s, placed, now)) if same else None
            if sel is None:
                row["status"] = "side not logged"
            elif placed and (pcbf.parse_time(sel["priced_at_utc"]) or now) > placed + PRICE_SLACK:
                row["status"] = "bet placed before the app priced it"
            else:
                row["record"] = sel["selection_record_id"]
                ids = {s["selection_record_id"] for s in same}
                if any((t["id"], i) in linked for i in ids):
                    row["status"] = "linked"
                elif single is None:
                    row["status"] = "accumulator only"
                else:
                    try:
                        odds = float(leg.get("odds"))
                    except (TypeError, ValueError):
                        odds = 0
                    if odds <= 1 or not placed or single <= 0:
                        row["status"] = "odds, stake or time unreadable"
                    else:
                        rec = {"bet_id": schemas.stable_id("bet", "ticket", t["id"], sel["selection_record_id"]),
                               "selection_record_id": sel["selection_record_id"], "placed_at_utc": pcbf.utc(placed),
                               "stake": f"{single:.2f}", "bookmaker_odds": f"{odds:g}", "currency": "NGN",
                               "ticket_reference": t["id"],
                               "note": "auto from Bet9ja ticket capture" + (" (singles in a system ticket)"
                                                                           if t["buckets"] else "")}
                        new_bets.append(rec)
                        linked.add((t["id"], sel["selection_record_id"]))
                        row["status"] = "linked (new)"
            res = tickets.leg_result(leg)
            if res:
                pos, why = _result_pos(res, idx, n, tickets.leg_score(leg))
                if pos is None:
                    problems.append((t["id"], row["game"], why))
                    continue
                for s in group:
                    rid = s["selection_record_id"]
                    if rid in settled:
                        continue
                    st, _cl, err = pcbf.settlement_and_closing(s, pos, None, now, f"bet9ja ticket {t['id']}")
                    if st is None:
                        problems.append((t["id"], row["game"], err))
                        break
                    new_st.append(st)
                    settled.add(rid)
    if write:
        df.append("bet", new_bets)
        df.append("settlement", new_st)
    count = {}
    for r in legs:
        count[r["status"]] = count.get(r["status"], 0) + 1
    return {"tickets": tks, "legs": legs, "bets": len(new_bets), "settled": len(new_st), "counts": count,
            "problems": problems}


# --------------------------------------------- results from benchmark sources

RESULT_AFTER = timedelta(hours=3)   # look for a result this long after kickoff
RESULT_LOOKBACK = timedelta(days=7)
KICKOFF_SHIFT = timedelta(hours=12)  # a result page dated further from the logged kickoff is another match


def due_results(df: DataFolder, now: datetime) -> dict:
    """Unsettled logged games (PICK, PM_PAPER, WATCH, RESEARCH) that kicked
    off between RESULT_LOOKBACK and RESULT_AFTER ago, by event."""
    settled = {s["selection_record_id"] for s in df.read("settlement")}
    groups: dict = {}
    for s in df.read("selection"):
        if s["tier"] == "REJECTED" or s["selection_record_id"] in settled or s.get("market") not in pcbf.MARKETS:
            continue
        k = parse_kick(s)
        if not k or not (now - RESULT_LOOKBACK <= k <= now - RESULT_AFTER):
            continue
        g = groups.setdefault(_event(s["selection_id"]), {"sels": [], "kick": k, "sport": s["sport"],
                                                           "market": s["market"], "event_name": s["event_name"]})
        g["sels"].append(s)
    return groups


def _result_quotes(df: DataFolder, extra_folders, now: datetime) -> list[dict]:
    since = now - RESULT_LOOKBACK - timedelta(days=1)
    return _quotes_in(df.paths("public-odds-walk-*.json", extra_folders, since)
                      + df.paths("polymarket-feed-*.json", (), since) + df.paths("the-odds-api-*.json", (), since))


def result_matches(df: DataFolder, now: datetime, extra_folders=(), groups=None, quotes=None) -> dict:
    """For each due game, the Polymarket and OddsPortal events it matches
    exactly (or as accepted on Pending), with the order mapping Bet9ja's
    positions to the source's. Ambiguous matches are left out."""
    groups = due_results(df, now) if groups is None else groups
    if not groups:
        return {}
    quotes = _result_quotes(df, extra_folders, now) if quotes is None else quotes
    decisions = match_decisions(df)
    out = {}
    for ev, g in groups.items():
        home, _, away = g["event_name"].partition(" v ")
        n = pcbf.MARKETS[g["market"]]["outcomes"]
        cand = {"event_id": ev.rsplit(":", 1)[0], "home": home, "away": away, "sport": g["sport"],
                "kickoff_utc": pcbf.utc(g["kick"]), "outcomes": [None] * n}
        found = {}
        for m in odds_sources.find_matches(cand, quotes):
            q = m["quote"]
            d = (decisions.get((cand["event_id"], odds_sources.quote_key(q)))
                 or decisions.get((cand["event_id"], odds_sources.event_key(q))))
            if d == "reject" or (m["quality"] != "exact" and d != "accept"):
                continue
            if q["source"] in ("polymarket", "oddsportal"):
                # The latest quote taken before kickoff stands for the event: its
                # prices say whether the market expected the game to be played.
                slot = found.setdefault(q["source"], {})
                prev = slot.get(odds_sources.event_key(q))
                t = q.get("captured_at_utc") or ""
                if prev is None or (t < pcbf.utc(g["kick"]) and t > (prev[0].get("captured_at_utc") or "")):
                    slot[odds_sources.event_key(q)] = (q, m["order"])
        out[ev] = {src: next(iter(v.values())) for src, v in found.items() if len(v) == 1}
    return out


_RESULTS_CACHE: dict = {}   # (path, size, mtime) -> result captures of one results-walk file, without the page HTML


def _walk_results(df: DataFolder, extra_folders, now: datetime) -> dict:
    """Final-result captures from the walker's results mode, by match URL
    (without the #hash); the newest capture of a page wins. A file is parsed
    once (it carries a page of HTML per result since odds walker 0.6.4)."""
    out = {}
    for path in df.paths("public-odds-walk-*-results-*.json", extra_folders, now - RESULT_LOOKBACK):
        try:
            st = path.stat()
        except OSError:
            continue
        key = (str(path), st.st_size, st.st_mtime_ns)
        if key not in _RESULTS_CACHE:
            caps = []
            raw = storage.read_bytes(path)
            try:
                data = json.loads(raw.decode("utf-8")) if raw is not None else None
            except (UnicodeDecodeError, ValueError):
                data = None
            if isinstance(data, dict):
                offset = data.get("browser_utc_offset_minutes")
                for cap in data.get("captures") or []:
                    if cap.get("role") == "result" and cap.get("source_url"):
                        caps.append({**{k: v for k, v in cap.items() if k != "html"}, "file": path.name, "utc_offset": offset})
            _RESULTS_CACHE[key] = caps
        for cap in _RESULTS_CACHE[key]:
            k = cap["source_url"].split("#")[0]
            if k not in out or cap.get("captured_at_utc", "") >= out[k]["captured_at_utc"]:
                out[k] = cap
    return out


def _page_kickoff(raw: str, offset):
    m = re.search(r"(\d{1,2}) ([A-Za-z]{3}) (\d{4}),\s*(\d{1,2}):(\d{2})", raw or "")
    if not m or offset is None or m.group(2).lower() not in odds_sources.MONTHS:
        return None
    local = datetime(int(m.group(3)), odds_sources.MONTHS[m.group(2).lower()], int(m.group(1)),
                     int(m.group(4)), int(m.group(5)))
    return (local - timedelta(minutes=offset)).replace(tzinfo=timezone.utc)


def prepare_results(df: DataFolder, now: datetime, extra_folders=(), opener=None) -> dict | None:
    """The network half of settle_from_results: which logged games are due,
    which source pages they match, and Polymarket's resolutions fetched for
    them. Done before the update lock so pricing never waits on it."""
    import feeds
    groups = due_results(df, now)
    if not groups:
        return None
    matches = result_matches(df, now, extra_folders, groups)
    rules = confirmed_rules(df)
    slug = lambda q: q["url"].rstrip("/").rsplit("/", 1)[-1]
    fetched = feeds.fetch_polymarket_results(df, now, [slug(m["polymarket"][0]) for ev, m in matches.items()
                                                       if "polymarket" in m and not _pm_rule(groups[ev], rules)], opener=opener)
    return {"groups": groups, "matches": matches, "rules": rules, "fetched": fetched}


def _pm_rule(g: dict, rules: dict) -> str | None:
    check, _ = pcbf.settlement_check("polymarket", g["sport"], g["market"], rules)
    variable = bool(pcbf.VARIABLE_RULES.get(g["market"], {}).get(g["sport"]))
    if check == "differs" or (variable and check != "ok"):
        return "Polymarket: settlement rule " + ("differs" if check == "differs" else "unconfirmed (Pending)")
    return None


def settle_from_results(df: DataFolder, now: datetime, extra_folders=(), fetch: bool = True, opener=None,
                        prepared: dict | None = None) -> dict:
    """Settle finished logged games from Polymarket's resolved markets and
    the walker's OddsPortal result pages. A source is used only where its
    settlement matches Bet9ja's: OddsPortal scores are read on Bet9ja's
    terms (1X2 on regulation time); Polymarket soccer is 90 minutes plus
    stoppage, its moneylines include overtime. Sports whose settlement
    varies (tennis retirements, cricket, MMA, boxing) are settled from
    Polymarket only once you have confirmed its rule on Pending, and from
    OddsPortal only when the game finished normally. Two sources that
    disagree settle nothing."""
    if prepared is None:
        if fetch:
            prepared = prepare_results(df, now, extra_folders, opener)
        else:
            groups = due_results(df, now)
            prepared = {"groups": groups, "matches": result_matches(df, now, extra_folders, groups) if groups else {},
                        "rules": confirmed_rules(df), "fetched": None} if groups else None
    if not prepared:
        return {"settled": 0, "games": 0, "waiting": [], "problems": [], "fetch": None}
    groups, matches, rules, fetched = prepared["groups"], prepared["matches"], prepared["rules"], prepared["fetched"]
    pm_rule = lambda g: _pm_rule(g, rules)
    slug = lambda q: q["url"].rstrip("/").rsplit("/", 1)[-1]
    pm = {}
    for path, raw in sorted(df.result_files(now - RESULT_LOOKBACK)):
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        for ev in (data.get("events") or []) if isinstance(data, dict) else []:
            pm[ev.get("slug")] = {**ev, "file": path.name}
    walked = _walk_results(df, extra_folders, now)
    new_st, waiting, problems, games = [], [], [], 0
    for ev, g in sorted(groups.items(), key=lambda kv: kv[1]["kick"]):
        n = pcbf.MARKETS[g["market"]]["outcomes"]
        variable = bool(pcbf.VARIABLE_RULES.get(g["market"], {}).get(g["sport"]))
        found, why_not = {}, []
        m = matches.get(ev, {})
        if "polymarket" in m:
            q, order = m["polymarket"]
            e = pm.get(slug(q))
            if pm_rule(g):
                why_not.append(pm_rule(g))
            elif e is None:
                why_not.append("Polymarket: not fetched yet")
            elif n == 3 and len(q["outcomes"]) != 3:
                why_not.append("Polymarket: no 3-way market")
            else:
                name, why = results.polymarket_winner(e)
                if name is None:
                    why_not.append("Polymarket: " + why)
                elif name == "Draw" and odds_sources.priced_for_cancellation(q):
                    why_not.append("Polymarket: resolved as a draw under its no-result rule (the market priced a "
                                   "cancellation before kickoff; Bet9ja voids an unplayed game): settle by hand")
                elif name not in q["outcomes"]:
                    why_not.append(f"Polymarket: winner '{name}' not in the matched market")
                else:
                    found["polymarket"] = (order.index(q["outcomes"].index(name)), f"polymarket result {slug(q)}")
        if "oddsportal" in m:
            q, order = m["oddsportal"]
            cap = walked.get(q["url"])
            if cap is None:
                why_not.append("OddsPortal: result page not walked yet")
            else:
                page_kick = _page_kickoff(cap.get("kickoff_raw"), cap.get("utc_offset"))
                if page_kick and abs(page_kick - g["kick"]) > KICKOFF_SHIFT:
                    why_not.append("OddsPortal: page shows a different match date")
                elif not page_kick and "#" not in cap.get("source_url", ""):
                    why_not.append("OddsPortal: page has no match date to check")
                else:
                    pos, why = results.oddsportal_result(cap.get("final_result_raw"), g["sport"], n, variable)
                    if pos is None:
                        why_not.append("OddsPortal: " + why)
                    else:
                        found["oddsportal"] = (order.index(pos), f"oddsportal result {q['url']}")
        if not m:
            why_not.append("no Polymarket or OddsPortal match")
        idxs = {v[0] for v in found.values()}
        if len(idxs) > 1:
            problems.append((g["event_name"], "sources disagree: " + ", ".join(found)))
            continue
        if not found:
            waiting.append((g["event_name"], g["sport"], pcbf.utc(g["kick"]), "; ".join(why_not)))
            continue
        idx, source = found.get("oddsportal") or found["polymarket"]
        pos = (["1", "X", "2"] if n == 3 else ["1", "2"])[idx]
        games += 1
        for s in g["sels"]:
            st, _cl, err = pcbf.settlement_and_closing(s, pos, None, now, source)
            if st is None:
                problems.append((g["event_name"], err))
                break
            new_st.append(st)
    new_st.extend(_void_no_result_draws(df, now))
    df.append("settlement", new_st)
    return {"settled": len(new_st), "games": games, "waiting": waiting, "problems": problems, "fetch": fetched}


NO_RESULT_VOID = "correction: void, Polymarket settled an unplayed game as a draw (Bet9ja voids it); was "


def _void_no_result_draws(df: DataFolder, now: datetime) -> list[dict]:
    """28 Nov 2026: before today a Polymarket draw resolution settled the
    Bet9ja 1X2 even when the draw was Polymarket's no-result rule for a
    game that was never played (its pre-kickoff close shows the draw at
    CANCELLED_DRAW_MIN or more). Bet9ja voids such a game, so a VOID row is
    appended for each selection settled WIN or LOSE that way; the earlier
    rows stay (records are append-only)."""
    cancelled = {c["selection_record_id"] for c in df.read("closing") if pcbf.cancelled_close(c)}
    if not cancelled:
        return []
    latest = {}
    for s in df.read("settlement"):
        latest[s["selection_record_id"]] = s
    sels = None
    out = []
    for rid, s in latest.items():
        if rid not in cancelled or s["result"] not in ("WIN", "LOSE") or not s["settlement_source"].startswith("polymarket result"):
            continue
        if sels is None:
            sels = {x["selection_record_id"]: x for x in df.read("selection")}
        sel = sels.get(rid)
        if not sel:
            continue
        st, _cl, err = pcbf.settlement_and_closing(sel, "VOID", None, now, NO_RESULT_VOID + s["result"])
        if st:
            out.append(st)
    if out:
        print(f"settlement: {len(out)} Polymarket no-result draws voided (a correction row appended for each)")
    return out


def result_targets(df: DataFolder, now: datetime, prepared: dict | None = None) -> list[dict]:
    """Finished, unsettled games with an OddsPortal match page and no
    walked result yet: the walker's results mode visits these. `prepared`
    (from prepare_results) saves matching every due game again."""
    groups = prepared["groups"] if prepared else due_results(df, now)
    if not groups:
        return []
    walked = _walk_results(df, (), now)
    matches = prepared["matches"] if prepared else result_matches(df, now, (), groups)
    out = []
    for ev, m in matches.items():
        if "oddsportal" not in m:
            continue
        q, _ = m["oddsportal"]
        cap = walked.get(q["url"])
        if cap and results.parse_final(cap.get("final_result_raw")):
            continue
        g = groups[ev]
        home, _, away = g["event_name"].partition(" v ")
        out.append({"url": q.get("page_url") or q["url"], "sport": WALKER_SPORT.get(g["sport"], g["sport"].replace("_", "-")),
                    "home": home, "away": away, "kickoff_utc": pcbf.utc(g["kick"])})
    return sorted(out, key=lambda r: r["kickoff_utc"])


# ------------------------------------------------------- betting breakdowns

_SPORT_CACHE: dict = {}   # (path, size, mtime) -> {(home, away): sport} from one Bet9ja capture
MARKET_SPORT = {"1-2_(inc__extra_inning)": "baseball"}   # ticket market labels that name the sport


def sport_index(df: DataFolder, extra_folders=()) -> dict:
    """(home, away) -> sport, and ('competition', name) -> the sports that
    competition name appears under, from every Bet9ja walk capture and every
    logged selection. Ticket captures carry team names but no sport; the
    same names appear in the walks, filed under their sport."""
    index = {}
    for path in df.paths("bet9ja-*.json", extra_folders):
        if path.name.startswith(("bet9ja-open-bets", "bet9ja-settled-bets")):
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        key = (str(path), st.st_size, st.st_mtime_ns)
        if key not in _SPORT_CACHE:
            pairs = {}
            try:
                raw = path.read_bytes()
                data = json.loads(raw.decode("utf-8"))
                cands = pcbf.candidates_from_capture(data, pcbf.payload_hash(raw), path.name) if isinstance(data, dict) else []
            except (OSError, UnicodeDecodeError, ValueError):
                cands = []
            for c in cands:
                if c.get("home") and c.get("away") and c.get("sport"):
                    pairs[(tickets.norm_name(c["home"]), tickets.norm_name(c["away"]))] = c["sport"]
                if c.get("competition") and c.get("sport"):
                    pairs.setdefault(("competition", tickets.norm_name(c["competition"])), set()).add(c["sport"])
            _SPORT_CACHE[key] = pairs
        for k, v in _SPORT_CACHE[key].items():
            if k[0] == "competition":
                index.setdefault(k, set()).update(v)
            else:
                index[k] = v
    for s in df.read("selection"):
        home, _, away = (s.get("event_name") or "").partition(" v ")
        if s.get("sport"):
            index[(tickets.norm_name(home), tickets.norm_name(away))] = s["sport"]
    return index


def leg_sport(leg: dict, index: dict) -> str | None:
    """By the game's teams; else by its competition when that name belongs
    to one sport only in the walks ('Champions League' does not); else by a
    market label that names the sport."""
    home, away, _ = tickets.split_fixture(leg.get("fixture_and_time_raw"), None)
    comp = index.get(("competition", tickets.norm_name(leg.get("competition_raw"))), set())
    return (index.get((tickets.norm_name(home), tickets.norm_name(away)))
            or (next(iter(comp)) if len(comp) == 1 else None)
            or MARKET_SPORT.get(tickets.market_key(leg.get("market_raw"))))


def betting_breakdown(df: DataFolder, tks: list[dict], extra_folders=()) -> dict:
    """Ticket results by sport and by week (placed), and the linked singles
    (bets on games the app logged) by sport. A ticket's sport is its legs'
    sport; legs from different sports make it 'mixed'; a leg whose game
    never appeared in a Bet9ja walk is 'unknown'."""
    index = sport_index(df, extra_folders)

    def sport_of(t):
        sports = {leg_sport(leg, index) or "unknown" for leg in t["legs"]}
        return sports.pop() if len(sports) == 1 else ("mixed" if sports else "unknown")

    sels = {s["selection_record_id"]: s for s in df.read("selection")}
    st = {s["selection_record_id"]: s for s in df.read("settlement")}
    singles: dict = {}
    for b in df.read("bet"):
        sel = sels.get(b["selection_record_id"])
        sport = (sel or {}).get("sport") or "unknown"
        r = singles.setdefault(sport, {"key": sport, "bets": 0, "settled": 0, "staked": 0.0, "returned": 0.0, "won": 0})
        r["bets"] += 1
        res = st.get(b["selection_record_id"], {}).get("result")
        if res:
            stake, odds = float(b["stake"]), float(b["bookmaker_odds"])
            r["settled"] += 1
            r["staked"] += stake
            r["returned"] += stake * odds if res == "WIN" else (stake if res == "VOID" else 0.0)
            r["won"] += res == "WIN"
    for r in singles.values():
        r["pnl"] = r["returned"] - r["staked"]
        r["roi"] = r["pnl"] / r["staked"] if r["staked"] else None
    by = lambda rows: sorted(rows, key=lambda r: (-float(r["staked"]), r["key"]))
    return {"by_sport": by(tickets.breakdown(tks, sport_of)),
            "by_week": sorted(tickets.breakdown(tks, lambda t: tickets.week_start(t["placed"])),
                              key=lambda r: r["key"], reverse=True),
            "singles_by_sport": by(singles.values())}


# ------------------------------------------------------------ daily activity

STAMP = re.compile(r"(\d{4}-\d{2}-\d{2})T(\d{2})-(\d{2})")
ACTIVITY_KINDS = [("bet9ja-allsports-walk-", "Bet9ja walk"), ("public-odds-walk-oddsportal-search-", "OddsPortal search walk"),
                  ("public-odds-walk-oddsportal-results-", "OddsPortal results walk"), ("public-odds-walk-", "odds walk"),
                  ("polymarket-feed-", "Polymarket feed"), ("polymarket-results-", "Polymarket results"),
                  ("the-odds-api-", "The Odds API")]


def activity_log(df: DataFolder, now: datetime, days: int = 2) -> list[dict]:
    """What arrived and what was written on each of the last `days` days,
    newest first, from file names and record timestamps alone (no capture
    is read): the answer to 'the app ran all day; did anything happen?'."""
    dates = [(now - timedelta(days=d)).strftime("%Y-%m-%d") for d in range(days)]
    out = {d: {"date": d, "files": {}, "records": {}} for d in dates}
    for p in df.paths("*.json", (), now - timedelta(days=days)):
        m = STAMP.search(p.name)
        if not m or m.group(1) not in out:
            continue
        kind = next((label for prefix, label in ACTIVITY_KINDS if p.name.startswith(prefix)), None)
        if not kind:
            continue
        if kind == "Bet9ja walk":
            sport = p.name[len("bet9ja-allsports-walk-"):m.start()].rstrip("-")
            kind = f"Bet9ja walk: {sport}"
        slot = out[m.group(1)]["files"].setdefault(kind, {"count": 0, "first": "99:99", "last": "00:00"})
        hm = f"{m.group(2)}:{m.group(3)}"
        slot["count"] += 1
        slot["first"], slot["last"] = min(slot["first"], hm), max(slot["last"], hm)
    for kind, field, label in (("selection", "priced_at_utc", "selections priced"), ("settlement", "settled_at_utc", "selections settled"),
                               ("closing", "captured_at_utc", "closing prices / snapshots stored"),
                               ("bet", "placed_at_utc", "bets linked from tickets"), ("match_review", "decided_at_utc", "match reviews decided")):
        for r in df.read(kind):
            d = str(r.get(field) or "")[:10]
            if d in out:
                rec = out[d]["records"].setdefault(label, {"count": 0, "tiers": {}})
                rec["count"] += 1
                if kind == "selection":
                    rec["tiers"][r["tier"]] = rec["tiers"].get(r["tier"], 0) + 1
    return [out[d] for d in dates]
