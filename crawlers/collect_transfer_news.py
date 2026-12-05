#!/usr/bin/env python3
"""
이적시장 소식(찌라시·오피셜) 수집 — 구글 뉴스 RSS 검색 → transfer_news.db (2026-12-05).

- 저장하는 것: 기사 제목·언론사·발행 시각·링크·분류(오피셜/루머/재계약/기타)·팀·연결 선수. 본문은 받지도 저장하지도 않음.
- players.db 는 읽기만(선수 한글 이름 → 선수 연결). 결과는 별도 transfer_news.db (gitignored, *.db).
- 출처는 FETCHERS 로 분리 — 네이버 뉴스 검색 API 등은 같은 형식(dict 목록)을 돌려주는 함수만 추가하면 됨.
- 팀당 요청 1회(검색어 = 팀 대표 별칭 + 이적 키워드, 최근 N일) + 리그 단위 4회('K리그'·'K리그1'·'K리그2'·'프로축구'),
  요청 사이 1.5초 쉼, 응답 2MB 상한·DOCTYPE 거부.

사용:
  python crawlers/collect_transfer_news.py                 # dry-run: 팀별 건수·분류만 출력
  python crawlers/collect_transfer_news.py --apply         # transfer_news.db 에 저장(같은 기사·팀은 갱신)
  python crawlers/collect_transfer_news.py --team suwon    # 한 팀만
"""
import argparse
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from transfer_news import (TEAM_ALIASES, classify, teams_in, match_player, strip_source,  # noqa: E402
                           parse_pubdate, safe_url, now_ts)

PLAYERS_DB = ROOT / "players.db"
OUT_DB = ROOT / "transfer_news.db"
MAX_BYTES = 2 * 1024 * 1024
UA = "Mozilla/5.0 (compatible; TodayTacticsNewsBot/1.0)"
GN_URL = "https://news.google.com/rss/search?q={q}&hl=ko&gl=KR&ceid=KR:ko"

SCHEMA = """
CREATE TABLE IF NOT EXISTS news (
    guid         TEXT NOT NULL,
    team_slug    TEXT NOT NULL,
    title        TEXT NOT NULL,
    source       TEXT,
    url          TEXT NOT NULL,
    published_ts INTEGER,
    kind         TEXT NOT NULL,          -- official | rumor | renewal | departure | etc
    player_id    INTEGER,                -- players.db players.id (제목에 이름이 있을 때만)
    provider     TEXT NOT NULL,          -- google_news
    fetched_ts   INTEGER NOT NULL,
    PRIMARY KEY (guid, team_slug)
);
CREATE INDEX IF NOT EXISTS idx_news_team_ts ON news(team_slug, published_ts);
"""


def fetch_google_news(alias, days):
    """구글 뉴스 RSS 검색 → [{guid, title, source, url, published_ts}]."""
    q = f'"{alias}" (영입 OR 이적 OR 오피셜 OR 재계약 OR 임대 OR 입단) when:{int(days)}d'
    req = urllib.request.Request(GN_URL.format(q=urllib.parse.quote(q)), headers={"User-Agent": UA})
    for attempt in range(2):            # 429(요청 과다)면 30초 쉬고 한 번만 재시도
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read(MAX_BYTES + 1)
            break
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt:
                raise
            time.sleep(30)
    if len(raw) > MAX_BYTES:
        raise ValueError("응답이 너무 큼")
    if b"<!DOCTYPE" in raw[:2048].upper() or b"<!ENTITY" in raw:
        raise ValueError("DOCTYPE/ENTITY 포함 응답 거부")
    root = ET.fromstring(raw)
    out = []
    for it in root.iter("item"):
        src_el = it.find("source")
        source = (src_el.text or "").strip() if src_el is not None else ""
        title = strip_source((it.findtext("title") or "").strip(), source)
        url = safe_url(it.findtext("link"))
        guid = (it.findtext("guid") or url or "").strip()
        if not title or not url or not guid:
            continue
        out.append({"guid": guid[:500], "title": title[:300], "source": source[:80] or None, "url": url[:1000],
                    "published_ts": parse_pubdate(it.findtext("pubDate"))})
    return out


FETCHERS = {"google_news": fetch_google_news}
# 리그 단위 검색어 (fetch 가 따옴표로 묶음 — 한 단어만)
LEAGUE_QUERIES = ("K리그", "K리그1", "K리그2", "프로축구")


def load_players():
    """K리그 팀별 선수 [(id, name_ko)] — players.team_id(sofascore) 기준. 읽기 전용."""
    import re
    src = (ROOT / "main.py").read_text(encoding="utf-8")
    ss = {m.group(1): int(m.group(2)) for m in re.finditer(r'\{"id": "([a-z_0-9]+)",\s*"sofascore_id": (\d+)', src)}
    out = {slug: [] for slug in TEAM_ALIASES}
    if not PLAYERS_DB.exists():
        return out
    conn = sqlite3.connect(f"file:{PLAYERS_DB}?mode=ro", uri=True)
    try:
        inv = {v: k for k, v in ss.items() if k in TEAM_ALIASES}
        ph = ",".join("?" * len(inv))
        for pid, tid, nm in conn.execute(
                "SELECT id, team_id, name_ko FROM players WHERE name_ko IS NOT NULL AND name_ko != '' AND team_id IN (" + ph + ")",
                list(inv)):
            out[inv[tid]].append((pid, nm.strip()))
    finally:
        conn.close()
    return out


def collect(slugs, days, provider="google_news", sleep=1.5, league_queries=True):
    """팀별 검색 → 분류·팀 확인·선수 연결된 행 목록과 팀별 통계."""
    players = load_players()
    fetch = FETCHERS[provider]
    rows, stats = {}, {}
    for i, slug in enumerate(slugs):
        if i:
            time.sleep(sleep)
        try:
            items = fetch(TEAM_ALIASES[slug][0], days)
        except Exception as e:          # 한 팀 실패가 전체를 막지 않게
            stats[slug] = {"error": str(e)[:120]}
            print(f"  [{slug}] 실패: {e}")
            continue
        st = {"fetched": len(items), "kept": 0, "official": 0, "rumor": 0, "renewal": 0, "departure": 0, "etc": 0}
        for it in items:
            kind = classify(it["title"])
            if not kind:
                continue
            # 검색한 팀이 아니어도 제목에 정식 별칭이 있으면 그 팀 소식으로도 저장 · 짧은 지역명은 검색한 팀만
            for team in teams_in(it["title"], searched=slug):
                key = (it["guid"], team)
                if key in rows:
                    continue
                rows[key] = {**it, "team_slug": team, "kind": kind, "provider": provider,
                             "player_id": match_player(it["title"], players.get(team, []))}
                if team == slug:
                    st["kept"] += 1
                    st[kind] += 1
        stats[slug] = st
        print(f"  [{slug}] 받음 {st['fetched']} · 저장 대상 {st['kept']} (오피셜 {st['official']} · 루머 {st['rumor']} · 재계약 {st['renewal']} · 결별 {st['departure']} · 기타 {st['etc']})")
    # 리그 단위 검색 — 팀 검색(최신 50~60건 한도)에서 빠진 기사 보완. 'K리그' 기사라 짧은 지역명을 넓게 씀(teams_in broad)
    if league_queries:
        for q in LEAGUE_QUERIES:
            time.sleep(sleep)
            try:
                items = fetch(q, days)
            except Exception as e:
                stats["q:" + q] = {"error": str(e)[:120]}
                print(f"  [리그 '{q}'] 실패: {e}")
                continue
            added = 0
            for it in items:
                kind = classify(it["title"])
                if not kind:
                    continue
                for team in teams_in(it["title"], broad=True):
                    key = (it["guid"], team)
                    if key in rows:
                        continue
                    rows[key] = {**it, "team_slug": team, "kind": kind, "provider": provider,
                                 "player_id": match_player(it["title"], players.get(team, []))}
                    added += 1
            stats["q:" + q] = {"fetched": len(items), "added": added}
            print(f"  [리그 '{q}'] 받음 {len(items)} · 새로 연결 {added}")
    return list(rows.values()), stats


def save(rows, db=OUT_DB):
    conn = sqlite3.connect(db, timeout=60)
    try:
        conn.executescript(SCHEMA)
        ts = now_ts()
        conn.executemany("""INSERT INTO news (guid, team_slug, title, source, url, published_ts, kind, player_id, provider, fetched_ts)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(guid, team_slug) DO UPDATE SET title=excluded.title, source=excluded.source,
                              url=excluded.url, published_ts=excluded.published_ts, kind=excluded.kind,
                              player_id=excluded.player_id, fetched_ts=excluded.fetched_ts""",
                         [(r["guid"], r["team_slug"], r["title"], r["source"], r["url"], r["published_ts"], r["kind"],
                           r["player_id"], r["provider"], ts) for r in rows])
        conn.commit()
        return conn.execute("SELECT COUNT(*) FROM news").fetchone()[0]
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="transfer_news.db 에 저장 (없으면 dry-run)")
    ap.add_argument("--team", help="한 팀 slug 만 (예: suwon)")
    ap.add_argument("--days", type=int, default=30, help="최근 N일 기사 (기본 30)")
    args = ap.parse_args()
    if args.team and args.team not in TEAM_ALIASES:
        sys.exit(f"알 수 없는 팀: {args.team}")
    slugs = [args.team] if args.team else list(TEAM_ALIASES)
    days = max(1, min(args.days, 90))
    print(f"이적 소식 수집 — {len(slugs)}팀 · 최근 {days}일 · {'저장' if args.apply else 'dry-run'}")
    rows, stats = collect(slugs, days, league_queries=not args.team)
    errs = [s for s, v in stats.items() if "error" in v and not s.startswith("q:")]
    print(f"합계: 저장 대상 {len(rows)}행 (팀×기사) · 실패 팀 {len(errs)}{' ' + ', '.join(errs) if errs else ''}")
    if args.apply:
        total = save(rows)
        print(f"저장: {OUT_DB.name} 누적 {total}행")
    sys.exit(1 if errs and len(errs) == len(slugs) else 0)


if __name__ == "__main__":
    main()
