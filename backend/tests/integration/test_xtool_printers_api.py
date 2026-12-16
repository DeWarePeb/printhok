"""An xTool laser through the printers API (G1): add, edit, pair and the Bambu-only routes."""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.printer import Printer


@pytest.mark.asyncio
@pytest.mark.integration
async def test_add_an_xtool_laser(async_client: AsyncClient, db_session):
    connect = AsyncMock(return_value=False)
    test = AsyncMock()
    with (
        patch("backend.app.api.routes.printers.printer_manager.connect_printer", new=connect),
        patch("backend.app.api.routes.printers.printer_manager.test_connection", new=test),
    ):
        response = await async_client.post(
            "/api/v1/printers/",
            json={"name": "M2", "provider": "xtool", "api_url": "192.168.2.42", "auth_token": "tok"},
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["provider"] == "xtool"
    assert body["api_url"] == "http://192.168.2.42"
    assert body["serial_number"] == "XTOOL-192-168-2-42"
    assert body["ip_address"] == "192.168.2.42"
    assert "auth_token" not in body
    # Nothing is probed: the laser was paired in the dialog just before.
    test.assert_not_awaited()
    connect.assert_awaited_once()
    row = (await db_session.execute(select(Printer).where(Printer.id == body["id"]))).scalar_one()
    assert row.auth_token == "tok"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_laser_without_a_token_is_added_too(async_client: AsyncClient):
    with patch("backend.app.api.routes.printers.printer_manager.connect_printer", new=AsyncMock()):
        response = await async_client.post(
            "/api/v1/printers/", json={"name": "M2", "provider": "xtool", "api_url": "192.168.2.43"}
        )
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_metadata_address_is_refused(async_client: AsyncClient):
    with patch("backend.app.api.routes.printers.printer_manager.connect_printer", new=AsyncMock()) as connect:
        response = await async_client.post(
            "/api/v1/printers/", json={"name": "M2", "provider": "xtool", "api_url": "169.254.169.254"}
        )
    assert response.status_code == 422
    connect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_editing_the_address_keeps_it_bare_and_moves_the_ip(async_client: AsyncClient, printer_factory):
    printer = await printer_factory(
        name="M2", provider="xtool", api_url="http://192.168.2.42", serial_number="XTOOL-192-168-2-42", model=None
    )
    with (
        patch("backend.app.api.routes.printers.printer_manager.disconnect_printer"),
        patch("backend.app.api.routes.printers.printer_manager.connect_printer", new=AsyncMock()) as connect,
    ):
        response = await async_client.patch(
            f"/api/v1/printers/{printer.id}", json={"api_url": "192.168.2.50:28900/websocket", "auth_token": "new"}
        )
    assert response.status_code == 200, response.text
    assert response.json()["api_url"] == "http://192.168.2.50"
    assert response.json()["ip_address"] == "192.168.2.50"
    connect.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_pair_route(async_client: AsyncClient):
    answer = {"success": True, "message": "Paired with the laser", "token": "tok", "serial": "MLMK"}
    with patch("backend.app.api.routes.printers.pair_xtool", new=AsyncMock(return_value=answer)) as pair:
        response = await async_client.post("/api/v1/printers/xtool/pair", json={"address": "192.168.2.42"})
    assert response.status_code == 200
    assert response.json() == answer
    assert pair.await_args.args[0] == "http://192.168.2.42"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_pair_route_refuses_a_metadata_probe(async_client: AsyncClient):
    with patch("backend.app.api.routes.printers.pair_xtool", new=AsyncMock()) as pair:
        response = await async_client.post("/api/v1/printers/xtool/pair", json={"address": "169.254.169.254"})
    assert response.status_code == 400
    pair.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_the_file_manager_never_reaches_for_ftps(async_client: AsyncClient, printer_factory):
    printer = await printer_factory(name="M2", provider="xtool", api_url="http://192.168.2.42", model=None)
    with patch("backend.app.api.routes.printers.list_files_result_async", new=AsyncMock()) as ftps:
        listing = await async_client.get(f"/api/v1/printers/{printer.id}/files")
        download = await async_client.get(f"/api/v1/printers/{printer.id}/files/download", params={"path": "/x"})
        storage = await async_client.get(f"/api/v1/printers/{printer.id}/storage")
    assert listing.status_code == 200 and listing.json()["files"] == []
    assert download.status_code == 400
    assert storage.json() == {"used_bytes": None, "free_bytes": None}
    ftps.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("flag", [True, False])
async def test_status_says_when_the_laser_wants_pairing_again(async_client: AsyncClient, printer_factory, flag):
    """The card reads ``pairing_required`` off the status, REST and websocket alike."""
    from backend.app.services.bambu_mqtt import PrinterState
    from backend.app.services.printer_manager import printer_state_to_dict

    printer = await printer_factory(
        name="M2", provider="xtool", api_url="http://192.168.2.42", serial_number="XTOOL-192-168-2-42", model=None
    )
    state = PrinterState()
    state.raw_data = {"provider": "xtool", "pairing_required": flag, "ams": [], "vt_tray": []}
    with patch("backend.app.api.routes.printers.printer_manager.get_status", return_value=state):
        response = await async_client.get(f"/api/v1/printers/{printer.id}/status")
    assert response.status_code == 200, response.text
    assert response.json()["connected"] is False
    assert response.json()["pairing_required"] is flag
    assert printer_state_to_dict(state, printer.id)["pairing_required"] is flag


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_bambu_status_never_asks_for_pairing(async_client: AsyncClient, printer_factory):
    from backend.app.services.bambu_mqtt import PrinterState

    printer = await printer_factory()
    with patch("backend.app.api.routes.printers.printer_manager.get_status", return_value=PrinterState()):
        response = await async_client.get(f"/api/v1/printers/{printer.id}/status")
    assert response.status_code == 200, response.text
    assert response.json()["pairing_required"] is False
