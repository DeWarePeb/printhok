"""Put a Prusa's spool slots back after a restart.

A PrusaLink printer has nowhere to store what is loaded, so the slots — the
external one, or one per tool on a toolchanger — live on ``PrusaLinkClient``
and are gone with it. The inventory's assignments are in the database; this
fills the slots from them when the printer is connected again.
"""

from __future__ import annotations

import logging

from sqlalchemy import select

from backend.app.services.prusalink_client import PrusaLinkClient

logger = logging.getLogger(__name__)


async def restore_slots(client: PrusaLinkClient, printer_id: int) -> int:
    """Fill ``client``'s slots from the printer's spool assignments; how many were filled."""
    from backend.app.core.database import async_session
    from backend.app.models.spool import Spool
    from backend.app.models.spool_assignment import SpoolAssignment

    async with async_session() as db:
        rows = (
            await db.execute(
                select(SpoolAssignment, Spool)
                .join(Spool, Spool.id == SpoolAssignment.spool_id)
                .where(SpoolAssignment.printer_id == printer_id)
            )
        ).all()

    restored = 0
    for assignment, spool in rows:
        # The fingerprint is what the slot showed when the spool was assigned.
        tray_type = assignment.fingerprint_type or spool.material or ""
        if client.ams_set_filament_setting(
            ams_id=assignment.ams_id,
            tray_id=assignment.tray_id,
            tray_info_idx=spool.slicer_filament or "",
            tray_type=tray_type,
            tray_sub_brands=" ".join(part for part in (spool.material, spool.subtype) if part),
            tray_color=assignment.fingerprint_color or spool.rgba or "",
            nozzle_temp_min=spool.nozzle_temp_min or 0,
            nozzle_temp_max=spool.nozzle_temp_max or 0,
        ):
            restored += 1
    if restored:
        logger.info("[Printer %s] Restored %d spool slot(s) from the inventory", printer_id, restored)
    return restored
