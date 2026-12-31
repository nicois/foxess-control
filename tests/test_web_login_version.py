"""The two FoxESS web logins: v1, v2, and ``auto`` which finds the right one.

Some accounts are unknown to the v1 login (errno 41030).
``auto`` must find them without changing anything for v1 accounts.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import aiohttp.web
import pytest

from custom_components.foxess_control.config_flow import FoxessControlConfigFlow
from custom_components.foxess_control.const import (
    CONF_API_KEY,
    CONF_DEVICE_SERIAL,
    CONF_WEB_LOGIN_VERSION,
    CONF_WEB_PASSWORD,
    CONF_WEB_USERNAME,
    WEB_LOGIN_VERSION_OPTIONS,
)
from custom_components.foxess_control.foxess.web_session import (
    WEB_LOGIN_VERSIONS,
    FoxESSWebAuthError,
    FoxESSWebSession,
)

from .test_handback_options import _LOCALE_FILES

if TYPE_CHECKING:
    from .conftest import SimulatorHandle

_MD5 = "d41d8cd98f00b204e9800998ecf8427e"
_V2_HEADER = "X-Auth-Platform"


async def _login(sim: SimulatorHandle, version: str, times: int = 1) -> None:
    async with aiohttp.ClientSession() as http:
        session = FoxESSWebSession(
            "user", _MD5, base_url=sim.url, session=http, login_version=version
        )
        for _ in range(times):
            assert await session.async_login()


class TestLogin:
    @pytest.mark.asyncio
    async def test_auto_leaves_v1_accounts_on_v1(
        self, foxess_sim: SimulatorHandle
    ) -> None:
        await _login(foxess_sim, "auto")
        assert foxess_sim.state()["web_login_attempts"] == ["v1"]

    @pytest.mark.asyncio
    async def test_auto_finds_a_v2_account_and_remembers_it(
        self, foxess_sim: SimulatorHandle
    ) -> None:
        foxess_sim.set(web_login_v1_accepted=False)
        await _login(foxess_sim, "auto", times=2)
        assert foxess_sim.state()["web_login_attempts"] == ["v1", "v2", "v2"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("version", ["v1", "v2"])
    async def test_a_pinned_version_is_the_only_one_tried(
        self, foxess_sim: SimulatorHandle, version: str
    ) -> None:
        foxess_sim.set(web_login_v1_accepted=False, web_login_v2_accepted=False)
        with pytest.raises(FoxESSWebAuthError, match="41030"):
            await _login(foxess_sim, version)
        assert foxess_sim.state()["web_login_attempts"] == [version]

    @pytest.mark.asyncio
    async def test_unknown_to_both_names_both(
        self, foxess_sim: SimulatorHandle
    ) -> None:
        foxess_sim.set(web_login_v1_accepted=False, web_login_v2_accepted=False)
        with pytest.raises(FoxESSWebAuthError, match="v1: .*41030.*v2: .*41030"):
            await _login(foxess_sim, "auto")

    @pytest.mark.asyncio
    async def test_a_wrong_password_does_not_try_the_other_login(
        self, foxess_sim: SimulatorHandle
    ) -> None:
        foxess_sim.fault("wrong_password")
        with pytest.raises(FoxESSWebAuthError, match="41038"):
            await _login(foxess_sim, "auto")
        assert foxess_sim.state()["web_login_attempts"] == ["v1"]


async def _portal(
    session_expired_once: bool = False,
) -> tuple[aiohttp.web.AppRunner, str, list[tuple[str, dict[str, Any], str | None]]]:
    """A portal with only the v2 login: (runner, url, requests seen)."""
    seen: list[tuple[str, dict[str, Any], str | None]] = []
    expired = [session_expired_once]

    async def login(request: aiohttp.web.Request) -> aiohttp.web.Response:
        seen.append(
            (request.path, await request.json(), request.headers.get(_V2_HEADER))
        )
        return aiohttp.web.json_response({"errno": 0, "result": {"token": "t"}})

    async def detail(request: aiohttp.web.Request) -> aiohttp.web.Response:
        seen.append((request.path, {}, request.headers.get(_V2_HEADER)))
        if expired[0]:
            expired[0] = False
            return aiohttp.web.json_response({"errno": 41819, "msg": "Unauthorized"})
        return aiohttp.web.json_response({"errno": 0, "result": {"ok": True}})

    app = aiohttp.web.Application()
    app.router.add_post("/foxess/biz/auth/login", login)
    app.router.add_get("/dew/v0/device/detail", detail)
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    # 127.0.0.1, not "localhost" - see the note in tests/conftest.py (C-031).
    site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{runner.addresses[0][1]}", seen


class TestV2Requests:
    @pytest.mark.asyncio
    async def test_body_headers_and_a_removed_v1_login(self) -> None:
        """v1 answering 404 also moves ``auto`` on to v2."""
        runner, url, seen = await _portal()
        try:
            async with aiohttp.ClientSession() as http:
                session = FoxESSWebSession("user", _MD5, base_url=url, session=http)
                assert await session.async_get("/dew/v0/device/detail") == {"ok": True}
        finally:
            await runner.cleanup()
        login_body = {"account": "user", "password": _MD5}
        assert seen == [
            ("/foxess/biz/auth/login", login_body, "FOX_CLOUD_WEB_2_0"),
            ("/dew/v0/device/detail", {}, "FOX_CLOUD_WEB_2_0"),
        ]

    @pytest.mark.asyncio
    async def test_an_expired_v2_session_logs_in_again(self) -> None:
        runner, url, seen = await _portal(session_expired_once=True)
        try:
            async with aiohttp.ClientSession() as http:
                session = FoxESSWebSession(
                    "user", _MD5, base_url=url, session=http, login_version="v2"
                )
                assert await session.async_get("/dew/v0/device/detail") == {"ok": True}
        finally:
            await runner.cleanup()
        assert [path for path, _, _ in seen].count("/foxess/biz/auth/login") == 2

    def test_v1_requests_are_unchanged(self) -> None:
        with patch(
            "custom_components.foxess_control.foxess.signature.generate_signature",
            return_value="sig",
        ):
            headers = FoxESSWebSession("user", _MD5)._make_headers("/x")
        assert not set(FoxESSWebSession.V2_HEADERS) & set(headers)


def _flow(data: dict[str, Any] | None = None) -> FoxessControlConfigFlow:
    flow = FoxessControlConfigFlow()
    flow.hass = MagicMock()
    flow.context = {"source": "user"}
    flow._api_data = {CONF_API_KEY: "k", CONF_DEVICE_SERIAL: "SN", **(data or {})}
    flow.async_show_form = MagicMock(return_value={"type": "form"})  # type: ignore[method-assign]
    flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})  # type: ignore[method-assign]
    return flow


_CREDENTIALS = {CONF_WEB_USERNAME: "user", CONF_WEB_PASSWORD: "secret"}


class TestForm:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("saved", "expected"),
        [({}, "auto"), ({CONF_WEB_LOGIN_VERSION: "v2"}, "v2")],
    )
    async def test_defaults_to_the_saved_value_or_auto(
        self, saved: dict[str, Any], expected: str
    ) -> None:
        flow = _flow(saved)
        await flow.async_step_web_credentials(None)
        schema = flow.async_show_form.call_args.kwargs["data_schema"]  # type: ignore[attr-defined]
        assert schema({})[CONF_WEB_LOGIN_VERSION] == expected

    @pytest.mark.asyncio
    async def test_choice_is_validated_and_saved(self) -> None:
        flow = _flow()
        check = AsyncMock(return_value={})
        with patch.object(flow, "_validate_web_credentials", check):
            await flow.async_step_web_credentials(
                {**_CREDENTIALS, CONF_WEB_LOGIN_VERSION: "v2"}
            )
        assert check.call_args.args[2] == "v2"
        data = flow.async_create_entry.call_args.kwargs["data"]  # type: ignore[attr-defined]
        assert data[CONF_WEB_LOGIN_VERSION] == "v2"

    @pytest.mark.asyncio
    async def test_a_failed_login_keeps_the_choice_on_the_form(self) -> None:
        flow = _flow()
        check = AsyncMock(return_value={"base": "web_auth_failed"})
        with patch.object(flow, "_validate_web_credentials", check):
            await flow.async_step_web_credentials(
                {**_CREDENTIALS, CONF_WEB_LOGIN_VERSION: "v2"}
            )
        shown = flow.async_show_form.call_args.kwargs["data_schema"]({})  # type: ignore[attr-defined]
        assert shown[CONF_WEB_LOGIN_VERSION] == "v2"
        assert shown[CONF_WEB_USERNAME] == "user"
        assert shown[CONF_WEB_PASSWORD] == ""

    @pytest.mark.asyncio
    async def test_blank_credentials_clear_the_choice(self) -> None:
        flow = _flow({**_CREDENTIALS, CONF_WEB_LOGIN_VERSION: "v2"})
        await flow.async_step_web_credentials(
            {CONF_WEB_USERNAME: "", CONF_WEB_PASSWORD: ""}
        )
        data = flow.async_create_entry.call_args.kwargs["data"]  # type: ignore[attr-defined]
        assert CONF_WEB_LOGIN_VERSION not in data

    def test_choices_match_the_session(self) -> None:
        assert WEB_LOGIN_VERSION_OPTIONS == WEB_LOGIN_VERSIONS


class TestTranslations:
    @pytest.mark.parametrize("locale_path", _LOCALE_FILES)
    def test_label_description_and_choices(self, locale_path: str) -> None:
        data = json.loads(Path(locale_path).read_text(encoding="utf-8"))
        step = data["config"]["step"]["web_credentials"]
        assert step["data"].get(CONF_WEB_LOGIN_VERSION)
        assert step["data_description"].get(CONF_WEB_LOGIN_VERSION)
        options = data["selector"][CONF_WEB_LOGIN_VERSION]["options"]
        assert set(options) == set(WEB_LOGIN_VERSION_OPTIONS)
        assert all(options.values())
