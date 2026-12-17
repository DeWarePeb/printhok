"""The camera routes for an xTool laser: its overview camera's still (G2)."""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from backend.app.services import xtool_camera

JPEG = b"\xff\xd8\xff\xe0 a laser bed"


async def _laser(printer_factory):
    return await printer_factory(provider="xtool", model="xTool M2", api_url="http://192.168.2.42", access_code="-")


@pytest.mark.asyncio
@pytest.mark.integration
async def test_the_snapshot_is_the_lasers_picture(async_client: AsyncClient, printer_factory):
    printer = await _laser(printer_factory)
    with (
        patch.object(xtool_camera, "snapshot", new=AsyncMock(return_value=JPEG)) as snap,
        patch("backend.app.api.routes.camera.capture_camera_frame", new=AsyncMock()) as bambu,
    ):
        response = await async_client.get(f"/api/v1/printers/{printer.id}/camera/snapshot")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.content == JPEG
    snap.assert_awaited_once_with(printer.id)
    bambu.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_no_picture_says_why(async_client: AsyncClient, printer_factory):
    printer = await _laser(printer_factory)
    gone = AsyncMock(side_effect=xtool_camera.NoXtoolImage("the laser is not connected"))
    with patch.object(xtool_camera, "snapshot", new=gone):
        snapshot = await async_client.get(f"/api/v1/printers/{printer.id}/camera/snapshot")
        stream = await async_client.get(f"/api/v1/printers/{printer.id}/camera/stream")
    for response in (snapshot, stream):
        assert response.status_code == 404
        assert "the laser is not connected" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_failed_capture_is_a_503(async_client: AsyncClient, printer_factory):
    printer = await _laser(printer_factory)
    with patch.object(xtool_camera, "snapshot", new=AsyncMock(side_effect=RuntimeError("file socket closed"))):
        response = await async_client.get(f"/api/v1/printers/{printer.id}/camera/snapshot")
    assert response.status_code == 503
    assert "laser's camera" in response.json()["detail"]
