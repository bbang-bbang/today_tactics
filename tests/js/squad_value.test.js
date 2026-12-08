// node --test tests/js/
const test = require("node:test");
const assert = require("node:assert/strict");
const SV = require("../../static/js/squad_value.js");

const d = {
  teams: [
    { rank: 1, name: "서울", pts: 67, value: 27230000, n_valued: 37, n_linked: 42, value_rank: 1, diff: 0, reliable: true, vs_avg: 1.8, value_per_player: 736000, exp_rank: 1, over_pts: 0.5 },
    { rank: 4, name: "<b>인천</b>", pts: 49, value: 8050000, n_valued: 31, n_linked: 34, value_rank: 11, diff: 7, reliable: true, vs_avg: 0.5, value_per_player: 260000, exp_rank: 10, over_pts: 12.5 },
    { rank: 12, name: "광주", pts: 22, value: 8880000, n_valued: 29, n_linked: 33, value_rank: 7, diff: -5, reliable: true, vs_avg: 0.6, value_per_player: 306000, exp_rank: 7, over_pts: -14 },
  ],
  highlights: { over: { name: "인천", over_pts: 12.5, rank: 4, exp_rank: 10 }, under: { name: "광주", over_pts: -14, rank: 12, exp_rank: 7 } },
  coverage: { players: 687, linked: 422, valued: 390 }, notes: ["n<script>"],
};

test("squad_value_rows_and_signs", () => {
  const h = SV.html(d);
  assert.equal((h.match(/<tr[ >]/g) || []).length, 1 + 3);
  assert.match(h, /€27\.2M/);
  assert.match(h, /sv-pos"><b>\+12\.5점</);
  assert.match(h, /sv-neg"><b>-14점</);
  assert.match(h, /몸값이면 보통 10위 → 실제 4위/);
});

test("squad_value_unreliable_and_peers", () => {
  const dd = { ...d, league: "k1", highlights: { over: null, under: null },
    teams: [{ ...d.teams[0], reliable: false, team_id: 1 }],
    peers: [{ league: "epl", label: "EPL", avg_value: 500000000, n_teams: 20, n_all: 20 },
            { league: "k1", label: "<i>K1</i>", avg_value: 15000000, n_teams: 12, n_all: 12 }] };
  const h = SV.html(dd);
  assert.match(h, /추정 불가/);
  assert.match(h, /비교하지 않습니다/);
  assert.match(h, /sv-me/);
  assert.doesNotMatch(h, /<i>K1/);
  assert.match(SV.teamHtml(dd, 1), /추정 불가/);
});

test("squad_value_escapes", () => {
  const h = SV.html(d);
  assert.doesNotMatch(h, /<b>인천<\/b><\/td>/);
  assert.doesNotMatch(h, /<script>/);
});

test("squad_value_empty", () => {
  assert.match(SV.html({ teams: [{ rank: 1, name: "A", value: null }] }), /계산할 수 없습니다/);
});

// 2026-11-25 K리그 팀 시즌 리뷰용 — 리그 표에서 한 팀 카드
test("squad_value_team_card", () => {
  const dd = { ...d, teams: d.teams.map((t, i) => ({ ...t, team_id: 100 + i })) };
  const h = SV.teamHtml(dd, 101);
  assert.match(h, /€8\.1M/);
  assert.match(h, /가치 11\/3위|가치 11위/);
  assert.match(h, /\+12\.5점/);
  assert.doesNotMatch(h, /<b>인천<\/b><\/span>/);
});

test("squad_value_team_card_missing", () => {
  assert.equal(SV.teamHtml(d, 999), "");
  assert.equal(SV.teamHtml(null, 1), "");
});
