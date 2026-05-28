"""Trend Score 모듈 (시스템 정체성: 추세 추종).

100점 = 폭 40 + 기간 40 + 거래량 20

- 폭 (breadth)   : 60일 수익률 — 얼마나 멀리 갔나
- 기간 (duration): 5일 MA > 20일 MA > 60일 MA 정배열 지속 일수
- 거래량 (volume): 5일 평균 / 20일 평균 비율 — 추세 신뢰성

차트 데이터 규약:
  KIS API 응답은 최신→과거 순(newest-first). chart_data[0] = 오늘,
  chart_data[-1] = 가장 오래된 일봉. 모든 계산은 이 규약 전제.

  duration이 의미 있게 동작하려면 chart_data 길이 > 60일. 60일짜리는
  오늘의 정배열 여부(0 또는 1일)만 측정 가능. main.py에서 fetch를
  120일로 늘려야 30일 이상의 지속 일수가 의미를 갖는다.
"""

from __future__ import annotations

from typing import Any


def calc_breadth_score(
    chart_data: list[dict[str, Any]],
    current_price: float,
) -> tuple[int, float]:
    """폭 (60일 수익률) 점수. 40점 만점.

    chart_data: 최신-first, 일봉. 60일 미만이면 (0, 0.0).
    Returns: (score, return_pct)
    """
    if not chart_data or len(chart_data) < 60 or current_price <= 0:
        return 0, 0.0

    # 60거래일 전 종가: 최신-first 기준 가장 오래된 60번째.
    # 정확히 60개일 때 index 59, 더 많으면 마찬가지로 index 59.
    price_60d_ago = chart_data[59].get("close", 0)
    if price_60d_ago <= 0:
        return 0, 0.0

    return_pct = (current_price - price_60d_ago) / price_60d_ago * 100

    if return_pct >= 30:
        return 40, return_pct
    if return_pct >= 20:
        return 30, return_pct
    if return_pct >= 10:
        return 20, return_pct
    if return_pct >= 5:
        return 10, return_pct
    return 0, return_pct


def calc_duration_score(
    chart_data: list[dict[str, Any]],
) -> tuple[int, int]:
    """기간 (정배열 지속 일수) 점수. 40점 만점.

    정배열 = 5일 MA > 20일 MA > 60일 MA. 오늘부터 과거로 거슬러
    내려가며 정배열 만족 일수를 센다. 첫 번째 깨지는 날 즉시 중단.

    chart_data: 최신-first, 일봉. 길이가 60이면 최대 duration=1.
    chart_data 길이 ≥ 60+K 일 때 최대 duration = K+1.

    Returns: (score, duration_days)
    """
    if not chart_data or len(chart_data) < 60:
        return 0, 0

    duration = 0
    # i = "오늘로부터 i일 전". chart_data[i:i+60]이 i일 전 시점의
    # 직전 60일 윈도우 (i일 종가 포함, 그 직전 59일 + i일 = 60일).
    max_i = len(chart_data) - 60
    for i in range(0, max_i + 1):
        window_60 = chart_data[i:i + 60]
        closes_60 = [c.get("close", 0) for c in window_60]
        if any(x <= 0 for x in closes_60):
            break
        ma5 = sum(closes_60[:5]) / 5
        ma20 = sum(closes_60[:20]) / 20
        ma60 = sum(closes_60) / 60
        if ma5 > ma20 > ma60:
            duration += 1
        else:
            break

    if duration >= 30:
        return 40, duration
    if duration >= 20:
        return 30, duration
    if duration >= 10:
        return 20, duration
    if duration >= 5:
        return 10, duration
    return 0, duration


def calc_volume_score(
    chart_data: list[dict[str, Any]],
) -> tuple[int, float]:
    """거래량 (5d 평균 / 20d 평균 비율) 점수. 20점 만점.

    chart_data: 최신-first, 일봉. 20일 미만이면 (0, 0.0).
    Returns: (score, ratio)
    """
    if not chart_data or len(chart_data) < 20:
        return 0, 0.0

    vols_5 = [c.get("volume", 0) for c in chart_data[:5]]
    vols_20 = [c.get("volume", 0) for c in chart_data[:20]]
    if any(v <= 0 for v in vols_20):
        return 0, 0.0

    vol_5d = sum(vols_5) / 5
    vol_20d = sum(vols_20) / 20
    if vol_20d <= 0:
        return 0, 0.0

    ratio = vol_5d / vol_20d

    if ratio >= 1.5:
        return 20, ratio
    if ratio >= 1.2:
        return 15, ratio
    if ratio >= 1.0:
        return 10, ratio
    return 0, ratio


def calc_trend_score(
    chart_data: list[dict[str, Any]],
    current_price: float,
) -> dict[str, Any]:
    """종합 Trend Score 계산.

    Args:
        chart_data: 최신-first 일봉 리스트
        current_price: 현재가

    Returns:
        dict: {
            trend_score: 0-100,
            breadth_score: 0-40, return_60d: float,
            duration_score: 0-40, duration_days: int,
            volume_score: 0-20, volume_ratio: float,
        }
    """
    breadth, ret_pct = calc_breadth_score(chart_data, current_price)
    duration, days = calc_duration_score(chart_data)
    volume, ratio = calc_volume_score(chart_data)

    return {
        "trend_score": breadth + duration + volume,
        "breadth_score": breadth,
        "return_60d": round(ret_pct, 2),
        "duration_score": duration,
        "duration_days": days,
        "volume_score": volume,
        "volume_ratio": round(ratio, 2),
    }
