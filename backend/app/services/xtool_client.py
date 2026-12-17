"""xTool lasers over xTool's V2 protocol, shaped like ``BambuMQTTClient``.

Fourth provider, after Bambu (MQTT), Klipper (Moonraker) and PrusaLink. Same
idea as ``PrusaLinkClient``: every consumer reads a ``PrinterState`` off
``client.state`` and calls a handful of methods, so a laser is a client whose
``state`` is filled from the device. Written for the xTool M2 (``JS002``),
the laser-and-inkjet machine in the shop; the transport is in
``xtool_wsv2.py``.

The *watching* half only:

- connection and pairing (the device hands this client a token once its
  button is pressed; the token is kept in the printer row's ``auth_token``),
- status, from ``POST /v1/platform/device/state/sync`` every few seconds and
  the ``/v1/platform/device/state`` push in between,
- the job lifecycle, from the status and the ``/v1/platform/device/process``
  events (start, pause, resume, cancel, finish), with the job's duration,
- pause, resume and cancel over ``/v1/project/device/control``,
- the lid and the alarm, in ``raw_data``.

A laser has no nozzle, bed, filament or layers: temperatures stay empty and
there is no spool slot. The device reports no file name and no progress while
a job runs, so a job is named after the machine, its laser head's power when
the head reports one, and the local time it started (``xTool M2 · 20 W blue ·
17-12 14:32``); its progress stays 0 until it finishes. The task id goes out
as the job's ``subtask_id``, so after a restart the archive is found again by
id, not by a name whose time would then differ. ``snapshot`` takes a still
from one of the cameras (G2, ``xtool_camera.py``). Sending jobs (``.xf``
projects from xTool Studio) is not here; ``start_print`` and ``upload_file``
return ``False`` and the scheduler refuses the printer before it gets that far.

Pairing etiquette, learned from the Home Assistant integration
(thecodingdad/ha-xtool#101): while the device waits for its button to pair
some *other* client it reports the mode ``SecureConfirm``, and any request
from an already connected client ends that pairing with "device is busy".
So while the device reports that mode this client sends nothing but the
heartbeat, for at most 20 seconds.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from backend.app.services.bambu_mqtt import MQTTLogEntry, PrinterState
from backend.app.services.xtool_wsv2 import (
    PORT,
    XtoolConnection,
    XtoolFileError,
    XtoolPairingFailed,
    XtoolPairingRequired,
    XtoolRequestError,
)

logger = logging.getLogger(__name__)

PROVIDER = "xtool"

PATH_STATE = "/v1/platform/device/state"
PATH_STATE_SYNC = "/v1/platform/device/state/sync"
PATH_PROCESS = "/v1/platform/device/process"
PATH_ALARM = "/v1/platform/device/alarm"
PATH_MACHINE_INFO = "/v1/platform/device/machine-info"
PATH_STATISTICS = "/v1/project/process/statistics"
PATH_LID = "/v1/project/peripheral/lid"
# Asked on connect; the device also pushes it when a head is swapped.
PATH_LASER_HEAD = "/v1/project/laser-head/info"
PATH_CONTROL = "/v1/project/device/control"
# POST ?name=far|near|side answers {filename}; the JPEG then comes over file_stream.
PATH_CAMERA_SNAP = "/v1/platform/camera/snap"
SNAPSHOT_TIMEOUT = 15.0

# The M2's modes (Studio's JS002 bundle) and the older P_* names some
# firmware still sends, onto the Bambu gcode_state vocabulary. Framing and
# a job waiting for its start are not jobs: the laser is not cutting yet.
_MODE_MAP: dict[str, str] = {
    "Initial": "IDLE",
    "Idle": "IDLE",
    "Sleep": "IDLE",
    "SecureConfirm": "IDLE",
    "WorkReady": "IDLE",
    "WorkPlay": "RUNNING",
    "WorkPause": "PAUSE",
    "WorkDone": "FINISH",
    "finish": "FINISH",
    "Error": "FAILED",
    "P_IDLE": "IDLE",
    "P_SLEEP": "IDLE",
    "P_INITIALIZING": "IDLE",
    "P_SECURE_CONFIRM": "IDLE",
    "P_FRAMING": "IDLE",
    "P_FRAME_READY": "IDLE",
    "P_PROCESSING_READY": "IDLE",
    "P_PROCESSING": "RUNNING",
    "P_WORKING": "RUNNING",
    "P_PAUSE": "PAUSE",
    "P_FINISH": "FINISH",
    "P_FINISH_PROCESSING": "FINISH",
    "P_ERROR": "FAILED",
    "P_EMERGENCY_STOP": "FAILED",
}
# Cancelling: the job is ending, but has not ended yet.
_CANCELLING_MODES = frozenset({"WorkCancel"})
_PAIRING_MODES = frozenset({"SecureConfirm", "P_SECURE_CONFIRM"})
_ACTIVE = ("RUNNING", "PAUSE")

# How long polls stay quiet while someone else pairs (the device waits 15 s).
QUIET_WHILE_PAIRING = 20.0
# Statistics (lifetime counters, the last job's time) every this many polls.
STATISTICS_EVERY = 6
# Reconnect delays after a lost connection, in seconds.
_RECONNECT_DELAYS = (2.0, 5.0, 10.0, 30.0, 60.0)
# Commands from the app wait this long for the device.
COMMAND_TIMEOUT = 10.0


def map_mode(mode: Any) -> str | None:
    """The gcode_state for an M2 mode, or None for a mode this client does not know."""
    return _MODE_MAP.get(mode) if isinstance(mode, str) else None


def host_from_address(address: str) -> str:
    """The host of ``192.168.2.42``, ``http://192.168.2.42`` or ``wss://m2.lan:28900``."""
    address = (address or "").strip()
    if not address:
        return ""
    parsed = urlparse(address if "://" in address else f"http://{address}")
    return parsed.hostname or ""


def card_fields(raw_data: Any) -> dict[str, Any]:
    """What the printer card shows for a laser instead of a 3D printer's numbers.

    ``laser_job_started_at``: when the running job started (ISO, UTC), because
    the laser reports no progress, only that a job runs.
    ``laser_work_seconds``: the laser's own working-time counter
    (statistics ``totalTime``, seconds), not the hours Printhok has archived.
    Both None for any other printer.
    """
    raw = _as_dict(raw_data)
    if raw.get("provider") != PROVIDER:
        return {"laser_job_started_at": None, "laser_work_seconds": None}
    started = raw.get("job_started_at")
    total = _to_int(_as_dict(raw.get("statistics")).get("totalTime"))
    return {
        "laser_job_started_at": started if isinstance(started, str) else None,
        "laser_work_seconds": total if total is not None and total >= 0 else None,
    }


# The power word in a head type such as ``LASER_BLUE_20W``.
_HEAD_POWER = re.compile(r"(\d+(?:\.\d+)?)W", re.IGNORECASE)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _to_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def head_label(info: Any) -> str | None:
    """``20 W blue`` from the laser head's info, or None when it names no power.

    The M2 (firmware 40.141.015) answers ``laser-head/info`` with no ``power``
    but a ``type`` such as ``LASER_BLUE_20W`` (and ``typeId`` 21): the power
    and the source are read from that. A ``power`` field, as Studio's docs
    have it, is taken first when a head sends one.
    """
    info = _as_dict(info)
    power = info.get("power")
    if not isinstance(power, bool) and isinstance(power, (int, float, str)):
        try:
            watts = float(power)
        except ValueError:
            watts = 0.0
        if watts > 0:
            return f"{watts:g} W"
    kind = info.get("type")
    if not isinstance(kind, str):
        return None
    words = [w for w in kind.split("_") if w]
    for i, word in enumerate(words):
        match = _HEAD_POWER.fullmatch(word)
        if match is None or float(match.group(1)) <= 0:
            continue
        rest = [w for j, w in enumerate(words) if j != i and w.upper() != "LASER"]
        source = " ".join(w.lower() if len(w) > 2 else w.upper() for w in rest)
        return f"{float(match.group(1)):g} W {source}".rstrip()
    return None


def job_name(started: datetime, machine: str | None = None, head: str | None = None) -> str:
    """The device reports no file name: what ran, on what, and when it started."""
    parts = [machine or "xTool"]
    if head:
        parts.append(head)
    parts.append(started.strftime("%d-%m %H:%M"))
    return " · ".join(parts)


class XtoolClient:
    """xTool-backed printer client with the ``BambuMQTTClient`` surface."""

    STALE_AFTER_SECONDS = 30.0

    def __init__(
        self,
        address: str,
        auth_token: str | None = None,
        *,
        serial_number: str = "",
        model: str | None = None,
        on_state_change: Callable[[PrinterState], None] | None = None,
        on_print_start: Callable[[dict], None] | None = None,
        on_print_complete: Callable[[dict], None] | None = None,
        on_layer_change: Callable[[int], None] | None = None,  # noqa: ARG002 - a laser has no layers
        on_print_progress: Callable[[int], None] | None = None,
        on_bed_temp_update: Callable[[float], None] | None = None,  # noqa: ARG002 - nor a bed
        on_print_running_observed: Callable[[dict], None] | None = None,
        on_pairing_token: Callable[[str], None] | None = None,
        poll_interval: float = 5.0,
        port: int = PORT,
        **_ignored_bambu_callbacks: Any,
    ) -> None:
        host = host_from_address(address)
        if not host:
            raise ValueError("an address is required for xTool printers")
        self.host = host
        self.port = port
        self.ip_address = host
        self.auth_token = auth_token or ""
        self.serial_number = serial_number
        self.model = model
        self.access_code = "-"
        self.poll_interval = poll_interval

        self.on_state_change = on_state_change
        self.on_print_start = on_print_start
        self.on_print_complete = on_print_complete
        self.on_print_progress = on_print_progress
        self.on_print_running_observed = on_print_running_observed
        self.on_pairing_token = on_pairing_token

        self.state = PrinterState()
        self.state.temperatures = {}
        self.last_connect_error: str | None = None
        self.pairing_required = False
        self.device_serial: str | None = None
        self.device_name: str | None = None
        self._last_message_time: float = 0.0
        self._report_messages_since_connect: int = 0
        self._drying_targets: dict[int, dict] = {}  # read by printer_manager.get_drying_targets
        self._logs: list[MQTTLogEntry] = []
        self._logging_enabled = False

        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._conn: XtoolConnection | None = None
        self._bg: set[asyncio.Task] = set()

        self._has_sample = False
        self._mode: str | None = None
        self._task_id: str | None = None
        self._last_action: str | None = None
        self._cancel_seen = False
        self._job_started_at: float | None = None
        # The same moment on the wall clock, for the card's "running 7 min".
        self._job_started_wall: float | None = None
        self._quiet_until: float = 0.0
        self._polls = 0
        self._lid_open: bool | None = None
        self._alarm: Any = None
        self._statistics: dict[str, Any] = {}
        self._last_job_seconds: int | None = None
        self._last_job_seconds_at_start: int | None = None
        self._laser_head: Any = None
        self._head: str | None = None
        self._job_name: str | None = None

    # ---------------------------------------------------------- lifecycle

    def connect(self, loop: Any = None) -> None:  # noqa: ARG002 - signature parity with BambuMQTTClient
        """Start the connection thread; it connects, polls and reconnects on its own."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._report_messages_since_connect = 0
        self._stamp_raw_data()
        self._thread = threading.Thread(target=self._run_thread, name=f"xtool-{self.host}", daemon=True)
        self._thread.start()

    def disconnect(self, timeout: float = 0) -> None:
        self._stop.set()
        loop, task = self._loop, self._task
        if loop is not None and task is not None and not task.done():
            loop.call_soon_threadsafe(task.cancel)
        thread = self._thread
        if thread and thread.is_alive() and timeout > 0:
            thread.join(timeout)
        self._thread = None
        self.state.connected = False

    def _run_thread(self) -> None:
        try:
            asyncio.run(self._run())
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 - the thread must not take the process with it
            logger.exception("[%s] xTool connection thread stopped", self.serial_number)
        finally:
            self._loop = None
            self._task = None
            self.state.connected = False

    async def _run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.current_task()
        attempt = 0
        while not self._stop.is_set():
            try:
                await self._session()
                attempt = 0
            except asyncio.CancelledError:
                raise
            except XtoolPairingRequired as exc:
                # Asking again without a button press only puts the device in
                # its pairing screen; wait for someone to pair from the dialog.
                self.pairing_required = True
                self._mark_unreachable(f"pairing required: {exc}. Pair the laser again from the printer settings")
                return
            except Exception as exc:  # noqa: BLE001 - every other failure is a retry
                self._mark_unreachable(str(exc) or type(exc).__name__)
            finally:
                conn, self._conn = self._conn, None
                if conn is not None:
                    await conn.close("session ended")
            if self._stop.is_set():
                return
            delay = _RECONNECT_DELAYS[min(attempt, len(_RECONNECT_DELAYS) - 1)]
            attempt += 1
            await asyncio.sleep(delay)

    async def _session(self) -> None:
        conn = XtoolConnection(self.host, token=self.auth_token, port=self.port, on_push=self._on_push)
        self._conn = conn
        await conn.open()
        self.pairing_required = False
        if conn.token and conn.token != self.auth_token:
            self.auth_token = conn.token
            logger.info("[%s] the laser issued a new pairing token", self.serial_number)
            if self.on_pairing_token:
                self.on_pairing_token(conn.token)
        logger.info("[%s] connected to xTool at %s", self.serial_number, self.host)
        self._has_sample = False
        self._polls = 0
        await self._read_identity(conn)
        while not self._stop.is_set() and not conn.closed.is_set():
            await self._poll(conn)
            try:
                await asyncio.wait_for(conn.wait_closed(), self.poll_interval)
            except TimeoutError:
                pass
        if conn.closed.is_set():
            raise ConnectionError(conn.close_reason or "connection closed")

    async def _read_identity(self, conn: XtoolConnection) -> None:
        try:
            info = _as_dict(await conn.request(PATH_MACHINE_INFO, "GET"))
        except (TimeoutError, XtoolRequestError) as exc:
            logger.debug("[%s] machine-info failed: %s", self.serial_number, exc)
        else:
            self._apply_machine_info(info)
        try:
            head = await conn.request(PATH_LASER_HEAD, "GET")
        except (TimeoutError, XtoolRequestError) as exc:
            logger.debug("[%s] laser-head/info failed: %s", self.serial_number, exc)
            return
        # INFO on purpose: the reply's shape is not documented anywhere yet.
        logger.info("[%s] laser head: %s", self.serial_number, head)
        self._apply_laser_head(head)

    def _apply_laser_head(self, info: Any) -> None:
        self._laser_head = info
        self._head = head_label(info)

    def _apply_machine_info(self, info: dict[str, Any]) -> None:
        firmware = info.get("firmware")
        version = None
        if isinstance(firmware, dict):
            version = firmware.get("package_version") or firmware.get("version")
        elif isinstance(firmware, str):
            version = firmware
        if version:
            self.state.firmware_version = str(version)
        if info.get("sn"):
            self.device_serial = str(info["sn"])
        if info.get("deviceName"):
            self.device_name = str(info["deviceName"])

    # -------------------------------------------------------------- polls

    @property
    def quiet(self) -> bool:
        """Someone else is pairing: send nothing but the heartbeat."""
        return time.monotonic() < self._quiet_until

    async def _poll(self, conn: XtoolConnection) -> None:
        if self.quiet:
            return
        try:
            snapshot = _as_dict(await conn.request(PATH_STATE_SYNC, "POST"))
        except (TimeoutError, XtoolRequestError) as exc:
            logger.debug("[%s] state/sync failed: %s", self.serial_number, exc)
            return
        cur = _as_dict(snapshot.get("curMode")) or snapshot
        try:
            lid = _as_dict(await conn.request(PATH_LID, "GET"))
            self._apply_lid(lid)
        except (TimeoutError, XtoolRequestError):
            pass
        if self._polls % STATISTICS_EVERY == 0:
            await self._read_statistics(conn)
        self._polls += 1
        self._apply_mode(cur.get("mode"), cur.get("taskId"))

    async def _read_statistics(self, conn: XtoolConnection) -> dict[str, Any]:
        try:
            stats = _as_dict(await conn.request(PATH_STATISTICS, "GET"))
        except (TimeoutError, XtoolRequestError):
            return {}
        if stats:
            self._statistics = stats
            single = _to_int(stats.get("singleTime"))
            if single is not None:
                self._last_job_seconds = single
        return stats

    def _apply_lid(self, lid: dict[str, Any]) -> None:
        value = lid.get("state")
        if isinstance(value, bool):
            self._lid_open = value
        elif isinstance(value, str):
            self._lid_open = value == "on"

    # -------------------------------------------------------------- pushes

    def _on_push(self, event: dict[str, Any]) -> None:
        """A push from the device, on the connection's event loop."""
        data = event.get("data")
        if event.get("method") == "REPORT" and isinstance(data, dict):
            for url, payload in data.items():
                self._on_report(url, payload)
        elif isinstance(data, list):
            # NOTIFY / NOTIFY-RECORD: a list of {name, content} notices.
            for notice in data:
                if isinstance(notice, dict) and notice.get("name") == PATH_PROCESS:
                    self._on_process(_as_dict(notice.get("content") or notice.get("info")))
        elif isinstance(event.get("url"), str):
            self._on_report(event["url"], data)

    def _on_report(self, url: str, payload: Any) -> None:
        if url == PATH_STATE:
            body = _as_dict(payload)
            cur = _as_dict(body.get("curMode")) or body
            self._apply_mode(cur.get("mode"), cur.get("taskId"))
        elif url == PATH_PROCESS:
            self._on_process(_as_dict(_as_dict(payload).get("content")))
        elif url == PATH_LID:
            self._apply_lid(_as_dict(payload))
            self._publish()
        elif url == PATH_ALARM:
            self._alarm = payload or None
            self._publish()
        elif url == PATH_MACHINE_INFO:
            self._apply_machine_info(_as_dict(payload))
        elif url == PATH_LASER_HEAD:
            logger.info("[%s] laser head changed: %s", self.serial_number, payload)
            self._apply_laser_head(payload)
            self._publish()

    def _on_process(self, content: dict[str, Any]) -> None:
        """A job event: start, ready, pause, resume, cancel or finish."""
        action = str(content.get("action") or "").lower()
        if content.get("taskId"):
            self._task_id = str(content["taskId"])
        self._last_action = action
        if action == "start":
            self._cancel_seen = False
            self._set_state("RUNNING")
        elif action == "pause":
            self._set_state("PAUSE")
        elif action == "resume":
            self._set_state("RUNNING")
        elif action == "cancel":
            self._cancel_seen = True
            if self.state.state in _ACTIVE:
                self._set_state("IDLE")
        elif action == "finish":
            if self.state.state in _ACTIVE:
                self._set_state("FINISH")

    # --------------------------------------------------------------- state

    def _apply_mode(self, mode: Any, task_id: Any = None) -> None:
        if task_id:
            self._task_id = str(task_id)
        if isinstance(mode, str):
            self._mode = mode
            if mode in _PAIRING_MODES:
                self._quiet_until = time.monotonic() + QUIET_WHILE_PAIRING
            else:
                self._quiet_until = 0.0
        if mode in _CANCELLING_MODES:
            self._cancel_seen = True
            self._publish()
            return
        new_state = map_mode(mode)
        if new_state is None:
            if isinstance(mode, str) and mode:
                logger.debug("[%s] unknown xTool mode %r, state unchanged", self.serial_number, mode)
            self._publish()
            return
        self._set_state(new_state)

    def _set_state(self, new_state: str) -> None:
        previous = self.state.state if self._has_sample else None
        self.state.state = new_state
        self.state.connected = True
        self.last_connect_error = None
        self._last_message_time = time.monotonic()
        self._report_messages_since_connect += 1
        if new_state in _ACTIVE and previous not in _ACTIVE:
            # A job starts, or the first sample shows one already running.
            self._job_name = None
            # Set here, not in _emit: raw data is stamped before that runs.
            self._job_started_wall = time.time()
        elif new_state not in _ACTIVE:
            self._job_started_wall = None
        if new_state in _ACTIVE or new_state == "FINISH":
            if self._job_name is None:
                # Named once, when first seen: a pause or a finish keeps the name.
                self._job_name = job_name(datetime.now().astimezone(), self.model, self._head)
            self.state.gcode_file = self._job_name
            self.state.subtask_name = self._job_name
            self.state.current_print = self._job_name
        elif new_state == "IDLE" and previous not in _ACTIVE:
            self.state.gcode_file = None
            self.state.subtask_name = None
            self.state.current_print = None
            self._job_name = None
        self.state.progress = 100.0 if new_state == "FINISH" else 0.0
        self.state.remaining_time = 0
        self.state.layer_num = 0
        self.state.total_layers = 0
        self.state.tray_now = 255
        self._stamp_raw_data()
        self._emit(previous)
        self._has_sample = True
        if self.on_state_change:
            self.on_state_change(self.state)

    def _publish(self) -> None:
        """Push-only news (lid, alarm): refresh raw data and tell the app."""
        if not self._has_sample:
            return
        self._last_message_time = time.monotonic()
        self._stamp_raw_data()
        if self.on_state_change:
            self.on_state_change(self.state)

    def _stamp_raw_data(self) -> None:
        elapsed = (time.monotonic() - self._job_started_at) if self._job_started_at is not None else None
        self.state.raw_data = {
            "provider": PROVIDER,
            "xtool_mode": self._mode,
            "xtool_task_id": self._task_id,
            # The job id the archive matches on across a restart (main.on_print_start).
            "subtask_id": self._task_id,
            "laser_head": self._laser_head,
            "lid_open": self._lid_open,
            "alarm": self._alarm,
            "statistics": dict(self._statistics),
            "pairing_required": self.pairing_required,
            "print_duration": elapsed,
            "job_started_at": (
                datetime.fromtimestamp(self._job_started_wall, timezone.utc).isoformat()
                if self._job_started_wall is not None
                else None
            ),
            "estimated_time": None,
            "ams": [],
            "vt_tray": [],
        }

    def _payload(self) -> dict[str, Any]:
        return {
            # What main.on_print_complete finds the job's open run by after a restart.
            "subtask_id": self._task_id,
            "filename": self.state.gcode_file,
            "subtask_name": self.state.subtask_name,
            "remaining_time": None,
            "raw_data": self.state.raw_data,
            "ams_mapping": None,
            "timelapse_was_active": False,
            "hms_errors": [],
            "last_progress": self.state.progress,
            "last_layer_num": 0,
        }

    def _emit(self, previous: str | None) -> None:
        active_now = self.state.state in _ACTIVE
        active_before = previous in _ACTIVE
        if previous is None:
            if active_now:
                # First sample after (re)connect: the job was already running.
                self._job_started_at = time.monotonic()
                if self.on_print_running_observed:
                    self.on_print_running_observed(self._payload())
        elif not active_before and active_now:
            self._job_started_at = time.monotonic()
            self._last_job_seconds_at_start = self._last_job_seconds
            self._cancel_seen = False
            logger.info("[%s] JOB START detected - %s", self.serial_number, self.state.gcode_file)
            if self.on_print_start:
                self.on_print_start(self._payload())
            if self.on_print_progress:
                self.on_print_progress(0)
        elif active_before and not active_now:
            if self.state.state == "FINISH" or (self._last_action == "finish" and not self._cancel_seen):
                status = "completed"
            elif self.state.state == "FAILED":
                status = "failed"
            else:
                # Someone pressed cancel, on the laser or here: not the machine failing.
                status = "aborted"
            payload = self._payload()
            payload["status"] = status
            started = self._job_started_at
            self._job_started_at = None
            self._cancel_seen = False
            if started is not None:
                payload["actual_time_seconds"] = max(1, int(time.monotonic() - started))
            if status == "completed":
                payload["last_progress"] = 100.0
                if self.on_print_progress:
                    self.on_print_progress(100)
            self._spawn(self._complete(payload))

    async def _complete(self, payload: dict[str, Any]) -> None:
        """Report a finished job, with the device's own time for it when it has one.

        The device counts no time while a job runs; once it is done the
        statistics' ``singleTime`` is that job's seconds. Asked once, right
        away: a value that differs from the one before the job is this job's.
        """
        conn = self._conn
        before = self._last_job_seconds_at_start
        if payload.get("status") == "completed" and conn is not None and conn.ready:
            stats = await self._read_statistics(conn)
            single = _to_int(stats.get("singleTime"))
            if single and single != before:
                payload["actual_time_seconds"] = single
        logger.info("[%s] JOB %s - %s", self.serial_number, str(payload["status"]).upper(), payload["filename"])
        if self.on_print_complete:
            self.on_print_complete(payload)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    def _mark_unreachable(self, reason: str) -> None:
        was_connected = self.state.connected
        self.state.connected = False
        self.last_connect_error = reason
        self._stamp_raw_data()
        if was_connected or reason.startswith("pairing required"):
            logger.warning("[%s] xTool unreachable: %s", self.serial_number, reason)
            if self.on_state_change:
                self.on_state_change(self.state)

    # BambuMQTTClient parity — printer_manager calls these on every status read.
    @property
    def is_stale(self) -> bool:
        return self._last_message_time > 0 and (time.monotonic() - self._last_message_time) > self.STALE_AFTER_SECONDS

    def check_staleness(self) -> bool:
        return self.state.connected

    def mark_power_off(self) -> bool:
        if not self.state.connected:
            return False
        self.state.connected = False
        self.state.state = "unknown"
        return True

    def force_reconnect_stale_session(self, reason: str) -> None:
        logger.info("[%s] reconnect requested (%s)", self.serial_number, reason)
        loop, conn = self._loop, self._conn
        if loop is not None and conn is not None:
            asyncio.run_coroutine_threadsafe(conn.close(f"reconnect: {reason}"), loop)

    def request_status_update(self) -> bool:
        """The connection reports on its own; a sync is asked for on the next poll."""
        return self.state.connected

    # ------------------------------------------------------------ commands

    def _command(self, description: str, action: str, fallback: str | None = None) -> bool:
        loop, conn = self._loop, self._conn
        if loop is None or conn is None or not conn.ready:
            logger.info("[%s] xTool %s ignored: not connected", self.serial_number, description)
            return False

        async def _send() -> None:
            try:
                await conn.request(PATH_CONTROL, "POST", params={"action": action})
            except XtoolRequestError:
                if fallback is None:
                    raise
                await conn.request(PATH_CONTROL, "POST", params={"action": fallback})

        try:
            asyncio.run_coroutine_threadsafe(_send(), loop).result(COMMAND_TIMEOUT + 2)
        except Exception as exc:  # noqa: BLE001 - any failure means "command not delivered"
            logger.warning("[%s] xTool %s failed: %s", self.serial_number, description, exc)
            self._record_log("error", f"{description}: {exc}")
            return False
        self._record_log("sent", description)
        return True

    def stop_print(self) -> bool:
        if self.state.state not in _ACTIVE:
            return False
        return self._command("job cancel", "CANCEL")

    def pause_print(self) -> bool:
        if self.state.state != "RUNNING":
            return False
        return self._command("job pause", "PAUSE")

    def resume_print(self) -> bool:
        if self.state.state != "PAUSE":
            return False
        # Studio's resumePrint sends RESUME; the HA integration resumes with
        # START, which older firmware may need. Try RESUME first.
        return self._command("job resume", "RESUME", fallback="START")

    # -------------------------------------------------------------- camera

    def snapshot(self, camera: str = "far") -> bytes:
        """A still from one of the laser's cameras (``far``, ``near`` or ``side``), as JPEG.

        Blocks until the picture is here: call it from a worker thread. Raises
        ``ConnectionError`` when there is no connection to ask over, or while
        someone else pairs (a request then would end that pairing).
        """
        loop, conn = self._loop, self._conn
        if loop is None or conn is None or not conn.ready:
            raise ConnectionError("the laser is not connected")
        if self.quiet:
            raise ConnectionError("someone is pairing with the laser; try again in a minute")
        future = asyncio.run_coroutine_threadsafe(self._snapshot(conn, camera), loop)
        return future.result(SNAPSHOT_TIMEOUT * 2 + 5)

    async def _snapshot(self, conn: XtoolConnection, camera: str) -> bytes:
        reply = _as_dict(
            await conn.request(PATH_CAMERA_SNAP, "POST", params={"name": camera}, timeout=SNAPSHOT_TIMEOUT)
        )
        filename = reply.get("filename")
        if not isinstance(filename, str) or not filename:
            raise XtoolFileError(f"the laser named no picture for its {camera} camera ({reply})")
        return await conn.download_file(filename, timeout=SNAPSHOT_TIMEOUT)

    def start_print(self, filename: str, plate_id: int = 1, **_options: Any) -> bool:  # noqa: ARG002
        """Not offered: jobs come from xTool Studio."""
        logger.info("[%s] start_print refused: xTool dispatch is not implemented", self.serial_number)
        return False

    def upload_file(self, local_path: Path, remote_name: str, *, progress_callback: Any = None) -> bool:  # noqa: ARG002
        return False

    def send_command(self, command: dict) -> None:  # noqa: ARG002
        logger.debug("[%s] raw MQTT command ignored on an xTool laser", self.serial_number)

    def publish_raw(self, topic: str, payload: Any, qos: int = 1) -> bool:  # noqa: ARG002
        return False

    def register_raw_message_handler(self, handler: Any) -> None:  # noqa: ARG002
        return None

    def unregister_raw_message_handler(self, handler: Any) -> None:  # noqa: ARG002
        return None

    def list_files(self, path: str = "/") -> list[dict[str, Any]]:  # noqa: ARG002
        return []

    def delete_file(self, remote_name: str) -> bool:  # noqa: ARG002
        return False

    def get_storage_info(self) -> dict[str, Any]:
        return {"used_bytes": None, "free_bytes": None}

    # ------------------------------------------------------------- logging

    def _record_log(self, direction: str, text: str) -> None:
        if not self._logging_enabled:
            return
        self._logs.append(
            MQTTLogEntry(
                timestamp=datetime.now(timezone.utc).isoformat(),
                topic="xtool",
                direction="out" if direction == "sent" else "in",
                payload={"result": direction, "text": text},
            )
        )
        del self._logs[:-500]

    def enable_logging(self, enabled: bool = True) -> None:
        self._logging_enabled = enabled

    def get_logs(self) -> list:
        return list(self._logs)

    def clear_logs(self) -> None:
        self._logs.clear()

    @property
    def logging_enabled(self) -> bool:
        return self._logging_enabled

    @property
    def report_messages_since_connect(self) -> int:
        return self._report_messages_since_connect

    def __getattr__(self, name: str):
        """Everything a laser has no answer for fails soft, as on PrusaLink."""
        if name.startswith("_"):
            raise AttributeError(name)

        def _unsupported(*args: Any, **kwargs: Any) -> bool:  # noqa: ARG001
            logger.debug("[%s] %s() is not available on an xTool laser", self.serial_number, name)
            return False

        return _unsupported


async def pair_xtool(address: str, timeout: float = 60.0, port: int = PORT) -> dict[str, Any]:
    """Pair with the laser for the add-printer dialog: wait for its button.

    Returns ``success`` and a ``message``; on success also the ``token`` to
    store and what the device says about itself.
    """
    host = host_from_address(address)
    if not host:
        return {"success": False, "message": "Enter the laser's IP address"}
    conn = XtoolConnection(host, port=port)
    try:
        await conn.open(pair_timeout=timeout)
        try:
            info = _as_dict(await conn.request(PATH_MACHINE_INFO, "GET"))
        except (TimeoutError, XtoolRequestError):
            info = {}
    except XtoolPairingFailed as exc:
        if exc.reason == "blocked":
            message = (
                "The laser refused to pair because another client asked it something meanwhile. "
                "Disable the xTool integration in Home Assistant for a minute and try again"
            )
        else:
            message = "Nobody pressed the button on the laser in time"
        return {"success": False, "message": message}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "message": f"Could not reach the laser at {host}: {exc}"}
    finally:
        await conn.close("pairing done")
    firmware = info.get("firmware")
    version = firmware.get("package_version") or firmware.get("version") if isinstance(firmware, dict) else firmware
    return {
        "success": True,
        "message": "Paired with the laser",
        "token": conn.token,
        "serial": info.get("sn"),
        "name": info.get("deviceName"),
        "firmware_version": version,
    }
