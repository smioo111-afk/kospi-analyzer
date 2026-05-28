"""Trend Score 기반 신호 판정 + TOP N 선별 회귀 테스트.

시스템 정체성 전환(저평가 발굴 → 추세 추종) 후 신호 로직이
trend_score만으로 결정되는지, TOP 10 정렬 키가 trend_score인지
확인한다.
"""

import os
import sys

sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)

from analysis.signals import Signal, SignalGenerator


def _stock(trend: int, **kw) -> dict:
    base = {
        "stock_code": kw.get("code", "TEST"),
        "stock_name": kw.get("name", "테스트"),
        "trend_score": trend,
        # 5축은 무관하게 임의 값 (영향 X)
        "total_score": 50, "value_score": 10, "financial_score": 10,
        "growth_score": 10, "momentum_score": 10, "quality_score": 10,
        "market_cap": 1_000_000_000_000,
        "trading_value": 10_000_000_000,
        "current_price": 50_000,
    }
    base.update(kw)
    return base


# ================================================================
# Trend Score 임계값별 신호
# ================================================================
def test_trend_signal_strong_buy_at_80():
    gen = SignalGenerator()
    res = gen.determine_signal(_stock(trend=80))
    assert res["signal"] == Signal.STRONG_BUY


def test_trend_signal_strong_buy_at_95():
    gen = SignalGenerator()
    res = gen.determine_signal(_stock(trend=95))
    assert res["signal"] == Signal.STRONG_BUY


def test_trend_signal_buy_at_65():
    gen = SignalGenerator()
    res = gen.determine_signal(_stock(trend=65))
    assert res["signal"] == Signal.BUY


def test_trend_signal_buy_at_79():
    gen = SignalGenerator()
    res = gen.determine_signal(_stock(trend=79))
    assert res["signal"] == Signal.BUY


def test_trend_signal_hold_at_50():
    gen = SignalGenerator()
    res = gen.determine_signal(_stock(trend=50))
    assert res["signal"] == Signal.HOLD


def test_trend_signal_hold_at_64():
    gen = SignalGenerator()
    res = gen.determine_signal(_stock(trend=64))
    assert res["signal"] == Signal.HOLD


def test_trend_signal_sell_below_50():
    gen = SignalGenerator()
    res = gen.determine_signal(_stock(trend=49))
    assert res["signal"] == Signal.SELL
    res = gen.determine_signal(_stock(trend=0))
    assert res["signal"] == Signal.SELL


def test_trend_signal_sell_overrides_when_stoploss_hit():
    """손절 도달은 trend_score 무관 SELL."""
    gen = SignalGenerator()
    res = gen.determine_signal(_stock(trend=95), stoploss_hit=True)
    assert res["signal"] == Signal.SELL
    assert "손절" in res["reason"]


# ================================================================
# TOP N 정렬 키
# ================================================================
def test_top_n_orders_by_trend_score_not_total_score():
    """Trend 내림차순 정렬. 5축 total 높아도 Trend 낮으면 후순위."""
    gen = SignalGenerator()
    signals = [
        # 5축 90/Trend 30 — 가치 함정
        _stock(trend=30, total_score=90, code="VAL_TRAP",
               name="가치함정", signal=Signal.HOLD),
        # 5축 50/Trend 85 — 추세 강세
        _stock(trend=85, total_score=50, code="TREND_STRONG",
               name="추세강", signal=Signal.STRONG_BUY),
        # 5축 70/Trend 60 — 중간
        _stock(trend=60, total_score=70, code="MID",
               name="중간", signal=Signal.HOLD),
    ]
    top = gen.select_top_n(signals, n=3)
    assert [s["stock_code"] for s in top] == ["TREND_STRONG", "MID", "VAL_TRAP"]


def test_top_n_excludes_sell_signals():
    gen = SignalGenerator()
    signals = [
        _stock(trend=85, code="A", signal=Signal.STRONG_BUY),
        _stock(trend=30, code="B", signal=Signal.SELL),
        _stock(trend=70, code="C", signal=Signal.BUY),
    ]
    top = gen.select_top_n(signals, n=10)
    codes = [s["stock_code"] for s in top]
    assert "B" not in codes
    assert codes == ["A", "C"]
