"""forward_per/forward_eps 영속화 회귀 테스트 (P3-3).

문제: stock_scores/daily_report_log 테이블에 forward_per/forward_eps 컬럼이
없어 /stock 상세 화면이 항상 trailing PER만 표시했다. scorer는 정상적으로
forward_per을 계산해 in-memory dict에 담아 일일 TOP10 메시지에는 전달하지만,
DB 라운드트립을 거치는 상세 화면 경로에서는 손실됐다.

본 테스트는 save→read 라운드트립이 forward_per/forward_eps을 보존하는지 검증.
"""

import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database.models import Database


@pytest.fixture
def db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        yield Database(path)
    finally:
        if os.path.exists(path):
            os.unlink(path)


def test_stock_scores_persists_forward_per(db):
    """save_stock_scores → get_stock_score에 forward_per/forward_eps 보존."""
    db.save_stock_scores("2026-05-26", [
        {
            "stock_code": "005930", "stock_name": "삼성전자",
            "total_score": 57, "value_score": 7,
            "signal": "hold", "current_price": 299000,
            "per": 45.55, "pbr": 4.67,
            "forward_per": 20.76, "forward_eps": 14403,
        },
    ])
    row = db.get_stock_score("005930", "2026-05-26")
    assert row is not None
    assert row["forward_per"] == pytest.approx(20.76)
    assert row["forward_eps"] == 14403


def test_stock_scores_defaults_to_zero(db):
    """forward_per 미전달 시 0으로 저장 (기존 호출자 호환)."""
    db.save_stock_scores("2026-05-26", [
        {"stock_code": "005930", "stock_name": "삼성전자",
         "total_score": 50, "signal": "hold"},
    ])
    row = db.get_stock_score("005930", "2026-05-26")
    assert row["forward_per"] == 0
    assert row["forward_eps"] == 0


def test_daily_report_log_persists_forward_per(db):
    """save_daily_report_log → get_latest_report_log_for_stock 보존."""
    db.save_daily_report_log("2026-05-26", [
        {
            "stock_code": "005930", "stock_name": "삼성전자", "rank": 1,
            "total_score": 57, "signal": "hold", "current_price": 299000,
            "per": 45.55, "pbr": 4.67,
            "forward_per": 20.76, "forward_eps": 14403,
        },
    ])
    row = db.get_latest_report_log_for_stock("005930")
    assert row is not None
    assert row["forward_per"] == pytest.approx(20.76)
    assert row["forward_eps"] == 14403
