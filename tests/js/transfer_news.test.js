// node --test "tests/js/*.test.js"
const test = require("node:test");
const assert = require("node:assert/strict");
const TN = require("../../static/js/transfer_news.js");

const NOW = 1796000000;
const c = (kind, extra = {}) => ({ lead: { title: `${kind} 기사`, source: "스포츠A", url: "https://news.example/a", published_ts: NOW - 86400 * 2, kind, player_id: null, player_name: null, ...extra }, more: [], n_sources: 1 });
const base = { available: true, days: 30, counts: { official: 1, rumor: 1, renewal: 0, etc: 1 },
               clusters: [c("official", { player_name: "김철수" }), c("rumor"), c("etc")], notes: ["n1"] };

test("transfer_news_summary_counts_and_open", () => {
  const h = TN.html(base, NOW);
  assert.match(h, /<details class="tn-card" open>/);
  assert.match(h, /오피셜 <b>1<\/b> · 루머 <b>1<\/b>/);
  assert.doesNotMatch(h, /재계약 <b>/);
  assert.match(h, /이적 언급 기사 1건 더 보기/);
  assert.match(h, /class="tn-player">김철수</);
  assert.match(h, /2일 전/);
});

test("transfer_news_link_safety_and_escape", () => {
  const bad = { ...base, clusters: [c("official", { title: "<img src=x onerror=1>", url: "javascript:alert(1)" }), c("rumor", { source: "<b>S</b>" })] };
  const h = TN.html(bad, NOW);
  assert.doesNotMatch(h, /<img/);
  assert.doesNotMatch(h, /javascript:/);
  assert.doesNotMatch(h, /<b>S<\/b>/);
  assert.match(h, /rel="noopener noreferrer nofollow"/);
});

test("transfer_news_multi_source_badge", () => {
  const h = TN.html({ ...base, clusters: [{ ...c("renewal"), more: [{}, {}], n_sources: 3 }] }, NOW);
  assert.match(h, /3개 언론 보도/);
});

test("transfer_news_unavailable_and_empty", () => {
  assert.match(TN.html({ available: false }, NOW), /수집 전/);
  const h = TN.html({ ...base, counts: {}, clusters: [c("etc")] }, NOW);
  assert.match(h, /이적 언급 기사 1건/);
  assert.match(h, /오피셜·루머·재계약·결별 소식이 없습니다/);
  assert.doesNotMatch(h, /<details class="tn-card" open>/);
});

test("transfer_news_departure_kind", () => {
  const h = TN.html({ ...base, counts: { departure: 1 }, clusters: [c("departure", { player_name: "이기혁" })] }, NOW);
  assert.match(h, /class="tn-kind tn-k-departure">결별</);
  assert.match(h, /결별 <b>1<\/b>/);
  assert.match(h, /<details class="tn-card" open>/);   // 결별도 주요 소식 — 기타로 접히지 않음
  assert.doesNotMatch(h, /이적 언급 기사/);
});

test("transfer_news_ago", () => {
  assert.equal(TN.ago(NOW - 100, NOW), "오늘");
  assert.equal(TN.ago(NOW - 86400, NOW), "어제");
  assert.equal(TN.ago(null, NOW), "");
});
