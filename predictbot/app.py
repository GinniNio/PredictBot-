"""PredictBot local interface: a thin layer over workflow.py.

    python predictbot/app.py "C:\\Users\\you\\OneDrive\\PredictBot"

Opens http://localhost:8000. The data folder is the first argument, else the
PREDICTBOT_DATA environment variable, else ~/OneDrive/PredictBot when OneDrive
exists, else ~/PredictBotData. New capture files in ~/Downloads are copied
into the data folder's captures/ and priced whenever Opportunities loads.

Two laptops share the data folder through OneDrive, one at a time. Only one
copy of the app can run per laptop (it holds port 8000). The synced session
marker is a warning: if the other laptop did not close cleanly, writes stay
blocked until the handover is confirmed on the Pending page.

Informational only: it never places a wager. Stdlib only.
"""

from __future__ import annotations

import html
import json
from decimal import Decimal
import os
import re
import socket
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import feeds  # noqa: E402
import odds_sources  # noqa: E402
import betting  # noqa: E402
import pcbf  # noqa: E402
import schemas  # noqa: E402
import tickets  # noqa: E402
import workflow  # noqa: E402
import storage  # noqa: E402
from storage import DataFolder, InvalidRecord  # noqa: E402

PORT = 8000
DOWNLOADS = Path.home() / "Downloads"
e = html.escape


def data_root() -> Path:
    if len(sys.argv) > 1:
        return Path(sys.argv[1]).expanduser()
    if os.environ.get("PREDICTBOT_DATA"):
        return Path(os.environ["PREDICTBOT_DATA"]).expanduser()
    onedrive = Path(os.environ.get("OneDrive", Path.home() / "OneDrive"))
    return onedrive / "PredictBot" if onedrive.exists() else Path.home() / "PredictBotData"


DF: DataFolder | None = None
SERVER = None
# One request at a time: pages write records, and two overlapping loads
# must not both append the same new rows.
LOCK = threading.Lock()


def now() -> datetime:
    return datetime.now(timezone.utc)


def pct(x, digits=1):
    return "" if x is None else f"{x * 100:+.{digits}f}%"


def num(x, digits=2):
    return "" if x is None else f"{x:,.{digits}f}"


def table(headers, rows, cls=""):
    head = "".join(f"<th>{e(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<div class='tw'><table class='{cls}'><tr>{head}</tr>{body}</table></div>"


# -------------------------------------------------------------------- pages

def blocked() -> str | None:
    return DF.write_block()


def form_button(action, label, fields=None, cls=""):
    hidden = "".join(f"<input type='hidden' name='{e(k)}' value='{e(v)}'>" for k, v in (fields or {}).items())
    return f"<form method='post' action='{action}' class='inline {cls}'>{hidden}<button>{e(label)}</button></form>"


def walk_now_note(t) -> str:
    w = walk_now_status(t)
    if not w["walk_now_requested_utc"]:
        return ("<p class='dim'>Walk now, then stake: both walkers run at once (Bet9ja first, then the OddsPortal search), "
                "so the shortlist is priced minutes before you stake instead of hours. Far-out prices carry the edge; "
                "most of it is gone within a few hours (Performance, Price durability).</p>")
    mins = int((t - WALK_NOW["at"]).total_seconds() // 60)
    bet9ja = (f"{w['bet9ja_files_since_request']} Bet9ja sport files landed (last {e(w['bet9ja_last_file_utc'][11:16])} UTC)"
              if w["bet9ja_files_since_request"] else "waiting for the Bet9ja walker")
    odds = "odds walker cleared to start" if w["odds_walk_ready"] else "odds walker waits for the Bet9ja run to finish"
    return f"<p class='dim'><b>Walk requested {e(w['walk_now_requested_utc'][11:16])} UTC</b> ({mins} min ago): {bet9ja}; {odds}.</p>"


def review_banner() -> str:
    r = workflow.latest_review(DF)
    if not r:
        return ("<div class='gate'>Real money: <b>LOCKED</b>. No written evidence review yet; it is the only way to "
                "change this (Performance page). The app never places bets.</div>")
    pm = "Polymarket PICKs allowed" if r.get("polymarket_picks_allowed") == "yes" else "Polymarket stays PM_PAPER"
    cls = "UNLOCKED" if r["decision"] == "allow small real stakes" else ""
    return (f"<div class='gate {cls}'>Latest evidence review {e(r['reviewed_at_utc'])}: <b>{e(r['decision'])}</b>; "
            f"{pm}. The app never places bets.</div>")


LAST_RESULTS: dict = {}   # the last automatic results pass, shown on Pending
AUTO_EVERY = 600          # seconds between automatic updates while the app runs
LAST_AUTO: dict = {}      # {"at": datetime, "message": str} from the last automatic update
UPDATE_LOCK = threading.Lock()   # one update at a time; pages render meanwhile from SNAPSHOT
SNAPSHOT: dict = {}       # {"status": workflow.day_status(...), "at": datetime} from the last update
PREPARED: dict = {}       # network results of the fetch phase, handed to the locked phase of the same update


WAKE = threading.Event()  # a walker delivered a capture: price soon, once for the whole batch
UPLOAD_SETTLE = 20        # seconds to wait for the rest of a walker's batch (14 sports arrive one by one)


def auto_update_loop(stop: threading.Event) -> None:
    """Every AUTO_EVERY seconds the full update (import Downloads, fetch the
    feeds, link tickets, settle results, price). Between those, a walker
    upload wakes the loop for a light update (pricing only) after the batch
    has settled, so fourteen uploads cost one pricing run, not fourteen."""
    last_full = None
    while not stop.is_set():
        if last_full is None:                       # first update right at startup
            woke = False
        else:
            due = max(0.0, AUTO_EVERY - (time.monotonic() - last_full))
            woke = WAKE.wait(timeout=due)
        if stop.is_set():
            return
        if woke:
            if stop.wait(UPLOAD_SETTLE):
                return
            WAKE.clear()
        full = last_full is None or time.monotonic() - last_full >= AUTO_EVERY
        run_update(light=not full)
        if full:
            last_full = time.monotonic()


def run_update(light: bool = False) -> str:
    """One update, its note kept for the pages (they never run the update
    themselves: reading hundreds of captures off OneDrive can take minutes,
    and a page load must not wait on that)."""
    try:
        LAST_AUTO.update(at=now(), message=update_now(light=light))
    except Exception as exc:  # keep the loop alive; the next page load shows the error
        LAST_AUTO.update(at=now(), message=f"automatic update failed: {type(exc).__name__}: {exc}")
        import traceback   # 15 Nov 2026: "OSError: [Errno 22] Invalid argument" with no trace was unplaceable
        print(f"update {pcbf.utc(now())[11:16]} UTC failed: {type(exc).__name__}: {exc}\n"
              + "".join(traceback.format_tb(exc.__traceback__)[-4:]).rstrip())
    return LAST_AUTO["message"]


EMPTY_STATUS = {"loaded": {"files": [], "duplicates": [], "accepted": [], "rejected": []}, "rows": [], "quotes": []}


def current_status() -> dict:
    """The day's fixture picture from the last update (pages render from
    this instead of re-reading every capture); empty until the first update
    has finished, so a page never does that work itself."""
    return SNAPSHOT["status"] if SNAPSHOT else EMPTY_STATUS


def timed(label: str, steps: list, fn):
    """Run fn, noting how long it took (printed per update on the console)."""
    t0 = time.perf_counter()
    try:
        return fn()
    finally:
        steps.append(f"{label} {time.perf_counter() - t0:.1f}s")


WALK_NOW = {"at": None}           # the operator asked for a fresh walk before staking (operator, 31 Oct 2026)
WALK_NOW_WAIT = timedelta(minutes=30)   # the odds walker starts when the Bet9ja run has landed, or after this long
WALK_NOW_QUIET = timedelta(minutes=3)   # a Bet9ja run counts as landed when no sport file has arrived for this long


WALK_NOW_FILE = "walk-now.json"       # in the data folder, so a restart of the app keeps the request and its progress


def _walk_now_load():
    if "loaded" in WALK_NOW:
        return
    WALK_NOW["loaded"] = True
    try:
        data = json.loads((DF.root / WALK_NOW_FILE).read_text(encoding="utf-8"))
        WALK_NOW["at"] = pcbf.parse_time(data.get("at"))
        WALK_NOW["landed"] = [x for x in (pcbf.parse_time(v) for v in data.get("landed") or []) if x]
    except (OSError, ValueError, AttributeError):
        pass


def _walk_now_save():
    try:
        (DF.root / WALK_NOW_FILE).write_text(json.dumps({"at": pcbf.utc(WALK_NOW["at"]) if WALK_NOW.get("at") else "",
                                                          "landed": [pcbf.utc(x) for x in WALK_NOW.get("landed") or []][-100:]}),
                                             encoding="utf-8")
    except OSError:
        pass                              # a read-only viewer cannot save it; the request still works for this run


def walk_now_status(t: datetime) -> dict:
    _walk_now_load()
    """What the walkers read from /walker-targets.json about a walk request:
    when it was made, how many Bet9ja sport files have arrived since and
    when the last did, and whether the odds walker should start now (the
    Bet9ja run has gone quiet, or the wait is up)."""
    at = WALK_NOW["at"]
    if not at:
        return {"walk_now_requested_utc": "", "bet9ja_files_since_request": 0, "bet9ja_last_file_utc": "", "odds_walk_ready": False}
    # Sport files the Bet9ja walker has sent since the request, noted as they
    # arrive (31 Oct 2026: listing the captures folder on OneDrive took 5 to
    # 18 s a poll while an update was reading it).
    landed = [x for x in WALK_NOW.get("landed") or [] if x >= at]
    last = max(landed) if landed else None
    quiet = last is not None and t - last >= WALK_NOW_QUIET
    return {"walk_now_requested_utc": pcbf.utc(at), "bet9ja_files_since_request": len(landed),
            "bet9ja_last_file_utc": pcbf.utc(last) if last else "", "odds_walk_ready": quiet or t - at >= WALK_NOW_WAIT}


def accept_walk(raw: bytes) -> dict:
    """A walk sent by the odds walker over localhost, instead of a file in
    Downloads. Stored byte-for-byte like an imported capture, then priced."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise InvalidRecord("not valid JSON")
    schema = data.get("schema_version") if isinstance(data, dict) else None
    if schema == "public-odds-capture-walk.v1":
        stamp = (data.get("completed_at_utc") or pcbf.utc(now())).replace(":", "-").replace(".", "-")
        kind = {"results": "-results", "search": "-search"}.get(data.get("mode") or "", "")
        name = f"public-odds-walk-{data.get('source_key') or 'unknown'}{kind}-{stamp}.json"
    elif isinstance(schema, str) and schema.startswith("bet9ja-allsports-sport-walk"):
        stamp = (data.get("captured_at_utc") or pcbf.utc(now())).replace(":", "-").replace(".", "-")
        sport = re.sub(r"[^a-z0-9_-]", "", str(data.get("sport") or "unknown").lower())
        name = f"bet9ja-allsports-walk-{sport}-{stamp}.json"
    else:
        raise InvalidRecord("not a public-odds-capture-walk.v1 or bet9ja-allsports-sport-walk file")
    if blocked():
        raise InvalidRecord("data folder is read-only: " + blocked())
    path = DF.save_capture(name, raw)
    if name.startswith("bet9ja-allsports-walk-"):
        _walk_now_load()
        WALK_NOW.setdefault("landed", []).append(now())     # the walk request's progress, without listing the folder
        if WALK_NOW.get("at"):
            _walk_now_save()
    WAKE.set()                        # priced by the update loop once the batch has settled
    return {"saved": path.name, "message": f"saved; priced within about {UPLOAD_SETTLE + 30} s with the rest of this batch"}


def update_now(light: bool = False) -> str:
    """Import new captures and price them; one at a time, and the fixture
    picture the pages show is refreshed afterwards. `light` (a walker just
    delivered a capture) prices and refreshes only: the feeds, tickets and
    results wait for the timer."""
    steps, t0 = [], time.perf_counter()
    merged = auto_merge_conflicts()
    fetched = None if light or blocked() else _fetch_feeds(steps)   # network first, outside the lock
    with UPDATE_LOCK:
        prepared = PREPARED.get("results")
        try:
            return _update_now(steps, light, fetched, merged)
        finally:
            status = timed("picture", steps, lambda: workflow.day_status(DF, now(), [DOWNLOADS]))
            # The results targets change only when games finish: a light update
            # (a walker's batch) keeps the last list; a full one rebuilds it from
            # the matches its fetch phase already made.
            prev = (SNAPSHOT.get("targets") or {}).get("results") if light else None
            targets = timed("targets", steps, lambda: workflow.walker_targets(DF, now(), status, prepared, prev))
            SNAPSHOT.update(status=status, targets=targets, at=now())
            print(f"update {pcbf.utc(now())[11:16]} UTC took {time.perf_counter() - t0:.1f}s: {', '.join(steps)}")


def _fetch_feeds(steps: list) -> list[str]:
    """The network steps (slow, and not the app's doing): fetched before the
    update lock is taken so a walker's pricing never waits on them. Each
    only writes a new capture file; the guarded fetch intervals keep two
    updates from fetching at once."""
    msg = []
    f = timed("polymarket", steps, lambda: feeds.fetch_polymarket(DF, now()))
    if f["status"] == "fetched":
        msg.append(f"Polymarket feed: {f['events']} upcoming games" + (f" (partial: {f['error']})" if f["error"] else ""))
    elif f["status"] == "failed":
        msg.append(f"Polymarket feed unavailable ({f['error']}); using earlier fetches")
        print(f"polymarket feed failed: {f['error']}")     # 14 Nov 2026: a silent failure cost two days of benchmarks
    o = timed("odds api", steps, lambda: feeds.fetch_odds_api(DF, now()))
    if o["status"] == "fetched":
        msg.append(f"The Odds API: {o['events']} games from {o['requests']} requests"
                   + (f", {o['remaining']} requests left this month" if o["remaining"] is not None else "")
                   + (f" (partial: {o['error']})" if o["error"] else ""))
    elif o["status"] == "failed":
        msg.append(f"The Odds API unavailable ({o['error']})")
        print(f"odds api failed: {o['error']}")
    PREPARED["results"] = timed("results fetch", steps, lambda: workflow.prepare_results(DF, now(), [DOWNLOADS]))
    return msg


def auto_merge_conflicts() -> list:
    """A OneDrive conflict copy used to pause pricing until the operator
    pressed Merge on Pending (4 Nov 2026: 13 hours lost to one copy with no
    new rows). The merge is append-only and skips rows the original already
    has, so the writer now merges on its own at the start of an update; any
    other block (newer data, another writer) still waits for the operator."""
    if not DF.conflict_copies():
        return []
    try:
        done = DF.merge_conflict_copies()
    except InvalidRecord as exc:
        print(f"conflict copies found but not merged: {exc}")
        return []
    if done:
        print("merged OneDrive conflict copies: " + ", ".join(f"{f} (+{n} rows)" for f, n in done))
    return done


def _update_now(steps: list, light: bool = False, fetched: list | None = None, merged: list = ()) -> str:
    imported = 0 if light else timed("import", steps, lambda: DF.import_captures(DOWNLOADS))
    msg = [f"{imported} new capture files from Downloads" if imported else "no new capture files"]
    if merged:
        msg.append("merged conflict copies: " + ", ".join(f"{f} (+{n} rows)" for f, n in merged))
    if blocked():
        return "; ".join(msg) + ". Pricing paused: data folder is read-only (see Pending)." + unreadable_note()
    if light:
        r = timed("pricing", steps, lambda: workflow.auto_benchmark(DF, now(), [DOWNLOADS]))
        steps[-1] += f" ({r.get('timing', '')})"
        events = {x["selection_id"].rsplit(":", 1)[0] for x in r["records"]}
        return f"{len(events)} fixtures priced from captured odds pages" + (f"; {len(r['review'])} matches wait for review" if r["review"] else "") + "."
    msg.extend(fetched or [])
    t = timed("tickets", steps, lambda: workflow.sync_tickets(DF, now(), [DOWNLOADS]))
    if t["bets"] or t["settled"]:
        msg.append(f"Bet9ja tickets: {t['bets']} bets linked, {t['settled']} selections settled")
    res = timed("results", steps, lambda: workflow.settle_from_results(DF, now(), [DOWNLOADS], prepared=PREPARED.pop("results", None)))
    LAST_RESULTS.update(res, at=now())
    if res["games"]:
        msg.append(f"results: {res['games']} finished games settled ({res['settled']} selections)")
    if res["fetch"] and res["fetch"]["status"] == "failed":
        msg.append(f"Polymarket results unavailable ({res['fetch']['error']})")
    r = timed("pricing", steps, lambda: workflow.auto_benchmark(DF, now(), [DOWNLOADS]))
    steps[-1] += f" ({r.get('timing', '')})"
    events = {x["selection_id"].rsplit(":", 1)[0] for x in r["records"]}
    msg.append(f"{len(events)} fixtures priced from captured odds pages")
    if r.get("rechecks"):
        up = sum(1 for x in r["rechecks"] if x["tier"] == "PICK")
        msg.append(f"{len(r['rechecks'])} priced selections re-evaluated on fresh captures" + (f", {up} now PICK" if up else ""))
    if r["review"]:
        msg.append(f"{len(r['review'])} matches wait for review")
    if r["closes"]:
        msg.append(f"{len(r['closes'])} closing prices / pre-kickoff snapshots stored")
    return "; ".join(msg) + "." + unreadable_note()


def unreadable_note() -> str:
    if not storage.UNREADABLE:
        return ""
    first = next(iter(storage.UNREADABLE))
    return (f" WARNING: {len(storage.UNREADABLE)} data files could not be read and were skipped (e.g. {Path(first).name}: "
            f"{storage.UNREADABLE[first]}). If they are OneDrive online-only files, right-click the PredictBot folder in "
            "OneDrive and choose 'Always keep on this device', then make sure OneDrive is running and signed in.")


def activity_table(t) -> str:
    """Per day: which files the walkers and feeds delivered (count and
    times, from file names) and which records the app wrote."""
    rows = []
    for day in workflow.activity_log(DF, t):
        files = day["files"]
        bet9ja = [k for k in files if k.startswith("Bet9ja walk: ")]
        got = []
        if bet9ja:
            last = max(files[k]["last"] for k in bet9ja)
            got.append(f"Bet9ja walk: {len(bet9ja)} sports ({', '.join(k[13:] for k in sorted(bet9ja))}), last {last} UTC")
        for k in ("OddsPortal search walk", "OddsPortal results walk", "odds walk", "Polymarket feed", "Polymarket results", "The Odds API"):
            if k in files:
                f = files[k]
                got.append(f"{k}: {f['count']} ({f['first']}–{f['last']} UTC)" if f["count"] > 1 else f"{k}: 1 ({f['last']} UTC)")
        wrote = []
        for label, r in day["records"].items():
            tiers = ", ".join(f"{n} {tier}" for tier, n in sorted(r["tiers"].items())) if r["tiers"] else ""
            wrote.append(f"{r['count']} {label}" + (f" ({tiers})" if tiers else ""))
        rows.append([e(day["date"]), "<br>".join(e(g) for g in got) or "<span class='err'>nothing arrived</span>",
                     "<br>".join(e(w) for w in wrote) or "<span class='dim'>nothing written</span>"])
    return (table(["Day (UTC)", "Arrived (walkers and feeds)", "Written by the app"], rows)
            + "<p class='dim'>No Bet9ja walk means the Bet9ja walker's schedule did not run on this laptop; no OddsPortal "
              "search walk means the odds walker's schedule did not run; no Polymarket feed means the app itself was not "
              "running, had no internet, or the feed request failed (the console then shows 'polymarket feed failed' "
              "with the reason). Times are from the file names.</p>")


def coverage_table(status, t=None) -> str:
    rows = []
    cols = ("captured", "usable", "screened_out", "benchmarked", "unresolved", "shortlist")
    tot = dict.fromkeys(cols, 0)
    top = lambda d: ", ".join(f"{n} {r}" for r, n in sorted(d.items(), key=lambda kv: -kv[1])[:3])
    for d in workflow.coverage(DF, status, t or now()):
        for k in cols:
            tot[k] += d[k]
        rows.append([e(d["sport"]), *[d[k] for k in cols], f"<span class='dim'>{e(top(d['reasons']))}</span>",
                     f"<span class='dim'>{e(top(d['screen_reasons']))}</span>"])
    rows.append(["<b>all</b>", *[f"<b>{tot[k]}</b>" for k in cols], "", ""])
    return table(["Sport", "Captured", "Usable prices", "Screened out", "Benchmarked", "Unresolved", "Shortlist",
                  "Why unresolved", "Why screened out"], rows, "num")


def opp_row(s, rc, bets_for):
    rid = s["selection_record_id"]
    mn = s.get("min_odds") or (f"{float(s['fair_odds']) * (1 + pcbf.PICK_EDGE):.2f}" if s.get("fair_odds") else "")
    if rc:
        recheck = (f"{e(rc['rechecked_odds'])} at {e(rc['rechecked_at_utc'][11:])}: {pct(float(rc['edge_pct']))} "
                   f"<b class='{rc['tier']}'>{e(rc['tier'])}</b>")
    else:
        recheck = ""
    recheck += (f"<form method='post' action='/recheck' class='inline'><input type='hidden' name='rid' value='{e(rid)}'>"
                f"<input name='odds' size='4' placeholder='odds now'><button>Recheck</button></form>")
    times = f"quote {e(s['benchmark_timestamp_utc'][11:])}"
    if s.get("benchmark_captured_utc") and s["benchmark_captured_utc"] != s["benchmark_timestamp_utc"]:
        times += f", captured {e(s['benchmark_captured_utc'][11:])}"
    src = f"<a href='{e(s['benchmark_url'])}'>{e(s['benchmark_source'])}</a>"
    basis = e(s.get("price_basis") or "")
    return [f"<b class='{s['tier']}'>{s['tier']}</b>", e(s["kickoff_utc"].replace("T", " ")), e(s["sport"]),
            e(s["event_name"]) + guard_note(s), e(s["selection"]), e(s["bookmaker_odds"]), f"<b>{e(mn)}</b>", e(s["fair_odds"]),
            pct(float(s["edge_pct"])), f"{src}<br><span class='dim'>{times}<br>{basis}</span>", recheck,
            "bet logged" if rid in bets_for else f"<a href='/bets?rid={e(rid)}'>record bet</a>"]


GUARD: dict = {}            # open exposure from the newest open-bets capture, refreshed when Opportunities loads


def guard_note(s: dict) -> str:
    """What is already open on Bet9ja for this selection's game, if anything
    (the Open-Exposure Guard, operator 5 Dec 2026): a warning before the
    stake, not after."""
    f = betting.exposure_for(GUARD, s.get("event_name", ""), s.get("kickoff_utc", ""))
    if not f:
        return ""
    n = pcbf.MARKETS[s["market"]]["outcomes"] if s.get("market") in pcbf.MARKETS else 2
    opp = betting.opposes(f, s.get("market", ""), s.get("selection_index"), n)
    held = ", ".join(f"{side['selection']} {betting.num(side['stake'])}" for side in f["sides"].values())
    cls = "err" if opp or f["flags"] else "dim"
    text = f"open on Bet9ja: {betting.num(f['stake'])} on {len(f['tickets'])} ticket{'s' if len(f['tickets']) != 1 else ''} ({held})"
    if opp:
        text += "; an opposing selection is held: staking this hedges yourself"
    elif f["flags"]:
        text += "; " + "; ".join(f["flags"])
    return f"<br><b class='{cls}'>{e(text)}</b>"


OPP_HEAD = ["Tier", "Kickoff UTC", "Sport", "Game", "Selection", "Bet9ja", "Min odds", "Fair", "Edge",
            "Benchmark", "Recheck before betting", ""]


def page_opportunities(msg="") -> str:
    t = now()
    status = current_status()
    GUARD.clear()
    GUARD.update(betting.open_exposure(DF, t, workflow.ticket_captures(DF, [DOWNLOADS])))
    sels = DF.read("selection")
    rcs = workflow.latest_rechecks(DF)
    bets_for = {b["selection_record_id"] for b in DF.read("bet")}
    upcoming = [s for s in sels if workflow.bettable(s, t)]
    too_late = sorted([s for s in sels if s["tier"] in ("PICK", "PM_PAPER", "WATCH") and not workflow.bettable(s, t)
                       and (workflow.parse_kick(s) or t) > t], key=lambda s: s["kickoff_utc"])
    short = sorted([s for s in upcoming if s["tier"] in ("PICK", "PM_PAPER")], key=lambda s: s["kickoff_utc"])
    watch = sorted([s for s in upcoming if s["tier"] == "WATCH"], key=lambda s: -float(s["edge_pct"] or -9))
    pending = sum(1 for r in status["rows"] if r["state"] == "match review")
    old = workflow.earlier_captures(status, t)
    auto = (f"<b>Last update {e(pcbf.utc(LAST_AUTO['at'])[11:16])} UTC:</b> {e(LAST_AUTO['message'])}" if LAST_AUTO else
            "<b>First update running</b> (reading the captures; the tables below fill in when it finishes: refresh in a minute).")
    out = [f"<p class='msg'>{e(msg)}</p>" if msg else "",
           f"<p>{auto} {form_button('/update', 'Update now')} {form_button('/walk-now', 'Walk now, then stake')}</p>"
           + walk_now_note(t) +
           f"<p class='dim'>Page shown at {e(pcbf.utc(t)[11:16])} UTC from the fixture picture of "
           f"{e(pcbf.utc(SNAPSHOT['at'])[11:16]) if SNAPSHOT else 'no update yet'} UTC. The app updates itself every "
           f"{AUTO_EVERY // 60} minutes while it runs: imports Downloads, fetches Polymarket, links tickets, "
           "settles results and prices new captures. Update now does the same at once.</p>", review_banner()]
    if old["fixtures"]:
        out.append(f"<p class='err'>{old['fixtures']} fixtures come from captures taken before today (oldest "
                   f"{e(old['oldest_utc'][:16].replace('T', ' '))} UTC, {e(old['oldest_file'])}); "
                   f"{old['earlier_games']} of them were played on an earlier day and are left out of the coverage "
                   "table automatically. Leave the files where they are: settlements and closing prices are read from them.</p>")
    out += ["<h2>Did anything happen today?</h2>", activity_table(t), "<h2>Coverage by sport</h2>", coverage_table(status, t)]
    if pending:
        out.append(f"<p><a href='/pending'>{pending} fixtures wait for a match review</a></p>")
    # Stake sheet (operator, 5 Dec 2026): the rows to place, in the order to
    # place them, and nothing else. PICK singles by kickoff; doubles are off
    # until the PICK review at 200 settled; PM_PAPER and WATCH never appear.
    # Live values: each upcoming priced row as its latest automatic recheck
    # sees it (operator, 5 Dec 2026). The stored first pricing is untouched.
    live = {s["selection_record_id"]: workflow.live_view(s, rcs.get(s["selection_record_id"])) for s in upcoming}
    now_tier = lambda s: live[s["selection_record_id"]].get("live_tier") or s["tier"]
    still_good = lambda s: now_tier(s) == "PICK"
    # The shortlist is the live view too: a PICK or PM_PAPER whose latest
    # recheck fell below min odds leaves it and is shown among the WATCH rows.
    demoted = [s for s in short if now_tier(s) not in ("PICK", "PM_PAPER")]
    short = [live[s["selection_record_id"]] for s in short if now_tier(s) in ("PICK", "PM_PAPER")]
    watch = watch + demoted
    sheet = sorted([s for s in upcoming if s["selection_record_id"] not in bets_for
                    and (s["tier"] == "PICK" and now_tier(s) in ("PICK",) or (s["tier"] != "PICK" and still_good(s)))],
                   key=lambda s: s["kickoff_utc"])
    dropped = [s for s in demoted if s["tier"] == "PICK"]
    out.append(f"<h2>Stake sheet ({len(sheet)})</h2>")
    if sheet:
        def basis(s):
            v = live[s["selection_record_id"]]
            if v.get("live_at"):
                return (f"rechecked {e(v['live_at'][11:16])} UTC against {e(v['benchmark_source'])} "
                        f"{e((v.get('benchmark_timestamp_utc') or '')[11:16])}" + ("" if s["tier"] == "PICK" else f" (first priced {e(s['tier'])})"))
            return "first pricing"
        out.append("<p>Singles, in kickoff order, at the latest price the walkers saw. Recheck each Bet9ja price on the slip; "
                   f"below min odds, skip it. Doubles stay off until the PICK review at {pcbf.GATE_PICKS} settled.</p>"
                   + table(["#", "Kickoff UTC", "Game", "Selection", "Bet9ja now", "Min odds", "Stake", "Basis", "Open on Bet9ja"],
                           [[str(n), e(s["kickoff_utc"].replace("T", " ")), e(s["event_name"]), e(s["selection"]),
                             e(live[s["selection_record_id"]]["bookmaker_odds"]),
                             f"<b>{e(live[s['selection_record_id']].get('min_odds') or '')}</b>", "1 unit", basis(s),
                             guard_note(s)[4:] or "<span class='dim'>nothing</span>"] for n, s in enumerate(sheet, 1)]))
    if dropped:
        out.append("<p class='dim'>" + e(f"{len(dropped)} PICK row(s) left the sheet: the latest recheck no longer clears min odds "
                   "or a caution now applies.") + "</p>")
    if not sheet:
        out.append("<p>Nothing to place: no PICK for an upcoming game" + (", and the shortlist's PM_PAPER rows are paper only"
                   if any(s["tier"] == "PM_PAPER" for s in short) else "") + ". Doubles stay off until the PICK review at "
                   f"{pcbf.GATE_PICKS} settled; WATCH rows are not bets.</p>")
    out.append(f"<h2>Shortlist ({len(short)})</h2>"
               + (f"<p class='dim'>{len(demoted)} row(s) first priced PICK or PM_PAPER now sit in WATCH: their latest recheck "
                  "fell below min odds or picked up a caution.</p>" if demoted else ""))
    if short:
        out.append(table(OPP_HEAD, [opp_row(s, rcs.get(s["selection_record_id"]), bets_for) for s in short]))
        out.append("<p class='dim'>Min odds: the lowest Bet9ja price that still clears the +3% edge at this fair "
                   "probability. Recheck the Bet9ja price just before betting; below min odds, skip it. PM_PAPER is "
                   "Polymarket-only and stays paper until an evidence review allows it.</p>")
    else:
        out.append("<p>No PICK or PM_PAPER opportunities for upcoming games. An empty shortlist is a valid result.</p>")
    if too_late:
        out.append(f"<details><summary>{len(too_late)} priced rows kick off within 60 minutes: too late under the "
                   "rulebook, not bets</summary>"
                   + table(["Tier", "Kickoff UTC", "Sport", "Game", "Selection", "Bet9ja", "Edge"],
                           [[f"<b class='{s['tier']}'>{s['tier']}</b>", e(s["kickoff_utc"].replace("T", " ")),
                             e(s["sport"]), e(s["event_name"]), e(s["selection"]), e(s["bookmaker_odds"]),
                             pct(float(s["edge_pct"] or 0))] for s in too_late]) + "</details>")
    watch = [live[s["selection_record_id"]] for s in watch if now_tier(s) != "PICK"]    # promoted rows are on the sheet
    watch.sort(key=watch_gap)
    # One row per game (operator, 6 Dec 2026): the side nearest a PICK stands
    # for the fixture; the other priced sides are named under it. Every side
    # stays in the ledger and the recheck loop.
    by_game, others = {}, {}
    for s in watch:
        key = s["selection_id"].rsplit(":", 1)[0]
        if key in by_game:
            others.setdefault(key, []).append(f"{s['selection']} needs {pct(watch_gap(s))}")
        else:
            by_game[key] = s
    for key, s in by_game.items():
        if key in others:
            s["other_sides"] = "; ".join(others[key])
    # The game's row carries the latest recheck of any of its sides, so a
    # game re-evaluated this morning never reads "first pricing".
    latest_by_game: dict = {}
    for s in watch:
        key = s["selection_id"].rsplit(":", 1)[0]
        if s.get("live_at") and s["live_at"] > latest_by_game.get(key, {}).get("live_at", ""):
            latest_by_game[key] = s
    for key, s in by_game.items():
        other = latest_by_game.get(key)
        if other is not None and not s.get("live_at"):
            s["live_at"], s["bet9ja_captured_utc"] = other["live_at"], other.get("bet9ja_captured_utc", "")
    watch = list(by_game.values())
    near = [s for n, s in enumerate(watch) if n < NEAR_TOP or watch_gap(s) <= NEAR_GAP]
    far = watch[len(near):]
    head = ["Rank"] + OPP_HEAD[:9] + ["Bet9ja must rise", "Benchmark", "Cautions", "As of"]
    rows = lambda ss, start: [[str(n)] + watch_row(s, bets_for) for n, s in enumerate(ss, start)]
    out.append(f"<h2>WATCH, closest to a PICK ({len(near)} of {len(watch)} games)</h2><p class='dim'>One row per game, "
               "the side nearest a PICK; its other priced sides are named under the selection and are not bets. Ranked best first by "
               "<i>Bet9ja must rise</i>: how much Bet9ja's price would have to go up to reach min odds (+3% edge); "
               "0% means the edge is there and only a caution holds it back. The top "
               f"{NEAR_TOP}, plus any within {NEAR_GAP:.0%}. Prices, edges and cautions are as of the latest automatic "
               "recheck (<i>As of</i>); the first pricing stays the paper record. A row the recheck promotes to PICK moves "
               "to the stake sheet. Not bets: worth a recheck if Bet9ja's price moves.</p>"
               + (table(head, rows(near, 1)) if near else "<p>None within reach today.</p>"))
    if far:
        out.append(f"<details><summary>Rest of WATCH ({len(far)}), further from a PICK</summary>" + table(head, rows(far[:300], len(near) + 1)) + "</details>")
    return "".join(out)


NEAR_GAP = 0.05   # display only: WATCH rows within 5% of min odds are always shown
NEAR_TOP = 10


def watch_gap(s) -> float:
    """How far Bet9ja's price must rise to reach min odds; 0 when the edge
    already clears +3% and only a caution holds it back."""
    try:
        mn = float(s.get("min_odds") or float(s["fair_odds"]) * (1 + pcbf.PICK_EDGE))
        return max(0.0, mn / float(s["bookmaker_odds"]) - 1)
    except (TypeError, ValueError, ZeroDivisionError):
        return 9.0


def watch_row(s, bets_for):
    gap = watch_gap(s)
    rise = "<b>0% (caution only)</b>" if gap == 0 else pct(gap)
    r = opp_row(s, None, bets_for)
    b9 = (s.get("bet9ja_captured_utc") or "")[:16].replace("T", " ")
    as_of = (f"rechecked {e(s['live_at'][11:16])} UTC" + (f": now {e(s['live_tier'])}" if s.get("live_tier") not in (None, "WATCH") else "")
             + (f"<br><span class='dim'>Bet9ja price from {e(b9)} UTC</span>" if b9 else "")
             if s.get("live_at") else "<span class='dim'>first pricing</span>")
    if s.get("other_sides"):
        r[4] += f"<br><span class='dim'>other sides, not bets: {e(s['other_sides'])}</span>"
    return r[:9] + [rise, r[9], e(s["caution_flags"]), as_of]


def page_pending(msg="") -> str:
    status = current_status()
    out = [f"<p class='msg'>{e(msg)}</p>" if msg else ""]
    # handover / conflicts
    other, conflicts = DF.foreign_session(), DF.conflict_copies()
    if conflicts:
        out.append("<h2>OneDrive sync conflicts</h2><p class='err'>" + e(", ".join(str(c.relative_to(DF.root)) for c in conflicts))
                   + "</p><p>Both laptops wrote while out of sync. Merging keeps every row from both copies once "
                     "(records are append-only), and moves the copy to .backup/.</p>" + form_button("/merge", "Merge conflict copies"))
    if other:
        who = e(other.get("host", "Another laptop"))
        state = ("stopped cleanly" if other.get("released") else
                 "<b class='err'>did not stop cleanly and may still be running</b>")
        out.append(f"<h2>Handover</h2><p>{who} is the designated writer ({state}; started "
                   f"{e(other.get('started_utc', '?'))}, last seen {e(other.get('heartbeat_utc', '?'))}). Only one "
                   "laptop writes at a time; OneDrive cannot enforce that, so the switch is yours to confirm.</p>"
                   f"<ol><li>On {who}, click <b>Stop PredictBot</b> (or Ctrl+C in its window).</li>"
                   "<li>Wait until OneDrive shows <b>Up to date</b> on both laptops.</li>"
                   "<li>Check this page shows no sync conflicts.</li></ol>"
                   + form_button("/handover", f"Make {DF.host} the writer (backs up the records first)"))
    reason = blocked()
    if reason and not other and not conflicts:
        out.append(f"<p class='err'>Read-only: {e(reason)}</p>")
    # match review
    reviews = [r for r in status["rows"] if r["state"] == "match review"]
    out.append(f"<h2>Match review ({len(reviews)})</h2>")
    if reviews:
        rows = []
        for r in reviews:
            c = r["c"]
            for m in r["review"]:
                q = m["quote"]
                fields = {"event_id": c["event_id"], "quote_key": odds_sources.event_key(q),
                          "event_name": f"{c['home']} v {c['away']}", "quote_event": " v ".join(q["outcomes"][::len(q["outcomes"]) - 1]),
                          "source": q["source"]}
                rows.append([e(c["sport"]), e(c["kickoff_utc"]), e(f"{c['home']} v {c['away']}"),
                             f"<a href='{e(q['url'])}'>{e(fields['quote_event'])}</a> ({e(q['source'])}, start {e(q['start_utc'] or '?')})",
                             e(m["why"]), form_button("/matchreview", "Same game", {**fields, "decision": "accept"})
                             + form_button("/matchreview", "Different", {**fields, "decision": "reject"})])
        out.append(table(["Sport", "Kickoff UTC", "Bet9ja fixture", "Benchmark event", "Why", "Decision"], rows))
    else:
        out.append("<p class='dim'>Nothing to review.</p>")
    # settlement rules
    rules = workflow.unconfirmed_rules(DF)
    texts = workflow.rules_text(status["quotes"])
    out.append(f"<h2>Settlement rules to confirm ({len(rules)})</h2>")
    if rules:
        rows = []
        for k, n in sorted(rules.items(), key=lambda kv: -kv[1]):
            src, sport, market = k.split("|")
            what = pcbf.VARIABLE_RULES.get(market, {}).get(sport) or "resolution rules"
            said = texts.get((src, sport))
            if said:
                what = f"{what}<br><details><summary>{e(src)}'s own rules</summary><span class='dim'>{e(said)}</span></details>"
            else:
                what = e(what)
            rows.append([e(src), e(sport), e(market), what, n,
                         f"<form method='post' action='/rule' class='inline'><input type='hidden' name='key' value='{e(k)}'>"
                         "<input name='note' placeholder='what you checked' size='18'>"
                         "<button name='status' value='same as bet9ja'>Same as Bet9ja</button>"
                         "<button name='status' value='differs'>Differs</button></form>"])
        out.append(table(["Source", "Sport", "Market", "Check", "Held at WATCH", "Your check"], rows)
                   + "<p class='dim'>Compare the source's rules page with Bet9ja's for this market. Confirming applies "
                     "to future pricing; past records are not changed.</p>")
    else:
        out.append("<p class='dim'>None outstanding.</p>")
    # walk health (operator, 6 Dec 2026): a PARTIAL soccer walk leaves games on yesterday's price
    health = workflow.walk_health(DF, [DOWNLOADS], now())
    if health:
        def hrow(h):
            reasons = "; ".join(f"{r} ({n})" for r, n in h["reasons"][:3])
            cls = "err" if h["status"] != "COMPLETE" else ""
            return [e(h["sport"]) + ("" if h["latest"] else " <span class='dim'>(previous)</span>"),
                    e(h["captured_at_utc"][:16].replace("T", " ")), f"<b class='{cls}'>{e(h['status'])}</b>",
                    f"{h['validated']}/{h['seen']}", f"{h['fixtures']} ({h['priced']} priced)", e(h["groups"]),
                    "" if h["minutes"] is None else h["minutes"], e(reasons)]
        partial = sum(1 for h in health if h["latest"] and h["status"] != "COMPLETE")
        out.append(f"<h2>Bet9ja walk health</h2><p>The latest walk per sport and the one before it. A sport that ends PARTIAL "
                   "left competitions unreached, so their games keep the price of an earlier walk and the automatic recheck "
                   f"cannot refresh them. {partial} of the latest walks are not COMPLETE.</p>"
                   + table(["Sport", "Walked at UTC", "Status", "Competitions validated/seen", "Fixtures", "Groups", "Minutes",
                            "Why competitions fell short"], [hrow(h) for h in health], "num"))
    # unbenchmarked
    nob = [r for r in status["rows"] if r["state"] in ("no benchmark", "unresolved")]
    by_sport = {}
    for r in nob:
        by_sport[r["c"]["sport"]] = by_sport.get(r["c"]["sport"], 0) + 1
    out.append(f"<h2>No benchmark yet ({len(nob)})</h2><p>Capture the sport on OddsPortal or Polymarket with the public "
               "odds walker, or send these to a chat as a research pack (optional).</p>"
               + table(["Sport", "Fixtures"], [[e(k), v] for k, v in sorted(by_sport.items())], "num"))
    if nob:
        misses = workflow.near_misses(status, workflow.benchmark_quotes(DF, [DOWNLOADS], now()), now())
        out.append(f"<details><summary>Near misses ({len(misses)}): a quote from any source within a day of kickoff that shares "
                   "one side's name</summary><p class='dim'>A team-name mismatch the matcher could not resolve on its own, "
                   "as opposed to a game no sharp market lists. Accept or reject a pairing on the match review above when "
                   "it appears there; otherwise this is the list to read before changing a name rule.</p>"
                   + table(["Game", "Sport", "Kickoff UTC", "Shares", "Quote", "Source", "Quote start"],
                           [[e(m["game"]), e(m["sport"]), e((m["kickoff_utc"] or "").replace("T", " ")), e(m["shared"]),
                             e(m["quote"]), f"<a href='{e(m['url'])}'>{e(m['source'])}</a>", e((m["quote_start"] or "").replace("T", " "))]
                            for m in misses]) + "</details>")
        boxes = "".join(f"<label><input type='checkbox' name='sport' value='{e(k)}' checked> {e(k)}</label> " for k in sorted(by_sport))
        out.append(f"<form method='post' action='/pack'><p>{boxes}</p><button>Create research pack</button> "
                   "<a href='/pack'>open the last pack / paste a reply</a></form>")
    # settlement
    sels = DF.read("selection")
    settled = {x["selection_record_id"] for x in DF.read("settlement")}
    closed = {x["selection_record_id"] for x in DF.read("closing")}
    done = [s for s in sels if s["tier"] in schemas.PRICED_TIERS and (workflow.parse_kick(s) or now()) <= now()]
    unsettled = [s for s in done if s["selection_record_id"] not in settled]
    no_close = [s for s in done if s["selection_record_id"] not in closed]
    out.append(f"<h2>Settlement</h2><p>{len({s['selection_id'].rsplit(':', 1)[0] for s in unsettled})} finished fixtures "
               f"unsettled; {len({s['selection_id'].rsplit(':', 1)[0] for s in no_close})} without a closing price or "
               "pre-kickoff snapshot. Snapshots are stored automatically when the odds walker captured the same page "
               "again before kickoff.</p>"
               "<p>Results arrive on their own: from your settled Bet9ja tickets, from Polymarket's resolved markets "
               "(fetched when Opportunities loads), and from OddsPortal match pages when you click <b>Walk results</b> "
               "in the odds walker (open any oddsportal.com page first; it visits only finished games still waiting). "
               "A settlement pack is only for what is left.</p>"
               + results_waiting()
               + form_button("/settlepack", "Create settlement pack"))
    return "".join(out)


def results_waiting() -> str:
    r = LAST_RESULTS
    if not r:
        return ""
    rows = [[e(k.replace("T", " ")), e(sp), e(g), f"<span class='dim'>{e(why)}</span>"]
            for g, sp, k, why in r["waiting"][:60]]
    probs = "".join(f"<li>{e(g)}: {e(w)}</li>" for g, w in r["problems"][:20])
    return (f"<h3>Waiting for a result ({len(r['waiting'])})</h3>"
            + (table(["Kickoff UTC", "Sport", "Game", "Why not settled yet"], rows) if rows else "<p>None.</p>")
            + (f"<p class='err'>Not settled automatically:</p><ul>{probs}</ul>" if probs else ""))


CLV_ROWS = 25   # best and worst selections by CLV shown on Performance


def clv_tables(perf: dict) -> str:
    """Which competitions and which games had the best closing line value."""
    head = ["Group", "n", "Settled", "With CLV", "Mean CLV", "Median CLV", "CLV +/-", "Win rate", "Unit ROI"]
    pct = lambda v, d=1: "" if v is None else f"{v * 100:+.{d}f}%"
    comp_rows = [[e(k), v["n"], v["settled"], v["with_clv"], pct(v["mean_clv"]), pct(v["median_clv"]),
                  f"{v['positive_clv']} / {v['negative_clv']}", pct(v["win_rate"], 0).lstrip("+"), pct(v["unit_roi"])]
                 for k, v in perf["by_competition"].items()]
    rows = perf["clv_rows"]
    sel_head = ["Kickoff UTC", "Sport", "Competition", "Game", "Selection", "Tier", "Bet9ja", "Closing fair", "Closing odds", "CLV", "Close from", "Result"]
    row = lambda r: [e(r["kickoff_utc"][:16].replace("T", " ")), e(r["sport"]), e(r["competition"]), e(r["event_name"]),
                     e(r["selection"]), e(r["tier"]), e(r["bookmaker_odds"]), e(r["closing_fair_odds"]), e(r["closing_odds"]), pct(r["clv_pct"]),
                     e(f"{r['source']}, {r['snapshot_label']}"), e(r["result"])]
    best, worst = rows[:CLV_ROWS], rows[-CLV_ROWS:][::-1] if len(rows) > CLV_ROWS else []
    return ("<h2>Where the closing line value is</h2>"
            f"<p class='dim'>Competitions with at least {pcbf.MIN_CLV_GROUP} closing prices, all priced tiers together, best mean CLV "
            "first. A competition that stays positive over a few weeks is one where Bet9ja prices softly; one that stays "
            "negative is where its margin is widest.</p>"
            + (table(head, comp_rows, "num") if comp_rows else "<p>No competition has enough closing prices yet.</p>")
            + f"<h3>Best {len(best)} selections by CLV</h3><p class='dim'>Bet9ja's price at pricing time against the market's "
            "final fair price. Positive means Bet9ja paid more than the close; the result column says what happened, "
            "which over one game is mostly luck. Closing odds are the market's final prices in Bet9ja's outcome order "
            "(1/X/2 or 1/2) before the margin is removed.</p>"
            + (table(sel_head, [row(r) for r in best], "num") if best else "<p>No closing prices yet.</p>")
            + (f"<details><summary>Worst {len(worst)} selections by CLV</summary>" + table(sel_head, [row(r) for r in worst], "num")
               + "</details>" if worst else ""))


def page_performance(msg="") -> str:
    perf = perf_now()
    prob = pcbf.probability_metrics(DF.read("selection"), DF.read("settlement"))
    head = ["Group", "n", "Settled", "With CLV", "Mean CLV", "Median CLV", "CLV +/-", "Win rate", "Unit ROI"]

    def rows(d):
        return [[e(k), v["n"], v["settled"], v["with_clv"], pct(v["mean_clv"]), pct(v["median_clv"]),
                 f"{v['positive_clv']} / {v['negative_clv']}", pct(v["win_rate"], 0).lstrip("+"), pct(v["unit_roi"])]
                for k, v in d.items()]

    def score(label, sc):
        ci = lambda x, se: "" if x is None else f"{x:.4f}" + (f" ± {1.96 * se:.4f}" if se else "")
        return [e(label), sc["events"], ci(sc["brier"], sc["brier_se"]), ci(sc["log_loss"], sc["log_loss_se"])]
    g = perf["gate"]
    out = [f"<p class='msg'>{e(msg)}</p>" if msg else "", review_banner(),
           "<h2>Forecast quality</h2><p class='dim'>Every settled event with a full priced market (PICK, PM_PAPER and "
           "WATCH). Lower is better. ± is a 95% interval across events.</p>",
           table(["Forecast", "Events", "Brier", "Log loss"],
                 [score("benchmark fair probabilities", prob["benchmark"]),
                  score("benchmark, events with Bet9ja prices", prob["benchmark_same_events"]),
                  score("Bet9ja's own prices (de-vigged), same events", prob["bet9ja_same_events"])]
                 + [score(f"by source: {k}", v) for k, v in prob["by_source"].items()], "num"),
           "<h3>Calibration</h3>",
           table(["Forecast band", "Outcomes", "Mean forecast", "Observed"],
                 [[e(c["bin"]), c["n"], f"{c['mean_forecast']:.3f}", f"{c['observed']:.3f}"] for c in prob["calibration"]], "num"),
           "<h2>Paper selections</h2><p class='dim'><i>PICK, rechecked</i>: selections first priced below PICK that an "
           "automatic recheck promoted before kickoff, each counted once at its first promotion and judged at that price "
           "against the same close (5 Dec 2026). Their first pricing still counts in its own tier.</p>",
           table(head, rows(perf["by_tier"]), "num"),
           f"<p>PICK notional ROI (₦25 stakes): <b>{pct(perf['pick_notional_roi'])}</b>. Settled PICKs {g['settled_picks']} "
           f"(rulebook review point: {g['needed']}). CLV from {g['true_closes']} closing prices and {g['snapshots']} "
           "pre-kickoff snapshots.</p>"]
    for dim in ("sport", "market", "odds_band", "benchmark_source"):
        out.append(f"<details><summary>By {dim.replace('_', ' ')}</summary>" + table(head, rows(perf[f"by_{dim}"]), "num") + "</details>")
    strip = lambda d: {k.split(" | ", 1)[0] + " | " + k.split(" | ", 1)[1][2:]: v for k, v in d.items()}   # drop the sort prefix
    out.append("<h2>By lead time</h2><p class='dim'>Hours from pricing to kickoff. An edge found a day out meets a market that "
               "still has to move; one found inside two hours meets a market near its close. If the far-out bands keep "
               "worse CLV, the 6h / 2h freshness cautions are set about right; if they keep up, they are too strict.</p>"
               + table(head, rows(strip(perf["by_lead_time"])), "num"))
    out.append("<h2>By hour of day</h2><p class='dim'>The hour (UTC; Lagos is one hour ahead) at which the selection was priced, "
               "in four-hour bands. A band with better CLV is when Bet9ja's prices are loosest; that is when to press Walk now.</p>"
               + table(head, rows(strip(perf["by_hour_of_day"])), "num"))
    out.append("<h2>First sight of a price</h2><p class='dim'>Whether the Bet9ja capture a selection was priced from came from the "
               "first walk that listed the game or a later one, over the last 14 days of walk files. If first-walk prices keep "
               "better CLV, Bet9ja's opening price is its loose one and the edge is in being first to it.</p>"
               + (table(head, rows(strip(perf["by_first_sight"])), "num") if perf["by_first_sight"]
                  else "<p>No priced selection falls inside the walk files on hand.</p>"))
    out.append("<h2>Polymarket by traded volume</h2><p class='dim'>Selections priced from Polymarket, by the market's traded volume "
               "at the quote. A $5,000 floor rejected 95% of quotes on 6 Oct and was dropped; this table shows whether thin "
               "markets price worse before any floor is set again.</p>"
               + (table(head, rows(strip(perf["by_polymarket_volume"])), "num") if perf["by_polymarket_volume"]
                  else "<p>No Polymarket-priced selections yet.</p>"))
    sk = perf["overround_skew"]
    shead = ["Group", "n", "Bet9ja implied", "Fair at close", "Margin (points)", "Mean CLV", "Median CLV"]
    srow = lambda k, v: [e(k), v["n"], f"{v['bet9ja_implied'] * 100:.1f}%", f"{v['fair'] * 100:.1f}%",
                         f"{v['margin_points'] * 100:+.1f}", pct(v["mean_clv"]), pct(v["median_clv"])]
    out.append("<h2>Where Bet9ja puts its margin</h2><p class='dim'>For every selection with a closing price: Bet9ja's raw implied "
               "probability (1 / its price) less the market's fair closing probability, in percentage points, by outcome role. "
               "Home, draw and away on 1X2; favourite and underdog on two-way markets, judged by the close. A role with a small "
               "margin is where Bet9ja prices tightly; a large one is where it hides the overround. Competitions need "
               f"{pcbf.MIN_CLV_GROUP} closing prices in a role to appear.</p>"
               + (table(shead, [srow(k, v) for k, v in sk["overall"].items()], "num") if sk["overall"] else "<p>No closing prices yet.</p>")
               + (f"<details><summary>By competition and role ({len(sk['by_competition'])} rows)</summary>"
                  + table(shead, [srow(k, v) for k, v in sorted(sk["by_competition"].items(), key=lambda kv: kv[1]["margin_points"])], "num")
                  + "</details>" if sk["by_competition"] else ""))
    dur = workflow.price_durability(DF, now(), [DOWNLOADS])
    dhead = ["Group", "Priced (14 days)", "Seen again before kickoff", "Still at min odds, next walk", "Still at min odds, last walk",
             "Median hours to next walk", "Median price change by last walk"]
    drows = [[e(k), v["n"], v["with_later"], f"{v['ok_next']} ({v['ok_next'] / v['with_later']:.0%})" if v["with_later"] else "",
              f"{v['ok_last']} ({v['ok_last'] / v['with_later']:.0%})" if v["with_later"] else "",
              "" if v["median_hours"] is None else f"{v['median_hours']:.1f}", pct(v["median_drift"])] for k, v in dur.items()]
    out.append("<h2>Price durability</h2><p class='dim'>Does the edge survive until you can stake it? For each selection the "
               "Bet9ja walker saw again before kickoff, its price at the next walk (about 4h on) and at the last walk before "
               "kickoff, against the selection's min odds. If most edges are gone by the next walk, the shortlist cannot be "
               "staked in the evening; if they hold, it can.</p>"
               + (table(dhead, drows, "num") if drows else "<p>No priced selection has been seen again yet.</p>"))
    out.append("<h2>WATCH by why it is not a PICK</h2><p class='dim'>Either the edge is short of +3%, or the edge is there "
               "and a caution holds it back; those rows are grouped by caution. A caution group whose CLV stays positive over "
               "weeks is evidence for relaxing that rule; one that stays negative shows the caution is doing its job. "
               "Unit ROI is the paper result at one unit a selection.</p>"
               + (table(head, rows(perf["by_watch_reason"]), "num") if perf["by_watch_reason"] else "<p>No WATCH selections yet.</p>")
               + (lambda f: f"<p><b>Freshness review:</b> {f['settled']} of {f['needed']} settled rows where only the 6h / 2h freshness "
                            f"cautions held the edge back; CLV positive on {f['positive_clv']} of {f['positive_clv'] + f['negative_clv']}"
                            f" ({pct(f['median_clv'])} median). The 6h and 2h limits are reconsidered at {f['needed']} if about 70% "
                            "are still positive.</p>")(perf["freshness_review"]))
    out.append(clv_tables(perf))
    b = perf["bets"]
    out.append(f"<h2>Actual wagers (separate from paper)</h2><p>{b['n']} logged against selections, {b['settled']} settled, "
               f"stake-weighted ROI {pct(b['stake_weighted_roi'])}. <a href='/bets'>Bets and Bet9ja ticket P&amp;L</a></p>")
    opts = "".join(f"<option>{e(d)}</option>" for d in schemas.REVIEW_DECISIONS)
    out.append("<h2>Written evidence review</h2><p class='dim'>Replaces automatic unlocking. Cover coverage, forecast "
               "quality, selection results, missing data and effort. The metrics above are saved with it.</p>"
               "<form method='post' action='/evidence'><textarea name='summary' rows='6' placeholder='What the evidence "
               "shows, and why this decision'></textarea><p><select name='decision'>" + opts + "</select> "
               "<label><input type='checkbox' name='pm' value='yes'> allow Polymarket-only PICKs</label> "
               "<input name='reviewer' placeholder='your name'> <button>Save review</button></p></form>")
    past = sorted(DF.read("evidence_review"), key=lambda r: r["reviewed_at_utc"], reverse=True)
    if past:
        out.append(table(["Date", "Decision", "Polymarket PICKs", "Summary"],
                         [[e(r["reviewed_at_utc"]), e(r["decision"]), e(r["polymarket_picks_allowed"]), e(r["summary"])]
                          for r in past]))
    return "".join(out)


def page_pack(kind="research") -> str:
    pack = DF.load_pack(kind)
    if not pack:
        return "<p>No pack yet.</p>"
    action = "/reply" if kind == "research" else "/settle"
    return (f"<p>Copy this into Claude, ChatGPT or Gemini, then paste the reply below. Pack <b>{e(pack['pack_id'])}</b>, "
            f"{len(pack['entries'])} fixtures.</p>"
            f"<textarea id='pack' readonly rows='14'>{e(pack['text'])}</textarea>"
            "<p><button onclick=\"navigator.clipboard.writeText(document.getElementById('pack').value);"
            "this.textContent='Copied'\">Copy pack</button></p>"
            f"<form method='post' action='{action}'><h2>Paste the chat's reply</h2>"
            f"<textarea name='reply' rows='12' placeholder='{e(pack['pack_id'])} lines...'></textarea>"
            "<p><button>Check and save</button></p></form>")


def page_reply_result(res: dict) -> str:
    if res.get("error"):
        return f"<p class='err'>{e(res['error'])}</p>"
    recs = res["records"]
    shown = [r for r in recs if r["tier"] in schemas.PRICED_TIERS]
    shown.sort(key=lambda r: (schemas.TIERS.index(r["tier"]), -float(r["edge_pct"] or 0)))
    rows = [[f"<b class='{r['tier']}'>{r['tier']}</b>", e(r["selection"]), e(r["event_name"]), e(r["kickoff_utc"]),
             e(r["bookmaker_odds"]), e(r["fair_odds"]), pct(float(r["edge_pct"])),
             f"<a href='{e(r['benchmark_url'])}'>{e(r['benchmark_source'])}</a> {e(r['benchmark_timestamp_utc'])}",
             e("; ".join(x for x in (r["caution_flags"], r["research_note"]) if x))] for r in shown]
    other = [[e(r["tier"]), e(r["event_name"]), e(r["selection"]), e(r["rejection_reason"])]
             for r in recs if r["tier"] in ("RESEARCH", "REJECTED")]
    events = {r["selection_id"].rsplit(":", 1)[0]: r["tier"] for r in recs}
    priced = sum(1 for t in events.values() if t in schemas.PRICED_TIERS)
    out = [f"<p>Saved {len(recs)} selection records from pack {e(res['pack_id'])} before any bet.</p>",
           table(["Tier", "Selection", "Game", "Kickoff UTC", "Bet9ja", "Fair", "Edge", "Benchmark", "Note"], rows),
           f"<p>Games received {len(events) + len(res['unanswered'])} / priced {priced} / "
           f"not priced {len(events) - priced} / no reply {len(res['unanswered'])}. "
           "Recheck every Bet9ja price before placing.</p>"]
    if other:
        out.append("<h2>Not priced</h2>" + table(["Tier", "Game", "Selection", "Reason"], other))
    if res.get("already_recorded"):
        out.append(f"<p class='dim'>Already recorded earlier (nothing new written): {e(', '.join(res['already_recorded']))}</p>")
    if res["unknown_codes"]:
        out.append(f"<p class='err'>Codes not in the pack: {e(', '.join(res['unknown_codes']))}</p>")
    if res["unanswered"]:
        out.append(f"<p class='dim'>No reply line for: {e(', '.join(res['unanswered']))}</p>")
    return "".join(out)


def perf_now():
    return pcbf.performance(DF.read("selection"), DF.read("settlement"), DF.read("closing"), DF.read("bet"),
                            first_sight=workflow.first_sight(DF, now(), [DOWNLOADS]),
                            promotions=workflow.first_promotions(DF.read("recheck")))


def page_selections(query) -> str:
    tier = (query.get("tier") or [""])[0]
    sels = DF.read("selection")
    st = {s["selection_record_id"]: s for s in DF.read("settlement")}
    cl = {c["selection_record_id"]: c for c in DF.read("closing")}
    rows = []
    for s in reversed(sels):
        if tier and s["tier"] != tier:
            continue
        rid = s["selection_record_id"]
        rows.append([f"<b class='{s['tier']}'>{s['tier']}</b>", e(s["priced_at_utc"]), e(s["sport"]), e(s["event_name"]),
                     e(s["selection"]), e(s["bookmaker_odds"]), e(s["fair_odds"]),
                     pct(float(s["edge_pct"])) if s["edge_pct"] else "", e(s["benchmark_source"]),
                     e(st[rid]["result"]) if rid in st else "", pct(float(cl[rid]["clv_pct"])) if rid in cl else "",
                     e(s["rejection_reason"] or s["caution_flags"]), f"<code>{e(rid)}</code>"])
    tabs = " ".join(f"<a href='/selections?tier={t}'>{t or 'all'}</a>" for t in ("",) + schemas.TIERS)
    return (f"<p>Every selection record, newest first. {tabs}</p>"
            + table(["Tier", "Priced", "Sport", "Game", "Selection", "Bet9ja", "Fair", "Edge", "Source", "Result",
                     "CLV", "Reason / cautions", "ID"], rows))


def page_bets(msg="", rid="") -> str:
    sync = workflow.sync_tickets(DF, now(), [DOWNLOADS], write=not blocked())
    sels = {s["selection_record_id"]: s for s in DF.read("selection")}
    bets = DF.read("bet")
    bt = table(["Placed", "Game", "Selection", "Stake", "Odds", "Tier then", "Ticket", "How"],
               [[e(b["placed_at_utc"]), e(sels.get(b["selection_record_id"], {}).get("event_name", "?")),
                 e(sels.get(b["selection_record_id"], {}).get("selection", "?")), e(b["stake"]),
                 e(b["bookmaker_odds"]), e(sels.get(b["selection_record_id"], {}).get("tier", "?")),
                 e(b["ticket_reference"]), "<span class='dim'>" + ("ticket capture" if b.get("note", "").startswith("auto")
                                                                    else "entered by hand") + "</span>"]
                for b in reversed(bets)])
    c = sync["counts"]
    order = ["linked", "linked (new)", "accumulator only", "bet placed before the app priced it", "side not logged",
             "selection not understood", "odds, stake or time unreadable", "game not logged", "other market"]
    counts = ", ".join(f"{c[k]} {k}" for k in order if c.get(k))
    unl = [l for l in sync["legs"] if l["record"] and not l["status"].startswith("linked")]
    probs = "".join(f"<li>ticket {e(t)}, {e(g)}: {e(w)}</li>" for t, g, w in sync["problems"][:20])
    head = ("<h2>Bets (linked automatically)</h2><p>Every open and settled bet capture in Downloads or the data folder "
            "is read when Opportunities loads. A leg on a game and side the app logged becomes a bet when it is staked "
            "as a single (the singles part of a system ticket); settled legs settle that game's logged selections. "
            "Nothing needs entering by hand.</p>"
            f"<p>{len(sync['tickets'])} tickets, {len(sync['legs'])} legs: {e(counts) or 'none'}.</p>"
            + ("<p class='err'>Data folder is read-only, so nothing new was recorded (see Pending).</p>" if blocked() else "")
            + (f"<p>Not settled from tickets:</p><ul>{probs}</ul>" if probs else ""))
    acc = table(["Placed", "Ticket", "Game", "Selection", "Odds", "Why not a bet"],
                [[e(l["placed"]), e(l["ticket"]), e(l["game"]), e(l["selection"]), e(l["odds"]), e(l["status"])]
                 for l in unl[:100]]) if unl else ""
    tk = sync["tickets"]
    s = tickets.summary(tk)
    rec = (f"<h2>Bet9ja tickets (all bets, whole tickets)</h2><p>{s['settled']} settled tickets: staked "
           f"{num(s['staked'], 0)}, returned {num(s['returned'], 0)} (calculated), P&amp;L <b>{num(s['pnl'], 0)}</b>"
           f"{' (' + pct(float(s['roi']), 0) + ')' if s['roi'] is not None else ''}. {s['open']} open, "
           f"{num(s['open_staked'], 0)} staked. {s['won_below_stake']} of {s['won_marked']} 'won' tickets returned "
           "less than their stake.</p>") if tk else "<p class='dim'>No Bet9ja ticket captures found.</p>"
    opts = "".join(f"<option value='{e(x['selection_record_id'])}'{' selected' if x['selection_record_id'] == rid else ''}>"
                   f"{e(x['tier'])} {e(x['event_name'])}: {e(x['selection'])} @ {e(x['bookmaker_odds'])}</option>"
                   for x in reversed([x for x in sels.values() if x["tier"] != "REJECTED"][-300:]))
    form = ("<details" + (" open" if rid else "") + "><summary>Enter a bet by hand (only if it has no ticket capture)"
            "</summary><form method='post' action='/bet' class='bet'>"
            f"<select name='selection_record_id'>{opts}</select>"
            "<input name='stake' placeholder='stake NGN' required> <input name='odds' placeholder='odds taken' required> "
            f"<input name='placed' value='{pcbf.utc(now())}'> <input name='ticket' placeholder='Bet9ja ticket ID'> "
            "<button>Save bet</button></form></details>")
    rec += betting_tables(workflow.betting_breakdown(DF, tk, [DOWNLOADS])) if tk else ""
    caps = workflow.ticket_captures(DF, [DOWNLOADS])
    guard = guard_section(betting.open_exposure(DF, now(), caps)) if tk else ""
    yours = patterns_section(betting.patterns(DF, tk, sync["legs"], now())) if tk else ""
    return ((f"<p class='msg'>{e(msg)}</p>" if msg else "") + guard + head + bt
            + ("<h2>Legs on logged games that are not bets</h2>" + acc if acc else "") + rec + yours + form)


def guard_section(g: dict) -> str:
    """Open exposure on Bet9ja: per fixture, opposing sides, caps, duplicates."""
    if not g["captured"]:
        return ("<h2>Open exposure (guard)</h2><p class='dim'>No open-bets capture yet. Press <b>Capture open bets</b> in "
                "the Bet9ja capture extension on My Bets; the guard reads the newest one.</p>")
    age = f"{g['age_hours']:.1f} h old" if g["age_hours"] is not None else ""
    stale = g["age_hours"] is not None and g["age_hours"] > 12
    cap = g["settings"]
    rows = []
    for f in g["fixtures"]:
        sides = "; ".join(f"{side['selection']} ({side['market']}) {betting.num(side['stake'])}" for side in f["sides"].values())
        flags = "<br>".join(f"<b class='err'>{e(x)}</b>" for x in f["flags"])
        rows.append([e(f["game"]), e(pcbf.utc(f["kick"])[:16].replace("T", " ")) if f["kick"] else "", len(f["tickets"]),
                     betting.num(f["stake"]), e(sides), flags])
    flagged = sum(1 for f in g["fixtures"] if f["flags"])
    dups = "".join(f"<li>{len(grp)} identical slips: " + ", ".join(f"{e(t['id'])} ({e(t['placed_raw'])}, {betting.num(t['stake'])})" for t in grp)
                   + "</li>" for grp in g["duplicates"])
    return (f"<h2>Open exposure (guard)</h2><p>From the open-bets capture of {e(g['captured'][:16].replace('T', ' '))} UTC"
            f" ({age}){' <b class=err>: capture again before staking, this is stale</b>' if stale else ''}: "
            f"{g['open_tickets']} open tickets, {betting.num(g['open_stake'])} staked, {len(g['fixtures'])} fixtures, "
            f"{flagged} flagged. Stake per fixture counts every fold a leg sits in (a leg in a 10-leg doubles ticket at "
            f"unit 3 carries 27). Caps: {cap['max_open_tickets_per_fixture']} open tickets per fixture"
            + (f", {betting.num(Decimal(str(cap['max_open_stake_per_fixture'])))} open stake per fixture" if cap.get("max_open_stake_per_fixture") else "")
            + f" (set in <code>{betting.GUARD_FILE}</code> in the data folder). Opportunities shows the same warning on any "
              "shortlist or WATCH row whose game is already open.</p>"
            + (f"<p class='err'>Duplicate slips:</p><ul>{dups}</ul>" if dups else "")
            + "<details" + (" open" if flagged else "") + f"><summary>Open fixtures ({len(g['fixtures'])}; flagged first)</summary>"
            + table(["Game", "Kickoff UTC", "Tickets", "Open stake", "Sides held", "Flags"],
                    sorted(rows, key=lambda r: (not r[5], -float(r[3].replace(',', ''))))[:200], "num") + "</details>")


def patterns_section(p: dict) -> str:
    """Your betting: realised results with stake-weighted CLV beside them."""
    clv = lambda r: (pct(r["wclv"] / 100) if r.get("wclv") is not None else "") + (
        f" <span class='dim'>({r['clv_cover']:.0%})</span>" if r.get("clv_cover") else "")
    pnl = lambda r: f"<b class='{'pos' if r['pnl'] > 0 else 'neg' if r['pnl'] < 0 else ''}'>{betting.num(r['pnl'])}</b>"
    roi = lambda r: pct(r["roi"], 0) if r.get("roi") is not None else ""
    leak = lambda r: f"{r['leak_share']:.0%}" if r.get("leak_share") is not None else ""
    head = ["", "Tickets", "Settled", "Won", "Staked", "Returned", "P&L", "ROI", "CLV (cover)", "Stake on unpriced or WATCH legs"]
    shape_rows = [[e(r["key"]), r["tickets"], r["settled"], r["won"], betting.num(r["staked"]), betting.num(r["returned"]),
                   pnl(r), roi(r), clv(r), leak(r)] for r in p["by_shape"]]
    fold_rows = [[e(r["fold"]), e(r["tier"]), betting.num(r["stake"]), clv(r)] for r in p["by_fold_tier"]]
    tier_rows = [[e(r["key"]), r["tickets"], r["settled"], r["won"], betting.num(r["staked"]), betting.num(r["returned"]),
                  pnl(r), roi(r), clv(r)] for r in p["by_tier"]]
    block_rows = [[e(r["key"]), r["tickets"], betting.num(r["leg_stake"]), leak(r), clv(r), r["settled"], pnl(r), roi(r)]
                  for r in p["by_block"]]
    h = p["hedge_total"]
    hedge_rows = [[e(x["game"]), e(x["market"]), e(" / ".join(x["sides"].values())), len(x["tickets"]), betting.num(x["stake"]),
                   betting.num(x["singles_pnl"]) if x["singles_settled"] else ""] for x in p["hedges"]]
    after_rows = [[e(r["key"]), r["days"], r["tickets"], betting.num(r["stake"]), betting.num(r["mean_stake"]), leak(r), clv(r)]
                  for r in p["after"]]
    return ("<h2>Your betting</h2><p class='dim'>" + e(p["clv_note"]) + " ROI is what happened; CLV is whether the price "
            "was good. With few settled tickets, trust CLV first. 'Unpriced or WATCH legs' is the share of stake on legs the "
            "rulebook never offered as bets.</p>"
            "<h3>By ticket shape</h3>" + table(head, shape_rows, "num")
            + "<h3>Stake by fold and the tier of the leg</h3><p class='dim'>A negative-CLV leg in a double or treble multiplies its "
              "drag; this is where that stake sits.</p>" + table(["Fold", "Leg tier", "Stake carried", "CLV (cover)"], fold_rows, "num")
            + "<h3>Singles on logged games, by the tier staked</h3>" + table(head[:9], tier_rows, "num")
            + "<h3>By time of day placed (Bet9ja page time)</h3><p class='dim'>A discipline measure, not a luck table: when the "
              "unpriced share is high and CLV low, that is the session that leaks.</p>"
            + table(["Block", "Tickets", "Leg stake", "Unpriced or WATCH share", "CLV (cover)", "Settled", "P&L", "ROI"], block_rows, "num")
            + f"<h3>Self-hedging</h3><p>Fixtures where opposing selections of the same market were held on different tickets: "
              f"<b>{h['fixtures']}</b>, carrying {betting.num(h['stake'])} of stake; singles part P&amp;L on the {h['singles_settled']} "
              f"settled ones <b>{betting.num(h['singles_pnl'])}</b>. Each such fixture pays Bet9ja's margin once per side.</p>"
            + (table(["Game", "Market", "Sides held", "Tickets", "Stake carried", "Singles P&L"], hedge_rows, "num") if hedge_rows else "")
            + "<h3>Staking after a losing day against after a winning day</h3>"
            + table(["", "Days", "Tickets", "Stake", "Mean stake per ticket", "Unpriced or WATCH share", "CLV (cover)"], after_rows, "num"))


def betting_tables(b: dict) -> str:
    def rows(rs, label=lambda k: k):
        out = []
        for r in rs:
            pnl = f"<b class='{'pos' if r['pnl'] > 0 else 'neg' if r['pnl'] < 0 else ''}'>{num(r['pnl'], 0)}</b>"
            out.append([e(label(r["key"])), r["settled"], r["won"], num(r["staked"], 0), num(r["returned"], 0), pnl,
                        pct(float(r["roi"]), 0) if r["roi"] is not None else "", r["open"], num(r["open_staked"], 0)])
        return out
    head = ["", "Settled", "Won", "Staked", "Returned", "P&L", "ROI", "Open", "Open stake"]
    week = lambda k: k if k == "unknown" else "week of " + datetime.strptime(k, "%Y-%m-%d").strftime("%d %b")
    singles = [[e(r["key"]), r["bets"], r["settled"], r["won"], num(r["staked"], 0), num(r["returned"], 0),
                f"<b>{num(r['pnl'], 0)}</b>", pct(r["roi"], 0) if r["roi"] is not None else ""]
               for r in b["singles_by_sport"]]
    return ("<h3>By week (week the ticket was placed)</h3>" + table(["Week"] + head[1:], rows(b["by_week"], week), "num")
            + "<h3>By sport</h3><p class='dim'>A ticket's sport is its games' sport, found by matching team names to "
              "your Bet9ja sport walks; games from several sports make it <i>mixed</i>, games never walked are "
              "<i>unknown</i>.</p>" + table(["Sport"] + head[1:], rows(b["by_sport"]), "num")
            + ("<h3>Singles on games the app logged, by sport</h3><p class='dim'>The part of your betting that tests "
               "the app's prices.</p>" + table(["Sport", "Bets", "Settled", "Won", "Staked", "Returned", "P&L", "ROI"],
                                                singles, "num") if singles else ""))


# ------------------------------------------------------------------ server

NAV = [("/", "Opportunities"), ("/pending", "Pending"), ("/performance", "Performance")]
MORE = [("/bets", "Bets"), ("/selections", "Full log")]

CSS = """
:root{--bg:#f6f6f4;--card:#fff;--fg:#1d1d1b;--dim:#85857f;--line:#e6e6e2;--pos:#16794a;--neg:#b42318;--acc:#1f5fbf}
@media (prefers-color-scheme:dark){:root{--bg:#151515;--card:#1f1f1f;--fg:#ececec;--dim:#8f8f8f;--line:#2e2e2e;--pos:#4cc38a;--neg:#ff6b5e;--acc:#7aa7ff}}
body{font:14px/1.45 system-ui,sans-serif;margin:0 auto;max-width:1200px;padding:16px;color:var(--fg);background:var(--bg)}
header{display:flex;gap:18px;align-items:baseline;flex-wrap:wrap;margin-bottom:10px}
header strong{font-size:18px} nav a{margin-right:12px;color:var(--dim);text-decoration:none;font-weight:600}
nav a.on{color:var(--fg);border-bottom:2px solid var(--fg)} .r{margin-left:auto;color:var(--dim);font-size:12px}
h2{font-size:15px;margin:24px 0 8px} a{color:var(--acc)}
.tw{overflow-x:auto} table{border-collapse:collapse;width:100%;background:var(--card)}
th,td{padding:5px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{color:var(--dim);font-size:12px} table.num td:not(:first-child){text-align:right}
textarea{width:100%;box-sizing:border-box;font:12px ui-monospace,monospace;background:var(--card);color:var(--fg);border:1px solid var(--line)}
button{padding:6px 14px;font-weight:600;cursor:pointer} input,select{padding:5px;max-width:100%}
.PICK,.PM_PAPER{color:var(--pos)} .PM_PAPER{font-style:italic} .REJECTED{color:var(--neg)} .RESEARCH{color:var(--dim)} .dim{color:var(--dim)}
.err{color:var(--neg)} .msg{color:var(--pos)} .pos{color:var(--pos)} .neg{color:var(--neg)} code{font-size:11px;color:var(--dim)}
.gate{padding:10px 12px;border-radius:8px;background:var(--card);border-left:4px solid var(--neg);margin:8px 0}
.gate.UNLOCKED{border-left-color:var(--pos)} details{margin-top:12px} label{margin-right:10px}
form.inline{display:inline-block;margin:0 4px 0 0} .banner{padding:10px 12px;border-radius:8px;background:var(--card);
border-left:4px solid var(--neg);margin:8px 0} nav .more{font-weight:400} h3{font-size:14px;margin:16px 0 6px}
"""


def layout(path, body):
    nav = "".join(f"<a class='{'on' if p == path else ''}' href='{p}'>{t}</a>" for p, t in NAV)
    nav += "".join(f"<a class='more {'on' if p == path else ''}' href='{p}'>{t}</a>" for p, t in MORE)
    reason = blocked()
    banner = (f"<div class='banner'><b>Read-only.</b> {e(reason)} <a href='/pending'>Pending</a></div>" if reason else "")
    stop = form_button("/stop", "Stop PredictBot")
    return (f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>PredictBot</title><style>{CSS}</style></head><body><header><strong>PredictBot</strong><nav>{nav}</nav>"
            f"<span class='r'>{e(DF.host)} · app {schemas.APP_VERSION} · data v{DF.data_version()} · {e(str(DF.root))} {stop}</span>"
            f"</header>{banner}{body}</body></html>")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        t0 = time.perf_counter()
        if urlparse(self.path).path == "/walker-targets.json":   # polled every minute by both walkers: never waits, never computes
            self.send_targets()
        else:
            with LOCK:
                self._get()
        took = time.perf_counter() - t0
        if took > 2:
            print(f"GET {self.path} took {took:.1f}s")

    def do_POST(self):
        if urlparse(self.path).path == "/walker-upload":   # saves a file and wakes the loop: never waits for a page
            return self._post()
        with LOCK:
            self._post()
            if urlparse(self.path).path != "/update":
                WAKE.set()                # a decision or record was written: the loop re-prices and redraws the
                                          # picture within about a minute; pages keep the last picture meanwhile

    def _get(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        msg = (q.get("msg") or [""])[0]
        pages = {"/": lambda: page_opportunities(msg), "/pending": lambda: page_pending(msg),
                 "/performance": lambda: page_performance(msg),
                 "/pack": lambda: page_pack("research"), "/settle": lambda: page_pack("settle"),
                 "/selections": lambda: page_selections(q), "/bets": lambda: page_bets(msg, (q.get("rid") or [""])[0])}
        if u.path == "/walker-targets.json":
            return self.send_targets()
        if u.path not in pages:
            return self.send_error(404)
        try:
            self.send(layout(u.path, pages[u.path]()))
        except InvalidRecord as exc:
            self.send(layout(u.path, f"<p class='err'>{e(str(exc))}</p>"))

    def send_json(self, status: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _post(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length", 0))
        if u.path == "/walker-upload":            # the walkers send finished captures here
            try:
                return self.send_json(200, accept_walk(self.rfile.read(n)))
            except InvalidRecord as exc:
                return self.send_json(409, {"error": str(exc)})
        form = parse_qs(self.rfile.read(n).decode("utf-8"), keep_blank_values=True)
        get = lambda k: (form.get(k) or [""])[0]
        try:
            if u.path == "/walk-now":
                _walk_now_load()
                WALK_NOW["at"] = now()
                _walk_now_save()
                return self.redirect("/", "Walk requested. The Bet9ja walker starts within a minute and takes 20 to 40 minutes "
                                          "over its sports; the odds walker follows once those files have landed, another 10 "
                                          "to 20 minutes. Reload after about 45 minutes: the status line under the buttons "
                                          "shows where it has got to, and the shortlist is then priced on fresh captures.")
            if u.path == "/pack":
                workflow.create_pack(DF, now(), set(form.get("sport") or []) or None, [DOWNLOADS])
                return self.redirect("/pack")
            if u.path == "/reply":
                return self.send(layout("/pack", page_reply_result(workflow.apply_reply(DF, get("reply"), now()))))
            if u.path == "/settlepack":
                if workflow.create_settle_pack(DF, now()):
                    return self.redirect("/settle")
                return self.send(layout("/pending", page_pending("No finished fixtures to settle yet (3h after kickoff).")))
            if u.path == "/settle":
                r = workflow.apply_settlement(DF, get("reply"), now())
                body = (f"<p class='err'>{e(r['error'])}</p>" if r.get("error") else
                        f"<p class='msg'>Settled {r['settled']} selections, {r['closing']} closing prices.</p>"
                        + table(["Code", "Problem", "Line"], [[e(a), e(b), e(c)] for a, b, c in r["problems"]])
                        + (f"<p class='dim'>Skipped: {e(str(r['skipped']))}</p>" if r["skipped"] else ""))
                return self.send(layout("/pending", body))
            if u.path == "/bet":
                workflow.record_bet(DF, get("selection_record_id"), get("stake"), get("odds"), get("placed"),
                                    get("ticket"))
                return self.redirect("/bets", "Bet saved.")
            if u.path == "/recheck":
                r = workflow.recheck_selection(DF, get("rid"), get("odds"), now())
                return self.redirect("/", f"Recheck saved: {r['rechecked_odds']} gives edge "
                                          f"{float(r['edge_pct']) * 100:+.1f}%, {r['tier']} (min odds {r['min_odds']}).")
            if u.path == "/matchreview":
                workflow.record_match_review(DF, get("event_id"), get("quote_key"), get("decision"), now(),
                                             get("event_name"), get("quote_event"), get("source"))
                return self.redirect("/pending", "Match decision saved. Accepted matches are priced within about a "
                                                 "minute; Opportunities shows them after that.")
            if u.path == "/rule":
                workflow.record_rule(DF, get("key"), get("status"), now(), get("note"))
                return self.redirect("/pending", "Settlement rule saved.")
            if u.path == "/evidence":
                workflow.record_evidence_review(DF, get("decision"), get("summary"), now(), get("pm") == "yes",
                                                get("reviewer"))
                return self.redirect("/performance", "Evidence review saved.")
            if u.path == "/handover":
                backup = DF.confirm_handover(now())
                return self.redirect("/pending", f"{DF.host} is now the designated writer. Records backed up to "
                                                 f"{backup.relative_to(DF.root)}.")
            if u.path == "/update":
                LAST_AUTO.update(at=now(), message=update_now())
                return self.redirect("/", "Updated.")
            if u.path == "/stop":
                DF.release_session(now())
                threading.Thread(target=SERVER.shutdown, daemon=True).start()
                return self.send("<!doctype html><meta charset='utf-8'><title>PredictBot stopped</title>"
                                 f"<style>{CSS}</style><h2>PredictBot stopped on {e(DF.host)}</h2><p>Before using the "
                                 "other laptop, wait until OneDrive shows <b>Up to date</b> on both.</p>")
            if u.path == "/merge":
                done = DF.merge_conflict_copies()
                return self.redirect("/pending", "Merged: " + ", ".join(f"{f} (+{n} rows)" for f, n in done))
        except InvalidRecord as exc:
            return self.send(layout(u.path, f"<p class='err'>{e(str(exc))}</p>"))
        self.send_error(404)

    def send_targets(self):
        """The walkers' view: the targets from the last update plus the walk
        request. Served from the snapshot alone (31 Oct 2026: computing
        targets on demand, under the page lock, took 40 to 140 s per poll
        and queued every page behind it). Before the first update the walkers
        get a 503 and try again a minute later."""
        targets = SNAPSHOT.get("targets")
        if not targets:
            return self.send_json(503, {"error": "the app is still running its first update; the walkers try again in a minute",
                                        **walk_now_status(now())})
        body = json.dumps({**targets, **walk_now_status(now())}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, where, msg=""):
        from urllib.parse import quote
        self.send_response(303)
        self.send_header("Location", where + (f"?msg={quote(msg)}" if msg else ""))
        self.end_headers()

    def send(self, body):
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    """Holding the port is the per-laptop lock: a second copy cannot bind it.
    Windows lets SO_REUSEADDR sockets share a port, so use exclusive use there."""
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        # A browser or the walker closing its connection mid-response is not
        # an error worth a stack trace in the console.
        if isinstance(sys.exc_info()[1], (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def open_server(port: int = PORT) -> Server | None:
    """The app's server, or None if PredictBot already runs on this laptop."""
    try:
        return Server(("127.0.0.1", port), Handler)
    except OSError:
        return None


def host_name() -> str:
    return os.environ.get("COMPUTERNAME") or socket.gethostname() or "this laptop"


def heartbeat_loop(stop: threading.Event) -> None:
    taken = False
    while not stop.wait(60):
        try:
            ok = DF.heartbeat(now())
        except OSError as exc:        # 1 Dec 2026: a OneDrive lock killed this thread; a missed beat is retried next minute
            print(f"heartbeat skipped: {type(exc).__name__}: {exc}")
            continue
        if not ok and not taken:
            print("Another laptop has taken over the data folder; this app is now read-only.")
        taken = not ok


def main():
    global DF, SERVER
    url = f"http://localhost:{PORT}"
    server = SERVER = open_server()
    if server is None:
        print(f"PredictBot is already running on this laptop (port {PORT} is taken): opening {url}")
        webbrowser.open(url)
        return
    DF = DataFolder(data_root(), host_name())
    other = DF.claim_session(now())
    if other:
        print(f"{other.get('host')} is the designated writer. This laptop is read-only until you hand over on the "
              "Pending page (after stopping PredictBot there and seeing OneDrive Up to date).")
    if not DF.write_block():
        for csv_path in sorted(DF.root.glob("pcbf-ledger*.csv")):
            added = workflow.import_pcbf_ledger(DF, csv_path, now())["imported"]
            if added:
                print(f"Imported {len(added)} rows from {csv_path.name}")
    print(f"Data folder: {DF.root}\nPredictBot running at {url} on {DF.host}.\nStop it with the Stop PredictBot "
          "button (or Ctrl+C here) before switching laptops.")
    stop = threading.Event()
    threading.Thread(target=heartbeat_loop, args=(stop,), daemon=True).start()
    threading.Thread(target=auto_update_loop, args=(stop,), daemon=True).start()
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        DF.release_session(now())
        print("Stopped. Wait for OneDrive to show Up to date before using the other laptop.")


if __name__ == "__main__":
    main()
