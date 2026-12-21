// node --test "tests/js/*.test.js"
const test = require("node:test");
const assert = require("node:assert/strict");
const TD = require("../../static/js/team_diagnosis.js");

// 10팀: id 1이 내용 최고, 10이 최저
const rows = Array.from({ length: 10 }, (_, i) => ({
  team_id: i + 1, name: "T" + (i + 1), xg_games: 12, games: 12,
  xg_for: 2.0 - i * 0.1, xg_against: 0.8 + i * 0.1, xg_diff: 1.2 - i * 0.2,
  g_minus_xg: 0, ga_minus_xga: 0, pts_x: 20, xpts: 20, pts_minus_xpts: 0,
  recent_xg_diff: 1.2 - i * 0.2, recent_n: 5, possession: 60 - i, box_share: 70 - i, shots_pg: 15 - i * 0.5,
}));
const with_ = (id, patch) => rows.map(r => (r.team_id === id ? { ...r, ...patch } : r));
const item = (d, key) => d.items.find(x => x.key === key);

test("top team: strong content, neutral finishing", () => {
  const d = TD.diagnose(rows, 1);
  assert.match(d.headline, /상위권/);
  assert.match(d.headline, /승점은 내용과 비슷/);
  assert.match(item(d, "attack").verdict, /기회를 많이 만든다/);
  assert.match(item(d, "defense").verdict, /기회를 적게 내준다/);
  assert.match(item(d, "attack").evidence, /1\/10위/);
});

test("points above content are flagged without predicting", () => {
  const d = TD.diagnose(with_(1, { pts_x: 27, xpts: 21.8, pts_minus_xpts: 5.2 }), 1);
  assert.match(d.headline, /내용보다 5\.2점 많/);
  assert.equal(item(d, "result").tone, "warn");
  assert.doesNotMatch(JSON.stringify(d), /떨어질|오를 것|할 것이다/);
});

test("points below content", () => {
  const d = TD.diagnose(with_(3, { pts_x: 12, xpts: 18, pts_minus_xpts: -6 }), 3);
  assert.match(d.headline, /내용보다 6점 적/);
});

test("finishing, keeping and recent form thresholds", () => {
  const d = TD.diagnose(with_(10, { g_minus_xg: 0.4, ga_minus_xga: -0.4, recent_xg_diff: 0 }), 10);
  assert.match(item(d, "attack").verdict, /기회를 적게 만든다.*결정/);
  assert.match(item(d, "defense").verdict, /기회를 많이 내준다.*덜 먹/);
  assert.match(item(d, "form").verdict, /좋아지/);
  assert.match(item(TD.diagnose(with_(1, { recent_xg_diff: 0.2 }), 1), "form").verdict, /떨어졌/);
  assert.match(item(TD.diagnose(rows, 1), "form").verdict, /비슷/);
});

test("missing data gives null or omits the item", () => {
  assert.equal(TD.diagnose(rows, 99), null);
  assert.equal(TD.diagnose(with_(1, { xg_for: null }), 1), null);
  assert.equal(TD.diagnose(rows.slice(0, 3), 1), null, "비교할 팀이 너무 적음");
  assert.equal(TD.diagnose(with_(1, { xg_games: 3 }), 1), null, "표본 부족");
  const d = TD.diagnose(with_(1, { possession: null, box_share: null, recent_n: 2 }), 1);
  assert.equal(item(d, "style"), undefined);
  assert.equal(item(d, "form"), undefined);
});

test("html escapes and states the sample", () => {
  const h = TD.html(TD.diagnose(with_(1, { name: "<i>x</i>" }), 1));
  assert.doesNotMatch(h, /<i>x/);
  assert.match(h, /12경기/);
  assert.match(h, /팀 진단/);
  assert.equal(TD.html(null), "");
});
