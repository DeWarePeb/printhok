"""A printer that is not a Bambu has no FTPS: nothing may dial it there.

Frits (PrusaLink) spent twelve seconds on nine refused connections after a
print (the SD-card clean-up), and three more per page load (the cover route).
"""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

import backend.app.api.routes.printers as printers_mod
from backend.app.services import prusalink_camera
from backend.app.services.bambu_ftp import DeleteResult

NOT_BAMBU = ("prusalink", "klipper", "xtool")
JPEG = b"\xff\xd8\xff\xe0 the slicer's preview"
PNG = b"\x89PNG\r\n\x1a\nplate-1"


def _printer(provider):
    return SimpleNamespace(
        id=5, name="Frits", provider=provider, ip_address="192.0.2.62", access_code="-", model="Core One"
    )


def _session_returning(*results):
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[MagicMock(scalar_one_or_none=MagicMock(return_value=r)) for r in results])
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


@pytest.fixture(autouse=True)
def _clear_cover_state():
    caches = (printers_mod._cover_cache, printers_mod._cover_404_cache, printers_mod._cover_inflight)
    for cache in caches:
        cache.clear()
    yield
    for cache in caches:
        cache.clear()


@pytest.mark.parametrize("provider", NOT_BAMBU)
def test_only_a_bambu_has_ftps(provider):
    assert prusalink_camera.lacks_ftps(_printer(provider))
    assert not prusalink_camera.lacks_ftps(_printer("bambu"))
    assert not prusalink_camera.lacks_ftps(SimpleNamespace())


async def _clean_up(provider):
    from backend.app import main

    delete = AsyncMock(return_value=DeleteResult.DELETED)
    with (
        patch("backend.app.main.async_session", _session_returning(_printer(provider), "Cube.gcode.3mf")),
        patch("backend.app.services.bambu_ftp.delete_file_async", delete),
        patch.object(main.printer_manager, "get_status", MagicMock(return_value=None)),
    ):
        await main._cleanup_sd_card_after_print(5, "Cube", 370, logging.getLogger("test"))
    return delete


@pytest.mark.parametrize("provider", NOT_BAMBU)
async def test_no_sd_card_clean_up_without_ftps(provider):
    (await _clean_up(provider)).assert_not_awaited()


async def test_a_bambu_still_gets_its_card_cleaned():
    (await _clean_up("bambu")).assert_awaited()


async def _cover(provider, *, view=None, snapshot=None, archive_path=None, ftp=None):
    ftp = ftp or AsyncMock(return_value=None)
    state = SimpleNamespace(subtask_name="Cube", state="RUNNING", gcode_file="Cube.gcode")
    with (
        patch.object(printers_mod.database, "async_session", _session_returning(_printer(provider))),
        patch.object(printers_mod.printer_manager, "get_status", MagicMock(return_value=state)),
        patch.object(printers_mod, "resolve_plate_id", MagicMock(return_value=None)),
        patch.object(
            printers_mod,
            "print_file_reachable_over_ftp",
            MagicMock(return_value=SimpleNamespace(reachable=True, probe_filename=None, reason="")),
        ),
        patch.object(printers_mod, "get_cached_3mf", MagicMock(return_value=None)),
        patch.object(printers_mod, "_running_print_archive_file", AsyncMock(return_value=archive_path)),
        patch.object(printers_mod, "download_file_try_paths_async", ftp),
        patch.object(prusalink_camera, "snapshot", snapshot or AsyncMock(return_value=JPEG)),
        patch("backend.app.main.try_recover_fallback_archive", AsyncMock(return_value=False)),
        patch.object(printers_mod.asyncio, "sleep", AsyncMock()),
    ):
        try:
            return await printers_mod.get_printer_cover(5, view, None), ftp
        except HTTPException as e:
            return e, ftp


async def test_a_prusas_cover_is_its_preview_image():
    response, ftp = await _cover("prusalink")
    assert response.body == JPEG
    assert response.media_type == "image/jpeg"
    ftp.assert_not_awaited()


async def test_a_prusa_without_a_preview_is_asked_again_later():
    none_yet = AsyncMock(side_effect=prusalink_camera.NoPrusaLinkImage("no job seen yet"))
    error, ftp = await _cover("prusalink", snapshot=none_yet)
    assert error.status_code == 404
    ftp.assert_not_awaited()
    # Not remembered as "no cover": the job's details arrive a poll later.
    response, _ = await _cover("prusalink")
    assert response.body == JPEG


@pytest.mark.parametrize("view", ["top", "pick"])
async def test_the_preview_does_not_pass_for_a_plate_view(view):
    error, ftp = await _cover("prusalink", view=view)
    assert error.status_code == 404
    ftp.assert_not_awaited()


@pytest.mark.parametrize("provider", ["klipper", "xtool"])
async def test_no_cover_and_no_ftps_elsewhere(provider):
    error, ftp = await _cover(provider)
    assert error.status_code == 404
    ftp.assert_not_awaited()


async def test_the_archived_3mf_still_comes_first(tmp_path):
    import zipfile

    source = tmp_path / "Cube.gcode.3mf"
    with zipfile.ZipFile(source, "w") as zf:
        zf.writestr("Metadata/plate_1.png", PNG)
    response, ftp = await _cover("prusalink", archive_path=source)
    assert response.body == PNG
    assert response.media_type == "image/png"
    ftp.assert_not_awaited()


async def test_a_bambu_still_fetches_its_cover_over_ftps():
    error, ftp = await _cover("bambu")
    assert error.status_code == 404
    ftp.assert_awaited()
