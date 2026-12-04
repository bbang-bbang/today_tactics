// node --test "tests/js/*.test.js"
const test = require("node:test");
const assert = require("node:assert/strict");
const XI = require("../../static/js/xg_insight.js");

const league = { n_teams: 20, r_pts: 0.41, r_gd: 0.48, r_xgd: 0.62, r_xpts: 0.6 };
const pooled = { n_teams: 290, n_leagues: 15, r_pts: 0.35, r_gd: 0.42, r_xgd: 0.55, r_xpts: 0.54 };

test("xg_insight_bars_and_best", () => {
  const h = XI.validHtml(league, pooled, "<b>EPL</b>");
  assert.equal((h.match(/class="xi-row"/g) || []).length, 8);   // 리그 4 + 합산 4
  assert.match(h, /가장 잘 맞힌 지표.*xG 차/);
  assert.match(h, /0\.62/);
  assert.doesNotMatch(h, /<b>EPL<\/b>/);
});

test("xg_insight_pooled_only_when_league_small", () => {
  const h = XI.validHtml({ n_teams: 2, r_pts: null, r_gd: null, r_xgd: null, r_xpts: null }, pooled, "J1");
  assert.match(h, /표본 부족/);
  assert.equal((h.match(/class="xi-row"/g) || []).length, 4);
});

test("xg_insight_empty", () => {
  assert.equal(XI.validHtml(null, null, "x"), "");
  assert.equal(XI.validHtml({ n_teams: 0 }, { n_teams: 0 }, "x"), "");
});

test("xg_insight_negative_r_bar_width_zero", () => {
  const h = XI.validHtml({ ...league, r_pts: -0.2 }, null, "L");
  assert.match(h, /--w:0%/);
  assert.match(h, /-0\.20/);
});

test("xg_insight_ci_shown", () => {
  const p2 = { ...pooled, ci_xgd: [0.46, 0.63], ci_pts: [0.24, 0.45] };
  const h = XI.validHtml(league, p2, "L");
  assert.match(h, /95% 구간 0\.46~0\.63/);
  assert.match(h, /title="95% 신뢰구간 0\.24~0\.45"/);
});

// 2026-11-25 팀 xG 표 공용화 (해외 리그 탭 + K리그 시즌 리뷰)
const xd = {
  teams: [
    { team_id: 1, name: "<b>서울</b>", xg_games: 10, xg_for: 1.8, xg_against: 1.0, xg_diff: 0.8, g_minus_xg: 0.1, ga_minus_xga: -0.2, xpts: 20.1, pts_x: 22, pts_minus_xpts: 1.9, shots_pg: 14.2, box_share: null, possession: null },
    { team_id: 2, name: "울산", xg_games: 9, xg_for: 1.1, xg_against: 1.4, xg_diff: -0.3, g_minus_xg: -0.2, ga_minus_xga: 0.3, xpts: 11.0, pts_x: 9, pts_minus_xpts: -2.0, shots_pg: 11, box_share: null, possession: null },
    { team_id: 3, name: "표본부족", xg_games: 2, xg_for: null },
  ],
  games: 30, coverage: { games: 30, xg_games: 16, pct: 53.3 }, min_games: 3,
  highlights: { best_xg_diff: "서울", over: { name: "서울", value: 0.1 }, under: { name: "울산", value: -0.2 } }, notes: ["n<i>"],
};

test("xg_table_rows_and_hidden_columns", () => {
  const h = XI.tableHtml(xd);
  assert.equal((h.match(/<tr>/g) || []).length, 1 + 2);
  assert.doesNotMatch(h, /박스 안/);           // 전부 null 이면 열 숨김
  assert.doesNotMatch(h, /점유율/);
  assert.match(h, /⚠ xG 제공 <b>16\/30경기<\/b>/);
  assert.match(h, /3경기 미만 팀 1곳/);
  assert.doesNotMatch(h, /<b>서울<\/b><\/td>/);
});

test("xg_table_overseas_keeps_columns", () => {
  const h = XI.tableHtml({ ...xd, teams: xd.teams.map(t => ({ ...t, box_share: 60, possession: 50 })) });
  assert.match(h, /박스 안/);
  assert.match(h, /점유율/);
});

test("xg_table_empty", () => {
  assert.equal(XI.tableHtml({ teams: [{ xg_for: null }] }), "");
});

test("xg_team_line", () => {
  const h = XI.teamLine(xd, 2);
  assert.match(h, /xG 차 <b>-0\.30<\/b>/);
  assert.match(h, /2\/2위/);
  assert.match(h, /승점−xPts <b[^>]*>-2\.0<\/b>/);
  assert.equal(XI.teamLine(xd, 3), "");
});

// ── 인사이트 카드 · 4분면 산점도 (2026-12-05) ─────────────────────────
const T = (id, name, o) => ({ team_id: id, name, xg_for: 1.4, xg_against: 1.2, xg_diff: 0.2, g_minus_xg: 0, ga_minus_xga: 0,
  xpts: 20, pts_x: 20, pts_minus_xpts: 0, recent_xg_diff: 0.2, recent_n: 5, xg_games: 15, ...o });
const dd = { form_n: 5, teams: [
  T(1, "거품FC", { xpts: 18, pts_x: 27, pts_minus_xpts: 9, xg_for: 1.1, xg_against: 1.5 }),
  T(2, "<i>반등</i>", { xpts: 26, pts_x: 19, pts_minus_xpts: -7, xg_for: 1.8, xg_against: 0.9 }),
  T(3, "결정력", { g_minus_xg: 0.35, xg_for: 1.5, xg_against: 1.4 }),
  T(4, "골문", { ga_minus_xga: -0.3, xg_for: 1.2, xg_against: 1.0 }),
  T(5, "상승", { xg_diff: -0.1, recent_xg_diff: 0.6, xg_for: 1.3, xg_against: 1.4 }),
  T(6, "하락", { xg_diff: 0.3, recent_xg_diff: -0.4, xg_for: 1.6, xg_against: 1.3 }),
  T(7, "소표본", { pts_minus_xpts: 2.5, recent_xg_diff: 2.0, recent_n: 3 }),
  { team_id: 8, name: "xG없음", xg_for: null },
] };

test("insights_bubble_and_rebound", () => {
  const ins = XI.insights(dd);
  assert.deepEqual(ins.bubble.map(x => x.name), ["거품FC"]);           // +3 이상만 (소표본 +2.5 제외)
  assert.deepEqual(ins.rebound.map(x => x.name), ["<i>반등</i>"]);
  assert.equal(ins.bubble[0].xpts_rank, 7);                            // xPts 18 = 7팀 중 꼴찌
  assert.equal(ins.bubble[0].pts_rank, 1);                             // 실제 승점 27 = 1위
});

test("insights_finishing_keeper_form", () => {
  const ins = XI.insights(dd);
  assert.equal(ins.finish_over.name, "결정력");
  assert.equal(ins.keeper_best.name, "골문");
  assert.deepEqual(ins.form_up.map(x => x.name), ["상승"]);            // recent_n < 5 인 '소표본' 제외
  assert.deepEqual(ins.form_down.map(x => x.name), ["하락"]);
  assert.equal(ins.form_up[0].delta, 0.7);
});

test("insights_html_escapes_and_cards", () => {
  const h = XI.insightsHtml(dd);
  assert.match(h, /거품 경고/);
  assert.match(h, /반등 후보/);
  assert.match(h, /&lt;i&gt;반등/);
  assert.doesNotMatch(h, /<i>반등/);
  assert.match(h, /xPts 7위 → 실제 1위/);
});

test("insights_empty", () => {
  assert.equal(XI.insightsHtml({ teams: [] }), "");
  assert.equal(XI.insightsHtml(null), "");
  const calm = { form_n: 5, teams: [T(1, "A", {}), T(2, "B", {}), T(3, "C", {})] };
  assert.match(XI.insightsHtml(calm), /해당 팀 없음/);
});

test("quadrant_svg_points_and_axes", () => {
  const s = XI.quadrantSvg(dd);
  assert.equal((s.match(/class="xq-dot"/g) || []).length, 7);         // xG 없는 팀 제외
  assert.match(s, /강팀/); assert.match(s, /약팀/); assert.match(s, /공격형/); assert.match(s, /수비형/);
  assert.match(s, /role="img"/);
  assert.doesNotMatch(s, /<i>반등/);
  // y 축 뒤집힘: xGA 낮은 팀(반등 0.9)이 위(작은 cy)
  const cy = (name) => Number(new RegExp(`data-team="${name}"[^>]*cy="([0-9.]+)"`).exec(s)[1]);
  assert.ok(cy("&lt;i&gt;반등&lt;/i&gt;") < cy("거품FC"));
});

test("quadrant_svg_label_collision", () => {
  const same = { teams: [T(1, "가", {}), T(2, "나", {}), T(3, "다", { xg_for: 2, xg_against: 0.8 })] };
  const s = XI.quadrantSvg(same);
  // 같은 자리 두 팀 → 오른쪽·왼쪽으로 나눠 둘 다 표시 (라벨끼리 겹치지 않음)
  assert.equal((s.match(/class="xq-lab"/g) || []).length, 3);
  assert.match(s, /text-anchor="start">[가나]</);
  assert.match(s, /text-anchor="end">[가나]</);
  assert.equal(XI.quadrantSvg({ teams: [T(1, "A", {})] }), "");       // 3팀 미만 → 그리지 않음
});

test("quadrant_label_short_names_distinguishable", () => {
  const t = { teams: [T(1, "Manchester City", { xg_for: 1.9, xg_against: 1.0 }), T(2, "Manchester United", { xg_for: 1.0, xg_against: 2.0 }),
                      T(3, "A", { xg_for: 1.4, xg_against: 1.5 })] };
  const s = XI.quadrantSvg(t);
  assert.match(s, />Man City</);
  assert.match(s, />Man United</);
});

test("quadrant_label_avoids_other_dots", () => {
  // 라벨 자리(점 오른쪽)에 다른 팀 점이 있으면 반대편으로 옮기거나 생략 — 남의 점을 덮지 않음
  const t = { teams: [T(1, "Chelsea", { xg_for: 1.30, xg_against: 1.50, xg_diff: 0.9 }), T(2, "B", { xg_for: 1.36, xg_against: 1.50, xg_diff: 0 }),
                      T(3, "C", { xg_for: 2.0, xg_against: 1.0 }), T(4, "D", { xg_for: 0.8, xg_against: 2.0 })] };
  const s = XI.quadrantSvg(t);
  const dot = /data-team="B" cx="([0-9.]+)" cy="([0-9.]+)"/.exec(s);
  const lab = /<text class="xq-lab" x="([0-9.]+)" y="([0-9.]+)" text-anchor="(start|end)">Chelsea</.exec(s);
  if (lab) {
    const x = Number(lab[1]), w = 7 * 7 + 4, x0 = lab[3] === "start" ? x : x - w, x1 = x0 + w;
    assert.ok(!(Number(dot[1]) + 6 > x0 && Number(dot[1]) - 6 < x1), "Chelsea 라벨이 B 점을 덮음");
  }
});
