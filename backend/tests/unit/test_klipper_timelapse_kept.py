"""A Klipper timelapse that stays on the printer (#2842): the baseline and the delete setting."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import backend.app.main as main_module
from backend.app.services import bambu_ftp, klipper_timelapse


def _voron(handler, monkeypatch):
    original = klipper_timelapse.httpx.AsyncClient
    monkeypatch.setattr(
        klipper_timelapse.httpx,
        "AsyncClient",
        lambda *a, **kw: original(transport=httpx.MockTransport(handler)),
    )
    return SimpleNamespace(
        id=7, name="Voron", provider="klipper", api_url="http://voron.test", auth_token=None, ip_address="voron.test"
    )


@pytest.mark.asyncio
async def test_a_klipper_baseline_comes_from_moonraker(monkeypatch):
    """Kept videos (#2842) make the baseline matter; an FTPS walk of a Voron finds nothing."""
    printer = _voron(
        lambda request: httpx.Response(200, json={"result": [{"path": "old.mp4", "size": 5}]}), monkeypatch
    )
    monkeypatch.setattr(main_module, "_list_timelapse_directories", AsyncMock(side_effect=AssertionError("FTPS")))

    assert await main_module._read_timelapse_baseline(printer) == ({"old.mp4"}, True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "read"), [(404, True), (502, False)])
async def test_a_klipper_baseline_knows_an_empty_answer_from_none(monkeypatch, status, read):
    printer = _voron(lambda request: httpx.Response(status), monkeypatch)

    assert await main_module._read_timelapse_baseline(printer) == (set(), read)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_a_klipper_timelapse_follows_the_delete_setting(monkeypatch, enabled):
    deleted = []

    def handler(request):
        deleted.append(request.url.path)
        return httpx.Response(200, json={})

    printer = _voron(handler, monkeypatch)
    monkeypatch.setattr(bambu_ftp, "_timelapse_delete_enabled", AsyncMock(return_value=enabled))

    assert await klipper_timelapse.delete(printer, "v.mp4") is enabled
    assert deleted == (["/server/files/timelapse/v.mp4"] if enabled else [])
