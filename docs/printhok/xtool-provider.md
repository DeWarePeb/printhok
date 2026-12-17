# G1 · An xTool laser is watched over its V2 protocol — design

Status: **built, not yet run against the laser** (2026-12-15). Entry G1 in `features.md`.

## Why

The shop has an xTool M2 (laser + inkjet, model `JS002`). Its jobs are shop work like any print:
they take machine time and power, and Printhok is where machine time, cost and the failure rate are
kept. Home Assistant already reads the M2 (the `xtool` integration, our fork `DeWarePeb/ha-xtool`),
but Printhok never sees it. Same reason PrusaLink (F1) was added.

## Scope — the watching half only, like F1

**In:** connection and pairing, status on the card (idle, sleeping, framing, ready, running, paused,
finished, error), the job lifecycle (start, finish, cancel, error) into the archive with the job's
real duration, pause / resume / cancel, the lid and alarm in the card's raw data. Energy per job
comes for free once the M2's smart plug is linked to the printer in Printhok (see "Smart plug").

**Out, on purpose:** sending jobs (the M2 takes `.xf` projects from xTool Studio, not G-code), the
camera (needs the `file_stream` channel; built later as G2, see `features.md`), inkjet levels, laser
settings, accessories, firmware updates. A route that was never taught about this provider gets
`False` through the same `__getattr__` fall-through as the PrusaLink client.

## The device side (from `DeWarePeb/ha-xtool` `docs/PROTOCOL.md`, MIT)

- `wss://<ip>:28900/websocket?id=<session>&function=instruction`, self-signed TLS, `Origin:
  atomm://renderer`. Every JSON payload in a 10-byte envelope: `BA BE`, 3-byte length, type `4`
  (JSON), CRC-16/ARC of the payload, CRC-16/ARC of the header.
- Requests `{type:"request", method, url, params, data, timestamp, transactionId}`; replies
  `{type:"response", code, transactionId, data}`. Heartbeat `GET /v1/user/ping` with the fixed
  `transactionId` 65510 every 3 s, the socket counts as dead after 11 s without the answer.
- **Pairing.** First frame is `GET /v1/user/parity` with `userID`, `userKey` (base64
  `makeblock-xtool`), `timezone` and the stored `token`. Code `0` gives a `sessionToken` (sent as a
  top-level field on every later frame) and possibly a new permanent `token`. Code `406` means a
  button press is needed: poll `GET /v1/user/auth-status` once a second until `0` (with the token),
  `410` (the device stopped waiting, ~15 s) or `409`/`503` (blocked).
- Status: `POST /v1/platform/device/state/sync` → `{curMode:{mode, subMode, taskId}}`, modes
  `Idle`, `Sleep`, `WorkReady`, `WorkPlay`, `WorkPause`, `WorkCancel`, `WorkDone`, `Error`,
  `Initial` (and older `P_*` aliases). The same arrives as a `REPORT` push on
  `/v1/platform/device/state`.
- Job events: `NOTIFY` / `NOTIFY-RECORD` frames whose `data` is a list of `{name, content}`; name
  `/v1/platform/device/process`, `content.action` ∈ `start`, `ready`, `pause`, `resume`, `cancel`,
  `finish`. The device reports **no elapsed time and no file name** during a job; after it,
  `GET /v1/project/process/statistics` → `singleTime` is the finished job's seconds.
- Control: `POST /v1/project/device/control` with `params {action: START|PAUSE|RESUME|CANCEL}`.
- Lid `GET /v1/project/peripheral/lid` → `{state: bool}`; alarm push `/v1/platform/device/alarm`.

## Two things learned from the HA integration that shape this

1. **Pairing is blocked while another client polls.** While the device waits for its button it
   reports mode `SecureConfirm`; any request from another connected client ends the pairing with
   `503 device is busy` (measured upstream, PR thecodingdad/ha-xtool#101). Home Assistant polls
   every 5 s. So: **pairing Printhok needs Home Assistant's xTool entry disabled for that minute**,
   and Printhok itself skips its polls while the mode is `SecureConfirm` (up to 20 s) so it does
   not block xTool Studio or HA pairing later.
2. Each client pairs on its own and keeps its own token. Printhok stores its token in the printer
   row's `auth_token` (the column PrusaLink keeps its API key in). If the device forgets it (reset),
   the card says "pairing required" and the printer is paired again from the edit dialog.

## Printhok side

| Piece | Where | Notes |
|---|---|---|
| Transport | `services/xtool_wsv2.py` (new) | Frame codec, async connection (aiohttp), parity + pairing, request/response by `transactionId`, heartbeat, push callback. No Printhok types: unit-testable on its own. Ported from the fork of ha-xtool, MIT, credited in `NOTICE-modifications.md`. |
| Client | `services/xtool_client.py` (new) | `BambuMQTTClient` surface, as `PrusaLinkClient`. Own thread with its own event loop (the `moonraker_stream.py` pattern). Polls `state/sync` every 5 s, the lid every 5 s, statistics every 30 s and right after a job; pushes update between polls. |
| States | client | `WorkPlay`→`RUNNING`, `WorkPause`→`PAUSE`, `WorkDone`/`finish`→`FINISH`, `Error`→`FAILED`, `WorkReady`/framing→`IDLE` with the phase in raw data (framing is not a job), `Idle`/`Sleep`/`Initial`/`SecureConfirm`→`IDLE`. |
| Lifecycle | client | Start on `RUNNING` (or the `start` event, whichever first); end on leaving `RUNNING`/`PAUSE`: `finish` → completed, `cancel` → **aborted** (someone stopped it, as PrusaLink's STOPPED), `Error` → failed. `actual_time_seconds` = `singleTime` when the statistics deliver it, else the wall clock. Job name `<model> · <head power> · <dd-mm HH:MM>` (the power only when `laser-head/info` names one; server-local time) — the device reports no file name. The `taskId` is the job's `subtask_id`, which is what a restart matches the archive on. |
| Identity | `schemas/printer.py` | `provider: "xtool"`, `api_url` = `http://<ip>` through the LAN-tier guard (A14), serial `XTOOL-<host>` like `PRUSALINK-<host>`. No access code. |
| Pairing | `routes/printers.py` | `POST /printers/xtool/pair {address}`: opens the connection, waits up to 60 s for the button, returns `{token, serial, firmware, name}`. The add dialog calls it, then creates the printer with the token. |
| Hooks | `printer_manager.py`, `main.py`, `print_scheduler.py`, `routes/camera.py`, timelapse | Same places PrusaLink hooks in: build the client; no FTPS on print start (fallback archive, no file to fetch); the scheduler refuses dispatch with a reason; the camera routes treat it as a printer without a built-in camera (G2 adds the snapshot); no timelapse. No filament: the archive has none, the usage tracker books nothing (no tray). |
| UI | `PrintersPage.tsx`, `api/client.ts`, `utils/tvMode.ts`, 15 locales | A fourth provider button "xTool"; the form asks the address and shows a "Pair" step with the instruction to disable HA's xTool entry and press the button. The card shows no temperatures. |

## Smart plug

The M2's Zigbee plug (`0xa4c13850d78cfc63`, ex-"Stekker Henk", unlinked from the Voron) can be linked to the xTool printer so each
job gets its energy and cost. **Its auto-off must stay off**: a power cut mid-job ruins the
workpiece. Linking is a user action in the UI after G1 runs; this design changes no plug settings.

## Tests

- Unit: frame codec against frames captured by the HA integration (CRC, split frames, resync on a
  bad CRC); parity outcomes (0 with token, 406 then auth-status 0, 410, 503); mode mapping;
  lifecycle sequences (start→finish, start→cancel, error, reconnect mid-job = running observed, not a
  new start); `SecureConfirm` pauses polls.
- A fake device (aiohttp test server speaking the envelope) for the client end to end.
- Hardware: the M2 at 192.168.2.42, firmware 40.141.015.01.ht02, on LXC 109 in a test checkout.
