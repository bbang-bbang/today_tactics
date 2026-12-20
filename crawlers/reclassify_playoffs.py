# -*- coding: utf-8 -*-
"""
K2 플레이오프·승강 플레이오프 경기를 K1 리그(tournament_id=410)에서 분리 (멱등, update_data STEP 26).

배경(2026-11-03 발견): SofaScore는 K2 PO·승강 PO를 K리그1 대회(410) 안의 경기로 내려준다.
그대로 두면 K2 팀이 K1 순위·팀 분석·리그 랭킹·패스 허브 등 410 기준 집계에 섞인다
(2025: 부천-성남 PO 1건 + 승강 PO 4건). main.py 는 123곳에서 tournament_id 로 리그를 나누므로
엔드포인트를 고치는 대신 이 경기들의 tournament_id 를 PLAYOFF_TID 로 옮긴다(삭제 아님 —
선수 경기 목록 등 대회 무관 화면에는 그대로 남음).

판정(시즌=현지 연도 단위):
  - 그 시즌 410 경기 수가 리그 최다 팀의 25% 미만인 팀 = '외부 팀'(K2 소속으로 PO에만 나온 팀)
  - 외부 팀이 홈/원정에 있는 410 경기 = PO
  - 시즌 최다 경기 수가 MIN_SEASON_GAMES 미만이면(시즌 초) 판정하지 않음 → 개막 직후 오분류 방지
여러 크롤러가 events 를 INSERT OR REPLACE 하므로 매 업데이트마다 다시 적용해야 한다.

사용: python crawlers/reclassify_playoffs.py          # dry-run (변경 없음)
      python crawlers/reclassify_playoffs.py --apply  # 적용
"""
import argparse
import os
import sqlite3
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "players.db")
K1_TID = 410
PLAYOFF_TID = 9410          # 합성 ID — 'K리그 PO(K2 PO·승강 PO)'. SofaScore 대회 ID와 겹치지 않는 값
VISITOR_RATIO = 0.25        # 리그 최다 경기 수 대비 이 비율 미만이면 외부 팀
MIN_SEASON_GAMES = 20       # 시즌 최다 경기 수가 이보다 적으면 판정 보류
MIN_ROUND_SIZE = 6          # K2 PO 판정: 정규 라운드 경기 수(중앙값)가 이보다 작으면 라운드 데이터를 믿지 않음


def find_playoffs(conn):
    """→ [(event_id, year, home_id, away_id, home_name, away_name, date)] PO로 판정된 410 경기."""
    rows = conn.execute("""
        SELECT id, strftime('%Y', datetime(date_ts,'unixepoch','localtime')) AS yr,
               home_team_id, away_team_id, home_team_name, away_team_name,
               date(date_ts,'unixepoch','localtime')
        FROM events WHERE tournament_id = ? AND date_ts IS NOT NULL
    """, (K1_TID,)).fetchall()
    by_year = {}
    for r in rows:
        by_year.setdefault(r[1], []).append(r)
    out = []
    for yr, evs in sorted(by_year.items()):
        cnt = {}
        for _id, _y, h, a, *_ in evs:
            cnt[h] = cnt.get(h, 0) + 1
            cnt[a] = cnt.get(a, 0) + 1
        top = max(cnt.values()) if cnt else 0
        if top < MIN_SEASON_GAMES:
            print(f"  {yr}: 최다 경기 {top} < {MIN_SEASON_GAMES} — 시즌 초/표본 부족으로 판정 보류")
            continue
        visitors = {t for t, n in cnt.items() if n < top * VISITOR_RATIO}
        hits = [r for r in evs if r[2] in visitors or r[3] in visitors]
        vnames = sorted({(r[4] if r[2] in visitors else r[5]) or "?" for r in hits})
        print(f"  {yr}: 최다 경기 {top}, 외부 팀 {len(visitors)}({', '.join(vnames) or '-'}) → PO {len(hits)}건")
        out.extend(hits)
    return out


K2_TID = 777


def find_k2_playoffs(conn):
    """→ [(event_id, year, home_id, away_id, home_name, away_name, date)] K2(777) 안의 준PO·PO(승격 PO) 경기.

    2026-12-20 발견: 승강 PO는 410 으로 내려오지만 K2 준PO·PO 는 정규 리그(777)·round 35~36 으로 내려온다 → K2 순위·시즌 리뷰에 섞임.
    판정(시즌별): 라운드당 경기 수의 중앙값(정규 라운드 크기)보다 절반 미만인 라운드가 '마지막 꽉 찬 라운드' 뒤에 있으면 PO.
    안전장치: 공식 일정(kleague_schedule)에 PO 외 미종료 경기가 남은 시즌(= 시즌 중)은 판정 보류 — 덜 만들어진 다음 라운드를 오인하지 않게.
    """
    rows = conn.execute("""
        SELECT id, strftime('%Y', datetime(date_ts,'unixepoch','localtime')) AS yr, round, home_team_id, away_team_id,
               home_team_name, away_team_name, date(date_ts,'unixepoch','localtime'), home_score
        FROM events WHERE tournament_id = ? AND date_ts IS NOT NULL AND round IS NOT NULL
    """, (K2_TID,)).fetchall()
    by_year = {}
    for r in rows:
        by_year.setdefault(r[1], []).append(r)
    out = []
    for yr, evs in sorted(by_year.items()):
        cnt = {}
        for r in evs:
            cnt[r[2]] = cnt.get(r[2], 0) + 1
        size = sorted(cnt.values())[len(cnt) // 2]
        if size < MIN_ROUND_SIZE:      # 라운드 정보가 불규칙한 과거 시즌(예: 2023 K2 라운드당 3경기)은 판정하지 않음
            continue
        last_full = max((rd for rd, n in cnt.items() if n >= size), default=0)
        po_rounds = {rd for rd, n in cnt.items() if rd > last_full and n * 2 < size}
        if not po_rounds:
            continue
        hits = [r for r in evs if r[2] in po_rounds]
        try:
            sched_open = conn.execute("SELECT COUNT(*) FROM kleague_schedule WHERE year=? AND league_id=2 AND meet_seq=2 AND IFNULL(end_yn,'N')!='Y'",
                                      (int(yr),)).fetchone()[0]
        except sqlite3.Error:
            sched_open = None
        po_open = sum(1 for r in hits if r[8] is None)
        if sched_open is None or sched_open > po_open:
            print(f"  K2 {yr}: 정규 일정이 아직 끝나지 않음(미종료 {sched_open} > PO 미종료 {po_open}) — 판정 보류")
            continue
        print(f"  K2 {yr}: 정규 {last_full}라운드(라운드당 {size}경기) 뒤 부분 라운드 {sorted(po_rounds)} → PO {len(hits)}건")
        out.extend((r[0], r[1], r[3], r[4], r[5], r[6], r[7]) for r in hits)
    return out


def main():
    ap = argparse.ArgumentParser(description="K2 PO·승강 PO를 K1(410)에서, K2 준PO·PO를 K2(777)에서 분리")
    ap.add_argument("--apply", action="store_true", help="실제로 tournament_id 변경 (기본 dry-run)")
    args = ap.parse_args()

    if not os.path.exists(DB_PATH):
        print("[skip] players.db 없음")
        return 0
    conn = sqlite3.connect(DB_PATH)
    try:
        print(f"## K1(410) 안의 PO 경기 판정 — {'APPLY' if args.apply else 'DRY-RUN'}")
        hits = [(*h, K1_TID) for h in find_playoffs(conn)]
        print(f"## K2({K2_TID}) 안의 준PO·PO 판정")
        hits += [(*h, K2_TID) for h in find_k2_playoffs(conn)]
        for eid, yr, _h, _a, hn, an, d, src in hits:
            print(f"    {eid}  {d}  {hn} vs {an}  ({src})")
        if not hits:
            print("[ok] 분리할 경기 없음")
            return 0
        if not args.apply:
            print(f"[dry-run] {len(hits)}건을 tournament_id → {PLAYOFF_TID}로 옮길 예정 (--apply 로 적용)")
            return 0
        ids = [h[0] for h in hits]
        with conn:   # 단일 트랜잭션
            conn.executemany("UPDATE events SET tournament_id = ? WHERE id = ? AND tournament_id = ?",
                             [(PLAYOFF_TID, h[0], h[7]) for h in hits])
        left = sum(conn.execute("SELECT COUNT(*) FROM events WHERE tournament_id IN (?, ?) AND id = ?",
                                (K1_TID, K2_TID, i)).fetchone()[0] for i in ids)
        moved = conn.execute("SELECT COUNT(*) FROM events WHERE tournament_id = ?", (PLAYOFF_TID,)).fetchone()[0]
        print(f"[ok] {len(ids)}건 이동 · 410 잔여 {left}건 · {PLAYOFF_TID} 누적 {moved}건")
        return 0 if left == 0 else 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
