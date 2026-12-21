"""goal_source.goal_totals 검증 — 메모리 DB. 사용: python analysis/verify_goal_source.py"""
import os
import sqlite3
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from goal_source import goal_totals, goal_expr, official_goal_diff  # noqa: E402

ts = lambda y: int(datetime(y, 6, 1).timestamp())
db = sqlite3.connect(":memory:")
db.executescript("""
CREATE TABLE events (id INTEGER, home_team_id INTEGER, away_team_id INTEGER, tournament_id INTEGER, date_ts INTEGER);
CREATE TABLE players (id INTEGER, name TEXT, name_ko TEXT);
CREATE TABLE goal_events (event_id INTEGER, player_id INTEGER, player_name TEXT, is_home INTEGER, is_own_goal INTEGER);
CREATE TABLE match_player_stats (event_id INTEGER, player_id INTEGER, player_name TEXT, team_id INTEGER, goals INTEGER);
""")
db.executemany("INSERT INTO events VALUES (?,?,?,?,?)", [
    (1, 10, 20, 410, ts(2026)),   # 득점 기록 있음
    (2, 20, 10, 410, ts(2026)),   # 득점 기록 없음 → 선수 기록으로 채움
    (3, 10, 20, 9410, ts(2026)),  # PO — 리그 집계 제외
    (4, 10, 20, 410, ts(2025)),   # 지난 시즌
    (5, 10, 20, 410, ts(2026)),   # 선수 기록 없음(SofaScore 중단) — 득점 기록만
])
db.executemany("INSERT INTO players VALUES (?,?,?)", [(1, "Kim", "김"), (2, "Lee", None)])
db.executemany("INSERT INTO goal_events VALUES (?,?,?,?,?)", [
    (1, 1, "K", 1, 0), (1, 1, "K", 1, 0), (1, 2, "L", 0, 0),
    (1, 2, "L", 0, 1),            # 자책골 제외
    (3, 1, "K", 1, 0), (4, 1, "K", 1, 0), (5, 1, "K", 1, 0),
])
db.executemany("INSERT INTO match_player_stats VALUES (?,?,?,?,?)", [
    (1, 1, "K", 10, 1),           # 득점 기록이 있는 경기 — 선수 기록 값(1)은 무시
    (2, 2, "L", 10, 3), (2, 1, "K", 10, 0),
])

checks = []
def check(label, got, want):
    checks.append(got == want)
    print(("PASS" if got == want else "FAIL"), label, "" if got == want else f"got={got} want={want}")

r = goal_totals(db, [410], "2026")
check("goal_events + 기록 없는 경기 폴백, 선수 기록 없는 경기 포함", {k: v[0] for k, v in r.items()}, {1: 3, 2: 4})
check("이름: name_ko 우선, 없으면 기록 이름", (r[1][1], r[2][1]), ("김", "L"))
check("팀 필터(원정 골은 원정팀)", {k: v[0] for k, v in goal_totals(db, [410], "2026", team_ids=[20]).items()}, {2: 1})
check("팀 필터(홈 팀 + 폴백)", {k: v[0] for k, v in goal_totals(db, [410], "2026", team_ids=[10]).items()}, {1: 3, 2: 3})
# 팀 목록 필터 — 승강 팀의 지난 시즌 골은 당시 리그(777)에 있으므로 대회는 둘 다, 팀은 현재 리그 목록으로
db.execute("INSERT INTO events VALUES (6, 30, 40, 777, ?)", (ts(2025),))
db.execute("INSERT INTO goal_events VALUES (6, 7, 'S', 1, 0)")
check("팀 목록 필터 + 두 대회", {k: v[0] for k, v in goal_totals(db, [410, 777], "2025", team_ids=[30, 10]).items()}, {1: 1, 7: 1})
check("빈 팀 목록 = 필터 없음", goal_totals(db, [410, 777], "2025", team_ids=())[7][0], 1)
check("연도 없음 = 전 시즌", goal_totals(db, [410])[1][0], 4)
check("대회 없음 = 빈 결과", goal_totals(db, [], "2026"), {})
# ── goal_expr: 선수 기록 행의 골 자리에 넣는 식 ──
rows = db.execute("SELECT m.event_id, m.player_id, " + goal_expr("m") + " FROM match_player_stats m ORDER BY 1, 2").fetchall()
check("goal_expr: 기록 있는 경기는 기록 값, 없으면 선수 기록 값", rows, [(1, 1, 2), (2, 1, 0), (2, 2, 3)])
try:
    goal_expr("m; DROP")
    check("goal_expr: 별칭 검증", "통과", "예외")
except ValueError:
    check("goal_expr: 별칭 검증", "예외", "예외")

# ── official_goal_diff: 공식 선수 기록에 더할 차이(음수 포함) ──
o = sqlite3.connect(":memory:")
o.executescript("""
CREATE TABLE events (id INTEGER, home_score INTEGER);
CREATE TABLE goal_events (event_id INTEGER, player_id INTEGER, is_own_goal INTEGER);
CREATE TABLE kleague_player_match (event_id INTEGER, player_kid TEXT, goals INTEGER);
CREATE TABLE kleague_player_map (player_kid TEXT, sofa_player_id INTEGER);
CREATE TABLE kleague_event_map (sofa_event_id INTEGER);
""")
o.executemany("INSERT INTO events VALUES (?,?)", [(1, 2), (2, 1), (3, 1)])
o.executemany("INSERT INTO kleague_player_map VALUES (?,?)", [("a", 1), ("b", 2)])
o.executemany("INSERT INTO kleague_event_map VALUES (?)", [(1,), (2,), (3,)])
o.executemany("INSERT INTO goal_events VALUES (?,?,?)", [(1, 1, 0), (1, 1, 0), (1, 2, 1), (3, 2, 0)])
o.executemany("INSERT INTO kleague_player_match VALUES (?,?,?)", [
    (1, "a", 1), (1, "b", 1), (1, "x", 1),   # a: 누락 +1, b: 자책골뿐 → -1, x: 매핑 없음 → 그대로
    (2, "a", 1),                              # 경기 기록이 없는 경기 → 공식 값 그대로
])                                            # 3: 공식 기록 미공개 → 경기 기록 골
check("official_goal_diff", official_goal_diff(o.cursor(), "e.id > ?", (0,)), {(1, "a"): 1, (1, "b"): -1, (3, "b"): 1})
print(f"{sum(checks)}/{len(checks)} PASS")
sys.exit(0 if all(checks) else 1)
