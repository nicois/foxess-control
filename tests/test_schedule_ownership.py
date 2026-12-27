"""Only schedule groups this integration wrote are ours to change.

Issues #47 and #31: groups were matched by work mode alone, so startup
deleted schedules made in the FoxESS app, a session replaced and then removed
the user's groups of the same mode, and groups the user had switched off were
switched back on.
"""

from __future__ import annotations

import asyncio
import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.foxess_control._schedule_ownership import (
    async_setup_ownership,
    report_unowned_groups,
)
from custom_components.foxess_control._schedule_reconcile import reconcile_schedule
from custom_components.foxess_control.foxess.client import FoxESSClient
from custom_components.foxess_control.foxess.inverter import (
    Inverter,
    ScheduleGroup,
    WorkMode,
)
from custom_components.foxess_control.foxess.schedule_ledger import ScheduleLedger
from custom_components.foxess_control.foxess_adapter import (
    FoxESSCloudAdapter,
    _merge_with_existing,
    _remove_mode_from_schedule,
)

from .test_schedule_reconcile import reconcile_hass  # noqa: F401

CHARGE = WorkMode.FORCE_CHARGE
DISCHARGE = WorkMode.FORCE_DISCHARGE


@pytest.fixture(autouse=True)
def _fast_client() -> None:
    FoxESSClient.MIN_REQUEST_INTERVAL = 0.0


def _group(mode: WorkMode, start: int, end: int, enable: int = 1) -> ScheduleGroup:
    return {
        "enable": enable,
        "startHour": start,
        "startMinute": 0,
        "endHour": end,
        "endMinute": 0,
        "workMode": mode.value,
        "minSocOnGrid": 11,
        "fdSoc": 100,
        "fdPwr": 5000,
    }


def _live(inv: Inverter) -> list[tuple[str, int, int, int]]:
    """The device's groups as (mode, start, end, enable), without SelfUse."""
    return sorted(
        (g["workMode"], g["startHour"], g["endHour"], g["enable"])
        for g in inv.get_schedule()["groups"]
        if g["workMode"] not in ("SelfUse", "Invalid", "")
    )


@pytest.fixture
def app(foxess_sim: Any) -> Inverter:
    """A client standing in for the FoxESS app: its writes are the user's."""
    return Inverter(FoxESSClient("k", base_url=foxess_sim.url), "SIM0001")


@pytest.fixture
def inv(foxess_sim: Any) -> Inverter:
    """The integration's own client, at 01:00."""
    inverter = Inverter(FoxESSClient("k", base_url=foxess_sim.url), "SIM0001")
    inverter.ledger.now = lambda: datetime.datetime(2026, 12, 25, 1, 0)
    return inverter


def _start(inv: Inverter, group: ScheduleGroup, mode: WorkMode) -> None:
    inv.set_schedule(_merge_with_existing(inv, group, mode), group)


@pytest.mark.asyncio
async def test_startup_keeps_groups_made_in_the_app(
    app: Inverter,
    inv: Inverter,
    reconcile_hass: Any,  # noqa: F811
) -> None:
    """Issue #47: three recurring app groups were deleted at startup."""
    app.set_schedule(
        [
            _group(CHARGE, 2, 5),
            _group(DISCHARGE, 16, 19),
            _group(WorkMode.FEEDIN, 9, 11),
        ]
    )
    before = _live(app)
    await reconcile_schedule(reconcile_hass, inv)
    assert _live(app) == before


def test_session_leaves_the_users_other_groups_alone(
    app: Inverter, inv: Inverter
) -> None:
    """Issue #31: start and end of a charge must not touch the user's groups."""
    app.set_schedule([_group(CHARGE, 12, 15), _group(DISCHARGE, 16, 19)])
    before = _live(app)

    _start(inv, _group(CHARGE, 2, 5), CHARGE)
    assert _live(app) == sorted([*before, ("ForceCharge", 2, 5, 1)])

    _remove_mode_from_schedule(inv, CHARGE, 11)
    assert _live(app) == before


def test_session_does_not_switch_on_a_group_the_user_switched_off(
    app: Inverter, inv: Inverter
) -> None:
    """Issue #31: a disabled ForceDischarge must stay disabled (P-002)."""
    app.set_schedule([_group(DISCHARGE, 16, 19, enable=0)])

    _start(inv, _group(CHARGE, 2, 5), CHARGE)
    assert ("ForceDischarge", 16, 19, 0) in _live(app)

    _remove_mode_from_schedule(inv, CHARGE, 11)
    assert _live(app) == [("ForceDischarge", 16, 19, 0)]


def test_overlapping_user_group_of_the_same_mode_is_a_conflict(
    app: Inverter, inv: Inverter
) -> None:
    """It used to be deleted silently; other modes already raised."""
    app.set_schedule([_group(CHARGE, 2, 5)])
    with pytest.raises(ServiceValidationError, match="conflicts"):
        _merge_with_existing(inv, _group(CHARGE, 3, 6), CHARGE)
    result = _merge_with_existing(inv, _group(CHARGE, 3, 6), CHARGE, force=True)
    assert [g["startHour"] for g in result] == [3]


def test_our_own_window_is_replaced_not_a_conflict(
    app: Inverter, inv: Inverter
) -> None:
    _start(inv, _group(CHARGE, 2, 5), CHARGE)
    _start(inv, _group(CHARGE, 3, 6), CHARGE)
    assert _live(app) == [("ForceCharge", 3, 6, 1)]


@pytest.mark.asyncio
async def test_power_update_changes_only_our_group(
    app: Inverter, inv: Inverter
) -> None:
    """The user's group of the same mode comes first in the cached schedule."""
    app.set_schedule([_group(CHARGE, 12, 15)])
    ours = _group(CHARGE, 2, 5)
    groups = _merge_with_existing(inv, ours, CHARGE)
    day = datetime.datetime(2026, 12, 25, tzinfo=datetime.UTC)
    adapter = FoxESSCloudAdapter(
        hass=MagicMock(),
        inverter=inv,
        min_soc_on_grid=11,
        api_min_soc=11,
        start=day.replace(hour=2),
        end=day.replace(hour=5),
    )
    adapter.set_groups(groups)
    hass = MagicMock()

    async def _run(func: Any, *args: Any) -> Any:
        return func(*args)

    hass.async_add_executor_job = _run
    await adapter.apply_mode(hass, CHARGE, power_w=1234, fd_soc=100)
    power = {
        g["startHour"]: g["fdPwr"]
        for g in app.get_schedule()["groups"]
        if g["workMode"] == "ForceCharge"
    }
    assert power == {2: 1234, 12: 5000}
    assert inv.ledger.owns(ours)
    assert not inv.ledger.owns(_group(CHARGE, 12, 15))


class TestLedger:
    """Telling FoxESS's switching-off from the user's."""

    @staticmethod
    def _ledger(at: datetime.datetime) -> ScheduleLedger:
        ledger = ScheduleLedger()
        ledger.now = lambda: at
        return ledger

    @pytest.mark.parametrize(
        ("seen_on_at", "seen_off_at", "expected"),
        [
            (15, 20, 1),  # its window ended in between: FoxESS did it
            (10, 11, 0),  # nothing ended: the user did it
            (17, 18, 0),  # switched off during its window
        ],
    )
    def test_who_switched_it_off(
        self, seen_on_at: int, seen_off_at: int, expected: int
    ) -> None:
        day = datetime.datetime(2026, 12, 25)
        ledger = self._ledger(day.replace(hour=seen_on_at))
        ledger.observe([dict(_group(DISCHARGE, 16, 19))])
        ledger.now = lambda: day.replace(hour=seen_off_at)
        off = _group(DISCHARGE, 16, 19, enable=0)
        ledger.observe([dict(off)])
        assert ledger.enable_for(off) == expected

    def test_still_off_inside_its_window_means_the_user_did_it(self) -> None:
        """An evening first sight is ambiguous; the next window settles it."""
        off = _group(DISCHARGE, 16, 19, enable=0)
        ledger = self._ledger(datetime.datetime(2026, 12, 25, 20))
        ledger.observe([dict(off)])
        assert ledger.enable_for(off) == 1
        ledger.now = lambda: datetime.datetime(2026, 12, 26, 17)
        ledger.observe([dict(off)])
        assert ledger.enable_for(off) == 0

    def test_claim_is_dropped_once_the_group_is_gone(self) -> None:
        """Else a user's later group with the same window would look ours."""
        ledger = self._ledger(datetime.datetime(2026, 12, 25, 1))
        ledger.claim(_group(CHARGE, 2, 5))
        ledger.observe([])
        assert ledger.owns(_group(CHARGE, 2, 5)), "a read may lag the write"
        ledger.now = lambda: datetime.datetime(2026, 12, 25, 1, 11)
        ledger.observe([])
        assert not ledger.owns(_group(CHARGE, 2, 5))

    def test_survives_a_restart(self) -> None:
        ledger = self._ledger(datetime.datetime(2026, 12, 25, 1))
        ledger.claim(_group(CHARGE, 2, 5))
        ledger.observe([dict(_group(DISCHARGE, 16, 19, enable=0))])
        restored = self._ledger(datetime.datetime(2026, 12, 25, 1, 1))
        restored.load(ledger.to_dict())
        assert restored.owns(_group(CHARGE, 2, 5))
        assert restored.enable_for(_group(DISCHARGE, 16, 19, enable=0)) == 0

    def test_unreadable_record_is_discarded(self) -> None:
        ledger = ScheduleLedger()
        ledger.load({"claims": {"x": "not a date"}, "seen": {}})
        assert ledger.to_dict() == {"claims": {}, "seen": {}}


class TestPersistence:
    @pytest.fixture
    def stored(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
        disk: dict[str, Any] = {}
        store = MagicMock()
        store.async_load = AsyncMock(side_effect=lambda: dict(disk) or None)
        store.async_save = AsyncMock(side_effect=disk.update)
        monkeypatch.setattr(
            "custom_components.foxess_control._schedule_ownership.ownership_store",
            lambda hass, serial: store,
        )
        return disk

    @pytest.mark.asyncio
    async def test_upgrade_adopts_the_running_sessions_group_only(
        self, app: Inverter, inv: Inverter, stored: dict[str, Any]
    ) -> None:
        """Else a session begun before the upgrade is never torn down (P-001)."""
        app.set_schedule([_group(DISCHARGE, 17, 18), _group(CHARGE, 2, 5)])
        session = {
            "start_hour": 17,
            "start_minute": 0,
            "end_hour": 20,
            "end_minute": 0,
            "discharging_started": True,
        }
        hass = MagicMock()

        async def _run(func: Any, *args: Any) -> Any:
            return func(*args)

        hass.async_add_executor_job = _run
        sessions = MagicMock()
        sessions.async_load = AsyncMock(return_value={"smart_discharge": session})
        await async_setup_ownership(hass, inv, sessions)
        assert inv.ledger.owns(_group(DISCHARGE, 17, 18))
        assert not inv.ledger.owns(_group(CHARGE, 2, 5))
        assert stored["claims"]

        # The next start reads the record back rather than adopting again.
        again = Inverter(inv.client, "SIM0001")
        await async_setup_ownership(hass, again, MagicMock())
        assert again.ledger.owns(_group(DISCHARGE, 17, 18))


@pytest.mark.asyncio
async def test_two_inverters_keep_separate_records(
    foxess_sim: Any, tmp_path: Any
) -> None:
    """With one shared record, each inverter's save dropped the other's."""
    hass = HomeAssistant(str(tmp_path))
    try:
        client = FoxESSClient("k", base_url=foxess_sim.url)
        sessions: Any = MagicMock()
        sessions.async_load = AsyncMock(return_value={})
        first, second = Inverter(client, "SN-A"), Inverter(client, "SN-B")
        for inverter in (first, second):
            await async_setup_ownership(hass, inverter, sessions)
        for inverter in (first, second):
            inverter.ledger.claim(_group(CHARGE, 2, 5))
            await asyncio.sleep(0)  # run the thread-safe callback
            await hass.async_block_till_done()
        for serial in ("SN-A", "SN-B"):
            restarted = Inverter(client, serial)
            await async_setup_ownership(hass, restarted, sessions)
            assert restarted.ledger.owns(_group(CHARGE, 2, 5)), serial
    finally:
        await hass.async_stop(force=True)


def test_unowned_groups_are_listed_in_a_repair(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = MagicMock()
    monkeypatch.setattr(
        "custom_components.foxess_control._schedule_ownership.ir", registry
    )
    report_unowned_groups(MagicMock(), [dict(_group(CHARGE, 2, 5))])
    placeholders = registry.async_create_issue.call_args.kwargs[
        "translation_placeholders"
    ]
    assert placeholders == {"groups": "- ForceCharge 02:00-05:00"}
    report_unowned_groups(MagicMock(), [])
    registry.async_delete_issue.assert_called_once()


def test_an_empty_schedule_reply_does_not_forget_our_groups(
    foxess_sim: Any, inv: Inverter
) -> None:
    """FoxESS sometimes answers ``null``; that says nothing about our groups."""
    ours = _group(DISCHARGE, 16, 19)
    _start(inv, ours, DISCHARGE)
    assert inv.ledger.owns(ours)

    inv.ledger.now = lambda: datetime.datetime(2026, 12, 25, 2, 0)
    foxess_sim.fault("null_schedule", count=1)
    assert inv.get_schedule()["groups"] == []

    assert inv.ledger.owns(ours)
