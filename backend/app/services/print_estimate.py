"""The printer's own time estimate, for an archive that has no 3MF to read it from.

The print-start handler stores ``mc_remaining_time`` on such an archive, but the
printer has often not published it yet at that moment: of one X2D's prints more
than half were left without. The estimate follows within the first percents, and
the usage tracker needs it to tell whether a same-named file is this print's.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.archive import PrintArchive

logger = logging.getLogger(__name__)

# Past the halfway point the percentage's rounding weighs too heavily in what is
# left, and a restart that late is the only way to get here without an estimate.
_LAST_USABLE_PERCENT = 50


async def record_late_estimate(db: AsyncSession, printer_id: int, percent: int, remaining_minutes: int | None) -> bool:
    """Store the full print time on the printer's running, file-less archive.

    Only fills an empty value. Returns whether it did.
    """
    if not remaining_minutes or remaining_minutes <= 0 or not 1 <= percent <= _LAST_USABLE_PERCENT:
        return False

    result = await db.execute(
        select(PrintArchive)
        .where(PrintArchive.printer_id == printer_id)
        .where(PrintArchive.status == "printing")
        .order_by(PrintArchive.id.desc())
        .limit(1)
    )
    archive = result.scalar_one_or_none()
    if archive is None or archive.file_path or archive.print_time_seconds:
        return False

    # Bambu's percentage is a share of the time, so what is left scales back up.
    seconds = round(remaining_minutes * 60 * 100 / (100 - percent))
    archive.print_time_seconds = seconds
    await db.commit()
    logger.info(
        "Archive %s: print time %d min, from the printer's estimate at %d%%",
        archive.id,
        seconds // 60,
        percent,
    )
    return True
