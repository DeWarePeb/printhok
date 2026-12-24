"""The fork's own read routes keep to the caller's printers and give no stored keys away."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx import AsyncClient

from backend.app.core.auth import generate_api_key
from backend.app.models.api_key import APIKey
from backend.app.schemas.printer import PrinterResponse, PrinterResponseWithSecret
from backend.app.services.log_reader import collect_sensitive_strings

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

SECRET = "moonraker-key-0123456789"


async def _admin(client: AsyncClient) -> dict[str, str]:
    credentials = {"username": "scopeadmin", "password": "AdminPass1!"}
    await client.post(
        "/api/v1/auth/setup",
        json={"auth_enabled": True, "admin_username": "scopeadmin", "admin_password": "AdminPass1!"},
    )
    response = await client.post("/api/v1/auth/login", json=credentials)
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _key(db, owner_id: int, printer_ids: list[int]) -> dict[str, str]:
    full_key, key_hash, key_prefix = generate_api_key()
    db.add(
        APIKey(
            name="one printer",
            key_hash=key_hash,
            key_prefix=key_prefix,
            user_id=owner_id,
            can_read_status=True,
            can_manage_inventory=True,
            can_manage_maintenance=True,
            printer_ids=printer_ids,
        )
    )
    await db.commit()
    return {"X-API-Key": full_key}


@pytest.fixture
async def world(async_client: AsyncClient, db_session, printer_factory):
    admin = await _admin(async_client)
    fork = {"provider": "klipper", "api_url": "http://me:pw@voron.test", "auth_token": SECRET}
    own = await printer_factory(name="Own Voron", **fork)
    other = await printer_factory(name="Other Voron", **fork)
    me = (await async_client.get("/api/v1/auth/me", headers=admin)).json()
    return SimpleNamespace(admin=admin, key=await _key(db_session, me["id"], [own.id]), own=own, other=other)


@pytest.mark.parametrize("path", ["klipper/macros", "klipper/console", "klipper/chamber-candidates"])
async def test_a_printer_outside_the_scope_is_not_found(async_client: AsyncClient, world, path):
    inside = await async_client.get(f"/api/v1/printers/{world.own.id}/{path}", headers=world.key)
    outside = await async_client.get(f"/api/v1/printers/{world.other.id}/{path}", headers=world.key)

    assert inside.status_code == 503  # in scope, but nothing is connected here
    assert outside.status_code == 404


async def test_the_alert_banner_names_only_printers_in_scope(async_client: AsyncClient, world):
    state = SimpleNamespace(connected=False, raw_data={"klippy": {"state": "shutdown", "message": "MCU"}})
    with patch("backend.app.api.routes.alerts.printer_manager.get_status", return_value=state):
        limited = await async_client.get("/api/v1/alerts/summary", headers=world.key)
        full = await async_client.get("/api/v1/alerts/summary", headers=world.admin)

    assert limited.status_code == 200, limited.text
    assert [f["printer_name"] for f in limited.json()["printer_faults"]] == ["Own Voron"]
    assert sorted(f["printer_name"] for f in full.json()["printer_faults"]) == ["Other Voron", "Own Voron"]


async def test_printer_reads_carry_no_key_and_no_login(async_client: AsyncClient, world):
    for path in ("/api/v1/printers/", f"/api/v1/printers/{world.own.id}", f"/api/v1/printers/{world.own.id}/status"):
        response = await async_client.get(path, headers=world.key)
        assert response.status_code == 200, response.text
        assert SECRET not in response.text
        assert "me:pw@" not in response.text

    editor = await async_client.get(f"/api/v1/printers/{world.own.id}", headers=world.admin)
    assert SECRET not in editor.text
    assert editor.json()["api_url"] == "http://me:pw@voron.test"


async def test_a_stored_printer_key_is_redacted_from_logs(world, db_session):
    assert (await collect_sensitive_strings(db_session))[SECRET] == "[API_KEY]"


async def test_readers_never_see_the_login_in_a_printer_url():
    fields = {
        "id": 1,
        "name": "Voron",
        "serial_number": "KLIPPER-VORON",
        "ip_address": "voron.local",
        "provider": "klipper",
        "api_url": "http://me:pw@voron.local",
        "is_active": True,
        "created_at": "2026-12-25T00:00:00",
        "updated_at": "2026-12-25T00:00:00",
    }

    assert PrinterResponse(**fields).api_url == "http://me:[REDACTED]@voron.local"
    assert PrinterResponseWithSecret(**fields, access_code="-").api_url == "http://me:pw@voron.local"
