"""trend_scorer 단위 테스트.

chart_data 규약: 최신→과거(newest-first).
chart_data[0] = 오늘, chart_data[-1] = 가장 오래된 일봉.
"""

import os
import sys

sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)

from analysis.trend_scorer import (
    calc_breadth_score,
    calc_duration_score,
    calc_trend_score,
    calc_volume_score,
)


def _flat_chart(days: int, close: int = 10000, volume: int = 100000) -> list[dict]:
    """평탄한 차트 — 종가/거래량 모두 동일."""
    return [{"date": f"d{i}", "close": close, "volume": volume}
            for i in range(days)]


def _linear_chart(
    days: int,
    end_close: int,
    start_close: int,
    volume: int = 100000,
) -> list[dict]:
    """선형 변화 차트 — 최신-first 기준 chart[0]=end_close, chart[-1]=start_close."""
    if days <= 1:
        return [{"date": "d0", "close": end_close, "volume": volume}]
    step = (end_close - start_close) / (days - 1)
    # chart[i] = end_close - step * i (i=0..days-1)
    return [
        {
            "date": f"d{i}",
            "close": int(round(end_close - step * i)),
            "volume": volume,
        }
        for i in range(days)
    ]


# ================================================================
# 폭 (breadth) — 60일 수익률
# ================================================================
def test_breadth_score_30pct_full_marks():
    """60일 수익률 30% 이상 → 40점."""
    chart = _linear_chart(60, end_close=13000, start_close=10000)
    score, ret = calc_breadth_score(chart, current_price=13000)
    assert score == 40
    assert ret >= 30


def test_breadth_score_negative_zero():
    """60일 수익률 음수(하락) → 0점."""
    chart = _linear_chart(60, end_close=8000, start_close=10000)
    score, ret = calc_breadth_score(chart, current_price=8000)
    assert score == 0
    assert ret < 0


def test_breadth_score_intermediate_tiers():
    """수익률 7% → 10점, 12% → 20점, 22% → 30점."""
    chart_7 = _linear_chart(60, end_close=10700, start_close=10000)
    score, _ = calc_breadth_score(chart_7, current_price=10700)
    assert score == 10

    chart_12 = _linear_chart(60, end_close=11200, start_close=10000)
    score, _ = calc_breadth_score(chart_12, current_price=11200)
    assert score == 20

    chart_22 = _linear_chart(60, end_close=12200, start_close=10000)
    score, _ = calc_breadth_score(chart_22, current_price=12200)
    assert score == 30


def test_breadth_score_insufficient_data():
    """60일 미만 → 0점."""
    chart = _flat_chart(30)
    score, ret = calc_breadth_score(chart, current_price=10000)
    assert score == 0
    assert ret == 0.0


# ================================================================
# 기간 (duration) — 정배열 지속 일수
# ================================================================
def test_duration_score_30days_alignment():
    """120일 차트, 마지막 30일+ 동안 상승 추세 → 30일 이상 정배열 → 40점.

    상승 추세에서 MA5 > MA20 > MA60이 자연 성립.
    """
    # 120일 차트: 처음(가장 과거) 60일은 8000원, 이후 60일은 8000→14000으로 상승.
    # 최신-first 변환: chart[0]=14000 (오늘), chart[59]=8000 (60일 전), ...
    days_total = 120
    chart = []
    for i in range(days_total):
        # i = 오늘로부터 i일 전
        if i >= 60:
            close = 8000  # 60일 전~ 그 이전: 평탄 8000
        else:
            # 60일 전 ~ 오늘: 8000 → 14000 선형 상승
            # 오늘 = i=0 → 14000, 60일전 = i=60 → 8000
            close = int(round(8000 + (14000 - 8000) * (60 - i) / 60))
        chart.append({"date": f"d{i}", "close": close, "volume": 100000})
    score, days = calc_duration_score(chart)
    assert score == 40
    assert days >= 30


def test_duration_score_no_alignment_flat():
    """평탄한 차트는 MA5==MA20==MA60 → 정배열 아님 → 0점."""
    chart = _flat_chart(60)
    score, days = calc_duration_score(chart)
    assert score == 0
    assert days == 0


def test_duration_score_60day_chart_max_1day():
    """60일 짜리 차트는 최대 duration=1 → 강한 상승이라도 10점 미만 = 0점."""
    chart = _linear_chart(60, end_close=14000, start_close=8000)
    score, days = calc_duration_score(chart)
    # 최대 1일밖에 못 잼 → 5일 미만이므로 0점
    assert days <= 1
    assert score == 0


# ================================================================
# 거래량 (volume) — 5d/20d 비율
# ================================================================
def test_volume_score_2x_full_marks():
    """5일 평균이 20일 평균의 2배 → 20점."""
    # 최신 5일: 200000, 그 다음 15일: 100000.
    # 5d 평균 = 200000, 20d 평균 = (5*200000 + 15*100000)/20 = 125000.
    # ratio = 1.6 → 20점.
    chart = [{"date": f"d{i}", "close": 10000,
              "volume": 200000 if i < 5 else 100000}
             for i in range(20)]
    score, ratio = calc_volume_score(chart)
    assert score == 20
    assert ratio >= 1.5


def test_volume_score_decline_zero():
    """5일 거래량이 20일 평균보다 낮음 → 0점."""
    # 최신 5일: 50000, 다음 15일: 150000.
    # 5d=50000, 20d=(5*50000+15*150000)/20=125000. ratio=0.4 → 0점.
    chart = [{"date": f"d{i}", "close": 10000,
              "volume": 50000 if i < 5 else 150000}
             for i in range(20)]
    score, ratio = calc_volume_score(chart)
    assert score == 0
    assert ratio < 1.0


def test_volume_score_intermediate_tiers():
    """ratio 1.0~1.2 → 10점, 1.2~1.5 → 15점."""
    # 1.0 < ratio < 1.2: 최신 5일 110k, 나머지 15일 100k → 5d=110k, 20d=102.5k, ratio≈1.073
    chart_a = [{"date": f"d{i}", "close": 10000,
                "volume": 110000 if i < 5 else 100000}
               for i in range(20)]
    score, _ = calc_volume_score(chart_a)
    assert score == 10

    # 1.2 < ratio < 1.5: 최신 5일 150k, 나머지 15일 100k → 5d=150k, 20d=112.5k, ratio≈1.333
    chart_b = [{"date": f"d{i}", "close": 10000,
                "volume": 150000 if i < 5 else 100000}
               for i in range(20)]
    score, _ = calc_volume_score(chart_b)
    assert score == 15


# ================================================================
# 종합 trend_score
# ================================================================
def test_trend_score_full_100():
    """60일 상승 + 30일+ 정배열 + 거래량 1.5배 → 100점.

    Realistic full-marks chart: 120일 단조 상승 + 최근 5일 거래량 급증.
    """
    days_total = 120
    chart = []
    for i in range(days_total):
        if i >= 60:
            close = 8000
        else:
            close = int(round(8000 + (14000 - 8000) * (60 - i) / 60))
        # 최근 5일 거래량 2배
        volume = 200000 if i < 5 else 100000
        chart.append({"date": f"d{i}", "close": close, "volume": volume})

    result = calc_trend_score(chart, current_price=14000)
    assert result["breadth_score"] == 40
    assert result["duration_score"] == 40
    assert result["volume_score"] == 20
    assert result["trend_score"] == 100


def test_trend_score_zero_declining():
    """하락 추세 + 거래량 위축 → 0점.

    평탄 차트는 volume ratio == 1.0이라 10점이 나오므로,
    완전 0점을 보려면 거래량도 명확히 감소시켜야 한다.
    """
    chart = []
    for i in range(120):
        # 하락 추세: 오늘 8000 → 120일전 12000 (점진 하락)
        close = int(round(8000 + (12000 - 8000) * i / 119))
        # 거래량 위축: 최근 5일 60k, 이전 70k
        volume = 60000 if i < 5 else 70000
        chart.append({"date": f"d{i}", "close": close, "volume": volume})
    result = calc_trend_score(chart, current_price=8000)
    assert result["trend_score"] == 0
    assert result["breadth_score"] == 0
    assert result["duration_score"] == 0
    assert result["volume_score"] == 0
