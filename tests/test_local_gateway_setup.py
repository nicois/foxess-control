"""Local gateway backend: integration setup.

Setup builds the ``FoxESSLocalCoordinator`` and, in place of the cloud
``Inverter``, the ``LocalScheduleBackend``, and starts the event stream.
"""

from __future__ import annotations

import asyncio
import threading
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant.exceptions import ConfigEntryNotReady

from custom_components.foxess_control import async_setup_entry
from custom_components.foxess_control.const import (
    BACKEND_LOCAL,
    CONF_BACKEND,
    CONF_DEVICE_SERIAL,
    CONF_LOCAL_TOKEN,
    CONF_LOCAL_URL,
    DOMAIN,
)
from custom_components.foxess_control.coordinator import FoxESSLocalCoordinator
from custom_components.foxess_control.domain_data import (
    FoxESSControlData,
    FoxESSEntryData,
)
from custom_components.foxess_control.local_backend import LocalScheduleBackend

if TYPE_CHECKING:
    from tests.conftest import SimulatorHandle


def _hass() -> MagicMock:
    hass = MagicMock()
    loop = asyncio.get_running_loop()
    hass.loop = loop
    hass.loop_thread_id = threading.get_ident()
    hass.async_add_executor_job = lambda fn, *a: loop.run_in_executor(None, fn, *a)
    hass.async_create_task = lambda coro, **_: loop.create_task(coro)
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    store = MagicMock()
    store.async_load = AsyncMock(return_value={})
    store.async_save = AsyncMock()
    dd = FoxESSControlData()
    dd.store = store
    hass.data = {DOMAIN: dd}
    return hass


def _entry(url: str, token: str = "fl_tok") -> MagicMock:
    entry = MagicMock()
    entry.entry_id = "local1"
    entry.data = {
        CONF_BACKEND: BACKEND_LOCAL,
        CONF_LOCAL_URL: url,
        CONF_LOCAL_TOKEN: token,
        CONF_DEVICE_SERIAL: "SIM0001",
    }
    entry.options = {}
    return entry


async def _first_refresh(self: FoxESSLocalCoordinator) -> None:
    """Stand-in for HA's first refresh: same data path, no entry state."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    try:
        self.data = await self._async_update_data()
    except UpdateFailed as err:
        raise ConfigEntryNotReady(str(err)) from err


async def _setup(hass: MagicMock, entry: MagicMock) -> bool:
    async with aiohttp.ClientSession() as session:
        with (
            patch(
                "custom_components.foxess_control.async_get_clientsession",
                return_value=session,
            ),
            patch("homeassistant.helpers.frame.report_usage"),
            patch(
                "custom_components.foxess_control._schedule_ownership.Store",
                return_value=MagicMock(
                    async_load=AsyncMock(return_value={}), async_save=AsyncMock()
                ),
            ),
            patch("custom_components.foxess_control.local_backend.ir"),
            patch("custom_components.foxess_control.FoxESSClient") as cloud_client,
            patch(
                "custom_components.foxess_control._register_card_frontend",
                new_callable=AsyncMock,
            ),
            patch(
                "custom_components.foxess_control._register_websocket_api",
            ),
            patch.object(
                FoxESSLocalCoordinator,
                "async_config_entry_first_refresh",
                _first_refresh,
            ),
        ):
            result: bool = await async_setup_entry(hass, entry)
        cloud_client.assert_not_called()
    return result


def _close_stream_coroutines(entry: MagicMock) -> list[Any]:
    """Return the coroutines handed to the entry, closing them unawaited."""
    coros = [c.args[1] for c in entry.async_create_background_task.call_args_list]
    for coro in coros:
        coro.close()
    return coros


class TestSetup:
    @pytest.mark.asyncio
    async def test_local_entry_builds_the_local_coordinator(
        self, foxess_sim: SimulatorHandle
    ) -> None:
        foxess_sim.set(fuzzing=False, soc=61.0, local_gateway_token="fl_tok")
        hass = _hass()
        entry = _entry(foxess_sim.url, "fl_tok")

        assert await _setup(hass, entry) is True

        entry_data: FoxESSEntryData = hass.data[DOMAIN].entries["local1"]
        assert isinstance(entry_data.inverter, LocalScheduleBackend)
        assert entry_data.inverter.device_type == "KH10"
        assert hass.data[DOMAIN].config.max_power_w == 10500
        coordinator = entry_data.coordinator
        assert isinstance(coordinator, FoxESSLocalCoordinator)
        assert coordinator.client.base_url == f"{foxess_sim.url}/api/v1"
        assert coordinator.data["SoC"] == 61
        assert coordinator.data["_data_source"] == "local"
        assert hass.data[DOMAIN].config.entity_mode is False

    @pytest.mark.asyncio
    async def test_event_stream_is_started_for_the_life_of_the_entry(
        self, foxess_sim: SimulatorHandle
    ) -> None:
        """Started as an *entry* background task, so HA cancels it on
        unload — no stream outlives the entry (C-025)."""
        hass = _hass()
        entry = _entry(foxess_sim.url)
        await _setup(hass, entry)
        coros = _close_stream_coroutines(entry)
        assert len(coros) == 1
        assert coros[0].__qualname__ == "FoxESSLocalCoordinator.async_run_stream"

    @pytest.mark.asyncio
    async def test_unreachable_gateway_retries_setup(self) -> None:
        hass = _hass()
        entry = _entry("http://127.0.0.1:9")
        with pytest.raises(ConfigEntryNotReady, match="unreachable"):
            await _setup(hass, entry)
        entry.async_create_background_task.assert_not_called()


class TestMissingToken:
    """An entry made while the token was optional keeps reading, and is told
    what will stop working."""

    @pytest.mark.asyncio
    async def test_repair_lasts_until_the_entry_is_unloaded(
        self, foxess_sim: SimulatorHandle
    ) -> None:
        hass = _hass()
        entry = _entry(foxess_sim.url, token="")
        with patch("custom_components.foxess_control.ir") as registry:
            assert await _setup(hass, entry) is True
            created = registry.async_create_issue.call_args
            assert created.args[1:] == (DOMAIN, "local_token_missing")
            registry.async_delete_issue.assert_not_called()
            for call in entry.async_on_unload.call_args_list:
                call.args[0]()
            registry.async_delete_issue.assert_called_once_with(
                hass, DOMAIN, "local_token_missing"
            )
        _close_stream_coroutines(entry)

    @pytest.mark.asyncio
    async def test_no_repair_with_a_token(self, foxess_sim: SimulatorHandle) -> None:
        hass = _hass()
        entry = _entry(foxess_sim.url)
        with patch("custom_components.foxess_control.ir") as registry:
            assert await _setup(hass, entry) is True
            registry.async_create_issue.assert_not_called()
        _close_stream_coroutines(entry)


class TestSessionsPersistedBefore:
    @pytest.mark.asyncio
    async def test_a_session_without_its_group_is_dropped(
        self, foxess_sim: SimulatorHandle
    ) -> None:
        """An entry switched from the cloud can find a session that is no
        longer on the inverter."""
        import datetime

        noon = datetime.datetime(2026, 11, 19, 12, 0, tzinfo=datetime.UTC)
        session = {
            "date": "2026-11-19",
            "start_hour": 0,
            "start_minute": 0,
            "end_hour": 23,
            "end_minute": 59,
            "charging_started": True,
            "discharging_started": True,
        }
        hass = _hass()
        store = hass.data[DOMAIN].store
        store.async_load = AsyncMock(
            return_value={"smart_charge": dict(session), "smart_discharge": session}
        )
        entry = _entry(foxess_sim.url)

        with patch("custom_components.foxess_control.dt_util.now", return_value=noon):
            assert await _setup(hass, entry) is True
        _close_stream_coroutines(entry)

        saved = store.async_save.await_args.args[0]
        assert "smart_charge" not in saved
        assert "smart_discharge" not in saved


class TestCloudLoginKeptForSwitchingBack:
    @pytest.mark.asyncio
    async def test_no_cloud_stream_on_a_local_entry(
        self, foxess_sim: SimulatorHandle
    ) -> None:
        """It would overwrite the gateway's live values with the cloud's."""
        from custom_components.foxess_control import _should_start_realtime_ws

        hass = _hass()
        entry = _entry(foxess_sim.url)
        entry.data["web_username"] = "user"
        entry.data["web_password"] = "hash"
        entry.options = {"ws_mode": "always"}
        hass.config_entries.async_get_entry = MagicMock(return_value=entry)
        assert await _setup(hass, entry) is True
        _close_stream_coroutines(entry)
        assert _should_start_realtime_ws(hass) is False
        assert hass.data[DOMAIN].web_session is None
