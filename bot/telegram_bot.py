"""
텔레그램 봇 모듈.

명령어:
  /start, /help (/commands, /명령어) - 안내

스코어링 명령(/report /stock /history /watchlist /stoploss /buy /sell
/portfolio /performance)은 v-scoring-final 태그로 아카이브됨.

python-telegram-bot v20+ (비동기) 기반
"""

import logging
from typing import Optional

import httpx

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from bot.formatter import MessageFormatter
from config.settings import TelegramConfig


def _ipv4_request(**kwargs):
    """IPv4 전용 HTTPXRequest.

    서버의 IPv6 경로가 간헐적으로 TCP 연결 후 TLS 단계에서 멈춘다. httpx 비동기
    (anyio)는 Happy Eyeballs로 IPv6를 우선 선택하므로, 멈추는 시점에는 getMe가
    타임아웃되어 봇이 기동 실패한다. local_address="0.0.0.0" 바인딩으로 IPv4만
    사용하게 강제한다.
    """
    from telegram.request import HTTPXRequest
    return HTTPXRequest(
        httpx_kwargs={"transport": httpx.AsyncHTTPTransport(
            local_address="0.0.0.0")},
        **kwargs,
    )


logger = logging.getLogger(__name__)


class KOSPIBot:
    """텔레그램 봇. 명령어 처리 및 알림 발송을 담당한다."""

    def __init__(self) -> None:
        self.cfg = TelegramConfig
        self.formatter = MessageFormatter()
        self._app: Optional[Application] = None

    # ================================================================
    # 봇 초기화
    # ================================================================
    def build_app(self, post_init=None) -> Application:
        """텔레그램 봇 Application을 생성한다.

        Args:
            post_init: 이벤트 루프 준비 후 호출할 콜백 (스케줄러 시작 등)

        Returns:
            Application: python-telegram-bot Application 객체
        """
        if not self.cfg.BOT_TOKEN:
            raise ValueError("TELEGRAM_BOT_TOKEN이 설정되지 않았습니다")

        builder = Application.builder().token(self.cfg.BOT_TOKEN)
        builder = builder.request(_ipv4_request()).get_updates_request(
            _ipv4_request())
        if post_init:
            builder = builder.post_init(post_init)
        self._app = builder.build()

        # 화이트리스트 chat_id만 통과시키는 필터.
        # TELEGRAM_ALLOWED_CHAT_IDS 환경변수(콤마 구분)가 비면 CHAT_ID만 허용.
        allowed_raw = self.cfg.allowed_chat_ids()
        allowed_ids: set[int] = set()
        for x in allowed_raw:
            try:
                allowed_ids.add(int(x))
            except (TypeError, ValueError):
                logger.warning("ALLOWED_CHAT_IDS 파싱 실패 (무시): %r", x)
        if not allowed_ids:
            # 화이트리스트가 비면 모든 명령 차단 (보안 fail-closed).
            logger.error(
                "TELEGRAM_CHAT_ID/ALLOWED_CHAT_IDS 미설정 — 모든 봇 명령이 차단됩니다."
            )
            chat_filter = filters.Chat(chat_id={-1})  # 절대 매칭 안 되는 더미
        else:
            chat_filter = filters.Chat(chat_id=allowed_ids)
            logger.info(
                "봇 명령 화이트리스트: %d개 chat_id (%s)",
                len(allowed_ids),
                ", ".join(str(i) for i in sorted(allowed_ids)),
            )

        # 명령어 핸들러 등록 (모두 chat_filter로 권한 검증)
        self._app.add_handler(CommandHandler("start", self._cmd_start, filters=chat_filter))
        self._app.add_handler(CommandHandler("help", self._cmd_help, filters=chat_filter))
        self._app.add_handler(CommandHandler("commands", self._cmd_help, filters=chat_filter))
        self._app.add_handler(MessageHandler(filters.Regex(r'^/명령어$') & chat_filter, self._cmd_help))

        logger.info("텔레그램 봇 초기화 완료")
        return self._app

    # ================================================================
    # 명령어 핸들러
    # ================================================================
    async def _cmd_start(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """봇 시작 메시지."""
        msg = (
            "📊 KOSPI 분석 봇\n\n"
            "종목 스코어링 기능은 종료되었습니다.\n"
            "시장 마감 데이터 수집 기능을 준비 중입니다.\n\n"
            "/help 로 명령어를 확인하세요."
        )
        await update.message.reply_text(msg)

    async def _cmd_help(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """명령어 도움말."""
        msg = (
            "📋 명령어 안내\n\n"
            "/start - 봇 소개\n"
            "/help - 이 도움말 보기\n"
            "/명령어 - 이 도움말 보기\n\n"
            "ℹ️ 종목 스코어링·포트폴리오 명령은 종료되었습니다."
        )
        await update.message.reply_text(msg)

    # ================================================================
    # 알림 발송
    # ================================================================
    async def send_error_alert(self, error: str, module: str = "") -> None:
        """에러 알림을 발송한다."""
        chat_id = self.cfg.ERROR_CHAT_ID or self.cfg.CHAT_ID
        if not self.cfg.BOT_TOKEN or not chat_id:
            return

        try:
            from telegram import Bot

            bot = Bot(token=self.cfg.BOT_TOKEN, request=_ipv4_request())
            msg = self.formatter.format_error_message(error, module)
            await bot.send_message(chat_id=chat_id, text=msg)
        except Exception as e:
            logger.error("에러 알림 발송 실패: %s", e)

    async def send_message(self, text: str) -> bool:
        """CHAT_ID로 일반 메시지를 보낸다 (4000자 초과 시 분할). 실패는 로그만."""
        if not self.cfg.BOT_TOKEN or not self.cfg.CHAT_ID:
            logger.warning("텔레그램 미설정 — 메시지 발송 생략")
            return False
        try:
            from telegram import Bot

            bot = Bot(token=self.cfg.BOT_TOKEN, request=_ipv4_request())
            for chunk in self.formatter._split_messages(text.split("\n")):
                await bot.send_message(chat_id=self.cfg.CHAT_ID, text=chunk)
            return True
        except Exception as e:
            logger.error("텔레그램 메시지 발송 실패: %s", e)
            return False
