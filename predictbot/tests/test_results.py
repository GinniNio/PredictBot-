"""Automatic results: Polymarket's resolved markets and OddsPortal result
pages read by the walker settle logged games without a chat."""

import io
import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import results  # noqa: E402
import workflow  # noqa: E402
from storage import DataFolder  # noqa: E402
from test_tickets import sel  # noqa: E402

NOW = datetime(2026, 10, 7, 23, 0, tzinfo=timezone.utc)


def ml(outcomes, prices, resolved=True, question="A vs. B"):
    return {"question": question, "sportsMarketType": "moneyline", "outcomes": json.dumps(outcomes),
            "outcomePrices": json.dumps([str(p) for p in prices]), "closed": resolved,
            "umaResolutionStatus": "resolved" if resolved else None}


def soccer_event(slug, home, away, yes, resolved=True):
    qs = [f"Will {home} win on 2026-10-07?", f"Will {home} vs. {away} end in a draw?", f"Will {away} win on 2026-10-07?"]
    return {"slug": slug, "tags": [{"slug": "soccer"}], "markets": [
        ml(["Yes", "No"], [y, 1 - y], resolved, q) for q, y in zip(qs, yes)]}


class Parsers(unittest.TestCase):
    def test_final_result_text(self):
        r = results.parse_final("Final result \n5:4 OT\n (0:2, 3:2, 1:0, 1:0) \n1X2 Home/Away")
        self.assertEqual(r, {"score": (5, 4), "flag": "OT", "periods": [(0, 2), (3, 2), (1, 0), (1, 0)]})
        self.assertIsNone(results.parse_final('"final_result":"Final result","none"'))

    def test_regulation_time_for_1x2(self):
        # OT win is a regulation draw; penalties after 1:1; a plain soccer win
        self.assertEqual(results.oddsportal_result("Final result 5:4 OT (0:2, 3:2, 1:0, 1:0)", "ice_hockey", 3, False), (1, ""))
        self.assertEqual(results.oddsportal_result("Final result 4:3 pen. (1:0, 0:1, 0:0, 3:2)", "soccer", 3, False), (1, ""))
        self.assertEqual(results.oddsportal_result("Final result 2:0 (1:0, 1:0)", "soccer", 3, False), (0, ""))
        self.assertEqual(results.oddsportal_result("Final result 1:2 (1:0, 0:1, 0:1)", "ice_hockey", 3, False), (2, ""))

    def test_two_way_and_exceptions(self):
        self.assertEqual(results.oddsportal_result("Final result 5:4 OT (0:2, 3:2, 1:0, 1:0)", "ice_hockey", 2, False), (0, ""))
        self.assertEqual(results.oddsportal_result("Final result 2:1 (6:4, 3:6, 7:5)", "tennis", 2, True), (0, ""))
        for raw, variable in (("Final result 1:0 ret.", True), ("Final result 0:0 canc.", False),
                              ("Final result 2:2", False)):
            pos, why = results.oddsportal_result(raw, "tennis", 2, variable)
            self.assertIsNone(pos)
            self.assertIn("by hand", why)
        self.assertIsNone(results.oddsportal_result("Final result 3:2 OT (1:1, 1:1)", "ice_hockey", 3, False)[0])

    def test_polymarket_winner(self):
        self.assertEqual(results.polymarket_winner({"markets": [ml(["Lakers", "Kings"], [0, 1])]}), ("Kings", ""))
        self.assertEqual(results.polymarket_winner(soccer_event("s", "A FC", "B FC", [0, 1, 0])), ("Draw", ""))
        self.assertIsNone(results.polymarket_winner({"markets": [ml(["A", "B"], [0.5, 0.5])]})[0])
        self.assertEqual(results.polymarket_winner({"markets": [ml(["A", "B"], [0.995, 0.005], resolved=False)]}),
                         (None, "not resolved yet"))


class SettleFromResults(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.df = DataFolder(self.tmp, host="HP")
        self.df.append("selection", [sel("e1", 0, "Alpha FC (home)"), sel("e1", 1, "Draw"),
                                     sel("e1", 2, "Beta United (away)"),
                                     sel("e2", 0, "Cobras", "MONEYLINE_INC_OT", "basketball", odds="1.50"),
                                     sel("e2", 1, "Dingos", "MONEYLINE_INC_OT", "basketball", odds="2.60")])
        start = "2026-10-07T19:00Z"
        # Polymarket lists the basketball game away side first
        self.quotes = [
            {"source": "polymarket", "url": "https://polymarket.com/sports/x/soc-alp-bet-2026-10-07", "sport": "soccer",
             "start_utc": start, "captured_at_utc": "2026-10-07T12:00Z", "outcomes": ["Alpha FC", "Draw", "Beta United"],
             "probs": [0.4, 0.3, 0.3]},
            {"source": "polymarket", "url": "https://polymarket.com/sports/x/bk-din-cob-2026-10-07", "sport": "basketball",
             "start_utc": start, "captured_at_utc": "2026-10-07T12:00Z", "outcomes": ["Dingos", "Cobras"],
             "probs": [0.4, 0.6]}]
        self.calls = []

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def opener(self, events):
        def fake(url):
            self.calls.append(url)
            return io.BytesIO(json.dumps(events).encode())
        return fake

    def run_results(self, events, quotes=None):
        with mock.patch.object(workflow, "_result_quotes", lambda df, extra, now: quotes or self.quotes):
            return workflow.settle_from_results(self.df, NOW, opener=self.opener(events))

    def results_by_selection(self):
        return {s["selection_record_id"]: (s["result"], s["settlement_source"]) for s in self.df.read("settlement")}

    def test_polymarket_settles_both_games_in_bet9ja_order(self):
        r = self.run_results([soccer_event("soc-alp-bet-2026-10-07", "Alpha FC", "Beta United", [0, 0, 1]),
                              {"slug": "bk-din-cob-2026-10-07", "tags": [{"slug": "basketball"}],
                               "markets": [ml(["Dingos", "Cobras"], [0, 1])]}])
        self.assertEqual((r["games"], r["settled"]), (2, 5))
        got = {k: v[0] for k, v in self.results_by_selection().items()}
        self.assertEqual(got, {"sel_e1_0_12": "LOSE", "sel_e1_1_12": "LOSE", "sel_e1_2_12": "WIN",
                               "sel_e2_0_12": "WIN", "sel_e2_1_12": "LOSE"})
        self.assertEqual(len(self.calls), 1)                         # both slugs in one request
        self.assertTrue(list((self.tmp / "captures").glob("polymarket-results-*.json")))
        again = self.run_results([])
        self.assertEqual(again["settled"], 0)

    def test_offline_fetch_waits_before_retrying(self):
        import feeds
        def down(url):
            self.calls.append(url)
            raise OSError("network unreachable")
        groups = workflow.due_results(self.df, NOW)
        self.assertTrue(groups)
        slugs = ["soc-alp-bet-2026-10-07"]
        self.assertEqual(feeds.fetch_polymarket_results(self.df, NOW, slugs, opener=down)["status"], "failed")
        self.assertEqual(feeds.fetch_polymarket_results(self.df, NOW, slugs, opener=down)["status"], "recent")
        self.assertEqual(len(self.calls), 1)                         # no second wait on a dead network
        later = NOW + feeds.RETRY_AFTER
        self.assertEqual(feeds.fetch_polymarket_results(self.df, later, slugs, opener=self.opener([]))["status"], "fetched")

    def test_unresolved_and_50_50_wait(self):
        r = self.run_results([soccer_event("soc-alp-bet-2026-10-07", "Alpha FC", "Beta United", [0.9, 0.05, 0.05], False),
                              {"slug": "bk-din-cob-2026-10-07", "tags": [{"slug": "basketball"}],
                               "markets": [ml(["Dingos", "Cobras"], [0.5, 0.5])]}])
        self.assertEqual(r["settled"], 0)
        self.assertEqual(sorted(w[3] for w in r["waiting"]),
                         ["Polymarket: not resolved yet", "Polymarket: resolved 50-50 (cancelled or tied): settle by hand"])

    def test_a_draw_resolution_on_a_cancellation_priced_game_is_not_a_result_and_earlier_ones_are_voided(self):
        """28 Nov 2026: Polymarket settles an unplayed soccer game as a draw;
        Bet9ja voids it. The last pre-kickoff quote shows it (draw 0.97)."""
        import odds_sources, pcbf
        early = dict(self.quotes[0])                                             # a normal price the day before
        late = {**self.quotes[0], "captured_at_utc": "2026-10-07T18:00Z", "probs": [0.015, 0.97, 0.015]}
        self.assertIn("priced for a cancellation", odds_sources.quote_problem(
            {**late, "closed": False, "spread": 0.01, "depth": 10000.0, "volume": 40000.0, "price_basis": "midpoint (bid/ask)"}))
        # an earlier run settled the draw WIN and the sides LOSE from the same resolution
        sels = {x["selection_record_id"]: x for x in self.df.read("selection")}
        old = [pcbf.settlement_and_closing(sels[r], "X", None, NOW, "polymarket result soc-alp-bet-2026-10-07")[0]
               for r in ("sel_e1_0_12", "sel_e1_1_12", "sel_e1_2_12")]
        self.df.append("settlement", old)
        closes = [pcbf.closing_record(sels[r], "polymarket", early["url"], datetime(2026, 10, 7, 18, 0, tzinfo=timezone.utc),
                                      [1 / p for p in late["probs"]], "auto: polymarket capture f.json")[0]
                  for r in ("sel_e1_0_12", "sel_e1_1_12", "sel_e1_2_12")]
        self.assertTrue(all(pcbf.cancelled_close(c) for c in closes))
        self.df.append("closing", closes)
        # a selection on another game, still unsettled, meets the same resolution now
        self.df.append("selection", [{**sel("e3", 1, "Draw"), "event_name": "Gamma Town v Delta City"}])
        q3 = {**late, "url": "https://polymarket.com/sports/x/soc-gam-del-2026-10-07", "outcomes": ["Gamma Town", "Draw", "Delta City"]}
        r = self.run_results([soccer_event("soc-gam-del-2026-10-07", "Gamma Town", "Delta City", [0, 1, 0])],
                             [early, late, q3, self.quotes[1]])
        waiting = {w[0]: w[3] for w in r["waiting"]}
        self.assertIn("no-result rule", waiting.get("Gamma Town v Delta City", ""))
        got = self.results_by_selection()
        self.assertEqual([got[k][0] for k in ("sel_e1_0_12", "sel_e1_1_12", "sel_e1_2_12")], ["VOID", "VOID", "VOID"])
        self.assertTrue(got["sel_e1_1_12"][1].startswith(workflow.NO_RESULT_VOID) and got["sel_e1_1_12"][1].endswith("WIN"))
        self.assertNotIn("sel_e3_1_12", got)                                     # the new one waits for a hand settlement
        rows = self.df.read("settlement")
        self.assertEqual(len(rows), 6)                                           # the three WIN/LOSE rows stay
        again = self.run_results([], [early, late, q3, self.quotes[1]])
        self.assertEqual(again["settled"], 0)                                    # voided once
        perf = pcbf.performance(self.df.read("selection"), rows, self.df.read("closing"))
        self.assertEqual(perf["by_tier"]["WATCH"]["with_clv"] if "by_tier" in perf else 0, 0)

    def walked(self, url, raw, kickoff="07 Oct 2026, 21:00"):
        run = {"source_key": "oddsportal", "mode": "results", "browser_utc_offset_minutes": 120,
               "captures": [{"role": "result", "capture_status": "RESULT_OK", "source_url": url,
                             "captured_at_utc": "2026-10-07T22:30:00Z", "final_result_raw": raw, "kickoff_raw": kickoff}]}
        self.df.save_capture("public-odds-walk-oddsportal-results-2026-10-07T22-30-00-000Z.json", json.dumps(run).encode())

    def test_oddsportal_result_page_settles_regulation_time(self):
        op = "https://www.oddsportal.com/football/h2h/alpha-AAAAAAAA/beta-BBBBBBBB/"
        quotes = [{"source": "oddsportal", "url": op, "page_url": op + "#Xy12", "sport": "soccer",
                   "start_utc": "2026-10-07T19:00Z", "captured_at_utc": "2026-10-07T12:00Z",
                   "outcomes": ["Alpha", "Draw", "Beta United"], "probs": [0.4, 0.3, 0.3]}]
        with mock.patch.object(workflow, "_result_quotes", lambda df, extra, now: quotes):
            targets = workflow.result_targets(self.df, NOW)
        self.assertEqual([t["url"] for t in targets], [op + "#Xy12"])   # the walker gets the match page with its hash
        self.walked(op + "#Xy12", "Final result 2:2 ET (1:0, 0:1, 1:1)")
        r = self.run_results([], quotes)
        self.assertEqual(r["games"], 1)
        got = {k: v for k, v in self.results_by_selection().items()}
        self.assertEqual(got["sel_e1_1_12"][0], "WIN")                    # 1:1 after 90 minutes: draw
        self.assertTrue(got["sel_e1_1_12"][1].startswith("oddsportal result"))

    def test_closing_odds_on_the_finished_page_become_the_closing_price(self):
        import odds_sources
        op = "https://www.oddsportal.com/football/h2h/alpha-AAAAAAAA/beta-BBBBBBBB/"
        books = [[2.10, 3.40, 3.60], [2.05, 3.50, 3.50], [2.15, 3.30, 3.70]]
        html = ("<body><div>07 Oct 2026,</div><div>21:00</div><div>Final result 2:2 (1:1, 1:1)</div><div>Bookmakers</div>"
                "<div>1</div><div>X</div><div>2</div><div>Payout</div>"
                + "".join(f"<div>b{i}</div><p>{a}</p><p>{x}</p><p>{c}</p><p>{100 / (1 / a + 1 / x + 1 / c):.1f}%</p>"
                          for i, (a, x, c) in enumerate(books)) + "<div>My coupon</div></body>")
        run = {"source_key": "oddsportal", "mode": "results", "browser_utc_offset_minutes": 120,
               "captures": [{"role": "result", "capture_status": "RESULT_OK", "source_url": op + "#Xy12",
                             "captured_at_utc": "2026-10-07T22:30:00Z", "final_result_raw": "Final result 2:2 (1:1, 1:1)",
                             "kickoff_raw": "07 Oct 2026, 21:00", "page_title": "Alpha - Beta United Odds, Predictions & H2H",
                             "html": html}]}
        quotes = odds_sources.quotes_from_walk(run, "results.json")
        self.assertEqual([q["source"] for q in quotes], ["oddsportal"])
        self.assertTrue(quotes[0]["closing"] and quotes[0]["closed"])     # a closing price, never a benchmark
        sels = self.df.read("selection")
        for r in sels:
            r["benchmark_url"] = op if r["sport"] == "soccer" else ""
        self.df.append("selection", [])                                   # (records above are in-memory copies)
        with mock.patch.object(self.df, "read", lambda kind: sels if kind == "selection" else []):
            with mock.patch.object(self.df, "append", lambda kind, rows: setattr(self, "closes", rows)):
                new = workflow.snapshot_closes(self.df, NOW, quotes)
        self.assertEqual(len(new), 3)
        self.assertEqual({c["snapshot_label"] for c in new}, {"closing price"})
        self.assertEqual(new[0]["quote_time_utc"], "2026-10-07T18:59Z")   # one minute before the 19:00 kickoff
        self.assertTrue(new[0]["origin"].startswith("closing odds on the finished page"))
        self.assertAlmostEqual(float(new[0]["closing_fair_odds"]), 2.20, delta=0.03)   # 2.10 with the 4.8% margin removed

    def test_a_finished_page_title_naming_the_away_team_first_is_read_in_page_order(self):
        """18 Oct 2026: the finished page for Arsenal W 1-1 Birmingham W had the
        <title> 'Birmingham W - Arsenal W Odds...'. The breadcrumb keeps the
        page's order, so the 1.10 stays Arsenal's."""
        import odds_sources
        html = ("<body><a>WSL</a><a>Arsenal W - Birmingham W</a><div>17 Oct 2026,</div><div>15:45</div>"
                "<div>Final result 1:1 (0:0, 1:1)</div><div>Bookmakers</div><div>1</div><div>X</div><div>2</div><div>Payout</div>"
                "<div>1xBet</div><p>1.10</p><p>9.54</p><p>19.10</p><p>93.8%</p>"
                "<div>BetInAsia</div><p>1.08</p><p>13.74</p><p>20.80</p><p>95.5%</p><div>My coupon</div></body>")
        cap = {"source_url": "https://www.oddsportal.com/football/h2h/arsenal-8CKOoQdn/birmingham-bHZFKao1/#SdYx6KUG",
               "captured_at_utc": "2026-10-18T20:00:00Z", "page_title": "Birmingham W - Arsenal W Odds, Predictions & H2H", "html": html}
        q = odds_sources.oddsportal_quotes(cap, 60)[0]
        self.assertEqual(q["outcomes"], ["Arsenal W", "Draw", "Birmingham W"])
        self.assertEqual(q["odds"], [1.09, 11.64, 19.95])
        # The pre-match title order is kept when the page agrees with it.
        cap["page_title"] = "Arsenal W - Birmingham W Odds, Predictions & H2H"
        self.assertEqual(odds_sources.oddsportal_quotes(cap, 60)[0]["outcomes"], ["Arsenal W", "Draw", "Birmingham W"])
        # Without a breadcrumb the match header (home, score, away) decides.
        cap["page_title"] = "Birmingham W - Arsenal W Odds, Predictions & H2H"
        cap["html"] = html.replace("<a>Arsenal W - Birmingham W</a>",
                                   "<h1><span>Arsenal W</span><img><b>1</b><b>-</b><b>1</b><img><span>Birmingham W</span></h1>")
        self.assertEqual(odds_sources.oddsportal_quotes(cap, 60)[0]["outcomes"], ["Arsenal W", "Draw", "Birmingham W"])
        # A sidebar fixture naming a team ("Tottenham W - Arsenal W") does not count as the header.
        cap["html"] = "<body><a>Birmingham W - Chelsea W</a><a>Home</a><a>Football</a>" + html[len("<body>"):]
        self.assertEqual(odds_sources.oddsportal_quotes(cap, 60)[0]["outcomes"], ["Arsenal W", "Draw", "Birmingham W"])
        cap["page_title"] = "Arsenal W - Birmingham W Odds, Predictions & H2H"
        self.assertEqual(odds_sources.oddsportal_quotes(cap, 60)[0]["outcomes"], ["Arsenal W", "Draw", "Birmingham W"])

    def test_a_reversed_finished_page_close_already_stored_gets_a_correction_row(self):
        op = "https://www.oddsportal.com/football/h2h/alpha-AAAAAAAA/beta-BBBBBBBB/"
        q = {"source": "oddsportal", "url": op, "sport": "soccer", "start_utc": "2026-10-07T19:00Z",
             "captured_at_utc": "2026-10-07T22:30:00Z", "outcomes": ["Alpha", "Draw", "Beta United"],
             "probs": [0.85, 0.10, 0.05], "closing": True, "closed": True, "file": "results.json"}
        sels = [r for r in self.df.read("selection") if r["sport"] == "soccer"]
        for r in sels:
            r["benchmark_url"] = op
            r["benchmark_odds"] = "1.15/9.00/17.00"
        home = sels[0]
        old = {"selection_record_id": home["selection_record_id"], "captured_at_utc": "2026-10-07T18:59Z", "source": "oddsportal",
               "closing_odds": "20.000/10.000/1.176", "closing_fair_odds": "20.000", "clv_pct": "-0.9",
               "origin": "closing odds on the finished page: results.json"}
        with mock.patch.object(self.df, "read", lambda kind: sels if kind == "selection" else [old] if kind == "closing" else []):
            with mock.patch.object(self.df, "append", lambda kind, rows: None):
                new = workflow.snapshot_closes(self.df, NOW, [q])
        fixed = next(c for c in new if c["selection_record_id"] == home["selection_record_id"])
        self.assertEqual(fixed["closing_odds"], "1.176/10.000/20.000")
        self.assertTrue(fixed["origin"].startswith("correction of a reversed close (20.000/10.000/1.176)"))
        # Read again with the same result: no second correction.
        with mock.patch.object(self.df, "read", lambda kind: sels if kind == "selection" else [old, fixed] if kind == "closing" else []):
            with mock.patch.object(self.df, "append", lambda kind, rows: None):
                again = workflow.snapshot_closes(self.df, NOW, [q])
        self.assertNotIn(home["selection_record_id"], {c["selection_record_id"] for c in again})

    def test_a_seeded_polymarket_price_is_never_a_close_and_a_stored_one_is_corrected(self):
        """6 Nov 2026: four Polymarket markets with a few dollars traded closed
        selections at 1.980/2.020. Such a quote is skipped as a close; a close
        already stored at that price is replaced when a real quote exists and
        is left out of CLV meanwhile."""
        pm = "https://polymarket.com/sports/wta/ten-ann-bea"
        seeded = {"source": "polymarket", "url": pm, "sport": "tennis", "start_utc": "2026-10-07T19:00Z",
                  "captured_at_utc": "2026-10-07T18:50:00Z", "outcomes": ["Ann", "Bea"], "probs": [0.505, 0.495],
                  "volume": 12.0, "closed": False, "file": "feed.json"}
        real = {**seeded, "captured_at_utc": "2026-10-07T18:55:00Z", "probs": [0.62, 0.38], "volume": 900.0}
        sels = [sel("e3", 0, "Ann", "MATCH_WINNER", "tennis"), sel("e3", 1, "Bea", "MATCH_WINNER", "tennis")]
        for r in sels:
            r["benchmark_url"], r["benchmark_source"], r["benchmark_odds"] = pm, "polymarket", "1.60/2.60"
            r["event_name"] = "Ann v Bea"
        with mock.patch.object(self.df, "read", lambda kind: sels if kind == "selection" else []):
            with mock.patch.object(self.df, "append", lambda kind, rows: None):
                self.assertEqual(workflow.snapshot_closes(self.df, NOW, [seeded]), [])          # the seed alone closes nothing
                new = workflow.snapshot_closes(self.df, NOW, [seeded, real])
        self.assertEqual({c["closing_odds"] for c in new}, {"1.613/2.632"})                    # the real quote, not the seed
        old = {"selection_record_id": sels[0]["selection_record_id"], "captured_at_utc": "2026-10-07T18:50Z", "source": "polymarket",
               "closing_odds": "1.980/2.020", "closing_fair_odds": "1.980", "clv_pct": "0.0101", "origin": "auto: polymarket capture feed.json"}
        with mock.patch.object(self.df, "read", lambda kind: sels if kind == "selection" else [old] if kind == "closing" else []):
            with mock.patch.object(self.df, "append", lambda kind, rows: None):
                fixed = workflow.snapshot_closes(self.df, NOW, [seeded, real])
        mine = next(c for c in fixed if c["selection_record_id"] == old["selection_record_id"])
        self.assertTrue(mine["origin"].startswith("correction of a seeded-market close (1.980/2.020)"))
        import pcbf
        perf = pcbf.performance(sels, [], [old], [])
        self.assertEqual(perf["by_tier"]["WATCH"]["with_clv"], 0)                           # the seeded close is left out

    def test_a_finished_page_close_with_the_favourite_on_the_other_side_is_not_stored(self):
        """18 Oct 2026: finished-page closes came out reversed (Bet9ja 19.00
        against a 1.16 close). A close that only agrees with the pricing-time
        benchmark read backwards is held back, not written."""
        op = "https://www.oddsportal.com/football/h2h/alpha-AAAAAAAA/beta-BBBBBBBB/"
        q = {"source": "oddsportal", "url": op, "sport": "soccer", "start_utc": "2026-10-07T19:00Z",
             "captured_at_utc": "2026-10-07T22:30:00Z", "outcomes": ["Alpha", "Draw", "Beta United"],
             "probs": [0.05, 0.10, 0.85], "closing": True, "closed": True, "file": "results.json"}
        sels = [r for r in self.df.read("selection") if r["sport"] == "soccer"]
        for r in sels:
            r["benchmark_url"] = op
            r["benchmark_odds"] = "1.15/9.00/17.00"                            # priced with Alpha the big favourite
        with mock.patch.object(self.df, "read", lambda kind: sels if kind == "selection" else []):
            with mock.patch.object(self.df, "append", lambda kind, rows: None):
                self.assertEqual(workflow.snapshot_closes(self.df, NOW, [q]), [])
        self.assertTrue(workflow._looks_reversed([20.0, 10.0, 1.18], "1.15/9.00/17.00"))
        self.assertFalse(workflow._looks_reversed([1.30, 6.00, 12.00], "1.15/9.00/17.00"))   # a real drift
        self.assertFalse(workflow._looks_reversed([2.10, 3.40, 3.60], "2/3/4"))

    def test_oddsportal_page_for_another_date_is_not_used(self):
        op = "https://www.oddsportal.com/football/h2h/alpha-AAAAAAAA/beta-BBBBBBBB/"
        quotes = [{"source": "oddsportal", "url": op, "sport": "soccer", "start_utc": "2026-10-07T19:00Z",
                   "captured_at_utc": "2026-10-07T12:00Z", "outcomes": ["Alpha", "Draw", "Beta United"],
                   "probs": [0.4, 0.3, 0.3]}]
        self.walked(op, "Final result 1:0 (1:0, 0:0)", kickoff="14 Oct 2026, 21:00")
        r = self.run_results([], quotes)
        self.assertEqual(r["settled"], 0)
        self.assertIn("different match date", r["waiting"][0][3])

    def test_sources_that_disagree_settle_nothing(self):
        op = "https://www.oddsportal.com/football/h2h/alpha-AAAAAAAA/beta-BBBBBBBB/"
        quotes = [self.quotes[0], {"source": "oddsportal", "url": op, "sport": "soccer", "start_utc": "2026-10-07T19:00Z",
                                   "captured_at_utc": "2026-10-07T12:00Z", "outcomes": ["Alpha", "Draw", "Beta United"],
                                   "probs": [0.4, 0.3, 0.3]}]
        self.walked(op + "#Xy12", "Final result 1:0 (1:0, 0:0)")
        r = self.run_results([soccer_event("soc-alp-bet-2026-10-07", "Alpha FC", "Beta United", [0, 1, 0])], quotes)
        self.assertEqual(r["settled"], 0)
        self.assertIn("sources disagree", r["problems"][0][1])

    def test_tennis_from_polymarket_needs_the_rule_confirmed(self):
        self.df.append("selection", [sel("e3", 0, "Ann", "MATCH_WINNER", "tennis"), sel("e3", 1, "Bea", "MATCH_WINNER", "tennis")])
        quotes = [{"source": "polymarket", "url": "https://polymarket.com/sports/wta/ten-ann-bea", "sport": "tennis",
                   "start_utc": "2026-10-07T19:00Z", "captured_at_utc": "2026-10-07T12:00Z",
                   "outcomes": ["Cobras", "Dingos"], "probs": [0.5, 0.5]}]
        r = self.run_results([{"slug": "ten-ann-bea", "tags": [{"slug": "tennis"}],
                               "markets": [ml(["Cobras", "Dingos"], [1, 0])]}], quotes)
        self.assertEqual(r["settled"], 0)
        self.assertIn("settlement rule unconfirmed", " ".join(w[3] for w in r["waiting"]))
        self.assertEqual(self.calls, [])                            # not even fetched
        self.df.append("rule", [{"rule_key": "polymarket|tennis|MATCH_WINNER", "status": "same as bet9ja",
                                 "confirmed_at_utc": "2026-10-07T22:00Z", "note": ""}])
        r = self.run_results([{"slug": "ten-ann-bea", "tags": [{"slug": "tennis"}],
                               "markets": [ml(["Cobras", "Dingos"], [1, 0])]}], quotes)
        self.assertEqual(r["games"], 1)


if __name__ == "__main__":
    unittest.main()
