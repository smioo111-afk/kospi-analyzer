"""KIS TR 1회 호출 프로브 (작업 3 조사용).

원본 응답을 scripts/probe/out/{name}.json에 저장한다 (gitignore).
tests/fixtures/kis/의 픽스처는 2026-12-08 09:2x KST(장중) 모의투자 서버
응답을 이 스크립트로 저장한 것이다. 재실행해도 픽스처는 덮어쓰지 않는다.

실행 (저장소 루트에서):
    ../venv/bin/python scripts/probe/kis_probe.py               # 전체
    ../venv/bin/python scripts/probe/kis_probe.py 20261204 inv_mkt_daily_ksp
      (숫자 인자 = 조회 기준일 YYYYMMDD, 나머지 = 프로브 이름)
"""
import json
import socket
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests
import urllib3.util.connection as uc

uc.allowed_gai_family = lambda: socket.AF_INET  # IPv4 고정

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from collectors.kis_api import KISTokenManager  # noqa: E402
from config.settings import KISConfig  # noqa: E402

OUT = Path(__file__).parent / "out"
OUT.mkdir(exist_ok=True)

TODAY = datetime.now().strftime("%Y%m%d")
D7 = (datetime.now() - timedelta(days=7)).strftime("%Y%m%d")
D30 = (datetime.now() - timedelta(days=30)).strftime("%Y%m%d")
PREV = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1].isdigit() else None

Q = "/uapi/domestic-stock/v1/quotations/"
P = {
    # --- 국내 지수
    "idx_price_kospi": (Q + "inquire-index-price", "FHPUP02100000", {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "0001"}),
    "idx_price_kosdaq": (Q + "inquire-index-price", "FHPUP02100000", {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "1001"}),
    "idx_price_vkospi": (Q + "inquire-index-price", "FHPUP02100000", {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "0503"}),
    "idx_daily_kospi": (Q + "inquire-index-daily-price", "FHPUP02120000", {"FID_PERIOD_DIV_CODE": "D", "FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "0001", "FID_INPUT_DATE_1": TODAY}),
    "idx_daily_kosdaq": (Q + "inquire-index-daily-price", "FHPUP02120000", {"FID_PERIOD_DIV_CODE": "D", "FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "1001", "FID_INPUT_DATE_1": TODAY}),
    "idx_daily_vkospi": (Q + "inquire-index-daily-price", "FHPUP02120000", {"FID_PERIOD_DIV_CODE": "D", "FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "0503", "FID_INPUT_DATE_1": TODAY}),
    "idx_chart_kospi": (Q + "inquire-daily-indexchartprice", "FHKUP03500100", {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "0001", "FID_INPUT_DATE_1": D7, "FID_INPUT_DATE_2": TODAY, "FID_PERIOD_DIV_CODE": "D"}),
    "idx_chart_vkospi": (Q + "inquire-daily-indexchartprice", "FHKUP03500100", {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "0503", "FID_INPUT_DATE_1": D7, "FID_INPUT_DATE_2": TODAY, "FID_PERIOD_DIV_CODE": "D"}),
    # --- 시장 전체 투자자
    "inv_mkt_daily_ksp": (Q + "inquire-investor-daily-by-market", "FHPTJ04040000", {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "0001", "FID_INPUT_DATE_1": PREV or TODAY, "FID_INPUT_ISCD_1": "KSP", "FID_INPUT_DATE_2": PREV or TODAY, "FID_INPUT_ISCD_2": "0001"}),
    "inv_mkt_daily_ksq": (Q + "inquire-investor-daily-by-market", "FHPTJ04040000", {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "1001", "FID_INPUT_DATE_1": PREV or TODAY, "FID_INPUT_ISCD_1": "KSQ", "FID_INPUT_DATE_2": PREV or TODAY, "FID_INPUT_ISCD_2": "1001"}),
    "inv_mkt_daily_fut": (Q + "inquire-investor-daily-by-market", "FHPTJ04040000", {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "2001", "FID_INPUT_DATE_1": PREV or TODAY, "FID_INPUT_ISCD_1": "K2I", "FID_INPUT_DATE_2": PREV or TODAY, "FID_INPUT_ISCD_2": "F001"}),
    "inv_mkt_time_ksp": (Q + "inquire-investor-time-by-market", "FHPTJ04030000", {"FID_INPUT_ISCD": "KSP", "FID_INPUT_ISCD_2": "0001"}),
    "inv_mkt_time_fut": (Q + "inquire-investor-time-by-market", "FHPTJ04030000", {"FID_INPUT_ISCD": "K2I", "FID_INPUT_ISCD_2": "F001"}),
    # --- 종목 투자자
    "inv_stock_005930": (Q + "inquire-investor", "FHKST01010900", {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": "005930"}),
    "inv_stock_daily_005930": (Q + "investor-trade-by-stock-daily", "FHPTJ04160001", {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": "005930", "FID_INPUT_DATE_1": PREV or TODAY, "FID_ORG_ADJ_PRC": "", "FID_ETC_CLS_CODE": ""}),
    # --- 지수선물
    "fut_price_k200": ("/uapi/domestic-futureoption/v1/quotations/inquire-price", "FHMIF10000000", {"FID_COND_MRKT_DIV_CODE": "F", "FID_INPUT_ISCD": "A01612"}),
    "fut_daily_k200": ("/uapi/domestic-futureoption/v1/quotations/inquire-daily-fuopchartprice", "FHKIF03020100", {"FID_COND_MRKT_DIV_CODE": "F", "FID_INPUT_ISCD": "A01612", "FID_INPUT_DATE_1": D7, "FID_INPUT_DATE_2": TODAY, "FID_PERIOD_DIV_CODE": "D"}),
}
OV = "/uapi/overseas-price/v1/quotations/"
for code in (".DJI", "COMP", "SPX", "SOX"):
    P[f"ovs_idx_{code.strip('.')}"] = (OV + "inquire-daily-chartprice", "FHKST03030100", {"FID_COND_MRKT_DIV_CODE": "N", "FID_INPUT_ISCD": code, "FID_INPUT_DATE_1": D7, "FID_INPUT_DATE_2": TODAY, "FID_PERIOD_DIV_CODE": "D"})
for code in ("FX@KRW", "FX@KRWKFTC"):
    P[f"fx_{code.replace('@', '_')}"] = (OV + "inquire-daily-chartprice", "FHKST03030100", {"FID_COND_MRKT_DIV_CODE": "X", "FID_INPUT_ISCD": code, "FID_INPUT_DATE_1": D7, "FID_INPUT_DATE_2": TODAY, "FID_PERIOD_DIV_CODE": "D"})
for code in ("RY0101", "RY0106"):
    P[f"bond_{code}"] = (OV + "inquire-daily-chartprice", "FHKST03030100", {"FID_COND_MRKT_DIV_CODE": "I", "FID_INPUT_ISCD": code, "FID_INPUT_DATE_1": D7, "FID_INPUT_DATE_2": TODAY, "FID_PERIOD_DIV_CODE": "D"})
for excd, sym in (("NAS", "NVDA"), ("NYS", "TSM"), ("NAS", "AVGO"), ("NAS", "MU")):
    P[f"ovs_daily_{sym}"] = (OV + "dailyprice", "HHDFS76240000", {"AUTH": "", "EXCD": excd, "SYMB": sym, "GUBN": "0", "BYMD": "", "MODP": "1"})
    P[f"ovs_price_{sym}"] = (OV + "price", "HHDFS00000300", {"AUTH": "", "EXCD": excd, "SYMB": sym})

# 작업 5: 미국장 종목·ETF (dailyprice) + 거래소 오지정 응답
US_STOCKS = (("NAS", "NVDA"), ("NAS", "AVGO"), ("NAS", "MU"), ("NAS", "CRWV"),
             ("NYS", "TSM"), ("NYS", "ORCL"))
US_ETFS = ("XLK", "XLE", "XLF", "XLV", "XLY", "XLP", "XLI", "XLB", "XLU", "XLRE",
           "XLC", "EWY", "SPY", "RSP", "HYG", "LQD", "IEF")
for excd, sym in US_STOCKS + tuple(("AMS", e) for e in US_ETFS) + (
        ("NAS", "SPY"), ("NYS", "SPY"), ("NAS", "TSM"), ("NAS", "IEF"), ("NYS", "IEF")):
    P[f"us_daily_{sym}_{excd}"] = (OV + "dailyprice", "HHDFS76240000", {"AUTH": "", "EXCD": excd, "SYMB": sym, "GUBN": "0", "BYMD": "", "MODP": "1"})
for code in ("COMP", "SPX", ".DJI", "SOX"):
    P[f"us_idx_{code.strip('.')}"] = (OV + "inquire-daily-chartprice", "FHKST03030100", {"FID_COND_MRKT_DIV_CODE": "N", "FID_INPUT_ISCD": code, "FID_INPUT_DATE_1": D7, "FID_INPUT_DATE_2": TODAY, "FID_PERIOD_DIV_CODE": "D"})


def main() -> None:
    names = [a for a in sys.argv[1:] if not a.isdigit()] or list(P)
    tm = KISTokenManager()
    token = tm.get_token()
    base = KISConfig.BASE_URL.rstrip("/")
    for name in names:
        path, tr, params = P[name]
        headers = {
            "content-type": "application/json; charset=utf-8",
            "authorization": f"Bearer {token}",
            "appkey": KISConfig.APP_KEY,
            "appsecret": KISConfig.APP_SECRET,
            "tr_id": tr,
            "custtype": "P",
        }
        t = time.time()
        try:
            r = requests.get(base + path, headers=headers, params=params, timeout=15)
            try:
                body = r.json()
            except ValueError:
                body = {"_text": r.text[:500]}
            status = r.status_code
        except requests.RequestException as e:
            body, status = {"_error": repr(e)}, -1
        rec = {"name": name, "tr_id": tr, "path": path, "params": params,
               "http": status, "elapsed": round(time.time() - t, 2),
               "called_at": datetime.now().isoformat(timespec="seconds"),
               "body": body}
        (OUT / f"{name}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1))
        outs = {k: (len(v) if isinstance(v, list) else "obj") for k, v in body.items() if k.startswith("output")}
        print(f"{name:26s} {tr:14s} http={status} rt_cd={body.get('rt_cd')} msg={str(body.get('msg1', body.get('_error', body.get('_text', ''))))[:60]!s} out={outs}")
        time.sleep(0.6)  # 모의투자 rate limit 여유


if __name__ == "__main__":
    main()
