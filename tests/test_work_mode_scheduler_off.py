"""The inverter follows its own work mode when no schedule group is in force.

Issue #20: the schedule keeps its groups while the Mode Scheduler is off, so
reading the groups alone reports a mode the inverter is not in.  Issue #26:
with it on, the same applies outside every group's window.
"""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
import requests

from custom_components.foxess_control.foxess import inverter as inverter_module
from custom_components.foxess_control.foxess.client import FoxESSClient
from custom_components.foxess_control.foxess.inverter import Inverter

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .conftest import SimulatorHandle

_NOON = datetime.datetime(2027, 1, 1, 12, 0)
_FLAG = "/op/v1/device/scheduler/get/flag"
_SETTING = "/op/v0/device/setting/get"


class _Clock:
    now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Iterator[_Clock]:
    fake = _Clock()
    with patch.object(inverter_module, "time", fake):
        yield fake


@pytest.fixture
def inv(foxess_sim: SimulatorHandle, clock: _Clock) -> Inverter:
    """An inverter whose schedule holds an all-day ForceCharge group."""
    FoxESSClient.MIN_REQUEST_INTERVAL = 0.0
    result = Inverter(FoxESSClient("key", base_url=foxess_sim.url), "SIM0001")
    result.force_charge(target_soc=80)
    return result


def _record(inv: Inverter, failing: set[str] | None = None) -> list[str]:
    """Record the paths posted; those in *failing* raise instead."""
    paths: list[str] = []
    real = inv.client.post

    def post(path: str, body: dict[str, Any] | None = None) -> Any:
        paths.append(path)
        if failing and path in failing:
            raise requests.ConnectionError("down")
        return real(path, body)

    inv.client.post = post  # type: ignore[method-assign]
    return paths


@pytest.mark.parametrize("mode", ["SelfUse", "Backup", "Feedin", "PeakShaving"])
def test_reports_the_inverters_own_mode(
    foxess_sim: SimulatorHandle, inv: Inverter, mode: str
) -> None:
    foxess_sim.set(scheduler_enabled=False, work_mode_direct=mode)
    assert inv.get_current_mode(_NOON) == mode
    # The minute refresh must not put the group's mode back.
    assert inv.work_mode_at(_NOON) == mode


def test_an_unknown_mode_is_unknown(foxess_sim: SimulatorHandle, inv: Inverter) -> None:
    """The sensor is an enum: a value it does not list would break it."""
    foxess_sim.set(scheduler_enabled=False, work_mode_direct="Mystery")
    assert inv.get_current_mode(_NOON) is None


def _timed_backup(inv: Inverter) -> None:
    """Schedule only 03:00 to 04:59."""
    inv.set_schedule(
        [
            {
                "enable": 1,
                "startHour": 3,
                "startMinute": 0,
                "endHour": 4,
                "endMinute": 59,
                "workMode": "Backup",
                "minSocOnGrid": 15,
                "fdSoc": 15,
                "fdPwr": 0,
            }
        ]
    )


@pytest.mark.parametrize("own", ["SelfUse", "Feedin"])
def test_after_a_timed_window_the_own_mode_shows(
    foxess_sim: SimulatorHandle, inv: Inverter, own: str
) -> None:
    """Issue #26: it was unknown for hours after a timed backup."""
    foxess_sim.set(work_mode_direct=own)
    _timed_backup(inv)
    assert inv.get_current_mode(_NOON.replace(hour=4, minute=58)) == "Backup"
    # The switch was read moments ago; the own mode is still fetched.
    after = _NOON.replace(hour=4, minute=59)
    assert inv.get_current_mode(after) == own
    assert inv.work_mode_at(after) == own
    assert inv.follows_own_mode(after)
    assert not inv.follows_own_mode(_NOON.replace(hour=4, minute=58))


def test_outside_windows_the_own_mode_is_read_at_most_every_15_minutes(
    inv: Inverter, clock: _Clock
) -> None:
    _timed_backup(inv)
    paths = _record(inv)
    for _ in range(3):
        assert inv.get_current_mode(_NOON) == "SelfUse"
        clock.now += 299
    assert paths.count(_SETTING) == 1


def test_outside_windows_without_the_switch_endpoint(inv: Inverter) -> None:
    _timed_backup(inv)
    _record(inv, failing={_FLAG})
    assert inv.get_current_mode(_NOON) == "SelfUse"


def test_outside_windows_an_unreadable_own_mode_is_unknown(inv: Inverter) -> None:
    _timed_backup(inv)
    _record(inv, failing={_SETTING})
    assert inv.get_current_mode(_NOON) is None


def test_a_group_with_an_unrecognised_mode_is_unknown(inv: Inverter) -> None:
    """Not the own mode: a group is in force, we just cannot name it."""
    with patch.object(
        inv,
        "get_schedule",
        side_effect=lambda: inv.__dict__.update(
            _schedule_cache={
                "enable": 1,
                "groups": [
                    {"enable": 1, "endHour": 23, "endMinute": 59, "workMode": "Mystery"}
                ],
            }
        ),
    ):
        assert inv.get_current_mode(_NOON) is None


def test_scheduler_on_follows_the_groups(inv: Inverter) -> None:
    paths = _record(inv)
    assert inv.get_current_mode(_NOON) == "ForceCharge"
    assert _SETTING not in paths


def test_the_switch_is_read_at_most_every_15_minutes(
    foxess_sim: SimulatorHandle, inv: Inverter, clock: _Clock
) -> None:
    foxess_sim.set(scheduler_enabled=False, work_mode_direct="Backup")
    paths = _record(inv)
    for _ in range(3):
        assert inv.get_current_mode(_NOON) == "Backup"
        clock.now += 299
    assert paths.count(_FLAG) == paths.count(_SETTING) == 1

    foxess_sim.set(work_mode_direct="Feedin")
    clock.now += 300
    assert inv.get_current_mode(_NOON) == "Feedin"


def test_switching_back_on_in_the_app_is_noticed(
    foxess_sim: SimulatorHandle, inv: Inverter, clock: _Clock
) -> None:
    foxess_sim.set(scheduler_enabled=False)
    assert inv.get_current_mode(_NOON) == "SelfUse"
    foxess_sim.set(scheduler_enabled=True)
    clock.now += 901
    assert inv.get_current_mode(_NOON) == "ForceCharge"


def test_our_own_write_shows_at_once(
    foxess_sim: SimulatorHandle, inv: Inverter
) -> None:
    """A schedule write turns the scheduler on; the next poll checks (#22)."""
    foxess_sim.set(scheduler_enabled=False)
    assert inv.get_current_mode(_NOON) == "SelfUse"
    inv.force_discharge(min_soc=20)
    assert inv.work_mode_at(_NOON) == "ForceDischarge"
    paths = _record(inv)
    assert inv.get_current_mode(_NOON) == "ForceDischarge"
    assert _FLAG in paths


def test_a_handback_shows_on_the_next_poll(
    foxess_sim: SimulatorHandle, inv: Inverter
) -> None:
    assert inv.get_current_mode(_NOON) == "ForceCharge"
    inv.set_scheduler_enabled(False)
    inv.set_work_mode_direct("Backup")
    assert inv.get_current_mode(_NOON) == "Backup"


def test_a_failed_read_keeps_the_last_answer(
    foxess_sim: SimulatorHandle, inv: Inverter, clock: _Clock
) -> None:
    """And is not repeated every poll: some devices may not serve it."""
    foxess_sim.set(scheduler_enabled=False, work_mode_direct="Backup")
    assert inv.get_current_mode(_NOON) == "Backup"
    clock.now += 901
    paths = _record(inv, failing={_FLAG})
    assert inv.get_current_mode(_NOON) == "Backup"
    assert inv.get_current_mode(_NOON) == "Backup"
    assert paths.count(_FLAG) == 1


def test_without_the_switch_endpoint_the_groups_decide(inv: Inverter) -> None:
    _record(inv, failing={_FLAG})
    assert inv.get_current_mode(_NOON) == "ForceCharge"


def test_scheduler_off_but_own_mode_unreadable_is_unknown(
    foxess_sim: SimulatorHandle, inv: Inverter
) -> None:
    """Never the group's mode: the inverter is known not to follow it."""
    foxess_sim.set(scheduler_enabled=False)
    _record(inv, failing={_SETTING})
    assert inv.get_current_mode(_NOON) is None


def test_a_failed_mode_read_keeps_the_last_mode(
    foxess_sim: SimulatorHandle, inv: Inverter, clock: _Clock
) -> None:
    foxess_sim.set(scheduler_enabled=False, work_mode_direct="Backup")
    assert inv.get_current_mode(_NOON) == "Backup"
    clock.now += 901
    _record(inv, failing={_SETTING})
    assert inv.get_current_mode(_NOON) == "Backup"


def test_a_write_during_the_read_wins(
    foxess_sim: SimulatorHandle, inv: Inverter
) -> None:
    """Polls and writes run in different threads."""
    foxess_sim.set(scheduler_enabled=False)
    real = inv.get_setting

    def session_starts_meanwhile(key: str) -> dict[str, Any]:
        value = real(key)
        inv.force_discharge(min_soc=20)
        return value

    with patch.object(inv, "get_setting", session_starts_meanwhile):
        assert inv.get_current_mode(_NOON) == "ForceDischarge"
