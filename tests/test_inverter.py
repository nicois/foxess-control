"""Tests for Inverter high-level control.

Uses the FoxESS simulator for realistic HTTP interactions.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from custom_components.foxess_control.foxess.client import FoxESSClient
from custom_components.foxess_control.foxess.inverter import Inverter, WorkMode

if TYPE_CHECKING:
    from .conftest import SimulatorHandle


@pytest.fixture(autouse=True)
def _disable_throttle() -> None:
    """Disable request throttling in tests."""
    FoxESSClient.MIN_REQUEST_INTERVAL = 0.0


def _make_inv(sim: SimulatorHandle) -> Inverter:
    client = FoxESSClient("test-api-key", base_url=sim.url)
    return Inverter(client, "SIM0001")


def test_auto_detect(foxess_sim: SimulatorHandle) -> None:
    client = FoxESSClient("test-api-key", base_url=foxess_sim.url)
    inv = Inverter.auto_detect(client)
    assert inv.sn == "SIM0001"


def test_get_soc(foxess_sim: SimulatorHandle) -> None:
    foxess_sim.set(soc=75.5)
    inv = _make_inv(foxess_sim)
    # Simulator returns integer SoC (like real API)
    assert inv.get_soc() == 75.0


def test_self_use(foxess_sim: SimulatorHandle) -> None:
    inv = _make_inv(foxess_sim)
    inv.self_use()
    state = foxess_sim.state()
    assert state["schedule_enabled"]
    assert state["work_mode"] == "SelfUse"


class TestSelfUseKeepsMinSocOnGrid:
    """Issue #59: self-use must write the configured Min SoC on grid.

    ``self_use`` passed no ``fd_soc``, so the 11 % default reached the
    ``minSocOnGrid <= fdSoc`` clamp (C-008) and pulled a 15 % floor down to
    11 %.  In Self Use ``fdSoc`` drives nothing, so the floor must win:
    ``fdSoc`` is raised to it instead (P-002).
    """

    def _self_use_group(self, sim: SimulatorHandle) -> dict[str, Any]:
        groups: list[dict[str, Any]] = [
            g for g in sim.state()["schedule_groups"] if g["workMode"] == "SelfUse"
        ]
        assert len(groups) == 1
        return groups[0]

    def test_floor_above_api_minimum_is_written(
        self, foxess_sim: SimulatorHandle
    ) -> None:
        inv = _make_inv(foxess_sim)
        inv.self_use(min_soc_on_grid=15, api_min_soc=11)
        group = self._self_use_group(foxess_sim)
        assert group["minSocOnGrid"] == 15
        assert group["fdSoc"] >= group["minSocOnGrid"]

    def test_set_work_mode_self_use_with_low_fd_soc(
        self, foxess_sim: SimulatorHandle
    ) -> None:
        inv = _make_inv(foxess_sim)
        inv.set_work_mode(WorkMode.SELF_USE, min_soc_on_grid=40, fd_soc=11)
        group = self._self_use_group(foxess_sim)
        assert group["minSocOnGrid"] == 40
        assert group["fdSoc"] == 40

    def test_force_discharge_still_clamps_floor_to_target(
        self, foxess_sim: SimulatorHandle
    ) -> None:
        """Force discharge keeps C-008's clamp: fdSoc is its stop SoC."""
        inv = _make_inv(foxess_sim)
        inv.force_discharge(min_soc=20, min_soc_on_grid=50)
        groups = [
            g
            for g in foxess_sim.state()["schedule_groups"]
            if g["workMode"] == "ForceDischarge"
        ]
        assert groups[0]["fdSoc"] == 20
        assert groups[0]["minSocOnGrid"] == 20


def test_force_charge(foxess_sim: SimulatorHandle) -> None:
    inv = _make_inv(foxess_sim)
    inv.force_charge(target_soc=80)
    state = foxess_sim.state()
    assert state["work_mode"] == "ForceCharge"


def test_force_discharge(foxess_sim: SimulatorHandle) -> None:
    inv = _make_inv(foxess_sim)
    inv.force_discharge(min_soc=20, power=3000)
    state = foxess_sim.state()
    assert state["work_mode"] == "ForceDischarge"
    # Verify the schedule group has correct fdPwr
    groups = [g for g in state["schedule_groups"] if g["workMode"] == "ForceDischarge"]
    assert groups[0]["fdPwr"] == 3000


def test_max_power_cached(foxess_sim: SimulatorHandle) -> None:
    """max_power_w queries device detail once and caches."""
    inv = _make_inv(foxess_sim)
    pw1 = inv.max_power_w
    pw2 = inv.max_power_w
    assert pw1 == pw2
    assert pw1 > 0


def test_get_battery_status(foxess_sim: SimulatorHandle) -> None:
    foxess_sim.set(soc=65, bat_charge_kw=1.2)
    # Tick to update derived values
    foxess_sim.tick(0)
    inv = _make_inv(foxess_sim)
    status = inv.get_battery_status()
    assert status["SoC"] == 65


def test_get_current_mode_force_charge(foxess_sim: SimulatorHandle) -> None:
    inv = _make_inv(foxess_sim)
    inv.force_charge(target_soc=100)
    mode = inv.get_current_mode()
    assert mode == "ForceCharge"


def test_get_schedule_empty(foxess_sim: SimulatorHandle) -> None:
    """No schedule set — returns 8 groups (padded with placeholders)."""
    foxess_sim.reset()
    inv = _make_inv(foxess_sim)
    schedule = inv.get_schedule()
    assert len(schedule["groups"]) == 8


def test_get_current_mode_no_schedule(foxess_sim: SimulatorHandle) -> None:
    """No active schedule groups: the inverter follows its own work mode."""
    foxess_sim.reset()
    inv = _make_inv(foxess_sim)
    assert inv.get_current_mode() == "SelfUse"


def test_get_plant_id_single_simulator_plant(foxess_sim: SimulatorHandle) -> None:
    """The simulator account has one plant; its station id is unchanged."""
    inv = _make_inv(foxess_sim)
    assert inv.get_plant_id() == "sim-plant-001"


def test_active_work_mode_follows_the_clock() -> None:
    """A 12:00 ForceCharge window is active at 12:00 and not at 11:59."""
    from datetime import datetime

    from custom_components.foxess_control.foxess.inverter import (
        WorkMode,
        active_work_mode,
    )

    groups = [
        {
            "enable": 1,
            "startHour": 0,
            "startMinute": 0,
            "endHour": 12,
            "endMinute": 0,
            "workMode": "SelfUse",
        },
        {
            "enable": 1,
            "startHour": 12,
            "startMinute": 0,
            "endHour": 14,
            "endMinute": 0,
            "workMode": "ForceCharge",
        },
    ]
    assert active_work_mode(groups, datetime(2026, 11, 30, 11, 59)) == WorkMode.SELF_USE
    assert (
        active_work_mode(groups, datetime(2026, 11, 30, 12, 0)) == WorkMode.FORCE_CHARGE
    )
    assert active_work_mode(groups, datetime(2026, 11, 30, 14, 0)) is None


def test_active_work_mode_wraps_midnight() -> None:
    from datetime import datetime

    from custom_components.foxess_control.foxess.inverter import (
        WorkMode,
        active_work_mode,
    )

    groups = [
        {
            "enable": 1,
            "startHour": 22,
            "startMinute": 0,
            "endHour": 6,
            "endMinute": 0,
            "workMode": "ForceDischarge",
        }
    ]
    assert (
        active_work_mode(groups, datetime(2026, 11, 30, 23, 15))
        == WorkMode.FORCE_DISCHARGE
    )
    assert (
        active_work_mode(groups, datetime(2026, 11, 30, 5, 59))
        == WorkMode.FORCE_DISCHARGE
    )
    assert active_work_mode(groups, datetime(2026, 11, 30, 6, 0)) is None


def test_work_mode_at_uses_cached_schedule_without_another_fetch(
    foxess_sim: SimulatorHandle,
) -> None:
    """Minute updates must not call the scheduler again."""
    from datetime import datetime

    inv = _make_inv(foxess_sim)
    inv.force_charge(target_soc=80)
    first = inv.get_current_mode(datetime(2026, 11, 30, 12, 0))
    assert first == "ForceCharge"
    inv.client.post = lambda *_a, **_k: (_ for _ in ()).throw(  # type: ignore[method-assign]
        AssertionError("scheduler must not be fetched again")
    )
    assert inv.work_mode_at(datetime(2026, 11, 30, 12, 30)) == "ForceCharge"


def test_schedule_write_updates_cache_without_another_read(
    foxess_sim: SimulatorHandle,
) -> None:
    """A write must replace the cached groups the minute refresh uses.

    Cancelling a session rewrites the schedule. If the cache still holds
    the previous ForceCharge groups, the next minute tick puts ForceCharge
    back on the sensor until the next REST poll.
    """
    from datetime import datetime

    inv = _make_inv(foxess_sim)
    inv.force_charge(target_soc=80)
    assert inv.get_current_mode(datetime(2026, 11, 30, 12, 0)) == "ForceCharge"

    inv.self_use()
    inv.client.post = lambda *_a, **_k: (_ for _ in ()).throw(  # type: ignore[method-assign]
        AssertionError("scheduler must not be fetched after the write")
    )
    assert inv.work_mode_at(datetime(2026, 11, 30, 12, 30)) == "SelfUse"


def test_schedule_write_populates_cache_before_any_read(
    foxess_sim: SimulatorHandle,
) -> None:
    """Starting a session must cache the written groups immediately.

    The work-mode sensor should not wait for the next scheduler read
    (issue #22).
    """
    from datetime import datetime

    inv = _make_inv(foxess_sim)
    inv.force_charge(target_soc=80)
    inv.client.post = lambda *_a, **_k: (_ for _ in ()).throw(  # type: ignore[method-assign]
        AssertionError("scheduler must not be fetched after the write")
    )
    assert inv.work_mode_at(datetime(2026, 11, 30, 12, 0)) == "ForceCharge"


def test_failed_schedule_write_leaves_cache_unchanged(
    foxess_sim: SimulatorHandle,
) -> None:
    """A refused write must not pretend the inverter accepted new groups."""
    from datetime import datetime

    from custom_components.foxess_control.foxess.client import FoxESSApiError

    inv = _make_inv(foxess_sim)
    inv.force_charge(target_soc=80)
    assert inv.get_current_mode(datetime(2026, 11, 30, 12, 0)) == "ForceCharge"

    original_post = inv.client.post

    def _refuse_schedule_write(path: str, body: dict[str, Any] | None = None) -> Any:
        if path.endswith("/scheduler/enable"):
            raise FoxESSApiError(40257, "refused")
        return original_post(path, body)

    inv.client.post = _refuse_schedule_write  # type: ignore[method-assign]
    with pytest.raises(FoxESSApiError, match="40257"):
        inv.self_use()

    inv.client.post = lambda *_a, **_k: (_ for _ in ()).throw(  # type: ignore[method-assign]
        AssertionError("scheduler must not be fetched to inspect the cache")
    )
    assert inv.work_mode_at(datetime(2026, 11, 30, 12, 30)) == "ForceCharge"
