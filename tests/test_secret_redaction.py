"""Login tokens and plant IDs must not reach logs or diagnostics (#8).

aiohttp puts the whole request URL into the text of its HTTP errors, and
the FoxESS WebSocket carries the token and plant ID in that URL.  Logs and
diagnostics downloads get attached to public issues.
"""

from __future__ import annotations

import logging
import traceback
from collections import deque
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.foxess_control.diagnostics import REDACT_KEYS
from custom_components.foxess_control.foxess.realtime_ws import FoxESSRealtimeWS
from custom_components.foxess_control.foxess.web_session import FoxESSWebSession
from smart_battery.logging import record_operational_error

if TYPE_CHECKING:
    from .conftest import SimulatorHandle

TOKEN = "SECRETTOKEN123"
PLANT = "SECRETPLANT456"


def _logged_in_session(sim: SimulatorHandle) -> FoxESSWebSession:
    session = FoxESSWebSession("user", "0" * 32, base_url=sim.url)
    session.async_ensure_token = AsyncMock(return_value=TOKEN)  # type: ignore[method-assign]
    return session


def _integration_log(caplog: pytest.LogCaptureFixture) -> str:
    """Everything logged, bar the simulator's own request log (server side)."""
    return "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name != "aiohttp.access"
    )


def _assert_clean(text: str) -> None:
    assert TOKEN not in text
    assert PLANT not in text


@pytest.mark.asyncio
async def test_refused_battery_discovery_leaks_nothing(
    foxess_sim: SimulatorHandle, caplog: pytest.LogCaptureFixture
) -> None:
    foxess_sim.fault("ws_refuse")
    session = _logged_in_session(foxess_sim)
    errors: deque[dict[str, Any]] = deque(maxlen=30)
    try:
        with caplog.at_level(logging.DEBUG):
            assert await session.async_discover_battery_id(PLANT, errors) is None
    finally:
        await session.async_close()

    assert errors[0]["category"] == "ws_discovery"
    assert "403" in errors[0]["exc_str"], "the failure must stay diagnosable"
    _assert_clean(errors[0]["exc_str"])
    _assert_clean(_integration_log(caplog))


@pytest.mark.asyncio
async def test_refused_live_connect_traceback_leaks_nothing(
    foxess_sim: SimulatorHandle,
) -> None:
    """Callers log this exception with ``exc_info``, at warning level."""
    foxess_sim.fault("ws_refuse")
    session = _logged_in_session(foxess_sim)
    ws = FoxESSRealtimeWS(
        PLANT,
        session,
        AsyncMock(),
        MagicMock(),
        ws_url=foxess_sim.url.replace("http://", "ws://") + "/dew/v0/wsmaitian",
    )
    try:
        with pytest.raises(aiohttp.WSServerHandshakeError) as err:
            await ws.async_connect()
    finally:
        await ws.async_disconnect()
        await session.async_close()

    assert err.value.status == 403
    _assert_clean("".join(traceback.format_exception(err.value)))


def test_recorded_errors_drop_url_query_strings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    errors: deque[dict[str, Any]] = deque(maxlen=30)
    exc = ValueError(
        f"403, message='no', url='https://example.invalid/a?token={TOKEN}&id={PLANT}'"
    )
    with caplog.at_level(logging.WARNING):
        record_operational_error(
            logging.getLogger("test.redact"),
            errors,
            category="fetch",
            attempted="fetch",
            exc=exc,
        )
    assert "https://example.invalid/a?<redacted>" in errors[0]["exc_str"]
    _assert_clean(errors[0]["exc_str"])
    _assert_clean(caplog.text)


def test_diagnostics_redacts_plant_id() -> None:
    assert {"plant_id", "plantId"} <= REDACT_KEYS
