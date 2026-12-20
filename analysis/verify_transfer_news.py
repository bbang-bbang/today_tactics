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
# 실측(12/5 운영 dry-run): 결별·작별 기사가 전부 빠지고, '재계약 않기로'가 재계약으로 잡힘
check("결별", classify("월드컵 무대 누빈 이기혁, 강원과 결별 수순…겨울 이적시장서 새 둥지 찾는다"), "departure")
check("재계약 않기로 = 결별", classify("김현석 울산 감독, 올 시즌 끝으로 지휘봉 내려놓는다…재계약 않기로"), "departure")
check("계약 연장하지 않기로 = 결별", classify("[오피셜] 김현석 감독, 한 시즌 만에 울산과 작별…계약 연장하지 않기로 상호 합의"), "departure")
check("떠난다", classify("'2026 최고의 한해' 보낸 이기혁, 올 시즌 끝나고 강원 떠난다...김병지 대표 \"100% 이적\""), "departure")
check("사령탑 후보 = 루머", classify("日 축구 역대 최다승 명장, 울산 HD 사령탑 후보로 부상"), "rumor")
check("재계약 추진 = 재계약(협상 단계)", classify("‘슈퍼 골리’ 송범근, 전북과 장기 재계약 추진…4년 이상"), "renewal")
check("원정 '떠나는'은 결별 아님", classify("대구 원정 떠나는 김해FC... ‘설기현호 첫 승 도전’"), None)
check("유니폼 입고 행사는 아님", classify("'유니폼 입고 그라운드로!' 용인FC, 어린이 맞춤형 ‘미르스타디움 키즈 투어’ 운영"), None)
check("후원계약 아님", classify("수원FC, 험멜코리아 후원계약 2028시즌까지 연장"), None)
check("이적 현황 페이지 아님", classify("화성 FC 이적 현황: 이적시장별 영입·방출 | All Football"), None)
check("동행 마무리 = 결별", classify("[오피셜] 또다시 사령탑 교체 카드 꺼내 들었다…경남FC, 배성재 감독과 동행 마무리 '후임 물색 절차 돌입'"), "departure")
# 실측(12/5 운영 소식판): 정정 공지·결산·전역·해외파 데뷔골이 섞임
check("정정 공지 제외", classify("충북청주 루이 퀸타 감독 재계약 협상 및 거취 관련 보도 정정 및 사실 확인"), None)
check("결산 제외", classify("[K리그 결산①] FC서울·수원 삼성, '실력파' 사령탑으로 동반 우승"), None)
check("군 전역 제외", classify("서울 이랜드, 군 전역 수비수 김민규 돌아왔다 '영입과 같은 효과'"), None)
check("해외파 데뷔골 제외", classify("‘18세’ 김예건, 즈베즈다 입단 10경기 만에 데뷔골"), None)
check("이적 후 첫 골 제외", classify("오른발로 '쾅'…김민수, 스코틀랜드 레인저스 이적 후 첫 골 폭발"), None)
check("이적 성사 = 오피셜", classify("[단독] ‘이정효 페르소나’ 정호연, 완전 이적 성사… 내년에도 수원 유니폼 입는다"), "official")
check("재계약 불가 = 결별", classify("파주 프런티어 FC, 파주시 재계약 불가 방침에 구단 운영 어려움"), "departure")
check("은퇴는 아님", classify("프로 통산 374경기 오재석, 6일 울산 HD전서 17년 현역 생활 마침표"), None)

# 팀 연결 — 겹치는 이름 구분
check("수원FC ≠ 수원삼성", teams_in("수원FC, 외국인 공격수 영입"), ["suwon_fc"])
check("수원삼성", teams_in("수원삼성, 김철수 영입"), ["suwon"])
check("두 팀", sorted(teams_in("전북현대 김철수, FC서울 이적 임박")), ["fcseoul", "jeonbuk"])
check("팀 없음", teams_in("K리그 이적시장 개막"), [])
# 짧은 지역명 — 그 팀으로 검색해 받은 기사에서만, 지역이 한 팀뿐인 구단만
check("짧은 이름(검색한 팀)", teams_in("[단독]'전 국대 MF' 강원 김동현, FA로 제주행", searched="gangwon"), ["gangwon"])
check("짧은 이름은 검색 안 한 팀엔 안 붙음", teams_in("[단독]'전 국대 MF' 강원 김동현, FA로 제주행"), [])
check("짧은 이름 + 다른 팀 정식 별칭", sorted(teams_in("'포항서 부산 이적' 김철수", searched="busan")), ["busan", "pohang"])
check("'수원'은 수원FC 검색엔 안 붙음", teams_in("홍정호 수원 이적 후 첫 승격", searched="suwon_fc"), [])
check("소도시는 짧은 이름 없음(김포 지역 뉴스)", teams_in("김포한강2 주민들 공공임대 비율 유지", searched="gimpo"), [])
# 리그 단위 검색(broad) — 'K리그' 기사라 짧은 지역명 전부(소도시 포함) + '서울'·'수원' 규칙
check("broad: 서울 = FC서울", teams_in("서울 김기동 감독, 재계약은 조만간 결정", broad=True), ["fcseoul"])
check("broad: 서울 이랜드는 이랜드", teams_in("서울 이랜드, 수비수 영입", broad=True), ["seouland"])
check("broad: 서울이랜드(붙여 씀)", teams_in("서울이랜드 수비수 영입", broad=True), ["seouland"])
check("broad: 수원 = 수원 삼성", teams_in("정호연, 완전 이적 성사… 내년에도 수원 유니폼 입는다", broad=True), ["suwon"])
check("broad: 수원FC 는 수원FC 만", teams_in("수원FC 프리조 완전영입", broad=True), ["suwon_fc"])
check("broad: 소도시", teams_in("‘차두리의 화성’ 시즌2 볼 수 있나?… 재계약 매우 긍정적", broad=True), ["hwaseong"])
check("broad 아니면 소도시 안 붙음", teams_in("‘차두리의 화성’ 재계약 긍정적", searched="hwaseong"), [])
check("팀 검색: 수원 = 수원 삼성(그 팀 검색일 때)", teams_in("홍정호 수원 이적 후 첫 승격", searched="suwon"), ["suwon"])
check("팀 검색: 서울(FC서울 검색)", teams_in("서울 김기동 감독 재계약", searched="fcseoul"), ["fcseoul"])
check("broad: 앞 글자가 한글이면 지역명 아님", teams_in("남서울 임대주택 공급", broad=True), [])
check("단어 안쪽 지역명 아님", teams_in("남대구 지역 임대 아파트", searched="daegu"), [])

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

# 선수 연결 없는 기사(유스·감독) — 제목의 고유 단어가 겹치면 한 묶음 (실측 12/5: 대전 김지호 기사 25줄)
T = 1796000000
def _it(title, kind="official", ts=0, src="A"):
    return {"title": title, "kind": kind, "player_id": None, "published_ts": T - ts, "source": src}
cl = cluster([
    _it("대전 유스 출신 김지호, 오스트리아 명문 잘츠부르크 이적 확정"),
    _it("[오피셜] 대전 유스 또 일냈다! 김지호, 황희찬-홀란 성장했던 잘츠부르크 이적", ts=3600, src="B"),
    _it("[공식발표] '대전 성골 유스' 김지호, 오스트리아 명문 레드불잘츠부르크 이적", ts=7200, src="C"),
    _it("대전하나, 외국인 공격수 마사와 결별", kind="departure"),
    _it("대전, 브라질 공격수 영입 확정"),
])
check("고유 단어 겹치는 기사 묶음", sorted(len(c["more"]) + 1 for c in cl), [1, 1, 3])
check("묶음 언론사 수", max(c["n_sources"] for c in cl), 3)
cl = cluster([_it("[오피셜] 울산, 김현석 감독과 올 시즌 끝으로 결별", kind="departure"),
              _it("김현석 감독, 올시즌 끝으로 울산HD 떠난다", kind="departure", ts=60, src="B"),
              _it("[오피셜] 경남FC, 배성재 감독과 결별", kind="departure", ts=120, src="C")])
check("감독 이름으로 묶고 다른 감독은 따로", sorted(len(c["more"]) + 1 for c in cl), [1, 2])
cl = cluster([_it("대전 성골 김지호, 오스트리아 잘츠부르크 이적", kind="etc", ts=0, src="A"),
              _it("[오피셜] 김지호, 잘츠부르크 입단", kind="official", ts=3600, src="B"),
              _it("대전, 외국인 감독 후보 물색", kind="etc", ts=60, src="C")])
check("'기타'는 같은 소식의 주요 분류 묶음에 합침", sorted((c["lead"]["kind"], len(c["more"]) + 1) for c in cl), [("etc", 1), ("official", 2)])
cl = cluster([_it("김지호 잘츠부르크 이적", ts=0), _it("김지호 잘츠부르크 이적 확정", ts=86400 * 10)])
check("7일 넘으면 따로", len(cl), 2)

# 실측(12/20): 수상 단어 때문에 빠진 계약 기사 · 감독 선임 · '동행 이어간다'
check("MVP 언급돼도 계약 합의는 포함", classify("[단독] 울산HD, '브라질 특급' 네게바와 3년 계약 합의...MVP 이동경과 시너지 기대"), "rumor")
check("지휘봉 잡는다 = 감독 선임 소식", classify("파울루 벤투, 전북현대 지휘봉 잡는다...세르지우 제주SK 감독과 맞대결 '관심'"), "rumor")
check("동행 이어간다 = 재계약", classify("[공식발표] '2년 연속 준우승' 대전, '36세 캡틴' 주민규와 동행 이어간다"), "renewal")
check("수상 기사는 여전히 제외(영입 단어 없음)", classify("울산 이동경 '2년 연속' K리그1 MVP 수상! 최다도움상-베스트11"), None)
# 감독 선임: 확정형은 오피셜, 가능성·유력은 루머
check("지휘봉 잡았다 = 오피셜", classify("‘월드컵 16강 신화’ 벤투, 전북 현대 지휘봉 잡았다…4년 만의 한국 귀환"), "official")
check("선임됐다 = 오피셜", classify("충남아산, 변성환 감독 선임됐다"), "official")
check("부임 가능성 = 루머", classify("[프로축구] '카타르 16강 신화' 벤투, 전북 현대 감독 부임 가능성"), "rumor")
check("선임 유력 = 루머", classify("울산, 차기 사령탑 선임 유력 모리야스"), "rumor")
# 12/20: '정정'이 정정용 감독 이름에 걸려 결별 기사가 빠짐 · 감독 선임 확정/진행 중 구분
check("정정용 감독 결별은 포함", classify("[오피셜] 전북, 정정용 감독과 계약 해지…벤투 부임 임박"), "departure")
check("정정용 감독 동행 마무리", classify("[오피셜] ‘K리그1 챔피언 타이틀 방어 좌절’ 전북, 정정용 감독과 상호 합의 동행 마무리"), "departure")
check("제11대 사령탑 선임 = 오피셜", classify("전북현대, 파울루 벤투 제11대 사령탑 선임…2028년까지 2년 계약"), "official")
check("감독으로 ○○ 선임 = 오피셜", classify("전북현대, 제11대 감독으로 파울루 벤투 선임"), "official")
check("선임 작업 중 = 오피셜 아님", classify("경남FC, 후임 감독 선임 작업 돌입"), "etc")
check("선임설 = 루머", classify("울산, 모리야스 감독 선임설 솔솔"), "rumor")
# 12/20: '서울E'(이랜드 약칭)가 FC서울로 붙던 문제
check("서울E = 이랜드(FC서울 아님)", teams_in("[단독]승격 실패한 서울E, '광양 예수' 발디비아 영입", searched="fcseoul"), ["seouland"])
check("서울E 언급은 상대 팀 기사에서 FC서울이 아님", teams_in("[오피셜] \"서울E 잡고 승격한 순간 잊지 못해\"...대구, 홍재석 완전 영입!", searched="fcseoul"), ["seouland"])
check("서울 단독은 여전히 FC서울", teams_in("'서울 우승' 김기동 감독, 길어지는 재계약 협상", searched="fcseoul"), ["fcseoul"])
print(f"\n{'OK' if not fails else 'FAIL'} — 실패 {fails}건")
sys.exit(1 if fails else 0)
