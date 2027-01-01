"""Control through foxess-local, against the simulated gateway (D-075, C-028).

Everything here goes over real HTTP to the simulator's ``/api/v1``, whose
``PUT /schedule`` refuses a stale ``revision``, rations writes and keeps a
slot's fields the way the gateway does.
"""

from __future__ import annotations

import asyncio
import datetime
import threading
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
import pytest_asyncio
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError

from custom_components.foxess_control import _register_services
from custom_components.foxess_control.const import DOMAIN
from custom_components.foxess_control.foxess import WorkMode
from custom_components.foxess_control.foxess.local_client import (
    FoxESSLocalClient,
    GatewayBudgetError,
    GatewayCommandError,
    GatewayRefusedError,
    GatewayTransientError,
    ScheduleChangedError,
)
from custom_components.foxess_control.foxess.local_schedule import (
    groups_from_gateway,
)
from custom_components.foxess_control.foxess_adapter import FoxESSLocalAdapter
from custom_components.foxess_control.local_backend import (
    LocalScheduleBackend,
    async_ready_for_recovery,
    estimate_max_power_w,
)
from custom_components.foxess_control.smart_battery.adapter import (
    ControlRefusedError,
    WriteBudgetExhaustedError,
)
from tests.conftest import _get_handler
from tests.test_services import _make_call, _make_hass

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator

    from tests.conftest import SimulatorHandle

NOON = datetime.datetime(2026, 12, 30, 12, 0, tzinfo=datetime.UTC)


def _group(mode: str, start: str, end: str, power: int = 3000) -> dict[str, Any]:
    return {
        "enable": 1,
        "startHour": int(start[:2]),
        "startMinute": int(start[3:]),
        "endHour": int(end[:2]),
        "endMinute": int(end[3:]),
        "workMode": mode,
        "minSocOnGrid": 15,
        "fdSoc": 20,
        "fdPwr": power,
    }


DISCHARGE = _group("ForceDischarge", "17:00", "19:00")


def _slot(index: int, **over: Any) -> dict[str, Any]:
    return {
        "index": index,
        "enabled": bool(over),
        "start": "00:00",
        "end": "00:00",
        "work_mode": "self-use",
        "max_soc_pct": 100,
        "min_soc_on_grid_pct": 10,
        "fd_soc_pct": 10,
        "fd_pwr_w": 0,
        **over,
    }


# What an owner's table may hold: a charge with its own limits, and the
# all-day group that runs outside every other window.
OWNER_CHARGE = _slot(
    2,
    start="01:00",
    end="05:29",
    work_mode="force-charge",
    fd_soc_pct=90,
    fd_pwr_w=6000,
    import_limit_w=4000,
    export_limit_w=100000,
    after_cutoff="standby",
    pv=False,
)
ALL_DAY = _slot(8, start="00:00", end="23:59", min_soc_on_grid_pct=35)


@pytest.fixture(autouse=True)
def issues() -> Generator[MagicMock]:
    """The issue registry, shared by both modules that raise repairs."""
    with (
        patch("custom_components.foxess_control.local_backend.ir") as registry,
        patch("custom_components.foxess_control.foxess_adapter.async_create_issue"),
        patch("custom_components.foxess_control.foxess_adapter.async_delete_issue"),
    ):
        yield registry


@pytest.fixture
def sim(foxess_sim: SimulatorHandle) -> SimulatorHandle:
    foxess_sim.set(
        fuzzing=False,
        local_gateway_token="fl_tok",
        soc=80.0,
        load_kw=0.5,
        solar_kw=0.0,
        sim_time=NOON.isoformat(),
    )
    return foxess_sim


@pytest_asyncio.fixture  # type: ignore[untyped-decorator]
async def client(sim: SimulatorHandle) -> AsyncGenerator[FoxESSLocalClient]:
    async with aiohttp.ClientSession() as session:
        yield FoxESSLocalClient(session, sim.url, "fl_tok")


def _hass_on_this_loop() -> MagicMock:
    hass = _make_hass(
        battery_capacity_kwh=10.0,
        coordinator_data={"SoC": 80.0, "loadsPower": 0.5, "pvPower": 0.0},
    )
    loop = asyncio.get_running_loop()
    hass.loop = loop
    hass.loop_thread_id = threading.get_ident()
    hass.async_add_executor_job = lambda fn, *a: loop.run_in_executor(None, fn, *a)
    return hass


@pytest_asyncio.fixture  # type: ignore[untyped-decorator]
async def backend(client: FoxESSLocalClient) -> LocalScheduleBackend:
    hass = _hass_on_this_loop()
    result = LocalScheduleBackend(hass, client, "SIM0001")
    result.ledger.now = lambda: NOON
    hass.data[DOMAIN].entries["entry1"].inverter = result
    return result


async def _table(client: FoxESSLocalClient) -> list[dict[str, Any]]:
    schedule: dict[str, Any] = (await client.get_state())["schedule"]
    return [g for g in schedule["groups"] if g["enabled"]]


async def _owner_writes(client: FoxESSLocalClient, *groups: dict[str, Any]) -> None:
    """The owner changes the table from the gateway's own page."""
    held = (await client.get_state())["schedule"]
    by_slot = {g["index"]: g for g in groups}
    await client.put_schedule(
        [by_slot.get(i) or _slot(i) for i in range(1, 9)],
        enabled=True,
        revision=held["revision"],
    )


async def _writes_left(client: FoxESSLocalClient) -> int:
    left: int = (await client.get_state())["write_budget"]["schedule"]["remaining"]
    return left


class TestOwnersGroups:
    @pytest.mark.asyncio
    async def test_a_session_leaves_the_table_as_it_found_it(
        self, backend: LocalScheduleBackend, client: FoxESSLocalClient
    ) -> None:
        await _owner_writes(client, OWNER_CHARGE, ALL_DAY)

        placed = await backend.async_place(DISCHARGE, force=False)
        assert backend.ledger.owns(placed)
        during = await _table(client)
        assert [g["index"] for g in during] == [1, 2, 8]
        assert during[1:] == [OWNER_CHARGE, ALL_DAY]

        assert await backend.async_remove(WorkMode.FORCE_DISCHARGE) is False
        assert await _table(client) == [OWNER_CHARGE, ALL_DAY]

    @pytest.mark.asyncio
    async def test_a_change_while_we_write_is_merged_not_undone(
        self, backend: LocalScheduleBackend, client: FoxESSLocalClient
    ) -> None:
        put = client.put_schedule

        async def owner_first(*args: Any, **kwargs: Any) -> dict[str, Any]:
            client.put_schedule = put  # type: ignore[method-assign]
            await _owner_writes(client, OWNER_CHARGE)
            return await put(*args, **kwargs)

        client.put_schedule = owner_first  # type: ignore[method-assign]
        await backend.async_place(DISCHARGE, force=False)
        assert [g["work_mode"] for g in await _table(client)] == [
            "force-discharge",
            "force-charge",
        ]

    @pytest.mark.asyncio
    async def test_a_table_that_never_settles_fails_after_three_tries(
        self, backend: LocalScheduleBackend, client: FoxESSLocalClient
    ) -> None:
        client.put_schedule = AsyncMock(  # type: ignore[method-assign]
            side_effect=ScheduleChangedError("changed", code="schedule_changed")
        )
        with pytest.raises(ScheduleChangedError):
            await backend.async_place(DISCHARGE, force=False)
        assert client.put_schedule.await_count == 3

    @pytest.mark.asyncio
    async def test_an_overlap_is_a_conflict_unless_replacing(
        self, backend: LocalScheduleBackend, client: FoxESSLocalClient
    ) -> None:
        clash = {**OWNER_CHARGE, "start": "18:00", "end": "20:00"}
        await _owner_writes(client, clash)
        with pytest.raises(ServiceValidationError) as excinfo:
            await backend.async_place(DISCHARGE, force=False)
        assert excinfo.value.translation_key == "schedule_conflict"
        assert await _table(client) == [clash]

        await backend.async_place(DISCHARGE, force=True)
        assert [g["work_mode"] for g in await _table(client)] == ["force-discharge"]

    @pytest.mark.asyncio
    async def test_an_unmanaged_mode_blocks_a_session_but_not_its_end(
        self, backend: LocalScheduleBackend, client: FoxESSLocalClient
    ) -> None:
        """C-018 on the way in; an override must always come off (P-001)."""
        await backend.async_place(DISCHARGE, force=False)
        ours = (await _table(client))[0]
        shaving = _slot(3, start="08:00", end="10:00", work_mode="peak-shaving")
        await _owner_writes(client, ours, shaving)

        with pytest.raises(ServiceValidationError) as excinfo:
            await backend.async_place({**DISCHARGE, "fdPwr": 4000}, force=False)
        assert excinfo.value.translation_key == "unmanaged_work_mode"

        await backend.async_remove(WorkMode.FORCE_DISCHARGE)
        assert [g["work_mode"] for g in await _table(client)] == ["peak-shaving"]

    @pytest.mark.asyncio
    async def test_clear_takes_every_override_but_not_the_background(
        self, backend: LocalScheduleBackend, client: FoxESSLocalClient
    ) -> None:
        await _owner_writes(client, OWNER_CHARGE, ALL_DAY)
        await backend.async_place(DISCHARGE, force=False)
        await backend.async_clear("ForceDischarge")
        assert await _table(client) == [OWNER_CHARGE, ALL_DAY]
        await backend.async_clear(None)
        assert await _table(client) == [ALL_DAY]

    @pytest.mark.asyncio
    async def test_the_scheduler_goes_off_again_if_we_turned_it_on(
        self, backend: LocalScheduleBackend, client: FoxESSLocalClient
    ) -> None:
        """Left on, it would run groups their owner had switched off."""
        await _owner_writes(client, OWNER_CHARGE)
        await backend.async_set_scheduler_enabled(False)
        await backend.async_place(DISCHARGE, force=False)
        assert (await client.get_state())["schedule"]["enabled"] is True
        # As after a restart in between.
        backend.ledger.load(backend.ledger.to_dict())
        await backend.async_remove(WorkMode.FORCE_DISCHARGE)
        assert (await client.get_state())["schedule"]["enabled"] is False
        assert await _table(client) == [OWNER_CHARGE]


class TestFailedWrites:
    @pytest.mark.asyncio
    async def test_a_write_that_landed_unconfirmed_is_not_a_failure(
        self,
        backend: LocalScheduleBackend,
        client: FoxESSLocalClient,
        sim: SimulatorHandle,
    ) -> None:
        sim.set(local_gateway_write_fault="timeout")
        await backend.async_place(DISCHARGE, force=False)
        assert len(await _table(client)) == 1
        assert await _writes_left(client) == 9

    @pytest.mark.asyncio
    async def test_a_group_left_by_a_half_landed_write_is_taken_off_later(
        self,
        backend: LocalScheduleBackend,
        client: FoxESSLocalClient,
        sim: SimulatorHandle,
    ) -> None:
        """It would run every day until removed."""
        sim.set(local_gateway_write_fault="partial")
        with pytest.raises(GatewayCommandError):
            await backend.async_place(DISCHARGE, force=False)
        assert len(await _table(client)) == 1

        sim.set(local_gateway_write_fault=None)
        await backend.async_retry_cleanup()
        assert await _table(client) == []
        assert backend._hass.data[DOMAIN].pending_override_cleanup is None

    @pytest.mark.asyncio
    async def test_cleanup_leaves_the_group_of_a_session_that_is_running(
        self, backend: LocalScheduleBackend, client: FoxESSLocalClient
    ) -> None:
        dd = backend._hass.data[DOMAIN]
        await backend.async_place(DISCHARGE, force=False)
        dd.pending_override_cleanup = {"mode": "ForceDischarge"}
        dd.smart_discharge_state = {"discharging_started": True}
        await backend.async_retry_cleanup()
        assert len(await _table(client)) == 1

    @pytest.mark.asyncio
    async def test_a_refused_cleanup_names_the_group_and_keeps_trying(
        self,
        backend: LocalScheduleBackend,
        client: FoxESSLocalClient,
        sim: SimulatorHandle,
        issues: MagicMock,
    ) -> None:
        dd = backend._hass.data[DOMAIN]
        await backend.async_place(DISCHARGE, force=False)
        dd.pending_override_cleanup = {"mode": "ForceDischarge"}
        sim.set(local_gateway_role="read-only")
        await backend.async_retry_cleanup()
        reported = issues.async_create_issue.call_args.kwargs
        assert reported["translation_key"] == "local_group_left"
        assert "17:00-19:00" in reported["translation_placeholders"]["groups"]

        sim.set(local_gateway_role="standard")
        await backend.async_retry_cleanup()
        assert await _table(client) == []

    @pytest.mark.asyncio
    async def test_nothing_is_written_before_the_gateway_has_read_the_table(
        self,
        backend: LocalScheduleBackend,
        client: FoxESSLocalClient,
        sim: SimulatorHandle,
    ) -> None:
        sim.set(local_gateway_schedule_read=False)
        with pytest.raises(GatewayTransientError):
            await backend.async_place(DISCHARGE, force=False)
        store = MagicMock(async_load=AsyncMock(return_value={"smart_charge": {}}))
        with pytest.raises(ConfigEntryNotReady):
            await async_ready_for_recovery(backend, store)
        store.async_load.return_value = {"taper_profile": {}}
        await async_ready_for_recovery(backend, store)

        sim.set(local_gateway_schedule_read=True)
        assert await _table(client) == []
        await backend.async_place(DISCHARGE, force=False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("setup", "repair"),
        [
            ({"local_gateway_version": "v0.11.0"}, "local_gateway_too_old"),
            (
                {"local_gateway_refusal": "write_unsupported"},
                "local_write_unsupported",
            ),
            ({"local_gateway_refusal": "write_unverified"}, "local_write_unverified"),
            ({"local_gateway_refusal": "checks_failing"}, "local_checks_failing"),
            ({"local_gateway_role": "read-only"}, "local_token_role"),
        ],
    )
    async def test_a_refusal_says_what_to_do_until_it_is_solved(
        self,
        backend: LocalScheduleBackend,
        sim: SimulatorHandle,
        issues: MagicMock,
        setup: dict[str, Any],
        repair: str,
    ) -> None:
        sim.set(**setup)
        with pytest.raises(GatewayRefusedError):
            await backend.async_place(DISCHARGE, force=False)
        assert issues.async_create_issue.call_args.kwargs["translation_key"] == repair

        sim.set(
            local_gateway_version="v0.12.0",
            local_gateway_refusal=None,
            local_gateway_role="standard",
        )
        await backend.async_place(DISCHARGE, force=False)
        assert issues.async_delete_issue.call_args.args[2] == "local_control_refused"


class TestPowerLimit:
    @pytest.mark.asyncio
    async def test_our_group_is_clamped_to_the_declared_maximum(
        self,
        backend: LocalScheduleBackend,
        client: FoxESSLocalClient,
        sim: SimulatorHandle,
    ) -> None:
        sim.set(local_gateway_max_power_w=5000)
        await backend.async_get_schedule()
        await backend.async_place({**DISCHARGE, "fdPwr": 9000}, force=False)
        assert (await _table(client))[0]["fd_pwr_w"] == 5000

    @pytest.mark.asyncio
    async def test_a_refused_estimate_is_explained(
        self,
        backend: LocalScheduleBackend,
        sim: SimulatorHandle,
        issues: MagicMock,
    ) -> None:
        sim.set(
            local_gateway_max_power_w=None,
            device_type="H1-5.0",
            local_gateway_write_fault="refused",
        )
        with pytest.raises(GatewayCommandError):
            await backend.async_place(DISCHARGE, force=False)
        reported = issues.async_create_issue.call_args.kwargs
        assert reported["translation_key"] == "local_power_refused"
        assert reported["translation_placeholders"]["power"] == "5250"

    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("KH10", 10500),
            ("KH9.9", 10395),
            ("H1-5.0", 5250),
            ("H3-12.0-Smart", 10500),
            ("", 10500),
            ("unknown", 10500),
        ],
    )
    def test_estimate_from_the_model_name(self, model: str, expected: int) -> None:
        assert estimate_max_power_w(model) == expected


class TestCallersInTheExecutor:
    @pytest.mark.asyncio
    async def test_the_inverter_shaped_methods_work_from_a_thread(
        self, backend: LocalScheduleBackend, client: FoxESSLocalClient
    ) -> None:
        from custom_components.foxess_control import _has_matching_schedule_group

        run = backend._hass.async_add_executor_job
        await backend.async_place(DISCHARGE, force=False)
        assert await run(
            _has_matching_schedule_group, backend, WorkMode.FORCE_DISCHARGE, 19, 0
        )
        await run(backend.remove_mode, WorkMode.FORCE_DISCHARGE)
        assert await _table(client) == []

    @pytest.mark.asyncio
    async def test_blocking_the_event_loop_is_refused(
        self, backend: LocalScheduleBackend
    ) -> None:
        with pytest.raises(RuntimeError, match="event loop"):
            backend.get_schedule()


class TestSessionAdapter:
    """What reaches the gateway from a session's ticks."""

    @pytest.fixture
    def clock(self) -> Generator[MagicMock]:
        """Now, for the adapter and the safe horizon."""
        path = "custom_components.foxess_control.foxess_adapter.dt_util.now"
        with patch(path, return_value=NOON) as now:
            yield now

    @pytest.fixture
    def horizon(self) -> Generator[MagicMock]:
        path = (
            "custom_components.foxess_control.foxess_adapter.compute_safe_schedule_end"
        )
        with patch(path, return_value=NOON + datetime.timedelta(hours=1)) as end:
            yield end

    def _adapter(self, backend: LocalScheduleBackend) -> FoxESSLocalAdapter:
        return FoxESSLocalAdapter(
            backend=backend,
            hass=backend._hass,
            min_soc_on_grid=15,
            api_min_soc=11,
            start=NOON,
            end=NOON + datetime.timedelta(hours=4),
            capacity_kwh=10.0,
            soc_getter=lambda: 80.0,
        )

    @pytest.mark.asyncio
    async def test_the_horizon_is_written_only_when_it_matters(
        self,
        backend: LocalScheduleBackend,
        client: FoxESSLocalClient,
        clock: MagicMock,
        horizon: MagicMock,
    ) -> None:
        adapter = self._adapter(backend)

        async def tick(minute: int, safe_end: int, power: int = 3000) -> str:
            clock.return_value = NOON + datetime.timedelta(minutes=minute)
            horizon.return_value = NOON + datetime.timedelta(minutes=safe_end)
            await adapter.apply_mode(
                backend._hass, WorkMode.FORCE_DISCHARGE, power, fd_soc=20
            )
            (group,) = await _table(client)
            return f"{group['start']}-{group['end']} {group['fd_pwr_w']}"

        assert await tick(0, 60) == "12:00-13:00 3000"
        # Later, but the group lasts a while yet.
        assert await tick(30, 70) == "12:00-13:00 3000"
        # A little earlier is within the margin; much earlier is not.
        assert await tick(31, 56) == "12:00-13:00 3000"
        assert await tick(32, 50) == "12:00-12:50 3000"
        # About to run out.
        assert await tick(41, 58) == "12:00-12:58 3000"
        # A new power is written at once, with the horizon that goes with it.
        assert await tick(42, 90, 2000) == "12:00-13:30 2000"
        assert await _writes_left(client) == 6

    @pytest.mark.asyncio
    async def test_a_group_the_owner_deleted_is_put_back(
        self,
        backend: LocalScheduleBackend,
        client: FoxESSLocalClient,
        clock: MagicMock,
        horizon: MagicMock,
    ) -> None:
        adapter = self._adapter(backend)
        await adapter.apply_mode(backend._hass, WorkMode.FORCE_DISCHARGE, 3000)
        await _owner_writes(client, OWNER_CHARGE)
        backend.observe_state(await client.get_state())
        await adapter.apply_mode(backend._hass, WorkMode.FORCE_DISCHARGE, 3000)
        assert [g["work_mode"] for g in await _table(client)] == [
            "force-discharge",
            "force-charge",
        ]

    @pytest.mark.asyncio
    async def test_a_horizon_is_not_renewed_from_the_reserve(
        self,
        backend: LocalScheduleBackend,
        client: FoxESSLocalClient,
        sim: SimulatorHandle,
        clock: MagicMock,
        horizon: MagicMock,
    ) -> None:
        sim.set(local_gateway_budget_limit=3)
        adapter = self._adapter(backend)
        await adapter.apply_mode(backend._hass, WorkMode.FORCE_DISCHARGE, 3000)
        clock.return_value = NOON + datetime.timedelta(minutes=55)
        horizon.return_value = NOON + datetime.timedelta(minutes=90)
        await adapter.apply_mode(backend._hass, WorkMode.FORCE_DISCHARGE, 3000)
        assert await _writes_left(client) == 2

    @pytest.mark.asyncio
    async def test_self_use_within_a_session_removes_the_group(
        self,
        backend: LocalScheduleBackend,
        client: FoxESSLocalClient,
        clock: MagicMock,
        horizon: MagicMock,
    ) -> None:
        adapter = self._adapter(backend)
        await adapter.apply_mode(backend._hass, WorkMode.FORCE_DISCHARGE, 3000)
        await adapter.apply_mode(backend._hass, WorkMode.SELF_USE, 0)
        assert await _table(client) == []

    @pytest.mark.asyncio
    async def test_the_listeners_learn_why_a_write_failed(
        self,
        backend: LocalScheduleBackend,
        sim: SimulatorHandle,
        clock: MagicMock,
        horizon: MagicMock,
    ) -> None:
        adapter = self._adapter(backend)
        sim.set(local_gateway_budget_limit=0)
        with pytest.raises(WriteBudgetExhaustedError):
            await adapter.apply_mode(backend._hass, WorkMode.FORCE_DISCHARGE, 3000)
        budget = adapter.write_budget()
        assert budget is not None
        assert budget.remaining == 0

        sim.set(local_gateway_refusal="write_unverified")
        with pytest.raises(ControlRefusedError):
            await adapter.apply_mode(backend._hass, WorkMode.FORCE_DISCHARGE, 3000)


class TestActions:
    """The services, from the call to the table on the inverter."""

    async def _call(
        self, backend: LocalScheduleBackend, service: str, data: dict[str, Any]
    ) -> None:
        hass: Any = backend._hass
        listeners = "custom_components.foxess_control.smart_battery.listeners"
        services = "custom_components.foxess_control.smart_battery.services"
        _register_services(hass)
        with (
            patch(f"{listeners}.dt_util.now", return_value=NOON),
            patch(f"{services}.dt_util.now", return_value=NOON),
            patch(f"{listeners}.async_track_point_in_time", return_value=MagicMock()),
            patch(f"{listeners}.async_track_time_interval", return_value=MagicMock()),
            patch(
                "custom_components.foxess_control.async_track_time_interval",
                return_value=MagicMock(),
            ),
        ):
            await _get_handler(hass, service)(_make_call(data))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("service", "mode", "start", "window"),
        [
            # The inverter waits for the start; 02:00 is tomorrow's (#61).
            ("force_charge", "force-charge", (15, 0), ("15:00", "16:00")),
            ("force_discharge", "force-discharge", (2, 0), ("02:00", "03:00")),
            ("feedin", "feed-in", (15, 0), ("15:00", "16:00")),
            ("backup", "backup", (2, 0), ("02:00", "03:00")),
        ],
    )
    async def test_a_later_window_is_left_to_the_inverter(
        self,
        backend: LocalScheduleBackend,
        client: FoxESSLocalClient,
        service: str,
        mode: str,
        start: tuple[int, int],
        window: tuple[str, str],
    ) -> None:
        await self._call(
            backend,
            service,
            {
                "duration": datetime.timedelta(hours=1),
                "start_time": datetime.time(*start),
            },
        )
        (group,) = await _table(client)
        assert (group["work_mode"], group["start"], group["end"]) == (mode, *window)

    @pytest.mark.asyncio
    async def test_clear_overrides_ends_the_session_and_its_group(
        self, backend: LocalScheduleBackend, client: FoxESSLocalClient
    ) -> None:
        await _owner_writes(client, ALL_DAY)
        await self._call(
            backend, "force_charge", {"duration": datetime.timedelta(hours=1)}
        )
        dd = backend._hass.data[DOMAIN]
        assert dd.smart_charge_state is not None
        await self._call(backend, "clear_overrides", {})
        assert dd.smart_charge_state is None
        assert await _table(client) == [ALL_DAY]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("service", ["smart_discharge", "smart_charge"])
    async def test_a_deferred_session_is_refused_before_it_is_recorded(
        self, backend: LocalScheduleBackend, sim: SimulatorHandle, service: str
    ) -> None:
        """Nothing is written yet at a deferred start, so the refusal would
        otherwise come hours later, with nobody there to see it (C-020)."""
        sim.set(local_gateway_version="v0.11.0")
        data: dict[str, Any] = {
            "start_time": datetime.time(12, 0),
            "end_time": datetime.time(16, 0),
        }
        data.update(
            {"min_soc": 10} if service == "smart_discharge" else {"target_soc": 90}
        )
        with pytest.raises(ServiceValidationError) as excinfo:
            await self._call(backend, service, data)
        assert excinfo.value.translation_key == "local_control_refused"
        dd = backend._hass.data[DOMAIN]
        assert dd.smart_discharge_state is None
        assert dd.smart_charge_state is None

    @pytest.mark.asyncio
    async def test_a_spent_budget_says_when_to_try_again(
        self, backend: LocalScheduleBackend, sim: SimulatorHandle
    ) -> None:
        sim.set(local_gateway_budget_limit=1)
        hour = datetime.timedelta(hours=1)
        await self._call(backend, "feedin", {"duration": hour})
        with pytest.raises(Exception, match="write_budget") as excinfo:
            await self._call(backend, "feedin", {"duration": hour * 2})
        assert isinstance(excinfo.value.__cause__, GatewayBudgetError)
        assert excinfo.value.translation_key == "local_write_budget"  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_disable_scheduler_releases_the_inverter(
        self, backend: LocalScheduleBackend, client: FoxESSLocalClient
    ) -> None:
        await _owner_writes(client, OWNER_CHARGE)
        await self._call(backend, "disable_scheduler", {})
        schedule = (await client.get_state())["schedule"]
        assert schedule["enabled"] is False
        assert [g["workMode"] for g in groups_from_gateway(schedule)] == ["ForceCharge"]
