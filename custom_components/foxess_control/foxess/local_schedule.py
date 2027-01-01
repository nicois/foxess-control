"""Schedule tables: FoxESS cloud group shape <-> foxess-local gateway shape.

The integration builds and merges schedules as cloud groups (``workMode``,
``startHour``, ``fdPwr``, …). The gateway takes the inverter's table of 8
numbered groups instead (``PUT /schedule``). Both carry the same window
minutes: the numbers are the inverter's own registers, and the inverter runs
a group *through* its end minute.

Two properties of the gateway's table shape the mapping:

* **A group's slot matters.** Its import / export limit, solar flag and
  after-cut-off action belong to the slot, and a field left out of a write
  keeps what the slot holds. So a group the inverter already has stays in its
  slot and is sent back as it was read, and a new group states those fields
  rather than inheriting a previous owner's (an export limit of 0 would
  silently stop a discharge from exporting).
* **The lowest-numbered window holding the time wins**, so a new window
  inside an existing one takes a slot before it.
"""

from __future__ import annotations

from typing import Any

SLOTS = 8

# Modes without an entry here (``vpp-discharge``, anything newer) keep the
# gateway's name, so the unmanaged-mode guard (C-018) sees and refuses them.
_MODE_TO_CLOUD: dict[str, str] = {
    "self-use": "SelfUse",
    "feed-in": "Feedin",
    "backup": "Backup",
    "force-charge": "ForceCharge",
    "force-discharge": "ForceDischarge",
    "peak-shaving": "PeakShaving",
    "power-station": "PowerStation",
}
_MODE_TO_GATEWAY = {cloud: gateway for gateway, cloud in _MODE_TO_CLOUD.items()}

_NO_LIMIT_W = 100_000

# (cloud key, gateway key) of the plain integer fields.
_VALUES: tuple[tuple[str, str], ...] = (
    ("maxSoc", "max_soc_pct"),
    ("minSocOnGrid", "min_soc_on_grid_pct"),
    ("fdSoc", "fd_soc_pct"),
    ("fdPwr", "fd_pwr_w"),
)
_VALUE_DEFAULTS = {"maxSoc": 100, "minSocOnGrid": 10, "fdSoc": 10, "fdPwr": 0}


class ScheduleMappingError(ValueError):
    """The groups cannot be expressed as a gateway table."""


def _minutes(hhmm: str) -> int:
    hour, minute = hhmm.split(":")
    return int(hour) * 60 + int(minute)


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _window(group: dict[str, Any]) -> tuple[int, int]:
    """A cloud group's first and last minute."""
    return (
        group["startHour"] * 60 + group["startMinute"],
        group["endHour"] * 60 + group["endMinute"],
    )


def group_from_gateway(raw: dict[str, Any]) -> dict[str, Any]:
    """One enabled gateway group as a cloud group."""
    start, end = _minutes(raw["start"]), _minutes(raw["end"])
    mode = raw["work_mode"]
    group: dict[str, Any] = {
        "enable": 1,
        "startHour": start // 60,
        "startMinute": start % 60,
        "endHour": end // 60,
        "endMinute": end % 60,
        "workMode": _MODE_TO_CLOUD.get(mode, mode),
    }
    group.update({cloud: raw[gateway] for cloud, gateway in _VALUES})
    return group


def groups_from_gateway(schedule: dict[str, Any]) -> list[dict[str, Any]]:
    """The enabled groups of a gateway schedule as cloud groups, in order.

    Disabled groups hold nothing to keep: the gateway clears them on write.
    """
    return [group_from_gateway(g) for g in schedule["groups"] if g["enabled"]]


def _disabled(index: int) -> dict[str, Any]:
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


def _values(group: dict[str, Any]) -> dict[str, int]:
    return {
        gateway: int(group.get(cloud, _VALUE_DEFAULTS[cloud]))
        for cloud, gateway in _VALUES
    }


def _identity(group: dict[str, Any]) -> tuple[int, int, str]:
    return (*_window(group), group["workMode"])


def _new_group(
    group: dict[str, Any], placed: dict[int, dict[str, Any]]
) -> dict[str, Any]:
    """A gateway group for a window the inverter does not hold yet."""
    start, end = _window(group)
    # Cloud windows may touch (12:00-12:30, 12:30-13:00); the gateway refuses
    # two windows that share a minute. Give up the shared minute here rather
    # than changing a group that is not ours.
    others = [(_minutes(g["start"]), _minutes(g["end"])) for g in placed.values()]
    if any(first < start == last for first, last in others):
        start += 1
    if any(first == end < last for first, last in others):
        end -= 1
    if end <= start:
        raise ScheduleMappingError("the window is too short for the inverter")

    inside = [
        slot
        for slot, g in placed.items()
        if _minutes(g["start"]) <= start and end <= _minutes(g["end"])
    ]
    before = min(inside, default=SLOTS + 1)
    index = next((i for i in range(1, before) if i not in placed), None)
    if index is None:
        raise ScheduleMappingError("no free schedule group for this window")

    mode = _MODE_TO_GATEWAY.get(group["workMode"], group["workMode"])
    result: dict[str, Any] = {
        "index": index,
        "enabled": True,
        "start": _hhmm(start),
        "end": _hhmm(end),
        "work_mode": mode,
        **_values(group),
        "import_limit_w": _NO_LIMIT_W,
        "export_limit_w": _NO_LIMIT_W,
    }
    if mode in ("force-charge", "force-discharge"):
        result["after_cutoff"] = "self-use"
        result["pv"] = True
    return result


def groups_to_gateway(
    groups: list[dict[str, Any]], held: dict[str, Any]
) -> list[dict[str, Any]]:
    """The 8-group table that makes the inverter hold exactly *groups*.

    *held* is the gateway schedule they were derived from. A group it already
    has (same window and mode) keeps its slot and every field the cloud shape
    does not carry; the others take free slots.
    """
    slots = {
        _identity(group_from_gateway(raw)): raw
        for raw in held["groups"]
        if raw["enabled"]
    }
    placed: dict[int, dict[str, Any]] = {}
    new: list[dict[str, Any]] = []
    for group in groups:
        if not group.get("enable", 1):
            continue
        raw = slots.pop(_identity(group), None)
        if raw is None:
            new.append(group)
        else:
            merged = {**group_from_gateway(raw), **group}
            placed[raw["index"]] = {**raw, **_values(merged)}
    for group in new:
        added = _new_group(group, placed)
        placed[added["index"]] = added
    return [placed.get(i) or _disabled(i) for i in range(1, SLOTS + 1)]
