"""start_scheduler() 잡 등록 회귀: 16:30 DB 백업 + 15:45/16:50 한국장 마감 수집."""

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
                             "market_snapshot_1650"}
        for jid, (h, m) in {"daily_auto_backup": ("16", "30"),
                            "market_snapshot_1545": ("15", "45"),
                            "market_snapshot_1650": ("16", "50")}.items():
            f = _fields(jobs[jid])
            assert (f["hour"], f["minute"], f["day_of_week"]) == (h, m, "mon-fri")
    finally:
        scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_snapshot_jobs_off_when_flag_disabled(monkeypatch):
    import main
    monkeypatch.setattr(main.PipelineConfig, "ENABLE_MARKET_SNAPSHOT", False)
    scheduler = main.start_scheduler()
    try:
        assert [j.id for j in scheduler.get_jobs()] == ["daily_auto_backup"]
    finally:
        scheduler.shutdown(wait=False)
