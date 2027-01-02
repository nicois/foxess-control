"""Tests for the FoxESSDataCoordinator."""

from __future__ import annotations

import logging
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from custom_components.foxess_control.const import DOMAIN, POLLED_VARIABLES
from custom_components.foxess_control.coordinator import (
    FoxESSDataCoordinator,
    patch_data,
)
from custom_components.foxess_control.domain_data import (
    FoxESSControlData,
    FoxESSEntryData,
    IntegrationConfig,
)
from custom_components.foxess_control.foxess.inverter import Inverter, WorkMode


def _make_coordinator(
    inverter: Inverter | None = None,
    update_interval: int = 300,
) -> FoxESSDataCoordinator:
    hass = MagicMock()
    hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *a: fn(*a))
    # Use a real dict for hass.data so domain data lookups behave
    # like production (MagicMock would make every .get() truthy,
    # triggering BMS fetch scheduling in tests that don't set up a
    # web session).
    hass.data = {}
    if inverter is None:
        inverter = MagicMock(spec=Inverter)
    with (
        patch("homeassistant.helpers.frame.report_usage"),
        patch(
            "custom_components.foxess_control.coordinator.async_track_time_change",
            return_value=MagicMock(),
        ),
    ):
        coord = FoxESSDataCoordinator(hass, inverter, update_interval)
    return coord


class TestAsyncUpdateData:
    """Tests for _async_update_data."""

    @pytest.mark.asyncio
    async def test_calls_get_real_time_with_polled_variables(self) -> None:
        inv = MagicMock(spec=Inverter)
        inv.get_real_time.return_value = {"SoC": 75.0, "batChargePower": 1.2}
        inv.get_current_mode.return_value = WorkMode.SELF_USE
        coord = _make_coordinator(inverter=inv)

        result = await coord._async_update_data()

        inv.get_real_time.assert_called_once_with(POLLED_VARIABLES)
        assert result["SoC"] == 75.0
        assert result["batChargePower"] == 1.2

    @pytest.mark.asyncio
    async def test_wraps_exceptions_in_update_failed(self) -> None:
        inv = MagicMock(spec=Inverter)
        inv.get_real_time.side_effect = RuntimeError("API error")
        coord = _make_coordinator(inverter=inv)

        with pytest.raises(UpdateFailed, match="API error"):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_rest_failure_keeps_last_data(self) -> None:
        """When REST fails but we have data, return last-known."""
        inv = MagicMock(spec=Inverter)
        inv.get_real_time.side_effect = RuntimeError("API error")
        coord = _make_coordinator(inverter=inv)
        # Simulate having existing data (e.g. from a previous poll or WS)
        coord.data = {"SoC": 46.0, "_data_source": "ws"}

        result = await coord._async_update_data()
        assert result["SoC"] == 46.0
        # Should NOT raise UpdateFailed

    @staticmethod
    def _http_error(status: int) -> requests.HTTPError:
        response = requests.Response()
        response.status_code = status
        return requests.HTTPError(f"{status} error", response=response)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("data", [None, {"SoC": 46.0}])
    async def test_a_refused_key_asks_for_a_new_one(
        self, data: dict[str, Any] | None
    ) -> None:
        """FoxESS answers an invalid API key with HTTP 401, not an errno."""
        inv = MagicMock(spec=Inverter)
        inv.get_real_time.side_effect = self._http_error(401)
        coord = _make_coordinator(inverter=inv)
        object.__setattr__(coord, "data", data)

        with pytest.raises(ConfigEntryAuthFailed):
            await coord._async_update_data()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [403, 503])
    async def test_other_http_errors_keep_last_data(self, status: int) -> None:
        """They can pass by themselves, and asking for a key stops polling."""
        inv = MagicMock(spec=Inverter)
        inv.get_real_time.side_effect = self._http_error(status)
        coord = _make_coordinator(inverter=inv)
        coord.data = {"SoC": 46.0}

        assert (await coord._async_update_data())["SoC"] == 46.0

    @pytest.mark.asyncio
    async def test_rest_failure_raises_when_no_data(self) -> None:
        """When REST fails with no existing data, raise UpdateFailed."""
        inv = MagicMock(spec=Inverter)
        inv.get_real_time.side_effect = RuntimeError("API error")
        coord = _make_coordinator(inverter=inv)
        # No existing data — use object.__setattr__ to bypass type check
        object.__setattr__(coord, "data", None)

        with pytest.raises(UpdateFailed, match="API error"):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_returns_empty_dict_from_api(self) -> None:
        inv = MagicMock(spec=Inverter)
        inv.get_real_time.return_value = {}
        inv.get_current_mode.return_value = None
        coord = _make_coordinator(inverter=inv)

        result = await coord._async_update_data()
        assert result["_work_mode"] is None


class TestWorkMode:
    """Tests for work mode fetching in _async_update_data."""

    @pytest.mark.asyncio
    async def test_work_mode_included_in_data(self) -> None:
        inv = MagicMock(spec=Inverter)
        inv.get_real_time.return_value = {"SoC": 50.0}
        inv.get_current_mode.return_value = WorkMode.SELF_USE
        coord = _make_coordinator(inverter=inv)

        result = await coord._async_update_data()
        assert result["_work_mode"] == "SelfUse"

    @pytest.mark.asyncio
    async def test_work_mode_force_charge(self) -> None:
        inv = MagicMock(spec=Inverter)
        inv.get_real_time.return_value = {"SoC": 50.0}
        inv.get_current_mode.return_value = WorkMode.FORCE_CHARGE
        coord = _make_coordinator(inverter=inv)

        result = await coord._async_update_data()
        assert result["_work_mode"] == "ForceCharge"

    @pytest.mark.asyncio
    async def test_work_mode_none_when_no_groups(self) -> None:
        inv = MagicMock(spec=Inverter)
        inv.get_real_time.return_value = {"SoC": 50.0}
        inv.get_current_mode.return_value = None
        coord = _make_coordinator(inverter=inv)

        result = await coord._async_update_data()
        assert result["_work_mode"] is None

    @pytest.mark.asyncio
    async def test_work_mode_failure_is_non_fatal(self) -> None:
        inv = MagicMock(spec=Inverter)
        inv.get_real_time.return_value = {"SoC": 50.0, "pvPower": 3.2}
        inv.get_current_mode.side_effect = RuntimeError("scheduler API down")
        coord = _make_coordinator(inverter=inv)

        result = await coord._async_update_data()
        # Real-time data should still be present
        assert result["SoC"] == 50.0
        assert result["pvPower"] == 3.2
        # Work mode should be None (not raise)
        assert result["_work_mode"] is None
        inv.clear_schedule_cache.assert_called_once()

    def test_minute_boundary_updates_cached_mode_without_rest(self) -> None:
        """12:00 ForceCharge appears without another scheduler read.

        WebSocket frames do not carry work mode. The sensor otherwise
        waits for the REST poll (default 5 min).
        """
        import datetime

        inv = MagicMock(spec=Inverter)

        def _at(now: datetime.datetime) -> WorkMode:
            if now.hour == 12:
                return WorkMode.FORCE_CHARGE
            return WorkMode.SELF_USE

        inv.work_mode_at.side_effect = _at
        coord = _make_coordinator(inverter=inv)
        coord.data = {"_work_mode": "SelfUse", "SoC": 48.0, "_data_source": "ws"}
        listeners = MagicMock()

        with patch.object(coord, "async_update_listeners", listeners):
            coord._on_work_mode_minute(datetime.datetime(2026, 11, 30, 12, 0, 1))

            assert coord.data["_work_mode"] == "ForceCharge"
            assert coord.data["_data_source"] == "ws"
            inv.get_current_mode.assert_not_called()
            inv.get_schedule.assert_not_called()
            listeners.assert_called_once()

            listeners.reset_mock()
            coord._on_work_mode_minute(datetime.datetime(2026, 11, 30, 12, 1, 0))
            listeners.assert_not_called()

    def test_minute_refresh_does_not_look_up_ws_relax_helper(self) -> None:
        """This PR stands alone: no globals() hook into the closed #58 helper."""
        import inspect

        from custom_components.foxess_control import coordinator as coord_mod

        source = inspect.getsource(coord_mod.FoxESSDataCoordinator._on_work_mode_minute)
        assert "relax_ws_plausibility" not in source
        assert "globals()" not in source

    def test_minute_refresh_after_cancel_does_not_restore_force_charge(
        self, foxess_sim: Any
    ) -> None:
        """Early cancel rewrites the schedule; the next minute must follow it.

        The cancel hook clears ``_work_mode``. If the cache still holds the
        previous ForceCharge groups, the minute tick puts ForceCharge back
        until the next REST poll.
        """
        import datetime

        from custom_components.foxess_control.foxess.client import FoxESSClient
        from tests.conftest import SimulatorHandle

        assert isinstance(foxess_sim, SimulatorHandle)
        FoxESSClient.MIN_REQUEST_INTERVAL = 0.0
        client = FoxESSClient("test-api-key", base_url=foxess_sim.url)
        inv = Inverter(client, "SIM0001")
        inv.force_charge(target_soc=80)
        assert inv.get_current_mode() == WorkMode.FORCE_CHARGE

        coord = _make_coordinator(inverter=inv)
        coord.data = {"_work_mode": "ForceCharge", "SoC": 48.0, "_data_source": "ws"}

        inv.self_use()
        coord.data["_work_mode"] = None

        with patch.object(coord, "async_update_listeners"):
            coord._on_work_mode_minute(datetime.datetime.now())

        assert coord.data["_work_mode"] != "ForceCharge"
        assert coord.data["_work_mode"] == "SelfUse"

    def test_schedule_write_shows_new_mode_immediately(self, foxess_sim: Any) -> None:
        """Starting a session must update the sensor from the written cache.

        Issue #22: work mode stayed stale until the next REST poll.
        """
        from custom_components.foxess_control.foxess.client import FoxESSClient
        from tests.conftest import SimulatorHandle

        assert isinstance(foxess_sim, SimulatorHandle)
        FoxESSClient.MIN_REQUEST_INTERVAL = 0.0
        client = FoxESSClient("test-api-key", base_url=foxess_sim.url)
        inv = Inverter(client, "SIM0001")
        inv.self_use()
        inv.get_current_mode()

        coord = _make_coordinator(inverter=inv)
        coord.data = {"_work_mode": "SelfUse", "SoC": 48.0, "_data_source": "ws"}

        with patch.object(coord, "async_update_listeners") as listeners:
            inv.force_charge(target_soc=80)
            assert coord.data["_work_mode"] == "ForceCharge"
            listeners.assert_called()


class TestInjectRealtimeData:
    """Tests for inject_realtime_data and feed-in energy integration."""

    def _make_coord_with_data(
        self, data: dict[str, object] | None = None
    ) -> FoxESSDataCoordinator:
        coord = _make_coordinator()
        coord.data = data if data is not None else {"SoC": 50.0, "feedin": 100.0}
        return coord

    def test_basic_merge(self) -> None:
        coord = self._make_coord_with_data()
        coord.inject_realtime_data({"SoC": 55.0})
        assert coord.data is not None
        assert coord.data["SoC"] == 55.0
        assert coord.data["feedin"] == 100.0  # unchanged

    def test_skip_when_data_is_none(self) -> None:
        coord = _make_coordinator()
        # Explicitly ensure data is None (not set by helper)
        object.__setattr__(coord, "data", None)
        coord.inject_realtime_data({"SoC": 55.0})  # should not raise

    def test_skip_when_nothing_changed(self) -> None:
        coord = self._make_coord_with_data(
            {
                "SoC": 50.0,
                "feedin": 100.0,
                "_data_source": "ws",
                "_soc_interpolated": 50.0,
            }
        )
        # Seed interpolation state so no new data is generated
        coord._soc_interpolated = 50.0
        coord._soc_last_reported = 50.0
        # Patch to detect if async_set_updated_data is called
        coord.async_set_updated_data = MagicMock()  # type: ignore[method-assign]
        coord.inject_realtime_data({"SoC": 50.0})
        coord.async_set_updated_data.assert_not_called()

    def test_feedin_not_integrated_on_first_ws_update(self) -> None:
        """First WS message establishes baseline — no integration yet."""
        coord = self._make_coord_with_data({"SoC": 50.0, "feedin": 100.0})
        coord.inject_realtime_data({"feedinPower": 5.0, "SoC": 51.0})
        assert coord.data is not None
        # feedin should not change on first update (no elapsed time)
        assert coord.data["feedin"] == 100.0

    def test_feedin_integrated_on_second_ws_update(self) -> None:
        """Second WS message integrates power over elapsed time."""
        coord = self._make_coord_with_data({"SoC": 50.0, "feedin": 100.0})

        # First update: establishes baseline
        coord.inject_realtime_data({"feedinPower": 5.0, "SoC": 50.0})

        # Simulate 5 seconds elapsed
        coord._ws_last_time = time.monotonic() - 5.0

        # Second update: 5kW for 5 seconds = 5 * (5/3600) ≈ 0.00694 kWh
        coord.inject_realtime_data({"feedinPower": 5.0, "SoC": 50.0})
        assert coord.data is not None
        delta = coord.data["feedin"] - 100.0
        assert delta == pytest.approx(5.0 * 5.0 / 3600.0, rel=0.01)

    def test_feedin_trapezoidal_integration(self) -> None:
        """Integration uses average of previous and current power."""
        coord = self._make_coord_with_data({"SoC": 50.0, "feedin": 100.0})

        # First update at 2kW
        coord.inject_realtime_data({"feedinPower": 2.0, "SoC": 50.0})
        coord._ws_last_time = time.monotonic() - 10.0

        # Second update at 4kW — average should be 3kW
        coord.inject_realtime_data({"feedinPower": 4.0, "SoC": 50.0})
        assert coord.data is not None
        delta = coord.data["feedin"] - 100.0
        expected = 3.0 * 10.0 / 3600.0  # avg 3kW for 10s
        assert delta == pytest.approx(expected, rel=0.01)

    def test_feedin_accumulates_across_updates(self) -> None:
        """Multiple WS updates accumulate into the feedin counter."""
        coord = self._make_coord_with_data({"SoC": 50.0, "feedin": 100.0})

        coord.inject_realtime_data({"feedinPower": 5.0, "SoC": 50.0})
        coord._ws_last_time = time.monotonic() - 5.0

        coord.inject_realtime_data({"feedinPower": 5.0, "SoC": 50.0})
        first_feedin = coord.data["feedin"]
        assert first_feedin > 100.0

        coord._ws_last_time = time.monotonic() - 5.0
        coord.inject_realtime_data({"feedinPower": 5.0, "SoC": 50.0})
        assert coord.data["feedin"] > first_feedin

    def test_zero_feedin_power_no_accumulation(self) -> None:
        """Zero feedinPower should not increase the feedin counter."""
        coord = self._make_coord_with_data({"SoC": 50.0, "feedin": 100.0})

        coord.inject_realtime_data({"feedinPower": 0.0, "SoC": 50.0})
        coord._ws_last_time = time.monotonic() - 5.0
        coord.inject_realtime_data({"feedinPower": 0.0, "SoC": 50.0})

        assert coord.data is not None
        assert coord.data["feedin"] == 100.0

    @pytest.mark.asyncio
    async def test_rest_poll_resets_integration_state(self) -> None:
        """REST poll should reset WS integration and restore authoritative feedin."""
        inv = MagicMock(spec=Inverter)
        inv.get_real_time.return_value = {"SoC": 50.0, "feedin": 200.0}
        inv.get_current_mode.return_value = WorkMode.SELF_USE
        coord = _make_coordinator(inverter=inv)
        coord.data = {"SoC": 50.0, "feedin": 100.0}

        # Simulate WS integration state
        coord._ws_last_time = time.monotonic()
        coord._ws_feedin_power_kw = 5.0

        # REST poll resets WS feed-in integration state
        result = await coord._async_update_data()
        assert result["feedin"] == 200.0
        assert coord._ws_feedin_power_kw == 0.0
        # _ws_last_time is preserved (used for SoC interpolation between polls)
        assert coord._ws_last_time is not None

    def test_no_feedin_in_base_data(self) -> None:
        """If coordinator has no feedin value, WS integration is skipped."""
        coord = self._make_coord_with_data({"SoC": 50.0})  # no feedin key

        coord.inject_realtime_data({"feedinPower": 5.0, "SoC": 51.0})
        coord._ws_last_time = time.monotonic() - 5.0
        coord.inject_realtime_data({"feedinPower": 5.0, "SoC": 52.0})

        assert coord.data is not None
        assert "feedin" not in coord.data


class TestDataSourceTracking:
    """Tests for _data_source provenance tracking (C-020)."""

    def _make_coord_with_data(
        self, data: dict[str, object] | None = None
    ) -> FoxESSDataCoordinator:
        coord = _make_coordinator()
        coord.data = data if data is not None else {"SoC": 50.0}
        return coord

    @pytest.mark.asyncio
    async def test_rest_poll_sets_api_source(self) -> None:
        inv = MagicMock(spec=Inverter)
        inv.get_real_time.return_value = {"SoC": 50.0}
        inv.get_current_mode.return_value = WorkMode.SELF_USE
        coord = _make_coordinator(inverter=inv)
        result = await coord._async_update_data()
        assert result["_data_source"] == "api"

    def test_ws_injection_sets_ws_source(self) -> None:
        coord = self._make_coord_with_data({"SoC": 50.0, "_data_source": "api"})
        coord.inject_realtime_data({"SoC": 55.0})
        assert coord.data is not None
        assert coord.data["_data_source"] == "ws"

    @pytest.mark.asyncio
    async def test_rest_poll_keeps_api_when_ws_not_alive(self) -> None:
        """REST poll sets 'api' when there is no live WS object.

        Stale ``_data_source = "ws"`` left over from a past WS session
        should be replaced with 'api' once the WS layer is gone — the
        user is back to REST-only polling.
        """
        from custom_components.foxess_control.const import DOMAIN

        inv = MagicMock(spec=Inverter)
        inv.get_real_time.return_value = {"SoC": 50.0}
        inv.get_current_mode.return_value = WorkMode.SELF_USE
        coord = _make_coordinator(inverter=inv)
        # Simulate WS having set the source previously, but WS is now gone
        coord.data = {"SoC": 50.0, "_data_source": "ws"}
        # Domain data exists but realtime_ws is None
        dd = FoxESSControlData()
        coord.hass.data = {DOMAIN: dd}  # type: ignore[assignment]
        result = await coord._async_update_data()
        assert result["_data_source"] == "api"

    @pytest.mark.asyncio
    async def test_rest_poll_does_not_flap_data_source_when_ws_alive(self) -> None:
        """REST poll must NOT downgrade 'ws' to 'api' when WS is alive.

        Live failure (2026-05-29): a user with ws_mode != always observed
        `sensor.foxess_data_freshness` flapping ws → api → ws every ~5
        minutes for 16+ hours of pure idle.  The cadence matched the REST
        polling interval (DEFAULT_POLLING_INTERVAL=300s), and the WS
        layer was healthy throughout (entladeleistung recorded 2366 history
        points in 4h, i.e. one every 10s — definite WS-fed).

        The flap was caused by ``_async_update_data`` unconditionally
        setting ``_data_source = "api"`` even when the WS object was
        connected and recently delivered data.  The next WS frame ~8s
        later would flip it back to "ws".  This is operationally opaque
        (C-020): the user cannot tell whether WS is really degraded or
        just being clobbered by REST.

        The contract: as long as WS is currently providing data
        (``realtime_ws.is_connected`` and a recent inject), the REST poll
        completing must NOT change ``_data_source``.
        """
        from custom_components.foxess_control.const import DOMAIN

        inv = MagicMock(spec=Inverter)
        inv.get_real_time.return_value = {"SoC": 50.0}
        inv.get_current_mode.return_value = WorkMode.SELF_USE
        coord = _make_coordinator(inverter=inv)

        # Set up a "live" WS state via the coordinator's recent-inject
        # tracker AND the dd.realtime_ws sentinel.
        dd = FoxESSControlData()
        dd.realtime_ws = MagicMock()
        dd.realtime_ws.is_connected = True
        coord.hass.data = {DOMAIN: dd}  # type: ignore[assignment]
        # WS just delivered a frame — _ws_last_inject_monotonic is freshly set
        coord._ws_last_inject_monotonic = time.monotonic()
        # Existing data has _data_source = "ws" from the recent injection
        coord.data = {"SoC": 50.0, "_data_source": "ws"}

        result = await coord._async_update_data()
        # WS is alive and just delivered data — REST poll must NOT flip to "api"
        assert result["_data_source"] == "ws", (
            "REST poll downgraded _data_source from 'ws' to 'api' even though "
            "WS is alive and recently delivered data. This causes the "
            "data_freshness sensor to flap every 5 minutes (live failure)."
        )

    @pytest.mark.asyncio
    async def test_rest_poll_sets_api_when_ws_connected_but_stale(self) -> None:
        """REST poll DOES downgrade to 'api' when WS hasn't pushed recently.

        If the WS object reports is_connected=True but no fresh frame has
        arrived for longer than the staleness window, the REST poll is
        the more authoritative source and should flip _data_source to
        'api'.  This is the inverse of the no-flap test above and ensures
        we don't pin the badge to "ws" forever after a silent WS hang.
        """
        from custom_components.foxess_control.const import DOMAIN

        inv = MagicMock(spec=Inverter)
        inv.get_real_time.return_value = {"SoC": 50.0}
        inv.get_current_mode.return_value = WorkMode.SELF_USE
        coord = _make_coordinator(inverter=inv)

        dd = FoxESSControlData()
        dd.realtime_ws = MagicMock()
        dd.realtime_ws.is_connected = True
        coord.hass.data = {DOMAIN: dd}  # type: ignore[assignment]
        # Last WS inject was 10 minutes ago — definitely stale
        coord._ws_last_inject_monotonic = time.monotonic() - 600.0
        coord.data = {"SoC": 50.0, "_data_source": "ws"}

        result = await coord._async_update_data()
        assert result["_data_source"] == "api"

    def test_ws_injection_records_inject_time(self) -> None:
        """inject_realtime_data must record the monotonic time of the inject.

        The REST-poll flap-suppression check needs a "last WS inject" timestamp
        that is NOT also written by the REST poll itself (the existing
        ``_ws_last_time`` is updated by both paths and so cannot answer
        "was the most recent update from WS or REST?").
        """
        coord = self._make_coord_with_data({"SoC": 50.0, "_data_source": "api"})
        before = time.monotonic()
        coord.inject_realtime_data({"SoC": 55.0})
        after = time.monotonic()
        last_inject = coord._ws_last_inject_monotonic
        assert last_inject is not None
        assert before <= last_inject <= after


class TestSocInterpolationDuringDischarge:
    """Reproduce and verify SoC interpolation during WS-driven discharge.

    Simulates a discharge at ~8.7 kW on a 10 kWh battery with WS
    messages arriving every 5 seconds.
    """

    @staticmethod
    def _make_coord() -> FoxESSDataCoordinator:
        from custom_components.foxess_control.const import DOMAIN

        coord = _make_coordinator()
        coord.data = {"SoC": 97.0, "_data_source": "ws"}
        dd = FoxESSControlData()
        dd.entries["test-entry"] = FoxESSEntryData()
        dd.config = IntegrationConfig(
            min_soc_on_grid=11,
            api_min_soc=11,
            battery_capacity_kwh=10.0,
            min_power_change=100,
            max_power_w=12000,
            grid_export_limit_w=0,
            smart_headroom=0.1,
            bms_polling_interval=300.0,
            ws_mode="auto",
            entity_mode=False,
        )
        coord.hass.data = {DOMAIN: dd}  # type: ignore[assignment]
        return coord

    @staticmethod
    def _ws_msg(
        soc: int,
        discharge_kw: float = 8.7,
        *,
        include_feedin: bool = True,
    ) -> dict[str, object]:
        msg: dict[str, object] = {
            "SoC": soc,
            "batChargePower": 0.0,
            "batDischargePower": discharge_kw,
        }
        if include_feedin:
            msg["feedinPower"] = max(0.0, discharge_kw - 0.5)
        return msg

    def test_interpolation_decreases_between_ticks(self) -> None:
        """Interpolated SoC should decrease between integer ticks."""
        coord = self._make_coord()

        base = time.monotonic()
        with patch("time.monotonic", return_value=base):
            coord.inject_realtime_data(self._ws_msg(97))
        initial = coord._soc_interpolated

        # 30s gap to produce a visible delta (~0.07%)
        with patch("time.monotonic", return_value=base + 30):
            coord.inject_realtime_data(self._ws_msg(97))
        after = coord._soc_interpolated

        assert after is not None and initial is not None
        assert after < initial, (
            f"Interpolated SoC should decrease during discharge: {initial} -> {after}"
        )

    def test_clamp_on_tick_change_display_value(self) -> None:
        """On tick change, Math.round(interpolated) must equal the new tick.

        Reproduces the production bug: charging at 10.5 kW on 10 kWh,
        SoC ticks 49→50.  Interpolation was running ahead at ~51.
        The old clamp [50, 50.94] allowed round(50.9) = 51 in the
        Lovelace header while sensor.foxess_battery_soc showed 50.

        The clamp must keep the interpolated value within ±0.5 of
        the reported tick so Math.round() always agrees with the entity.
        """
        coord = self._make_coord()

        # Simulate charging: interpolation ran ahead to 51.2 while
        # the inverter still reported SoC=49.
        coord.data = {"SoC": 49, "_data_source": "ws"}
        base = time.monotonic()
        with patch("time.monotonic", return_value=base):
            coord.inject_realtime_data(
                {"SoC": 49, "batChargePower": 10.5, "batDischargePower": 0.0}
            )
        coord._soc_interpolated = 51.2
        coord._soc_last_reported = 49.0

        # Now the tick changes: inverter reports SoC=50
        with patch("time.monotonic", return_value=base + 5):
            coord.inject_realtime_data(
                {"SoC": 50, "batChargePower": 10.5, "batDischargePower": 0.0}
            )

        # The JS card header does Math.round(interpolated).
        # It must equal the reported integer tick.
        assert round(coord._soc_interpolated) == 50, (
            f"Math.round({coord._soc_interpolated}) = "
            f"{round(coord._soc_interpolated)}, expected 50"
        )

    def test_clamp_upper_bound_is_tick_plus_0_494(self) -> None:
        """Interpolation running ahead is clamped to exactly tick + 0.494."""
        coord = self._make_coord()

        coord.data = {"SoC": 49, "_data_source": "ws"}
        base = time.monotonic()
        with patch("time.monotonic", return_value=base):
            coord.inject_realtime_data(
                {"SoC": 49, "batChargePower": 10.5, "batDischargePower": 0.0}
            )
        coord._soc_interpolated = 51.2
        coord._soc_last_reported = 49.0

        with patch("time.monotonic", return_value=base + 5):
            coord.inject_realtime_data(
                {"SoC": 50, "batChargePower": 10.5, "batDischargePower": 0.0}
            )

        assert coord._soc_interpolated == pytest.approx(50.494)

    def test_interpolation_without_feedin_data(self) -> None:
        """SoC integration must run even when feedinPower is absent."""
        coord = self._make_coord()

        base = time.monotonic()
        with patch("time.monotonic", return_value=base):
            coord.inject_realtime_data(self._ws_msg(95, include_feedin=True))
        initial = coord._soc_interpolated

        with patch("time.monotonic", return_value=base + 30):
            coord.inject_realtime_data(self._ws_msg(95, include_feedin=False))
        after = coord._soc_interpolated

        assert after is not None and initial is not None
        assert after < initial, (
            f"Interpolation should run without feedin: {initial} -> {after}"
        )

    def test_smooth_decline_across_ticks(self) -> None:
        """Simulate 2 min of discharge — SoC decreases monotonically."""
        coord = self._make_coord()

        base = time.monotonic()
        values: list[float] = []

        for step in range(24):  # 24 * 5s = 120s
            t = base + step * 5
            elapsed_min = step * 5 / 60
            real_soc = 97.0 - 1.45 * elapsed_min
            tick = int(real_soc)

            with patch("time.monotonic", return_value=t):
                coord.inject_realtime_data(self._ws_msg(tick))

            interp = coord.data.get("_soc_interpolated")
            if interp is not None:
                values.append(round(interp, 1))

        # Monotonically decreasing (allow equal for rounding)
        for i in range(1, len(values)):
            assert values[i] <= values[i - 1], (
                f"SoC increased at step {i}: "
                f"{values[i - 1]} -> {values[i]}\n"
                f"Full: {values}"
            )

        # Meaningful decrease over 2 minutes
        total_drop = values[0] - values[-1]
        assert total_drop > 1.0, (
            f"Expected >1% drop over 2min at 8.7kW, got {total_drop}\nFull: {values}"
        )

    def test_smooth_decline_without_feedin(self) -> None:
        """Same as above but feedinPower absent — real FoxESS WS scenario.

        Without feedin, the broken code only updates via tick-change
        clamping (staircase). The fixed code integrates battery power
        regardless and produces smooth sub-percent changes.
        """
        coord = self._make_coord()

        base = time.monotonic()
        values: list[float] = []

        for step in range(24):
            t = base + step * 5
            elapsed_min = step * 5 / 60
            real_soc = 97.0 - 1.45 * elapsed_min
            tick = int(real_soc)

            with patch("time.monotonic", return_value=t):
                coord.inject_realtime_data(self._ws_msg(tick, include_feedin=False))

            interp = coord.data.get("_soc_interpolated")
            if interp is not None:
                values.append(round(interp, 1))

        # Must have sub-integer changes — not just tick-boundary jumps.
        # Count distinct values: staircase gives ~3 (97, 96, 95);
        # smooth interpolation gives 10+ distinct values.
        distinct = len(set(values))
        assert distinct >= 8, (
            f"Expected smooth decline (8+ distinct values), "
            f"got {distinct} (staircase?)\nFull: {values}"
        )


class TestSocExtrapolationDoesNotStarvePoll:
    """Regression: SoC extrapolation ticks called async_set_updated_data,
    which cancels and reschedules the REST poll timer. If the extrapolation
    fires more frequently than the poll interval, REST polls never run and
    all entities show stale data indefinitely.

    Production symptom: coordinator logs show only "Manually updated"
    (from async_set_updated_data) and never "Finished fetching" (from
    the normal poll cycle). All sensor values are frozen.
    """

    @pytest.mark.asyncio
    async def test_extrapolation_tick_does_not_call_async_set_updated_data(
        self,
    ) -> None:
        """The extrapolation tick must not call async_set_updated_data."""
        from custom_components.foxess_control.const import DOMAIN

        coord = _make_coordinator(update_interval=300)
        inv: Any = coord.inverter
        inv.get_real_time.return_value = {
            "SoC": 47,
            "batChargePower": 0.0,
            "batDischargePower": 0.571,
        }
        inv.get_current_mode.return_value = None

        dd = FoxESSControlData()
        dd.entries["test-entry"] = FoxESSEntryData()
        dd.config = IntegrationConfig(
            min_soc_on_grid=11,
            api_min_soc=11,
            battery_capacity_kwh=10.0,
            min_power_change=100,
            max_power_w=12000,
            grid_export_limit_w=0,
            smart_headroom=0.1,
            bms_polling_interval=300.0,
            ws_mode="auto",
            entity_mode=False,
        )
        coord.hass.data = {DOMAIN: dd}  # type: ignore[assignment]

        registered_callbacks: list[Any] = []

        def fake_call_later(_hass: Any, _delay: float, cb: Any) -> MagicMock:
            registered_callbacks.append(cb)
            return MagicMock()

        base = time.monotonic()
        with (
            patch("time.monotonic", return_value=base),
            patch(
                "custom_components.foxess_control.coordinator.async_call_later",
                side_effect=fake_call_later,
            ),
        ):
            data = await coord._async_update_data()
            coord.data = data

        assert registered_callbacks, "Extrapolation should be scheduled"

        original = coord.async_set_updated_data
        set_updated_calls: list[Any] = []

        def spy(d: Any) -> None:
            set_updated_calls.append(d)
            original(d)

        coord.async_set_updated_data = spy  # type: ignore[assignment]

        # Advance 60s — enough for the 0.571kW discharge on 10kWh to
        # change the rounded SoC (0.571/10*100 * 60/3600 ≈ 0.095%)
        with patch("time.monotonic", return_value=base + 60):
            tick_cb = registered_callbacks[-1]
            tick_cb(None)

        assert not set_updated_calls, (
            "Extrapolation tick must NOT call async_set_updated_data "
            "(it starves the REST poll timer). "
            f"Called {len(set_updated_calls)} time(s)."
        )


class TestBmsTemperatureFetch:
    """Verify BMS temperature is fetched even when WS injections are active.

    Production symptom: sensor.foxess_bms_battery_temperature is always
    'unknown'.  Root cause: _fetch_bms_temperature runs only during REST
    polls (_async_update_data), but inject_realtime_data → async_set_updated_data
    continuously resets the poll timer.  With WS messages every ~5 s and a
    300 s poll interval, the REST poll is starved and _fetch_bms_temperature
    never fires after the first refresh (which runs before the web session
    is stored).
    """

    @staticmethod
    def _make_coord_with_domain_data() -> tuple[
        FoxESSDataCoordinator, FoxESSControlData
    ]:
        """Create a coordinator wired to a real FoxESSControlData instance."""
        from custom_components.foxess_control.const import DOMAIN
        from custom_components.foxess_control.domain_data import (
            FoxESSControlData,
            FoxESSEntryData,
        )

        inv = MagicMock(spec=Inverter)
        inv.get_real_time.return_value = {"SoC": 50.0}
        inv.get_current_mode.return_value = WorkMode.SELF_USE
        coord = _make_coordinator(inverter=inv)

        dd = FoxESSControlData()
        dd.entries["test-entry"] = FoxESSEntryData()
        coord.hass.data = {DOMAIN: dd}  # type: ignore[assignment]

        entry = MagicMock()
        entry.options = {"battery_capacity_kwh": 10.0}
        coord.hass.config_entries.async_get_entry = MagicMock(  # type: ignore[method-assign]
            return_value=entry
        )
        return coord, dd

    @pytest.mark.asyncio
    async def test_fetch_bms_reads_web_session_from_domain_data(self) -> None:
        """_fetch_bms_temperature reads web_session through FoxESSControlData bridge."""
        coord, dd = self._make_coord_with_domain_data()

        web_session = AsyncMock()
        web_session.async_get_battery_temperature = AsyncMock(return_value=23.5)
        dd.web_session = web_session
        dd.battery_compound_id = "abc@SN123"

        data: dict[str, Any] = {"SoC": 50.0}
        await coord._fetch_bms_temperature(data)

        assert data.get("bmsBatteryTemperature") == 23.5
        web_session.async_get_battery_temperature.assert_awaited_once_with(
            battery_compound_id="abc@SN123",
            recent_errors=dd.recent_errors,
        )

    @pytest.mark.asyncio
    async def test_fetch_bms_skips_when_web_session_missing(self) -> None:
        """Without web_session, _fetch_bms_temperature returns early."""
        coord, dd = self._make_coord_with_domain_data()
        dd.battery_compound_id = "abc@SN123"
        # web_session is None (default)

        data: dict[str, Any] = {"SoC": 50.0}
        await coord._fetch_bms_temperature(data)

        assert "bmsBatteryTemperature" not in data

    @pytest.mark.asyncio
    async def test_fetch_bms_logs_when_compound_id_missing(self) -> None:
        """With web_session but no compound_id AND re-discovery fails, no temp."""
        coord, dd = self._make_coord_with_domain_data()

        web_session = AsyncMock()
        web_session.async_discover_battery_id = AsyncMock(return_value=None)
        dd.web_session = web_session
        # compound_id is None (default)

        data: dict[str, Any] = {"SoC": 50.0}
        await coord._fetch_bms_temperature(data)

        assert "bmsBatteryTemperature" not in data

    @pytest.mark.asyncio
    async def test_bms_temperature_available_during_ws_active_polling(self) -> None:
        """BMS temperature must be fetched even when WS is the primary data source.

        This is the core regression test.  Production flow:
        1. First REST poll runs BEFORE web_session is stored → no BMS temp
        2. Web session is stored in FoxESSControlData
        3. WS starts, inject_realtime_data fires every ~5 s
        4. Each injection calls async_set_updated_data which resets the
           REST poll timer → REST poll (and _fetch_bms_temperature) is starved

        The fix must ensure _fetch_bms_temperature runs periodically even
        when WS injections are the primary data path.
        """
        coord, dd = self._make_coord_with_domain_data()

        # --- Step 1: First REST poll (before web_session) ---
        data = await coord._async_update_data()
        coord.data = data
        assert "bmsBatteryTemperature" not in data, (
            "First poll should not have BMS temp (web_session not yet stored)"
        )

        # --- Step 2: Store web_session and compound_id (simulating __init__.py) ---
        web_session = AsyncMock()
        web_session.async_get_battery_temperature = AsyncMock(return_value=31.5)
        dd.web_session = web_session
        dd.battery_compound_id = "bat-id@SN001"

        # Wire hass.async_create_task to schedule real tasks on the
        # running loop (not get_event_loop() which is unreliable under
        # xdist and deprecated in Python 3.12+).
        import asyncio

        pending_tasks: list[asyncio.Task[None]] = []

        def _create_task(coro: Any, **kwargs: Any) -> asyncio.Task[None]:
            task = asyncio.get_running_loop().create_task(coro)
            pending_tasks.append(task)
            return task

        coord.hass.async_create_task = _create_task  # type: ignore[assignment]

        # --- Step 3: Simulate sustained WS injection (replaces REST polls) ---
        coord.inject_realtime_data(
            {"SoC": 50.0, "batChargePower": 0.0, "batDischargePower": 0.0}
        )

        # Drain the background BMS fetch task(s)
        for task in pending_tasks:
            await task

        assert coord.data is not None
        assert coord.data.get("bmsBatteryTemperature") == 31.5, (
            "BMS temperature must appear in coordinator data during WS-active "
            "period.  With the bug, inject_realtime_data → async_set_updated_data "
            "starves the REST poll so _fetch_bms_temperature never runs after "
            "the first refresh."
        )


class TestBmsTemperatureEarlyReturnLogging:
    """Verify that _fetch_bms_temperature logs at WARNING level on early returns.

    Production symptom: sensor.foxess_bms_battery_temperature shows 'unknown'
    with no diagnostic information.  The early-return paths when web_session
    is None or battery_compound_id is missing logged only at DEBUG level,
    making the failure completely invisible in production (C-020, C-026).
    """

    @staticmethod
    def _make_coord_with_domain_data() -> tuple[
        FoxESSDataCoordinator, FoxESSControlData
    ]:
        from custom_components.foxess_control.const import DOMAIN
        from custom_components.foxess_control.domain_data import (
            FoxESSControlData,
            FoxESSEntryData,
        )

        inv = MagicMock(spec=Inverter)
        coord = _make_coordinator(inverter=inv)

        dd = FoxESSControlData()
        dd.entries["test-entry"] = FoxESSEntryData()
        coord.hass.data = {DOMAIN: dd}  # type: ignore[assignment]
        return coord, dd

    @pytest.mark.asyncio
    async def test_warning_logged_when_web_session_missing(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """When web_session is None, a WARNING-level log must be emitted.

        This makes the failure visible in production logs without requiring
        DEBUG-level logging to be enabled (C-020, C-026).
        """
        coord, dd = self._make_coord_with_domain_data()
        dd.battery_compound_id = "abc@SN123"
        # web_session remains None (default)

        data: dict[str, Any] = {}
        with caplog.at_level(
            logging.WARNING, logger="custom_components.foxess_control.coordinator"
        ):
            await coord._fetch_bms_temperature(data)

        assert "bmsBatteryTemperature" not in data
        warning_messages = [
            r.message for r in caplog.records if r.levelno >= logging.WARNING
        ]
        assert any("web session" in msg.lower() for msg in warning_messages), (
            f"Expected a WARNING-level log mentioning 'web session' when "
            f"web_session is None, but got: {warning_messages}"
        )

    @pytest.mark.asyncio
    async def test_warning_logged_when_compound_id_missing(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """compound_id None + re-discovery fails => WARNING emitted."""
        coord, dd = self._make_coord_with_domain_data()

        web_session = AsyncMock()
        web_session.async_discover_battery_id = AsyncMock(return_value=None)
        dd.web_session = web_session
        # compound_id remains None (default)

        data: dict[str, Any] = {}
        with caplog.at_level(
            logging.WARNING, logger="custom_components.foxess_control.coordinator"
        ):
            await coord._fetch_bms_temperature(data)

        assert "bmsBatteryTemperature" not in data
        warning_messages = [
            r.message for r in caplog.records if r.levelno >= logging.WARNING
        ]
        assert any("compound" in msg.lower() for msg in warning_messages), (
            f"Expected a WARNING-level log mentioning 'compound' when "
            f"battery_compound_id is missing, but got: {warning_messages}"
        )

    @pytest.mark.asyncio
    async def test_warning_logged_when_both_missing(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """When both web_session and compound_id are missing, at least one WARNING."""
        coord, dd = self._make_coord_with_domain_data()
        # Both remain None (default)

        data: dict[str, Any] = {}
        with caplog.at_level(
            logging.WARNING, logger="custom_components.foxess_control.coordinator"
        ):
            await coord._fetch_bms_temperature(data)

        assert "bmsBatteryTemperature" not in data
        warning_messages = [
            r.message for r in caplog.records if r.levelno >= logging.WARNING
        ]
        assert len(warning_messages) >= 1, (
            "Expected at least one WARNING-level log when both web_session and "
            "compound_id are missing, but got none"
        )

    @pytest.mark.asyncio
    async def test_info_logged_on_successful_fetch(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Happy path: INFO log with temperature value, no warnings."""
        coord, dd = self._make_coord_with_domain_data()

        web_session = AsyncMock()
        web_session.async_get_battery_temperature = AsyncMock(return_value=22.0)
        dd.web_session = web_session
        dd.battery_compound_id = "bat@SN001"

        data: dict[str, Any] = {}
        with caplog.at_level(
            logging.INFO, logger="custom_components.foxess_control.coordinator"
        ):
            await coord._fetch_bms_temperature(data)

        assert data.get("bmsBatteryTemperature") == 22.0
        warning_messages = [
            r.message for r in caplog.records if r.levelno >= logging.WARNING
        ]
        assert not warning_messages, (
            f"No warnings expected on successful BMS fetch, but got: {warning_messages}"
        )
        info_messages = [r.message for r in caplog.records if r.levelno == logging.INFO]
        assert any("22.0" in msg for msg in info_messages), (
            f"Expected INFO log with temperature value, but got: {info_messages}"
        )

    @pytest.mark.asyncio
    async def test_info_logged_when_no_value_returned(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """When web portal returns None, INFO log (not silent)."""
        coord, dd = self._make_coord_with_domain_data()

        web_session = AsyncMock()
        web_session.async_get_battery_temperature = AsyncMock(return_value=None)
        dd.web_session = web_session
        dd.battery_compound_id = "bat@SN001"

        data: dict[str, Any] = {}
        with caplog.at_level(
            logging.INFO, logger="custom_components.foxess_control.coordinator"
        ):
            await coord._fetch_bms_temperature(data)

        assert "bmsBatteryTemperature" not in data
        info_messages = [r.message for r in caplog.records if r.levelno == logging.INFO]
        assert any("no value" in msg.lower() for msg in info_messages), (
            f"Expected INFO log about no value returned, but got: {info_messages}"
        )

    @pytest.mark.asyncio
    async def test_no_value_preserves_previous_temperature(self) -> None:
        """When the web portal returns None, the last known value is kept."""
        coord, dd = self._make_coord_with_domain_data()

        web_session = AsyncMock()
        web_session.async_get_battery_temperature = AsyncMock(return_value=None)
        dd.web_session = web_session
        dd.battery_compound_id = "bat@SN001"

        coord.data = {"bmsBatteryTemperature": 16.8}
        data: dict[str, Any] = {}
        await coord._fetch_bms_temperature(data)

        assert data["bmsBatteryTemperature"] == 16.8

    @pytest.mark.asyncio
    async def test_exception_preserves_previous_temperature(self) -> None:
        """When the fetch raises, the last known value is kept."""
        coord, dd = self._make_coord_with_domain_data()

        web_session = AsyncMock()
        web_session.async_get_battery_temperature = AsyncMock(
            side_effect=RuntimeError("server error")
        )
        dd.web_session = web_session
        dd.battery_compound_id = "bat@SN001"

        coord.data = {"bmsBatteryTemperature": 15.5}
        data: dict[str, Any] = {}
        await coord._fetch_bms_temperature(data)

        assert data["bmsBatteryTemperature"] == 15.5

    @pytest.mark.asyncio
    async def test_no_value_no_previous_leaves_absent(self) -> None:
        """When there's no previous value and fetch returns None, key stays absent."""
        coord, dd = self._make_coord_with_domain_data()

        web_session = AsyncMock()
        web_session.async_get_battery_temperature = AsyncMock(return_value=None)
        dd.web_session = web_session
        dd.battery_compound_id = "bat@SN001"

        coord.data = None  # type: ignore[assignment]
        data: dict[str, Any] = {}
        await coord._fetch_bms_temperature(data)

        assert "bmsBatteryTemperature" not in data

    @pytest.mark.asyncio
    async def test_no_warning_when_domain_data_missing(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """When domain data itself is not available, DEBUG is acceptable.

        This is a transient startup condition, not a persistent failure.
        """
        coord = _make_coordinator()
        coord.hass.data = {}  # type: ignore[assignment]

        data: dict[str, Any] = {}
        with caplog.at_level(
            logging.DEBUG, logger="custom_components.foxess_control.coordinator"
        ):
            await coord._fetch_bms_temperature(data)

        assert "bmsBatteryTemperature" not in data
        # Domain data missing is a startup race — DEBUG is fine
        warning_messages = [
            r.message for r in caplog.records if r.levelno >= logging.WARNING
        ]
        assert not warning_messages, (
            f"Domain data missing is transient — no WARNING expected, "
            f"but got: {warning_messages}"
        )


class TestBmsCompoundIdRediscovery:
    """After HA restart, battery_compound_id is lost (in-memory only).

    Production symptom: sensor.foxess_bms_battery_temperature freezes at
    its last-known value and never updates.  All other sensors update
    normally via REST polling.  The one-shot _discover_battery_id() task
    at startup may fail (network, WS timeout) and is never retried.
    """

    @staticmethod
    def _make_coord_with_domain_data() -> tuple[
        FoxESSDataCoordinator, FoxESSControlData
    ]:
        from custom_components.foxess_control.const import DOMAIN
        from custom_components.foxess_control.domain_data import (
            FoxESSControlData,
            FoxESSEntryData,
        )

        inv = MagicMock(spec=Inverter)
        inv.get_real_time.return_value = {"SoC": 50.0}
        inv.get_current_mode.return_value = WorkMode.SELF_USE
        inv.get_plant_id.return_value = "plant-123"
        coord = _make_coordinator(inverter=inv)

        dd = FoxESSControlData()
        dd.entries["test-entry"] = FoxESSEntryData()
        coord.hass.data = {DOMAIN: dd}  # type: ignore[assignment]

        entry = MagicMock()
        entry.options = {"battery_capacity_kwh": 10.0}
        coord.hass.config_entries.async_get_entry = MagicMock(  # type: ignore[method-assign]
            return_value=entry
        )
        return coord, dd

    @pytest.mark.asyncio
    async def test_rediscovery_attempted_when_compound_id_missing(self) -> None:
        """When web_session exists but compound_id is None, discovery is retried."""
        coord, dd = self._make_coord_with_domain_data()

        web_session = AsyncMock()
        web_session.async_get_battery_temperature = AsyncMock(return_value=23.5)
        web_session.async_discover_battery_id = AsyncMock(return_value="bat-id@SN001")
        dd.web_session = web_session
        dd.plant_id = "plant-123"

        data: dict[str, Any] = {"SoC": 50.0}
        await coord._fetch_bms_temperature(data)

        assert dd.battery_compound_id == "bat-id@SN001"
        assert data.get("bmsBatteryTemperature") == 23.5

    @pytest.mark.asyncio
    async def test_temperature_fetched_when_compound_id_available(self) -> None:
        """Control case: BMS temp is fetched when compound_id IS available."""
        coord, dd = self._make_coord_with_domain_data()

        web_session = AsyncMock()
        web_session.async_get_battery_temperature = AsyncMock(return_value=18.0)
        dd.web_session = web_session
        dd.battery_compound_id = "existing-bat@SN001"

        data: dict[str, Any] = {"SoC": 50.0}
        await coord._fetch_bms_temperature(data)

        assert data.get("bmsBatteryTemperature") == 18.0
        web_session.async_get_battery_temperature.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_rediscovery_failure_does_not_crash(self) -> None:
        """When rediscovery fails, _fetch_bms_temperature degrades gracefully."""
        coord, dd = self._make_coord_with_domain_data()

        web_session = AsyncMock()
        web_session.async_discover_battery_id = AsyncMock(return_value=None)
        dd.web_session = web_session
        dd.plant_id = "plant-123"

        data: dict[str, Any] = {"SoC": 50.0}
        await coord._fetch_bms_temperature(data)

        assert dd.battery_compound_id is None
        assert "bmsBatteryTemperature" not in data

    @pytest.mark.asyncio
    async def test_rediscovery_uses_plant_id(self) -> None:
        """Re-discovery passes the plant_id to async_discover_battery_id."""
        coord, dd = self._make_coord_with_domain_data()

        web_session = AsyncMock()
        web_session.async_discover_battery_id = AsyncMock(return_value="new-bat@SN002")
        web_session.async_get_battery_temperature = AsyncMock(return_value=20.0)
        dd.web_session = web_session
        dd.plant_id = "my-plant-456"

        data: dict[str, Any] = {"SoC": 50.0}
        await coord._fetch_bms_temperature(data)

        web_session.async_discover_battery_id.assert_awaited_once_with(
            "my-plant-456", recent_errors=dd.recent_errors
        )

    @pytest.mark.asyncio
    async def test_rediscovery_discovers_plant_id_if_missing(self) -> None:
        """When plant_id is also missing, it's discovered via inverter first."""
        coord, dd = self._make_coord_with_domain_data()

        web_session = AsyncMock()
        web_session.async_discover_battery_id = AsyncMock(return_value="bat@SN003")
        web_session.async_get_battery_temperature = AsyncMock(return_value=21.0)
        dd.web_session = web_session
        dd.plant_id = None

        data: dict[str, Any] = {"SoC": 50.0}
        await coord._fetch_bms_temperature(data)

        assert dd.plant_id == "plant-123"
        assert dd.battery_compound_id == "bat@SN003"

    @pytest.mark.asyncio
    async def test_rediscovery_has_backoff(self) -> None:
        """Re-discovery attempts are throttled to avoid spamming."""
        coord, dd = self._make_coord_with_domain_data()

        web_session = AsyncMock()
        web_session.async_discover_battery_id = AsyncMock(return_value=None)
        dd.web_session = web_session
        dd.plant_id = "plant-123"

        data1: dict[str, Any] = {"SoC": 50.0}
        await coord._fetch_bms_temperature(data1)
        assert web_session.async_discover_battery_id.await_count == 1

        data2: dict[str, Any] = {"SoC": 50.0}
        await coord._fetch_bms_temperature(data2)
        assert web_session.async_discover_battery_id.await_count == 1, (
            "Re-discovery should be throttled — second attempt within "
            "backoff window should not call async_discover_battery_id again"
        )


class TestBmsFetchLeavesRestPollAlone:
    @pytest.mark.asyncio
    async def test_bms_result_does_not_restart_the_rest_poll_timer(self) -> None:
        """Issue #50: ``async_set_updated_data`` puts the next REST poll back.

        The BMS fetch and the REST poll both default to 300 s, so while the
        WebSocket was streaming each fetch could postpone the poll again.
        """
        coord = _make_coordinator()
        coord.data = {"SoC": 48.0}
        coord.hass.data = {DOMAIN: MagicMock()}  # type: ignore[assignment]
        coord._bms_last_fetch = 0.0
        tasks: list[Any] = []
        coord.hass.async_create_task = lambda coro, **_kw: tasks.append(coro)  # type: ignore[assignment,method-assign]

        async def _fetch(data: dict[str, Any]) -> None:
            data["bmsBatteryTemperature"] = 15.7

        with (
            patch.object(coord, "_fetch_bms_temperature", _fetch),
            patch.object(coord, "async_set_updated_data") as reset_timer,
            patch.object(coord, "async_update_listeners") as listeners,
        ):
            coord._maybe_schedule_bms_fetch()
            await tasks[0]

        reset_timer.assert_not_called()
        listeners.assert_called_once()
        assert coord.data["bmsBatteryTemperature"] == 15.7


class TestPatchDataLeavesRestPollAlone:
    def test_patch_does_not_restart_the_rest_poll_timer(self) -> None:
        """Issue #50: every WebSocket reconnect put the next REST poll back.

        The disconnect callback marked the data source "api" through
        ``async_set_updated_data``, which reschedules the poll.  While the
        cloud's stream kept stalling, the WebSocket reconnected more often
        than the 300 s poll interval and REST never polled: the session ran
        on an hour-old SoC.
        """
        coord = _make_coordinator()
        coord.data = {"SoC": 48.0, "_data_source": "ws"}

        with (
            patch.object(coord, "async_set_updated_data") as reset_timer,
            patch.object(coord, "async_update_listeners") as listeners,
        ):
            patch_data(coord, {"_data_source": "api"})

        reset_timer.assert_not_called()
        listeners.assert_called_once()
        assert coord.data == {"SoC": 48.0, "_data_source": "api"}

    def test_patch_works_on_every_backend_coordinator(self) -> None:
        """The session-cancel hook calls it for entity and local mode too.

        beta.7 made it a cloud-coordinator method, so cancelling a session
        in entity mode raised AttributeError (E2E TestEntityMode, 500s).
        """
        coord = MagicMock(spec=DataUpdateCoordinator)
        coord.data = {"_work_mode": "ForceCharge"}

        patch_data(coord, {"_work_mode": None})

        assert coord.data == {"_work_mode": None}
        coord.async_update_listeners.assert_called_once()
        coord.async_set_updated_data.assert_not_called()
