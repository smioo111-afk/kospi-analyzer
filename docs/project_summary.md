# kospi-analyzer — 프로젝트 요약

> **스코어링 시스템: v-scoring-final 태그로 아카이브** (2026-12-08).
> 스코어링·신호·손절·매수분류·공시영향·자가진단·포트폴리오 코드는
> 태그 `v-scoring-final` / 브랜치 `archive/scoring-system` 에서 복원할 수 있다.
> 현재 저장소는 **봇·스케줄러·KIS 수집·DB 백업 인프라**만 남아 있으며,
> 한국장·미국장 마감 데이터 수집기가 `market_daily`에 적재하고, 잡 직후
> `exporters/market_json.py`가 JSON으로 데이터 리포(`MARKET_DATA_REPO`)에 push한다.

채팅 컨텍스트 최적화용 단일 요약 문서. 머지 후 본 문서를 갱신해 일관성 유지.

- 저장소 경로: `/root/kospianal/kospi-analyzer/`
- DB: `data/kospi_analyzer.db` (SQLite, WAL). 스코어링 테이블은 드롭하지 않고 보존
- DART 캐시: `data/dart_cache/` (보존, 현재 사용 코드 없음)
- 봇 재시작: `scripts/restart_bot.sh` (PID 파일 `data/bot.pid`, cmdline·cwd 확인 후 종료 → 기동 → 생존·잡 6개 확인, 15:30~16:15 거부)
- 회귀: `/root/kospianal/venv/bin/pytest tests/`

---

## 1. 구조

```
main.py                 진입점: 로깅, 스케줄러(16:30 백업, 15:45·16:50 한국장, 06:30·08:30 미국장, 월 09:00 토큰 점검), 봇 기동
bot/telegram_bot.py     KOSPIBot: /start /help, 에러 알림, IPv4 transport
bot/formatter.py        MessageFormatter: 에러 메시지, 4096자 분할
collectors/kis_api.py   KIS Open API 비동기 클라이언트 (+ sync 래퍼)
collectors/market_snapshot.py  한국장 마감 수집기 → market_daily
collectors/us_snapshot.py      미국장 마감 수집기 → market_daily
exporters/market_json.py       market_daily → latest.json/archive → 데이터 리포 push
scripts/probe/kis_probe.py     KIS TR 1회 호출 프로브 (작업 3 조사, 출력은 scripts/probe/out/)
config/settings.py      KIS/DART/Telegram/Scheduler/Pipeline/DB/Log 설정, 필수 env 검증
database/models.py      Database: 연결, WAL 체크포인트, 테이블 생성
tools/backup_db.py      자동 DB 백업 (스케줄 + CLI)
tools/benchmark_collect.py, tools/dry_run_async.py   KIS 수집 벤치마크/드라이런 (수동 실행)
deploy/, Dockerfile, docker-compose.yml               배포
```

## 2. main.py

- `setup_logging()` — `logs/kospi_analyzer.log` (RotatingFileHandler 10MB×5) + stdout. httpx/telegram/apscheduler는 WARNING
- `is_trading_day() -> bool` — 주말 False, 평일은 KIS 삼성전자(005930) 현재가·거래량으로 판정, 오류 시 True (안전 실행). 현재 호출처 없음 (수집기에서 재사용 예정)
- `start_scheduler() -> AsyncIOScheduler` — 잡 등록 후 start, `get_jobs()`를 로그에 기록하고 scheduler 반환
  - `daily_auto_backup`: 평일 16:30 `tools.backup_db.scheduled_auto_backup` (misfire 1h)
  - `market_snapshot_1545`, `market_snapshot_1650`: 평일 `collectors.market_snapshot.scheduled_market_snapshot` (`PipelineConfig.ENABLE_MARKET_SNAPSHOT`, misfire 30분, max_instances 1)
  - `us_snapshot_0630`, `us_snapshot_0830`: 화~토 `collectors.us_snapshot.scheduled_us_snapshot` (`PipelineConfig.ENABLE_US_SNAPSHOT`, misfire 30분, max_instances 1). 06:30 = 07:00 브리핑 전
  - 수집 잡 4개는 `kwargs={"job_id": <잡 id>}` → `scheduled_*(job_id)` → 수집·텔레그램 후 `exporters.market_json.publish_after_run(kind, job_id, rep)`
  - `market_data_token_check`: 월 09:00 `exporters.market_json.scheduled_token_expiry_check` (`ENABLE_MARKET_DATA_PUSH`)
- `main()` — 스케줄러 단독 모드 (`python main.py`)
- `run_bot()` — `python main.py --bot`. `validate_required_env()` → `KOSPIBot().build_app(post_init=start_scheduler)` → `run_polling(drop_pending_updates=True)`

## 3. bot/

### telegram_bot.py
- `_ipv4_request(**kw) -> HTTPXRequest` — `httpx.AsyncHTTPTransport(local_address="0.0.0.0")` 주입. 서버 IPv6 경로가 간헐적으로 TCP 연결 후 TLS에서 멈추고, httpx 비동기(anyio)는 Happy Eyeballs로 IPv6를 우선 선택하므로 IPv4를 강제한다
- `KOSPIBot()`
  - `build_app(post_init=None)` — `request`와 `get_updates_request`(polling) 모두 `_ipv4_request()`. 화이트리스트 `filters.Chat` (`TELEGRAM_ALLOWED_CHAT_IDS`, 비면 `CHAT_ID`; 둘 다 비면 chat_id -1 더미로 fail-closed)
  - 핸들러: `/start`, `/help`, `/commands`, `/명령어`(MessageHandler regex)
  - `send_message(text) -> bool` — CHAT_ID로 발송 (4000자 분할), 실패는 로그만
  - `send_error_alert(error, module="")` — `ERROR_CHAT_ID` 우선, 없으면 `CHAT_ID`. 토큰 없으면 무시, 발송 실패는 로그만 남김

### formatter.py
- `MessageFormatter()` — `max_length = TelegramConfig.MAX_MESSAGE_LENGTH (4000)`
  - `format_error_message(error, module="") -> str`
  - `_split_messages(lines) -> list[str]` — max_length 기준 분할

## 4. collectors/kis_api.py

- `KISTokenManager` — 토큰 24h, 만료 1h 전 갱신. 캐시 `token_cache/kis_token.json` (디렉토리 0o700, 파일 0o600). `get_token()` / `get_token_async()` (asyncio.Lock 직렬화)
- `KISClient(rate_limit_per_sec=None, fail_threshold=0.2)` — aiohttp + aiolimiter 토큰 버킷. `async with KISClient() as kis:`
  - 단건: `aget_stock_price(code)`, `aget_daily_chart(code, days=60, end_date=None)`, `aget_investor_trading(code, days=25)`, `aget_kospi_index()`, `aget_kospi_daily_index(days=30, end_date=None)`, `aget_kospi_stock_list()`, `acheck_token()`
  - 배치(gather + 실패 격리, 실패율 > fail_threshold면 `KISBatchFailureError`): `aget_all_stock_prices(codes)`, `aget_all_daily_charts(codes, days=60)`, `aget_all_investor_trading(codes, days=25)`
  - sync 래퍼: `get_stock_price`, `get_daily_chart`, `get_investor_trading`, `get_kospi_stock_list`, `get_kospi_index`, `get_kospi_daily_index`, `get_all_*`, `check_token`
- `arequest(path, tr_id, params)` — 임의 TR GET, 원본 dict. MAX_RETRIES(3)회 시도 후 `KISAPIError`
- 예외: `KISAPIError`, `KISBatchFailureError(KISAPIError)`

## 4-1. collectors/market_snapshot.py — 한국장 마감 수집기

- `MarketSnapshotCollector(db, kis_factory, master_loader, ecos_fetch, kis_key, ecos_key, sleep).run(now) -> RunReport`
- 영업일 판정: 주말 제외 + KOSPI 일별(FHPUP02120000) 최신 `stck_bsop_date == 오늘`. 같은 응답에서 직전 2거래일을 얻는다
- metric 29개 (`METRICS`): kospi_/kosdaq_{close,chg_pct,high,low,tr_pbmn}, vkospi, adv_count/dec_count/unch_count/upper_limit/lower_limit(당일만), investor_{frgn,orgn,prsn}_{kospi,kosdaq}(백만원), frgn_futures_net_all_qty(계약)/_amt(백만원), k200f_close, ktb3y, ktb10y, usdkrw_final_0200, usdkrw_1530(ECOS)
- TR: FHPUP02120000(0001/1001/0503), FHPUP02100000(0001), FHPTJ04040000(KSP/KSQ, K2I/F001), FHMIF10000000+FHKIF03020100(근월물), FHKST03030100(I/Y0101·Y0106, X/FX@KRW), ECOS 731Y003/0000003
- 근월물: KIS 선물 마스터(fo_idx_code_mts.mst.zip) → 상품종류 1 + 기초자산 2001 만기순 → `futs_last_tr_date < 오늘`이면 차월물. 과거일 k200f_close는 같은 근월물(tr_code) 행이 있을 때만 갱신
- 저장: 당일 is_final=0, 값 없으면 NULL 행 (앞 실행 값은 실패한 실행이 덮지 않음). 직전 2거래일: 값 다르면 revised_from/revised_at + is_final=1, NULL→값은 "채움". 못 받은 과거 값으로 덮지 않음
- 재시도: KIS는 KISClient(3회), ECOS 3회(1s·2s 백오프). 실패 사유: 호출 실패 / 데이터 없음 / 키 없음
- 호출 한도: 모의 서버 `PipelineConfig.KIS_PAPER_RATE_PER_SEC`(2), 실전은 KISConfig.RATE_LIMIT_PER_SEC
- frgn_futures_net_all_qty/_amt (FHPTJ04040000, K2I/F001): KOSPI200 선물 외국인 순매수, 전 월물 합산. 미니선물 포함 여부 미확인. **검증 미완료 — 복수 언론 보도와 3거래일 대조 후 확정**. (12/04 값 6,451계약·1,350,442백만원은 단일 블로그 출처 1조5,640억과 달랐으나 그 출처는 검증 기준으로 부적합)
- usdkrw_final_0200: 당일 행 미저장 (야간장 진행 중). 직전 거래일 값만 처음부터 is_final=1. revised/채움 텔레그램 알림 제외 (DB revised_from 기록은 남김). 성공/실패는 직전 거래일 기준
- `scheduled_market_snapshot()` — 실행 후 텔레그램 1건 (성공/실패/실패 metric/revised/채움). 비영업일 무발송
- FX@KRW 종가 = 야간 포함 최종 종가(02:00, ECOS 731Y003/0000013과 일치). 15:30 종가는 ECOS 0000003 (usdkrw_1530)

## 4-2. collectors/us_snapshot.py — 미국장 마감 수집기

- `UsSnapshotCollector(db, kis_factory, fred_fetch, kis_key, fred_key, sleep).run(now) -> UsRunReport`. market_snapshot.py는 수정하지 않고 `_num`·`KST`·실패 사유 상수만 import
- metric 59개: KIS 54 + FRED 5
  - 지수 FHKST03030100(N): us_{comp,spx,dji,sox}_{close,chg_pct}. close = output2 최신 행, chg_pct = output1.prdy_ctrt (output1 현재가 = 최신 종가일 때만)
  - 종목·ETF HHDFS76240000 dailyprice: us_{sym}_{close,chg_pct} (단위 USD, %). NVDA/AVGO/MU/CRWV(NAS), TSM/ORCL(NYS), XLK XLE XLF XLV XLY XLP XLI XLB XLU XLRE XLC EWY SPY RSP HYG LQD(AMS), IEF(AMS 지정 → 실제 NAS)
  - 종목·ETF는 응답에서 지수 기준일(ref_date, 없으면 직전 미국 영업일) 행만 저장. 그보다 늦은 행은 버림: 23/5 거래(2026-12-06~) 후 21:00 ET(KST 11:00 무렵)부터 다음 거래일 행(야간 세션 시세)이 맨 앞에 붙음. 기준일 행 없으면 이전 최신 행(거래일 불일치 보고), 기준일 이하 행 없으면 NULL. `parse_us_daily(body, ref_date=None)`
  - 거래소가 틀리면 rt_cd=0 + output2 빈 배열 → 지정 거래소 → NAS→NYS→AMS 순 재시도, 최종 거래소를 tr_code에 (`HHDFS76240000/AMS`)
  - FRED: DGS10→fred_dgs10, DFII10→fred_dfii10, BAMLH0A0HYM2→fred_hy_oas, BAMLC0A0CM→fred_ig_oas, DTWEXBGS→fred_usd_broad. 키 `FRED_API_KEY` (REQUIRED_ENV_VARS 아님, 비면 FRED만 NULL)
  - **fred_usd_broad(DTWEXBGS, Nominal Broad U.S. Dollar Index, 2006-01=100)는 DXY(ICE 달러인덱스, 6개 통화)와 다른 지수다**
  - **FRED는 구조적으로 미국 1거래일 지연. 당일 신용·금리 방향은 HYG(HY 대용), LQD(IG 대용), IEF(10년물 대용)로 본다.**
  - DXY: KIS 해외 마스터(frgn_code.mst)에 코드 없음 → 미구현
- trade_date: KIS = 응답의 미국 거래일(xymd/stck_bsop_date), FRED = 관측일. 실행일로 바꾸지 않음
- 휴장: KIS 지수 최신 거래일 ≠ 직전 미국 영업일(실행일 기준 직전 평일)이면 KIS 저장 생략, FRED만 수집. 미국 공휴일 달력 없음 (공휴일은 날짜 불일치로 잡힘)
- 저장: KIS 값은 장 마감 후라 is_final=1. FRED는 매 실행 최근 5개 관측치, 최신 관측치 is_final=0, 이전은 1. "."은 NULL (기존 값을 덮지 않음). 값 다르면 revised_from/revised_at (작업 4와 같은 규칙)
- lag/stale: 보고 단계에서만 (DB 저장 방식 무관). 기준일 = KIS 지수 최신 미국 거래일. lag = (FRED 최신 관측일, 기준일] 구간의 미국 거래일 수, KIS 지수 일별 응답(최근 20일 조회) 날짜 목록으로 셈 (주말·공휴일 자동 제외). 관측일이 목록보다 오래되면 하한값 `lag ≥n`. stale 경고는 lag ≥ 2 (`STALE_LAG`). 기준일·관측일 없으면 "lag 판정불가"
- 텔레그램: 성공/실패/실패 metric/revised/채움/거래일 불일치/시리즈별 "관측일 / lag n"/stale(lag≥2) 목록

## 4-3. exporters/market_json.py — 데이터 리포 JSON export·push

- 로컬 사본 `MarketDataConfig.LOCAL_PATH` (기본 `/root/kospianal/kospi-market-data`, 수동 clone). 리포 `MARKET_DATA_REPO`(owner/name, public), 토큰 `MARKET_DATA_REPO_TOKEN` (fine-grained PAT, REQUIRED 아님)
- `build_payloads(conn, generated_at, generated_by, runs, window=10) -> {경로: obj}`
  - `latest.json`: `schema_version`(1), `generated_at`(KST ISO), `generated_by`(잡 id / manual), `kr`·`us` = {거래일: {metric: {value, unit, source, tr_code, collected_at, is_final(bool), revised_from}}} 최근 10거래일·최신순, `fred` = {metric: {latest_obs_date, lag_trading_days, lag_lower_bound, stale, obs[최근 10]}}, `runs` = {kr_last, us_last}
  - kr/us 구분은 metric 이름 집합 (market_snapshot.METRIC_BY_NAME / us_snapshot.KIS_METRICS). NULL 행은 `"value": null`. 값은 DB 원본 그대로
  - FRED lag: (최신 관측일, 기준일] 미국 거래일 수. 달력 = DB 미국 거래일 ∪ `runs.us_last.us_calendar`(마지막 미국장 실행의 KIS 지수 날짜). 기준일 = `us_last.ref_date` 또는 DB 최신 미국 거래일. stale = lag ≥ `us_snapshot.STALE_LAG`(2)
  - `archive/kr/YYYY-MM-DD.json` (창 안 거래일 전부), `archive/us/YYYY-MM-DD.json` (미국 거래일 ∪ FRED 관측일, `metrics` + `fred`)
- `runs`는 기존 latest.json에서 이어받고 이번 잡 것만 교체 (`kr_run_summary`/`us_run_summary`: at, job, 날짜, succeeded_count, failed_metrics)
- `write_files(repo, files, always=(latest.json,))`: 전 파일 `serialize`(allow_nan=False + json.loads 재검증) 후 쓰기 시작 (하나라도 실패면 0개). latest.json은 항상 씀, archive는 generated_at·generated_by만 다르면 안 씀
- **매 실행 commit·push** (`--allow-empty`, 내용 같아도). 브리핑이 generated_at·runs 시각으로 수집기 실행 여부를 감시하므로 생략하면 누락으로 오판. 하루 ~4커밋
- `MarketDataPublisher.publish(label, generated_by, runs_update, now) -> PublishResult` — 커밋 `data: {kr|us|manual} {거래일} {HH:MM}` → push. push 실패 시 `pull --rebase` 후 1회 재시도. 성공 시 `update-ref refs/remotes/origin/main HEAD`
- 토큰: remote URL·.git/config에 없음. push/pull 때만 임시 GIT_ASKPASS 스크립트 + git 프로세스 env `MARKET_DATA_REPO_TOKEN`. `credential.helper=` 비활성, `http.lowSpeed*`, timeout 120s. git 출력·예외·로그·텔레그램은 `redact()` + 모듈 logger 필터로 `***`
- `publish_after_run(kind, job_id, rep)` — 실패 시 텔레그램 `데이터 리포 push 실패: <사유>` (예외 안 올림). `asyncio.to_thread`로 실행
- 토큰 만료: `fetch_token_expiration()` = `GET api.github.com/repos/{repo}` 응답 헤더 `github-authentication-token-expiration`. `expiry_notice()` 만료 30일 미만이면 `⚠️ … (D-n)`, 지나면 `⛔ 만료됨`. 월요일 잡이므로 매주 1회. 현재 토큰 만료 2027-12-07 15:00 UTC
- 수동: `python -m exporters.market_json`

## 5. database/models.py

- `Database(db_path=None)` — 기본 `DBConfig.DB_PATH`
  - `_get_conn()` — `check_same_thread=False`, `journal_mode=WAL`, `foreign_keys=ON`, `wal_autocheckpoint=1000`
  - `checkpoint_wal(mode="PASSIVE")` — PASSIVE/TRUNCATE, 실패는 warning
  - `_init_tables()` — `market_daily` (PK trade_date+metric+source) + 보존 테이블 생성 + 과거 ALTER 마이그레이션(멱등): analysis_results, stock_scores, watchlist, portfolio, daily_report_log, performance_tracking, financial_metrics, stock_master, disclosure_impacts, sector_averages
  - `get_market_daily(trade_date, metric, source)`, `upsert_market_daily(row)`, `list_market_daily(trade_date)`
  - `close()`
- 스코어링 CRUD 헬퍼는 아카이브됨. **스키마 변경 금지** (별도 마이그레이션 PR)

## 6. tools/backup_db.py

- `auto_backup_db(retain_days=30, db_path=None, now=None, backup_dir=None, dry_run=False) -> Path`
  1. WAL TRUNCATE 체크포인트 → 2. sqlite3 backup API 스냅샷 `data/auto_backup/YYYYMMDD_kospi_analyzer.db` → 3. retain_days 지난 자동 백업 삭제 (`.bak_*` 수동 백업은 패턴상 보존)
- `scheduled_auto_backup()` — 스케줄러 진입점, 예외는 로그만 남김
- CLI: `python -m tools.backup_db [--retain-days N] [--backup-dir D] [--db-path P] [--dry-run]`

## 7. config/settings.py

- `.env` 로드: `config/.env` 우선, 없으면 루트 `.env`
- `KISConfig` — APP_KEY/SECRET, BASE_URL(기본 모의 `openapivts…:29443`), RATE_LIMIT_PER_SEC 15, MAX_RETRIES 3
- `DARTConfig` — API_KEY, BASE_URL (현재 사용 코드 없음, 수집기 확장 대비 보존)
- `ECOSConfig` — API_KEY(`ECOS_API_KEY`), BASE_URL
- `FREDConfig` — API_KEY(`FRED_API_KEY`, 필수 아님), BASE_URL
- `TelegramConfig` — BOT_TOKEN, CHAT_ID, ERROR_CHAT_ID, MAX_MESSAGE_LENGTH 4000, `allowed_chat_ids()`
- `SchedulerConfig` — TIMEZONE (기본 Asia/Seoul). 나머지 시각 상수는 과거 파이프라인용으로 현재 미사용
- `PipelineConfig` — `ENABLE_MARKET_SNAPSHOT = True`, `MARKET_SNAPSHOT_TIMES = ((15,45),(16,50))`, `ENABLE_US_SNAPSHOT = True`, `US_SNAPSHOT_TIMES = ((6,30),(8,30))`, `ENABLE_MARKET_DATA_PUSH = True`, `KIS_PAPER_RATE_PER_SEC = 2`
- `MarketDataConfig` — REPO, TOKEN, LOCAL_PATH, BRANCH main, WINDOW_DAYS 10, TOKEN_EXPIRY_WARN_DAYS 30, TOKEN_CHECK_TIME (9,0)
- `DBConfig` — DB_PATH, HISTORY_RETENTION_DAYS 365
- `LogConfig` — LEVEL, LOG_DIR `logs`, 10MB×5
- `REQUIRED_ENV_VARS` / `validate_required_env()` — KIS_APP_KEY, KIS_APP_SECRET, DART_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID. 비거나 공백이면 `EnvironmentError`

## 8. 운영

- 정기 잡: 평일 15:45·16:50 한국장 마감 수집, 16:30 DB 백업, 화~토 06:30·08:30 미국장 마감 수집, 월 09:00 데이터 리포 토큰 만료 점검. 수집 잡 직후 데이터 리포 push
- 데이터 리포 raw: `https://raw.githubusercontent.com/<MARKET_DATA_REPO>/main/latest.json`. kospi-analyzer 자체는 push하지 않음 (작업 6 지시)
- 봇 재시작은 사용자 지시 후에만. 15:45~16:15는 피한다 (과거 분석 사이클 관례)
- 네트워크: IPv6 경로가 간헐적으로 TLS에서 멈춤 (2026-12-08 09:05 실패, 09:20 정상) → 텔레그램은 IPv4 강제. KIS·DART·FRED·github.com·api.github.com은 AAAA 레코드가 없어 원래 IPv4 전용. 새로 추가하는 HTTP 클라이언트(aiohttp 포함)도 IPv4 강제 여부를 확인할 것

## 9. 테스트

| 파일 | 대상 |
|---|---|
| test_backup.py | tools/backup_db |
| test_bot_auth.py | 화이트리스트, 핸들러 filter |
| test_bot_commands.py | /start /help, 핸들러 집합, IPv4 transport(request+get_updates), 에러 알림, send_message |
| test_env_example.py / test_env_validation.py | .env.example, 필수 env |
| test_kis_async.py / test_kis_sync_compat.py / test_kospi_index_parse.py / test_token_cache_permission.py | KIS 클라이언트 |
| test_market_snapshot.py | 마감 수집기 (fixtures: tests/fixtures/kis/, tests/fixtures/ecos_usdkrw_1530.json) |
| test_us_snapshot.py | 미국장 수집기 (fixtures: tests/fixtures/kis_us/, tests/fixtures/fred/; `*_overnight.json` = 12-08 11:02 야간 세션 행 포함 실응답) |
| test_market_json.py | JSON 스키마, NULL 보존, 10거래일 제한, 데이터 그대로여도 매 실행 commit·push(archive는 미변경), runs 이어받기, push 재시도·실패 경고, 토큰 마스킹, 만료 알림 (push/pull mock) |
| test_scheduler.py | 잡 = 백업 + 한국장 2개 + 미국장 2개(06:30/08:30) + 토큰 점검, job_id kwargs, 플래그 off 시 백업만 |
| test_wal_checkpoint.py | WAL 체크포인트 |

## 10. 마일스톤

- 2026-05-28: 추세 추종(Trend Score) 전환
- 2026-12-08: 스코어링 정기 잡 비활성화 → 스코어링 코드 삭제, `v-scoring-final` 태그로 아카이브. 텔레그램 IPv4 강제
- 2026-12-08: 한국장 마감 수집기 (market_daily)
- 2026-12-08: 미국장 수집기 (FRED 포함)
- 2026-12-08: 수집 결과 JSON export + 데이터 리포 자동 push, 미국장 수집 07:00 → 06:30
