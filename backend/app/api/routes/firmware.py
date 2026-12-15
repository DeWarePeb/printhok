"""
Firmware Update API Routes

Check for firmware updates from Bambu Lab.
Also provides endpoints for uploading firmware to printers via SD card.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import (
    RequestPrinterScope,
    RequirePermissionIfAuthEnabled,
    RequirePrinterPermissionIfAuthEnabled,
)
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.core.printer_scope import PrinterScope
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.models.user import User
from backend.app.services.firmware_check import get_firmware_service
from backend.app.services.firmware_update import (
    FirmwareUploadStatus,
    get_firmware_update_service,
    get_upload_state,
)
from backend.app.services.printer_manager import printer_manager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/firmware", tags=["firmware"])


class AvailableFirmwareVersion(BaseModel):
    """A single firmware version announced by Bambu Lab."""

    version: str
    file_available: bool
    download_url: str | None = None
    release_notes: str | None = None
    release_time: str | None = None


class FirmwareComponentInfo(BaseModel):
    """One update_manager component on a Klipper printer (Voron patch series, C6).

    ``latest`` on the "system" row is a package count, not a version — the OS
    has no single version to be behind.
    """

    name: str
    current: str | None = None
    latest: str | None = None
    update_available: bool = False


class FirmwareUpdateInfo(BaseModel):
    """Firmware update information for a printer."""

    printer_id: int
    printer_name: str
    model: str | None
    current_version: str | None
    latest_version: str | None
    update_available: bool
    download_url: str | None = None
    release_notes: str | None = None
    available_versions: list[AvailableFirmwareVersion] = Field(default_factory=list)
    # Voron patch series (C6): Klipper, Moonraker and the web UI, each with its
    # own version. Empty for Bambu printers, which have one firmware.
    components: list[FirmwareComponentInfo] = Field(default_factory=list)


class FirmwareUpdatesResponse(BaseModel):
    """Response containing firmware updates for all printers."""

    updates: list[FirmwareUpdateInfo] = Field(default_factory=list)
    updates_available: int = Field(0, description="Number of printers with updates available")


async def _reject_klipper(printer_id: int, db: AsyncSession) -> None:
    """Refuse the Bambu firmware-upload flow for a Klipper printer (C6).

    The flow downloads a Bambu image and pushes it to an SD card over FTPS.
    Klipper updates run through Moonraker's own update_manager, deliberately
    not from here — see `services/klipper_update.py`.
    """
    printer = (await db.execute(select(Printer).where(Printer.id == printer_id))).scalar_one_or_none()
    if printer is not None and getattr(printer, "provider", "bambu") == "klipper":
        raise HTTPException(
            status_code=400,
            detail="Klipper printers update through Moonraker, not through Bambu firmware upload",
        )
    if printer is not None and getattr(printer, "provider", "bambu") == "prusalink":
        raise HTTPException(
            status_code=400,
            detail="Prusa printers are updated from the printer itself, not through Bambu firmware upload",
        )
    if printer is not None and getattr(printer, "provider", "bambu") == "xtool":
        raise HTTPException(
            status_code=400,
            detail="xTool lasers are updated from xTool Studio, not through Bambu firmware upload",
        )


def _prusalink_update_info(printer) -> FirmwareUpdateInfo:
    """Firmware row for a Prusa: the version it reports, and no claim beyond that.

    PrusaLink says what is installed, not what is current, and Bambu Lab's
    firmware page knows nothing about a Core One — so this answers the installed
    version and "no update known" rather than asking the Bambu check about it.
    An xTool laser (G1) is the same case: its row is answered here too.
    """
    client = printer_manager.get_client(printer.id)
    current = client.state.firmware_version if client and client.state else None
    return FirmwareUpdateInfo(
        printer_id=printer.id,
        printer_name=printer.name,
        model=printer.model or ("xTool" if getattr(printer, "provider", "bambu") == "xtool" else "Prusa"),
        current_version=current,
        latest_version=None,
        update_available=False,
    )


async def _klipper_update_info(printer) -> FirmwareUpdateInfo:
    """Firmware row for a Klipper printer, from Moonraker's update_manager (C6).

    A Voron has no entry on Bambu Lab's firmware page, so the Bambu check
    always answered "nothing known" — for a machine whose Klipper may well be
    a year behind its Moonraker.
    """
    from backend.app.services.klipper_update import check_updates

    summary = await check_updates(printer)
    if summary is None:
        return FirmwareUpdateInfo(
            printer_id=printer.id,
            printer_name=printer.name,
            model=printer.model or "Klipper",
            current_version=None,
            latest_version=None,
            update_available=False,
        )
    return FirmwareUpdateInfo(
        printer_id=printer.id,
        printer_name=printer.name,
        model=printer.model or "Klipper",
        current_version=summary["current_version"],
        latest_version=summary["latest_version"],
        update_available=summary["update_available"],
        components=[FirmwareComponentInfo(**c) for c in summary["components"]],
    )


class LatestFirmwareInfo(BaseModel):
    """Latest firmware version info for a model."""

    model_key: str
    version: str
    download_url: str
    release_notes: str | None = None


async def _checks_enabled(db: AsyncSession) -> bool:
    """The "Check printer firmware" setting (default on).

    Enforced here and not only in the UI: the printers page asks before its
    settings have loaded, so a check switched off still went out to bambulab.com
    once per printer on every page load.
    """
    value = (
        await db.execute(select(Settings.value).where(Settings.key == "check_printer_firmware"))
    ).scalar_one_or_none()
    return (value or "true").lower() != "false"


def _current_version(printer_id: int) -> str | None:
    mqtt_client = printer_manager.get_client(printer_id)
    if mqtt_client and mqtt_client.state:
        return mqtt_client.state.firmware_version
    return None


def _not_checked(printer: Printer) -> FirmwareUpdateInfo:
    return FirmwareUpdateInfo(
        printer_id=printer.id,
        printer_name=printer.name,
        model=printer.model or "Unknown",
        current_version=_current_version(printer.id),
        latest_version=None,
        update_available=False,
    )


@router.get("/updates", response_model=FirmwareUpdatesResponse)
async def check_firmware_updates(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.FIRMWARE_READ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """
    Check for firmware updates for the connected printers the caller may see.

    Compares each printer's current firmware version against the latest
    available version from Bambu Lab's official firmware download page.

    Note: This does not require cloud authentication - it uses public
    firmware information from bambulab.com.
    """
    firmware_service = get_firmware_service()

    # Get all printers from database
    result = await db.execute(select(Printer).where(Printer.is_active.is_(True)))
    printers = [p for p in result.scalars().all() if printer_scope.allows(p.id)]

    if not await _checks_enabled(db):
        return FirmwareUpdatesResponse(updates=[_not_checked(p) for p in printers], updates_available=0)

    updates = []
    updates_available = 0

    for printer in printers:
        # Voron patch series (C6): Klipper printers are asked their own Moonraker.
        if getattr(printer, "provider", "bambu") == "klipper":
            info = await _klipper_update_info(printer)
            if info.update_available:
                updates_available += 1
            updates.append(info)
            continue
        if getattr(printer, "provider", "bambu") in ("prusalink", "xtool"):
            updates.append(_prusalink_update_info(printer))
            continue

        # Get current firmware version from MQTT state
        current_version = None
        mqtt_client = printer_manager.get_client(printer.id)
        if mqtt_client and mqtt_client.state:
            current_version = mqtt_client.state.firmware_version

        # Check for update
        model = printer.model or "Unknown"
        update_info = await firmware_service.check_for_update(model, current_version or "")

        if update_info["update_available"]:
            updates_available += 1

        updates.append(
            FirmwareUpdateInfo(
                printer_id=printer.id,
                printer_name=printer.name,
                model=model,
                current_version=current_version,
                latest_version=update_info["latest_version"],
                update_available=update_info["update_available"],
                download_url=update_info["download_url"],
                release_notes=update_info["release_notes"],
                available_versions=[AvailableFirmwareVersion(**v) for v in update_info.get("available_versions", [])],
            )
        )

    return FirmwareUpdatesResponse(updates=updates, updates_available=updates_available)


@router.get("/updates/{printer_id}", response_model=FirmwareUpdateInfo)
async def check_printer_firmware(
    printer_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.FIRMWARE_READ),
):
    """
    Check for firmware update for a specific printer.
    """
    firmware_service = get_firmware_service()

    # Get printer from database
    result = await db.execute(select(Printer).where(Printer.id == printer_id))
    printer = result.scalar_one_or_none()

    if not printer:
        raise HTTPException(status_code=404, detail="Printer not found")

    if not await _checks_enabled(db):
        return _not_checked(printer)
    return await _printer_update_info(firmware_service, printer)


async def _printer_update_info(firmware_service, printer: Printer) -> FirmwareUpdateInfo:
    """Whether *printer* has a firmware update, as ``GET /updates/{printer_id}`` reports it."""
    # Voron patch series (C6): Klipper printers are asked their own Moonraker.
    if getattr(printer, "provider", "bambu") == "klipper":
        return await _klipper_update_info(printer)
    if getattr(printer, "provider", "bambu") in ("prusalink", "xtool"):
        return _prusalink_update_info(printer)

    current_version = _current_version(printer.id)

    # Check for update
    model = printer.model or "Unknown"
    update_info = await firmware_service.check_for_update(model, current_version or "")

    return FirmwareUpdateInfo(
        printer_id=printer.id,
        printer_name=printer.name,
        model=model,
        current_version=current_version,
        latest_version=update_info["latest_version"],
        update_available=update_info["update_available"],
        download_url=update_info["download_url"],
        release_notes=update_info["release_notes"],
        available_versions=[AvailableFirmwareVersion(**v) for v in update_info.get("available_versions", [])],
    )


@router.get("/latest", response_model=list[LatestFirmwareInfo])
async def get_all_latest_firmware(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.FIRMWARE_READ),
):
    """
    Get the latest firmware versions for all Bambu Lab printer models.

    This endpoint fetches the latest available firmware versions from
    Bambu Lab's official firmware download page.
    """
    firmware_service = get_firmware_service()
    versions = await firmware_service.get_all_latest_versions()

    return [
        LatestFirmwareInfo(
            model_key=key,
            version=info.version,
            download_url=info.download_url,
            release_notes=info.release_notes,
        )
        for key, info in versions.items()
    ]


# ============================================================================
# Firmware Upload Endpoints (for LAN-only firmware updates)
# ============================================================================


class FirmwareUploadPrepareResponse(BaseModel):
    """Response from firmware upload preparation check."""

    can_proceed: bool
    sd_card_present: bool
    sd_card_free_space: int = Field(-1, description="Free space in bytes, -1 if unknown")
    firmware_size: int = Field(0, description="Estimated firmware size in bytes")
    space_sufficient: bool
    update_available: bool
    current_version: str | None = None
    latest_version: str | None = None
    target_version: str | None = None
    firmware_filename: str | None = None
    errors: list[str] = Field(default_factory=list)


class FirmwareUploadStatusResponse(BaseModel):
    """Response containing firmware upload status."""

    status: str  # idle, preparing, downloading, uploading, complete, error
    progress: int = Field(0, ge=0, le=100)
    message: str = ""
    error: str | None = None
    firmware_filename: str | None = None
    firmware_version: str | None = None


class FirmwareUploadStartResponse(BaseModel):
    """Response when starting a firmware upload."""

    started: bool
    message: str


@router.get("/updates/{printer_id}/prepare", response_model=FirmwareUploadPrepareResponse)
async def prepare_firmware_upload(
    printer_id: int,
    version: str | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.FIRMWARE_READ),
):
    """
    Check prerequisites for uploading firmware to a printer.

    This performs pre-flight checks including:
    - SD card presence
    - Available storage space
    - Update availability

    Call this before starting a firmware upload to ensure the operation
    can succeed.
    """
    await _reject_klipper(printer_id, db)
    update_service = get_firmware_update_service()
    result = await update_service.prepare_update(printer_id, db, target_version=version)
    return FirmwareUploadPrepareResponse(**result)


@router.post("/updates/{printer_id}/upload", response_model=FirmwareUploadStartResponse)
async def start_firmware_upload(
    printer_id: int,
    version: str | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.FIRMWARE_UPDATE),
):
    """
    Start uploading firmware to a printer's SD card.

    This initiates a background process that:
    1. Downloads the firmware from Bambu Lab
    2. Uploads it to the printer's SD card via FTP

    Poll GET /firmware/updates/{printer_id}/upload/status for progress.

    After upload completes, the user must trigger the update from the
    printer's screen (Settings > Firmware).
    """
    await _reject_klipper(printer_id, db)

    # First check prerequisites
    update_service = get_firmware_update_service()
    prepare_result = await update_service.prepare_update(printer_id, db, target_version=version)

    if not prepare_result["can_proceed"]:
        errors = prepare_result.get("errors", ["Cannot proceed with firmware upload"])
        raise HTTPException(
            status_code=400,
            detail="; ".join(errors),
        )

    # Start the upload
    started = await update_service.start_upload(printer_id, db, target_version=version)

    if not started:
        state = get_upload_state(printer_id)
        if state.status == FirmwareUploadStatus.DOWNLOADING:
            return FirmwareUploadStartResponse(
                started=False,
                message="Firmware upload already in progress",
            )
        raise HTTPException(
            status_code=500,
            detail=state.error or "Failed to start firmware upload",
        )

    return FirmwareUploadStartResponse(
        started=True,
        message="Firmware upload started. Poll the upload status for progress.",
    )


@router.get("/updates/{printer_id}/upload/status", response_model=FirmwareUploadStatusResponse)
async def get_firmware_upload_status(
    printer_id: int,
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.FIRMWARE_READ),
):
    """
    Get the current status of a firmware upload operation (poll for progress).
    """
    state = get_upload_state(printer_id)
    return FirmwareUploadStatusResponse(
        status=state.status.value,
        progress=state.progress,
        message=state.message,
        error=state.error,
        firmware_filename=state.firmware_filename,
        firmware_version=state.firmware_version,
    )
