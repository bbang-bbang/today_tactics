// 외부·사용자 문자열 이스케이프 (여러 파일에 같은 정의)
function ttEsc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
/* home.js — '홈' 탭: 팬이 처음 보는 화면 (2026-12-20). 내 팀을 한 번 고르면 기억하고, 그 팀 중심으로
 * 다음 경기·승부 예측 · 시즌 한눈에 · 최근 이적 소식을 모아 보여 준다. 새 서버 API 없이 기존 응답을 조합:
 *   /api/teams · /api/season-review · /api/k1|k2/schedule · /api/match-prediction · /api/transfer-news
 * 비시즌(다음 경기 없음)에는 '일정 공개 대기' 안내 + 시즌 결산·이적 소식이 중심이 된다. */
(function (root) {
    "use strict";
    const KEY = "tt_my_team";
    const KIND = { official: "오피셜", rumor: "루머", renewal: "재계약", departure: "결별", etc: "기타" };
    const kindLabel = (k) => KIND[k] || KIND.etc;
    const safeUrl = (u) => (/^https?:\/\//i.test(String(u || "")) ? String(u) : "");

    /** 'N분/시간/일 전' — nowSec 는 테스트용 주입 */
    function relTime(tsSec, nowSec) {
        const now = nowSec == null ? Date.now() / 1000 : nowSec;
        if (!tsSec) return "";
        const d = Math.max(0, now - tsSec);
        if (d < 3600) return Math.max(1, Math.round(d / 60)) + "분 전";
        if (d < 86400) return Math.round(d / 3600) + "시간 전";
        if (d < 86400 * 30) return Math.round(d / 86400) + "일 전";
        return Math.round(d / (86400 * 30)) + "개월 전";
    }

    /** 경기 예측(홈/무/원정 %) → 내 팀 기준 승/무/패. 합이 100이 되도록 보정, 값이 없으면 null */
    function myProbs(pred, isHome) {
        if (!pred || pred.home == null || pred.draw == null || pred.away == null) return null;
        const h = Number(pred.home), d = Number(pred.draw), a = Number(pred.away);
        if (![h, d, a].every(Number.isFinite)) return null;
        const tot = h + d + a;
        if (tot <= 0) return null;
        const n = (v) => Math.round((v / tot) * 100);
        let win = n(isHome ? h : a), draw = n(d), loss = n(isHome ? a : h);
        const diff = 100 - (win + draw + loss);
        if (diff) { if (win >= draw && win >= loss) win += diff; else if (loss >= draw) loss += diff; else draw += diff; }
        return { win, draw, loss };
    }

    /** '2027.03.01' + '14:00' → '3월 1일(월) 14:00' */
    function fmtKickoff(date, time) {
        const m = /^(\d{4})[.-](\d{2})[.-](\d{2})$/.exec(date || "");
        if (!m) return date || "";
        const dt = new Date(+m[1], +m[2] - 1, +m[3]);
        const wd = "일월화수목금토"[dt.getDay()];
        return `${+m[2]}월 ${+m[3]}일(${wd})${time ? " " + time : ""}`;
    }

    /** 현재 소속(cur) → 다음 시즌 소속(next) 변동. K1/K2 팀만 비교. 변동이 없으면 null */
    function seasonDiff(cur, next) {
        if (!Array.isArray(cur) || !Array.isArray(next)) return null;
        const lg = {}; cur.forEach((t) => { lg[t.id] = t.league; });
        const up = [], down = [];
        let k1 = 0, k2 = 0;
        next.forEach((t) => {
            if (t.league === "K1") k1++; else if (t.league === "K2") k2++;
            const was = lg[t.id];
            if (was === "K2" && t.league === "K1") up.push(t);
            else if (was === "K1" && t.league === "K2") down.push(t);
        });
        if (!up.length && !down.length) return null;
        return { up, down, k1, k2 };
    }

    const api = { kindLabel, relTime, myProbs, fmtKickoff, safeUrl, seasonDiff };
    if (typeof module !== "undefined" && module.exports) module.exports = api;
    if (!root || !root.document) return;

    // ── 화면 ─────────────────────────────────────────────────────────
    const $ = (id) => root.document.getElementById(id);
    let _teams = null, _team = null, _req = 0, _picking = false, _shared = false, _diff = null;
    const getJson = (u) => fetch(u).then((r) => (r.ok ? r.json() : null)).catch(() => null);
    const stored = () => { try { return root.localStorage.getItem(KEY) || ""; } catch (e) { return ""; } };
    const store = (v) => { try { root.localStorage.setItem(KEY, v); } catch (e) { /* noop */ } };
    const emblem = (t) => (t && t.emblem ? `<img class="hm-emblem" src="/static/img/emblems/${ttEsc(t.emblem)}" alt="" width="40" height="40" loading="lazy">` : `<span class="hm-emblem hm-emblem-none" aria-hidden="true"></span>`);
    const skel = (n) => `<div class="hm-skel" role="status" aria-label="불러오는 중">${"<i></i>".repeat(n || 3)}</div>`;

    /** 다음 시즌 안내 — 현재 소속과 다음 시즌 소속이 다를 때만(시즌이 바뀌면 저절로 사라짐) */
    function bannerHtml(myId) {
        if (!_diff) return "";
        const nm = (l) => l.map((t) => ttEsc(t.short || t.name)).join("·");
        const mine = myId ? _diff.up.concat(_diff.down).find((t) => t.id === myId) : null;
        const mineLine = mine ? `<p class="hm-bn-mine"><b>${ttEsc(mine.name)}</b> — 2027시즌 <b>${mine.league === "K1" ? "K리그1 승격" : "K리그2 강등"}</b></p>` : "";
        return `<aside class="hm-banner" aria-label="2027 시즌 안내"><div class="hm-bn-top"><b>2027 시즌 미리보기</b><span class="hm-chip">일정 공개 전</span></div>
            ${mineLine}<p>${_diff.up.length ? `<span class="hm-bn-up">▲ 승격 → K리그1</span> ${nm(_diff.up)}` : ""}${_diff.up.length && _diff.down.length ? " · " : ""}${_diff.down.length ? `<span class="hm-bn-down">▼ 강등 → K리그2</span> ${nm(_diff.down)}` : ""}</p>
            <p class="hm-muted">K리그1 ${_diff.k1}팀 · K리그2 ${_diff.k2}팀 — 아래 기록은 2026 시즌 기준입니다.</p></aside>`;
    }

    function chooserHtml() {
        const grp = (lg, label) => {
            const list = _teams.filter((t) => t.league === lg);
            return `<h3 class="hm-grp">${label}</h3><div class="hm-grid">${list.map((t) =>
                `<button type="button" class="hm-pick" data-hm-team="${ttEsc(t.id)}" style="--hm-accent:${ttEsc(t.primary || "#3b82f6")}">${emblem(t)}<span>${ttEsc(t.short || t.name)}</span></button>`).join("")}</div>`;
        };
        return `<div class="hm-hero"><h2>어느 팀을 응원하세요?</h2>
            <p class="hm-sub">한 번 고르면 기억해 두고, 다음부터는 그 팀의 <b>다음 경기 · 시즌 결산 · 이적 소식</b>을 바로 보여 드려요.</p></div>
            ${grp("K1", "K리그1")}${grp("K2", "K리그2")}`;
    }

    function cardNext(team, nextGame, pred, year, opp) {
        if (!nextGame) {
            return `<section class="hm-card" aria-labelledby="hm-h-next"><h3 id="hm-h-next">다음 경기</h3>
                <p class="hm-empty"><b>${ttEsc(String((+year || new Date().getFullYear()) + 1))} 시즌 일정이 아직 공개되지 않았어요.</b><br>
                일정이 올라오면 여기에 다음 경기와 승부 예측이 나타납니다.</p></section>`;
        }
        const isHome = nextGame.is_home;
        const p = myProbs(pred, isHome);
        const bar = p ? `<div class="hm-prob" role="img" aria-label="${ttEsc(team.short)} 기준 승 ${p.win}%, 무 ${p.draw}%, 패 ${p.loss}%">
              <span class="hm-p-win" style="flex:${p.win}"><b>승 ${p.win}%</b></span><span class="hm-p-draw" style="flex:${p.draw}"><b>무 ${p.draw}%</b></span><span class="hm-p-loss" style="flex:${p.loss}"><b>패 ${p.loss}%</b></span></div>`
            : `<p class="hm-muted">예측을 계산하지 못했어요.</p>`;
        return `<section class="hm-card" aria-labelledby="hm-h-next"><h3 id="hm-h-next">다음 경기</h3>
            <div class="hm-vs">${emblem(team)}<span class="hm-vs-x">vs</span>${emblem(opp)}</div>
            <p class="hm-match"><b>${ttEsc(opp ? opp.short : (isHome ? nextGame.away_short : nextGame.home_short))}</b> · ${isHome ? "홈" : "원정"}</p>
            <p class="hm-muted">${ttEsc(fmtKickoff(nextGame.date, nextGame.time))}${nextGame.venue ? " · " + ttEsc(nextGame.venue) : ""}</p>${bar}
            <button type="button" class="hm-link" data-hm-go="predict">경기 예측 자세히 →</button></section>`;
    }

    function cardSeason(team, rv) {
        if (!rv || !rv.final) {
            return `<section class="hm-card" aria-labelledby="hm-h-season"><h3 id="hm-h-season">시즌 한눈에</h3><p class="hm-empty">시즌 기록을 불러오지 못했어요.</p></section>`;
        }
        const f = rv.final;
        const lines = (rv.summary || []).slice(0, 2).map((s) => `<li>${ttEsc(s)}</li>`).join("");
        return `<section class="hm-card" aria-labelledby="hm-h-season"><h3 id="hm-h-season">${ttEsc(rv.year)} 시즌 한눈에 <span class="hm-chip">${rv.in_progress ? "진행 중" : "시즌 종료"}</span></h3>
            <div class="hm-stats"><div><small>순위</small><b>${ttEsc(f.rank)}<i>/${ttEsc(f.n_teams)}</i></b></div>
              <div><small>승점</small><b>${ttEsc(f.pts)}</b></div>
              <div><small>승·무·패</small><b>${ttEsc(f.w)}·${ttEsc(f.d)}·${ttEsc(f.l)}</b></div>
              <div><small>득·실</small><b>${ttEsc(f.gf)}·${ttEsc(f.ga)}</b></div></div>
            ${lines ? `<ul class="hm-sum">${lines}</ul>` : ""}
            <div class="hm-cta"><button type="button" class="hm-btn" data-hm-go="review">시즌 리뷰 보기</button>
              <button type="button" class="hm-btn hm-btn-ghost" data-hm-go="recruit">영입 추천 보기</button></div></section>`;
    }

    function cardNews(team, news) {
        const head = `<h3 id="hm-h-news">최근 이적 소식 <span class="hm-muted">· 14일</span></h3>`;
        const cl = news && news.clusters ? news.clusters.slice(0, 4) : [];
        if (!cl.length) {
            return `<section class="hm-card hm-wide" aria-labelledby="hm-h-news">${head}<p class="hm-empty">최근 2주 안에 ${ttEsc(team.short)} 이적 소식이 아직 없어요.</p>
                <button type="button" class="hm-link" data-hm-go="news">전체 이적시장 보기 →</button></section>`;
        }
        const rows = cl.map((c) => {
            const l = c.lead || {};
            const u = safeUrl(l.url);
            const t = ttEsc(l.title);
            const title = u ? `<a href="${ttEsc(u)}" target="_blank" rel="noopener noreferrer">${t}</a>` : t;
            const meta = [l.source, c.n_sources > 1 ? `${c.n_sources}개 언론 보도` : "", relTime(l.published_ts)].filter(Boolean).map(ttEsc).join(" · ");
            return `<li><span class="hm-kind hm-k-${ttEsc(l.kind || "etc")}">${ttEsc(kindLabel(l.kind))}</span><div><p class="hm-nt">${title}</p><p class="hm-muted">${meta}</p></div></li>`;
        }).join("");
        return `<section class="hm-card hm-wide" aria-labelledby="hm-h-news">${head}<ul class="hm-news">${rows}</ul>
            <p class="hm-note">언론 기사 제목 기준이며 확정 여부는 구단 발표로 확인하세요.</p>
            <button type="button" class="hm-link" data-hm-go="news">전체 이적시장 보기 →</button></section>`;
    }

    function load() {
        const el = $("ws-home");
        if (!el || !_teams) return;
        if (!_team || _picking) { el.innerHTML = `<div class="hm-wrap">${bannerHtml(_team)}${chooserHtml()}</div>`; return; }
        const team = _teams.find((t) => t.id === _team);
        if (!team) { _team = null; load(); return; }
        const id = ++_req, lg = team.league === "K1" ? "k1" : "k2";
        el.style.setProperty("--hm-accent", team.primary || "#3b82f6");
        el.innerHTML = `<div class="hm-wrap">${bannerHtml(team.id)}
            <header class="hm-head"><div class="hm-id">${emblem(team)}<div><h2>${ttEsc(team.name)}</h2><p class="hm-muted">${team.league === "K1" ? "K리그1" : "K리그2"} · ${_shared ? "공유받은 팀" : "내 팀"}</p></div></div>
              <div class="hm-acts">${_shared ? `<button type="button" class="hm-change hm-set" data-hm-save>내 팀으로 설정</button>` : ""}
              <button type="button" class="hm-change" data-hm-share>공유</button>
              <button type="button" class="hm-change" data-hm-change>팀 바꾸기</button></div></header>
            <div class="hm-cards" id="hm-cards">${skel(4)}</div></div>`;
        Promise.all([
            getJson(`/api/season-review?team=${encodeURIComponent(team.id)}`),
            getJson(`/api/${lg}/schedule`),
            getJson(`/api/transfer-news?team=${encodeURIComponent(team.id)}&days=14`),
        ]).then(async ([rv, sched, news]) => {
            if (id !== _req) return;
            const nextGame = sched && sched.next_by_team ? sched.next_by_team[team.id] : null;
            let pred = null, opp = null;
            if (nextGame) {
                opp = _teams.find((t) => t.id === (nextGame.is_home ? nextGame.away_id : nextGame.home_id)) || null;
                const m = await getJson(`/api/match-prediction?homeTeam=${encodeURIComponent(nextGame.home_id)}&awayTeam=${encodeURIComponent(nextGame.away_id)}`);
                pred = m && m.prediction;
                if (id !== _req) return;
            }
            const box = $("hm-cards");
            if (box) box.innerHTML = cardNext(team, nextGame, pred, rv && rv.year, opp) + cardSeason(team, rv) + cardNews(team, news);
        });
    }

    function go(mode) {
        const slug = _team;
        if (mode === "predict" || mode === "news" || mode === "tactics") { if (root.switchWorkspace) root.switchWorkspace(mode); return; }
        if (mode === "review") root.ttReviewWant = slug;
        if (mode === "recruit") root.ttRecruitWant = slug;
        if (root.switchWorkspace) root.switchWorkspace("team");
        const b = root.document.querySelector(`.ws-team-mode[data-tmode="${mode}"]`);
        if (b) b.click();
    }

    function toast(m) { if (root.showToast) root.showToast(m); }
    /** 팀별 공유 링크 — 모바일은 시스템 공유창, 아니면 클립보드 복사 */
    function share() {
        const team = _teams && _teams.find((t) => t.id === _team);
        if (!team) return;
        const url = `${root.location.origin}/?team=${encodeURIComponent(team.id)}`;
        const data = { title: `${team.name} — Today Tactics`, text: `${team.name} 다음 경기 예측 · 시즌 결산 · 이적 소식`, url };
        if (root.navigator.share) { root.navigator.share(data).catch(() => {}); return; }
        const done = () => toast("링크를 복사했어요");
        if (root.navigator.clipboard && root.navigator.clipboard.writeText) root.navigator.clipboard.writeText(url).then(done, () => toast(url));
        else toast(url);
    }

    function bind(el) {
        if (el._hmBound) return;
        el._hmBound = true;
        el.addEventListener("click", (e) => {
            const pick = e.target.closest("[data-hm-team]");
            if (pick) { _team = pick.dataset.hmTeam; _picking = false; _shared = false; store(_team); load(); return; }
            if (e.target.closest("[data-hm-save]")) { _shared = false; store(_team); load(); return; }
            if (e.target.closest("[data-hm-share]")) { share(); return; }
            if (e.target.closest("[data-hm-change]")) { _picking = true; load(); return; }
            const g = e.target.closest("[data-hm-go]");
            if (g) go(g.dataset.hmGo);
        });
    }

    root.ttHome = {
        show() {
            const el = $("ws-home");
            if (!el) return;
            bind(el);
            if (_teams) { load(); return; }
            el.innerHTML = `<div class="hm-wrap">${skel(3)}</div>`;
            Promise.all([getJson("/api/teams"), getJson("/api/teams?season=2027")]).then(([t, nx]) => {
                _diff = seasonDiff(t, nx);
                if (!Array.isArray(t)) { el.innerHTML = `<div class="hm-wrap"><p class="hm-empty" role="alert">팀 목록을 불러오지 못했어요. 잠시 후 다시 시도해 주세요.</p></div>`; return; }
                _teams = t.filter((x) => x.league === "K1" || x.league === "K2");
                const s = stored();
                _team = _teams.some((x) => x.id === s) ? s : null;
                // 공유 링크(?team=slug): 그 팀을 보여 준다. 저장된 내 팀이 없으면 그대로 내 팀으로, 있으면 '공유받은 팀'(덮어쓰지 않음)
                let q = ""; try { q = new URLSearchParams(root.location.search).get("team") || ""; } catch (e) { /* noop */ }
                if (q && _teams.some((x) => x.id === q)) {
                    if (!_team) { _team = q; store(q); }
                    else if (_team !== q) { _team = q; _shared = true; }
                }
                load();
            });
        },
    };
})(typeof window !== "undefined" ? window : null);
