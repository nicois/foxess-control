"""Which schedule groups are ours, and which the user switched off.

The FoxESS schedule carries no owner and no reason for a group being off, so
both have to be remembered here (issues #47, #31, D-070):

* **Claims**: the mode and window of every group this integration writes.
  Only a claimed group may be removed or replaced without the user asking.
* **Why a group is off**: FoxESS switches a group off once its window has
  passed for the day and on again the next day, so one that is off for that
  reason must be written back *on* or a recurring schedule is lost.  One the
  user switched off must stay off.  Every schedule read goes through
  :meth:`ScheduleLedger.observe`, which tells the two apart by whether the
  window ended between the group last being on and it being seen off.
"""

from __future__ import annotations

import datetime
import logging
import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_LOGGER = logging.getLogger(__name__)

# How long a claim outlives its group's absence from the schedule.  A read
# straight after a write may still show the old schedule, and a write that
# timed out may yet turn up.
CLAIM_GRACE = datetime.timedelta(minutes=10)

_ON, _ENDED, _USER_OFF = "on", "ended", "user_off"


def group_key(group: Mapping[str, Any]) -> str:
    """Mode and window, e.g. ``ForceCharge 02:00-05:00``."""
    return (
        f"{group.get('workMode', '')} "
        f"{group.get('startHour', 0):02d}:{group.get('startMinute', 0):02d}-"
        f"{group.get('endHour', 0):02d}:{group.get('endMinute', 0):02d}"
    )


def _last_end(group: Mapping[str, Any], now: datetime.datetime) -> datetime.datetime:
    """The most recent moment at which the group's daily window ended."""
    end = now.replace(
        hour=group.get("endHour", 0),
        minute=group.get("endMinute", 0),
        second=0,
        microsecond=0,
    )
    return end if end <= now else end - datetime.timedelta(days=1)


def _in_window(group: Mapping[str, Any], now: datetime.datetime) -> bool:
    start = group.get("startHour", 0) * 60 + group.get("startMinute", 0)
    end = group.get("endHour", 0) * 60 + group.get("endMinute", 0)
    return bool(start <= now.hour * 60 + now.minute < end)


class ScheduleLedger:
    """Thread-safe: reads and writes run in the executor."""

    def __init__(self) -> None:
        self.now: Callable[[], datetime.datetime] = datetime.datetime.now
        # Called, from any thread, when there is something new to persist.
        self.on_change: Callable[[], object] | None = None
        # Whether a group of ours turned the scheduler on, to be turned off
        # again with the last of them (local gateway only).
        self.scheduler_turned_on = False
        self._lock = threading.Lock()
        self._claims: dict[str, datetime.datetime] = {}
        self._seen: dict[str, tuple[str, datetime.datetime]] = {}

    def claim(self, group: Mapping[str, Any]) -> None:
        """Record *group* as ours.  Call before writing it: a write that
        times out may still have reached the inverter."""
        with self._lock:
            key = group_key(group)
            is_new = key not in self._claims
            self._claims[key] = self.now()
        if is_new:
            self._changed()

    def owns(self, group: Mapping[str, Any]) -> bool:
        with self._lock:
            return group_key(group) in self._claims

    def observe(self, groups: list[dict[str, Any]]) -> None:
        """Learn from a schedule just read from the inverter."""
        now = self.now()
        with self._lock:
            before = (set(self._claims), {k: s for k, (s, _) in self._seen.items()})
            seen: dict[str, tuple[str, datetime.datetime]] = {}
            for group in groups:
                key = group_key(group)
                if group.get("enable") == 1:
                    seen[key] = (_ON, now)
                    continue
                state, since = self._seen.get(key, (None, None))
                if state is not None and state != _ON and since is not None:
                    # FoxESS would have it on again inside its window.
                    if state == _ENDED and _in_window(group, now):
                        state = _USER_OFF
                    seen[key] = (state, since)
                    continue
                if since is None:  # never seen on: judge by today's window
                    since = now.replace(hour=0, minute=0, second=0, microsecond=0)
                ended = _last_end(group, now) >= since
                seen[key] = (_ENDED if ended else _USER_OFF, now)
            self._seen = seen
            self._claims = {
                k: at
                for k, at in self._claims.items()
                if k in seen or now - at < CLAIM_GRACE
            }
            changed = before != (
                set(self._claims),
                {k: s for k, (s, _) in self._seen.items()},
            )
        if changed:
            self._changed()

    def enable_for(self, group: Mapping[str, Any]) -> int:
        """The ``enable`` value to write back for a group being kept."""
        if group.get("enable") == 1:
            return 1
        with self._lock:
            state, _ = self._seen.get(group_key(group), (None, None))
        return 0 if state == _USER_OFF else 1

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            data: dict[str, Any] = {
                "claims": {k: at.isoformat() for k, at in self._claims.items()},
                "seen": {k: [s, at.isoformat()] for k, (s, at) in self._seen.items()},
            }
        if self.scheduler_turned_on:
            data["scheduler_turned_on"] = True
        return data

    def load(self, data: Mapping[str, Any]) -> None:
        """Restore :meth:`to_dict` output; unreadable data is discarded."""
        parse = datetime.datetime.fromisoformat
        try:
            claims = {str(k): parse(v) for k, v in data["claims"].items()}
            seen = {str(k): (str(v[0]), parse(v[1])) for k, v in data["seen"].items()}
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            _LOGGER.warning("Discarding unreadable schedule ownership record")
            return
        with self._lock:
            self._claims, self._seen = claims, seen
        self.scheduler_turned_on = data.get("scheduler_turned_on") is True

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()
