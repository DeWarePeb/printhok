"""PrusaLinkClient: state mapping, lifecycle callbacks, commands and schema identity."""

from unittest.mock import MagicMock, patch

import httpx
import pytest

from backend.app.schemas.printer import PrinterCreate, http_identity_from_url, prusalink_identity_from_url
from backend.app.services.prusalink_client import (
    PrusaLinkClient,
    PrusaLinkDownloadTooLarge,
    map_prusalink_state,
    probe_prusalink,
)

# --------------------------------------------------------------------- state


@pytest.mark.parametrize(
    ("raw", "has_job", "expected"),
    [
        ("PRINTING", True, "RUNNING"),
        ("PAUSED", True, "PAUSE"),
        ("FINISHED", False, "FINISH"),
        ("STOPPED", False, "FAILED"),
        ("ERROR", False, "FAILED"),
        ("IDLE", False, "IDLE"),
        ("READY", False, "IDLE"),
        # BUSY and ATTENTION mean different things with and without a job.
        ("BUSY", True, "RUNNING"),
        ("BUSY", False, "IDLE"),
        ("ATTENTION", True, "PAUSE"),
        ("ATTENTION", False, "IDLE"),
        ("printing", True, "RUNNING"),
        (None, False, "unknown"),
        ("SOMETHING-NEW", False, "unknown"),
    ],
)
def test_map_prusalink_state(raw, has_job, expected):
    assert map_prusalink_state(raw, has_job=has_job) == expected


def _status(state="PRINTING", job_id=7, progress=42.0, remaining=1800, printing=600):
    status = {
        "printer": {
            "state": state,
            "temp_nozzle": 214.9,
            "target_nozzle": 215.0,
            "temp_bed": 60.1,
            "target_bed": 60.0,
            "fan_print": 5200,
        },
        "storage": {"path": "/usb/", "name": "usb", "read_only": False},
    }
    if job_id is not None:
        status["job"] = {
            "id": job_id,
            "progress": progress,
            "time_remaining": remaining,
            "time_printing": printing,
        }
    return status


_JOB = {
    "id": 7,
    "state": "PRINTING",
    "file": {
        "name": "KEYCHA~1.BGC",
        "display_name": "keychain_0.4n_PETG.bgcode",
        "path": "/usb",
        "refs": {
            "download": "/usb/KEYCHA~1.BGC",
            "icon": "/thumb/s/usb/KEYCHA~1.BGC",
            "thumbnail": "/thumb/l/usb/KEYCHA~1.BGC",
        },
    },
}


class _FakePrusaLink(PrusaLinkClient):
    """Feed canned answers instead of HTTP, and record the calls made."""

    def __init__(self, statuses, job=_JOB, **kwargs):
        super().__init__("http://frits.test", "key", **kwargs)
        self._statuses = list(statuses)
        self._job_answer = job
        self.calls: list[tuple[str, str]] = []

    def _request(self, method, path, timeout=None):  # noqa: ARG002
        self.calls.append((method, path))
        if path == "api/v1/status":
            return self._statuses.pop(0)
        if path == "api/v1/job":
            return self._job_answer
        return None


def _callbacks():
    names = ("on_state_change", "on_print_start", "on_print_complete", "on_print_progress", "on_bed_temp_update")
    return {name: MagicMock() for name in names} | {"on_print_running_observed": MagicMock()}


def test_status_fills_the_state_a_card_reads():
    client = _FakePrusaLink([_status()])
    assert client.request_status_update() is True

    state = client.state
    assert state.connected is True
    assert state.state == "RUNNING"
    assert state.progress == 42.0
    assert state.remaining_time == 30  # minutes
    assert state.gcode_file == "keychain_0.4n_PETG.bgcode"  # the long name, not the 8.3 one
    assert state.subtask_name == "keychain_0.4n_PETG.bgcode"
    assert state.temperatures == {"nozzle": 214.9, "nozzle_target": 215.0, "bed": 60.1, "bed_target": 60.0}
    assert state.cooling_fan_speed is None  # an RPM is not a percentage
    assert state.tray_now == 254
    assert state.raw_data["provider"] == "prusalink"
    assert state.raw_data["vt_tray"][0]["id"] == 254
    assert client.last_download_ref == "/usb/KEYCHA~1.BGC"
    assert client.report_messages_since_connect == 1


def test_the_job_file_is_asked_once_per_job_not_on_every_poll():
    client = _FakePrusaLink([_status(), _status(progress=43.0), _status(progress=44.0)])
    for _ in range(3):
        client.request_status_update()
    assert client.calls.count(("GET", "api/v1/job")) == 1


def test_a_job_with_no_file_yet_is_asked_again():
    client = _FakePrusaLink([_status(), _status()], job=None)
    client.request_status_update()
    assert client.state.gcode_file is None
    client._job_answer = _JOB
    client.request_status_update()
    assert client.state.gcode_file == "keychain_0.4n_PETG.bgcode"


def test_idle_printer_reports_no_progress_and_no_file():
    client = _FakePrusaLink([_status(state="IDLE", job_id=None)])
    client.request_status_update()
    assert client.state.state == "IDLE"
    assert client.state.progress == 0.0
    assert client.state.gcode_file is None
    assert client.state.tray_now == 255
    assert ("GET", "api/v1/job") not in client.calls


# ----------------------------------------------------------------- lifecycle


def test_first_sample_of_a_running_print_is_observed_not_started():
    cb = _callbacks()
    client = _FakePrusaLink([_status()], **cb)
    client.request_status_update()
    cb["on_print_running_observed"].assert_called_once()
    cb["on_print_start"].assert_not_called()


def test_idle_to_printing_fires_print_start_with_the_file_name():
    cb = _callbacks()
    client = _FakePrusaLink([_status(state="IDLE", job_id=None), _status(progress=0.0)], **cb)
    client.request_status_update()
    client.request_status_update()
    cb["on_print_start"].assert_called_once()
    payload = cb["on_print_start"].call_args[0][0]
    assert payload["filename"] == "keychain_0.4n_PETG.bgcode"
    assert payload["timelapse_was_active"] is False


@pytest.mark.parametrize(
    ("end_state", "expected"),
    [
        ("FINISHED", "completed"),
        ("ERROR", "failed"),
        # Someone pressed stop: not the printer failing, so not in the failure rate.
        ("STOPPED", "aborted"),
        ("IDLE", "aborted"),
    ],
)
def test_end_of_print_status(end_state, expected):
    cb = _callbacks()
    client = _FakePrusaLink([_status(progress=80.0), _status(state=end_state, job_id=None)], **cb)
    client.request_status_update()
    client.request_status_update()
    cb["on_print_complete"].assert_called_once()
    payload = cb["on_print_complete"].call_args[0][0]
    assert payload["status"] == expected
    assert payload["last_progress"] == 80.0
    assert payload["actual_time_seconds"] >= 1


def test_download_ref_survives_the_job_so_the_archive_can_still_fetch_it():
    client = _FakePrusaLink([_status(), _status(state="FINISHED", job_id=None)])
    client.request_status_update()
    client.request_status_update()
    assert client.last_download_ref == "/usb/KEYCHA~1.BGC"
    assert client.last_thumbnail_ref == "/thumb/l/usb/KEYCHA~1.BGC"


def test_progress_callback_fires_once_per_percent():
    cb = _callbacks()
    client = _FakePrusaLink([_status(progress=10.2), _status(progress=10.8), _status(progress=11.0)], **cb)
    for _ in range(3):
        client.request_status_update()
    assert [c.args[0] for c in cb["on_print_progress"].call_args_list] == [10, 11]


# ------------------------------------------------------------------ commands


def test_pause_resume_stop_address_the_job_by_id():
    client = _FakePrusaLink([_status()])
    client.request_status_update()
    assert client.pause_print() is True
    assert client.resume_print() is True
    assert client.stop_print() is True
    assert client.calls[-3:] == [
        ("PUT", "api/v1/job/7/pause"),
        ("PUT", "api/v1/job/7/resume"),
        ("DELETE", "api/v1/job/7"),
    ]


def test_commands_without_a_job_send_nothing():
    client = _FakePrusaLink([_status(state="IDLE", job_id=None)])
    client.request_status_update()
    before = list(client.calls)
    assert client.pause_print() is False
    assert client.stop_print() is False
    assert client.calls == before


def test_a_failed_command_is_false_not_an_exception():
    client = _FakePrusaLink([_status()])
    client.request_status_update()

    def boom(method, path, timeout=None):  # noqa: ARG001
        raise httpx.ConnectError("no route")

    client._request = boom
    assert client.pause_print() is False


def test_what_prusalink_cannot_do_fails_soft():
    client = _FakePrusaLink([])
    assert client.start_print("x.bgcode") is False
    assert client.send_gcode("G28") is False
    assert client.set_bed_temperature(60) is False
    assert client.home_axes() is False
    assert client.set_chamber_light(True) is False
    assert client.list_files() == []
    with pytest.raises(AttributeError):
        client._not_a_real_private_attribute  # noqa: B018


def test_external_spool_slot_round_trip():
    cb = _callbacks()
    client = _FakePrusaLink([_status()], **cb)
    client.request_status_update()
    assert client.ams_set_filament_setting(255, 0, "GFL99", "PETG", "Prusament", "#ff6600", 230, 250) is True
    tray = client.state.raw_data["vt_tray"][0]
    assert (tray["tray_type"], tray["tray_color"], tray["state"]) == ("PETG", "FF6600", 11)
    # Only the external slot exists.
    assert client.ams_set_filament_setting(0, 1, "", "PLA", "", "", 0, 0) is False
    assert client.reset_ams_slot(255, 0) is True
    assert client.state.raw_data["vt_tray"][0]["tray_type"] == ""


def test_external_slot_takes_upstreams_slot_arguments():
    """The inventory routes pass a Bambu client's multi-colour and weight arguments too (1.4.0)."""
    from backend.app.services.slot_filament_weight import FilamentWeight

    client = _FakePrusaLink([_status()], **_callbacks())
    client.request_status_update()
    assert (
        client.ams_set_filament_setting(
            ams_id=255,
            tray_id=0,
            tray_info_idx="GFL99",
            tray_type="PETG",
            tray_sub_brands="Prusament",
            tray_color="#ff6600",
            nozzle_temp_min=230,
            nozzle_temp_max=250,
            setting_id="",
            tray_colors=None,
            tray_ctype=None,
            then_weight=FilamentWeight(total=1000, remain=500, rfid=False),
        )
        is True
    )
    assert client.state.raw_data["vt_tray"][0]["tray_type"] == "PETG"


# ---------------------------------------------------------------- connection


def test_unreachable_printer_goes_offline_and_says_why():
    cb = _callbacks()
    client = _FakePrusaLink([_status()], **cb)
    client.request_status_update()
    client._mark_unreachable("timed out")
    assert client.state.connected is False
    assert client.last_connect_error == "timed out"
    assert client.state.raw_data["provider"] == "prusalink"


def test_api_key_goes_in_the_header():
    client = PrusaLinkClient("192.168.1.60", "secret")
    assert client.base_url == "http://192.168.1.60"
    assert client._headers()["X-Api-Key"] == "secret"


def test_probe_reports_a_rejected_key_in_words():
    response = httpx.Response(401, request=httpx.Request("GET", "http://frits.test/api/version"))
    with patch("backend.app.services.prusalink_client.httpx.request", return_value=response):
        result = probe_prusalink("http://frits.test", "wrong")
    assert result["success"] is False
    assert "API key" in result["message"]


def test_probe_success_carries_what_the_printer_says_about_itself():
    def fake(method, url, **kwargs):  # noqa: ARG001
        body = (
            {"api": "2.0.0", "server": "2.1.2", "text": "PrusaLink", "hostname": "frits"}
            if url.endswith("api/version")
            else {"serial": "10589-123", "hostname": "frits", "nozzle_diameter": 0.4}
        )
        return httpx.Response(200, json=body, request=httpx.Request(method, url))

    with patch("backend.app.services.prusalink_client.httpx.request", side_effect=fake):
        result = probe_prusalink("frits.test", "key")
    assert result["success"] is True
    assert result["hostname"] == "frits"
    assert result["serial"] == "10589-123"


def test_download_refuses_a_file_over_the_cap():
    client = PrusaLinkClient("http://frits.test", "key")

    class _Stream:
        headers = {"content-length": "2048"}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def raise_for_status(self):
            return None

        def iter_bytes(self):
            yield b"x" * 2048

    with (
        patch("backend.app.services.prusalink_client.httpx.stream", return_value=_Stream()),
        pytest.raises(PrusaLinkDownloadTooLarge),
    ):
        client.download_file("/usb/BIG~1.BGC", max_bytes=1024)


# -------------------------------------------------------------------- schema


def test_identity_is_derived_from_the_url():
    assert prusalink_identity_from_url("http://192.168.2.60") == ("PRUSALINK-192-168-2-60", "192.168.2.60")
    assert http_identity_from_url("prusalink", "http://frits.local")[0] == "PRUSALINK-FRITS-LOCAL"
    assert http_identity_from_url("klipper", "http://voron.local")[0] == "KLIPPER-VORON-LOCAL"


def test_create_needs_only_a_url_and_a_key():
    printer = PrinterCreate(name="Frits", provider="prusalink", api_url="192.168.2.60", auth_token="key")
    assert printer.api_url == "http://192.168.2.60"
    assert printer.serial_number == "PRUSALINK-192-168-2-60"
    assert printer.ip_address == "192.168.2.60"
    assert printer.access_code == "-"


def test_create_without_a_key_is_refused():
    with pytest.raises(ValueError, match="API key"):
        PrinterCreate(name="Frits", provider="prusalink", api_url="192.168.2.60")
