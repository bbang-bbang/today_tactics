// 외부·사용자 문자열 이스케이프 (여러 파일에 같은 정의)
function ttEsc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
/* xg_insight.js — xG 예측력 검증 카드 (2026-11-25). 해외리그 탭 '📈 팀 xG' 아래.
 * 데이터: /api/league/<code>/team-xg 의 validation(이 리그) + /api/overseas-xg-validation 의 pooled(전 리그 합산).
 * 전반기 경기당 지표 ↔ 후반기 경기당 승점 상관계수 r. */
(function (root) {
    "use strict";
    const METRICS = [["pts", "승점"], ["gd", "득실차"], ["xgd", "xG 차"], ["xpts", "xPts(기대 승점)"]];
    const fmt = (r) => (r == null ? "-" : (r > 0 ? "" : "") + Number(r).toFixed(2));
    const ciTxt = (v, k) => { const c = v["ci_" + k]; return c ? `${Number(c[0]).toFixed(2)}~${Number(c[1]).toFixed(2)}` : ""; };
    const ok = (v) => v && v.n_teams >= 3 && METRICS.some(([k]) => v["r_" + k] != null);

    function block(v, title) {
        const best = METRICS.filter(([k]) => v["r_" + k] != null).sort((a, b) => v["r_" + b[0]] - v["r_" + a[0]])[0];
        const rows = METRICS.map(([k, lab]) => {
            const r = v["r_" + k];
            const w = r == null ? 0 : Math.max(0, Math.min(1, r)) * 100;
            return `<div class="xi-row"${best && best[0] === k ? ' data-best="1"' : ""}><span class="xi-lab">${lab}</span>`
                + `<span class="xi-bar" style="--w:${w.toFixed(0)}%" aria-hidden="true"></span><span class="xi-val"${ciTxt(v, k) ? ` title="95% 신뢰구간 ${ciTxt(v, k)}"` : ""}>${fmt(r)}</span></div>`;
        }).join("");
        return `<div class="xi-block"><h5>${title} <span class="xi-muted">팀 ${v.n_teams}${v.n_leagues ? " · " + v.n_leagues + "개 리그" : ""}</span></h5>${rows}
            ${best ? `<p class="xi-muted">가장 잘 맞힌 지표: <b>${best[1]}</b>${ciTxt(v, best[0]) ? ` (95% 구간 ${ciTxt(v, best[0])})` : ""}</p>` : ""}</div>`;
    }

    function validHtml(league, pooled, label) {
        const lo = ok(league), po = ok(pooled);
        if (!lo && !po) return "";
        return `<section class="xi-card" aria-label="xG 예측력 검증"><h4>🔮 전반기 지표로 후반기 승점 맞히기</h4>
            <p class="xi-lead">팀마다 이번 시즌을 반으로 나눠, 전반기 경기당 지표가 후반기 경기당 승점과 얼마나 같이 움직였는지(상관계수 r, 1에 가까울수록 잘 맞힘)</p>
            <div class="xi-grid">${lo ? block(league, ttEsc(label)) : `<div class="xi-block"><h5>${ttEsc(label)}</h5><p class="xi-muted">표본 부족 (경기 10경기 이상인 팀이 3팀 미만)</p></div>`}
            ${po ? block(pooled, "전 리그 합산") : ""}</div></section>`;
    }

    // ── 팀 xG 표 (해외리그 탭 · K리그 시즌 리뷰 공용, 2026-11-25) ─────────────
    const sg = (v, d = 2) => (v == null ? "-" : (v > 0 ? "+" : "") + Number(v).toFixed(d));
    const tone = (v, goodPositive) => (v == null || Math.abs(v) < 0.05 ? "" : ((v > 0) === goodPositive ? " gl-xg-pos" : " gl-xg-neg"));

    function tableHtml(d, slotId) {
        const all = (d && d.teams) || [];
        const rows = all.filter(r => r.xg_for != null);
        if (!rows.length) return "";
        const hasBox = rows.some(r => r.box_share != null), hasPoss = rows.some(r => r.possession != null);
        const cov = d.coverage || {};
        const low = cov.pct != null && cov.pct < 60;
        const covHtml = cov.games ? `<p class="gl-xg-cov${low ? " gl-xg-cov-low" : ""}" ${low ? 'role="note"' : ""}>${low ? "⚠ " : ""}xG 제공 <b>${cov.xg_games}/${cov.games}경기</b> (${cov.pct}%)`
            + (low ? " — xG 가 일부 경기에만 있어 표본이 작습니다. 순위·결론은 참고만 하세요." : "")
            + (rows.length < all.length ? ` · xG 경기 ${d.min_games || 3}경기 미만 팀 ${all.length - rows.length}곳은 표에서 뺌` : "")
            + `</p>` : "";
        const h = d.highlights || {};
        const lead = `<p class="gl-xg-lead">경기 내용(xG 차) 1위 <b>${ttEsc(h.best_xg_diff || "-")}</b>`
            + (h.over ? ` · 기대보다 많이 넣은 팀 <b>${ttEsc(h.over.name)}</b> (경기당 ${sg(h.over.value)})` : "")
            + (h.under ? ` · 기대보다 못 넣은 팀 <b>${ttEsc(h.under.name)}</b> (경기당 ${sg(h.under.value)})` : "")
            + ` <span class="gl-muted">— ${d.games || 0}경기 기준</span></p>`;
        const body = rows.map((r, i) => `<tr>
            <td class="gl-xg-rank">${i + 1}</td><td>${ttEsc(r.name)}</td><td class="gl-num">${r.xg_games}</td>
            <td class="gl-num">${Number(r.xg_for).toFixed(2)}</td><td class="gl-num">${Number(r.xg_against).toFixed(2)}</td>
            <td class="gl-num${tone(r.xg_diff, true)}"><b>${sg(r.xg_diff)}</b></td>
            <td class="gl-num${tone(r.g_minus_xg, true)}">${sg(r.g_minus_xg)}</td>
            <td class="gl-num${tone(r.ga_minus_xga, false)}">${sg(r.ga_minus_xga)}</td>
            <td class="gl-num">${r.xpts != null ? Number(r.xpts).toFixed(1) : "-"} <span class="gl-muted">/ ${r.pts_x ?? "-"}</span></td>
            <td class="gl-num${tone(r.pts_minus_xpts, true)}">${sg(r.pts_minus_xpts, 1)}</td>
            <td class="gl-num">${r.shots_pg ?? "-"}</td>${hasBox ? `<td class="gl-num">${r.box_share != null ? r.box_share + "%" : "-"}</td>` : ""}
            ${hasPoss ? `<td class="gl-num">${r.possession != null ? r.possession + "%" : "-"}</td>` : ""}</tr>`).join("");
        return `<div class="gl-xg">${lead}${covHtml}
          ${insightsHtml(d)}${quadrantSvg(d)}
          <div class="gl-xg-scroll"><table class="gl-table gl-xg-table">
            <caption class="gl-muted">경기당 평균 · xG 차 큰 순 · 초록/빨강은 좋음/나쁨 방향(부호 함께 표시)</caption>
            <thead><tr><th scope="col">#</th><th scope="col">팀</th><th scope="col" title="xG 있는 경기 수">경기</th>
              <th scope="col" title="경기당 기대득점">xG</th><th scope="col" title="경기당 허용 기대득점">xGA</th>
              <th scope="col" title="xG − xGA (경기당)">xG 차</th><th scope="col" title="득점 − xG (경기당): +면 기대보다 많이 넣음">득점−xG</th>
              <th scope="col" title="실점 − xGA (경기당): −면 기대보다 적게 먹음">실점−xGA</th>
              <th scope="col" title="기대 승점(xG 로 계산한 승·무·패 확률 합) / 실제 승점 — xG 있는 경기 합계">xPts / 승점</th>
              <th scope="col" title="실제 승점 − 기대 승점: +면 경기 내용보다 승점을 많이 챙김(운 또는 결정력)">승점−xPts</th><th scope="col">슈팅/경기</th>
              ${hasBox ? `<th scope="col" title="전체 슈팅 중 박스 안 슈팅">박스 안</th>` : ""}${hasPoss ? `<th scope="col">점유율</th>` : ""}</tr></thead>
            <tbody>${body}</tbody></table></div>
          <div id="${ttEsc(slotId || "gl-xi-slot")}"></div>
          <details class="gl-xg-notes"><summary>기준</summary><ul>${(d.notes || []).map(n => `<li>${ttEsc(n)}</li>`).join("")}</ul></details>
        </div>`;
    }

    // 한 팀 줄 (K리그 팀 시즌 리뷰) — xG 3경기 미만이면 ""
    function teamLine(d, teamId) {
        const rows = ((d && d.teams) || []).filter(r => r.xg_for != null);
        const i = rows.findIndex(r => String(r.team_id) === String(teamId));
        if (i < 0) return "";
        const r = rows[i], c = d.coverage || {};
        return `<p class="sv-team">xG 차 <b>${sg(r.xg_diff)}</b> <span class="sv-muted">(경기당 · 리그 ${i + 1}/${rows.length}위)</span> · xG ${Number(r.xg_for).toFixed(2)} / xGA ${Number(r.xg_against).toFixed(2)}`
            + ` · 승점−xPts <b class="${r.pts_minus_xpts > 0 ? "sv-pos" : r.pts_minus_xpts < 0 ? "sv-neg" : ""}">${sg(r.pts_minus_xpts, 1)}</b>`
            + ` <span class="sv-muted">— xG 있는 ${r.xg_games}경기 기준${c.pct != null && c.pct < 60 ? ` · ⚠ 리그 xG 제공 ${c.pct}%` : ""}</span></p>`;
    }

    // ── 인사이트 카드 (2026-12-05) — '그래서 무엇을 알 수 있나' ───────────────
    // 거품 경고/반등 후보 = 승점−xPts ±3점 이상 · 결정력·실점 억제 = 득점−xG·실점−xGA 극단 · 최근 폼 = 최근 N경기 xG 차 − 시즌 평균(|0.3| 이상)
    const BUBBLE = 3, FORM_MIN = 0.3;
    const r2 = (v) => Math.round(v * 100) / 100;
    function rankOf(rows, key) {          // 경쟁 순위(동점 같은 순위): 1 + 나보다 큰 팀 수
        return (r) => 1 + rows.filter(o => o[key] != null && o[key] > r[key]).length;
    }
    function insights(d) {
        const rows = ((d && d.teams) || []).filter(r => r.xg_for != null);
        if (!rows.length) return null;
        const xr = rankOf(rows, "xpts"), pr = rankOf(rows, "pts_x");
        const withRank = (r) => Object.assign({}, r, { xpts_rank: xr(r), pts_rank: pr(r) });
        const has = (k) => rows.filter(r => r[k] != null);
        const fn = (d && d.form_n) || 5;
        const form = rows.filter(r => r.recent_xg_diff != null && r.xg_diff != null && (r.recent_n || 0) >= fn)
            .map(r => Object.assign({}, r, { delta: r2(r.recent_xg_diff - r.xg_diff) }));
        const by = (arr, k, asc) => arr.slice().sort((a, b) => asc ? a[k] - b[k] : b[k] - a[k]);
        return {
            n: rows.length, form_n: fn,
            bubble: by(has("pts_minus_xpts").filter(r => r.pts_minus_xpts >= BUBBLE), "pts_minus_xpts").slice(0, 3).map(withRank),
            rebound: by(has("pts_minus_xpts").filter(r => r.pts_minus_xpts <= -BUBBLE), "pts_minus_xpts", true).slice(0, 3).map(withRank),
            finish_over: by(has("g_minus_xg"), "g_minus_xg")[0] || null,
            finish_under: by(has("g_minus_xg"), "g_minus_xg", true)[0] || null,
            keeper_best: by(has("ga_minus_xga"), "ga_minus_xga", true)[0] || null,
            keeper_worst: by(has("ga_minus_xga"), "ga_minus_xga")[0] || null,
            form_up: by(form.filter(r => r.delta >= FORM_MIN), "delta").slice(0, 2),
            form_down: by(form.filter(r => r.delta <= -FORM_MIN), "delta", true).slice(0, 2),
        };
    }
    function card(icon, title, sub, items, empty, tone) {
        return `<div class="xq-card${tone ? " xq-" + tone : ""}"><h5><span aria-hidden="true">${icon}</span> ${title}</h5>
            <p class="xq-sub">${sub}</p>${items.length ? `<ul>${items.join("")}</ul>` : `<p class="xq-none">${empty}</p>`}</div>`;
    }
    const li = (name, val, extra) => `<li><b>${ttEsc(name)}</b> <span class="xq-v">${val}</span>${extra ? ` <span class="xq-x">${extra}</span>` : ""}</li>`;
    function insightsHtml(d) {
        const s = insights(d);
        if (!s) return "";
        const rk = (r) => `xPts ${r.xpts_rank}위 → 실제 ${r.pts_rank}위`;
        const big = (v, pos) => (pos ? v > 0.05 : v < -0.05);
        const fin = [s.finish_over && big(s.finish_over.g_minus_xg, true) ? li(s.finish_over.name, sg(s.finish_over.g_minus_xg) + "/경기", "기대보다 많이 넣음") : "",
            s.finish_under && big(s.finish_under.g_minus_xg, false) ? li(s.finish_under.name, sg(s.finish_under.g_minus_xg) + "/경기", "기대보다 못 넣음") : ""].filter(Boolean);
        const kp = [s.keeper_best && big(s.keeper_best.ga_minus_xga, false) ? li(s.keeper_best.name, sg(s.keeper_best.ga_minus_xga) + "/경기", "기대보다 덜 먹음") : "",
            s.keeper_worst && big(s.keeper_worst.ga_minus_xga, true) ? li(s.keeper_worst.name, sg(s.keeper_worst.ga_minus_xga) + "/경기", "기대보다 더 먹음") : ""].filter(Boolean);
        const form = s.form_up.map(r => li(r.name, "▲ " + sg(r.delta), `최근 ${sg(r.recent_xg_diff)} · 시즌 ${sg(r.xg_diff)}`))
            .concat(s.form_down.map(r => li(r.name, "▼ " + sg(r.delta), `최근 ${sg(r.recent_xg_diff)} · 시즌 ${sg(r.xg_diff)}`)));
        return `<section class="xq-cards" aria-label="팀 xG 인사이트">
            ${card("🔻", "거품 경고", "경기 내용(xPts)보다 승점을 3점 이상 더 챙김 — 운·결정력이 식으면 내려올 수 있는 팀",
                s.bubble.map(r => li(r.name, sg(r.pts_minus_xpts, 1) + "점", rk(r))), "해당 팀 없음 — 승점이 경기 내용과 대체로 맞음", "warn")}
            ${card("🔺", "반등 후보", "경기 내용보다 승점이 3점 이상 적음 — 내용이 유지되면 올라올 수 있는 팀",
                s.rebound.map(r => li(r.name, sg(r.pts_minus_xpts, 1) + "점", rk(r))), "해당 팀 없음 — 승점이 경기 내용과 대체로 맞음", "good")}
            ${card("🎯", "결정력", "득점 − xG (경기당) — 큰 값은 오래 유지되기 어려움(운의 몫이 큼)", fin, "눈에 띄는 팀 없음")}
            ${card("🧤", "실점 억제", "실점 − xGA (경기당) — 골키퍼·수비 마무리 또는 운", kp, "눈에 띄는 팀 없음")}
            ${card("📈", `최근 ${s.form_n}경기 폼`, `최근 ${s.form_n}경기 xG 차 − 시즌 평균 (±0.3 이상) — 표본이 작아 참고용`, form, "시즌 평균과 크게 다른 팀 없음")}
        </section>`;
    }

    // ── xG/xGA 4분면 산점도 (2026-12-05) — x = 경기당 xG(오른쪽 = 공격 강함), y = 경기당 xGA 뒤집음(위 = 덜 허용)
    // 기준선 = 리그 중앙값. 단일 계열이라 점 색 하나 · 라벨은 겹치지 않는 것만(나머지는 툴팁·위 표)
    // 산점도 라벨용 짧은 이름 — 'Manchester City' → 'Man City'(앞부분만 자르면 두 맨체스터가 구별 안 됨) · 한글 8자/영문 14자 넘으면 말줄임
    function shortName(name) {
        const s = String(name || "").replace(/^Manchester /, "Man ").replace(/\s(FC|AFC|CF)$/, "").trim();
        const ko = /[ㄱ-힝]/.test(s), max = ko ? 8 : 14;
        return s.length > max ? s.slice(0, max - 1) + "…" : s;
    }
    const textW = (t) => [...t].reduce((w, ch) => w + (/[ㄱ-힝]/.test(ch) ? 12 : 7), 0);   // 12px 글꼴 근사 폭
    function median(a) { const s = a.slice().sort((x, y) => x - y), m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; }
    function quadrantSvg(d) {
        const rows = ((d && d.teams) || []).filter(r => r.xg_for != null && r.xg_against != null);
        if (rows.length < 3) return "";
        const W = 560, H = 360, L = 48, R = 14, T = 14, B = 40, pw = W - L - R, ph = H - T - B;
        const xs = rows.map(r => r.xg_for), ys = rows.map(r => r.xg_against);
        // y 여백 20%: 위·아래 모서리의 4분면 이름(약 30px)이 극단 팀 점과 겹치지 않게
        const pad = (a, f) => { const lo = Math.min(...a), hi = Math.max(...a), p = Math.max((hi - lo) * f, 0.05); return [lo - p, hi + p]; };
        const [x0, x1] = pad(xs, 0.08), [y0, y1] = pad(ys, 0.2);
        const X = (v) => L + (v - x0) / (x1 - x0) * pw, Y = (v) => T + (v - y0) / (y1 - y0) * ph;   // xGA 작을수록 위
        const mx = median(xs), my = median(ys), f1 = (v) => Number(v).toFixed(1), f2 = (v) => Number(v).toFixed(2);
        const ticks = (a, b) => [0, 1, 2, 3].map(i => a + (b - a) * (i + 0.5) / 4);
        const grid = ticks(x0, x1).map(v => `<line class="xq-grid" x1="${X(v).toFixed(1)}" x2="${X(v).toFixed(1)}" y1="${T}" y2="${T + ph}"/>`
                + `<text class="xq-tick" x="${X(v).toFixed(1)}" y="${T + ph + 14}" text-anchor="middle">${f1(v)}</text>`).join("")
            + ticks(y0, y1).map(v => `<line class="xq-grid" x1="${L}" x2="${L + pw}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}"/>`
                + `<text class="xq-tick" x="${L - 6}" y="${(Y(v) + 4).toFixed(1)}" text-anchor="end">${f1(v)}</text>`).join("");
        const med = `<line class="xq-med" x1="${X(mx).toFixed(1)}" x2="${X(mx).toFixed(1)}" y1="${T}" y2="${T + ph}"/>`
            + `<line class="xq-med" x1="${L}" x2="${L + pw}" y1="${Y(my).toFixed(1)}" y2="${Y(my).toFixed(1)}"/>`;
        const q = (x, y, anchor, t1, t2) => `<text class="xq-quad" x="${x}" y="${y}" text-anchor="${anchor}">${t1}<tspan class="xq-quad-s" x="${x}" dy="13">${t2}</tspan></text>`;
        const quads = q(L + pw - 6, T + 14, "end", "강팀", "많이 만들고 덜 허용") + q(L + 6, T + 14, "start", "수비형", "덜 만들고 덜 허용")
            + q(L + pw - 6, T + ph - 20, "end", "공격형", "많이 만들고 많이 허용") + q(L + 6, T + ph - 20, "start", "약팀", "덜 만들고 많이 허용");
        // 라벨: |xG 차| 큰 팀부터 자리를 차지(극단이 먼저) — 점 오른쪽, 안 되면 왼쪽. 다른 라벨·다른 팀 점과 겹치면 생략(툴팁·표로 확인)
        const hit = (bb, o) => bb[0] < o[2] && bb[2] > o[0] && bb[1] < o[3] && bb[3] > o[1];
        const dotBox = rows.map(r => [X(r.xg_for) - 6, Y(r.xg_against) - 6, X(r.xg_for) + 6, Y(r.xg_against) + 6]);
        const boxes = [], labels = [];
        rows.map((r, i) => [r, i]).sort((a, b) => Math.abs(b[0].xg_diff || 0) - Math.abs(a[0].xg_diff || 0)).forEach(([r, i]) => {
            const t = shortName(r.name), w = textW(t) + 4, h = 14, cx = X(r.xg_for), y = Y(r.xg_against) - 7;
            const free = (bb) => bb[0] >= L && bb[2] <= L + pw && !boxes.some(o => hit(bb, o)) && !dotBox.some((o, j) => j !== i && hit(bb, o));
            const side = [["start", cx + 8, cx + 8], ["end", cx - 8 - w, cx - 8]].find(([, bx]) => free([bx, y, bx + w, y + h]));
            if (!side) return;
            boxes.push([side[1], y, side[1] + w, y + h]);
            labels.push(`<text class="xq-lab" x="${side[2].toFixed(1)}" y="${(y + 11).toFixed(1)}" text-anchor="${side[0]}">${ttEsc(t)}</text>`);
        });
        const dots = rows.map(r => {
            const cx = X(r.xg_for).toFixed(1), cy = Y(r.xg_against).toFixed(1);
            const tip = `${r.name} — xG ${f2(r.xg_for)} · xGA ${f2(r.xg_against)} · xG 차 ${sg(r.xg_diff)}`;
            return `<g class="xq-pt"><title>${ttEsc(tip)}</title><circle class="xq-hit" cx="${cx}" cy="${cy}" r="12"/>`
                + `<circle class="xq-dot" data-team="${ttEsc(r.name)}" cx="${cx}" cy="${cy}" r="5"/></g>`;
        }).join("");
        const axes = `<text class="xq-axis" x="${L + pw / 2}" y="${H - 6}" text-anchor="middle">경기당 xG — 슈팅 기회를 만든 양 (오른쪽일수록 공격 강함) →</text>`
            + `<text class="xq-axis" transform="translate(12 ${T + ph / 2}) rotate(-90)" text-anchor="middle">경기당 xGA (위일수록 덜 허용) →</text>`;
        return `<figure class="xq-fig"><figcaption class="xq-cap">공격(xG) × 수비(xGA) 4분면 <span class="gl-muted">— 기준선 = 리그 중앙값 (xG ${f2(mx)} · xGA ${f2(my)}) · 점에 마우스를 올리면 수치</span></figcaption>
            <svg class="xq-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="${ttEsc(`팀 ${rows.length}곳의 경기당 xG와 xGA 산점도 — 수치는 아래 표와 같음`)}">
            ${grid}${med}${quads}${dots}${labels.join("")}${axes}</svg></figure>`;
    }

    const api = { validHtml, tableHtml, teamLine, insights, insightsHtml, quadrantSvg };
    if (root) root.ttXgInsight = api;
    if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : null);
