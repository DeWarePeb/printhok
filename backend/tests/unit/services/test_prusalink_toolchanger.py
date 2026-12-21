"""A Prusa toolchanger (Core One with an INDX): a spool slot per tool, and filament booked per tool."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services import prusalink_slots, usage_tracker
from backend.app.services.prusalink_client import PrusaLinkClient
from backend.app.services.usage_tracker import _track_klipper_external_spool

_PRINTING = {
    "printer": {
        "state": "PRINTING",
        "temp_nozzle": 215.0,
        "target_nozzle": 215.0,
        "temp_bed": 60.0,
        "target_bed": 60.0,
    },
    "job": {"id": 7, "progress": 10.0, "time_remaining": 600, "time_printing": 60},
}


class _FakePrusaLink(PrusaLinkClient):
    def __init__(self, **kwargs):
        super().__init__("http://frits.test", "key", **kwargs)

    def _request(self, method, path, timeout=None):  # noqa: ARG002
        return _PRINTING if path == "api/v1/status" else None


def _polled(**kwargs):
    client = _FakePrusaLink(**kwargs)
    client.request_status_update()
    return client


# ------------------------------------------------------------------- slots


def test_eight_tools_are_two_units_of_four_and_no_external_slot():
    client = _polled(tool_count=8)
    units = client.state.raw_data["ams"]
    assert [unit["id"] for unit in units] == [0, 1]
    assert [[tray["id"] for tray in unit["tray"]] for unit in units] == [[0, 1, 2, 3], [0, 1, 2, 3]]
    assert all(tray["tray_type"] == "" and tray["exists"] is False for unit in units for tray in unit["tray"])
    assert client.state.raw_data["vt_tray"] == []
    # PrusaLink does not say which tool prints, so none is marked as in use.
    assert client.state.tray_now == 255


def test_an_odd_tool_count_ends_in_a_short_unit():
    units = _polled(tool_count=6).state.raw_data["ams"]
    assert [len(unit["tray"]) for unit in units] == [4, 2]


def test_a_single_tool_printer_keeps_its_external_slot():
    client = _polled()
    assert client.multi_tool is False
    assert client.state.raw_data["ams"] == []
    assert len(client.state.raw_data["vt_tray"]) == 1
    assert client.state.tray_now == 254


def test_tool_slot_round_trip():
    on_state_change = MagicMock()
    client = _polled(tool_count=8, on_state_change=on_state_change)
    # AMS 1 / tray 3 is the eighth tool.
    assert client.ams_set_filament_setting(1, 3, "", "PETG", "Prusament", "#ff6600", 230, 250) is True
    tray = client.state.raw_data["ams"][1]["tray"][3]
    assert (tray["tray_type"], tray["tray_color"], tray["state"], tray["exists"]) == ("PETG", "FF6600", 10, True)
    assert on_state_change.called
    # The slot survives the next poll, which rebuilds raw_data.
    client.request_status_update()
    assert client.state.raw_data["ams"][1]["tray"][3]["tray_type"] == "PETG"
    assert client.reset_ams_slot(1, 3) is True
    assert client.state.raw_data["ams"][1]["tray"][3]["tray_type"] == ""


def test_slots_a_toolchanger_does_not_have_are_refused():
    client = _polled(tool_count=8)
    assert client.ams_set_filament_setting(2, 0, "", "PLA", "", "", 0, 0) is False  # a ninth tool
    assert client.ams_set_filament_setting(0, 4, "", "PLA", "", "", 0, 0) is False  # no fifth tray in a unit
    assert client.ams_set_filament_setting(255, 0, "", "PLA", "", "", 0, 0) is False  # no external slot
    assert client.reset_ams_slot(255, 0) is False
    assert client.reset_ams_slot(2, 0) is False


# ----------------------------------------------------------------- restore


def _session(rows):
    result = MagicMock()
    result.all.return_value = rows
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=db)
    session.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=session)


def _assigned(ams_id, tray_id, material, rgba):
    assignment = MagicMock(ams_id=ams_id, tray_id=tray_id, fingerprint_type=None, fingerprint_color=None)
    spool = MagicMock(material=material, subtype="Matte", rgba=rgba, slicer_filament=None)
    spool.nozzle_temp_min = spool.nozzle_temp_max = None
    return assignment, spool


@pytest.mark.asyncio
async def test_slots_are_filled_from_the_inventory_after_a_restart():
    client = _polled(tool_count=8)
    rows = [_assigned(0, 2, "PLA", "FF8000FF"), _assigned(1, 0, "PETG", "000000FF"), _assigned(255, 0, "ABS", "")]
    with patch("backend.app.core.database.async_session", _session(rows)):
        restored = await prusalink_slots.restore_slots(client, 5)
    # The external assignment has no slot on a toolchanger and is left out.
    assert restored == 2
    units = client.state.raw_data["ams"]
    assert (units[0]["tray"][2]["tray_type"], units[0]["tray"][2]["tray_color"]) == ("PLA", "FF8000FF")
    assert units[0]["tray"][2]["tray_sub_brands"] == "PLA Matte"
    assert units[1]["tray"][0]["tray_type"] == "PETG"


# ------------------------------------------------------------------- usage


async def _charge_in_memory(_db, spool, grams):
    spool.weight_used = (spool.weight_used or 0) + grams
    return True


@pytest.fixture(autouse=True)
def _charge_spools_in_memory():
    with patch("backend.app.services.usage_tracker._charge_spool", _charge_in_memory):
        yield


def _db(*rows):
    db = AsyncMock()
    results = []
    for row in rows:
        r = MagicMock()
        r.scalar_one_or_none.return_value = row
        results.append(r)
    db.execute = AsyncMock(side_effect=results)
    db.add = MagicMock()
    return db


def _spool(spool_id):
    s = MagicMock()
    s.id = spool_id
    s.label_weight = 1000
    s.weight_used = 100.0
    s.cost_per_kg = 20.0
    s.material = "PLA"
    s.rgba = "FF8000FF"
    return s


def _pm(client):
    pm = MagicMock()
    pm.get_client.return_value = client
    return pm


@pytest.mark.asyncio
async def test_a_multi_tool_print_books_each_tool_to_its_own_slot(monkeypatch):
    grams = [10.0, 0.0, 0.0, 0.0, 0.0, 4.0, 0.0, 0.0]
    monkeypatch.setattr(usage_tracker, "_per_tool_grams_from_archive", lambda a: grams)  # noqa: ARG005
    client = PrusaLinkClient("http://frits.test", "key", tool_count=8)
    archive = MagicMock(filament_used_grams=14.0, file_path="archives/5/multi.gcode")
    spool_a, spool_b = _spool(7), _spool(8)
    db = _db(archive, MagicMock(spool_id=7), spool_a, MagicMock(spool_id=8), spool_b)
    handled: set = set()

    out = await _track_klipper_external_spool(
        5, 42, "completed", "multi.gcode", handled, _pm(client), db, tray_now_at_start=255
    )

    # Tool 1 is AMS 0 / tray 0, tool 6 is AMS 1 / tray 1; unused tools book nothing.
    assert [(o["ams_id"], o["tray_id"], o["weight_used"], o["slot_id"]) for o in out] == [
        (0, 0, 10.0, 0),
        (1, 1, 4.0, 5),
    ]
    assert handled == {(0, 0), (1, 1)}
    assert spool_a.weight_used == 110.0 and spool_b.weight_used == 104.0


@pytest.mark.asyncio
async def test_a_stopped_multi_tool_print_books_by_progress(monkeypatch):
    monkeypatch.setattr(usage_tracker, "_per_tool_grams_from_archive", lambda a: [10.0, 4.0])  # noqa: ARG005
    client = PrusaLinkClient("http://frits.test", "key", tool_count=8)
    archive = MagicMock(filament_used_grams=14.0, file_path="archives/5/multi.gcode")
    db = _db(archive, MagicMock(spool_id=7), _spool(7), MagicMock(spool_id=8), _spool(8))

    out = await _track_klipper_external_spool(
        5, 42, "failed", "multi.gcode", set(), _pm(client), db, tray_now_at_start=255, last_progress=50.0
    )

    assert [o["weight_used"] for o in out] == [5.0, 2.0]


@pytest.mark.asyncio
async def test_a_single_filament_file_on_a_toolchanger_books_the_first_tool(monkeypatch):
    monkeypatch.setattr(usage_tracker, "_per_tool_grams_from_archive", lambda a: None)  # noqa: ARG005
    client = PrusaLinkClient("http://frits.test", "key", tool_count=8)
    db = _db(MagicMock(filament_used_grams=6.0, file_path="archives/5/x.gcode"), MagicMock(spool_id=7), _spool(7))

    out = await _track_klipper_external_spool(
        5, 42, "completed", "x.gcode", set(), _pm(client), db, tray_now_at_start=255
    )

    assert out and (out[0]["ams_id"], out[0]["tray_id"], out[0]["weight_used"]) == (0, 0, 6.0)


@pytest.mark.asyncio
async def test_a_single_tool_prusa_still_books_the_external_slot(monkeypatch):
    monkeypatch.setattr(usage_tracker, "_per_tool_grams_from_archive", lambda a: [6.0, 0.0])  # noqa: ARG005
    client = PrusaLinkClient("http://frits.test", "key")
    db = _db(MagicMock(filament_used_grams=6.0, file_path="archives/5/x.gcode"), MagicMock(spool_id=7), _spool(7))

    out = await _track_klipper_external_spool(
        5, 42, "completed", "x.gcode", set(), _pm(client), db, tray_now_at_start=254
    )

    assert out and (out[0]["ams_id"], out[0]["tray_id"], out[0]["weight_used"]) == (255, 0, 6.0)


def test_per_tool_grams_come_from_the_metadata_stored_with_the_archive():
    archive = MagicMock(
        file_path="archives/5/KEYCHA~1.BGC",
        extra_data={"gcode_metadata": {"filament_used_grams_per_tool": [1.5, 0, 2]}},
    )
    assert usage_tracker._per_tool_grams_from_archive(archive) == [1.5, 0.0, 2.0]
