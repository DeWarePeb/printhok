"""Binary G-code metadata: the values a text G-code keeps in comments, read from blocks."""

import struct
import zlib

from backend.app.services.bgcode_metadata import is_bgcode, parse_bgcode_metadata, read_bgcode_metadata_lines
from backend.app.services.gcode_metadata import parse_gcode_metadata

FILE_METADATA, GCODE, SLICER_METADATA, PRINTER_METADATA, PRINT_METADATA, THUMBNAIL = range(6)


def _block(block_type: int, payload: bytes, *, deflate: bool = False, checksum: bool = True) -> bytes:
    params = struct.pack("<HHH", 0, 16, 16) if block_type == THUMBNAIL else struct.pack("<H", 0)
    if deflate:
        packed = zlib.compress(payload)
        header = struct.pack("<HHII", block_type, 1, len(payload), len(packed))
        body = packed
    else:
        header = struct.pack("<HHI", block_type, 0, len(payload))
        body = payload
    crc = struct.pack("<I", zlib.crc32(header + params + body)) if checksum else b""
    return header + params + body + crc


def _bgcode(*blocks: bytes, checksum: bool = True) -> bytes:
    return b"GCDE" + struct.pack("<IH", 1, 1 if checksum else 0) + b"".join(blocks)


_PRINTER = b"printer_model=COREONE\nfilament_type=PETG\nnozzle_diameter=0.4\nbed_temperature=85\ntemperature=250\n"
_PRINT = (
    b"filament used [mm]=1234.5\nfilament used [g]=3.71\n"
    b"estimated printing time (normal mode)=1h 2m 3s\n"
)
_SLICER = b"layer_height=0.2\nfilament_colour=#FF6600\n"


def _sample(checksum: bool = True) -> bytes:
    return _bgcode(
        _block(FILE_METADATA, b"Producer=PrusaSlicer 2.9.2\n", checksum=checksum),
        _block(PRINTER_METADATA, _PRINTER, checksum=checksum),
        _block(THUMBNAIL, b"\x89PNG" + b"\x00" * 300, checksum=checksum),
        _block(PRINT_METADATA, _PRINT, checksum=checksum),
        _block(SLICER_METADATA, _SLICER, deflate=True, checksum=checksum),
        _block(GCODE, b"filament used [g]=999\nG28\n" * 50, checksum=checksum),
        checksum=checksum,
    )


def test_reads_what_the_cost_figures_need(tmp_path):
    path = tmp_path / "keychain.bgcode"
    path.write_bytes(_sample())

    assert is_bgcode(path) is True
    meta = parse_bgcode_metadata(path)
    assert meta["print_time_seconds"] == 3723
    assert meta["filament_used_grams"] == 3.71
    assert meta["filament_used_mm"] == 1234.5
    assert meta["filament_type"] == "PETG"
    assert meta["filament_color"] == "#FF6600"  # from the deflate-compressed block
    assert meta["layer_height"] == 0.2
    assert meta["nozzle_diameter"] == 0.4
    assert meta["bed_temperature"] == 85
    assert meta["nozzle_temperature"] == 250
    assert meta["slicer"] == "PrusaSlicer 2.9.2"


def test_stops_at_the_first_gcode_block(tmp_path):
    path = tmp_path / "a.bgcode"
    path.write_bytes(_sample())
    assert not any("999" in line for line in read_bgcode_metadata_lines(path))


def test_files_without_checksums_read_the_same(tmp_path):
    path = tmp_path / "a.bgcode"
    path.write_bytes(_sample(checksum=False))
    assert parse_bgcode_metadata(path)["filament_used_grams"] == 3.71


def test_text_gcode_is_not_mistaken_for_binary(tmp_path):
    path = tmp_path / "a.gcode"
    path.write_text("G28\n; filament used [g] = 3.71\n")
    assert is_bgcode(path) is False
    assert parse_bgcode_metadata(path) == {}
    # ...and the text parser still reads it, through the half that was split out.
    assert parse_gcode_metadata(path)["filament_used_grams"] == 3.71


def test_a_truncated_file_yields_what_was_read_and_does_not_raise(tmp_path):
    path = tmp_path / "cut.bgcode"
    whole = _sample()
    path.write_bytes(whole[: len(whole) // 4])
    assert isinstance(parse_bgcode_metadata(path), dict)

    path.write_bytes(b"GCDE")
    assert parse_bgcode_metadata(path) == {}


def test_a_block_claiming_an_absurd_size_is_skipped_not_allocated(tmp_path):
    path = tmp_path / "big.bgcode"
    liar = struct.pack("<HHI", PRINT_METADATA, 0, 0x7FFFFFFF) + struct.pack("<H", 0)
    path.write_bytes(b"GCDE" + struct.pack("<IH", 1, 1) + liar)
    assert parse_bgcode_metadata(path) == {}


def test_missing_file_is_empty(tmp_path):
    assert parse_bgcode_metadata(tmp_path / "nope.bgcode") == {}
