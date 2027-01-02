"""Simulated foxess-local gateway (``/api/v1``).

Serves the subset of the foxess-local REST + SSE contract the
integration's local backend consumes, rendered from the same
:class:`InverterModel` as the simulated cloud API — so a test can drive
physics once and observe it through either backend (C-028).

Shapes follow foxess-local's ``openapi.yaml`` 1.0.0: signed integer watts
(grid + import / - export, battery + charging / - discharging), a
``State`` snapshot, RFC 7807 problem documents with a stable ``code``,
and a ``text/event-stream`` of ``snapshot`` / ``connection`` / ``config``
events. Writes (``PUT /schedule``, ``PUT /work-mode``) follow v0.12.0-rc.3:
role and write gate, conditional on the schedule's ``revision``, rationed by
a token bucket, answered with the read-back.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import re
from typing import TYPE_CHECKING, Any

from aiohttp import web

if TYPE_CHECKING:
    from .model import InverterModel

PREFIX = "/api/v1"

SLOTS = 8

# Cloud work-mode names (model) -> gateway ScheduleWorkMode names.
_MODE_TO_GATEWAY: dict[str, str] = {
    "SelfUse": "self-use",
    "Feedin": "feed-in",
    "Backup": "backup",
    "ForceCharge": "force-charge",
    "ForceDischarge": "force-discharge",
    "PeakShaving": "peak-shaving",
    "PowerStation": "power-station",
}
_MODE_FROM_GATEWAY = {gateway: cloud for cloud, gateway in _MODE_TO_GATEWAY.items()}

# Fields that belong to a group's slot, not to the group: a write that leaves
# one out keeps what the slot holds, whoever set it.
_SLOT_FIELDS = ("import_limit_w", "export_limit_w", "after_cutoff", "pv")
_FORCE_MODES = ("force-charge", "force-discharge")

# ``local_gateway_refusal`` code -> HTTP status.
_REFUSAL_STATUS = {
    "write_unsupported": 501,
    "write_unverified": 403,
    "checks_failing": 409,
    "command_in_flight": 409,
    "device_not_identified": 503,
}

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _model(request: web.Request) -> InverterModel:
    result: InverterModel = request.app["model"]
    return result


def _problem(
    status: int, code: str, title: str, detail: str = "", **extra: Any
) -> web.Response:
    body: dict[str, Any] = {
        "type": "about:blank",
        "title": title,
        "status": status,
        "code": code,
    }
    if detail:
        body["detail"] = detail
    body.update(extra)
    return web.json_response(
        body, status=status, content_type="application/problem+json"
    )


def _authorised(request: web.Request) -> bool:
    token = _model(request).local_gateway_token
    if token is None:
        return True
    header = request.headers.get("Authorization", "")
    return header == f"Bearer {token}" or request.query.get("token") == token


def _unauthorised() -> web.Response:
    return _problem(401, "unauthorized", "Unauthorized", "missing or invalid token")


def _hhmm(hour: int, minute: int) -> str:
    return f"{hour:02d}:{minute:02d}"


def _disabled_group(index: int) -> dict[str, Any]:
    return {
        "index": index,
        "enabled": False,
        "start": "00:00",
        "end": "00:00",
        "work_mode": "self-use",
        "max_soc_pct": 100,
        "min_soc_on_grid_pct": 10,
        "fd_soc_pct": 10,
        "fd_pwr_w": 0,
    }


def _schedule(model: InverterModel) -> dict[str, Any]:
    """The 8-slot table, with its ``revision`` once it has been read."""
    enabled = [g for g in model.schedule_groups if g.enable][:SLOTS]
    # Slots are known for a table written here; the cloud API's list has none.
    slots = model.local_gateway_slots
    if len(slots) != len(enabled):
        slots = list(range(1, len(enabled) + 1))
    groups = [_disabled_group(i + 1) for i in range(SLOTS)]
    for slot, group in zip(slots, enabled, strict=True):
        mode = _MODE_TO_GATEWAY.get(group.workMode, "self-use")
        held = model.local_gateway_slot_fields.get(str(slot), {})
        groups[slot - 1] = {
            "index": slot,
            "enabled": True,
            "start": _hhmm(group.startHour, group.startMinute),
            "end": _hhmm(group.endHour, group.endMinute),
            "work_mode": mode,
            "max_soc_pct": group.maxSoc,
            "min_soc_on_grid_pct": group.minSocOnGrid,
            "fd_soc_pct": group.fdSoc,
            "fd_pwr_w": group.fdPwr,
            **{
                k: v
                for k, v in held.items()
                if mode in _FORCE_MODES or k not in ("after_cutoff", "pv")
            },
        }
    table: dict[str, Any] = {"enabled": model.scheduler_enabled, "groups": groups}
    if model.local_gateway_schedule_read:
        canonical = json.dumps(table, sort_keys=True).encode()
        table["revision"] = hashlib.sha256(canonical).hexdigest()[:16]
    return table


def _refill(model: InverterModel, setting: str) -> dict[str, Any]:
    """The setting's token bucket at the simulated time."""
    now = model.sim_time
    limit = model.local_gateway_budget_limit
    recharge = datetime.timedelta(seconds=model.local_gateway_budget_recharge_s)
    spent = [t for t in model.local_gateway_spent.get(setting, []) if t > now]
    model.local_gateway_spent[setting] = spent
    return {
        "limit": limit,
        "remaining": max(limit - len(spent), 0),
        "window_s": round(limit * recharge.total_seconds()),
        "recharge_s": round(recharge.total_seconds()),
        "next_free_at": spent[0].isoformat() if spent else None,
    }


def _spend(model: InverterModel, setting: str) -> None:
    """Take one token: it is back ``recharge_s`` after the one before it."""
    spent = model.local_gateway_spent.setdefault(setting, [])
    recharge = datetime.timedelta(seconds=model.local_gateway_budget_recharge_s)
    spent.append(max([model.sim_time, *spent]) + recharge)
    model.local_gateway_writes += 1


def _power(model: InverterModel) -> dict[str, int]:
    pv = model._fuzz(model.solar_kw)
    load = model._fuzz(model.load_kw)
    battery = model._fuzz(model.bat_charge_kw - model.bat_discharge_kw)
    grid = model._fuzz(model.grid_import_kw - model.grid_export_kw)
    return {
        "pv_w": round(pv * 1000),
        "grid_w": round(grid * 1000),
        "load_w": round(load * 1000),
        "ac_port_w": round((pv - battery) * 1000),
        "battery_w": round(battery * 1000),
        "eps_w": 0,
    }


def _battery_state(model: InverterModel) -> str:
    if model.bat_charge_kw > 0.01:
        return "charging"
    if model.bat_discharge_kw > 0.01:
        return "discharging"
    return "idle"


_ENERGY_FIELDS: tuple[tuple[str, str], ...] = (
    ("grid_export_kwh", "feedin_total_kwh"),
    ("grid_import_kwh", "grid_consumption_total_kwh"),
    ("pv_kwh", "pv_energy_total_kwh"),
    ("battery_charge_kwh", "charge_total_kwh"),
    ("battery_discharge_kwh", "discharge_total_kwh"),
    ("load_kwh", "loads_total_kwh"),
    ("output_kwh", "generation_total_kwh"),
)


# The battery's own counters (v0.12.0-rc.9), from its ~5 min snapshot.
_BMS_ENERGY_FIELDS: tuple[tuple[str, str], ...] = (
    ("bms_charge_kwh", "charge_total_kwh"),
    ("bms_discharge_kwh", "discharge_total_kwh"),
)


def _energy(model: InverterModel) -> dict[str, Any]:
    """The ``Energy`` schema: 0.1 kWh counters, null before read."""
    read = model.local_gateway_energy
    energy: dict[str, Any] = {
        field: round(getattr(model, attr), 1) if read else None
        for field, attr in _ENERGY_FIELDS + _BMS_ENERGY_FIELDS
    }
    energy["as_of"] = energy["bms_as_of"] = model.sim_time.isoformat() if read else None
    energy["sources"] = (
        {field: "register" for field, _ in _ENERGY_FIELDS}
        | {field: "bms" for field, _ in _BMS_ENERGY_FIELDS}
        if read
        else {}
    )
    return energy


def render_state(model: InverterModel) -> dict[str, Any]:
    """Build a foxess-local ``State`` body from the model."""
    capacity_wh = round(model.battery_capacity_kwh * 1000)
    soc = round(model.soc)
    active = model.get_active_mode()
    group = model.get_active_group()
    state: dict[str, Any] = {
        "ts": model.sim_time.isoformat(),
        "as_of": model.sim_time.isoformat(),
        "online": model.local_gateway_online,
        "power": _power(model),
        "battery": {
            "soc_pct": soc,
            "state": _battery_state(model),
            "stored_energy_wh": round(capacity_wh * soc / 100),
            "capacity_wh": capacity_wh,
            "pack_voltage_v": None,
            "bms_charge_limit_a": None,
        },
        "work_mode": _MODE_TO_GATEWAY.get(model.work_mode_direct, "self-use"),
        "active_mode": {
            "mode": _MODE_TO_GATEWAY.get(active, "self-use"),
            "source": "schedule" if group is not None else "base",
        },
        "eps_mode": "ups",
        "meter_compensation_w": 0,
        "limits": {"import_w": 30000, "export_w": model.max_grid_export_limit_w},
        "schedule": _schedule(model),
        "forward_mode": "telemetry_only",
        "identity": {
            "sn": model.device_sn,
            "model": model.device_type or "",
            "firmware": {"master": "1.73", "slave": "1.03", "manager": "1.71"},
            "verified_profile": "kh10-fw1.73" if model.device_type == "KH10" else None,
            "compatibility": {"live_values": "exact", "schedule": "exact"},
            "writes": {"work_mode": "verified", "schedule": "verified"},
            **(
                {}
                if model.local_gateway_max_power_w is None
                else {
                    "schedule_power": {
                        "max_w": model.local_gateway_max_power_w,
                        "source": "model",
                    }
                }
            ),
        },
        "inverter_state": "on-grid",
        "grid_connected": True,
        "temperatures": {
            "battery_c": model.battery_temperature,
            "inverter_c": None,
            "ambient_c": None,
            "cell_min_c": None,
            "cell_max_c": None,
        },
    }
    state["energy"] = _energy(model)
    state["write_budget"] = {
        setting: _refill(model, setting)
        for setting in ("work_mode", "schedule", "power_limits")
    }
    return state


def _snapshot(model: InverterModel) -> dict[str, Any]:
    snapshot: dict[str, Any] = {
        "ts": model.sim_time.isoformat(),
        "power": _power(model),
        "soc_pct": round(model.soc),
        "battery_state": _battery_state(model),
    }
    if model.local_gateway_energy:
        snapshot["energy"] = _energy(model)
    return snapshot


async def handle_state(request: web.Request) -> web.Response:
    if not _authorised(request):
        return _unauthorised()
    return web.json_response(render_state(_model(request)))


async def handle_config(request: web.Request) -> web.Response:
    if not _authorised(request):
        return _unauthorised()
    return web.json_response(
        {
            "raw_hours": 720,
            "bucket_days": 365,
            "version": _model(request).local_gateway_version,
            "public_access": _model(request).local_gateway_token is None,
            "time_zone": "UTC (UTC)",
            "time_zone_name": "UTC",
            "forward_mode": "telemetry_only",
            "utc_offset_s": 0,
            "inverter_clock_offset_s": 0,
        }
    )


def _invalid(field: str, message: str) -> web.Response:
    return _problem(
        400,
        "invalid_value",
        "Invalid value",
        f"{field}: {message}",
        errors=[{"field": field, "message": message}],
    )


def _write_gate(request: web.Request) -> web.Response | None:
    """The refusals every write shares, in the gateway's order."""
    model = _model(request)
    if not request.headers.get("Authorization") or not _authorised(request):
        return _unauthorised()  # public access never covers writes
    if model.local_gateway_role == "read-only":
        return _problem(
            403,
            "insufficient_role",
            "Insufficient role",
            required_role="standard",
            token_role="read-only",
        )
    refusal = model.local_gateway_refusal
    if refusal is not None:
        extra = {"reason": "unmapped"} if refusal == "write_unsupported" else {}
        return _problem(_REFUSAL_STATUS[refusal], refusal, "Write refused", **extra)
    if not model.local_gateway_online:
        return _problem(503, "inverter_offline", "Inverter offline")
    return None


def _over_budget(model: InverterModel, setting: str) -> web.Response | None:
    budget = _refill(model, setting)
    if budget["remaining"]:
        return None
    return _problem(
        429,
        "write_budget",
        "Too many writes",
        setting=setting,
        remaining=0,
        next_free_at=budget["next_free_at"],
    )


def _minutes(hhmm: str) -> int:
    return int(hhmm[:2]) * 60 + int(hhmm[3:])


def _check_groups(groups: Any) -> web.Response | None:
    """``PUT /schedule``'s validation of the table."""
    if not isinstance(groups, list) or len(groups) != SLOTS:
        return _invalid("groups", f"exactly {SLOTS} groups are required")
    windows: list[tuple[int, int]] = []
    for i, g in enumerate(groups):
        prefix = f"groups[{i}]"
        for field in ("start", "end"):
            if not _HHMM.match(str(g.get(field))):
                return _invalid(f"{prefix}.{field}", "must be HH:MM (00:00..23:59)")
        if g.get("work_mode") not in _MODE_FROM_GATEWAY:
            return _invalid(f"{prefix}.work_mode", "unknown work mode")
        if not g.get("enabled"):
            continue
        for field, low, high in (
            ("max_soc_pct", 10, 100),
            ("fd_soc_pct", 10, 100),
            ("min_soc_on_grid_pct", 0, 100),
            ("fd_pwr_w", 0, 10500),
        ):
            if not low <= g.get(field, -1) <= high:
                return _invalid(f"{prefix}.{field}", f"must be in {low}..{high}")
        if g["work_mode"] not in _FORCE_MODES:
            for field in ("after_cutoff", "pv"):
                if field in g:
                    return _invalid(f"{prefix}.{field}", "only force windows accept it")
        start, end = _minutes(g["start"]), _minutes(g["end"])
        if end <= start:
            return _invalid(f"{prefix}.end", "end must be after start")
        windows.append((start, end + 1))
    for i, (a_start, a_end) in enumerate(windows):
        for b_start, b_end in windows[i + 1 :]:
            apart = b_start >= a_end or a_start >= b_end
            nested = (a_start <= b_start and b_end <= a_end) or (
                b_start <= a_start and a_end <= b_end
            )
            if not apart and not nested:
                return _problem(400, "schedule_overlap", "Schedule overlap")
    return None


def _hold(model: InverterModel, enabled: bool, groups: list[dict[str, Any]]) -> None:
    """Make the inverter hold the table; left-out slot fields keep theirs."""
    slots = [g["index"] for g in groups if g["enabled"]]
    model.set_schedule(
        [
            {
                "enable": 1,
                "startHour": int(g["start"][:2]),
                "startMinute": int(g["start"][3:]),
                "endHour": int(g["end"][:2]),
                "endMinute": int(g["end"][3:]),
                "workMode": _MODE_FROM_GATEWAY[g["work_mode"]],
                "maxSoc": g["max_soc_pct"],
                "minSocOnGrid": g["min_soc_on_grid_pct"],
                "fdSoc": g["fd_soc_pct"],
                "fdPwr": g["fd_pwr_w"],
            }
            for g in groups
            if g["enabled"]
        ]
    )
    model.scheduler_enabled = enabled
    model.local_gateway_slots = slots
    for g in groups:
        held = model.local_gateway_slot_fields.setdefault(str(g["index"]), {})
        held.update({k: g[k] for k in _SLOT_FIELDS if k in g})
    model.tick(0)


def _content(table: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in table.items() if k != "revision"}


async def handle_put_schedule(request: web.Request) -> web.Response:
    model = _model(request)
    if (refused := _write_gate(request)) is not None:
        return refused
    body = await request.json()
    groups = body.get("groups")
    if (invalid := _check_groups(groups)) is not None:
        return invalid
    # The table's position is what numbers a group.
    groups = [
        {**g, "index": i + 1} if g["enabled"] else _disabled_group(i + 1)
        for i, g in enumerate(groups)
    ]
    held = _schedule(model)
    enabled = bool(body.get("enabled"))
    asked: dict[str, Any] = {
        "enabled": enabled,
        "groups": [
            {
                **{
                    k: v
                    for k, v in held["groups"][i].items()
                    if k in _SLOT_FIELDS
                    and g["enabled"]
                    and (g["work_mode"] in _FORCE_MODES or k.endswith("_limit_w"))
                },
                **{k: v for k, v in g.items() if k != "default"},
            }
            for i, g in enumerate(groups)
        ],
    }
    if asked == _content(held):
        return web.json_response(held)  # already held: not sent, costs nothing
    max_w = model.local_gateway_max_power_w
    for i, g in enumerate(asked["groups"]):
        # An unchanged group passes: an owner's own must not block other edits.
        if max_w is not None and g["fd_pwr_w"] > max_w and g != held["groups"][i]:
            return _invalid(f"groups[{i}].fd_pwr_w", f"must be in 0..{max_w}")
    revision = body.get("revision")
    if revision is not None and revision != held.get("revision"):
        return _problem(409, "schedule_changed", "Schedule changed", applied="no")
    if (spent := _over_budget(model, "schedule")) is not None:
        return spent

    fault = model.local_gateway_write_fault
    if fault == "refused":
        return _problem(
            502, "command_failed", "Command failed", applied="no", inverter_exception=3
        )
    _spend(model, "schedule")
    if fault == "partial":
        # The first changed group landed, the next one was refused.
        landed = list(held["groups"])
        first = next(i for i in range(SLOTS) if landed[i] != asked["groups"][i])
        landed[first] = groups[first]
        _hold(model, held["enabled"], landed)
        return _problem(
            502,
            "command_failed",
            "Command failed",
            applied="partial",
            inverter_exception=3,
        )
    _hold(model, enabled, groups)
    if fault == "timeout":
        return _problem(504, "command_failed", "Command failed", applied="unknown")
    return web.json_response(_schedule(model))


async def handle_put_work_mode(request: web.Request) -> web.Response:
    model = _model(request)
    if (refused := _write_gate(request)) is not None:
        return refused
    mode = (await request.json()).get("work_mode")
    if mode not in ("self-use", "feed-in"):
        return _invalid("work_mode", "must be self-use or feed-in")
    if _MODE_FROM_GATEWAY[mode] != model.work_mode_direct:
        if (spent := _over_budget(model, "work_mode")) is not None:
            return spent
        _spend(model, "work_mode")
        model.work_mode_direct = _MODE_FROM_GATEWAY[mode]
        model.tick(0)
    return web.json_response({"work_mode": mode})


async def handle_events(request: web.Request) -> web.StreamResponse:
    if not _authorised(request):
        return _unauthorised()
    model = _model(request)
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await resp.prepare(request)
    next_id = int(request.headers.get("Last-Event-ID", "0") or 0) + 1
    was_online: bool | None = None
    seen_writes = model.local_gateway_writes

    async def send(name: str, payload: dict[str, Any]) -> None:
        nonlocal next_id
        frame = f"id: {next_id}\nevent: {name}\ndata: {json.dumps(payload)}\n\n"
        next_id += 1
        await resp.write(frame.encode())

    try:
        while True:
            online = model.local_gateway_online
            if online != was_online and was_online is not None:
                await send("connection", {"state": "online" if online else "offline"})
            was_online = online
            if model.local_gateway_writes != seen_writes:
                seen_writes = model.local_gateway_writes
                await send(
                    "config",
                    {"changed": ["write-budget"], "state": render_state(model)},
                )
            if online:
                await send("snapshot", _snapshot(model))
            await asyncio.sleep(model.local_sse_interval_s)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    return resp


def register_routes(app: web.Application) -> None:
    app.router.add_get(f"{PREFIX}/state", handle_state)
    app.router.add_get(f"{PREFIX}/config", handle_config)
    app.router.add_get(f"{PREFIX}/events", handle_events)
    app.router.add_put(f"{PREFIX}/schedule", handle_put_schedule)
    app.router.add_put(f"{PREFIX}/work-mode", handle_put_work_mode)
