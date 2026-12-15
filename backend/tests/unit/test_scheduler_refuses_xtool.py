"""A queue item aimed at an xTool laser fails with the reason (G1), as one aimed at PrusaLink does.

Falling through would upload the file over Bambu FTPS to a laser that has none;
the laser takes .xf projects from xTool Studio, not a print file from the queue.
"""

import pytest

from backend.app.models.printer import Printer
from backend.tests.unit.test_scheduler_busy_defer_2598 import dispatch_case  # noqa: F401
from backend.tests.unit.test_scheduler_dispatch_failures import _dispatch


@pytest.mark.asyncio
async def test_dispatch_to_an_xtool_laser_is_refused(dispatch_case):  # noqa: F811
    async def make_it_a_laser(db, item):
        printer = await db.get(Printer, item.printer_id)
        printer.provider = "xtool"
        await db.commit()

    result = await _dispatch(dispatch_case, before=make_it_a_laser)

    assert result.item.status == "failed"
    assert result.item.error_message == "Sending jobs to an xTool laser is not supported"
    result.upload.assert_not_awaited()
    result.start.assert_not_called()
