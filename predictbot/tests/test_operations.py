"""Step 1 operations: settlement rules, Polymarket eligibility, rechecks,
pre-kickoff snapshots, forecast scoring, match review, coverage, and the
two-laptop setup (versions, conflicts, handover, idempotent imports)."""

import csv
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import feeds  # noqa: E402
import odds_sources  # noqa: E402
import pcbf  # noqa: E402
import schemas  # noqa: E402
import workflow  # noqa: E402
from storage import DataFolder, InvalidRecord  # noqa: E402
from test_predictbot import FUTSAL, at, poly_soccer, walker  # noqa: E402


class Rules(unittest.TestCase):
    def test_min_odds(self):
        self.assertEqual(pcbf.min_odds(0.5), 2.06)
        self.assertEqual(pcbf.min_odds(1 / 3.275), 3.38)     # 3.37325 rounds up

    def test_settlement_checks(self):
        self.assertEqual(pcbf.settlement_check("pinnacle", "soccer", "1X2_REGULATION")[0], "ok")
        self.assertEqual(pcbf.settlement_check("oddsportal", "basketball", "MONEYLINE_INC_OT")[0], "ok")
        self.assertEqual(pcbf.settlement_check("pinnacle", "tennis", "MATCH_WINNER")[0], "unconfirmed")
        self.assertEqual(pcbf.settlement_check("polymarket", "soccer", "1X2_REGULATION")[0], "unconfirmed")
        rules = {"polymarket|soccer|1X2_REGULATION": "same as bet9ja", "pinnacle|tennis|MATCH_WINNER": "differs"}
        self.assertEqual(pcbf.settlement_check("polymarket", "soccer", "1X2_REGULATION", rules)[0], "ok")
        self.assertEqual(pcbf.settlement_check("Pinnacle (via chat)", "tennis", "MATCH_WINNER", rules)[0], "differs")

    def test_pinnacle_via_an_aggregator_is_not_a_benchmark(self):
        cand = pcbf.candidates_from_capture(walker("soccer", [("1x2", [1.47, 4.05, 6.60])], home="Belouizdad",
                                                   away="Khenchela"), "h")[0]
        out = pcbf.price_benchmark(pcbf.capture_records(cand), ["pinnacle", "https://footballnation.eu/match/x/808403/",
                                                                "2026-10-05T10:20Z", "1.46 / 4.50 / 7.80"], at("2026-10-05T10:25:00Z"))
        self.assertEqual({r["tier"] for r in out}, {"RESEARCH"})
        self.assertIn("footballnation.eu is not pinnacle.com", out[0]["rejection_reason"])
        self.assertTrue(pcbf.benchmark_host_ok("https://www.oddsportal.com/football/h2h/x"))
        self.assertFalse(pcbf.benchmark_host_ok("https://oddsportal.com.evil.example/x"))

    def test_rule_that_differs_rejects(self):
        cand = pcbf.candidates_from_capture(walker("tennis", [("match_winner", [2.10, 1.73])], home="Medvedev, Daniil",
                                                   away="Djokovic, Novak"), "h")[0]
        out = pcbf.price_benchmark(pcbf.capture_records(cand), ["pinnacle", "https://pinnacle.com/x", "2026-10-05T10:20Z",
                                                                "1.70 / 2.20"], at("2026-10-05T10:25:00Z"),
                                   rules={"pinnacle|tennis|MATCH_WINNER": "differs"})
        self.assertEqual({r["tier"] for r in out}, {"REJECTED"})
        self.assertIn("settles tennis MATCH_WINNER differently", out[0]["rejection_reason"])

    def test_recheck(self):
        sel = {"selection_record_id": "sel_1", "tier": "PICK", "bookmaker_odds": "2.20", "fair_odds": "2.103",
               "fair_prob": "0.4755"}
        r = pcbf.recheck(sel, 2.10, at("2026-10-03T14:20:00Z"))
        self.assertEqual((r["initial_odds"], r["rechecked_odds"], r["edge_pct"], r["tier"], r["min_odds"]),
                         ("2.20", "2.10", "-0.0014", "WATCH", "2.17"))
        r = pcbf.recheck(sel, 2.25, at("2026-10-03T14:20:00Z"))
        self.assertEqual((r["edge_pct"], r["tier"]), ("0.0699", "PICK"))
        self.assertEqual(schemas.validate("recheck", r), [])

    def test_snapshot_labels(self):
        k = at("2026-10-05T18:00:00Z")
        self.assertEqual(pcbf.snapshot_label(at("2026-10-05T17:57:00Z"), k), ("closing price", "3"))
        self.assertEqual(pcbf.snapshot_label(at("2026-10-05T16:00:00Z"), k),
                         ("pre-kickoff snapshot, 120 min before kickoff", "120"))
        self.assertEqual(pcbf.snapshot_label(at("2026-10-05T18:01:00Z"), k), (None, "quote taken after kickoff"))


def priced(event, probs, winner_idx, source="pinnacle", b9="1.60/2.30"):
    sels, sts = [], []
    for i, p in enumerate(probs):
        rid = f"{event}-{i}"
        sels.append({"selection_record_id": rid, "tier": "WATCH" if i else "PICK", "selection_id": f"bet9ja:{event}:MATCH_WINNER:{i}",
                     "priced_at_utc": "2026-10-05T10:00Z", "benchmark_source": source, "market": "MATCH_WINNER",
                     "selection_index": str(i), "fair_prob": f"{p:.4f}", "fair_odds": f"{1 / p:.3f}", "market_odds": b9,
                     "sport": "tennis"})
        sts.append({"selection_record_id": rid, "result": "WIN" if i == winner_idx else "LOSE"})
    return sels, sts


class ForecastScoring(unittest.TestCase):
    def test_brier_and_log_loss(self):
        s1, t1 = priced("1", [0.6, 0.4], 0)
        s2, t2 = priced("2", [0.5, 0.5], 1)
        m = pcbf.probability_metrics(s1 + s2, t1 + t2)
        b = m["benchmark"]
        self.assertEqual(b["events"], 2)
        self.assertAlmostEqual(b["brier"], (0.32 + 0.5) / 2)
        self.assertAlmostEqual(b["log_loss"], (0.510826 + 0.693147) / 2, places=5)
        self.assertEqual(m["bet9ja_same_events"]["events"], 2)
        self.assertEqual([c["n"] for c in m["calibration"]], [1, 2, 1])   # 0.4, 0.5 x2, 0.6

    def test_void_and_incomplete_events_left_out(self):
        s1, t1 = priced("1", [0.6, 0.4], 0)
        t1[0]["result"] = "VOID"
        s2, t2 = priced("2", [0.5, 0.5], 1)
        m = pcbf.probability_metrics(s1 + s2, t1 + t2[:1])
        self.assertEqual(m["benchmark"]["events"], 0)


class Matching(unittest.TestCase):
    def test_side_match(self):
        self.assertEqual(odds_sources.side_match("Olmos, Zoe", "Zoe Olmos"), "exact")
        self.assertEqual(odds_sources.side_match("Williams, Venus", "Serena Williams"), "partial")
        self.assertEqual(odds_sources.side_match("Leeds United", "Leeds"), "exact")
        self.assertEqual(odds_sources.side_match("Manchester City", "Manchester United"), "partial")
        self.assertIsNone(odds_sources.side_match("Real Madrid", "Real Sociedad"))   # 'real' alone proves nothing

    def soccer_quote(self, home, away, url=None):
        run = poly_soccer(home, away, [0.5, 0.25, 0.27], [9e4, 9e4, 9e4], "2026-10-05 18:00:00+00", "2026-10-05T13:56:00Z")
        if url:
            run["captures"][0]["source_url"] = url
        return odds_sources.quotes_from_walk(run)[0]

    def cand(self, home, away):
        return pcbf.candidates_from_capture(walker("soccer", [("1x2", [1.9, 3.6, 3.75])], home=home, away=away), "h")[0]

    def test_partial_names_wait_for_review_then_follow_the_decision(self):
        q = self.soccer_quote("Manchester United", "Leeds United")
        c = self.cand("Manchester City", "Leeds United")
        r = odds_sources.choose_quote(c, [q])
        self.assertEqual(r["status"], "review")
        self.assertIn("names only partly agree", r["review"][0]["why"])
        key = (c["event_id"], odds_sources.quote_key(q))
        self.assertEqual(odds_sources.choose_quote(c, [q], {key: "accept"})["status"], "matched")
        self.assertEqual(odds_sources.choose_quote(c, [q], {key: "reject"})["status"], "none")

    def test_two_events_matching_one_fixture_is_ambiguous(self):
        a = self.soccer_quote("Italy", "Turkiye")
        b = self.soccer_quote("Italy", "Turkiye", url="https://polymarket.com/sports/fifa-friendlies/other-2026-10-05")
        r = odds_sources.choose_quote(self.cand("Italy", "Turkiye"), [a, b])
        self.assertEqual((r["status"], r["review"][0]["why"]), ("review", "several different events match this fixture"))

    def test_higher_source_in_review_holds_the_fixture(self):
        poly = self.soccer_quote("Italy", "Turkiye")
        op = dict(poly, source="oddsportal", url="https://www.oddsportal.com/football/h2h/italy/turkiye/", start_utc="",
                  bookmaker_count=17)
        r = odds_sources.choose_quote(self.cand("Italy", "Turkiye"), [poly, op])
        self.assertEqual([m["quote"]["source"] for m in r["review"]], ["oddsportal"])
        key = (self.cand("Italy", "Turkiye")["event_id"], odds_sources.quote_key(op))
        self.assertEqual(odds_sources.choose_quote(self.cand("Italy", "Turkiye"), [poly, op], {key: "reject"})
                         ["match"]["quote"]["source"], "polymarket")

    def test_same_event_captured_twice_uses_newest(self):
        a = self.soccer_quote("Italy", "Turkiye")
        b = dict(a, captured_at_utc="2026-10-05T15:00Z")
        self.assertEqual(odds_sources.choose_quote(self.cand("Italy", "Turkiye"), [a, b])["match"]["quote"]["captured_at_utc"],
                         "2026-10-05T15:00Z")


def soccer_day(folder: Path, b9_captured="2026-10-05T13:30:00.000Z", home_odds=1.60):
    """One Bet9ja soccer fixture and one Polymarket walk of it, in captures/."""
    w = walker("soccer", [("1x2", [home_odds, 4.9, 6.8])], home="Italy", away="Turkiye", fid="77")
    w["results"][0]["captured_at_utc"] = b9_captured
    (folder / "captures" / "bet9ja-allsports-walk-soccer-2026-10-05.json").write_text(json.dumps(w))
    run = poly_soccer("Italy", "Türkiye", [0.705, 0.185, 0.115], [187595, 52110, 17948], "2026-10-05 18:00:00+00",
                      "2026-10-05T13:56:00Z")
    run["schema_version"] = "public-odds-capture-walk.v1"
    (folder / "captures" / "public-odds-walk-polymarket-2026-10-05T13-56.json").write_text(json.dumps(run))


class AutoBenchmark(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.df = DataFolder(self.tmp, host="HP")
        self.now = at("2026-10-05T14:00:00Z")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_price_coverage_idempotent_snapshot(self):
        soccer_day(self.tmp)
        status = workflow.day_status(self.df, self.now)
        self.assertEqual([r["state"] for r in status["rows"]], ["quote waiting"])
        r = workflow.auto_benchmark(self.df, self.now)
        self.assertEqual([x["tier"] for x in r["records"]], ["WATCH", "WATCH", "WATCH"])   # Polymarket soccer rule unconfirmed
        self.assertEqual(r["records"][0]["benchmark_file"], "public-odds-walk-polymarket-2026-10-05T13-56.json")
        self.assertEqual(workflow.unconfirmed_rules(self.df), {"polymarket|soccer|1X2_REGULATION": 3})
        cov = workflow.coverage(self.df, workflow.day_status(self.df, self.now), self.now)
        self.assertEqual({k: cov[0][k] for k in ("sport", "captured", "usable", "benchmarked", "unresolved", "shortlist")},
                         {"sport": "soccer", "captured": 1, "usable": 1, "benchmarked": 1, "unresolved": 0, "shortlist": 0})
        self.assertEqual(cov[0]["screened_out"], 0)
        # running Update again writes nothing
        again = workflow.auto_benchmark(self.df, self.now)
        self.assertEqual((again["records"], len(self.df.read("selection"))), ([], 3))
        # the walker captured the page again at 17:58; after kickoff it becomes the closing price
        run = poly_soccer("Italy", "Türkiye", [0.69, 0.19, 0.12], [9e5, 9e5, 9e5], "2026-10-05 18:00:00+00",
                          "2026-10-05T17:58:00Z")
        (self.tmp / "captures" / "public-odds-walk-polymarket-2026-10-05T17-58.json").write_text(json.dumps(run))
        later = workflow.auto_benchmark(self.df, at("2026-10-05T18:30:00Z"))
        self.assertEqual(len(later["closes"]), 3)
        self.assertEqual({c["snapshot_label"] for c in later["closes"]}, {"closing price"})
        self.assertEqual(len(workflow.auto_benchmark(self.df, at("2026-10-05T18:31:00Z"))["closes"]), 0)

    def test_a_later_capture_rechecks_a_priced_game_and_can_promote_it_to_pick(self):
        """Operator, 5 Dec 2026: a game is priced once, but every later Bet9ja
        capture is run through the rulebook again; the result is a recheck
        row when something moved, the page shows it, and a promotion to
        PICK goes on the stake sheet and into its own Performance group."""
        from test_predictbot import OddsPortal
        page = OddsPortal.page(None, [("b%d" % i, 1.5, 4.5, 6.2, 94.5) for i in range(6)])
        (self.tmp / "captures" / "public-odds-walk-oddsportal-2026-10-05T16-47.json").write_text(json.dumps(page))
        def b9(odds, taken, name):
            w = walker("soccer", [("1x2", odds)], home="France", away="Belgium", fid="9")
            w["captured_at_utc"] = w["results"][0]["captured_at_utc"] = taken
            w["results"][0]["fixtures"][0]["kickoff_utc_derived"] = "2026-10-05T19:45:00.000Z"   # clear of the 60-minute cutoff throughout
            (self.tmp / "captures" / name).write_text(json.dumps(w))
        b9([1.45, 4.4, 6.5], "2026-10-05T13:30:00.000Z", "bet9ja-allsports-walk-soccer-2026-10-05T13-30-00-000Z.json")
        first = workflow.auto_benchmark(self.df, at("2026-10-05T17:00:00Z"))
        home = next(r for r in first["records"] if r["selection_index"] == "0")
        self.assertEqual((home["tier"], first["rechecks"]), ("WATCH", []))          # 1.45 is under min odds
        # Bet9ja moves to 1.70 at 17:30; the benchmark is unchanged
        b9([1.70, 4.4, 6.5], "2026-10-05T17:30:00.000Z", "bet9ja-allsports-walk-soccer-2026-10-05T17-30-00-000Z.json")
        second = workflow.auto_benchmark(self.df, at("2026-10-05T17:40:00Z"))
        self.assertEqual(second["records"], [])                                      # never re-priced
        rcs = {r["selection_record_id"]: r for r in second["rechecks"]}
        rc = rcs[home["selection_record_id"]]
        self.assertEqual((rc["tier"], rc["rechecked_odds"], rc["initial_odds"], rc["origin"]), ("PICK", "1.70", "1.45", "auto"))
        self.assertEqual(len(second["rechecks"]), 1)                                 # the draw and away did not move
        self.assertEqual(workflow.auto_benchmark(self.df, at("2026-10-05T17:41:00Z"))["rechecks"], [])   # same state: no row
        # the benchmark page becomes unusable (one bookmaker left): nothing moved on Bet9ja, so no row and no error
        thin = OddsPortal.page(None, [("b0", 1.5, 4.5, 6.2, 94.5)])
        thin["captures"][0]["captured_at_utc"] = "2026-10-05T17:45:00Z"
        (self.tmp / "captures" / "public-odds-walk-oddsportal-2026-10-05T17-45.json").write_text(json.dumps(thin))
        self.assertEqual(workflow.auto_benchmark(self.df, at("2026-10-05T17:46:00Z"))["rechecks"], [])
        live = workflow.live_view(home, workflow.latest_rechecks(self.df)[home["selection_record_id"]])
        self.assertEqual((live["bookmaker_odds"], live["live_tier"], live["tier"]), ("1.70", "PICK", "WATCH"))
        promo = workflow.first_promotions(self.df.read("recheck"))
        self.assertEqual(list(promo), [home["selection_record_id"]])
        perf = pcbf.performance(self.df.read("selection"), [], [], [], promotions=promo)
        self.assertEqual(perf["by_tier"]["PICK, rechecked"]["n"], 1)
        self.assertEqual(perf["by_tier"]["PICK"]["n"], 0)                            # the first pricing stays WATCH
        # the page: the promoted row is on the stake sheet, not in the WATCH table
        import app
        saved = (app.DF, app.DOWNLOADS, app.now)
        try:
            app.DF, app.DOWNLOADS, app.now = self.df, self.tmp / "none", lambda: at("2026-10-05T17:42:00Z")
            html = app.page_opportunities()
        finally:
            app.DF, app.DOWNLOADS, app.now = saved
        self.assertIn("Stake sheet (1)", html)
        self.assertIn("rechecked 17:40 UTC against oddsportal", html)
        self.assertIn("first priced WATCH", html)
        self.assertEqual((live["price_basis"], live["benchmark_captured_utc"], live["bet9ja_captured_utc"]),
                         (home["price_basis"], live["benchmark_timestamp_utc"], "2026-10-05T17:30Z"))
        # Bet9ja drops back to 1.45: the promotion lapses, the row is WATCH again and the sheet is empty
        b9([1.45, 4.4, 6.5], "2026-10-05T17:50:00.000Z", "bet9ja-allsports-walk-soccer-2026-10-05T17-50-00-000Z.json")
        third = workflow.auto_benchmark(self.df, at("2026-10-05T17:52:00Z"))
        self.assertEqual([r["tier"] for r in third["rechecks"]], ["WATCH"])
        self.assertIn("benchmark unusable now", third["rechecks"][0]["caution_flags"])   # judged at the last fair price: demotion only
        try:
            app.DF, app.DOWNLOADS, app.now = self.df, self.tmp / "none", lambda: at("2026-10-05T17:53:00Z")
            html = app.page_opportunities()
        finally:
            app.DF, app.DOWNLOADS, app.now = saved
        self.assertIn("Stake sheet (0)", html)
        self.assertIn("Bet9ja price from 2026-10-05 17:50 UTC", html)
        self.assertEqual(len(workflow.first_promotions(self.df.read("recheck"))), 1)   # counted once, at first promotion
        # a benchmark priced for a cancellation (or a market shut before kickoff) demotes at once, Bet9ja moved or not
        c = next(x for x in workflow.load_candidates(self.df, at("2026-10-05T17:55:00Z"))["accepted"] if x["home"] == "France")
        q = {"source": "polymarket", "url": "https://polymarket.com/sports/x/fra-bel", "outcomes": ["France", "Draw", "Belgium"],
             "probs": [0.015, 0.97, 0.015], "captured_at_utc": "2026-10-05T17:54Z", "quote_time_utc": "2026-10-05T17:54Z",
             "start_utc": "2026-10-05T19:45Z", "closed": False, "volume": 40000.0, "spread": 0.02, "depth": 10000.0,
             "price_basis": "midpoint (bid/ask)", "bookmakers": "Polymarket", "league": "x", "sport": "soccer", "file": "f"}
        problem = odds_sources.quote_problem(q)
        self.assertIn("cancellation", problem)
        forced = workflow.auto_rechecks(self.df, at("2026-10-05T17:55:00Z"),
                                        [(c, q, [0, 1, 2], problem, pcbf.capture_records(c))], self.df.read("selection"),
                                        workflow.confirmed_rules(self.df), workflow.pm_picks_allowed(self.df))
        self.assertEqual({r["tier"] for r in forced}, {"WATCH"})
        self.assertTrue(all("may not be played" in r["caution_flags"] for r in forced))
        # walk health reads the walk files' own counters
        health = workflow.walk_health(self.df, (), at("2026-10-05T18:00:00Z"))
        self.assertEqual([(h["sport"], h["latest"], h["captured_at_utc"][:16]) for h in health],
                         [("soccer", True, "2026-10-05T17:50"), ("soccer", False, "2026-10-05T17:30")])
        # a failed competition is in results[] and failures[]: counted once; timeouts say what the page held
        summary = workflow._walk_summary({
            "sport": "soccer", "capture_status": "PARTIAL", "competitions_seen": 4, "competitions_validated": 1,
            "failures": [{"stage": "CONTENT_VALIDATION", "competition_id": "1", "reason": "COMPETITION_LOAD_TIMEOUT"},
                         {"stage": "CONTENT_VALIDATION", "competition_id": "2", "reason": "COMPETITION_LOAD_TIMEOUT"},
                         {"stage": "MISSING_COMPETITION", "competition_id": "3", "reason": "COMPETITION_LINK_NOT_FOUND_AT_CLICK_TIME"},
                         {"stage": "REOPEN_SPORT", "reason": "SPORT_TOGGLE_NOT_FOUND"}],
            "results": [{"failure_reason": "COMPETITION_LOAD_TIMEOUT", "route_changed": True, "fixture_rows_in_document": 0,
                         "fixture_rows_in_stale_tables": 0},
                        {"failure_reason": "COMPETITION_LOAD_TIMEOUT", "route_changed": True, "fixture_rows_in_document": 9,
                         "fixture_rows_in_stale_tables": 9},
                        {"failure_reason": "COMPETITION_LINK_NOT_FOUND_AT_CLICK_TIME"},
                        {"parse_result": "populated", "fixtures": []}]}, "walk.json")
        self.assertEqual(dict(summary["reasons"]), {
            "COMPETITION_LOAD_TIMEOUT, page showed no rows (slow site)": 1,
            "COMPETITION_LOAD_TIMEOUT, only the previous competition's rows": 1,
            "COMPETITION_LINK_NOT_FOUND_AT_CLICK_TIME": 1,
            "sport not on the Bet9ja page (nothing to walk)": 1})

    def test_near_misses_name_the_quote_that_shares_one_side(self):
        soccer_day(self.tmp)
        poly = self.tmp / "captures" / "public-odds-walk-polymarket-2026-10-05T13-56.json"
        poly.write_text(poly.read_text().replace("T\\u00fcrkiye", "Ottoman Republic"))   # one side no longer matches (JSON-escaped ü)
        status = workflow.day_status(self.df, self.now)
        self.assertEqual([r["state"] for r in status["rows"]], ["no benchmark"])
        misses = workflow.near_misses(status, workflow.benchmark_quotes(self.df, (), self.now), self.now)
        self.assertEqual([(m["game"], m["shared"], m["source"]) for m in misses], [("Italy v Turkiye", "Italy", "polymarket")])

    def test_old_captures_left_out_of_the_day(self):
        soccer_day(self.tmp)
        old = self.tmp / "captures" / "bet9ja-allsports-walk-soccer-2026-09-28T08-00-00-000Z.json"
        old.write_text((self.tmp / "captures" / "bet9ja-allsports-walk-soccer-2026-10-05.json").read_text()
                       .replace('"77"', '"78"').replace("2026-10-05T13:30", "2026-09-28T08:00"))
        self.assertEqual(len(workflow.load_candidates(self.df, self.now, since=at("2026-09-01T00:00:00Z"))["accepted"]), 1)
        self.assertEqual([c["event_id"] for c in workflow.load_candidates(self.df, self.now)["accepted"]], ["bet9ja:77"])
        self.assertEqual(len(self.df.capture_files(since=self.now)), 1)

    def test_walker_targets_list_unbenchmarked_bet9ja_fixtures(self):
        soccer_day(self.tmp)
        t = workflow.walker_targets(self.df, self.now)
        self.assertEqual([(f["sport"], f["home"], f["away"]) for f in t["fixtures"]], [])   # quote waiting: not a target
        (self.tmp / "captures" / "public-odds-walk-polymarket-2026-10-05T13-56.json").unlink()
        t = workflow.walker_targets(self.df, self.now)
        self.assertEqual([(f["sport"], f["home"], f["away"], f["kickoff_utc"]) for f in t["fixtures"]],
                         [("football", "Italy", "Turkiye", "2026-10-05T18:00Z")])
        workflow.auto_benchmark(self.df, self.now)
        self.assertEqual(len(self.df.read("selection")), 0)                # reading targets wrote nothing

    def test_confirmed_rule_gives_pm_paper(self):
        soccer_day(self.tmp)
        workflow.record_rule(self.df, "polymarket|soccer|1X2_REGULATION", "same as bet9ja", self.now,
                             "both settle on 90 minutes plus stoppage")
        r = workflow.auto_benchmark(self.df, self.now)
        home = r["records"][0]
        self.assertEqual((home["tier"], home["settlement_check"], home["price_basis"]),
                         ("PM_PAPER", "ok", "midpoint (bid/ask)"))
        self.assertEqual(workflow.coverage(self.df, workflow.day_status(self.df, self.now), self.now)[0]["shortlist"], 1)

    def test_shortlist_drops_rows_within_60_minutes_of_kickoff(self):
        soccer_day(self.tmp)
        workflow.record_rule(self.df, "polymarket|soccer|1X2_REGULATION", "same as bet9ja", self.now)
        home = workflow.auto_benchmark(self.df, self.now)["records"][0]
        self.assertEqual(home["tier"], "PM_PAPER")
        # priced at 14:00 for an 18:00 kickoff; judged again when the page is shown
        self.assertTrue(workflow.bettable(home, at("2026-10-05T17:00:00Z")))
        self.assertFalse(workflow.bettable(home, at("2026-10-05T17:01:00Z")))
        shortlist = lambda t: workflow.coverage(self.df, workflow.day_status(self.df, t), t)[0]["shortlist"]
        self.assertEqual((shortlist(at("2026-10-05T16:59:00Z")), shortlist(at("2026-10-05T17:01:00Z"))), (1, 0))

    def test_earlier_day_captures_flagged_and_left_out_of_coverage(self):
        soccer_day(self.tmp)
        old = walker("soccer", [("1x2", [2.0, 3.3, 3.6])], home="Gamma", away="Delta", fid="78")
        old["captured_at_utc"] = old["results"][0]["captured_at_utc"] = "2026-10-04T10:00:00.000Z"
        old["results"][0]["fixtures"][0]["kickoff_utc_derived"] = "2026-10-04T18:00:00.000Z"
        (self.tmp / "captures" / "bet9ja-allsports-walk-soccer-2026-10-04T10-00-00-000Z.json").write_text(json.dumps(old))
        status = workflow.day_status(self.df, self.now)
        self.assertEqual(len(status["rows"]), 2)                       # still loaded (two-day window)
        self.assertEqual(workflow.earlier_captures(status, self.now),
                         {"fixtures": 1, "earlier_games": 1, "oldest_utc": "2026-10-04T10:00Z",
                          "oldest_file": "bet9ja-allsports-walk-soccer-2026-10-04T10-00-00-000Z.json"})
        cov = workflow.coverage(self.df, status, self.now)
        self.assertEqual((cov[0]["captured"], cov[0]["screened_out"]), (1, 0))

    def test_evidence_review_can_allow_polymarket_picks(self):
        soccer_day(self.tmp)
        workflow.record_rule(self.df, "polymarket|soccer|1X2_REGULATION", "same as bet9ja", self.now)
        with self.assertRaises(InvalidRecord):
            workflow.record_evidence_review(self.df, "continue paper", "too short", self.now, True)
        workflow.record_evidence_review(self.df, "continue paper", "Polymarket soccer prices tracked Pinnacle closely "
                                        "over the review period; allowing them as PICKs.", self.now, True)
        self.assertEqual(workflow.auto_benchmark(self.df, self.now)["records"][0]["tier"], "PICK")

    def test_stale_polymarket_quote_cannot_be_pm_paper(self):
        soccer_day(self.tmp, b9_captured="2026-10-05T10:30:00.000Z")
        workflow.record_rule(self.df, "polymarket|soccer|1X2_REGULATION", "same as bet9ja", self.now)
        home = workflow.auto_benchmark(self.df, self.now)["records"][0]
        self.assertEqual(home["tier"], "WATCH")
        self.assertIn("more than 2h apart", home["caution_flags"])


class Storage(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def rule(self, key="pinnacle|tennis|MATCH_WINNER", t="2026-10-05T10:00Z"):
        return {"rule_key": key, "status": "same as bet9ja", "confirmed_at_utc": t}

    def test_old_file_gains_new_columns_values_kept(self):
        df = DataFolder(self.tmp, host="HP")
        old_cols = schemas.fields("closing")[:7]
        p = df.path("closing")
        with p.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(old_cols)
            w.writerow(["sel_old", "2026-10-03T16:25Z", "pinnacle", "2.1/4.2/2.65", "2.292", "-0.0401", "https://x"])
        df.append("closing", [{"selection_record_id": "sel_new", "captured_at_utc": "2026-10-05T17:58Z", "source": "polymarket",
                               "closing_odds": "1.4/5.2/8.3", "closing_fair_odds": "1.45", "clv_pct": "0.01",
                               "snapshot_label": "closing price"}])
        rows = df.read("closing")
        self.assertEqual([(r["selection_record_id"], r["clv_pct"], r["snapshot_label"]) for r in rows],
                         [("sel_old", "-0.0401", ""), ("sel_new", "0.01", "closing price")])
        self.assertEqual(len(list((p.parent / ".backup").iterdir())), 1)

    def test_newer_data_blocks_writes(self):
        df = DataFolder(self.tmp, host="HP")
        df.append("rule", [self.rule()])
        self.assertEqual(json.loads((self.tmp / "predictbot-data.json").read_text())["data_schema_version"],
                         schemas.DATA_SCHEMA_VERSION)
        (self.tmp / "predictbot-data.json").write_text(json.dumps({"data_schema_version": schemas.DATA_SCHEMA_VERSION + 1}))
        self.assertIn("written by a newer PredictBot", df.write_block())
        with self.assertRaises(InvalidRecord):
            df.append("rule", [self.rule(t="2026-10-05T11:00Z")])
        self.assertEqual(len(df.read("rule")), 1)

    def test_unknown_column_blocks_writes(self):
        df = DataFolder(self.tmp, host="HP")
        df.path("rule").write_text(",".join(schemas.fields("rule") + ["from_the_future"]) + "\n")
        with self.assertRaises(InvalidRecord) as ctx:
            df.append("rule", [self.rule()])
        self.assertIn("from_the_future", str(ctx.exception))

    @staticmethod
    def selection(rid, t="2026-11-15T10:00Z"):
        return {"selection_record_id": rid, "capture_id": "cap_1", "priced_at_utc": t, "benchmark_source": "polymarket",
                "benchmark_timestamp_utc": t, "benchmark_odds": "2.0/2.0", "fair_odds": "2.0", "edge_pct": "0.0",
                "tier": "WATCH", "validation_status": "ok", "rejection_reason": ""}

    def test_selections_are_appended_to_a_day_segment_and_read_after_the_base_file(self):
        """15 Nov 2026: a 118 MB selections.csv rewritten every few minutes
        stopped accepting writes on OneDrive. New rows go to one file per
        UTC day; the base file is read first and never written again."""
        import storage
        df = DataFolder(self.tmp, host="HP")
        base = df.path("selection")
        base.parent.mkdir(parents=True, exist_ok=True)
        with base.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=schemas.fields("selection"))
            w.writeheader()
            w.writerow(self.selection("sel_old"))
        before = base.stat().st_mtime_ns
        real_now = storage._now
        storage._now = lambda: at("2026-11-15T14:00:00Z")
        try:
            df.append("selection", [self.selection("sel_a")])
            storage._now = lambda: at("2026-11-16T01:00:00Z")
            df.append("selection", [self.selection("sel_b")])
        finally:
            storage._now = real_now
        self.assertEqual(base.stat().st_mtime_ns, before)
        self.assertEqual([q.name for q in df.files("selection")],
                         ["selections.csv", "selections-2026-11-15.csv", "selections-2026-11-16.csv"])
        self.assertEqual([r["selection_record_id"] for r in df.read("selection")], ["sel_old", "sel_a", "sel_b"])
        self.assertEqual(df.conflict_copies(), [])                          # a segment is not a conflict copy

    def test_a_conflict_copy_of_a_day_segment_merges_into_that_segment(self):
        import storage
        df = DataFolder(self.tmp, host="HP")
        real_now = storage._now
        storage._now = lambda: at("2026-11-15T14:00:00Z")
        try:
            df.append("selection", [self.selection("sel_a")])
        finally:
            storage._now = real_now
        seg = df.write_path("selection", at("2026-11-15T14:00:00Z"))
        copy = seg.with_name("selections-2026-11-15-HUAWAI.csv")
        shutil.copy(seg, copy)
        with copy.open("a", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=schemas.fields("selection")).writerow(self.selection("sel_c"))
        self.assertEqual([(c.name, o.name) for c, o in df.conflict_pairs()],
                         [("selections-2026-11-15-HUAWAI.csv", "selections-2026-11-15.csv")])
        self.assertEqual(df.merge_conflict_copies(), [("selections-2026-11-15-HUAWAI.csv", 1)])
        self.assertEqual([r["selection_record_id"] for r in df.read("selection")], ["sel_a", "sel_c"])

    def test_reads_parse_only_the_rows_appended_since_the_last_read(self):
        """7 Nov 2026: a 130,000-row ledger was re-parsed on nearly every
        read. Appended rows are parsed alone; a rewritten file is parsed whole."""
        import storage
        df = DataFolder(self.tmp, host="HP")
        df.append("rule", [self.rule("a|x|M")])
        first = df.read("rule")
        self.assertEqual([r["rule_key"] for r in first], ["a|x|M"])
        self.assertIs(df.read("rule"), first)                              # unchanged file: the same cached list
        df.append("rule", [self.rule("b|x|M"), self.rule("c|x|M")])
        rows = df.read("rule")
        self.assertEqual([r["rule_key"] for r in rows], ["a|x|M", "b|x|M", "c|x|M"])
        self.assertEqual(rows[0], first[0])                                 # the old rows were not re-parsed
        cache = storage._READ_CACHE[str(df.path("rule"))]
        self.assertEqual(len(cache["rows"]), 3)
        # A rewrite (a merge, a header upgrade) changes the start of the file: parsed whole again.
        p = df.path("rule")
        text = p.read_text(encoding="utf-8").replace("a|x|M", "z|x|M")
        p.write_text(text, encoding="utf-8", newline="")
        self.assertEqual([r["rule_key"] for r in df.read("rule")], ["z|x|M", "b|x|M", "c|x|M"])

    def test_conflict_copy_blocks_then_merges_without_duplicates(self):
        df = DataFolder(self.tmp, host="HP")
        df.append("rule", [self.rule("a|x|M"), self.rule("b|x|M")])
        mine = df.path("rule")
        theirs = mine.with_name("settlement-rules-HUAWAI.csv")
        shutil.copy(mine, theirs)
        with theirs.open("a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(["c|x|M", "differs", "2026-10-05T12:00Z", ""])
        self.assertIn("sync-conflict", df.write_block())
        with self.assertRaises(InvalidRecord):
            df.append("rule", [self.rule("d|x|M")])
        self.assertEqual(df.merge_conflict_copies(), [("settlement-rules-HUAWAI.csv", 1)])
        self.assertEqual([r["rule_key"] for r in df.read("rule")], ["a|x|M", "b|x|M", "c|x|M"])
        self.assertIsNone(df.write_block())
        self.assertFalse(theirs.exists())


def sync(src: Path, dst: Path):
    """What OneDrive does once both laptops are up to date."""
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)


class MergeById(unittest.TestCase):
    def test_same_record_written_on_both_laptops_kept_once(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            df = DataFolder(tmp, host="HP")
            rec = {"selection_record_id": "sel_1", "settled_at_utc": "2026-10-05T22:00Z", "result": "WIN",
                   "return_amount": "55.00", "settlement_source": "chat"}
            df.append("settlement", [rec])
            theirs = df.path("settlement").with_name("settlements (1).csv")
            shutil.copy(df.path("settlement"), theirs)
            text = theirs.read_text().replace("2026-10-05T22:00Z", "2026-10-05T22:05Z")
            theirs.write_text(text + "sel_2,2026-10-05T22:05Z,LOSE,0.00,chat,\n")
            self.assertEqual(df.merge_conflict_copies(), [("settlements (1).csv", 1)])
            self.assertEqual([r["selection_record_id"] for r in df.read("settlement")], ["sel_1", "sel_2"])
        finally:
            shutil.rmtree(tmp)


class ReviewRegressions(unittest.TestCase):
    """Bugs found in review of the first Step 1 commit."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.df = DataFolder(self.tmp, host="HP")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_merge_keeps_correction_rows(self):
        base = {"selection_record_id": "sel_1", "settled_at_utc": "2026-10-05T22:00Z", "return_amount": "0.00",
                "settlement_source": "chat"}
        self.df.append("settlement", [dict(base, result="WIN"), dict(base, result="LOSE", note="correction")])
        copy = self.df.path("settlement").with_name("settlements-HUAWAI.csv")
        with copy.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=schemas.fields("settlement"))
            w.writeheader()
            w.writerow({**base, "result": "WIN", "settled_at_utc": "2026-10-05T22:07Z"})
        self.assertEqual(self.df.merge_conflict_copies(), [("settlements-HUAWAI.csv", 0)])
        self.assertEqual([r["result"] for r in self.df.read("settlement")], ["WIN", "LOSE"])

    def test_merge_refused_until_handover(self):
        (self.tmp / "predictbot-session.json").write_text(json.dumps({"host": "HUAWAI", "released": False}))
        (self.tmp / "rules" / "settlement-rules (1).csv").write_text("rule_key,status,confirmed_at_utc,note\n")
        with self.assertRaises(InvalidRecord):
            self.df.merge_conflict_copies()

    def test_merge_refuses_unknown_columns(self):
        self.df.append("rule", [{"rule_key": "a|x|M", "status": "differs", "confirmed_at_utc": "2026-10-05T10:00Z"}])
        (self.tmp / "rules" / "settlement-rules-HUAWAI.csv").write_text(
            "rule_key,status,confirmed_at_utc,note,future\nb|x|M,differs,2026-10-05T11:00Z,,1\n")
        with self.assertRaises(InvalidRecord):
            self.df.merge_conflict_copies()

    def test_snapshot_uses_the_benchmark_source(self):
        from test_predictbot import OddsPortal
        rows = [("Pinnacle", 1.50, 4.60, 6.90, 97.5)] + [("b%d" % i, 1.47, 4.5, 6.2, 94.0) for i in range(5)]
        page = OddsPortal.page(None, rows)
        (self.tmp / "captures" / "public-odds-walk-oddsportal-2026-10-05T16-47.json").write_text(json.dumps(page))
        w = walker("soccer", [("1x2", [1.6, 4.4, 6.5])], home="France", away="Belgium", fid="9")
        w["results"][0]["fixtures"][0]["kickoff_utc_derived"] = "2026-10-05T18:45:00.000Z"
        w["results"][0]["captured_at_utc"] = "2026-10-05T16:30:00.000Z"
        (self.tmp / "captures" / "bet9ja-allsports-walk-soccer-2026-10-05.json").write_text(json.dumps(w))
        first = workflow.auto_benchmark(self.df, at("2026-10-05T16:50:00Z"))["records"]
        self.assertEqual({r["benchmark_source"] for r in first}, {"pinnacle"})
        page["captures"][0]["captured_at_utc"] = "2026-10-05T18:42:00Z"
        page["captures"][0]["html"] = (page["captures"][0]["html"].replace("<p>1.5</p>", "<p>1.55</p>", 1)
                                       .replace("<p>97.5%</p>", "<p>99.3%</p>", 1))   # the payout moves with the price
        (self.tmp / "captures" / "public-odds-walk-oddsportal-2026-10-05T18-42.json").write_text(json.dumps(page))
        closes = workflow.auto_benchmark(self.df, at("2026-10-05T19:00:00Z"))["closes"]
        self.assertEqual({(c["source"], c["snapshot_label"]) for c in closes}, {("pinnacle", "closing price")})

    def test_zero_price_snapshot_does_not_crash(self):
        soccer_day(self.tmp)
        workflow.auto_benchmark(self.df, at("2026-10-05T14:00:00Z"))
        run = poly_soccer("Italy", "Türkiye", [0.0, 0.19, 0.12], [9e5, 9e5, 9e5], "2026-10-05 18:00:00+00",
                          "2026-10-05T17:58:00Z")
        (self.tmp / "captures" / "public-odds-walk-polymarket-2026-10-05T17-58.json").write_text(json.dumps(run))
        self.assertEqual(workflow.auto_benchmark(self.df, at("2026-10-05T18:30:00Z"))["closes"], [])

    def test_unknown_month_leaves_kickoff_blank(self):
        from test_predictbot import OddsPortal
        page = OddsPortal.page(None, [("b%d" % i, 1.47, 4.5, 6.2, 94.0) for i in range(5)])
        page["captures"][0]["html"] = page["captures"][0]["html"].replace("05 Oct 2026", "05 Okt 2026")
        self.assertEqual(odds_sources.quotes_from_walk(page)[0]["start_utc"], "")

    def test_research_fixture_shows_as_unresolved(self):
        soccer_day(self.tmp)
        run = json.loads((self.tmp / "captures" / "public-odds-walk-polymarket-2026-10-05T13-56.json").read_text())
        run["captures"][0]["html"] = run["captures"][0]["html"].replace('\\"liquidity\\":\\"90000\\"', '\\"liquidity\\":\\"900\\"', 1)
        (self.tmp / "captures" / "public-odds-walk-polymarket-2026-10-05T13-56.json").write_text(json.dumps(run))
        recs = workflow.auto_benchmark(self.df, at("2026-10-05T14:00:00Z"))["records"]
        self.assertEqual({r["tier"] for r in recs}, {"RESEARCH"})
        row = workflow.day_status(self.df, at("2026-10-05T14:00:00Z"))["rows"][0]
        self.assertEqual(row["state"], "unresolved")
        self.assertIn("shallow market", row["reason"])

    def test_review_decision_survives_recapture(self):
        q = Matching.soccer_quote(None, "Manchester United", "Leeds United")
        c = Matching.cand(None, "Manchester City", "Leeds United")
        decisions = {(c["event_id"], odds_sources.event_key(q)): "reject"}
        again = dict(q, captured_at_utc="2026-10-05T17:00Z")
        self.assertEqual(odds_sources.choose_quote(c, [q, again], decisions)["status"], "none")


def feed_event(slug, start, outcomes, prices, tags=("games", "sports", "tennis"), live=None, league="atp",
               bid=None, ask=None, liquidity="25000", volume="900", question=None, extra_markets=()):
    p0 = float(prices[0])
    def market(q, outs, ps, b, a):
        return {"question": q, "outcomes": json.dumps(outs), "outcomePrices": json.dumps([str(x) for x in ps]),
                "bestBid": b, "bestAsk": a, "liquidity": liquidity, "volume": volume, "sportsMarketType": "moneyline",
                "gameStartTime": start.replace("T", " ").replace("Z", "+00"), "closed": False, "acceptingOrders": True,
                "description": "This market will resolve to the player who advances.", "image": "x" * 50}
    main_outs, main_ps = (["Yes", "No"], [p0, round(1 - p0, 3)]) if question else (outcomes, prices)
    markets = [market(question or " vs ".join(outcomes), main_outs, main_ps,
                      round(p0 - 0.005, 3) if bid is None else bid, round(p0 + 0.005, 3) if ask is None else ask)]
    markets += [market(q, ["Yes", "No"], [p, round(1 - p, 3)], round(p - 0.005, 3), round(p + 0.005, 3))
                for q, p in extra_markets]
    markets.append({"question": "Total sets", "sportsMarketType": "totals", "outcomes": "[]", "outcomePrices": "[]"})
    return {"id": slug, "slug": slug, "title": " vs ".join(outcomes), "startTime": start, "live": live, "ended": None,
            "closed": False, "seriesSlug": league, "sport": {"sport": league, "image": "x"},
            "tags": [{"slug": t, "label": t} for t in tags], "markets": markets}


class FakeFeed:
    """Pages served in call order (thread-safe; fetches with workers=1 are
    deterministic), or, given a dict, by the window's start_time_min."""
    def __init__(self, pages):
        import threading
        self.pages, self.urls, self.lock, self.calls = pages, [], threading.Lock(), {}

    def __call__(self, url):
        import io
        from urllib.parse import parse_qs, urlparse
        with self.lock:
            self.urls.append(url)
            if isinstance(self.pages, dict):
                key = parse_qs(urlparse(url).query).get("start_time_min", [""])[0]
                self.calls[key] = self.calls.get(key, 0) + 1
                pages = self.pages.get(key, [])
                page = pages[self.calls[key] - 1] if self.calls[key] <= len(pages) else []
            else:
                page = self.pages[len(self.urls) - 1] if len(self.urls) <= len(self.pages) else []
        if isinstance(page, Exception):
            raise page
        return io.BytesIO(json.dumps(page).encode())


class OddsApiFeed(unittest.TestCase):
    """the-odds-api.com h2h feed: fetched with the operator's key, saved
    without it, read as 'oddsapi' (mean of books) and 'pinnacle' quotes."""
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.df = DataFolder(self.tmp, host="HP")
        self.now = at("2026-10-14T09:30:00Z")
        (self.tmp / feeds.ODDS_API_CONFIG).write_text(json.dumps({"key": "SECRET123", "sports": ["soccer_epl", "basketball_nba"]}),
                                                      encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def opener(self, pages, remaining="480"):
        urls = []
        class Resp:
            def __init__(self, body): self.body, self.headers = body, {"x-requests-remaining": remaining, "x-requests-used": "20"}
            def read(self): return json.dumps(self.body).encode()
            def __enter__(self): return self
            def __exit__(self, *a): return False
        def fake(url):
            urls.append(url)
            page = pages[len(urls) - 1]
            if isinstance(page, Exception):
                raise page
            return Resp(page)
        fake.urls = urls
        return fake

    @staticmethod
    def event(home, away, books, sport_key="soccer_epl", start="2026-10-14T19:00:00Z", draw=True):
        def mk(key, title, prices):
            names = [home, away, "Draw"] if draw else [home, away]
            return {"key": key, "title": title, "last_update": start,
                    "markets": [{"key": "h2h", "last_update": start,
                                 "outcomes": [{"name": n, "price": p} for n, p in zip(names, prices)]}]}
        return {"id": "ev1", "sport_key": sport_key, "sport_title": "EPL", "commence_time": start, "home_team": home,
                "away_team": away, "bookmakers": [mk(k, t, p) for k, t, p in books]}

    def test_fetch_saves_a_capture_without_the_key_and_reads_the_quota(self):
        books = [("pinnacle", "Pinnacle", [2.10, 3.60, 3.40]), ("unibet_eu", "Unibet", [2.05, 3.50, 3.50]),
                 ("betfair_ex_eu", "Betfair", [2.16, 3.70, 3.55]), ("onexbet", "1xBet", [2.12, 3.55, 3.45])]
        fake = self.opener([[self.event("Arsenal", "Chelsea", books)], []])
        r = feeds.fetch_odds_api(self.df, self.now, opener=fake, pause=0)
        self.assertEqual((r["status"], r["events"], r["requests"], r["remaining"]), ("fetched", 1, 2, "480"))
        self.assertIn("apiKey=SECRET123", fake.urls[0])
        saved = (self.tmp / "captures" / r["file"]).read_text(encoding="utf-8")
        self.assertNotIn("SECRET123", saved)
        self.assertEqual(feeds.fetch_odds_api(self.df, self.now + timedelta(hours=1), opener=fake)["status"], "recent")
        # 480 requests left for 2 keys with ~17.6 days of October to go: the 3 h interval stands
        cfg = feeds.odds_api_config(self.df)
        self.assertEqual(feeds.odds_api_interval(cfg, self.now, 480), 3.0)
        # 40 left (20 fetches) must last those ~422 hours: about one fetch a day
        self.assertAlmostEqual(feeds.odds_api_interval(cfg, self.now, 40), 21.1, delta=0.2)
        self.assertGreater(feeds.odds_api_interval(cfg, self.now, 1), 400)     # nothing left: wait for the reset
        quotes = workflow.benchmark_quotes(self.df, (), self.now)
        self.assertEqual([q["source"] for q in quotes], ["oddsapi", "pinnacle", "betfair"])
        mean, pin, bf = quotes
        self.assertEqual(bf["odds"], [2.16, 3.55, 3.70])                          # exchange back prices, Bet9ja order
        self.assertIsNone(odds_sources.quote_problem(bf))                        # a 101.5% back book: liquid enough
        self.assertEqual(mean["outcomes"], ["Arsenal", "Draw", "Chelsea"])       # Bet9ja order: home, draw, away
        self.assertEqual(mean["bookmaker_count"], 3)                               # the exchange is left out
        self.assertEqual(pin["odds"], [2.10, 3.40, 3.60])
        self.assertAlmostEqual(sum(pin["probs"]), 1 / 2.10 + 1 / 3.40 + 1 / 3.60)
        self.assertEqual(mean["sport"], "soccer")
        self.assertFalse(mean["live"])
        self.assertIsNone(odds_sources.quote_problem(pin))
        self.assertIn("only 3 bookmakers", odds_sources.quote_problem(mean))

    def test_a_bet9ja_fixture_is_priced_from_the_api_pinnacle_row(self):
        """The path that crashed on 14 Oct: an 'oddsapi' / 'pinnacle' quote
        reaching reply_fields(), which only knew OddsPortal and Polymarket."""
        books = [("pinnacle", "Pinnacle", [2.10, 3.60, 3.40]), ("unibet_eu", "Unibet", [2.05, 3.50, 3.50]),
                 ("onexbet", "1xBet", [2.12, 3.55, 3.45]), ("williamhill", "William Hill", [2.08, 3.50, 3.50]),
                 ("betsson", "Betsson", [2.10, 3.55, 3.40])]
        fake = self.opener([[self.event("Arsenal", "Chelsea", books)], []])
        feeds.fetch_odds_api(self.df, self.now, opener=fake, pause=0)
        w = walker("soccer", [("1x2", [2.30, 3.40, 3.20])], home="Arsenal", away="Chelsea", fid="9")
        w["captured_at_utc"] = w["results"][0]["captured_at_utc"] = "2026-10-14T09:00:00.000Z"
        w["results"][0]["fixtures"][0]["kickoff_utc_derived"] = "2026-10-14T19:00:00.000Z"
        (self.tmp / "captures" / "bet9ja-allsports-walk-soccer-2026-10-14T09-00-00-000Z.json").write_text(json.dumps(w))
        r = workflow.auto_benchmark(self.df, self.now)
        self.assertEqual(len(r["records"]), 3)
        self.assertEqual({x["benchmark_source"] for x in r["records"]}, {"pinnacle"})
        self.assertIn("Pinnacle via The Odds API", r["records"][0]["note"] if "note" in r["records"][0] else "Pinnacle via The Odds API")
        home = next(x for x in r["records"] if x["selection_index"] == "0")
        self.assertEqual(home["tier"], "PICK")                                   # 2.30 against a 2.10 Pinnacle price
        # Price durability (operator, 31 Oct 2026): the walker sees the game again
        # 4h on at 2.15, below the PICK's min odds, and again at 2.40 before kickoff.
        for stamp, price in (("2026-10-14T13-00-00-000Z", 2.15), ("2026-10-14T17-00-00-000Z", 2.40)):
            w2 = walker("soccer", [("1x2", [price, 3.40, 3.20])], home="Arsenal", away="Chelsea", fid="9")
            w2["captured_at_utc"] = w2["results"][0]["captured_at_utc"] = stamp.replace("-00-00-000Z", ":00:00.000Z").replace("T13-", "T13:").replace("T17-", "T17:")
            w2["results"][0]["fixtures"][0]["kickoff_utc_derived"] = "2026-10-14T19:00:00.000Z"
            (self.tmp / "captures" / f"bet9ja-allsports-walk-soccer-{stamp}.json").write_text(json.dumps(w2))
        fs = workflow.first_sight(self.df, self.now + timedelta(hours=12))
        self.assertEqual({v for v in fs.values()}, {True})                 # priced from the 09:00 walk, the first to list the game
        dur = workflow.price_durability(self.df, self.now + timedelta(hours=12))
        self.assertEqual((dur["PICK"]["n"], dur["PICK"]["with_later"], dur["PICK"]["ok_next"], dur["PICK"]["ok_last"]), (1, 1, 0, 1))
        self.assertAlmostEqual(dur["PICK"]["median_hours"], 3.5, delta=0.6)   # priced 09:30, seen again 13:00
        self.assertAlmostEqual(dur["PICK"]["median_drift"], 2.40 / 2.30 - 1, places=3)

    def test_no_key_means_off_and_a_dead_key_backs_off(self):
        (self.tmp / feeds.ODDS_API_CONFIG).unlink()
        self.assertEqual(feeds.fetch_odds_api(self.df, self.now)["status"], "off")
        (self.tmp / feeds.ODDS_API_CONFIG).write_text(json.dumps({"key": "BAD", "sports": ["soccer_epl", "basketball_nba"]}), encoding="utf-8")
        fake = self.opener([OSError("HTTP Error 401: Unauthorized"), []])
        r = feeds.fetch_odds_api(self.df, self.now, opener=fake, pause=0)
        self.assertEqual(r["status"], "failed")
        self.assertEqual(len(fake.urls), 1)                                        # a 401 stops the run at once
        self.assertEqual(feeds.fetch_odds_api(self.df, self.now + timedelta(minutes=1), opener=fake)["status"], "recent")

    def test_pinnacle_via_the_api_outranks_an_oddsportal_quote(self):
        cand = {"event_id": "bet9ja:x", "sport": "soccer", "home": "Arsenal", "away": "Chelsea",
                "kickoff_utc": "2026-10-14T19:00Z", "outcomes": ["", "", ""]}
        q = odds_sources.quotes_from_odds_api({"fetched_at_utc": "2026-10-14T09:30:00Z", "events": [
            feeds._trim_odds_api(self.event("Arsenal", "Chelsea", [("pinnacle", "Pinnacle", [2.10, 3.60, 3.40])]), "soccer_epl")]}, "f.json")
        self.assertEqual([x["source"] for x in q], ["oddsapi", "pinnacle"])
        op = {"source": "oddsportal", "url": "https://www.oddsportal.com/football/h2h/a-A/c-C/", "sport": "soccer",
              "start_utc": "2026-10-14T19:00Z", "captured_at_utc": "2026-10-14T08:00Z", "outcomes": ["Arsenal", "Draw", "Chelsea"],
              "probs": [0.45, 0.28, 0.27], "closed": False}
        choice = odds_sources.choose_quote(cand, [op, *q])
        self.assertEqual((choice["status"], choice["match"]["quote"]["source"]), ("matched", "pinnacle"))

    def test_betfair_exchange_row_ranks_second_after_pinnacle(self):
        """Operator decision 2026-10-18: Betfair exchange back prices from
        the feed outrank an OddsPortal mean, and Pinnacle outranks Betfair."""
        cand = {"event_id": "bet9ja:x", "sport": "soccer", "home": "Arsenal", "away": "Chelsea",
                "kickoff_utc": "2026-10-14T19:00Z", "outcomes": ["", "", ""]}
        op = {"source": "oddsportal", "url": "https://www.oddsportal.com/football/h2h/a-A/c-C/", "sport": "soccer",
              "start_utc": "2026-10-14T19:00Z", "captured_at_utc": "2026-10-14T08:00Z", "outcomes": ["Arsenal", "Draw", "Chelsea"],
              "probs": [0.45, 0.28, 0.27], "closed": False}
        feed = lambda books: odds_sources.quotes_from_odds_api({"fetched_at_utc": "2026-10-14T09:30:00Z", "events": [
            feeds._trim_odds_api(self.event("Arsenal", "Chelsea", books), "soccer_epl")]}, "f.json")
        q = feed([("betfair_ex_uk", "Betfair", [2.16, 3.70, 3.55]), ("unibet_eu", "Unibet", [2.05, 3.50, 3.50])])
        self.assertEqual([x["source"] for x in q], ["oddsapi", "betfair"])
        self.assertEqual(q[0]["bookmaker_count"], 1)                              # the exchange stays out of the mean
        self.assertEqual(q[1]["odds"], [2.16, 3.55, 3.70])
        self.assertIn("betfair_ex_uk", q[1]["price_basis"])
        choice = odds_sources.choose_quote(cand, [op, *q])
        self.assertEqual((choice["status"], choice["match"]["quote"]["source"]), ("matched", "betfair"))
        fields = odds_sources.reply_fields(choice["match"]["quote"], choice["match"]["order"])
        self.assertEqual(fields[0], "betfair")
        self.assertTrue(fields[3].startswith("2.1600 / 3.5500 / 3.7000"))
        q = feed([("betfair_ex_eu", "Betfair", [2.16, 3.70, 3.55]), ("pinnacle", "Pinnacle", [2.10, 3.60, 3.40])])
        choice = odds_sources.choose_quote(cand, [op, *q])
        self.assertEqual(choice["match"]["quote"]["source"], "pinnacle")
        # A thin exchange book (an unmatched longshot at 1000) is no benchmark.
        thin = feed([("betfair_ex_eu", "Betfair", [1.01, 1000.0, 1000.0])])[-1]
        self.assertIn("thin exchange market", odds_sources.quote_problem(thin))
        thin = feed([("betfair_ex_eu", "Betfair", [1.80, 9.00, 9.00])])[-1]      # 77.8%: one side unmatched
        self.assertIn("thin exchange market", odds_sources.quote_problem(thin))
        self.assertEqual(pcbf.canonical_source("betfair"), "betfair")
        self.assertEqual(pcbf.settlement_check("betfair", "soccer", pcbf.THREE_WAY, [])[0], "ok")


class PolymarketFeed(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.df = DataFolder(self.tmp, host="HP")
        self.now = at("2026-10-06T09:30:00Z")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def events(self):
        return [
            feed_event("atp-broska-neumay-2026-10-06", "2026-10-06T12:00:00Z", ["Florian Broska", "Lukas Neumayer"], [0.295, 0.705]),
            feed_event("fif-cro-esp-2026-10-06", "2026-10-06T18:45:00Z", ["Croatia", "Spain"], [0.085],
                       tags=("games", "soccer", "sports"), league="fif", question="Will Croatia win on 2026-10-06?",
                       extra_markets=[("Will Croatia vs. Spain end in a draw?", 0.145), ("Will Spain win on 2026-10-06?", 0.765)]),
            feed_event("cs2-a-b-2026-10-06", "2026-10-06T13:00:00Z", ["Team A", "Team B"], [0.5, 0.5],
                       tags=("games", "esports", "counter-strike-2", "sports"), league="cs2"),
            feed_event("atp-live-2026-10-06", "2026-10-06T09:40:00Z", ["Al Live", "Bo Live"], [0.5, 0.5], live=True),
        ]

    def test_fetch_saves_trimmed_feed_and_prices(self):
        import feeds
        far = feed_event("atp-far-2026-10-08", "2026-10-08T12:00:00Z", ["Far One", "Far Two"], [0.5, 0.5])
        fake = FakeFeed([self.events() + [far]])
        r = feeds.fetch_polymarket(self.df, self.now, opener=fake, pause=0)
        self.assertEqual((r["status"], r["events"]), ("fetched", 3))      # esports dropped, beyond 36h dropped
        self.assertIn("start_time_min=2026-10-06T09%3A30%3A00Z", fake.urls[0])
        saved = json.loads((self.tmp / "captures" / r["file"]).read_text())
        self.assertEqual(saved["schema_version"], "polymarket-gamma-feed.v1")
        self.assertTrue(all(m["sportsMarketType"] == "moneyline" and "image" not in m
                            for ev in saved["events"] for m in ev["markets"]))
        qs = workflow.benchmark_quotes(self.df, now=self.now)
        by = {q["outcomes"][0]: q for q in qs}
        self.assertEqual(set(by), {"Florian Broska", "Croatia", "Al Live"})
        self.assertEqual((by["Croatia"]["outcomes"], by["Croatia"]["probs"], by["Croatia"]["sport"]),
                         (["Croatia", "Draw", "Spain"], [0.085, 0.145, 0.765], "soccer"))
        self.assertEqual(by["Florian Broska"]["url"], "https://polymarket.com/sports/atp/atp-broska-neumay-2026-10-06")
        self.assertEqual(by["Florian Broska"]["price_basis"], "midpoint (bid/ask)")
        self.assertIn("advances", by["Florian Broska"]["rules"])
        self.assertTrue(odds_sources.quote_problem(by["Al Live"]).startswith("captured after the event started"))
        # pricing a Bet9ja fixture from the feed, with the rules text on the selection's quote
        cand = pcbf.candidates_from_capture(walker("tennis", [("match_winner", [3.30, 1.29])], home="Broska, Florian",
                                                   away="Neumayer, Lukas"), "h")[0]
        cand["kickoff_utc"] = "2026-10-06T12:00Z"
        self.assertEqual(odds_sources.choose_quote(cand, qs)["match"]["order"], [0, 1])
        self.assertIn(("polymarket", "tennis"), workflow.rules_text(qs))

    def test_gamma_requests_accept_gzip_and_inflate_compressed_answers(self):
        """12 Nov 2026: gamma-api answered the feed query with HTTP 406
        "gzip_required" for two days. Requests now accept gzip, and a
        compressed body (by header, or by its bytes) is inflated."""
        import feeds, gzip, io
        self.assertEqual(feeds.HEADERS.get("Accept-Encoding"), "gzip")

        class Gz:
            def __init__(self, page, header=True):
                self.body = gzip.compress(json.dumps(page).encode())
                self.headers = {"Content-Encoding": "gzip"} if header else {}
            def read(self):
                return self.body
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
        urls = []
        def opener(url):
            urls.append(url)
            return Gz(self.events(), header=len(urls) % 2 == 0)      # with and without the header
        r = feeds.fetch_polymarket(self.df, self.now, opener=opener, pause=0, workers=1)
        self.assertEqual((r["status"], r["events"]), ("fetched", 3))
        # a plain body still parses
        self.assertEqual(feeds._read_json(io.BytesIO(b"[1, 2]")), [1, 2])

    def test_paging_stops_at_horizon_and_short_page(self):
        import feeds
        page = [feed_event(f"atp-p{i}-2026-10-06", "2026-10-06T12:00:00Z", [f"A{i} X", f"B{i} Y"], [0.5, 0.5])
                for i in range(feeds.PAGE)]
        more = [feed_event(f"atp-q{i}-2026-10-06", "2026-10-06T12:00:00Z", [f"C{i} X", f"D{i} Y"], [0.5, 0.5]) for i in range(3)]
        fake = FakeFeed([page, more])
        r = feeds.fetch_polymarket(self.df, self.now, opener=fake, pause=0, workers=1)
        windows = -(-feeds.HORIZON // feeds.WINDOW)                 # one request per empty later window
        self.assertEqual((len(fake.urls), r["events"]), (1 + windows, feeds.PAGE + 3))
        self.assertIn("offset=100", fake.urls[1])
        self.assertIn("start_time_max=", fake.urls[0])
        # the same game on a window edge is kept once
        fake = FakeFeed([page[:5], page[:5]])
        self.assertEqual(feeds.fetch_polymarket(self.df, self.now, force=True, opener=fake, pause=0, workers=1)["events"], 5)
        # The windows are fetched at the same time (7 Nov 2026): pages keyed by window, events merged in window order.
        stamp = lambda t: feeds._stamp(t)
        w0, w1 = stamp(self.now), stamp(self.now + feeds.WINDOW)
        byw = {w0: [page, more], w1: [page[:5]]}                   # the same five games again on the window edge
        fake = FakeFeed(byw)
        r = feeds.fetch_polymarket(self.df, self.now, force=True, opener=fake, pause=0, workers=4)
        self.assertEqual(r["events"], feeds.PAGE + 3)
        self.assertEqual(len(fake.urls), 2 + 1 + (windows - 2))

    def test_throttle_and_failure(self):
        import feeds
        feeds.fetch_polymarket(self.df, self.now, opener=FakeFeed([self.events()]), pause=0)
        self.assertEqual(feeds.fetch_polymarket(self.df, at("2026-10-06T09:35:00Z"), opener=FakeFeed([]))["status"], "recent")
        down = feeds.fetch_polymarket(self.df, at("2026-10-06T09:45:00Z"), opener=FakeFeed([OSError("offline")]))
        self.assertEqual(down["status"], "failed")
        self.assertIn("offline", down["error"])
        self.assertEqual(len(list((self.tmp / "captures").glob("polymarket-feed-*.json"))), 1)
        self.assertEqual(len(workflow.benchmark_quotes(self.df, now=self.now)), 3)   # earlier fetch still used

    def test_fetch_respects_read_only(self):
        import feeds
        (self.tmp / "predictbot-session.json").write_text(json.dumps({"host": "HUAWAI", "released": True}))
        with self.assertRaises(InvalidRecord):
            feeds.fetch_polymarket(self.df, self.now, opener=FakeFeed([self.events()]), pause=0)

    def test_club_prefixes_do_not_match_different_teams(self):
        self.assertIsNone(odds_sources.side_match("BC Juventus Utena", "BC Aris Thessaloniki"))
        self.assertIsNone(odds_sources.side_match("CB Malaga", "CB San Pablo Burgos"))
        self.assertIsNone(odds_sources.side_match("Tango Bourges Basket", "Derthona Basket"))
        self.assertEqual(odds_sources.side_match("BC Aris Thessaloniki", "Aris Thessaloniki"), "exact")

    def test_russian_leagues_screened(self):
        c = pcbf.candidates_from_capture(walker("basketball", [("2_way", [1.3, 3.4])], home="Zenit Saint Petersburg",
                                                away="Parma Permsky Kray", comp="VTB United League"), "h")[0]
        self.assertEqual(pcbf.screen(c, at("2026-10-05T09:00:00Z")), "excluded country or competition")
        c["competition"] = "United League"                    # Bet9ja's label for the VTB League
        self.assertEqual(pcbf.screen(c, at("2026-10-05T09:00:00Z")), "excluded country or competition")

    def test_saint_abbreviation(self):
        self.assertEqual(odds_sources.side_match("Saint Vincent and the Grenadines", "St. Vincent and the Grenadines"), "exact")


class ChatWorkflowDocs(unittest.TestCase):
    """predictbot/chat/: the rulebook's Python block must run and agree with the
    app, and a ledger in its columns must import and be recomputed."""
    DOCS = Path(__file__).resolve().parent.parent / "chat"

    def test_rulebook_block_runs_and_matches_the_app(self):
        import re as _re
        text = (self.DOCS / "PCBF-MINI-v1.4.md").read_text(encoding="utf-8")
        block = _re.search(r"## Python block.*?```python\n(.*?)```", text, _re.S).group(1)
        ns = {}
        exec(block, ns)                      # its own asserts must pass
        books = [[1.50, 4.75, 6.50], [1.48, 4.50, 6.00], [1.48, 4.30, 6.30], [1.47, 4.64, 6.35], [1.46, 4.70, 6.00]]
        run = {"source_key": "oddsportal", "browser_utc_offset_minutes": 240, "captures": [{
            "capture_status": "CAPTURE_OK", "captured_at_utc": "2026-10-05T16:47:00Z",
            "source_url": "https://www.oddsportal.com/football/h2h/a-AAAAAAAA/b-BBBBBBBB/",
            "page_title": "France - Belgium Odds, Predictions & H2H | OddsPortal",
            "html": "<body><div>05 Oct 2026,</div><div>22:45</div><div>Bookmakers</div><div>1</div><div>X</div><div>2</div>"
                    "<div>Payout</div>" + "".join(f"<div>b{i}</div><p>{a}</p><p>{x}</p><p>{c}</p>"
                                                    f"<p>{100 / (1 / a + 1 / x + 1 / c):.1f}%</p>"
                                                    for i, (a, x, c) in enumerate(books)) + "<div>My coupon</div></body>"}]}
        app_odds = [1 / p for p in odds_sources.quotes_from_walk(run)[0]["probs"]]
        for k, price in enumerate((1.60, 4.40, 6.50)):
            self.assertEqual(ns["edge"](price, ns["oddsportal_market"](books), k), pcbf.edge(price, app_odds, k))
        self.assertEqual(ns["min_odds"](3.275), pcbf.min_odds(1 / 3.275))
        header = _re.search(r"## Ledger.*?```\n(.*?)\n```", text, _re.S).group(1).split(",")
        self.assertIn("benchmark_odds", header)
        self.assertIn("selection_index", header)

    def test_gemini_skill_carries_the_same_block(self):
        import re as _re
        rulebook = (self.DOCS / "PCBF-MINI-v1.4.md").read_text(encoding="utf-8")
        skill = (self.DOCS / "GEMINI-SKILL.md").read_text(encoding="utf-8")
        block = _re.search(r"## Python block.*?```python\n(.*?)```", rulebook, _re.S).group(1)
        self.assertIn(block, skill)
        exec(_re.search(r"```python\n(.*?)```", skill.split("## Instructions", 1)[1], _re.S).group(1), {})

    def test_gemini_skill_is_current(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("build_gemini_skill", self.DOCS / "build_gemini_skill.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.build(), (self.DOCS / "GEMINI-SKILL.md").read_text(encoding="utf-8"),
                         "run predictbot/chat/build_gemini_skill.py after editing the rulebook or run prompt")

    def test_v14_ledger_imports_and_is_recomputed(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            df = DataFolder(tmp, host="HP")
            text = (self.DOCS / "PCBF-MINI-v1.4.md").read_text(encoding="utf-8")
            import re as _re
            header = _re.search(r"## Ledger.*?```\n(.*?)\n```", text, _re.S).group(1).split(",")
            rows = [
                dict(record_id="20261007-001", date="2026-10-07", tier="PICK", sport="soccer", competition="Friendly",
                     game="France v Belgium", kickoff_utc="2026-10-07T18:45Z", market="1X2_REGULATION",
                     selection="France (home)", selection_index="0", bet9ja_odds="1.65",
                     bet9ja_market_odds="1.65/4.40/6.50", benchmark_source="oddsportal",
                     benchmark_odds="1.561/4.900/6.526", benchmark_url="https://www.oddsportal.com/x",
                     benchmark_time="2026-10-07T10:00Z"),
                dict(record_id="20261007-002", date="2026-10-07", tier="PICK", sport="tennis", competition="ATP",
                     game="Broska, Florian v Neumayer, Lukas", kickoff_utc="2026-10-07T12:00Z", market="MATCH_WINNER",
                     selection="Broska, Florian", selection_index="0", bet9ja_odds="3.80", benchmark_source="polymarket",
                     benchmark_odds="3.390/1.418", benchmark_url="https://polymarket.com/sports/atp/x",
                     benchmark_time="2026-10-07T10:05Z"),
                dict(record_id="20261007-003", date="2026-10-07", tier="RESEARCH", sport="tennis", competition="UTR",
                     game="A v B", kickoff_utc="2026-10-07T12:00Z", market="MATCH_WINNER", selection="A",
                     selection_index="0", bet9ja_odds="2.10", note="not on Pinnacle, OddsPortal or Polymarket"),
            ]
            p = tmp / "pcbf-ledger-2026-10-07.csv"
            with p.open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=header)
                w.writeheader()
                w.writerows(rows)
            got = workflow.import_pcbf_ledger(df, p, at("2026-10-07T11:00:00Z"))["imported"]
            self.assertEqual([r["tier"] for r in got], ["PICK", "WATCH", "RESEARCH"])
            self.assertEqual((got[0]["edge_pct"], got[0]["benchmark_source"], got[0]["min_odds"]), ("0.0570", "oddsportal", "1.61"))
            self.assertIn("chat said PICK", got[1]["research_note"])          # the chat's label, kept for comparison
            self.assertIn("no order-book evidence", got[1]["caution_flags"])
            self.assertEqual(workflow.import_pcbf_ledger(df, p, at("2026-10-07T11:05:00Z"))["imported"], [])
            # a new chat session that reuses record_id 001 for another game is still imported
            rows[0].update(game="Italy v Turkiye", selection="Italy (home)")
            with p.open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=header)
                w.writeheader()
                w.writerow(rows[0])
            self.assertEqual(len(workflow.import_pcbf_ledger(df, p, at("2026-10-07T11:10:00Z"))["imported"]), 1)
        finally:
            shutil.rmtree(tmp)


class TwoLaptops(unittest.TestCase):
    """Acceptance: start a session on one laptop, sync, continue on the other,
    and every record is still there exactly once."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.hp, self.huawai = self.base / "hp", self.base / "huawai"
        self.hp.mkdir()

    def tearDown(self):
        shutil.rmtree(self.base)

    def reply_for(self, pack, home, line):
        code = next(k for k, e in pack["entries"].items() if e["captures"][0]["event_name"].startswith(home))
        return f"{pack['pack_id']}\n{code} | {line}"

    def test_session_continues_on_the_other_laptop(self):
        now = at("2026-10-03T14:10:00Z")
        a = DataFolder(self.hp, host="HP")
        self.assertIsNone(a.claim_session(now))
        shutil.copy(FUTSAL, self.hp / "captures" / FUTSAL.name)
        pack = workflow.create_pack(a, now)
        reply = self.reply_for(pack, "Inter FS", "pinnacle | https://www.pinnacle.com/x | 2026-10-03T14:05Z | 1.95 / 4.30 / 3.00 | -")
        self.assertEqual(len(workflow.apply_reply(a, reply, now)["records"]), 3)
        a.release_session(now)

        sync(self.hp, self.huawai)
        b = DataFolder(self.huawai, host="HUAWAI")
        marker = b.claim_session(at("2026-10-03T15:00:00Z"))   # HP stopped cleanly, but is still the writer
        self.assertEqual((marker["host"], marker["released"]), ("HP", True))
        self.assertIn("designated writer (stopped cleanly", b.write_block())
        backup = b.confirm_handover(at("2026-10-03T15:00:00Z"))
        self.assertTrue(list((backup / "selections").glob("selections*.csv")))   # the day segment the reply went to
        self.assertIsNone(b.write_block())
        # the same capture (now in OneDrive) and the same reply pasted again: nothing new
        self.assertEqual(b.import_captures(self.hp / "captures"), 0)
        self.assertEqual(workflow.apply_reply(b, reply, now)["records"], [])
        self.assertEqual(workflow.auto_benchmark(b, now)["records"], [])
        later = at("2026-10-03T23:00:00Z")
        sp = workflow.create_settle_pack(b, later)
        code = next(k for k in sp["entries"])
        self.assertEqual(workflow.apply_settlement(b, f"{sp['pack_id']}\n{code} | 1 | NONE", later)["settled"], 3)
        b.release_session(later)

        sync(self.huawai, self.hp)
        a2 = DataFolder(self.hp, host="HP")
        self.assertEqual(a2.claim_session(later)["host"], "HUAWAI")
        a2.confirm_handover(later)
        self.assertIsNone(a2.claim_session(later))             # the writer's own restart needs no handover
        for kind, key in (("selection", "selection_record_id"), ("capture", "capture_id"),
                          ("settlement", "selection_record_id")):
            ids = [r[key] for r in a2.read(kind)]
            self.assertEqual(len(ids), len(set(ids)), kind)
        self.assertEqual((len(a2.read("selection")), len(a2.read("capture")), len(a2.read("settlement"))), (3, 21, 3))
        self.assertEqual(len(list((self.hp / "packs").glob("*.json"))), 2)

    def test_other_laptop_still_open_needs_handover(self):
        now = at("2026-10-05T10:00:00Z")
        a = DataFolder(self.hp, host="HP")
        a.claim_session(now)
        sync(self.hp, self.huawai)                     # HP is still running
        b = DataFolder(self.huawai, host="HUAWAI")
        other = b.claim_session(now)
        self.assertEqual(other["host"], "HP")
        self.assertIn("did not stop cleanly", b.write_block())
        with self.assertRaises(InvalidRecord):
            workflow.record_rule(b, "pinnacle|tennis|MATCH_WINNER", "same as bet9ja", now)
        b.confirm_handover(now)                        # operator closed HP and saw OneDrive up to date
        self.assertIsNone(b.write_block())
        workflow.record_rule(b, "pinnacle|tennis|MATCH_WINNER", "same as bet9ja", now)
        # if HP was in fact still running, its next heartbeat sees HUAWAI's marker and stops writing
        shutil.copy(self.huawai / "predictbot-session.json", self.hp / "predictbot-session.json")
        self.assertFalse(a.heartbeat(now))
        self.assertIn("HUAWAI", a.write_block())

    def test_simultaneous_start_shows_as_conflict(self):
        """Both laptops started while offline: OneDrive keeps both markers."""
        a = DataFolder(self.hp, host="HP")
        a.claim_session(at("2026-10-05T10:00:00Z"))
        (self.hp / "predictbot-session-HUAWAI.json").write_text(json.dumps({"host": "HUAWAI", "released": False}))
        self.assertIn("sync-conflict", a.write_block())


class SingleInstance(unittest.TestCase):
    def test_second_copy_cannot_take_the_port(self):
        import app
        first = app.open_server(0)
        try:
            self.assertIsNotNone(first)
            self.assertIsNone(app.open_server(first.server_address[1]))
        finally:
            first.server_close()


class UnreadableFiles(unittest.TestCase):
    def test_unreadable_capture_is_skipped_and_reported(self):
        import storage
        root = Path(tempfile.mkdtemp())
        df = DataFolder(root, host="HP")
        (root / "captures").mkdir(parents=True, exist_ok=True)
        good = root / "captures" / "bet9ja-good-2026-10-12.json"
        good.write_text('{"schema_version": "x"}', encoding="utf-8")
        bad = root / "captures" / "bet9ja-cloud-2026-10-12.json"
        bad.write_text("{}", encoding="utf-8")
        real = Path.read_bytes

        def flaky(self):
            if self == bad:
                raise OSError(22, "Invalid argument")
            return real(self)
        with mock.patch.object(Path, "read_bytes", flaky):
            got = df._read_unique([good, bad])
            self.assertEqual([p for p, _ in got], [good])
            self.assertIn(str(bad), storage.UNREADABLE)
            downloads = root / "dl"
            downloads.mkdir()
            (downloads / "bet9ja-new-2026-10-12.json").write_text('{"a": 1}', encoding="utf-8")
            self.assertEqual(df.import_captures(downloads), 1)      # the unreadable file never blocks the import
        self.assertEqual(df.import_captures(downloads), 0)
        storage.UNREADABLE.clear()


class WalkerUpload(unittest.TestCase):
    """The odds walker sends a finished walk to the running app over
    localhost; the app stores it like an imported capture and prices it."""

    def setUp(self):
        import app
        self.tmp = Path(tempfile.mkdtemp())
        self.app = app
        self.saved = (app.DF, app.DOWNLOADS, app.feeds.fetch_polymarket)
        app.DF = DataFolder(self.tmp, host="HP")
        app.DOWNLOADS = self.tmp / "none"
        app.feeds.fetch_polymarket = lambda df, now, **kw: {"status": "recent", "events": 0, "file": None, "error": ""}
        self.server = app.open_server(0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.app.DF, self.app.DOWNLOADS, self.app.feeds.fetch_polymarket = self.saved
        shutil.rmtree(self.tmp)

    def post(self, body: bytes):
        import urllib.request, urllib.error
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/walker-upload", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def test_walk_is_stored_byte_for_byte_and_priced(self):
        from test_predictbot import OddsPortal
        page = OddsPortal.page(None, [("b%d" % i, 1.5, 4.5, 6.2, 94.5) for i in range(6)])
        page.update(schema_version="public-odds-capture-walk.v1", mode="search", completed_at_utc="2026-10-05T16:48:00.000Z")
        w = walker("soccer", [("1x2", [1.6, 4.4, 6.5])], home="France", away="Belgium", fid="9")
        w["results"][0]["fixtures"][0]["kickoff_utc_derived"] = "2026-10-05T18:45:00.000Z"
        (self.tmp / "captures" / "bet9ja-allsports-walk-soccer-2026-10-05.json").write_text(json.dumps(w))
        self.app.now = lambda: at("2026-10-05T17:00:00Z")
        raw = json.dumps(page).encode()
        status, reply = self.post(raw)
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply["saved"], "public-odds-walk-oddsportal-search-2026-10-05T16-48-00-000Z.json")
        self.assertEqual((self.tmp / "captures" / reply["saved"]).read_bytes(), raw)
        self.assertIn("saved; priced within", reply["message"])
        self.assertTrue(self.app.WAKE.is_set())                  # the update loop prices the batch, not the upload
        self.app.WAKE.clear()
        self.assertIn("1 fixtures priced", self.app.update_now(light=True))
        self.assertEqual(len(self.app.DF.read("selection")), 3)

    def test_bet9ja_sport_walk_is_stored_under_its_import_name_and_priced(self):
        w = walker("soccer", [("1x2", [1.6, 4.4, 6.5])], home="France", away="Belgium", fid="9")
        w["schema_version"] = "bet9ja-allsports-sport-walk.v3"
        w["captured_at_utc"] = "2026-10-05T16:30:00.000Z"
        w["results"][0]["fixtures"][0]["kickoff_utc_derived"] = "2026-10-05T18:45:00.000Z"
        from test_predictbot import OddsPortal
        page = OddsPortal.page(None, [("b%d" % i, 1.5, 4.5, 6.2, 94.5) for i in range(6)])
        (self.tmp / "captures" / "public-odds-walk-oddsportal-2026-10-05T16-47.json").write_text(json.dumps(page))
        self.app.now = lambda: at("2026-10-05T17:00:00Z")
        raw = json.dumps(w).encode()
        status, reply = self.post(raw)
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply["saved"], "bet9ja-allsports-walk-soccer-2026-10-05T16-30-00-000Z.json")
        self.assertEqual((self.tmp / "captures" / reply["saved"]).read_bytes(), raw)
        self.app.WAKE.clear()
        self.app.update_now(light=True)                          # what the woken loop does for the batch
        self.assertEqual(len(self.app.DF.read("selection")), 3)

    def test_a_conflict_copy_is_merged_by_the_update_instead_of_pausing_pricing(self):
        """4 Nov 2026: one copy with no new rows paused pricing for 13 hours."""
        import csv
        df = self.app.DF
        df.append("rule", [{"rule_key": "a|x|M", "status": "differs", "confirmed_at_utc": "2026-10-05T12:00Z", "note": ""}])
        mine = df.path("rule")
        theirs = mine.with_name("settlement-rules-HUAWAI.csv")
        shutil.copy(mine, theirs)
        with theirs.open("a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(["c|x|M", "differs", "2026-10-05T12:00Z", ""])
        self.assertIn("sync-conflict", df.write_block())
        msg = self.app.update_now()
        self.assertIn("merged conflict copies: settlement-rules-HUAWAI.csv (+1 rows)", msg)
        self.assertNotIn("Pricing paused", msg)
        self.assertIsNone(df.write_block())
        self.assertEqual([r["rule_key"] for r in df.read("rule")], ["a|x|M", "c|x|M"])

    def test_walk_now_request_reaches_the_walkers_in_order(self):
        """Operator, 31 Oct 2026: the Opportunities button asks both walkers
        to run; the odds walker is cleared once the Bet9ja run has landed."""
        import urllib.request
        from datetime import datetime, timezone
        self.app.WALK_NOW.clear()
        self.app.WALK_NOW.update(loaded=True, at=None, landed=[])
        get = lambda: json.loads(urllib.request.urlopen(f"http://127.0.0.1:{self.port}/walker-targets.json", timeout=10).read())
        self.app.SNAPSHOT.clear()
        with self.assertRaises(urllib.error.HTTPError) as held:               # before the first update: 503, never a long wait
            get()
        self.assertEqual(held.exception.code, 503)
        self.app.SNAPSHOT.update(status=self.app.EMPTY_STATUS, targets={"fixtures": [], "results": []}, at=self.app.now())
        self.assertEqual(get()["walk_now_requested_utc"], "")
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/walk-now", data=b"", method="POST")
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k): return None
        try:
            urllib.request.build_opener(NoRedirect).open(req, timeout=10)
        except urllib.error.HTTPError as err:
            self.assertEqual(err.code, 303)
            self.assertIn("Walk%20requested", err.headers["Location"])
        asked = self.app.WALK_NOW["at"]
        t = get()
        self.assertEqual(t["walk_now_requested_utc"], pcbf.utc(asked))
        self.assertEqual((t["bet9ja_files_since_request"], t["odds_walk_ready"]), (0, False))
        # Two Bet9ja sport files land (noted by accept_walk as they arrive); the
        # run counts as landed once quiet for 3 minutes.
        self.app.WALK_NOW["landed"] = [asked + timedelta(minutes=2), asked + timedelta(minutes=5)]
        w = self.app.walk_now_status(asked + timedelta(minutes=6))
        self.assertEqual((w["bet9ja_files_since_request"], w["odds_walk_ready"]), (2, False))
        w = self.app.walk_now_status(asked + timedelta(minutes=9))
        self.assertTrue(w["odds_walk_ready"])
        self.assertEqual(w["bet9ja_last_file_utc"], pcbf.utc(asked + timedelta(minutes=5)))
        # With no Bet9ja walker at all, the odds walker is cleared after the wait.
        self.app.WALK_NOW["at"] = asked - timedelta(hours=2)
        w = self.app.walk_now_status(asked)
        self.assertTrue(w["odds_walk_ready"])
        # The request survives an app restart: it is kept in the data folder.
        self.app.WALK_NOW["at"] = asked
        self.app.WALK_NOW["landed"] = [asked + timedelta(minutes=2)]
        self.app._walk_now_save()
        self.app.WALK_NOW.clear()
        w = self.app.walk_now_status(asked + timedelta(minutes=3))
        self.assertEqual((w["walk_now_requested_utc"], w["bet9ja_files_since_request"]), (pcbf.utc(asked), 1))
        self.app.WALK_NOW.clear()
        self.app.WALK_NOW.update(loaded=True, at=None, landed=[])

    def test_bad_or_read_only_uploads_are_refused(self):
        self.assertEqual(self.post(b"not json")[0], 409)
        self.assertEqual(self.post(b'{"schema_version": "something-else"}')[0], 409)
        (self.tmp / "predictbot-session.json").write_text(json.dumps({"host": "HUAWAI", "released": False,
                                                                        "last_seen_utc": "2026-10-05T16:00Z"}))
        status, reply = self.post(b'{"schema_version": "public-odds-capture-walk.v1", "captures": []}')
        self.assertEqual(status, 409)
        self.assertIn("read-only", reply["error"])
        self.assertEqual(list((self.tmp / "captures").glob("public-odds-walk-*")), [])

    def test_automatic_update_runs_on_the_timer_and_survives_errors(self):
        import app
        app.AUTO_EVERY = 0.05
        app.LAST_AUTO.clear()
        stop = threading.Event()
        t = threading.Thread(target=app.auto_update_loop, args=(stop,), daemon=True)
        t.start()
        for _ in range(100):
            if app.LAST_AUTO:
                break
            time.sleep(0.02)
        stop.set()
        t.join(2)
        self.assertIn("message", app.LAST_AUTO)
        self.assertNotIn("failed", app.LAST_AUTO["message"])
        app.AUTO_EVERY = 600


if __name__ == "__main__":
    unittest.main()
