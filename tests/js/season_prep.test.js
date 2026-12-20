// node --test tests/js/
const test = require("node:test");
const assert = require("node:assert/strict");
const SP = require("../../static/js/season_prep.js");

const review = { splits: { home: { ppg: 1.9 }, away: { ppg: 1.1 }, first: { ppg: 1.8 }, second: { ppg: 1.2 } } };
const sv = { teams: [{ team_id: 7, reliable: true, rank: 3, exp_rank: 2, over_pts: -4.3 }] };
const xg = { teams: [{ team_id: 7, pts_minus_xpts: -5.5, xg_games: 21, games: 38 }] };
const need = (g, p, weak) => ({ label: g, priority: p, is_weak: weak, reason: g + " 이유<script>" });
const recruit = { needs: [need("윙어", 1, true), need("센터백", 2, true), need("풀백", 3, false), need("스트라이커", 4, false)] };

test("prep_diagnosis_lines", () => {
  const h = SP.html({ review, sv, xg, recruit, teamId: 7 });
  assert.match(h, /몸값이면 보통 2위 → 실제 3위/);
  assert.match(h, /-4\.3점/);
  assert.match(h, /xG 기대보다 <b>-5\.5점/);
  assert.match(h, /21\/38경기/);
  assert.match(h, /후반기 하락/);
  assert.match(h, /원정 약세/);
});

test("prep_needs_only_weak_max3_and_escaped", () => {
  const h = SP.html({ review, sv, xg, recruit, teamId: 7 });
  assert.match(h, /윙어/);
  assert.match(h, /센터백/);
  assert.doesNotMatch(h, /풀백 이유/);
  assert.doesNotMatch(h, /<script>/);
  assert.match(h, /data-sr-recruit/);
});

test("prep_missing_sources", () => {
  const h = SP.html({ review, sv: null, xg: null, recruit: null, teamId: 7 });
  assert.match(h, /추정 불가/);
  assert.match(h, /보강 우선순위를 불러오지 못했습니다/);
});

test("prep_no_weak_position", () => {
  const h = SP.html({ review, sv, xg, recruit: { needs: [need("풀백", 1, false)] }, teamId: 7 });
  assert.match(h, /뚜렷하게 약한 포지션이 없습니다/);
});

test("prep_need_buttons_carry_position_group", () => {
  const h = SP.html({ review, sv, xg, recruit: { needs: [{ ...need("윙어", 1, true), group: 'w"ing' }] }, teamId: 7 });
  assert.match(h, /<button[^>]*data-sr-recruit[^>]*data-sr-group="w&quot;ing"/);
  assert.doesNotMatch(h, /data-sr-group="w"ing"/);
});
