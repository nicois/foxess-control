"""Smart charge/discharge listener loops.

These functions register HA time-based listeners that periodically
adjust charge/discharge power using the pacing algorithms.  They are
parameterized by an :class:`~smart_battery.adapter.InverterAdapter`
so the same logic works for any inverter brand.
"""

from __future__ import annotations

import datetime
import logging
import sys
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.event import (
    async_track_point_in_time,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .adapter import ControlRefusedError, WriteBudgetExhaustedError
from .algorithms import (
    PEAK_DECAY_PER_TICK,
    calculate_charge_power,
    calculate_deferred_start,
    calculate_discharge_deferred_start,
    calculate_discharge_power,
    clamp_export_limit_w,
    is_charge_target_reachable,
    safety_floor_w,
    should_suspend_discharge,
)
from .const import (
    CHARGE_REDEFER_MARGIN_MINUTES,
    CIRCUIT_BREAKER_TICKS_BEFORE_ABORT,
    DEFAULT_EXPORT_LIMIT_MIN_CHANGE,
    DEFAULT_MIN_POWER_CHANGE,
    MAX_CONSECUTIVE_ADAPTER_ERRORS,
    MAX_SOC_UNAVAILABLE_COUNT,
    SMART_CHARGE_ADJUST_SECONDS,
    SMART_DISCHARGE_CHECK_SECONDS,
    WRITE_RESERVE,
    WRITE_RESERVE_TEARDOWN,
)
from .domain_data import get_domain_data, get_first_coordinator
from .events import (
    SESSION_TRANSITION,
    TAPER_UPDATE,
    TICK_SNAPSHOT,
    call_algo,
    emit_event,
    emit_schedule_write,
)
from .logging import diagnostic_context, record_operational_error
from .session import (
    cancel_smart_session,
    save_session,
    session_data_from_charge_state,
    session_data_from_discharge_state,
    store_lock,
)
from .taper import MIN_REQUESTED_W

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.storage import Store

    from .adapter import InverterAdapter
    from .taper import TaperProfile

_LOGGER = logging.getLogger(__name__)


def _exc_summary() -> str:
    """One-line summary of the current exception for warning-level logs."""
    exc = sys.exc_info()[1]
    return f"{type(exc).__name__}: {exc}" if exc else "unknown"


def _notify_replay(
    hass: HomeAssistant,
    domain: str,
    session_type: str,
    state: dict[str, Any],
) -> None:
    """Notify the brand integration that a session is eligible for replay."""
    dd = get_domain_data(hass, domain)
    callback = getattr(dd, "on_circuit_breaker_abort", None)
    if callback is not None:
        callback(session_type, state)


def _get_coordinator_value(
    hass: HomeAssistant,
    domain: str,
    variable: str,
) -> float | None:
    """Read a numeric variable from the first coordinator in domain data."""
    coordinator = get_first_coordinator(hass, domain)
    if coordinator is not None and coordinator.data:
        raw = coordinator.data.get(variable)
        if raw is not None:
            try:
                return float(raw)
            except (ValueError, TypeError):
                return None
    return None


def _get_current_soc(hass: HomeAssistant, domain: str) -> float | None:
    """Get current battery SoC from the coordinator."""
    return _get_coordinator_value(hass, domain, "SoC")


def _get_net_consumption(hass: HomeAssistant, domain: str) -> float:
    """Return net site consumption (loads minus solar) in kW."""
    coordinator = get_first_coordinator(hass, domain)
    if coordinator is not None and coordinator.data:
        try:
            loads = float(coordinator.data.get("loadsPower", 0))
            pv = float(coordinator.data.get("pvPower", 0))
            return loads - pv
        except (ValueError, TypeError):
            return 0.0
    return 0.0


def _get_feedin_energy_kwh(hass: HomeAssistant, domain: str) -> float | None:
    """Return cumulative grid feed-in energy in kWh from the coordinator."""
    return _get_coordinator_value(hass, domain, "feedin")


def _get_smart_headroom(hass: HomeAssistant, domain: str) -> float:
    """Return the charge headroom as a fraction (e.g. 0.10 for 10%)."""
    from .const import CONF_SMART_HEADROOM, DEFAULT_SMART_HEADROOM

    dd = get_domain_data(hass, domain)
    for entry_data in dd.entries.values():
        entry = getattr(entry_data, "entry", None)
        if entry is not None:
            pct: int = entry.options.get(CONF_SMART_HEADROOM, DEFAULT_SMART_HEADROOM)
            return pct / 100.0
    return DEFAULT_SMART_HEADROOM / 100.0


def _get_grid_export_limit(hass: HomeAssistant, domain: str) -> int:
    """Return the grid export limit in watts (0 = no limit)."""
    from .const import CONF_GRID_EXPORT_LIMIT, DEFAULT_GRID_EXPORT_LIMIT

    dd = get_domain_data(hass, domain)
    for entry_data in dd.entries.values():
        entry = getattr(entry_data, "entry", None)
        if entry is not None:
            return int(
                entry.options.get(CONF_GRID_EXPORT_LIMIT, DEFAULT_GRID_EXPORT_LIMIT)
            )
    return DEFAULT_GRID_EXPORT_LIMIT


def _has_export_limit_entity(hass: HomeAssistant, domain: str) -> bool:
    """Return True when the hardware export-limit actuator is configured."""
    from .const import CONF_EXPORT_LIMIT_ENTITY

    dd = get_domain_data(hass, domain)
    for entry_data in dd.entries.values():
        entry = getattr(entry_data, "entry", None)
        if entry is not None and entry.options.get(CONF_EXPORT_LIMIT_ENTITY):
            return True
    return False


def _get_polling_interval_seconds(hass: HomeAssistant, domain: str) -> int:
    """Return the coordinator's polling interval in seconds."""
    from .const import DEFAULT_POLLING_INTERVAL

    coordinator = get_first_coordinator(hass, domain)
    if coordinator is not None and coordinator.update_interval is not None:
        return int(coordinator.update_interval.total_seconds())
    return DEFAULT_POLLING_INTERVAL


def _get_bms_temperature(hass: HomeAssistant, domain: str) -> float | None:
    """Return the BMS battery temperature in °C, or None if unavailable."""
    return _get_coordinator_value(hass, domain, "bmsBatteryTemperature")


def _get_store(hass: HomeAssistant, domain: str) -> Store[dict[str, Any]] | None:
    """Return the session Store from domain data."""
    return get_domain_data(hass, domain).store


_TICK_SNAPSHOT_FIELDS = (
    "SoC",
    "loadsPower",
    "pvPower",
    "batChargePower",
    "batDischargePower",
    "feedinPower",
    "gridConsumptionPower",
    "generationPower",
    "bmsBatteryTemperature",
    "feedin",
    "data_source",
    "_work_mode",
)


def _emit_tick_snapshot(hass: HomeAssistant, domain: str, phase: str) -> None:
    """Emit a tick_snapshot event capturing coordinator state.

    *phase* names the callback that fired (``charge_tick`` /
    ``discharge_tick``).  Replay uses snapshots to drive the simulator
    clock and cross-check per-tick state against recorded reality.
    """
    coordinator = get_first_coordinator(hass, domain)
    if coordinator is None or not coordinator.data:
        return
    state = {k: coordinator.data.get(k) for k in _TICK_SNAPSHOT_FIELDS}
    emit_event(
        _LOGGER,
        TICK_SNAPSHOT,
        phase=phase,
        state=state,
    )


def _record_error(
    hass: HomeAssistant, domain: str, message: str, *, session_type: str = ""
) -> None:
    """Record a session error for UI surfacing (C-026)."""
    if domain not in hass.data:
        return
    dd = get_domain_data(hass, domain)
    prev = dd.smart_error_state or {}
    dd.smart_error_state = {
        "last_error": message,
        "last_error_at": dt_util.now().isoformat(),
        "error_count": prev.get("error_count", 0) + 1,
    }
    _create_session_issue(hass, domain, message, session_type=session_type)


def _create_session_issue(
    hass: HomeAssistant, domain: str, message: str, *, session_type: str = ""
) -> None:
    """Surface a session abort as an HA Repair issue."""
    from homeassistant.helpers.issue_registry import IssueSeverity, async_create_issue

    if not session_type:
        session_type = "charge" if "harge" in message else "discharge"
    async_create_issue(
        hass,
        domain,
        "session_aborted",
        is_fixable=False,
        severity=IssueSeverity.WARNING,
        translation_key="session_aborted",
        translation_placeholders={
            "session_type": session_type,
            "reason": message,
        },
    )


def _create_unreachable_issue(
    hass: HomeAssistant,
    domain: str,
    *,
    current_soc: float,
    target_soc: int,
    remaining_hours: float,
    max_power_w: int,
) -> None:
    """Surface an unreachable charge target as an HA Repair issue (C-022).

    Passes translation_placeholders so the rendered title + description
    can name the actual gap (current SoC, target, remaining window, max
    power) instead of falling back to the raw translation key (C-020).
    """
    try:
        from homeassistant.helpers.issue_registry import (
            IssueSeverity,
            async_create_issue,
        )

        async_create_issue(
            hass,
            domain,
            "charge_target_unreachable",
            is_fixable=False,
            severity=IssueSeverity.WARNING,
            translation_key="charge_target_unreachable",
            translation_placeholders={
                "current_soc": f"{current_soc:.1f}",
                "target_soc": str(target_soc),
                "remaining_hours": f"{remaining_hours:.2f}",
                "max_power_w": str(max_power_w),
            },
        )
    except Exception:
        _LOGGER.debug("Failed to create unreachable issue (non-critical)")


def _clear_unreachable_issue(hass: HomeAssistant, domain: str) -> None:
    """Dismiss the unreachable charge target issue."""
    try:
        from homeassistant.helpers.issue_registry import async_delete_issue

        async_delete_issue(hass, domain, "charge_target_unreachable")
    except Exception:
        _LOGGER.debug("Failed to clear unreachable issue (non-critical)")


def _clear_session_issue(hass: HomeAssistant, domain: str) -> None:
    """Clear the session abort issue when a new session starts."""
    from homeassistant.helpers.issue_registry import async_delete_issue

    async_delete_issue(hass, domain, "session_aborted")


def _adapter_error_context(
    session_label: str,
    err: BaseException,
    *,
    count: int,
) -> dict[str, Any]:
    """Assemble the structured facts a triage needs about one failed tick.

    Brand-agnostic: the errno is read generically (``errno`` is the
    conventional attribute on API/OS errors, and is simply absent on
    exceptions that have none), and anything brand-specific — the payload
    the brand tried to write, the endpoint, the device's own message —
    comes from the annotation the brand layer attached to the exception
    (see :data:`smart_battery.logging.DIAGNOSTIC_CONTEXT_ATTR`).  No brand
    module is imported (C-039).
    """
    context: dict[str, Any] = {
        "session_type": session_label,
        "consecutive_error_count": count,
        "max_consecutive": MAX_CONSECUTIVE_ADAPTER_ERRORS,
    }
    errno = getattr(err, "errno", None)
    if isinstance(errno, int) and not isinstance(errno, bool):
        context["errno"] = errno
    attempted = diagnostic_context(err)
    if attempted:
        context["attempted_write"] = attempted
        if "errno" not in context and isinstance(attempted.get("errno"), int):
            context["errno"] = attempted["errno"]
    return context


def _adapter_error_dedupe_key(
    category: str,
    session_label: str,
    err: BaseException,
    context: dict[str, Any],
) -> str:
    """Signature that decides whether two failures are "the same" failure.

    Includes the attempted payload, so the *same* errno on a *different*
    payload is new information and gets its own entry — that difference is
    precisely what identifies which field a device is rejecting.
    """
    return "|".join(
        (
            category,
            session_label,
            type(err).__name__,
            str(err),
            repr(context.get("errno")),
            repr(context.get("attempted_write", {}).get("groups")),
        )
    )


def _record_adapter_error(
    hass: HomeAssistant,
    domain: str,
    session_label: str,
    err: BaseException,
    *,
    count: int,
) -> None:
    """Capture a failed adapter tick into the diagnostics ring buffer (D-059).

    This path — not the coordinator's, not the reconcile's — is the one that
    actually aborts a user's session, and it was the only significant error
    path that never reached ``recent_errors``: issue #17 arrived with an
    *empty* buffer despite three schedule writes rejected with errno 40257.
    Without this a reporter has nothing structured to send us, which defeats
    C-026 (persistent errors surfaced via state, not just logs) and C-020
    exactly where they matter most.

    Buffer policy: consecutive repeats of the same failure signature
    collapse into one entry carrying ``repeat`` / ``last_t``.  The buffer
    holds 30 entries and a failing session retries every tick — and session
    replay restarts it — so appending per occurrence would evict every other
    error class in the download.  Collapsing bounds the buffer at one entry
    per distinct failure while losing nothing: the count and both timestamps
    are kept, and every occurrence is still logged.

    Replaces the old bare ``"transient error (n/m), will retry"`` warning;
    the retry position is carried in the *attempted* string so the single
    log line remains self-sufficient.

    Never raises and never alters control flow: C-024's escalation happens
    in the caller and must not depend on whether recording succeeded.
    """
    try:
        context = _adapter_error_context(session_label, err, count=count)
        category = "adapter_error"
        record_operational_error(
            _LOGGER,
            getattr(get_domain_data(hass, domain), "recent_errors", None),
            category=category,
            attempted=(
                f"smart {session_label} tick "
                f"({count}/{MAX_CONSECUTIVE_ADAPTER_ERRORS} consecutive, "
                "will retry)"
            ),
            exc=err,
            hint=(
                "the inverter rejected or could not accept the write; compare "
                "the attempted payload in this record against the ranges the "
                "device declares in environment.scheduler_limits"
            ),
            context=context,
            severity="warning",
            dedupe_key=_adapter_error_dedupe_key(category, session_label, err, context),
        )
    except Exception:  # noqa: BLE001 — observability must never break control
        _LOGGER.debug("Failed to record adapter error (non-critical)", exc_info=True)


def _record_breaker_open(
    hass: HomeAssistant,
    domain: str,
    session_label: str,
    err: BaseException,
    *,
    count: int,
) -> None:
    """Record the C-024 escalation as its own event.

    A distinct category from :func:`_record_adapter_error` so it is never
    collapsed into the underlying failure: the transition from "retrying"
    to "holding position" is the moment the session stopped being adjusted,
    and a user must be able to see that without reading logs (C-020).

    Replaces the old bare warning; recording does not change when or whether
    the breaker opens.
    """
    try:
        context = _adapter_error_context(session_label, err, count=count)
        category = "circuit_breaker_open"
        record_operational_error(
            _LOGGER,
            getattr(get_domain_data(hass, domain), "recent_errors", None),
            category=category,
            attempted=(
                f"smart {session_label}: {count} consecutive adapter errors, "
                "circuit breaker open (holding position for up to "
                f"{CIRCUIT_BREAKER_TICKS_BEFORE_ABORT} ticks)"
            ),
            exc=err,
            hint=(
                "the session is holding its last commanded position; it will "
                "abort to self-use if the adapter does not recover"
            ),
            context=context,
            severity="error",
            dedupe_key=_adapter_error_dedupe_key(category, session_label, err, context),
        )
    except Exception:  # noqa: BLE001 — observability must never break control
        _LOGGER.debug("Failed to record breaker opening (non-critical)", exc_info=True)


def _may_write(
    adapter: InverterAdapter, cur_state: dict[str, Any], reserve: int
) -> bool:
    """Whether a write now would leave *reserve* writes in the budget.

    A refusal is shown on the session (C-026): the power stays where it is
    until ``pacing_paused_until``.
    """
    budget = adapter.write_budget()
    if budget is None or budget.remaining > reserve:
        return True
    if not cur_state.get("pacing_paused"):
        _LOGGER.info(
            "Smart session: %d control write(s) left, keeping them to suspend "
            "and end the session; power stays as it is",
            budget.remaining,
        )
    cur_state["pacing_paused"] = True
    cur_state["pacing_paused_until"] = (
        budget.next_free_at.isoformat() if budget.next_free_at is not None else None
    )
    return False


async def _with_circuit_breaker(
    cur_state: dict[str, Any],
    session_label: str,
    inner_fn: Callable[[dict[str, Any]], Any],
    on_abort: Callable[[], Any],
    hass: HomeAssistant,
    domain: str,
) -> None:
    """Run inner_fn with two-tier circuit breaker protection (C-024).

    Tier 1: after MAX_CONSECUTIVE_ADAPTER_ERRORS consecutive failures,
    open the breaker and hold position.  Tier 2: after
    CIRCUIT_BREAKER_TICKS_BEFORE_ABORT additional ticks with breaker
    open, abort the session and notify replay.
    """
    if cur_state.get("circuit_open"):
        ticks = cur_state.get("circuit_open_ticks", 0) + 1
        cur_state["circuit_open_ticks"] = ticks
        if ticks >= CIRCUIT_BREAKER_TICKS_BEFORE_ABORT:
            try:
                _soc = _get_current_soc(hass, domain)
            except Exception:
                _soc = None
            label = session_label.capitalize()
            _LOGGER.error(
                "Smart %s: circuit breaker open for %d ticks, "
                "aborting session (SoC=%s)",
                session_label,
                ticks,
                _soc,
            )
            _record_error(
                hass,
                domain,
                f"{label} session aborted: adapter unreachable",
                session_type=session_label,
            )
            _notify_replay(hass, domain, session_label, dict(cur_state))
            try:
                await on_abort()
            except Exception:
                _LOGGER.exception("Smart %s: cleanup also failed", session_label)
            return
        _LOGGER.warning(
            "Smart %s: circuit breaker open, holding position (tick %d/%d)",
            session_label,
            ticks,
            CIRCUIT_BREAKER_TICKS_BEFORE_ABORT,
        )
        return

    cur_state["pacing_paused"] = False
    cur_state["pacing_paused_until"] = None
    try:
        await inner_fn(cur_state)
        cur_state["consecutive_error_count"] = 0
        if cur_state.get("circuit_open"):
            _LOGGER.info(
                "Smart %s: adapter recovered, circuit breaker reset", session_label
            )
            cur_state["circuit_open"] = False
            cur_state["circuit_open_ticks"] = 0
            cur_state.pop("circuit_open_since", None)
    except WriteBudgetExhaustedError as err:
        _LOGGER.info("Smart %s: %s", session_label, err)
        cur_state["pacing_paused"] = True
    except ControlRefusedError as err:
        # Retrying cannot help, and neither can a replay of the session.
        _LOGGER.error("Smart %s: control refused, ending: %s", session_label, err)
        _record_error(
            hass,
            domain,
            f"{session_label.capitalize()} session ended: {err}",
            session_type=session_label,
        )
        try:
            await on_abort()
        except Exception:
            _LOGGER.exception("Smart %s: cleanup also failed", session_label)
    except Exception as err:
        count = cur_state.get("consecutive_error_count", 0) + 1
        cur_state["consecutive_error_count"] = count
        _record_adapter_error(hass, domain, session_label, err, count=count)
        if count < MAX_CONSECUTIVE_ADAPTER_ERRORS:
            return
        cur_state["circuit_open"] = True
        cur_state["circuit_open_ticks"] = 0
        cur_state["circuit_open_since"] = dt_util.now().isoformat()
        _record_breaker_open(hass, domain, session_label, err, count=count)
        label = session_label.capitalize()
        _record_error(
            hass,
            domain,
            f"{label}: adapter errors, holding position (circuit breaker)",
            session_type=session_label,
        )


def _get_taper_profile(hass: HomeAssistant, domain: str) -> TaperProfile | None:
    """Return the adaptive taper profile from domain data.

    Returns None if the profile has not been loaded yet.  Brand
    integrations should load it on startup via
    :func:`~smart_battery.session.load_taper_profile`.
    """
    return get_domain_data(hass, domain).taper_profile


async def _save_taper_profile(
    hass: HomeAssistant, domain: str, profile: TaperProfile
) -> None:
    """Persist the taper profile to the session Store."""
    store = _get_store(hass, domain)
    if store is None:
        return
    async with store_lock(store):
        stored: dict[str, Any] = await store.async_load() or {}
        stored["taper_profile"] = profile.to_dict()
        await store.async_save(stored)


TEMP_STABILITY_SECONDS = 600  # 10 minutes
TEMP_DEFICIT_THRESHOLD = 0.95  # actual must be < 95% of requested


def _discharge_taper_request_w(
    hass: HomeAssistant, domain: str, cur_state: dict[str, Any]
) -> float | None:
    """Battery discharge this tick would deliver if the BMS did not limit it.

    The inverter's output is ``fdPwr``, or the export limit plus the house
    load when that is lower; DC solar supplies part of it, so the battery
    is asked for the rest.  ``None`` when an input is missing: the tick
    can then bound the BMS limit but not measure it (D-011).
    """
    pv_kw = _get_coordinator_value(hass, domain, "pvPower")
    if pv_kw is None:
        return None
    output_w = float(cur_state["last_power_w"])
    if _has_export_limit_entity(hass, domain):
        # The actuator holds whatever was last set; until this session has
        # written it, the cap on the output is unknown.
        export_w = cur_state.get("last_export_limit_written_w")
        if export_w is None:
            return None
    else:
        export_w = _get_grid_export_limit(hass, domain) or None
    if export_w is not None:
        loads_kw = _get_coordinator_value(hass, domain, "loadsPower")
        if loads_kw is None:
            return None
        output_w = min(output_w, float(export_w) + loads_kw * 1000)
    return output_w - pv_kw * 1000


def _record_taper_observation(
    hass: HomeAssistant,
    domain: str,
    taper: TaperProfile | None,
    cur_state: dict[str, Any],
    soc: float,
    coordinator_var: str,
    record_fn_name: str,
    *,
    request_w: float | None,
    save_every: int,
    interval_seconds: int,
) -> None:
    """Record what this tick shows about the BMS limit (D-011).

    Shared between charge and discharge listeners.  *request_w* is the
    battery power the tick asked for, after everything except the BMS
    that limits it; ``None`` when that is unknown.

    A shortfall (actual below ``TEMP_DEFICIT_THRESHOLD`` of the request)
    is the BMS limiting: ``actual / max_power_w`` is recorded.  A met
    request only shows the limit is at least that, so it lifts a lower
    bin and creates none, except at full power where it measures "no
    taper".  It also replaces a temperature factor shown to be too low.
    Temperature taper needs a shortfall sustained for
    ``TEMP_STABILITY_SECONDS``; *interval_seconds* is the tick interval
    (300 for charge, 60 for discharge).
    """
    if taper is None or cur_state.get("last_power_w", 0) < MIN_REQUESTED_W:
        cur_state["taper_deficit_streak"] = 0
        return
    actual_kw = _get_coordinator_value(hass, domain, coordinator_var)
    if actual_kw is None:
        cur_state["taper_deficit_streak"] = 0
        return

    actual_w = actual_kw * 1000
    # The ratio is against the inverter maximum: "what fraction of
    # maximum does the BMS accept at this SoC".
    max_power_w = cur_state.get("max_power_w", cur_state["last_power_w"])
    shortfall = (
        request_w is not None
        and request_w >= MIN_REQUESTED_W
        and actual_w < request_w * TEMP_DEFICIT_THRESHOLD
    )
    full_power = (
        request_w is not None and request_w >= max_power_w * TEMP_DEFICIT_THRESHOLD
    )

    bms_temp = _get_bms_temperature(hass, domain)
    # record_fn_name is "record_charge" or "record_discharge"; its
    # temperature counterparts follow the same naming.
    raise_fn_name = record_fn_name.replace("record_", "raise_")
    if not shortfall and bms_temp is not None:
        getattr(taper, raise_fn_name + "_temp_floor")(
            bms_temp, soc, max_power_w, actual_w
        )
    if shortfall or full_power:
        getattr(taper, record_fn_name)(soc, max_power_w, actual_w, bms_temp)
        emit_event(
            _LOGGER,
            TAPER_UPDATE,
            kind=record_fn_name,
            soc=soc,
            requested_w=request_w,
            max_power_w=max_power_w,
            actual_w=actual_w,
        )
    else:
        getattr(taper, raise_fn_name + "_floor")(soc, max_power_w, actual_w, bms_temp)

    if shortfall:
        cur_state["taper_deficit_streak"] = cur_state.get("taper_deficit_streak", 0) + 1
    else:
        cur_state["taper_deficit_streak"] = 0

    streak_seconds = cur_state["taper_deficit_streak"] * interval_seconds
    if streak_seconds >= TEMP_STABILITY_SECONDS and bms_temp is not None:
        getattr(taper, record_fn_name + "_temp")(bms_temp, soc, max_power_w, actual_w)

    cur_state["taper_tick"] = cur_state.get("taper_tick", 0) + 1
    if cur_state["taper_tick"] % save_every == 0:
        hass.async_create_task(
            _save_taper_profile(hass, domain, taper), name=f"{domain}_save_taper"
        )


def cancel_smart_charge(
    hass: HomeAssistant,
    domain: str,
    *,
    clear_storage: bool = True,
) -> Any:
    """Cancel any active smart charge listeners and clear stored session.

    Returns the deferred WS shutdown coroutine (if any) from the cancel hook.
    Callers should await it AFTER override removal completes.
    """
    if clear_storage:
        # The session is over, so is its repair (#65).  A reload keeps the
        # stored session, which resumes and re-checks reachability.
        _clear_unreachable_issue(hass, domain)
    return cancel_smart_session(
        get_domain_data(hass, domain),
        "smart_charge_state",
        "smart_charge_unsubs",
        _get_store(hass, domain),
        "smart_charge",
        hass,
        clear_storage=clear_storage,
    )


def cancel_smart_discharge(
    hass: HomeAssistant,
    domain: str,
    *,
    clear_storage: bool = True,
) -> Any:
    """Cancel any active smart discharge listeners and clear stored session.

    Returns the deferred WS shutdown coroutine (if any) from the cancel hook.
    Callers should await it AFTER override removal completes.
    """
    return cancel_smart_session(
        get_domain_data(hass, domain),
        "smart_discharge_state",
        "smart_discharge_unsubs",
        _get_store(hass, domain),
        "smart_discharge",
        hass,
        clear_storage=clear_storage,
    )


def setup_smart_charge_listeners(
    hass: HomeAssistant,
    domain: str,
    adapter: InverterAdapter,
) -> Any:
    """Register HA listeners for an active smart charge session.

    Returns the periodic callback so callers can wrap it (e.g. with
    a WebSocket reconnect check).

    Reads all parameters from the ``smart_charge_state`` attribute of domain data.
    """
    from .types import WorkMode

    _clear_session_issue(hass, domain)
    _clear_unreachable_issue(hass, domain)
    dd = get_domain_data(hass, domain)
    state = dd.smart_charge_state
    if state is None:
        raise RuntimeError("smart_charge_state must be set before calling listeners")
    end: datetime.datetime = state["end"]
    end_utc = dt_util.as_utc(end)
    my_session_id: str = state["session_id"]

    async def _remove_charge_override() -> None:
        emit_schedule_write(
            _LOGGER, WorkMode.FORCE_CHARGE, call_site="remove_charge_override"
        )
        try:
            await adapter.remove_override(hass, WorkMode.FORCE_CHARGE)
        except Exception:
            _LOGGER.warning(
                "Smart charge: override removal failed, scheduling retry: %s",
                _exc_summary(),
            )
            get_domain_data(hass, domain).pending_override_cleanup = {
                "mode": WorkMode.FORCE_CHARGE.value,
            }

    def _is_my_session() -> bool:
        cur = get_domain_data(hass, domain).smart_charge_state
        return cur is not None and cur.get("session_id") == my_session_id

    async def _on_charge_timer_expire(_now: datetime.datetime) -> None:
        if not _is_my_session():
            return
        _LOGGER.info("Smart charge: window ended, removing override")
        _clear_unreachable_issue(hass, domain)
        cur = get_domain_data(hass, domain).smart_charge_state
        charging_started = (cur or {}).get("charging_started", False)
        ws_stop = cancel_smart_charge(hass, domain)
        if charging_started:
            await _remove_charge_override()
        if ws_stop is not None:
            await ws_stop

    async def _abort_charge() -> None:
        charging_started = (get_domain_data(hass, domain).smart_charge_state or {}).get(
            "charging_started", False
        )
        if _is_my_session():
            _clear_unreachable_issue(hass, domain)
            ws_stop = cancel_smart_charge(hass, domain)
            if charging_started:
                await _remove_charge_override()
            if ws_stop is not None:
                await ws_stop

    async def _adjust_charge_power(_now: datetime.datetime) -> None:
        cur_state = get_domain_data(hass, domain).smart_charge_state
        if cur_state is None or cur_state.get("session_id") != my_session_id:
            return

        await _with_circuit_breaker(
            cur_state,
            "charge",
            _adjust_charge_power_inner,
            _abort_charge,
            hass,
            domain,
        )

    def _cancel_deferred_wake(cur_state: dict[str, Any]) -> None:
        """Cancel any pending deferred-start point-in-time wake."""
        unsub = cur_state.pop("_deferred_wake_unsub", None)
        cur_state.pop("_deferred_wake_at", None)
        if unsub is not None:
            try:
                unsub()
            except Exception:
                _LOGGER.debug(
                    "Smart charge: deferred-wake cancel raised: %s",
                    _exc_summary(),
                )

    def _schedule_deferred_wake(
        cur_state: dict[str, Any], deferred: datetime.datetime
    ) -> None:
        """Schedule a one-shot wake at the committed deferred-start time.

        Without this, the deferred→active transition only happens when
        the periodic ``SMART_CHARGE_ADJUST_SECONDS`` (5 min) interval
        tick next observes ``now >= deferred_start_committed`` — so the
        transition (and the ``on_session_started`` WS-startup hook) can
        lag the real deferred-start deadline by up to one full interval
        (live 2026-06-02: status sensor read "charging" at 01:00:10 but
        the WebSocket did not come up until 01:04:04 — ~3 m 54 s of
        ``data_freshness=api``).  This makes the transition event-driven
        on the deadline itself.  C-020.

        Idempotent: a no-op when a wake is already scheduled for the same
        deadline; reschedules when the recomputed deadline moves (the
        deferred-start algorithm re-runs each tick on live inputs).
        """
        existing_at: datetime.datetime | None = cur_state.get("_deferred_wake_at")
        if existing_at is not None and existing_at == deferred:
            return
        _cancel_deferred_wake(cur_state)
        cur_state["_deferred_wake_unsub"] = async_track_point_in_time(
            hass, _adjust_charge_power, dt_util.as_utc(deferred)
        )
        cur_state["_deferred_wake_at"] = deferred

    async def _adjust_charge_power_inner(
        cur_state: dict[str, Any],
    ) -> None:
        _emit_tick_snapshot(hass, domain, "charge_tick")
        cur_soc = _get_current_soc(hass, domain)
        if cur_soc is None:
            cur_state["soc_unavailable_count"] = (
                cur_state.get("soc_unavailable_count", 0) + 1
            )
            if cur_state["soc_unavailable_count"] >= MAX_SOC_UNAVAILABLE_COUNT:
                _LOGGER.warning(
                    "Smart charge: SoC unavailable for %d checks, aborting",
                    cur_state["soc_unavailable_count"],
                )
                _record_error(
                    hass,
                    domain,
                    "Charge aborted: SoC unavailable for 15 min",
                    session_type="charge",
                )
                charging_started = cur_state.get("charging_started", False)
                if _is_my_session():
                    ws_stop = cancel_smart_charge(hass, domain)
                    if charging_started:
                        await _remove_charge_override()
                    if ws_stop is not None:
                        await ws_stop
                return
            _LOGGER.debug("Smart charge: SoC unavailable, skipping adjustment")
            return
        cur_state["soc_unavailable_count"] = 0

        if cur_soc >= cur_state["target_soc"]:
            if not cur_state.get("target_reached"):
                if cur_state.get("charging_started", False):
                    await _remove_charge_override()
                    cur_state["groups"] = []
                cur_state["target_reached"] = True
                _LOGGER.info(
                    "Smart charge: SoC %.1f%% >= target %d%%, "
                    "charge stopped, monitoring until window ends",
                    cur_soc,
                    cur_state["target_soc"],
                )
            return
        if cur_state.get("target_reached"):
            if cur_state.get("full_power"):
                # D-069: reaching the target finishes a forced charge.  It
                # does not re-arm on a dip, which restarted ForceCharge at
                # 99 % for the rest of the window (issue #32).
                return
            cur_state["target_reached"] = False
            _LOGGER.info(
                "Smart charge: SoC %.1f%% dropped below target %d%%, resuming",
                cur_soc,
                cur_state["target_soc"],
            )

        now_dt = dt_util.now()
        remaining = (cur_state["end"] - now_dt).total_seconds() / 3600.0
        if remaining <= 0:
            _LOGGER.info("Smart charge: window expired during adjustment, reverting")
            charging_started = cur_state.get("charging_started", False)
            if _is_my_session():
                ws_stop = cancel_smart_charge(hass, domain)
                if charging_started:
                    await _remove_charge_override()
                if ws_stop is not None:
                    await ws_stop
            return

        net_consumption = _get_net_consumption(hass, domain)
        headroom = _get_smart_headroom(hass, domain)
        taper = _get_taper_profile(hass, domain)
        effective_max = cur_state["max_power_w"]
        cur_state["effective_max_power_w"] = effective_max

        bms_temp = _get_bms_temperature(hass, domain)

        if cur_state.get("charging_started"):
            _record_taper_observation(
                hass,
                domain,
                taper,
                cur_state,
                cur_soc,
                "batChargePower",
                "record_charge",
                request_w=cur_state["last_power_w"],
                save_every=3,
                interval_seconds=SMART_CHARGE_ADJUST_SECONDS,
            )

        def _maybe_clear_unreachable_on_early_return() -> None:
            """Clear the unreachable Repair issue if the algorithm now
            reports the target reachable.

            Mirrors the post-adjust block at the end of this function
            (the "Already charging — adjust power" branch) so that the
            issue is also cleared when the listener exits via either
            of the two early-return paths below — pre-start defer and
            D-043 re-defer.  Without this, an issue raised during
            active charge persists after a re-defer because subsequent
            ticks exit via pre-start defer and never reach the
            post-adjust clear (live failure 2026-05-18; C-022, C-026).

            Same algorithm + same parameter list as the post-adjust
            call (C-038 parity) so the listener and the operations
            sensor see the same reachability verdict.
            """
            if not cur_state.get("unreachable_issued"):
                return
            reachable = call_algo(
                _LOGGER,
                is_charge_target_reachable,
                "pre_return",
                current_soc=cur_soc,
                target_soc=cur_state["target_soc"],
                battery_capacity_kwh=cur_state["battery_capacity_kwh"],
                remaining_hours=remaining,
                max_power_w=effective_max,
                net_consumption_kw=net_consumption,
                headroom=headroom,
                taper_profile=taper,
                bms_temp_c=bms_temp,
            )
            if reachable:
                _clear_unreachable_issue(hass, domain)
                cur_state["unreachable_issued"] = False

        full_power = bool(cur_state.get("full_power"))

        if not cur_state["charging_started"]:
            # Check if it's time to start deferred charging.  A full-power
            # session (force_charge) never defers: it charges at maximum
            # power for its whole window (issue #32).
            deferred = (
                now_dt
                if full_power
                else call_algo(
                    _LOGGER,
                    calculate_deferred_start,
                    "pre_start",
                    current_soc=cur_soc,
                    target_soc=cur_state["target_soc"],
                    battery_capacity_kwh=cur_state["battery_capacity_kwh"],
                    max_power_w=effective_max,
                    end=cur_state["end"],
                    net_consumption_kw=net_consumption,
                    start=cur_state["start"],
                    headroom=headroom,
                    taper_profile=taper,
                    bms_temp_c=bms_temp,
                )
            )
            # Commit the listener's decision so the sensor reads a stable
            # value between listener ticks.  Without this, the sensor
            # recomputes deferred on every ~5 s coordinator refresh with
            # noisy live inputs (net consumption, fractional-percent SoC)
            # and oscillates on the now >= deferred boundary (live 2026-04-27
            # ops-sensor thrash).
            cur_state["deferred_start_committed"] = deferred
            if now_dt < deferred:
                _LOGGER.debug(
                    "Smart charge: deferring until ~%02d:%02d "
                    "(SoC=%.1f%%, net_consumption=%.2fkW, "
                    "capacity=%.1fkWh, max_power=%dW, headroom=%.0f%%)",
                    deferred.hour,
                    deferred.minute,
                    cur_soc,
                    net_consumption,
                    cur_state["battery_capacity_kwh"],
                    effective_max,
                    headroom * 100,
                )
                # Event-driven transition: wake exactly at the committed
                # deferred-start deadline rather than waiting for the next
                # periodic interval tick (C-020 — see _schedule_deferred_wake).
                _schedule_deferred_wake(cur_state, deferred)
                _maybe_clear_unreachable_on_early_return()
                return
            # Deadline reached — transitioning to active now; drop any
            # pending wake so it can't re-fire after the transition.
            _cancel_deferred_wake(cur_state)
            if not _may_write(adapter, cur_state, WRITE_RESERVE_TEARDOWN):
                return

            # Time to start charging
            new_power = (
                effective_max
                if full_power
                else call_algo(
                    _LOGGER,
                    calculate_charge_power,
                    "initial",
                    current_soc=cur_soc,
                    target_soc=cur_state["target_soc"],
                    battery_capacity_kwh=cur_state["battery_capacity_kwh"],
                    remaining_hours=remaining,
                    max_power_w=effective_max,
                    net_consumption_kw=net_consumption,
                    headroom=headroom,
                    taper_profile=taper,
                    bms_temp_c=bms_temp,
                )
            )
            emit_schedule_write(
                _LOGGER,
                WorkMode.FORCE_CHARGE,
                power_w=new_power,
                fd_soc=100,
                call_site="charge_deferred_start",
            )
            await adapter.apply_mode(hass, WorkMode.FORCE_CHARGE, new_power, fd_soc=100)

            # Re-check state after await
            if not _is_my_session():
                return
            _cs = get_domain_data(hass, domain).smart_charge_state
            if _cs is None:
                return
            cur_state = _cs

            cur_state["groups"] = []
            cur_state["last_power_w"] = new_power
            cur_state["charging_started"] = True
            cur_state["charging_started_at"] = now_dt
            # Clear the committed deferred-start: charging is now active
            # and the sensor reads charging_started directly.
            cur_state["deferred_start_committed"] = None
            cur_state["start_soc"] = cur_soc
            cur_state["charging_started_energy_kwh"] = (
                cur_soc / 100.0 * cur_state["battery_capacity_kwh"]
            )
            _LOGGER.info(
                "Smart charge: deferred charge started (SoC=%.1f%%, power=%dW)",
                cur_soc,
                new_power,
            )
            emit_event(
                _LOGGER,
                SESSION_TRANSITION,
                session_type="charge",
                state="started",
                reason="deferred_end",
            )
            # Notify the brand layer of the deferred→active transition
            # so it can wake brand-specific machinery that depends on
            # the session being active (e.g. starting a real-time
            # WebSocket connection that ``_should_start_realtime_ws``
            # only enables once a session is active).  Event-driven
            # rather than waiting for the next periodic adjust tick —
            # without this hook the brand-side WS-startup wrapper can
            # lag the actual transition by up to
            # ``SMART_CHARGE_ADJUST_SECONDS`` seconds (live observation
            # 2026-05-19: 4 m 20 s gap between status flip and WS
            # connect).  C-020 / C-039.
            try:
                adapter.on_session_started(session_type="charge")
            except Exception:
                _LOGGER.warning(
                    "Smart charge: adapter.on_session_started raised: %s",
                    _exc_summary(),
                )
            await save_session(
                _get_store(hass, domain),
                "smart_charge",
                session_data_from_charge_state(cur_state),
            )
            return

        # D-043: re-defer when ahead of schedule (solar supplement).  Never
        # for a full-power session (force_charge): it charges at maximum
        # power for its whole window, and re-deferring handed it back to
        # self-use — for good when battery capacity is unset (issue #32).
        deferred = (
            now_dt
            if full_power
            else call_algo(
                _LOGGER,
                calculate_deferred_start,
                "redefer_check",
                current_soc=cur_soc,
                target_soc=cur_state["target_soc"],
                battery_capacity_kwh=cur_state["battery_capacity_kwh"],
                max_power_w=effective_max,
                end=cur_state["end"],
                net_consumption_kw=net_consumption,
                start=cur_state["start"],
                headroom=headroom,
                taper_profile=taper,
                bms_temp_c=bms_temp,
            )
        )
        # Well ahead, or it would pause and resume with every 1 % of SoC; and
        # not with the last writes, or resuming would have to wait (D-080).
        ahead = deferred - now_dt
        if ahead >= datetime.timedelta(
            minutes=CHARGE_REDEFER_MARGIN_MINUTES
        ) and _may_write(adapter, cur_state, WRITE_RESERVE):
            _LOGGER.info(
                "Smart charge: ahead of schedule (SoC=%.1f%%), "
                "re-deferring until ~%02d:%02d",
                cur_soc,
                deferred.hour,
                deferred.minute,
            )
            # Clear the unreachable Repair issue if a previous tick
            # raised it and the algorithm now reports the target
            # reachable — the post-adjust clear at the bottom of this
            # function is unreachable from this early return, so the
            # issue would otherwise persist for the rest of the
            # session (live failure 2026-05-18; C-022, C-026).
            _maybe_clear_unreachable_on_early_return()
            await _remove_charge_override()
            if not _is_my_session():
                return
            _cs = get_domain_data(hass, domain).smart_charge_state
            if _cs is None:
                return
            _cs["charging_started"] = False
            _cs["charging_started_at"] = None
            # Commit the re-deferral decision so the sensor holds "deferred"
            # until the next listener tick — mirror of the pre_start branch
            # above.  Without this, the sensor recomputes deferred from live
            # inputs and flips back to "charging" within seconds.
            _cs["deferred_start_committed"] = deferred
            # Re-arm the event-driven wake for the new (re-deferred)
            # deadline so the resumed transition is prompt (C-020).
            _schedule_deferred_wake(_cs, deferred)
            await save_session(
                _get_store(hass, domain),
                "smart_charge",
                session_data_from_charge_state(_cs),
            )
            return

        # Already charging — adjust power as needed
        if cur_state.get("full_power"):
            new_power = effective_max
        else:
            started_at = cur_state.get("charging_started_at")
            if started_at is not None:
                elapsed_since_start = (now_dt - started_at).total_seconds() / 3600.0
                window_from_start = (
                    cur_state["end"] - started_at
                ).total_seconds() / 3600.0
            else:
                elapsed_since_start = 0.0
                window_from_start = 0.0
            new_power = call_algo(
                _LOGGER,
                calculate_charge_power,
                "adjust",
                current_soc=cur_soc,
                target_soc=cur_state["target_soc"],
                battery_capacity_kwh=cur_state["battery_capacity_kwh"],
                remaining_hours=remaining,
                max_power_w=effective_max,
                net_consumption_kw=net_consumption,
                headroom=headroom,
                charging_started_energy_kwh=cur_state.get(
                    "charging_started_energy_kwh"
                ),
                elapsed_since_charge_started=elapsed_since_start,
                effective_charge_window=window_from_start,
                min_power_change_w=cur_state["min_power_change"],
                taper_profile=taper,
                bms_temp_c=bms_temp,
            )

        if (
            abs(new_power - cur_state["last_power_w"]) < cur_state["min_power_change"]
            and new_power != effective_max
        ):
            _LOGGER.debug(
                "Smart charge: power change %dW -> %dW below threshold %dW, skipping",
                cur_state["last_power_w"],
                new_power,
                cur_state["min_power_change"],
            )
            return

        previous_power = cur_state["last_power_w"]
        if new_power != previous_power and not _may_write(
            adapter, cur_state, WRITE_RESERVE
        ):
            new_power = previous_power

        if new_power != cur_state["last_power_w"]:
            _LOGGER.info(
                "Smart charge: adjusting power %dW -> %dW"
                " (SoC=%.1f%%, remaining=%.2fh)",
                cur_state["last_power_w"],
                new_power,
                cur_soc,
                remaining,
            )
        else:
            _LOGGER.debug(
                "Smart charge: holding at %dW (SoC=%.1f%%, remaining=%.2fh)",
                new_power,
                cur_soc,
                remaining,
            )

        reachable = call_algo(
            _LOGGER,
            is_charge_target_reachable,
            "post_adjust",
            current_soc=cur_soc,
            target_soc=cur_state["target_soc"],
            battery_capacity_kwh=cur_state["battery_capacity_kwh"],
            remaining_hours=remaining,
            max_power_w=effective_max,
            net_consumption_kw=net_consumption,
            headroom=headroom,
            taper_profile=taper,
            bms_temp_c=bms_temp,
        )
        if cur_state.get("full_power"):
            # D-069: a forced charge already runs at maximum power for the
            # whole window, so "can't reach target" tells the user nothing
            # they can act on (issue #32).  Paced sessions only (C-022).
            reachable = True
        if not reachable and not cur_state.get("unreachable_issued"):
            _LOGGER.warning(
                "Smart charge: target %d%% unreachable (SoC=%.1f%%, remaining=%.2fh)",
                cur_state["target_soc"],
                cur_soc,
                remaining,
            )
            _create_unreachable_issue(
                hass,
                domain,
                current_soc=cur_soc,
                target_soc=cur_state["target_soc"],
                remaining_hours=remaining,
                max_power_w=effective_max,
            )
            cur_state["unreachable_issued"] = True
        elif reachable and cur_state.get("unreachable_issued"):
            _clear_unreachable_issue(hass, domain)
            cur_state["unreachable_issued"] = False

        cur_state["last_power_w"] = new_power
        emit_schedule_write(
            _LOGGER,
            WorkMode.FORCE_CHARGE,
            power_w=new_power,
            fd_soc=100,
            call_site="charge_adjust",
        )
        try:
            await adapter.apply_mode(hass, WorkMode.FORCE_CHARGE, new_power, fd_soc=100)
        except WriteBudgetExhaustedError:
            cur_state["last_power_w"] = previous_power
            raise

        # Re-check state after await
        if not _is_my_session():
            return
        await save_session(
            _get_store(hass, domain),
            "smart_charge",
            session_data_from_charge_state(cur_state),
        )

    unsubs: list[Callable[[], None]] = [
        async_track_point_in_time(hass, _on_charge_timer_expire, end_utc),
        async_track_time_interval(
            hass,
            _adjust_charge_power,
            datetime.timedelta(seconds=SMART_CHARGE_ADJUST_SECONDS),
        ),
    ]
    dd.smart_charge_unsubs = unsubs
    return _adjust_charge_power


def setup_smart_discharge_listeners(
    hass: HomeAssistant,
    domain: str,
    adapter: InverterAdapter,
) -> Any:
    """Register HA listeners for an active smart discharge session.

    Reads all parameters from the ``smart_discharge_state`` attribute of domain data.
    """
    from .types import WorkMode

    _clear_session_issue(hass, domain)
    dd = get_domain_data(hass, domain)
    state = dd.smart_discharge_state
    if state is None:
        raise RuntimeError("smart_discharge_state must be set before calling listeners")
    end: datetime.datetime = state["end"]
    end_utc = dt_util.as_utc(end)
    my_session_id: str = state["session_id"]

    async def _restore_export_limit() -> None:
        """Restore the export-limit actuator to the configured hardware max.

        Called on every session exit path (timer expire, abort, SoC
        threshold reached, feed-in limit hit, SoC unavailable, early
        stop).  No-ops when the actuator is unconfigured.  Session
        boundary cleanliness (C-025).
        """
        if not _has_export_limit_entity(hass, domain):
            return
        try:
            await adapter.set_export_limit_w(hass, _get_grid_export_limit(hass, domain))
        except Exception:
            _LOGGER.warning(
                "Smart discharge: export-limit restore failed: %s",
                _exc_summary(),
            )

    async def _remove_discharge_override() -> None:
        emit_schedule_write(
            _LOGGER, WorkMode.FORCE_DISCHARGE, call_site="remove_discharge_override"
        )
        try:
            await adapter.remove_override(hass, WorkMode.FORCE_DISCHARGE)
        except Exception:
            _LOGGER.warning(
                "Smart discharge: override removal failed, scheduling retry: %s",
                _exc_summary(),
            )
            get_domain_data(hass, domain).pending_override_cleanup = {
                "mode": WorkMode.FORCE_DISCHARGE.value,
            }
        # Always revert the export-limit actuator to its configured max
        # (C-025: session boundary cleanliness).  Runs even if the
        # override removal failed — the hardware cap must not be left
        # at a modulated value for the next session.
        await _restore_export_limit()

    def _is_my_session() -> bool:
        cur = get_domain_data(hass, domain).smart_discharge_state
        return cur is not None and cur.get("session_id") == my_session_id

    def _log_session_end(reason: str) -> None:
        cur = get_domain_data(hass, domain).smart_discharge_state
        feedin_str = ""
        if cur is not None:
            feedin_start = cur.get("feedin_start_kwh")
            if feedin_start is not None:
                feedin_now = _get_feedin_energy_kwh(hass, domain)
                if feedin_now is not None:
                    total = feedin_now - feedin_start
                    feedin_str = f", fed in {total:.2f} kWh"
        _LOGGER.info("Smart discharge: %s%s", reason, feedin_str)
        emit_event(
            _LOGGER,
            SESSION_TRANSITION,
            session_type="discharge",
            state="ended",
            reason=reason,
        )

    async def _on_timer_expire(_now: datetime.datetime) -> None:
        if not _is_my_session():
            return
        cur = get_domain_data(hass, domain).smart_discharge_state
        was_active = cur is not None and cur.get("discharging_started", True)
        _log_session_end("window ended, removing override")
        ws_stop = cancel_smart_discharge(hass, domain)
        if was_active:
            await _remove_discharge_override()
        if ws_stop is not None:
            await ws_stop

    async def _abort_discharge() -> None:
        discharging_started = (
            get_domain_data(hass, domain).smart_discharge_state or {}
        ).get("discharging_started", False)
        if _is_my_session():
            ws_stop = cancel_smart_discharge(hass, domain)
            if discharging_started:
                await _remove_discharge_override()
            if ws_stop is not None:
                await ws_stop

    async def _check_discharge_soc(_now: datetime.datetime) -> None:
        cur_state = get_domain_data(hass, domain).smart_discharge_state
        if cur_state is None or cur_state.get("session_id") != my_session_id:
            return

        await _with_circuit_breaker(
            cur_state,
            "discharge",
            _check_discharge_soc_inner,
            _abort_discharge,
            hass,
            domain,
        )

    async def _start_deferred_discharge(
        cur_state: dict[str, Any],
    ) -> bool:
        """Try to start deferred discharge. Returns True if caller should return."""
        soc_value = _get_current_soc(hass, domain)
        if soc_value is None or soc_value <= cur_state["min_soc"]:
            return False

        now_dt = dt_util.now()
        taper = _get_taper_profile(hass, domain)
        bms_temp = _get_bms_temperature(hass, domain)
        peak = cur_state.get("consumption_peak_kw", 0.0)
        deferred = call_algo(
            _LOGGER,
            calculate_discharge_deferred_start,
            "pre_start",
            current_soc=soc_value,
            min_soc=cur_state["min_soc"],
            battery_capacity_kwh=cur_state["battery_capacity_kwh"],
            max_power_w=cur_state["max_power_w"],
            end=cur_state["end"],
            net_consumption_kw=_get_net_consumption(hass, domain),
            start=cur_state.get("start"),
            headroom=_get_smart_headroom(hass, domain),
            taper_profile=taper,
            feedin_energy_limit_kwh=cur_state.get("feedin_energy_limit_kwh"),
            consumption_peak_kw=peak,
            bms_temp_c=bms_temp,
            grid_export_limit_w=_get_grid_export_limit(hass, domain),
        )
        if now_dt < deferred:
            _LOGGER.debug(
                "Smart discharge: deferring until ~%02d:%02d (SoC=%.1f%%, peak=%.2fkW)",
                deferred.hour,
                deferred.minute,
                soc_value,
                peak,
            )
            return True

        if not _may_write(adapter, cur_state, WRITE_RESERVE_TEARDOWN):
            return True

        remaining_h = (cur_state["end"] - now_dt).total_seconds() / 3600.0
        use_export_actuator = _has_export_limit_entity(hass, domain)
        if use_export_actuator:
            # Hardware-actuator path (D-047): fdPwr stays pinned at the HW
            # max so the cloud schedule never restricts discharge; feed-in
            # is modulated later via adapter.set_export_limit_w.  Gated on
            # actuator *presence*, not on the configured export-limit value
            # — a configured limit without an actuator entity cannot
            # modulate feed-in, so it must fall through to software pacing
            # (C-037 / C-001).
            new_power = cur_state["max_power_w"]
        else:
            new_power = call_algo(
                _LOGGER,
                calculate_discharge_power,
                "deferred_start",
                current_soc=soc_value,
                min_soc=cur_state["min_soc"],
                battery_capacity_kwh=cur_state["battery_capacity_kwh"],
                remaining_hours=remaining_h,
                max_power_w=cur_state["max_power_w"],
                net_consumption_kw=_get_net_consumption(hass, domain),
                headroom=_get_smart_headroom(hass, domain),
                consumption_peak_kw=peak,
            )
        emit_schedule_write(
            _LOGGER,
            WorkMode.FORCE_DISCHARGE,
            power_w=new_power,
            fd_soc=cur_state.get("min_soc", 11),
            call_site="discharge_deferred_start",
        )
        await adapter.apply_mode(
            hass,
            WorkMode.FORCE_DISCHARGE,
            new_power,
            fd_soc=cur_state.get("min_soc", 11),
        )
        if use_export_actuator:
            # Start at the configured hardware max; taper on subsequent
            # ticks via _apply_discharge_power.
            hw_max = _get_grid_export_limit(hass, domain)
            await adapter.set_export_limit_w(hass, hw_max)
            cur_state["last_export_limit_written_w"] = hw_max
        if not _is_my_session():
            return True
        _ds = get_domain_data(hass, domain).smart_discharge_state
        if _ds is None:
            return True
        cur_state = _ds
        cur_state["last_power_w"] = new_power
        cur_state["target_power_w"] = new_power
        cur_state["discharging_started"] = True
        cur_state["discharging_started_at"] = now_dt
        cur_state["start_soc"] = soc_value
        _LOGGER.info(
            "Smart discharge: deferred discharge started (SoC=%.1f%%, power=%dW)",
            soc_value,
            new_power,
        )
        emit_event(
            _LOGGER,
            SESSION_TRANSITION,
            session_type="discharge",
            state="started",
            reason="deferred_end",
        )
        # See the matching call in the charge listener (above) for
        # the contract.  Symmetric for parity — discharge today has
        # multiple paths to wake brand-side machinery (per-tick
        # wrapper plus WS-message-arrival), but the Protocol hook is
        # the documented event-driven channel and brand layers should
        # be able to rely on it for any future brand-specific work
        # tied to the transition.  C-020 / C-039.
        try:
            adapter.on_session_started(session_type="discharge")
        except Exception:
            _LOGGER.warning(
                "Smart discharge: adapter.on_session_started raised: %s",
                _exc_summary(),
            )
        await save_session(
            _get_store(hass, domain),
            "smart_discharge",
            session_data_from_discharge_state(cur_state),
        )
        return True

    async def _check_feedin_limit(
        cur_state: dict[str, Any],
    ) -> tuple[bool, float | None]:
        """Check feed-in energy limit. Returns (should_return, feedin_remaining)."""
        feedin_limit = cur_state.get("feedin_energy_limit_kwh")
        if feedin_limit is None:
            return False, None

        feedin_now = _get_feedin_energy_kwh(hass, domain)
        if feedin_now is None:
            return False, None

        feedin_start = cur_state.get("feedin_start_kwh")
        if feedin_start is None:
            _LOGGER.debug(
                "Smart discharge: feed-in baseline captured at %.2f kWh",
                feedin_now,
            )
            cur_state["feedin_start_kwh"] = feedin_now
            hass.async_create_task(
                save_session(
                    _get_store(hass, domain),
                    "smart_discharge",
                    session_data_from_discharge_state(cur_state),
                ),
                name=f"{domain}_save_discharge_session",
            )
            return False, feedin_limit

        if feedin_now < feedin_start:
            # The inverter's lifetime counter started again (replacement or
            # firmware reset).  Keep what was exported up to the last reading
            # instead of booking a negative amount.
            feedin_last = cur_state.get("feedin_prev_kwh", feedin_start)
            _LOGGER.warning(
                "Smart discharge: feed-in counter went back from %.2f to %.2f "
                "kWh; continuing from there",
                feedin_last,
                feedin_now,
            )
            feedin_start = feedin_now - (feedin_last - feedin_start)
            cur_state["feedin_start_kwh"] = feedin_start
            cur_state["feedin_prev_kwh"] = feedin_now

        exported = feedin_now - feedin_start
        if exported >= feedin_limit:
            if _is_my_session():
                _log_session_end(
                    f"feed-in energy {exported:.2f} kWh "
                    f"reached limit {feedin_limit:.2f} kWh, "
                    "removing override"
                )
                ws_stop = cancel_smart_discharge(hass, domain)
                await _remove_discharge_override()
                if ws_stop is not None:
                    await ws_stop
            return True, None

        remaining_kwh = feedin_limit - exported
        _maybe_schedule_feedin_stop(cur_state, feedin_now, remaining_kwh, exported)
        return False, remaining_kwh

    def _maybe_schedule_feedin_stop(
        cur_state: dict[str, Any],
        feedin_now: float,
        remaining_kwh: float,
        exported: float,
    ) -> None:
        """Schedule an early stop if feed-in will reach limit within one poll."""
        poll_seconds = _get_polling_interval_seconds(hass, domain)
        poll_hours = poll_seconds / 3600

        feedin_prev: float | None = cur_state.get("feedin_prev_kwh")
        has_observed = feedin_prev is not None and feedin_now != feedin_prev
        observed_rate_kw = 0.0
        if has_observed and feedin_prev is not None:
            observed_rate_kw = (feedin_now - feedin_prev) / poll_hours
        cur_state["feedin_prev_kwh"] = feedin_now

        if not (
            has_observed
            and observed_rate_kw > 0
            and remaining_kwh <= observed_rate_kw * poll_hours
            and not cur_state.get("feedin_stop_scheduled")
        ):
            return

        seconds_to_target = remaining_kwh / observed_rate_kw * 3600
        stop_at = dt_util.utcnow() + datetime.timedelta(seconds=seconds_to_target)
        _LOGGER.info(
            "Smart discharge: scheduling stop in %.0fs "
            "(remaining=%.2f kWh, exported=%.2f kWh, observed=%.1fkW)",
            seconds_to_target,
            remaining_kwh,
            exported,
            observed_rate_kw,
        )

        async def _early_stop(_now: datetime.datetime) -> None:
            if not _is_my_session():
                return
            _log_session_end("early stop triggered (feed-in target ~reached)")
            ws_stop = cancel_smart_discharge(hass, domain)
            await _remove_discharge_override()
            if ws_stop is not None:
                await ws_stop

        unsub = async_track_point_in_time(hass, _early_stop, stop_at)
        get_domain_data(hass, domain).smart_discharge_unsubs.append(unsub)
        cur_state["feedin_stop_scheduled"] = True

    async def _handle_soc_unavailable(cur_state: dict[str, Any]) -> bool:
        """Abort after too many SoC-unavailable checks. Returns True to stop."""
        cur_state["soc_unavailable_count"] = (
            cur_state.get("soc_unavailable_count", 0) + 1
        )
        if cur_state["soc_unavailable_count"] < MAX_SOC_UNAVAILABLE_COUNT:
            _LOGGER.debug("Smart discharge: SoC unavailable, skipping adjustment")
            return True
        _LOGGER.warning(
            "Smart discharge: SoC unavailable for %d checks, aborting",
            cur_state["soc_unavailable_count"],
        )
        _record_error(
            hass,
            domain,
            "Discharge aborted: SoC unavailable",
            session_type="discharge",
        )
        discharging_started = cur_state.get("discharging_started", False)
        if _is_my_session():
            ws_stop = cancel_smart_discharge(hass, domain)
            if discharging_started:
                await _remove_discharge_override()
            if ws_stop is not None:
                await ws_stop
        return True

    async def _handle_suspend_resume(
        cur_state: dict[str, Any],
        soc_value: float,
        remaining_h: float,
        net_consumption: float,
        headroom: float,
        peak: float,
    ) -> tuple[bool, bool]:
        """Handle suspend/resume logic. Returns (was_suspended, should_return)."""
        should_suspend_now = remaining_h > 0 and call_algo(
            _LOGGER,
            should_suspend_discharge,
            "adjust",
            current_soc=soc_value,
            min_soc=cur_state["min_soc"],
            battery_capacity_kwh=cur_state["battery_capacity_kwh"],
            remaining_hours=remaining_h,
            net_consumption_kw=net_consumption,
            headroom=headroom,
            consumption_peak_kw=peak,
        )
        was_suspended = cur_state.get("suspended", False)

        if should_suspend_now and not was_suspended:
            _LOGGER.info(
                "Smart discharge: suspending — house consumption "
                "(%.2f kW, peak %.2f kW) would breach min SoC %d%% "
                "(SoC=%.1f%%, remaining=%.2fh)",
                net_consumption,
                peak,
                cur_state["min_soc"],
                soc_value,
                remaining_h,
            )
            cur_state["suspended"] = True
            await _remove_discharge_override()
            if not _is_my_session():
                return was_suspended, True
            _ds = get_domain_data(hass, domain).smart_discharge_state
            if _ds is None:
                return was_suspended, True
            await save_session(
                _get_store(hass, domain),
                "smart_discharge",
                session_data_from_discharge_state(_ds),
            )
        elif was_suspended and not should_suspend_now:
            _LOGGER.info(
                "Smart discharge: resuming — conditions improved "
                "(consumption=%.2f kW, SoC=%.1f%%, remaining=%.2fh)",
                net_consumption,
                soc_value,
                remaining_h,
            )
            cur_state["suspended"] = False

        if cur_state.get("suspended"):
            return was_suspended, True
        return was_suspended, False

    async def _apply_discharge_power(
        cur_state: dict[str, Any],
        soc_value: float,
        remaining_h: float,
        net_consumption: float,
        headroom: float,
        peak: float,
        feedin_remaining: float | None,
        was_suspended: bool,
    ) -> None:
        """Calculate and apply discharge power."""
        use_export_actuator = _has_export_limit_entity(hass, domain)
        if use_export_actuator:
            # Hardware-actuator path: fdPwr stays pinned at the inverter
            # max, and the paced target drives the export-limit entity.
            # The algorithm still computes the paced feed-in target, then
            # clamp_export_limit_w enforces [peak × 1.5, grid_export_limit].
            paced = calculate_discharge_power(
                soc_value,
                cur_state["min_soc"],
                cur_state["battery_capacity_kwh"],
                remaining_h,
                cur_state["max_power_w"],
                net_consumption_kw=net_consumption,
                headroom=headroom,
                feedin_remaining_kwh=feedin_remaining,
                consumption_peak_kw=peak,
            )
            clamped = clamp_export_limit_w(
                paced,
                _get_grid_export_limit(hass, domain),
                peak,
            )
            export_min_change = int(
                cur_state.get(
                    "export_limit_min_change_w", DEFAULT_EXPORT_LIMIT_MIN_CHANGE
                )
            )
            last_written = cur_state.get("last_export_limit_written_w")
            should_write = (
                last_written is None
                or abs(clamped - int(last_written)) >= export_min_change
                or (was_suspended and not cur_state.get("suspended"))
            )
            if should_write:
                await adapter.set_export_limit_w(hass, clamped)
                cur_state["last_export_limit_written_w"] = clamped
                _LOGGER.info(
                    "Smart discharge: export limit %dW -> %dW (paced=%dW, peak=%.2fkW)",
                    int(last_written) if last_written is not None else -1,
                    clamped,
                    paced,
                    peak,
                )
            else:
                _LOGGER.debug(
                    "Smart discharge: export limit delta %dW -> %dW below "
                    "threshold %dW, skipping",
                    int(last_written) if last_written is not None else -1,
                    clamped,
                    export_min_change,
                )
            # fdPwr stays at the HW max; keep last_power_w in sync so the
            # sensor attribute reflects the modulated target.
            cur_state["target_power_w"] = clamped
            cur_state["last_power_w"] = cur_state["max_power_w"]
            if not _is_my_session():
                return
            _ds = get_domain_data(hass, domain).smart_discharge_state
            assert _ds is not None
            if should_write:
                await save_session(
                    _get_store(hass, domain),
                    "smart_discharge",
                    session_data_from_discharge_state(_ds),
                )
            return

        # No export-limit actuator entity: pace via fdPwr in software.
        # The export limit (if any configured) is a cloud-side cap with no
        # actuator to modulate feed-in, so it must not pin fdPwr at max —
        # doing so bypasses calculate_discharge_power and drains the battery
        # to min SoC far ahead of the window, causing grid import once the
        # forced-discharge override is removed (C-037 / C-001 / P-001).
        new_power = call_algo(
            _LOGGER,
            calculate_discharge_power,
            "adjust",
            current_soc=soc_value,
            min_soc=cur_state["min_soc"],
            battery_capacity_kwh=cur_state["battery_capacity_kwh"],
            remaining_hours=remaining_h,
            max_power_w=cur_state["max_power_w"],
            net_consumption_kw=net_consumption,
            headroom=headroom,
            feedin_remaining_kwh=feedin_remaining,
            consumption_peak_kw=peak,
        )
        min_change = cur_state.get("min_power_change", DEFAULT_MIN_POWER_CHANGE)
        cur_state["target_power_w"] = new_power

        feedin_self_use = (
            feedin_remaining is not None
            and new_power < min_change
            and cur_state["last_power_w"] != 0
        )
        if feedin_self_use:
            _LOGGER.info(
                "Smart discharge: target %dW below threshold "
                "%dW, switching to self-use",
                new_power,
                min_change,
            )
            previous_power = cur_state["last_power_w"]
            cur_state["last_power_w"] = 0
            emit_schedule_write(
                _LOGGER,
                WorkMode.SELF_USE,
                power_w=0,
                fd_soc=cur_state.get("min_soc", 11),
                call_site="discharge_feedin_self_use",
            )
            try:
                await adapter.apply_mode(
                    hass, WorkMode.SELF_USE, 0, fd_soc=cur_state.get("min_soc", 11)
                )
            except WriteBudgetExhaustedError:
                cur_state["last_power_w"] = previous_power
                raise
            if not _is_my_session():
                return
            _ds = get_domain_data(hass, domain).smart_discharge_state
            if _ds is None:
                return
            await save_session(
                _get_store(hass, domain),
                "smart_discharge",
                session_data_from_discharge_state(_ds),
            )
            return

        power_delta = abs(new_power - cur_state.get("last_power_w", 0))
        should_update = (
            power_delta >= min_change or new_power == cur_state["max_power_w"]
        )
        resuming = was_suspended and not cur_state.get("suspended")
        if resuming:
            should_update = True

        previous_power = cur_state.get("last_power_w", 0)
        if should_update and (resuming or new_power != previous_power):
            # Below the C-001 floor the house may be importing already.
            below_floor = previous_power < safety_floor_w(peak)
            reserve = WRITE_RESERVE_TEARDOWN if below_floor else WRITE_RESERVE
            if not _may_write(adapter, cur_state, reserve):
                if resuming:
                    cur_state["suspended"] = True
                    return
                should_update = False

        if should_update and new_power != cur_state.get("last_power_w", 0):
            _LOGGER.info(
                "Smart discharge: adjusting power %dW -> %dW "
                "(SoC=%.1f%%, remaining=%.2fh)",
                cur_state["last_power_w"],
                new_power,
                soc_value,
                remaining_h,
            )
            cur_state["last_power_w"] = new_power
        elif not should_update and new_power != cur_state.get("last_power_w", 0):
            _LOGGER.debug(
                "Smart discharge: power change %dW -> %dW "
                "below threshold %dW, skipping",
                cur_state["last_power_w"],
                new_power,
                min_change,
            )
        else:
            _LOGGER.debug(
                "Smart discharge: holding at %dW (SoC=%.1f%%, remaining=%.2fh)",
                new_power,
                soc_value,
                remaining_h,
            )

        emit_schedule_write(
            _LOGGER,
            WorkMode.FORCE_DISCHARGE,
            power_w=cur_state["last_power_w"],
            fd_soc=cur_state.get("min_soc", 11),
            call_site="discharge_adjust",
        )
        try:
            await adapter.apply_mode(
                hass,
                WorkMode.FORCE_DISCHARGE,
                cur_state["last_power_w"],
                fd_soc=cur_state.get("min_soc", 11),
            )
        except WriteBudgetExhaustedError:
            cur_state["last_power_w"] = previous_power
            if resuming:
                cur_state["suspended"] = True
            raise
        if not _is_my_session():
            return
        _ds = get_domain_data(hass, domain).smart_discharge_state
        if _ds is None:
            return
        if should_update:
            await save_session(
                _get_store(hass, domain),
                "smart_discharge",
                session_data_from_discharge_state(_ds),
            )

    async def _check_soc_threshold(
        cur_state: dict[str, Any],
        soc_value: float,
    ) -> None:
        """End session when SoC confirmed at/below min_soc.

        Two distinct actions happen here, with different timing rules:

        * **Override removal (G1 / C-002 / P-001).**  The moment SoC reaches
          ``min_soc`` the ForceDischarge override must come off so the
          inverter reverts to self-use.  On the cloud path the active
          ForceDischarge group carries ``fdSoc = min_soc``; in ForceDischarge
          mode the inverter stops following load at ``fdSoc`` and supplies
          house load from the GRID until the override is removed.  Leaving the
          override in place even for one extra tick opens a P-001 import
          window.  This removal is **capacity-independent** — it needs only
          ``soc <= min_soc`` — so it protects the capacity-UNKNOWN /
          pacing-disabled path, where ``_handle_suspend_resume`` (G1/G2) is
          skipped and this is the *only* protection.  (On the
          capacity-known path G1/G2 already removed the override above
          ``min_soc``; a second removal here is idempotent.)
        * **Session teardown.**  Cancelling listeners and ending the session
          keeps the 2-consecutive-tick anti-flap confirmation (G1 contract
          §G1): a transient single-sample dip must not terminate a multi-hour
          session.  Reverting to self-use early is harmless on a transient dip
          (self-use serves load from the battery and the next tick resumes if
          SoC recovers), so the anti-flap rule applies to teardown only — not
          to the safety-critical override removal.
        """
        if soc_value <= cur_state["min_soc"]:
            cur_state["soc_below_min_count"] = (
                cur_state.get("soc_below_min_count", 0) + 1
            )
            # Capacity-independent P-001 protection: revert to self-use the
            # instant SoC reaches min_soc, before the 2-tick teardown
            # confirmation.  Otherwise the inverter sits at the fdSoc floor
            # importing house load for ~1 tick.  Idempotent if G1/G2 already
            # removed the override above min_soc.
            if not cur_state.get("override_removed_at_floor"):
                cur_state["override_removed_at_floor"] = True
                if _is_my_session():
                    _LOGGER.info(
                        "Smart discharge: SoC %.1f%% reached threshold %d%%, "
                        "reverting to self-use (no fdSoc-floor import); "
                        "ending session after confirmation",
                        soc_value,
                        cur_state["min_soc"],
                    )
                    await _remove_discharge_override()
            if cur_state["soc_below_min_count"] < 2:
                _LOGGER.debug(
                    "Smart discharge: SoC %.1f%% <= threshold %d%% "
                    "(count=%d, waiting for confirmation)",
                    soc_value,
                    cur_state["min_soc"],
                    cur_state["soc_below_min_count"],
                )
                return
            if _is_my_session():
                _log_session_end(
                    f"SoC {soc_value:.1f}% confirmed at/below "
                    f"threshold {cur_state['min_soc']}%, removing override"
                )
                ws_stop = cancel_smart_discharge(hass, domain)
                await _remove_discharge_override()
                if ws_stop is not None:
                    await ws_stop
        else:
            # SoC recovered above min_soc — clear the anti-flap counter and
            # re-arm the at-floor override-removal latch so a subsequent dip
            # triggers prompt self-use revert again.
            cur_state["soc_below_min_count"] = 0
            cur_state["override_removed_at_floor"] = False

    async def _check_discharge_soc_inner(
        cur_state: dict[str, Any],
    ) -> None:
        _emit_tick_snapshot(hass, domain, "discharge_tick")
        # Update peak consumption tracker
        current_consumption = max(0.0, _get_net_consumption(hass, domain))
        old_peak = cur_state.get("consumption_peak_kw", 0.0)
        cur_state["consumption_peak_kw"] = max(
            current_consumption, old_peak * PEAK_DECAY_PER_TICK
        )

        # Deferred self-use phase
        if not cur_state.get(
            "discharging_started", True
        ) and await _start_deferred_discharge(cur_state):
            return

        # Feed-in energy limit
        should_return, feedin_remaining = await _check_feedin_limit(cur_state)
        if should_return:
            return

        # SoC availability
        soc_value = _get_current_soc(hass, domain)
        if soc_value is None:
            await _handle_soc_unavailable(cur_state)
            return
        cur_state["soc_unavailable_count"] = 0

        # Taper observation
        taper = _get_taper_profile(hass, domain)
        if not cur_state.get("suspended", False):
            _record_taper_observation(
                hass,
                domain,
                taper,
                cur_state,
                soc_value,
                "batDischargePower",
                "record_discharge",
                request_w=_discharge_taper_request_w(hass, domain, cur_state),
                save_every=5,
                interval_seconds=SMART_DISCHARGE_CHECK_SECONDS,
            )

        # Power pacing
        if cur_state.get("pacing_enabled") and soc_value > cur_state["min_soc"]:
            now_dt = dt_util.now()
            remaining_h = (cur_state["end"] - now_dt).total_seconds() / 3600.0
            net_consumption = _get_net_consumption(hass, domain)
            headroom = _get_smart_headroom(hass, domain)
            peak = cur_state.get("consumption_peak_kw", 0.0)

            was_suspended, should_stop = await _handle_suspend_resume(
                cur_state,
                soc_value,
                remaining_h,
                net_consumption,
                headroom,
                peak,
            )
            if should_stop:
                return
            if remaining_h > 0:
                await _apply_discharge_power(
                    cur_state,
                    soc_value,
                    remaining_h,
                    net_consumption,
                    headroom,
                    peak,
                    feedin_remaining,
                    was_suspended,
                )

        # SoC threshold check
        await _check_soc_threshold(cur_state, soc_value)

    unsubs: list[Callable[[], None]] = [
        async_track_time_interval(
            hass,
            _check_discharge_soc,
            datetime.timedelta(seconds=SMART_DISCHARGE_CHECK_SECONDS),
        ),
        async_track_point_in_time(hass, _on_timer_expire, end_utc),
    ]
    dd.smart_discharge_unsubs = unsubs

    # Seed the hardware export-limit actuator to the configured HW max
    # at session start.  The listener tapers it on subsequent ticks.
    # No-op when no export-limit entity is configured.  We do this via
    # the adapter so the actuator layer is unified across cloud/entity
    # back-ends and so spy adapters observe the write in tests.
    if (
        state.get("discharging_started", False)
        and _has_export_limit_entity(hass, domain)
        and state.get("last_export_limit_written_w") is None
    ):
        hw_max = _get_grid_export_limit(hass, domain)

        async def _seed_export_limit() -> None:
            try:
                await adapter.set_export_limit_w(hass, hw_max)
                if _is_my_session():
                    ds = get_domain_data(hass, domain).smart_discharge_state
                    if ds is not None:
                        ds["last_export_limit_written_w"] = hw_max
            except Exception:
                _LOGGER.warning(
                    "Smart discharge: export-limit seed failed: %s",
                    _exc_summary(),
                )

        hass.async_create_task(_seed_export_limit())
    return _check_discharge_soc
