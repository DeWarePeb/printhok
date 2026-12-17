"""Bambu-only camera and timelapse steps stay off printers that are not Bambu.

Frits (PrusaLink) and the M2 (xTool) have no chamber camera on port 6000 and
no card holding timelapse videos. The production log of 2026-12-17 held 5198
refused chamber grabs on Frits: the in-print frame bank asked for one on every
progress tick, because a failed grab never starts its throttle. A Bambu
printer keeps every step; Klipper keeps its timelapse (moonraker-timelapse).
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app import main

LOG = logging.getLogger("test")


def _printer(provider, **over):
    values = {
        "id": 5,
        "name": "Frits",
        "provider": provider,
        "model": "Core One",
        "ip_address": "192.168.2.62",
        "access_code": "12345678",
        "external_camera_enabled": False,
        "external_camera_url": None,
        "camera_rotation": 0,
    }
    values.update(over)
    return SimpleNamespace(**values)


def _session(*results):
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[MagicMock(scalar_one_or_none=MagicMock(return_value=r)) for r in results])
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


@pytest.mark.parametrize(
    ("provider", "has_camera"),
    [
        ("bambu", True),
        (None, True),
        ("", True),
        # A test double without a real provider counts as Bambu, as before.
        (MagicMock(), True),
        ("prusalink", False),
        ("klipper", False),
        ("xtool", False),
    ],
)
def test_has_bambu_camera(provider, has_camera):
    assert main._has_bambu_camera(_printer(provider)) is has_camera


@pytest.mark.parametrize(
    ("provider", "none"), [("prusalink", True), ("xtool", True), ("klipper", False), ("bambu", False)]
)
def test_records_no_timelapse(provider, none):
    assert main._records_no_timelapse(_printer(provider)) is none


@pytest.mark.parametrize("provider", ["prusalink", "klipper"])
async def test_no_chamber_grab_for_a_printer_without_a_bambu_camera(provider):
    chamber = AsyncMock(return_value=b"\xff\xd8 chamber")
    with (
        patch("backend.app.api.routes.settings.get_setting", new=AsyncMock(return_value=None)),
        patch("backend.app.main.async_session", _session()),
        patch("backend.app.services.camera.capture_camera_frame_bytes", new=chamber),
    ):
        assert await main._capture_snapshot_frame(5, _printer(provider), LOG) is None
    chamber.assert_not_awaited()


async def test_a_bambu_printer_still_gets_its_chamber_frame():
    chamber = AsyncMock(return_value=b"\xff\xd8 chamber")
    with (
        patch("backend.app.api.routes.settings.get_setting", new=AsyncMock(return_value=None)),
        patch("backend.app.main.async_session", _session()),
        patch("backend.app.services.camera.capture_camera_frame_bytes", new=chamber),
    ):
        frame = await main._capture_snapshot_frame(3, _printer("bambu", id=3, name="Kees", model="X2D"), LOG)
    assert frame == b"\xff\xd8 chamber"
    chamber.assert_awaited_once()


async def test_the_in_print_bank_of_a_prusalink_printer_dials_nothing():
    """The 5198: every progress tick on Frits used to try port 6000."""
    client = SimpleNamespace(state=SimpleNamespace(state="RUNNING", mc_print_sub_stage=0, total_layers=0))
    chamber = AsyncMock(return_value=b"\xff\xd8 chamber")
    main._inprint_frame_bank_ts.pop(5, None)
    with (
        patch("backend.app.main.printer_manager", MagicMock(get_client=MagicMock(return_value=client))),
        patch("backend.app.main.async_session", _session(_printer("prusalink"))),
        patch("backend.app.api.routes.settings.get_setting", new=AsyncMock(return_value=None)),
        patch("backend.app.services.camera.capture_camera_frame_bytes", new=chamber),
    ):
        await main._maybe_bank_inprint_frame(5, 12)
    chamber.assert_not_awaited()
    assert 5 not in main._inprint_frame_bank


@pytest.mark.parametrize("provider", ["prusalink", "xtool"])
async def test_no_timelapse_card_to_read(provider):
    listing = AsyncMock()
    with patch("backend.app.services.bambu_ftp.list_files_result_async", new=listing):
        assert await main._read_timelapse_card(_printer(provider)) == ({}, True)
    listing.assert_not_awaited()


@pytest.mark.parametrize("provider", ["prusalink", "xtool"])
async def test_no_timelapse_baseline(provider):
    read = AsyncMock(return_value=(set(), True))
    with patch("backend.app.main._read_timelapse_baseline", new=read):
        await main._capture_timelapse_baseline_at_start(_printer(provider), 5, LOG)
    read.assert_not_awaited()


async def test_klipper_keeps_its_timelapse_baseline():
    read = AsyncMock(return_value=({"a.mp4"}, True))
    with patch("backend.app.main._read_timelapse_baseline", new=read):
        await main._capture_timelapse_baseline_at_start(_printer("klipper", id=4, name="Wim"), 4, LOG)
    read.assert_awaited_once()
    assert main._timelapse_baselines.pop(4) == {"a.mp4"}
