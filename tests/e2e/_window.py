"""Session windows for E2E tests, kept clear of UTC midnight.

Service windows are minute-of-day strings and the FoxESS API rejects
schedules that cross midnight (C-009), so a window cannot simply run
into tomorrow.  Near midnight a test has to wait for the new day.

That wait must happen *before* the test sets up the simulator: a test
that sets ``soc=80, work_mode_direct="Feedin"`` and then sleeps 25
minutes inside :func:`tight_window` starts its session with the battery
drained to ~57%, so a smart discharge defers past every timeout (the
beta.3 and beta.6 Flaky Test Detection runs, both started ~23:30 UTC).
:func:`wait_clear_of_utc_midnight` runs from an autouse fixture before
each test, so :func:`tight_window` only has to wait when a test asks for
a window long after it began.
"""

from __future__ import annotations

import datetime
import time

_LAST_MINUTE = 23 * 60 + 59

# Longest window any E2E test requests (30 min) plus the minutes a test
# may spend before asking for it.  A test that starts this far from
# midnight can ask for a 30-minute window without waiting.
MIDNIGHT_GUARD_MINUTES = 40


def _sleep_into_next_utc_day_if_within(minutes: int) -> datetime.datetime:
    """Sleep until 00:00:05 UTC if fewer than ``minutes`` remain today.

    Returns the (possibly new) current UTC time.
    """
    now = datetime.datetime.now(tz=datetime.UTC)
    if now.hour * 60 + now.minute + minutes > _LAST_MINUTE:
        seconds_until_midnight = (
            (23 - now.hour) * 3600 + (59 - now.minute) * 60 + (60 - now.second)
        )
        # 5 s margin so the new ``now`` is firmly inside the new day.
        time.sleep(seconds_until_midnight + 5)
        now = datetime.datetime.now(tz=datetime.UTC)
    return now


def wait_clear_of_utc_midnight() -> None:
    """Before a test starts, wait out UTC midnight if it is near."""
    _sleep_into_next_utc_day_if_within(MIDNIGHT_GUARD_MINUTES)


def tight_window(minutes: int = 30) -> tuple[str, str]:
    """Return a window starting ~2 min before now (UTC), as HH:MM:SS.

    At least ``minutes - 2`` minutes of it remain after ``now``, so the
    session is not cancelled by its own end timer before the test's
    waits finish, and it never crosses midnight (C-009).
    """
    now = _sleep_into_next_utc_day_if_within(max(1, minutes - 2))
    start_min = max(0, now.hour * 60 + now.minute - 2)
    end_min = min(start_min + minutes, _LAST_MINUTE)
    return (
        f"{start_min // 60:02d}:{start_min % 60:02d}:00",
        f"{end_min // 60:02d}:{end_min % 60:02d}:00",
    )
