"""An xTool laser's jobs stay out of the print statistics.

The M2's first jobs (2026-12-17) went into /archives/stats, which the shop
cockpit reads for print counts, hours and the failure rate it gives
Filaquote: a cancelled laser job counted as a failed print. The jobs stay in
the archive; the statistics are about prints.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from httpx import AsyncClient

from backend.app.models.print_log import PrintLogEntry

BASE = datetime(2026, 12, 17, 10, 0, 0)


def _run(printer_id, status, hours=1.0, **over):
    values = {
        "printer_id": printer_id,
        "printer_name": f"printer {printer_id}",
        "status": status,
        "started_at": BASE,
        "completed_at": BASE + timedelta(hours=hours),
        "duration_seconds": int(hours * 3600),
        "filament_used_grams": 0.0,
        "cost": 0.0,
    }
    values.update(over)
    return PrintLogEntry(**values)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_laser_jobs_are_not_prints(async_client: AsyncClient, db_session, printer_factory):
    kees = await printer_factory(name="Kees")
    m2 = await printer_factory(name="M2", provider="xtool", model="xTool M2")
    db_session.add_all(
        [
            _run(kees.id, "completed", 2.0, filament_used_grams=120.0, cost=2.5),
            _run(kees.id, "failed", 1.0, filament_used_grams=30.0, cost=0.5),
            _run(m2.id, "completed", 0.5),
            _run(m2.id, "aborted", 0.1),
            # Eddy: deleted with its history kept, so no printer id any more.
            _run(None, "completed", 3.0, printer_name="Eddy", filament_used_grams=200.0, cost=4.0),
        ]
    )
    await db_session.commit()

    stats = (await async_client.get("/api/v1/archives/stats")).json()

    assert stats["total_prints"] == 3
    assert stats["successful_prints"] == 2
    # The aborted laser job is not a failed print.
    assert stats["failed_prints"] == 1
    assert stats["total_filament_grams"] == pytest.approx(350.0)
    assert str(m2.id) not in stats["prints_by_printer"]
    assert stats["prints_by_printer"][str(kees.id)] == 2


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_printer_without_a_laser_next_to_it_is_unchanged(
    async_client: AsyncClient, db_session, printer_factory
):
    kees = await printer_factory(name="Kees")
    db_session.add_all([_run(kees.id, "completed"), _run(kees.id, "cancelled")])
    await db_session.commit()

    stats = (await async_client.get("/api/v1/archives/stats")).json()

    assert stats["total_prints"] == 2
    assert stats["cancelled_prints"] == 1
