"""A same-named 3MF for the same plate can still be another print.

On 2026-12-17 a 103 minute print was booked at 5.4 g, the filament of a 32
minute slice with the same name and plate. The printer's own time estimate tells
the two apart, and these tests pin how it is compared and where it comes from.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.app.models.archive import PrintArchive
from backend.app.services.print_estimate import record_late_estimate
from backend.app.services.usage_tracker import _donor_duration_conflicts, _resolve_3mf_fallback

pytestmark = pytest.mark.usefixtures("printer_1")


def _write_3mf(path: Path, plates: dict[int, int | None]) -> Path:
    """``{plate index: slicer seconds}``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = ""
    for plate, seconds in plates.items():
        prediction = "" if seconds is None else f"<metadata key='prediction' value='{seconds}'/>"
        body += (
            f"<plate><metadata key='index' value='{plate}'/>{prediction}"
            "<filament id='1' type='PETG' color='#000000' used_g='5.42' used_m='1.8'/></plate>"
        )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Metadata/slice_info.config", f"<?xml version='1.0' encoding='UTF-8'?><config>{body}</config>")
    return path


class TestTheComparison:
    @pytest.mark.parametrize(
        ("donor_min", "printer_min", "refused"),
        [
            (32, 100, True),  # the case that started this
            (100, 32, True),
            (146, 146, False),
            (146, 175, False),  # a re-slice of the same model, seen on the X2D
            (132, 110, False),
            (4, 8, False),  # short prints: five minutes apart is nothing
            (4, 12, True),
        ],
    )
    def test_minutes(self, tmp_path, donor_min, printer_min, refused):
        donor = _write_3mf(tmp_path / "a.3mf", {1: donor_min * 60})
        assert (_donor_duration_conflicts(donor, 1, printer_min * 60) is not None) is refused

    @pytest.mark.parametrize("expected", [None, 0])
    def test_without_an_estimate_nothing_is_ruled_out(self, tmp_path, expected):
        donor = _write_3mf(tmp_path / "a.3mf", {1: 1920})
        assert _donor_duration_conflicts(donor, 1, expected) is None

    def test_a_donor_without_a_print_time_is_kept(self, tmp_path):
        donor = _write_3mf(tmp_path / "a.3mf", {1: None})
        assert _donor_duration_conflicts(donor, 1, 6000) is None

    def test_the_running_plate_is_the_one_compared(self, tmp_path):
        donor = _write_3mf(tmp_path / "a.3mf", {1: 1920, 2: 6000})
        assert _donor_duration_conflicts(donor, 2, 6000) is None
        assert _donor_duration_conflicts(donor, 1, 6000) is not None

    def test_an_unknown_plate_of_several_is_not_compared(self, tmp_path):
        donor = _write_3mf(tmp_path / "a.3mf", {1: 1920, 2: 6000})
        assert _donor_duration_conflicts(donor, None, 6000) is None


async def _seed(engine, tmp_path, **running):
    maker = async_sessionmaker(engine, expire_on_commit=False)
    _write_3mf(tmp_path / "archive/donor.3mf", {1: 1920})
    async with maker() as db:
        donor = PrintArchive(
            printer_id=1,
            filename="Logo.gcode.3mf",
            file_path="archive/donor.3mf",
            file_size=1,
            print_name="Logo",
            status="completed",
        )
        row = {"file_path": "", "file_size": 0, "status": "printing", "print_name": "Logo", **running}
        archive = PrintArchive(printer_id=1, filename="/data/Metadata/plate_1.gcode", **row)
        db.add(donor)
        await db.flush()
        db.add(archive)
        await db.commit()
        return maker, archive.id


@pytest.mark.asyncio
class TestTheLookup:
    async def test_another_print_time_refuses_the_donor(self, test_engine, tmp_path):
        maker, archive_id = await _seed(test_engine, tmp_path, print_time_seconds=6000)
        async with maker() as db:
            assert await _resolve_3mf_fallback(await db.get(PrintArchive, archive_id), db, tmp_path) is None

    async def test_the_same_print_time_keeps_it(self, test_engine, tmp_path):
        maker, archive_id = await _seed(test_engine, tmp_path, print_time_seconds=2000)
        async with maker() as db:
            found = await _resolve_3mf_fallback(await db.get(PrintArchive, archive_id), db, tmp_path)
            assert found is not None and found.name == "donor.3mf"

    async def test_a_row_whose_own_file_is_gone_is_not_judged_on_its_summed_time(self, test_engine, tmp_path):
        maker, archive_id = await _seed(test_engine, tmp_path, print_time_seconds=6000, file_path="gone.3mf")
        async with maker() as db:
            assert await _resolve_3mf_fallback(await db.get(PrintArchive, archive_id), db, tmp_path) is not None


@pytest.mark.asyncio
class TestTheLateEstimate:
    async def test_it_fills_the_running_archive_and_then_refuses_the_donor(self, test_engine, tmp_path):
        maker, archive_id = await _seed(test_engine, tmp_path)
        async with maker() as db:
            assert await record_late_estimate(db, 1, 2, 98) is True
        async with maker() as db:
            archive = await db.get(PrintArchive, archive_id)
            assert archive.print_time_seconds == 6000
            assert await _resolve_3mf_fallback(archive, db, tmp_path) is None

    @pytest.mark.parametrize(("percent", "remaining"), [(0, 100), (2, 0), (2, None), (51, 49), (100, 1)])
    async def test_unusable_reports_are_skipped(self, test_engine, tmp_path, percent, remaining):
        maker, archive_id = await _seed(test_engine, tmp_path)
        async with maker() as db:
            assert await record_late_estimate(db, 1, percent, remaining) is False
            assert (await db.get(PrintArchive, archive_id)).print_time_seconds is None

    @pytest.mark.parametrize(
        "running",
        [{"print_time_seconds": 2000}, {"file_path": "own.3mf"}, {"status": "completed"}],
    )
    async def test_other_archives_are_left_alone(self, test_engine, tmp_path, running):
        maker, archive_id = await _seed(test_engine, tmp_path, **running)
        async with maker() as db:
            assert await record_late_estimate(db, 1, 2, 98) is False
            assert (await db.get(PrintArchive, archive_id)).print_time_seconds == running.get("print_time_seconds")
