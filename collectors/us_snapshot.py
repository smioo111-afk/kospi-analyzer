"""미국장 마감 수집기 (market_daily 테이블, 한국장 수집기와 같은 테이블).

화~토 06:30 KST 실행 (07:00 브리핑 전), 08:30 재실행 (FRED 늦은 갱신 대비).

[KIS] trade_date = 응답의 미국 거래일 (실행일 아님)
  FHKST03030100 (N) 지수: us_comp(COMP), us_spx(SPX), us_dji(.DJI), us_sox(SOX)
      _close = output2[0].ovrs_nmix_prpr, _chg_pct = output1.prdy_ctrt
      (output1 현재가가 output2[0] 종가와 같을 때만 등락률 저장)
  HHDFS76240000 dailyprice 종목·ETF: us_{sym}_close (clos), us_{sym}_chg_pct (rate)
      응답에서 지수 기준일(ref_date) 행만 고른다. 23/5 거래 이후 21:00 ET부터
      다음 거래일 행(야간 세션 시세)이 맨 앞에 붙으므로 기준일 이후 행은 버린다.
      거래소 오지정 시 rt_cd=0 + output2 빈 배열이 온다 → NAS/NYS/AMS 순으로
      재시도하고 최종 거래소를 tr_code에 기록 (예: HHDFS76240000/AMS)
  달러인덱스(DXY): KIS 해외지수 마스터(frgn_code.mst)에 코드 없음 → 미구현

[FRED] trade_date = FRED 관측일 (observation date)
  DGS10 → fred_dgs10, DFII10 → fred_dfii10, BAMLH0A0HYM2 → fred_hy_oas,
  BAMLC0A0CM → fred_ig_oas, DTWEXBGS → fred_usd_broad
  fred_usd_broad(Nominal Broad U.S. Dollar Index)는 DXY(ICE 달러인덱스)와 다른 지수다.
  매 실행 최근 5개 관측치. 값 "."(결측)은 NULL. DB 값과 다르면 revised 규칙.

휴장: KIS 지수 응답의 최신 미국 거래일이 직전 미국 영업일(실행일 기준 직전
평일)이 아니면 휴장으로 보고 KIS 항목은 저장하지 않는다. FRED는 계속 수집.

lag/stale: 보고 단계에서만 계산. 기준일 = KIS 지수 최신 미국 거래일.
lag = (최신 관측일, 기준일] 구간에 있는 미국 거래일 수 (KIS 지수 일별 응답의
날짜 목록으로 셈). FRED는 구조적으로 1거래일 지연이므로 stale 경고는 lag ≥ 2.
관측일이 KIS 날짜 목록보다 오래되면 lag은 하한값(≥n)이다.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable, Optional

import aiohttp

from collectors.kis_api import KISAPIError, KISClient
from collectors.market_snapshot import KST, R_ERROR, R_NO_DATA, R_NO_KEY, _num
from config.settings import FREDConfig, KISConfig, PipelineConfig

logger = logging.getLogger(__name__)

_OV = "/uapi/overseas-price/v1/quotations/"
TR_OVS_INDEX = "FHKST03030100"
TR_OVS_DAILY = "HHDFS76240000"
EXCHANGES = ("NAS", "NYS", "AMS")

KIS = "KIS"
FRED = "FRED"

INDICES: tuple[tuple[str, str], ...] = (
    ("us_comp", "COMP"), ("us_spx", "SPX"), ("us_dji", ".DJI"), ("us_sox", "SOX"),
)
# (심볼, 먼저 시도할 거래소)
SYMBOLS: tuple[tuple[str, str], ...] = (
    ("NVDA", "NAS"), ("AVGO", "NAS"), ("MU", "NAS"), ("CRWV", "NAS"),
    ("TSM", "NYS"), ("ORCL", "NYS"),
    *((etf, "AMS") for etf in (
        "XLK", "XLE", "XLF", "XLV", "XLY", "XLP", "XLI", "XLB", "XLU", "XLRE",
        "XLC", "EWY", "SPY", "RSP",
        # 신용·금리 당일 방향 (FRED는 1거래일 지연): HY·IG·10년물 대용
        "HYG", "LQD", "IEF")),
)
# (metric, FRED series_id, 단위)
FRED_SERIES: tuple[tuple[str, str, str], ...] = (
    ("fred_dgs10", "DGS10", "%"),
    ("fred_dfii10", "DFII10", "%"),
    ("fred_hy_oas", "BAMLH0A0HYM2", "%"),
    ("fred_ig_oas", "BAMLC0A0CM", "%"),
    ("fred_usd_broad", "DTWEXBGS", "Index Jan 2006=100"),
)
FRED_LIMIT = 5
STALE_LAG = 2            # lag ≥ 2 거래일이면 stale 경고 (1은 FRED 정상 지연)
INDEX_WINDOW_DAYS = 20   # 지수 일별 조회 구간 (lag 계산용 거래일 목록)


@dataclass(frozen=True)
class UsMetric:
    name: str
    unit: str
    source: str
    tr: str


def _kis_metrics() -> list[UsMetric]:
    out: list[UsMetric] = []
    for name, code in INDICES:
        out += [UsMetric(f"{name}_close", "pt", KIS, f"{TR_OVS_INDEX}/{code}"),
                UsMetric(f"{name}_chg_pct", "%", KIS, f"{TR_OVS_INDEX}/{code}")]
    for sym, ex in SYMBOLS:
        s = sym.lower()
        out += [UsMetric(f"us_{s}_close", "USD", KIS, f"{TR_OVS_DAILY}/{ex}"),
                UsMetric(f"us_{s}_chg_pct", "%", KIS, f"{TR_OVS_DAILY}/{ex}")]
    return out


KIS_METRICS: tuple[UsMetric, ...] = tuple(_kis_metrics())
FRED_METRICS: tuple[UsMetric, ...] = tuple(
    UsMetric(m, unit, FRED, f"FRED/{sid}") for m, sid, unit in FRED_SERIES)
METRICS: tuple[UsMetric, ...] = KIS_METRICS + FRED_METRICS
METRIC_BY_NAME = {m.name: m for m in METRICS}


# ======================================================================
# 파싱 (순수 함수)
# ======================================================================
def parse_us_index(body: dict) -> Optional[tuple[str, Optional[float], Optional[float]]]:
    """FHKST03030100 → (최신 미국 거래일 YYYYMMDD, 종가, 등락률). 행 없으면 None."""
    rows = [r for r in body.get("output2") or [] if r.get("stck_bsop_date")]
    if not rows:
        return None
    latest = max(rows, key=lambda r: r["stck_bsop_date"])
    close = _num(latest.get("ovrs_nmix_prpr"), True)
    o1 = body.get("output1") or {}
    chg = None
    if close is not None and _num(o1.get("ovrs_nmix_prpr"), True) == close:
        chg = _num(o1.get("prdy_ctrt"))
    return latest["stck_bsop_date"], close, chg


def index_dates(body: dict) -> list[str]:
    """FHKST03030100 output2의 거래일 목록 (YYYYMMDD)."""
    return [r["stck_bsop_date"] for r in body.get("output2") or []
            if r.get("stck_bsop_date")]


def parse_us_daily(body: dict, ref_date: Optional[str] = None
                   ) -> Optional[tuple[str, Optional[float], Optional[float]]]:
    """HHDFS76240000 → (거래일, 종가, 등락률). 빈 응답(거래소 오지정)은 None.

    ref_date(지수 기준 미국 거래일)가 주어지면 그보다 늦은 행은 버리고 기준일
    행을 고른다. 23/5 거래(2026-12-06~) 이후 21:00 ET(KST 11:00 무렵)부터는
    다음 거래일 행(야간 세션 시세)이 맨 앞에 붙기 때문이다. 기준일 행이 없으면
    기준일 이전 최신 행 (호출자가 거래일 불일치로 보고). 기준일 이하 행이
    하나도 없으면 ("", None, None).
    """
    rows = [r for r in body.get("output2") or [] if r.get("xymd")]
    if not rows:
        return None
    if ref_date:
        rows = [r for r in rows if r["xymd"] <= ref_date]
        if not rows:
            return "", None, None
    latest = max(rows, key=lambda r: r["xymd"])
    return latest["xymd"], _num(latest.get("clos"), True), _num(latest.get("rate"))


def parse_fred(body: dict) -> list[tuple[str, Optional[float]]]:
    """FRED observations → [(YYYYMMDD, 값|None)] 최신순. "."은 None.

    오류 응답(error_code/error_message)은 ValueError.
    """
    if "observations" not in body:
        raise ValueError(f"FRED 오류: {body.get('error_code')} "
                         f"{body.get('error_message')}")
    out = []
    for o in body["observations"]:
        d = (o.get("date") or "").replace("-", "")
        if len(d) != 8:
            continue
        v = o.get("value")
        out.append((d, None if v in (None, ".", "") else _num(v)))
    return sorted(out, key=lambda x: x[0], reverse=True)


def previous_us_business_day(now: datetime) -> str:
    """실행 시점(KST) 기준 직전 미국 영업일 = 직전 평일 (YYYYMMDD).

    미국 공휴일 달력은 쓰지 않는다. 공휴일이면 KIS 최신 거래일이 이 날짜와
    달라져 휴장으로 판정된다.
    """
    d = now.astimezone(KST).date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.strftime("%Y%m%d")


# ======================================================================
# 결과
# ======================================================================
@dataclass
class UsRunReport:
    run_at: datetime
    ref_date: Optional[str] = None          # KIS 지수 최신 미국 거래일
    us_dates: list[str] = field(default_factory=list)   # KIS 지수 응답의 거래일들
    expected_date: Optional[str] = None     # 직전 미국 영업일
    holiday: bool = False
    succeeded: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    revised: list[tuple[str, str, float, float]] = field(default_factory=list)
    filled: list[tuple[str, str, float]] = field(default_factory=list)
    exchanges: dict[str, str] = field(default_factory=dict)   # 심볼 → 최종 거래소
    date_mismatch: dict[str, str] = field(default_factory=dict)
    fred_latest: dict[str, Optional[str]] = field(default_factory=dict)

    def fred_lag(self) -> dict[str, Optional[tuple[int, bool]]]:
        """시리즈별 (lag 거래일 수, 하한값 여부). 기준일·관측일 모르면 None.

        lag = (관측일, 기준일] 구간의 미국 거래일 수. 관측일이 KIS 날짜 목록의
        가장 이른 날보다 이전이면 목록 밖 거래일을 셀 수 없어 하한값이다.
        """
        out: dict[str, Optional[tuple[int, bool]]] = {}
        for m, d in self.fred_latest.items():
            if d is None or self.ref_date is None or not self.us_dates:
                out[m] = None
                continue
            n = sum(1 for x in self.us_dates if d < x <= self.ref_date)
            out[m] = (n, d < min(self.us_dates))
        return out

    def fred_stale(self) -> dict[str, Optional[bool]]:
        """lag ≥ STALE_LAG면 True. 판정 불가면 None."""
        return {m: (None if v is None else v[0] >= STALE_LAG)
                for m, v in self.fred_lag().items()}

    def telegram_text(self) -> str:
        f = lambda d: f"{d[:4]}-{d[4:6]}-{d[6:]}" if d else "?"  # noqa: E731
        md = lambda d: f"{d[4:6]}-{d[6:]}" if d else "?"         # noqa: E731
        lines = [f"🇺🇸 미국장 마감 수집 (미국 {f(self.ref_date)}) "
                 f"{self.run_at.strftime('%H:%M')}"]
        if self.holiday:
            lines.append(f"휴장 판정: 최신 미국 거래일 {f(self.ref_date)} ≠ "
                         f"직전 영업일 {f(self.expected_date)} → KIS 저장 생략")
        lines.append(f"성공 {len(self.succeeded)} / 실패 {len(self.failed)}")
        if self.failed:
            lines.append("실패: " + ", ".join(f"{m}({r})" for m, r in self.failed.items()))
        lines.append("revised: " + (", ".join(
            f"{m}({md(td)} {old:g}→{new:g})" for td, m, old, new in self.revised)
            if self.revised else "없음"))
        if self.filled:
            lines.append("채움: " + ", ".join(f"{m}({md(td)})" for td, m, _ in self.filled))
        if self.date_mismatch:
            lines.append("거래일 불일치: " + ", ".join(
                f"{s}({md(d)})" for s, d in self.date_mismatch.items()))
        lag = self.fred_lag()

        def _lag(m):
            if lag[m] is None:
                return "lag 판정불가"
            n, lower = lag[m]
            return f"lag {'≥' if lower else ''}{n}"

        lines.append("FRED 관측일: " + ", ".join(
            f"{m} {md(self.fred_latest[m])} / {_lag(m)}" for m in self.fred_latest))
        st = [m for m, v in self.fred_stale().items() if v]
        lines.append(f"FRED stale(lag≥{STALE_LAG}): " + (", ".join(st) if st else "없음"))
        return "\n".join(lines)


# ======================================================================
# 수집기
# ======================================================================
def _default_kis_factory() -> KISClient:
    rate = (PipelineConfig.KIS_PAPER_RATE_PER_SEC
            if KISConfig.IS_PAPER_TRADING else None)
    return KISClient(rate_limit_per_sec=rate)


async def _default_fred_fetch(series_id: str, limit: int) -> dict:
    """FRED 1회 호출. 키가 쿼리에 들어가므로 예외에 URL을 싣지 않는다."""
    params = {"series_id": series_id, "api_key": FREDConfig.API_KEY,
              "file_type": "json", "sort_order": "desc", "limit": str(limit)}
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=20)) as s:
            async with s.get(f"{FREDConfig.BASE_URL}/series/observations",
                             params=params) as r:
                body = await r.json(content_type=None)
                if r.status != 200 and "error_message" not in body:
                    raise RuntimeError(f"FRED HTTP {r.status}")
                return body
    except aiohttp.ClientError as e:
        raise RuntimeError(f"FRED 네트워크 오류: {type(e).__name__}") from None


class UsSnapshotCollector:
    FRED_ATTEMPTS = 3        # 최초 1 + 재시도 2
    FRED_BACKOFF_SEC = 1.0

    def __init__(
        self,
        db,
        kis_factory: Callable[[], Any] = _default_kis_factory,
        fred_fetch: Callable[[str, int], Awaitable[dict]] = _default_fred_fetch,
        kis_key: Optional[str] = None,
        fred_key: Optional[str] = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.db = db
        self._kis_factory = kis_factory
        self._fred_fetch = fred_fetch
        self._kis_key = KISConfig.APP_KEY if kis_key is None else kis_key
        self._fred_key = FREDConfig.API_KEY if fred_key is None else fred_key
        self._sleep = sleep

    async def run(self, now: Optional[datetime] = None) -> UsRunReport:
        now = (now or datetime.now(KST)).astimezone(KST)
        ts = now.isoformat(timespec="seconds")
        rep = UsRunReport(run_at=now, expected_date=previous_us_business_day(now))

        kis_vals: dict[str, tuple[str, Optional[float], str]] = {}  # metric → (date, v, tr)
        kis_fail: dict[str, str] = {}

        if not (self._kis_key and self._kis_key.strip()):
            kis_fail.update({m.name: R_NO_KEY for m in KIS_METRICS})
        else:
            async with self._kis_factory() as kis:
                await self._collect_indices(kis, rep, kis_vals, kis_fail)
                if rep.ref_date is not None and rep.ref_date != rep.expected_date:
                    rep.holiday = True
                    logger.info("us_snapshot: 휴장 판정 (최신 %s ≠ 직전 영업일 %s)"
                                " → KIS 저장 생략", rep.ref_date, rep.expected_date)
                else:
                    await self._collect_symbols(kis, rep, kis_vals, kis_fail)

        fred_obs, fred_fail = await self._collect_fred()

        if not rep.holiday:
            self._store_kis(rep, kis_vals, kis_fail, ts)
        self._store_fred(rep, fred_obs, fred_fail, ts)
        return rep

    # ------------------------------------------------------------------
    async def _kis(self, kis, path, tr, params) -> Optional[dict]:
        try:
            return await kis.arequest(path, tr, params)
        except KISAPIError as e:
            logger.warning("us_snapshot: %s %s 실패: %s", tr,
                           params.get("FID_INPUT_ISCD") or params.get("SYMB"), e)
            return None
        except Exception as e:
            logger.exception("us_snapshot: %s 예외: %s", tr, e)
            return None

    async def _collect_indices(self, kis, rep, vals, fail) -> None:
        start = (datetime.strptime(rep.expected_date, "%Y%m%d")
                 - timedelta(days=INDEX_WINDOW_DAYS)).strftime("%Y%m%d")
        end = rep.run_at.strftime("%Y%m%d")
        dates: list[str] = []
        all_dates: set[str] = set()
        for name, code in INDICES:
            body = await self._kis(kis, _OV + "inquire-daily-chartprice", TR_OVS_INDEX,
                                   {"FID_COND_MRKT_DIV_CODE": "N", "FID_INPUT_ISCD": code,
                                    "FID_INPUT_DATE_1": start, "FID_INPUT_DATE_2": end,
                                    "FID_PERIOD_DIV_CODE": "D"})
            parsed = parse_us_index(body) if body is not None else None
            if parsed is None:
                reason = R_ERROR if body is None else R_NO_DATA
                fail[f"{name}_close"] = fail[f"{name}_chg_pct"] = reason
                continue
            d, close, chg = parsed
            dates.append(d)
            all_dates.update(index_dates(body))
            tr = f"{TR_OVS_INDEX}/{code}"
            vals[f"{name}_close"] = (d, close, tr)
            vals[f"{name}_chg_pct"] = (d, chg, tr)
        rep.ref_date = max(dates) if dates else None
        rep.us_dates = sorted(all_dates)

    async def _collect_symbols(self, kis, rep, vals, fail) -> None:
        # 기준일보다 늦은 행(23/5 야간 세션의 다음 거래일 행)은 저장하지 않는다.
        # 지수가 모두 실패해 기준일이 없으면 직전 미국 영업일을 상한으로 쓴다.
        cap = rep.ref_date or rep.expected_date
        for sym, first in SYMBOLS:
            order = (first,) + tuple(e for e in EXCHANGES if e != first)
            parsed, used, had_error = None, None, False
            for ex in order:
                body = await self._kis(kis, _OV + "dailyprice", TR_OVS_DAILY,
                                       {"AUTH": "", "EXCD": ex, "SYMB": sym,
                                        "GUBN": "0", "BYMD": "", "MODP": "1"})
                if body is None:
                    had_error = True
                    continue
                parsed = parse_us_daily(body, cap)
                if parsed is not None:
                    used = ex
                    break
                logger.info("us_snapshot: %s %s 빈 응답 → 다음 거래소", sym, ex)
            s = sym.lower()
            if parsed is None:
                fail[f"us_{s}_close"] = fail[f"us_{s}_chg_pct"] = (
                    R_ERROR if had_error else R_NO_DATA)
                continue
            d, close, chg = parsed
            rep.exchanges[sym] = used
            if not d:            # 응답 행이 모두 기준일 이후 → NULL
                fail[f"us_{s}_close"] = fail[f"us_{s}_chg_pct"] = R_NO_DATA
                continue
            if rep.ref_date and d != rep.ref_date:
                rep.date_mismatch[sym] = d
            tr = f"{TR_OVS_DAILY}/{used}"
            vals[f"us_{s}_close"] = (d, close, tr)
            vals[f"us_{s}_chg_pct"] = (d, chg, tr)

    async def _collect_fred(self):
        obs: dict[str, list[tuple[str, Optional[float]]]] = {}
        fail: dict[str, str] = {}
        if not (self._fred_key and self._fred_key.strip()):
            return obs, {m: R_NO_KEY for m, _, _ in FRED_SERIES}
        for metric, sid, _unit in FRED_SERIES:
            last_err = None
            for attempt in range(1, self.FRED_ATTEMPTS + 1):
                try:
                    obs[metric] = parse_fred(await self._fred_fetch(sid, FRED_LIMIT))
                    break
                except Exception as e:
                    last_err = e
                    logger.warning("us_snapshot: FRED %s 실패 (%d/%d): %s",
                                   sid, attempt, self.FRED_ATTEMPTS, e)
                    if attempt < self.FRED_ATTEMPTS:
                        await self._sleep(self.FRED_BACKOFF_SEC * attempt)
            else:
                logger.warning("us_snapshot: FRED %s 최종 실패: %s", sid, last_err)
                fail[metric] = R_ERROR
        return obs, fail

    # ------------------------------------------------------------------
    @staticmethod
    def _iso(d: str) -> str:
        return f"{d[:4]}-{d[4:6]}-{d[6:]}"

    def _upsert(self, spec, d, value, tr, ts, is_final, revised_from=None,
                revised_at=None) -> None:
        self.db.upsert_market_daily({
            "trade_date": self._iso(d), "metric": spec.name, "value": value,
            "unit": spec.unit, "source": spec.source, "tr_code": tr,
            "collected_at": ts, "is_final": is_final,
            "revised_from": revised_from, "revised_at": revised_at})

    def _apply(self, rep, spec, d, value, tr, ts, is_final) -> None:
        """작업 4와 같은 갱신 규칙 (NULL 보존·채움·revised)."""
        old = self.db.get_market_daily(self._iso(d), spec.name, spec.source)
        if value is None:
            if old is None:
                self._upsert(spec, d, None, tr, ts, 0)   # NULL 행을 남긴다
            return                                        # 기존 값은 덮지 않는다
        if old is None:
            self._upsert(spec, d, value, tr, ts, is_final)
        elif old["value"] is None:
            self._upsert(spec, d, value, tr, ts, is_final)
            rep.filled.append((d, spec.name, value))
        elif abs(old["value"] - value) > 1e-9:
            self._upsert(spec, d, value, tr, ts, is_final,
                         revised_from=old["value"], revised_at=ts)
            rep.revised.append((d, spec.name, old["value"], value))
        elif is_final and not old["is_final"]:
            row = dict(old)
            row["is_final"] = 1
            self.db.upsert_market_daily(row)

    def _store_kis(self, rep, vals, fail, ts) -> None:
        null_date = rep.ref_date or rep.expected_date
        for spec in KIS_METRICS:
            if spec.name in vals:
                d, v, tr = vals[spec.name]
                # 미국 장 마감 후 수집이므로 받은 값은 확정치
                self._apply(rep, spec, d, v, tr, ts, is_final=1)
                if v is not None:
                    rep.succeeded.append(spec.name)
                    continue
                rep.failed[spec.name] = R_NO_DATA
            else:
                rep.failed[spec.name] = fail.get(spec.name, R_NO_DATA)
                self._apply(rep, spec, null_date, None, spec.tr, ts, 0)

    def _store_fred(self, rep, obs, fail, ts) -> None:
        null_date = rep.ref_date or rep.expected_date
        for spec in FRED_METRICS:
            series = obs.get(spec.name)
            if series is None:
                rep.failed[spec.name] = fail.get(spec.name, R_ERROR)
                rep.fred_latest[spec.name] = None
                self._apply(rep, spec, null_date, None, spec.tr, ts, 0)
                continue
            with_value = [d for d, v in series if v is not None]
            rep.fred_latest[spec.name] = with_value[0] if with_value else None
            if with_value:
                rep.succeeded.append(spec.name)
            else:
                rep.failed[spec.name] = R_NO_DATA
            newest = series[0][0] if series else None
            for d, v in series:
                # 최신 관측치는 잠정(0), 그 이전은 확정(1)
                self._apply(rep, spec, d, v, spec.tr, ts,
                            is_final=0 if d == newest else 1)


async def scheduled_us_snapshot(job_id: str = "us_snapshot_manual") -> None:
    """APScheduler 진입점: 수집 후 텔레그램 요약 1건 + 데이터 리포 push."""
    from bot.telegram_bot import KOSPIBot
    from database.models import Database

    db = Database()
    try:
        rep = await UsSnapshotCollector(db).run()
    except Exception as e:
        logger.exception("us_snapshot 실행 실패: %s", e)
        await KOSPIBot().send_message(f"🇺🇸 미국장 마감 수집 실패: {type(e).__name__}: {e}")
        return
    finally:
        db.close()
    text = rep.telegram_text()
    logger.info("us_snapshot 완료\n%s", text)
    await KOSPIBot().send_message(text)
    from exporters.market_json import publish_after_run
    await publish_after_run("us", job_id, rep)
