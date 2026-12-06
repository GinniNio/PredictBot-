const test = require("node:test");
const assert = require("node:assert/strict");
const { JSDOM } = require("jsdom");
const { walkSport } = require("../sport_walker.js");

/**
 * Builds a fake Ice Hockey sidebar + simulates the site's own click
 * behavior via ONE delegated listener on `document` -- this survives
 * `body.innerHTML` replacement (simulating an in-place SPA navigation
 * per the operator's own rule 2), unlike per-element listeners which
 * would be destroyed along with the elements they were attached to.
 *
 * Scenario: sport starts collapsed (zero groups) with a "show more"
 * toggle; expanding reveals 2 groups (USA, Switzerland). USA has 1
 * competition (populated). Switzerland has 2: the real National League/
 * Swiss League ids from the confirmed live sidebar export, one
 * populated, one confirmed-empty. A third, deliberately mismatched
 * competition (`g-999_mismatch`) navigates to WRONG content, to exercise
 * INVALID_CONTENT_MISMATCH.
 */
function buildFakeIceHockeySite() {
  const dom = new JSDOM(`<!DOCTYPE html><html><body>
    <div id="left_prematch_sport-4_ice_hockey_label-toggle">Ice Hockey</div>
  </body></html>`);
  const doc = dom.window.document;

  const SIDEBAR_EXPANDED = `
    <div id="left_prematch_sport-4_ice_hockey_label-toggle">Ice Hockey</div>
    <div id="left_prematch_sport-4_ice_hockey_buttonmore-toggle">Show 1 more</div>
    <div id="left_prematch_sport-4_ice_hockey_sg-1_usa_label-toggle">USA</div>
  `;
  const SIDEBAR_FULLY_EXPANDED = `
    <div id="left_prematch_sport-4_ice_hockey_label-toggle">Ice Hockey</div>
    <div id="left_prematch_sport-4_ice_hockey_buttonmore-toggle">Show less</div>
    <div id="left_prematch_sport-4_ice_hockey_sg-1_usa_label-toggle">USA</div>
    <div id="left_prematch_sport-4_ice_hockey_sg-44092_switzerland_label-toggle">Switzerland</div>
  `;

  function usaCompetitionLinks() {
    return `<a href="javascript:;" id="left_prematch_sport-4_ice_hockey_sg-1_usa_g-100_nhl">NHL</a>`;
  }
  function switzerlandCompetitionLinks() {
    return (
      `<a href="javascript:;" id="left_prematch_sport-4_ice_hockey_sg-44092_switzerland_g-4715478_national_league">National League</a>` +
      `<a href="javascript:;" id="left_prematch_sport-4_ice_hockey_sg-44092_switzerland_g-5527435_swiss_league">Swiss League</a>` +
      `<a href="javascript:;" id="left_prematch_sport-4_ice_hockey_sg-44092_switzerland_g-999_mismatch">Mismatch Comp</a>`
    );
  }

  function populatedCompetitionPage(breadcrumb) {
    const heading = breadcrumb.split(">").at(-1);
    return `
      <div class="sports-view__crumbs">${breadcrumb}</div>
      <div class="sports-view__bar pl15"><div class="txt-gray">${heading}</div></div>
      <div class="sports-table">
        <div class="table-f">
          <div class="sports-table__td sports-table__time txt-c"><span>18:00</span></div>
          <div class="sports-table__td sports-table__matchup pr10" id="prematch_event-1001">
            <div class="sports-table__home txt-cut">Team A</div>
            <div class="sports-table__away txt-cut">Team B</div>
          </div>
        </div>
      </div>
      ${SIDEBAR_FULLY_EXPANDED_RESET}
    `;
  }
  const SIDEBAR_FULLY_EXPANDED_RESET = `
    <div id="left_prematch_sport-4_ice_hockey_label-toggle">Ice Hockey</div>
  `;

  function confirmedEmptyCompetitionPage(breadcrumb) {
    const heading = breadcrumb.split(">").at(-1);
    return `
      <div class="sports-view__crumbs">${breadcrumb}</div>
      <div class="sports-view__bar pl15"><div class="txt-gray">${heading}</div></div>
      <div class="gen__holder"><div class="search-results"><div class="gen__txt">There are no markets available.</div></div></div>
      ${SIDEBAR_FULLY_EXPANDED_RESET}
    `;
  }

  doc.addEventListener("click", (event) => {
    const id = event.target.id || "";

    if (id === "left_prematch_sport-4_ice_hockey_label-toggle") {
      if (!doc.getElementById("left_prematch_sport-4_ice_hockey_sg-1_usa_label-toggle")) {
        doc.body.innerHTML = SIDEBAR_EXPANDED;
      }
      return;
    }
    if (id === "left_prematch_sport-4_ice_hockey_buttonmore-toggle") {
      doc.body.innerHTML = SIDEBAR_FULLY_EXPANDED;
      return;
    }
    if (id === "left_prematch_sport-4_ice_hockey_sg-1_usa_label-toggle") {
      doc.body.innerHTML = SIDEBAR_FULLY_EXPANDED + usaCompetitionLinks();
      return;
    }
    if (id === "left_prematch_sport-4_ice_hockey_sg-44092_switzerland_label-toggle") {
      doc.body.innerHTML = SIDEBAR_FULLY_EXPANDED + switzerlandCompetitionLinks();
      return;
    }
    if (id === "left_prematch_sport-4_ice_hockey_sg-1_usa_g-100_nhl") {
      doc.body.innerHTML = populatedCompetitionPage("Ice Hockey>USA>NHL");
      return;
    }
    if (id === "left_prematch_sport-4_ice_hockey_sg-44092_switzerland_g-4715478_national_league") {
      doc.body.innerHTML = populatedCompetitionPage("Ice Hockey>Switzerland>National League");
      return;
    }
    if (id === "left_prematch_sport-4_ice_hockey_sg-44092_switzerland_g-5527435_swiss_league") {
      doc.body.innerHTML = confirmedEmptyCompetitionPage("Ice Hockey>Switzerland>Swiss League");
      return;
    }
    if (id === "left_prematch_sport-4_ice_hockey_sg-44092_switzerland_g-999_mismatch") {
      // Deliberately navigates to the WRONG competition's content.
      doc.body.innerHTML = populatedCompetitionPage("Ice Hockey>Switzerland>National League");
      return;
    }
  });

  return dom;
}

test("walkSport expands a collapsed sport, clicks 'show more' until its label stops containing 'more', and visits every competition in every group", async () => {
  const dom = buildFakeIceHockeySite();
  const summary = await walkSport(dom.window.document, {
    sportId: 4,
    sportSlug: "ice_hockey",
    oddsWaitMs: 0,
    identityWaitMs: 0,
    now: () => "2026-09-30T18:00:00.000Z",
  });

  assert.equal(summary.groups_seen, 2);
  assert.equal(summary.capture_status, "ODDS_MISSING");
  assert.equal(summary.groups_discovered, 2);
  assert.equal(summary.groups_failed, 0);
  assert.equal(summary.competitions_seen, 4); // USA/NHL + Switzerland's 3
  assert.equal(summary.competitions_attempted, 4);
  assert.equal(summary.competitions_successful, 3);
  assert.equal(summary.competitions_validated, 3);
  // The one deliberately-mismatched competition ("999") is the only
  // failure -- see the dedicated mismatch test below for its detail.
  assert.equal(summary.failures.length, 1);
  assert.equal(summary.failures[0].stage, "CONTENT_VALIDATION");
  assert.equal(summary.failures[0].competition_id, "999");

  const byId = Object.fromEntries(summary.results.map((r) => [r.competition_id, r]));
  assert.equal(byId["100"].parse_result, "populated");
  assert.equal(byId["100"].fixtures.length, 1);
  assert.equal(byId["100"].fixtures[0].participant_1, "Team A");

  assert.equal(byId["4715478"].parse_result, "populated");
  assert.equal(byId["5527435"].parse_result, "confirmed_empty");
  assert.deepEqual(byId["5527435"].fixtures, []);
});

test("walkSport flags a competition whose resulting breadcrumb disagrees with the one requested, discards its fixtures, and records it as a failure", async () => {
  const dom = buildFakeIceHockeySite();
  const summary = await walkSport(dom.window.document, {
    sportId: 4,
    sportSlug: "ice_hockey",
    oddsWaitMs: 0,
    identityWaitMs: 0,
    now: () => "2026-09-30T18:00:00.000Z",
  });

  const mismatch = summary.results.find((r) => r.competition_id === "999");
  assert.equal(mismatch.parse_result, "invalid_content_mismatch");
  assert.deepEqual(mismatch.fixtures, []);
  assert.equal(mismatch.failure_reason, "COMPETITION_IDENTITY_DID_NOT_MATCH_REQUESTED_COMPETITION");

  const failureRecord = summary.failures.find((f) => f.competition_id === "999");
  assert.equal(failureRecord.stage, "CONTENT_VALIDATION");
  assert.equal(failureRecord.reason, "COMPETITION_IDENTITY_DID_NOT_MATCH_REQUESTED_COMPETITION");
});

test("walkSport records a MISSING_COMPETITION failure when a competition's link fails to come back after reopening the sport/group", async () => {
  // USA has 2 competitions (NHL, AHL). After visiting NHL, the walker
  // reopens the sport and re-clicks the USA group toggle before trying
  // AHL -- this fake site deliberately only restores NHL's link on that
  // reopen, simulating a real-world inconsistency where a competition
  // link doesn't reliably come back. AHL's own link is then missing at
  // the exact moment walkSport tries to click it.
  const dom = new JSDOM(`<!DOCTYPE html><html><body>
    <div id="left_prematch_sport-4_ice_hockey_label-toggle">Ice Hockey</div>
  </body></html>`);
  const doc = dom.window.document;
  let usaGroupOpenedCount = 0;

  const SIDEBAR = `
    <div id="left_prematch_sport-4_ice_hockey_label-toggle">Ice Hockey</div>
    <div id="left_prematch_sport-4_ice_hockey_sg-1_usa_label-toggle">USA</div>
  `;

  doc.addEventListener("click", (event) => {
    const id = event.target.id || "";
    if (id === "left_prematch_sport-4_ice_hockey_label-toggle") {
      if (!doc.getElementById("left_prematch_sport-4_ice_hockey_sg-1_usa_label-toggle")) {
        doc.body.innerHTML = SIDEBAR;
      }
      return;
    }
    if (id === "left_prematch_sport-4_ice_hockey_sg-1_usa_label-toggle") {
      usaGroupOpenedCount += 1;
      const links =
        usaGroupOpenedCount === 1
          ? `<a href="javascript:;" id="left_prematch_sport-4_ice_hockey_sg-1_usa_g-100_nhl">NHL</a>
             <a href="javascript:;" id="left_prematch_sport-4_ice_hockey_sg-1_usa_g-200_ahl">AHL</a>`
          : `<a href="javascript:;" id="left_prematch_sport-4_ice_hockey_sg-1_usa_g-100_nhl">NHL</a>`; // AHL missing on reopen
      doc.body.innerHTML = SIDEBAR + links;
      return;
    }
    if (id === "left_prematch_sport-4_ice_hockey_sg-1_usa_g-100_nhl") {
      doc.body.innerHTML = `
        <div class="sports-view__crumbs">Ice Hockey>USA>NHL</div>
        <div class="sports-view__bar pl15"><div class="txt-gray">NHL</div></div>
        <div class="sports-table"><div class="table-f">
          <div class="sports-table__td sports-table__matchup pr10" id="prematch_event-1"><div class="sports-table__home">A</div><div class="sports-table__away">B</div></div>
        </div></div>
        <div id="left_prematch_sport-4_ice_hockey_label-toggle">Ice Hockey</div>
      `;
    }
  });

  const summary = await walkSport(doc, { sportId: 4, sportSlug: "ice_hockey", oddsWaitMs: 0, identityWaitMs: 0 });

  assert.equal(summary.competitions_seen, 2);
  const failureRecord = summary.failures.find((f) => f.stage === "MISSING_COMPETITION");
  assert.ok(failureRecord, "expected a MISSING_COMPETITION failure record");
  assert.equal(failureRecord.competition_id, "200");
  assert.equal(failureRecord.reason, "COMPETITION_LINK_NOT_FOUND_AT_CLICK_TIME");
});

test("walkSport records a typed failure and returns an honest empty summary when the sport root itself is missing", async () => {
  const dom = new JSDOM("<!DOCTYPE html><html><body></body></html>");
  const summary = await walkSport(dom.window.document, { sportId: 4, sportSlug: "ice_hockey", oddsWaitMs: 0, identityWaitMs: 0 });

  assert.equal(summary.groups_seen, 0);
  assert.equal(summary.capture_status, "PARTIAL");
  assert.equal(summary.competitions_attempted, 0);
  assert.deepEqual(summary.results, []);
  assert.equal(summary.failures.length, 1);
  assert.equal(summary.failures[0].reason, "SPORT_TOGGLE_NOT_FOUND");
});

test("walkSport respects maxGroups and maxCompetitionsPerGroup caps", async () => {
  const dom = buildFakeIceHockeySite();
  const summary = await walkSport(dom.window.document, {
    sportId: 4,
    sportSlug: "ice_hockey",
    oddsWaitMs: 0,
    identityWaitMs: 0,
    now: () => "2026-09-30T18:00:00.000Z",
    maxGroups: 1,
    maxCompetitionsPerGroup: 1,
  });

  assert.equal(summary.groups_seen, 1);
  assert.equal(summary.capture_status, "ODDS_MISSING");
  assert.equal(summary.competitions_attempted, 1);
});

test("walkSport captures a Specials Basketball match with punctuated group ID and player markets", async () => {
  const root = 'left_prematch_sport-2000002_specials_basketball';
  const group = `${root}_sg-30144_germany_-_bbl_specials`;
  const link = `${group}_g-10231969_hamburg_towers_-_rostock_seawolves`;
  const dom = new JSDOM(`<!doctype html><div id="${root}_label-toggle">Specials Basketball</div>`);
  const doc = dom.window.document;
  const sidebar = `<div id="${root}_label-toggle">Specials Basketball</div><div id="${group}_label-toggle">Germany - BBL Specials</div>`;
  doc.addEventListener('click', (event) => {
    if (event.target.id === `${root}_label-toggle` && !doc.getElementById(`${group}_label-toggle`)) doc.body.innerHTML = sidebar;
    if (event.target.id === `${group}_label-toggle`) doc.body.innerHTML = sidebar + `<a id="${link}">Hamburg Towers - Rostock Seawolves</a>`;
    if (event.target.id === link) doc.body.innerHTML = `
      <div class="sports-view__crumbs"><div>Specials Basketball</div><div>Germany - BBL Specials</div><div class="sports-view__crumbs-item">Hamburg Towers - Rostock Seawolves</div></div>
      <div class="sports-head table"><div class="sports-head__date"><span>Sat 3 Oct</span></div></div>
      <div class="sports-table"><div class="table-f"><div class="sports-table__td sports-table__time"><span>15:30</span></div>
      <div class="sports-table__td sports-table__matchup" id="prematch_event-845000684"><div class="sports-table__home">(Hamburg Towers) Ogbe, Kenneth</div><div class="sports-table__away"></div></div>
      <div class="sports-table__td sports-table__odds"><div class="dropdown__btn">9.5</div><li id="prematch_event-845000684_event-845000684_odds_market-points_over_under_sign-O">1.47</li></div></div></div>${sidebar}`;
  });
  const summary = await walkSport(doc, { sportId: 2000002, sportSlug: 'specials_basketball', oddsWaitMs: 0, identityWaitMs: 0 });
  assert.equal(summary.capture_status, 'ODDS_MISSING');
  assert.equal(summary.groups_seen, 1);
  assert.equal(summary.competitions_validated, 1);
  assert.equal(summary.results[0].fixtures[0].fixture_label_raw, 'Hamburg Towers - Rostock Seawolves');
  const market = summary.results[0].fixtures[0].markets[0];
  assert.equal(market.market_event_id, '845000684');
  assert.equal(market.player_raw, '(Hamburg Towers) Ogbe, Kenneth');
  assert.equal(market.line, 9.5);
  assert.equal(market.selections[0].odds, 1.47);
});

test("walkSport marks a fully priced Snooker fixture complete and records Lagos kickoff UTC", async () => {
  const root = 'left_prematch_sport-19_snooker';
  const group = `${root}_sg-10932_international`;
  const link = `${group}_g-10200232_shenzhen_open_2026`;
  const clock = '<div class="toolbar__timezone">06:35 Africa/Lagos</div>';
  const dom = new JSDOM(`<!doctype html>${clock}<div id="${root}_label-toggle">Snooker</div>`);
  const doc = dom.window.document;
  const sidebar = `${clock}<div id="${root}_label-toggle">Snooker</div><div id="${group}_label-toggle">International</div>`;
  doc.addEventListener('click', (event) => {
    if (event.target.id === `${root}_label-toggle` && !doc.getElementById(`${group}_label-toggle`)) doc.body.innerHTML = sidebar;
    if (event.target.id === `${group}_label-toggle`) doc.body.innerHTML = sidebar + `<a id="${link}">Shenzhen Open 2026</a>`;
    if (event.target.id === link) doc.body.innerHTML = `${sidebar}<div class="sports-view__crumbs">Snooker>International>Shenzhen Open 2026</div>
      <div class="sports-view__bar pl15"><div class="txt-gray">Shenzhen Open 2026</div></div>
      <div class="sports-view__bar"><div class="sports-view__bar-markets">2 Way</div></div>
      <div class="sports-head table"><div class="sports-head__date"><span>Sat 3 Oct</span></div><div class="sports-head__odds-col2"><ul><li class="sports-head__odds-item">1</li><li class="sports-head__odds-item">2</li></ul></div></div>
      <div class="sports-table"><div class="table-f"><div class="sports-table__td sports-table__time">12:30</div>
      <div class="sports-table__td sports-table__matchup" id="prematch_event-844915312"><div class="sports-table__home">Trump, Judd</div><div class="sports-table__away">Yize, Wu</div></div>
      <div class="sports-table__td sports-table__odds-col2"><ul><li id="prematch_event-844915312_event-844915312_odds_market-2_way_sign-1">1.48</li><li id="prematch_event-844915312_event-844915312_odds_market-2_way_sign-2">2.50</li></ul></div></div></div>`;
  });
  const summary = await walkSport(doc, { sportId: 19, sportSlug: 'snooker',
    now: () => '2026-10-03T05:35:00.000Z', oddsWaitMs: 0, identityWaitMs: 0 });
  assert.equal(summary.capture_status, 'COMPLETE');
  assert.equal(summary.page_timezone, 'Africa/Lagos');
  assert.equal(summary.page_utc_offset, '+01:00');
  assert.equal(summary.fixtures_with_priced_market, 1);
  assert.equal(summary.results[0].fixtures[0].kickoff_utc, '2026-10-03T11:30:00.000Z');
});

test("walkSport waits for a stale competition heading to change before rejecting fresh rows", async () => {
  const dom = new JSDOM(`<!doctype html><div id="left_prematch_sport-2_basketball_label-toggle">Basketball</div>`);
  const doc = dom.window.document;
  const root = 'left_prematch_sport-2_basketball';
  const group = `${root}_sg-1_usa`;
  const link = `${group}_g-2_wnba`;
  const sidebar = `<div id="${root}_label-toggle">Basketball</div><div id="${group}_label-toggle">USA</div>`;
  doc.addEventListener('click', (event) => {
    if (event.target.id === `${root}_label-toggle` && !doc.getElementById(`${group}_label-toggle`)) doc.body.innerHTML = sidebar;
    if (event.target.id === `${group}_label-toggle`) doc.body.innerHTML = sidebar + `<a id="${link}">WNBA</a>`;
    if (event.target.id === link) {
      doc.body.innerHTML = `${sidebar}<div class="sports-view__crumbs">Basketball>USA>WNBA</div>
        <div class="sports-view__bar pl15"><div class="txt-gray">Extraliga</div></div>
        <div class="sports-table"><div class="table-f"><div class="sports-table__td sports-table__matchup" id="prematch_event-5"><div class="sports-table__home">A</div><div class="sports-table__away">B</div></div>
        <div class="sports-table__td sports-table__odds-col2"><li id="prematch_event-5_event-5_odds_market-2_way_sign-1">1.80</li><li id="prematch_event-5_event-5_odds_market-2_way_sign-2">2.00</li></div></div></div>`;
      setTimeout(() => { const heading = doc.querySelector('.sports-view__bar.pl15 > .txt-gray'); if (heading) heading.textContent = 'WNBA'; }, 25);
    }
  });
  const summary = await walkSport(doc, { sportId: 2, sportSlug: 'basketball', oddsWaitMs: 0, identityWaitMs: 250 });
  assert.equal(summary.competitions_validated, 1);
  assert.equal(summary.results[0].observed_competition_heading_raw, 'WNBA');
});

test("a priced one-selection Specials Combo market is complete", async () => {
  const root = 'left_prematch_sport-305_specials_combo';
  const group = `${root}_sg-1_international`;
  const link = `${group}_g-10_croatia_-_england`;
  const doc = new JSDOM(`<!doctype html><div id="${root}_label-toggle">Specials Combo</div>`).window.document;
  const sidebar = `<div id="${root}_label-toggle">Specials Combo</div><div id="${group}_label-toggle">International</div>`;
  doc.addEventListener('click', (event) => {
    if (event.target.id === `${root}_label-toggle` && !doc.getElementById(`${group}_label-toggle`)) doc.body.innerHTML = sidebar;
    if (event.target.id === `${group}_label-toggle`) doc.body.innerHTML = sidebar + `<a id="${link}">Croatia - England</a>`;
    if (event.target.id === link) doc.body.innerHTML = `${sidebar}<div class="sports-view__crumbs">Specials Combo>International>Croatia - England</div>
      <div class="sports-view__bar pl15"><div class="txt-gray">Croatia - England</div></div>
      <div class="sports-table"><div class="table-f"><div class="sports-table__td sports-table__matchup" id="prematch_event-1"><div class="sports-table__home">England Score Both Halves</div><div class="sports-table__away"></div></div>
      <div class="sports-table__td sports-table__odds"><li id="prematch_event-1_event-1_odds_market-to_happen_sign-Y">3.25</li></div></div></div>`;
  });
  const summary = await walkSport(doc, { sportId: 305, sportSlug: 'specials_combo', oddsWaitMs: 0, identityWaitMs: 0 });
  assert.equal(summary.capture_status, 'COMPLETE');
  assert.equal(summary.fixtures_with_priced_market, 1);
});


test("walkSport waits through options.sleep when given, so a background tab's throttled timers are never used", async () => {
  const dom = buildFakeIceHockeySite();
  const doc = dom.window.document;
  const toggle = doc.getElementById("left_prematch_sport-4_ice_hockey_label-toggle");
  toggle.remove();                                             // the sidebar renders a moment after load
  setTimeout(() => doc.body.appendChild(toggle), 5);
  const waits = [];
  await walkSport(doc, {
    sportId: 4, sportSlug: "ice_hockey", oddsWaitMs: 0, identityWaitMs: 0, now: () => "2026-10-11T12:00:00.000Z",
    sleep: (ms) => { waits.push(ms); return new Promise((r) => setTimeout(r, 1)); },
  });
  assert.ok(waits.length > 0);
  assert.ok(waits.every((ms) => ms === 25));
});

test("walkSport reports progress after every competition", async () => {
  const dom = buildFakeIceHockeySite();
  const seen = [];
  await walkSport(dom.window.document, { sportId: 4, sportSlug: "ice_hockey", oddsWaitMs: 0, identityWaitMs: 0,
    now: () => "2026-10-11T12:00:00.000Z", progress: (p) => seen.push(p) });
  assert.ok(seen.length >= 3);
  assert.equal(seen[0].group, "USA");
  assert.equal(seen[0].competition, "NHL");
  assert.equal(seen[0].groups, 2);
  assert.equal(seen[seen.length - 1].attempted, seen.length);
});

test("walkSport admits a competition table the site re-renders in place for the next competition, instead of timing out on it", async () => {
  // Observed 6 Dec 2026: soccer walks validated about one competition per
  // group and timed out on the rest. This simulates the SPA keeping the
  // same .sports-table node and swapping its rows for the next route.
  const dom = new JSDOM(`<!doctype html><div id="left_prematch_sport-1_soccer_label-toggle">Soccer</div>`);
  const doc = dom.window.document;
  const root = 'left_prematch_sport-1_soccer';
  const group = `${root}_sg-7_england`;
  const links = `<a id="${group}_g-1_premier_league">Premier League</a><a id="${group}_g-2_championship">Championship</a>`;
  const sidebar = `<div id="${root}_label-toggle">Soccer</div><div id="${group}_label-toggle">England</div>`;
  const page = (crumb, heading, eventId) => `${sidebar}${links}<div class="sports-view__crumbs">${crumb}</div>
    <div class="sports-view__bar pl15"><div class="txt-gray">${heading}</div></div>
    <div class="sports-table"><div class="table-f"><div class="sports-table__td sports-table__matchup" id="prematch_event-${eventId}"><div class="sports-table__home">A</div><div class="sports-table__away">B</div></div>
    <div class="sports-table__td sports-table__odds-col2"><li id="prematch_event-${eventId}_event-${eventId}_odds_market-1x2_sign-1">1.80</li><li id="prematch_event-${eventId}_event-${eventId}_odds_market-1x2_sign-X">3.40</li><li id="prematch_event-${eventId}_event-${eventId}_odds_market-1x2_sign-2">4.00</li></div></div></div>`;
  doc.addEventListener('click', (event) => {
    const id = event.target.id;
    if (id === `${root}_label-toggle` && !doc.getElementById(`${group}_label-toggle`)) doc.body.innerHTML = sidebar;
    if (id === `${group}_label-toggle`) doc.body.innerHTML = sidebar + links;
    if (id === `${group}_g-1_premier_league`) doc.body.innerHTML = page('Soccer>England>Premier League', 'Premier League', 11);
    if (id === `${group}_g-2_championship`) {
      // Same table node, new rows: only the row ids, breadcrumb and heading change.
      doc.querySelector('.sports-view__crumbs').textContent = 'Soccer>England>Championship';
      doc.querySelector('.sports-view__bar.pl15 > .txt-gray').textContent = 'Championship';
      const table = doc.querySelector('.sports-table');
      table.innerHTML = table.innerHTML.replace(/prematch_event-11/g, 'prematch_event-22').replace(/event-11/g, 'event-22');
    }
  });
  const summary = await walkSport(doc, { sportId: 1, sportSlug: 'soccer', oddsWaitMs: 0, identityWaitMs: 0 });
  assert.equal(summary.competitions_seen, 2);
  assert.equal(summary.competitions_validated, 2, JSON.stringify(summary.failures));
  assert.equal(summary.capture_status, 'COMPLETE');
  assert.deepEqual(summary.results.map((r) => r.fixtures[0].source_event_id || r.fixtures[0].fixture_id || r.fixtures.length), summary.results.map((r) => r.fixtures[0].source_event_id || r.fixtures[0].fixture_id || r.fixtures.length));
  const ids = summary.results.map((r) => JSON.stringify(r.fixtures).includes('22') ? 22 : 11);
  assert.deepEqual(ids, [11, 22]);
});

test("a competition that never shows rows records what the page held when the wait ran out", async () => {
  const dom = new JSDOM(`<!doctype html><div id="left_prematch_sport-1_soccer_label-toggle">Soccer</div>`);
  const doc = dom.window.document;
  const root = 'left_prematch_sport-1_soccer';
  const group = `${root}_sg-7_england`;
  const sidebar = `<div id="${root}_label-toggle">Soccer</div><div id="${group}_label-toggle">England</div>`;
  const link = `<a id="${group}_g-1_premier_league">Premier League</a>`;
  doc.addEventListener('click', (event) => {
    const id = event.target.id;
    if (id === `${root}_label-toggle` && !doc.getElementById(`${group}_label-toggle`)) doc.body.innerHTML = sidebar;
    if (id === `${group}_label-toggle`) doc.body.innerHTML = sidebar + link;
    if (id === `${group}_g-1_premier_league`) {
      doc.body.innerHTML = `${sidebar}${link}<div class="sports-view__crumbs">Soccer>England>Premier League</div><div class="sports-view__bar pl15"><div class="txt-gray">Premier League</div></div><div class="loading"></div>`;
    }
  });
  const summary = await walkSport(doc, { sportId: 1, sportSlug: 'soccer', oddsWaitMs: 0, identityWaitMs: 0, competitionWaitMs: 60 });
  const result = summary.results[0];
  assert.equal(result.failure_reason, 'COMPETITION_LOAD_TIMEOUT');
  assert.equal(result.route_changed, true);
  assert.equal(result.fixture_rows_in_document, 0);
  assert.equal(result.fixture_rows_in_stale_tables, 0);
});
