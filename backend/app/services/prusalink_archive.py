"""Give a print on a Prusa a real archive.

Every print on a PrusaLink printer is started outside Bambuddy — from the
slicer, Prusa Connect or the printer's own screen — so the print-start
handler always creates a "fallback" archive with no file. This fetches the
file being printed back over PrusaLink, stores it under the archive directory
like a 3MF would be, and fills print time, filament and colour from the
slicer's metadata, so the archive card, the usage tracker and the cost
figures see the same data a Bambu or Klipper print has.

The Klipper counterpart is ``klipper_archive.py``; the difference is the
format. A Prusa is normally fed binary G-code, read by ``bgcode_metadata``.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from pathlib import Path

from sqlalchemy import select

from backend.app.core.config import settings
from backend.app.core.database import async_session
from backend.app.models.archive import PrintArchive
from backend.app.services.bgcode_metadata import is_bgcode, parse_bgcode_metadata
from backend.app.services.gcode_metadata import parse_gcode_metadata
from backend.app.services.prusalink_client import PrusaLinkClient

logger = logging.getLogger(__name__)

_SAFE = re.compile(r"[^A-Za-z0-9._ -]+")
_PRINT_SUFFIXES = (".bgcode", ".gcode", ".bgc", ".gco", ".gc", ".g")


def _archive_name(display_name: str | None, download_ref: str) -> str:
    """A safe file name for the stored copy.

    Prefers the name the user gave the file. The download path ends in the
    printer's 8.3 short name (``BENCHY~1.BGC``), which is what the file is
    fetched by but not what anyone would recognise in the archive.
    """
    candidate = (display_name or "").strip() or download_ref.rsplit("/", 1)[-1]
    base = _SAFE.sub("_", candidate.rsplit("/", 1)[-1]).strip()
    if not base or base.strip(".") == "":
        # "." and ".." survive the character filter and would make the join
        # climb out of the archive directory.
        base = "print.bgcode"
    return base


def _stem(base: str) -> str:
    lower = base.lower()
    for suffix in _PRINT_SUFFIXES:
        if lower.endswith(suffix):
            return base[: -len(suffix)] or base
    return base


async def attach_print_file_to_archive(printer_manager, printer_id: int, archive_id: int) -> bool:
    """Fetch the file this printer is printing and attach it to ``archive_id``.

    Returns True when the archive now has a file. Safe to call for any
    printer: a client that is not PrusaLink, a job with no file and a failed
    download all leave the archive as it was.
    """
    client = printer_manager.get_client(printer_id)
    if not isinstance(client, PrusaLinkClient):
        return False
    download_ref = client.last_download_ref
    if not download_ref:
        logger.info("PrusaLink archive: printer %s reported no file for archive %s", printer_id, archive_id)
        return False

    try:
        content = await asyncio.to_thread(client.download_file, download_ref)
    except Exception as exc:  # noqa: BLE001 - the fallback archive stays; nothing else to do
        logger.warning("PrusaLink archive: could not fetch %s from printer %s: %s", download_ref, printer_id, exc)
        return False

    base = _archive_name(client.state.gcode_file, download_ref)
    archive_dir = settings.archive_dir / str(printer_id) / f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{_stem(base)}"
    archive_dir.mkdir(parents=True, exist_ok=True)
    dest: Path = (
        archive_dir / base
    )  # SEC-PATH-OK: base comes from _archive_name — last path component only, everything outside [A-Za-z0-9._ -] replaced, dot-only names rejected — so no separator and no ".." survives
    await asyncio.to_thread(dest.write_bytes, content)
    # Decided by the file's own magic rather than its extension: the name on
    # the printer may be a truncated short name that says nothing reliable.
    parser = parse_bgcode_metadata if await asyncio.to_thread(is_bgcode, dest) else parse_gcode_metadata
    meta = await asyncio.to_thread(parser, dest)

    async with async_session() as db:
        archive = (await db.execute(select(PrintArchive).where(PrintArchive.id == archive_id))).scalar_one_or_none()
        if archive is None:
            dest.unlink(missing_ok=True)
            return False
        archive.file_path = str(dest.relative_to(settings.base_dir))
        archive.file_size = dest.stat().st_size
        archive.filename = base
        if meta.get("print_time_seconds") and not archive.print_time_seconds:
            archive.print_time_seconds = meta["print_time_seconds"]
        if meta.get("filament_used_grams") and not archive.filament_used_grams:
            archive.filament_used_grams = meta["filament_used_grams"]
        if meta.get("filament_type") and not archive.filament_type:
            archive.filament_type = meta["filament_type"]
        if meta.get("filament_color") and not archive.filament_color:
            archive.filament_color = meta["filament_color"]
        extra = dict(archive.extra_data or {})
        extra.pop("no_3mf_available", None)
        extra.pop("no_3mf_reason", None)
        extra["prusalink_file_fetched"] = True
        if meta:
            extra["gcode_metadata"] = {k: v for k, v in meta.items() if k not in ("thumbnails",)}
        archive.extra_data = extra
        await db.commit()

    logger.info("PrusaLink archive: attached %s (%d bytes) to archive %s", base, len(content), archive_id)
    return True
