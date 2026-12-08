// 외부·사용자 문자열 이스케이프 (여러 파일에 같은 정의)
function ttEsc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
/* squad_value.js — 스쿼드 시장가치 vs 성적 표 (2026-11-25). K리그(시즌 리뷰 > 리그 총평)·해외리그 탭 공통 렌더러.
 * 데이터: /api/squad-value?league=k1|k2|<해외 코드>. 시장가치 = Transfermarkt 추정치(기준일 표시). */
(function (root) {
    "use strict";
    const m = (v) => (v == null ? "-" : (v / 1e6 >= 100 ? Math.round(v / 1e6) : (v / 1e6).toFixed(1)));
    const sgn = (v) => (v == null ? "-" : (v > 0 ? "+" + v : String(v)));
    const cls = (v) => (!v ? "" : (v > 0 ? " sv-pos" : " sv-neg"));
    const pts = (v) => (v == null ? "-" : sgn(v) + "점");

    function peersHtml(d) {
        const ps = (d && d.peers) || [];
        if (ps.length < 2) return "";
        const max = Math.max(...ps.map(p => p.avg_value)) || 1;
        return `<details class="sv-notes sv-peers"><summary>리그별 팀 평균 스쿼드 가치 (${ps.length}개 리그)</summary><ol>`
            + ps.map(p => `<li${p.league === d.league ? ' class="sv-me" aria-current="true"' : ""}><span class="sv-pl">${ttEsc(p.label)}</span>`
                + `<span class="sv-bar" aria-hidden="true"><i style="width:${Math.max(1, p.avg_value / max * 100).toFixed(1)}%"></i></span>`
                + `<span class="sv-pv">€${m(p.avg_value)}M <span class="sv-muted">${p.n_teams}/${p.n_all}팀</span></span></li>`).join("")
            + `</ol></details>`;
    }

    function html(d) {
        const rows = (d && d.teams) || [];
        if (!rows.some(r => r.value)) {
            return `<p class="sv-empty">이 리그는 시장가치가 연결된 선수가 없어 스쿼드 가치를 계산할 수 없습니다.</p>`;
        }
        const h = d.highlights || {}, cov = d.coverage || {};
        const nOk = rows.filter(r => r.reliable).length;
        const say = (t) => `<b>${ttEsc(t.name)}</b> (몸값이면 보통 ${t.exp_rank}위 → 실제 ${t.rank}위, ${pts(t.over_pts)})`;
        const lead = `<p class="sv-lead">`
            + [h.over ? `몸값보다 가장 잘하는 팀 ${say(h.over)}` : "", h.under ? `몸값만큼 못 하는 팀 ${say(h.under)}` : ""].filter(Boolean).join(" · ")
            + (!h.over && !h.under ? `시장가치를 믿을 만한 팀이 ${nOk}팀뿐이라 몸값 대비 성적은 비교하지 않습니다.` : "")
            + ` <span class="sv-muted">— 선수 ${cov.players || 0}명 중 시장가치 ${cov.valued || 0}명 기준`
            + (d.fit_r != null ? ` · 몸값–성적 상관 r=${d.fit_r}${Math.abs(d.fit_r) < 0.4 ? "(약함)" : ""}` : "") + `</span></p>`;
        const body = rows.map(r => {
            const head = `<td class="sv-num">${r.rank ?? "-"}</td><td>${ttEsc(r.name)}</td><td class="sv-num">${r.pts ?? "-"}</td>`;
            const val = `<td class="sv-num"><b>${r.value ? "€" + m(r.value) + "M" : "-"}</b> <span class="sv-muted">${r.n_valued}/${r.n_linked}명</span></td>`;
            if (!r.reliable) return `<tr class="sv-na">${head}<td class="sv-num" colspan="2">추정 불가</td>${val}<td class="sv-num">-</td><td class="sv-num">-</td></tr>`;
            return `<tr>${head}<td class="sv-num${cls(r.over_pts)}"><b>${pts(r.over_pts)}</b></td>
                <td class="sv-num">${r.exp_rank != null ? r.exp_rank + "위" : "-"}</td>${val}
                <td class="sv-num">${r.vs_avg != null ? r.vs_avg.toFixed(2) + "배" : "-"}</td>
                <td class="sv-num">€${m(r.value_per_player)}M</td></tr>`;
        }).join("");
        return `<div class="sv-wrap">${lead}<div class="sv-scroll"><table class="sv-table">
            <caption class="sv-muted">실제 순위 순 · 기대 대비 = 실제 승점 − 몸값 기대 승점(+ 몸값보다 잘함) · 명 = 시장가치 있는 선수/연결된 선수</caption>
            <thead><tr><th scope="col">순위</th><th scope="col">팀</th><th scope="col">승점</th>
              <th scope="col" title="실제 승점 − 기대 승점">기대 대비</th><th scope="col" title="이 몸값이면 보통 몇 위인가">기대 순위</th>
              <th scope="col">스쿼드 가치</th><th scope="col" title="이 리그 팀 평균 가치의 몇 배">평균 대비</th>
              <th scope="col" title="스쿼드 가치 ÷ 시장가치 있는 선수 수">1인당</th></tr></thead>
            <tbody>${body}</tbody></table></div>${peersHtml(d)}
            <details class="sv-notes"><summary>기준</summary><ul>${((d && d.notes) || []).map(n => `<li>${ttEsc(n)}</li>`).join("")}</ul></details></div>`;
    }
    // 한 팀 카드 (K리그 팀 시즌 리뷰, 2026-11-25) — 리그 표 d 에서 teamId 행. 없거나 값 없으면 "".
    function teamHtml(d, teamId) {
        const rows = (d && d.teams) || [];
        const r = rows.find(x => String(x.team_id) === String(teamId) && x.value);
        if (!r) return "";
        const base = `<p class="sv-team">스쿼드 가치 <b>€${m(r.value)}M</b>`;
        const src = `시장가치 ${r.n_valued}/${r.n_linked}명 합, Transfermarkt 추정치`;
        if (!r.reliable) return `${base} · 몸값 대비 성적 추정 불가 <span class="sv-muted">(${src})</span></p>`;
        const n = rows.filter(x => x.reliable).length;
        return `${base} · 가치 ${r.value_rank}위 / ${n}팀`
            + (r.exp_rank != null ? ` · 몸값이면 보통 ${r.exp_rank}위 → 실제 ${r.rank}위 · 기대 대비 <b class="${cls(r.over_pts).trim()}">${pts(r.over_pts)}</b>` : "")
            + ` <span class="sv-muted">(${src})</span></p>`;
    }
    const api = { html, teamHtml };
    if (root) root.ttSquadValue = api;
    if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : null);
