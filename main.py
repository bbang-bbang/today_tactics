import json
import math
import os
import time
import uuid
import sqlite3
import secrets as _secrets
import subprocess
import threading
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from functools import wraps
import time as _time_mod


# ── API 응답 인메모리 캐시 (TTL) ────────────────────────────
# 사용처: 무거운 read-only 라우트(통계/누적/예측). 세션·CRUD 라우트는 절대 캐싱 금지.
# 캐시는 worker별 메모리. 무효화는 `.cache_generation` 마커 파일로 전 worker에 전파 (아래 _sync_cache_generation).
_API_CACHE = {}  # key → (expires_at, payload). Python 3.7+ dict는 insertion order 보존 → LRU 흉내
_API_CACHE_TTL = 3600  # 1시간
_API_CACHE_MAX_KEYS = 4096  # player_id × 파라미터 조합 폭발 방지 cap
_API_CACHE_LOCK = threading.Lock()  # 다중 스레드(gunicorn thread-worker) 동시 접근 보호

# K리그 공식 스케줄 원본 캐시 — _fetch_k1/k2_all_games는 호출마다 월별 12회 HTTP를
# 반복하므로(라운드 예측·일정 등 여러 엔드포인트가 사용) 결과를 메모이즈해 콜드 호출을 가속.
# 스케줄은 하루 단위로만 바뀜 → 6시간 TTL. 데이터 업데이트 시 invalidate_api_cache가 함께 비움.
_GAMES_CACHE = {}            # key: f"{league}|{year}" → (expires_at, games)
_GAMES_CACHE_TTL = 21600     # 6시간 (기존 30분 → cold start 빈도 12×감소)
_GAMES_CACHE_LOCK = threading.Lock()


def _api_cache_evict_if_full():
    """캡 초과 시 만료된 키 우선 삭제, 그래도 초과면 oldest insertion부터 삭제. Lock 보유 상태로만 호출."""
    if len(_API_CACHE) < _API_CACHE_MAX_KEYS:
        return
    now = _time_mod.time()
    expired = [k for k, v in _API_CACHE.items() if v[0] + _API_STALE_GRACE <= now]
    for k in expired:
        _API_CACHE.pop(k, None)
    overflow = len(_API_CACHE) - _API_CACHE_MAX_KEYS + 128  # 한 번에 128개 헤드룸
    if overflow > 0:
        for k in list(_API_CACHE.keys())[:overflow]:
            _API_CACHE.pop(k, None)


_API_STALE_GRACE = 86400          # 만료 후 24h까지는 stale 응답을 즉시 서빙 + 백그라운드 갱신
_API_REFRESHING = set()           # 갱신 중인 키 (중복 갱신 방지)


def _api_cache_store(key, now, ttl, resp):
    """응답을 캐시에 저장 (2xx만). 저장 성공 여부 반환."""
    if isinstance(resp, tuple):     # (response, status) 튜플 — 에러 응답 등. 200으로 오인 캐시되면 이후 히트가 500
        return False
    if hasattr(resp, "get_data"):
        body, mimetype, status = resp.get_data(as_text=True), resp.mimetype, resp.status_code
    else:
        body, mimetype, status = resp, "application/json", 200
    if not (200 <= status < 300):   # 4xx/5xx는 캐시하지 않음 (일시 오류가 굳지 않도록)
        return False
    with _API_CACHE_LOCK:
        _api_cache_evict_if_full()
        _API_CACHE[key] = (now + ttl, (body, mimetype, status))
    return True


def cached_response(ttl=_API_CACHE_TTL):
    """request.full_path를 키로 응답 캐싱 (stale-while-revalidate).

    TTL 안: 캐시 즉시 반환. TTL 만료 후 24h 이내: stale 즉시 반환 + 백그라운드 1회 갱신
    → 무거운 엔드포인트(백테스트 등)도 만료 직후 첫 사용자가 콜드 계산을 기다리지 않는다.
    """
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                from flask import request as _req, Response
                key = f"{fn.__name__}|{_req.full_path}"
                path = _req.full_path
            except Exception:
                return fn(*args, **kwargs)
            now = _time_mod.time()
            with _API_CACHE_LOCK:
                ent = _API_CACHE.get(key)
            if ent and ent[0] > now:
                body, mimetype, status = ent[1]
                return Response(body, status=status, mimetype=mimetype)
            if ent and ent[0] + _API_STALE_GRACE > now:
                # stale 서빙 + 백그라운드 갱신 (키당 1개)
                with _API_CACHE_LOCK:
                    start = key not in _API_REFRESHING
                    if start:
                        _API_REFRESHING.add(key)
                if start:
                    def _refresh():
                        try:
                            with app.test_request_context(path):
                                r = fn(*args, **kwargs)
                            _api_cache_store(key, _time_mod.time(), ttl, r)
                        except Exception:
                            pass            # 실패 시 기존 stale 유지, 다음 요청에서 재시도
                        finally:
                            with _API_CACHE_LOCK:
                                _API_REFRESHING.discard(key)
                    threading.Thread(target=_refresh, daemon=True).start()
                body, mimetype, status = ent[1]
                return Response(body, status=status, mimetype=mimetype)
            resp = fn(*args, **kwargs)
            try:
                _api_cache_store(key, now, ttl, resp)
            except Exception:
                pass
            return resp
        return wrapper
    return deco


def _clear_local_caches():
    """이 프로세스(워커)의 메모리 캐시 전부 비우기."""
    with _API_CACHE_LOCK:
        _API_CACHE.clear()
    with _GAMES_CACHE_LOCK:
        _GAMES_CACHE.clear()
    # 아래 둘은 파일 뒤쪽에서 정의됨 — 호출 시점엔 존재
    for _name in ("_PRED_CACHE", "_BACKTEST_CACHE"):
        _c = globals().get(_name)
        if isinstance(_c, dict):
            _c.clear()


# ── 워커 간 캐시 무효화 (gunicorn multi-worker) ─────────────
# 워커마다 캐시가 따로라 /api/cache-invalidate는 요청을 받은 워커 1개만 비운다.
# → 공유 마커 파일의 mtime을 '캐시 세대'로 쓰고, 각 워커가 API 요청 때(최대 2초 간격) 확인해
#   세대가 바뀌었으면 자기 캐시를 비운다. update_data.py도 종료 시 이 파일을 직접 touch한다.
_CACHE_GEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache_generation")
_CACHE_GEN_CHECK_INTERVAL = 2.0


def _read_cache_gen():
    try:
        return os.stat(_CACHE_GEN_FILE).st_mtime_ns
    except OSError:
        return 0


_cache_gen_seen = _read_cache_gen()   # 기동 시점 세대 — 기동 직후 캐시는 원래 비어 있음
_cache_gen_checked_at = 0.0


def bump_cache_generation():
    """마커 파일 갱신 → 다른 워커들이 다음 API 요청 때 캐시를 비운다. 새 세대 값 반환."""
    try:
        with open(_CACHE_GEN_FILE, "w", encoding="ascii") as f:
            f.write(str(_time_mod.time_ns()))
        os.utime(_CACHE_GEN_FILE, None)
    except OSError:
        return 0
    return _read_cache_gen()


def _sync_cache_generation():
    """마커 세대가 바뀌었으면 이 워커의 캐시를 비운다 (stat 호출은 2초에 1번으로 제한)."""
    global _cache_gen_seen, _cache_gen_checked_at
    now = _time_mod.time()
    if now - _cache_gen_checked_at < _CACHE_GEN_CHECK_INTERVAL:
        return
    _cache_gen_checked_at = now
    gen = _read_cache_gen()
    if gen != _cache_gen_seen:
        _cache_gen_seen = gen
        _clear_local_caches()


def invalidate_api_cache():
    """update_data.py 실행 후 새 데이터 반영 위해 캐시 클리어 (모든 워커에 전파)."""
    global _cache_gen_seen
    _clear_local_caches()
    gen = bump_cache_generation()
    if gen:
        _cache_gen_seen = gen   # 자기 자신이 방금 데운 캐시를 다시 비우지 않도록

from flask import Flask, render_template, jsonify, request, session, redirect, url_for
from overseas_formation import player_formations as _os_player_formations, formation_family as _formation_family
from team_xg import team_xg_table as _team_xg_table, xg_coverage as _xg_coverage, XG_MIN_GAMES as _XG_MIN_GAMES
from team_xg import recent_form as _xg_recent_form
from team_xg import half_split_predictiveness as _xg_predictiveness, validation_rows as _xg_validation_rows, _pearson as _xg_pearson, r_ci95 as _xg_r_ci95
from squad_value import squad_value_table as _squad_value_table
from team_report import rank_flow as _rank_flow, recent_form as _recent_form, formation_summary as _formation_summary, league_pace as _league_pace
import transfer_news as _tn
from authlib.integrations.flask_client import OAuth

app = Flask(__name__)
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

# ── 세션 / 보안 설정 ─────────────────────────────────────────────
# SECRET_KEY: 환경변수로 주입. 없으면 부팅 시 임시 키 생성 (재기동 시 모든 세션 무효).
app.config["SECRET_KEY"] = os.environ.get("FLASK_SECRET_KEY") or _secrets.token_urlsafe(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,           # HTTPS 전용 (프로덕션 www.today-football-tactics.xyz)
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    MAX_CONTENT_LENGTH=512 * 1024,        # 요청 바디 최대 512 KB — POST /saves·/squads 디스크 채우기 방지
)

# 로컬 개발(127.0.0.1, http) 접근 허용 — Secure 쿠키 비활성
if os.environ.get("FLASK_DEV") == "1":
    app.config["SESSION_COOKIE_SECURE"] = False

BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
DB_PATH     = os.path.join(BASE_DIR, "players.db")
SAVES_DIR   = os.path.join(BASE_DIR, "saves")
SQUADS_DIR  = os.path.join(BASE_DIR, "squads")
STATUS_FILE = os.path.join(BASE_DIR, "data", "player_status.json")
os.makedirs(SAVES_DIR,  exist_ok=True)
os.makedirs(SQUADS_DIR, exist_ok=True)

# ════════════════════════════════════════════════════════════════
# 리그 레지스트리 — 해외 리그 확장 기반
# tournament_id: 리그 DB 안의 대회 키(과거 SofaScore ID 유지). 해외 리그 데이터는 2026-11-11부터
#   API-Football(crawlers/collect_apifootball.py)로 수집 — season_ids 값 = API-Football 시즌(시작 연도).
#   API-Football엔 xG·몸값이 없다.
# ════════════════════════════════════════════════════════════════
LEAGUE_REGISTRY = {
    "kleague": {
        "db":        "players.db",
        "label":     "K리그",
        "flag":      "🇰🇷",
        "tournaments": [
            {"id": 410, "name": "K1리그", "code": "K1"},
            {"id": 777, "name": "K2리그", "code": "K2"},
        ],
    },
    "epl": {
        "db":        "epl.db",
        "label":     "Premier League",
        "flag":      "🏴󠁧󠁢󠁥󠁮󠁧󠁿",
        "tournaments": [{"id": 17, "name": "Premier League", "code": "PL"}],
        "season_ids": {2026: 2026},   # API-Football 시즌(시작 연도) = 2026/27
    },
    "laliga": {
        "db":        "laliga.db",
        "label":     "La Liga",
        "flag":      "🇪🇸",
        "tournaments": [{"id": 8, "name": "La Liga", "code": "LL"}],
        "season_ids": {2026: 2026},
    },
    "bundesliga": {
        "db":        "bundesliga.db",
        "label":     "Bundesliga",
        "flag":      "🇩🇪",
        "tournaments": [{"id": 35, "name": "Bundesliga", "code": "BL"}],
        "season_ids": {2026: 2026},
    },
    "seriea": {
        "db":        "seriea.db",
        "label":     "Serie A",
        "flag":      "🇮🇹",
        "tournaments": [{"id": 23, "name": "Serie A", "code": "SA"}],
        "season_ids": {2026: 2026},
    },
    "ligue1": {
        "db":        "ligue1.db",
        "label":     "Ligue 1",
        "flag":      "🇫🇷",
        "tournaments": [{"id": 34, "name": "Ligue 1", "code": "L1"}],
        "season_ids": {2026: 2026},
    },
    # 브라질 세리에A (2026-11-11) — 단일 연도 시즌이라 calendar_year=True (시즌 표기 '2026', 유럽 리그는 '2025/26')
    "brasileirao": {
        "db":        "brasileirao.db",
        "label":     "Brasileirão Série A",
        "flag":      "🇧🇷",
        "tournaments": [{"id": 325, "name": "Brasileirão Série A", "code": "BRA"}],
        "season_ids": {2026: 2026},
        "calendar_year": True,
    },
}


def _register_lower_league(code, country, flag, tier, label, af_id, standings_only=False, calendar_year=False, season_id=2026):
    """2·3부 리그 등록 (2026-11-12). tournament_id = API-Football 리그 id(리그별 DB 파일이라 충돌 없음).
    standings_only=True → 순위표만 제공(API-Football 선수 기록 coverage 없음) — 팀 지표·TOP 퍼포머는 '데이터 없음' 안내.
    조가 나뉜 리그(스페인·이탈리아 3부)는 조마다 별도 코드(DB 1개씩)."""
    LEAGUE_REGISTRY[code] = {
        "db": f"{code}.db", "label": label, "flag": flag, "country": country, "tier": tier,
        "tournaments": [{"id": af_id, "name": label, "code": code.upper()[:6]}],
        "season_ids": {2026: season_id},   # 앱 시즌(시작 연도) → API-Football 시즌 표기(리그마다 다름 — J1은 종료 연도)
        **({"calendar_year": True} if calendar_year else {}),
        **({"standings_only": True} if standings_only else {}),
    }


# 1부 리그의 나라·티어 (표시 그룹화용)
for _c, _country in (("epl", "잉글랜드"), ("laliga", "스페인"), ("bundesliga", "독일"), ("seriea", "이탈리아"),
                     ("ligue1", "프랑스"), ("brasileirao", "브라질")):
    LEAGUE_REGISTRY[_c].update({"country": _country, "tier": 1})
LEAGUE_REGISTRY["kleague"].update({"country": "한국", "tier": 1})

# (code, 나라, 국기, 티어, 라벨, API-Football id, 순위표만?, 단일연도?)
for _args in (
    ("championship", "잉글랜드", "🏴󠁧󠁢󠁥󠁮󠁧󠁿", 2, "Championship", 40),
    ("leagueone",    "잉글랜드", "🏴󠁧󠁢󠁥󠁮󠁧󠁿", 3, "League One", 41),
    ("bundesliga2",  "독일", "🇩🇪", 2, "2. Bundesliga", 79),
    ("liga3",        "독일", "🇩🇪", 3, "3. Liga", 80),
    ("segunda",      "스페인", "🇪🇸", 2, "Segunda División", 141),
    ("primerarfef1", "스페인", "🇪🇸", 3, "Primera RFEF · 1조", 435, True),
    ("primerarfef2", "스페인", "🇪🇸", 3, "Primera RFEF · 2조", 436, True),
    ("serieb",       "이탈리아", "🇮🇹", 2, "Serie B", 136),
    ("seriec_a",     "이탈리아", "🇮🇹", 3, "Serie C · A조", 942, True),
    ("seriec_b",     "이탈리아", "🇮🇹", 3, "Serie C · B조", 943, True),
    ("seriec_c",     "이탈리아", "🇮🇹", 3, "Serie C · C조", 138, True),
    ("ligue2",       "프랑스", "🇫🇷", 2, "Ligue 2", 62),
    ("ligue3",       "프랑스", "🇫🇷", 3, "Ligue 3", 63, True),
    ("brasileirob",  "브라질", "🇧🇷", 2, "Brasileirão Série B", 72, False, True),
    ("brasileiroc",  "브라질", "🇧🇷", 3, "Brasileirão Série C", 75, True, True),   # 선수 기록 29명·출전시간 없음(2026-11-15 확인) → 순위표만
):
    _register_lower_league(*_args[:6], standings_only=(len(_args) > 6 and _args[6]),
                           calendar_year=(len(_args) > 7 and _args[7]))

# 일본 J리그 (2026-11-24) — 2026-27부터 추춘제(8월~이듬해 5·6월). API-Football 시즌 표기가 리그마다 달라
# J1 = 2027(종료 연도, 2026-08-07~2027-06-06), J2 = 2026(시작 연도, 2026-08-08~2027-05-23). 2026 상반기 특별 대회(J1 '2026')는 미수집.
# J2 는 coverage 표시와 달리 운영 수집 결과 선수 6명·라인업 7/180경기뿐(2026-11-24) → 순위표만 제공.
_register_lower_league("jleague1", "일본", "🇯🇵", 1, "J1 League", 98, season_id=2027)
_register_lower_league("jleague2", "일본", "🇯🇵", 2, "J2 League", 99, standings_only=True, season_id=2026)
# 해외리그 탭은 순위표만, 영입 추천 해외 후보는 직전 풀시즌(2025, 2~12월) 선수 기록으로(collect_apifootball.PLAYER_SEASON)
LEAGUE_REGISTRY["jleague2"].update({"recruit_stats_season": 2025, "recruit_stats_label": "2025 시즌 기록"})

_VALID_LEAGUE_CODES = set(LEAGUE_REGISTRY.keys())


def _league_db_path(league_code: str) -> str:
    """league_code → 절대 DB 파일 경로. 유효하지 않으면 기본 players.db."""
    cfg = LEAGUE_REGISTRY.get((league_code or "kleague").lower())
    db_file = cfg["db"] if cfg else "players.db"
    return os.path.join(BASE_DIR, db_file)


@contextmanager
def get_db(row_factory=True):
    """SQLite 연결 context manager — 예외 발생 경로에서도 conn.close() 보장."""
    conn = sqlite3.connect(DB_PATH)
    if row_factory:
        conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def get_league_db(league_code: str, row_factory=True):
    """리그 코드 기반 SQLite 연결 context manager.
    mode=rw — 파일이 없으면 새로 만들지 않고 OperationalError (2026-11-25: 없는 리그를 열 때 0바이트 DB 가 생기던 것 방지)."""
    from pathlib import Path
    conn = sqlite3.connect(Path(_league_db_path(league_code)).resolve().as_uri() + "?mode=rw", uri=True)
    if row_factory:
        conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


# ════════════════════════════════════════════════════════════════
# 인증 / OAuth (Google, Kakao, Naver)
# ════════════════════════════════════════════════════════════════
oauth = OAuth(app)

# Google — OpenID Connect (자동 메타데이터 fetch)
oauth.register(
    name="google",
    client_id=os.environ.get("GOOGLE_CLIENT_ID"),
    client_secret=os.environ.get("GOOGLE_CLIENT_SECRET"),
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid email profile"},
)

# Kakao — OpenID Connect 지원
oauth.register(
    name="kakao",
    client_id=os.environ.get("KAKAO_CLIENT_ID"),
    client_secret=os.environ.get("KAKAO_CLIENT_SECRET", ""),  # Kakao는 secret 선택사항
    authorize_url="https://kauth.kakao.com/oauth/authorize",
    access_token_url="https://kauth.kakao.com/oauth/token",
    api_base_url="https://kapi.kakao.com/",
    client_kwargs={"scope": "profile_nickname account_email profile_image"},
)

# Naver
oauth.register(
    name="naver",
    client_id=os.environ.get("NAVER_CLIENT_ID"),
    client_secret=os.environ.get("NAVER_CLIENT_SECRET"),
    authorize_url="https://nid.naver.com/oauth2.0/authorize",
    access_token_url="https://nid.naver.com/oauth2.0/token",
    api_base_url="https://openapi.naver.com/",
    client_kwargs={},
)

def _init_users_table():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            provider     TEXT NOT NULL,
            provider_sub TEXT NOT NULL,
            email        TEXT,
            name         TEXT,
            picture      TEXT,
            created_at   TEXT NOT NULL,
            last_login   TEXT NOT NULL,
            UNIQUE(provider, provider_sub)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)")
    conn.commit()
    conn.close()

_init_users_table()


def _upsert_user(provider, sub, email, name, picture):
    """OAuth 콜백에서 사용자 정보 저장/갱신. user_id 반환."""
    now = datetime.now().isoformat()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "SELECT id FROM users WHERE provider=? AND provider_sub=?",
        (provider, sub),
    )
    row = cur.fetchone()
    if row:
        user_id = row[0]
        cur.execute(
            "UPDATE users SET email=?, name=?, picture=?, last_login=? WHERE id=?",
            (email, name, picture, now, user_id),
        )
    else:
        cur.execute(
            """INSERT INTO users (provider, provider_sub, email, name, picture, created_at, last_login)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (provider, sub, email, name, picture, now, now),
        )
        user_id = cur.lastrowid
    conn.commit()
    conn.close()
    return user_id


def _login_user(user_id, provider, name, email, picture):
    session.permanent = True
    session["user"] = {
        "id":       user_id,
        "provider": provider,
        "name":     name or email or "사용자",
        "email":    email or "",
        "picture":  picture or "",
    }


def login_required(view):
    """페이지 라우트용 — 미인증 시 /login 리디렉트."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user"):
            return redirect(url_for("login_page", next=request.path))
        return view(*args, **kwargs)
    return wrapped


# 쓰기 API 관리자 비밀번호 (2026-12-09 보안 점검) — 환경변수 ADMIN_PASSWORD 또는 파일 .admin_password(gitignored, 재시작 불필요)
ADMIN_PASSWORD_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".admin_password")
_ADMIN_MIN_LEN = 8


def _admin_password():
    pw = os.environ.get("ADMIN_PASSWORD")
    if not pw:
        try:
            with open(ADMIN_PASSWORD_FILE, encoding="utf-8-sig") as f:
                pw = f.read().strip()
        except OSError:
            return None
    return pw if len(pw) >= _ADMIN_MIN_LEN else None


def login_required_api(view):
    """쓰기 API 보호 — 조회는 공개. 허용: 로컬 직접 호출(nginx 경유 아님) · 로그인 사용자(LOGIN_REQUIRED=1) ·
    X-Admin-Password 일치. 비밀번호가 설정 안 됐으면 외부 쓰기는 전부 거부(fail-closed)."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        remote = request.remote_addr or ""
        local = (remote.startswith("127.") or remote == "::1") and not request.headers.get("X-Forwarded-For")
        if local or (LOGIN_REQUIRED and session.get("user")):
            return view(*args, **kwargs)
        pw = _admin_password()
        if not pw:
            return jsonify({"error": "저장·삭제가 잠겨 있습니다(관리자 비밀번호 미설정)."}), 403
        import hmac
        given = request.headers.get("X-Admin-Password", "")
        if not hmac.compare_digest(given.encode("utf-8"), pw.encode("utf-8")):
            return jsonify({"error": "admin_required"}), 401
        return view(*args, **kwargs)
    return wrapped


# 로그인 강제 토글 — 환경변수 LOGIN_REQUIRED=1 일 때만 게이트 활성
# (OAuth 앱 등록·secret 발급 전까지 OFF로 두어 사이트 공개 유지)
LOGIN_REQUIRED = os.environ.get("LOGIN_REQUIRED", "0") == "1"


@app.before_request
def _cache_generation_gate():
    """다른 워커/update_data.py가 캐시 세대를 올렸으면 이 워커 캐시도 비운다."""
    if request.path.startswith("/static/"):
        return None
    try:
        _sync_cache_generation()
    except Exception:
        pass        # 캐시 동기화 실패가 요청 처리를 막으면 안 됨
    return None


@app.before_request
def _auth_gate():
    """전체 사이트 잠금 — LOGIN_REQUIRED=1 일 때만 동작.
    /login, /auth/*, /static/, /health, /favicon 은 항상 무인증 허용."""
    if not LOGIN_REQUIRED:
        return None
    p = request.path
    PUBLIC_PREFIXES = ("/static/", "/login", "/auth/", "/health", "/favicon")
    if any(p.startswith(x) for x in PUBLIC_PREFIXES):
        return None
    if session.get("user"):
        return None
    # API는 401 JSON, 그 외는 /login 리디렉트
    if p.startswith("/api/"):
        return jsonify({"error": "unauthorized", "login_url": "/login"}), 401
    return redirect(url_for("login_page", next=p))


# ── 페이지 ─────────────────────────────────────
@app.route("/login")
def login_page():
    if session.get("user"):
        return redirect("/")
    next_url = request.args.get("next", "/")
    err = request.args.get("err", "")
    return render_template(
        "login.html",
        next_url=next_url,
        error=err,
        google_enabled=bool(os.environ.get("GOOGLE_CLIENT_ID")),
        kakao_enabled=bool(os.environ.get("KAKAO_CLIENT_ID")),
        naver_enabled=bool(os.environ.get("NAVER_CLIENT_ID")),
    )


@app.route("/auth/login/<provider>")
def oauth_login(provider):
    if provider not in ("google", "kakao", "naver"):
        return redirect(url_for("login_page", err="invalid_provider"))
    client = getattr(oauth, provider, None)
    if client is None or not os.environ.get(f"{provider.upper()}_CLIENT_ID"):
        return redirect(url_for("login_page", err="provider_disabled"))
    # next URL session에 저장 (CSRF 우회 방지 — 외부 URL 차단)
    nxt = request.args.get("next", "/")
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = "/"
    session["oauth_next"] = nxt
    redirect_uri = url_for("oauth_callback", provider=provider, _external=True)
    return client.authorize_redirect(redirect_uri)


@app.route("/auth/callback/<provider>")
def oauth_callback(provider):
    if provider not in ("google", "kakao", "naver"):
        return redirect(url_for("login_page", err="invalid_provider"))
    client = getattr(oauth, provider)
    try:
        token = client.authorize_access_token()
    except Exception as e:
        return redirect(url_for("login_page", err="oauth_error"))

    sub = email = name = picture = None
    try:
        if provider == "google":
            info = token.get("userinfo") or client.parse_id_token(token, nonce=None)
            sub     = str(info.get("sub"))
            email   = info.get("email")
            name    = info.get("name") or info.get("given_name")
            picture = info.get("picture")
        elif provider == "kakao":
            r = client.get("v2/user/me", token=token)
            data = r.json()
            sub = str(data.get("id"))
            kakao_account = data.get("kakao_account") or {}
            profile = kakao_account.get("profile") or {}
            email   = kakao_account.get("email")
            name    = profile.get("nickname")
            picture = profile.get("profile_image_url") or profile.get("thumbnail_image_url")
        elif provider == "naver":
            r = client.get("v1/nid/me", token=token)
            data = r.json().get("response", {})
            sub     = str(data.get("id"))
            email   = data.get("email")
            name    = data.get("nickname") or data.get("name")
            picture = data.get("profile_image")
    except Exception as e:
        return redirect(url_for("login_page", err="profile_fetch_failed"))

    if not sub:
        return redirect(url_for("login_page", err="no_user_id"))

    user_id = _upsert_user(provider, sub, email, name, picture)
    _login_user(user_id, provider, name, email, picture)

    nxt = session.pop("oauth_next", "/")
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = "/"
    return redirect(nxt)


@app.route("/auth/logout", methods=["POST"])
def auth_logout():
    session.pop("user", None)
    session.pop("oauth_next", None)
    return redirect(url_for("login_page"))


@app.route("/auth/me")
def auth_me():
    """현재 로그인 사용자 정보 (헤더 표시용)."""
    u = session.get("user")
    if not u:
        return jsonify({"authenticated": False}), 200
    return jsonify({"authenticated": True, "user": u})


# 브라우저·크롤러가 기본으로 요청하는 경로 (운영 로그 404 정리, 2026-11-10)
@app.route("/favicon.ico")
def favicon_ico():
    from flask import send_from_directory
    resp = send_from_directory(os.path.join(BASE_DIR, "static", "img"), "favicon.png", mimetype="image/png")
    resp.headers["Cache-Control"] = "public, max-age=604800"
    return resp


@app.route("/robots.txt")
def robots_txt():
    # 화면은 허용, API(무거운 계산·데이터 원본)는 크롤 제외
    return app.response_class("User-agent: *\nDisallow: /api/\n", mimetype="text/plain")


@app.route("/health")
def health():
    return jsonify({"ok": True})


def _init_default_squads():
    """kleague_players_2026.json 을 읽어 팀별 기본 스쿼드 파일을 생성한다."""
    players_file = os.path.join(BASE_DIR, "data", "kleague_players_2026.json")
    if not os.path.exists(players_file):
        return
    with open(players_file, "r", encoding="utf-8") as f:
        all_data = json.load(f)
    now = datetime.now().isoformat()
    for team_id, tdata in all_data.items():
        fpath = os.path.join(SQUADS_DIR, f"default_{team_id}.json")
        if os.path.exists(fpath):       # 이미 있으면 덮어쓰지 않음
            continue
        players = [{"number": p["number"], "name": p["name"], "position": p.get("position",""), "height": p.get("height",0), "weight": p.get("weight",0), "dob": p.get("dob","")} for p in tdata.get("players", [])]
        data = {
            "id": f"default_{team_id}",
            "teamId": team_id,
            "name": f"2026 시즌 ({tdata.get('team_name', team_id)})",
            "players": players,
            "createdAt": now,
            "updatedAt": now,
        }
        with open(fpath, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

_init_default_squads()

# ── K리그 2026 팀 데이터 (K리그 데이터 포털 기준) ─────────
TEAMS = [
    # K1 리그 (12팀)
    # border_home: HOME 킷 아이콘 테두리색 / border_away: AWAY 킷 아이콘 테두리색
    {"id": "ulsan",    "sofascore_id": 7653,  "name": "울산 HD FC",        "short": "울산",   "league": "K1", "primary": "#1d5fa5", "secondary": "#ffffff", "accent": "#f2a900", "emblem": "emblem_K01.png", "border_home": "#fbf500", "border_away": "#6294c1"},
    {"id": "pohang",   "sofascore_id": 7650,  "name": "포항 스틸러스",      "short": "포항",   "league": "K1", "primary": "#d41123", "secondary": "#ffffff", "accent": "#ffffff", "emblem": "emblem_K03.png", "border_home": "#191e24", "border_away": "#c70027"},
    {"id": "jeju",     "sofascore_id": 7649,  "name": "제주 유나이티드",     "short": "제주",   "league": "K1", "primary": "#f47920", "secondary": "#ffffff", "accent": "#ffffff", "emblem": "emblem_K04.png", "border_home": "#121928", "border_away": "#121928"},
    {"id": "jeonbuk",  "sofascore_id": 6908,  "name": "전북 현대 모터스",    "short": "전북",   "league": "K1", "primary": "#0a4436", "secondary": "#ffffff", "accent": "#ffd700", "emblem": "emblem_K05.png", "border_home": "#50b79a", "border_away": "#214b4f"},
    {"id": "fcseoul",  "sofascore_id": 7646,  "name": "FC 서울",           "short": "서울",   "league": "K1", "primary": "#ef3744", "secondary": "#e8e7ef", "accent": "#ffd700", "emblem": "emblem_K09.png", "border_home": "#161516", "border_away": "#1f2125"},
    {"id": "daejeon",  "sofascore_id": 7645,  "name": "대전 하나 시티즌",    "short": "대전",   "league": "K1", "primary": "#059a86", "secondary": "#ffffff", "accent": "#ffffff", "emblem": "emblem_K10.png", "border_home": "#771e34", "border_away": "#771e34"},
    {"id": "incheon",  "sofascore_id": 7648,  "name": "인천 유나이티드",     "short": "인천",   "league": "K1", "primary": "#01a0fc", "secondary": "#bac6d4", "accent": "#ffffff", "emblem": "emblem_K18.png", "border_home": "#1f2521", "border_away": "#52b3f7"},
    {"id": "gangwon",  "sofascore_id": 34220, "name": "강원 FC",           "short": "강원",   "league": "K1", "primary": "#f55947", "secondary": "#e4e3f3", "accent": "#f47920", "emblem": "emblem_K21.png", "border_home": "#191e24", "border_away": "#191e24"},
    {"id": "gwangju",  "sofascore_id": 48912, "name": "광주 FC",           "short": "광주",   "league": "K1", "primary": "#f3ad02", "secondary": "#e4e3ed", "accent": "#000000", "emblem": "emblem_K22.png", "border_home": "#121621", "border_away": "#0f1b2f"},
    {"id": "bucheon",  "sofascore_id": 92539, "name": "부천 FC 1995",      "short": "부천",   "league": "K1", "primary": "#8e272b", "secondary": "#e1d8db", "accent": "#ffffff", "emblem": "emblem_K26.png", "border_home": "#170f0c", "border_away": "##a31822"},
    {"id": "anyang",   "sofascore_id": 32675, "name": "FC 안양",           "short": "안양",   "league": "K1", "primary": "#501b85", "secondary": "#ffffff", "accent": "#ffd700", "emblem": "emblem_K27.png", "border_home": "#ffffff", "border_away": "#501b85"},
    {"id": "gimcheon", "sofascore_id": 7647,  "name": "김천 상무 FC",       "short": "김천",   "league": "K1", "primary": "#df242b", "secondary": "#eeeeee", "accent": "#ffffff", "emblem": "emblem_K35.png", "border_home": "#1d1e2e", "border_away": "#262d3d"},
    # K2 리그 (17팀)
    {"id": "suwon",    "sofascore_id": 7652,  "name": "수원 삼성 블루윙즈",  "short": "수원",   "league": "K2", "primary": "#2553a5", "secondary": "#e7e6ec", "accent": "#c8102e", "emblem": "emblem_K02.png", "border_home": "#253052", "border_away": "#1f4183"},
    {"id": "busan",    "sofascore_id": 7642,  "name": "부산 아이파크",      "short": "부산",   "league": "K2", "primary": "#b4050f", "secondary": "#b7c6ca", "accent": "#ffffff", "emblem": "emblem_K06.png", "border_home": "#120d11", "border_away": "#ffffff"},
    {"id": "jeonnam",  "sofascore_id": 7643,  "name": "전남 드래곤즈",      "short": "전남",   "league": "K2", "primary": "#fbea09", "secondary": "#f0f0f2", "accent": "#000000", "emblem": "emblem_K07.png", "border_home": "#000000", "border_away": "#000000"},
    {"id": "seongnam", "sofascore_id": 7651,  "name": "성남 FC",           "short": "성남",   "league": "K2", "primary": "#0e131b", "secondary": "#ffffff", "accent": "#ffffff", "emblem": "emblem_K08.png", "border_home": "#ffffff", "border_away": "#1a222d"},
    {"id": "daegu",    "sofascore_id": 7644,  "name": "대구 FC",           "short": "대구",   "league": "K2", "primary": "#86c5e8", "secondary": "#e2e5ea", "accent": "#ffffff", "emblem": "emblem_K17.png", "border_home": "#e2e5ea", "border_away": "#86c5e8"},
    {"id": "gyeongnam","sofascore_id": 22020,  "name": "경남 FC",           "short": "경남",   "league": "K2", "primary": "#ac101b", "secondary": "#d9d9d9", "accent": "#ffffff", "emblem": "emblem_K20.png", "border_home": "#121211", "border_away": "#121211"},
    {"id": "suwon_fc", "sofascore_id": 41261, "name": "수원 FC",           "short": "수원FC", "league": "K2", "primary": "#07306a", "secondary": "#cac3c3", "accent": "#ffffff", "emblem": "emblem_K29.png", "border_home": "#c9232e", "border_away": "#0b3972"},
    {"id": "seouland", "sofascore_id": 189422, "name": "서울 이랜드 FC",     "short": "이랜드", "league": "K2", "primary": "#030a1b", "secondary": "#d7dddd", "accent": "#1e3a8a", "emblem": "emblem_K31.png", "border_home": "#051025", "border_away": "#051025"},
    {"id": "ansan",    "sofascore_id": 248375, "name": "안산 그리너스 FC",    "short": "안산",   "league": "K2", "primary": "#0087a7", "secondary": "#eaedf4", "accent": "#ffd700", "emblem": "emblem_K32.png", "border_home": "#272c3d", "border_away": "#00677f"},
    {"id": "asan",     "sofascore_id": 339827, "name": "충남 아산 FC",       "short": "아산",   "league": "K2", "primary": "#12122c", "secondary": "#dfdfdf", "accent": "#e30613", "emblem": "emblem_K34.png", "border_home": "#d3a84c", "border_away": "#d3a84c"},
    {"id": "gimpo",    "sofascore_id": 195172, "name": "김포 FC",           "short": "김포",   "league": "K2", "primary": "#78bc36", "secondary": "#ebebeb", "accent": "#ffffff", "emblem": "emblem_K36.png", "border_home": "#0f2716", "border_away": "#0f2716"},
    {"id": "cheongju", "sofascore_id": 314293, "name": "충북 청주 FC",       "short": "청주",   "league": "K2", "primary": "#0d1026", "secondary": "#f0f0f0", "accent": "#ffffff", "emblem": "emblem_K37.png", "border_home": "#ae1d25", "border_away": "#0d1026"},
    {"id": "cheonan",  "sofascore_id": 41263,  "name": "천안 시티 FC",       "short": "천안",   "league": "K2", "primary": "#3e8fb3", "secondary": "#e2e2e2", "accent": "#e30613", "emblem": "emblem_K38.png", "border_home": "#201d1d", "border_away": "#3e8fb3"},
    {"id": "hwaseong", "sofascore_id": 195174, "name": "화성 FC",           "short": "화성",   "league": "K2", "primary": "#d45820", "secondary": "#ffffff", "accent": "#ffffff", "emblem": "emblem_K39.png", "border_home": "#fbf5f6", "border_away": "#090811"},
    {"id": "paju",     "sofascore_id": 314294, "name": "파주 시민축구단",     "short": "파주",   "league": "K2", "primary": "#042ba0", "secondary": "#f8f8f8", "accent": "#c8102e", "emblem": "emblem_K40.png", "border_home": "#d381a2", "border_away": "#d381a2"},
    {"id": "gimhae",   "sofascore_id": 41260,  "name": "김해 FC",           "short": "김해",   "league": "K2", "primary": "#ac0d0e", "secondary": "#f3f3f3", "accent": "#ffd700", "emblem": "emblem_K41.png", "border_home": "#2c2c2c", "border_away": "#bba473"},
    {"id": "yongin",   "sofascore_id": 41266,  "name": "용인 시민축구단",     "short": "용인",   "league": "K2", "primary": "#910c26", "secondary": "#dddddd", "accent": "#ffd700", "emblem": "emblem_K42.png", "border_home": "#54bfe1", "border_away": "#8c0e29"},
    # K3 리그 및 기타 (팀명 표시 전용)
    {"id": "siheung",  "sofascore_id": 346812, "name": "시흥 시티",           "short": "시흥",   "league": "K3", "primary": "#000000", "secondary": "#ffffff", "accent": "#ffffff", "emblem": "", "border_home": "#000000", "border_away": "#000000"},
    {"id": "gyeongju", "sofascore_id": 41257,  "name": "경주 KHNP",          "short": "경주",   "league": "K3", "primary": "#000000", "secondary": "#ffffff", "accent": "#ffffff", "emblem": "", "border_home": "#000000", "border_away": "#000000"},
    {"id": "gangneung","sofascore_id": 41258,  "name": "강릉 시티 FC",        "short": "강릉",   "league": "K3", "primary": "#000000", "secondary": "#ffffff", "accent": "#ffffff", "emblem": "", "border_home": "#000000", "border_away": "#000000"},
    {"id": "mokpo",    "sofascore_id": 41259,  "name": "FC 목포",            "short": "목포",   "league": "K3", "primary": "#000000", "secondary": "#ffffff", "accent": "#ffffff", "emblem": "", "border_home": "#000000", "border_away": "#000000"},
    {"id": "changwon", "sofascore_id": 41262,  "name": "창원 시티 FC",        "short": "창원",   "league": "K3", "primary": "#000000", "secondary": "#ffffff", "accent": "#ffffff", "emblem": "", "border_home": "#000000", "border_away": "#000000"},
    {"id": "dj_korail","sofascore_id": 41264,  "name": "대전 코레일",         "short": "코레일", "league": "K3", "primary": "#000000", "secondary": "#ffffff", "accent": "#ffffff", "emblem": "", "border_home": "#000000", "border_away": "#000000"},
    {"id": "jinju",    "sofascore_id": 376197, "name": "진주 시민 FC",        "short": "진주",   "league": "K3", "primary": "#000000", "secondary": "#ffffff", "accent": "#ffffff", "emblem": "", "border_home": "#000000", "border_away": "#000000"},
    {"id": "seosan",   "sofascore_id": 1169779,"name": "서산 시민 FC",        "short": "서산",   "league": "K3", "primary": "#000000", "secondary": "#ffffff", "accent": "#ffffff", "emblem": "", "border_home": "#000000", "border_away": "#000000"},
    {"id": "jincheon", "sofascore_id": 1169782,"name": "진천 HR FC",         "short": "진천",   "league": "K3", "primary": "#000000", "secondary": "#ffffff", "accent": "#ffffff", "emblem": "", "border_home": "#000000", "border_away": "#000000"},
]


@app.route("/api/leagues")
def get_leagues():
    """지원 리그 목록 반환 — 프론트 리그 스위처용. seasons = 리그별 시즌 선택지(최신순, 단일 연도/유럽식 표기)."""
    def seasons(cfg):
        cal = cfg.get("calendar_year")
        ys = sorted(cfg.get("season_ids", {}), reverse=True)
        return [{"year": y, "label": str(y) if cal else f"{y}/{str(y + 1)[2:]}"} for y in ys]

    def has_data(code):
        """해외 리그는 DB에 팀이 있을 때만 노출 — 등록만 하고 수집 전인 리그(예: 브라질)가 빈 화면으로 뜨지 않게."""
        if code == "kleague":
            return True
        path = _league_db_path(code)
        if not os.path.exists(path):
            return False
        try:
            c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                return (c.execute("SELECT COUNT(*) FROM teams").fetchone() or [0])[0] > 0
            finally:
                c.close()
        except sqlite3.Error:
            return False

    def has_squad_value(code):
        """Transfermarkt 연결 선수가 있는 리그 — '스쿼드 가치' 섹션 노출."""
        if code == "kleague" or not os.path.exists(TM_DB_PATH):
            return False
        try:
            c = sqlite3.connect(f"file:{TM_DB_PATH}?mode=ro", uri=True)
            try:
                return c.execute("SELECT 1 FROM tm_map WHERE league_code = ? LIMIT 1", (code,)).fetchone() is not None
            finally:
                c.close()
        except sqlite3.Error:
            return False

    def has_team_xg(code):
        """경기별 팀 xG(API-Football /fixtures/statistics, match_team_stats)가 있는 해외 리그 — '팀 xG' 섹션 노출."""
        if code == "kleague":
            return False
        path = _league_db_path(code)
        if not os.path.exists(path):
            return False
        try:
            c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                return c.execute("SELECT 1 FROM match_team_stats WHERE xg IS NOT NULL LIMIT 1").fetchone() is not None
            finally:
                c.close()
        except sqlite3.Error:
            return False

    def has_shotmap(code):
        """SofaScore 슈팅맵·평균 위치가 있는 해외 리그(현재 J1, collect_sofascore_overseas.py) — '팀 슈팅·진형' 섹션 노출."""
        if code == "kleague":
            return False
        path = _league_db_path(code)
        if not os.path.exists(path):
            return False
        try:
            c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                return c.execute("SELECT 1 FROM match_shotmap LIMIT 1").fetchone() is not None
            finally:
                c.close()
        except sqlite3.Error:
            return False

    return jsonify([
        {
            "code":  code,
            "label": cfg["label"],
            "flag":  cfg["flag"],
            "tournaments": cfg["tournaments"],
            "seasons": seasons(cfg),
            "country": cfg.get("country"),
            "tier": cfg.get("tier", 1),
            "standingsOnly": bool(cfg.get("standings_only")),
            "hasShotmap": has_shotmap(code),
            "hasTeamXg": has_team_xg(code),
            "hasSquadValue": has_squad_value(code),
        }
        for code, cfg in LEAGUE_REGISTRY.items() if has_data(code)
    ])


@app.route("/api/teams")
def teams():
    return jsonify(TEAMS)


PLAYER_STEP = 0.16  # 선수 간 고정 세로 간격

# 포메이션별 행 x-좌표 기준값 (GK 제외, 각 행의 공격 방향 깊이)
# 각 포메이션의 전술적 특성을 반영한 행 간 거리 — 등간격 대신 실측 기반 조정
FORMATION_ROW_X = {
    "4-4-2":   [0.15, 0.33, 0.47],          # DF · MF · FW
    "4-3-3":   [0.15, 0.33, 0.47],          # DF · MF(3) · FW(3)
    "3-4-3":   [0.15, 0.33, 0.47],          # DF(3) · MF(4) · FW(3)
    "4-2-3-1": [0.15, 0.26, 0.38, 0.47],   # DF · CDM(2) · AM(3) · ST — CDM이 DF 블록에 밀착
    "4-1-4-1": [0.15, 0.23, 0.36, 0.47],   # DF · CDM(1) · MF(4) · ST — CDM이 DF 바로 앞
    "3-5-2":   [0.15, 0.35, 0.47],          # DF(3) · MF(5) · FW(2)
    "5-4-1":   [0.15, 0.35, 0.47],          # DF(5) · MF(4) · ST
    "5-3-2":   [0.15, 0.33, 0.47],          # DF(5) · MF(3) · FW(2)
    "3-4-2-1": [0.15, 0.27, 0.39, 0.47],   # DF(3) · MF(4) · AM(2) · ST
    "3-4-1-2": [0.15, 0.27, 0.39, 0.47],   # DF(3) · MF(4) · AM(1) · FW(2)
    "4-5-1":   [0.15, 0.35, 0.47],          # DF · MF(5) · ST
    "4-4-1-1": [0.15, 0.27, 0.39, 0.47],   # DF · MF(4) · AM · ST
    "3-1-4-2": [0.15, 0.23, 0.35, 0.47],   # DF(3) · CDM · MF(4) · FW(2)
    "4-1-3-2": [0.15, 0.23, 0.35, 0.47],   # DF · CDM · MF(3) · FW(2)
    "3-2-4-1": [0.15, 0.26, 0.38, 0.47],   # DF(3) · DM(2) · MF(4) · ST
    "4-3-1-2": [0.15, 0.27, 0.39, 0.47],   # DF · MF(3) · AM · FW(2)
    "4-3-2-1": [0.15, 0.27, 0.39, 0.47],   # DF · MF(3) · AM(2) · ST
    "4-2-2-2": [0.15, 0.26, 0.37, 0.47],   # DF · DM(2) · MF(2) · FW(2)
    "3-5-1-1": [0.15, 0.30, 0.40, 0.47],   # DF(3) · MF(5) · AM · ST
    "3-3-3-1": [0.15, 0.27, 0.38, 0.47],   # DF(3) · MF(3) · AM(3) · ST
    "5-2-3":   [0.15, 0.33, 0.47],          # DF(5) · MF(2) · FW(3)
}

def compute_formation(formation_str):
    """포메이션 문자열 → 선수 좌표(0~1 정규화). FORMATION_ROW_X 기준값 우선 적용."""
    rows = [int(x) for x in formation_str.split("-")]
    positions = []

    positions.append({"x": 0.05, "y": 0.5})

    row_xs = FORMATION_ROW_X.get(formation_str)
    num_rows = len(rows)

    for row_idx, count in enumerate(rows):
        if row_xs and row_idx < len(row_xs):
            x = row_xs[row_idx]
        else:
            # 기준값 없는 포메이션: 0.15~0.47 등간격 fallback
            x = 0.15 + (row_idx / max(num_rows - 1, 1)) * 0.32

        for player_idx in range(count):
            if count == 1:
                y = 0.5
            else:
                total_h = min((count - 1) * PLAYER_STEP, 0.80)
                step = total_h / (count - 1)
                start = 0.5 - total_h / 2
                y = start + player_idx * step
            positions.append({"x": round(x, 3), "y": round(y, 3)})

    return positions


# 데이터 수집 대상에서 항상 제외할 매치 (synthetic event — lineup/avg/shot 없음).
# matches-by-date 목록과 event_id endpoint들이 함께 사용.
EXCLUDED_EVENT_IDS = {90333089}  # 2026-02-21 슈퍼컵 전북 vs 대전
EXCLUDED_EVENT_IDS_SQL = "(" + ",".join(str(i) for i in EXCLUDED_EVENT_IDS) + ")"


# ── 현재 시즌 (2027 전환 대비, 2026-11-10) ──────────────────────────────────
# '2026' 하드코딩 대신 DB의 마지막 종료 K1/K2 경기 연도. 달력 연도가 아니라 경기 기준이라
# 1~2월 비시즌에는 직전 시즌(2026)이 유지되고, 2027 첫 경기가 끝나면 자동으로 넘어간다.
_SEASON_CACHE = {"ts": 0.0, "v": None}


def _current_season():
    now = time.time()
    if _SEASON_CACHE["v"] and now - _SEASON_CACHE["ts"] < 600:
        return _SEASON_CACHE["v"]
    v = None
    try:
        conn = sqlite3.connect(DB_PATH)
        try:
            r = conn.execute("""SELECT MAX(date_ts) FROM events
                                WHERE tournament_id IN (410, 777) AND home_score IS NOT NULL""").fetchone()
        finally:
            conn.close()
        if r and r[0]:
            v = datetime.fromtimestamp(r[0]).strftime("%Y")
    except sqlite3.Error:
        pass
    v = v or str(datetime.now().year)
    _SEASON_CACHE.update(ts=now, v=v)
    return v


def _season_window(n):
    """현재 시즌 포함 최근 n개 시즌 연도 문자열 (예: n=3 → ['2024','2025','2026'])."""
    s = int(_current_season())
    return [str(y) for y in range(s - n + 1, s + 1)]


POSITION_LABELS = {
    "4-4-2": ["GK", "LB", "CB", "CB", "RB", "LM", "CM", "CM", "RM", "ST", "ST"],
    "4-3-3": ["GK", "LB", "CB", "CB", "RB", "CM", "CM", "CM", "LW", "ST", "RW"],
    "3-5-2": ["GK", "CB", "CB", "CB", "LM", "CM", "CDM", "CM", "RM", "ST", "ST"],
    "4-2-3-1": ["GK", "LB", "CB", "CB", "RB", "CDM", "CDM", "LW", "AM", "RW", "ST"],
    "4-1-4-1": ["GK", "LB", "CB", "CB", "RB", "CDM", "LM", "CM", "CM", "RM", "ST"],
    "3-4-3": ["GK", "CB", "CB", "CB", "LM", "CM", "CM", "RM", "LW", "ST", "RW"],
    "5-3-2": ["GK", "LWB", "CB", "CB", "CB", "RWB", "CM", "CM", "CM", "ST", "ST"],
    "5-4-1": ["GK", "LWB", "CB", "CB", "CB", "RWB", "LM", "CM", "CM", "RM", "ST"],
    "4-5-1":   ["GK", "LB", "CB", "CB", "RB", "LM", "CM", "CM", "CM", "RM", "ST"],
    "3-4-2-1": ["GK", "CB", "CB", "CB", "LM", "CM", "CM", "RM", "LW", "RW", "ST"],
    "3-4-1-2": ["GK", "CB", "CB", "CB", "LM", "CM", "CM", "RM", "AM", "ST", "ST"],
    "4-4-1-1": ["GK", "LB", "CB", "CB", "RB", "LM", "CM", "CM", "RM", "AM", "ST"],
    "3-1-4-2": ["GK", "CB", "CB", "CB", "CDM", "LM", "CM", "CM", "RM", "ST", "ST"],
}

def mirror_labels(labels):
    result = []
    for label in labels:
        if label.startswith("L"):
            result.append("R" + label[1:])
        elif label.startswith("R"):
            result.append("L" + label[1:])
        else:
            result.append(label)
    return result


FORMATIONS = {}
for name in POSITION_LABELS:
    team_a = compute_formation(name)
    team_b = [{"x": round(1.0 - p["x"], 3), "y": p["y"]} for p in compute_formation(name)]
    FORMATIONS[name] = {
        "teamA": team_a,
        "teamB": team_b,
        "labelsA": POSITION_LABELS[name],
        "labelsB": mirror_labels(POSITION_LABELS[name]),
    }


@app.route("/")
def index():
    resp = app.make_response(render_template("index.html", current_user=session.get("user"),
                                             season=_current_season()))
    # index.html은 cache-bust 위해 항상 새로 받게 — query(?v=N)는 정적 파일에서 immutable 캐시
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


@app.route("/leagues")
def leagues_page():
    resp = app.make_response(render_template("leagues.html", current_user=session.get("user")))
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


@app.route("/api/formations")
def formations():
    return jsonify(FORMATIONS)


@app.route("/api/saves", methods=["GET"])
def list_saves():
    saves = []
    for fname in os.listdir(SAVES_DIR):
        if not fname.endswith(".json"):
            continue
        fpath = os.path.join(SAVES_DIR, fname)
        with open(fpath, "r", encoding="utf-8") as f:
            data = json.load(f)
        saves.append({
            "id": data["id"],
            "name": data["name"],
            "formation": data.get("formation", ""),
            "createdAt": data.get("createdAt", ""),
            "updatedAt": data.get("updatedAt", ""),
        })
    saves.sort(key=lambda s: s["updatedAt"], reverse=True)
    return jsonify(saves)


import re
_SAFE_ID_RE = re.compile(r'^[a-zA-Z0-9_\-]+$')

def _safe_path(base_dir, file_id):
    """파일 ID를 검증하고 안전한 절대 경로를 반환한다. 경로 탈출 시 None."""
    if not file_id or not _SAFE_ID_RE.match(file_id):
        return None
    fpath = os.path.normpath(os.path.join(base_dir, f"{file_id}.json"))
    if not fpath.startswith(os.path.normpath(base_dir)):
        return None
    return fpath


_PAYLOAD_MAX_STR, _PAYLOAD_MAX_LIST, _PAYLOAD_MAX_DEPTH, _PAYLOAD_MAX_NODES = 100, 1000, 8, 20000


def _payload_problem(body):
    """saves/squads 쓰기 본문 검증 — 공개 모드에서 누구나 쓸 수 있어 저장형 XSS·과대 입력을 막는다.
    형식(키·구조)은 바꾸지 않고 '거부'만 한다(기존 저장 파일 호환). 문제 없으면 None, 있으면 사유 문자열.
    규칙: 본문은 객체 · 모든 문자열 ≤ 100자이고 '<' '>' 금지 · 목록 ≤ 1000개 · 깊이 ≤ 8 · 전체 노드 ≤ 20000.
    (기존 파일 최대: 문자열 26자, 목록 52개 — 2026-11-03 확인)"""
    if not isinstance(body, dict):
        return "body must be a JSON object"
    count = 0
    stack = [(body, 0)]
    while stack:
        o, depth = stack.pop()
        count += 1
        if count > _PAYLOAD_MAX_NODES or depth > _PAYLOAD_MAX_DEPTH:
            return "payload too large or too deep"
        if isinstance(o, str):
            if len(o) > _PAYLOAD_MAX_STR:
                return f"string longer than {_PAYLOAD_MAX_STR}"
            if "<" in o or ">" in o:
                return "'<' and '>' are not allowed"
        elif isinstance(o, list):
            if len(o) > _PAYLOAD_MAX_LIST:
                return f"list longer than {_PAYLOAD_MAX_LIST}"
            stack.extend((x, depth + 1) for x in o)
        elif isinstance(o, dict):
            for k, v in o.items():
                if len(k) > _PAYLOAD_MAX_STR or "<" in k or ">" in k:
                    return "invalid key"
                stack.append((v, depth + 1))
        elif not (o is None or isinstance(o, (bool, int, float))):
            return "unsupported value type"
    return None


# 공개 모드 쓰기 남용(디스크 채우기·기본 데이터 삭제) 방지 — 2026-11-04
#   사용자가 API로 만든 파일은 uuid 앞 8자리 이름, 그 외(default_*·{팀}_2026)는 배포에 포함된 기본 스쿼드.
_USER_FILE_RE = re.compile(r'^[0-9a-f]{8}\.json$')
_MAX_SAVES, _MAX_USER_SQUADS = 500, 300


def _user_file_count(base_dir):
    return sum(1 for f in os.listdir(base_dir) if _USER_FILE_RE.match(f))


@app.route("/api/saves", methods=["POST"])
@login_required_api
def create_save():
    body = request.get_json(silent=True)
    bad = _payload_problem(body)
    if bad:
        return jsonify({"error": bad}), 400
    if _user_file_count(SAVES_DIR) >= _MAX_SAVES:
        return jsonify({"error": "저장 개수 상한에 도달했습니다. 기존 전술을 삭제한 뒤 다시 저장하세요."}), 429
    save_id = str(uuid.uuid4())[:8]
    now = datetime.now().isoformat()
    data = {
        "id": save_id,
        "name": body.get("name", "Untitled"),
        "formation": body.get("formation", ""),
        "players": body.get("players", []),
        "lines": body.get("lines", body.get("arrows", [])),
        "teamAId": body.get("teamAId"),
        "teamBId": body.get("teamBId"),
        "createdAt": now,
        "updatedAt": now,
    }
    fpath = _safe_path(SAVES_DIR, save_id)
    if not fpath:
        return jsonify({"error": "Invalid ID"}), 400
    with open(fpath, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return jsonify(data), 201


@app.route("/api/saves/<save_id>", methods=["GET"])
def get_save(save_id):
    fpath = _safe_path(SAVES_DIR, save_id)
    if not fpath or not os.path.exists(fpath):
        return jsonify({"error": "Not found"}), 404
    with open(fpath, "r", encoding="utf-8") as f:
        data = json.load(f)
    return jsonify(data)


@app.route("/api/saves/<save_id>", methods=["PUT"])
@login_required_api
def update_save(save_id):
    fpath = _safe_path(SAVES_DIR, save_id)
    if not fpath or not os.path.exists(fpath):
        return jsonify({"error": "Not found"}), 404
    body = request.get_json(silent=True)
    bad = _payload_problem(body)
    if bad:
        return jsonify({"error": bad}), 400
    with open(fpath, "r", encoding="utf-8") as f:
        existing = json.load(f)
    existing["name"] = body.get("name", existing["name"])
    existing["formation"] = body.get("formation", existing["formation"])
    existing["players"] = body.get("players", existing["players"])
    existing["lines"] = body.get("lines", existing.get("lines", existing.get("arrows", [])))
    existing["teamAId"] = body.get("teamAId", existing.get("teamAId"))
    existing["teamBId"] = body.get("teamBId", existing.get("teamBId"))
    existing["updatedAt"] = datetime.now().isoformat()
    with open(fpath, "w", encoding="utf-8") as f:
        json.dump(existing, f, ensure_ascii=False, indent=2)
    return jsonify(existing)


@app.route("/api/saves/<save_id>", methods=["DELETE"])
@login_required_api
def delete_save(save_id):
    fpath = _safe_path(SAVES_DIR, save_id)
    if not fpath or not os.path.exists(fpath):
        return jsonify({"error": "Not found"}), 404
    os.remove(fpath)
    return jsonify({"ok": True})


# ── 스쿼드(선수 명단) API ──────────────────────────────────
@app.route("/api/squads", methods=["GET"])
def list_squads():
    team_id = request.args.get("teamId")
    squads = []
    for fname in os.listdir(SQUADS_DIR):
        if not fname.endswith(".json"):
            continue
        fpath = os.path.join(SQUADS_DIR, fname)
        with open(fpath, "r", encoding="utf-8") as f:
            data = json.load(f)
        if team_id and data.get("teamId") != team_id:
            continue
        squads.append({
            "id": data["id"],
            "teamId": data["teamId"],
            "name": data["name"],
            "playerCount": len(data.get("players", [])),
            "updatedAt": data.get("updatedAt", ""),
            "builtin": not _USER_FILE_RE.match(fname),
        })
    squads.sort(key=lambda s: s["updatedAt"], reverse=True)
    return jsonify(squads)


@app.route("/api/squads", methods=["POST"])
@login_required_api
def create_squad():
    body = request.get_json(silent=True)
    bad = _payload_problem(body)
    if bad:
        return jsonify({"error": bad}), 400
    if _user_file_count(SQUADS_DIR) >= _MAX_USER_SQUADS:
        return jsonify({"error": "스쿼드 개수 상한에 도달했습니다. 기존 스쿼드를 삭제한 뒤 다시 저장하세요."}), 429
    squad_id = str(uuid.uuid4())[:8]
    now = datetime.now().isoformat()
    data = {
        "id": squad_id,
        "teamId": body.get("teamId", ""),
        "name": body.get("name", "Untitled"),
        "players": body.get("players", []),
        "createdAt": now,
        "updatedAt": now,
    }
    fpath = _safe_path(SQUADS_DIR, squad_id)
    if not fpath:
        return jsonify({"error": "Invalid ID"}), 400
    with open(fpath, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return jsonify(data), 201


@app.route("/api/squads/<squad_id>", methods=["GET"])
def get_squad(squad_id):
    # 직접 파일명으로 시도
    fpath = _safe_path(SQUADS_DIR, squad_id)
    if not fpath:
        return jsonify({"error": "Invalid ID"}), 400
    if not os.path.exists(fpath):
        # 내부 id로 스캔 (safe: listdir은 SQUADS_DIR 내부만 탐색)
        fpath = None
        for fname in os.listdir(SQUADS_DIR):
            if not fname.endswith(".json"):
                continue
            candidate = os.path.join(SQUADS_DIR, fname)
            with open(candidate, "r", encoding="utf-8") as f:
                d = json.load(f)
            if d.get("id") == squad_id:
                fpath = candidate
                break
    if not fpath:
        return jsonify({"error": "Not found"}), 404
    with open(fpath, "r", encoding="utf-8") as f:
        data = json.load(f)
    return jsonify(data)


@app.route("/api/squads/<squad_id>", methods=["DELETE"])
@login_required_api
def delete_squad(squad_id):
    # 직접 파일명으로 시도
    fpath = _safe_path(SQUADS_DIR, squad_id)
    if not fpath:
        return jsonify({"error": "Invalid ID"}), 400
    if not os.path.exists(fpath):
        # 내부 id로 스캔
        fpath = None
        for fname in os.listdir(SQUADS_DIR):
            if not fname.endswith(".json"):
                continue
            candidate = os.path.join(SQUADS_DIR, fname)
            with open(candidate, "r", encoding="utf-8") as f:
                d = json.load(f)
            if d.get("id") == squad_id:
                fpath = candidate
                break
    if not fpath:
        return jsonify({"error": "Not found"}), 404
    if not _USER_FILE_RE.match(os.path.basename(fpath)):
        return jsonify({"error": "기본 스쿼드는 삭제할 수 없습니다."}), 403
    os.remove(fpath)
    return jsonify({"ok": True})


# ── 경기 결과 / H2H / 팀 스탯 API ──────────────────────
RESULTS_FILE  = os.path.join(BASE_DIR, "data", "kleague_results_2026.json")
H2H_FILE      = os.path.join(BASE_DIR, "data", "kleague_h2h.json")
STATS_FILE    = os.path.join(BASE_DIR, "data", "kleague_team_stats.json")

@app.route("/api/results")
@cached_response(ttl=3600)
def get_results():
    team_id = request.args.get("teamId")
    if not os.path.exists(RESULTS_FILE):
        return jsonify([])
    with open(RESULTS_FILE, "r", encoding="utf-8") as f:
        all_results = json.load(f)
    if team_id:
        return jsonify(all_results.get(team_id, []))
    return jsonify(all_results)

@app.route("/api/h2h")
@cached_response(ttl=3600)
def get_h2h():
    team_a = request.args.get("teamA")
    team_b = request.args.get("teamB")
    if not team_a or not team_b:
        return jsonify({"error": "teamA and teamB required"}), 400
    if not os.path.exists(H2H_FILE):
        return jsonify({"w": 0, "d": 0, "l": 0, "total": 0})
    with open(H2H_FILE, "r", encoding="utf-8") as f:
        h2h = json.load(f)
    key = f"{team_a}|{team_b}"
    return jsonify(h2h.get(key, {"w": 0, "d": 0, "l": 0, "total": 0}))

@app.route("/api/h2h-matches")
@cached_response(ttl=3600)
def get_h2h_matches():
    """두 팀 간 최근 맞대결 경기 목록 + 득점 선수 (events DB 기반)"""
    team_a = request.args.get("teamA")
    team_b = request.args.get("teamB")
    year   = request.args.get("year")            # optional: "2026" 등
    limit  = request.args.get("limit", type=int) # optional: default 10
    if limit is None or limit <= 0 or limit > 100:
        limit = 10
    if not team_a or not team_b:
        return jsonify([])
    info_a = next((t for t in TEAMS if t["id"] == team_a), None)
    info_b = next((t for t in TEAMS if t["id"] == team_b), None)
    if not info_a or not info_b:
        return jsonify([])
    ss_a, ss_b = info_a["sofascore_id"], info_b["sofascore_id"]

    # 팀 리그 기반 tournament_id 결정 (기존 K2 하드코딩 → K1 대응)
    # 두 팀 리그가 다르면 team_a 리그를 기준으로 함 (교차 리그는 맞대결 없음)
    tid = 410 if info_a.get("league") == "K1" else 777

    db_path = DB_PATH
    if not os.path.exists(db_path):
        return jsonify([])

    from datetime import datetime, timezone
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    year_clause = "AND strftime('%Y', datetime(date_ts,'unixepoch','localtime')) = ?" if year else ""
    yp = [year] if year else []

    cur.execute(f"""
        SELECT id, date_ts, home_team_id, away_team_id, home_team_name, away_team_name,
               home_score, away_score
        FROM events
        WHERE tournament_id = ?
          AND home_score IS NOT NULL
          AND ((home_team_id=? AND away_team_id=?) OR (home_team_id=? AND away_team_id=?))
          {year_clause}
        ORDER BY date_ts DESC
        LIMIT ?
    """, (tid, ss_a, ss_b, ss_b, ss_a, *yp, limit))
    rows = cur.fetchall()

    result = []
    for event_id, ts, home_id, away_id, home_name, away_name, hs, as_ in rows:
        date_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        is_home_a = (home_id == ss_a)
        result_a = "W" if (is_home_a and hs > as_) or (not is_home_a and as_ > hs) \
                   else ("D" if hs == as_ else "L")

        # 득점자 + 득점 시간 — goal_events(분 단위) 우선, 없으면 match_player_stats 폴백.
        scorers_home, scorers_away = [], []
        cur.execute("""
            SELECT g.team_id,
                   COALESCE(p.name_ko, g.player_name, p.name) AS name,
                   g.minute, g.added_time, g.is_penalty, g.is_own_goal
            FROM goal_events g
            LEFT JOIN players p ON g.player_id = p.id
            WHERE g.event_id = ?
            ORDER BY g.minute, g.added_time
        """, (event_id,))
        ge_rows = cur.fetchall()
        if ge_rows:
            for tid_g, name, minute, added, is_pen, is_og in ge_rows:
                # 자책골은 득점자 팀(team_id)의 상대팀 득점으로 귀속
                benefit = tid_g if not is_og else (away_id if tid_g == home_id else home_id)
                entry = {"name": name, "minute": minute, "added": added or 0,
                         "pen": bool(is_pen), "og": bool(is_og)}
                (scorers_home if benefit == home_id else scorers_away).append(entry)
        else:
            # 폴백: goal_events 미수집 경기 → 분 정보 없이 득점자만 (자책골 제외)
            cur.execute("""
                SELECT mps.team_id,
                       COALESCE(p.name_ko, mps.player_name, p.name) as name,
                       SUM(mps.goals) as g
                FROM match_player_stats mps
                LEFT JOIN players p ON mps.player_id = p.id
                WHERE mps.event_id = ? AND mps.goals > 0
                GROUP BY mps.player_id, mps.team_id
                ORDER BY mps.team_id, g DESC
            """, (event_id,))
            for r in cur.fetchall():
                entry = {"name": r[1], "goals": r[2]}
                (scorers_home if r[0] == home_id else scorers_away).append(entry)

        result.append({
            "date": date_str,
            "home": home_name,
            "away": away_name,
            "home_score": hs,
            "away_score": as_,
            "result_a": result_a,
            "is_home_a": is_home_a,
            "scorers_home": scorers_home,
            "scorers_away": scorers_away,
        })

    conn.close()
    return jsonify(result)

@app.route("/api/team-stats")
@cached_response(ttl=3600)
def get_team_stats():
    team_id = request.args.get("teamId")
    if not os.path.exists(STATS_FILE):
        return jsonify({})
    with open(STATS_FILE, "r", encoding="utf-8") as f:
        stats = json.load(f)
    if team_id:
        return jsonify(stats.get(team_id, {}))
    return jsonify(stats)


@app.route("/api/team-stats-by-year")
@cached_response(ttl=3600)
def get_team_stats_by_year():
    """연도별 홈/원정 승무패 (match_player_stats DB 기반)"""
    team_id = request.args.get("teamId")
    if not team_id:
        return jsonify({})

    # slug → sofascore_id 변환
    team_info = next((t for t in TEAMS if t["id"] == team_id), None)
    if not team_info:
        return jsonify({})
    ss_id = team_info["sofascore_id"]

    db_path = DB_PATH
    if not os.path.exists(db_path):
        return jsonify({})

    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("""
        SELECT strftime('%Y', datetime(e.date_ts, 'unixepoch', 'localtime')) as year,
               CASE WHEN e.home_team_id = ? THEN 1 ELSE 0 END as is_home,
               COUNT(CASE WHEN (e.home_team_id=? AND e.home_score > e.away_score)
                            OR (e.away_team_id=? AND e.away_score > e.home_score) THEN 1 END) as w,
               COUNT(CASE WHEN e.home_score = e.away_score THEN 1 END) as d,
               COUNT(CASE WHEN (e.home_team_id=? AND e.home_score < e.away_score)
                            OR (e.away_team_id=? AND e.away_score < e.home_score) THEN 1 END) as l,
               COUNT(*) as games,
               SUM(CASE WHEN e.home_team_id=? THEN e.home_score ELSE e.away_score END) as gf,
               SUM(CASE WHEN e.home_team_id=? THEN e.away_score ELSE e.home_score END) as ga
        FROM events e
        WHERE (e.home_team_id = ? OR e.away_team_id = ?)
          AND e.home_score IS NOT NULL
          AND e.tournament_id = 777
        GROUP BY year, is_home
        ORDER BY year, is_home
    """, (ss_id, ss_id, ss_id, ss_id, ss_id, ss_id, ss_id, ss_id, ss_id))
    rows = cur.fetchall()
    conn.close()

    result = {}
    total = {"home": {"w": 0, "d": 0, "l": 0, "games": 0, "gf": 0, "ga": 0},
             "away": {"w": 0, "d": 0, "l": 0, "games": 0, "gf": 0, "ga": 0}}
    for year, is_home, w, d, l, games, gf, ga in rows:
        if year not in result:
            result[year] = {"home": {}, "away": {}}
        key = "home" if is_home else "away"
        result[year][key] = {"w": w, "d": d, "l": l, "games": games, "gf": gf or 0, "ga": ga or 0}
        total[key]["w"] += w
        total[key]["d"] += d
        total[key]["l"] += l
        total[key]["games"] += games
        total[key]["gf"] += gf or 0
        total[key]["ga"] += ga or 0

    result["전체"] = total
    return jsonify(result)


@app.route("/api/team-ranking")
@cached_response(ttl=1800)
def get_team_ranking():
    """현재 시즌(최신 연도) 리그 순위 계산"""
    team_id = request.args.get("teamId")
    team_info = next((t for t in TEAMS if t["id"] == team_id), None)
    if not team_info:
        return jsonify({})
    ss_id = team_info["sofascore_id"]

    db_path = DB_PATH
    if not os.path.exists(db_path):
        return jsonify({})

    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    # 최신 연도 확인
    cur.execute("""
        SELECT MAX(strftime('%Y', datetime(date_ts,'unixepoch','localtime')))
        FROM events WHERE tournament_id = 777
    """)
    row = cur.fetchone()
    latest_year = row[0] if row and row[0] else str(datetime.now().year)

    # 해당 연도 전체 경기
    cur.execute("""
        SELECT home_team_id, away_team_id, home_score, away_score
        FROM events
        WHERE tournament_id = 777
          AND home_score IS NOT NULL
          AND strftime('%Y', datetime(date_ts,'unixepoch','localtime')) = ?
    """, (latest_year,))
    rows = cur.fetchall()
    conn.close()

    # 팀별 집계
    standings = {}
    for home_id, away_id, hs, as_ in rows:
        for tid, gf, ga, is_home in [(home_id, hs, as_, True), (away_id, as_, hs, False)]:
            if tid not in standings:
                standings[tid] = {"w": 0, "d": 0, "l": 0, "gf": 0, "ga": 0, "pts": 0}
            s = standings[tid]
            s["gf"] += gf
            s["ga"] += ga
            if gf > ga:
                s["w"] += 1; s["pts"] += 3
            elif gf == ga:
                s["d"] += 1; s["pts"] += 1
            else:
                s["l"] += 1

    # 정렬: 승점 → 득실차 → 득점
    sorted_teams = sorted(standings.items(),
                          key=lambda x: (x[1]["pts"], x[1]["gf"] - x[1]["ga"], x[1]["gf"]),
                          reverse=True)
    rank = next((i + 1 for i, (tid, _) in enumerate(sorted_teams) if tid == ss_id), None)
    total_teams = len(sorted_teams)
    my = standings.get(ss_id, {})

    return jsonify({
        "rank": rank,
        "total": total_teams,
        "year": latest_year,
        "w": my.get("w", 0),
        "d": my.get("d", 0),
        "l": my.get("l", 0),
        "gf": my.get("gf", 0),
        "ga": my.get("ga", 0),
        "pts": my.get("pts", 0),
    })


@app.route("/api/team-top-players")
@cached_response(ttl=1800)
def get_team_top_players():
    """현재 시즌 팀 득점/어시스트 TOP 3"""
    team_id = request.args.get("teamId")
    team_info = next((t for t in TEAMS if t["id"] == team_id), None)
    if not team_info:
        return jsonify({})
    ss_id = team_info["sofascore_id"]

    db_path = DB_PATH
    if not os.path.exists(db_path):
        return jsonify({})

    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    # 최신 연도
    cur.execute("""
        SELECT MAX(strftime('%Y', datetime(date_ts,'unixepoch','localtime')))
        FROM events WHERE tournament_id = 777
    """)
    row = cur.fetchone()
    latest_year = row[0] if row and row[0] else str(datetime.now().year)

    _ALLOWED_TOP_STATS = {"goals", "assists"}

    def fetch_top(stat_col, limit=3):
        if stat_col not in _ALLOWED_TOP_STATS:
            raise ValueError(f"disallowed stat column: {stat_col}")
        cur.execute(f"""
            SELECT mps.player_id, mps.player_name,
                   COALESCE(p.name_ko, mps.player_name, p.name) as display_name,
                   SUM(mps.{stat_col}) as total
            FROM match_player_stats mps
            JOIN events e ON mps.event_id = e.id
            LEFT JOIN players p ON mps.player_id = p.id
            WHERE mps.team_id = ?
              AND e.tournament_id = 777
              AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) = ?
              AND mps.{stat_col} > 0
            GROUP BY mps.player_id
            ORDER BY total DESC
            LIMIT ?
        """, (ss_id, latest_year, limit))
        return [{"name": row[2], "val": row[3]} for row in cur.fetchall()]

    scorers = fetch_top("goals")
    assisters = fetch_top("assists")
    conn.close()

    return jsonify({"year": latest_year, "scorers": scorers, "assisters": assisters})


@app.route("/api/team-shape")
@cached_response(ttl=3600)
def get_team_shape():
    """팀 평균 진형(Shape) — match_avg_positions(선발) 기반 평균 위치 + 형태 지표.
    좌표: x=공격방향(0 자기골문~100 상대골문), y=좌우(0~100). 리그 평균을 baseline으로 동봉."""
    team_id = request.args.get("teamId")
    team_info = next((t for t in TEAMS if t["id"] == team_id), None)
    if not team_info:
        return jsonify({})
    ss = team_info["sofascore_id"]
    _key, tid = _team_league(ss)
    if not os.path.exists(DB_PATH):
        return jsonify({})
    year = (request.args.get("year") or "").strip()
    yclause, yp = "", []
    if year and year not in ("전체", "all"):
        try:
            ys, ye = _year_range(year)
            yclause = " AND e.date_ts >= ? AND e.date_ts < ?"
            yp = [ys, ye]
        except (ValueError, TypeError):
            pass

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    # 선수별 대표 세부 포지션 그룹(시즌 스코프) → 라인 분류
    detail_map = _player_detail_groups(conn, tid, yclause, tuple(yp))

    def broad(pid):
        g = detail_map.get(pid)
        return DETAIL_TO_BROAD.get(g) if g else None

    # 이 팀의 선발 평균 위치 (avg_positions.is_home가 우리 팀 쪽일 때만)
    rows = conn.execute(f"""
        SELECT a.player_id AS pid, AVG(a.x) AS ax, AVG(a.y) AS ay,
               COUNT(DISTINCT a.event_id) AS g,
               COALESCE(p.name_ko, p.name) AS nm
        FROM match_avg_positions a
        JOIN events e ON e.id = a.event_id
        LEFT JOIN players p ON p.id = a.player_id
        WHERE e.tournament_id = ? AND a.is_substitute = 0
          AND ((a.is_home = 1 AND e.home_team_id = ?) OR (a.is_home = 0 AND e.away_team_id = ?))
          {yclause}
        GROUP BY a.player_id
        HAVING g >= 2
        ORDER BY g DESC, ax
    """, (tid, ss, ss, *yp)).fetchall()

    nodes = []
    for r in rows:
        g = detail_map.get(r["pid"])
        nodes.append({
            "name": r["nm"] or "", "x": round(r["ax"], 1), "y": round(r["ay"], 1),
            "games": r["g"], "detail": g or "", "line": broad(r["pid"]) or "",
        })
    # 진형은 주전 위주 — 출전 많은 상위 14명
    nodes = nodes[:14]

    games_total = conn.execute(f"""
        SELECT COUNT(DISTINCT e.id) FROM events e
        WHERE e.tournament_id = ? AND (e.home_team_id = ? OR e.away_team_id = ?)
          AND e.home_score IS NOT NULL {yclause}
    """, (tid, ss, ss, *yp)).fetchone()[0]

    def shape_metrics(node_list):
        """노드 리스트 → 형태 지표. GK 제외(라인 계산 왜곡 방지)."""
        outfield = [n for n in node_list if n["line"] in ("D", "M", "F")]
        if not outfield:
            return None
        def line_x(L):
            xs = [n["x"] for n in node_list if n["line"] == L]
            return round(sum(xs) / len(xs), 1) if xs else None
        dx, mx, fx = line_x("D"), line_x("M"), line_x("F")
        cx = round(sum(n["x"] for n in outfield) / len(outfield), 1)
        ys = sorted(n["y"] for n in outfield)
        # 팀 폭 = 좌우 10~90 백분위 폭(이상치 완화)
        lo = ys[max(0, int(len(ys) * 0.1))]
        hi = ys[min(len(ys) - 1, int(len(ys) * 0.9))]
        width = round(hi - lo, 1)
        length = round((fx - dx), 1) if (fx is not None and dx is not None) else None
        return {"defLine": dx, "midLine": mx, "fwdLine": fx,
                "centroidX": cx, "width": width, "length": length}

    metrics = shape_metrics(nodes)

    # 리그 평균 baseline — 같은 리그·시즌 전 팀 선발 평균위치를 한 번에 집계
    lrows = conn.execute(f"""
        SELECT a.player_id AS pid, AVG(a.x) AS ax, AVG(a.y) AS ay
        FROM match_avg_positions a
        JOIN events e ON e.id = a.event_id
        WHERE e.tournament_id = ? AND a.is_substitute = 0 {yclause}
        GROUP BY a.player_id, (CASE WHEN a.is_home=1 THEN e.home_team_id ELSE e.away_team_id END)
        HAVING COUNT(DISTINCT a.event_id) >= 2
    """, (tid, *yp)).fetchall()
    lnodes = [{"x": round(r["ax"], 1), "y": round(r["ay"], 1), "line": broad(r["pid"]) or ""} for r in lrows]
    league = shape_metrics(lnodes) if lnodes else None

    conn.close()
    return jsonify({
        "team": team_info["name"], "year": year or "전체",
        "games": games_total, "samples": len(rows),
        "nodes": nodes, "metrics": metrics, "league": league,
    })


@app.route("/api/team-shotmap")
@cached_response(ttl=3600)
def get_team_shotmap():
    """팀 슛맵 — match_shotmap 기반. side=for(자팀 슛) | against(피슛).
    좌표: x=골문까지 거리(0=골라인), y=좌우(0~100). 요약(슛/유효/골/xG/결정력) 동봉."""
    team_id = request.args.get("teamId")
    team_info = next((t for t in TEAMS if t["id"] == team_id), None)
    if not team_info:
        return jsonify({})
    ss = team_info["sofascore_id"]
    _key, tid = _team_league(ss)
    if not os.path.exists(DB_PATH):
        return jsonify({})
    side = (request.args.get("side") or "for").strip().lower()
    side = side if side in ("for", "against") else "for"
    year = (request.args.get("year") or "").strip()
    yclause, yp = "", []
    if year and year not in ("전체", "all"):
        try:
            ys, ye = _year_range(year)
            yclause = " AND e.date_ts >= ? AND e.date_ts < ?"
            yp = [ys, ye]
        except (ValueError, TypeError):
            pass

    # for: 자팀이 찬 슛(슛 주체가 우리 팀 쪽) / against: 상대가 우리에게 찬 슛
    if side == "for":
        side_cond = "((s.is_home=1 AND e.home_team_id=?) OR (s.is_home=0 AND e.away_team_id=?))"
    else:
        side_cond = "((s.is_home=0 AND e.home_team_id=?) OR (s.is_home=1 AND e.away_team_id=?))"

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(f"""
        SELECT s.event_id AS eid, s.x, s.y, s.xg, s.outcome, s.situation, s.body_part, s.time_min,
               COALESCE(p.name_ko, p.name) AS nm
        FROM match_shotmap s
        JOIN events e ON e.id = s.event_id
        LEFT JOIN players p ON p.id = s.player_id
        WHERE e.tournament_id = ? AND {side_cond} {yclause}
    """, (tid, ss, ss, *yp)).fetchall()

    shots = [{
        "x": r["x"], "y": r["y"], "xg": round(r["xg"] or 0, 3),
        "outcome": r["outcome"] or "miss", "situation": r["situation"] or "",
        "body": r["body_part"] or "", "min": r["time_min"], "name": r["nm"] or "",
    } for r in rows]

    n = len(shots)
    goals = sum(1 for s in shots if s["outcome"] == "goal")
    on_target = sum(1 for s in shots if s["outcome"] in ("goal", "save"))
    xg_sum = round(sum(s["xg"] for s in shots), 2)
    oc = {k: 0 for k in ("goal", "save", "post", "block", "miss")}
    for s in shots:
        oc[s["outcome"]] = oc.get(s["outcome"], 0) + 1
    SET_PIECE = {"corner", "set-piece", "free-kick", "throw-in-set-piece", "penalty"}
    set_goals = sum(1 for s in shots if s["outcome"] == "goal" and s["situation"] in SET_PIECE)
    open_goals = goals - set_goals
    # 경기당 지표는 '슛 데이터 보유 경기' 기준(슛맵 커버 ~45%라 전체경기로 나누면 과소평가)
    games = len(set(r["eid"] for r in rows))

    # 리그 평균 baseline — 같은 리그·시즌 전 슛 1회 집계. 팀당·경기당 평균 = 합계 / (2×슛보유경기).
    lrow = conn.execute(f"""
        SELECT COUNT(*) shots, COALESCE(SUM(s.xg),0) xg,
               SUM(CASE WHEN s.outcome='goal' THEN 1 ELSE 0 END) goals,
               COUNT(DISTINCT s.event_id) evs
        FROM match_shotmap s JOIN events e ON e.id = s.event_id
        WHERE e.tournament_id = ? {yclause}
    """, (tid, *yp)).fetchone()
    conn.close()
    lg_team_games = 2 * (lrow["evs"] or 0)   # 슛보유경기 × 2팀
    league = {
        "xgPerGame": round((lrow["xg"] or 0) / lg_team_games, 2) if lg_team_games else 0,
        "gpgPerGame": round((lrow["goals"] or 0) / lg_team_games, 2) if lg_team_games else 0,
        "perGame": round((lrow["shots"] or 0) / lg_team_games, 1) if lg_team_games else 0,
    } if lg_team_games else None

    summary = {
        "shots": n, "goals": goals, "xg": xg_sum,
        "xgPerShot": round(xg_sum / n, 3) if n else 0,
        "onTargetPct": round(on_target / n * 100) if n else 0,
        "convPct": round(goals / n * 100, 1) if n else 0,
        "xgDiff": round(goals - xg_sum, 1),   # 결정력 (실제 골 − xG)
        "outcomes": oc, "games": games,
        "perGame": round(n / games, 1) if games else 0,
        "xgPerGame": round(xg_sum / games, 2) if games else 0,   # 경기당 xG (슛보유경기 기준)
        "gpgPerGame": round(goals / games, 2) if games else 0,
        "openGoals": open_goals, "setGoals": set_goals,
        "league": league,   # 리그 평균(팀·경기당) baseline
    }

    # ── 상세 리포트 분해 ──────────────────────────────
    def agg_init():
        return {"shots": 0, "goals": 0, "xg": 0.0}

    def agg_add(d, s):
        d["shots"] += 1
        d["goals"] += 1 if s["outcome"] == "goal" else 0
        d["xg"] += s["xg"]

    SIT_MAP = {
        "assisted": "오픈 플레이", "regular": "오픈 플레이", "fast-break": "역습",
        "corner": "코너", "free-kick": "프리킥",
        "set-piece": "세트피스", "throw-in-set-piece": "세트피스",
        "penalty": "페널티", "own-goal": "자책 관련",
    }
    SIT_ORDER = ["오픈 플레이", "역습", "코너", "프리킥", "세트피스", "페널티", "자책 관련"]
    BODY_MAP = {"right-foot": "오른발", "left-foot": "왼발", "head": "헤더", "other": "기타"}

    by_sit, by_body, by_zone = {}, {}, {"박스 안": agg_init(), "박스 밖": agg_init()}
    shooters = {}
    for s in shots:
        sit = SIT_MAP.get(s["situation"], "기타")
        agg_add(by_sit.setdefault(sit, agg_init()), s)
        bd = BODY_MAP.get(s["body"], "기타")
        agg_add(by_body.setdefault(bd, agg_init()), s)
        agg_add(by_zone["박스 안" if (s["x"] or 0) <= 18 else "박스 밖"], s)
        nm = s["name"] or "?"
        agg_add(shooters.setdefault(nm, agg_init()), s)

    def fin(d):
        d["xg"] = round(d["xg"], 2)
        return d

    report = {
        "bySituation": [{"label": k, **fin(by_sit[k])} for k in SIT_ORDER if k in by_sit],
        "byBody": [{"label": k, **fin(v)} for k, v in sorted(by_body.items(), key=lambda kv: -kv[1]["shots"])],
        "byZone": [{"label": k, **fin(by_zone[k])} for k in ("박스 안", "박스 밖")],
        "topShooters": [{"name": k, **fin(v)} for k, v in
                        sorted(shooters.items(), key=lambda kv: (-kv[1]["goals"], -kv[1]["shots"]))[:6]],
    }
    return jsonify({
        "team": team_info["name"], "year": year or "전체", "side": side,
        "shots": shots, "summary": summary, "report": report,
    })


@app.route("/api/match-report")
@cached_response(ttl=3600)
def get_match_report():
    """경기 단일 심층 리포트 — 한 경기 양 팀의 슛맵·평균위치·골 타임라인·집계 지표.
    shotmap x=골문거리(0=골라인)·y=좌우 / avg_positions x=공격방향(0 자기골문~100)·y=좌우."""
    try:
        eid = int(request.args.get("eventId") or 0)
    except (ValueError, TypeError):
        return jsonify({})
    if not eid or not os.path.exists(DB_PATH):
        return jsonify({})
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    ev = conn.execute("""
        SELECT id, home_team_id, away_team_id, home_team_name, away_team_name,
               home_score, away_score, tournament_id, venue_name, round,
               datetime(date_ts,'unixepoch','localtime') AS dt
        FROM events WHERE id = ?
    """, (eid,)).fetchone()
    if not ev:
        conn.close()
        return jsonify({})

    home_ko = _ko_name_by_ss_id(ev["home_team_id"]) or ev["home_team_name"]
    away_ko = _ko_name_by_ss_id(ev["away_team_id"]) or ev["away_team_name"]

    # 포메이션 (match_lineups 팀별)
    forms = {}
    for r in conn.execute("""SELECT is_home, formation FROM match_lineups
                             WHERE event_id=? AND formation IS NOT NULL GROUP BY is_home""", (eid,)):
        forms[r["is_home"]] = r["formation"]

    # 슛맵 (양 팀, 시간순)
    shots = {"home": [], "away": []}
    for r in conn.execute("""
        SELECT s.is_home, s.x, s.y, s.xg, s.outcome, s.situation, s.body_part, s.time_min, s.time_sec,
               COALESCE(p.name_ko, p.name) AS nm
        FROM match_shotmap s LEFT JOIN players p ON p.id = s.player_id
        WHERE s.event_id = ? ORDER BY s.time_min, s.time_sec
    """, (eid,)):
        shots["home" if r["is_home"] else "away"].append({
            "x": r["x"], "y": r["y"], "xg": round(r["xg"] or 0, 3),
            "outcome": r["outcome"] or "miss", "situation": r["situation"] or "",
            "body": r["body_part"] or "", "min": r["time_min"] or 0, "sec": r["time_sec"] or 0,
            "name": r["nm"] or "",
        })

    # 평균 위치 (선발만)
    avg = {"home": [], "away": []}
    for r in conn.execute("""
        SELECT a.is_home, a.x, a.y, COALESCE(p.name_ko, p.name) AS nm
        FROM match_avg_positions a LEFT JOIN players p ON p.id = a.player_id
        WHERE a.event_id = ? AND a.is_substitute = 0
    """, (eid,)):
        avg["home" if r["is_home"] else "away"].append({
            "x": round(r["x"], 1), "y": round(r["y"], 1), "name": r["nm"] or "",
        })

    # 골 타임라인
    goals = []
    for r in conn.execute("""
        SELECT g.is_home, g.minute, g.added_time, g.is_penalty, g.is_own_goal,
               COALESCE(p.name_ko, p.name, g.player_name) AS nm
        FROM goal_events g LEFT JOIN players p ON p.id = g.player_id
        WHERE g.event_id = ? ORDER BY g.minute, g.added_time
    """, (eid,)):
        goals.append({
            "isHome": bool(r["is_home"]), "min": r["minute"], "added": r["added_time"] or 0,
            "name": r["nm"] or "", "pen": bool(r["is_penalty"]), "own": bool(r["is_own_goal"]),
        })

    # 집계 지표 — 슛/유효/xG/골은 슛맵 기준(가장 신뢰), 패스/평점은 mps 집계
    def shot_agg(side):
        arr = shots[side]
        n = len(arr)
        g = sum(1 for s in arr if s["outcome"] == "goal")
        ot = sum(1 for s in arr if s["outcome"] in ("goal", "save"))
        xg = round(sum(s["xg"] for s in arr), 2)
        return {"shots": n, "onTarget": ot, "xg": xg, "goals": g,
                "conv": round(g / n * 100, 1) if n else 0,
                "xgDiff": round(g - xg, 2)}

    stats = {"home": shot_agg("home"), "away": shot_agg("away")}
    for r in conn.execute("""
        SELECT is_home, ROUND(AVG(rating),2) rating, SUM(key_passes) kp,
               SUM(total_passes) tp, SUM(accurate_passes) ap
        FROM match_player_stats WHERE event_id=? GROUP BY is_home
    """, (eid,)):
        side = "home" if r["is_home"] else "away"
        stats[side]["rating"] = r["rating"]
        stats[side]["keyPasses"] = r["kp"] or 0
        stats[side]["passes"] = r["tp"] or 0
        stats[side]["passAcc"] = round((r["ap"] or 0) / r["tp"] * 100) if r["tp"] else 0
    # 패스 점유(추정) = 총 패스 비중
    tph, tpa = stats["home"].get("passes", 0), stats["away"].get("passes", 0)
    tot = tph + tpa
    stats["home"]["possession"] = round(tph / tot * 100) if tot else 50
    stats["away"]["possession"] = 100 - stats["home"]["possession"] if tot else 50

    conn.close()
    tour = "K리그1" if ev["tournament_id"] == 410 else ("K리그2" if ev["tournament_id"] == 777 else "")
    return jsonify({
        "event": {
            "id": eid, "home": home_ko, "away": away_ko,
            "homeId": ev["home_team_id"], "awayId": ev["away_team_id"],
            "homeScore": ev["home_score"], "awayScore": ev["away_score"],
            "date": (ev["dt"] or "")[:16], "venue": ev["venue_name"] or "",
            "round": ev["round"], "tournament": tour,
            "homeFormation": forms.get(1, ""), "awayFormation": forms.get(0, ""),
        },
        "shots": shots, "avg": avg, "goals": goals, "stats": stats,
    })


_ENG_TO_KO = {t["sofascore_id"]: t["name"] for t in TEAMS}

def _ko_name_by_ss_id(ss_id):
    """sofascore team id (int 또는 str) → 한국어 팀명"""
    try:
        return _ENG_TO_KO.get(int(ss_id)) or _ENG_TO_KO.get(ss_id)
    except (ValueError, TypeError):
        return _ENG_TO_KO.get(ss_id)


_LEAGUE_TID_BY_KEY = {"K1": 410, "K2": 777}


def _team_league(ss_id):
    """sofascore team id → ('K1'|'K2', tournament_id). 매칭 안 되면 ('K2', 777) 기본."""
    try:
        sid = int(ss_id)
    except (ValueError, TypeError):
        return "K2", 777
    for t in TEAMS:
        if t["sofascore_id"] == sid:
            key = t.get("league", "K2")
            return key, _LEAGUE_TID_BY_KEY.get(key, 777)
    return "K2", 777


@app.route("/api/team-analytics")
@cached_response(ttl=3600)
def get_team_analytics():
    """팀별 상대팀 승률 / 월별 승률 / 홈어웨이 분석"""
    team_id = request.args.get("teamId")
    year    = request.args.get("year")          # optional filter
    team_info = next((t for t in TEAMS if t["id"] == team_id), None)
    if not team_info:
        return jsonify({}), 404

    ss_id = team_info["sofascore_id"]
    # 리그 기반 tournament_id (team-trend과 동일 — K1=410 / K2=777).
    # 과거 777 하드코딩은 K1 팀에게 엉뚱한 대회를 보여줘 2026 결과가 비던 버그.
    tid = 410 if team_info.get("league") == "K1" else 777
    db_path = DB_PATH
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    # 사용 가능 연도 목록
    cur.execute("""
        SELECT DISTINCT strftime('%Y', datetime(date_ts,'unixepoch','localtime'))
        FROM events WHERE tournament_id=?
          AND (home_team_id=? OR away_team_id=?)
        ORDER BY 1
    """, (tid, ss_id, ss_id))
    available_years = [r[0] for r in cur.fetchall()]

    year_clause = "AND strftime('%Y', datetime(date_ts,'unixepoch','localtime')) = ?" if year else ""
    yp = (year,) if year else ()

    # 1. 상대팀별 승률 (홈+원정 합산, 팀 ID 포함해 한글명 변환)
    cur.execute("""
        SELECT opp_id, opp_name, SUM(g) games,
               SUM(w) w, SUM(d) d, SUM(l) l,
               SUM(gf) gf, SUM(ga) ga
        FROM (
            SELECT away_team_id opp_id, away_team_name opp_name,
                   COUNT(*) g,
                   SUM(CASE WHEN home_score > away_score THEN 1 ELSE 0 END) w,
                   SUM(CASE WHEN home_score = away_score THEN 1 ELSE 0 END) d,
                   SUM(CASE WHEN home_score < away_score THEN 1 ELSE 0 END) l,
                   SUM(home_score) gf, SUM(away_score) ga
            FROM events WHERE tournament_id=? AND home_team_id=? AND home_score IS NOT NULL {yc}
            GROUP BY away_team_id
            UNION ALL
            SELECT home_team_id opp_id, home_team_name opp_name,
                   COUNT(*) g,
                   SUM(CASE WHEN away_score > home_score THEN 1 ELSE 0 END) w,
                   SUM(CASE WHEN home_score = away_score THEN 1 ELSE 0 END) d,
                   SUM(CASE WHEN away_score < home_score THEN 1 ELSE 0 END) l,
                   SUM(away_score) gf, SUM(home_score) ga
            FROM events WHERE tournament_id=? AND away_team_id=? AND home_score IS NOT NULL {yc}
            GROUP BY home_team_id
        )
        GROUP BY opp_id ORDER BY games DESC, w DESC
    """.format(yc=year_clause), (tid, ss_id, *yp, tid, ss_id, *yp))
    vs_rows = cur.fetchall()
    vs_opponents = [
        {"name": _ko_name_by_ss_id(r[0]) or r[1],
         "games": r[2], "w": r[3], "d": r[4], "l": r[5],
         "gf": r[6], "ga": r[7]}
        for r in vs_rows
    ]

    # 2. 월별 승률
    cur.execute("""
        SELECT mon, SUM(g) games, SUM(w) w, SUM(d) d, SUM(l) l, SUM(gf) gf, SUM(ga) ga
        FROM (
            SELECT CAST(strftime('%m', datetime(date_ts,'unixepoch','localtime')) AS INT) mon,
                   COUNT(*) g,
                   SUM(CASE WHEN home_score > away_score THEN 1 ELSE 0 END) w,
                   SUM(CASE WHEN home_score = away_score THEN 1 ELSE 0 END) d,
                   SUM(CASE WHEN home_score < away_score THEN 1 ELSE 0 END) l,
                   SUM(home_score) gf, SUM(away_score) ga
            FROM events WHERE tournament_id=? AND home_team_id=? AND home_score IS NOT NULL {yc}
            GROUP BY mon
            UNION ALL
            SELECT CAST(strftime('%m', datetime(date_ts,'unixepoch','localtime')) AS INT) mon,
                   COUNT(*) g,
                   SUM(CASE WHEN away_score > home_score THEN 1 ELSE 0 END) w,
                   SUM(CASE WHEN home_score = away_score THEN 1 ELSE 0 END) d,
                   SUM(CASE WHEN away_score < home_score THEN 1 ELSE 0 END) l,
                   SUM(away_score) gf, SUM(home_score) ga
            FROM events WHERE tournament_id=? AND away_team_id=? AND home_score IS NOT NULL {yc}
            GROUP BY mon
        )
        GROUP BY mon ORDER BY mon
    """.format(yc=year_clause), (tid, ss_id, *yp, tid, ss_id, *yp))
    month_rows = cur.fetchall()
    by_month = [
        {"month": r[0], "games": r[1], "w": r[2], "d": r[3], "l": r[4],
         "gf": r[5], "ga": r[6]}
        for r in month_rows
    ]

    # 3. 홈/어웨이 연도별 승률
    cur.execute("""
        SELECT yr, side, SUM(g) games, SUM(w) w, SUM(d) d, SUM(l) l, SUM(gf) gf, SUM(ga) ga
        FROM (
            SELECT strftime('%Y', datetime(date_ts,'unixepoch','localtime')) yr,
                   'home' side,
                   COUNT(*) g,
                   SUM(CASE WHEN home_score > away_score THEN 1 ELSE 0 END) w,
                   SUM(CASE WHEN home_score = away_score THEN 1 ELSE 0 END) d,
                   SUM(CASE WHEN home_score < away_score THEN 1 ELSE 0 END) l,
                   SUM(home_score) gf, SUM(away_score) ga
            FROM events WHERE tournament_id=? AND home_team_id=? AND home_score IS NOT NULL {yc}
            GROUP BY yr
            UNION ALL
            SELECT strftime('%Y', datetime(date_ts,'unixepoch','localtime')) yr,
                   'away' side,
                   COUNT(*) g,
                   SUM(CASE WHEN away_score > home_score THEN 1 ELSE 0 END) w,
                   SUM(CASE WHEN home_score = away_score THEN 1 ELSE 0 END) d,
                   SUM(CASE WHEN away_score < home_score THEN 1 ELSE 0 END) l,
                   SUM(away_score) gf, SUM(home_score) ga
            FROM events WHERE tournament_id=? AND away_team_id=? AND home_score IS NOT NULL {yc}
            GROUP BY yr
        )
        GROUP BY yr, side ORDER BY yr, side
    """.format(yc=year_clause), (tid, ss_id, *yp, tid, ss_id, *yp))
    ha_rows = cur.fetchall()
    by_year_ha = {}
    for yr, side, g, w, d, l, gf, ga in ha_rows:
        if yr not in by_year_ha:
            by_year_ha[yr] = {}
        by_year_ha[yr][side] = {"games": g, "w": w, "d": d, "l": l, "gf": gf, "ga": ga}

    # 4. 날씨별 승률 (기온 / 습도 / 풍속)
    weather_sql = """
        SELECT
            e.id,
            CASE WHEN mps.team_id = ? THEN
                CASE WHEN (mps.is_home=1 AND e.home_score > e.away_score)
                          OR (mps.is_home=0 AND e.away_score > e.home_score) THEN 'w'
                     WHEN e.home_score = e.away_score THEN 'd'
                     ELSE 'l' END
            END result,
            CASE WHEN mps.is_home=1 THEN e.home_score ELSE e.away_score END gf,
            CASE WHEN mps.is_home=1 THEN e.away_score ELSE e.home_score END ga,
            mps.temperature, mps.humidity, mps.wind_speed
        FROM events e
        JOIN match_player_stats mps ON e.id = mps.event_id
        WHERE e.tournament_id = ?
          AND mps.team_id = ?
          AND mps.temperature IS NOT NULL
          {yc_e}
        GROUP BY e.id
    """.format(yc_e="AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) = ?" if year else "")
    cur.execute(weather_sql, (ss_id, tid, ss_id, *yp))
    w_rows = cur.fetchall()

    def bucket_weather(rows, key_fn, labels):
        buckets = {lbl: {"games":0,"w":0,"d":0,"l":0,"gf":0,"ga":0,"_pts":[]} for lbl in labels}
        for _, result, gf, ga, temp, hum, wind in rows:
            lbl = key_fn(temp, hum, wind)
            if lbl and result:
                b = buckets[lbl]
                b["games"] += 1
                b[result] += 1
                b["gf"] += gf or 0
                b["ga"] += ga or 0
                b["_pts"].append(3 if result == "w" else 1 if result == "d" else 0)
        out = []
        for k, v in buckets.items():
            if v["games"] <= 0:
                continue
            # 차트 개편(2026-11-06) additive: 경기당 승점 + 95% 구간(경기 승점 표본 표준편차, n<4 이면 없음)
            n = v["games"]; pts = v.pop("_pts")
            ppg = (3 * v["w"] + v["d"]) / n
            ci = None
            if n >= 4:
                sd = math.sqrt(sum((p_ - ppg) ** 2 for p_ in pts) / (n - 1))
                ci = round(1.96 * sd / math.sqrt(n), 2)
            out.append({"label": k, **v, "ppg": round(ppg, 2), "ci": ci})
        return out

    temp_labels  = ["영하~5도","5~15도","15~25도","25도~"]
    hum_labels   = ["건조(<40%)","보통(40~65%)","습함(65%+)"]
    wind_labels  = ["약풍(<3)","중풍(3~7)","강풍(7+)"]

    by_temp = bucket_weather(w_rows,
        lambda t,h,w: "영하~5도" if t<5 else "5~15도" if t<15 else "15~25도" if t<25 else "25도~",
        temp_labels)
    by_hum  = bucket_weather(w_rows,
        lambda t,h,w: "건조(<40%)" if h<40 else "보통(40~65%)" if h<65 else "습함(65%+)",
        hum_labels)
    by_wind = bucket_weather(w_rows,
        lambda t,h,w: "약풍(<3)" if w<3 else "중풍(3~7)" if w<7 else "강풍(7+)",
        wind_labels)

    conn.close()
    return jsonify({
        "team": team_info["name"],
        "available_years": available_years,
        "vs_opponents": vs_opponents,
        "by_month": by_month,
        "by_year_ha": by_year_ha,
        "weather": {
            "by_temp": by_temp,
            "by_hum": by_hum,
            "by_wind": by_wind,
            # 날씨 표본 전체 경기당 승점 (forest 기준선용, additive)
            "overall_ppg": round(sum(3 if r[1] == "w" else 1 if r[1] == "d" else 0 for r in w_rows if r[1]) /
                                 max(1, sum(1 for r in w_rows if r[1])), 2) if w_rows else None,
        },
    })


@app.route("/api/team-compare")
@cached_response(ttl=3600)
def get_team_compare():
    """두 팀의 주요 스탯을 동일 기준으로 병렬 집계 (팀 비교용)."""
    team_a = request.args.get("teamA")
    team_b = request.args.get("teamB")
    year   = request.args.get("year")  # optional

    info_a = next((t for t in TEAMS if t["id"] == team_a), None)
    info_b = next((t for t in TEAMS if t["id"] == team_b), None)
    if not info_a or not info_b:
        return jsonify({"error": "teamA/teamB required"}), 400

    db_path = DB_PATH
    if not os.path.exists(db_path):
        return jsonify({"error": "db not found"}), 500

    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    def _tid_for(info):
        # league → tournament_id (K1=410, 그 외 K2=777)
        return 410 if info.get("league") == "K1" else 777

    def _compute(info):
        ss_id = info["sofascore_id"]
        tid   = _tid_for(info)
        year_clause = "AND strftime('%Y', datetime(date_ts,'unixepoch','localtime')) = ?" if year else ""
        yp = [year] if year else []

        # 전체 누적 (홈+원정)
        cur.execute(f"""
            SELECT
              COUNT(*) AS games,
              SUM(CASE WHEN (home_team_id=? AND home_score > away_score)
                        OR (away_team_id=? AND away_score > home_score) THEN 1 ELSE 0 END) w,
              SUM(CASE WHEN home_score = away_score THEN 1 ELSE 0 END) d,
              SUM(CASE WHEN (home_team_id=? AND home_score < away_score)
                        OR (away_team_id=? AND away_score < home_score) THEN 1 ELSE 0 END) l,
              SUM(CASE WHEN home_team_id=? THEN home_score ELSE away_score END) gf,
              SUM(CASE WHEN home_team_id=? THEN away_score ELSE home_score END) ga
            FROM events
            WHERE tournament_id=?
              AND home_score IS NOT NULL
              AND (home_team_id=? OR away_team_id=?)
              {year_clause}
        """, (ss_id, ss_id, ss_id, ss_id, ss_id, ss_id, tid, ss_id, ss_id, *yp))
        games, w, d, l, gf, ga = cur.fetchone()
        games = games or 0
        w = w or 0; d = d or 0; l = l or 0
        gf = gf or 0; ga = ga or 0

        # 홈/원정 분할
        cur.execute(f"""
            SELECT 'home', COUNT(*),
                   SUM(CASE WHEN home_score > away_score THEN 1 ELSE 0 END),
                   SUM(CASE WHEN home_score = away_score THEN 1 ELSE 0 END),
                   SUM(CASE WHEN home_score < away_score THEN 1 ELSE 0 END),
                   SUM(home_score), SUM(away_score)
            FROM events
            WHERE tournament_id=? AND home_team_id=? AND home_score IS NOT NULL
              {year_clause}
            UNION ALL
            SELECT 'away', COUNT(*),
                   SUM(CASE WHEN away_score > home_score THEN 1 ELSE 0 END),
                   SUM(CASE WHEN home_score = away_score THEN 1 ELSE 0 END),
                   SUM(CASE WHEN away_score < home_score THEN 1 ELSE 0 END),
                   SUM(away_score), SUM(home_score)
            FROM events
            WHERE tournament_id=? AND away_team_id=? AND home_score IS NOT NULL
              {year_clause}
        """, (tid, ss_id, *yp, tid, ss_id, *yp))
        ha = {"home": {}, "away": {}}
        for side, g, ww, dd, ll, gf_, ga_ in cur.fetchall():
            ha[side] = {"games": g or 0, "w": ww or 0, "d": dd or 0, "l": ll or 0,
                        "gf": gf_ or 0, "ga": ga_ or 0}

        # 최근 5경기 폼
        cur.execute(f"""
            SELECT
              CASE WHEN home_team_id=? THEN
                CASE WHEN home_score > away_score THEN 'W'
                     WHEN home_score = away_score THEN 'D' ELSE 'L' END
              ELSE
                CASE WHEN away_score > home_score THEN 'W'
                     WHEN home_score = away_score THEN 'D' ELSE 'L' END
              END
            FROM events
            WHERE tournament_id=? AND home_score IS NOT NULL
              AND (home_team_id=? OR away_team_id=?)
              {year_clause}
            ORDER BY date_ts DESC
            LIMIT 5
        """, (ss_id, tid, ss_id, ss_id, *yp))
        form = [r[0] for r in cur.fetchall()]

        # 경기당 xG (최근 연도 내 평균, fallback = 실제 득실)
        cur.execute(f"""
            SELECT
              AVG(CASE WHEN mps.is_home=1 THEN mps.expected_goals END) xg_home,
              AVG(CASE WHEN mps.is_home=0 THEN mps.expected_goals END) xg_away
            FROM match_player_stats mps
            JOIN events e ON e.id = mps.event_id
            WHERE mps.team_id=? AND mps.expected_goals IS NOT NULL
              AND e.tournament_id=?
              {year_clause.replace('date_ts', 'e.date_ts') if year else ''}
        """, (ss_id, tid, *yp))
        row = cur.fetchone()
        xg_home = row[0] if row and row[0] is not None else None
        xg_away = row[1] if row and row[1] is not None else None

        def _pct(n, total): return round(n / total * 100, 1) if total else 0.0

        return {
            "id": info["id"],
            "name": info["name"],
            "short": info.get("short"),
            "league": info.get("league"),
            "emblem": info.get("emblem"),
            "primary": info.get("primary"),
            "accent": info.get("accent"),
            "games": games, "w": w, "d": d, "l": l,
            "gf": gf, "ga": ga, "gd": gf - ga,
            "pts": w * 3 + d,
            "win_pct": _pct(w, games),
            "draw_pct": _pct(d, games),
            "loss_pct": _pct(l, games),
            "avg_gf": round(gf / games, 2) if games else 0,
            "avg_ga": round(ga / games, 2) if games else 0,
            "ppg":    round((w * 3 + d) / games, 2) if games else 0,
            "clean_sheet_pct": None,  # 자리만 확보, 추후 확장
            "form": form,
            "home": ha["home"],
            "away": ha["away"],
            "xg_home": round(xg_home, 2) if xg_home is not None else None,
            "xg_away": round(xg_away, 2) if xg_away is not None else None,
        }

    result_a = _compute(info_a)
    result_b = _compute(info_b)

    # 두 팀 공통 사용 가능 연도
    ss_a, ss_b = info_a["sofascore_id"], info_b["sofascore_id"]
    cur.execute("""
        SELECT DISTINCT strftime('%Y', datetime(date_ts,'unixepoch','localtime'))
        FROM events
        WHERE home_team_id IN (?,?) OR away_team_id IN (?,?)
        ORDER BY 1
    """, (ss_a, ss_b, ss_a, ss_b))
    available_years = [r[0] for r in cur.fetchall() if r[0]]

    # H2H (A 기준 승/무/패, 득실)
    h2h_yc = "AND strftime('%Y', datetime(date_ts,'unixepoch','localtime')) = ?" if year else ""
    h2h_params = [ss_a, ss_a, ss_a, ss_a, ss_b, ss_b, ss_a]
    if year:
        h2h_params.append(year)
    cur.execute(f"""
        SELECT COUNT(*),
               SUM(CASE WHEN home_team_id=? THEN
                     CASE WHEN home_score>away_score THEN 1 ELSE 0 END
                   ELSE
                     CASE WHEN away_score>home_score THEN 1 ELSE 0 END
                   END),
               SUM(CASE WHEN home_score=away_score THEN 1 ELSE 0 END),
               SUM(CASE WHEN home_team_id=? THEN home_score ELSE away_score END),
               SUM(CASE WHEN home_team_id=? THEN away_score ELSE home_score END)
        FROM events
        WHERE home_score IS NOT NULL
          AND ((home_team_id=? AND away_team_id=?) OR (home_team_id=? AND away_team_id=?))
          {h2h_yc}
    """, h2h_params)
    h2h_row = cur.fetchone()
    h2h_g       = h2h_row[0] or 0
    h2h_a_wins  = h2h_row[1] or 0
    h2h_draws   = h2h_row[2] or 0
    h2h_a_gf    = h2h_row[3] or 0
    h2h_a_ga    = h2h_row[4] or 0
    h2h_b_wins  = max(0, h2h_g - h2h_a_wins - h2h_draws)

    conn.close()

    return jsonify({
        "teamA": result_a,
        "teamB": result_b,
        "available_years": available_years,
        "year": year or "전체",
        "same_league": info_a.get("league") == info_b.get("league"),
        "h2h": {
            "games": h2h_g,
            "a_wins": h2h_a_wins,
            "draws":  h2h_draws,
            "b_wins": h2h_b_wins,
            "a_gf":   h2h_a_gf,
            "a_ga":   h2h_a_ga,
        },
    })


# ═══════════════════════════════════════════════════════════════
# /api/league-rankings — 팀 비교용 리그 순위 7지표 (30분 캐시)
# ═══════════════════════════════════════════════════════════════

# (league, year) → (result_dict, expires_epoch)
_league_rankings_cache = {}
_LEAGUE_RANKINGS_TTL = 30 * 60  # 30분
_MIN_SAMPLE_MATCHES  = 5        # 이 아래면 순위 제외 (샘플 부족)

# 지표 정의: key, 라벨, 방향(higher=값이 클수록 좋음 / lower=작을수록 좋음), 포맷
_LR_METRICS = [
    ("xg_conversion",          "xG 실현율",        "higher", "ratio2"),
    ("xg_per_game",            "경기당 xG",        "higher", "num2"),
    ("shot_accuracy",          "유효슈팅 %",       "higher", "pct1"),
    ("big_miss_per_game",      "빅찬스 미스/경기", "lower",  "num2"),
    ("duel_won_pct",           "듀얼 승률 %",      "higher", "pct1"),
    ("tackles_per_game",       "경기당 태클",      "higher", "num1"),
    ("gf_per_game",            "경기당 득점",      "higher", "num2"),
    ("ga_per_game",            "경기당 실점",      "lower",  "num2"),
    ("form_ppg_last5",         "최근 5경기 PPG",   "higher", "num2"),
    ("first_goal_win_pct",     "선제득점 시 승률", "higher", "pct1"),
    ("first_conceded_win_pct", "선제실점 후 승률", "higher", "pct1"),
]


@app.route("/api/league-rankings")
def get_league_rankings():
    """팀별 7개 고급 지표 + 리그 내 순위 (30분 메모리 캐시)."""
    league = (request.args.get("league") or "K1").upper()
    year   = request.args.get("year") or None   # None = 전체 기간

    if league not in ("K1", "K2"):
        return jsonify({"error": "league must be K1 or K2"}), 400
    tid = 410 if league == "K1" else 777

    cache_key = (league, year or "ALL")
    now = int(time.time())
    cached = _league_rankings_cache.get(cache_key)
    if cached and cached[1] > now:
        return jsonify(cached[0])

    db_path = DB_PATH
    if not os.path.exists(db_path):
        return jsonify({"teams": [], "metrics": _lr_metrics_meta()})

    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    year_clause_mps = "AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) = ?" if year else ""
    year_clause_ev  = "AND strftime('%Y', datetime(date_ts,'unixepoch','localtime')) = ?"   if year else ""
    yp = [year] if year else []

    # 1) mps 기반 6지표 집계 (팀별)
    cur.execute(f"""
        SELECT mps.team_id,
               COUNT(DISTINCT mps.event_id) AS matches,
               SUM(mps.goals)           AS goals,
               SUM(mps.expected_goals)  AS xg_sum,
               SUM(mps.total_shots)     AS shots_total,
               SUM(mps.shots_on_target) AS shots_on,
               SUM(mps.big_chances_missed) AS big_miss,
               SUM(mps.duel_won)        AS duel_won,
               SUM(mps.duel_lost)       AS duel_lost,
               SUM(mps.tackles)         AS tackles
        FROM match_player_stats mps
        JOIN events e ON e.id = mps.event_id
        WHERE e.tournament_id = ?
          {year_clause_mps}
        GROUP BY mps.team_id
    """, (tid, *yp))
    mps_rows = {r[0]: r for r in cur.fetchall()}

    # 2) events 기반 득/실 (event 레벨이 신뢰도 더 높음)
    cur.execute(f"""
        SELECT tid, SUM(gf) AS gf, SUM(ga) AS ga, COUNT(*) AS games
        FROM (
            SELECT home_team_id AS tid, home_score AS gf, away_score AS ga
            FROM events
            WHERE tournament_id = ? AND home_score IS NOT NULL
              {year_clause_ev}
            UNION ALL
            SELECT away_team_id AS tid, away_score AS gf, home_score AS ga
            FROM events
            WHERE tournament_id = ? AND home_score IS NOT NULL
              {year_clause_ev}
        )
        GROUP BY tid
    """, (tid, *yp, tid, *yp))
    gfga_rows = {r[0]: (r[1] or 0, r[2] or 0, r[3] or 0) for r in cur.fetchall()}

    # 3) 최근 5경기 PPG (팀별)
    cur.execute(f"""
        WITH team_matches AS (
            SELECT home_team_id AS tid, home_score AS gf, away_score AS ga, date_ts
            FROM events
            WHERE tournament_id = ? AND home_score IS NOT NULL
              {year_clause_ev}
            UNION ALL
            SELECT away_team_id AS tid, away_score AS gf, home_score AS ga, date_ts
            FROM events
            WHERE tournament_id = ? AND home_score IS NOT NULL
              {year_clause_ev}
        ),
        ranked AS (
            SELECT tid, gf, ga,
                   ROW_NUMBER() OVER (PARTITION BY tid ORDER BY date_ts DESC) AS rn
            FROM team_matches
        )
        SELECT tid,
               SUM(CASE WHEN gf > ga THEN 3
                        WHEN gf = ga THEN 1
                        ELSE 0 END) AS pts,
               COUNT(*) AS games
        FROM ranked
        WHERE rn <= 5
        GROUP BY tid
    """, (tid, *yp, tid, *yp))
    form_rows = {r[0]: (r[1] or 0, r[2] or 0) for r in cur.fetchall()}

    # 4) 선제득점 시 팀 결과 (goal_events 기반, K1은 커버리지 0%)
    first_scorer_rows = {}    # tid → (wins, draws, games, avg_min)
    first_conceded_rows = {}  # tid → (wins, draws, games)
    ev_year_clause_e = "AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) = ?" if year else ""
    try:
        cur.execute(f"""
            WITH first_goals AS (
                SELECT event_id, team_id,
                       minute + IFNULL(added_time, 0) AS raw_min,
                       ROW_NUMBER() OVER (
                           PARTITION BY event_id
                           ORDER BY minute, IFNULL(added_time,0), id
                       ) AS rn
                FROM goal_events
                WHERE is_own_goal = 0
            ),
            joined AS (
                SELECT fg.team_id AS scorer_tid,
                       fg.raw_min,
                       e.home_team_id, e.away_team_id,
                       e.home_score, e.away_score
                FROM first_goals fg
                JOIN events e ON e.id = fg.event_id
                WHERE fg.rn = 1
                  AND e.tournament_id = ?
                  AND e.home_score IS NOT NULL
                  {ev_year_clause_e}
            )
            SELECT scorer_tid AS tid,
                   SUM(CASE WHEN (scorer_tid = home_team_id AND home_score > away_score)
                              OR (scorer_tid = away_team_id AND away_score > home_score)
                            THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN home_score = away_score THEN 1 ELSE 0 END) AS draws,
                   COUNT(*) AS games,
                   AVG(raw_min) AS avg_min
            FROM joined
            GROUP BY scorer_tid
        """, (tid, *yp))
        for r in cur.fetchall():
            first_scorer_rows[r[0]] = (r[1] or 0, r[2] or 0, r[3] or 0, r[4])

        # 선제실점 (상대가 먼저 득점) → 우리 팀 결과
        cur.execute(f"""
            WITH first_goals AS (
                SELECT event_id, team_id,
                       ROW_NUMBER() OVER (
                           PARTITION BY event_id
                           ORDER BY minute, IFNULL(added_time,0), id
                       ) AS rn
                FROM goal_events
                WHERE is_own_goal = 0
            ),
            joined AS (
                SELECT fg.team_id AS scorer_tid,
                       e.home_team_id, e.away_team_id,
                       e.home_score, e.away_score
                FROM first_goals fg
                JOIN events e ON e.id = fg.event_id
                WHERE fg.rn = 1
                  AND e.tournament_id = ?
                  AND e.home_score IS NOT NULL
                  {ev_year_clause_e}
            )
            SELECT
                CASE WHEN scorer_tid = home_team_id THEN away_team_id ELSE home_team_id END AS conceded_tid,
                SUM(CASE WHEN (home_team_id != scorer_tid AND home_score > away_score)
                           OR (away_team_id != scorer_tid AND away_score > home_score)
                         THEN 1 ELSE 0 END) AS wins,
                SUM(CASE WHEN home_score = away_score THEN 1 ELSE 0 END) AS draws,
                COUNT(*) AS games
            FROM joined
            GROUP BY conceded_tid
        """, (tid, *yp))
        for r in cur.fetchall():
            first_conceded_rows[r[0]] = (r[1] or 0, r[2] or 0, r[3] or 0)
    except sqlite3.OperationalError:
        pass  # goal_events 없거나 window 함수 미지원 환경 fallback

    conn.close()

    # 3) 팀별 지표 값 계산
    teams_raw = []
    for team_info in TEAMS:
        if team_info.get("league") != league:
            continue
        ss_id = team_info["sofascore_id"]
        m = mps_rows.get(ss_id)
        gf_sum, ga_sum, ev_games = gfga_rows.get(ss_id, (0, 0, 0))
        form_pts, form_games = form_rows.get(ss_id, (0, 0))
        fs = first_scorer_rows.get(ss_id)        # (wins, draws, games, avg_min)
        fc = first_conceded_rows.get(ss_id)      # (wins, draws, games)

        matches = m[1] if m else 0
        # "전반적 경기 샘플" = events 기반 경기수 우선 (mps보다 신뢰도 높음)
        total_games = ev_games or matches

        if total_games == 0:
            continue  # 완전 데이터 없음 → 제외

        def _safe_div(n, d):
            return (float(n) / float(d)) if (n is not None and d) else None

        # 선제득점 승률 = 승+무 점수로 하면 무승부를 반영하기 어려움 → 순수 승률
        # (draws는 정보 손실이지만 "선제득점 시 이겼는가?"가 핵심 질문)
        fs_games = fs[2] if fs else 0
        fc_games = fc[2] if fc else 0

        values = {
            "xg_conversion":     _safe_div(m[2] if m else 0, m[3] if m else 0),
            "xg_per_game":       _safe_div(m[3] if m else 0, matches),
            "shot_accuracy":     _safe_div((m[5] if m else 0) * 100, m[4] if m else 0),
            "big_miss_per_game": _safe_div(m[6] if m else 0, matches),
            "duel_won_pct":      _safe_div((m[7] if m else 0) * 100, (m[7] if m else 0) + (m[8] if m else 0)),
            "tackles_per_game":  _safe_div(m[9] if m else 0, matches),
            "gf_per_game":       _safe_div(gf_sum, ev_games) if ev_games else None,
            "ga_per_game":       _safe_div(ga_sum, ev_games) if ev_games else None,
            "form_ppg_last5":    _safe_div(form_pts, form_games) if form_games else None,
            "first_goal_win_pct":     _safe_div((fs[0] if fs else 0) * 100, fs_games) if fs_games >= 3 else None,
            "first_conceded_win_pct": _safe_div((fc[0] if fc else 0) * 100, fc_games) if fc_games >= 3 else None,
        }
        # 참고용 추가 필드 (랭킹 대상 아님)
        extras = {
            "first_goal_avg_min": round(fs[3], 1) if (fs and fs[3] is not None) else None,
            "first_goal_games":     fs_games,
            "first_conceded_games": fc_games,
        }

        teams_raw.append({
            "id":      team_info["id"],
            "name":    team_info["name"],
            "short":   team_info.get("short"),
            "emblem":  team_info.get("emblem"),
            "primary": team_info.get("primary"),
            "matches":       total_games,
            "mps_matches":   matches,     # mps 경기수 (xG/태클 등 유효 샘플)
            "eligible":      total_games >= _MIN_SAMPLE_MATCHES,
            "values":  values,
            "extras":  extras,
        })

    # 4) 각 지표별 순위 계산 (eligible 팀만)
    ranks = {k: {} for (k, *_rest) in _LR_METRICS}
    for key, _label, direction, _fmt in _LR_METRICS:
        eligible = [t for t in teams_raw if t["eligible"] and t["values"].get(key) is not None]
        reverse = (direction == "higher")
        eligible.sort(key=lambda t: t["values"][key], reverse=reverse)
        for idx, t in enumerate(eligible, start=1):
            ranks[key][t["id"]] = idx
        # eligible 개수
        ranks[key]["_total"] = len(eligible)

    # 5) 최종 응답 구조
    result_teams = []
    for t in teams_raw:
        team_ranks = {}
        for key, *_r in _LR_METRICS:
            team_ranks[key] = ranks[key].get(t["id"])  # None if not eligible
        result_teams.append({
            "id":      t["id"],
            "name":    t["name"],
            "short":   t["short"],
            "emblem":  t["emblem"],
            "primary": t["primary"],
            "matches":     t["matches"],
            "mps_matches": t.get("mps_matches", 0),
            "eligible": t["eligible"],
            "values":  {k: (round(v, 2) if isinstance(v, float) else v)
                        for k, v in t["values"].items()},
            "ranks":   team_ranks,
            "extras":  t.get("extras", {}),
        })

    totals = {k: ranks[k]["_total"] for k, *_r in _LR_METRICS}
    payload = {
        "league":  league,
        "year":    year or "전체",
        "teams":   result_teams,
        "metrics": _lr_metrics_meta(),
        "totals":  totals,              # key → eligible team count
        "min_sample": _MIN_SAMPLE_MATCHES,
    }

    _league_rankings_cache[cache_key] = (payload, now + _LEAGUE_RANKINGS_TTL)
    return jsonify(payload)


def _lr_metrics_meta():
    return [{"key": k, "label": lbl, "direction": d, "format": f}
            for (k, lbl, d, f) in _LR_METRICS]


# ═══════════════════════════════════════════════════════════════
# /api/team-trend — 팀의 경기별 득/실/결과 시계열 (라인차트용)
# ═══════════════════════════════════════════════════════════════

@app.route("/api/team-trend")
@cached_response(ttl=3600)
def get_team_trend():
    """팀의 경기별 날짜 · 득점 · 실점 · 결과 · 누적승점 시계열."""
    team_id = request.args.get("teamId")
    year    = request.args.get("year") or None

    team_info = next((t for t in TEAMS if t["id"] == team_id), None)
    if not team_info:
        return jsonify({"error": "teamId required"}), 400

    ss_id = team_info["sofascore_id"]
    tid   = 410 if team_info.get("league") == "K1" else 777

    db_path = DB_PATH
    if not os.path.exists(db_path):
        return jsonify({"team_id": team_id, "matches": []})

    year_clause = "AND strftime('%Y', datetime(date_ts,'unixepoch','localtime')) = ?" if year else ""
    yp = [year] if year else []

    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute(f"""
        SELECT id, date_ts, home_team_id, away_team_id,
               home_team_name, away_team_name,
               home_score, away_score
        FROM events
        WHERE tournament_id = ?
          AND home_score IS NOT NULL
          AND (home_team_id = ? OR away_team_id = ?)
          {year_clause}
        ORDER BY date_ts ASC
    """, (tid, ss_id, ss_id, *yp))
    rows = cur.fetchall()
    conn.close()

    from datetime import datetime as _dt, timezone as _tz
    matches = []
    cum_pts = 0
    for eid, ts, h_id, a_id, h_name, a_name, hs, as_ in rows:
        is_home = (h_id == ss_id)
        gf = hs if is_home else as_
        ga = as_ if is_home else hs
        if gf > ga:
            result = "W"; pts = 3
        elif gf == ga:
            result = "D"; pts = 1
        else:
            result = "L"; pts = 0
        cum_pts += pts
        matches.append({
            "event_id":  eid,
            "date":      _dt.fromtimestamp(ts, tz=_tz.utc).strftime("%Y-%m-%d"),
            "opponent":  a_name if is_home else h_name,
            "is_home":   is_home,
            "gf":        gf,
            "ga":        ga,
            "result":    result,
            "pts":       pts,
            "cum_pts":   cum_pts,
            "_ts":       ts,
        })

    # 차트 개편(2026-11-06) additive: 시즌 구분·시즌 누적 승점·리그 평균 페이스
    #   league_avg_cum_pts = 같은 리그·같은 시즌, 그 경기 날짜(현지)까지 끝난 경기 기준 리그 팀 평균 누적 승점
    _loc_year = lambda t: datetime.fromtimestamp(t).year            # noqa: E731
    _loc_day = lambda t: datetime.fromtimestamp(t).strftime("%Y-%m-%d")   # noqa: E731
    seasons = sorted({_loc_year(m["_ts"]) for m in matches})
    pace = {}                                                       # (season, day) → 리그 평균 누적
    if seasons:
        conn2 = sqlite3.connect(db_path)
        try:
            lg_rows = conn2.execute(
                "SELECT date_ts, home_team_id, away_team_id, home_score, away_score FROM events "
                "WHERE tournament_id = ? AND home_score IS NOT NULL "
                "AND CAST(strftime('%Y', datetime(date_ts,'unixepoch','localtime')) AS INTEGER) BETWEEN ? AND ? "
                "ORDER BY date_ts ASC", (tid, seasons[0], seasons[-1])).fetchall()
        finally:
            conn2.close()
        by_season = {}
        for ts_, h_, a_, hs_, as_ in lg_rows:
            by_season.setdefault(_loc_year(ts_), []).append((ts_, h_, a_, hs_, as_))
        for yr, evs in by_season.items():
            # 리그 구성원 = 그 시즌 최다 경기 수의 25% 이상 치른 팀 — 다른 리그 경기가 이 tournament 로
            # 잘못 분류된 경우(개막전 오분류·PO)의 팀이 분모를 부풀려 평균을 낮추는 것을 막는다(리뷰 I1)
            games = {}
            for x in evs:
                games[x[1]] = games.get(x[1], 0) + 1
                games[x[2]] = games.get(x[2], 0) + 1
            mx = max(games.values()) if games else 0
            members = {t for t, n_ in games.items() if n_ >= 0.25 * mx}
            teams_n = len(members)
            cum = {t: 0 for t in members}
            i = 0
            days = sorted({_loc_day(x[0]) for x in evs})
            for day in days:
                while i < len(evs) and _loc_day(evs[i][0]) <= day:
                    _ts_, h_, a_, hs_, as_ = evs[i]
                    if h_ in members and a_ in members:
                        cum[h_] += 3 if hs_ > as_ else 1 if hs_ == as_ else 0
                        cum[a_] += 3 if as_ > hs_ else 1 if hs_ == as_ else 0
                    i += 1
                pace[(yr, day)] = round(sum(cum.values()) / teams_n, 2) if teams_n else None
    season_cum, cur_season = 0, None
    for m in matches:
        ts_ = m.pop("_ts")
        yr = _loc_year(ts_)
        if yr != cur_season:
            season_cum, cur_season = 0, yr
        season_cum += m["pts"]
        m["season"] = yr
        m["season_cum_pts"] = season_cum
        m["league_avg_cum_pts"] = pace.get((yr, _loc_day(ts_)))

    return jsonify({
        "team":    team_info["name"],
        "team_id": team_id,
        "short":   team_info.get("short"),
        "primary": team_info.get("primary"),
        "year":    year or "전체",
        "matches": matches,
    })


# ═══════════════════════════════════════════════════════════════
# /api/team-insights — 단일 팀 심화 인사이트 (시간대 득실·선제골·xG누적·득점기여·규율)
#   기존 team-analytics(결과)·team-trend(시계열)와 중복 없는 신규 지표.
#   goal_events + match_player_stats 기반, 치른 경기(home_score NOT NULL)만 집계.
# ═══════════════════════════════════════════════════════════════
@app.route("/api/team-insights")
@cached_response(ttl=3600)
def get_team_insights():
    team_id = request.args.get("teamId")
    year    = request.args.get("year") or None
    team_info = next((t for t in TEAMS if t["id"] == team_id), None)
    if not team_info:
        return jsonify({"error": "teamId required"}), 400

    ss_id = team_info["sofascore_id"]
    tid   = 410 if team_info.get("league") == "K1" else 777

    empty = {
        "team": team_info["name"], "team_id": team_id, "year": year or "전체",
        "goal_timing": {"for": [0] * 6, "against": [0] * 6, "total": 0},
        "first_goal": {"scored": {"w": 0, "d": 0, "l": 0}, "conceded": {"w": 0, "d": 0, "l": 0}},
        "xg_cumulative": [], "scorers": [],
    }
    db_path = DB_PATH
    if not os.path.exists(db_path):
        return jsonify(empty)

    yc_e = "AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) = ?" if year else ""
    yp   = [year] if year else []
    conn = sqlite3.connect(db_path)
    cur  = conn.cursor()

    # ── 1) 득점·실점 시간대 분포 (15분 × 6버킷, 추가시간은 직전 버킷에) ──
    gf_buckets = [0] * 6
    ga_buckets = [0] * 6
    timing_total = 0
    try:
        cur.execute(f"""
            SELECT ge.minute + IFNULL(ge.added_time, 0) AS m,
                   CASE WHEN ge.team_id = ? THEN 1 ELSE 0 END AS is_for
            FROM goal_events ge
            JOIN events e ON e.id = ge.event_id
            WHERE e.tournament_id = ?
              AND e.home_score IS NOT NULL
              AND (e.home_team_id = ? OR e.away_team_id = ?)
              {yc_e}
        """, (ss_id, tid, ss_id, ss_id, *yp))
        for m, is_for in cur.fetchall():
            b = int((max(m or 1, 1) - 1) // 15)
            b = 0 if b < 0 else 5 if b > 5 else b
            (gf_buckets if is_for else ga_buckets)[b] += 1
            timing_total += 1
    except sqlite3.OperationalError:
        pass  # goal_events 미존재 환경

    # ── 2) 선제골 영향 (먼저 득점 vs 먼저 실점 → 경기 결과) ──
    first_goal = {"scored": {"w": 0, "d": 0, "l": 0}, "conceded": {"w": 0, "d": 0, "l": 0}}
    try:
        cur.execute(f"""
            SELECT ge.event_id, ge.team_id, ge.minute, IFNULL(ge.added_time, 0) AS at, ge.id,
                   e.home_team_id, e.home_score, e.away_score
            FROM goal_events ge
            JOIN events e ON e.id = ge.event_id
            WHERE e.tournament_id = ?
              AND e.home_score IS NOT NULL
              AND (e.home_team_id = ? OR e.away_team_id = ?)
              {yc_e}
            ORDER BY ge.event_id, ge.minute, at, ge.id
        """, (tid, ss_id, ss_id, *yp))
        seen = set()
        for eid, gtid, mn, at, gid, h_id, hs, as_ in cur.fetchall():
            if eid in seen:
                continue  # 경기별 첫 골만
            seen.add(eid)
            we_home = (h_id == ss_id)
            our = hs if we_home else as_
            opp = as_ if we_home else hs
            res = "w" if our > opp else "d" if our == opp else "l"
            key = "scored" if gtid == ss_id else "conceded"
            first_goal[key][res] += 1
    except sqlite3.OperationalError:
        pass

    # ── 3) xG vs 실제 득점 (경기 누적) ──
    xg_cumulative = []
    cur.execute(f"""
        SELECT e.id, e.date_ts,
               SUM(mps.expected_goals) AS xg, SUM(mps.goals) AS goals
        FROM match_player_stats mps
        JOIN events e ON e.id = mps.event_id
        WHERE mps.team_id = ?
          AND e.tournament_id = ?
          AND e.home_score IS NOT NULL
          AND (e.home_team_id = ? OR e.away_team_id = ?)
          {yc_e}
        GROUP BY e.id
        ORDER BY e.date_ts
    """, (ss_id, tid, ss_id, ss_id, *yp))
    cum_xg = 0.0
    cum_g = 0
    xg_with = 0   # xG 데이터가 실제로 있는 경기 수
    xg_total = 0  # 누적에 포함된 전체 완료경기 수
    for i, (eid, ts, xg, goals) in enumerate(cur.fetchall(), start=1):
        xg_total += 1
        if xg is not None:   # SUM(expected_goals)이 NULL이면 해당 경기 xG 전무
            xg_with += 1
        cum_xg += (xg or 0.0)
        cum_g += (goals or 0)
        xg_cumulative.append({"i": i, "xg": round(cum_xg, 2), "goals": cum_g})

    # ── 4) 득점 기여 분포 (득점·도움 상위) ──
    cur.execute(f"""
        SELECT COALESCE(p.name_ko, p.name, '?') AS nm,
               SUM(mps.goals) AS g, SUM(mps.assists) AS a
        FROM match_player_stats mps
        JOIN events e ON e.id = mps.event_id
        LEFT JOIN players p ON p.id = mps.player_id
        WHERE mps.team_id = ?
          AND e.tournament_id = ?
          AND e.home_score IS NOT NULL
          AND (e.home_team_id = ? OR e.away_team_id = ?)
          {yc_e}
        GROUP BY mps.player_id
        HAVING (SUM(mps.goals) + SUM(mps.assists)) > 0
        ORDER BY g DESC, a DESC
        LIMIT 8
    """, (ss_id, tid, ss_id, ss_id, *yp))
    scorers = [{"name": nm, "g": g or 0, "a": a or 0} for nm, g, a in cur.fetchall()]

    conn.close()
    return jsonify({
        "team": team_info["name"], "team_id": team_id, "year": year or "전체",
        "goal_timing": {"for": gf_buckets, "against": ga_buckets, "total": timing_total},
        "first_goal": first_goal,
        "xg_cumulative": xg_cumulative,
        "xg_coverage": {"with_xg": xg_with, "total": xg_total},
        "scorers": scorers,
    })


_POISSON_MAX_GOALS = 5  # 스코어 매트릭스 최대 (0~5골)

# 리그별 포아송 모델 상수 (2026 실측 기반 재튜닝 — 2026-05-12, 표본 2배 누적)
# 실측 (79경기 K1 / 83경기 K2):
#   K1: pred home 43%/draw 39%/away 18% → actual 33%/32%/35%. away 과소예측·draw 과대.
#       → home_adv 1.04→0.98, away_adj 0.93→1.02, draw_boost 0.12→0.04
#   K2: pred home 42%/draw 12%/away 46% → actual 36%/31%/33%. draw 심각 과소예측.
#       → draw_boost 0.06→0.18, dc_rho 0.00→0.10 (Dixon-Coles 무승부 보정 가산)
# draw_boost 수식: new_draw% = (raw_draw + boost) / (1 + boost)
_LEAGUE_CONSTANTS = {
    # K1 "rolling_home": 2026-11-10 — home_adv/away_adj 고정값(2026에 맞춘 0.98/1.02) 대신 경기 직전 228경기 홈/원정 득점비를
    #   매 경기 추정(_rolling_home_coefs). 사전에 정한 창·수축값(튜닝 없음) walk-forward: K1 2024 32.0→37.1%, 2025 43.3→49.0%,
    #   2026 45.3→44.3%, 3시즌 가중 40.1→43.1% · Brier 0.2185→0.2171. K2는 개선 없어 미적용. 상세 checklist/work-log-2026-11-10.md
    410: {"home_adv": 0.98, "away_adj": 1.02, "draw_boost": 0.19, "dc_rho": 0.10, "shrinkage_k": 3, "rolling_home": True},  # K1: 2026-05-27 draw_boost 0.04→0.19 (calibration 정상화). 이전 0.04는 무승부를 한 번도 argmax로 안 잡음(예측 0 vs 실제 27/90=30%). 오프라인 스윕(analysis/predict_param_sweep.py)으로 base rate 매칭값 채택 — 예측 무승부 0→29(≈실제27), 1X2 50.0→51.1%, brier flat. in-sample 최대 hit(52.2%)은 노이즈로 판단해 안 좇음. home_adv/away_adj는 2026-05-12 미세보정 backfire(-1.3%p) 후 유지.

    777: {"home_adv": 0.96, "away_adj": 0.90, "draw_boost": 0.18, "dc_rho": 0.10, "shrinkage_k": 0, "use_sos": True},  # K2: draw boost ↑↑ + Dixon-Coles ρ. 2026-05-27 use_sos 활성화 — 오프라인 검증상 전반기 +6%p·후반 무해·brier flat (전·후반 분할 검증). K1은 use_sos 미설정(SOS가 hit 악화).
}
_DEFAULT_LEAGUE_CONSTANTS = {"home_adv": 1.00, "away_adj": 0.90, "draw_boost": 0.10, "dc_rho": 0.0, "shrinkage_k": 0}

# 시간 감쇠 계수: 경기 순위가 1 올라갈 때마다 가중치를 λ배로 감쇠
# 0.88 → 최근 경기 대비 10경기 전은 약 27% 비중, 20경기 전(전 시즌)은 약 7% 비중
_DECAY_LAMBDA = 0.88

# ── 인메모리 TTL 캐시 (예측 관련 반복 쿼리 최적화) ──────────────
_PRED_CACHE: dict = {}
_PRED_CACHE_TTL = 600  # 10분

def _pcache_get(key):
    entry = _PRED_CACHE.get(key)
    if entry and time.time() - entry[0] < _PRED_CACHE_TTL:
        return entry[1]
    return None

def _pcache_set(key, val):
    _PRED_CACHE[key] = (time.time(), val)


def _league_coefs(tid_filter, cur=None, as_of_ts=None):
    """리그 상수. cur·as_of_ts를 주면 rolling_home 리그는 그 시점 직전 데이터로 홈/원정 계수를 대체."""
    base = _LEAGUE_CONSTANTS.get(tid_filter, _DEFAULT_LEAGUE_CONSTANTS)
    if cur is None or as_of_ts is None or not base.get("rolling_home"):
        return base
    rolled = _rolling_home_coefs(cur, tid_filter, as_of_ts)
    return {**base, **rolled} if rolled else base


_ROLL_HOME_WINDOW = 228   # 직전 경기 수 (K1 한 시즌 ≈ 228)
_ROLL_HOME_SHRINK = 60    # 홈=원정(1.0) 쪽으로 당기는 가상 경기 수


def _rolling_home_coefs(cur, tid_filter, as_of_ts):
    """as_of_ts 직전 _ROLL_HOME_WINDOW경기의 홈/원정 평균 득점비 → {home_adv, away_adj}.
    가상 _ROLL_HOME_SHRINK경기(홈=원정)로 수축. 데이터 없으면 None(고정값 사용)."""
    key = f"roll_home:{tid_filter}:{as_of_ts}"
    hit = _pcache_get(key)
    if hit is not None:
        return hit or None
    cur.execute("""
        SELECT COUNT(*), SUM(home_score), SUM(away_score) FROM (
            SELECT home_score, away_score FROM events
            WHERE tournament_id=? AND date_ts < ?
              AND home_score IS NOT NULL AND away_score IS NOT NULL
            ORDER BY date_ts DESC LIMIT ?)
    """, (tid_filter, as_of_ts, _ROLL_HOME_WINDOW))
    n, hg, ag = cur.fetchone()
    res = {}
    if n and (hg or ag):
        m = (hg + ag) / 2.0                      # 총 득점의 절반 = 홈=원정일 때 각 팀 득점
        pad = _ROLL_HOME_SHRINK * m / n          # 가상 경기분 득점
        res = {"home_adv": (hg + pad) / (m + pad), "away_adj": (ag + pad) / (m + pad)}
    _pcache_set(key, res)
    return res or None


def _poisson_pmf(k, lam):
    """Poisson P(X=k) — math.exp/factorial 만 사용, scipy 불필요"""
    import math
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return (lam ** k) * math.exp(-lam) / math.factorial(k)


def _score_matrix(lam_h, lam_a, max_goals=_POISSON_MAX_GOALS, dc_rho=0.0):
    """
    홈/원정 람다로 스코어 매트릭스 반환.
    m[i][j] = P(홈 i골 × 원정 j골).
    마지막 행/열은 max_goals 이상 누적 포함.

    dc_rho: Dixon-Coles 보정 파라미터.
      rho > 0: 0-0/0-1/1-0/1-1 영역에서 1-1·0-0 확률 ↓, 1-0·0-1 확률 ↑ → 무승부 과다 예측 완화
      rho < 0: 반대 (무승부 과소 보정)
      rho = 0: 표준 포아송 (보정 없음)
    """
    ph = [_poisson_pmf(k, lam_h) for k in range(max_goals + 1)]
    pa = [_poisson_pmf(k, lam_a) for k in range(max_goals + 1)]
    # 꼬리 확률(max_goals+ 이상)을 마지막 칸에 합산
    ph[-1] += max(0.0, 1.0 - sum(ph))
    pa[-1] += max(0.0, 1.0 - sum(pa))
    matrix = [[ph[i] * pa[j] for j in range(max_goals + 1)] for i in range(max_goals + 1)]

    if dc_rho != 0.0:
        # Dixon-Coles tau: 저득점 4칸만 곱셈 보정 후 재정규화
        tau00 = max(0.0, 1.0 - lam_h * lam_a * dc_rho)
        tau01 = max(0.0, 1.0 + lam_h * dc_rho)
        tau10 = max(0.0, 1.0 + lam_a * dc_rho)
        tau11 = max(0.0, 1.0 - dc_rho)
        matrix[0][0] *= tau00
        matrix[0][1] *= tau01
        matrix[1][0] *= tau10
        matrix[1][1] *= tau11
        s = sum(sum(row) for row in matrix)
        if s > 0:
            matrix = [[v / s for v in row] for row in matrix]
    return matrix


def _matrix_outcomes(matrix, draw_boost=0.0):
    """
    스코어 매트릭스 → 홈승/무/원정승 확률 및 상위 5스코어.
    draw_boost: 0~1 스케일 오프셋. draw 확률에 더한 후 재정규화.
        K1처럼 무승부 비율 높은 리그에서 argmax outcome 결정 시 draw 선택 개선.
    """
    home_p = draw_p = away_p = 0.0
    scores = []
    n = len(matrix)
    for i in range(n):
        for j in range(n):
            p = matrix[i][j]
            scores.append({"home": i, "away": j, "prob": p})
            if i > j:
                home_p += p
            elif i == j:
                draw_p += p
            else:
                away_p += p
    draw_p += max(0.0, draw_boost)
    total = home_p + draw_p + away_p or 1
    scores.sort(key=lambda s: s["prob"], reverse=True)
    # 결과별(홈승/무/원정승) 최빈 스코어 — 예측 결과와 스코어 일치용
    # (전체 최빈 스코어는 대개 1-0이라 '무 예측인데 스코어는 1-0' 모순이 생김)
    by_outcome = {"home": None, "draw": None, "away": None}
    for s in scores:  # prob 내림차순
        key = "home" if s["home"] > s["away"] else "draw" if s["home"] == s["away"] else "away"
        if by_outcome[key] is None:
            by_outcome[key] = {"home": s["home"], "away": s["away"], "pct": round(s["prob"] * 100, 1)}
        if all(by_outcome.values()):
            break
    return {
        "home": round(home_p / total * 100),
        "draw": round(draw_p / total * 100),
        "away": round(away_p / total * 100),
        "top_scores": [
            {"home": s["home"], "away": s["away"], "pct": round(s["prob"] * 100, 1)}
            for s in scores[:5]
        ],
        "top_score_by_outcome": by_outcome,
    }


def _all_team_def(cur, tid_filter, year_str, as_of_ts):
    """
    리그 내 모든 팀의 평균 xg_against (경기당 실점 xG) 사전 계산.
    상대 강도(SOS) 보정용. xG 없으면 실제 실점으로 fallback.
    반환: {team_id: avg_xg_against}
    """
    _key = f"team_def:{tid_filter}:{year_str}:{as_of_ts}"
    cached = _pcache_get(_key)
    if cached is not None:
        return cached
    # 코릴레이티드 서브쿼리 → LEFT JOIN 집계로 교체 (경기 수만큼 서브쿼리 반복 제거)
    cur.execute("""
        WITH mps_agg AS (
            SELECT event_id, team_id, SUM(expected_goals) AS xg_sum
            FROM match_player_stats
            GROUP BY event_id, team_id
        )
        SELECT team_id, AVG(xg_a)
        FROM (
            SELECT e.home_team_id AS team_id,
                   COALESCE(m_away.xg_sum, e.away_score) AS xg_a
            FROM events e
            LEFT JOIN mps_agg m_away ON m_away.event_id=e.id AND m_away.team_id=e.away_team_id
            WHERE e.tournament_id=? AND e.home_score IS NOT NULL
              AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))=?
              AND e.date_ts < ?
            UNION ALL
            SELECT e.away_team_id AS team_id,
                   COALESCE(m_home.xg_sum, e.home_score) AS xg_a
            FROM events e
            LEFT JOIN mps_agg m_home ON m_home.event_id=e.id AND m_home.team_id=e.home_team_id
            WHERE e.tournament_id=? AND e.home_score IS NOT NULL
              AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))=?
              AND e.date_ts < ?
        )
        GROUP BY team_id
    """, (tid_filter, year_str, as_of_ts, tid_filter, year_str, as_of_ts))
    result = {row[0]: float(row[1]) for row in cur.fetchall() if row[1] is not None}
    _pcache_set(_key, result)
    return result


def _team_sos(cur, ss_id, tid_filter, year_str, as_of_ts, team_def_dict, league_def_avg):
    """
    팀이 만난 상대들의 평균 수비력 / 리그 평균 수비력.
    > 1.0: 약한 수비 상대들 만남 (xg_for 부풀림 의심) → 우리 atk를 디스카운트
    < 1.0: 강한 수비 상대들 만남 (xg_for 저평가) → 우리 atk를 부스트
    """
    cur.execute("""
        SELECT CASE WHEN e.home_team_id=? THEN e.away_team_id ELSE e.home_team_id END AS opp_id
        FROM events e
        WHERE e.tournament_id=?
          AND (e.home_team_id=? OR e.away_team_id=?)
          AND e.home_score IS NOT NULL
          AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))=?
          AND e.date_ts < ?
    """, (ss_id, tid_filter, ss_id, ss_id, year_str, as_of_ts))
    opp_defs = []
    for (opp_id,) in cur.fetchall():
        d = team_def_dict.get(opp_id)
        if d is not None:
            opp_defs.append(d)
    if not opp_defs or league_def_avg <= 0:
        return 1.0
    return (sum(opp_defs) / len(opp_defs)) / league_def_avg


def _team_rest_days(cur, tid_filter, ss_id, as_of_ts):
    """팀의 직전 완료 경기로부터의 휴식일. 없으면 None."""
    cur.execute("""
        SELECT date_ts FROM events
        WHERE tournament_id=?
          AND (home_team_id=? OR away_team_id=?)
          AND home_score IS NOT NULL AND date_ts < ?
        ORDER BY date_ts DESC LIMIT 1
    """, (tid_filter, ss_id, ss_id, as_of_ts))
    r = cur.fetchone()
    if not r:
        return None
    return int((as_of_ts - r[0]) / 86400)


def _rest_factor(rest_days):
    """
    휴식일 기반 λ 보정 계수.
    백테스트 분석(K2)에서 rest≤3일 → 홈승률 27.5% (4-7일 36.1% 대비 -8.6pt).
    → 짧은 rest 팀의 공격력을 9% 디스카운트.
    K1은 signal 약하지만 동일 적용 (효과 없으면 무해).
    """
    if rest_days is None:
        return 1.0
    if rest_days <= 3:
        return 0.91  # 피로
    return 1.0


def _predict_core(cur, home_ss, away_ss, tid_filter, as_of_ts, year_str,
                  apply_sos=False, apply_rest=True,
                  home_rest_days=None, away_rest_days=None,
                  decay=None):
    """
    포아송 기반 핵심 예측 (백테스트/실시간 공통).
    - as_of_ts 직전까지의 데이터만 사용 (look-ahead bias 차단)
    - 부상자 보정은 호출자가 책임 (백테스트는 부상 데이터가 시점성 없으므로 제외)
    - apply_sos: True면 상대 강도(SOS) 보정 적용
    - decay: 시간 감쇠 계수. None이면 _DECAY_LAMBDA(0.88) 사용. K1은 2024+2025+2026, K2는 2025+2026.
    반환: {lam_home, lam_away, pred_home/draw/away, top_scores, h_games, a_games, league_avg, matrix, sos_home, sos_away}
    None 반환: 양 팀 중 한 쪽 사전 경기 0 (cold start)
    """
    if decay is None:
        decay = _DECAY_LAMBDA
    coefs = _league_coefs(tid_filter, cur, as_of_ts)
    shrinkage_k = coefs.get("shrinkage_k", 0)
    # as_of_ts 포함 필수: 키에 없으면 rolling backtest가 첫 매치의 league_avg를 전 매치에 재사용하고,
    # 실시간 호출(as_of=now, 전 시즌 데이터)이 캐시를 오염시켜 과거 매치 예측에 look-ahead 유입.
    # (_all_team_def는 이미 as_of_ts 포함 — 동일 패턴으로 통일)
    _lavg_key = f"league_avg:{tid_filter}:{year_str}:{as_of_ts}"
    league_avg = _pcache_get(_lavg_key)
    if league_avg is None:
        cur.execute("""
            SELECT AVG(home_score + away_score) / 2.0
            FROM events
            WHERE tournament_id=? AND home_score IS NOT NULL AND away_score IS NOT NULL
              AND strftime('%Y', datetime(date_ts,'unixepoch','localtime'))=?
              AND date_ts < ?
        """, (tid_filter, year_str, as_of_ts))
        _r = cur.fetchone()
        league_avg = float(_r[0]) if _r and _r[0] else 1.3
        _pcache_set(_lavg_key, league_avg)

    def _team_xg(ss_id):
        # 학습 기간: K1은 최근 3시즌(데이터 부족 보강), K2는 최근 2시즌 — 현재 시즌 기준(2026: K1 2024~26, K2 2025~26)
        # P2(2026-04-29) 정합성 작업으로 2024 events 메타 복구되어 K1 백필 활용 가능
        years = _season_window(3 if tid_filter == 410 else 2)
        year_ph = ",".join("?" * len(years))   # 플레이스홀더 개수만 조립 — 값은 바인딩
        # 팀 경기만 상관 서브쿼리로 집계 (2026-11-10): 이전 'mps 전체 GROUP BY 후 JOIN'은 호출마다 테이블 전체를
        # 집계해 5.8ms → 0.8ms/호출(결과 동일 검증). 예측·백테스트·시즌 시뮬·승강 PO가 모두 이 경로를 탄다.
        # SUM은 NULL을 무시하므로 expected_goals IS NOT NULL 조건과 같은 값.
        cur.execute(f"""
            SELECT e.id, e.home_team_id=? AS is_home, e.home_score, e.away_score,
                   (SELECT SUM(s.expected_goals) FROM match_player_stats s
                     WHERE s.event_id = e.id AND s.team_id = ?) AS xg_for,
                   (SELECT SUM(s.expected_goals) FROM match_player_stats s
                     WHERE s.event_id = e.id AND s.team_id IS NOT NULL AND s.team_id != ?) AS xg_against
            FROM events e
            WHERE e.tournament_id=?
              AND (e.home_team_id=? OR e.away_team_id=?)
              AND e.home_score IS NOT NULL AND e.away_score IS NOT NULL
              AND e.date_ts < ?
              AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) IN ({year_ph})
            ORDER BY e.date_ts DESC
        """, (ss_id, ss_id, ss_id, tid_filter, ss_id, ss_id, as_of_ts, *years))
        rows = cur.fetchall()
        if not rows:
            return None
        wf = wa = wt = 0.0
        for rank, (_id, is_home, hs, as_, xg_f, xg_a) in enumerate(rows):
            w = decay ** rank
            gf = hs if is_home else as_
            ga = as_ if is_home else hs
            wf += w * (float(xg_f) if xg_f is not None else float(gf or 0))
            wa += w * (float(xg_a) if xg_a is not None else float(ga or 0))
            wt += w
        # Empirical Bayes shrinkage: 표본 부족 팀의 추정치를 리그 평균(prior)으로 끌어당김
        # shrinkage_k=가상 prior 경기 수. 표본 wt가 클수록 prior 영향 ↓
        if shrinkage_k > 0:
            return {
                "games":       len(rows),
                "xg_for":     (wf + shrinkage_k * league_avg) / (wt + shrinkage_k),
                "xg_against": (wa + shrinkage_k * league_avg) / (wt + shrinkage_k),
            }
        return {"games": len(rows), "xg_for": wf / wt, "xg_against": wa / wt}

    h = _team_xg(home_ss)
    a = _team_xg(away_ss)
    if not h or not a:
        return None

    h_atk = (h["xg_for"]     / league_avg) if league_avg else 1.0
    h_def = (h["xg_against"] / league_avg) if league_avg else 1.0
    a_atk = (a["xg_for"]     / league_avg) if league_avg else 1.0
    a_def = (a["xg_against"] / league_avg) if league_avg else 1.0

    # ── 상대 강도(SOS) 보정 ──
    # 양 팀 모두 6경기 이상 + 클램핑(0.88~1.12)으로 노이즈 억제
    # 리그별 use_sos 코프로도 켤 수 있음 (K2: 2026-05-27 검증 — 전반기 +6%p, 후반기 무해, brier flat.
    #   K1은 off 유지 — 균형 리그라 SOS 과보정으로 hit -1.1%p 악화).
    apply_sos = apply_sos or coefs.get("use_sos", False)
    sos_home = sos_away = 1.0
    if apply_sos and h["games"] >= 6 and a["games"] >= 6:
        team_def = _all_team_def(cur, tid_filter, year_str, as_of_ts)
        if team_def:
            league_def_avg = sum(team_def.values()) / len(team_def)
            sos_home = _team_sos(cur, home_ss, tid_filter, year_str, as_of_ts, team_def, league_def_avg)
            sos_away = _team_sos(cur, away_ss, tid_filter, year_str, as_of_ts, team_def, league_def_avg)
            sos_home = max(0.88, min(1.12, sos_home))
            sos_away = max(0.88, min(1.12, sos_away))
            h_atk = h_atk / sos_home
            a_atk = a_atk / sos_away

    lam_h = max(0.1, h_atk * a_def * league_avg * coefs["home_adv"])
    lam_a = max(0.1, a_atk * h_def * league_avg * coefs["away_adj"])

    # 휴식일 보정 (≤3일 연전 시 피로 패널티)
    rest_factor_home = rest_factor_away = 1.0
    if apply_rest:
        rh = home_rest_days if home_rest_days is not None else _team_rest_days(cur, tid_filter, home_ss, as_of_ts)
        ra = away_rest_days if away_rest_days is not None else _team_rest_days(cur, tid_filter, away_ss, as_of_ts)
        rest_factor_home = _rest_factor(rh)
        rest_factor_away = _rest_factor(ra)
        lam_h *= rest_factor_home
        lam_a *= rest_factor_away

    matrix   = _score_matrix(lam_h, lam_a, dc_rho=coefs.get("dc_rho", 0.0))
    outcomes = _matrix_outcomes(matrix, draw_boost=coefs.get("draw_boost", 0.0))
    return {
        "lam_home":   lam_h,
        "lam_away":   lam_a,
        "pred_home":  outcomes["home"],
        "pred_draw":  outcomes["draw"],
        "pred_away":  outcomes["away"],
        "top_scores": outcomes["top_scores"],
        "top_score_by_outcome": outcomes["top_score_by_outcome"],
        "h_games":    h["games"],
        "a_games":    a["games"],
        "league_avg": league_avg,
        "matrix":     matrix,
        "sos_home":   round(sos_home, 3),
        "sos_away":   round(sos_away, 3),
        "rest_home":  round(rest_factor_home, 3),
        "rest_away":  round(rest_factor_away, 3),
    }


@app.route("/api/match-prediction")
@cached_response(ttl=1800)
def get_match_prediction():
    """두 팀 간 예측 보고서: 포아송 승률·스코어 매트릭스·신뢰도·부상자 반영"""
    home_id = request.args.get("homeTeam")
    away_id = request.args.get("awayTeam")
    home_info = next((t for t in TEAMS if t["id"] == home_id), None)
    away_info = next((t for t in TEAMS if t["id"] == away_id), None)
    if not home_info or not away_info:
        return jsonify({}), 404

    hid = home_info["sofascore_id"]
    aid = away_info["sofascore_id"]
    # 리그 구분: K1(410) or K2(777)
    league = home_info.get("league", "K2")
    tid_filter = 410 if league == "K1" else 777

    db_path = DB_PATH
    conn = sqlite3.connect(db_path)
    cur  = conn.cursor()

    import datetime
    now_month = datetime.datetime.now().month
    now_year  = str(datetime.datetime.now().year)

    def compute_standings(year):
        """현재 순위표 계산 (해당 리그 기준)"""
        cur.execute("""
            SELECT home_team_id, away_team_id, home_score, away_score
            FROM events
            WHERE tournament_id=? AND home_score IS NOT NULL AND away_score IS NOT NULL
              AND strftime('%Y', datetime(date_ts,'unixepoch','localtime'))=?
        """, (tid_filter, year,))
        standing = {}
        for home_id, away_id, hs, as_ in cur.fetchall():
            for tid, gf, ga, is_home in [(home_id, hs, as_, True), (away_id, as_, hs, False)]:
                if tid not in standing:
                    standing[tid] = {"played": 0, "w": 0, "d": 0, "l": 0, "gf": 0, "ga": 0, "pts": 0}
                s = standing[tid]
                s["played"] += 1
                s["gf"] += gf; s["ga"] += ga
                if gf > ga:
                    s["w"] += 1; s["pts"] += 3
                elif gf == ga:
                    s["d"] += 1; s["pts"] += 1
                else:
                    s["l"] += 1
        # 정렬: pts → gd → gf
        ranked = sorted(standing.items(),
                        key=lambda x: (x[1]["pts"], x[1]["gf"] - x[1]["ga"], x[1]["gf"]),
                        reverse=True)
        result = {}
        for rank, (tid, s) in enumerate(ranked, 1):
            result[tid] = {**s, "rank": rank, "gd": s["gf"] - s["ga"]}
        return result

    standings = compute_standings(now_year)

    def team_stats(ss_id, side_home):
        """팀 전반 지표 계산"""
        cur.execute("""
            SELECT COUNT(*) g,
                   SUM(CASE WHEN home_score>away_score THEN 1 ELSE 0 END) w,
                   SUM(CASE WHEN home_score=away_score THEN 1 ELSE 0 END) d,
                   SUM(home_score) gf, SUM(away_score) ga
            FROM events WHERE tournament_id=? AND home_team_id=?
              AND strftime('%Y', datetime(date_ts,'unixepoch','localtime'))=?
        """, (tid_filter, ss_id, now_year))
        hrow = cur.fetchone()
        cur.execute("""
            SELECT COUNT(*) g,
                   SUM(CASE WHEN away_score>home_score THEN 1 ELSE 0 END) w,
                   SUM(CASE WHEN home_score=away_score THEN 1 ELSE 0 END) d,
                   SUM(away_score) gf, SUM(home_score) ga
            FROM events WHERE tournament_id=? AND away_team_id=?
              AND strftime('%Y', datetime(date_ts,'unixepoch','localtime'))=?
        """, (tid_filter, ss_id, now_year))
        arow = cur.fetchone()
        hg,hw,hd,hgf,hga = hrow
        ag,aw,ad,agf,aga = arow
        hg  = hg  or 0; hw  = hw  or 0; hd  = hd  or 0; hgf = hgf or 0; hga = hga or 0
        ag  = ag  or 0; aw  = aw  or 0; ad  = ad  or 0; agf = agf or 0; aga = aga or 0
        total_g = hg + ag
        total_w = hw + aw
        home_wr = hw / (hg or 1) * 100
        away_wr = aw / (ag or 1) * 100

        # 최근 5경기 폼 — score NULL(미래 매치/취소 매치) 제외
        cur.execute("""
            SELECT home_score, away_score, home_team_id FROM events
            WHERE tournament_id=? AND (home_team_id=? OR away_team_id=?)
              AND home_score IS NOT NULL AND away_score IS NOT NULL
            ORDER BY date_ts DESC LIMIT 5
        """, (tid_filter, ss_id, ss_id))
        recent = cur.fetchall()
        form = []
        for hs, as_, ht in recent:
            is_home = ht == ss_id
            gf = hs if is_home else as_
            ga = as_ if is_home else hs
            form.append("W" if gf>ga else "D" if gf==ga else "L")

        # 월별 승률 — 현재 달 기준 과거 데이터 (미래 매치 제외)
        cur.execute("""
            SELECT SUM(g), SUM(w) FROM (
                SELECT COUNT(*) g, SUM(CASE WHEN home_score>away_score THEN 1 ELSE 0 END) w
                FROM events WHERE tournament_id=? AND home_team_id=?
                  AND home_score IS NOT NULL AND away_score IS NOT NULL
                  AND CAST(strftime('%m', datetime(date_ts,'unixepoch','localtime')) AS INT)=?
                UNION ALL
                SELECT COUNT(*) g, SUM(CASE WHEN away_score>home_score THEN 1 ELSE 0 END) w
                FROM events WHERE tournament_id=? AND away_team_id=?
                  AND home_score IS NOT NULL AND away_score IS NOT NULL
                  AND CAST(strftime('%m', datetime(date_ts,'unixepoch','localtime')) AS INT)=?
            )
        """, (tid_filter, ss_id, now_month, tid_filter, ss_id, now_month))
        mr = cur.fetchone()
        month_wr = (mr[1] or 0)/(mr[0] or 1)*100 if (mr and mr[0]) else None

        # 홈/원정 격차
        ha_gap = home_wr - away_wr

        # 득점 top3 (현재 시즌)
        cur.execute("""
            SELECT MAX(strftime('%Y', datetime(date_ts,'unixepoch','localtime')))
            FROM events WHERE tournament_id=?
        """, (tid_filter,))
        _row = cur.fetchone()
        latest_yr = _row[0] if _row and _row[0] else str(datetime.now().year)
        cur.execute("""
            SELECT mps.player_id, COALESCE(p.name_ko, mps.player_name, p.name), SUM(mps.goals) g
            FROM match_player_stats mps
            JOIN events e ON mps.event_id=e.id
            LEFT JOIN players p ON mps.player_id=p.id
            WHERE mps.team_id=? AND e.tournament_id=?
              AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))=?
              AND mps.goals>0
            GROUP BY mps.player_id ORDER BY g DESC LIMIT 3
        """, (ss_id, tid_filter, latest_yr))
        top_scorers = [{"id": r[0], "name": r[1], "goals": r[2]} for r in cur.fetchall()]

        avg_gf = ((hgf or 0)+(agf or 0)) / (total_g or 1)
        avg_ga = ((hga or 0)+(aga or 0)) / (total_g or 1)

        # ── 클린시트 / 무득점 경기 비율
        cur.execute("""
            SELECT
                SUM(CASE WHEN is_home=1 AND away_g=0 THEN 1
                         WHEN is_home=0 AND home_g=0 THEN 1 ELSE 0 END) cs,
                SUM(CASE WHEN is_home=1 AND home_g=0 THEN 1
                         WHEN is_home=0 AND away_g=0 THEN 1 ELSE 0 END) blank,
                COUNT(*) total
            FROM (
                SELECT home_score home_g, away_score away_g, 1 is_home
                FROM events WHERE tournament_id=? AND home_team_id=?
                  AND home_score IS NOT NULL AND away_score IS NOT NULL
                  AND strftime('%Y', datetime(date_ts,'unixepoch','localtime'))=?
                UNION ALL
                SELECT home_score home_g, away_score away_g, 0 is_home
                FROM events WHERE tournament_id=? AND away_team_id=?
                  AND home_score IS NOT NULL AND away_score IS NOT NULL
                  AND strftime('%Y', datetime(date_ts,'unixepoch','localtime'))=?
            )
        """, (tid_filter, ss_id, now_year, tid_filter, ss_id, now_year))
        cs_row = cur.fetchone()
        cs_count  = (cs_row[0] or 0) if cs_row else 0
        blank_cnt = (cs_row[1] or 0) if cs_row else 0
        cs_total  = (cs_row[2] or 0) if cs_row else 0
        clean_sheet_rate = cs_count  / (cs_total or 1) * 100
        blank_rate       = blank_cnt / (cs_total or 1) * 100

        # ── 접전 경기 (1골차) 승/패
        cur.execute("""
            SELECT
                SUM(CASE WHEN gf-ga=1 THEN 1 ELSE 0 END) cw,
                SUM(CASE WHEN ga-gf=1 THEN 1 ELSE 0 END) cl,
                SUM(CASE WHEN ABS(gf-ga)=1 THEN 1 ELSE 0 END) ct
            FROM (
                SELECT home_score gf, away_score ga FROM events
                WHERE tournament_id=? AND home_team_id=?
                  AND home_score IS NOT NULL AND away_score IS NOT NULL
                  AND strftime('%Y', datetime(date_ts,'unixepoch','localtime'))=?
                UNION ALL
                SELECT away_score gf, home_score ga FROM events
                WHERE tournament_id=? AND away_team_id=?
                  AND home_score IS NOT NULL AND away_score IS NOT NULL
                  AND strftime('%Y', datetime(date_ts,'unixepoch','localtime'))=?
            )
        """, (tid_filter, ss_id, now_year, tid_filter, ss_id, now_year))
        cl_row = cur.fetchone()
        close_win   = (cl_row[0] or 0) if cl_row else 0
        close_loss  = (cl_row[1] or 0) if cl_row else 0
        close_total = (cl_row[2] or 0) if cl_row else 0
        close_wr = close_win / (close_total or 1) * 100

        # ── 대량 득점 (3골+) 빈도
        cur.execute("""
            SELECT SUM(CASE WHEN gf>=3 THEN 1 ELSE 0 END), COUNT(*) FROM (
                SELECT home_score gf FROM events
                WHERE tournament_id=? AND home_team_id=?
                  AND home_score IS NOT NULL
                  AND strftime('%Y', datetime(date_ts,'unixepoch','localtime'))=?
                UNION ALL
                SELECT away_score gf FROM events
                WHERE tournament_id=? AND away_team_id=?
                  AND away_score IS NOT NULL
                  AND strftime('%Y', datetime(date_ts,'unixepoch','localtime'))=?
            )
        """, (tid_filter, ss_id, now_year, tid_filter, ss_id, now_year))
        bs_row = cur.fetchone()
        big_score_rate = (bs_row[0] or 0) / (bs_row[1] or 1) * 100 if bs_row else 0

        # ── xG 효율 (match_player_stats)
        cur.execute("""
            SELECT SUM(mps.goals), SUM(mps.expected_goals)
            FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
            WHERE mps.team_id=? AND e.tournament_id=?
              AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))=?
        """, (ss_id, tid_filter, latest_yr))
        xg_row = cur.fetchone()
        xg_actual = (xg_row[0] or 0) if xg_row else 0
        xg_sum_val = (xg_row[1] or 0) if xg_row else 0
        xg_efficiency = (xg_actual / xg_sum_val) if xg_sum_val >= 3 else None

        # ── 연속 기록 (최근 15경기 기준) — score NULL(미래 매치) 제외
        cur.execute("""
            SELECT home_score, away_score, home_team_id FROM events
            WHERE tournament_id=? AND (home_team_id=? OR away_team_id=?)
              AND home_score IS NOT NULL AND away_score IS NOT NULL
            ORDER BY date_ts DESC LIMIT 15
        """, (tid_filter, ss_id, ss_id))
        streak_rows = cur.fetchall()
        streak_res = []
        for hs, as_, ht in streak_rows:
            ih = ht == ss_id
            gf_s = hs if ih else as_
            ga_s = as_ if ih else hs
            streak_res.append("W" if gf_s > ga_s else "D" if gf_s == ga_s else "L")
        win_streak = sum(1 for _ in __import__("itertools").takewhile(lambda r: r=="W",  streak_res))
        unbeat_streak = sum(1 for _ in __import__("itertools").takewhile(lambda r: r!="L", streak_res))
        loss_streak = sum(1 for _ in __import__("itertools").takewhile(lambda r: r=="L",  streak_res))

        # ── 최근 5경기 득점 추세 vs 시즌 평균
        recent5_gf = sum(
            (hs if ht==ss_id else as_)
            for hs, as_, ht in streak_rows[:5]
        )
        recent5_avg = recent5_gf / min(5, len(streak_rows)) if streak_rows else avg_gf

        # ── 득점 의존도 (top scorer 기여율)
        total_team_goals = (hgf or 0) + (agf or 0)
        scorer_dep = None
        if top_scorers and total_team_goals >= 5:
            scorer_dep = top_scorers[0]["goals"] / total_team_goals * 100

        # ── 유의사항 도출 ──
        notes = []

        # 연승/무패/연패 스트릭
        if win_streak >= 4:
            notes.append(f"현재 {win_streak}연승 행진 중")
        elif win_streak >= 3:
            notes.append(f"최근 {win_streak}연승")
        elif unbeat_streak >= 6:
            notes.append(f"최근 {unbeat_streak}경기 무패")
        if loss_streak >= 3:
            notes.append(f"현재 {loss_streak}연패 위기")
        elif form.count("L") >= 3 and loss_streak < 3:
            notes.append("최근 5경기 부진")

        # 홈/원정 강세
        if ha_gap > 20:
            notes.append(f"홈에서 특히 강함 (홈승률 {home_wr:.0f}% vs 원정 {away_wr:.0f}%)")
        elif ha_gap < -10:
            notes.append(f"원정이 오히려 강함 (원정승률 {away_wr:.0f}% vs 홈 {home_wr:.0f}%)")

        # 월별 강/약세
        if month_wr is not None:
            mn = ["1월","2월","3월","4월","5월","6월","7월","8월","9월","10월","11월","12월"][now_month-1]
            if month_wr >= 60:
                notes.append(f"{mn} 절정 (역대 {mn} 승률 {month_wr:.0f}%)")
            elif month_wr >= 50:
                notes.append(f"{mn} 강세 (역대 {mn} 승률 {month_wr:.0f}%)")
            elif month_wr <= 20:
                notes.append(f"{mn} 징크스 (역대 {mn} 승률 {month_wr:.0f}%)")
            elif month_wr <= 33:
                notes.append(f"{mn} 약세 (역대 {mn} 승률 {month_wr:.0f}%)")

        # 클린시트 / 수비력
        if clean_sheet_rate >= 50:
            notes.append(f"수비 철벽 (무실점률 {clean_sheet_rate:.0f}%)")
        elif clean_sheet_rate >= 35:
            notes.append(f"수비 견고 (무실점률 {clean_sheet_rate:.0f}%)")

        # 무득점 경기
        if blank_rate >= 40:
            notes.append(f"득점력 불안 (무득점 경기 {blank_rate:.0f}%)")
        elif blank_rate >= 30:
            notes.append(f"간헐적 득점 침묵 ({blank_rate:.0f}%)")

        # 접전 강/약
        if close_total >= 3:
            if close_wr >= 67:
                notes.append(f"접전에서 강함 (1골차 승률 {close_wr:.0f}%)")
            elif close_wr <= 30:
                notes.append(f"접전에서 약함 (1골차 승률 {close_wr:.0f}%)")

        # 대량 득점 폭발력
        if big_score_rate >= 40:
            notes.append(f"폭발적 공격력 (3골+ 경기 {big_score_rate:.0f}%)")

        # xG 효율
        if xg_efficiency is not None:
            if xg_efficiency >= 1.3:
                notes.append(f"결정력 탁월 (xG 대비 +{(xg_efficiency-1)*100:.0f}% 득점)")
            elif xg_efficiency <= 0.7:
                notes.append(f"결정력 부족 (xG 대비 -{(1-xg_efficiency)*100:.0f}% 손실)")

        # 득점력/실점 기본
        if avg_gf >= 2.0:
            notes.append(f"고득점 팀 (경기당 {avg_gf:.1f}골)")
        elif avg_gf >= 1.6:
            notes.append(f"공격적 (경기당 {avg_gf:.1f}골)")
        if avg_ga >= 2.0:
            notes.append(f"실점 다발 (경기당 {avg_ga:.1f}실점)")
        elif avg_ga >= 1.6:
            notes.append(f"수비 취약 (경기당 {avg_ga:.1f}실점)")

        # 득점 의존도
        if scorer_dep is not None and scorer_dep >= 50:
            notes.append(f"{top_scorers[0]['name']} 원톱 의존 ({scorer_dep:.0f}%)")

        # 최근 득점 추세
        if len(streak_rows) >= 3 and avg_gf > 0:
            if recent5_avg >= avg_gf * 1.4:
                notes.append(f"최근 공격력 급상승 (최근 {recent5_avg:.1f} vs 시즌 {avg_gf:.1f})")
            elif recent5_avg <= avg_gf * 0.55:
                notes.append(f"최근 득점 침체 (최근 {recent5_avg:.1f} vs 시즌 {avg_gf:.1f})")

        return {
            "total_games": total_g,
            "win_rate": total_w/(total_g or 1)*100,
            "home_wr": home_wr,
            "away_wr": away_wr,
            "form": form,
            "month_wr": month_wr,
            "notes": notes,
            "top_scorers": top_scorers,
            "avg_gf": avg_gf,
            "avg_ga": avg_ga,
            "standing": standings.get(ss_id),
        }

    # H2H 직접 전적 (전 리그/전 시즌 — tournament_id 무관, 두 팀 간 만남 모두 집계)
    cur.execute("""
        SELECT COUNT(*) g,
               SUM(CASE WHEN home_team_id=? THEN
                     CASE WHEN home_score>away_score THEN 1 ELSE 0 END
                   ELSE
                     CASE WHEN away_score>home_score THEN 1 ELSE 0 END
                   END) w,
               SUM(CASE WHEN home_score=away_score THEN 1 ELSE 0 END) d
        FROM events
        WHERE home_score IS NOT NULL
          AND ((home_team_id=? AND away_team_id=?) OR (home_team_id=? AND away_team_id=?))
    """, (hid, hid, aid, aid, hid))
    h2h = cur.fetchone()
    h2h_g, h2h_w, h2h_d = h2h
    h2h_l = (h2h_g or 0) - (h2h_w or 0) - (h2h_d or 0)

    home_stats = team_stats(hid, True)
    away_stats = team_stats(aid, False)

    # ──────────────────────────────────────────────────────────────
    # 포아송 기반 예측 (v2)
    # ──────────────────────────────────────────────────────────────

    def team_xg_avg(ss_id):
        """팀의 경기당 xG(for/against) — 최근 2시즌 시간 감쇠 가중 평균, xG null은 실점으로 fallback"""
        yrs2 = _season_window(2)
        cur.execute("""
            SELECT e.id,
                   e.home_team_id=? AS is_home,
                   e.home_score, e.away_score,
                   (SELECT SUM(mps.expected_goals) FROM match_player_stats mps
                    WHERE mps.event_id=e.id AND mps.team_id=?) AS xg_for,
                   (SELECT SUM(mps.expected_goals) FROM match_player_stats mps
                    WHERE mps.event_id=e.id AND mps.team_id IS NOT NULL
                      AND mps.team_id != ?) AS xg_against
            FROM events e
            WHERE e.tournament_id=?
              AND (e.home_team_id=? OR e.away_team_id=?)
              AND e.home_score IS NOT NULL AND e.away_score IS NOT NULL
              AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) IN (?, ?)
            ORDER BY e.date_ts DESC
        """, (ss_id, ss_id, ss_id, tid_filter, ss_id, ss_id, *yrs2))
        rows = cur.fetchall()
        if not rows:
            return {"games": 0, "xg_for": 1.3, "xg_against": 1.3}
        _decay = _DECAY_LAMBDA
        wf = wa = wt = 0.0
        for rank, (_id, is_home, hs, as_, xg_f, xg_a) in enumerate(rows):
            w = _decay ** rank
            gf = hs if is_home else as_
            ga = as_ if is_home else hs
            wf += w * (float(xg_f) if xg_f is not None else float(gf or 0))
            wa += w * (float(xg_a) if xg_a is not None else float(ga or 0))
            wt += w
        return {
            "games": len(rows),
            "xg_for":  wf / wt,
            "xg_against": wa / wt,
        }

    home_xg = team_xg_avg(hid)
    away_xg = team_xg_avg(aid)

    # 리그 평균 팀당 득점(= 경기당 총득점 / 2) — 공격/수비 계수 정규화용
    cur.execute("""
        SELECT AVG(home_score + away_score) / 2.0
        FROM events
        WHERE tournament_id=? AND home_score IS NOT NULL AND away_score IS NOT NULL
          AND strftime('%Y', datetime(date_ts,'unixepoch','localtime'))=?
    """, (tid_filter, now_year))
    _row = cur.fetchone()
    league_avg = float(_row[0]) if _row and _row[0] else 1.3

    # 공격/수비 레이팅 (1.0 = 리그 평균)
    h_atk = (home_xg["xg_for"]    / league_avg) if league_avg else 1.0
    h_def = (home_xg["xg_against"] / league_avg) if league_avg else 1.0
    a_atk = (away_xg["xg_for"]    / league_avg) if league_avg else 1.0
    a_def = (away_xg["xg_against"] / league_avg) if league_avg else 1.0

    h_atk_adj = h_atk
    a_atk_adj = a_atk

    # 최종 람다
    # rolling_home 리그는 현재 시점 직전 데이터로 홈/원정 계수 추정 (시간 단위로 끊어 캐시 키 안정화)
    _coefs   = _league_coefs(tid_filter, cur, int(time.time()) // 3600 * 3600)
    lam_home = max(0.1, h_atk_adj * a_def * league_avg * _coefs["home_adv"])
    lam_away = max(0.1, a_atk_adj * h_def * league_avg * _coefs["away_adj"])

    matrix     = _score_matrix(lam_home, lam_away, dc_rho=_coefs.get("dc_rho", 0.0))
    outcomes   = _matrix_outcomes(matrix, draw_boost=_coefs.get("draw_boost", 0.0))
    pred_home  = outcomes["home"]
    pred_draw  = outcomes["draw"]
    pred_away  = outcomes["away"]
    top_scores = outcomes["top_scores"]

    # 스코어 매트릭스 소수점 정리 (% 단위)
    score_matrix_pct = [[round(matrix[i][j] * 100, 1) for j in range(len(matrix))] for i in range(len(matrix))]

    # ──────────────────────────────────────────────────────────────
    # 신뢰도 배지
    # ──────────────────────────────────────────────────────────────
    h2h_games_cnt = h2h_g or 0
    season_games  = min(home_xg["games"], away_xg["games"])
    # 2026-05-12 임계값 재조정: high가 표본의 70%(K1 55/79)로 변별력 부족 +
    # K2 high<med 역전 → high 더 엄격(h2h≥8 AND season≥10)으로 표본 줄여 회복.
    # backtest 효과: K1 high 49.1%→51.1%, K2 high 43.6%→47.6%로 단조성(high>med>low) 회복.
    if h2h_games_cnt >= 8 and season_games >= 10:
        conf_level = "high"
    elif h2h_games_cnt >= 3 or season_games >= 6:
        conf_level = "med"
    else:
        conf_level = "low"

    # ──────────────────────────────────────────────────────────────
    # 최근 10경기 승점 이동(트렌드 라인용)
    # ──────────────────────────────────────────────────────────────
    def form_points(ss_id):
        cur.execute("""
            SELECT home_score, away_score, home_team_id, date_ts FROM events
            WHERE tournament_id=? AND (home_team_id=? OR away_team_id=?)
              AND home_score IS NOT NULL AND away_score IS NOT NULL
            ORDER BY date_ts DESC LIMIT 10
        """, (tid_filter, ss_id, ss_id))
        rows = list(reversed(cur.fetchall()))  # 과거→최근
        pts = []
        for hs, as_, ht, _dt in rows:
            is_home = ht == ss_id
            gf = hs if is_home else as_
            ga = as_ if is_home else hs
            pts.append(3 if gf > ga else 1 if gf == ga else 0)
        return pts

    home_form_pts = form_points(hid)
    away_form_pts = form_points(aid)

    # ──────────────────────────────────────────────────────────────
    # 골 타이밍 (시간대별 득점/실점) — 전후반 미니 차트용
    # ──────────────────────────────────────────────────────────────
    def goal_timing(ss_id):
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='goal_events'")
        if not cur.fetchone():
            return {"for": [0]*6, "against": [0]*6, "buckets": 6}
        # 15분 구간 6버킷: 0-15·16-30·31-45·46-60·61-75·76-90+ (added time는 45/90 경계 흡수)
        def _buckets(own):
            op = "=" if own else "!="
            cur.execute(f"""
                SELECT MIN(5, MAX(0, (g.minute - 1) / 15)) AS bk, COUNT(*)
                FROM goal_events g JOIN events e ON g.event_id=e.id
                WHERE e.tournament_id=? AND g.team_id {op} ?
                  AND (e.home_team_id=? OR e.away_team_id=?)
                  AND g.minute IS NOT NULL
                GROUP BY bk
            """, (tid_filter, ss_id, ss_id, ss_id))
            arr = [0]*6
            for bk, cnt in cur.fetchall():
                if bk is not None and 0 <= int(bk) <= 5:
                    arr[int(bk)] = int(cnt)
            return arr
        return {"for": _buckets(True), "against": _buckets(False), "buckets": 6}

    home_timing = goal_timing(hid)
    away_timing = goal_timing(aid)

    # ──────────────────────────────────────────────────────────────
    # 세트피스 분석 (fromSetPiece + penalty = 세트피스, regular = 오픈플레이, ownGoal = 별도)
    # ──────────────────────────────────────────────────────────────
    def setpiece_analysis(ss_id):
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='goal_events'")
        if not cur.fetchone():
            return {"goals_total": 0, "setpiece_goals": 0, "setpiece_pct": None,
                    "penalty_goals": 0, "freekick_goals": 0,
                    "conceded_total": 0, "setpiece_conceded": 0, "setpiece_conceded_pct": None}
        # 득점
        cur.execute("""
            SELECT COUNT(*),
                   SUM(CASE WHEN g.goal_type IN ('fromSetPiece','penalty') THEN 1 ELSE 0 END),
                   SUM(CASE WHEN g.goal_type='penalty' THEN 1 ELSE 0 END),
                   SUM(CASE WHEN g.goal_type='fromSetPiece' THEN 1 ELSE 0 END)
            FROM goal_events g JOIN events e ON g.event_id=e.id
            WHERE e.tournament_id=? AND g.team_id=?
              AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))=?
        """, (tid_filter, ss_id, now_year))
        r = cur.fetchone() or (0, 0, 0, 0)
        total, sp, pk, fk = (r[0] or 0), (r[1] or 0), (r[2] or 0), (r[3] or 0)

        # 실점 (상대가 우리 경기에서 넣은 골 중 세트피스)
        cur.execute("""
            SELECT COUNT(*),
                   SUM(CASE WHEN g.goal_type IN ('fromSetPiece','penalty') THEN 1 ELSE 0 END)
            FROM goal_events g JOIN events e ON g.event_id=e.id
            WHERE e.tournament_id=? AND g.team_id != ?
              AND (e.home_team_id=? OR e.away_team_id=?)
              AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))=?
        """, (tid_filter, ss_id, ss_id, ss_id, now_year))
        r2 = cur.fetchone() or (0, 0)
        conc_total, conc_sp = (r2[0] or 0), (r2[1] or 0)

        return {
            "goals_total":          total,
            "setpiece_goals":       sp,
            "setpiece_pct":         round(sp/total*100, 1) if total else None,
            "penalty_goals":        pk,
            "freekick_goals":       fk,
            "conceded_total":       conc_total,
            "setpiece_conceded":    conc_sp,
            "setpiece_conceded_pct": round(conc_sp/conc_total*100, 1) if conc_total else None,
        }

    home_sp = setpiece_analysis(hid)
    away_sp = setpiece_analysis(aid)

    # ── 카드(옐로/레드) 시즌 통계 ────────────────────────────
    # card_events 7K건 + events tournament/year 필터 → 가벼움
    def cards_analysis(ss_id):
        cur.execute("""
            SELECT COUNT(DISTINCT e.id) AS games,
                   COALESCE(SUM(CASE WHEN c.card_type IN ('yellow','yellowRed') THEN 1 ELSE 0 END), 0) AS yc,
                   COALESCE(SUM(CASE WHEN c.card_type='red' THEN 1 ELSE 0 END), 0) AS rc
            FROM events e
            LEFT JOIN card_events c ON c.event_id = e.id AND c.team_id = ?
            WHERE e.tournament_id=? AND e.home_score IS NOT NULL
              AND (e.home_team_id=? OR e.away_team_id=?)
              AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))=?
              AND e.id < 50000000
        """, (ss_id, tid_filter, ss_id, ss_id, now_year))
        r = cur.fetchone() or (0, 0, 0)
        games, yc, rc = (r[0] or 0), (r[1] or 0), (r[2] or 0)
        return {
            "games":      games,
            "yellow":     yc,
            "red":        rc,
            "y_per_game": round(yc/games, 2) if games else None,
            "r_per_game": round(rc/games, 3) if games else None,
        }

    home_cards = cards_analysis(hid)
    away_cards = cards_analysis(aid)

    # ── 팀 스타일(빌드업/경합/돌파) 시즌 통계 ───────────────
    # mps 시즌 집계 — long ball/cross 정확도, duel/aerial 승률, dribble 성공률
    def style_analysis(ss_id):
        cur.execute("""
            SELECT
                COUNT(DISTINCT m.event_id) AS games,
                COALESCE(SUM(m.total_long_balls), 0)    AS lb_t,
                COALESCE(SUM(m.accurate_long_balls), 0) AS lb_a,
                COALESCE(SUM(m.total_crosses), 0)       AS cr_t,
                COALESCE(SUM(m.accurate_crosses), 0)    AS cr_a,
                COALESCE(SUM(m.duel_won), 0)            AS du_w,
                COALESCE(SUM(m.duel_lost), 0)           AS du_l,
                COALESCE(SUM(m.aerial_won), 0)          AS ae_w,
                COALESCE(SUM(m.aerial_lost), 0)         AS ae_l,
                COALESCE(SUM(m.successful_dribbles), 0) AS dr_s,
                COALESCE(SUM(m.attempted_dribbles), 0)  AS dr_t
            FROM match_player_stats m
            JOIN events e ON m.event_id = e.id
            WHERE m.team_id = ? AND e.tournament_id = ?
              AND e.home_score IS NOT NULL
              AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) = ?
              AND e.id < 50000000
        """, (ss_id, tid_filter, now_year))
        r = cur.fetchone() or (0,)*11
        games, lb_t, lb_a, cr_t, cr_a, du_w, du_l, ae_w, ae_l, dr_s, dr_t = r
        return {
            "games":         games or 0,
            "long_ball_pct": round(lb_a/lb_t*100, 1) if lb_t else None,
            "long_ball_pg":  round(lb_t/games, 1)   if games else None,
            "cross_pct":     round(cr_a/cr_t*100, 1) if cr_t else None,
            "cross_pg":      round(cr_t/games, 1)    if games else None,
            "duel_pct":      round(du_w/(du_w+du_l)*100, 1) if (du_w+du_l) else None,
            "aerial_pct":    round(ae_w/(ae_w+ae_l)*100, 1) if (ae_w+ae_l) else None,
            "dribble_pct":   round(dr_s/dr_t*100, 1) if dr_t else None,
            "dribble_pg":    round(dr_t/games, 1)    if games else None,
        }

    # ── 팀 스타일 리그 순위 (타팀 대비 상위 능력 표시용) ──
    # 같은 지표 맞대결이 아니라, 각 팀이 리그에서 상위인 능력을 식별.
    def _style_league_ranks():
        cur.execute("""
            SELECT m.team_id,
                   SUM(m.accurate_long_balls)*1.0/NULLIF(SUM(m.total_long_balls),0)              AS lb,
                   SUM(m.accurate_crosses)*1.0/NULLIF(SUM(m.total_crosses),0)                    AS cr,
                   SUM(m.duel_won)*1.0/NULLIF(SUM(m.duel_won)+SUM(m.duel_lost),0)                AS du,
                   SUM(m.aerial_won)*1.0/NULLIF(SUM(m.aerial_won)+SUM(m.aerial_lost),0)          AS ae,
                   SUM(m.successful_dribbles)*1.0/NULLIF(SUM(m.attempted_dribbles),0)            AS dr,
                   COUNT(DISTINCT m.event_id)                                                    AS games
            FROM match_player_stats m JOIN events e ON m.event_id=e.id
            WHERE e.tournament_id=? AND e.home_score IS NOT NULL
              AND m.team_id IN (SELECT id FROM teams WHERE tournament_id=?)   -- 정규 리그 팀만 (분모 정확)
              AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))=? AND e.id < 50000000
            GROUP BY m.team_id
        """, (tid_filter, tid_filter, now_year))
        rows = [r for r in cur.fetchall() if (r[6] or 0) >= 3]   # 표본 3경기 이상만
        metrics = {"long_ball_pct": 1, "cross_pct": 2, "duel_pct": 3, "aerial_pct": 4, "dribble_pct": 5}
        ranks = {}   # team_id → {metric: {rank, total}}
        for mkey, idx in metrics.items():
            ordered = sorted([r for r in rows if r[idx] is not None], key=lambda r: r[idx], reverse=True)
            for pos, r in enumerate(ordered, 1):
                ranks.setdefault(r[0], {})[mkey] = {"rank": pos, "total": len(ordered)}
        return ranks

    _style_ranks = _style_league_ranks()
    home_style = style_analysis(hid)
    home_style["ranks"] = _style_ranks.get(hid, {})
    away_style = style_analysis(aid)
    away_style["ranks"] = _style_ranks.get(aid, {})

    # 휴식일 (현재 시각 기준 직전 경기로부터 일수)
    import time as _time
    _now_ts = int(_time.time())
    home_rest = _team_rest_days(cur, tid_filter, hid, _now_ts)
    away_rest = _team_rest_days(cur, tid_filter, aid, _now_ts)

    # ──────────────────────────────────────────────────────────────
    # 심판 정보 (K1 한정, K2는 원천 부재)
    # 양팀 마지막 경기에서 심판을 추정. 실제 매치업 심판은 사전에 발표돼야 알 수 있음.
    # ──────────────────────────────────────────────────────────────
    referee_info = None
    if tid_filter == 410:  # K1
        try:
            cur.execute("""
                SELECT r.id, r.name, r.career_games, r.career_yellow, r.career_red, r.career_yellow_red
                FROM referees r
                WHERE r.id IN (
                    SELECT e.referee_id FROM events e
                    WHERE e.tournament_id=? AND e.referee_id IS NOT NULL
                      AND ((e.home_team_id IN (?,?)) OR (e.away_team_id IN (?,?)))
                    ORDER BY e.date_ts DESC LIMIT 1
                )
            """, (tid_filter, hid, aid, hid, aid))
            rrow = cur.fetchone()
            if rrow:
                rid, rname, rgames, ry, rr, ryr = rrow
                referee_info = {
                    "id":              rid,
                    "name":            rname,
                    "career_games":    rgames or 0,
                    "yellow_per_game": round((ry or 0)/(rgames or 1), 2) if rgames else None,
                    "red_per_game":    round((rr or 0)/(rgames or 1), 3) if rgames else None,
                    "strictness":      ("엄격" if ((ry or 0)/(rgames or 1) > 3.5) else
                                        "관대" if ((ry or 0)/(rgames or 1) < 2.5) else "보통") if rgames else None,
                    "note":            "최근 양팀 경기 심판 — 실제 매치업 심판은 KFA 발표 후 확정",
                }
        except Exception:
            pass  # referees 테이블 없을 경우 무시

    conn.close()
    return jsonify({
        "home": {"id": home_id, "name": home_info["name"], **home_stats,
                 "form_points": home_form_pts, "goal_timing": home_timing,
                 "setpiece": home_sp, "cards": home_cards, "style": home_style,
                 "rest_days": home_rest,
                 "xg_for": round(home_xg["xg_for"], 2), "xg_against": round(home_xg["xg_against"], 2)},
        "away": {"id": away_id, "name": away_info["name"], **away_stats,
                 "form_points": away_form_pts, "goal_timing": away_timing,
                 "setpiece": away_sp, "cards": away_cards, "style": away_style,
                 "rest_days": away_rest,
                 "xg_for": round(away_xg["xg_for"], 2), "xg_against": round(away_xg["xg_against"], 2)},
        "h2h": {"games": h2h_g or 0, "home_w": h2h_w or 0, "draw": h2h_d or 0, "away_w": h2h_l},
        "prediction": {"home": pred_home, "draw": pred_draw, "away": pred_away},
        "poisson": {
            "lambda_home": round(lam_home, 2),
            "lambda_away": round(lam_away, 2),
            "league_avg":  round(league_avg, 2),
        },
        "score_matrix": score_matrix_pct,
        "top_scores":   top_scores,
        "confidence": {
            "level": conf_level,
            "h2h_games": h2h_games_cnt,
            "season_games": season_games,
        },
        "referee": referee_info,
    })


KLEAGUE_CODE_MAP = {
    "K01": "ulsan",  "K02": "suwon",    "K03": "pohang",  "K04": "jeju",
    "K05": "jeonbuk","K06": "busan",    "K07": "jeonnam", "K08": "seongnam",
    "K09": "fcseoul","K10": "daejeon",  "K17": "daegu",   "K18": "incheon",
    "K20": "gyeongnam","K21": "gangwon","K22": "gwangju", "K26": "bucheon",
    "K27": "anyang", "K29": "suwon_fc", "K31": "seouland","K32": "ansan",
    "K34": "asan",   "K35": "gimcheon", "K36": "gimpo",   "K37": "cheongju",
    "K38": "cheonan","K39": "hwaseong", "K40": "paju",    "K41": "gimhae",
    "K42": "yongin",
}
TEAMS_BY_ID = {t["id"]: t for t in TEAMS}


# ── 세트피스 효율 API (shotmap 기반 — 코너킥/프리킥/PK 분리) ──────────
def _setpiece_team_season(cur, ss_id, tournament_id, year):
    """팀의 시즌 세트피스 효율 (situation 분리). 매치 진행 여부 무관 누적.
    xG는 shotmap에 백필된 리그(K2)만 표시. 미백필 리그(K1 2026)는 None.
    """
    cur.execute("""
        SELECT s.situation,
               COUNT(*) shots,
               SUM(CASE WHEN s.outcome='goal' THEN 1 ELSE 0 END) goals,
               SUM(CASE WHEN s.xg IS NOT NULL THEN s.xg ELSE 0 END) xg_sum,
               SUM(CASE WHEN s.xg IS NOT NULL THEN 1 ELSE 0 END) xg_known
        FROM match_shotmap s
        JOIN events e ON s.event_id = e.id
        WHERE e.tournament_id = ?
          AND ((s.is_home=1 AND e.home_team_id=?) OR (s.is_home=0 AND e.away_team_id=?))
          AND s.situation IN ('corner','free-kick','penalty')
          AND strftime('%Y', datetime(e.date_ts, 'unixepoch', 'localtime')) = ?
        GROUP BY s.situation
    """, (tournament_id, ss_id, ss_id, year))
    out = {}
    for sit, shots, goals, xg_sum, xg_known in cur.fetchall():
        shots = shots or 0
        goals = goals or 0
        xg_sum = float(xg_sum or 0.0)
        has_xg = (xg_known or 0) > 0
        out[sit] = {
            "shots":          shots,
            "goals":          goals,
            "xg":             round(xg_sum, 2) if has_xg else None,
            "conversion_pct": round(goals / shots * 100, 1) if shots else None,
            "xg_per_shot":    round(xg_sum / shots, 3) if (has_xg and shots) else None,
            "xg_diff":        round(goals - xg_sum, 2) if has_xg else None,
        }
    for k in ("corner", "free-kick", "penalty"):
        if k not in out:
            out[k] = {"shots": 0, "goals": 0, "xg": None,
                      "conversion_pct": None, "xg_per_shot": None, "xg_diff": None}
    return out


def _setpiece_league_avg(cur, tournament_id, year):
    """리그 per-team 평균 세트피스 통계 (시즌 누적)."""
    cur.execute("""
        SELECT t.situation,
               AVG(t.shots) avg_shots,
               AVG(t.goals) avg_goals,
               AVG(t.xg)    avg_xg
        FROM (
            SELECT s.situation,
                   CASE WHEN s.is_home=1 THEN e.home_team_id ELSE e.away_team_id END team_id,
                   COUNT(*) shots,
                   SUM(CASE WHEN s.outcome='goal' THEN 1 ELSE 0 END) goals,
                   SUM(s.xg) xg
            FROM match_shotmap s
            JOIN events e ON s.event_id = e.id
            WHERE e.tournament_id = ?
              AND s.situation IN ('corner','free-kick','penalty')
              AND strftime('%Y', datetime(e.date_ts, 'unixepoch', 'localtime')) = ?
            GROUP BY s.situation, team_id
        ) t
        GROUP BY t.situation
    """, (tournament_id, year))
    out = {}
    for sit, ashots, agoals, axg in cur.fetchall():
        ashots = float(ashots or 0); agoals = float(agoals or 0); axg = float(axg or 0)
        out[sit] = {
            "avg_shots":          round(ashots, 1),
            "avg_goals":          round(agoals, 2),
            "avg_xg":             round(axg, 2),
            "avg_conversion_pct": round(agoals / ashots * 100, 1) if ashots else None,
        }
    for k in ("corner", "free-kick", "penalty"):
        if k not in out:
            out[k] = {"avg_shots": 0, "avg_goals": 0, "avg_xg": 0, "avg_conversion_pct": None}
    return out


def _setpiece_total(by_type):
    shots = sum(v["shots"] for v in by_type.values())
    goals = sum(v["goals"] for v in by_type.values())
    xg_vals = [v["xg"] for v in by_type.values() if v["xg"] is not None]
    has_xg = bool(xg_vals)
    xg_sum = round(sum(xg_vals), 2) if has_xg else None
    return {
        "shots":          shots,
        "goals":          goals,
        "xg":             xg_sum,
        "conversion_pct": round(goals / shots * 100, 1) if shots else None,
        "xg_diff":        round(goals - xg_sum, 2) if has_xg else None,
    }


def _setpiece_total_avg(by_type):
    ashots = sum(v["avg_shots"] for v in by_type.values())
    agoals = sum(v["avg_goals"] for v in by_type.values())
    axg    = round(sum(v["avg_xg"] for v in by_type.values()), 2)
    return {
        "avg_shots":          round(ashots, 1),
        "avg_goals":          round(agoals, 2),
        "avg_xg":             axg,
        "avg_conversion_pct": round(agoals / ashots * 100, 1) if ashots else None,
    }


def _setpiece_players(cur, ss_id, tournament_id, year, limit=5):
    """팀의 시즌 세트피스 슛 기여 선수 TOP N (상황별 집계 후 피벗)."""
    cur.execute("""
        SELECT ms.player_id,
               COALESCE(p.name_ko, p.name, ms2.player_name) AS name,
               ms.situation,
               COUNT(*)                                      AS shots,
               SUM(CASE WHEN ms.outcome='goal' THEN 1 ELSE 0 END) AS goals,
               ROUND(SUM(COALESCE(ms.xg, 0)), 2)            AS xg_sum
        FROM match_shotmap ms
        JOIN events e ON e.id = ms.event_id
        LEFT JOIN players p ON p.id = ms.player_id
        LEFT JOIN (
            SELECT DISTINCT player_id, player_name FROM match_player_stats
        ) ms2 ON ms2.player_id = ms.player_id
        WHERE e.tournament_id = ?
          AND ((ms.is_home=1 AND e.home_team_id=?) OR (ms.is_home=0 AND e.away_team_id=?))
          AND ms.situation IN ('corner','free-kick','penalty')
          AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) = ?
          AND ms.player_id IS NOT NULL
        GROUP BY ms.player_id, ms.situation
        ORDER BY shots DESC
    """, (tournament_id, ss_id, ss_id, year))

    # player_id → {name, situations: {sit: {shots,goals,xg}}, totals}
    players = {}
    for pid, name, sit, shots, goals, xg_sum in cur.fetchall():
        if pid not in players:
            players[pid] = {"player_id": pid, "name": name or "?",
                            "by_sit": {}, "total_shots": 0, "total_goals": 0, "total_xg": 0.0}
        p = players[pid]
        p["by_sit"][sit] = {"shots": shots, "goals": goals, "xg": round(float(xg_sum), 2)}
        p["total_shots"]  += shots
        p["total_goals"]  += goals
        p["total_xg"]     = round(p["total_xg"] + float(xg_sum), 2)

    ranked = sorted(players.values(), key=lambda x: (-x["total_goals"], -x["total_shots"]))
    return ranked[:limit]


@app.route("/api/setpiece-efficiency")
@cached_response(ttl=3600)
def setpiece_efficiency():
    """매치 양 팀의 시즌 세트피스 효율(코너킥/프리킥/PK 분리) + 리그 per-team 평균.

    shotmap 기반: situation IN (corner, free-kick, penalty). 매치 진행 여부 무관
    누적이라 예정 매치에도 작동. 리그는 home 팀 기준 (혼합 리그면 home 리그).
    """
    home_slug = request.args.get("home_slug", "").strip()
    away_slug = request.args.get("away_slug", "").strip()
    year      = (request.args.get("year") or _current_season()).strip()
    if not home_slug or not away_slug:
        return jsonify({"error": "home_slug and away_slug required"}), 400

    home_info = next((t for t in TEAMS if t["id"] == home_slug), None)
    away_info = next((t for t in TEAMS if t["id"] == away_slug), None)
    if not home_info or not away_info:
        return jsonify({"ready": False, "reason": "unknown_team"})

    league = home_info.get("league", "K2")
    tid    = 410 if league == "K1" else 777
    # K1 shotmap xG는 자체 모델 추정(build_k1_xg/backfill_k1_shotmap_xg), K2는 SofaScore 실측.
    xg_estimated = (league == "K1")

    conn = sqlite3.connect(DB_PATH)
    cur  = conn.cursor()
    try:
        home_ss = home_info["sofascore_id"]
        away_ss = away_info["sofascore_id"]
        home_sp      = _setpiece_team_season(cur, home_ss, tid, year)
        away_sp      = _setpiece_team_season(cur, away_ss, tid, year)
        league_avg   = _setpiece_league_avg(cur, tid, year)
        home_players = _setpiece_players(cur, home_ss, tid, year)
        away_players = _setpiece_players(cur, away_ss, tid, year)
    finally:
        conn.close()

    # 양 팀 모두 데이터 없으면 not-ready (시즌 초반 또는 K3 등)
    home_total_shots = sum(v["shots"] for v in home_sp.values())
    away_total_shots = sum(v["shots"] for v in away_sp.values())
    if home_total_shots == 0 and away_total_shots == 0:
        return jsonify({"ready": False, "reason": "no_setpiece_data", "year": year, "league": league})

    return jsonify({
        "ready":   True,
        "year":    year,
        "league":  league,
        "xg_estimated": xg_estimated,
        "home": {
            "slug":    home_slug,
            "name":    home_info["name"],
            "short":   home_info["short"],
            "primary": home_info.get("primary"),
            "by_type": home_sp,
            "total":   _setpiece_total(home_sp),
            "players": home_players,
        },
        "away": {
            "slug":    away_slug,
            "name":    away_info["name"],
            "short":   away_info["short"],
            "primary": away_info.get("primary"),
            "by_type": away_sp,
            "total":   _setpiece_total(away_sp),
            "players": away_players,
        },
        "league_avg": {
            "by_type": league_avg,
            "total":   _setpiece_total_avg(league_avg),
        },
    })


# ═══════════════════════════════════════════════════════════════
# /api/pre-match-brief — 감독용 프리매치 상대 스카우팅 한 장 요약
#   기존 엔드포인트(match-prediction·team-insights·league-rankings·team-shape)를
#   내부 호출로 재사용 → 새 스탯 계산 공식 없음. 규칙 기반 문장 + 근거 수치.
# ═══════════════════════════════════════════════════════════════

_BRIEF_BUCKETS = ["0~15분", "15~30분", "30~45분", "45~60분", "60~75분", "75분~"]
# 지표별 (강점일 때 해석, 약점일 때 해석)
_BRIEF_METRIC_HINT = {
    "xg_conversion":          ("찬스를 골로 연결하는 결정력", "찬스 대비 마무리가 무딤"),
    "xg_per_game":            ("양질의 득점 기회를 꾸준히 창출", "득점 기회 창출이 적음"),
    "shot_accuracy":          ("슈팅 정확도가 높음", "슈팅 정확도가 낮음"),
    "big_miss_per_game":      ("빅찬스를 잘 놓치지 않음", "빅찬스를 자주 놓침"),
    "duel_won_pct":           ("경합 싸움에서 우위", "경합에서 밀림 → 피지컬 대결 유도 가능"),
    "tackles_per_game":       ("압박·태클 개입이 적극적", "수비 개입이 소극적"),
    "gf_per_game":            ("경기당 득점력 상위", "경기당 득점력 하위"),
    "ga_per_game":            ("실점이 적은 견고한 수비", "실점이 많은 불안한 수비"),
    "form_ppg_last5":         ("최근 5경기 상승세", "최근 5경기 하락세"),
    "first_goal_win_pct":     ("선제골을 넣으면 지켜내는 힘", "선제골을 넣고도 승리를 못 지킴"),
    "first_conceded_win_pct": ("실점해도 뒤집는 저력", "먼저 실점하면 쉽게 무너짐"),
}


def _brief_call(view, path):
    """같은 앱의 캐시된 뷰를 내부 호출해 JSON dict로 받는다 (실패 시 None)."""
    try:
        with app.test_request_context(path):
            r = view()
        if isinstance(r, tuple):
            if len(r) > 1 and not (200 <= r[1] < 300):
                return None
            r = r[0]
        if hasattr(r, "status_code") and r.status_code != 200:
            return None
        return r.get_json(silent=True)
    except Exception:
        return None


def _brief_fmt(val, fmt):
    if val is None:
        return "-"
    if fmt == "pct1":
        return f"{val:.1f}%"
    if fmt == "num1":
        return f"{val:.1f}"
    if fmt == "ratio2":
        return f"{val:.2f}배"
    return f"{val:.2f}"


def _brief_formations(ss_id, tid, year):
    """시즌 주 포메이션 + 최근 5경기 포메이션 (선발 라인업 기준).
    주의: match_lineups.team_id 는 이적 선수가 현 소속팀으로 찍혀 오염돼 있다 → 팀 필터는 is_home + 경기의 홈/원정으로 건다."""
    out = {"main": None, "recent": []}
    conn = sqlite3.connect(DB_PATH)
    try:
        ys, ye = _year_range(year)
        rows = conn.execute("""
            SELECT ml.event_id, ml.formation, MAX(e.date_ts)
            FROM match_lineups ml JOIN events e ON e.id = ml.event_id
            WHERE ((e.home_team_id = ? AND ml.is_home = 1) OR (e.away_team_id = ? AND ml.is_home = 0))
              AND e.tournament_id = ?
              AND e.date_ts >= ? AND e.date_ts < ?
              AND e.home_score IS NOT NULL AND ml.formation IS NOT NULL AND ml.formation != ''
            GROUP BY ml.event_id, ml.formation
            ORDER BY MAX(e.date_ts) DESC
        """, (ss_id, ss_id, tid, ys, ye)).fetchall()
    except (sqlite3.OperationalError, ValueError, TypeError):
        rows = []
    finally:
        conn.close()
    if rows:
        cnt = {}
        for _eid, f, _ts in rows:
            cnt[f] = cnt.get(f, 0) + 1
        top = max(cnt.items(), key=lambda kv: kv[1])
        out["main"] = {"formation": top[0], "games": top[1], "of": len(rows)}
        out["recent"] = [f for _e, f, _t in rows[:5]]
    return out


def _brief_league_baseline(tid, year):
    """리그 기준선(10분 캐시): 시간대별 득점 비중(팀 인사이트와 같은 15분 버킷 규칙) · 선제 득점/실점 시 승률.
    스카우팅 결론은 '고정 기준'이 아니라 '리그 평균 대비 유의하게 튀는가'로 판단한다(2026-11-11 발동 빈도 점검:
    시간대 28%·먼저 실점 25% 고정 기준은 리그 평균 자체가 높아 66~72% 브리프에 뜨는 무의미한 결론이었음)."""
    ck = f"brief_base:{tid}:{year}"
    hit = _pcache_get(ck)
    if hit is not None:
        return hit
    ys, ye = _year_range(year)
    buckets = [0] * 6
    fs, fc = [0, 0], [0, 0]   # [승, 경기] — 선제 득점 팀 / 선제 실점 팀
    conn = sqlite3.connect(DB_PATH)
    try:
        for m, in conn.execute("""SELECT ge.minute + IFNULL(ge.added_time, 0) FROM goal_events ge JOIN events e ON e.id = ge.event_id
                                  WHERE e.tournament_id = ? AND e.home_score IS NOT NULL AND e.date_ts >= ? AND e.date_ts < ?""",
                               (tid, ys, ye)):
            b = int((max(m or 1, 1) - 1) // 15)
            buckets[0 if b < 0 else 5 if b > 5 else b] += 1
        seen = set()
        for eid, gtid, h_id, a_id, hs, as_ in conn.execute(
                """SELECT ge.event_id, ge.team_id, e.home_team_id, e.away_team_id, e.home_score, e.away_score
                   FROM goal_events ge JOIN events e ON e.id = ge.event_id
                   WHERE e.tournament_id = ? AND e.home_score IS NOT NULL AND e.date_ts >= ? AND e.date_ts < ?
                   ORDER BY ge.event_id, ge.minute, IFNULL(ge.added_time, 0), ge.id""", (tid, ys, ye)):
            if eid in seen:
                continue
            seen.add(eid)
            scorer_home = gtid == h_id
            sg, cg = (hs, as_) if scorer_home else (as_, hs)
            fs[1] += 1; fc[1] += 1
            fs[0] += sg > cg      # 선제 득점 팀이 이김
            fc[0] += cg > sg      # 선제 실점 팀이 이김(역전승)
    finally:
        conn.close()
    tot = sum(buckets)
    base = {"share": [b / tot for b in buckets] if tot else None,
            "scored_first_win": fs[0] / fs[1] if fs[1] else None,
            "conceded_first_win": fc[0] / fc[1] if fc[1] else None}
    _pcache_set(ck, base)
    return base


def _binom_z(k, n, p):
    """한쪽 이항 근사 z (관측 k / 시행 n vs 기대 비율 p)."""
    if not n or p is None or p <= 0 or p >= 1:
        return 0.0
    return (k - n * p) / math.sqrt(n * p * (1 - p))


_BRIEF_Z = 1.64   # 한쪽 95% — 이 이상일 때만 '리그 평균보다 튄다'고 말한다


def _brief_peak_bucket(arr):
    """분포에서 가장 큰 구간 → (idx, 비중%, 총합). 총합 0이면 None."""
    tot = sum(arr or [])
    if not tot:
        return None
    i = max(range(len(arr)), key=lambda k: arr[k])
    return i, round(arr[i] / tot * 100), tot


@app.route("/api/pre-match-brief")
@cached_response(ttl=1800)
def get_pre_match_brief():
    """team=우리 팀, opp=상대 팀, home=1(우리 홈, 기본)|0(우리 원정)."""
    team_id = request.args.get("team")
    opp_id = request.args.get("opp")
    our_home = request.args.get("home", "1") != "0"
    us_info = next((t for t in TEAMS if t["id"] == team_id), None)
    op_info = next((t for t in TEAMS if t["id"] == opp_id), None)
    if not us_info or not op_info or team_id == opp_id:
        return jsonify({"error": "team and opp required (different valid team ids)"}), 400
    if us_info.get("league") != op_info.get("league"):
        return jsonify({"error": "teams must be in the same league"}), 400
    if not os.path.exists(DB_PATH):
        return jsonify({"error": "db not ready"}), 503

    league = op_info.get("league", "K2")
    tid = 410 if league == "K1" else 777
    ss_op = op_info["sofascore_id"]

    # 시즌 연도 = 해당 리그 최신 종료 경기 연도
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT MAX(strftime('%Y', datetime(date_ts,'unixepoch','localtime'))) "
            "FROM events WHERE tournament_id = ? AND home_score IS NOT NULL", (tid,)).fetchone()
    finally:
        conn.close()
    year = (row[0] if row and row[0] else str(datetime.now().year))

    h_id, a_id = (team_id, opp_id) if our_home else (opp_id, team_id)
    pred = _brief_call(get_match_prediction, f"/api/match-prediction?homeTeam={h_id}&awayTeam={a_id}")
    if not pred or "home" not in pred:
        return jsonify({"error": "prediction unavailable"}), 503
    us, op = (pred["home"], pred["away"]) if our_home else (pred["away"], pred["home"])

    ins = _brief_call(get_team_insights, f"/api/team-insights?teamId={opp_id}&year={year}") or {}
    rk = _brief_call(get_league_rankings, f"/api/league-rankings?league={league}&year={year}") or {}
    shape = _brief_call(get_team_shape, f"/api/team-shape?teamId={opp_id}&year={year}") or {}
    forms = _brief_formations(ss_op, tid, year)
    hub_all = _brief_call(insights_pass_hub, f"/api/insights/pass-hub?league={league.lower()}&year={year}") or {}

    # ── ① 폼·순위 ──
    def side(t):
        st = t.get("standing") or {}
        return {"id": t.get("id"), "name": t.get("name"), "rank": st.get("rank"), "played": st.get("played"),
                "pts": st.get("pts"), "w": st.get("w"), "d": st.get("d"), "l": st.get("l"),
                "gd": st.get("gd"), "form": t.get("form") or []}
    standing_total = len((rk.get("teams") or [])) or None

    # ── ② 전술 정체성 ──
    identity = {"formation": forms["main"], "recent_formations": forms["recent"], "traits": []}
    sm, sl = shape.get("metrics") or {}, shape.get("league") or {}
    for key, hi, lo, unit in (("defLine", "높은 수비라인(전진 압박형)", "낮은 수비라인(내려앉는 블록)", "수비라인"),
                              ("width", "넓게 벌려 공간 활용", "좁은 간격의 밀집형", "폭"),
                              ("length", "라인 간격이 길게 늘어짐", "라인 간격이 촘촘함", "종적 길이")):
        if isinstance(sm.get(key), (int, float)) and isinstance(sl.get(key), (int, float)):
            diff = sm[key] - sl[key]
            if diff >= 3:
                identity["traits"].append({"text": hi, "detail": f"{unit} {sm[key]:.1f} (리그 평균 {sl[key]:.1f})"})
            elif diff <= -3:
                identity["traits"].append({"text": lo, "detail": f"{unit} {sm[key]:.1f} (리그 평균 {sl[key]:.1f})"})
    st = op.get("style") or {}
    sr = st.get("ranks") or {}
    for key, nm, hi_txt, lo_txt in (("long_ball_pct", "롱볼 정확도", "롱볼 정확도 상위 — 롱볼 빌드업 위협", "롱볼 정확도 하위 — 롱볼 시 소유권 잃기 쉬움"),
                                    ("cross_pct", "크로스 정확도", "크로스 정확도 상위 — 측면 공략 위협", None)):
        r = sr.get(key) or {}
        if r.get("rank") and r.get("total"):
            if r["rank"] <= max(2, r["total"] // 4):
                identity["traits"].append({"text": hi_txt, "detail": f"{nm} 리그 {r['rank']}/{r['total']}위"})
            elif lo_txt and r["rank"] > r["total"] - max(2, r["total"] // 4):
                identity["traits"].append({"text": lo_txt, "detail": f"{nm} 리그 {r['rank']}/{r['total']}위"})
    identity["traits"] = identity["traits"][:4]

    # ── ②-b 빌드업 허브 (공식 패스 행렬 — /api/insights/pass-hub 재사용) ──
    hub_row = next((t for t in (hub_all.get("teams") or []) if t.get("id") == ss_op), None)
    build_hub = None
    if hub_row and hub_row.get("eligible") and hub_row.get("main_hub"):
        mh = hub_row["main_hub"]
        recent = hub_row.get("recent_hubs") or []
        build_hub = {"name": mh.get("name"), "pos": mh.get("pos"), "pct": mh.get("pct"), "times": mh.get("times"),
                     "matches": hub_row.get("matches"), "hubs": hub_row.get("hubs"),
                     "share": hub_row.get("hub_share"), "league_share": hub_all.get("league_hub_share"),
                     "recent_main": sum(1 for r in recent if r.get("is_main")), "recent_n": len(recent)}
    identity["build_hub"] = build_hub

    # ── ③ 강점3·약점3 (리그 내 순위 기반) ──
    strengths, weaknesses = [], []
    my_row = next((t for t in (rk.get("teams") or []) if t.get("id") == opp_id), None)
    metric_defs = {m["key"]: m for m in (rk.get("metrics") or [])}
    sample_ok = bool(my_row and my_row.get("eligible"))
    if my_row and sample_ok:
        items = []
        for k, rank in (my_row.get("ranks") or {}).items():
            tot = (rk.get("totals") or {}).get(k)
            m = metric_defs.get(k)
            # 선제골 관련 두 지표는 리그 내 상대순위가 절대 수치와 어긋나 보일 수 있어(예: 18%인데 1위)
            # 강점·약점 순위에서 제외하고 ④ 선제골 영향에서 절대 수치로 보여준다.
            if k in ("first_goal_win_pct", "first_conceded_win_pct"):
                continue
            if not rank or not tot or tot < 4 or not m or k not in _BRIEF_METRIC_HINT:
                continue
            items.append({"key": k, "label": m.get("label"), "rank": rank, "total": tot,
                          "value": _brief_fmt((my_row.get("values") or {}).get(k), m.get("format")),
                          "pct": (rank - 1) / (tot - 1)})
        third = lambda it: max(1, round(it["total"] / 3))  # noqa: E731
        for it in sorted(items, key=lambda x: x["pct"]):
            if len(strengths) < 3 and it["rank"] <= third(it):
                strengths.append({**it, "hint": _BRIEF_METRIC_HINT[it["key"]][0]})
        for it in sorted(items, key=lambda x: -x["pct"]):
            if len(weaknesses) < 3 and it["rank"] > it["total"] - third(it):
                weaknesses.append({**it, "hint": _BRIEF_METRIC_HINT[it["key"]][1]})

    # ── ④ 득실 시간대·선제골 영향 (상대, 올 시즌) ──
    gt = ins.get("goal_timing") or {}
    fg = ins.get("first_goal") or {}
    timing = {"buckets": _BRIEF_BUCKETS, "for": gt.get("for") or [0] * 6,
              "against": gt.get("against") or [0] * 6, "total": gt.get("total") or 0}
    def fg_pack(d):
        n = sum((d or {}).values())
        return {"w": (d or {}).get("w", 0), "d": (d or {}).get("d", 0), "l": (d or {}).get("l", 0),
                "games": n, "win_pct": round((d or {}).get("w", 0) / n * 100) if n else None}
    first_goal = {"scored": fg_pack(fg.get("scored")), "conceded": fg_pack(fg.get("conceded"))}

    # ── ⑤ 핵심 위협 선수 (G+A 상위 3) ──
    scorers = sorted(ins.get("scorers") or [], key=lambda s: -((s.get("g") or 0) + (s.get("a") or 0)))
    id_by_name = {s.get("name"): s.get("id") for s in (op.get("top_scorers") or [])}
    threats = [{"name": s.get("name"), "goals": s.get("g") or 0, "assists": s.get("a") or 0,
                "id": id_by_name.get(s.get("name"))}
               for s in scorers[:3] if (s.get("g") or 0) + (s.get("a") or 0) > 0]
    team_goals = (op.get("standing") or {}).get("gf") or 0

    # ── ⑥ 상성 (H2H·예측 — 우리 팀 시점으로 방향 정규화) ──
    h2h_raw = pred.get("h2h") or {}
    pr = pred.get("prediction") or {}
    h2h = {"games": h2h_raw.get("games", 0), "win": h2h_raw.get("home_w" if our_home else "away_w", 0),
           "draw": h2h_raw.get("draw", 0), "loss": h2h_raw.get("away_w" if our_home else "home_w", 0)}
    matchup = {"h2h": h2h, "venue": "home" if our_home else "away",
               "win_pct": pr.get("home" if our_home else "away"), "draw_pct": pr.get("draw"),
               "loss_pct": pr.get("away" if our_home else "home"),
               "lambda_us": (pred.get("poisson") or {}).get("lambda_home" if our_home else "lambda_away"),
               "lambda_opp": (pred.get("poisson") or {}).get("lambda_away" if our_home else "lambda_home"),
               "rest_days_us": us.get("rest_days"), "rest_days_opp": op.get("rest_days")}

    # ── ⑦ 규칙 기반 결론 (근거 수치 동반, 최대 3개) ──
    cands = []   # (우선순위, 제목, 근거)
    base = _brief_league_baseline(410 if league == "K1" else 777, year)

    def timing_peak(arr):
        """리그 시간대 비중 대비 가장 유의하게 몰린 구간 → (idx, z, 팀 %, 리그 %) 또는 None."""
        n = sum(arr or [])
        if not base["share"] or n < 10:
            return None
        best = max(range(6), key=lambda b: _binom_z(arr[b], n, base["share"][b]))
        z = _binom_z(arr[best], n, base["share"][best])
        if z < _BRIEF_Z or arr[best] < 5:
            return None
        return best, z, round(arr[best] / n * 100), round(base["share"][best] * 100)
    pk = timing_peak(timing["against"])
    if pk:
        cands.append((80 + min(10, int(pk[1] * 3)), f"상대는 {_BRIEF_BUCKETS[pk[0]]}에 리그 평균보다 실점이 몰림 — 이 시간대 공격 강도를 높여라",
                      f"실점 {sum(timing['against'])}골 중 {timing['against'][pk[0]]}골({pk[2]}%) · 리그 평균 {pk[3]}%"))
    pk = timing_peak(timing["for"])
    if pk:
        cands.append((70 + min(10, int(pk[1] * 3)), f"상대는 {_BRIEF_BUCKETS[pk[0]]}에 리그 평균보다 득점이 몰림 — 이 시간대 집중력 유지",
                      f"득점 {sum(timing['for'])}골 중 {timing['for'][pk[0]]}골({pk[2]}%) · 리그 평균 {pk[3]}%"))
    s_, c_ = first_goal["scored"], first_goal["conceded"]
    p_s, p_c = base["scored_first_win"], base["conceded_first_win"]
    if s_["games"] >= 6 and p_s and _binom_z(s_["w"], s_["games"], p_s) >= _BRIEF_Z:
        cands.append((90, "상대에게 선제골을 내주면 사실상 패배 — 초반 실점 방지가 최우선",
                      f"상대가 먼저 득점한 {s_['games']}경기 중 {s_['w']}승({s_['win_pct']}%) · 리그 평균 {round(p_s * 100)}%"))
    # '먼저 실점하면 무너짐'은 리그 평균(약 15%)이 원래 낮아 변별력이 없어 뺐다 — 대신 역전에 강한 팀만 경고
    if c_["games"] >= 6 and p_c and _binom_z(c_["w"], c_["games"], p_c) >= _BRIEF_Z:
        cands.append((84, "상대는 먼저 실점해도 뒤집는 팀 — 선제골 뒤에도 라인을 내리지 마라",
                      f"상대가 먼저 실점한 {c_['games']}경기 중 {c_['w']}승({c_['win_pct']}%) · 리그 평균 {round(p_c * 100)}%"))
    for w in weaknesses[:2]:
        if w["key"] in ("duel_won_pct", "ga_per_game", "first_conceded_win_pct", "tackles_per_game"):
            cands.append((75 - w["rank"] * 0, f"상대 약점 — {w['hint']}",
                          f"{w['label']} {w['value']} (리그 {w['rank']}/{w['total']}위)"))
    if threats and team_goals >= 10:
        t0 = threats[0]
        share = round(t0["goals"] / team_goals * 100)
        if share >= 25:
            cands.append((72, f"{t0['name']} 봉쇄가 관건 — 팀 득점의 {share}%를 책임",
                          f"{t0['goals']}골 {t0['assists']}도움 / 팀 {team_goals}골"))
    spp = (op.get("setpiece") or {}).get("setpiece_pct")
    if isinstance(spp, (int, float)) and spp >= 25:
        cands.append((68, "상대는 세트피스 득점 비중이 높음 — 코너·프리킥 수비 조직 점검",
                      f"득점의 {spp:.0f}%가 세트피스"))
    # 빌드업이 한 선수에게 고정된 팀 — 시즌 45%↑ 허브 + 최근 5경기 중 3경기↑ 허브(지금도 거점) + 팀 지분 리그 평균 이상
    bh = build_hub
    if (bh and (bh["pct"] or 0) >= 45 and bh["recent_n"] >= 3 and bh["recent_main"] >= 3
            and isinstance(bh["share"], (int, float)) and isinstance(bh["league_share"], (int, float))
            and bh["share"] >= bh["league_share"]):
        cands.append((66, f"빌드업이 {bh['name']}({bh['pos'] or '-'})에게 집중 — 이 선수를 압박해 전개를 끊어라",
                      f"{bh['matches']}경기 중 {bh['times']}경기({bh['pct']}%) 팀 패스 관여 1위, 최근 {bh['recent_n']}경기 중 {bh['recent_main']}경기 · "
                      f"허브 지분 {bh['share']:.1f}% (리그 평균 {bh['league_share']:.1f}%)"))
    # ── ⑦-b 우리 팀 × 상대 맞춤 매치업 (두 팀을 겹쳐 봐야 보이는 포인트) ──
    us_row = next((t for t in (rk.get("teams") or []) if t.get("id") == team_id), None)
    us_ok = bool(us_row and us_row.get("eligible") and sample_ok)
    third_of = lambda tot: max(1, round(tot / 3))   # noqa: E731
    def rk_of(row, key):
        tot = (rk.get("totals") or {}).get(key)
        r = (row.get("ranks") or {}).get(key) if row else None
        return (r, tot) if r and tot and tot >= 4 else (None, None)
    def val_of(row, key):
        m = metric_defs.get(key) or {}
        return _brief_fmt(((row or {}).get("values") or {}).get(key), m.get("format"))
    us_nm, op_nm = us_info.get("short", us_info["name"]), op_info.get("short", op_info["name"])
    if us_ok:
        # 공격 우위: 우리 득점력 상위 × 상대 실점 많음
        (ra, ta), (rb, tb) = rk_of(us_row, "gf_per_game"), rk_of(my_row, "ga_per_game")
        if ra and rb and ra <= third_of(ta) and rb > tb - third_of(tb):
            cands.append((88, f"공격 우위 매치업 — {us_nm}의 득점력이 {op_nm}의 허술한 수비를 겨냥한다",
                          f"우리 경기당 득점 {val_of(us_row, 'gf_per_game')}(리그 {ra}/{ta}위) vs 상대 경기당 실점 {val_of(my_row, 'ga_per_game')}(리그 {rb}/{tb}위)", "matchup"))
        # 수비 경계: 상대 득점력 상위 × 우리 실점 많음
        (ra, ta), (rb, tb) = rk_of(my_row, "gf_per_game"), rk_of(us_row, "ga_per_game")
        if ra and rb and ra <= third_of(ta) and rb > tb - third_of(tb):
            cands.append((87, f"수비 경계 매치업 — {op_nm}의 득점력이 {us_nm}의 실점 약점과 맞물린다",
                          f"상대 경기당 득점 {val_of(my_row, 'gf_per_game')}(리그 {ra}/{ta}위) vs 우리 경기당 실점 {val_of(us_row, 'ga_per_game')}(리그 {rb}/{tb}위)", "matchup"))
        # 경합: 우위/열세
        (ra, ta), (rb, tb) = rk_of(us_row, "duel_won_pct"), rk_of(my_row, "duel_won_pct")
        if ra and rb:
            if ra <= third_of(ta) and rb > tb - third_of(tb):
                cands.append((78, f"경합 싸움에서 앞선다 — 몸싸움·세컨볼 대결로 끌고 가라",
                              f"경합 승률 우리 {val_of(us_row, 'duel_won_pct')}(리그 {ra}/{ta}위) vs 상대 {val_of(my_row, 'duel_won_pct')}(리그 {rb}/{tb}위)", "matchup"))
            elif rb <= third_of(tb) and ra > ta - third_of(ta):
                cands.append((78, f"경합에서 밀릴 수 있다 — 세컨볼·거리 유지로 대비",
                              f"경합 승률 우리 {val_of(us_row, 'duel_won_pct')}(리그 {ra}/{ta}위) vs 상대 {val_of(my_row, 'duel_won_pct')}(리그 {rb}/{tb}위)", "matchup"))
        # 최근 5경기 폼 격차
        fu = (us_row.get("values") or {}).get("form_ppg_last5")
        fo = (my_row.get("values") or {}).get("form_ppg_last5")
        if isinstance(fu, (int, float)) and isinstance(fo, (int, float)) and abs(fu - fo) >= 0.8:
            better = us_nm if fu > fo else op_nm
            cands.append((74, f"최근 흐름은 {better} 쪽 — 경기당 승점 격차 {abs(fu - fo):.1f}점",
                          f"최근 5경기 경기당 승점 {us_nm} {fu:.2f} vs {op_nm} {fo:.2f}", "form"))
    # 휴식일 격차
    ru, ro = matchup.get("rest_days_us"), matchup.get("rest_days_opp")
    if isinstance(ru, (int, float)) and isinstance(ro, (int, float)) and abs(ru - ro) >= 2:
        tired = op_nm if ro < ru else us_nm
        cands.append((70, f"체력 변수 — {_j(tired, 1)} 더 짧게 쉬고 나온다",
                      f"직전 경기 후 휴식 {us_nm} {ru}일 vs {op_nm} {ro}일", "rest"))
    # 상대 전적 서사
    if h2h["games"] >= 4:
        wr, lr = h2h["win"] / h2h["games"], h2h["loss"] / h2h["games"]
        if wr >= 0.6:
            cands.append((72, f"{op_nm} 상대로 강했다 — 자신감을 가져가도 좋은 상성",
                          f"맞대결 {h2h['games']}경기 {h2h['win']}승 {h2h['draw']}무 {h2h['loss']}패", "h2h"))
        elif lr >= 0.6:
            cands.append((76, f"{_j(op_nm, 0)} 껄끄러운 상대 — 맞대결 열세를 의식하라",
                          f"맞대결 {h2h['games']}경기 {h2h['win']}승 {h2h['draw']}무 {h2h['loss']}패", "h2h"))

    # 같은 종류의 결론이 겹치지 않게 고른다(시간대·선제골·약점 … 종류당 1개, 매치업은 2개까지)
    def cat_of(c):
        if len(c) > 3:
            return c[3]
        t = c[1]
        for kw, cat in (("선제골", "firstgoal"), ("먼저", "firstgoal"), ("시간대", "timing"), ("실점", "timing"),
                        ("득점이 몰림", "timing"), ("상대 약점", "weakness"), ("봉쇄", "threat"),
                        ("세트피스", "setpiece"), ("빌드업", "hub")):
            if kw in t:
                return cat
        return "other"
    cands.sort(key=lambda c: -c[0])
    picked, used = [], {}
    for c in cands:
        cat = cat_of(c)
        if used.get(cat, 0) >= (2 if cat == "matchup" else 1):
            continue
        picked.append(c)
        used[cat] = used.get(cat, 0) + 1
        if len(picked) == 3:
            break
    conclusions = [{"title": c[1], "evidence": c[2]} for c in picked]

    # ── 신뢰도 경고 ──
    warnings = []
    played = (op.get("standing") or {}).get("played") or 0
    if played < 4:
        warnings.append(f"상대의 올 시즌 경기 수가 {played}경기로 적어 해석에 주의가 필요합니다.")
    if not sample_ok:
        warnings.append("리그 지표 표본이 부족해 강점·약점 분석을 생략했습니다.")
    xc = ins.get("xg_coverage") or {}
    if xc.get("total") and xc.get("with_xg") is not None and xc["with_xg"] / xc["total"] < 0.6:
        warnings.append(f"xG 데이터가 {xc['with_xg']}/{xc['total']}경기에만 있어 xG 기반 수치는 참고용입니다.")
    if timing["total"] and timing["total"] < 10:
        warnings.append(f"골 시간대 표본이 {timing['total']}골로 적습니다.")
    if h2h["games"] < 4:
        warnings.append(f"상대 전적이 {h2h['games']}경기뿐이라 상성 판단은 제한적입니다.")
    if not conclusions:
        conclusions = [{"title": "뚜렷한 편향이 없는 균형형 상대 — 기본 전술에 충실",
                        "evidence": "시간대·선제골·지표에서 임계 기준을 넘는 항목이 없음"}]

    return jsonify({
        "year": year, "league": league, "our_home": our_home,
        "us": side(us), "opp": side(op), "league_teams": standing_total,
        "identity": identity, "strengths": strengths, "weaknesses": weaknesses,
        "timing": timing, "first_goal": first_goal, "threats": threats, "team_goals": team_goals,
        "matchup": matchup, "conclusions": conclusions, "warnings": warnings,
        "confidence": pred.get("confidence"),
    })


# ═══════════════════════════════════════════════════════════════
# /api/pass-network — 선수 간 패스 네트워크 (K리그 공식 getPassData 기반)
#   kleague_pass_edge/player/match 테이블(crawlers/collect_kleague_passes.py)을 시즌 또는 단일 경기로 집계.
#   행=패스한 선수, 열=받은 선수의 '성공 패스 횟수'. 좌표는 선발 라인업 배치(실제 평균 위치 아님).
# ═══════════════════════════════════════════════════════════════

_PN_LINE = {"GK": 0, "DF": 1, "MF": 2, "FW": 3}


def _pn_hub_notes(nodes, total_passes, matches):
    """허브·의존도에 대한 규칙 기반 문장(근거 수치 병기)."""
    notes = []
    if not nodes or not total_passes:
        return notes
    top = nodes[:3]
    top3 = sum(n["share"] for n in top)
    names = "·".join(f"{n['name']}({n['share'] * 100:.0f}%)" for n in top)
    notes.append({"kind": "hub", "text": f"패스 허브 상위 3명 {names} — 팀 패스 관여의 {top3 * 100:.0f}%",
                  "evidence": f"관여=패스한 횟수+받은 횟수, 팀 총 패스 {total_passes:,}회 기준(한 패스가 두 선수에 각각 반영)"})
    if top[0]["share"] >= 0.14:
        notes.append({"kind": "dependence", "text": f"{top[0]['name']} 한 명에 대한 의존도가 높음 — 이 선수를 막으면 연결이 크게 끊김",
                      "evidence": f"관여 비중 {top[0]['share'] * 100:.1f}% (균등 분배 시 약 9%)"})
    return notes


def _pn_assemble(conn, ss_id, event_ids, min_passes):
    """event_ids의 (team_id=ss_id) 패스 엣지·로스터를 집계해 nodes/edges/insights 딕셔너리를 만든다."""
    ph = ",".join("?" * len(event_ids))
    edge_rows = conn.execute(
        f"SELECT passer_kid, receiver_kid, SUM(passes) FROM kleague_pass_edge "
        f"WHERE team_id = ? AND event_id IN ({ph}) GROUP BY passer_kid, receiver_kid", (ss_id, *event_ids)).fetchall()
    roster = conn.execute(
        f"SELECT player_kid, player_name, position, is_starter, pos_top, pos_left, event_id FROM kleague_pass_player "
        f"WHERE team_id = ? AND event_id IN ({ph})", (ss_id, *event_ids)).fetchall()
    n_matches = len(event_ids)

    made, recv = {}, {}
    for a, b, n in edge_rows:
        made[a] = made.get(a, 0) + n
        recv[b] = recv.get(b, 0) + n
    total = sum(made.values())

    info = {}
    for kid, name, pos, st, top, left, _eid in roster:
        d = info.setdefault(kid, {"names": {}, "pos": {}, "matches": 0, "starts": 0, "tops": [], "lefts": []})
        d["names"][name] = d["names"].get(name, 0) + 1
        if pos:
            d["pos"][pos] = d["pos"].get(pos, 0) + 1
        d["matches"] += 1
        if st and top is not None and left is not None:
            d["starts"] += 1
            d["tops"].append(top)
            d["lefts"].append(left)

    nodes = []
    for kid, d in info.items():
        inv = made.get(kid, 0) + recv.get(kid, 0)
        nodes.append({
            "kid": kid, "name": max(d["names"], key=d["names"].get),
            "pos": max(d["pos"], key=d["pos"].get) if d["pos"] else None,
            "x": round(sum(d["lefts"]) / len(d["lefts"]), 1) if d["lefts"] else None,
            "y": round(sum(d["tops"]) / len(d["tops"]), 1) if d["tops"] else None,
            "coord_matches": d["starts"], "matches": d["matches"],
            "made": made.get(kid, 0), "received": recv.get(kid, 0), "involvement": inv,
            "share": round(inv / (2 * total), 4) if total else 0.0,
            "made_pg": round(made.get(kid, 0) / n_matches, 1)})
    nodes.sort(key=lambda n: -n["involvement"])
    # 공식 선수 ID → SofaScore 선수 ID (STEP 28 kleague_player_map, 확정 매핑만) — 선수 분석 모달 연결용
    sofa = {}
    if nodes:
        kids = [n["kid"] for n in nodes]
        try:
            sofa = dict(conn.execute(
                f"SELECT player_kid, sofa_player_id FROM kleague_player_map "
                f"WHERE sofa_player_id IS NOT NULL AND player_kid IN ({','.join('?' * len(kids))})", kids).fetchall())
        except sqlite3.OperationalError:
            sofa = {}   # 매핑 테이블 미생성(구 DB)
    for n in nodes:
        n["sofa_id"] = sofa.get(n["kid"])
    by_kid = {n["kid"]: n for n in nodes}

    edges = [{"from": a, "to": b, "passes": n, "per_match": round(n / n_matches, 2)}
             for a, b, n in edge_rows if n >= min_passes and a in by_kid and b in by_kid]
    edges.sort(key=lambda e: -e["passes"])

    # 라인별 흐름: 패스한 선수 → 받은 선수의 라인(GK<DF<MF<FW) 비교
    fwd = lat = back = known = 0
    for a, b, n in edge_rows:
        la, lb = _PN_LINE.get(by_kid.get(a, {}).get("pos")), _PN_LINE.get(by_kid.get(b, {}).get("pos"))
        if la is None or lb is None:
            continue
        known += n
        if lb > la:
            fwd += n
        elif lb < la:
            back += n
        else:
            lat += n
    insights = {"hubs": nodes[:3], "top_links": edges[:5],
                "line_flow": ({"forward": round(fwd / known, 3), "lateral": round(lat / known, 3), "backward": round(back / known, 3)}
                              if known else None),
                "notes": _pn_hub_notes(nodes, total, n_matches)}
    if known:
        insights["notes"].append({"kind": "flow", "text": f"전진 패스 {fwd / known * 100:.0f}% · 같은 라인 {lat / known * 100:.0f}% · 후방 {back / known * 100:.0f}%",
                                  "evidence": "라인 이동 기준(골키퍼<수비<미드필더<공격), 포지션이 확인된 패스만"})
    return {"nodes": nodes, "edges": edges, "total_passes": total, "insights": insights,
            "max_edge": max((n for _a, _b, n in edge_rows), default=0)}


@app.route("/api/pass-network")
@cached_response(ttl=3600)
def get_pass_network():
    """team=팀 slug, year=시즌(기본 데이터가 있는 최신 연도) 또는 eventId=단일 경기, minPasses=엣지 최소 횟수."""
    team_id = request.args.get("teamId", "")
    t = next((x for x in TEAMS if x["id"] == team_id), None)
    if not t:
        return jsonify({"error": "unknown teamId"}), 400
    ss_id = t["sofascore_id"]
    event_arg = request.args.get("eventId", "").strip()
    year = request.args.get("year", "").strip()
    if event_arg and not event_arg.isdigit():
        return jsonify({"error": "eventId must be int"}), 400
    if year and not year.isdigit():
        return jsonify({"error": "year must be YYYY"}), 400
    try:
        min_passes = max(1, min(500, int(request.args.get("minPasses") or (1 if event_arg else 5))))
    except ValueError:
        return jsonify({"error": "minPasses must be int"}), 400

    team_out = {"id": t["id"], "name": t["name"], "short": t.get("short", t["name"]), "primary": t.get("primary")}
    conn = sqlite3.connect(DB_PATH)
    try:
        try:
            if event_arg:
                eid = int(event_arg)
                ev = conn.execute("""SELECT e.date_ts, e.home_team_id, e.away_team_id, e.home_score, e.away_score
                                     FROM events e JOIN kleague_pass_match p ON p.event_id = e.id AND p.team_id = ?
                                     WHERE e.id = ?""", (ss_id, eid)).fetchone()
                if not ev:
                    return jsonify({"ready": False, "reason": "no_pass_data", "team": team_out}), 404
                opp_ss = ev[2] if ev[1] == ss_id else ev[1]
                opp = next((x for x in TEAMS if x["sofascore_id"] == opp_ss), None)
                out = _pn_assemble(conn, ss_id, [eid], min_passes)
                out.update({"scope": "match", "matches": 1, "team_matches": 1, "year": datetime.fromtimestamp(ev[0]).year,
                            "match": {"event_id": eid, "date_ts": ev[0], "home": ev[1] == ss_id,
                                      "opponent": (opp or {}).get("short"), "score": [ev[3], ev[4]]}})
            else:
                if not year:
                    row = conn.execute("""SELECT MAX(strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')))
                                          FROM events e JOIN kleague_pass_match p ON p.event_id = e.id AND p.team_id = ?""",
                                       (ss_id,)).fetchone()
                    year = row[0] if row and row[0] else ""
                if not year:
                    return jsonify({"ready": False, "reason": "no_pass_data", "team": team_out})
                lo, hi = _year_range(year)
                eids = [r[0] for r in conn.execute(
                    """SELECT e.id FROM events e JOIN kleague_pass_match p ON p.event_id = e.id AND p.team_id = ?
                       WHERE e.date_ts >= ? AND e.date_ts < ? ORDER BY e.date_ts""", (ss_id, lo, hi))]
                team_matches = conn.execute(
                    """SELECT COUNT(*) FROM events e WHERE e.tournament_id IN (410, 777) AND e.home_score IS NOT NULL
                       AND (e.home_team_id = ? OR e.away_team_id = ?) AND e.date_ts >= ? AND e.date_ts < ?""",
                    (ss_id, ss_id, lo, hi)).fetchone()[0]
                if not eids:
                    return jsonify({"ready": False, "reason": "no_pass_data", "team": team_out, "year": int(year),
                                    "team_matches": team_matches})
                out = _pn_assemble(conn, ss_id, eids, min_passes)
                out.update({"scope": "season", "matches": len(eids), "team_matches": team_matches, "year": int(year)})
        except sqlite3.OperationalError:
            return jsonify({"ready": False, "reason": "no_pass_data", "team": team_out})   # 테이블 미생성(수집 전)
    finally:
        conn.close()

    warnings = ["좌표는 선발 라인업 배치의 평균이며 실제 평균 위치가 아닙니다.",
                "패스 횟수는 성공한 패스만 포함합니다 (실패 패스·길이·방향 정보 없음)."]
    if out["scope"] == "season":
        if out["matches"] < out["team_matches"]:
            warnings.insert(0, f"패스 데이터가 {out['matches']}/{out['team_matches']}경기에 있습니다 (공식 데이터는 경기 1~2일 뒤 공개 · 매주 월·화 05:00 반영).")
        if out["matches"] < 5:
            warnings.insert(0, f"표본이 {out['matches']}경기뿐이라 해석에 주의가 필요합니다.")
    out.update({"ready": True, "team": team_out, "min_passes": min_passes, "warnings": warnings})
    return jsonify(out)


@app.route("/api/pass-network/matches")
@cached_response(ttl=1800)
def get_pass_network_matches():
    """팀의 해당 시즌 종료 경기 목록 + 패스 데이터 공개 여부 (단일 경기 선택용)."""
    team_id = request.args.get("teamId", "")
    t = next((x for x in TEAMS if x["id"] == team_id), None)
    year = request.args.get("year", "").strip()
    if not t or not year.isdigit():
        return jsonify({"error": "teamId and year required"}), 400
    ss_id = t["sofascore_id"]
    lo, hi = _year_range(year)
    conn = sqlite3.connect(DB_PATH)
    try:
        try:
            rows = conn.execute(
                """SELECT e.id, e.date_ts, e.home_team_id, e.away_team_id, e.home_score, e.away_score,
                          EXISTS (SELECT 1 FROM kleague_pass_match p WHERE p.event_id = e.id AND p.team_id = ?)
                   FROM events e WHERE e.tournament_id IN (410, 777) AND e.home_score IS NOT NULL
                     AND (e.home_team_id = ? OR e.away_team_id = ?) AND e.date_ts >= ? AND e.date_ts < ?
                   ORDER BY e.date_ts DESC""", (ss_id, ss_id, ss_id, lo, hi)).fetchall()
        except sqlite3.OperationalError:
            rows = []
    finally:
        conn.close()
    by_ss = {x["sofascore_id"]: x for x in TEAMS}
    out = []
    for eid, ts, h, a, hs, as_, has in rows:
        opp = by_ss.get(a if h == ss_id else h)
        out.append({"event_id": eid, "date_ts": ts, "home": h == ss_id, "opponent": (opp or {}).get("short", "-"),
                    "score": [hs, as_], "has_data": bool(has)})
    return jsonify({"team": t["id"], "year": int(year), "matches": out})


@app.route("/api/standings")
@cached_response(ttl=1800)
def get_standings():
    try:
        req = urllib.request.Request(
            "https://www.kleague.com/api/clubRank.do",
            data=b"{}",
            headers={"Content-Type": "application/json; charset=UTF-8",
                     "Accept": "application/json", "User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as r:
            raw_data = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        app.logger.warning("외부 API 호출 실패: %s", e)
        return jsonify({"error": "upstream unavailable"}), 502

    result = {}
    for league_key in ("league1", "league2"):
        rows = raw_data.get("data", {}).get(league_key, [])
        cleaned = []
        for row in rows:
            team_code = row.get("teamId", "")
            internal_id = KLEAGUE_CODE_MAP.get(team_code)
            team_info = TEAMS_BY_ID.get(internal_id, {}) if internal_id else {}
            recent = []
            for i in range(1, 7):
                g = row.get(f"game0{i}", "").strip()
                if g:
                    recent.append(g)
            cleaned.append({
                "rank":    row.get("rank"),
                "teamId":  internal_id or team_code,
                "name":    team_info.get("name", team_code),
                "short":   team_info.get("short", team_code),
                "emblem":  team_info.get("emblem", ""),
                "primary": team_info.get("primary", "#333"),
                "games":   row.get("gameCount", 0),
                "w":       row.get("winCnt", 0),
                "d":       row.get("tieCnt", 0),
                "l":       row.get("lossCnt", 0),
                "gf":      row.get("gainGoal", 0),
                "ga":      row.get("lossGoal", 0),
                "gd":      row.get("gapCnt", 0),
                "pts":     row.get("gainPoint", 0),
                "recent":  recent,
            })
        result[league_key] = cleaned
    return jsonify(result)


# ── DB 인덱스 (DB_PATH는 파일 상단에서 정의) ──────────────────────
def _ensure_indexes():
    """자주 쿼리되는 컬럼에 인덱스를 생성한다 (이미 있으면 무시)."""
    if not os.path.exists(DB_PATH):
        return
    conn = sqlite3.connect(DB_PATH)
    indexes = [
        "CREATE INDEX IF NOT EXISTS idx_events_tournament ON events(tournament_id)",
        "CREATE INDEX IF NOT EXISTS idx_events_date ON events(date_ts)",
        "CREATE INDEX IF NOT EXISTS idx_mps_position ON match_player_stats(position)",
        "CREATE INDEX IF NOT EXISTS idx_mps_team_player ON match_player_stats(team_id, player_id)",
        "CREATE INDEX IF NOT EXISTS idx_mps_match_date ON match_player_stats(match_date)",
        "CREATE INDEX IF NOT EXISTS idx_heatmap_player_event ON heatmap_points(player_id, event_id)",
        "CREATE INDEX IF NOT EXISTS idx_players_name_ko ON players(name_ko)",
        "CREATE INDEX IF NOT EXISTS idx_goal_events_player ON goal_events(player_id)",
        "CREATE INDEX IF NOT EXISTS idx_events_home_team ON events(home_team_id)",
        "CREATE INDEX IF NOT EXISTS idx_events_away_team ON events(away_team_id)",
        "CREATE INDEX IF NOT EXISTS idx_events_tourn_date ON events(tournament_id, date_ts)",
        "CREATE INDEX IF NOT EXISTS idx_mps_event_id ON match_player_stats(event_id)",
        "CREATE INDEX IF NOT EXISTS idx_mps_team_event ON match_player_stats(team_id, event_id)",
        "CREATE INDEX IF NOT EXISTS idx_heatmap_event ON heatmap_points(event_id)",
        "CREATE INDEX IF NOT EXISTS idx_lineups_event ON match_lineups(event_id)",
        # match_lineups에 player_id 인덱스가 없어 detail_pos 관련 쿼리가 풀스캔(71K)이던 것 해소.
        #   - (player_id, detail_pos): 선수 히트맵 detailPos·통합검색·GROUP BY player_id
        #   - (detail_pos, is_starter, event_id): 세부 포지션 풀링(detail_pos IN .. 드라이버)
        "CREATE INDEX IF NOT EXISTS idx_mlu_player_detail ON match_lineups(player_id, detail_pos)",
        "CREATE INDEX IF NOT EXISTS idx_mlu_detail ON match_lineups(detail_pos, is_starter, event_id)",
        # _team_xg 서브쿼리 covering index: GROUP BY event_id + team_id/expected_goals 조건
        # 추가 전: 70k 풀스캔 34ms → 추가 후: 인덱스 전용 9ms (×12 호출 → 428ms→~110ms)
        "CREATE INDEX IF NOT EXISTS idx_mps_xg_cover ON match_player_stats(event_id, team_id, expected_goals)",
    ]
    for sql in indexes:
        try:
            conn.execute(sql)
        except Exception:
            pass  # 테이블이 아직 없을 수 있음
    conn.commit()
    # 인덱스 추가 후 통계 갱신 — 쿼리 플래너가 새 인덱스를 활용하도록
    try:
        conn.execute("ANALYZE")
    except Exception:
        pass
    conn.close()

_ensure_indexes()

# ── 히트맵 API ───────────────────────────────────────────

# sofascore_id → 한글 팀명 매핑
_SS_TO_KO = {t["sofascore_id"]: t["name"] for t in TEAMS}

def _ko_team(sofascore_id, fallback):
    return _SS_TO_KO.get(sofascore_id, fallback)

def _year_range(year_str):
    """연도 문자열 → (start_ts, end_ts) UTC 기준"""
    y = int(year_str)
    start = int(datetime(y,   1, 1).timestamp())
    end   = int(datetime(y+1, 1, 1).timestamp())
    return start, end

_PLAYER_ORDER_BY_GAMES = (
    " ORDER BY (SELECT COUNT(*) FROM match_player_stats m WHERE m.player_id = players.id) DESC, id")
# 공식 K리그 매핑이 있고 공식 이름 ≠ name_ko 인 레코드 = name_ko 가 다른 사람 이름으로 잘못 라벨된 것으로 확정 가능
# (예: Seung-wook Park 의 name_ko 가 '이창우' — 공식=박승욱). 이런 레코드는 경기 수가 많아도 뒤로 미룬다.
_PLAYER_ORDER_MISLABEL_LAST = (
    " ORDER BY EXISTS(SELECT 1 FROM kleague_player_map k WHERE k.sofa_player_id = players.id "
    "AND REPLACE(REPLACE(k.player_name, ' ', ''), '·', '') <> REPLACE(REPLACE(COALESCE(players.name_ko, ''), ' ', ''), '·', '')) ASC, "
    "(SELECT COUNT(*) FROM match_player_stats m WHERE m.player_id = players.id) DESC, id")


def _player_order_sql(cur):
    """kleague_player_map 이 있는 DB 에서만 '이름 오기 확정 레코드 후순위' 규칙을 쓴다(구 DB 호환). 고정 문자열만 반환."""
    has_map = cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kleague_player_map'").fetchone()
    return _PLAYER_ORDER_MISLABEL_LAST if has_map else _PLAYER_ORDER_BY_GAMES


def _find_player(cur, name):
    """(player_id, team_id, matched_name) 반환, 없으면 (None, None, None)

    같은 이름 레코드가 여럿이면(players.name_ko 중복 421건) ① 이름이 틀린 것으로 확정된 레코드는 뒤로,
    ② 경기 기록(match_player_stats)이 가장 많은 레코드를 우선한다 — 이전엔 첫 행이라 경기 1~2개짜리 중복
    레코드(예: 제르소·디자우마)가 잡히던 문제 보정. 동점이면 id 오름차순(결정적).
    동명이인(서로 다른 사람)은 여전히 경기 수 많은 쪽 하나로 귀결된다."""
    order = _player_order_sql(cur)
    cur.execute("SELECT id, team_id, name_ko, name FROM players WHERE name_ko = ?" + order, (name,))
    row = cur.fetchone()
    if not row:
        # 공백 제거 후 재시도 (예: '브루노 실바' vs '브루노실바')
        name_no_space = name.replace(" ", "")
        cur.execute("SELECT id, team_id, name_ko, name FROM players WHERE REPLACE(name_ko, ' ', '') = ?" + order,
                    (name_no_space,))
        row = cur.fetchone()
    if not row:
        # 동명이인 구분용 끝 숫자 접미사 제거 후 정확 재매칭 (예: '이정문1' -> '이정문').
        # 정확 매칭만 유지하므로 엉뚱한 선수가 잡힐 위험은 없다.
        name_base = re.sub(r"\d+$", "", name).strip()
        if name_base and name_base != name:
            cur.execute(
                "SELECT id, team_id, name_ko, name FROM players "
                "WHERE name_ko = ? OR REPLACE(name_ko, ' ', '') = ?" + order,
                (name_base, name_base.replace(" ", "")),
            )
            row = cur.fetchone()
    if not row:
        cur.execute("SELECT id, team_id, name_ko, name FROM players WHERE name LIKE ?" + order, (f"%{name}%",))
        row = cur.fetchone()
    if not row:
        return (None, None, None)
    matched = row["name_ko"] or row["name"]
    return (row["id"], row["team_id"], matched)


def _find_player_by_dob_shirt(cur, dob_str, shirt):
    """생년월일(YYYY/MM/DD) [+등번호]로 선수를 확정 매칭해 (id, team_id, name) 반환.
    깨진 name_ko·영문전용 레코드를 이름 대신 확정키로 구제한다(예: Jun-yeon Jeong, Jun-seo Park).
    매칭 규칙(보수적 — 오매칭 위험 최소화):
      1) dob(±1일, 타임존 보정) 후보 중 등번호까지 일치하는 1명 → 채택
      2) 등번호 불일치(소스마다 등번호 상이)여도 dob 후보가 '정확히 1명'이면 채택
      3) dob 후보가 2명 이상이고 등번호도 못 가리면 None(모호 → 포기)
    실측: 스쿼드 미매칭 65명 중 실재 20명 전원 복구, 진짜 부재 45명 오매칭 0건."""
    import datetime as _dt
    try:
        d = _dt.datetime.strptime((dob_str or "").strip(), "%Y/%m/%d")
        ts = int(d.replace(tzinfo=_dt.timezone.utc).timestamp())
    except (ValueError, TypeError):
        return None
    rows = cur.execute(
        "SELECT id, team_id, name_ko, name, shirt_number FROM players "
        "WHERE dob IS NOT NULL AND dob != '' "
        "AND CAST(dob AS INTEGER) BETWEEN ? AND ?",
        (ts - 86400, ts + 86400),
    ).fetchall()
    if not rows:
        return None
    if shirt:
        for r in rows:
            if r["shirt_number"] == shirt:
                return (r["id"], r["team_id"], r["name_ko"] or r["name"])
    if len(rows) == 1:
        r = rows[0]
        return (r["id"], r["team_id"], r["name_ko"] or r["name"])
    return None

def _flip_points(rows, player_team_id):
    """SofaScore 원본 좌표는 이미 팀상대 정규화(전 선수 '공격=오른쪽') 상태다.
    검증(2026-06-11): 91/91 경기에서 홈·원정 GK가 모두 원본 x<50(자기 골문)에 위치 →
    원본이 절대좌표가 아닌 팀상대좌표임을 확정. 따라서 away 경기 x 반전은 오히려
    원정 데이터(≈절반)를 좌우 뒤집는 버그였음. 그대로 통과시킨다. (player_team_id는 호출부 호환용)"""
    return [{"x": r["x"], "y": r["y"]} for r in rows]


@app.route("/api/heatmap")
@cached_response(ttl=3600)
def get_heatmap():
    name = request.args.get("name", "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    if not os.path.exists(DB_PATH):
        return jsonify({"points": []})
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    player_id, player_team_id, matched_name = _find_player(cur, name)
    if not player_id:
        conn.close()
        return jsonify({"points": [], "found": False})

    event_id    = request.args.get("eventId", "").strip()
    opponent_id = request.args.get("opponentId", "").strip()
    year        = (request.args.get("year") or _current_season()).strip()
    year_start, year_end = _year_range(year)

    # 특정 경기 히트맵 → AWAY면 API에서 flip
    if event_id:
        cur.execute("""
            SELECT h.x, h.y, e.away_team_id
            FROM heatmap_points h
            LEFT JOIN events e ON h.event_id = e.id
            WHERE h.player_id = ? AND h.event_id = ?
        """, (player_id, event_id))
        points = _flip_points(cur.fetchall(), player_team_id)
        conn.close()
        return jsonify({"points": points, "found": True, "playerId": player_id,
                        "filtered": True, "matchedName": matched_name})

    # 누적 히트맵 — AWAY 경기도 flip 정규화 (Sofascore와 동일하게)
    if opponent_id:
        cur.execute("""
            SELECT h.x, h.y, e.away_team_id
            FROM heatmap_points h
            JOIN events e ON h.event_id = e.id
            WHERE h.player_id = ?
              AND (e.home_team_id = ? OR e.away_team_id = ?)
              AND e.date_ts >= ? AND e.date_ts < ?
        """, (player_id, opponent_id, opponent_id, year_start, year_end))
    else:
        cur.execute("""
            SELECT h.x, h.y, e.away_team_id
            FROM heatmap_points h
            LEFT JOIN events e ON h.event_id = e.id
            WHERE h.player_id = ?
              AND (e.date_ts IS NULL OR (e.date_ts >= ? AND e.date_ts < ?))
        """, (player_id, year_start, year_end))

    points = _flip_points(cur.fetchall(), player_team_id)
    conn.close()
    return jsonify({"points": points, "found": True, "playerId": player_id,
                    "filtered": bool(opponent_id), "matchedName": matched_name})

@app.route("/api/player-matches")
@cached_response(ttl=1800)
def get_player_matches():
    name = request.args.get("name", "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    if not os.path.exists(DB_PATH):
        return jsonify({"matches": []})
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    player_id, player_team_id, matched_name = _find_player(cur, name)
    if not player_id:
        conn.close()
        return jsonify({"matches": [], "found": False})

    year = request.args.get("year", "all").strip()

    if year == "all":
        cur.execute("""
            SELECT DISTINCT e.id, e.home_team_id, e.home_team_name,
                            e.away_team_id, e.away_team_name,
                            e.home_score, e.away_score, e.date_ts
            FROM heatmap_points h
            JOIN events e ON h.event_id = e.id
            WHERE h.player_id = ? AND e.date_ts IS NOT NULL
            ORDER BY e.date_ts DESC
        """, (player_id,))
    else:
        ys, ye = _year_range(year)
        cur.execute("""
            SELECT DISTINCT e.id, e.home_team_id, e.home_team_name,
                            e.away_team_id, e.away_team_name,
                            e.home_score, e.away_score, e.date_ts
            FROM heatmap_points h
            JOIN events e ON h.event_id = e.id
            WHERE h.player_id = ? AND e.date_ts >= ? AND e.date_ts < ?
            ORDER BY e.date_ts DESC
        """, (player_id, ys, ye))

    matches = []
    for r in cur.fetchall():
        matches.append({
            "id":        r["id"],
            "home":      _ko_team(r["home_team_id"], r["home_team_name"]),
            "away":      _ko_team(r["away_team_id"], r["away_team_name"]),
            "homeScore": r["home_score"],
            "awayScore": r["away_score"],
            "datets":    r["date_ts"],
            "isAway":    r["away_team_id"] == player_team_id,
        })
    conn.close()
    return jsonify({"matches": matches, "found": True, "playerId": player_id})


@app.route("/api/player-stat-report")
@cached_response(ttl=3600)
def get_player_stat_report():
    """선수 상세 스탯 보고서 - 포지션 대비 퍼센타일 포함"""
    import datetime as _dt
    name      = request.args.get("name", "").strip()
    player_id = request.args.get("playerId", type=int)
    year      = request.args.get("year")

    db_path = DB_PATH
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    # 선수 찾기
    if player_id:
        cur.execute("SELECT id, team_id, name_ko, name FROM players WHERE id=?", (player_id,))
        row = cur.fetchone()
        if row:
            pid, team_id_db = row["id"], row["team_id"]
            matched = row["name_ko"] or row["name"]
        else:
            pid, team_id_db, matched = None, None, None
    else:
        pid, team_id_db, matched = _find_player(cur, name)
        if not pid:
            # 이름 매칭 실패 시 생년+등번호 확정키 폴백 — 깨진 name_ko·영문전용 레코드 구제
            # (전술판 보드가 스쿼드의 dob·등번호를 함께 전달). 유일 매칭일 때만 채택.
            m = _find_player_by_dob_shirt(
                cur, request.args.get("dob", ""), request.args.get("shirt", type=int)
            )
            if m:
                pid, team_id_db, matched = m

    if not pid:
        conn.close()
        return jsonify({"found": False}), 404

    year_clause = "AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))=?" if year else ""
    yp = (year,) if year else ()

    # ── 선수 리그 판정 (K1=410 / K2=777) ──────────────────────────
    # 가장 '최근' 경기의 대회 기준 — 검색(heatmap-player-search)이 MAX(date_ts)로
    # 매기는 리그 배지와 일치시켜 혼선 방지(이적 선수도 현 소속 리그로 귀속).
    # 비교군·백분위·활동량 모두 이 리그 내에서 계산해야 통계가 정합(P4). year 지정 시 그 해.
    cur.execute(f"""
        SELECT e.tournament_id AS tid
        FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
        WHERE mps.player_id=? AND e.tournament_id IN (410, 777) {year_clause}
        ORDER BY e.date_ts DESC LIMIT 1
    """, (pid,) + yp)
    _trow = cur.fetchone()
    tid = _trow["tid"] if _trow else 777

    # 선수 기본 정보
    cur.execute("SELECT * FROM players WHERE id=?", (pid,))
    prow = cur.fetchone()
    pos_raw = None
    height  = prow["height"] if prow else None

    # 출전 포지션 (mps에서 최빈값)
    cur.execute(f"""
        SELECT mps.position, COUNT(*) cnt
        FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
        WHERE mps.player_id=? AND e.tournament_id=? {year_clause}
        GROUP BY mps.position ORDER BY cnt DESC LIMIT 1
    """, (pid, tid) + yp)
    pr = cur.fetchone()
    pos_raw = pr[0] if pr else (prow["position"] if prow else "?")

    # 사용 가능 연도
    cur.execute("""
        SELECT DISTINCT strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) yr
        FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
        WHERE mps.player_id=? AND e.tournament_id=? ORDER BY yr
    """, (pid, tid))
    available_years = [r[0] for r in cur.fetchall()]

    # 대상 선수 집계 (90분 환산)
    cur.execute(f"""
        SELECT COUNT(*) games,
               SUM(mps.minutes_played) mins,
               SUM(mps.goals) goals, SUM(mps.assists) assists,
               SUM(mps.total_shots) shots, SUM(mps.shots_on_target) sot,
               AVG(mps.expected_goals) xg_avg,
               AVG(mps.accurate_passes_pct) pass_pct,
               SUM(mps.key_passes) key_passes,
               SUM(mps.total_passes) total_passes,
               SUM(mps.successful_dribbles) drib_s, SUM(mps.attempted_dribbles) drib_a,
               SUM(mps.tackles) tackles, SUM(mps.interceptions) ints,
               SUM(mps.clearances) clears, SUM(mps.blocked_shots) blocked,
               SUM(mps.aerial_won) aer_w, SUM(mps.aerial_lost) aer_l,
               SUM(mps.duel_won) duel_w, SUM(mps.duel_lost) duel_l,
               SUM(mps.fouls) fouls, SUM(mps.was_fouled) fouled,
               SUM(mps.yellow_cards) yellows, SUM(mps.red_cards) reds,
               SUM(mps.saves) saves, SUM(mps.goals_conceded) conceded,
               SUM(mps.touches) touches, SUM(mps.possession_lost) poss_lost,
               AVG(mps.rating) rating,
               SUM(mps.accurate_long_balls) long_b_s, SUM(mps.total_long_balls) long_b_a,
               SUM(mps.accurate_crosses) cross_s, SUM(mps.total_crosses) cross_a,
               SUM(mps.big_chances_missed) bcm
        FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
        WHERE mps.player_id=? AND e.tournament_id=? {year_clause}
    """, (pid, tid) + yp)
    p = cur.fetchone()
    mins = p["mins"] or 1
    games = p["games"] or 0

    def p90(v): return round((v or 0) / mins * 90, 3) if mins else 0
    def pct(a, b): return round((a or 0) / (b or 1) * 100, 1) if b else None

    # 팀명
    cur.execute("SELECT DISTINCT mps.team_id FROM match_player_stats mps WHERE mps.player_id=? LIMIT 1", (pid,))
    tid_row = cur.fetchone()
    ss_team_id = tid_row[0] if tid_row else team_id_db
    team_name = _ko_name_by_ss_id(ss_team_id) or str(ss_team_id)

    # 키 순위 (데이터 있는 경우)
    weight = prow["weight"] if prow and "weight" in prow.keys() else None

    _ALLOWED_PHYSICAL_COLS = {"height", "weight"}

    def physical_rank(col, val):
        if col not in _ALLOWED_PHYSICAL_COLS:
            raise ValueError(f"disallowed physical column: {col}")
        if not val: return None
        # 쿼리 2회 → 1회: 단일 EXISTS + 조건부 COUNT로 통합
        cur.execute(f"""
            SELECT SUM(CASE WHEN p2.{col} > ? THEN 1 ELSE 0 END) AS above,
                   COUNT(*) AS total
            FROM players p2
            WHERE p2.{col} IS NOT NULL AND p2.{col} > 0
              AND EXISTS (SELECT 1 FROM match_player_stats m2 JOIN events e2 ON m2.event_id=e2.id
                          WHERE m2.player_id=p2.id AND e2.tournament_id=?)
        """, (val, tid))
        row = cur.fetchone()
        above, total = row[0] or 0, row[1] or 0
        return {"rank": above+1, "total": total, "pct": round((1 - above/total)*100) if total else None}

    height_rank = physical_rank("height", height)
    weight_rank = physical_rank("weight", weight)

    # ── 세부 포지션 비교군 — 풀백을 전체 수비수가 아닌 풀백끼리 비교(통계 정확성, P4) ──
    # 선발 detail_pos 최빈 그룹으로 피어를 좁힌다. 서브 전용 등 detail 없는 선수는
    # detail_grp=None → 기존 대분류(mps.position) 비교로 자동 폴백.
    _detail_map = _player_detail_groups(conn, tid, year_clause, yp)
    try:
        _pid_int = int(pid)
    except (TypeError, ValueError):
        _pid_int = None
    detail_grp = _detail_map.get(_pid_int)
    detail_members = {p for p, g in _detail_map.items() if g == detail_grp} if detail_grp else None
    detail_label = DETAIL_POS_LABELS.get(detail_grp) if detail_grp else None

    # ── 표시·집계용 대분류 통일 (P4 정합성) ──────────────────────
    # mps.position은 윙어를 미드필더(M)로 묶는 경향 → 세부그룹(W→F 등)이 있으면 그 대분류를
    # 우선 사용. 지표 세트(POS_GROUPS)·레이더(RADAR_KEYS)·포지션 라벨이 세부 분류와 일치하게.
    # 세부 없으면(서브 전용) mps 최빈으로 폴백. 비교군 풀 쿼리는 pos_raw(mps) 유지.
    eff_pos = DETAIL_TO_BROAD.get(detail_grp) or pos_raw
    pos_label = {"G": "GK", "D": "DF", "M": "MF", "F": "FW"}.get(eff_pos, eff_pos or "?")

    # ── 같은 포지션 선수 집계 (퍼센타일 기준) ──────────────────
    cur.execute(f"""
        SELECT mps.player_id,
               SUM(mps.minutes_played)              mins,
               SUM(mps.goals)                       goals,
               SUM(mps.assists)                     assists,
               SUM(mps.total_shots)                 shots,
               SUM(mps.shots_on_target)             sot,
               AVG(mps.accurate_passes_pct)         pass_pct,
               SUM(mps.key_passes)                  key_passes,
               SUM(mps.successful_dribbles)         drib_s,
               SUM(mps.attempted_dribbles)          drib_a,
               SUM(mps.tackles)                     tackles,
               SUM(mps.interceptions)               ints,
               SUM(mps.clearances)                  clears,
               SUM(mps.blocked_shots)               blocked,
               SUM(mps.aerial_won)                  aer_w,
               SUM(mps.aerial_lost)                 aer_l,
               SUM(mps.duel_won)                    duel_w,
               SUM(mps.duel_lost)                   duel_l,
               SUM(mps.saves)                       saves,
               SUM(mps.goals_conceded)              conceded,
               SUM(mps.fouls)                       fouls,
               SUM(mps.was_fouled)                  fouled,
               SUM(mps.touches)                     touches,
               COUNT(*)                             games
        FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
        WHERE e.tournament_id=? AND mps.position=? {year_clause}
        GROUP BY mps.player_id
        HAVING mins >= 270 AND games >= 5
    """, (tid, pos_raw) + yp)

    peers = {}
    for r in cur.fetchall():
        m = r["mins"] or 1
        def v90(col): return (r[col] or 0) / m * 90
        peers[r["player_id"]] = {
            "goals":    v90("goals"),
            "assists":  v90("assists"),
            "shots":    v90("shots"),
            "sot":      v90("sot"),
            "pass_pct": r["pass_pct"] or 0,
            "key_passes": v90("key_passes"),
            "drib_s":   v90("drib_s"),
            "drib_pct": pct(r["drib_s"], r["drib_a"]) or 0,
            "tackles":  v90("tackles"),
            "ints":     v90("ints"),
            "clears":   v90("clears"),
            "blocked":  v90("blocked"),
            "aer_w":    v90("aer_w"),
            "aer_pct":  pct(r["aer_w"], (r["aer_w"] or 0)+(r["aer_l"] or 0)) or 0,
            "duel_w":   v90("duel_w"),
            "duel_pct": pct(r["duel_w"], (r["duel_w"] or 0)+(r["duel_l"] or 0)) or 0,
            "saves":    v90("saves"),
            "touches":  v90("touches"),
            "fouls":    v90("fouls"),
            "fouled":   v90("fouled"),
        }

    # 세부 포지션 비교군 적용 — 같은 그룹 피어가 5명 이상일 때만(표본 안정).
    # 미만이면 대분류 전체로 폴백(백분위 신뢰성 우선). peer_label = 실제 비교군 이름.
    if detail_members is not None:
        _filtered = {pp: v for pp, v in peers.items() if pp in detail_members}
        if len(_filtered) >= 5:
            peers = _filtered
            peer_label = detail_label
        else:
            peer_label = BROAD_POS_LABELS.get(eff_pos, pos_label)
    else:
        peer_label = BROAD_POS_LABELS.get(eff_pos, pos_label)

    def percentile(key, val, higher_is_better=True):
        vals = [v[key] for v in peers.values() if v[key] is not None]
        if not vals: return 50
        if higher_is_better:
            below = sum(1 for v in vals if v < val)
        else:
            below = sum(1 for v in vals if v > val)
        return round(below / len(vals) * 100)

    # 대상 선수 90분 환산값
    my = {
        "goals":    p90(p["goals"]),
        "assists":  p90(p["assists"]),
        "shots":    p90(p["shots"]),
        "sot":      p90(p["sot"]),
        "pass_pct": p["pass_pct"] or 0,
        "key_passes": p90(p["key_passes"]),
        "drib_s":   p90(p["drib_s"]),
        "drib_pct": pct(p["drib_s"], p["drib_a"]) or 0,
        "tackles":  p90(p["tackles"]),
        "ints":     p90(p["ints"]),
        "clears":   p90(p["clears"]),
        "blocked":  p90(p["blocked"]),
        "aer_w":    p90(p["aer_w"]),
        "aer_pct":  pct(p["aer_w"], (p["aer_w"] or 0)+(p["aer_l"] or 0)) or 0,
        "duel_w":   p90(p["duel_w"]),
        "duel_pct": pct(p["duel_w"], (p["duel_w"] or 0)+(p["duel_l"] or 0)) or 0,
        "saves":    p90(p["saves"]),
        "touches":  p90(p["touches"]),
        "fouls":    p90(p["fouls"]),
        "fouled":   p90(p["fouled"]),   # 파울 유도(당한 파울) — 높을수록 좋음
    }

    # 퍼센타일 계산
    pctile = {k: percentile(k, my[k]) for k in my}
    pctile["fouls"] = percentile("fouls", my["fouls"], higher_is_better=False)

    # 포지션별 주요 지표 그룹
    POS_GROUPS = {
        "G": [
            {"key":"saves",    "label":"선방(90분)",         "icon":"🧤"},
            {"key":"aer_pct",  "label":"공중볼 장악률(%)",    "icon":"✈"},
            {"key":"pass_pct", "label":"패스 성공률(%)",      "icon":"🎯"},
            {"key":"touches",  "label":"볼터치(90분)",        "icon":"👟"},
        ],
        "D": [
            {"key":"tackles",  "label":"태클(90분)",          "icon":"🛡"},
            {"key":"ints",     "label":"인터셉트(90분)",       "icon":"✂"},
            {"key":"clears",   "label":"클리어링(90분)",       "icon":"🥊"},
            {"key":"aer_w",    "label":"공중볼 성공(90분)",    "icon":"✈"},
            {"key":"aer_pct",  "label":"공중볼 장악률(%)",     "icon":"📊"},
            {"key":"blocked",  "label":"슈팅 차단(90분)",      "icon":"🚫"},
            {"key":"duel_pct", "label":"지상 듀얼 승률(%)",    "icon":"⚔"},
            {"key":"pass_pct", "label":"패스 성공률(%)",       "icon":"🎯"},
        ],
        "M": [
            {"key":"key_passes","label":"키패스(90분)",        "icon":"🔑"},
            {"key":"pass_pct", "label":"패스 성공률(%)",       "icon":"🎯"},
            {"key":"assists",  "label":"도움(90분)",           "icon":"🎨"},
            {"key":"drib_s",   "label":"드리블 성공(90분)",    "icon":"💨"},
            {"key":"tackles",  "label":"태클(90분)",           "icon":"🛡"},
            {"key":"ints",     "label":"인터셉트(90분)",       "icon":"✂"},
            {"key":"goals",    "label":"득점(90분)",           "icon":"⚽"},
            {"key":"touches",  "label":"볼터치(90분)",         "icon":"👟"},
        ],
        "F": [
            {"key":"goals",    "label":"득점(90분)",           "icon":"⚽"},
            {"key":"assists",  "label":"도움(90분)",           "icon":"🎨"},
            {"key":"shots",    "label":"슈팅(90분)",           "icon":"🎯"},
            {"key":"sot",      "label":"유효슈팅(90분)",       "icon":"🎯"},
            {"key":"drib_s",   "label":"드리블 성공(90분)",    "icon":"💨"},
            {"key":"drib_pct", "label":"드리블 성공률(%)",     "icon":"📊"},
            {"key":"aer_w",    "label":"공중볼 성공(90분)",    "icon":"✈"},
            {"key":"fouled",   "label":"파울 유도(90분)",      "icon":"🤸"},
        ],
    }

    stat_groups = POS_GROUPS.get(eff_pos, POS_GROUPS["M"])
    stat_items = []
    for sg in stat_groups:
        k = sg["key"]
        raw_val = my.get(k, 0)
        stat_items.append({
            "key":     k,
            "label":   sg["label"],
            "icon":    sg["icon"],
            "val":     round(raw_val, 2),
            "pctile":  pctile.get(k, 50),
            "peer_cnt": len(peers),
        })

    # 활동량 지표 (전체 선수 대비)
    cur.execute(f"""
        SELECT mps.player_id,
               SUM(mps.touches)                              AS touches,
               SUM(mps.duel_won) + SUM(mps.duel_lost)       AS duels,
               SUM(mps.total_passes)                         AS passes,
               SUM(mps.tackles) + SUM(mps.interceptions)    AS def_acts,
               SUM(mps.attempted_dribbles)                   AS dribbles,
               SUM(mps.minutes_played)                       AS mins2,
               COUNT(*)                                      AS games2
        FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
        WHERE e.tournament_id=? {year_clause}
        GROUP BY mps.player_id
        HAVING games2 >= 3 AND mins2 >= 150
    """, (tid,) + yp)

    all_activity = {}
    for r in cur.fetchall():
        m2 = r["mins2"] or 1
        all_activity[r["player_id"]] = {
            "touches_p90":  (r["touches"]  or 0) / m2 * 90,
            "duels_p90":    (r["duels"]    or 0) / m2 * 90,
            "passes_p90":   (r["passes"]   or 0) / m2 * 90,
            "def_p90":      (r["def_acts"] or 0) / m2 * 90,
            "dribbles_p90": (r["dribbles"] or 0) / m2 * 90,
        }

    def _act_pct(axis, val):
        vals = [v[axis] for v in all_activity.values()]
        if not vals: return 0
        return round(sum(1 for v in vals if v < val) / len(vals) * 100)

    p_act = all_activity.get(pid, {})
    activity_score = 0
    activity_percentiles = {}
    if p_act:
        weights = {"touches_p90": 0.35, "duels_p90": 0.25,
                   "passes_p90": 0.20, "def_p90": 0.10, "dribbles_p90": 0.10}
        for axis, w in weights.items():
            pct2 = _act_pct(axis, p_act.get(axis, 0))
            activity_percentiles[axis] = pct2
            activity_score += pct2 * w
        activity_score = round(activity_score)

    league_avg_act = {}
    if all_activity:
        for axis in ["touches_p90", "duels_p90", "passes_p90", "def_p90", "dribbles_p90"]:
            vals = [v[axis] for v in all_activity.values()]
            league_avg_act[axis] = round(sum(vals) / len(vals), 1) if vals else 0

    # 레이더용 5개 지표 (포지션별)
    RADAR_KEYS = {
        "G": ["saves","aer_pct","pass_pct","touches","duel_pct"],
        "D": ["tackles","ints","aer_pct","blocked","pass_pct"],
        "M": ["key_passes","pass_pct","drib_s","tackles","goals"],
        "F": ["goals","shots","drib_s","aer_w","assists"],
    }
    radar_keys = RADAR_KEYS.get(eff_pos, RADAR_KEYS["M"])
    RADAR_LABELS = {
        "goals":"득점","assists":"도움","shots":"슈팅","sot":"유효슈팅",
        "pass_pct":"패스%","key_passes":"키패스","drib_s":"드리블",
        "tackles":"태클","ints":"인터셉트","aer_pct":"공중볼%",
        "blocked":"슈팅차단","saves":"선방","touches":"터치","duel_pct":"듀얼승률%","aer_w":"공중볼",
    }
    radar = [{"label": RADAR_LABELS.get(k, k), "pctile": pctile.get(k, 50)} for k in radar_keys]

    # 최근 5경기 폼
    cur.execute("""
        SELECT e.date_ts,
               CASE WHEN mps.is_home=1 THEN e.away_team_id ELSE e.home_team_id END opp_id,
               mps.goals, mps.assists, mps.rating, mps.result, mps.is_home,
               e.home_score, e.away_score,
               mps.tackles, mps.interceptions, mps.clearances, mps.aerial_won,
               mps.saves, mps.shots_on_target, mps.key_passes
        FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
        WHERE mps.player_id=? AND e.tournament_id=? AND e.date_ts IS NOT NULL
        ORDER BY e.date_ts DESC LIMIT 5
    """, (pid, tid))
    recent_form = []
    for r in cur.fetchall():
        d = _dt.datetime.utcfromtimestamp(r[0])
        hs, aws, is_home = r[7], r[8], r[6]
        if hs is not None and aws is not None:
            my_score, opp_score = (hs, aws) if is_home else (aws, hs)
            calc_result = "W" if my_score > opp_score else ("D" if my_score == opp_score else "L")
        else:
            calc_result = "?"
        recent_form.append({
            "date":       f"{d.year}/{d.month}/{d.day}",
            "opponent":   _ko_name_by_ss_id(str(r[1])) or str(r[1]),
            "is_home":    bool(r[6]),
            "goals":      r[2] or 0,
            "assists":    r[3] or 0,
            "rating":     round(r[4], 1) if r[4] else None,
            "result":     calc_result,
            "score":      f"{r[7]}-{r[8]}",
            "tackles":    r[9] or 0,
            "ints":       r[10] or 0,
            "clears":     r[11] or 0,
            "aer_w":      r[12] or 0,
            "saves":      r[13] or 0,
            "sot":        r[14] or 0,
            "key_passes": r[15] or 0,
        })

    conn.close()
    # pos_label은 위에서 eff_pos(세부 우선) 기준으로 이미 설정됨.
    return jsonify({
        "found":      True,
        "player": {
            "id":       pid,
            "name":     matched,
            "team":     team_name,
            "league":   "K1" if tid == 410 else "K2",
            "pos":      eff_pos,
            "pos_label": pos_label,
            "detail_pos":   detail_grp,
            "detail_label": detail_label,
            "peer_label":   peer_label,
            "height":   height,
            "weight":   weight,
            "height_rank": height_rank,
            "weight_rank": weight_rank,
            "games":    games,
            "mins":     int(mins),
            "goals":    p["goals"] or 0,
            "assists":  p["assists"] or 0,
            "rating":   round(p["rating"], 2) if p["rating"] else None,
            "yellows":  p["yellows"] or 0,
            "reds":     p["reds"] or 0,
        },
        "available_years": available_years,
        "stat_items":  stat_items,
        "radar":       radar,
        "recent_form": recent_form,
        "peer_count":  len(peers),
        # 선수 vs 선수 비교(player_compare.js)용 — 포지션 무관 공통 지표 전체.
        "all_stats":   {k: round(v, 2) for k, v in my.items()},
        "all_pctiles": pctile,
        "activity": {
            "score":       activity_score,
            "values":      {k: round(v, 1) for k, v in p_act.items()} if p_act else {},
            "percentiles": activity_percentiles,
            "league_avg":  league_avg_act,
        },
    })


# ── 공식(K리그) 선수 리포트 ───────────────────────────────────────────────
# kleague_player_match(공식 값 그대로)만으로 계산한다. match_player_stats(SofaScore)와는 섞지 않는다 —
# 태클·드리블·경합 등 정의가 다른 항목이 많고, 출전분도 추가시간 포함(풀타임≈98분)이라 90분 환산 기준이 다르다.
# 기존 /api/player-stat-report 는 변경하지 않는다(롤백 = 이 블록 제거).
_KPM_POS_TO_BROAD = {"GK": "G", "DF": "D", "MF": "M", "FW": "F"}
def _kpm_goal_adjust(cur, where_sql, params):
    """공식 선수 기록의 득점 누락 보정량 {(event_id, 공식 선수ID): 추가할 골 수}.

    공식 playerDetail.goal 은 추가시간 득점 등을 일부 빠뜨린다(공식 API 재호출에도 동일 — 공식 쪽 한계).
    경기 기록(goal_events, 최종 스코어와 일치 검증됨)으로 메우되, 이중 집계를 막기 위해 '경기·팀 단위 부족분' 안에서만:
      부족분 = 팀 스코어 - 그 팀에 인정된 자책골 - 공식 선수 득점 합
      · 부족분이 없으면 보정 없음(공식·경기 기록이 득점자를 다르게 적은 경기에서 이중 집계 방지)
      · 경기 기록이 공식보다 많이 적은 선수들의 차이 합이 부족분 이하일 때만 그 차이를 보정
        (부족분보다 크면 누가 넣었는지 모호 → 건드리지 않는다)
    (2026-11-06) 포털이 선수 상세 기록을 통째로 공개하지 않은 경기(매핑은 있는데 공식 행 0개)는
      그 경기의 공식 골이 0이므로 경기 기록 득점자 골을 그대로 더한다(이중 집계 불가).
    where_sql 은 호출부의 고정 문자열(events 별칭 e 사용), 값은 params 로 바인딩."""
    base = " FROM kleague_player_match k JOIN events e ON e.id = k.event_id WHERE " + where_sql
    rows = cur.execute("SELECT k.event_id, k.is_home, k.player_kid, COALESCE(k.goals, 0)" + base, params).fetchall()
    # 공식 기록이 통째로 없는 종료 경기 — 포털 매핑은 있으나 선수 상세 미공개
    unpublished = {r[0] for r in cur.execute(
        "SELECT e.id FROM events e WHERE " + where_sql + " AND e.home_score IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM kleague_event_map x WHERE x.sofa_event_id = e.id) "
        "AND NOT EXISTS (SELECT 1 FROM kleague_player_match k2 WHERE k2.event_id = e.id)", params)}
    if not rows and not unpublished:
        return {}
    ge = {}
    for eid, kid, n in cur.execute(
            "SELECT g.event_id, mp.player_kid, COUNT(*) FROM goal_events g "
            "JOIN kleague_player_map mp ON mp.sofa_player_id = g.player_id JOIN events e ON e.id = g.event_id "
            "WHERE g.is_own_goal = 0 AND " + where_sql + " GROUP BY g.event_id, mp.player_kid", params):
        ge[(eid, kid)] = n
    og = {(eid, ih): n for eid, ih, n in cur.execute(
        "SELECT g.event_id, g.is_home, COUNT(*) FROM goal_events g JOIN events e ON e.id = g.event_id "
        "WHERE g.is_own_goal = 1 AND " + where_sql + " GROUP BY g.event_id, g.is_home", params)}
    score = {r[0]: (r[1], r[2]) for r in cur.execute(
        "SELECT e.id, e.home_score, e.away_score FROM events e WHERE " + where_sql, params)}
    teams = {}
    for eid, ih, kid, g in rows:
        t = teams.setdefault((eid, ih), {"sum": 0, "gaps": {}})
        t["sum"] += g
        gap = ge.get((eid, kid), 0) - g
        if gap > 0:
            t["gaps"][kid] = gap
    out = {}
    for (eid, ih), t in teams.items():
        sc = score.get(eid)
        if not sc or sc[0] is None or sc[1] is None or not t["gaps"]:
            continue
        deficit = (sc[0] if ih else sc[1]) - og.get((eid, ih), 0) - t["sum"]
        if 0 < sum(t["gaps"].values()) <= deficit:
            for kid, gap in t["gaps"].items():
                out[(eid, kid)] = gap
    for (eid, kid), n in ge.items():
        if eid in unpublished:
            out[(eid, kid)] = n
    return out


_KPM_SUM_COLS = ("goals", "assists", "shots", "shots_on_target", "passes", "passes_acc", "key_passes",
                 "dribbles", "dribbles_won", "tackles", "interceptions", "clearances", "shots_blocked",
                 "aerials", "aerials_won", "duels", "duels_won", "fouls", "fouled", "yellow", "red",
                 "saves", "goals_conceded")
_KPM_POS_GROUPS = {
    "G": [("saves", "선방(90분)", "🧤"), ("aer_pct", "공중볼 장악률(%)", "✈"),
          ("pass_pct", "패스 성공률(%)", "🎯"), ("passes", "패스 시도(90분)", "👟")],
    "D": [("tackles", "태클(90분)", "🛡"), ("ints", "인터셉트(90분)", "✂"), ("clears", "클리어링(90분)", "🥊"),
          ("aer_w", "공중볼 성공(90분)", "✈"), ("aer_pct", "공중볼 장악률(%)", "📊"),
          ("blocked", "슈팅 차단(90분)", "🚫"), ("duel_pct", "듀얼 승률(%)", "⚔"), ("pass_pct", "패스 성공률(%)", "🎯")],
    "M": [("key_passes", "키패스(90분)", "🔑"), ("pass_pct", "패스 성공률(%)", "🎯"), ("assists", "도움(90분)", "🎨"),
          ("drib_s", "드리블 성공(90분)", "💨"), ("tackles", "태클(90분)", "🛡"), ("ints", "인터셉트(90분)", "✂"),
          ("goals", "득점(90분)", "⚽"), ("passes", "패스 시도(90분)", "👟")],
    "F": [("goals", "득점(90분)", "⚽"), ("assists", "도움(90분)", "🎨"), ("shots", "슈팅(90분)", "🎯"),
          ("sot", "유효슈팅(90분)", "🎯"), ("drib_s", "드리블 성공(90분)", "💨"),
          ("drib_pct", "드리블 성공률(%)", "📊"), ("aer_w", "공중볼 성공(90분)", "✈"), ("fouled", "파울 유도(90분)", "🤸")],
}
_KPM_RADAR_KEYS = {
    "G": ["saves", "aer_pct", "pass_pct", "passes", "duel_pct"],
    "D": ["tackles", "ints", "aer_pct", "blocked", "pass_pct"],
    "M": ["key_passes", "pass_pct", "drib_s", "tackles", "goals"],
    "F": ["goals", "shots", "drib_s", "aer_w", "assists"],
}
_KPM_RADAR_LABELS = {
    "goals": "득점", "assists": "도움", "shots": "슈팅", "sot": "유효슈팅", "pass_pct": "패스%", "passes": "패스",
    "key_passes": "키패스", "drib_s": "드리블", "tackles": "태클", "ints": "인터셉트", "aer_pct": "공중볼%",
    "blocked": "슈팅차단", "saves": "선방", "duel_pct": "듀얼승률%", "aer_w": "공중볼",
}


def _kpm_resolve_kid(conn, pid):
    """SofaScore player id → (공식 선수 ID, 방식) 또는 (None, 사유).
    1) kleague_player_map 확정 매핑  2) 같은 이름 후보 중 '같은 경기·같은 홈/원정'에 함께 출전한 비율이 80% 이상
    (SofaScore 쪽 중복 레코드·동명이인 구제)인 후보가 정확히 1명일 때만 채택. 모호하면 포기(오매칭 방지)."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kleague_player_match'").fetchone():
        return None, "no_official_table"
    try:
        r = conn.execute("SELECT player_kid FROM kleague_player_map WHERE sofa_player_id = ? LIMIT 1", (pid,)).fetchone()
    except sqlite3.OperationalError:
        r = None
    if r:
        return r[0], "map"
    prow = conn.execute("SELECT name_ko FROM players WHERE id = ?", (pid,)).fetchone()
    nm = re.sub(r"\(c\)|[\s·.\-]", "", (prow[0] if prow else "") or "")
    if not nm:
        return None, "no_match"
    cands = [x[0] for x in conn.execute(
        "SELECT DISTINCT player_kid FROM kleague_player_match "
        "WHERE REPLACE(REPLACE(REPLACE(player_name, ' ', ''), '·', ''), '.', '') = ?", (nm,))]
    if not cands:
        return None, "no_match"
    # 공식 수집 원장에 있는 경기만 대조(수집 범위 밖 옛 시즌 경기는 분모에서 제외)
    total = conn.execute(
        "SELECT COUNT(DISTINCT m.event_id) FROM match_player_stats m JOIN kleague_player_match_log l ON l.event_id = m.event_id "
        "WHERE m.player_id = ?", (pid,)).fetchone()[0]
    if total < 3:
        return None, "unverifiable"
    ok = []
    for kid in cands:
        # 같은 경기·같은 홈/원정 + 출전분 정합(공식=추가시간 포함이라 SofaScore보다 -3~+25분). 출전이 드문 동명 선수가
        # 주전 선수의 경기와 우연히 겹쳐도 출전분까지 맞지 않으면 탈락한다.
        both, mins_ok = conn.execute(
            "SELECT COUNT(DISTINCT m.event_id), "
            "COUNT(DISTINCT CASE WHEN m.minutes_played IS NOT NULL AND k.minutes - m.minutes_played BETWEEN -3 AND 25 "
            "THEN m.event_id END) "
            "FROM match_player_stats m JOIN kleague_player_match_log l ON l.event_id = m.event_id "
            "JOIN kleague_player_match k ON k.event_id = m.event_id AND k.is_home = m.is_home AND k.player_kid = ? "
            "WHERE m.player_id = ?", (kid, pid)).fetchone()
        if both / total >= 0.8 and mins_ok / total >= 0.8:
            ok.append(kid)
    if len(ok) == 1:
        return ok[0], "name+overlap"
    return None, ("ambiguous" if ok else "no_match")


@app.route("/api/player-stat-report-official")
@cached_response(ttl=3600)
def get_player_stat_report_official():
    """선수 상세 스탯 보고서(공식 K리그 기록 기준) — 비교군·백분위·90분 환산 모두 공식 데이터끼리만 계산."""
    import datetime as _dt
    name = request.args.get("name", "").strip()
    player_id = request.args.get("playerId", type=int)
    year_raw = (request.args.get("year") or "").strip()
    year_all = year_raw == "all"            # 전체(누적): 선수의 가장 최근 시즌 리그 안에서 모든 연도를 합산
    year_arg = int(year_raw) if year_raw.isdigit() else None

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    try:
        if player_id:
            row = cur.execute("SELECT id, name_ko, name FROM players WHERE id = ?", (player_id,)).fetchone()
            pid, matched = (row["id"], row["name_ko"] or row["name"]) if row else (None, None)
        else:
            pid, _t, matched = _find_player(cur, name)
        if not pid:
            return jsonify({"found": False}), 404

        kid, how = _kpm_resolve_kid(conn, pid)
        base = {"found": True, "source": "official", "player": {"id": pid, "name": matched}}
        if kid is None:
            return jsonify({**base, "official": False, "reason": how})

        year_expr = "strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))"
        years = [r[0] for r in cur.execute(
            f"SELECT DISTINCT {year_expr} FROM kleague_player_match k JOIN events e ON e.id = k.event_id "
            "WHERE k.player_kid = ? AND e.tournament_id IN (410, 777) ORDER BY 1", (kid,))]
        if not years:
            return jsonify({**base, "official": False, "reason": "no_games"})
        year = "all" if year_all else (str(year_arg) if year_arg else years[-1])
        if year != "all" and year not in years:
            return jsonify({**base, "official": False, "reason": "no_year", "available_years": years})

        ycond = f"(? = 'all' OR {year_expr} = ?)"          # 값 두 개(year, year)를 바인딩 — 외부 입력은 파라미터로만
        t = cur.execute(
            f"SELECT e.tournament_id FROM kleague_player_match k JOIN events e ON e.id = k.event_id "
            f"WHERE k.player_kid = ? AND e.tournament_id IN (410, 777) AND {ycond} "
            "ORDER BY e.date_ts DESC LIMIT 1", (kid, year, year)).fetchone()
        tid = t[0]
        # '전체' 범위에 실제로 포함된 시즌(해당 리그만) — 화면에 "K1 전체(2026)"처럼 범위를 밝히기 위함
        scope_years = [r[0] for r in cur.execute(
            f"SELECT DISTINCT {year_expr} FROM kleague_player_match k JOIN events e ON e.id = k.event_id "
            "WHERE k.player_kid = ? AND e.tournament_id = ? ORDER BY 1", (kid, tid))] if year == "all" else [year]
        # 득점 보정(공식 goal 누락분) — 본인·비교군 모두 같은 규칙이라 백분위가 공정하다. 규칙·근거는 _kpm_goal_adjust.
        # 매핑 테이블이 없는 DB 에서는 공식 값 그대로.
        has_map = bool(cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kleague_player_map'").fetchone())
        adj = _kpm_goal_adjust(cur, f"e.tournament_id = ? AND {ycond}", (tid, year, year)) if has_map else {}
        adj_add, adj_games = {}, {}
        for (_eid, _kid), _n in adj.items():
            adj_add[_kid] = adj_add.get(_kid, 0) + _n
            adj_games[_kid] = adj_games.get(_kid, 0) + 1
        sums = ", ".join(f"SUM(k.{c}) {c}" for c in _KPM_SUM_COLS)     # 컬럼명은 위 고정 목록 — 외부 입력 없음

        me = cur.execute(
            f"SELECT COUNT(*) games, SUM(k.minutes) mins, SUM(k.xg) xg, AVG(k.point) point, {sums} "
            f"FROM kleague_player_match k JOIN events e ON e.id = k.event_id "
            f"WHERE k.player_kid = ? AND e.tournament_id = ? AND {ycond}", (kid, tid, year, year)).fetchone()
        me = dict(me)
        me["goals"] = (me["goals"] or 0) + adj_add.get(kid, 0)
        pos_row = cur.execute(
            f"SELECT k.position, COUNT(*) c FROM kleague_player_match k JOIN events e ON e.id = k.event_id "
            f"WHERE k.player_kid = ? AND e.tournament_id = ? AND {ycond} AND k.position IS NOT NULL "
            "GROUP BY k.position ORDER BY c DESC LIMIT 1", (kid, tid, year, year)).fetchone()
        pos_raw = pos_row[0] if pos_row else None
        eff_pos = _KPM_POS_TO_BROAD.get(pos_raw, "M")
        pos_label = pos_raw or "?"

        def metrics(r):
            m = r["mins"] or 0
            def v90(c): return (r[c] or 0) / m * 90 if m else 0.0
            def ratio(a, b): return round((r[a] or 0) / r[b] * 100, 1) if r[b] else None   # 분모 0 = 공식 미기록(GK 공중볼 등)
            return {
                "goals": v90("goals"), "assists": v90("assists"), "shots": v90("shots"), "sot": v90("shots_on_target"),
                "pass_pct": ratio("passes_acc", "passes"), "passes": v90("passes"), "key_passes": v90("key_passes"),
                "drib_s": v90("dribbles_won"), "drib_pct": ratio("dribbles_won", "dribbles"),
                "tackles": v90("tackles"), "ints": v90("interceptions"), "clears": v90("clearances"),
                "blocked": v90("shots_blocked"), "aer_w": v90("aerials_won"), "aer_pct": ratio("aerials_won", "aerials"),
                "duel_w": v90("duels_won"), "duel_pct": ratio("duels_won", "duels"),
                "saves": v90("saves"), "fouls": v90("fouls"), "fouled": v90("fouled"),
            }

        my = metrics(me)

        # 비교군: 같은 리그·같은 해·같은 출전 포지션, 공식 출전 270분·5경기 이상 (기존 리포트와 동일 기준)
        peers = {}
        if pos_raw:
            for r in cur.execute(
                f"SELECT k.player_kid, COUNT(*) games, SUM(k.minutes) mins, {sums} "
                f"FROM kleague_player_match k JOIN events e ON e.id = k.event_id "
                f"WHERE e.tournament_id = ? AND {ycond} AND k.position = ? "
                "GROUP BY k.player_kid HAVING mins >= 270 AND games >= 5", (tid, year, year, pos_raw)):
                rr = dict(r)
                rr["goals"] = (rr["goals"] or 0) + adj_add.get(rr["player_kid"], 0)
                peers[rr["player_kid"]] = metrics(rr)

        def percentile(key, val, higher_is_better=True):
            if val is None:
                return None                      # 공식 미기록 지표는 백분위도 없음(0%로 오해 방지)
            vals = [v[key] for v in peers.values() if v[key] is not None]
            if not vals:
                return 50
            below = sum(1 for v in vals if (v < val if higher_is_better else v > val))
            return round(below / len(vals) * 100)

        pctile = {k: percentile(k, my[k]) for k in my}
        pctile["fouls"] = percentile("fouls", my["fouls"], higher_is_better=False)

        stat_items = [{"key": k, "label": lb, "icon": ic, "val": None if my[k] is None else round(my[k], 2),
                       "pctile": pctile.get(k), "peer_cnt": len(peers)} for k, lb, ic in _KPM_POS_GROUPS[eff_pos]]
        radar = [{"label": _KPM_RADAR_LABELS.get(k, k), "pctile": pctile[k]}
                 for k in _KPM_RADAR_KEYS[eff_pos] if pctile.get(k) is not None]

        recent = []
        recent_rows = cur.execute(
            "SELECT e.date_ts, CASE WHEN k.is_home = 1 THEN e.away_team_id ELSE e.home_team_id END opp_id, "
            "k.goals, k.assists, k.point, k.is_home, e.home_score, e.away_score, k.tackles, k.interceptions, "
            "k.clearances, k.aerials_won, k.saves, k.shots_on_target, k.key_passes, k.event_id "
            "FROM kleague_player_match k JOIN events e ON e.id = k.event_id "
            "WHERE k.player_kid = ? AND e.tournament_id = ? AND e.date_ts IS NOT NULL "
            "ORDER BY e.date_ts DESC LIMIT 5", (kid, tid)).fetchall()
        recent_adj = {}
        if has_map and recent_rows:   # 최근 5경기는 연도가 섞일 수 있어 이벤트 id 로 따로 보정
            ids = tuple(r[15] for r in recent_rows)
            recent_adj = _kpm_goal_adjust(cur, "e.id IN (" + ",".join("?" * len(ids)) + ")", ids)
        for r in recent_rows:
            d = _dt.datetime.utcfromtimestamp(r[0])
            hs, aws, is_home = r[6], r[7], r[5]
            if hs is not None and aws is not None:
                a, b = (hs, aws) if is_home else (aws, hs)
                res = "W" if a > b else ("D" if a == b else "L")
            else:
                res = "?"
            recent.append({
                "date": f"{d.year}/{d.month}/{d.day}", "opponent": _ko_name_by_ss_id(str(r[1])) or str(r[1]),
                "is_home": bool(is_home), "goals": (r[2] or 0) + recent_adj.get((r[15], kid), 0), "assists": r[3] or 0,
                "rating": round(r[4], 1) if r[4] else None,        # 공식 playerPoint — SofaScore 평점 아님
                "result": res, "score": f"{r[6]}-{r[7]}", "tackles": r[8] or 0, "ints": r[9] or 0,
                "clears": r[10] or 0, "aer_w": r[11] or 0, "saves": r[12] or 0, "sot": r[13] or 0, "key_passes": r[14] or 0,
            })

        last_team = cur.execute(
            f"SELECT k.team_id FROM kleague_player_match k JOIN events e ON e.id = k.event_id "
            f"WHERE k.player_kid = ? AND e.tournament_id = ? AND {ycond} ORDER BY e.date_ts DESC LIMIT 1",
            (kid, tid, year, year)).fetchone()
        sofa_games = cur.execute(
            f"SELECT COUNT(DISTINCT m.event_id) FROM match_player_stats m JOIN events e ON e.id = m.event_id "
            f"WHERE m.player_id = ? AND e.tournament_id = ? AND {ycond}", (pid, tid, year, year)).fetchone()[0]
        has_xg = me["xg"] is not None

        return jsonify({
            **base,
            "official": True,
            "mapping": {"kid": kid, "method": how},
            "player": {
                "id": pid, "kid": kid, "name": matched,
                "team": (_ko_name_by_ss_id(str(last_team[0])) if last_team else None) or "",
                "league": "K1" if tid == 410 else "K2", "pos": eff_pos, "pos_label": pos_label,
                "peer_label": BROAD_POS_LABELS.get(eff_pos, pos_label),
                "games": me["games"], "mins": int(me["mins"] or 0),
                "goals": me["goals"] or 0, "assists": me["assists"] or 0,
                "rating": round(me["point"], 2) if me["point"] else None,   # 공식 평점(playerPoint)
                "yellows": me["yellow"] or 0, "reds": me["red"] or 0,
                "xg": round(me["xg"], 2) if has_xg else None,               # 2026은 공식 xG 빈 값 → None
            },
            "year": year, "available_years": years, "scope_years": scope_years,
            "coverage": {"official_games": me["games"], "sofa_games": sofa_games},
            # 득점 보정 내역 — 공식 goals 가 경기 기록보다 적었던 경기 수·추가된 골 수(0이면 보정 없음)
            "goals_adjusted": {"added": adj_add.get(kid, 0), "games": adj_games.get(kid, 0)},
            "minutes_basis": "official_incl_stoppage",
            "stat_items": stat_items, "radar": radar, "recent_form": recent, "peer_count": len(peers),
            "all_stats": {k: (None if v is None else round(v, 2)) for k, v in my.items()}, "all_pctiles": pctile,
        })
    finally:
        conn.close()


@app.route("/api/player-analytics")
@cached_response(ttl=1800)
def get_player_analytics():
    """선수 개인 분석 보고서"""
    import datetime as _dt
    player_id = request.args.get("playerId", type=int)
    year      = request.args.get("year")
    if not player_id:
        return jsonify({}), 400

    db_path = DB_PATH
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    # 선수 기본 정보
    cur.execute("""
        SELECT COALESCE(p.name_ko, p.name) nm, p.position pos, p.team_id, p.height, p.preferred_foot
        FROM players p WHERE p.id=?
    """, (player_id,))
    row = cur.fetchone()
    if not row:
        conn.close()
        return jsonify({}), 404

    name, position, team_id, height, preferred_foot = row["nm"], row["pos"], row["team_id"], row["height"], row["preferred_foot"]

    # 팀 한국어명 조회 + 소속 리그 판별 (가장 최근에 뛴 팀 기준)
    cur.execute("""
        SELECT mps.team_id
        FROM match_player_stats mps
        JOIN events e ON mps.event_id = e.id
        WHERE mps.player_id = ? AND e.date_ts IS NOT NULL
        ORDER BY e.date_ts DESC LIMIT 1
    """, (player_id,))
    tid_row = cur.fetchone()
    ss_team_id = tid_row[0] if tid_row else team_id
    team_name = _ko_name_by_ss_id(ss_team_id) or str(ss_team_id)
    league_key, tournament_id = _team_league(ss_team_id)

    year_clause = "AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))=?" if year else ""
    yp = (year,) if year else ()

    # 사용 가능 연도
    cur.execute("""
        SELECT DISTINCT strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) yr
        FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
        WHERE mps.player_id=? AND e.tournament_id=? AND e.date_ts IS NOT NULL
        ORDER BY yr
    """, (player_id, tournament_id))
    available_years = [r[0] for r in cur.fetchall()]

    # 시즌별 집계
    cur.execute("""
        SELECT strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) yr,
               COUNT(*) games, SUM(mps.goals) goals, SUM(mps.assists) assists,
               AVG(mps.rating) rating, SUM(mps.minutes_played) minutes
        FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
        WHERE mps.player_id=? AND e.tournament_id=?
        GROUP BY yr ORDER BY yr
    """, (player_id, tournament_id))
    season_summary = [
        {"year": r[0], "games": r[1], "goals": r[2] or 0, "assists": r[3] or 0,
         "rating": round(r[4], 2) if r[4] else None, "minutes": r[5] or 0}
        for r in cur.fetchall()
    ]

    # 월별 분석
    cur.execute(f"""
        SELECT CAST(strftime('%m', datetime(e.date_ts,'unixepoch','localtime')) AS INTEGER) mn,
               COUNT(*) games, SUM(mps.goals) goals, SUM(mps.assists) assists,
               AVG(mps.rating) rating
        FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
        WHERE mps.player_id=? AND e.tournament_id=? {year_clause}
        GROUP BY mn ORDER BY mn
    """, (player_id, tournament_id) + yp)
    monthly = [
        {"month": r[0], "games": r[1], "goals": r[2] or 0, "assists": r[3] or 0,
         "rating": round(r[4], 2) if r[4] else None}
        for r in cur.fetchall()
    ]

    # 최근 10경기 폼
    cur.execute("""
        SELECT e.date_ts,
               CASE WHEN mps.is_home=1 THEN e.away_team_id ELSE e.home_team_id END opp_id,
               mps.goals, mps.assists, mps.rating, mps.result, mps.is_home,
               e.home_score, e.away_score
        FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
        WHERE mps.player_id=? AND e.tournament_id=? AND e.date_ts IS NOT NULL
        ORDER BY e.date_ts DESC LIMIT 10
    """, (player_id, tournament_id))
    recent_form = []
    for r in cur.fetchall():
        d = _dt.datetime.utcfromtimestamp(r[0])
        opp_name = _ko_name_by_ss_id(str(r[1])) or str(r[1])
        hs2, aws2, is_home2 = r[7], r[8], r[6]
        if hs2 is not None and aws2 is not None:
            my2, opp2 = (hs2, aws2) if is_home2 else (aws2, hs2)
            calc_result2 = "W" if my2 > opp2 else ("D" if my2 == opp2 else "L")
        else:
            calc_result2 = "?"
        recent_form.append({
            "date": f"{d.year}/{d.month}/{d.day}",
            "opponent": opp_name,
            "is_home": bool(r[6]),
            "goals": r[2] or 0,
            "assists": r[3] or 0,
            "rating": round(r[4], 1) if r[4] else None,
            "result": calc_result2,
            "score": f"{r[7]}-{r[8]}" if r[7] is not None else "?"
        })

    # 레이더: 소속 리그 전체 선수 대비 백분위 (5경기 이상, 300분 이상)
    cur.execute(f"""
        SELECT mps.player_id,
               SUM(mps.goals) + SUM(mps.assists)        AS ga,
               SUM(mps.minutes_played)                   AS mins,
               AVG(mps.accurate_passes_pct)              AS pass_pct,
               SUM(mps.tackles) + SUM(mps.interceptions) + SUM(mps.clearances) AS def_acts,
               SUM(mps.shots_on_target)                  AS sot,
               SUM(mps.total_shots)                      AS ts,
               SUM(mps.successful_dribbles)              AS sdr,
               SUM(mps.attempted_dribbles)               AS adr,
               COUNT(*)                                  AS games
        FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
        WHERE e.tournament_id=? {year_clause}
        GROUP BY mps.player_id
        HAVING games >= 5 AND mins >= 300
    """, (tournament_id,) + yp)

    all_stats = {}
    for r in cur.fetchall():
        pid, ga, mins, pass_pct, def_acts, sot, ts, sdr, adr, games = r
        if not mins: continue
        all_stats[pid] = {
            "attack":   (ga or 0) / mins * 90,
            "passing":  pass_pct or 0,
            "defense":  (def_acts or 0) / mins * 90,
            "shooting": ((sot or 0) / ts) * 100 if ts and ts >= 3 else 0,
            "dribble":  ((sdr or 0) / adr) * 100 if adr and adr >= 3 else 0,
        }

    radar = {}
    if player_id in all_stats:
        p_vals = all_stats[player_id]
        n = len(all_stats)
        for axis in ["attack", "passing", "defense", "shooting", "dribble"]:
            vals = [v[axis] for v in all_stats.values()]
            below = sum(1 for v in vals if v < p_vals[axis])
            radar[axis] = round(below / n * 100)
    else:
        radar = {k: 0 for k in ["attack", "passing", "defense", "shooting", "dribble"]}

    # 활동량 지표 (proxy metrics)
    cur.execute(f"""
        SELECT mps.player_id,
               SUM(mps.touches)                                        AS touches,
               SUM(mps.duel_won) + SUM(mps.duel_lost)                 AS duels,
               SUM(mps.total_passes)                                   AS passes,
               SUM(mps.tackles) + SUM(mps.interceptions)              AS def_acts,
               SUM(mps.attempted_dribbles)                             AS dribbles,
               SUM(mps.minutes_played)                                 AS mins,
               COUNT(*)                                                AS games
        FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
        WHERE e.tournament_id=? {year_clause}
        GROUP BY mps.player_id
        HAVING games >= 3 AND mins >= 150
    """, (tournament_id,) + yp)

    all_activity = {}
    for r in cur.fetchall():
        pid2, touches, duels, passes, def_acts2, dribbles, mins2, games2 = r
        if not mins2: continue
        all_activity[pid2] = {
            "touches_p90":  round((touches or 0) / mins2 * 90, 1),
            "duels_p90":    round((duels or 0)   / mins2 * 90, 1),
            "passes_p90":   round((passes or 0)  / mins2 * 90, 1),
            "def_p90":      round((def_acts2 or 0) / mins2 * 90, 1),
            "dribbles_p90": round((dribbles or 0) / mins2 * 90, 1),
        }

    def _activity_pct(axis, val):
        vals = [v[axis] for v in all_activity.values()]
        if not vals: return 0
        below = sum(1 for v in vals if v < val)
        return round(below / len(vals) * 100)

    p_act = all_activity.get(player_id, {})
    activity_score = 0
    activity_percentiles = {}
    if p_act:
        weights = {"touches_p90": 0.35, "duels_p90": 0.25,
                   "passes_p90": 0.20, "def_p90": 0.10, "dribbles_p90": 0.10}
        for axis, w in weights.items():
            pct = _activity_pct(axis, p_act.get(axis, 0))
            activity_percentiles[axis] = pct
            activity_score += pct * w
        activity_score = round(activity_score)

    # 리그 평균 (기준값)
    league_avg_act = {}
    if all_activity:
        for axis in ["touches_p90", "duels_p90", "passes_p90", "def_p90", "dribbles_p90"]:
            vals = [v[axis] for v in all_activity.values()]
            league_avg_act[axis] = round(sum(vals) / len(vals), 1) if vals else 0

    # 경기별 트렌드 (시간 오름차순)
    cur.execute(f"""
        SELECT e.date_ts,
               CASE WHEN mps.is_home=1 THEN e.away_team_id ELSE e.home_team_id END opp_id,
               mps.goals, mps.assists, mps.rating, mps.is_home,
               e.home_score, e.away_score,
               mps.shots_on_target, mps.key_passes,
               mps.tackles + mps.interceptions, mps.saves
        FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
        WHERE mps.player_id=? AND e.tournament_id=? AND e.date_ts IS NOT NULL
              AND mps.minutes_played > 0 {year_clause}
        ORDER BY e.date_ts ASC
    """, (player_id, tournament_id) + yp)
    trend = []
    for r in cur.fetchall():
        d = _dt.datetime.utcfromtimestamp(r[0])
        opp_name = _ko_name_by_ss_id(str(r[1])) or str(r[1])
        hs, aws, is_home = r[6], r[7], r[5]
        if hs is not None and aws is not None:
            my_s, opp_s = (hs, aws) if is_home else (aws, hs)
            res = "W" if my_s > opp_s else ("D" if my_s == opp_s else "L")
            score = f"{my_s}-{opp_s}"
        else:
            res = "?"; score = "?"
        trend.append({
            "date":    f"{d.month}/{d.day}",
            "year":    d.year,
            "opp":     opp_name,
            "result":  res,
            "score":   score,
            "rating":  round(r[4], 2) if r[4] else None,
            "goals":   r[2] or 0,
            "assists": r[3] or 0,
            "sot":     r[8] or 0,
            "kp":      r[9] or 0,
            "def":     r[10] or 0,
            "saves":   r[11] or 0,
        })

    # 전체 집계 (헤더용)
    cur.execute(f"""
        SELECT COUNT(*), SUM(mps.goals), SUM(mps.assists), AVG(mps.rating), SUM(mps.minutes_played),
               SUM(mps.yellow_cards), SUM(mps.red_cards)
        FROM match_player_stats mps JOIN events e ON mps.event_id=e.id
        WHERE mps.player_id=? AND e.tournament_id=? {year_clause}
    """, (player_id, tournament_id) + yp)
    agg = cur.fetchone()
    conn.close()

    return jsonify({
        "info": {
            "name": name,
            "position": position or "?",
            "team": team_name,
            "height": height,
            "preferred_foot": preferred_foot,
            "games":   agg[0] or 0,
            "goals":   agg[1] or 0,
            "assists": agg[2] or 0,
            "rating":  round(agg[3], 2) if agg[3] else None,
            "minutes": agg[4] or 0,
            "yellow_cards": agg[5] or 0,
            "red_cards":    agg[6] or 0,
        },
        "league":          league_key,
        "available_years": available_years,
        "season_summary":  season_summary,
        "monthly":         monthly,
        "recent_form":     recent_form,
        "radar":           radar,
        "activity": {
            "score":        activity_score,
            "values":       p_act,
            "percentiles":  activity_percentiles,
            "league_avg":   league_avg_act,
        },
        "trend": trend,
    })


@app.route("/api/league-dashboard")
@cached_response(ttl=1800)
def get_league_dashboard():
    """K리그 전체 선수 인사이트 대시보드 (league=k1|k2, 기본 k2)"""
    year = request.args.get("year")   # None → 전체
    # 기본 k2 — (구) 같은 이름 함수가 두 번 정의돼 뒤 정의(기본 '전체'→None)가 이겨, 생략 시 400이던 문제 (2026-11-10)
    tournament_id = _league_tid((request.args.get("league") or "k2").strip())
    if tournament_id is None:
        return jsonify({"error": "invalid league"}), 400

    db_path = DB_PATH
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    year_clause = "AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))=?" if year else ""
    yp = (year,) if year else ()

    # 사용 가능 연도
    cur.execute("""
        SELECT DISTINCT strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) yr
        FROM events e WHERE e.tournament_id=? AND e.date_ts IS NOT NULL ORDER BY yr
    """, (tournament_id,))
    available_years = [r[0] for r in cur.fetchall()]

    # ── 랭킹 공통 쿼리 ─────────────────────────────────────────
    base_sql = f"""
        SELECT mps.player_id,
               COALESCE(p.name_ko, mps.player_name, p.name) name,
               mps.position pos,
               mps.team_id,
               COUNT(*)                   games,
               SUM(mps.goals)             goals,
               SUM(mps.assists)           assists,
               AVG(mps.rating)            rating,
               SUM(mps.minutes_played)    minutes,
               SUM(mps.total_shots)       shots,
               SUM(mps.shots_on_target)   sot,
               SUM(mps.key_passes)        key_passes,
               SUM(mps.tackles)           tackles,
               SUM(mps.interceptions)     interceptions,
               SUM(mps.successful_dribbles) dribbles,
               SUM(mps.attempted_dribbles) dribbles_att,
               SUM(mps.duel_won)          duel_won,
               SUM(mps.duel_lost)         duel_lost,
               SUM(mps.yellow_cards)      yellows,
               SUM(mps.red_cards)         reds,
               SUM(mps.saves)             saves
        FROM match_player_stats mps
        JOIN events e ON mps.event_id=e.id
        LEFT JOIN players p ON mps.player_id=p.id
        WHERE e.tournament_id=? {year_clause}
        GROUP BY mps.player_id
        HAVING games >= 3
    """
    cur.execute(base_sql, (tournament_id,) + yp)
    rows = cur.fetchall()

    def row_to_dict(r):
        tid = r["team_id"]
        return {
            "id":       r["player_id"],
            "name":     r["name"] or "?",
            "pos":      r["pos"] or "?",
            "team":     _ko_name_by_ss_id(tid) or str(tid),
            "games":    r["games"],
            "goals":    r["goals"] or 0,
            "assists":  r["assists"] or 0,
            "rating":   round(r["rating"], 2) if r["rating"] else None,
            "minutes":  r["minutes"] or 0,
            "shots":    r["shots"] or 0,
            "sot":      r["sot"] or 0,
            "key_passes": r["key_passes"] or 0,
            "tackles":  r["tackles"] or 0,
            "interceptions": r["interceptions"] or 0,
            "dribbles": r["dribbles"] or 0,
            "dribbles_att": r["dribbles_att"] or 0,
            "duel_won":  r["duel_won"] or 0,
            "duel_lost": r["duel_lost"] or 0,
            "duel_pct":  round((r["duel_won"] or 0) / max((r["duel_won"] or 0) + (r["duel_lost"] or 0), 1) * 100, 1),
            "tackles_p90": round((r["tackles"] or 0) / max(r["minutes"] or 1, 1) * 90, 2),
            "ints_p90":    round((r["interceptions"] or 0) / max(r["minutes"] or 1, 1) * 90, 2),
            "yellows":  r["yellows"] or 0,
            "reds":     r["reds"] or 0,
            "saves":    r["saves"] or 0,
        }

    all_players = [row_to_dict(r) for r in rows]

    # 랭킹 TOP20
    top_scorers  = sorted(all_players, key=lambda x: (-x["goals"],  -(x["assists"]), x["name"]))[:20]
    top_assists  = sorted(all_players, key=lambda x: (-x["assists"], -(x["goals"]),  x["name"]))[:20]
    top_rated    = sorted(
        [p for p in all_players if p["rating"] and p["minutes"] >= 270],
        key=lambda x: -x["rating"]
    )[:20]
    top_dribbles = sorted(
        [p for p in all_players if p["dribbles"] > 0],
        key=lambda x: -x["dribbles"]
    )[:20]
    top_defenders = sorted(
        [p for p in all_players if p["pos"] in ("D", "M") and (p["duel_won"] + p["duel_lost"]) >= 10],
        key=lambda x: (-x["duel_pct"], -(x["tackles_p90"] + x["ints_p90"]))
    )[:20]

    # ── 포지션별 평균 스탯 ─────────────────────────────────────
    pos_map = {"G": "GK", "D": "DF", "M": "MF", "F": "FW"}
    pos_stats = {}
    for p in all_players:
        pos = pos_map.get(p["pos"], "기타")
        if pos == "기타": continue
        if pos not in pos_stats:
            pos_stats[pos] = {"goals":0,"assists":0,"rating_sum":0,"rating_cnt":0,
                              "tackles":0,"dribbles":0,"key_passes":0,"shots":0,"cnt":0}
        s = pos_stats[pos]
        s["cnt"] += 1
        mins = p["minutes"] or 1
        s["goals"]    += p["goals"] / mins * 90
        s["assists"]  += p["assists"] / mins * 90
        s["tackles"]  += p["tackles"] / mins * 90
        s["dribbles"] += p["dribbles"] / mins * 90
        s["key_passes"] += p["key_passes"] / mins * 90
        s["shots"]    += p["shots"] / mins * 90
        if p["rating"]:
            s["rating_sum"] += p["rating"]; s["rating_cnt"] += 1

    position_avg = {}
    for pos, s in pos_stats.items():
        n = s["cnt"] or 1
        position_avg[pos] = {
            "goals":     round(s["goals"]/n, 3),
            "assists":   round(s["assists"]/n, 3),
            "tackles":   round(s["tackles"]/n, 3),
            "dribbles":  round(s["dribbles"]/n, 3),
            "key_passes":round(s["key_passes"]/n, 3),
            "shots":     round(s["shots"]/n, 3),
            "rating":    round(s["rating_sum"]/s["rating_cnt"], 2) if s["rating_cnt"] else None,
            "count":     s["cnt"],
        }

    # ── 팀별 공격력 ────────────────────────────────────────────
    team_stats = {}
    for p in all_players:
        t = p["team"]
        if t not in team_stats:
            team_stats[t] = {"goals":0,"assists":0,"rating_sum":0,"rating_cnt":0,
                             "players":0,"minutes":0}
        s = team_stats[t]
        s["goals"]   += p["goals"]
        s["assists"] += p["assists"]
        s["players"] += 1
        s["minutes"] += p["minutes"]
        if p["rating"]: s["rating_sum"] += p["rating"]; s["rating_cnt"] += 1

    team_attack = [
        {"team": t, "goals": s["goals"], "assists": s["assists"],
         "rating": round(s["rating_sum"]/s["rating_cnt"],2) if s["rating_cnt"] else None,
         "players": s["players"]}
        for t, s in team_stats.items()
    ]
    team_attack.sort(key=lambda x: -x["goals"])

    # ── 월별 리그 트렌드 ───────────────────────────────────────
    cur.execute(f"""
        SELECT CAST(strftime('%m', datetime(e.date_ts,'unixepoch','localtime')) AS INTEGER) mn,
               SUM(mps.goals) goals,
               SUM(mps.assists) assists,
               AVG(mps.rating) rating,
               COUNT(DISTINCT e.id) games
        FROM match_player_stats mps
        JOIN events e ON mps.event_id=e.id
        WHERE e.tournament_id=? {year_clause}
        GROUP BY mn ORDER BY mn
    """, (tournament_id,) + yp)
    monthly_trend = [
        {"month": r[0], "goals": r[1] or 0, "assists": r[2] or 0,
         "rating": round(r[3],2) if r[3] else None, "games": r[4]}
        for r in cur.fetchall()
    ]

    # ── 평점 분포 (히스토그램 버킷) ───────────────────────────
    rating_buckets = {}
    for p in all_players:
        if not p["rating"]: continue
        bucket = f"{int(p['rating']*10)//5 * 5 / 10:.1f}"
        rating_buckets[bucket] = rating_buckets.get(bucket, 0) + 1
    rating_dist = [{"bucket": k, "count": v}
                   for k, v in sorted(rating_buckets.items(), key=lambda x: float(x[0]))]

    conn.close()
    return jsonify({
        "available_years": available_years,
        "top_scorers":     top_scorers,
        "top_assists":     top_assists,
        "top_rated":       top_rated,
        "top_dribbles":    top_dribbles,
        "top_defenders":   top_defenders,
        "position_avg":    position_avg,
        "team_attack":     team_attack,
        "monthly_trend":   monthly_trend,
        "rating_dist":     rating_dist,
    })


@app.route("/api/team-goal-timing")
@cached_response(ttl=3600)
def get_team_goal_timing():
    """팀 득점/실점 시간대·전후반 분석"""
    team_id_str = request.args.get("teamId")
    year        = request.args.get("year")
    team_info   = next((t for t in TEAMS if t["id"] == team_id_str), None)
    if not team_info:
        return jsonify({"error": "team not found"}), 404

    ss_id   = team_info["sofascore_id"]
    db_path = DB_PATH
    conn    = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cur     = conn.cursor()

    # goal_events 테이블 없으면 빈 데이터 반환
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='goal_events'")
    if not cur.fetchone():
        conn.close()
        return jsonify({"ready": False})

    year_clause = ""
    yp = ()
    if year:
        year_clause = "AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))=?"
        yp = (year,)

    # 시간대 구간
    BANDS = [(1,15),(16,30),(31,45),(46,60),(61,75),(76,90),(91,120)]
    BAND_LABELS = ["1-15'","16-30'","31-45'","46-60'","61-75'","76-90'","90+'"]

    def count_goals(for_or_against):
        """for_or_against: 'for' = 득점, 'against' = 실점"""
        if for_or_against == "for":
            team_cond = "g.team_id = ?"
        else:
            # 실점 = 상대팀이 우리 팀 경기에서 넣은 골 (team_id != ss_id)
            team_cond = "g.team_id != ? AND (e.home_team_id=? OR e.away_team_id=?)"

        results = []
        for (s, e_min), label in zip(BANDS, BAND_LABELS):
            if for_or_against == "for":
                cur.execute(f"""
                    SELECT COUNT(*) FROM goal_events g
                    JOIN events e ON g.event_id = e.id
                    WHERE {team_cond}
                      AND (e.home_team_id=? OR e.away_team_id=?)
                      AND (g.minute + COALESCE(g.added_time,0)) >= ?
                      AND (g.minute + COALESCE(g.added_time,0)) <= ?
                      {year_clause}
                """, (ss_id, ss_id, ss_id, s, e_min) + yp)
            else:
                cur.execute(f"""
                    SELECT COUNT(*) FROM goal_events g
                    JOIN events e ON g.event_id = e.id
                    WHERE {team_cond}
                      AND (g.minute + COALESCE(g.added_time,0)) >= ?
                      AND (g.minute + COALESCE(g.added_time,0)) <= ?
                      {year_clause}
                """, (ss_id, ss_id, ss_id, s, e_min) + yp)
            _cr = cur.fetchone()
            results.append({"label": label, "count": _cr[0] if _cr else 0})
        return results

    gf_bands = count_goals("for")
    ga_bands = count_goals("against")

    # 전후반 집계
    def half_sum(bands, half):
        idxs = range(0, 3) if half == 1 else range(3, len(bands))
        return sum(bands[i]["count"] for i in idxs)

    gf_h1 = half_sum(gf_bands, 1)
    gf_h2 = half_sum(gf_bands, 2)
    ga_h1 = half_sum(ga_bands, 1)
    ga_h2 = half_sum(ga_bands, 2)

    # 전체 경기 수 (비율 계산용)
    cur.execute(f"""
        SELECT COUNT(*) FROM events e
        WHERE tournament_id=777 AND (home_team_id=? OR away_team_id=?)
        {year_clause}
    """, (ss_id, ss_id) + yp)
    total_games = cur.fetchone()[0] or 1

    conn.close()
    return jsonify({
        "ready": True,
        "team": team_info["name"],
        "total_games": total_games,
        "gf_bands":  gf_bands,
        "ga_bands":  ga_bands,
        "half": {
            "gf_h1": gf_h1, "gf_h2": gf_h2,
            "ga_h1": ga_h1, "ga_h2": ga_h2,
        }
    })


LEAGUE_TOURNAMENT_ID = {"k1": 410, "k2": 777}
# _league_tid 는 인사이트 섹션에 한 번만 정의(같은 이름 중복 정의 제거, 2026-11-10)


def _heatmap_teams_for_league(tournament_id, league_label=None):
    """히트맵 팀 그리드 — 현 시즌 해당 리그(TEAMS.league) 소속 팀만.
    과거에 강등/승격으로 이 토너먼트에 등장했던 팀은 제외(현재 리그 기준 정리).
    데이터(mps) 보유 팀으로 교차해 빈 팀 노출 방지."""
    conn = sqlite3.connect(DB_PATH)
    # (구) team_id != 7652(수원삼성) 제외 제거 — 수원삼성은 현 2026 K2 정식 팀.
    # 교차 리그 잔재는 아래 TEAMS.league 필터가 처리하므로 데이터 보유 팀만 모으면 충분.
    rows = conn.execute("""
        SELECT DISTINCT mps.team_id
        FROM match_player_stats mps
        JOIN events e ON mps.event_id = e.id
        WHERE e.tournament_id = ?
    """, (tournament_id,)).fetchall()
    conn.close()
    have_data = {r[0] for r in rows}
    result = [
        {"id": t["id"], "sofascore_id": t["sofascore_id"], "name": t["name"],
         "short": t["short"], "emblem": t["emblem"], "primary": t["primary"]}
        for t in TEAMS
        if (league_label is None or t.get("league") == league_label)
        and t["sofascore_id"] in have_data
    ]
    result.sort(key=lambda x: x["name"])
    return result


def _heatmap_players_for_team(team_id, tournament_id):
    conn = sqlite3.connect(DB_PATH)
    # 현재 시즌(_current_season()) 명단만 — 과거 시즌 누적 로스터 제외.
    # games = 현 시즌 히트맵 보유 경기수, HAVING games>0 → 빈 히트맵 선수 제외(일부 백업 GK 등).
    ys, ye = _year_range(_current_season())
    rows = conn.execute("""
        SELECT mps.player_id,
               COALESCE(p.name_ko, NULLIF(mps.player_name,''), p.name) AS name,
               COALESCE(mps.position, p.position) AS pos,
               (SELECT COUNT(DISTINCT hp.event_id)
                  FROM heatmap_points hp JOIN events e2 ON e2.id = hp.event_id
                  WHERE hp.player_id = mps.player_id AND e2.tournament_id = ?
                    AND e2.date_ts >= ? AND e2.date_ts < ?) AS games,
               ROUND(AVG(mps.rating), 2) as avg_rating
        FROM match_player_stats mps
        JOIN events e ON mps.event_id = e.id
        LEFT JOIN players p ON mps.player_id = p.id
        WHERE mps.team_id = ? AND e.tournament_id = ?
          AND e.date_ts >= ? AND e.date_ts < ?
        GROUP BY mps.player_id
        HAVING name IS NOT NULL AND games > 0
        ORDER BY games DESC, name
    """, (tournament_id, ys, ye, team_id, tournament_id, ys, ye)).fetchall()
    conn.close()
    return [{
        "playerId": r[0], "name": r[1], "position": r[2],
        "games": r[3], "avgRating": r[4]
    } for r in rows]


def _heatmap_points_for_player(player_id, team_id, event_id, tournament_id, venue=None, year=None):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    # 년도 필터 — 시즌 혼합 방지 (year=None/"all"이면 전 시즌)
    year_clause, year_params = "", []
    if year and str(year).lower() != "all":
        try:
            ys, ye = _year_range(year)
            year_clause = " AND e.date_ts >= ? AND e.date_ts < ?"
            year_params = [ys, ye]
        except (ValueError, TypeError):
            pass

    # NOTE: 선수 히트맵은 리그 무관(player 중심) — tournament_id로 가두지 않는다.
    # 이적 선수(예: 광주 K1 → 수원 K2)의 과거 시즌이 진입 리그에 막혀 사라지던 문제 정규화.
    if event_id:
        rows = conn.execute("""
            SELECT h.x, h.y
            FROM heatmap_points h
            WHERE h.player_id = ? AND h.event_id = ?
        """, (player_id, event_id)).fetchall()
    elif venue == "home":
        # 홈 경기만 (모드 C: 홈 vs 원정 비교) — is_home로 판정(team_id가 현 소속 고정이라 부정확)
        rows = conn.execute("""
            SELECT h.x, h.y
            FROM heatmap_points h
            JOIN match_player_stats mps ON mps.event_id = h.event_id AND mps.player_id = h.player_id
            JOIN events e ON h.event_id = e.id
            WHERE h.player_id = ? AND mps.is_home = 1
        """ + year_clause, (player_id, *year_params)).fetchall()
    elif venue == "away":
        rows = conn.execute("""
            SELECT h.x, h.y
            FROM heatmap_points h
            JOIN match_player_stats mps ON mps.event_id = h.event_id AND mps.player_id = h.player_id
            JOIN events e ON h.event_id = e.id
            WHERE h.player_id = ? AND mps.is_home = 0
        """ + year_clause, (player_id, *year_params)).fetchall()
    else:
        rows = conn.execute("""
            SELECT h.x, h.y
            FROM heatmap_points h
            LEFT JOIN events e ON h.event_id = e.id
            WHERE h.player_id = ?
        """ + year_clause, (player_id, *year_params)).fetchall()

    points = [{"x": r["x"], "y": r["y"]} for r in rows]

    # 시즌 목록 — 연도별 실제 소속팀(event home/away + is_home로 유도, mps.team_id는 현 소속 고정이라 부정확)
    season_rows = conn.execute("""
        SELECT strftime('%Y', datetime(e.date_ts,'unixepoch')) AS yr,
               CASE WHEN mps.is_home = 1 THEN e.home_team_id ELSE e.away_team_id END AS tid,
               CASE WHEN mps.is_home = 1 THEN e.home_team_name ELSE e.away_team_name END AS tname,
               COUNT(DISTINCT h.event_id) AS cnt
        FROM heatmap_points h
        JOIN match_player_stats mps ON mps.event_id = h.event_id AND mps.player_id = h.player_id
        JOIN events e ON e.id = h.event_id
        WHERE h.player_id = ? AND e.date_ts IS NOT NULL
        GROUP BY yr, tid
    """, (player_id,)).fetchall()
    _short_by_id = {t["sofascore_id"]: t["short"] for t in TEAMS}
    _short_by_name = {t["name"]: t["short"] for t in TEAMS}
    def _season_team(tid, tname):
        if tid in _short_by_id:
            return _short_by_id[tid]
        ko = _ko_team(tid, tname or "")
        if ko in _short_by_name:
            return _short_by_name[ko]
        return ko.split(" ")[0] if ko else (tname or "")
    _yr_best = {}  # yr -> (cnt, tid, tname)  연도별 최다 출전 팀
    for r in season_rows:
        if not r["yr"]:
            continue
        if r["yr"] not in _yr_best or r["cnt"] > _yr_best[r["yr"]][0]:
            _yr_best[r["yr"]] = (r["cnt"], r["tid"], r["tname"])
    seasons = [{"year": yr, "team": _season_team(_yr_best[yr][1], _yr_best[yr][2])}
               for yr in sorted(_yr_best, reverse=True)]

    matches_rows = conn.execute("""
        SELECT DISTINCT e.id, e.home_team_id, e.home_team_name,
               e.away_team_id, e.away_team_name,
               e.home_score, e.away_score, e.date_ts
        FROM heatmap_points h
        JOIN events e ON h.event_id = e.id
        WHERE h.player_id = ? AND e.date_ts IS NOT NULL
    """ + year_clause + """
        ORDER BY e.date_ts DESC
    """, (player_id, *year_params)).fetchall()

    matches = [{
        "id":        r["id"],
        "home":      _ko_team(r["home_team_id"], r["home_team_name"]),
        "away":      _ko_team(r["away_team_id"], r["away_team_name"]),
        "homeScore": r["home_score"],
        "awayScore": r["away_score"],
        "datets":    r["date_ts"],
        "isAway":    r["away_team_id"] == int(team_id),
    } for r in matches_rows]

    # 본인 세부 포지션 — 선택 시즌(year_clause) 내 선발 detail_pos 최빈 그룹.
    # UI 비교 필터에서 기본 선택값으로 사용(추정 아님, formation+slot 유도값).
    det_rows = conn.execute("""
        SELECT l.detail_pos AS dp, COUNT(*) AS c
        FROM match_lineups l
        JOIN events e ON e.id = l.event_id
        WHERE l.player_id = ? AND l.is_starter = 1 AND l.detail_pos IS NOT NULL
    """ + year_clause + """
        GROUP BY l.detail_pos
    """, (player_id, *year_params)).fetchall()
    grp_counts = {}
    for r in det_rows:
        g = _detail_group_for_label(r["dp"])
        if g:
            grp_counts[g] = grp_counts.get(g, 0) + r["c"]
    detail_pos = max(grp_counts, key=grp_counts.get) if grp_counts else None

    conn.close()
    return {"points": points, "matches": matches, "playerId": player_id,
            "seasons": seasons, "detailPos": detail_pos,
            "detailPosLabel": DETAIL_POS_LABELS.get(detail_pos) if detail_pos else None}


@app.route("/api/kleague2/teams")
def get_kleague2_teams():
    """현 시즌 K리그2 팀 목록 (TEAMS.league=K2, 데이터 보유 — 수원삼성 포함)"""
    if not os.path.exists(DB_PATH):
        return jsonify([])
    return jsonify(_heatmap_teams_for_league(LEAGUE_TOURNAMENT_ID["k2"], "K2"))


@app.route("/api/kleague1/teams")
def get_kleague1_teams():
    """히트맵 데이터가 있는 K리그1 팀 목록"""
    if not os.path.exists(DB_PATH):
        return jsonify([])
    return jsonify(_heatmap_teams_for_league(LEAGUE_TOURNAMENT_ID["k1"], "K1"))


@app.route("/api/kleague2/players")
def get_kleague2_players():
    """K리그2 팀별 선수 목록 (player_id + 이름)"""
    team_id = request.args.get("teamId", "").strip()
    if not team_id:
        return jsonify({"error": "teamId required"}), 400
    if not os.path.exists(DB_PATH):
        return jsonify([])
    return jsonify(_heatmap_players_for_team(team_id, LEAGUE_TOURNAMENT_ID["k2"]))


@app.route("/api/kleague1/players")
def get_kleague1_players():
    """K리그1 팀별 선수 목록 (player_id + 이름)"""
    team_id = request.args.get("teamId", "").strip()
    if not team_id:
        return jsonify({"error": "teamId required"}), 400
    if not os.path.exists(DB_PATH):
        return jsonify([])
    return jsonify(_heatmap_players_for_team(team_id, LEAGUE_TOURNAMENT_ID["k1"]))


@app.route("/api/kleague2/heatmap")
def get_kleague2_heatmap():
    """K리그2 선수 ID 기반 히트맵"""
    player_id = request.args.get("playerId", "").strip()
    team_id   = request.args.get("teamId", "").strip()
    event_id  = request.args.get("eventId", "").strip()
    venue     = request.args.get("venue", "").strip().lower()
    venue     = venue if venue in ("home", "away") else None
    year      = request.args.get("year", "").strip() or None
    if not player_id or not team_id:
        return jsonify({"error": "playerId and teamId required"}), 400
    if not os.path.exists(DB_PATH):
        return jsonify({"points": []})
    return jsonify(_heatmap_points_for_player(player_id, team_id, event_id, LEAGUE_TOURNAMENT_ID["k2"], venue, year))


@app.route("/api/kleague1/heatmap")
def get_kleague1_heatmap():
    """K리그1 선수 ID 기반 히트맵"""
    player_id = request.args.get("playerId", "").strip()
    team_id   = request.args.get("teamId", "").strip()
    event_id  = request.args.get("eventId", "").strip()
    venue     = request.args.get("venue", "").strip().lower()
    venue     = venue if venue in ("home", "away") else None
    year      = request.args.get("year", "").strip() or None
    if not player_id or not team_id:
        return jsonify({"error": "playerId and teamId required"}), 400
    if not os.path.exists(DB_PATH):
        return jsonify({"points": []})
    return jsonify(_heatmap_points_for_player(player_id, team_id, event_id, LEAGUE_TOURNAMENT_ID["k1"], venue, year))


# ── 세부 포지션(detail_pos) 분류 ───────────────────────────
# match_lineups.detail_pos는 formation+slot_order로 결정론적 유도됨
# (crawlers/backfill_detail_positions.py). 비교 필터는 G/D/M/F 4분류보다
# 세분된 8그룹으로 풀링한다. FB/WB는 표본 안정성 위해 '측면수비'로 통합.
DETAIL_POS_GROUPS = {
    "GK": ["GK"],
    "CB": ["CB"],
    "FB": ["FB", "WB"],
    "DM": ["DM"],
    "CM": ["CM"],
    "AM": ["AM"],
    "W":  ["W"],
    "ST": ["ST"],
}
DETAIL_POS_LABELS = {
    "GK": "골키퍼", "CB": "센터백", "FB": "풀백·윙백", "DM": "수비형 MF",
    "CM": "중앙 MF", "AM": "공격형 MF", "W": "윙어", "ST": "스트라이커",
}
DETAIL_POS_ORDER = ["GK", "CB", "FB", "DM", "CM", "AM", "W", "ST"]


def _detail_group_for_label(label):
    """저장 라벨(WB 등) → 비교 그룹 토큰(FB 등). 이미 그룹 토큰이면 그대로."""
    if not label:
        return None
    if label in DETAIL_POS_GROUPS:
        return label
    for g, labels in DETAIL_POS_GROUPS.items():
        if label in labels:
            return g
    return None


# 대분류(G/D/M/F) ← 세부 그룹 역매핑 (라벨 그룹 메트릭 세트 선택용)
DETAIL_TO_BROAD = {
    "GK": "G", "CB": "D", "FB": "D",
    "DM": "M", "CM": "M", "AM": "M", "W": "F", "ST": "F",
}
BROAD_POS_LABELS = {"G": "골키퍼", "D": "수비수", "M": "미드필더", "F": "공격수"}


def _player_detail_groups(conn, tournament_id, year_clause="", yp=()):
    """리그·시즌 내 선수별 대표 세부포지션 그룹 {player_id: 그룹토큰}.
    선발 detail_pos 최빈(그룹 합산). 서브 전용(detail 없음) 선수는 미포함 → 호출부에서 대분류 폴백.
    year_clause는 events 별칭 e 기준 ('AND e.date_ts...'), yp는 그 바인딩 파라미터."""
    cur = conn.cursor()
    cur.execute(f"""
        SELECT l.player_id, l.detail_pos, COUNT(*) c
        FROM match_lineups l JOIN events e ON e.id = l.event_id
        WHERE e.tournament_id = ? AND l.detail_pos IS NOT NULL {year_clause}
        GROUP BY l.player_id, l.detail_pos
    """, (tournament_id, *yp))
    agg = {}
    for pid_, dp, c in cur.fetchall():
        g = _detail_group_for_label(dp)
        if not g:
            continue
        d = agg.setdefault(pid_, {})
        d[g] = d.get(g, 0) + c
    return {p: max(gc, key=gc.get) for p, gc in agg.items() if gc}


def _position_heatmap(position, tournament_id, cap=3000, year=None, detail=None):
    """같은 포지션 전 선수의 히트맵 좌표를 풀링 후 균등 샘플.
    절대 개수가 아닌 '밀도 형태'를 비교하므로 cap 샘플로 충분하며 응답을 가볍게 유지.
    detail(그룹 토큰)이 주어지면 match_lineups.detail_pos 기반 세부 포지션으로 풀링,
    아니면 기존 G/D/M/F(mps.position) 풀링."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    year_clause, year_params = "", []
    if year and str(year).lower() != "all":
        try:
            ys, ye = _year_range(year)
            year_clause = " AND e.date_ts >= ? AND e.date_ts < ?"
            year_params = [ys, ye]
        except (ValueError, TypeError):
            pass
    # 원본은 이미 팀상대 정규화(공격=오른쪽) — flip 불필요 (_flip_points 주석 참조)
    detail_labels = DETAIL_POS_GROUPS.get(detail) if detail else None
    if detail_labels:
        # 세부 포지션 풀링 — 선발(detail_pos 보유)만, detail_pos IN (그룹 라벨)
        placeholders = ",".join("?" for _ in detail_labels)
        rows = conn.execute("""
            SELECT h.x AS x, h.y AS y
            FROM heatmap_points h
            JOIN match_lineups l
              ON l.event_id = h.event_id AND l.player_id = h.player_id
            JOIN events e ON e.id = h.event_id
            WHERE e.tournament_id = ?
              AND l.is_starter = 1
              AND l.detail_pos IN (""" + placeholders + ")"
            + year_clause, (tournament_id, *detail_labels, *year_params)).fetchall()
        pool_key = detail
    else:
        rows = conn.execute("""
            SELECT h.x AS x, h.y AS y
            FROM heatmap_points h
            JOIN match_player_stats mps
              ON mps.event_id = h.event_id AND mps.player_id = h.player_id
            JOIN events e ON e.id = h.event_id
            LEFT JOIN players p ON p.id = h.player_id
            WHERE e.tournament_id = ?
              AND COALESCE(mps.position, p.position) = ?
        """ + year_clause, (tournament_id, position, *year_params)).fetchall()
        pool_key = position
    conn.close()

    pts = [{"x": r["x"], "y": r["y"]} for r in rows]

    total = len(pts)
    if total > cap:
        step = total / cap
        pts = [pts[int(i * step)] for i in range(cap)]
    return {"points": pts, "position": pool_key, "detail": detail,
            "label": DETAIL_POS_LABELS.get(detail) if detail else None,
            "total": total, "sampled": len(pts)}


def _position_heatmap_response(league_key):
    # detail(세부 포지션 그룹 토큰) 우선, 없으면 기존 G/D/M/F position
    detail = request.args.get("detail", "").strip().upper() or None
    position = request.args.get("position", "").strip().upper()
    if detail:
        if detail not in DETAIL_POS_GROUPS:
            return jsonify({"error": "detail must be one of " + ",".join(DETAIL_POS_ORDER)}), 400
    elif position not in ("G", "D", "M", "F"):
        return jsonify({"error": "position must be one of G/D/M/F"}), 400
    if not os.path.exists(DB_PATH):
        return jsonify({"points": []})
    year = request.args.get("year", "").strip() or None
    return jsonify(_position_heatmap(position, LEAGUE_TOURNAMENT_ID[league_key],
                                     year=year, detail=detail))


@app.route("/api/heatmap-player-search")
@cached_response(ttl=600)
def heatmap_player_search():
    """히트맵 통합 선수 검색 — K1·K2 전 구단에서 이름으로 바로 조회 (팀 단계 생략용).
    영문명/한글명/mps 표기명 어느 쪽으로 입력해도 매칭."""
    q = request.args.get("q", "").strip()
    if len(q) < 1:
        return jsonify([])
    if not os.path.exists(DB_PATH):
        return jsonify([])
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    like = "%" + q + "%"
    k1, k2 = LEAGUE_TOURNAMENT_ID["k1"], LEAGUE_TOURNAMENT_ID["k2"]
    # 선수당 1줄 — 여러 리그/시즌을 뛴 선수도 중복 노출 안 함.
    # MAX(e.date_ts) 단일 집계로 bare 컬럼(team_id·tournament_id·position)이 '가장 최근 경기' 행에서 채워짐
    # → 검색 결과는 그 선수의 현재(최근) 소속을 가리키고, 리그/시즌은 진입 후 탭·년도 필터로 조회.
    rows = conn.execute("""
        SELECT mps.player_id AS pid, mps.team_id AS tid, e.tournament_id AS tour,
               COALESCE(p.name_ko, NULLIF(mps.player_name,''), p.name) AS name,
               COALESCE(mps.position, p.position) AS pos,
               COUNT(DISTINCT mps.event_id) AS games,
               MAX(e.date_ts) AS last_ts
        FROM match_player_stats mps
        JOIN events e ON e.id = mps.event_id
        LEFT JOIN players p ON p.id = mps.player_id
        WHERE e.tournament_id IN (?, ?)
          AND (mps.player_name LIKE ? OR p.name_ko LIKE ? OR p.name LIKE ?)
        GROUP BY mps.player_id
        HAVING name IS NOT NULL
        ORDER BY games DESC, name
        LIMIT 30
    """, (k1, k2, like, like, like)).fetchall()
    # 결과 선수들의 대표 세부포지션 (검색 결과 칩 표기용)
    pids = [r["pid"] for r in rows]
    detail_by_pid = {}
    if pids:
        ph = ",".join("?" for _ in pids)
        agg = {}
        for pid_, dp, c in conn.execute(f"""
            SELECT player_id, detail_pos, COUNT(*) c FROM match_lineups
            WHERE player_id IN ({ph}) AND detail_pos IS NOT NULL
            GROUP BY player_id, detail_pos
        """, pids).fetchall():
            g = _detail_group_for_label(dp)
            if not g:
                continue
            d = agg.setdefault(pid_, {})
            d[g] = d.get(g, 0) + c
        detail_by_pid = {p: max(gc, key=gc.get) for p, gc in agg.items() if gc}
    conn.close()
    team_map = {t["sofascore_id"]: t for t in TEAMS}
    out = []
    for r in rows:
        t = team_map.get(r["tid"])
        dg = detail_by_pid.get(r["pid"])
        out.append({
            "playerId": r["pid"], "name": r["name"], "position": r["pos"],
            "detailPos": dg, "detailLabel": DETAIL_POS_LABELS.get(dg, "") if dg else "",
            "games": r["games"], "teamId": r["tid"],
            "teamName": (t["name"] if t else ""), "teamShort": (t["short"] if t else ""),
            "league": ("k1" if r["tour"] == k1 else "k2"),
        })
    return jsonify(out)


@app.route("/api/kleague1/position-heatmap")
@cached_response(ttl=3600)
def get_kleague1_position_heatmap():
    """K리그1 포지션(G/D/M/F) 평균 동선 — 비교 오버레이용"""
    return _position_heatmap_response("k1")


@app.route("/api/kleague2/position-heatmap")
@cached_response(ttl=3600)
def get_kleague2_position_heatmap():
    """K리그2 포지션(G/D/M/F) 평균 동선 — 비교 오버레이용"""
    return _position_heatmap_response("k2")


# ── 포지션 인사이트 API ──────────────────────────────────

def _year_date_params(year):
    """year 파라미터를 안전한 SQL 조건절 + 바인딩 파라미터로 변환한다.
    반환: (sql_condition_string, params_tuple)
    - year == "all" -> ("", ())
    - year == "2026" -> ("AND match_date >= ? AND match_date < ?", ("2026-01-01", "2027-01-01"))
    """
    if not year or year == "all":
        return "", ()
    try:
        y = int(year)
    except (ValueError, TypeError):
        return "", ()
    return "AND match_date >= ? AND match_date < ?", (f"{y}-01-01", f"{y+1}-01-01")

def _league_team_filter(league):
    """league('k1'|'k2'|'all') → ('AND m.team_id IN (...)', ()) tuple. all이면 빈 필터."""
    league = (league or "all").lower()
    if league not in ("k1", "k2"):
        return "", ()
    label = "K1" if league == "k1" else "K2"
    ids = [t["sofascore_id"] for t in TEAMS if t.get("league") == label]
    if not ids:
        return "", ()
    placeholders = ",".join("?" * len(ids))
    return f"AND m.team_id IN ({placeholders})", tuple(ids)


# ── TOP 퍼포머 종합 점수 (2026-11-06) ──────────────────────────────────────────
# '골+도움 누적'만으로 줄 세우면 공격수만 상위에 오르므로, 같은 리그·같은 세부 포지션 안에서의 백분위(0~100)를
# 역할별 가중치로 합산한다. 평점(SofaScore 종합 평가)을 35~40% 두어 지표가 못 잡는 기여를 보정.
# 지표는 모두 SofaScore 수집 구간 안에서 90분 환산(골·도움 표시값은 공식 기록이라 따로 취급).
_TP_WEIGHTS = {
    "ST": {"goals90": .30, "xg90": .15, "create": .10, "duel": .10, "rating": .35},
    "W":  {"atk90": .30, "create": .20, "goals90": .10, "duel": .05, "rating": .35},
    "AM": {"atk90": .25, "create": .25, "goals90": .10, "def": .05, "rating": .35},
    "CM": {"create": .20, "def": .15, "pass_acc": .10, "atk90": .10, "duel": .10, "rating": .35},
    "DM": {"def": .25, "duel": .15, "pass_acc": .10, "create": .10, "rating": .40},
    "FB": {"create": .15, "def": .20, "duel": .10, "atk90": .10, "pass_acc": .10, "rating": .35},
    "CB": {"def": .30, "duel": .20, "pass_acc": .15, "rating": .35},
}
_TP_BROAD_TO_DETAIL = {"F": "ST", "M": "CM", "D": "CB"}      # 세부 포지션이 없을 때 대분류로 대체
_TP_MIN_COHORT = 8                                             # 백분위를 낼 최소 비교군 크기
_TP_OFFICIAL_COVER = 0.85                                      # 공식 출전 수가 SofaScore 출전 수의 이 비율 이상일 때만 공식 골·도움 사용
_TP_METRIC_LABEL = {"goals90": "골/90", "xg90": "xG/90", "atk90": "골+도움/90", "create": "창출P", "def": "수비P",
                    "duel": "몸싸움P", "pass_acc": "패스 성공률", "rating": "평점"}


def _tp_metric(row, key):
    """종합 점수용 지표 값(SofaScore 수집 구간 기준). 없으면 None."""
    mins = row.get("mins") or 0
    if key in ("goals90", "xg90", "atk90"):
        if not mins:
            return None
        if key == "goals90":
            return row["goals_sofa"] / mins * 90
        if key == "xg90":
            return row["xg"] / mins * 90
        return (row["goals_sofa"] + row["assists_sofa"]) / mins * 90
    return {"create": row.get("create_score"), "def": row.get("def_score"), "duel": row.get("duel_score"),
            "pass_acc": row.get("pass_acc"), "rating": row.get("rating")}.get(key)


def _tp_apply_scores(rows, keep_pcts=False):
    """각 행에 score(0~100)·score_n·score_group 을 단다. 비교군 = (리그, 세부 포지션) → 8명 미만이면 리그 합산.
    keep_pcts=True 이면 지표별 백분위를 r["_pcts"]에 남긴다(응답 크기 때문에 기본은 끔)."""
    def grp(r):
        return r.get("detail") or _TP_BROAD_TO_DETAIL.get(r.get("pos"), "CM")
    for r in rows:                                             # 세부 포지션 기록이 없는 선수 → 대분류로 추정(포지션 칩 필터에서 빠지지 않게)
        if not r.get("detail"):
            r["detail"] = grp(r)
            r["detail_label"] = DETAIL_POS_LABELS.get(r["detail"], "")
            r["detail_est"] = True
    cohorts = {}
    for r in rows:
        cohorts.setdefault((r.get("league") or "", grp(r)), []).append(r)
        cohorts.setdefault(("*", grp(r)), []).append(r)

    def pct(vals, v):
        less = sum(1 for x in vals if x < v)
        eq = sum(1 for x in vals if x == v)
        return (less + 0.5 * eq) / len(vals) * 100

    cache = {}                                                 # (비교군 키, 지표) → 값 리스트
    for r in rows:
        g = grp(r)
        key = (r.get("league") or "", g)
        pool_key = key if len(cohorts[key]) >= _TP_MIN_COHORT else ("*", g)
        pool = cohorts[pool_key]
        w = _TP_WEIGHTS.get(g)
        r["score"], r["score_n"], r["score_group"] = None, len(pool), None
        if not w or len(pool) < _TP_MIN_COHORT:
            continue
        num = den = 0.0
        for m, wt in w.items():
            v = _tp_metric(r, m)
            if v is None:
                continue
            ck = (pool_key, m)
            if ck not in cache:
                cache[ck] = [x for x in (_tp_metric(o, m) for o in pool) if x is not None]
            if len(cache[ck]) < _TP_MIN_COHORT:
                continue
            pv = pct(cache[ck], v)
            if keep_pcts:
                r.setdefault("_pcts", {})[m] = round(pv, 1)
            num += wt * pv
            den += wt
        if den >= 0.5:                                         # 핵심 지표 절반 이상이 있어야 점수 부여
            r["score"] = round(num / den, 1)
            r["score_group"] = (("" if pool_key[0] == "*" else pool_key[0] + " ") + (DETAIL_POS_LABELS.get(g, g)))


@app.route("/api/insights/top-performers")
@cached_response(ttl=1800)
def insights_top_performers():
    """포지션별 TOP 퍼포머 (최소 3경기 이상, 90분 환산). league=k1|k2|all 필터 지원"""
    year = request.args.get("year") or _current_season()
    league = request.args.get("league", "all")
    all_rows, n_official = _top_performer_rows(year, league)
    return jsonify({
        "all": all_rows,
        "meta": {
            "year": year, "league": league, "official_players": n_official, "players": len(all_rows),
            "min_cohort": _TP_MIN_COHORT, "min_games": 5, "min_minutes": 450,
            "weights": {g: [{"key": k, "label": _TP_METRIC_LABEL[k], "w": w} for k, w in ws.items()] for g, ws in _TP_WEIGHTS.items()},
            "group_labels": {g: DETAIL_POS_LABELS.get(g, g) for g in _TP_WEIGHTS},
        },
    })


def _top_performer_rows(year, league, keep_pcts=False):
    """TOP 퍼포머 행(선수별 90분 환산 지표 + 리그×세부 포지션 백분위 종합 점수) 계산 → (rows, 공식 기록 적용 선수 수).
    keep_pcts=True 이면 각 행에 지표별 백분위 `_pcts`를 남긴다(영입 추천용)."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    date_cond, date_params = _year_date_params(year)
    league_cond, league_params = _league_team_filter(league)

    def pinfo(r):
        return {
            "player_id": r["player_id"],
            "name": r["name_ko"] or r["player_name"] or "",
            "team": _ko_team(r["team_id"], ""),
            "games": r["games"], "mins": r["mins"],
        }

    # ── 통합 리더보드 (포지션 무관) — 단일 표에 역할별 비교 지표를 모두 실어,
    #    프런트의 포지션 칩이 컬럼 세트를 바꿔가며 보여준다 (공격=골/xG, 미드=패스, 수비=태클/인터셉트 등).
    rows = conn.execute(f"""
        SELECT m.player_id, COALESCE(p.name_ko, m.player_name, p.name) as name_ko, m.player_name, m.team_id,
               COUNT(*) as games, SUM(m.minutes_played) as mins,
               SUM(m.goals) as goals, SUM(COALESCE(m.assists,0)) as assists,
               SUM(COALESCE(m.expected_goals,0)) as xg, SUM(COALESCE(m.total_shots,0)) as shots,
               SUM(COALESCE(m.total_passes,0)) as tp, SUM(COALESCE(m.accurate_passes,0)) as ap,
               SUM(COALESCE(m.key_passes,0)) as kp,
               SUM(COALESCE(m.tackles,0)) as tkl, SUM(COALESCE(m.interceptions,0)) as intc,
               SUM(COALESCE(m.clearances,0)) as clr, SUM(COALESCE(m.blocked_shots,0)) as blk,
               SUM(COALESCE(m.ball_recovery,0)) as brc, SUM(COALESCE(m.challenge_lost,0)) as chl,
               SUM(COALESCE(m.aerial_won,0)) as aw, SUM(COALESCE(m.aerial_lost,0)) as al,
               SUM(COALESCE(m.duel_won,0)) as dw, SUM(COALESCE(m.duel_lost,0)) as dl,
               AVG(m.rating) as avg_rating, mp.position as main_pos
        FROM match_player_stats m
        LEFT JOIN players p ON m.player_id=p.id
        LEFT JOIN (
            SELECT player_id, position FROM (
                SELECT player_id, position,
                       ROW_NUMBER() OVER (PARTITION BY player_id ORDER BY COUNT(*) DESC) rn
                FROM match_player_stats
                WHERE minutes_played>0 {date_cond}
                GROUP BY player_id, position
            ) WHERE rn=1
        ) mp ON mp.player_id = m.player_id
        WHERE m.position IN ('F','M','D') AND m.minutes_played>0 {date_cond} {league_cond}
        GROUP BY m.player_id HAVING games>=5 AND mins>=450
        ORDER BY mins DESC LIMIT 600
    """, date_params + date_params + league_params).fetchall()

    # 선수별 대표 세부포지션 그룹 (양 리그·해당 연도) — 통합표 행 필터 세분화용(CB/FB/DM/CM/AM/W/ST)
    _det_clause, _det_params = "", ()
    if year and year != "all":
        try:
            _ys, _ye = _year_range(year)
            _det_clause = "AND e.date_ts >= ? AND e.date_ts < ?"
            _det_params = (_ys, _ye)
        except (ValueError, TypeError):
            pass
    _det_agg = {}
    for pid_, dp, c in conn.execute(f"""
        SELECT l.player_id, l.detail_pos, COUNT(*) c
        FROM match_lineups l JOIN events e ON e.id = l.event_id
        WHERE l.detail_pos IS NOT NULL {_det_clause}
        GROUP BY l.player_id, l.detail_pos
    """, _det_params).fetchall():
        g = _detail_group_for_label(dp)
        if not g:
            continue
        dd = _det_agg.setdefault(pid_, {})
        dd[g] = dd.get(g, 0) + c
    player_detail = {p: max(gc, key=gc.get) for p, gc in _det_agg.items() if gc}

    def serialize_all(r):
        mins  = r["mins"] or 0
        aerial_tot = (r["aw"] or 0) + (r["al"] or 0)
        duel_tot   = (r["dw"] or 0) + (r["dl"] or 0)
        _dg = player_detail.get(r["player_id"])
        return {**pinfo(r),
            "pos": r["main_pos"] or "",
            "detail": _dg or "",
            "detail_label": DETAIL_POS_LABELS.get(_dg, "") if _dg else "",
            "goals": r["goals"] or 0,
            "assists": r["assists"] or 0,
            "attack_pts": (r["goals"] or 0) + (r["assists"] or 0),   # 공격기여 = 골+도움
            "xg": round(r["xg"] or 0, 2),
            "xg_eff": round((r["goals"] or 0) / r["xg"], 2) if (r["xg"] or 0) > 0 else None,
            "xg_diff": round((r["goals"] or 0) - (r["xg"] or 0), 2),   # 결정력 (G−xG)
            "shots": r["shots"] or 0,
            "pass_acc": round((r["ap"] or 0) / r["tp"] * 100, 1) if r["tp"] else None,
            "passes_p90": round((r["tp"] or 0) / mins * 90, 1) if mins else None,
            "key_passes": r["kp"] or 0,
            "tackles_p90": round((r["tkl"] or 0) / mins * 90, 2) if mins else None,
            "interceptions_p90": round((r["intc"] or 0) / mins * 90, 2) if mins else None,
            "clearances_p90": round((r["clr"] or 0) / mins * 90, 2) if mins else None,
            "aerial_pct": round((r["aw"] or 0) / aerial_tot * 100) if aerial_tot else None,
            "duel_pct": round((r["dw"] or 0) / duel_tot * 100) if duel_tot else None,
            # ── 파생 비교 점수 (90분 환산 합성 지표 — 포지션 무관 비교용) ──
            "create_score": round(((r["kp"] or 0) + (r["assists"] or 0) * 2) / mins * 90, 2) if mins else None,   # 창출P: 키패스 + 도움×2
            # 수비P: 순수 수비행동(태클+인터셉트×1.5+클리어+슈팅차단+볼회수×0.5−피드리블). 공중볼/듀얼은 역할의존적이라 제외 → 몸싸움P로 분리.
            #   ball_recovery는 빈도가 높아 ×0.5, challenge_lost(피드리블)는 감점. won_tackle은 커버리지 결함(17%↑ NULL)으로 미사용.
            "def_score": round(((r["tkl"] or 0) + (r["intc"] or 0) * 1.5 + (r["clr"] or 0)
                                 + (r["blk"] or 0) + (r["brc"] or 0) * 0.5 - (r["chl"] or 0)) / mins * 90, 1) if mins else None,
            # 몸싸움P: 지상+공중 듀얼 승(=duel_won, 공중볼 포함) / 90분. 타깃형 공격수의 몸싸움 지배력 표현용.
            "duel_score": round((r["dw"] or 0) / mins * 90, 1) if mins else None,
            "rating": round(r["avg_rating"], 2) if r["avg_rating"] else None,
        }
    all_rows = [serialize_all(r) for r in rows]
    for x in all_rows:                                          # 종합 점수·xG 차이는 SofaScore 수집 구간 기준 값으로 유지
        x["goals_sofa"], x["assists_sofa"] = x["goals"], x["assists"]
    pids = [x["player_id"] for x in all_rows]

    # ① 소속·리그 — 해당 기간 가장 최근에 뛴 팀(GROUP BY 가 임의 행의 team_id 를 집어 이적 선수가 엉뚱한 구단으로 보이던 문제)
    team_league = {t["sofascore_id"]: t.get("league") for t in TEAMS}
    latest = {}
    if pids:
        ph = ",".join("?" * len(pids))                          # 자리표시자만 조립(값은 전부 바인딩)
        for pid_, tid_, md in conn.execute(
                "SELECT player_id, team_id, MAX(match_date) FROM match_player_stats WHERE minutes_played>0 AND player_id IN (" + ph + ") "
                + date_cond + " GROUP BY player_id, team_id", (*pids, *date_params)):
            if pid_ not in latest or (md or "") > latest[pid_][1]:
                latest[pid_] = (tid_, md or "")
    for x in all_rows:
        if x["player_id"] in latest:
            tid_ = latest[x["player_id"]][0]
            x["team"] = _ko_team(tid_, "")
            x["team_id"] = tid_
            x["league"] = team_league.get(tid_) or ""
        else:
            x["league"] = ""

    # ② 골·도움 — 공식 K리그 선수 기록(2025~)이 있으면 그 값(SofaScore 는 일부 선수·최근 라운드에서 어긋남).
    #    정의가 다른 세부 지표(태클·패스 등)는 섞지 않는다. 공식 출전 수가 SofaScore 출전 수의 85% 미만이면 불완전 → SofaScore 값 유지.
    official, n_official = {}, 0
    if pids and year.isdigit() and int(year) >= 2025:   # 공식 선수 기록은 2025~
        try:
            ys, ye = _year_range(year)
            ltid = _league_tid(league)
            tids = [ltid] if ltid else [_LEAGUE_TID_BY_KEY["K1"], _LEAGUE_TID_BY_KEY["K2"]]
            ph = ",".join("?" * len(pids))
            pt = ",".join("?" * len(tids))
            for sid, g_, a_, n_ in conn.execute(
                    "SELECT m.sofa_player_id, SUM(k.goals), SUM(k.assists), COUNT(*) FROM kleague_player_match k "
                    "JOIN kleague_player_map m ON m.player_kid = k.player_kid JOIN events e ON e.id = k.event_id "
                    "WHERE e.date_ts >= ? AND e.date_ts < ? AND e.tournament_id IN (" + pt + ") AND k.minutes > 0 "
                    "AND m.sofa_player_id IN (" + ph + ") GROUP BY m.sofa_player_id", (ys, ye, *tids, *pids)):
                official[sid] = (g_ or 0, a_ or 0, n_ or 0)
            # 공식 선수 기록이 빠뜨린 득점(추가시간 득점 등)은 공식 선수 리포트와 같은 규칙(_kpm_goal_adjust)으로 보정 —
            # 이 앱의 두 화면(TOP 퍼포머·선수 리포트)에서 같은 선수의 골 수가 달라지지 않게 한다.
            adj_pid = {}
            if official:
                cur_ = conn.cursor()
                adj = _kpm_goal_adjust(cur_, "e.date_ts >= ? AND e.date_ts < ? AND e.tournament_id IN (" + pt + ")", (ys, ye, *tids))
                if adj:
                    kid2sofa = {kid: sid for kid, sid in cur_.execute(
                        "SELECT player_kid, sofa_player_id FROM kleague_player_map WHERE sofa_player_id IS NOT NULL")}
                    for (_eid, kid), g_ in adj.items():
                        if kid in kid2sofa:
                            adj_pid[kid2sofa[kid]] = adj_pid.get(kid2sofa[kid], 0) + g_
                for sid, (g_, a_, n_) in list(official.items()):
                    official[sid] = (g_ + adj_pid.get(sid, 0), a_, n_)
        except sqlite3.OperationalError:
            official = {}                                       # 구 DB(공식 테이블 없음) → SofaScore 값 그대로
    for x in all_rows:
        o = official.get(x["player_id"])
        if o and o[2] >= _TP_OFFICIAL_COVER * x["games"]:
            x["games_sofa"] = x["games"]
            x["goals"], x["assists"], x["games"] = o[0], o[1], max(o[2], x["games"])
            x["attack_pts"] = x["goals"] + x["assists"]
            x["src"] = "official"
            n_official += 1
        else:
            x["src"] = "sofa"

    _tp_apply_scores(all_rows, keep_pcts=keep_pcts)
    conn.close()
    return all_rows, n_official


# ── 영입 추천 (2026-11-10) ───────────────────────────────────────────────────
# 팀의 약한 세부 포지션 = 그 포지션 선수들의 TOP 퍼포머 종합 점수(리그×포지션 백분위)를 출전 시간으로 가중한 값이
# 같은 리그 팀들 중 낮은 곳. 그 포지션 안에서 팀이 특히 낮은 지표(평점 제외) 2개를 '보강 포인트'로 삼고,
# 후보 적합도 = 종합 점수 50% + 보강 포인트 지표 백분위 평균 50%. GK는 종합 점수 체계 밖이라 제외.
_RC_GROUPS = ("ST", "W", "AM", "CM", "DM", "FB", "CB")
_RC_NEEDS_MAX = 3
_RC_CANDIDATES = 6


_RC_PLAY_METRICS = ("goals90", "xg90", "atk90", "create", "def", "duel", "pass_acc")   # 평점 제외 — 플레이 행동 지표만

# 골키퍼 종합 점수 (2026-11-11) — 필드 플레이어 TOP 퍼포머 체계 밖이라 따로. 같은 리그 GK(출전 450분+) 중 백분위 가중.
_GK_WEIGHTS = {"save_pct": .35, "saves90": .15, "conceded90": .15, "long_acc": .10, "rating": .25}
_GK_LOWER_BETTER = {"conceded90"}
_GK_LABEL = {"save_pct": "선방률", "saves90": "선방/90", "conceded90": "실점/90", "long_acc": "롱볼 정확도", "rating": "평점"}
# K2 → K1 환산(승강 PO와 같은 리그 이동 팀 측정값): 공격 생산 ×0.68
_RC_K2_ATTACK_FACTOR = _PO_K2_TO_K1["att"] if "_PO_K2_TO_K1" in globals() else 0.68


def _k1_equiv(r, k1_atk):
    """K2 선수의 공격 생산(골+도움/90)을 K1 기준으로 환산(×0.68)해 같은 세부 포지션 K1 선수 중 백분위.
    수비 행동 지표는 리그 간 환산 근거가 없어 하지 않는다. K1 선수·GK·표본 부족이면 None."""
    if r.get("league") != "K2" or r.get("detail") not in _RC_GROUPS:
        return None
    v = _tp_metric(r, "atk90")
    dist = k1_atk.get(r["detail"]) or []
    if v is None or len(dist) < _TP_MIN_COHORT:
        return None
    conv = v * _RC_K2_ATTACK_FACTOR
    less = sum(x < conv for x in dist); eq = sum(x == conv for x in dist)
    return {"atk90": round(v, 2), "atk90_k1": round(conv, 2), "pct_k1": round((less + 0.5 * eq) / len(dist) * 100)}


def _gk_rows(year):
    """시즌 GK 행: 리그(최근 소속팀 기준)·출전·지표·종합 점수(score 0~100)·지표 백분위(_pcts). 10분 캐시."""
    ck = f"gk_rows:{year}"
    hit = _pcache_get(ck)
    if hit is not None:
        return hit
    ys, ye = _year_range(year)
    team_league = {t["sofascore_id"]: t.get("league") for t in TEAMS}
    conn = sqlite3.connect(DB_PATH)
    try:
        agg = conn.execute("""
            SELECT m.player_id, COALESCE(p.name_ko, m.player_name, p.name), COUNT(*), SUM(m.minutes_played),
                   SUM(COALESCE(m.saves,0)), SUM(COALESCE(m.goals_conceded,0)),
                   SUM(COALESCE(m.accurate_long_balls,0)), SUM(COALESCE(m.total_long_balls,0)), AVG(m.rating)
            FROM match_player_stats m JOIN events e ON e.id = m.event_id LEFT JOIN players p ON p.id = m.player_id
            WHERE m.position = 'G' AND m.minutes_played > 0 AND e.tournament_id IN (410, 777)
              AND e.date_ts >= ? AND e.date_ts < ?
            GROUP BY m.player_id HAVING SUM(m.minutes_played) >= 450""", (ys, ye)).fetchall()
        latest = {}
        for pid, tid, md in conn.execute("""SELECT m.player_id, m.team_id, MAX(e.date_ts) FROM match_player_stats m JOIN events e ON e.id = m.event_id
                                            WHERE m.position = 'G' AND m.minutes_played > 0 AND e.date_ts >= ? AND e.date_ts < ?
                                            GROUP BY m.player_id, m.team_id""", (ys, ye)):
            if pid not in latest or md > latest[pid][1]:
                latest[pid] = (tid, md)
    finally:
        conn.close()
    rows = []
    for pid, name, games, mins, sv, gc, la, lt, rt in agg:
        tid = latest.get(pid, (None,))[0]
        rows.append({"player_id": pid, "name": name or "", "games": games, "mins": mins, "team_id": tid,
                     "team": _ko_team(tid, ""), "league": team_league.get(tid) or "", "pos": "G",
                     "detail": "GK", "detail_label": "골키퍼",
                     "m": {"save_pct": sv / (sv + gc) * 100 if (sv + gc) else None, "saves90": sv / mins * 90,
                           "conceded90": gc / mins * 90, "long_acc": la / lt * 100 if lt >= 20 else None,
                           "rating": rt}})
    for r in rows:
        pool = [o for o in rows if o["league"] == r["league"]]
        if len(pool) < _TP_MIN_COHORT:
            pool = rows
        num = den = 0.0
        r["_pcts"] = {}
        for k, w in _GK_WEIGHTS.items():
            v = r["m"][k]
            vals = [o["m"][k] for o in pool if o["m"][k] is not None]
            if v is None or len(vals) < 5:
                continue
            less = sum(x < v for x in vals); eq = sum(x == v for x in vals)
            p = (less + 0.5 * eq) / len(vals) * 100
            if k in _GK_LOWER_BETTER:
                p = 100 - p
            r["_pcts"][k] = round(p, 1)
            num += w * p; den += w
        r["score"] = round(num / den, 1) if den >= 0.5 else None
        r["goals"], r["assists"], r["rating"] = 0, 0, round(rt, 2) if (rt := r["m"]["rating"]) else None
    _pcache_set(ck, rows)
    return rows


def _recruit_by_play(mode, rows, meta, ss, league, scope, max_age, min_mins, player_raw, mv_cap=None, ct_months=None, foot=None):
    """포지션 무관 '플레이 기준' 추천 (2026-11-11).
    백분위는 같은 리그 전체 필드 플레이어 안에서(포지션 무관) — 포지션이 달라도 플레이 성향을 비교할 수 있게.
      style  : 팀 스쿼드(출전 가중)의 지표별 백분위를 같은 리그 팀들과 비교 → 가장 약한 지표 2개 → 그 지표가 강한 선수(포지션 무관)
      similar: 고른 선수와 지표 백분위 프로필이 가장 가까운 선수(RMS 거리 → 유사도 100−거리)
    반환 (dict, err)."""
    import bisect
    dist = {}
    for r in rows:
        for m in _RC_PLAY_METRICS:
            v = _tp_metric(r, m)
            if v is not None:
                dist.setdefault((r.get("league") or "", m), []).append(v)
    for k in dist:
        dist[k].sort()

    def pct(r, m):
        v = _tp_metric(r, m)
        arr = dist.get((r.get("league") or "", m))
        if v is None or not arr or len(arr) < _TP_MIN_COHORT:
            return None
        lo, hi = bisect.bisect_left(arr, v), bisect.bisect_right(arr, v)
        return (lo + hi) / 2 / len(arr) * 100

    def passes(r):
        lg = r.get("league") or ""
        if r.get("team_id") == ss or (r["mins"] or 0) < min_mins:
            return False
        if (scope == "k1" and lg != "K1") or (scope == "k2" and lg != "K2") or (scope == "same" and lg != league):
            return False
        age = meta.get(r["player_id"], {}).get("age")
        return not (max_age and (age is None or age > max_age))

    k1_atk = {}
    for r in rows:
        if r.get("league") == "K1" and (v := _tp_metric(r, "atk90")) is not None:
            k1_atk.setdefault(r.get("detail"), []).append(v)

    def cand(r, **extra):
        mt = meta.get(r["player_id"], {})
        return {"player_id": r["player_id"], "name": r["name"], "team": r.get("team"), "league": r.get("league") or "",
                "pos": r.get("detail_label") or r.get("pos"), "age": mt.get("age"), "nationality": mt.get("nationality"),
                "height": mt.get("height"), "foot": mt.get("foot"), "games": r["games"], "mins": r["mins"],
                "score": r.get("score"), "goals": r.get("goals"), "assists": r.get("assists"),
                "k1_equiv": _k1_equiv(r, k1_atk) if league == "K1" else None, **extra}

    labels = {m: _TP_METRIC_LABEL[m] for m in _RC_PLAY_METRICS}
    if mode == "style":
        team_vals = {}   # team_id -> {m: 출전 가중 평균 백분위}
        for r in rows:
            if r.get("league") != league or not r.get("team_id"):
                continue
            for m in _RC_PLAY_METRICS:
                p = pct(r, m)
                if p is None:
                    continue
                s = team_vals.setdefault(r["team_id"], {}).setdefault(m, [0.0, 0])
                s[0] += p * (r["mins"] or 0); s[1] += r["mins"] or 0
        tv = {t: {m: v[0] / v[1] for m, v in ms.items() if v[1]} for t, ms in team_vals.items()}
        mine = tv.get(ss, {})
        metrics = []
        for m in _RC_PLAY_METRICS:
            if m not in mine:
                continue
            order = sorted((d[m] for d in tv.values() if m in d), reverse=True)
            metrics.append({"key": m, "label": labels[m], "value": round(mine[m]), "rank": order.index(mine[m]) + 1, "n": len(order)})
        ranked = sorted(metrics, key=lambda x: (-(x["rank"] / x["n"]), x["value"]))
        weak = [x for x in ranked if x["rank"] > x["n"] / 2][:2] or ranked[:1]   # 리그 하위 절반만 '약점', 없으면 가장 낮은 1개
        wk = [w["key"] for w in weak]
        cands = []
        for r in rows:
            if not passes(r):
                continue
            ps = {m: pct(r, m) for m in wk}
            if any(v is None for v in ps.values()):
                continue
            fit = 0.7 * sum(ps.values()) / len(ps) + 0.3 * (r.get("score") or 0)
            cands.append(cand(r, fit=round(fit, 1), focus_pcts={m: round(v) for m, v in ps.items()}))
        cands, exc = _mv_cap(cands, lambda c: "kleague", lambda c: c["player_id"], mv_cap)
        cands = _ct_filter(cands, ct_months)
        cands, fx = _foot_filter(cands, foot)
        cands.sort(key=lambda c: -c["fit"])
        return {"team_metrics": metrics, "weak_metrics": weak, "candidates": cands[:10], "pool_size": len(cands),
                "excluded_over_value": exc, "excluded_foot_unknown": fx,
                "metric_labels": labels,
                "notes": ["백분위 = 같은 리그 필드 플레이어 전체(포지션 무관) 중 위치 — 플레이 성향 비교용",
                          "팀 지표 = 스쿼드 선수 백분위의 출전 시간 가중 평균, 같은 리그 팀들과 순위 비교",
                          "적합도 = 약한 지표 2개 백분위 평균 70% + 종합 점수(포지션 내 백분위) 30%",
                          "K2 선수의 백분위는 K2 기준(리그 간 격차 미보정) · 골키퍼 제외"]}, None

    # similar
    try:
        pid = int(player_raw or 0)
    except ValueError:
        return None, "invalid player"
    target = next((r for r in rows if r["player_id"] == pid), None)
    if not target:
        return None, "player not in pool (출전 450분 이상 필드 플레이어만)"
    tp = {m: pct(target, m) for m in _RC_PLAY_METRICS}
    tp = {m: v for m, v in tp.items() if v is not None}
    cands = []
    for r in rows:
        if r["player_id"] == pid or not passes(r):
            continue
        diffs = [(tp[m] - p) ** 2 for m in tp if (p := pct(r, m)) is not None]
        if len(diffs) < max(4, len(tp) - 1):
            continue
        rms = (sum(diffs) / len(diffs)) ** 0.5
        cands.append(cand(r, similarity=round(100 - rms, 1),
                          profile={m: round(pct(r, m)) for m in tp if pct(r, m) is not None}))
    cands, exc = _mv_cap(cands, lambda c: "kleague", lambda c: c["player_id"], mv_cap)
    cands = _ct_filter(cands, ct_months)
    cands, fx = _foot_filter(cands, foot)
    cands.sort(key=lambda c: -c["similarity"])
    return {"target": cand(target, profile={m: round(v) for m, v in tp.items()}), "candidates": cands[:10],
            "pool_size": len(cands), "excluded_over_value": exc, "excluded_foot_unknown": fx, "metric_labels": labels,
            "notes": ["유사도 = 100 − 지표 백분위 차이의 RMS (지표: " + " · ".join(labels[m] for m in tp) + ")",
                      "백분위는 각자 리그 필드 플레이어 전체 기준(포지션 무관) — 같은 스타일이면 포지션이 달라도 나온다",
                      "같은 팀 선수 제외 · K2 선수는 K2 기준"]}, None


# ── Transfermarkt 시장가치 (2026-11-25) — crawlers/import_transfermarkt.py 가 만든 transfermarkt.db ─────────
# 공개 데이터셋(github.com/dcaribou/transfermarkt-datasets, CC0 배포) 1회 적재 — 사이트를 직접 긁지 않음.
# 데이터셋 업데이트 중단(2026-07~)이라 시장가치는 '기준일'과 함께 표시. 연결(tm_map)은 생년월일+이름으로 확실할 때만.
TM_DB_PATH = os.path.join(BASE_DIR, "transfermarkt.db")
TM_FRESH_FROM = "2025-06-01"   # 이보다 오래된 시장가치(데이터셋 최신 2026-06-12 기준 1년+)는 '오래됨' — 표시·필터 제외(2026-11-25 감사)


_TM_FOOT = {"left": "Left", "right": "Right", "both": "Both"}   # 우리 DB 표기(Left/Right/Both)에 맞춤


def _tm_values(pairs):
    """[(league_code, player_id)] → {(code, pid): {market_value, mv_date, mv_peak, contract_until}}. DB 없으면 {}."""
    if not pairs or not os.path.exists(TM_DB_PATH):
        return {}
    out = {}
    try:
        conn = sqlite3.connect(f"file:{TM_DB_PATH}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return {}
    try:
        for code, pid in set(pairs):
            r = conn.execute("""SELECT p.market_value, p.highest_value, p.contract_until,
                                       (SELECT MAX(v.date) FROM tm_valuations v WHERE v.player_id = p.player_id),
                                       p.height, p.foot
                                FROM tm_map m JOIN tm_players p ON p.player_id = m.tm_player_id
                                WHERE m.league_code = ? AND m.player_id = ?""", (code, pid)).fetchone()
            if not r:
                continue
            # 키·주발(2026-11-25) — 신체 정보는 시장가치처럼 낡지 않으므로 오래된 값이어도 쓴다. 표시 보완용.
            phys = {"tm_height": r[4] if r[4] and 140 <= r[4] <= 215 else None,
                    "tm_foot": _TM_FOOT.get((r[5] or "").strip().lower())}
            if not r[0]:                                     # 연결은 됐지만 시장가치 없음
                out[(code, pid)] = {"market_value": None, "mv_peak": r[1], "contract_until": None, "mv_date": r[3], **phys}
            elif not r[3] or r[3] < TM_FRESH_FROM:
                # 데이터셋 바깥 리그로 옮겨 1년 넘게 갱신 안 된 값 — 현재 값처럼 보이지 않게 숨기고 필터에도 안 씀
                out[(code, pid)] = {"market_value": None, "mv_peak": r[1], "contract_until": None, "mv_date": r[3], "mv_stale": True, **phys}
            else:
                out[(code, pid)] = {"market_value": r[0], "mv_peak": r[1], "contract_until": r[2], "mv_date": r[3], **phys}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return out


def _tm_attach(items, code_of, pid_of):
    """후보 dict 리스트에 시장가치 필드를 붙인다(연결 안 된 선수는 None)."""
    vals = _tm_values([(code_of(c), pid_of(c)) for c in items])
    for c in items:
        v = vals.get((code_of(c), pid_of(c))) or {}
        c.update({"market_value": v.get("market_value"), "mv_date": v.get("mv_date"),
                  "mv_peak": v.get("mv_peak"), "contract_until": v.get("contract_until")})
        # 키·주발: 우리 값이 비어 있을 때만 TM 값으로 채움(표시 보완, 점수·필터 미반영) — 출처 phys_src='TM'
        filled = False
        if not c.get("height") and v.get("tm_height"):
            c["height"] = v["tm_height"]; filled = True
        if not c.get("foot") and v.get("tm_foot"):
            c["foot"] = v["tm_foot"]; filled = True
        if filled:
            c["phys_src"] = "TM"
    return items


def _mv_cap(items, code_of, pid_of, cap):
    """시장가치 상한(유로) 필터 — 모든 후보에 시장가치를 붙인 뒤 상한 초과만 뺀다(값 없는 선수는 유지).
    반환 (남은 후보, 제외 수). cap 없으면 붙이기만."""
    _tm_attach(items, code_of, pid_of)
    if not cap:
        return items, 0
    keep = [c for c in items if not (c.get("market_value") and c["market_value"] > cap)]
    return keep, len(items) - len(keep)


def _parse_ct(raw):
    """?contract_within= 개월(6/12/18) → int, 빈 값 = 필터 없음. 잘못된 값은 ValueError."""
    if raw in (None, "", "0"):
        return None
    v = int(raw)
    if v not in (6, 12, 18):
        raise ValueError("contract_within")
    return v


def _ct_filter(items, months):
    """계약 만료일이 오늘~months 개월 안인 후보만(만료일 모르면 제외). 시장가치 필드가 붙은 뒤 호출."""
    if not months:
        return items
    today = datetime.now().date()
    lim = (today + timedelta(days=round(months * 30.5))).isoformat()
    t0 = today.isoformat()
    return [c for c in items if c.get("contract_until") and t0 <= c["contract_until"] <= lim]


def _parse_foot(raw):
    """?foot=left|right → 'Left'|'Right' (우리 DB 표기), 빈 값 = 필터 없음. 잘못된 값은 ValueError."""
    if raw in (None, ""):
        return None
    v = {"left": "Left", "right": "Right"}.get(str(raw).strip().lower())
    if not v:
        raise ValueError("foot")
    return v


def _foot_filter(items, foot):
    """주발 필터 (2026-11-25) — 해당 발 + 양발. 주발 모르는 후보는 제외하고 그 수를 돌려준다. (남은 후보, 모름 제외 수).
    주발은 우리 DB 값, 비어 있으면 Transfermarkt 보완값(_tm_attach) — 시장가치 필드가 붙은 뒤 호출."""
    if not foot:
        return items, 0
    keep = [c for c in items if c.get("foot") in (foot, "Both")]
    unknown = sum(1 for c in items if not c.get("foot"))
    return keep, unknown


def _parse_mv_cap(raw):
    """?max_value= → 유로 정수(0/빈 값 = 제한 없음). 잘못된 값은 ValueError."""
    if raw in (None, "", "0"):
        return None
    v = int(raw)
    if v < 0:
        raise ValueError("negative")
    return v


_TM_NOTE = ("시장가치·계약 만료일 = Transfermarkt 추정치(공개 데이터셋, 2026-06 무렵 기준 — 데이터셋 업데이트 중단, "
            "이후 재계약·이적 미반영). 생년월일·이름으로 확실히 연결된 선수만 표시, 부상 정보 없음")


def _os_squad_inputs(conn, tids):
    """해외 리그 스쿼드 가치 입력 — (공식 최신 순위 [{team_id, name, rank, pts, played, w, d, l, gf, ga}], [(선수 id, 팀 id)])."""
    ph = ",".join("?" * len(tids))          # '?' 자리표시자만
    st = conn.execute(f"""SELECT s.team_id, COALESCE(t.name, s.team_name), s.position, s.points, s.matches,
                                 s.wins, s.draws, s.losses, s.gf, s.ga
                          FROM league_standings s LEFT JOIN teams t ON t.id = s.team_id
                          WHERE s.tournament_id IN ({ph})
                            AND s.season_id = (SELECT MAX(season_id) FROM league_standings WHERE tournament_id IN ({ph}))
                          ORDER BY s.position""", (*tids, *tids)).fetchall()
    teams = [{"team_id": r[0], "name": r[1] or str(r[0]), "rank": r[2], "pts": r[3], "played": r[4],
              "w": r[5], "d": r[6], "l": r[7], "gf": r[8], "ga": r[9]} for r in st]
    tph = ",".join("?" * len(teams)) or "NULL"
    prs = conn.execute(f"SELECT id, team_id FROM players WHERE team_id IN ({tph})", [t["team_id"] for t in teams]).fetchall()
    return teams, prs


def _squad_value_league(code):
    """리그 하나의 스쿼드 가치 표 — code = k1|k2|해외 코드(검증된 값). 반환 (표, 선수 수, 연결 목록, 라벨)."""
    if code in ("k1", "k2"):
        tid = 410 if code == "k1" else 777
        year = _current_season()
        ys, ye = _year_range(year)
        conn = sqlite3.connect(DB_PATH)
        try:
            games = conn.execute("""SELECT home_team_id, away_team_id, home_score, away_score FROM events
                                    WHERE tournament_id=? AND date_ts >= ? AND date_ts < ? AND home_score IS NOT NULL""",
                                 (tid, ys, ye)).fetchall()
            tb = {}
            for h, a, hs, as_ in games:
                for t, gf, ga in ((h, hs, as_), (a, as_, hs)):
                    r = tb.setdefault(t, {"pts": 0, "gf": 0, "ga": 0, "played": 0})
                    r["played"] += 1; r["gf"] += gf; r["ga"] += ga
                    r["pts"] += 3 if gf > ga else 1 if gf == ga else 0
            # K리그 규정: 승점 → 다득점 → 득실차
            order = sorted(tb, key=lambda t: (-tb[t]["pts"], -tb[t]["gf"], -(tb[t]["gf"] - tb[t]["ga"])))
            names = {t["sofascore_id"]: (t.get("short") or t["name"]) for t in TEAMS if t.get("sofascore_id")}
            teams = [{"team_id": t, "name": names.get(t, str(t)), "rank": i + 1, "pts": tb[t]["pts"], "played": tb[t]["played"]}
                     for i, t in enumerate(order)]
            ph = ",".join("?" * len(order)) or "NULL"
            prs = conn.execute(f"SELECT id, team_id FROM players WHERE team_id IN ({ph})", order).fetchall()   # ph 는 '?' 만
        finally:
            conn.close()
        lc, label = "kleague", ("K리그1" if code == "k1" else "K리그2")
    else:
        cfg = LEAGUE_REGISTRY[code]
        with get_league_db(code) as conn:
            teams, prs = _os_squad_inputs(conn, [t["id"] for t in cfg["tournaments"]])
        lc, label = code, cfg["label"]
    vals = _tm_values([(lc, pid) for pid, _t in prs])
    linked = [(tid_, (vals[(lc, pid)] or {}).get("market_value")) for pid, tid_ in prs if (lc, pid) in vals]
    rows = _squad_value_table(teams, linked)
    return rows, len(prs), linked, label


@cached_response(ttl=3600)
def _squad_value_peers():
    """리그 간 팀 평균 스쿼드 가치 — 추정 가능한 팀이 절반 이상인 리그만, 큰 순."""
    out = []
    for code in ["k1", "k2"] + [c for c in _VALID_LEAGUE_CODES if c != "kleague"]:
        try:
            rows, _n, _l, label = _squad_value_league(code)
        except sqlite3.Error:
            continue                                   # DB·순위표 없는 리그
        ok = [r["value"] for r in rows if r["reliable"]]
        if ok and len(ok) * 2 >= len(rows):
            out.append({"league": code, "label": label, "avg_value": round(sum(ok) / len(ok)),
                        "n_teams": len(ok), "n_all": len(rows)})
    return jsonify(sorted(out, key=lambda x: -x["avg_value"]))


@app.route("/api/squad-value")
@cached_response(ttl=3600)
def squad_value():
    """스쿼드 시장가치 vs 성적 (2026-11-25) — K1·K2(?league=k1|k2) 와 해외 리그(?league=<code>) 공통.
    시장가치 = Transfermarkt 추정치(기준일 2025-06 이후 값만), 선수 소속 = 우리 DB 현재 소속."""
    code = (request.args.get("league") or "k1").strip().lower()
    if code not in ("k1", "k2"):
        _cfg, err = _validate_league(code)
        if err:
            return err
        if code == "kleague":
            return jsonify({"error": "use league=k1|k2"}), 400
    rows, n_players, linked, label = _squad_value_league(code)
    have = [r for r in rows if r["over_pts"] is not None]
    pick = lambda r: r and {"name": r["name"], "over_pts": r["over_pts"], "rank": r["rank"], "exp_rank": r["exp_rank"]}
    over = max((r for r in have if r["over_pts"] > 0), key=lambda r: r["over_pts"], default=None)
    under = min((r for r in have if r["over_pts"] < 0), key=lambda r: r["over_pts"], default=None)
    return jsonify({
        "league": code, "label": label, "teams": rows,
        "highlights": {"over": pick(over), "under": pick(under)},
        "fit_r": have[0]["fit_r"] if have else None,
        "peers": _squad_value_peers().get_json(),
        "coverage": {"players": n_players, "linked": len(linked), "valued": sum(1 for _t, v in linked if v)},
        "notes": [_TM_NOTE,
                  "스쿼드 가치 = 우리 DB 현재 소속 선수 중 시장가치가 연결된 선수 합. 값 있는 선수가 15명 미만인 팀은 '추정 불가'로 두고 비교에서 뺌(그런 팀이 절반을 넘으면 리그 전체를 비교하지 않음)",
                  "기대 승점 = 이 리그 안에서 경기당 승점과 스쿼드 가치(로그)의 직선 관계로 계산 — 기대 순위는 그 승점 속도면 실제 순위표의 몇 위인지",
                  "팀 수가 적어(리그당 12~24팀) 참고용 — 상관계수가 낮은 리그는 몸값이 성적을 잘 설명하지 못함"],
    })


def _rc_reason(n):
    """영입 우선순위 이유 한 줄 — 순위·약한 지표 근거 (보강 대상이 아니면 '백업·세대교체')."""
    if n.get("team_score") is None:
        return "이 포지션에 뛴 선수 기록이 없음 — 즉시 보강 필요"
    wm = " · ".join(f"{w['label']} {w['pct']}" for w in (n.get("weak_metrics") or []))
    base = f"리그 {n['rank']}/{n['n_teams']}위 (팀 {n['team_score']} vs 중앙 {n['league_median']})"
    if n.get("is_weak"):
        return base + (f" — 가장 약한 지표: {wm} 백분위" if wm else "")
    return base + " — 상위권이라 급하지 않음, 백업·세대교체 후보" if n["rank"] <= n["n_teams"] / 2 \
        else base + " — 하위권이지만 더 급한 포지션 뒤"


# ── 이적 소식(찌라시·오피셜) (2026-12-05) — crawlers/collect_transfer_news.py 가 만든 transfer_news.db ─────────
# 구글 뉴스 RSS의 제목·언론사·날짜·링크만(본문 없음). 분류는 제목 키워드 규칙이라 '보도 기준' — 화면에 그렇게 표시.
TRANSFER_NEWS_DB = os.path.join(BASE_DIR, "transfer_news.db")
_TN_KINDS = ("official", "rumor", "renewal", "departure", "etc")


_TN_NOTES = ["구글 뉴스 검색 결과의 제목·언론사·날짜·링크만 보여 줍니다(본문은 원문 링크로).",
             "분류(오피셜·루머·재계약·결별)는 제목 표현 기준 — 확정 여부는 구단 발표로 확인하세요.",
             "같은 소식(같은 선수, 또는 제목에 같은 이름이 나오는 기사)은 7일 안이면 한 줄로 묶고 보도한 언론사 수를 표시합니다."]


def _tn_days():
    """?days= (1~90, 기본 30) — 잘못된 값이면 None."""
    try:
        return max(1, min(int(request.args.get("days") or 30), 90))
    except ValueError:
        return None


def _tn_load(slugs, days):
    """transfer_news.db → {slug: [item]} (읽을 때 제목으로 재분류 — 규칙 변경이 저장분에 즉시 반영, 이적 소식 아닌 기사는 빠짐)
    + 최근 수집 시각. DB 없거나 읽기 실패면 None."""
    if not os.path.exists(TRANSFER_NEWS_DB):
        return None
    since = int(time.time()) - days * 86400
    ph = ",".join("?" * len(slugs))
    try:
        conn = sqlite3.connect(f"file:{TRANSFER_NEWS_DB}?mode=ro", uri=True, timeout=10)
        try:
            rows = conn.execute("SELECT team_slug, title, source, url, published_ts, player_id FROM news "
                                "WHERE team_slug IN (" + ph + ") AND published_ts >= ? ORDER BY published_ts DESC",
                                [*slugs, since]).fetchall()
            fetched = conn.execute("SELECT MAX(fetched_ts) FROM news").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    by = {s: [] for s in slugs}
    for slug, title, source, url, ts, pid in rows:
        k, u = _tn.classify(title), _tn.safe_url(url)
        if k in _TN_KINDS and u and len(by[slug]) < 300:
            by[slug].append({"title": title, "source": source, "url": u, "published_ts": ts, "kind": k, "player_id": pid})
    pids = sorted({it["player_id"] for its in by.values() for it in its if it["player_id"]})
    names = {}
    if pids:
        pc = sqlite3.connect(DB_PATH)
        try:
            for i in range(0, len(pids), 500):
                chunk = pids[i:i + 500]
                for pid, nm in pc.execute("SELECT id, COALESCE(NULLIF(name_ko, ''), name) FROM players WHERE id IN ("
                                          + ",".join("?" * len(chunk)) + ")", chunk):
                    names[pid] = nm
        finally:
            pc.close()
    for its in by.values():
        for it in its:
            it["player_name"] = names.get(it["player_id"]) if it["player_id"] else None
    return by, fetched


@app.route("/api/transfer-news")
@cached_response(ttl=1800)
def transfer_news_api():
    slug = (request.args.get("team") or "").strip().lower()
    if slug not in _tn.TEAM_ALIASES:
        return jsonify({"error": "unknown team"}), 404
    days = _tn_days()
    if days is None:
        return jsonify({"error": "invalid days"}), 400
    out = {"team": slug, "days": days, "available": False, "clusters": [], "counts": {k: 0 for k in _TN_KINDS},
           "fetched_ts": None, "notes": _TN_NOTES}
    loaded = _tn_load([slug], days)
    if loaded is None:
        return jsonify(out)
    by, fetched = loaded
    clusters = _tn.cluster(by[slug])
    for c in clusters:
        out["counts"][c["lead"]["kind"]] += 1
    out.update(available=True, clusters=clusters[:80], fetched_ts=fetched)
    return jsonify(out)


@app.route("/api/transfer-news-feed")
@cached_response(ttl=1800)
def transfer_news_feed_api():
    """리그 전체 이적 소식판 — 팀별로 묶은 뒤, 같은 기사가 든 다른 팀 묶음은 한 줄로 합침(teams = 관련 팀 전부)."""
    league = (request.args.get("league") or "all").strip().lower()
    if league not in ("all", "k1", "k2"):
        return jsonify({"error": "invalid league"}), 400
    days = _tn_days()
    if days is None:
        return jsonify({"error": "invalid days"}), 400
    meta = {t["id"]: t for t in TEAMS if t["id"] in _tn.TEAM_ALIASES and t.get("league") in ("K1", "K2")}
    slugs = [s for s in _tn.TEAM_ALIASES if s in meta and (league == "all" or meta[s]["league"].lower() == league)]
    out = {"league": league, "days": days, "available": False, "clusters": [], "counts": {k: 0 for k in _TN_KINDS},
           "teams": [{"id": s, "short": meta[s]["short"], "league": meta[s]["league"], "emblem": meta[s]["emblem"], "n": 0}
                     for s in slugs],
           "fetched_ts": None, "notes": _TN_NOTES}
    loaded = _tn_load(slugs, days) if slugs else None
    if loaded is None:
        return jsonify(out)
    by, fetched = loaded
    merged = []          # [{lead, more, teams, _urls}]
    for slug in slugs:
        for c in _tn.cluster(by[slug]):
            urls = {x["url"] for x in [c["lead"], *c["more"]]}
            hit = next((m for m in merged if m["_urls"] & urls and m["lead"]["kind"] == c["lead"]["kind"]), None)
            if hit:
                hit["teams"].append(slug)
                seen = hit["_urls"]
                hit["more"].extend(x for x in [c["lead"], *c["more"]] if x["url"] not in seen and x["url"] != hit["lead"]["url"])
                hit["_urls"] |= urls
            else:
                merged.append({**c, "teams": [slug], "_urls": urls})
    for m in merged:
        del m["_urls"]
        m["n_sources"] = len({x.get("source") for x in [m["lead"], *m["more"]] if x.get("source")}) or 1
        out["counts"][m["lead"]["kind"]] += 1
    n_by = {}
    for m in merged:
        for s in m["teams"]:
            n_by[s] = n_by.get(s, 0) + 1
    for t in out["teams"]:
        t["n"] = n_by.get(t["id"], 0)
    merged.sort(key=lambda m: -(m["lead"].get("published_ts") or 0))
    out.update(available=True, clusters=merged[:300], fetched_ts=fetched)
    return jsonify(out)


@app.route("/api/team-recruit")
@cached_response(ttl=1800)
def team_recruit():
    """팀별 영입 추천: 약한 포지션·지표 진단 + K1·K2 후보(리그·나이·출전 필터)."""
    slug = (request.args.get("team") or "").strip().lower()
    info = next((t for t in TEAMS if t["id"] == slug), None)
    if not info or info.get("league") not in ("K1", "K2"):
        return jsonify({"error": "unknown team"}), 404
    year = request.args.get("year") or _current_season()
    if not (year.isdigit() and len(year) == 4):
        return jsonify({"error": "invalid year"}), 400
    scope = (request.args.get("scope") or "all").lower()
    if scope not in ("all", "k1", "k2", "same"):
        return jsonify({"error": "invalid scope"}), 400
    try:
        max_age = int(request.args.get("max_age")) if request.args.get("max_age") else None
        min_mins = int(request.args.get("min_minutes") or 900)
        mv_cap = _parse_mv_cap(request.args.get("max_value"))
        ct_months = _parse_ct(request.args.get("contract_within"))
        foot_f = _parse_foot(request.args.get("foot"))   # 아래 meta 루프의 foot 와 이름 분리
    except ValueError:
        return jsonify({"error": "invalid filter"}), 400
    min_mins = max(450, min(min_mins, 3000))
    mode = (request.args.get("mode") or "position").lower()
    if mode not in ("position", "style", "similar"):
        return jsonify({"error": "invalid mode"}), 400
    ss, league = info["sofascore_id"], info["league"]

    ck = f"tp_rows_pcts:{year}"
    rows = _pcache_get(ck)
    if rows is None:
        rows, _n = _top_performer_rows(year, "all", keep_pcts=True)
        _pcache_set(ck, rows)
    scored = [r for r in rows if r.get("score") is not None and r.get("detail") in _RC_GROUPS]
    gk_rows = [r for r in _gk_rows(year) if r.get("score") is not None] if mode == "position" else []

    # 나이·국적·신체 (players 마스터)
    pids = [r["player_id"] for r in scored] + [r["player_id"] for r in gk_rows]
    meta = {}
    if pids:
        conn = sqlite3.connect(DB_PATH)
        try:
            ph = ",".join("?" * len(pids))   # 자리표시자만 조립, 값은 바인딩
            for pid, dob, nat, h, foot in conn.execute(
                    "SELECT id, dob, nationality, height, preferred_foot FROM players WHERE id IN (" + ph + ")", pids):
                age = None
                try:
                    if dob:
                        age = int((time.time() - float(dob)) / (365.25 * 86400))
                except (TypeError, ValueError):
                    age = None
                meta[pid] = {"age": age, "nationality": nat, "height": h, "foot": foot}
        finally:
            conn.close()

    squad = [{"player_id": r["player_id"], "name": r["name"], "pos": r.get("detail_label") or r.get("pos"), "mins": r["mins"]}
             for r in sorted((r for r in scored if r.get("team_id") == ss), key=lambda r: -(r["mins"] or 0))]
    if mode in ("style", "similar"):
        out, err = _recruit_by_play(mode, scored, meta, ss, league, scope, max_age, min_mins, request.args.get("player"), mv_cap, ct_months, foot_f)
        if err:
            return jsonify({"error": err}), 400
        out.update({"team": {"slug": slug, "name": info.get("short") or info.get("name"), "league": league, "primary": info.get("primary")},
                    "year": year, "mode": mode, "squad": squad,
                    "filters": {"scope": scope, "max_age": max_age, "min_minutes": min_mins, "max_value": mv_cap,
                                "contract_within": ct_months, "foot": foot_f}})
        out.setdefault("notes", []).append(_TM_NOTE)
        return jsonify(out)

    # 포지션 보강은 GK도 판단 — 필드 플레이어 TOP 퍼포머 점수와 같은 형식(score·_pcts)의 GK 점수를 합류
    scored = scored + gk_rows
    groups = _RC_GROUPS + ("GK",)
    k1_atk = {}   # 세부 포지션별 K1 골+도움/90 분포 — K2 후보의 'K1 환산' 백분위용
    for r in scored:
        if r.get("league") == "K1" and r.get("detail") in _RC_GROUPS and (v := _tp_metric(r, "atk90")) is not None:
            k1_atk.setdefault(r["detail"], []).append(v)

    # 팀×포지션 강도 (같은 리그) — 출전 시간 가중 평균 종합 점수
    strength = {}
    for r in scored:
        if r.get("league") != league or not r.get("team_id"):
            continue
        k = (r["team_id"], r["detail"])
        s = strength.setdefault(k, [0.0, 0])
        s[0] += r["score"] * (r["mins"] or 0); s[1] += r["mins"] or 0
    league_teams = {t["sofascore_id"] for t in TEAMS if t.get("league") == league and t.get("sofascore_id")}

    needs = []
    for g in groups:
        vals = {tid: s[0] / s[1] for (tid, gg), s in strength.items() if gg == g and s[1] and tid in league_teams}
        mine = vals.get(ss)
        order = sorted(vals.values(), reverse=True)
        rank = (order.index(mine) + 1) if mine is not None else None
        needs.append({"group": g, "label": "골키퍼" if g == "GK" else DETAIL_POS_LABELS.get(g, g),
                      "team_score": round(mine, 1) if mine is not None else None,
                      "league_median": round(sorted(vals.values())[len(vals) // 2], 1) if vals else None,
                      "rank": rank, "n_teams": len(vals)})
    # 리그 팀 절반 이상이 기록을 가진 포지션만 판단 (세부 포지션 기록이 드문 그룹 — 예: AM·DM — 은 '선수 없음'으로 오판하지 않게)
    needs = [n for n in needs if n["n_teams"] >= max(3, len(league_teams) // 2)]
    # 우선순위: 해당 포지션 선수 없음(None) → 순위 낮은 순. 리그 하위 절반만, 없으면 가장 약한 2개
    needs.sort(key=lambda n: (n["team_score"] is not None, -(n["rank"] or 0) / max(n["n_teams"], 1)))
    weak = [n for n in needs if n["team_score"] is None or (n["rank"] and n["rank"] > n["n_teams"] / 2)]
    picked = (weak or needs[:2])[:_RC_NEEDS_MAX]
    # 2026-12-04: 전 포지션 추천 — 모든 포지션에 우선순위(1 = 가장 약함)·보강 여부·이유를 붙이고 후보도 계산.
    # 'needs' 는 우선순위 순 전 포지션, 보강 대상(기존 picked)은 is_weak=True 로 구분.
    picked_g = {n["group"] for n in picked}
    for i, n in enumerate(needs):
        n["priority"] = i + 1
        n["is_weak"] = n["group"] in picked_g

    ss_slug = {t["sofascore_id"]: t["id"] for t in TEAMS if t.get("sofascore_id")}
    for n in needs:
        g = n["group"]
        mine_rows = [r for r in scored if r.get("team_id") == ss and r["detail"] == g]
        tot = sum(r["mins"] or 0 for r in mine_rows)
        weights, labels = (_GK_WEIGHTS, _GK_LABEL) if g == "GK" else (_TP_WEIGHTS[g], _TP_METRIC_LABEL)
        metric_keys = [m for m in weights if m != "rating"]
        wm = []
        for m in metric_keys:
            num = sum((r.get("_pcts") or {}).get(m, 0) * (r["mins"] or 0) for r in mine_rows if m in (r.get("_pcts") or {}))
            den = sum(r["mins"] or 0 for r in mine_rows if m in (r.get("_pcts") or {}))
            if den:
                wm.append({"key": m, "label": labels[m], "pct": round(num / den)})
        wm.sort(key=lambda x: x["pct"])
        focus = [w["key"] for w in wm[:2]]
        n["weak_metrics"] = wm[:2]
        n["current"] = [{"player_id": r["player_id"], "name": r["name"], "mins": r["mins"], "score": r["score"],
                         "share": round((r["mins"] or 0) / tot * 100) if tot else None}
                        for r in sorted(mine_rows, key=lambda r: -(r["mins"] or 0))[:4]]
        cands = []
        for r in scored:
            if r["detail"] != g or r.get("team_id") == ss or (r["mins"] or 0) < min_mins:
                continue
            lg = r.get("league") or ""
            if (scope == "k1" and lg != "K1") or (scope == "k2" and lg != "K2") or (scope == "same" and lg != league):
                continue
            mt = meta.get(r["player_id"], {})
            if max_age and (mt.get("age") is None or mt["age"] > max_age):
                continue
            pc = r.get("_pcts") or {}
            fv = [pc[m] for m in focus if m in pc]
            fit = 0.5 * r["score"] + 0.5 * (sum(fv) / len(fv) if fv else r["score"])
            cands.append({
                "player_id": r["player_id"], "name": r["name"], "team": r.get("team"),
                "team_slug": ss_slug.get(r.get("team_id")), "league": lg,
                "age": mt.get("age"), "nationality": mt.get("nationality"), "height": mt.get("height"), "foot": mt.get("foot"),
                "games": r["games"], "mins": r["mins"], "score": r["score"], "fit": round(fit, 1),
                "focus_pcts": {m: round(pc[m]) for m in focus if m in pc},
                "goals": r.get("goals"), "assists": r.get("assists"), "rating": r.get("rating"),
                "detail_est": bool(r.get("detail_est")),
                "k1_equiv": _k1_equiv(r, k1_atk) if league == "K1" else None,
            })
        cands, n["excluded_over_value"] = _mv_cap(cands, lambda c: "kleague", lambda c: c["player_id"], mv_cap)
        cands = _ct_filter(cands, ct_months)
        cands, n["excluded_foot_unknown"] = _foot_filter(cands, foot_f)
        cands.sort(key=lambda c: -c["fit"])
        n["candidates"] = cands[:_RC_CANDIDATES]
        n["pool_size"] = len(cands)
        n["reason"] = _rc_reason(n)

    return jsonify({
        "team": {"slug": slug, "name": info.get("short") or info.get("name"), "league": league, "primary": info.get("primary")},
        "year": year, "mode": "position", "squad": squad,
        "filters": {"scope": scope, "max_age": max_age, "min_minutes": min_mins, "max_value": mv_cap,
                    "contract_within": ct_months, "foot": foot_f},
        "needs": needs, "all_groups": needs,
        "metric_labels": _TP_METRIC_LABEL, "group_labels": {g: DETAIL_POS_LABELS.get(g, g) for g in _RC_GROUPS},
        "notes": [
            "종합 점수 = 같은 리그·같은 세부 포지션 선수 중 백분위(0~100)를 역할별 가중치로 합산 — 선수 탭 TOP 퍼포머와 같은 기준",
            "후보 적합도 = 종합 점수 50% + 이 팀이 그 포지션에서 약한 지표 2개의 백분위 50%",
            f"영입 우선순위 = 선수 기록 없는 포지션 → 리그 내 순위가 낮은 포지션 순. 리그 하위 절반(최대 {_RC_NEEDS_MAX}개)을 '보강'으로 펼쳐 보여 주고, 나머지는 백업·세대교체용으로 접어 둠",
            "백분위는 선수가 뛴 리그 안에서 계산 — K1 팀 추천의 K2 후보는 'K1 환산'(골+도움/90 ×0.68 → K1 같은 포지션 백분위)을 함께 표시. 수비 지표는 환산 근거가 없어 미보정",
            "골키퍼 점수 = 같은 리그 GK 중 백분위: 선방률 35 · 평점 25 · 선방/90 15 · 실점/90(낮을수록) 15 · 롱볼 정확도 10",
            _TM_NOTE,
        ],
    })


# ── 해외 후보 영입 추천 (2026-11-12) ───────────────────────────────────────────
# API-Football 시즌 누적 기록(player_stats)만 사용 — xG·몸값·경기별 데이터 없음. 평점은 출처가 달라 점수에서 제외(참고 표시만).
# 점수 = 같은 리그·같은 포지션(G/D/M/F) 선수 중 90분 환산 지표 백분위의 가중 합. 리그 수준 보정은 '추정 계수'(검증 전) —
# 보정 전 백분위(raw)와 보정 후(adj)를 항상 같이 낸다.
_OS_LEAGUE_FACTOR = {1: 1.0, 2: 0.85, 3: 0.75}    # 티어별 추정 보정 (K리그 영입 후보 기준 — 근거 미검증)
_OS_BRA_FACTOR = {1: 0.90, 2: 0.80, 3: 0.70}       # 브라질은 같은 티어 유럽보다 한 단계 낮게 가정
_OS_FACTOR_BY_CODE = {"jleague1": 0.85, "jleague2": 0.75}   # 일본은 티어와 별도 추정(J1 ≈ 유럽 2부, J2 ≈ 유럽 3부) — 근거 미검증


def _os_league_factor(code, tier):
    """해외 리그 수준 추정 계수(참고용). 리그 개별 값 → 브라질 표 → 유럽 티어 표 순."""
    if code in _OS_FACTOR_BY_CODE:
        return _OS_FACTOR_BY_CODE[code]
    # 'brasileirao'(1부)·'brasileirob'·'brasileiroc' 공통 접두어 = 'brasileir' (이전 'brasileiro' 판별은 1부를 놓쳐 유럽 1.0 이 적용됐음)
    return (_OS_BRA_FACTOR if code.startswith("brasileir") else _OS_LEAGUE_FACTOR).get(tier, 0.7)
_OS_GROUP_POS = {"ST": "F", "W": "F", "AM": "M", "CM": "M", "DM": "M", "FB": "D", "CB": "D", "GK": "G"}
_OS_METRICS = {"goals90": "골/90", "assists90": "도움/90", "sot90": "유효슈팅/90", "kp90": "키패스/90",
               "dribble90": "드리블성공/90", "def90": "태클+인터셉트/90", "pass_acc": "패스 성공률(%)",
               "save90": "선방/90", "conceded90": "실점/90", "save_pct": "선방률(%)"}
_OS_WEIGHTS = {
    "F": {"goals90": 0.35, "assists90": 0.2, "sot90": 0.2, "kp90": 0.15, "dribble90": 0.1},
    "M": {"goals90": 0.15, "assists90": 0.2, "kp90": 0.25, "def90": 0.2, "dribble90": 0.1, "pass_acc": 0.1},
    "D": {"def90": 0.4, "pass_acc": 0.2, "kp90": 0.15, "assists90": 0.1, "goals90": 0.05, "dribble90": 0.1},
    "G": {"save_pct": 0.45, "save90": 0.2, "conceded90": 0.35},
}
# 세부 포지션(K리그 8그룹과 동일) — 라인업 grid 로 라벨링(crawlers/collect_apifootball_lineups.py). 가진 지표(API-Football)만으로 역할별 가중.
_OS_DETAIL_WEIGHTS = {
    "GK": {"save_pct": 0.45, "save90": 0.2, "conceded90": 0.35},
    "CB": {"def90": 0.5, "pass_acc": 0.3, "goals90": 0.1, "kp90": 0.1},
    "FB": {"def90": 0.3, "kp90": 0.25, "assists90": 0.15, "dribble90": 0.15, "pass_acc": 0.15},
    "DM": {"def90": 0.45, "pass_acc": 0.3, "kp90": 0.15, "dribble90": 0.1},
    "CM": {"kp90": 0.25, "def90": 0.2, "assists90": 0.15, "pass_acc": 0.15, "goals90": 0.15, "dribble90": 0.1},
    "AM": {"kp90": 0.3, "assists90": 0.25, "goals90": 0.2, "dribble90": 0.15, "sot90": 0.1},
    "W":  {"dribble90": 0.25, "kp90": 0.25, "assists90": 0.2, "goals90": 0.2, "sot90": 0.1},
    "ST": {"goals90": 0.45, "sot90": 0.25, "assists90": 0.1, "kp90": 0.1, "dribble90": 0.1},
}
_OS_WEIGHTS.update(_OS_DETAIL_WEIGHTS)
_OS_LOWER_BETTER = {"conceded90"}
_OS_MIN_COHORT = 20
_OS_MIN_COHORT_DETAIL = 12     # 세부 포지션은 표본이 작아 리그 비교군이 이보다 작으면 같은 티어 리그끼리 합쳐 백분위 계산
_OS_MIN_STARTS = 3             # 세부 포지션 라벨 = 선발 3회 이상 + 최빈 포지션 비중 50% 이상
_OS_MIN_SHARE = 0.5


def _overseas_rows(min_minutes):
    """해외 리그 DB 전체 → 선수 행 리스트(90분 환산 지표 포함). 읽기 전용 연결.
    10분 메모이즈(_PRED_CACHE — 캐시 세대 바뀌면 비워짐). 호출부가 행에 pcts·raw·adj 를 대입하므로 행은 복사본으로 준다."""
    key = ("overseas_rows", min_minutes)
    hit = _pcache_get(key)
    if hit is None:
        hit = _overseas_rows_uncached(min_minutes)
        _pcache_set(key, hit)
    return [dict(r) for r in hit]


def _os_rows_league_ok(code):
    """해외 후보 표본에 넣을 리그 — K리그·순위표만 제공 리그(선수 기록 부실: 브라질 3부 등)는 제외.
    단 지난 시즌 선수 기록을 지정한 리그(recruit_stats_season, 예: J2 2025)는 포함."""
    cfg = LEAGUE_REGISTRY.get(code) or {}
    return code != "kleague" and bool(cfg) and (not cfg.get("standings_only") or bool(cfg.get("recruit_stats_season")))


def _os_stats_season(code):
    """해외 후보에 쓰는 선수 기록 시즌(DB season_id) — 지정값(recruit_stats_season) 또는 현재 시즌(season_ids 최신)."""
    cfg = LEAGUE_REGISTRY.get(code) or {}
    if cfg.get("recruit_stats_season"):
        return cfg["recruit_stats_season"]
    sids = cfg.get("season_ids") or {}
    return sids[max(sids)] if sids else None


def _overseas_rows_uncached(min_minutes):
    rows = []
    for code, cfg in LEAGUE_REGISTRY.items():
        if not _os_rows_league_ok(code):
            continue
        path = _league_db_path(code)
        if not os.path.exists(path):
            continue
        tier = cfg.get("tier", 1)
        factor = _os_league_factor(code, tier)
        tids = [t["id"] for t in cfg["tournaments"]]
        ph = ",".join("?" * len(tids))
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        except sqlite3.Error:
            continue
        try:
            # 시즌 초반 리그(유럽 2026/27은 아직 10여 경기)는 고정 900분이면 표본이 거의 없어, 그 리그 최다 출전 시간의 50%로 하향
            # 소속 팀 리그 순위(현실성 필터용) — league_standings 최신 시즌, 5경기 미만이면 순위 무의미라 제외
            ranks = {}
            try:
                srows = conn.execute("SELECT tournament_id, season_id, team_id, position, matches FROM league_standings "
                                     "WHERE tournament_id IN (" + ph + ") AND matches > 0", tids).fetchall()
                latest = {}
                for tid_, sea_, *_r in srows:
                    latest[tid_] = max(latest.get(tid_, 0), sea_ or 0)
                n_by_t = {}
                for tid_, sea_, *_r in srows:
                    if (sea_ or 0) == latest[tid_]:
                        n_by_t[tid_] = n_by_t.get(tid_, 0) + 1
                for tid_, sea_, team_id_, pos_, mt_ in srows:
                    if (sea_ or 0) == latest[tid_] and pos_ and (mt_ or 0) >= 5:
                        ranks[team_id_] = (pos_, n_by_t[tid_])
            except sqlite3.Error:
                ranks = {}
            # 세부 포지션 라벨(라인업 grid 기반) — 선수별 최빈 포지션, 라벨 수집 전 리그는 빈 dict
            detail_by_pid = {}
            try:
                tmp = {}
                for pid_, dp, n_ in conn.execute("SELECT player_id, detail_pos, COUNT(*) FROM match_lineups "
                                                 "WHERE is_starter=1 AND detail_pos IS NOT NULL GROUP BY player_id, detail_pos"):
                    g_ = _detail_group_for_label(dp)
                    if g_:
                        tmp.setdefault(pid_, {})[g_] = tmp.setdefault(pid_, {}).get(g_, 0) + n_
                for pid_, cnt_ in tmp.items():
                    tot_ = sum(cnt_.values())
                    g_, top_ = max(cnt_.items(), key=lambda kv: kv[1])
                    if tot_ >= _OS_MIN_STARTS and top_ / tot_ >= _OS_MIN_SHARE:
                        detail_by_pid[pid_] = (g_, tot_)
            except sqlite3.Error:
                detail_by_pid = {}
            # 선발 경기의 팀 포메이션(grid 줄별 인원으로 복원, overseas_formation.py) — 사실 표시용, 점수 미반영.
            # 선수 기록과 같은 시즌 경기만(events.season_id) — 시즌이 바뀌어도 지난 시즌 소속팀 경기가 섞이지 않게
            try:
                form_by_pid = _os_player_formations(conn.execute(
                    "SELECT ml.event_id, ml.is_home, ml.player_id, ml.formation_slot FROM match_lineups ml "
                    "JOIN events e ON e.id = ml.event_id "
                    "WHERE ml.is_starter=1 AND ml.formation_slot IS NOT NULL AND e.season_id = ?", (_os_stats_season(code),)))
            except sqlite3.Error:
                form_by_pid = {}
            stats_season = _os_stats_season(code)
            lm = (conn.execute("SELECT MAX(minutes_played) FROM player_stats WHERE tournament_id IN (" + ph + ") AND season_id = ?",
                               (*tids, stats_season)).fetchone() or [0])[0] or 0
            thr = min(min_minutes, max(450, int(lm * 0.5)))
            q = ("SELECT p.id, p.name, p.position, p.height, p.birth_date, p.nationality, t.name, p.team_id, ps.appearances, ps.minutes_played, ps.rating, "
                 "ps.goals, ps.assists, ps.shots_on_target, ps.key_passes, ps.successful_dribbles, ps.tackles, ps.interceptions, "
                 "ps.accurate_passes_pct, ps.total_passes, ps.saves, ps.goals_conceded "
                 "FROM player_stats ps JOIN players p ON p.id = ps.player_id LEFT JOIN teams t ON t.id = p.team_id "
                 "WHERE ps.tournament_id IN (" + ph + ") AND ps.season_id = ? AND COALESCE(ps.minutes_played,0) >= ?")   # ph 는 '?' 자리표시자만, 값은 바인딩
            season_lbl = cfg.get("recruit_stats_label")      # 지난 시즌 기록이면 화면에 표시(예: J2 '2025 시즌 기록')
            for (pid, name, pos, h, bd, nat, team, team_id, apps, mins, rating, g, a, sot, kp, dr, tk, ic, pacc, tp,
                 sv, gc) in conn.execute(q, (*tids, stats_season, thr)):
                if pos not in ("G", "D", "M", "F"):
                    continue
                n90 = mins / 90.0
                age = None
                try:
                    if bd:
                        y, mo, d = (int(x) for x in str(bd)[:10].split("-"))
                        age = int((time.time() - time.mktime((y, mo, d, 0, 0, 0, 0, 0, -1))) / (365.25 * 86400))
                except (ValueError, OverflowError):
                    age = None
                m = {"goals90": (g or 0) / n90, "assists90": (a or 0) / n90, "sot90": (sot or 0) / n90, "kp90": (kp or 0) / n90,
                     "dribble90": (dr or 0) / n90, "def90": ((tk or 0) + (ic or 0)) / n90,
                     "pass_acc": pacc if (pacc is not None and (tp or 0) >= 200) else None}
                if pos == "G":
                    m.update({"save90": (sv or 0) / n90, "conceded90": (gc or 0) / n90,
                              "save_pct": (sv / (sv + gc) * 100) if ((sv or 0) + (gc or 0)) >= 20 else None})
                rows.append({"id": f"{code}:{pid}", "name": name or "", "team": team or "", "league_code": code,
                             "league": cfg["label"], "country": cfg.get("country"), "tier": tier, "factor": factor,
                             "pos": pos, "age": age, "height": h, "nationality": nat, "apps": apps or 0, "mins": mins,
                             "rating": rating, "goals": g or 0, "assists": a or 0, "m": m,
                             "detail": "GK" if pos == "G" else (detail_by_pid.get(pid) or (None, 0))[0],
                             "starts": (detail_by_pid.get(pid) or (None, 0))[1],
                             "team_rank": (ranks.get(team_id) or (None, None))[0], "team_n": (ranks.get(team_id) or (None, None))[1],
                             "season_label": season_lbl,
                             "formation_main": (form_by_pid.get(pid) or {}).get("main"),
                             "fam_starts": (form_by_pid.get(pid) or {}).get("fam") or {}})
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    return rows


@app.route("/api/overseas-recruit")
@cached_response(ttl=1800)
def overseas_recruit():
    """해외 후보 영입 추천 — 세부 포지션(GK·CB·FB·DM·CM·AM·W·ST, 라인업 grid 라벨) 또는 대분류(G/D/M/F) 기준 상위 후보.
    해외 DB 데이터 있는 리그만 대상. 세부 라벨이 아직 없으면 대분류로 폴백."""
    pos_in = (request.args.get("pos") or "").upper()
    detail = pos_in if pos_in in DETAIL_POS_GROUPS else None
    pos = DETAIL_TO_BROAD[detail] if detail else pos_in
    if pos not in ("G", "D", "M", "F"):
        return jsonify({"error": "invalid pos"}), 400
    try:
        min_mins = max(450, min(int(request.args.get("min_minutes") or 900), 3000))
        max_age = int(request.args.get("max_age")) if request.args.get("max_age") else None
        tier = int(request.args.get("tier")) if request.args.get("tier") else None
        limit = max(1, min(int(request.args.get("limit") or 10), 30))
        mv_cap = _parse_mv_cap(request.args.get("max_value"))
        ct_months = _parse_ct(request.args.get("contract_within"))
        foot = _parse_foot(request.args.get("foot"))
    except ValueError:
        return jsonify({"error": "invalid filter"}), 400
    realistic = request.args.get("realistic", "1") != "0"     # 기본 ON — 상위권 구단 주전 제외
    # 우리 팀 주 포메이션(선택) — K1·K2 팀 slug 만 인정, 그 외 값은 무시
    team_formation = None
    team_slug = request.args.get("team") or ""
    team_info = next((t for t in TEAMS if t["id"] == team_slug and t.get("league") in ("K1", "K2")), None)
    if team_info and team_info.get("sofascore_id") and os.path.exists(DB_PATH):
        main_f = _brief_formations(team_info["sofascore_id"], 410 if team_info["league"] == "K1" else 777,
                                   _current_season())["main"]
        if main_f and _formation_family(main_f["formation"]):
            team_formation = {**main_f, "family": _formation_family(main_f["formation"])}
    team_fam = team_formation["family"] if team_formation else None

    all_rows = _overseas_rows(min_mins)
    fallback = False
    if detail and not any(r["detail"] for r in all_rows if r["pos"] != "G"):
        detail, fallback = None, True      # 라인업 라벨 수집 전 — 대분류로 폴백
    unlabeled = 0
    if detail:
        rows = [r for r in all_rows if r["detail"] == detail]
        unlabeled = sum(1 for r in all_rows if r["pos"] == pos and r["detail"] is None)
    else:
        rows = [r for r in all_rows if r["pos"] == pos]
    weights = _OS_WEIGHTS[detail or pos]
    focus = [m for m in (request.args.get("focus") or "").split(",") if m in weights][:3]
    by_lg = {}
    for r in rows:
        by_lg.setdefault(r["league_code"], []).append(r)
    cohorts = {}
    min_c = _OS_MIN_COHORT
    if detail:
        # 세부 포지션은 리그 안 표본이 작다 → 비교군이 작은 리그는 같은 티어 리그끼리 합쳐 백분위 계산
        min_c = _OS_MIN_COHORT_DETAIL
        for lg, pool in by_lg.items():
            key = lg if len(pool) >= min_c else f"_tier{pool[0]['tier']}"
            cohorts.setdefault(key, []).extend(pool)
    else:
        cohorts = by_lg
    import bisect
    for lg, pool in cohorts.items():
        dist = {k: sorted(o["m"][k] for o in pool if o["m"].get(k) is not None) for k in weights}
        for r in pool:
            num = den = 0.0
            r["pcts"] = {}
            for k, w in weights.items():
                v, arr = r["m"].get(k), dist[k]
                if v is None or len(arr) < min_c:
                    continue
                p = (bisect.bisect_left(arr, v) + bisect.bisect_right(arr, v)) / 2 / len(arr) * 100
                if k in _OS_LOWER_BETTER:
                    p = 100 - p
                r["pcts"][k] = p
                num += w * p
                den += w
            r["raw"] = num / den if den >= 0.5 else None
    cands = [r for r in rows if r.get("raw") is not None and (tier is None or r["tier"] == tier)
             and (not max_age or (r["age"] is not None and r["age"] <= max_age))]
    # 현실성: 1·2부에서 소속 팀이 순위 상위 1/3이면 K리그가 영입하기 어려운 선수로 보고 제외(몸값·계약 데이터가 없어 순위로 근사)
    excluded_top = 0
    if realistic:
        keep = []
        for r in cands:
            if r["tier"] <= 2 and r.get("team_rank") and r["team_rank"] <= -(-r["team_n"] // 3):
                excluded_top += 1
            else:
                keep.append(r)
        cands = keep
    cands, excluded_mv = _mv_cap(cands, lambda c: c["league_code"], lambda c: int(str(c["id"]).split(":")[-1]), mv_cap)
    cands = _ct_filter(cands, ct_months)
    cands, excluded_foot = _foot_filter(cands, foot)
    for r in cands:
        fv = [r["pcts"][k] for k in focus if k in r["pcts"]]
        base = 0.5 * r["raw"] + 0.5 * (sum(fv) / len(fv)) if fv else r["raw"]
        r["adj"] = base * r["factor"]
    cands.sort(key=lambda r: -r["adj"])
    return jsonify({
        "pos": detail or pos, "detail": detail, "detail_label": DETAIL_POS_LABELS.get(detail) if detail else None,
        "pool_size": len(cands), "leagues": sorted({r["league_code"] for r in rows}), "unlabeled": unlabeled,
        "metric_labels": {k: _OS_METRICS[k] for k in weights},
        "filters": {"min_minutes": min_mins, "max_age": max_age, "tier": tier, "focus": focus, "realistic": realistic,
                    "max_value": mv_cap, "contract_within": ct_months, "foot": foot},
        "excluded_top_clubs": excluded_top,
        "excluded_over_value": excluded_mv,
        "excluded_foot_unknown": excluded_foot,
        "team_formation": team_formation,
        "candidates": [{
            "id": r["id"], "name": r["name"], "team": r["team"], "league": r["league"], "league_code": r["league_code"],
            "country": r["country"], "tier": r["tier"], "age": r["age"], "height": r["height"], "nationality": r["nationality"],
            "foot": r.get("foot"), "phys_src": r.get("phys_src"),
            "detail": r.get("detail"), "starts": r.get("starts"),
            "apps": r["apps"], "mins": r["mins"], "goals": r["goals"], "assists": r["assists"],
            "team_rank": r.get("team_rank"), "team_n": r.get("team_n"),
            "season_label": r.get("season_label"),
            "market_value": r.get("market_value"), "mv_date": r.get("mv_date"), "mv_peak": r.get("mv_peak"),
            "contract_until": r.get("contract_until"),
            "formation_main": r.get("formation_main"), "fam_starts": r.get("fam_starts") or {},
            "fam_match": ({"n": (r.get("fam_starts") or {}).get(team_fam, 0), "tot": sum((r.get("fam_starts") or {}).values()),
                           "family": team_fam} if team_fam and r.get("fam_starts") else None),
            "raw": round(r["raw"], 1), "adj": round(r["adj"], 1), "factor": r["factor"],
            "pcts": {k: round(v) for k, v in r["pcts"].items()},
            "stats": {k: (round(v, 2) if v is not None else None) for k, v in r["m"].items() if k in weights},
        } for r in cands[:limit]],
        "notes": [
            (f"포지션 = {DETAIL_POS_LABELS[detail]} — 경기 라인업(포메이션+grid)으로 라벨링한 선발 포지션(선발 {_OS_MIN_STARTS}회 이상·최빈 포지션 {int(_OS_MIN_SHARE * 100)}% 이상). "
             f"라벨 없는 같은 대분류 선수 {unlabeled}명은 제외"
             if detail else
             ("세부 포지션 라벨이 아직 없어 대분류(G/D/M/F)로 조회 — 센터백·풀백, 윙어·스트라이커가 섞임" if fallback
              else "대분류(G/D/M/F) 기준 조회 — 센터백·풀백 등 세부 포지션이 섞임")),
            ("점수(raw) = 같은 리그·같은 세부 포지션 선수 중 90분 환산 지표 백분위의 가중 합(비교군 12명 미만 리그는 같은 티어 리그끼리 합산)"
             if detail else "점수(raw) = 같은 리그·같은 포지션(G/D/M/F) 선수 중 90분 환산 지표 백분위의 가중 합 — 리그 내 위치"),
            "보정(adj) = raw × 리그 수준 계수(1부 1.0 · 2부 0.85 · 3부 0.75, 브라질은 한 단계 낮게, 일본 J1 0.85 · J2 0.75) — 추정치이며 K리그 이적 실적으로 검증되지 않음. 참고용",
            "포메이션 = 선발로 나선 경기의 팀 포메이션(라인업 grid로 복원) — 사실 표시만, 점수·순위에 반영하지 않음. 3백 = 수비 줄 3·5명, 4백 = 4명",
            _TM_NOTE,
            "API-Football 시즌 누적 기록 기반 — xG·몸값·걷어내기·제공권·크로스 없음. 평점은 SofaScore와 산출 방식이 달라 점수에서 제외",
            f"출전 {min_mins}분 이상(시즌 초반 리그는 그 리그 최다 출전의 50%로 하향) · 비교군 {min_c}명 미만이면 해당 지표 제외",
            ("현실적 후보만: 1·2부에서 소속 팀이 리그 순위 상위 1/3(5경기 이상 치른 리그)인 선수 " + str(excluded_top) + "명 제외 — 상위 구단 주전은 K리그 영입이 어렵다고 보는 근사(몸값·계약 정보 없음). 3부·순위 미수집 리그는 제외 없음")
            if realistic else "전체 보기: 상위 구단 선수도 포함 — 실제 영입 가능성과 무관하게 기록만으로 정렬",
        ],
    })


def _league_tid(league):
    """league('k1'|'k2'|'all') → tournament_id(410/777) 또는 None(전체)."""
    league = (league or "all").lower()
    return 410 if league == "k1" else 777 if league == "k2" else None


@app.route("/api/insights/clutch")
@cached_response(ttl=1800)
def insights_clutch():
    """승부처 — 막판(75'+) 득점 TOP + 시간대별 리그 득점 분포."""
    year = request.args.get("year") or _current_season()
    league = request.args.get("league", "all")
    tid = _league_tid(league)
    conn = sqlite3.connect(DB_PATH); conn.row_factory = sqlite3.Row
    conds = ["g.is_own_goal = 0"]; params = []
    if tid is not None:
        conds.append("e.tournament_id = ?"); params.append(tid)
    if year and year != "all":
        conds.append("strftime('%Y', datetime(e.date_ts, 'unixepoch', 'localtime')) = ?"); params.append(str(year))
    where = " AND ".join(conds)

    late = conn.execute(f"""
        SELECT g.player_id, COALESCE(p.name_ko, g.player_name) name, g.team_id, COUNT(*) late_goals
        FROM goal_events g JOIN events e ON g.event_id = e.id
        LEFT JOIN players p ON g.player_id = p.id
        WHERE {where} AND g.minute >= 75
        GROUP BY g.player_id ORDER BY late_goals DESC, name LIMIT 8
    """, tuple(params)).fetchall()
    late_top = [{"name": r["name"] or "", "team": _ko_team(r["team_id"], ""),
                 "late_goals": r["late_goals"]} for r in late]

    dist = conn.execute(f"""
        SELECT CASE
                 WHEN g.minute < 15 THEN '0-15'   WHEN g.minute < 30 THEN '15-30'
                 WHEN g.minute < 45 THEN '30-45'  WHEN g.minute < 60 THEN '45-60'
                 WHEN g.minute < 75 THEN '60-75'  WHEN g.minute < 90 THEN '75-90'
                 ELSE '90+' END bucket, COUNT(*) goals
        FROM goal_events g JOIN events e ON g.event_id = e.id
        WHERE {where}
        GROUP BY bucket
    """, tuple(params)).fetchall()
    order = ['0-15', '15-30', '30-45', '45-60', '60-75', '75-90', '90+']
    dmap = {r["bucket"]: r["goals"] for r in dist}
    timeline = [{"bucket": b, "goals": dmap.get(b, 0)} for b in order]

    # 결정적 골 — 경기별 골 시퀀스 복원해 결승골/동점골 분류 (막판 득점보다 진짜 '해결사')
    dec_conds = []; dec_params = []
    if tid is not None:
        dec_conds.append("e.tournament_id = ?"); dec_params.append(tid)
    if year and year != "all":
        dec_conds.append("strftime('%Y', datetime(e.date_ts, 'unixepoch', 'localtime')) = ?"); dec_params.append(str(year))
    dec_where = (" AND " + " AND ".join(dec_conds)) if dec_conds else ""
    grows = conn.execute(f"""
        SELECT g.event_id, e.home_team_id, e.away_team_id, e.home_score, e.away_score,
               g.team_id, g.player_id, COALESCE(p.name_ko, g.player_name) name, g.is_own_goal
        FROM goal_events g JOIN events e ON g.event_id = e.id
        LEFT JOIN players p ON g.player_id = p.id
        WHERE e.home_score IS NOT NULL AND e.id < 50000000 AND g.minute IS NOT NULL {dec_where}
        ORDER BY g.event_id, g.minute, g.added_time
    """, tuple(dec_params)).fetchall()
    from itertools import groupby
    dec = {}
    def _d(pid):
        if pid not in dec:
            dec[pid] = {"name": "", "team_id": None, "gwg": 0, "eq": 0}
        return dec[pid]
    for _eid, grp in groupby(grows, key=lambda r: r["event_id"]):
        gl = list(grp); e0 = gl[0]
        hid, aid = e0["home_team_id"], e0["away_team_id"]
        hs_f, as_f = e0["home_score"], e0["away_score"]
        winner = hid if hs_f > as_f else (aid if as_f > hs_f else None)
        loser_final = min(hs_f, as_f)
        sh = sa = 0; gwg_done = False
        for g in gl:
            scoring = (aid if g["team_id"] == hid else hid) if g["is_own_goal"] else g["team_id"]
            bef_s = sh if scoring == hid else sa
            bef_o = sa if scoring == hid else sh
            if scoring == hid: sh += 1
            else: sa += 1
            credit = (not g["is_own_goal"]) and g["player_id"]
            if bef_s + 1 == bef_o and credit:   # 1점 뒤지다 동점
                d = _d(g["player_id"]); d["eq"] += 1; d["name"] = g["name"] or ""; d["team_id"] = g["team_id"]
            if winner is not None and not gwg_done:   # 결승골: 승자가 패자 최종+1에 처음 도달
                win_run = sh if winner == hid else sa
                if scoring == winner and win_run == loser_final + 1:
                    gwg_done = True
                    if credit:
                        d = _d(g["player_id"]); d["gwg"] += 1; d["name"] = g["name"] or ""; d["team_id"] = g["team_id"]
    decisive_top = sorted(
        ({"name": v["name"], "team": _ko_team(v["team_id"], ""),
          "gwg": v["gwg"], "eq": v["eq"], "total": v["gwg"] + v["eq"]}
         for v in dec.values() if (v["gwg"] + v["eq"]) > 0),
        key=lambda x: (-x["total"], -x["gwg"]))[:6]
    conn.close()
    return jsonify({"late_top": late_top, "decisive_top": decisive_top, "timeline": timeline})


@app.route("/api/insights/shooting")
@cached_response(ttl=1800)
def insights_shooting():
    """슈팅 인사이트 — match_shotmap 기반. 결과 깔때기 + 상황(오픈/세트피스)·바디파트·
    거리존별 결정률. 기존 인사이트(누적 스탯)와 달리 슛 위치·상황 등 shotmap 고유 차원만 사용.
    x = 골문과의 거리(검증: goal 평균 x 최소). year + league 필터 지원."""
    year = request.args.get("year") or _current_season()
    league = request.args.get("league", "all")
    tid = _league_tid(league)
    conn = sqlite3.connect(DB_PATH); conn.row_factory = sqlite3.Row
    conds = []; params = []
    if tid is not None:
        conds.append("e.tournament_id = ?"); params.append(tid)
    if year and year != "all":
        conds.append("strftime('%Y', datetime(e.date_ts, 'unixepoch', 'localtime')) = ?")
        params.append(str(year))
    where = (" AND " + " AND ".join(conds)) if conds else ""
    base = f"FROM match_shotmap s JOIN events e ON e.id = s.event_id WHERE 1=1 {where}"
    P = tuple(params)

    def pct(g, n):
        return round(100.0 * g / n, 1) if n else 0.0

    # A. 결과 깔때기 (시도 → 유효(goal+save) → 득점)
    t = conn.execute(f"""
        SELECT COUNT(*) shots,
               SUM(CASE WHEN s.outcome IN ('goal','save') THEN 1 ELSE 0 END) on_target,
               SUM(CASE WHEN s.outcome = 'goal' THEN 1 ELSE 0 END) goals
        {base}
    """, P).fetchone()
    shots = t["shots"] or 0
    on_t = t["on_target"] or 0
    goals = t["goals"] or 0
    funnel = {"shots": shots, "on_target": on_t, "goals": goals,
              "on_target_pct": pct(on_t, shots), "conversion_pct": pct(goals, shots)}

    # B. 상황별 — 오픈 플레이 vs 세트피스
    srows = conn.execute(f"""
        SELECT CASE WHEN s.situation IN ('corner','set-piece','free-kick','throw-in-set-piece','penalty')
                    THEN 'setpiece' ELSE 'openplay' END grp,
               COUNT(*) shots, SUM(CASE WHEN s.outcome='goal' THEN 1 ELSE 0 END) goals
        {base} GROUP BY grp
    """, P).fetchall()
    smap = {r["grp"]: r for r in srows}
    situation = [{"label": lab,
                  "shots": (smap[k]["shots"] if k in smap else 0),
                  "goals": (smap[k]["goals"] if k in smap else 0),
                  "conversion_pct": pct(smap[k]["goals"] if k in smap else 0,
                                        smap[k]["shots"] if k in smap else 0)}
                 for k, lab in (("openplay", "오픈 플레이"), ("setpiece", "세트피스"))]

    # C. 바디파트별
    brows = conn.execute(f"""
        SELECT s.body_part bp, COUNT(*) shots, SUM(CASE WHEN s.outcome='goal' THEN 1 ELSE 0 END) goals
        {base} GROUP BY s.body_part
    """, P).fetchall()
    bmap = {r["bp"]: r for r in brows}
    body_part = [{"label": lab,
                  "shots": (bmap[k]["shots"] if k in bmap else 0),
                  "goals": (bmap[k]["goals"] if k in bmap else 0),
                  "conversion_pct": pct(bmap[k]["goals"] if k in bmap else 0,
                                        bmap[k]["shots"] if k in bmap else 0)}
                 for k, lab in (("right-foot", "오른발"), ("left-foot", "왼발"), ("head", "머리"))]

    # D. 거리존별 (s.x = 골문과의 거리)
    zrows = conn.execute(f"""
        SELECT CASE WHEN s.x < 11 THEN 0 WHEN s.x < 18 THEN 1 WHEN s.x < 30 THEN 2 ELSE 3 END z,
               COUNT(*) shots, SUM(CASE WHEN s.outcome='goal' THEN 1 ELSE 0 END) goals
        {base} GROUP BY z
    """, P).fetchall()
    z_lab = ["근거리 ~11m", "박스권 11~18m", "중거리 18~30m", "장거리 30m+"]
    zmap = {r["z"]: r for r in zrows}
    zone = [{"label": z_lab[i],
             "shots": (zmap[i]["shots"] if i in zmap else 0),
             "goals": (zmap[i]["goals"] if i in zmap else 0),
             "conversion_pct": pct(zmap[i]["goals"] if i in zmap else 0,
                                   zmap[i]["shots"] if i in zmap else 0)}
            for i in range(4)]

    conn.close()
    return jsonify({"funnel": funnel, "situation": situation,
                    "body_part": body_part, "zone": zone})


@app.route("/api/insights/substitution")
@cached_response(ttl=1800)
def insights_substitution():
    """교체 영향 — sub_events 기반. 슈퍼서브(교체 투입 분 이후 본인 득점) + 교체 시점 분포
    + 최다 투입 + 평균 첫 교체 + 부상 교체 수. year + league 필터 지원."""
    year = request.args.get("year") or _current_season()
    league = request.args.get("league", "all")
    tid = _league_tid(league)
    conn = sqlite3.connect(DB_PATH); conn.row_factory = sqlite3.Row
    conds = []; params = []
    if tid is not None:
        conds.append("e.tournament_id = ?"); params.append(tid)
    if year and year != "all":
        conds.append("strftime('%Y', datetime(e.date_ts, 'unixepoch', 'localtime')) = ?")
        params.append(str(year))
    where = (" AND " + " AND ".join(conds)) if conds else ""
    P = tuple(params)

    # 슈퍼서브 — 교체 투입(player_in) 분 이후 본인 득점
    ss = conn.execute(f"""
        SELECT s.player_in_id pid, COALESCE(p.name_ko, s.player_in_name) name, s.team_id, COUNT(*) goals
        FROM sub_events s
        JOIN goal_events g ON g.event_id = s.event_id AND g.player_id = s.player_in_id
             AND g.is_own_goal = 0 AND g.minute >= s.minute
        JOIN events e ON e.id = s.event_id
        LEFT JOIN players p ON p.id = s.player_in_id
        WHERE 1=1 {where}
        GROUP BY s.player_in_id ORDER BY goals DESC, name LIMIT 8
    """, P).fetchall()
    supersub = [{"name": r["name"] or "", "team": _ko_team(r["team_id"], ""), "goals": r["goals"]} for r in ss]

    # 교체 시점 분포
    dist = conn.execute(f"""
        SELECT CASE WHEN s.minute < 46 THEN '~45' WHEN s.minute < 60 THEN '46-60'
                    WHEN s.minute < 75 THEN '61-75' WHEN s.minute < 90 THEN '76-90'
                    ELSE '90+' END bucket, COUNT(*) cnt
        FROM sub_events s JOIN events e ON e.id = s.event_id
        WHERE 1=1 {where} GROUP BY bucket
    """, P).fetchall()
    order = ['~45', '46-60', '61-75', '76-90', '90+']
    dmap = {r["bucket"]: r["cnt"] for r in dist}
    timeline = [{"bucket": b, "count": dmap.get(b, 0)} for b in order]

    # 최다 교체 투입
    fq = conn.execute(f"""
        SELECT COALESCE(p.name_ko, s.player_in_name) name, s.team_id, COUNT(*) cnt
        FROM sub_events s JOIN events e ON e.id = s.event_id
        LEFT JOIN players p ON p.id = s.player_in_id
        WHERE 1=1 {where} AND (s.player_in_id IS NOT NULL OR COALESCE(s.player_in_name, '') != '')
        GROUP BY COALESCE(CAST(s.player_in_id AS TEXT), s.team_id || ':' || s.player_in_name)
        ORDER BY cnt DESC, name LIMIT 6
    """, P).fetchall()
    # ↑ 공식 API로 복구한 교체는 선수 ID를 못 찾으면 NULL — ID로만 묶으면 미해석분이 '이름 없는 한 명'으로 합쳐졌다(2026-11-03 수정).
    #   ID가 없으면 (팀, 이름)으로 묶는다. 같은 선수가 ID 있는 기록과 없는 기록으로 나뉘면 따로 집계될 수 있음(과소집계 쪽).
    frequent = [{"name": r["name"] or "", "team": _ko_team(r["team_id"], ""), "count": r["cnt"]} for r in fq]

    # 평균 첫 교체 시점 (경기·팀별 첫 교체 분의 평균) + 부상 교체 수
    af = conn.execute(f"""
        SELECT ROUND(AVG(first_min), 1) FROM (
            SELECT MIN(s.minute) first_min
            FROM sub_events s JOIN events e ON e.id = s.event_id
            WHERE 1=1 {where} GROUP BY s.event_id, s.team_id
        )
    """, P).fetchone()
    avg_first = af[0] if af and af[0] is not None else None
    inj = conn.execute(f"""
        SELECT COUNT(*) FROM sub_events s JOIN events e ON e.id = s.event_id
        WHERE s.injury IS NOT NULL AND s.injury <> 0 {where}
    """, P).fetchone()[0]

    conn.close()
    return jsonify({"supersub": supersub, "timeline": timeline, "frequent": frequent,
                    "avg_first": avg_first, "injury_subs": inj})


_SUBIMP_WINDOW = 15         # 첫 전술 교체 앞뒤로 비교할 분
_SUBIMP_MIN_TEAM_N = 8      # 팀당 이 미만이면 판정 제외
_SUBIMP_MIN_SUB_MINS = 180  # 벤치 선수 90분당 지표: 교체 출전 합계 최소 분
_SUBIMP_MIN_SUB_APPS = 4


@app.route("/api/insights/substitution-impact")
@cached_response(ttl=3600)
def insights_substitution_impact():
    """교체 효과 심화.
    ① 팀별: 첫 전술 교체(부상 교체 제외) 앞뒤 15분의 순득실 변화(교체 후−전)를 리그 평균과 비교 (95% CI).
       앞뒤를 같은 팀·같은 경기에서 비교해 팀 전력 차이는 통제하지만 경기 상황(지고 있어서 교체 등)은 통제하지 못한다.
    ② 벤치 선수: 교체 출전 시간 기준 90분당 득점+도움 (최소 출전 시간 필터)."""
    league = (request.args.get("league") or "k1").lower()
    if league not in ("k1", "k2"):
        return jsonify({"error": "league must be k1 or k2"}), 400
    label = "K1" if league == "k1" else "K2"
    tid = _LEAGUE_TID_BY_KEY[label]
    year = (request.args.get("year") or "all").strip()
    if year != "all" and not year.isdigit():
        year = "all"
    ycond, yp = "", ()
    if year != "all":
        lo, hi = _year_range(year)
        ycond, yp = " AND e.date_ts >= ? AND e.date_ts < ?", (lo, hi)

    W = _SUBIMP_WINDOW
    info = {t["sofascore_id"]: t for t in TEAMS if t.get("league") == label}
    conn = sqlite3.connect(DB_PATH)
    try:
        ev = {r[0]: (r[1], r[2]) for r in conn.execute(f"""
            SELECT e.id, e.home_team_id, e.away_team_id FROM events e
            WHERE e.tournament_id = ? AND e.home_score IS NOT NULL{ycond}""", (tid, *yp))}
        first_sub = conn.execute(f"""
            SELECT s.event_id, s.team_id, MIN(s.minute + IFNULL(s.added_time, 0))
            FROM sub_events s JOIN events e ON e.id = s.event_id
            WHERE e.tournament_id = ? AND e.home_score IS NOT NULL
              AND (s.injury IS NULL OR s.injury = 0){ycond}
            GROUP BY s.event_id, s.team_id""", (tid, *yp)).fetchall()
        goals = {}
        for eid, gt, gm in conn.execute(f"""
            SELECT g.event_id, g.team_id, g.minute + IFNULL(g.added_time, 0)
            FROM goal_events g JOIN events e ON e.id = g.event_id
            WHERE e.tournament_id = ? AND e.home_score IS NOT NULL{ycond}""", (tid, *yp)):
            goals.setdefault(eid, []).append((gt, gm))
        p_rows = conn.execute(f"""
            SELECT m.player_id, COALESCE(p.name_ko, m.player_name, p.name), m.team_id,
                   COUNT(*), SUM(m.minutes_played), SUM(m.goals), SUM(m.assists)
            FROM sub_events s
            JOIN match_player_stats m ON m.event_id = s.event_id AND m.player_id = s.player_in_id
            JOIN events e ON e.id = s.event_id LEFT JOIN players p ON p.id = m.player_id
            WHERE e.tournament_id = ? AND e.home_score IS NOT NULL AND m.minutes_played > 0{ycond}
            GROUP BY m.player_id""", (tid, *yp)).fetchall()
    finally:
        conn.close()

    # ── ① 팀별 교체 전후 순득실 ──
    per_team, all_d, firsts = {}, [], {}
    for eid, team, m in first_sub:
        if eid not in ev or team not in info or m is None or m < W + 1 or m + W > 90:
            continue       # 앞뒤 15분이 모두 온전한 경기만
        h, a = ev[eid]
        opp = a if team == h else h
        gl = goals.get(eid, [])
        def net(lo, hi):
            return sum(1 for t, g in gl if lo < g <= hi and t == team) - sum(1 for t, g in gl if lo < g <= hi and t == opp)
        d = net(m, m + W) - net(m - W, m)
        per_team.setdefault(team, []).append(d)
        firsts.setdefault(team, []).append(m)
        all_d.append(d)
    n_all = len(all_d)
    lg_mean = sum(all_d) / n_all if n_all else 0.0
    lg_sd = math.sqrt(sum((x - lg_mean) ** 2 for x in all_d) / (n_all - 1)) if n_all > 1 else 0.0
    lg_ci = 1.96 * lg_sd / math.sqrt(n_all) if n_all > 1 else None

    teams = []
    for team, ds in per_team.items():
        n = len(ds)
        mean = sum(ds) / n
        sd = math.sqrt(sum((x - mean) ** 2 for x in ds) / (n - 1)) if n > 1 else 0.0
        item = {"id": info[team]["id"], "short": info[team].get("short", info[team]["name"]),
                "n": n, "avg_first_min": round(sum(firsts[team]) / n, 1),
                "mean": round(mean, 2), "eligible": n >= _SUBIMP_MIN_TEAM_N}
        if item["eligible"] and sd > 0:
            rel = mean - lg_mean
            z = rel / (sd / math.sqrt(n))
            item.update({"vs_league": round(rel, 2), "ci": round(1.96 * sd / math.sqrt(n), 2),
                         "z": round(z, 1), "significant": abs(z) >= 1.96})
        teams.append(item)
    teams.sort(key=lambda t: (-t.get("vs_league", -99), -t["n"]))
    elig = [t for t in teams if "z" in t]
    n_sig = sum(1 for t in elig if t["significant"])

    # ── ② 벤치 선수 90분당 G+A ──
    tot_g = sum(r[5] or 0 for r in p_rows); tot_a = sum(r[6] or 0 for r in p_rows); tot_m = sum(r[4] or 0 for r in p_rows)
    bench = []
    for pid, nm, tm, apps, mins, g, a in p_rows:
        if apps < _SUBIMP_MIN_SUB_APPS or (mins or 0) < _SUBIMP_MIN_SUB_MINS or tm not in info:
            continue
        ga = (g or 0) + (a or 0)
        bench.append({"player_id": pid, "name": nm or "", "team": info[tm].get("short", ""),
                      "apps": apps, "minutes": int(mins), "goals": g or 0, "assists": a or 0,
                      "ga_per90": round(ga * 90 / mins, 2)})
    bench.sort(key=lambda b: (-b["ga_per90"], -b["minutes"]))
    league_ga90 = round((tot_g + tot_a) * 90 / tot_m, 2) if tot_m else None

    expected_fp = round(len(elig) * 0.05, 1)
    if not elig:
        verdict = {"level": "insufficient", "text": "표본이 부족해 팀별 교체 효과를 판정할 수 없습니다."}
    elif n_sig == 0:
        verdict = {"level": "none", "text": "교체 후 득실 변화가 리그 평균과 유의하게 다른 팀은 없습니다 — 팀 간 차이는 표본 오차 범위입니다."}
    else:
        verdict = {"level": "some", "text": f"{n_sig}개 팀이 유의 기준을 넘었습니다. 다만 {len(elig)}개 팀을 동시에 검정하면 우연히 약 {expected_fp}팀은 유의하게 나올 수 있어 참고용입니다."}
    return jsonify({
        "league": label, "year": year, "window": W, "first_sub_samples": n_all,
        "league_mean": round(lg_mean, 2), "league_ci": round(lg_ci, 2) if lg_ci is not None else None,
        "teams": teams, "verdict": verdict,
        "bench": bench[:8], "bench_min_minutes": _SUBIMP_MIN_SUB_MINS, "bench_min_apps": _SUBIMP_MIN_SUB_APPS,
        "league_ga_per90": league_ga90, "min_team_n": _SUBIMP_MIN_TEAM_N,
        "limits": "교체는 지고 있거나 경기가 흐를 때 이뤄지는 경우가 많아 전후 변화에 경기 상황이 섞입니다. 인과가 아닌 참고 지표입니다.",
    })


_SPP_TYPES = (("corner", "코너"), ("free-kick", "프리킥"), ("throw-in-set-piece", "스로인"), ("set-piece", "기타"))
_SPP_MIN_GAMES = 8          # 팀당 슈팅맵 보유 경기가 이 미만이면 순위 제외
_SPP_MIN_GOALS = 8          # 세트피스 득점·실점 비중은 골이 이 미만이면 소표본 표시
_SPP_XG_COVERAGE = 0.8      # 세트피스 슈팅 중 xG가 있는 비율이 이 미만이면 xG 대신 슈팅 수로 순위


@app.route("/api/insights/setpiece-profile")
@cached_response(ttl=3600)
def insights_setpiece_profile():
    """팀별 세트피스 공수 프로필 — 코너·프리킥·스로인·기타(PK 제외)를 공격(생산)과 수비(허용) 양쪽으로.
    shotmap 기반. 기존 /api/setpiece-efficiency(경기별 양 팀 공격 효율)와 달리 수비·유형 세분화·의존도를 제공."""
    league = (request.args.get("league") or "k1").lower()
    if league not in ("k1", "k2"):
        return jsonify({"error": "league must be k1 or k2"}), 400
    label = "K1" if league == "k1" else "K2"
    tid = _LEAGUE_TID_BY_KEY[label]
    year = (request.args.get("year") or "all").strip()
    if year != "all" and not year.isdigit():
        year = "all"
    ycond, yp = "", ()
    if year != "all":
        lo, hi = _year_range(year)
        ycond, yp = " AND e.date_ts >= ? AND e.date_ts < ?", (lo, hi)

    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(f"""
            SELECT e.id, e.home_team_id, e.away_team_id, s.is_home, s.situation, s.body_part, s.shot_type, s.xg
            FROM match_shotmap s JOIN events e ON e.id = s.event_id
            WHERE e.tournament_id = ? AND e.home_score IS NOT NULL{ycond}""", (tid, *yp)).fetchall()
    finally:
        conn.close()

    info = {t["sofascore_id"]: t for t in TEAMS if t.get("league") == label}
    type_keys = [k for k, _ in _SPP_TYPES]
    def blank():
        return {"games": set(), "all_goals": 0, "sp_goals": 0, "sp_shots": 0, "sp_xg": 0.0, "sp_head": 0,
                "by_type": {k: 0 for k in type_keys}}
    atk = {}; dfn = {}
    lg_type = {k: {"shots": 0, "goals": 0, "xg": 0.0} for k in type_keys}
    sp_total_shots = sp_with_xg = 0
    for eid, h, a, is_home, sit, body, st, xg in rows:
        if h not in info or a not in info:
            continue
        for_t, ag_t = (h, a) if is_home else (a, h)
        A = atk.setdefault(for_t, blank()); D = dfn.setdefault(ag_t, blank())
        A["games"].add(eid); D["games"].add(eid)
        if sit == "own-goal":
            continue
        is_goal = st == "goal"
        if is_goal:
            A["all_goals"] += 1; D["all_goals"] += 1
        if sit in type_keys:
            sp_total_shots += 1
            if xg is not None:
                sp_with_xg += 1
            for S in (A, D):
                S["sp_shots"] += 1; S["sp_goals"] += is_goal; S["sp_xg"] += xg or 0.0
                S["sp_head"] += body == "head"; S["by_type"][sit] += 1
            L = lg_type[sit]; L["shots"] += 1; L["goals"] += is_goal; L["xg"] += xg or 0.0

    xg_ok = bool(sp_total_shots) and sp_with_xg / sp_total_shots >= _SPP_XG_COVERAGE
    teams = []
    for ss, t in info.items():
        A, D = atk.get(ss), dfn.get(ss)
        if not A:
            continue
        # 팀이 속한 경기 집합 = 공격·수비 양쪽에서 본 경기의 합집합
        g = len(A["games"] | (D["games"] if D else set()))
        if not g:
            continue
        def pack(S, side):
            S = S or blank()
            return {"shots_pg": round(S["sp_shots"] / g, 2), "xg_pg": round(S["sp_xg"] / g, 2) if xg_ok else None,
                    "goals": S["sp_goals"], "goal_share": round(S["sp_goals"] / S["all_goals"] * 100) if S["all_goals"] else None,
                    "head_share": round(S["sp_head"] / S["sp_shots"] * 100) if S["sp_shots"] else None,
                    "by_type_pg": {k: round(S["by_type"][k] / g, 2) for k in type_keys},
                    "small_goals": S["all_goals"] < _SPP_MIN_GOALS}
        item = {"id": t["id"], "short": t.get("short", t["name"]), "games": g, "eligible": g >= _SPP_MIN_GAMES,
                "for": pack(A, "for"), "against": pack(D, "against")}
        key = "xg_pg" if xg_ok else "shots_pg"
        item["net"] = round(item["for"][key] - item["against"][key], 2)
        teams.append(item)

    elig = [t for t in teams if t["eligible"]]
    key = "xg_pg" if xg_ok else "shots_pg"
    for t in elig:
        t["rank_for"] = 1 + sum(1 for o in elig if o["for"][key] > t["for"][key])
        t["rank_against"] = 1 + sum(1 for o in elig if o["against"][key] < t["against"][key])   # 허용 적을수록 1위
    teams.sort(key=lambda t: (-(t["net"] if t["eligible"] else -99), t["short"]))

    metric = "xG" if xg_ok else "슈팅"
    unit = "xg_pg" if xg_ok else "shots_pg"
    highlights = []
    if len(elig) >= 4:
        best_for = sorted(elig, key=lambda t: -t["for"][unit])[:2]
        worst_ag = sorted(elig, key=lambda t: -t["against"][unit])[:2]
        lg_for = sum(t["for"][unit] for t in elig) / len(elig)
        for t in best_for:
            highlights.append({"kind": "attack", "team": t["short"],
                               "text": f"{t['short']}: 세트피스 {metric} 생산 경기당 {t['for'][unit]:.2f} (리그 평균 {lg_for:.2f}, {t['rank_for']}위)"})
        for t in worst_ag:
            highlights.append({"kind": "defence", "team": t["short"],
                               "text": f"{t['short']}: 세트피스 {metric} 허용 경기당 {t['against'][unit]:.2f} (리그 평균 {lg_for:.2f}) — 세트피스 수비 취약 {t['rank_against']}/{len(elig)}위"})
    league_types = [{"key": k, "label": lb, "shots": lg_type[k]["shots"], "goals": lg_type[k]["goals"],
                     "goal_pct": round(lg_type[k]["goals"] / lg_type[k]["shots"] * 100, 1) if lg_type[k]["shots"] else None,
                     "xg_per_shot": round(lg_type[k]["xg"] / lg_type[k]["shots"], 3) if xg_ok and lg_type[k]["shots"] else None}
                    for k, lb in _SPP_TYPES]
    warnings = []
    if not elig:
        warnings.append("이 시즌·리그는 슈팅맵 데이터가 부족해 순위를 계산할 수 없습니다.")
    elif not xg_ok:
        warnings.append("세트피스 슈팅의 xG 보유율이 낮아 xG 대신 슈팅 수로 비교합니다.")
    elif league == "k1":
        warnings.append("K1 xG는 자체 모델 추정치입니다 — 팀 간 상대 비교에만 사용하세요.")
    return jsonify({"league": label, "year": year, "metric": metric, "xg_ok": xg_ok, "min_games": _SPP_MIN_GAMES,
                    "min_goals": _SPP_MIN_GOALS, "teams": teams, "highlights": highlights,
                    "league_types": league_types, "warnings": warnings,
                    "limits": "PK 제외. 득점·실점 비중은 슈팅맵 골 기준(자책 제외). 공격=팀이 만든 세트피스 슈팅, 수비=상대에게 허용한 슈팅."})


@app.route("/api/insights/goalkeeper")
@cached_response(ttl=1800)
def insights_goalkeeper():
    """수문장 — 골키퍼 선방·클린시트·선방률. 실점은 경기 최종 스코어로 유도
    (goals_conceded 컬럼 미수집 → 홈 GK는 away_score, 원정 GK는 home_score).
    주전(60분+) 5경기↑. year + league 필터 지원."""
    year = request.args.get("year") or _current_season()
    league = request.args.get("league", "all")
    tid = _league_tid(league)
    conn = sqlite3.connect(DB_PATH); conn.row_factory = sqlite3.Row
    conds = ["p.position = 'G'", "m.minutes_played >= 60", "e.home_score IS NOT NULL"]
    params = []
    if tid is not None:
        conds.append("e.tournament_id = ?"); params.append(tid)
    if year and year != "all":
        conds.append("strftime('%Y', datetime(e.date_ts, 'unixepoch', 'localtime')) = ?")
        params.append(str(year))
    where = " AND ".join(conds)
    conc = "(CASE WHEN m.is_home = 1 THEN e.away_score ELSE e.home_score END)"
    rows = conn.execute(f"""
        SELECT m.player_id, COALESCE(p.name_ko, p.name) name, m.team_id,
               COUNT(*) games, SUM(COALESCE(m.saves, 0)) saves, SUM({conc}) conceded,
               SUM(CASE WHEN {conc} = 0 THEN 1 ELSE 0 END) clean_sheets
        FROM match_player_stats m
        JOIN players p ON p.id = m.player_id
        JOIN events e ON e.id = m.event_id
        WHERE {where}
        GROUP BY m.player_id HAVING games >= 5
    """, tuple(params)).fetchall()
    gks = []
    for r in rows:
        sv = r["saves"] or 0
        ga = r["conceded"] or 0
        save_pct = round(100.0 * sv / (sv + ga), 1) if (sv + ga) > 0 else 0.0
        gks.append({"name": r["name"] or "", "team": _ko_team(r["team_id"], ""),
                    "games": r["games"], "saves": sv, "conceded": ga,
                    "clean_sheets": r["clean_sheets"], "save_pct": save_pct})
    saves_top = sorted(gks, key=lambda x: -x["saves"])[:6]
    clean_sheets_top = sorted(gks, key=lambda x: (-x["clean_sheets"], -x["save_pct"]))[:6]
    save_pct_top = sorted([g for g in gks if g["games"] >= 10], key=lambda x: -x["save_pct"])[:6]
    conn.close()
    return jsonify({"saves_top": saves_top, "clean_sheets_top": clean_sheets_top,
                    "save_pct_top": save_pct_top})


@app.route("/api/insights/duels")
@cached_response(ttl=1800)
def insights_duels():
    """듀얼 지배 — 돌파(드리블 성공)와 공중볼 승리. match_player_stats 기반.
    year + league 필터 지원."""
    year = request.args.get("year") or _current_season()
    league = request.args.get("league", "all")
    date_cond, date_params = _year_date_params(year)
    league_cond, league_params = _league_team_filter(league)
    base_params = tuple(date_params) + tuple(league_params)
    conn = sqlite3.connect(DB_PATH); conn.row_factory = sqlite3.Row

    def pct(a, b):
        return round(100.0 * a / b, 1) if b else 0.0

    dr = conn.execute(f"""
        SELECT COALESCE(p.name_ko, p.name) name, m.team_id,
               SUM(COALESCE(m.successful_dribbles, 0)) suc,
               SUM(COALESCE(m.attempted_dribbles, 0)) att
        FROM match_player_stats m LEFT JOIN players p ON p.id = m.player_id
        WHERE m.minutes_played > 0 {date_cond} {league_cond}
        GROUP BY m.player_id HAVING att >= 20
        ORDER BY suc DESC LIMIT 6
    """, base_params).fetchall()
    dribble_top = [{"name": r["name"] or "", "team": _ko_team(r["team_id"], ""),
                    "success": r["suc"], "attempts": r["att"], "rate": pct(r["suc"], r["att"])}
                   for r in dr]

    ae = conn.execute(f"""
        SELECT COALESCE(p.name_ko, p.name) name, m.team_id,
               SUM(COALESCE(m.aerial_won, 0)) won, SUM(COALESCE(m.aerial_lost, 0)) lost
        FROM match_player_stats m LEFT JOIN players p ON p.id = m.player_id
        WHERE m.minutes_played > 0 {date_cond} {league_cond}
        GROUP BY m.player_id HAVING (won + lost) >= 30
        ORDER BY won DESC LIMIT 6
    """, base_params).fetchall()
    aerial_top = [{"name": r["name"] or "", "team": _ko_team(r["team_id"], ""),
                   "won": r["won"], "total": (r["won"] + r["lost"]),
                   "rate": pct(r["won"], r["won"] + r["lost"])} for r in ae]

    conn.close()
    return jsonify({"dribble_top": dribble_top, "aerial_top": aerial_top})


@app.route("/api/insights/card-rankings")
@cached_response(ttl=1800)
def insights_card_rankings():
    """카드 수령 순위 — 선수별 + 팀별. year + league 필터 지원.
    옐로카드 TOP 10 + 레드카드 TOP 5 (선수별), 팀별 평균(/경기) TOP 8."""
    year   = request.args.get("year") or _current_season()
    league = request.args.get("league", "all")
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    date_cond, date_params = _year_date_params(year)
    league_cond, league_params = _league_team_filter(league)

    # card_events엔 date 컬럼 없으니 events 조인. year 필터는 e.date_ts 기준.
    ts_cond = ""
    ts_params: tuple = ()
    if year and year != "all":
        try:
            y = int(year)
            ts_cond = "AND e.date_ts >= strftime('%s', ?) AND e.date_ts < strftime('%s', ?)"
            ts_params = (f"{y}-01-01", f"{y+1}-01-01")
        except (ValueError, TypeError):
            pass
    ce_league_cond = league_cond.replace("m.team_id", "c.team_id")

    # 선수별 옐로 TOP 10
    yellow_rows = conn.execute(f"""
        SELECT c.player_id,
               COALESCE(p.name_ko, c.player_name, p.name) AS name,
               c.team_id,
               COUNT(DISTINCT c.event_id) AS games,
               SUM(CASE WHEN c.card_type IN ('yellow','yellowRed') THEN 1 ELSE 0 END) AS yc,
               SUM(CASE WHEN c.card_type IN ('red','yellowRed') THEN 1 ELSE 0 END) AS rc
        FROM card_events c
        JOIN events e ON c.event_id = e.id
        LEFT JOIN players p ON c.player_id = p.id
        WHERE c.player_id IS NOT NULL AND e.id < 50000000 AND e.home_score IS NOT NULL
          {ts_cond} {ce_league_cond}
        GROUP BY c.player_id HAVING yc >= 1
        ORDER BY yc DESC, rc DESC LIMIT 10
    """, ts_params + league_params).fetchall()

    # 선수별 레드 TOP 5
    red_rows = conn.execute(f"""
        SELECT c.player_id,
               COALESCE(p.name_ko, c.player_name, p.name) AS name,
               c.team_id,
               COUNT(DISTINCT c.event_id) AS games,
               SUM(CASE WHEN c.card_type IN ('yellow','yellowRed') THEN 1 ELSE 0 END) AS yc,
               SUM(CASE WHEN c.card_type IN ('red','yellowRed') THEN 1 ELSE 0 END) AS rc
        FROM card_events c
        JOIN events e ON c.event_id = e.id
        LEFT JOIN players p ON c.player_id = p.id
        WHERE c.player_id IS NOT NULL AND e.id < 50000000 AND e.home_score IS NOT NULL
          {ts_cond} {ce_league_cond}
        GROUP BY c.player_id HAVING rc >= 1
        ORDER BY rc DESC, yc DESC LIMIT 5
    """, ts_params + league_params).fetchall()

    # 팀별 — 카드 합계 / 시즌 경기수
    # events 기준 LEFT JOIN: 카드 0장 경기도 games에 포함, 시즌 카드 0회 팀도 결과에 포함.
    # league 필터는 t.id IN (...) 형태로 변환 (TEAMS 마스터 기반).
    team_league_cond = league_cond.replace("m.team_id", "t.id")
    team_league_params = league_params
    if league == "all":
        # K3/컵 매치 혼입 방지 — K1+K2 팀만
        kk_ids = [t["sofascore_id"] for t in TEAMS if t.get("league") in ("K1", "K2")]
        ph = ",".join("?" * len(kk_ids))
        team_league_cond = f"AND t.id IN ({ph})"
        team_league_params = tuple(kk_ids)
    # LIMIT 동적: K1=12, K2=17, all=29 (전체 노출)
    team_limit = {"k1": 12, "k2": 17}.get(league, 29)
    e_ts_cond = ts_cond  # e.date_ts 기준 (이미 e.* 참조)
    # synthetic event(SofaScore 미매칭, 9자리 ID) 제외 — 정규 매치 ID는 8자리 1500만대
    team_rows = conn.execute(f"""
        SELECT t.id AS team_id,
               COUNT(DISTINCT e.id) AS games,
               COALESCE(SUM(CASE WHEN c.card_type IN ('yellow','yellowRed') THEN 1 ELSE 0 END), 0) AS yc,
               COALESCE(SUM(CASE WHEN c.card_type IN ('red','yellowRed') THEN 1 ELSE 0 END), 0) AS rc
        FROM teams t
        JOIN events e ON (e.home_team_id = t.id OR e.away_team_id = t.id)
        LEFT JOIN card_events c ON c.event_id = e.id AND c.team_id = t.id AND c.player_id IS NOT NULL
        WHERE e.home_score IS NOT NULL
          AND e.id < 50000000
          {e_ts_cond} {team_league_cond}
        GROUP BY t.id
        HAVING games >= 1
        ORDER BY (CAST(yc + rc * 2 AS REAL) / games) DESC, yc DESC, rc DESC
        LIMIT ?
    """, ts_params + team_league_params + (team_limit,)).fetchall()

    def player_row(r):
        games = r["games"] or 1
        return {
            "player_id":  r["player_id"],
            "name":       r["name"] or "",
            "team":       _ko_team(r["team_id"], ""),
            "games":      r["games"],
            "yellow":     r["yc"] or 0,
            "red":        r["rc"] or 0,
            "yc_per_g":   round((r["yc"] or 0) / games, 2),
        }

    def team_row(r):
        g = r["games"] or 1
        yc = r["yc"] or 0
        rc = r["rc"] or 0
        return {
            "team":      _ko_team(r["team_id"], "") or str(r["team_id"]),
            "team_id":   r["team_id"],
            "games":     g,
            "yellow":    yc,
            "red":       rc,
            "yc_per_g":  round(yc / g, 2),
            "rc_per_g":  round(rc / g, 3),
            "score":     round((yc + rc * 2.0) / g, 2),
        }

    conn.close()
    return jsonify({
        "year":   year,
        "league": league,
        "yellow_top": [player_row(r) for r in yellow_rows],
        "red_top":    [player_row(r) for r in red_rows],
        "team_top":   [team_row(r)   for r in team_rows],
    })


_XGLUCK_MIN_GAMES = 5       # 팀당 xG 보유 경기가 이 미만이면 xG 순위 제외
_XGLUCK_PPG_BAND = 0.25     # |실제 PPG − xPPG|가 이 이상이면 행운/불운 판정


def _xpts_from_xg(xh, xa, n=11):
    """한 경기의 두 팀 xG를 독립 포아송 λ로 보고 (홈 기대승점, 원정 기대승점) 계산."""
    def pmf(lam):
        out = [math.exp(-lam)]
        for k in range(1, n):
            out.append(out[-1] * lam / k)
        return out
    ph, pa = pmf(xh), pmf(xa)
    win = draw = loss = 0.0
    for i in range(n):
        for j in range(n):
            p = ph[i] * pa[j]
            if i > j:
                win += p
            elif i == j:
                draw += p
            else:
                loss += p
    tot = win + draw + loss
    if tot <= 0:
        return 1.0, 1.0
    win, draw, loss = win / tot, draw / tot, loss / tot
    return 3 * win + draw, 3 * loss + draw


@app.route("/api/insights/xg-luck")
@cached_response(ttl=1800)
def insights_xg_luck():
    """xG 기반 운 보정 순위 — 실제 순위 vs 경기별 xG로 환산한 기대 승점(xPts) 순위.
    xG가 있는 경기만 비교(커버리지 동봉). 실제/기대 모두 같은 경기 집합으로 계산해 표본 편향을 막는다."""
    league = (request.args.get("league") or "k1").lower()
    if league not in ("k1", "k2"):
        return jsonify({"error": "league must be k1 or k2"}), 400
    label = "K1" if league == "k1" else "K2"
    tid = _LEAGUE_TID_BY_KEY[label]

    conn = sqlite3.connect(DB_PATH)
    try:
        year = (request.args.get("year") or "").strip()
        if not year.isdigit():
            row = conn.execute(
                "SELECT MAX(strftime('%Y', datetime(date_ts,'unixepoch','localtime'))) "
                "FROM events WHERE tournament_id = ? AND home_score IS NOT NULL", (tid,)).fetchone()
            year = row[0] if row and row[0] else str(datetime.now().year)
        ys, ye = _year_range(year)
        rows = conn.execute("""
            SELECT e.home_team_id, e.away_team_id, e.home_score, e.away_score,
                   (SELECT SUM(COALESCE(m.expected_goals, 0)) FROM match_player_stats m
                    WHERE m.event_id = e.id AND m.is_home = 1),
                   (SELECT SUM(COALESCE(m.expected_goals, 0)) FROM match_player_stats m
                    WHERE m.event_id = e.id AND m.is_home = 0)
            FROM events e
            WHERE e.tournament_id = ? AND e.home_score IS NOT NULL AND e.away_score IS NOT NULL
              AND e.date_ts >= ? AND e.date_ts < ?
        """, (tid, ys, ye)).fetchall()
    finally:
        conn.close()

    info = {t["sofascore_id"]: t for t in TEAMS if t.get("league") == label}
    agg = {}
    def slot(ss):
        return agg.setdefault(ss, {"played": 0, "pts": 0, "gf": 0, "ga": 0, "xg_games": 0, "cov_pts": 0,
                                   "xpts": 0.0, "gf_cov": 0, "ga_cov": 0, "xgf": 0.0, "xga": 0.0})
    with_xg = 0
    for hid, aid, hs, as_, xh, xa in rows:
        if hid not in info or aid not in info:
            continue
        has_xg = bool(xh and xa and xh > 0 and xa > 0)
        with_xg += has_xg
        xp_h, xp_a = _xpts_from_xg(xh, xa) if has_xg else (0, 0)
        for ss, gf, ga, x_for, x_ag, xp in ((hid, hs, as_, xh, xa, xp_h), (aid, as_, hs, xa, xh, xp_a)):
            s = slot(ss)
            pts = 3 if gf > ga else 1 if gf == ga else 0
            s["played"] += 1; s["pts"] += pts; s["gf"] += gf; s["ga"] += ga
            if has_xg:
                s["xg_games"] += 1; s["cov_pts"] += pts; s["xpts"] += xp
                s["gf_cov"] += gf; s["ga_cov"] += ga; s["xgf"] += x_for; s["xga"] += x_ag

    order = sorted(agg, key=lambda k: (agg[k]["pts"], agg[k]["gf"] - agg[k]["ga"], agg[k]["gf"]), reverse=True)
    rank_actual = {ss: i + 1 for i, ss in enumerate(order)}
    eligible = [ss for ss in order if agg[ss]["xg_games"] >= _XGLUCK_MIN_GAMES]
    by_xg = sorted(eligible, key=lambda k: agg[k]["xpts"] / agg[k]["xg_games"], reverse=True)
    rank_xg = {ss: i + 1 for i, ss in enumerate(by_xg)}
    rank_act_el = {ss: i + 1 for i, ss in enumerate(eligible)}   # 비교용: xG 순위와 같은 모집단

    teams = []
    for ss in order:
        s, t = agg[ss], info[ss]
        g = s["xg_games"]
        item = {"id": t["id"], "name": t["name"], "short": t.get("short", t["name"]),
                "emblem": t.get("emblem"), "primary": t.get("primary"),
                "played": s["played"], "pts": s["pts"], "gd": s["gf"] - s["ga"],
                "rank_actual": rank_actual[ss], "xg_games": g, "eligible": ss in rank_xg}
        if g:
            item.update({"cov_pts": s["cov_pts"], "xpts": round(s["xpts"], 1),
                         "ppg": round(s["cov_pts"] / g, 2), "xppg": round(s["xpts"] / g, 2),
                         "gf_pg": round(s["gf_cov"] / g, 2), "xgf_pg": round(s["xgf"] / g, 2),
                         "ga_pg": round(s["ga_cov"] / g, 2), "xga_pg": round(s["xga"] / g, 2)})
        if item["eligible"]:
            luck = item["ppg"] - item["xppg"]
            item.update({"rank_xg": rank_xg[ss], "rank_gap": rank_act_el[ss] - rank_xg[ss],
                         "luck_ppg": round(luck, 2),
                         "luck": "lucky" if luck >= _XGLUCK_PPG_BAND else "unlucky" if luck <= -_XGLUCK_PPG_BAND else "fair"})
        teams.append(item)

    total = sum(1 for r in rows if r[0] in info and r[1] in info)
    warnings = []
    if not eligible:
        warnings.append("이 시즌·리그는 xG 데이터가 부족해 운 보정 순위를 계산할 수 없습니다.")
    elif total and with_xg / total < 0.6:
        warnings.append(f"xG가 있는 경기가 {with_xg}/{total}경기뿐입니다. 팀마다 비교 경기 집합이 달라 일정 난이도 차이가 섞일 수 있습니다.")
    return jsonify({"league": label, "year": year, "matches": total, "matches_with_xg": with_xg,
                    "min_games": _XGLUCK_MIN_GAMES, "ppg_band": _XGLUCK_PPG_BAND,
                    "teams": teams, "warnings": warnings})


_REST_MAX_GAP_DAYS = 21     # 이보다 긴 공백(시즌 시작·A매치 브레이크)은 '휴식일'로 보지 않음
_REST_SHORT_DAYS = 3.5      # '3일 이하 휴식' 경계(경기 시각 차이를 일 단위 실수로 비교)


def _rest_stat(recs):
    """팀-경기 레코드 리스트 → 경기수·PPG(±95% CI)·득실·승률. 표본 1 이하면 CI 0."""
    n = len(recs)
    if not n:
        return {"n": 0, "ppg": None, "ci": None, "gf": None, "ga": None, "win_pct": None}
    pts = [r["pts"] for r in recs]
    m = sum(pts) / n
    sd = math.sqrt(sum((p - m) ** 2 for p in pts) / (n - 1)) if n > 1 else 0.0
    return {"n": n, "ppg": round(m, 2), "ci": round(1.96 * sd / math.sqrt(n), 2) if n > 1 else None,
            "gf": round(sum(r["gf"] for r in recs) / n, 2), "ga": round(sum(r["ga"] for r in recs) / n, 2),
            "win_pct": round(sum(1 for r in recs if r["pts"] == 3) / n * 100, 1), "_sd": sd}


def _rest_compare(a, b):
    """두 그룹 PPG 차(a−b)와 z값(Welch). 표본 부족이면 None."""
    if a["n"] < 20 or b["n"] < 20:
        return None
    se = math.sqrt(a["_sd"] ** 2 / a["n"] + b["_sd"] ** 2 / b["n"])
    if se == 0:
        return None
    d = a["ppg"] - b["ppg"]
    return {"diff": round(d, 2), "z": round(d / se, 1), "significant": abs(d / se) >= 1.96}


@app.route("/api/insights/rest-effect")
@cached_response(ttl=3600)
def insights_rest_effect():
    """휴식일·연전이 실제 성적에 영향을 주는지 — 리그 전체 경기 대상 통계 검증.
    휴식일 = 같은 리그의 직전 경기와의 간격(컵·ACL 미반영). 영향이 없으면 없다고 판정한다."""
    league = (request.args.get("league") or "k1").lower()
    if league not in ("k1", "k2"):
        return jsonify({"error": "league must be k1 or k2"}), 400
    label = "K1" if league == "k1" else "K2"
    tid = _LEAGUE_TID_BY_KEY[label]
    year = (request.args.get("year") or "all").strip()
    if year != "all" and not year.isdigit():
        year = "all"

    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute("""
            SELECT home_team_id, away_team_id, date_ts, home_score, away_score FROM events
            WHERE tournament_id = ? AND home_score IS NOT NULL AND away_score IS NOT NULL
            ORDER BY date_ts
        """, (tid,)).fetchall()
    finally:
        conn.close()

    y_lo, y_hi = _year_range(year) if year != "all" else (None, None)
    last, hist, recs, home_recs = {}, {}, [], []
    for h, a, ts, hs, as_ in rows:
        rest, cong = {}, {}
        for t in (h, a):
            gap = (ts - last[t]) / 86400 if t in last else None
            rest[t] = gap if gap is not None and gap <= _REST_MAX_GAP_DAYS else None
            cong[t] = sum(1 for x in hist.get(t, []) if ts - x <= 14 * 86400)
        if y_lo is None or y_lo <= ts < y_hi:
            for t, o, gf, ga, is_home in ((h, a, hs, as_, 1), (a, h, as_, hs, 0)):
                if rest[t] is None:
                    continue
                r = {"rest": rest[t], "orest": rest[o], "cong": cong[t], "gf": gf, "ga": ga,
                     "pts": 3 if gf > ga else 1 if gf == ga else 0}
                recs.append(r)
                if is_home:
                    home_recs.append(r)
        for t in (h, a):
            last[t] = ts
            hist.setdefault(t, []).append(ts)

    short = _rest_stat([r for r in recs if r["rest"] <= _REST_SHORT_DAYS])
    mid = _rest_stat([r for r in recs if _REST_SHORT_DAYS < r["rest"] < 6.5])
    long_ = _rest_stat([r for r in recs if r["rest"] >= 6.5])
    normal = _rest_stat([r for r in recs if r["rest"] > _REST_SHORT_DAYS])
    cmp_short = _rest_compare(short, normal)

    # 휴식 격차 — 홈팀 시점(경기당 1건이라 중복 없음)
    gap_groups = (("home_more", "홈이 2일↑ 더 쉼", lambda r: r["orest"] is not None and r["rest"] - r["orest"] >= 2),
                  ("even", "비슷 (±1일)", lambda r: r["orest"] is not None and abs(r["rest"] - r["orest"]) < 2),
                  ("away_more", "원정이 2일↑ 더 쉼", lambda r: r["orest"] is not None and r["rest"] - r["orest"] <= -2))
    gaps = [{"key": k, "label": lb, **{x: v for x, v in _rest_stat([r for r in home_recs if f(r)]).items() if x != "_sd"}}
            for k, lb, f in gap_groups]
    gs = {k: _rest_stat([r for r in home_recs if f(r)]) for k, _lb, f in gap_groups}
    cmp_gap = _rest_compare(gs["home_more"], gs["away_more"])

    cong_groups = (("low", "14일 내 0~1경기", lambda r: r["cong"] <= 1), ("mid", "14일 내 2경기", lambda r: r["cong"] == 2),
                   ("high", "14일 내 3경기↑", lambda r: r["cong"] >= 3))
    cs = {k: _rest_stat([r for r in recs if f(r)]) for k, _lb, f in cong_groups}
    congestion = [{"key": k, "label": lb, **{x: v for x, v in cs[k].items() if x != "_sd"}} for k, lb, _f in cong_groups]
    cmp_cong = _rest_compare(cs["high"], cs["low"])

    def clean(s):
        return {k: v for k, v in s.items() if k != "_sd"}

    def verdict():
        sig = [c for c in (cmp_short, cmp_gap, cmp_cong) if c and c["significant"]]
        if cmp_short is None:
            return {"level": "insufficient", "text": "표본이 부족해 판정할 수 없습니다."}
        if not sig:
            return {"level": "none", "text": "휴식일·연전이 성적에 영향을 준다는 통계적 근거는 확인되지 않았습니다 (차이가 표본 오차 범위 안)."}
        worst = max(sig, key=lambda c: abs(c["z"]))
        return {"level": "some", "text": f"일부 항목에서 유의한 차이가 있습니다 (PPG {worst['diff']:+.2f}, z={worst['z']:+.1f})."}

    total_matches = len(recs)
    warnings = []
    if short["n"] < 60:
        warnings.append(f"3일 이하 휴식 표본이 {short['n']}건뿐이라 오차가 큽니다.")
    return jsonify({
        "league": label, "year": year, "team_matches": total_matches,
        "buckets": [{"key": "short", "label": "3일 이하", **clean(short)},
                    {"key": "mid", "label": "4~6일", **clean(mid)},
                    {"key": "long", "label": "7일 이상", **clean(long_)}],
        "short_vs_normal": cmp_short, "gap": gaps, "gap_compare": cmp_gap,
        "congestion": congestion, "congestion_compare": cmp_cong,
        "verdict": verdict(), "warnings": warnings,
        "limits": "휴식일은 같은 리그 직전 경기 기준 — 컵·ACL 등 다른 대회는 반영되지 않음",
    })


# ── 신규 인사이트 4종 (2026-11-03): 득점 의존도 · 선발 로테이션 · 득점 직후 실점 · 패스 허브 의존도 ──────────
# 공통 원칙: 이미 수집된 데이터만 사용 · 소표본은 숨기지 않고 n 을 함께 노출 · 상관≠인과 문구를 limits 에 명시.
_INS_MIN_GAMES = 8           # 팀 단위 표 노출 최소 경기 수
_INS_MIN_GOALS = 10          # 득점 의존도 판정 최소 득점(자책골 제외)
_ACE_MIN_WITHOUT = 3         # 에이스 비선발 경기 PPG 를 보여 줄 최소 표본
_AFTERMATH_WINDOW = 10       # '득점 직후' = 다음 N분
_AFTERMATH_END = 95          # 경기 종료 근사(후반 추가시간 포함) — 기대값 계산 시 창이 경기 끝을 넘지 않게 자름
_ROT_HIGH = 4                # 직전 경기 대비 선발 4명↑ 교체 = 대폭 로테이션
_ROT_STABLE = 2              # 2명↓ = 안정
_ROT_CORE_PCT = 0.7          # 팀 경기의 70%↑ 선발 = '고정 주전'


def _ins_scope():
    """공통 쿼리 파라미터 → (label, tid, year, ycond, yp). league 가 잘못되면 None (호출부에서 400)."""
    league = (request.args.get("league") or "k1").lower()
    if league not in ("k1", "k2"):
        return None
    label = "K1" if league == "k1" else "K2"
    year = (request.args.get("year") or "all").strip()
    if year != "all" and not year.isdigit():
        year = "all"
    ycond, yp = "", ()
    if year != "all":
        lo, hi = _year_range(year)
        ycond, yp = " AND e.date_ts >= ? AND e.date_ts < ?", (lo, hi)
    return label, _LEAGUE_TID_BY_KEY[label], year, ycond, yp


def _norm_kname(s):
    """포털 라인업 표기 차이 흡수: 주장 표기 '(c)'·공백 제거."""
    return re.sub(r"\(c\)|\s", "", s or "")


def _ins_events(conn, tid, ycond, yp):
    return conn.execute(
        "SELECT e.id, e.home_team_id, e.away_team_id, e.date_ts, e.home_score, e.away_score FROM events e "
        "WHERE e.tournament_id = ? AND e.home_score IS NOT NULL AND e.away_score IS NOT NULL" + ycond +
        " ORDER BY e.date_ts, e.id", (tid, *yp)).fetchall()


def _ins_pts(gf, ga):
    return 3 if gf > ga else 1 if gf == ga else 0


def _ins_starters(conn, tid, ycond, yp):
    """포털 라인업(선발 11, 전 경기 100% 수록) → {(event_id, 'home'|'away'): {정규화 이름}}"""
    out = {}
    for ev, side, nm in conn.execute(
            "SELECT l.sofa_event_id, l.side, l.player_name FROM kleague_lineup l JOIN events e ON e.id = l.sofa_event_id "
            "WHERE e.tournament_id = ? AND l.is_starter = 1" + ycond, (tid, *yp)):
        out.setdefault((ev, side), set()).add(_norm_kname(nm))
    return out


@app.route("/api/insights/storylines")
@cached_response(ttl=3600)
def insights_storylines():
    """리그 화제 포인트 — 팀 흐름(상승·하락세, 진행 중인 연속 기록, 홈·원정 괴리, 막판 집중력)과
    선수 발굴(공식 평점 상승세, 적게 뛰고도 공격 포인트가 높은 선수)을 '한 줄 해석 + 근거 수치' 카드로 만든다.
    모든 카드는 임계값을 넘을 때만 만들고(억지 문장 금지), 근거 수치와 표본 수를 함께 준다."""
    sc = _ins_scope()
    if sc is None:
        return jsonify({"error": "league must be k1 or k2"}), 400
    label, tid, year, ycond, yp = sc
    info = {t["sofascore_id"]: t for t in TEAMS if t.get("league") == label}
    short = lambda t: info[t].get("short", info[t]["name"]) if t in info else str(t)

    conn = sqlite3.connect(DB_PATH)
    try:
        evs = _ins_events(conn, tid, ycond, yp)
        late = conn.execute(
            "SELECT e.home_team_id, e.away_team_id, g.is_home, g.minute, IFNULL(g.added_time,0) FROM goal_events g "
            "JOIN events e ON e.id = g.event_id WHERE e.tournament_id = ? AND e.home_score IS NOT NULL" + ycond,
            (tid, *yp)).fetchall()
        has_kpm = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kleague_player_match'").fetchone())
        prow = conn.execute(
            "SELECT k.player_kid, k.player_name, k.team_id, e.date_ts, k.minutes, k.goals, k.assists, k.point "
            "FROM kleague_player_match k JOIN events e ON e.id = k.event_id "
            "WHERE e.tournament_id = ? AND e.home_score IS NOT NULL" + ycond + " ORDER BY e.date_ts",
            (tid, *yp)).fetchall() if has_kpm else []
    finally:
        conn.close()

    seq = {}                                   # 팀 → [(gf, ga, is_home)] 시간순
    for _eid, h, a, _ts, hs, as_ in evs:
        seq.setdefault(h, []).append((hs, as_, True))
        seq.setdefault(a, []).append((as_, hs, False))
    seq = {t: v for t, v in seq.items() if t in info}

    def trail(rows, pred):
        n = 0
        for r in reversed(rows):
            if not pred(r):
                break
            n += 1
        return n

    ppg = lambda rows: sum(_ins_pts(r[0], r[1]) for r in rows) / len(rows) if rows else 0.0
    team_cards, player_cards = [], []

    # ① 최근 5경기 흐름 (상승·하락세)
    moves = []
    for t, rows in seq.items():
        if len(rows) >= 10:
            l5 = rows[-5:]
            moves.append((ppg(l5) - ppg(rows), t, rows, l5))
    for diff, t, rows, l5 in sorted(moves, key=lambda x: -x[0])[:2]:
        if diff >= 0.8:
            gf5, ga5 = sum(r[0] for r in l5) / 5, sum(r[1] for r in l5) / 5
            gfs, gas = sum(r[0] for r in rows) / len(rows), sum(r[1] for r in rows) / len(rows)
            team_cards.append({"kind": "rising", "team": short(t), "score": 80 + diff * 5,
                "text": f"{_j(short(t), 0)} 최근 5경기 승점 {sum(_ins_pts(r[0], r[1]) for r in l5)}점으로 시즌 평균보다 경기당 {diff:.1f}점 더 따내는 상승세.",
                "evidence": f"경기당 승점 {ppg(rows):.2f} → {ppg(l5):.2f} · 득점 {gfs:.1f} → {gf5:.1f} · 실점 {gas:.1f} → {ga5:.1f} (시즌 {len(rows)}경기)"})
    for diff, t, rows, l5 in sorted(moves, key=lambda x: x[0])[:2]:
        if diff <= -0.8:
            gf5, ga5 = sum(r[0] for r in l5) / 5, sum(r[1] for r in l5) / 5
            gfs, gas = sum(r[0] for r in rows) / len(rows), sum(r[1] for r in rows) / len(rows)
            team_cards.append({"kind": "falling", "team": short(t), "score": 78 + abs(diff) * 5,
                "text": f"{_j(short(t), 0)} 최근 5경기 승점 {sum(_ins_pts(r[0], r[1]) for r in l5)}점에 그쳐 시즌 평균보다 경기당 {abs(diff):.1f}점 덜 따내는 하락세.",
                "evidence": f"경기당 승점 {ppg(rows):.2f} → {ppg(l5):.2f} · 득점 {gfs:.1f} → {gf5:.1f} · 실점 {gas:.1f} → {ga5:.1f} (시즌 {len(rows)}경기)"})

    # ② 진행 중인 연속 기록 (종류별 1위 팀)
    streak_defs = [
        ("win_streak", "연승", lambda r: r[0] > r[1], 3, "{t} {n}연승 행진 중"),
        ("unbeaten", "무패", lambda r: r[0] >= r[1], 6, "{t} {n}경기 연속 무패"),
        ("clean_sheet", "무실점", lambda r: r[1] == 0, 3, "{t} {n}경기 연속 무실점 — 가장 단단한 수비"),
        ("scoring_run", "득점", lambda r: r[0] >= 1, 10, "{t} {n}경기 연속 득점"),
        ("losing", "연패", lambda r: r[0] < r[1], 3, "{t} {n}연패 — 반등이 급하다"),
        ("winless", "무승", lambda r: r[0] <= r[1], 6, "{t} {n}경기째 승리가 없다"),
    ]
    losing_team = None
    for kind, nm_, pred, thr, tpl in streak_defs:
        best = max(((trail(rows, pred), t) for t, rows in seq.items()), default=(0, None))
        if kind == "losing" and best[0] >= thr:
            losing_team = best[1]
        if kind == "winless" and best[1] == losing_team:
            continue                      # 같은 팀의 연패와 무승 기록은 한 번만 말한다
        if best[1] is not None and best[0] >= thr:
            tied = [short(t) for t, rows in seq.items() if trail(rows, pred) == best[0]]
            extra = f" (공동: {', '.join(tied)})" if len(tied) > 1 else ""
            team_cards.append({"kind": kind, "team": short(best[1]), "score": 60 + min(best[0], 12),
                "text": tpl.format(t=short(best[1]), n=best[0]) + ".",
                "evidence": f"현재 진행 중인 {nm_} 기록 리그 최장{extra}"})

    # ③ 홈·원정 괴리
    gaps = []
    for t, rows in seq.items():
        hm, aw = [r for r in rows if r[2]], [r for r in rows if not r[2]]
        if len(hm) >= 6 and len(aw) >= 6:
            gaps.append((ppg(hm) - ppg(aw), t, hm, aw))
    if gaps:
        g, t, hm, aw = max(gaps, key=lambda x: x[0])
        if g >= 1.0:
            team_cards.append({"kind": "fortress", "team": short(t), "score": 66 + g * 3,
                "text": f"{_j(short(t), 0)} 홈에서만 강하다 — 원정보다 경기당 {g:.1f}점을 더 딴다.",
                "evidence": f"홈 {ppg(hm):.2f}점/경기 ({len(hm)}경기) vs 원정 {ppg(aw):.2f}점/경기 ({len(aw)}경기)"})
        g, t, hm, aw = min(gaps, key=lambda x: x[0])
        if g <= -0.4:
            team_cards.append({"kind": "road_warrior", "team": short(t), "score": 64 + abs(g) * 3,
                "text": f"{_j(short(t), 0)} 오히려 원정에서 더 잘한다 — 홈보다 경기당 {abs(g):.1f}점이 높다.",
                "evidence": f"홈 {ppg(hm):.2f}점/경기 ({len(hm)}경기) vs 원정 {ppg(aw):.2f}점/경기 ({len(aw)}경기)"})

    # ④ 막판 집중력 (80분 이후 득점 비중)
    tot, lt = {}, {}
    for h, a, is_home, minute, added in late:
        team = h if is_home else a
        if team not in info:
            continue
        tot[team] = tot.get(team, 0) + 1
        if (minute or 0) + (added or 0) >= 80:
            lt[team] = lt.get(team, 0) + 1
    cand = [(lt.get(t, 0) / n, t, lt.get(t, 0), n) for t, n in tot.items() if n >= 12]
    if cand:
        r, t, k, n = max(cand)
        if r >= 0.25:
            team_cards.append({"kind": "late_goals", "team": short(t), "score": 64 + r * 20,
                "text": f"{_j(short(t), 0)} 마지막 10분에 강하다 — 득점의 {r * 100:.0f}%가 80분 이후에 나왔다.",
                "evidence": f"80분 이후 {k}골 / 전체 {n}골 (리그 평균 {sum(lt.values()) / max(1, sum(tot.values())) * 100:.0f}%)"})

    # ⑤ 선수 발굴 (공식 기록: 평점 상승세 · 적게 뛰고도 공격 포인트 효율이 높은 선수)
    by_p = {}
    for kid, nm_, tm, ts, mins, g, a, pt in prow:
        by_p.setdefault(kid, []).append((nm_, tm, ts, mins or 0, g or 0, a or 0, pt))
    rising, gems = [], []
    for kid, rows in by_p.items():
        nm_, tm = rows[-1][0], rows[-1][1]
        if tm not in info:
            continue
        pts = [r[6] for r in rows if r[6]]
        if len(rows) >= 8 and len(pts) >= 8:
            l5 = pts[-5:]
            d = sum(l5) / len(l5) - sum(pts) / len(pts)
            rising.append((d, nm_, tm, sum(l5) / len(l5), sum(pts) / len(pts), len(rows)))
        mins = sum(r[3] for r in rows)
        ga = sum(r[4] + r[5] for r in rows)
        if 300 <= mins <= 1200 and ga >= 4:
            gems.append((ga / mins * 90, nm_, tm, ga, mins, len(rows)))
    for d, nm_, tm, l5, sv, n in sorted(rising, reverse=True)[:3]:
        if d >= 0.5:
            player_cards.append({"kind": "player_rising", "team": short(tm), "score": 70 + d * 10,
                "text": f"{nm_}({short(tm)}) 최근 5경기 공식 평점은 {l5:.2f}, 시즌 평균({sv:.2f})보다 {d:.2f} 높다 — 물오른 폼.",
                "evidence": f"공식 평점 {sv:.2f} → {l5:.2f} (시즌 {n}경기 · 공식 playerPoint 기준)"})
    for per90, nm_, tm, ga, mins, n in sorted(gems, reverse=True)[:3]:
        player_cards.append({"kind": "player_gem", "team": short(tm), "score": 68 + per90 * 5,
            "text": f"{nm_}({short(tm)}) {mins}분만 뛰고 공격 포인트 {ga}개 — 90분당 {per90:.2f}로 출전 시간 대비 효율이 높다.",
            "evidence": f"{n}경기 · {mins}분 · 득점+도움 {ga} (출전 300~1,200분 선수 중, 소표본 주의)"})

    cards = sorted(team_cards, key=lambda c: -c["score"]) + sorted(player_cards, key=lambda c: -c["score"])
    return jsonify({
        "league": label, "year": year, "cards": cards[:14],
        "counts": {"team": len(team_cards), "player": len(player_cards)},
        "limits": "최근 5경기·소표본은 우연의 영향이 크다 · 선수 지표는 공식 기록(2025~) 기준이며 평점 산식이 SofaScore와 다르다 · 상관일 뿐 인과가 아님",
    })


@app.route("/api/insights/scoring-dependence")
@cached_response(ttl=3600)
def insights_scoring_dependence():
    """득점 의존도 — 팀 득점(자책골 제외) 중 1·2위 득점자 비중 + 에이스(팀 득점 1위) 선발 여부별 팀 PPG.
    선발 여부는 포털 라인업(이름) 매칭이라 100% 수록이지만 이름이 안 맞는 경기는 제외한다."""
    sc = _ins_scope()
    if sc is None:
        return jsonify({"error": "league must be k1 or k2"}), 400
    label, tid, year, ycond, yp = sc
    info = {t["sofascore_id"]: t for t in TEAMS if t.get("league") == label}
    conn = sqlite3.connect(DB_PATH)
    try:
        evs = _ins_events(conn, tid, ycond, yp)
        goals = conn.execute(
            "SELECT g.event_id, g.is_home, g.player_id, g.player_name FROM goal_events g JOIN events e ON e.id = g.event_id "
            "WHERE e.tournament_id = ? AND e.home_score IS NOT NULL AND g.is_own_goal = 0" + ycond, (tid, *yp)).fetchall()
        plist = conn.execute("SELECT id, team_id, name, name_ko FROM players").fetchall()
        starters = _ins_starters(conn, tid, ycond, yp)
    finally:
        conn.close()

    by_name, pinfo = {}, {}      # (팀, 이름) -> [선수 ID...] — name_ko 가 같은 선수가 한 팀에 여럿일 수 있다(실데이터)
    for pid, ptid, nm, nk in plist:
        pinfo[pid] = (nm, nk)
        for n in {x for x in (nm, nk) if x}:
            by_name.setdefault((ptid, _norm_kname(n)), []).append(pid)

    evmap = {e[0]: e for e in evs}
    known = {}                   # 팀별로 ID 가 확정된 득점자 — 이름만 있는 득점을 이 ID 들에 우선 연결
    for ev, is_home, pid, _pn in goals:
        e = evmap.get(ev)
        if e and pid:
            known.setdefault(e[1] if is_home else e[2], set()).add(pid)
    cnt, disp = {}, {}
    for ev, is_home, pid, pname in goals:
        e = evmap.get(ev)
        if not e:
            continue
        team = e[1] if is_home else e[2]
        key = pid
        if key is None:
            cands = by_name.get((team, _norm_kname(pname)), [])
            key = next((c for c in cands if c in known.get(team, ())), cands[0] if cands else None)
        if key is None:
            key = "n:" + _norm_kname(pname)
        cnt.setdefault(team, {})
        cnt[team][key] = cnt[team].get(key, 0) + 1
        if key not in disp:
            nm, nk = pinfo.get(key, (None, None)) if not isinstance(key, str) else (None, None)
            disp[key] = nk or pname or nm or "?"

    games = {}
    for ev, h, a, _ts, hs, as_ in evs:
        games.setdefault(h, []).append((ev, "home", _ins_pts(hs, as_)))
        games.setdefault(a, []).append((ev, "away", _ins_pts(as_, hs)))

    teams = []
    for t, tinfo in info.items():
        g = games.get(t, [])
        c = cnt.get(t, {})
        total = sum(c.values())
        ranked = sorted(c.items(), key=lambda kv: (-kv[1], str(kv[0])))
        top = [{"name": disp[k], "goals": v, "share": round(v / total * 100, 1)} for k, v in ranked[:2]] if total else []
        item = {"id": t, "short": tinfo.get("short", tinfo["name"]), "games": len(g), "goals": total, "scorers": len(c),
                "top": top, "top1_share": top[0]["share"] if top else None,
                "top2_share": round(sum(x["goals"] for x in top) / total * 100, 1) if total else None,
                "eligible": len(g) >= _INS_MIN_GAMES and total >= _INS_MIN_GOALS, "ace": None}
        if item["eligible"]:
            ace_key = ranked[0][0]
            nm, nk = pinfo.get(ace_key, (None, None)) if not isinstance(ace_key, str) else (None, None)
            aliases = {_norm_kname(x) for x in (nm, nk, disp[ace_key]) if x}
            w, wo = [], []
            for ev, side, pts in g:
                st = starters.get((ev, side))
                if not st or len(st) < 11:
                    continue          # 라인업 미확인 경기는 어느 쪽에도 넣지 않는다
                (w if aliases & st else wo).append(pts)
            item["ace"] = {"name": disp[ace_key], "goals": ranked[0][1], "n_with": len(w), "n_without": len(wo),
                           "ppg_with": round(sum(w) / len(w), 2) if w else None,
                           "ppg_without": round(sum(wo) / len(wo), 2) if len(wo) >= _ACE_MIN_WITHOUT else None}
        teams.append(item)

    elig = [t for t in teams if t["eligible"]]
    teams.sort(key=lambda t: (-(t["top1_share"] if t["eligible"] else -1), t["short"]))
    lg1 = round(sum(t["top1_share"] for t in elig) / len(elig), 1) if elig else None
    lg2 = round(sum(t["top2_share"] for t in elig) / len(elig), 1) if elig else None
    warnings = []
    if not elig:
        warnings.append(f"{_INS_MIN_GAMES}경기·{_INS_MIN_GOALS}득점 이상인 팀이 없어 판정할 수 없습니다.")
    return jsonify({
        "league": label, "year": year, "teams": teams, "league_top1_share": lg1, "league_top2_share": lg2,
        "min_games": _INS_MIN_GAMES, "min_goals": _INS_MIN_GOALS, "min_without": _ACE_MIN_WITHOUT, "warnings": warnings,
        "limits": "득점자 식별은 선수 ID 우선·없으면 이름 매칭이라 드물게 같은 선수가 둘로 갈릴 수 있음 · 에이스 비선발 경기는 부상·징계·로테이션이 섞여 인과가 아님 · 소표본",
    })


@app.route("/api/insights/rotation")
@cached_response(ttl=3600)
def insights_rotation():
    """선발 로테이션 — 직전 경기 대비 선발 교체 인원(포털 라인업, 같은 리그 직전 경기 기준)과 성적의 관계.
    팀별 평균 변경 인원·고정 주전 수, 리그 전체에서 대폭 로테이션(4명↑) vs 안정(2명↓) PPG 비교."""
    sc = _ins_scope()
    if sc is None:
        return jsonify({"error": "league must be k1 or k2"}), 400
    label, tid, year, ycond, yp = sc
    info = {t["sofascore_id"]: t for t in TEAMS if t.get("league") == label}
    conn = sqlite3.connect(DB_PATH)
    try:
        # 연도 필터와 무관하게 직전 경기를 찾아야 하므로 전 시즌 로드 후 집계 구간만 거른다
        all_evs = _ins_events(conn, tid, "", ())
        starters = _ins_starters(conn, tid, "", ())
    finally:
        conn.close()
    y_lo, y_hi = _year_range(year) if year != "all" else (None, None)

    prev, per_team, recs = {}, {}, []
    for ev, h, a, ts, hs, as_ in all_evs:
        for t, side, gf, ga in ((h, "home", hs, as_), (a, "away", as_, hs)):
            cur = starters.get((ev, side))
            if not cur or len(cur) != 11:
                prev[t] = None            # 라인업 공백을 건너뛰어 비교하지 않는다
                continue
            p, p_ts = prev.get(t) or (None, None)
            if p is not None and (ts - p_ts) / 86400 > _REST_MAX_GAP_DAYS:
                p = None                  # 시즌 시작·긴 휴식기 뒤 첫 경기는 직전 경기와 비교하지 않는다
            in_range = y_lo is None or y_lo <= ts < y_hi
            if in_range:
                per_team.setdefault(t, {"lineups": [], "chg": [], "tl": []})["lineups"].append(cur)
            if p is not None and in_range:
                chg = 11 - len(cur & p)
                per_team[t]["chg"].append((chg, _ins_pts(gf, ga)))
                # 차트 개편(2026-11-06): 팀별 경기 타임라인 — 로테이션 그리드용 (additive)
                per_team[t]["tl"].append({"ts": ts, "changes": chg, "pts": _ins_pts(gf, ga)})
                recs.append({"chg": chg, "pts": _ins_pts(gf, ga), "gf": gf, "ga": ga})
            prev[t] = (cur, ts)

    teams = []
    for t, tinfo in info.items():
        d = per_team.get(t)
        if not d or not d["chg"]:
            teams.append({"id": t, "short": tinfo.get("short", tinfo["name"]), "matches": 0, "eligible": False})
            continue
        chg = d["chg"]
        n_l = len(d["lineups"])
        starts = {}
        for s in d["lineups"]:
            for nm in s:
                starts[nm] = starts.get(nm, 0) + 1
        hi = [p for c, p in chg if c >= _ROT_HIGH]
        teams.append({"id": t, "short": tinfo.get("short", tinfo["name"]), "matches": len(chg),
                      "eligible": len(chg) >= _INS_MIN_GAMES,
                      "avg_changes": round(sum(c for c, _ in chg) / len(chg), 2),
                      "core_size": sum(1 for v in starts.values() if v / n_l >= _ROT_CORE_PCT),
                      "high_n": len(hi), "high_ppg": round(sum(hi) / len(hi), 2) if len(hi) >= 3 else None,
                      "timeline": sorted(d["tl"], key=lambda c: c["ts"])})
    teams.sort(key=lambda t: (-(t.get("avg_changes") or -1) if t["eligible"] else 99, t["short"]))

    stable = _rest_stat([r for r in recs if r["chg"] <= _ROT_STABLE])
    mid = _rest_stat([r for r in recs if _ROT_STABLE < r["chg"] < _ROT_HIGH])
    high = _rest_stat([r for r in recs if r["chg"] >= _ROT_HIGH])
    cmp_ = _rest_compare(high, stable)
    clean = lambda s: {k: v for k, v in s.items() if k != "_sd"}   # noqa: E731
    if cmp_ is None:
        verdict = {"level": "insufficient", "text": "표본이 부족해 판정할 수 없습니다."}
    elif cmp_["significant"]:
        verdict = {"level": "some", "text": f"대폭 로테이션 경기의 PPG가 안정 경기보다 {cmp_['diff']:+.2f} (z={cmp_['z']:+.1f})로 통계적으로 유의합니다."}
    else:
        verdict = {"level": "none", "text": "대폭 로테이션이 성적에 영향을 준다는 통계적 근거는 확인되지 않았습니다 (차이가 표본 오차 범위)."}
    warnings = []
    if high["n"] < 30:
        warnings.append(f"대폭 로테이션 표본이 {high['n']}건뿐이라 오차가 큽니다.")
    return jsonify({
        "league": label, "year": year, "team_matches": len(recs), "teams": teams,
        "buckets": [{"key": "stable", "label": f"안정 (선발 {_ROT_STABLE}명↓ 교체)", **clean(stable)},
                    {"key": "mid", "label": (f"보통 ({_ROT_STABLE + 1}명 교체)" if _ROT_STABLE + 1 == _ROT_HIGH - 1 else f"보통 ({_ROT_STABLE + 1}~{_ROT_HIGH - 1}명 교체)"), **clean(mid)},
                    {"key": "high", "label": f"대폭 ({_ROT_HIGH}명↑ 교체)", **clean(high)}],
        "high_vs_stable": cmp_, "verdict": verdict, "warnings": warnings, "min_games": _INS_MIN_GAMES,
        "limits": "직전 경기는 같은 리그 기준(컵·ACL 미반영) · 로테이션은 연전·부상·징계·직전 결과에 따라 달라져 인과가 아님 · 선발 비교는 포털 라인업 이름 기준",
    })


_OPP_TIER_MIN = 3            # 상대 등급(상위·중위·하위)별 PPG 를 보여 줄 최소 경기 수

# 실점 약점 지도 — 슈팅맵 좌표: x = 골라인에서의 거리(PK 지점 평균 x≈10.9), y = 폭 0~100%.
# 경기장 규격(105×68m) 기준: 6야드 박스 5.5m·폭 18.3m(→ y 36.5~63.5), 페널티 박스 16.5m.
_WEAK_ZONES = (("goalmouth", "골문 앞"), ("box_center", "박스 중앙"), ("box_wide", "박스 측면"),
               ("out_center", "중거리 정면"), ("out_wide", "중거리 측면"))
_WEAK_SITS = (("open", "오픈 플레이"), ("counter", "역습"), ("setpiece", "세트피스"), ("penalty", "PK"))
_WEAK_Z = 2.0                # 리그 평균 대비 허용 슈팅이 |z|≥2 일 때만 약점/강점으로 표시


_WEAK_SIX_X, _WEAK_SIX_Y = 5.5, (36.5, 63.5)     # 6야드 박스 깊이(m)·폭(%)
_WEAK_BOX_X = 16.5                              # 페널티 박스 깊이(m)
_WEAK_MID_Y = (30, 70)                          # '중앙' 폭(%)
_WEAK_DRAW_X = 40                               # 지도 표시 상한(m) — 판정과 무관, 그림용
# 차트 개편(2026-11-06): 실점 약점 지도 구역 사각형 — _weak_zone 과 같은 상수에서 생성, 배열 앞쪽이 우선 (additive)
_WEAK_GEOM = (
    ("goalmouth", 0, _WEAK_SIX_X, _WEAK_SIX_Y[0], _WEAK_SIX_Y[1]),
    ("box_center", 0, _WEAK_BOX_X, _WEAK_MID_Y[0], _WEAK_MID_Y[1]),
    ("box_wide", 0, _WEAK_BOX_X, 0, _WEAK_MID_Y[0]),
    ("box_wide", 0, _WEAK_BOX_X, _WEAK_MID_Y[1], 100),
    ("out_center", _WEAK_BOX_X, _WEAK_DRAW_X, _WEAK_MID_Y[0], _WEAK_MID_Y[1]),
    ("out_wide", _WEAK_BOX_X, _WEAK_DRAW_X, 0, _WEAK_MID_Y[0]),
    ("out_wide", _WEAK_BOX_X, _WEAK_DRAW_X, _WEAK_MID_Y[1], 100),
)
_WEAK_GEOM_JSON = [{"key": k, "x0": x0, "x1": x1, "y0": y0, "y1": y1} for k, x0, x1, y0, y1 in _WEAK_GEOM]


def _weak_zone(x, y):
    if x is None or y is None:
        return None
    if x < _WEAK_SIX_X and _WEAK_SIX_Y[0] <= y <= _WEAK_SIX_Y[1]:
        return "goalmouth"
    if x < _WEAK_BOX_X:
        return "box_center" if _WEAK_MID_Y[0] <= y <= _WEAK_MID_Y[1] else "box_wide"
    return "out_center" if _WEAK_MID_Y[0] <= y <= _WEAK_MID_Y[1] else "out_wide"


def _weak_sit(sit):
    if sit in ("regular", "assisted"):
        return "open"
    if sit == "fast-break":
        return "counter"
    if sit == "penalty":
        return "penalty"
    if sit in ("corner", "free-kick", "set-piece", "throw-in-set-piece"):
        return "setpiece"
    return None


@app.route("/api/insights/defensive-weakness")
@cached_response(ttl=3600)
def insights_defensive_weakness():
    """실점 약점 지도 (2026-11-05) — 팀이 '어디서·어떤 상황에서' 슈팅·실점을 허용하나.
    지역 5구역 × 상황 4종을 경기당 허용 슈팅으로 집계하고, 리그 평균 허용률로 기대한 수와 비교(포아송 z).
    슈팅 수 기준(xG 보유율이 경기마다 달라 보조로만 제공). 자책골 제외."""
    sc = _ins_scope()
    if sc is None:
        return jsonify({"error": "league must be k1 or k2"}), 400
    label, tid, year, ycond, yp = sc
    info = {t["sofascore_id"]: t for t in TEAMS if t.get("league") == label}
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT e.id, e.home_team_id, e.away_team_id, s.is_home, s.x, s.y, s.situation, s.outcome, s.xg "
            "FROM match_shotmap s JOIN events e ON e.id = s.event_id "
            "WHERE e.tournament_id = ? AND e.home_score IS NOT NULL" + ycond, (tid, *yp)).fetchall()
    finally:
        conn.close()

    zkeys = [k for k, _ in _WEAK_ZONES]
    skeys = [k for k, _ in _WEAK_SITS]
    blank = lambda: {"shots": 0, "goals": 0, "xg": 0.0, "xg_n": 0}   # noqa: E731
    per = {}
    for eid, h, a, is_home, x, y, sit, outcome, xg in rows:
        if h not in info or a not in info or sit == "own-goal":
            continue
        dfn = a if is_home else h                 # 슈팅을 '허용한' 팀
        d = per.setdefault(dfn, {"games": set(), "zones": {k: blank() for k in zkeys}, "sits": {k: blank() for k in skeys},
                                 "shots": 0, "goals": 0})
        d["games"].add(eid)
        g = 1 if outcome == "goal" else 0
        d["shots"] += 1; d["goals"] += g
        for bucket, key in ((d["zones"], _weak_zone(x, y) if sit != "penalty" else None), (d["sits"], _weak_sit(sit))):
            if key is None:
                continue
            b = bucket[key]
            b["shots"] += 1; b["goals"] += g
            if xg is not None:
                b["xg"] += xg; b["xg_n"] += 1

    games_total = sum(len(d["games"]) for d in per.values())
    if games_total < 40:
        return jsonify({"league": label, "year": year, "teams": [], "warnings": ["슈팅맵 표본이 부족해 계산할 수 없습니다."],
                        "zones": [{"key": k, "label": l} for k, l in _WEAK_ZONES], "zones_geom": _WEAK_GEOM_JSON,
                        "situations": [{"key": k, "label": l} for k, l in _WEAK_SITS], "min_games": _INS_MIN_GAMES})

    def lg_rates(dim, keys):
        out = {}
        tot = sum(d[dim][k]["shots"] for d in per.values() for k in keys)
        for k in keys:
            s = sum(d[dim][k]["shots"] for d in per.values()); g = sum(d[dim][k]["goals"] for d in per.values())
            out[k] = {"shots_pg": round(s / games_total, 2), "goal_pct": round(g / s * 100, 1) if s else None,
                      "share": round(s / tot * 100, 1) if tot else 0,
                      # 리그 전체에서 이 분류가 거의 없으면(예: K2 원본엔 'fast-break' 표기 없음) 판정에서 제외
                      "available": s >= 0.05 * games_total, "_rate": s / games_total, "_p": s / tot if tot else 0}
        return out
    lg_z, lg_s = lg_rates("zones", zkeys), lg_rates("sits", skeys)
    lg_total_rate = sum(d["shots"] for d in per.values()) / games_total

    def cells(d, dim, keys, lg):
        """volume: 경기당 허용 슈팅(리그 평균 대비 ratio) · shape: 허용 슈팅 중 이 분류 비중 vs 리그 비중(z).
        약점 판정은 shape(z) — 슈팅을 많이 허용하는 팀이 모든 칸에서 '약점'이 되는 걸 피하고 '어디로 쏠리나'를 본다."""
        n = len(d["games"]); out = {}
        tot = sum(d[dim][k]["shots"] for k in keys if lg[k]["available"])
        for k in keys:
            b = d[dim][k]; L = lg[k]
            if not L["available"]:
                out[k] = None
                continue
            exp = L["_rate"] * n
            p = L["_p"]
            z = (b["shots"] / tot - p) / math.sqrt(p * (1 - p) / tot) if tot >= 30 and 0 < p < 1 and p * tot >= 5 else None
            out[k] = {"shots": b["shots"], "goals": b["goals"], "shots_pg": round(b["shots"] / n, 2),
                      "ratio": round(b["shots"] / exp, 2) if exp > 0 else None,
                      "share": round(b["shots"] / tot * 100, 1) if tot else 0, "lg_share": L["share"],
                      "z": round(z, 1) if z is not None else None,
                      "xg_pg": round(b["xg"] / n, 2) if b["xg_n"] and b["xg_n"] >= 0.8 * b["shots"] else None}
        return out

    teams = []
    for t, tinfo in info.items():
        d = per.get(t)
        short = tinfo.get("short", tinfo["name"])
        if not d:
            teams.append({"id": t, "short": short, "games": 0, "eligible": False})
            continue
        n = len(d["games"])
        zc, scl = cells(d, "zones", zkeys, lg_z), cells(d, "sits", skeys, lg_s)
        weak = [(k, v["z"]) for src in (zc, scl) for k, v in src.items() if v and v["z"] is not None and v["z"] >= _WEAK_Z]
        strong = [(k, v["z"]) for src in (zc, scl) for k, v in src.items() if v and v["z"] is not None and v["z"] <= -_WEAK_Z]
        teams.append({"id": t, "short": short, "games": n, "eligible": n >= _INS_MIN_GAMES,
                      "shots_pg": round(d["shots"] / n, 2), "goals": d["goals"],
                      "shots_ratio": round((d["shots"] / n) / lg_total_rate, 2) if lg_total_rate else None,
                      "zones": zc, "situations": scl,
                      "weak": [k for k, _ in sorted(weak, key=lambda w: -w[1])],
                      "strong": [k for k, _ in sorted(strong, key=lambda w: w[1])]})
    teams.sort(key=lambda t: (-(t.get("shots_pg") or 0) if t["eligible"] else 99, t["short"]))
    clean = lambda o: {k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")} for k, v in o.items()}   # noqa: E731
    el = [t for t in teams if t["eligible"]]
    for i, t in enumerate(sorted(el, key=lambda t: -t["shots_pg"])):
        t["rank_shots"] = i + 1                   # 1 = 슈팅을 가장 많이 허용
    warnings = []
    if year == "all":
        warnings.append("전 시즌 합산 — 감독·선수 구성이 바뀐 시즌이 섞여 있습니다.")
    missing = [l for k, l in _WEAK_SITS if not lg_s[k]["available"]]
    if missing:
        warnings.append(f"이 리그 원본 슈팅맵에는 '{', '.join(missing)}' 분류가 거의 없어 해당 항목은 제외했습니다.")
    return jsonify({
        "league": label, "year": year, "teams": teams, "team_games": games_total,
        "zones": [{"key": k, "label": l} for k, l in _WEAK_ZONES], "zones_geom": _WEAK_GEOM_JSON,
        "situations": [{"key": k, "label": l} for k, l in _WEAK_SITS],
        "league_zones": clean(lg_z), "league_situations": clean(lg_s), "league_shots_pg": round(lg_total_rate, 2),
        "min_games": _INS_MIN_GAMES, "z_flag": _WEAK_Z, "warnings": warnings,
        "limits": "슈팅맵(SofaScore) 기준 허용 슈팅 · 구역=골라인 거리·폭 좌표(105×68m 규격 환산) · z=(허용−리그 평균 기대)÷√기대, |z|≥2만 표시 · 좌우 측면은 구분하지 않음 · 슈팅 수는 상대 전력·경기 상황(앞서면 슈팅을 더 허용) 미보정",
    })


@app.route("/api/insights/opponent-strength")
@cached_response(ttl=3600)
def insights_opponent_strength():
    """상대 난이도 보정 성적 (2026-11-05).
    상대 강도 = 같은 시즌 그 상대의 PPG(이 팀과의 맞대결 제외 — 자기 결과가 상대 강도에 섞이지 않게).
    리그 전체 팀-경기에서 승점 ~ a + b·상대강도 를 최소제곱으로 적합 → 팀별 (실제−기대) 평균을
    리그 평균 PPG 에 더한 값이 '보정 PPG'. 상대 등급은 시즌 순위(PPG) 3분할(상위·중위·하위)."""
    sc = _ins_scope()
    if sc is None:
        return jsonify({"error": "league must be k1 or k2"}), 400
    label, tid, year, ycond, yp = sc
    info = {t["sofascore_id"]: t for t in TEAMS if t.get("league") == label}
    conn = sqlite3.connect(DB_PATH)
    try:
        evs = _ins_events(conn, tid, ycond, yp)
    finally:
        conn.close()

    # 시즌별로 묶는다(상대 강도·순위는 같은 시즌 안에서만 의미가 있음). _year_range 와 같은 로컬 시각 기준.
    seasons = {}
    for ev, h, a, ts, hs, as_ in evs:
        seasons.setdefault(datetime.fromtimestamp(ts).year, []).append((h, a, hs, as_))

    recs = []                                    # 팀-경기: (team, season, pts, gf, ga, opp_strength, tier)
    for season, games in seasons.items():
        tot, h2h = {}, {}                        # tot[t]=[pts, n] · h2h[(t,o)]=[pts, n] (t 가 o 상대로 얻은)
        for h, a, hs, as_ in games:
            for t, o, gf, ga in ((h, a, hs, as_), (a, h, as_, hs)):
                p = _ins_pts(gf, ga)
                s = tot.setdefault(t, [0, 0]); s[0] += p; s[1] += 1
                s = h2h.setdefault((t, o), [0, 0]); s[0] += p; s[1] += 1
        ranked = sorted(tot, key=lambda t: -tot[t][0] / tot[t][1])
        nt = len(ranked)
        tier = {t: ("top" if i < nt / 3 else "bottom" if i >= nt * 2 / 3 else "mid") for i, t in enumerate(ranked)}
        for h, a, hs, as_ in games:
            for t, o, gf, ga in ((h, a, hs, as_), (a, h, as_, hs)):
                op, on = tot[o]
                vp, vn = h2h[(o, t)]             # 상대 o 가 이 팀 t 를 상대로 얻은 승점 — 제외
                if on - vn <= 0:
                    continue
                recs.append((t, season, _ins_pts(gf, ga), gf, ga, (op - vp) / (on - vn), tier[o]))

    if len(recs) < 40:
        return jsonify({"league": label, "year": year, "teams": [], "warnings": ["경기 표본이 부족해 계산할 수 없습니다."],
                        "min_games": _INS_MIN_GAMES, "tier_min": _OPP_TIER_MIN})

    n = len(recs)
    mx = sum(r[5] for r in recs) / n
    my = sum(r[2] for r in recs) / n
    sxx = sum((r[5] - mx) ** 2 for r in recs)
    b = sum((r[5] - mx) * (r[2] - my) for r in recs) / sxx if sxx > 0 else 0.0
    a = my - b * mx

    clean = lambda s: {k: v for k, v in s.items() if k != "_sd"}   # noqa: E731
    TIERS = ("top", "mid", "bottom")
    # 리그 기준선: 모든 팀이 각 등급 상대로 얻은 PPG (팀별 값과 비교하는 기준)
    lg_tier = {k: _rest_stat([{"pts": r[2], "gf": r[3], "ga": r[4]} for r in recs if r[6] == k]) for k in TIERS}

    per = {}
    for t, season, p, gf, ga, s, tr in recs:
        d = per.setdefault(t, {"pts": 0, "n": 0, "sos": 0.0, "resid": 0.0, "tiers": {k: [] for k in TIERS}})
        d["pts"] += p; d["n"] += 1; d["sos"] += s; d["resid"] += p - (a + b * s)
        d["tiers"][tr].append({"pts": p, "gf": gf, "ga": ga})

    teams = []
    for t, tinfo in info.items():
        d = per.get(t)
        short = tinfo.get("short", tinfo["name"])
        if not d:
            teams.append({"id": t, "short": short, "games": 0, "eligible": False})
            continue
        tiers, team_ppg = {}, d["pts"] / d["n"]
        for k in TIERS:
            L = d["tiers"][k]
            st = _rest_stat(L)
            out = {**clean(st), "w": sum(1 for x in L if x["pts"] == 3), "d": sum(1 for x in L if x["pts"] == 1),
                   "l": sum(1 for x in L if x["pts"] == 0), "exp": None, "rel": None, "z": None}
            if st["n"] < _OPP_TIER_MIN or lg_tier[k]["ppg"] is None:
                out["ppg"] = out["ci"] = None
            else:
                # 기대 = 이 팀 평소 PPG + (리그 전체가 이 등급 상대로 보이는 평균 낙폭/상승).
                # rel>0 이면 '제 전력보다 이 등급 상대로 강함'(예: 상위권 상대 rel>0 = 강팀 킬러).
                base = lg_tier[k]
                exp = team_ppg + base["ppg"] - my
                se = (base["_sd"] or 0) / math.sqrt(st["n"])        # 리그 기준 분산으로 표준오차(소표본 sd 불안정 회피)
                out["exp"] = round(exp, 2)
                out["rel"] = round(st["ppg"] - exp, 2)
                out["z"] = round((st["ppg"] - exp) / se, 1) if se > 0 else None
            tiers[k] = out
        teams.append({"id": t, "short": short, "games": d["n"], "eligible": d["n"] >= _INS_MIN_GAMES,
                      "ppg": round(d["pts"] / d["n"], 2), "sos": round(d["sos"] / d["n"], 2),
                      "adj_ppg": round(my + d["resid"] / d["n"], 2),
                      "adj_diff": round(my + d["resid"] / d["n"] - d["pts"] / d["n"], 2),
                      "tiers": tiers})
    el = [t for t in teams if t["eligible"]]
    for key, rk in (("ppg", "rank_actual"), ("adj_ppg", "rank_adj"), ("sos", "rank_sos")):
        for i, t in enumerate(sorted(el, key=lambda t: -t[key])):
            t[rk] = i + 1
    for t in el:
        t["rank_gap"] = t["rank_actual"] - t["rank_adj"]     # +면 보정 후 순위가 올라감(어려운 일정)
    teams.sort(key=lambda t: (t.get("rank_actual") or 99, t["short"]))

    sos_vals = [t["sos"] for t in el]
    # 일정 보정이 의미 있는지: 보정으로 PPG 가 0.05 이상 바뀌는 팀이 있을 때만(리그 후반엔 모두 서로 비슷하게 만나 효과가 사라짐)
    sos_spread = round(max(sos_vals) - min(sos_vals), 2) if sos_vals else 0
    max_adj = max((abs(t["adj_diff"]) for t in el), default=0)
    warnings = []
    if year == "all":
        warnings.append("전 시즌 합산 — 상대 강도와 등급은 시즌마다 따로 계산해 합쳤습니다.")
    elif el and min(t["games"] for t in el) < 15:
        warnings.append("시즌 초반이라 상대 강도 추정이 불안정합니다.")
    return jsonify({
        "league": label, "year": year, "teams": teams, "team_matches": n,
        "league_ppg": round(my, 2), "slope": round(b, 2),
        "sos_range": [min(sos_vals), max(sos_vals)] if sos_vals else None,
        "sos_spread": sos_spread, "max_adj": round(max_adj, 2), "sos_meaningful": max_adj >= 0.05,
        "league_tiers": {k: clean(v) for k, v in lg_tier.items()},
        "min_games": _INS_MIN_GAMES, "tier_min": _OPP_TIER_MIN, "warnings": warnings,
        "limits": "상대 강도=같은 시즌 상대 PPG(맞대결 제외) · 보정 PPG=리그 평균 + (실제 승점 − 상대 강도로 기대한 승점)의 평균, 기대식은 리그 전체 최소제곱 · 상대 등급=시즌 PPG 순위 3분할 · 홈·원정·휴식일 미보정 · 같은 리그 경기만",
    })


_PV_MIN_TEAM_SEASON = 10     # 팀-시즌 평소 패스량(기준선) 계산에 필요한 최소 경기 수
_PV_LEAD = 0.25              # 앞선/뒤진 시간 비중이 ±25% 이상이면 '앞선/뒤진 경기'
_PV_MIN_STATE = 6            # 팀별 '앞설 때/뒤질 때' 패스 변화를 보여 줄 최소 경기 수
_PV_Z = 2.5                  # 팀 특성 판정(리그 평균과의 차이) z 기준 — 12~17팀을 동시에 비교하므로 1.96 보다 엄격하게


def _pv_corr(x, y):
    n = len(x)
    if n < 3:
        return None
    mx, my = sum(x) / n, sum(y) / n
    d = math.sqrt(sum((a - mx) ** 2 for a in x) * sum((b - my) ** 2 for b in y))
    return sum((a - mx) * (b - my) for a, b in zip(x, y)) / d if d else None


@app.route("/api/insights/pass-volume")
@cached_response(ttl=3600)
def insights_pass_volume():
    """패스량(점유 대리지표)은 결과의 원인인가 (2026-11-05). K리그 공식 패스 행렬의 팀 총 패스 수 사용.
    핵심 발견: 평소보다 패스를 많이 한 날 성적이 나쁜 것은 '뒤진 팀이 공을 돌려서' — 앞선 시간 비중을 통제하면 관계가 사라진다.
    각 팀의 앞선/뒤진 시간 비중은 득점 분 기록으로 계산(최종 스코어와 득점 기록이 일치하는 경기만 사용, 자책골은 is_home 으로 귀속)."""
    sc = _ins_scope()
    if sc is None:
        return jsonify({"error": "league must be k1 or k2"}), 400
    label, tid, year, ycond, yp = sc
    info = {t["sofascore_id"]: t for t in TEAMS if t.get("league") == label}
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT e.id, e.date_ts, e.home_team_id, e.away_team_id, e.home_score, e.away_score, ph.total_passes, pa.total_passes "
            "FROM events e JOIN kleague_pass_match ph ON ph.event_id = e.id AND ph.team_id = e.home_team_id "
            "JOIN kleague_pass_match pa ON pa.event_id = e.id AND pa.team_id = e.away_team_id "
            "WHERE e.tournament_id = ? AND e.home_score IS NOT NULL AND e.away_score IS NOT NULL" + ycond, (tid, *yp)).fetchall()
        goals = {}
        for ev, t, m in conn.execute(
                "SELECT g.event_id, g.is_home, g.minute FROM goal_events g JOIN events e ON e.id = g.event_id "
                "WHERE e.tournament_id = ?" + ycond, (tid, *yp)):
            # 득점이 인정되는 쪽은 is_home 이다(자책골은 team_id 가 '넣은 선수의 팀'이라 반대) — 자책골 경기도 그대로 사용
            goals.setdefault(ev, []).append((min(m or 0, 90), 1 if t else 0))
    finally:
        conn.close()

    matches = []                                 # (ev, season, home, away, hs, as, hp, ap, lead_share_home)
    skipped = 0
    for ev, ts, h, a, hs, as_, hp, ap in rows:
        if h not in info or a not in info or not hp or not ap:
            continue
        g = sorted(goals.get(ev, []))
        if sum(1 for _m, t in g if t == 1) != hs or sum(1 for _m, t in g if t == 0) != as_:
            skipped += 1                         # 득점 기록이 최종 스코어와 안 맞으면 앞선 시간을 알 수 없다
            continue
        sh = sa = 0
        last = 0
        lead = 0.0
        for m, t in g + [(90, None)]:
            lead += max(0, m - last) * (1 if sh > sa else -1 if sh < sa else 0)
            last = m
            if t == 1:
                sh += 1
            elif t == 0:
                sa += 1
        matches.append((ev, datetime.fromtimestamp(ts).year, h, a, hs, as_, hp, ap, lead / 90))

    tot = {}                                     # (팀, 시즌) → [패스 합, 승점 합, 경기 수]
    for ev, season, h, a, hs, as_, hp, ap, _l in matches:
        for t, p, gf, ga in ((h, hp, hs, as_), (a, ap, as_, hs)):
            s = tot.setdefault((t, season), [0, 0, 0])
            s[0] += p; s[1] += _ins_pts(gf, ga); s[2] += 1
    recs = []                                    # 팀-경기: (team, dev%, lead_share, gd, pts_resid, passes)
    for ev, season, h, a, hs, as_, hp, ap, lead in matches:
        for t, p, gf, ga, ld in ((h, hp, hs, as_, lead), (a, ap, as_, hs, -lead)):
            sp, spts, sn = tot[(t, season)]
            if sn < _PV_MIN_TEAM_SEASON:
                continue
            bp = (sp - p) / (sn - 1)
            pts = _ins_pts(gf, ga)
            recs.append((t, (p - bp) / bp * 100, ld, gf - ga, pts - (spts - pts) / (sn - 1), p))
    if len(recs) < 60:
        return jsonify({"league": label, "year": year, "teams": [], "warnings": ["패스 기록이 있는 경기가 적어 계산할 수 없습니다."]})

    n = len(recs)
    srt = sorted(recs, key=lambda r: r[1])
    k = n // 3
    terciles = []
    for key, name, seg in (("low", "평소보다 패스 적게", srt[:k]), ("mid", "평소 수준", srt[k:n - k]), ("high", "평소보다 패스 많이", srt[n - k:])):
        terciles.append({"key": key, "label": name, "n": len(seg), "dev": round(sum(r[1] for r in seg) / len(seg), 1),
                         "pts_resid": round(sum(r[4] for r in seg) / len(seg), 2), "gd": round(sum(r[3] for r in seg) / len(seg), 2)})

    states = []
    for key, name, lo, hi in (("trail", "대부분 뒤진 경기", -9, -_PV_LEAD), ("close", "접전", -_PV_LEAD, _PV_LEAD), ("lead", "대부분 앞선 경기", _PV_LEAD, 9)):
        seg = [r for r in recs if lo <= r[2] < hi]
        r_ = _pv_corr([x[1] for x in seg], [x[3] for x in seg]) if len(seg) > 30 else None
        states.append({"key": key, "label": name, "n": len(seg),
                       "dev": round(sum(x[1] for x in seg) / len(seg), 1) if seg else None,
                       "corr": round(r_, 3) if r_ is not None else None,
                       "z": round(math.atanh(max(-0.999, min(0.999, r_))) * math.sqrt(len(seg) - 3), 1) if r_ is not None else None})
    corr_raw = _pv_corr([r[1] for r in recs], [r[3] for r in recs])
    corr_lead = _pv_corr([r[1] for r in recs], [r[2] for r in recs])

    per = {}
    for t, dev, ld, gd, pr, p in recs:
        d = per.setdefault(t, {"n": 0, "passes": 0, "lead": [], "trail": []})
        d["n"] += 1; d["passes"] += p
        if ld >= _PV_LEAD:
            d["lead"].append(dev)
        elif ld <= -_PV_LEAD:
            d["trail"].append(dev)
    all_lead = [r[1] for r in recs if r[2] >= _PV_LEAD]
    lg_lead = sum(all_lead) / len(all_lead) if all_lead else 0.0
    lg_sd = math.sqrt(sum((x - lg_lead) ** 2 for x in all_lead) / max(1, len(all_lead) - 1)) if all_lead else 0.0
    teams = []
    for t, d in per.items():
        item = {"id": t, "short": info[t].get("short", info[t]["name"]), "games": d["n"], "avg_passes": round(d["passes"] / d["n"]),
                "lead_n": len(d["lead"]), "trail_n": len(d["trail"]), "lead_dev": None, "trail_dev": None, "lead_z": None, "style": None}
        if len(d["lead"]) >= _PV_MIN_STATE:
            ld_ = sum(d["lead"]) / len(d["lead"])
            item["lead_dev"] = round(ld_, 1)
            se = lg_sd / math.sqrt(len(d["lead"])) if lg_sd else 0
            item["lead_z"] = round((ld_ - lg_lead) / se, 1) if se else None
            if item["lead_z"] is not None and abs(item["lead_z"]) >= _PV_Z:
                item["style"] = "keep" if ld_ > lg_lead else "sit"      # keep=앞서도 패스 유지, sit=앞서면 크게 줄임
        if len(d["trail"]) >= _PV_MIN_STATE:
            item["trail_dev"] = round(sum(d["trail"]) / len(d["trail"]), 1)
        teams.append(item)
    teams.sort(key=lambda x: -x["avg_passes"])

    xs, ys = [], []                              # 팀-시즌 평균 패스 vs PPG
    for (t, season), (sp, spts, sn) in tot.items():
        if sn >= _PV_MIN_TEAM_SEASON:
            xs.append(sp / sn); ys.append(spts / sn)
    team_season_corr = _pv_corr(xs, ys)
    warnings = []
    if skipped:
        warnings.append(f"득점 기록이 최종 스코어와 맞지 않는 {skipped}경기는 앞선 시간을 알 수 없어 제외했습니다.")
    return jsonify({
        "league": label, "year": year, "team_matches": n, "matches": len(matches), "skipped": skipped,
        "corr_dev_gd": round(corr_raw, 3) if corr_raw is not None else None,
        "corr_dev_lead": round(corr_lead, 3) if corr_lead is not None else None,
        "team_season_corr": round(team_season_corr, 2) if team_season_corr is not None else None, "team_seasons": len(xs),
        "terciles": terciles, "states": states, "teams": teams,
        "league_lead_dev": round(lg_lead, 1), "lead_threshold": _PV_LEAD, "min_state": _PV_MIN_STATE, "z_flag": _PV_Z, "warnings": warnings,
        "limits": "팀 총 패스 수(K리그 공식 패스 행렬, 2023~) · 평소=그 팀의 같은 시즌 다른 경기 평균(해당 경기 제외) · 앞선 시간=득점 분 기록으로 계산(추가시간·분 단위 오차 무시, 득점 기록이 최종 스코어와 맞는 경기만) · 패스량은 점유율의 대리지표(상대 패스와 직접 비교하지 않음) · 상관이며 인과가 아님",
    })


_WX_MIN_N = 30              # 날씨 구간을 판정할 최소 경기 수
_WX_Z = 2.5                  # 구간·지표가 많아(다중 비교) 1.96 이 아니라 2.5 이상일 때만 '차이 있음'
_WX_TEMP = (("cold", "10℃ 미만", None, 10), ("cool", "10~20℃", 10, 20), ("warm", "20~28℃", 20, 28), ("hot", "28℃ 이상", 28, None))
_WX_WIND = (("calm", "바람 약함(15km/h 미만)", None, 15), ("breeze", "보통(15~25)", 15, 25), ("strong", "강풍(25km/h 이상)", 25, None))
_WX_PRECIP_CODE = 51         # WMO 날씨 코드 51 이상 = 이슬비·비·눈 등 강수


@app.route("/api/insights/weather-effect")
@cached_response(ttl=3600)
def insights_weather_effect():
    """날씨가 득점·홈 어드밴티지에 영향을 주나 (2026-11-05). 리그 전체 경기 대상.
    득점은 '같은 리그·시즌 평균 대비 잔차', 홈 승률은 '같은 리그·시즌 홈 승률을 기대값으로 한 초과 승수'로 보정해
    K2가 득점이 많거나 시즌별 수준이 다른 효과를 걷어낸다. 날씨는 경기 시각 기상(Open-Meteo, 경기장 좌표)."""
    lg = (request.args.get("league") or "all").lower()
    if lg not in ("k1", "k2", "all"):
        return jsonify({"error": "league must be k1, k2 or all"}), 400
    tids = [_LEAGUE_TID_BY_KEY["K1"], _LEAGUE_TID_BY_KEY["K2"]] if lg == "all" else [_LEAGUE_TID_BY_KEY[lg.upper()]]
    label = "K1+K2" if lg == "all" else lg.upper()
    year = (request.args.get("year") or "all").strip()
    if year != "all" and not year.isdigit():
        year = "all"
    ycond, yp = "", ()
    if year != "all":
        lo, hi = _year_range(year)
        ycond, yp = " AND e.date_ts >= ? AND e.date_ts < ?", (lo, hi)
    ph = ",".join("?" * len(tids))               # 자리표시자만 조립(값은 모두 바인딩)
    conn = sqlite3.connect(DB_PATH)
    try:
        all_ev = conn.execute(
            "SELECT COUNT(*) FROM events e WHERE e.tournament_id IN (" + ph + ") AND e.home_score IS NOT NULL" + ycond, (*tids, *yp)).fetchone()[0]
        rows = conn.execute(
            "SELECT e.id, e.date_ts, e.home_score, e.away_score, MAX(m.temperature), MAX(m.wind_speed), MAX(m.weather_code), e.tournament_id "
            "FROM events e JOIN match_player_stats m ON m.event_id = e.id "
            "WHERE e.tournament_id IN (" + ph + ") AND e.home_score IS NOT NULL AND e.away_score IS NOT NULL AND m.temperature IS NOT NULL" + ycond +
            " GROUP BY e.id", (*tids, *yp)).fetchall()
    finally:
        conn.close()
    n = len(rows)
    if n < 60:
        return jsonify({"league": label, "year": year, "matches": all_ev, "matches_with_weather": n, "groups": {},
                        "warnings": ["날씨가 기록된 경기가 적어 분석할 수 없습니다."], "min_n": _WX_MIN_N, "z_flag": _WX_Z})

    seasons = {}                                 # 시즌별 득점 평균·홈 승률(보정 기준)
    for _, ts, hs, as_, _t, _w, _c, tournament in rows:
        s = seasons.setdefault((tournament, datetime.fromtimestamp(ts).year), [0, 0, 0])
        s[0] += hs + as_; s[1] += 1 if hs > as_ else 0; s[2] += 1
    base = {y: (v[0] / v[2], v[1] / v[2]) for y, v in seasons.items()}
    recs = []                                    # (temp, wind, precip, goals, goals_resid, home_win, p0)
    for _, ts, hs, as_, temp, wind, code, tournament in rows:
        gm, p0 = base[(tournament, datetime.fromtimestamp(ts).year)]
        recs.append((temp, wind, (code or 0) >= _WX_PRECIP_CODE, hs + as_, hs + as_ - gm, 1 if hs > as_ else 0, p0, hs == as_))
    allres = [r[4] for r in recs]
    sd_all = math.sqrt(sum(x * x for x in allres) / max(1, n - 1))

    def stat(g):
        k = len(g)
        out = {"n": k, "goals": None, "goals_resid": None, "goals_z": None, "goals_ci": None, "home_win_pct": None, "home_win_exp": None,
               "home_win_z": None, "draw_pct": None, "goals_diff": False, "home_diff": False}
        if not k:
            return out
        out["goals"] = round(sum(r[3] for r in g) / k, 2)
        out["draw_pct"] = round(sum(1 for r in g if r[7]) / k * 100, 1)
        out["home_win_pct"] = round(sum(r[5] for r in g) / k * 100, 1)
        out["home_win_exp"] = round(sum(r[6] for r in g) / k * 100, 1)
        if k >= _WX_MIN_N:
            mr = sum(r[4] for r in g) / k
            out["goals_resid"] = round(mr, 2)
            out["goals_z"] = round(mr / (sd_all / math.sqrt(k)), 1) if sd_all > 0 else None
            # 차트 개편(2026-11-06): goals_z 와 같은 표준오차의 95% 구간 반폭 — forest plot 용 (additive)
            out["goals_ci"] = round(1.96 * sd_all / math.sqrt(k), 2) if sd_all > 0 else None
            var = sum(r[6] * (1 - r[6]) for r in g)
            out["home_win_z"] = round((sum(r[5] for r in g) - sum(r[6] for r in g)) / math.sqrt(var), 1) if var > 0 else None
            out["goals_diff"] = out["goals_z"] is not None and abs(out["goals_z"]) >= _WX_Z
            out["home_diff"] = out["home_win_z"] is not None and abs(out["home_win_z"]) >= _WX_Z
        return out

    def band(lo, hi, idx):
        return [r for r in recs if (lo is None or r[idx] >= lo) and (hi is None or r[idx] < hi)]

    groups = {
        "temp": [{"key": k, "label": lb, **stat(band(lo, hi, 0))} for k, lb, lo, hi in _WX_TEMP],
        "wind": [{"key": k, "label": lb, **stat(band(lo, hi, 1))} for k, lb, lo, hi in _WX_WIND],
        "precip": [{"key": "dry", "label": "강수 없음", **stat([r for r in recs if not r[2]])},
                   {"key": "wet", "label": "비·눈(강수)", **stat([r for r in recs if r[2]])}],
    }
    overall = {"n": n, "goals": round(sum(r[3] for r in recs) / n, 2),
               "home_win_pct": round(sum(r[5] for r in recs) / n * 100, 1), "draw_pct": round(sum(1 for r in recs if r[7]) / n * 100, 1)}
    warnings = []
    if n < all_ev * 0.8:
        warnings.append(f"날씨가 기록된 경기가 {n}/{all_ev}경기뿐입니다 — 일부 경기는 빠져 있습니다.")
    return jsonify({
        "league": label, "year": year, "matches": all_ev, "matches_with_weather": n, "overall": overall, "groups": groups,
        "min_n": _WX_MIN_N, "z_flag": _WX_Z, "warnings": warnings,
        "limits": "경기 시작 시각 기상(Open-Meteo·경기장 좌표) · 득점=같은 리그·시즌 평균 대비, 홈 승률=같은 리그·시즌 홈 승률 대비로 보정 · 구간·지표를 18개 안팎 동시에 비교하므로 |z|≥2.5·30경기↑일 때만 '차이 있음' · 기온은 시즌 시기·킥오프 시간(저녁 경기 등)과 얽혀 있어 상관일 뿐 인과가 아님",
    })


_TREND_MIN_ROUNDS = 5       # 순위 추이를 보여 줄 최소 완료 라운드 수
_TREND_WINDOW = 5            # '최근 흐름' 비교 창(라운드)


@app.route("/api/insights/standings-trend")
@cached_response(ttl=3600)
def insights_standings_trend():
    """라운드별 순위 추이 (2026-11-05). 라운드 r 종료 시점의 누적 승점으로 순위를 매긴다
    (승점 → 다득점 → 득실차, K리그 규정 — 2026-11-11 정정). 팀이 라운드를 건너뛰면(연기) 직전 값 유지.
    전 시즌(year=all)이면 가장 최근 시즌 하나만 쓴다 — 순위는 시즌 안에서만 의미가 있다."""
    sc = _ins_scope()
    if sc is None:
        return jsonify({"error": "league must be k1 or k2"}), 400
    label, tid, year, _ycond, _yp = sc
    info = {t["sofascore_id"]: t for t in TEAMS if t.get("league") == label}
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT e.round, e.home_team_id, e.away_team_id, e.home_score, e.away_score, e.date_ts FROM events e "
            "WHERE e.tournament_id = ? AND e.round IS NOT NULL AND e.home_score IS NOT NULL AND e.away_score IS NOT NULL "
            "ORDER BY e.round", (tid,)).fetchall()
    finally:
        conn.close()
    by_season = {}
    for rd, h, a, hs, as_, ts in rows:
        if h in info and a in info:
            by_season.setdefault(datetime.fromtimestamp(ts).year, []).append((int(rd), h, a, hs, as_))
    if not by_season:
        return jsonify({"league": label, "year": year, "teams": [], "rounds": [], "warnings": ["경기 데이터가 없습니다."]})
    season = int(year) if year != "all" and int(year) in by_season else max(by_season)
    games = by_season[season]
    warnings = []
    if year == "all":
        warnings.append(f"순위는 시즌 안에서만 의미가 있어 가장 최근 시즌({season})만 보여 줍니다.")
    elif season != int(year):
        return jsonify({"league": label, "year": year, "teams": [], "rounds": [], "warnings": ["이 시즌의 라운드 데이터가 없습니다."]})

    teams_in = sorted({g[1] for g in games} | {g[2] for g in games})
    expect = len(teams_in) // 2                      # 한 라운드에 열려야 하는 경기 수
    per_round = {}
    for rd, h, a, hs, as_ in games:
        per_round.setdefault(rd, []).append((h, a, hs, as_))
    done = [r for r in sorted(per_round) if len(per_round[r]) >= expect]
    # 중간에 빈 라운드가 있으면 그 앞까지만 연속 구간으로 본다(연기 경기가 섞인 채 순위를 이어 붙이지 않음)
    seq = []
    for r in done:
        if seq and r != seq[-1] + 1:
            break
        seq.append(r)
    partial = [r for r in per_round if r not in seq and r > (seq[-1] if seq else 0)]
    if partial:
        warnings.append(f"{len(partial)}개 라운드는 아직 전 경기가 끝나지 않아 제외했습니다.")
    if len(seq) < _TREND_MIN_ROUNDS:
        return jsonify({"league": label, "year": year, "season": season, "teams": [], "rounds": seq,
                        "min_rounds": _TREND_MIN_ROUNDS, "warnings": warnings + ["완료된 라운드가 적어 추이를 계산할 수 없습니다."]})

    cum = {t: [0, 0, 0] for t in teams_in}           # pts, gf, ga
    played = {t: 0 for t in teams_in}
    rank_hist = {t: [] for t in teams_in}
    pts_hist = {t: [] for t in teams_in}
    for r in seq:
        for h, a, hs, as_ in per_round[r]:
            for t, gf, ga in ((h, hs, as_), (a, as_, hs)):
                cum[t][0] += _ins_pts(gf, ga); cum[t][1] += gf; cum[t][2] += ga; played[t] += 1
        order = sorted(teams_in, key=lambda t: (-cum[t][0], -cum[t][1], -(cum[t][1] - cum[t][2])))
        for i, t in enumerate(order):
            rank_hist[t].append(i + 1)
            pts_hist[t].append(cum[t][0])

    n = len(seq)
    w = min(_TREND_WINDOW, n - 1)
    out = []
    for t in teams_in:
        rk = rank_hist[t]
        steps = [abs(rk[i] - rk[i - 1]) for i in range(1, n)]
        climb = [(rk[i - w] - rk[i], i) for i in range(w, n)]           # 양수 = 순위 상승
        best_climb = max(climb) if climb else (0, 0)
        leader_pts = max(pts_hist[o][-1] for o in teams_in)
        out.append({
            "id": t, "short": info[t].get("short", info[t]["name"]),
            "ranks": rk, "pts": pts_hist[t],
            "rank": rk[-1], "points": pts_hist[t][-1], "gap_to_first": leader_pts - pts_hist[t][-1],
            "best": min(rk), "worst": max(rk), "weeks_first": sum(1 for x in rk if x == 1),
            "delta_recent": rk[-1 - w] - rk[-1] if n > w else 0,
            "volatility": round(sum(steps) / len(steps), 2) if steps else 0,
            "best_climb": best_climb[0], "best_climb_round": seq[best_climb[1]] if climb else None,
        })
    out.sort(key=lambda x: x["rank"])
    leaders = [min(teams_in, key=lambda t: rank_hist[t][i]) for i in range(n)]
    leader_changes = sum(1 for i in range(1, n) if leaders[i] != leaders[i - 1])
    return jsonify({
        "league": label, "year": year, "season": season, "rounds": seq, "window": w, "min_rounds": _TREND_MIN_ROUNDS,
        "teams": out, "leader_changes": leader_changes, "total_rounds": max(per_round), "warnings": warnings,
        "limits": "라운드 종료 시점 누적 승점 기준 순위(승점→득실차→다득점) · 팀이 라운드를 건너뛰면 직전 값 유지 · 전 경기가 끝난 라운드만 사용 · 상대 맞대결(승자승) 미반영 · 순위 변화는 득실·승점 동률 처리에 따라 1단계 정도 달라질 수 있음",
    })


_FM_MIN_CELL = 8            # 포메이션 상성 칸을 보여 줄 최소 경기 수
_FM_MIN_SIG = 10             # '유의'로 판정할 최소 경기 수(소표본에서 정규근사 z 는 과대평가)
_FM_MIN_TEAM_GAMES = 5      # 팀 평소 PPG(기준선) 계산에 필요한 같은 시즌 최소 경기 수


@app.route("/api/insights/formation-matchup")
@cached_response(ttl=3600)
def insights_formation_matchup():
    """포메이션 상성 (2026-11-05). 내 포메이션 × 상대 포메이션별 성적.
    포메이션은 팀 전력과 뒤섞이기 쉬우므로(강팀이 특정 포메이션을 많이 씀) 원승점이 아니라
    '그 팀의 시즌 평소 PPG(해당 경기 제외) 대비 승점 잔차'로 비교한다. 잔차 평균의 z≥1.96 일 때만 유의하다고 표시."""
    sc = _ins_scope()
    if sc is None:
        return jsonify({"error": "league must be k1 or k2"}), 400
    label, tid, year, ycond, yp = sc
    conn = sqlite3.connect(DB_PATH)
    try:
        evs = _ins_events(conn, tid, ycond, yp)
        forms = {}
        for ev, is_home, fm in conn.execute(
                "SELECT ml.event_id, ml.is_home, ml.formation FROM match_lineups ml JOIN events e ON e.id = ml.event_id "
                "WHERE e.tournament_id = ? AND ml.formation IS NOT NULL AND ml.formation != ''" + ycond +
                " GROUP BY ml.event_id, ml.is_home", (tid, *yp)):
            forms[(ev, 1 if is_home else 0)] = fm
    finally:
        conn.close()

    # 시즌별 팀 승점 합·경기 수(포메이션 기록이 없는 경기도 포함 — 평소 전력 기준선)
    tot = {}
    for ev, h, a, ts, hs, as_ in evs:
        season = datetime.fromtimestamp(ts).year
        for t, gf, ga in ((h, hs, as_), (a, as_, hs)):
            s = tot.setdefault((t, season), [0, 0])
            s[0] += _ins_pts(gf, ga); s[1] += 1

    recs = []                                    # (formation, opp_formation, pts, gf, ga, resid)
    with_form = 0
    for ev, h, a, ts, hs, as_ in evs:
        fh, fa = forms.get((ev, 1)), forms.get((ev, 0))
        if not fh or not fa:
            continue
        with_form += 1
        season = datetime.fromtimestamp(ts).year
        for t, f, g, gf, ga in ((h, fh, fa, hs, as_), (a, fa, fh, as_, hs)):
            sp, sn = tot[(t, season)]
            p = _ins_pts(gf, ga)
            if sn - 1 < _FM_MIN_TEAM_GAMES:
                continue
            recs.append((f, g, p, gf, ga, p - (sp - p) / (sn - 1)))

    def agg(rows):
        n = len(rows)
        res = [r[5] for r in rows]
        m = sum(res) / n
        sd = math.sqrt(sum((x - m) ** 2 for x in res) / (n - 1)) if n > 1 else 0.0
        se = sd / math.sqrt(n) if n > 1 else 0.0
        z = m / se if se > 0 else None
        return {"n": n, "ppg": round(sum(r[2] for r in rows) / n, 2),
                "gf": round(sum(r[3] for r in rows) / n, 2), "ga": round(sum(r[4] for r in rows) / n, 2),
                "w": sum(1 for r in rows if r[2] == 3), "d": sum(1 for r in rows if r[2] == 1),
                "l": sum(1 for r in rows if r[2] == 0),
                "resid": round(m, 2), "z": round(z, 1) if z is not None else None,
                "significant": z is not None and abs(z) >= 1.96 and n >= _FM_MIN_SIG}

    by_f, by_pair = {}, {}
    for r in recs:
        by_f.setdefault(r[0], []).append(r)
        by_pair.setdefault((r[0], r[1]), []).append(r)

    formations = sorted(({"formation": f, **agg(rows)} for f, rows in by_f.items()), key=lambda x: -x["n"])
    matchups = sorted(({"formation": f, "opp": g, "mirror": f == g, **agg(rows)}
                       for (f, g), rows in by_pair.items() if len(rows) >= _FM_MIN_CELL),
                      key=lambda x: -x["n"])
    for m in matchups:
        if m["mirror"]:                          # 같은 포메이션끼리는 서로 상쇄 — 잔차 대신 무승부 비율만 의미
            m["resid"] = m["z"] = None
            m["significant"] = False
    warnings = []
    if with_form < 30:
        warnings.append("포메이션 기록이 있는 경기가 적어 상성을 판단하기 어렵습니다.")
    elif year == "all":
        warnings.append("전 시즌 합산 — 팀 평소 PPG 기준선은 시즌마다 따로 계산했습니다.")
    return jsonify({
        "league": label, "year": year, "matches": len(evs), "matches_with_formation": with_form,
        "formations": formations, "matchups": matchups, "min_cell": _FM_MIN_CELL, "min_sig": _FM_MIN_SIG, "tested": len(matchups) - sum(1 for m in matchups if m["mirror"]),
        "warnings": warnings,
        "limits": "포메이션=경기 시작 라인업(K리그 포털) 기준, 경기 중 변경 미반영 · 잔차=승점−그 팀 시즌 평소 PPG(해당 경기 제외) · 잔차 평균 z≥1.96이고 10경기↑일 때만 유의 · 조합 20여 개를 한꺼번에 검사하므로 우연히 유의해 보이는 칸이 1~2개 섞일 수 있음(반복 확인 전엔 단정 금지) · 같은 포메이션끼리(미러)는 승무패 분포만 표시 · 홈·원정·상대 전력 미보정",
    })


@app.route("/api/insights/goal-aftermath")
@cached_response(ttl=3600)
def insights_goal_aftermath():
    """득점 직후 실점/반격 — 골 직후 10분 안에 상대가 득점한 횟수를 '그 팀의 평소 실점률로 기대되는 횟수'와 비교.
    (A) 득점 후 실점: 넣고 나서 바로 먹는가  (B) 실점 후 반격: 먹고 나서 바로 따라붙는가.
    기대값 = Σ(1−exp(−팀 평소 득실점률 × 남은 창 길이)). 자책골 포함(득점 인정 팀 기준)."""
    sc = _ins_scope()
    if sc is None:
        return jsonify({"error": "league must be k1 or k2"}), 400
    label, tid, year, ycond, yp = sc
    info = {t["sofascore_id"]: t for t in TEAMS if t.get("league") == label}
    conn = sqlite3.connect(DB_PATH)
    try:
        evs = _ins_events(conn, tid, ycond, yp)
        rows = conn.execute(
            "SELECT g.event_id, g.id, g.minute, g.added_time, g.is_home FROM goal_events g JOIN events e ON e.id = g.event_id "
            "WHERE e.tournament_id = ? AND e.home_score IS NOT NULL" + ycond, (tid, *yp)).fetchall()
    finally:
        conn.close()
    evmap = {e[0]: e for e in evs}
    by_ev = {}
    for ev, gid, mn, ad, is_home in rows:
        if ev in evmap and mn is not None:
            by_ev.setdefault(ev, []).append((mn + (ad or 0), gid, 1 if is_home else 0))

    n_games, gf, ga = {}, {}, {}
    for ev, h, a, _ts, hs, as_ in evs:
        for t, f, g in ((h, hs, as_), (a, as_, hs)):
            n_games[t] = n_games.get(t, 0) + 1
            gf[t], ga[t] = gf.get(t, 0) + f, ga.get(t, 0) + g
    # 분당 득점·실점률(경기 90분 기준)
    rate_f = {t: gf[t] / (n_games[t] * 90.0) for t in n_games}
    rate_a = {t: ga[t] / (n_games[t] * 90.0) for t in n_games}

    st = {t: {"scored": 0, "conc_obs": 0, "conc_exp": 0.0, "conceded": 0, "resp_obs": 0, "resp_exp": 0.0,
              "flow": {"extra_only": 0, "conc_only": 0, "both": 0, "none": 0}} for t in n_games}
    for ev, glist in by_ev.items():
        _id, h, a, _ts, _hs, _as = evmap[ev]
        glist.sort()
        end_t = max(_AFTERMATH_END, glist[-1][0] + 1)     # 긴 추가시간 경기도 마지막 골이 창을 갖도록 종료 시점을 늘린다
        for i, (t0, _gid, side) in enumerate(glist):
            win = min(_AFTERMATH_WINDOW, end_t - t0)
            scorer, other = (h, a) if side else (a, h)
            opp_scored = any(t1 - t0 <= win and s1 != side for t1, _g, s1 in glist[i + 1:])
            st[scorer]["scored"] += 1
            st[scorer]["conc_obs"] += 1 if opp_scored else 0
            st[scorer]["conc_exp"] += 1 - math.exp(-rate_a[scorer] * win)
            # 차트 개편(2026-11-06): 같은 창 안 '추가골 × 실점' 4분기 (상호배타, 합 = scored) — Sankey 용 (additive)
            own_more = any(t1 - t0 <= win and s1 == side for t1, _g, s1 in glist[i + 1:])
            fk = "both" if own_more and opp_scored else "extra_only" if own_more else "conc_only" if opp_scored else "none"
            st[scorer]["flow"][fk] += 1
            # 같은 장면을 상대(other) 시점에서 보면 '실점 후 반격'(other 가 창 안에 득점) — 관측은 같고 기대값(팀별 평소 득점률)만 다름
            reply = opp_scored
            st[other]["conceded"] += 1
            st[other]["resp_obs"] += 1 if reply else 0
            st[other]["resp_exp"] += 1 - math.exp(-rate_f[other] * win)

    def z_of(obs, exp):
        return round((obs - exp) / math.sqrt(exp), 1) if exp >= 1.5 else None

    teams = []
    for t, tinfo in info.items():
        s = st.get(t)
        if not s or n_games.get(t, 0) == 0:
            continue
        el = n_games[t] >= _INS_MIN_GAMES
        teams.append({"id": t, "short": tinfo.get("short", tinfo["name"]), "games": n_games[t], "eligible": el,
                      "scored": s["scored"], "conc_obs": s["conc_obs"], "conc_exp": round(s["conc_exp"], 1),
                      "conc_z": z_of(s["conc_obs"], s["conc_exp"]) if el else None,
                      "conceded": s["conceded"], "resp_obs": s["resp_obs"], "resp_exp": round(s["resp_exp"], 1),
                      "resp_z": z_of(s["resp_obs"], s["resp_exp"]) if el else None,
                      "flow": dict(s["flow"])})
    teams.sort(key=lambda t: (-(t["conc_z"] or -99) if t["eligible"] else 99, t["short"]))

    tot = lambda k: sum(v[k] for v in st.values() if k != "flow")   # noqa: E731
    lg = {"scored": tot("scored"), "conc_obs": tot("conc_obs"), "conc_exp": round(tot("conc_exp"), 1),
          "conceded": tot("conceded"), "resp_obs": tot("resp_obs"), "resp_exp": round(tot("resp_exp"), 1)}
    lg["conc_z"], lg["resp_z"] = z_of(lg["conc_obs"], tot("conc_exp")), z_of(lg["resp_obs"], tot("resp_exp"))
    lg["flow"] = {k: sum(v["flow"][k] for v in st.values()) for k in ("extra_only", "conc_only", "both", "none")}
    flagged = [t for t in teams if t["eligible"] and ((t["conc_z"] or 0) >= 2 or (t["resp_z"] or 0) <= -2)]
    warnings = []
    if lg["scored"] < 100:
        warnings.append(f"리그 전체 득점이 {lg['scored']}골뿐이라 오차가 큽니다.")
    return jsonify({"league": label, "year": year, "window": _AFTERMATH_WINDOW, "league_total": lg, "teams": teams,
                    "flagged": [t["short"] for t in flagged], "min_games": _INS_MIN_GAMES, "warnings": warnings,
                    "limits": "기대값은 팀의 시즌 평균 득실점률 기준(상대·시간대 강도 미보정) · 팀당 표본이 작아 z는 참고용이며 여러 팀을 동시에 보면 우연히 큰 값이 나올 수 있음 · 경기 종료는 95분(마지막 골이 더 늦으면 그 직후)으로 근사"})


@app.route("/api/insights/game-state")
@cached_response(ttl=3600)
def insights_game_state():
    """경기 상황별 성적 — 앞설 때·동점·뒤질 때. 리드를 잡은 경기에서 이긴 비율(리드 지킨 비율), 놓친 승점,
    뒤진 경기에서 되찾은 승점, 경기 시간 중 앞섬/동점/뒤짐 비율. 득점 기록이 최종 스코어와 맞는 경기만 사용.
    리드 지킨 비율은 리그 평균과 이항 z로 비교(|z|≥2만 강조, 다중 비교라 참고용)."""
    sc = _ins_scope()
    if sc is None:
        return jsonify({"error": "league must be k1 or k2"}), 400
    label, tid, year, ycond, yp = sc
    info = {t["sofascore_id"]: t for t in TEAMS if t.get("league") == label}
    conn = sqlite3.connect(DB_PATH)
    try:
        evs = _ins_events(conn, tid, ycond, yp)
        rows = conn.execute(
            "SELECT g.event_id, g.minute, g.added_time, g.is_home FROM goal_events g JOIN events e ON e.id = g.event_id "
            "WHERE e.tournament_id = ? AND e.home_score IS NOT NULL" + ycond, (tid, *yp)).fetchall()
    finally:
        conn.close()
    goals = {}
    bad_minute = set()
    for ev, mn, ad, is_home in rows:
        if mn is None:
            bad_minute.add(ev)
            continue
        goals.setdefault(ev, []).append((mn + (ad or 0), 1 if is_home else 0))

    def blank():
        return {"n": 0, "min": [0.0, 0.0, 0.0], "led": [0, 0, 0], "led_drop": 0, "trl": [0, 0, 0], "trl_pts": 0}
    st = {}
    used = skipped = 0
    for ev, h, a, _ts, hs, as_ in evs:
        gl = sorted(goals.get(ev, []))
        if ev in bad_minute or sum(s for _, s in gl) != hs or sum(1 - s for _, s in gl) != as_:
            skipped += 1
            continue
        used += 1
        end = max(_AFTERMATH_END, (gl[-1][0] + 1) if gl else 0)
        for team, is_home_side in ((h, 1), (a, 0)):
            s = st.setdefault(team, blank())
            s["n"] += 1
            gf_final, ga_final = (hs, as_) if is_home_side else (as_, hs)
            pts = _ins_pts(gf_final, ga_final)
            res = 0 if pts == 3 else 1 if pts == 1 else 2          # W/D/L 인덱스
            f = g = 0
            t_prev = 0.0
            ever_led = ever_trailed = False
            for t, side in gl + [(end, None)]:
                diff = f - g
                s["min"][0 if diff > 0 else 1 if diff == 0 else 2] += max(0.0, t - t_prev)
                t_prev = t
                if side is None:
                    break
                if side == is_home_side:
                    f += 1
                else:
                    g += 1
                ever_led |= f > g
                ever_trailed |= f < g
            if ever_led:
                s["led"][res] += 1
                s["led_drop"] += 3 - pts
            if ever_trailed:
                s["trl"][res] += 1
                s["trl_pts"] += pts

    lg_led = [sum(s["led"][i] for s in st.values()) for i in range(3)]
    lg_trl = [sum(s["trl"][i] for s in st.values()) for i in range(3)]
    p_hold = lg_led[0] / sum(lg_led) if sum(lg_led) else None
    teams = []
    for t, tinfo in info.items():
        s = st.get(t)
        if not s or not s["n"]:
            continue
        el = s["n"] >= _INS_MIN_GAMES
        tot_min = sum(s["min"]) or 1
        led_n, trl_n = sum(s["led"]), sum(s["trl"])
        hold = s["led"][0] / led_n if led_n else None
        z = None
        if el and p_hold and 0 < p_hold < 1 and led_n * p_hold * (1 - p_hold) >= 2:
            z = round((s["led"][0] - led_n * p_hold) / math.sqrt(led_n * p_hold * (1 - p_hold)), 1)
        teams.append({"id": t, "short": tinfo.get("short", tinfo["name"]), "games": s["n"], "eligible": el,
                      "share": [round(m / tot_min * 100) for m in s["min"]],
                      "led": {"n": led_n, "w": s["led"][0], "d": s["led"][1], "l": s["led"][2],
                              "hold_pct": round(hold * 100) if hold is not None else None, "dropped_pts": s["led_drop"], "z": z},
                      "trailed": {"n": trl_n, "w": s["trl"][0], "d": s["trl"][1], "l": s["trl"][2],
                                  "pts": s["trl_pts"], "ppg": round(s["trl_pts"] / trl_n, 2) if trl_n else None}})
    teams.sort(key=lambda x: (not x["eligible"], -(x["led"]["hold_pct"] if x["led"]["hold_pct"] is not None else -1), x["short"]))
    flagged = [x["short"] for x in teams if x["eligible"] and x["led"]["z"] is not None and abs(x["led"]["z"]) >= 2]
    warnings = []
    if skipped and skipped / max(1, used + skipped) > 0.05:
        warnings.append(f"득점 기록이 스코어와 맞지 않거나 시각이 없는 {skipped}경기는 제외했습니다.")
    return jsonify({
        "league": label, "year": year, "matches": used, "skipped": skipped, "teams": teams, "flagged": flagged,
        "min_games": _INS_MIN_GAMES, "warnings": warnings,
        "league_avg": {"hold_pct": round(p_hold * 100) if p_hold is not None else None,
                       "led_games": sum(lg_led),
                       "trailed_ppg": round((lg_trl[0] * 3 + lg_trl[1]) / sum(lg_trl), 2) if sum(lg_trl) else None,
                       "trailed_games": sum(lg_trl)},
        "limits": "리드·뒤짐 = 경기 중 한 번이라도 앞선/뒤진 경기(양쪽 다 해당 가능) · 리드 지킨 비율 = 그중 승리 비율 · "
                  "시각은 분+추가시간, 경기 종료는 95분(마지막 골이 더 늦으면 그 직후)으로 근사 · 득점 기록이 스코어와 맞는 경기만 · "
                  "상대 강도·퇴장 미보정이라 참고용"})


@app.route("/api/insights/pass-hub")
@cached_response(ttl=3600)
def insights_pass_hub():
    """패스 허브 의존도 — 경기별로 팀 패스(보낸+받은) 관여의 몇 %가 가장 많이 관여한 한 선수에게 몰리는가.
    K리그 공식 패스 행렬(2023~) 기준. 팀 평소보다 허브 지분이 높았던 경기 vs 낮았던 경기 PPG 도 비교."""
    sc = _ins_scope()
    if sc is None:
        return jsonify({"error": "league must be k1 or k2"}), 400
    label, tid, year, ycond, yp = sc
    info = {t["sofascore_id"]: t for t in TEAMS if t.get("league") == label}
    conn = sqlite3.connect(DB_PATH)
    try:
        evs = _ins_events(conn, tid, ycond, yp)
        ids = {e[0] for e in evs}
        edges = conn.execute(
            "SELECT p.event_id, p.team_id, p.passer_kid, p.receiver_kid, p.passes FROM kleague_pass_edge p "
            "JOIN events e ON e.id = p.event_id WHERE e.tournament_id = ?" + ycond, (tid, *yp)).fetchall()
        pl = conn.execute(
            "SELECT p.event_id, p.team_id, p.player_kid, p.player_name, p.position FROM kleague_pass_player p "
            "JOIN events e ON e.id = p.event_id WHERE e.tournament_id = ?" + ycond, (tid, *yp)).fetchall()
    finally:
        conn.close()
    pname = {}
    for ev, t, kid, nm, pos in pl:
        pname[(ev, t, kid)] = (nm, pos)
    inv, tot = {}, {}
    for ev, t, a, b, n in edges:
        if ev not in ids:
            continue
        d = inv.setdefault((ev, t), {})
        d[a] = d.get(a, 0) + n
        d[b] = d.get(b, 0) + n
        tot[(ev, t)] = tot.get((ev, t), 0) + n
    pts, ev_ts = {}, {}
    for ev, h, a, _ts, hs, as_ in evs:
        ev_ts[ev] = _ts
        pts[(ev, h)] = (_ins_pts(hs, as_), hs, as_)
        pts[(ev, a)] = (_ins_pts(as_, hs), as_, hs)

    per_team = {}
    for (ev, t), d in inv.items():
        total = tot[(ev, t)]
        if total < 50:
            continue
        top = sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))
        s1, s2 = top[0][1] / (2 * total), (top[0][1] + (top[1][1] if len(top) > 1 else 0)) / (2 * total)
        nm, pos = pname.get((ev, t, top[0][0]), (f"선수{top[0][0]}", None))
        per_team.setdefault(t, []).append({"ev": ev, "s1": s1, "s2": s2, "hub": top[0][0], "name": nm, "pos": pos})

    teams, recs = [], []
    for t, tinfo in info.items():
        L = per_team.get(t, [])
        if not L:
            continue
        mean1 = sum(x["s1"] for x in L) / len(L)
        cnt = {}
        for x in L:
            cnt[x["hub"]] = cnt.get(x["hub"], 0) + 1
        main_kid = max(cnt, key=lambda k: (cnt[k], -k))
        main = next(x for x in L if x["hub"] == main_kid)
        for x in L:
            p = pts.get((x["ev"], t))
            if p:
                recs.append({"rel": x["s1"] - mean1, "pts": p[0], "gf": p[1], "ga": p[2]})
        teams.append({"id": t, "short": tinfo.get("short", tinfo["name"]), "matches": len(L), "eligible": len(L) >= _INS_MIN_GAMES,
                      "hub_share": round(mean1 * 100, 1), "top2_share": round(sum(x["s2"] for x in L) / len(L) * 100, 1),
                      "main_hub": {"name": main["name"], "pos": main["pos"], "times": cnt[main_kid], "pct": round(cnt[main_kid] / len(L) * 100)},
                      "hubs": len(cnt),
                      # 최근 5경기 허브(최신순) — 스카우팅 요약이 '지금도' 같은 선수가 거점인지 확인하는 데 사용
                      "recent_hubs": [{"name": x["name"], "pos": x["pos"], "is_main": x["hub"] == main_kid}
                                      for x in sorted(L, key=lambda x: -ev_ts.get(x["ev"], 0))[:5]]})
    elig = [t for t in teams if t["eligible"]]
    teams.sort(key=lambda t: (-(t["hub_share"] if t["eligible"] else -1), t["short"]))
    lg = round(sum(t["hub_share"] for t in elig) / len(elig), 1) if elig else None

    hi = _rest_stat([r for r in recs if r["rel"] >= 0.02])
    lo = _rest_stat([r for r in recs if r["rel"] <= -0.02])
    cmp_ = _rest_compare(hi, lo)
    clean = lambda s: {k: v for k, v in s.items() if k != "_sd"}   # noqa: E731
    if cmp_ is None:
        verdict = {"level": "insufficient", "text": "표본이 부족해 판정할 수 없습니다."}
    elif cmp_["significant"]:
        verdict = {"level": "some", "text": f"팀 평소보다 허브 지분이 높았던 경기의 PPG가 낮았던 경기보다 {cmp_['diff']:+.2f} (z={cmp_['z']:+.1f}) 차이입니다."}
    else:
        verdict = {"level": "none", "text": "허브 지분이 평소보다 높거나 낮았던 경기 사이에 성적 차이가 있다는 통계적 근거는 확인되지 않았습니다."}
    return jsonify({"league": label, "year": year, "teams": teams, "league_hub_share": lg, "min_games": _INS_MIN_GAMES,
                    "hub_high": {"label": "평소보다 허브 집중 (+2%p↑)", **clean(hi)}, "hub_low": {"label": "평소보다 분산 (−2%p↓)", **clean(lo)},
                    "high_vs_low": cmp_, "verdict": verdict, "matches": len(recs),
                    "limits": "허브 지분 = 한 선수의 (보낸+받은) 패스 관여 ÷ 팀 총 패스 관여(패스 1회=2관여) · 공식 패스 행렬 2023~ · 점유율·상대 압박·경기 상황에 따라 달라져 인과가 아님"})


@app.route("/api/data-freshness")
@cached_response(ttl=1800)
def data_freshness():
    """SofaScore 의존 데이터의 리그별 '마지막 수집 경기일'과 그 뒤 미반영 경기 수 — 인사이트 카드 기준일 배지용.
    공백은 오늘이 아니라 '리그 최신 종료 경기' 기준(비시즌 오탐 없음, analysis/audit_collection_gaps.py와 같은 기준)."""
    year = (request.args.get("year") or "all").strip()
    if year != "all" and not year.isdigit():
        return jsonify({"error": "year must be YYYY or all"}), 400
    ycond, yp = "", ()
    if year != "all":
        lo, hi = _year_range(year)
        ycond, yp = " AND e.date_ts >= ? AND e.date_ts < ?", (lo, hi)
    day = lambda ts: datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else None   # noqa: E731
    conn = sqlite3.connect(DB_PATH)
    try:
        out = {}
        for key, tid in (("k1", 410), ("k2", 777)):
            rows = [r for r in conn.execute(
                "SELECT e.id, e.date_ts,"
                " EXISTS(SELECT 1 FROM match_player_stats m WHERE m.event_id = e.id AND m.rating IS NOT NULL),"
                " EXISTS(SELECT 1 FROM match_shotmap s WHERE s.event_id = e.id)"
                " FROM events e WHERE e.tournament_id = ? AND e.home_score IS NOT NULL AND e.away_score IS NOT NULL" + ycond,
                (tid, *yp)).fetchall() if r[0] not in EXCLUDED_EVENT_IDS]
            if not rows:
                continue
            latest = max(r[1] for r in rows)
            srcs = {}
            for name, idx in (("mps", 2), ("shotmap", 3)):
                last = max((r[1] for r in rows if r[idx]), default=None)
                srcs[name] = {"last": day(last), "missing": sum(1 for r in rows if last is None or r[1] > last)}
            out[key] = {"latest": day(latest), "matches": len(rows), "sources": srcs}
    finally:
        conn.close()
    return jsonify({"year": year, "leagues": out})


@app.route("/api/insights/player-detail")
@cached_response(ttl=1800)
def insights_player_detail():
    player_id = request.args.get("playerId", "").strip()
    pos       = request.args.get("pos", "F")
    year      = request.args.get("year") or _current_season()
    if not player_id:
        return jsonify({"error": "playerId required"}), 400

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    # 기본 정보
    info = conn.execute("""
        SELECT COALESCE(p.name_ko, m.player_name, p.name) as name_ko, m.player_name, m.team_id, m.position
        FROM match_player_stats m LEFT JOIN players p ON m.player_id = p.id
        WHERE m.player_id = ? LIMIT 1
    """, (player_id,)).fetchone()

    if not info:
        conn.close()
        return jsonify({"error": "not found"}), 404

    # year 필터 (m.match_date 기준)
    year_cond = ""
    year_params: tuple = ()
    if year and year != "all":
        try:
            y = int(year)
            year_cond = "AND m.match_date >= ? AND m.match_date < ?"
            year_params = (f"{y}-01-01", f"{y+1}-01-01")
        except (ValueError, TypeError):
            year = "all"

    # 사용 가능한 시즌 목록 (UI 필터 옵션용)
    seasons = conn.execute("""
        SELECT DISTINCT substr(match_date, 1, 4) AS yr
        FROM match_player_stats
        WHERE player_id = ? AND minutes_played > 0 AND match_date IS NOT NULL
        ORDER BY yr DESC
    """, (player_id,)).fetchall()
    season_list = [r["yr"] for r in seasons if r["yr"]]

    # 경기별 스탯 (최신순, 최대 30경기, year 필터)
    rows = conn.execute(f"""
        SELECT m.match_date,
               e.home_team_id, e.away_team_id, e.home_team_name, e.away_team_name,
               e.home_score, e.away_score, m.is_home,
               m.minutes_played, m.rating,
               m.goals, COALESCE(m.expected_goals, 0) as xg,
               m.total_passes, m.accurate_passes, m.accurate_passes_pct,
               m.key_passes, m.assists,
               m.tackles, COALESCE(m.interceptions, 0) as interceptions,
               m.clearances, COALESCE(m.blocked_shots, 0) as blocked_shots,
               COALESCE(m.ball_recovery, 0) as ball_recovery,
               COALESCE(m.challenge_lost, 0) as challenge_lost,
               m.aerial_won, m.duel_won,
               m.total_shots, m.shots_on_target
        FROM match_player_stats m
        JOIN events e ON m.event_id = e.id
        WHERE m.player_id = ? AND m.minutes_played > 0 {year_cond}
        ORDER BY m.match_date DESC LIMIT 30
    """, (player_id,) + year_params).fetchall()

    matches = []
    for r in rows:
        opp_id   = r["away_team_id"] if r["is_home"] else r["home_team_id"]
        opp_name = r["away_team_name"] if r["is_home"] else r["home_team_name"]
        score    = f"{r['home_score']}-{r['away_score']}"
        # 수비P: 순수 수비행동(태클+인터셉트×1.5+클리어+슈팅차단+볼회수×0.5−피드리블). 공중볼/듀얼 제외.
        def_score = round(
            ((r["tackles"] or 0) + (r["interceptions"] or 0)*1.5
             + (r["clearances"] or 0) + (r["blocked_shots"] or 0)
             + (r["ball_recovery"] or 0)*0.5 - (r["challenge_lost"] or 0))
            / r["minutes_played"] * 90, 2
        ) if r["minutes_played"] else 0
        matches.append({
            "date":       r["match_date"],
            "opponent":   _ko_team(opp_id, opp_name),
            "score":      score,
            "is_home":    bool(r["is_home"]),
            "mins":       r["minutes_played"],
            "rating":     round(r["rating"], 2) if r["rating"] else None,
            "goals":      r["goals"] or 0,
            "xg":         round(r["xg"], 2),
            "assists":    r["assists"] or 0,
            "pass_acc":   round(r["accurate_passes_pct"], 1) if r["accurate_passes_pct"] else None,
            "key_passes": r["key_passes"] or 0,
            "tackles":    r["tackles"] or 0,
            "def_score":  def_score,
            "shots":      r["total_shots"] or 0,
        })

    # 포지션 평균 (비교용) — year 일치
    avg = conn.execute(f"""
        SELECT ROUND(AVG(rating), 2) as avg_rating,
               ROUND(AVG(goals), 2) as avg_goals,
               ROUND(AVG(COALESCE(expected_goals,0)), 2) as avg_xg,
               ROUND(AVG(CAST(accurate_passes AS REAL)/NULLIF(total_passes,0)*100), 1) as avg_pass_acc,
               ROUND(AVG(tackles), 2) as avg_tackles
        FROM match_player_stats m
        WHERE position = ? AND minutes_played >= 45 {year_cond}
    """, (pos,) + year_params).fetchone()

    # 본인 시즌 요약 (KPI) — 평균/합계
    own = conn.execute(f"""
        SELECT COUNT(*) as games,
               SUM(minutes_played) as mins,
               ROUND(AVG(rating), 2) as avg_rating,
               SUM(goals) as goals,
               ROUND(SUM(COALESCE(expected_goals,0)), 2) as xg_sum,
               SUM(assists) as assists,
               SUM(key_passes) as key_passes,
               SUM(tackles) as tackles,
               ROUND(AVG(CAST(accurate_passes AS REAL)/NULLIF(total_passes,0)*100), 1) as pass_acc_avg
        FROM match_player_stats m
        WHERE player_id = ? AND minutes_played > 0 {year_cond}
    """, (player_id,) + year_params).fetchone()

    conn.close()
    return jsonify({
        "player_id": int(player_id),
        "name":  info["name_ko"] or info["player_name"] or "",
        "team":  _ko_team(info["team_id"], ""),
        "pos":   pos,
        "year":  year,
        "seasons": season_list,
        "matches": matches,
        "pos_avg": {
            "rating":   avg["avg_rating"],
            "goals":    avg["avg_goals"],
            "xg":       avg["avg_xg"],
            "pass_acc": avg["avg_pass_acc"],
            "tackles":  avg["avg_tackles"],
        },
        "own_summary": {
            "games":        own["games"] or 0,
            "mins":         own["mins"] or 0,
            "avg_rating":   own["avg_rating"],
            "goals":        own["goals"] or 0,
            "xg":           own["xg_sum"] or 0,
            "assists":      own["assists"] or 0,
            "key_passes":   own["key_passes"] or 0,
            "tackles":      own["tackles"] or 0,
            "pass_acc":     own["pass_acc_avg"],
        },
    })


# ── K리그2 다음 경기 일정 ─────────────────────────────────
KLEAGUE_TEAM_CODE = {
    # K2
    "K02": "suwon",   "K06": "busan",   "K07": "jeonnam", "K08": "seongnam",
    "K17": "daegu",   "K20": "gyeongnam","K29": "suwon_fc","K31": "seouland",
    "K32": "ansan",   "K34": "asan",    "K36": "gimpo",   "K37": "cheongju",
    "K38": "cheonan", "K39": "hwaseong","K40": "paju",    "K41": "gimhae",
    "K42": "yongin",
    # K1
    "K01": "ulsan",   "K03": "pohang",  "K04": "jeju",    "K05": "jeonbuk",
    "K09": "fcseoul", "K10": "daejeon", "K18": "incheon", "K21": "gangwon",
    "K22": "gwangju", "K26": "bucheon", "K27": "anyang",  "K35": "gimcheon",
}
# kid(K01…) → SofaScore 팀 ID — round 조인용
_KID_TO_SSID = {
    kid: next((t["sofascore_id"] for t in TEAMS if t["id"] == slug), None)
    for kid, slug in KLEAGUE_TEAM_CODE.items()
}

def _fetch_all_games_db(league_id, year):
    """kleague_schedule DB + events round 조회 → API 호환 형식 리스트 반환."""
    import sqlite3
    try:
        con = sqlite3.connect(DB_PATH)
        cur = con.cursor()
        cur.execute("""
            SELECT game_date, game_time, home_kid, away_kid,
                   home_team_name, away_team_name, home_goal, away_goal, end_yn
            FROM kleague_schedule
            WHERE year=? AND league_id=?
            ORDER BY game_date, game_time
        """, (year, league_id))
        ks_rows = cur.fetchall()
        # date_ts 범위 조건 → idx_events_date 인덱스 활용
        cur.execute("""
            SELECT date(date_ts, 'unixepoch'), home_team_id, round
            FROM events
            WHERE round IS NOT NULL
              AND date_ts >= strftime('%s', ?) AND date_ts < strftime('%s', ?)
        """, (f"{year}-01-01", f"{year+1}-01-01"))
        round_map = {(r[0], r[1]): r[2] for r in cur.fetchall()}
        con.close()
    except Exception:
        return []
    games = []
    for row in ks_rows:
        gdate, gtime, hkid, akid, hname, aname, hgoal, agoal, end_yn = row
        home_ssid = _KID_TO_SSID.get(hkid)
        rnd = round_map.get((gdate, home_ssid)) if home_ssid else None
        finished = end_yn == 'Y'
        games.append({
            "gameDate":     gdate.replace('-', '.'),
            "gameTime":     gtime or "",
            "homeTeam":     hkid,
            "awayTeam":     akid,
            "homeTeamName": hname or hkid,
            "awayTeamName": aname or akid,
            "homeGoal":     hgoal,
            "awayGoal":     agoal,
            "endYn":        end_yn,
            "gameStatus":   "FE" if finished else "SC",
            "roundId":      rnd,
            "fieldName":    "",
        })
    return games


def _fetch_k2_all_games(year=None):
    """K2 전체 경기(완료+예정) — kleague_schedule DB 기반, 외부 API 미사용."""
    import datetime
    if year is None:
        year = datetime.datetime.now().year
    _ck = f"k2|{year}"
    _now = time.time()
    with _GAMES_CACHE_LOCK:
        _hit = _GAMES_CACHE.get(_ck)
        if _hit and _hit[0] > _now:
            return _hit[1]
    games = _fetch_all_games_db(2, year)
    if games:
        with _GAMES_CACHE_LOCK:
            _GAMES_CACHE[_ck] = (_now + _GAMES_CACHE_TTL, games)
    return games

def _parse_k2_game(g):
    """K리그 API 경기 dict → 통일 포맷"""
    home_code = g.get("homeTeam", "")
    away_code = g.get("awayTeam", "")
    home_id   = KLEAGUE_TEAM_CODE.get(home_code)
    away_id   = KLEAGUE_TEAM_CODE.get(away_code)
    home_info = next((t for t in TEAMS if t["id"] == home_id), None)
    away_info = next((t for t in TEAMS if t["id"] == away_id), None)
    finished  = g.get("endYn") == "Y" or g.get("gameStatus") == "FE"
    return {
        "date":       g.get("gameDate", ""),
        "time":       g.get("gameTime", ""),
        "round":      g.get("roundId"),
        "home_code":  home_code,
        "away_code":  away_code,
        "home_id":    home_id,
        "away_id":    away_id,
        "home_name":  home_info["name"]  if home_info else g.get("homeTeamName", home_code),
        "away_name":  away_info["name"]  if away_info else g.get("awayTeamName", away_code),
        "home_short": home_info["short"] if home_info else g.get("homeTeamName", home_code),
        "away_short": away_info["short"] if away_info else g.get("awayTeamName", away_code),
        "venue":      g.get("fieldName", ""),
        "finished":   finished,
        "home_score": g.get("homeGoal") if finished else None,
        "away_score": g.get("awayGoal") if finished else None,
    }

@app.route("/api/k2/schedule")
@cached_response(ttl=21600)  # 6시간 (_GAMES_CACHE와 동일)
def get_k2_schedule():
    """K2 예정 경기 + 팀별 다음 경기"""
    import datetime
    now_str = datetime.datetime.now().strftime("%Y.%m.%d")
    try:
        raw = _fetch_k2_all_games()
    except Exception:
        return jsonify({"upcoming": [], "next_by_team": {}}), 200

    upcoming = []
    for g in raw:
        if g.get("endYn") == "Y" or g.get("gameStatus") == "FE":
            continue
        if g.get("gameDate", "") < now_str:
            continue
        upcoming.append(_parse_k2_game(g))
    upcoming.sort(key=lambda x: (x["date"], x["time"]))

    next_by_team = {}
    for g in upcoming:
        for side in ("home_id", "away_id"):
            tid = g.get(side)
            if tid and tid not in next_by_team:
                next_by_team[tid] = {**g, "is_home": side == "home_id"}

    return jsonify({"upcoming": upcoming, "next_by_team": next_by_team})


@app.route("/api/k2/rounds")
@cached_response(ttl=21600)
def get_k2_rounds():
    """K2 라운드 목록 + 각 라운드 경기 결과/예정"""
    import datetime
    try:
        raw = _fetch_k2_all_games()
    except Exception:
        return jsonify({"rounds": [], "current_round": None}), 200

    games_by_round = {}
    for g in raw:
        r = g.get("roundId")
        if not r:
            continue
        if r not in games_by_round:
            games_by_round[r] = []
        games_by_round[r].append(_parse_k2_game(g))

    rounds = []
    now_str = datetime.datetime.now().strftime("%Y.%m.%d")
    current_round = None
    for rnd in sorted(games_by_round.keys()):
        items = sorted(games_by_round[rnd], key=lambda x: (x["date"], x["time"]))
        finished_count = sum(1 for g in items if g["finished"])
        rounds.append({
            "round":    rnd,
            "games":    items,
            "finished": finished_count,
            "total":    len(items),
        })
        # 가장 최근 완료 라운드 or 진행 중 라운드를 current로
        if finished_count > 0:
            current_round = rnd

    return jsonify({"rounds": rounds, "current_round": current_round})


def _fetch_k1_all_games(year=None):
    """K1 전체 경기(완료+예정) — kleague_schedule DB 기반, 외부 API 미사용."""
    import datetime
    if year is None:
        year = datetime.datetime.now().year
    _ck = f"k1|{year}"
    _now = time.time()
    with _GAMES_CACHE_LOCK:
        _hit = _GAMES_CACHE.get(_ck)
        if _hit and _hit[0] > _now:
            return _hit[1]
    games = _fetch_all_games_db(1, year)
    if games:
        with _GAMES_CACHE_LOCK:
            _GAMES_CACHE[_ck] = (_now + _GAMES_CACHE_TTL, games)
    return games


def _parse_k1_game(g):
    """K1 API 경기 dict → 통일 포맷"""
    home_code = g.get("homeTeam", "")
    away_code = g.get("awayTeam", "")
    home_id   = KLEAGUE_TEAM_CODE.get(home_code)
    away_id   = KLEAGUE_TEAM_CODE.get(away_code)
    home_info = next((t for t in TEAMS if t["id"] == home_id), None)
    away_info = next((t for t in TEAMS if t["id"] == away_id), None)
    finished  = g.get("endYn") == "Y" or g.get("gameStatus") == "FE"
    return {
        "date":       g.get("gameDate", ""),
        "time":       g.get("gameTime", ""),
        "round":      g.get("roundId"),
        "home_code":  home_code,
        "away_code":  away_code,
        "home_id":    home_id,
        "away_id":    away_id,
        "home_name":  home_info["name"]  if home_info else g.get("homeTeamName", home_code),
        "away_name":  away_info["name"]  if away_info else g.get("awayTeamName", away_code),
        "home_short": home_info["short"] if home_info else g.get("homeTeamName", home_code),
        "away_short": away_info["short"] if away_info else g.get("awayTeamName", away_code),
        "venue":      g.get("fieldName", ""),
        "finished":   finished,
        "home_score": g.get("homeGoal") if finished else None,
        "away_score": g.get("awayGoal") if finished else None,
    }


@app.route("/api/k1/schedule")
@cached_response(ttl=21600)
def get_k1_schedule():
    """K1 예정 경기 + 팀별 다음 경기"""
    import datetime
    now_str = datetime.datetime.now().strftime("%Y.%m.%d")
    try:
        raw = _fetch_k1_all_games()
    except Exception:
        return jsonify({"upcoming": [], "next_by_team": {}}), 200

    upcoming = []
    for g in raw:
        if g.get("endYn") == "Y" or g.get("gameStatus") == "FE":
            continue
        if g.get("gameDate", "") < now_str:
            continue
        upcoming.append(_parse_k1_game(g))
    upcoming.sort(key=lambda x: (x["date"], x["time"]))

    next_by_team = {}
    for g in upcoming:
        for side in ("home_id", "away_id"):
            tid = g.get(side)
            if tid and tid not in next_by_team:
                next_by_team[tid] = {**g, "is_home": side == "home_id"}

    return jsonify({"upcoming": upcoming, "next_by_team": next_by_team})


@app.route("/api/k1/rounds")
@cached_response(ttl=21600)
def get_k1_rounds():
    """K1 라운드 목록 + 각 라운드 경기 결과/예정"""
    try:
        raw = _fetch_k1_all_games()
    except Exception:
        return jsonify({"rounds": [], "current_round": None}), 200

    games_by_round = {}
    for g in raw:
        r = g.get("roundId")
        if not r:
            continue
        if r not in games_by_round:
            games_by_round[r] = []
        games_by_round[r].append(_parse_k1_game(g))

    rounds = []
    current_round = None
    for rnd in sorted(games_by_round.keys()):
        items = sorted(games_by_round[rnd], key=lambda x: (x["date"], x["time"]))
        finished_count = sum(1 for g in items if g["finished"])
        rounds.append({
            "round":    rnd,
            "games":    items,
            "finished": finished_count,
            "total":    len(items),
        })
        if finished_count > 0:
            current_round = rnd

    return jsonify({"rounds": rounds, "current_round": current_round})


@app.route("/api/round-predictions")
@cached_response(ttl=21600)  # 6시간 — 계산 비용 큼(_predict_core×경기수). 라운드는 주 단위라 안전.
                             # 데이터 업데이트 시 invalidate_api_cache + _warm_cache로 재계산됨.
def round_predictions():
    """
    라운드별 사전 예측 — look-ahead bias 차단.
    각 경기의 예측은 해당 라운드 시작일(가장 이른 경기 날짜) 0시 cutoff로 산출.
    R1~R(N-1) 데이터만 사용해 RN을 예측.
    """
    import datetime as _dt
    league = request.args.get("league", "k2").lower()
    round_no = request.args.get("round", type=int)
    if not round_no:
        return jsonify({"error": "round required"}), 400
    tid = 410 if league == "k1" else 777

    try:
        raw = _fetch_k1_all_games() if league == "k1" else _fetch_k2_all_games()
    except Exception:
        return jsonify({"league": league.upper(), "round": round_no, "matches": []})

    parser = _parse_k1_game if league == "k1" else _parse_k2_game
    games = [parser(g) for g in raw if g.get("roundId") == round_no]
    if not games:
        return jsonify({"league": league.upper(), "round": round_no, "matches": []})

    games_sorted = sorted(games, key=lambda x: (x["date"], x["time"]))
    earliest_date = games_sorted[0]["date"]
    try:
        earliest_dt = _dt.datetime.strptime(earliest_date, "%Y.%m.%d")
    except ValueError:
        return jsonify({"league": league.upper(), "round": round_no, "matches": []})
    as_of_ts = int(earliest_dt.timestamp())
    year = str(earliest_dt.year)

    SLUG_TO_SS = {t["id"]: t["sofascore_id"] for t in TEAMS}

    conn = sqlite3.connect(DB_PATH)
    cur  = conn.cursor()

    matches = []
    n_pred = n_hit = 0
    for g in games_sorted:
        h_slug, a_slug = g["home_id"], g["away_id"]
        h_ss = SLUG_TO_SS.get(h_slug)
        a_ss = SLUG_TO_SS.get(a_slug)
        m = {
            "home_id":    h_slug,
            "away_id":    a_slug,
            "home_short": g["home_short"],
            "away_short": g["away_short"],
            "date":       g["date"],
            "time":       g["time"],
            "finished":   g["finished"],
            "actual_score": (
                {"home": g["home_score"], "away": g["away_score"]}
                if g["finished"] and g["home_score"] is not None else None
            ),
        }
        if not h_ss or not a_ss:
            m["pred"] = None
            m["note"] = "팀 매핑 누락"
            matches.append(m); continue

        pred = _predict_core(cur, h_ss, a_ss, tid, as_of_ts, year)
        if not pred:
            m["pred"] = None
            m["note"] = "표본 부족 (cold start)"
            matches.append(m); continue

        top = pred.get("top_scores") or []
        _p = {"home": pred["pred_home"], "draw": pred["pred_draw"], "away": pred["pred_away"]}
        pred_outcome = max(_p, key=_p.get)
        tsbo = pred.get("top_score_by_outcome") or {}
        m["pred"] = {
            "home_pct":  pred["pred_home"],
            "draw_pct":  pred["pred_draw"],
            "away_pct":  pred["pred_away"],
            "pred_outcome": pred_outcome,
            # 예측 결과(승/무/패)와 일치하는 최빈 스코어 (전체 최빈은 대개 1-0이라 모순 생김)
            "top_score": tsbo.get(pred_outcome) or (top[0] if top else None),
            "lam_home":  round(pred["lam_home"], 2),
            "lam_away":  round(pred["lam_away"], 2),
        }
        n_pred += 1
        if g["finished"] and g["home_score"] is not None:
            try:
                hs, ag = int(g["home_score"]), int(g["away_score"])
                actual = "home" if hs > ag else "away" if ag > hs else "draw"
                m["pred"]["actual"] = actual
                m["pred"]["hit"]    = (pred_outcome == actual)
                if pred_outcome == actual:
                    n_hit += 1
            except (TypeError, ValueError):
                pass
        matches.append(m)

    conn.close()
    summary = None
    if n_pred:
        n_judged = sum(1 for m in matches if m.get("pred", {}).get("actual"))
        n_judged_hit = sum(1 for m in matches if m.get("pred", {}).get("hit"))
        if n_judged:
            summary = {
                "n_total":   n_judged,
                "n_hit":     n_judged_hit,
                "hit_pct":   round(n_judged_hit / n_judged * 100, 1),
            }
    return jsonify({
        "league":     league.upper(),
        "round":      round_no,
        "as_of_date": earliest_date,
        "matches":    matches,
        "summary":    summary,
    })


@app.route("/api/player-vs-teams")
@cached_response(ttl=3600)
def get_player_vs_teams():
    """선수가 상대팀별로 기록한 성적 (평점·G+A·출전수)"""
    player_id = request.args.get("playerId", type=int)
    if not player_id:
        return jsonify([]), 400

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("""
        SELECT
            CASE WHEN mps.is_home=1 THEN e.away_team_id ELSE e.home_team_id END AS opp_ss_id,
            COUNT(*)                    AS games,
            SUM(mps.goals)              AS goals,
            SUM(mps.assists)            AS assists,
            SUM(mps.goals+mps.assists)  AS ga,
            AVG(mps.rating)             AS avg_rating,
            AVG(mps.minutes_played)     AS avg_mins,
            SUM(mps.shots_on_target)    AS sot,
            SUM(mps.key_passes)         AS key_passes
        FROM match_player_stats mps
        JOIN events e ON mps.event_id = e.id
        WHERE mps.player_id = ? AND e.tournament_id = 777
        GROUP BY opp_ss_id
        HAVING games >= 1
        ORDER BY avg_rating DESC NULLS LAST
    """, (player_id,)).fetchall()
    conn.close()

    result = []
    for r in rows:
        opp_info = next((t for t in TEAMS if t["sofascore_id"] == r["opp_ss_id"]), None)
        opp_name = opp_info["short"] if opp_info else str(r["opp_ss_id"])
        result.append({
            "opp_id":    r["opp_ss_id"],
            "opp_name":  opp_name,
            "games":     r["games"],
            "goals":     r["goals"] or 0,
            "assists":   r["assists"] or 0,
            "ga":        r["ga"] or 0,
            "avg_rating": round(r["avg_rating"], 2) if r["avg_rating"] else None,
            "avg_mins":  round(r["avg_mins"] or 0),
            "sot":       r["sot"] or 0,
            "key_passes": r["key_passes"] or 0,
        })
    return jsonify(result)


# ── 선수 상태 (부상/출전정지/정상) 관리 API ─────────────

def _load_status():
    if os.path.exists(STATUS_FILE):
        with open(STATUS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def _save_status(data):
    with open(STATUS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

@app.route("/api/player-status", methods=["GET"])
def get_player_status():
    """전체 선수 상태 조회. ?teamId=xxx 로 팀 필터 가능."""
    data = _load_status()
    team_id = request.args.get("teamId", "")
    if team_id:
        data = {k: v for k, v in data.items() if v.get("teamId") == team_id}
    return jsonify(data)

_STATUS_VALUES = {"available", "injured", "suspended", "doubtful"}
_STATUS_MAX_ENTRIES = 5000


@app.route("/api/player-status", methods=["POST"])
@login_required_api
def update_player_status():
    """선수 상태 업데이트. body: {playerId, teamId, name, status, note, returnDate}
    status: "available" | "injured" | "suspended" | "doubtful"
    공개 쓰기 API라 saves/squads와 같은 본문 검증(_payload_problem) + 상태값 화이트리스트 + 항목 수 상한.
    """
    body = request.get_json(silent=True)
    bad = _payload_problem(body)
    if bad:
        return jsonify({"error": bad}), 400
    pid = str(body.get("playerId", ""))
    if not pid or not _SAFE_ID_RE.match(pid) or len(pid) > 20:
        return jsonify({"error": "valid playerId required"}), 400
    status = body.get("status", "available")
    if status not in _STATUS_VALUES:
        return jsonify({"error": "invalid status"}), 400
    data = _load_status()
    if pid not in data and status != "available" and len(data) >= _STATUS_MAX_ENTRIES:
        return jsonify({"error": "too many entries"}), 400
    if status == "available" and pid in data:
        del data[pid]
    else:
        data[pid] = {
            "playerId": pid,
            "teamId": body.get("teamId", ""),
            "name": body.get("name", ""),
            "status": status,
            "note": body.get("note", ""),
            "returnDate": body.get("returnDate", ""),
            "updatedAt": datetime.now().isoformat(),
        }
    _save_status(data)
    return jsonify({"ok": True, "total": len(data)})

@app.route("/api/player-status/<player_id>", methods=["DELETE"])
@login_required_api
def delete_player_status(player_id):
    """선수 상태 삭제 (정상 복귀)"""
    data = _load_status()
    if player_id in data:
        del data[player_id]
        _save_status(data)
    return jsonify({"ok": True})


_BACKTEST_CACHE = {}  # {(league,year): {ts:..., data:...}}
_BACKTEST_TTL_SEC = 600


@app.route("/api/next-round")
@cached_response(ttl=1800)
def next_round():
    """
    다가오는 가장 빠른 라운드(같은 주차 묶음) 경기 + 모델 예측.
    누적 정확도(백테스트 hit/Brier)도 함께 반환해 사용자가 신뢰도 정직하게 인지.
    """
    import datetime as _dt, time as _time
    league = request.args.get("league", "k2").lower()
    tid = 410 if league == "k1" else 777

    db_path = DB_PATH
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    now_ts = int(_dt.datetime.now().timestamp())
    rows = cur.execute("""
        SELECT e.id, e.date_ts, e.home_team_id,
               COALESCE(th.short_name, e.home_team_name) AS home_name,
               e.away_team_id,
               COALESCE(ta.short_name, e.away_team_name) AS away_name,
               e.venue_name
        FROM events e
        LEFT JOIN teams th ON e.home_team_id = th.id
        LEFT JOIN teams ta ON e.away_team_id = ta.id
        WHERE e.tournament_id=? AND e.home_score IS NULL AND e.date_ts > ?
        ORDER BY e.date_ts ASC
    """, (tid, now_ts)).fetchall()

    if not rows:
        conn.close()
        return jsonify({"league": league.upper(), "matches": []})

    earliest_week = _dt.datetime.fromtimestamp(rows[0][1]).strftime("%Y-W%W")
    same_week = [r for r in rows if _dt.datetime.fromtimestamp(r[1]).strftime("%Y-W%W") == earliest_week]
    year = str(_dt.datetime.fromtimestamp(rows[0][1]).year)

    # 라운드 번호 추정 (백테스트와 동일: 같은 주차 = 같은 라운드)
    rounds = {}
    for (ts,) in cur.execute("""
        SELECT date_ts FROM events
        WHERE tournament_id=? AND home_score IS NOT NULL
          AND strftime('%Y', datetime(date_ts,'unixepoch','localtime'))=?
        ORDER BY date_ts ASC
    """, (tid, year)).fetchall():
        wk = _dt.datetime.fromtimestamp(ts).strftime("%Y-W%W")
        if wk not in rounds:
            rounds[wk] = len(rounds) + 1
    next_round_no = len(rounds) + 1

    def recent_formation(team_id):
        row = cur.execute("""
            SELECT ml.formation
            FROM match_lineups ml
            JOIN events e2 ON ml.event_id = e2.id
            WHERE ((e2.home_team_id=? AND ml.is_home=1) OR (e2.away_team_id=? AND ml.is_home=0))
              AND ml.formation IS NOT NULL AND ml.formation != ''
              AND e2.tournament_id=? AND e2.home_score IS NOT NULL
            ORDER BY e2.date_ts DESC LIMIT 1
        """, (team_id, team_id, tid)).fetchone()
        return row[0] if row else None

    matches = []
    for r in same_week:
        eid, ts, hid, hn, aid, an, venue = r
        pred = _predict_core(cur, hid, aid, tid, ts, year)
        match_obj = {
            "id":      eid,
            "date_ts": ts,
            "home":    {"id": hid, "name": hn, "recent_formation": recent_formation(hid)},
            "away":    {"id": aid, "name": an, "recent_formation": recent_formation(aid)},
            "venue":   venue,
        }
        if pred:
            ts_list = pred.get("top_scores") or []
            match_obj["pred"] = {
                "home_pct":   pred["pred_home"],
                "draw_pct":   pred["pred_draw"],
                "away_pct":   pred["pred_away"],
                "top_score":  ts_list[0] if ts_list else None,
                "top_scores": ts_list[:3],
                "lam_home":   round(pred["lam_home"], 2),
                "lam_away":   round(pred["lam_away"], 2),
            }
        else:
            match_obj["pred"] = None
            match_obj["note"] = "표본 부족 (cold start)"
        matches.append(match_obj)

    accuracy = None
    cached_bt = _BACKTEST_CACHE.get((league, year))
    if cached_bt and (_time.time() - cached_bt["ts"] < _BACKTEST_TTL_SEC):
        d = cached_bt["data"]
        if d.get("ready"):
            accuracy = {
                "hit_1x2_pct": d["hit_1x2_pct"],
                "n_total":     d["n_total"],
                "brier_score": d["brier_score"],
            }

    conn.close()
    return jsonify({
        "league":           league.upper(),
        "round_no":         next_round_no,
        "round_label":      f"{next_round_no}R",
        "iso_week":         earliest_week,
        "matches":          matches,
        "accuracy_to_date": accuracy,
    })


@app.route("/api/season-simulation")
@cached_response(ttl=3600)
def season_simulation():
    """시즌 시뮬레이션 — 남은 매치 Monte Carlo로 최종 순위 분포 추정.

    1. 완료된 매치: 실제 결과로 현재 standings 산출.
    2. 남은 매치(finished=False): _predict_core 확률로 1X2 추첨 (1000회).
    3. 각 시뮬레이션별 최종 순위 누적 → 팀별 우승/AFC/강등 확률 산출.
    """
    import random as _rand
    league = request.args.get("league", "k1").lower()
    n_sim = int(request.args.get("n", "1000"))
    n_sim = max(100, min(n_sim, 3000))
    st = _season_sim_inputs(league)
    if not st.get("ready"):
        return jsonify(st)
    SLUG_TO_SS = {t["id"]: t["sofascore_id"] for t in TEAMS}
    SS_TO_TEAM = {t["sofascore_id"]: t for t in TEAMS if t.get("sofascore_id")}
    standings, team_list = st["standings"], st["team_list"]
    pending_probs = st["pending_probs"]
    finished_games, pending_games = st["finished_games"], st["pending_games"]
    position_counts = {t: [0] * len(team_list) for t in team_list}  # 1위~N위 횟수

    for _ in range(n_sim):
        ranked = _simulate_final_ranking(standings, team_list, pending_probs, _rand, st.get("split_set"))
        for pos, t in enumerate(ranked):
            position_counts[t][pos] += 1

    # 결과 산출
    n_teams = len(team_list)
    afc_top = 4 if league == "k1" else 2  # K1 상위 4 AFC, K2 상위 2 승격
    rel_bot = 2 if league == "k1" else 2  # 강등권

    results = []
    for t in team_list:
        info = SS_TO_TEAM.get(SLUG_TO_SS.get(t), {})
        counts = position_counts[t]
        total = sum(counts)
        win_pct = counts[0] / total * 100 if total else 0
        afc_pct = sum(counts[:afc_top]) / total * 100 if total else 0
        rel_pct = sum(counts[n_teams - rel_bot:]) / total * 100 if total else 0
        avg_pos = sum((i + 1) * c for i, c in enumerate(counts)) / total if total else None
        results.append({
            "slug": t, "name": info.get("short") or t,
            "current_pts": standings[t]["pts"],
            "current_played": standings[t]["played"],
            "win_pct": round(win_pct, 1),
            "afc_pct": round(afc_pct, 1),
            "rel_pct": round(rel_pct, 1),
            "avg_pos": round(avg_pos, 1) if avg_pos else None,
            "median_pos": _median_position(counts),
            "position_dist": counts,  # 1위~N위 횟수
        })

    results.sort(key=lambda r: r["avg_pos"] if r["avg_pos"] else 999)

    return jsonify({
        "ready": True,
        "league": league.upper(),
        "n_simulations": n_sim,
        "n_teams": n_teams,
        "finished_games": len(finished_games),
        "pending_games": len(pending_games),
        "pending_predicted": len(pending_probs),
        "teams": results,
    })


# K리그1 파이널 라운드: 33라운드 뒤 상위 6(파이널 A)·하위 6(파이널 B)으로 나뉘고, 이후 승점과 무관하게
# A팀이 항상 1~6위, B팀이 7~12위. 메인 순위표는 공식 API라 이미 반영 — 자체 계산(시뮬·승강 PO·시즌 리뷰)용.
_K1_SPLIT_GAMES = 33
_K1_SPLIT_TOP = 6


def _k1_split_set(games, teams):
    """games = [(home, away, hs, as_), ...] 날짜순. 모든 팀이 33경기를 넘겼으면 '각 팀 첫 33경기' 기준 상위 6팀 set,
    아직이면 None. round 정보가 없는 과거 시즌에도 동작(팀별 경기 순서로 판정)."""
    cnt = {t: 0 for t in teams}
    for h, a, *_ in games:
        if h in cnt: cnt[h] += 1
        if a in cnt: cnt[a] += 1
    if not cnt or min(cnt.values()) < _K1_SPLIT_GAMES or max(cnt.values()) <= _K1_SPLIT_GAMES:
        return None
    seen = {t: 0 for t in teams}
    tb = {t: [0, 0, 0] for t in teams}
    for h, a, hs, as_ in games:
        for t, gf, ga in ((h, hs, as_), (a, as_, hs)):
            if t not in seen or seen[t] >= _K1_SPLIT_GAMES:
                continue
            seen[t] += 1
            tb[t][0] += 3 if gf > ga else 1 if gf == ga else 0
            tb[t][1] += gf; tb[t][2] += ga
    order = sorted(teams, key=lambda t: (-tb[t][0], -tb[t][1], -(tb[t][1] - tb[t][2])))
    return set(order[:_K1_SPLIT_TOP])


def _apply_split(order, split_set):
    """승점순 order 를 파이널 A(split_set) 우선으로 재배열. split_set 이 None 이면 그대로."""
    if not split_set:
        return order
    return [t for t in order if t in split_set] + [t for t in order if t not in split_set]


def _simulate_final_ranking(standings, team_list, pending_probs, rng, split_set=None):
    """남은 매치 1회 추첨 → 최종 순위(slug 리스트). K리그 규정대로 승점 → 다득점 → 득실(λ 누적 근사) 순.
    split_set(K1 파이널 A 팀)이 있으면 A팀을 항상 위에 둔다."""
    sim_pts = {t: standings[t]["pts"] for t in team_list}
    sim_gf  = {t: standings[t]["gf"]  for t in team_list}
    sim_ga  = {t: standings[t]["ga"]  for t in team_list}
    for pp in pending_probs:
        r = rng.random()
        if r < pp["p_home"]:
            sim_pts[pp["home"]] += 3
        elif r < pp["p_home"] + pp["p_draw"]:
            sim_pts[pp["home"]] += 1; sim_pts[pp["away"]] += 1
        else:
            sim_pts[pp["away"]] += 3
        # 골차는 lam 기반 단순 누적 (정확 골 시뮬은 비용 큼 — tiebreaker용 근사)
        sim_gf[pp["home"]] += pp["lam_home"]; sim_ga[pp["home"]] += pp["lam_away"]
        sim_gf[pp["away"]] += pp["lam_away"]; sim_ga[pp["away"]] += pp["lam_home"]
    return _apply_split(sorted(team_list, key=lambda t: (-sim_pts[t], -sim_gf[t], -(sim_gf[t] - sim_ga[t]))), split_set)


def _season_sim_inputs(league):
    """시즌 시뮬 공통 입력: 현재 standings(완료 매치) + 남은 매치 1X2 확률. 실패 시 {"ready": False, "reason"}."""
    tid = 410 if league == "k1" else 777
    try:
        raw = _fetch_k1_all_games() if league == "k1" else _fetch_k2_all_games()
    except Exception:
        return {"ready": False, "reason": "no_schedule"}
    parser = _parse_k1_game if league == "k1" else _parse_k2_game
    games_all = [parser(g) for g in raw]
    if not games_all:
        return {"ready": False, "reason": "no_games"}

    SLUG_TO_SS = {t["id"]: t["sofascore_id"] for t in TEAMS}

    # 현재 standings — 완료 매치 기준
    standings = {}  # slug → {W,D,L, gf, ga, pts}
    teams_in_season = set()
    finished_games = []
    pending_games = []
    for g in games_all:
        h, a = g["home_id"], g["away_id"]
        if not h or not a or h == "null" or a == "null": continue
        teams_in_season.add(h); teams_in_season.add(a)
        for t in (h, a):
            standings.setdefault(t, {"W":0,"D":0,"L":0,"gf":0,"ga":0,"pts":0,"played":0})
        if g["finished"] and g["home_score"] is not None and g["away_score"] is not None:
            hs, ass = g["home_score"], g["away_score"]
            standings[h]["gf"] += hs; standings[h]["ga"] += ass
            standings[a]["gf"] += ass; standings[a]["ga"] += hs
            standings[h]["played"] += 1; standings[a]["played"] += 1
            if hs > ass:
                standings[h]["W"] += 1; standings[h]["pts"] += 3
                standings[a]["L"] += 1
            elif hs < ass:
                standings[a]["W"] += 1; standings[a]["pts"] += 3
                standings[h]["L"] += 1
            else:
                standings[h]["D"] += 1; standings[h]["pts"] += 1
                standings[a]["D"] += 1; standings[a]["pts"] += 1
            finished_games.append(g)
        else:
            pending_games.append(g)

    # 시뮬레이션을 위해 pending 매치 예측 확률 (한 번만 산출, 모든 sim 공유)
    conn = sqlite3.connect(DB_PATH)
    cur  = conn.cursor()
    # cutoff = 가장 이른 pending 매치 직전. 단순화: 현재 시점.
    as_of_ts = int(datetime.now().timestamp())
    year_str = str(datetime.now().year)

    pending_probs = []
    for g in pending_games:
        h_ss = SLUG_TO_SS.get(g["home_id"])
        a_ss = SLUG_TO_SS.get(g["away_id"])
        if not h_ss or not a_ss: continue
        pred = _predict_core(cur, h_ss, a_ss, tid, as_of_ts, year_str)
        if not pred: continue
        pending_probs.append({
            "home": g["home_id"], "away": g["away_id"],
            "p_home": pred["pred_home"] / 100.0,
            "p_draw": pred["pred_draw"] / 100.0,
            "p_away": pred["pred_away"] / 100.0,
            "lam_home": pred["lam_home"],
            "lam_away": pred["lam_away"],
        })
    conn.close()

    split_set = None
    if league == "k1":   # 파이널 A/B 분리 (33라운드 이후) — 일정은 날짜순
        split_set = _k1_split_set([(g["home_id"], g["away_id"], g["home_score"], g["away_score"]) for g in finished_games],
                                  sorted(teams_in_season))
    return {
        "ready": True, "standings": standings, "team_list": sorted(teams_in_season),
        "pending_probs": pending_probs, "finished_games": finished_games, "pending_games": pending_games,
        "split_set": split_set,
    }


# ── 승강 PO 시나리오 (2026 특례: 김천 자동 강등 → K1 12위 vs K2 승격 PO 결승 패자, 홈앤드어웨이) ──
# K2 레이팅 → K1 환산 계수: 리그를 옮긴 팀 12개(2021→2026)의 이동 전·후 시즌 득점/실점 레이팅 비의 기하평균.
#   공격 ×0.68, 실점 ×1.39 (log 95% ±0.09/±0.10). 울산·포항은 DB 2020~23 대회 라벨 오류로 제외.
#   검증: 과거 승강 PO 6경기 — 계수 미적용 Brier 0.259 → 적용 0.204 (log loss 1.253 → 1.008). 표본 작음 → 화면은 범위 병기.
#   상위 K2 팀의 회귀(평균으로 돌아감)가 계수에 섞여 있으나, 승강 PO 상대도 같은 '상위 K2 팀'이라 예측 용도로는 맞는 방향.
_PO_K2_TO_K1 = {"att": 0.68, "def": 1.39, "att_log_se": 0.046, "def_log_se": 0.051, "n_teams": 12}
_PO_NO_PO_TEAM = "gimcheon"        # 이 팀이 K1 12위면 승강 PO 없음 (김천만 강등)
_PO_RULES_SEASON = "2026"          # 아래 규정을 확인한 시즌 — 다른 시즌엔 규정 재확인 전까지 카드 비활성(잘못된 대진 방지)
_PO_RULES = [
    "김천 상무는 순위와 무관하게 자동 강등 — K1 12위가 김천이면 승강 PO 없음",
    "K2 1·2위 자동 승격, 3~6위 승격 PO: 준PO 3위-6위·4위-5위, 결승 — 모두 상위 순위 팀 홈 단판",
    "가정: 준PO·결승 90분 무승부는 상위 순위 팀 진출 (연맹 세부 규정 미확인)",
    "승강 PO: K1 12위 vs 승격 PO 결승 패자, 1차전 K2 팀 홈 · 2차전 K1 팀 홈, 합산 승자",
    "가정: 합산 동률은 연장·승부차기 50:50",
]


def _po_team_profiles(cur, tid, year):
    """리그 시즌 팀 프로필 {ss_id: {...}} + 리그 팀당 경기 평균 득점. 득점/실점 레이팅은 리그 평균=1.0."""
    rows = cur.execute("""
        SELECT id, date_ts, home_team_id, away_team_id, home_score, away_score FROM events
        WHERE tournament_id=? AND home_score IS NOT NULL AND away_score IS NOT NULL
          AND strftime('%Y', datetime(date_ts,'unixepoch','localtime'))=?
        ORDER BY date_ts""", (tid, year)).fetchall()
    P = {}
    def bag(t):
        return P.setdefault(t, {"n": 0, "gf": 0, "ga": 0, "pts": 0, "home": [0, 0], "away": [0, 0],
                                "form": [], "cs": 0, "xg_f": 0.0, "xg_a": 0.0, "xg_n": 0})
    for eid, ts, h, a, hs, as_ in rows:
        for t, gf, ga, is_home in ((h, hs, as_, True), (a, as_, hs, False)):
            b = bag(t)
            pts = 3 if gf > ga else 1 if gf == ga else 0
            b["n"] += 1; b["gf"] += gf; b["ga"] += ga; b["pts"] += pts
            b["cs"] += ga == 0
            side = b["home"] if is_home else b["away"]
            side[0] += pts; side[1] += 1
            b["form"].append("W" if pts == 3 else "D" if pts == 1 else "L")
    # xG (SofaScore mps 합 — 수집된 경기만)
    for eid, team, xg_f, xg_a in cur.execute("""
        SELECT e.id, t.team_id,
               SUM(CASE WHEN s.team_id = t.team_id THEN s.expected_goals END),
               SUM(CASE WHEN s.team_id != t.team_id THEN s.expected_goals END)
        FROM events e
        JOIN (SELECT DISTINCT event_id, team_id FROM match_player_stats WHERE team_id IS NOT NULL) t ON t.event_id = e.id
        JOIN match_player_stats s ON s.event_id = e.id AND s.expected_goals IS NOT NULL
        WHERE e.tournament_id=? AND e.home_score IS NOT NULL
          AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))=?
        GROUP BY e.id, t.team_id""", (tid, year)):
        if team in P and xg_f is not None and xg_a is not None:
            P[team]["xg_f"] += xg_f; P[team]["xg_a"] += xg_a; P[team]["xg_n"] += 1
    tot_g = sum(b["gf"] for b in P.values()); tot_n = sum(b["n"] for b in P.values())
    avg = tot_g / tot_n if tot_n else 1.3
    out = {}
    for t, b in P.items():
        if not b["n"]:
            continue
        out[t] = {
            "games": b["n"], "pts": b["pts"], "ppg": round(b["pts"] / b["n"], 2),
            "gf_pg": round(b["gf"] / b["n"], 2), "ga_pg": round(b["ga"] / b["n"], 2),
            "att": b["gf"] / b["n"] / avg, "def": b["ga"] / b["n"] / avg,
            "home_ppg": round(b["home"][0] / b["home"][1], 2) if b["home"][1] else None,
            "away_ppg": round(b["away"][0] / b["away"][1], 2) if b["away"][1] else None,
            "clean_sheet_pct": round(b["cs"] / b["n"] * 100),
            "form5": b["form"][-5:],
            "xg_f_pg": round(b["xg_f"] / b["xg_n"], 2) if b["xg_n"] else None,
            "xg_a_pg": round(b["xg_a"] / b["xg_n"], 2) if b["xg_n"] else None,
            "xg_games": b["xg_n"],
        }
    # 리그 내 순위(1=가장 좋음) — 리그가 달라 원값 비교가 어려우므로 '자기 리그에서 몇 위'를 함께 제공
    for key, better_low in (("gf_pg", False), ("ga_pg", True), ("xg_f_pg", False), ("xg_a_pg", True),
                            ("home_ppg", False), ("away_ppg", False)):
        vals = sorted((v[key] for v in out.values() if v[key] is not None), reverse=not better_low)
        for v in out.values():
            v[key + "_rank"] = (vals.index(v[key]) + 1) if v[key] is not None else None
    return out, avg, len(out)


def _po_goal_dist(lam, kmax=10):
    p = [math.exp(-lam)]
    for k in range(1, kmax + 1):
        p.append(p[-1] * lam / k)
    return p


def _po_leg(l_t, l_x):
    """한 경기 T(K1 팀) 관점: (승, 무, 패) 확률 + T골-X골 분포 {diff: p}."""
    pt, px = _po_goal_dist(l_t), _po_goal_dist(l_x)
    diff = {}
    for i, a in enumerate(pt):
        for j, b in enumerate(px):
            diff[i - j] = diff.get(i - j, 0.0) + a * b
    w = sum(p for d, p in diff.items() if d > 0); d0 = diff.get(0, 0.0)
    return (w, d0, 1 - w - d0), diff


def _po_two_leg(t, x, avg, hc, fa, fd):
    """T(K1 12위) vs X(K2) 홈앤드어웨이 — 1차전 X 홈, 2차전 T 홈. 반환 T 관점."""
    ax, dx = x["att"] * fa, x["def"] * fd
    l1_t = t["att"] * dx * avg * hc["away_adj"]; l1_x = ax * t["def"] * avg * hc["home_adv"]
    l2_t = t["att"] * dx * avg * hc["home_adv"]; l2_x = ax * t["def"] * avg * hc["away_adj"]
    leg1, d1 = _po_leg(l1_t, l1_x)
    leg2, d2 = _po_leg(l2_t, l2_x)
    agg_w = agg_t = 0.0
    for a, pa in d1.items():
        for b, pb in d2.items():
            s = a + b
            if s > 0: agg_w += pa * pb
            elif s == 0: agg_t += pa * pb
    return {"survive": agg_w + 0.5 * agg_t, "agg_win": agg_w, "agg_tie": agg_t, "agg_loss": 1 - agg_w - agg_t,
            "leg1": leg1, "leg2": leg2, "lam": [round(l1_t, 2), round(l1_x, 2), round(l2_t, 2), round(l2_x, 2)]}


@app.route("/api/promotion-playoff")
@cached_response(ttl=3600)
def promotion_playoff():
    """승강 PO 시나리오: K1·K2 남은 경기 동시 시뮬 → K1 12위 · K2 승격 PO 결승 패자 대진 확률 → 홈앤드어웨이 승산.
    리그 간 전력 차이는 _PO_K2_TO_K1 계수로 보정(불확실성 → 잔류 확률 범위)."""
    import random as _rand
    if _current_season() != _PO_RULES_SEASON:
        return jsonify({"ready": False, "reason": "rules_unverified", "season": _current_season()})
    try:
        n_sim = max(500, min(int(request.args.get("n", "4000") or 4000), 10000))
    except ValueError:
        n_sim = 4000
    k1, k2 = _season_sim_inputs("k1"), _season_sim_inputs("k2")
    if not (k1.get("ready") and k2.get("ready")):
        return jsonify({"ready": False, "reason": "no_schedule"})
    if len(k1["team_list"]) < 12 or len(k2["team_list"]) < 6:
        return jsonify({"ready": False, "reason": "teams"})
    SLUG_TO_SS = {t["id"]: t["sofascore_id"] for t in TEAMS}
    SLUG_INFO = {t["id"]: t for t in TEAMS}
    year = str(datetime.now().year)
    now_ts = int(time.time()) // 3600 * 3600

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    try:
        adv_cache = {}
        def p_higher_adv(hi, lo):   # 상위 시드 홈 단판, 무승부 = 상위 진출(가정)
            k = (hi, lo)
            if k not in adv_cache:
                pr = _predict_core(cur, SLUG_TO_SS.get(hi), SLUG_TO_SS.get(lo), 777, now_ts, year)
                adv_cache[k] = ((pr["pred_home"] + pr["pred_draw"]) / 100.0) if pr else 0.5
            return adv_cache[k]

        rng = _rand.Random(20261210)   # 재현 가능(캐시 간 수치 흔들림 방지)
        pair_cnt, t12_cnt, x_cnt, promo_cnt = {}, {}, {}, {}
        no_po = 0
        for _ in range(n_sim):
            r1 = _simulate_final_ranking(k1["standings"], k1["team_list"], k1["pending_probs"], rng, k1.get("split_set"))
            t12 = r1[11]
            t12_cnt[t12] = t12_cnt.get(t12, 0) + 1
            if t12 == _PO_NO_PO_TEAM:
                no_po += 1
                continue
            r2 = _simulate_final_ranking(k2["standings"], k2["team_list"], k2["pending_probs"], rng)
            s3, s4, s5, s6 = r2[2:6]
            f1 = s3 if rng.random() < p_higher_adv(s3, s6) else s6
            f2 = s4 if rng.random() < p_higher_adv(s4, s5) else s5
            hi, lo = (f1, f2) if r2.index(f1) < r2.index(f2) else (f2, f1)
            win, lose = (hi, lo) if rng.random() < p_higher_adv(hi, lo) else (lo, hi)
            promo_cnt[win] = promo_cnt.get(win, 0) + 1
            x_cnt[lose] = x_cnt.get(lose, 0) + 1
            pair_cnt[(t12, lose)] = pair_cnt.get((t12, lose), 0) + 1

        prof1, avg1, n1 = _po_team_profiles(cur, 410, year)
        prof2, avg2, n2 = _po_team_profiles(cur, 777, year)
        hc = _rolling_home_coefs(cur, 410, now_ts) or {"home_adv": 1.0, "away_adj": 1.0}
        f = _PO_K2_TO_K1
        lo_fa, lo_fd = f["att"] * math.exp(1.96 * f["att_log_se"]), f["def"] * math.exp(-1.96 * f["def_log_se"])  # K2 강하게
        hi_fa, hi_fd = f["att"] * math.exp(-1.96 * f["att_log_se"]), f["def"] * math.exp(1.96 * f["def_log_se"])  # K2 약하게

        def name(slug):
            i = SLUG_INFO.get(slug, {})
            return i.get("short") or i.get("name") or slug

        def h2h(sa, sb):
            ia, ib = SLUG_TO_SS.get(sa), SLUG_TO_SS.get(sb)
            lbl = {410: "K1", 777: "K2", 9410: "PO"}
            out = []
            for ts, tidv, h, hs, as_ in cur.execute("""
                SELECT date_ts, tournament_id, home_team_id, home_score, away_score FROM events
                WHERE ((home_team_id=? AND away_team_id=?) OR (home_team_id=? AND away_team_id=?))
                  AND home_score IS NOT NULL ORDER BY date_ts DESC LIMIT 8""", (ia, ib, ib, ia)):
                ga, gb = (hs, as_) if h == ia else (as_, hs)
                out.append({"date": datetime.fromtimestamp(ts).strftime("%Y-%m-%d"), "comp": lbl.get(tidv, "컵·기타"),
                            "a_home": h == ia, "a": ga, "b": gb})
            return out

        po_teams = sorted(t12_cnt, key=lambda s: -t12_cnt[s])
        valid = n_sim - no_po
        matchups, overall, overall_lo, overall_hi = [], 0.0, 0.0, 0.0
        for (t, x), cnt in sorted(pair_cnt.items(), key=lambda kv: -kv[1]):
            pt, px = prof1.get(SLUG_TO_SS.get(t)), prof2.get(SLUG_TO_SS.get(x))
            if not pt or not px:
                continue
            res = _po_two_leg(pt, px, avg1, hc, f["att"], f["def"])
            r_lo = _po_two_leg(pt, px, avg1, hc, lo_fa, lo_fd)["survive"]
            r_hi = _po_two_leg(pt, px, avg1, hc, hi_fa, hi_fd)["survive"]
            w = cnt / n_sim
            overall += w * res["survive"]; overall_lo += w * r_lo; overall_hi += w * r_hi
            matchups.append({
                "k1_team": t, "k1_name": name(t), "k2_team": x, "k2_name": name(x),
                "prob": round(cnt / n_sim * 100, 1),
                "k1_survive_pct": round(res["survive"] * 100, 1),
                "k1_survive_range": [round(r_lo * 100, 1), round(r_hi * 100, 1)],
                "agg": {k: round(res[k] * 100, 1) for k in ("agg_win", "agg_tie", "agg_loss")},
                "leg1": [round(v * 100, 1) for v in res["leg1"]],   # 1차전(K2 홈) K1 팀 승·무·패
                "leg2": [round(v * 100, 1) for v in res["leg2"]],   # 2차전(K1 홈)
                "lambda": res["lam"],
                "k2_converted": {"att": round(px["att"] * f["att"], 2), "def": round(px["def"] * f["def"], 2)},
                "h2h": h2h(t, x),
            })

        def _ranks(stand):   # 현재 순위: 승점 → 다득점 → 득실 (K리그 규정)
            order = sorted(stand, key=lambda z: (-stand[z]["pts"], -stand[z]["gf"], -(stand[z]["gf"] - stand[z]["ga"])))
            return {s: i + 1 for i, s in enumerate(order)}
        rank_of = {"K1": _ranks(k1["standings"]), "K2": _ranks(k2["standings"])}

        def card(slug, prof, lg_n, league):
            p = prof.get(SLUG_TO_SS.get(slug))
            if not p:
                return None
            st = (k1 if league == "K1" else k2)["standings"].get(slug, {})
            return {"slug": slug, "name": name(slug), "league": league, "league_teams": lg_n,
                    "primary": SLUG_INFO.get(slug, {}).get("primary"), "emblem": SLUG_INFO.get(slug, {}).get("emblem"),
                    "rank": rank_of[league].get(slug),
                    "att": round(p["att"], 2), "def": round(p["def"], 2),
                    **{k: v for k, v in p.items() if k not in ("att", "def")},
                    "w": st.get("W"), "d": st.get("D"), "l": st.get("L")}

        k2_cands = sorted(x_cnt, key=lambda s: -x_cnt[s])
        teams = {}
        for s in po_teams:
            c = card(s, prof1, n1, "K1")
            if c: teams[s] = c
        for s in k2_cands:
            c = card(s, prof2, n2, "K2")
            if c:
                c["opp_pct"] = round(x_cnt[s] / n_sim * 100, 1)
                c["promote_pct"] = round(promo_cnt.get(s, 0) / n_sim * 100, 1)
                teams[s] = c

        # 과거 승강 PO (tournament 9410 중 같은 대진 2경기 = 홈앤드어웨이 승강 PO)
        hist_rows = cur.execute("""SELECT date_ts, home_team_id, away_team_id, home_score, away_score
                                   FROM events WHERE tournament_id=9410 AND home_score IS NOT NULL ORDER BY date_ts""").fetchall()
        SS_SLUG = {v: k for k, v in SLUG_TO_SS.items() if v}
        ties = {}
        for ts, h, a, hs, as_ in hist_rows:
            y = datetime.fromtimestamp(ts).year
            ties.setdefault((y, frozenset((h, a))), []).append((ts, h, a, hs, as_))
        history = []
        for (y, pair), games in sorted(ties.items(), key=lambda kv: kv[1][0][0]):
            if len(games) != 2:
                continue   # 단판 = K2 내부 PO
            k1_side = None
            for tm in pair:
                n410 = cur.execute("""SELECT COUNT(*) FROM events WHERE tournament_id=410 AND (home_team_id=? OR away_team_id=?)
                                      AND strftime('%Y', datetime(date_ts,'unixepoch','localtime'))=?""", (tm, tm, str(y))).fetchone()[0]
                if n410 >= 20:
                    k1_side = tm
            if k1_side is None:
                continue
            k2_side = next(tm for tm in pair if tm != k1_side)
            g1 = g2 = 0
            legs = []
            for ts, h, a, hs, as_ in games:
                a1, a2 = (hs, as_) if h == k1_side else (as_, hs)
                g1 += a1; g2 += a2
                legs.append(f"{a1}-{a2}")
            history.append({"year": y, "k1": name(SS_SLUG.get(k1_side, k1_side)), "k2": name(SS_SLUG.get(k2_side, k2_side)),
                            "legs": legs, "agg": f"{g1}-{g2}", "k1_survived": g1 > g2 if g1 != g2 else None})
    finally:
        conn.close()

    return jsonify({
        "ready": True, "n_sim": n_sim, "year": year,
        "no_po_pct": round(no_po / n_sim * 100, 1),
        "k1_12th": [{"slug": s, "name": name(s), "pct": round(t12_cnt[s] / n_sim * 100, 1)} for s in po_teams],
        "k1_survive_pct": round(overall / (valid / n_sim) * 100, 1) if valid else None,
        "k1_survive_range": [round(overall_lo / (valid / n_sim) * 100, 1), round(overall_hi / (valid / n_sim) * 100, 1)] if valid else None,
        "matchups": matchups,
        "teams": teams,
        "history": history,
        "factors": {"att": f["att"], "def": f["def"], "n_teams": f["n_teams"],
                    "home_adv": round(hc["home_adv"], 3), "away_adj": round(hc["away_adj"], 3),
                    "k1_avg_goals": round(avg1, 2)},
        "rules": _PO_RULES,
        "pending": {"k1": len(k1["pending_probs"]), "k2": len(k2["pending_probs"])},
    })


# ── 시즌 리뷰 (2026-11-10) ───────────────────────────────────────────────────
# 팀 한 시즌 결산: 순위 흐름 · 홈/원정·전/후반기 · 월별 · 연속 기록 · 상대별 · 핵심 선수 · 예측 적중.
# 새 계산은 최소화 — 순위는 경기 결과만으로, 선수는 TOP 퍼포머 종합 점수, 예측은 _predict_core(백테스트와 같은 시점 규칙).
@app.route("/api/season-review")
@cached_response(ttl=1800)
def season_review():
    slug = (request.args.get("team") or "").strip().lower()
    info = next((t for t in TEAMS if t["id"] == slug), None)
    if not info or not info.get("sofascore_id"):
        return jsonify({"error": "unknown team"}), 404
    year = request.args.get("year") or _current_season()
    if not (year.isdigit() and len(year) == 4):
        return jsonify({"error": "invalid year"}), 400
    ss = info["sofascore_id"]
    SS_INFO = {t["sofascore_id"]: t for t in TEAMS if t.get("sofascore_id")}
    def tname(tid):
        t = SS_INFO.get(tid, {})
        return t.get("short") or t.get("name") or str(tid)

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    try:
        ys, ye = _year_range(year)
        # 팀이 그 시즌 뛴 리그(410/777) — 경기 수가 많은 쪽
        lg = cur.execute("""SELECT tournament_id, COUNT(*) FROM events WHERE tournament_id IN (410, 777)
                            AND (home_team_id=? OR away_team_id=?) AND date_ts >= ? AND date_ts < ?
                            GROUP BY 1 ORDER BY 2 DESC LIMIT 1""", (ss, ss, ys, ye)).fetchone()
        if not lg:
            return jsonify({"error": "no games", "year": year}), 404
        tid = lg[0]
        games = cur.execute("""SELECT id, date_ts, round, home_team_id, away_team_id, home_score, away_score FROM events
                               WHERE tournament_id=? AND date_ts >= ? AND date_ts < ? AND home_score IS NOT NULL AND away_score IS NOT NULL
                               ORDER BY date_ts""", (tid, ys, ye)).fetchall()
        pending = cur.execute("""SELECT COUNT(*) FROM events WHERE tournament_id=? AND date_ts >= ? AND date_ts < ?
                                 AND home_score IS NULL AND (home_team_id=? OR away_team_id=?)""", (tid, ys, ye, ss, ss)).fetchone()[0]
        # 데이터 완결성: 공식 일정(kleague_schedule)의 종료 경기 수와 비교 — 과거 K1 시즌은 events 누락이 있다(2026-11-10 점검)
        try:
            official_n = cur.execute("SELECT COUNT(*) FROM kleague_schedule WHERE year=? AND league_id=? AND end_yn='Y'",
                                     (int(year), 1 if tid == 410 else 2)).fetchone()[0]
        except sqlite3.Error:
            official_n = None
        # 공식 일정은 PO·승강 PO를 리그 경기로 센다 — DB에선 9410(PO)으로 분리돼 있으니 비교 때 더한다
        po_n = cur.execute("""SELECT COUNT(*) FROM events WHERE tournament_id=9410 AND date_ts >= ? AND date_ts < ?
                              AND home_score IS NOT NULL""", (ys, ye)).fetchone()[0]
        teams_in = sorted({g[3] for g in games} | {g[4] for g in games})
        split_set = _k1_split_set([(g[3], g[4], g[5], g[6]) for g in games], teams_in) if tid == 410 else None

        def table(upto_ts=None):
            tb = {t: [0, 0, 0, 0] for t in teams_in}   # pts, gf, ga, played
            for g in games:
                if upto_ts is not None and g[1] > upto_ts:
                    continue
                for t, gf, ga in ((g[3], g[5], g[6]), (g[4], g[6], g[5])):
                    tb[t][0] += 3 if gf > ga else 1 if gf == ga else 0
                    tb[t][1] += gf; tb[t][2] += ga; tb[t][3] += 1
            order = sorted(teams_in, key=lambda t: (-tb[t][0], -tb[t][1], -(tb[t][1] - tb[t][2])))
            if split_set and max(v[3] for v in tb.values()) > _K1_SPLIT_GAMES:   # 파이널 라운드 진입 후
                order = _apply_split(order, split_set)
            return tb, order

        tb, order = table()
        rank = order.index(ss) + 1 if ss in order else None
        # 순위 흐름: 팀의 매 경기 직후(그날까지의 전체 결과) — round 가 없는 과거 시즌도 경기 순서로 그린다
        traj = []
        for i, g in enumerate(x for x in games if ss in (x[3], x[4])):
            tbr, ordr = table(g[1])
            traj.append({"n": i + 1, "round": g[2], "date": datetime.fromtimestamp(g[1]).strftime("%m-%d"),
                         "rank": ordr.index(ss) + 1, "pts": tbr[ss][0], "played": tbr[ss][3]})

        # 팀 경기 목록 (팀 관점)
        mine = []
        for gid, ts, rd, h, a, hs, as_ in games:
            if ss not in (h, a):
                continue
            home = h == ss
            gf, ga = (hs, as_) if home else (as_, hs)
            mine.append({"id": gid, "ts": ts, "round": rd, "home": home, "opp": a if home else h, "gf": gf, "ga": ga,
                         "res": "W" if gf > ga else "D" if gf == ga else "L"})
        if not mine:
            return jsonify({"error": "no games", "year": year}), 404
        pts_of = {"W": 3, "D": 1, "L": 0}

        def split(rows):
            n = len(rows)
            if not n:
                return None
            w = sum(r["res"] == "W" for r in rows); d = sum(r["res"] == "D" for r in rows)
            return {"games": n, "w": w, "d": d, "l": n - w - d, "ppg": round(sum(pts_of[r["res"]] for r in rows) / n, 2),
                    "gf_pg": round(sum(r["gf"] for r in rows) / n, 2), "ga_pg": round(sum(r["ga"] for r in rows) / n, 2)}

        half = len(mine) // 2
        splits = {"home": split([r for r in mine if r["home"]]), "away": split([r for r in mine if not r["home"]]),
                  "first": split(mine[:half]), "second": split(mine[half:]), "all": split(mine)}

        # 월별 (xG는 SofaScore mps 수집 경기만)
        xg = {}
        ids = [r["id"] for r in mine]
        ph = ",".join("?" * len(ids))   # 자리표시자만 조립 — 값은 바인딩
        for eid, xf, xa in cur.execute(
                "SELECT event_id, SUM(CASE WHEN team_id=? THEN expected_goals END), "
                "SUM(CASE WHEN team_id IS NOT NULL AND team_id!=? THEN expected_goals END) "
                "FROM match_player_stats WHERE event_id IN (" + ph + ") GROUP BY event_id", (ss, ss, *ids)):
            if xf is not None and xa is not None:
                xg[eid] = (xf, xa)
        months = {}
        for r in mine:
            m = datetime.fromtimestamp(r["ts"]).strftime("%m")
            b = months.setdefault(m, {"games": 0, "pts": 0, "gf": 0, "ga": 0, "xf": 0.0, "xa": 0.0, "xn": 0})
            b["games"] += 1; b["pts"] += pts_of[r["res"]]; b["gf"] += r["gf"]; b["ga"] += r["ga"]
            if r["id"] in xg:
                b["xf"] += xg[r["id"]][0]; b["xa"] += xg[r["id"]][1]; b["xn"] += 1
        monthly = [{"month": int(m), "games": b["games"], "ppg": round(b["pts"] / b["games"], 2),
                    "gf": b["gf"], "ga": b["ga"],
                    "xg_f": round(b["xf"] / b["xn"], 2) if b["xn"] else None,
                    "xg_a": round(b["xa"] / b["xn"], 2) if b["xn"] else None} for m, b in sorted(months.items())]

        # 연속 기록·최다 점수차
        def longest(pred):
            best = run = 0
            for r in mine:
                run = run + 1 if pred(r) else 0
                best = max(best, run)
            return best
        streaks = {"win": longest(lambda r: r["res"] == "W"), "unbeaten": longest(lambda r: r["res"] != "L"),
                   "winless": longest(lambda r: r["res"] != "W"), "loss": longest(lambda r: r["res"] == "L")}
        def gfmt(r):
            return {"date": datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%d"), "opp": tname(r["opp"]),
                    "home": r["home"], "score": f"{r['gf']}-{r['ga']}"}
        big_win = max((r for r in mine if r["res"] == "W"), key=lambda r: (r["gf"] - r["ga"], r["gf"]), default=None)
        big_loss = max((r for r in mine if r["res"] == "L"), key=lambda r: (r["ga"] - r["gf"], r["ga"]), default=None)

        # 상대별 (2경기 이상)
        vs = {}
        for r in mine:
            v = vs.setdefault(r["opp"], [0, 0, 0, 0])
            v[0] += pts_of[r["res"]]; v[1] += 1; v[2] += r["gf"]; v[3] += r["ga"]
        vs_list = [{"opp": tname(o), "games": v[1], "ppg": round(v[0] / v[1], 2), "gf": v[2], "ga": v[3]}
                   for o, v in vs.items() if v[1] >= 2]
        vs_list.sort(key=lambda x: (-x["ppg"], -(x["gf"] - x["ga"])))

        # 예측 적중 (경기 직전 데이터만 — 백테스트와 같은 규칙)
        pred_rows = []
        for r in mine:
            h, a = (ss, r["opp"]) if r["home"] else (r["opp"], ss)
            pr = _predict_core(cur, h, a, tid, r["ts"], year)
            if not pr:
                continue
            P = {"home": pr["pred_home"], "draw": pr["pred_draw"], "away": pr["pred_away"]}
            act = "draw" if r["res"] == "D" else ("home" if (r["res"] == "W") == r["home"] else "away")
            pick = max(P, key=P.get)
            my_p = P["home"] if r["home"] else P["away"]
            pred_rows.append({**gfmt(r), "res": r["res"], "hit": pick == act, "p_actual": round(P[act], 1), "p_win": round(my_p, 1)})
        upsets = sorted(pred_rows, key=lambda x: x["p_actual"])[:3]
    finally:
        conn.close()

    # 핵심 선수 (TOP 퍼포머 종합 점수 · 공식 골·도움)
    ck = f"tp_rows:{year}"
    rows = _pcache_get(ck)
    if rows is None:
        rows, _n = _top_performer_rows(year, "all")
        _pcache_set(ck, rows)
    squad = [r for r in rows if r.get("team_id") == ss]
    key_players = sorted([r for r in squad if r.get("score") is not None and (r["mins"] or 0) >= 900],
                         key=lambda r: -r["score"])[:5]
    pl = lambda r: {"player_id": r["player_id"], "name": r["name"], "pos": r.get("detail_label") or r.get("pos"),
                    "mins": r["mins"], "score": r.get("score"), "goals": r.get("goals"), "assists": r.get("assists"),
                    "rating": r.get("rating")}
    top_scorer = max(squad, key=lambda r: (r.get("goals") or 0, -(r["mins"] or 0)), default=None)
    top_assist = max(squad, key=lambda r: (r.get("assists") or 0, -(r["mins"] or 0)), default=None)

    # 규칙 기반 요약 문장 (근거 수치 병기)
    summary = []
    if traj:
        best = min(traj, key=lambda t: (t["rank"], t["n"])); worst = max(traj, key=lambda t: (t["rank"], -t["n"]))
        summary.append(f"최고 {best['rank']}위({best['n']}경기째) · 최저 {worst['rank']}위({worst['n']}경기째) → "
                       f"{'현재' if pending else '최종'} {rank}위")
    if split_set:
        summary.append(f"파이널 {'A' if ss in split_set else 'B'} — 33라운드 뒤 {'상위' if ss in split_set else '하위'} 6팀 그룹")
    f, s = splits["first"], splits["second"]
    if f and s and abs(s["ppg"] - f["ppg"]) >= 0.3:
        summary.append(f"후반기 {'상승' if s['ppg'] > f['ppg'] else '하락'} — 경기당 승점 {f['ppg']} → {s['ppg']}")
    hm, aw = splits["home"], splits["away"]
    if hm and aw and abs(hm["ppg"] - aw["ppg"]) >= 0.4:
        summary.append(f"{'홈 강세' if hm['ppg'] > aw['ppg'] else '원정 강세'} — 홈 {hm['ppg']} vs 원정 {aw['ppg']} (경기당 승점)")
    if streaks["unbeaten"] >= 5:
        summary.append(f"최장 무패 {streaks['unbeaten']}경기")
    if streaks["winless"] >= 5:
        summary.append(f"최장 무승 {streaks['winless']}경기")
    if key_players:
        k = key_players[0]
        summary.append(f"핵심 선수 {k['name']} — 종합 점수 {k['score']} (리그 같은 포지션 백분위 기준)")
    if pred_rows:
        hr = sum(x["hit"] for x in pred_rows) / len(pred_rows) * 100
        summary.append(f"예측 모델 적중 {hr:.0f}% ({len(pred_rows)}경기) — 이 팀 경기는 {'읽기 쉬운' if hr >= 50 else '예측이 어려운'} 편")

    stat = tb.get(ss, [0, 0, 0, 0])
    return jsonify({
        "team": {"slug": slug, "name": info.get("short") or info.get("name"), "primary": info.get("primary"),
                 "emblem": info.get("emblem")},
        "year": year, "league": "K1" if tid == 410 else "K2", "in_progress": pending > 0, "remaining": pending,
        "final_group": ("A" if ss in split_set else "B") if split_set else None,
        "coverage": {"db_games": len(games), "po_games": po_n, "official_games": official_n,
                     "complete": official_n is None or len(games) + po_n >= official_n - 2},
        "final": {"rank": rank, "n_teams": len(teams_in), "pts": stat[0], "gf": stat[1], "ga": stat[2], "played": stat[3],
                  **{k: splits["all"][k] for k in ("w", "d", "l")}},
        "trajectory": traj, "splits": splits, "monthly": monthly, "streaks": streaks,
        "big_win": gfmt(big_win) if big_win else None, "big_loss": gfmt(big_loss) if big_loss else None,
        "best_opps": vs_list[:3], "worst_opps": list(reversed(vs_list[-3:])) if len(vs_list) > 3 else [],
        "key_players": [pl(r) for r in key_players],
        "top_scorer": pl(top_scorer) if top_scorer and (top_scorer.get("goals") or 0) > 0 else None,
        "top_assist": pl(top_assist) if top_assist and (top_assist.get("assists") or 0) > 0 else None,
        "prediction": {"games": len(pred_rows), "hit_pct": round(sum(x["hit"] for x in pred_rows) / len(pred_rows) * 100, 1) if pred_rows else None,
                       "upsets": upsets},
        "summary": summary,
    })


# ── 리그 총평 (2026-11-15) ───────────────────────────────────────────────────
# 시즌 리뷰(팀 단위)의 리그 버전: 순위 · 리그 지표 · 기록 · 개인 TOP. 시즌 진행 중이면 in_progress/remaining 표시,
# 마지막 경기가 끝나면 자동으로 '최종'. 순위는 K리그 규정(승점→다득점→득실) + K1 파이널 A/B 분리(시즌 리뷰와 동일 규칙).
@app.route("/api/league-season-summary")
@cached_response(ttl=1800)
def league_season_summary():
    league = (request.args.get("league") or "k1").strip().lower()
    if league not in ("k1", "k2"):
        return jsonify({"error": "invalid league"}), 400
    year = request.args.get("year") or _current_season()
    if not (year.isdigit() and len(year) == 4):
        return jsonify({"error": "invalid year"}), 400
    tid = 410 if league == "k1" else 777
    SS_INFO = {t["sofascore_id"]: t for t in TEAMS if t.get("sofascore_id")}

    def tname(t):
        i = SS_INFO.get(t, {})
        return i.get("short") or i.get("name") or str(t)

    ys, ye = _year_range(year)
    conn = sqlite3.connect(DB_PATH)
    try:
        games = conn.execute("""SELECT date_ts, home_team_id, away_team_id, home_score, away_score FROM events
                                WHERE tournament_id=? AND date_ts >= ? AND date_ts < ?
                                  AND home_score IS NOT NULL AND away_score IS NOT NULL ORDER BY date_ts""",
                             (tid, ys, ye)).fetchall()
        pending = conn.execute("""SELECT COUNT(*) FROM events WHERE tournament_id=? AND date_ts >= ? AND date_ts < ?
                                  AND home_score IS NULL""", (tid, ys, ye)).fetchone()[0]
        # 데이터 완결성 — 공식 일정의 종료 경기 수(PO 포함 집계)와 비교. 과거 K1 시즌은 events 누락이 있다(시즌 리뷰와 동일 규칙)
        try:
            official_n = conn.execute("SELECT COUNT(*) FROM kleague_schedule WHERE year=? AND league_id=? AND end_yn='Y'",
                                      (int(year), 1 if tid == 410 else 2)).fetchone()[0]
        except sqlite3.Error:
            official_n = None
        po_n = conn.execute("""SELECT COUNT(*) FROM events WHERE tournament_id=9410 AND date_ts >= ? AND date_ts < ?
                               AND home_score IS NOT NULL""", (ys, ye)).fetchone()[0]
    finally:
        conn.close()
    if not games:
        return jsonify({"error": "no games", "year": year}), 404
    coverage = {"db_games": len(games), "po_games": po_n, "official_games": official_n,
                "complete": official_n is None or len(games) + po_n >= official_n}

    teams_in = sorted({g[1] for g in games} | {g[2] for g in games})
    tb = {t: {"pts": 0, "gf": 0, "ga": 0, "w": 0, "d": 0, "l": 0} for t in teams_in}
    seq = {t: [] for t in teams_in}   # 팀별 결과 순서(W/D/L)
    n_home = n_draw = n_away = n_goals = n_zero = 0
    top_goals_game = None
    for ts, h, a, hs, as_ in games:
        n_goals += hs + as_
        if hs > as_: n_home += 1
        elif hs == as_: n_draw += 1
        else: n_away += 1
        if hs == 0 and as_ == 0: n_zero += 1
        if top_goals_game is None or hs + as_ > top_goals_game[3] + top_goals_game[4]:
            top_goals_game = (ts, h, a, hs, as_)
        for t, gf, ga in ((h, hs, as_), (a, as_, hs)):
            r = tb[t]
            r["gf"] += gf; r["ga"] += ga
            res = "W" if gf > ga else "D" if gf == ga else "L"
            r[res.lower()] += 1
            r["pts"] += 3 if res == "W" else 1 if res == "D" else 0
            seq[t].append(res)

    order = sorted(teams_in, key=lambda t: (-tb[t]["pts"], -tb[t]["gf"], -(tb[t]["gf"] - tb[t]["ga"])))
    split_set = _k1_split_set([(g[1], g[2], g[3], g[4]) for g in games], teams_in) if tid == 410 else None
    played_max = max(r["w"] + r["d"] + r["l"] for r in tb.values())
    if split_set and played_max > _K1_SPLIT_GAMES:
        order = _apply_split(order, split_set)

    def row(i, t):
        r = tb[t]
        sl = SS_INFO.get(t, {})
        return {"rank": i + 1, "team": tname(t), "slug": sl.get("id"), "primary": sl.get("primary"), "emblem": sl.get("emblem"),
                "played": r["w"] + r["d"] + r["l"], "pts": r["pts"], "w": r["w"], "d": r["d"], "l": r["l"],
                "gf": r["gf"], "ga": r["ga"], "gd": r["gf"] - r["ga"],
                "group": ("A" if t in split_set else "B") if split_set and played_max > _K1_SPLIT_GAMES else None}

    standings = [row(i, t) for i, t in enumerate(order)]

    def streak(pred):
        best = (0, None)
        for t, s in seq.items():
            run = 0
            for x in s:
                run = run + 1 if pred(x) else 0
                if run > best[0]:
                    best = (run, t)
        return {"n": best[0], "team": tname(best[1])} if best[1] is not None else None

    most_gf = max(teams_in, key=lambda t: (tb[t]["gf"], -tb[t]["ga"]))
    least_ga = min(teams_in, key=lambda t: (tb[t]["ga"], -tb[t]["gf"]))
    big = max(games, key=lambda g: (abs(g[3] - g[4]), g[3] + g[4]))
    gm = lambda g: {"date": datetime.fromtimestamp(g[0]).strftime("%Y-%m-%d"), "home": tname(g[1]), "away": tname(g[2]),
                    "score": f"{g[3]}-{g[4]}"}

    # 개인 TOP — 공식 골·도움 + 종합 점수 (시즌 리뷰와 같은 캐시 키)
    ck = f"tp_rows:{year}"
    rows = _pcache_get(ck)
    if rows is None:
        rows, _n = _top_performer_rows(year, "all")
        _pcache_set(ck, rows)
    lg_rows = [r for r in rows if r.get("league") == league.upper()]
    pl = lambda r, key: {"player_id": r["player_id"], "name": r["name"], "team": r.get("team"), "pos": r.get("detail_label") or r.get("pos"),
                         "mins": r["mins"], "value": r.get(key)}
    scorers = [pl(r, "goals") for r in sorted(lg_rows, key=lambda r: (-(r.get("goals") or 0), r["mins"] or 0)) if (r.get("goals") or 0) > 0][:5]
    assisters = [pl(r, "assists") for r in sorted(lg_rows, key=lambda r: (-(r.get("assists") or 0), r["mins"] or 0)) if (r.get("assists") or 0) > 0][:5]
    best = [pl(r, "score") for r in sorted([r for r in lg_rows if r.get("score") is not None and (r["mins"] or 0) >= 900],
                                           key=lambda r: -r["score"])[:5]]

    n = len(games)
    return jsonify({
        "year": year, "league": league.upper(), "in_progress": pending > 0, "remaining": pending,
        "games": n, "teams": len(teams_in), "final_stage": bool(split_set and played_max > _K1_SPLIT_GAMES),
        "coverage": coverage, "standings": standings,
        "league_stats": {"goals_pg": round(n_goals / n, 2), "home_pct": round(n_home / n * 100, 1),
                         "draw_pct": round(n_draw / n * 100, 1), "away_pct": round(n_away / n * 100, 1), "zero_zero": n_zero},
        "records": {"most_gf": {"team": tname(most_gf), "n": tb[most_gf]["gf"]},
                    "least_ga": {"team": tname(least_ga), "n": tb[least_ga]["ga"]},
                    "win_streak": streak(lambda x: x == "W"), "unbeaten": streak(lambda x: x != "L"),
                    "biggest_win": gm(big), "highest_scoring": gm(top_goals_game)},
        "top_scorers": scorers, "top_assists": assisters, "top_rated": best,
    })


def _median_position(counts):
    total = sum(counts)
    if not total: return None
    half = total / 2
    cum = 0
    for i, c in enumerate(counts):
        cum += c
        if cum >= half:
            return i + 1
    return None


@app.route("/api/prediction-backtest")
@cached_response(ttl=3600)  # 1시간 (시즌 누적, 자주 안 바뀜)
def prediction_backtest():
    """
    Rolling backtest: 각 종료 경기 직전까지의 데이터만으로 예측 → 실제 결과와 비교.
    1X2 적중률 / 정확 스코어 / TOP3 / Brier / λ MAE 산출.
    K2 한정으로 검증된 모델 (K1은 별도 캘리브레이션 필요).
    """
    league = request.args.get("league", "k2").lower()
    year   = request.args.get("year") or _current_season()
    tid    = 410 if league == "k1" else 777

    import time as _time
    cache_key = (league, year)
    cached = _BACKTEST_CACHE.get(cache_key)
    if cached and (_time.time() - cached["ts"] < _BACKTEST_TTL_SEC):
        return jsonify(cached["data"])

    db_path = DB_PATH
    conn = sqlite3.connect(db_path)
    cur  = conn.cursor()

    # round 컬럼이 있는지 확인 (events 테이블에 round 컬럼 없으면 날짜 기반으로 라운드 추정)
    cur.execute("PRAGMA table_info(events)")
    ev_cols = {r[1] for r in cur.fetchall()}
    has_round = "round" in ev_cols

    round_expr = "round" if has_round else "NULL"
    cur.execute(f"""
        SELECT id, date_ts, home_team_id, away_team_id, home_score, away_score, {round_expr}
        FROM events
        WHERE tournament_id=?
          AND home_score IS NOT NULL AND away_score IS NOT NULL
          AND strftime('%Y', datetime(date_ts,'unixepoch','localtime'))=?
        ORDER BY date_ts ASC
    """, (tid, year))
    games = cur.fetchall()

    # round 없으면 날짜 주차로 대체 (경기 몰린 주 = 같은 라운드)
    if not has_round:
        import datetime as _dt
        week_to_round = {}
        _counter = 0
        _games_aug = []
        for g in games:
            gid, ts, hid, aid, hs, as_, _r = g
            wk = _dt.datetime.fromtimestamp(ts).strftime("%Y-%W")
            if wk not in week_to_round:
                _counter += 1
                week_to_round[wk] = _counter
            _games_aug.append((gid, ts, hid, aid, hs, as_, week_to_round[wk]))
        games = _games_aug

    n_total = n_skipped = 0
    n_hit_1x2 = n_exact = n_top3 = 0
    sum_brier = sum_mae_h = sum_mae_a = 0.0
    n_pred_home_wins = n_pred_draws = n_pred_away_wins = 0
    n_actual_home_wins = n_actual_draws = n_actual_away_wins = 0
    confidence_buckets = {"high": [0, 0], "med": [0, 0], "low": [0, 0]}  # [hit, total]
    per_round_agg = {}  # {round: {"hit": n, "total": n}}
    match_records = []  # 잔차 분석용 — 매치별 (brier, pred, actual, conf) 누적

    # ── 기준선 (같은 경기 집합·같은 시점 정보만 사용 — 모델이 이걸 못 이기면 예측 확률은 참고용) ──
    #   home : 항상 홈 승
    #   ppg  : 경기 전 시즌 승점률(같은 대회) 높은 팀 승, 같으면 홈
    #   rate : 경기 전 리그 승/무/패 분포를 그대로 확률로 (이전 시즌 분포를 30경기 가중 사전값으로)
    _outs = ("home", "draw", "away")
    first_ts = games[0][1] if games else None
    prior = {"home": 1.0, "draw": 1.0, "away": 1.0}
    if first_ts is not None:
        cur.execute("""
            SELECT SUM(home_score > away_score), SUM(home_score = away_score), SUM(home_score < away_score)
            FROM events
            WHERE tournament_id=? AND date_ts < ?
              AND home_score IS NOT NULL AND away_score IS NOT NULL
        """, (tid, first_ts))
        _ph, _pd, _pa = cur.fetchone()
        _pn = (_ph or 0) + (_pd or 0) + (_pa or 0)
        if _pn:
            prior = {"home": (_ph or 0) / _pn, "draw": (_pd or 0) / _pn, "away": (_pa or 0) / _pn}
    _PRIOR_W = 30.0
    rate_cnt = {k: 0 for k in _outs}
    ppg_tbl = {}  # team_id -> [points, games]
    bl_hit = {"home": 0, "ppg": 0, "rate": 0}
    bl_brier = {"home": 0.0, "ppg": 0.0, "rate": 0.0}
    bl_logloss = {"rate": 0.0}
    sum_logloss = 0.0

    def _brier3(p, actual):
        return sum((p[k] - (1.0 if k == actual else 0.0)) ** 2 for k in _outs) / 3

    for g in games:
        gid, ts, hid, aid, hs, as_, rnd = g
        actual = "home" if hs > as_ else "away" if hs < as_ else "draw"

        # 기준선 예측은 이 경기 결과를 반영하기 전에 계산
        def _ppg(t):
            pts, n = ppg_tbl.get(t, (0, 0))
            return pts / n if n else 0.0
        ppg_pick = "away" if _ppg(aid) > _ppg(hid) else "home"
        _rn = sum(rate_cnt.values()) + _PRIOR_W
        rate_p = {k: (rate_cnt[k] + _PRIOR_W * prior[k]) / _rn for k in _outs}
        rate_pick = max(rate_p, key=rate_p.get)

        # 결과 반영 (예측 스킵 경기도 순위·분포에는 포함 — 실제로 그 시점에 알려진 정보)
        rate_cnt[actual] += 1
        for t, pts in ((hid, 3 if actual == "home" else 1 if actual == "draw" else 0),
                       (aid, 3 if actual == "away" else 1 if actual == "draw" else 0)):
            row = ppg_tbl.setdefault(t, [0, 0])
            row[0] += pts
            row[1] += 1

        pred = _predict_core(cur, hid, aid, tid, ts, year)
        if not pred:
            n_skipped += 1
            continue
        n_total += 1

        bl_hit["home"] += actual == "home"
        bl_hit["ppg"]  += actual == ppg_pick
        bl_hit["rate"] += actual == rate_pick
        bl_brier["home"] += _brier3({k: 1.0 if k == "home" else 0.0 for k in _outs}, actual)
        bl_brier["ppg"]  += _brier3({k: 1.0 if k == ppg_pick else 0.0 for k in _outs}, actual)
        bl_brier["rate"] += _brier3(rate_p, actual)
        bl_logloss["rate"] += -math.log(max(rate_p[actual], 1e-6))

        outcome_p = {"home": pred["pred_home"], "draw": pred["pred_draw"], "away": pred["pred_away"]}
        sum_logloss += -math.log(max(outcome_p[actual] / 100.0, 1e-6))
        pred_outcome = max(outcome_p, key=outcome_p.get)

        if pred_outcome == actual:
            n_hit_1x2 += 1

        actual_str = f"{int(hs)}-{int(as_)}"
        top_strs = [f"{s['home']}-{s['away']}" for s in pred["top_scores"]]
        if top_strs and top_strs[0] == actual_str:
            n_exact += 1
        if actual_str in top_strs[:3]:
            n_top3 += 1

        actual_p = {"home": 1 if actual == "home" else 0,
                    "draw": 1 if actual == "draw" else 0,
                    "away": 1 if actual == "away" else 0}
        brier = sum((outcome_p[k] / 100.0 - actual_p[k]) ** 2 for k in ("home", "draw", "away")) / 3
        sum_brier += brier
        sum_mae_h += abs(pred["lam_home"] - hs)
        sum_mae_a += abs(pred["lam_away"] - as_)

        if pred_outcome == "home": n_pred_home_wins += 1
        elif pred_outcome == "draw": n_pred_draws += 1
        else: n_pred_away_wins += 1

        if actual == "home": n_actual_home_wins += 1
        elif actual == "draw": n_actual_draws += 1
        else: n_actual_away_wins += 1

        # 신뢰도 버킷 (백테스트 시점 기준 표본 크기로 재계산)
        season_g = min(pred["h_games"], pred["a_games"])
        # H2H 사전 경기 수 (전 리그 — tournament_id 무관)
        cur.execute("""
            SELECT COUNT(*) FROM events
            WHERE ((home_team_id=? AND away_team_id=?) OR (home_team_id=? AND away_team_id=?))
              AND date_ts < ?
              AND home_score IS NOT NULL AND away_score IS NOT NULL
        """, (hid, aid, aid, hid, ts))
        h2h_g = cur.fetchone()[0] or 0
        bucket = "high" if (h2h_g >= 8 and season_g >= 10) else \
                 "med"  if (h2h_g >= 3 or  season_g >= 6) else "low"
        confidence_buckets[bucket][1] += 1
        if pred_outcome == actual:
            confidence_buckets[bucket][0] += 1

        # 라운드별 집계 (누적 차트용)
        if rnd is not None:
            bag = per_round_agg.setdefault(int(rnd), {"hit": 0, "total": 0})
            bag["total"] += 1
            if pred_outcome == actual:
                bag["hit"] += 1

        # 잔차 record (worst 잔차 분석용)
        match_records.append({
            "event_id":          gid,
            "date_ts":           ts,
            "home_ss_id":        hid,
            "away_ss_id":        aid,
            "home_score":        int(hs),
            "away_score":        int(as_),
            "actual":            actual,
            "predicted":         {"home": outcome_p["home"], "draw": outcome_p["draw"], "away": outcome_p["away"]},
            "predicted_outcome": pred_outcome,
            "top_score":         top_strs[0] if top_strs else None,
            "lam_home":          round(pred["lam_home"], 2),
            "lam_away":          round(pred["lam_away"], 2),
            "confidence":        bucket,
            "h_games":           pred["h_games"],
            "a_games":           pred["a_games"],
            "h2h_games":         h2h_g,
            "brier":             brier,
            "hit_1x2":           pred_outcome == actual,
        })

    conn.close()

    # per-round 누적 라인 생성
    per_round = []
    cum_hit = cum_total = 0
    for r in sorted(per_round_agg.keys()):
        a = per_round_agg[r]
        cum_hit   += a["hit"]
        cum_total += a["total"]
        per_round.append({
            "round":     r,
            "hit":       a["hit"],
            "total":     a["total"],
            "round_pct": round(a["hit"] / a["total"] * 100, 1) if a["total"] else None,
            "cum_hit":   cum_hit,
            "cum_total": cum_total,
            "cum_pct":   round(cum_hit / cum_total * 100, 1) if cum_total else None,
        })

    if n_total == 0:
        result = {"league": league.upper(), "year": year, "n_total": 0, "n_skipped": n_skipped,
                  "ready": False}
    else:
        # 예측 max prob bucket별 실측 적중률 (calibration curve용)
        # 신뢰도 isotonic 보정 1단계 — 사용자 신뢰도 텍스트에 실측 적중률 노출.
        def _prob_bucket(p):
            if p < 40: return "<40"
            if p < 50: return "40-50"
            if p < 60: return "50-60"
            if p < 70: return "60-70"
            return ">=70"
        _calib_agg = {}
        for r in match_records:
            p_max = max(r["predicted"]["home"], r["predicted"]["draw"], r["predicted"]["away"])
            b = _prob_bucket(p_max)
            bag = _calib_agg.setdefault(b, {"hit": 0, "total": 0})
            bag["total"] += 1
            if r["hit_1x2"]:
                bag["hit"] += 1
        calibration_curve = [
            {"bucket": b, "hit": v["hit"], "total": v["total"],
             "actual_pct": round(v["hit"] / v["total"] * 100, 1) if v["total"] else None}
            for b, v in sorted(_calib_agg.items(),
                               key=lambda kv: ("<40","40-50","50-60","60-70",">=70").index(kv[0]))
        ]

        # 잔차 큰 매치 5건 — brier 내림차순. 패턴 식별용 1단계 잔차 분석.
        def _fmt_record(r):
            home_info = _team_info_by_sofascore_id(r["home_ss_id"]) or {}
            away_info = _team_info_by_sofascore_id(r["away_ss_id"]) or {}
            return {
                "event_id":          r["event_id"],
                "date":              datetime.fromtimestamp(r["date_ts"]).strftime("%Y-%m-%d"),
                "home":              home_info.get("short") or home_info.get("name") or str(r["home_ss_id"]),
                "away":              away_info.get("short") or away_info.get("name") or str(r["away_ss_id"]),
                "actual_score":      f"{r['home_score']}-{r['away_score']}",
                "actual_outcome":    r["actual"],
                "predicted_top":     r["top_score"],
                "predicted_outcome": r["predicted_outcome"],
                "predicted_pct":     {k: round(v, 1) for k, v in r["predicted"].items()},
                "lam_home":          r["lam_home"],
                "lam_away":          r["lam_away"],
                "confidence":        r["confidence"],
                "h_games":           r["h_games"],
                "a_games":           r["a_games"],
                "h2h_games":         r["h2h_games"],
                "brier":             round(r["brier"], 3),
                "hit_1x2":           r["hit_1x2"],
            }
        worst = sorted(match_records, key=lambda r: -r["brier"])[:5]

        result = {
            "league":            league.upper(),
            "year":              year,
            "n_total":           n_total,
            "n_skipped":         n_skipped,
            "hit_1x2_pct":       round(n_hit_1x2 / n_total * 100, 1),
            "exact_score_pct":   round(n_exact   / n_total * 100, 1),
            "top3_score_pct":    round(n_top3    / n_total * 100, 1),
            "brier_score":       round(sum_brier / n_total, 3),
            "mae_lambda_home":   round(sum_mae_h / n_total, 2),
            "mae_lambda_away":   round(sum_mae_a / n_total, 2),
            "baseline_random":   33.3,
            "log_loss":          round(sum_logloss / n_total, 3),
            # 같은 n_total 경기에서의 기준선 — 모델 지표와 직접 비교 가능
            "baselines": {
                "home": {"label": "항상 홈 승",
                         "hit_pct": round(bl_hit["home"] / n_total * 100, 1),
                         "brier": round(bl_brier["home"] / n_total, 3)},
                "ppg":  {"label": "승점률 높은 팀 승",
                         "hit_pct": round(bl_hit["ppg"] / n_total * 100, 1),
                         "brier": round(bl_brier["ppg"] / n_total, 3)},
                "rate": {"label": "리그 승·무·패 분포",
                         "hit_pct": round(bl_hit["rate"] / n_total * 100, 1),
                         "brier": round(bl_brier["rate"] / n_total, 3),
                         "log_loss": round(bl_logloss["rate"] / n_total, 3)},
            },
            # Brier skill score: 1 - 모델/분포 기준선. >0 이면 확률이 기준선보다 정보가 있음
            "brier_skill":       round(1 - (sum_brier / n_total) / (bl_brier["rate"] / n_total), 3)
                                 if bl_brier["rate"] else None,
            "edge_vs_best_pct":  round(n_hit_1x2 / n_total * 100
                                       - max(bl_hit.values()) / n_total * 100, 1),
            "predicted_outcomes":  {"home": n_pred_home_wins, "draw": n_pred_draws, "away": n_pred_away_wins},
            "actual_outcomes":     {"home": n_actual_home_wins, "draw": n_actual_draws, "away": n_actual_away_wins},
            "by_confidence":     {
                k: {"hit": v[0], "total": v[1],
                    "pct": round(v[0] / v[1] * 100, 1) if v[1] else None}
                for k, v in confidence_buckets.items()
            },
            "per_round":         per_round,
            "calibration_curve": calibration_curve,
            "worst_residuals":   [_fmt_record(r) for r in worst],
            "ready": True,
        }

    _BACKTEST_CACHE[cache_key] = {"ts": _time.time(), "data": result}
    return jsonify(result)


def _compute_predicted_lineup_data(team_slug):
    """팀 예상 출전 라인업 계산 (가장 최근 완료 경기 + 출전시간 TOP11).
    /api/predicted-lineup 단건 라우트와 /api/predicted-lineup-pair 통합 라우트가 공유.
    return: {ready, team, team_id, league, based_on_event, based_on_date, formation, starters[]}
            또는 {ready: False, reason}
    """
    team_info = next((t for t in TEAMS if t["id"] == team_slug), None)
    if not team_info:
        return {"ready": False, "reason": "unknown_team"}
    ss_id  = team_info["sofascore_id"]
    league = team_info.get("league", "K2")
    tid    = 410 if league == "K1" else 777

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur  = conn.cursor()

    # 최근 경기 중 minutes_played 데이터가 있는 첫 경기 찾기 (최대 5경기까지 거슬러 올라감)
    cur.execute("""
        SELECT e.id, e.date_ts FROM events e
        WHERE e.tournament_id=?
          AND (e.home_team_id=? OR e.away_team_id=?)
          AND e.home_score IS NOT NULL
        ORDER BY e.date_ts DESC LIMIT 5
    """, (tid, ss_id, ss_id))
    recent_events = cur.fetchall()
    if not recent_events:
        conn.close()
        return {"ready": False, "reason": "no_recent_match"}

    last_eid = last_ts = None
    rows = []
    for re_row in recent_events:
        eid, ts = re_row["id"], re_row["date_ts"]
        cur.execute("""
            SELECT mps.player_id,
                   COALESCE(p.name_ko, mps.player_name, p.name) AS name,
                   mps.position, mps.shirt_number, mps.minutes_played, mps.rating
            FROM match_player_stats mps
            LEFT JOIN players p ON mps.player_id = p.id
            WHERE mps.event_id=? AND mps.team_id=?
              AND mps.minutes_played IS NOT NULL AND mps.minutes_played > 0
            ORDER BY mps.minutes_played DESC, mps.position
            LIMIT 11
        """, (eid, ss_id))
        rows = cur.fetchall()
        if len(rows) >= 11:
            last_eid, last_ts = eid, ts
            break

    if not rows or len(rows) < 11:
        conn.close()
        return {"ready": False, "reason": "insufficient_lineup_data"}

    player_status_map = _load_status()  # {str(player_id): {status, note, ...}}

    starters = []
    pos_counts = {"G": 0, "D": 0, "M": 0, "F": 0}
    for r in rows:
        pos = r["position"] or "?"
        pid_str = str(r["player_id"])
        ps = player_status_map.get(pid_str, {})
        s = {
            "player_id":    r["player_id"],
            "name":         r["name"],
            "position":     pos,
            "shirt_number": r["shirt_number"],
            "minutes":      r["minutes_played"],
            "rating":       round(r["rating"], 2) if r["rating"] is not None else None,
            "status":       ps.get("status") if ps.get("status") not in (None, "available") else None,
            "status_note":  ps.get("note") or None,
        }
        starters.append(s)
        if pos in pos_counts:
            pos_counts[pos] += 1

    if pos_counts["G"] == 1 and (pos_counts["D"] + pos_counts["M"] + pos_counts["F"]) == 10:
        formation = f'{pos_counts["D"]}-{pos_counts["M"]}-{pos_counts["F"]}'
    else:
        formation = None

    conn.close()
    return {
        "ready":          True,
        "team":           team_info["name"],
        "team_id":        team_slug,
        "league":         league,
        "based_on_event": last_eid,
        "based_on_date":  datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d"),
        "formation":      formation,
        "starters":       starters,
    }


@app.route("/api/predicted-lineup")
@cached_response(ttl=1800)
def get_predicted_lineup():
    """팀 예상 출전 라인업 (가장 최근 완료 경기 + 출전시간 TOP11 기반)."""
    team_id = request.args.get("teamId", "")
    result = _compute_predicted_lineup_data(team_id)
    if not result.get("ready") and result.get("reason") == "unknown_team":
        return jsonify(result), 404
    return jsonify(result)


def _build_predicted_side_for_tactic(d, is_home):
    """predicted-lineup dict → match-lineup 응답 한 쪽 형식 변환.
    is_home으로 mirror(home=좌→우, away=우→좌) 결정.

    slot_order는 라인별(G→D→M→F) 단순 매핑. starters position(G/D/M/F)만으로
    formation 분포(rows)에 순차 배치. K리그 ground-truth가 없는 예측이라
    정교한 좌우 정렬은 생략(전술판 진입 후 사용자가 드래그로 조정).
    """
    slug = d["team_id"]
    team_info = next((t for t in TEAMS if t["id"] == slug), {}) or {}
    formation = d.get("formation") or "4-4-2"
    slots = _build_formation_slots(formation, mirror=(not is_home))

    by_line = {"G": [], "D": [], "M": [], "F": []}
    for st in (d.get("starters") or []):
        pos = st.get("position") or "?"
        if pos in by_line:
            by_line[pos].append(st)

    try:
        rows = [int(x) for x in formation.split("-")]
        nD = rows[0]
        nF = rows[-1]
        nM = sum(rows[1:-1]) if len(rows) >= 3 else 0
    except (ValueError, IndexError):
        nD, nM, nF = 4, 4, 2  # fallback

    def _wrap(st_in, label, slot_idx):
        return {
            "player_id":    st_in.get("player_id"),
            "name":         st_in.get("name", "") or "",
            "name_raw":     st_in.get("name", "") or "",
            "shirt_number": st_in.get("shirt_number"),
            "position":     label,
            "height":       None,
            "slot_order":   slot_idx,
        }

    starters_out = []
    idx = 0
    if by_line["G"]:
        starters_out.append(_wrap(by_line["G"][0], "G", 0))
    idx = 1
    for st_in in by_line["D"][:nD]:
        starters_out.append(_wrap(st_in, "D", idx)); idx += 1
    for st_in in by_line["M"][:nM]:
        starters_out.append(_wrap(st_in, "M", idx)); idx += 1
    for st_in in by_line["F"][:nF]:
        starters_out.append(_wrap(st_in, "F", idx)); idx += 1

    return {
        "team_id":    team_info.get("sofascore_id"),
        "slug":       slug,
        "name":       team_info.get("name") or d.get("team", ""),
        "short":      team_info.get("short") or (d.get("team", "") or ""),
        "emblem":     team_info.get("emblem"),
        "formation":  formation,
        "slots":      slots,
        "starters":   starters_out,
        "subs":       [],
    }


@app.route("/api/predicted-lineup-pair")
@cached_response(ttl=1800)
def predicted_lineup_pair():
    """홈/원정 두 팀 예상 라인업을 match-lineup 응답 형식으로 통합 반환.
    예측 패널 → 전술판 자동 적용 진입점 (matchLineupLoaded 이벤트와 동일 스키마).
    """
    home_slug = request.args.get("home_slug", "").strip()
    away_slug = request.args.get("away_slug", "").strip()
    if not home_slug or not away_slug:
        return jsonify({"error": "home_slug and away_slug required"}), 400
    if home_slug == away_slug:
        return jsonify({"error": "home and away must differ"}), 400

    home_pred = _compute_predicted_lineup_data(home_slug)
    away_pred = _compute_predicted_lineup_data(away_slug)

    if not home_pred.get("ready") or not away_pred.get("ready"):
        return jsonify({
            "ready":       False,
            "reason":      "predicted_lineup_unavailable",
            "home_ready":  bool(home_pred.get("ready")),
            "away_ready":  bool(away_pred.get("ready")),
            "home_reason": home_pred.get("reason"),
            "away_reason": away_pred.get("reason"),
        })

    home_side = _build_predicted_side_for_tactic(home_pred, is_home=True)
    away_side = _build_predicted_side_for_tactic(away_pred, is_home=False)

    return jsonify({
        "ready":         True,
        "source":        "predicted",
        "based_on_home": home_pred.get("based_on_date"),
        "based_on_away": away_pred.get("based_on_date"),
        "date":          "예상 라인업",  # showToast 표시용 라벨
        "home":          home_side,
        "away":          away_side,
    })


# ── 경기 라인업 불러오기 ─────────────────────────────────
# SofaScore lineup 데이터를 전술판에 그대로 로드하기 위한 API.
# crawlers/crawl_lineups.py 가 채운 match_lineups 테이블을 조회한다.

def _default_labels_for_rows(rows):
    """미지 포메이션(예: 4-5-1)용 기본 라벨 생성. rows=[4,5,1] -> ['GK','D1','D2','D3','D4','M1'...'F1']."""
    labels = ["GK"]
    prefixes = ("D", "M", "F")
    for i, count in enumerate(rows):
        prefix = prefixes[min(i, len(prefixes) - 1)] if i < len(prefixes) else "A"
        if count == 1:
            labels.append(prefix)
        else:
            for j in range(count):
                labels.append(f"{prefix}{j+1}")
    return labels


def _build_formation_slots(formation, mirror=False):
    """포메이션 문자열 -> [{slot_order, x, y, label}]. mirror=True면 원정팀용(x 반전).

    홈팀(mirror=False): y = 1-y 반전 적용. slot 1(RB) → 캔버스 아래쪽.
    원정팀(mirror=True): y 반전 없음. slot 1(RB, 원정 시선에서 오른쪽=broadcast 위쪽) → 캔버스 위쪽.
    수동 포메이션(FORMATIONS.teamB)과 동일한 방식으로 통일.
    """
    if not formation or not all(part.isdigit() for part in formation.split("-")):
        formation = "4-4-2"  # fallback
    if formation in POSITION_LABELS:
        labels = POSITION_LABELS[formation]
    else:
        rows = [int(x) for x in formation.split("-")]
        labels = _default_labels_for_rows(rows)
    labels = mirror_labels(labels)
    positions = compute_formation(formation)
    slots = []
    for i, pos in enumerate(positions):
        x = round(1.0 - pos["x"], 3) if mirror else pos["x"]
        y = pos["y"] if mirror else round(1.0 - pos["y"], 3)
        label = labels[i] if i < len(labels) else ""
        slots.append({"slot_order": i, "x": x, "y": y, "label": label})
    return slots


# O(n) 순회 제거 — sofascore_id → 팀 정보 O(1) 조회
_TEAM_INFO_BY_SS_ID = {
    t["sofascore_id"]: {
        "slug":      t["id"],
        "name":      t["name"],
        "short":     t["short"],
        "league":    t.get("league"),
        "emblem":    t.get("emblem"),
        "primary":   t.get("primary"),
        "secondary": t.get("secondary"),
        "accent":    t.get("accent"),
    }
    for t in TEAMS if t.get("sofascore_id")
}

def _team_info_by_sofascore_id(ss_id):
    return _TEAM_INFO_BY_SS_ID.get(ss_id)


@app.route("/api/matches-by-date")
@cached_response(ttl=600)
def matches_by_date():
    """
    특정 날짜에 치러진 경기 목록 반환.
    쿼리: ?date=YYYY-MM-DD  (없으면 라인업이 저장된 전체 경기)
        ?has_lineup=1     (라인업 데이터가 있는 경기만)
    """
    date_str   = request.args.get("date", "").strip()
    has_lineup = request.args.get("has_lineup") == "1"

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur  = conn.cursor()

    where   = []
    params  = []
    if date_str:
        try:
            dt = datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            conn.close()
            return jsonify({"error": "invalid date"}), 400
        start_ts = int(dt.timestamp())
        end_ts   = start_ts + 86400
        where.append("e.date_ts >= ? AND e.date_ts < ?")
        params.extend([start_ts, end_ts])

    if has_lineup:
        where.append("lu.event_id IS NOT NULL")

    # 코릴레이티드 서브쿼리 2개 → LEFT JOIN 1회로 교체 (idx_lineups_event 활용)
    sql = """
        SELECT e.id, e.home_team_id, e.home_team_name, e.away_team_id, e.away_team_name,
               e.date_ts, e.home_score, e.away_score, e.tournament_id,
               CASE WHEN lu.event_id IS NOT NULL THEN 1 ELSE 0 END AS has_lu
        FROM events e
        LEFT JOIN (SELECT DISTINCT event_id FROM match_lineups) lu ON lu.event_id = e.id
        WHERE e.tournament_id IN (410, 777)
          AND e.id NOT IN {excluded_ids}
    """.format(excluded_ids=EXCLUDED_EVENT_IDS_SQL)
    if where:
        sql += " AND " + " AND ".join(where)
    sql += " ORDER BY e.date_ts ASC, e.id ASC"
    cur.execute(sql, params)
    rows = cur.fetchall()

    out = []
    for r in rows:
        ts = r["date_ts"] or 0
        dt = datetime.fromtimestamp(ts) if ts else None
        home_info = _team_info_by_sofascore_id(r["home_team_id"])
        away_info = _team_info_by_sofascore_id(r["away_team_id"])
        out.append({
            "event_id":      r["id"],
            "date_ts":       ts,
            "date":          dt.strftime("%Y-%m-%d") if dt else "",
            "kickoff":       dt.strftime("%H:%M") if dt else "",
            "tournament_id": r["tournament_id"],
            "league":        "K1" if r["tournament_id"] == 410 else "K2",
            "home_score":    r["home_score"],
            "away_score":    r["away_score"],
            "has_lineup":    bool(r["has_lu"]),
            "home": {
                "team_id":   r["home_team_id"],
                "name":      r["home_team_name"],
                "slug":      home_info["slug"] if home_info else None,
                "short":     home_info["short"] if home_info else (r["home_team_name"] or ""),
                "emblem":    home_info["emblem"] if home_info else None,
            },
            "away": {
                "team_id":   r["away_team_id"],
                "name":      r["away_team_name"],
                "slug":      away_info["slug"] if away_info else None,
                "short":     away_info["short"] if away_info else (r["away_team_name"] or ""),
                "emblem":    away_info["emblem"] if away_info else None,
            },
        })

    conn.close()
    return jsonify(out)


@app.route("/api/matches-latest-lineup-date")
@cached_response(ttl=600)
def matches_latest_lineup_date():
    """라인업이 저장된 가장 최근 경기일(YYYY-MM-DD) 반환. 프론트 기본값용."""
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("""
        SELECT MAX(e.date_ts) FROM events e
        WHERE EXISTS (SELECT 1 FROM match_lineups m WHERE m.event_id = e.id)
    """).fetchone()
    conn.close()
    ts = row[0] if row else None
    if not ts:
        return jsonify({"date": None})
    return jsonify({"date": datetime.fromtimestamp(ts).strftime("%Y-%m-%d")})


@app.route("/api/match-lineup")
@cached_response(ttl=3600)
def match_lineup():
    """
    특정 경기의 홈/원정 라인업(포메이션 + 선발 + 교체) 반환.
    전술판이 그대로 적용할 수 있도록 슬롯 좌표까지 계산해서 내려준다.
    쿼리:
      - ?event_id=<int>                                (SofaScore event id 직접 지정)
      - ?date=YYYY-MM-DD(또는 YYYY.MM.DD)&home_slug=X&away_slug=Y
        (K리그 일정 패널 등 event_id 없을 때 팀 슬러그로 조회)
    """
    event_id = request.args.get("event_id", "").strip()
    date_str = request.args.get("date", "").strip()
    home_slug = request.args.get("home_slug", "").strip()
    away_slug = request.args.get("away_slug", "").strip()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur  = conn.cursor()

    ev = None
    if event_id:
        try:
            event_id = int(event_id)
        except ValueError:
            conn.close()
            return jsonify({"error": "event_id must be int"}), 400
        if event_id in EXCLUDED_EVENT_IDS:
            conn.close()
            return jsonify({"ready": False, "reason": "excluded_event", "event_id": event_id}), 404
        ev = cur.execute("""
            SELECT id, home_team_id, home_team_name, away_team_id, away_team_name,
                   date_ts, home_score, away_score, tournament_id
            FROM events WHERE id = ?
        """, (event_id,)).fetchone()
    elif date_str and home_slug and away_slug:
        # date: "YYYY-MM-DD" 또는 "YYYY.MM.DD" 허용
        dt_str = date_str.replace(".", "-")
        try:
            dt = datetime.strptime(dt_str, "%Y-%m-%d")
        except ValueError:
            conn.close()
            return jsonify({"error": "invalid date"}), 400
        start_ts, end_ts = int(dt.timestamp()), int(dt.timestamp()) + 86400
        home_team = next((t for t in TEAMS if t["id"] == home_slug), None)
        away_team = next((t for t in TEAMS if t["id"] == away_slug), None)
        if not home_team or not away_team:
            conn.close()
            return jsonify({"error": "unknown team slug"}), 400
        ev = cur.execute(f"""
            SELECT id, home_team_id, home_team_name, away_team_id, away_team_name,
                   date_ts, home_score, away_score, tournament_id
            FROM events
            WHERE id NOT IN {EXCLUDED_EVENT_IDS_SQL}
              AND date_ts >= ? AND date_ts < ?
              AND home_team_id = ? AND away_team_id = ?
            LIMIT 1
        """, (start_ts, end_ts, home_team["sofascore_id"], away_team["sofascore_id"])).fetchone()
    else:
        conn.close()
        return jsonify({"error": "event_id or (date+home_slug+away_slug) required"}), 400

    if not ev:
        conn.close()
        return jsonify({"ready": False, "reason": "event_not_found"}), 404

    resolved_event_id = ev["id"]
    lu_rows = cur.execute("""
        SELECT ml.is_home, ml.team_id, ml.formation, ml.formation_sofa,
               ml.player_id, ml.player_name,
               ml.shirt_number, ml.position, ml.is_starter, ml.slot_order,
               ml.confirmed,
               COALESCE(p.name_ko, ml.player_name, p.name) AS name_display,
               p.height
        FROM match_lineups ml
        LEFT JOIN players p ON p.id = ml.player_id
        WHERE ml.event_id = ?
        ORDER BY ml.is_home DESC, ml.is_starter DESC, ml.slot_order ASC
    """, (resolved_event_id,)).fetchall()

    if not lu_rows:
        conn.close()
        return jsonify({"ready": False, "reason": "no_lineup", "event_id": resolved_event_id})

    # avg_position 사전 조회 — 같은 라인 내 starter 좌우 순서 재정렬에 사용 (B 방식).
    # 슬롯 좌표는 formation 격자 그대로 유지, starter의 slot_order만 재할당.
    avg_rows = conn.execute(
        "SELECT player_id, x, y FROM match_avg_positions WHERE event_id=?",
        (resolved_event_id,),
    ).fetchall()
    avg_by_pid = {r["player_id"]: (r["x"], r["y"]) for r in avg_rows}

    # K리그 포털 라인업(있으면 ground truth) — side별 player 목록.
    # build_side에서 라인 라벨(G/D/M/F) 재할당에 사용. 좌표 자체는 사용하지 않음
    # (전술판 격자 보존 위해). 매칭은 등번호 기반.
    kl_rows = conn.execute("""
        SELECT side, back_no, top_pct, left_pct, player_name
        FROM kleague_lineup WHERE sofa_event_id = ?
    """, (resolved_event_id,)).fetchall()
    kleague_by_side = {"home": [], "away": []}
    for r in kl_rows:
        kleague_by_side[r["side"]].append({
            "back_no": r["back_no"], "top_pct": r["top_pct"], "left_pct": r["left_pct"],
            "player_name": r["player_name"],
        })

    def _kleague_position_by_shirt(kl_players):
        """K리그 라인업 → ({shirt_number: 'G'|'D'|'M'|'F'}, formation,
                          {shirt_number: row_idx}).

        K리그 row 그대로 multi-row formation으로 변환.
        N=3 (D-M-F) 또는 N=4 (D-CDM-MF-F 등) row 그대로 사용.
        N=5+ 매치는 middle row 중 작은 인접 쌍을 합쳐 4-row로 축소.

        K리그 row index가 main.py compute_formation의 slot row와 1:1 매핑되어
        slot_order 재할당 시 사용. 라인 라벨(D/M/F)은 첫=D, 마지막=F, 나머지=M.
        """
        if len(kl_players) != 11:
            return None
        from collections import defaultdict
        by_top = defaultdict(list)
        for p in kl_players:
            by_top[round(p["top_pct"], 1)].append(p)
        tops_desc = sorted(by_top.keys(), reverse=True)
        if len(tops_desc) < 3:
            return None
        gk_line = by_top[tops_desc[0]]
        if len(gk_line) != 1:
            return None

        # outfield row 추출: (top, [players]) 리스트
        outfield = [(t, list(by_top[t])) for t in tops_desc[1:]]
        total_outfield = sum(len(p) for _, p in outfield)
        if total_outfield != 10:
            return None

        # 사전 병합: top% 차이가 작은(≤3.0) 인접 row는 같은 라인으로 (K리그 시각화의
        # 미세한 위치 차이로 라인이 분리 표시되는 케이스 — 용인 4-2-3-1을 4-3-2-1로
        # 잘못 분류하는 케이스 등). top% 차이 3 초과면 진짜 다른 라인.
        TOP_MERGE_THRESH = 3.0
        merged_outfield = []
        for t, players in outfield:
            if merged_outfield and (merged_outfield[-1][0] - t) <= TOP_MERGE_THRESH:
                # 인접 row와 합치기 (top%는 평균 유지하기 위해 첫 row의 값 유지)
                merged_outfield[-1] = (merged_outfield[-1][0], merged_outfield[-1][1] + players)
            else:
                merged_outfield.append((t, list(players)))
        outfield = merged_outfield

        # D 누적: 첫 row가 3명 미만이면 인접 row와 합쳐서 D 라인 형성
        # (K리그가 LB+CB+CB+RB를 2 row로 split 표시하는 경우 대응)
        while len(outfield) > 1 and len(outfield[0][1]) < 3:
            merged = (outfield[0][0], outfield[0][1] + outfield[1][1])
            outfield = [merged] + outfield[2:]
        if len(outfield) < 2 or len(outfield[0][1]) < 3:
            return None

        # 5+ row → 4-row까지 축소: middle row 중 합이 가장 작은 인접 쌍 합치기.
        # 동일 합 발생 시 더 뒤쪽(공격 라인 쪽) 우선 — 4-2-1-2-1 → 4-2-3-1 표준.
        while len(outfield) > 4:
            middle_indices = list(range(1, len(outfield) - 1))
            if len(middle_indices) < 2:
                merged = (outfield[0][0], outfield[0][1] + outfield[1][1])
                outfield = [merged] + outfield[2:]
                continue
            best_i, best_sum = None, 999
            for i in middle_indices[:-1]:
                s = len(outfield[i][1]) + len(outfield[i + 1][1])
                if s < best_sum or (s == best_sum and best_i is not None and i > best_i):
                    best_sum, best_i = s, i
            merged = (outfield[best_i][0], outfield[best_i][1] + outfield[best_i + 1][1])
            outfield = outfield[:best_i] + [merged] + outfield[best_i + 2:]

        # 이제 outfield는 3 또는 4 row
        row_counts = [len(p) for _, p in outfield]
        nD = row_counts[0]
        nF = row_counts[-1]
        nM = sum(row_counts[1:-1])
        if not (3 <= nD <= 6 and 1 <= nF <= 4 and nM >= 1):
            return None
        if nD + nM + nF != 10:
            return None

        formation = "-".join(str(c) for c in row_counts)

        # shirt_number → ('G'|'D'|'M'|'F', row_idx, left_pct)
        # 추가로 player_name(이름 정규화) → 동일 매핑 — 등번호 다른 매치 fallback용.
        pos_by_shirt = {gk_line[0]["back_no"]: "G"}
        row_idx_by_shirt = {gk_line[0]["back_no"]: 0}
        left_by_shirt = {gk_line[0]["back_no"]: gk_line[0]["left_pct"]}

        def _norm_name(nm):
            return (nm or "").replace("(c)", "").replace(" ", "").strip().lower()

        pos_by_name = {_norm_name(gk_line[0]["player_name"]): "G"}
        row_idx_by_name = {_norm_name(gk_line[0]["player_name"]): 0}
        left_by_name = {_norm_name(gk_line[0]["player_name"]): gk_line[0]["left_pct"]}

        for idx, (_, players) in enumerate(outfield):
            label = "D" if idx == 0 else ("F" if idx == len(outfield) - 1 else "M")
            for p in players:
                pos_by_shirt[p["back_no"]] = label
                row_idx_by_shirt[p["back_no"]] = idx + 1
                left_by_shirt[p["back_no"]] = p["left_pct"]
                nm = _norm_name(p["player_name"])
                pos_by_name[nm] = label
                row_idx_by_name[nm] = idx + 1
                left_by_name[nm] = p["left_pct"]

        return (pos_by_shirt, formation, row_idx_by_shirt, left_by_shirt,
                pos_by_name, row_idx_by_name, left_by_name)

    def build_side(is_home_flag, ss_team_id, ss_team_name):
        rows = [r for r in lu_rows if r["is_home"] == is_home_flag]
        if not rows:
            return None
        formation = next((r["formation"] for r in rows if r["formation"]), None)
        # formation_sofa = SofaScore가 실제로 보고한 포메이션 → 서브-row 구조까지 정확
        formation_sofa = next((r["formation_sofa"] for r in rows if r["formation_sofa"]), None)

        # 우선순위 0순위: K리그 포털 라벨 (공식 출처) → starter.position·formation 모두 override
        side_key = "home" if is_home_flag else "away"
        kl_players = kleague_by_side.get(side_key, [])
        kl_override = _kleague_position_by_shirt(kl_players)

        starter_rows_tmp = [r for r in rows if r["is_starter"]]

        # K리그 적용 가능 검사: 등번호 매칭 → 이름 매칭 fallback. 11/11 완전 매칭만 K리그 적용.
        kl_pos_by_pid = None
        kl_row_idx_by_pid = None
        kl_left_by_pid = None
        kl_formation = None
        if kl_override:
            (kl_pos_by_shirt, kl_formation, kl_row_idx_by_shirt, kl_left_by_shirt,
             kl_pos_by_name, kl_row_idx_by_name, kl_left_by_name) = kl_override

            def _norm_name(nm):
                return (nm or "").replace("(c)", "").replace(" ", "").strip().lower()

            kl_pos_by_pid = {}
            kl_row_idx_by_pid = {}
            kl_left_by_pid = {}
            matched_cnt = 0
            for r in starter_rows_tmp:
                shirt = r["shirt_number"]
                pid = r["player_id"]
                if shirt is not None and shirt in kl_pos_by_shirt:
                    kl_pos_by_pid[pid] = kl_pos_by_shirt[shirt]
                    kl_row_idx_by_pid[pid] = kl_row_idx_by_shirt[shirt]
                    kl_left_by_pid[pid] = kl_left_by_shirt[shirt]
                    matched_cnt += 1
                else:
                    # 등번호 매칭 실패 — 이름 매칭 시도 (등번호 변경 매치 대응)
                    n_ko = _norm_name(r["name_display"])
                    n_raw = _norm_name(r["player_name"])
                    n_match = None
                    if n_ko in kl_pos_by_name: n_match = n_ko
                    elif n_raw in kl_pos_by_name: n_match = n_raw
                    if n_match:
                        kl_pos_by_pid[pid] = kl_pos_by_name[n_match]
                        kl_row_idx_by_pid[pid] = kl_row_idx_by_name[n_match]
                        kl_left_by_pid[pid] = kl_left_by_name[n_match]
                        matched_cnt += 1
            # 11/11 완전 매칭일 때만 K리그 적용. 미만이면 SofaScore + B 방식 fallback.
            if matched_cnt < 11:
                kl_pos_by_pid = None
                kl_row_idx_by_pid = None
                kl_left_by_pid = None
                kl_formation = None

        # position 카운트: K리그 우선 → SofaScore fallback
        if kl_pos_by_pid:
            actual_d = sum(1 for pid in kl_pos_by_pid.values() if pid == "D")
            actual_m = sum(1 for pid in kl_pos_by_pid.values() if pid == "M")
            actual_f = sum(1 for pid in kl_pos_by_pid.values() if pid == "F")
            # K리그 포메이션 직접 사용
            formation = kl_formation
        else:
            actual_d = sum(1 for r in starter_rows_tmp if r["position"] == "D")
            actual_m = sum(1 for r in starter_rows_tmp if r["position"] == "M")
            actual_f = sum(1 for r in starter_rows_tmp if r["position"] == "F")
            if formation_sofa:
                # formation_sofa DF 행도 검증 — 틀리면 실측 분포로 재도출
                try:
                    if actual_d + actual_m + actual_f == 10 and int(formation_sofa.split("-")[0]) != actual_d:
                        raise ValueError
                    formation = formation_sofa
                except (ValueError, IndexError):
                    parts = []
                    if actual_d: parts.append(str(actual_d))
                    if actual_m: parts.append(str(actual_m))
                    if actual_f: parts.append(str(actual_f))
                    formation = "-".join(parts) if parts else formation
            elif actual_d + actual_m + actual_f == 10 and formation:
                try:
                    if int(formation.split("-")[0]) != actual_d:
                        parts = []
                        if actual_d: parts.append(str(actual_d))
                        if actual_m: parts.append(str(actual_m))
                        if actual_f: parts.append(str(actual_f))
                        formation = "-".join(parts) if parts else formation
                except (ValueError, IndexError):
                    pass

        slots     = _build_formation_slots(formation, mirror=(not is_home_flag))

        starters, subs = [], []
        for r in rows:
            pid = r["player_id"]
            # K리그 override 적용된 경우 position 교체
            kl_pos = kl_pos_by_pid.get(pid) if kl_pos_by_pid else None
            p = {
                "player_id":    pid,
                "name":         r["name_display"] or r["player_name"] or "",
                "name_raw":     r["player_name"] or "",
                "shirt_number": r["shirt_number"],
                "position":     kl_pos or r["position"],
                "height":       r["height"],
            }
            if r["is_starter"]:
                p["slot_order"] = r["slot_order"]
                starters.append(p)
            else:
                subs.append(p)

        from collections import defaultdict
        if kl_pos_by_pid and kl_row_idx_by_pid:
            # K리그 row index 기반 slot 매핑 — multi-row formation (4-2-3-1 등) 지원.
            # slot 인덱스: GK=0, row1=[1..r1], row2=[r1+1..r1+r2], ...
            row_counts = [int(c) for c in formation.split("-")]  # outfield row counts
            row_slot_idx = {0: [0]}  # GK
            cursor = 1
            for ridx, cnt in enumerate(row_counts):
                row_slot_idx[ridx + 1] = list(range(cursor, cursor + cnt))
                cursor += cnt

            by_row = defaultdict(list)
            for st in starters:
                rid = kl_row_idx_by_pid.get(st["player_id"])
                if rid is not None:
                    by_row[rid].append(st)

            for rid, line_sts in by_row.items():
                slot_indices = row_slot_idx.get(rid, [])
                if len(line_sts) != len(slot_indices) or not slot_indices:
                    continue
                # 라인 내 좌우 정렬: K리그 left% 기반.
                # broadcast 시각 표준:
                #   HOME: LB(본인 시점 좌측, K리그 left 작) → 캔버스 위쪽(slot.y 작)
                #   AWAY: LB(본인 시점 좌측, K리그 left 작) → 캔버스 아래쪽(slot.y 큰) [HOME과 mirror]
                # 따라서 HOME은 K리그 left ASC ↔ slot.y ASC,
                #         AWAY는 K리그 left ASC ↔ slot.y DESC (방향 반전).
                line_sorted = sorted(
                    line_sts,
                    key=lambda st: kl_left_by_pid.get(st["player_id"], 50),
                )
                slot_sorted = sorted(
                    slot_indices,
                    key=lambda i: slots[i]["y"],
                    reverse=(not is_home_flag),
                )
                for st, si in zip(line_sorted, slot_sorted):
                    st["slot_order"] = si
        elif avg_by_pid:
            # B 방식 fallback: SofaScore 라인 라벨 + avg_y 라인 내 정렬
            by_line = defaultdict(list)
            line_slot_orders = defaultdict(list)
            for st in starters:
                pos = st["position"]
                so  = st.get("slot_order")
                if pos in ("D", "M", "F") and so is not None and 0 <= so < len(slots):
                    by_line[pos].append(st)
                    line_slot_orders[pos].append(so)
            for pos, group in by_line.items():
                if len(group) < 2:
                    continue
                if not all(st["player_id"] in avg_by_pid for st in group):
                    continue
                sorted_starters = sorted(group, key=lambda st: avg_by_pid[st["player_id"]][1])
                sorted_sos      = sorted(line_slot_orders[pos], key=lambda so: slots[so]["y"])
                for st, new_so in zip(sorted_starters, sorted_sos):
                    st["slot_order"] = new_so

        team_info = _team_info_by_sofascore_id(ss_team_id) or {}
        return {
            "team_id":    ss_team_id,
            "slug":       team_info.get("slug"),
            "name":       team_info.get("name") or ss_team_name,
            "short":      team_info.get("short") or ss_team_name,
            "emblem":     team_info.get("emblem"),
            "formation":  formation or "4-4-2",
            "slots":      slots,
            "starters":   starters,
            "subs":       subs,
        }

    confirmed = any(r["confirmed"] for r in lu_rows)
    home = build_side(1, ev["home_team_id"], ev["home_team_name"])
    away = build_side(0, ev["away_team_id"], ev["away_team_name"])

    conn.close()
    ts = ev["date_ts"] or 0
    return jsonify({
        "ready":      True,
        "event_id":   ev["id"],
        "date_ts":    ts,
        "date":       datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else "",
        "kickoff":    datetime.fromtimestamp(ts).strftime("%H:%M") if ts else "",
        "home_score": ev["home_score"],
        "away_score": ev["away_score"],
        "league":     "K1" if ev["tournament_id"] == 410 else "K2",
        "confirmed":  confirmed,
        "home":       home,
        "away":       away,
    })


@app.route("/api/match-lineup.csv")
def match_lineup_csv():
    """매치 라인업 CSV 다운로드 — 분석가·코치 export 용도.

    응답: side, slot_order, position, shirt_number, player_name, slot_label,
          slot_x, slot_y, avg_x, avg_y, is_starter.
    매칭 ID는 event_id 쿼리 파라미터로 받음.
    """
    import csv
    import io as _io
    eid = request.args.get("event_id", type=int)
    if not eid:
        return ("event_id required", 400)

    # /api/match-lineup 응답 재활용 (test_client 호출 대신 직접 데이터 fetch)
    with app.test_request_context(f"/api/match-lineup?event_id={eid}"):
        resp = match_lineup()
        data = resp.get_json() if hasattr(resp, "get_json") else None
    if not data or not data.get("ready"):
        return ("not_ready", 404)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    avg_rows = conn.execute(
        "SELECT player_id, x, y FROM match_avg_positions WHERE event_id=?", (eid,)
    ).fetchall()
    avg_by_pid = {r["player_id"]: (r["x"], r["y"]) for r in avg_rows}
    conn.close()

    buf = _io.StringIO()
    w = csv.writer(buf)
    w.writerow(["side","slot_order","position","shirt_number","player_id","player_name",
                "slot_label","slot_x","slot_y","avg_x","avg_y","is_starter"])
    for side_key in ("home", "away"):
        side = data.get(side_key) or {}
        slots = side.get("slots", [])
        for st in side.get("starters", []):
            so = st.get("slot_order")
            slot = slots[so] if so is not None and 0 <= so < len(slots) else {}
            ap = avg_by_pid.get(st.get("player_id"), (None, None))
            w.writerow([side_key, so, st.get("position",""), st.get("shirt_number",""),
                        st.get("player_id",""), st.get("name",""),
                        slot.get("label",""), slot.get("x",""), slot.get("y",""),
                        ap[0] if ap[0] is not None else "",
                        ap[1] if ap[1] is not None else "", 1])
        for sb in side.get("subs", []):
            ap = avg_by_pid.get(sb.get("player_id"), (None, None))
            w.writerow([side_key, "", sb.get("position",""), sb.get("shirt_number",""),
                        sb.get("player_id",""), sb.get("name",""), "", "", "",
                        ap[0] if ap[0] is not None else "",
                        ap[1] if ap[1] is not None else "", 0])
    out = buf.getvalue()
    dt = data.get("date", "match")
    home = (data.get("home") or {}).get("short") or "H"
    away = (data.get("away") or {}).get("short") or "A"
    fname = f"lineup_{dt}_{home}_vs_{away}_{eid}.csv"
    return out, 200, {
        "Content-Type": "text/csv; charset=utf-8-sig",
        "Content-Disposition": f'attachment; filename="{fname}"',
    }


# ── 자동 업데이트 스케줄러 ───────────────────────────────────────────────────

_KST = timezone(timedelta(hours=9))

_UPDATE_STATUS = {
    "last_run":    None,   # ISO 문자열 (KST)
    "last_result": None,   # "success" | "partial"(일부 수집 STEP 실패) | "error"
    "last_msg":    "",
    "added":       0,      # 마지막 업데이트 시 추가된 경기 수
    "running":     False,
    "next_run":    None,   # ISO 문자열 (KST)
}


def _run_update_pipeline(triggered_by="scheduler"):
    """full update_data.py 실행 — score뿐 아니라 lineup/mps/heatmap/avg_pos/shotmap 전부 수집.
    (이전엔 update_results + sync 2개만 돌려 score만 갱신 → 전술 데이터가 자동 수집 안 됐음)"""
    if _UPDATE_STATUS["running"]:
        return {"ok": False, "msg": "이미 실행 중"}
    _UPDATE_STATUS["running"] = True
    _UPDATE_STATUS["last_run"] = datetime.now(_KST).strftime("%Y-%m-%d %H:%M KST")
    try:
        # SofaScore 수집 STEP은 playwright 필요 → 반드시 venv python (시스템 python엔 없음)
        venv_py = os.path.join(BASE_DIR, "venv", "bin", "python")
        py = venv_py if os.path.exists(venv_py) else "python"
        output_lines = []
        r = subprocess.run(
            [py, os.path.join(BASE_DIR, "update_data.py")],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=1800, cwd=BASE_DIR,   # full 파이프라인 ~17분, 여유 30분
        )
        output_lines.append(r.stdout.strip())
        # 종료 코드: 0 정상 / 1 치명(STEP 0~2) / 2 부분 실패(수집 STEP 일부 실패 — 스코어 등은 갱신됨)
        partial = (r.returncode == 2)
        if r.returncode not in (0, 2):
            raise RuntimeError(r.stderr[:300] or "update_data.py 실패")

        # 추가 경기 수 파싱 (sync 스크립트 출력에서)
        added = 0
        for line in "\n".join(output_lines).splitlines():
            if "삽입" in line:
                import re
                m = re.search(r"(\d+)", line)
                if m:
                    added = int(m.group(1))
                    break

        failed_steps = ""
        if partial:
            import re as _re
            m = _re.search(r"실패 STEP:\s*(\[[^\]]*\])", "\n".join(output_lines))
            failed_steps = m.group(1) if m else ""
        _UPDATE_STATUS["last_result"] = "partial" if partial else "success"
        _UPDATE_STATUS["last_msg"]    = (f"경기 {added}건 추가 ({triggered_by})"
                                         + (f" · 일부 수집 STEP 실패 {failed_steps} — SofaScore 차단 여부 확인 필요" if partial else ""))
        _UPDATE_STATUS["added"]       = added
        # 백테스트 캐시 초기화 (새 데이터 반영)
        _BACKTEST_CACHE.clear()
        return {"ok": True, "added": added}
    except Exception as e:
        _UPDATE_STATUS["last_result"] = "error"
        _UPDATE_STATUS["last_msg"]    = str(e)[:120]
        return {"ok": False, "msg": str(e)[:120]}
    finally:
        _UPDATE_STATUS["running"] = False


def _scheduler_loop():
    """매일 23:00 KST 자동 실행 (K리그 최후 경기 종료 후)"""
    while True:
        now    = datetime.now(_KST)
        target = now.replace(hour=23, minute=0, second=0, microsecond=0)
        if now >= target:
            target += timedelta(days=1)
        _UPDATE_STATUS["next_run"] = target.strftime("%Y-%m-%d %H:%M KST")
        time.sleep((target - now).total_seconds())
        _run_update_pipeline(triggered_by="scheduler")


# Flask debug reloader 환경에서 워커 프로세스에서만 스레드 시작
if not os.environ.get("DISABLE_SCHEDULER") and (
    os.environ.get("WERKZEUG_RUN_MAIN") == "true" or not os.environ.get("FLASK_DEBUG")
):
    _sched_thread = threading.Thread(target=_scheduler_loop, daemon=True, name="auto-updater")
    _sched_thread.start()


@app.route("/api/goal-timing")
@cached_response(ttl=1800)
def goal_timing():
    """팀별 골 타이밍 분석 (15분 구간별 득점/실점)"""
    team_id_str = request.args.get("teamId")
    year        = request.args.get("year")

    team_info = next((t for t in TEAMS if t["id"] == team_id_str), None)
    if not team_info:
        return jsonify({"error": "team not found"}), 404

    ss_id = team_info["sofascore_id"]

    year_cond = ""
    yp: tuple = ()
    if year:
        year_cond = "AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) = ?"
        yp = (year,)

    bucket_expr = """
        CASE
            WHEN g.minute <= 15 THEN '1-15'
            WHEN g.minute <= 30 THEN '16-30'
            WHEN g.minute <= 45 THEN '31-45'
            WHEN g.minute <= 60 THEN '46-60'
            WHEN g.minute <= 75 THEN '61-75'
            WHEN g.minute = 90 AND g.added_time > 0 THEN '90+'
            WHEN g.minute <= 90 THEN '76-90'
            ELSE '90+'
        END
    """

    conn = sqlite3.connect(DB_PATH)
    cur  = conn.cursor()

    cur.execute(f"""
        SELECT {bucket_expr} AS bucket, COUNT(*) AS cnt
        FROM goal_events g
        JOIN events e ON g.event_id = e.id
        WHERE g.team_id = ? AND g.is_own_goal = 0
          AND (e.home_team_id = ? OR e.away_team_id = ?)
          {year_cond}
        GROUP BY bucket
    """, (ss_id, ss_id, ss_id) + yp)
    for_map = {r[0]: r[1] for r in cur.fetchall()}

    cur.execute(f"""
        SELECT {bucket_expr} AS bucket, COUNT(*) AS cnt
        FROM goal_events g
        JOIN events e ON g.event_id = e.id
        WHERE g.team_id != ? AND g.is_own_goal = 0
          AND (e.home_team_id = ? OR e.away_team_id = ?)
          {year_cond}
        GROUP BY bucket
    """, (ss_id, ss_id, ss_id) + yp)
    against_map = {r[0]: r[1] for r in cur.fetchall()}

    cur.execute("""
        SELECT DISTINCT strftime('%Y', datetime(e.date_ts,'unixepoch','localtime'))
        FROM goal_events g
        JOIN events e ON g.event_id = e.id
        WHERE (e.home_team_id = ? OR e.away_team_id = ?)
        ORDER BY 1
    """, (ss_id, ss_id))
    years = [r[0] for r in cur.fetchall()]

    conn.close()

    BUCKETS = ['1-15', '16-30', '31-45', '46-60', '61-75', '76-90', '90+']
    buckets = [{"label": b, "for": for_map.get(b, 0), "against": against_map.get(b, 0)} for b in BUCKETS]

    return jsonify({
        "buckets": buckets,
        "total_for":     sum(b["for"]     for b in buckets),
        "total_against": sum(b["against"] for b in buckets),
        "available_years": years,
    })


@app.route("/api/match-extras")
@cached_response(ttl=3600)
def match_extras():
    """
    경기별 평균 포지션 + 슛맵 데이터 반환.
    쿼리:
      - ?event_id=<int>
      - ?date=YYYY-MM-DD&home_slug=...&away_slug=...
    """
    event_id = request.args.get("event_id", "").strip()
    date_str = request.args.get("date", "").strip()
    home_slug = request.args.get("home_slug", "").strip()
    away_slug = request.args.get("away_slug", "").strip()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    ev = None
    home_team = away_team = None
    if event_id:
        try:
            event_id = int(event_id)
        except ValueError:
            conn.close()
            return jsonify({"error": "event_id must be int"}), 400
        if event_id in EXCLUDED_EVENT_IDS:
            conn.close()
            return jsonify({"ready": False, "reason": "excluded_event", "event_id": event_id}), 404
        ev = cur.execute("SELECT id FROM events WHERE id = ?", (event_id,)).fetchone()
    elif date_str and home_slug and away_slug:
        dt_str = date_str.replace(".", "-")
        try:
            dt = datetime.strptime(dt_str, "%Y-%m-%d")
        except ValueError:
            conn.close()
            return jsonify({"error": "invalid date"}), 400
        start_ts, end_ts = int(dt.timestamp()), int(dt.timestamp()) + 86400
        home_team = next((t for t in TEAMS if t["id"] == home_slug), None)
        away_team = next((t for t in TEAMS if t["id"] == away_slug), None)
        if not home_team or not away_team:
            conn.close()
            return jsonify({"error": "unknown team slug"}), 400
        ev = cur.execute(f"""
            SELECT id FROM events
            WHERE id NOT IN {EXCLUDED_EVENT_IDS_SQL}
              AND date_ts >= ? AND date_ts < ?
              AND home_team_id = ? AND away_team_id = ?
            LIMIT 1
        """, (start_ts, end_ts, home_team["sofascore_id"], away_team["sofascore_id"])).fetchone()
    else:
        conn.close()
        return jsonify({"error": "event_id or (date+home_slug+away_slug) required"}), 400

    if not ev:
        conn.close()
        return jsonify({"ready": False, "reason": "event_not_found"}), 404

    eid = ev["id"]

    # 평균 포지션 + 라인업 join (한글이름·등번호·포지션 라벨)
    pos_rows = cur.execute("""
        SELECT ap.player_id, ap.is_home, ap.is_substitute, ap.x, ap.y,
               COALESCE(p.name_ko, ml.player_name, p.name) AS name,
               ml.shirt_number, ml.position,
               COALESCE(ml.is_starter, 0) AS is_starter
        FROM match_avg_positions ap
        LEFT JOIN match_lineups ml ON ml.event_id=ap.event_id AND ml.player_id=ap.player_id
        LEFT JOIN players p ON p.id=ap.player_id
        WHERE ap.event_id = ?
        ORDER BY ap.is_home DESC, ml.is_starter DESC, ml.slot_order
    """, (eid,)).fetchall()

    # 슛맵
    shot_rows = cur.execute("""
        SELECT s.shot_id, s.player_id, s.is_home, s.x, s.y, s.target_x, s.target_y,
               s.shot_type, s.body_part, s.situation, s.outcome, s.xg, s.time_min,
               COALESCE(p.name_ko, p.name) AS name
        FROM match_shotmap s
        LEFT JOIN players p ON p.id=s.player_id
        WHERE s.event_id = ?
        ORDER BY s.time_min, s.shot_id
    """, (eid,)).fetchall()

    # 교체 — SofaScore /incidents의 substitution event 직접 사용 (정확).
    # sub_events 테이블이 비어있는 옛 매치는 mins 추정 fallback.
    sub_events_check = cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='sub_events'"
    ).fetchone()
    real_subs = []
    if sub_events_check:
        real_subs = cur.execute("""
            SELECT se.is_home, se.minute, se.added_time,
                   se.player_in_id,  COALESCE(p_in.name_ko,  se.player_in_name,  p_in.name)  AS in_name,
                   ml_in.shirt_number  AS in_shirt,  ml_in.position  AS in_pos,
                   se.player_out_id, COALESCE(p_out.name_ko, se.player_out_name, p_out.name) AS out_name,
                   ml_out.shirt_number AS out_shirt, ml_out.position AS out_pos
            FROM sub_events se
            LEFT JOIN players p_in  ON p_in.id  = se.player_in_id
            LEFT JOIN players p_out ON p_out.id = se.player_out_id
            LEFT JOIN match_lineups ml_in
                ON ml_in.event_id  = se.event_id AND ml_in.player_id  = se.player_in_id
            LEFT JOIN match_lineups ml_out
                ON ml_out.event_id = se.event_id AND ml_out.player_id = se.player_out_id
            WHERE se.event_id = ?
            ORDER BY se.minute, se.added_time
        """, (eid,)).fetchall()

    if real_subs:
        # SofaScore 직접 데이터 사용 — OUT/IN/시각 정확
        subs = []
        for r in real_subs:
            minute = int(r["minute"] or 0)
            subs.append({
                "is_home": int(r["is_home"] or 0),
                "minute":  minute,
                "out": {
                    "player_id": r["player_out_id"],
                    "name":      r["out_name"] or "",
                    "shirt":     r["out_shirt"],
                    "position":  r["out_pos"],
                    "mins":      minute,
                } if r["player_out_id"] else None,
                "in": {
                    "player_id": r["player_in_id"],
                    "name":      r["in_name"] or "",
                    "shirt":     r["in_shirt"],
                    "position":  r["in_pos"],
                    "mins":      max(0, 90 - minute),
                } if r["player_in_id"] else None,
            })
        subs.sort(key=lambda s: (s["minute"], -s["is_home"]))
    else:
        # Fallback — sub_events 미수집 매치는 mps mins 추정 페어 매칭
        sub_rows = cur.execute("""
            SELECT ml.player_id, ml.is_home,
                   COALESCE(mps.minutes_played, 0) AS minutes_played,
                   COALESCE(p.name_ko, ml.player_name, p.name) AS name,
                   ml.shirt_number, ml.position, ml.is_starter
            FROM match_lineups ml
            LEFT JOIN match_player_stats mps ON mps.event_id=ml.event_id AND mps.player_id=ml.player_id
            LEFT JOIN players p ON p.id=ml.player_id
            WHERE ml.event_id = ?
        """, (eid,)).fetchall()

        from collections import defaultdict
        side_groups = defaultdict(lambda: {"out": [], "in": []})
        for r in sub_rows:
            mins = r["minutes_played"] or 0
            info = {
                "mins": mins,
                "player_id": r["player_id"],
                "name": r["name"] or "",
                "shirt": r["shirt_number"],
                "position": r["position"],
            }
            if r["is_starter"] and 0 < mins < 90:
                side_groups[r["is_home"]]["out"].append(info)
            elif not r["is_starter"] and mins > 0:
                side_groups[r["is_home"]]["in"].append(info)

        subs = []
        for is_home, grp in side_groups.items():
            outs = sorted(grp["out"], key=lambda x: -x["mins"])
            ins  = sorted(grp["in"],  key=lambda x:  x["mins"])
            n = max(len(outs), len(ins))
            for k in range(n):
                o = outs[k] if k < len(outs) else None
                i = ins[k]  if k < len(ins)  else None
                if o:
                    minute = max(1, o["mins"])
                elif i:
                    minute = max(1, 90 - i["mins"])
                else:
                    minute = 0
                subs.append({
                    "is_home": int(is_home),
                    "minute":  int(minute),
                    "out":     o,
                    "in":      i,
                })

        subs.sort(key=lambda s: (s["minute"], -s["is_home"]))

    conn.close()

    # SofaScore shotmap 원본 좌표는 "공격 골 = x=0" (avg_positions과 반대).
    # 여기서 x = 100 - x 로 정규화해 avg_positions("자기 골 = x=0")과 통일.
    shots_normalized = []
    for s in shot_rows:
        d = dict(s)
        if d.get("x") is not None:
            d["x"] = round(100.0 - float(d["x"]), 2)
        shots_normalized.append(d)

    return jsonify({
        "ready":         True,
        "event_id":      eid,
        "avg_positions": [dict(r) for r in pos_rows],
        "shots":         shots_normalized,
        "subs":          subs,
    })


def _recap_table(rows):
    """(home, away, hs, as) 리스트 → {team: {rank, pts, played}} (승점→득실→다득점)."""
    st = {}
    for h, a, hs, as_ in rows:
        for t, gf, ga in ((h, hs, as_), (a, as_, hs)):
            s = st.setdefault(t, {"pts": 0, "gd": 0, "gf": 0, "played": 0})
            s["pts"] += 3 if gf > ga else 1 if gf == ga else 0
            s["gd"] += gf - ga; s["gf"] += gf; s["played"] += 1
    order = sorted(st, key=lambda k: (st[k]["pts"], st[k]["gd"], st[k]["gf"]), reverse=True)
    return {t: {"rank": i + 1, "pts": st[t]["pts"], "played": st[t]["played"]} for i, t in enumerate(order)}


def _recap_streak(results):
    """팀 시점 결과 리스트('W'/'D'/'L', 마지막이 이번 경기) → (연승, 무패, 연패, 직전 연패 후 탈출 길이)."""
    def trail(pred):
        n = 0
        for r in reversed(results):
            if not pred(r):
                break
            n += 1
        return n
    wins, unbeaten, losses = trail(lambda r: r == "W"), trail(lambda r: r != "L"), trail(lambda r: r == "L")
    escaped = 0
    if results and results[-1] != "L":
        prev = results[:-1]
        n = 0
        for r in reversed(prev):
            if r != "L":
                break
            n += 1
        escaped = n
    return wins, unbeaten, losses, escaped


_JOSA = ("은는", "이가", "을를")


def _j(word, kind):
    """한국어 조사 선택 — 받침이 있으면 앞, 없으면 뒤 (kind: 0=은/는 1=이/가 2=을/를). 한글이 아니면 받침 없음으로 본다.
    f-string 안에서 따옴표 중첩을 피하려고(운영 Python 3.11) 종류를 숫자로 받는다."""
    w = str(word)
    last = w[-1] if w else ""
    has = "가" <= last <= "힣" and (ord(last) - 0xAC00) % 28 != 0
    return w + (_JOSA[kind][0] if has else _JOSA[kind][1])


def _recap_stories(c):
    """경기 후 요약의 '이야기 후보' 풀 — 각 후보는 놀라움 점수(score)·종류(kind)·문장(text)·헤드라인 후보(heads)를 가진다.
    고정 템플릿('A, B에 N-M 승리') 대신, 이 경기에서 실제로 드문 사실을 점수로 골라 헤드라인과 핵심 포인트로 쓴다.
    입력 c: nm, hs, as_, goals, goals_complete, reds, stats, xg, table, games(side)→[(gf,ga)…이 경기 포함], eid
    모든 문장은 근거 수치를 포함하고, 근거가 없으면 후보를 만들지 않는다(추측 금지)."""
    nm, hs, as_, goals, complete = c["nm"], c["hs"], c["as_"], c["goals"], c["goals_complete"]
    out = []

    def add(score, kind, text, heads=None):
        out.append({"score": score, "kind": kind, "text": text, "heads": heads or []})

    def other(s):
        return "away" if s == "home" else "home"

    sc = {"home": hs, "away": as_}
    res = "draw" if hs == as_ else ("home" if hs > as_ else "away")
    stat = {s["key"]: s for s in c["stats"]}

    # ── 득점 흐름 기반 ──
    if complete and goals:
        a = b = 0
        lead_max = {"home": 0, "away": 0}      # 팀별 최대 리드(앞섰던 골 차)
        deficit_max = {"home": 0, "away": 0}   # 팀별 최대 열세
        turn = None                            # 역전 골
        for g in goals:
            a += g["side"] == "home"; b += g["side"] == "away"
            d = a - b
            lead_max["home"] = max(lead_max["home"], d); lead_max["away"] = max(lead_max["away"], -d)
            deficit_max["home"] = max(deficit_max["home"], -d); deficit_max["away"] = max(deficit_max["away"], d)
        if res != "draw":
            w, l = res, other(res)
            wg, lg = sc[w], sc[l]
            if deficit_max[w] >= 1:
                # 결과를 뒤집은 골(처음으로 승자가 앞선 골)
                aa = bb = 0
                for g in goals:
                    aa += g["side"] == "home"; bb += g["side"] == "away"
                    if (aa > bb and w == "home") or (bb > aa and w == "away"):
                        turn = g; break
                who = (turn["player"] or nm[w]) if turn else nm[w]
                when = f"{turn['minute']}'" if turn else ""
                sev = deficit_max[w]
                add(88 + 4 * min(sev, 2), "comeback",
                    f"{_j(nm[w], 0)} 한때 {sev}골 뒤졌지만 {when} {who}의 골로 앞서 나가 {wg}-{lg}로 이겼다.",
                    [f"{nm[w]}, {sev}골 열세 뒤집고 {wg}-{lg} 역전승",
                     f"{nm[l]} 웃지 못했다 — {_j(nm[w], 1)} {sev}골 차를 따라잡아 뒤집었다",
                     f"{when} {who}, 승부를 뒤집었다 ({nm[w]} {wg}-{lg} {nm[l]})"])
        # 리드를 지키지 못함 (2골 이상 앞서다 비기거나 짐)
        for s in ("home", "away"):
            if lead_max[s] >= 2 and res != s:
                tail = "비겼다" if res == "draw" else "졌다"
                add(86, "blown_lead",
                    f"{_j(nm[s], 0)} 최대 {lead_max[s]}골 앞섰지만 {hs}-{as_}로 {tail}.",
                    [f"{nm[s]}, {lead_max[s]}골 리드를 지키지 못했다 ({hs}-{as_})",
                     f"{lead_max[s]}골 앞서다 {tail} — {nm[s]}의 아쉬운 {hs}-{as_}"])
        # 막판 득점
        last = goals[-1]
        lm = last["minute"] + (last["added"] or 0)
        if lm >= 88:
            decisive = (res != "draw" and last["side"] == res and abs(hs - as_) == 1)
            equal = (res == "draw" and hs > 0)      # 마지막 골이 나온 뒤 동점이면, 그 골이 동점골
            who = last["player"] or nm[last["side"]]
            if decisive and any(p["kind"] == "comeback" for p in out):
                pass
            elif decisive:
                add(80, "late_winner", f"종료 직전 {last['minute']}'{'+' + str(last['added']) if last['added'] else ''} {who}의 골이 승부를 갈랐다.",
                    [f"{last['minute']}' {who}, 막판에 {_j(nm[last['side']], 2)} 승리로 이끌었다",
                     f"{nm[last['side']]} {hs}-{as_}, 종료 직전 {who}의 한 방"])
            elif equal:
                add(72, "late_equalizer", f"{last['minute']}' {who}의 동점골로 {_j(nm[last['side']], 1)} 승점 1점을 건졌다.",
                    [f"{last['minute']}' {who}의 극적 동점골 ({nm['home']} {hs}-{as_} {nm['away']})"])
        # 초반 폭풍: 한 팀이 전반 20분 안에 2골 이상
        for s in ("home", "away"):
            early = [g for g in goals if g["side"] == s and g["minute"] <= 20 and not g["own_goal"]]
            if len(early) >= 2:
                add(62, "blitz", f"{_j(nm[s], 0)} 경기 시작 {early[1]['minute']}분 만에 {len(early)}골을 몰아쳤다.",
                    [f"{nm[s]}, 시작 {early[1]['minute']}분 만에 {len(early)}골 — 초반 폭풍"])
        # 단시간 연속골
        for s in ("home", "away"):
            ms = [g["minute"] for g in goals if g["side"] == s]
            for i in range(len(ms) - 1):
                if 0 <= ms[i + 1] - ms[i] <= 5 and ms[i + 1] > 20:
                    add(58, "quick_brace", f"{_j(nm[s], 0)} {ms[i]}'~{ms[i + 1]}' 사이 {ms[i + 1] - ms[i]}분 만에 연속골을 넣었다.")
                    break
        # 후반에만 골이 나온 경기
        if len(goals) >= 3 and all(g["minute"] > 45 for g in goals):
            add(50, "second_half", f"{len(goals)}골이 모두 후반에 터진 경기였다.")

    # ── 퇴장 ──
    for r in c["reds"]:
        if r["minute"] <= 75:
            s = r["side"]
            n_after = max(0, 90 - r["minute"])
            if res == s:
                add(90, "ten_men_win", f"{_j(nm[s], 0)} {r['minute']}' 퇴장 이후 약 {n_after}분을 10명으로 버텨 이겼다.",
                    [f"{nm[s]}, 10명으로 {hs if s == 'home' else as_}-{as_ if s == 'home' else hs} 승리 ({r['minute']}' 퇴장 악재)"])
            elif res == "draw":
                add(74, "ten_men_draw", f"{_j(nm[s], 0)} {r['minute']}' 퇴장에도 승점 1점을 지켰다.")
            elif res == other(s) and r["minute"] <= 45:
                add(56, "early_red", f"{_j(nm[s], 0)} 전반 {r['minute']}' 퇴장으로 경기가 크게 기울었다.")

    # ── 지배했는데 못 이김 / 효율의 승리 (슈팅·xG 근거) ──
    if "shots" in stat:
        sh, sa = stat["shots"]["home"], stat["shots"]["away"]
        xg_h, xg_a = c["xg"]
        for s, shs, sho, xs, xo in (("home", sh, sa, xg_h, xg_a), ("away", sa, sh, xg_a, xg_h)):
            dom = (shs - sho >= 8) or (xs and xo is not None and xs - xo >= 1.0)
            if dom and res != s:
                tail = "비겼다" if res == "draw" else "졌다"
                ev_txt = f"슈팅 {shs}-{sho}" + (f", xG {xs:.1f}-{xo:.1f}" if xs and xo is not None else "")
                add(76, "dominated", f"{_j(nm[s], 0)} {ev_txt}로 앞서고도 {tail}.",
                    [f"{ev_txt}… 그래도 {_j(nm[s], 0)} {tail} ({hs}-{as_})",
                     f"지배하고도 {tail} — {nm[s]}의 결정력 숙제"])
            lean = (shs < sho) and res == s
            if lean and sho - shs >= 6:
                add(70, "efficient", f"{_j(nm[s], 0)} 슈팅 {shs}개로 {sc[s]}골을 넣어 상대({sho}개)를 이겼다.",
                    [f"슈팅 {shs}-{sho}로 밀리고도 {nm[s]} 승리 — 효율의 승리"])

    # ── 순위·흐름 맥락 ──
    t = c["table"]
    n_teams = t.get("teams") or 0
    for s in ("home", "away"):
        b = (t.get(s) or {}).get("before")
        o = (t.get(other(s)) or {}).get("before")
        if b and o and b["played"] >= 8:
            if res == s and b["rank"] - o["rank"] >= 6:
                add(78, "giant_killing", f"{b['rank']}위 {_j(nm[s], 1)} {o['rank']}위 {_j(nm[other(s)], 2)} 잡았다.",
                    [f"{b['rank']}위 {nm[s]}, {o['rank']}위 {_j(nm[other(s)], 2)} 꺾는 이변"])
    hb, ab = (t.get("home") or {}).get("before"), (t.get("away") or {}).get("before")
    if hb and ab and n_teams >= 8 and hb["played"] >= 8:
        if hb["rank"] <= 3 and ab["rank"] <= 3:
            add(64, "top_clash", f"선두권 맞대결 — {hb['rank']}위 {nm['home']} 대 {ab['rank']}위 {nm['away']}.")
        elif hb["rank"] > n_teams - 3 and ab["rank"] > n_teams - 3:
            add(64, "bottom_clash", f"강등권 직접 대결 — {hb['rank']}위 {nm['home']} 대 {ab['rank']}위 {nm['away']}.")

    # ── 팀 흐름: 연속 기록 끊기·득점 가뭄·무실점 ──
    def trail(vals, pred):
        n = 0
        for v in reversed(vals):
            if not pred(v):
                break
            n += 1
        return n

    for s in ("home", "away"):
        g_all = c["games"](s)
        prev = g_all[:-1]
        if not prev:
            continue
        opp = other(s)
        gf_now, ga_now = g_all[-1]
        # 상대의 연승·무패를 끊음
        og = c["games"](opp)[:-1]
        if og and res == s:
            wins = trail(og, lambda x: x[0] > x[1])
            unb = trail(og, lambda x: x[0] >= x[1])
            if wins >= 4:
                add(72, "streak_end", f"{_j(nm[s], 1)} {nm[opp]}의 {wins}연승을 끊었다.",
                    [f"{nm[opp]}의 {wins}연승, {_j(nm[s], 1)} 끊었다"])
            elif unb >= 7:
                add(70, "streak_end", f"{_j(nm[s], 1)} {nm[opp]}의 {unb}경기 무패를 끊었다.",
                    [f"{nm[opp]}의 {unb}경기 무패 행진, {_j(nm[s], 1)} 멈췄다"])
        # 득점 가뭄 탈출
        drought = trail(prev, lambda x: x[0] == 0)
        if drought >= 2 and gf_now >= 1:
            add(55 + min(drought, 4) * 2, "drought_end", f"{_j(nm[s], 0)} {drought}경기 무득점 끝에 이 경기에서 {gf_now}골을 넣었다.")
        # 연속 무실점
        cs = trail(g_all, lambda x: x[1] == 0)
        if cs >= 3:
            add(60 + min(cs, 5), "clean_sheet", f"{_j(nm[s], 0)} {cs}경기 연속 무실점을 이어 갔다.",
                [f"{nm[s]}, {cs}경기 연속 무실점 철벽"])
        # 연속 실점 / 수비 불안
        leak = trail(g_all, lambda x: x[1] >= 2)
        if leak >= 3:
            add(52, "leaky", f"{_j(nm[s], 0)} {leak}경기 연속 2실점 이상을 허용했다.")

    # ── 경기 성격 ──
    tot = hs + as_
    if tot >= 6:
        add(58, "goalfest", f"합계 {tot}골의 난타전이었다 ({hs}-{as_}).", [f"{tot}골 쏟아진 난타전 — {nm['home']} {hs}-{as_} {nm['away']}"])
    elif tot == 0 and "shots" in stat:
        sh, sa = stat["shots"]["home"], stat["shots"]["away"]
        add(40, "scoreless", f"슈팅 {sh}-{_j(sa, 1)} 오갔지만 골은 나오지 않았다.", [f"{nm['home']}·{nm['away']}, 슈팅 {sh}-{sa}에도 0-0"])
    return out


@app.route("/api/match-recap")
@cached_response(ttl=3600)
def match_recap():
    """경기 후 요약 카드(팬용) — 헤드라인·득점 타임라인·MVP·핵심 스탯·순위 변동·연승 스토리.
    규칙 기반(근거 수치 포함). 골 기록이 최종 스코어와 다르면 타임라인 기반 문구는 생략한다."""
    event_id = request.args.get("event_id", "").strip()
    date_str = request.args.get("date", "").strip()
    home_slug = request.args.get("home_slug", "").strip()
    away_slug = request.args.get("away_slug", "").strip()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    try:
        if event_id:
            if not event_id.isdigit():
                return jsonify({"error": "event_id must be int"}), 400
            if int(event_id) in EXCLUDED_EVENT_IDS:
                return jsonify({"ready": False, "reason": "excluded_event"}), 404
            ev = cur.execute("SELECT * FROM events WHERE id = ?", (int(event_id),)).fetchone()
        elif date_str and home_slug and away_slug:
            try:
                dt = datetime.strptime(date_str.replace(".", "-"), "%Y-%m-%d")
            except ValueError:
                return jsonify({"error": "invalid date"}), 400
            ht = next((t for t in TEAMS if t["id"] == home_slug), None)
            at = next((t for t in TEAMS if t["id"] == away_slug), None)
            if not ht or not at:
                return jsonify({"error": "unknown team slug"}), 400
            ev = cur.execute(f"""
                SELECT * FROM events WHERE id NOT IN {EXCLUDED_EVENT_IDS_SQL}
                  AND date_ts >= ? AND date_ts < ? AND home_team_id = ? AND away_team_id = ? LIMIT 1
            """, (int(dt.timestamp()), int(dt.timestamp()) + 86400, ht["sofascore_id"], at["sofascore_id"])).fetchone()
        else:
            return jsonify({"error": "event_id or (date+home_slug+away_slug) required"}), 400
        if not ev or ev["home_score"] is None or ev["away_score"] is None:
            return jsonify({"ready": False, "reason": "not_finished"}), 404

        eid, ts, tid = ev["id"], ev["date_ts"], ev["tournament_id"]
        hs, as_ = int(ev["home_score"]), int(ev["away_score"])
        by_ss = {t["sofascore_id"]: t for t in TEAMS}
        th, ta = by_ss.get(ev["home_team_id"]), by_ss.get(ev["away_team_id"])
        if not th or not ta:
            return jsonify({"ready": False, "reason": "unknown_team"}), 404
        nm = {"home": th.get("short", th["name"]), "away": ta.get("short", ta["name"])}
        year = datetime.fromtimestamp(ts).year
        y_lo, y_hi = _year_range(str(year))

        # ── 득점 타임라인 (is_home = 득점이 인정된 쪽) ──
        grows = cur.execute("""
            SELECT g.minute, IFNULL(g.added_time, 0) AS added, g.is_home, g.is_own_goal, g.is_penalty,
                   COALESCE(p.name_ko, g.player_name) AS pname
            FROM goal_events g LEFT JOIN players p ON p.id = g.player_id
            WHERE g.event_id = ? ORDER BY g.minute, added, g.id
        """, (eid,)).fetchall()
        goals, rh, ra = [], 0, 0
        for g in grows:
            side = "home" if g["is_home"] else "away"
            rh += side == "home"; ra += side == "away"
            goals.append({"minute": g["minute"], "added": g["added"], "side": side, "player": g["pname"] or "",
                          "own_goal": bool(g["is_own_goal"]), "penalty": bool(g["is_penalty"]),
                          "score": f"{rh}-{ra}"})
        goals_complete = (rh == hs and ra == as_)

        reds = [{"minute": c["minute"], "side": "home" if c["is_home"] else "away", "player": c["pname"] or ""}
                for c in cur.execute("""SELECT c.minute, c.is_home, COALESCE(p.name_ko, c.player_name) AS pname
                    FROM card_events c LEFT JOIN players p ON p.id = c.player_id
                    WHERE c.event_id = ? AND c.card_type IN ('red','yellowRed') ORDER BY c.minute""", (eid,))]

        # ── 선수 기록: MVP(평점) + 팀 스탯 ──
        mps = cur.execute("""
            SELECT m.player_id, COALESCE(p.name_ko, m.player_name, p.name) AS pname, m.is_home, m.rating, m.goals, m.assists,
                   m.minutes_played, m.total_shots, m.shots_on_target, m.expected_goals, m.total_passes, m.accurate_passes,
                   m.tackles, m.fouls, m.yellow_cards
            FROM match_player_stats m LEFT JOIN players p ON p.id = m.player_id
            WHERE m.event_id = ?""", (eid,)).fetchall()
        rated = [r for r in mps if r["rating"] and (r["minutes_played"] or 0) >= 30]
        mom = None
        if rated:
            b = max(rated, key=lambda r: (r["rating"], r["goals"] or 0, r["assists"] or 0))
            mom = {"player_id": b["player_id"], "name": b["pname"] or "", "side": "home" if b["is_home"] else "away",
                   "team": nm["home" if b["is_home"] else "away"], "rating": round(b["rating"], 1),
                   "goals": b["goals"] or 0, "assists": b["assists"] or 0}
        def agg(side_home, col):
            return sum((r[col] or 0) for r in mps if bool(r["is_home"]) == side_home)
        stats = []
        # 한쪽 팀 기록이 없으면(선수 기록 9명 미만) 0으로 보여 오해를 부르므로 스탯 비교 자체를 생략
        both_sides = all(sum(1 for r in mps if bool(r["is_home"]) == sh and (r["minutes_played"] or 0) > 0) >= 9
                         for sh in (True, False))
        if mps and both_sides:
            for key, label, col in (("shots", "슈팅", "total_shots"), ("sot", "유효슈팅", "shots_on_target"),
                                    ("xg", "xG", "expected_goals"), ("tackles", "태클", "tackles"),
                                    ("fouls", "파울", "fouls"), ("yellow", "경고", "yellow_cards")):
                a, b2 = agg(True, col), agg(False, col)
                if a or b2:
                    stats.append({"key": key, "label": label, "home": round(a, 2) if key == "xg" else int(a),
                                  "away": round(b2, 2) if key == "xg" else int(b2)})
            ph, pa = agg(True, "total_passes"), agg(False, "total_passes")
            if ph and pa:
                stats.insert(3, {"key": "pass_acc", "label": "패스 성공률(%)",
                                 "home": round(agg(True, "accurate_passes") / ph * 100), "away": round(agg(False, "accurate_passes") / pa * 100)})
        xg_h = next((s["home"] for s in stats if s["key"] == "xg"), 0)
        xg_a = next((s["away"] for s in stats if s["key"] == "xg"), 0)

        # ── 순위 변동 (같은 리그·시즌, 이 경기 전/후) ──
        base = cur.execute("""SELECT id, date_ts, home_team_id, away_team_id, home_score, away_score FROM events
            WHERE tournament_id = ? AND home_score IS NOT NULL AND away_score IS NOT NULL
              AND date_ts >= ? AND date_ts < ?""", (tid, y_lo, y_hi)).fetchall()
        before_rows = [(r["home_team_id"], r["away_team_id"], r["home_score"], r["away_score"]) for r in base
                       if r["id"] != eid and (r["date_ts"] < ts or (r["date_ts"] == ts and r["id"] < eid))]
        after_rows = before_rows + [(ev["home_team_id"], ev["away_team_id"], hs, as_)]
        tb, ta_ = _recap_table(before_rows), _recap_table(after_rows)
        def tbl(ss):
            b0, a0 = tb.get(ss), ta_.get(ss)
            return {"before": b0, "after": a0, "moved": (b0["rank"] - a0["rank"]) if b0 and a0 else None}
        table = {"home": tbl(ev["home_team_id"]), "away": tbl(ev["away_team_id"]), "teams": len(ta_)}

        # ── 연승·무패·연패 스토리 ──
        def seq(ss):
            """팀의 시즌 결과를 시간순으로 이 경기까지 (base에 이 경기가 포함됨)."""
            out = []
            for r in sorted(base, key=lambda x: (x["date_ts"], x["id"])):
                if r["date_ts"] > ts or (r["date_ts"] == ts and r["id"] > eid):
                    continue
                if ss not in (r["home_team_id"], r["away_team_id"]):
                    continue
                gf, ga = (r["home_score"], r["away_score"]) if r["home_team_id"] == ss else (r["away_score"], r["home_score"])
                out.append("W" if gf > ga else "D" if gf == ga else "L")
            return out
        badges = []
        for side, ss in (("home", ev["home_team_id"]), ("away", ev["away_team_id"])):
            w, u, l, esc = _recap_streak(seq(ss))
            if w >= 3:
                badges.append({"kind": "streak", "text": f"{nm[side]} {w}연승"})
            elif u >= 5:
                badges.append({"kind": "streak", "text": f"{nm[side]} {u}경기 무패"})
            if l >= 3:
                badges.append({"kind": "slump", "text": f"{nm[side]} {l}연패"})
            elif esc >= 3:
                badges.append({"kind": "streak", "text": f"{nm[side]} {esc}연패 탈출"})
            t = table[side]
            if t["before"] and t["after"] and t["after"]["rank"] == 1 and t["before"]["rank"] != 1:
                badges.append({"kind": "table", "text": f"{nm[side]} 선두 등극"})
            elif t["moved"] is not None and t["moved"] >= 3:
                badges.append({"kind": "table", "text": f"{nm[side]} {t['before']['rank']}위→{t['after']['rank']}위 도약"})
        # 멀티골 / 해트트릭
        per = {}
        for g in goals:
            if not g["own_goal"] and g["player"]:
                per[(g["side"], g["player"])] = per.get((g["side"], g["player"]), 0) + 1
        for (side, pl), n in per.items():
            if n >= 2:
                badges.append({"kind": "player", "text": f"{pl} {'해트트릭' if n >= 3 else '멀티골'}({n}골)"})
        for r in reds:
            if r["minute"] < 70:
                badges.append({"kind": "red", "text": f"{nm[r['side']]} {r['minute']}' 퇴장"})
        if xg_h and xg_a and hs != as_:
            w_side = "home" if hs > as_ else "away"
            wx, lx = (xg_h, xg_a) if w_side == "home" else (xg_a, xg_h)
            if lx - wx >= 0.5:
                badges.append({"kind": "xg", "text": f"xG {wx:.1f} vs {lx:.1f} — 효율의 승리"})

        # ── 헤드라인 (우선순위 규칙) ──
        headline = None
        if hs == as_:
            headline = f"{nm['home']}·{nm['away']} {hs}-{as_} 무승부" + (" — 양 팀 무득점" if hs == 0 else "")
            if goals_complete and goals and goals[-1]["minute"] + goals[-1]["added"] >= 85 and hs > 0:
                lg = goals[-1]
                headline = f"{nm['home']}·{nm['away']} {hs}-{as_} 무승부 — {lg['minute']}' {lg['player'] or nm[lg['side']]} 극적 동점"
        else:
            ws = "home" if hs > as_ else "away"
            ls = "away" if ws == "home" else "home"
            wg, lg_ = (hs, as_) if ws == "home" else (as_, hs)
            headline = f"{nm[ws]}, {nm[ls]}에 {wg}-{lg_} 승리"
            if goals_complete:
                trailed = False
                a = b = 0
                for g in goals:
                    a += g["side"] == ws; b += g["side"] == ls
                    if b > a:
                        trailed = True
                win_goals = [g for g in goals if g["side"] == ws]
                decider = win_goals[lg_] if len(win_goals) > lg_ else None   # 승리를 결정짓는 (패자 득점+1)번째 골
                if trailed:
                    headline = f"{nm[ws]}, {nm[ls]}에 {wg}-{lg_} 역전승"
                elif decider and decider["minute"] + decider["added"] >= 85 and wg - lg_ == 1:
                    headline = f"{nm[ws]} {wg}-{lg_} {nm[ls]} — {decider['minute']}' {decider['player'] or nm[ws]} 결승골"
                elif wg - lg_ >= 3:
                    headline = f"{nm[ws]}, {nm[ls]}에 {wg}-{lg_} 대승"
            elif wg - lg_ >= 3:
                headline = f"{nm[ws]}, {nm[ls]}에 {wg}-{lg_} 대승"
        # ── 이야기 후보 풀: 이 경기에서 실제로 드문 사실을 골라 헤드라인·핵심 포인트로 ──
        def games_of(side):
            ss = ev["home_team_id"] if side == "home" else ev["away_team_id"]
            out = []
            for r in sorted(base, key=lambda x: (x["date_ts"], x["id"])):
                if r["date_ts"] > ts or (r["date_ts"] == ts and r["id"] > eid):
                    continue
                if ss == r["home_team_id"]:
                    out.append((r["home_score"], r["away_score"]))
                elif ss == r["away_team_id"]:
                    out.append((r["away_score"], r["home_score"]))
            return out
        pool = sorted(_recap_stories({
            "nm": nm, "hs": hs, "as_": as_, "goals": goals, "goals_complete": goals_complete, "reds": reds,
            "stats": stats, "xg": (xg_h, xg_a), "table": table, "games": games_of, "eid": eid}),
            key=lambda p: -p["score"])
        head_c = next((p for p in pool if p["heads"] and p["score"] >= 70), None)
        if head_c:
            headline = head_c["heads"][eid % len(head_c["heads"])]
        else:
            # 특별한 사연이 없는 경기는 문장 틀만이라도 경기마다 달리한다(같은 문형 반복 방지)
            if hs == as_:
                alts = [f"{nm['home']} {hs}-{as_} {nm['away']}, 승점 1점씩", f"{nm['home']}·{nm['away']}, {hs}-{as_}로 승부를 가리지 못했다"]
                headline = alts[eid % len(alts)] if hs else f"{nm['home']}·{nm['away']} 0-0 — 양 팀 무득점"
            else:
                w_, l_ = ("home", "away") if hs > as_ else ("away", "home")
                wg_, lg2 = max(hs, as_), min(hs, as_)
                alts = [f"{nm[w_]}, {nm[l_]}에 {wg_}-{lg2} 승리", f"{nm[w_]} {wg_}-{lg2} {nm[l_]}", f"{nm[w_]} 승 — {nm[l_]} 상대 {wg_}-{lg2}"]
                headline = alts[eid % len(alts)]
        used = {id(head_c)} if head_c else set()
        insights, seen_kind = [], set()
        for p in pool:
            if id(p) in used or p["kind"] in seen_kind or p["score"] < 40:
                continue
            seen_kind.add(p["kind"])
            insights.append({"kind": p["kind"], "text": p["text"]})
            if len(insights) == 3:
                break
        if head_c and head_c["text"] and head_c["kind"] not in seen_kind:
            insights.insert(0, {"kind": head_c["kind"], "text": head_c["text"]})
            insights = insights[:3]
        kinds = {"streak": 0, "slump": 1, "table": 2, "player": 3, "red": 4, "xg": 5}
        badges.sort(key=lambda b: kinds.get(b["kind"], 9))

        return jsonify({
            "ready": True, "event_id": eid, "date_ts": ts, "round": ev["round"], "venue": ev["venue_name"],
            "league": "K1" if tid == 410 else "K2", "result": {"home": hs, "away": as_},
            "teams": {"home": {"id": th["id"], "name": th["name"], "short": nm["home"], "primary": th.get("primary")},
                      "away": {"id": ta["id"], "name": ta["name"], "short": nm["away"], "primary": ta.get("primary")}},
            "headline": headline, "insights": insights, "badges": badges[:6], "goals": goals, "goals_complete": goals_complete, "reds": reds,
            "mom": mom, "stats": stats, "table": table,
            "notes": ([] if goals_complete else
                      ["득점 상세 기록이 없어 타임라인 기반 요약은 생략했습니다."] if not goals and (hs + as_) > 0 else
                      ["득점 기록이 최종 스코어와 달라 타임라인 기반 요약은 생략했습니다."])
                     + (["평점 데이터가 없어 MVP를 표시하지 않습니다."] if not mom else [])
                     + (["한쪽 팀 선수 기록이 없어 스탯 비교를 생략했습니다."] if mps and not both_sides else []),
        })
    finally:
        conn.close()


@app.route("/api/match-retrospective")
@cached_response(ttl=3600)
def match_retrospective():
    """finished 매치 사후 분석 — 실제 결과 + xG/세트피스/PK/자책골/레드카드.
    프론트가 prediction 응답과 비교해 적중·실패 핀인을 생성한다.
    """
    event_id = request.args.get("event_id", "").strip()
    date_str = request.args.get("date", "").strip()
    home_slug = request.args.get("home_slug", "").strip()
    away_slug = request.args.get("away_slug", "").strip()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    ev = None
    if event_id:
        try:
            event_id = int(event_id)
        except ValueError:
            conn.close()
            return jsonify({"error": "event_id must be int"}), 400
        if event_id in EXCLUDED_EVENT_IDS:
            conn.close()
            return jsonify({"ready": False, "reason": "excluded_event", "event_id": event_id}), 404
        ev = cur.execute("""
            SELECT id, home_score, away_score FROM events WHERE id = ?
        """, (event_id,)).fetchone()
    elif date_str and home_slug and away_slug:
        dt_str = date_str.replace(".", "-")
        try:
            dt = datetime.strptime(dt_str, "%Y-%m-%d")
        except ValueError:
            conn.close()
            return jsonify({"error": "invalid date"}), 400
        start_ts, end_ts = int(dt.timestamp()), int(dt.timestamp()) + 86400
        home_team = next((t for t in TEAMS if t["id"] == home_slug), None)
        away_team = next((t for t in TEAMS if t["id"] == away_slug), None)
        if not home_team or not away_team:
            conn.close()
            return jsonify({"error": "unknown team slug"}), 400
        ev = cur.execute(f"""
            SELECT id, home_score, away_score FROM events
            WHERE id NOT IN {EXCLUDED_EVENT_IDS_SQL}
              AND date_ts >= ? AND date_ts < ?
              AND home_team_id = ? AND away_team_id = ?
            LIMIT 1
        """, (start_ts, end_ts, home_team["sofascore_id"], away_team["sofascore_id"])).fetchone()
    else:
        conn.close()
        return jsonify({"error": "event_id or (date+home_slug+away_slug) required"}), 400

    if not ev or ev["home_score"] is None or ev["away_score"] is None:
        conn.close()
        return jsonify({"ready": False, "reason": "not_finished"}), 404

    eid = ev["id"]

    # xG sum (shotmap 기반, K1/K2 공통)
    xg_row = cur.execute("""
        SELECT
            ROUND(SUM(CASE WHEN is_home=1 THEN COALESCE(xg,0) ELSE 0 END), 2) AS xg_home,
            ROUND(SUM(CASE WHEN is_home=0 THEN COALESCE(xg,0) ELSE 0 END), 2) AS xg_away,
            SUM(CASE WHEN is_home=1 THEN 1 ELSE 0 END) AS shots_home,
            SUM(CASE WHEN is_home=0 THEN 1 ELSE 0 END) AS shots_away,
            SUM(CASE WHEN is_home=1 AND shot_type='goal' THEN 1 ELSE 0 END) AS goals_home_shotmap,
            SUM(CASE WHEN is_home=0 AND shot_type='goal' THEN 1 ELSE 0 END) AS goals_away_shotmap
        FROM match_shotmap WHERE event_id = ?
    """, (eid,)).fetchone()

    # 골 incidents
    g_row = cur.execute("""
        SELECT
            SUM(CASE WHEN is_home=1 AND goal_type='fromSetPiece' THEN 1 ELSE 0 END) AS sp_home,
            SUM(CASE WHEN is_home=0 AND goal_type='fromSetPiece' THEN 1 ELSE 0 END) AS sp_away,
            SUM(CASE WHEN is_home=1 AND goal_type='penalty' THEN 1 ELSE 0 END) AS pk_home,
            SUM(CASE WHEN is_home=0 AND goal_type='penalty' THEN 1 ELSE 0 END) AS pk_away,
            SUM(CASE WHEN is_home=1 AND is_own_goal=1 THEN 1 ELSE 0 END) AS og_home,
            SUM(CASE WHEN is_home=0 AND is_own_goal=1 THEN 1 ELSE 0 END) AS og_away
        FROM goal_events WHERE event_id = ?
    """, (eid,)).fetchone()

    # 레드카드 (조기 퇴장이 매치 흐름에 영향)
    rc_row = cur.execute("""
        SELECT
            SUM(CASE WHEN is_home=1 AND card_type IN ('red','yellowRed') THEN 1 ELSE 0 END) AS rc_home,
            SUM(CASE WHEN is_home=0 AND card_type IN ('red','yellowRed') THEN 1 ELSE 0 END) AS rc_away,
            MIN(CASE WHEN card_type IN ('red','yellowRed') THEN minute END) AS earliest_min
        FROM card_events WHERE event_id = ?
    """, (eid,)).fetchone()

    conn.close()

    return jsonify({
        "ready": True,
        "event_id": eid,
        "result": {"home": ev["home_score"], "away": ev["away_score"]},
        "xg": {
            "home": xg_row["xg_home"] or 0,
            "away": xg_row["xg_away"] or 0,
            "shots_home": xg_row["shots_home"] or 0,
            "shots_away": xg_row["shots_away"] or 0,
        },
        "setpiece": {"home": g_row["sp_home"] or 0, "away": g_row["sp_away"] or 0},
        "penalty":  {"home": g_row["pk_home"] or 0, "away": g_row["pk_away"] or 0},
        "owngoal":  {"home": g_row["og_home"] or 0, "away": g_row["og_away"] or 0},
        "redcard":  {
            "home": rc_row["rc_home"] or 0,
            "away": rc_row["rc_away"] or 0,
            "earliest_min": rc_row["earliest_min"],
        },
    })


# 운영 crontab 일정 (weekday 0=월, hour KST) — 서버 `crontab -l` 과 맞춰 둘 것.
#   월 05:00 update_data.py --days 14 (전체) / 화 05:00 update_data.py --official-only (공식 API 미공개분)
_CRON_UPDATE_SLOTS = ((0, 5, "full"), (1, 5, "official"))
_UPDATE_STATUS_FILE = os.path.join(BASE_DIR, ".update_status.json")
# update_data.py STEP 번호 → 배지 툴팁용 이름 (사용자에게 STEP 번호 대신 노출)
_STEP_LABELS = {3: "라인업", 4: "K1 선수 경기 스탯", 5: "K2 선수 경기 스탯", 6: "히트맵", 7: "K1 득점·카드", 8: "K2 득점·카드",
                9: "경기장", 10: "날씨", 11: "선수 정보", 12: "포털 선수 명단", 13: "선수 신체정보", 14: "평균 위치·슈팅맵",
                15: "포메이션", 16: "포털 라인업", 17: "라운드", 18: "세부 포지션", 19: "선수 소속 정규화", 20: "수집 감사",
                21: "공식 득점·카드·교체", 22: "패스 네트워크", 23: "라인업 복원", 24: "공식 히트맵", 25: "PK 보정",
                26: "PO 분리", 27: "공식 선수 기록", 28: "선수 ID 매핑", 29: "경기 ID 재생성 교정"}


def _next_cron_run(now=None):
    now = now or datetime.now(_KST)
    best = None
    for wd, hr, _mode in _CRON_UPDATE_SLOTS:
        t = (now + timedelta(days=(wd - now.weekday()) % 7)).replace(hour=hr, minute=0, second=0, microsecond=0)
        if t <= now:
            t += timedelta(days=7)
        best = t if best is None or t < best else best
    return best.strftime("%Y-%m-%d %H:%M KST")


@app.route("/api/update-status")
def get_update_status():
    """헤더 신선도 배지용. 내장 스케줄러가 돌았으면 그 상태를, 아니면(운영 = crontab 구동)
    update_data.py 가 남긴 상태 파일과 crontab 일정으로 응답한다."""
    if _UPDATE_STATUS["last_run"] or _UPDATE_STATUS["running"]:
        return jsonify(_UPDATE_STATUS)
    out = {"added": 0, "last_msg": "", "last_result": None, "last_run": None, "running": False,
           "next_run": _next_cron_run(), "source": "cron"}
    try:
        with open(_UPDATE_STATUS_FILE, encoding="utf-8") as f:
            st = json.load(f)
        if isinstance(st, dict) and isinstance(st.get("last_run"), str):
            out["last_run"] = st["last_run"][:32]
            res = st.get("last_result")
            out["last_result"] = res if res in ("success", "partial", "error") else None
            unc = [int(n) for n in (st.get("uncovered") or []) if isinstance(n, int)]
            if out["last_result"] == "partial" and unc:
                out["last_msg"] = "·".join(_STEP_LABELS.get(n, f"STEP {n}") for n in unc) + " 수집 실패"
            elif out["last_result"] == "error":
                out["last_msg"] = "기본 경기 결과 갱신 실패"
    except (OSError, ValueError):
        pass
    return jsonify(out)


@app.route("/api/cache-invalidate")
def cache_invalidate():
    """API 인메모리 캐시 강제 무효화 + 백그라운드 워밍업 재실행.
    update_data.py 종료 후 신규 매치 반영 위해 호출.
    허용 경로: ① 127.x 직접 호출 + X-Forwarded-For 없음(로컬 프로세스)
              ② UPDATE_SECRET 인증 통과 (X-Update-Secret 헤더만 — 주소에 넣으면 접속 기록에 남음)
    nginx 경유 요청은 X-Forwarded-For가 주입되므로 ①로 우회 불가 (P7).
    """
    from flask import request as _req
    remote = _req.remote_addr or ""
    forwarded_for = _req.headers.get("X-Forwarded-For", "")
    is_local = (remote.startswith("127.") or remote == "::1") and not forwarded_for

    if not is_local:
        import hmac
        secret = os.environ.get("UPDATE_SECRET")
        token = _req.headers.get("X-Update-Secret", "")
        if not secret or not token or not hmac.compare_digest(token.encode("utf-8"), secret.encode("utf-8")):
            return ("forbidden", 403)

    n = len(_API_CACHE)
    invalidate_api_cache()
    threading.Thread(target=_warm_cache, daemon=True).start()
    return jsonify({"ok": True, "cleared": n, "rewarming": True})


@app.route("/api/trigger-update", methods=["POST"])
def trigger_update():
    # fail-closed: UPDATE_SECRET 미설정이면 엔드포인트 자체를 비활성화 (P7 권고)
    secret = os.environ.get("UPDATE_SECRET")
    if not secret:
        return jsonify({"ok": False, "msg": "서비스 비활성화 (관리자 설정 필요)"}), 503
    token = request.headers.get("X-Update-Secret", "")
    # 상수 시간 비교로 타이밍 공격 방지
    import hmac
    if not hmac.compare_digest(token.encode("utf-8"), secret.encode("utf-8")):
        return jsonify({"ok": False, "msg": "인증 실패"}), 403
    if _UPDATE_STATUS["running"]:
        return jsonify({"ok": False, "msg": "이미 실행 중입니다"})
    t = threading.Thread(target=_run_update_pipeline, kwargs={"triggered_by": "manual"}, daemon=True)
    t.start()
    return jsonify({"ok": True, "msg": "업데이트를 시작했습니다"})


def _warm_cache():
    """서버 시작 시 백그라운드로 무거운 API 미리 호출 — 첫 사용자 대기 시간 제거.

    2단계 전략:
    1) DB 게임캐시 직접 채우기 + 가벼운 엔드포인트 병렬 HTTP 캐싱 (즉시)
    2) 무거운 백테스트·시뮬 딜레이 5s 후 별도 처리 (worker 점유로 인한 대기 방지)
    """
    import urllib.request, time as _t, json as _json

    _t.sleep(0.5)  # 서버 listen 대기

    # ── 1단계: _GAMES_CACHE 직접 채우기 (HTTP 없이, worker 불필요) ──────────
    try:
        _fetch_k1_all_games()
        _fetch_k2_all_games()
    except Exception:
        pass

    def _fetch(u):
        try:
            urllib.request.urlopen(u, timeout=120).read()
        except Exception:
            pass

    # ── 2단계: 가벼운 핵심 엔드포인트 병렬 HTTP 캐싱 ─────────────────────────
    core_urls = [
        "http://127.0.0.1:5000/api/k1/schedule",
        "http://127.0.0.1:5000/api/k2/schedule",
        "http://127.0.0.1:5000/api/k1/rounds",
        "http://127.0.0.1:5000/api/k2/rounds",
        "http://127.0.0.1:5000/api/standings?league=K1",
        "http://127.0.0.1:5000/api/standings?league=K2",
        "http://127.0.0.1:5000/api/next-round?league=K1",
        "http://127.0.0.1:5000/api/next-round?league=K2",
        "http://127.0.0.1:5000/api/league-dashboard?league=K1",
        "http://127.0.0.1:5000/api/league-dashboard?league=K2",
        f"http://127.0.0.1:5000/api/insights/top-performers?year={_current_season()}&league=all",
        f"http://127.0.0.1:5000/api/insights/clutch?year={_current_season()}&league=all",
        f"http://127.0.0.1:5000/api/insights/card-rankings?year={_current_season()}&league=all",
    ]
    threads = [threading.Thread(target=_fetch, args=(u,), daemon=True) for u in core_urls]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    # ── 3단계: 라운드 예측 + 무거운 백테스트·시뮬 (딜레이 후 실행) ─────────────
    # 5s 딜레이: 핵심 엔드포인트 캐싱 완료 후 worker 자원을 확보한 뒤 시작
    _t.sleep(5)
    heavy_urls = [
        f"http://127.0.0.1:5000/api/prediction-backtest?league=k1&year={_current_season()}",
        f"http://127.0.0.1:5000/api/prediction-backtest?league=k2&year={_current_season()}",
        "http://127.0.0.1:5000/api/season-simulation?league=k1&n=500",
        "http://127.0.0.1:5000/api/season-simulation?league=k2&n=500",
    ]
    # 현재 라운드 예측 추가
    for _lg in ("k1", "k2"):
        try:
            _rd = _json.loads(urllib.request.urlopen(
                f"http://127.0.0.1:5000/api/{_lg}/rounds", timeout=10).read())
            _cr = _rd.get("current_round")
            if _cr:
                heavy_urls.append(f"http://127.0.0.1:5000/api/round-predictions?league={_lg}&round={_cr}")
        except Exception:
            pass
    hthreads = [threading.Thread(target=_fetch, args=(u,), daemon=True) for u in heavy_urls]
    for t in hthreads:
        t.start()
    for t in hthreads:
        t.join(timeout=120)


# 서버 부팅 후 자동 워밍업 (production gunicorn에서도 동작)
threading.Thread(target=_warm_cache, daemon=True).start()


# ════════════════════════════════════════════════════════════════
# 해외 리그 제네릭 API  /api/league/<code>/...
# ════════════════════════════════════════════════════════════════

def _validate_league(code):
    """유효한 리그 코드인지 확인. 아니면 (None, error_response) 반환."""
    if code not in _VALID_LEAGUE_CODES:
        return None, (jsonify({"error": f"unknown league: {code}",
                               "valid": list(_VALID_LEAGUE_CODES)}), 400)
    return LEAGUE_REGISTRY[code], None


def _league_season_id(cfg, year):
    """?year= → 리그 DB season_id. 숫자가 아니면 None(전체) — int() ValueError 500 방지."""
    try:
        return cfg.get("season_ids", {}).get(int(year)) if year else None
    except (TypeError, ValueError):
        return None


@app.route("/api/league/<code>/standings")
def league_standings(code):
    """리그 순위표 — league_standings 테이블 우선, 없으면 events 집계."""
    cfg, err = _validate_league(code)
    if err:
        return err
    year = request.args.get("year")

    with get_league_db(code) as conn:
        tids = [t["id"] for t in cfg["tournaments"]]
        ph   = ",".join("?" * len(tids))

        # 1순위: league_standings 테이블 (SofaScore 공식 순위표)
        has_standings_table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='league_standings'"
        ).fetchone()

        if has_standings_table:
            year_cond = "AND s.tournament_id IN ({ph})"
            rows_st = conn.execute(f"""
                SELECT team_id, team_name, position, matches, wins, draws, losses, gf, ga, gd, points
                FROM league_standings
                WHERE tournament_id IN ({ph}) AND matches > 0
                ORDER BY position ASC
            """, tids).fetchall()
            if rows_st:
                return jsonify([{
                    "rank":   r[2],
                    "teamId": r[0],
                    "team":   r[1] or str(r[0]),
                    "played": r[3], "wins": r[4], "draws": r[5], "losses": r[6],
                    "gf": r[7], "ga": r[8], "gd": r[9], "pts": r[10],
                } for r in rows_st])

        # 2순위: events 테이블 집계 (fallback)
        year_cond = "AND strftime('%Y', datetime(date_ts,'unixepoch','localtime')) = ?" if year else ""
        yp = [year] if year else []
        rows = conn.execute(f"""
            WITH matches AS (
                SELECT home_team_id AS tid, home_score AS gf, away_score AS ga, date_ts
                FROM events
                WHERE tournament_id IN ({ph}) AND home_score IS NOT NULL {year_cond}
                UNION ALL
                SELECT away_team_id, away_score, home_score, date_ts
                FROM events
                WHERE tournament_id IN ({ph}) AND home_score IS NOT NULL {year_cond}
            )
            SELECT tid,
                   COUNT(*) AS played,
                   SUM(CASE WHEN gf > ga THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN gf = ga THEN 1 ELSE 0 END) AS draws,
                   SUM(CASE WHEN gf < ga THEN 1 ELSE 0 END) AS losses,
                   SUM(gf) AS gf, SUM(ga) AS ga,
                   SUM(gf) - SUM(ga) AS gd,
                   SUM(CASE WHEN gf > ga THEN 3 WHEN gf = ga THEN 1 ELSE 0 END) AS pts
            FROM matches
            GROUP BY tid
            ORDER BY pts DESC, gd DESC, gf DESC
        """, (*tids, *yp, *tids, *yp)).fetchall()

        team_names = {r[0]: r[1] for r in conn.execute(
            f"SELECT id, name FROM teams WHERE tournament_id IN ({ph})", tids
        ).fetchall()}

    return jsonify([{
        "rank":   i + 1,
        "teamId": r[0],
        "team":   team_names.get(r[0], str(r[0])),
        "played": r[1], "wins": r[2], "draws": r[3], "losses": r[4],
        "gf": r[5], "ga": r[6], "gd": r[7], "pts": r[8],
    } for i, r in enumerate(rows)])


@app.route("/api/league/<code>/team-rankings")
def league_team_rankings(code):
    """팀별 핵심 지표 비교.
    1순위: player_stats 집계 (시즌 누적, 해외리그 기본)
    2순위: match_player_stats 집계 (K리그 경기별 데이터)
    """
    cfg, err = _validate_league(code)
    if err:
        return err
    year   = request.args.get("year")
    season_id = _league_season_id(cfg, year)

    with get_league_db(code) as conn:
        tids = [t["id"] for t in cfg["tournaments"]]
        ph   = ",".join("?" * len(tids))

        # 1순위: player_stats 집계 (팀별 합산)
        sid_cond   = "AND ps.season_id = ?" if season_id else ""
        sid_params = [season_id] if season_id else []
        rows = conn.execute(f"""
            SELECT p.team_id,
                   t.name,
                   MAX(ls.matches)                        AS matches,
                   ROUND(SUM(COALESCE(ps.expected_goals, 0)), 2) AS xg,
                   SUM(COALESCE(ps.goals, 0))             AS goals,
                   SUM(COALESCE(ps.total_shots, 0))       AS shots,
                   SUM(COALESCE(ps.shots_on_target, 0))   AS shots_on,
                   SUM(COALESCE(ps.key_passes, 0))        AS key_passes,
                   SUM(COALESCE(ps.tackles, 0))           AS tackles,
                   ROUND(AVG(CASE WHEN COALESCE(ps.rating,0)>0 THEN ps.rating END), 2) AS avg_rating,
                   SUM(COALESCE(ps.interceptions, 0))     AS interceptions,
                   SUM(COALESCE(ps.successful_dribbles, 0)) AS dribbles
            FROM player_stats ps
            JOIN players p ON p.id = ps.player_id
            LEFT JOIN teams t ON t.id = p.team_id
            LEFT JOIN league_standings ls
                   ON ls.team_id = p.team_id
                  AND ls.tournament_id = ps.tournament_id
            WHERE ps.tournament_id IN ({ph})
              AND COALESCE(ps.appearances, 0) >= 1
              {sid_cond}
            GROUP BY p.team_id
            ORDER BY xg DESC, goals DESC   -- API-Football 수집 리그는 xG 없음(0) → 득점순
        """, (*tids, *sid_params)).fetchall()

        if rows:
            return jsonify([{
                "teamId":    r[0],
                "team":      r[1] or str(r[0]),
                "matches":   r[2] or 0,
                "xg":        r[3] or 0,
                "goals":     r[4] or 0,
                "shots":     r[5] or 0,
                "shotsOn":   r[6] or 0,
                "keyPasses": r[7] or 0,
                "tackles":   r[8] or 0,
                "avgRating": r[9] or 0,
                "interceptions": r[10] or 0,
                "dribbles":  r[11] or 0,
                "source":    "player_stats",
            } for r in rows])

        # 2순위: match_player_stats (K리그 등 경기별 데이터 있을 때)
        year_cond = "AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) = ?" if year else ""
        yp = [year] if year else []
        rows_mps = conn.execute(f"""
            SELECT m.team_id,
                   t.name,
                   COUNT(DISTINCT m.event_id)            AS matches,
                   ROUND(SUM(m.expected_goals), 2)       AS xg,
                   SUM(m.goals)                          AS goals,
                   SUM(m.total_shots)                    AS shots,
                   SUM(m.shots_on_target)                AS shots_on,
                   SUM(m.key_passes)                     AS key_passes,
                   SUM(m.tackles)                        AS tackles,
                   ROUND(AVG(m.rating), 2)               AS avg_rating
            FROM match_player_stats m
            JOIN events e ON e.id = m.event_id
            LEFT JOIN teams t ON t.id = m.team_id
            WHERE e.tournament_id IN ({ph}) {year_cond}
            GROUP BY m.team_id
            HAVING matches >= 1
            ORDER BY xg DESC
        """, (*tids, *yp)).fetchall()

    return jsonify([{
        "teamId":    r[0],
        "team":      r[1] or str(r[0]),
        "matches":   r[2],
        "xg":        r[3] or 0,
        "goals":     r[4] or 0,
        "shots":     r[5] or 0,
        "shotsOn":   r[6] or 0,
        "keyPasses": r[7] or 0,
        "tackles":   r[8] or 0,
        "avgRating": r[9] or 0,
        "source":    "mps",
    } for r in rows_mps])


@app.route("/api/league/<code>/top-performers")
def league_top_performers(code):
    """선수 TOP 퍼포머 (득점/평점/xG/어시스트/키패스/태클).

    우선순위:
    1) player_stats (시즌 누적 — crawl_players 수집 후 사용)
    2) match_player_stats 집계 (경기별 데이터 있을 경우 fallback)
    """
    cfg, err = _validate_league(code)
    if err:
        return err
    year   = request.args.get("year")
    metric = request.args.get("metric", "goals")
    try:
        limit = max(1, min(int(request.args.get("limit", 25)), 50))
    except (TypeError, ValueError):
        limit = 25

    # 화이트리스트 ORDER BY (외부 입력은 키로만 사용) — 동률은 득점·출전 시간으로 정렬
    order_map = {
        "goals":         "ps.goals DESC",
        "assists":       "ps.assists DESC",
        "rating":        "ps.rating DESC",
        "xg":            "ps.expected_goals DESC",
        "key_passes":    "ps.key_passes DESC",
        "tackles":       "ps.tackles DESC",
        "interceptions": "ps.interceptions DESC",
        "dribbles":      "ps.successful_dribbles DESC",
        "shots":         "ps.total_shots DESC",
    }
    order = order_map.get(metric, "ps.goals DESC") + ", ps.goals DESC, ps.minutes_played ASC"

    season_id = _league_season_id(cfg, year)
    sid_cond  = "AND ps.season_id = ?" if season_id else ""

    with get_league_db(code) as conn:
        tids = [t["id"] for t in cfg["tournaments"]]
        ph   = ",".join("?" * len(tids))

        # 1순위: player_stats (시즌 누적)
        sid_params = [season_id] if season_id else []
        rows = conn.execute(f"""
            SELECT ps.player_id,
                   p.name,
                   p.team_id,
                   t.name AS team_name,
                   p.position,
                   ps.appearances,
                   COALESCE(ps.goals, 0)            AS goals,
                   COALESCE(ps.assists, 0)          AS assists,
                   ROUND(COALESCE(ps.expected_goals, 0), 2) AS xg,
                   ROUND(COALESCE(ps.rating, 0), 2) AS rating,
                   COALESCE(ps.minutes_played, 0)   AS minutes,
                   COALESCE(ps.key_passes, 0)        AS key_passes,
                   COALESCE(ps.tackles, 0)           AS tackles,
                   COALESCE(ps.interceptions, 0)     AS interceptions,
                   COALESCE(ps.successful_dribbles, 0) AS dribbles,
                   COALESCE(ps.total_shots, 0)       AS shots,
                   COALESCE(ps.shots_on_target, 0)   AS shots_on,
                   ps.accurate_passes_pct            AS pass_pct
            FROM player_stats ps
            JOIN players p ON p.id = ps.player_id
            LEFT JOIN teams t ON t.id = p.team_id
            WHERE ps.tournament_id IN ({ph})
              AND COALESCE(ps.appearances, 0) >= 3
              {sid_cond}
            ORDER BY {order}
            LIMIT ?
        """, (*tids, *sid_params, limit)).fetchall()

        # 2순위: match_player_stats 집계 (player_stats 없을 때)
        if not rows:
            yp = [year] if year else []
            year_cond = "AND strftime('%Y', datetime(e.date_ts,'unixepoch','localtime')) = ?" if year else ""
            order_mps = {
                "goals":      "goals DESC",
                "assists":    "assists DESC",
                "rating":     "avg_rating DESC",
                "xg":         "xg DESC",
                "key_passes": "key_passes DESC",
                "tackles":    "tackles DESC",
            }.get(metric, "goals DESC")
            rows_mps = conn.execute(f"""
                SELECT m.player_id,
                       COALESCE(p.name, m.player_name),
                       m.team_id,
                       t.name,
                       m.position,
                       COUNT(*)                          AS games,
                       SUM(m.goals)                     AS goals,
                       SUM(m.assists)                   AS assists,
                       ROUND(SUM(m.expected_goals), 2)  AS xg,
                       ROUND(AVG(m.rating), 2)          AS avg_rating,
                       SUM(m.minutes_played)            AS minutes,
                       SUM(m.key_passes)                AS key_passes,
                       SUM(m.tackles)                   AS tackles
                FROM match_player_stats m
                JOIN events e ON e.id = m.event_id
                LEFT JOIN players p ON p.id = m.player_id
                LEFT JOIN teams t ON t.id = m.team_id
                WHERE e.tournament_id IN ({ph})
                  AND m.minutes_played > 0
                  {year_cond}
                GROUP BY m.player_id
                HAVING games >= 3
                ORDER BY {order_mps}
                LIMIT ?
            """, (*tids, *yp, limit)).fetchall()
            return jsonify([{
                "playerId": r[0], "name": r[1] or "", "teamId": r[2],
                "team": r[3] or "", "position": r[4] or "", "games": r[5],
                "goals": r[6] or 0, "assists": r[7] or 0, "xg": r[8] or 0,
                "avgRating": r[9] or 0, "minutes": r[10] or 0,
                "keyPasses": r[11] or 0, "tackles": r[12] or 0,
                "source": "mps",
            } for r in rows_mps])

    return jsonify([{
        "playerId":  r[0],
        "name":      r[1] or "",
        "teamId":    r[2],
        "team":      r[3] or "",
        "position":  r[4] or "",
        "games":     r[5] or 0,
        "goals":     r[6],
        "assists":   r[7],
        "xg":        r[8],
        "avgRating": r[9],
        "minutes":   r[10],
        "keyPasses": r[11],
        "tackles":   r[12],
        "interceptions": r[13],
        "dribbles":  r[14],
        "shots":     r[15],
        "shotsOn":   r[16],
        "passPct":   round(r[17], 1) if r[17] else None,
        "source":    "season_stats",
    } for r in rows])


def _age_from_birth(bd):
    try:
        y, mo, d = (int(x) for x in str(bd)[:10].split("-"))
        t = datetime.now()
        return t.year - y - ((t.month, t.day) < (mo, d))
    except (TypeError, ValueError):
        return None


@app.route("/api/league/<code>/players")
@cached_response(ttl=1800)
def league_players(code):
    """선수 탐색용 전체 목록 (2026-11-13) — 리그 시즌 누적 기록 전부. 검색·필터·정렬은 화면에서(리그당 수백 명)."""
    cfg, err = _validate_league(code)
    if err:
        return err
    season_id = _league_season_id(cfg, request.args.get("year"))
    tids = [t["id"] for t in cfg["tournaments"]]
    ph = ",".join("?" * len(tids))
    sid_cond = "AND ps.season_id = ?" if season_id else ""
    try:
        with get_league_db(code) as conn:
            rows = conn.execute(f"""
                SELECT p.id, p.name, p.position, p.birth_date, p.nationality, p.team_id, t.name,
                       ps.appearances, ps.minutes_played, ps.rating, ps.goals, ps.assists, ps.total_shots,
                       ps.shots_on_target, ps.key_passes, ps.successful_dribbles, ps.tackles, ps.interceptions,
                       ps.accurate_passes_pct, ps.total_passes, ps.saves, ps.goals_conceded, ps.yellow_cards, ps.red_cards
                FROM player_stats ps
                JOIN players p ON p.id = ps.player_id
                LEFT JOIN teams t ON t.id = p.team_id
                WHERE ps.tournament_id IN ({ph}) AND COALESCE(ps.minutes_played, 0) > 0 {sid_cond}
            """, (*tids, *([season_id] if season_id else []))).fetchall()
            has_matches = conn.execute("SELECT 1 FROM match_player_stats LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError:   # 리그 DB 미수집
        rows, has_matches = [], False
    return jsonify({
        "hasMatches": has_matches,
        "players": [{
            "id": r[0], "name": r[1] or "", "position": r[2] or "", "age": _age_from_birth(r[3]),
            "nationality": r[4] or "", "teamId": r[5], "team": r[6] or "",
            "games": r[7] or 0, "minutes": r[8] or 0, "rating": round(r[9], 2) if r[9] else None,
            "goals": r[10] or 0, "assists": r[11] or 0, "shots": r[12] or 0, "shotsOn": r[13] or 0,
            "keyPasses": r[14] or 0, "dribbles": r[15] or 0, "tackles": r[16] or 0, "interceptions": r[17] or 0,
            "passPct": round(r[18], 1) if r[18] and (r[19] or 0) >= 50 else None, "passes": r[19] or 0,
            "saves": r[20], "conceded": r[21], "yellow": r[22] or 0, "red": r[23] or 0,
        } for r in rows],
    })


@app.route("/api/league/<code>/player-form")
@cached_response(ttl=1800)
def league_player_form(code):
    """최근 폼 상승 선수 (2026-11-13) — 경기별 기록 기준.
    최근 5경기(평점 있는 출전) 평균 − 그 이전 경기 평균. 이전 3경기 이상 · 최근 평균 6.8 이상 ·
    마지막 출전이 리그 최근 경기일 21일 이내(부상·명단 제외 선수 배제)."""
    cfg, err = _validate_league(code)
    if err:
        return err
    season_id = _league_season_id(cfg, request.args.get("year"))
    tids = [t["id"] for t in cfg["tournaments"]]
    ph = ",".join("?" * len(tids))
    sid_cond = "AND e.season_id = ?" if season_id else ""
    try:
        with get_league_db(code) as conn:
            rows = conn.execute(f"""
                SELECT m.player_id, COALESCE(p.name, m.player_name), m.position, t.name, e.date_ts,
                       m.rating, m.goals, m.assists, m.minutes_played
                FROM match_player_stats m
                JOIN events e ON e.id = m.event_id
                LEFT JOIN players p ON p.id = m.player_id
                LEFT JOIN teams t ON t.id = m.team_id
                WHERE e.tournament_id IN ({ph}) AND m.rating IS NOT NULL AND m.minutes_played >= 20 {sid_cond}
                ORDER BY m.player_id, e.date_ts
            """, (*tids, *([season_id] if season_id else []))).fetchall()
    except sqlite3.OperationalError:
        rows = []
    if not rows:
        return jsonify({"risers": [], "n": 5})
    latest = max(r[4] for r in rows)
    by_p = {}
    for r in rows:
        by_p.setdefault(r[0], []).append(r)
    N = 5
    out = []
    for pid, apps in by_p.items():
        if len(apps) < N + 3 or latest - apps[-1][4] > 21 * 86400:
            continue
        recent, earlier = apps[-N:], apps[:-N]
        r_avg = sum(a[5] for a in recent) / N
        e_avg = sum(a[5] for a in earlier) / len(earlier)
        if r_avg < 6.8:
            continue
        last = apps[-1]
        out.append({"id": pid, "name": last[1] or "", "position": last[2] or "", "team": last[3] or "",
                    "recentAvg": round(r_avg, 2), "earlierAvg": round(e_avg, 2), "delta": round(r_avg - e_avg, 2),
                    "recentGoals": sum(a[6] or 0 for a in recent), "recentAssists": sum(a[7] or 0 for a in recent),
                    "recentRatings": [round(a[5], 1) for a in recent], "games": len(apps)})
    out.sort(key=lambda x: -x["delta"])
    return jsonify({"risers": out[:8], "n": N})


# 비슷한 선수 — 같은 포지션(G/D/M/F) 비교군에서 90분 환산 지표 z-점수의 유클리드 거리가 가까운 순
_SIM_FEATURES = {
    "F": ["goals90", "assists90", "sot90", "kp90", "dribble90", "def90", "pass_acc"],
    "M": ["goals90", "assists90", "sot90", "kp90", "dribble90", "def90", "pass_acc"],
    "D": ["goals90", "assists90", "kp90", "dribble90", "def90", "pass_acc"],
    "G": ["save90", "conceded90", "save_pct", "pass_acc"],
}
_TOP_LEAGUES = ("epl", "laliga", "bundesliga", "seriea", "ligue1", "brasileirao")


@app.route("/api/league/<code>/similar-players")
@cached_response(ttl=1800)
def league_similar_players(code):
    """비슷한 선수 (2026-11-13). scope=league(같은 리그, 기본) | top(1부 6개 리그).
    시즌 누적 기록 기반 · 리그 수준 차이는 보정하지 않음 · 출전 450분 미만(시즌 초반 리그는 하향) 선수는 비교 불가."""
    cfg, err = _validate_league(code)
    if err:
        return err
    pid = request.args.get("playerId", type=int)
    if not pid:
        return jsonify({"error": "playerId required"}), 400
    scope = "top" if request.args.get("scope") == "top" else "league"
    leagues = set(_TOP_LEAGUES) | {code} if scope == "top" else {code}
    rows = [r for r in _overseas_rows(450) if r["league_code"] in leagues]
    target = next((r for r in rows if r["id"] == f"{code}:{pid}"), None)
    if not target:
        return jsonify({"scope": scope, "similar": [], "reason": "출전 시간이 짧아 비교할 수 없습니다 (450분 미만)"})
    feats = _SIM_FEATURES[target["pos"]]
    pool = [r for r in rows if r["pos"] == target["pos"]]
    stats = {}
    for k in feats:
        vals = [r["m"][k] for r in pool if r["m"].get(k) is not None]
        if len(vals) >= 5:
            mu = sum(vals) / len(vals)
            sd = (sum((v - mu) ** 2 for v in vals) / len(vals)) ** 0.5
            if sd > 0:
                stats[k] = (mu, sd)
    if len(stats) < 3:
        return jsonify({"scope": scope, "similar": [], "reason": "비교군이 너무 작습니다"})
    z = lambda r, k: ((r["m"][k] - stats[k][0]) / stats[k][1]) if r["m"].get(k) is not None else 0.0
    tz = {k: z(target, k) for k in stats}
    cands = []
    for r in pool:
        if r["id"] == target["id"]:
            continue
        d = sum((z(r, k) - tz[k]) ** 2 for k in stats) ** 0.5 / len(stats) ** 0.5
        cands.append((d, r))
    cands.sort(key=lambda x: x[0])
    rnd = lambda v: round(v, 2) if v is not None else None
    return jsonify({
        "scope": scope, "pos": target["pos"], "poolSize": len(pool),
        "metrics": [{"key": k, "label": _OS_METRICS[k]} for k in feats if k in stats],   # 순서 유지(jsonify는 dict 키를 정렬)
        "target": {k: rnd(target["m"].get(k)) for k in stats},
        "similar": [{
            "code": r["league_code"], "id": int(r["id"].split(":")[1]), "name": r["name"], "team": r["team"],
            "league": r["league"], "age": r["age"], "mins": r["mins"], "distance": round(d, 2),
            "stats": {k: rnd(r["m"].get(k)) for k in stats},
        } for d, r in cands[:5]],
        "note": "같은 포지션 선수의 90분당 기록을 표준화해 가까운 순 · 리그 수준 차이 미보정 · 시즌 누적 기록 기준",
    })


@app.route("/api/league/<code>/player-matches")
def league_player_matches(code):
    """해외 선수 경기별 기록 (2026-11-13) — API-Football /fixtures/players 수집분(match_player_stats).
    xG·히트맵 없음. 경기는 날짜 오름차순."""
    cfg, err = _validate_league(code)
    if err:
        return err
    pid = request.args.get("playerId", type=int)
    if not pid:
        return jsonify({"error": "playerId required"}), 400
    season_id = _league_season_id(cfg, request.args.get("year"))
    tids = [t["id"] for t in cfg["tournaments"]]
    ph = ",".join("?" * len(tids))
    sid_cond = "AND e.season_id = ?" if season_id else ""

    try:
        info, rows, team_names = _league_player_match_rows(code, pid, ph, tids, sid_cond, season_id)
    except sqlite3.OperationalError:   # 리그 DB 미수집(테이블 없음)
        info, rows, team_names = None, [], {}
    if not info and not rows:
        return jsonify({"error": "player not found"}), 404
    return _league_player_matches_json(pid, info, rows, team_names)


def _league_player_match_rows(code, pid, ph, tids, sid_cond, season_id):
    with get_league_db(code) as conn:
        info = conn.execute("""
            SELECT p.id, p.name, p.position, p.nationality, p.birth_date, t.name
            FROM players p LEFT JOIN teams t ON t.id = p.team_id WHERE p.id = ?
        """, (pid,)).fetchone()
        rows = conn.execute(f"""
            SELECT e.id, e.date_ts, e.round, e.home_score, e.away_score,
                   m.is_home, m.team_id, CASE WHEN m.is_home=1 THEN e.away_team_id ELSE e.home_team_id END AS opp_id,
                   m.minutes_played, m.position, m.rating, m.goals, m.assists, m.total_shots, m.shots_on_target,
                   m.passes_total, m.passes_accurate, m.key_passes, m.dribbles_succeeded, m.dribbles_attempted,
                   m.duel_won, m.duel_lost, m.tackles, m.interceptions, m.fouls_committed, m.fouls_suffered,
                   m.yellow_cards, m.red_cards, m.saves, m.goals_conceded, m.player_name
            FROM match_player_stats m
            JOIN events e ON e.id = m.event_id
            WHERE m.player_id = ? AND e.tournament_id IN ({ph}) {sid_cond}
            ORDER BY e.date_ts ASC
        """, (pid, *tids, *([season_id] if season_id else []))).fetchall()
        team_names = dict(conn.execute("SELECT id, name FROM teams").fetchall())
    return info, rows, team_names


def _league_player_matches_json(pid, info, rows, team_names):
    matches = []
    for r in rows:
        gf, ga = (r[3], r[4]) if r[5] else (r[4], r[3])
        res = None if gf is None or ga is None else ("W" if gf > ga else "L" if gf < ga else "D")
        matches.append({
            "eventId": r[0], "date": r[1], "round": r[2], "home": bool(r[5]),
            "team": team_names.get(r[6], ""), "opponent": team_names.get(r[7], ""),
            "gf": gf, "ga": ga, "result": res,
            "minutes": r[8], "position": r[9] or "", "rating": r[10],
            "goals": r[11], "assists": r[12], "shots": r[13], "shotsOn": r[14],
            "passes": r[15], "passesAcc": r[16],
            "passPct": round(r[16] * 100 / r[15], 1) if r[15] else None,
            "keyPasses": r[17], "dribbles": r[18], "dribblesAtt": r[19],
            "duelWon": r[20], "duelLost": r[21], "tackles": r[22], "interceptions": r[23],
            "fouls": r[24], "fouled": r[25], "yellow": r[26], "red": r[27],
            "saves": r[28], "conceded": r[29],
        })

    rated = [m["rating"] for m in matches if m["rating"]]
    mins = sum(m["minutes"] or 0 for m in matches)
    summary = {
        "games": len(matches),
        "minutes": mins,
        "goals": sum(m["goals"] or 0 for m in matches),
        "assists": sum(m["assists"] or 0 for m in matches),
        "avgRating": round(sum(rated) / len(rated), 2) if rated else None,
        "wins": sum(1 for m in matches if m["result"] == "W"),
        "draws": sum(1 for m in matches if m["result"] == "D"),
        "losses": sum(1 for m in matches if m["result"] == "L"),
    }
    return jsonify({
        "player": {
            "id": pid,
            "name": (info[1] if info else None) or (rows[-1][30] if rows else ""),
            "position": info[2] if info else "",
            "nationality": info[3] if info else "",
            "birthDate": info[4] if info else "",
            "team": (info[5] if info else "") or (matches[-1]["team"] if matches else ""),
        },
        "summary": summary,
        "matches": matches,
        "source": "API-Football 경기별 선수 기록 (xG·히트맵 미제공)",
    })


@app.route("/api/league/<code>/team-shape")
def league_team_shape(code):
    """팀 평균 진형 (avg_positions 기반)."""
    cfg, err = _validate_league(code)
    if err:
        return err
    team_id = request.args.get("teamId", type=int)
    year    = request.args.get("year")
    if not team_id:
        return jsonify({"error": "teamId required"}), 400
    # 시즌 = 리그 DB season_id (2026/27 처럼 두 해에 걸친 시즌을 달력 연도로 자르지 않음, 2026-11-24)
    sid = _league_season_id(cfg, year)
    year_cond = "AND e.season_id = ?" if sid is not None else ""
    yp = [sid] if sid is not None else []

    with get_league_db(code) as conn:
        tids = [t["id"] for t in cfg["tournaments"]]
        ph   = ",".join("?" * len(tids))

        # 팀 선발 평균 위치
        rows = conn.execute(f"""
            SELECT a.player_id,
                   COALESCE(p.name, m.player_name) AS name,
                   m.position,
                   ROUND(AVG(a.avg_x), 1) AS cx,
                   ROUND(AVG(a.avg_y), 1) AS cy,
                   COUNT(*) AS games
            FROM match_avg_positions a
            JOIN events e ON e.id = a.event_id
            LEFT JOIN match_player_stats m
                   ON m.event_id = a.event_id AND m.player_id = a.player_id
            LEFT JOIN players p ON p.id = a.player_id
            WHERE e.tournament_id IN ({ph})
              AND a.team_id = ?
              AND a.is_substitute = 0
              {year_cond}
            GROUP BY a.player_id
            HAVING games >= 2
            ORDER BY cx ASC
            LIMIT 14
        """, (*tids, team_id, *yp)).fetchall()

        # 리그 평균 무게중심
        league_avg = conn.execute(f"""
            SELECT ROUND(AVG(sub.cx),1), ROUND(AVG(sub.cy),1)
            FROM (
                SELECT a.team_id,
                       AVG(a.avg_x) AS cx, AVG(a.avg_y) AS cy
                FROM match_avg_positions a
                JOIN events e ON e.id = a.event_id
                WHERE e.tournament_id IN ({ph})
                  AND a.is_substitute = 0
                  {year_cond}
                GROUP BY a.team_id, a.event_id
            ) sub
        """, (*tids, *yp)).fetchone()

    if not rows:
        return jsonify({"players": [], "summary": {}})

    positions = [{"playerId": r[0], "name": r[1] or "", "position": r[2] or "",
                  "x": r[3], "y": r[4], "games": r[5]} for r in rows]
    xs = [p["x"] for p in positions if p["x"] is not None]
    ys = [p["y"] for p in positions if p["y"] is not None]

    return jsonify({
        "players": positions,
        "summary": {
            "centroidX": round(sum(xs) / len(xs), 1) if xs else None,
            "centroidY": round(sum(ys) / len(ys), 1) if ys else None,
            "leagueCentroidX": league_avg[0] if league_avg else None,
            "leagueCentroidY": league_avg[1] if league_avg else None,
        },
    })


@app.route("/api/league/<code>/team-shotmap")
def league_team_shotmap(code):
    """팀 슛맵 + xG 요약."""
    cfg, err = _validate_league(code)
    if err:
        return err
    team_id = request.args.get("teamId", type=int)
    year    = request.args.get("year")
    side    = request.args.get("side", "for")  # for=공격, against=수비
    if not team_id:
        return jsonify({"error": "teamId required"}), 400
    if side not in ("for", "against"):
        return jsonify({"error": "invalid side"}), 400
    sid = _league_season_id(cfg, year)     # 시즌 = 리그 DB season_id (달력 연도 아님)
    year_cond = "AND e.season_id = ?" if sid is not None else ""
    yp = [sid] if sid is not None else []

    with get_league_db(code) as conn:
        tids = [t["id"] for t in cfg["tournaments"]]
        ph   = ",".join("?" * len(tids))

        if side == "for":
            team_cond = "AND s.team_id = ?"
        else:
            team_cond = "AND s.team_id != ? AND (e.home_team_id=? OR e.away_team_id=?)"

        params_shot = (*tids, team_id, *yp) if side == "for" else (*tids, team_id, team_id, team_id, *yp)

        shots = conn.execute(f"""
            SELECT s.x, s.y, s.xg, s.outcome, s.situation, s.body_part,
                   s.minute, COALESCE(p.name, s.player_name) AS name
            FROM match_shotmap s
            JOIN events e ON e.id = s.event_id
            LEFT JOIN players p ON p.id = s.player_id
            WHERE e.tournament_id IN ({ph})
              {team_cond}
              {year_cond}
            ORDER BY e.date_ts, s.minute
        """, params_shot).fetchall()

        # 요약
        total_xg = sum((r[2] or 0) for r in shots)
        goals    = sum(1 for r in shots if r[3] == "goal")
        games    = conn.execute(f"""
            SELECT COUNT(DISTINCT e.id) FROM events e
            WHERE e.tournament_id IN ({ph})
              AND e.home_score IS NOT NULL
              AND (e.home_team_id=? OR e.away_team_id=?) {year_cond}
        """, (*tids, team_id, team_id, *yp)).fetchone()[0] or 1

    return jsonify({
        "shots": [{"x": r[0], "y": r[1], "xg": r[2], "outcome": r[3],
                   "situation": r[4], "bodyPart": r[5], "minute": r[6], "name": r[7]}
                  for r in shots],
        "summary": {
            "shots":      len(shots),
            "goals":      goals,
            "xg":         round(total_xg, 2),
            "xgPerGame":  round(total_xg / games, 2),
            "gpg":        round(goals / games, 2),
            "games":      games,
            "efficiency": round(goals - total_xg, 2),
        },
    })


def _team_xg_games(conn, tids, sid):
    """match_team_stats 경기별 팀 행(team_xg.team_xg_table 입력). 테이블 없는 리그(수집 전)는 []."""
    ph = ",".join("?" * len(tids))          # '?' 자리표시자만, 값은 바인딩
    season_cond = "AND e.season_id = ?" if sid is not None else ""
    try:
        return conn.execute(f"""
            SELECT t.event_id, t.team_id, t.is_home, t.xg, t.shots, t.shots_inside, t.possession,
                   CASE WHEN t.is_home = 1 THEN e.home_score ELSE e.away_score END,
                   CASE WHEN t.is_home = 1 THEN e.away_score ELSE e.home_score END,
                   o.xg, o.shots, e.date_ts
            FROM match_team_stats t
            JOIN events e ON e.id = t.event_id
            LEFT JOIN match_team_stats o ON o.event_id = t.event_id AND o.team_id != t.team_id
            WHERE e.tournament_id IN ({ph}) AND e.home_score IS NOT NULL {season_cond}
              -- 라운드 없는 경기(승격 PO 등 리그 밖 경기)는 제외 — 단, 리그 전체에 라운드 값이 없으면 그대로 사용 (2026-11-25 감사)
              AND (e.round IS NOT NULL OR NOT EXISTS (SELECT 1 FROM events r WHERE r.season_id IS e.season_id
                                                       AND r.tournament_id = e.tournament_id AND r.round IS NOT NULL))
        """, (*tids, *([sid] if sid is not None else []))).fetchall()
    except sqlite3.OperationalError:
        return []


_XG_VALID_MIN_GAMES = 10      # 예측력 검증 — 전·후반기 각 5경기 이상


@app.route("/api/overseas-xg-validation")
@cached_response(ttl=3600)
def overseas_xg_validation():
    """xG 예측력 검증 (2026-11-25) — 팀 xG 가 있는 해외 전 리그 현재 시즌. 팀마다 전반기 지표(승점·득실차·xG 차·xPts, 경기당)와
    후반기 경기당 승점의 상관계수 r. 리그별 + 전 리그 합산(리그 평균을 빼서 리그 간 수준 차이 제거)."""
    per, pooled = [], []
    for code, cfg in LEAGUE_REGISTRY.items():
        if code == "kleague" or cfg.get("standings_only"):
            continue
        sids = cfg.get("season_ids") or {}
        sid = sids[max(sids)] if sids else None
        try:
            with get_league_db(code) as conn:
                games = _team_xg_games(conn, [t["id"] for t in cfg["tournaments"]], sid)
        except sqlite3.Error:
            continue
        if not games:
            continue
        v = _xg_predictiveness(_xg_validation_rows(games), min_games=_XG_VALID_MIN_GAMES)
        smp = v.pop("samples")
        if v["n_teams"] >= 3:
            per.append({"code": code, "label": cfg["label"], **v})
            # 리그 내 평균을 빼서 합침 (리그별 득점 수준·승점 분포 차이 제거)
            keys = ("pts", "gd", "xgd", "xpts", "ppg2")
            mean = {k: sum(x[k] for x in smp) / len(smp) for k in keys}
            pooled += [{k: x[k] - mean[k] for k in keys} for x in smp]
    pool = {"n_teams": len(pooled), "n_leagues": len(per)}
    for k in ("pts", "gd", "xgd", "xpts"):
        r = _xg_pearson([x[k] for x in pooled], [x["ppg2"] for x in pooled])
        pool["r_" + k] = round(r, 3) if r is not None else None
        ci = _xg_r_ci95(r, len(pooled))
        pool["ci_" + k] = [round(ci[0], 3), round(ci[1], 3)] if ci else None
    return jsonify({"leagues": per, "pooled": pool, "min_games": _XG_VALID_MIN_GAMES,
                    "notes": ["팀마다 이번 시즌 경기를 날짜순 반으로 나눠, 전반기 경기당 지표가 후반기 경기당 승점과 얼마나 같이 움직이는지(Pearson r, 1 = 완벽)",
                              f"경기 {_XG_VALID_MIN_GAMES}경기 이상·전반기 xG 3경기 이상 팀만 · 시즌 중반이라 표본이 작아 리그별 r 은 크게 흔들림 — 전 리그 합산을 기준으로 볼 것",
                              "xG 는 공급자(API-Football) 모델 값 · xPts 는 독립 포아송 근사"]})


@app.route("/api/league/<code>/team-report")
@cached_response(ttl=1800)
def league_team_report(code):
    """팀 리포트 (2026-11-25) — 해외 리그 공통: 공식 순위·순위 흐름·최근 폼·팀 xG·포메이션·핵심 선수·스쿼드 가치.
    시즌 = ?year= (없으면 현재 시즌). 스쿼드 가치는 현재 시즌에서만(시장가치·소속이 현재 기준). 데이터 없는 항목은 null."""
    cfg, err = _validate_league(code)
    if err:
        return err
    if code == "kleague":
        return jsonify({"error": "K리그는 팀 탭 > 시즌 리뷰를 사용"}), 400
    try:
        team_id = int(request.args.get("team_id", ""))
    except (TypeError, ValueError):
        return jsonify({"error": "team_id required"}), 400
    sids = cfg.get("season_ids") or {}
    latest = sids[max(sids)] if sids else None
    sid = _league_season_id(cfg, request.args.get("year")) or latest
    is_current = sid == latest
    tids = [t["id"] for t in cfg["tournaments"]]
    ph = ",".join("?" * len(tids))          # '?' 자리표시자만
    sc = "AND e.season_id = ?" if sid is not None else ""
    sp = [sid] if sid is not None else []
    with get_league_db(code) as conn:
        names = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM teams")}
        if team_id not in names:
            return jsonify({"error": "unknown team"}), 404
        ev = conn.execute(f"""SELECT e.id, e.round, e.date_ts, e.home_team_id, e.away_team_id, e.home_score, e.away_score
                              FROM events e WHERE e.tournament_id IN ({ph}) {sc}""", (*tids, *sp)).fetchall()
        games = [(e[0], e[1] if isinstance(e[1], int) else None, *e[2:]) for e in ev]
        xgg = _team_xg_games(conn, tids, sid)
        try:
            lu = conn.execute(f"""SELECT l.event_id, l.formation_slot FROM match_lineups l JOIN events e ON e.id = l.event_id
                                  WHERE l.team_id = ? AND l.is_starter = 1 AND e.tournament_id IN ({ph}) {sc}""",
                              (team_id, *tids, *sp)).fetchall()
        except sqlite3.OperationalError:
            lu = []
        pss = _os_stats_season(code) if is_current else sid
        pl = conn.execute(f"""SELECT p.id, p.name, p.position, ps.appearances, ps.minutes_played, ps.goals, ps.assists,
                                     ROUND(ps.rating, 2), ROUND(ps.expected_goals, 2), p.height, NULLIF(p.preferred_foot, '')
                              FROM player_stats ps JOIN players p ON p.id = ps.player_id
                              WHERE p.team_id = ? AND ps.tournament_id IN ({ph}) AND ps.season_id = ?
                              ORDER BY COALESCE(ps.minutes_played, 0) DESC""", (team_id, *tids, pss)).fetchall()
        teams, prs = _os_squad_inputs(conn, tids) if is_current else ([], [])
    official = next((t for t in teams if t["team_id"] == team_id), None)
    # 팀 xG — 리그 내 xG 차 순위
    xrows = _team_xg_table(xgg, min_games=_XG_MIN_GAMES)
    ranked = [r for r in xrows if r["xg_diff"] is not None]
    xme = next((r for r in xrows if r["team_id"] == team_id), None)
    xg = None
    if xme and xme["xg_for"] is not None:
        xg = {**xme, "xg_rank": next(i + 1 for i, r in enumerate(ranked) if r["team_id"] == team_id),
              "n_ranked": len(ranked), "coverage": _xg_coverage(xgg)}
    # 핵심 선수 — 출전 시간 상위 + 득점·도움·평점 1위
    players = [{"id": r[0], "name": r[1], "position": r[2], "apps": r[3], "minutes": r[4], "goals": r[5] or 0,
                "assists": r[6] or 0, "rating": r[7], "xg": r[8], "height": r[9] or None, "foot": r[10]} for r in pl]
    _tm_attach(players, lambda _c: code, lambda c: c["id"])
    maxmin = max((p["minutes"] or 0 for p in players), default=0)
    regular = [p for p in players if (p["minutes"] or 0) >= maxmin * 0.4] or players
    leaders = {
        "goals": max(players, key=lambda p: (p["goals"], -(p["minutes"] or 0)), default=None),
        "assists": max(players, key=lambda p: (p["assists"], -(p["minutes"] or 0)), default=None),
        "rating": max((p for p in regular if p["rating"]), key=lambda p: p["rating"], default=None),
    }
    # 스쿼드 가치 — 리그 표에서 이 팀 행
    sv = None
    if teams:
        vals = _tm_values([(code, pid) for pid, _t in prs])
        linked = [(t_, (vals[(code, pid)] or {}).get("market_value")) for pid, t_ in prs if (code, pid) in vals]
        svr = _squad_value_table(teams, linked)
        sv = next((r for r in svr if r["team_id"] == team_id and r["value"]), None)
        if sv:
            sv = {**sv, "n_teams": sum(1 for r in svr if r["reliable"])}
    flow = _rank_flow(games, team_id)
    pace = _league_pace(games)          # 승점 페이스 기준선 (2026-12-05) — 1·2위 팀 누적 승점 · 리그 평균
    if pace:
        for k in ("leader", "second"):
            if pace[k]:
                pace[k]["name"] = names.get(pace[k]["team_id"]) or str(pace[k]["team_id"])
    return jsonify({
        "league": code, "label": cfg["label"], "team": {"id": team_id, "name": names[team_id]},
        "official": official, "n_teams": len(teams) or (flow[0]["n"] if flow else None),
        "flow": flow, "pace": pace, "form": _recent_form(games, team_id, 5),
        "xg": xg, "formations": _formation_summary(lu), "players": players[:8], "leaders": leaders,
        "squad_value": sv, "is_current": is_current,
        "stats_label": cfg.get("recruit_stats_label") if is_current and pss != latest else None,
        "notes": ["순위 흐름 = 경기 결과로 계산(승점 → 득실차 → 다득점 근사) — 리그별 세부 동점 규정과 다를 수 있어 최종 순위는 공식 순위표 기준",
                  "승점 페이스 = '치른 경기 수' 기준 누적 승점(연기 경기로 라운드가 어긋나도 비교 가능) — 1위 팀(우리가 1위면 2위)·리그 평균(그 경기 수를 치른 팀)과 비교, 시즌 환산은 현재 경기당 승점 × 시즌 경기 수",
                  "팀 xG = API-Football 경기별 기대득점(xG 3경기 이상 팀만 순위) · 포메이션 = 선발 위치(grid)로 복원",
                  _TM_NOTE],
    })


@app.route("/api/league/<code>/team-xg")
@cached_response(ttl=1800)
def league_team_xg(code):
    """팀 xG 표 (2026-11-25) — API-Football 경기별 팀 기록(match_team_stats). 경기당 xG 득/실·차, 득점−xG, 실점−xGA,
    슈팅·박스 안 비율·점유율. 시즌 = 리그 DB season_id."""
    cfg, err = _validate_league(code)
    if err:
        return err
    sid = _league_season_id(cfg, request.args.get("year"))
    with get_league_db(code) as conn:
        games = _team_xg_games(conn, [t["id"] for t in cfg["tournaments"]], sid)
        names = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM teams")}
    return jsonify(_team_xg_payload(games, names, [
        "xG = API-Football 경기별 팀 기대득점(공급자 모델). 경기당 평균 — 표본이 적은 시즌 초반엔 득점−xG 가 운에 크게 흔들림",
        "박스 안 비율 = 전체 슈팅 중 페널티 박스 안 슈팅 비율"]))


_XG_FORM_N = 5   # 인사이트 '최근 폼' 경기 수


def _team_xg_payload(games, names, source_notes):
    """팀 xG 응답 공통(해외 리그·K리그) — 표·제공률·예측력·하이라이트·기준."""
    rows = _team_xg_table(games, min_games=_XG_MIN_GAMES)
    form = _xg_recent_form(games, n=_XG_FORM_N)
    for r in rows:
        r["name"] = names.get(r["team_id"]) or str(r["team_id"])
        f = form.get(r["team_id"]) if r["xg_for"] is not None else None   # 최근 폼 (2026-12-05, 인사이트 카드)
        r["recent_xg_diff"], r["recent_n"] = (f["xg_diff"], f["n"]) if f else (None, 0)
    with_xg = [r for r in rows if r["xg_for"] is not None]
    cov = _xg_coverage(games)
    val = _xg_predictiveness(_xg_validation_rows(games), min_games=_XG_VALID_MIN_GAMES)
    val.pop("samples", None)
    over = max(with_xg, key=lambda r: r["g_minus_xg"], default=None)
    under = min(with_xg, key=lambda r: r["g_minus_xg"], default=None)
    return {
        "teams": rows,
        "games": len({g[0] for g in games}),
        "coverage": cov,
        "min_games": _XG_MIN_GAMES,
        "form_n": _XG_FORM_N,
        "validation": val,
        "highlights": {
            "best_xg_diff": with_xg[0]["name"] if with_xg else None,
            "over": {"name": over["name"], "value": over["g_minus_xg"]} if over else None,
            "under": {"name": under["name"], "value": under["g_minus_xg"]} if under else None,
        },
        "notes": list(source_notes) + [
            "득점−xG > 0 = 기대보다 많이 넣음(결정력 또는 운) · 실점−xGA < 0 = 기대보다 적게 먹음(골키퍼·수비 또는 운)",
            "xPts(기대 승점) = 경기마다 양 팀 xG 로 승·무·패 확률(독립 포아송 근사)을 구해 3·P(승)+P(무) 합산 — 승점−xPts > 0 은 경기 내용보다 승점을 많이 챙김(운 또는 결정력)",
            f"xG 지표는 xG 가 있는 경기 {_XG_MIN_GAMES}경기 이상인 팀만 — 슈팅 5개 이상인데 xG 0 인 경기는 공급자 오류로 보고 제외",
            f"인사이트 카드: 거품 경고·반등 후보 = 승점−xPts ±3점 이상 · 최근 폼 = 마지막 {_XG_FORM_N}경기(xG 있는 경기) 경기당 xG 차와 시즌 평균의 차 — {_XG_FORM_N}경기는 표본이 작아 참고용 · 4분면 기준선 = 리그 중앙값",
        ],
    }


def _kleague_xg_games(conn, tid, ys, ye):
    """K리그 팀-경기 xG 행(team_xg 12필드) — match_player_stats.expected_goals 선수 합(SofaScore 출처).
    xG 값이 한 명도 없는 쪽은 None(경기는 포함 → 제공률 계산). 박스 안 슈팅·점유율은 없음(None)."""
    rows = conn.execute("""SELECT e.id, e.home_team_id, e.away_team_id, e.home_score, e.away_score, e.date_ts,
                                  m.is_home, SUM(m.expected_goals), COUNT(m.expected_goals), SUM(m.total_shots)
                           FROM events e LEFT JOIN match_player_stats m ON m.event_id = e.id
                           WHERE e.tournament_id = ? AND e.home_score IS NOT NULL AND e.date_ts >= ? AND e.date_ts < ?
                           GROUP BY e.id, m.is_home""", (tid, ys, ye)).fetchall()
    ev, side = {}, {}
    for eid, h, a, hs, as_, ts, ih, xg, nxg, sh in rows:
        ev[eid] = (h, a, hs, as_, ts)
        if ih is not None:
            side[(eid, int(ih))] = (xg if nxg else None, sh)
    out = []
    for eid, (h, a, hs, as_, ts) in ev.items():
        hx, hsh = side.get((eid, 1), (None, None))
        ax, ash = side.get((eid, 0), (None, None))
        out.append((eid, h, 1, hx, hsh, None, None, hs, as_, ax, ash, ts))
        out.append((eid, a, 0, ax, ash, None, None, as_, hs, hx, hsh, ts))
    return out


@app.route("/api/kleague-team-xg")
@cached_response(ttl=1800)
def kleague_team_xg():
    """K리그 팀 xG 표 (2026-11-25) — 해외 '팀 xG' 와 같은 형식. ?league=k1|k2 · ?year= (기본 현재 시즌).
    출처 = 경기별 선수 기록 expected_goals(SofaScore) 합 — SofaScore 차단 기간 경기는 xG 없음(제공률로 표시)."""
    lg = (request.args.get("league") or "k1").strip().lower()
    if lg not in ("k1", "k2"):
        return jsonify({"error": "league=k1|k2"}), 400
    try:
        year = int(request.args.get("year") or _current_season())
    except ValueError:
        return jsonify({"error": "invalid year"}), 400
    ys, ye = _year_range(year)
    conn = sqlite3.connect(DB_PATH)
    try:
        games = _kleague_xg_games(conn, 410 if lg == "k1" else 777, ys, ye)
    finally:
        conn.close()
    names = {t["sofascore_id"]: (t.get("short") or t["name"]) for t in TEAMS if t.get("sofascore_id")}
    out = _team_xg_payload(games, names, [
        "xG = 경기별 선수 기록의 기대득점(SofaScore 모델) 팀 합 — SofaScore 수집이 막힌 기간 경기는 xG 없음(위 제공률)",
        "K리그는 박스 안 슈팅·점유율 미수집(-)"])
    out.update({"league": lg, "year": year})
    return jsonify(out)


@app.route("/api/league/<code>/teams")
def league_teams(code):
    """리그 팀 목록."""
    cfg, err = _validate_league(code)
    if err:
        return err
    with get_league_db(code) as conn:
        tids = [t["id"] for t in cfg["tournaments"]]
        ph   = ",".join("?" * len(tids))
        rows = conn.execute(
            f"SELECT id, name, short_name, primary_color FROM teams WHERE tournament_id IN ({ph}) ORDER BY name",
            tids
        ).fetchall()
    return jsonify([{"id": r[0], "name": r[1] or "", "shortName": r[2] or "",
                     "color": r[3] or "#888"} for r in rows])


if __name__ == "__main__":
    app.run(debug=True, port=5000)
