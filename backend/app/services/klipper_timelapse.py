"""Timelapses from moonraker-timelapse (Voron patch series, C4).

A Bambu print that recorded a timelapse ends with the video attached to its
archive, and — since #1397 — with the finish photo pulled out of the last
frame. A Klipper print ended with neither, because the client reported
``timelapse_was_active: False`` unconditionally and the whole scan is gated on
that flag. Plenty of Klipper users run moonraker-timelapse; their videos were
simply left on the printer.

Nothing about the scan itself needs to change. Upstream's flow — snapshot the
video directory at print start, diff it at completion, download, attach,
delete from the printer — is a clock-free design that works just as well
against Moonraker's ``timelapse`` file root as against a Bambu's SD card. This
module is only the four I/O calls that flow makes, spoken to Moonraker instead
of FTPS.

Paths: entries carry the file's path *relative to the timelapse root*, which
is what every Moonraker file endpoint wants. They never reach a filesystem —
the video is written under the archive directory by ``attach_timelapse``,
which does its own safe-join on the basename.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import quote

import httpx

from backend.app.services.moonraker_client import MAX_DOWNLOAD_BYTES, MoonrakerDownloadTooLarge

logger = logging.getLogger(__name__)

_TIMEOUT = 10.0
_DOWNLOAD_TIMEOUT = 300.0
# Same extensions the Bambu scan accepts, plus nothing: moonraker-timelapse
# writes MP4, and a stray file of another kind is not this print's video.
VIDEO_EXTENSIONS = (".mp4", ".avi", ".mov")


def _headers(printer) -> dict[str, str]:
    token = getattr(printer, "auth_token", None)
    return {"X-Api-Key": token} if token else {}


def _base_url(printer) -> str | None:
    url = getattr(printer, "api_url", None)
    return url.rstrip("/") if url else None


def is_klipper(printer) -> bool:
    return getattr(printer, "provider", "bambu") == "klipper"


async def list_videos(printer) -> list[dict[str, Any]]:
    """Videos in Moonraker's ``timelapse`` root, shaped like the FTP listing.

    Empty when the listing failed as well; :func:`read_videos` tells the two apart.
    """
    return (await read_videos(printer))[0]


async def read_videos(printer) -> tuple[list[dict[str, Any]], bool]:
    """``(videos, read)``: the listing, and whether Moonraker answered it.

    A baseline needs the second half: an empty listing from a host that did not
    answer would make every older video look like this print's (#3412). A
    printer without moonraker-timelapse has no such root and answers 404, which
    is an answer: no videos.
    """
    base_url = _base_url(printer)
    if not base_url:
        return [], True
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            response = await client.get(f"{base_url}/server/files/list?root=timelapse", headers=_headers(printer))
            if response.status_code == 404:
                return [], True
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:  # noqa: BLE001 - the host is down, or answered something else
        logger.debug("[TIMELAPSE] Moonraker listing failed for %s: %s", getattr(printer, "name", "?"), exc)
        return [], False

    files = payload.get("result", payload)
    if isinstance(files, dict):
        files = files.get("files") or []
    videos: list[dict[str, Any]] = []
    for entry in files if isinstance(files, list) else []:
        if not isinstance(entry, dict):
            continue
        path = str(entry.get("path") or entry.get("filename") or "")
        if not path.lower().endswith(VIDEO_EXTENSIONS):
            continue
        videos.append(
            {
                "name": path.rsplit("/", 1)[-1],
                "path": path,
                "is_directory": False,
                "size": int(entry.get("size") or 0),
                "modified": entry.get("modified"),
            }
        )
    return videos, True


async def download(printer, remote_path: str, expected_size: int | None = None) -> bytes | None:
    """Fetch one video. Returns None on any short or failed transfer.

    The length check is what makes the delete afterwards safe: a truncated
    download must leave the printer's copy alone so the next round can retry.
    """
    base_url = _base_url(printer)
    if not base_url:
        return None
    # The listing already told us how big it is, so an unreasonable video can be
    # refused without fetching a byte of it. A 4K timelapse of a long print is
    # the realistic case; buffering one whole is how this process runs out of
    # memory on a small container.
    if expected_size is not None and expected_size > MAX_DOWNLOAD_BYTES:
        logger.warning(
            "[TIMELAPSE] %s is %s bytes, over the %s limit - leaving it on the printer",
            remote_path,
            expected_size,
            MAX_DOWNLOAD_BYTES,
        )
        return None
    try:
        async with httpx.AsyncClient(timeout=_DOWNLOAD_TIMEOUT) as client:
            chunks: list[bytes] = []
            total = 0
            async with client.stream(
                "GET",
                f"{base_url}/server/files/timelapse/{quote(remote_path.lstrip('/'), safe='/')}",
                headers=_headers(printer),
            ) as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    # The listing's size is the server's claim; count the bytes
                    # actually arriving too.
                    if total > MAX_DOWNLOAD_BYTES:
                        raise MoonrakerDownloadTooLarge(f"{remote_path} exceeded the {MAX_DOWNLOAD_BYTES} byte limit")
                    chunks.append(chunk)
            content = b"".join(chunks)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[TIMELAPSE] Moonraker download of %s failed: %s", remote_path, exc)
        return None
    if expected_size is not None and len(content) != expected_size:
        logger.warning(
            "[TIMELAPSE] Moonraker served %s bytes of %s, expected %s — treating as a short read",
            len(content),
            remote_path,
            expected_size,
        )
        return None
    return content


async def settled(printer, remote_path: str, size: int, *, wait: float = 2.0) -> bool:
    """True once the file has stopped growing.

    moonraker-timelapse renders with ffmpeg after the print ends, and the file
    is listed while it is still being written. A video downloaded mid-render
    matches its own (short) listing and would pass the length check, so the
    original must not be deleted until the size has held still.
    """
    await asyncio.sleep(wait)
    for entry in await list_videos(printer):
        if entry["path"] == remote_path:
            return int(entry["size"]) == size
    # Gone from the listing between the download and now: nothing left to
    # protect, and the bytes in hand are all there will ever be.
    return True


async def delete(printer, remote_path: str) -> bool:
    """Remove the video from the printer, once it is safely attached.

    Not while "Delete timelapses from the printer after archiving" is off
    (#2842), the default since v1.4.1: the same setting as a Bambu's card.
    """
    from backend.app.services.bambu_ftp import _timelapse_delete_enabled

    base_url = _base_url(printer)
    if not base_url:
        return False
    if not await _timelapse_delete_enabled(remote_path, getattr(printer, "name", "")):
        return False
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            response = await client.delete(
                f"{base_url}/server/files/timelapse/{quote(remote_path.lstrip('/'), safe='/')}",
                headers=_headers(printer),
            )
            response.raise_for_status()
    except Exception as exc:  # noqa: BLE001 - the file stays; the next diff filters it by name
        logger.warning("[TIMELAPSE] Could not delete %s from Moonraker: %s", remote_path, exc)
        return False
    return True
