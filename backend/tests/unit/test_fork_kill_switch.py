"""The kill switch and the printers that never report a job id (Klipper, PrusaLink, xTool)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import backend.app.main as main_module
from backend.app.services.moonraker_client import MoonrakerClient
from backend.app.services.prusalink_client import PrusaLinkClient
from backend.app.services.xtool_client import XtoolClient


@pytest.mark.asyncio
@pytest.mark.parametrize("client_class", [MoonrakerClient, PrusaLinkClient, XtoolClient])
async def test_the_kill_switch_never_stops_a_printer_that_reports_no_job_id(monkeypatch, client_class):
    """Since #3957 a missing subtask_id counts as a foreign print after a minute.

    These printers never report one, so with the kill switch on every print
    would have been stopped a minute in.
    """
    client = client_class.__new__(client_class)
    monkeypatch.setattr(main_module.printer_manager, "get_client", lambda printer_id: client)
    monkeypatch.setattr(main_module.printer_manager, "get_current_print_user", lambda printer_id: None)
    now = [1000.0]
    monkeypatch.setattr(main_module.time, "monotonic", lambda: now[0])
    state = SimpleNamespace(current_print=None, subtask_name="cube", subtask_id=None, gcode_file="cube.gcode")
    db = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(scalars=lambda: iter([]))), scalar=AsyncMock(return_value=None)
    )

    assert await main_module._is_bambuddy_authorized_print(9, state, db) is None
    now[0] += 10 * main_module._KILL_SWITCH_EMPTY_SUBTASK_ID_GRACE_SECONDS
    assert await main_module._is_bambuddy_authorized_print(9, state, db) is None
