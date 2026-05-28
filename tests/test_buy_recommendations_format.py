"""포맷터: TOP10 표시 + 매수 추천 섹션 테스트."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.formatter import MessageFormatter  # noqa: E402


@pytest.fixture
def fmt() -> MessageFormatter:
    return MessageFormatter()


def _stock(**kw) -> dict:
    base = {
        "stock_code": "005930", "stock_name": "삼성전자",
        "total_score": 60, "signal_label": "⭐ 보유",
        "current_price": 70000, "per": 12.0, "pbr": 1.1, "roe": 8.5,
        "fair_value_low": 80000, "fair_value_high": 100000,
        "fair_value_gap": -10.0,
        "momentum_score": 12, "week52_position": 45,
        # Trend Score 시스템 기본값 (필요 시 테스트가 override)
        "trend_score": 0, "breadth_score": 0, "return_60d": 0.0,
        "duration_score": 0, "duration_days": 0,
        "volume_score": 0, "volume_ratio": 1.0,
    }
    base.update(kw)
    return base


# -------------------------------------------------------------------
# _format_stock_entry — 매수상태 라인은 TOP10에서 미출력 (추천 섹션 전용)
# -------------------------------------------------------------------
def test_format_top_omits_buy_state_line_even_when_buy(fmt):
    s = _stock(buy_state="buy", buy_state_label="🟢 BUY", buy_score=65.05)
    out = fmt._format_stock_entry("1️⃣", s, {}, current_rank=1, prev_map={})
    assert "매수상태:" not in out


def test_format_top_omits_buy_state_line_even_when_avoid(fmt):
    s = _stock(
        buy_state="avoid", buy_state_label="🔴 AVOID",
        buy_score=20.0, buy_state_reason="52주 고점",
    )
    out = fmt._format_stock_entry("1️⃣", s, {}, current_rank=1, prev_map={})
    assert "매수상태:" not in out


def test_format_top_no_buy_state_field_skipped(fmt):
    """buy_state 필드 없어도 매수상태 라인 미출력."""
    s = _stock()
    out = fmt._format_stock_entry("1️⃣", s, {}, current_rank=1, prev_map={})
    assert "매수상태:" not in out


# -------------------------------------------------------------------
# format_buy_recommendations
# -------------------------------------------------------------------
def test_format_buy_recommendations_lists_only_trend_80_plus(fmt):
    """Trend Score 80+만 BUY 섹션에 포함, AVOID는 buy_state 그대로."""
    top = [
        _stock(stock_code="A", trend_score=85, buy_state="buy"),
        _stock(stock_code="B", trend_score=20, buy_state="avoid",
               buy_state_reason="고평가"),
        _stock(stock_code="C", trend_score=82, buy_state="buy"),
    ]
    out = fmt.format_buy_recommendations(top)
    assert "🎯 매수 가능 (Trend Score 80+)" in out
    assert "1. " in out
    assert "2. " in out
    assert "🔴 매수 회피" in out
    assert "고평가" in out


def test_format_buy_recommendations_sorts_by_trend(fmt):
    """Trend 80+ 후보들을 trend_score 내림차순 정렬."""
    top = [
        _stock(stock_code="A", stock_name="에이", trend_score=80),
        _stock(stock_code="B", stock_name="비", trend_score=95),
        _stock(stock_code="C", stock_name="씨", trend_score=88),
    ]
    out = fmt.format_buy_recommendations(top)
    pos_b = out.find("비")
    pos_c = out.find("씨")
    pos_a = out.find("에이")
    assert pos_b < pos_c < pos_a


def test_format_buy_recommendations_empty_state(fmt):
    """Trend 80+ 0개면 안내 메시지."""
    top = [
        _stock(stock_code="A", trend_score=40,
               buy_state="avoid", buy_state_reason="매도 신호"),
        _stock(stock_code="B", trend_score=10,
               buy_state="avoid", buy_state_reason="고평가"),
    ]
    out = fmt.format_buy_recommendations(top)
    assert "Trend 80+ 종목 없음" in out
    assert "🔴 매수 회피" in out


def test_format_avoid_section_with_reasons(fmt):
    top = [
        _stock(stock_code="A", stock_name="에이", buy_state="avoid",
               buy_state_reason="매도 신호"),
        _stock(stock_code="B", stock_name="비", buy_state="avoid",
               buy_state_reason="가치 함정"),
        _stock(stock_code="C", stock_name="씨", buy_state="avoid",
               buy_state_reason="52주 고점"),
    ]
    out = fmt.format_buy_recommendations(top)
    assert "에이 (A): 매도 신호" in out
    assert "비 (B): 가치 함정" in out
    assert "씨 (C): 52주 고점" in out


def test_daily_report_includes_buy_recommendations(fmt):
    """format_daily_report 통합 — buy_state 있으면 추천 섹션 포함."""
    top_10 = [
        _stock(stock_code="A", stock_name="에이", trend_score=85,
               buy_state="buy", buy_state_label="🟢 BUY"),
        _stock(stock_code="B", stock_name="비", trend_score=10,
               buy_state="avoid", buy_state_label="🔴 AVOID",
               buy_state_reason="고평가"),
    ]
    msgs = fmt.format_daily_report(
        top_10=top_10, warnings=[],
        stats={"total_analyzed": 245, "after_filter": 200},
    )
    full = "\n".join(msgs)
    assert "🎯 매수 가능 (Trend Score 80+)" in full
    assert "🔴 매수 회피" in full
    assert "고평가" in full


def test_daily_report_skips_buy_section_when_no_buy_state(fmt):
    """기존 호환: top_10에 buy_state 필드 없으면 섹션 미출력."""
    top_10 = [_stock(stock_code="A", stock_name="에이")]
    msgs = fmt.format_daily_report(
        top_10=top_10, warnings=[],
        stats={"total_analyzed": 245, "after_filter": 200},
    )
    full = "\n".join(msgs)
    assert "🎯 매수 가능" not in full
