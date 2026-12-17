"""The xtool provider wired into Printhok (G1): identity, guard, pairing route and hooks.

The transport and client have their own tests against a fake laser
(services/test_xtool_*.py). These cover the places the provider hooks into,
each the same place PrusaLink hooks into.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.schemas.printer import (
    PrinterCreate,
    http_identity_from_url,
    normalize_xtool_url,
    xtool_identity_from_url,
)


def _payload(**over):
    payload = {"name": "M2", "provider": "xtool", "api_url": "192.168.2.42"}
    payload.update(over)
    return payload


# ------------------------------------------------------------------ schema


def test_an_xtool_printer_needs_only_its_address():
    created = PrinterCreate(**_payload())
    assert created.provider == "xtool"
    assert created.api_url == "http://192.168.2.42"
    assert created.serial_number == "XTOOL-192-168-2-42"
    assert created.ip_address == "192.168.2.42"
    assert created.access_code == "-"
    # Some devices issue no token: it is optional.
    assert created.auth_token is None


def test_the_pairing_token_is_kept():
    assert PrinterCreate(**_payload(auth_token="tok")).auth_token == "tok"


def test_an_address_is_required():
    with pytest.raises(ValueError, match="address"):
        PrinterCreate(**_payload(api_url=""))


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("192.168.2.42", "http://192.168.2.42"),
        ("http://192.168.2.42/", "http://192.168.2.42"),
        ("http://192.168.2.42:28900/websocket", "http://192.168.2.42"),
        ("m2.lan", "http://m2.lan"),
    ],
)
def test_the_address_is_kept_as_bare_http_host(typed, stored):
    assert normalize_xtool_url(typed) == stored


@pytest.mark.parametrize(
    "url", ["http://169.254.169.254/latest/meta-data/", "file:///etc/passwd", "http://metadata.google.internal/"]
)
def test_the_address_goes_through_the_lan_guard(url):
    with pytest.raises(ValueError, match="xTool address"):
        normalize_xtool_url(url)
    with pytest.raises(ValueError):
        PrinterCreate(**_payload(api_url=url))


def test_identity_from_the_address():
    assert xtool_identity_from_url("http://m2.lan") == ("XTOOL-M2-LAN", "m2.lan")
    assert http_identity_from_url("xtool", "http://192.168.2.42") == ("XTOOL-192-168-2-42", "192.168.2.42")


# -------------------------------------------------------------- pair route


async def test_pair_route_refuses_a_metadata_probe():
    from fastapi import HTTPException

    from backend.app.api.routes import printers as printers_route
    from backend.app.schemas.printer import XtoolPairRequest

    with (
        patch.object(printers_route, "pair_xtool", new=AsyncMock()) as pair,
        pytest.raises(HTTPException) as exc,
    ):
        await printers_route.pair_xtool_printer(XtoolPairRequest(address="http://169.254.169.254/"))
    assert exc.value.status_code == 400
    assert "xTool address" in str(exc.value.detail)
    pair.assert_not_awaited()


async def test_pair_route_waits_a_minute_for_the_button():
    from backend.app.api.routes import printers as printers_route
    from backend.app.schemas.printer import XtoolPairRequest

    answer = {"success": True, "token": "tok", "serial": "MLMK", "message": "Paired with the laser"}
    with patch.object(printers_route, "pair_xtool", new=AsyncMock(return_value=answer)) as pair:
        result = await printers_route.pair_xtool_printer(XtoolPairRequest(address="192.168.2.42/"))
    assert result == answer
    assert pair.await_args.args[0] == "http://192.168.2.42"
    assert pair.await_args.kwargs["timeout"] == 60.0


def _permissions(route) -> list[list[str]]:
    """The permissions each require_permission_if_auth_enabled dependency checks."""
    import inspect

    found = []
    for dep in route.dependant.dependencies:
        closure = inspect.getclosurevars(dep.call).nonlocals
        if "perm_strings" in closure:
            found.append(list(closure["perm_strings"]))
    return found


def test_pair_route_needs_the_create_permission():
    from fastapi.routing import APIRoute

    from backend.app.main import app

    route = next(r for r in app.routes if isinstance(r, APIRoute) and r.path == "/api/v1/printers/xtool/pair")
    assert route.methods == {"POST"}
    # Same dependency as the PrusaLink probe on /printers/test.
    probe = next(r for r in app.routes if isinstance(r, APIRoute) and r.path == "/api/v1/printers/test")
    assert _permissions(route) == _permissions(probe) == [["printers:create"]]


async def test_the_test_route_does_not_connect_to_a_laser():
    from fastapi import HTTPException

    from backend.app.api.routes import printers as printers_route

    with pytest.raises(HTTPException) as exc:
        await printers_route.test_printer_connection(provider="xtool", api_url="192.168.2.42")
    assert exc.value.status_code == 400


# ---------------------------------------------------------- printer manager


async def test_printer_manager_builds_an_xtool_client():
    from backend.app.services.printer_manager import FORK_PROVIDER_CLIENTS, PrinterManager
    from backend.app.services.xtool_client import XtoolClient

    manager = PrinterManager()
    printer = SimpleNamespace(
        id=7,
        name="M2",
        provider="xtool",
        api_url="http://192.168.2.42",
        ip_address="192.168.2.42",
        auth_token="tok",
        serial_number="XTOOL-192-168-2-42",
        model=None,
        access_code="-",
        provider_options=None,
    )
    with (
        patch.object(XtoolClient, "connect") as connect,
        patch("backend.app.services.printer_manager.asyncio.sleep", new=AsyncMock()),
    ):
        await manager.connect_printer(printer)
    client = manager.get_client(7)
    try:
        assert isinstance(client, XtoolClient)
        assert isinstance(client, FORK_PROVIDER_CLIENTS)
        assert client.host == "192.168.2.42"
        assert client.auth_token == "tok"
        assert client.on_pairing_token is not None
        connect.assert_called_once()
    finally:
        manager.disconnect_printer(7)


async def test_a_new_pairing_token_is_saved_on_the_main_loop():
    """The client calls on_pairing_token from its own thread; the write happens on the main loop."""
    from backend.app.services.printer_manager import PrinterManager
    from backend.app.services.xtool_client import XtoolClient

    manager = PrinterManager()
    manager.set_event_loop(asyncio.get_running_loop())
    saved = asyncio.Event()
    seen: list[tuple[int, str, bool]] = []
    main_thread_loop = asyncio.get_running_loop()

    async def fake_persist(printer_id, token):
        seen.append((printer_id, token, asyncio.get_running_loop() is main_thread_loop))
        saved.set()

    printer = SimpleNamespace(
        id=8,
        name="M2",
        provider="xtool",
        api_url="http://192.168.2.42",
        ip_address="192.168.2.42",
        auth_token="",
        serial_number="XTOOL-192-168-2-42",
        model=None,
        access_code="-",
        provider_options=None,
    )
    with (
        patch.object(XtoolClient, "connect"),
        patch("backend.app.services.printer_manager.asyncio.sleep", new=AsyncMock()),
        patch.object(manager, "_persist_pairing_token", side_effect=fake_persist),
    ):
        await manager.connect_printer(printer)
        client = manager.get_client(8)
        await asyncio.to_thread(client.on_pairing_token, "new-token")
        await asyncio.wait_for(saved.wait(), 2)
    manager.disconnect_printer(8)
    assert seen == [(8, "new-token", True)]


async def test_persist_pairing_token_writes_auth_token():
    from backend.app.services.printer_manager import PrinterManager

    row = SimpleNamespace(auth_token="old")
    db = MagicMock()
    db.get = AsyncMock(return_value=row)
    db.commit = AsyncMock()

    async def run_with_retry(fn, label=""):
        return await fn(db)

    with patch("backend.app.core.database.run_with_retry", new=run_with_retry):
        await PrinterManager()._persist_pairing_token(3, "new")
    assert row.auth_token == "new"
    db.commit.assert_awaited_once()


# -------------------------------------------------------------------- hooks


def test_a_laser_has_no_builtin_camera():
    from backend.app.services import prusalink_camera

    printer = SimpleNamespace(provider="xtool")
    assert prusalink_camera.lacks_builtin_camera(printer)
    assert not prusalink_camera.is_prusalink(printer)


async def test_the_usage_tracker_books_nothing_for_a_laser():
    from backend.app.services import usage_tracker
    from backend.app.services.xtool_client import XtoolClient

    client = XtoolClient("192.0.2.42", serial_number="XTOOL-TEST")
    manager = MagicMock()
    manager.get_client.return_value = client
    manager.get_status.return_value = client.state
    db = MagicMock()
    await usage_tracker.on_print_start(5, {}, manager, db)
    assert 5 not in usage_tracker._active_sessions
    assert await usage_tracker.on_print_complete(5, {"status": "completed"}, manager, db, archive_id=1) == []
    db.execute.assert_not_called()


async def test_no_timelapse_is_looked_for_on_a_laser():
    from backend.app import main

    printer = SimpleNamespace(provider="xtool", id=1, ip_address="192.168.2.42", access_code="-", model=None)
    with patch("backend.app.services.bambu_ftp.list_files_async", new=AsyncMock()) as ftp:
        assert await main._list_timelapse_videos(printer) == ([], "timelapse")
    ftp.assert_not_awaited()


def test_the_firmware_row_is_the_installed_version_only():
    from backend.app.api.routes import firmware

    client = SimpleNamespace(state=SimpleNamespace(firmware_version="40.141.015"))
    printer = SimpleNamespace(id=2, name="M2", model=None, provider="xtool")
    with patch.object(firmware.printer_manager, "get_client", return_value=client):
        info = firmware._prusalink_update_info(printer)
    assert info.model == "xTool"
    assert info.current_version == "40.141.015"
    assert info.update_available is False


# ---------------------------------------------------- photos and clean-up


def _laser():
    return SimpleNamespace(
        id=6,
        name="M2",
        provider="xtool",
        model="xTool M2",
        ip_address="192.168.2.42",
        access_code="-",
        external_camera_enabled=False,
        external_camera_url=None,
        camera_rotation=0,
    )


_JPEG = b"\xff\xd8\xff\xe0 the bed after the job"


def _session_returning(*results):
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[MagicMock(scalar_one_or_none=MagicMock(return_value=r)) for r in results])
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


async def test_the_finish_photo_of_a_laser_is_its_camera_still(tmp_path):
    from backend.app import main
    from backend.app.services import xtool_camera

    with patch.object(xtool_camera, "snapshot", new=AsyncMock(return_value=_JPEG)) as snap:
        name = await main._save_xtool_finish_photo(6, _laser(), tmp_path, main.logging.getLogger("test"))
    snap.assert_awaited_once_with(6)
    assert name and name.startswith("finish_") and name.endswith(".jpg")
    assert (tmp_path / "photos" / name).read_bytes() == _JPEG


async def test_no_finish_photo_when_the_laser_camera_fails(tmp_path):
    from backend.app import main
    from backend.app.services import xtool_camera

    failing = AsyncMock(side_effect=xtool_camera.NoXtoolImage("the laser is not connected"))
    with patch.object(xtool_camera, "snapshot", new=failing):
        assert await main._save_xtool_finish_photo(6, _laser(), tmp_path, main.logging.getLogger("test")) is None
    assert not (tmp_path / "photos").exists() or not any((tmp_path / "photos").iterdir())


async def test_a_laser_snapshot_never_dials_the_chamber_camera():
    from backend.app import main
    from backend.app.services import xtool_camera

    chamber = AsyncMock(return_value=b"\xff\xd8 chamber")
    with (
        patch("backend.app.api.routes.settings.get_setting", new=AsyncMock(return_value=None)),
        patch("backend.app.main.async_session", _session_returning()),
        patch.object(xtool_camera, "snapshot", new=AsyncMock(return_value=_JPEG)),
        patch("backend.app.services.camera.capture_camera_frame_bytes", new=chamber),
    ):
        frame = await main._capture_snapshot_frame(6, _laser(), main.logging.getLogger("test"))
    assert frame == _JPEG
    chamber.assert_not_awaited()


async def test_a_laser_with_its_camera_off_gives_no_snapshot_and_no_chamber_attempt():
    from backend.app import main
    from backend.app.services import xtool_camera

    chamber = AsyncMock(return_value=b"\xff\xd8 chamber")
    with (
        patch("backend.app.api.routes.settings.get_setting", new=AsyncMock(return_value=None)),
        patch("backend.app.main.async_session", _session_returning()),
        patch.object(xtool_camera, "snapshot", new=AsyncMock(side_effect=xtool_camera.NoXtoolImage("off"))),
        patch("backend.app.services.camera.capture_camera_frame_bytes", new=chamber),
    ):
        assert await main._capture_snapshot_frame(6, _laser(), main.logging.getLogger("test")) is None
    chamber.assert_not_awaited()


async def test_no_sd_card_clean_up_on_a_laser():
    from backend.app import main

    delete = AsyncMock()
    with (
        patch("backend.app.main.async_session", _session_returning(_laser(), "xTool M2 · 17-12 10:42.3mf")),
        patch("backend.app.services.bambu_ftp.delete_file_async", delete),
    ):
        await main._cleanup_sd_card_after_print(6, "xTool M2 · 17-12 10:42", 366, main.logging.getLogger("test"))
    delete.assert_not_awaited()
