---
project: FoxESS Control
level: 6
last_verified: 2026-08-27
traces_up: [02-constraints.md, 04-design/]
# This file describes the Jekyll/Liquid safety test and quotes the
# Jinja tag names literally as examples.  The section that quotes
# those tokens wraps them in a ``{% raw %}...{% endraw %}`` envelope
# so Jekyll's Liquid parser treats them as literal text on publish.
# (``render_with_liquid: false`` was tried here but is a Jekyll-4.0+
# feature and is silently ignored by github-pages / Jekyll 3.10.)
---
# Test Inventory

For current test counts (unit / E2E / soak / total), run:

```bash
python scripts/test_summary.py             # human-readable
python scripts/test_summary.py --json      # machine-readable
python scripts/test_summary.py --history   # per-tag walk (cached)
```

Hard-coded counts in this file used to drift whenever the suite grew;
the script reads directly from `pytest --co -q` so it cannot get
stale.  Historical counts are reconstructible on demand from git tags,
so this file no longer tracks them.

Unit tests run with pytest-xdist (`-n auto`, randomised via
pytest-randomly). E2E tests use Podman containers with a FoxESS
simulator and Playwright browser automation. Soak tests run real-time
charge/discharge scenarios through containerised HA + simulator
(marked `slow`, run nightly via systemd timer).

> **Note**: This inventory covers the major constraint-mapped tests.
> Many tests (particularly in `test_services.py`, `test_sensor.py`, and
> `test_init.py`) verify operational correctness without tracing to a
> specific constraint. These are listed under Unmapped Tests.

## Smart Discharge Pacing

**Constraints**: C-001, C-002
**Source**: `tests/test_smart_battery_algorithms.py`, `tests/test_init.py`

| Test | Verifies | Constraint |
|---|---|---|
| `TestCalculateDischargePower::test_basic_calculation` | Energy pacing over time window | C-001 |
| `TestCalculateDischargePower::test_consumption_exceeds_needed_floors_at_consumption` | Safety floor at consumption x 1.5 | C-001 |
| `TestCalculateDischargePower::test_consumption_decreases_power` | House load assists discharge | C-001 |
| `TestCalculateDischargePower::test_clamped_to_max` | Never exceeds max_power_w | C-001 |
| `TestCalculateDischargePower::test_soc_at_min` | Returns minimum at min SoC | C-002 |
| `TestCalculateDischargePower::test_soc_below_min` | Returns minimum below min SoC | C-002 |
| `TestDischargePowerFeedinConstraint::test_tight_feedin_reduces_power` | Feed-in limit caps power | C-001 |
| `TestDischargePowerFeedinConstraint::test_feedin_zero_with_no_load_returns_min` | Zero budget = minimum | C-001 |
| `TestShouldSuspendDischarge::test_soc_at_min_suspends` | Suspend at min SoC | C-002 |
| `TestShouldSuspendDischarge::test_soc_below_min_suspends` | Suspend below min SoC | C-002 |
| `TestShouldSuspendDischarge::test_high_consumption_suspends` | End-guard suspension | C-001 |
| `TestCalculateDischargeDeferredStart::*` (14 tests) | Deferred start timing | C-001 |
| `TestCalculateDischargeDeferredStart::test_tight_window_feedin_does_not_over_defer` | Feedin cap skipped in tight windows | C-001 |
| `TestFeedinHeadroomAccountsForExportClamp::*` (6 tests) | Doubled feed-in headroom skipped when export clamp slack exceeds peak load (D-044 2026-04-24 refinement) | C-037 |

## Export-Limit Actuator (D-047)

**Constraints**: C-001, C-037
**Source**: `tests/test_export_limit.py` (24 tests)

| Test | Verifies | Constraint |
|---|---|---|
| `TestClampExportLimitW::*` (6 tests) | C-001 floor enforcement and hardware-max upper clamp | C-001 |
| `TestListenerWriteSuppression::test_small_delta_suppressed` | Sub-threshold changes suppressed to avoid actuator churn | D-047 |
| `TestListenerWriteSuppression::test_large_delta_written` | Over-threshold changes do write | D-047 |
| `TestListenerStartsAtHardwareMax::test_start_writes_hw_max` | Session start pins actuator at hardware max | D-047 |
| `TestListenerOverwriteExternalChanges::test_external_change_overwritten` | External changes to the actuator are reasserted | D-047 |
| `TestSmartDischargeExportLimitSensor::*` (2 tests) | Sensor surfaces modulated + max; unavailable when no session | C-020 |
| `TestAdapterExportLimitInterface::test_get_unavailable_returns_none` | Adapters without entity return None | D-047 |
| `TestSmartOperationsOverviewAttribute::*` | Overview attribute reflects last written | C-020 |
| `TestExportLimitThreshold::test_default_threshold_is_50w` | Default `export_limit_min_change_w` | D-047 |
| `TestExportLimitConfiguredButNoActuatorPaces::*` | Export-limit value set but NO actuator entity → software pacing (not pinned at max); actuator-present still pins+modulates; tight window still paces toward max | C-037, C-001, D-047 |

## Discharge min-SoC floor / no-import (D-057)

**Constraints**: C-001, C-002, C-025
**Source**: `tests/test_discharge_fdsoc_floor_import.py`,
`tests/test_discharge_fdsoc_floor_import_no_capacity.py`

| Test | Verifies | Constraint |
|---|---|---|
| `TestCloudFdSocFloorNoImport::*` | Capacity-known cloud path: G1/G2 remove the ForceDischarge override while SoC is strictly above min_soc (no fdSoc-floor import) | C-001, C-017 |
| `TestCloudRemoveOverrideRevertsToSelfUse::*` | `remove_override` reverts the FD schedule group to self-use | C-025 |
| `TestCloudFdSocFloorNoImportCapacityUnset::test_override_removed_no_import_window[*]` | Capacity-unset / pacing-disabled: override removed on first at-threshold tick — no tick left in ForceDischarge at/below min_soc | C-001, C-002 |
| `TestCloudFdSocFloorNoImportCapacityUnset::test_no_premature_removal_well_above_min_soc` | No override removal while SoC well above min_soc (no early session kill) | C-002 |

## WS startup on charge transition (D-058)

**Constraints**: C-020
**Source**: `tests/test_ws_startup_charge_transition.py`

| Test | Verifies | Constraint |
|---|---|---|
| `TestTransitionFiresPromptlyAtDeferredDeadline::test_prompt_wake_scheduled_at_committed_deferred_deadline` | A point-in-time wake is scheduled at the committed deferred-start deadline (not just the 300 s interval) | C-020 |
| `TestTransitionFiresPromptlyAtDeferredDeadline::test_firing_prompt_wake_performs_transition_and_hook` | Firing the wake performs the deferred→active transition and fires `on_session_started` | C-020 |
| `TestTransitionFiresPromptlyAtDeferredDeadline::test_no_prompt_wake_when_already_active` | No spurious wake scheduled when already actively charging | C-020 |

## Entity-mode persistent Min SoC (D-047 backend)

**Constraints**: P-001, P-002, C-025
**Source**: `tests/test_entity_mode_write_units.py`

| Test | Verifies | Constraint |
|---|---|---|
| `TestPersistentMinSocFloorRestored::test_teardown_restores_persistent_min_soc_to_reserve` | Entity adapter restores the persistent Min SoC entity to the configured reserve on self-use teardown (not left at the session target) | C-001, C-025 |
| `TestPersistentMinSocFloorRestored::*` (inverse) | Active force discharge still writes the session target as the stop SoC | C-002 |

## Operational-error capture & diagnostics (D-059)

**Constraints**: C-026, C-039
**Source**: `tests/test_error_recording.py`, `tests/test_diagnostics.py`

| Test | Verifies | Constraint |
|---|---|---|
| `test_domain_data_has_bounded_recent_errors_buffer` | Always-on `recent_errors` deque, maxlen 30, no shared mutable default | C-026 |
| `test_records_self_sufficient_log_line` | Log line names category + attempt + exc type + exc str + hint | C-026 |
| `test_appends_structured_record` | Buffer record has all 8 keys with correct values | C-026 |
| `test_respects_buffer_maxlen` | Oldest evicted at maxlen; newest retained | C-026 |
| `test_buffer_none_logs_without_crashing` | `buffer=None` logs only (brand-agnostic, no domain data needed) | C-039 |
| `test_severity_maps_to_log_level` | severity string → correct log level | C-026 |
| `test_battery_id_discovery_records_ws_handshake_error` | Issue-#8 site: `WSServerHandshakeError` recorded with region hint + host/plant_id context | C-026 |
| (BMS-temp / entity-write / REST-poll site tests) | Migrated sites record typed errors; contract (re-raise / fallback) unchanged | C-026 |
| `test_diagnostics_includes_recent_errors` | Diagnostics exports the ring buffer | C-026 |
| `test_diagnostics_environment_reports_host_and_ws_mode` | `environment` section reports resolved host, ws_mode, WS state, compound-id status | C-026 |
| `test_diagnostics_redacts_secrets_everywhere` | No token/serial/compound-id/api_key leaks anywhere in the download (mutation-verified load-bearing) | C-026 |

## Control through the local gateway (D-075, D-076)

**Constraints**: C-018, C-024, C-025, C-026, C-027, C-042
**Source**: `tests/test_local_backend.py`, `tests/test_local_schedule_mapping.py`,
`tests/test_local_gateway_writes.py`, `tests/test_write_budget_pacing.py`,
`tests/e2e/test_e2e_local.py`

| Test | Verifies | Constraint |
|---|---|---|
| `TestOwnersGroups` (7) | Owner groups go back exactly as read; a concurrent change is merged; conflicts; C-018 on the way in but not on removal; the scheduler switch is put back | C-018, C-025, D-075 |
| `TestFailedWrites` (10) | Unconfirmed and half-landed writes, cleanup and its repair, no write without a `revision`, one repair per kind of refusal | C-024, C-026 |
| `TestPowerLimit` (8) | Declared maximum clamps; a refused estimate is explained | C-042 |
| `TestSessionAdapter` (5) | Which ticks write: horizon tolerance and renewal, power changes, a deleted group; budget and refusal reach the listeners | C-027, D-076 |
| `TestActions` (9) | Services end to end, later windows, a refusal before a deferred session is recorded | C-020 |
| `test_write_budget_pacing.py` (11) | Reserves for pacing, C-001, suspension and start; spent budget and refusal against the breaker; feed-in counter reset | C-001, C-024, C-040, D-076 |
| `test_e2e_local.py::TestLocalControl` (3) | Charge beside an owner's group, discharge across a reload to min SoC, a refusal's repair | C-025, C-026, C-029 |

## Config flow: entity mode at setup (D-060)

**Constraints**: P-005 (transparency); D-060
**Source**: `tests/test_config_flow.py`

| Test | Verifies | Constraint |
|---|---|---|
| `TestConfigFlowRouting::test_user_step_shows_menu_when_modbus_present` | foxess_modbus detected → cloud/entity menu offered | D-060 |
| `TestConfigFlowRouting::test_user_step_goes_straight_to_cloud_when_no_modbus` | no modbus → straight to cloud API-key step (no new step for cloud-only users) | D-060 |
| `TestConfigFlowEntityBranch::test_entity_step_shows_mapping_form` | entity branch shows the auto-detected mapping form | D-060 |
| `TestConfigFlowEntityBranch::test_entity_then_battery_creates_entry_without_api_key` | entity branch creates an entry with NO api_key; work-mode entity + battery options land in `options` (entity mode active) | D-060 |
| `TestSchemaBuildersNoEntry::*` | `entity_mapping_schema`/`battery_options_schema` accept `config_entry=None` (first-time setup) | D-060 |
| `test_locale_has_config_step_parity_with_en` (9 locales) | all 10 locales mirror en.json `config.step` keys + menu_options | C-020 |

## Smart Charge Pacing

**Constraints**: C-014
**Source**: `tests/test_smart_battery_algorithms.py`, `tests/test_init.py`

| Test | Verifies | Constraint |
|---|---|---|
| `TestCalculateChargePower::test_basic_calculation` | Energy pacing | -- |
| `TestCalculateChargePower::test_trajectory_behind_triggers_max_power` | Catch-up burst | C-014 |
| `TestCalculateChargePower::test_trajectory_ahead_resumes_normal` | Normal pacing after catch-up | C-014 |
| `TestCalculateChargePower::test_consumption_increases_power` | Load adds to charge power | -- |
| `TestCalculateDeferredStart::test_clamps_to_start` | Deferred never before window | -- |
| `TestCalculateDeferredStart::test_consumption_affects_deferral` | Load awareness | -- |
| `TestCalculateDeferredStart::test_taper_consumption_affects_deferral` | Taper path consumption headroom | C-014 |
| `TestCalculateDeferredStart::test_taper_starts_earlier_than_linear` | Taper ratios extend charge time | C-014 |

## Smart Charge Re-deferral (D-043)

**Constraints**: D-043, D-006
**Source**: `tests/test_charge_redeferral.py`

| Test | Verifies | Constraint |
|---|---|---|
| `TestChargeRedeferral::test_ahead_of_schedule_switches_to_self_use` | Re-defer when SoC ahead of schedule | D-043 |
| `TestChargeRedeferral::test_at_or_behind_schedule_keeps_charging` | No re-deferral when on track | D-043, D-006 |
| `TestChargeRedeferral::test_redeferral_clears_charging_started` | `charging_started` cleared on re-defer | D-043 |
| `TestChargeRedeferral::test_redeferral_saves_session` | Session persisted after re-defer | D-043 |
| `TestChargeRedeferral::test_resumes_charging_after_redeferral` | Forced charge resumes when deadline arrives | D-043 |

## WebSocket Data Mapping

**Constraints**: C-004, C-005, C-006
**Source**: `tests/test_realtime_ws.py`

| Test | Verifies | Constraint |
|---|---|---|
| `TestMapWsToCoordinator::test_real_world_sample` | Watts/1000 = kW | C-004 |
| `TestMapWsToCoordinator::test_basic_mapping_export` | Export direction from balance | C-006 |
| `TestMapWsToCoordinator::test_grid_importing_from_balance` | Import direction from balance | C-006 |
| `TestMapWsToCoordinator::test_grid_exporting_from_balance` | Export direction from balance | C-006 |
| `TestMapWsToCoordinator::test_grid_fallback_to_gridstatus` | Fallback when data missing | C-006 |
| `TestMapWsToCoordinator::test_grid_balance_unreliable_unmeasured_generation` | Balance diverges from grid (external gen) → gridStatus fallback | C-006 |
| `TestMapWsToCoordinator::test_grid_balance_unreliable_importing` | Balance diverges from grid (importing) → gridStatus fallback (cold start) | C-006 |
| `TestGridDirectionEvCharger::*` | Live 2026-10-27 EV samples: charger node, signed `gridToHidden`, 48x divergence, export sample | C-006 |
| `TestGridDirectionTracker::*` | Variable 4-8 kW unmeasured load, ~3x ratio, hold, learned gridStatus, GH #3 | C-006 |
| `TestGridDirectionFlagOptional::*` | `gridToHidden` missing, `"--"`, empty, unparseable or 0: the balance decides, `gridStatus` is ignored | C-006 |
| `TestStaleness::test_stale_messages_skipped` | timeDiff > 30 filtered | C-005 |
| `TestOverlapReconnect::*` (24 tests) | Proactive handover (fake sockets): fires at the interval and not before, seamless swap (no `on_disconnect`, no WARNING, no lost frame, logged at DEBUG only), retry delay doubles up to a cap and resets after a successful handover, old socket quiet/stale/closed during handover is not an error, silent, cached-stale, implausible-until-corroborated or unreachable new socket does not swap (old kept, retried / normal stale path), `async_disconnect`/`request_stop`/`_stop_event` leave no tasks or sockets, tracker, anchor and pending survive the swap, 120 s dropped-frames rule still fires and waits for a handover in progress | C-005, C-020 |
| `TestStreamCutAtFixedAge::*` (2 tests) | Stream cut at a fixed age: no data gap with overlap reconnect; baseline without it shows the old 30 s gap | C-005, C-020 |
| `test_overlap_reconnect_against_the_simulator` | Real sockets against the simulator's `ws_stream_cutoff_s` mode, newest-client-wins | C-005, C-020 |
| `test_getdata_after_the_cut_only_returns_a_cached_frame` | Simulator past the cut answers getdata with one cached stale frame (discarded); stale-timeout reconnect restores live data | C-005 |
| `TestIsPlausible::*` (11 tests) | >10x divergence filter | C-004 |
| `TestWsPlausibilityFilter::*` (3 tests) | Plausibility in WS listen loop | C-004 |
| `TestPlausibilityLockup::*` (10 tests) | Settled level after a spike, EV start/stop, lone glitch still dropped, reconnect after 120 s of only dropped frames | C-004, C-005 |

## Coordinator & Data Injection

**Constraints**: C-007
**Source**: `tests/test_coordinator.py`

| Test | Verifies | Constraint |
|---|---|---|
| `TestInjectRealtimeData::test_basic_merge` | WS merges into coordinator | -- |
| `TestInjectRealtimeData::test_feedin_trapezoidal_integration` | Trapezoidal feed-in integration | C-007 |
| `TestInjectRealtimeData::test_rest_poll_resets_integration_state` | REST resets WS state | C-007 |
| `TestInjectRealtimeData::test_feedin_not_integrated_on_first_ws_update` | No integration without baseline | C-007 |
| `TestWorkMode::test_work_mode_failure_is_non_fatal` | Graceful degradation | -- |

## Taper Model

**Constraints**: C-014
**Source**: `tests/test_taper.py`

| Test | Verifies | Constraint |
|---|---|---|
| `TestRecordCharge::test_ratio_clamped_above` | Ratio capped at MAX_RATIO | C-014 |
| `TestRecordCharge::test_ratio_clamped_below` | Ratio floored at MIN_RATIO | C-014 |
| `TestRecordCharge::test_ignores_implausibly_low_actual` | Quality gate: actual >= 50W | C-014 |
| `TestRecordCharge::test_ignores_low_requested_power` | Quality gate: requested >= 500W | C-014 |
| `TestIsPlausible::test_corrupted_profile_not_plausible` | Plausibility check | C-014 |
| `TestSerialization::test_from_dict_clamps_ratios` | Safe deserialization | C-014 |
| `TestRecordChargeTemp::*` | Temperature factor recording | C-014 |
| `TestTempFactor::*` | Temperature factor query + nearest-neighbour | C-014 |
| `TestEstimateChargeHours::*` | Taper-aware time estimation | C-014 |

## Taper Observation Recording

**Constraints**: C-014
**Source**: `tests/test_taper_observation.py`

| Test | Verifies | Constraint |
|---|---|---|
| `TestMetRequestIsNotTaper` (5) | A met paced request creates no bin and no temperature streak; it only raises a lower bin to `actual / max` | C-014 |
| `TestShortfallIsTaper` (4) | A shortfall records `actual / max_power_w`; a met full-power request records "no taper"; a sustained shortfall records temperature | C-014 |
| `TestDischargeRequestExcludesOtherLimits` (5) | Solar, a configured export limit and the export actuator are not taper; an actuator the session has not written yet, and missing inputs, only raise bounds | C-014 |
| `TestQualityGates` (2) | D-012 gates unchanged | C-014 |
| `test_taper.py::TestSerialization::test_profile_learned_by_the_old_rule_is_discarded` | Version-1 profiles are discarded on load | C-014 |

## Schedule Merging (FoxESS API)

**Constraints**: C-008, C-009, C-010, C-011
**Source**: `tests/test_init.py`

| Test | Verifies | Constraint |
|---|---|---|
| `TestSanitizeGroup::test_strips_unknown_keys` | Extra field stripping | C-011 |
| `TestSanitizeGroup::test_clamps_fd_soc_to_api_minimum` | fdSoc >= 11 | C-008 |
| `TestIsPlaceholder::test_invalid_mode_is_placeholder` | Placeholder detection | C-010 |
| `TestIsPlaceholder::test_zero_duration_selfuse_is_placeholder` | Zero-duration filter | C-010 |
| `TestResolveStartEnd::test_crosses_midnight_rejected` | No midnight crossing | C-009 |
| `TestMergeWithExisting::test_rejects_schedule_with_backup_mode` | Unmanaged mode guard | -- |

## Device-Declared Scheduler Ranges (C-042)

**Constraints**: C-042, C-008, C-025, C-020, C-026
**Source**: `tests/test_scheduler_device_limits.py` (14 tests)

Drives the real `Inverter` / `FoxESSClient` / `FoxESSCloudAdapter`
against the simulator shaped like each failing model (declared
`fdpwr` / `fdsoc` ranges, `workmode.enumList`, `deviceType`,
`/op/v3/device/scheduler/get`). Issues #12, #14, #17.

| Test | Verifies | Constraint |
|---|---|---|
| `TestForceDischargeAgainstDeclaredLimits::test_force_discharge_accepted_on_h3` | H3-12.0-M full-power discharge is not rejected with 40257 | C-042 |
| `::test_feedin_accepted_on_evo` | EVO 10-5-H feed-in write accepted | C-042 |
| `::test_self_use_teardown_accepted_on_h3` | SelfUse baseline (teardown) accepted | C-025 |
| `::test_max_power_reported_within_declared_limit` | Pacing ceiling = declared max, not the overshoot | C-042 |
| `::test_explicit_power_above_declared_limit_accepted` | User-supplied `power:` above the ceiling is clamped, not refused | C-042 |
| `TestDeclaredCeilingAboveCapacityRating::test_declared_ceiling_raises_the_rating` | KH9.9: declared 10400 W used over the truncated 9450 W (issue #34) | C-042 |
| `::test_full_power_write_uses_the_declared_ceiling` | Full-power discharge writes the declared ceiling | C-042 |
| `TestNoRegressionForWorkingModels::test_kh10_payload_unchanged` | KH10 payload byte-identical (declared max == capacity × 1050) | C-042 |
| `::test_schedule_write_event_reports_payload_as_written` | `schedule_write` event carries the clamped payload | D-049 |
| `::test_properties_endpoint_absent_falls_back_to_capacity` | No declared properties → previous behaviour unchanged | C-042 |
| `::test_missing_capacity_still_raises` | Missing `capacity` still fails setup loudly (issue #13 is separate) | -- |
| `TestModelStringIsIrrelevant::test_absent_device_type_still_writes` | Absent `deviceType` does not affect payload construction | C-042 |
| `::test_unrecognised_device_type_still_writes` | Unknown model string does not affect payload construction | C-042 |
| `::test_device_type_is_surfaced_for_diagnostics` | `inverter_model` reports the real model name | C-020, C-026 |
| `TestWorkModeEnumeration::test_unsupported_mode_warns_with_supported_list` | Undeclared work mode logs the supported list; write still attempted | C-020 |
| `TestThroughCloudAdapter::test_apply_mode_force_discharge_accepted` | Production adapter path accepted end-to-end | C-042 |

## Session Management & Service Handlers

**Constraints**: C-003, C-012, C-013, C-016, C-024, C-025
**Source**: `tests/test_init.py`, `tests/test_services.py` (108 tests)

| Test | Verifies | Constraint |
|---|---|---|
| `TestResolveStartEnd::test_exceeds_max_hours` | 4-hour cap | C-013 |
| `TestResolveStartEnd::test_zero_duration_rejected` | Positive duration required | C-013 |
| `TestHandleSmartCharge::test_soc_unavailable_aborts_after_threshold` | SoC unavailable cancels charge | C-012 |
| `TestHandleSmartCharge::test_soc_available_resets_unavailable_count` | Available SoC resets counter | C-012 |
| `TestSessionPersistence::*` (3 tests) | Session survives restarts | C-003 |
| `TestRecoverSessions::*` (13 tests) | Session recovery on startup | C-003, C-024, C-027 |
| `TestSocStabilityCounters::*` (4 tests) | Below-min confirmation counter | C-002 |
| `TestCheckScheduleSafe::*` (7 tests) | Unmanaged mode rejection | C-018 |
| `TestTransientApiErrorResilience::test_charge_survives_transient_api_error` | Single API error retried | C-024 |
| `TestTransientApiErrorResilience::test_discharge_survives_transient_api_error` | Single API error retried | C-024 |
| `TestTransientApiErrorResilience::test_charge_aborts_after_repeated_errors` | Consecutive errors abort | C-024 |
| `TestStaleWorkModeAfterCleanupFailure::test_clear_overrides_clears_work_mode_immediately` | Session cancel hook fires from all paths | C-024, C-025 |
| `TestStaleWorkModeAfterCleanupFailure::test_failed_cleanup_schedules_pending_retry` | Failed cleanup stores pending retry | C-024, C-025 |
| `TestHandleSmartDischarge::test_deferred_to_discharging_triggers_ws` | WS connects on deferred→active transition | C-024 |

## Structured Session Logging

**Constraints**: C-020
**Source**: `tests/test_structured_logging.py` (12 tests)

| Test | Verifies | Constraint |
|---|---|---|
| `TestSessionContextFilter::test_injects_charge_session_context` | Charge fields on log record | C-020 |
| `TestSessionContextFilter::test_injects_discharge_session_context` | Discharge fields on log record | C-020 |
| `TestSessionContextFilter::test_empty_dict_when_no_session_active` | No session = empty context | C-020 |
| `TestSessionContextFilter::test_never_suppresses_records` | Filter never drops records | C-020 |
| `TestSessionContextFilter::test_discharge_wins_session_type_when_both_active` | Discharge takes priority | C-020 |
| `TestSessionContextFilter::test_survives_getter_exception` | Graceful degradation | C-020 |
| `TestSessionContextFilter::test_missing_fields_are_skipped` | Sparse state handled | C-020 |
| `TestInstallRemove::test_roundtrip` | Install/remove lifecycle | C-020 |
| `TestInstallRemove::test_filter_enriches_records_through_logger` | End-to-end enrichment | C-020 |
| `TestDebugLogHandlerWithSession::test_handler_includes_session_in_buffer` | Session in debug sensor | C-020 |
| `TestDebugLogHandlerWithSession::test_handler_omits_session_when_empty` | No session = no key | C-020 |
| `TestDebugLogHandlerWithSession::test_handler_omits_session_when_attr_is_empty_dict` | Empty dict = no key | C-020 |

## Structured Events — Emission Paths and Propagation (D-049, D-050)

**Constraints**: C-020, C-026
**Source**: `tests/test_events.py` (22 tests, 2026-04-25 additions),
`tests/test_sensor_listener_safety.py` (7 tests, 2026-04-25)

| Test | Verifies | Constraint |
|---|---|---|
| `TestInverterScheduleWriteEmission::test_set_schedule_emits_event_with_groups_and_response` | API-layer emission fires with `groups` + `response` payload | D-049 |
| `TestInverterScheduleWriteEmission::test_set_schedule_payload_is_json_serialisable` | Event payload round-trips through JSON for replay harness | D-049 |
| `TestInverterScheduleWriteEmission::test_set_work_mode_emits_event` | `self_use` / `force_charge` / `force_discharge` all route through `_post_schedule` | D-049 |
| `TestInverterScheduleWriteEmission::test_smart_charge_service_emits_schedule_write` | End-to-end service call produces event | D-049 |
| `TestInverterScheduleWriteReachesParentHandler::test_schedule_write_reaches_parent_handler_with_child_warning_level` | Reproduces 2026-04-25 production symptom: child logger at WARNING no longer drops INFO events | D-050 |
| `TestInverterScheduleWriteReachesParentHandler::test_schedule_write_reaches_parent_handler_from_executor_default_levels` | Baseline — default levels still reach the parent handler | D-050 |
| `TestInverterScheduleWriteReachesParentHandler::test_schedule_write_with_session_context_survives_child_override` | Session-context enrichment survives the dispatch change | C-020, D-050 |

## Sensor-Listener Write Safety (D-048)

**Constraints**: C-020, C-026
**Source**: `tests/test_sensor_listener_safety.py` (7 tests)

| Test | Verifies | Constraint |
|---|---|---|
| `TestSensorListenerFailureSurfacesRepair::test_failing_listener_does_not_halt_iteration` | Load-bearing: sensor B still updates when sensor A raises | D-048, C-020 |
| `TestSensorListenerFailureSurfacesRepair::test_repair_issue_created_with_entity_id` | Repair issue carries the offending entity_id | D-048, C-026 |
| `TestSensorListenerFailureSurfacesRepair::test_repeated_failures_do_not_spam` | Idempotent registration — one issue, not N | D-048 |
| `TestSensorListenerFailureSurfacesRepair::test_recovery_dismisses_repair` | Next successful write clears the Repair | D-048 |
| `TestSensorListenerFailureSurfacesRepair::test_pattern_applies_to_other_sensor_classes` | Helper works with any sensor class (OverrideStatusSensor + SmartOps) | D-048 |
| `TestSensorListenerFailureSurfacesRepair::test_helper_logs_the_exception` | Log emission still fires, naming the sensor | D-048 |
| `TestSafeWriteHelperHappyPath::test_no_issue_when_write_succeeds` | Wrapper invisible on the happy path | D-048 |

## Brand-Agnostic Contract (C-040)

**Constraints**: C-040 (brand-agnostic code has brand-agnostic tests),
C-021, C-039 (the structural sibling invariants)
**Source**: `tests/test_smart_battery_agnostic.py` (15 tests)

Exercises `smart_battery/` code using only `smart_battery/` types +
the `FakeAdapter` test double from `smart_battery/testing.py`.
**No brand-specific imports.** A test that passes here is proof the
exercised code paths are genuinely brand-agnostic and will run
unchanged against any correct `InverterAdapter` implementation.

| Test class | Coverage |
|---|---|
| `TestFakeAdapterProtocolConformance` | `FakeAdapter` satisfies every `InverterAdapter` Protocol method; any new Protocol method surfaces here. |
| `TestFakeAdapterRecordsCalls` (7) | Canonical recording patterns: `apply_mode_calls`, `remove_override_calls`, `set_export_limit_calls`, `get_export_limit_w` behaviour, `modes_applied`/`power_sequence` accessors, `reset()` semantics. |
| `TestFakeAdapterInvariants` (4) | Protocol contract: apply_mode/remove_override/set_export_limit_w return None; get_max_power_w is sync + returns int. |
| `TestFakeAdapterUsageAgainstListenerAssertions` (3) | Example patterns for brand-agnostic listener tests: canonical charge sequence, export-limit tapering sequence, **inline self-check** that this module does not import from brand-specific code (C-040 structural assertion). |

See `smart_battery/testing.py` for the FakeAdapter contract. When
writing tests for new code under `smart_battery/`, use the
`fake_adapter` fixture from `tests/conftest.py` (or instantiate
`FakeAdapter` directly for custom configuration). Do NOT reach
into brand-specific modules — that defeats the point of C-040.

## SmartOperations Sensor Options Coverage (C-038)

**Constraints**: C-038, C-020
**Source**: `tests/test_sensor.py::TestSmartOperationsSensorOptionsCoverage`
(12 tests, 2026-04-25)

Parametrised over every string `SmartOperationsOverviewSensor.native_value`
can return (idle, error, charging, deferred, scheduled, target_reached,
charge_discharge_active, discharging, discharge_deferred,
discharge_scheduled, discharge_suspended — 11 values), plus one HA-state
roundtrip assertion that fails with the exact production `ValueError`
the live 2026-04-25 freeze produced. Structural: any future addition to
`native_value` without a matching `_attr_options` entry is caught
immediately.

## Sensor Display

**Constraints**: --
**Source**: `tests/test_sensor.py` (86 tests)

Key tests:
- Override status formatting (charge/discharge/deferred/idle)
- Progress bar trajectory (charge rises, discharge falls)
- Deferred start display (time until start, clamped to window)
- Grid export limit: 3 tests verifying deferred countdown accounts for
  `grid_export_limit_w` (D-044) — capped export rate, consumption
  interaction, feedin deadline
- Graceful degradation when data missing

## Card Staleness Indication (C-020)

**Constraints**: C-020
**Source**: `tests/test_overview_card_stale.py` (13 tests, 2026-08-27),
`tests/e2e/test_ui.py::TestOverviewCard::test_normal_api_age_is_not_flagged_stale`

The overview card computes its data age client-side as
`Date.now() - last_update`, so a frontend that has lost its WebSocket
shows an age that grows without bound while every reading on the card is
frozen — reported in production as "API - 45m" while the integration was
polling successfully every 5 minutes. The card now separates
`hass.connected === false` (check the browser) from genuinely aged data
(check the inverter), dims and desaturates the readings behind a
full-strength banner, and uses per-source thresholds (WS 60 s, REST
900 s) instead of a flat 30 s that fired for ~90% of every poll interval.

Tests drive the shipped card in a real Chromium DOM with a stub `hass`,
and assert *computed* `opacity` and `filter` rather than class names, so
a class rename that broke the visual treatment would still fail. The
stub carries `data_source` attributes on the role entities because that
is where `_getDataSource` reads from — a stub without them silently
falls back to the default threshold and the WS boundary case cannot be
exercised.

## Control Card Staleness and Cancel Acknowledgement (C-020)

**Constraints**: C-020, C-029, C-031
**Source**: `tests/test_control_card_stale.py` (40 tests, 2026-09-04),
`tests/e2e/test_ui.py::TestControlCardStaleness` (3 tests),
harness `tests/card_dom.py`

The staleness treatment above shipped on the *overview* card only. The
control card — which owns Cancel, Charge and Discharge — got nothing,
which is the worse half: a stale overview shows misleading numbers, a
stale control card invites the user to act on them. Reported in
production on 1.0.22-beta.5 as "cancel is broken", when the cancel had
in fact worked twice and the browser had stopped receiving updates.

Covered behaviour:

- **Disconnected** (`hass.connected === false`): banner naming the
  *connection*, readings dimmed and desaturated, and Charge, Discharge
  and Cancel all disabled with the reason stated. A service call cannot
  be delivered over a dead WebSocket, so an enabled button is a lie.
- **Connected but stale data**: banner naming the *data*, readings
  dimmed, controls deliberately left **enabled** — the user may be
  cancelling because they can see something is wrong, and HA acts on
  server-side truth rather than on this browser's snapshot.
- **Per-source thresholds** with the boundary either side, from the
  shared `foxess-stale.js` table (WS 60 s, REST/Modbus 900 s).
- **Cancel acknowledgement**: appears on the confirming click, clears on
  the first genuine session news, bounded at 15 s so it cannot stick,
  surfaces a rejected `callService` in words, and its failure notice does
  not outlive the session it was about.
- **Shared-module deployment**: every sibling module a card imports must
  exist and be registered as a static path but *not* as a Lovelace
  resource. A sibling import that 404s takes the whole card down.

Cards are loaded as ES **modules over a routed origin** rather than
injected with `add_script_tag(path=...)`. That is how HA serves them
(`res_type: "module"`) and the only form in which a shared sibling import
resolves; `tests/test_overview_card_stale.py` and
`tests/test_card_entity_resolution.py` moved to the same harness.

Visual assertions use *effective* opacity and filter — multiplied up to
the shadow root — because opacity does not inherit and an ancestor's
filter does not appear in a descendant's computed style, so an element's
own values cannot reveal that a parent rule is dimming it.

## PV-Only Energy vs Inverter Output Energy (C-041)

**Constraints**: C-020, C-028, C-033, C-041
**Source**: `tests/test_pv_energy_sensor.py` (63 tests, 2026-08-26),
`tests/e2e/test_e2e.py::TestEnergyDashboardSolarSource` (3 tests)

`TestPvStringPowerSensors` (19 tests) covers per-string PV3/PV4 power
(issue #15): polled variables, descriptor parity derived from the PV1
descriptor rather than hardcoded, distinct per-string values over the
real REST path, graceful unavailability on a 2-string model that omits
the variables, locale completeness across all 11 catalogues, and icons.
E2E `test_pv3_and_pv4_report_per_string_power` enables the two
disabled-by-default entities in real HA and asserts they carry their
own distinct readings.

Reproduces and guards the production report where the sensor named
"Solar Generation Energy" / "Solarenergie" (fed by the inverter's AC
*output* counter `generation`) climbed all night while the panels
produced nothing, double-counting battery discharge on the HA Energy
dashboard. The unit tests drive the real REST path — `FoxESSClient` →
`/op/v0/device/real/query` → `Inverter` → `FoxESSDataCoordinator` →
`FoxESSPolledSensor` — against the simulator (C-028), and resolve "the
entity HA presents as solar" from the *translation catalogue*, because
`_attr_translation_key` (not the descriptor's `name` field) is what HA
displays.

Cases: PV zero + battery discharging (the solar-energy entity must not
move); PV producing while the battery also discharges (must rise, and
by strictly less than inverter output); every energy sensor named as
solar must be fed by a PV-only variable, checked against both the
English and German catalogues; `PVEnergyTotal` unsupported by the model
(entity unavailable, poll survives, all other sensors unaffected —
the real API silently omits unsupported variables with `errno: 0`);
value present but `null` (unavailable, never 0 on a `TOTAL_INCREASING`
sensor); the renamed output sensors still track inverter output;
translation-key / unique-id stability (upgrade safety for existing
installs); locale completeness for the new `pv_energy` key; and the
API reference wording that originated the mislabelling.

Simulator fidelity landed with the tests (C-033): `generation` /
`generationPower` now model inverter AC output (`load + export −
import`) rather than PV yield, `PVEnergyTotal` is served PV-only, and
an `unsupported_variables` seam models the real API's silent omission
of variables a device does not report.

## Rolling-Median WS Power Display Filter (D-054)

**Constraints**: C-020, C-038
**Source**: `tests/test_sensor.py::TestFoxESSPolledSensor` (rolling-median
cases, 2026-04-28)

Verifies the 3-sample rolling median applied in `FoxESSPolledSensor.
native_value` to the seven WS-fed display power channels
(batChargePower, batDischargePower, loadsPower, pvPower,
gridConsumptionPower, feedinPower, meterPower). Tests cover: fewer
than three samples returns the most recent value (no latency for the
first push); three-sample window returns the median, rejecting a
single-frame outlier; cumulative energy counters / SoC / voltage /
current / temperature / frequency are NOT filtered; `coordinator.data`
retains raw values for the control path (C-038 parity preserved);
`None` raw readings surface as unavailability rather than a stale
median.


## Locale-Safe Operations Entity Resolution (D-053)

**Constraints**: C-020
**Source**: `tests/test_card_entity_resolution.py` (7 tests,
2026-04-25)

Drives the control-card + taper-card JS in a Playwright-chromium
stub, reproducing the exact DE-locale symptom where the hard-coded
English default prevented the card from finding the translated
`smart_operations` entity ID. Four cases fail against pre-fix card
code (DE and FR control-card resolution, DE taper-card resolution,
taper-card entity_map WS subscription); three passed throughout
(backwards-compat for explicit `operations_entity:` YAML overrides,
graceful degradation when the WS command fails, source-level guard
that greps card JS for direct `this._config.operations_entity`
reads).

## is_effectively_charging Stability (D-055)

**Constraints**: C-038, C-020
**Source**: `tests/test_is_effectively_charging_stability.py::TestIsEffectivelyChargingStability`
(4 tests, 2026-04-28)

Drives `is_effectively_charging()` with realistic input-noise
sequences — ±0.1% SoC jitter (BMS reporting granularity) and
±0.4 kW `net_consumption_kw` jitter (appliance cycling, solar
flicker) — and asserts the phase does NOT flip under noise once
the listener has committed a `deferred_start`. Neighbourhood cases
confirm that a real qualitative change (deadline crossed, SoC
reaching target) flips phase promptly. The listener's
`deferred_start_committed` writes at the normal-path, re-deferral,
and post-completion clear points each get a dedicated case.

## Entity Mode (Modbus Interop)

**Constraints**: --
**Source**: `tests/test_entity_mode.py` (25 tests)

Key tests:
- Work mode mapping (SelfUse/ForceCharge/ForceDischarge)
- Entity state reading with unavailable fallback
- Power and SoC entity writes
- Unit conversion: W→kW, Wh→kWh via HA's built-in converters
- All 9 entity mappings populated via `build_entity_map` 3-tuples

## Config Flow

**Constraints**: --
**Source**: `tests/test_config_flow.py` (16 tests)

Key tests:
- API key validation, error handling
- Web credential hashing on save
- foxess_modbus entity auto-detection
- Reconfigure flow for web credentials

## BMS Temperature (Web Portal)

**Constraints**: C-020
**Source**: `tests/test_web_session.py` (12 tests)

| Test | Verifies | Constraint |
|---|---|---|
| `TestBMSBatteryTemperature::test_temperature_returned_from_device_detail` | Temperature from GET /dew/v0/device/detail | C-020 |
| `TestBMSBatteryTemperature::test_temperature_as_plain_number` | Plain numeric temperature format | C-020 |
| `TestBMSBatteryTemperature::test_temperature_as_string_value` | String temperature value (real API format) | C-020 |
| `TestBMSBatteryTemperature::test_temperature_none_when_no_battery_data` | Graceful degradation (missing battery) | -- |
| `TestBMSBatteryTemperature::test_temperature_none_when_temp_field_missing` | Graceful degradation (missing temp) | -- |
| `TestBMSBatteryTemperature::test_temperature_none_when_endpoint_errors` | Graceful degradation (API error) | -- |
| `TestBatteryDetailEndpoint::test_uses_get_with_compound_id_and_category` | GET method, compound ID query param, category=battery | C-020 |
| `TestBatteryDetailEndpoint::test_token_plumbing_end_to_end` | Token plumbing: login → GET request headers | C-020 |
| `TestBatteryDetailEndpoint::test_login_failure_returns_none` | Graceful degradation (login failure) | -- |
| `TestCompoundIdFromWebSocket::test_compound_id_extracted_from_ws_message` | batteryId@batSn extracted from WS bat node | C-020 |
| `TestCompoundIdFromWebSocket::test_no_compound_id_without_battery_id` | No compound ID when batteryId missing | -- |
| `TestCompoundIdFromWebSocket::test_no_compound_id_without_bat_sn` | No compound ID when multipleBatterySoc empty | -- |

## API Client

**Constraints**: --
**Source**: `tests/test_client.py` (9 tests)

Key tests:
- Request signing (MD5 with CRLF separators)
- Rate limit retry (errno 40400)
- Transient error retry (502/503)

## Binary Sensors

**Constraints**: --
**Source**: `tests/test_binary_sensor.py` (14 tests)

Key tests:
- Smart charge/discharge active status
- Graceful off when data missing

## Simulator Model

**Constraints**: C-028, C-033
**Source**: `tests/test_simulator_model.py` (22 tests)

Key tests:
- Charge/discharge taper modelling (BMS CV phase)
- Battery efficiency factor (round-trip losses)
- SelfUse solar routing at full SoC
- ForceCharge solar contribution
- Power fuzzing jitter

## Vendored Code Sync

**Constraints**: C-015, C-016, C-021
**Source**: `tests/test_smart_battery_sync.py`

| Test | Verifies | Constraint |
|---|---|---|
| `test_vendored_copy_matches_canonical` | Byte-identical copies | C-015 |
| `test_smart_battery_has_no_brand_imports` | No foxess imports in smart_battery/ | C-021 |
| `test_cancel_smart_session_is_synchronous` | cancel_smart_session is sync (no awaits) | C-016 |

## Card Translation Coverage (D-051)

**Constraints**: C-020
**Source**: `tests/test_card_translations.py` (4 tests)

Parses each card JS file's `TRANSLATIONS = {...}` table via regex
and asserts that every non-English locale carries every key defined
by the English table.  Guards against the beta.7-class bug where a
missing locale key leaves the user looking at the raw key name.

| Test | Verifies | Constraint |
|---|---|---|
| `test_all_locales_cover_english_keys[foxess-control-card.js]` | Control card locales carry all English keys | C-020 |
| `test_all_locales_cover_english_keys[foxess-taper-card.js]` | Taper card locales carry all English keys | C-020 |
| `test_parser_finds_expected_locales` | Control card has exactly 10 locales (parser self-check) | C-020 |
| `test_new_keys_present_in_every_locale` | UX #4/#6/#8 keys present in every locale | C-020, D-051 |

## Test Infrastructure Guards (C-031)

**Constraints**: C-031 (no flaky tests), C-043 (host-resource
isolation per checkout and run), C-020 (observability)
**Source**: `tests/test_e2e_page_fixture.py` (15 tests),
`tests/test_e2e_lovelace_panel_load_error.py` (11),
`tests/test_e2e_container_isolation.py` (32),
`tests/test_soak_results_db.py::TestSaveRunViolationPersistence` (2)

Unit tests that guard the *test infrastructure itself* — helpers
and fixtures whose correctness is invisible to production code but
whose failure erodes test confidence.  The page-fixture helpers
exercise the staged Lovelace-panel wait (see C-031 and the
`hui-root` signal change), isolating the retry / budget / predicate
logic from the real HA container so future flakes can be
reproduced deterministically.  The SoakRecorder persistence test
ensures invariant-violation detail reaches the SQLite events
table (so post-mortem analysis isn't reduced to a bare counter).

| Test | Verifies | Constraint |
|---|---|---|
| `TestWaitForLovelacePanelStagedBudget::*` (3) | Each stage bounded, at least one stage ≥ 10s, all ≤ overall budget | C-031 |
| `TestWaitForLovelacePanelRetries::*` (4) | Retry on execution-context-destroyed / navigating errors; propagate unrelated errors | C-031 |
| `TestWaitForLovelacePanelNavigationDuringPanelRender::*` (2) | Final-stage predicate must include a stable signal beyond bare attach; post-nav retry must use remaining overall budget | C-031 |
| `TestWaitForLovelacePanelCloudVariantSignalStability::*` (2) | `hui-root` presence is sufficient (stronger than `panel.hass` which races with navigation wire-up) | C-031 |
| `TestWaitForLovelacePanelEntityModeInitRace::*` (4) | Final-stage predicate accepts `hui-root` as settled signal even when `main.hass.connected` is transiently false (entity-mode WS flap during input-helper state burst, 74951ms timeout in Flaky Test Detection) | C-031 |
| `TestPanelLoadErrorIsDetectedInTheDom::*` (3) | Against a real Chromium shadow DOM: HA's `hass-error-screen` ("Error while loading page lovelace.", two shadow hops deep) trips `_LOVELACE_FAIL_CHECK` and is named with its message in `_DOM_SUMMARY_JS`; a healthy dashboard does not trip it | C-031 |
| `TestPanelLoadErrorRecovery::*` (4) | A terminal panel-load error raises `E2EPanelLoadError` and earns one bounded re-navigation; a plain timeout earns none (the fix must not become a blind retry) | C-031 |
| `TestBrowserDiagnosticsAreCaptured::*` (2) | Console errors / page errors / failed requests are recorded and reach both the failure message and a `.log` artefact — the diagnosability gap that hid this failure for three months | C-031 |
| `TestPageFixtureRoutesThroughRecovery::*` (2) | Structural: the `page` fixture opens the dashboard through `open_lovelace_dashboard` with diagnostics attached, never a bare `_wait_for_lovelace_panel` | C-031 |
| `TestSaveRunViolationPersistence::test_violations_persisted_as_events` | Each InvariantViolation persisted as event_type='violation' with rule + detail | C-020 |
| `TestSaveRunViolationPersistence::test_no_violation_events_when_clean` | Clean run produces zero violation events (not a tautology fix) | C-020 |
| `TestPlaywrightFixtureIsolation::*` | pytest-playwright session fixture leaks the greenlet-backed event loop on the xdist main-thread worker; function-scoped override in `tests/conftest.py` releases the context per-test. Deterministic reproduction under `-p no:randomly` (2026-04-28) | C-031 |
| `TestSafeScreenshot::*` + `TestSafeEvaluate::*` | `_safe_screenshot` / `_safe_evaluate` retry on "Element is not attached to the DOM" / "Execution context was destroyed" / "Target closed" after `networkidle`; unrelated errors (genuine `Timeout`, etc.) propagate unchanged. Mirrors the `_find_card` retry pattern so all gallery-screenshot and card-injection tests inherit the recovery (2026-04-28) | C-031 |
| `TestContainerNamePerCheckoutAndRun::*` (8) | Container names differ across two *simultaneous* runs of one checkout (real subprocesses), across eight concurrent runs, and across checkouts; stable within a run so teardown resolves what setup created; valid podman identifiers for serial, single- and 32-worker runs | C-043 |
| `TestLeftoverCleanupOwnership::*` (12) | Cleanup reclaims this run's own container and a *crashed* run's leftover of this checkout, and refuses a live sibling worker's, another checkout's (dead-looking or not), and the legacy unqualified `ha-e2e-gw0` / `ha-soak-gw0` names | C-043 |
| `TestSoakAndE2ECoexist::*` (4) | `tests/soak/` shares the naming helper rather than building its own scheme, so a soak run and an E2E run can overlap on one host | C-043 |
| `TestPortAllocationCollisionProof::*` (5) | Allocator never returns a bound or already-claimed port, reaps a dead owner's claim, and six concurrent *live* runs drawing 50 ports each (x4 rounds) share none. Pre-fix the probe-and-release allocator duplicated ports in 5 of 6 rounds | C-043 |

## CI Hygiene

**Constraints**: — (structural; not a product constraint)
**Source**: `tests/test_docs_jekyll_liquid.py` (25 tests,
parametrised over every `docs/**/*.md`)

{% raw %}
A static-scan test that blocks Jekyll/Liquid syntax errors in
published docs *before* they break the GitHub Pages build.  The
`pages-build-deployment` workflow processes `docs/` via
Jekyll+Liquid on every push to `main`, and HA template examples
(`{% set %}`, `{% if %}`, `{% for %}` — legitimate Jinja that
users copy into Lovelace markdown cards) collide with Liquid's
tag parser.  Fix: wrap Jinja regions in `{% raw %}...{% endraw %}`.
(Note: `render_with_liquid: false` frontmatter is a Jekyll-4.0+
feature and is silently ignored by github-pages, which is pinned
to Jekyll 3.10 — `{% raw %}` is the only reliable escape.)
{% endraw %}

| Test | Verifies | Constraint |
|---|---|---|
| `test_docs_markdown_is_jekyll_liquid_safe` (25, parametrised over every docs/*.md) | No unescaped, un-opted-out Jinja tags in published markdown | -- |

## E2E Tests (Containerised HA + Simulator + Playwright)

**Source**: `tests/e2e/test_e2e.py`, `tests/e2e/test_ui.py` (counts via `scripts/test_summary.py`)
**Infrastructure**: Podman HA container, FoxESS simulator, Playwright Chromium

| Test | Verifies | Constraint |
|---|---|---|
| `TestSmartDischarge::test_discharge_starts` | Service → schedule → state transition | C-001 |
| `TestSmartDischarge::test_discharge_drains_battery` | SoC decreases during discharge | C-001, C-002 |
| `TestSmartCharge::test_charge_starts` | Charge service + state transition | -- |
| `TestEntityMode::test_self_use_on_clear` | Entity mode override cleanup | C-025 |
| `TestEntityMode::test_work_mode_entity_updated` | Entity mode write | -- |
| `TestEntityMode::test_power_entity_written` | Entity mode power write | -- |
| `TestFaultInjection::test_ws_unit_mismatch_handled` | WS kW/W unit detection | C-004 |
| `TestDataSource::test_api_source_when_idle` | data_source attribute = "api" | C-020 |
| `TestDataSource::test_ws_always_connects_without_session` | ws_mode=always activates WS at startup | C-020 |
| `TestDataSource::test_ws_connects_after_deferred_start` | WS connects on deferred→active | C-001 |
| `TestDataSource::test_ws_connects_on_second_session` | WS reconnects for new session | C-003 |
| `TestDataSource::test_ws_recovers_after_stream_stolen` | WS reconnects after theft | C-024 |
| `TestDataSource::test_ws_reconnects_after_reload_at_max_power` | WS reconnects after reload | C-024 |
| `TestDataSource::test_ws_mode_persists_via_options_flow` | ws_mode saved in options | C-020 |
| `TestDataSource::test_ws_linger_captures_post_discharge_data` | Linger captures post-session data after override removal | C-007, C-020 |
| `TestFeedinPacing::test_feedin_power_adjusts_over_time` | Feed-in pacing E2E | C-001 |
| `TestReloadRecovery::test_discharge_resumes_after_reload` | Discharge survives HA restart | C-024, C-025 |
| `TestReloadRecovery::test_charge_resumes_after_reload` | Charge survives HA restart | C-024, C-025 |
| `TestReloadRecovery::test_ws_reconnects_after_discharge_reload` | WS reconnects after restart | C-024 |
| `TestReloadRecovery::test_ws_reconnects_after_charge_reload` | WS reconnects after restart | C-024 |
| `TestReloadRecovery::test_idle_after_reload_with_no_session` | Clean state after no-session restart | C-025 |
| `TestReloadRecovery::test_entity_mode_discharge_resumes_after_reload` | Entity mode restart recovery | C-024 |
| `TestReloadRecovery::test_session_clears_after_window_expires_during_reload` | Expired session cleaned on restart | C-025 |
| `TestOverviewCard::test_card_renders` | Overview card in shadow DOM | -- |
| `TestOverviewCard::test_shows_soc` | SoC displayed on card | -- |
| `TestOverviewCard::test_house_load_never_greyed` | House node active at low load | C-020 |
| `TestOverviewCard::test_data_source_badge_matches_mode[api/ws/entity]` | Badge reflects active data path + staleness suffix | C-020 |
| `TestOverviewCard::test_pv_values_consistent_with_solar_total[api/ws/entity]` | PV1+PV2 ≈ total solar | C-020 |
| `TestOverviewCard::test_normal_api_age_is_not_flagged_stale[api/ws/entity]` | A healthy install between polls (32 s of age) must NOT be flagged stale — guards the cry-wolf fix | C-020 |
| `TestControlCard::test_card_renders` | Control card in shadow DOM | -- |
| `TestControlCard::test_soc_displayed` | SoC percentage in header | -- |
| `TestControlCard::test_progress_hidden_when_idle` | No progress section when idle | C-020 |
| `TestControlCard::test_progress_visible_during_discharge[api/ws/entity]` | Progress section during discharge | C-020 |
| `TestControlCard::test_schedule_horizon_during_discharge` | Schedule horizon displayed | C-027 |
| `TestControlCard::test_charge_section_title_distinguishes_scheduled_deferred_active` | Distinct charge-phase section titles | C-020 |
| `TestControlCard::test_clamp_split_power_row_renders_when_export_limit_configured` | UX #8: inverter/export split power row | C-020, D-051 |
| `TestControlCard::test_clamp_active_class_toggles_with_attribute` | UX #8: clamp-active class + mdi:fence icon | C-020, D-051 |
| `TestControlCard::test_safety_floor_row_appears_when_tracked` | UX #6: safety_floor row + upward-arrow when clamped | C-001, C-020, D-051 |
| `TestControlCard::test_safety_floor_row_is_expandable_and_shows_peak` | UX #6 refinement: click-to-expand explainer + peak-value interpolation | C-020, D-051 |
| `TestControlCard::test_discharge_deferred_reason_renders_when_attribute_present` | UX #4: reason text in .detail-value-wrap (discharge) | C-020, D-051 |
| `TestControlCard::test_charge_deferred_reason_renders_when_attribute_present` | UX #4: reason text in .detail-value-wrap (charge) | C-020, D-051 |
| `TestControlCardStaleness::test_healthy_card_is_completely_normal` | Live connection + fresh data: no banner, opacity 1, every control usable | C-020 |
| `TestControlCardStaleness::test_disconnected_frontend_freezes_the_controls_and_says_so` | `connected: false` dims the readings, names the connection, disables all controls — and reconnecting restores everything | C-020 |
| `TestControlCardStaleness::test_cancel_acknowledges_and_ends_the_session` | Confirming click acknowledges immediately; the cancel still ends a real session and the card returns to idle | C-020 |
| `TestTaperCard::test_card_renders` | UX #5: taper card present on dashboard | C-020, D-051 |
| `TestTaperCard::test_empty_state_when_no_profile` | UX #5: empty-state text when no observations | C-020, D-051 |
| `TestTaperCard::test_bars_render_with_seeded_profile` | UX #5: bar widths proportional to ratio, low-conf marker | C-014, C-020, D-051 |
| `TestFormInputPersistence::test_time_input_survives_rerender` | Form values persist through hass update | C-020 |
| `TestFormInputPersistence::test_time_input_survives_multiple_rerenders` | Form values persist through 3 rapid updates | C-020 |
| `TestFormInputPersistence::test_rerender_between_field_edits` | Interleaved re-render preserves earlier values | C-020 |
| `TestFormInputPersistence::test_time_picker_stays_open_during_rerender` | DOM identity and focus preserved (sentinel check) | C-020, D-040 |
| `TestFormInputPersistence::test_form_recovers_from_page_navigation` | Form recovery after HA page navigation | C-020 |
| `TestScreenshots::test_idle_screenshot` | Visual regression capture | -- |
| `TestScreenshots::test_discharging_screenshot` | Visual regression capture | -- |

Tests are parametrized across `[cloud, entity]` connection modes and
`[api, ws, entity]` data sources. The `ws_refuse` simulator fault blocks
WS connections for API-only mode. Invalid parametrisation combos
(`entity-api`, `entity-ws`, `cloud-entity`) are deselected at collection
time.  Current E2E count: `scripts/test_summary.py`.

## Soak Tests (Real-Time Charge/Discharge Scenarios)

**Source**: `tests/soak/test_scenarios.py` (17 tests)
**Infrastructure**: Podman HA container, FoxESS simulator with auto-tick (5s),
per-worker PID-prefixed containers, systemd nightly timer.

| Test | Verifies | Constraint |
|---|---|---|
| `test_charge_basic` | 20%→80%, 4h, flat load, no solar | C-001 |
| `test_charge_with_solar` | Charge + 4kW solar, D-043 re-deferral | C-001, D-043 |
| `test_charge_spiky_load` | Charge + intermittent high load spikes | C-001 |
| `test_charge_high_soc_taper` | 70%→100%, BMS taper above 90% | C-014 |
| `test_charge_cold_battery` | Charge at 5°C, BMS current limiting | C-014 |
| `test_charge_large_battery` | 42kWh battery, extended charging | C-001 |
| `test_charge_solar_exceeds_target` | Solar alone meets target, session idles | D-043 |
| `test_charge_solar_then_spike` | Solar meets target, spike drops below, resume | D-043 |
| `test_charge_heavy_load_during_deferral` | 3kW load drains SoC during deferral | C-001 |
| `test_charge_tight_window` | 45-min window barely fits 20%→80% charge | C-022 |
| `test_discharge_basic` | 80%→20%, 4h, flat load | C-001, C-002 |
| `test_discharge_with_solar` | Discharge + 3kW solar extends battery | C-001 |
| `test_discharge_solar_exceeds_load` | 5kW solar > 1.5kW load, SoC rises | C-001 |
| `test_discharge_spiky_load` | Load spikes exceeding inverter max | C-001 |
| `test_discharge_near_min_soc` | Start near min_soc, end-of-discharge guard | C-002, C-017 |
| `test_discharge_large_battery` | 42kWh battery, extended discharge | C-001 |
| `test_charge_then_discharge` | Full cycle: charge to 90%, discharge to 20% | C-001, C-002 |

Soak tests use `SoakRecorder` to capture samples every 10s, check
invariants (monotonic SoC progress, no charge overshoot via monotonic
energy counters, no grid import during discharge). SQLite inflection-point
store (`tests/soak/results_db.py`) records state transitions and SoC
direction changes for cross-run comparison.

## Test Quality Rules

Enforced by ruff (`S110`, `BLE001`) and CLAUDE.md constraints:

| Rule | Enforced by | Rationale |
|---|---|---|
| No `except Exception: pass` in tests/simulator | ruff `S110` + `BLE001` | Swallows real failures, makes flakes undiagnosable |
| No `time.sleep()` / `wait_for_timeout()` in tests | CLAUDE.md | Use `wait_for_state`, `wait_for_attribute`, `expect()` |
| No bare `page.reload()` in Playwright tests | CLAUDE.md | Use `_robust_reload()` — `goto` + `networkidle` avoids `net::ERR_ABORTED` |
| Prefer element waits over sleeps after state changes | CLAUDE.md | Fixed delays are fragile under load |

Production code (`custom_components/`, `smart_battery/`) is exempt from `BLE001`
because broad catches there are intentional graceful degradation.

## Unmapped Tests

Tests not yet traced to a specific constraint. ~140 tests across multiple
files verify operational correctness, display logic, and setup plumbing.

| Test | Appears to verify |
|---|---|
| `test_sensor.py::TestBatteryForecastSensor` (8 tests) | Forecast trajectory calculations |
| `test_sensor.py::TestDebugLog` (7 tests) | Debug sensor lifecycle (rolling + init) |
| `test_sensor.py::TestFoxESSPolledSensor` (5 tests) | Sensor plumbing |
| `test_sensor.py::TestFoxESSWorkModeSensor` (5 tests) | Work mode sensor |
| `test_sensor.py` display tests (~25 tests) | Charge/discharge remaining, power, window formatting |
| `test_inverter.py` (10 tests) | Inverter API interactions |
| `test_entity_mode.py` (21 tests) | Entity-mode interop |
| `test_services.py::TestHandleClearOverrides` (9 tests) | Override clearing |
| `test_services.py::TestHandleForceDischarge` (8 tests) | Force discharge service |
| `test_services.py::TestHandleForceCharge` (7 tests) | Force charge service |
| `test_services.py::TestSmartChargeCoordinatorFallback` (2 tests) | Coordinator SoC fallback |
| `test_services.py::TestRemainingZeroCancels` (1 test) | Expired window cleanup |
| `test_services.py::TestSetupEntry` (3 tests) | Service registration lifecycle |
| `test_services.py::TestUnloadEntry` (2 tests) | Unload cleanup |
| `test_services.py::TestGetMinSocOnGrid` (2 tests) | MinSocOnGrid config |
| `test_services.py::TestHandleFeedin` (2 tests) | Feed-in service |
| `test_services.py::TestFeedinBaselineDeferred` (1 test) | Feed-in baseline capture timing |
| `test_services.py::TestHandleSmartDischarge` (14 tests) | Smart discharge lifecycle |
| `test_services.py::TestFeedinEnergyLimit` (6 tests) | Feed-in energy tracking |
| `test_init.py::TestRemoveModeFromSchedule` (7 tests) | Schedule mode removal |
| `test_init.py::TestGetNetConsumption` (6 tests) | Consumption calculation |
| `test_init.py::TestGetFeedinEnergyKwh` (6 tests) | Feed-in energy reading |
| `test_smart_battery_algorithms.py::TestDischargePowerPeakSafetyFloor` (5 tests) | Peak safety floor |
| `test_work_mode_scheduler_off.py` (17 tests) | Work mode while Mode Scheduler is off or no group is in force (issues #20, #26, D-077) |
| `test_cloud_region.py` (11 tests) | Regional portal address, throttle, setup and translations (issue #46, D-078) |
| `test_cold_battery.py` (11 tests) | Planning and learning with a cold battery (issue #70, D-079) |
| `test_charge_redefer_margin.py` (3 tests) | A running charge pauses only when well ahead; replays a real session that kept restarting (D-080) |
| `test_near_full_taper.py` (14 tests) | The assumed slowdown near full, how real readings replace it, and that it stays at the finish (D-081) |
| `test_store_updates.py` (4 tests) | Simultaneous saves to the session Store keep everything, on Home Assistant's own Store |
