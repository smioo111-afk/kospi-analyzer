"""start_scheduler() 잡 등록 회귀: 16:30 백업, 15:45/16:50 한국장, 06:30/08:30 미국장,
월 09:00 데이터 리포 토큰 만료 점검."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _fields(job):
    return {f.name: str(f) for f in job.trigger.fields}


@pytest.mark.asyncio
async def test_start_scheduler_registers_backup_and_snapshot_jobs():
    import main
    scheduler = main.start_scheduler()
    try:
        jobs = {j.id: j for j in scheduler.get_jobs()}
        assert set(jobs) == {"daily_auto_backup", "market_snapshot_1545",
                             "market_snapshot_1650", "us_snapshot_0630",
                             "us_snapshot_0830", "market_data_token_check"}
        for jid, (h, m, dow) in {
                "daily_auto_backup": ("16", "30", "mon-fri"),
                "market_snapshot_1545": ("15", "45", "mon-fri"),
                "market_snapshot_1650": ("16", "50", "mon-fri"),
                "us_snapshot_0630": ("6", "30", "tue-sat"),
                "us_snapshot_0830": ("8", "30", "tue-sat"),
                "market_data_token_check": ("9", "0", "mon")}.items():
            f = _fields(jobs[jid])
            assert (f["hour"], f["minute"], f["day_of_week"]) == (h, m, dow)
        # 수집 잡은 job_id를 넘겨 latest.json generated_by에 기록한다
        for jid in ("market_snapshot_1545", "market_snapshot_1650",
                    "us_snapshot_0630", "us_snapshot_0830"):
            assert jobs[jid].kwargs == {"job_id": jid}
    finally:
        scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_snapshot_jobs_off_when_flag_disabled(monkeypatch):
    import main
    monkeypatch.setattr(main.PipelineConfig, "ENABLE_MARKET_SNAPSHOT", False)
    monkeypatch.setattr(main.PipelineConfig, "ENABLE_US_SNAPSHOT", False)
    monkeypatch.setattr(main.PipelineConfig, "ENABLE_MARKET_DATA_PUSH", False)
    scheduler = main.start_scheduler()
    try:
        assert [j.id for j in scheduler.get_jobs()] == ["daily_auto_backup"]
    finally:
        scheduler.shutdown(wait=False)
