"""XtoolClient: mode mapping, the job lifecycle, pairing etiquette, commands, and the fake M2 end to end."""

import asyncio
import re
import time
from datetime import datetime

import pytest

from backend.app.services import xtool_wsv2
from backend.app.services.xtool_client import (
    XtoolClient,
    card_fields,
    head_label,
    host_from_address,
    job_name,
    map_mode,
    pair_xtool,
)
from backend.tests.unit.services.fake_xtool import PICTURE, TOKEN, FakeXtool, process_notice, state_report

TASK = "c0ffee00-1234"
# The machine, maybe the head's power, then the local start time.
NAME = re.compile(r"xTool( · [\d.]+ W)? · \d\d-\d\d \d\d:\d\d")

# -------------------------------------------------------------------- pure


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("Idle", "IDLE"),
        ("Sleep", "IDLE"),
        ("Initial", "IDLE"),
        ("SecureConfirm", "IDLE"),
        ("WorkReady", "IDLE"),
        ("P_FRAMING", "IDLE"),
        ("WorkPlay", "RUNNING"),
        ("P_PROCESSING", "RUNNING"),
        ("WorkPause", "PAUSE"),
        ("WorkDone", "FINISH"),
        ("finish", "FINISH"),
        ("Error", "FAILED"),
        ("P_EMERGENCY_STOP", "FAILED"),
        ("WorkCancel", None),
        ("SomethingNew", None),
        (None, None),
    ],
)
def test_map_mode(mode, expected):
    assert map_mode(mode) == expected


@pytest.mark.parametrize(
    ("address", "host"),
    [
        ("192.168.2.42", "192.168.2.42"),
        ("http://192.168.2.42", "192.168.2.42"),
        ("wss://m2.lan:28900/websocket", "m2.lan"),
        ("  192.168.2.42/  ", "192.168.2.42"),
        ("", ""),
    ],
)
def test_host_from_address(address, host):
    assert host_from_address(address) == host


def test_job_name():
    started = datetime(2026, 12, 17, 14, 32)
    assert job_name(started, "xTool M2", "10 W") == "xTool M2 · 10 W · 17-12 14:32"
    assert job_name(started, "xTool M2") == "xTool M2 · 17-12 14:32"
    assert job_name(started) == "xTool · 17-12 14:32"


@pytest.mark.parametrize(
    ("info", "label"),
    [
        ({"type": "LASER", "power": 10}, "10 W"),
        ({"power": "20"}, "20 W"),
        ({"power": 2.5}, "2.5 W"),
        ({"power": 0}, None),
        ({"power": "10W"}, None),
        ({"power": True}, None),
        ({"type": "INKJET"}, None),
        # What the M2 (firmware 40.141.015) really answers: no power, a type.
        ({"type": "LASER_BLUE_20W", "typeId": 21, "sn": "MLMP-TEST", "workTime": 8923}, "20 W blue"),
        ({"type": "LASER_IR_2W"}, "2 W IR"),
        ({"type": "LASER_0W"}, None),
        ({"type": "LASER_BLUE_20W", "power": 10}, "10 W"),
        (None, None),
        ([10], None),
    ],
)
def test_head_label(info, label):
    assert head_label(info) == label


def test_address_is_required():
    with pytest.raises(ValueError):
        XtoolClient("")


# ------------------------------------------------------------- lifecycle


class Recorder:
    def __init__(self):
        self.starts, self.completes, self.observed, self.progress, self.states = [], [], [], [], []

    def client(self):
        return XtoolClient(
            "192.0.2.42",
            TOKEN,
            serial_number="XTOOL-TEST",
            on_print_start=self.starts.append,
            on_print_complete=self.completes.append,
            on_print_running_observed=self.observed.append,
            on_print_progress=self.progress.append,
            on_state_change=lambda s: self.states.append(s.state),
        )


async def _settle():
    # Completion is reported from a task (it may ask the device for the time).
    for _ in range(3):
        await asyncio.sleep(0)


async def test_a_job_from_start_to_finish():
    rec = Recorder()
    client = rec.client()
    client._on_push(state_report("Idle"))
    client._on_push(process_notice("ready", TASK))
    client._on_push(process_notice("start", TASK))
    client._on_push(state_report("WorkPlay", TASK))
    assert client.state.state == "RUNNING"
    assert len(rec.starts) == 1 and NAME.fullmatch(rec.starts[0]["subtask_name"])
    assert rec.starts[0]["raw_data"]["subtask_id"] == TASK
    client._on_push(process_notice("pause", TASK))
    client._on_push(state_report("WorkPause", TASK))
    assert client.state.state == "PAUSE"
    client._on_push(process_notice("resume", TASK))
    client._on_push(process_notice("finish", TASK))
    client._on_push(state_report("WorkDone", TASK))
    client._on_push(state_report("Idle"))
    await _settle()
    assert len(rec.starts) == 1
    assert [c["status"] for c in rec.completes] == ["completed"]
    assert rec.completes[0]["actual_time_seconds"] >= 1
    assert rec.progress[0] == 0 and rec.progress[-1] == 100
    # One name from start to end, and the task id to find the run by after a restart.
    assert rec.completes[0]["subtask_name"] == rec.starts[0]["subtask_name"]
    assert rec.completes[0]["subtask_id"] == TASK
    assert client.state.state == "IDLE"
    assert client.state.subtask_name is None


async def test_the_next_job_gets_its_own_name_and_the_heads_power(monkeypatch):
    stamps = iter([datetime(2026, 12, 17, 9, 5), datetime(2026, 12, 17, 9, 40)])

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ARG003
            return next(stamps)

    monkeypatch.setattr("backend.app.services.xtool_client.datetime", _Clock)
    rec = Recorder()
    client = rec.client()
    client._on_push(state_report("Idle"))
    client._on_push(state_report("WorkPlay", TASK))
    client._on_push(state_report("WorkDone", TASK))
    client._on_push(state_report("Idle"))
    # Someone swaps the head; the laser pushes its info.
    client._on_push({"type": "request", "method": "REPORT", "data": {"/v1/project/laser-head/info": {"power": 20}}})
    assert client.state.raw_data["laser_head"] == {"power": 20}
    client._on_push(state_report("WorkPlay", "beef0000-5678"))
    client._on_push(state_report("WorkCancel", "beef0000-5678"))
    client._on_push(state_report("Idle"))
    await _settle()
    assert [s["subtask_name"] for s in rec.starts] == ["xTool · 17-12 09:05", "xTool · 20 W · 17-12 09:40"]
    assert [c["subtask_name"] for c in rec.completes] == ["xTool · 17-12 09:05", "xTool · 20 W · 17-12 09:40"]
    assert [c["subtask_id"] for c in rec.completes] == [TASK, "beef0000-5678"]


async def test_a_cancelled_job_is_aborted_not_failed():
    rec = Recorder()
    client = rec.client()
    client._on_push(state_report("Idle"))
    client._on_push(process_notice("start", TASK))
    client._on_push(state_report("WorkCancel", TASK))
    assert client.state.state == "RUNNING"  # still ending
    client._on_push(process_notice("cancel", TASK))
    client._on_push(state_report("Idle"))
    await _settle()
    assert [c["status"] for c in rec.completes] == ["aborted"]


async def test_a_job_that_ends_in_an_error_failed():
    rec = Recorder()
    client = rec.client()
    client._on_push(state_report("Idle"))
    client._on_push(state_report("WorkPlay", TASK))
    client._on_push(state_report("Error", TASK))
    await _settle()
    assert [c["status"] for c in rec.completes] == ["failed"]


async def test_a_job_seen_only_by_its_modes_finishes():
    rec = Recorder()
    client = rec.client()
    client._on_push(state_report("Idle"))
    client._on_push(state_report("WorkPlay", TASK))
    client._on_push(state_report("WorkDone", TASK))
    await _settle()
    assert len(rec.starts) == 1
    assert [c["status"] for c in rec.completes] == ["completed"]


async def test_a_job_already_running_at_connect_is_observed_not_started():
    rec = Recorder()
    client = rec.client()
    client._on_push(state_report("WorkPlay", TASK))
    assert rec.starts == [] and len(rec.observed) == 1
    client._on_push(state_report("WorkDone", TASK))
    await _settle()
    assert [c["status"] for c in rec.completes] == ["completed"]


async def test_framing_is_not_a_job():
    rec = Recorder()
    client = rec.client()
    client._on_push(state_report("Idle"))
    client._on_push(state_report("P_FRAMING"))
    client._on_push(state_report("WorkReady"))
    client._on_push(state_report("Idle"))
    await _settle()
    assert rec.starts == [] and rec.completes == []


async def test_the_laser_has_no_temperatures_or_spool():
    client = Recorder().client()
    client._on_push(state_report("Idle"))
    assert client.state.temperatures == {}
    assert client.state.tray_now == 255
    raw = client.state.raw_data
    assert raw["provider"] == "xtool"
    assert raw["ams"] == [] and raw["vt_tray"] == []


def test_someone_else_pairing_quiets_the_polls():
    client = Recorder().client()
    client._on_push(state_report("SecureConfirm"))
    assert client.quiet
    assert client.state.state == "IDLE"
    client._on_push(state_report("Idle"))
    assert not client.quiet


def test_lid_and_alarm_pushes_land_in_raw_data():
    client = Recorder().client()
    client._on_push(state_report("Idle"))
    client._on_push({"type": "request", "method": "REPORT", "data": {"/v1/project/peripheral/lid": {"state": True}}})
    client._on_push({"type": "request", "method": "REPORT", "data": {"/v1/platform/device/alarm": [{"code": 1}]}})
    assert client.state.raw_data["lid_open"] is True
    assert client.state.raw_data["alarm"] == [{"code": 1}]


def test_a_snapshot_needs_a_connection_and_no_one_pairing():
    client = Recorder().client()
    with pytest.raises(ConnectionError, match="not connected"):
        client.snapshot()
    client._loop, client._conn = object(), type("Conn", (), {"ready": True})()
    client._on_push(state_report("SecureConfirm"))
    with pytest.raises(ConnectionError, match="pairing"):
        client.snapshot()


def test_commands_need_a_connection_and_a_job():
    client = Recorder().client()
    assert client.pause_print() is False
    assert client.stop_print() is False
    assert client.start_print("x.xf") is False
    assert client.upload_file(None, "x") is False
    # Anything else a route may ask of a printer fails soft.
    assert client.set_bed_temperature(60) is False


# -------------------------------------------------------------- end to end


@pytest.fixture
async def device(monkeypatch):
    monkeypatch.setattr(xtool_wsv2, "SCHEME", "ws")
    fake = FakeXtool()
    await fake.start()
    yield fake
    await fake.stop()


async def _until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return False


async def test_against_the_fake_laser(device):
    rec = Recorder()
    client = XtoolClient(
        "127.0.0.1",
        TOKEN,
        port=device.port,
        serial_number="XTOOL-TEST",
        model="xTool M2",
        on_print_start=rec.starts.append,
        on_print_complete=rec.completes.append,
        poll_interval=0.1,
    )
    client.connect()
    try:
        assert await _until(lambda: client.state.connected and client.state.state == "IDLE")
        assert client.state.firmware_version == "40.141.015"
        assert client.device_serial == "MLMK-TEST"
        assert client.state.raw_data["laser_head"] == {"type": "LASER", "power": 10}

        device.mode, device.task_id = "WorkPlay", TASK
        await device.push(process_notice("start", TASK))
        assert await _until(lambda: client.state.state == "RUNNING")
        # The client sets the state just before it calls on_print_start, on its
        # own thread: wait for the callback, not only the state.
        assert await _until(lambda: rec.starts)
        assert len(rec.starts) == 1
        assert re.fullmatch(r"xTool M2 · 10 W · \d\d-\d\d \d\d:\d\d", rec.starts[0]["subtask_name"])
        # The card's "running 7m" and hours (the laser reports no progress).
        fields = card_fields(client.state.raw_data)
        started = datetime.fromisoformat(fields["laser_job_started_at"])
        assert abs((datetime.now(started.tzinfo) - started).total_seconds()) < 10
        assert fields["laser_work_seconds"] == 9000

        assert await asyncio.to_thread(client.pause_print)
        assert device.controls == ["PAUSE"]
        device.mode = "WorkPause"
        assert await _until(lambda: client.state.state == "PAUSE")

        # RESUME refused: the client falls back to START, as older firmware wants.
        device.refuse_actions = {"RESUME"}
        assert await asyncio.to_thread(client.resume_print)
        assert device.controls == ["PAUSE", "START"]
        device.mode = "WorkPlay"
        assert await _until(lambda: client.state.state == "RUNNING")

        device.single_time, device.mode = "321", "WorkDone"
        await device.push(process_notice("finish", TASK))
        assert await _until(lambda: rec.completes)
        assert rec.completes[0]["status"] == "completed"
        # The device's own time for the job, not the wall clock.
        assert rec.completes[0]["actual_time_seconds"] == 321
        assert await _until(lambda: card_fields(client.state.raw_data)["laser_job_started_at"] is None)

        # G2: a still from the overview camera, asked from a worker thread.
        assert await asyncio.to_thread(client.snapshot) == PICTURE
        assert device.snap_names == ["far"]
        assert await asyncio.to_thread(client.snapshot, "side") == PICTURE
        assert device.snap_names == ["far", "side"]
    finally:
        await asyncio.to_thread(client.disconnect, 2)


async def test_a_reconnect_follows_a_dropped_connection(device, monkeypatch):
    monkeypatch.setattr("backend.app.services.xtool_client._RECONNECT_DELAYS", (0.1,))
    client = XtoolClient("127.0.0.1", TOKEN, port=device.port, poll_interval=0.1)
    client.connect()
    try:
        assert await _until(lambda: client.state.connected)
        await device.drop()
        assert await _until(lambda: not client.state.connected, 3)
        assert await _until(lambda: client.state.connected, 5)
        assert device.urls().count("/v1/user/parity") == 2
    finally:
        await asyncio.to_thread(client.disconnect, 2)


async def test_a_forgotten_token_stops_and_asks_for_pairing(device):
    device.accept_token = "something-else"
    client = XtoolClient("127.0.0.1", TOKEN, port=device.port, poll_interval=0.1)
    client.connect()
    try:
        # pairing_required is set a moment before the reason, on the client's thread.
        assert await _until(lambda: client.pairing_required and client.last_connect_error)
        assert "pairing required" in (client.last_connect_error or "")
        await asyncio.sleep(0.5)
        # No retries: each would put the laser in its pairing screen.
        assert device.urls().count("/v1/user/parity") == 1
    finally:
        await asyncio.to_thread(client.disconnect, 2)


async def test_a_new_token_from_the_device_is_handed_on(device):
    tokens = []
    device.accept_token = "old-token"  # accepts it, then hands out TOKEN
    client = XtoolClient("127.0.0.1", "old-token", port=device.port, on_pairing_token=tokens.append)
    client.connect()
    try:
        assert await _until(lambda: tokens)
        assert tokens == [TOKEN] and client.auth_token == TOKEN
    finally:
        await asyncio.to_thread(client.disconnect, 2)


async def test_pair_xtool(device):
    result = await pair_xtool("127.0.0.1", timeout=10, port=device.port)
    assert result["success"] is True
    assert result["token"] == TOKEN
    assert result["serial"] == "MLMK-TEST"
    assert result["firmware_version"] == "40.141.015"


async def test_pair_xtool_blocked_explains_home_assistant(device):
    device.auth_status_code = 503
    result = await pair_xtool("127.0.0.1", timeout=10, port=device.port)
    assert result["success"] is False
    assert "Home Assistant" in result["message"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            {"provider": "xtool", "job_started_at": "2026-12-17T11:18:01+00:00", "statistics": {"totalTime": "9416"}},
            {"laser_job_started_at": "2026-12-17T11:18:01+00:00", "laser_work_seconds": 9416},
        ),
        ({"provider": "xtool", "statistics": {}}, {"laser_job_started_at": None, "laser_work_seconds": None}),
        (
            {"provider": "xtool", "statistics": {"totalTime": "-1"}},
            {"laser_job_started_at": None, "laser_work_seconds": None},
        ),
        (
            {"provider": "xtool", "statistics": "nonsense", "job_started_at": 5},
            {"laser_job_started_at": None, "laser_work_seconds": None},
        ),
        # A Bambu or Klipper printer gets nothing, whatever its raw data holds.
        (
            {"statistics": {"totalTime": "9416"}, "job_started_at": "x"},
            {"laser_job_started_at": None, "laser_work_seconds": None},
        ),
        (None, {"laser_job_started_at": None, "laser_work_seconds": None}),
    ],
)
def test_card_fields(raw, expected):
    assert card_fields(raw) == expected
