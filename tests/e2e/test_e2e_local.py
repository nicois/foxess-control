"""E2E: the local gateway backend in a real Home Assistant (C-029).

A containerised HA loads a local-gateway config entry pointing at the
simulator's foxess-local ``/api/v1``: entities are populated from the
gateway, live values arrive over the event stream (well inside the 60 s
``/state`` poll), and sessions run through conditional schedule writes.

``connection_mode`` is pinned to ``"local"`` for this module only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import requests

from ._window import tight_window

if TYPE_CHECKING:
    from .conftest import SimulatorHandle
    from .ha_client import HAClient

pytestmark = pytest.mark.slow


@pytest.fixture(scope="module")
def connection_mode() -> str:
    return "local"


def _modes(sim: SimulatorHandle) -> set[str]:
    return {g["workMode"] for g in sim.state()["schedule_groups"]}


def _owner_group(sim: SimulatorHandle) -> dict[str, Any]:
    """Put a group on the inverter through the gateway, as its owner would.

    Returns it as the inverter reports it. Its window is on the other side of
    the day from the session's.
    """
    headers = {"Authorization": "Bearer e2e-local-token"}
    api = f"{sim.url}/api/v1"
    schedule = requests.get(f"{api}/state", headers=headers, timeout=10).json()[
        "schedule"
    ]
    morning = int(tight_window(10)[0][:2]) >= 12
    start, end = ("03:00", "04:00") if morning else ("20:00", "21:00")
    schedule["groups"][4] |= {
        "enabled": True,
        "start": start,
        "end": end,
        "work_mode": "feed-in",
        "fd_pwr_w": 5000,
    }
    reply = requests.put(f"{api}/schedule", headers=headers, json=schedule, timeout=10)
    reply.raise_for_status()
    (group,) = sim.state()["schedule_groups"]
    owner: dict[str, Any] = group
    return owner


class TestLocalSensors:
    def test_entities_come_from_the_gateway(
        self, ha_e2e: HAClient, foxess_sim: SimulatorHandle
    ) -> None:
        ha_e2e.wait_for_state("sensor.foxess_data_freshness", "local", timeout_s=30)
        # Pinned rather than read back from the free-running model, whose
        # SoC drifts with the simulated load and could cross a rounding
        # boundary between the two reads (C-031).
        foxess_sim.set(fuzzing=False, soc=61.0)
        soc = ha_e2e.wait_for_numeric_state(
            "sensor.foxess_battery_soc", "eq", 61.0, timeout_s=30
        )
        assert soc == 61.0

    def test_live_values_arrive_over_the_event_stream(
        self, ha_e2e: HAClient, foxess_sim: SimulatorHandle
    ) -> None:
        """30 s is half the /state poll: only the stream can deliver it."""
        foxess_sim.set(soc=73.0)
        soc = ha_e2e.wait_for_numeric_state(
            "sensor.foxess_battery_soc", "eq", 73.0, timeout_s=30
        )
        assert soc == 73.0

    def test_lifetime_feed_in_counter(
        self, ha_e2e: HAClient, foxess_sim: SimulatorHandle
    ) -> None:
        foxess_sim.set(feedin_total_kwh=1234.5)
        value = ha_e2e.wait_for_numeric_state(
            "sensor.foxess_grid_feed_in_energy", "eq", 1234.5, timeout_s=30
        )
        assert value == 1234.5


class TestLocalControl:
    """The whole path: action, listener, gateway, simulated inverter."""

    def test_smart_charge_runs_and_is_cancelled(
        self, ha_e2e: HAClient, foxess_sim: SimulatorHandle
    ) -> None:
        owner = _owner_group(foxess_sim)
        foxess_sim.set(fuzzing=False, soc=20.0, load_kw=0.3, solar_kw=0.0)
        ha_e2e.wait_for_numeric_state("sensor.foxess_battery_soc", "eq", 20, 60)
        start, end = tight_window(10)
        ha_e2e.call_service(
            "foxess_control",
            "smart_charge",
            {"start_time": start, "end_time": end, "target_soc": 80},
        )
        ha_e2e.wait_for_state("sensor.foxess_smart_operations", "charging", 120)
        assert _modes(foxess_sim) == {"ForceCharge", "Feedin"}
        assert foxess_sim.state()["work_mode"] == "ForceCharge"

        ha_e2e.call_service(
            "foxess_control", "clear_overrides", {"mode": "ForceCharge"}
        )
        ha_e2e.wait_for_state("sensor.foxess_smart_operations", "idle", 60)
        assert foxess_sim.state()["schedule_groups"] == [owner]

    def test_smart_discharge_survives_a_reload_and_ends_at_min_soc(
        self, ha_e2e: HAClient, foxess_sim: SimulatorHandle
    ) -> None:
        foxess_sim.set(
            fuzzing=False, soc=60.0, load_kw=0.3, solar_kw=0.0, schedule_groups=[]
        )
        ha_e2e.wait_for_numeric_state("sensor.foxess_battery_soc", "eq", 60, 60)
        start, end = tight_window(20)
        ha_e2e.call_service(
            "foxess_control",
            "smart_discharge",
            {"start_time": start, "end_time": end, "min_soc": 30},
        )
        ha_e2e.wait_for_state("sensor.foxess_smart_operations", "discharging", 120)
        assert _modes(foxess_sim) == {"ForceDischarge"}

        ha_e2e.reload_integration()
        ha_e2e.wait_for_state("sensor.foxess_smart_operations", "discharging", 120)
        assert _modes(foxess_sim) == {"ForceDischarge"}

        # The inverter must not be left forced at its floor (P-001).
        foxess_sim.set(soc=30.0)
        ha_e2e.wait_for_state("sensor.foxess_smart_operations", "idle", 240)
        assert _modes(foxess_sim) == set()

    def test_a_refusal_is_explained_and_starts_nothing(
        self, ha_e2e: HAClient, foxess_sim: SimulatorHandle
    ) -> None:
        foxess_sim.set(schedule_groups=[], local_gateway_refusal="write_unverified")
        # An explicit start_time keeps the window inside today whatever the
        # wall clock says (C-009).
        error = ha_e2e.refused_service(
            "foxess_control",
            "force_charge",
            {"duration": "00:30:00", "start_time": "01:00:00"},
        )
        assert error.get("translation_key") == "local_control_refused", error
        issue = ha_e2e.wait_for_repair_issue("foxess_control", "local_control_refused")
        assert issue["translation_key"] == "local_write_unverified"
        assert ha_e2e.get_state("sensor.foxess_smart_operations") == "idle"
        assert _modes(foxess_sim) == set()
