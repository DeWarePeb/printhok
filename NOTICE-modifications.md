# Modification notice (AGPL-3.0 section 5(a))

This repository (`DeWarePeb/printhok`, formerly `DeWarePeb/bambuddy`, branches `main` and `voron`,
shown in the UI as **Printhok**)
is a modified version of [maziggy/bambuddy](https://github.com/maziggy/bambuddy). The upstream
license (AGPL-3.0), copyright and history are kept unchanged.

**Base:** upstream tag `v1.4.1`, `6b98150b` (rebased 2026-12-25; previous bases `2ddb5b51`, just after `v1.4.0`, `d469ee6e`, just after `v1.3.2`, `98ecaf50`, just after `v1.2.5.7`, and `9b2c49d8`, just after `v1.2.5.5`).
**Form:** a rebased patch series, one commit per subject. The complete list of modifications is the
commit range `6b98150b..voron`; every commit touching an upstream file explains the change in its
message.

The backend, the service name (`bambuddy`), the install paths and the HTTP API remain upstream's. The
modifications fall into three groups.

## 1. Klipper / Moonraker support (fork-original)

Printers with `provider = "klipper"` are driven over Moonraker instead of Bambu's MQTT.

- **New:** `backend/app/services/moonraker_client.py` — a Moonraker-backed client duck-typed against
  upstream's `BambuMQTTClient` (same `state: PrinterState`, same methods), polling
  `/printer/objects/query`.
- **New:** `backend/app/services/moonraker_dispatch.py` — unpacks plate G-code from a sliced 3MF and
  uploads it to Moonraker.
- **New:** `backend/app/services/gcode_metadata.py` — reads print time, filament, layers and
  temperatures out of slicer comments in a raw `.gcode` file.
- **New:** `backend/app/services/klipper_archive.py` — fetches the G-code back from Moonraker for
  prints that were started outside Bambuddy.
- **Modified hooks:** `backend/app/services/printer_manager.py`, `print_scheduler.py`,
  `usage_tracker.py`, `backend/app/api/routes/printers.py`, `library.py`,
  `backend/app/models/printer.py`, `backend/app/schemas/printer.py`, `backend/app/core/database.py`
  (column migration), `backend/app/main.py` (no FTPS archive sweep for Klipper printers).
- **Happy Hare MMU:** gates reported as AMS units, gate map written with `MMU_GATE_MAP`, load and
  unload, tool-to-gate map at dispatch, per-tool filament booking.
- **Frontend:** printer type toggle with Moonraker fields, Klipper badge, per-gate MMU slots, a file
  manager over Moonraker with "start on printer".
- Translation keys for the above in all fourteen locales.

### PrusaLink (fork-original)

Printers with `provider = "prusalink"` are watched over a Prusa's PrusaLink HTTP API: status,
pause/resume/stop and an archive with the print file, but no upload or dispatch.

- **New:** `backend/app/services/prusalink_client.py` — a PrusaLink-backed client with the same
  duck-typed surface, polling `/api/v1/status`.
- **New:** `backend/app/services/prusalink_archive.py` — fetches the file being printed back from
  the printer for the archive.
- **New:** `backend/app/services/bgcode_metadata.py` — reads print time and filament out of the
  metadata blocks of a binary G-code (`.bgcode`) file.
- **Modified hooks:** `backend/app/services/printer_manager.py`, `print_scheduler.py`,
  `usage_tracker.py`, `gcode_metadata.py`, `backend/app/api/routes/printers.py`, `firmware.py`,
  `backend/app/schemas/printer.py`, `backend/app/main.py`.
- **Frontend:** a third printer type with a PrusaLink URL and API key, and a PrusaLink badge.

### xTool (fork-original, transport ported from thecodingdad/ha-xtool)

Printers with `provider = "xtool"` are xTool lasers (written for the M2), watched over xTool's V2
protocol: status, the job lifecycle into the archive, pause/resume/cancel and a still from the
overview camera, but no upload, dispatch or temperatures.

- **New:** `backend/app/services/xtool_wsv2.py` — the transport: the TLS WebSocket on port 28900,
  the 10-byte frame envelope with its two CRC-16/ARC sums, the parity handshake with button pairing,
  the heartbeat, and the windowed file download over the `file_stream` socket. **Ported** from the `xtool` Home Assistant integration,
  [thecodingdad/ha-xtool](https://github.com/thecodingdad/ha-xtool)
  (`custom_components/xtool/protocols/ws_v2/protocol.py` and `docs/PROTOCOL.md`), which is under the
  MIT license; its notice is reproduced below.
- **New:** `backend/app/services/xtool_client.py` — a client with the same duck-typed surface on its
  own thread and event loop; maps the laser's modes and job events onto the print lifecycle.
- **New:** `backend/app/services/xtool_camera.py` — the camera routes' picture for a laser: a still
  from its `far` camera, shared for a few seconds, repeated as MJPEG.
- **New:** `POST /printers/xtool/pair`, which waits for the button on the laser and returns the
  pairing token kept in the printer's `auth_token`.
- **Modified hooks:** `backend/app/services/printer_manager.py`, `print_scheduler.py`,
  `usage_tracker.py`, `virtual_printer/mqtt_bridge.py`, `backend/app/api/routes/printers.py`,
  `firmware.py`, `camera.py`, `backend/app/schemas/printer.py`, `backend/app/main.py`.
- **Frontend:** a fourth printer type with the laser's address and a Pair step, an xTool badge, and
  no temperatures on its card.

> MIT License
>
> Copyright (c) 2026 thecodingdad
>
> Permission is hereby granted, free of charge, to any person obtaining a copy of this software and
> associated documentation files (the "Software"), to deal in the Software without restriction,
> including without limitation the rights to use, copy, modify, merge, publish, distribute,
> sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is
> furnished to do so, subject to the following conditions:
>
> The above copyright notice and this permission notice shall be included in all copies or
> substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT
> NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
> NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES
> OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
> CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

## 2. Features ported from vmhomelab/printbuddy

[vmhomelab/printbuddy](https://github.com/vmhomelab/printbuddy) is itself an AGPL-3.0 fork of
Bambuddy. Eleven of its features were reimplemented here against this codebase (not merged):
"print almost done" notifications, per-provider printer subsets, multi-word inventory search, project
progress counts, a combined low-stock and maintenance alert banner, Open Filament Database lookup,
Moonraker subnet discovery, pending spool-to-slot assignments, the Notify (iOS) Live Activity
provider, and the `/tv` kiosk wall.

`backend/app/services/notify_live_activity_client.py` and `notify_live_activity_content.py` follow
Printbuddy's implementation closely; endpoints and field names are identical, with `groupType` changed
from `printbuddy` to `bambuddy` and `iconUrl` omitted.

Per-feature detail, including the files each one touches, is in
[`docs/printhok/features.md`](docs/printhok/features.md).

## 3. Branding

A display name and logo loaded at runtime from `/brand.json`: `frontend/src/brand.ts` (new),
`frontend/public/img/brand.json`, `frontend/public/img/printhok_logo_{dark,light}.svg`. Used by the
sidebar, login, setup, stream overlay and tab title. Upstream's name remains in the backend, the
service, the install paths, the API and the translated strings.
