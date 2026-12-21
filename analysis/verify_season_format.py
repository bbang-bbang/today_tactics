"""시즌 형식(12팀 파이널 분리 ↔ 2027 14팀 39경기) 검증. 사용: python analysis/verify_season_format.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main  # noqa: E402

checks = []
def check(label, got, want):
    checks.append(got == want)
    print(("PASS" if got == want else "FAIL"), label, "" if got == want else f"got={got} want={want}")

def league(n, rounds):
    """n팀이 rounds 번씩 모든 상대와 1:0(번호가 작은 팀 승)."""
    pairs = [(a, b) for a in range(n) for b in range(a + 1, n)]
    return [(a, b, 1, 0) for _ in range(rounds) for a, b in pairs]

check("12팀 34경기 이상 = 파이널 A 6팀", main._k1_split_set(league(12, 4), list(range(12))), set(range(6)))
check("12팀 33경기 = 아직 분리 전", main._k1_split_set(league(12, 3), list(range(12))), None)
check("14팀 39경기(2027) = 분리 없음", main._k1_split_set(league(14, 3), list(range(14))), None)
check("강등 인원: 2026 형식", (main._relegation_slots("k1", 12), main._relegation_slots("k2", 17)), (2, 2))
check("강등 인원: 2027 규정 미정", (main._relegation_slots("k1", 14), main._relegation_slots("k2", 15)), (None, None))
print(f"{sum(checks)}/{len(checks)} PASS")
sys.exit(0 if all(checks) else 1)
