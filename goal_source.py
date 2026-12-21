"""득점 집계의 기준 = 경기 기록(goal_events, 최종 스코어와 일치 검증 · 공식 API 로 복구) — 2026-12-21.

SofaScore 선수 기록(match_player_stats)이 끊겨도 득점 순위가 갱신되도록 goal_events 를 직접 센다.
득점 기록이 한 건도 없는 경기만 선수 기록의 골로 채운다. 자책골 제외. 도움은 goal_events 에 없어 대상이 아니다.
검증: analysis/verify_goal_source.py"""


def goal_totals(conn, tids, year=None, team_ids=()):
    """{선수 id: (골, 이름)} — tids: 대회 id 목록(PO 는 넣지 않으면 제외), year: '2026'(None=전 시즌), team_ids: 득점 팀 제한(비면 전체)."""
    if not tids:
        return {}
    cond = "e.tournament_id IN (" + ",".join("?" * len(tids)) + ")"     # 자리표시자만 조립(값은 전부 바인딩)
    params = list(tids)
    if year:
        cond += " AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) = ?"
        params.append(str(year))
    team_ids = list(team_ids)
    team_cond = " WHERE s.team_id IN (" + ",".join("?" * len(team_ids)) + ")" if team_ids else ""
    sql = (
        "SELECT s.player_id, SUM(s.goals), COALESCE(MAX(p.name_ko), MAX(s.player_name), MAX(p.name)) FROM ("
        " SELECT g.player_id, g.player_name, CASE WHEN g.is_home=1 THEN e.home_team_id ELSE e.away_team_id END AS team_id,"
        "        1 AS goals"
        " FROM goal_events g JOIN events e ON e.id = g.event_id"
        " WHERE " + cond + " AND COALESCE(g.is_own_goal,0) = 0 AND g.player_id IS NOT NULL"
        " UNION ALL"
        " SELECT m.player_id, m.player_name, m.team_id, m.goals"
        " FROM match_player_stats m JOIN events e ON e.id = m.event_id"
        " WHERE " + cond + " AND m.goals > 0 AND NOT EXISTS (SELECT 1 FROM goal_events x WHERE x.event_id = m.event_id)"
        ") s LEFT JOIN players p ON p.id = s.player_id" + team_cond + " GROUP BY s.player_id"
    )
    args = params + params + team_ids
    return {pid: (goals, name) for pid, goals, name in conn.execute(sql, args)}


def goal_expr(alias):
    """선수 기록(match_player_stats) 행의 `alias.goals` 자리에 넣는 SQL 식 — goal_totals 와 같은 규칙.
    alias 는 코드에 고정된 테이블 별칭만(식별자가 아니면 거부)."""
    if not alias.isidentifier():
        raise ValueError(f"invalid alias: {alias}")
    return (f"(CASE WHEN EXISTS (SELECT 1 FROM goal_events gx WHERE gx.event_id = {alias}.event_id)"
            f" THEN (SELECT COUNT(*) FROM goal_events gx WHERE gx.event_id = {alias}.event_id"
            f" AND gx.player_id = {alias}.player_id AND COALESCE(gx.is_own_goal,0) = 0)"
            f" ELSE {alias}.goals END)")


def official_goal_diff(cur, where_sql, params):
    """공식 선수 기록(kleague_player_match)의 골에 더하면 경기 기록(goal_events)과 같아지는 차이
    {(event_id, 공식 선수ID): +n 또는 -n}.

    · 경기 기록이 없는 경기, SofaScore 선수와 연결(kleague_player_map)되지 않은 선수는 공식 값 그대로
    · 포털이 선수 상세를 공개하지 않은 경기(공식 행 0개)는 경기 기록 골을 그대로 더한다
    where_sql 은 호출부의 고정 문자열(events 별칭 e), 값은 params 로 바인딩."""
    ge = {(eid, kid): n for eid, kid, n in cur.execute(
        "SELECT g.event_id, mp.player_kid, COUNT(*) FROM goal_events g "
        "JOIN kleague_player_map mp ON mp.sofa_player_id = g.player_id JOIN events e ON e.id = g.event_id "
        "WHERE COALESCE(g.is_own_goal,0) = 0 AND " + where_sql + " GROUP BY g.event_id, mp.player_kid", params)}
    # 연결된 선수·득점 기록이 있는 경기는 집합으로 한 번에 — 행마다 하위 조회를 돌리면 운영에서 2초를 넘겼다
    mapped = {r[0] for r in cur.execute("SELECT player_kid FROM kleague_player_map WHERE sofa_player_id IS NOT NULL")}
    covered = {r[0] for r in cur.execute(
        "SELECT DISTINCT g.event_id FROM goal_events g JOIN events e ON e.id = g.event_id WHERE " + where_sql, params)}
    rows = cur.execute(
        "SELECT k.event_id, k.player_kid, COALESCE(k.goals, 0) FROM kleague_player_match k "
        "JOIN events e ON e.id = k.event_id WHERE " + where_sql, params).fetchall()
    out = {(eid, kid): ge.get((eid, kid), 0) - g for eid, kid, g in rows
           if eid in covered and kid in mapped and ge.get((eid, kid), 0) != g}
    unpublished = {r[0] for r in cur.execute(
        "SELECT e.id FROM events e WHERE " + where_sql + " AND e.home_score IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM kleague_event_map x WHERE x.sofa_event_id = e.id) "
        "AND NOT EXISTS (SELECT 1 FROM kleague_player_match k2 WHERE k2.event_id = e.id)", params)}
    out.update({key: n for key, n in ge.items() if key[0] in unpublished})
    return out
