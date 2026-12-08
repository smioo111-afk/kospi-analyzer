"""
텔레그램 메시지 포맷팅 모듈.

스코어링·TOP10·포트폴리오·성과 포맷 함수는 v-scoring-final 태그로 아카이브됨.
현재는 에러 알림 포맷과 4096자 분할 유틸만 남아 있다.
"""

import logging
from datetime import datetime

from config.settings import TelegramConfig

logger = logging.getLogger(__name__)


class MessageFormatter:
    """텔레그램 메시지 포맷터.

    텔레그램 메시지 최대 길이(4096자)를 고려하여 분할 발송을 지원한다.
    """

    def __init__(self) -> None:
        self.max_length = TelegramConfig.MAX_MESSAGE_LENGTH

    # ================================================================
    # 에러 알림
    # ================================================================
    def format_error_message(self, error: str, module: str = "") -> str:
        """에러 알림 메시지를 생성한다."""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        lines = [
            "🚨 KOSPI 분석 시스템 에러",
            f"시간: {now}",
        ]
        if module:
            lines.append(f"모듈: {module}")
        lines.append(f"에러: {error}")
        lines.append("")
        lines.append("시스템을 확인해주세요.")
        return "\n".join(lines)

    # ================================================================
    # 유틸리티
    # ================================================================
    def _split_messages(self, lines: list[str]) -> list[str]:
        """메시지를 최대 길이에 맞게 분할한다."""
        messages: list[str] = []
        current: list[str] = []
        current_len = 0

        for line in lines:
            line_len = len(line) + 1  # 줄바꿈 포함
            if current_len + line_len > self.max_length and current:
                messages.append("\n".join(current))
                current = []
                current_len = 0

            current.append(line)
            current_len += line_len

        if current:
            messages.append("\n".join(current))

        return messages
