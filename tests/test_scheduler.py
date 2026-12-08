"""start_scheduler() 잡 등록 회귀: 16:30 DB 백업 1개만 등록돼야 한다."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.mark.asyncio
async def test_start_scheduler_registers_only_backup_job():
    import main
    scheduler = main.start_scheduler()
    try:
        jobs = scheduler.get_jobs()
        assert [j.id for j in jobs] == ["daily_auto_backup"]
        fields = {f.name: str(f) for f in jobs[0].trigger.fields}
        assert (fields["hour"], fields["minute"], fields["day_of_week"]) == (
            "16", "30", "mon-fri")
    finally:
        scheduler.shutdown(wait=False)
