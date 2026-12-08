# kospi-analyzer — 프로젝트 요약

> **스코어링 시스템: v-scoring-final 태그로 아카이브** (2026-12-08).
> 스코어링·신호·손절·매수분류·공시영향·자가진단·포트폴리오 코드는
> 태그 `v-scoring-final` / 브랜치 `archive/scoring-system` 에서 복원할 수 있다.
> 현재 저장소는 **봇·스케줄러·KIS 수집·DB 백업 인프라**만 남아 있으며,
> 다음 단계로 한국장·미국장 마감 데이터 수집기를 붙일 예정이다.

채팅 컨텍스트 최적화용 단일 요약 문서. 머지 후 본 문서를 갱신해 일관성 유지.

- 저장소 경로: `/root/kospianal/kospi-analyzer/`
- DB: `data/kospi_analyzer.db` (SQLite, WAL). 스코어링 테이블은 드롭하지 않고 보존
- DART 캐시: `data/dart_cache/` (보존, 현재 사용 코드 없음)
- 봇 실행: `nohup ../venv/bin/python main.py --bot </dev/null >> logs/bot.stdout.log 2>&1 & disown`
- 회귀: `/root/kospianal/venv/bin/pytest tests/`

---

## 1. 구조

```
main.py                 진입점: 로깅, 스케줄러(16:30 백업), 봇 기동
bot/telegram_bot.py     KOSPIBot: /start /help, 에러 알림, IPv4 transport
bot/formatter.py        MessageFormatter: 에러 메시지, 4096자 분할
collectors/kis_api.py   KIS Open API 비동기 클라이언트 (+ sync 래퍼)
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
- `main()` — 스케줄러 단독 모드 (`python main.py`)
- `run_bot()` — `python main.py --bot`. `validate_required_env()` → `KOSPIBot().build_app(post_init=start_scheduler)` → `run_polling(drop_pending_updates=True)`

## 3. bot/

### telegram_bot.py
- `_ipv4_request(**kw) -> HTTPXRequest` — `httpx.AsyncHTTPTransport(local_address="0.0.0.0")` 주입. 서버 IPv6 경로가 간헐적으로 TCP 연결 후 TLS에서 멈추고, httpx 비동기(anyio)는 Happy Eyeballs로 IPv6를 우선 선택하므로 IPv4를 강제한다
- `KOSPIBot()`
  - `build_app(post_init=None)` — `request`와 `get_updates_request`(polling) 모두 `_ipv4_request()`. 화이트리스트 `filters.Chat` (`TELEGRAM_ALLOWED_CHAT_IDS`, 비면 `CHAT_ID`; 둘 다 비면 chat_id -1 더미로 fail-closed)
  - 핸들러: `/start`, `/help`, `/commands`, `/명령어`(MessageHandler regex)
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
- 예외: `KISAPIError`, `KISBatchFailureError(KISAPIError)`

## 5. database/models.py

- `Database(db_path=None)` — 기본 `DBConfig.DB_PATH`
  - `_get_conn()` — `check_same_thread=False`, `journal_mode=WAL`, `foreign_keys=ON`, `wal_autocheckpoint=1000`
  - `checkpoint_wal(mode="PASSIVE")` — PASSIVE/TRUNCATE, 실패는 warning
  - `_init_tables()` — 보존 테이블 생성 + 과거 ALTER 마이그레이션(멱등): analysis_results, stock_scores, watchlist, portfolio, daily_report_log, performance_tracking, financial_metrics, stock_master, disclosure_impacts, sector_averages
  - `close()`
- CRUD 헬퍼는 아카이브됨. **스키마 변경 금지** (별도 마이그레이션 PR)

## 6. tools/backup_db.py

- `auto_backup_db(retain_days=30, db_path=None, now=None, backup_dir=None, dry_run=False) -> Path`
  1. WAL TRUNCATE 체크포인트 → 2. sqlite3 backup API 스냅샷 `data/auto_backup/YYYYMMDD_kospi_analyzer.db` → 3. retain_days 지난 자동 백업 삭제 (`.bak_*` 수동 백업은 패턴상 보존)
- `scheduled_auto_backup()` — 스케줄러 진입점, 예외는 로그만 남김
- CLI: `python -m tools.backup_db [--retain-days N] [--backup-dir D] [--db-path P] [--dry-run]`

## 7. config/settings.py

- `.env` 로드: `config/.env` 우선, 없으면 루트 `.env`
- `KISConfig` — APP_KEY/SECRET, BASE_URL(기본 모의 `openapivts…:29443`), RATE_LIMIT_PER_SEC 15, MAX_RETRIES 3
- `DARTConfig` — API_KEY, BASE_URL (현재 사용 코드 없음, 수집기 확장 대비 보존)
- `TelegramConfig` — BOT_TOKEN, CHAT_ID, ERROR_CHAT_ID, MAX_MESSAGE_LENGTH 4000, `allowed_chat_ids()`
- `SchedulerConfig` — TIMEZONE (기본 Asia/Seoul). 나머지 시각 상수는 과거 파이프라인용으로 현재 미사용
- `PipelineConfig` — `ENABLE_MARKET_SNAPSHOT = False` (마감 데이터 수집기, 구현 예정)
- `DBConfig` — DB_PATH, HISTORY_RETENTION_DAYS 365
- `LogConfig` — LEVEL, LOG_DIR `logs`, 10MB×5
- `REQUIRED_ENV_VARS` / `validate_required_env()` — KIS_APP_KEY, KIS_APP_SECRET, DART_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID. 비거나 공백이면 `EnvironmentError`

## 8. 운영

- 정기 잡: 평일 16:30 DB 백업 1개
- 봇 재시작은 사용자 지시 후에만. 15:45~16:15는 피한다 (과거 분석 사이클 관례)
- 네트워크: IPv6 경로가 간헐적으로 TLS에서 멈춤 (2026-12-08 09:05 실패, 09:20 정상) → 텔레그램은 IPv4 강제. KIS·DART·FRED는 AAAA 레코드가 없어 원래 IPv4 전용. 새로 추가하는 HTTP 클라이언트(aiohttp 포함)도 IPv4 강제 여부를 확인할 것

## 9. 테스트 (총 69개)

| 파일 | 개수 | 대상 |
|---|---|---|
| test_backup.py | 15 | tools/backup_db |
| test_bot_auth.py | 5 | 화이트리스트, 핸들러 filter |
| test_bot_commands.py | 7 | /start /help, 핸들러 집합, IPv4 transport(request+get_updates), 에러 알림 |
| test_env_example.py | 3 | .env.example ↔ REQUIRED_ENV_VARS |
| test_env_validation.py | 5 | validate_required_env |
| test_kis_async.py | 14 | KISClient async |
| test_kis_sync_compat.py | 8 | sync 래퍼 |
| test_kospi_index_parse.py | 3 | KOSPI 지수 파싱 |
| test_scheduler.py | 1 | start_scheduler 잡 = daily_auto_backup 1개 |
| test_token_cache_permission.py | 4 | 토큰 캐시 권한 |
| test_wal_checkpoint.py | 4 | WAL 체크포인트 |

## 10. 마일스톤

- 2026-05-28: 추세 추종(Trend Score) 전환
- 2026-12-08: 스코어링 정기 잡 비활성화 → 스코어링 코드 삭제, `v-scoring-final` 태그로 아카이브. 텔레그램 IPv4 강제
- 다음: 한국장·미국장 마감 데이터 수집기 (`PipelineConfig.ENABLE_MARKET_SNAPSHOT`)
