"""collectors/us_snapshot.py 테스트.

KIS 응답: tests/fixtures/kis_us/ (2026-12-08 10:1x KST 모의투자 서버 실응답,
미국 거래일 2026-12-07). FRED 응답: tests/fixtures/fred/ (같은 시각, 최신
관측일 2026-12-04). 네트워크 없음.
"""

from __future__ import annotations

import copy
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collectors import us_snapshot as us  # noqa: E402
from collectors.kis_api import KISAPIError  # noqa: E402
from collectors.market_snapshot import KST, R_ERROR, R_NO_DATA, R_NO_KEY  # noqa: E402
from database.models import Database  # noqa: E402

FIX = ROOT / "tests" / "fixtures"


def _kis(name: str) -> dict:
    return json.loads((FIX / "kis_us" / f"{name}.json").read_text())["body"]


def _fred(sid: str) -> dict:
    return json.loads((FIX / "fred" / f"{sid}.json").read_text())["body"]


EMPTY_DAILY = _kis("us_daily_SPY_NAS")       # 거래소 오지정 실응답 (output2 빈 배열)


def _base_responses() -> dict:
    r = {}
    for name, code in us.INDICES:
        r[("FHKST03030100", code)] = _kis(f"us_idx_{code.strip('.')}")
    for sym, _first in us.SYMBOLS:
        for ex in us.EXCHANGES:       # 실제로 받아 둔 거래소 응답만 (빈 응답 포함)
            if (FIX / "kis_us" / f"us_daily_{sym}_{ex}.json").exists():
                r[("HHDFS76240000", ex, sym)] = _kis(f"us_daily_{sym}_{ex}")
    return r


class FakeKIS:
    def __init__(self, overrides=None, missing=()):
        self.responses = _base_responses()
        self.responses.update(overrides or {})
        for k in missing:
            self.responses.pop(k, None)
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return None

    async def arequest(self, path, tr_id, params):
        if tr_id == "HHDFS76240000":
            key = (tr_id, params["EXCD"], params["SYMB"])
        else:
            key = (tr_id, params["FID_INPUT_ISCD"])
        self.calls.append(key)
        if key in self.responses:
            return copy.deepcopy(self.responses[key])
        if tr_id == "HHDFS76240000":
            return copy.deepcopy(EMPTY_DAILY)    # 실제 서버처럼 빈 응답
        raise KISAPIError(f"fake: {key} 실패")


def _collector(db, kis=None, fred=None, kis_key="k", fred_key="f"):
    kis = kis or FakeKIS()
    calls = []

    async def fred_fetch(sid, limit):
        calls.append(sid)
        if fred is not None:
            return fred(sid, limit)
        return copy.deepcopy(_fred(sid))

    async def no_sleep(_s):
        return None

    c = us.UsSnapshotCollector(db, kis_factory=lambda: kis, fred_fetch=fred_fetch,
                               kis_key=kis_key, fred_key=fred_key, sleep=no_sleep)
    return c, kis, calls


@pytest.fixture
def db(tmp_path):
    d = Database(str(tmp_path / "t.db"))
    yield d
    d.close()


def _row(db, date, metric, source):
    r = db.get_market_daily(date, metric, source)
    return dict(r) if r else None


T_0700 = datetime(2026, 12, 8, 7, 0, tzinfo=KST)     # 화요일 → 직전 미국 영업일 12/07


# ----------------------------------------------------------------------
# 파싱
# ----------------------------------------------------------------------
def test_parse_us_index():
    assert us.parse_us_index(_kis("us_idx_SPX")) == ("20261207", 7222.54, -1.02)
    assert us.parse_us_index(_kis("us_idx_DJI")) == ("20261207", 50420.61, -0.67)


def test_parse_us_index_chg_needs_matching_output1():
    b = _kis("us_idx_SPX")
    b["output1"]["ovrs_nmix_prpr"] = "1.00"          # 최신 행과 다른 시점이면 등락률 버림
    assert us.parse_us_index(b) == ("20261207", 7222.54, None)


def test_parse_us_daily_stock_and_etf():
    assert us.parse_us_daily(_kis("us_daily_NVDA_NAS")) == ("20261207", 130.87, -5.72)
    assert us.parse_us_daily(_kis("us_daily_XLRE_AMS")) == ("20261207", 44.19, -0.38)
    assert us.parse_us_daily(EMPTY_DAILY) is None


def test_parse_us_daily_drops_rows_after_ref_date():
    """2026-12-08 11:02 KST 실응답: 20261208(야간 세션) 행이 맨 앞에 섞여 있다."""
    nvda = _kis("us_daily_NVDA_NAS_overnight")
    assert nvda["output2"][0]["xymd"] == "20261208"
    assert us.parse_us_daily(nvda) == ("20261208", 131.49, 0.47)      # 기준일 없으면 최신
    assert us.parse_us_daily(nvda, "20261207") == ("20261207", 130.87, -5.72)
    assert us.parse_us_daily(_kis("us_daily_TSM_NYS_overnight"), "20261207") == \
        ("20261207", 340.8, -4.91)
    assert us.parse_us_daily(_kis("us_daily_SPY_AMS_overnight"), "20261207") == \
        ("20261207", 721.14, -0.95)
    # 기준일 행이 없으면 기준일 이전 최신 행, 기준일 이하 행이 없으면 빈 결과
    assert us.parse_us_daily(nvda, "20261205")[0] == "20261204"
    assert us.parse_us_daily(nvda, "20000101") == ("", None, None)


@pytest.mark.asyncio
async def test_run_after_overnight_session_stores_only_ref_date_rows(db):
    """KST 11:00 이후 실행: 종목·ETF는 지수 기준일(12-07) 행만 저장, 12-08 행 없음."""
    overrides = {("HHDFS76240000", ex, sym): _kis(f"us_daily_{sym}_{ex}_overnight")
                 for sym, ex in (("NVDA", "NAS"), ("TSM", "NYS"), ("SPY", "AMS"))}
    c, _kis_fake, _ = _collector(db, kis=FakeKIS(overrides))
    rep = await c.run(now=datetime(2026, 12, 8, 11, 0, tzinfo=KST))
    assert rep.ref_date == "20261207" and not rep.holiday
    for m, v in (("us_nvda_close", 130.87), ("us_nvda_chg_pct", -5.72),
                 ("us_tsm_close", 340.8), ("us_spy_close", 721.14)):
        assert _row(db, "2026-12-07", m, "KIS")["value"] == v
    assert db.list_market_daily("2026-12-08") == []
    assert "NVDA" not in rep.date_mismatch and "SPY" not in rep.date_mismatch


@pytest.mark.asyncio
async def test_symbol_with_only_later_rows_is_null(db):
    b = _kis("us_daily_NVDA_NAS_overnight")
    b["output2"] = [r for r in b["output2"] if r["xymd"] > "20261207"]
    c, _k, _ = _collector(db, kis=FakeKIS({("HHDFS76240000", "NAS", "NVDA"): b}))
    rep = await c.run(now=datetime(2026, 12, 8, 11, 0, tzinfo=KST))
    assert rep.failed["us_nvda_close"] == R_NO_DATA
    assert _row(db, "2026-12-07", "us_nvda_close", "KIS")["value"] is None
    assert db.list_market_daily("2026-12-08") == []


def test_parse_fred_dot_is_missing():
    b = _fred("DGS10")
    b["observations"][0]["value"] = "."
    obs = us.parse_fred(b)
    assert obs[0] == ("20261204", None)
    assert obs[1] == ("20261203", 5.08)
    with pytest.raises(ValueError):
        us.parse_fred({"error_code": 400, "error_message": "Bad Request. api_key"})


def test_previous_us_business_day():
    assert us.previous_us_business_day(T_0700) == "20261207"            # 화 → 월
    assert us.previous_us_business_day(
        datetime(2026, 12, 12, 7, 0, tzinfo=KST)) == "20261211"         # 토 → 금
    assert us.previous_us_business_day(
        datetime(2026, 12, 14, 7, 0, tzinfo=KST)) == "20261211"         # 월 → 금


# ----------------------------------------------------------------------
# 실행
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_run_stores_kis_and_fred(db):
    c, kis, _ = _collector(db)
    rep = await c.run(T_0700)
    assert rep.ref_date == "20261207" and not rep.holiday
    assert len(rep.succeeded) == len(us.METRICS) and not rep.failed
    r = _row(db, "2026-12-07", "us_spx_close", "KIS")
    assert r["value"] == 7222.54 and r["tr_code"] == "FHKST03030100/SPX" and r["is_final"] == 1
    assert _row(db, "2026-12-07", "us_nvda_chg_pct", "KIS")["value"] == -5.72
    assert _row(db, "2026-12-07", "us_xlk_close", "KIS")["tr_code"] == "HHDFS76240000/AMS"
    assert _row(db, "2026-12-07", "us_tsm_close", "KIS")["tr_code"] == "HHDFS76240000/NYS"
    assert _row(db, "2026-12-07", "us_hyg_close", "KIS")["value"] == 76.16
    assert _row(db, "2026-12-07", "us_lqd_chg_pct", "KIS")["value"] == -0.03
    # FRED: trade_date = 관측일, 최신 관측치만 잠정
    assert _row(db, "2026-12-04", "fred_dgs10", "FRED")["value"] == 5.01
    assert _row(db, "2026-12-04", "fred_dgs10", "FRED")["is_final"] == 0
    assert _row(db, "2026-12-03", "fred_dgs10", "FRED")["is_final"] == 1
    assert _row(db, "2026-11-30", "fred_usd_broad", "FRED")["value"] == 124.3334
    assert _row(db, "2026-12-07", "fred_dgs10", "FRED") is None     # 실행일·거래일로 바꾸지 않음


@pytest.mark.asyncio
async def test_exchange_fallback_records_final_exchange(db):
    # XLK를 AMS로 받지 못하는 상황 → NAS(빈 응답) → NYS 성공
    kis = FakeKIS(overrides={("HHDFS76240000", "NYS", "XLK"): _kis("us_daily_XLK_AMS")},
                  missing=[("HHDFS76240000", "AMS", "XLK")])
    c, _, _ = _collector(db, kis=kis)
    rep = await c.run(T_0700)
    xlk_calls = [k for k in kis.calls if k[0] == "HHDFS76240000" and k[2] == "XLK"]
    assert [k[1] for k in xlk_calls] == ["AMS", "NAS", "NYS"]
    assert rep.exchanges["XLK"] == "NYS"
    assert _row(db, "2026-12-07", "us_xlk_close", "KIS")["tr_code"] == "HHDFS76240000/NYS"


@pytest.mark.asyncio
async def test_all_exchanges_empty_leaves_null_rows(db):
    kis = FakeKIS(missing=[("HHDFS76240000", "NAS", "CRWV")])
    c, _, _ = _collector(db, kis=kis)
    rep = await c.run(T_0700)
    assert rep.failed["us_crwv_close"] == R_NO_DATA
    r = _row(db, "2026-12-07", "us_crwv_close", "KIS")
    assert r["value"] is None and r["tr_code"] == "HHDFS76240000/NAS"
    assert _row(db, "2026-12-07", "us_nvda_close", "KIS")["value"] == 130.87


@pytest.mark.asyncio
async def test_fred_revision_records_revised_from(db):
    db.upsert_market_daily({
        "trade_date": "2026-12-03", "metric": "fred_hy_oas", "value": 3.40,
        "unit": "%", "source": "FRED", "tr_code": "FRED/BAMLH0A0HYM2",
        "collected_at": "2026-12-05T07:00:00+09:00", "is_final": 0,
        "revised_from": None, "revised_at": None})
    c, _, _ = _collector(db)
    rep = await c.run(T_0700)
    r = _row(db, "2026-12-03", "fred_hy_oas", "FRED")
    assert r["value"] == 3.48 and r["revised_from"] == 3.40
    assert r["revised_at"] == "2026-12-08T07:00:00+09:00" and r["is_final"] == 1
    assert ("20261203", "fred_hy_oas", 3.40, 3.48) in rep.revised
    assert "fred_hy_oas(12-03 3.4→3.48)" in rep.telegram_text()


@pytest.mark.asyncio
async def test_fred_dot_does_not_overwrite_existing_value(db):
    db.upsert_market_daily({
        "trade_date": "2026-12-04", "metric": "fred_dgs10", "value": 5.01,
        "unit": "%", "source": "FRED", "tr_code": "FRED/DGS10",
        "collected_at": "2026-12-07T07:00:00+09:00", "is_final": 0,
        "revised_from": None, "revised_at": None})

    def fred(sid, limit):
        b = _fred(sid)
        if sid == "DGS10":
            b["observations"][0]["value"] = "."
        return b

    c, _, _ = _collector(db, fred=fred)
    rep = await c.run(T_0700)
    assert _row(db, "2026-12-04", "fred_dgs10", "FRED")["value"] == 5.01
    assert rep.fred_latest["fred_dgs10"] == "20261203"       # 값 있는 최신 관측일


@pytest.mark.asyncio
async def test_fred_dot_without_row_stores_null(db):
    def fred(sid, limit):
        b = _fred(sid)
        b["observations"][0]["value"] = "."
        return b

    c, _, _ = _collector(db, fred=fred)
    await c.run(T_0700)
    r = _row(db, "2026-12-04", "fred_ig_oas", "FRED")
    assert r is not None and r["value"] is None


# ----------------------------------------------------------------------
# stale
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_lag_one_is_normal_not_stale(db):
    # 실응답: 관측일 12/04(금), 기준일 12/07(월) → 사이 거래일 12/07 하나 → lag 1
    c, _, _ = _collector(db)
    rep = await c.run(T_0700)
    assert rep.us_dates == ["20261201", "20261202", "20261203", "20261204", "20261207"]
    assert rep.fred_latest["fred_dgs10"] == "20261204" and rep.ref_date == "20261207"
    assert all(v == (1, False) for v in rep.fred_lag().values())
    assert not any(rep.fred_stale().values())
    text = rep.telegram_text()
    assert "fred_dgs10 12-04 / lag 1" in text and "fred_usd_broad 12-04 / lag 1" in text
    assert "FRED stale(lag≥2): 없음" in text


@pytest.mark.asyncio
async def test_lag_counts_trading_days_not_calendar_days(db):
    # 12/03 관측 → (12/03, 12/07] 거래일 12/04, 12/07 = lag 2 (주말 미포함) → stale
    def fred(sid, limit):
        b = _fred(sid)
        if sid == "DGS10":
            b["observations"] = b["observations"][1:]
        return b

    c, _, _ = _collector(db, fred=fred)
    rep = await c.run(T_0700)
    assert rep.fred_lag()["fred_dgs10"] == (2, False)
    assert rep.fred_stale()["fred_dgs10"] is True
    assert rep.fred_stale()["fred_dfii10"] is False
    assert "fred_dgs10 12-03 / lag 2" in rep.telegram_text()
    assert "FRED stale(lag≥2): fred_dgs10" in rep.telegram_text()


@pytest.mark.asyncio
async def test_lag_zero_when_observation_equals_reference(db):
    def fred(sid, limit):
        b = _fred(sid)
        if sid == "DGS10":
            b["observations"].insert(0, {"date": "2026-12-07", "value": "5.00"})
        return b

    c, _, _ = _collector(db, fred=fred)
    rep = await c.run(T_0700)
    assert rep.fred_lag()["fred_dgs10"] == (0, False)
    assert "fred_dgs10 12-07 / lag 0" in rep.telegram_text()


def test_lag_lower_bound_when_observation_older_than_kis_dates():
    rep = us.UsRunReport(run_at=T_0700, ref_date="20261207",
                         us_dates=["20261203", "20261204", "20261207"],
                         fred_latest={"fred_dgs10": "20261120"})
    assert rep.fred_lag()["fred_dgs10"] == (3, True)
    assert rep.fred_stale()["fred_dgs10"] is True
    assert "lag ≥3" in rep.telegram_text()


# ----------------------------------------------------------------------
# 휴장
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_us_holiday_skips_kis_but_collects_fred(db):
    # 12/09 07:00 KST → 직전 미국 영업일 12/08. KIS 최신은 12/07 → 휴장 판정
    c, kis, fred_calls = _collector(db)
    rep = await c.run(datetime(2026, 12, 9, 7, 0, tzinfo=KST))
    assert rep.holiday and rep.ref_date == "20261207" and rep.expected_date == "20261208"
    assert all(k[0] == "FHKST03030100" for k in kis.calls)      # 종목·ETF 호출 없음
    assert db.get_market_daily("2026-12-07", "us_spx_close", "KIS") is None
    assert db.get_market_daily("2026-12-08", "us_spx_close", "KIS") is None
    assert len(fred_calls) == len(us.FRED_SERIES)
    assert _row(db, "2026-12-04", "fred_dgs10", "FRED")["value"] == 5.01
    assert not any(m.startswith("us_") for m in rep.failed)
    assert "휴장 판정" in rep.telegram_text()


# ----------------------------------------------------------------------
# 키 없음 / 실패
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_missing_fred_key_nulls_only_fred(db):
    c, _, fred_calls = _collector(db, fred_key="")
    rep = await c.run(T_0700)
    assert fred_calls == []
    assert {m for m, r in rep.failed.items()} == {m for m, _, _ in us.FRED_SERIES}
    assert all(r == R_NO_KEY for r in rep.failed.values())
    assert _row(db, "2026-12-07", "fred_dgs10", "FRED")["value"] is None   # 기준일 NULL 행
    assert _row(db, "2026-12-07", "us_spx_close", "KIS")["value"] == 7222.54
    assert "lag 판정불가" in rep.telegram_text()


@pytest.mark.asyncio
async def test_fred_retries_twice_then_null(db):
    def boom(sid, limit):
        raise RuntimeError("FRED HTTP 500")

    c, _, calls = _collector(db, fred=boom)
    rep = await c.run(T_0700)
    assert len(calls) == 3 * len(us.FRED_SERIES)
    assert all(rep.failed[m] == R_ERROR for m, _, _ in us.FRED_SERIES)


@pytest.mark.asyncio
async def test_index_failure_reported(db):
    kis = FakeKIS(missing=[("FHKST03030100", "SOX")])
    c, _, _ = _collector(db, kis=kis)
    rep = await c.run(T_0700)
    assert rep.failed["us_sox_close"] == R_ERROR
    assert _row(db, "2026-12-07", "us_sox_close", "KIS")["value"] is None
    assert rep.ref_date == "20261207"                   # 다른 지수로 기준일 결정


@pytest.mark.asyncio
async def test_kis_revision_on_rerun(db):
    db.upsert_market_daily({
        "trade_date": "2026-12-07", "metric": "us_mu_close", "value": 670.0,
        "unit": "USD", "source": "KIS", "tr_code": "HHDFS76240000/NAS",
        "collected_at": "2026-12-08T07:00:00+09:00", "is_final": 1,
        "revised_from": None, "revised_at": None})
    c, _, _ = _collector(db)
    rep = await c.run(datetime(2026, 12, 8, 8, 30, tzinfo=KST))
    r = _row(db, "2026-12-07", "us_mu_close", "KIS")
    assert r["value"] == 678.12 and r["revised_from"] == 670.0
    assert ("20261207", "us_mu_close", 670.0, 678.12) in rep.revised


@pytest.mark.asyncio
async def test_ief_falls_back_from_ams_to_nas(db):
    # 실응답: IEF는 AMS·NYS에서 빈 응답, NAS에서 성공
    c, kis, _ = _collector(db)
    rep = await c.run(T_0700)
    assert [k[1] for k in kis.calls if k[0] == "HHDFS76240000" and k[2] == "IEF"] == ["AMS", "NAS"]
    assert rep.exchanges["IEF"] == "NAS"
    r = _row(db, "2026-12-07", "us_ief_close", "KIS")
    assert r["value"] == 90.97 and r["tr_code"] == "HHDFS76240000/NAS"
    assert _row(db, "2026-12-07", "us_ief_chg_pct", "KIS")["value"] == 0.10
