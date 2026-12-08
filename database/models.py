"""
데이터베이스 모델 (SQLite, WAL).

연결 관리 + WAL 체크포인트 + 테이블 생성만 담당한다.
스코어링 테이블(analysis_results, stock_scores, watchlist, portfolio,
daily_report_log, performance_tracking, financial_metrics, stock_master,
disclosure_impacts, sector_averages)은 데이터 보존을 위해 계속 생성·유지한다.
CRUD 헬퍼는 v-scoring-final 태그로 아카이브됨.

market_daily: 한국장 마감 수집기 저장소 (2026-12-08 신설).
"""

import logging
import sqlite3
from pathlib import Path
from typing import Optional

from config.settings import DBConfig

logger = logging.getLogger(__name__)


class Database:
    """SQLite 데이터베이스 관리 클래스.

    연결 관리, WAL 체크포인트, 테이블 생성을 제공한다.
    스코어링 전용 CRUD 헬퍼는 v-scoring-final 태그로 아카이브됨.
    테이블(stock_scores, portfolio 등)은 드롭하지 않고 그대로 둔다.
    """

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or DBConfig.DB_PATH
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn: Optional[sqlite3.Connection] = None
        self._init_tables()

    def _get_conn(self) -> sqlite3.Connection:
        """DB 연결을 반환한다 (없으면 생성).

        check_same_thread=False: 스레드 경계(asyncio.to_thread 등)를 허용한다.
        """
        if self._conn is None:
            self._conn = sqlite3.connect(
                self.db_path, check_same_thread=False
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            # WAL 누적 방지 — 1000 page(약 4MB)마다 자동 체크포인트.
            self._conn.execute("PRAGMA wal_autocheckpoint=1000")
        return self._conn

    def checkpoint_wal(self, mode: str = "PASSIVE") -> None:
        """수동 WAL 체크포인트. 분석 사이클 종료 시 호출 권장.

        - PASSIVE: 다른 reader/writer 차단 안 함 (안전, 부분 체크포인트 가능).
        - TRUNCATE: WAL 파일 비움 (백업 직전용, 다른 연결 있으면 실패 가능).
        """
        try:
            self._get_conn().execute(f"PRAGMA wal_checkpoint({mode})")
        except sqlite3.Error as e:
            logger.warning("WAL 체크포인트 실패 (%s): %s", mode, e)

    def _init_tables(self) -> None:
        """테이블을 생성한다 (없으면)."""
        conn = self._get_conn()

        conn.executescript("""
            CREATE TABLE IF NOT EXISTS analysis_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                analysis_date TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                top_10_json TEXT NOT NULL,
                warnings_json TEXT DEFAULT '[]',
                stats_json TEXT DEFAULT '{}',
                kospi_index REAL DEFAULT 0,
                foreign_net_buy INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS stock_scores (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                analysis_date TEXT NOT NULL,
                stock_code TEXT NOT NULL,
                stock_name TEXT DEFAULT '',
                total_score INTEGER DEFAULT 0,
                value_score INTEGER DEFAULT 0,
                financial_score INTEGER DEFAULT 0,
                growth_score INTEGER DEFAULT 0,
                momentum_score INTEGER DEFAULT 0,
                quality_score INTEGER DEFAULT 0,
                signal TEXT DEFAULT '',
                signal_label TEXT DEFAULT '',
                reason TEXT DEFAULT '',
                current_price INTEGER DEFAULT 0,
                market_cap INTEGER DEFAULT 0,
                per REAL DEFAULT 0,
                pbr REAL DEFAULT 0,
                roe REAL DEFAULT 0,
                operating_margin REAL DEFAULT 0,
                debt_ratio REAL DEFAULT 0,
                dividend_yield REAL DEFAULT 0,
                stoploss_price INTEGER DEFAULT 0,
                stoploss_pct REAL DEFAULT 0,
                atr REAL DEFAULT 0,
                forward_per REAL DEFAULT 0,
                forward_eps INTEGER DEFAULT 0,
                UNIQUE(analysis_date, stock_code)
            );

            CREATE TABLE IF NOT EXISTS watchlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stock_code TEXT NOT NULL UNIQUE,
                stock_name TEXT DEFAULT '',
                added_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                atr_multiplier REAL DEFAULT 2.0,
                memo TEXT DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_scores_date
                ON stock_scores(analysis_date);
            CREATE INDEX IF NOT EXISTS idx_scores_code
                ON stock_scores(stock_code);
            CREATE INDEX IF NOT EXISTS idx_results_date
                ON analysis_results(analysis_date);

            CREATE TABLE IF NOT EXISTS portfolio (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stock_code TEXT NOT NULL,
                stock_name TEXT DEFAULT '',
                buy_price INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                buy_date TEXT NOT NULL DEFAULT (date('now', 'localtime')),
                memo TEXT DEFAULT '',
                is_sold INTEGER DEFAULT 0,
                sold_price INTEGER DEFAULT 0,
                sold_date TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE INDEX IF NOT EXISTS idx_portfolio_code
                ON portfolio(stock_code);
            CREATE INDEX IF NOT EXISTS idx_portfolio_active
                ON portfolio(is_sold);

            CREATE TABLE IF NOT EXISTS daily_report_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_date TEXT NOT NULL,
                stock_code TEXT NOT NULL,
                stock_name TEXT DEFAULT '',
                rank INTEGER DEFAULT 0,
                total_score INTEGER DEFAULT 0,
                signal TEXT DEFAULT '',
                signal_label TEXT DEFAULT '',
                current_price INTEGER DEFAULT 0,
                fair_value_low INTEGER DEFAULT 0,
                fair_value_high INTEGER DEFAULT 0,
                fair_value_gap REAL DEFAULT 0,
                value_score INTEGER DEFAULT 0,
                financial_score INTEGER DEFAULT 0,
                growth_score INTEGER DEFAULT 0,
                momentum_score INTEGER DEFAULT 0,
                quality_score INTEGER DEFAULT 0,
                per REAL DEFAULT 0,
                pbr REAL DEFAULT 0,
                roe REAL DEFAULT 0,
                revenue_growth REAL DEFAULT 0,
                op_income_growth REAL DEFAULT 0,
                foreign_net_buy_days INTEGER DEFAULT 0,
                stoploss_price INTEGER DEFAULT 0,
                forward_per REAL DEFAULT 0,
                forward_eps INTEGER DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                UNIQUE(report_date, stock_code)
            );

            CREATE INDEX IF NOT EXISTS idx_report_log_date
                ON daily_report_log(report_date);

            CREATE TABLE IF NOT EXISTS performance_tracking (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_date TEXT NOT NULL,
                stock_code TEXT NOT NULL,
                stock_name TEXT DEFAULT '',
                signal_at_report TEXT DEFAULT '',
                score_at_report INTEGER DEFAULT 0,
                price_at_report INTEGER DEFAULT 0,
                price_after_1w INTEGER DEFAULT 0,
                price_after_1m INTEGER DEFAULT 0,
                price_after_3m INTEGER DEFAULT 0,
                price_after_6m INTEGER DEFAULT 0,
                price_after_1y INTEGER DEFAULT 0,
                return_1w REAL DEFAULT 0,
                return_1m REAL DEFAULT 0,
                return_3m REAL DEFAULT 0,
                return_6m REAL DEFAULT 0,
                return_1y REAL DEFAULT 0,
                signal_correct INTEGER DEFAULT 0,
                last_updated TEXT DEFAULT '',
                is_delisted INTEGER DEFAULT 0,
                delisted_detected_at TEXT DEFAULT '',
                consecutive_fetch_failures INTEGER DEFAULT 0,
                UNIQUE(report_date, stock_code)
            );

            CREATE INDEX IF NOT EXISTS idx_perf_date
                ON performance_tracking(report_date);
            CREATE INDEX IF NOT EXISTS idx_perf_code
                ON performance_tracking(stock_code);

            CREATE TABLE IF NOT EXISTS financial_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stock_code TEXT NOT NULL,
                year INTEGER NOT NULL,
                quarter TEXT NOT NULL DEFAULT 'annual',
                revenue INTEGER DEFAULT 0,
                operating_income INTEGER DEFAULT 0,
                net_income INTEGER DEFAULT 0,
                total_assets INTEGER DEFAULT 0,
                total_liabilities INTEGER DEFAULT 0,
                total_equity INTEGER DEFAULT 0,
                current_assets INTEGER DEFAULT 0,
                current_liabilities INTEGER DEFAULT 0,
                roe REAL DEFAULT 0,
                operating_margin REAL DEFAULT 0,
                debt_ratio REAL DEFAULT 0,
                current_ratio REAL DEFAULT 0,
                dividend_yield REAL DEFAULT 0,
                revenue_growth_yoy REAL DEFAULT 0,
                op_income_growth_yoy REAL DEFAULT 0,
                ebitda INTEGER DEFAULT 0,
                free_cash_flow INTEGER DEFAULT 0,
                cash_equivalents INTEGER DEFAULT 0,
                depreciation INTEGER DEFAULT 0,
                prev_revenue INTEGER DEFAULT 0,
                prev_operating_income INTEGER DEFAULT 0,
                prev_net_income INTEGER DEFAULT 0,
                consecutive_loss_years INTEGER DEFAULT 0,
                consecutive_op_decline_years INTEGER DEFAULT 0,
                consecutive_revenue_decline_years INTEGER DEFAULT 0,
                sector TEXT DEFAULT '기타',
                rcept_no TEXT DEFAULT '',
                rcept_dt TEXT DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                UNIQUE(stock_code, year, quarter)
            );

            CREATE INDEX IF NOT EXISTS idx_fin_code
                ON financial_metrics(stock_code);
            CREATE INDEX IF NOT EXISTS idx_fin_year
                ON financial_metrics(year);

            -- 종목 마스터: 종목코드 → 종목명 매핑.
            -- 월요일 전종목 스캔(get_kospi_stock_list)에서 자동 갱신되며,
            -- 화~금 단일 시세 조회 시 종목명 폴백용으로 main.py가 lookup한다.
            CREATE TABLE IF NOT EXISTS stock_master (
                stock_code TEXT PRIMARY KEY,
                stock_name TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            -- A1 Phase 4: 공시 영향 저장. 자정 monitor가 매일 채우고,
            -- 일일 리포트(15:43)가 오늘자 행을 읽어 화면에 표시한다.
            -- impact_json은 DisclosureImpact 전체 직렬화 (Phase 3 formatter
            -- 호환). before_total/after_total은 빠른 정렬·필터용 정수 캡처.
            CREATE TABLE IF NOT EXISTS disclosure_impacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                analysis_date TEXT NOT NULL,
                stock_code TEXT NOT NULL,
                rcept_no TEXT NOT NULL,
                report_nm TEXT DEFAULT '',
                rcept_dt TEXT DEFAULT '',
                before_total INTEGER DEFAULT 0,
                after_total INTEGER DEFAULT 0,
                before_signal TEXT DEFAULT '',
                after_signal TEXT DEFAULT '',
                impact_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );
            CREATE INDEX IF NOT EXISTS idx_disclosure_impacts_date
                ON disclosure_impacts(analysis_date);
            CREATE INDEX IF NOT EXISTS idx_disclosure_impacts_stock
                ON disclosure_impacts(stock_code);

            -- 업종 평균: 월요일 전종목 스캔에서 동적 계산되어 저장된다.
            -- scorer.py가 _calc_fair_value/_score_sector_per 호출 시
            -- settings.py 고정값보다 우선 조회한다.
            CREATE TABLE IF NOT EXISTS market_daily (
                trade_date   TEXT NOT NULL,     -- YYYY-MM-DD (한국 영업일)
                metric       TEXT NOT NULL,     -- 예: kospi_close
                value        REAL,              -- 못 받으면 NULL (행은 남긴다)
                unit         TEXT NOT NULL,     -- 원본 단위 (환산 안 함)
                source       TEXT NOT NULL,     -- KIS / ECOS
                tr_code      TEXT NOT NULL,     -- TR(또는 통계코드)/종목코드
                collected_at TEXT NOT NULL,     -- 관측 시각 (응답에 시각 필드 없음)
                is_final     INTEGER NOT NULL DEFAULT 0,
                revised_from REAL,              -- 확정치 재수집으로 바뀌기 전 값
                revised_at   TEXT,
                PRIMARY KEY (trade_date, metric, source)
            );

            CREATE TABLE IF NOT EXISTS sector_averages (
                sector TEXT PRIMARY KEY,
                avg_per REAL DEFAULT 0,
                avg_pbr REAL DEFAULT 0,
                avg_ev_ebitda REAL DEFAULT 0,
                sample_count INTEGER DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );
        """)

        # 기존 DB에 대한 마이그레이션 (생존편향 제거 컬럼).
        # 컬럼이 이미 있으면 sqlite3.OperationalError가 발생하므로 조용히 넘긴다.
        for ddl in (
            "ALTER TABLE performance_tracking "
            "ADD COLUMN is_delisted INTEGER DEFAULT 0",
            "ALTER TABLE performance_tracking "
            "ADD COLUMN delisted_detected_at TEXT DEFAULT ''",
            "ALTER TABLE performance_tracking "
            "ADD COLUMN consecutive_fetch_failures INTEGER DEFAULT 0",
            "ALTER TABLE stock_scores "
            "ADD COLUMN growth_score INTEGER DEFAULT 0",
            "ALTER TABLE stock_scores "
            "ADD COLUMN quality_score INTEGER DEFAULT 0",
            # A1 Phase 0: 공시 추적용. rcept_no는 DART 접수번호 (정정공시
            # 판별 키), rcept_dt는 공시일(YYYYMMDD).
            "ALTER TABLE financial_metrics "
            "ADD COLUMN rcept_no TEXT DEFAULT ''",
            "ALTER TABLE financial_metrics "
            "ADD COLUMN rcept_dt TEXT DEFAULT ''",
            # P3-3: forward PER / EPS 영속화. 분기 데이터로 추정한 값을
            # /stock 상세에서 trailing과 함께 표시하기 위함. 컬럼 없으면
            # get_stock_score → formatter 경로에서 0으로 떨어져 표시 누락.
            "ALTER TABLE stock_scores "
            "ADD COLUMN forward_per REAL DEFAULT 0",
            "ALTER TABLE stock_scores "
            "ADD COLUMN forward_eps INTEGER DEFAULT 0",
            "ALTER TABLE daily_report_log "
            "ADD COLUMN forward_per REAL DEFAULT 0",
            "ALTER TABLE daily_report_log "
            "ADD COLUMN forward_eps INTEGER DEFAULT 0",
            # Trend Score (시스템 정체성 전환: 추세 추종).
            # 100점 = 폭(40) + 기간(40) + 거래량(20). signals 판정과 TOP 10
            # 정렬이 이 컬럼을 사용. 기존 total_score는 참고용으로 유지.
            "ALTER TABLE stock_scores "
            "ADD COLUMN trend_score INTEGER DEFAULT 0",
            "ALTER TABLE stock_scores "
            "ADD COLUMN breadth_score INTEGER DEFAULT 0",
            "ALTER TABLE stock_scores "
            "ADD COLUMN return_60d REAL DEFAULT 0",
            "ALTER TABLE stock_scores "
            "ADD COLUMN duration_score INTEGER DEFAULT 0",
            "ALTER TABLE stock_scores "
            "ADD COLUMN duration_days INTEGER DEFAULT 0",
            "ALTER TABLE stock_scores "
            "ADD COLUMN volume_score INTEGER DEFAULT 0",
            "ALTER TABLE stock_scores "
            "ADD COLUMN volume_ratio REAL DEFAULT 0",
            "ALTER TABLE daily_report_log "
            "ADD COLUMN trend_score INTEGER DEFAULT 0",
            "ALTER TABLE daily_report_log "
            "ADD COLUMN breadth_score INTEGER DEFAULT 0",
            "ALTER TABLE daily_report_log "
            "ADD COLUMN return_60d REAL DEFAULT 0",
            "ALTER TABLE daily_report_log "
            "ADD COLUMN duration_score INTEGER DEFAULT 0",
            "ALTER TABLE daily_report_log "
            "ADD COLUMN duration_days INTEGER DEFAULT 0",
            "ALTER TABLE daily_report_log "
            "ADD COLUMN volume_score INTEGER DEFAULT 0",
            "ALTER TABLE daily_report_log "
            "ADD COLUMN volume_ratio REAL DEFAULT 0",
        ):
            try:
                conn.execute(ddl)
            except sqlite3.OperationalError:
                pass

        conn.commit()
        logger.info("데이터베이스 초기화 완료: %s", self.db_path)

    # ================================================================
    # market_daily (한국장 마감 수집기)
    # ================================================================
    def get_market_daily(
        self, trade_date: str, metric: str, source: str,
    ) -> Optional[sqlite3.Row]:
        return self._get_conn().execute(
            "SELECT * FROM market_daily "
            "WHERE trade_date=? AND metric=? AND source=?",
            (trade_date, metric, source),
        ).fetchone()

    def upsert_market_daily(self, row: dict) -> None:
        """market_daily 1행을 INSERT 또는 전체 컬럼 UPDATE한다.

        값 비교·revised_from 결정은 호출자(collectors.market_snapshot)가 한다.
        """
        cols = ("trade_date", "metric", "value", "unit", "source", "tr_code",
                "collected_at", "is_final", "revised_from", "revised_at")
        conn = self._get_conn()
        conn.execute(
            f"INSERT INTO market_daily ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)}) "
            "ON CONFLICT(trade_date, metric, source) DO UPDATE SET "
            + ", ".join(f"{c}=excluded.{c}" for c in cols[2:]),
            tuple(row.get(c) for c in cols),
        )
        conn.commit()

    def list_market_daily(self, trade_date: str) -> list[sqlite3.Row]:
        return self._get_conn().execute(
            "SELECT * FROM market_daily WHERE trade_date=? "
            "ORDER BY source, metric", (trade_date,),
        ).fetchall()

    def close(self) -> None:
        """DB 연결을 닫는다."""
        if self._conn:
            self._conn.close()
            self._conn = None
