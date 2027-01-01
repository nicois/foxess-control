"""Which schedule groups are ours.

The FoxESS schedule carries no owner, so it has to be remembered here (issues
#47, #31, D-070): the mode and window of every group this integration writes
are its *claims*.  Only a claimed group may be removed or replaced without the
user asking.  Every other group is written back as it was read, off ones
included: groups repeat daily until changed, so one that is off was switched
off by somebody.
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


def group_key(group: Mapping[str, Any]) -> str:
    """Mode and window, e.g. ``ForceCharge 02:00-05:00``."""
    return (
        f"{group.get('workMode', '')} "
        f"{group.get('startHour', 0):02d}:{group.get('startMinute', 0):02d}-"
        f"{group.get('endHour', 0):02d}:{group.get('endMinute', 0):02d}"
    )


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
        """Drop the claims to groups gone from a schedule just read."""
        now = self.now()
        present = {group_key(group) for group in groups}
        with self._lock:
            kept = {
                k: at
                for k, at in self._claims.items()
                if k in present or now - at < CLAIM_GRACE
            }
            changed = len(kept) != len(self._claims)
            self._claims = kept
        if changed:
            self._changed()

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            data: dict[str, Any] = {
                "claims": {k: at.isoformat() for k, at in self._claims.items()},
            }
        if self.scheduler_turned_on:
            data["scheduler_turned_on"] = True
        return data

    def load(self, data: Mapping[str, Any]) -> None:
        """Restore :meth:`to_dict` output; unreadable data is discarded."""
        parse = datetime.datetime.fromisoformat
        try:
            claims = {str(k): parse(v) for k, v in data["claims"].items()}
        except (AttributeError, KeyError, TypeError, ValueError):
            _LOGGER.warning("Discarding unreadable schedule ownership record")
            return
        with self._lock:
            self._claims = claims
        self.scheduler_turned_on = data.get("scheduler_turned_on") is True

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()
