"""A charge pauses only when well ahead of schedule (D-080, C-040).

On a 42 kWh battery each 1 % of SoC moves the deferred start by 3 minutes, so
pausing whenever it lay in the future stopped and restarted a charge on a
local gateway at least 9 times in 70 minutes. That used up the gateway's
schedule writes, restarts then had to wait for one, and it ended at 96 %.
"""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from smart_battery.adapter import WriteBudget
from smart_battery.taper import TaperProfile
from smart_battery.testing import FakeAdapter

from .test_smart_charge_unreachable_clear import (
    _DOMAIN,
    _LISTENERS,
    _build_hass,
    _capture_listener_callback,
    _make_charge_state,
)

if TYPE_CHECKING:
    from smart_battery.types import WorkMode

_CAPACITY = 42.0
_MAX_W = 10500
_START = datetime.datetime(2027, 1, 2, 11, 0)
_END = datetime.datetime(2027, 1, 2, 13, 59)


class _RationedAdapter(FakeAdapter):
    """10 writes an hour, one coming back every 6 minutes."""

    left = 10.0
    held_w: int | None = None

    def write_budget(self) -> WriteBudget | None:
        return WriteBudget(remaining=int(self.left), next_free_at=None)

    async def apply_mode(
        self,
        hass: Any,
        mode: WorkMode,
        power_w: int | None = None,
        fd_soc: int = 11,
    ) -> None:
        await super().apply_mode(hass, mode, power_w, fd_soc)
        if power_w != self.held_w:  # an unchanged group is not written again
            self.left -= 1
        self.held_w = power_w

    async def remove_override(self, hass: Any, mode: WorkMode) -> None:
        await super().remove_override(hass, mode)
        self.left -= 1
        self.held_w = None


def _accepted_kw(soc: float) -> float:
    """What the battery took on the day."""
    return 11.0 if soc < 90 else 6.8 if soc < 95 else 5.0


async def _replay() -> tuple[float, _RationedAdapter]:
    soc, now = 33.0, _START
    data: dict[str, Any] = {"SoC": 33, "loadsPower": 4.0, "pvPower": 4.0}
    hass = _build_hass(coordinator_data=data, battery_capacity_kwh=_CAPACITY)
    dd = hass.data[_DOMAIN]
    dd.taper_profile = TaperProfile()
    dd.store.async_save = AsyncMock()
    state = _make_charge_state(
        now=now,
        end=_END,
        target_soc=100,
        battery_capacity_kwh=_CAPACITY,
        max_power_w=_MAX_W,
        current_soc=soc,
        last_power_w=0,
        charging_started=False,
    )
    state["start"] = _START
    dd.smart_charge_state = state
    adapter = _RationedAdapter(max_power_w=_MAX_W)
    tick = await _capture_listener_callback(hass, adapter, end=_END)
    minute = 0
    while now < _END:
        # The load fell at 12:09, leaving 2.7 kW of solar to spare.
        data["loadsPower"] = 5.1 if minute < 69 else 2.0
        data["pvPower"] = 4.0 if minute < 69 else 4.7
        data["SoC"] = int(soc)
        cs = dd.smart_charge_state
        if cs is None:
            break
        wake = cs.get("_deferred_wake_at")
        if minute % 5 == 0 or (wake is not None and now >= wake):
            with (
                patch(f"{_LISTENERS}.dt_util.now", return_value=now),
                patch(f"{_LISTENERS}.async_track_point_in_time"),
            ):
                await tick(now)
        cs = dd.smart_charge_state
        charging = cs is not None and cs["charging_started"]
        kw = min(cs["last_power_w"] / 1000, _accepted_kw(soc)) if charging else 2.5
        data["batChargePower"] = kw
        soc = min(100.0, soc + kw / 60 / _CAPACITY * 100)
        adapter.left = min(10.0, adapter.left + 1 / 6)
        minute += 1
        now += datetime.timedelta(minutes=1)
    return soc, adapter


@pytest.mark.asyncio
async def test_replay_of_the_session_that_kept_restarting() -> None:
    soc, adapter = await _replay()
    assert len(adapter.remove_override_calls) <= 2
    assert soc >= 99


async def _tick(soc: float, *, budget: WriteBudget | None = None) -> tuple[Any, Any]:
    """One tick of a running charge, 109 minutes before the window ends."""
    now = datetime.datetime(2027, 1, 2, 12, 10)
    hass = _build_hass(
        coordinator_data={"SoC": soc, "loadsPower": 2.0, "pvPower": 4.7},
        battery_capacity_kwh=_CAPACITY,
    )
    hass.data[_DOMAIN].smart_charge_state = _make_charge_state(
        now=now,
        end=_END,
        target_soc=100,
        battery_capacity_kwh=_CAPACITY,
        max_power_w=_MAX_W,
        current_soc=soc,
        last_power_w=_MAX_W,
    )
    adapter = FakeAdapter(max_power_w=_MAX_W, budget=budget)
    cb = await _capture_listener_callback(hass, adapter, end=_END)
    with patch(f"{_LISTENERS}.dt_util.now", return_value=now):
        await cb(now)
    return hass.data[_DOMAIN].smart_charge_state, adapter


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("soc", "pauses"),
    [
        (64.0, False),  # 2 minutes ahead
        (67.0, False),  # 11 minutes ahead
        (70.0, True),  # 20 minutes ahead
    ],
)
async def test_pauses_only_when_well_ahead(soc: float, pauses: bool) -> None:
    state, adapter = await _tick(soc)
    assert state["charging_started"] is not pauses
    assert len(adapter.remove_override_calls) == int(pauses)


@pytest.mark.asyncio
@pytest.mark.parametrize(("left", "pauses"), [(1, False), (2, False), (3, True)])
async def test_no_pause_that_would_leave_too_few_writes_to_resume(
    left: int, pauses: bool
) -> None:
    state, adapter = await _tick(
        85.0, budget=WriteBudget(remaining=left, next_free_at=None)
    )
    assert state["charging_started"] is not pauses
    assert len(adapter.remove_override_calls) == int(pauses)
