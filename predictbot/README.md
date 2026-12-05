# PredictBot

PredictBot finds Bet9ja prices that pay more than the fair market price. It runs the PCBF Mini v1.3 rulebook as code on your own laptop: it reads the capture files your browser extensions save, compares Bet9ja with benchmark prices, logs every priced selection, and measures whether the method works. It never places a bet.

## Start it

Double-click **`PredictBot.cmd`** in the repo folder (make a desktop shortcut to it). It updates the code from GitHub, then opens http://localhost:8000.

By hand: `python predictbot/app.py "C:\Users\<you>\OneDrive\PredictBot"`. Python 3.10+ and nothing else. With no folder given it uses `%OneDrive%\PredictBot`.

Stop it with the **Stop PredictBot** button (top right) before switching laptops.

## The daily loop

1. **Capture** with the Chrome extensions:
   - Bet9ja: `browser_extension/bet9ja-allsports-evidence-capture-v0.2.2/` (walker 0.4.0). "Walk sport" by hand, or its schedule walks every chosen sport every few hours and sends the captures to the app.
   - Benchmarks: `browser_extension/public-odds-capture-walker/` on OddsPortal, close in time to the Bet9ja walk. **Find all Bet9ja games** (walker 0.5.0) searches OddsPortal for every Bet9ja game the app still lacks a benchmark for; a walk from a sport page only reaches the ~60 matches that page lists. **Polymarket needs no capture**: the app reads its public feed itself (below).
   - **Cancellation-priced Polymarket games** (28 Nov 2026). Polymarket's soccer rules settle a game that is cancelled, postponed past its deadline or abandoned as a draw, and traders price that in before kickoff (draw 0.97, both wins near 0.01). Bet9ja voids such a game. A three-way quote with the draw at 50% or more is refused as a benchmark ("market priced for a cancellation") and as a close; a Polymarket draw resolution on such a game is not settled automatically (it waits on Pending for a hand settlement); and selections settled WIN or LOSE that way before this rule get a VOID correction row.
   - Your bets: `browser_extension/bet9ja_capture/` ("Capture open bets", settled bets).
2. **Opportunities.** The app updates itself once at startup and every 10 minutes after that: it copies new files from Downloads into the data folder (bytes unchanged), fetches Polymarket's upcoming games, links tickets, settles results, and prices every fixture it can match to a benchmark. Opening the page shows the last update's note; it never runs the update itself (reading hundreds of captures off OneDrive can take minutes), and **Update now** runs one at once. The app also accepts walks the odds walker sends it directly (`/walker-upload`), so with the walker's schedule on, prices, results and settlements keep arriving without anyone at the keyboard. You see:
   - **Coverage by sport**: fixtures captured, with usable prices, screened out by the rulebook, benchmarked, unresolved (with reasons), on the shortlist.
   - **Shortlist**: PICK and PM_PAPER for upcoming games, with **min odds**: the lowest Bet9ja price that still clears +3% at the fair probability.
   - **Recheck**: type the Bet9ja price you see just before betting. The app stores the initial and rechecked odds and recomputes the edge and tier. Below min odds, skip it.
   - **Your bets, automatically**: open and settled bet captures are read on every load. A ticket leg on a game and side the app logged before the bet becomes a bet record when it is staked as a single (the singles part of a system ticket; accumulator-only legs are reported on the Bets page, not counted). Settled legs settle every logged selection of that game (a lost 1X2 leg needs the score to tell draw from away). Nothing is entered by hand; the manual form on Bets is only for a bet with no capture.
3. **Pending.** Everything waiting on you:
   - **Match review**: a benchmark event whose names only partly agree, or whose page has no kickoff time, or two events that both fit. Pick *Same game* or *Different*. If a higher-priority source is waiting for review, the fixture waits too, so a lower source never wins by default.
   - **Settlement rules to confirm** (below).
   - **No benchmark yet**: capture those sports on OddsPortal or Polymarket, or send them to a chat as a research pack (optional).
   - **Settlement**: finished games settle themselves (see **Results** below). Pending lists the ones still waiting and why. A settlement pack through a chat is only for what is left.
   - **Handover** and **OneDrive conflicts** when they occur.
3b. **The Odds API** (optional, since 14 Oct 2026). With a key from the-odds-api.com in the data folder as `the-odds-api.json` (`{"key": "..."}`; optional `"every_hours"`, `"sports"` (API sport keys), `"region"`), each update fetches every configured league's h2h prices from every bookmaker in the region and saves them as `the-odds-api-<time>.json` (never with the key). The app prices from the mean of the bookmakers' cautious de-vigged probabilities (source `oddsapi`, ranked after Oddschecker and before Polymarket) and, when Pinnacle is among them, from Pinnacle's own row (source `pinnacle`, the rulebook's first choice). Betfair exchange back prices in the feed (`betfair_ex_eu`/`_uk`/`_au`) are kept out of that mean and priced as their own source `betfair`, ranked second after Pinnacle and ahead of the OddsPortal mean (operator, 18 Oct 2026); a book whose back prices sum outside 100-110% is thin and gives no benchmark. The default 22 leagues (top European soccer, UEFA cups, MLS, Brazil, NBA, Euroleague, NHL, MLB, NFL, MMA) cost 22 requests per fetch; the fetcher stretches the interval so the requests left in the month last until it resets, so on the free 500 it runs about once a day and on a paid tier every 3 hours. Opportunities shows the games fetched and the requests left. Without the file nothing changes.

3b1. **Reads are incremental, and the Polymarket slices are fetched together** (since 7 Nov 2026). The six-hour slices of the 36-hour Polymarket horizon are fetched by a few threads at once instead of one after another (one fetch took about two minutes on a busy weekend). Each record file keeps its parsed rows in memory; a file that only grew has just the appended rows parsed, and readers get the cached rows (never edit them). Capture digests and parsed ticket files are remembered per file version. Before this a 130,000-row ledger was re-parsed on nearly every read and updates ran 3 to 5 minutes.
3b2. **Conflict copies merge themselves** (since 5 Nov 2026). A OneDrive sync-conflict copy of a record file used to pause pricing until Merge was pressed on Pending; on 4 Nov one copy with no new rows paused it for 13 hours. The writer now merges conflict copies at the start of each update (append-only; rows the original already has are skipped; the copy goes to .backup/) and says so in the last-update line. The other blocks, a newer data schema or another laptop holding the writer role, still wait for the operator on Pending.
3c. **Walk now, then stake** (Opportunities, since 31 Oct 2026). One button asks both walkers to run at once: the Bet9ja walker starts within a minute; the odds walker starts its search walk once the Bet9ja sport files have landed (no new file for 3 minutes, or 30 minutes after the request). Both read the request from `/walker-targets.json` every minute, schedule on or off, and act on each request once. About 20 minutes later the shortlist is priced on fresh captures, ready to recheck and stake. Performance shows why: far-out prices carry the edge and most of it is gone within a few hours (Price durability).
4. **Performance.** Forecast quality, paper results, WATCH split by why it is not a PICK (edge short, or edge there and a named caution holding it back; since 28 Oct 2026, so a caution whose rows keep positive CLV can be reconsidered, with a review line counting the freshness-caution rows against the 150-settled review point), CLV by lead time (hours from pricing to kickoff), Polymarket selections by the market's traded volume, price durability (for each priced edge the Bet9ja walker saw again before kickoff, whether the price was still at min odds at the next walk and at the last one; where Bet9ja puts its margin (its raw implied probability less the fair closing probability, in points, by outcome role overall and per competition; all four since 31 Oct 2026), CLV by hour of day of pricing (four-hour UTC bands) and by first sight (whether the Bet9ja capture came from the first walk to list the game, over the walk files of the last 14 days; both since 7 Nov 2026); measurements only, no rule changes, where the closing line value is (competitions with at least 10 closing prices ranked by mean CLV, and the best and worst 25 selections by CLV with their result), actual wagers, and the written evidence review. Closing prices come from the last Polymarket quote before kickoff and, since odds walker 0.6.4, from the closing odds the results walk reads off the finished OddsPortal page.
5. **Bets.** Your real betting from the open and settled bet captures: every ticket's P&L in total, by week placed and by sport, plus the singles placed on games the app logged, by sport. Ticket captures have no sport, so it is found by matching the teams (or a competition that belongs to one sport) to your Bet9ja sport walks; tickets mixing sports show as *mixed*, games never walked as *unknown*.

An empty shortlist is a valid result. Missing data is shown with a reason, never filled in.

## Benchmarks and tiers

Order of preference (PCBF Mini, with Polymarket added by the operator on 2026-10-05): Pinnacle (direct, or its row on an OddsPortal page), then the OddsPortal average, then Oddschecker, then Polymarket.

| Tier | Meaning |
|---|---|
| `PICK` | Valid benchmark, edge ≥ +3%, no caution. Notional ₦25. |
| `PM_PAPER` | Would be a PICK, but the only benchmark is Polymarket. A separate paper category until an evidence review allows Polymarket PICKs. Notional ₦25. |
| `WATCH` | Valid, but edge below +3% or a caution: stale benchmark, capture and benchmark over 6h apart, settlement rule unconfirmed, or (Polymarket) quote over 2h from the Bet9ja capture or price not a bid/ask midpoint. |
| `RESEARCH` | No usable benchmark: none found, or a Polymarket market that is too wide, too shallow or has no liquidity figure. |
| `REJECTED` | Failed validation: missing URL or time, wrong price count, benchmark after kickoff, duplicate, or a settlement rule that differs from Bet9ja's. |

**OddsPortal average.** Every complete bookmaker row gets the rulebook's cautious de-vig on its own (the lower of the proportional and power estimates per outcome), then the probabilities are averaged. A margin is never built from prices taken across different books, and Bet9ja's own row is excluded (audit 6 Oct; caution kept per bookmaker, 7 Oct). The averaged probabilities sum to just under 1, which keeps the rulebook's caution on draws and longshots; the rulebook's `edge()` returns them unchanged. Each selection lists the bookmakers used.

**Polymarket feed.** The app reads Polymarket's public data feed (`gamma-api.polymarket.com`, free, no key) instead of walking its pages: every game starting in the next 36 hours, in a few requests. Each fetch is saved as `captures/polymarket-feed-<time>.json` (game events with their moneyline markets, including each market's own rules text), so every price traces back to the response it came from. If the feed is unreachable, the day carries on with earlier fetches and OddsPortal. Esports are skipped. Polymarket's rules text is shown on Pending when you confirm a settlement rule.

Since 12 Nov 2026 the Gamma API answers feed requests (limit above 50) with HTTP 406 "gzip_required" unless the request accepts gzip; the app now sends `Accept-Encoding: gzip` on every Gamma request and inflates compressed answers. A failed feed fetch is printed to the console as `polymarket feed failed: <reason>` so a silent two-day gap cannot recur unnoticed.

**Polymarket evidence.** Each quote records its price basis. On every moneyline captured so far, the displayed price equals the bid/ask midpoint; a quote where it does not is labelled and cannot be PM_PAPER. Depth is judged on resting liquidity (≥ $5,000 on the thinnest leg) and spread (≤ 0.04); a quote with no liquidity figure is RESEARCH. There is no traded-volume floor: pre-match volume builds near kickoff, and a $5,000 floor rejected 597 of 627 feed quotes on 6 Oct (dropped 7 Oct). One exception since 28 Oct 2026, widened 6 Nov and again 5 Dec: a market whose every price still sits within 0.01 of the even split (0.495/0.505 on a two-way) is the market maker's seed, not an opinion, and is RESEARCH whatever volume it shows. Such markets had priced tennis doubles as PM_PAPER at +120% (zero volume), a few dollars of trades got four more past the zero-volume rule, and on 5 Dec a UTR tennis market at exactly 0.50/0.50 with $7,200 traded priced a 3.70 Bet9ja outsider as an +85% PM_PAPER; a scan of the feed that day found most ITF, Setka Cup and UTR two-way markets sitting at the split. The same price is never a closing price: a close already stored at the seeded price is left out of CLV and replaced by a correction row when a real quote before kickoff exists. These thresholds and the 2h freshness limit are rules under evaluation, set in `odds_sources.py` and `pcbf.py`.

**Settlement rules.** A benchmark must settle the way Bet9ja does. Pinnacle, OddsPortal and Oddschecker follow the standard convention for 1X2 (regulation time) and moneylines (overtime included). Where treatment varies, you confirm once per source, sport and market on the Pending page: tennis and table tennis retirement, cricket ties and no-results, MMA and boxing draws, and every Polymarket market. Until confirmed, those selections stay WATCH. A confirmation applies to future pricing; past records are not changed.

**Results.** Every logged game (PICK, PM_PAPER, WATCH and RESEARCH) gets a result without a chat, from three sources, checked once it is 3 hours past kickoff and for up to 7 days:
- **Your settled Bet9ja tickets** (see Bets).
- **Polymarket**: when Opportunities loads, the app fetches the resolved markets of finished games it matched to Polymarket (`gamma-api.polymarket.com`, at most every 30 minutes) and saves each response as `captures/polymarket-results-<time>.json`. A winner priced 1 settles the game. A 50-50 resolution (cancelled or tied) is left for you.
- **OddsPortal**: in the odds walker, **Walk results** visits the finished games' OddsPortal match pages and copies their `Final result` line, e.g. `5:4 OT (0:2, 3:2, 1:0, 1:0)`.

Results are read on Bet9ja's terms. 1X2 settles on regulation time, so after overtime, extra time or penalties the regulation periods are added up (that example is a 4:4 draw). Moneylines include overtime. Retirements, walkovers, awarded, cancelled and abandoned games are never settled automatically. For tennis, table tennis, cricket, MMA and boxing, Polymarket results are used only after you confirm its rule on Pending, and OddsPortal results only when the game finished normally. If two sources disagree, nothing is settled and Pending says so. The settlement records which source and file settled each selection.

**Provenance on every selection**: benchmark source, URL, the underlying bookmakers (OddsPortal lists every row it averaged), quote time, capture time, the capture file, price basis, market depth, settlement check, fair probability, min odds and app version.

## Closing prices and pre-kickoff snapshots

If the odds walker captured the same benchmark page again before kickoff, the app stores the last such quote after the game starts. It is labelled **closing price** only when taken within 5 minutes of kickoff; otherwise **pre-kickoff snapshot, N min before kickoff**. Closing prices pasted from a chat get the same label. A quote taken after kickoff is never used.

## Forecast quality

Performance scores every settled event that has a full priced market (PICK, PM_PAPER and WATCH alike): multi-outcome **Brier score** and **log loss**, with 95% intervals computed across events (outcomes of one match are not independent), by source, and against Bet9ja's own de-vigged prices on the same events. A calibration table compares forecast bands with observed frequencies. The rulebook's cautious de-vig gives probabilities that sum to slightly under 1, so they are normalised for scoring. Paper results and actual wagers are reported separately.

## Real money: written evidence review

Nothing unlocks automatically. A review on the Performance page records a written summary, a decision (continue paper, change method, stop, allow small real stakes) and whether Polymarket-only opportunities may be PICKs. The metrics at that moment are saved with it. The rulebook's 200 settled PICKs is shown as a review point.

## Two laptops

One GitHub repo; each laptop runs its own copy of the app; both use the same OneDrive data folder. Code never goes in OneDrive.

**One designated writer.** Only one laptop writes at a time. A synced lock file cannot guarantee that: both laptops can read a stale copy before OneDrive syncs. So the switch is an explicit handover:
1. On the laptop you are leaving, click **Stop PredictBot** (or press Ctrl+C in its window).
2. Wait until OneDrive shows **Up to date** on both laptops.
3. Start PredictBot on the other laptop. It opens read-only and names the current writer.
4. On its Pending page, click **Make <this laptop> the writer**. The record files are backed up to `.backup/handover-<time>-<laptop>/` first.

Restarting on the same laptop needs no handover.

**What catches mistakes:**
- **One copy per laptop.** The app holds port 8000; a second start just opens the running one.
- **Writer marker** (`predictbot-session.json`) names the designated writer. Any other laptop is read-only until the handover. If the old writer was in fact still running, it sees the new marker within a minute and stops writing.
- **OneDrive conflict copies** (`selections-HP.csv`, `settlements (1).csv`) block writes. **Merge** on Pending adds the copy's rows to the original (every original row kept; a copy row that matches an original row apart from timestamps is the same record written twice and is skipped) and moves the copy to `.backup/`.
- **Versions.** `predictbot-data.json` records the data-schema version and the last writer. A laptop with older code refuses to write until you `git pull` (the launcher does this).
- **Idempotent imports.** Captures are stored once by content hash. Pricing the same quote again, or pasting the same chat reply on either laptop, writes nothing new.

The handover is the protection; these checks are guards and indicators, not a guarantee.

## Automatic rechecks and the stake sheet (5 Dec 2026)

A game is priced once: its first capture is the paper record and never changes, so every Performance number stays comparable. Until 5 Dec nothing looked at a priced game again, so Opportunities showed each game's first-ever price and a WATCH could never become a PICK. Now every later Bet9ja capture of an upcoming priced game is run through the full rulebook against the freshest benchmark, and the result is appended to `rechecks/rechecks.csv` (origin `auto`) whenever it differs from the last evaluation: a new Bet9ja price, a moved benchmark, a tier or caution change. Opportunities shows every upcoming row at its latest recheck (the *As of* column), the **Stake sheet** above the shortlist lists PICK singles in kickoff order, at the latest price, including rows an automatic recheck promoted to PICK ("first priced WATCH"), and drops a PICK whose latest recheck no longer clears min odds. Performance has a separate **PICK, rechecked** group: each promoted selection counted once at its first promotion, judged at the rechecked price against the same close. Doubles stay off the sheet until the PICK review at 200 settled.

Pending has a **Near misses** list under "No benchmark yet": for each unbenchmarked fixture, a quote from any source within a day of kickoff that shares one side's name, so a team-name mismatch can be told from a game no sharp market lists.

## Open-exposure guard and "Your betting" (5 Dec 2026)

The Bets page reads the newest `bet9ja-open-bets-*.json` capture and shows, per fixture, what is open across every ticket (a leg in a 10-leg doubles ticket at unit 3 carries 27: every fold the leg sits in), fixtures where opposing selections of the same market are held on different tickets, fixtures on more open tickets than the cap, and identical duplicate slips. Fixtures are matched on team names plus kickoff date with any leading live score stripped, never on Bet9ja's fixture id. Opportunities shows the same warning on any shortlist or WATCH row whose game is already open. Caps come from an optional `guard.json` in the data folder: `{"max_open_tickets_per_fixture": 3, "max_open_stake_per_fixture": 300}`.

"Your betting" (same page) is a deterministic read of every captured ticket: results by ticket shape, stake by fold and by the tier of the leg, linked singles by the tier staked, time of day placed as a discipline measure (share of stake on legs the rulebook never offered, not ROI), self-hedging cost, and staking after a losing day against after a winning day. Every breakdown carries the stake-weighted closing line value of its legs next to the realised ROI; with few settled tickets the CLV is the number to trust. Nothing here changes a pricing rule and nothing places a bet.

## Data folder (synced, not in git)

| Path | Contents |
|---|---|
| `captures/*.json` | Raw captures, bytes unchanged; `polymarket-feed-*.json` are the app's own feed fetches |
| `captures/capture-records.csv` | One row per Bet9ja selection priced |
| `selections/selections.csv`, `selections/selections-YYYY-MM-DD.csv` | Every PICK, PM_PAPER, WATCH, RESEARCH and REJECTED record. Since 15 Nov 2026 new rows go to one file per UTC day; `selections.csv` holds the history before that and is never written again. The app reads the base file and then each day file in order. (OneDrive re-uploaded the 118 MB file after every append and finally refused writes to it.) |
| `selections/screening.csv` | Candidates screened when a research pack was made |
| `rechecks/rechecks.csv` | Bet9ja prices checked again before betting |
| `bets/bets.csv` | Actual wagers |
| `settlements/settlements.csv` | Results and notional returns |
| `closing-prices/closing-prices.csv` | Closing prices and labelled pre-kickoff snapshots, CLV |
| `reviews/match-reviews.csv` | Your match decisions |
| `reviews/evidence-reviews.csv` | Written evidence reviews |
| `rules/settlement-rules.csv` | Settlement rules you confirmed |
| `packs/*.json` | Research and settlement packs |
| `predictbot-data.json`, `predictbot-session.json` | Data version; the designated writer |

Rows are never edited or deleted. When a newer app adds columns, a file is rewritten once with the wider header (values unchanged, the original kept in `.backup/`). The daily views read the last two days of captures.

## Code

| File | Role |
|---|---|
| `pcbf.py` | Pure core: rulebook de-vig and edge, tiers, settlement rules, rechecks, snapshot labels, forecast scoring, performance |
| `odds_sources.py` | Captured pages and feed fetches to one quote format; matching and review grading |
| `feeds.py` | Fetches Polymarket's public feed and resolved results (the app's only network code) |
| `results.py` | Reads final results: Polymarket resolutions and OddsPortal `Final result` lines (settlement: `workflow.settle_from_results`) |
| `schemas.py` | Record definitions, versions, validation |
| `storage.py` | Append-only files, write guard, versions, conflict merge, session marker |
| `workflow.py` | The daily loop joining core and storage |
| `tickets.py` | Bet9ja ticket P&L, by-week and by-sport breakdowns, and leg parsing from bet captures (linking and settlement: `workflow.sync_tickets`; sport lookup: `workflow.betting_breakdown`) |
| `app.py` | Thin stdlib web interface |
| `chat/` | Optional: the PCBF Mini v1.4 rulebook and prompts for running the whole workflow in a chat, to compare with the app |
| `tests/` | `python -m unittest discover -s predictbot/tests` |
