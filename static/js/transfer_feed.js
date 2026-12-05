// 외부·사용자 문자열 이스케이프 (여러 파일에 같은 정의)
function ttEsc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
/* transfer_feed.js — 상단 '📰 이적시장' 탭: K1·K2 전체 이적 소식판 (2026-12-05).
 * /api/transfer-news-feed?league= → 최신순 목록. 필터: 리그(서버) · 분류·팀(화면). 행 렌더는 transfer_news.js 의 row 재사용.
 * 순수 렌더 html(d, state, now) 는 tests/js/transfer_feed.test.js. */
(function (root) {
    "use strict";
    const TN = () => (root && root.ttTransferNews) || (typeof ttTransferNews !== "undefined" ? ttTransferNews : null);
    const KINDS = ["official", "rumor", "renewal", "departure", "etc"];
    const MAIN = KINDS.slice(0, 4);   // '기타'(분류 안 된 이적 언급)는 기본 숨김
    const LEAGUES = [["all", "전체"], ["k1", "K리그1"], ["k2", "K리그2"]];

    function emblem(t) {
        return t && /^[\w.-]+$/.test(t.emblem || "")
            ? `<img class="tf-emb" src="/static/img/emblems/${t.emblem}" alt="" width="18" height="18" loading="lazy">` : "";
    }

    function badges(ids, byId) {
        return `<span class="tf-teams">${(ids || []).map(id => {
            const t = byId[id] || { short: id };
            return `<span class="tf-team">${emblem(t)}${ttEsc(t.short)}</span>`;
        }).join("")}</span>`;
    }

    function html(d, state, now) {
        state = state || {};
        now = now || Math.floor(Date.now() / 1000);
        const tn = TN();
        const league = state.league || (d && d.league) || "all";
        const leagueBar = `<div class="tf-bar" role="group" aria-label="리그">${LEAGUES.map(([k, lb]) =>
            `<button type="button" class="tf-chip" data-tf-league="${k}" aria-pressed="${k === league}">${lb}</button>`).join("")}</div>`;
        const head = `<div class="tf-head"><h2 class="tf-title">📰 이적시장 소식</h2>
            <span class="tf-sub">K리그1·2 구단 이적·재계약·결별 보도 모음${d && d.days ? ` · 최근 ${ttEsc(d.days)}일` : ""}</span></div>`;
        if (!d || !d.available || !tn) {
            return `${head}${leagueBar}<p class="tn-empty">아직 수집된 이적 소식이 없습니다.</p>`;
        }
        const byId = {};
        (d.teams || []).forEach(t => { byId[t.id] = t; });
        // 숫자는 화면에서 실시간 집계 — 분류 칩은 '지금 고른 팀' 기준, 팀 칩은 '지금 고른 분류' 기준
        //   분류 미선택 = 주요 소식(오피셜·루머·재계약·결별), '기타'는 기타 칩으로만
        const cls = d.clusters || [];
        const kindOf = c => (c.lead || {}).kind;
        const kindOk = (c, k) => k ? kindOf(c) === k : MAIN.includes(kindOf(c));
        const teamOk = (c, t) => !t || (c.teams || []).includes(t);
        const kc = {};
        cls.forEach(c => { if (teamOk(c, state.team)) kc[kindOf(c)] = (kc[kindOf(c)] || 0) + 1; });
        const main = MAIN.reduce((a, k) => a + (kc[k] || 0), 0);
        const tc = {};
        cls.forEach(c => { if (kindOk(c, state.kind)) (c.teams || []).forEach(id => { tc[id] = (tc[id] || 0) + 1; }); });
        const off = (n, on) => (!n && !on) ? " disabled" : "";     // 0건이어도 선택된 칩은 눌러서 해제 가능
        const kindLabel = state.kind ? tn.KIND[state.kind] : "주요 소식";
        const kindBar = `<div class="tf-bar" role="group" aria-label="분류">
            <button type="button" class="tf-chip" data-tf-kind="" aria-pressed="${!state.kind}" title="오피셜·루머·재계약·결별"${off(main, !state.kind)}>주요 소식 <b>${main}</b></button>
            ${KINDS.map(k => `<button type="button" class="tf-chip" data-tf-kind="${k}" aria-pressed="${state.kind === k}"${off(kc[k], state.kind === k)}>
                <span class="tn-kind tn-k-${k}">${tn.KIND[k]}</span> <b>${kc[k] || 0}</b></button>`).join("")}</div>`;
        const teamBar = `<div class="tf-bar tf-teambar" role="group" aria-label="팀 (${ttEsc(kindLabel)} 건수)">${(d.teams || []).map(t => {
            const n = tc[t.id] || 0, on = state.team === t.id;
            return `<button type="button" class="tf-chip tf-tchip${n ? "" : " tf-zero"}" data-tf-team="${ttEsc(t.id)}" aria-pressed="${on}"${off(n, on)}
                title="${ttEsc(t.short)} ${ttEsc(kindLabel)} ${n}건">${emblem(t)}${ttEsc(t.short)} <b>${n}</b></button>`;
        }).join("")}</div>`;
        const list = cls.filter(c => kindOk(c, state.kind) && teamOk(c, state.team));
        const hiddenEtc = !state.kind ? (kc.etc || 0) : 0;
        const body = list.length
            ? `<ul class="tn-list tf-list">${list.map(c => tn.row(c, now, badges(c.teams, byId))).join("")}</ul>`
            : `<p class="tn-empty">조건에 맞는 소식이 없습니다.</p>`;
        const upd = d.fetched_ts ? `<span class="tf-upd">수집 ${tn.ago(d.fetched_ts, now)}</span>` : "";
        const notes = (d.notes || []).map(n => `<li>${ttEsc(n)}</li>`).join("");
        return `${head}${leagueBar}${kindBar}${teamBar}
            <div class="tf-meta" aria-live="polite">${list.length}건 표시${hiddenEtc ? ` · 기타 ${hiddenEtc}건은 '기타'를 누르면 보입니다` : ""}${upd ? " · " + upd : ""}</div>
            ${body}<ul class="tn-notes">${notes}</ul>`;
    }

    // ── 마운트 (브라우저) ──
    const _st = { league: "all", kind: "", team: "", data: null, req: 0 };
    function render(box) { box.innerHTML = html(_st.data, _st); }
    function load(box) {
        const id = ++_st.req;
        box.setAttribute("aria-busy", "true");
        fetch(`/api/transfer-news-feed?league=${encodeURIComponent(_st.league)}&days=30`)
            .then(r => r.ok ? r.json() : null)
            .then(j => { if (id === _st.req) { _st.data = j; render(box); } })
            .catch(() => { if (id === _st.req) box.innerHTML = `<p class="tn-empty">이적 소식을 불러오지 못했습니다. 잠시 뒤 다시 시도하세요.</p>`; })
            .finally(() => { if (id === _st.req) box.removeAttribute("aria-busy"); });
    }
    function show() {
        const box = document.getElementById("tf-root");
        if (!box) return;
        if (!box.dataset.bound) {
            box.dataset.bound = "1";
            box.addEventListener("click", e => {
                const b = e.target.closest("button[data-tf-league], button[data-tf-kind], button[data-tf-team]");
                if (!b || b.disabled) return;
                const focusSel = b.hasAttribute("data-tf-league") ? `[data-tf-league="${b.dataset.tfLeague}"]`
                    : b.hasAttribute("data-tf-kind") ? `[data-tf-kind="${b.dataset.tfKind}"]` : `[data-tf-team="${CSS.escape(b.dataset.tfTeam)}"]`;
                if (b.hasAttribute("data-tf-league")) {
                    if (_st.league === b.dataset.tfLeague) return;
                    _st.league = b.dataset.tfLeague; _st.team = "";
                    load(box);
                    return;
                }
                if (b.hasAttribute("data-tf-kind")) _st.kind = b.dataset.tfKind;
                else _st.team = _st.team === b.dataset.tfTeam ? "" : b.dataset.tfTeam;   // 같은 팀 다시 누르면 해제
                render(box);
                const f = box.querySelector(focusSel);
                if (f) f.focus();
            });
        }
        if (!_st.data) {
            box.innerHTML = `<div class="tf-skel" aria-hidden="true"></div><div class="tf-skel"></div><div class="tf-skel"></div>`;
            load(box);
        }
    }

    const api = { html, show };
    if (root) root.ttTransferFeed = api;
    if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : null);
