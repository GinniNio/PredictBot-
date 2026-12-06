"""Open-exposure guard and betting-pattern analysis (operator, 5 Dec 2026)."""

import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import betting  # noqa: E402
import pcbf  # noqa: E402
import tickets  # noqa: E402
import workflow  # noqa: E402
from storage import DataFolder  # noqa: E402
from test_tickets import sel  # noqa: E402

NOW = datetime(2026, 12, 5, 8, 0, tzinfo=timezone.utc)


def leg(fixture, selection, market="1X2", odds="2.00", status=None):
    return {"fixture_and_time_raw": fixture, "market_raw": market, "selection": selection, "odds": odds,
            "leg_status": status, "competition_raw": "x"}


def ticket(tid, placed, legs, buckets=None, stake=None, status="OPEN"):
    buckets = buckets or []
    total = sum(Decimal(b["total_stake"]) for b in buckets) if buckets else Decimal(stake or "0")
    return {"bet9ja_ticket_id": tid, "placed_at_raw": placed, "legs": legs, "stake_buckets": buckets,
            "total_stake": f"{total:.2f}", "status" if status == "OPEN" else "ticket_status": status}


def bucket(k, unit, n):
    from math import comb
    c = comb(n, k)
    return {"combination_count": c, "fold_size": k, "unit_stake": f"{unit:.2f}", "total_stake": f"{unit * c:.2f}"}


def capture(tks, at, settled=False):
    return (Path("x.json"), {"schema_version": "bet9ja-settled-bets.v1" if settled else "bet9ja-ticket-capture.v1",
                             "captured_at_utc": at, "tickets": tks})


class OpenExposure(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.df = DataFolder(self.tmp, host="HP")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_stake_per_leg_counts_every_fold_the_leg_sits_in(self):
        t = tickets.all_tickets([capture([ticket("A", "04 Dec 2026 04:52",
                                                  [leg(f"T{i} - U{i}04 Dec 18:30", f"T{i}") for i in range(10)],
                                                  [bucket(2, 3, 10)])], "2026-12-05T06:00:00Z")])[0]
        per = betting.leg_stakes(t)
        self.assertEqual(per[0]["total"], Decimal(27))              # 9 doubles contain the leg, at 3 each
        self.assertEqual(per[0]["by_fold"], {2: Decimal(27)})
        t2 = tickets.all_tickets([capture([ticket("B", "04 Dec 2026 04:52", [leg("A - B04 Dec 18:30", "A"),
                                                                            leg("C - D04 Dec 18:30", "C")],
                                                   stake="50")], "2026-12-05T06:00:00Z")])[0]
        self.assertEqual(betting.leg_stakes(t2)[1]["total"], Decimal(50))   # a plain accumulator: the whole stake rides on each leg
        self.assertEqual(betting.shape(t), "doubles only")
        self.assertEqual(betting.shape(t2), "accumulator")

    def test_opposing_sides_duplicates_and_caps_are_found_by_team_names_not_fixture_text(self):
        fix = "Energie Cottbus - Osnabruck04 Dec 18:30"
        singles = [leg(fix, "Draw")] + [leg(f"Club{i} - Town{i}04 Dec 20:00", f"Club{i}") for i in range(4)]
        tks = [ticket("S1", "04 Dec 2026 04:52", singles, [bucket(1, 35, 5)]),
               ticket("S2", "04 Dec 2026 04:53", singles, [bucket(1, 35, 5)]),                 # an identical slip a minute later
               ticket("D1", "04 Dec 2026 04:55", [leg("1:0 " + fix, "Energie Cottbus")] + singles[1:3], [bucket(2, 9, 3)]),
               ticket("D2", "04 Dec 2026 04:56", [leg(fix, "Osnabruck")] + singles[3:], [bucket(2, 9, 3)])]
        caps = [capture(tks, "2026-12-05T06:00:00Z")]
        g = betting.open_exposure(self.df, NOW, caps, {"max_open_tickets_per_fixture": 3, "max_open_stake_per_fixture": None})
        self.assertEqual(g["open_tickets"], 4)
        f = next(x for x in g["fixtures"] if x["game"] == "Energie Cottbus v Osnabruck")
        self.assertEqual(sorted(f["tickets"]), ["D1", "D2", "S1", "S2"])            # the scored fixture text joined the same game
        self.assertEqual(f["stake"], Decimal(35 + 35 + 18 + 18))
        self.assertEqual(sorted(s["selection"] for s in f["sides"].values()), ["Draw", "Energie Cottbus", "Osnabruck"])
        self.assertTrue(any(x.startswith("opposing selections held") for x in f["flags"]))
        self.assertTrue(any("4 open tickets" in x for x in f["flags"]))
        self.assertEqual([[t["id"] for t in grp] for grp in g["duplicates"]], [["S1", "S2"]])
        # a logged selection on that game sees the exposure and the opposition
        s = {**sel("e9", 0, "Energie Cottbus (home)"), "event_name": "Energie Cottbus v Osnabruck", "kickoff_utc": "2026-12-04T17:30Z"}
        found = betting.exposure_for(g, s["event_name"], s["kickoff_utc"])
        self.assertIs(found, f)
        self.assertTrue(betting.opposes(f, s["market"], s["selection_index"], 3))
        self.assertIsNone(betting.exposure_for(g, "Nobody v Nothing", "2026-12-04T17:30Z"))

    def test_live_and_ended_markers_are_stripped_from_fixture_text(self):
        self.assertEqual(tickets.split_fixture("FC Machida Zelvia - Fagiano OkayamaLIVE72'", None)[:2], ("FC Machida Zelvia", "Fagiano Okayama"))
        self.assertEqual(tickets.split_fixture("Imabari - Oita TrinitaEnded", None)[:2], ("Imabari", "Oita Trinita"))
        self.assertEqual(tickets.split_fixture("Alaves - Espanyol04 Dec 21:00", None)[:2], ("Alaves", "Espanyol"))

    def test_only_the_newest_open_capture_counts_and_settled_tickets_drop_out(self):
        old = [ticket("O1", "03 Dec 2026 10:00", [leg("A - B03 Dec 20:00", "A")], stake="20")]
        new = [ticket("N1", "04 Dec 2026 10:00", [leg("C - D04 Dec 20:00", "C")], stake="30"),
               ticket("N2", "04 Dec 2026 10:01", [leg("E - F04 Dec 20:00", "E")], stake="40")]
        done = [ticket("N2", "04 Dec 2026 10:01", [leg("E - F", "E", status="WON")], stake="40", status="WON")]
        g = betting.open_exposure(self.df, NOW, [capture(old, "2026-12-03T12:00:00Z"), capture(new, "2026-12-04T12:00:00Z"),
                                                  capture(done, "2026-12-05T06:00:00Z", settled=True)])
        self.assertEqual([f["game"] for f in g["fixtures"]], ["C v D"])
        self.assertEqual(g["open_stake"], Decimal(30))
        self.assertAlmostEqual(g["age_hours"], 20.0)


class Patterns(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.df = DataFolder(self.tmp, host="HP")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_breakdowns_carry_weighted_clv_leak_share_hedging_and_post_loss_staking(self):
        # two logged games: e1 (Alpha FC v Beta United, PICK home) and e2 (Cobras v Dingos, WATCH Cobras)
        s1 = {**sel("e1", 0, "Alpha FC (home)", tier="PICK", kick="2026-12-03T19:00Z", priced="2026-12-03T02:00Z")}
        s2 = {**sel("e2", 0, "Cobras", "MONEYLINE_INC_OT", "basketball", kick="2026-12-04T19:00Z", priced="2026-12-04T02:00Z")}
        self.df.append("selection", [s1, s2])
        self.df.append("closing", [pcbf.closing_record(s1, "pinnacle", "https://p/1", datetime(2026, 12, 3, 18, 50, tzinfo=timezone.utc),
                                                       [2.20, 3.4, 3.6], "test")[0],
                                   pcbf.closing_record(s2, "polymarket", "https://p/2", datetime(2026, 12, 4, 18, 50, tzinfo=timezone.utc),
                                                       [1.80, 2.10], "test")[0]])
        day1 = [ticket("W1", "03 Dec 2026 05:00", [leg("Alpha FC - Beta United", "Alpha FC", status="WON"),
                                                   leg("Someone - Other", "Someone", status="WON")],
                       [bucket(1, 35, 2), bucket(2, 25, 2)], status="WON")]
        day2 = [ticket("L1", "04 Dec 2026 05:00", [leg("Cobras - Dingos", "1", "2 Way", status="LOST"),
                                                   leg("Cobras - Dingos", "2", "2 Way", odds="1.50", status="WON")],
                       [bucket(1, 10, 2)], status="LOST"),
                ticket("L2", "04 Dec 2026 05:10", [leg("Cobras - Dingos", "2", "2 Way", odds="1.50", status="WON"),
                                                   leg("Zed - Yed", "Zed", status="LOST")],
                       [bucket(1, 10, 2)], status="WON")]
        day3 = [ticket("O1", "05 Dec 2026 05:00", [leg("Pq - Rs05 Dec 20:00", "Pq"), leg("Tu - Vw05 Dec 20:00", "Tu")],
                       [bucket(1, 60, 2)])]
        caps = [capture(day1 + day2, "2026-12-05T06:05:00Z", settled=True), capture(day3, "2026-12-05T06:09:00Z")]
        sync = workflow.sync_tickets(self.df, NOW, captures=caps, write=True)
        tks = sync["tickets"]
        p = betting.patterns(self.df, tks, sync["legs"], NOW)
        by_shape = {r["key"]: r for r in p["by_shape"]}
        self.assertEqual(set(by_shape), {"singles and doubles", "singles only"})
        w1 = by_shape["singles and doubles"]
        self.assertEqual((w1["settled"], w1["won"]), (1, 1))
        self.assertEqual(w1["staked"], Decimal(95))
        # CLV: the Alpha leg carries 35 (single) + 25 (the one double) = 60 of 120 leg stake; its CLV is 2.20 vs fair 2.20 -> 0
        self.assertIsNotNone(w1["wclv"])
        self.assertAlmostEqual(w1["clv_cover"], 0.5)
        self.assertAlmostEqual(w1["leak_share"], 0.5)                     # the other leg was never priced
        folds = {(r["fold"], r["tier"]): r for r in p["by_fold_tier"]}
        self.assertEqual(folds[("singles", "PICK")]["stake"], Decimal(35))
        self.assertEqual(folds[("doubles", "PICK")]["stake"], Decimal(25))
        self.assertEqual(folds[("singles", "unpriced")]["stake"], Decimal(35 + 10 + 10 + 10 + 60 + 60))   # Someone, L1 "2", L2 "2", Zed, both O1 legs
        tiers = {r["key"]: r for r in p["by_tier"]}
        self.assertEqual(tiers["PICK"]["tickets"], 1)                      # the linked single
        self.assertEqual(p["hedge_total"]["fixtures"], 1)                   # Cobras 1 on L1 against 2 on L1 and L2
        self.assertEqual(p["hedges"][0]["game"], "Cobras v Dingos")
        self.assertEqual(p["hedges"][0]["singles_pnl"], Decimal("0.00"))   # two 2s won 5 each at 1.50, the 1 lost 10
        after = {r["key"]: r for r in p["after"]}
        self.assertEqual(after["after a winning day"]["tickets"], 2)        # 4 Dec followed W1's win
        self.assertEqual(after["after a losing day"]["tickets"], 1)         # 5 Dec followed a losing 4 Dec
        self.assertEqual(after["after a losing day"]["mean_stake"], Decimal(120))
        blocks = {r["key"]: r for r in p["by_block"]}
        self.assertIn("04-07 WAT", blocks)                                  # 05:00 Lagos
        self.assertEqual(blocks["04-07 WAT"]["tickets"], 4)


if __name__ == "__main__":
    unittest.main()
