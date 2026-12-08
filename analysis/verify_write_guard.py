#!/usr/bin/env python3
"""쓰기 API 관리자 비밀번호 보호 검증 (Flask test client — 거부되는 요청만 보내 파일을 쓰지 않음).
실행: python analysis/verify_write_guard.py"""
import os
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DISABLE_SCHEDULER"] = "1"
os.environ.pop("ADMIN_PASSWORD", None)
os.environ["UPDATE_SECRET"] = "verify-update-secret"
import main  # noqa: E402

fails = 0


def check(label, got, want):
    global fails
    ok = got == want
    fails += not ok
    print("PASS" if ok else "FAIL", label, "" if ok else f"got={got!r} want={want!r}")


c = main.app.test_client()
EXT = {"X-Forwarded-For": "203.0.113.5"}          # nginx 를 거친 외부 요청
BAD = {"name": "<x>"}                             # 인증을 통과해도 400 (저장 안 됨)
tmp = tempfile.mkdtemp()
main.ADMIN_PASSWORD_FILE = os.path.join(tmp, "pw")

calls = [("post", "/api/saves"), ("put", "/api/saves/nope"), ("delete", "/api/saves/nope"), ("post", "/api/squads"),
         ("delete", "/api/squads/nope"), ("post", "/api/player-status"), ("delete", "/api/player-status/nope")]
check("비밀번호 미설정 → 외부 쓰기 전부 403",
      [getattr(c, m)(u, json=BAD, headers=EXT).status_code for m, u in calls], [403] * len(calls))
check("로컬 직접 호출은 허용", c.post("/api/saves", json=BAD).status_code, 400)
check("조회는 공개", c.get("/api/saves", headers=EXT).status_code, 200)

with open(main.ADMIN_PASSWORD_FILE, "w", encoding="utf-8") as f:
    f.write("correct-horse-battery\n")
r = c.post("/api/saves", json=BAD, headers=EXT)
check("비밀번호 없이 → 401 admin_required", (r.status_code, r.get_json()["error"]), (401, "admin_required"))
check("틀린 비밀번호 → 401", c.post("/api/saves", json=BAD, headers={**EXT, "X-Admin-Password": "wrong"}).status_code, 401)
check("맞는 비밀번호 → 통과(본문 검증 400)",
      c.post("/api/saves", json=BAD, headers={**EXT, "X-Admin-Password": "correct-horse-battery"}).status_code, 400)
check("비ASCII 입력에도 500 없음", c.post("/api/saves", json=BAD, headers={**EXT, "X-Admin-Password": "é"}).status_code, 401)
with open(main.ADMIN_PASSWORD_FILE, "w", encoding="utf-8") as f:
    f.write("short")
check("8자 미만 비밀번호 파일은 무효", c.post("/api/saves", json=BAD, headers={**EXT, "X-Admin-Password": "short"}).status_code, 403)

check("갱신 비밀값을 주소로는 안 받음", (c.post("/api/trigger-update?secret=verify-update-secret", headers=EXT).status_code,
                          c.get("/api/cache-invalidate?secret=verify-update-secret", headers=EXT).status_code), (403, 403))
check("로그아웃은 POST 만", (c.get("/auth/logout").status_code, c.post("/auth/logout").status_code), (405, 302))
print(f"\n{'OK' if not fails else 'FAIL'} — 실패 {fails}건")
sys.exit(1 if fails else 0)
