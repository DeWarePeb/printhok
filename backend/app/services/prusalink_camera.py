"""The camera picture of a PrusaLink printer: its job's preview image (F2).

A Core One has no camera PrusaLink serves (the optional Prusa camera talks to
Prusa Connect only), so without an external camera the camera routes fell
through to the Bambu paths and dialled port 6000 or RTSP on the printer, which
answers neither. What PrusaLink does serve is the thumbnail the slicer put in
the file, under the job's ``refs.thumbnail``. That is what the card, the cam
wall and the snapshot get: a still of what is printing, refreshed when the
job changes. An external camera, when one is set, still wins.
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any

from PIL import Image

from backend.app.services.prusalink_client import PROVIDER, PrusaLinkClient

logger = logging.getLogger(__name__)

# A slicer thumbnail is tens of kilobytes; anything near this is not one.
THUMBNAIL_MAX_BYTES = 4 * 1024 * 1024
# The same reference can be a different file after a re-upload under the
# same 8.3 name, so a cached picture is only trusted for a while.
CACHE_SECONDS = 600.0
# The picture changes once per job, so the stream only repeats it, slowly.
STREAM_INTERVAL_SECONDS = 5.0

_cache: dict[int, tuple[str, float, bytes]] = {}


class NoPrusaLinkImage(LookupError):
    """There is no picture to show (not connected, or no job seen yet)."""


def is_prusalink(printer: Any) -> bool:
    return (getattr(printer, "provider", None) or "") == PROVIDER


def lacks_builtin_camera(printer: Any) -> bool:
    """A Klipper (or other non-Bambu) printer: nothing on port 6000 or RTSP."""
    provider = getattr(printer, "provider", None)
    return isinstance(provider, str) and provider not in ("", "bambu", PROVIDER)


def lacks_ftps(printer: Any) -> bool:
    """Any printer that is not a Bambu: no FTPS file service, nor a Bambu camera."""
    provider = getattr(printer, "provider", None)
    return isinstance(provider, str) and provider not in ("", "bambu")


def to_jpeg(data: bytes) -> bytes:
    """PrusaLink serves PNG with transparency; the camera routes promise JPEG."""
    with Image.open(io.BytesIO(data)) as img:
        img.load()
        if img.mode in ("RGBA", "LA", "P"):
            rgba = img.convert("RGBA")
            rgb = Image.new("RGB", rgba.size, (255, 255, 255))
            rgb.paste(rgba, mask=rgba.getchannel("A"))
        else:
            rgb = img.convert("RGB")
    out = io.BytesIO()
    rgb.save(out, "JPEG", quality=90)
    return out.getvalue()


def _client_for(printer_id: int) -> PrusaLinkClient | None:
    from backend.app.services.printer_manager import printer_manager

    client = printer_manager.get_client(printer_id)
    return client if isinstance(client, PrusaLinkClient) else None


def snapshot_sync(printer_id: int, client: PrusaLinkClient) -> bytes:
    ref = client.last_thumbnail_ref
    if not ref:
        raise NoPrusaLinkImage("no job seen yet, so no preview image")
    cached = _cache.get(printer_id)
    if cached and cached[0] == ref and time.monotonic() - cached[1] < CACHE_SECONDS:
        return cached[2]
    jpeg = to_jpeg(client.download_file(ref, max_bytes=THUMBNAIL_MAX_BYTES))
    _cache[printer_id] = (ref, time.monotonic(), jpeg)
    return jpeg


async def snapshot(printer_id: int) -> bytes:
    """The current picture as JPEG, or NoPrusaLinkImage."""
    client = _client_for(printer_id)
    if client is None:
        raise NoPrusaLinkImage("printer not connected")
    return await asyncio.to_thread(snapshot_sync, printer_id, client)


def _part(frame: bytes) -> bytes:
    head = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(frame)
    return head + frame + b"\r\n"


async def mjpeg_stream(
    printer_id: int,
    first_frame: bytes,
    is_disconnected: Callable[[], Awaitable[bool]],
    interval: float = STREAM_INTERVAL_SECONDS,
) -> AsyncGenerator[bytes, None]:
    """Repeat the picture as an MJPEG stream, picking up a new job's image.

    Repeating is what keeps an ``<img>`` on a multipart stream showing it, and
    a fetch that fails mid-stream keeps the last good picture rather than
    ending the stream.
    """
    frame = first_frame
    while True:
        yield _part(frame)
        await asyncio.sleep(interval)
        if await is_disconnected():
            return
        try:
            frame = await snapshot(printer_id)
        except Exception as exc:  # noqa: BLE001 - keep showing the last picture
            logger.debug("PrusaLink preview refresh failed for printer %s: %s", printer_id, exc)
