"""Inverter adapter protocol and entity-mode base implementation.

Brand integrations implement :class:`InverterAdapter` to provide
the control primitives that smart charge/discharge algorithms need.
Most brands will use :class:`EntityAdapter` directly, which controls
the inverter through standard HA ``select`` and ``number`` entities.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from .types import WorkMode

if TYPE_CHECKING:
    import datetime

    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class WriteBudget:
    """How many more control writes the inverter's gateway will take."""

    remaining: int
    # When ``remaining`` next goes up by one; None when it is full or unknown.
    next_free_at: datetime.datetime | None = None


class WriteBudgetExhaustedError(Exception):
    """The write was not made: the budget is spent.

    Not a sign of an unhealthy adapter (C-024): the inverter keeps doing what
    it was last told, and the next tick tries again.
    """


class ControlRefusedError(Exception):
    """The inverter's gateway will not accept control until the user acts.

    Retrying cannot help, so a session that meets this ends (C-024).
    """


class InverterAdapter(Protocol):
    """Interface that brand integrations implement for inverter control.

    All methods accept *hass* so adapters can make HA service calls
    (entity mode) or run blocking API calls via the executor (cloud mode).
    """

    async def apply_mode(
        self,
        hass: HomeAssistant,
        mode: WorkMode,
        power_w: int | None = None,
        fd_soc: int = 11,
    ) -> None:
        """Set the inverter to *mode* with optional power and SoC target."""
        ...

    async def remove_override(
        self,
        hass: HomeAssistant,
        mode: WorkMode,
    ) -> None:
        """Remove an active override, reverting to self-use."""
        ...

    def get_max_power_w(self) -> int:
        """Return the inverter's maximum power in watts."""
        ...

    def write_budget(self) -> WriteBudget | None:
        """Return the writes left, or ``None`` when they are not rationed.

        The listeners stop adjusting power while few are left, so that a
        session can always be suspended and ended.  An adapter that returns
        a budget must not spend a write on an ``apply_mode`` that changes
        nothing, and raises :class:`WriteBudgetExhaustedError` when it runs
        out all the same.
        """
        ...

    async def set_export_limit_w(
        self,
        hass: HomeAssistant,
        value_w: int,
    ) -> None:
        """Set the inverter hardware export-limit actuator.

        Used by smart discharge to taper feed-in power quickly at the
        hardware layer instead of modulating the cloud schedule's fdPwr.
        Adapters without a configured export-limit entity should no-op.
        """
        ...

    async def get_export_limit_w(
        self,
        hass: HomeAssistant,
    ) -> int | None:
        """Read the current value of the export-limit actuator in watts.

        Returns ``None`` when no actuator is configured or the underlying
        entity is unavailable.
        """
        ...

    def on_session_started(self, *, session_type: str) -> None:
        """Notify the adapter that a session has transitioned to active.

        Called by the brand-agnostic listener at the moment
        ``charging_started`` / ``discharging_started`` flips to True
        (deferred→active transition).  The brand layer uses this hook
        to wake brand-specific machinery that depends on the session
        being active — e.g. starting a real-time WebSocket connection
        that ``_should_start_realtime_ws`` only enables once a session
        is active.

        Why a Protocol hook rather than the brand-side periodic timer:
        the periodic adjust callback fires every
        ``SMART_CHARGE_ADJUST_SECONDS`` (5 min); without an
        event-driven hook on the transition itself, brand-side
        machinery that should start at the transition can lag by up
        to one full interval (live observation 2026-05-19: 4 m 20 s
        WebSocket startup gap on a deferred→active charge).  The hook
        is event-driven on the transition, so any correct adapter
        implementation gets immediate notification regardless of what
        timer or path triggered the transition.

        ``session_type`` is ``"charge"`` or ``"discharge"``.

        Implementations MUST be cheap and non-blocking — the listener
        invokes this synchronously inside its tick.  Schedule
        long-running work (HTTP, executor jobs) via
        ``hass.async_create_task`` from inside the hook.

        Default no-op: brands that do not need transition-time
        notifications can leave this unimplemented.

        Refs C-020 (UI must reflect actual system state without log
        inspection), C-039 (no brand imports from ``smart_battery/``
        — dependency inversion via this Protocol method).
        """
        ...


class EntityAdapter:
    """Control an inverter via HA select/number entities.

    This is the primary adapter for most brands.  It maps
    :class:`WorkMode` values to the brand's entity option strings
    and writes power/SoC via ``number.set_value`` service calls.

    Subclass and override :meth:`pre_mode_change` for brands that
    need additional entity writes before a mode switch (e.g. Huawei
    TOU slot configuration).
    """

    def __init__(
        self,
        mode_map: dict[WorkMode, str],
        work_mode_entity: str,
        charge_power_entity: str | None = None,
        discharge_power_entity: str | None = None,
        min_soc_entity: str | None = None,
        max_power_w: int = 12000,
    ) -> None:
        self._mode_map = mode_map
        self._work_mode_entity = work_mode_entity
        self._charge_power_entity = charge_power_entity
        self._discharge_power_entity = discharge_power_entity
        self._min_soc_entity = min_soc_entity
        self._max_power_w = max_power_w

    def get_max_power_w(self) -> int:
        return self._max_power_w

    def write_budget(self) -> WriteBudget | None:
        """Entity writes are not rationed."""
        return None

    async def pre_mode_change(
        self,
        hass: HomeAssistant,
        mode: WorkMode,
        power_w: int | None = None,
        fd_soc: int = 11,
    ) -> None:
        """Hook for brands that need extra entity writes before mode switch.

        Default implementation does nothing.  Override in subclass for
        brands like Huawei that need TOU slot configuration.
        """

    @staticmethod
    def _service_domain(entity_id: str, default: str) -> str:
        """Derive the service domain from the entity ID prefix.

        HA's ``select.select_option`` only works for platform-backed
        ``select`` entities.  ``input_select`` entities require the
        ``input_select`` service domain.  Same for ``number`` vs
        ``input_number``.
        """
        prefix = entity_id.split(".", 1)[0]
        if prefix.startswith("input_"):
            return prefix
        return default

    async def apply_mode(
        self,
        hass: HomeAssistant,
        mode: WorkMode,
        power_w: int | None = None,
        fd_soc: int = 11,
    ) -> None:
        """Set inverter mode by writing to external HA entities."""
        _LOGGER.debug(
            "Entity adapter: setting mode=%s power=%s fd_soc=%d",
            mode,
            f"{power_w}W" if power_w is not None else "unchanged",
            fd_soc,
        )

        await self.pre_mode_change(hass, mode, power_w, fd_soc)

        mode_option = self._mode_map.get(mode)
        if mode_option:
            domain = self._service_domain(self._work_mode_entity, "select")
            await hass.services.async_call(
                domain,
                "select_option",
                {"entity_id": self._work_mode_entity, "option": mode_option},
            )

        if power_w is not None and mode in (
            WorkMode.FORCE_CHARGE,
            WorkMode.FORCE_DISCHARGE,
        ):
            power_entity = (
                self._charge_power_entity
                if mode == WorkMode.FORCE_CHARGE
                else self._discharge_power_entity
            )
            if power_entity:
                domain = self._service_domain(power_entity, "number")
                await hass.services.async_call(
                    domain,
                    "set_value",
                    {"entity_id": power_entity, "value": power_w},
                )

        if self._min_soc_entity and mode == WorkMode.FORCE_DISCHARGE:
            domain = self._service_domain(self._min_soc_entity, "number")
            await hass.services.async_call(
                domain,
                "set_value",
                {"entity_id": self._min_soc_entity, "value": fd_soc},
            )

    async def remove_override(
        self,
        hass: HomeAssistant,
        mode: WorkMode,
    ) -> None:
        """Revert to self-use mode."""
        await self.apply_mode(hass, WorkMode.SELF_USE)

    async def set_export_limit_w(
        self,
        hass: HomeAssistant,
        value_w: int,
    ) -> None:
        """Default no-op — brands without a hardware export-limit actuator."""

    async def get_export_limit_w(
        self,
        hass: HomeAssistant,
    ) -> int | None:
        """Default no-op — brands without a hardware export-limit actuator."""
        return None

    def on_session_started(self, *, session_type: str) -> None:
        """Default no-op — entity-mode brands have no per-transition work.

        Brands that need transition-time notifications (e.g. the FoxESS
        cloud adapter, which starts a WebSocket) override this method
        on a subclass.  See :meth:`InverterAdapter.on_session_started`
        for the contract.
        """
