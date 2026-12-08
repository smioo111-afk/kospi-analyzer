"""한국장 마감 수집기 (market_daily 테이블).

평일 15:45(당일 잠정치)·16:50(브리핑 직전 갱신)에 실행한다. 영업일만 수집.

수집 항목과 조달처 (작업 3에서 1회 호출로 확인한 것만):
  KIS FHPUP02120000 inquire-index-daily-price
      kospi_* (0001), kosdaq_* (1001): close, chg_pct, high, low, tr_pbmn
      vkospi (0503): close
  KIS FHPUP02100000 inquire-index-price (0001) — 이력 없음, 당일만
      adv_count, dec_count, unch_count, upper_limit, lower_limit
  KIS FHPTJ04040000 inquire-investor-daily-by-market (KSP / KSQ)
      investor_{frgn,orgn,prsn}_{kospi,kosdaq} — 순매수 금액
  KIS FHPTJ04040000 (K2I / F001) — frgn_futures_net_all_qty (계약),
      frgn_futures_net_all_amt (백만원). 전 월물 합산. 미니선물 포함 여부 미확인,
      검증 미완료 (복수 언론 보도와 3거래일 대조 후 확정).
  KIS FHKIF03020100 inquire-daily-fuopchartprice — k200f_close (근월물)
      근월물은 KIS 선물 마스터(fo_idx_code_mts.mst)에서 KOSPI200 선물 목록을
      받아 FHMIF10000000의 futs_last_tr_date로 판정한다 (코드 하드코딩 없음).
  KIS FHKST03030100 inquire-daily-chartprice
      ktb3y (I/Y0101), ktb10y (I/Y0106), usdkrw_final_0200 (X/FX@KRW)
      FX@KRW 종가는 야간장 포함 최종 종가(02:00)이다 (ECOS 731Y003/0000013과 일치).
      usdkrw_final_0200은 당일 행을 저장하지 않는다 (야간장 진행 중). 직전
      거래일 값만 처음부터 is_final=1로 저장하고, revised/채움 알림에서 뺀다.
  ECOS 731Y003/0000003 — usdkrw_1530 (원/달러 15:30 종가)


저장 규칙:
  - 단위는 원본 그대로 (unit 컬럼). 환산·추정 없음.
  - 당일 값을 못 받으면 value=NULL 행을 남긴다 (행 생략 없음).
  - 매 실행 시 당일 + 직전 2거래일을 받는다. 직전 거래일 값이 DB와 다르면
    갱신하고 이전 값을 revised_from, 시각을 revised_at에 남긴다 (is_final=1).
    당일 값은 is_final=0. 이력 없는 항목(등락 종목 수)은 재수집 제외.
  - KIS·ECOS 응답에는 시각 필드가 없으므로 collected_at이 관측 시각이다.
"""

from __future__ import annotations

import asyncio
import io
import logging
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Optional
from zoneinfo import ZoneInfo

import aiohttp

from collectors.kis_api import KISAPIError, KISClient
from config.settings import (
    ECOSConfig,
    KISConfig,
    PipelineConfig,
    SchedulerConfig,
)

logger = logging.getLogger(__name__)

KST = ZoneInfo(SchedulerConfig.TIMEZONE)

FUTURES_MASTER_URL = (
    "https://new.real.download.dws.co.kr/common/master/fo_idx_code_mts.mst.zip"
)

_Q = "/uapi/domestic-stock/v1/quotations/"
_FO = "/uapi/domestic-futureoption/v1/quotations/"
_OV = "/uapi/overseas-price/v1/quotations/"

TR_INDEX_DAILY = "FHPUP02120000"
TR_INDEX_PRICE = "FHPUP02100000"
TR_INVESTOR_DAILY = "FHPTJ04040000"
TR_FUT_PRICE = "FHMIF10000000"
TR_FUT_DAILY = "FHKIF03020100"
TR_OVS_DAILY = "FHKST03030100"
ECOS_USDKRW_1530 = "731Y003/0000003"

KIS = "KIS"
ECOS = "ECOS"

# 실패 사유
R_ERROR = "호출 실패"
R_NO_DATA = "데이터 없음"
R_NO_KEY = "키 없음"


@dataclass(frozen=True)
class MetricSpec:
    name: str
    unit: str
    source: str
    tr: str                  # 기본 tr_code (값을 못 받은 NULL 행에도 기록)
    history: bool = True     # False면 당일만 (재수집 제외)
    today: bool = True       # False면 당일 행 미저장, 직전 거래일부터 (확정치만)


METRICS: tuple[MetricSpec, ...] = (
    *(MetricSpec(f"{m}_{f}", u, KIS, f"{TR_INDEX_DAILY}/{iscd}")
      for m, iscd in (("kospi", "0001"), ("kosdaq", "1001"))
      for f, u in (("close", "pt"), ("chg_pct", "%"), ("high", "pt"),
                   ("low", "pt"), ("tr_pbmn", "백만원"))),
    MetricSpec("vkospi", "pt", KIS, f"{TR_INDEX_DAILY}/0503"),
    *(MetricSpec(n, "종목", KIS, f"{TR_INDEX_PRICE}/0001", history=False)
      for n in ("adv_count", "dec_count", "unch_count", "upper_limit",
                "lower_limit")),
    *(MetricSpec(f"investor_{who}_{m}", "백만원", KIS, f"{TR_INVESTOR_DAILY}/{mk}")
      for m, mk in (("kospi", "KSP"), ("kosdaq", "KSQ"))
      for who in ("frgn", "orgn", "prsn")),
    MetricSpec("frgn_futures_net_all_qty", "계약", KIS, f"{TR_INVESTOR_DAILY}/K2I"),
    MetricSpec("frgn_futures_net_all_amt", "백만원", KIS, f"{TR_INVESTOR_DAILY}/K2I"),
    MetricSpec("k200f_close", "pt", KIS, TR_FUT_DAILY),   # 값이 있으면 /근월물코드
    MetricSpec("ktb3y", "%", KIS, f"{TR_OVS_DAILY}/Y0101"),
    MetricSpec("ktb10y", "%", KIS, f"{TR_OVS_DAILY}/Y0106"),
    MetricSpec("usdkrw_final_0200", "원", KIS, f"{TR_OVS_DAILY}/FX@KRW",
               today=False),
    MetricSpec("usdkrw_1530", "원", ECOS, ECOS_USDKRW_1530),
)
METRIC_BY_NAME = {m.name: m for m in METRICS}


# ======================================================================
# 파싱 (순수 함수 — tests/fixtures/kis/ 로 검증)
# ======================================================================
def _num(raw: Any, zero_is_missing: bool = False) -> Optional[float]:
    """KIS 문자열 숫자 → float. 빈 값/'-'은 None.

    zero_is_missing: 가격·금리처럼 0이 나올 수 없는 값은 0을 결측으로 본다.
    """
    if raw is None:
        return None
    s = str(raw).replace(",", "").strip()
    if s in ("", "-"):
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    if zero_is_missing and v == 0:
        return None
    return v


def parse_index_daily(body: dict, prefix: str) -> dict[str, dict[str, Optional[float]]]:
    """FHPUP02120000 output2 → {YYYYMMDD: {prefix_close, ..._tr_pbmn}}."""
    out: dict[str, dict[str, Optional[float]]] = {}
    for r in body.get("output2") or []:
        d = r.get("stck_bsop_date")
        if not d:
            continue
        out[d] = {
            f"{prefix}_close": _num(r.get("bstp_nmix_prpr"), True),
            f"{prefix}_chg_pct": _num(r.get("bstp_nmix_prdy_ctrt")),
            f"{prefix}_high": _num(r.get("bstp_nmix_hgpr"), True),
            f"{prefix}_low": _num(r.get("bstp_nmix_lwpr"), True),
            f"{prefix}_tr_pbmn": _num(r.get("acml_tr_pbmn")),
        }
    return out


def index_dates(body: dict) -> list[str]:
    """FHPUP02120000 output2의 영업일 목록 (최신순)."""
    return [r["stck_bsop_date"] for r in body.get("output2") or []
            if r.get("stck_bsop_date")]


def parse_breadth(body: dict) -> dict[str, Optional[float]]:
    """FHPUP02100000 output → 등락 종목 수 (날짜 필드 없음, 호출 시점 값)."""
    o = body.get("output") or {}
    return {
        "adv_count": _num(o.get("ascn_issu_cnt")),
        "dec_count": _num(o.get("down_issu_cnt")),
        "unch_count": _num(o.get("stnr_issu_cnt")),
        "upper_limit": _num(o.get("uplm_issu_cnt")),
        "lower_limit": _num(o.get("lslm_issu_cnt")),
    }


def parse_investor_daily(body: dict, market: str) -> dict[str, dict[str, Optional[float]]]:
    """FHPTJ04040000 output → {YYYYMMDD: {investor_frgn_{market}, ...}} (백만원)."""
    out: dict[str, dict[str, Optional[float]]] = {}
    for r in body.get("output") or []:
        d = r.get("stck_bsop_date")
        if not d:
            continue
        out[d] = {
            f"investor_frgn_{market}": _num(r.get("frgn_ntby_tr_pbmn")),
            f"investor_orgn_{market}": _num(r.get("orgn_ntby_tr_pbmn")),
            f"investor_prsn_{market}": _num(r.get("prsn_ntby_tr_pbmn")),
        }
    return out


def parse_futures_investor_daily(body: dict) -> dict[str, dict[str, Optional[float]]]:
    """FHPTJ04040000 (K2I/F001) output → 외국인 선물 순매수 {계약, 백만원}."""
    out: dict[str, dict[str, Optional[float]]] = {}
    for r in body.get("output") or []:
        d = r.get("stck_bsop_date")
        if not d:
            continue
        out[d] = {
            "frgn_futures_net_all_qty": _num(r.get("frgn_ntby_qty")),
            "frgn_futures_net_all_amt": _num(r.get("frgn_ntby_tr_pbmn")),
        }
    return out


def parse_ovs_daily(body: dict) -> dict[str, Optional[float]]:
    """FHKST03030100 output2 → {YYYYMMDD: ovrs_nmix_prpr} (금리·환율)."""
    return {r["stck_bsop_date"]: _num(r.get("ovrs_nmix_prpr"), True)
            for r in body.get("output2") or [] if r.get("stck_bsop_date")}


def parse_futures_daily(body: dict) -> dict[str, Optional[float]]:
    """FHKIF03020100 output2 → {YYYYMMDD: futs_prpr}."""
    return {r["stck_bsop_date"]: _num(r.get("futs_prpr"), True)
            for r in body.get("output2") or [] if r.get("stck_bsop_date")}


def parse_futures_master(raw: bytes) -> list[tuple[str, str]]:
    """fo_idx_code_mts.mst → KOSPI200 선물 [(단축코드, YYYYMM)] 만기순.

    행 형식: 상품종류|단축코드|표준코드|한글명|ATM|행사가|월물순서|기초자산코드|기초자산명
    상품종류 '1'(지수선물) + 기초자산 '2001'(KOSPI200)만. 미니('B')·스프레드 제외.
    """
    seen: dict[str, str] = {}
    for line in raw.decode("cp949", errors="replace").splitlines():
        f = line.split("|")
        if len(f) < 9 or f[0].strip() != "1" or f[7].strip() != "2001":
            continue
        name = f[3].strip()          # 예: "F 202612"
        ym = name.split()[-1] if name.startswith("F ") else ""
        if len(ym) == 6 and ym.isdigit():
            seen[f[1].strip()] = ym
    return sorted(seen.items(), key=lambda kv: kv[1])


def parse_ecos(body: dict) -> dict[str, Optional[float]]:
    """ECOS StatisticSearch → {YYYYMMDD: value}. 데이터 없음(INFO-200)은 빈 dict.

    오류 코드(ERROR-xxx, INFO-100 인증키 오류 등)는 ValueError.
    """
    if "StatisticSearch" in body:
        return {r["TIME"]: _num(r.get("DATA_VALUE"), True)
                for r in body["StatisticSearch"].get("row", [])}
    result = body.get("RESULT") or {}
    if result.get("CODE") == "INFO-200":
        return {}
    raise ValueError(f"ECOS 오류: {result.get('CODE')} {result.get('MESSAGE')}")


# ======================================================================
# 수집 결과
# ======================================================================
@dataclass
class Obs:
    value: Optional[float]
    tr_code: str


@dataclass
class RunReport:
    run_at: datetime
    trade_date: Optional[str] = None           # YYYYMMDD
    skipped: Optional[str] = None              # 비영업일 사유
    succeeded: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)       # metric → 사유
    revised: list[tuple[str, str, float, float]] = field(default_factory=list)
    filled: list[tuple[str, str, float]] = field(default_factory=list)

    def telegram_text(self) -> str:
        d = self.trade_date or ""
        head = (f"📈 한국장 마감 수집 {d[:4]}-{d[4:6]}-{d[6:]} "
                f"{self.run_at.strftime('%H:%M')}")
        lines = [head,
                 f"성공 {len(self.succeeded)} / 실패 {len(self.failed)}"]
        if self.failed:
            lines.append("실패: " + ", ".join(
                f"{m}({r})" for m, r in self.failed.items()))
        if self.revised:
            lines.append("revised: " + ", ".join(
                f"{m}({td[4:6]}-{td[6:]} {old:g}→{new:g})"
                for td, m, old, new in self.revised))
        else:
            lines.append("revised: 없음")
        if self.filled:
            lines.append("채움: " + ", ".join(
                f"{m}({td[4:6]}-{td[6:]})" for td, m, _ in self.filled))
        return "\n".join(lines)


# ======================================================================
# 수집기
# ======================================================================
def _default_kis_factory() -> KISClient:
    rate = (PipelineConfig.KIS_PAPER_RATE_PER_SEC
            if KISConfig.IS_PAPER_TRADING else None)
    return KISClient(rate_limit_per_sec=rate)


async def _default_master_loader() -> bytes:
    async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20)) as s:
        async with s.get(FUTURES_MASTER_URL) as r:
            r.raise_for_status()
            data = await r.read()
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return z.read(z.namelist()[0])


async def _default_ecos_fetch(stat_path: str, start: str, end: str) -> dict:
    """ECOS 1회 호출. 키는 URL 경로에 들어가므로 예외 메시지에 URL을 싣지 않는다."""
    stat, item = stat_path.split("/")
    url = (f"{ECOSConfig.BASE_URL}/StatisticSearch/{ECOSConfig.API_KEY}"
           f"/json/kr/1/100/{stat}/D/{start}/{end}/{item}")
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15)) as s:
            async with s.get(url) as r:
                if r.status != 200:
                    raise RuntimeError(f"ECOS HTTP {r.status}")
                return await r.json(content_type=None)
    except aiohttp.ClientError as e:
        raise RuntimeError(f"ECOS 네트워크 오류: {type(e).__name__}") from None


class MarketSnapshotCollector:
    """한국장 마감 데이터를 수집해 market_daily에 저장한다."""

    ECOS_ATTEMPTS = 3          # 최초 1 + 재시도 2 (KIS는 KISClient가 동일 횟수)
    ECOS_BACKOFF_SEC = 1.0

    def __init__(
        self,
        db,
        kis_factory: Callable[[], Any] = _default_kis_factory,
        master_loader: Callable[[], Awaitable[bytes]] = _default_master_loader,
        ecos_fetch: Callable[[str, str, str], Awaitable[dict]] = _default_ecos_fetch,
        kis_key: Optional[str] = None,
        ecos_key: Optional[str] = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.db = db
        self._kis_factory = kis_factory
        self._master_loader = master_loader
        self._ecos_fetch = ecos_fetch
        self._kis_key = KISConfig.APP_KEY if kis_key is None else kis_key
        self._ecos_key = ECOSConfig.API_KEY if ecos_key is None else ecos_key
        self._sleep = sleep

    # ------------------------------------------------------------------
    async def run(self, now: Optional[datetime] = None) -> RunReport:
        now = (now or datetime.now(KST)).astimezone(KST)
        rep = RunReport(run_at=now)
        today = now.strftime("%Y%m%d")
        if now.weekday() >= 5:
            rep.skipped = "주말"
            logger.info("market_snapshot: 주말 → 미실행")
            return rep

        values: dict[tuple[str, str], Obs] = {}   # (YYYYMMDD, metric) → Obs
        failed: dict[str, str] = {}

        def fail(metrics, reason):
            for m in metrics:
                failed.setdefault(m, reason)

        kis_ok = bool(self._kis_key and self._kis_key.strip())
        dates = [today]

        if not kis_ok:
            fail([m.name for m in METRICS if m.source == KIS], R_NO_KEY)
        else:
            async with self._kis_factory() as kis:
                # 1) KOSPI 일별 — 영업일 판정 + 직전 2거래일 목록
                body = await self._kis(kis, _Q + "inquire-index-daily-price",
                                       TR_INDEX_DAILY, self._idx_params("0001", today))
                kospi_metrics = [f"kospi_{f}" for f in
                                 ("close", "chg_pct", "high", "low", "tr_pbmn")]
                if body is None:
                    logger.warning("market_snapshot: KOSPI 일별 실패 → 영업일 "
                                   "판정 불가, 당일만 수집 진행")
                    fail(kospi_metrics, R_ERROR)
                else:
                    days = index_dates(body)
                    if not days or days[0] != today:
                        rep.skipped = f"휴장일 (최근 영업일 {days[0] if days else '?'})"
                        logger.info("market_snapshot: %s → 미실행", rep.skipped)
                        return rep
                    dates = days[:3]
                    self._put_daily(values, parse_index_daily(body, "kospi"),
                                    dates, f"{TR_INDEX_DAILY}/0001")

                rep.trade_date = today
                await self._collect_kis(kis, today, dates, values, fail)

        rep.trade_date = today
        await self._collect_ecos(dates, values, fail)
        self._store(rep, today, dates, values, failed, now)
        return rep

    # ------------------------------------------------------------------
    @staticmethod
    def _idx_params(iscd: str, today: str) -> dict[str, str]:
        return {"FID_PERIOD_DIV_CODE": "D", "FID_COND_MRKT_DIV_CODE": "U",
                "FID_INPUT_ISCD": iscd, "FID_INPUT_DATE_1": today}

    @staticmethod
    def _put_daily(values, parsed: dict, dates, tr_code, rename=None):
        for d in dates:
            for m, v in (parsed.get(d) or {}).items():
                if rename:
                    if m not in rename:
                        continue
                    m = rename[m]
                values[(d, m)] = Obs(v, tr_code)

    async def _kis(self, kis, path, tr, params) -> Optional[dict]:
        try:
            return await kis.arequest(path, tr, params)
        except KISAPIError as e:
            logger.warning("market_snapshot: %s %s 실패: %s",
                           tr, params.get("FID_INPUT_ISCD"), e)
            return None
        except Exception as e:  # 예기치 못한 오류도 해당 항목만 NULL
            logger.exception("market_snapshot: %s 예외: %s", tr, e)
            return None

    async def _collect_kis(self, kis, today, dates, values, fail) -> None:
        # KOSDAQ / VKOSPI 일별
        body = await self._kis(kis, _Q + "inquire-index-daily-price",
                               TR_INDEX_DAILY, self._idx_params("1001", today))
        kq = [f"kosdaq_{f}" for f in ("close", "chg_pct", "high", "low", "tr_pbmn")]
        if body is None:
            fail(kq, R_ERROR)
        else:
            self._put_daily(values, parse_index_daily(body, "kosdaq"), dates,
                            f"{TR_INDEX_DAILY}/1001")

        body = await self._kis(kis, _Q + "inquire-index-daily-price",
                               TR_INDEX_DAILY, self._idx_params("0503", today))
        if body is None:
            fail(["vkospi"], R_ERROR)
        else:
            self._put_daily(values, parse_index_daily(body, "vk"), dates,
                            f"{TR_INDEX_DAILY}/0503", rename={"vk_close": "vkospi"})

        # 등락 종목 수 (당일만)
        body = await self._kis(kis, _Q + "inquire-index-price", TR_INDEX_PRICE,
                               {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "0001"})
        breadth = [m.name for m in METRICS if not m.history]
        if body is None:
            fail(breadth, R_ERROR)
        else:
            for m, v in parse_breadth(body).items():
                values[(today, m)] = Obs(v, f"{TR_INDEX_PRICE}/0001")

        # 시장 전체 투자자 (금액)
        for market, iscd, mk in (("kospi", "0001", "KSP"), ("kosdaq", "1001", "KSQ")):
            body = await self._kis(
                kis, _Q + "inquire-investor-daily-by-market", TR_INVESTOR_DAILY,
                {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": iscd,
                 "FID_INPUT_DATE_1": today, "FID_INPUT_ISCD_1": mk,
                 "FID_INPUT_DATE_2": today, "FID_INPUT_ISCD_2": iscd})
            names = [f"investor_{w}_{market}" for w in ("frgn", "orgn", "prsn")]
            if body is None:
                fail(names, R_ERROR)
            else:
                self._put_daily(values, parse_investor_daily(body, market), dates,
                                f"{TR_INVESTOR_DAILY}/{mk}")

        # 외국인 선물 순매수 (전 월물 합산, 검증 미완료)
        body = await self._kis(
            kis, _Q + "inquire-investor-daily-by-market", TR_INVESTOR_DAILY,
            {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "2001",
             "FID_INPUT_DATE_1": today, "FID_INPUT_ISCD_1": "K2I",
             "FID_INPUT_DATE_2": today, "FID_INPUT_ISCD_2": "F001"})
        if body is None:
            fail(["frgn_futures_net_all_qty", "frgn_futures_net_all_amt"], R_ERROR)
        else:
            self._put_daily(values, parse_futures_investor_daily(body), dates,
                            f"{TR_INVESTOR_DAILY}/K2I")

        # KOSPI200 선물 근월물
        await self._collect_futures(kis, today, dates, values, fail)

        # 국고채·환율
        start = (datetime.strptime(dates[-1], "%Y%m%d") - timedelta(days=3)
                 ).strftime("%Y%m%d")
        for metric, div, code in (("ktb3y", "I", "Y0101"), ("ktb10y", "I", "Y0106"),
                                  ("usdkrw_final_0200", "X", "FX@KRW")):
            body = await self._kis(
                kis, _OV + "inquire-daily-chartprice", TR_OVS_DAILY,
                {"FID_COND_MRKT_DIV_CODE": div, "FID_INPUT_ISCD": code,
                 "FID_INPUT_DATE_1": start, "FID_INPUT_DATE_2": today,
                 "FID_PERIOD_DIV_CODE": "D"})
            if body is None:
                fail([metric], R_ERROR)
                continue
            series = parse_ovs_daily(body)
            for d in dates:
                if d in series:
                    values[(d, metric)] = Obs(series[d], f"{TR_OVS_DAILY}/{code}")

    async def front_month(self, kis, today: str) -> Optional[str]:
        """근월물 단축코드. 만기일(futs_last_tr_date) 이후면 차월물로 넘어간다."""
        try:
            contracts = parse_futures_master(await self._master_loader())
        except Exception as e:
            logger.warning("market_snapshot: 선물 마스터 로드 실패: %s", e)
            return None
        for code, _ym in contracts[:3]:
            body = await self._kis(kis, _FO + "inquire-price", TR_FUT_PRICE,
                                   {"FID_COND_MRKT_DIV_CODE": "F",
                                    "FID_INPUT_ISCD": code})
            if body is None:
                return None
            last = (body.get("output1") or {}).get("futs_last_tr_date", "")
            if last and today <= last:
                return code
            logger.info("market_snapshot: %s 만기(%s) 경과 → 차월물 확인", code, last)
        return None

    async def _collect_futures(self, kis, today, dates, values, fail) -> None:
        code = await self.front_month(kis, today)
        if code is None:
            fail(["k200f_close"], R_ERROR)
            return
        start = (datetime.strptime(dates[-1], "%Y%m%d") - timedelta(days=3)
                 ).strftime("%Y%m%d")
        body = await self._kis(kis, _FO + "inquire-daily-fuopchartprice", TR_FUT_DAILY,
                               {"FID_COND_MRKT_DIV_CODE": "F", "FID_INPUT_ISCD": code,
                                "FID_INPUT_DATE_1": start, "FID_INPUT_DATE_2": today,
                                "FID_PERIOD_DIV_CODE": "D"})
        if body is None:
            fail(["k200f_close"], R_ERROR)
            return
        series = parse_futures_daily(body)
        for d in dates:
            if d in series:
                values[(d, "k200f_close")] = Obs(series[d], f"{TR_FUT_DAILY}/{code}")

    async def _collect_ecos(self, dates, values, fail) -> None:
        if not (self._ecos_key and self._ecos_key.strip()):
            fail(["usdkrw_1530"], R_NO_KEY)
            return
        last_err = None
        for attempt in range(1, self.ECOS_ATTEMPTS + 1):
            try:
                body = await self._ecos_fetch(ECOS_USDKRW_1530, dates[-1], dates[0])
                series = parse_ecos(body)
                break
            except Exception as e:
                last_err = e
                logger.warning("market_snapshot: ECOS 실패 (%d/%d): %s",
                               attempt, self.ECOS_ATTEMPTS, e)
                if attempt < self.ECOS_ATTEMPTS:
                    await self._sleep(self.ECOS_BACKOFF_SEC * attempt)
        else:
            logger.warning("market_snapshot: ECOS 최종 실패: %s", last_err)
            fail(["usdkrw_1530"], R_ERROR)
            return
        for d in dates:
            if d in series:
                values[(d, "usdkrw_1530")] = Obs(series[d], ECOS_USDKRW_1530)

    # ------------------------------------------------------------------
    def _store(self, rep, today, dates, values, failed, now) -> None:
        ts = now.isoformat(timespec="seconds")
        iso = lambda d: f"{d[:4]}-{d[4:6]}-{d[6:]}"  # noqa: E731
        for spec in METRICS:
            if not spec.today:
                self._store_prev_only(rep, spec, dates, values, failed, ts, iso)
                continue
            # 당일: 값이 없어도 NULL 행을 남긴다
            obs = values.get((today, spec.name))
            if obs is None or obs.value is None:
                failed.setdefault(spec.name, R_NO_DATA)
            self._store_today(spec, iso(today), obs, ts)
            if obs is not None and obs.value is not None:
                rep.succeeded.append(spec.name)
            else:
                rep.failed[spec.name] = failed[spec.name]

            # 직전 2거래일: 확정치 재수집
            if not spec.history:
                continue
            for d in dates[1:]:
                obs = values.get((d, spec.name))
                if obs is None or obs.value is None:
                    continue          # 못 받은 과거 값으로 DB를 덮지 않는다
                self._store_past(rep, spec, d, iso(d), obs, ts)

    def _store_prev_only(self, rep, spec, dates, values, failed, ts, iso) -> None:
        """당일 행 없이 직전 2거래일만 저장 (usdkrw_final_0200).

        성공/실패 집계는 직전 거래일(dates[1]) 기준. revised/채움 알림은 하지
        않는다 (DB의 revised_from/revised_at 기록은 남긴다).
        """
        if len(dates) < 2:
            rep.failed[spec.name] = failed.get(spec.name, R_ERROR)
            return
        prev = dates[1]
        obs = values.get((prev, spec.name))
        if obs is None or obs.value is None:
            rep.failed[spec.name] = failed.get(spec.name, R_NO_DATA)
            if self.db.get_market_daily(iso(prev), spec.name, spec.source) is None:
                self.db.upsert_market_daily(self._row(spec, iso(prev), None, ts, 0))
        else:
            rep.succeeded.append(spec.name)
        for d in dates[1:]:
            obs = values.get((d, spec.name))
            if obs is not None and obs.value is not None:
                self._store_past(rep, spec, d, iso(d), obs, ts, notify=False)

    def _row(self, spec, trade_date, obs, ts, is_final, revised_from=None,
             revised_at=None) -> dict:
        return {
            "trade_date": trade_date, "metric": spec.name,
            "value": obs.value if obs else None, "unit": spec.unit,
            "source": spec.source,
            "tr_code": obs.tr_code if obs else spec.tr,
            "collected_at": ts, "is_final": is_final,
            "revised_from": revised_from, "revised_at": revised_at,
        }

    def _store_today(self, spec, trade_date, obs, ts) -> None:
        old = self.db.get_market_daily(trade_date, spec.name, spec.source)
        if (obs is None or obs.value is None) and old is not None \
                and old["value"] is not None:
            return  # 앞 실행(15:45)에서 받은 값을 실패한 실행이 NULL로 덮지 않는다
        self.db.upsert_market_daily(self._row(spec, trade_date, obs, ts, 0))

    def _store_past(self, rep, spec, d, trade_date, obs, ts, notify=True) -> None:
        old = self.db.get_market_daily(trade_date, spec.name, spec.source)
        if spec.name == "k200f_close" and (old is None or old["tr_code"] != obs.tr_code):
            # 근월물 교체 직후: 과거일의 근월물과 지금 근월물이 다르면 비교 불가
            return
        if old is None:
            self.db.upsert_market_daily(self._row(spec, trade_date, obs, ts, 1))
            return
        if old["value"] is None:
            self.db.upsert_market_daily(self._row(spec, trade_date, obs, ts, 1))
            if notify:
                rep.filled.append((d, spec.name, obs.value))
            return
        if abs(old["value"] - obs.value) > 1e-9:
            self.db.upsert_market_daily(self._row(
                spec, trade_date, obs, ts, 1,
                revised_from=old["value"], revised_at=ts))
            if notify:
                rep.revised.append((d, spec.name, old["value"], obs.value))
            return
        if not old["is_final"]:
            row = dict(old)
            row["is_final"] = 1
            self.db.upsert_market_daily(row)


async def scheduled_market_snapshot(job_id: str = "market_snapshot_manual") -> None:
    """APScheduler 진입점: 수집 후 텔레그램 요약 1건 (비영업일은 무발송).

    수집 직후 market_daily → JSON → 데이터 리포 push (exporters.market_json).
    """
    from bot.telegram_bot import KOSPIBot
    from database.models import Database

    db = Database()
    try:
        rep = await MarketSnapshotCollector(db).run()
    except Exception as e:
        logger.exception("market_snapshot 실행 실패: %s", e)
        await KOSPIBot().send_message(f"📈 한국장 마감 수집 실패: {type(e).__name__}: {e}")
        return
    finally:
        db.close()
    if rep.skipped:
        return
    text = rep.telegram_text()
    logger.info("market_snapshot 완료\n%s", text)
    await KOSPIBot().send_message(text)
    from exporters.market_json import publish_after_run
    await publish_after_run("kr", job_id, rep)
