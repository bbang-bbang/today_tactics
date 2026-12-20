"""득점 3출처 대조(읽기 전용): 경기 기록(goal_events, 최종 스코어와 일치 검증) · SofaScore(match_player_stats) · 공식 원본(kleague_player_match).
사용: python analysis/compare_goal_sources.py [DB경로]   (운영은 서버에서: python3 - < 이 파일, 기본 경로 /opt/today_tactics/players.db)
2026-12-21 운영 결과: 총 골 K1 경기기록 565 · mps 564 · 공식 537 / K2 716 · 715 · 676 → 공식 원본은 추가시간 득점 등을 빠뜨려 약 5% 적다."""
import sys
import sqlite3
db=sqlite3.connect("file:%s?mode=ro" % (sys.argv[1] if len(sys.argv) > 1 else "/opt/today_tactics/players.db"),uri=True)
for lg,tid in (("K1",410),("K2",777)):
    Y=f"strftime('%Y',e.date_ts,'unixepoch')='2026' AND e.tournament_id={tid}"
    ge=dict(db.execute(f"SELECT g.player_id,COUNT(*) FROM goal_events g JOIN events e ON e.id=g.event_id WHERE {Y} AND COALESCE(g.is_own_goal,0)=0 AND g.player_id IS NOT NULL GROUP BY 1"))
    ms=dict(db.execute(f"SELECT m.player_id,SUM(m.goals) FROM match_player_stats m JOIN events e ON e.id=m.event_id WHERE {Y} GROUP BY 1"))
    of=dict(db.execute(f"SELECT p.sofa_player_id,SUM(k.goals) FROM kleague_player_match k JOIN events e ON e.id=k.event_id JOIN kleague_player_map p ON p.player_kid=k.player_kid WHERE {Y} GROUP BY 1"))
    nm=dict(db.execute("select id,coalesce(name_ko,name) from players"))
    top=sorted(ge,key=lambda p:-ge[p])[:12]
    print(f"== {lg}  (경기기록 | SofaScore mps | 공식)")
    bad=0
    for p in top:
        a,b,c=ge.get(p,0),ms.get(p) or 0,of.get(p) or 0
        flag="" if a==b==c else "  <-- 불일치"; bad+= (a!=b or a!=c)
        print(f"  {nm.get(p,p)[:10]:10s} {a:3d} | {b:3d} | {c:3d}{flag}")
    print("  경기기록 대비 상위12 불일치:",bad,"/12 | 총 골: 경기기록",sum(ge.values()),"mps",sum(v or 0 for v in ms.values()),"공식",sum(v or 0 for v in of.values()))
