"""PredictBot core: PCBF Mini v1.3 as pure, deterministic functions.

No file or network access here. Inputs are dicts and strings; outputs are
records defined in schemas.py. `now` is always passed in, never read from the
clock, so every result is reproducible.
"""

from __future__ import annotations

import hashlib
import math
import re
import statistics
from datetime import datetime, timedelta, timezone

from schemas import APP_VERSION, PRICED_TIERS, stable_id

PICK_EDGE = 0.03                      # PCBF Mini step 4
NOTIONAL_STAKE = 25                   # PCBF Mini step 5, NGN
GATE_PICKS = 200                      # PCBF Mini step 5
MAX_CAPTURE_BENCHMARK_GAP = timedelta(hours=6)
CLOCK_SKEW = timedelta(minutes=10)
MIN_LEAD = timedelta(minutes=60)      # too close to kickoff to research and benchmark
BENCHMARK_SOURCES = ("pinnacle", "betfair", "oddsportal", "oddschecker", "oddsapi", "polymarket")   # polymarket added by the operator 2026-10-05; oddsapi (The Odds API) 2026-10-14; betfair (exchange back prices via The Odds API, ranked second) 2026-10-18
# Polymarket-only opportunities are a separate paper tier (PM_PAPER) until an
# evidence review allows them as PICKs (operator, 2026-10-06). These are
# rules under evaluation, not settled policy.
# The only pages a benchmark may come from (rulebook v1.4.2). A "Pinnacle"
# price quoted on a preview or aggregator page is not a benchmark.
BENCHMARK_HOSTS = ("pinnacle.com", "oddsportal.com", "oddschecker.com", "polymarket.com", "the-odds-api.com")   # the-odds-api.com: operator, 2026-10-14
HOSTS_TEXT = ", ".join(BENCHMARK_HOSTS[:-1]) + " or " + BENCHMARK_HOSTS[-1]
MAX_PM_QUOTE_AGE = timedelta(hours=2)   # Polymarket quote vs Bet9ja capture
CLOSE_WINDOW = timedelta(minutes=5)    # a quote this close to kickoff counts as the closing price

# ------------------------------------------------------------------ markets
# (sport, Bet9ja market_key) -> canonical market. Anything not listed is an
# unsupported market and is rejected rather than guessed.
THREE_WAY = "1X2_REGULATION"
MARKETS = {
    "1X2_REGULATION": {"outcomes": 3, "settlement": "regulation time, 3-way (draw possible)"},
    "MONEYLINE_INC_OT": {"outcomes": 2, "settlement": "winner incl. overtime"},
    "MONEYLINE_INC_EXTRA_INNINGS": {"outcomes": 2, "settlement": "winner incl. extra innings"},
    "MATCH_WINNER": {"outcomes": 2, "settlement": "match winner"},
}
# Two-way main markets, by sport.
MARKET_MAP = {
    ("basketball", "2_way"): "MONEYLINE_INC_OT",
    ("american_football", "1_-_2"): "MONEYLINE_INC_OT",
    ("ice_hockey", "2_way"): "MONEYLINE_INC_OT",
    ("baseball", "1-2_(inc__extra_inning)"): "MONEYLINE_INC_EXTRA_INNINGS",
    ("tennis", "match_winner"): "MATCH_WINNER", ("tennis", "2_way"): "MATCH_WINNER",
    ("table_tennis", "2_way"): "MATCH_WINNER", ("table_tennis", "match_winner"): "MATCH_WINNER",
    ("volleyball", "2_way"): "MATCH_WINNER",
    ("cricket", "1_-_2"): "MATCH_WINNER", ("mma", "1_-_2"): "MATCH_WINNER",
    ("darts", "1-2"): "MATCH_WINNER", ("darts", "1_-_2"): "MATCH_WINNER",
}
# Sports whose main market is the regulation-time 1X2 (PCBF: hockey 1X2 =
# regulation time). Bet9ja labels it 1x2, 3way, or match_winner with 1/X/2.
THREE_WAY_SPORTS = {"soccer", "ice_hockey", "handball", "futsal", "floorball"}
THREE_WAY_KEYS = ("1x2", "3way", "match_winner")
INDIVIDUAL_SPORTS = {"tennis", "table_tennis", "darts", "mma", "boxing", "snooker", "badminton", "squash"}
MAIN_KEYS = ["1x2", "3way", "match_winner", "2_way", "1_-_2", "1-2", "1-2_(inc__extra_inning)"]


def market_for(sport: str, key: str, n_selections: int) -> str | None:
    """Canonical market for a Bet9ja market key, or None if unsupported."""
    if sport in THREE_WAY_SPORTS and key in THREE_WAY_KEYS and n_selections == 3:
        return THREE_WAY
    m = MARKET_MAP.get((sport, key))
    return m if m and n_selections == MARKETS[m]["outcomes"] else None


def choose_market(sport: str, markets: dict) -> tuple[str | None, str | None]:
    """Pick the main market: the regulation 1X2 for three-way sports,
    otherwise the sport's two-way winner market."""
    options = [(k, market_for(sport, k, len(m.get("selections") or []))) for k, m in markets.items()]
    options = [(k, c) for k, c in options if c]
    if not options:
        return None, None
    options.sort(key=lambda kc: (kc[1] != THREE_WAY if sport in THREE_WAY_SPORTS else kc[1] == THREE_WAY,
                                 MAIN_KEYS.index(kc[0]) if kc[0] in MAIN_KEYS else 99))
    return options[0]

# ------------------------------------------------------- settlement rules
# A benchmark must settle the same way as Bet9ja. Bookmakers follow a common
# convention for these markets; where treatment varies between books
# (retirement in tennis, draws and ties in cricket and combat sports) or the
# source is an exchange-style market (Polymarket), the operator must confirm
# the match once per source, sport and market (Pending page). Until then the
# selection carries a caution and cannot be a PICK.
CONVENTION_SOURCES = {"pinnacle", "betfair", "oddsportal", "oddschecker", "oddsapi"}   # bookmaker/exchange prices: standard settlement conventions
VARIABLE_RULES = {"MATCH_WINNER": {"tennis": "retirement / walkover treatment",
                                   "table_tennis": "retirement treatment",
                                   "cricket": "tie / draw / no-result treatment",
                                   "mma": "draw / no-contest treatment", "boxing": "draw treatment"}}


def canonical_source(source: str) -> str:
    s = str(source or "").lower()
    return next((b for b in BENCHMARK_SOURCES if b in s), s)


def benchmark_host_ok(url: str) -> bool:
    host = re.sub(r"^https?://", "", str(url or "").strip().lower()).split("/")[0].split(":")[0]
    return any(host == h or host.endswith("." + h) for h in BENCHMARK_HOSTS)


def rule_key(source: str, sport: str, market: str) -> str:
    return f"{canonical_source(source)}|{sport}|{market}"


def settlement_check(source: str, sport: str, market: str, confirmed: dict | None = None) -> tuple[str, str]:
    """('ok' | 'unconfirmed' | 'differs', note). `confirmed` maps rule_key ->
    status ('same as bet9ja' / 'differs') from the operator's rule records."""
    src = canonical_source(source)
    key = rule_key(src, sport, market)
    status = (confirmed or {}).get(key)
    if status == "differs":
        return "differs", f"operator recorded that {src} settles {sport} {market} differently from Bet9ja"
    if status == "same as bet9ja":
        return "ok", "confirmed by operator"
    variable = VARIABLE_RULES.get(market, {}).get(sport)
    if src in CONVENTION_SOURCES and not variable:
        return "ok", "standard convention: " + MARKETS[market]["settlement"]
    what = variable or "resolution rules"
    return "unconfirmed", f"settlement rule unconfirmed: {src} {sport} {what} vs Bet9ja"


def min_odds(fair_prob: float, required_edge: float = PICK_EDGE) -> float:
    """Lowest Bet9ja price that still clears the edge threshold at this
    probability, rounded up to the next 0.01."""
    return math.ceil((1 + required_edge) / fair_prob * 100 - 1e-9) / 100


BANNED_WORDS = re.compile(r"\b(russia|russian|belarus|belarusian|iran|iranian|vtb united league|khl)\b", re.I)   # VTB / KHL: Russian leagues
# Russian-based leagues listed under neutral names on Bet9ja: (sport, competition label).
BANNED_COMPETITIONS = {("basketball", "united league")}
BANNED_COMPETITION_COUNTRIES = {"turkey", "turkiye", "bulgaria", "united arab emirates", "uae",
                                "russia", "belarus", "iran"}
YOUTH = re.compile(r"\b(u\s?-?\d{2}|under[\s-]?\d{2}|youth|juniors?|reserves?|amateur|"
                   r"semi[\s-]?pro|academy|primavera)\b", re.I)
YOUTH_SUFFIX = re.compile(r"\s(b|ii|iii|2|u\d{2})$", re.I)
VIRTUAL = re.compile(r"zoom|virtual|simulated|\bsrl\b|e-?soccer|cyber|esports?", re.I)


# ------------------------------------------------------------- rulebook math
# PCBF Mini v1.3 "Python block (run exactly)": copied verbatim.

def devig_prop(odds):
    i = [1/o for o in odds]; s = sum(i); return [x/s for x in i]

def devig_power(odds):
    i = [1/o for o in odds]; lo, hi = 1.0, 5.0
    for _ in range(200):
        k = (lo+hi)/2
        if sum(x**k for x in i) > 1: lo = k
        else: hi = k
    return [x**k for x in i]

def edge(bet9ja_odds, benchmark_odds, idx):
    """benchmark_odds: full market from ONE source, same order as Bet9ja (e.g. [home, draw, away]).
    idx: position of the selection. Returns (fair_odds, edge), using the more cautious devig."""
    p = min(devig_prop(benchmark_odds)[idx], devig_power(benchmark_odds)[idx])
    return round(1/p, 3), round(bet9ja_odds*p - 1, 4)


def fair_probability(benchmark_odds, idx) -> float:
    """The cautious fair probability edge() uses."""
    return min(devig_prop(benchmark_odds)[idx], devig_power(benchmark_odds)[idx])


def book_total(odds) -> float:
    return sum(1 / o for o in odds)


def clv(bookmaker_odds: float, closing_fair_odds: float) -> float:
    """PCBF Mini step 5: CLV = bet9ja_odds / closing_fair_odds - 1."""
    return round(bookmaker_odds / closing_fair_odds - 1, 4)


def tier_for(edge_value: float, cautions: list) -> str:
    return "PICK" if edge_value >= PICK_EDGE and not cautions else "WATCH"


# ----------------------------------------------------------------- parsing

def valid_decimal(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if 1.0 < v < 1000 else None


def parse_price(text: str) -> float | None:
    """Decimal, or fractional a/b converted to a/b + 1 (PCBF note)."""
    t = str(text).strip()
    m = re.fullmatch(r"(\d+)\s*/\s*(\d+)", t)
    if m:
        return valid_decimal(int(m.group(1)) / int(m.group(2)) + 1) if int(m.group(2)) else None
    return valid_decimal(t)


BOOK_RANGE = (0.90, 1.30)   # implied probabilities of a real benchmark market sum to about 1


def book_problem(prices: list) -> str | None:
    """A full market whose implied probabilities sum far from 1 is a data
    error (e.g. a misread 101.00), not a price."""
    total = sum(1 / p for p in prices)
    if not BOOK_RANGE[0] <= total <= BOOK_RANGE[1]:
        return (f"benchmark prices {' / '.join(f'{p:g}' for p in prices)} imply a book of {total:.0%}, "
                f"outside {BOOK_RANGE[0]:.0%}-{BOOK_RANGE[1]:.0%}: misread prices")
    return None


def parse_prices(text: str, n: int) -> list | None:
    """'2.30 / 3.40 / 3.10', '13/15 / 11/10' or '2.30, 3.40, 3.10' -> n decimals."""
    t = text.strip()
    parts = [p for p in re.split(r"\s*[,;]\s*|\s+/\s+|\s{2,}", t) if p]
    if len(parts) != n:
        parts = re.split(r"\s*/\s*", t)
        if len(parts) == 2 * n:   # all fractional without spaces: a/b/c/d
            parts = [f"{a}/{b}" for a, b in zip(parts[::2], parts[1::2])]
    vals = [parse_price(p) for p in parts]
    return vals if len(vals) == n and all(vals) else None


def utc(dt: datetime | None) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ") if dt else ""


def parse_time(text) -> datetime | None:
    if not text:
        return None
    t = str(text).strip().replace(" ", "T")
    if t.endswith("Z"):
        t = t[:-1] + "+00:00"
    t = re.sub(r"([+-]\d{2})$", r"\1:00", t)          # '+00' -> '+00:00' (Python 3.10 needs minutes)
    t = re.sub(r"\.(\d{1,6})\d*(?=[+-]\d{2}:\d{2}$|$)", lambda m: "." + m.group(1).ljust(6, "0"), t)
    try:
        dt = datetime.fromisoformat(t)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def norm_sport(s) -> str:
    return re.sub(r"[\s\-]+", "_", str(s or "").strip().lower()) or "unknown"


def payload_hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------- captures -> candidates
# A candidate is one fixture's main market with all its outcomes; capture
# records (one per selection) are derived from it.

def _country_from_url(url) -> str:
    rest = str(url or "").split("/competition/", 1)
    bits = rest[1].split("/") if len(rest) == 2 else []
    return bits[1].replace("-", " ") if len(bits) > 1 else ""


def _soccer_kickoff(date_raw, time_raw, captured_at) -> datetime | None:
    """Old soccer capture shows 'Sat 3 Oct' + '13:00' in WAT (UTC+1)."""
    cap = parse_time(captured_at)
    m = re.search(r"(\d{1,2})\s+([A-Za-z]{3})", date_raw or "")
    t = re.fullmatch(r"(\d{1,2}):(\d{2})", str(time_raw or "").strip())
    if not (cap and m and t):
        return None
    try:
        local = datetime.strptime(f"{m.group(1)} {m.group(2)} {cap.year} {t.group(1)}:{t.group(2)}",
                                  "%d %b %Y %H:%M")
    except ValueError:
        return None
    if local.month < cap.month - 6:
        local = local.replace(year=cap.year + 1)
    return local.replace(tzinfo=timezone(timedelta(hours=1))).astimezone(timezone.utc)


def candidates_from_capture(data: dict, raw_hash: str, file_name: str = "") -> list[dict]:
    """Normalise one capture file into candidates. Unreadable markets become
    candidates with a `problem` so they are reported, not silently dropped."""
    schema = str(data.get("schema_version", ""))
    out = []
    if schema.startswith("bet9ja-allsports-sport-walk"):
        sport = norm_sport(data.get("sport"))
        for res in data.get("results") or []:
            url = res.get("observed_source_url_raw") or res.get("source_url_after_click") or ""
            for fx in res.get("fixtures") or []:
                # v2.1 names the market `market_key`; v3 calls it `market_code_raw`
                markets = {(m.get("market_key") or m.get("market_code_raw")): m for m in fx.get("markets") or []}
                key, market = choose_market(sport, markets)
                c = {"sport": sport, "competition": res.get("competition_label") or "",
                     "country": _country_from_url(url), "source_url": url,
                     "event_id": f"bet9ja:{fx.get('fixture_id')}",
                     "home": fx.get("participant_1") or "", "away": fx.get("participant_2") or "",
                     # v2.1: kickoff_utc_derived (+ basis); v3: kickoff_utc + page_utc_offset
                     "kickoff_utc": utc(parse_time(fx.get("kickoff_utc_derived") or fx.get("kickoff_utc"))),
                     "kickoff_basis": fx.get("kickoff_utc_basis") or (f"page time {data['page_utc_offset']}"
                                                                     if data.get("page_utc_offset") else ""),
                     "captured_at_utc": utc(parse_time(res.get("captured_at_utc") or res.get("price_captured_at_utc")
                                                       or data.get("captured_at_utc"))),
                     "raw_payload_hash": raw_hash, "capture_file": file_name,
                     "market_key": key, "market": market, "outcomes": [], "odds": [],
                     "problem": None}
                if not fx.get("fixture_id"):
                    c["problem"] = "no fixture_id"
                elif sport.startswith("specials") or "zoom" in sport:
                    c["problem"] = "specials / bet-builder / zoom: excluded by rulebook"
                elif not key:
                    found = ", ".join(sorted(k for k in markets if k)) or "none"
                    c["problem"] = f"unsupported or missing main market (found: {found})"
                else:
                    sels = markets[key].get("selections") or []
                    c["odds"] = [s.get("odds") for s in sels]
                    c["outcomes"] = (["1", "X", "2"] if c["market"] == THREE_WAY
                                     else [c["home"] or "1", c["away"] or "2"])
                    if len(sels) != MARKETS[c["market"]]["outcomes"]:
                        c["problem"] = f"{len(sels)} selections for a {MARKETS[c['market']]['outcomes']}-way market"
                    elif not all(s.get("state") == "open" for s in sels):
                        c["problem"] = "locked price"
                    elif not all(valid_decimal(o) for o in c["odds"]):
                        c["problem"] = "invalid decimal odds"
                out.append(c)
    elif schema.startswith("bet9ja-soccer-session"):
        for fx in data.get("fixtures") or []:
            o = fx.get("offered_odds") or {}
            p = fx.get("participants") or {}
            odds = [o.get("H"), o.get("D"), o.get("A")]
            kickoff = parse_time(fx.get("kickoff_utc")) or _soccer_kickoff(
                fx.get("date_heading_raw"), fx.get("kickoff_raw"), fx.get("captured_at_utc"))
            c = {"sport": "soccer", "competition": fx.get("competition") or "", "country": fx.get("region") or "",
                 "source_url": "", "event_id": f"bet9ja:{fx.get('fixture_id')}",
                 "home": p.get("home") or "", "away": p.get("away") or "", "kickoff_utc": utc(kickoff),
                 "kickoff_basis": "explicit" if fx.get("kickoff_utc") else "DERIVED_ASSUMED_WAT_UTC+1",
                 "captured_at_utc": utc(parse_time(fx.get("captured_at_utc") or data.get("captured_at_utc"))),
                 "raw_payload_hash": raw_hash, "capture_file": file_name,
                 "market_key": "1x2", "market": THREE_WAY, "outcomes": ["1", "X", "2"], "odds": odds,
                 "problem": None}
            if fx.get("market_family") != "1X2":
                c["problem"] = f"unsupported market {fx.get('market_family')}"
            elif fx.get("status") != "PRE_MATCH":
                c["problem"] = f"status {fx.get('status')}"
            elif not all(valid_decimal(x) for x in odds):
                c["problem"] = "invalid decimal odds"
            out.append(c)
    return out


def natural_key(c: dict) -> tuple:
    """Same game seen by two extensions has two Bet9ja ID schemes; match it
    by sport, participants and kickoff instead."""
    n = lambda x: re.sub(r"[^a-z0-9]", "", str(x).lower())
    return (c.get("sport"), n(c.get("home")), n(c.get("away")), c.get("kickoff_utc"))


def merge_candidates(lists) -> tuple[dict, int]:
    """Union across captures. A game seen more than once (same event_id, or
    same sport + participants + kickoff from another extension) is kept once:
    the newest capture wins. Returns (event_id -> candidate, duplicates)."""
    merged, by_natural, dups = {}, {}, 0
    for lst in lists:
        for c in lst:
            nk = natural_key(c) if c.get("kickoff_utc") and c.get("home") else None
            prev_id = c["event_id"] if c["event_id"] in merged else by_natural.get(nk) if nk else None
            if prev_id is not None:
                dups += 1
                if merged[prev_id]["captured_at_utc"] >= c["captured_at_utc"]:
                    continue
                del merged[prev_id]
            merged[c["event_id"]] = c
            if nk:
                by_natural[nk] = c["event_id"]
    return merged, dups


def screen(c: dict, now: datetime) -> str | None:
    """PCBF Mini step 1. Returns a rejection reason, or None if the candidate
    should go for benchmarking."""
    if c.get("problem"):
        return c["problem"]
    text = f"{c['competition']} {c['home']} {c['away']}"
    if VIRTUAL.search(text) or VIRTUAL.search(c.get("country", "")):
        return "virtual / simulated event"
    if (BANNED_WORDS.search(text) or c.get("country", "").lower() in BANNED_COMPETITION_COUNTRIES
            or (c.get("sport"), c["competition"].strip().lower()) in BANNED_COMPETITIONS):
        return "excluded country or competition"
    team_suffix = c.get("sport") not in INDIVIDUAL_SPORTS and (YOUTH_SUFFIX.search(c["home"]) or YOUTH_SUFFIX.search(c["away"]))
    if YOUTH.search(f"{text} {c.get('country', '')}") or team_suffix:
        return "youth / reserve / amateur"
    kickoff = parse_time(c.get("kickoff_utc"))
    if kickoff is None:
        return "kickoff unknown"
    if kickoff <= now:
        return "already started"
    if kickoff - now < MIN_LEAD:
        return "kicks off within 60 min (too soon to research)"
    return None


def capture_records(c: dict) -> list[dict]:
    """One capture record per selection of a screened-in candidate."""
    recs = []
    event_name = f"{c['home']} v {c['away']}"
    for i, (label, o) in enumerate(zip(c["outcomes"], c["odds"])):
        sel_id = f"{c['event_id']}:{c['market']}:{i}"
        recs.append({
            "capture_id": stable_id("cap", c["raw_payload_hash"], sel_id),
            "captured_at_utc": c["captured_at_utc"], "source": "bet9ja", "source_url": c["source_url"],
            "sport": c["sport"], "competition": c["competition"], "event_id": c["event_id"],
            "event_name": event_name, "kickoff_utc": c["kickoff_utc"], "market": c["market"],
            "selection_id": sel_id, "selection": selection_name(c, i), "odds_decimal": f"{float(o):.2f}",
            "raw_payload_hash": c["raw_payload_hash"], "market_key": c["market_key"],
            "market_outcomes": "/".join(c["outcomes"]), "market_odds": "/".join(f"{float(x):.2f}" for x in c["odds"]),
            "selection_index": str(i), "country": c.get("country", ""), "kickoff_basis": c.get("kickoff_basis", ""),
            "capture_file": c.get("capture_file", ""),
        })
    return recs


def selection_name(c: dict, i: int) -> str:
    if c["market"] == THREE_WAY:
        return [f"{c['home']} (home)", "Draw", f"{c['away']} (away)"][i]
    return c["outcomes"][i]


# ------------------------------------------------------------ research pack

PACK_RULES = """TASK, START NOW WITHOUT ASKING QUESTIONS: use web search to find a benchmark price for every fixture listed below, then reply with ONLY the lines in the format at the end. No summary, no edges, no questions.

You are the research step of PCBF Mini v1.3. The app does all arithmetic: do NOT calculate edges or fair odds.
For each fixture, find the SAME market TODAY from ONE source, in this order: Pinnacle (pinnacle.com, or Pinnacle's own row on an OddsPortal or Oddschecker match page; never a preview, tipster or aggregator page quoting Pinnacle); else the oddsportal average; else one named bookmaker's column on oddschecker; else Polymarket (pre-match moneyline only; convert each price to decimal odds = 1 / price, e.g. 69c -> 1.449).
Same settlement as stated on the line. A page dated a previous day is stale: you may give it, but say so in the note.
Match prices by team/player NAME, never by position (US sites often list the away side first). Give prices in the SAME ORDER as the line.
Use only pinnacle.com, oddsportal.com, oddschecker.com and polymarket.com; any other site (Betmonitor, Oddsator, Matchstat, Football Nation, WagerBeasts, StatsBet, AgentBets, etc.) = NONE. Give the time you read each page, per line; never one time for all lines. Reply NONE for any fixture, league or participant with a named integrity concern. Add a short news note (injury, manager change, big price move) where relevant.
Never invent prices, URLs, times or news. Unknown = NONE.

Reply with ONLY these lines, one per fixture:
[code] | [source: pinnacle / oddsportal / oddschecker / polymarket] | [page URL] | [time you read it, UTC, YYYY-MM-DDTHH:MMZ] | [prices in line order, decimal, separated by " / "] | [note or -]
[code] | NONE | [reason]

Example:
F1 | pinnacle | https://www.pinnacle.com/en/... | 2026-10-05T10:20Z | 2.25 / 1.66 | no news
F2 | NONE | no same-day market found"""


def build_pack(candidates: list[dict], now: datetime) -> dict:
    """candidates: screened-in, already sorted. Returns a pack dict with the
    text to paste into a chat and the code -> capture records mapping."""
    pack_id = "R-" + now.strftime("%Y%m%d-%H%M%S")
    entries, lines = {}, []
    for n, c in enumerate(candidates, 1):
        code = f"F{n}"
        recs = capture_records(c)
        entries[code] = {"captures": recs, "market": c["market"], "outcomes": c["outcomes"]}
        prices = " / ".join(r["odds_decimal"] for r in recs)
        where = f"{c['competition']} ({c['country']})" if c.get("country") else c["competition"]
        lines.append(f"{code} | {c['sport']} | {where} | {c['kickoff_utc']} | {c['home']} v {c['away']} | "
                     f"{MARKETS[c['market']]['settlement']} | order: {' / '.join(c['outcomes'])} | Bet9ja {prices}")
    text = (f"PREDICTBOT RESEARCH PACK {pack_id} (created {utc(now)}, {len(entries)} fixtures)\n\n"
            f"{PACK_RULES}\n\nFIXTURES\n" + "\n".join(lines))
    return {"pack_id": pack_id, "kind": "research", "created_utc": utc(now), "entries": entries, "text": text}


# ---------------------------------------------------------- reply -> records

LINE = re.compile(r"^\s*[`*>\-\s]*([FS]\d+)\s*[`*]*\s*\|(.*)$")


def reply_lines(reply: str) -> list[tuple[str, list[str], str]]:
    out = []
    for raw in reply.splitlines():
        m = LINE.match(raw)
        if m:
            out.append((m.group(1), [p.strip() for p in m.group(2).split("|")], raw.strip()))
    return out


def price_benchmark(captures: list[dict], fields: list[str], now: datetime, pack_id: str = "",
                    already_priced: set | None = None, meta: dict | None = None, rules: dict | None = None,
                    pm_picks_allowed: bool = False) -> list[dict]:
    """Validate one reply line for one fixture and return one selection record
    per outcome. Tiers: PICK / PM_PAPER / WATCH when valid, RESEARCH when there
    is no usable benchmark, REJECTED when the data fails validation.

    meta: provenance of a captured quote (captured_utc, bookmakers, file,
    price_basis, depth). Without it the line came from a chat, so the
    capture time is the moment the reply was pasted.
    rules: confirmed settlement rules (rule_key -> status).
    pm_picks_allowed: set only by a written evidence review."""
    already_priced = already_priced or set()
    meta = meta or {}
    priced_at = utc(now)

    def record(cap, tier, reason="", source="", ts="", bench="", fair="", edge_value="", cautions=(),
               note="", url="", prob=None, check=""):
        rid = stable_id("sel", cap["capture_id"], tier, source, ts, bench, reason)
        return {
            "selection_record_id": rid, "capture_id": cap["capture_id"], "priced_at_utc": priced_at,
            "benchmark_source": source, "benchmark_timestamp_utc": ts, "benchmark_odds": bench,
            "fair_odds": fair, "edge_pct": edge_value, "tier": tier,
            "validation_status": "VALID" if tier in PRICED_TIERS else ("NO_BENCHMARK" if tier == "RESEARCH" else "INVALID"),
            "rejection_reason": reason, "selection_id": cap["selection_id"], "event_name": cap["event_name"],
            "sport": cap["sport"], "competition": cap["competition"], "kickoff_utc": cap["kickoff_utc"],
            "market": cap["market"], "selection": cap["selection"], "selection_index": cap["selection_index"],
            "bookmaker_odds": cap["odds_decimal"], "market_odds": cap["market_odds"], "benchmark_url": url,
            "caution_flags": "; ".join(cautions), "research_note": note, "pack_id": pack_id,
            "stake_notional": str(NOTIONAL_STAKE) if tier in ("PICK", "PM_PAPER") else "", "origin": "research-pack",
            "benchmark_captured_utc": meta.get("captured_utc") or (priced_at if source else ""),
            "benchmark_bookmakers": meta.get("bookmakers", ""), "benchmark_file": meta.get("file", ""),
            "price_basis": meta.get("price_basis") or ("quoted by chat" if source else ""),
            "fair_prob": f"{prob:.4f}" if prob is not None else "",
            "min_odds": f"{min_odds(prob):.2f}" if prob is not None else "",
            "settlement_check": check, "market_depth": meta.get("depth", ""), "app_version": APP_VERSION,
        }

    if fields and fields[0].upper() == "NONE":
        reason = fields[1] if len(fields) > 1 else "no benchmark found"
        return [record(c, "RESEARCH", reason=f"no benchmark: {reason}") for c in captures]
    if len(fields) < 4:
        return [record(c, "REJECTED", reason="reply line needs source | URL | time | prices") for c in captures]

    source, url, when, prices_txt = fields[0].lower(), fields[1], fields[2], fields[3]
    note = fields[4] if len(fields) > 4 and fields[4] not in ("", "-") else ""
    n = len(captures)
    ts = parse_time(when)
    prices = parse_prices(prices_txt, n)
    kickoff = parse_time(captures[0]["kickoff_utc"])
    captured = parse_time(captures[0]["captured_at_utc"])

    if not any(s in source for s in BENCHMARK_SOURCES):
        return [record(c, "RESEARCH", reason=f"benchmark source '{fields[0]}' not Pinnacle/oddsportal/oddschecker/Polymarket",
                       note=note, url=url) for c in captures]
    check, check_note = settlement_check(source, captures[0]["sport"], captures[0]["market"], rules)
    if url.lower().startswith("http") and not benchmark_host_ok(url):
        site = re.sub(r"^https?://(www\.)?", "", url).split("/")[0]
        return [record(c, "RESEARCH", reason=f"benchmark page {site} is not {HOSTS_TEXT}", note=note, url=url) for c in captures]
    reason = None
    if not url.lower().startswith("http"):
        reason = "missing source URL"
    elif ts is None:
        reason = "missing or unreadable benchmark timestamp"
    elif ts > now + CLOCK_SKEW:
        reason = "benchmark timestamp is in the future"
    elif kickoff and ts >= kickoff:
        reason = "benchmark read after kickoff (in-play price)"
    elif prices is None:
        reason = f"need {n} valid decimal prices in order {' / '.join(c['selection'] for c in captures)}"
    elif book_problem(prices):
        reason = book_problem(prices)
    elif any(c["selection_id"] in already_priced for c in captures):
        reason = "duplicate: this event/selection is already priced"
    elif check == "differs":
        reason = check_note
    if reason:
        return [record(c, "REJECTED", reason=reason, source=source, ts=utc(ts), note=note, url=url, check=check)
                for c in captures]

    cautions = []
    if utc(ts)[:10] != priced_at[:10]:
        cautions.append("STALE: benchmark not from today")
    if captured and abs(ts - captured) > MAX_CAPTURE_BENCHMARK_GAP:
        cautions.append("Bet9ja capture and benchmark more than 6h apart")
    if check == "unconfirmed":
        cautions.append(check_note)
    polymarket = canonical_source(source) == "polymarket"
    if polymarket:
        if meta.get("price_basis", "").startswith("midpoint") is False:
            cautions.append("polymarket price is not a verified bid/ask midpoint"
                            + (" (quoted by chat, no order-book evidence)" if not meta else ""))
        if captured and abs(ts - captured) > MAX_PM_QUOTE_AGE:
            cautions.append("polymarket quote and Bet9ja capture more than 2h apart")
    if book_total(prices) < 0.999 and not meta.get("price_basis", "").startswith("mean of"):
        # a quote already de-vigged per bookmaker sums to just under 1 by design: not a caution
        cautions.append(f"benchmark book {book_total(prices) * 100:.1f}% < 100%: rulebook de-vig understates edge")
    hard = [x for x in cautions if not x.startswith("benchmark book")]
    bench = "/".join(f"{p:.3f}" for p in prices)
    out = []
    for i, cap in enumerate(captures):
        fair, e = edge(float(cap["odds_decimal"]), prices, i)
        tier = tier_for(e, hard)
        if tier == "PICK" and polymarket and not pm_picks_allowed:
            tier = "PM_PAPER"
        out.append(record(cap, tier, source=source, ts=utc(ts), bench=bench, fair=f"{fair:.3f}",
                          edge_value=f"{e:.4f}", cautions=cautions, note=note, url=url,
                          prob=fair_probability(prices, i), check=check))
    return out


def recheck(sel: dict, new_odds: float, now: datetime, note: str = "") -> dict:
    """The selection's Bet9ja price checked again before betting. The edge is
    recomputed at the new price against the original benchmark probability;
    a PICK or PM_PAPER that no longer clears the threshold drops to WATCH."""
    p = float(sel["fair_prob"]) if sel.get("fair_prob") else 1 / float(sel["fair_odds"])
    e = round(new_odds * p - 1, 4)
    tier = sel["tier"] if sel["tier"] in ("PICK", "PM_PAPER") and e >= PICK_EDGE else "WATCH"
    return {"recheck_id": stable_id("rck", sel["selection_record_id"], utc(now), new_odds),
            "selection_record_id": sel["selection_record_id"], "rechecked_at_utc": utc(now),
            "initial_odds": sel["bookmaker_odds"], "rechecked_odds": f"{new_odds:.2f}",
            "fair_odds": sel["fair_odds"], "edge_pct": f"{e:.4f}", "tier": tier,
            "min_odds": f"{min_odds(p):.2f}", "note": note}


def snapshot_label(quote_time: datetime | None, kickoff: datetime | None) -> tuple[str | None, str]:
    """('closing price' | 'pre-kickoff snapshot, N min before kickoff', minutes),
    or (None, reason) when the quote cannot stand for the close."""
    if quote_time is None:
        return None, "quote time unknown"
    if kickoff is None:
        return "snapshot, kickoff time unknown", ""
    if quote_time >= kickoff:
        return None, "quote taken after kickoff"
    mins = int((kickoff - quote_time).total_seconds() // 60)
    if kickoff - quote_time <= CLOSE_WINDOW:
        return "closing price", str(mins)
    return f"pre-kickoff snapshot, {mins} min before kickoff", str(mins)


def cancelled_close(c: dict) -> bool:
    """A Polymarket three-way close whose draw price says the game was not
    going to be played (draw at or above CANCELLED_DRAW_MIN): Polymarket
    settles such a game as a draw, Bet9ja voids it, so the close is no
    close (28 Nov 2026). Such rows stay in the ledger and are left out of CLV."""
    if canonical_source(c.get("source") or "") != "polymarket":
        return False
    try:
        odds = [float(x) for x in str(c.get("closing_odds") or "").split("/")]
    except ValueError:
        return False
    import odds_sources
    return len(odds) == 3 and odds[1] > 0 and 1 / odds[1] >= odds_sources.CANCELLED_DRAW_MIN


def seeded_close(c: dict) -> bool:
    """A Polymarket close whose every price is still the seeded even split
    (1.980/2.020): the market never traded, so it is no close (operator,
    6 Nov 2026). Such rows stay in the ledger and are left out of CLV."""
    if canonical_source(c.get("source") or "") != "polymarket":
        return False
    try:
        probs = [1 / float(x) for x in str(c.get("closing_odds") or "").split("/")]
    except (ValueError, ZeroDivisionError):
        return False
    import odds_sources
    return odds_sources.seeded_prices(probs)


def closing_record(sel: dict, source: str, url: str, quote_time: datetime, prices: list, origin: str) -> tuple[dict | None, str | None]:
    """A closing (or labelled pre-kickoff) price for a priced selection."""
    n = 3 if sel["market"] == THREE_WAY else 2
    if len(prices) != n or not all(valid_decimal(p) for p in prices):
        return None, "closing prices do not match the market"
    label, mins = snapshot_label(quote_time, parse_time(sel.get("kickoff_utc")))
    if label is None:
        return None, f"closing price not usable: {mins}"
    idx = int(sel.get("selection_index") or 0)
    odds = float(sel["bookmaker_odds"])
    fair, _ = edge(odds, prices, idx)
    return {"selection_record_id": sel["selection_record_id"], "captured_at_utc": utc(quote_time),
            "source": source, "closing_odds": "/".join(f"{p:.3f}" for p in prices),
            "closing_fair_odds": f"{fair:.3f}", "clv_pct": f"{clv(odds, fair):.4f}", "closing_url": url,
            "quote_time_utc": utc(quote_time), "minutes_before_kickoff": mins, "snapshot_label": label,
            "origin": origin}, None


# --------------------------------------------------------------- settlement

def settlement_and_closing(sel: dict, result_pos: str, closing: dict | None, now: datetime,
                           source: str) -> tuple[dict | None, dict | None, str | None]:
    """result_pos: '1', 'X', '2' (position in market order) or 'VOID'.
    closing: {'source','url','time','odds':[...]} or None.
    Returns (settlement record, closing record, error)."""
    outcomes = ["1", "X", "2"] if sel["market"] == THREE_WAY else ["1", "2"]
    r = result_pos.strip().upper()
    if r not in outcomes + ["VOID"]:
        return None, None, f"result '{result_pos}' must be one of {outcomes + ['VOID']}"
    idx = int(sel.get("selection_index") or 0)
    result = "VOID" if r == "VOID" else ("WIN" if outcomes.index(r) == idx else "LOSE")
    stake = float(sel["stake_notional"]) if sel.get("stake_notional") else 0.0
    odds = float(sel["bookmaker_odds"])
    ret = {"WIN": stake * odds, "LOSE": 0.0, "VOID": stake}[result]
    settlement = {"selection_record_id": sel["selection_record_id"], "settled_at_utc": utc(now),
                  "result": result, "return_amount": f"{ret:.2f}", "settlement_source": source}
    closing_rec = None
    if closing:
        closing_rec, err = closing_record(sel, closing["source"], closing.get("url", ""),
                                          parse_time(closing.get("time")) or now, closing["odds"], source)
        if err:
            return settlement, None, err
    return settlement, closing_rec, None


def build_settle_pack(selections: list[dict], settled_ids: set, now: datetime,
                      after_kickoff=timedelta(hours=3)) -> dict | None:
    """Group unsettled PICK/WATCH/RESEARCH selections whose kickoff has passed."""
    groups = {}
    for s in selections:
        if s["tier"] == "REJECTED" or s["selection_record_id"] in settled_ids:
            continue
        k = parse_time(s.get("kickoff_utc"))
        if k and k + after_kickoff <= now:
            groups.setdefault(s["selection_id"].rsplit(":", 1)[0], []).append(s)
    if not groups:
        return None
    pack_id = "S-" + now.strftime("%Y%m%d-%H%M%S")
    entries, lines = {}, []
    for n, (key, rs) in enumerate(sorted(groups.items(), key=lambda kv: kv[1][0]["kickoff_utc"]), 1):
        s0 = rs[0]
        outcomes = ["1", "X", "2"] if s0["market"] == THREE_WAY else ["1", "2"]
        code = f"S{n}"
        entries[code] = {"selection_record_ids": [r["selection_record_id"] for r in rs]}
        names = s0["event_name"].split(" v ")
        order = "1 / X / 2" if len(outcomes) == 3 else f"1 = {names[0]} / 2 = {names[-1]}"
        sources = sorted({r["benchmark_source"] for r in rs if r.get("benchmark_source")}) or ["any listed source"]
        lines.append(f"{code} | {s0['sport']} | {s0['competition']} | {s0['kickoff_utc']} | {s0['event_name']} | "
                     f"{MARKETS[s0['market']]['settlement']} | order: {order} | closing source: {', '.join(sources)}")
    text = (f"PREDICTBOT SETTLEMENT PACK {pack_id} (created {utc(now)}, {len(entries)} fixtures)\n\n"
            "For each finished fixture give the final result for the stated settlement, and the CLOSING prices for the "
            "same market from the same source, read as close to kickoff as possible. Never invent results or prices. "
            "Unknown = NONE.\nResult = the winning position in the line's order (1, X or 2), or VOID.\n\n"
            "Reply with ONLY these lines:\n"
            "[code] | [result] | [closing source] | [page URL] | [closing time UTC, YYYY-MM-DDTHH:MMZ] | [closing prices in order, separated by \" / \"]\n"
            "[code] | [result] | NONE\n[code] | NONE | [reason]\n\nFIXTURES\n" + "\n".join(lines))
    return {"pack_id": pack_id, "kind": "settle", "created_utc": utc(now), "entries": entries, "text": text}


# ---------------------------------------------------------------- reporting

MIN_CLV_GROUP = 10    # closing prices a competition needs before its mean CLV is shown


FRESHNESS_REVIEW = 150
FRESHNESS_WORDS = re.compile(r"more than 6h apart|more than 2h apart|benchmark book")


def watch_reason(sel: dict) -> str:
    """Why a WATCH selection is not a PICK: the edge is short, or the edge is
    there and a caution holds it back (named, numbers generalised so that
    'benchmark book 99.5%' and 'benchmark book 98.7%' are one group)."""
    try:
        short = float(sel.get("edge_pct") or 0) < PICK_EDGE
    except ValueError:
        short = True
    flags = [re.sub(r"\d+(\.\d+)?%", "N%", f.strip()) for f in (sel.get("caution_flags") or "").split(";") if f.strip()]
    if short:
        return "edge short of +3%" + (", with caution" if flags else ", no caution")
    return "edge there, caution only: " + ("; ".join(flags) if flags else "(none recorded)")


LEAD_BANDS = ((2, "under 2h"), (6, "2-6h"), (12, "6-12h"), (24, "12-24h"))
VOLUME_RE = re.compile(r"volume \$([\d,]+)")
VOLUME_BANDS = ((1, "$0"), (1000, "under $1k"), (5000, "$1k-5k"), (25000, "$5k-25k"))


def lead_band(sel: dict) -> str:
    """Hours from pricing to kickoff, banded. Sorted by the band's order."""
    kick, priced = parse_time(sel.get("kickoff_utc")), parse_time(sel.get("priced_at_utc"))
    if not kick or not priced:
        return "9 unknown"
    hours = (kick - priced).total_seconds() / 3600
    if hours < 0:
        return "8 after kickoff"
    for i, (hi, label) in enumerate(LEAD_BANDS):
        if hours < hi:
            return f"{i} {label}"
    return f"{len(LEAD_BANDS)} over 24h"


def volume_band(sel: dict) -> str | None:
    """Traded volume of the Polymarket market a selection was priced from
    (read from the quote note), banded; None for other sources."""
    if (sel.get("benchmark_source") or "") != "polymarket":
        return None
    m = VOLUME_RE.search(sel.get("research_note") or "")
    if not m:
        return "9 unknown"
    v = float(m.group(1).replace(",", ""))
    for i, (hi, label) in enumerate(VOLUME_BANDS):
        if v < hi:
            return f"{i} {label}"
    return f"{len(VOLUME_BANDS)} $25k+"


HOUR_BANDS = 4   # hours per band of the pricing time


def hour_band(sel: dict) -> str:
    t = parse_time(sel.get("priced_at_utc"))
    if not t:
        return "9 unknown"
    i = t.hour // HOUR_BANDS
    return f"{i} {i * HOUR_BANDS:02d}-{i * HOUR_BANDS + HOUR_BANDS - 1:02d} UTC"


def sight_band(sel: dict, first_sight: dict | None) -> str | None:
    """'first walk' when the Bet9ja capture a selection was priced from was
    the first walk to list the game, 'later walk' otherwise; None when the
    walks on file do not cover the game (older than the window)."""
    if not first_sight or sel["selection_record_id"] not in first_sight:
        return None
    return "0 first walk" if first_sight[sel["selection_record_id"]] else "1 later walk"


def outcome_role(sel: dict, fair_prob: float) -> str:
    """home / draw / away on a three-way market; favourite / underdog on a
    two-way one, judged by the closing fair probability."""
    if sel.get("market") == THREE_WAY:
        return ["home", "draw", "away"][int(sel.get("selection_index") or 0)]
    return "favourite" if fair_prob >= 0.5 else "underdog"


def odds_band(o: float) -> str:
    for hi, label in ((1.5, "<1.50"), (2.0, "1.50-1.99"), (3.0, "2.00-2.99"), (5.0, "3.00-4.99")):
        if o < hi:
            return label
    return "5.00+"


def event_forecasts(selections: list[dict], settlements: list[dict]) -> list[dict]:
    """One forecast per settled event: the first complete priced set of
    outcomes (PICK, PM_PAPER and WATCH alike) and the result. The cautious
    de-vig probabilities do not sum to 1, so they are normalised here to form
    a distribution. The Bet9ja baseline is Bet9ja's own prices, de-vigged
    proportionally. Events with a VOID or without exactly one winner are
    left out."""
    st = {s["selection_record_id"]: s["result"] for s in settlements}
    groups = {}
    for s in selections:
        if s["tier"] in PRICED_TIERS:
            groups.setdefault((s["selection_id"].rsplit(":", 1)[0], s["priced_at_utc"], s.get("benchmark_source", "")),
                              []).append(s)
    out, seen = [], set()
    for (event, priced, source), rows in sorted(groups.items(), key=lambda kv: kv[0][1]):
        if event in seen:
            continue
        n = 3 if rows[0]["market"] == THREE_WAY else 2
        by_idx = {int(r["selection_index"]): r for r in rows if str(r.get("selection_index", "")).isdigit()}
        if sorted(by_idx) != list(range(n)) or any(r["selection_record_id"] not in st for r in by_idx.values()):
            continue
        results = [st[by_idx[i]["selection_record_id"]] for i in range(n)]
        if "VOID" in results or results.count("WIN") != 1:
            continue
        seen.add(event)
        raw = [float(by_idx[i]["fair_prob"]) if by_idx[i].get("fair_prob") else 1 / float(by_idx[i]["fair_odds"])
               for i in range(n)]
        probs = [x / sum(raw) for x in raw]
        try:
            b9 = devig_prop([float(x) for x in by_idx[0]["market_odds"].split("/")])
            b9 = b9 if len(b9) == n else None
        except (ValueError, ZeroDivisionError):
            b9 = None
        out.append({"event": event, "source": canonical_source(source), "sport": rows[0]["sport"],
                    "probs": probs, "bet9ja_probs": b9, "winner": results.index("WIN")})
    return out


def _scores(forecasts: list[dict], key: str) -> dict:
    """Multi-outcome Brier score and log loss per event, with standard errors
    taken across events (outcomes of one match are not independent)."""
    rows = [f for f in forecasts if f.get(key)]
    if not rows:
        return {"events": 0, "brier": None, "brier_se": None, "log_loss": None, "log_loss_se": None}
    briers = [sum((p - (1 if i == f["winner"] else 0)) ** 2 for i, p in enumerate(f[key])) for f in rows]
    logs = [-math.log(max(f[key][f["winner"]], 1e-12)) for f in rows]
    se = (lambda xs: statistics.stdev(xs) / math.sqrt(len(xs)) if len(xs) > 1 else None)
    return {"events": len(rows), "brier": statistics.fmean(briers), "brier_se": se(briers),
            "log_loss": statistics.fmean(logs), "log_loss_se": se(logs)}


def probability_metrics(selections: list[dict], settlements: list[dict]) -> dict:
    """Forecast quality of the benchmark probabilities, against Bet9ja's own
    prices on the same events, plus a calibration table (outcome level)."""
    fc = event_forecasts(selections, settlements)
    bins = {}
    for f in fc:
        for i, p in enumerate(f["probs"]):
            b = min(int(p * 10), 9)
            bins.setdefault(b, []).append((p, 1 if i == f["winner"] else 0))
    calibration = [{"bin": f"{b / 10:.1f}-{(b + 1) / 10:.1f}", "n": len(v),
                    "mean_forecast": statistics.fmean(p for p, _ in v), "observed": statistics.fmean(y for _, y in v)}
                   for b, v in sorted(bins.items())]
    by_source = {}
    for f in fc:
        by_source.setdefault(f["source"], []).append(f)
    return {"benchmark": _scores(fc, "probs"),
            "bet9ja_same_events": _scores([f for f in fc if f["bet9ja_probs"]], "bet9ja_probs"),
            "benchmark_same_events": _scores([f for f in fc if f["bet9ja_probs"]], "probs"),
            "by_source": {k: _scores(v, "probs") for k, v in sorted(by_source.items())},
            "calibration": calibration}


def performance(selections: list[dict], settlements: list[dict], closings: list[dict],
                bets: list[dict] | None = None, first_sight: dict | None = None, promotions: dict | None = None) -> dict:
    """Aggregate CLV, ROI, win rate and sample sizes, separately by tier, and
    PICKs by sport / market / odds band / benchmark source. Unit-stake ROI is
    used for every tier so PICK and WATCH are comparable; the notional-stake
    ROI applies to PICKs only (PCBF step 5)."""
    st = {s["selection_record_id"]: s for s in settlements}
    cl = {c["selection_record_id"]: c for c in closings if not seeded_close(c) and not cancelled_close(c)}
    by_id = {s["selection_record_id"]: s for s in selections}

    def summarise(rows, closes=None):
        closes = cl if closes is None else closes
        settled = [r for r in rows if r["selection_record_id"] in st]
        decided = [r for r in settled if st[r["selection_record_id"]]["result"] in ("WIN", "LOSE")]
        clvs = [float(closes[r["selection_record_id"]]["clv_pct"]) for r in rows if r["selection_record_id"] in closes]
        wins = [r for r in decided if st[r["selection_record_id"]]["result"] == "WIN"]
        unit_pnl = sum(float(r["bookmaker_odds"]) - 1 for r in wins) - (len(decided) - len(wins))
        return {
            "n": len(rows), "settled": len(settled), "with_clv": len(clvs),
            "mean_clv": statistics.fmean(clvs) if clvs else None,
            "median_clv": statistics.median(clvs) if clvs else None,
            "positive_clv": sum(1 for c in clvs if c > 0), "negative_clv": sum(1 for c in clvs if c < 0),
            "win_rate": len(wins) / len(decided) if decided else None,
            "unit_roi": unit_pnl / len(decided) if decided else None,
        }

    priced = [s for s in selections if s["tier"] in PRICED_TIERS]
    out = {"by_tier": {t: summarise([s for s in selections if s["tier"] == t])
                       for t in ("PICK", "PM_PAPER", "WATCH", "RESEARCH", "REJECTED")}}
    # Operator, 5 Dec 2026: selections promoted to PICK by an automatic
    # recheck before kickoff, judged on their own at the rechecked price
    # (CLV against the same close), each counted once at its first promotion.
    promoted, pcl = [], {}
    for rid, rc in (promotions or {}).items():
        s = by_id.get(rid)
        if not s or s["tier"] == "PICK" or rc["rechecked_at_utc"] >= (s.get("kickoff_utc") or "9"):
            continue
        promoted.append({**s, "bookmaker_odds": rc["rechecked_odds"]})
        try:
            pcl[rid] = {"clv_pct": f"{float(rc['rechecked_odds']) / float(cl[rid]['closing_fair_odds']) - 1:.4f}"}
        except (KeyError, ValueError, ZeroDivisionError):
            pass
    out["by_tier"]["PICK, rechecked"] = summarise(promoted, pcl)
    picks = [s for s in priced if s["tier"] == "PICK"]
    notional = [(float(s["stake_notional"]), float(st[s["selection_record_id"]]["return_amount"]))
                for s in picks if s["selection_record_id"] in st and s.get("stake_notional")]
    staked = sum(a for a, _ in notional)
    out["pick_notional_roi"] = (sum(b for _, b in notional) - staked) / staked if staked else None
    for dim, fn in (("sport", lambda s: s["sport"]), ("market", lambda s: s["market"]),
                    ("odds_band", lambda s: odds_band(float(s["bookmaker_odds"]))),
                    ("benchmark_source", lambda s: s.get("benchmark_source") or "?"),
                    # Operator, 31 Oct 2026: does an edge found long before kickoff
                    # hold up as well as one found close to it?
                    ("lead_time", lambda s: lead_band(s)),
                    # ...and is a Polymarket price from a thin market worth less?
                    ("polymarket_volume", lambda s: volume_band(s)),
                    # Operator, 7 Nov 2026: is Bet9ja looser at some hours of the day
                    # (UTC; Lagos is UTC+1), and is its first price for a game
                    # (the walk that first saw it) looser than later ones?
                    ("hour_of_day", lambda s: hour_band(s)),
                    ("first_sight", lambda s: sight_band(s, first_sight))):
        groups = {}
        for s in priced:
            band = fn(s)
            if band is None:
                continue
            groups.setdefault((s["tier"], band), []).append(s)
        out[f"by_{dim}"] = {f"{t} | {k}": summarise(v) for (t, k), v in sorted(groups.items())}
    # WATCH split by why it is not a PICK (operator, 28 Oct 2026): the edge
    # short of +3%, or the edge there and a caution holding it back, by
    # caution. A caution group that stays positive is evidence for relaxing
    # that rule; one that stays negative shows the caution is doing its job.
    reasons = {}
    for s in priced:
        if s["tier"] == "WATCH":
            reasons.setdefault(watch_reason(s), []).append(s)
    out["by_watch_reason"] = {k: summarise(v) for k, v in sorted(reasons.items())}
    # Review point for the freshness cautions (operator, 31 Oct 2026): the
    # rows where the edge was there and only the 6h / 2h freshness cautions
    # (and the under-100% book note) held it back, all together. The 6h and
    # 2h limits are reconsidered at FRESHNESS_REVIEW settled if CLV is still
    # positive on about 70% of them.
    fresh = [s for s in priced if s["tier"] == "WATCH" and watch_reason(s).startswith("edge there")
             and all(FRESHNESS_WORDS.search(f) for f in (s.get("caution_flags") or "").split(";") if f.strip())]
    out["freshness_review"] = {**summarise(fresh), "needed": FRESHNESS_REVIEW}
    # Overround skew (operator, 31 Oct 2026): where Bet9ja puts its margin.
    # For each selection with a closing price, Bet9ja's raw implied
    # probability less the market's fair closing probability, in points,
    # by outcome role (home / draw / away on 1X2; favourite / underdog on
    # two-way markets, by the closing price) overall and per competition.
    # A role with a small or negative skew is where Bet9ja prices tightly;
    # a large one is where its margin sits.
    skew_rows = {}
    for s in priced:
        c = cl.get(s["selection_record_id"])
        if not c:
            continue
        try:
            b, f = 1 / float(s["bookmaker_odds"]), 1 / float(c["closing_fair_odds"])
        except (TypeError, ValueError, ZeroDivisionError):
            continue
        role = outcome_role(s, f)
        comp = f"{s['sport']} | {s.get('competition') or '?'}"
        for key in (("all", role), (comp, role)):
            skew_rows.setdefault(key, []).append((b, f, float(c["clv_pct"])))

    def skew(v):
        return {"n": len(v), "bet9ja_implied": sum(b for b, _, _ in v) / len(v), "fair": sum(f for _, f, _ in v) / len(v),
                "margin_points": sum(b - f for b, f, _ in v) / len(v), "mean_clv": sum(x for _, _, x in v) / len(v),
                "median_clv": statistics.median(x for _, _, x in v)}
    out["overround_skew"] = {"overall": {role: skew(v) for (comp, role), v in sorted(skew_rows.items()) if comp == "all"},
                             "by_competition": {f"{comp} | {role}": skew(v) for (comp, role), v in sorted(skew_rows.items())
                                                if comp != "all" and len(v) >= MIN_CLV_GROUP}}
    # Where Bet9ja is soft: competitions (all priced tiers together) with
    # enough closing prices to mean something, best mean CLV first.
    comps = {}
    for s in priced:
        comps.setdefault(f"{s['sport']} | {s.get('competition') or '?'}", []).append(s)
    by_comp = {k: summarise(v) for k, v in comps.items()}
    out["by_competition"] = dict(sorted(((k, v) for k, v in by_comp.items() if v["with_clv"] >= MIN_CLV_GROUP),
                                        key=lambda kv: -kv[1]["mean_clv"]))
    # Every selection with a closing price, best CLV first: the games where
    # Bet9ja's price beat the market's final opinion.
    rows = []
    for s in priced:
        c = cl.get(s["selection_record_id"])
        if not c:
            continue
        r = st.get(s["selection_record_id"])
        rows.append({"kickoff_utc": s.get("kickoff_utc") or "", "sport": s["sport"], "competition": s.get("competition") or "",
                     "event_name": s.get("event_name") or "", "selection": s.get("selection") or "", "tier": s["tier"],
                     "bookmaker_odds": s["bookmaker_odds"], "closing_fair_odds": c["closing_fair_odds"],
                     "closing_odds": c.get("closing_odds") or "", "clv_pct": float(c["clv_pct"]), "snapshot_label": c.get("snapshot_label", "closing price"),
                     "source": c.get("source") or s.get("benchmark_source") or "", "result": r["result"] if r else ""})
    out["clv_rows"] = sorted(rows, key=lambda r: -r["clv_pct"])
    # Inputs to the written evidence review. Nothing unlocks automatically.
    p = out["by_tier"]["PICK"]
    out["gate"] = {
        "settled_picks": p["settled"], "needed": GATE_PICKS,
        "mean_clv_positive": (p["mean_clv"] or 0) > 0, "roi_positive": (out["pick_notional_roi"] or 0) > 0,
        "true_closes": sum(1 for c in closings if c.get("snapshot_label", "closing price") == "closing price"),
        "snapshots": sum(1 for c in closings if c.get("snapshot_label", "closing price") != "closing price"),
    }
    # actual bets: stake-weighted ROI on settled bets
    bets = bets or []
    real = [(float(b["stake"]), float(b["bookmaker_odds"]), st[b["selection_record_id"]]["result"])
            for b in bets if b["selection_record_id"] in st]
    real_staked = sum(s for s, _, _ in real)
    real_return = sum(s * o if r == "WIN" else (s if r == "VOID" else 0) for s, o, r in real)
    out["bets"] = {"n": len(bets), "settled": len(real), "staked": real_staked,
                   "stake_weighted_roi": (real_return - real_staked) / real_staked if real_staked else None}
    return out


# ------------------------------------------------------- legacy ledger rows

PRICES_IN_NOTE = re.compile(r"(\d+(?:\.\d+)?(?:\s*/\s*\d+(?:\.\d+)?){1,2})")


def from_pcbf_row(row: dict, now: datetime) -> tuple[dict, dict]:
    """Convert one PCBF Mini ledger row (v1.3, or v1.4 with market,
    selection_index, benchmark_source and benchmark_odds columns) into
    (capture record, selection record). The app recomputes the edge and tier
    itself from the full benchmark market; the chat's own tier is kept in the
    note for comparison. Without a recoverable market the row is REJECTED."""
    sel_text = row.get("selection", "")
    if row.get("market") in MARKETS:
        market = row["market"]
    else:
        three_way = "3-way" in sel_text or row.get("sport") == "soccer"
        market = THREE_WAY if three_way else ("MONEYLINE_INC_OT" if "OT" in sel_text else "MATCH_WINNER")
    n = MARKETS[market]["outcomes"]
    if str(row.get("selection_index", "")).strip().isdigit() and int(row["selection_index"]) < n:
        idx = int(row["selection_index"])
    else:
        idx = 0 if "(home" in sel_text else (n - 1 if "(away" in sel_text else (1 if sel_text.lower().startswith("draw") else 0))
    # v1.4 rows also key on game, selection and benchmark time, so a chat that
    # restarts its record numbering cannot hide a new row behind an old ID.
    key = [row["record_id"]] + ([row.get("game", ""), sel_text, row.get("benchmark_time", "")] if row.get("market") else [])
    event_id = f"pcbf:{row['record_id']}" if len(key) == 1 else "pcbf:" + stable_id("ev", *key)[3:]
    chat_tier = (row.get("tier") or "").strip().upper()
    cap = {
        "capture_id": stable_id("cap", "pcbf-ledger", *key),
        "captured_at_utc": utc(parse_time(row.get("bet9ja_captured_utc") or row.get("benchmark_time"))) or utc(now),
        "source": "bet9ja (from PCBF ledger)",
        "source_url": "", "sport": row.get("sport", ""), "competition": row.get("competition", ""),
        "event_id": event_id, "event_name": row.get("game", ""), "kickoff_utc": utc(parse_time(row.get("kickoff_utc"))),
        "market": market, "selection_id": f"{event_id}:{market}:{idx}", "selection": sel_text,
        "odds_decimal": f"{float(row['bet9ja_odds']):.2f}", "raw_payload_hash": "pcbf-ledger-row",
        "market_key": "", "market_outcomes": "", "market_odds": row.get("bet9ja_market_odds", ""),
        "selection_index": str(idx), "country": "", "kickoff_basis": "from PCBF ledger", "capture_file": "pcbf-ledger.csv",
    }
    bench = None
    if row.get("benchmark_odds"):
        bench = parse_prices(row["benchmark_odds"].replace("/", " / "), n)
    elif not row.get("market"):           # v1.3 rows had no benchmark_odds column: prices sat in the note
        m = PRICES_IN_NOTE.search(row.get("note", ""))
        if m:
            bench = parse_prices(m.group(1).replace("/", " / "), n)
    note = "; ".join(x for x in (row.get("note", ""), f"chat said {chat_tier}" if chat_tier else "") if x)
    base = {"selection_record_id": stable_id("sel", "pcbf-ledger", *key),
            "capture_id": cap["capture_id"], "priced_at_utc": utc(now),
            "benchmark_timestamp_utc": utc(parse_time(row.get("benchmark_time"))),
            "selection_id": cap["selection_id"], "event_name": cap["event_name"], "sport": cap["sport"],
            "competition": cap["competition"], "kickoff_utc": cap["kickoff_utc"], "market": market,
            "selection": sel_text, "selection_index": str(idx), "bookmaker_odds": cap["odds_decimal"],
            "market_odds": cap["market_odds"], "benchmark_url": row.get("benchmark_url", ""), "research_note": note,
            "pack_id": "", "origin": f"pcbf-ledger {row['record_id']}", "price_basis": "quoted by chat",
            "benchmark_bookmakers": row.get("benchmark_bookmakers", ""), "app_version": APP_VERSION}
    if chat_tier == "REJECTED" or (bench and book_problem(bench)):
        # The chat failed a data check the ledger cannot re-run, or the prices
        # themselves are impossible: logged as REJECTED, never priced.
        reason = ("chat: " + (row.get("cautions") or row.get("note") or "data check failed").strip()
                  if chat_tier == "REJECTED" else book_problem(bench))
        rec = {**base, "benchmark_source": "", "benchmark_odds": "", "fair_odds": "", "edge_pct": "",
               "tier": "REJECTED", "validation_status": "INVALID", "rejection_reason": reason[:500],
               "caution_flags": "", "stake_notional": ""}
        return cap, rec
    if not bench:
        research = chat_tier == "RESEARCH"
        rec = {**base, "benchmark_source": "", "benchmark_odds": "", "fair_odds": "" if research else row.get("fair_odds", ""),
               "edge_pct": "" if research else row.get("edge", ""), "tier": "RESEARCH" if research else "REJECTED",
               "validation_status": "NO_BENCHMARK" if research else "INVALID",
               "rejection_reason": ("no benchmark: " + (row.get("note") or "chat found none")) if research
               else "benchmark market not recorded: edge cannot be recomputed",
               "caution_flags": "", "stake_notional": ""}
        return cap, rec
    if row.get("market") and row.get("benchmark_url") and not benchmark_host_ok(row["benchmark_url"]):
        site = re.sub(r"^https?://(www\.)?", "", row["benchmark_url"]).split("/")[0]
        rec = {**base, "benchmark_source": "", "benchmark_odds": "", "fair_odds": "", "edge_pct": "", "tier": "RESEARCH",
               "validation_status": "NO_BENCHMARK", "caution_flags": "", "stake_notional": "",
               "rejection_reason": f"no benchmark: page {site} is not {HOSTS_TEXT}"}
        return cap, rec
    fair, e = edge(float(row["bet9ja_odds"]), bench, idx)
    url = row.get("benchmark_url", "").lower()
    source = canonical_source(row.get("benchmark_source") or next((s for s in BENCHMARK_SOURCES if s in url), "unknown"))
    ts, kickoff = parse_time(row.get("benchmark_time")), parse_time(row.get("kickoff_utc"))
    cautions = []
    if ts and row.get("date") and utc(ts)[:10] != row["date"]:
        cautions.append("STALE: benchmark not from the pricing day")
    if ts and kickoff and ts >= kickoff:
        cautions.append("benchmark after kickoff")
    check, check_note = settlement_check(source, row.get("sport", ""), market)
    if check == "unconfirmed":
        cautions.append(check_note)
    if source == "polymarket":
        cautions.append("polymarket price is not a verified bid/ask midpoint (quoted by chat, no order-book evidence)")
    tier = tier_for(e, cautions)
    rec = {**base, "benchmark_source": source, "benchmark_odds": "/".join(f"{p:.3f}" for p in bench),
           "fair_odds": f"{fair:.3f}", "edge_pct": f"{e:.4f}", "tier": tier, "validation_status": "VALID",
           "rejection_reason": "", "caution_flags": "; ".join(cautions), "settlement_check": check,
           "fair_prob": f"{fair_probability(bench, idx):.4f}", "min_odds": f"{min_odds(fair_probability(bench, idx)):.2f}",
           "stake_notional": str(NOTIONAL_STAKE) if tier == "PICK" else ""}
    return cap, rec

