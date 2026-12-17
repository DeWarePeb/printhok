"""Attaching the printed file to a Prusa's fallback archive."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from backend.app.services import prusalink_archive
from backend.app.services.prusalink_client import PrusaLinkClient, PrusaLinkDownloadTooLarge

GCODE = b"; estimated printing time (normal mode) = 1h 0m 0s\nG28\n; filament used [g] = 100\n; filament_type = PLA\n"
PNG = b"\x89PNG\r\n\x1a\n preview"
FILE_REF = "/usb/PRINTM~1.GCO"
THUMB_REF = "/thumb/l/usb/PRINTM~1.GCO"


def _not_found():
    request = httpx.Request("GET", "http://192.0.2.62" + FILE_REF)
    return httpx.HTTPStatusError("404 Not Found", request=request, response=httpx.Response(404, request=request))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(prusalink_archive.settings, "base_dir", tmp_path)
    monkeypatch.setattr(prusalink_archive.settings, "archive_dir", tmp_path / "archive")
    archive = SimpleNamespace(
        id=370,
        file_path="",
        file_size=None,
        filename="x",
        thumbnail_path=None,
        print_time_seconds=None,
        filament_used_grams=None,
        filament_type=None,
        filament_color=None,
        cost=None,
        extra_data={"no_3mf_available": True, "no_3mf_reason": "prusalink"},
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=archive)))

    @asynccontextmanager
    async def session():
        yield db

    sleep = AsyncMock()
    price = AsyncMock(return_value=2.3)
    monkeypatch.setattr(prusalink_archive, "async_session", session)
    monkeypatch.setattr(prusalink_archive, "estimate_filament_cost", price)
    monkeypatch.setattr(prusalink_archive.asyncio, "sleep", sleep)

    client = PrusaLinkClient("http://192.0.2.62", "key")
    client._last_download_ref = FILE_REF
    client._last_thumbnail_ref = THUMB_REF
    client.state.gcode_file = "Printmal 6 kaarten.gcode"
    answers = {FILE_REF: [GCODE], THUMB_REF: [PNG]}

    def download(ref, max_bytes=0):
        queue = answers[ref]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    client.download_file = download
    manager = MagicMock()
    manager.get_client.return_value = client

    async def run():
        return await prusalink_archive.attach_print_file_to_archive(manager, 5, 370)

    return SimpleNamespace(
        run=run, archive=archive, answers=answers, sleep=sleep, price=price, client=client, root=tmp_path
    )


async def test_the_archive_gets_file_preview_and_cost(setup):
    assert await setup.run() is True
    archive = setup.archive
    assert (setup.root / archive.file_path).read_bytes() == GCODE
    assert (setup.root / archive.thumbnail_path).read_bytes() == PNG
    assert archive.filament_used_grams == 100
    assert archive.cost == 2.3
    assert setup.price.await_args.args[1:] == (100, "PLA")
    assert "no_3mf_available" not in archive.extra_data
    setup.sleep.assert_not_awaited()


async def test_a_file_still_being_uploaded_is_asked_for_again(setup):
    setup.answers[FILE_REF] = [_not_found(), _not_found(), GCODE]
    assert await setup.run() is True
    assert [c.args[0] for c in setup.sleep.await_args_list] == [10, 20]
    assert setup.archive.file_path


async def test_the_name_is_the_job_that_started_not_the_next_one(setup):
    setup.answers[FILE_REF] = [_not_found(), GCODE]

    async def next_job(_delay):
        setup.client.state.gcode_file = "other.gcode"
        setup.client._last_thumbnail_ref = "/thumb/l/usb/OTHER.GCO"

    setup.sleep.side_effect = next_job
    assert await setup.run() is True
    assert setup.archive.filename == "Printmal 6 kaarten.gcode"
    assert setup.archive.thumbnail_path


async def test_it_gives_up_in_the_end(setup):
    setup.answers[FILE_REF] = [_not_found()]
    assert await setup.run() is False
    assert setup.sleep.await_count == len(prusalink_archive._RETRY_DELAYS_SECONDS)
    assert setup.archive.file_path == ""


async def test_a_file_that_is_too_large_is_not_asked_for_again(setup):
    setup.answers[FILE_REF] = [PrusaLinkDownloadTooLarge("too large")]
    assert await setup.run() is False
    setup.sleep.assert_not_awaited()


@pytest.mark.parametrize("answer", [_not_found(), b"\xff\xd8 not a png"])
async def test_no_preview_is_no_reason_to_lose_the_file(setup, answer):
    setup.answers[THUMB_REF] = [answer]
    assert await setup.run() is True
    assert setup.archive.file_path
    assert setup.archive.thumbnail_path is None


async def test_a_cost_already_there_is_kept(setup):
    setup.archive.cost = 9.0
    assert await setup.run() is True
    assert setup.archive.cost == 9.0
