// 외부·사용자 문자열 이스케이프 (여러 파일에 같은 정의)
function ttEsc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
/* team_diagnosis.js — 해외 팀 진단 카드 (2026-12-22). /api/league/<code>/team-xg 의 팀 행을 리그 안에서 비교해 문장으로.
 * 순수 로직(tests/js/team_diagnosis.test.js). 지금까지의 경기 내용만 말하고 앞날은 예측하지 않는다
 * (이번 시즌 xG 의 다음 경기 설명력이 약함 — 팀 xG 화면의 '예측력' 참고). */
(function (root) {
    "use strict";
    const MIN_TEAMS = 6, MIN_GAMES = 5;
    const PTS_GAP = 3, PER_GAME = 0.25, FORM_GAP = 0.3;
    const f1 = (v) => String(Math.round(v * 10) / 10);
    const f2 = (v) => Number(v).toFixed(2);

    // 리그 안 순위(1 = 가장 좋음)와 3등분
    function rankOf(rows, team, key, lowerBetter) {
        const vals = rows.map(r => r[key]).filter(v => v != null);
        if (team[key] == null || vals.length < MIN_TEAMS) return null;
        const rank = 1 + vals.filter(v => (lowerBetter ? v < team[key] : v > team[key])).length;
        const third = rank <= vals.length / 3 ? 0 : rank <= vals.length * 2 / 3 ? 1 : 2;
        return { rank, n: vals.length, third, txt: `${rank}/${vals.length}위` };
    }

    function diagnose(allRows, teamId) {
        const rows = (allRows || []).filter(r => r.xg_for != null);
        const t = rows.find(r => String(r.team_id) === String(teamId));
        if (!t || rows.length < MIN_TEAMS || (t.xg_games || 0) < MIN_GAMES) return null;
        const items = [];
        const level = rankOf(rows, t, "xg_diff");
        const gap = t.pts_minus_xpts;
        const high = gap != null && gap >= PTS_GAP, low = gap != null && gap <= -PTS_GAP;

        if (gap != null) items.push({ key: "result", title: "결과와 내용", tone: high || low ? "warn" : "even",
            verdict: high ? "경기 내용보다 승점을 많이 챙겼다" : low ? "경기 내용에 비해 승점이 적다" : "승점이 경기 내용과 비슷하다",
            evidence: `승점 ${t.pts_x} · 기대 승점 ${f1(t.xpts)} (xG 있는 ${t.xg_games}경기)` });

        const att = rankOf(rows, t, "xg_for");
        if (att) {
            const fin = t.g_minus_xg >= PER_GAME ? " · 결정력이 기대 이상" : t.g_minus_xg <= -PER_GAME ? " · 만든 기회만큼 못 넣는다" : "";
            items.push({ key: "attack", title: "공격", tone: ["good", "even", "bad"][att.third],
                verdict: ["기회를 많이 만든다", "기회 만들기는 중간 수준", "기회를 적게 만든다"][att.third] + fin,
                evidence: `xG ${f2(t.xg_for)}/경기 (${att.txt}) · 득점−xG ${t.g_minus_xg > 0 ? "+" : ""}${f2(t.g_minus_xg)}` });
        }
        const def = rankOf(rows, t, "xg_against", true);
        if (def) {
            const keep = t.ga_minus_xga <= -PER_GAME ? " · 내준 기회보다 덜 먹는다" : t.ga_minus_xga >= PER_GAME ? " · 내준 기회보다 더 먹는다" : "";
            items.push({ key: "defense", title: "수비", tone: ["good", "even", "bad"][def.third],
                verdict: ["기회를 적게 내준다", "기회 허용은 중간 수준", "기회를 많이 내준다"][def.third] + keep,
                evidence: `xGA ${f2(t.xg_against)}/경기 (${def.txt}) · 실점−xGA ${t.ga_minus_xga > 0 ? "+" : ""}${f2(t.ga_minus_xga)}` });
        }
        if (t.recent_xg_diff != null && t.recent_n >= MIN_GAMES) {
            const d = t.recent_xg_diff - t.xg_diff;
            items.push({ key: "form", title: "최근 흐름", tone: d >= FORM_GAP ? "good" : d <= -FORM_GAP ? "bad" : "even",
                verdict: d >= FORM_GAP ? "최근 내용이 좋아지고 있다" : d <= -FORM_GAP ? "최근 내용이 떨어졌다" : "최근 내용은 시즌 평균과 비슷하다",
                evidence: `최근 ${t.recent_n}경기 xG 차 ${f2(t.recent_xg_diff)} · 시즌 ${f2(t.xg_diff)} (표본이 작아 참고용)` });
        }
        const pos = rankOf(rows, t, "possession"), box = rankOf(rows, t, "box_share");
        if (pos || box) {
            const words = [pos ? ["공을 오래 갖는 편", "점유는 중간", "공을 내주고 하는 편"][pos.third] : "",
                box ? ["슛이 박스 안에 몰린다", "박스 안 슛 비율은 중간", "박스 밖 슛이 많은 편"][box.third] : ""].filter(Boolean);
            items.push({ key: "style", title: "경기 방식", tone: "even", verdict: words.join(" · "),
                evidence: [pos ? `점유율 ${f1(t.possession)}% (${pos.txt})` : "", box ? `박스 안 슛 ${f1(t.box_share)}% (${box.txt})` : "",
                    t.shots_pg != null ? `슈팅 ${f1(t.shots_pg)}/경기` : ""].filter(Boolean).join(" · ") });
        }

        const power = level ? `경기 내용은 ${["상위권", "중위권", "하위권"][level.third]}(xG 차 ${level.txt})` : "";
        const res = gap == null ? "" : high ? `승점은 내용보다 ${f1(gap)}점 많다` : low ? `승점은 내용보다 ${f1(-gap)}점 적다` : "승점은 내용과 비슷하다";
        return { name: t.name, games: t.xg_games, headline: [power, res].filter(Boolean).join(" — "), items };
    }

    function html(d) {
        if (!d) return "";
        const mark = { good: "▲", even: "●", bad: "▼", warn: "!" };
        const word = { good: "강점", even: "보통", bad: "약점", warn: "눈여겨볼 점" };
        return `<section class="tr-card tr-card-wide td-card" aria-label="${ttEsc(d.name)} 팀 진단">
            <h4>🩺 팀 진단</h4>
            <p class="td-head">${ttEsc(d.headline)}</p>
            <ul class="td-list">${d.items.map(i => `<li class="td-item td-${ttEsc(i.tone)}">
                <span class="td-mark" aria-hidden="true">${mark[i.tone]}</span><span class="tt-sr">${word[i.tone]}: </span>
                <span class="td-title">${ttEsc(i.title)}</span><b class="td-verdict">${ttEsc(i.verdict)}</b>
                <span class="td-evi">${ttEsc(i.evidence)}</span></li>`).join("")}</ul>
            <p class="tr-muted">이번 시즌 ${d.games}경기의 xG 를 같은 리그 안에서 비교한 값입니다. 앞으로의 성적 예측이 아닙니다.</p>
        </section>`;
    }

    const api = { diagnose, html };
    if (root) root.ttTeamDiagnosis = api;
    if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : null);
