# AVCardTool - Architecture

## Overview

AVCardTool merges two tools into one modular system:

1. **Flight Data Processor** — Processes flight logs and uploads to tracking services.
2. **Navigation Database Updater** — Downloads and installs Garmin aviation databases.

## Design Goals

1. **Modular Architecture**: Separate concerns to allow independent development.
2. **Manufacturer-Agnostic Flight Data**: Support multiple avionics manufacturers.
3. **Upstream Contribution**: Keep Garmin navdata code separate for potential upstreaming.
4. **Reliable Deployment**: Isolated Python environments for Linux/Raspberry Pi.
5. **Unified CLI**: Single command-line interface with subcommands.

## Project Structure

```
avcardtool/
├── src/avcardtool/
│   ├── core/                  # Config, logging, utilities
│   ├── flight_data/           # CSV parsing, analysis, uploaders
│   │   ├── analyzers/         # Hobbs, Tach, OOOI, flight detection
│   │   ├── processors/        # Garmin G3X CSV processor
│   │   └── uploaders/         # CloudAhoy, FlySto, SavvyAviation, etc.
│   ├── notifications/         # Event delivery (see NOTIFICATIONS_DESIGN.md)
│   │   ├── manager.py         # fan-out, retry, rate limiting; never raises
│   │   ├── events.py          # pipeline results → NotificationEvent
│   │   └── backends/          # email (SMTP); registry is pluggable
│   ├── firmware/              # Avionics software: registry, catalog, packages, cards, cycle, auto, state, confirm_server
│   └── navdata/
│       └── garmin/
│           ├── auth.py        # SSO + OAuth login flow
│           ├── api.py         # flyGarmin REST API client
│           ├── taw_parser.py  # TAW archive extraction
│           └── sdcard.py      # SD card detection and writing
├── systemd/                   # udev rules + systemd units (services, timers)
├── install.sh                 # Install/upgrade script
├── package_deb.sh             # .deb packaging
└── .github/workflows/         # Release CI (wheel + .deb)
```

## Deployment

### Installation

AVCardTool installs into a per-user virtual environment at `/opt/avcardtool/venv`,
with a symlink at `/usr/local/bin/avcardtool`. Only two components require root:

- **udev rules** (`/etc/udev/rules.d/99-avcardtool-sdcard.rules`) — triggers on SD card insertion
- **systemd units** (`/lib/systemd/system/avcardtool-*`) — on-insert processor/navdata services, daily navdata-check timer, weekly self-update timer, and the firmware confirmation-link server (`avcardtool-confirm.service`, only when `firmware.confirm_url` is set)

Everything else lives in user-space:

| Path | Purpose |
|------|---------|
| `~/.config/avcardtool/config.json` | User configuration |
| `~/.local/share/avcardtool/` | Data, logs, Garmin tokens, firmware cache and per-card firmware state (`firmware/`) |
| `/opt/avcardtool/venv/` | Python virtual environment |

### Updates

`avcardtool self-update` re-installs from the tagged GitHub release using pip's
`git+https://` syntax — no PyPI involvement. The version is embedded in
`src/avcardtool/__init__.py` and managed by `bump-my-version`. Pushing a version
bump to `main` triggers the release CI, which builds a wheel and a `.deb`.

## Data Flow

### SD Card Insertion (Automatic)

1. **udev** detects a `vfat` block device and starts systemd service instances.
2. **systemd** executes `avcardtool auto-process /dev/sdX` and
   `avcardtool navdata auto-update /dev/sdX`.
3. **Flight Data**: deduplicates files, analyzes logs (Hobbs/Tach/OOOI), uploads.
4. **Navdata** (if `auto_download: true`): checks for newer cycles, downloads and writes to card.
5. **Firmware** (in the same `navdata auto-update` run, after navdata; see Firmware Updates): a
   restore pre-step runs before navdata, the firmware post-step after it.
6. **Notifications** (if enabled): a summary email is sent with the final
   times/stats and any databases or firmware installed.
7. **Card access** (`core/card_access.py`, below): each job unmounts the card when it is done with it;
   the last job to finish sends one "safe to remove" / "do NOT remove yet" email.

### Daily Re-Check (Cards Left Inserted)

`avcardtool-navdata-check.timer` runs `avcardtool navdata auto-update`
(no device argument — scans every inserted FAT32 card, mounted or not) daily at ~03:00
with `Persistent=true` and a randomized delay. Because auto-update is
idempotent, quiet days cost one aircraft API call; when a new cycle is
published, the card in the reader is updated overnight and a
`navdata_updated` email announces it. Failures — most importantly an
expired Garmin login, which would otherwise stop updates silently —
produce ERROR notifications (auth alerts rate-limited to one per 24h). Flight log, navdata and
firmware failures are sent once a day per failed step (`REPEAT_SUPPRESSED_EVENTS` in
`notifications/manager.py`; the step is the message up to its first ": ", see `failure_step`). Before it talks to flyGarmin the run waits
up to `network_wait_seconds` for Garmin's hosts to resolve, as the flight log job does for its upload
services, so a card read at boot does not fail on DNS. The firmware step runs at the end of the same run.

### Card Access, Unmounting and the "Safe to Remove" Email

`core/card_access.py` is the only way the unattended jobs (`auto-process`, `navdata auto-update`
and its firmware steps) touch a card. Interactive commands (`navdata install`, `firmware install`)
only take the card lock.

- **One run, many cards.** A job opens a `CardRun` (a context manager) and registers each card with
  `run.card(device, volume_id)`. `card.access()` takes the card's exclusive lock
  (`<data_dir>/cards/<dev>.lock`, `flock`, so a killed process loses it) and gives `inspect()` (a
  read-only mount) or `writable()` (a fresh read-write mount). Leaving the `with` block unmounts
  the card. Downloads and uploads happen between two accesses, with the card unmounted. `free_first()`
  orders cards so that one busy card does not hold up the others; a failure on one card is reported
  and the run goes on.
- **Unmounting.** `udisksctl unmount` (then `umount`), retried while busy (1, 2, 4, 8 s), never lazy
  or forced. Only mounts below `/media` or `/run/media` are touched: a disk mounted elsewhere is the
  user's. A card that stays busy is reported. `CardRun` exits on any ending: normal end, exception,
  `sys.exit`, and SIGTERM (turned into `KeyboardInterrupt`).
- **Is it still the same card?** Each card is pinned to the kernel's `diskseq` for the device (a new
  medium or a reader reset gets a new one), its FAT volume ID (ioctl) and the kernel mount ID. Before a
  write, all must still match; otherwise nothing is written. A read-write mount whose medium changed
  is *not* unmounted: flushing it could write the old card's cached data onto whatever is in the reader
  now. The email explains how to check and unmount it by hand. A read-only mount is simply unmounted.
- **Damaged cards.** If the kernel made a read-write mount read-only (filesystem errors), the card is
  not remounted read-write; it is reported as possibly damaged. A card that mounts only read-only is
  reported as write-protected or damaged. Mounting is retried only for transient udisks errors
  (timeouts, device not known yet), never with `mount(8)` as a fallback.
- **One email per insert.** Each job also holds a shared lock on `<dev>.jobs` and files a report in
  `<dev>.json`. When a job finishes, it unmounts, files its report, and tries to take that lock
  exclusively. Only the last job gets it. That job unmounts again if needed, merges every report
  (including "stopped unexpectedly" for a job that crashed or was killed), and sends
  `card_safe_to_remove` or, if the card could not be unmounted, `card_do_not_remove`. Mail is sent
  only after the unmount, and a mail failure is logged, never raised. An insert job that finishes
  first waits up to 30 s (`PARTNER_WAIT`) for the other udev job to start, so the email is not sent in
  between. Scheduled runs mail only if they wrote or could not unmount. A repeat of the same news for
  the same card is not sent when the reader's count of timed-out commands (SCSI `iotmo_cnt`) has
  risen since the last message: the reader hung on the card and reset, and the card never left it,
  however long ago that was. Without such a count, a repeat within 10 minutes of the last one
  (`REPEAT_QUIET`, at most an hour of such repeats) is not sent. Beyond that, a card that is read
  again (a reset, a re-insert, or a failing card that read fine this time) but had nothing done to
  it is announced at most once a day, unless the last message said "do NOT remove". A card that
  was written to, had logs read or databases updated, or has a new problem is always announced. Bad news (problems, or a card that could not be unmounted) is
  sent once per card and then once a day (`REPEAT_BAD_WINDOW`) while nothing new was done and
  every step that failed was already reported: a failing card left in a reader at an unattended
  hangar is read again on every reader reset and would otherwise send a "check it" or "do NOT remove"
  every few minutes. Steps, not whole messages, are compared (`failure_step`: the text before the
  first ": ", reader names and counts left out, "could not be unmounted" as one more step), because
  such a card fails for a different reason each time ("target is busy", "Timeout was reached", an
  I/O error, "not a mountable filesystem").
- **The card's message is the only one about it.** A job's ERRORs while it handled a card become
  problems of that card (`Card.take_errors`), so they go out in its "check it" / "do NOT remove"
  message and the job sends no `processing_error`, `navdata_update_failed`, `firmware_update_failed`
  or `navdata_updated` of its own about that card (`CardRun.unreported`). Scheduled runs therefore
  also mail a card when they found problems. With `card_safe_to_remove` turned off in
  `notifications.events` the jobs send their own messages as before (`card_messages_on`).
- **Failing cards rest.** A card whose visits failed `FAILING_RUNS` (3) times within a day is left
  alone by the unattended jobs until a day after the last failure (`CardRun.resting`); the message
  for the third failure says so and suggests replacing the card. Commands typed by hand still go
  ahead. Each reader reset restarts the jobs, so without this a dead card is retried all day.
- **Boot.** Cards already in a reader at boot start their jobs early. The units wait for
  `udisks2.service` and `polkit.service`, and a mount polkit refuses (`NotAuthorizedCanObtain`, its
  rule for the service user not loaded yet) is retried like a udisks timeout.
- **Killed jobs.** Every unit has `ExecStopPost=-avcardtool cards release-abandoned`, which unmounts
  cards whose jobs are all gone and sends the email they could not.
- **Dry run** changes nothing: it only undoes a read-only mount it made itself and records no state.

### Manual Navdata Update

```
avcardtool navdata login
avcardtool navdata list-databases
avcardtool navdata download
avcardtool navdata install <file.taw> [/media/sdcard]
```

## Garmin Navigation Database Download Flow

### Background — What Garmin's Own Client Does

Garmin Aviation Database Manager (the desktop app) communicates with
`https://fly.garmin.com/fly-garmin/api/`. Traffic observed via Fiddler shows
the following sequence:

#### 1. Authentication (SSO + OAuth)

```
GET  https://sso.garmin.com/sso/signin
     ?clientId=FLY_GARMIN_DESKTOP
     &embedWidget=true
     &gauthHost=https://sso.garmin.com/sso
     &service=https://fly.garmin.com
     ...
     → 200 HTML page with CSRF token in hidden input

POST https://sso.garmin.com/sso/signin  (same params)
     body: username=..., password=..., _csrf=...
     Origin: https://sso.garmin.com
     → 200 HTML "casEmbedSuccess" page containing:
         var response_url = "https:\/\/fly.garmin.com?ticket=ST-xxxxx";
         var service_url  = "https:\/\/fly.garmin.com";

POST https://services.garmin.com/api/oauth/token
     body: grant_type=service_ticket
           client_id=FLY_GARMIN_DESKTOP
           service_url=https://fly.garmin.com
           service_ticket=ST-xxxxx
     → { "access_token": "...", "refresh_token": "...", "expires_in": 3600 }
```

The Bearer token is then used for all subsequent flyGarmin API calls.
Tokens are refreshed with `grant_type=refresh_token` before expiry.

#### 2. Fetch Aircraft + Available Databases

```
GET /aircraft/
    ?withAvdbs=true
    &withJeppImported=true
    &withSharedAircraft=true
    Authorization: Bearer <token>
    → [ Aircraft ]
        └─ devices: [ Device ]
             device.id         (used in unlock call)
             device.systemId   (hardware identifier)
             └─ avdbTypes: [ AvdbType ]
                  avdbType.name   (e.g. "NavData", "Terrain", "Obstacle")
                  avdbType.status (Latest | Expired | NotInstalled)
                  └─ series: [ Series ]
                       series.id
                       series.region.name
                       series.installableIssues: [ Issue ]  ← entitled to write to card
                       series.availableIssues:   [ Issue ]  ← exists on server
```

An `Issue` has a `name` (cycle identifier, e.g. `"2603"` or `"20T1"`),
`effectiveAt`, `invalidAt`, and `rev`.

#### 3. Create a Batch-Update Session

Rather than downloading databases one at a time, Garmin's client batches them:

```
POST /batch-updates/
     Authorization: Bearer <token>
     Content-Type: application/json
     body: {
       "garminDatabases": [
         {
           "seriesID": 1298,
           "issueName": "20T1",
           "authorizedDeviceIDs": [12345],
           "subregionIDs": []
         },
         ...
       ]
     }
     → { "launchURL": "https://fly.garmin.com/...?id=<batch-uuid>", ... }
```

The `batch-uuid` is the session identifier for all subsequent calls.

#### 4. Retrieve the Full Update Plan

```
GET /batch-updates/<batch-uuid>/
    Authorization: Bearer <token>
    Accept: application/vnd.garmin.fly.batchupdate+json;v=5
    → full plan: which databases go to which device/card,
                 file lists, removable paths, etc.
```

#### 5. Unlock Each Database

For each database in the batch, Garmin sends an unlock request using the **batch
session authorization** (not the Bearer token):

```
GET /avdb-series/<seriesID>/<issueName>/unlock/
    ?deviceIDs=<device.id>
    &cardSerial=<sd-card-volume-serial>
    Authorization: BatchUpdate id="<batch-uuid>"
    → { "files": [...], "unlockCodes": [...], "unlockData": [...] }
```

(The response carries more than an unlock code: for some avionics it lists
license files to install and where each database goes — see
[Writing a Card the Way GADM Does](#writing-a-card-the-way-gadm-does).)

Note: `cardSerial` is the volume serial number of the SD card (obtainable on
Linux via `lsblk -o SERIAL` or by reading the FAT32 volume ID bytes).

#### 6. Fetch File List

```
GET /avdb-series/<seriesID>/<issueName>/files/
    → {
        "issueType": "TAW",
        "totalFileSize": 123456789,
        "mainFiles": [
          { "url": "https://avdb.garmin.com/dg3xt-us-26D2.taw",
            "fileSize": 123456, "destination": "Garmin/terrain/" }
        ],
        "auxiliaryFiles": [
          { "url": "https://avdb.garmin.com/006-D3497-XX-2603-1/SECT/SECT_N18W066.jnx",
            "fileSize": 9876, "destination": "Garmin/charts/sectional/" }
        ],
        "removablePaths": ["Garmin/terrain/..."]
      }
```

#### 7. HEAD then GET Each File

For every file in the list, Garmin's client first sends a `HEAD` request to
confirm the file is accessible and to obtain the authoritative content length,
then follows with a `GET` to stream the bytes:

```
HEAD https://avdb.garmin.com/dg3xt-us-26D2.taw
     User-Agent: Garmin Aviation Database Manager/25.10.23 (win32 10.0.26200 - ia32)
     (no Authorization header)
     → 200 OK, Content-Length: 123456

GET  https://avdb.garmin.com/dg3xt-us-26D2.taw
     (stream to disk)
```

Files are served from `avdb.garmin.com` — a separate host from the API.
**No `Authorization` header is sent for downloads.** Access is controlled
server-side: the `unlock` call earlier in the session registers the device +
card serial, and the server grants download access for that session.

#### File Naming Convention

TAW filenames encode the database type, device model, region, and cycle:

```
<type-prefix><device>-<region>-<cycle>.taw

Examples:
  dg3xt-us-26D2.taw      d=terrain,  g3xt=G3X Touch, us=US, cycle 26D2
  bg3xt-us-26B2.taw      b=basemap,  g3xt=G3X Touch, us=US, cycle 26B2
  cg3xt-us-2603.taw      c=charts,   g3xt=G3X Touch, us=US, cycle 2603
  jg3xtva-us-2603.taw    j=jeppesen, g3xtva=G3X Touch VA,   cycle 2603
```

JNX raster chart files are distributed as individual tiles under a
part-number directory tree:

```
006-D3497-XX-2603-1/
├── SECT/     SECT_N18W066.jnx   ← VFR sectionals, tile named by lat/lon
├── HI/       HI_ALASKA_W.jnx    ← IFR hi-altitude enroutes
└── HELI/     HELI_N30W102.jnx   ← Helicopter charts
```

HIF (`.hif`) files are single-file helicopter information databases:
```
006-D3497-15-2603.1.hif
```

### What AVCardTool Does

AVCardTool mirrors this flow exactly:

| Step | Garmin Client | AVCardTool |
|------|--------------|------------|
| Auth | SSO → service ticket → Bearer token | `GarminAuth.login()` in `auth.py` |
| Token storage | In-memory / app storage | `~/.local/share/avcardtool/garmin_tokens.json` |
| Token refresh | Automatic via refresh token | `GarminAuth._refresh_tokens()` |
| List aircraft | `GET /aircraft/?withAvdbs=true` | `FlyGarminAPI.list_aircraft()` |
| Batch session | `POST /batch-updates/` | `FlyGarminAPI.create_batch_update()` |
| Update plan | `GET /batch-updates/{id}/` + v5 Accept header | `FlyGarminAPI.get_batch_update()` |
| Unlock | `GET /unlock/` with `BatchUpdate id=` header | `FlyGarminAPI.unlock(batch_id=...)` |
| File list | `GET /files/` | `FlyGarminAPI.list_files()` |
| HEAD check | `HEAD avdb.garmin.com/<file>` (no auth) | `FlyGarminAPI.check_file()` |
| Download | `GET avdb.garmin.com/<file>` stream | `FlyGarminAPI.download_file()` |
| Install | TAW extraction + unlock licenses + `feat_unlk.dat` | `navdata install` in `cli.py`, `taw_parser.py`, `feat_unlk.py` — see [Writing a Card the Way GADM Does](#writing-a-card-the-way-gadm-does) |

**Fallback behavior**: If `POST /batch-updates/` fails (network error, API change),
`avcardtool navdata download` falls back to direct Bearer-token unlock
(`Authorization: Bearer <token>`) for each database individually.

### File Formats

| Extension | Description | How AVCardTool handles it |
|-----------|-------------|--------------------------|
| `.taw` | Transfer Archive for Windows — main Garmin db format | `taw_parser.py` extracts to SD card |
| `.jnx` | Raster chart tile (sectional, hi/lo enroute, heli) | Copied directly to SD card at `destination` path |
| `.hif` | Helicopter Information File | Copied directly to SD card at `destination` path |

TAW is Garmin's proprietary container format. Files have a typed header
identifying the database and region, followed by compressed content.
The `destination` field in the `files/` API response specifies the target
subdirectory on the SD card (e.g. `Garmin/terrain/`).

## Writing a Card the Way GADM Does

`avcardtool navdata install` (and the `auto-update` / `update` commands that call
it) reproduce what Garmin's Aviation Database Manager (GADM) writes. Everything
below was verified byte-for-byte against GADM-written G3X Touch and GTN 6XX Xi
cards unless marked *unverified*.

### The unlock response decides what else gets installed

`GET /avdb-series/<series>/<issue>/unlock/?deviceIDs=<id>` is called for every
database, with the Bearer token. The response (probed 2026-11) is:

```
{ "files":       [ {url, destination, sendAuthorization, hidden}, ... ],
  "unlockCodes": [ {deviceID, unlockCode, gma, gca} ],
  "unlockData":  [ {avdbType, avdbTypeVersion, featureUnlockSlot,
                    featureUnlockFlag, featureUnlockFilename}, ... ] }
```

| Device / database | `files` | `unlockData` |
|---|---|---|
| G3X Touch, every database | `[]` | `[]` |
| GTN 6XX Xi navigation data (`jg600a-*.taw`) | `avtn_db.bin.sff`, `nav_db2.bin.sff`, `ldr_sys/grm_feat_key.zip` | v1 slot 0 `ldr_sys/avtn_db.bin`; v2 slot 14 `ldr_sys/nav_db2.bin` |
| GTN 6XX Xi terrain (`tgtn-*.taw`) | `trn.dat.sff`, `ldr_sys/grm_feat_key.zip` | v2 slot 2 flag 1 `trn.dat` |

No device is special-cased. `_unlock_for_install()` downloads whatever `files[]`
lists (the `.sff` files are signed per unit by Garmin and cannot be generated
locally) and the install copies each to its `destination` as a plain file. A
device whose unlock lists nothing (G3X) installs exactly as before.

- The bearer token is sent only to `https://*.garmin.com` URLs
  (`FlyGarminAPI.download_unlock_files`); `destination`s containing `..` are rejected.
- Licenses are per unit, so they are **never cached**. Every cache hit unlocks
  again for the card's device (`_manifest_entries_from_cache`).
- A TAW whose header `database_type` differs from the card's (GTN nav data is
  `jg600a-*`, header 0x01F2, on a 0x0402 card) is only installed if its unlock
  brought licenses. Without licenses such a file is left out when the issue also lists a
  TAW for the card's own family (G3X Touch 2612 lists `jg3xtva-*` and `jg3xa-*`, header
  0x02EA). When the issue has no TAW for the card's own family, Garmin's list is trusted if the
  unlock answered without licenses (G3X Touch 2613 lists only `jg3xa-us-2613.taw`): the file is
  installed and signed with the card's avionics type, as any other TAW. Only when the unlock
  failed does the run report an error (`_drop_foreign_taws`, `_missing_licenses_message`). Not yet
  compared with a GADM-written 2613 card: check the display after the first such install.

### Where TAW regions go

A TAW region is only a numeric id; the default path per id is
`taw_parser.TAW_REGION_PATHS`. `unlockData[].featureUnlockFilename` names the files
Garmin writes, but not which region feeds which (the 4 "unknown" header bytes of a
region carry no version; checked against real TAWs). `_licensed_region_paths()`
therefore pairs them: regions whose default path is already named by the unlock keep
it, and the remaining names (ordered by `avdbTypeVersion`) take the remaining regions
(ordered by id). For the GTN nav TAW this sends region 0x01 to `ldr_sys/avtn_db.bin`
and region 0x02 to `ldr_sys/nav_db2.bin`; for GTN terrain nothing is overridden
(region 0x23 is already `trn.dat`). The result is stored as `region_paths` in the
manifest entry and passed to `TAWExtractor.extract_to_directory(region_paths=...)`.

### feat_unlk.dat

913-byte slots, one per database, at `featureUnlockSlot * 913`. Each holds the
encoded volume serial, the database file's embedded CRC and the avionics System ID,
signed with the card's product code (`security_id`, e.g. 0x0402 GTN, 0x06BF G3X).

| Slot | Offset | Feature | Files |
|---|---|---|---|
| 0 | 0 | NAVIGATION | `ldr_sys/avtn_db.bin` (+17 preview bytes) |
| 1 | 913 | (not seen on any card) | |
| 2 | 1826 | TERRAIN | `terrain_9as.tdb`, `trn.dat` |
| 3 | 2739 | OBSTACLE | `terrain.odb`, `obstacle.odb` |
| 4 | 3652 | APT_TERRAIN | `terrain.adb` |
| 6 | 5478 | SAFETAXI | `safetaxi.bin` |
| 7 | 6391 | FLITE_CHARTS | `fc_tpc/fc_tpc.dat` |
| 8 | 7304 | BASEMAP | `bmap.bin` |
| 9 | 8217 | AIRPORT_DIR | `fbo.gpi` |
| 12 | 10956 | SECTIONALS | `rasters/rasters.xml` |
| 14 | 12782 | NAV_DB2 | `ldr_sys/nav_db2.bin` (GTN) |

Slots GADM wrote for another device on the same card are left alone (their System
ID stays that device's). After installing, `_check_unlock_slots()` compares the
unlock's `featureUnlockFilename`/`featureUnlockSlot` with this table and **warns**
when a file the unlock names has no slot layout here (new avionics or database) or a
different slot: the file and its licenses are still installed, but its slot can't be
written, so the display may reject it.

### Other card files

| File | Written as | Attributes (GADM) |
|---|---|---|
| database files extracted from a TAW (`avtn_db.bin`, `nav_db2.bin`, `terrain.odb`, `trn.dat`, `fc_tpc.*`, `rasters.xml`, ...) and `feat_unlk.dat` | raw region data | hidden + system + read-only |
| `.gadm.meta` | JSON; `gadmAvionicsName` is the card's device name; `gadmLastInstalled` is UTC ("GMT+0000") | hidden + read-only |
| `.evidf.dat` | 4 bytes, encoded volume serial | plain |
| `.sff` licenses, `ldr_sys/grm_feat_key.zip` | verbatim from the unlock response | plain |
| `.jnx` tiles, `rasters.hif` | copied from the download | plain |
| `Garmin/GarminDevice.xml` | never touched (the display owns it; GADM doesn't update it either) | |

Attributes are applied with `fatattr` on Linux/FAT (`taw_parser._set_garmin_data_attrs`
and friends); on non-FAT filesystems (tests, scratch dirs) they are skipped.

### Unseen avionics: what generalizes and what doesn't

Works for any avionics Garmin serves the same way, with no code change: the card's
`database_type` comes from `avionics.txt`, the `feat_unlk.dat` navigation slot or the
manifest; the device is matched through `/device-models/`; licenses, their
destinations and the extra database filenames all come from the unlock response.

Still hard-coded (see the TODO list in `GTN_NAVDATA_NOTES.md`): the slot layout and
feature bits above (`feat_unlk.Feature`), the default region paths, and the file
attributes. A new database type therefore installs with a warning until its slot is
added, and it should be checked against a GADM-written card first.

## Firmware Updates

`avcardtool/firmware/` handles avionics *software* (not databases). `registry.py` lists the
products (`g3x_touch`, `gtn_xi`: Garmin page URL, package kind, how to read the installed version);
nothing else is per device.

- `catalog.py` parses Garmin's public `download_details.jsp?id=...` pages (version in the
  `software version N` heading, date, the one `.zip` link, release notes). Only https links on
  `garmin.com` are accepted. The page ids are stable: Garmin edits the same page for a new version.
- `packages.py` downloads (HEAD, `.part`, rename), validates the zip and builds
  `<data_dir>/firmware/<product>/<version>/image/` (exactly the tree for the card root) plus
  `package.json` (files, sizes, sha256; written last, so it marks a complete package).
- `cards.py` decides per card and writes with fsync and sha256 read-back; `cycle.py` is the
  database-card cycle (below). `auto.py` is the unattended run. `navdata auto-update` (`cli.py`) runs
  it in this order: restore pre-step (`run_restore_pass`), navdata, then the firmware post-step
  (`_run_firmware_step`, on every exit path, never raising). `state.json` makes "new version" notify once.

Two package kinds:

| Kind | Package | Card result |
|------|---------|-------------|
| `gcd_folder` (G3X Touch) | zip with `Garmin/*.GCD` + `Instructions.txt`; unsigned, no per-unit data | `Garmin/*` copied into `<card>/Garmin/`; the display asks the pilot to confirm on power-up. The installed version is the `software_version` in the first line of the newest `data_log/*.csv` |
| `copy2card` (GTN Xi) | zip with a 7-Zip self-extractor `.exe` plus the service bulletin PDF | the extracted tree replaces the card root |

**Copy2Card finding.** Garmin's GTN installer is Copy2Card: a PE stub, a `;!@Install@!UTF-8!` config
(`RunProgram="Copy2Card.exe"`), then a 7z archive. The archive holds `Copy2Card.exe`,
`updateinfo.xml` (`<RootDirPath>Root</RootDirPath>`, `<EraseDestination>true</EraseDestination>`;
the case differs from the real `root` directory) and the `root/` tree. Copy2Card erases the card and
copies that tree to its root; nothing is signed per unit. We do the same without running the exe:
find the 7z signature, extract (py7zr, or a system 7-Zip), read `updateinfo.xml`, take the
`RootDirPath` tree (matched case-insensitively) as `image/`. Erasing is done by deleting files, and
`ldr_part_nmbr.txt` is written last so a half-written card never looks like a loader card.

Safety: Garmin's service bulletin says powering a GTN with a loader card in and not loading can
corrupt its configuration, and the loader card is separate from the database card. So, apart from the
one-card cycle below, the automatic path only refreshes a card that already has `ldr_part_nmbr.txt`
naming `GTN Xi` and none of the database-card markers (`feat_unlk.dat`, `.gadm.meta`, `ldr_sys/avtn_db.bin`, `data_log/`, ...);
creating a loader card is only done by `firmware install gtn_xi` (needs `--erase` on a non-loader,
non-empty card).

### One-card cycle (`cycle.py`, `confirm_server.py`)

For loader-card products the avionics' own database card can be used (`firmware.database_card_cycle`).
The product registry says how to recognise that card without a Garmin login (`avionics.txt` naming
the product, or `ldr_sys/nav_db2.bin`); a card with another product's flight logs or `avionics.txt` is
never taken. Per card volume serial, `state.json` holds:

- `installed_version`: the baseline. Set the first time the card is seen (to the release Garmin lists
  then), by `firmware set-installed`, or by a confirmation.
- `pending`: `version`, `token`, `backup_dir`, `written_at` and notification times.
- `restore`: set by confirm or cancel; cleared once the restore has run.
- `declined`: versions cancelled for this card.

1. A cycle starts only for a card with a serial, no `pending` entry, a baseline lower than the package
   and a version not in `declined`. On first sight the release becomes the baseline and nothing is written.
2. The package is verified again, `avionics.txt`/`feat_unlk.dat`/`.evidf.dat`/`.gadm.meta` are copied to
   `<data_dir>/firmware/cards/<serial>/backup/`, `pending` is saved, the card root is emptied by deleting
   files (never reformatted, so the volume serial survives) and the image is written, loader marker last.
   A crash leaves `pending` set: navdata stays blocked and the next run writes the card again. This is
   the one case where a card without the loader marker is written automatically; it is matched by serial.
3. `firmware_confirm_needed` goes out and is retried until delivered, then repeated every 7 days while pending.
4. Navdata skips a card whose serial has a `pending` entry (`_navdata_block_reason` in `cli.py`).
5. `confirm` (software installed) or `cancel` (not installing; the version is added to `declined`) moves
   `pending` to `restore`. The pre-step of `navdata auto-update` (`auto.run_restore_pass`) then removes the
   loader files, copies the identity files back with GADM's file attributes and clears `restore`, all
   before navdata runs. It never erases a card that has database files. Like every step, it mounts the
   card only while it works on it (see "Card Access"). The post-step starts no new cycle for a card
   restored in the same run.

`confirm_server.py` is a stdlib `http.server` for the link. `GET /firmware/confirm/<token>` shows the
product, version and two buttons and changes nothing (so mail scanners are harmless); `POST` with
`action=installed|cancel` acts once and starts a detached `navdata auto-update`. Tokens are 32 random
bytes (URL-safe), removed on use, and never logged. Everything else is 404; bodies are capped at 4 KiB.
The server speaks plain HTTP, so the route to it (a Cloudflare tunnel or the LAN) is what keeps the token
private. `systemd/avcardtool-confirm.service` runs it; `install.sh` and `self-update` install and start it
only when `firmware.confirm_url` is set.

### Data on disk and cache pruning

Everything is under `<data_dir>/firmware/`:

| Path | Contents |
|------|----------|
| `<product>/<version>/` | `package.json` (written last; its presence marks a complete package), `image/` (the card-root tree), the service bulletin PDF. The zip is kept only until the image is built |
| `state.json` (+ `state.lock`) | Last version seen, versions already announced, and the per-card cycle state above |
| `cards/<serial>/backup/` | Identity files of a database card taken before a cycle; removed after its restore |

After a new package is downloaded, `prune_cache` keeps the newest two version directories of that product
(`KEEP_VERSIONS`). It does not check whether a pending cycle still needs an older version.

### Not yet verified on hardware

None of the firmware behaviour above has been run on real avionics yet. Open questions:

- Deleting files from the database card's mount during the wipe, in particular read-only database files.
- Whether the GTN writes to the loader card during a software update. The automatic refresh compares the
  card with the package and would rewrite it.
- Whether navdata can re-identify a card that had no `avionics.txt` before the cycle. Restore only puts
  back the identity files that existed.
- G3X behaviour when the firmware `Garmin/` files share the card with databases and flight logs.

## Authentication Details

Token storage:

```
~/.local/share/avcardtool/garmin_tokens.json
{
  "access_token": "...",
  "refresh_token": "...",
  "token_type": "Bearer",
  "expires_at": 1234567890.0,
  "display_name": "username"
}
```

File is created with `chmod 600`. The directory is `chmod 700`.

`GarminAuth.ensure_authenticated()` is called before every API request — it
returns the cached token if still valid, refreshes it if expired, or returns
`False` if no refresh token is available (requiring a fresh `navdata login`).

## Core Module Features

### Dynamic Column Mapping

The flight data module reads Garmin's CSV header row and maps internal field
names to actual column names at runtime. This avoids brittle hardcoded indices
and survives avionics firmware updates that reorder or rename columns.

### Lazy Config Path Evaluation

`SystemConfig` uses `field(default_factory=lambda: ...)` so default paths
(data dir, log file) are evaluated when the config object is constructed, not
when the module is imported. This means the paths always resolve correctly for
the current user even when the module is loaded by root during installation.

### File Logging Fallback

If the configured log file path is not writable (e.g. `/var/log/` on a system
where the user lacks write permission), setup_logging silently falls back to
console-only logging at DEBUG level rather than raising an error.
