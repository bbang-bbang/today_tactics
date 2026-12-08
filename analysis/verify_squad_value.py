#!/usr/bin/env python3
"""스쿼드 시장가치 vs 성적 집계 검증 (순수 함수, 합성 데이터). 실행: python analysis/verify_squad_value.py"""
import os
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from squad_value import squad_value_table  # noqa: E402

fails = 0


def check(label, got, want):
    global fails
    ok = got == want
    fails += not ok
    print("PASS" if ok else "FAIL", label, "" if ok else f"got={got!r} want={want!r}")


teams = [{"team_id": 1, "name": "A", "rank": 1, "pts": 30, "played": 12},
         {"team_id": 2, "name": "B", "rank": 2, "pts": 25, "played": 12},
         {"team_id": 3, "name": "C", "rank": 3, "pts": 10, "played": 12}]
players = [(1, 1_000_000), (1, 2_000_000), (1, None),          # A: 3백만, 연결 3명 중 값 2명
           (2, 10_000_000), (2, 5_000_000),                   # B: 1500만
           (3, 20_000_000), (3, None), (3, None)]             # C: 2000만
rows = {r["team_id"]: r for r in squad_value_table(teams, players, min_valued=1)}
check("A 스쿼드 가치·값 있는 선수", (rows[1]["value"], rows[1]["n_valued"], rows[1]["n_linked"]), (3_000_000, 2, 3))
check("가치 순위(높은 순)", (rows[3]["value_rank"], rows[2]["value_rank"], rows[1]["value_rank"]), (1, 2, 3))
check("차이 = 가치 순위 − 실제 순위 (+면 몸값보다 잘함)", (rows[1]["diff"], rows[2]["diff"], rows[3]["diff"]), (2, 0, -2))
check("승점당 시장가치(€M)", rows[2]["value_per_pt_m"], 0.6)            # 1500만/25점
check("정렬 = 실제 순위", [r["team_id"] for r in squad_value_table(teams, players, min_valued=1)], [1, 2, 3])
empty = squad_value_table(teams, [(1, 5_000_000), (3, 1_000_000)], min_valued=1)
check("값 없는 팀 → value None·가치 순위 None", ({r["team_id"]: r["value"] for r in empty}[2], {r["team_id"]: r["value_rank"] for r in empty}[2]), (None, None))
check("값 있는 팀만 가치 순위", {r["team_id"]: r["value_rank"] for r in empty}[1], 1)
check("값 없는 팀은 차이 None", {r["team_id"]: r["diff"] for r in empty}[2], None)
# ── 몸값 기대 성적 · 절대 기준 · 추정 불가 (2026-12-08) ──
T = [{"team_id": i, "name": str(i), "rank": r, "pts": p, "played": 10}
     for i, r, p in ((1, 1, 25), (2, 3, 19), (3, 4, 16), (4, 5, 13), (5, 6, 10), (6, 2, 22), (7, 7, 5))]
val = {1: 32, 2: 16, 3: 8, 4: 4, 5: 2, 6: 2}      # 팀 6 만 몸값보다 훨씬 잘함
P = [(t, v * 1_000_000 // 2) for t, v in val.items() for _ in range(2)] + [(7, 99_000_000)]
R = {r["team_id"]: r for r in squad_value_table(T, P, min_valued=2)}
check("값 선수 부족 → 추정 불가", (R[7]["reliable"], R[7]["value_rank"], R[7]["diff"], R[7]["exp_rank"]), (False, None, None, None))
check("충분하면 reliable", R[1]["reliable"], True)
check("1인당 가치", R[1]["value_per_player"], 16_000_000)
check("리그 평균 대비 배율(평균 1066.7만)", R[1]["vs_avg"], 3.0)
check("기대보다 잘한 팀 +, 못한 팀 -", (R[6]["over_pts"] > 5, R[5]["over_pts"] < 0), (True, True))
check("초과 승점 = 승점 - 기대 승점", all(abs(R[i]["pts"] - R[i]["exp_pts"] - R[i]["over_pts"]) < 0.11 for i in range(1, 7)), True)
check("같은 몸값 → 같은 기대 순위", R[5]["exp_rank"], R[6]["exp_rank"])
check("비싼 팀이 기대 순위 높음", R[1]["exp_rank"] < R[5]["exp_rank"], True)
check("차이는 추정 가능한 팀끼리", R[6]["diff"], 3)   # 가치 5위(동률 앞), 실제 2위
check("6팀 미만 → 기대 성적 없음", [r["exp_pts"] for r in squad_value_table(T[:3], P, min_valued=2)], [None, None, None])
# 충분한 팀이 절반 미만이면 일부만으로 비교하지 않음 (챔피언십 8/24 사례)
T14 = T[:6] + [{"team_id": 100 + i, "name": "x", "rank": 8 + i, "pts": 3, "played": 10} for i in range(8)]
half = squad_value_table(T14, P, min_valued=2)
check("절반 미만 → 전 팀 비교 안 함", {(r["reliable"], r["value_rank"], r["exp_rank"], r["diff"], r["vs_avg"]) for r in half}, {(False, None, None, None, None)})
check("가치 합은 그대로", half[0]["value"], 32_000_000)
print(f"\n{'OK' if not fails else 'FAIL'} — 실패 {fails}건")
sys.exit(1 if fails else 0)
