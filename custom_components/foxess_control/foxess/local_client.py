"""Client for the foxess-local gateway (local backend).

foxess-local owns the inverter's connection on the LAN and serves a REST +
Server-Sent Events API (``/api/v1``; contract at
``<gateway>/api/v1/openapi.yaml``). This module is the integration's only
knowledge of that API:

* :func:`map_state` / :func:`map_snapshot_event` translate gateway payloads
  (signed **watts**, nested sections) into the cloud-shaped coordinator
  data every consumer already reads (directional **kW** variables, ``SoC``,
  cumulative kWh counters, ``_work_mode``, ``_data_source``).
* :class:`SSEParser` decodes the ``GET /events`` stream incrementally.
* :class:`FoxESSLocalClient` performs the HTTP calls; errors arrive as
  RFC 7807 problem documents and become :class:`LocalGatewayError` with
  the gateway's stable ``code``, in the subclass that says what a writer
  can do about it.
* :func:`supports_control` tells whether a gateway version has the
  conditional schedule write control relies on.

Brand-specific by construction (C-021): nothing here belongs in
``smart_battery/``.
"""

from __future__ import annotations

import datetime
import json
import logging
import re
from typing import TYPE_CHECKING, Any

import aiohttp

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

_LOGGER = logging.getLogger(__name__)

API_PREFIX = "/api/v1"
DATA_SOURCE_LOCAL = "local"

# Gateway schedule work modes -> the integration's WorkMode values.
# peak-shaving / power-station are valid gateway modes the integration does
# not model; they map to None (unknown) rather than a wrong guess.
_WORK_MODE_MAP: dict[str, str] = {
    "self-use": "SelfUse",
    "feed-in": "Feedin",
    "backup": "Backup",
    "force-charge": "ForceCharge",
    "force-discharge": "ForceDischarge",
}

# The immediate-mode register's modes (``PUT /work-mode``); every other mode
# is a schedule group.
_DIRECT_MODES: dict[str, str] = {"SelfUse": "self-use", "Feedin": "feed-in"}

# The gateway answers a write once the inverter has confirmed it, for up to
# 30 s; giving up earlier would leave the outcome unknown.
_WRITE_TIMEOUT = aiohttp.ClientTimeout(total=45)

# State.energy field -> cloud cumulative counter name (kWh). See
# docs/api/foxess-local-gateway-requirements.md §1, and §5 for the battery's
# own pair (v0.12.0-rc.9 and later).
_ENERGY_MAP: dict[str, str] = {
    "grid_export_kwh": "feedin",
    "grid_import_kwh": "gridConsumption",
    "pv_kwh": "PVEnergyTotal",
    "battery_charge_kwh": "chargeEnergyToTal",
    "battery_discharge_kwh": "dischargeEnergyToTal",
    "load_kwh": "loads",
    "output_kwh": "generation",
    "bms_charge_kwh": "batChargeEnergyToTal",
    "bms_discharge_kwh": "totalDischargeKW",
}

# (section, field) -> coordinator variable, copied only when not null.
_OPTIONAL_VALUES: tuple[tuple[str, str, str], ...] = (
    ("battery", "pack_voltage_v", "batVolt"),
    ("temperatures", "battery_c", "batTemperature"),
    ("temperatures", "inverter_c", "invTemperation"),
    ("temperatures", "ambient_c", "ambientTemperation"),
    # The coldest cell is the FoxESS portal's "BMS battery temperature".
    ("temperatures", "cell_min_c", "bmsBatteryTemperature"),
)


class LocalGatewayError(Exception):
    """A gateway request failed.

    ``code`` is the problem document's stable machine-readable code
    (``insufficient_role``, ``inverter_offline``, ``write_unverified``, …),
    or ``unreachable`` for transport failures; ``None`` when the gateway
    answered with something that is not a problem document.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        problem: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.problem: dict[str, Any] = problem or {}


class GatewayTransientError(LocalGatewayError):
    """The gateway or inverter cannot take the request now; try later."""


class GatewayRefusedError(LocalGatewayError):
    """This write will not be accepted until the user changes something."""


class ScheduleChangedError(LocalGatewayError):
    """The table is not the one the write's ``revision`` names; nothing was
    written and no budget was spent."""


class GatewayBudgetError(LocalGatewayError):
    """The setting's write budget is spent; nothing was written."""

    @property
    def next_free_at(self) -> datetime.datetime | None:
        """When the next write to the setting is allowed."""
        value = _to_utc_iso(self.problem.get("next_free_at"))
        return None if value is None else datetime.datetime.fromisoformat(value)


class GatewayCommandError(LocalGatewayError):
    """The write was sent and not confirmed."""

    @property
    def applied(self) -> str:
        """``no``, ``partial`` or ``unknown``: what the inverter may hold."""
        return str(self.problem.get("applied") or "unknown")

    @property
    def inverter_exception(self) -> int | None:
        """The inverter's Modbus exception code, when it refused the write."""
        value = self.problem.get("inverter_exception")
        return value if isinstance(value, int) else None


_ERROR_CLASSES: dict[str, type[LocalGatewayError]] = {
    "unreachable": GatewayTransientError,
    "inverter_offline": GatewayTransientError,
    "device_not_identified": GatewayTransientError,
    "schedule_unknown": GatewayTransientError,
    "command_in_flight": GatewayTransientError,
    "write_unsupported": GatewayRefusedError,
    "write_unverified": GatewayRefusedError,
    "checks_failing": GatewayRefusedError,
    "insufficient_role": GatewayRefusedError,
    "unauthorized": GatewayRefusedError,
    "schedule_changed": ScheduleChangedError,
    "write_budget": GatewayBudgetError,
    "command_failed": GatewayCommandError,
}


def problem_to_error(status: int, body: Any) -> LocalGatewayError:
    """Build a :class:`LocalGatewayError` from an HTTP status and body."""
    if not isinstance(body, dict):
        return LocalGatewayError(f"Gateway returned HTTP {status}", status=status)
    code = body.get("code")
    title = body.get("title") or f"HTTP {status}"
    detail = body.get("detail")
    message = f"{title} ({code}): {detail}" if detail else f"{title} ({code})"
    if not isinstance(code, str):
        return LocalGatewayError(message, status=status, problem=body)
    error = _ERROR_CLASSES.get(code, LocalGatewayError)
    return error(message, status=status, code=code, problem=body)


# v0.12.0-rc.3 is the first release with both contracts control relies on: the
# schedule's ``revision`` (rc.2) and the inverter's maximum schedule power.
# A final release sorts after its candidates.
_FINAL = 1_000_000
_MIN_CONTROL_VERSION = (0, 12, 0, 3)
_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:-rc\.(\d+))?")


def supports_control(version: Any) -> bool:
    """Whether this gateway version can be written to safely.

    An unrecognised version (a source build) counts as too old: without the
    conditional write, a schedule write could undo somebody else's change.
    """
    match = _VERSION_RE.match(version) if isinstance(version, str) else None
    if match is None:
        return False
    major, minor, patch, candidate = match.groups()
    found = (int(major), int(minor), int(patch), int(candidate or _FINAL))
    return found >= _MIN_CONTROL_VERSION


def _to_utc_iso(value: Any) -> str | None:
    """Normalise a gateway RFC 3339 timestamp to a UTC ISO string."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(datetime.UTC).isoformat()


def _kw(watts: Any) -> float:
    try:
        return float(watts) / 1000.0
    except (TypeError, ValueError):
        return 0.0


def _map_power(power: dict[str, Any]) -> dict[str, float]:
    """Signed watts -> the cloud's directional kW variables."""
    grid = _kw(power.get("grid_w"))  # + import, - export
    battery = _kw(power.get("battery_w"))  # + charging, - discharging
    ac_port = _kw(power.get("ac_port_w"))  # + output, - input
    return {
        "pvPower": max(_kw(power.get("pv_w")), 0.0),
        "loadsPower": max(_kw(power.get("load_w")), 0.0),
        "gridConsumptionPower": max(grid, 0.0),
        "feedinPower": max(-grid, 0.0),
        "batChargePower": max(battery, 0.0),
        "batDischargePower": max(-battery, 0.0),
        "generationPower": max(ac_port, 0.0),
        "epsPower": max(_kw(power.get("eps_w")), 0.0),
    }


def _map_energy(energy: Any) -> dict[str, float]:
    """Lifetime counters (kWh) -> cloud counter names; nulls omitted."""
    if not isinstance(energy, dict):
        return {}
    data = {
        var: float(energy[field])
        for field, var in _ENERGY_MAP.items()
        if energy.get(field) is not None
    }
    # The cloud's throughput is the sum of the battery's own pair.
    if "batChargeEnergyToTal" in data and "totalDischargeKW" in data:
        data["energyThroughput"] = (
            data["batChargeEnergyToTal"] + data["totalDischargeKW"]
        )
    return data


def _freshness(as_of: Any, online: bool) -> dict[str, Any]:
    data: dict[str, Any] = {
        "_data_source": DATA_SOURCE_LOCAL,
        "_gateway_online": online,
    }
    stamp = _to_utc_iso(as_of)
    if stamp is not None:
        data["_data_last_update"] = stamp
    return data


def map_state(state: dict[str, Any]) -> dict[str, Any]:
    """Translate a ``GET /state`` body into coordinator data."""
    data: dict[str, Any] = {}
    data.update(_map_power(state.get("power") or {}))

    battery = state.get("battery") or {}
    if battery.get("soc_pct") is not None:
        data["SoC"] = battery["soc_pct"]

    for section, field, var in _OPTIONAL_VALUES:
        value = (state.get(section) or {}).get(field)
        if value is not None:
            data[var] = float(value)

    data.update(_map_energy(state.get("energy")))

    mode = (state.get("active_mode") or {}).get("mode")
    data["_work_mode"] = _WORK_MODE_MAP.get(mode) if isinstance(mode, str) else None

    data.update(_freshness(state.get("as_of"), bool(state.get("online"))))
    return data


def map_snapshot_event(event: dict[str, Any]) -> dict[str, Any]:
    """Translate an SSE ``snapshot`` payload (power, SoC, counters).

    Only the keys a snapshot actually carries are returned, so merging it
    over the last full ``/state`` never clobbers temperatures, counters or
    the work mode. A snapshot is evidence the inverter is live.
    """
    data: dict[str, Any] = dict(_map_power(event.get("power") or {}))
    if event.get("soc_pct") is not None:
        data["SoC"] = event["soc_pct"]
    data.update(_map_energy(event.get("energy")))
    data.update(_freshness(event.get("ts"), True))
    return data


class SSEParser:
    """Incremental ``text/event-stream`` decoder.

    :meth:`feed` accepts arbitrary chunks and returns the complete events
    they finish, as ``(id, event, data)`` with ``data`` JSON-decoded.
    Events whose data is not JSON are logged and skipped.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._id: int | None = None
        self._event: str | None = None
        self._data: list[str] = []
        self.last_event_id: int | None = None

    def feed(self, chunk: str) -> list[tuple[int | None, str, Any]]:
        self._buffer += chunk.replace("\r\n", "\n").replace("\r", "\n")
        events: list[tuple[int | None, str, Any]] = []
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            if line == "":
                event = self._dispatch()
                if event is not None:
                    events.append(event)
                continue
            if line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if field == "id":
                try:
                    self._id = int(value)
                except ValueError:
                    self._id = None
            elif field == "event":
                self._event = value
            elif field == "data":
                self._data.append(value)
        return events

    def _dispatch(self) -> tuple[int | None, str, Any] | None:
        event_id, name, lines = self._id, self._event, self._data
        self._id, self._event, self._data = None, None, []
        if event_id is not None:
            self.last_event_id = event_id
        if not lines:
            return None
        try:
            payload = json.loads("\n".join(lines))
        except ValueError:
            _LOGGER.warning("Gateway sent an undecodable %s event; skipped", name)
            return None
        return (event_id, name or "message", payload)


class FoxESSLocalClient:
    """Async HTTP client for one foxess-local gateway."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        token: str | None = None,
        *,
        timeout_s: float = 15.0,
    ) -> None:
        self._session = session
        self._base = base_url.rstrip("/")
        if not self._base.endswith(API_PREFIX):
            self._base += API_PREFIX
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._timeout = aiohttp.ClientTimeout(total=timeout_s)

    @property
    def base_url(self) -> str:
        return self._base

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{self._base}{path}"
        kwargs.setdefault("timeout", self._timeout)
        try:
            async with self._session.request(
                method, url, headers=self._headers, **kwargs
            ) as resp:
                try:
                    body = await resp.json(content_type=None)
                except (ValueError, aiohttp.ContentTypeError):
                    body = None
                if resp.status >= 400:
                    raise problem_to_error(resp.status, body)
                return body
        except (aiohttp.ClientError, TimeoutError) as err:
            raise GatewayTransientError(
                f"Cannot reach the gateway at {self._base}: {err}",
                code="unreachable",
            ) from err

    async def get_state(self) -> dict[str, Any]:
        body = await self._request("GET", "/state")
        if not isinstance(body, dict):
            raise LocalGatewayError("Gateway /state did not return an object")
        return body

    async def get_config(self) -> dict[str, Any]:
        body = await self._request("GET", "/config")
        return body if isinstance(body, dict) else {}

    async def get_compatibility(self) -> dict[str, Any]:
        body = await self._request("GET", "/compatibility")
        return body if isinstance(body, dict) else {}

    async def put_schedule(
        self, groups: list[dict[str, Any]], *, enabled: bool, revision: str
    ) -> dict[str, Any]:
        """Replace the 8-group table if it is still the one *revision* names.

        Returns the table the inverter confirmed, with its new ``revision``.
        The revision is required: without one the gateway would replace
        whatever the inverter holds by then, or queue the write for later.
        Repeating a write that already landed succeeds.
        """
        body = await self._request(
            "PUT",
            "/schedule",
            json={"enabled": enabled, "groups": groups, "revision": revision},
            timeout=_WRITE_TIMEOUT,
        )
        if not isinstance(body, dict):
            raise LocalGatewayError("Gateway /schedule did not return an object")
        return body

    async def put_work_mode(self, mode: str) -> None:
        """Set the base work mode (``SelfUse`` or ``Feedin``) directly."""
        await self._request(
            "PUT",
            "/work-mode",
            json={"work_mode": _DIRECT_MODES.get(mode, mode)},
            timeout=_WRITE_TIMEOUT,
        )

    async def iter_events(
        self, last_event_id: int | None = None
    ) -> AsyncGenerator[tuple[int | None, str, Any]]:
        """Yield SSE events until the stream ends or fails.

        The caller owns reconnection; :class:`LocalGatewayError` is raised
        for HTTP errors and transport failures alike.
        """
        headers = dict(self._headers)
        headers["Accept"] = "text/event-stream"
        if last_event_id is not None:
            headers["Last-Event-ID"] = str(last_event_id)
        # No total timeout on a stream; a silent stream is detected by the
        # caller from the 5 s snapshot heartbeat.
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10)
        parser = SSEParser()
        try:
            async with self._session.get(
                f"{self._base}/events", headers=headers, timeout=timeout
            ) as resp:
                if resp.status >= 400:
                    try:
                        body = await resp.json(content_type=None)
                    except (ValueError, aiohttp.ContentTypeError):
                        body = None
                    raise problem_to_error(resp.status, body)
                async for chunk in resp.content.iter_any():
                    for event in parser.feed(chunk.decode("utf-8", "replace")):
                        yield event
        except (aiohttp.ClientError, TimeoutError) as err:
            raise GatewayTransientError(
                f"Gateway event stream failed: {err}", code="unreachable"
            ) from err
