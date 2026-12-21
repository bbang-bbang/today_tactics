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
