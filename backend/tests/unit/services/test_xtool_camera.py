"""xTool camera: a still from the laser's overview camera stands in for a camera (G2)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from backend.app.services import xtool_camera
from backend.app.services.xtool_client import XtoolClient

JPEG = b"\xff\xd8\xff\xe0 a laser bed"


class _FakeClient(XtoolClient):
    def __init__(self, pictures=None, connected=True):
        super().__init__("192.0.2.42", serial_number="XTOOL-TEST")
        self.state.connected = connected
        self._pictures = list(pictures) if pictures is not None else [JPEG]
        self.asked: list[str] = []

    def snapshot(self, camera="far"):
        self.asked.append(camera)
        picture = self._pictures.pop(0) if len(self._pictures) > 1 else self._pictures[0]
        if isinstance(picture, Exception):
            raise picture
        return picture


@pytest.fixture(autouse=True)
def _empty_cache():
    xtool_camera._cache.clear()
    xtool_camera._locks.clear()
    yield
    xtool_camera._cache.clear()
    xtool_camera._locks.clear()


def _snapshot(client):
    with patch("backend.app.services.xtool_camera._client_for", return_value=client):
        return asyncio.run(xtool_camera.snapshot(6))


@pytest.mark.parametrize(
    ("provider", "is_xtool"), [("xtool", True), ("prusalink", False), ("bambu", False), (None, False)]
)
def test_provider_decides_the_camera_path(provider, is_xtool):
    assert xtool_camera.is_xtool(SimpleNamespace(provider=provider)) is is_xtool


def test_a_mock_printer_is_not_a_laser():
    assert xtool_camera.is_xtool(MagicMock()) is False


def test_the_overview_camera_is_asked_and_shared_for_a_moment():
    client = _FakeClient([JPEG, b"\xff\xd8 later"])
    assert _snapshot(client) == JPEG
    assert _snapshot(client) == JPEG
    assert client.asked == ["far"]


def test_after_the_cache_window_the_laser_is_asked_again():
    client = _FakeClient([JPEG, b"\xff\xd8 later"])
    assert _snapshot(client) == JPEG
    xtool_camera._cache[6] = (xtool_camera._cache[6][0] - xtool_camera.CACHE_SECONDS - 1, JPEG)
    assert _snapshot(client) == b"\xff\xd8 later"
    assert client.asked == ["far", "far"]


def test_no_connection_means_no_picture():
    with pytest.raises(xtool_camera.NoXtoolImage, match="not connected"):
        _snapshot(_FakeClient(connected=False))
    with (
        patch("backend.app.services.xtool_camera._client_for", return_value=None),
        pytest.raises(xtool_camera.NoXtoolImage),
    ):
        asyncio.run(xtool_camera.snapshot(6))


def test_a_pairing_in_progress_means_no_picture_not_an_error():
    with pytest.raises(xtool_camera.NoXtoolImage, match="pairing"):
        _snapshot(_FakeClient([ConnectionError("someone is pairing with the laser")]))


def test_bytes_that_are_not_a_jpeg_are_refused_and_not_cached():
    with pytest.raises(ValueError, match="not a JPEG"):
        _snapshot(_FakeClient([b"<html>"]))
    assert xtool_camera._cache == {}


def test_stream_repeats_and_keeps_the_last_picture_on_failure():
    disconnected = iter([False, False, True])

    async def is_disconnected():
        return next(disconnected)

    async def run():
        with (
            patch("backend.app.services.xtool_camera.snapshot", side_effect=[b"two", RuntimeError("gone")]),
            patch("backend.app.services.xtool_camera.asyncio.sleep", return_value=None),
        ):
            return [part async for part in xtool_camera.mjpeg_stream(6, b"one", is_disconnected, interval=0)]

    parts = asyncio.run(run())
    assert len(parts) == 3
    assert parts[0].startswith(b"--frame\r\nContent-Type: image/jpeg\r\n")
    assert parts[0].endswith(b"\r\n\r\none\r\n")
    assert parts[1].endswith(b"two\r\n")
    assert parts[2].endswith(b"two\r\n")
