// node --test tests/js/
const test = require("node:test");
const assert = require("node:assert/strict");
const H = require("../../static/js/home.js");

test("myProbs_home_and_away_perspective_sum_100", () => {
  const p = { home: 54, draw: 30, away: 15 };      // 합 99 — 보정으로 100
  const h = H.myProbs(p, true), a = H.myProbs(p, false);
  assert.equal(h.win + h.draw + h.loss, 100);
  assert.equal(a.win + a.draw + a.loss, 100);
  assert.ok(h.win > h.loss);                       // 홈팀 입장에서는 승 확률이 더 큼
  assert.ok(a.loss > a.win);                       // 원정팀 입장에서는 반대
});

test("myProbs_invalid_returns_null", () => {
  assert.equal(H.myProbs(null, true), null);
  assert.equal(H.myProbs({ home: 1, draw: null, away: 2 }, true), null);
  assert.equal(H.myProbs({ home: 0, draw: 0, away: 0 }, true), null);
  assert.equal(H.myProbs({ home: "x", draw: 1, away: 1 }, true), null);
});

test("relTime_buckets", () => {
  const now = 1_000_000;
  assert.equal(H.relTime(now - 30, now), "1분 전");
  assert.equal(H.relTime(now - 3 * 3600, now), "3시간 전");
  assert.equal(H.relTime(now - 5 * 86400, now), "5일 전");
  assert.equal(H.relTime(now - 70 * 86400, now), "2개월 전");
  assert.equal(H.relTime(0, now), "");
});

test("fmtKickoff_korean_weekday", () => {
  assert.equal(H.fmtKickoff("2027.03.01", "14:00"), "3월 1일(월) 14:00");
  assert.equal(H.fmtKickoff("2027-03-06", ""), "3월 6일(토)");
  assert.equal(H.fmtKickoff("", "14:00"), "");
});

test("safeUrl_only_http_https", () => {
  assert.equal(H.safeUrl("https://news.google.com/x"), "https://news.google.com/x");
  assert.equal(H.safeUrl("javascript:alert(1)"), "");
  assert.equal(H.safeUrl("data:text/html,<script>"), "");
  assert.equal(H.safeUrl(null), "");
});

test("kindLabel_fallback", () => {
  assert.equal(H.kindLabel("official"), "오피셜");
  assert.equal(H.kindLabel("unknown"), "기타");
});

test("seasonDiff_promotion_relegation_and_counts", () => {
  const cur = [{ id: "a", league: "K1" }, { id: "b", league: "K1" }, { id: "c", league: "K2" }, { id: "d", league: "K2" }, { id: "e", league: "K3" }];
  const nxt = [{ id: "a", league: "K2" }, { id: "b", league: "K1" }, { id: "c", league: "K1" }, { id: "d", league: "K2" }, { id: "e", league: "K3" }];
  const d = H.seasonDiff(cur, nxt);
  assert.deepEqual(d.up.map((t) => t.id), ["c"]);
  assert.deepEqual(d.down.map((t) => t.id), ["a"]);
  assert.equal(d.k1, 2); assert.equal(d.k2, 2);
});

test("seasonDiff_no_change_or_bad_input_returns_null", () => {
  const t = [{ id: "a", league: "K1" }];
  assert.equal(H.seasonDiff(t, t), null);
  assert.equal(H.seasonDiff(null, t), null);
  assert.equal(H.seasonDiff(t, undefined), null);
});
