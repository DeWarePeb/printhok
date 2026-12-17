"""The camera picture of an xTool laser: a still from its overview camera (G2).

Without an external camera the camera routes turned an xTool laser away (G1:
"no built-in camera"), yet the M2 has three: ``far`` (the whole bed),
``near`` and ``side``. Studio does not stream them for a photo; it asks
``POST /v1/platform/camera/snap?name=<camera>``, which answers with a file name,
and fetches that JPEG over the ``file_stream`` socket. That is what the card,
the cam wall and the snapshot get here: the ``far`` still, refreshed every few
seconds on a stream. An external camera, when one is set, still wins.

Every still costs the laser a capture and a transfer, and the card and the cam
wall may ask at once, so a still is shared for a few seconds and one capture
runs at a time per laser.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any

from backend.app.services.xtool_client import PROVIDER, XtoolClient

logger = logging.getLogger(__name__)

# The overview camera: the bed and the workpiece, which is what a card wants.
CAMERA = "far"
# Viewers asking within this long share one capture.
CACHE_SECONDS = 3.0
# A capture takes the laser a moment; the stream does not need it faster.
STREAM_INTERVAL_SECONDS = 5.0

_cache: dict[int, tuple[float, bytes]] = {}
_locks: dict[int, asyncio.Lock] = {}


class NoXtoolImage(LookupError):
    """There is no picture to ask for (not connected, or someone is pairing)."""


def is_xtool(printer: Any) -> bool:
    return (getattr(printer, "provider", None) or "") == PROVIDER


def _client_for(printer_id: int) -> XtoolClient | None:
    from backend.app.services.printer_manager import printer_manager

    client = printer_manager.get_client(printer_id)
    return client if isinstance(client, XtoolClient) else None


async def snapshot(printer_id: int) -> bytes:
    """The overview camera's picture as JPEG, or NoXtoolImage."""
    client = _client_for(printer_id)
    if client is None or not client.state.connected:
        raise NoXtoolImage("the laser is not connected")
    lock = _locks.setdefault(printer_id, asyncio.Lock())
    async with lock:
        cached = _cache.get(printer_id)
        if cached and time.monotonic() - cached[0] < CACHE_SECONDS:
            return cached[1]
        try:
            jpeg = await asyncio.to_thread(client.snapshot, CAMERA)
        except ConnectionError as exc:
            raise NoXtoolImage(str(exc)) from exc
        if not jpeg.startswith(b"\xff\xd8"):
            raise ValueError(f"the laser's {CAMERA} camera sent {len(jpeg)} bytes that are not a JPEG")
        _cache[printer_id] = (time.monotonic(), jpeg)
        return jpeg


def _part(frame: bytes) -> bytes:
    head = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(frame)
    return head + frame + b"\r\n"


async def mjpeg_stream(
    printer_id: int,
    first_frame: bytes,
    is_disconnected: Callable[[], Awaitable[bool]],
    interval: float = STREAM_INTERVAL_SECONDS,
) -> AsyncGenerator[bytes, None]:
    """A fresh still every few seconds as MJPEG; a failed capture keeps the last one."""
    frame = first_frame
    while True:
        yield _part(frame)
        await asyncio.sleep(interval)
        if await is_disconnected():
            return
        try:
            frame = await snapshot(printer_id)
        except Exception as exc:  # noqa: BLE001 - keep showing the last picture
            logger.debug("xTool camera refresh failed for printer %s: %s", printer_id, exc)
