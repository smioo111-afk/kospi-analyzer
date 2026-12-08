"""collectors/market_snapshot.py 테스트.

KIS 응답은 tests/fixtures/kis/ (2026-12-08 09:2x~10:0x KST, 모의투자 서버
실응답), ECOS는 tests/fixtures/ecos_usdkrw_1530.json을 쓴다. 네트워크 없음.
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

from collectors.kis_api import KISAPIError  # noqa: E402
from collectors import market_snapshot as ms  # noqa: E402
from database.models import Database  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
KST = ms.KST


def _body(name: str) -> dict:
    return json.loads((FIX / "kis" / f"{name}.json").read_text())["body"]


ECOS_BODY = json.loads((FIX / "ecos_usdkrw_1530.json").read_text())["body"]
MASTER = (FIX / "kis" / "fo_idx_code_mts_excerpt.mst").read_bytes()

BASE_RESPONSES = {
    ("FHPUP02120000", "0001"): "idx_daily_kospi",
    ("FHPUP02120000", "1001"): "idx_daily_kosdaq",
    ("FHPUP02120000", "0503"): "idx_daily_vkospi",
    ("FHPUP02100000", "0001"): "idx_price_kospi",
    ("FHPTJ04040000", "KSP"): "inv_mkt_daily_ksp",
    ("FHPTJ04040000", "KSQ"): "inv_mkt_daily_ksq",
    ("FHPTJ04040000", "K2I"): "inv_mkt_daily_fut",
    ("FHMIF10000000", "A01612"): "fut_price_k200",
    ("FHKIF03020100", "A01612"): "fut_daily_k200",
    ("FHKST03030100", "Y0101"): "bond2_Y0101",
    ("FHKST03030100", "Y0106"): "bond2_Y0106",
    ("FHKST03030100", "FX@KRW"): "fx_FX_KRW",
}


class FakeKIS:
    """KISClient.arequest 대역. 키에 없는 요청은 KISAPIError (재시도 소진 후 상태)."""

    def __init__(self, overrides=None, missing=()):
        self.responses = {k: _body(v) for k, v in BASE_RESPONSES.items()}
        self.responses.update(overrides or {})
        for k in missing:
            self.responses.pop(k, None)
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return None

    async def arequest(self, path, tr_id, params):
        iscd = params.get("FID_INPUT_ISCD_1") if tr_id == "FHPTJ04040000" \
            else params.get("FID_INPUT_ISCD")
        self.calls.append((tr_id, iscd))
        if (tr_id, iscd) not in self.responses:
            raise KISAPIError(f"fake: {tr_id}/{iscd} 실패")
        return copy.deepcopy(self.responses[(tr_id, iscd)])


def _collector(db, kis=None, ecos=None, kis_key="k", ecos_key="e", master=MASTER):
    kis = kis or FakeKIS()

    async def ecos_fetch(stat, start, end):
        if ecos is not None:
            return ecos(stat, start, end)
        return copy.deepcopy(ECOS_BODY)

    async def master_loader():
        return master

    async def no_sleep(_s):
        return None

    c = ms.MarketSnapshotCollector(
        db, kis_factory=lambda: kis, master_loader=master_loader,
        ecos_fetch=ecos_fetch, kis_key=kis_key, ecos_key=ecos_key, sleep=no_sleep)
    return c, kis


@pytest.fixture
def db(tmp_path):
    d = Database(str(tmp_path / "t.db"))
    yield d
    d.close()


TODAY_METRICS = {m.name for m in ms.METRICS if m.today}


def _rows(db, date):
    return {r["metric"]: dict(r) for r in db.list_market_daily(date)}


T_1545 = datetime(2026, 12, 8, 15, 45, tzinfo=KST)


# ----------------------------------------------------------------------
# 파싱
# ----------------------------------------------------------------------
def test_parse_index_daily_kospi():
    p = ms.parse_index_daily(_body("idx_daily_kospi"), "kospi")
    assert p["20261207"] == {
        "kospi_close": 5223.94, "kospi_chg_pct": -0.34, "kospi_high": 5341.44,
        "kospi_low": 5128.12, "kospi_tr_pbmn": 15648284.0}
    assert ms.index_dates(_body("idx_daily_kospi"))[:3] == [
        "20261208", "20261207", "20261204"]


def test_parse_breadth_and_investor():
    b = ms.parse_breadth(_body("idx_price_kospi"))
    assert b == {"adv_count": 340.0, "dec_count": 508.0, "unch_count": 48.0,
                 "upper_limit": 0.0, "lower_limit": 0.0}
    inv = ms.parse_investor_daily(_body("inv_mkt_daily_ksp"), "kospi")
    assert inv["20261208"]["investor_frgn_kospi"] == -131412.0
    assert inv["20261208"]["investor_orgn_kospi"] == 108643.0
    assert inv["20261208"]["investor_prsn_kospi"] == -9873.0


def test_parse_ovs_futures_and_ecos():
    assert ms.parse_ovs_daily(_body("bond2_Y0101"))["20261207"] == 3.704
    assert ms.parse_ovs_daily(_body("fx_FX_KRW"))["20261207"] == 1313.6
    assert ms.parse_futures_daily(_body("fut_daily_k200"))["20261207"] == 806.8
    assert ms.parse_ecos(ECOS_BODY)["20261207"] == 1314.4
    assert ms.parse_ecos({"RESULT": {"CODE": "INFO-200", "MESSAGE": "없음"}}) == {}
    with pytest.raises(ValueError):
        ms.parse_ecos({"RESULT": {"CODE": "INFO-100", "MESSAGE": "인증키 오류"}})


def test_parse_futures_master_only_kospi200_regular():
    contracts = ms.parse_futures_master(MASTER)
    assert contracts[0] == ("A01612", "202612")
    assert contracts[1] == ("A01703", "202703")
    assert all(code.startswith("A01") for code, _ in contracts)  # 미니(A05) 제외
    assert [ym for _, ym in contracts] == sorted(ym for _, ym in contracts)


def test_num_blank_and_zero():
    assert ms._num("") is None and ms._num("-") is None
    assert ms._num("0") == 0.0
    assert ms._num("0.0000", zero_is_missing=True) is None


# ----------------------------------------------------------------------
# 실행: 저장 규칙
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_run_stores_every_metric_for_today(db):
    c, _ = _collector(db)
    rep = await c.run(T_1545)
    today = _rows(db, "2026-12-08")
    assert set(today) == TODAY_METRICS                     # 당일 행 생략 없음
    assert "usdkrw_final_0200" not in today                # 야간장 진행 중 → 당일 미저장
    assert all(r["is_final"] == 0 for r in today.values())
    assert today["kospi_close"]["value"] == 5190.95
    assert today["kospi_tr_pbmn"]["unit"] == "백만원"
    assert today["k200f_close"]["tr_code"] == "FHKIF03020100/A01612"
    assert today["frgn_futures_net_all_qty"]["value"] == 643.0
    assert today["frgn_futures_net_all_qty"]["unit"] == "계약"
    assert today["frgn_futures_net_all_amt"]["value"] == 123863.0
    assert today["frgn_futures_net_all_amt"]["unit"] == "백만원"
    assert today["frgn_futures_net_all_amt"]["tr_code"] == "FHPTJ04040000/K2I"
    # ECOS 당일 미게시 → NULL 행 + 실패 집계
    assert today["usdkrw_1530"]["value"] is None
    assert today["usdkrw_1530"]["tr_code"] == "731Y003/0000003"
    assert rep.failed["usdkrw_1530"] == ms.R_NO_DATA
    # 국고채는 당일 행이 아직 없음 (fixture 기준)
    assert today["ktb3y"]["value"] is None
    # 직전 거래일은 확정치
    prev = _rows(db, "2026-12-07")
    assert prev["kospi_close"]["value"] == 5223.94 and prev["kospi_close"]["is_final"] == 1
    assert prev["usdkrw_1530"]["value"] == 1314.4
    assert prev["usdkrw_final_0200"]["value"] == 1313.6     # 두 환율은 별개 metric
    assert prev["usdkrw_final_0200"]["is_final"] == 1       # 처음부터 확정
    assert prev["frgn_futures_net_all_qty"]["value"] == 1606.0
    assert _rows(db, "2026-12-04")["frgn_futures_net_all_amt"]["value"] == 1350442.0
    assert "adv_count" not in prev                          # 이력 없는 항목 재수집 제외
    assert "k200f_close" not in prev                        # 기존 행 없으면 과거 선물은 안 채움
    assert len(rep.succeeded) + len(rep.failed) == len(ms.METRICS)


@pytest.mark.asyncio
async def test_failed_tr_leaves_null_rows_and_continues(db):
    kis = FakeKIS(missing=[("FHPUP02120000", "1001")])
    c, _ = _collector(db, kis=kis)
    rep = await c.run(T_1545)
    today = _rows(db, "2026-12-08")
    for f in ("close", "chg_pct", "high", "low", "tr_pbmn"):
        assert today[f"kosdaq_{f}"]["value"] is None
        assert rep.failed[f"kosdaq_{f}"] == ms.R_ERROR
    vk = ms.parse_index_daily(_body("idx_daily_vkospi"), "vk")["20261208"]["vk_close"]
    assert today["vkospi"]["value"] == vk                   # 다음 항목은 계속 수집
    assert today["kospi_close"]["value"] == 5190.95


@pytest.mark.asyncio
async def test_revision_records_revised_from(db):
    db.upsert_market_daily({
        "trade_date": "2026-12-07", "metric": "kospi_close", "value": 5200.0,
        "unit": "pt", "source": "KIS", "tr_code": "FHPUP02120000/0001",
        "collected_at": "2026-12-07T15:45:00+09:00", "is_final": 0,
        "revised_from": None, "revised_at": None})
    c, _ = _collector(db)
    rep = await c.run(T_1545)
    r = _rows(db, "2026-12-07")["kospi_close"]
    assert r["value"] == 5223.94
    assert r["revised_from"] == 5200.0
    assert r["revised_at"] == "2026-12-08T15:45:00+09:00"
    assert r["is_final"] == 1
    assert ("20261207", "kospi_close", 5200.0, 5223.94) in rep.revised
    assert "revised: kospi_close(12-07 5200→5223.94)" in rep.telegram_text()


@pytest.mark.asyncio
async def test_same_past_value_only_marks_final(db):
    db.upsert_market_daily({
        "trade_date": "2026-12-07", "metric": "vkospi", "value": 50.8,
        "unit": "pt", "source": "KIS", "tr_code": "FHPUP02120000/0503",
        "collected_at": "2026-12-07T15:45:00+09:00", "is_final": 0,
        "revised_from": None, "revised_at": None})
    c, _ = _collector(db)
    rep = await c.run(T_1545)
    r = _rows(db, "2026-12-07")["vkospi"]
    assert r["is_final"] == 1 and r["revised_from"] is None
    assert r["collected_at"] == "2026-12-07T15:45:00+09:00"
    assert not any(m == "vkospi" for _, m, _, _ in rep.revised)


@pytest.mark.asyncio
async def test_null_past_value_is_filled_not_revised(db):
    db.upsert_market_daily({
        "trade_date": "2026-12-07", "metric": "usdkrw_1530", "value": None,
        "unit": "원", "source": "ECOS", "tr_code": "731Y003/0000003",
        "collected_at": "2026-12-07T15:45:00+09:00", "is_final": 0,
        "revised_from": None, "revised_at": None})
    c, _ = _collector(db)
    rep = await c.run(T_1545)
    r = _rows(db, "2026-12-07")["usdkrw_1530"]
    assert r["value"] == 1314.4 and r["revised_from"] is None and r["is_final"] == 1
    assert ("20261207", "usdkrw_1530", 1314.4) in rep.filled


@pytest.mark.asyncio
async def test_failed_rerun_keeps_earlier_today_value(db):
    c, _ = _collector(db)
    await c.run(T_1545)
    kis = FakeKIS(missing=[("FHPUP02120000", "1001")])
    c2, _ = _collector(db, kis=kis)
    rep = await c2.run(datetime(2026, 12, 8, 16, 50, tzinfo=KST))
    r = _rows(db, "2026-12-08")["kosdaq_close"]
    assert r["value"] is not None                     # 15:45 값 유지
    assert rep.failed["kosdaq_close"] == ms.R_ERROR   # 실패는 그대로 보고


# ----------------------------------------------------------------------
# 근월물 교체
# ----------------------------------------------------------------------
def _shift_kospi_dates(dates):
    b = _body("idx_daily_kospi")
    for row, d in zip(b["output2"], dates):
        row["stck_bsop_date"] = d
    return b


@pytest.mark.asyncio
async def test_front_month_on_expiry_day_is_current_contract(db):
    c, kis = _collector(db)
    async with kis:
        assert await c.front_month(kis, "20261210") == "A01612"


@pytest.mark.asyncio
async def test_front_month_rolls_after_expiry(db):
    fut_next = {"output1": {"futs_last_tr_date": "20270311"}}
    daily_next = {"output2": [
        {"stck_bsop_date": "20261211", "futs_prpr": "800.00"},
        {"stck_bsop_date": "20261210", "futs_prpr": "799.00"}]}
    kis = FakeKIS(overrides={
        ("FHPUP02120000", "0001"): _shift_kospi_dates(
            ["20261211", "20261210", "20261209"]),
        ("FHMIF10000000", "A01703"): fut_next,
        ("FHKIF03020100", "A01703"): daily_next,
    })
    # 12/10 근월물(12월물) 값이 이미 저장돼 있다
    db.upsert_market_daily({
        "trade_date": "2026-12-10", "metric": "k200f_close", "value": 810.0,
        "unit": "pt", "source": "KIS", "tr_code": "FHKIF03020100/A01612",
        "collected_at": "2026-12-10T15:45:00+09:00", "is_final": 0,
        "revised_from": None, "revised_at": None})
    c, _ = _collector(db, kis=kis)
    rep = await c.run(datetime(2026, 12, 11, 15, 45, tzinfo=KST))
    today = _rows(db, "2026-12-11")["k200f_close"]
    assert today["tr_code"] == "FHKIF03020100/A01703"
    assert today["value"] == 800.0
    assert ("FHMIF10000000", "A01612") in kis.calls        # 만기 확인 후 차월물
    prev = _rows(db, "2026-12-10")["k200f_close"]
    assert prev["value"] == 810.0 and prev["tr_code"].endswith("A01612")  # 3월물로 덮지 않음
    assert not any(m == "k200f_close" for _, m, _, _ in rep.revised)


# ----------------------------------------------------------------------
# 영업일 아닌 날
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_weekend_does_not_run(db):
    c, kis = _collector(db)
    rep = await c.run(datetime(2026, 12, 12, 15, 45, tzinfo=KST))   # 토요일
    assert rep.skipped == "주말"
    assert kis.calls == []
    assert db.list_market_daily("2026-12-12") == []


@pytest.mark.asyncio
async def test_holiday_does_not_run(db):
    # KOSPI 일별 최신 영업일(12/08) != 오늘(12/09) → 휴장일
    c, kis = _collector(db)
    rep = await c.run(datetime(2026, 12, 9, 15, 45, tzinfo=KST))
    assert rep.skipped.startswith("휴장일")
    assert kis.calls == [("FHPUP02120000", "0001")]
    assert db.list_market_daily("2026-12-09") == []


# ----------------------------------------------------------------------
# 키 없음
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_missing_ecos_key_nulls_only_ecos_metric(db):
    c, _ = _collector(db, ecos_key="")
    rep = await c.run(T_1545)
    assert rep.failed["usdkrw_1530"] == ms.R_NO_KEY
    assert _rows(db, "2026-12-08")["kospi_close"]["value"] == 5190.95
    assert "usdkrw_1530" not in _rows(db, "2026-12-07")


@pytest.mark.asyncio
async def test_missing_kis_key_nulls_only_kis_metrics(db):
    c, kis = _collector(db, kis_key="")
    rep = await c.run(T_1545)
    assert kis.calls == []
    kis_metrics = {m.name for m in ms.METRICS if m.source == ms.KIS}
    assert {m for m, r in rep.failed.items() if r == ms.R_NO_KEY} == kis_metrics
    today = _rows(db, "2026-12-08")
    assert set(today) == TODAY_METRICS
    assert all(today[m]["value"] is None for m in kis_metrics & TODAY_METRICS)


@pytest.mark.asyncio
async def test_ecos_retries_twice_then_null(db):
    calls = []

    def boom(stat, start, end):
        calls.append(1)
        raise RuntimeError("ECOS HTTP 500")

    c, _ = _collector(db, ecos=boom)
    rep = await c.run(T_1545)
    assert len(calls) == 3                     # 최초 1 + 재시도 2
    assert rep.failed["usdkrw_1530"] == ms.R_ERROR
    assert _rows(db, "2026-12-08")["usdkrw_1530"]["value"] is None


@pytest.mark.asyncio
async def test_telegram_text_lists_counts_and_failures(db):
    c, _ = _collector(db)
    rep = await c.run(T_1545)
    text = rep.telegram_text()
    assert text.splitlines()[0] == "📈 한국장 마감 수집 2026-12-08 15:45"
    assert f"성공 {len(rep.succeeded)} / 실패 {len(rep.failed)}" in text
    assert "usdkrw_1530(데이터 없음)" in text
    assert "revised: 없음" in text


# ----------------------------------------------------------------------
# 외국인 선물 순매수 (전 월물 합산)
# ----------------------------------------------------------------------
def test_parse_futures_investor_daily():
    p = ms.parse_futures_investor_daily(_body("inv_mkt_daily_fut_20261204"))
    assert p["20261204"] == {"frgn_futures_net_all_qty": 6451.0,
                             "frgn_futures_net_all_amt": 1350442.0}


@pytest.mark.asyncio
async def test_futures_investor_failure_nulls_both_metrics(db):
    kis = FakeKIS(missing=[("FHPTJ04040000", "K2I")])
    c, _ = _collector(db, kis=kis)
    rep = await c.run(T_1545)
    today = _rows(db, "2026-12-08")
    for m in ("frgn_futures_net_all_qty", "frgn_futures_net_all_amt"):
        assert today[m]["value"] is None and rep.failed[m] == ms.R_ERROR
    assert today["investor_frgn_kospi"]["value"] == -131412.0


# ----------------------------------------------------------------------
# usdkrw_final_0200: 당일 미저장, 직전 거래일 확정치만, 알림 제외
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_usdkrw_final_revision_is_recorded_but_not_notified(db):
    db.upsert_market_daily({
        "trade_date": "2026-12-07", "metric": "usdkrw_final_0200", "value": 1310.0,
        "unit": "원", "source": "KIS", "tr_code": "FHKST03030100/FX@KRW",
        "collected_at": "2026-12-07T16:50:00+09:00", "is_final": 1,
        "revised_from": None, "revised_at": None})
    c, _ = _collector(db)
    rep = await c.run(T_1545)
    r = _rows(db, "2026-12-07")["usdkrw_final_0200"]
    assert r["value"] == 1313.6 and r["revised_from"] == 1310.0   # DB 감사 기록은 남김
    assert not any(m == "usdkrw_final_0200" for _, m, _, _ in rep.revised)
    assert "usdkrw_final_0200" not in rep.telegram_text().split("revised:")[1]
    assert "usdkrw_final_0200" in rep.succeeded                   # 직전 거래일 기준 성공


@pytest.mark.asyncio
async def test_usdkrw_final_failure_reported_and_null_prev_row(db):
    kis = FakeKIS(missing=[("FHKST03030100", "FX@KRW")])
    c, _ = _collector(db, kis=kis)
    rep = await c.run(T_1545)
    assert rep.failed["usdkrw_final_0200"] == ms.R_ERROR
    assert "usdkrw_final_0200" not in _rows(db, "2026-12-08")
    prev = _rows(db, "2026-12-07")["usdkrw_final_0200"]
    assert prev["value"] is None and prev["is_final"] == 0        # 나중에 채움 대상


@pytest.mark.asyncio
async def test_usdkrw_final_null_prev_filled_silently(db):
    kis = FakeKIS(missing=[("FHKST03030100", "FX@KRW")])
    c, _ = _collector(db, kis=kis)
    await c.run(T_1545)
    c2, _ = _collector(db)
    rep = await c2.run(datetime(2026, 12, 8, 16, 50, tzinfo=KST))
    prev = _rows(db, "2026-12-07")["usdkrw_final_0200"]
    assert prev["value"] == 1313.6 and prev["is_final"] == 1
    assert not any(m == "usdkrw_final_0200" for _, m, _ in rep.filled)
