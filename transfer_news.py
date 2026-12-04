"""이적시장 소식(찌라시·오피셜) 순수 로직 (2026-12-05) — 크롤러(crawlers/collect_transfer_news.py)와 API(main.py)가 공유.

원칙: 뉴스 '제목·언론사·날짜·링크'만 다룬다(본문 저장 안 함 — 클릭하면 원문으로).
분류는 제목 키워드 규칙(재계약 > 오피셜 > 루머 > 기타), 팀은 제목에 팀 별칭이 있을 때만 연결,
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
    "seouland": ["서울이랜드", "서울 이랜드"],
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

# 제목 키워드 — 앞에서부터 우선(재계약 > 오피셜 > 루머). 하나도 없고 '이적 관련 단어'도 없으면 제외
KW_RENEWAL = ("재계약", "계약 연장", "계약연장", "연장계약", "연장 계약")
# 확정 표현 자체로 오피셜 · 말머리('[오피셜]' 등)는 이적 단어가 함께 있을 때만 — 실측(12/5): 수상 기사에도 '[오피셜]'이 붙음
KW_OFFICIAL = ("입단", "영입 확정", "영입 완료", "이적 확정", "합류 확정", "임대 확정", "새 둥지", "품었다", "품에 안",
               "유니폼 입", "완전 이적 확정")
KW_OFFICIAL_TAG = ("오피셜", "[공식]", "공식 발표", "공식발표")
KW_EXCLUDE = ("수상", "이달의", "MVP", "베스트 11", "베스트11", "베스트일레븐", "시상", "라운드 베스트", "대표팀", "발탁", "소집")   # 대표팀 합류·발탁은 이적 아님
KW_RUMOR = ("관심", "접촉", "협상", "임박", "유력", "이적설", "영입설", "러브콜", "영입 추진", "이적 추진", "노린다", "노려",
            "눈독", "타깃", "근접", "가능성", "영입 경쟁", "행 유력", "설(說)", "후보")
KW_TRANSFER = ("영입", "이적", "임대", "재계약", "입단", "계약", "합류", "트레이드", "FA")   # '오피셜' 말머리는 이적 단어 아님

_HANGUL = re.compile(r"[가-힣]")


def strip_source(title, source):
    """구글 뉴스 제목 끝의 ' - 언론사' 제거."""
    t = (title or "").strip()
    if source and t.endswith(" - " + source):
        t = t[: -len(source) - 3].rstrip()
    return t


def classify(title):
    """'renewal' | 'official' | 'rumor' | 'etc' | None(이적 소식 아님)."""
    t = title or ""
    if any(k in t for k in KW_EXCLUDE):
        return None
    if any(k in t for k in KW_RENEWAL):
        return "renewal"
    has_transfer = any(k in t for k in KW_TRANSFER)
    if any(k in t for k in KW_OFFICIAL) or (has_transfer and any(k in t for k in KW_OFFICIAL_TAG)):
        return "official"
    if any(k in t for k in KW_RUMOR):
        return "rumor" if any(k in t for k in KW_TRANSFER) else None
    return "etc" if any(k in t for k in KW_TRANSFER) else None


def teams_in(title):
    """제목에 별칭이 있는 팀 slug 목록 (긴 별칭 우선 — '수원FC' 가 '수원삼성'으로 잡히지 않게 서로 겹치지 않는 별칭만 씀)."""
    t = title or ""
    return [slug for slug, al in TEAM_ALIASES.items() if any(a in t for a in al)]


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


def cluster(items, window_days=7):
    """최신순 항목 → 같은 선수·같은 분류·window 안 기사를 한 묶음으로. 선수 없는 기사는 같은 제목(정규화)끼리만 묶음.
    반환 [{lead, more:[...], n_sources}] (lead = 묶음에서 가장 최근 기사)."""
    w = window_days * 86400
    out = []
    for it in sorted(items, key=lambda x: -(x.get("published_ts") or 0)):
        key = ("p", it["player_id"], it["kind"]) if it.get("player_id") else ("t", re.sub(r"\W+", "", it["title"]))
        for c in out:
            if c["_key"] == key and abs((c["lead"].get("published_ts") or 0) - (it.get("published_ts") or 0)) <= w:
                c["more"].append(it)
                break
        else:
            out.append({"_key": key, "lead": it, "more": []})
    for c in out:
        c["n_sources"] = len({x.get("source") for x in [c["lead"], *c["more"]] if x.get("source")}) or 1
        del c["_key"]
    return out
