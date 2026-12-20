"""이적시장 소식(찌라시·오피셜) 순수 로직 (2026-12-05) — 크롤러(crawlers/collect_transfer_news.py)와 API(main.py)가 공유.

원칙: 뉴스 '제목·언론사·날짜·링크'만 다룬다(본문 저장 안 함 — 클릭하면 원문으로).
분류는 제목 키워드 규칙(재계약 > 결별 > 오피셜 > 루머 > 기타), 팀은 제목에 팀 별칭이 있을 때만 연결,
선수는 제목에 그 팀 선수 한글 이름이 '단어 경계'로 있을 때만 연결(2글자 이름 오연결 방지).
"""
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

# K1·K2 팀별 뉴스 검색어/제목 별칭 — 앞쪽이 검색어. 짧은 지역명('수원'·'서울')은 다른 팀과 겹쳐 쓰지 않음
TEAM_ALIASES = {
    "ulsan": ["울산HD", "울산 HD", "울산현대"],
    "pohang": ["포항스틸러스", "포항 스틸러스", "포항"],
    "jeju": ["제주SK", "제주 SK", "제주유나이티드", "제주 유나이티드"],
    "jeonbuk": ["전북현대", "전북 현대", "전북"],
    "fcseoul": ["FC서울", "FC 서울"],
    "daejeon": ["대전하나시티즌", "대전하나", "대전 하나"],
    "incheon": ["인천유나이티드", "인천 유나이티드", "인천Utd"],
    "gangwon": ["강원FC", "강원 FC"],
    "gwangju": ["광주FC", "광주 FC"],
    "bucheon": ["부천FC", "부천 FC"],
    "anyang": ["FC안양", "FC 안양"],
    "gimcheon": ["김천상무", "김천 상무"],
    "suwon": ["수원삼성", "수원 삼성"],
    "busan": ["부산아이파크", "부산 아이파크"],
    "jeonnam": ["전남드래곤즈", "전남 드래곤즈"],
    "seongnam": ["성남FC", "성남 FC"],
    "daegu": ["대구FC", "대구 FC"],
    "gyeongnam": ["경남FC", "경남 FC"],
    "suwon_fc": ["수원FC", "수원 FC"],
    "seouland": ["서울이랜드", "서울 이랜드", "서울E"],   # '서울E' = 이랜드 약칭 (12/20 실측: FC서울로 잘못 붙음)
    "ansan": ["안산그리너스", "안산 그리너스"],
    "asan": ["충남아산", "충남 아산"],
    "gimpo": ["김포FC", "김포 FC"],
    "cheongju": ["충북청주", "충북 청주"],
    "cheonan": ["천안시티", "천안 시티"],
    "hwaseong": ["화성FC", "화성 FC"],
    "paju": ["파주시민축구단", "파주 시민축구단", "파주프런티어"],
    "gimhae": ["김해FC", "김해 FC"],
    "yongin": ["용인FC", "용인 FC", "용인시민축구단"],
}

# 짧은 지역명 별칭 — 그 팀 이름으로 검색해 받은 기사에서만 씀(teams_in searched=). 실측(12/5): 제목은 '강원'·'부산'처럼
# 짧게 쓰는 일이 많아 정식 별칭만으로는 실제 이적 기사가 빠짐. 지역에 K1·K2 팀이 하나뿐인 구단만 —
# '수원'(삼성·FC)·'서울'(FC서울·이랜드)은 겹치고, 김포·화성·용인·파주·김해·천안·청주·아산·안산은 지역 뉴스('공공임대')가 섞임
SHORT_ALIASES = {
    "ulsan": "울산", "jeju": "제주", "daejeon": "대전", "incheon": "인천", "gangwon": "강원", "gwangju": "광주",
    "bucheon": "부천", "anyang": "안양", "gimcheon": "김천", "busan": "부산", "jeonnam": "전남", "seongnam": "성남",
    "daegu": "대구", "gyeongnam": "경남",
}
# 리그 단위 검색('K리그' 기사)에서만 쓰는 소도시 지역명 — 팀 검색에선 지역 뉴스('김포한강 공공임대')가 섞여 안 씀
SMALL_CITY_ALIASES = {
    "hwaseong": "화성", "gimpo": "김포", "yongin": "용인", "paju": "파주", "gimhae": "김해", "cheonan": "천안",
    "cheongju": "청주", "asan": "아산", "ansan": "안산",
}
# 두 팀이 같이 쓰는 지역명 — 바로 뒤가 다른 팀 표기면 그 팀이 아님(정식 별칭으로 따로 잡힘)
#   '서울' = FC서울 (뒤가 '이랜드'·' 이랜드'면 이랜드) · '수원' = 수원 삼성 (뒤가 'FC'·' FC'면 수원FC)
SHARED_ALIASES = {"fcseoul": ("서울", ("이랜드", " 이랜드", " E-랜드", "E")), "suwon": ("수원", ("FC", " FC", "fc"))}

# 제목 키워드 — 앞에서부터 우선(결별 부정형 > 재계약 > 결별 > 오피셜 > 루머). 하나도 없고 '이적 관련 단어'도 없으면 제외
KW_RENEWAL = ("재계약", "계약 연장", "계약연장", "연장계약", "연장 계약", "동행 이어", "동행을 이어", "동행 지속")   # 12/20 실측: "동행 이어간다"
# 재계약 단어가 있어도 부정형이면 결별 — '재계약 않기로'·'계약 연장하지 않기로'
KW_RENEWAL_NOT = ("재계약 않", "재계약하지 않", "재계약 안 ", "연장하지 않", "연장 않", "재계약 불발", "재계약 결렬", "재계약 불가")
KW_DEPART = ("결별", "작별", "이별", "떠난다", "방출", "계약 만료", "계약 해지", "동행 마무리", "동행 마침표", "동행 종료", "지휘봉 내려놓")
# '떠나는'·'떠날'은 '원정 떠나는'(12/5 실측)처럼 이동에도 쓰여 제외   # '협상 결렬'은 결별 아님(무산된 루머)
# 확정 표현 자체로 오피셜 · 말머리('[오피셜]' 등)는 이적 단어가 함께 있을 때만 — 실측(12/5): 수상 기사에도 '[오피셜]'이 붙음
KW_OFFICIAL = ("입단", "영입 확정", "영입 완료", "이적 확정", "합류 확정", "임대 확정", "새 둥지", "품었다", "품에 안",
               "완전 이적 확정", "이적 성사", "영입 성사", "임대 성사",
               # 감독 선임 확정 표현 (12/20 실측: 벤투 전북 '지휘봉 잡았다'가 루머·기타로 분류됨) — '부임 가능성'·'선임 유력'은 루머로 남도록 확정형만
               "지휘봉 잡았다", "지휘봉을 잡았다", "부임 확정", "선임 확정", "선임됐다", "선임했다", "공식 선임", "신임 감독")   # '유니폼 입'은 행사 기사('유니폼 입고 키즈 투어')에도 쓰여 제외
KW_OFFICIAL_TAG = ("오피셜", "[공식]", "공식 발표", "공식발표")
KW_EXCLUDE = ("수상", "이달의", "MVP", "베스트 11", "베스트11", "베스트일레븐", "시상", "라운드 베스트", "대표팀", "발탁", "소집",   # 대표팀 합류·발탁은 이적 아님
              "후원", "스폰서", "이적 현황", "All Football",   # 스폰서 계약·이적 현황 집계 페이지
              # 12/5 소식판 실측: 정정 공지·시즌 결산·군 전역 복귀·해외 이적 선수 경기 기사
              "정정 보도", "보도 정정", "정정 및", "정정 공지", "사실 확인",   # '정정' 단독은 정정용 감독 이름에 걸려 결별 기사가 통째로 빠짐(12/20 실측)
              "리그 결산", "시즌 결산", "전역", "데뷔골", "첫 골", "골 맛", "득점포", "멀티골")
# 수상 단어만 걸린 제외는 계약·영입 표현이 함께 있으면 풀어 줌 — 12/20 실측: '[단독] 울산, 네게바와 3년 계약 합의…MVP 이동경과 시너지'가 MVP 때문에 빠짐
KW_AWARD = ("수상", "이달의", "MVP", "베스트 11", "베스트11", "베스트일레븐", "시상", "라운드 베스트")
KW_DEAL = ("계약 합의", "계약 체결", "재계약", "영입", "입단", "이적 확정")
KW_COACH_PENDING = ("작업", "절차", "물색", "착수", "돌입", "논의", "앞두", "나선", "추진", "검토")   # 선임 '진행 중' 표현 — 확정 아님
KW_RUMOR = ("관심", "접촉", "협상", "임박", "유력", "이적설", "영입설", "러브콜", "영입 추진", "이적 추진", "노린다", "노려",
            "눈독", "타깃", "근접", "가능성", "영입 경쟁", "행 유력", "설(說)", "후보", "계약 합의", "지휘봉 잡", "선임설", "부임설")   # 12/20 실측: 네게바 "3년 계약 합의"·벤투 "지휘봉 잡는다"
KW_TRANSFER = ("영입", "이적", "임대", "재계약", "입단", "계약", "합류", "트레이드", "FA",
               "사령탑", "선임", "지휘봉", "부임")   # '오피셜' 말머리는 이적 단어 아님 · 감독 교체(사령탑·선임)도 스쿼드 소식

_HANGUL = re.compile(r"[가-힣]")


def strip_source(title, source):
    """구글 뉴스 제목 끝의 ' - 언론사' 제거."""
    t = (title or "").strip()
    if source and t.endswith(" - " + source):
        t = t[: -len(source) - 3].rstrip()
    return t


def classify(title):
    """'renewal' | 'departure' | 'official' | 'rumor' | 'etc' | None(이적 소식 아님)."""
    t = title or ""
    if any(k in t for k in KW_EXCLUDE) and not (any(k in t for k in KW_AWARD) and any(k in t for k in KW_DEAL)):
        return None
    if any(k in t for k in KW_RENEWAL_NOT):
        return "departure"
    if any(k in t for k in KW_RENEWAL):
        return "renewal"
    if any(k in t for k in KW_DEPART):
        return "departure"
    has_transfer = any(k in t for k in KW_TRANSFER)
    # 감독 선임 확정: '선임'+감독/사령탑이 있고 가능성·진행 중 표현이 없을 때 (예: '전북, 벤투 제11대 사령탑 선임')
    if ("선임" in t and ("감독" in t or "사령탑" in t)
            and not any(k in t for k in KW_RUMOR + KW_COACH_PENDING)):
        return "official"
    if any(k in t for k in KW_OFFICIAL) or (has_transfer and any(k in t for k in KW_OFFICIAL_TAG)):
        return "official"
    if any(k in t for k in KW_RUMOR):
        return "rumor" if any(k in t for k in KW_TRANSFER) else None
    return "etc" if any(k in t for k in KW_TRANSFER) else None


def _region_hit(title, name, not_followed=()):
    """지역명이 제목에 '앞이 한글 아님'으로 있고, 뒤가 not_followed 로 시작하지 않는 곳이 있는가."""
    for m in re.finditer(re.escape(name), title):
        if m.start() and _HANGUL.match(title[m.start() - 1]):
            continue
        if any(title.startswith(nf, m.end()) for nf in not_followed):
            continue
        return True
    return False


def teams_in(title, searched=None, broad=False):
    """제목에 별칭이 있는 팀 slug 목록 (긴 별칭 우선 — '수원FC' 가 '수원삼성'으로 잡히지 않게 서로 겹치지 않는 별칭만 씀).
    searched = 이 기사를 찾은 검색의 팀 — 그 팀만 짧은 지역명(SHORT_ALIASES·SHARED_ALIASES)으로도 연결.
    broad = 리그 단위 검색('K리그' 기사) — 짧은 지역명 전부 + 소도시(SMALL_CITY_ALIASES) + '서울'·'수원' 규칙."""
    t = title or ""
    out = [slug for slug, al in TEAM_ALIASES.items() if any(a in t for a in al)]
    if broad:
        cands = [(s, n, ()) for s, n in {**SHORT_ALIASES, **SMALL_CITY_ALIASES}.items()]
        cands += [(s, n, nf) for s, (n, nf) in SHARED_ALIASES.items()]
    elif searched in SHORT_ALIASES:
        cands = [(searched, SHORT_ALIASES[searched], ())]
    elif searched in SHARED_ALIASES:
        cands = [(searched, *SHARED_ALIASES[searched])]
    else:
        cands = []
    for slug, name, nf in cands:
        if slug not in out and _region_hit(t, name, nf):
            out.append(slug)
    return out


def _bounded(title, name):
    """name 이 title 안에 '한글 단어 경계'로 있는가 — 앞뒤가 한글이면 다른 단어의 일부('이적'·'기적' 등)."""
    for m in re.finditer(re.escape(name), title):
        before = title[m.start() - 1] if m.start() > 0 else ""
        after = title[m.end()] if m.end() < len(title) else ""
        # 뒤에 붙는 조사(이/가/은/는/을/를/의/와/과/도/로/에)는 허용
        if (not before or not _HANGUL.match(before)) and (not after or not _HANGUL.match(after) or after in "이가은는을를의와과도로에"):
            return True
    return False


def match_player(title, players):
    """players = [(player_id, name_ko)] → 제목에 단어 경계로 들어 있는 선수 id (여러 명이면 가장 긴 이름, 동률이면 None)."""
    hits = [(pid, nm) for pid, nm in players if nm and len(nm) >= 2 and _bounded(title, nm)]
    if not hits:
        return None
    hits.sort(key=lambda x: -len(x[1]))
    if len(hits) > 1 and len(hits[0][1]) == len(hits[1][1]) and hits[0][0] != hits[1][0]:
        return None
    return hits[0][0]


def parse_pubdate(s):
    """RFC 822 날짜 → UTC epoch 초 (실패 시 None)."""
    try:
        d = parsedate_to_datetime(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return int(d.timestamp())
    except (TypeError, ValueError, IndexError):
        return None


def safe_url(u):
    """http(s) 링크만 — javascript: 등 차단."""
    u = (u or "").strip()
    return u if re.match(r"^https?://[^\s\"'<>]+$", u) else None


def group_sources(items, window_days=7):
    """같은 팀·같은 선수 소식을 window 안에서 보도한 서로 다른 언론사 수 → 각 항목 'n_sources'. 선수 없는 항목은 1."""
    w = window_days * 86400
    by = {}
    for it in items:
        if it.get("player_id"):
            by.setdefault((it["team_slug"], it["player_id"]), []).append(it)
    for it in items:
        if not it.get("player_id"):
            it["n_sources"] = 1
            continue
        near = [x for x in by[(it["team_slug"], it["player_id"])] if abs((x["published_ts"] or 0) - (it["published_ts"] or 0)) <= w]
        it["n_sources"] = len({x["source"] for x in near if x.get("source")}) or 1
    return items


def now_ts():
    return int(datetime.now(timezone.utc).timestamp())


# 선수 연결 없는 기사 묶음용 — 여러 소식에 흔히 나오는 단어는 '고유 단어'가 아님
_STOP = {
    "오피셜", "공식발표", "단독", "이적시장", "올시즌", "이번시즌", "다음시즌", "끝으로", "재계약", "사령탑", "공격수", "수비수",
    "미드필더", "골키퍼", "외국인", "유망주", "베테랑", "국가대표", "대표팀", "K리그", "프로축구", "축구단", "시민구단", "도민구단",
    "브라질", "포르투갈", "일본인", "콜롬비아", "아르헨티나", "스페인", "이탈리아", "프랑스", "잉글랜드", "오스트리아", "세르비아",
    "호주", "우즈베키스탄", "몬테네그로", "유럽파", "장기계약", "완전영입", "상호", "합의", "체결", "후임",
}
for _al in TEAM_ALIASES.values():
    _STOP.update(re.findall(r"[가-힣]{2,}", " ".join(_al)))
_STOP.update(SHORT_ALIASES.values())
_STOP.update(SMALL_CITY_ALIASES.values())
_STOP.update(a for a, _ in SHARED_ALIASES.values())
_PARTICLE = "과와이가은는을를의도로에"
_VERBISH = "다던고며게서로면요죠니"


def _tokens(title):
    """제목의 '고유 단어' — 3글자↑ 한글(조사 떼고)·4글자↑ 영문, 흔한 단어·팀 이름·서술어 끝('…다'·'…던') 제외.
    사람 이름(김지호)·구단 이름(잘츠부르크)이 주로 남음."""
    out = set()
    for w in re.findall(r"[가-힣]{2,}|[A-Za-z]{4,}", title or ""):
        if _HANGUL.match(w[0]):
            if len(w) >= 3 and w[-1] in _PARTICLE:   # '감독과'→'감독'(버림) · 이름이 조사 글자로 끝나면 덜 묶일 뿐 잘못 묶이진 않음
                w = w[:-1]
            if len(w) < 3 or w[-1] in _VERBISH or w in _STOP:
                continue
        elif w in _STOP:
            continue
        out.add(w.lower())
    return out


def cluster(items, window_days=7):
    """최신순 항목 → 같은 선수·같은 분류·window 안 기사를 한 묶음으로. 선수 없는 기사(유스·감독 등)는
    같은 분류·window 안에서 '고유 단어'(_tokens)가 묶음 대표 기사와 하나라도 겹치면 묶음 (12/5 실측: 같은 소식 25줄).
    반환 [{lead, more:[...], n_sources}] (lead = 묶음에서 가장 최근 기사)."""
    w = window_days * 86400
    out = []
    # 주요 분류 먼저 묶고, '기타'(분류 안 된 이적 언급)는 같은 소식의 주요 묶음이 있으면 거기에 붙임 (12/5 실측: 김지호 오피셜 10 + 기타 17)
    ordered = sorted(items, key=lambda x: (x.get("kind") == "etc", -(x.get("published_ts") or 0)))
    for it in ordered:
        pid = it.get("player_id")
        toks = set() if pid else (_tokens(it["title"]) or {"#" + re.sub(r"\W+", "", it["title"])})
        for c in out:
            if abs((c["lead"].get("published_ts") or 0) - (it.get("published_ts") or 0)) > w:
                continue
            if c["lead"]["kind"] != it["kind"] and it["kind"] != "etc":
                continue
            same_player = pid and c["_pid"] == pid
            same_story = not pid and not c["_pid"] and toks & c["_toks"]
            if same_player or same_story:
                c["more"].append(it)
                break
        else:
            out.append({"_pid": pid, "_toks": toks, "lead": it, "more": []})
    out.sort(key=lambda c: -(c["lead"].get("published_ts") or 0))
    for c in out:
        c["n_sources"] = len({x.get("source") for x in [c["lead"], *c["more"]] if x.get("source")}) or 1
        del c["_pid"], c["_toks"]
    return out
