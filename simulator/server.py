"""FoxESS simulator HTTP/WS server.

Single aiohttp application serving REST API, WebSocket, web auth,
and backchannel endpoints.  Each ``create_app()`` call produces an
independent application with its own ``InverterModel`` so multiple
simulators can run in the same process without cross-contamination.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import logging
import time
from typing import Any

from aiohttp import WSMsgType, web

from . import local_gateway
from .model import InverterModel

_LOGGER = logging.getLogger(__name__)


def _model(request: web.Request) -> InverterModel:
    result: InverterModel = request.app["model"]
    return result


def _ws_clients(request: web.Request) -> list[web.WebSocketResponse]:
    result: list[web.WebSocketResponse] = request.app["ws_clients"]
    return result


async def _broadcast_ws(app: web.Application, msg: dict[str, Any]) -> None:
    """Send a message to all connected WebSocket clients."""
    ws_clients: list[web.WebSocketResponse] = app["ws_clients"]
    payload = json.dumps(msg)
    dead: list[web.WebSocketResponse] = []
    for ws in ws_clients:
        if ws.closed:
            dead.append(ws)
            continue
        try:
            await ws.send_str(payload)
        except (ConnectionResetError, ConnectionError, OSError):
            dead.append(ws)
    for ws in dead:
        ws_clients.remove(ws)


# ---------------------------------------------------------------------------
# REST API — /op/v0/
# ---------------------------------------------------------------------------


def _api_response(result: Any, errno: int = 0, msg: str = "success") -> web.Response:
    return web.json_response({"errno": errno, "msg": msg, "result": result})


def _check_signature(request: web.Request) -> web.Response | None:
    """Validate MD5 signature header when validation is enabled.

    The FoxESS Open API requires::

        signature = MD5(path + '\\r\\n' + token + '\\r\\n' + timestamp)

    where ``\\r\\n`` are the literal four characters, not CRLF bytes.
    """
    model = _model(request)
    if not model.validate_signatures:
        return None

    token = request.headers.get("token", "")
    timestamp = request.headers.get("timestamp", "")
    signature = request.headers.get("signature", "")

    if not token or not timestamp or not signature:
        return _api_response(None, errno=41808, msg="Invalid signature")

    if token != model.api_key:
        return _api_response(None, errno=41808, msg="Invalid signature")

    path = request.path
    expected = hashlib.md5(rf"{path}\r\n{token}\r\n{timestamp}".encode()).hexdigest()

    if signature != expected:
        return _api_response(None, errno=41808, msg="Invalid signature")

    return None


def _check_rate_limit(request: web.Request) -> web.Response | None:
    """Enforce autonomous per-endpoint rate limiting.

    When ``rate_limit_seconds`` > 0 on the model, any request to the same
    endpoint path within that window returns a FoxESS-style 41807 error.
    """
    model = _model(request)
    if model.rate_limit_seconds <= 0:
        return None

    endpoint = request.path
    now = time.monotonic()
    last_times: dict[str, float] = request.app["rate_limit_times"]
    last = last_times.get(endpoint, 0.0)
    if now - last < model.rate_limit_seconds:
        _LOGGER.debug("Rate-limited %s (%.1fs since last)", endpoint, now - last)
        return _api_response(None, errno=41807, msg="Too many requests")
    last_times[endpoint] = now
    return None


def _check_fault(request: web.Request) -> web.Response | None:
    model = _model(request)
    if model.active_fault is None:
        return None
    # Decrement remaining count; auto-clear when exhausted
    if model.fault_remaining > 0:
        model.fault_remaining -= 1
        if model.fault_remaining == 0:
            fault = model.active_fault
            model.active_fault = None
            # Return fault response for this last faulted request
            if fault == "api_down":
                return web.Response(status=503, text="Service Unavailable")
            if fault == "rate_limit":
                return _api_response(None, errno=40400, msg="Rate limit")
            if fault == "api_400":
                return web.Response(status=400, text="Bad Request")
            if fault == "api_500":
                return web.Response(status=500, text="Internal Server Error")
            return None
    if model.active_fault == "api_down":
        return web.Response(status=503, text="Service Unavailable")
    if model.active_fault == "rate_limit":
        return _api_response(None, errno=40400, msg="Rate limit")
    if model.active_fault == "api_400":
        return web.Response(status=400, text="Bad Request")
    if model.active_fault == "api_500":
        return web.Response(status=500, text="Internal Server Error")
    return None


async def _page_request(request: web.Request) -> tuple[int, int]:
    """Read ``currentPage`` / ``pageSize`` from a list POST body."""
    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError):
        body = {}
    if not isinstance(body, dict):
        body = {}
    try:
        page = int(body.get("currentPage") or 1)
    except (TypeError, ValueError):
        page = 1
    try:
        size = int(body.get("pageSize") or 10)
    except (TypeError, ValueError):
        size = 10
    return max(page, 1), max(size, 1)


def _page_result(rows: list[dict[str, Any]], page: int, size: int) -> dict[str, Any]:
    start = (page - 1) * size
    return {
        "data": rows[start : start + size],
        "currentPage": page,
        "pageSize": size,
        "total": len(rows),
    }


async def handle_device_list(request: web.Request) -> web.Response:
    if sig_err := _check_signature(request):
        return sig_err
    if rl := _check_rate_limit(request):
        return rl
    if fault := _check_fault(request):
        return fault
    page, size = await _page_request(request)
    return _api_response(_page_result(_model(request).listed_devices(), page, size))


async def handle_device_detail(request: web.Request) -> web.Response:
    if sig_err := _check_signature(request):
        return sig_err
    if rl := _check_rate_limit(request):
        return rl
    if fault := _check_fault(request):
        return fault
    serial = request.query.get("sn")
    detail = _model(request).get_device_detail_for(serial)
    if detail is None:
        return _api_response(None, errno=41930, msg="Device does not exist")
    return _api_response(detail)


async def handle_scheduler_properties(request: web.Request) -> web.Response:
    """Serve ``/op/v3/device/scheduler/get`` (declared field ranges).

    Returns HTTP 404 when the model marks the endpoint unsupported, so
    callers exercise the "properties unavailable" fallback path.
    """
    model = _model(request)
    if not model.scheduler_properties_supported:
        return web.Response(status=404, text="Not Found")
    if sig_err := _check_signature(request):
        return sig_err
    if rl := _check_rate_limit(request):
        return rl
    if fault := _check_fault(request):
        return fault
    return _api_response(model.get_scheduler_properties_response())


async def handle_real_query(request: web.Request) -> web.Response:
    if sig_err := _check_signature(request):
        return sig_err
    if rl := _check_rate_limit(request):
        return rl
    if fault := _check_fault(request):
        return fault
    body = await request.json()
    variables = body.get("variables", [])
    result = _model(request).get_real_time_response(variables)
    return _api_response(result)


async def handle_scheduler_get(request: web.Request) -> web.Response:
    model = _model(request)
    # null_schedule: return {"errno": 0, "result": null} like the real API
    # when no scheduler is configured (e.g. mode set via app instead of API).
    if model.active_fault == "null_schedule":
        if model.fault_remaining > 0:
            model.fault_remaining -= 1
            if model.fault_remaining == 0:
                model.active_fault = None
        return _api_response(None)
    if sig_err := _check_signature(request):
        return sig_err
    if rl := _check_rate_limit(request):
        return rl
    if fault := _check_fault(request):
        return fault
    return _api_response(model.get_schedule_response())


async def handle_scheduler_flag(request: web.Request) -> web.Response:
    """Serve ``/op/v1/device/scheduler/get/flag`` (master-switch state)."""
    model = _model(request)
    if sig_err := _check_signature(request):
        return sig_err
    if rl := _check_rate_limit(request):
        return rl
    if fault := _check_fault(request):
        return fault
    return _api_response(model.get_scheduler_flag_response())


async def handle_scheduler_set(request: web.Request) -> web.Response:
    """Serve ``/op/v1/device/scheduler/set/flag`` (master-switch write).

    The real cloud answers HTTP 404 on ``/op/v0/device/scheduler/set``
    (issues #16, #17, #30), so the simulator does not serve that path.

    Returns HTTP 404 when ``scheduler_set_supported`` is False (firmware /
    region without the endpoint) and errno 40257 when the device declares
    no scheduler support at all, so callers exercise both failure paths.

    A request asking for ``enable: 0`` is counted **before** any of those
    checks: the counter records that the caller asked, which is what an E2E
    test needs to assert a default install never even tries (the resulting
    switch position alone cannot distinguish "did not ask" from "asked and
    was refused").
    """
    model = _model(request)
    body = await request.json()
    if not body.get("enable", 0):
        model.scheduler_disable_attempts += 1
    if not model.scheduler_set_supported:
        return web.Response(status=404, text="Not Found")
    if sig_err := _check_signature(request):
        return sig_err
    if rl := _check_rate_limit(request):
        return rl
    if fault := _check_fault(request):
        return fault
    if not model.scheduler_supported:
        return _api_response(
            None, errno=40257, msg="Parameters do not meet expectations"
        )
    model.scheduler_enabled = bool(body.get("enable", 0))
    _LOGGER.info("Mode Scheduler master switch: %s", model.scheduler_enabled)
    model.tick(0)
    return _api_response(None)


async def handle_scheduler_enable(request: web.Request) -> web.Response:
    """Serve ``/op/v0`` and ``/op/v1`` ``device/scheduler/enable``.

    The two versions take the same flat group fields; v1 also requires
    ``maxSoc`` on every group.  Which versions a device accepts is set by
    ``schedule_v0_accepted`` / ``schedule_v1_accepted`` (issue #28).
    """
    model = _model(request)
    version = "v1" if request.path.startswith("/op/v1/") else "v0"
    if version == "v1" and not model.schedule_v1_accepted:
        return web.Response(status=404, text="Not Found")
    if sig_err := _check_signature(request):
        return sig_err
    if rl := _check_rate_limit(request):
        return rl
    if fault := _check_fault(request):
        return fault
    body = await request.json()
    groups = body.get("groups", [])
    if version == "v0" and not model.schedule_v0_accepted:
        _LOGGER.info("Schedule rejected: device does not accept v0 writes")
        model.schedule_rejected_versions.append("v0")
        return _api_response(
            None, errno=40257, msg="Parameters do not meet expectations"
        )
    if version == "v1" and any("maxSoc" not in g for g in groups):
        _LOGGER.info("Schedule rejected: v1 group without maxSoc")
        model.schedule_rejected_versions.append("v1")
        return _api_response(
            None, errno=40257, msg="Parameters do not meet expectations"
        )

    # Validate constraints
    for g in groups:
        fd_soc = g.get("fdSoc", 100)
        if fd_soc < 11:
            return _api_response(None, errno=40257, msg="fdSoc < 11")
        min_soc_on_grid = g.get("minSocOnGrid", 0)
        if min_soc_on_grid > fd_soc:
            return _api_response(None, errno=40257, msg="minSocOnGrid > fdSoc")
        # Values outside the device-declared ranges (see
        # /op/v3/device/scheduler/get) are rejected with the same errno the
        # live API returns — issues #12, #14, #17.
        if reason := model.check_schedule_group(g):
            _LOGGER.info("Schedule rejected: %s", reason)
            return _api_response(
                None, errno=40257, msg="Parameters do not meet expectations"
            )

    # Check for overlaps
    for i, a in enumerate(groups):
        for b in groups[i + 1 :]:
            a_start = a.get("startHour", 0) * 60 + a.get("startMinute", 0)
            a_end = a.get("endHour", 0) * 60 + a.get("endMinute", 0)
            b_start = b.get("startHour", 0) * 60 + b.get("startMinute", 0)
            b_end = b.get("endHour", 0) * 60 + b.get("endMinute", 0)
            if a_start < b_end and b_start < a_end:
                return _api_response(None, errno=42023, msg="Time overlap")

    if model.silent_drop_schedule:
        # Firmware ACKs but does not apply (issue #11 test seam).
        _LOGGER.info("Schedule silently dropped (silent_drop_schedule)")
        return _api_response(None)
    if model.scheduler_enable_implies_on:
        # Whether the real API couples these is UNVERIFIED — the knob lets
        # tests pin both behaviours.  See the field docstring in model.py.
        model.scheduler_enabled = True
    model.set_schedule(groups)
    model.schedule_write_versions.append(version)
    _LOGGER.info("Schedule set (%s): %d groups", version, len(model.schedule_groups))
    return _api_response(None)


async def handle_setting_get(request: web.Request) -> web.Response:
    """Serve ``/op/v0/device/setting/get`` (one direct device setting).

    Note the body key is ``sn``, not the ``deviceSN`` the scheduler
    endpoints use — the live API is inconsistent about this.
    """
    if sig_err := _check_signature(request):
        return sig_err
    if rl := _check_rate_limit(request):
        return rl
    if fault := _check_fault(request):
        return fault
    body = await request.json()
    result = _model(request).get_setting_response(str(body.get("key", "")))
    if result is None:
        return _api_response(
            None, errno=40257, msg="Parameters do not meet expectations"
        )
    return _api_response(result)


async def handle_setting_set(request: web.Request) -> web.Response:
    """Serve ``/op/v0/device/setting/set`` (write one direct device setting).

    Unlike the scheduler, this reaches the device's own settings, so a
    ``MinSocOnGrid`` below the schedule path's declared floor of 10 is
    accepted here (issue #4).

    Returns HTTP 404 when ``setting_set_supported`` is False, mirroring
    ``handle_scheduler_set``: a firmware or region that serves the read
    half of the pair but not the write half.

    Counted before any check, for the same reason as
    ``handle_scheduler_set``: a test asserting a default install writes
    nothing needs to see the attempt, not just its outcome.
    """
    model = _model(request)
    model.setting_set_attempts += 1
    if not model.setting_set_supported:
        return web.Response(status=404, text="Not Found")
    if sig_err := _check_signature(request):
        return sig_err
    if rl := _check_rate_limit(request):
        return rl
    if fault := _check_fault(request):
        return fault
    body = await request.json()
    reason = model.apply_setting(str(body.get("key", "")), str(body.get("value", "")))
    if reason is not None:
        _LOGGER.info("Setting rejected: %s", reason)
        return _api_response(
            None, errno=40257, msg="Parameters do not meet expectations"
        )
    _LOGGER.info("Setting %s = %s", body.get("key"), body.get("value"))
    model.tick(0)
    return _api_response(None)


async def handle_plant_list(request: web.Request) -> web.Response:
    if sig_err := _check_signature(request):
        return sig_err
    if rl := _check_rate_limit(request):
        return rl
    if fault := _check_fault(request):
        return fault
    page, size = await _page_request(request)
    return _api_response(_page_result(_model(request).listed_plants(), page, size))


async def handle_plant_detail(request: web.Request) -> web.Response:
    if sig_err := _check_signature(request):
        return sig_err
    if rl := _check_rate_limit(request):
        return rl
    if fault := _check_fault(request):
        return fault
    station_id = request.query.get("id", "")
    detail = _model(request).get_plant_detail(station_id)
    if detail is None:
        return _api_response(None, errno=41930, msg="Plant does not exist")
    return _api_response(detail)


async def handle_battery_soc_get(request: web.Request) -> web.Response:
    if sig_err := _check_signature(request):
        return sig_err
    if rl := _check_rate_limit(request):
        return rl
    if fault := _check_fault(request):
        return fault
    model = _model(request)
    return _api_response(
        {
            "minSoc": model.min_soc,
            "minSocOnGrid": model.min_soc_on_grid,
        }
    )


async def handle_battery_soc_set(request: web.Request) -> web.Response:
    if sig_err := _check_signature(request):
        return sig_err
    if rl := _check_rate_limit(request):
        return rl
    if fault := _check_fault(request):
        return fault
    body = await request.json()
    model = _model(request)
    model.min_soc = body.get("minSoc", model.min_soc)
    model.min_soc_on_grid = body.get("minSocOnGrid", model.min_soc_on_grid)
    return _api_response(None)


# ---------------------------------------------------------------------------
# Web Portal Auth — /basic/v0/
# ---------------------------------------------------------------------------


async def handle_login(request: web.Request) -> web.Response:
    """Serve the v1 and v2 web logins, which differ in path and body."""
    model = _model(request)
    is_v2 = request.path == "/foxess/biz/auth/login"
    model.web_login_attempts.append("v2" if is_v2 else "v1")
    if model.active_fault == "wrong_password":
        return _api_response(None, errno=41038, msg="Incorrect password")
    body = await request.json()
    username = body.get("account" if is_v2 else "user")
    _LOGGER.info("Login: user=%s", username)
    accepted = model.web_login_v2_accepted if is_v2 else model.web_login_v1_accepted
    if not username or not accepted:
        return _api_response(
            None,
            errno=41030,
            msg="Username not found. Please check the spelling or try another username",
        )
    return _api_response({"token": f"sim-token-{model.device_sn}"})


# ---------------------------------------------------------------------------
# Web Portal — /dew/v0/
# ---------------------------------------------------------------------------


async def handle_web_device_detail(request: web.Request) -> web.Response:
    model = _model(request)
    return _api_response(
        {
            "battery": {
                "temperature": {"value": model.battery_temperature, "unit": "℃"},
            },
        }
    )


# ---------------------------------------------------------------------------
# WebSocket — /dew/v0/wsmaitian
# ---------------------------------------------------------------------------


async def handle_ws(request: web.Request) -> web.WebSocketResponse:
    model = _model(request)
    ws_clients = _ws_clients(request)
    if model.active_fault == "ws_refuse":
        raise web.HTTPForbidden(text="WebSocket refused")
    # No heartbeat — matches FoxESS cloud behaviour where the server
    # does not send pings.  The client's heartbeat=20 sends pings but
    # if the server doesn't respond, aiohttp may close the connection.
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    ws["connected_at"] = asyncio.get_running_loop().time()
    ws_clients.append(ws)
    _LOGGER.info(
        "WebSocket connected (clients=%d, active=newest only)",
        len(ws_clients),
    )

    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                if msg.data == "getdata":
                    reply = model.get_ws_message()
                    cutoff = model.ws_stream_cutoff_s
                    age = asyncio.get_running_loop().time() - ws["connected_at"]
                    if cutoff > 0 and age >= cutoff:
                        # past the cut the cloud answers with a cached frame
                        reply["result"]["timeDiff"] = model.ws_cached_time_diff
                    await ws.send_json(reply)
            elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSED):
                break
    finally:
        if ws in ws_clients:
            ws_clients.remove(ws)
        _LOGGER.info("WebSocket disconnected (clients=%d)", len(ws_clients))

    return ws


async def _auto_tick_loop(app: web.Application) -> None:
    """Background task: tick the model forward in real time (5s steps)."""
    model: InverterModel = app["model"]
    try:
        while True:
            await asyncio.sleep(5)
            model.tick(5)
    except asyncio.CancelledError:
        pass


async def _ws_push_loop(app: web.Application) -> None:
    """Background task: push WS messages every 5 seconds.

    Only the NEWEST client receives real data — older connections
    receive stale keepalive messages (high timeDiff) that prevent
    the client's receive() from timing out but carry no useful data.
    This replicates FoxESS cloud behaviour where a new web/app login
    takes over the stream but the old connection stays alive.

    With ``model.ws_stream_cutoff_s`` > 0 every client additionally goes
    completely silent that many seconds after it connected (socket open,
    no frames - what the real cloud does ~300 s after each connect).
    """
    model: InverterModel = app["model"]
    ws_clients: list[web.WebSocketResponse] = app["ws_clients"]
    try:
        loop = asyncio.get_running_loop()
        while True:
            # Sleep in slices so a shortened interval (tests) takes effect
            # at once instead of after the previous, possibly 5 s, sleep.
            slept_from = loop.time()
            while (left := model.ws_push_interval_s - (loop.time() - slept_from)) > 0:
                await asyncio.sleep(min(left, 0.05))
            if not ws_clients or model.active_fault == "ws_disconnect":
                continue
            msg = json.dumps(model.get_ws_message())
            stale_msg = json.dumps({"errno": 0, "result": {"timeDiff": 999}})
            cutoff = model.ws_stream_cutoff_s
            for i, ws in enumerate(list(ws_clients)):
                if ws.closed:
                    continue
                if cutoff > 0 and loop.time() - ws.get("connected_at", 0.0) >= cutoff:
                    continue  # stream ended for this connection
                try:
                    if i == len(ws_clients) - 1:
                        await ws.send_str(msg)
                    else:
                        await ws.send_str(stale_msg)
                except (ConnectionResetError, ConnectionError, OSError):
                    pass
    except asyncio.CancelledError:
        pass


# ---------------------------------------------------------------------------
# Backchannel — /sim/
# ---------------------------------------------------------------------------


async def handle_sim_state(request: web.Request) -> web.Response:
    return web.json_response(_model(request).to_dict())


async def handle_sim_set(request: web.Request) -> web.Response:
    body = await request.json()
    model = _model(request)
    for key, value in body.items():
        if not hasattr(model, key):
            continue
        if key == "sim_time" and isinstance(value, str):
            # ``sim_time`` is a datetime; a raw JSON string would break
            # tick().  Coercing lets a test pin simulated wall-clock time
            # so window matching is deterministic (C-031) — a 00:00-23:59
            # group is otherwise "not active" for the one minute at 23:59.
            setattr(model, key, datetime.datetime.fromisoformat(value))
            continue
        setattr(model, key, value)
    # Re-tick to update derived values
    model.tick(0)
    return web.json_response({"ok": True})


async def handle_sim_tick(request: web.Request) -> web.Response:
    body = await request.json()
    seconds = body.get("seconds", 5)
    model = _model(request)
    model.tick(seconds)
    return web.json_response(model.to_dict())


async def handle_sim_fast_forward(request: web.Request) -> web.Response:
    body = await request.json()
    total_seconds = body.get("seconds", 300)
    step = body.get("step", 5)
    ws_delay = body.get("ws_delay", 0.01)

    model = _model(request)
    ws_clients = _ws_clients(request)
    steps = int(total_seconds / step)
    for _ in range(steps):
        model.tick(step)
        if ws_clients:
            await _broadcast_ws(request.app, model.get_ws_message())
            if ws_delay > 0:
                await asyncio.sleep(ws_delay)

    return web.json_response(model.to_dict())


async def handle_sim_fault(request: web.Request) -> web.Response:
    body = await request.json()
    fault_type = body.get("type")
    count = body.get("count", 0)  # 0 = permanent
    model = _model(request)
    ws_clients = _ws_clients(request)
    model.active_fault = fault_type
    model.fault_remaining = count
    _LOGGER.info("Fault injected: %s (count=%d)", fault_type, count)

    if fault_type in ("ws_disconnect", "ws_refuse"):
        for ws in list(ws_clients):
            await ws.close()
        ws_clients.clear()

    return web.json_response({"ok": True, "fault": fault_type})


async def handle_sim_clear_fault(request: web.Request) -> web.Response:
    _model(request).active_fault = None
    return web.json_response({"ok": True})


async def handle_sim_fuzzing(request: web.Request) -> web.Response:
    body = await request.json()
    model = _model(request)
    model.fuzzing = body.get("enabled", True)
    return web.json_response({"ok": True, "fuzzing": model.fuzzing})


async def handle_sim_ws_unit(request: web.Request) -> web.Response:
    body = await request.json()
    model = _model(request)
    model.ws_unit = body.get("unit", "W")
    return web.json_response({"ok": True, "unit": model.ws_unit})


async def handle_sim_ws_stale(request: web.Request) -> web.Response:
    body = await request.json()
    model = _model(request)
    model.ws_time_diff = body.get("timeDiff", 5)
    return web.json_response({"ok": True, "timeDiff": model.ws_time_diff})


async def handle_sim_reset(request: web.Request) -> web.Response:
    _model(request).reset()
    request.app["rate_limit_times"].clear()
    return web.json_response({"ok": True})


# ---------------------------------------------------------------------------
# App assembly
# ---------------------------------------------------------------------------


def create_app() -> web.Application:
    app = web.Application()
    app["model"] = InverterModel()
    app["ws_clients"] = []
    app["rate_limit_times"] = {}  # endpoint -> last request monotonic time

    # REST API
    app.router.add_post("/op/v0/device/list", handle_device_list)
    app.router.add_get("/op/v0/device/detail", handle_device_detail)
    app.router.add_post("/op/v0/device/real/query", handle_real_query)
    app.router.add_post("/op/v0/device/scheduler/get", handle_scheduler_get)
    app.router.add_post("/op/v3/device/scheduler/get", handle_scheduler_properties)
    app.router.add_post("/op/v0/device/scheduler/enable", handle_scheduler_enable)
    app.router.add_post("/op/v1/device/scheduler/enable", handle_scheduler_enable)
    app.router.add_post("/op/v1/device/scheduler/get/flag", handle_scheduler_flag)
    app.router.add_post("/op/v1/device/scheduler/set/flag", handle_scheduler_set)
    app.router.add_post("/op/v0/device/setting/get", handle_setting_get)
    app.router.add_post("/op/v0/device/setting/set", handle_setting_set)
    app.router.add_get("/op/v0/device/battery/soc/get", handle_battery_soc_get)
    app.router.add_post("/op/v0/device/battery/soc/set", handle_battery_soc_set)
    app.router.add_post("/op/v0/plant/list", handle_plant_list)
    app.router.add_get("/op/v0/plant/detail", handle_plant_detail)

    # Web portal auth
    app.router.add_post("/basic/v0/user/login", handle_login)
    app.router.add_post("/foxess/biz/auth/login", handle_login)

    # Web portal data
    app.router.add_get("/dew/v0/device/detail", handle_web_device_detail)

    # WebSocket
    app.router.add_get("/dew/v0/wsmaitian", handle_ws)

    # foxess-local gateway (local backend)
    local_gateway.register_routes(app)

    # Backchannel
    app.router.add_get("/sim/state", handle_sim_state)
    app.router.add_post("/sim/set", handle_sim_set)
    app.router.add_post("/sim/tick", handle_sim_tick)
    app.router.add_post("/sim/fast_forward", handle_sim_fast_forward)
    app.router.add_post("/sim/fault", handle_sim_fault)
    app.router.add_post("/sim/clear_fault", handle_sim_clear_fault)
    app.router.add_post("/sim/fuzzing", handle_sim_fuzzing)
    app.router.add_post("/sim/ws_unit", handle_sim_ws_unit)
    app.router.add_post("/sim/ws_stale", handle_sim_ws_stale)
    app.router.add_post("/sim/reset", handle_sim_reset)

    async def start_background(app: web.Application) -> None:
        app["auto_tick_task"] = asyncio.create_task(_auto_tick_loop(app))
        app["ws_push_task"] = asyncio.create_task(_ws_push_loop(app))

    async def stop_background(app: web.Application) -> None:
        app["auto_tick_task"].cancel()
        app["ws_push_task"].cancel()
        await app["auto_tick_task"]
        await app["ws_push_task"]

    app.on_startup.append(start_background)
    app.on_cleanup.append(stop_background)

    return app
