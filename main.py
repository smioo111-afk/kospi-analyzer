"""
메인 실행 모듈.

APScheduler 기반 정기 잡 + 텔레그램 봇 기동.
현재 등록 잡: 16:30 자동 DB 백업, 15:45·16:50 한국장 마감 수집 (평일),
06:30·08:30 미국장 마감 수집 (화~토), 월 09:00 데이터 리포 토큰 만료 점검.
각 수집 잡은 끝난 직후 JSON을 데이터 리포에 push한다 (exporters/market_json.py).

스코어링 파이프라인(AnalysisPipeline, 15:40 분석 / 00:00 공시 모니터 /
16:00 자가 진단 / 월간 성과 리포트 / 샘플 알림)은 v-scoring-final 태그로
아카이브됨.

사용법:
    python main.py          # 스케줄러 모드
    python main.py --bot    # 텔레그램 봇 + 스케줄러
"""

import asyncio
import logging
import sys
from datetime import datetime
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from bot.telegram_bot import KOSPIBot
from collectors.kis_api import KISClient
from config.settings import (
    LogConfig,
    PipelineConfig,
    SchedulerConfig,
    validate_required_env,
)

logger = logging.getLogger(__name__)


# ================================================================
# 로깅 설정
# ================================================================
def setup_logging() -> None:
    """로깅을 설정한다."""
    log_dir = Path(LogConfig.LOG_DIR)
    log_dir.mkdir(parents=True, exist_ok=True)

    # 파일 핸들러
    from logging.handlers import RotatingFileHandler

    file_handler = RotatingFileHandler(
        log_dir / "kospi_analyzer.log",
        maxBytes=LogConfig.MAX_FILE_SIZE_MB * 1024 * 1024,
        backupCount=LogConfig.BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(
        logging.Formatter(LogConfig.FORMAT, datefmt=LogConfig.DATE_FORMAT)
    )

    # 콘솔 핸들러
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(
        logging.Formatter(LogConfig.FORMAT, datefmt=LogConfig.DATE_FORMAT)
    )

    # 루트 로거 설정
    root_logger = logging.getLogger()
    root_logger.setLevel(getattr(logging, LogConfig.LEVEL, logging.INFO))
    root_logger.addHandler(file_handler)
    root_logger.addHandler(console_handler)

    # 외부 라이브러리 로그 레벨 조정
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)


# ================================================================
# 휴장일 체크
# ================================================================
def is_trading_day() -> bool:
    """오늘이 거래일인지 확인한다.

    1) 주말(토/일)이면 즉시 False
    2) 평일이면 KIS API로 삼성전자(005930) 현재가를 조회하여
       데이터가 있으면 거래일, 없으면 휴장일로 판단
    3) API 오류/토큰 실패 시에는 안전하게 True 리턴 (실행 시도)
    """
    today = datetime.now()

    # 주말 체크
    if today.weekday() >= 5:  # 5=토, 6=일
        logger.info("주말 - 휴장일")
        return False

    # 평일: KIS API로 거래일 여부 확인
    try:
        kis = KISClient()
        if not kis.check_token():
            logger.warning("KIS 토큰 발급 실패 - 안전하게 거래일로 간주")
            return True

        price = kis.get_stock_price("005930")
        current_price = price.get("current_price", 0)
        volume = price.get("volume", 0)

        if current_price > 0 and volume > 0:
            logger.info("거래일 확인 (삼성전자: %s원, 거래량: %s)", f"{current_price:,}", f"{volume:,}")
            return True
        else:
            logger.info("휴장일 판단 (삼성전자 시세 없음)")
            return False

    except Exception as e:
        logger.warning("거래일 확인 실패 (%s) - 안전하게 거래일로 간주", e)
        return True


# ================================================================
# 스케줄러
# ================================================================
def start_scheduler() -> AsyncIOScheduler:
    """APScheduler를 시작하고 반환한다."""
    scheduler = AsyncIOScheduler(timezone=SchedulerConfig.TIMEZONE)

    # 매일 16:30 자동 DB 백업 (retain 30일).
    # 기존 .bak_before_* 수동 백업은 패턴 매칭으로 보존됨.
    from tools.backup_db import scheduled_auto_backup
    scheduler.add_job(
        scheduled_auto_backup,
        CronTrigger(
            hour=16, minute=30,
            day_of_week="mon-fri",
            timezone=SchedulerConfig.TIMEZONE,
        ),
        id="daily_auto_backup",
        name="자동 DB 백업 (30일 retention)",
        misfire_grace_time=3600,
    )
    logger.info("스케줄러 등록: 매일 16:30 자동 DB 백업")

    # 한국장 마감 수집 (평일 15:45 잠정치, 16:50 브리핑 직전 갱신).
    # 휴장일 판정은 잡 내부(KOSPI 일별 최신 영업일 == 오늘)에서 한다.
    if PipelineConfig.ENABLE_MARKET_SNAPSHOT:
        from collectors.market_snapshot import scheduled_market_snapshot
        for hour, minute in PipelineConfig.MARKET_SNAPSHOT_TIMES:
            scheduler.add_job(
                scheduled_market_snapshot,
                CronTrigger(
                    hour=hour, minute=minute,
                    day_of_week="mon-fri",
                    timezone=SchedulerConfig.TIMEZONE,
                ),
                id=f"market_snapshot_{hour:02d}{minute:02d}",
                kwargs={"job_id": f"market_snapshot_{hour:02d}{minute:02d}"},
                name=f"한국장 마감 수집 {hour:02d}:{minute:02d}",
                misfire_grace_time=1800,
                coalesce=True,
                max_instances=1,
            )
            logger.info("스케줄러 등록: 평일 %02d:%02d 한국장 마감 수집",
                        hour, minute)

    # 미국장 마감 수집 (화~토 06:30, 08:30 재실행). 휴장 판정은 잡 내부.
    if PipelineConfig.ENABLE_US_SNAPSHOT:
        from collectors.us_snapshot import scheduled_us_snapshot
        for hour, minute in PipelineConfig.US_SNAPSHOT_TIMES:
            scheduler.add_job(
                scheduled_us_snapshot,
                CronTrigger(
                    hour=hour, minute=minute,
                    day_of_week="tue-sat",
                    timezone=SchedulerConfig.TIMEZONE,
                ),
                id=f"us_snapshot_{hour:02d}{minute:02d}",
                kwargs={"job_id": f"us_snapshot_{hour:02d}{minute:02d}"},
                name=f"미국장 마감 수집 {hour:02d}:{minute:02d}",
                misfire_grace_time=1800,
                coalesce=True,
                max_instances=1,
            )
            logger.info("스케줄러 등록: 화~토 %02d:%02d 미국장 마감 수집",
                        hour, minute)

    # 데이터 리포 토큰 만료 점검 (월요일). 만료 30일 전부터 텔레그램 알림.
    if PipelineConfig.ENABLE_MARKET_DATA_PUSH:
        from config.settings import MarketDataConfig
        from exporters.market_json import scheduled_token_expiry_check
        th, tm = MarketDataConfig.TOKEN_CHECK_TIME
        scheduler.add_job(
            scheduled_token_expiry_check,
            CronTrigger(hour=th, minute=tm, day_of_week="mon",
                        timezone=SchedulerConfig.TIMEZONE),
            id="market_data_token_check",
            name="데이터 리포 토큰 만료 점검",
            misfire_grace_time=3600,
            coalesce=True,
            max_instances=1,
        )
        logger.info("스케줄러 등록: 월 %02d:%02d 데이터 리포 토큰 만료 점검", th, tm)

    scheduler.start()
    for job in scheduler.get_jobs():
        logger.info("등록된 잡: id=%s name=%s next=%s",
                    job.id, job.name, job.next_run_time)
    return scheduler


# ================================================================
# 메인 엔트리포인트
# ================================================================
async def main() -> None:
    """스케줄러 모드 (봇 없이)."""
    setup_logging()
    logger.info("KOSPI 분석 시스템 시작 (스케줄러 모드, Ctrl+C로 종료)")

    try:
        validate_required_env()
    except EnvironmentError as e:
        logger.error(str(e))
        sys.exit(1)

    start_scheduler()

    try:
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, SystemExit):
        logger.info("시스템 종료")


def run_bot() -> None:
    """텔레그램 봇 + 스케줄러를 실행한다.

    python-telegram-bot의 run_polling()이 자체 이벤트 루프를 관리하므로
    asyncio.run() 밖에서 직접 호출한다.
    스케줄러는 post_init 콜백에서 이벤트 루프가 준비된 후 시작한다.
    """
    setup_logging()
    logger.info("KOSPI 저평가 기업 분석 시스템 시작")
    logger.info("텔레그램 봇 + 스케줄러 모드")

    # SEC-4: 필수 환경변수 fail-fast.
    try:
        validate_required_env()
    except EnvironmentError as e:
        logger.error(str(e))
        sys.exit(1)

    bot = KOSPIBot()

    async def on_post_init(application):
        start_scheduler()

    app = bot.build_app(post_init=on_post_init)

    logger.info("텔레그램 봇 시작 (polling)...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    if "--bot" in sys.argv[1:]:
        run_bot()
    else:
        asyncio.run(main())
