#!/usr/bin/env python3
"""팀 SofaScore ID 하드코딩 일관성 검증 (읽기 전용, 2026-12-20).
main.py TEAMS 가 기준 — 다른 .py 파일에 {"id": 슬러그, "sofascore_id": N} 형태로 복사된 값이 다르면 실패.
(경남 7641 vs 22020 오타로 name_ko·신체정보 백필이 몇 달간 건너뛰어졌던 사례의 재발 방지)
실행: python analysis/verify_team_ids.py
"""
import glob
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAT = re.compile(r'\{\s*"id":\s*"([a-z_0-9]+)",\s*"sofascore_id":\s*(\d+)')
ref = {m.group(1): int(m.group(2)) for m in PAT.finditer(open(os.path.join(ROOT, "main.py"), encoding="utf-8").read())}
fails = 0
for f in sorted(glob.glob(os.path.join(ROOT, "**", "*.py"), recursive=True)):
    rel = os.path.relpath(f, ROOT)
    if rel == "main.py" or rel.startswith(("venv", ".venv")):
        continue
    for m in PAT.finditer(open(f, encoding="utf-8", errors="ignore").read()):
        slug, i = m.group(1), int(m.group(2))
        if slug in ref and ref[slug] != i:
            fails += 1
            print(f"FAIL {rel}: {slug} = {i} (main.py {ref[slug]})")
print(f"main.py TEAMS {len(ref)}개 기준 — " + ("OK 불일치 0건" if not fails else f"불일치 {fails}건"))
sys.exit(1 if fails else 0)
