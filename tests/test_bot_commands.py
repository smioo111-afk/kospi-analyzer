"""봇 명령어 + 알림 발송 테스트.

남은 명령(/start, /help)과 에러 알림 발송, IPv4 transport 주입을 검증한다.
텔레그램 SDK는 mock해서 실제 네트워크는 타지 않는다.
chat_id 권한 검증은 test_bot_auth.py에 있음.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _reload_settings():
    import importlib
    import config.settings as settings_mod
    importlib.reload(settings_mod)
    return settings_mod


@pytest.fixture
def bot():
    """env + bot 모듈 재로드 후 KOSPIBot 인스턴스."""
    with patch.dict(os.environ, {
        "TELEGRAM_BOT_TOKEN": "test-token",
        "TELEGRAM_CHAT_ID": "999",
        "TELEGRAM_ERROR_CHAT_ID": "888",
    }, clear=False):
        _reload_settings()
        import importlib
        import bot.telegram_bot as bot_mod
        importlib.reload(bot_mod)
        yield bot_mod.KOSPIBot()


def _make_update_context(args=None):
    update = MagicMock()
    update.message = MagicMock()
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.args = args or []
    return update, context


# ----------------------------------------------------------------------
# /start 와 /help
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_cmd_start_replies(bot):
    update, context = _make_update_context()
    await bot._cmd_start(update, context)
    update.message.reply_text.assert_awaited_once()
    assert update.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_cmd_help_lists_only_remaining_commands(bot):
    update, context = _make_update_context()
    await bot._cmd_help(update, context)
    text = update.message.reply_text.await_args.args[0]
    for cmd in ("/start", "/help"):
        assert cmd in text
    for removed in ("/report", "/stock", "/portfolio", "/buy", "/sell",
                    "/history", "/watchlist", "/stoploss", "/performance"):
        assert removed not in text


# ----------------------------------------------------------------------
# 핸들러 등록: start/help/commands + /명령어 MessageHandler
# ----------------------------------------------------------------------
def test_build_app_registers_only_start_help(bot):
    from telegram.ext import CommandHandler, MessageHandler
    app = bot.build_app()
    handlers = [h for group in app.handlers.values() for h in group]
    commands = {
        c for h in handlers if isinstance(h, CommandHandler) for c in h.commands
    }
    assert commands == {"start", "help", "commands"}
    assert sum(isinstance(h, MessageHandler) for h in handlers) == 1


# ----------------------------------------------------------------------
# IPv4 transport: 일반 요청과 polling(get_updates) 요청 모두 적용
# ----------------------------------------------------------------------
def _local_address(req):
    # HTTPXRequest → httpx.AsyncClient → AsyncHTTPTransport → httpcore pool
    return req._client._transport._pool._local_address


def test_ipv4_transport_applied_to_request_and_get_updates(bot):
    app = bot.build_app()
    assert _local_address(app.bot._request[1]) == "0.0.0.0"  # 일반 요청
    assert _local_address(app.bot._request[0]) == "0.0.0.0"  # get_updates


# ----------------------------------------------------------------------
# 에러 알림 발송
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_send_error_alert_sends_to_error_chat(bot):
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock()
    with patch("telegram.Bot", return_value=fake_bot) as bot_cls:
        await bot.send_error_alert("boom", "backup")
    assert bot_cls.call_args.kwargs.get("request") is not None  # IPv4 request
    fake_bot.send_message.assert_awaited_once()
    kwargs = fake_bot.send_message.await_args.kwargs
    assert kwargs["chat_id"] == "888"
    assert "boom" in kwargs["text"] and "backup" in kwargs["text"]


@pytest.mark.asyncio
async def test_send_error_alert_silent_without_token(bot):
    bot.cfg = MagicMock(BOT_TOKEN="", ERROR_CHAT_ID="888", CHAT_ID="999")
    with patch("telegram.Bot") as bot_cls:
        await bot.send_error_alert("boom")
    bot_cls.assert_not_called()


@pytest.mark.asyncio
async def test_send_error_alert_swallows_send_failure(bot):
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock(side_effect=RuntimeError("net down"))
    with patch("telegram.Bot", return_value=fake_bot):
        await bot.send_error_alert("boom")  # 예외가 새면 안 됨



@pytest.mark.asyncio
async def test_send_message_sends_to_chat_id_with_ipv4(bot):
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock()
    with patch("telegram.Bot", return_value=fake_bot) as bot_cls:
        ok = await bot.send_message("line1\nline2")
    assert ok is True
    assert bot_cls.call_args.kwargs.get("request") is not None
    kwargs = fake_bot.send_message.await_args.kwargs
    assert kwargs["chat_id"] == "999" and kwargs["text"] == "line1\nline2"


@pytest.mark.asyncio
async def test_send_message_returns_false_on_failure(bot):
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock(side_effect=RuntimeError("net down"))
    with patch("telegram.Bot", return_value=fake_bot):
        assert await bot.send_message("x") is False

if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
