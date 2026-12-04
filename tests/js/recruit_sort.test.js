// node --test tests/js/
const test = require("node:test");
const assert = require("node:assert/strict");
const RS = require("../../static/js/recruit_sort.js");

const rows = [
  { name: "A", age: 27, fit: 70, market_value: 2e6, contract_until: "2027-06-30" },
  { name: "B", age: 22, fit: 81, market_value: null, contract_until: null },
  { name: "C", age: 31, fit: 65, market_value: 5e5, contract_until: "2026-12-31" },
  { name: "D", age: null, fit: 70, market_value: 9e6, contract_until: "2029-06-30" },
];
const names = (a) => a.map(r => r.name).join("");

test("sort_desc_numbers_nulls_last", () => {
  assert.equal(names(RS.sortRows(rows, (r) => r.market_value, "desc")), "DACB");
  assert.equal(names(RS.sortRows(rows, (r) => r.market_value, "asc")), "CADB");
});

test("sort_asc_age_nulls_last", () => {
  assert.equal(names(RS.sortRows(rows, (r) => r.age, "asc")), "BACD");
  assert.equal(names(RS.sortRows(rows, (r) => r.age, "desc")), "CABD");
});

test("sort_strings_and_stable_ties", () => {
  assert.equal(names(RS.sortRows(rows, (r) => r.contract_until, "asc")), "CADB");
  // fit 70 동점(A·D) — 원래 순서 유지
  assert.equal(names(RS.sortRows(rows, (r) => r.fit, "desc")), "BADC");
});

test("sort_does_not_mutate", () => {
  const copy = rows.slice();
  RS.sortRows(rows, (r) => r.age, "asc");
  assert.deepEqual(rows, copy);
});

test("next_state_toggle_and_default_dir", () => {
  // 처음 누른 열은 그 열의 기본 방향
  assert.deepEqual(RS.next({ key: "fit", dir: "desc" }, "age", "asc"), { key: "age", dir: "asc" });
  assert.deepEqual(RS.next({ key: "fit", dir: "desc" }, "mv", "desc"), { key: "mv", dir: "desc" });
  // 같은 열 다시 누르면 반대
  assert.deepEqual(RS.next({ key: "age", dir: "asc" }, "age", "asc"), { key: "age", dir: "desc" });
  assert.deepEqual(RS.next(null, "fit", "desc"), { key: "fit", dir: "desc" });
});

test("th_html_aria_sort_and_escape", () => {
  const on = RS.th("나이", "age", "t1", { key: "age", dir: "asc" }, "만 나이");
  assert.match(on, /aria-sort="ascending"/);
  assert.match(on, /data-rc-sort="age"/);
  assert.match(on, /data-rc-tbl="t1"/);
  assert.match(on, /▲/);
  assert.match(RS.th("나이", "age", "t1", null, "", "asc"), /data-rc-dir="asc"/);
  assert.match(RS.th("출전", "mins", "t1", null, ""), /data-rc-dir="desc"/);
  const off = RS.th("<b>x</b>", "x", "t1", { key: "age", dir: "asc" }, "");
  assert.match(off, /aria-sort="none"/);
  assert.doesNotMatch(off, /<b>x<\/b>/);
  assert.match(off, /<button type="button"/);
});
