# RESUME — 다른 PC / 새 세션에서 작업 재개 가이드

> 이 파일 + `checklist/work-log-*.md` + git 커밋 기록만 보고 작업을 이어갈 수 있도록 정리.
> 최종 갱신: 2026-11-25 저녁 (사용자 웹 확인 피드백 5건 → 다음 작업) · 2026-11-25 (전 리그 팀 xG·계약 만료·스쿼드 가치·팀 리포트·K리그 xG) · 2026-11-24 (영입 후보 목록·해외 후보 포메이션·CSS 정리·라인업 크론) · 2026-11-20 (UI·QA 후속 + 전문가별 잔여 작업) · 2026-11-19 (해외 후보 현실성 필터·세부 포지션) · 2026-11-18 (11/16 크론 점검 완료) · 2026-11-15 (시즌 마감 대기 — 남은 작업 일정표) · 2026-11-12 (해외 하위 리그·해외 후보) · 2026-11-09 (11/9 크론 점검 → `checklist/work-log-2026-11-09.md`) · 2026-11-07 (11/7 레이아웃 개편 → `checklist/work-log-2026-11-07.md`) · 이전: 2026-11-06 00:50 (11/5~11/6 작업 상세 → `checklist/work-log-2026-11-05.md` · 그 앞 → `work-log-2026-11-04.md`·`work-log-2026-11-03.md` · `checklist/backlog.md` P1 'SofaScore 수집 중단')

---

## 0-00000000000. ⏭ 다음 작업 — 사용자 웹 확인 피드백 5건 (2026-11-25 저녁, 최신)
배포 상태: 운영 = 로컬 = `6cd0f13`(+ 이 기록 커밋). 사용자가 웹에서 직접 확인 후 준 피드백. **1~4는 아래 방향으로 제안, 사용자 승인 대기**(추천 순서 4 → 2 → 1 → 3). **5는 토론 필요.**

- ✅ **(12/5 신규) 📰 이적 소식(찌라시·오피셜)** — 팀 탭 '영입 추천' 맨 위 접는 카드. 출처 = **구글 뉴스 RSS 검색(제목·언론사·날짜·링크만, 본문 저장 안 함)**.
   - 수집: `crawlers/collect_transfer_news.py` (기본 dry-run, `--apply` → 별도 `transfer_news.db`, gitignored · players.db 는 읽기만). K1·K2 29팀 × 요청 1회, 1.5초 간격. 출처는 `FETCHERS` 로 분리 — 네이버 뉴스 API 추가 시 같은 형식 함수만 추가.
   - 규칙(`transfer_news.py`): 분류 = 제목 키워드(제외어 > 재계약 > 오피셜 > 루머 > 기타). **'[오피셜]' 말머리는 이적 단어가 같이 있을 때만**(수상 기사에도 붙음 — 12/5 실측). 팀 = 제목 별칭(수원FC/수원삼성 구분), 선수 = 그 팀 한글 이름 단어 경계 일치. 같은 선수·분류 7일 안 기사 → 한 줄 + 'N개 언론 보도'.
   - API `/api/transfer-news?team=&days=`(1~90, 기본 30) · 화면 `static/js/transfer_news.js` · 검증 `analysis/verify_transfer_news.py`(33건) · `tests/js/transfer_news.test.js` · qa_check.
   - **(12/5 오후) 규칙 개선 — 운영 dry-run 실측 기반**: 받은 ~1,400건 중 저장 50건뿐 → 원인 ① 제목이 '강원'·'부산'처럼 짧은 지역명 ② 결별·작별 미분류. 개선: `SHORT_ALIASES`(지역에 팀 하나뿐인 14팀, **그 팀 검색 결과에만** 적용 · 수원/서울·소도시 제외) · 새 분류 **'결별'(departure)**(결별·작별·떠난다·방출·계약 해지·'재계약 않기로'·동행 마무리) · 감독(사령탑·선임) 소식 포함 · 오분류 제외(원정 '떠나는'·'유니폼 입고' 행사·후원계약·이적 현황 페이지) · **선수 연결 없는 기사도 제목 고유 단어(이름 등)로 묶음** + '기타'는 같은 소식의 주요 묶음에 합침(대전 김지호 27건→1줄, 울산 김현석 감독 15→3줄) · API가 읽을 때 제목으로 재분류(규칙 변경이 저장분에 즉시 반영). 저장 대상 50→109행. 검증 51건·JS 198·QA 205/209(실패 4 = 로컬 데이터 없음, 기존과 동일) · Chromium·Firefox × 1280·375 확인.
   - ✅ **운영 적용(12/5 15:50)**: 배포 `2a330a7` · 첫 수집 111행(실패 팀 0) · 크론 `40 6 * 12,1,2,3 *` 추가(로그 `/var/log/today_tactics/transfer_news.log`, logrotate 대상, 백업 `/home/rocky/crontab_backup_20261205_transfer_news.txt`) · 공개 사이트 API 확인(대전 1줄·25개 언론).
- ✅ **(12/5 신규) 📰 이적시장 탭(상단 7번째 탭)** — K1·K2 전체 이적 소식판. API `/api/transfer-news-feed?league=all|k1|k2&days=` (팀별 묶음 → 같은 기사가 든 다른 팀 묶음은 한 줄로 합침, `teams` = 관련 팀 전부, 팀별 건수) · 화면 `static/js/transfer_feed.js`(지연 로딩, 행 렌더는 `ttTransferNews.row` 재사용) · 필터: 리그(서버)·분류·팀 칩(화면, 0건 비활성, 같은 칩 다시 누르면 해제). 공통 로더 `_tn_load` 로 팀 카드 API 와 코드 공유. 테스트 `tests/js/transfer_feed.test.js` · QA 206/210 · Chromium·Firefox × 1280·375.
- ✅ **(12/5 저녁) 이적시장 누락·잡음 개선(사용자: '데이터가 정상적으로 안 나옴' → 2·3번 둘 다)**: ① 누락 — 리그 단위 검색 4회('K리그'·'K리그1'·'K리그2'·'프로축구', `teams_in(broad=True)` = 짧은 지역명 전부+소도시 `SMALL_CITY_ALIASES`) · '서울'=FC서울(뒤 '이랜드'면 제외)·'수원'=수원 삼성(뒤 'FC'면 제외) `SHARED_ALIASES`(팀 검색에도) → 김기동 재계약·오스마르 재계약·정호연 완전 이적·차두리 화성 재계약·전북 외인 감독 물색 새로 잡힘. ② 잡음 — 제외어(정정·사실 확인·리그/시즌 결산·전역·데뷔골·첫 골 등), '이적 성사'=오피셜·'재계약 불가'=결별, **소식판은 '기타' 기본 숨김**(기타 칩·팀 선택 시 표시, 팀 칩 숫자 = 주요 소식 수). 429면 30초 뒤 1회 재시도. 로컬 실측 주요 소식 28줄 전부 이적·재계약·결별·감독 소식.
- ✅ **(12/5 저녁) 이적시장 실시간 집계**: 분류 칩 숫자 = 지금 고른 팀 기준, 팀 칩 숫자 = 지금 고른 분류 기준(화면에서 계산). 0건 칩은 흐림·엠블럼 흑백·비활성(선택된 칩은 해제 가능하게 예외). '주요 소식'은 팀을 골라도 오피셜·루머·재계약·결별만('기타'는 기타 칩으로).
1. ✅ **(12/5 완료) 시즌 흐름: 승점 페이스 + 순위 가독성** — 해외 팀 리포트 '📈 시즌 흐름' 카드에 [승점 페이스 | 순위] 전환(기본 = 페이스). 페이스 = '치른 경기 수' 기준 누적 승점, 우리 팀·1위(우리가 1위면 2위, 점선)·리그 평균 3선 + 선 끝 직접 라벨 + 요약('1위 X 대비 −13점 · 리그 평균보다 +0.3점 · 38경기 환산 53점 페이스'). 순위 보기 = 높이 240·5위 단위 가로선·5라운드 눈금·마지막 'N위' 라벨, 비교 보기도 5위 단위. 라운드별 표에 기준선 승점·평균 열. API `pace`(`team_report.league_pace`, `verify_team_report.py`) · `tests/js/team_report.test.js` 190 전체 통과 · QA 204/208.
   - (원래 요청) **해외(전 리그) 순위 흐름선 — 추이 파악이 어려움**
   - 원인: 그래프 낮음(H 180)에 1~20위 압축 · 라운드 눈금이 처음·끝뿐 · 순위 구간(유럽대항전권·강등권) 기준선 없음 · 시즌 초 출렁임.
   - 제안: 높이↑·5위 단위 가로선·5라운드 눈금·마지막 점 'N위' 라벨 / 리그별 순위 구간 띠(설정 필요) / 탭·호버 라운드 정보 / **'승점 페이스' 보기 추가(추천)** — 누적 승점을 1위·리그 평균과 겹쳐서.
   - 파일: `static/js/team_report.js`(flowSvg·compareFlowSvg), `team_report.py`(rank_flow — 누적 승점은 이미 pts 필드에 있음).
2. ✅ **(12/5 완료) 팀 xG 인사이트** — 해외리그 탭 '📈 팀 xG'·K리그 시즌 리뷰 '리그 총평' 공통(`ttXgInsight.tableHtml` 안, 표 위): 카드 5종(🔻 거품 경고·🔺 반등 후보 = 승점−xPts ±3점 + 'xPts N위 → 실제 M위' · 🎯 결정력 · 🧤 실점 억제 · 📈 최근 5경기 폼 = 최근 xG 차 − 시즌 평균 ±0.3) + xG/xGA 4분면 산점도(SVG, 중앙값 기준선, 겹치지 않는 라벨만·툴팁). API 공통 `_team_xg_payload` 에 `recent_xg_diff`·`recent_n`·`form_n`(`team_xg.recent_form`, `verify_team_xg.py`). 테스트 `tests/js/xg_insight.test.js` 182 전체 통과 · QA 203/207(실패 4 = 로컬 데이터 없음). K1 실측: 거품 서울 +6.1·전북 +3.0 / 반등 김천 −5.8·제주 −3.4(K1 xG 제공 50% — 경고 함께 표시).
   - (원래 요청) **팀 xG — '그래서 어떤 인사이트?'가 중요**
   - 제안: 표 위 자동 해석 카드 — 🔻 거품 경고(승점−xPts 상위 → 하락 후보) · 🔺 반등 후보(하위) · **xG/xGA 4분면 산점도**(강팀·공격형·수비형·약팀) · 결정력(득점−xG)·골키퍼(실점−xGA) · 최근 5경기 xG 차 vs 시즌 평균(폼) · xPts 기준 순위 vs 실제 순위.
   - 파일: `team_xg.py`(최근 폼 집계 추가), `static/js/xg_insight.js`(tableHtml 위 카드·SVG 산점도 — dataviz 스킬 참고), 해외 `/api/league/<code>/team-xg`·K리그 `/api/kleague-team-xg` 공통 `_team_xg_payload`.
3. ✅ **(12/8 구현·로컬 확인, 미배포) 스쿼드 가치** — 기대 승점(경기당 승점 ~ log 가치 회귀)·기대 순위·평균 대비·1인당·리그 간 평균 가치 비교, 값 있는 선수 15명 미만 = '추정 불가'(K2 전 팀). `verify_squad_value.py`·JS 203 통과. 로컬에 transfermarkt.db 가 없어 qa_check 스쿼드 가치 항목은 배포 후 서버에서 확인 필요.
   - (원래 요청) 상대 비교라 애매
   - 제안: **몸값 기대 순위**(리그 내 가치↔승점 회귀 → '이 몸값이면 보통 N위', 초과 성과 +X점) · 절대 기준 병기(리그 평균 대비 배율·1인당 가치) · 리그 간 팀 평균 가치 비교(K1·J1·EPL…) · 연결 비율 낮은 팀(K2 등) 회색 '추정 불가'.
   - 파일: `squad_value.py`, `static/js/squad_value.js`, `/api/squad-value`.
4. ✅ **(12/4 완료) 해외 후보 — 전 포지션 추천 + 우선순위 + 정렬** — `/api/team-recruit` 포지션 모드 `needs` = 전 포지션(우선순위 순, `priority`·`is_weak`·`reason`, 후보도 전부 계산 · `all_groups` 동일). 화면: 'N순위' 배지 + 이유 한 줄, 보강(is_weak) 포지션만 펼침·나머지 접힘(백업·세대교체). 국내·해외 후보 표 열 제목 클릭 정렬(나이·출전·골도움·지표·종합·적합도/보정·**시장가치·계약** 열 신설, 빈 값은 항상 맨 뒤, `aria-sort`) — 순수 모듈 `static/js/recruit_sort.js`(`tests/js/recruit_sort.test.js`). 로컬 QA 202/206(실패 4 = 로컬에 transfermarkt.db·J1 DB 없음, 변경 전에도 동일) · Chromium·Firefox × 1280·375 확인.
   - (원래 요청)
   - 제안: 약한 포지션만이 아니라 **모든 포지션**, 각 포지션에 **영입 우선순위**(1순위 = 가장 약함 + 이유 한 줄), 우선순위 높은 것부터 펼침 / 후보 표 **정렬**(적합도·나이·시장가치·출전시간·계약 만료 — 오름/내림, 열 제목 클릭).
   - 파일: `static/js/recruit.js`(해외 후보 버튼 `data-rc-os`·`loadOverseas`), `main.py` `/api/team-recruit`(needs 계산 — 전 포지션 약점 점수 노출 필요)·`/api/overseas-recruit`.
5. **시즌 리뷰 페이지가 애매 — 토론 필요**
   - 현재 구성: 팀 보기(시즌 요약·순위 흐름·홈원정/전후반기·월별·핵심 선수·예측 비교 + 오늘 붙인 스쿼드 가치·팀 xG 한 줄) / 리그 총평(순위·기록·TOP5 + 스쿼드 가치 표·팀 xG 표).
   - 진단(제안): 카드가 하나씩 덧붙어 '이 페이지가 무엇에 답하는가'가 흐려짐 · 해외 팀 리포트와 역할 중복 · 시즌 종료 전이라 '리뷰' 이름과 내용 불일치.
   - **사용자에게 던진 질문(답 대기)**: "시즌 리뷰를 연 사람이 보고 나서 무엇을 알거나 결정하게 되길 원하나?" (감독의 다음 시즌 준비 회의 자료 vs 팬의 '올해 어땠나' 회고 등) → 답에 따라 구성 재설계(brainstorming 스킬로 진행).
- 작업 방식 메모: 사용자는 "다 너가 직접해/알아서" 위임 성향 — 승인된 항목은 TDD(테스트 먼저)·qa_check·브라우저(Chromium·Firefox × 1280·375) 확인 후 커밋·push·서버 확인까지. 크론 확인 리마인드는 하지 않음.

## 0-00000000000-a. ✅ 2026-12-05 크론 점검 (서버 HEAD `9155731`, 읽기 전용)
- ✅ 11/30(월) `update_data --days 14` 2644s 완료 — 실패 STEP 3(SofaScore 403)만, 대체 보완. 수집 공백 감사 K1·K2 전 소스 정상(K1 평점·슈팅맵·히트맵 11/08 멈춤 → **11/28까지 채워짐 = K1 mps NULL 문제 해소**). 12/1(화) `--official-only` 37s 모든 STEP 정상.
- mps NULL 비율: 평소 경기당 ~20~25%(벤치 미출전) 정상. **최근 주말(11/28~29)만 높음 — K1 11/29 2경기 80/80 NULL**, K2 11/28 51/80 → 11/23 때와 같은 '월 05:00엔 아직 미제공' 패턴, **12/7(월) 크론 재시도 결과 확인 필요**. 종료 경기 중 mps 없는 경기 0.
- ✅ 해외 크론(11/30 — 첫 실행일은 12/1이 아니라 월요일 11/30): 07:30 경기 14개 리그 · 08:15 팀 xG 173호출 · **08:30 라인업 첫 실행 정상**(347호출, 라벨 불가 0~80행/리그 — 의도적 제외; liga3 새 경기 37 중 20만 저장) · 09:00 TM 연결 6,978 · 09:30 순위표 545호출. 하루 잔여 ~6,800.
- ✅ **K2 정규 종료**(11/29, 272경기 — 리그 총평 remaining 0 · 1위 수원 70점). K1 최종 라운드 12/5 3경기·12/6 3경기 남음. **승강 PO·K2 PO 일정은 아직 DB·공식 일정에 없음**.
- 디스크 22%→39%: 원인은 같은 서버의 다른 프로젝트(`/home/rocky/risk_management_db` 4.5G·`risk_management` 2.7G), 이 프로젝트 아님. 정리 후보(사용자 확인 필요): `/opt/today_tactics/players.db.bak_*` 3개 ≈ 570MB(5~6월).

## 0-0000000000. ✅ 2026-11-25 — 전 리그 공통: 팀 xG · 계약 만료 · 스쿼드 가치
사용자 방침: **J리그만이 아니라 모든 리그에 똑같이 적용.** 순서 0→5 중 0~2 완료. 상세 → `checklist/history.md` 2026-11-25.
- ✅ **0. 팀 xG 전 리그**(5096502 + 이번 커밋): `TEAM_STATS_LEAGUES` = 경기별 기록 있는 15개 리그. 운영 2,291호출로 수집 완료(EPL 109·라리가 128·분데스 90·세리에A 119·리그1 99·브라질 354·챔피언십 192·리그원 175·분데스2 108·리가3 138·세군다 161·세리에B 120·리그2 115·브라질B 381 + J1). 크론 월 08:15 `--league all --part teamstats --max-calls 700`. 감사(`analysis/audit_new_data.py` 전 리그 확장): 모든 경기 2팀·평균 xG 1.2~1.9 정상, **xG 제공률 낮음: 리가3 20%·리그2 25%(11월부터 제공)** · 세군다 83%·J1 86%. 공급자 오류(슈팅≥5인데 xG 0, 브라질B 3행)는 집계 제외, xG 3경기 미만 팀은 xG 지표 숨김, 제공률 60% 미만이면 '⚠ xG 제공 N/M경기' 경고(`team_xg.xg_coverage`).
- ✅ **1. 계약 만료 임박**(a440927): 전 리그 후보 '⏳ 계약 ~YYYY-MM'(12개월 이내) + 필터 '1년/6개월 내 만료'(`?contract_within=`). 기준 데이터 2026-06.
- ✅ **2. 스쿼드 시장가치 vs 성적**(03cb406): `/api/squad-value?league=k1|k2|<code>` · `squad_value.py` · 렌더러 `static/js/squad_value.js`. K1·K2 = 시즌 리뷰 > 리그 총평 아래(현재 시즌), 해외 = 해외리그 탭 '💰 스쿼드 가치'. K1 실측: 인천 +7(가치 11위→4위)·광주 −5. ⚠ K2는 TM 데이터셋에 클럽 없음 → 과소 추정.
- ✅ **3. 팀 리포트(전 리그 공통)**: 해외리그 탭 '🧾 팀 리포트'(순위표 다음, 순위표만 리그 제외) — 팀 선택 → 공식 순위·최근 5경기·라운드별 순위 흐름(SVG, 승점→득실→다득점 근사)·팀 xG(리그 xG 차 순위·제공률 경고)·포메이션 분포(선발 grid 복원)·핵심 선수 8명(시장가치)·스쿼드 가치. `/api/league/<code>/team-report?team_id=&year=` · `team_report.py`(검증 `analysis/verify_team_report.py`) · 렌더러 `static/js/team_report.js`(`tests/js/team_report.test.js`). K리그는 팀 탭 > 시즌 리뷰(팀)에 같은 '스쿼드 가치' 한 줄(`ttSquadValue.teamHtml`). 헬퍼 `_os_squad_inputs`·`_team_xg_games` 로 스쿼드 가치·팀 xG 코드 공유. 해외 섹션 탭 좁은 화면 가로 스크롤(글자 세로 꺾임 수정).
- ✅ **4. xG 활용**(ce021b4): 팀 xG 표에 'xPts / 승점'·'승점−xPts'(경기별 양 팀 xG → 독립 포아송 승·무·패 확률) + '🔮 전반기 지표로 후반기 승점 맞히기' 카드(이 리그 + 전 리그 합산, `/api/overseas-xg-validation`, 렌더러 `static/js/xg_insight.js`). 운영 실측(13개 리그 264팀, 리그 평균 제거 합산) 후반기 승점과의 r: **승점 0.36 < 득실차 0.41 < xG 차 0.45 = xPts 0.45** → xG 가 현재 승점보다 미래 성적을 더 잘 맞힘. 리그별 r 은 표본 작아 흔들림(EPL 0.09~0.19). 리가3·리그2는 xG 부족으로 리그별 '표본 부족'.
- ✅ **5. 키·주발 TM 보완(표시만)**: `_tm_values` 가 TM 키(140~215cm)·주발(Left/Right/Both 정규화) 반환, `_tm_attach` 가 우리 값이 빌 때만 채우고 `phys_src='TM'`. 해외 DB 주발은 전부 비어 있었음 → 해외 후보·팀 리포트 '키·주발' 열·국내 후보에 표시(ᵀᴹ 표시 + 툴팁). 점수·필터 미반영. 부수 변경: 시장가치 없이 연결만 된 선수도 `_tm_values` 결과에 포함 → 스쿼드 가치 '연결 선수 수'가 실제 연결 수(합계 금액 불변).
- ✅ **전 리그 정합성·무결성 점검**(11/25, 새 `analysis/audit_all_leagues.py --api http://127.0.0.1:5000`, 읽기 전용 — 해외 22개 DB·K리그·TM·API 응답): 운영 **OK 295 · FAIL 0 · WARN 32**(결과 `/home/rocky/audit_all_20261125.txt`). 찾아서 고친 것: **브라질 세리에B 승격 PO 4경기(라운드 없음)가 순위 흐름·팀 xG·예측력에 섞임** → 라운드 값이 과반인 리그는 라운드 없는 경기 제외(b0d4ae6, `verify_team_xg_sql.py`). 남은 WARN(모두 원인 확인): ① 해외 순위표가 1~3경기 늦음 = 순위표 수집 크론(월 06:30)이 월요일 새벽 경기 종료·공급자 반영 전에 돎 → **크론을 경기 수집 뒤(예: 09:30)로 옮기면 해결(사용자 확인 필요)** ② 공급자 선수 기록 이상(경기 0인데 출전시간, 평점<1) 리그당 0~24행 ③ 공급자 부분 라인업(11명 미만) 리그당 6~18경기 → 포메이션 집계 제외 중 ④ 감점 2팀(Southampton·Juve Stabia −4, 실제) ⑤ 리그1 같은 홈 대진 미래 경기 1(공급자, 미종료라 집계 무관) ⑥ 리가3 같은 선수 2레코드 1 ⑦ K리그 소속 팀 없는 선수 2(team 241802) ⑧ K1 경기별 출전시간·평점 NULL(11/30 크론 재시도) ⑨ TM 키 18cm 3명(화면은 140~215만 사용).
- ✅ **전문가 평가 후속(11/25)**: ① 영입 추천 **주발 필터**(`?foot=left|right` = 해당 발+양발, 주발 모름은 제외·수 표시, 국내 포지션·스타일·유사·해외 공통, `verify_foot_filter.py`) — 구현 중 team-recruit 안 meta 루프의 `foot` 변수가 필터 값을 덮어쓰던 것 발견 → `foot_f` ② 접근성: 팀 리포트 순위 흐름 텍스트 요약(최고·최저·마지막)+라운드별 표(details), 'ᵀᴹ' 에 화면낭독기 텍스트(`.tt-sr`) ③ 평점 소수 2자리 통일 ④ `get_league_db` 를 `mode=rw` 로 — 없는 리그 DB 를 0바이트 파일로 만들던 것 방지 ⑤ 예측력 r 에 95% 신뢰구간(Fisher z, 툴팁·최고 지표 옆). ✅ 해외 순위표 크론 06:30→09:30 이동(사용자 지시로 실행, 백업 `/home/rocky/crontab_backup_20261125_standings.txt`).
  - 크론 변경 명령(서버): `crontab -l > /home/rocky/crontab_backup_20261125_standings.txt && crontab -l | sed 's/^30 6 \* \* 1 \(.*--part season\)/30 9 * * 1 \1/' | crontab - && crontab -l | grep 'part season'`
- ✅ **팀 리포트 두 팀 비교**(cc8f4ef): 해외리그 탭 팀 리포트 '비교' 선택 → 순위 흐름 겹쳐 보기(실선 파랑/점선 주황 — 색만으로 구분 안 함)·지표 14개 나란히(순위·승점·득실·xG 차·xGA·스쿼드 가치 등 더 나은 쪽 초록 굵게). `ttTeamReport.compareHtml`.
- ✅ **K리그 팀 xG**: 공식 API xG 칸은 비어 있으나 경기별 선수 기록 `match_player_stats.expected_goals`(SofaScore)에 있음 → 팀 합(슈팅한 선수 중 xG 빠짐 K1 7/1550·K2 0/3590 — 합계 신뢰). `/api/kleague-team-xg?league=k1|k2` = 해외와 같은 형식(`_team_xg_payload` 공용·`_kleague_xg_games`). 시즌 리뷰 '리그 총평'에 팀 xG 표+예측력, '팀'에 xG 한 줄. 표 렌더러를 `ttXgInsight.tableHtml`·`teamLine` 으로 공용화(해외리그 탭도 사용). ⚠ K1 은 SofaScore 차단 기간(5~9월) 경기 xG 없음 → 제공 ~50%(경고 표시), K2 ~91%. 부수 수정: 박스 안 슈팅 미수집 리그에서 '박스 안 0%'로 보이던 것 → None.
- ⏭ **다음**: 날짜 대기 항목(11/30 크론·12/1 라인업·K2 11/29·K1 12/6 종료) · 주발 필터(왼발 수비수 등)는 사용자 요청 시.

## 0-000000000. ✅ 2026-11-24 — 영입 후보 목록 · 해외 후보 포메이션 · 정리
**모두 운영 배포·확인 완료(서버 HEAD = 로컬 main).** 상세 → `checklist/history.md` 2026-11-24.
- ✅ **라인업 수집기 크론 등록**(서버 crontab 월 08:30, `collect_apifootball_lineups.py --league all --apply --max-calls 600`) — 첫 실행 12/1. 운영 `kleague_players_2026.json` 177KB 정상(11/23 STEP 12 빈 파일 덮어쓰기는 6aaae46로 차단).
- ✅ **영입 후보 목록**(P1·P5): 모든 후보 표 ☆ 담기 → 팀별 localStorage(최대 10) → `★ 후보 목록 (N)` 비교 패널(국내/해외 구역 분리) → CSV(BOM·수식 인젝션 방어). `static/js/recruit_shortlist.js`(순수 로직, `tests/js/recruit_shortlist.test.js`). 설계·계획 `docs/superpowers/{specs,plans}/2026-11-24-recruit-shortlist*`.
- ✅ **해외 후보 포메이션 사실 표시**(P1·P5, 점수 불변): `overseas_formation.py`가 해외 DB `match_lineups.formation_slot` grid로 포메이션 복원 → `/api/overseas-recruit?team=<slug>` 가 `team_formation`·후보 `formation_main`·`fam_match`. 화면 `4-3-3 위주 · 3백 2/18경기`, 0이면 `⚠ 3백 선발 경험 없음`. `_overseas_rows` 10분 메모이즈(_PRED_CACHE). 운영 확인: 부천(3-4-3) 윙어 후보 ⚠, 수원(4-4-2) 대비 결과 정상, 응답 ≤0.2s. 검증 `analysis/verify_overseas_formation.py`·`verify_overseas_rows_cache.py`.
- ✅ **정리**: 1회성 분석 스크립트 6개·탐색 PNG 14개(`analysis/ARCHIVED.md`) · `style.css` 미사용 규칙 332개 제거 359→321KB(10화면×1280·375 계산 스타일 전후 동일, 도구 `analysis/audit_unused_css.py`) · `.gitignore` SQLite 임시 파일.
- ✅ **일본 J리그 추가**(768f7a6 등): J1(API 98, 시즌 표기 2027 = 2026-08~2027-06) 순위·선수 606·경기 150·라인업 150(라벨 실패 0) 운영 수집 → 해외리그 탭·영입 추천 해외 후보에 포함(추정 계수 J1 0.85). J2(API 99)는 coverage 표시와 달리 선수 6명·라인업 7/180경기라 **순위표만**. 크론: 월 06:30 `--league all`(J1·J2 시즌) · 07:30 루프에 `jleague1` 추가(경기별, 서버 crontab 백업 `/home/rocky/crontab_backup_20261124.txt`) · 08:30 라인업 `all`(J1). 검증 `analysis/verify_jleague_registry.py`. ⚠ 2027-28부터 J1 API 시즌 표기 2028 → `season_ids`·수집기 시즌 갱신 필요.
- ✅ **J2 영입 후보 = 2025 시즌 기록**(b205cf7): 이번 시즌 선수 기록 미제공 → 수집기 `PLAYER_SEASON={"jleague2": 2025}`로 916명, 해외리그 탭은 순위표만. 해외 후보 선수 기록·포메이션을 리그별 기록 시즌(`_os_stats_season`, events.season_id)으로 한정(2027 전 할 일 선반영). ⚠ J2는 라인업이 없어 세부 포지션(ST·W·CB…) 라벨이 없음 → 세부 포지션 추천엔 안 나오고 GK·대분류에서만 후보.
- ✅ **라운드별 순위 추이 툴팁 수정**(e1c7d3d, 사용자 제보): 꼴찌가 '1'로 보이던 것(뒤집힌 y 표시) → 실제 순위 툴팁 + 가로 십자선 끔.
- ⛔ **J1 SofaScore 슈팅맵·평균 위치 — 보류(11/25)**: 11/25 재시도도 403, 사용자 일반 Chrome에서도 `{"error":{"code":403,"reason":"challenge"}}` → 로컬 IP까지 확인 대상(운영 서버는 이전부터 403). 우회(TLS 위장·쿠키 이식·IP 변경)는 하지 않기로 했으므로 사실상 불가. 코드(362635f)는 그대로 두고 화면은 데이터 없으면 숨김. 차단이 풀리면 아래 절차로 15분 수집 가능. 이전 메모: 11/24 로컬에서 확인 요청 6회는 200이었으나 이후 로컬도 403 → 우회하지 않고 중단. 차단이 풀리면(로컬 PC에서):
  1) 서버 스냅샷 받기: `ssh ... "sqlite3 /opt/today_tactics/jleague1.db '.backup /home/rocky/jleague1_snap.db'"` → `scp` 로 로컬
  2) `python crawlers/collect_sofascore_overseas.py --league jleague1 --db <사본>` (dry-run: 매칭 수 확인) → `--apply` (종료 ~150경기 × 2요청, 1.5초 간격 ≈ 8분)
  3) 사본을 서버 `/home/rocky/jleague1_extras.db` 로 올려 `venv/bin/python crawlers/import_overseas_extras.py --src /home/rocky/jleague1_extras.db --dst /opt/today_tactics/jleague1.db --apply --backup-dir /home/rocky` → 캐시 무효화
  → 해외리그 탭 J1에 '🎯 팀 슈팅·진형' 섹션이 자동으로 나타남(`hasShotmap`). 2단계(선수 히트맵 ~4,200요청)는 1단계 결과 보고 결정.
- ✅ **새 데이터 정합성 감사**(11/25, `analysis/audit_new_data.py` 서버 실행): J1 일정 380·종료 150 = 순위표 합산 일치(20/20팀)·승점·라인업 300/300 복원·포지션 라벨 0 누락·팀 기록 150/150·슈팅 논리·점유율 합·xG↔득점 r=0.50 모두 OK. 남은 WARN 3(설명됨): J1 xG 결측 21경기(공급자) · TM 1명↔우리 2명 5건(= players.db 기존 중복 레코드) · TM 최근 시즌<2025 연결 2,056명(→ 기준일 2025-06 이전 시장가치는 화면·필터에서 숨김, 21aeeb1). 감사로 찾은 오연결(Jae-jun↔Jae-min Ahn) 수정 — 한국어 로마자 정규화 규칙, 연결 6,978명. 크론 등록 완료(월 08:15 팀 xG · 09:00 TM 연결, 백업 `/home/rocky/crontab_backup_20261125.txt`).
- ✅ **Transfermarkt 시장가치**(f53f7eb, 11/25): 공개 데이터셋(github.com/dcaribou/transfermarkt-datasets, CC0 배포 — 사이트 직접 수집 아님)을 `crawlers/import_transfermarkt.py --apply`로 운영 `transfermarkt.db`(56MB, gitignored) 적재. 연결(생년월일+이름) 18개 리그 7,017명 — K리그 744(K1 위주, K2 클럽은 데이터셋 없음)·J1 89%·EPL 91%·분데스 83%·세리에A 85%. 영입 추천 국내·해외 후보에 '💶 €1.0M'(기준일 툴팁). ⚠ 데이터셋 업데이트가 2026-07부터 멈춤(시장가치 ~2026-06-12) → 새로 들어온 선수는 연결 안 됨. 우리 DB에 선수가 늘면 `import_transfermarkt.py --apply` 재실행(약 1분)으로 연결만 갱신 — 주간 크론 후보(사용자 등록): `0 9 * * 1 cd /opt/today_tactics && venv/bin/python crawlers/import_transfermarkt.py --apply >> /var/log/today_tactics/apifootball.log 2>&1`. ✅ 11/25 시장가치 상한 필터 추가(영입 추천 '시장가치' 선택: €1M/€3M/€5M 기본/€10M/제한 없음 — 국내·해외 후보 공통, 값 없는 선수는 유지, 제외 수 표시, `?max_value=`).
- ✅ **J1 경기별 팀 xG**(9f74048, 11/25): `collect_apifootball --part teamstats`(TEAM_STATS_LEAGUES={jleague1}) → 리그 DB `match_team_stats`. 운영 150경기 수집(150호출) — 300행 중 xG 없는 42행(21경기, 공급자 미제공 → xG 집계 제외). 해외리그 탭 J1에 '📈 팀 xG'(`/api/league/<code>/team-xg`). 실데이터 확인: xG 차 1위 히로시마(+1.76/경기)·2위 FC도쿄 = 실제 순위 2·1위. ✅ 주간 크론 등록됨(11/25): `15 8 * * 1 cd /opt/today_tactics && venv/bin/python crawlers/collect_apifootball.py --league jleague1 --part teamstats --apply --max-calls 100 >> /var/log/today_tactics/apifootball.log 2>&1`
- 💭 **J리그 xG 대체 소스 조사(11/24)**: ① **API-Football `/fixtures/statistics`에 J1 경기별 팀 xG 있음**(확인: 감바 0.97 vs 오카야마 0.68, 슈팅·박스 안 슈팅·점유율 포함) — 시즌 150호출·주 10호출, 정식 계약 범위 → 다음 작업 후보(J1 xG 운 보정 등). ② Hudl StatsBomb 무료 J1 2024 이벤트 데이터(슈팅 좌표·xG·압박) — 과거 시즌만, 라이선스 확인 필요. ③ FBref(Opta 고급 데이터 철수·스크랩 데이터로 도구 제작은 허락 필요)·FotMob(자동 수집 불가)·Football LAB(웹 서비스 이용은 문의 필요)은 부적합. SofaScore 우회(TLS 위장·쿠키 이식·IP 변경)는 하지 않기로 함.
- ✅ **기존 버그 수정(계수)**: `'brasileirao'.startswith('brasileiro')`가 거짓이라 브라질 1부 후보에 유럽 1.0이 적용되던 것 → 설계대로 0.90(`_os_league_factor`). 순위표만 리그는 해외 후보 표본에서 제외(`_os_rows_league_ok`).
- ✅ **기존 버그 수정**: 경기 후 요약 카드 '순위 변동' 줄이 영입 표 `.rc-rank{width:22px}`에 걸려 22px로 찌그러지던 것 → 영입 쪽 `.rc-idx`로 분리(538px).
- ⏳ **남은 일(날짜 대기)**: 11/30 크론 — K1 mps `minutes_played`·`rating` NULL 재시도 결과(비면 원인 조사) · 12/1 08:30 라인업 크론 첫 실행(`/var/log/today_tactics/apifootball.log`) · K2(11/29)·K1(12/6) 종료 후 리그 총평 '최종'·PO 일정 · 승강 PO 후 TEAMS(Red) · ~~2027 전: 해외 포메이션 집계 최신 시즌 한정~~ ✅ 11/24 선반영.
- 💭 **사용자 결정 대기**: 해외 선수 한글 이름 출처 · K1 2020~2025 히트맵 백필(운영 대량 쓰기) · 해외 보정 계수 재추정(1월 이적시장 뒤).
- 보류: 예측 K1 2024 기준선 미달(`analysis/predict_tuning_sweep.py`) · CSS 같은 선택자 중복 정의 23곳(덮어쓰기 순서 의존이라 보류) · 하위 리그 선발 ID 누락 경기는 포메이션 집계 제외(안전 방향).

## 0-00000000. ✅ 2026-11-19 — 해외 후보 현실성 필터 · 세부 포지션
- ✅ 커밋·푸시(운영 배포됨): 34a83da 여름 이적 반영 스쿼드 동기화(update_data STEP 30) · 858b407 팀 탭 모드 전환 잔상 수정 · e36bc5c **해외 후보 현실성 필터**(1·2부 상위 1/3 구단 소속 제외, 기본 ON, 팀 순위 표시) · cf71112 `crawlers/collect_apifootball_lineups.py`(선발 라인업 → `match_lineups.detail_pos`) · 5baf778 해외 후보 **세부 포지션**(GK·CB·FB·DM·CM·AM·W·ST).
- ✅ 운영 라인업 수집 완료(11/19 00:31~, 로그 `/home/rocky/lineups_20261119.log`): 14개 리그 경기 81~369건·선발 1,782~7,744행, 총 API 호출 2,176(일일 잔여 약 5,400). 라벨 불가(포메이션/grid 불일치) 행은 세리에B 100·리그2 88·브라질B 143 등 일부 — 의도적 제외. 브라질 세리에C는 순위표만 수집이라 건너뜀.
- ✅ 캐시 무효화(`.cache_generation` touch + `/api/cache-invalidate`) 후 운영 화면 확인: 영입 추천 → 해외 후보에 '골키퍼 (선발 N)'·팀 순위 표시, 콘솔 에러 없음. CB 등은 API 응답으로만 확인(화면은 GK만).
- 참고: 시즌 중이라 최소 출전 기준이 리그 최대 출전의 절반으로 낮아져 450~900분 후보가 보일 수 있음(`main.py` `_overseas_rows`, 설계). 라인업 수집기는 `update_data.py`에 편입돼 있지 않고 이번엔 수동 실행(서버 crontab 등록 여부는 미확인) — 새 경기 라벨이 필요하면 `--league all --apply`로 재실행.
- ✅ **11/20 UI·QA 후속(운영 배포·확인 완료, 서버 HEAD 24a3e17)**: afb8dfb 해외 후보 '보정' 열 — 계수 1.0이면 종합과 중복 대신 '–' · f5e40bf 영입 추천 표 700px 이하 가로 스크롤(`style.css?v=138`) · 24a3e17 툴바 480px 이하 줄바꿈으로 폰 폭 오버플로 해소(`?v=139`) + `qa_check.py` 포메이션 표본 상한 34→38(시즌 말 35경기는 정상). 서버 `qa_check.py` **192/192 PASS**. 1280px Chromium·Firefox·WebKit 동일·콘솔 에러 없음.
- ⏭ **다음**: 11/23 크론 점검(위 11/18 항목) + **전문가별 잔여 작업(11/21 진행 예정)**:
  - ~~**P1·P5 감독/코치**: 해외 후보 전술 맥락(포메이션 적합도) · 후보 저장·비교·내보내기~~ ✅ 11/24.
  - **P2 팬**: 해외 후보 이름·국적 한글화/병기 — 한글명 출처가 없어 오기 위험, **데이터 출처부터 결정** · 엠블럼/사진.
  - **P3 선수**: 해외 후보 동선/히트맵 대체 수단 · K1 과거 시즌 히트맵 백필(운영 DB 대량 쓰기, 사용자 확인).
  - **P4 분석가**: 리그 보정 계수 검증(현재 추정) · 시즌 중 최소 출전 기준(리그 최대의 절반) 혼재 표시 · 예측 K1 2024 기준선 미달(보류 중).
  - **P6 UI**: ✅ 11/23 키보드·ARIA·375px 점검 완료(아래 0-00000000-a).
  - **P7 보안**: 이번 세션 미점검 — `collect_apifootball_lineups.py` API 키·응답 검증, 가비아 방화벽 SSH 화이트리스트(백로그). (`/api/cache-invalidate`는 로컬/`UPDATE_SECRET` 한정으로 확인됨)
  - **QA/프로세스**: 6인 관점 체크·최종 컨펌(C1·C2) 정식 수행 · 라인업 수집기 크론 편입 ✅(11/24).

## 0-00000000-a. ✅ 2026-11-23 — 11/23 크론 점검 완료
- ✅ `update_data.py --days 14` 1947s 완료(실패 STEP 3 SofaScore 403뿐·대체 보완) · 11/21~22 14경기(K1 6·K2 8) 전부 events·라인업 복원(STEP 23 560행)·공식 선수 기록(STEP 27 14/14) · STEP 21 대상 0(득점·카드·교체 이미 채움 — 감사 K1·K2 공백 0일) · STEP 29 교체 쌍 없음 · 패스 8/14(미공개 6 재시도) · 공식 히트맵 미공개 10(약 1주 뒤) · 중복 이벤트 0그룹 · 서버 HEAD=7ef65d9 · `qa_check` **192/192** · `/health` 200 · 디스크 22%.
- ⚠ **K1 SofaScore 선수 스탯 빈 행**: K1 6경기 mps 40행씩 들어갔지만 `minutes_played`·`rating` 전부 NULL(K2는 정상). 감사에서 K1 평점·슈팅맵·평균 위치·히트맵 '마지막 11/08'로 보이는 원인. `backfill_k1_mps.py` 대상 조건이 `minutes_played>0` 기준이라 **다음 월(11/30) 크론에서 자동 재시도** — 11/30에도 비면 SofaScore K1 스탯 미제공으로 보고 원인 조사.
- 참고: `crawlers/dedupe_events.py`는 정리됨(`ARCHIVED.md`) — 중복 점검은 events (home, away, KST 날짜) 그룹 SQL로 대체.
- ✅ 로컬 커밋(**미푸시 — 다음 배포에 같이**): 34f1f81 보안(라인업 수집 응답 검증·`posLabel` 이스케이프) · 8a99db4 **`ci_deploy.sh` reset 시 `data/*.json` 보존**. ⚠ 기존 스크립트는 배포마다 서버 `kleague_results_2026.json`·`kleague_players_2026.json`을 저장소 11/1 버전으로 되돌림(다음 크론까지 `/api/results` 과거 상태). 8a99db4를 **처음 배포하는 그 1회는 서버의 옛 스크립트로 돌므로** 푸시 직전 서버 JSON 2개를 `~/data_keep_YYYYMMDD/`에 복사 → 배포 후 되돌리고 `/api/cache-invalidate`. 그다음 배포부터는 자동.
- ✅ **라인업 수집기 크론 편입 완료(2026-11-24 서버 crontab 등록 확인)** — 월 08:30, 07:30 해외 경기 기록 뒤 (같은 날 운영 `kleague_players_2026.json` 177KB 정상 확인):
  `30 8 * * 1 cd /opt/today_tactics && venv/bin/python crawlers/collect_apifootball_lineups.py --league all --apply --max-calls 600 >> /var/log/today_tactics/apifootball.log 2>&1`
  근거(크론): 11/23 해외 수집 후 오늘 남은 호출 ≈6,930 · 주간 증분 ≈ 리그 14 일정 호출 + 새 경기 150~200 · 11/19 이후 2주 밀린 분도 600 이내. 순위표만 수집하는 리그는 호출 없이 건너뜀. 기본 `--reserve 500`.
- 📊 **해외 리그 보정 계수 검증(P4)** — `analysis/verify_league_factors.py`(읽기 전용, 같은 API 선수 ID가 두 리그에 있는 시즌 중 이적 선수의 분당 생산 비율 + 부트스트랩 CI). 운영 DB 11/23: 겹침 31명 중 **브라질 1↔2부 23명만 의미**(유럽 쌍은 1~2명 — 1월 이적시장 뒤 재실행).
  - 1부÷2부 분당: 키패스 0.78(95%CI 0.62~1.01) · 슈팅 0.84 · 골 0.64(0.35~1.37) · 드리블 0.94 → **공격 지표는 1부에서 약 0.8배** — 현 가정 0.89와 방향 일치, 크기는 CI 안(검증도 반증도 못 함).
  - 태클+인터셉트 **1.26(1.05~1.57, 유의)** — 1부로 올라간 선수가 약팀에서 수비를 더 함(팀 맥락). 리그 내 백분위도 +9.9 → **수비 볼륨 지표(CB·DM 가중 0.45~0.5)는 리그 수준보다 팀 전력을 반영** — 수비 중심 포지션에 균일 계수를 곱하는 근거 없음.
  - 결론: 계수 변경 안 함(스탯 공식 = Red, 근거 부족). 앱 문구 '추정치·미검증' 유지가 맞음. 개선 후보(사용자 결정): ① 수비 볼륨 지표를 팀 점유/실점 맥락으로 보정 ② 1월 이적시장 뒤 유럽 1↔2부 표본으로 재추정.

- ♿ **UI 접근성 점검(P6, 로컬 Playwright 1280·375 · 6개 탭 + 팀 5모드, Chromium·Firefox)**: 이름 없는 컨트롤 0 · 375px 가로 스크롤 0 · 탭 목록 화살표 키 동작 · 콘솔 에러 0. 수정: ① 온보딩 대화상자 — 열릴 때 포커스 이동·Tab 창 안 순환·Esc 닫기·포커스 복귀·localStorage try/catch(`onboarding.js?v=2`) ② 히트맵 검색창 포커스 링 ③ 닫힌 선수 서랍 `visibility:hidden`(화면 밖 Tab 포커스 차단) ④ 대비 4.5:1 미달 → `--text-muted`: 라운드 탭·`ksb-sub`·`ld-*` 필터·`pr-empty`·'선수 없음', 즐겨찾기 ☆ 0.3→0.55 (`style.css?v=140`, `app.js?v=22`).
  - ✅ (사용자 위임으로 처리) **12px 미만 글자 일괄 정리**: `style.css` rem/px 선언 385개 → 12px(0.75rem). 화면 10개 × 1280·375 전후 측정 — 새 잘림 0·가로 넘침 0(Chromium·Firefox), 폰 폭 전술판 +148px·예측 +163px(라운드 탭 줄바꿈). 남은 12px 미만 = 전술판 HUD 한 글자 배지(`fhud-chip-letter`·`kit-toggle-btn`, em 단위) — 원형 배지라 의도적 예외.
  - ✅ **`--accent-strong: #c9304b`** 신설(흰 글자 5.3:1) — 흰 글자를 올리는 빨강 배경 4곳(활성 상단 탭·팀 선택 hover·배지·매치 스트립 hover)만 교체, `--accent` 자체는 그대로. `ssb-sub`·`flow-step` 흰색 0.4→0.6. `style.css?v=142`.
  - 남은 경계값(무시): `league-tab-btn` 4.38 · 빨강 h2 4.46(큰 글자) · 오탐 `kit-toggle-btn`(유니폼 색)·`action-btn`·장식 구분 기호.

## 0-0000000. ✅ 2026-11-18 — 11/16 크론 점검 완료
- ✅ 11/16(월)·11/17(화) 크론 정상: 연도 자동 전환(`update_results_2026.py` 2026 K1·K2 done) · STEP 29 교체할 쌍 없음 · 11/17 `--official-only` 31.4s '모든 STEP 정상' · 해외 2·3부 크론 정상(segunda 10·brasileirob 7경기) · `/health` 200 · 서버 HEAD=로컬. 실패는 SofaScore 403(STEP 3 라인업·히트맵)뿐으로 기존 알려진 증상. 공식 히트맵 3경기 미공개는 정상 범위(약 1주 뒤 공개).
- ✅ 운영 `/home/rocky/players_pre_*_2026111*.db` 백업 4개(약 1.8GB) 삭제(사용자 승인). 디스크 25%→21%. 이제 `players_pre_*` 없음.
- ⏭ **다음**: 11/21~22 경기 재개 → **11/23(월)** 크론 뒤 카드·득점 자동 채움(STEP 21)·STEP 29 확인. 이후 일정은 아래 11/15 표 그대로.
- 참고: 로그는 매일 00:00 회전 — 전날 실행분은 `update.log-YYYYMMDD`(당일 회전분은 비압축, 이전은 `.gz`)에서 확인.

## 0-000000. 🗓 2026-11-15 — 시즌 마감 대기 (이전 · 일정표는 유효)
**오늘 완료(모두 운영 배포됨)**: 세리에C '순위표만 제공' 전환(14bf29a) · 수집 파이프라인 연도 자동 전환(b713bbc) · 스카우팅 요약 크로스 브라우저 확인 · **리그 총평**(7a788c8, 시즌 리뷰 [팀|리그 총평] 토글 — 운영에서 공식 순위표와 K1·K2 전부 일치 확인) · 카드 데이터 점검(이미 최신, 변경 없음) · 오래된 백업 DB 삭제(로컬 4개·운영 2개).
**남은 작업은 전부 날짜 대기 — 지금 할 코드 작업 없음.** 일정(운영 DB·공식 일정 일치): K1 잔여 18경기 11/21~22·11/28~29·12/5~6 · K2 잔여 16경기 11/21~22·11/28~29 · 승강 PO/K2 PO는 일정 미등록.

| 시점 | 할 일 |
|---|---|
| **11/16(월)** 05:00·07:30 | ① `update_data.py --days 14` 첫 실행 로그 — 연도 자동 전환(STEP 16 `--years`·`update_results_2026.py`·`fetch_next_round.py` 300일) 정상 여부, STEP 29 첫 실행·주말 히트맵 ② 해외 2·3부 경기별 기록 크론 첫 실행(`/var/log/today_tactics/apifootball.log`) ③ 운영 `/home/rocky/players_pre_*_2026111*.db` 백업 4개(약 1.7GB) 삭제 |
| 11/21~11/29 | 경기 재개 후 월·화 수집이 카드·득점 자동 채움 확인(공식 API STEP 21) |
| 11/29 이후 | K2 정규 종료 → 리그 총평 K2 '최종' 표시 확인 · 승격 PO 일정 확인 |
| 12/6 이후 | K1 종료 → 리그 총평 K1 '최종'·파이널 순위 확인 · 승강 PO 일정 확인 |
| 승강 PO 종료 후 | **(Red, 사용자 확인)** `TEAMS` league 반영 · `_PO_*` 2027 규정 갱신 · 2027 일정 공개 시 `_fetch_k1/k2_all_games` 동작 확인 |

**기타 후보(우선순위 낮음)**: 브라질 세리에C 외 3부 조 나뉜 순위표 확인 · K1 과거 시즌(2020~2025) 히트맵 백필(운영 DB 대량 쓰기, 확인 필요) · 스토리형 인사이트(11/2 보류) · 가비아 방화벽 SSH 화이트리스트.
**로컬 메모**: 로컬 `players.db`는 11/12 스냅샷이라 운영보다 1라운드 뒤(공식 순위표 대조는 운영에서). 상세 → `checklist/backlog.md`.

## 0-00000. 🌙 2026-11-12 밤 — 해외 하위 리그 + 해외 후보 영입 추천
**상세는 `checklist/work-log-2026-11-12.md`.**
- ✅ 해외 2·3부 15개 등록·운영 수집 완료(순위표만 6개 포함). 코드 배포됨(70ecb00).
- ✅ `/api/overseas-recruit` + 영입 추천 탭 '🌍 해외 후보 보기' 구현(보정 계수는 추정·미검증).
- ⏳ 다음: 해외 탭 노출 + 브라우저 확인 · 해외 후보 실제 응답/화면 검증 · 주간 크론 · 브라질 Série C(29명) 확인.

## 0-0000. 🏠 2026-11-11 밤 — 집에서 이어 할 작업 (최신)
1. **해외 하위 리그(2·3부) 추가** — `checklist/backlog.md` '🌍 해외 하위 리그' 항목에 API-Football 리그 id·커버리지 표·작업 순서 정리됨. **범위 A/B 먼저 결정**(A: 선수 기록 있는 리그만 / B: 순위표만 3부까지).
2. 해외 탭 다시 노출(`templates/index.html` 주석 해제 + 브라우저 확인) · 주간 크론(`collect_apifootball.py --league all --apply`).
- 새 PC면 API 키 파일 `~/.apifootball_key` 필요(저장소에 없음 — 운영 `/home/rocky/.apifootball_key`와 같은 값). 1부 6개 리그는 운영 수집 완료(11/11, work-log-2026-11-10.md 끝부분).
- 11/16(월) 05:00 크론 뒤: STEP 29 첫 실행·주말 히트맵 확인 → 운영 `/home/rocky/players_pre_*_2026111*.db` 백업 4개 삭제.

## 0-000. 🗓 2026-11-10 화 크론 확인 + 예측 기준선 검증
**상세는 `checklist/work-log-2026-11-10.md`.** 요약:
- ✅ 화 05:00 `--official-only` 첫 실행 정상(47s) — 패스 네트워크 미공개 7→0, 배지 '데이터 2026-11-10 05:00' 정상. 공식 히트맵은 주말분 아직 미공개 + 김해 2경기(10/24·11/1) 장기 미공개.
- ✅ 예측 백테스트에 기준선 3종(홈 승·승점률·리그 분포) + Brier skill + '기준선 대비 ±%p' 배너. 2026 표본 밖: K1 +8.8%p · K2 +4.9%p. **K1 2024는 −13.9%p**(무승부 과다 예측) → backlog P1 'K1 예측 시즌 간 불안정'.
- ✅ (사용자 승인) **K1 홈 이점 롤링 추정 적용** — 고정 0.98/1.02 → 직전 228경기 홈/원정 득점비. K1 3시즌 40.1→43.1%, Brier 개선, K2 미적용. K1 2024는 여전히 −8.8%p(잔여 backlog).
- ✅ 히트맵 즉시 수집: 공식 API는 약 1주 뒤 공개라 0건 → SofaScore 히트맵 API는 열려 있어 주말 14경기 수집.
- ✅ **용인FC 16경기 경기 ID 재생성 교정**(SofaScore 구 ID 404 → `crawlers/remap_event_ids.py`로 운영 16쌍 교체, 백업 `/home/rocky/players_pre_remap_20261110.db`) → mps·라인업·히트맵 채움, mps 없는 종료 경기 0. 중복 예정 경기 2건(구 ID) 삭제. 재발 방지 = **update_data STEP 29**(월 크론 자동 감지·교체, 예정 경기 중복은 경고만).
- ✅ 남은 작업 1~6 처리: STEP 29 편입 · K1 예측 불안정 '알려진 한계' 종료 · 스카우팅 카드 3브라우저 확인 · 김해 2경기 결측 해소(라인업 복원 중복 선수 규칙 추가) → 2026 종료 경기 히트맵·라인업·mps 결측 0. ⏳ 11/16 크론 확인 후 `/home/rocky/players_pre_remap_20261110.db` 삭제.
- ✅ **승강 PO 시나리오 카드**(경기예측 탭): `/api/promotion-playoff` — K1 12위 vs K2 승격 PO 결승 패자 대진 확률 + 홈앤드어웨이 승산(리그 간 격차 보정 K2 ×0.68/×1.39, 범위 병기) + 팀 특징·맞대결·과거 승강 PO. 2026 특례 규정 기준(김천 자동 강등) — 2027엔 `_PO_RULES`·`_PO_NO_PO_TEAM` 재검토.
- ✅ **2027 전환 준비**(`_current_season()`·`ttSeason()` — 남은 파이프라인 파일명·TEAMS 승강은 시즌 후, backlog) · **정리·최적화**(crawlers 4·analysis 5 보관, 죽은 코드·`_league_tid` 이중 정의 제거, `_team_xg` 7배 가속) · **팀별 영입 추천**(팀 탭 '🧭 영입 추천', `/api/team-recruit`).
- ✅ 로컬 `players.db.bak-20261106`(258MB)·빈 `epl.db` 사용자가 직접 삭제(11/10).
- ✅ nginx `/static/dev/` 404 규칙은 **이미 운영 반영됨**(11/10 확인: 서버 conf = 저장소 파일 동일, `/static/dev/chart_spike.html` → 404). 대기 항목 종료.

## 0-00. 🗓 2026-11-09 크론 점검
**상세는 `checklist/work-log-2026-11-09.md`.** 요약:
- ✅ 11/9 05:00 크론 정상 — 실패 STEP [3](SofaScore 라인업 403, 예상됨·STEP 23이 13경기 복원)만. STEP 23~28 OK, STEP 26 PO 신규 0·K1 잔류 0(QA 실패 1건 해소 조건 충족), 03:00 백업 OK, `/health` 200.
- ✅ 주말 경기 공식 데이터 미공개분(히트맵 10·패스 네트워크 7·PK 28) → **화 05:00 크론 `update_data.py --official-only` 추가**(backlog P1 '공식 API 미공개분 주중 재수집 크론'). 11/10(화) 첫 실행이 주말분을 채움 → 11/10 `update.log`에서 STEP 22·24 미공개 감소 확인.
- ✅ 보완: **헤더 신선도 배지 복구**(운영에서 항상 '데이터 기준 미확인'이던 버그 — `update_data.py`가 `.update_status.json` 기록, `/api/update-status`가 읽음, 일정은 main.py `_CRON_UPDATE_SLOTS` = 서버 crontab과 동기 유지) · **패스 네트워크 선택 선수 → 선수 분석 모달 버튼**(매핑 97.7%). QA 180/180.
- ⏳ 11/8 커밋 nginx `/static/dev/` 404 → **운영 nginx 재로드 필요(root 콘솔)**.
- 📊 전체 점검(데이터가 유의미한가): 공식 기록·패스 네트워크는 신뢰, xG·세부 스탯은 조건부, **예측은 기준선 대비 검증 근거 없음** → **다음 작업 = 예측 모델 검증 리포트**(backlog P1, 사용자 보류 중). 표는 work-log 11/9 '전체 점검'.
- ⏳ 11/10(화) 05:00 이후: `update.log`에서 official-only 실행 확인 + 운영 `.update_status.json` 생성·배지 '데이터 2026-11-10 05:xx' 표시 확인.

## 0-0. 🖥 2026-11-07 레이아웃 개편 마감
**상세·구현 메모·잔여는 `checklist/work-log-2026-11-07.md`.** 요약:
- ✅ 페이지 최대 폭 **1600px**(`#app`) · 탭바 헤더 바로 아래 sticky · **심화 인사이트는 팀 탭 3번째 모드**(선수 탭=랭킹·카드) · 시즌 시뮬 바=경기예측 탭 · 매치 선택 영역은 전술판·경기예측만, 그 외 탭은 한 줄 요약+'변경' · 전술판 HUD 한 줄 복구(선수 개별분석 패널 460px) · 매치 선택 헤더 바 형태+접힘 시 선택 매치 칩. 캐시 `style.css?v=124`·`workspace.js?v=19`·`insights.js?v=61`.
- 🚀 **배포 = `git push origin main`만** (GitHub Actions 'Deploy to production'이 운영 reset+restart). 운영 HEAD `1efb258` 일치 확인. `deploy/deploy.sh`는 **운영 `players.db`를 덮어쓰므로 쓰지 말 것**(백업 없음·users 테이블 손실).
- ✅ 잔여 ①~④·요약 줄 표기는 11/8 처리(`checklist/backlog.md` P2 '11/7 레이아웃 개편 후속'), ⑤ 11/9 크론 점검은 위 0-00에서 완료.

## 0-A. 🌙 2026-11-04 새벽 중단 지점 (가장 먼저 읽을 것)
**상세·명령·함정은 `checklist/work-log-2026-11-04.md`.** 요약:
- ✅ **11/4 낮 갱신**: `--fill-missing` 완료(212명 추가·문제 경기 0, 캐시 갱신 완료) · 03:00 백업 크론 성공 · 득점 불일치 27/871경기(공식 원본 한계, 리포트가 보정) · QA 식 보정 커밋 `1ac40ef`. **name_ko REVIEW 8건 운영 적용 완료(22:10, 롤백 JSON `name_ko_fix_rollback_20261104_221005.json`)**. 상세 `checklist/work-log-2026-11-04.md` §0-A.
- 오늘 배포 완료: 공식 선수 리포트 API+화면(SofaScore/공식 전환), 이름 중복 해소, **players.name_ko 교정 145건(운영 DB 변경, 롤백 JSON·백업 있음)**, 공식 리포트 득점 보정, 수집기 출전 ID 보강. 마지막 코드 커밋 `003a38f`.
- ✅ PO 14건 재분류 운영 적용(22:31) · 공식 탭 기본값 전환(자동 SofaScore 폴백)·비교 모달 출처 전환 구현. 이상민 875787 name_ko 교정 적용(22:50). 데이터 정합성 작업은 근거 확실한 건 완료 — 잔여(이름 없는 93명·중복 321그룹·득점 27경기)는 의도적 보류. 다음: 11/9 크론 확인(STEP 23~28, PO 재분류). QA 120/121 — 실패 1건은 11/9 크론 PO 재분류 대기.
- 📝 **11/5 새벽 마감 기록(분석·인사이트 개편 후 잔여 작업)** — 배포·동기화 완료 상태. 상세 `checklist/work-log-2026-11-04.md` §0-A.
  - ✅ 오늘 끝낸 것: 데이터 정합성(name_ko 154건·PO 14건·events 중복 17건 병합) · 선수 리포트 개선(공식 탭 기본+폴백·퍼센타일 라벨·필터 한 줄·'전체' 연도=`year=all`·한 줄 해석) · 경기 후 요약(이야기 후보 점수제, `insights`) · 프리매치 브리핑(우리×상대 매치업 결론) · 인사이트>심화 '리그 화제 포인트'(`/api/insights/storylines`) · 팀 분석 모달 '한 줄 진단' · 패스 네트워크 경기 드롭다운 가독성.
  - ⏳ **잔여(우선순위순)**: ~~① 심화 탭 기존 카드 한 줄 해석 일괄 적용~~ ✅ 11/5 배포(`7f8024d`, insights.js?v=46·style v113 — 9개 카드, 유의하지 않으면 단정 안 함) ② 상대 맞춤 인사이트 — ✅ 상대 수준별 성적 11/5 배포(`66a5aac`, `/api/insights/opponent-strength`, 심화 탭 카드 · 리그 후반엔 일정 보정 효과≈0이라 등급별 성적 중심) · ✅ 실점 약점 지도 11/5 배포(`d7026b3`, `/api/insights/defensive-weakness` — 허용 슈팅 분포 vs 리그, 좌우 측면 미구분) · ✅ 포메이션 상성 11/5 배포(`054b196`, `/api/insights/formation-matchup`, insights.js?v=49 — 팀 평소 PPG 대비 잔차, z≥1.96·10경기↑만 유의, 다중 비교 주의 문구) ③ ✅ 11/5 운영 확인(Chromium·Firefox·Edge 헤드리스: 화제 포인트·포메이션 상성·상대 수준별·실점 약점 카드 렌더 일치·콘솔 에러 0·가로 스크롤 없음; 패스 네트워크 드롭다운은 CSS `color-scheme: dark`+옵션 배경으로 처리 확인 — 네이티브 열린 목록 자체는 헤드리스로 못 찍어 **사람 눈 확인만 남음**, 경기 후 요약 카드 핵심 포인트 줄도 눈 확인 남음) ④ **11/9(월) 크론 점검**(아래 절차 — 세션 예약은 세션이 닫히면 사라짐, 새 세션에서 "11/9 크론 점검"이라 요청) ⑤ 보류: 이름 없는 선수 93명·중복 레코드 321그룹·김포 김도혁 오기 2건·2024 NULL 점수 2경기·득점 불일치 27경기(공식 원본 한계).
  - ✅ **11/5 저녁 추가 배포 3종**(모두 인사이트>심화 탭, `insights.js?v=52`·`style.css?v=115`, qa_check 143/144 — 실패 1건은 11/9 PO 재분류 대기): ① 포메이션 상성 `054b196` ② 라운드별 순위 추이 `834961e`+`9c866c2`(`/api/insights/standings-trend`, 승점→득실차→다득점, 전 경기 끝난 라운드만, SVG 순위선+표, 팀명 클릭 강조) ③ 날씨 영향 `af1b047`(`/api/insights/weather-effect`, 기본 `league=all` 합산, 득점·홈 승률을 리그·시즌 평균 대비로 보정, |z|≥2.5·30경기↑만 유의). **운영 결과: 날씨·포메이션 모두 대체로 '통계적 근거 없음'** — 이게 정상 결론이니 억지로 유의하게 만들지 말 것.
  - 🧪 **교훈(11/5)**: 로컬 `players.db`(11/5 00:15)로 날씨를 보니 28℃↑ 득점이 z=2.6(유의)이었는데 **운영 전체 데이터(2,148경기)에선 z≈2.4로 기준 미달** — 로컬 DB가 운영보다 작고 일부 테이블(`kleague_player_match` 등)이 없다. 새 인사이트의 '유의 여부'는 **운영과 동일한 DB로 판정**할 것(서버에서 `sqlite3 .backup` 후 scp, 운영 DB 직접 복사 금지). 다중 비교(구간·지표 수십 개)는 기준을 엄격히(|z|≥2.5) 잡아야 우연이 걸러진다.
  - ❌ **검토 후 제외한 인사이트**: 심판별 경향(데이터가 SofaScore·K1 전용 `fetch_referees.py`뿐, `update_data.py` 미연결·현재 차단) · 듀오 케미(25경기↑ 동반 선발 쌍 51개뿐, 인과 불가). **빌드업 후보는 '패스량과 결과'로 처리 완료** — ④ ✅ 패스량과 결과 `2a6984a`(`/api/insights/pass-volume`, `insights.js?v=53`, qa 152/152): 평소보다 패스 많이 한 날 승점 −0.31·적게 한 날 +0.36이지만 **뒤진 팀이 공을 돌린 경기 흐름 효과** — 앞선 시간 통제 시 상관 소멸(접전 −0.03). 앞서면 패스 −9.7%·뒤지면 +12.0%. 팀별 '앞설 때 패스 변화'는 |z|≥2.5 기준으로 거의 판정 팀 없음(K1 0·K2 1). 득점 기록≠스코어 경기(K1 37·K2 49)는 제외. 로컬 DB는 11/5 23:41에 운영 스냅샷으로 교체됨(교체 전 파일 `players_local_before_sync_20261105.db`, gitignore 대상, 불필요하면 삭제). 운영 접속은 `~/.ssh/today-project.pem`(계정 rocky) — `gabia_etymon` 키는 rocky 거부. **인사이트 확장 후보는 더 없음**(심판·듀오 제외).
  - 🧾 **11/6 데이터 전체 정합성 점검**(22개 테이블·JSON, 약 90항목, 읽기 전용): 고아 행·좌표/범위·중복·패스 합계(total=엣지 합)·공식 일정 점수 대조(2,165경기 100% 일치)·라인업 `is_home`↔공식 라인업(4,266 100% 일치)·results JSON↔events 모두 정상. **알아둘 구조적 사실 3가지**: ① `match_lineups.team_id`는 이적 선수가 현 소속팀으로 찍혀 오염(2023~25 전 경기·2026 101경기) — **팀 필터는 `is_home`+경기 홈/원정으로 걸 것**(`team_id`로 걸면 2025 울산 98행 vs 실제 37경기). `_brief_formations`·`recent_formation` 수정·배포(`5f1c5e1`), QA 회귀 방지 항목 있음. ② `goal_events`: **자책골 행은 `team_id`=넣은 선수의 팀, `is_home`=득점 인정 팀(정반대)** — 득점 팀은 `is_home`으로 읽을 것(자책골 168건 전부 확인). 득점의 2.5~3.3%·경기의 6~9%에 자책골. 패스량 인사이트는 `is_home`으로 수정(제외 경기 86→1). ③ `card_events.minute<0`(−5 등 135건)은 스태프 경고·경기 밖 카드(`player_id` NULL 109건) — 분 단위 집계에서 제외할 것. **미결(Red, 사용자 판단)**: `team_id`로 득점 팀을 읽는 기존 통계 5곳(`main.py` get_team_insights 시간대 득실 2566행·선제골 2587행·스카우팅 시간대 3530행·세트피스 득실 3561/3572행·교체 효과 7169행)이 자책골을 넣은 팀 득점으로 셈 — 영향은 득점·선제골의 약 3%.
  - 🏆 **11/6 TOP 퍼포머 개편**(`insights.js?v=55`·`style.css?v=116`, qa 159/159): ① **골·도움은 공식 K리그 기록**(2025~, 542/552명)에 공식 선수 리포트와 같은 누락 보정(`_kpm_goal_adjust`)을 적용 — SofaScore와 공식은 한쪽이 일관되게 틀린 게 아니라 **양방향으로 다름**(골 38 vs 37명·도움 공식이 더 많은 쪽 64 vs 38명)이라 출처를 표에 명시. 창출·수비·몸싸움·평점은 SofaScore 수집분(정의가 달라 공식 값과 섞지 않음). ② **종합 점수**(0~100): 같은 리그·같은 세부 포지션 안 백분위를 역할별 가중치(`_TP_WEIGHTS`, 평점 35~40%)로 합산 — 기본 정렬. 예전 기본(골+도움 누적)은 윙어·스트라이커만 상위였음. 비교군 8명 미만이면 K1+K2 합산. ③ 이적 선수는 가장 최근 출전 팀·리그로 표시, K1/K2 배지, '더 보기'는 30명씩, 헤더 클릭=그 열 정렬(Shift+클릭=기준 추가). 골키퍼는 대상 아님.
  - 🔥 **11/6 히트맵 좌우 반전 수정**(`964da1c`): 데이터 y는 **선수 본인 시점 우측=0→좌측=100**(공식 좌표로 검증: 오른쪽 풀백 평균 y≈19, 왼쪽≈78). 히트맵 탭·팀 형태·경기 리포트 평균 위치는 y 반전, 전술판 오버레이는 x도 거꾸로였음(A는 (x,100−y), B는 (100−x,y)가 정답). 좌/우측 라벨도 정정. 슛맵 y는 규약이 달라 건드리지 않음.
  - 🔎 알려진 사소한 것: Edge 콘솔의 404는 `/favicon.ico`(템플릿에 파비콘 링크 없음, 기능 무관).
  - ⚠ 주의: ① 운영 Python 3.11 — f-string 안 따옴표 중첩 금지(조사 헬퍼 `_j(word, 0|1|2)`는 숫자 코드로 받음) ② lazy 로드 JS(`analytics`·`insights` 등) 캐시 버전은 `templates/index.html`의 `TT_LAZY` JSON에서 올린다(정규식 일괄 치환 금지 — `player_analytics.js`와 섞임) ③ 이 PC의 Windows Python에서 한글 출력은 `PYTHONIOENCODING=utf-8`.
- ⏭ **다음 세션 시작점(2026-11-06 00:50 마감)**: **11/9(월) 크론은 아직 실행 전**(서버 시각 11/6 00:31 KST 확인). 사전 점검만 끝냄 → 크론 정상 등록 4개(월 02:00 next_round · 매일 03:00 backup · 04:00 certbot · 월 05:00 update_data) · 11/5 03:00 백업 정상 · 서버 HEAD=최신 푸시와 일치 · 서버 `qa_check` 159/159 · `dedupe_events` 드라이런 0그룹 · 수집 공백 감사 '모든 소스 정상 범위' · `update_data.py`에 STEP 23~28 연결 확인. **11/9 크론은 STEP 23~28이 처음 도는 실행** — 과거 05:20~05:32에 끝났으므로 **05:40 이후** 새 세션에서 "11/9 크론 점검"이라고 요청(절차는 바로 아래). 11/9 02:00 `fetch_next_round.py`가 `INSERT OR REPLACE events`로 **중복 이벤트를 다시 만들 수 있으니** 드라이런(대상 그룹 0이어야 함)을 꼭 다시 볼 것. 로그는 매주 월~화 00:00 회전(update.log는 지금 0바이트 — 11/2 실행분은 `update.log-20261103`). 운영 접속은 rocky 계정, 키는 `~/.ssh/today-project.pem`, 한글 경로 문제로 Git Bash가 아니라 홈 경로 기준 ssh 사용 가능(이번엔 Git Bash ssh로도 동작). 한글이 섞인 원격 스크립트는 PowerShell 파이프에서 인코딩이 깨지니 **ASCII 스크립트를 파일로 만들어 `ssh ... "bash -s" < file`로 실행**할 것.
- 🗓 **11/9(월) 05:00 크론 점검 절차**(읽기 전용, 서버 `/opt/today_tactics`): ① `/var/log/today_tactics/update.log` 마지막 실행의 STEP 23~28 성공(STEP 26 PO는 처리할 게 없는 게 정상) ② 월 02:00 `fetch_next_round.py`(`next_round.log`)가 `INSERT OR REPLACE events`를 하므로 **중복 이벤트 재발 여부** — `./venv/bin/python crawlers/dedupe_events.py --db players.db`(dry-run, 대상 그룹 0이어야 함; 있으면 `--apply --backup-dir /var/backups/today_tactics`는 사용자가 직접) ③ `./venv/bin/python qa_check.py` 121/121 ④ `analysis/audit_collection_gaps.py` '모든 소스 정상 범위'.
- ⚠ 공식 사이트 부하에 민감: `--dry-run`도 실제 호출함 → 시험은 `--limit`·`--delay 2~3`.

## 0. ⏭ 재개 지점 (NEXT)
**열린 작업: SofaScore 수집 중단 대응 (2026-11-01 발견, `checklist/backlog.md` P1).** 운영 = https://suwon.today-tactics.co.kr (루트 도메인 `today-tactics.co.kr`에는 A 레코드 없음 — canonical은 `suwon.` 서브도메인).
- **2026-11-01 완료**: 감독 `프리매치 스카우팅 요약`(`/api/pre-match-brief`) · 분석가 4종(xG 운 보정 순위·휴식일/연전·교체 효과·세트피스 공수 — `인사이트 > 심화` 탭) · 팬 `경기 후 요약 카드`(`/api/match-recap`) · **수집 가시화**(`crawlers/fetch_health.py` probe, `update_data.py` 종료 코드 0/1/2, 헤더 배지 `⚠ 일부 미수집`, `analysis/audit_collection_gaps.py`) · **K리그 공식 API 복구 크롤러**(`crawlers/collect_kleague_events.py` → 득점·카드·교체, `update_data.py` STEP 21) · 10/31~11/1 결과 갱신.
- **2026-11-02 완료**: **패스 네트워크**(`collect_kleague_passes.py` + `/api/pass-network` + 팀 분석 '🕸 패스 네트워크' 탭, 2023~2026 백필 완료, update_data STEP 22). 공식 API는 엔드포인트마다 필드명이 달라(`getPassData`=year/meetSeq/gameId+homeTeam/awayTeam, `getShootData`=MEET_YEAR/MEET_SEQ/GAME_ID+homeTeam/awayTeam, 모두 multipart) 잘못 호출하면 '성공+빈 데이터'가 나오므로 페이지 JS의 formData를 먼저 확인할 것.
- **남은 결정/작업**:
  1. ✅ **운영 DB 동기화 완료(2026-11-02)**: 서버에서 `update_data.py --days 14` 실행 → 10/31~11/1 결과·득점/카드/교체 복구(STEP 21)·패스 네트워크 2023~2026(STEP 22, 1,636경기) 반영. 이후는 **월 05:00 크론**이 자동 처리(첫 동기화는 SSH로 직접 실행 — `/api/trigger-update`는 30분 제한이라 부적합). 접속: `ssh -i ~/.ssh/<SSH키> rocky@<운영IP>`(키는 `~/.ssh/`), 앱 `/opt/today_tactics`, 파이썬 `./venv/bin/python`. 주의: 업데이트 직후 gunicorn 워커별 메모리 캐시 때문에 일부 API가 옛 응답을 최대 1시간 서빙(백로그 P1 '미해결' 참조).
  2. ✅ **라인업·히트맵 복구 — 구현 + 운영 반영 완료(2026-11-02)**: `recover_lineups_kleague.py`(STEP 23, 포털 라인업+mps 등번호) · `collect_kleague_heatmap.py`(STEP 24, 공식 `getHeatmapData` + GK 기준 방향 변환). 원장 `kleague_recovery_log`. 운영에서 1회 실행 완료(라인업 52경기·히트맵 67경기), 이후 월 05:00 크론이 STEP 23·24로 자동. 워커 간 캐시 무효화도 같은 날 수정(`.cache_generation` 마커).
     - 이 PC는 Git Bash ssh가 한글 사용자 경로를 못 읽음 → **PowerShell의 Windows OpenSSH**로 접속. DB 받기는 서버에서 `sqlite3 .backup /tmp/x.db` 후 scp(운영 DB 직접 복사 금지).
     - ✅ 별건 버그 '득점 중복'은 해결됨(2026-11-02, `fix_duplicate_incidents.py` + 재수집 시 경기 단위 교체. 스크립트는 2026-11-03 정리 — 복원은 `crawlers/ARCHIVED.md`).
  3. ⏸ (보류 — 사용자 판단 중요도 낮음) 팬 항목 ②: 팀/선수 스토리형 인사이트(착수 전 `team-trend`·`player-analytics` 중복 확인).
  4. 선택: 스카우팅 요약에 '패스 허브' 연동 · 슈팅 PK/FK로 `is_penalty` 보정 · 선수 상세 스탯 복구 검토.
- **2026-11-03 완료**: ①헤더 `📖 분석 읽는 법` 도움말 모달(`templates/index.html` `#guide-overlay`, style.css v100 — 지표 정의·해석 주의점·데이터 한계, 문구는 각 화면 '근거' 줄과 일치 유지) ②공식 선수 상세 API(`getMatchRecordPlayerDetail`) 정합 검증 → **보완재, `match_player_stats`에 혼합 금지**, 구현 보류(트리거: 운영 선수 스탯까지 차단 확산 — 상세·수치는 `checklist/backlog.md` P1) ③이 PC 새 수집 단계(STEP 23~25)를 DB 복사본에서 dry-run→apply 검증(원본 미변경). 상세: `checklist/work-log-2026-11-03.md`. 이 PC의 `players.db`는 11/2 00:19 기준(운영보다 오래됨) — 서버/QA 필요 시 운영 DB를 `sqlite3 .backup` 후 scp.
- **2026-11-03 추가 완료**: 분석 포인트 정비 — 죽은 API 4종 제거 + 신규 인사이트 4종(득점 의존도·선발 로테이션·득점 직후 실점·패스 허브, 인사이트>심화 탭, `insights.js?v=40`·`style.css?v=101`, qa 99/99). 상세·검증 중 잡은 버그·데이터 주의점(`players.name_ko` 중복)은 `checklist/work-log-2026-11-03.md`. 새 인사이트를 추가할 땐 `_rest_stat`/`_rest_compare` 재사용 + 도움말 모달(`#guide-overlay`) 항목 동기화.
- **📋 다음 작업 (2026-11-03 기준, 우선순위순 — 상세·근거는 `checklist/backlog.md`)**:
  1. ✅ **운영 수집 상태 점검(2026-11-03)**: 11/2 크론은 STEP 23~25 배포 전이라 STEP 3(SofaScore 403)·20(라인업·히트맵 41일 공백) 실패로 기록됐으나, 같은 날 수동 복구 후 현재 감사는 16개 소스 모두 정상 범위. **다음 월(11/9) 크론 로그에서** STEP 23~26 정상 + 11/1 히트맵 공개분 채움 + STEP 26 PO 14건 이동 확인. 운영 접속은 PowerShell OpenSSH — `.claude/settings.local.json`에 ssh 허용 규칙 있음(이 PC).
  2. ✅ **운영 백업 정리 + 🔴 일일 백업 장애 복구(2026-11-03)**: `deploy/backup.sh`가 git에 실행 권한 없이(100644) 저장돼 배포의 `git reset`마다 권한이 빠져 **5/15부터 매일 03:00 백업이 Permission denied로 실패**(마지막 정상 백업 5/14)하던 것을 발견 → git 모드 100755로 수정·배포, 수동 실행으로 `/var/backups/today_tactics/players_20261103.db.gz` 생성(quick_check ok, 행 수 운영과 일치). 11/2 수동 백업 4개 중 변경 전 원본(`before_update`)만 `players_20261102_preupdate.db.gz`로 보관(30일 규칙으로 12월 초 자동 삭제), 중간 3개 삭제. **11/4 03:00 크론이 스스로 성공하는지 `/var/log/today_tactics/backup.log` 확인 필요.**
  - 🔄 **공식 데이터 전환 2단계 진행 중(2026-11-03~)**: `kleague_player_match`(공식 선수 경기 기록, mps와 분리) + `kleague_player_map`(공식 kid↔SofaScore id). update_data STEP 27·28로 매주 최근 30일 자동. **운영 백필 실행 중** — 11/3 11:11 `--delay 0.8`로 시작했다가 '봇처럼 보이는 과도한 부하' 우려(사용자 지적)로 11:37 중단(52경기 저장) → **2026·2025만, `--delay 3`로 이어받기 재시작**(11:40, 사용자 요청으로 휴식 시간대 없이 연속 · 남은 약 837경기, 예상 11/4 저녁 전후 완료, 끝나면 매핑 자동 생성). 2023·2024는 필요할 때. 이 데이터 원천은 K리그 홈페이지 내부 API(공식 공개 API 아님, 약관 미확인) — 개인·비상업 용도, 저부하 원칙 — 로그 `/var/log/today_tactics/kpm_backfill.log`, 끝 줄 `=== done`. 중단돼도 재실행하면 원장(`kleague_player_match_log`) 기준으로 이어서 받음. **운영 백필 완료(2026-11-03 23:40)**: 2026·2025 871/891경기 저장(실패 20 = 공식 쪽 선수 상세 미기록 추정, 주간 STEP 27이 재시도), `kleague_player_map` 1,047명. **3단계 구현(2026-11-04, 로컬 커밋·미배포)**: `/api/player-stat-report-official`(공식 값끼리만 계산, 기존 API 불변) + 선수 리포트 `[SofaScore | 공식 K리그 베타]` 전환(`player_report.js?v=10`·`style.css?v=106`, 도움말 모달 동기화, qa 115/116 — 1건은 PO 재분류 미적용). 한계: ①SofaScore id→공식 kid는 map 우선, 없으면 '같은 이름+같은 경기·출전분 80%' 유일 후보만(모호하면 연결 안 함) ②**이름 중복 보정(2026-11-04)**: `players.name_ko` 중복 421개 이름에서 `_find_player`가 첫 행(경기 1~2개짜리 중복 레코드: 제르소·디자우마 등)을 잡던 것을 **경기 기록이 가장 많은 레코드 우선**으로 수정(235개 이름의 선택이 바뀜, 공식 탭 연결 가능 선수 175→346, `/api/player-matches`·`player-stat-report`·`player-stat-report-official` 공통 적용). 같은 이름의 서로 다른 사람(동명이인)은 여전히 경기 수 많은 쪽 하나로 귀결 — 팀·생년 등 문맥으로 가르는 건 미구현. ③**`players.name_ko` 오기 교정 적용(2026-11-04 00:52, 운영)**: 공식 매핑·로마자·포털 생년월일 3중 근거로 AUTO 145건(오기 107·영문그대로 32·빈값 6) 교정 — 이전엔 `박승욱`·`권완규`·`최철순` 등이 검색 0건이었음. 계획 `analysis/plan_name_ko_fix.py`(읽기 전용) → 적용 `crawlers/apply_name_ko_fix.py`(기본 dry-run, 단일 트랜잭션, name_ko 외 불변 해시 검증). **롤백**: 서버 `/var/backups/today_tactics/name_ko_fix_rollback_20261104_005231.json` 으로 `apply_name_ko_fix.py --rollback-file <json> --apply`, 또는 적용 전 DB `players_before_namefix_20261104_005205.db.gz`(30일 후 자동 삭제). 남은 것: REVIEW 8건(표 2~4개 외국인 — 아론/티아고 등), 이름 없는데 경기기록 있는 선수 93명(근거 없어 미채움), 같은 이름·같은 팀 중복 레코드 359그룹, 공식 선수 기록 득점 합≠스코어 35경기(26경기는 득점자 누락 의심 — qa_check가 실패로 표시), 이상민 875787(`name_ko`=김도혁)은 이번 교정 대상 아님(매핑 없음). 기본값 전환·선수 비교 모달 지원은 미결정.
  - 🧹 **crawlers 정리(2026-11-03)**: 호출처 없는 1회성 스크립트 14개를 작업 트리에서 제거(git 기록 보존) — 목록·복원 방법 `crawlers/ARCHIVED.md`.
  3. **선수 상세 스탯 대비 (보류 중 — 트리거 대기)**: SofaScore 차단이 운영의 선수 스탯(mps)까지 번지면 착수. 공식 `getMatchRecordPlayerDetail`은 SofaScore 대체가 아닌 보완재(정의 다른 항목 혼합 금지). 착수 전 선결: 출전분 불일치(공식 74.8분 vs 66.2분) 원인 조사 + 표본 30경기↑ 재검증. 방침은 backlog P1 '선수 상세 정합 검증 2026-11-03'.
  4. **도움말('📖 분석 읽는 법') 보강**: ✅ 2026-11-03 선수 리포트(레이더·퍼센타일·활동량)·경기 후 요약 카드 섹션 추가 + Chromium/Firefox/Edge 헤드리스 확인 완료(열기·펼침·스크롤·ESC·포커스 복귀). FW '파울 유도' 지표가 범한 파울을 보여주던 버그도 `was_fouled`로 수정. 지표 문구는 각 화면 '근거' 줄(`insights.js`·`pass_network.js`)과 항상 동기화. 기존 헤더 '도움말' 링크는 로그인 상태에서만 보이는 선재 이슈(공개 모드 미노출) — 필요 시 `#user-menu` 밖으로 이동.
  5. **선택 과제**: ✅ 스카우팅 요약 '빌드업 허브' 연동 완료(2026-11-03, `prediction.js?v=62`) · 팀/선수 스토리형 인사이트(사용자 판단으로 보류 — 재개 시 `team-trend`·`player-analytics` 중복 확인부터).
  6. **시즌 종료 대비**: ✅ 점검 완료(2026-11-03) — 비시즌 배지 오탐 없음. ① K2 PO·승강 PO가 K1(410)로 저장되던 문제 ✅ 해결(`reclassify_playoffs.py`, update_data STEP 26 → tournament_id 9410, 운영은 다음 크론에서 자동 적용) ② 2027 연도 전환 하드코딩 목록은 backlog P1(2027 개막 전 작업).
  - 로컬 환경 메모: 로컬 `players.db`는 11/2 00:19 기준(운영보다 오래됨) — 서버/QA가 필요하면 운영 DB를 `sqlite3 .backup` 후 scp로 받을 것(운영 DB 직접 복사 금지).
- **2026-11-04 보안 후속**: CSP 인라인 스크립트 금지 대응(템플릿 인라인 `<script>` → `static/js/boot.js`·`onboarding.js`·`leagues.js`, `TT_LAZY` → `#tt-lazy` JSON, `onerror=` → `data-hide-err`) + 쓰기 남용 제한(파일 상한·기본 스쿼드 삭제 금지·nginx 쓰기 빈도 제한). 운영 nginx 반영 완료(11/3 15:20, root 필요 — rocky sudo는 앱 재시작만). 이제 템플릿에 인라인 스크립트·`on*=` 속성 금지.
- **정적 자산 수정 시 필수**: nginx가 `/static/`을 `expires 7d` + `immutable`로 내보내므로 JS/CSS를 바꾸면 `templates/index.html`의 `?v=`를 반드시 올릴 것(안 올리면 기존 방문자는 최대 7일간 옛 파일 사용).

## 1. 현재 상태 (2026-06-11 종료 시점)
- **브랜치/HEAD**: `main` (2026-06-15 심화 ③스카우팅·⑤경기리포트·④선수비교 완료). **origin push + 운영 git 동기화 완료**(로컬=origin=prod 일치 · 서비스 active · 헬스 200). 로컬 트리는 `checklist/history.md` 자동로그(마스킹 훅)로 수시 dirty(감사 로그 — 배포 무관).
- **이번 세션(6/11) = 히트맵 대규모 개편**. 상세는 `checklist/history.md` 2026-06-11 섹션. 핵심:
  1. **히트맵 비교 오버레이**(포지션평균/다른선수/홈vs원정, 듀얼 컬러 빨강/파랑/보라) + **인사이트 배너**(전진·측면·활동폭 자동해석) + **통합 선수검색**(`/api/heatmap-player-search`, K1·2 전구단·선수당 1줄).
  2. **🔴 flip 선재 버그 수정**: SofaScore 원본이 이미 팀상대 정규화인데 `_flip_points`가 원정 경기를 또 반전 → 누적 히트맵 절반 좌우뒤집힘. pass-through화(GK x>80 44%→0%).
  3. **히트맵을 5번째 워크스페이스 탭으로**(팝업 제거, `workspace.js` 인라인). 전술판 툴바 `btn-k2-heatmap` 제거.
  4. **년도(시즌) 필터** + **시즌별 소속팀 표시**(이적 선수). **이적 선수 데이터 정규화**: mps.team_id가 현 소속 고정이라 부정확 → 시즌팀을 event home/away+is_home로 유도, 리그 무관(player 중심) 통합(광주 K1→수원 K2 과거시즌도 조회). 다중시즌은 기본 최신시즌(전체누적 과포화 방지).
  5. **팀 그리드 현 시즌 정리**(K1 12·K2 17, 수원삼성 복원), **선수목록 히트맵 보유·현시즌만·한글명**, **리그탭 race 수정**(`_teamLoadSeq` 가드 — K2탭에 K1팀 뜨던 버그), 경기별보기 5:5 우측배치, 경기장 크기 축소(560), 히트맵 점 경기장 안쪽 매핑.
- **정적 자산 최신 버전** (`templates/index.html` 기준, 2026-11-01): `style.css?v=97` · `app.js?v=17` · `info.js?v=7` · `global_league.js?v=1` · `banner_stats.js?v=3` · `prediction.js?v=61` · `player_analytics.js?v=6` · `player_report.js?v=7` · `k2heatmap.js?v=16` · `team_compare.js?v=12` · `analytics.js?v=16` · `match_report.js?v=1` · `player_compare.js?v=2` · `insights.js?v=39` · `workspace.js?v=8`. 변경 시 `?v=` 동반 증가 필수.
- **선수 상세 스탯은 K1·K2 모두 지원**(`player-stat-report` 리그 자동 판정 = 선수 최근 경기 대회). 비교군·백분위·활동량은 해당 리그 내 계산.
- **포지션 분류는 세부그룹(detail_pos) 우선**(`eff_pos = DETAIL_TO_BROAD[detail_grp] or mps최빈`). mps.position이 윙어를 M으로 묶는 불일치(133명) 해소 — 라벨·지표세트·레이더 모두 eff_pos 기준. 비교군 풀 쿼리만 pos_raw(mps) 유지.
- **2026-06-15 통합 QA 완료**: 오늘 출시 4종(스카우팅·경기리포트·선수비교·K1지원) 실브라우저·모바일·엣지·회귀 점검 14/14 + `qa_check.py` 31/31 PASS. 모바일 경기리포트 스코어 줄바꿈만 수정(style.css v94).
- **🔴 events 스코어 12경기 좌우반전 교정**: QA 중 발견(SofaScore 크롤 유입, 공식 JSON 대조 210중 12 반전). `crawlers/fix_swapped_scores.py`로 교정 + `sync_results_to_events.py` 자가치유 패치(JSON과 다르면 갱신). **운영 DB도 동일 버그 → SSH로 `fix_swapped_scores.py --apply` 실행 필요**(코드 배포만으론 기존 DB 안 고쳐짐, 다음 update_data 또는 수동 실행).
- **신규 엔드포인트**(README §API 반영됨): `/api/kleague{1,2}/position-heatmap`(year), `/api/heatmap-player-search`, `/api/kleague{1,2}/heatmap`에 `year`·`venue` 파라미터.
- **운영**: https://suwon.today-tactics.co.kr 라이브. 배포는 **`git push origin main` → GitHub Actions가 forced-command `ci_deploy.sh`(fetch+reset+restart+health) 자동 실행**. prod에서 직접 크롤러/백필 실행 시 `venv/bin/python3` 사용(시스템 python3엔 playwright 없음).
- **데이터**: 서버가 주기 cron `update_data.py` 자체 수집. **K2 6/7까지 완비**, K1 5/17까지. **다음 라운드 2026-07-04 재개**(월드컵 휴식기) → 그 사이 경기 없음(미수집 아님). 수비 세부 3컬럼은 로컬+prod DB 모두 백필 완료.
- **⚠️ 남은 미완 1건**: 새 도메인 **OAuth 콘솔 redirect URI 등록 안 됨 → 로그인만 깨진 상태**(사이트 본체·데이터는 정상). §7 참조.

## 2. 새 PC 환경 세팅 (git에 없는 것 = gitignore)
git clone/pull 후 아래를 별도로 확보해야 **로컬 실행/배포** 가능:

| 항목 | 비고 | 확보 방법 |
|------|------|-----------|
| `players.db` (~200MB) | SQLite DB (gitignored). **prod DB가 최신** — K2 6/7까지 + 수비 세부 3컬럼(won_tackle/ball_recovery/challenge_lost) 백필 포함 | `scp -i ~/.ssh/<SSH키> rocky@<운영IP>:/opt/today_tactics/players.db .` (권장) / 또는 `python update_data.py` 재수집(오래 걸림) |
| `<SSH키>` (+ `.pub` 사이드카) | 가비아 SSH 키 (gitignored). Windows ssh는 `.pub` 없으면 키 제시 실패 | 안전 보관처에서 복사 → `~/.ssh/`에 두고 `icacls`로 권한 제한. 없으면 `ssh-keygen -y -f <key> > <key>.pub` |
| Python venv + 의존성 | (gitignored) | `python -m venv venv && pip install -r requirements.txt` |
| Playwright chromium | 크롤러/`update_data.py` 실행 시 필수 | `playwright install chromium` (이 PC도 이번 세션에 설치함) |
| `.update_secret_local.txt` | update 트리거 시크릿 (gitignored) | 필요 시 재생성 |
| `saves/`, `squads/{team}_2026.json` 일부 | 사용자 저장물 (gitignored) | 없어도 앱 기동 가능 |

> **6/11 세션 검증 환경(참고)**: 이 PC엔 venv 없이 `pip install flask==3.1.3 authlib requests`로 직접 설치 후 `DISABLE_SCHEDULER=1 python main.py`로 로컬 기동. **UI 변경은 Playwright(`pip install playwright && playwright install chromium`)로 헤드리스 검증**(히트맵 탭 클릭→선수→비교까지 + 콘솔 에러 캡처). 온보딩 오버레이가 클릭 가로막으면 `document.getElementById('onboarding-overlay').remove()` 후 진행. 한글 검색 입력은 Playwright `type`이 불안정 → `el.value=...; dispatchEvent(new Event('input',{bubbles:true}))` 또는 팀→선수 클릭 경로 사용.

## 3. 로컬 실행 / 배포
```bash
# 로컬 실행 (개발: http, 로그인 우회) — debug=True 라 템플릿/정적 즉시 반영
python main.py                      # http://127.0.0.1:5000

# 데이터 증분 수집 (보통 서버 cron이 함)
python update_data.py --days 14

# 배포(이번 세션 방식: 변경 파일만 scp + 재시작) — rocky 계정
KEY=~/.ssh/<SSH키>; R=rocky@<운영IP>; APP=/opt/today_tactics
scp -i $KEY static/js/analytics.js static/js/workspace.js $R:$APP/static/js/
scp -i $KEY static/css/style.css   $R:$APP/static/css/
scp -i $KEY templates/index.html   $R:$APP/templates/
ssh -i $KEY $R "sudo systemctl restart today_tactics"   # 템플릿 변경 시 재시작 필요
```
- 운영 접속 계정은 **rocky** (root 아님 — root 시도 시 fail2ban 차단). 운영 IP는 보안상 여기 미기재(배포 메모/Claude 메모리 `deployment_target` 참조).
- `deploy/deploy.sh <IP>` 는 DB까지 포함한 풀배포(느림). 정적/템플릿만이면 위 부분 scp가 빠름.

## 4. 다음 작업 (백로그)
2026-06-05 종료 시점 후속 후보:
1. ~~**(우선) 새 도메인 OAuth 콘솔 등록**~~ — 2026-11-03 사용자 결정: 로그인 기능 사용 안 함 → 불필요. — Google/Kakao/Naver 각 콘솔에 `https://suwon.today-tactics.co.kr/auth/callback/{provider}` redirect URI 추가. 미등록 시 로그인 불가. 등록 후 로그인 플로우 검증. (코드 변경 불필요 — `url_for(_external=True)`로 Host 동적.)
2. **mps team_id 오태깅 영향 점검** — `match_player_stats.team_id`에 팀 비참가 경기 오태깅 행 존재(ulsan 382건, §10). team-insights는 참가 필터로 처리했으나 **league-rankings의 xG/태클 등 mps 집계도 같은 패턴이라 잠재 오염**(미점검). 점검 후 필요 시 동일 필터 적용. → Claude 메모리 `reference_mps_team_id_contamination`.
3. **R16 재개(07-04) 후 데이터 검증** — 월드컵 휴식 후 첫 수집. 06/08·06/15 등 월요일 cron이 빈 수집으로 무해한지, 07-04 이후 정상 증분되는지 확인.
4. **부팅 워밍업 동시성 완화** — 재시작 직후 ~60~90s 워밍업이 2vCPU 포화 → 일시 지연/502. 워밍업 순차화/사전집계 검토. (team-insights는 워밍업 URL 미포함 — 팀 선택 후 호출이라 무관.)
5. **"현재 순위"/예측 standing 소스** — 로컬 events 자체계산이라 수집 전 오차. 공식 `/api/standings` 전환은 **사용자 보류 중**. 변경 시 예측영역=Red.
6. **인사이트 추가 각도** — 라운드별 리그 순위 추이, 리드 관리력(역전/리드상실), 듀오 케미, 상대 난이도 보정 등. (이번 세션 4종 외 후보.)

## 5. 꼭 읽을 것
- `CLAUDE.md` — 페르소나(Ralph 7인 관점) + 자율판단 매트릭스 + 절대 금지 + UI 7원칙 + 런타임 아키텍처(캐시/워밍업/인증/스케줄러).
- `checklist/work-log-2026-06-04.md` (이번 세션) 및 이전 work-log — 의사결정 맥락.
- `checklist/backlog.md`, `checklist/self-critique.md`, `checklist/review-checklist.md`.
- ⚠️ **Claude 메모리 주의**: work-log/메모의 `[[name]]` 링크는 **그 PC의 Claude 자동 메모리**를 가리킴 → 다른 PC의 새 Claude 세션엔 없음. 이 RESUME.md와 work-log 본문은 그 메모리 없이도 이해되도록 작성됨.

## 6. 아키텍처 빠른 참조
- Backend: Flask `main.py` (~7,600줄, 45+ 엔드포인트). API 인메모리 캐시(`@cached_response`) + 부팅 워밍업(`_warm_cache`) + 인증게이트 + 내장 스케줄러.
- Frontend: Vanilla JS. **`static/js/workspace.js`** = 작업공간 탭 컨트롤러(전술판/경기예측/**팀**/선수). **'🛡 팀' 탭은 모드 토글**: `[📊 단일 팀 분석]`(=`analytics.js`/`#team-analysis-modal`) ↔ `[⚖️ 팀 비교]`(=`team_compare.js`/`#team-compare-modal`). 두 모달을 패널에 `appendChild` 인라인 + 모드별 show/hide.
- 팀 분석 백엔드: `/api/team-analytics`(상대팀별·월별·홈원정·날씨), `/api/team-trend`(경기별 시계열), `/api/league-rankings`(고급 11지표+리그순위), **`/api/team-insights`**(시간대 득실·선제골·xG누적·득점기여 — 2026-06-05 신규, §10).
- 단일 팀 분석 모달(`#team-analysis-modal`) = **6탭**: 📋 결과 분석 / 🎯 스카우팅 / 📈 심화 인사이트 / 🧭 팀 형태 / 📍 슛맵 / 📡 스킬 프로필. `analytics.js`가 7개 엔드포인트(team-analytics/trend/league-rankings/team-insights/team-shape/team-shotmap×for·against) Promise.all 오케스트레이션. **🎯 스카우팅은 신규 API 없이** shape+shotmap을 `renderScout`로 조합(경계할 점·공략 포인트·게임플랜).
- DB: `players.db` (events, players, player_stats, heatmap_points, match_player_stats, **goal_events**=선수별 득점 분 등).
- 배포: GitHub Actions → `deploy/ci_deploy.sh`(forced-command). 수동은 `deploy/deploy.sh <IP>`(rocky) 또는 변경 파일 scp(§3).

## 7. 운영 도메인 전환 (2026-06-04 완료)
- **[2026-10-31 변경] canonical = `suwon.today-tactics.co.kr`**. 기존 `www.today-football-tactics.xyz`는 등록 소멸(NXDOMAIN, RDAP 404)로 접속 불가가 되어 전환. HTTP·IP 직접 접근은 301 → canonical. 인증서: `/etc/letsencrypt/live/suwon.today-tactics.co.kr/` (webroot 방식, 자동 갱신). 아래 항목은 6/4 당시 기록(.xyz 기준, 현재 무효).
- (이전) canonical = `www.today-football-tactics.xyz`. apex·구 도메인·IP 접근은 301 → canonical 통합.
- 가비아 DNS A레코드(apex/www) → 운영 IP. 가비아 네임서버(ns/ns1/ns2.gabia.co.kr).
- Let's Encrypt 인증서: `/etc/letsencrypt/live/today-football-tactics.xyz/` (apex 첫 `-d` → live 디렉터리명), SAN apex+www, `certbot certonly --webroot -w /var/www/certbot`, **자동 갱신 등록**, 만료 2026-09-02.
- nginx: `deploy/today_tactics.nginx` 재작성(canonical www 본서버 + apex/구도메인/HTTP 301 블록). 서버 `/etc/nginx/conf.d/today_tactics.conf`. 구 nginx는 서버 `/tmp/today_tactics.conf.bak.*` 백업.
- 구 도메인 `today-tactics.co.kr`은 공개 DNS에서 이미 NXDOMAIN(만료/소멸) — 301 블록은 무해한 잔재.
- 코드: `main.py:103` 쿠키 secure 주석만 도메인 참조(동작 무관). OAuth redirect는 `url_for(_external=True)`로 요청 Host 동적 → 코드 수정 불필요, 단 **각 OAuth 콘솔에 새 callback 등록 필요**(§4-1, 미완).

## 8. 단일 팀 종합 분석 대시보드 (2026-06-04 신규)
- **배경**: `analytics.js`(옛 팀분석=상대팀별 1차트)가 리디자인 때 "비교와 중복"으로 제거되며 스크립트 미로드 + 진입 버튼은 `#analytics-widget-area{display:none}`에 갇힌 고아 상태였음. 백엔드 3종은 멀쩡히 데이터 제공 중이었음.
- **신규 구현**(프론트 중심, 백엔드 0줄): `analytics.js` 전면 재작성 → `#team-analysis-modal`(다크 테마) 2탭:
  - **📋 결과 분석**: 시즌 득/실 트렌드(누적승점 막대) · 월별 승률 · 홈/원정 · 상대팀별 전적(바+표) · 날씨별 승률(기온/습도/풍속).
  - **📡 스킬 프로필**: 고급 11지표 **레이더(리그 백분위, 평균 50% 기준선)** + 지표별 값·**리그 순위 뱃지**·평균 대비 막대.
- **진입점**: '🛡 팀' 탭 모드 토글(§6). 기본=단일 팀 분석. `workspace.js`가 두 모달 인라인 + `setTeamMode()` 로 전환, 최초 노출 시 기존 트리거(`#btn-analytics`/`#btn-team-compare`) 1회 click 으로 초기화.
- 검증: 헤드리스(Playwright) 실제 탭 플로우 + 토글 전환 콘솔 에러 0 / 4xx 0. 운영 라이브 확인 완료.

## 9. 🐛 team-analytics K1 tournament_id 버그 수정 (2026-06-05)
- **증상**: 단일 팀 분석 '결과 분석' 탭이 K1 팀에게 2026 데이터를 거의 안 보여줌(사용자 체감 "K1 데이터 이상").
- **원인**: `get_team_analytics`가 모든 쿼리에서 `tournament_id=777`(K2) 하드코딩. 형제 `team-trend`는 `tid = 410 if K1 else 777`로 올바름 → K1 팀은 리그(410)가 아닌 777 대회 조회.
- **수정**: ① `tid = 410 if league=="K1" else 777` 분기 + 6개 서브쿼리 파라미터 바인딩 ② `home_score IS NOT NULL` 필터 추가(team-analytics엔 누락 → 미진행 미래 경기가 승률 분모에 섞이던 것 제거). K2 회귀 없음.
- ⚠️ tournament_id 410/777은 깔끔한 리그 구분 아님(ulsan tid=777에 K1 상대 경기 섞임). 단일 팀 "리그 경기" 집계는 `tid = 410 if K1 else 777` + 참가/점수 필터 조합이 현재 기준.

## 10. 심화 인사이트 탭 + /api/team-insights (2026-06-05 신규)
- **백엔드 `get_team_insights`** (goal_events + match_player_stats, 치른 경기만): `goal_timing`(15분6버킷 득/실), `first_goal`(선제득점 vs 선제실점→W/D/L), `xg_cumulative`(누적 xG vs 실득점), `scorers`(선수별 득점+도움 top8). 캐시 `@cached_response(3600)`.
- **프론트 '📈 심화 인사이트' 탭 4종**: ⏱ 시간대 · ⚡ 선제골 영향 · 🎯 xG vs 실제 득점 누적 · 🥇 득점 기여 분포. fetch는 fail-soft(`.catch(()=>({}))`).
- **프루닝됨**: 🥊 파울 성향(discipline) — 카드 미수집+과거 파울 희소로 제거(`fe63b9d`).
- **⚠️ 데이터 정합성**: `match_player_stats.team_id`에 **팀 비참가 경기 오태깅 행**(ulsan team_id=7653인데 비참가 382건). mps 집계 시 `(e.home_team_id=? OR e.away_team_id=?)` 참가 필터 필수. **2026 단일시즌은 오염 없어 연도필터 시 안 드러남 — 전체 집계에서만 터짐.** league-rankings xG 등 동일 패턴 잠재 영향(백로그 §4-2). 또 mps의 yellow/red_cards 전부 NULL, player_name NULL(→players.name_ko 조인).
