"""Typed domain data for FoxESS Control.

Subclasses :class:`SmartBatteryDomainData` with FoxESS-specific fields
(WebSocket, web session, force-op tracking, etc.).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .smart_battery.domain_data import EntryData, SmartBatteryDomainData

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from .foxess import FoxESSRealtimeWS, FoxESSWebSession


@dataclass(frozen=True)
class IntegrationConfig:
    """Snapshot of config entry options, built once at setup time.

    Replaces the scattered ``_get_X(hass)`` accessor functions that each
    independently looked up the first config entry and read an option.
    Rebuilt on options update via ``async_setup_entry`` (HA reloads the
    entry on options change).
    """

    min_soc_on_grid: int
    api_min_soc: int
    battery_capacity_kwh: float
    min_power_change: int
    max_power_w: int
    grid_export_limit_w: int
    smart_headroom: float
    bms_polling_interval: float
    ws_mode: str
    entity_mode: bool
    export_limit_entity: str | None = None
    additional_pv_power_variable: str | None = None
    # Opt-in scheduler handback (issues #16, #4).  Defaults False so an
    # install that has not asked for it is untouched — and specifically so
    # nothing writes to the user's persistent Min SoC register.
    scheduler_handback: bool = False
    # Schedule-write API version: "auto", "v0" or "v1" (issue #28, D-068).
    schedule_api_version: str = "auto"


def build_config(
    entry_options: dict[str, Any],
    inverter_max_power_w: int | None = None,
) -> IntegrationConfig:
    """Build an IntegrationConfig from a config entry's options dict."""
    from .const import (
        CONF_ADDITIONAL_PV_POWER_VARIABLE,
        CONF_API_MIN_SOC,
        CONF_BATTERY_CAPACITY_KWH,
        CONF_BMS_POLLING_INTERVAL,
        CONF_EXPORT_LIMIT_ENTITY,
        CONF_GRID_EXPORT_LIMIT,
        CONF_INVERTER_POWER,
        CONF_MIN_POWER_CHANGE,
        CONF_MIN_SOC_ON_GRID,
        CONF_SCHEDULER_HANDBACK,
        CONF_SMART_HEADROOM,
        CONF_WORK_MODE_ENTITY,
        CONF_WS_ALL_SESSIONS,
        CONF_WS_MODE,
        DEFAULT_API_MIN_SOC,
        DEFAULT_BMS_POLLING_INTERVAL,
        DEFAULT_GRID_EXPORT_LIMIT,
        DEFAULT_INVERTER_POWER,
        DEFAULT_MIN_POWER_CHANGE,
        DEFAULT_MIN_SOC_ON_GRID,
        DEFAULT_SCHEDULER_HANDBACK,
        DEFAULT_SMART_HEADROOM,
        WS_MODE_AUTO,
        WS_MODE_SMART_SESSIONS,
    )

    configured_power = entry_options.get(CONF_INVERTER_POWER)
    if configured_power:
        max_power_w = int(configured_power)
    elif inverter_max_power_w is not None:
        max_power_w = inverter_max_power_w
    else:
        max_power_w = DEFAULT_INVERTER_POWER

    if CONF_WS_MODE in entry_options:
        ws_mode = str(entry_options[CONF_WS_MODE])
    elif entry_options.get(CONF_WS_ALL_SESSIONS):
        ws_mode = WS_MODE_SMART_SESSIONS
    else:
        ws_mode = WS_MODE_AUTO

    headroom_pct: int = entry_options.get(CONF_SMART_HEADROOM, DEFAULT_SMART_HEADROOM)

    export_limit_entity = entry_options.get(CONF_EXPORT_LIMIT_ENTITY) or None

    return IntegrationConfig(
        min_soc_on_grid=entry_options.get(
            CONF_MIN_SOC_ON_GRID, DEFAULT_MIN_SOC_ON_GRID
        ),
        api_min_soc=int(entry_options.get(CONF_API_MIN_SOC, DEFAULT_API_MIN_SOC)),
        battery_capacity_kwh=float(entry_options.get(CONF_BATTERY_CAPACITY_KWH, 0.0)),
        min_power_change=int(
            entry_options.get(CONF_MIN_POWER_CHANGE, DEFAULT_MIN_POWER_CHANGE)
        ),
        max_power_w=max_power_w,
        grid_export_limit_w=int(
            entry_options.get(CONF_GRID_EXPORT_LIMIT, DEFAULT_GRID_EXPORT_LIMIT)
        ),
        smart_headroom=headroom_pct / 100.0,
        bms_polling_interval=float(
            entry_options.get(CONF_BMS_POLLING_INTERVAL, DEFAULT_BMS_POLLING_INTERVAL)
        ),
        ws_mode=ws_mode,
        entity_mode=bool(entry_options.get(CONF_WORK_MODE_ENTITY)),
        export_limit_entity=export_limit_entity,
        additional_pv_power_variable=(
            entry_options.get(CONF_ADDITIONAL_PV_POWER_VARIABLE) or None
        ),
        scheduler_handback=bool(
            entry_options.get(CONF_SCHEDULER_HANDBACK, DEFAULT_SCHEDULER_HANDBACK)
        ),
        schedule_api_version=_schedule_api_version(entry_options),
    )


def _schedule_api_version(entry_options: dict[str, Any]) -> str:
    """The saved schedule-write version, or the default if unrecognised."""
    from .const import (
        CONF_SCHEDULE_API_VERSION,
        DEFAULT_SCHEDULE_API_VERSION,
        SCHEDULE_API_VERSION_OPTIONS,
    )

    value = entry_options.get(CONF_SCHEDULE_API_VERSION)
    if value in SCHEDULE_API_VERSION_OPTIONS:
        return str(value)
    return DEFAULT_SCHEDULE_API_VERSION


@dataclass
class FoxESSEntryData(EntryData):
    """Per-config-entry data with FoxESS-typed fields."""


@dataclass
class FoxESSControlData(SmartBatteryDomainData):
    """Complete runtime state for FoxESS Control in ``hass.data[DOMAIN]``."""

    config: IntegrationConfig | None = None

    # WebSocket real-time data
    realtime_ws: FoxESSRealtimeWS | None = None
    ws_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    web_session: FoxESSWebSession | None = None
    plant_id: str | None = None
    ws_mode: str = ""
    ws_discharge_callback: Callable[..., Any] | None = None
    ws_last_trigger: float = 0.0

    # Debug log handlers (session context filter is attached directly
    # to each handler — see sensor.setup_debug_log for the rationale)
    debug_log_handlers: list[Any] = field(default_factory=list)

    # BMS battery compound ID (batteryId@batSn from WS or discovery)
    battery_compound_id: str | None = None

    # Work mode (cleared on session cancel for immediate UI update)
    work_mode: str | None = None

    # Last work-mode intent the integration commanded via a cloud schedule
    # write, and when (ISO 8601 string).  Used by the poll-time reconciler
    # to detect a divergence between commanded and actually-applied mode
    # (issue #11).  ``commanded_work_mode`` is the *watched* mode and
    # ``commanded_kind`` ("apply"/"remove") says how to interpret it:
    #   - "apply": conflict if the inverter does NOT report the watched mode.
    #   - "remove": the watched mode is the one that was REMOVED; conflict
    #     only if the inverter STILL reports it (an unrelated managed group
    #     such as a standalone Feed-in is fine).
    commanded_work_mode: str | None = None
    commanded_work_mode_at: str | None = None
    commanded_kind: str | None = None
    # End of the group behind an "apply" (ISO 8601); afterwards the
    # inverter is expected to leave the mode (issue #26).
    commanded_until: str | None = None

    # Live inverter schedule captured by the startup reconcile, for the
    # diagnostics download (issue #11).  Snapshot is the groups as fetched;
    # _at is an ISO-8601 UTC timestamp; _reconcile is the outcome record
    # ({action, orphans, detail}).  None until the first startup reconcile.
    last_schedule_snapshot: list[dict[str, Any]] | None = None
    last_schedule_snapshot_at: str | None = None
    last_schedule_reconcile: dict[str, Any] | None = None

    # Proactive schedule conflict detection
    upcoming_conflicts: list[str] = field(default_factory=list)

    # Session replay after circuit breaker abort
    replay_pending: dict[str, Any] | None = None
    replay_unsub: Any = None
    replay_attempts: int = 0
    on_circuit_breaker_abort: Callable[..., Any] | None = None

    # Session cancel hook return type (brand-specific)
    on_session_cancel: Callable[[], Coroutine[Any, Any, None] | None] | None = None

    # The user's own persistent Min SoC on grid, as read BEFORE this
    # integration ever wrote to that register — the only value a scheduler
    # handback may put back (see handback.plan_handback and
    # _min_soc_capture).  None means "never captured", which means "restore
    # nothing"; it is never a licence to substitute a default (P-002).
    # Mirrors the value in the Store, and is captured at most once: any
    # later read may see a session value, and re-reading is exactly how a
    # session floor becomes "the user's floor" permanently.
    captured_min_soc_on_grid: int | None = None

    # Outcome of the most recent scheduler handback, or None if one has
    # never been attempted: ``{t, acted, reason, steps,
    # restored_min_soc_on_grid}``.  Set on every attempt *including the
    # declines* — a user who switched the option on and finds their
    # inverter still scheduler-controlled needs the reason, and "the option
    # is on so it must have happened" is exactly the assumption that makes
    # a silent handback failure worse than no feature (C-020, C-026,
    # D-059).  A plain dict, like ``last_schedule_reconcile``, so the
    # diagnostics exporter needs no knowledge of the handback modules.
    last_handback: dict[str, Any] | None = None
