// 외부·사용자 문자열 이스케이프 (여러 파일에 같은 정의)
function ttEsc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
/* transfer_news.js — 팀 탭 '영입 추천' 위 '📰 이적 소식' 카드 (2026-12-05). 순수 렌더(tests/js/transfer_news.test.js).
 * /api/transfer-news 응답 → 접힌 카드. 분류는 글자 칩(색만으로 구분하지 않음), 링크는 새 탭 + noopener.
 * '기타'(이적 언급 기사)는 따로 한 번 더 접음 — 오피셜·루머·재계약·결별이 먼저 보이게. */
(function (root) {
    "use strict";
    const KIND = { official: "오피셜", rumor: "루머", renewal: "재계약", departure: "결별", etc: "기타" };
    const ORDER = ["official", "rumor", "renewal", "departure"];

    function ago(ts, now) {
        if (!ts) return "";
        const d = Math.floor((now - ts) / 86400);
        if (d <= 0) return "오늘";
        if (d === 1) return "어제";
        if (d < 7) return `${d}일 전`;
        const t = new Date(ts * 1000);
        return `${t.getMonth() + 1}/${t.getDate()}`;
    }

    function safeUrl(u) { return /^https?:\/\/[^\s"'<>]+$/.test(u || "") ? u : null; }

    // extra = 칩 뒤에 붙일 HTML(이적시장 탭의 팀 배지 — 호출 측이 이스케이프)
    function row(c, now, extra) {
        const it = c.lead || {};
        const url = safeUrl(it.url);
        const kind = KIND[it.kind] ? it.kind : "etc";
        const more = (c.more || []).length;
        const title = url
            ? `<a class="tn-link" href="${ttEsc(url)}" target="_blank" rel="noopener noreferrer nofollow">${ttEsc(it.title)}<span class="tn-ext" aria-hidden="true">↗</span><span class="tn-sr">(새 창)</span></a>`
            : `<span>${ttEsc(it.title)}</span>`;
        const who = it.player_name ? `<span class="tn-player">${ttEsc(it.player_name)}</span>` : "";
        const src = c.n_sources > 1
            ? `<span class="tn-multi" title="7일 안 같은 소식을 보도한 언론사 수">${c.n_sources}개 언론 보도</span>`
            : (more ? `<span class="tn-multi">기사 ${more + 1}건</span>` : "");
        return `<li class="tn-row">
            <span class="tn-kind tn-k-${kind}">${KIND[kind]}</span>
            <div class="tn-main">${extra || ""}${who}${title}
                <div class="tn-meta">${ttEsc(it.source || "")}${it.source ? " · " : ""}${ago(it.published_ts, now)}${src ? " · " : ""}${src}</div>
            </div></li>`;
    }

    function html(d, now) {
        now = now || Math.floor(Date.now() / 1000);
        if (!d || !d.available) {
            return `<details class="tn-card"><summary class="tn-sum"><span class="tn-h">📰 이적 소식</span>
                <span class="tn-count">수집 전</span></summary>
                <p class="tn-empty">아직 수집된 이적 소식이 없습니다.</p></details>`;
        }
        const cl = d.clusters || [];
        const main = cl.filter(c => ORDER.includes((c.lead || {}).kind));
        const etc = cl.filter(c => !ORDER.includes((c.lead || {}).kind));
        const cnt = d.counts || {};
        const chips = ORDER.filter(k => cnt[k]).map(k => `${KIND[k]} <b>${cnt[k]}</b>`).join(" · ");
        const summary = chips || (etc.length ? `이적 언급 기사 ${etc.length}건` : "소식 없음");
        const list = main.length ? `<ul class="tn-list">${main.map(c => row(c, now)).join("")}</ul>`
            : `<p class="tn-empty">최근 ${ttEsc(d.days)}일 오피셜·루머·재계약·결별 소식이 없습니다.</p>`;
        const etcHtml = etc.length ? `<details class="tn-etc"><summary>이적 언급 기사 ${etc.length}건 더 보기</summary>
            <ul class="tn-list">${etc.map(c => row(c, now)).join("")}</ul></details>` : "";
        const notes = (d.notes || []).map(n => `<li>${ttEsc(n)}</li>`).join("");
        return `<details class="tn-card"${main.length ? " open" : ""}><summary class="tn-sum">
                <span class="tn-h">📰 이적 소식</span><span class="tn-count">최근 ${ttEsc(d.days)}일 · ${summary}</span></summary>
            ${list}${etcHtml}
            <ul class="tn-notes">${notes}</ul></details>`;
    }

    const api = { html, ago, row, KIND };
    if (root) root.ttTransferNews = api;
    if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : null);
