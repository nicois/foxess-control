---
project: FoxESS Control
level: 2
last_verified: 2026-08-27
traces_up: [01-vision.md]
traces_down: [03-architecture.md, 04-design/]
---
# Constraints

Three tiers: **principles** derive from the vision and justify multiple
design decisions; **invariants** are specific testable rules; **proposed**
constraints are identified gaps not yet implemented.

Constraint IDs (C-NNN) are stable and never reused.

## Principles

Broad constraints that derive directly from the vision. Each justifies
multiple invariants and design decisions below it.

### C-020: Operational transparency
**Statement**: The user must be able to determine the system's current
state, what it is doing, and why, from the UI alone — without
inspecting logs, developer tools, or source code.
**Priority enforced**: P-005 (operational transparency)
**Rationale**: Smart battery operations involve time-dependent pacing,
deferred starts, session recovery, and multiple data sources. When
something unexpected happens (e.g. discharge not starting, values
appearing stale), the user needs enough visible state to diagnose
the issue themselves. Opacity creates support burden and erodes trust.
**Violation consequence**: Users cannot distinguish normal operation
(e.g. deferred start waiting) from a fault, leading to unnecessary
manual intervention or missed issues.
**Traces**: D-021, D-027, D-030, D-033;
C-022 (unreachable target surfaced), C-026 (error surfacing)

### C-021: Brand-agnostic code belongs in the common package
**Statement**: Code, algorithms, types, and related assets that do not
directly relate to a specific inverter brand must be placed in the
`smart_battery/` common package, not in brand-specific integration
directories. **Conversely**, brand-specific code (cloud API clients,
WASM blobs, per-brand entity naming, brand-specific WebSocket
protocols) must not live in `smart_battery/`, and `smart_battery/`
must not import from brand-specific modules (see C-039 for the
enforced dependency-inversion form).
**Priority enforced**: P-006 (brand portability)
**Rationale**: The strategic direction is multi-brand support. Code
that lives in `custom_components/foxess_control/` but has no FoxESS
dependency becomes an obstacle — it must be duplicated or extracted
when adding a second brand. Conversely, brand leakage into
`smart_battery/` couples the common package to FoxESS assumptions
(e.g. FoxESS's `fdSoc` naming) that will not hold for Huawei /
SolaX / Sungrow. Both directions matter.
**Violation consequence**: Either (a) brand-agnostic logic trapped
in a brand-specific directory, requiring extraction work before
each new brand integration and risking divergence between copies;
or (b) brand leakage into `smart_battery/` that must be refactored
out before the next brand can be added.
**Traces**: C-015 (vendored sync — ensures the common-package copy
used at runtime matches the canonical one),
C-039 (dependency-inversion form — enforced by semgrep).

### C-024: Safe state on failure
**Statement**: On persistent failure — repeated uncaught exceptions
in a session callback, API becoming unresponsive, or integration
unload — the system must ensure that forced charge/discharge
overrides do not persist long enough to cause serious inconvenience
to the user.
**Priority enforced**: P-001 (no grid import) and P-002 (min SoC) —
an abandoned forced mode can violate both Transient errors (single API timeout, brief DNS outage)
must be tolerated and retried on the next timer tick. After
`MAX_CONSECUTIVE_ADAPTER_ERRORS` (3) consecutive failures, a circuit
breaker opens: the session holds its current position (no adapter
calls) for up to `CIRCUIT_BREAKER_TICKS_BEFORE_ABORT` (5) additional
ticks. If the adapter recovers during this window the circuit breaker
resets and normal operation resumes. If it does not recover, the
session aborts to self-use. Two outcomes are not adapter errors
(`smart_battery/adapter.py`): `WriteBudgetExhaustedError` holds the session as
it is until the next tick, and `ControlRefusedError` ends it at once, because
retrying cannot help (D-075, D-076).
**Rationale**: Self-use is the only mode where the inverter manages
itself safely without external control. A forced mode left active
after the controlling session has failed will run unchecked —
charging indefinitely or discharging past min SoC with no pacing.
However, aborting on a single transient error (e.g. a few seconds of
DNS instability) kills multi-hour sessions unnecessarily — the error
would self-resolve on the next tick. The two-tier circuit breaker
adds further tolerance: a brief API outage (< 25 min for charge,
< 5 min for discharge) is survived without losing the session.
**Violation consequence**: Inverter stuck in forced charge
(overcharging, wasted grid import) or forced discharge
(over-discharge, grid import) with no active session monitoring it.
**Traces**: C-012 (specific case); D-025, D-026, D-031, D-032, D-034;
`tests/test_services.py::TestCallbackExceptionSafety`,
`tests/test_services.py::TestTransientApiErrorResilience`,
`tests/test_services.py::TestStaleWorkModeAfterCleanupFailure`

### C-025: Session boundary cleanliness
**Statement**: When a smart session ends (normally, by cancellation,
or by failure), all inverter overrides created by that session must
be fully removed and the inverter returned to self-use before a new
session can start.
**Priority enforced**: P-001 (no grid import) and P-002 (min SoC) —
stale state from the previous session can cause a new session to
violate either invariant Transient state from the previous session (peak
consumption tracking, taper tick counters, feed-in baselines) must
not leak into the next session.
**Rationale**: Back-to-back sessions are a supported use case (C-013).
If the previous session's overrides or state linger, the new session
inherits incorrect assumptions — e.g. an inflated peak consumption
from a kettle boil in the previous window artificially floors
discharge power in the next window.
**Violation consequence**: New session operates on stale state from
the previous one, causing incorrect pacing or unexpected forced mode
retention.
**Traces**: C-003 (stale callback prevention);
`tests/test_services.py::TestSessionBoundaryCleanness`,
`tests/test_services.py::TestStaleWorkModeAfterCleanupFailure`

## Invariants — Safety

Specific testable rules that protect the battery, the grid connection,
and the user's configuration.

### C-001: No grid import during forced discharge
**Statement**: During forced discharge, inverter output power must be
floored at `max(paced_power, peak_consumption * 1.5)` to prevent the
house drawing from the grid.
**Priority enforced**: P-001 (no grid import)
**Rationale**: When paced discharge power drops below household load,
the shortfall is imported from the grid. This defeats the purpose of
discharge (self-consumption or feed-in) and incurs cost. Import risk
scales with both the power gap (max_power - paced_power) and the
duration of forced discharge — long sessions at low paced power are
a primary risk vector. This is why feedin-limited sessions should
defer until the feedin deadline, then discharge at higher power for a
shorter burst, rather than starting immediately at low paced power
(see D-002, D-005).
**Violation consequence**: Unexpected grid import during discharge
windows, inflating electricity costs.
**Traces**: D-001, D-002, D-004, D-005;
`tests/test_smart_battery_algorithms.py::TestCalculateDischargePower::test_consumption_exceeds_needed_floors_at_consumption`,
`tests/test_smart_battery_algorithms.py::TestShouldSuspendDischarge`

### C-002: Never discharge below minimum SoC
**Priority enforced**: P-002 (respect minimum SoC)
**Statement**: Discharge must suspend when battery SoC reaches or drops
below the configured `min_soc`. Two mechanisms enforce this:
(a) `should_suspend_discharge()` (pure function) returns True when
remaining energy above min_soc is zero or insufficient to sustain the
safety floor; (b) the listener layer requires 2 consecutive checks
with SoC at/below min_soc before ending the session, preventing
premature termination from transient SoC dips.
**Rationale**: Deep discharge damages battery longevity and may leave
insufficient reserve for backup power during outages.
**Violation consequence**: Battery over-discharge, reduced cycle life,
no backup reserve.
**Traces**: D-001;
`tests/test_smart_battery_algorithms.py::TestShouldSuspendDischarge::test_soc_at_min_suspends`,
`tests/test_smart_battery_algorithms.py::TestShouldSuspendDischarge::test_soc_below_min_suspends`,
`tests/test_services.py::TestSocStabilityCounters`

### C-003: Session identity prevents stale callback races
**Priority enforced**: P-001 (no grid import) and P-002 (min SoC) —
stale callbacks corrupt state and can cause either invariant to
silently fail
**Statement**: Every smart session receives a unique `session_id`.
Periodic callbacks verify `cur_state["session_id"] == my_session_id`
before taking any action. Stale callbacks from cancelled sessions are
silently dropped.
**Rationale**: When a user starts a new session while an old one is
still winding down, the old session's timers may fire and corrupt the
new session's state or send conflicting inverter commands.
**Violation consequence**: Race condition — old session overwrites new
session's power setting or cancels it.
**Traces**: D-017, D-018;
`tests/test_init.py` (session lifecycle tests)

### C-012: SoC unavailability cancels session after 15 minutes
**Priority enforced**: P-002 (min SoC) — operating blind risks
over-discharge past the floor
**Statement**: If the SoC entity is unavailable for 3 consecutive checks
(3 x 5 min = 15 min), the smart session is cancelled.
**Rationale**: Operating blind without SoC data risks over-charging or
over-discharging.
**Violation consequence**: Battery damage from uncontrolled charge/discharge.
**Traces**: D-019; `smart_battery/const.py:52`

### C-013: Maximum override duration is 4 hours
**Priority enforced**: P-001 (no grid import) and P-002 (min SoC) —
bounded override duration caps the blast radius of any runaway session
**Statement**: Service calls for force charge/discharge/feedin are
capped at 4 hours (`MAX_OVERRIDE_HOURS`).
**Rationale**: Prevents accidental indefinite forced operations that
could drain or stress the battery. In the rare cases where greater durations
are desired, it is possible to schedule a second smart operation shortly after
the first one has finished.
**Violation consequence**: Battery stuck in forced mode indefinitely.
**Traces**: `smart_battery/const.py:24`;
`tests/test_init.py::TestResolveStartEnd::test_exceeds_max_hours`

### C-016: Cancel listeners before awaits
**Priority enforced**: P-001 (no grid import) and P-002 (min SoC) —
a stale callback re-enabling an override is the same class of
defect as C-003
**Statement**: When cancelling a smart session, all listener
unsubscriptions must happen synchronously before any `await` calls.
**Rationale**: If an `await` yields, a stale timer callback can fire
between the cancellation decision and the actual unsubscription,
corrupting state.
**Violation consequence**: Race condition — stale callback fires during
cancellation, re-enabling an override that should be removed.
**Traces**: D-018

### C-017: End-of-discharge guard
**Priority enforced**: P-001 (no grid import) — the guard specifically
protects against tail-end import when paced power would fall below
house load
**Statement**: When remaining energy above min_soc cannot sustain the
discharge safety floor for `_END_GUARD_MINUTES` (10 minutes), forced
discharge must suspend and switch to self-use.
**Rationale**: Near the end of a discharge window, paced power drops to
the 100W minimum — well below house load. Continuing forced discharge
causes grid import for the remaining minutes.
**Violation consequence**: Tail-end grid import when paced power is
below house load.
**Traces**: D-003;
`tests/test_smart_battery_algorithms.py::TestShouldSuspendDischarge::test_high_consumption_suspends`

### C-018: Unmanaged work mode protection
**Priority enforced**: P-002 (min SoC) — silently removing a schedule
group the user built (an outage reserve, a peak-shaving window) leaves
them without what they configured
**Statement**: Service calls must refuse to modify the inverter schedule
when work modes outside the managed set (e.g. `PeakShaving`,
`ForceDischarge(BAT)`) are present in existing schedule groups. Backup
is in the managed set since D-067, so a Backup group no longer blocks
writes, but it may only be removed by an explicit user action in Home
Assistant (`backup`, `clear_overrides`, or `replace_conflicts` on an
overlapping window) — never by an automatic sweep.
**Rationale**: Silently overwriting a user-built schedule could, for
example, leave the home unprotected during a grid outage. The
integration assumes SelfUse as the baseline mode.
**Violation consequence**: A user-configured schedule group silently
removed.
**Traces**: D-016, D-067;
`tests/test_init.py::TestCheckScheduleSafe`,
`tests/test_init.py::TestMergeWithExisting::test_rejects_schedule_with_unmanaged_mode`,
`tests/test_schedule_reconcile.py::TestFindOrphanModes::test_backup_group_is_never_an_orphan`

### C-019: Discharge SoC unavailability aborts session
**Priority enforced**: P-002 (min SoC) — operating blind during
forced discharge is the exact scenario that risks breaching the
min-SoC invariant
**Statement**: If the SoC entity is unavailable for
`MAX_SOC_UNAVAILABLE_COUNT` (3) consecutive checks, the smart
discharge session is cancelled and the inverter reverted to self-use,
matching the charge path (C-012).
**Rationale**: Operating blind without SoC data during forced discharge
risks over-discharge past min SoC. Reverting to self-use is the
safest option (C-001 no-import priority).
**Violation consequence**: Inverter stuck in forced discharge with no
SoC feedback, risking over-discharge.
**Traces**: D-019;
`tests/test_services.py::TestDischargeSocUnavailability::test_discharge_soc_unavailable_aborts`,
`tests/test_services.py::TestDischargeSocUnavailability::test_discharge_soc_available_resets_count`

## Invariants — Data Integrity

### C-004: WebSocket values are in watts; coordinator expects kW
**Priority enforced**: P-005 (operational transparency) — incorrect
units surface as wrong dashboard values, which also corrupts the
taper profile and silently degrades pacing accuracy
**Statement**: All WebSocket power values are strings representing
**watts**. They must be converted to kW before injection into the
coordinator. The per-field `unit` property is authoritative — when
`unit: "kW"`, the value is used as-is.
**Rationale**: The REST API returns kW. The WebSocket returns watts as
strings, but sometimes sends individual fields in kW. Verified
empirically 2026-04-14 (mixed units in same message).
**Violation consequence**: Power values displayed 1000x too large or
too small on dashboard cards; taper profile corruption.
**Traces**: D-010;
`tests/test_realtime_ws.py::TestMapWsToCoordinator`

### C-005: WebSocket stale messages must be filtered
**Priority enforced**: P-005 (operational transparency) — stale
values displayed in the UI undermine the user's ability to
understand current system state
**Statement**: WebSocket messages with `timeDiff > 30` seconds must be
discarded. The first message after connecting is typically 30-200+
seconds stale (cached cloud data).
**Rationale**: Stale data overwrites valid REST values, causing sensors
to briefly show incorrect or missing values on the overview card.
**Violation consequence**: Dashboard shows "—" or wrong values for
grid/battery/solar power immediately after WS connects.
**Traces**: D-008, D-074;
`tests/test_realtime_ws.py::TestStaleness::test_stale_messages_skipped`

### C-006: Grid direction never depends on the power balance matching
**Priority enforced**: P-005 (operational transparency) — wrong grid
direction is the most visible possible data-integrity failure
**Statement**: `grid.power` is an unsigned magnitude; direction comes from
`GridDirectionTracker`, strongest signal first: (1) the signed
`grid.gridToHidden` flow flag (+1 import, -1 export); (2) the power balance
`net = load + charger + bat_charge - bat_discharge - solar` (positive =
import), only when its magnitude is within 3x of the measured grid power;
(3) the direction `gridStatus` meant the last time a trusted signal was
seen; (4) the previous direction; (5) cold start only: `gridStatus == "3"`
means import. A large unmeasured load (EV) or generation source must never
flip the direction. `gridStatus` is never assumed to mean the same thing on
two firmwares.
**Rationale**: `gridStatus` meaning varies by firmware (2 = import on the
2026-10-27 EV capture, 2 = export in GH issue #3, 3 = export in the
real-world sample test), and the balance fails whenever FoxESS does not see
every source (AC-coupled inverter; EV charger reported in its own `charger`
node). `gridToHidden` is consistent across all captured firmwares.
**Violation consequence**: Import shown as export or vice versa on
dashboard; HA energy-flow Home node collapses to 0 W; feed-in energy
integration goes wrong.
**Traces**: D-010;
`tests/test_realtime_ws.py::TestMapWsToCoordinator::test_grid_importing_from_balance`,
`tests/test_realtime_ws.py::TestMapWsToCoordinator::test_grid_exporting_from_balance`,
`tests/test_realtime_ws.py::TestMapWsToCoordinator::test_grid_balance_unreliable_unmeasured_generation`,
`tests/test_realtime_ws.py::TestMapWsToCoordinator::test_grid_balance_unreliable_importing`,
`tests/test_realtime_ws.py::TestGridDirectionEvCharger`,
`tests/test_realtime_ws.py::TestGridDirectionTracker`

### C-007: REST poll resets WebSocket integration state
**Priority enforced**: P-003 (energy target) — the feed-in target is
tracked against integrated energy; accumulated drift causes the
session to stop early or late
**Statement**: When a REST API poll completes, the WebSocket feed-in
integration baseline is reset and the authoritative REST `feedin` value
is restored.
**Rationale**: REST data is the authoritative source. WebSocket
trapezoidal integration of feed-in power is an approximation between
polls. Accumulated error must not persist.
**Violation consequence**: Feed-in energy drifts from actual meter
reading over time.
**Traces**: D-009;
`tests/test_coordinator.py::TestInjectRealtimeData::test_rest_poll_resets_integration_state`

### C-014: Taper profile plausibility check
**Priority enforced**: P-003 (energy target) — a corrupt taper
profile makes pacing run at max power every tick, defeating the
target-achievement purpose of smart pacing
**Statement**: On load, the taper profile is checked for plausibility
(median trusted ratio > 0.10). Implausible profiles are auto-reset.
**Rationale**: A corrupted taper profile (e.g., from a unit mismatch
bug) causes the behind-schedule detector to always fire at max power,
breaking pacing.
**Violation consequence**: Charge/discharge runs at max power every tick
instead of pacing to target.
**Traces**: D-006;
`tests/test_taper.py::TestIsPlausible`

### C-015: Vendored smart_battery must match canonical
**Priority enforced**: P-006 (brand portability) and P-007 (process
integrity) — drift between canonical and vendored copies undermines
the "extract once, share everywhere" architecture
**Statement**: The vendored copy at
`custom_components/foxess_control/smart_battery/` must be byte-identical
to the canonical root-level `smart_battery/` directory.
**Rationale**: Drift between copies causes subtle behavioural
differences that are hard to diagnose.
**Violation consequence**: FoxESS integration uses stale algorithm code.
**Traces**:
`tests/test_smart_battery_sync.py::test_vendored_copy_matches_canonical`

## Invariants — FoxESS API

### C-008: fdSoc >= 11 and minSocOnGrid <= fdSoc
**Priority enforced**: P-003 (energy target) — failed schedule
writes mean the session never runs, so no target can be met
**Statement**: The FoxESS Cloud API rejects schedule writes where
`fdSoc < 11` or `minSocOnGrid > fdSoc` (errno 40257). All schedule
groups must be sanitised before writing.
**Rationale**: Undocumented API hard limits discovered empirically.
**Violation consequence**: Schedule write fails with errno 40257.
**Traces**: D-011;
`tests/test_init.py::TestSanitizeGroup::test_clamps_fd_soc_to_api_minimum`

### C-009: Schedule windows must not cross midnight
**Priority enforced**: P-003 (energy target) — same reasoning as
C-008; a schedule that can't be written can't deliver the target
**Statement**: All schedule group time windows must start and end on
the same calendar day. This is a FoxESS API limitation.
**Rationale**: The FoxESS schedule API uses `startHour/startMinute` and
`endHour/endMinute` without a date component.
**Violation consequence**: Undefined schedule behaviour on the inverter.
**Traces**: enforced directly by
`smart_battery/services.py::resolve_start_end` (raises
`ServiceValidationError` when the window would cross midnight) — no
dedicated D-NNN (simple validator);
`tests/test_init.py::TestResolveStartEnd::test_crosses_midnight_rejected`

### C-010: Placeholder schedule groups must be filtered
**Priority enforced**: P-003 (energy target) — API errno 42023 on
placeholder leakage blocks schedule writes
**Statement**: The FoxESS API always returns 8 schedule groups. Unused
slots must be filtered before writing back.
**Rationale**: Leaving zero-duration SelfUse groups causes API error
42023 ("Time overlap").
**Violation consequence**: Schedule write fails; stale schedule persists.
**Traces**: D-011;
`tests/test_init.py::TestIsPlaceholder`

### C-011: Extra fields must be stripped from schedule groups
**Priority enforced**: P-003 (energy target) — write rejection is
the same failure mode as C-008..C-010
**Statement**: Schedule groups returned by `scheduler/get` include extra
fields that `scheduler/enable` rejects. Groups must be sanitised to
the known-good field set.
**Rationale**: API read/write field sets are inconsistent.
**Violation consequence**: Schedule write fails with errno 40257.
**Traces**: D-011;
`tests/test_init.py::TestSanitizeGroup::test_strips_unknown_keys`

## Invariants — Observability

These enforce the C-020 (operational transparency) and C-026 (error
surfacing) principles at a specific, testable level.

### C-022: Unreachable charge target must be surfaced
**Priority enforced**: P-003 (energy target) and P-005 (operational
transparency) — this is the specific "you asked for X, we can't
give you X" signal both priorities depend on
**Statement**: When the system detects that the target SoC is
unreachable within the remaining window (accounting for consumption
headroom, taper, and current SoC), it must surface this to the user
via the UI. Paced sessions only: a `full_power` session (`force_charge`)
already charges at maximum power for its whole window and does not
raise it (D-069).
**Rationale**: The user scheduled a charge expecting to reach the
target. Silent failure to reach it wastes cheap-rate hours and may
leave the battery underprepared for the next discharge window.
**Violation consequence**: User discovers the charge fell short only
after the window has closed, too late to take corrective action.
**Traces**: C-020;
`tests/test_smart_battery_algorithms.py::TestIsChargeTargetReachable`

### C-026: Proactive error surfacing
**Priority enforced**: P-005 (operational transparency) — log-only
errors are invisible to the dashboard user and directly undermine
the transparency principle
**Statement**: When the system encounters a persistent error state —
API returning errors, inverter not responding to mode changes,
schedule writes failing, or session unable to make progress — it must
surface the error to the user via the UI (sensor state or attribute),
not only to the log.
**Rationale**: C-020 ensures the user can see what the system is
*doing*. But when the system is *failing*, log-only errors are
invisible to the dashboard user.
**Violation consequence**: User believes the system is operating
normally when it is actually failing.
**Traces**: D-029 (session-level error state surfaced via the
Smart Battery Status sensor), D-048 (sensor-listener write
failures surface as HA Repair issues), D-059 (operational errors
recorded to an always-on ring buffer + self-sufficient log line,
exported via the diagnostics download);
`tests/test_services.py::TestErrorSurfacing`,
`tests/test_sensor_listener_safety.py::TestSensorListenerFailureSurfacesRepair` (6),
`tests/test_error_recording.py`, `tests/test_diagnostics.py`

### C-041: Sensor names must state the quantity actually measured
**Priority enforced**: P-005 (operational transparency) — an entity
name is the *only* thing most users ever read about a sensor; if the
name says one physical quantity and the feed carries another, the UI
is actively lying and no amount of correct data helps
**Statement**: The user-visible name of a sensor (the
`entity.sensor.<key>.name` entry in `strings.json` and every
`translations/*.json`, since `_attr_translation_key` — not the
descriptor's `name` field — is what HA displays) and its icon must
describe the physical quantity of the variable feeding it. In
particular no sensor may be named or iconed as *solar* / *PV* unless
it is fed by a photovoltaic-only variable (`pvPower`, `pv1Power`,
`pv2Power`, `PVEnergyTotal`). Inverter-output variables
(`generation`, `generationPower`) include battery discharge and must
be named as output.
**Rationale**: Production report 2026-08-26 (live KH10). The FoxESS
variable catalogue labels `generation` "Cumulative power generation",
which was documented and shipped as "Solar Generation Energy"
(German "Solarenergie"). It is the inverter's cumulative AC *output*
energy, so it rises overnight with the battery discharging and zero
sun. The name led users to wire it into the HA Energy dashboard as
their **solar** source alongside the battery-discharge sensor as their
**battery** source, double-counting battery discharge: one night's
computed home consumption was 26.6 kWh against a real house load of
7.2 kWh. The data was never wrong — only its label.
**Violation consequence**: Users build automations, dashboards and
long-term statistics on a quantity other than the one they believe
they selected. Because HA statistics are retained, the damage
outlives the fix.
**Traces**: C-020 (operational transparency), C-033 (the simulator
modelled `generation` as PV yield, which hid the bug from the whole
test suite);
`tests/test_pv_energy_sensor.py` (44 tests: behavioural
PV-zero/PV-producing reproduction over the real REST path, name/icon
audit across the descriptor list and the en/de catalogues, locale
completeness, graceful degradation when the variable is unsupported),
`tests/test_collect_ha_session.py::TestEntityRolesContract`
(the same mislabelling in the session-collector fallback list)

### C-038: Sensor-listener parameter parity
**Priority enforced**: P-005 (operational transparency) — when the
UI and the listener use different formulas, the user cannot trust
either display
**Statement**: Sensor display formulas that present operational timing
or state information must call the same algorithm functions as
listeners, with the same parameter lists. When a listener calls
`calculate_deferred_start()` or `calculate_discharge_deferred_start()`,
any sensor computing deferred start timing must pass identical
parameters. Simplified formulas are only acceptable for display values
that do not affect user understanding of timing.
**Rationale**: Two incidents (charge 2026-04-23, discharge 2026-04-22)
showed UI displaying incorrect phase and countdown values when sensor
formulas omitted parameters the listener used (headroom, taper profile,
net consumption, BMS temperature, grid export limit). The listener's
full algorithm accounts for all these factors; sensors that omit them
show a different deferred start time than the one the listener acts on,
violating C-020 (operational transparency).
**Violation consequence**: User sees "Scheduled" when the listener has
transitioned to "Charging", or wrong countdown values in dashboard cards.
Erodes trust and leads to unnecessary manual intervention.
**Traces**: (no dedicated D-NNN — enforced by code review + the
sensor-parity regression tests. Related:  D-002 / D-043 / D-044 all
depend on the listener algorithm and any sensor that displays their
phase/timing must use the same formula);
`tests/test_charge_deferred_sensor.py` (7 tests),
`tests/test_discharge_deferred_sensor.py` (4 tests);
fixes: c70addae (charge), 8e10b9a (discharge)

## Invariants — Testing

### C-028: Simulator over mocks, with instance isolation
**Priority enforced**: P-007 (engineering process integrity) — a
test double that matches the real API's behaviour is the foundation
for trusting the tests that verify the runtime priorities
**Statement**: Tests that exercise FoxESS API or WebSocket behaviour
must use the FoxESS simulator (`simulator/`) rather than response
mocking libraries. Mocks are acceptable only for HA framework
internals that the simulator cannot replace. Each test must have an
independent simulator instance with no shared mutable state — the
`InverterModel` and WebSocket client list must be per-app, not
module-level.
**Rationale**: Mocks encode assumptions about API behaviour that
drift from reality. The simulator implements the actual API contract
(REST, WS, schedule validation, fault injection) and is authoritative
for the integration's external interface. Tests that mock the API
pass when the mock is wrong. Instance isolation prevents cross-test
contamination under parallel execution (pytest-xdist): a module-level
singleton was the root cause of ~0.5% flaky test rate where teardown
`reset()` from one worker clobbered another test's state.
**Violation consequence**: Tests pass against a mock that doesn't
match real API behaviour, masking integration bugs. Shared simulator
state causes intermittent test failures under parallel execution.
**Traces**: `tests/test_client.py`, `tests/test_inverter.py`
(migrated from `responses` library to simulator);
`simulator/server.py::create_app` (per-app state isolation)

### C-029: E2E tests for HA-dependent behaviour
**Priority enforced**: P-007 (engineering process integrity) —
HA-level behaviour is invisible to unit tests, so the tests that
protect P-005 operational transparency require a real HA
**Statement**: Behaviour that depends on HA's runtime environment —
config flow, entity lifecycle, service registration, Lovelace card
rendering, auth, coordinator polling — must have E2E tests against
a real HA instance (containerised). Unit tests with mocked HA
internals are insufficient for these code paths.
**Rationale**: HA's internal APIs (config entries, entity platforms,
service calls, frontend WebSocket) have undocumented behaviours and
version-specific quirks that mocks cannot reproduce. The E2E suite
(`tests/e2e/`) uses a Podman HA container with pre-seeded config to test
the actual integration lifecycle.
**Violation consequence**: Code works in unit tests but fails in a
real HA installation due to auth, entity discovery, shadow DOM, or
service registration differences.
**Traces**: `tests/e2e/test_e2e.py`, `tests/e2e/test_ui.py`

### C-030: E2E tests run in parallel before tagging
**Priority enforced**: P-007 (engineering process integrity) — a
slow feedback loop causes tests to be run less, defeating their
purpose as gates for the runtime priorities
**Statement**: E2E tests must run with `pytest -n auto` (xdist
parallel workers) and must pass before any version tag is pushed.
The pre-push hook enforces this gate.
**Rationale**: Serial E2E takes 25+ min; parallel takes ~4 min with
10 workers. The parallel infrastructure (named containers, atexit
cleanup, shared SELinux labels) is designed for concurrent execution
and serial runs waste development time. Running before tagging
ensures no release ships with broken E2E.
**Violation consequence**: Slow feedback loop or regressions shipping
in tagged releases.
**Traces**: `.githooks/pre-push`, `conftest.py::pytest_xdist_auto_num_workers`

### C-031: No flaky tests — fix root causes, don't mask symptoms
**Priority enforced**: P-007 (engineering process integrity) — a
flaky test is evidence of a real race; masking it lets the race
persist into production behaviour
**Statement**: Every test failure must be investigated to its root
cause. Intermittent failures signal real race conditions or timing
assumptions that also affect production. Tests must not be skipped,
xfailed, or have parameters tuned to avoid triggering the issue.
**Rationale**: A flaky test is a bug report from the test
infrastructure. The race condition it exposes exists in production
too — the test just makes it visible. Masking it (skip, xfail,
longer timeout, different parameters) hides the bug without fixing
it. The correct response is: identify the event ordering assumption
that's violated, and fix the code or the test infrastructure so the
assumption holds deterministically.
**Violation consequence**: Race conditions persist in production,
manifesting as intermittent user-facing bugs that are hard to
reproduce and diagnose.
**Traces**: C-028 (simulator over mocks), C-029 (E2E for
HA-dependent behaviour); `tests/e2e/ha_client.py::HAEventStream`
(drain-before-wait pattern eliminates event ordering races);
`tests/test_e2e_page_fixture.py::TestWaitForLovelacePanelNavigationDuringPanelRender`
(predicate must include a settled signal; retries must use remaining
overall budget — encoded from the beta.3 page-fixture diagnosis);
`tests/test_e2e_page_fixture.py::TestWaitForLovelacePanelCloudVariantSignalStability`
(`hui-root` is stronger than `panel.hass` — DOM fact vs racy JS
property — encoded from the cloud-variant diagnosis);
`tests/test_e2e_page_fixture.py::TestWaitForLovelacePanelEntityModeInitRace`
(`hui-root` is also stronger than `main.hass.connected` — the live
WS flag flaps during entity-mode's heavier state-change burst; DOM
facts survive the churn — encoded from the 2026-05-03 entity-mode
diagnosis);
`tests/test_e2e_lovelace_panel_load_error.py` +
`tests/e2e/test_ui.py::TestPanelLoadFailureRecovery` (2026-08-26: the
Lovelace panel is a `Promise.all` over 51 lazily-imported chunks, so a
single lost asset request makes HA render
`hass-error-screen "Error while loading page lovelace."` and never
retry the import. The harness recognised neither that element nor the
browser console error naming the cause, so every occurrence burned the
full 75s budget and reported a *timeout* for a document that had
already died. Fixed by detecting the terminal state, recording the
browser-side cause, and re-navigating — bounded, and only for that
positively-identified state, never for a plain timeout. This was the
whole of Flaky Test Detection's chronic redness: it had never passed
since `v1.0.21-beta.2`.)

### C-043: Test infrastructure isolates shared host resources per checkout and per run
**Priority enforced**: P-007 (engineering process integrity) — test
infrastructure that manufactures failures destroys the signal the
tests exist to provide, and pushes the team onto CI as the only
trustworthy gate
**Statement**: Every host-level resource the test suites create —
container names, published host ports, lock files — must be named or
allocated so that two pytest invocations running at the same time on
one machine cannot collide, whether they run from the same checkout
or different ones. Any cleanup step must be able to *prove* a
resource belongs to this run (or to a run that is provably dead)
before removing it; a name-prefix match is not proof. Host ports must
be confirmed free by the OS, lie outside its ephemeral range, and be
held by an exclusive claim for the life of the run — never from a hash of a path, which can
collide silently.
**Rationale**: `tests/e2e/conftest.py` named containers
`ha-e2e-{PYTEST_XDIST_WORKER}` and the `ha_e2e` fixture removed that
name at *setup* as a hygiene step. Two concurrent runs both chose
`ha-e2e-gw0`, so the run that reached a test second issued `podman rm
-f` against the other run's live container; the losing run then polled
a dead container until its budget expired and reported `TimeoutError:
HA did not become ready within 120s` at setup. Reproduced directly
2026-08-26: the same two-test subset run from two working directories
at once gave `1 passed, 1 skipped, 2 errors` (both `TimeoutError`, 121.9s
setup) against `2 passed, 2 skipped` for the run that won. Separately,
`_find_free_port()` probed a port and released it before `podman run -p`
bound it, so a concurrent probe could be handed the same port —
measured at 6 concurrent processes x 50 ports producing duplicates in
5 of 6 rounds. And a port inside the ephemeral range can be taken by any
outgoing connection before podman binds it (reproduced 2027-01-01), so a
test failed at setup with nothing else running. Host isolation is not a nicety here: this repo is
developed with many worktrees on one machine, and a soak run is
expected to overlap an E2E run.
**Violation consequence**: Cascades of unattributable E2E failures
that look like product regressions, so local E2E becomes unusable and
CI becomes the only trustworthy signal — the practical death of
C-031, which this constraint exists to keep honest.
**Traces**: `tests/e2e/conftest.py::_container_name` (checkout token +
run pid + worker id), `::container_is_reclaimable` (ownership proof),
`::reclaim_stale_containers`, `::allocate_free_port` / `::claim_port`
(OS probe + host-wide claim registry under a file lock);
`tests/soak/conftest.py` (same helpers, `ha-soak` prefix);
`.githooks/pre-push` (no blanket `name=ha-e2e-` stop);
`tests/test_e2e_container_isolation.py` (32 tests)

### C-032: Reproduce failure before fixing
**Priority enforced**: P-007 (engineering process integrity) —
without a failing test, "fixed" is unverifiable
**Statement**: When a bug is discovered — from user reports, live
monitoring, or test failures — a test must be written that reliably
reproduces the failure with the current (broken) code BEFORE any fix
is attempted. The fix is only applied after the test is confirmed to
fail, and the commit includes both the test and the fix.
**Rationale**: A fix without a reproducing test provides no confidence
that it addresses the actual issue. The test proves the bug exists,
proves the fix works, and prevents regression. Without this discipline,
fixes may address a different symptom, or the test may pass for the
wrong reason (as happened with the SoC interpolation mock that had
`capacity=0`, silently preventing integration from running).
The test must fail for the **same root cause** as production —
a test that fails because of test environment differences (e.g.
E2E polling interval differs from production) is a test bug,
not a valid reproduction.
**Violation consequence**: False confidence in fixes; regressions
reappear because the "fix" didn't address the root cause.
**Traces**: C-031 (no flaky tests);
`/regression-test` skill (enforces the discipline);
`tests/test_coordinator.py::TestSocInterpolationDuringDischarge`
(confirmed to fail with bug, pass with fix)

### C-033: Minimise known simulator–production deviations
**Priority enforced**: P-007 (engineering process integrity) —
every simulator deviation from production is a blind spot in the
test suite
**Statement**: Known behavioural differences between the FoxESS
simulator and the real FoxESS cloud/inverter system must be
documented and minimised. When a deviation is identified, it must
be either fixed in the simulator or explicitly accepted with a
rationale for why the difference is safe.
**Rationale**: The simulator is the integration's authoritative test
double (C-028). Any deviation between the simulator and the real
system creates a blind spot: tests pass against behaviour the real
system doesn't exhibit, or fail to test behaviour it does. These
blind spots compound — a test written to work around a simulator
quirk may mask a real bug, and the workaround becomes load-bearing.
The `test_schedule_horizon_during_discharge` failure (2026-04-17)
was caused by the E2E polling interval (60s) differing from the
simulator's immediate state visibility, causing the coordinator
to use stale SoC data and take a different code path than intended.
**Violation consequence**: Tests pass in CI but the integration
misbehaves in production, or tests fail for reasons unrelated to
the code under test — both erode confidence in the test suite.
**Traces**: C-028 (simulator over mocks), C-031 (no flaky tests),
C-032 (reproduce before fix)

### C-027: Progressive schedule extension (discharge safety)
**Priority enforced**: P-001 (no grid import) and P-002 (min SoC) —
a short safe horizon bounds the damage of HA downtime mid-session
**Statement**: The inverter schedule end time for forced discharge must
be set to a safe horizon — the time at which the battery would reach
min_soc at the current discharge rate, divided by the safety factor —
not the full user-requested window end. The horizon is recomputed and
extended on each power adjustment. An adapter whose writes are rationed may
leave the end up to 5 minutes later than the horizon, and earlier until it is
about to run out (D-076).
**Rationale**: If HA loses connectivity (crash, network outage, power
loss), the inverter continues executing the schedule unsupervised.
With the full window end, this means draining to fdSoc for the entire
window. With a safe horizon, the schedule expires within minutes and
the inverter reverts to self-use automatically.
**Violation consequence**: Battery drains to fdSoc during HA downtime
instead of reverting to self-use.
**Traces**: C-024 (safe state on failure);
D-023; `smart_battery/algorithms.py::compute_safe_schedule_end`

## Invariants — Architecture

Structural rules enforced by automated tooling (semgrep, pre-commit
hooks) to prevent tech debt recurrence.

### C-034: Module size budget
**Priority enforced**: P-007 (engineering process integrity) —
monolithic modules breed coupling that makes future reviews less
able to notice constraint violations
**Statement**: No single `.py` file in `custom_components/foxess_control/`
may exceed 2000 lines. When a module approaches this limit, extract
cohesive functionality into a dedicated module.
**Rationale**: `__init__.py` grew to ~2500 lines by accretion before the
2026-04-21 remediation. Automated enforcement prevents recurrence.
**Violation consequence**: Pre-commit hook `check-module-size` fails;
code cannot be committed.
**Traces**: `.githooks/check-module-size`

### C-035: Typed config access
**Priority enforced**: P-007 (engineering process integrity) —
typed access catches key typos at lint time; scattered raw access
was the prior source of config-related defects
**Statement**: Config values must be read via `IntegrationConfig`
(accessed through `_cfg(hass)` in the brand layer), not via raw
`entry.options` access. New config fields must be added to
`IntegrationConfig` in `domain_data.py` before use. Only `__init__.py`
(builds config), `domain_data.py` (defines config), `config_flow.py`
(reads options for UI), and `diagnostics.py` (dumps raw options) may
access `entry.options` directly.
**Rationale**: Raw `entry.options` access scatters default values and
type conversions across multiple files, creating inconsistency. The
`IntegrationConfig` frozen dataclass provides a single source of truth,
built once at setup time.
**Violation consequence**: Semgrep rule `no-raw-entry-options` fails
pre-commit.
**Traces**: `.semgrep/foxess-architecture.yaml::no-raw-entry-options`

### C-036: Typed domain data access
**Priority enforced**: P-007 (engineering process integrity) — same
rationale as C-035 at a different layer
**Statement**: Runtime state in `hass.data[DOMAIN]` must be accessed via
the `_dd(hass)` helper, not by raw dict lookup. Only `__init__.py`
(setup/teardown), `_helpers.py` (helper definition), and `domain_data.py`
(type definition) may reference `hass.data[DOMAIN]` directly.
**Rationale**: Raw dict access was the source of the bridge-layer tech
debt. Typed access via `_dd()` catches key typos at lint time and
provides IDE autocomplete.
**Violation consequence**: Semgrep rule `no-raw-hass-data-access` fails
pre-commit.
**Traces**: `.semgrep/foxess-architecture.yaml::no-raw-hass-data-access`

### C-042: Schedule writes clamp to device-declared parameter ranges
**Priority enforced**: P-003 (energy target) and P-005 (operational
transparency) — an out-of-range value costs the whole operation, not
just that field, and the API's rejection names neither the field nor
the limit
**Statement**: Before any write to
`/op/v0/device/scheduler/enable`, every group's `fdPwr`, `fdSoc` and
`minSocOnGrid` must be clamped into the range the device declares for
it in `properties` (from `POST /op/v3/device/scheduler/get`), and
`minSocOnGrid <= fdSoc` (C-008) must be re-established afterwards.
`Inverter.max_power_w` — the value the pacing algorithms treat as the
hardware ceiling — is the declared `fdpwr.range.max` when the device
declares one, in either direction, and the `capacity * 1050`
heuristic only when it does not. (Until 1.0.22-beta.13 it was the
*lower* of the two; a KH9.9 reports `capacity: 9`, so that capped it
at 9450 W against a declared and app-allowed ~10400 W — issue #34. A
declared value the device then refuses is rejected by the API, so
trusting it cannot write past what the inverter accepts.) Clamping of
each written group happens at the single `Inverter._post_schedule`
choke point, so no caller — including a user-supplied `power:` service
argument — can construct a payload above the declared ceiling. When the declared properties are unavailable (older
firmware/region, transport failure) the previous capacity-only
behaviour applies unchanged; an unavailable probe must never fail
setup. A work mode outside the declared `workmode.enumList` is
logged with the device's supported list but still attempted — the
enumeration is advisory, and refusing on it would break an install
that works today.
**Rationale**: `fdPwr = capacity_kw * 1050` was reverse-engineered
from a KH10, whose declared ceiling is exactly `10 * 1050 = 10500`.
Other model families declare the plain nameplate rating, so the
same arithmetic overshoots by 5 % and the API rejects the write with
`errno 40257` ("Parameters do not meet expectations") — which names
neither `fdPwr` nor the ceiling. Because `fdPwr` is pinned at
`max_power_w` in *every* group this integration writes, including the
SelfUse baseline written on teardown (C-025), the effect is total:
force discharge, feed-in, force charge and session teardown all fail
on H3-15.0-Smart, H3-12.0-M and EVO 10-5-H while polling, real-time
data and setup all work (issues #12, #14, #17). The model name is
**not** the discriminator — no payload shaping depends on it; the
declared range is.
**Violation consequence**: The integration is functionally dead for
every model whose declared ceiling is below `capacity * 1050`: no
override can be applied and no override can be removed, so a
schedule group written before an upgrade cannot even be torn down
(C-025, P-001/P-002).
**Traces**: C-008 (fdSoc / minSocOnGrid invariants), C-025 (session
boundary cleanliness), C-020 / C-026 (declared limits surfaced in
diagnostics), `API_DEVIATIONS.md` §"Scheduler field ranges are
declared per device";
`custom_components/foxess_control/foxess/inverter.py::Inverter._clamp_to_declared_ranges`,
`::Inverter.fd_pwr_limit_w`, `::Inverter.max_power_w`;
`tests/test_scheduler_device_limits.py` (14 tests)

### C-040: Brand-agnostic code has brand-agnostic tests
**Priority enforced**: P-006 (brand portability) — the test-level
complement to C-021 (where code lives) and C-039 (how modules are
decoupled)
**Statement**: Tests exercising code under `smart_battery/` must be
runnable without loading any brand-specific module. The canonical
test double is `smart_battery.testing.FakeAdapter` (satisfies the
`InverterAdapter` Protocol; records every call). Cross-layer tests
that deliberately exercise the FoxESS adapter + simulator
integration are allowed but go in separate files whose names
explicitly signal the coupling (e.g. `test_foxess_adapter.py`,
`test_inverter.py`) — they are NOT "smart_battery tests".
`tests/test_smart_battery_agnostic.py` is the template for a
brand-agnostic test module.
**Rationale**: A test that reaches through FakeAdapter into a
FoxESS-specific response shape cannot prove "the listener is
brand-agnostic" — it only proves "the listener works against
FoxESS". When Huawei / SolaX / Sungrow adapters arrive, every
`smart_battery/` behaviour needs to be re-tested against them; if
the existing tests are coupled to FoxESS, that re-testing means
either duplicating the tests per brand or discovering at
integration time that the listener had latent FoxESS assumptions.
The FakeAdapter pattern proves the agnostic contract holds
*before* the second brand exists.
**Violation consequence**: Brand-agnostic regressions that slip
through until the second brand integration, where they surface
as integration-time failures requiring retrofit fixes — exactly
the P-006 rework pattern C-021 / C-039 were meant to prevent.
**Traces**: C-021 (where code lives), C-039 (import-direction
invariant), D-022 (adapter as injection seam);
`smart_battery/testing.py::FakeAdapter`,
`tests/test_smart_battery_agnostic.py` (11 tests proving the
FakeAdapter satisfies the Protocol + canonical recording
patterns; 1 inline check that asserts this module does not
import brand-specific code).

### C-039: No brand-layer imports in smart_battery/
**Priority enforced**: P-006 (brand portability) — the
dependency-inversion form of C-021
**Statement**: The `smart_battery/` package must not import from any
brand-specific module. Concretely, no file under `smart_battery/` (or
the vendored `custom_components/foxess_control/smart_battery/`) may
`import` or `from ... import` any of:
`custom_components.foxess_control.foxess.*`,
`custom_components.foxess_control.foxess_adapter`,
`custom_components.foxess_control.coordinator`,
`custom_components.foxess_control._services`, or
`custom_components.foxess_control._helpers`. Brand-specific state or
behaviour enters `smart_battery/` only through (a) the
`InverterAdapter` Protocol passed as a parameter, (b) the
`EntityAdapter` / `EntityCoordinator` generic helpers, or (c) typed
data values crossing the boundary via the protocol's method
signatures.
**Rationale**: C-021 says where brand-agnostic code goes; C-039 says
how the layers stay decoupled. Import direction is the concrete
mechanism for dependency inversion: `smart_battery/` depends on the
abstract `InverterAdapter` Protocol; brand packages depend on
`smart_battery/` (and implement the Protocol); nothing flows the
other way. A `from custom_components.foxess_control.foxess import
X` in `smart_battery/` would couple the common package to a FoxESS
type and silently prevent Huawei / SolaX / Sungrow from reusing it
without modification.
**Violation consequence**: Pre-commit fails. The semgrep rule
`no-brand-imports-in-smart-battery` in
`.semgrep/foxess-architecture.yaml` greps for the forbidden import
patterns and blocks the commit.
**Traces**: C-021 (where code belongs — the companion principle),
C-015 (vendored copy sync);
`.semgrep/foxess-architecture.yaml::no-brand-imports-in-smart-battery`

### C-037: Grid export limit awareness in discharge timing
**Priority enforced**: P-003 (energy target) and P-004 (feed-in
maximisation) — without this awareness, feed-in targets go unmet
on export-limited sites; the constraint also protects P-001 by
preventing late starts that would force low paced power near window
end
**Statement**: When a hardware grid export limit *value* is
configured (`grid_export_limit_w > 0`), the discharge deferral
calculation must cap the effective export rate at
`grid_export_limit_w / 1000` kW in both the SoC deadline and feed-in
energy deadline calculations. Active-discharge pacing, however, is
gated on the presence of an export-limit **actuator entity**, NOT on
the limit value: only when an actuator entity is configured
(`_has_export_limit_entity()` true) does the system pin `fdPwr` at
`max_power_w` and let the hardware actuator enforce the paced rate
(see D-047). When a limit value is configured but no actuator entity
exists, active discharge falls back to **software pacing**
(`calculate_discharge_power`) exactly as it does with no limit at
all — pinning `fdPwr` at max in that case would drain the battery
uncapped and import at the floor.
**Rationale**: When a hardware export limit exists (DNO enforcement
or inverter firmware config), actual grid export becomes
`min(discharge_power, hardware_limit)`. Software pacing assumes
`discharge ≈ export`, which is violated by the hardware limit, so the
*deferral* must cap the rate. But the "pin `fdPwr` at max and let
hardware enforce" scheme only works when an actuator the integration
can modulate actually exists — the limit *value* alone does not imply
an actuator. Conflating the two (gating active pacing on the value)
pinned `fdPwr` at max on installs with a configured limit but no
actuator, bypassing software pacing entirely: the battery drained at
full power to min SoC early and the house then imported (P-001
regression, fixed 2026-06-01, release 1.0.17). Active pacing
therefore gates on actuator-entity presence; the deferral rate-cap
still uses the value.
**Violation consequence**: Deferral deadline too late — discharge
session incomplete or SoC target missed. If active pacing is gated on
the limit value instead of actuator presence, installs with a limit
but no actuator run forced discharge at full power into the min-SoC
floor and import (P-001 violation).
**Traces**: C-001 (deferral timing affects no-import; actuator-gate
prevents full-power drain), D-002 (deferred start), D-005 (feedin
deadline), D-044, D-047 (actuator scheme);
`smart_battery/algorithms.py::calculate_discharge_deferred_start`
(SoC cap, feedin cap);
`smart_battery/listeners.py` (`_start_deferred_discharge`,
`_apply_discharge_power` — both gate on `_has_export_limit_entity`),
`smart_battery/services.py::_do_smart_discharge`;
`tests/test_smart_battery_algorithms.py::TestGridExportLimitDeferral`,
`tests/test_sensor.py::test_deferred_countdown_with_grid_export_limit_and_consumption`,
`tests/test_export_limit.py::TestExportLimitConfiguredButNoActuatorPaces`

## Invariants — Hardware Behaviour

Constraints satisfied by inverter firmware behaviour, validated via
the simulator model (C-028, C-033) and soak test scenarios.

### C-023: Solar-first power routing during ForceCharge
**Priority enforced**: P-003 (energy target) — the invariant is
about charging efficiency: solar should reach the battery before
grid energy does, so the energy target is met with minimal grid
spend
**Statement**: During forced charging, the inverter firmware routes
solar generation to house load first, then to the battery, before
drawing from the grid. The effective grid import is
`grid_import = bat_charge - solar_to_bat + grid_to_load`, where
`solar_to_bat = solar - min(solar, load)`.
**Rationale**: Charging at full grid power while solar is producing
wastes free energy — solar output goes to the grid at the feed-in
rate (often zero or low) instead of into the battery for free.
The inverter handles this at the hardware level; no software charge
reduction is needed. D-043 (charge re-deferral) provides the
software-side complement: when solar pushes SoC ahead of schedule,
the listener switches to self-use to maximise free solar contribution.
**Status**: Satisfied by hardware. Discharge observation (2026-04-15)
confirmed `grid_export = discharge + solar - load`. Simulator model
(`simulator/model.py` ForceCharge block) implements the same
solar-first routing. Three soak test scenarios validate the
end-to-end behaviour with solar present during charging.
**Violation consequence**: User pays for grid energy that solar could
have provided for free, directly reducing ROI.
**Traces**: D-043 (charge re-deferral);
`simulator/model.py::InverterModel.tick` (ForceCharge solar routing);
`tests/soak/test_scenarios.py::test_charge_with_solar`,
`tests/soak/test_scenarios.py::test_charge_solar_exceeds_target`,
`tests/soak/test_scenarios.py::test_charge_solar_then_spike`
