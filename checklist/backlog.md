# Backlog — Today Tactics

> 작업 끝나면 이 파일을 업데이트해 항목을 옮기거나 삭제. 시간순 기록은 `work-log-YYYY-MM-DD.md`.

---

## 🔴 P1 — 가치 큰 단기 작업

### [x] 🧩 K1 과거 시즌 경기(events) 누락 백필 (2026-11-10 시즌 리뷰 작업 중 발견 → 같은 날 2023~ 적용, 2022 이전은 사용자 결정으로 제외)
- ✅ `crawlers/backfill_missing_events.py --years 2023 2024 2025 --apply`(사용자 승인, 백업 `/home/rocky/players_pre_events_backfill_20261110.db`): 경기 248건 추가(2023 K1 43·K2 111, 2024 K1 29, 2025 K1 67·K2 1) + 리그 라벨 교정 44건(K2로 저장된 K1 경기). 미해결 3 = K2 PO(SofaScore에 없음). 결과: 2023 K1 232/232, 2024 230+PO4/232, 2025 228+PO5/232, K2 각 시즌 공식 대비 PO 차이만. STEP 26 재분류로 승강 PO 6건 → 9410.
- 후속 수집(백그라운드 `/home/rocky/followup_2023.sh`): mps(K1·K2 2023~) · 공식 득점/카드/교체 · 라인업 복원 · PK 보정 · 패스 네트워크 · 공식 선수 기록 · 선수 ID 매핑 · 캐시 무효화. 히트맵은 기존 2023~ 수집 종료 후 재실행.
- **사실**(운영 DB vs 공식 일정 `kleague_schedule` 종료 경기): K1 2023 149/232 · 2024 200/232 · **2025 158/232** · 2026 210/210. K2 2024~2025·2026은 완비. 팀별 경기 수도 들쭉날쭉(2025 K1 16~38).
- **파급**: 과거 K1 시즌 순위·시즌 리뷰(경고 표시 중)·K1 백테스트(2024·2025 n이 실제보다 작음)·과거 시즌 인사이트·히트맵/선수 기록(경기 자체가 없음).
- **할 일**: 공식 일정 ↔ events 대조로 누락 경기 목록 → SofaScore 시즌 경기 목록(`unique-tournament/410/season/{sid}/events`)에서 같은 날·같은 대진 ID 찾기 → events 삽입 + `kleague_event_map` → mps 백필·히트맵(공식) 수집. 크롤 파이프라인·대량 쓰기 = Red(사용자 확인).

### [ ] 🗺 K1 과거 시즌(2020~2025) 히트맵 백필 (2026-11-10 전체 점검에서 발견) — 2023~ 공식 API로 진행 중(11/10)
- **사실**: 선수-경기 기준 히트맵 결측 K1 2020 96% · 2021~2024 95% · 2025 97% (K1 약 850경기·2만 명-경기). K2는 2024~2025 거의 완비, 2026은 양 리그 완비. → 히트맵 탭 '전 시즌'·선수 장기 동선 비교에서 K1 과거가 비어 있음.
- **선택지**: ①SofaScore `fetch_event_heatmap.py <ids>` 일괄(현재 히트맵 API는 열려 있음, 약 2만 요청 — 차단 위험·수 시간) ②K리그 공식 `collect_kleague_heatmap.py --since 2020-01-01`(SofaScore와 같은 원천 확인됨, 과거 시즌 공개 여부 먼저 표본 확인) ③현 상태 유지 + 화면에 '과거 K1 히트맵 없음' 안내. 운영 DB 대량 쓰기 = 사용자 확인 필요.

### [x] 🔁 SofaScore 경기 ID 재생성 자동 감지 STEP 편입 (2026-11-10 등록 → 같은 날 구현)
- ✅ update_data **STEP 29**(STEP 2 직후·라인업/mps 앞): `remap_event_ids.py --detect --apply --days 120`. mps 없는 최근 120일 종료 경기만 SofaScore 확인(대상 0이면 브라우저 미기동), 404 + 같은 홈·원정·±3일·같은 스코어 **유일 후보만** 교체, 403이면 exit 3(차단 = 판정 불가). 예정 경기 중복은 **로그 경고만**(삭제는 사람이 판단). 검증: 교정 DB → 0쌍, 미교정 DB dry-run → 16쌍, 운영 교정 전 백업 → 중복 2건 보고·현재 DB 0건.
- 용인FC 16경기가 SofaScore에서 새 ID로 재생성돼 시즌 내내 mps·히트맵 미수집이었다(11/10 `crawlers/remap_event_ids.py`로 교정, 상세 work-log 11/10).
- 할 일: update_data에 `remap_event_ids.py --detect --apply` STEP 추가(STEP 4·5 mps 백필 **앞**), 예정 경기 중복(구 ID 404 + 새 ID 존재) 정리 로직 포함 여부 결정(삭제 = Red). 크롤 파이프라인 변경 = Red → 사용자 확인.

### [x] 🔍 K1 예측 시즌 간 불안정 — 2024 기준선 미달 (2026-11-10 발견 → 같은 날 '알려진 한계'로 종료)
- **종료 근거(11/10 구간 분석)**: 시즌 4분기별 K1 2024 적중률 Q1 43% · Q2 32% · Q3 26% · Q4 48% — **시즌 초 이력 부족 가설 기각**(이력 4경기인 Q1이 오히려 양호). 무승부 예측 과다가 시즌 내내 지속(분기별 17~22번 vs 실제 9~14). 2024 K1 무승부율 23%로 2026(34%)보다 크게 낮음 → 고정 draw_boost가 고무승부 시즌에 맞춰진 탓. 무승부율은 시즌 간 지속성이 낮아 사전 보정 불가(직전 228경기 무승부율 비례 보정은 2024를 30.9%로 오히려 악화). → 홈 이점 롤링(적용)까지가 사전 정보로 할 수 있는 최선. 예측 배너의 '기준선 대비' 표시가 이 한계를 사용자에게 드러냄.
- **사실**: K1 2024 rolling 194경기 — 모델 32.0% vs 항상 홈 승 45.9%, Brier skill −4.4%. 무승부 예측 93건 vs 실제 45건(draw_boost 0.19가 홈 강세 시즌에 과다). 2025는 43.3% vs 승점률 43.9%(동률), 2026 표본 밖(5/28~) 43.0% vs 34.2%.
- **할 일(오프라인 분석 먼저)**: 시즌별 draw_boost·home_adv 고정값 대신 rolling 무승부율·홈 승률로 보정하는 안을 2023~2025 walk-forward로 검증. 알고리즘 변경 = **Red**(사용자 확인 필수).
- ✅ 2026-11-10 **홈 이점 롤링 적용**(3시즌 40.1→43.1%, Brier 0.2185→0.2171). 무승부 보정 롤링(직전 무승부율 비례)은 2024 악화로 기각, 0.14 고정은 낙관 편향·무승부 미예측으로 보류.
- 남은 것: K1 2024 여전히 홈 승 기준선 −8.8%p(무승부 과다 78/45). 다음 후보 = 시즌 초 이력 부족 보강(K1 학습 기간에 직전 시즌 포함 여부 점검) · 무승부 확률을 argmax 대신 '근소 차이면 무' 규칙으로 표시하는지 UX 검토.

### [x] 📊 예측 모델 검증 리포트 (2026-11-09 등록 → 2026-11-10 구현, 상세 `checklist/work-log-2026-11-10.md`)
- **왜**: 예측·시즌 시뮬 확률이 단순 기준선을 이긴다는 근거를 확인한 적 없음(P4). 확인 전엔 화면 확률을 '참고용'으로 봐야 함.
- **할 일**: 시즌별(2022~2026) 적중률·Brier·log loss를 기준선 3종(항상 홈 승 / 순위·승점 높은 팀 승 / 리그 평균 승무패 분포)과 비교 → 예측 화면에 "기준선 대비 ±X%p" 배지·툴팁. 기준선을 못 이기면 표시 문구 하향.
- 리스크: 예측 알고리즘 자체 변경은 Red(스포츠 도박맨 오버라이드) — 검증·표시만이면 Yellow.
- 후속 후보: 심화 인사이트 '★ 유의' 다중검정(BH-FDR) 전 카드 일관 적용 점검.
- 상세: `checklist/work-log-2026-11-09.md` '전체 점검'.

### [x] ~~K2 PO·승강 PO 경기가 K1(tournament_id=410)으로 저장됨~~ — 2026-11-03 해결 (사용자 위임 → 선택지 ②를 데이터 교정 방식으로)
- **해결**: `crawlers/reclassify_playoffs.py`(update_data **STEP 26**, 멱등)가 시즌별로 '410 경기 수가 리그 최다의 25% 미만인 외부 팀'이 낀 410 경기를 `tournament_id=9410`(합성 'K리그 PO')으로 옮긴다. 시즌 최다 20경기 미만이면 판정 보류(개막 직후 오분류 방지). 삭제가 아니라 이동이라 대회 무관 화면(선수 경기 목록 등)엔 남는다. H2H는 `kleague_h2h.json` 기반이라 영향 없음(PO 포함 유지).
- 로컬 결과: 2022(5)·2024(4)·2025(5) = 14건, 실제 PO 일정과 전부 일치, 정규 경기 오탐 0. K1 2022·2025 랭킹에서 당시 K2 팀 제거, 제주 2025 39→37경기, 2026 응답 불변. `qa_check` 'K1(410)에 PO 경기 잔류 0' 추가.
- **운영 반영**: 배포 후 다음 월 05:00 크론(STEP 26)에서 자동 적용. 즉시 반영하려면 서버에서 `./venv/bin/python crawlers/reclassify_playoffs.py --apply` 후 캐시 세대 갱신(또는 재시작).
- 아래는 발견 당시 기록.
- **사실**: 2025 K2 PO(부천-성남 11/30, `15154634`)와 승강 PO 4경기(`15167982`·`15167983`·`15168024`·`15168025`, 12/3~12/8)가 `events.tournament_id=410`이고, mps가 경기당 36행 들어 있다. K1 2025 집계에 부천(3)·성남(1)·수원삼성(2)이 K1 팀처럼 섞인다. `EXCLUDED_EVENT_IDS`에는 슈퍼컵 1건뿐이다.
- **2026 영향(예상)**: 11월 말~12월 PO가 또 410으로 들어오면 K1 순위·league-rankings·팀 분석·패스 허브·경기 요약 '순위 변동'·예측 standing이 오염되고 K2 팀이 K1 표에 나타날 수 있다.
- **선택지**: ① 2025 5건을 `EXCLUDED_EVENT_IDS`에 추가하고 2026 PO는 발생 후 수동 추가(빠름, 반복 작업) ② 수집 단계(`sync_results_to_events`/공식 API meet 코드)에서 PO를 별도 tournament로 분리(근본 해결, 크롤 로직 = Red) ③ 정규 라운드 종료일 이후 경기를 리그 집계에서 제외. H2H에는 PO를 포함할지도 함께 결정.
- 리스크 등급: 통계 정의·마스터 데이터 = **Red**(사용자 확인 필수).

### [x] 🔒 CSP `'unsafe-inline'` 제거 + 공개 쓰기 API 남용 제한 (2026-11-03 보안 점검 후속)
- ✅ 코드 완료(2026-11-04 커밋): 인라인 스크립트·핸들러 제거, CSP `script-src` 축소, 파일 개수 상한·기본 스쿼드 삭제 금지, nginx 쓰기 빈도 제한. **운영 nginx 반영 완료(2026-11-03 15:20, 사용자가 root 콘솔에서 실행 — rocky는 wheel 아님·sudo는 앱 재시작만 허용이라 직접 불가)**. 다음에 nginx를 바꿀 때도 root로: `sudo cp /opt/today_tactics/deploy/today_tactics.nginx /etc/nginx/conf.d/today_tactics.conf && sudo nginx -t && sudo systemctl reload nginx`. 반영 후 `curl -sI https://suwon.today-tactics.co.kr/ | grep -i content-security`로 확인. 앞으로 템플릿에 인라인 `<script>`·`on*=` 속성을 넣으면 운영에서 동작하지 않음(qa가 잡음).
- 11/3에 저장형 XSS 경로(saves·squads·player-status 서버 검증 + 화면 125곳 이스케이프)는 막았지만, nginx CSP가 `script-src 'unsafe-inline'`이라 이스케이프 누락이 한 곳이라도 생기면 다시 실행된다. 인라인 이벤트 핸들러(`onerror=` 등)와 인라인 `<script>`를 걷어내고 CSP를 `'self'`로 좁히는 것이 근본 대책.
- 공개 모드라 누구나 스쿼드·저장을 무제한 생성 가능(요청당 512KB 제한만) — 필요하면 IP당 빈도 제한 또는 파일 개수 상한.

### [x] ⏱ 공식 API 미공개분 주중 재수집 크론 (2026-11-09 등록 → 같은 날 구현)
- ✅ **구현**: `update_data.py --official-only` — STEP 21·22·25·27·28·24 + 감사 20만 실행(`OFFICIAL_STEPS`), 캐시 세대 마커·무효화·종료 코드(0/2)는 전체 실행과 동일. `--skip-heatmap`과 조합 가능(24 제외). 실제 크롤러 없이 STEP 선택만 dry-run 검증.
- ✅ **운영은 선택지 ②(crontab)** — 확인 결과 운영은 내장 스케줄러가 아니라 crontab으로 돈다(서비스 `FLASK_DEBUG=0`이 문자열이라 `_scheduler_loop` 미기동). 추가할 줄: `0 5 * * 2 cd /opt/today_tactics && venv/bin/python update_data.py --official-only >> /var/log/today_tactics/update.log 2>&1` (화 05:00 — 토·일 경기는 월요일 중 공개).
- 수요일 경기는 다음 월요일 정기 실행이 채움(공백 ≤4일)이라 주 1회 추가로 충분.
- 아래는 등록 당시 기록.
- **문제**: 정기 크론이 주 1회(월 05:00)인데, K리그 공식 API의 히트맵·패스 네트워크·PK 슈팅·선수 경기 기록은 경기 1~2일 뒤 공개된다. 그래서 토·일 경기는 월요일 실행 때 '미공개'로 남고 **다음 주 월요일까지 화면에 비어 있다**(11/9 실행: 히트맵 미공개 10·패스 네트워크 7·PK 28).
- **안**: 화(또는 수) 새벽에 공식 API STEP만 도는 가벼운 실행 추가 — STEP 21·22·24·25·27(+28 매핑) + 캐시 무효화. SofaScore STEP은 제외(차단 중이라 시간만 소모).
- **구현 선택지**: ① `update_data.py`에 `--official-only` 플래그 + `main.py` `_scheduler_loop`에 화요일 슬롯 ② 운영 crontab에 별도 한 줄. ①이 캐시 무효화·`last_result` 기록을 재사용해 일관적.
- 리스크: 스케줄러·수집 파이프라인 변경 = **Yellow~Red**(사용자 확인 후 구현). 공식 API 호출량 증가(STEP 27이 회당 ~500 호출) — 빈도 주 2회면 무리 없음.

### [ ] 2027 시즌 연도 전환 준비 (2027 개막 전, 2026-11-03 점검) — 코드 하드코딩은 2026-11-10 처리
- ✅ **2026-11-10**: `main.py` `_current_season()`(DB 마지막 종료 K1/K2 경기 연도, 10분 캐시 — 1~2월 비시즌엔 2026 유지, 2027 첫 경기 종료 시 전환) + `_season_window(n)`. 엔드포인트 기본 `year` 12곳·`CURRENT_YEAR`(import 시점 고정) 제거·모델 학습 창(K1 3시즌·K2 2시즌, SQL은 `?` 바인딩으로)·워밍업 URL 5곳·공식 기록 판정(`>= 2025`). JS는 `<body data-season>` → `ttSeason()`(app·insights·prediction, 시즌 칩 = 현재·-1·-2·전체). 승강 PO 카드는 `_PO_RULES_SEASON="2026"` 이외 시즌엔 비활성(규정 재확인 전 잘못된 대진 방지).
- ✅ **2026-11-15**: 파이프라인 연도 자동 전환 — `update_results_2026.py`(YEAR=현재 연도) · STEP 16 `--years`(현재 연도) · `fetch_next_round.py`(대상 팀 '올해 1/1~' → '최근 300일' — 1월에 팀 목록이 비어 다음 일정 수집이 멈추는 문제 방지). **파일명(`*_2026.json`)은 참조처가 많아 유지**. 주의: 2027 경기가 `kleague_results_2026.json`에 섞여 들어감(`/api/results`·`sync_results_to_events.py`는 날짜 기반이라 문제없음 확인, 프론트 `/api/results` 소비처는 2027 첫 경기 후 확인 필요).
- ✅ **2026-12-20**: 일정 조회 기본 연도 `_games_year()` — 달력 연도에 공식 일정(kleague_schedule)이 있으면 그 해, 없으면 직전 해(1/1에 라운드·다음 경기·시즌 시뮬이 빈 화면 되는 것 방지, 2027 일정이 올라오면 자동 전환) · `/api/match-prediction` 통계 연도 `now_year`=`_current_season()`. 승강 PO 시나리오 기능은 제거(`_PO_RULES` 갱신 항목 소멸).
- ✅ **2026-12-20 K2 준PO·PO 분리**: 승강 PO는 410(→9410)이지만 K2 준PO·PO는 정규(777)·round 35~36으로 저장돼 K2 순위·시즌 리뷰에 섞였음 → `reclassify_playoffs.py`에 `find_k2_playoffs`(정규 라운드 뒤 부분 라운드 판정, 공식 일정 미종료 정규 경기가 남은 시즌·라운드 6경기 미만 시즌은 보류) 추가, 운영 적용 3건(17659054·17659055·17684912 → 9410, 스냅샷 `/home/rocky/players_before_k2po_20261220_2248.db`). 적용 후 이랜드 3위 32경기 61점·대구 4위 60점 = 공식 일치. 롤백: 위 3건 `tournament_id=777` 복원. QA에 'K2(777) 준PO·PO 잔류 0' 추가.
- ✅ **이적 소식 팀 귀속**: '서울E'(이랜드 약칭)가 FC서울로 붙던 것 교정.
- 🔎 **2026-12-20 선수 데이터 파이프라인 점검(읽기 전용)** — 결론: **운영은 정상, 2027 대비 추가 작업 불필요**. 운영 `match_player_stats`는 2026-12까지 경기당 약 40행·평점 약 30·K2 xG 약 31(K1 xG만 7~9월 공백, 10월 복구), 월요일 전체 갱신(STEP 4·5 mps 백필 · STEP 11 선수 마스터 · STEP 12 포털 JSON)이 모두 성공. 공식 기록↔SofaScore 매핑 누락 16/890명(출전 0.86%), 소속 불일치 17/770(대부분 김천 상무). 신규 선수 등록은 STEP 11이 운영에서 동작(차단 범위는 라인업·히트맵 위주).
  - **비상 대책용 대조표(SofaScore가 운영에서도 막힐 경우)** — 같은 경기·선수 58,939쌍 비교(공식 `kleague_player_match` ÷ `match_player_stats`): 출전분 r=.99(공식은 추가시간 포함 ×1.10) · 골 .99 · 도움 .93 · 슈팅 .96 · 패스 .98 · 패스 성공 .99 · 공중볼 .84 → **그대로 대체 가능**. 평점 vs 공식 point r=.61(규모 .98, 근사치) · xG 공식은 2023~25 일부만·**2026 0건** → ST `xg90` 가중은 재배분 필요 · 키패스 r=.72(×0.77) · 태클 r=.35(×2.05)·인터셉트 .23·클리어링 .32·블록 .50·듀얼 .28(정의가 달라 규모·순위 모두 다름 — 대체 시 같은 출처끼리만 백분위, 2026↔2027 직접 비교 금지).
  - ✅ **경남 이슈 해결(2026-12-20)**: 12/14 STEP 13 로그의 `[경남] 선수 0명` 원인 = `fill_korean_names.py` 하드코딩 팀 목록의 경남 sofascore_id 오타(7641, 정답 22020) → 경남 78명 중 name_ko 없음 17·키 없음 2가 백필에서 계속 제외. ID 수정(다음 월요일 크론 STEP 13이 자동 보충) + `analysis/verify_team_ids.py`(main.py TEAMS 기준 하드코딩 불일치 검사, 현재 0건) 추가. 포털 JSON의 경남은 39명으로 정상이었음.
- 🧭 **방향 전환(2026-12-20 합의)**: 목표 = 포트폴리오 → **K리그 팬이 쓰는 서비스**(포트폴리오로서도 '실사용 서비스'가 강점). 우선순위 ① **모바일 우선 + 팬 첫 화면**(홈 탭 ✅ 12/20: 내 팀 선택·기억, 다음 경기+예측, 시즌 한눈에, 이적 소식) ② **데이터 출처 정리**(공개 서비스면 SofaScore 스크래핑 의존을 공식 API 중심으로 — 대조표는 위 항목) ③ **공유·유입**(OG 링크 미리보기·예측 카드 공유·검색 노출). 공개 시점(개막 전/시즌 중)은 사용자 미정.
  - ✅ **모바일 전술판 캔버스 수정(12/20)**: 원인 = 세로 배치(≤768px)에서도 툴바·벤치의 전체 폭을 캔버스 폭에서 뺌 → 세로일 땐 빼지 않음 + `touch-action:none`. 390px에서 342×221. **알려진 모바일 이슈(남음)**: 후보 표(영입 추천)는 폰에서 오른쪽 열이 가로 스크롤. 홈 이후 모바일 우선 작업 후보.
  - ✅ **팀별 공유 링크(12/21)**: `/?team=<id>` → 서버가 TEAMS 허용 목록일 때만 팀별 OG 메타 렌더, 이미지는 `static/img/og/<id>.png`(29장, `analysis/make_og_images.py`로 로컬 생성 — 서버에 Pillow·한글 폰트 없음, 이미지에 데이터 없음). 팀·엠블럼이 바뀌면 스크립트 재실행 후 커밋. 홈에 '공유'(모바일 공유창/클립보드)·'내 팀으로 설정' 버튼. 카카오 스크랩 캐시는 개발자도구에서 초기화 필요.
  - ✅ **2027 팀 소속(12/21)**: main.py `SEASON_LEAGUE_CHANGES`(2027: 수원·수원FC·대구→K1, 김천→K2) + `_leagues_for_season`. `TEAMS.league`=2026 기준 유지, `_current_season()`이 2027이 되면(첫 경기 종료 후) `_sync_team_leagues`가 자동 전환(전환 때 캐시 비움). 미리보기는 `/api/teams?season=2027`. 홈 '2027 시즌 미리보기' 배너는 현재↔2027 소속이 다를 때만 표시(전환 후 자동 소멸). 2028 승강은 표에 연도 항목 추가. **미확인**: K1 14팀·K2 15팀 구성(PO 결과 외 추가 승강 없음 가정) — 공식 발표로 확인 필요.
  - ✅ **데이터 출처 조사·문서화(12/21)** → `docs/data-sources.md`. 핵심: ① `match_player_stats`가 허브(49개 라우트) ② 예측은 xG 없으면 득점으로 대체되는 폴백이 이미 있음 ③ 공식으로 바로 대체 가능한 지표(출전·골·도움·슈팅·패스·공중볼)와 불가능한 것(xG·슛맵·평균 위치·몸값, 태클 등) 분류 ④ **약관(SofaScore·kleague.com·Open-Meteo)은 사람이 확인해야 함** — 결과에 따라 후속(출처 표기→공식 전환→폴백 설계→SofaScore 전용 기능 공개 여부) 순서 결정.
  - ✅ **자체 QA·최적화(12/21)**: JS 216건 통과 · 운영 8탭×3엔진 콘솔 오류·실패 요청 0 · 가로 넘침 0. 성능: Pretendard 정적→**동적 서브셋**(폰트 3.0MB→0.34MB, FCP +40ms) · 첫 화면 DCL 0.17s. 접근성: 입력 라벨 2·히트맵 alt·터치 대상(칩·리그 버튼 36px, 즐겨찾기 별 히트영역). **참고**: 로컬 `qa_check.py` 4건 실패는 코드가 아니라 로컬 DB에 몸값 연결·주발(TM 보완) 데이터가 없어서 — 운영 GET으로 같은 조건 4/4 충족 확인. ⚠️ `qa_check.py`는 POST/DELETE(쓰기 잠금) 항목이 있어 **운영 대상으로 돌리지 말 것**. 미적용: 엠블럼 PNG(29개 488KB) 256색 변환은 알파 가장자리 오차로 보류 · API 첫 호출(워커별 콜드 캐시) 최대 ~0.6s.
  - 🔎 **공식 지표 전환 사전 비교(12/21)**: 선수 리포트는 이미 공식 우선(11/04). 득점 3출처 대조 결과 **공식 원본 골은 -5%(추가시간 득점 누락)라 전환하면 순위가 틀림** → 전환 보류. 대신 후보: 득점·도움 순위를 `goal_events` 기준으로(SofaScore 중단 시에도 갱신) — 상세 `docs/data-sources.md` 3-1. 스탯 계산 변경이라 승인 후 진행.
- **2026 승강 결과(확정)**: K1 → K2 강등 = 김천(자동). K2 → K1 승격 = 수원삼성(1위)·수원FC(2위)·대구(승격 PO 우승). 광주(K1 12위)는 승강 PO에서 이랜드에 합산 3-2로 잔류. → 2027 K1 = 기존 11팀 + 3팀(14팀 여부는 연맹 공지 확인), `TEAMS` league 변경은 **2027 개막 직전**(지금 바꾸면 2026 시즌 리뷰·순위 화면의 리그 소속이 틀어짐, Red·사용자 확인).
- **남은 것(시즌 종료 후)**: ①~~파이프라인 파일명~~(연도 로직은 처리, 파일명만 유지) `update_results_2026.py`·`kleague_results_2026.json`·`kleague_players_2026.json`·`fetch_next_round.py`의 `2026-01-01`·STEP 16 `--years 2026` ②승강 결과로 `TEAMS` league 변경(마스터 데이터 = Red) ③2027 승강 규정 확인 후 `_PO_*` 갱신 ④`_fetch_k1/k2_all_games` 기본 연도는 달력 연도(1월부터 2027 일정 조회) — 2027 일정 공개 시점 동작 확인.
- 하드코딩 '2026': `main.py` 41곳(엔드포인트 기본 `year="2026"` 다수, `_warm_cache` URL, 다년도 IN 목록 `('2024','2025','2026')`), JS 18곳(`app.js` 8·`insights.js` 5·`prediction.js` 4·`k2heatmap.js` 1), 파이프라인 `update_results_2026.py`(→ `kleague_results_2026.json`)·STEP 16 `--years 2026`·`fetch_next_round.py`의 `2026-01-01`.
- 승강 결과로 `TEAMS`의 league 필드·스쿼드 파일 변경 필요(마스터 데이터 = Red).
- 비시즌 자체는 안전: `audit_collection_gaps.py`는 공백을 '마지막 종료 경기' 기준으로 재므로 경기가 없어도 오탐하지 않음. 크롤러들도 경기 0건일 때 명시적 실패 코드를 내지 않음(예외 발생 시는 별개 — 첫 비시즌 크론 로그 확인 권장).

### [ ] 🚨 SofaScore 수집 중단 (2026-08-02~) — 조용히 실패 중 (2026-11-01 발견)

**증상**: 경기 요약 카드 타임라인 공백 조사 중 발견. K1·K2 모두 득점/카드/교체 incidents·라인업·슈팅맵·평균 위치·히트맵이 **2026-08-02 경기 이후 0%** (`python analysis/audit_collection_gaps.py`). 예외: K1 선수 스탯(평점)만 10-24까지 94~96% 유지, K2는 mps까지 전부 중단. (6월은 휴식기라 경기 없음.)
**직접 원인(확정)**: SofaScore API가 `403 {"error":{"code":403,"reason":"challenge"}}`(봇 차단 챌린지)를 반환. 2026-11-01 로컬 Playwright(크롤러와 동일 방식)로 incidents/lineups/shotmap 전부 403 — **이전에 수집 성공했던 8월 경기도 동일**하므로 경기 문제가 아니라 접근 차단. (운영 서버의 현재 응답은 SSH 미접속이라 미확인 — 로컬 덤프 기준 판단.)
**왜 몰랐나(구조 결함)**: `collect_goal_incidents.py` 등이 응답 `null`이면 `skip`만 하고 **exit 0** → `update_data.py`가 `STEP OK`로 보고. STEP 3~19는 `fail_ok=True`라 실패해도 계속 진행.
**파급**: 2026 xG 커버리지(K1 72%·K2 60%), 세트피스 프로필의 슈팅 대체, 교체·득점 타임라인, 경기 요약 카드 타임라인 공백, 스카우팅 요약 경고 — 모두 이 중단의 결과이며 **시즌이 진행될수록 악화**. 과거 시즌(≤2025, 2026-07까지) 분석은 영향 없음.

**방침 / 선택지** (사용자 결정 대기):
1. ✅ **가시화 — 2026-11-01 적용 (사용자 승인)**: ①`crawlers/fetch_health.py` — 크롤러 5종(incidents·lineups·avg-positions/shotmap·mps 백필·heatmap)이 본 수집 전에 **같은 엔드포인트로 1건 probe**해 403이면 즉시 `exit 3`, 5건↑ 시도에 성공 0이면 `exit 3`(우회 아님, 감지만). ②`update_data.py` — `run_step`이 fail_ok여도 실패를 `failures`에 집계(기존엔 항상 '모든 STEP 정상'), 종료 코드 0=정상/1=치명(STEP 0~2)/**2=부분 실패**, 부분 실패여도 캐시 무효화 유지, 마지막에 STEP 20 `audit_collection_gaps --summary-only`. ③`main.py` 스케줄러 — 종료 코드 2를 `last_result="partial"`로 기록(캐시 초기화·경기 추가 반영은 정상 수행), ④헤더 신선도 배지에 `⚠ 일부 미수집` 표시. 모의 실패 주입으로 종료 코드·캐시 동작 3개 시나리오 검증, 실제 차단 환경에서 크롤러 4종 exit 3 확인.
   - 알려진 잔여: `fetch_event_heatmap.py`는 대상을 `match_lineups`/mps에서 유도해, 라인업이 비면 "이미 모두 수집됨"(exit 0)이라고 오인 보고 — 라인업 차단의 연쇄 증상(근본 해결은 소스 복구).
2. ✅ **소스 대체 — K리그 공식 API로 득점·카드·교체 복구 구현 완료 (2026-11-01, 사용자 승인)**
   - **발견**: `kleague.com` 경기 페이지가 내부적으로 호출하는 JSON API `POST /api/ddf/match/*.do` (form: year, meetSeq, gameId — 값은 `kleague_event_map`에 이미 있음). 7~10월 K1·K2 **전 경기 100% 매핑**, SofaScore 차단과 무관하게 동작(기존 `getScheduleList.do`와 같은 계열).
   - **`matchInfo.do`** = 전·후반 이벤트 피드: 득점·**도움**·경고·퇴장·교체(IN/OUT, 일반/부상 구분)·자책골·유효슈팅·파울 + 팀 K-ID·선수 K-ID·등번호·이름·시각. **SofaScore 수집분과 8경기 대조 결과**: 득점자 이름 8/8 일치·득점 수/팀 일치, 카드·교체는 종류·팀 일치하고 **공식이 더 완전**(SofaScore에 빠진 교체 2건·경고 1건 보유). 시각은 득점 ±1분, 교체는 SofaScore가 1~3분 늦게 기록하는 체계 차이 → 시기 혼합 시 교체 전후 15분 분석에 ≤3분 오차.
   - **복구 가능**: 득점/카드/교체 incidents(→ 경기 요약 타임라인·교체 효과·카드 분석), 도움, 팀 스탯(`matchRecord.do`: 슈팅·유효슈팅·코너·파울·점유율·오프사이드·카드), 시간대별 점유(`possession.do`).
   - **복구 불가(공식 API로는)**: 슈팅맵 좌표/xG, 평균 위치, 히트맵, 선수 평점·상세 스탯 — `getShootData`·`getHeatmapData`·`getMatchRecordAllDetail`은 빈 응답, `getMatchRecordPlayerDetail`은 500. → xG 기반 분석의 2026 공백은 이 경로로 해결되지 않음.
   - **신규 가능성**: `getPassData.do` = **선수 간 패스 행렬 + 포지션 맵**(패스 네트워크). P3 '패스맵 미공개' 판단 재평가 대상.
   - **구현 결과**: `crawlers/collect_kleague_events.py` (기본 dry-run, `--apply` 저장, `--compare N` 대조) + `update_data.py` STEP 21(STEP 16 매핑 직후, fail_ok). 대상=SofaScore 이벤트 데이터가 전혀 없는 종료 경기만, 경기 단위 트랜잭션·`INSERT OR IGNORE`, **득점 이벤트 스코어가 공식·DB 스코어와 다르면 그 경기는 저장 안 함**, 요청 간격 0.4s. 자책골 저장 규칙은 SofaScore 수집기와 동일(`is_home`=득점 인정 팀, `team_id`=자책한 선수 팀). **대조 80경기: 득점 수 80/80·득점자명 79/80(외국인 표기 차)·선수ID 220/220·카드 75/80·교체 71/80(공식이 더 완전)**. 로컬 적용: **157경기, 득점 +412·카드 +530·교체 +1,495**, 재실행 0건(멱등), 무결성 불일치 0, 응답 실패 0. 감사 결과 K1·K2 득점/카드/교체 공백 0~1일.
   - **한계**: ①시각은 clock 분(득점·카드 ±1분, 교체는 SofaScore보다 1~3분 이르게 기록 — 시기 혼합 시 교체 전후 15분 분석에 ≤3분 오차) ②PK 구분 없음(`is_penalty=0`) ③선수 ID 해석률(8/3 이후): K1 득점 98%·카드 99%·교체 OUT 99%, **교체 IN 63%, K2 43~54%**(K2 최근 mps 없음, `players.name_ko`가 외국인에서 중복 → 모호하면 NULL, 이름은 항상 저장) — supersub 등 선수ID 기반 분석은 일부 과소집계 ④도움은 파싱만 하고 저장 테이블 없음(향후 확장 가능).
   - **⚠ 정정(2026-11-01, 타당성 점검 후)**: 위 "복구 불가/빈 응답" 결론은 **호출 파라미터 오류**였다. 공식 API는 엔드포인트마다 필드명이 다르다(`matchInfo`·`matchRecord`는 `year/meetSeq/gameId`, **`getPassData`는 `year/meetSeq/gameId`+`homeTeam/awayTeam`(K-ID) multipart**, **`getShootData`는 `MEET_YEAR/MEET_SEQ/GAME_ID`+`homeTeam/awayTeam` multipart**, **`getMatchRecordPlayerDetail`은 `MEET_YEAR/MEET_SEQ/GAME_ID/TEAM_ID/PLAYER_ID` multipart**). 응답 키가 비어도 resultCode=200이라 오판하기 쉽다. 올바른 호출 결과:
     - **패스 행렬(`getPassData`)**: 2020~2026 K1·K2 표본 65/65경기 존재. 팀별 선수 간 성공 패스 횟수 행렬(+포지션). 행렬 합계 ↔ SofaScore 성공 패스 상관 1.00(평균 408 vs 378, 시도 452). → **패스 네트워크 분석 가능**.
     - **슈팅(`getShootData`)**: 전 시즌 존재, 좌표·골문 도착지점·시각·선수ID·**공식 xG(`expected_GOAL`, 결측 0~5%)**·`PK/FK` 구분. **단 유효슈팅·블록·골만 수록(빗나간 슛·자책골 제외)**: SofaScore 대비 슈팅 13.6 vs 24.6/경기, xG 합 1.51 vs 2.82. **xG 대체재 아님**(기존 xG 분석에 혼합 금지) — 보완재(골문 도착 분포, PK/FK 보정, 공식 모델 기준 마무리 효율). `PK` 구분으로 `is_penalty` 보정 가능.
     - **선수 상세(`getMatchRecordPlayerDetail`)**: 선수별 경기 스탯(출전분·슈팅·패스 성공·키패스·크로스·듀얼·공중볼·드리블·태클·인터셉트·회수·패스 길이/방향/구역 + `playerPoint` 평점 유사값). `match_player_stats` 대체 후보(경기당 ~22콜). SofaScore 수치와의 정합 검증 미실시.
     - **미확인**: `getHeatmapData`(복잡한 파라미터), `getMatchRecordAllDetail`(응답 비어 있음), 평균 위치.
   - **주의**: kleague.com 데이터 API의 이용약관(상업 이용·재배포) 미확인 — 기존 포털 수집과 동일 리스크 수준이나 서비스 규모가 커지면 리그 측 확인 권장.
   - **🔎 선수 상세 정합 검증 — 2026-11-03 (읽기 전용, 8/2 이전 6경기·선수 176명, 등번호+홈/원정 매칭, 미매칭 10명)**: `getMatchRecordPlayerDetail`을 SofaScore `match_player_stats`와 대조. **결론: 대체재가 아니라 보완재 — `match_player_stats`에 섞으면 안 됨**(90분당·백분위·레이더 왜곡, 분석 지표 변경=Red).
     - 거의 동일(완전 일치 86~100%): 골·도움·파울·피파울·유효슈팅·슈팅.
     - 정의 차이 소폭(±10% 이내 66~100%, 완전 일치 20~68%): 키패스·크로스·공중볼·패스 시도/성공.
     - **정의가 다름(평균부터 상이)**: 태클 1.71 vs 0.74 · 인터셉트 0.95 vs 1.55 · 드리블 시도 0.52 vs 1.16 · 볼 회수 4.91 vs 3.60. 평점 `playerPoint`는 별도 산식(6.60 vs 6.79, SofaScore 평점 아님).
     - **출전분 불일치(원인 미확인)**: 평균 74.8 vs 66.2분, 완전 일치 6% — 정의 차이인지 오류인지 확인 필요(구현 전 선결).
     - 응답은 `playerDetail` 약 112필드(위 외에 패스 방향·구역, 침투패스, 압박 하 볼 컨트롤, `expectedGoal`, `adidasPoint` 등)와 GK용 `playerGKDetail`. 선수당 1콜(경기당 ~22콜).
     - **결정(2026-11-03, 사용자)**: 지금은 구현하지 않음. 이유 — 운영 선수 스탯이 K1 10/24·K2 10/31까지 있어 빈 구간이 작고(큰 공백은 로컬 DB뿐 → 운영 DB 받으면 해결), 정의가 같은 항목은 득점·슈팅 공식 복구로 일부 커버, 시즌 막바지, 표본 6경기로 설계 확정은 이름.
     - **🔁 재검증 — 2026-11-03 오후 (공식 데이터 전환 1단계, 읽기 전용)**: `analysis/verify_kleague_player_detail.py`(수집) + `analysis/analyze_kleague_player_detail.py`(분석). 2023~2026 × K1/K2 층화 40경기, 공식 1,255명 호출 → **응답 1,255/1,255(전 시즌 존재)**.
       - **위 6경기 검증은 매칭이 오염됐을 수 있음**: 공식 상세의 `backNo`·`teamName`은 경기 당시가 아니라 **선수의 현재 값**(예: 2024 대전 박정인 → '부천 9번')이고 mps `shirt_number`도 일부 현재 번호 → 등번호 매칭은 다른 선수끼리 짝지음(아론 28번 ↔ mps 28번 박성현). 재검증은 같은 경기·홈원정 내 **이름 매칭**(1,013명 매칭, 표기 차이 228·동명 14 미매칭 → 실구현 시 공식 ID↔SofaScore ID 매핑 테이블 필요).
       - **출전분 원인 확정 = 정의 차이**: 공식 `minutePlay`는 추가시간 포함 실제 시간(SofaScore 풀타임 90분 선수 → 공식 평균 98.1분, 한 경기 안 풀타임 선수는 같은 값 31/39경기). 교체 선수는 평균 +1.9분. 오류 아님.
       - 정의 같음(완전 일치 ≥90%): 골·도움·슈팅·유효슈팅·파울·피파울. 근접(±10% ≥90%): 키패스·크로스·공중볼 승. 평점은 ±10% 97%지만 산식 다름(상관 0.65).
       - 정의 다름: 경합 승(0.57 vs 3.60)·드리블·태클·인터셉트·볼 회수·클리어링(cutOff)·슈팅 블록 — 섞으면 안 되지만, **과거 시즌까지 공식으로 백필하면 공식 기준 안에서는 일관**.
       - **xG**: 선수 단위 공식 `shot`은 빗나간 슛 포함(722 vs SofaScore 766, 유효 270). 공식 xG는 **2023~2025 슈터의 99%에 존재**(합 46.25 vs 50.50, 상관 0.83) → 경기 단위 `getShootData`(유효슛만)와 달리 xG 대체 가능. **단 2026 시즌은 공식 xG 0/121명(빈 값)** — 현 시즌 xG는 여전히 공백(시즌 후 채워지는지 미확인).
     - **구현 트리거**: SofaScore 차단이 **운영의 선수 스탯(mps)까지** 번질 때(`analysis/audit_collection_gaps.py` STEP 20 감사로 확인). 구현 시 방침: ①별도 테이블(예 `kleague_player_match`)에 공식 값 그대로 저장, 원본 불변 ②화면은 정의가 같은 항목만 '공식 데이터' 표기와 함께 사용 ③정의가 다른 항목은 갱신 중단으로 표시 ④출전분 불일치 원인과 표본(≥30경기) 재검증 선행.
3. **하지 않음**: 안티봇 챌린지 우회(스텔스/프록시 등) — ToS·차단 심화 위험, 정책상 부적절.
**✅ 운영 서버 확인 완료 (2026-11-02, SSH 읽기 전용 + 사용자가 실행한 `update_data.py --days 14` 로그)**:
- **운영의 SofaScore 차단은 부분적**: STEP 20 감사(운영 기준) — 득점·카드·교체·슈팅맵·평균 위치는 정상(공백 0~8일), 선수 스탯은 K1 10/24·K2 10/31까지, **라인업·히트맵만 9/20 이후 막힘(41일)**. 로컬은 8월부터 전부 중단이라 환경별로 차단 범위가 다르다(앞서 '운영도 로컬처럼 전부 막힘'이라 한 것은 부분적으로만 맞았다). 직전 정기 실행(10/26)은 `라인업 없음 {'_status': 403}` 30경기가 전부 `→ OK`로 끝나던 조용한 실패가 확인됨(가시화 적용 후 STEP 3은 `FAIL (exit 3)`로 정직하게 표시).
- **운영 크론**(서버 `crontab`): 월 05:00 `update_data.py --days 14`(로그 `/var/log/today_tactics/update.log`, 일 단위 로테이션 → 로테이션 파일에서 확인), 화 05:00 `update_data.py --official-only`(2026-11-09 추가, 공식 API 미공개분 재수집·같은 로그), 월 02:00 `fetch_next_round.py`, 매일 03:00 `deploy/backup.sh`, 04:00 certbot. 내장 스케줄러는 꺼져 있음(`next_run: null`). 서비스: gunicorn 3 workers, 사용자 `rocky`, 앱 경로 `/opt/today_tactics`, **정식 도메인 `suwon.today-tactics.co.kr`**(루트 도메인은 A 레코드 없음).
- **첫 동기화 결과**(약 40분): STEP 15(포털 formation)가 17분, STEP 22(패스 1,636경기)가 16분. 득점·카드·교체 복구 +41/+49/+141(15경기), 패스 엣지 376,308행(로컬과 동일), 종료 코드 부분 실패(STEP 3·20). 10/31·11/1 14경기 반영.
- **🔎 라인업·히트맵 복구 조사 (2026-11-02, 읽기 전용 · 운영 DB 스냅샷 기준)**:
  - **히트맵 = 공식 `getHeatmapData.do`로 복구 가능**. multipart `MEET_YEAR/MEET_SEQ/GAME_ID/PLAYER_LIST(K-ID, 콤마)/H_GK_PLAYER`(+선택 `PERIOD_ID`) → `data.coordinates[{START_POINT_X, START_POINT_Y, PERIOD_ID, PASS_YN_CD}]`. 좌표는 **경기장 절대좌표(0~100)** → 팀·피리어드별 공격 방향(그 피리어드 GK 평균 x<50 ⇒ 오른쪽 공격)으로 변환: 오른쪽 공격 `(x, 100−y)`, 왼쪽 공격 `(100−x, y)` = SofaScore 좌표계. 방향은 경기마다 다름(4경기 중 1경기 반대) → 경기별 판별 필수. **SofaScore 대조 45명(K1·K2, 2025~26)**: 점 개수 비율 중앙값 0.96, 평균 위치 차 |x| 1.0·|y| 1.5, 분산 비율 1.03/1.05 → 사실상 동일 원천. 공백 기간(9/20~) 표본 12경기 중 11경기 존재(10/31 1경기 0건 — 다음 날 공개 지연 추정).
  - **라인업 = 포털 `kleague_lineup`(선발, 9/20 이후도 100%) + mps 등번호로 SofaScore ID 복원 가능**. 공백 이전 170경기 검증: 선발 일치 3516/3520(99.9%), ID 해석률 94%(공백 기간 92%). 한계: `kleague_lineup`은 선발만(벤치 없음), mps가 없는 경기는 해석 불가.
  - ✅ **구현 + 운영 반영 완료(2026-11-02, 사용자 승인)** — 운영 결과 라인업 52경기 2,093행 · 히트맵 67경기 선수 1,236명 점 52,814개(실패 0, 11/1 7경기 미공개 → 다음 크론) · detail_pos 갱신. 반영 전 백업 `/home/rocky/players_before_recovery_20261102.db`(정상 확인 후 삭제 가능): `crawlers/recover_lineups_kleague.py`(STEP 23) + `crawlers/collect_kleague_heatmap.py`(STEP 24). 둘 다 기본 dry-run·`--apply`·`--compare N`·`--days N`, **데이터 없는 경기/선수만** 채움(SofaScore 원본 불변), 경기 단위 트랜잭션, 신규 원장 `kleague_recovery_log(event_id, kind, player_id, rows)`로 출처 구분·롤백(각 스크립트 docstring에 DELETE 문).
    - 라인업: 선발=포털, 벤치=같은 경기 mps 나머지(엔트리 전원 수록), slot_order=포털 포메이션 라인 인원수대로 깊이 순 묶고 라인 안 left_pct 내림차순, 한쪽이라도 선발 11명 ID 미확정이면 경기 전체 건너뜀. `--compare 120`: 선발 2482/2486 · 벤치 2036/2049 일치. 로컬 적용 52경기 2,093행(재실행 0행), 건너뜀 16(대부분 K2 mps 없음).
    - 히트맵: 선수 매핑은 경기 페이지 히트맵 선수 목록(K-ID·등번호) ↔ mps 등번호, 방향은 홈 선발 GK 피리어드별 평균 x. `--compare 3`(87명): 점 개수 비율 0.96 · 평균 위치 차 |x| 1.8·|y| 2.5(최대 8.6/11.1, 큰 편차는 출전 짧은 교체 선수 — 방향 오류였다면 20~60).
    - 운영 반영 절차: push → 서버에서 `venv/bin/python crawlers/recover_lineups_kleague.py --apply` → `collect_kleague_heatmap.py --apply`(공백 9/20~ 약 60경기, 15분 내외) → `backfill_detail_positions.py`. 이후는 월 05:00 크론이 STEP 23·24로 자동.
- ✅ **🐞 득점·교체·카드 중복 — 수정 + 운영 반영 완료(2026-11-02)**: 원인은 공식 복구가 아니라 `collect_goal_incidents.py` 일반 모드 — '득점·카드 둘 다 있는 경기'만 완료로 보아 카드 0장 경기를 매 실행 재수집하고, SofaScore가 경기 후 시각을 1분씩 정정(82'→81')하거나 교체 IN/OUT 짝·선수 ID를 바꾸면 UNIQUE 키가 달라져 INSERT OR IGNORE를 통과해 누적. 수정: 재수집 시 경기 단위 삭제 후 최신 응답으로 교체(응답 득점 수≠스코어인데 기존 기록=스코어면 유지). 기존 데이터는 `crawlers/fix_duplicate_incidents.py`(dry-run 기본)로 정리 — 로컬: 교체 45행(같은 IN 선수 3분 내 2회)·카드 2행·득점 3행(득점>스코어 경기 한정), 오래된 행 삭제. qa_check 81/81. 운영: 백업 `/home/rocky/players_before_dedup_20261102.db` 후 같은 50행 정리·캐시 무효화 완료, 공개 사이트 경기 요약 득점 타임라인 9→6 확인.
- **미해결(P2)**: ①~~`invalidate_api_cache()`가 gunicorn 워커 1개의 캐시만 비움~~ → ✅ **2026-11-02 해결 · 운영 배포 완료**(운영에서 `/api/cache-invalidate` 후 공개 URL 6회 요청 모두 새 응답 확인): 공유 마커 파일 `.cache_generation`(gitignored)의 mtime을 캐시 세대로 사용. `invalidate_api_cache()`와 `update_data.py` 종료 시 마커 갱신 → 각 워커가 `before_request`에서 최대 2초 간격으로 확인해 `_API_CACHE`·`_GAMES_CACHE`·`_PRED_CACHE`·`_BACKTEST_CACHE`를 비움. 2프로세스 재현 테스트(HTTP 무효화·직접 touch·자기 재무효화 방지) PASS. 다른 워커는 워밍업 없이 첫 요청 때 다시 계산(2vCPU 동시 워밍업 포화 방지). ②STEP 20 감사는 라인업·히트맵 공백이 남아 있는 동안 계속 `FAIL`(부분 실패) — 의도된 경고지만 영구 노이즈이므로 `--max-gap-days`/제외 소스 설정 검토. ③서버 홈에 업데이트 전 DB 백업 `/home/rocky/players_before_update_20261102.db`(약 226MB) — 정상 확인 후 삭제.

### [ ] 분석 보고서 확장 — 사용자 순서: 감독 → 분석가 → 팬 (2026-10-31 결정)

**1) 감독 — 프리매치 상대 스카우팅 한 장 요약** — ✅ 2026-11-01 구현 완료 (미커밋)
- 구현: `main.py` `/api/pre-match-brief?team=&opp=&home=1|0` (내부 호출 재사용, 30분 캐시) + `prediction.js` `renderScoutBriefCard`(경기예측 탭, 우리 팀 홈/원정 토글, 인쇄/PDF) + `style.css` `.scout-brief`. qa_check 39/39 PASS.
- 설계 대비 변경: team-ranking(K2 전용) 대신 match-prediction 순위 재사용 / 선제골 지표 2개는 강점·약점 순위에서 제외(절대 수치와 순위가 어긋나 보이는 모순 방지, ④에서 표시) / "한 줄 결론"→"핵심 결론".
- 부수 수정: `_api_cache_store`가 `(resp, status)` 튜플을 200으로 오인 캐시 → 이후 히트 500 되던 잠복 버그 수정(match-prediction 404 등 기존 경로 포함).
- ✅ **2026-11-15 크로스 브라우저 확인**: Playwright Chromium·Firefox·WebKit 1280px — 콘솔/페이지 에러 0, 6개 섹션 렌더, 홈/원정 토글 동작, 가로 넘침 없음(Edge는 Chromium 엔진이라 Chromium 결과로 갈음, 실제 Edge 앱은 미실행). 인쇄/PDF 미리보기는 미확인.
- 남은 것: 감독 피드백 후 임계값(강점·약점 상위 1/3, 시간대 28% 등) 튜닝, 워밍업 미등록(팀 쌍 의존이라 의도적).
- (원 설계안, 참고)
- 새 API `/api/pre-match-brief?team=&opp=` — 기존 계산 재사용(team-ranking·team-analytics·team-shape·league-rankings·team-insights·goal-timing·match-prediction/h2h). 캐시·워밍업은 기존 방식.
- 구성: ①상대 폼·순위 ②전술 정체성(포메이션/라인) ③강점3·약점3(리그 평균 대비 편차 자동 선별) ④득실 시간대·선제골 영향 ⑤핵심 위협 선수 ⑥우리 팀 대비 상성(H2H·예측) ⑦규칙 기반 한 줄 결론 3개(근거 수치 동반).
- 화면: 경기예측 탭 내 "스카우팅 요약" + 인쇄/PDF. 내 팀 선택 → 상대 선택 방식. 표본<4경기·xG 커버리지 낮음 경고 표시.
- 리스크 등급: 새 API 라우트 = Yellow(구두 확인), 스탯 계산 공식 변경 없음.

- ✅ **2026-11-15 리그 총평 (커밋·미배포)**: `/api/league-season-summary?league=k1|k2&year=` + 팀 탭 > 시즌 리뷰에 **[팀 | 리그 총평]** 토글(`season_review.js` v3, `.sr-mode` CSS). 순위(K1 파이널 A/B)·리그 지표(경기당 득점·홈/무/원정 %)·기록(최다 득점·최소 실점·연승·무패·최대 점수차)·득점/도움/종합 점수 TOP5, 순위표 팀 클릭 → 그 팀 시즌 리뷰. 진행 중이면 '잔여 N경기', 종료되면 자동 '최종'. 과거 시즌 events 누락은 `coverage` 경고(시즌 리뷰와 동일 규칙). Chromium·Firefox·WebKit 확인, qa_check 192/192.
  - ✅ **배포(7a788c8) 후 운영 대조**: K1(210경기·잔여 18)·K2(256경기·잔여 16) 모두 공식 `/api/standings`와 승점·경기·득점·실점·순서 일치, coverage complete. (로컬 DB는 운영보다 1라운드 뒤라 로컬에선 대조 불가했음.)
  - **남은 검증**: 종료 시즌 '최종' 표시·파이널 종료 후 순위는 2026 마지막 경기 후 확인.

**2) 분석가** (진행 중 — 4개 중 1개 완료)
- [x] **xG 기반 운 보정 순위** — 2026-11-01 구현 (미커밋). `/api/insights/xg-luck?league=k1|k2&year=` + 인사이트 > 심화 탭 풀폭 카드. 기대승점=경기별 양 팀 xG를 독립 포아송으로 환산(3·1점), **xG 보유 경기만** 실제·기대 모두 같은 집합으로 비교, 팀당 5경기 미만 제외, ±0.25 PPG로 행운/불운 판정. 한계: 2026 xG 커버리지 K1 72%·K2 60%라 팀별 비교 경기 집합이 달라 일정 난이도 섞임(경고·커버리지 표시), K2 2020~23은 xG 없음. qa_check 45/45.
- [x] **휴식일·연전 영향** — 2026-11-01 구현. `/api/insights/rest-effect?league=&year=` + 심화 탭 카드(PPG 막대+95% CI, 규칙 기반 판정). **발견: K1·K2 전 시즌 모두 통계적으로 유의한 효과 없음**(3일↓ vs 4일↑ PPG: K1 −0.06 z=−0.7, K2 +0.16 z=+1.4 / 연전 z=0.2). 한계: 리그 경기만 반영(컵·ACL 제외).
  - ✅ **`_rest_factor`(×0.91) 검토 완료 — 코드 변경 없이 유지 (2026-11-01)**: 근거였던 K2 백테스트(홈승률 27.5%)는 전 시즌 재검증에서 반대 방향(K2 ≤3일 홈승률 41.7% n=60 vs 4일+ 37.2%)이라 지지되지 않음. 그러나 `apply_rest` ON/OFF 백테스트 비교 결과 영향이 사실상 0 — K1 2024/25/26 ΔBrier +0.0005/−0.0007/−0.0003, K2 2025/26 ΔBrier 0.0000 (적중률 동일~±1.5%p, 부호 일관성 없음). 적용 경기가 거의 없어 예측 품질에 무해·무익 → Red 등급 변경 리스크를 감수할 이유 없음. 재검토 조건: 휴식일에 컵·ACL 경기를 반영하게 되어 3일↓ 표본이 크게 늘 때.
- [x] **교체 효과 확장** — 2026-11-01 구현. `/api/insights/substitution-impact?league=&year=` + 심화 탭 카드. ①팀별 첫 전술 교체(부상 교체 제외) 앞뒤 15분 순득실 변화를 리그 평균 대비로(95% CI, z, 다중검정 경고) ②벤치 선수 교체 출전 90분당 G+A(180분·4경기↑). **발견: K1 전 시즌 어느 팀도 리그 평균과 유의하게 다르지 않음**(최대 대전 z=+1.9), 리그 전체는 첫 교체 후 +0.08골±0.04(약한 개선 신호, 경기 상황 교란 가능). K2 2026 안산 ★ 1팀은 17팀 동시 검정의 우연 범위. qa_check 55/55.
- [x] **세트피스 유형 분류 → 공수 프로필로 구현** — 2026-11-01. `/api/insights/setpiece-profile?league=&year=` + 심화 탭 카드. 슈팅맵 `situation`(코너/프리킥/스로인/기타, PK 제외)을 **공격(생산)·수비(허용) 양쪽**으로, 순 xG, 득점·실점 중 세트피스 비중, 헤더 비중, 강점/취약 하이라이트. 기존 `setpiece-efficiency`(경기별 양 팀 공격 효율)와 달리 수비·유형 세분화 제공. xG 보유율 80% 미만(K1 2026 71%)이면 슈팅 수로 자동 대체, K1 xG는 자체 모델 추정이라 경고. 골 8개 미만 비중은 †소표본. qa_check 61/61.
- 분석가 항목 4/4 완료. 다음: 팬 항목(경기 후 요약 카드, 스토리형 인사이트) — 착수 전 `match-retrospective`와 중복 여부 확인.
**3) 팬** (진행 중 — 2개 중 1개 완료)
- [x] **경기 후 요약 카드** — 2026-11-01 구현. `/api/match-recap?event_id=|date+home_slug+away_slug` + 경기예측 탭(종료 경기 선택 시) 최상단 카드. 규칙 기반 헤드라인(역전승·결승골 85'+·극적 동점·대승·무득점), 득점 타임라인(+퇴장), MVP(최고 평점), 핵심 스탯 비교, 순위 변동, 스토리 뱃지(연승·무패·연패·탈출·선두 등극·멀티골/해트트릭·조기 퇴장·xG 열세 승리), **요약 텍스트 복사(공유)**. 기존 `match-retrospective`(모델 예측 적중 분석)와 역할 분리. 2025~26 877경기 전수 점검 이상 0건. 가드: 득점 상세 없음/스코어 불일치 시 타임라인 기반 문구 생략, 한쪽 선수 기록 없으면 스탯 생략, 평점 없으면 MVP 생략. 알려진 한계: **K2 다수·최근 경기는 `goal_events` 미수집이라 타임라인 없음**(수집 파이프라인 이슈, 카드는 안내 문구로 graceful). qa_check 67/67.
- [x] **패스 네트워크(K리그 공식 `getPassData`)** — 2026-11-02 구현. 신규 테이블 3개(`kleague_pass_edge/player/match`, 롤백=DROP) + `crawlers/collect_kleague_passes.py`(기본 dry-run, `--apply`, `--compare N`, 기본 범위 **2023~**: 2020~2022는 사용자 결정으로 제외) + `update_data.py` STEP 22 + `/api/pass-network`·`/api/pass-network/matches` + 팀 분석 모달 '🕸 패스 네트워크' 탭(SVG, 시즌/경기별, 슬라이더, 선수 선택). 로컬 백필 **2023~2026 K1·K2 1,636경기(커버리지 99%+, 엣지 약 37.6만 행, DB 210→235MB)**.
  - 검증: 행=패스한 선수·열=받은 선수(행 합계=선수 상세 성공 패스, 약 75%가 정확히 일치하고 나머지는 ±1~4패스≈2% — 두 공식 필드의 집계 기준 차이, 경기 시점과 무관), 행렬 합계↔SofaScore 성공 패스 상관 1.00, 선발 이름↔라인업 100%(`(c)`·공백 제거 후), 시즌 합계=경기별 합계, qa_check 81/81.
  - 데이터 특성: **패스는 경기 다음 날 공개**(미공개는 저장 안 하고 다음 실행에서 재시도 — 로컬 8경기 대기), 수신 전용 선수·이름 빈 선수는 선수 상세 API로 보충, 대각선(자기 패스) 0.3%는 무시(5% 초과 시 거부).
  - 한계: 좌표는 **선발 라인업 배치**(실제 평균 위치 아님, 교체 투입 선수는 좌표 없음 → 목록으로 표시), 성공 패스만(실패·길이·방향 없음), K리그 선수 ID↔SofaScore ID 매핑 없음(선수 클릭→선수 분석 연결 미구현).
  - ✅ **PK 보정 — 구현 + 운영 반영 완료(2026-11-02)**(운영도 보정 2건 동일, 백업 `/home/rocky/players_before_pk_20261102.db`, 공개 경기 요약 PK 표시 확인): `crawlers/fix_penalty_from_kleague.py`(STEP 25, 기본 dry-run) — 공식 `getShootData`의 득점(`type_DETAIL_CD=GL`)+`type_DETAIL_CD2=PK`를 goal_events와 같은 측·시각 ±2분·등번호/이름으로 매칭. **2026 시즌 검증: SofaScore PK 93/93 일치, 비PK 850/850 일치, 어긋남 0** → 공식 PK 신뢰. 보정 2건(공식 복구 득점). 공식 득점 수≠DB 득점 수 경기(50)는 건너뜀, DB만 PK인 경우는 변경 안 함.
  - 다음(선택): 스카우팅 요약에 '패스 허브' 연동, 선수 링크, 선수 상세 스탯(`getMatchRecordPlayerDetail`) 복구 검토(SofaScore 정합 검증 선행).
- [-] ⏸ **보류(2026-11-02, 사용자 판단: 중요도 낮음)** 팀/선수 스토리형 인사이트(시즌 서사: 상승세/부진 구간, 선수 커리어 하이 등) — 미착수. 착수 전 데이터 원천(경기별 시계열)과 기존 `team-trend`·`player-analytics` 중복 확인
**데이터 한계**: 패스 이벤트·GPS·계약/몸값 없음 → PPDA·패스 네트워크·영입 가치 분석은 불가.


### [x] ~~(보류) Google OAuth 발급 + LOGIN_REQUIRED=1 활성화~~ — 2026-11-03 사용자 결정: **로그인 기능 사용 안 함** (OAuth 콘솔 redirect URI 등록도 불필요, 공개 모드 유지)

**상태**: ⏸ **보류** — 트래픽/개인화 필요 시 재개. PM 판단(6/11):
- 핵심 보안(SECRET_KEY 고정·CSP·cache-invalidate 차단·MAX_CONTENT_LENGTH 등)은 6/1에 이미 완료. 공격면은 막혀 있음.
- OAuth가 막는 건 "익명 사용자의 saves/squads 생성·수정·삭제"(무결성·스팸 수준) 뿐 — 데이터 유출/서버 탈취 급 리스크 아님.
- **재개 조건**: ① 저장본 스팸·장난 흔적이 실제로 관측됨 ② 사용자별 "내 전술판" 개인화 기능이 필요해짐.
- **저비용 대안**(원하면): 쓰기 API에 단순 공유 토큰 게이트만 적용(Google Console 불필요, ~10분).

**필요한 것**:
- [Google Cloud Console](https://console.cloud.google.com) → OAuth 2.0 클라이언트 ID 발급
- 콜백 URL 등록: `https://today-tactics.co.kr/auth/callback/google`
- 획득: `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`

**Gabia 서버 적용 명령** (발급 후 SSH로 실행):
```bash
ssh -i ~/.ssh/<SSH키> rocky@<운영IP>
sudo systemctl edit today_tactics
# 아래 3줄 추가:
# Environment="GOOGLE_CLIENT_ID=<발급값>"
# Environment="GOOGLE_CLIENT_SECRET=<발급값>"
# Environment="LOGIN_REQUIRED=1"
sudo systemctl daemon-reload && sudo systemctl restart today_tactics
```

**확인**: `https://today-tactics.co.kr/login` → Google 로그인 버튼 동작 확인

**효과**: saves/squads 쓰기가 로그인 사용자만 가능 (현재는 LOGIN_REQUIRED=0으로 누구나 쓸 수 있음)

---

## 🟡 P2 — 시간 날 때 처리

### [x] 🖥 11/7 레이아웃 개편 후속 — 2026-11-08 처리
- HUD 1440 이하 두 줄 꺾임 → `#formation-hud` nowrap(팀명 말줄임), ≤720px 은 블록 세로 쌓기+`vs` 숨김. 1280~1920 전부 한 줄(72px) 확인.
- `verify_tt_charts.py` 심화 인사이트 진입 경로를 팀 탭 `.ws-team-mode[data-tmode=insights]` 로 교체(`_goto_adv_tab`). 49개 중 48 PASS.
- 선수 개별분석 사이드 패널(360~460px): 레이더 2열이 지표 열을 세로로 깨뜨려 42px 가로 넘침 → >1281px 사이드 패널에서 세로 스택. 공식 레이더 라벨 `aer_w` 원문 노출 → "공중볼". 확장 모달은 2열 유지.
- 모바일(390px) 가로 넘침 제거: 예측 표 가로 스크롤, 팀 모드 버튼 줄바꿈, HUD 줄바꿈. Chromium·Firefox 390/700/1366 전 탭 overflow 0 (Edge 는 Chromium 엔진 동일).
- 요약 줄: 매치 클릭 시점 팀 쌍을 `window.__ttPickedMatch` 로 저장 → 일치하면 "선택 매치 · R31", 수동 변경이면 "전술판 팀".
- `static/dev/__lab.html` 추적 해제(.gitignore), 운영 nginx 에 `/static/dev/` 404 추가(**운영 서버 nginx 재로드 필요 — CI 배포에 포함 안 됨**).
- 알려진 잔여: ① ~~`check_player_close_before_ready_no_render` FAIL~~ — 11/8 해결: 앱 버그가 아니라 테스트 타이밍 문제(로컬 API <150ms 라 닫기 전에 정상 렌더). 응답을 붙잡았다 닫은 뒤 푸는 방식으로 수정, 가드 제거 시 FAIL 확인(49/49). ② ~~선수 패널 최근 5경기 표 가로 스크롤~~ — 11/8 해결: 날짜 `26/10/31` 축약(title 에 전체)·홈/원정 태그 사이드 패널에서 숨김·여백 축소로 360px 에서 스크롤 없음(포지션별 열이 많은 DF 는 스크롤 폴백).

### [x] ~~선수 상세 스탯·비교 K1(tid=410) 지원~~ — 2026-06-15 완료
`player-stat-report`의 tid=777 하드코딩 8곳을 선수 리그 자동 판정(최근 경기 기준, 검색 배지와 일치)으로 일반화. 피어/백분위/세부포지션/활동량/신체랭크 모두 해당 리그 내 계산. 응답에 `league` 추가. ⚖️ 선수 비교는 K1+K2 검색 허용 + 교차 리그 백분위 주석. 검증: K1 선수(146 K1 피어)·K2 회귀(일류첸코 91경기 동일)·K1↔K2 비교 PASS.

### [x] ~~5/22 K1 미래 매치 1건 매칭 실패~~ — 5/8 처리 완료
events.id=90333089 (Jeonbuk vs Daejeon, 슈퍼컵 추정)을 DB에서 직접 삭제. 백업: `players_pre_synthetic_delete_20260508_101752.db`. K1 12팀 모두 12경기로 일관성 회복.

---

### [x] ~~shotmap 좌표 백엔드에서 정규화 — 프론트 변환 임시 fix~~ — 2026-06-11 확인: 해결됨
API 레벨 정규화 채택. `/api/match-extras`가 `shots` 응답 생성 시 `x = 100 - x`로 일괄 변환(main.py 7927~7934, "자기 골=x=0" 통일). 프론트 `drawShotmap`은 `mapPos(s.x, ...)` 직접 호출 + 주석 "정규화는 백엔드에서 완료 — 프론트 변환 불필요"(prediction.js:1784)로 100-x 제거됨 → 이중변환 없음.
- 남은 선택(미진행): crawler 저장 시점 변환 + DB 1회 마이그레이션. API 레벨로 외부 일관성 확보됐으므로 ROI 낮아 보류.

---

### [x] ~~events.home_score/away_score 직접 비교 일괄 점검~~ — 5/15 완료
`team_stats()` UNION 서브쿼리 4블록(month_wr, clean_sheet/blank, close_games, big_score)에 `home_score IS NOT NULL AND away_score IS NOT NULL` 가드 추가. commit `33f4a73`. qa_check 31/31 PASS.

---

### [x] ~~deploy 자동화 — push → 운영 pull/restart~~ — 5/15 완료
GitHub Actions 워크플로우 `.github/workflows/deploy.yml` 추가. push to main 시 SSH로 git pull → restart → health check 자동. commit `a6af065`. secrets(SSH_HOST/USER/PRIVATE_KEY) 등록 + 보안그룹 22번 0.0.0.0/0 허용 필요. rocky 사용자(root 거부됨).

---

### [x] ~~mps.player_name NULL 73% — 데이터 수집 단계 결손~~ — 2026-05-27 완료
`crawlers/fetch_player_names.py` (SofaScore `/api/v1/player/{id}`) 가비아 실행으로 백필 완료. NULL 51,064 → 0, 68,982건 이름 채움. 1,575 고유 player_id 처리(SSH reset로 2회 분할 실행, 스크립트가 `WHERE player_name IS NULL`로 self-resume). 영문명 저장 + 한글은 players.name_ko JOIN(고유 1,726 중 1,551 커버, 나머지는 외국인). venv python 필수(`./venv/bin/python`). 근본 원인(crawl 단계 결손)은 미해결이나 fetch_player_names 정기 실행으로 보강 가능.

---

### [x] ~~players row 누락 1,200명+ 백필~~ — 2026-05-22 확인 시점 이미 해결
2026-05-22 재검증 시 `mps.player_id ∉ players.id` 누락 **0건**. mps unique player_id 1,717개 모두 players(1,734개)에 존재. 백로그 예시 pid=1046525도 정상("Byeon Jun-soo", 변준수). 사이 시점에 데이터 수집 흐름 보강 또는 백필이 진행된 것으로 추정. 별도 작업 불필요.

---

### [x] ~~K1 xG 데이터 백필~~ — 5/15 완료
build_k1_xg.py 로컬+운영 양쪽 실행. 945/950 매치 처리, mps 12,976 rows xG 업데이트, ratio 1.07 (Understat급 근접). 백테스트 결과 hit_1x2 변화는 미미(43~45%, 베이스 33% 대비 +10~12%p) — 예측 정확도엔 큰 영향 없었지만 Insights xG 효율 리더보드 가시화 완료. commit ssh로 직접 DB 갱신(코드 변경 0).

---

### [ ] (closed) 매치 상세에 팀 스타일 매치업 카드 — 5/15 완료
mps 미노출 시즌 데이터(long_balls, crosses, duel, aerial, dribbles)를 매치 상세에 시각화. commit `d129aaa`. P1/P3/P5 동시 가치.

### [ ] (closed) Insights에 K1 xG 효율 리더보드 — 5/15 완료
/api/insights/xg-efficiency 백엔드 있는데 프론트 미연결 상태였음. league/모드 탭 추가, TOP 15 노출. commit `af364ea`.

---

### [x] ~~synthetic event `90333089` 정리~~ — 2026-05-22 완료
Jeonbuk vs Daejeon 슈퍼컵 추정 (2026-02-21, 2:0). 다운스트림 8개 테이블(heatmap_points, match_player_stats, goal_events, match_lineups, card_events, match_avg_positions, match_shotmap, sub_events) 참조 0건 확인 후 단일 row DELETE. 로컬·가비아 양쪽 백업(`players_pre_synthetic_90333089_delete_*.db`) + 파라미터 바인딩 SQL(P7 안전).

---

### [x] ~~5/9 K1 2매치 전술 데이터 — Gimcheon vs Incheon, Gwangju vs Gangwon~~ — 2026-06-11 확인: 채워짐
이후 cron 자동 재시도로 수집 완료. Gimcheon vs Incheon(`ev15373001`) avg_pos=32·shotmap=18·heatmap=1410, Gwangju vs Gangwon(`ev15373003`) avg_pos=32·shotmap=26·heatmap=1398. 로컬·운영 양쪽 6/9 전수 감사에서 누락 0 확인.

---

### [x] ~~5/5 K1 R11 3매치 히트맵~~ — 2026-06-11 확인: 채워짐
강원-포항(`ev15372989`) hm=1335, 대전-인천(`ev15372991`) hm=1567, 김천-울산(`ev15372995`) hm=1370. mps 40명/경기 정상. cron STEP 6 자동 재시도로 회복됨.

---

### [ ] 가비아 방화벽 SSH 화이트리스트
**왜**: 봇 트래픽 0으로 만들 수 있음.
**조건**: 본인 공인 IP 고정 여부 확인 필요. 동적이면 안 함 (락아웃 위험).

---

### [x] ~~HTTPS 적용~~ — 5/15 확인: 이미 적용됨
운영 상태 점검 결과 today-tactics.co.kr 메인 도메인이 today_tactics 프로젝트로 이미 매핑·HTTPS 적용·HSTS 활성. today_alarms는 alarms.today-tactics.co.kr 서브도메인 사용. backlog 라인 가정 오류였음.

---

### [x] ~~매치 상세 — 카드 통계 노출~~ — 5/15 완료
prediction.js에 cardsCardHtml() 헬퍼 추가, /api/match-prediction에 home/away.cards (games/yellow/red/y_per_game/r_per_game). 자동 인사이트(거친 운영/퇴장 잦음). commit `0d17857`.

---

### [x] ~~라운드 변경 시 매치 캐시 초기화~~ — 5/15 완료
prediction.js 라운드 버튼 핸들러에 `clearMatchContext()` 추가, prev !== rnd 가드. commit `15c05e5`. 사이드바 메뉴 동기화는 명확한 핸들러 부재 + 사용자 의향 확인 항목이라 별도 미룸.

---

### [x] 🌍 해외 리그 데이터 복구 + 브라질 세리에A (2026-11-11 → 11/13 완료)
- **사실**: 운영 해외 리그 DB 5개가 0바이트(6월~) → 해외 리그 탭 API 500이었음(이제 데이터 없는 리그는 숨김). 크롤러(`crawl_league.py`)는 SofaScore standings·top-players 403 — 우회 안 함.
- **선택지**: ①공식/허가된 API(API-Football 등 — 키 필요, 무료 한도 소량) ②FBref(Sports Reference) 페이지 — 이용약관·요청 빈도 제한 확인 필요 ③해외 탭 제거. 브라질(2026 시즌)은 레지스트리·시즌 표기까지 준비 완료(`brasileirao`).
- **11/11 진행**: ① 선택 — API-Football(Pro) `crawlers/collect_apifootball.py`로 운영 6개 리그 수집 완료(190회). 남은 것: [x] 해외 탭 다시 노출(11/13 2a6645e 배포) · [x] 주간 크론(11/13 등록 — 아래) · xG·몸값은 출처 없음.
- **11/13 해외 선수 경기별 기록 (2b7f1c3)**: `collect_apifootball.py --part matches`(/fixtures + 끝난 경기마다 /fixtures/players, 이미 받은 경기는 건너뜀) → `events`·`match_player_stats`. `/api/league/<code>/player-matches` + TOP 퍼포머 선수 이름 클릭 → 경기별 기록 모달. 경기별 `passes.accuracy`는 **성공 패스 수**(시즌 /players 응답은 %). 운영 1부 6개 리그 수집(백업 `/home/rocky/bk_matches_20261113/`, 로그 `/home/rocky/collect_matches_20261113.log`).
  - 운영 크론(rocky): 월 06:30 `--league all --part season --max-calls 900` · 월 07:30 `--league top --part matches --max-calls 400` → `/var/log/today_tactics/apifootball.log`. 이전 crontab `/home/rocky/crontab_bk_20261113.txt`.
  - [x] 화면 확인(11/13 헤드리스 Playwright — 크롬 확장 미연결) · [x] 2·3부 경기별 기록 8개 리그(`--league lower`, 브라질 세리에C는 경기별 선수 기록 미제공이라 제외)
- **11/13 선수 탐색 (8492c92)**: '🔎 선수 탐색' 섹션(검색·팀·포지션·최소 출전·90분당·정렬) + '🔥 최근 폼 상승'(`/player-form`) + 모달 '비슷한 선수'(`/similar-players`, 같은 리그·1부 6개). 운영 확인: 6개 리그 폼 카드·홀란 1부 비교(티츠·이삭·라이몬도).
  - 11/13 운영 2·3부 수집(백업 `/home/rocky/bk_lower_matches_20261113/`): Championship 180 · League One 158 · 2.BL 99 · 3.Liga 82/130 · Segunda 140 · Serie B 110 · Ligue 2 108 · Série B 372/373경기. **3.Liga 1~7R(8/9~9/26) 48경기는 API-Football 선수 기록 없음** — 매주 재시도(약 48회), 채워질 가능성 낮음.
  - [x] 운영 크론 07:30에 2·3부 추가(11/13 사용자 실행) — `for c in top championship leagueone bundesliga2 liga3 segunda serieb ligue2 brasileirob; do ... --league $c --part matches --max-calls 450; done`. 이전 crontab `/home/rocky/crontab_bk_20261113_lower.txt`. 첫 실행 11/16(월).
  - [x] 운영 브라질 세리에C 선수 탐색 빈 화면 — 2026-11-15 원인 확인: API-Football `/players`가 29명·출전시간 없음만 반환(소스 한계, 세리에B는 869명 정상). **'순위표만 제공' 리그로 전환**(14bf29a, 수집기 `/players`도 중단).

### [x] 🌍 해외 하위 리그(2·3부) 추가 — 11/12 배포(70ecb00)·운영 수집 완료 (2026-11-11 등록, **범위 B 확정 2026-11-12**)
- 남은 확인: [ ] 조가 나뉜 3부 순위표(`standings` 여러 조 → `groups[0]`만 저장) — 브라질 세리에C 등 운영 데이터로 확인
- **2026-11-12 구현 완료(미커밋·미배포)**: `main.py` `_register_lower_league`로 15개 등록(조 나뉜 3부는 조마다 별도 코드: `primerarfef1/2`·`seriec_a/b/c`) + `/api/leagues`에 `country`·`tier`·`standingsOnly` · `collect_apifootball.py` `LEAGUES` 4-튜플(players 여부) · `init_league_db.py` 동기화 · `global_league.js` 나라별 행(1·2·3부 버튼) + 순위표만 리그 안내 · CSS. 임시 가짜 DB로 `/api/leagues`·standings API 확인(로컬엔 해외 DB·API 키 없음).
- **남은 일**: ① 커밋·푸시 ② 운영에서 `collect_apifootball.py --league all --apply --max-calls 800`(약 700회, 승인 후·사전 백업) ③ 브라질 Série C 등 1페이지 조 구성(`standings` 배열이 여러 조면 `groups[0]`만 저장됨) 첫 실행 로그 확인 ④ 해외 탭 노출(`templates/index.html` 주석 해제) + 브라우저 확인 ⑤ 주간 크론.
- **요청**: 각 리그마다 하위 리그, 최소 3부까지.
- **API-Football 커버리지 확인**(2026 시즌, `/leagues?id=&season=2026`, 13회 사용):

| 나라 | 2부 (id) | 3부 (id) |
|---|---|---|
| 잉글랜드 | Championship 40 — 전체 | League One 41 — 전체 (4부 League Two 42도 전체) |
| 독일 | 2. Bundesliga 79 — 전체 | 3. Liga 80 — 전체 |
| 스페인 | Segunda División 141 — 전체 | Primera RFEF 435·436(2개 조) — 순위표만 |
| 이탈리아 | Serie B 136 — 전체 | Serie C 138·942·943(3개 조) — 순위표만 |
| 프랑스 | Ligue 2 62 — 전체 | Ligue 3 63 — 순위표만 |
| 브라질 | Série B 72 — 전체 (11/14 종료) | Série C 75 — 순위표+선수 시즌 기록(경기별 선수 통계 X, 10/25 종료) |

  '전체' = standings + players(시즌 기록) + 경기별 선수 통계 coverage True.
- **범위 선택지**: **A** 선수 기록 있는 리그만(2부 6개 + 잉글랜드·독일·브라질 3부) / **B** 순위표만 있는 3부(스페인·이탈리아·프랑스)까지 전부.
- **작업 범위**:
  1. `main.py` `LEAGUE_REGISTRY`에 `country`·`tier` 추가 → `/api/leagues` 응답에 포함, `global_league.js` 리그 선택을 나라별 그룹(1·2·3부)으로.
  2. `collect_apifootball.py` `LEAGUES`·`DB_FILES`에 추가. 조 나뉜 리그는 `standings` 배열이 여러 개(조별) — 현재 코드는 `groups[0]`만 씀 → 조 컬럼 또는 리그 코드 분리 필요. 순위표만 리그는 `/players` 건너뛰기(옵션).
  3. `crawl_league.py`·`init_league_db.py` 레지스트리도 맞추기(기존 3곳 동기화 패턴). 리그당 DB 파일 1개(약 12개 추가, 같은 스키마). tournament_id는 API-Football id와 겹치지 않게 정할 것(기존은 SofaScore tid 사용 — 하위 리그는 SofaScore tid 조회 or 별도 규칙).
  4. 순위표만 리그 → 팀 랭킹·선수 TOP 영역에 '데이터 없음' 안내. `/api/leagues`의 '팀 없는 리그 숨김' 로직이 순위표만 리그를 숨기지 않는지 확인(standings 저장 시 teams도 넣으므로 OK일 것).
  5. 호출량: 하위 리그는 리그당 약 40회 → 1부 포함 전체 약 700회/실행. `--max-calls` 기본 400 → 상향 필요(하루 한도 7,500 · `--reserve` 200 유지).
  6. 운영 수집(승인 후) → 해외 탭 노출 결정(위 항목)과 같이 브라우저 확인 → 주간 크론.

### [x] ~~세리에A · 리그앙 선수 스탯 수집~~ — 2026-11-11 API-Football 수집으로 해결 (2026-06-14 등록)

**현황**: SofaScore `top-players/overall` API가 세리에A(tid=23)·리그앙(tid=34)에서 403 완전 차단. EPL·라리가·분데스는 정상 수집 중.  
**증상**: `/leagues` 리그 분석 탭에서 두 리그 선택 시 "수집 불가" 안내 노출.

**PM 판단 (2026-06-14)**: 당장은 ROI 낮음. EPL/라리가/분데스 3리그로 선수 900명 데이터 충분. **유럽 5대 리그 개막(2026-08월) 전 재검토**.

**우회 방안 (우선순위 순):**
1. **Fbref.com 파서** — BeautifulSoup HTML 파싱, 안정적·빠름. 스키마 매핑 작업 필요 (~2~3h).
2. **선수 개별 프로필 방문** — `sofascore.com/player/{id}` 방문 후 stats 호출. 세리에A ~500명 × 1회 = 500 페이지, 봇 탐지 위험 높음.

**재개 조건**: 유럽 시즌 개막 전 OR 세리에A/리그앙 팬 유입 수요 확인 시.

---

## ⚫ P3 — 의식적으로 안 함

- ❌ Git history rewrite (PM 권고: ROI 음수)
- ❌ history.md 과거 노출 정리 (rewrite 없이 의미 X)
- ❌ 2020 시즌 17매치 avg_positions/shotmap/lineup 미보유 — SofaScore 자체 부재라 회복 불가
- ❌ 패스맵 (선수 간 패스 네트워크) — ~~SofaScore + K리그 포털 둘 다 미공개~~ → 2026-11-01 K리그 공식 `getPassData.do` 존재 확인, 재평가 대상(P1 'SofaScore 수집 중단' 항목 참조)

---

## 📌 운영 메모

- **서버 배포**: `git push` → 서버 `git pull` → `sudo systemctl restart today_tactics`. DB는 `scp players.db rocky@<HOST>:/opt/today_tactics/`
- **민감 정보**: history.md 자동 로그에 SSH 명령 들어가면 push 전 마스킹 필수
- **서버 path**: `/opt/today_tactics` (deploy.sh 기준)
- **포트 5000 점유 정리**: `Get-NetTCPConnection -LocalPort 5000 | Stop-Process -Id $_.OwningProcess -Force`
- **백업**: `/var/backups/today_tactics/players_YYYYMMDD.db.gz` (30일 보관, backup.sh chmod +x 필수)
- **자동화 cron**: 월 05:00 KST `update_data.py` (15 STEP, ~50분, K리그 공식 + SofaScore + 포털 종합)

---

## 🔧 자동 수집 파이프라인 (update_data.py 15 STEP)

| STEP | 작업 | 출처 |
|------|------|------|
| 0 | K리그 공식 일정·결과 | kleague.com |
| 1 | events 동기화 | DB ↔ JSON |
| 2 | synthetic → 실제 ID | SofaScore |
| 3 | 라인업 | SofaScore |
| 4~5 | mps K1+K2 | SofaScore |
| 6 | 히트맵 | SofaScore |
| 7~8 | incidents K1+K2 | SofaScore |
| 9 | venue 좌표 | SofaScore + Nominatim |
| 10 | weather | Open-Meteo |
| 11 | player master | SofaScore |
| 12 | K리그 포털 JSON | portal.kleague.com |
| 13 | name_ko + 신체정보 | K리그 포털 |
| 14 | avg_positions + shotmap | SofaScore |
| 15 | K리그 포털 formation | portal.kleague.com |
