"""High-level inverter control: work modes and battery state."""

from __future__ import annotations

import datetime
import logging
import threading
import time
from typing import TYPE_CHECKING, Any

import requests

from ..smart_battery.events import SCHEDULE_WRITE, emit_event
from ..smart_battery.logging import attach_diagnostic_context
from ..smart_battery.types import MinSocSettings, ScheduleGroup, WorkMode
from .client import FoxESSApiError
from .schedule_ledger import ScheduleLedger

if TYPE_CHECKING:
    from collections.abc import Callable

    from .client import FoxESSClient

__all__ = ["Inverter", "MinSocSettings", "ScheduleGroup", "WorkMode"]

_LOGGER = logging.getLogger(__name__)

_SCHEDULE_ENDPOINT = "/op/v0/device/scheduler/enable"
# Issue #28: an EVO 10-5H refuses every v0 write with errno 40257 and accepts
# v1, which takes the same flat group fields plus ``maxSoc``.  Which version
# a device needs is not knowable in advance; see :meth:`Inverter._post_schedule`.
_SCHEDULE_ENDPOINTS: dict[str, str] = {
    "v0": _SCHEDULE_ENDPOINT,
    "v1": "/op/v1/device/scheduler/enable",
}
SCHEDULE_API_AUTO = "auto"
SCHEDULE_API_VERSIONS: tuple[str, ...] = (SCHEDULE_API_AUTO, "v0", "v1")
# ``maxSoc`` written on v1 groups that do not carry one: the charge ceiling,
# so "no ceiling" is 100 %, clamped to the device-declared range if any.
_DEFAULT_MAX_SOC = 100

# Returns, per device, a ``properties`` map describing the accepted range
# of every schedule-group field plus the supported work-mode enumeration.
# Read-only; the write itself still goes to ``_SCHEDULE_ENDPOINT``.
_SCHEDULER_PROPERTIES_ENDPOINT = "/op/v3/device/scheduler/get"

# The Mode Scheduler *master switch*: schedule groups only drive the
# inverter while it is on.  Distinct from the per-group ``enable`` field
# and from the group list itself — removing every group does not turn the
# switch off (issue #16).
_SCHEDULER_FLAG_ENDPOINT = "/op/v1/device/scheduler/get/flag"
_SCHEDULER_SET_ENDPOINT = "/op/v1/device/scheduler/set/flag"

# The device's own settings, reached *without* the Mode Scheduler.  Note
# these take ``sn`` where the scheduler endpoints take ``deviceSN``.
_SETTING_GET_ENDPOINT = "/op/v0/device/setting/get"
_SETTING_SET_ENDPOINT = "/op/v0/device/setting/set"

# Setting keys used by this module.  ``WorkMode`` here is the *device*
# work mode, not a schedule group's ``workMode`` field.
_SETTING_WORK_MODE = "WorkMode"

# A device work mode no schedule group of ours uses, so not a ``WorkMode``.
PEAK_SHAVING = "PeakShaving"
# What the inverter can report.  Anything else is shown as unknown, because
# the work mode sensor is an enum and rejects values it does not list.
REPORTED_WORK_MODES = (*(mode.value for mode in WorkMode), PEAK_SHAVING)

# How long the switch and the device's own work mode are trusted between
# reads (issue #20).  Each read counts against the daily API limit.
_SWITCH_MAX_AGE_S = 900

# Mapping from schedule-group field name to the (lower-cased) key the API
# uses for it in the declared ``properties`` map.  Only fields whose value
# this module chooses are listed; the time fields are already bounded by
# construction (C-009).
_CLAMPED_FIELDS: tuple[tuple[str, str], ...] = (
    ("fdPwr", "fdpwr"),
    ("fdSoc", "fdsoc"),
    ("minSocOnGrid", "minsocongrid"),
    ("maxSoc", "maxsoc"),
)

_PLACEHOLDER_WORK_MODES = frozenset({"Invalid", ""})


def _real_time_sample(result: Any) -> str | None:
    """The cloud's sample ``time`` of a real-time query response, or ``None``.

    Kept as the raw string and only ever compared for equality: an unchanged
    ``time`` means the cloud answered with the same sample (issue #41), and
    comparing strings avoids parsing a format FoxESS does not document.
    """
    if isinstance(result, list) and result:
        first = result[0]
        if isinstance(first, dict):
            sample = first.get("time")
            if isinstance(sample, str) and sample:
                return sample
    return None


def _parse_real_time(result: Any) -> dict[str, Any]:
    """Extract variable->value map from the real-time query response.

    The API returns [{datas: [{variable, value, ...}, ...], deviceSN, time}].
    """
    if isinstance(result, list) and result:
        first = result[0]
        if isinstance(first, dict) and "datas" in first:
            return {d["variable"]: d["value"] for d in first["datas"]}
        if isinstance(first, dict) and "variable" in first:
            return {d["variable"]: d["value"] for d in result}
    return {}


_PLANT_LIST = "/op/v0/plant/list"
_DEVICE_LIST = "/op/v0/device/list"
_DEVICE_DETAIL = "/op/v0/device/detail"
_PLANT_DETAIL = "/op/v0/plant/detail"
_PAGE_SIZE = 10
_MAX_PAGES = 50
_STATION_KEYS = ("stationID", "stationId", "plantId", "plantID")


def _dict_rows(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _page_rows(result: Any) -> tuple[list[dict[str, Any]], int | None]:
    """Return ``(rows, total)`` from a paginated Open API result."""
    if not isinstance(result, dict):
        return [], None
    total = result.get("total")
    return _dict_rows(result.get("data")), total if isinstance(total, int) else None


def _serial_equal(candidate: object, serial: str) -> bool:
    return (
        isinstance(candidate, str)
        and candidate.strip().upper() == serial.strip().upper()
    )


def _station_id(record: dict[str, Any]) -> str | None:
    """Read a plant id from a device or plant record."""
    for key in _STATION_KEYS:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
    return None


def _group_in_force(
    groups: list[dict[str, Any]], now: datetime.datetime
) -> dict[str, Any] | None:
    """Return the enabled schedule group whose window contains *now*.

    Windows may wrap midnight.  ``None`` means no group drives the inverter,
    so it follows its own work mode, which need not be self-use.
    """
    cur_minutes = now.hour * 60 + now.minute
    for group in groups:
        if group.get("enable") != 1:
            continue
        start = group.get("startHour", 0) * 60 + group.get("startMinute", 0)
        end = group.get("endHour", 0) * 60 + group.get("endMinute", 0)
        covers = start <= cur_minutes < end or (
            start > end and (cur_minutes >= start or cur_minutes < end)
        )
        if covers:
            return group
    return None


def active_work_mode(
    groups: list[dict[str, Any]], now: datetime.datetime
) -> WorkMode | None:
    """Return the mode of the group in force at *now*. No API call.

    ``None`` when no group is, or when its mode is not one we know.
    """
    group = _group_in_force(groups, now)
    try:
        return WorkMode(group.get("workMode", "")) if group is not None else None
    except ValueError:
        return None


class Inverter:
    """Manage a single FoxESS inverter."""

    # Multiplier applied to the inverter's rated capacity (kW) to derive
    # the fdPwr value in watts.  The FoxESS app uses capacity * 1050.
    CAPACITY_TO_FD_PWR = 1050

    def __init__(
        self,
        client: FoxESSClient,
        serial_number: str,
        schedule_api_version: str = SCHEDULE_API_AUTO,
    ) -> None:
        self.client = client
        self.sn = serial_number
        if schedule_api_version not in SCHEDULE_API_VERSIONS:
            schedule_api_version = SCHEDULE_API_AUTO
        # The user's choice: ``auto`` (v0, falling back to v1 on a v0 40257)
        # or a pinned ``v0`` / ``v1``.  See :meth:`_post_schedule`.
        self.schedule_api_version = schedule_api_version
        # ``auto`` only: set to "v1" once a v0 write was refused and v1 took
        # it, so later writes skip the doomed v0 attempt.  Per process: one
        # wasted call per restart is the price of never guessing.
        self._learned_schedule_version: str | None = None
        # The sample ``time`` of the last :meth:`get_real_time` response
        # (issue #41); ``None`` if the response carried none.
        self.last_real_time_sample: str | None = None
        # ``auto`` only: True once a v0 write has succeeded.  After that a
        # v0 40257 is about the values, not the endpoint, so no v1 retry.
        self._v0_confirmed = False
        self._max_power_w: int | None = None
        self._device_type: str | None = None
        self._schedule_cache: dict[str, Any] | None = None
        # Issues #20, #26: whether the master switch is off, and the device's
        # own work mode, which it follows then and outside every group's
        # window.  ``_switch_read_at`` is monotonic; ``None`` means a write
        # of ours made the last answer out of date.  ``_own_mode_read`` is
        # whether that read asked for the own mode too.
        self._scheduler_off = False
        self._device_mode: str | None = None
        self._own_mode_read = False
        self._switch_read_at: float | None = None
        self._switch_writes = 0
        self._switch_lock = threading.Lock()
        self._on_schedule_written: Callable[[], None] | None = None
        self._scheduler_properties: dict[str, Any] | None = None
        self._scheduler_properties_probed = False
        self._scheduler_max_group_count: int | None = None
        self._warned_work_modes: set[str] = set()
        self._warned_scheduler_enable = False
        # Whether this device is known *not* to serve the Mode Scheduler
        # master-switch write.  See :attr:`scheduler_set_unavailable`.
        self._scheduler_set_unavailable = False
        # Last known state of the Mode Scheduler master switch, for the
        # diagnostics download to report without making a request.  See
        # :attr:`scheduler_flag_snapshot`.
        self._scheduler_flag: dict[str, Any] | None = None
        # Observability for errno 40257 (issue #17): the device rejects a
        # schedule write *wholesale* and names no field, so the only way to
        # find the offending parameter is to compare what we sent against
        # what the device declares it accepts.  Before this, neither was
        # recoverable from a diagnostics download — the payload existed only
        # in the ``schedule_write`` event, which is emitted after a
        # *successful* POST.  Reported by the diagnostics platform.
        self.last_write_failure: dict[str, Any] | None = None
        # Timestamp of the most recent *accepted* write, so a retained
        # failure is distinguishable from a current one (C-020): without it
        # every report that ever had one bad write would look broken.
        self.last_write_ok_at: str | None = None
        self._ledger = ScheduleLedger()

    @property
    def ledger(self) -> ScheduleLedger:
        """Which schedule groups are ours (issues #47, #31)."""
        return self._ledger

    @property
    def max_power_w(self) -> int:
        """Inverter rated power in watts — the ceiling for ``fdPwr`` writes.

        The maximum ``fdPwr`` the device itself declares (see
        :attr:`fd_pwr_limit_w`) when it declares one; otherwise the
        ``capacity`` field of device detail (kW) times the ``* 1050`` factor
        the FoxESS app uses.

        The declared ceiling wins in **both** directions (C-042):

        * The ``* 1050`` factor was reverse-engineered from a KH10, whose
          declared ceiling happens to be exactly ``capacity * 1050``.  H3 and
          EVO models declare the plain nameplate rating, so the factor
          overshoots and *every* schedule write is rejected with errno 40257
          (issues #12, #14, #17).
        * A KH9.9 reports ``capacity: 9`` — an integer — so the factor
          undershoots at 9450 W while the device declares, and the FoxESS
          app allows, about 10400 W (issue #34).

        A declared value the device then refuses is rejected by the API, so
        trusting the declaration cannot write past what the inverter
        accepts.  Device detail without ``capacity`` (issues #13, #33) is
        covered by the same rule; it fails only if neither is available.
        """
        if self._max_power_w is None:
            detail = self.get_detail()
            self._device_type = detail.get("deviceType")
            capacity_kw: float = detail.get("capacity") or 0
            rated_w = (
                int(capacity_kw * self.CAPACITY_TO_FD_PWR) if capacity_kw > 0 else None
            )
            declared = self.fd_pwr_limit_w
            if declared is not None and declared > 0:
                if declared != rated_w:
                    _LOGGER.info(
                        "Inverter %s declares a maximum fdPwr of %d W; using that "
                        "instead of the %s derived from its capacity (%s kW)",
                        self._device_type or self.sn,
                        declared,
                        f"{rated_w} W" if rated_w is not None else "nothing",
                        capacity_kw or "not reported",
                    )
                self._max_power_w = declared
            elif rated_w is not None:
                self._max_power_w = rated_w
            else:
                raise RuntimeError(
                    "Could not determine inverter capacity from device "
                    "detail, and the device declares no fdPwr limit"
                )
        return self._max_power_w

    @property
    def device_type(self) -> str | None:
        """Inverter model name, cached from device detail.

        ``None`` until :attr:`max_power_w` has been read (which happens at
        integration setup), or when the device omits ``deviceType``.  The
        model name is informational only — no payload shaping depends on it.
        """
        return self._device_type

    # --- Device-declared scheduler limits ---

    @property
    def scheduler_properties(self) -> dict[str, Any]:
        """Per-device schedule-group field metadata, or ``{}``.

        Probed once, lazily.  Any failure (endpoint absent on older
        firmware/regions, transport error, unexpected shape) yields ``{}``
        so callers fall back to the previous capacity-only behaviour rather
        than failing setup — this must never turn a working install into a
        broken one.
        """
        if not self._scheduler_properties_probed:
            self._scheduler_properties_probed = True
            self._scheduler_properties = self._probe_scheduler_properties()
        return self._scheduler_properties or {}

    def _probe_scheduler_properties(self) -> dict[str, Any] | None:
        try:
            result: Any = self.client.post(
                _SCHEDULER_PROPERTIES_ENDPOINT, {"deviceSN": self.sn}
            )
        except Exception:  # noqa: BLE001 — capability probe is best-effort
            _LOGGER.debug(
                "Could not read declared scheduler properties from %s; "
                "falling back to the capacity-derived fdPwr ceiling",
                _SCHEDULER_PROPERTIES_ENDPOINT,
                exc_info=True,
            )
            return None
        if not isinstance(result, dict):
            return None
        # ``maxGroupCount`` is a sibling of ``properties``, not a member of
        # it, so it has to be captured here or it is lost.  Reported because
        # it is one of the values a device can reject a write over.
        group_count = result.get("maxGroupCount")
        if isinstance(group_count, int) and not isinstance(group_count, bool):
            self._scheduler_max_group_count = group_count
        props = result.get("properties")
        return props if isinstance(props, dict) else None

    def _declared_range(self, field: str) -> tuple[int, int] | None:
        """Return the (min, max) the device declares for *field*, or None."""
        entry = self.scheduler_properties.get(field)
        if not isinstance(entry, dict):
            return None
        raw = entry.get("range")
        if not isinstance(raw, dict):
            return None
        low, high = raw.get("min"), raw.get("max")
        if not isinstance(low, int | float) or not isinstance(high, int | float):
            return None
        if high <= 0 or high < low:
            return None
        return int(low), int(high)

    @property
    def fd_pwr_limit_w(self) -> int | None:
        """Maximum ``fdPwr`` the device declares it accepts, or ``None``."""
        declared = self._declared_range("fdpwr")
        return declared[1] if declared else None

    @property
    def declared_work_modes(self) -> frozenset[str]:
        """Work modes the device declares it supports, or an empty set."""
        entry = self.scheduler_properties.get("workmode")
        if isinstance(entry, dict):
            modes = entry.get("enumList")
            if isinstance(modes, list):
                return frozenset(str(m) for m in modes)
        return frozenset()

    @property
    def declared_limits_snapshot(self) -> dict[str, Any] | None:
        """Already-probed declared limits, or ``None`` if not probed yet.

        Never triggers I/O, so it is safe to read from the event loop (the
        diagnostics platform).  ``None`` distinguishes "never probed" from
        "probed and the device declared nothing" — the latter reports an
        empty ``properties`` map rather than ``None``.

        Reports the **whole** declared map, not just the two derived fields
        this module happens to consume.  Issue #17 arrived with the ``fdPwr``
        ceiling correctly clamped and ``ForceCharge`` correctly declared, so
        the cause has to be one of the parameters that were not reported —
        the declared ``fdsoc`` / ``minsocongrid`` ranges, ``maxGroupCount``,
        or a field this module does not yet know about.  Reporting only what
        we already understand cannot find a cause we do not.

        ``fd_pwr_max_w`` and ``work_modes`` are kept for existing consumers.
        """
        if not self._scheduler_properties_probed:
            return None
        return {
            "fd_pwr_max_w": self.fd_pwr_limit_w,
            "work_modes": sorted(self.declared_work_modes) or None,
            "max_group_count": self._scheduler_max_group_count,
            "properties": {
                name: dict(entry) if isinstance(entry, dict) else entry
                for name, entry in (self._scheduler_properties or {}).items()
            },
        }

    def _clamp_to_declared_ranges(
        self, groups: list[ScheduleGroup]
    ) -> list[ScheduleGroup]:
        """Clamp group values into the ranges the device declares.

        Out-of-range values are rejected wholesale with errno 40257, which
        the user sees as an opaque service failure.  Clamping keeps the
        operation working with the closest value the hardware accepts,
        which is always the safe direction: ``fdPwr`` can only come down
        (less export, never more import) and ``fdSoc`` / ``minSocOnGrid``
        can only come up (a higher reserve — P-002 over P-003/P-004).

        Caller dicts are never mutated: the cloud adapter caches its groups
        and re-writes them each tick, so clamping must be idempotent and
        must not overwrite the session's intended values.
        """
        ranges = {api: self._declared_range(prop) for api, prop in _CLAMPED_FIELDS}
        if not any(ranges.values()):
            return list(groups)

        clamped: list[ScheduleGroup] = []
        for group in groups:
            adjusted: dict[str, Any] = dict(group)
            for key, bounds in ranges.items():
                value = adjusted.get(key)
                if bounds is None or not isinstance(value, int | float):
                    continue
                if isinstance(value, bool):  # pragma: no cover - defensive
                    continue
                new_value = int(min(max(value, bounds[0]), bounds[1]))
                if new_value != value:
                    _LOGGER.info(
                        "Clamping schedule %s from %s to %d "
                        "(device-declared range %d-%d)",
                        key,
                        value,
                        new_value,
                        bounds[0],
                        bounds[1],
                    )
                    adjusted[key] = new_value
            # C-008: minSocOnGrid <= fdSoc must survive the clamp.
            fd_soc, min_soc = adjusted.get("fdSoc"), adjusted.get("minSocOnGrid")
            if (
                isinstance(fd_soc, int | float)
                and isinstance(min_soc, int | float)
                and min_soc > fd_soc
            ):
                adjusted["minSocOnGrid"] = int(fd_soc)
            clamped.append(adjusted)  # type: ignore[arg-type]
        return clamped

    def _warn_unsupported_work_modes(self, groups: list[ScheduleGroup]) -> None:
        """Log once per mode the device does not list as supported (C-020).

        Advisory only — the write is still attempted, because refusing on a
        device that under-reports its enumeration would break an install
        that works today.
        """
        declared = self.declared_work_modes
        if not declared:
            return
        for group in groups:
            mode = str(group.get("workMode", ""))
            if mode in _PLACEHOLDER_WORK_MODES or mode in declared:
                continue
            if mode in self._warned_work_modes:
                continue
            self._warned_work_modes.add(mode)
            _LOGGER.warning(
                "Inverter %s does not list work mode '%s' among the modes it "
                "supports (%s); the scheduler write will probably be rejected "
                "with FoxESS API error 40257",
                self._device_type or self.sn,
                mode,
                ", ".join(sorted(declared)),
            )

    @classmethod
    def auto_detect(cls, client: FoxESSClient) -> Inverter:
        """Create an Inverter for the first device found on the account."""
        result: Any = client.post(
            "/op/v0/device/list", {"currentPage": 1, "pageSize": 10}
        )
        devices: list[dict[str, Any]] = result.get("data", [])
        if not devices:
            raise RuntimeError("No devices found on this account")
        sn: str = devices[0]["deviceSN"]
        return cls(client, sn)

    # --- State of Charge ---

    def get_soc(self) -> float:
        """Get the current battery state of charge (%)."""
        result: Any = self.client.post(
            "/op/v0/device/real/query",
            {"sn": self.sn, "variables": ["SoC"]},
        )
        data = _parse_real_time(result)
        if "SoC" in data:
            return float(data["SoC"])
        raise RuntimeError("SoC not found in API response")

    def get_battery_status(self) -> dict[str, Any]:
        """Get battery status: SoC, power, temperature, residual energy."""
        variables = [
            "SoC",
            "batChargePower",
            "batDischargePower",
            "batTemperature",
            "batVolt",
            "batCurrent",
        ]
        result: Any = self.client.post(
            "/op/v0/device/real/query",
            {"sn": self.sn, "variables": variables},
        )
        return _parse_real_time(result)

    # --- Min SoC Settings ---

    def get_min_soc(self) -> MinSocSettings:
        """Get min SoC settings."""
        result: MinSocSettings = self.client.get(
            "/op/v0/device/battery/soc/get", {"sn": self.sn}
        )
        return result

    def set_min_soc(self, min_soc: int = 10, min_soc_on_grid: int = 10) -> None:
        """Set min SoC thresholds."""
        self.client.post(
            "/op/v0/device/battery/soc/set",
            {"sn": self.sn, "minSoc": min_soc, "minSocOnGrid": min_soc_on_grid},
        )

    # --- Scheduler / Work Mode ---

    def get_schedule(self) -> dict[str, Any]:
        """Get the current scheduler configuration.

        Returns a dict with 'enable' (int) and 'groups' (list of ScheduleGroup).
        When no scheduler is configured (e.g. mode set via app), the API
        returns ``null``; this method normalises that to an empty schedule.
        """
        result: Any = self.client.post(
            "/op/v0/device/scheduler/get", {"deviceSN": self.sn}
        )
        if result is None:
            sched: dict[str, Any] = {"enable": 0, "groups": []}
        else:
            sched = result
            # Only a real reply says anything about our groups: observing
            # the empty stand-in for ``null`` would forget what we wrote.
            self._ledger.observe(sched.get("groups") or [])
        self._schedule_cache = sched
        return sched

    def clear_schedule_cache(self) -> None:
        """Drop the schedule used for minute-boundary mode updates."""
        self._schedule_cache = None

    def set_on_schedule_written(self, callback: Callable[[], None] | None) -> None:
        """Notify *callback* after a successful schedule write updates the cache."""
        self._on_schedule_written = callback

    def work_mode_at(self, now: datetime.datetime | None = None) -> str | None:
        """Mode at *now* from the last fetched or written schedule. No API call.

        Returns ``None`` when no schedule has been fetched or written yet, so
        a minute tick before the first poll does not invent a mode.  With the
        Mode Scheduler off, or no group in force, it is the device's own mode.
        """
        when = now if now is not None else datetime.datetime.now()
        if self.follows_own_mode(when):
            return self._device_mode
        return active_work_mode(self._cached_groups() or [], when)

    def _cached_groups(self) -> list[dict[str, Any]] | None:
        """The last fetched or written groups, or ``None`` if there are none."""
        if self._schedule_cache is None:
            return None
        groups = self._schedule_cache.get("groups") or []
        return groups if isinstance(groups, list) else None

    def follows_own_mode(self, now: datetime.datetime | None = None) -> bool:
        """Whether the device's own work mode applies at *now*. No API call."""
        if self._scheduler_off:
            return True
        groups = self._cached_groups()
        when = now if now is not None else datetime.datetime.now()
        return groups is not None and _group_in_force(groups, when) is None

    # --- Mode Scheduler master switch ---

    def get_scheduler_flag(self) -> dict[str, bool]:
        """Whether Mode Scheduler is enabled, and whether it is supported.

        Returns ``{"enable": bool, "support": bool}``.  ``support`` is
        False on devices with no scheduler at all (e.g. a batteryless
        micro-inverter).

        Raises:
            ValueError: the response was not the expected shape.  This used
                to degrade to all-False, which made one malformed reply
                indistinguishable from a device that genuinely has no Mode
                Scheduler.  Handback declined either way, so the *decision*
                was fail-safe — but the reason it logged was a confident
                claim about the user's hardware, sending them to look for a
                firmware limitation that does not exist.  A log that lies is
                worse than one that says "unknown" (C-020, P-005).

                Raising means there is exactly **one** signal for "we do not
                know": an exception.  A failed request and a malformed reply
                are indistinguishable in the only respect that matters, and
                collapsing them onto one mechanism makes it impossible to
                treat unknown as False by forgetting to check a sentinel.
                :meth:`probe_scheduler_support` is the tri-state wrapper for
                callers that want the capability without the exception.
        """
        result: Any = self.client.post(_SCHEDULER_FLAG_ENDPOINT, {"deviceSN": self.sn})
        if not isinstance(result, dict):
            raise ValueError(
                f"inverter {self._device_type or self.sn} returned an "
                f"unexpected Mode Scheduler flag response ({result!r}); "
                "whether it supports Mode Scheduler is unknown"
            )
        flag = {
            "enable": bool(result.get("enable", False)),
            "support": bool(result.get("support", False)),
        }
        self._remember_scheduler_flag(flag["enable"], flag["support"], source="read")
        return flag

    @property
    def scheduler_flag_snapshot(self) -> dict[str, Any] | None:
        """Last known Mode Scheduler master-switch state, or ``None``.

        ``{"enable": bool, "support": bool | None, "as_of": iso, "source":
        "read" | "write"}``.  Never triggers I/O, so it is safe to read from
        the event loop — specifically from the diagnostics platform, which is
        downloaded *because* something is already wrong and must not make a
        call that can hang or rate-limit.

        ``None`` means **nothing has ever observed the switch**, which is
        deliberately distinct from "observed, and it is off": issue #16 is a
        user whose inverter stayed scheduler-controlled, and "we never
        looked" and "we looked and it was off" send triage to opposite
        places (C-020, P-005).  ``support`` is ``None`` when the switch was
        only ever *written*, because a successful write says nothing about
        the ``support`` flag.

        Tracks writes as well as reads, and that is not tidiness.  The
        handback reads the flag (``probe_scheduler_support``) and *then*
        turns the switch off, so a snapshot of reads alone would report
        ``enable: True`` for an inverter this integration had just released
        — the download contradicting the device it is describing.
        """
        return dict(self._scheduler_flag) if self._scheduler_flag is not None else None

    def _remember_scheduler_flag(
        self, enable: bool, support: bool | None, *, source: str
    ) -> None:
        """Record the master-switch state for :attr:`scheduler_flag_snapshot`."""
        if support is None and self._scheduler_flag is not None:
            # A write does not re-answer "does this device support Mode
            # Scheduler?", so an earlier read's answer is kept rather than
            # downgraded to "unknown".
            support = self._scheduler_flag.get("support")
        self._scheduler_flag = {
            "enable": enable,
            "support": support,
            "as_of": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
            "source": source,
        }

    def probe_scheduler_support(self) -> bool | None:
        """Does this device support Mode Scheduler?  ``None`` if unknown.

        The tri-state the handback policy consumes.  ``True``/``False`` are
        the device's own answer; ``None`` means the question could not be
        answered — the request failed, or the reply was not the expected
        shape.  Only a caller that can tell those apart can log an honest
        reason, which is the whole point (C-020, P-005).

        Read-only and best-effort: it never raises and never writes, so it
        is safe to call on a path that must not be blocked by it.
        """
        try:
            return self.get_scheduler_flag()["support"]
        except Exception:  # noqa: BLE001 — "unknown" is a valid answer here
            _LOGGER.debug(
                "Could not determine Mode Scheduler support for inverter %s",
                self._device_type or self.sn,
                exc_info=True,
            )
            return None

    @property
    def scheduler_set_unavailable(self) -> bool:
        """Is this device **known** not to serve the master-switch write?

        Issue #17 first saw an H3-12.0-E answer HTTP 404 here.  That turned
        out to be the endpoint, not the hardware: ``/op/v0/device/scheduler/set``
        does not exist on the cloud for any model (#16, #30), and the write
        now goes to ``/op/v1/device/scheduler/set/flag``.  The flag stays for
        firmware/regions that still refuse the write.  This endpoint is the only way to
        turn the Mode Scheduler master switch *off*, so the scheduler
        handback cannot work on that hardware at all — while smart sessions
        are completely unaffected, because a schedule write enables the
        switch implicitly there.

        Deliberately **not** folded into ``support`` or into
        :meth:`probe_scheduler_support`.  Those answer "does this device have
        a Mode Scheduler?", and on this hardware the honest answer is *yes*;
        reporting ``support: false`` would send the owner hunting for a
        firmware limitation they do not have, which is the mistake
        :meth:`get_scheduler_flag` was changed to stop making (C-020,
        P-005).  Two endpoints, two facts, two fields.

        A plain ``bool``, not a tri-state, because "never tried" and "tried
        and it worked" have the *same* consequence — attempt the write and
        find out — whereas ``probe_scheduler_support``'s unknown must
        decline.  There is no third answer worth representing.

        How much is inferred from one response is bounded twice, because
        over-inferring would permanently disable a working feature:

        * **Only a 404 counts.**  "No such endpoint" is a durable property of
          a firmware or region; a 500, a timeout or a dropped connection is
          a bad afternoon at FoxESS and says nothing about whether the
          endpoint exists.  A device that *serves* the endpoint and rejects
          the write (errno 40257, which is what ``support: false`` produces)
          is likewise not recorded here: that refusal already has an honest
          home in ``support``.
        * **Nothing is persisted, and a success clears it.**  The memory
          lives on this instance, so a reload or restart re-tests from
          scratch, and any later successful write erases it immediately.
          Since ``_ensure_scheduler_enabled`` attempts the write before
          *every* schedule write, a transient 404 self-heals at the next
          session rather than needing a restart.
        """
        return self._scheduler_set_unavailable

    def set_scheduler_enabled(self, enable: bool) -> None:
        """Turn the Mode Scheduler master switch on or off.

        Raises on failure — callers that must not be blocked by it use
        :meth:`_ensure_scheduler_enabled` instead.  A 404 is remembered on
        the way past (see :attr:`scheduler_set_unavailable`) so the handback
        can decline with a reason instead of re-discovering it at every
        session boundary.
        """
        try:
            self.client.post(
                _SCHEDULER_SET_ENDPOINT,
                {"deviceSN": self.sn, "enable": 1 if enable else 0},
            )
        except requests.HTTPError as err:
            if err.response is not None and err.response.status_code == 404:
                self._scheduler_set_unavailable = True
            raise
        # It answered, so whatever a previous 404 implied is no longer true.
        # A success is the only thing that clears this: see
        # :attr:`scheduler_set_unavailable`.
        self._scheduler_set_unavailable = False
        # Only after the POST returned: recording an intended state the
        # device rejected would make the diagnostics download assert a
        # switch position that never happened.
        self._remember_scheduler_flag(enable, None, source="write")
        self._forget_switch_read()

    def _forget_switch_read(self) -> None:
        """Have the next poll read the switch again: we just wrote to it."""
        with self._switch_lock:
            self._switch_writes += 1
            self._switch_read_at = None

    def _refresh_switch(self, now_dt: datetime.datetime | None) -> None:
        """Learn whether the scheduler is off, and the device's own mode.

        The own mode is read only while the device follows it.

        At most once per ``_SWITCH_MAX_AGE_S``, or after a write of ours, or
        when a window ends and the last read did not ask for the own mode.
        The flag endpoint is asked, not the ``enable`` in the schedule reply:
        whether that one follows the switch is unverified.  A failed read
        keeps the last answer and waits as long as a successful one, because
        some firmware may not serve the endpoint at all.
        """
        now = time.monotonic()
        own = self.follows_own_mode(now_dt)
        if (
            self._switch_read_at is not None
            and now - self._switch_read_at < _SWITCH_MAX_AGE_S
            and (self._own_mode_read or not own)
        ):
            return
        writes = self._switch_writes
        off, mode = self._scheduler_off, self._device_mode
        failures = (FoxESSApiError, requests.RequestException, ValueError)
        try:
            off = not self.get_scheduler_flag()["enable"]
        except failures:
            _LOGGER.debug("Could not read the Mode Scheduler switch", exc_info=True)
        own = own or off
        if own:
            try:
                value = self.get_setting(_SETTING_WORK_MODE).get("value")
                mode = value if value in REPORTED_WORK_MODES else None
            except failures:
                _LOGGER.debug("Could not read the inverter's own mode", exc_info=True)
        with self._switch_lock:
            if writes != self._switch_writes:
                return  # a session wrote meanwhile, so this answer is older
            self._scheduler_off = off
            self._device_mode = mode
            self._own_mode_read = own
            self._switch_read_at = now

    def _ensure_scheduler_enabled(self) -> None:
        """Turn the master switch on before a schedule write, best-effort.

        **Do not delete this as a redundant call.**  Schedule groups only
        drive the inverter while the Mode Scheduler master switch is on.
        Removing every group does *not* turn the switch off (issue #16 —
        FoxCloud still showed the inverter as scheduler-controlled with no
        groups left), but the converse is **unverified**: nobody has
        confirmed whether ``scheduler/enable`` turns the switch back *on*
        from off, and confirming it would mean writing to a production
        home battery.

        Once anything turns the switch off — the scheduler handback
        feature, the FoxESS app, the web portal — a session that relied on
        that coupling would write a schedule that silently never fires:
        errno 0, nothing surfaced to the user, no mode change, no
        discharge (P-003, P-005, C-020).  Enabling the switch explicitly
        removes the dependency on the answer.  The call is idempotent, so
        the cost is one extra request per schedule write — at the 60 s
        discharge-pacing cadence, well inside the observed rate-limit
        budget (docs/api/foxess-cloud-api.md §7), and trivial next to a
        session that never fires.

        Failure is tolerated deliberately: the endpoint is absent on some
        firmware and regions, and a device that reports ``support: false``
        rejects it outright.  A failure here must never abort a write that
        would otherwise have worked, so it is logged and the write
        proceeds — exactly the pre-existing behaviour.  Warned once per
        inverter instance, then demoted to debug: pacing writes the
        schedule every 60 s, so a warning per write would bury the log of
        every install whose firmware lacks the endpoint, while total
        silence would make the handback failure mode undiagnosable.
        """
        try:
            self.set_scheduler_enabled(True)
        except Exception:  # noqa: BLE001 — best-effort; never block the write
            if not self._warned_scheduler_enable:
                self._warned_scheduler_enable = True
                _LOGGER.warning(
                    "Could not turn the Mode Scheduler master switch on via %s "
                    "on inverter %s; writing the schedule anyway.  If work "
                    "mode changes appear to be ignored, check that Mode "
                    "Scheduler is enabled in the FoxESS app",
                    _SCHEDULER_SET_ENDPOINT,
                    self._device_type or self.sn,
                    exc_info=True,
                )
            else:
                _LOGGER.debug(
                    "Mode Scheduler master switch still not settable via %s",
                    _SCHEDULER_SET_ENDPOINT,
                    exc_info=True,
                )

    # --- Direct device settings (off-scheduler) ---

    def get_setting(self, key: str) -> dict[str, Any]:
        """Read one inverter setting, with its declared range/enumeration.

        Reaches the device's own settings rather than the Mode Scheduler,
        so the values it reports are what the inverter does when no
        schedule group is in force.

        Response shape varies by key — ``WorkMode`` carries an ``enumList``
        and no ``range``, the SoC keys the reverse — and ``value`` is a
        string even for numeric settings.  Nothing is validated here: an
        unexpected shape is returned as-is (a non-dict result degrades to
        ``{}``) so callers decide what a missing declaration means, rather
        than having an exception decided for them.
        """
        result: Any = self.client.post(
            _SETTING_GET_ENDPOINT, {"sn": self.sn, "key": key}
        )
        return result if isinstance(result, dict) else {}

    def set_setting(self, key: str, value: str) -> None:
        """Write one inverter setting.

        *value* is a string even for numeric settings, matching what
        :meth:`get_setting` reads back.  Raises on failure.
        """
        self.client.post(
            _SETTING_SET_ENDPOINT,
            {"sn": self.sn, "key": key, "value": value},
        )
        self._forget_switch_read()

    def set_work_mode_direct(self, mode: str) -> None:
        """Set the work mode *without* the scheduler.

        **Not** :meth:`set_work_mode`, which writes a whole-day *schedule
        group*.  This writes the device's own ``WorkMode`` *setting*, which
        governs only while no schedule group is in force — so while a
        session's group is active (this integration writes 00:00-23:59
        groups) this call has no visible effect whatsoever.  The names are
        kept far apart deliberately: confusing them would silently move
        control between the scheduler and the direct settings.

        *mode* is a plain ``str``, not :class:`WorkMode`, because the two
        enumerations genuinely differ.  The direct one (observed on a KH10:
        PeakShaving, Feedin, Backup, SelfUse) offers no ForceCharge or
        ForceDischarge, which is precisely why smart sessions must keep
        using the scheduler and this surface can only govern the idle
        state; it also offers PeakShaving, which :class:`WorkMode` has no
        member for.

        Raises:
            ValueError: *mode* is outside the enumeration the device
                declares.  Unlike the schedule path — which warns and
                writes anyway, because refusing there could break installs
                that work today — this refuses, because writing an
                undeclared value earns an opaque errno 40257 and nothing
                yet depends on this surface.  A device that declares no
                enumeration at all (older firmware) is not blocked: there
                is no basis on which to refuse.
        """
        declared = self.get_setting(_SETTING_WORK_MODE).get("enumList")
        if isinstance(declared, list) and declared and mode not in declared:
            raise ValueError(
                f"inverter {self._device_type or self.sn} does not declare work "
                f"mode {mode!r} as directly settable; it accepts "
                f"{sorted(str(m) for m in declared)}"
            )
        self.set_setting(_SETTING_WORK_MODE, mode)

    def _retain_write_failure(
        self,
        payload: list[ScheduleGroup],
        call_site: str,
        err: BaseException,
        endpoint: str = _SCHEDULE_ENDPOINT,
    ) -> None:
        """Retain a rejected schedule payload so diagnostics can name the field.

        ``FoxESS API error 40257: Parameters do not meet expectations``
        rejects the write wholesale and identifies nothing, so triage needs
        both halves of the comparison: the groups we sent (here) and the
        ranges the device declares (``declared_limits_snapshot``).  Neither
        reached a diagnostics download before — the payload existed only in
        the ``schedule_write`` event, which is emitted after a *successful*
        POST, and the exception itself was swallowed by the listener's retry
        path.

        Retained in two places for two different readers:

        * on this instance, reported by the diagnostics platform, which
          covers writes that never touch a session — the SelfUse teardown
          baseline, a service call, the startup reconcile;
        * annotated onto the exception, so the brand-agnostic listener that
          catches it can record it to ``recent_errors`` without importing
          this module (C-039).

        Secrets: schedule groups are integers plus a work-mode string.  The
        device serial is deliberately excluded even though ``REDACT_KEYS``
        would redact the key name, because redaction by key name does not
        help once a value has been copied into a nested structure.
        """
        record: dict[str, Any] = {
            "at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
            "endpoint": endpoint,
            "call_site": call_site,
            "groups": [dict(g) for g in payload],
            "exc_type": type(err).__name__,
            "error": str(err),
        }
        errno = getattr(err, "errno", None)
        if isinstance(errno, int) and not isinstance(errno, bool):
            record["errno"] = errno
        msg = getattr(err, "msg", None)
        if isinstance(msg, str):
            record["api_message"] = msg
        self.last_write_failure = record
        attach_diagnostic_context(err, record)

    def _post_schedule(self, groups: list[ScheduleGroup], call_site: str) -> None:
        """POST groups to ``/scheduler/enable`` and emit a SCHEDULE_WRITE event.

        Every inverter schedule write flows through this helper so replay
        harnesses observe one ``schedule_write`` event per API call,
        regardless of whether the caller used :meth:`set_schedule` or
        :meth:`set_work_mode`.  Payload shape matches the docstring in
        :mod:`smart_battery.events`: the groups list as written to the
        API plus whatever the API returned.  The POST runs first so a
        failing write does not produce a misleading event.

        This is also the single choke point where every group is clamped
        to the ranges the device declares it accepts, so no caller — not
        even a user-supplied ``power:`` service argument — can produce a
        payload the inverter rejects with errno 40257, and where the Mode
        Scheduler master switch is turned on so the groups actually take
        effect (see :meth:`_ensure_scheduler_enabled`).
        """
        payload = self._clamp_to_declared_ranges(groups)
        self._warn_unsupported_work_modes(payload)
        # Groups are inert while the master switch is off, and whether this
        # POST implies the switch is unverified — so assert it explicitly.
        self._ensure_scheduler_enabled()

        version = self._schedule_version_to_try()
        try:
            sent, response = self._post_schedule_version(version, payload)
        except FoxESSApiError as err:
            self._retain_write_failure(
                payload, call_site, err, _SCHEDULE_ENDPOINTS[version]
            )
            if not (
                self.schedule_api_version == SCHEDULE_API_AUTO
                and version == "v0"
                and err.errno == 40257
                and not self._v0_confirmed
            ):
                raise
            # Issue #28: some devices refuse every v0 write.  Try v1 once.
            # If v1 refuses too, the v0 failure stays the primary record
            # (it is what this device has always been sent) and the v1
            # attempt is noted beside it.
            _LOGGER.info(
                "Inverter %s refused the schedule via v0 (errno 40257); "
                "retrying via %s",
                self._device_type or self.sn,
                _SCHEDULE_ENDPOINTS["v1"],
            )
            v0_failure = self.last_write_failure
            version = "v1"
            try:
                sent, response = self._post_schedule_version(version, payload)
            except Exception as err_v1:
                if v0_failure is not None:
                    v0_failure["v1_retry"] = {
                        "endpoint": _SCHEDULE_ENDPOINTS[version],
                        "exc_type": type(err_v1).__name__,
                        "error": str(err_v1),
                    }
                    self.last_write_failure = v0_failure
                    # The exception carries a copy; refresh it so the
                    # listener's Recent Errors record shows the v1 attempt.
                    attach_diagnostic_context(err, v0_failure)
                raise err from err_v1
            self._learned_schedule_version = version
            _LOGGER.warning(
                "Inverter %s accepts schedule writes only via %s; using it from "
                "now on. Set the 'Schedule write API' option to v1 to skip the "
                "v0 attempt after a restart",
                self._device_type or self.sn,
                _SCHEDULE_ENDPOINTS[version],
            )
        except Exception as err:
            self._retain_write_failure(
                payload, call_site, err, _SCHEDULE_ENDPOINTS[version]
            )
            raise
        if version == "v0":
            self._v0_confirmed = True
        self.last_write_ok_at = datetime.datetime.now(datetime.UTC).isoformat(
            timespec="seconds"
        )
        # Copy the groups list defensively so downstream payload
        # consumers cannot mutate the caller's data through the event.
        emit_event(
            _LOGGER,
            SCHEDULE_WRITE,
            groups=[dict(g) for g in sent],
            response=response,
            endpoint=_SCHEDULE_ENDPOINTS[version],
            call_site=call_site,
        )
        # Keep the minute-boundary cache in step with what we just wrote.
        # A later read is not required: cancelling a session must not leave
        # the previous ForceCharge groups in the cache, and a session start
        # must be visible before the next REST poll (issue #22).
        self._schedule_cache = {
            "enable": 1,
            "groups": [dict(g) for g in sent],
        }
        # The groups are meant to drive the inverter now.  The next poll
        # checks that the scheduler really is on.
        self._forget_switch_read()
        self._scheduler_off = False
        callback = self._on_schedule_written
        if callback is not None:
            callback()

    def _schedule_version_to_try(self) -> str:
        """The version for the next write: pinned, learned, or v0."""
        if self.schedule_api_version != SCHEDULE_API_AUTO:
            return self.schedule_api_version
        return self._learned_schedule_version or "v0"

    @property
    def schedule_api_version_in_use(self) -> str:
        """The version schedule writes go to now (diagnostics, C-020)."""
        return self._schedule_version_to_try()

    def _post_schedule_version(
        self, version: str, payload: list[ScheduleGroup]
    ) -> tuple[list[ScheduleGroup], Any]:
        """POST *payload* to the *version* endpoint; return (sent, response).

        v1 needs ``maxSoc`` on every group, including groups read back from
        the v0 ``scheduler/get``, which carry none.
        """
        sent = payload
        if version == "v1":
            with_max_soc: list[ScheduleGroup] = []
            for group in payload:
                adjusted: dict[str, Any] = dict(group)
                adjusted.setdefault("maxSoc", _DEFAULT_MAX_SOC)
                with_max_soc.append(adjusted)  # type: ignore[arg-type]
            sent = self._clamp_to_declared_ranges(with_max_soc)
        response = self.client.post(
            _SCHEDULE_ENDPOINTS[version],
            {"deviceSN": self.sn, "groups": sent},
        )
        return sent, response

    def set_work_mode(
        self,
        mode: WorkMode,
        min_soc_on_grid: int = 11,
        fd_soc: int = 11,
        fd_pwr: int | None = None,
        api_min_soc: int = 11,
    ) -> None:
        """Set the inverter to a single work mode for the entire day.

        Writes a *schedule group* covering 00:00-23:59, so it needs the Mode
        Scheduler master switch on (see :meth:`_ensure_scheduler_enabled`).
        **Not** :meth:`set_work_mode_direct`, which writes the device's
        ``WorkMode`` setting instead and cannot express a forced mode.  All
        session control goes through this method; only the idle state can go
        through the direct one.

        Args:
            mode: The work mode to set.
            min_soc_on_grid: Minimum SoC to maintain while on-grid (%).
            fd_soc: Target SoC for force discharge, stop at this level (%).
            fd_pwr: Power limit (watts). None uses inverter rated power.
            api_min_soc: Minimum fdSoc accepted by the API (default 11).

        The FoxESS API requires ``fdSoc >= api_min_soc`` and
        ``minSocOnGrid <= fdSoc``.  In Self Use ``fdSoc`` is raised to the
        floor; in every other mode the floor is clamped to ``fdSoc``.
        """
        if fd_pwr is None:
            fd_pwr = self.max_power_w

        # ForceCharge typically wants a high target SoC
        if mode == WorkMode.FORCE_CHARGE and fd_soc <= api_min_soc:
            fd_soc = 100

        fd_soc = max(fd_soc, api_min_soc)
        if mode == WorkMode.SELF_USE:
            # fdSoc drives nothing in Self Use: raise it to the floor rather
            # than lowering the user's floor to it (issue #59, P-002).
            fd_soc = max(fd_soc, min_soc_on_grid)
        min_soc_on_grid = min(min_soc_on_grid, fd_soc)

        group: ScheduleGroup = {
            "enable": 1,
            "startHour": 0,
            "startMinute": 0,
            "endHour": 23,
            "endMinute": 59,
            "workMode": mode.value,
            "minSocOnGrid": min_soc_on_grid,
            "fdSoc": fd_soc,
            "fdPwr": fd_pwr,
        }
        self._ledger.claim(group)
        self._post_schedule([group], call_site="Inverter.set_work_mode")

    def set_schedule(
        self, groups: list[ScheduleGroup], own: ScheduleGroup | None = None
    ) -> None:
        """Set arbitrary scheduler time segments for fine-grained control.

        Each group dict should have: enable, startHour, startMinute,
        endHour, endMinute, workMode, minSocOnGrid, fdSoc, fdPwr.

        *own* is the one group in *groups* this integration is adding or
        updating, if any; the rest are passed through for their owner.
        """
        if own is not None:
            self._ledger.claim(own)
        self._post_schedule(list(groups), call_site="Inverter.set_schedule")

    # --- Convenience methods ---

    def self_use(self, min_soc_on_grid: int = 11, api_min_soc: int = 11) -> None:
        """Switch to self-use mode (default operating mode)."""
        self.set_work_mode(
            WorkMode.SELF_USE,
            min_soc_on_grid=min_soc_on_grid,
            api_min_soc=api_min_soc,
        )

    def force_charge(self, min_soc_on_grid: int = 11, target_soc: int = 100) -> None:
        """Force charge the battery from grid + PV.

        Args:
            min_soc_on_grid: Minimum SoC while on-grid (%).
            target_soc: Charge up to this SoC level (%).
        """
        self.set_work_mode(
            WorkMode.FORCE_CHARGE,
            min_soc_on_grid=min_soc_on_grid,
            fd_soc=target_soc,
        )

    def force_discharge(
        self,
        min_soc: int = 11,
        power: int | None = None,
        min_soc_on_grid: int = 11,
        api_min_soc: int = 11,
    ) -> None:
        """Force discharge the battery.

        Args:
            min_soc: Stop discharging at this SoC level (%).
            power: Discharge power limit in watts. None uses inverter rated power.
            min_soc_on_grid: Minimum SoC while on-grid (%).
        """
        self.set_work_mode(
            WorkMode.FORCE_DISCHARGE,
            min_soc_on_grid=min_soc_on_grid,
            fd_soc=min_soc,
            fd_pwr=power,
            api_min_soc=api_min_soc,
        )

    # --- Query current mode ---

    def get_current_mode(self, now: datetime.datetime | None = None) -> str | None:
        """Get the work mode that is active right now.

        Reads the scheduler and returns the enabled group's mode whose
        window contains *now*. The fetched groups are cached so a later
        :meth:`work_mode_at` can follow the clock without another API call.
        Successful writes refresh the same cache.

        When no enabled group covers that minute (issue #26), or the Mode
        Scheduler is off and the groups are inert (issue #20), this is the
        device's own work mode instead, or ``None`` if unknown.
        """
        self.get_schedule()
        self._refresh_switch(now)
        return self.work_mode_at(now)

    def get_status_summary(self) -> dict[str, Any]:
        """Get a combined summary of current mode, SoC, and battery state."""
        battery = self.get_battery_status()
        current_mode = self.get_current_mode()
        min_soc = self.get_min_soc()
        return {
            "mode": current_mode or "Unknown",
            "soc": battery.get("SoC"),
            "charge_power_kw": battery.get("batChargePower"),
            "discharge_power_kw": battery.get("batDischargePower"),
            "temperature_c": battery.get("batTemperature"),
            "min_soc": min_soc.get("minSoc"),
            "min_soc_on_grid": min_soc.get("minSocOnGrid"),
        }

    # --- Plant / Device Info ---

    def get_plant_id(self) -> str:
        """Return the plantId of the station that contains this inverter.

        A single-plant account returns that plant's ``stationID`` from
        ``/op/v0/plant/list`` and does not query devices — the same call
        this integration has always made.

        A multi-plant account resolves the station that contains
        ``self.sn`` (device list, then device detail, then each plant's
        module list). When nothing contains the serial, this raises
        instead of using ``plants[0]``, so callers leave the WebSocket
        down and stay on REST. See upstream issue #51.
        """
        result: Any = self.client.post(
            _PLANT_LIST, {"currentPage": 1, "pageSize": _PAGE_SIZE}
        )
        plants, total = _page_rows(result)
        if len(plants) == 1 and (total is None or total <= 1):
            return str(plants[0]["stationID"])
        if not plants and (total is None or total == 0):
            raise RuntimeError("No plants found on this account")
        if (total is not None and total > len(plants)) or (
            total is None and len(plants) >= _PAGE_SIZE
        ):
            plants = self._collect_pages(_PLANT_LIST)
        if len(plants) == 1:
            return str(plants[0]["stationID"])
        if not plants:
            raise RuntimeError("No plants found on this account")

        station_id = self._station_for_serial(plants)
        if station_id is None:
            self._log_unresolved_plant(plants)
            raise RuntimeError(
                f"No FoxESS plant contains inverter serial {self.sn}; "
                "refusing to use the first plant for the WebSocket"
            )
        _LOGGER.info(
            "Resolved plant %s for inverter serial %s (%d plants on the account)",
            station_id,
            self.sn,
            len(plants),
        )
        return station_id

    def _collect_pages(self, path: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for page in range(1, _MAX_PAGES + 1):
            result: Any = self.client.post(
                path, {"currentPage": page, "pageSize": _PAGE_SIZE}
            )
            rows, total = _page_rows(result)
            items.extend(rows)
            short_page = not rows or len(rows) < _PAGE_SIZE
            complete = total is not None and len(items) >= total
            if short_page or complete:
                break
        return items

    def _station_for_serial(self, plants: list[dict[str, Any]]) -> str | None:
        """Return the station id for ``self.sn``, or None when none matches.

        Raises the last lookup error when every source failed, so an
        outage is not reported as "serial not on any plant". Never
        returns ``plants[0]``.
        """
        last_error: Exception | None = None
        any_success = False

        try:
            station_id = self._station_from_device_list()
        except Exception as err:
            last_error = err
            _LOGGER.warning("Device list lookup for serial %s failed: %s", self.sn, err)
        else:
            any_success = True
            if station_id:
                return station_id

        try:
            station_id = self._station_from_device_detail()
        except Exception as err:
            last_error = err
            _LOGGER.warning(
                "Device detail lookup for serial %s failed: %s", self.sn, err
            )
        else:
            any_success = True
            if station_id:
                return station_id

        try:
            station_id = self._station_from_plant_modules(plants)
        except Exception as err:
            last_error = err
            _LOGGER.warning(
                "Plant detail lookup for serial %s failed: %s", self.sn, err
            )
        else:
            any_success = True
            if station_id:
                return station_id

        if not any_success and last_error is not None:
            _LOGGER.error(
                "Could not resolve a plant for inverter serial %s; "
                "not using the first listed plant (%s) for the WebSocket",
                self.sn,
                plants[0].get("stationID"),
            )
            raise last_error
        return None

    def _station_from_device_list(self) -> str | None:
        for device in self._collect_pages(_DEVICE_LIST):
            if not _serial_equal(device.get("deviceSN"), self.sn):
                continue
            station_id = _station_id(device)
            if station_id:
                return station_id
        return None

    def _station_from_device_detail(self) -> str | None:
        detail: Any = self.client.get(_DEVICE_DETAIL, {"sn": self.sn})
        if not isinstance(detail, dict):
            return None
        named = detail.get("deviceSN")
        mismatched = (
            isinstance(named, str)
            and named.strip()
            and not _serial_equal(named, self.sn)
        )
        if mismatched:
            _LOGGER.warning(
                "Device detail for serial %s returned deviceSN %s; ignoring it",
                self.sn,
                named,
            )
            return None
        return _station_id(detail)

    def _station_from_plant_modules(self, plants: list[dict[str, Any]]) -> str | None:
        """Match ``self.sn`` against each plant's ``/op/v0/plant/detail`` modules."""
        last_error: Exception | None = None
        any_success = False
        for plant in plants:
            station_id = _station_id(plant)
            if station_id is None:
                continue
            try:
                detail: Any = self.client.get(_PLANT_DETAIL, {"id": station_id})
            except Exception as err:
                last_error = err
                _LOGGER.warning(
                    "Plant detail for %s failed while matching serial %s: %s",
                    station_id,
                    self.sn,
                    err,
                )
            else:
                any_success = True
                if self._modules_contain_serial(detail):
                    return station_id
        if not any_success and last_error is not None:
            raise last_error
        return None

    def _modules_contain_serial(self, detail: Any) -> bool:
        if not isinstance(detail, dict):
            return False
        modules = detail.get("modules")
        if not isinstance(modules, list):
            return False
        for module in modules:
            if not isinstance(module, dict):
                continue
            if _serial_equal(module.get("deviceSN"), self.sn) or _serial_equal(
                module.get("sn"), self.sn
            ):
                return True
        return False

    def _log_unresolved_plant(self, plants: list[dict[str, Any]]) -> None:
        described = ", ".join(str(plant.get("stationID", "?")) for plant in plants)
        _LOGGER.error(
            "Inverter serial %s is not in any of the %d plants on this "
            "FoxESS account (%s). Refusing to subscribe the WebSocket to "
            "the first plant (%s); real-time data will stay on REST polling.",
            self.sn,
            len(plants),
            described,
            plants[0].get("stationID"),
        )

    def get_detail(self) -> dict[str, Any]:
        """Get device detail including battery model and capacity."""
        result: dict[str, Any] = self.client.get(
            "/op/v0/device/detail", {"sn": self.sn}
        )
        return result

    def get_real_time(self, variables: list[str]) -> dict[str, Any]:
        """Query arbitrary real-time variables.

        Also records the response's sample time in
        :attr:`last_real_time_sample`, so a caller can tell a fresh sample
        from a repeated one (issue #41).
        """
        result: Any = self.client.post(
            "/op/v0/device/real/query",
            {"sn": self.sn, "variables": variables},
        )
        self.last_real_time_sample = _real_time_sample(result)
        return _parse_real_time(result)
