// node --test "tests/js/*.test.js"
const test = require("node:test");
const assert = require("node:assert/strict");
global.ttTransferNews = require("../../static/js/transfer_news.js");
const TF = require("../../static/js/transfer_feed.js");

const NOW = 1796000000;
const c = (kind, teams, extra = {}) => ({ lead: { title: `${kind} 기사`, source: "스포츠A", url: "https://news.example/" + kind,
  published_ts: NOW - 3600, kind, player_id: null, player_name: null, ...extra }, more: [], n_sources: 1, teams });
const teams = [
  { id: "gangwon", short: "강원", league: "K1", emblem: "emblem_K21.png", n: 2 },
  { id: "jeju", short: "제주", league: "K1", emblem: "emblem_K04.png", n: 1 },
  { id: "suwon", short: "수원", league: "K2", emblem: "emblem_K02.png", n: 0 },
];
const base = { available: true, days: 30, league: "all", teams, notes: ["n1"],
  counts: { official: 0, rumor: 0, renewal: 0, departure: 1, etc: 1 },
  clusters: [c("departure", ["gangwon"], { player_name: "이기혁" }), c("etc", ["gangwon", "jeju"])] };

test("feed_rows_have_team_badges_and_kind", () => {
  const h = TF.html(base, {}, NOW);
  assert.match(h, /tn-k-departure">결별</);
  assert.match(h, /tf-team[^>]*>[\s\S]*?강원/);
  assert.match(h, /src="\/static\/img\/emblems\/emblem_K21.png"/);
  // 두 팀 관련 기사 = 엠블럼 2개 ('기타'는 기본 숨김이라 기타 보기로)
  const two = TF.html(base, { kind: "etc" }, NOW).split('<li class="tn-row').find(s => s.includes("etc 기사"));
  assert.equal((two.match(/class="tf-emb"/g) || []).length, 2);
});

test("feed_filters_kind_team_and_counts", () => {
  let h = TF.html(base, { kind: "departure" }, NOW);
  assert.match(h, /departure 기사/);
  assert.doesNotMatch(h, /etc 기사/);
  assert.match(h, /data-tf-kind="departure"[^>]*aria-pressed="true"/);
  h = TF.html(base, { team: "jeju" }, NOW);
  assert.match(h, /etc 기사/);
  assert.doesNotMatch(h, /departure 기사/);
  assert.match(h, /data-tf-team="jeju"[^>]*aria-pressed="true"/);
  // 소식 0건 팀 칩은 비활성
  assert.match(h, /data-tf-team="suwon"[^>]*disabled/);
  assert.match(TF.html(base, {}, NOW), /결별<\/span> <b>1<\/b>/);
  assert.match(TF.html(base, {}, NOW), /data-tf-kind="official"[^>]*disabled/);   // 0건 분류는 비활성
});

test("feed_escape_and_empty_states", () => {
  const bad = { ...base, teams: [{ id: "x\"><img>", short: "<b>z</b>", league: "K1", emblem: "a\" onerror=\"1", n: 1 }],
    clusters: [c("rumor", ["x\"><img>"], { title: "<script>1</script>" })] };
  const h = TF.html(bad, {}, NOW);
  assert.doesNotMatch(h, /<script>1/);
  assert.doesNotMatch(h, /<img>/);
  assert.doesNotMatch(h, /<b>z<\/b>/);
  assert.doesNotMatch(h, /onerror="1"/);
  assert.match(TF.html({ available: false }, {}, NOW), /아직 수집된 이적 소식이 없습니다/);
  assert.match(TF.html(base, { kind: "official" }, NOW), /조건에 맞는 소식이 없습니다/);
});

test("feed_hides_etc_by_default", () => {
  const d = { ...base, counts: { departure: 1, etc: 2 }, clusters: [c("departure", ["gangwon"]), c("etc", ["jeju"]), c("etc", ["gangwon", "jeju"])] };
  let h = TF.html(d, {}, NOW);
  assert.doesNotMatch(h, /etc 기사/);                       // 기본 = 주요 소식만
  assert.match(h, /주요 소식 <b>1<\/b>/);
  assert.match(h, /data-tf-kind="etc"[^>]*>[\s\S]*?기타<\/span> <b>2<\/b>/);
  assert.match(h, /1건 표시 · 기타 2건은 '기타'를 누르면 보입니다/);
  // 팀 칩 숫자 = 주요 소식 수(강원 1, 제주 0) — 기타만 있는 팀도 칩은 누를 수 있음
  assert.match(h, /data-tf-team="gangwon"[^>]*>[\s\S]*?강원 <b>1<\/b>/);
  assert.match(h, /data-tf-team="jeju"[^>]*aria-pressed="false"\s+title/);
  // 기타 칩 → 기타만
  h = TF.html(d, { kind: "etc" }, NOW);
  assert.match(h, /etc 기사/);
  assert.doesNotMatch(h, /departure 기사/);
  // 팀 선택 → 그 팀 기타까지 전부
  h = TF.html(d, { team: "jeju" }, NOW);
  assert.equal((h.match(/etc 기사/g) || []).length, 2);
});
