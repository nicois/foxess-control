"""Persist the schedule ledger and report groups that are not ours (D-070).

The ledger itself (``foxess/schedule_ledger.py``) knows nothing of Home
Assistant.  It gets a Store of its own rather than a key in the session
Store: it is saved from schedule reads and writes at any moment, and two
load-modify-save cycles on one Store can lose each other's update.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .foxess import WorkMode
from .foxess.schedule_ledger import group_key

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .local_backend import ControlBackend

_LOGGER = logging.getLogger(__name__)

OWNERSHIP_STORAGE_KEY = "foxess_control_schedule_groups"
_STORAGE_VERSION = 1
_UNOWNED_ISSUE = "unowned_schedule_groups"

# Persisted session -> (its work mode, the flag saying its group was written).
_SESSION_MODES = {
    "smart_charge": (WorkMode.FORCE_CHARGE, "charging_started"),
    "smart_discharge": (WorkMode.FORCE_DISCHARGE, "discharging_started"),
}


def ownership_store(hass: HomeAssistant, serial: str) -> Store[dict[str, Any]]:
    """One Store per inverter, so two entries cannot overwrite each other."""
    return Store(hass, _STORAGE_VERSION, f"{OWNERSHIP_STORAGE_KEY}.{serial}")


async def async_setup_ownership(
    hass: HomeAssistant,
    inverter: ControlBackend,
    session_store: Store[dict[str, Any]],
) -> None:
    """Restore the ledger and keep it saved.  Call before any schedule read.

    *session_store* holds the persisted smart sessions.  It matters only on the first
    start with a version that keeps a ledger: a session persisted by an older
    version has a group on the inverter that nobody claimed.
    """
    ledger = inverter.ledger
    ledger.now = dt_util.now
    store = ownership_store(hass, inverter.sn)
    saved = await store.async_load()
    if saved is not None:
        ledger.load(saved)
    else:
        sessions = await session_store.async_load() or {}
        await _adopt_session_groups(hass, inverter, sessions)

    async def _save() -> None:
        await store.async_save(ledger.to_dict())

    @callback
    def _schedule_save() -> None:
        hass.async_create_task(_save(), name="foxess_save_schedule_groups")

    if saved is None:
        await _save()
    # Reads and writes run in the executor, so hop to the event loop.
    ledger.on_change = lambda: hass.loop.call_soon_threadsafe(_schedule_save)


async def _adopt_session_groups(
    hass: HomeAssistant,
    inverter: ControlBackend,
    sessions: dict[str, Any],
) -> None:
    """Claim the groups of sessions started by a version without a ledger.

    A same-mode group inside the session's window can only be the session's:
    those versions deleted every other group of the mode when it started.
    """
    windows = []
    for key, (mode, started) in _SESSION_MODES.items():
        session = sessions.get(key)
        if not isinstance(session, dict) or not session.get(started, True):
            continue
        try:
            start = session["start_hour"] * 60 + session["start_minute"]
            end = session["end_hour"] * 60 + session["end_minute"]
        except (KeyError, TypeError):
            continue  # recovery discards it as corrupted
        windows.append((mode.value, start, end))
    if not windows:
        return
    schedule = await hass.async_add_executor_job(inverter.get_schedule)
    for group in schedule.get("groups") or []:
        g_start = group.get("startHour", 0) * 60 + group.get("startMinute", 0)
        g_end = group.get("endHour", 0) * 60 + group.get("endMinute", 0)
        if any(
            group.get("workMode") == mode and start <= g_start and g_end <= end
            for mode, start, end in windows
        ):
            _LOGGER.info("Adopting the running session's group: %s", group_key(group))
            inverter.ledger.claim(group)


def report_unowned_groups(hass: HomeAssistant, groups: list[dict[str, Any]]) -> None:
    """Raise (or clear) the Repair listing override groups we did not write.

    Usually the user's own schedule, but possibly a leftover of a version
    that kept no record, which would fire every day.  Only the user can tell.
    """
    try:
        if not groups:
            ir.async_delete_issue(hass, DOMAIN, _UNOWNED_ISSUE)
            return
        ir.async_create_issue(
            hass,
            DOMAIN,
            _UNOWNED_ISSUE,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="unowned_schedule_groups",
            translation_placeholders={
                "groups": "\n".join(f"- {group_key(g)}" for g in groups)
            },
        )
    except Exception:  # noqa: BLE001 — a notice must not break setup
        _LOGGER.warning("Could not report unowned schedule groups", exc_info=True)
