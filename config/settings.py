"""
시스템 설정값 모듈.

스코어링 시스템(ScoringConfig/SignalConfig/StopLossConfig)은
v-scoring-final 태그로 아카이브됨.
"""

import os
from pathlib import Path
from dotenv import load_dotenv

_project_root = Path(__file__).parent.parent
_env_path = _project_root / "config" / ".env"
if _env_path.exists():
    load_dotenv(_env_path)
else:
    load_dotenv(_project_root / ".env")


class KISConfig:
    APP_KEY: str = os.getenv("KIS_APP_KEY", "")
    APP_SECRET: str = os.getenv("KIS_APP_SECRET", "")
    ACCOUNT_NO: str = os.getenv("KIS_ACCOUNT_NO", "")
    BASE_URL: str = os.getenv("KIS_BASE_URL", "https://openapivts.koreainvestment.com:29443")
    IS_PAPER_TRADING: bool = os.getenv("KIS_IS_PAPER_TRADING", "true").lower() == "true"
    # async 클라이언트(v4.0)에서 사용하는 초당 허용 호출 수.
    # KIS 공식 한도는 초당 20. 안전 마진 25% 확보 위해 기본 15.
    # 환경변수로 롤백/튜닝 가능: KIS_RATE_LIMIT_PER_SEC
    RATE_LIMIT_PER_SEC: int = int(os.getenv("KIS_RATE_LIMIT_PER_SEC", "15"))
    # [DEPRECATED] sync 동기 클라이언트 시절 호출 간격(초). v4.0 async 전환 후
    # 직접 사용되지 않으나, 비상 rollback 경로에서 의미가 생길 수 있어 보존.
    RATE_LIMIT_INTERVAL: float = 0.5
    TOKEN_REFRESH_BUFFER: int = 3600
    MAX_RETRIES: int = 3
    RETRY_BACKOFF_BASE: float = 2.0


class DARTConfig:
    API_KEY: str = os.getenv("DART_API_KEY", "")
    BASE_URL: str = "https://opendart.fss.or.kr/api"
    DAILY_CALL_LIMIT: int = 9000
    CACHE_DAYS: int = 90


class ECOSConfig:
    """한국은행 ECOS Open API (원/달러 15:30 종가 등)."""
    API_KEY: str = os.getenv("ECOS_API_KEY", "")
    BASE_URL: str = "https://ecos.bok.or.kr/api"


class FREDConfig:
    """FRED API (미국 금리·스프레드·달러). REQUIRED_ENV_VARS에 넣지 않는다 —
    키가 비면 FRED metric만 NULL."""
    API_KEY: str = os.getenv("FRED_API_KEY", "")
    BASE_URL: str = "https://api.stlouisfed.org/fred"


class TelegramConfig:
    BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    CHAT_ID: str = os.getenv("TELEGRAM_CHAT_ID", "")
    ERROR_CHAT_ID: str = os.getenv("TELEGRAM_ERROR_CHAT_ID", "")
    MAX_MESSAGE_LENGTH: int = 4000

    # 명령어 핸들러 화이트리스트. 콤마 구분된 chat_id 문자열을 set으로 파싱.
    # 미설정/공백이면 CHAT_ID(주 사용자)만 허용 (single-user 운영 기본값).
    @classmethod
    def allowed_chat_ids(cls) -> set[str]:
        raw = os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").strip()
        if not raw:
            return {cls.CHAT_ID} if cls.CHAT_ID else set()
        return {x.strip() for x in raw.split(",") if x.strip()}


class SchedulerConfig:
    TOKEN_CHECK_HOUR: int = 15
    TOKEN_CHECK_MINUTE: int = 35
    DATA_COLLECT_HOUR: int = 15
    DATA_COLLECT_MINUTE: int = 40
    ANALYSIS_HOUR: int = 15
    ANALYSIS_MINUTE: int = 55
    REPORT_HOUR: int = 16
    REPORT_MINUTE: int = 0
    SEND_HOUR: int = 16
    SEND_MINUTE: int = 5
    DB_SAVE_HOUR: int = 16
    DB_SAVE_MINUTE: int = 10
    TIMEZONE: str = os.getenv("TIMEZONE", "Asia/Seoul")


class PipelineConfig:
    """파이프라인 on/off 스위치.

    ENABLE_MARKET_SNAPSHOT: 한국장 마감 수집기 (collectors/market_snapshot.py).
        평일 15:45(당일 잠정치), 16:50(브리핑 직전 갱신) 실행, 영업일만 수집.
    ENABLE_US_SNAPSHOT: 미국장 마감 수집기 (collectors/us_snapshot.py).
        화~토 06:30(07:00 브리핑 전), 08:30(FRED 늦은 갱신 대비) 실행.
    ENABLE_MARKET_DATA_PUSH: 수집 잡 직후 market_daily → JSON → 데이터 리포 push
        (exporters/market_json.py). 리포·토큰이 비면 export만 생략한다.
    16:30 DB 백업 잡은 플래그와 무관하게 항상 등록된다.
    """
    ENABLE_MARKET_SNAPSHOT: bool = True
    MARKET_SNAPSHOT_TIMES: tuple[tuple[int, int], ...] = ((15, 45), (16, 50))
    # 미국장 마감 수집기 (collectors/us_snapshot.py). 화~토 KST.
    ENABLE_US_SNAPSHOT: bool = True
    US_SNAPSHOT_TIMES: tuple[tuple[int, int], ...] = ((6, 30), (8, 30))
    ENABLE_MARKET_DATA_PUSH: bool = True
    # 모의투자 서버 초당 호출 한도. KIS 공식 예제(kis_auth.py)의 모의 0.5초
    # 간격과 같다. 실전 서버는 KISConfig.RATE_LIMIT_PER_SEC를 쓴다.
    KIS_PAPER_RATE_PER_SEC: int = 2


class MarketDataConfig:
    """마감 데이터 JSON 리포 (exporters/market_json.py).

    TOKEN은 push·만료 조회 때만 git 프로세스 환경변수(GIT_ASKPASS)와 HTTP 헤더로
    넘긴다. remote URL·.git/config에 저장하지 않는다. REQUIRED_ENV_VARS 아님.
    """
    REPO: str = os.getenv("MARKET_DATA_REPO", "").strip()
    TOKEN: str = os.getenv("MARKET_DATA_REPO_TOKEN", "").strip()
    LOCAL_PATH: str = os.getenv(
        "MARKET_DATA_LOCAL_PATH", str(_project_root.parent / "kospi-market-data"))
    BRANCH: str = "main"
    WINDOW_DAYS: int = 10            # latest.json kr/us 거래일 수, FRED 관측치 수
    TOKEN_EXPIRY_WARN_DAYS: int = 30 # 만료 30일 전부터 매주 월요일 알림
    TOKEN_CHECK_TIME: tuple[int, int] = (9, 0)   # 월요일 KST


class DBConfig:
    DB_PATH: str = os.getenv("DB_PATH", "data/kospi_analyzer.db")
    HISTORY_RETENTION_DAYS: int = 365


class LogConfig:
    LEVEL: str = os.getenv("LOG_LEVEL", "INFO")
    FORMAT: str = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    DATE_FORMAT: str = "%Y-%m-%d %H:%M:%S"
    LOG_DIR: str = "logs"
    MAX_FILE_SIZE_MB: int = 10
    BACKUP_COUNT: int = 5


# ----------------------------------------------------------------------
# SEC-4: 필수 환경변수 fail-fast 검증
# ----------------------------------------------------------------------
# 봇/파이프라인 시작 직후 호출. 운영 필수 키가 비어 있으면 즉시 종료시켜
# silent fail (예: KIS 토큰 없이 401 무한 재시도, 텔레그램 발송 실패 누적)
# 을 차단한다. 클래스 속성은 모듈 import 시점에 os.getenv("..", "")로
# 캡처되므로, 이 검증도 환경변수가 아닌 캡처된 값(클래스 속성)을 본다.
REQUIRED_ENV_VARS: tuple[tuple[str, str], ...] = (
    ("KIS_APP_KEY", "KIS Open API 앱키"),
    ("KIS_APP_SECRET", "KIS Open API 앱시크릿"),
    ("DART_API_KEY", "DART Open API 키"),
    ("TELEGRAM_BOT_TOKEN", "텔레그램 봇 토큰"),
    ("TELEGRAM_CHAT_ID", "텔레그램 채팅 ID"),
)


def validate_required_env() -> None:
    """필수 환경변수가 모두 채워졌는지 확인. 비면 EnvironmentError 발생.

    config/.env (또는 .env)는 settings.py 모듈 로드 시점에 load_dotenv로
    이미 적용된다. 이 함수는 그 이후 실제로 채워진 값만 통과시킨다.
    공백만 있는 값(`"   "`)도 누락으로 본다.
    """
    missing: list[str] = []
    for key, desc in REQUIRED_ENV_VARS:
        val = os.getenv(key, "")
        if not val or not val.strip():
            missing.append(f"{key} ({desc})")
    if missing:
        raise EnvironmentError(
            "필수 환경변수 누락 — 시작할 수 없습니다:\n  - "
            + "\n  - ".join(missing)
            + "\nconfig/.env 또는 .env 파일을 확인하세요."
        )
