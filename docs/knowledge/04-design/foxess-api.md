---
project: FoxESS Control
level: 4
feature: FoxESS Cloud API Integration
last_verified: 2026-04-21
traces_up: [../02-constraints.md, ../03-architecture.md]
traces_down: [../05-coverage.md, ../06-tests.md]
---
# Design: FoxESS Cloud API Integration

## Overview

The FoxESS Cloud API is the control plane for inverter mode management.
It has numerous undocumented behaviours and quirks that require careful
handling. These are documented in `API_DEVIATIONS.md` and encoded as
constraints and sanitisation logic.

## Design Decisions

### D-014: Schedule group sanitisation on read-before-write
**Decision**: Before writing schedule groups back to the API, strip
unknown fields, filter placeholders, clamp `fdSoc >= 11`, and ensure
`minSocOnGrid <= fdSoc`.
**Context**: The API's read endpoint returns groups with extra fields
and sometimes-invalid values that the write endpoint rejects.
**Rationale**: Defensive programming against an inconsistent API.
Without sanitisation, common operations (set force charge) fail silently.
**Priority served**: P-003 (Meet the user's energy target)
**Trades against**: none
**Classification**: safety
**Alternatives considered**:
- Build groups from scratch: rejected because existing non-conflicting
  groups must be preserved
- Cache last-written state: rejected because the app/web portal may
  modify schedules between reads
**Traces**: C-008, C-010, C-011;
`tests/test_init.py::TestSanitizeGroup`,
`tests/test_init.py::TestMergeWithExisting`

### D-015: WASM signature generation
**Decision**: Use a pre-built WASM module (reverse-engineered from the
FoxESS web portal JavaScript) for request signing, loaded via `wasmtime`.
**Context**: The FoxESS web portal API requires a specific signature
header. The algorithm is obfuscated in the portal's JavaScript.
**Rationale**: WASM is the only reliable way to reproduce the exact
signature algorithm. Pure Python re-implementation would be fragile
against portal updates. One module instance is shared by the whole
process, so each result is freed with `end_signature` and calls are
serialised by a lock (issue #72).
**Priority served**: P-003 (Meet the user's energy target)
**Trades against**: none
**Classification**: other
**Alternatives considered**:
- Pure Python port: rejected as too fragile; algorithm is obfuscated
- Headless browser: rejected as too heavy for HA environment
**Traces**: `tests/test_realtime_ws.py::TestGenerateSignature`

### D-016: Unmanaged mode protection
**Decision**: Service calls check for unmanaged modes (e.g., Backup) in
the existing schedule and raise a validation error rather than
overwriting them.
**Context**: Users may configure Backup mode via the FoxESS app for
outage protection. The integration assumes SelfUse as baseline.
**Rationale**: Silently overwriting a Backup schedule could leave the
home unprotected during an outage.
**Priority served**: P-002 (Respect minimum state of charge)
**Trades against**: none
**Classification**: safety
**Alternatives considered**:
- Force-overwrite with warning: rejected because the consequence
  (no backup during outage) is too severe
- Manage all modes: rejected as scope creep
**Status**: Revised by D-067 — Backup is now a managed mode; the
protection still applies to every mode outside the managed set.
**Traces**: C-018;
`tests/test_init.py::TestMergeWithExisting::test_rejects_schedule_with_unmanaged_mode`

### D-067: Backup is a managed mode
**Decision**: Add a `foxess_control.backup` action (PR #29) and move
`Backup` into the managed work modes. A Backup group, including one
made in the FoxESS app, is treated like any other override: the
`backup` action replaces it, an overlapping window is a conflict unless
`replace_conflicts` is set, and `clear_overrides` removes it. A
non-overlapping Backup group is kept. The startup orphan sweep
(`_MANAGED_OVERRIDE_MODES`) deliberately excludes Backup, so nothing
removes it without a user action in Home Assistant.
**Context**: Users want Backup during free or cheap grid-power windows
(issue #32): the house runs on the grid, solar still charges the
battery, and the battery is held for later. Under D-016 any Backup
group, even one the user had just asked for, blocked every schedule
write.
**Rationale**: When the user chooses Backup, or chooses to clear or
replace overrides, from Home Assistant, that is explicit consent to
overwrite what was set in the FoxESS app (the consent `docs/api`
already required). Every path that removes a Backup group is such an
action, so P-002 is not traded away: no reserve disappears without the
user asking.
**Priority served**: P-004 (feed-in revenue — using free/cheap windows
without draining the battery), P-006 (exposes a native mode)
**Trades against**: none (see Rationale for P-002)
**Classification**: feature
**Alternatives considered**:
- Keep Backup unmanaged and refuse (D-016 as was): rejected, because it
  makes the requested action impossible to use alongside any app-made
  Backup group.
- Remove only Backup groups this integration created: rejected for now;
  the schedule format has no ownership marker, so it would mean
  matching on exact windows or keeping a separate record.
**Traces**: C-018;
`tests/test_services.py::TestHandleBackup`,
`tests/test_init.py::TestMergeWithExisting::test_keeps_a_non_overlapping_backup_group`,
`tests/test_init.py::TestMergeWithExisting::test_overlapping_backup_group_is_a_conflict`,
`tests/test_schedule_reconcile.py::TestFindOrphanModes::test_backup_group_is_never_an_orphan`

### D-070: Only groups we wrote are ours to change
**Decision**: Record the mode and window of every schedule group the
integration writes (`foxess/schedule_ledger.py`, persisted by
`_schedule_ownership.py`). Only a recorded group is replaced by a new
session, removed at teardown, or swept at startup. Every other group is
kept, conflicts if it overlaps a new window, and is listed in the
`unowned_schedule_groups` repair at startup. `clear_overrides` and
`replace_conflicts` are explicit, so they still remove any group.
A disabled group is written back disabled.
**Context**: Issues #47 and #31. Groups were matched by work mode alone,
so startup deleted app-made schedules and sessions deleted or enabled the
user's groups. One user woke to a flat battery and peak-rate import.
**Rationale**: The schedule format has no owner field, so a separate
record is the only evidence. It holds the window *as written*, because
C-027 makes that differ from the session's. A group applies every day until
it is changed, so one that is off was switched off by somebody.
**Priority served**: P-002 (Respect minimum state of charge), P-005
(Operational transparency)
**Trades against**: P-003 marginally: an overlapping user group now stops
a session from starting instead of being replaced
**Classification**: safety
**Known limits**: During a session, its cached copy of the schedule is
rewritten on each power change, so edits made in the app meanwhile are lost.
**Corrected** (owner, 2026-12-30): until 1.0.24-beta.3 a group whose window
had ended for the day was written back enabled, in the belief that FoxESS
switches groups off after their window. It does not; the belief came from a
guess in a commit message (76331d5), and it switched on windows the user had
turned off.
**Alternatives considered**:
- Report instead of delete, without a record: rejected; our own leftovers
  (issue #11) would then never be removed.
- Remove unrecorded groups once on upgrade: rejected; they are
  indistinguishable from the user's.
**Traces**: C-018, C-025; `tests/test_schedule_ownership.py`

### D-071: Work mode follows the cached schedule between polls
**Decision**: The coordinator sets `_work_mode` from the inverter's cached
schedule after each successful schedule write and at each clock minute. No
API call is made; the REST poll still refreshes the cache.
**Context**: Issue #22. The sensor lagged by up to a 5-minute poll when a
session started or a window opened.
**Priority served**: P-005 (Operational transparency)
**Trades against**: none
**Classification**: other
**Known limits**: Edits made in the app show only after the next poll.
**Traces**: C-020; `tests/test_inverter.py`, `tests/test_coordinator.py`

### D-077: With no schedule group in force, show the inverter's own work mode
**Decision**: Each poll learns from `scheduler/get/flag` whether the master
switch is on, at most every 15 minutes and again after any write of ours.
While it is off, `_work_mode` is the device's `WorkMode` setting and the
schedule's groups are ignored. The same setting is shown while the switch is
on but no group's window contains the time. A failed read keeps the last
answer.
**Context**: Issue #20. Groups stay in the schedule while the switch is off,
so the sensor showed a mode the inverter was not in. Issue #26: after a timed
group ended, the sensor was unknown until the next group began.
**Rationale**: The `enable` in the `scheduler/get` reply would cost no call,
but whether it follows the switch is unverified. A schedule write assumes the
switch is on, so a session still shows at once (D-071); the next poll checks.
If it is off, "not applying schedule changes" is then raised, rightly.
Showing `SelfUse` outside windows would be wrong for an inverter whose own
mode is Feed-in. Such an owner also sees the removed mode after a Feed-in
override is removed, so that check ignores the device's own mode.
**Priority served**: P-005 (Operational transparency)
**Trades against**: about 100 to 200 API calls a day, more during sessions
**Classification**: other
**Known limits**: A change made in the app can take 15 minutes plus a poll to
show. When a window ends, the mode can be unknown until the next poll if the
device's own mode has not been read yet.
**Traces**: C-020; `tests/test_work_mode_scheduler_off.py`

### D-082: The energy page's battery totals are separate sensors
**Decision**: `batChargeEnergyToTal` and `totalDischargeKW` get their own
sensors. The sensors on `chargeEnergyToTal` and `dischargeEnergyToTal` stay.
**Context**: Issue #19. On a KH10 the latter pair shows more energy out of the
battery than in (7354 kWh in, 8319 out); the former shows 94 % returned and
matches FoxESS's energy page. Its battery overview page shows the latter.
**Rationale**: Changing what a cumulative sensor reads makes its history jump,
which Home Assistant records as energy used.
**Priority served**: P-005 (Operational transparency)
**Trades against**: none
**Classification**: other
**Known limits**: Cloud only; the local gateway and foxess_modbus sources do
not supply them. The gateway receives the same counters and could
(`docs/api/foxess-local-gateway-requirements.md` §5). That these are the
battery's own (BMS) counters is inferred from their names, from
`energyThroughput` being their sum, and from that snapshot data.
**Traces**: C-041; `tests/test_pv_energy_sensor.py`

### D-078: The account's region is chosen at setup
**Decision**: Setup asks for the account's region and stores it on the entry.
`cloud_region.py` turns it into the address used by the Open API, the web
login and the WebSocket. An entry without a region is global.
**Context**: Issue #46. North American API keys are refused by
`www.foxesscloud.com`.
**Rationale**: A refused key does not say why, so trying each portal in turn
would send the user's key to a portal it does not belong to and could not
tell a wrong key from a wrong region.
**Priority served**: P-005 (Operational transparency)
**Trades against**: none
**Classification**: other
**Known limits**: Untested with a North American account. Changing an entry's
region means adding it again, or switching it to the local gateway and back.
**Traces**: C-020; `tests/test_cloud_region.py`

### D-072: Live data only from the plant holding our serial
**Decision**: With one plant on the account, use it. With several, resolve
the plant containing the inverter's serial (device list, device detail, then
each plant's module list). If none does, raise, and stay on REST polling.
**Context**: Issue #51. `plants[0]` could be another site, so sessions could
act on another battery's SoC.
**Priority served**: P-002, P-005
**Trades against**: none (losing live data beats using the wrong data)
**Classification**: safety
**Traces**: `foxess/inverter.py::Inverter.get_plant_id`, `tests/test_plant_id.py`

### D-068: Schedule writes default to v0, fall back to v1, and can be pinned
**Decision**: Schedule writes go to `/op/v0/device/scheduler/enable` by
default. In `auto` mode (the default), a v0 write refused with errno
40257 is retried once via `/op/v1/device/scheduler/enable`, with the
same flat group fields plus `maxSoc` (100 unless the group has one,
clamped to a declared `maxsoc` range). If v1 is accepted, later writes
go straight to v1 for the rest of the process. Once a v0 write has
succeeded, a later v0 40257 is about the values, so there's no v1
retry. A **Schedule write API** option (`auto` / `v0` / `v1`) lets the
user pin one version.
**Context**: An EVO 10-5H refuses every v0 write with 40257 and accepts
v1 (issue #28). Every other reported model works on v0, and v1 has
never been tested on them. All schedule writes, including session
teardown, go through one endpoint, so a wrong guess breaks every
session.
**Rationale**: `auto` never changes what a working device is sent: v1
is only tried after v0 has refused, and never after v0 has worked. The
pinned options let an EVO owner skip the doomed v0 call on every
restart, and let anyone override the automatic choice if it's wrong.
Diagnostics report both the configured and the in-use version
(`schedule.api_version`), and when v1 also refuses, the v0 failure stays
the primary `last_write_failure` with the v1 attempt beside it.
**Priority served**: P-006 (Brand portability across FoxESS models),
P-005 (the version in use is visible)
**Trades against**: P-004 marginally: in `auto`, a v1-only device pays
one extra rate-limited call per restart.
**Classification**: compatibility
**Alternatives considered**:
- Switch everyone to v1: rejected; untested on every working model.
- Choose the version from the declared `maxsoc` property: rejected for
  now; it assumes "declares `maxsoc`" means "needs v1".
- Persist the learned version across restarts: not needed; the pinned
  option covers it.
**Traces**: C-042; `tests/test_scheduler_device_limits.py::TestScheduleApiVersion`,
`tests/test_schedule_api_version_options.py`, `tests/test_diagnostics.py::TestScheduleSection::test_reports_the_schedule_api_version`

### D-033: BMS battery temperature via web portal API
**Decision**: Expose the BMS cell temperature as a sensor
(`sensor.foxess_bms_battery_temperature`) by querying
`GET /dew/v0/device/detail?id=<compound_id>&category=battery` where
the compound ID is `{batteryId}@{batSn}` discovered from the WebSocket
`bat` node. Discovery uses a one-shot WebSocket connection at startup
(`async_discover_battery_id` on `FoxESSWebSession`), reading the first
non-stale message and extracting the compound ID. The temperature is
at `result.battery.temperature.value`.
**Context**: The Open API's `batTemperature` reports the inverter's
own temperature sensor, not the BMS cell temperature. Low BMS cell
temperatures (e.g. 14.9°C in winter) inhibit charge rate — the BMS
limits current to protect cell health — but this is invisible when
only the inverter sensor (~22°C) is displayed.
**Rationale**: The BMS temperature is operationally critical for
understanding why charge rates are lower than expected. It's only
available via the web portal, not the Open API. The fetch must not
call `async_set_updated_data`, which restarts the REST poll timer and can
starve the poll (issue #50). The compound ID
discovery via WebSocket avoids needing the internal device UUID
(which required a separate `/generic/v0/device/list` call that
rejected tokens from some accounts).
**Evolution**: Originally used `POST /generic/v0/device/list` +
`POST /generic/v0/device/battery/info` (device UUID lookup + battery
info). Changed to `/dew/v0/device/detail` after discovering the
`/generic/v0/` endpoints rejected tokens for some accounts.
**Priority served**: P-003 (Meet the user's energy target)
**Trades against**: none
**Classification**: other
**Alternatives considered**:
- Use the Open API `batTemperature` as an approximation: rejected
  because the 7°C discrepancy observed in production makes it
  misleading
- Wait for Modbus BMS register: rejected because not all users have
  Modbus hardware
- `/generic/v0/device/battery/info` via device UUID: replaced because
  some accounts' tokens are rejected by `/generic/v0/` endpoints
**Traces**: C-020 (operational transparency);
`tests/test_web_session.py::TestBMSBatteryTemperature`

### D-034: HA-managed aiohttp session for web operations
**Decision**: `FoxESSWebSession` accepts an optional
`aiohttp.ClientSession` from HA's `async_get_clientsession()`.
When provided, the session is shared with HA for proper SSL, proxy,
and lifecycle management. Tracks `_owns_session` to avoid closing a
shared session.
**Context**: The web session was previously creating its own
`aiohttp.ClientSession`, bypassing HA's SSL certificate handling,
proxy configuration, and lifecycle tracking.
**Rationale**: HA best practice — shared sessions respect system-wide
configuration and are properly cleaned up on shutdown.
**Priority served**: P-007 (Engineering process integrity)
**Trades against**: none
**Classification**: other
**Alternatives considered**:
- Always create own session: rejected because it bypasses HA's SSL
  and proxy settings, causing failures in some environments
**Traces**: C-024 (safe state — proper cleanup on unload)

### D-042: Automatic auth retry on web portal API errors
**Decision**: Both `async_get` and `async_post` on `FoxESSWebSession`
retry once on auth errors (errno 41808 or 41809) by invalidating the
cached token and re-authenticating before the second attempt. WASM
signature generation is offloaded to the executor via
`_async_make_headers` to avoid blocking the event loop.
**Context**: The FoxESS web portal occasionally rejects a previously
valid token (errno 41808 = invalid token, 41809 = expired signature).
This happens mid-session when the cloud rotates credentials. Before
the retry, any BMS temperature fetch or battery ID discovery that hit
this error would fail permanently until the next login cycle.
**Rationale**: A single retry with re-authentication handles the common
case (token rotated) without open-ended retry loops. The executor wrap
for WASM signatures ensures the CPU-bound signature computation doesn't
block the HA event loop.
**Priority served**: P-003 (Meet the user's energy target)
**Trades against**: none
**Classification**: other
**Alternatives considered**:
- Proactive token refresh on every request: rejected as wasteful
- Multiple retries with backoff: rejected because auth errors are
  binary (token valid or not), not transient
**Traces**: C-024 (safe state — resilience to transient auth failures);
`tests/test_web_session.py::TestRetryOnAuthError`

### D-049: Dual-layer SCHEDULE_WRITE emission
**Decision**: Inverter schedule writes emit the `SCHEDULE_WRITE`
structured event at **two** layers:
1. **Listener/service layer** (`smart_battery/listeners.py`,
   `smart_battery/services.py` via `emit_schedule_write()`): fires
   when the pacing algorithm or a service handler *decides* to
   write a schedule. Payload: `{mode, power_w, fd_soc, call_site}`
   — the intent-level record (one per listener/service call).
2. **API layer** (`custom_components/foxess_control/foxess/inverter.py::_post_schedule`
   via `emit_event(SCHEDULE_WRITE, ...)` ): fires when the
   schedule write actually reaches the FoxESS
   `/op/v0/device/scheduler/enable` endpoint. Payload:
   `{groups, response, endpoint, call_site}` — the wire-level
   record (one per HTTP POST). Routed through `_post_schedule`
   as the single funnel so `Inverter.set_schedule` and
   `Inverter.set_work_mode` both produce exactly one API-level
   event per write.
**Context**: The replay + simulator-validation infrastructure
(D-027's structured events) needs to disambiguate "the
integration decided to write" from "the integration actually
wrote". The listener-layer event captures decisions that may
later be coalesced, retried, or cancelled; the API-layer event
captures what actually crossed the wire. Live-trace collection
on 2026-04-25 confirmed both layers are observable and they
emit independently: a charge-adjust decision may emit one
listener-layer event and (because of D-014 sanitisation and
retries) zero or one API-layer event.
**Rationale**: Simulator validation needs the wire-level record
to assert the simulator's HTTP response matches what the real
API returned; algorithm-regression replay needs the intent-level
record to re-invoke the decision with the exact pre-sanitisation
inputs. Emitting at both layers is the simplest way to satisfy
both consumers without the consumer having to reconstruct
missing context from adjacent records. Cost: two records per
write instead of one; the events are small and the debug-log
sensor's ring buffer handles the volume fine.
**Priority served**: P-007 (Engineering process integrity)
**Trades against**: none — both records are cheap; no runtime
behaviour changes
**Classification**: other
**Alternatives considered**:
- Emit only at the API layer: rejected because the groups passed
  to the API have already been sanitised by D-014, so the replay
  harness can't reconstruct the pre-sanitisation inputs the
  algorithm actually produced.
- Emit only at the listener layer: rejected because the API
  response is not visible there, so simulator-validation loses
  the ability to assert response agreement.
- Combine both into one event: rejected because the listener-layer
  emission fires first (synchronous decision), then the API call
  runs in an executor thread (D-050 path). Emitting one combined
  record would require awaiting the API call from the listener
  (blocking) or queueing the listener-layer half until the API
  response arrives (stateful). Two independent events are simpler.
**Priority served**: P-007 (Engineering process integrity)
**Trades against**: none
**Classification**: other
**Traces**: C-008, C-009, C-010, C-011 (the API contracts each
schedule write must respect);
`smart_battery/events.py::emit_schedule_write` (listener-layer helper),
`smart_battery/listeners.py` (6 call sites),
`smart_battery/services.py` (6 call sites),
`custom_components/foxess_control/foxess/inverter.py::_post_schedule` (API-layer funnel);
`tests/test_events.py::TestInverterScheduleWriteEmission` (4),
`tests/test_events.py::TestInverterScheduleWriteReachesParentHandler` (3),
`tests/replay_traces/sample_schedule_write.jsonl` (replay regression fixture).

### D-056: Entity-mode writes convert watts to target entity's native unit
**Decision**: Before `FoxESSEntityAdapter.apply_mode` and
`FoxESSEntityAdapter.set_export_limit_w` call
`number.set_value` on a foxess_modbus (or equivalent) `number.*`
entity, the watts value produced by the pacing algorithm is converted
to the target entity's declared `unit_of_measurement` and clamped to
its `min` / `max` attributes. The conversion lives in the helper
`_convert_and_clamp_power_for_write(hass, entity_id, value_w)` in
`foxess_adapter.py`, built on HA's built-in `PowerConverter`. Rules:
(a) target unit `W` → passthrough; (b) target unit `kW` (or any
`PowerConverter.VALID_UNITS` member) → convert from watts; (c)
missing or unrecognised unit → passthrough **with a warning**;
(d) after conversion, clamp to `max`/`min` with a warning when the
requested value exceeded `max`. The helper is applied only to
**power** writes; `min_soc` (percent) writes and `select.*` work-mode
writes are untouched.
**Context**: The `foxess_modbus` integration publishes a "Force
Charge Power" entity with `unit_of_measurement: "kW"`, `min: 0`,
`max: 15`, `step: 0.001`, and silently clamps out-of-range
`number.set_value` calls. When FoxESS Control asked for `value=3500`
(i.e. 3.5 kW expressed in watts), foxess_modbus clamped 3500 → 15 kW
— the inverter ran at max power on every write and the pacing
algorithm had no effective control. The same bug affected the
force-discharge power entity and the Max Grid Export Limit entity.
**Rationale**: The read side (`EntityCoordinator._convert_unit`)
already uses HA's `PowerConverter` to translate source-unit → expected
unit when reading inverter state from external entities; the write
side needs the symmetric converter. HA's `PowerConverter` is
authoritative for unit conversion, is already a runtime dependency
(D-010 read path), and handles all `UnitOfPower` members — so
foreign integrations using `MW`/`GW`/etc. also work. Clamping to the
target's declared `max` inside the adapter (rather than trusting the
remote integration's clamp) surfaces "pacing wanted N but target
saturates at M" as a warning instead of a silent saturation — C-020
operational transparency.
**Evolution**: Initial read-path converter shipped in the D-010 era;
the write path was missed because cloud mode (the primary FoxESS
control path) writes watts natively to the FoxESS schedule API's
`fdPwr` field. The entity-mode write path was a latent bug until
confirmed in production (user report: all pacing writes saturated at
the foxess_modbus `max=15`).
**Priority served**: P-005 (operational transparency — the inverter
does what the pacing algorithm asked, visibly)
**Trades against**: none — cloud mode is unaffected (watts are the
FoxESS API's native unit); entity mode was broken for any target in
kW.
**Classification**: safety (enforces command-correctness invariant —
pacing intent = inverter behaviour)
**Alternatives considered**:
- Require users to configure a watts-valued number entity in
  foxess_modbus: rejected because foxess_modbus does not expose one,
  and the integration boundary rule is that FoxESS Control adapts to
  the remote integration, not vice versa.
- Put the helper in `smart_battery/`: rejected per C-021 / C-039 —
  `smart_battery/` must not know about brand-level entity-unit
  conventions. The helper touches `hass.states.get(entity_id)` to
  read foxess_modbus-shaped target attributes; that coupling belongs
  in the brand layer.
- Convert unconditionally (watts / 1000): rejected — the same
  adapter is also used with entity backends whose target is already
  in watts (e.g. `input_number` helpers users configure themselves).
  Silent always-divide would corrupt those writes.
- Store the target unit in config: rejected — forces users to know
  the remote integration's entity semantics, and is wrong when the
  remote integration updates its unit declaration. Reading the unit
  at write time follows the authoritative source.
**Traces**: C-020 (operational transparency), C-021 / C-039
(helper lives in brand layer);
`custom_components/foxess_control/foxess_adapter.py::_convert_and_clamp_power_for_write`,
`custom_components/foxess_control/foxess_adapter.py::FoxESSEntityAdapter.apply_mode`,
`custom_components/foxess_control/foxess_adapter.py::FoxESSEntityAdapter.set_export_limit_w`;
`tests/test_entity_mode_write_units.py` (9).

## Key Behaviours

- Rate limit handling: errno 40400 retried up to `RATE_LIMIT_RETRIES`
  times with backoff.
- Transient HTTP errors (502, 503) retried up to `TRANSIENT_RETRIES`.
- Auth errors (errno 41808/41809): single retry with re-authentication.
- WASM signatures computed in executor to avoid blocking event loop.
- Minimum request interval: 5 seconds between API calls.
- Device capacity cached after first query (avoids repeated API calls).
- Battery compound ID discovered via one-shot WebSocket at startup.

## Edge Cases

- **Null schedule response**: Some inverter modes (set via app) return
  null from `scheduler/get`. Normalised to empty list.
- **Past groups retained**: Groups with `endHour` in the past are kept
  because FoxESS schedules recur daily.
- **Full-day SelfUse baseline**: A 00:00-23:59 SelfUse group (default
  schedule) is dropped to make room for force actions.
