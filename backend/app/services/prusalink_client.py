"""Prusa printers over PrusaLink, shaped like ``BambuMQTTClient``.

Third provider, after Bambu (MQTT) and Klipper (Moonraker). Same idea as
``MoonrakerClient``: every consumer reads a ``PrinterState`` off
``client.state`` and calls a handful of methods, so a Prusa is just a client
whose ``state`` is filled from PrusaLink's HTTP API.

This is the *watching* half only. What PrusaLink offers and this client uses:
connection, print state, progress, remaining time, nozzle and bed
temperatures, the name of the file being printed, pause / resume / stop, and
fetching that file back so the archive gets its print time and filament.

What PrusaLink has no endpoint for, answered with ``False`` instead of
raising: sending G-code, setting temperatures or fans, homing and jogging,
the chamber light, layers, AMS, and everything else Bambu-only. That
includes the tools of a toolchanger (a Core One with an INDX): PrusaLink
reports one nozzle and no tool list, so the number of tools is the printer's
``nozzle_count`` and each tool is a slot a spool is assigned to by hand. Uploading
and starting a print *does* exist on PrusaLink and is deliberately not here
yet — ``start_print`` and ``upload_file`` return ``False`` and the scheduler
refuses the printer before it gets that far.

Written against the PrusaLink v1 API as the Buddy firmware (MK4, XL, Core
One) serves it: ``/api/version``, ``/api/v1/info``, ``/api/v1/status`` and
``/api/v1/job``, authenticated with an ``X-Api-Key`` header.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from backend.app.services.bambu_mqtt import MQTTLogEntry, PrinterState
from backend.app.services.slot_filament_weight import FilamentWeight

logger = logging.getLogger(__name__)

PROVIDER = "prusalink"

# Ceiling on the print file fetched back for the archive. Same reasoning as
# the Moonraker cap: the printer decides the size, this process buffers it.
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024


class PrusaLinkDownloadTooLarge(RuntimeError):
    """The file on the printer is larger than this install is willing to buffer."""


# PrusaLink printer.state -> the Bambu gcode_state vocabulary the rest of the
# app is written against. BUSY and ATTENTION are not here on purpose: what
# they mean depends on whether a job is running, see ``map_prusalink_state``.
_STATE_MAP = {
    "PRINTING": "RUNNING",
    "PAUSED": "PAUSE",
    "FINISHED": "FINISH",
    "STOPPED": "FAILED",
    "ERROR": "FAILED",
    "IDLE": "IDLE",
    "READY": "IDLE",
}


def map_prusalink_state(raw_state: Any, has_job: bool = False) -> str:
    """Translate PrusaLink's printer state.

    ``BUSY`` is the printer doing something on its own — homing, heating,
    calibrating before the first layer — and ``ATTENTION`` is it waiting for
    someone, most often a filament runout. With a job on the printer those are
    a print that is running and a print that is paused; without one they are a
    machine that is merely not printing.
    """
    state = str(raw_state or "").upper()
    if state == "BUSY":
        return "RUNNING" if has_job else "IDLE"
    if state == "ATTENTION":
        return "PAUSE" if has_job else "IDLE"
    return _STATE_MAP.get(state, "unknown")


_EMPTY_EXTERNAL_TRAY: dict[str, Any] = {
    "id": 254,
    "tray_type": "",
    "tray_sub_brands": "",
    "tray_color": "",
    "tray_info_idx": "",
    "tray_id_name": "",
    "remain": -1,
    "tag_uid": "",
    "tray_uuid": "",
    "nozzle_temp_min": None,
    "nozzle_temp_max": None,
    "state": 10,
}

# A toolchanger's tools are reported as AMS units of four trays, as a Happy
# Hare MMU's gates are on a Klipper printer, so the global tray id is the tool
# number and the usage tracker books tool N to the spool in slot N.
_TOOLS_PER_UNIT = 4


def _empty_tool_tray(tool: int) -> dict[str, Any]:
    return dict(_EMPTY_EXTERNAL_TRAY, id=tool % _TOOLS_PER_UNIT, state=9, exists=False)


def _as_dict(value: Any) -> dict[str, Any]:
    """A JSON object from the printer, or an empty one when it sent anything else."""
    return value if isinstance(value, dict) else {}


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _declared_length(header: str | None) -> int | None:
    if header is None:
        return None
    try:
        return int(header)
    except ValueError:
        return None


def normalize_base_url(base_url: str) -> str:
    if "://" not in base_url:
        base_url = f"http://{base_url}"
    return base_url.rstrip("/")


class PrusaLinkClient:
    """PrusaLink-backed printer client with the ``BambuMQTTClient`` surface."""

    STALE_AFTER_SECONDS = 30.0

    def __init__(
        self,
        base_url: str,
        auth_token: str | None = None,
        *,
        serial_number: str = "",
        model: str | None = None,
        on_state_change: Callable[[PrinterState], None] | None = None,
        on_print_start: Callable[[dict], None] | None = None,
        on_print_complete: Callable[[dict], None] | None = None,
        on_layer_change: Callable[[int], None] | None = None,  # noqa: ARG002 - PrusaLink reports no layers
        on_print_progress: Callable[[int], None] | None = None,
        on_bed_temp_update: Callable[[float], None] | None = None,
        on_print_running_observed: Callable[[dict], None] | None = None,
        poll_interval: float = 3.0,
        timeout: float = 5.0,
        tool_count: int = 1,
        **_ignored_bambu_callbacks: Any,
    ) -> None:
        if not base_url:
            raise ValueError("PrusaLink base URL is required for Prusa printers")
        # How many tools the printer has (a Core One with an INDX: 4 or 8).
        # PrusaLink does not say, so it comes from the printer's settings.
        self.tool_count = max(1, int(tool_count or 1))
        self.base_url = normalize_base_url(base_url)
        self.auth_token = auth_token or None
        self.serial_number = serial_number
        self.model = model
        self.ip_address = urlparse(self.base_url).hostname or ""
        self.access_code = "-"
        self.poll_interval = poll_interval
        self.timeout = timeout

        self.on_state_change = on_state_change
        self.on_print_start = on_print_start
        self.on_print_complete = on_print_complete
        self.on_print_progress = on_print_progress
        self.on_bed_temp_update = on_bed_temp_update
        self.on_print_running_observed = on_print_running_observed

        self.state = PrinterState()
        self.last_connect_error: str | None = None
        self._last_message_time: float = 0.0
        # A real count, not a fall-through to __getattr__: the connection
        # diagnostic compares this to an integer (see MoonrakerClient).
        self._report_messages_since_connect: int = 0
        self._drying_targets: dict[int, dict] = {}  # read by printer_manager.get_drying_targets
        self._logs: list[MQTTLogEntry] = []
        self._logging_enabled = False

        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._has_sample = False
        self._last_state: str | None = None
        self._last_raw_state: str | None = None
        self._last_percent: int = -1
        self._last_bed_temp: float | None = None
        self._print_started_at: float | None = None
        self._last_progress = 0.0
        # The job on the printer. PrusaLink addresses pause/resume/stop by job
        # id, and describes the file once per job rather than on every status.
        self._job_id: int | None = None
        self._job_file_for: int | None = None
        self._job_file: dict[str, Any] = {}
        # Download path of the file last seen printing. Kept after the job is
        # gone so the archive can still fetch it at the end of a short print.
        self._last_download_ref: str | None = None
        # Same for the job's preview image, which stands in for a camera (F2).
        self._last_thumbnail_ref: str | None = None
        # The one "external" slot (virtual tray 254), as on a Klipper printer:
        # filled when a spool is assigned in the inventory.
        self._external_tray: dict[str, Any] = dict(_EMPTY_EXTERNAL_TRAY)
        # One slot per tool on a toolchanger, filled the same way. Empty on a
        # single-tool printer, which keeps the external slot instead.
        self._tool_trays: list[dict[str, Any]] = (
            [_empty_tool_tray(tool) for tool in range(self.tool_count)] if self.tool_count > 1 else []
        )

    @property
    def multi_tool(self) -> bool:
        """Whether this printer has a slot per tool instead of one external slot."""
        return self.tool_count > 1

    # ------------------------------------------------------------------ HTTP

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.auth_token:
            headers["X-Api-Key"] = self.auth_token
        return headers

    def _request(self, method: str, path: str, timeout: float | None = None) -> Any:
        """One PrusaLink call. Returns parsed JSON, or None for an empty answer.

        PrusaLink answers 204 with no body both for "done" (pause, stop) and
        for "nothing there" (``/api/v1/job`` on an idle printer), so an empty
        body is a normal result here, not an error.
        """
        response = httpx.request(
            method,
            f"{self.base_url}/{path.lstrip('/')}",
            headers=self._headers(),
            timeout=timeout or self.timeout,
        )
        response.raise_for_status()
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    def _get(self, path: str, timeout: float | None = None) -> dict[str, Any]:
        data = self._request("GET", path, timeout)
        return data if isinstance(data, dict) else {}

    def _safe_call(self, description: str, fn: Callable[[], Any]) -> bool:
        try:
            fn()
            self._record_log("sent", description)
            return True
        except Exception as exc:  # noqa: BLE001 - any transport error means "command not delivered"
            logger.warning("[%s] PrusaLink %s failed: %s", self.serial_number, description, exc)
            self._record_log("error", f"{description}: {exc}")
            return False

    # ---------------------------------------------------------- lifecycle

    def connect(self, loop: Any = None) -> None:  # noqa: ARG002 - signature parity with BambuMQTTClient
        """Probe PrusaLink once, then start the poll thread."""
        self._stop.clear()
        self._report_messages_since_connect = 0
        try:
            version = self._get("api/version")
            self.state.firmware_version = str(version.get("firmware") or version.get("server") or "") or None
            self.state.connected = True
            self.last_connect_error = None
            self.request_status_update()
        except Exception as exc:  # noqa: BLE001
            self.last_connect_error = _describe_error(exc)
            self.state.connected = False
            self._stamp_raw_data()
            logger.warning("[%s] PrusaLink connect failed: %s", self.serial_number, self.last_connect_error)
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._poll_loop, name=f"prusalink-{self.serial_number or self.ip_address}", daemon=True
            )
            self._thread.start()

    def disconnect(self, timeout: float = 0) -> None:
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive() and timeout > 0:
            thread.join(timeout)
        self._thread = None
        self.state.connected = False

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.request_status_update()
            except Exception as exc:  # noqa: BLE001 - keep polling through transient errors
                self._mark_unreachable(_describe_error(exc))
            self._stop.wait(self.poll_interval)

    def _stamp_raw_data(self) -> None:
        raw = dict(self.state.raw_data or {})
        raw["provider"] = PROVIDER
        self.state.raw_data = raw

    def _mark_unreachable(self, reason: str) -> None:
        was_connected = self.state.connected
        self.state.connected = False
        self.last_connect_error = reason
        self._stamp_raw_data()
        if was_connected:
            logger.warning("[%s] PrusaLink unreachable: %s", self.serial_number, reason)
            if self.on_state_change:
                self.on_state_change(self.state)

    # BambuMQTTClient parity — printer_manager calls these on every status read.
    @property
    def is_stale(self) -> bool:
        return self._last_message_time > 0 and (time.monotonic() - self._last_message_time) > self.STALE_AFTER_SECONDS

    def check_staleness(self) -> bool:
        if self.state.connected and self.is_stale:
            self._mark_unreachable("no successful poll for %.0fs" % (time.monotonic() - self._last_message_time))
        return self.state.connected

    def mark_power_off(self) -> bool:
        if not self.state.connected:
            return False
        self.state.connected = False
        self.state.state = "unknown"
        return True

    def force_reconnect_stale_session(self, reason: str) -> None:
        logger.info("[%s] reconnect requested (%s); next poll re-probes", self.serial_number, reason)

    # ------------------------------------------------------------- status

    def request_status_update(self) -> bool:
        """Poll PrusaLink once and update ``state``; fires the same callbacks as MQTT reports."""
        with self._lock:
            status = self._get("api/v1/status")
            job = _as_dict(status.get("job"))
            job_id = job.get("id")
            if isinstance(job_id, int) and job_id != self._job_file_for:
                self._load_job_file(job_id)
            return self._apply_status(status)

    def _load_job_file(self, job_id: int) -> None:
        """Ask once per job which file it is printing.

        ``/api/v1/status`` carries the job's id and progress but not its file;
        that is on ``/api/v1/job``, and it does not change while the job runs.
        A failure is not remembered, so the next poll simply asks again.
        """
        try:
            detail = self._get("api/v1/job")
        except Exception:  # noqa: BLE001 - the name is a nicety; status still applies
            return
        file_info = _as_dict(detail.get("file"))
        if not file_info:
            return
        self._job_file_for = job_id
        self._job_file = file_info
        refs = _as_dict(file_info.get("refs"))
        download = str(refs.get("download") or "").strip()
        if not download:
            # Older answers carry no refs; the file lives at <path>/<name>.
            folder = str(file_info.get("path") or "").strip("/")
            name = str(file_info.get("name") or "").strip("/")
            download = f"/{folder}/{name}" if folder and name else ""
        self._last_download_ref = download or None
        thumbnail = str(refs.get("thumbnail") or refs.get("icon") or "").strip()
        self._last_thumbnail_ref = thumbnail or None

    def _apply_status(self, status: dict[str, Any]) -> bool:
        """Turn a status answer into ``state`` and callbacks. Caller holds the lock."""
        previous_state = self._last_state if self._has_sample else None

        printer = _as_dict(status.get("printer"))
        job = _as_dict(status.get("job"))
        job_id = job.get("id") if isinstance(job.get("id"), int) else None

        self.state.connected = True
        self.last_connect_error = None
        self._last_message_time = time.monotonic()
        self._report_messages_since_connect += 1

        raw_state = str(printer.get("state") or "").upper()
        self._last_raw_state = raw_state
        self.state.state = map_prusalink_state(raw_state, has_job=job_id is not None)
        active = self.state.state in ("RUNNING", "PAUSE")
        if job_id is not None:
            self._job_id = job_id
        elif not active:
            self._job_id = None

        name = None
        if job_id is not None and self._job_file_for == job_id:
            # display_name is the name the user gave the file; `name` is the
            # 8.3 short name the printer's filesystem stores it under.
            name = str(self._job_file.get("display_name") or self._job_file.get("name") or "") or None
        if name:
            self.state.gcode_file = name
            self.state.current_print = name
            self.state.subtask_name = name
        elif self.state.state == "IDLE":
            self.state.gcode_file = None
            self.state.current_print = None
            self.state.subtask_name = None

        # PrusaLink reports neither the current layer nor the layer count.
        self.state.layer_num = 0
        self.state.total_layers = 0

        elapsed = _f(job.get("time_printing"))
        remaining = _f(job.get("time_remaining"))
        if self.state.state == "FINISH":
            self.state.progress = 100.0
            self.state.remaining_time = 0
        elif not active:
            self.state.progress = 0.0
            self.state.remaining_time = 0
        else:
            self.state.progress = round(max(0.0, min(_f(job.get("progress")), 100.0)), 1)
            self.state.remaining_time = int(max(remaining, 0.0) // 60)

        self.state.temperatures = {
            "nozzle": _f(printer.get("temp_nozzle")),
            "nozzle_target": _f(printer.get("target_nozzle")),
            "bed": _f(printer.get("temp_bed")),
            "bed_target": _f(printer.get("target_bed")),
        }
        # fan_print is an RPM reading, not a duty cycle; there is no honest
        # percentage to put on the card.
        self.state.cooling_fan_speed = None

        # One spool, reported like a Bambu's external holder (virtual tray 254)
        # so the card shows an "External" slot and the usage tracker books to it.
        # A toolchanger has a slot per tool instead, and PrusaLink does not say
        # which tool is printing, so no slot is marked as the one in use.
        self.state.tray_now = 254 if active and not self.multi_tool else 255
        self.state.raw_data = {
            "provider": PROVIDER,
            "prusalink": status,
            "prusalink_state": raw_state or None,
            "print_duration": elapsed,
            "estimated_time": (elapsed + remaining) if active and (elapsed or remaining) else None,
            "ams": self._tool_units(),
            "vt_tray": self._external_slots(),
        }

        self._emit(previous_state)
        self._last_state = self.state.state
        self._has_sample = True
        return True

    def _lifecycle_payload(self) -> dict[str, Any]:
        return {
            "filename": self.state.gcode_file,
            "subtask_name": self.state.subtask_name,
            "remaining_time": self.state.remaining_time * 60 if self.state.remaining_time > 0 else None,
            "raw_data": self.state.raw_data,
            "ams_mapping": None,
            "timelapse_was_active": False,
            "hms_errors": [],
            "last_progress": self._last_progress,
            "last_layer_num": 0,
        }

    def _emit(self, previous_state: str | None) -> None:
        active_now = self.state.state in ("RUNNING", "PAUSE")
        active_before = previous_state in ("RUNNING", "PAUSE")

        if previous_state is None:
            # First sample after (re)connect: a print already running is the
            # restart-recovery case, never a synthetic start.
            if active_now and self.on_print_running_observed:
                self.on_print_running_observed(self._lifecycle_payload())
                self._print_started_at = time.monotonic()
        elif not active_before and active_now:
            self._print_started_at = time.monotonic()
            self._last_progress = 0.0
            if self.on_print_start:
                logger.info("[%s] PRINT START detected - file: %s", self.serial_number, self.state.gcode_file)
                self.on_print_start(self._lifecycle_payload())
        elif active_before and not active_now:
            payload = self._lifecycle_payload()
            if self.state.state == "FINISH":
                payload["status"] = "completed"
            elif self._last_raw_state == "ERROR":
                payload["status"] = "failed"
            else:
                # STOPPED is someone pressing stop, on the printer or here; so
                # is a job that is simply gone on the next poll. Neither is the
                # printer failing, and the failure rate should not count them.
                payload["status"] = "aborted"
            if self._print_started_at is not None:
                payload["actual_time_seconds"] = max(1, int(time.monotonic() - self._print_started_at))
                self._print_started_at = None
            if self.on_print_complete:
                logger.info(
                    "[%s] PRINT %s - file: %s", self.serial_number, payload["status"].upper(), payload["filename"]
                )
                self.on_print_complete(payload)

        if active_now:
            self._last_progress = self.state.progress
            percent = int(self.state.progress)
            if percent != self._last_percent and self.on_print_progress:
                self.on_print_progress(percent)
            self._last_percent = percent
        else:
            self._last_percent = -1

        bed = self.state.temperatures.get("bed")
        if isinstance(bed, (int, float)) and bed != self._last_bed_temp:
            self._last_bed_temp = float(bed)
            if self.on_bed_temp_update:
                self.on_bed_temp_update(float(bed))

        if self.on_state_change:
            self.on_state_change(self.state)

    # ------------------------------------------------------------ commands

    def _job_call(self, description: str, method: str, suffix: str = "") -> bool:
        job_id = self._job_id
        if job_id is None:
            logger.info("[%s] PrusaLink %s ignored: no job on the printer", self.serial_number, description)
            return False
        return self._safe_call(
            description, lambda: self._request(method, f"api/v1/job/{int(job_id)}{suffix}", timeout=30.0)
        )

    def stop_print(self) -> bool:
        return self._job_call("print stop", "DELETE")

    def pause_print(self) -> bool:
        return self._job_call("print pause", "PUT", "/pause")

    def resume_print(self) -> bool:
        return self._job_call("print resume", "PUT", "/resume")

    def start_print(self, filename: str, plate_id: int = 1, **_options: Any) -> bool:  # noqa: ARG002
        """Not offered yet: this provider watches, it does not dispatch."""
        logger.info("[%s] start_print refused: PrusaLink dispatch is not implemented", self.serial_number)
        return False

    def upload_file(self, local_path: Path, remote_name: str, *, progress_callback: Any = None) -> bool:  # noqa: ARG002
        return False

    def send_command(self, command: dict) -> None:  # noqa: ARG002 - raw MQTT has no PrusaLink equivalent
        logger.debug("[%s] raw MQTT command ignored on a PrusaLink printer", self.serial_number)

    def publish_raw(self, topic: str, payload: Any, qos: int = 1) -> bool:  # noqa: ARG002
        return False

    def register_raw_message_handler(self, handler: Any) -> None:  # noqa: ARG002
        return None

    def unregister_raw_message_handler(self, handler: Any) -> None:  # noqa: ARG002
        return None

    # --------------------------------------------------------- spool slots

    def _tool_index(self, ams_id: int, tray_id: int) -> int | None:
        """AMS unit/tray -> tool number, or None when that slot is not a tool."""
        if not self.multi_tool or int(ams_id) == 255:
            return None
        if not 0 <= int(tray_id) < _TOOLS_PER_UNIT:
            return None
        tool = int(ams_id) * _TOOLS_PER_UNIT + int(tray_id)
        return tool if 0 <= tool < self.tool_count else None

    def _tool_units(self) -> list[dict[str, Any]]:
        """The tool slots as AMS units of four, for the card and the tracker."""
        units: list[dict[str, Any]] = []
        for first in range(0, len(self._tool_trays), _TOOLS_PER_UNIT):
            unit = first // _TOOLS_PER_UNIT
            units.append(
                {
                    "id": unit,
                    "humidity": None,
                    "temp": None,
                    "is_ams_ht": False,
                    "tray": [dict(tray) for tray in self._tool_trays[first : first + _TOOLS_PER_UNIT]],
                    "serial_number": f"TOOLS-{self.serial_number}-{unit}",
                    "sw_ver": "",
                    "dry_time": 0,
                    "dry_status": 0,
                    "dry_sub_status": 0,
                }
            )
        return units

    def _external_slots(self) -> list[dict[str, Any]]:
        """The external slot; a toolchanger has none, every spool feeds a tool."""
        return [] if self.multi_tool else [dict(self._external_tray)]

    def ams_set_filament_setting(
        self,
        ams_id: int,
        tray_id: int,
        tray_info_idx: str,
        tray_type: str,
        tray_sub_brands: str,
        tray_color: str,
        nozzle_temp_min: int,
        nozzle_temp_max: int,
        setting_id: str = "",  # noqa: ARG002
        # Bambu-only (multi-colour cols, set_filament_weight): taken, not used.
        tray_colors: list[str] | None = None,  # noqa: ARG002
        tray_ctype: int | None = None,  # noqa: ARG002
        then_weight: FilamentWeight | None = None,  # noqa: ARG002
    ) -> bool:
        """Record what is loaded on a slot: the external one, or a tool's.

        The printer has nowhere to store this, so it lives on the client and is
        reported back in ``vt_tray`` (external slot, AMS 255 / tray 0) or
        ``ams`` (a toolchanger's tools) — the same arrangement as a Klipper
        printer without an MMU.
        """
        loaded = {
            "tray_info_idx": tray_info_idx or "",
            "tray_type": tray_type or "",
            "tray_sub_brands": tray_sub_brands or "",
            "tray_color": (tray_color or "").lstrip("#").upper(),
            "nozzle_temp_min": nozzle_temp_min,
            "nozzle_temp_max": nozzle_temp_max,
        }
        tool = self._tool_index(ams_id, tray_id)
        if tool is not None:
            # 10 = filament present. Never 11 (in the hotend): PrusaLink does
            # not say which tool is the one printing.
            self._tool_trays[tool].update(loaded, state=10 if tray_type else 9, exists=bool(tray_type))
            return self._publish_slots()
        if self.multi_tool or int(ams_id) != 255 or int(tray_id) != 0:
            return False
        self._external_tray.update(loaded, state=11 if tray_type else 10)
        return self._publish_slots()

    def reset_ams_slot(self, ams_id: int, tray_id: int) -> bool:
        tool = self._tool_index(ams_id, tray_id)
        if tool is not None:
            self._tool_trays[tool] = _empty_tool_tray(tool)
            return self._publish_slots()
        if self.multi_tool or int(ams_id) != 255 or int(tray_id) != 0:
            return False
        self._external_tray = dict(_EMPTY_EXTERNAL_TRAY)
        return self._publish_slots()

    def _publish_slots(self) -> bool:
        raw = dict(self.state.raw_data or {})
        raw["ams"] = self._tool_units()
        raw["vt_tray"] = self._external_slots()
        self.state.raw_data = raw
        if self.on_state_change:
            self.on_state_change(self.state)
        return True

    # --------------------------------------------------------------- files

    @property
    def last_download_ref(self) -> str | None:
        """Where on the printer the file last seen printing can be fetched."""
        return self._last_download_ref

    @property
    def last_thumbnail_ref(self) -> str | None:
        """Where the preview image of the file last seen printing can be fetched."""
        return self._last_thumbnail_ref

    def download_file(self, remote_name: str, max_bytes: int = MAX_DOWNLOAD_BYTES) -> bytes:
        """Fetch a print file off the printer, refusing an unreasonable one.

        ``remote_name`` is a path as PrusaLink hands it out in a job's
        ``refs.download`` (``/usb/BENCHY~1.BGC``). Streamed and counted rather
        than taken whole, for the reason given on the Moonraker client.
        """
        path = "/" + remote_name.lstrip("/")
        url = f"{self.base_url}{quote(path, safe='/~')}"
        headers = {k: v for k, v in self._headers().items() if k != "Accept"}
        chunks: list[bytes] = []
        total = 0
        with httpx.stream("GET", url, headers=headers, timeout=max(self.timeout, 300.0)) as response:
            response.raise_for_status()
            declared = _declared_length(response.headers.get("content-length"))
            if declared is not None and declared > max_bytes:
                raise PrusaLinkDownloadTooLarge(f"{path} is {declared} bytes, over the {max_bytes} limit")
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise PrusaLinkDownloadTooLarge(f"{path} exceeded the {max_bytes} byte limit")
                chunks.append(chunk)
        return b"".join(chunks)

    def list_files(self, path: str = "/") -> list[dict[str, Any]]:  # noqa: ARG002 - no file manager yet
        return []

    def delete_file(self, remote_name: str) -> bool:  # noqa: ARG002 - no file manager yet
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
                topic="prusalink",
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

    # ------------------------------------------------- unsupported fallbacks

    @property
    def report_messages_since_connect(self) -> int:
        """Status answers applied since the last ``connect()`` (BambuMQTTClient parity)."""
        return self._report_messages_since_connect

    def __getattr__(self, name: str):
        """Everything PrusaLink has no endpoint for fails soft.

        G-code, temperature and fan targets, homing, the light, AMS,
        calibration: a route that was never taught about this provider gets
        ``False`` and shows "unsupported" instead of a 500. Private names raise
        as usual so genuine bugs stay visible.
        """
        if name.startswith("_"):
            raise AttributeError(name)

        def _unsupported(*args: Any, **kwargs: Any) -> bool:  # noqa: ARG001
            logger.debug("[%s] %s() is not available on a PrusaLink printer", self.serial_number, name)
            return False

        return _unsupported


def _describe_error(exc: Exception) -> str:
    """A connection failure in words someone can act on."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in (401, 403):
            return f"PrusaLink rejected the API key (HTTP {code})"
        return f"PrusaLink answered HTTP {code}"
    return str(exc)


def probe_prusalink(base_url: str, auth_token: str | None = None, timeout: float = 5.0) -> dict[str, Any]:
    """One-shot connection test used by the add-printer dialog.

    Same shape as ``probe_moonraker``: ``success`` plus a ``message``, and on
    success what the printer says about itself.
    """
    client = PrusaLinkClient(base_url, auth_token, timeout=timeout)
    try:
        version = client._get("api/version")
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code in (401, 403):
            message = f"PrusaLink rejected the request ({code}): check the API key from the printer's network settings"
        else:
            message = f"PrusaLink answered HTTP {code}"
        return {"success": False, "message": message}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "message": f"Could not reach PrusaLink at {client.base_url}: {exc}"}

    try:
        info = client._get("api/v1/info")
    except Exception:  # noqa: BLE001 - optional; the version answer already proved the connection
        info = {}

    return {
        "success": True,
        "message": "Connected to PrusaLink",
        "hostname": info.get("hostname") or version.get("hostname"),
        "serial": info.get("serial"),
        "firmware_version": version.get("firmware") or version.get("server"),
        "nozzle_diameter": info.get("nozzle_diameter") or version.get("nozzle_diameter"),
        "webcams": [],
    }
