# Staying current with upstream

The goal of this fork is stated in one sentence: **every upstream release, plus every feature in
[`features.md`](features.md), forever.** This file is how that is done.

Upstream ships roughly four releases a month. Budget one to two hours per sync. Skipping three in a
row is how Printbuddy lost the ability to follow upstream at all — and the reason this repository is a
patch series instead of a divergent fork.

---

## The one rule

**Rebase. Never merge.**

`git merge upstream/main` into this branch is forbidden, not discouraged. A merge preserves the fork's
commits as a tangle instead of a stack, and from then on every subsequent sync re-resolves the same
conflicts. The series must stay a readable list of subjects sitting on top of a clean upstream base —
that is what keeps each conflict small and recognisable.

Corollaries:

- One commit per subject. Never a "misc fixes" commit
- A commit that touches an upstream file explains, in its message, what upstream code it changes
- Never force-push `upstream`. Ever
- `main` and `voron` in this repository always point at the same commit

---

## Repository layout

| Ref | Meaning |
|---|---|
| `upstream` | `maziggy/bambuddy` — read only |
| `printbuddy` | `vmhomelab/printbuddy` — read only, the source for the B series |
| `origin` | `DeWarePeb/printhok` — this fork |
| `voron` | the patch series. The working branch |
| `main` | forced to the same commit as `voron` after every sync, so upstream's installer default branch works |
| `voron-b*` | frozen snapshots from earlier rounds. History only; do not build on them |

`main` deliberately does **not** track upstream `main`. That is what lets
`install.sh --path /opt/bambuddy` install the fork with its default branch.

---

## The sync

### 1. Fetch and look before you rebase

```bash
git fetch upstream --tags
git log --oneline <current-base>..upstream/main
git diff --stat <current-base>..upstream/main -- \
  backend/app/services/printer_manager.py \
  backend/app/services/print_scheduler.py \
  backend/app/api/routes/printers.py \
  backend/app/core/database.py \
  frontend/src/pages/PrintersPage.tsx
```

The current base is recorded at the top of [`features.md`](features.md) and in
[`../../NOTICE-modifications.md`](../../NOTICE-modifications.md); at the time of writing it is
`6b98150b`, tag `v1.4.1` (since 2026-12-25; before that `2ddb5b51`, `d469ee6e`, `98ecaf50` and
`9b2c49d8`).

**Look at `upstream/dev`, not only at `upstream/main`.** This is the part that is easy to get wrong.
Upstream develops on `dev` and moves `main` at release, so `main` can sit still for weeks while the
next version is being built in plain sight. The daily beta tags (`v1.2.6b1-daily.*`) are cut from
`dev`. Watching only `main` means the first time you see a release is the moment you have to rebase
onto it.

The two branches genuinely diverge — this is not a fast-forward relationship — so compare with three
dots, and never rebase onto `dev`. It is a preview, not a base:

```bash
git log --oneline upstream/main...upstream/dev              # what is coming, both directions
git diff --name-only upstream/main...upstream/dev > /tmp/dev.txt
git diff --name-only <current-base>..voron > /tmp/fork.txt
grep -Fxf /tmp/fork.txt /tmp/dev.txt                        # the files the next rebase will fight over
```

*Measured 2026-09-09:* `main` at `9b2c49d8`, `dev` 21 commits ahead of it with 11 commits on `main`
that are not on `dev`. The overlap was 28 files, and the shape of it is worth remembering: the hot
ones are `routes/printers.py`, `print_scheduler.py`, `main.py`, `client.ts` and `PrintersPage.tsx` —
and **all fourteen locale files**, every single time. The fork adds keys to all fourteen and so does
upstream, so locale conflicts are not a sign anything went wrong; they are the standing cost of the
translation work. Resolve them by keeping both sides' keys, then let `check:i18n` prove nothing was
dropped.

Read the upstream log for two things specifically:

- **A feature the fork already has.** If upstream ships, say, its own "almost done" notification, the
  fork's version must be *dropped*, not kept alongside. Delete that commit during the rebase, note it
  in `features.md` under a "landed upstream" line, and let upstream's version win — that is a smaller
  patch series, which is the whole point
- **A change to the printer abstraction.** If upstream adds its own provider concept or a second
  transport, A0 is the commit to reconcile first, before anything else in the series

### 2. Rebase the series

```bash
git checkout voron
git rebase --onto upstream/main <current-base> voron
```

Or onto a specific release tag: `git rebase --onto v1.4.2 6b98150b voron`.

### 3. Resolve

| File | Expect | How |
|---|---|---|
| `frontend/src/pages/PrintersPage.tsx` | The worst one. Both sides edit the card and the add/edit dialog constantly | Resolve by hand. Keep the Bambu path byte-identical to upstream; only the `provider === "klipper"` branches are ours |
| `backend/app/services/print_scheduler.py` | Upstream rewrites large parts of it | Ours is the upload branch plus two skipped FTPS cleanups. Re-apply those against upstream's new shape rather than restoring our old lines |
| `backend/app/api/routes/printers.py` | Frequent | Ours: probe/create/test for Moonraker, PATCH deriving the IP |
| `backend/app/core/database.py` | Frequent — everyone adds migrations | Our migrations are additive. Keep both sides, ours last |
| `frontend/src/i18n/locales/*.ts` | Every release | Keep both key blocks. Fourteen locales; missing keys render as English, they do not crash |
| `README.md`, `NOTICE-modifications.md`, `docs/printhok/*` | Guaranteed, on README | The fork wins: `git checkout --theirs README.md` (in a rebase `--theirs` is the commit being replayed, `--ours` is upstream). Then read upstream's README diff separately for new install flags or requirements worth folding into ours |
| `CHANGELOG.md` | Guaranteed, and huge | Upstream wins: `git checkout --ours CHANGELOG.md` (same reversal). The fork does not write to it — fork changes are recorded in `features.md` |

New files (`moonraker_client.py`, `moonraker_dispatch.py`, `gcode_metadata.py`,
`klipper_archive.py`, `alerts.py`, `tv.py`, `open_filament_database.py`,
`pending_slot_assignment.py`, `notify_live_activity_*.py`, `TvPage.tsx`, `NextSlotAssignment.tsx`,
`brand.ts`) never conflict. That is by design and worth protecting: when a change *can* live in a new
file, put it in a new file.

### 4. Test — on a machine, not on Windows

```bash
./test_backend.sh          # ruff check && ruff format --check, then pytest tests/ -n 30
./test_frontend.sh         # npx tsc && npm run lint && npm run test:run
./test_all.sh              # the above plus test_docker.sh and test_security.sh --full
```

Two things that have bitten before, both worth re-reading before blaming the rebase:

- **`tsc` is the gate that catches a bad port.** The B series passed per-commit checks and still
  produced five type errors when the branches were combined; see B2 in `features.md`. Always run
  `npx tsc` against the *assembled* branch, never only per commit
- **Node runs out of memory on a small box.** `NODE_OPTIONS=--max-old-space-size=1400 npm run build`
  on a 2 GB machine, and make sure no second instance is holding RAM

`test_security.sh` includes a path-join backstop (`test_no_unsafe_path_joins`) and an SSRF
classification test. Fork code has to satisfy both: `api_url` is classified in the SSRF test, and any
new service that builds a path from printer-supplied text needs either the DB-path marker or a real
sanitiser — `klipper_archive.py` needed the latter.

### 5. Publish

```bash
git push --force-with-lease origin voron
git branch -f main voron
git push --force-with-lease origin main
```

`--force-with-lease`, never `--force`. Both branches, every time — if they drift, the documented
install command silently installs an older fork.

### 6. Deploy and verify

```bash
sudo /opt/bambuddy/install/update.sh
```

It snapshots the database, resets to `origin/<branch>`, rebuilds and restarts, and rolls back on
failure. Then check, in this order:

1. `journalctl -u bambuddy -f` shows `Application startup complete` with no traceback
2. `/` returns 200 and the sidebar shows the brand name from `brand.json`
3. A Klipper printer card is connected, with live temperatures
4. `/tv` returns 200, both logged in and with a `?token=` URL
5. A queue dispatch to the Klipper printer uploads and starts

Rollback is `git reset --hard <previous commit>` in the install directory plus a service restart, or
restore the backup ZIP that `update.sh` wrote.

### 7. Record it

Update, in the same commit or immediately after:

- The base commit at the top of [`features.md`](features.md) and in `NOTICE-modifications.md`
- The base badge in `README.md`
- Any feature that upstream absorbed, or any new gap the rebase opened

A sync that is not recorded is a sync nobody can audit next month.

---

## Adding a feature to the fork

1. Check upstream first — `git log upstream/main --oneline --grep=<keyword>` and the upstream issue
   tracker. If it is coming upstream, wait for it
2. If it belongs upstream, send it there. A smaller series is a fork that survives
3. New files over edits to upstream files, every time
4. One commit, subject `<area>: <what> (<id>)`, body explaining the observed behaviour and the change
5. Translation keys in `en` and `nl` at minimum, all fourteen if the string is user-facing and short
6. Tests next to the change; `tsc` and `ruff` clean before it is pushed
7. Add an entry to [`features.md`](features.md) in the same commit — the register is the contract

---

## Health check

Run this before and after any sync. Every line should be true.

- [ ] `git rev-parse main voron` prints the same SHA twice
- [ ] `git rev-parse origin/main origin/voron` matches local
- [ ] No merge commits in the series: `git log --merges <base>..voron` is empty
- [ ] Every feature in `features.md` still has its commit in `git log <base>..voron`
- [ ] `./test_backend.sh` and `./test_frontend.sh` are green on a Linux machine
- [ ] `README.md`, `features.md` and `NOTICE-modifications.md` name the same base commit

---

## Sync log

### 2026-12-25: `2ddb5b51` → `6b98150b` (v1.4.1)

One upstream release: 108 upstream commits, 675 upstream files, 61 of them also touched by the fork.
Done on local branch `rebase-141`. 162 of 164 commits replayed; two dropped because upstream carries
the same change (PapaParse/es-toolkit, the Pillow audit exception). No feature landed upstream.
Seven commits stopped the rebase:

- `main.py` (C4): upstream lists the timelapse directories over one FTPS connection now (#4008);
  the Klipper branch sits in front of it
- `main.py` (Bambu-only steps): `_has_bambu_camera` guards upstream's `wait_for_live_frame` (#4063)
- `PrintersPage.tsx`: upstream's conditional card `onClick` with the laser's drag handlers off
- `config.py` twice (version and repository stay the fork's), `ja.ts` (upstream's プリンター), README

Found after the rebase, by reading upstream's diff rather than by a conflict:

- **Kill switch.** Upstream stops a print whose `subtask_id` stays empty for a minute (#3957). A
  Klipper, PrusaLink or xTool printer never reports one, so with the kill switch on every print there
  would have been stopped. `_is_bambuddy_authorized_print` defers for the fork's clients
- **Timelapses stay on the printer** by default (#2842); see C4 in `features.md`
- **Free filament** (#4011): the fork's own booking uses `spool_usage_cost` now
- **Czech** is a new locale; the fork's 238 keys are in it
- **Password boxes** (#3991): vitest found the four Moonraker and PrusaLink key fields that a password
  manager could still fill in
- **Hardening.** Upstream's two security commits led to a look at the fork's own routes: the login in
  an `api_url` is masked for readers, the Klipper read routes, the history import, the Moonraker
  device list and `/alerts/summary` keep to the caller's printer scope, and `auth_token` is redacted
  from support logs

Worth a look next time: the alert banner and `/farm` show built-in maintenance tasks by their
English name, while upstream's maintenance page translates them since #4052.

Checks in a cloud container (Python 3.11, Node 22, TZ Europe/Amsterdam): ruff, basedpyright (baseline
lock) clean; backend pytest in four shards 26,379 passed, 16 skipped, 2 failed; the two, in
`test_export_date_to_and_speed_mode`, fail the same on a clean `v1.4.1` in that time zone and pass on
both with `TZ=UTC`. SpoolBuddy 189 passed. vitest 7,952 of 7,955: the password boxes above, fixed
since (54 printer page files, 616 tests, green), one date test that fails on clean `v1.4.1` just after
local midnight too, one failure and one stray timer error under load that did not come back alone.
`tsc -b`, eslint, knip, i18n parity, vite build and the browser baseline clean, with `xlsx` 0.18.5 in
place of 0.20.3 (its host was blocked there). A database written by `eddb7c21` with rows in nearly
every table upgraded without losing a value, on SQLite and PostgreSQL 16;
`check_postgres_upgrade.py` found no drift. Not run on a printer, and not on LXC 109.

### 2026-12-15: `d469ee6e` → `2ddb5b51` (v1.4.0 + 4)

One upstream release, v1.4.0 (PR #3961, merged 2026-12-11), plus four commits: 1,110 upstream
commits, 1,340 upstream files, 94 of them also touched by the fork. Done on branch `voron-140` in a
worktree outside OneDrive. 118 of 119 commits replayed; one dropped as empty (`516fcb17`, the ko.ts
comma, already restored while resolving C1). No feature landed upstream, but three came close and
stay, for now:

- **E3 job name vs upstream's queue label (#3847).** Upstream's label is display, filter and the
  archive note; E3 renames the file the printer is handed. Both fields ride in every queue payload
- **B8 vs upstream's SpoolBuddy pending load (#3756).** Upstream's is started by a SpoolBuddy device
  and kept in memory; B8 is started from the inventory and persisted. Upstream also moved slot
  assignment into one service, which B8 could call instead of its own path — worth a look
- **B6 vs upstream's nozzle-temperature range (#3769, #3768).** The spool form has a visible,
  optional range now, sent only when typed or filled from a preset. B6's hidden
  `formData.nozzle_temp_*` fields are gone; the OFDB lookup fills upstream's range through a new
  `onNozzleTemps` prop, as if typed

What needed a hand, beyond locale files and import lines:

- `print_scheduler.py`: upstream's `stall_ip` (#3790) goes into the Bambu branch's `with_ftp_retry`
- `printer_manager.py`: upstream's `on_ams_presence_change` goes into the Bambu client branch only
- `PrintersPage.tsx`: upstream rewrote the AMS card (`cardColumns = max(4, n)`, rack AMS); a Klipper
  MMU now sets `cardColumns` to its gate count. The connection label has four states
  (`connectionState`); Klipper's fault label slots in after "connected". The plate-changer chip
  (#3575) sits before the Klipper firmware badge. Library cleanup after a direct print needs
  upstream's permission check *and* A16's `!fromLibrary`
- `routes/printers.py`: upstream's plates-remaining clamp runs before the Klipper/PrusaLink
  `api_url` → `ip_address` derivation; `_klippy_field` sits next to `_queue_preheat_status`
- `routes/inventory.py`: upstream no longer imports `slot_unlink_grace`, `spool_swaps`,
  `get_spool_move_lock` or `spool_present` there
- `main.py`: upstream's `keep_on_printer` early return comes before C4's Klipper timelapse delete
- `install/update.sh`: upstream's `warn_old_node` (Node 22.12) next to the fork's
  `run_as_service`; every other hunk applied cleanly
- `frontend/index.html`: upstream's `notranslate` meta (#3647) kept, title Printhok
- `check-i18n-parity.mjs`: upstream's new allowed names next to the fork's; `Klipper (Moonraker)`
  is escaped now, as `22ff68ac` meant
- `de.ts`: upstream switched German to "Sie" (#3734); the fork's German keys were already formal
- New gap closed in `81e2a1b0`: upstream's 3D Filament Profiles client sent
  `Bambuddy/<Printhok's version>` as its User-Agent; it sends the fork's now
- `core/config.py`: `APP_VERSION` stays Printhok's own; `GITHUB_REPO` the fork

Found after the rebase, by the gates rather than by a conflict:

- **basedpyright, 9 errors (`66529571`).** Upstream gave `BambuMQTTClient.ams_set_filament_setting`
  three new keyword arguments (`tray_colors`, `tray_ctype`, `then_weight`) and the inventory and
  Spoolman routes pass them. `MoonrakerClient` and `PrusaLinkClient` stand in for that client and
  still had the old signature, so assigning a spool to a Klipper gate or the Prusa slot would have
  raised `TypeError`. pytest stayed green; only the type check saw it. After every sync, diff the
  Bambu client's public method signatures against the fork clients'
- **i18n check 6 (`a61af601`).** Upstream's new hardcoded-text check flagged "PrusaLink"; it is a
  brand name and is on the allow-list now
- **vitest (`403f9d0d`).** The B6 spool-form test mocks the api module and lacked upstream's new
  `getPresetNozzleRange`; the effect threw and unmounted the form

Checks on LXC 109: backend pytest 25,252 passed, 1 timing flake (the ZIP mod-time byte in
`test_filament_setting_overrides_3878`, passes alone 3/3); vitest 7,727 of 7,728, the one failure fixed in `403f9d0d` (its file then 54/54); `tsc -b`,
eslint, knip, i18n parity, vite build, Safari 16 baseline, ruff, basedpyright (baseline lock) clean;
bandit no medium/high, pip-audit and npm audit 0.


### 2026-12-09: `98ecaf50` → `d469ee6e` (v1.3.2 + 3)

Seven weeks and three upstream releases (v1.3.0, v1.3.1, v1.3.2): 565 upstream commits, 1778
upstream files, 103 of them also touched by the fork. Done in a fresh clone outside OneDrive (the
OneDrive checkout's `git fetch` died on `mmap failed`). 101 of 103 commits replayed; two dropped:

- **B9 landed upstream.** v1.3.0 ships native Notify! with Live Activities and Lock Screen widgets
  (`b42d39ff`). Dropped per the rule above. Same table name, different schema: a new migration
  replaces a B9-shaped `notification_live_activities` (see B9 in `features.md`). The B9 keys in
  `3c17d1d7`'s locale hunks went with it; upstream has its own `notify` keys
- **The fork's DOMPurify 3.4.17 bump** is superseded by upstream's 3.5.1 (`d469ee6e`)

What needed a hand, beyond locale files and import lines:

- `schemas/printer.py`: upstream dropped `PrinterResponse.from_orm_with_roi` for `from_attributes`.
  `provider` and `api_url` ride on `PrinterBase`; `chamber_object` and `transport` come from the
  model properties `48918cab` had already added (A6 and #2 got an interim copy until that commit)
- `routes/printers.py`: upstream removed `POST /printers/test` as dead code. The fork keeps it: it is
  the guarded Moonraker/PrusaLink probe with its own SSRF tests, though nothing in the UI calls it —
  a candidate to drop next time
- `print_scheduler.py`: the Bambu upload branch sits inside upstream's new
  `printer_manager.uploading()` guard (#3538); the Klipper branch does not need it
- `routes/notifications.py` (B2): upstream added printer-scoped RBAC for providers. A provider
  narrowed to several printers is in a restricted caller's scope only when every printer is; create
  and update check each id
- `models/notification.py`, `models/smart_plug.py`: upstream moved to `Mapped[]`; the fork's columns
  (`on_print_almost_done`, `printer_ids`, `moonraker_device`) follow
- `PrintersPage.tsx`: upstream's AMS 3H card computes `slotIndexes`; a Klipper MMU overrides the
  count (`klipperSlots`). `PrintModal`: `job_name` added in all four queue payloads
- `App.tsx`: pages are lazy now; `TvPage` and `FarmCommandCenterPage` use `lazyPage`
- `main.tsx`: brand and language are awaited together before the first render
- `firmware.py`: the Klipper branch moved into upstream's new `_printer_update_info`
- `config.py`: `APP_VERSION` stays Printhok's own (`1.0.0b2`); `GITHUB_REPO` the fork
- `mfa.py`: the pyotp 2.12 `ValueError` guard sits around upstream's new counter-based check
- Upstream removed several client wrappers (`searchArchives`, `getSmartPlug`, `getMaintenanceSummary`,
  `patchSpoolmanFilament`, `getCameraStreamUrl`, ...) as dead code; the fork's additions next to
  them were kept, the wrappers not
- Upstream printer *locations* (#2962, with icon and colour) now overlap the fork's farm *fleet
  groups* (B11). Both kept; worth a look whether B11 can sit on locations

### 2026-10-22: `9b2c49d8` → `98ecaf50` (v1.2.5.7 + 5)

Seven weeks and three upstream releases (v1.2.5.6, v1.2.5.7) in one go: 368 upstream commits, 811
upstream files, 83 of them also touched by the fork. All 91 commits of the series replayed, none
dropped. Upstream's README now names a **Notify!** provider, but only as a sponsor line: there is
no provider code upstream, so B9 stays.

What needed a hand, beyond locale files and import lines:

- `routes/settings.py`: upstream replaced the inline boolean-key list with `_BOOL_SETTING_KEYS`;
  the fork's `open_filament_database_enabled` and `pricing_enabled` go into that set now
- `core/database.py`: the B8 migration call sits after upstream's new migrations, its helper after
  upstream's `_migrate_confirm_prompt_body_template`
- `utils/inventorySearch.ts`: upstream's `#id` exact lookup, resolved colour names, material number
  and suppliers, combined with the fork's every-word-anywhere matching
- `notification_service.py` / `main.py`: Notify dispatch and its scheduler next to upstream's new
  photo attachments and Telegram reaction poller
- `firmware.py`: the Klipper branch now runs after upstream's "checks disabled" gate
- MakerWorld moved into `services/model_providers/makerworld/`; the fork's `USER_AGENT` is applied
  in its `http.py`
- `test_bed_jog.py` was rewritten upstream; its `printer_manager` mocks now set
  `is_print_active = False` for the fork's jog guard (E2)
- Upstream's `npm run build` no longer runs `tsc -b`; use `npm run typecheck` as the type gate
