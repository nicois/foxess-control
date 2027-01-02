"""FoxESS Control — Home Assistant integration for inverter mode management."""

from __future__ import annotations

import asyncio
import datetime
import logging
import time as _time
import uuid
from functools import partial
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    ServiceValidationError,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ._helpers import (  # noqa: I001
    _MANAGED_WORK_MODES as _MANAGED_WORK_MODES,
)
from ._helpers import (
    MAX_SOC_UNAVAILABLE_COUNT as MAX_SOC_UNAVAILABLE_COUNT,
)
from ._helpers import (
    SCHEMA_CLEAR_OVERRIDES as SCHEMA_CLEAR_OVERRIDES,
)
from ._helpers import (
    SCHEMA_FEEDIN as SCHEMA_FEEDIN,
)
from ._helpers import (
    SCHEMA_FORCE_CHARGE as SCHEMA_FORCE_CHARGE,
)
from ._helpers import (
    SCHEMA_FORCE_DISCHARGE as SCHEMA_FORCE_DISCHARGE,
)
from ._helpers import (
    SCHEMA_SMART_CHARGE as SCHEMA_SMART_CHARGE,
)
from ._helpers import (
    SCHEMA_SMART_DISCHARGE as SCHEMA_SMART_DISCHARGE,
)
from ._helpers import (
    SERVICE_CLEAR_OVERRIDES as SERVICE_CLEAR_OVERRIDES,
)
from ._helpers import (
    SERVICE_FEEDIN as SERVICE_FEEDIN,
)
from ._helpers import (
    SERVICE_FORCE_CHARGE as SERVICE_FORCE_CHARGE,
)
from ._helpers import (
    SERVICE_FORCE_DISCHARGE as SERVICE_FORCE_DISCHARGE,
)
from ._helpers import (
    SERVICE_SMART_CHARGE as SERVICE_SMART_CHARGE,
)
from ._helpers import (
    SERVICE_SMART_DISCHARGE as SERVICE_SMART_DISCHARGE,
)
from ._helpers import (
    STORAGE_KEY as STORAGE_KEY,
)
from ._helpers import (
    STORAGE_VERSION as STORAGE_VERSION,
)
from ._helpers import (
    VALID_MODES as VALID_MODES,
)
from ._helpers import (
    _apply_mode_via_entities as _apply_mode_via_entities,
)
from ._helpers import (
    _cancel_smart_charge as _cancel_smart_charge,
)
from ._helpers import (
    _cancel_smart_discharge as _cancel_smart_discharge,
)
from ._helpers import (
    _cfg as _cfg,
)
from ._helpers import (
    _clear_stored_session as _clear_stored_session,
)
from ._helpers import (
    _dd as _dd,
)
from ._helpers import (
    _first_entry_id as _first_entry_id,
)
from ._helpers import (
    _get_current_soc as _get_current_soc,
)
from ._helpers import (
    _get_entity_adapter as _get_entity_adapter,
)
from ._helpers import (
    _get_feedin_energy_kwh as _get_feedin_energy_kwh,
)
from ._helpers import (
    _get_first_entry as _get_first_entry,
)
from ._helpers import (
    _get_inverter as _get_inverter,
)
from ._helpers import (
    _get_net_consumption as _get_net_consumption,
)
from ._helpers import (
    _get_taper_profile as _get_taper_profile,
)
from ._helpers import (
    _save_session as _save_session,
)
from ._helpers import (
    _save_taper_profile as _save_taper_profile,
)
from ._min_soc_capture import (
    async_setup_min_soc_capture as async_setup_min_soc_capture,
)
from ._schedule_ownership import async_setup_ownership, ownership_store
from ._schedule_reconcile import (
    reconcile_schedule as reconcile_schedule,
)
from .cloud_region import cloud_base_url, cloud_ws_url
from .const import (
    BACKEND_LOCAL,
    CONF_API_KEY,
    CONF_BACKEND,
    CONF_DEVICE_SERIAL,
    CONF_LOCAL_TOKEN,
    CONF_LOCAL_URL,
    CONF_MIN_POWER_CHANGE,
    CONF_POLLING_INTERVAL,
    CONF_SCHEDULER_HANDBACK,
    CONF_WEB_LOGIN_VERSION,
    CONF_WEB_PASSWORD,
    CONF_WEB_USERNAME,
    CONF_WORK_MODE_ENTITY,
    CONF_WS_ALL_SESSIONS,
    CONF_WS_MODE,
    DEFAULT_API_MIN_SOC,
    DEFAULT_ENTITY_POLLING_INTERVAL,
    DEFAULT_LOCAL_POLLING_INTERVAL,
    DEFAULT_MIN_POWER_CHANGE,
    DEFAULT_MIN_SOC_ON_GRID,
    DEFAULT_POLLING_INTERVAL,
    DEFAULT_SCHEDULER_HANDBACK,
    DEFAULT_WEB_LOGIN_VERSION,
    DOMAIN,
    PLATFORMS,
    WS_MODE_ALWAYS,
    WS_MODE_AUTO,
    WS_MODE_SMART_SESSIONS,
)
from .coordinator import (
    FoxESSDataCoordinator,
    FoxESSEntityCoordinator,
    FoxESSLocalCoordinator,
    get_coordinator_soc,  # noqa: F401 — re-exported for tests
    patch_data,
)
from .foxess import FoxESSClient, FoxESSRealtimeWS, FoxESSWebSession, Inverter, WorkMode
from .foxess.local_client import FoxESSLocalClient, LocalGatewayError
from .foxess_adapter import (
    FoxESSCloudAdapter,
    FoxESSEntityAdapter,
    FoxESSLocalAdapter,
    _build_override_group,  # noqa: F401 — re-exported for tests
    _check_schedule_safe,  # noqa: F401 — re-exported for tests
    _groups_overlap,  # noqa: F401 — re-exported for tests
    _is_expired,  # noqa: F401 — re-exported for tests
    _is_placeholder,
    _merge_with_existing,  # noqa: F401 — re-exported for tests
    _remove_mode_from_schedule,
    _sanitize_group,  # noqa: F401 — re-exported for tests
    _to_minutes,  # noqa: F401 — re-exported for tests
)
from .local_backend import LocalScheduleBackend, async_ready_for_recovery
from .smart_battery.algorithms import (  # noqa: F401
    calculate_charge_power as _calculate_charge_power,
)
from .smart_battery.algorithms import (  # noqa: F401
    calculate_deferred_start as _calculate_deferred_start,
)
from .smart_battery.algorithms import (  # noqa: F401
    calculate_discharge_power as _calculate_discharge_power,
)
from .smart_battery.algorithms import (  # noqa: F401
    should_suspend_discharge as _should_suspend_discharge,
)
from .smart_battery.config_flow_base import build_entity_map as _build_entity_map
from .smart_battery.const import (
    SMART_CHARGE_ADJUST_SECONDS as _sb_SMART_CHARGE_ADJUST_SECONDS,
)
from .smart_battery.const import (
    SMART_DISCHARGE_CHECK_SECONDS as _sb_SMART_DISCHARGE_CHECK_SECONDS,
)
from .smart_battery.listeners import (
    setup_smart_charge_listeners as _sb_setup_smart_charge_listeners,
)
from .smart_battery.listeners import (
    setup_smart_discharge_listeners as _sb_setup_smart_discharge_listeners,
)
from .smart_battery.services import (  # noqa: F401
    resolve_start_end as _resolve_start_end,
)
from .smart_battery.services import (  # noqa: F401
    resolve_start_end_explicit as _resolve_start_end_explicit,
)
from .smart_battery.session import (
    session_data_from_charge_state as _session_data_from_charge_state,
)
from .smart_battery.session import (
    session_data_from_discharge_state as _session_data_from_discharge_state,
)
from .smart_battery.session import store_lock
from .smart_battery.taper import TaperProfile as _TaperProfile

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .domain_data import FoxESSControlData
    from .local_backend import ControlBackend

_LOGGER = logging.getLogger(__name__)


async def _persist_active_sessions(hass: HomeAssistant) -> None:
    """Persist all active session state to storage.

    Called on EVENT_HOMEASSISTANT_STOP to ensure recovery has fresh data
    including cached adapter groups (avoids slow-path rebuild).
    """
    domain_data = hass.data.get(DOMAIN)
    if domain_data is None:
        return
    dd = _dd(hass)
    cs = dd.smart_charge_state
    if cs is not None:
        await _save_session(hass, "smart_charge", _session_data_from_charge_state(cs))
    ds = dd.smart_discharge_state
    if ds is not None:
        await _save_session(
            hass, "smart_discharge", _session_data_from_discharge_state(ds)
        )


async def _async_remove_override(
    hass: HomeAssistant,
    mode: WorkMode,
) -> None:
    """Remove a work-mode override, dispatching to cloud or entity backend."""
    if _cfg(hass).entity_mode:
        await _apply_mode_via_entities(hass, WorkMode.SELF_USE)
    else:
        inverter = _get_inverter(hass)
        min_soc_on_grid = _cfg(hass).min_soc_on_grid
        await hass.async_add_executor_job(
            _remove_mode_from_schedule,
            inverter,
            mode,
            min_soc_on_grid,
        )


def _build_foxess_adapter(
    hass: HomeAssistant,
    inverter: ControlBackend | None,
    state: dict[str, Any],
) -> FoxESSCloudAdapter | FoxESSEntityAdapter:
    """Build the appropriate adapter for the current session."""
    if _cfg(hass).entity_mode:
        return FoxESSEntityAdapter(
            entry_options=dict(_get_first_entry(hass).options),
            max_power_w=_cfg(hass).max_power_w,
            min_soc_on_grid=state.get("min_soc_on_grid", _cfg(hass).min_soc_on_grid),
        )
    inv = inverter or _get_inverter(hass)
    entry_id = _first_entry_id(hass)
    coordinator = _dd(hass).entries[entry_id].coordinator

    def _on_session_started(session_type: str) -> None:
        """Bring up the real-time WebSocket immediately on
        deferred→active transition (C-020).

        Called synchronously by the brand-agnostic listener inside the
        tick that flips ``charging_started`` /
        ``discharging_started`` to True.  Schedules
        ``_maybe_start_realtime_ws`` as a task so the listener stays
        non-blocking; the WS handshake itself runs on the event loop.
        """
        _LOGGER.debug(
            "Session %s started (deferred→active); scheduling WS startup",
            session_type,
        )
        hass.async_create_task(_maybe_start_realtime_ws(hass))

    make_adapter = (
        partial(FoxESSLocalAdapter, backend=inv)
        if isinstance(inv, LocalScheduleBackend)
        else partial(FoxESSCloudAdapter, inverter=inv)
    )
    adapter = make_adapter(
        hass=hass,
        min_soc_on_grid=state.get("min_soc_on_grid", _cfg(hass).min_soc_on_grid),
        api_min_soc=state.get("api_min_soc", _cfg(hass).api_min_soc),
        start=state["start"],
        end=state["end"],
        force=state.get("force", False),
        capacity_kwh=state.get("battery_capacity_kwh", 0),
        soc_getter=lambda: coordinator.data.get("SoC") if coordinator.data else None,
        export_limit_entity=_cfg(hass).export_limit_entity,
        on_session_started_cb=_on_session_started,
    )
    # Seed the adapter with groups built by the service handler
    if state.get("groups"):
        adapter.set_groups(state["groups"])
    return adapter


def _setup_smart_charge_listeners(
    hass: HomeAssistant,
    inverter: ControlBackend | None,
) -> None:
    """Register HA listeners for an active smart charge session.

    Delegates to the brand-agnostic smart_battery listeners via a
    FoxESS-specific InverterAdapter, then replaces the periodic timer
    with a WS-aware wrapper so _maybe_start_realtime_ws fires after
    every charge check (reconnects WS if it dropped mid-session).
    """
    dd = _dd(hass)
    state = dd.smart_charge_state
    assert state is not None
    adapter = _build_foxess_adapter(hass, inverter, state)
    cb = _sb_setup_smart_charge_listeners(hass, DOMAIN, adapter)  # type: ignore[arg-type]

    async def _ws_aware_charge_cb(now: datetime.datetime) -> None:
        await cb(now)
        await _maybe_start_realtime_ws(hass)

    unsubs = dd.smart_charge_unsubs
    if len(unsubs) >= 2:
        unsubs[1]()
        unsubs[1] = async_track_time_interval(
            hass,
            _ws_aware_charge_cb,
            datetime.timedelta(
                seconds=_sb_SMART_CHARGE_ADJUST_SECONDS,
            ),
        )


def _setup_smart_discharge_listeners(
    hass: HomeAssistant,
    inverter: ControlBackend | None,
) -> None:
    """Register HA listeners for an active smart discharge session.

    Delegates to the brand-agnostic smart_battery listeners via a
    FoxESS-specific InverterAdapter, then replaces the periodic timer
    with a WS-aware wrapper so _maybe_start_realtime_ws fires after
    every discharge check (including deferred→active transitions).
    """
    dd = _dd(hass)
    state = dd.smart_discharge_state
    assert state is not None
    adapter = _build_foxess_adapter(hass, inverter, state)
    cb = _sb_setup_smart_discharge_listeners(hass, DOMAIN, adapter)  # type: ignore[arg-type]

    async def _ws_aware_discharge_cb(now: datetime.datetime) -> None:
        await cb(now)
        await _maybe_start_realtime_ws(hass)

    dd.ws_discharge_callback = _ws_aware_discharge_cb

    unsubs = dd.smart_discharge_unsubs
    if unsubs:
        unsubs[0]()
        unsubs[0] = async_track_time_interval(
            hass,
            _ws_aware_discharge_cb,
            datetime.timedelta(
                seconds=_sb_SMART_DISCHARGE_CHECK_SECONDS,
            ),
        )


def _has_matching_schedule_group(
    inverter: ControlBackend,
    work_mode: WorkMode,
    end_hour: int,
    end_minute: int,
) -> bool:
    """Check if the inverter has a matching schedule group still active.

    Matches on work mode, among the groups we wrote — the schedule end time
    may differ from the session window end because C-027 sets a safe horizon.
    """
    schedule = inverter.get_schedule()
    owns = inverter.ledger.owns
    for group in schedule.get("groups", []):
        if _is_placeholder(group):
            continue
        if group.get("workMode") == work_mode.value and owns(group):
            return True
    return False


async def _validate_recovery_session(
    hass: HomeAssistant,
    inverter: ControlBackend | None,
    session_data: dict[str, Any],
    stored: dict[str, Any],
    storage_key: str,
    work_mode: WorkMode,
    now: datetime.datetime,
    today_str: str,
) -> tuple[datetime.datetime, datetime.datetime, bool] | None:
    """Validate a persisted session for recovery.

    Returns ``(start, end, has_group)`` if the session is valid.
    Returns ``None`` if the session was stale or expired (the entry
    is removed from *stored* and the caller should ``return True``).
    """
    label = storage_key.replace("_", " ")

    if session_data.get("date") != today_str:
        _LOGGER.info(
            "Smart %s: stale session from %s, cleaning up",
            label,
            session_data.get("date"),
        )
        del stored[storage_key]
        return None

    end = now.replace(
        hour=session_data["end_hour"],
        minute=session_data["end_minute"],
        second=0,
        microsecond=0,
    )
    if now >= end:
        _LOGGER.info("Smart %s: session window has passed, cleaning up", label)
        if _cfg(hass).entity_mode:
            await _async_remove_override(hass, work_mode)
        else:
            assert inverter is not None
            min_soc_on_grid = _cfg(hass).min_soc_on_grid
            try:
                await hass.async_add_executor_job(
                    _remove_mode_from_schedule,
                    inverter,
                    work_mode,
                    min_soc_on_grid,
                )
            except Exception:
                _LOGGER.exception(
                    "Smart %s: failed to clean up expired schedule", label
                )
        del stored[storage_key]
        return None

    start = now.replace(
        hour=session_data["start_hour"],
        minute=session_data["start_minute"],
        second=0,
        microsecond=0,
    )

    if _cfg(hass).entity_mode:
        has_group = True
    else:
        assert inverter is not None
        has_group = await hass.async_add_executor_job(
            _has_matching_schedule_group,
            inverter,
            work_mode,
            session_data["end_hour"],
            session_data["end_minute"],
        )

    return start, end, has_group


async def _recover_charge_session(
    hass: HomeAssistant,
    inverter: ControlBackend | None,
    charge_data: dict[str, Any],
    stored: dict[str, Any],
    now: datetime.datetime,
    today_str: str,
    changed: bool,
) -> bool:
    """Recover or discard a persisted smart charge session.

    Returns the (possibly updated) *changed* flag.
    Raises KeyError/TypeError/ValueError on corrupted data.
    """
    result = await _validate_recovery_session(
        hass,
        inverter,
        charge_data,
        stored,
        "smart_charge",
        WorkMode.FORCE_CHARGE,
        now,
        today_str,
    )
    if result is None:
        return True
    start, end, has_group = result

    if has_group or not charge_data.get("charging_started", False):
        _LOGGER.info(
            "Smart charge: resuming session %02d:%02d-%02d:%02d (target=%d%%)",
            charge_data["start_hour"],
            charge_data["start_minute"],
            charge_data["end_hour"],
            charge_data["end_minute"],
            charge_data.get("target_soc", 100),
        )
        remaining = (end - now).total_seconds() / 3600.0
        current_soc = _get_current_soc(hass)

        max_power = charge_data.get("max_power_w", 10000)
        target_soc = charge_data.get("target_soc", 100)
        capacity = charge_data.get("battery_capacity_kwh", 0.0)
        is_full_power = charge_data.get("full_power", False)
        started_at_str = charge_data.get("charging_started_at")
        started_at = dt_util.parse_datetime(started_at_str) if started_at_str else None
        started_energy = charge_data.get("charging_started_energy_kwh")
        if not charge_data.get("charging_started", False):
            last_power = 0
        elif is_full_power:
            last_power = max_power
        elif current_soc is not None:
            if started_at is not None:
                elapsed_since_start = (now - started_at).total_seconds() / 3600.0
                window_from_start = (end - started_at).total_seconds() / 3600.0
            else:
                elapsed_since_start = 0.0
                window_from_start = 0.0
            last_power = _calculate_charge_power(
                current_soc,
                target_soc,
                capacity,
                remaining,
                max_power,
                net_consumption_kw=_get_net_consumption(hass),
                headroom=_cfg(hass).smart_headroom,
                charging_started_energy_kwh=started_energy,
                elapsed_since_charge_started=elapsed_since_start,
                effective_charge_window=window_from_start,
                min_power_change_w=charge_data.get(
                    "min_power_change", DEFAULT_MIN_POWER_CHANGE
                ),
                taper_profile=_get_taper_profile(hass),
            )
        else:
            last_power = max_power

        _dd(hass).smart_charge_state = {
            "session_id": str(uuid.uuid4()),
            "groups": charge_data.get("groups") or [],
            "start": start,
            "end": end,
            "target_soc": target_soc,
            "battery_capacity_kwh": capacity,
            "max_power_w": max_power,
            "last_power_w": last_power,
            "min_soc_on_grid": charge_data.get(
                "min_soc_on_grid", DEFAULT_MIN_SOC_ON_GRID
            ),
            "min_power_change": charge_data.get(
                "min_power_change", DEFAULT_MIN_POWER_CHANGE
            ),
            "api_min_soc": charge_data.get("api_min_soc", DEFAULT_API_MIN_SOC),
            "charging_started": charge_data.get("charging_started", False),
            "charging_started_at": started_at,
            "charging_started_energy_kwh": started_energy,
            "force": charge_data.get("force", False),
            "full_power": is_full_power,
            "soc_unavailable_count": 0,
            "soc_above_target_count": 0,
            "start_soc": charge_data.get("start_soc"),
        }
        _setup_smart_charge_listeners(hass, inverter)
        await _maybe_start_realtime_ws(hass)
    else:
        _LOGGER.info(
            "Smart charge: no matching schedule group on inverter, discarding session"
        )
        del stored["smart_charge"]
        return True

    return changed


async def _recover_discharge_session(
    hass: HomeAssistant,
    inverter: ControlBackend | None,
    discharge_data: dict[str, Any],
    stored: dict[str, Any],
    now: datetime.datetime,
    today_str: str,
    changed: bool,
) -> bool:
    """Recover or discard a persisted smart discharge session.

    Returns the (possibly updated) *changed* flag.
    Raises KeyError/TypeError/ValueError on corrupted data.
    """
    result = await _validate_recovery_session(
        hass,
        inverter,
        discharge_data,
        stored,
        "smart_discharge",
        WorkMode.FORCE_DISCHARGE,
        now,
        today_str,
    )
    if result is None:
        return True
    start, end, has_group = result

    if has_group or not discharge_data.get("discharging_started", False):
        _LOGGER.info(
            "Smart discharge: resuming session %02d:%02d-%02d:%02d (min_soc=%d%%)",
            discharge_data["start_hour"],
            discharge_data["start_minute"],
            discharge_data["end_hour"],
            discharge_data["end_minute"],
            discharge_data.get("min_soc", 10),
        )
        recovered_power = discharge_data.get("last_power_w", 0)
        is_full_power = discharge_data.get("full_power", False)
        pacing_enabled = discharge_data.get("pacing_enabled", False)
        battery_capacity_kwh = discharge_data.get("battery_capacity_kwh", 0.0)
        min_soc = discharge_data.get("min_soc", 10)
        max_power_w = discharge_data.get("max_power_w", recovered_power)

        if not discharge_data.get("discharging_started", False):
            recovered_power = 0
        elif is_full_power:
            recovered_power = max_power_w
        elif pacing_enabled and battery_capacity_kwh > 0:
            current_soc = _get_current_soc(hass)
            remaining_h = (end - now).total_seconds() / 3600.0
            # Compute remaining feedin budget for pacing
            feedin_remaining: float | None = None
            feedin_limit = discharge_data.get("feedin_energy_limit_kwh")
            if feedin_limit is not None:
                feedin_start = discharge_data.get("feedin_start_kwh")
                feedin_now = _get_feedin_energy_kwh(hass)
                if feedin_start is not None and feedin_now is not None:
                    feedin_remaining = feedin_limit - (feedin_now - feedin_start)
                else:
                    feedin_remaining = feedin_limit
            recovered_peak = discharge_data.get("consumption_peak_kw", 0.0)
            if current_soc is not None and remaining_h > 0:
                recovered_power = _calculate_discharge_power(
                    current_soc,
                    min_soc,
                    battery_capacity_kwh,
                    remaining_h,
                    max_power_w,
                    net_consumption_kw=_get_net_consumption(hass),
                    headroom=_cfg(hass).smart_headroom,
                    feedin_remaining_kwh=feedin_remaining,
                    consumption_peak_kw=recovered_peak,
                )

        _dd(hass).smart_discharge_state = {
            "session_id": str(uuid.uuid4()),
            "groups": discharge_data.get("groups") or [],
            "start": start,
            "end": end,
            "min_soc": min_soc,
            "max_power_w": max_power_w,
            "last_power_w": recovered_power,
            "soc_below_min_count": 0,
            "soc_unavailable_count": 0,
            "feedin_energy_limit_kwh": discharge_data.get("feedin_energy_limit_kwh"),
            "feedin_start_kwh": discharge_data.get("feedin_start_kwh"),
            "pacing_enabled": pacing_enabled,
            "battery_capacity_kwh": battery_capacity_kwh,
            "min_power_change": discharge_data.get(
                "min_power_change", DEFAULT_MIN_POWER_CHANGE
            ),
            "discharging_started": discharge_data.get("discharging_started", True),
            "discharging_started_at": (
                datetime.datetime.fromisoformat(
                    discharge_data["discharging_started_at"]
                )
                if discharge_data.get("discharging_started_at")
                else None
            ),
            "consumption_peak_kw": discharge_data.get("consumption_peak_kw", 0.0),
            "start_soc": discharge_data.get("start_soc"),
            "full_power": is_full_power,
        }
        _setup_smart_discharge_listeners(hass, inverter)
    else:
        _LOGGER.info(
            "Smart discharge: no matching schedule group on inverter, "
            "discarding session"
        )
        del stored["smart_discharge"]
        return True

    return changed


async def _recover_sessions(
    hass: HomeAssistant,
    inverter: ControlBackend | None,
) -> None:
    """Recover or clean up smart sessions persisted before a restart."""
    store: Store[dict[str, Any]] | None = _dd(hass).store
    if store is None:
        return

    stored: dict[str, Any] | None = await store.async_load()
    if not stored:
        return

    now = dt_util.now()
    today_str = now.strftime("%Y-%m-%d")
    changed = False

    # --- Smart charge recovery ---
    charge_data = stored.get("smart_charge")
    if charge_data is not None:
        try:
            changed = await _recover_charge_session(
                hass, inverter, charge_data, stored, now, today_str, changed
            )
        except (KeyError, TypeError, ValueError) as exc:
            _LOGGER.warning(
                "Smart charge: corrupted session data, discarding "
                "(backend=%s, data=%s): %s",
                "entity" if _cfg(hass).entity_mode else "cloud",
                charge_data,
                exc,
            )
            stored.pop("smart_charge", None)
            changed = True

    # --- Smart discharge recovery ---
    discharge_data = stored.get("smart_discharge")
    if discharge_data is not None:
        try:
            changed = await _recover_discharge_session(
                hass, inverter, discharge_data, stored, now, today_str, changed
            )
        except (KeyError, TypeError, ValueError) as exc:
            _LOGGER.warning(
                "Smart discharge: corrupted session data, discarding "
                "(backend=%s, data=%s): %s",
                "entity" if _cfg(hass).entity_mode else "cloud",
                discharge_data,
                exc,
            )
            stored.pop("smart_discharge", None)
            changed = True

    if changed:
        # Recovery took API calls: drop what it discarded from today's copy.
        async with store_lock(store):
            current: dict[str, Any] = await store.async_load() or {}
            for key in ("smart_charge", "smart_discharge"):
                if key not in stored:
                    current.pop(key, None)
            await store.async_save(current)


# -- WebSocket API for Lovelace cards ----------------------------------------

# Map of role → unique_id suffix used by the integration's sensor entities.
# The `foxess_control/entity_map` WS command returns role → real_entity_id,
# letting Lovelace cards AND external tooling (scripts/collect_ha_session.py)
# find entities without assuming English friendly-name derivation. Every
# entity a consumer may want to discover by role MUST appear here;
# unique_id suffixes are stable across locale changes whereas entity_ids
# are not (they're derived from the translated friendly name on first
# registration).
_ENTITY_ROLES: dict[str, str] = {
    "solar_power": "pv_power",
    "house_load": "loads_power",
    "grid_consumption": "grid_consumption",
    "grid_feed_in": "feedin_power",
    "charge_rate": "bat_charge_power",
    "discharge_rate": "bat_discharge_power",
    "battery_soc": "battery_soc",
    "work_mode": "work_mode",
    "pv1_power": "pv1_power",
    "pv2_power": "pv2_power",
    "grid_voltage": "grid_voltage",
    "grid_frequency": "grid_frequency",
    "battery_temperature": "bat_temperature",
    "bms_battery_temperature": "bms_battery_temperature",
    "smart_operations": "smart_operations",
    "battery_forecast": "battery_forecast",
    "data_freshness": "data_freshness",
    # Additional roles needed by external tooling. Cards ignore roles
    # they don't know about, so adding here is backwards-compatible.
    "override_status": "override_status",
    "smart_charge_active": "smart_charge_active",
    "smart_discharge_active": "smart_discharge_active",
    "feedin_energy": "feedin_energy",
    "grid_consumption_energy": "grid_consumption_energy",
    "meter_power": "meter_power",
}


def _register_websocket_api(hass: HomeAssistant) -> None:
    """Register WebSocket commands for Lovelace card entity discovery."""
    from homeassistant.components.websocket_api import (  # type: ignore[attr-defined]
        async_register_command,
        async_response,
        websocket_command,
    )
    from homeassistant.helpers import entity_registry as er

    @websocket_command({vol.Required("type"): f"{DOMAIN}/entity_map"})
    @async_response
    async def ws_entity_map(
        hass: HomeAssistant,
        connection: Any,
        msg: dict[str, Any],
    ) -> None:
        """Return a role->entity_id mapping for foxess_control entities."""
        registry = er.async_get(hass)
        # Find the config entry id
        entry_id: str | None = None
        if DOMAIN in hass.data:
            for eid in _dd(hass).entries:
                entry_id = eid
                break

        result: dict[str, str] = {}
        if entry_id is not None:
            entries = er.async_entries_for_config_entry(registry, entry_id)
            # Build suffix -> entity_id lookup
            suffix_map: dict[str, str] = {}
            for ent in entries:
                for suffix in _ENTITY_ROLES.values():
                    if ent.unique_id.endswith(f"_{suffix}"):
                        suffix_map[suffix] = ent.entity_id
                        break
            # Map role -> entity_id
            for role, suffix in _ENTITY_ROLES.items():
                if suffix in suffix_map:
                    result[role] = suffix_map[suffix]

        connection.send_result(msg["id"], result)

    async_register_command(hass, ws_entity_map)


# -- Lovelace card frontend --------------------------------------------------

_CARD_URLS = [
    f"/{DOMAIN}/foxess-control-card.js",
    f"/{DOMAIN}/foxess-overview-card.js",
    f"/{DOMAIN}/foxess-forecast-card.js",
    f"/{DOMAIN}/foxess-history-card.js",
    f"/{DOMAIN}/foxess-taper-card.js",
]

# Modules the cards import but which define no custom element, so they are
# *served* but never registered as Lovelace resources — HA would try to load
# them as cards.  The importing card propagates its own ``?v=`` query, so
# these are cache-busted along with it despite having no resource entry.
_SUPPORT_URLS = [
    f"/{DOMAIN}/foxess-stale.js",
]


async def _register_card_frontend(hass: HomeAssistant) -> None:
    """Serve the custom Lovelace card JS files and register them as resources."""
    import json
    from pathlib import Path

    from homeassistant.components.http import StaticPathConfig

    card_dir = Path(__file__).parent
    static_paths = []
    for card_url in _CARD_URLS + _SUPPORT_URLS:
        filename = card_url.rsplit("/", 1)[-1]
        card_path = card_dir / "www" / filename
        static_paths.append(
            StaticPathConfig(card_url, str(card_path), cache_headers=True)
        )
    await hass.http.async_register_static_paths(static_paths)

    # Read version from manifest for cache-busting query parameter.
    try:
        raw = await hass.async_add_executor_job((card_dir / "manifest.json").read_text)
        manifest = json.loads(raw)
        version = manifest.get("version", "0")
    except Exception:
        version = "0"

    # Auto-register as Lovelace resources (storage mode only).
    try:
        import importlib

        _ll_mod = importlib.import_module("homeassistant.components.lovelace")
        LOVELACE_DATA = _ll_mod.LOVELACE_DATA

        ll_data = hass.data.get(LOVELACE_DATA)
        if ll_data is not None and hasattr(ll_data.resources, "async_create_item"):
            for card_url in _CARD_URLS:
                versioned_url = f"{card_url}?v={version}"
                # Remove any existing registration (may have old version query)
                existing = [
                    r
                    for r in ll_data.resources.async_items()
                    if card_url in r.get("url", "")
                ]
                for r in existing:
                    if r.get("url") != versioned_url:
                        await ll_data.resources.async_delete_item(r["id"])
                # Register with versioned URL if not already present
                current = [
                    r
                    for r in ll_data.resources.async_items()
                    if r.get("url") == versioned_url
                ]
                if not current:
                    await ll_data.resources.async_create_item(
                        {"res_type": "module", "url": versioned_url}
                    )
                    _LOGGER.info("Registered Lovelace resource: %s", versioned_url)
    except Exception:
        _LOGGER.debug(
            "Could not auto-register Lovelace resources; "
            "add them manually as module resources",
            exc_info=True,
        )


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate config entry to a new version."""
    if entry.version < 2:
        # v1 -> v2: no web credentials, WebSocket disabled (safe default)
        _LOGGER.info("Migrating config entry from version %s to 2", entry.version)
        hass.config_entries.async_update_entry(entry, version=2)
    return True


# ---------------------------------------------------------------------------
# WebSocket real-time data lifecycle
# ---------------------------------------------------------------------------

_WS_DEBOUNCE_SECONDS = 10.0


def _should_start_realtime_ws(hass: HomeAssistant) -> bool:
    """Return True if the WebSocket should be active right now.

    Behaviour depends on ``ws_mode``:

    * **auto** (default) — WS only during paced forced discharge
      (min_soc < 100 and power below max).
    * **smart_sessions** — WS during any smart session or force op.
    * **always** — WS connected at all times.
    """
    if _cfg(hass).entity_mode:
        _LOGGER.debug("WS check: entity mode, skipping")
        return False
    try:
        entry = _get_first_entry(hass)
    except (ServiceValidationError, KeyError):
        _LOGGER.debug("WS check: no config entry")
        return False
    if entry.data.get(CONF_BACKEND) == BACKEND_LOCAL:
        # The gateway streams by itself.  An entry switched from the cloud
        # keeps its web login for switching back.
        return False
    if not entry.data.get(CONF_WEB_USERNAME):
        _LOGGER.debug("WS check: no web credentials configured")
        return False

    ws_mode = _cfg(hass).ws_mode

    if ws_mode == WS_MODE_ALWAYS:
        return True

    if DOMAIN not in hass.data:
        return False
    dd = _dd(hass)
    now = dt_util.now()

    # Active forced discharge — only when power is paced below max,
    # which is when house load could exceed discharge power and cause
    # grid import.  At full power there is plenty of headroom.
    ds = dd.smart_discharge_state
    if ds is not None and ds.get("discharging_started", False):
        # Block WS during the scheduled phase (service called before
        # window opens).  discharging_started is True for any non-deferred
        # session, but the window hasn't actually begun until now >= start.
        ds_start = ds.get("start")
        if ds_start is not None and now < ds_start:
            _LOGGER.debug(
                "WS check: discharge scheduled but window not yet open "
                "(now=%s, start=%s)",
                now,
                ds_start,
            )
            return False
        # Block WS once the window has ENDED but the session state has not
        # yet been cleared (C-025: session boundary cleanliness).  The
        # end-of-window timer's teardown is async — it awaits override
        # removal plus the 30s WS linger before ``cancel_smart_discharge``
        # clears the state — so for a window of seconds the lingering
        # state still satisfies the paced-power test below.  Without a
        # symmetric ``now >= end`` guard the gate returns True past the
        # window end, and the WS-aware interval (still ticking until it
        # is unsubscribed) keeps re-arming the connection that teardown is
        # concurrently stopping — the live ws→api→ws idle sawtooth, WS
        # streaming for hours of effective idle (C-020 leak, live
        # 2026-06-02).  Mirrors the scheduled-phase guard above.
        ds_end = ds.get("end")
        if ds_end is not None and now >= ds_end:
            _LOGGER.debug(
                "WS check: discharge window ended (now=%s, end=%s)",
                now,
                ds_end,
            )
            return False

        min_soc = ds.get("min_soc", 0)
        last_pw = ds.get("last_power_w", 0)
        max_pw = ds.get("max_power_w", 0)
        # "Paced forced discharge" (D-008) means the inverter is actively
        # force-discharging at a *modulated* rate below the hardware max —
        # the only state where house load could exceed discharge power and
        # cause grid import (P-001), so WS pacing earns its keep.
        #
        # ``last_pw == 0`` is NOT paced discharge: it is the self-use floor
        # the discharge listener parks the inverter at during a session
        # (the suspend path and the feed-in self-use path both set
        # ``last_power_w = 0`` while leaving ``discharging_started=True`` and
        # the window open until the end timer fires).  In self-use there is
        # no ForceDischarge override, hence no P-001 import window to
        # monitor and nothing to pace — so the WS must stay down.  Treating
        # ``last_pw == 0`` as paced kept the WS streaming during self-use
        # lulls (C-020 leak: ws→api→ws badge oscillation on the poll
        # cadence during idle).  Require ``last_pw > 0``.
        paced = not min_soc >= 100 and 0 < last_pw < max_pw
        _LOGGER.debug(
            "WS check: discharge active, min_soc=%s, "
            "last_power=%dW, max_power=%dW, paced=%s",
            min_soc,
            last_pw,
            max_pw,
            paced,
        )
        if paced:
            return True

    if ws_mode != WS_MODE_SMART_SESSIONS:
        _LOGGER.debug("WS check: ws_mode=%s, no paced discharge", ws_mode)
        return False

    cs = dd.smart_charge_state
    # Also check charge scheduled phase: block WS before charge window opens.
    charge_window_ended = False
    if cs is not None and cs.get("charging_started", False):
        cs_start = cs.get("start")
        if cs_start is not None and now < cs_start:
            _LOGGER.debug(
                "WS check: charge scheduled but window not yet open (now=%s, start=%s)",
                now,
                cs_start,
            )
            return False
        # Block WS once the charge window has ENDED but the session state
        # has not yet been cleared (C-020/C-025).  The end-of-window
        # timer's teardown is async (override removal + 30s WS linger
        # before ``cancel_smart_charge`` clears the state), so the
        # lingering ``charging_started=True`` state would otherwise keep
        # the gate True past the window end and let the still-ticking
        # WS-aware charge interval re-arm the connection that teardown is
        # concurrently stopping — the live ws→api→ws idle sawtooth, WS
        # streaming for hours of effective idle (live 2026-06-02).
        # Mirrors the scheduled-phase guard above.
        cs_end = cs.get("end")
        if cs_end is not None and now >= cs_end:
            _LOGGER.debug(
                "WS check: charge window ended (now=%s, end=%s)",
                now,
                cs_end,
            )
            charge_window_ended = True

    # smart_sessions: keep WS up for any *active* session.  A discharge
    # session that has parked the inverter in self-use (suspend / feed-in
    # self-use → ``last_power_w == 0``) is functionally idle even though
    # the session state lingers until the window-end timer fires, so it
    # must NOT hold the WS open — otherwise the badge oscillates ws↔api on
    # the poll cadence during a self-use lull and misleads the user about
    # system state (C-020).  Charge has no analogous mid-session self-use
    # floor, so ``charging_started`` alone gates it.
    discharge_active = (
        ds is not None
        and ds.get("discharging_started", False)
        and ds.get("last_power_w", 0) > 0
    )
    charge_active = (
        cs is not None and cs.get("charging_started", False) and not charge_window_ended
    )
    return discharge_active or charge_active


async def _maybe_start_realtime_ws(hass: HomeAssistant) -> None:
    """Start the WebSocket if conditions are met and it's not running."""
    if not _should_start_realtime_ws(hass):
        # Reconcile DOWN: the gate is start-only, but it is the single
        # chokepoint every WS-aware listener tick and the always-mode
        # watchdog call.  If a WS is still running while the gate now
        # refuses (e.g. a discharge session has dropped into a self-use
        # lull with last_power_w==0 while its window stays open, or the
        # session has ended entirely), tear it down here.  Without this
        # the connection started during genuine paced discharge keeps
        # streaming through every subsequent self-use lull and after the
        # session ends — leaving the WS data-source badge lit during
        # effective idle (C-020 leak, live 2026-06-02) and oscillating
        # data_freshness ws->api->ws on the REST-poll cadence.  Nothing
        # else reconciles a running WS down on a gate->False transition:
        # _stop_realtime_ws is only wired to the session-cancel/end hook.
        if DOMAIN in hass.data and _dd(hass).realtime_ws is not None:
            _LOGGER.debug("WS: gate now False with WS running — tearing down")
            await _stop_realtime_ws(hass)
        return
    # One start at a time.  A connection is only recorded once it is up, so
    # two concurrent callers would each open one and the first would be
    # orphaned: never stopped, and streaming after its session ended.
    async with _dd(hass).ws_lock:
        # Asked again: the session may have ended while we waited.
        if _should_start_realtime_ws(hass):
            await _connect_realtime_ws(hass)


async def _connect_realtime_ws(hass: HomeAssistant) -> None:
    """Open the WebSocket unless one is running.  Caller holds ``ws_lock``."""
    dd = _dd(hass)
    ws_ref = dd.realtime_ws
    if ws_ref is not None and ws_ref.is_active:
        _LOGGER.debug("WS: already running or reconnecting, skipping")
        return
    _LOGGER.debug("WS: conditions met, attempting connection")

    entry = _get_first_entry(hass)
    username = entry.data[CONF_WEB_USERNAME]
    password_md5 = entry.data[CONF_WEB_PASSWORD]  # stored as MD5 hash

    # Get or create web session (reused across discharge sessions)
    web_session: FoxESSWebSession | None = dd.web_session
    if web_session is None:
        web_session = FoxESSWebSession(
            username,
            password_md5,
            base_url=cloud_base_url(entry.data),
            session=async_get_clientsession(hass),
            login_version=entry.data.get(
                CONF_WEB_LOGIN_VERSION, DEFAULT_WEB_LOGIN_VERSION
            ),
        )
        dd.web_session = web_session

    # Discover plantId (cached after first call)
    plant_id: str | None = dd.plant_id
    if plant_id is None:
        inverter = _get_inverter(hass)
        assert not isinstance(inverter, LocalScheduleBackend)
        try:
            plant_id = await hass.async_add_executor_job(inverter.get_plant_id)
        except Exception:
            _LOGGER.warning(
                "Could not discover plantId for WebSocket, "
                "continuing with REST polling",
                exc_info=True,
            )
            return
        dd.plant_id = plant_id

    # Get coordinator for data injection
    entry_id = _first_entry_id(hass)
    coordinator = dd.entries[entry_id].coordinator

    async def on_data(ws_data: dict[str, Any]) -> None:
        coordinator.inject_realtime_data(ws_data)
        _trigger_discharge_listener(hass)

    def on_disconnect() -> None:
        _LOGGER.warning("FoxESS WebSocket disconnected, falling back to REST polling")
        # Don't pop _realtime_ws here — the WS object may be
        # reconnecting.  _maybe_start_realtime_ws checks is_active
        # and _stop_realtime_ws handles the final cleanup.
        patch_data(coordinator, {"_data_source": "api"})

    def _should_reconnect() -> bool:
        # The autonomous reconnect loop's single reconciliation point:
        # reconnect only when the start-gate still authorises the WS.
        # Without this the loop would resurrect the connection after an
        # idle stale-disconnect (every ~5.5 min), below the start
        # chokepoint's visibility — the connect→stale→reconnect leak
        # (C-020, live 2026-06-07).  During an active session the gate
        # returns True so a stale/dropped WS still reconnects (D-008/D-009).
        return _should_start_realtime_ws(hass)

    def _additional_pv() -> tuple[bool, float]:
        # AC-coupled generation opt-in, re-read per frame so a config
        # change and each fresh REST poll take effect immediately.
        # The configured name (usually `meterPower2`) is the *REST*
        # variable; the WS carries the same quantity as the `aux` node,
        # so the configured value acts purely as the on/off gate.  The
        # coordinator's last polled value is the fallback for frames
        # with no readable `aux` (issue #18).
        if not _cfg(hass).additional_pv_power_variable:
            return (False, 0.0)
        return (True, coordinator.additional_pv_kw)

    ws = FoxESSRealtimeWS(
        plant_id,
        web_session,
        on_data,
        on_disconnect,
        ws_url=cloud_ws_url(entry.data),
        should_reconnect=_should_reconnect,
        additional_pv=_additional_pv,
    )
    try:
        await ws.async_connect()
        dd.realtime_ws = ws
        _LOGGER.info("FoxESS WebSocket real-time data stream active")
    except Exception:
        _LOGGER.warning(
            "Failed to start WebSocket, continuing with REST polling",
            exc_info=True,
        )


_WS_LINGER_TIMEOUT = 30.0  # seconds to wait for one final WS update


async def _stop_realtime_ws(hass: HomeAssistant) -> None:
    """Keep WS alive briefly to capture post-session data, then disconnect.

    After a smart session ends the inverter reverts to self-use, but the
    REST API may still return the old snapshot for up to 5 minutes.  By
    lingering on the WebSocket for one more ~5-second data push we inject
    the fresh post-session values into the coordinator so the overview card
    immediately reflects reality.
    """
    if DOMAIN not in hass.data:
        return
    dd = _dd(hass)
    async with dd.ws_lock:  # wait out a start still in flight
        ws: FoxESSRealtimeWS | None = dd.realtime_ws
        dd.realtime_ws = None
    if ws is None:
        return

    # Disable reconnect BEFORE entering the linger phase.  The listen
    # loop is still alive during the linger so it can deliver one
    # final post-session frame, but if it instead hits a CLOSED frame,
    # stale-detection timeout, or receive error, ``_try_reconnect``
    # would otherwise re-establish the connection — escaping the
    # session-end teardown and leaving a leaked WS streaming forever.
    # ``request_stop`` is synchronous and idempotent: it only sets a
    # flag, it does not close the connection.  ``async_disconnect``
    # below performs the full teardown.
    ws.request_stop()

    if ws.is_connected:
        received = asyncio.Event()
        original_on_data = ws._on_data  # noqa: SLF001

        async def _linger_on_data(mapped: dict[str, Any]) -> None:
            """Forward one final message then signal completion."""
            await original_on_data(mapped)
            received.set()

        ws._on_data = _linger_on_data  # noqa: SLF001
        _LOGGER.debug(
            "FoxESS WebSocket: lingering up to %.0fs for post-session data",
            _WS_LINGER_TIMEOUT,
        )
        try:
            await asyncio.wait_for(received.wait(), _WS_LINGER_TIMEOUT)
            _LOGGER.info(
                "FoxESS WebSocket: received post-session update, disconnecting"
            )
        except TimeoutError:
            _LOGGER.info(
                "FoxESS WebSocket: linger timeout, disconnecting with stale data"
            )

    await ws.async_disconnect()
    _LOGGER.info("FoxESS WebSocket real-time data stream stopped")

    # Update data source badge immediately so the user sees "API"
    # instead of stale "WS" for up to 5 minutes.
    for _eid, entry_data in dd.entries.items():
        coord = entry_data.coordinator
        if (
            coord is not None
            and coord.data is not None
            and coord.data.get("_data_source") == "ws"
        ):
            patch_data(coord, {"_data_source": "api"})


def _trigger_discharge_listener(hass: HomeAssistant) -> None:
    """Invoke the discharge listener immediately (debounced)."""
    if DOMAIN not in hass.data:
        return
    dd = _dd(hass)
    now = _time.monotonic()
    if now - dd.ws_last_trigger < _WS_DEBOUNCE_SECONDS:
        return
    dd.ws_last_trigger = now
    cb = dd.ws_discharge_callback
    if cb is not None:
        hass.async_create_task(cb(dt_util.now()), name="foxess_ws_discharge_callback")


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Register domain services (called once before any config entry loads)."""
    _register_services(hass)
    return True


def _report_missing_local_token(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Ask for a gateway token on an entry set up when it was optional.

    The repair lasts as long as the loaded entry does: entering a token,
    switching backend and removing the entry all unload it.
    """
    if entry.data.get(CONF_LOCAL_TOKEN):
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        "local_token_missing",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="local_token_missing",
        translation_placeholders={"entry": entry.title},
    )
    entry.async_on_unload(
        lambda: ir.async_delete_issue(hass, DOMAIN, "local_token_missing")
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up FoxESS Control from a config entry."""
    try:
        from homeassistant.loader import async_get_integration  # noqa: PLC0415

        integration = await async_get_integration(hass, DOMAIN)
        version = integration.version or "unknown"
    except Exception:
        version = "unknown"
    _LOGGER.info(
        "FoxESS Control %s starting (serial=%s, entity_mode=%s, "
        "ws_mode=%s, min_power_change=%s, polling=%s)",
        version,
        entry.data.get(CONF_DEVICE_SERIAL, "?"),
        bool(entry.options.get(CONF_WORK_MODE_ENTITY)),
        entry.options.get(CONF_WS_MODE)
        or (
            WS_MODE_SMART_SESSIONS
            if entry.options.get(CONF_WS_ALL_SESSIONS)
            else WS_MODE_AUTO
        ),
        entry.options.get(CONF_MIN_POWER_CHANGE, DEFAULT_MIN_POWER_CHANGE),
        entry.options.get(CONF_POLLING_INTERVAL, DEFAULT_POLLING_INTERVAL),
    )
    from .domain_data import FoxESSControlData, FoxESSEntryData

    if not isinstance(hass.data.get(DOMAIN), FoxESSControlData):
        hass.data[DOMAIN] = FoxESSControlData()
    dd: FoxESSControlData = hass.data[DOMAIN]
    if dd.store is None:
        dd.store = Store[dict[str, Any]](hass, STORAGE_VERSION, STORAGE_KEY)

    # Post-cancel hook: stop WebSocket and clear stale work mode.
    # Called by the brand-agnostic cancel_smart_session after clearing state.
    # Returns a coroutine for WS shutdown; the caller must await it AFTER
    # the override removal completes so the linger captures post-session
    # data instead of stale forced-discharge/charge values (D-009).
    def _on_session_cancel() -> Coroutine[Any, Any, None] | None:
        _dd(hass).ws_discharge_callback = None
        ws_stop: Coroutine[Any, Any, None] | None = None
        if not _should_start_realtime_ws(hass):
            ws_stop = _stop_realtime_ws(hass)
        # Revert the hardware export-limit actuator to its configured
        # maximum on every session cancel path (C-025: session boundary
        # cleanliness).  No-op when the actuator is unconfigured.
        if _cfg(hass).export_limit_entity:
            from ._helpers import _write_export_limit

            hass.async_create_task(
                _write_export_limit(hass, _cfg(hass).grid_export_limit_w),
                name="foxess_revert_export_limit_on_cancel",
            )
        # Clear work mode immediately so the overview card drops the
        # label without waiting for the next REST poll.
        # During unload the entry data is already removed, so guard access.
        try:
            entry_id = _first_entry_id(hass)
        except ServiceValidationError:
            _LOGGER.debug("Session cancel hook: no entry (unloading)")
            return ws_stop
        entry_data = _dd(hass).entries.get(entry_id)
        if entry_data is None:
            _LOGGER.debug("Session cancel hook: entry data gone (unloading)")
            return ws_stop
        coordinator = entry_data.coordinator
        if coordinator is not None and coordinator.data is not None:
            old = coordinator.data.get("_work_mode")
            patch_data(coordinator, {"_work_mode": None})
            if old:
                _LOGGER.info("Cleared work mode %s (session ended)", old)
        return ws_stop

    dd.on_session_cancel = _on_session_cancel

    # Session context enrichment is attached at the handler level in
    # setup_debug_log() — not at this logger level. Python's logging
    # module does not run parent-logger filters on records emitted
    # from child loggers, so a logger-level filter here would miss
    # every event from smart_battery.listeners.

    # Load adaptive taper profile from persistent storage
    if dd.taper_profile is None:
        store: Store[dict[str, Any]] = dd.store
        try:
            stored = await store.async_load() or {}
            raw_taper = stored.get("taper_profile")
            profile = (
                _TaperProfile.from_stored(raw_taper) if raw_taper else _TaperProfile()
            )
            reset_reason = None
            if raw_taper and _TaperProfile.is_outdated(raw_taper):
                reset_reason = (
                    "was learned by an earlier rule that mistook paced power "
                    "or the cold for battery taper (issues #50, #70)"
                )
            elif raw_taper and not profile.is_plausible():
                reset_reason = (
                    "has implausible ratios (likely corrupted by a sensor "
                    "unit mismatch)"
                )
            if reset_reason is not None:
                _LOGGER.warning("Taper profile %s; resetting to empty", reset_reason)
                profile = _TaperProfile()
                async with store_lock(store):
                    stored = await store.async_load() or {}
                    stored.pop("taper_profile", None)
                    await store.async_save(stored)
        except Exception:
            _LOGGER.debug("Could not load taper profile from storage", exc_info=True)
            profile = _TaperProfile()
        dd.taper_profile = profile

    # Reload when options change.  From before they are first used: the rest
    # of setup takes several API calls, and options saved during it would
    # otherwise be stored but not applied.  This setup keeps to one set of
    # them, so the listener can still tell what changed.
    entry.async_on_unload(entry.add_update_listener(_async_update_options))
    options = dict(entry.options)

    entity_map = _build_entity_map(options)
    entity_mode = bool(entity_map)
    api_key = entry.data.get(CONF_API_KEY, "")

    local_mode = entry.data.get(CONF_BACKEND) == BACKEND_LOCAL

    inverter: ControlBackend | None = None
    if local_mode:
        gateway = FoxESSLocalClient(
            async_get_clientsession(hass),
            entry.data[CONF_LOCAL_URL],
            entry.data.get(CONF_LOCAL_TOKEN) or None,
        )
        inverter = LocalScheduleBackend(hass, gateway, entry.data[CONF_DEVICE_SERIAL])
        try:
            await async_setup_ownership(hass, inverter, dd.store)
        except LocalGatewayError as err:
            raise ConfigEntryNotReady(f"Local gateway [{err.code}]: {err}") from err
    elif api_key:
        client = FoxESSClient(api_key, base_url=cloud_base_url(entry.data))
        from .domain_data import build_config

        inverter = Inverter(
            client,
            entry.data[CONF_DEVICE_SERIAL],
            schedule_api_version=build_config(options).schedule_api_version,
        )
        try:
            await hass.async_add_executor_job(lambda: inverter.max_power_w)
        except Exception as err:
            raise ConfigEntryNotReady(f"FoxESS Cloud unreachable: {err}") from err
        if not entity_mode:
            # Before the first schedule read, which the ledger learns from.
            try:
                await async_setup_ownership(hass, inverter, dd.store)
            except Exception as err:
                raise ConfigEntryNotReady(f"FoxESS Cloud unreachable: {err}") from err
    elif not entity_mode:
        raise ServiceValidationError(
            "No API key configured and entity mode is not active",
            translation_domain=DOMAIN,
            translation_key="no_api_key",
        )

    # Choose coordinator and polling interval
    if local_mode:
        default_poll = DEFAULT_LOCAL_POLLING_INTERVAL
    elif entity_mode:
        default_poll = DEFAULT_ENTITY_POLLING_INTERVAL
    else:
        default_poll = DEFAULT_POLLING_INTERVAL
    polling_interval = int(options.get(CONF_POLLING_INTERVAL, default_poll))

    if entity_map:
        for var_name, (entity_id, expected_unit) in entity_map.items():
            _LOGGER.info(
                "Entity mapping: %s → %s (%s)", entity_id, var_name, expected_unit
            )
        _LOGGER.info(
            "Entity mode active: reading from %d mapped entities",
            len(entity_map),
        )
        coordinator: (
            FoxESSDataCoordinator | FoxESSEntityCoordinator | FoxESSLocalCoordinator
        ) = FoxESSEntityCoordinator(hass, entity_map, polling_interval)
    elif local_mode:
        assert isinstance(inverter, LocalScheduleBackend)
        coordinator = FoxESSLocalCoordinator(
            hass, gateway, polling_interval, backend=inverter
        )
    else:
        assert inverter is not None
        assert not isinstance(inverter, LocalScheduleBackend)
        coordinator = FoxESSDataCoordinator(hass, inverter, polling_interval)
    await coordinator.async_config_entry_first_refresh()
    if isinstance(inverter, LocalScheduleBackend):
        await async_ready_for_recovery(inverter, dd.store)
    if isinstance(coordinator, FoxESSLocalCoordinator):
        # The gateway's event stream runs for the life of the entry (it is
        # local and cheap — no session gating like the cloud WebSocket). An
        # entry background task is cancelled by HA on unload (C-025).
        entry.async_create_background_task(
            hass,
            coordinator.async_run_stream(),
            name="foxess_local_event_stream",
        )
        _report_missing_local_token(hass, entry)

    entry_data = FoxESSEntryData(coordinator=coordinator, inverter=inverter)
    dd.entries[entry.entry_id] = entry_data
    entry.runtime_data = entry_data

    from .domain_data import build_config

    dd.config = build_config(
        options,
        inverter_max_power_w=inverter.max_power_w if inverter else None,
    )

    # Eagerly create the web session so BMS temperature polling works
    # from the first coordinator refresh (not just when WebSocket starts).
    # Not for a local entry, which may keep the login for switching back.
    if entry.data.get(CONF_WEB_USERNAME) and dd.web_session is None and not local_mode:
        from .foxess.web_session import FoxESSWebSession

        web_session = FoxESSWebSession(
            entry.data[CONF_WEB_USERNAME],
            entry.data[CONF_WEB_PASSWORD],
            base_url=cloud_base_url(entry.data),
            session=async_get_clientsession(hass),
            login_version=entry.data.get(
                CONF_WEB_LOGIN_VERSION, DEFAULT_WEB_LOGIN_VERSION
            ),
        )
        dd.web_session = web_session

        # Discover battery compound ID for BMS temperature polling.
        # Runs as a background task so it doesn't block integration setup
        # (the WS discovery can take up to 75s if no bat data is available).
        if dd.battery_compound_id is None:
            assert not isinstance(inverter, LocalScheduleBackend)
            cloud_inverter = inverter

            async def _discover_battery_id() -> None:
                dd_inner: FoxESSControlData = _dd(hass)
                _plant_id: str | None = dd_inner.plant_id
                if _plant_id is None and cloud_inverter is not None:
                    try:
                        _plant_id = await hass.async_add_executor_job(
                            cloud_inverter.get_plant_id
                        )
                        dd_inner.plant_id = _plant_id
                    except Exception:
                        _LOGGER.debug("Could not discover plantId for battery ID")
                if _plant_id:
                    compound_id = await web_session.async_discover_battery_id(
                        _plant_id, recent_errors=dd_inner.recent_errors
                    )
                    if compound_id:
                        dd_inner.battery_compound_id = compound_id

            hass.async_create_task(
                _discover_battery_id(), name="foxess_discover_battery_id"
            )

    # Register frontend card and WS API once (first real entry).
    # Services are registered in async_setup (before any entry loads).
    if len(dd.entries) == 1:
        _register_websocket_api(hass)
        await _register_card_frontend(hass)
    elif len(dd.entries) > 1:
        _LOGGER.warning(
            "Multiple FoxESS Control entries detected. Services and smart "
            "sessions operate on the first configured inverter only."
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Recover smart sessions persisted before a restart
    await _recover_sessions(hass, inverter)

    # Remove any orphaned managed schedule group left in the inverter when a
    # prior session's teardown did not complete (issue #11).  Runs after
    # recovery so resumed sessions are reflected.  Cloud-only; never raises.
    await reconcile_schedule(hass, inverter)

    # Capture the user's own persistent Min SoC floor — the only value a
    # scheduler handback may ever put back — or restore it if a previous run
    # died with a session floor in the register (issues #4, #16).  Must run
    # AFTER reconcile_schedule: capture only happens when no managed override
    # group is on the inverter, and reconcile is what removes the orphans a
    # failed teardown left behind, so before it "clean" would mean "clean
    # apart from yesterday's leftovers".  Cloud-only; never raises.
    # The local gateway has no such register.
    if not isinstance(inverter, LocalScheduleBackend):
        await async_setup_min_soc_capture(hass, inverter)

    # Notify coordinator so sensors reflect recovered session state immediately
    # (otherwise RestoreSensor shows stale text until the first poll).
    coord = entry_data.coordinator
    if coord is not None and coord.data is not None:
        coord.async_set_updated_data(dict(coord.data))

    # "always" mode: start WS at integration startup and register a
    # watchdog that re-establishes the connection if it drops.
    if _cfg(hass).ws_mode == WS_MODE_ALWAYS:
        await _maybe_start_realtime_ws(hass)

        async def _ws_always_watchdog(_now: datetime.datetime) -> None:
            if _cfg(hass).ws_mode == WS_MODE_ALWAYS:
                await _maybe_start_realtime_ws(hass)

        entry.async_on_unload(
            async_track_time_interval(
                hass,
                _ws_always_watchdog,
                datetime.timedelta(seconds=polling_interval),
            )
        )

    # Proactive schedule conflict detection (cloud mode only).
    # Periodically reads the inverter schedule and warns via persistent
    # notification if unmanaged work modes are found.
    if inverter is not None and not entity_mode:
        from .foxess_adapter import check_schedule_conflicts

        async def _check_conflicts(_now: datetime.datetime) -> None:
            try:
                inv = _get_inverter(hass)
                schedule = await hass.async_add_executor_job(inv.get_schedule)
                conflicts = check_schedule_conflicts(schedule.get("groups", []))
            except Exception:
                return
            dd_inner: FoxESSControlData = hass.data[DOMAIN]
            if conflicts:
                dd_inner.upcoming_conflicts = conflicts
                _LOGGER.warning("Schedule conflict detected: %s", ", ".join(conflicts))
            elif dd_inner.upcoming_conflicts:
                dd_inner.upcoming_conflicts = []
                _LOGGER.info("Schedule conflict resolved")

        entry.async_on_unload(
            async_track_time_interval(
                hass,
                _check_conflicts,
                datetime.timedelta(minutes=30),
            )
        )

    # Session replay after circuit breaker abort.
    # When a session is aborted by the circuit breaker and the time window
    # is still open, we probe the API every 5 minutes. If it recovers,
    # restart the session from current state.
    _REPLAY_INTERVAL = datetime.timedelta(minutes=5)
    _MAX_REPLAY_ATTEMPTS = 6

    def _on_circuit_breaker_abort(session_type: str, state: dict[str, Any]) -> None:
        end = state.get("end")
        if end is None or dt_util.now() >= end:
            return
        dd_inner: FoxESSControlData = hass.data[DOMAIN]
        dd_inner.replay_pending = {
            "type": session_type,
            "state": state,
        }
        dd_inner.replay_attempts = 0
        _LOGGER.info(
            "Session replay eligible: %s (window ends %s)",
            session_type,
            end.strftime("%H:%M"),
        )
        if dd_inner.replay_unsub is None:
            dd_inner.replay_unsub = async_track_time_interval(
                hass, _attempt_replay, _REPLAY_INTERVAL
            )

    async def _attempt_replay(_now: datetime.datetime) -> None:
        dd_inner: FoxESSControlData = hass.data[DOMAIN]
        pending = dd_inner.replay_pending
        if pending is None:
            _cancel_replay(dd_inner)
            return

        state = pending["state"]
        end = state.get("end")
        if end is not None and dt_util.now() >= end:
            _LOGGER.info("Session replay: window expired, cancelling")
            _cancel_replay(dd_inner)
            return

        dd_inner.replay_attempts += 1
        if dd_inner.replay_attempts > _MAX_REPLAY_ATTEMPTS:
            _LOGGER.info("Session replay: max attempts reached, cancelling")
            _cancel_replay(dd_inner)
            return

        try:
            inv = _get_inverter(hass)
            await hass.async_add_executor_job(inv.get_schedule)
        except Exception:
            _LOGGER.debug(
                "Session replay: adapter still unreachable (attempt %d/%d)",
                dd_inner.replay_attempts,
                _MAX_REPLAY_ATTEMPTS,
            )
            return

        session_type = pending["type"]
        _LOGGER.info(
            "Session replay: adapter recovered, restarting %s session (attempt %d)",
            session_type,
            dd_inner.replay_attempts,
        )
        _cancel_replay(dd_inner)

        now_time = dt_util.now().time().replace(second=0, microsecond=0)
        end_dt = state["end"]
        end_time = datetime.time(end_dt.hour, end_dt.minute)

        try:
            if session_type == "charge":
                service_data: dict[str, Any] = {
                    "start_time": now_time.isoformat(),
                    "end_time": end_time.isoformat(),
                    "target_soc": state.get("target_soc", 100),
                }
                if state.get("force"):
                    service_data["replace_conflicts"] = True
                await hass.services.async_call(
                    DOMAIN, SERVICE_SMART_CHARGE, service_data
                )
            elif session_type == "discharge":
                service_data = {
                    "start_time": now_time.isoformat(),
                    "end_time": end_time.isoformat(),
                    "min_soc": state.get("min_soc", 10),
                }
                if state.get("feedin_energy_limit_kwh") is not None:
                    service_data["feedin_energy_limit_kwh"] = state[
                        "feedin_energy_limit_kwh"
                    ]
                await hass.services.async_call(
                    DOMAIN, SERVICE_SMART_DISCHARGE, service_data
                )
        except Exception:
            _LOGGER.exception("Session replay: failed to restart %s", session_type)

    def _cancel_replay(dd_inner: FoxESSControlData) -> None:
        dd_inner.replay_pending = None
        dd_inner.replay_attempts = 0
        if dd_inner.replay_unsub is not None:
            dd_inner.replay_unsub()
            dd_inner.replay_unsub = None

    dd.on_circuit_breaker_abort = _on_circuit_breaker_abort

    # Persist session state on HA shutdown so recovery has fresh data
    # (including cached adapter groups). async_unload_entry runs too but
    # EVENT_HOMEASSISTANT_STOP fires first and guarantees a clean save.
    async def _on_ha_stop(_event: Any) -> None:
        await _persist_active_sessions(hass)

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_ha_stop)
    )

    return True


async def _async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the config entry when options change.

    Also the only place the scheduler-handback **off → on transition** is
    visible.  Home Assistant calls this listener after ``entry.options`` has
    already been replaced but before the reload rebuilds ``dd.config``, so
    ``dd.config`` still carries the *previous* options — comparing the new
    value against itself would detect nothing.

    The re-capture runs *before* the reload deliberately: the reload's own
    crash-recovery pass would otherwise write the stale floor to the device
    first, and the re-capture would then read back the number we had just
    written, laundering the integration's value into the user's.

    A change made while the entry is still being set up waits for that to
    finish, because only then is ``dd.config`` sure to hold the old options.
    """
    async with entry.setup_lock:
        pass
    try:
        from ._min_soc_capture import async_recapture_on_opt_in

        dd = _dd(hass)
        previous = dd.config
        entry_data = dd.entries.get(entry.entry_id)
        inverter = entry_data.inverter if entry_data is not None else None
        await async_recapture_on_opt_in(
            hass,
            None if isinstance(inverter, LocalScheduleBackend) else inverter,
            was_enabled=bool(previous.scheduler_handback) if previous else False,
            now_enabled=bool(
                entry.options.get(CONF_SCHEDULER_HANDBACK, DEFAULT_SCHEDULER_HANDBACK)
            ),
        )
    except Exception:  # noqa: BLE001 — the reload below is the actual job
        _LOGGER.debug(
            "Could not check for a scheduler-handback opt-in (non-critical)",
            exc_info=True,
        )
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    dd = _dd(hass)
    dd.entries.pop(entry.entry_id, None)

    remaining = dd.entries
    if not remaining:
        _LOGGER.info("Unloading last entry %s — cleaning up domain", entry.entry_id)
        # Flush active sessions to disk before teardown.  save_session uses
        # async_delay_save (60s coalesce) which won't fire during a reload.
        await _persist_active_sessions(hass)
        store: Store[dict[str, Any]] | None = dd.store
        if store is not None:
            async with store_lock(store):
                stored = await store.async_load() or {}
                if stored:
                    await store.async_save(stored)
        # Preserve persisted sessions so recovery works after options reload
        ws_stop = _cancel_smart_discharge(hass, clear_storage=False)
        if ws_stop is not None:
            hass.async_create_task(ws_stop, name="foxess_stop_ws_unload_discharge")
        ws_stop = _cancel_smart_charge(hass, clear_storage=False)
        if ws_stop is not None:
            hass.async_create_task(ws_stop, name="foxess_stop_ws_unload_charge")
        # Stop WebSocket unconditionally — _on_session_cancel skips this
        # for "always" mode since _should_start_realtime_ws returns True.
        ws: FoxESSRealtimeWS | None = dd.realtime_ws
        dd.realtime_ws = None
        if ws is not None:
            await ws.async_disconnect()
        # Close web session used for WebSocket auth
        web_session: FoxESSWebSession | None = dd.web_session
        dd.web_session = None
        if web_session is not None:
            await web_session.async_close()

        # Detach debug log handlers (their session filters are held
        # by the handlers themselves and are garbage-collected when
        # the handler is removed).
        fox_logger = logging.getLogger("custom_components.foxess_control")
        for handler in dd.debug_log_handlers:
            fox_logger.removeHandler(handler)
            original = getattr(handler, "original_level", logging.NOTSET)
            fox_logger.setLevel(original)
        hass.data.pop(DOMAIN)

    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up persistent storage when the integration is removed entirely."""
    store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
    await store.async_remove()
    if serial := entry.data.get(CONF_DEVICE_SERIAL):
        await ownership_store(hass, serial).async_remove()


from ._services import _register_services as _register_services  # noqa: E402
