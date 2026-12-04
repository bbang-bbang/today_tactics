// 외부·사용자 문자열 이스케이프 (여러 파일에 같은 정의)
function ttEsc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
/* recruit_sort.js — 영입 추천 후보 표 열 정렬 (2026-12-04). 순수 로직(tests/js/recruit_sort.test.js).
 * 빈 값(null·undefined·NaN·"")은 방향과 무관하게 항상 맨 뒤 · 동점은 원래(적합도) 순서 유지. */
(function (root) {
    "use strict";
    const empty = (v) => v == null || v === "" || (typeof v === "number" && isNaN(v));

    function sortRows(rows, get, dir) {
        const s = dir === "asc" ? 1 : -1;
        return (rows || []).map((r, i) => ({ r, i, v: get(r) })).sort((a, b) => {
            const ea = empty(a.v), eb = empty(b.v);
            if (ea || eb) return ea === eb ? a.i - b.i : (ea ? 1 : -1);
            const c = typeof a.v === "string" || typeof b.v === "string"
                ? String(a.v).localeCompare(String(b.v)) : a.v - b.v;
            return c ? c * s : a.i - b.i;
        }).map(x => x.r);
    }

    // 정렬 상태 전환: 다른 열 → 그 열 기본 방향, 같은 열 → 반대 방향
    function next(cur, key, defDir) {
        if (cur && cur.key === key) return { key, dir: cur.dir === "asc" ? "desc" : "asc" };
        return { key, dir: defDir || "desc" };
    }

    // 정렬 가능한 열 제목 — 키보드로 누를 수 있게 버튼, 상태는 aria-sort
    // defDir: 처음 눌렀을 때 방향(나이·계약은 asc, 나머지 desc)
    function th(label, key, tbl, cur, title, defDir) {
        const on = cur && cur.key === key;
        const aria = on ? (cur.dir === "asc" ? "ascending" : "descending") : "none";
        const arrow = on ? (cur.dir === "asc" ? "▲" : "▼") : "↕";
        return `<th scope="col" aria-sort="${aria}"${title ? ` title="${ttEsc(title)}"` : ""}>`
            + `<button type="button" class="rc-sort${on ? " is-on" : ""}" data-rc-sort="${ttEsc(key)}" data-rc-tbl="${ttEsc(tbl)}" data-rc-dir="${defDir === "asc" ? "asc" : "desc"}">`
            + `${ttEsc(label)}<span class="rc-sort-ar" aria-hidden="true">${arrow}</span></button></th>`;
    }

    const api = { sortRows, next, th };
    if (root) root.ttRecruitSort = api;
    if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : null);
