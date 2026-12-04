#!/usr/bin/env python3
"""이적 소식 분류·팀/선수 연결 검증 (읽기 전용, 합성 데이터, 2026-12-05). 실행: python analysis/verify_transfer_news.py"""
import os
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from transfer_news import (classify, teams_in, match_player, strip_source, parse_pubdate, safe_url,  # noqa: E402
                           group_sources, cluster)

fails = 0


def check(label, got, want):
    global fails
    ok = got == want
    fails += not ok
    print("PASS" if ok else "FAIL", label, "" if ok else f"got={got!r} want={want!r}")


# 분류
check("오피셜", classify("[오피셜] 수원삼성, 국가대표 출신 MF 김철수 영입"), "official")
check("입단", classify("김철수, 전북현대 입단…등번호 10번"), "official")
check("루머(관심+영입)", classify("FC서울, 브라질 공격수 영입 관심"), "rumor")
check("루머(이적설)", classify("울산HD 이적설 김철수, 거취는?"), "rumor")
check("재계약 우선", classify("[오피셜] 포항, 주장 김철수와 재계약"), "renewal")
check("이적 단어 없는 '유력'은 제외", classify("수원삼성 승격 유력"), None)
check("이적 무관 기사 제외", classify("수원삼성, 홈 최종전서 K리그2 우승 확정"), None)
check("기타 이적 소식", classify("대구FC 이적시장 결산"), "etc")
# 실측(12/5 구글 뉴스): '[오피셜]' 말머리가 수상 기사에도 붙음 → 이적 단어 없으면 오피셜 아님, 수상류는 제외
check("수상 오피셜 제외", classify("[오피셜] FC서울 손정범, 10월 K리그 '이달의 영플레이어 상' 수상"), None)
check("MVP 오피셜 제외", classify("[오피셜] 강원 FC 라운드 '베스트 11' 4명 배출… 최병찬은 MVP"), None)
check("오피셜 + 복귀(이적 단어 없음) 제외", classify("[오피셜] 광주FC, '국가대표 MF' 박태준까지 돌아왔다"), None)
check("오피셜 + 영입은 오피셜", classify("[오피셜] 광주FC, 국가대표 MF 박태준 영입"), "official")
check("대표팀 합류 제외", classify("[오피셜] 김민수, U-21 대표팀 합류 불발… 수원 삼성 김결 대체 발탁"), None)
check("연장계약 = 재계약", classify("[오피셜] 대구FC, 김형진과 2028년까지 연장계약 체결"), "renewal")
check("우선지명 영입은 기타(확정이지만 말머리 없음)", classify("FC서울, 오산고 우선지명 3명 영입"), "etc")

# 팀 연결 — 겹치는 이름 구분
check("수원FC ≠ 수원삼성", teams_in("수원FC, 외국인 공격수 영입"), ["suwon_fc"])
check("수원삼성", teams_in("수원삼성, 김철수 영입"), ["suwon"])
check("두 팀", sorted(teams_in("전북현대 김철수, FC서울 이적 임박")), ["fcseoul", "jeonbuk"])
check("팀 없음", teams_in("K리그 이적시장 개막"), [])

# 선수 연결 — 단어 경계·조사 허용·2글자 이름 오연결 방지
ps = [(1, "김철수"), (2, "야고"), (3, "이적"), (4, "박철")]
check("조사 붙은 이름", match_player("김철수가 수원삼성 유니폼 입는다", ps), 1)
check("2글자 외국인 이름(쉼표 경계)", match_player("울산HD, 야고 재계약", ps), 2)
check("단어 일부는 아님('이적설' 안의 '이적')", match_player("포항 공격수 이적설", ps), None)
check("다른 이름의 일부는 아님('박철수')", match_player("박철수 영입", [(4, "박철")]), None)
check("둘 다 있으면 긴 이름", match_player("김철수·야고 영입", ps), 1)

# 기타
check("언론사 꼬리 제거", strip_source("수원삼성, 김철수 영입 - 스포츠서울", "스포츠서울"), "수원삼성, 김철수 영입")
check("날짜 파싱", parse_pubdate("Sat, 21 Nov 2026 07:00:00 GMT"), 1795244400)
check("잘못된 날짜", parse_pubdate("nope"), None)
check("http 링크만", (safe_url("https://news.google.com/x"), safe_url("javascript:alert(1)"), safe_url("https://a b")), ("https://news.google.com/x", None, None))

items = [
    {"team_slug": "suwon", "player_id": 1, "source": "A", "published_ts": 0},
    {"team_slug": "suwon", "player_id": 1, "source": "B", "published_ts": 86400 * 2},
    {"team_slug": "suwon", "player_id": 1, "source": "A", "published_ts": 86400 * 3},
    {"team_slug": "suwon", "player_id": 1, "source": "C", "published_ts": 86400 * 30},   # 창 밖
    {"team_slug": "suwon", "player_id": None, "source": "D", "published_ts": 0},
]
group_sources(items)
check("7일 안 서로 다른 언론사 수", [x["n_sources"] for x in items], [2, 2, 2, 1, 1])

print(f"\n{'OK' if not fails else 'FAIL'} — 실패 {fails}건")
sys.exit(1 if fails else 0)
