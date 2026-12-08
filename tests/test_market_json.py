"""exporters/market_json.py 테스트. 네트워크·실제 push 없음 (push/pull은 mock)."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collectors.market_snapshot import KST  # noqa: E402
from database.models import Database  # noqa: E402
from exporters import market_json as mj  # noqa: E402

TOKEN = "github_pat_TESTTOKEN_0123456789abcdef"
NOW = datetime(2026, 12, 8, 16, 50, tzinfo=KST)


# ----------------------------------------------------------------------
def _row(d, metric, value, source="KIS", unit="pt", is_final=0, tr="TR/X",
         revised_from=None):
    return {"trade_date": d, "metric": metric, "value": value, "unit": unit,
            "source": source, "tr_code": tr, "collected_at": f"{d}T16:50:00+09:00",
            "is_final": is_final, "revised_from": revised_from, "revised_at": None}


@pytest.fixture
def db_path(tmp_path):
    p = tmp_path / "t.db"
    db = Database(str(p))
    for i in range(12):                                   # 한국 12거래일
        d = f"2026-11-{20 + i:02d}"
        db.upsert_market_daily(_row(d, "kospi_close", 2500.0 + i, is_final=1))
    db.upsert_market_daily(_row("2026-12-08", "kospi_close", 2612.345678))
    db.upsert_market_daily(_row("2026-12-08", "vkospi", None))          # NULL
    db.upsert_market_daily(_row("2026-12-05", "usdkrw_final_0200", 1470.5,
                                unit="원", is_final=1, revised_from=1469.0))
    db.upsert_market_daily(_row("2026-12-07", "us_spx_close", 6800.12, is_final=1))
    db.upsert_market_daily(_row("2026-12-05", "us_spx_close", 6790.0, is_final=1))
    db.upsert_market_daily(_row("2026-12-07", "us_hyg_close", None, unit="USD"))
    for d, v, f in (("2026-12-04", 4.11, 0), ("2026-12-03", 4.10, 1),
                    ("2026-12-02", None, 1)):
        db.upsert_market_daily(_row(d, "fred_dgs10", v, source="FRED", unit="%",
                                    is_final=f, tr="FRED/DGS10"))
    db.close()
    return str(p)


def _real_git(args, cwd, env=None):
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True,
                          text=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    for args in (["init", "-q", "-b", "main"],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                  "--allow-empty", "-m", "init"],
                 ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        assert _real_git(args, r).returncode == 0
    return r


class FakeGit:
    """push/pull만 가짜로, 나머지는 실제 git."""

    def __init__(self, push_results=(0,), stderr=""):
        self.push_results = list(push_results)
        self.stderr = stderr
        self.calls: list[tuple[list[str], dict | None]] = []

    def __call__(self, args, cwd, env=None):
        self.calls.append((list(args), env))
        if args[0] in ("push", "pull"):
            rc = self.push_results.pop(0) if args[0] == "push" and self.push_results \
                else 0
            return subprocess.CompletedProcess(args, rc, "", self.stderr if rc else "")
        return _real_git(args, cwd, env)

    def count(self, cmd):
        return sum(1 for a, _ in self.calls if a[0] == cmd)


def _pub(repo, db_path, git):
    return mj.MarketDataPublisher(repo_path=repo, repo="owner/data", token=TOKEN,
                                  db_path=db_path, git=git)


def _commits(repo):
    return int(_real_git(["rev-list", "--count", "HEAD"], repo).stdout)


# ----------------------------------------------------------------------
def test_latest_schema_required_keys(repo, db_path):
    res = _pub(repo, db_path, FakeGit()).publish("kr 2026-12-08", "market_snapshot_1650",
                                                 now=NOW)
    assert res.error is None and res.pushed
    latest = json.loads((repo / "latest.json").read_text())
    assert set(latest) == {"schema_version", "generated_at", "generated_by",
                           "kr", "us", "fred", "runs"}
    assert latest["schema_version"] == 1
    assert latest["generated_at"] == "2026-12-08T16:50:00+09:00"
    assert latest["generated_by"] == "market_snapshot_1650"
    cell = latest["kr"]["2026-12-08"]["kospi_close"]
    assert set(cell) == {"value", "unit", "source", "tr_code", "collected_at",
                         "is_final", "revised_from"}
    assert cell["value"] == 2612.345678                       # 반올림 없음
    assert latest["kr"]["2026-12-05"]["usdkrw_final_0200"]["revised_from"] == 1469.0
    assert list(latest["us"]) == ["2026-12-07", "2026-12-05"]
    assert "fred_dgs10" not in latest["us"].get("2026-12-04", {})
    assert set(latest["fred"]) == set(mj.FRED_METRICS)
    f = latest["fred"]["fred_dgs10"]
    assert set(f) >= {"latest_obs_date", "lag_trading_days", "stale", "obs"}
    assert f["latest_obs_date"] == "2026-12-04"
    assert f["obs"][0] == {"date": "2026-12-04", "value": 4.11, "is_final": False}
    # DB 미국 거래일 {12-05, 12-07}: (12-04, 12-07] → 2 → stale
    assert (f["lag_trading_days"], f["stale"]) == (2, True)
    assert latest["fred"]["fred_hy_oas"] == {
        "latest_obs_date": None, "lag_trading_days": None, "lag_lower_bound": None,
        "stale": None, "obs": []}
    assert set(latest["runs"]) == {"kr_last", "us_last"}
    # archive
    kr_a = json.loads((repo / "archive/kr/2026-12-08.json").read_text())
    assert kr_a["trade_date"] == "2026-12-08" and "kospi_close" in kr_a["metrics"]
    us_a = json.loads((repo / "archive/us/2026-12-04.json").read_text())
    assert us_a["metrics"] == {} and us_a["fred"]["fred_dgs10"]["value"] == 4.11
    assert _real_git(["log", "-1", "--format=%s"], repo).stdout.strip() == \
        "data: kr 2026-12-08 16:50"


def test_null_values_kept(repo, db_path):
    _pub(repo, db_path, FakeGit()).publish("kr 2026-12-08", "x", now=NOW)
    latest = json.loads((repo / "latest.json").read_text())
    assert "vkospi" in latest["kr"]["2026-12-08"]
    assert latest["kr"]["2026-12-08"]["vkospi"]["value"] is None
    assert latest["us"]["2026-12-07"]["us_hyg_close"]["value"] is None
    obs = latest["fred"]["fred_dgs10"]["obs"]
    assert {"date": "2026-12-02", "value": None, "is_final": True} in obs


def test_window_limited_to_10_trading_days(repo, db_path):
    _pub(repo, db_path, FakeGit()).publish("kr", "x", now=NOW)
    latest = json.loads((repo / "latest.json").read_text())
    days = list(latest["kr"])
    assert len(days) == 10 and days[0] == "2026-12-08"
    assert days == sorted(days, reverse=True)
    assert len(list((repo / "archive/kr").iterdir())) == 10


def test_unchanged_data_still_commits_and_pushes_latest(repo, db_path):
    """DB가 그대로여도 매 실행 latest.json(generated_at·runs)을 commit·push한다.

    브리핑이 generated_at·runs 시각으로 수집기 실행 여부를 감시하기 때문.
    archive 파일은 내용이 같으면 다시 쓰지 않는다.
    """
    git = FakeGit()
    p = _pub(repo, db_path, git)
    assert p.publish("kr", "a", now=NOW).committed
    n = _commits(repo)
    archive_before = (repo / "archive/kr/2026-12-08.json").read_text()
    later = NOW + timedelta(minutes=5)
    rep = SimpleNamespace(run_at=later, trade_date="20261208",
                          succeeded=["kospi_close"], failed={})
    res = p.publish("kr", "market_snapshot_1650", now=later,
                    runs_update={"kr_last": mj.kr_run_summary(rep, "market_snapshot_1650")})
    assert res.changed == ["latest.json"] and res.committed and res.pushed
    assert _commits(repo) == n + 1 and git.count("push") == 2
    latest = json.loads((repo / "latest.json").read_text())
    assert latest["generated_at"] == "2026-12-08T16:55:00+09:00"
    assert latest["generated_by"] == "market_snapshot_1650"
    assert latest["runs"]["kr_last"]["at"] == "2026-12-08T16:55:00+09:00"
    assert (repo / "archive/kr/2026-12-08.json").read_text() == archive_before


def test_same_second_rerun_still_commits(repo, db_path):
    git = FakeGit()
    p = _pub(repo, db_path, git)
    p.publish("kr", "a", now=NOW)
    n = _commits(repo)
    res = p.publish("kr", "a", now=NOW)          # 바이트까지 같은 latest.json
    assert res.committed and res.pushed and _commits(repo) == n + 1


def test_runs_carried_forward_between_jobs(repo, db_path):
    p = _pub(repo, db_path, FakeGit())
    kr_rep = SimpleNamespace(run_at=NOW, trade_date="20261208",
                             succeeded=["kospi_close"], failed={"vkospi": "데이터 없음"})
    p.publish("kr", "market_snapshot_1650", now=NOW,
              runs_update={"kr_last": mj.kr_run_summary(kr_rep, "market_snapshot_1650")})
    us_rep = SimpleNamespace(run_at=NOW, ref_date="20261207", holiday=False,
                             succeeded=["us_spx_close"], failed={},
                             us_dates=["20261203", "20261204", "20261205", "20261207"])
    p.publish("us", "us_snapshot_0630", now=NOW + timedelta(hours=14),
              runs_update={"us_last": mj.us_run_summary(us_rep, "us_snapshot_0630")})
    runs = json.loads((repo / "latest.json").read_text())["runs"]
    assert runs["kr_last"]["failed_metrics"] == ["vkospi"]
    assert runs["kr_last"]["succeeded_count"] == 1
    assert runs["us_last"]["ref_date"] == "2026-12-07"
    # 달력에 12-05가 있으므로 lag = 2 (12-05, 12-07), 하한값 아님
    f = json.loads((repo / "latest.json").read_text())["fred"]["fred_dgs10"]
    assert (f["lag_trading_days"], f["lag_lower_bound"]) == (2, False)


def test_invalid_json_writes_nothing():
    with pytest.raises(ValueError):
        mj.serialize({"v": float("nan")})


def test_write_files_all_or_nothing(tmp_path):
    with pytest.raises(ValueError):
        mj.write_files(tmp_path, {"a.json": {"v": 1}, "b.json": {"v": float("inf")}})
    assert list(tmp_path.iterdir()) == []


def test_push_retry_then_success(repo, db_path):
    git = FakeGit(push_results=(1, 0), stderr="fatal: unable to access")
    res = _pub(repo, db_path, git).publish("kr", "x", now=NOW)
    assert res.pushed and res.error is None
    assert git.count("push") == 2 and git.count("pull") == 1


@pytest.mark.asyncio
async def test_push_failure_sends_telegram_warning(repo, db_path, monkeypatch):
    from config.settings import PipelineConfig
    monkeypatch.setattr(PipelineConfig, "ENABLE_MARKET_DATA_PUSH", True)
    git = FakeGit(push_results=(1, 1), stderr="fatal: Authentication failed")
    sent = []

    async def notify(text):
        sent.append(text)

    rep = SimpleNamespace(run_at=NOW, trade_date="20261208", succeeded=[], failed={})
    res = await mj.publish_after_run("kr", "market_snapshot_1650", rep,
                                     publisher=_pub(repo, db_path, git), notify=notify)
    assert git.count("push") == 2 and not res.pushed and res.committed
    assert sent == [f"데이터 리포 push 실패: {res.error}"]
    assert "Authentication failed" in sent[0]

    # 다음 실행: 새 커밋과 함께 지난 실패분도 push된다
    git2 = FakeGit()
    res2 = _pub(repo, db_path, git2).publish("kr", "x", now=NOW + timedelta(minutes=1))
    assert res2.changed == ["latest.json"] and res2.pushed and git2.count("push") == 1
    assert int(_real_git(["rev-list", "--count", "origin/main..HEAD"], repo).stdout) == 0


@pytest.mark.asyncio
async def test_token_never_in_logs_errors_or_telegram(repo, db_path, caplog):
    caplog.set_level(logging.DEBUG)
    git = FakeGit(push_results=(1, 1),
                  stderr=f"fatal: could not read https://x-access-token:{TOKEN}@github.com")
    sent = []

    async def notify(text):
        sent.append(text)

    res = await mj.publish_after_run("kr", "j", None, publisher=_pub(repo, db_path, git),
                                     notify=notify)
    assert res.error and "***" in res.error
    assert TOKEN not in res.error
    assert TOKEN not in caplog.text and TOKEN not in "".join(sent)
    # 토큰은 remote URL·.git/config에 없고, push 프로세스 환경변수로만 전달
    assert TOKEN not in (repo / ".git" / "config").read_text()
    for args, env in git.calls:
        assert TOKEN not in " ".join(args)
        if args[0] == "push":
            assert env["MARKET_DATA_REPO_TOKEN"] == TOKEN
            assert env["GIT_ASKPASS"] and env["GIT_TERMINAL_PROMPT"] == "0"
            assert TOKEN not in Path(env["GIT_ASKPASS"]).name


def test_logger_filter_redacts(monkeypatch, caplog):
    monkeypatch.setattr(mj.MarketDataConfig, "TOKEN", TOKEN)
    caplog.set_level(logging.INFO)
    mj.logger.warning("oops %s", f"https://{TOKEN}@github.com")
    assert TOKEN not in caplog.text and "***" in caplog.text


def test_parse_expiration_header():
    assert mj.parse_expiration("2027-12-07 15:00:00 UTC") == \
        datetime(2027, 12, 7, 15, tzinfo=timezone.utc)
    assert mj.parse_expiration(None) is None
    assert mj.parse_expiration("garbage") is None


def test_expiry_notice_thresholds():
    exp = datetime(2027, 12, 7, 15, tzinfo=timezone.utc)
    assert mj.expiry_notice(exp, exp - timedelta(days=31)) is None
    assert mj.expiry_notice(exp, exp - timedelta(days=30, hours=1)) is None
    msg = mj.expiry_notice(exp, exp - timedelta(days=29, hours=1))
    assert msg and "D-29" in msg and "2027-12-08 00:00 KST" in msg
    assert "만료됨" in mj.expiry_notice(exp, exp + timedelta(hours=1))
    assert mj.expiry_notice(None, exp) is None


@pytest.mark.asyncio
async def test_scheduled_token_check_notifies_when_near():
    exp = datetime(2027, 12, 7, 15, tzinfo=timezone.utc)
    sent = []

    async def notify(t):
        sent.append(t)

    far = await mj.scheduled_token_expiry_check(
        now=exp - timedelta(days=100), fetch=lambda: exp, notify=notify)
    assert far is None and sent == []
    near = await mj.scheduled_token_expiry_check(
        now=exp - timedelta(days=10), fetch=lambda: exp, notify=notify)
    assert sent == [near] and "D-10" in near


@pytest.mark.asyncio
async def test_scheduled_token_check_fetch_error_is_silent(caplog, monkeypatch):
    def boom():
        raise RuntimeError(f"GitHub API 네트워크 오류 {TOKEN}")

    sent = []

    async def notify(t):
        sent.append(t)

    # 다른 테스트가 config.settings를 reload하므로 mj가 쥔 클래스를 직접 패치
    monkeypatch.setattr(mj.MarketDataConfig, "TOKEN", TOKEN)
    assert await mj.scheduled_token_expiry_check(fetch=boom, notify=notify) is None
    assert sent == [] and TOKEN not in caplog.text
