"""Control through a foxess-local gateway (D-075).

:class:`LocalScheduleBackend` stands where the cloud ``Inverter`` stands for
a cloud entry: it holds the :class:`ScheduleLedger`, reads the schedule and
changes it. It differs in how a change is made. The cloud path merges a list
of groups and posts it; here every change is a function of the table the
inverter holds *now*, written on condition that it still holds it
(``revision``). So a group that is not ours is never undone by an old copy,
and is sent back exactly as it was read.

Its methods are coroutines on Home Assistant's loop. The ``Inverter``-shaped
ones (``get_schedule``, ``remove_mode``, …) are for callers that run in the
executor, as they do for the cloud.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import re
import threading
from typing import TYPE_CHECKING, Any, TypeAlias, TypeVar

from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN
from .foxess import WorkMode
from .foxess.local_client import (
    GatewayBudgetError,
    GatewayCommandError,
    GatewayRefusedError,
    GatewayTransientError,
    LocalGatewayError,
    ScheduleChangedError,
    supports_control,
)
from .foxess.local_schedule import (
    ScheduleMappingError,
    groups_from_gateway,
    groups_to_gateway,
)
from .foxess.schedule_ledger import ScheduleLedger, group_key
from .foxess_adapter import (
    _check_schedule_safe,
    _groups_overlap,
    schedule_conflict_error,
)
from .smart_battery.adapter import WriteBudget
from .smart_battery.logging import attach_diagnostic_context

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.storage import Store

    from .foxess import Inverter
    from .foxess.local_client import FoxESSLocalClient

    Groups = list[dict[str, Any]]

    # What a schedule can be changed through.
    ControlBackend: TypeAlias = "Inverter" | "LocalScheduleBackend"

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")

# How often a change is rebuilt when somebody else changes the table first.
_ATTEMPTS = 3

# The most the gateway accepts on any model.
_GATEWAY_MAX_POWER_W = 10500

# Longest a caller in the executor waits: every attempt timing out.
_SYNC_TIMEOUT_S = 180

_REFUSED_ISSUE = "local_control_refused"
_GROUP_LEFT_ISSUE = "local_group_left"

# Gateway refusal -> the repair that says what to do about it.
_REFUSAL_REPAIRS = {
    "gateway_too_old": "local_gateway_too_old",
    "write_unsupported": "local_write_unsupported",
    "write_unverified": "local_write_unverified",
    "checks_failing": "local_checks_failing",
    "insufficient_role": "local_token_role",
    "unauthorized": "local_token_role",
}


def estimate_max_power_w(model: str) -> int:
    """The power a model name suggests, for one the gateway has no value for.

    ``H1-5.0`` is rated 5 kW. The FoxESS cloud allows about 5 % above the
    rating; the gateway's own ceiling caps it.
    """
    match = re.search(r"\d+-(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)", model)
    rating = float(match.group(1) or match.group(2)) if match else 0.0
    return min(_GATEWAY_MAX_POWER_W, round(rating * 1050)) or _GATEWAY_MAX_POWER_W


def _minutes(group: dict[str, Any]) -> tuple[int, int]:
    return (
        group["startHour"] * 60 + group["startMinute"],
        group["endHour"] * 60 + group["endMinute"],
    )


def _is_background(group: dict[str, Any]) -> bool:
    """Whether the group is what runs outside every other window: Self Use,
    or the all-day group (the FoxESS app's "remaining time" mode)."""
    return group["workMode"] == WorkMode.SELF_USE.value or _minutes(group) == (
        0,
        23 * 60 + 59,
    )


def _can_run_inside(outer: dict[str, Any], inner: dict[str, Any]) -> bool:
    outer_start, outer_end = _minutes(outer)
    start, end = _minutes(inner)
    return _is_background(outer) and outer_start <= start and end <= outer_end


def _find(groups: Groups, wanted: dict[str, Any]) -> dict[str, Any] | None:
    """*wanted* in a table; the mapper may have moved an end by a minute."""
    start, end = _minutes(wanted)
    for group in groups:
        g_start, g_end = _minutes(group)
        if (
            group["workMode"] == wanted["workMode"]
            and abs(g_start - start) <= 1
            and abs(g_end - end) <= 1
        ):
            return group
    return None


class LocalScheduleBackend:
    """The inverter's schedule, through its foxess-local gateway."""

    # The gateway serves the master switch on every model it can write.
    scheduler_set_unavailable = False

    def __init__(
        self, hass: HomeAssistant, client: FoxESSLocalClient, serial: str
    ) -> None:
        self._hass = hass
        self._client = client
        self.sn = serial
        self.ledger = ScheduleLedger()
        self.last_write_failure: dict[str, Any] | None = None
        self.last_write_ok_at: str | None = None
        self._groups_at: str | None = None
        self._lock = asyncio.Lock()
        self._supported = False
        self._identity: dict[str, Any] = {}
        self._groups: Groups = []
        self._budget: WriteBudget | None = None

    # -- What the gateway last said -----------------------------------------

    def observe_state(self, state: dict[str, Any]) -> None:
        """Learn from a full state: every ``/state`` read and config event."""
        self._identity = state.get("identity") or {}
        schedule = state.get("schedule")
        if schedule and "revision" in schedule:
            self._hold(schedule)
        budget = (state.get("write_budget") or {}).get("schedule")
        if budget is None:
            self._budget = None
            return
        free_at = budget.get("next_free_at")
        self._budget = WriteBudget(
            remaining=int(budget["remaining"]),
            next_free_at=datetime.datetime.fromisoformat(free_at) if free_at else None,
        )

    def _hold(self, schedule: dict[str, Any]) -> None:
        self._groups = groups_from_gateway(schedule)
        self._groups_at = datetime.datetime.now(datetime.UTC).isoformat(
            timespec="seconds"
        )

    def schedule_snapshot(self) -> tuple[Groups, str | None]:
        """The table the gateway last reported, and when, for diagnostics."""
        return self._groups, self._groups_at

    @property
    def device_type(self) -> str | None:
        return self._identity.get("model") or None

    @property
    def declared_max_power_w(self) -> int | None:
        """The gateway's confirmed maximum, or None for most models."""
        power = self._identity.get("schedule_power")
        return int(power["max_w"]) if power else None

    @property
    def max_power_w(self) -> int:
        return self.declared_max_power_w or estimate_max_power_w(self.device_type or "")

    def write_budget(self) -> WriteBudget | None:
        """Schedule writes left, or None when the gateway does not ration."""
        return self._budget

    def holds(self, group: dict[str, Any]) -> bool:
        """Whether the inverter had exactly this group when last seen."""
        found = _find(self._groups, group)
        return found is not None and (*_minutes(found), found["fdPwr"]) == (
            *_minutes(group),
            group["fdPwr"],
        )

    # -- Changes ------------------------------------------------------------

    async def async_get_schedule(self) -> dict[str, Any]:
        """The schedule in the cloud's shape."""
        held = await self._read()
        return {
            "enable": 1 if held["enabled"] else 0,
            "groups": groups_from_gateway(held),
        }

    async def async_check_control(self) -> None:
        """Raise if this gateway cannot be used for control at all."""
        if self._supported:
            return
        version = (await self._client.get_config()).get("version")
        if not supports_control(version):
            err = GatewayRefusedError(
                f"foxess-local {version} is too old for control; "
                "v0.12.0-rc.3 or later is needed",
                code="gateway_too_old",
            )
            self._report_refusal(err)
            raise err
        self._supported = True

    async def async_check_place(self, group: dict[str, Any], *, force: bool) -> None:
        """Raise what :meth:`async_place` would before writing anything."""
        await self.async_check_control()
        held = await self._read()
        groups_to_gateway(
            self._with_group(groups_from_gateway(held), group, force), held
        )

    async def async_place(
        self, group: dict[str, Any], *, force: bool
    ) -> dict[str, Any]:
        """Put *group* on the inverter in place of ours of the same mode.

        Returns the group as the inverter holds it: next to another window
        it may be a minute shorter than asked.
        """
        group = {**group, "fdPwr": min(int(group["fdPwr"]), self.max_power_w)}
        groups = await self._update(
            lambda existing: self._with_group(existing, group, force),
            enabled=True,
            own=group,
        )
        placed = _find(groups, group)
        if placed is None:
            raise LocalGatewayError("The gateway confirmed a table without our group")
        return placed

    async def async_remove(self, mode: WorkMode) -> bool:
        """Remove the groups of *mode* that we wrote.

        Everything else goes back untouched, unmanaged modes included, so
        unlike a cloud write this needs no C-018 refusal: an override can
        always come off. Returns whether a group of *mode* remains.
        """

        def without_ours(existing: Groups) -> Groups:
            return [
                g
                for g in existing
                if g["workMode"] != mode.value or not self.ledger.owns(g)
            ]

        groups = await self._update(without_ours)
        ir.async_delete_issue(self._hass, DOMAIN, _GROUP_LEFT_ISSUE)
        return any(g["workMode"] == mode.value for g in groups)

    async def async_clear(self, mode: str | None) -> None:
        """Remove every override (of *mode*), whoever made it, as asked."""

        def without_overrides(existing: Groups) -> Groups:
            _check_schedule_safe(existing, self._hass)
            return [
                g
                for g in existing
                if _is_background(g) or mode not in (None, g["workMode"])
            ]

        await self._update(without_overrides)
        if mode is None:
            await self._guard(self._client.put_work_mode(WorkMode.SELF_USE.value))

    async def async_set_scheduler_enabled(self, enable: bool) -> None:
        self.ledger.scheduler_turned_on = False
        await self._update(lambda existing: existing, enabled=enable)

    async def async_retry_cleanup(self) -> None:
        """Take off an override whose removal failed, unless it is wanted."""
        from ._helpers import _dd

        if DOMAIN not in self._hass.data:
            return
        dd = _dd(self._hass)
        pending = dd.pending_override_cleanup
        if pending is None:
            return
        mode = WorkMode(pending["mode"])
        charge, discharge = dd.smart_charge_state, dd.smart_discharge_state
        wanted = (
            mode is WorkMode.FORCE_CHARGE
            and charge is not None
            and charge.get("charging_started")
            and not charge.get("target_reached")
        ) or (
            mode is WorkMode.FORCE_DISCHARGE
            and discharge is not None
            and discharge.get("discharging_started")
            and not discharge.get("suspended")
            and not discharge.get("override_removed_at_floor")
        )
        if not wanted:
            try:
                await self.async_remove(mode)
            except LocalGatewayError as err:
                _LOGGER.debug("Removing the %s group failed again: %s", mode, err)
                self._report_group_left(mode)
                return
            _LOGGER.info("Removed the %s group left on the inverter", mode.value)
        dd.pending_override_cleanup = None

    # -- The Inverter's shape, for callers in the executor ------------------

    def get_schedule(self) -> dict[str, Any]:
        return self._run(self.async_get_schedule())

    def remove_mode(self, mode: WorkMode) -> bool:
        return self._run(self.async_remove(mode))

    def set_scheduler_enabled(self, enable: bool) -> None:
        self._run(self.async_set_scheduler_enabled(enable))

    def set_work_mode_direct(self, mode: str) -> None:
        self._run(self._guard(self._client.put_work_mode(mode)))

    def probe_scheduler_support(self) -> bool:
        return True

    def _run(self, coro: Coroutine[Any, Any, _T]) -> _T:
        if threading.get_ident() == self._hass.loop_thread_id:
            coro.close()
            raise RuntimeError("Blocking gateway call on the event loop")
        return asyncio.run_coroutine_threadsafe(coro, self._hass.loop).result(
            _SYNC_TIMEOUT_S
        )

    # -- Internals ----------------------------------------------------------

    def _with_group(
        self, existing: Groups, group: dict[str, Any], force: bool
    ) -> Groups:
        """*existing* with *group* in place of ours of the same mode."""
        _check_schedule_safe(existing, self._hass)
        kept: Groups = []
        for other in existing:
            if other["workMode"] == group["workMode"] and self.ledger.owns(other):
                continue
            if _groups_overlap(other, group) and not _can_run_inside(  # type: ignore[arg-type]
                other, group
            ):
                if force:
                    continue
                raise schedule_conflict_error(group["workMode"], other)
            kept.append(other)
        return [*kept, group]

    async def _read(self) -> dict[str, Any]:
        """The table the inverter holds, with the revision to change it by."""
        state = await self._client.get_state()
        self.observe_state(state)
        schedule: dict[str, Any] = state.get("schedule") or {}
        if "revision" not in schedule:
            raise GatewayTransientError(
                "The gateway has not read the inverter's schedule yet",
                code="schedule_unknown",
            )
        self.ledger.observe(self._groups)
        return schedule

    async def _update(
        self,
        change: Callable[[Groups], Groups],
        *,
        enabled: bool | None = None,
        own: dict[str, Any] | None = None,
    ) -> Groups:
        """Apply *change* to the table the inverter holds; return the result.

        Rebuilt from a fresh read when somebody else changed the table in
        between, or when the read-back did not arrive: the read then shows
        whether the write landed.
        """
        async with self._lock:
            await self.async_check_control()
            attempt = 0
            while True:
                attempt += 1
                held = await self._read()
                table = groups_to_gateway(change(groups_from_gateway(held)), held)
                on = self._switch(held, table, enabled)
                if on == held["enabled"] and (
                    [g for g in table if g["enabled"]]
                    == [g for g in held["groups"] if g["enabled"]]
                ):
                    return self._groups
                if own is not None:
                    # Before the write: one that times out may have landed.
                    # As the inverter will report it, which is how it is
                    # recognised again.
                    written = _find(groups_from_gateway({"groups": table}), own)
                    if written is not None:
                        self.ledger.claim(written)
                try:
                    answer = await self._guard(
                        self._client.put_schedule(
                            table, enabled=on, revision=held["revision"]
                        ),
                        table,
                    )
                except ScheduleChangedError:
                    if attempt == _ATTEMPTS:
                        raise
                    continue
                except GatewayCommandError as err:
                    if err.applied != "no":
                        self._spend()
                    if err.applied == "unknown" and attempt < _ATTEMPTS:
                        continue
                    if err.applied != "no" and own is not None:
                        self._queue_cleanup(own["workMode"])
                    raise
                self._spend()
                if not on:
                    self.ledger.scheduler_turned_on = False
                self._hold(answer)
                self.last_write_ok_at = self._groups_at
                self.ledger.observe(self._groups)
                return self._groups

    def _switch(
        self, held: dict[str, Any], table: Groups, enabled: bool | None
    ) -> bool:
        """The scheduler master switch to write along with *table*.

        A group of ours turns it on. When the last one goes, a scheduler
        that was off before goes off again: left on, it would run groups
        their owner had switched off.
        """
        if enabled is not None:
            if enabled and not held["enabled"]:
                self.ledger.scheduler_turned_on = True
            return enabled
        ours_left = any(
            self.ledger.owns(g) for g in groups_from_gateway({"groups": table})
        )
        if self.ledger.scheduler_turned_on and not ours_left:
            return False
        return bool(held["enabled"])

    def _spend(self) -> None:
        """Count a write until the next state says how many are left."""
        if self._budget is not None:
            self._budget = WriteBudget(
                remaining=max(self._budget.remaining - 1, 0),
                next_free_at=self._budget.next_free_at,
            )

    def _queue_cleanup(self, mode: str) -> None:
        """A write that half landed may have left our group behind."""
        from ._helpers import _dd

        _dd(self._hass).pending_override_cleanup = {"mode": mode}

    async def _guard(
        self, write: Coroutine[Any, Any, _T], table: Groups | None = None
    ) -> _T:
        """Await a write; keep a failure for diagnostics and the repairs."""
        try:
            result = await write
        except LocalGatewayError as err:
            self.last_write_failure = {
                "at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
                "code": err.code,
                "status": err.status,
                "error": str(err),
                "groups": [g for g in table or [] if g["enabled"]],
            }
            attach_diagnostic_context(err, self.last_write_failure)
            if isinstance(err, GatewayRefusedError):
                self._report_refusal(err)
            elif isinstance(err, GatewayBudgetError):
                self._budget = WriteBudget(remaining=0, next_free_at=err.next_free_at)
            elif (
                isinstance(err, GatewayCommandError)
                and err.inverter_exception is not None
                and self.declared_max_power_w is None
            ):
                self._report("local_power_refused", power=str(self.max_power_w))
            raise
        ir.async_delete_issue(self._hass, DOMAIN, _REFUSED_ISSUE)
        return result

    def _report_refusal(self, err: GatewayRefusedError) -> None:
        self._report(_REFUSAL_REPAIRS[err.code or ""], reason=str(err))

    def _report(self, key: str, **placeholders: str) -> None:
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            _REFUSED_ISSUE,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=key,
            translation_placeholders={
                "model": self.device_type or "FoxESS",
                **placeholders,
            },
        )

    def _report_group_left(self, mode: WorkMode) -> None:
        ours = [
            group_key(g)
            for g in self._groups
            if g["workMode"] == mode.value and self.ledger.owns(g)
        ]
        if ours:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                _GROUP_LEFT_ISSUE,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="local_group_left",
                translation_placeholders={"groups": "\n".join(f"- {g}" for g in ours)},
            )


def service_error(err: LocalGatewayError | ScheduleMappingError) -> HomeAssistantError:
    """What a failed gateway request looks like to whoever called an action."""
    if isinstance(err, ScheduleMappingError):
        return ServiceValidationError(
            str(err),
            translation_domain=DOMAIN,
            translation_key="local_no_place",
            translation_placeholders={"error": str(err)},
        )
    if isinstance(err, GatewayRefusedError):
        return ServiceValidationError(
            str(err),
            translation_domain=DOMAIN,
            translation_key="local_control_refused",
            translation_placeholders={"error": str(err)},
        )
    if isinstance(err, GatewayBudgetError):
        from homeassistant.util import dt as dt_util

        free_at = err.next_free_at
        return HomeAssistantError(
            str(err),
            translation_domain=DOMAIN,
            translation_key="local_write_budget",
            translation_placeholders={
                "time": f"{dt_util.as_local(free_at):%H:%M}" if free_at else "?"
            },
        )
    return HomeAssistantError(
        str(err),
        translation_domain=DOMAIN,
        translation_key="local_gateway_error",
        translation_placeholders={"error": str(err)},
    )


async def async_ready_for_recovery(
    backend: LocalScheduleBackend, store: Store[dict[str, Any]]
) -> None:
    """Hold setup back while a saved session cannot be checked.

    A gateway that has just started knows no schedule for a few minutes.
    Recovering then would find no group and drop a running session.
    """
    saved = await store.async_load() or {}
    if "smart_charge" not in saved and "smart_discharge" not in saved:
        return
    try:
        await backend.async_get_schedule()
    except LocalGatewayError as err:
        raise ConfigEntryNotReady(f"Local gateway [{err.code}]: {err}") from err
