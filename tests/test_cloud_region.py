"""Issue #46: North American accounts live on their own FoxESS portal.

An API key made there is refused by www.foxesscloud.com, and the reverse.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests

from custom_components.foxess_control import config_flow
from custom_components.foxess_control.cloud_region import cloud_base_url, cloud_ws_url
from custom_components.foxess_control.config_flow import FoxessControlConfigFlow
from custom_components.foxess_control.const import (
    CLOUD_REGIONS,
    CONF_API_KEY,
    CONF_CLOUD_REGION,
    CONF_DEVICE_SERIAL,
)
from custom_components.foxess_control.foxess.client import FoxESSClient
from custom_components.foxess_control.sensor import _device_info

from .test_handback_options import _LOCALE_FILES

_US = {CONF_CLOUD_REGION: "north_america"}
_US_URL = "https://portal.foxesscloud.us"
_GLOBAL_URL = "https://www.foxesscloud.com"


@pytest.fixture(autouse=True)
def _no_simulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FOXESS_SIMULATOR_URL", raising=False)


class TestAddress:
    @pytest.mark.parametrize(
        ("data", "url"),
        [
            ({}, _GLOBAL_URL),  # every entry made before the choice existed
            ({CONF_CLOUD_REGION: "global"}, _GLOBAL_URL),
            (_US, _US_URL),
            ({CONF_CLOUD_REGION: "from-a-newer-version"}, _GLOBAL_URL),
        ],
    )
    def test_follows_the_region(self, data: dict[str, Any], url: str) -> None:
        assert cloud_base_url(data) == url
        assert cloud_ws_url(data) == (
            url.replace("https://", "wss://") + "/dew/v0/wsmaitian"
        )

    def test_the_simulator_replaces_every_region(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FOXESS_SIMULATOR_URL", "http://127.0.0.1:1")
        assert cloud_base_url(_US) == "http://127.0.0.1:1"
        assert cloud_ws_url(_US) == "ws://127.0.0.1:1/dew/v0/wsmaitian"

    def test_the_device_link_opens_the_right_portal(self) -> None:
        entry = SimpleNamespace(entry_id="e", data=_US)
        assert _device_info(entry)["configuration_url"] == _US_URL  # type: ignore[arg-type]


class TestThrottle:
    """Only the simulator is exempt from the API's request interval."""

    def test_a_region_is_throttled(self) -> None:
        assert FoxESSClient("k", base_url=_US_URL).MIN_REQUEST_INTERVAL == (
            FoxESSClient.MIN_REQUEST_INTERVAL
        )

    def test_the_simulator_is_not(self) -> None:
        client = FoxESSClient("k", base_url="http://127.0.0.1:1")
        assert client.MIN_REQUEST_INTERVAL == 0.0


def _flow() -> FoxessControlConfigFlow:
    flow = FoxessControlConfigFlow()
    flow.hass = MagicMock()
    flow.hass.async_add_executor_job = AsyncMock(side_effect=lambda f, *a: f(*a))
    flow.context = {"source": "user"}
    flow.async_set_unique_id = AsyncMock()  # type: ignore[method-assign]
    flow._abort_if_unique_id_configured = MagicMock()  # type: ignore[method-assign]
    flow.async_show_form = MagicMock(return_value={"type": "form"})  # type: ignore[method-assign]
    flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})  # type: ignore[method-assign]
    return flow


def _form(flow: FoxessControlConfigFlow) -> dict[str, Any]:
    kwargs: dict[str, Any] = flow.async_show_form.call_args.kwargs  # type: ignore[attr-defined]
    return kwargs


_INPUT = {CONF_API_KEY: "key", CONF_DEVICE_SERIAL: "SN1", **_US}


class TestSetup:
    @pytest.mark.asyncio
    async def test_the_key_is_checked_on_the_chosen_portal_and_saved(self) -> None:
        flow = _flow()
        asked: list[str] = []

        def detail(self: FoxESSClient, path: str, params: Any = None) -> Any:
            asked.append(self.BASE_URL)
            return {}

        with patch.object(FoxESSClient, "get", detail):
            await flow.async_step_cloud(dict(_INPUT))
        assert asked == [_US_URL]
        await flow.async_step_web_credentials({"web_username": "", "web_password": ""})
        created = flow.async_create_entry.call_args.kwargs["data"]  # type: ignore[attr-defined]
        assert created[CONF_CLOUD_REGION] == "north_america"

    @pytest.mark.asyncio
    async def test_global_is_the_default(self) -> None:
        flow = _flow()
        await flow.async_step_cloud(None)
        schema = _form(flow)["data_schema"]
        shown = schema({CONF_API_KEY: "k", CONF_DEVICE_SERIAL: "s"})
        assert shown[CONF_CLOUD_REGION] == "global"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "error"),
        [(401, "invalid_auth"), (403, "invalid_auth"), (503, "cannot_connect")],
    )
    async def test_a_refused_key_is_not_a_network_problem(
        self, status: int, error: str
    ) -> None:
        """Both portals answer HTTP 401 to a key made on the other."""
        response = requests.Response()
        response.status_code = status
        flow = _flow()
        with patch.object(
            config_flow,
            "_validate_credentials",
            side_effect=requests.HTTPError(response=response),
        ):
            await flow.async_step_cloud(dict(_INPUT))
        assert _form(flow)["errors"] == {"base": error}
        # The choice survives, so only the wrong field needs changing.
        shown = _form(flow)["data_schema"]({CONF_API_KEY: "k", CONF_DEVICE_SERIAL: "s"})
        assert shown[CONF_CLOUD_REGION] == "north_america"

    @pytest.mark.asyncio
    async def test_a_new_key_is_checked_in_the_entrys_region(self) -> None:
        flow = _flow()
        flow._api_data = dict(_INPUT)
        flow.context = {"source": "reauth", "entry_id": "e"}
        flow.async_update_reload_and_abort = MagicMock()  # type: ignore[method-assign]
        with patch.object(config_flow, "_validate_credentials") as validate:
            await flow.async_step_reauth_confirm({CONF_API_KEY: "new"})
        validate.assert_called_once_with("new", "SN1", _US_URL)

    @pytest.mark.asyncio
    async def test_the_web_login_is_checked_on_the_same_portal(self) -> None:
        flow = _flow()
        flow._api_data = dict(_INPUT)
        with (
            patch.object(config_flow, "FoxESSWebSession") as session,
            patch.object(config_flow, "FoxESSClient") as client,
            patch.object(config_flow, "Inverter"),
            patch.object(config_flow, "FoxESSRealtimeWS") as ws,
        ):
            session.return_value.async_login = AsyncMock()
            session.return_value.async_close = AsyncMock()
            ws.return_value.async_connect = AsyncMock()
            ws.return_value.async_disconnect = AsyncMock()
            assert await flow._validate_web_credentials("u", "0" * 32) == {}
        assert session.call_args.kwargs["base_url"] == _US_URL
        assert client.call_args.kwargs["base_url"] == _US_URL
        assert ws.call_args.kwargs["ws_url"] == cloud_ws_url(_US)


@pytest.mark.parametrize("locale_path", _LOCALE_FILES)
def test_every_language_names_the_regions(locale_path: str) -> None:
    data = json.loads(Path(locale_path).read_text(encoding="utf-8"))
    for step in ("cloud", "reconfigure_cloud"):
        texts = data["config"]["step"][step]
        assert texts["data"].get(CONF_CLOUD_REGION)
        assert texts["data_description"].get(CONF_CLOUD_REGION)
    options = data["selector"][CONF_CLOUD_REGION]["options"]
    assert set(options) == set(CLOUD_REGIONS)
    assert all(options.values())
