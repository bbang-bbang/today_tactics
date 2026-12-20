// 외부·사용자 문자열 이스케이프 (여러 파일에 같은 정의)
function ttEsc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
/* season_prep.js — 팀 시즌 리뷰 맨 위 '다음 시즌 준비' 카드 (2026-12-08). 감독·코치용: 성적 진단 + 보강 우선순위.
 * 새 계산 없이 기존 응답을 모음: /api/season-review · /api/squad-value · /api/kleague-team-xg · /api/team-recruit */
(function (root) {
    "use strict";
    const BIG = 3;          // 승점 ±3 이상이면 의미 있는 차이 (팀 xG 인사이트와 같은 기준)
    const SPLIT = 0.4;      // 경기당 승점 차
    const sgn = (v) => (v > 0 ? "+" : "") + v.toFixed(1);
    const row = (d, id) => ((d && d.teams) || []).find(x => String(x.team_id) === String(id));
    const line = (label, text, tone) => `<li class="sp-item"><span class="sp-k">${label}</span><span class="sp-v${tone ? " sp-" + tone : ""}">${text}</span></li>`;
    const tone = (v) => (v >= BIG ? "good" : v <= -BIG ? "bad" : "");

    function diagnosis({ review, sv, xg, teamId }) {
        const out = [];
        const s = row(sv, teamId);
        if (s && s.reliable && s.over_pts != null) {
            out.push(line("몸값 대비", `몸값이면 보통 ${s.exp_rank}위 → 실제 ${s.rank}위 · <b>${sgn(s.over_pts)}점</b> `
                + (s.over_pts >= BIG ? "(몸값보다 잘함)" : s.over_pts <= -BIG ? "(몸값만큼 못 함)" : "(몸값 수준)"), tone(s.over_pts)));
        } else out.push(line("몸값 대비", "추정 불가 (시장가치 자료 부족)"));
        const x = row(xg, teamId);
        if (x && x.pts_minus_xpts != null) {
            const v = x.pts_minus_xpts;
            out.push(line("내용 대비", `xG 기대보다 <b>${sgn(v)}점</b> `
                + (v >= BIG ? "(성적이 내용보다 좋음 — 하락 주의)" : v <= -BIG ? "(내용은 성적보다 좋음 — 반등 여지)" : "(내용만큼의 성적)")
                + ` <span class="sr-muted">xG 있는 ${x.xg_games}/${x.games}경기</span>`, v <= -BIG || v >= BIG ? "warn" : ""));
        } else out.push(line("내용 대비", "추정 불가 (xG 경기 부족)"));
        const sp = (review && review.splits) || {};
        const gap = (a, b) => (a && b ? a.ppg - b.ppg : 0);
        const flags = [];
        if (gap(sp.first, sp.second) >= SPLIT) flags.push(`후반기 하락 (경기당 승점 ${sp.first.ppg} → ${sp.second.ppg})`);
        if (gap(sp.second, sp.first) >= SPLIT) flags.push(`후반기 상승 (${sp.first.ppg} → ${sp.second.ppg})`);
        if (gap(sp.home, sp.away) >= SPLIT) flags.push(`원정 약세 (홈 ${sp.home.ppg} · 원정 ${sp.away.ppg})`);
        if (gap(sp.away, sp.home) >= SPLIT) flags.push(`홈 약세 (홈 ${sp.home.ppg} · 원정 ${sp.away.ppg})`);
        out.push(line("흐름", flags.length ? flags.join(" · ") : "전·후반기, 홈·원정 차이가 크지 않음"));
        return `<ul class="sp-list">${out.join("")}</ul>`;
    }

    function needsHtml(recruit) {
        if (!recruit || !recruit.needs) return `<p class="sr-muted">보강 우선순위를 불러오지 못했습니다.</p>`;
        const weak = recruit.needs.filter(n => n.is_weak).slice(0, 3);
        const list = weak.length
            ? `<ol class="sp-needs">${weak.map(n => `<li><button type="button" class="sp-need" data-sr-recruit data-sr-group="${ttEsc(n.group)}"
                    title="영입 추천에서 ${ttEsc(n.label)} 후보 보기"><b>${ttEsc(n.label)}</b> <span class="sr-muted">${ttEsc(n.reason)}</span>&nbsp;<span class="sp-go" aria-hidden="true">→</span></button></li>`).join("")}</ol>`
            : `<p class="sr-muted">리그 중앙값보다 뚜렷하게 약한 포지션이 없습니다.</p>`;
        return `${list}<button type="button" class="sp-btn" data-sr-recruit>영입 후보 보기 →</button>`;
    }

    function html(d) {
        return `<div class="sp-cols">
            <div><h4 class="sr-sub">성적 진단</h4>${diagnosis(d)}</div>
            <div><h4 class="sr-sub">보강 우선순위</h4>${needsHtml(d.recruit)}</div></div>`;
    }

    const api = { html };
    if (root) root.ttSeasonPrep = api;
    if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : null);
