"""market_daily → JSON → 데이터 리포(MARKET_DATA_REPO) push.

각 수집 잡(한국장 15:45·16:50, 미국장 06:30·08:30)이 끝난 직후 호출된다.

생성 파일 (데이터 리포 루트 기준):
  latest.json              브리핑이 매일 읽는 고정 파일
      kr   최근 10 한국 거래일 × metric (collectors.market_snapshot.METRICS)
      us   최근 10 미국 거래일 × metric (collectors.us_snapshot.KIS_METRICS)
      fred 시리즈별 최신 관측일·lag·stale + 최근 10개 관측치
      runs 마지막 한국장/미국장 수집 결과 (다른 잡의 값은 기존 파일에서 이어받음)
  archive/kr/YYYY-MM-DD.json   한국 거래일 하루치
  archive/us/YYYY-MM-DD.json   미국 거래일 하루치 (KIS 종목·지수 + 그 날짜 FRED 관측치)

규칙:
  - 값은 DB 원본 그대로 (반올림·단위 환산 없음). NULL은 "value": null로 남긴다.
  - 쓰기 전 json.loads로 재검증. 실패하면 아무 파일도 쓰지 않고 push 안 함.
  - generated_at·generated_by·runs.*.at 만 다른 경우 "내용 같음"으로 보고
    파일을 다시 쓰지 않는다. 바뀐 파일이 없으면 commit 생략.

토큰:
  remote URL·.git/config에 저장하지 않는다. push할 때만 GIT_ASKPASS 스크립트
  (토큰은 스크립트가 아니라 git 프로세스 환경변수에만 있음)로 넘긴다. git 출력·
  예외 메시지·로그·텔레그램 문자열은 redact()로 토큰을 가린다.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import subprocess
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from collectors import market_snapshot as kr_mod
from collectors import us_snapshot as us_mod
from collectors.market_snapshot import KST
from config.settings import DBConfig, MarketDataConfig

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
LATEST = "latest.json"
ARCHIVE_KR = "archive/kr"
ARCHIVE_US = "archive/us"

KR_METRICS = frozenset(kr_mod.METRIC_BY_NAME)
US_METRICS = frozenset(m.name for m in us_mod.KIS_METRICS)
FRED_METRICS = tuple(m.name for m in us_mod.FRED_METRICS)

_VOLATILE_TOP = ("generated_at", "generated_by")
GIT_TIMEOUT_SEC = 120
_ASKPASS = '#!/bin/sh\ncase "$1" in\n  Username*) echo x-access-token ;;\n' \
           '  *) printf \'%s\\n\' "$MARKET_DATA_REPO_TOKEN" ;;\nesac\n'


# ======================================================================
# 토큰 마스킹
# ======================================================================
def redact(text: Any, secrets: tuple[str, ...] = ()) -> str:
    """문자열에서 토큰을 *** 로 가린다 (기본: MarketDataConfig.TOKEN)."""
    s = str(text)
    for sec in secrets or (MarketDataConfig.TOKEN,):
        if sec:
            s = s.replace(sec, "***")
    return s


class _RedactFilter(logging.Filter):
    """이 모듈 로그 레코드의 최종 메시지에서 토큰을 지운다 (이중 안전장치)."""

    def filter(self, record: logging.LogRecord) -> bool:
        tok = MarketDataConfig.TOKEN
        if tok:
            msg = record.getMessage()
            if tok in msg:
                record.msg, record.args = redact(msg, (tok,)), ()
        return True


logger.addFilter(_RedactFilter())


class PushError(RuntimeError):
    """git 실패. 메시지는 이미 마스킹되어 있다."""


# ======================================================================
# DB → dict
# ======================================================================
def _rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT trade_date, metric, value, unit, source, tr_code, collected_at, "
        "is_final, revised_from FROM market_daily").fetchall()


def _cell(r: sqlite3.Row) -> dict:
    return {
        "value": r["value"], "unit": r["unit"], "source": r["source"],
        "tr_code": r["tr_code"], "collected_at": r["collected_at"],
        "is_final": bool(r["is_final"]), "revised_from": r["revised_from"],
    }


def _by_date(rows, names) -> dict[str, dict[str, dict]]:
    """{거래일: {metric: cell}} 최신 거래일 먼저, metric 이름순."""
    out: dict[str, dict[str, dict]] = {}
    for r in rows:
        if r["metric"] in names:
            out.setdefault(r["trade_date"], {})[r["metric"]] = _cell(r)
    return {d: dict(sorted(out[d].items())) for d in sorted(out, reverse=True)}


def _iso(yyyymmdd: str) -> str:
    return f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:]}"


def _fred_block(rows, us_dates: list[str], ref_date: Optional[str],
                window: int) -> dict:
    """FRED 시리즈별 latest_obs_date / lag / stale / 최근 window개 관측치.

    lag은 수집기(UsRunReport.fred_lag)와 같은 정의: (관측일, 기준일] 구간의
    미국 거래일 수. 거래일 목록 = DB 미국 거래일 ∪ 마지막 미국장 실행의 KIS
    지수 날짜. 관측일이 목록보다 오래되면 하한값(lag_lower_bound=true).
    """
    series: dict[str, list[sqlite3.Row]] = {m: [] for m in FRED_METRICS}
    for r in rows:
        if r["metric"] in series:
            series[r["metric"]].append(r)
    out = {}
    for m in FRED_METRICS:
        obs = sorted(series[m], key=lambda r: r["trade_date"], reverse=True)
        with_val = [r["trade_date"] for r in obs if r["value"] is not None]
        latest = with_val[0] if with_val else None
        lag = lower = stale = None
        if latest and ref_date and us_dates:
            lag = sum(1 for d in us_dates if latest < d <= ref_date)
            lower = latest < min(us_dates)
            stale = lag >= us_mod.STALE_LAG
        out[m] = {
            "latest_obs_date": latest, "lag_trading_days": lag,
            "lag_lower_bound": lower, "stale": stale,
            "obs": [{"date": r["trade_date"], "value": r["value"],
                     "is_final": bool(r["is_final"])} for r in obs[:window]],
        }
    return out


def build_payloads(
    conn: sqlite3.Connection,
    generated_at: str,
    generated_by: str,
    runs: dict,
    window: int = MarketDataConfig.WINDOW_DAYS,
) -> dict[str, dict]:
    """{리포 상대경로: JSON 객체}. latest.json + 창 안 거래일 archive 파일들."""
    rows = _rows(conn)
    kr = _by_date(rows, KR_METRICS)
    us = _by_date(rows, US_METRICS)
    kr_win = dict(list(kr.items())[:window])
    us_win = dict(list(us.items())[:window])

    us_last = runs.get("us_last") or {}
    cal = set(us) | set(us_last.get("us_calendar") or [])
    ref = us_last.get("ref_date") or (max(us) if us else None)
    fred = _fred_block(rows, sorted(cal), ref, window)

    head = {"schema_version": SCHEMA_VERSION, "generated_at": generated_at,
            "generated_by": generated_by}
    files: dict[str, dict] = {
        LATEST: {**head, "kr": kr_win, "us": us_win, "fred": fred, "runs": runs},
    }
    for d, metrics in kr_win.items():
        files[f"{ARCHIVE_KR}/{d}.json"] = {
            **head, "market": "kr", "trade_date": d, "metrics": metrics}

    fred_by_date: dict[str, dict[str, dict]] = {}
    for r in rows:
        if r["metric"] in FRED_METRICS:
            fred_by_date.setdefault(r["trade_date"], {})[r["metric"]] = _cell(r)
    fred_dates = {o["date"] for v in fred.values() for o in v["obs"]}
    for d in sorted(set(us_win) | fred_dates, reverse=True):
        files[f"{ARCHIVE_US}/{d}.json"] = {
            **head, "market": "us", "trade_date": d,
            "metrics": us_win.get(d) or us.get(d) or {},
            "fred": dict(sorted((fred_by_date.get(d) or {}).items()))}
    return files


# ======================================================================
# 직렬화·비교
# ======================================================================
def serialize(obj: dict) -> str:
    """JSON 문자열. NaN/Infinity 금지, 재파싱해 원본과 같은지 확인."""
    text = json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if json.loads(text) != obj:
        raise ValueError("JSON 재검증 불일치")
    return text


def _stable(obj: dict) -> dict:
    """비교용: 실행 시각 성격의 키를 뺀 사본."""
    o = {k: v for k, v in obj.items() if k not in _VOLATILE_TOP}
    if isinstance(o.get("runs"), dict):
        o["runs"] = {k: ({kk: vv for kk, vv in v.items() if kk != "at"}
                         if isinstance(v, dict) else v)
                     for k, v in o["runs"].items()}
    return o


def same_content(old_text: Optional[str], new_obj: dict) -> bool:
    if old_text is None:
        return False
    try:
        old = json.loads(old_text)
    except ValueError:
        return False
    return isinstance(old, dict) and _stable(old) == _stable(new_obj)


def write_files(repo: Path, files: dict[str, dict]) -> list[str]:
    """검증 후 내용이 바뀐 파일만 쓴다. 바뀐 경로 목록 반환.

    모든 파일을 먼저 직렬화·검증한 뒤에 쓰기 시작한다 (하나라도 실패하면 0개).
    """
    texts = {rel: serialize(obj) for rel, obj in files.items()}
    changed = []
    for rel, text in texts.items():
        p = repo / rel
        old = p.read_text(encoding="utf-8") if p.exists() else None
        if same_content(old, files[rel]):
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        json.loads(tmp.read_text(encoding="utf-8"))   # 디스크 기준 재검증
        os.replace(tmp, p)
        changed.append(rel)
    return changed


def load_runs(repo: Path) -> dict:
    """기존 latest.json의 runs (없거나 깨졌으면 빈 값)."""
    p = repo / LATEST
    try:
        runs = json.loads(p.read_text(encoding="utf-8")).get("runs") or {}
    except (OSError, ValueError, AttributeError):
        runs = {}
    return {"kr_last": runs.get("kr_last"), "us_last": runs.get("us_last")}


def kr_run_summary(rep, job_id: str) -> dict:
    return {"at": rep.run_at.isoformat(timespec="seconds"), "job": job_id,
            "trade_date": _iso(rep.trade_date) if rep.trade_date else None,
            "succeeded_count": len(rep.succeeded),
            "failed_metrics": sorted(rep.failed)}


def us_run_summary(rep, job_id: str) -> dict:
    return {"at": rep.run_at.isoformat(timespec="seconds"), "job": job_id,
            "ref_date": _iso(rep.ref_date) if rep.ref_date else None,
            "holiday": rep.holiday,
            "succeeded_count": len(rep.succeeded),
            "failed_metrics": sorted(rep.failed),
            "us_calendar": [_iso(d) for d in rep.us_dates]}


# ======================================================================
# git
# ======================================================================
GitRunner = Callable[[list[str], Path, Optional[dict]], subprocess.CompletedProcess]


def _run_git(args: list[str], cwd: Path, env: Optional[dict] = None
             ) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "credential.helper=", "-c", "http.lowSpeedLimit=1000",
         "-c", "http.lowSpeedTime=30", *args],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=GIT_TIMEOUT_SEC)


@dataclass
class PublishResult:
    changed: list[str] = field(default_factory=list)
    committed: bool = False
    pushed: bool = False
    commit_message: Optional[str] = None
    error: Optional[str] = None          # 마스킹된 사유 요약


class MarketDataPublisher:
    """export → commit → push (실패 시 1회 재시도)."""

    def __init__(self, repo_path: str | Path = MarketDataConfig.LOCAL_PATH,
                 repo: str = MarketDataConfig.REPO,
                 token: str = MarketDataConfig.TOKEN,
                 db_path: str = DBConfig.DB_PATH,
                 branch: str = MarketDataConfig.BRANCH,
                 git: GitRunner = _run_git) -> None:
        self.path = Path(repo_path)
        self.repo = repo
        self.token = token
        self.db_path = db_path
        self.branch = branch
        self._git_runner = git

    # --------------------------------------------------------------
    def _mask(self, s: Any) -> str:
        return redact(s, (self.token,))

    def _git(self, *args: str, env: Optional[dict] = None) -> str:
        try:
            cp = self._git_runner(list(args), self.path, env)
        except subprocess.TimeoutExpired:
            raise PushError(f"git {args[0]} 시간 초과") from None
        except OSError as e:
            raise PushError(f"git {args[0]} 실행 불가: {self._mask(e)}") from None
        if cp.returncode != 0:
            err = (cp.stderr or cp.stdout or "").strip().splitlines()
            raise PushError(f"git {args[0]} 실패: "
                            + self._mask(err[-1] if err else f"rc={cp.returncode}")[:200])
        return self._mask(cp.stdout or "")

    def _push_env(self, askpass: str) -> dict:
        env = dict(os.environ)
        env.update({"GIT_ASKPASS": askpass, "GIT_TERMINAL_PROMPT": "0",
                    "MARKET_DATA_REPO_TOKEN": self.token})
        return env

    def _push(self) -> None:
        url = f"https://github.com/{self.repo}.git"   # 토큰 없는 URL
        with tempfile.TemporaryDirectory(prefix="mdr-") as td:
            ap = Path(td) / "askpass.sh"
            ap.write_text(_ASKPASS)
            ap.chmod(stat.S_IRWXU)
            env = self._push_env(str(ap))
            try:
                self._git("push", url, f"HEAD:{self.branch}", env=env)
                return
            except PushError as first:
                logger.warning("market_json: push 실패, 1회 재시도: %s", first)
            # 재시도: 원격이 앞서 있을 수 있으므로 rebase 후 push
            self._git("pull", "--rebase", url, self.branch, env=env)
            self._git("push", url, f"HEAD:{self.branch}", env=env)

    def _unpushed(self) -> bool:
        """origin/<branch>보다 앞선 로컬 커밋이 있으면 True (지난 push 실패분)."""
        try:
            out = self._git("rev-list", "--count", f"origin/{self.branch}..HEAD")
            return int(out.strip() or "0") > 0
        except (PushError, ValueError):
            return False

    # --------------------------------------------------------------
    def publish(self, label: str, generated_by: str,
                runs_update: Optional[dict] = None,
                now: Optional[datetime] = None) -> PublishResult:
        """label: 커밋 메시지용 'kr 2026-12-08' / 'us 2026-12-07' / 'manual 2026-12-08'."""
        now = (now or datetime.now(KST)).astimezone(KST)
        res = PublishResult()
        try:
            if not (self.repo and self.token):
                raise PushError("MARKET_DATA_REPO/TOKEN 미설정")
            if not (self.path / ".git").is_dir():
                raise PushError(f"로컬 사본 없음: {self.path}")
            runs = load_runs(self.path)
            runs.update(runs_update or {})
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
            try:
                files = build_payloads(conn, now.isoformat(timespec="seconds"),
                                       generated_by, runs)
            finally:
                conn.close()
            res.changed = write_files(self.path, files)
            if res.changed:
                self._git("add", "--", *res.changed)
                res.commit_message = f"data: {label} {now.strftime('%H:%M')}"
                self._git("-c", "user.name=kospi-analyzer",
                          "-c", "user.email=kospi-analyzer@users.noreply.github.com",
                          "commit", "-q", "-m", res.commit_message)
                res.committed = True
            elif not self._unpushed():
                logger.info("market_json: 내용 변경 없음 → commit·push 생략")
                return res
            self._push()
            # 원격 추적 ref를 push한 커밋으로 맞춘다 (다음 실행의 미push 판정용)
            self._git("update-ref", f"refs/remotes/origin/{self.branch}", "HEAD")
            res.pushed = True
            logger.info("market_json: push 완료 (%s, 파일 %d)",
                        res.commit_message or "미push 커밋", len(res.changed))
        except PushError as e:
            res.error = str(e)
        except Exception as e:   # JSON 검증 실패·DB 오류 등
            res.error = self._mask(f"{type(e).__name__}: {e}")[:200]
        if res.error:
            logger.warning("market_json: %s", res.error)
        return res


# ======================================================================
# 토큰 만료
# ======================================================================
def parse_expiration(header: Optional[str]) -> Optional[datetime]:
    """'2027-12-07 15:00:00 UTC' → aware datetime. 없거나 형식이 다르면 None."""
    if not header:
        return None
    s = header.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S UTC", "%Y-%m-%d %H:%M:%S %z"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def fetch_token_expiration(repo: str = MarketDataConfig.REPO,
                           token: str = MarketDataConfig.TOKEN,
                           timeout: float = 15) -> Optional[datetime]:
    """GitHub API 응답 헤더 github-authentication-token-expiration을 읽는다."""
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}",
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github+json",
                 "User-Agent": "market-data-exporter"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return parse_expiration(r.headers.get("github-authentication-token-expiration"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"GitHub API HTTP {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(redact(f"GitHub API 네트워크 오류: {e}", (token,))) from None


def expiry_notice(expiration: Optional[datetime], now: datetime,
                  warn_days: int = MarketDataConfig.TOKEN_EXPIRY_WARN_DAYS
                  ) -> Optional[str]:
    """만료 warn_days일 전부터 알림 문구. 그 전이거나 만료일 모르면 None."""
    if expiration is None:
        return None
    left = expiration - now
    exp_kst = expiration.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")
    if left.total_seconds() <= 0:
        return f"⛔ 데이터 리포 토큰 만료됨 ({exp_kst}) — 재발급 필요"
    days = left.days
    if days >= warn_days:
        return None
    return f"⚠️ 데이터 리포 토큰 만료 예정: {exp_kst} (D-{days}) — 재발급 필요"


# ======================================================================
# 스케줄 진입점
# ======================================================================
async def publish_after_run(kind: str, job_id: str, rep=None,
                            publisher: Optional[MarketDataPublisher] = None,
                            notify=None) -> Optional[PublishResult]:
    """수집 잡 직후 호출. kind: 'kr' | 'us'. 실패해도 예외를 올리지 않는다."""
    import asyncio
    from config.settings import PipelineConfig

    if not PipelineConfig.ENABLE_MARKET_DATA_PUSH:
        return None
    if publisher is None and not (MarketDataConfig.REPO and MarketDataConfig.TOKEN):
        logger.info("market_json: MARKET_DATA_REPO/TOKEN 미설정 → export 생략")
        return None
    pub = publisher or MarketDataPublisher()
    runs_update, label = {}, f"{kind} {datetime.now(KST):%Y-%m-%d}"
    if rep is not None:
        if kind == "kr":
            runs_update["kr_last"] = kr_run_summary(rep, job_id)
            if rep.trade_date:
                label = f"kr {_iso(rep.trade_date)}"
        else:
            runs_update["us_last"] = us_run_summary(rep, job_id)
            if rep.ref_date:
                label = f"us {_iso(rep.ref_date)}"
    res = await asyncio.to_thread(pub.publish, label, job_id, runs_update)
    if res.error:
        if notify is None:
            from bot.telegram_bot import KOSPIBot
            notify = KOSPIBot().send_message
        await notify(f"데이터 리포 push 실패: {res.error}")
    return res


async def scheduled_token_expiry_check(now: Optional[datetime] = None,
                                       fetch=None,
                                       notify=None) -> Optional[str]:
    """월요일 잡: 만료 30일 전부터 텔레그램 알림."""
    import asyncio

    if fetch is None:
        if not (MarketDataConfig.REPO and MarketDataConfig.TOKEN):
            return None
        fetch = fetch_token_expiration
    now = now or datetime.now(KST)
    try:
        exp = await asyncio.to_thread(fetch)
    except Exception as e:
        logger.warning("market_json: 토큰 만료일 조회 실패: %s", redact(e))
        return None
    logger.info("market_json: 데이터 리포 토큰 만료 %s", exp)
    text = expiry_notice(exp, now)
    if text:
        if notify is None:
            from bot.telegram_bot import KOSPIBot
            notify = KOSPIBot().send_message
        await notify(text)
    return text


def main() -> None:
    """수동 1회 export + push: python -m exporters.market_json"""
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    res = MarketDataPublisher().publish(f"manual {datetime.now(KST):%Y-%m-%d}",
                                        "manual")
    print(f"changed={len(res.changed)} committed={res.committed} "
          f"pushed={res.pushed} error={res.error}")


if __name__ == "__main__":
    main()
