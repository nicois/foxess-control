"""Sessions under a rationed number of control writes (C-040: no brand code)."""

from __future__ import annotations

import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from smart_battery.adapter import (
    ControlRefusedError,
    WriteBudget,
    WriteBudgetExhaustedError,
)
from smart_battery.domain_data import EntryData, SmartBatteryDomainData
from smart_battery.listeners import (
    setup_smart_charge_listeners,
    setup_smart_discharge_listeners,
)
from smart_battery.testing import FakeAdapter
from smart_battery.types import (
    WorkMode,
    create_charge_session,
    create_discharge_session,
)

NOW = datetime.datetime(2026, 12, 30, 17, 0, tzinfo=datetime.UTC)
FREE_AT = NOW + datetime.timedelta(minutes=6)
DOMAIN = "test_brand"


class Session:
    """One smart session driven tick by tick against a FakeAdapter."""

    def __init__(self, kind: str, adapter: FakeAdapter, **over: Any) -> None:
        self.adapter = adapter
        self.kind = kind
        self.data: dict[str, Any] = {
            "SoC": 60.0,
            "loadsPower": 0.5,
            "pvPower": 0.0,
            "feedin": 1000.0,
        }
        coordinator = MagicMock(data=self.data)
        coordinator.update_interval = datetime.timedelta(seconds=60)
        store = MagicMock(async_load=AsyncMock(return_value={}), async_save=AsyncMock())
        self.dd = SmartBatteryDomainData(
            entries={"e": EntryData(coordinator=coordinator)}, store=store
        )
        self.hass = MagicMock(data={DOMAIN: self.dd})
        self.hass.async_create_task = lambda coro, **_: coro.close()
        common: dict[str, Any] = {
            "start": NOW,
            "end": NOW + datetime.timedelta(hours=3),
            "battery_capacity_kwh": 10.0,
            "max_power_w": 10000,
            "min_power_change": 500,
            "initial_power": 4000,
            "current_soc": 60.0,
            "should_defer": False,
            "now": NOW,
        }
        if kind == "discharge":
            state = create_discharge_session(
                **{
                    **common,
                    "min_soc": 10,
                    "pacing_enabled": True,
                    "net_consumption": 0.5,
                    **over,
                }
            )
            self.dd.smart_discharge_state = dict(state)
        else:
            state = create_charge_session(  # type: ignore[assignment]
                **{
                    **common,
                    "target_soc": 90,
                    "min_soc_on_grid": 15,
                    "api_min_soc": 11,
                    "force": False,
                    **over,
                }
            )
            self.dd.smart_charge_state = dict(state)

    @property
    def state(self) -> dict[str, Any] | None:
        if self.kind == "discharge":
            return self.dd.smart_discharge_state
        return self.dd.smart_charge_state

    async def tick(self) -> dict[str, Any]:
        module = "smart_battery.listeners"
        setup = (
            setup_smart_discharge_listeners
            if self.kind == "discharge"
            else setup_smart_charge_listeners
        )
        with (
            patch(f"{module}.dt_util.now", return_value=NOW),
            patch(f"{module}.async_track_point_in_time", return_value=MagicMock()),
            patch(f"{module}.async_track_time_interval", return_value=MagicMock()),
            patch(f"{module}._clear_unreachable_issue"),
            patch(f"{module}._create_unreachable_issue"),
        ):
            await setup(self.hass, DOMAIN, self.adapter)(NOW)
        return self.state or {}


def _budget(remaining: int) -> WriteBudget:
    return WriteBudget(remaining=remaining, next_free_at=FREE_AT)


class TestDischarge:
    @pytest.mark.asyncio
    async def test_unrationed_and_well_supplied_sessions_pace_alike(self) -> None:
        powers = []
        for budget in (None, _budget(3)):
            state = await Session("discharge", FakeAdapter(budget=budget)).tick()
            powers.append(state["last_power_w"])
            assert not state["pacing_paused"]
        assert powers[0] == powers[1] != 4000

    @pytest.mark.asyncio
    async def test_the_last_two_writes_are_not_spent_on_pacing(self) -> None:
        adapter = FakeAdapter(budget=_budget(2))
        session = Session("discharge", adapter)
        state = await session.tick()
        # The session goes on at the power the inverter really has.
        assert state["last_power_w"] == 4000
        assert set(adapter.power_sequence) == {4000}
        assert state["pacing_paused"] is True
        assert state["pacing_paused_until"] == FREE_AT.isoformat()

        adapter.budget = _budget(3)
        state = await session.tick()
        assert state["last_power_w"] != 4000
        assert state["pacing_paused"] is False

    @pytest.mark.asyncio
    async def test_preventing_import_may_use_all_but_the_last(self) -> None:
        """P-001 outranks the reserve for suspension, not the one for ending."""
        for remaining, raised in ((2, True), (1, False)):
            adapter = FakeAdapter(budget=_budget(remaining))
            session = Session(
                "discharge",
                adapter,
                initial_power=1000,
                net_consumption=2.0,
                end=NOW + datetime.timedelta(hours=1),
            )
            session.data["loadsPower"] = 2.0
            state = await session.tick()
            assert (state["last_power_w"] >= 3000) is raised, remaining

    @pytest.mark.asyncio
    async def test_suspension_is_never_held_back(self) -> None:
        adapter = FakeAdapter(budget=_budget(0))
        session = Session("discharge", adapter)
        session.data["SoC"] = 10.5
        state = await session.tick()
        assert state["suspended"] is True
        assert [c.mode for c in adapter.remove_override_calls] == [
            WorkMode.FORCE_DISCHARGE
        ]

    @pytest.mark.asyncio
    async def test_a_suspended_session_waits_for_a_write_to_resume(self) -> None:
        adapter = FakeAdapter(budget=_budget(1))
        session = Session("discharge", adapter)
        assert session.state is not None
        session.state["suspended"] = True
        state = await session.tick()
        assert state["suspended"] is True
        assert adapter.apply_mode_calls == []

        adapter.budget = _budget(5)
        state = await session.tick()
        assert state["suspended"] is False
        assert len(adapter.apply_mode_calls) == 1

    @pytest.mark.asyncio
    async def test_a_session_starts_only_if_it_can_be_ended(self) -> None:
        adapter = FakeAdapter(budget=_budget(1))
        session = Session(
            "discharge",
            adapter,
            should_defer=True,
            initial_power=0,
            end=NOW + datetime.timedelta(minutes=20),
        )
        state = await session.tick()
        assert state["discharging_started"] is False
        adapter.budget = _budget(2)
        state = await session.tick()
        assert state["discharging_started"] is True


class TestCharge:
    @pytest.mark.asyncio
    async def test_the_last_two_writes_are_not_spent_on_pacing(self) -> None:
        adapter = FakeAdapter(budget=_budget(2))
        session = Session(
            "charge",
            adapter,
            initial_power=1500,
            end=NOW + datetime.timedelta(minutes=20),
        )
        state = await session.tick()
        assert state["last_power_w"] == 1500
        assert state["pacing_paused"] is True


class TestFailures:
    @pytest.mark.asyncio
    async def test_a_spent_budget_is_not_an_adapter_error(self) -> None:
        """C-024 counts signs of a sick adapter; this one is healthy."""
        errors: list[Exception] = [WriteBudgetExhaustedError("spent")] * 5
        session = Session("discharge", FakeAdapter(apply_mode_errors=errors))
        for _ in range(5):
            state = await session.tick()
            assert state["pacing_paused"] is True
            assert state["last_power_w"] == 4000
        assert not state.get("consecutive_error_count")
        assert not state.get("circuit_open")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["discharge", "charge"])
    async def test_a_refusal_ends_the_session_at_once(self, kind: str) -> None:
        adapter = FakeAdapter(apply_mode_errors=[ControlRefusedError("not allowed")])
        session = Session(kind, adapter, end=NOW + datetime.timedelta(minutes=20))
        replay = MagicMock()
        session.dd.on_circuit_breaker_abort = replay  # type: ignore[attr-defined]
        await session.tick()
        assert session.state is None
        assert len(adapter.remove_override_calls) == 1
        assert session.dd.smart_error_state is not None
        assert "not allowed" in session.dd.smart_error_state["last_error"]
        replay.assert_not_called()


class TestCounterReset:
    @pytest.mark.asyncio
    async def test_feed_in_so_far_survives_a_counter_that_starts_again(self) -> None:
        session = Session("discharge", FakeAdapter(), feedin_energy_limit=5.0)
        await session.tick()
        session.data["feedin"] = 1002.0
        await session.tick()
        session.data["feedin"] = 0.0
        state = await session.tick()
        assert 0.0 - state["feedin_start_kwh"] == pytest.approx(2.0)
        session.data["feedin"] = 3.1
        await session.tick()
        assert session.state is None  # 2.0 + 3.1 reached the 5 kWh target
