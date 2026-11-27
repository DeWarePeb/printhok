"""PrusaLink camera: the job's preview image stands in for a camera (F2)."""

import asyncio
import io
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from backend.app.services import prusalink_camera
from backend.app.services.prusalink_client import PrusaLinkClient


def _png(mode="RGBA", color=(255, 0, 0, 128)) -> bytes:
    out = io.BytesIO()
    Image.new(mode, (16, 12), color).save(out, "PNG")
    return out.getvalue()


class _FakeClient(PrusaLinkClient):
    def __init__(self, ref="/thumb/l/usb/KEYCHA~1.BGC", data=None):
        super().__init__("http://frits.test", "key")
        self._last_thumbnail_ref = ref
        self._data = data if data is not None else _png()
        self.downloads: list[tuple[str, int]] = []

    def download_file(self, remote_name, max_bytes=0):
        self.downloads.append((remote_name, max_bytes))
        return self._data


@pytest.fixture(autouse=True)
def _empty_cache():
    prusalink_camera._cache.clear()
    yield
    prusalink_camera._cache.clear()


@pytest.mark.parametrize(
    ("provider", "is_prusa", "lacks"),
    [
        ("prusalink", True, False),
        ("klipper", False, True),
        ("bambu", False, False),
        ("", False, False),
        (None, False, False),
    ],
)
def test_provider_decides_the_camera_path(provider, is_prusa, lacks):
    printer = SimpleNamespace(provider=provider)
    assert prusalink_camera.is_prusalink(printer) is is_prusa
    assert prusalink_camera.lacks_builtin_camera(printer) is lacks


def test_a_mock_printer_keeps_the_bambu_path():
    # Route tests hand in MagicMock printers; those must not be turned away.
    assert prusalink_camera.lacks_builtin_camera(MagicMock()) is False
    assert prusalink_camera.is_prusalink(MagicMock()) is False


@pytest.mark.parametrize("mode", ["RGBA", "P", "RGB", "L"])
def test_png_becomes_jpeg(mode):
    color = (255, 0, 0, 128) if mode == "RGBA" else 3 if mode in ("P", "L") else (1, 2, 3)
    jpeg = prusalink_camera.to_jpeg(_png(mode, color))
    assert jpeg[:3] == b"\xff\xd8\xff"
    with Image.open(io.BytesIO(jpeg)) as img:
        assert img.size == (16, 12)
        assert img.mode == "RGB"


def test_snapshot_fetches_once_per_reference():
    client = _FakeClient()
    first = prusalink_camera.snapshot_sync(5, client)
    second = prusalink_camera.snapshot_sync(5, client)
    assert first == second
    assert client.downloads == [("/thumb/l/usb/KEYCHA~1.BGC", prusalink_camera.THUMBNAIL_MAX_BYTES)]

    client._last_thumbnail_ref = "/thumb/l/usb/OTHER~1.BGC"
    prusalink_camera.snapshot_sync(5, client)
    assert len(client.downloads) == 2


def test_snapshot_refetches_after_the_cache_window():
    client = _FakeClient()
    with patch("backend.app.services.prusalink_camera.time.monotonic", side_effect=[0.0, 10_000.0, 10_000.0]):
        prusalink_camera.snapshot_sync(5, client)
        prusalink_camera.snapshot_sync(5, client)
    assert len(client.downloads) == 2


def test_no_job_seen_means_no_image():
    with pytest.raises(prusalink_camera.NoPrusaLinkImage):
        prusalink_camera.snapshot_sync(5, _FakeClient(ref=None))


def test_snapshot_needs_a_connected_prusalink_client():
    with (
        patch("backend.app.services.printer_manager.printer_manager.get_client", return_value=None),
        pytest.raises(prusalink_camera.NoPrusaLinkImage),
    ):
        asyncio.run(prusalink_camera.snapshot(5))


def test_stream_repeats_and_keeps_the_last_picture_on_failure():
    disconnected = iter([False, False, True])

    async def is_disconnected():
        return next(disconnected)

    async def run():
        with (
            patch("backend.app.services.prusalink_camera.snapshot", side_effect=[b"two", RuntimeError("gone")]),
            patch("backend.app.services.prusalink_camera.asyncio.sleep", return_value=None),
        ):
            return [part async for part in prusalink_camera.mjpeg_stream(5, b"one", is_disconnected, interval=0)]

    parts = asyncio.run(run())
    assert len(parts) == 3
    assert parts[0].startswith(b"--frame\r\nContent-Type: image/jpeg\r\n")
    assert parts[0].endswith(b"\r\n\r\none\r\n")
    assert parts[1].endswith(b"two\r\n")
    assert parts[2].endswith(b"two\r\n")  # the failed refresh kept the last good one
