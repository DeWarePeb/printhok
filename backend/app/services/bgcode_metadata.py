"""Metadata out of a binary G-code file (``.bgcode``), Prusa's default format.

A Core One, MK4 or XL is fed ``.bgcode`` unless the slicer is told otherwise.
The values ``gcode_metadata`` reads from ``;`` comments — print time, filament
used, material, temperatures — are all still in the file, but in metadata
blocks ahead of the G-code instead of as comments in it.

Layout, from Prusa's libbgcode specification:

* file header: magic ``GCDE``, version (uint32), checksum type (uint16; 1 = CRC32)
* then blocks, each: type (uint16), compression (uint16), uncompressed size
  (uint32), compressed size (uint32, only when compressed), block parameters
  (2 bytes, or 6 for a thumbnail), the payload, and a 4-byte CRC when the file
  header says so.

Block types 0, 2, 3 and 4 are file, slicer, printer and print metadata, each a
list of ``key=value`` lines. They all precede the first G-code block (type 1),
so reading stops there and the bulk of the file is never touched.

This reads; it does not validate. Checksums are skipped, and anything
unexpected ends the walk with whatever was collected so far — a file this
cannot make sense of yields no metadata, which every caller already handles.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path
from typing import Any

from backend.app.services.gcode_metadata import parse_gcode_metadata_text

MAGIC = b"GCDE"

_BLOCK_FILE_METADATA = 0
_BLOCK_GCODE = 1
_BLOCK_SLICER_METADATA = 2
_BLOCK_PRINTER_METADATA = 3
_BLOCK_PRINT_METADATA = 4
_BLOCK_THUMBNAIL = 5
_METADATA_BLOCKS = (
    _BLOCK_FILE_METADATA,
    _BLOCK_SLICER_METADATA,
    _BLOCK_PRINTER_METADATA,
    _BLOCK_PRINT_METADATA,
)

_COMPRESSION_NONE = 0
_COMPRESSION_DEFLATE = 1

# Metadata blocks are a few kilobytes. Anything claiming far more than that is
# not one, and is not worth allocating for.
_MAX_METADATA_BYTES = 4 * 1024 * 1024
# Thumbnails sit between the metadata blocks and are skipped, not read.
_MAX_BLOCKS = 64


def is_bgcode(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == MAGIC
    except OSError:
        return False


def _inflate(payload: bytes, expected: int) -> bytes | None:
    # zlib-wrapped in every file seen; raw deflate tried second so a writer
    # that omits the wrapper still reads.
    for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
        try:
            data = zlib.decompressobj(wbits).decompress(payload, max(expected, 1))
        except zlib.error:
            continue
        return data
    return None


def read_bgcode_metadata_lines(path: Path) -> list[str]:
    """Every ``key=value`` line from the metadata blocks, in file order."""
    lines: list[str] = []
    try:
        with open(path, "rb") as fh:
            header = fh.read(10)
            if len(header) < 10 or header[:4] != MAGIC:
                return []
            checksum_type = struct.unpack("<H", header[8:10])[0]
            checksum_size = 4 if checksum_type == 1 else 0

            for _ in range(_MAX_BLOCKS):
                block = fh.read(8)
                if len(block) < 8:
                    break
                block_type, compression, uncompressed_size = struct.unpack("<HHI", block)
                if compression != _COMPRESSION_NONE:
                    raw = fh.read(4)
                    if len(raw) < 4:
                        break
                    payload_size = struct.unpack("<I", raw)[0]
                else:
                    payload_size = uncompressed_size
                if block_type == _BLOCK_GCODE:
                    break  # all metadata precedes the first G-code block
                params_size = 6 if block_type == _BLOCK_THUMBNAIL else 2

                if block_type not in _METADATA_BLOCKS or payload_size > _MAX_METADATA_BYTES:
                    fh.seek(params_size + payload_size + checksum_size, 1)
                    continue

                fh.seek(params_size, 1)
                payload = fh.read(payload_size)
                if len(payload) < payload_size:
                    break
                fh.seek(checksum_size, 1)

                if compression == _COMPRESSION_DEFLATE:
                    if uncompressed_size > _MAX_METADATA_BYTES:
                        continue
                    inflated = _inflate(payload, uncompressed_size)
                    if inflated is None:
                        continue
                    payload = inflated
                elif compression != _COMPRESSION_NONE:
                    continue  # heatshrink: used for G-code, not for metadata
                lines.extend(payload.decode("utf-8", errors="replace").splitlines())
    except (OSError, struct.error):
        return lines
    return lines


def parse_bgcode_metadata(path: Path) -> dict[str, Any]:
    """Library-style metadata for a ``.bgcode`` (empty dict when nothing is found).

    The metadata lines are rewritten as the comment lines a text G-code would
    carry and handed to the one parser that already knows every key, so a
    binary file and a text file from the same slicer give the same answer.
    """
    comments: list[str] = []
    for line in read_bgcode_metadata_lines(path):
        key, sep, value = line.partition("=")
        if not sep or not key.strip():
            continue
        if key.strip().lower() == "producer":
            # File metadata names the slicer here; the text format says
            # "; generated by PrusaSlicer ...".
            comments.append(f"; generated by {value.strip()}")
            continue
        comments.append(f"; {key.strip()} = {value.strip()}")
    if not comments:
        return {}
    return parse_gcode_metadata_text("\n".join(comments) + "\n")
