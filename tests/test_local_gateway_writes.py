"""foxess-local writes: client, errors and version check over real HTTP (C-028)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import aiohttp
import pytest
import pytest_asyncio

from custom_components.foxess_control.foxess.local_client import (
    FoxESSLocalClient,
    GatewayBudgetError,
    GatewayCommandError,
    GatewayRefusedError,
    GatewayTransientError,
    LocalGatewayError,
    ScheduleChangedError,
    supports_control,
)
from custom_components.foxess_control.foxess.local_schedule import (
    groups_from_gateway,
    groups_to_gateway,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from tests.conftest import SimulatorHandle

DISCHARGE = {
    "enable": 1,
    "startHour": 17,
    "startMinute": 0,
    "endHour": 19,
    "endMinute": 0,
    "workMode": "ForceDischarge",
    "minSocOnGrid": 15,
    "fdSoc": 20,
    "fdPwr": 3000,
}
CHARGE = {**DISCHARGE, "workMode": "ForceCharge", "startHour": 1, "endHour": 5}


@pytest.fixture
def sim(foxess_sim: SimulatorHandle) -> SimulatorHandle:
    foxess_sim.set(fuzzing=False, local_gateway_token="fl_tok")
    return foxess_sim


@pytest_asyncio.fixture  # type: ignore[untyped-decorator]
async def client(sim: SimulatorHandle) -> AsyncGenerator[FoxESSLocalClient]:
    async with aiohttp.ClientSession() as session:
        yield FoxESSLocalClient(session, sim.url, "fl_tok")


async def _write(
    client: FoxESSLocalClient, *groups: dict[str, Any], revision: str | None = None
) -> dict[str, Any]:
    held = (await client.get_state())["schedule"]
    return await client.put_schedule(
        groups_to_gateway(list(groups), held),
        enabled=True,
        revision=revision or held["revision"],
    )


async def _budget(client: FoxESSLocalClient, setting: str = "schedule") -> int:
    remaining: int = (await client.get_state())["write_budget"][setting]["remaining"]
    return remaining


class TestSchedule:
    @pytest.mark.asyncio
    async def test_the_answer_is_the_table_the_inverter_holds(
        self, client: FoxESSLocalClient, sim: SimulatorHandle
    ) -> None:
        answer = await _write(client, DISCHARGE)
        assert groups_from_gateway(answer) == [{**DISCHARGE, "maxSoc": 100}]
        assert (await client.get_state())["schedule"] == answer
        assert sim.state()["schedule_groups"] == [DISCHARGE]
        assert await _budget(client) == 9

    @pytest.mark.asyncio
    async def test_the_answers_revision_serves_the_next_write(
        self, client: FoxESSLocalClient
    ) -> None:
        first = await _write(client, DISCHARGE)
        groups = groups_to_gateway([{**DISCHARGE, "fdPwr": 4000}], first)
        second = await client.put_schedule(
            groups, enabled=True, revision=first["revision"]
        )
        assert second["groups"][0]["fd_pwr_w"] == 4000
        assert second["revision"] != first["revision"]

    @pytest.mark.asyncio
    async def test_a_change_since_the_read_is_not_overwritten(
        self, client: FoxESSLocalClient
    ) -> None:
        stale = (await client.get_state())["schedule"]
        await _write(client, CHARGE)  # the owner, meanwhile
        with pytest.raises(ScheduleChangedError):
            await client.put_schedule(
                groups_to_gateway([DISCHARGE], stale),
                enabled=True,
                revision=stale["revision"],
            )
        held = (await client.get_state())["schedule"]
        assert [g["workMode"] for g in groups_from_gateway(held)] == ["ForceCharge"]
        assert await _budget(client) == 9

    @pytest.mark.asyncio
    async def test_a_slot_does_not_pass_its_limits_to_a_new_group(
        self, client: FoxESSLocalClient
    ) -> None:
        """A previous owner's zero export limit would stop our discharge."""
        held = (await client.get_state())["schedule"]
        blocked = groups_to_gateway([{**DISCHARGE, "workMode": "SelfUse"}], held)
        blocked[0]["export_limit_w"] = 0
        first = await client.put_schedule(
            blocked, enabled=True, revision=held["revision"]
        )
        assert first["groups"][0]["export_limit_w"] == 0
        answer = await _write(client, DISCHARGE)
        assert answer["groups"][0]["export_limit_w"] == 100000


class TestFailures:
    @pytest.mark.asyncio
    async def test_a_partial_write_says_so_and_shows_in_the_table(
        self, client: FoxESSLocalClient, sim: SimulatorHandle
    ) -> None:
        sim.set(local_gateway_write_fault="partial")
        with pytest.raises(GatewayCommandError) as excinfo:
            await _write(client, CHARGE, DISCHARGE)
        assert excinfo.value.status == 502
        assert excinfo.value.applied == "partial"
        assert excinfo.value.inverter_exception == 3
        held = (await client.get_state())["schedule"]
        assert [g["workMode"] for g in groups_from_gateway(held)] == ["ForceCharge"]

    @pytest.mark.asyncio
    async def test_a_refusal_by_the_inverter_applies_nothing(
        self, client: FoxESSLocalClient, sim: SimulatorHandle
    ) -> None:
        sim.set(local_gateway_write_fault="refused")
        with pytest.raises(GatewayCommandError) as excinfo:
            await _write(client, DISCHARGE)
        assert excinfo.value.applied == "no"
        assert groups_from_gateway((await client.get_state())["schedule"]) == []

    @pytest.mark.asyncio
    async def test_an_unconfirmed_write_can_be_repeated(
        self, client: FoxESSLocalClient, sim: SimulatorHandle
    ) -> None:
        held = (await client.get_state())["schedule"]
        groups = groups_to_gateway([DISCHARGE], held)
        sim.set(local_gateway_write_fault="timeout")
        with pytest.raises(GatewayCommandError) as excinfo:
            await client.put_schedule(groups, enabled=True, revision=held["revision"])
        assert excinfo.value.status == 504
        assert excinfo.value.applied == "unknown"
        sim.set(local_gateway_write_fault=None)
        answer = await client.put_schedule(
            groups, enabled=True, revision=held["revision"]
        )
        assert answer["groups"][0]["enabled"] is True
        assert await _budget(client) == 9

    @pytest.mark.asyncio
    async def test_the_budget_runs_out_and_refills(
        self, client: FoxESSLocalClient, sim: SimulatorHandle
    ) -> None:
        sim.set(local_gateway_budget_limit=1, sim_time="2026-12-30T12:00:00+00:00")
        await _write(client, DISCHARGE)
        with pytest.raises(GatewayBudgetError) as excinfo:
            await _write(client, CHARGE)
        free_at = excinfo.value.next_free_at
        assert free_at is not None
        assert free_at.isoformat().startswith("2026-12-30T12:06")
        sim.tick(361)
        await _write(client, CHARGE)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("setup", "error", "code"),
        [
            ({"local_gateway_refusal": c}, GatewayRefusedError, c)
            for c in ("write_unsupported", "write_unverified", "checks_failing")
        ]
        + [
            ({"local_gateway_refusal": c}, GatewayTransientError, c)
            for c in ("device_not_identified", "command_in_flight")
        ]
        + [
            (
                {"local_gateway_role": "read-only"},
                GatewayRefusedError,
                "insufficient_role",
            ),
            (
                {"local_gateway_online": False},
                GatewayTransientError,
                "inverter_offline",
            ),
        ],
    )
    async def test_refusals_and_passing_conditions_are_told_apart(
        self,
        client: FoxESSLocalClient,
        sim: SimulatorHandle,
        setup: dict[str, Any],
        error: type[LocalGatewayError],
        code: str,
    ) -> None:
        sim.set(**setup)
        with pytest.raises(error) as excinfo:
            await _write(client, DISCHARGE)
        assert excinfo.value.code == code
        assert await _budget(client) == 10

    @pytest.mark.asyncio
    async def test_an_overlap_is_refused_as_a_plain_error(
        self, client: FoxESSLocalClient
    ) -> None:
        held = (await client.get_state())["schedule"]
        groups = groups_to_gateway([DISCHARGE], held)
        groups[1] = {**groups[0], "index": 2, "start": "18:00", "end": "20:00"}
        with pytest.raises(LocalGatewayError) as excinfo:
            await client.put_schedule(groups, enabled=True, revision=held["revision"])
        assert excinfo.value.code == "schedule_overlap"

    @pytest.mark.asyncio
    async def test_too_much_power_is_refused_unless_already_held(
        self, client: FoxESSLocalClient, sim: SimulatorHandle
    ) -> None:
        """An owner's group above the limit must not block our own edit."""
        await _write(client, {**CHARGE, "fdPwr": 8000})
        sim.set(local_gateway_max_power_w=5000)
        with pytest.raises(LocalGatewayError) as excinfo:
            await _write(client, {**CHARGE, "fdPwr": 5001})
        assert excinfo.value.code == "invalid_value"
        assert await _budget(client) == 9

        held = (await client.get_state())["schedule"]
        answer = await _write(client, *groups_from_gateway(held), DISCHARGE)
        assert [g["fd_pwr_w"] for g in answer["groups"][:2]] == [8000, 3000]

    @pytest.mark.asyncio
    async def test_no_revision_until_the_table_has_been_read(
        self, client: FoxESSLocalClient, sim: SimulatorHandle
    ) -> None:
        sim.set(local_gateway_schedule_read=False)
        assert "revision" not in (await client.get_state())["schedule"]


class TestWorkMode:
    @pytest.mark.asyncio
    async def test_sets_the_base_mode_once(
        self, client: FoxESSLocalClient, sim: SimulatorHandle
    ) -> None:
        await client.put_work_mode("Feedin")
        await client.put_work_mode("Feedin")
        assert sim.state()["work_mode_direct"] == "Feedin"
        assert await _budget(client, "work_mode") == 9

    @pytest.mark.asyncio
    async def test_a_mode_the_register_lacks_is_refused(
        self, client: FoxESSLocalClient
    ) -> None:
        with pytest.raises(LocalGatewayError) as excinfo:
            await client.put_work_mode("Backup")
        assert excinfo.value.code == "invalid_value"


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("v0.12.0-rc.3", True),
        ("v0.12.0-rc.10", True),
        ("v0.12.0", True),
        ("0.12.1", True),
        ("v1.0.0-rc.1", True),
        ("v0.12.0-rc.3-5-gabc1234", True),
        ("v0.12.0-rc.2", False),
        ("v0.11.9", False),
        ("dev", False),
        ("", False),
        (None, False),
    ],
)
def test_control_needs_a_recent_enough_gateway(
    version: str | None, expected: bool
) -> None:
    assert supports_control(version) is expected
