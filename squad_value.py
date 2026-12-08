"""스쿼드 시장가치 vs 성적 (2026-11-25) — K리그·해외 리그 공통.

시장가치 = Transfermarkt 추정치(transfermarkt.db, 기준일 2025-06 이후 값만 — main._tm_values).
값 있는 선수가 MIN_VALUED 명 미만인 팀은 '추정 불가' — 순위·차이·기대 성적에서 제외.
그런 팀이 절반을 넘는 리그는 전 팀을 '추정 불가'로 둔다.
가치 순위·실제 순위는 추정 가능한 팀끼리, 차이 = 가치 순위 − 실제 순위 (+ 면 몸값보다 성적이 좋음).
기대 승점(2026-12-08) = 리그 안에서 경기당 승점 ~ log(스쿼드 가치) 직선 회귀 × 치른 경기 수.
기대 순위 = 그 경기당 승점이면 실제 순위표의 몇 위인가.
"""
import math

MIN_VALUED = 15   # 선발 11 + 교체 몇 명
MIN_FIT = 6       # 회귀에 필요한 최소 팀 수


def _fit(pts):
    """[(x, y)] → (기울기, 절편, 상관계수). x 나 y 가 모두 같으면 기울기·r 은 0."""
    n = len(pts)
    mx, my = sum(x for x, _ in pts) / n, sum(y for _, y in pts) / n
    sxx = sum((x - mx) ** 2 for x, _ in pts)
    syy = sum((y - my) ** 2 for _, y in pts)
    sxy = sum((x - mx) * (y - my) for x, y in pts)
    b = sxy / sxx if sxx else 0.0
    r = sxy / math.sqrt(sxx * syy) if sxx and syy else 0.0
    return b, my - b * mx, r


def squad_value_table(teams, players, min_valued=MIN_VALUED):
    """teams = [{team_id, name, rank, pts, played}] (실제 순위), players = [(team_id, market_value 또는 None)] — 연결된 선수.
    반환: 실제 순위 순 리스트 (입력 + value, n_linked, n_valued, reliable, value_rank, diff, value_per_pt_m,
    value_per_player, vs_avg, exp_pts, over_pts, exp_rank, fit_r)."""
    agg = {}
    for tid, v in players:
        a = agg.setdefault(tid, [0, 0, 0])      # 합계, 연결 수, 값 있는 수
        a[1] += 1
        if v:
            a[0] += v
            a[2] += 1
    rows = []
    for t in teams:
        a = agg.get(t["team_id"], [0, 0, 0])
        rows.append({**t, "value": a[0] if a[2] else None, "n_linked": a[1], "n_valued": a[2],
                     "reliable": a[2] >= min_valued})
    rows.sort(key=lambda r: (r.get("rank") is None, r.get("rank") or 0))
    ok = [r for r in rows if r["reliable"]]
    if len(ok) * 2 < len(rows):             # 일부 팀만으로 만든 비교는 리그 전체를 대표하지 못함
        for r in rows:
            r["reliable"] = False
        ok = []
    vr = {r["team_id"]: i + 1 for i, r in enumerate(sorted(ok, key=lambda r: -r["value"]))}
    ar = {r["team_id"]: i + 1 for i, r in enumerate(r for r in ok if r.get("rank"))}
    avg = sum(r["value"] for r in ok) / len(ok) if ok else None
    fit_rows = [r for r in ok if r.get("played") and r.get("pts") is not None]
    fit = _fit([(math.log(r["value"]), r["pts"] / r["played"]) for r in fit_rows]) if len(fit_rows) >= MIN_FIT else None
    ppg = [t["pts"] / t["played"] for t in teams if t.get("played") and t.get("pts") is not None]
    for r in rows:
        tid, good = r["team_id"], r["reliable"]
        r["value_rank"] = vr.get(tid)
        r["diff"] = vr[tid] - ar[tid] if good and tid in ar else None
        r["value_per_pt_m"] = round(r["value"] / 1e6 / r["pts"], 2) if good and r.get("pts") else None
        r["value_per_player"] = round(r["value"] / r["n_valued"]) if r["value"] else None
        r["vs_avg"] = round(r["value"] / avg, 2) if good and avg else None
        r["exp_pts"] = r["over_pts"] = r["exp_rank"] = r["fit_r"] = None
        if fit and good and r.get("played") and r.get("pts") is not None:
            e = fit[1] + fit[0] * math.log(r["value"])
            r["exp_pts"] = round(e * r["played"], 1)
            r["over_pts"] = round(r["pts"] - e * r["played"], 1)
            r["exp_rank"] = min(len(ppg), 1 + sum(1 for p in ppg if p > e + 1e-9))
            r["fit_r"] = round(fit[2], 2)
    return rows
