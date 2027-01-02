"""Everything kept in the session Store survives simultaneous saves.

The learned profile, both sessions and the captured Min SoC share one file,
and each save loads it, changes one key and writes it back.  Two at once
started from the same copy, so the last to finish undid the other.

These use Home Assistant's own Store: the fault is in how it behaves.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from custom_components.foxess_control._helpers import (
    _save_taper_profile as _save_taper_profile_foxess,
)
from custom_components.foxess_control._min_soc_capture import _save_captured_min_soc
from custom_components.foxess_control.const import DOMAIN
from custom_components.foxess_control.domain_data import FoxESSControlData
from custom_components.foxess_control.smart_battery.listeners import (
    _save_taper_profile,
)
from custom_components.foxess_control.smart_battery.session import (
    clear_stored_session,
    save_session,
)
from custom_components.foxess_control.smart_battery.taper import (
    TaperBin,
    TaperProfile,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

_PROFILE = TaperProfile(charge={50: TaperBin(0.5, 1)})


@pytest_asyncio.fixture  # type: ignore[untyped-decorator,unused-ignore]
async def hass(tmp_path: Path) -> AsyncIterator[HomeAssistant]:
    hass = HomeAssistant(str(tmp_path))
    dd = FoxESSControlData()
    dd.store = Store(hass, 1, "sessions")
    hass.data[DOMAIN] = dd
    yield hass
    await hass.async_stop(force=True)


async def _after(hass: HomeAssistant, *saves: Any) -> dict[str, Any]:
    """What is kept once *saves* have run at the same time."""
    await asyncio.gather(*saves)
    return await hass.data[DOMAIN].store.async_load() or {}


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_first", [True, False])
async def test_learned_profile_and_session(
    hass: HomeAssistant, profile_first: bool
) -> None:
    """Both are saved by the same listener tick."""
    saves = [
        _save_taper_profile(hass, DOMAIN, _PROFILE),
        save_session(hass.data[DOMAIN].store, "smart_charge", {"tick": 1}),
    ]
    kept = await _after(hass, *(saves if profile_first else reversed(saves)))
    assert set(kept) == {"taper_profile", "smart_charge"}


@pytest.mark.asyncio
async def test_profile_saved_by_the_brand_layer(hass: HomeAssistant) -> None:
    kept = await _after(
        hass,
        _save_taper_profile_foxess(hass, _PROFILE),
        save_session(hass.data[DOMAIN].store, "smart_charge", {"tick": 1}),
    )
    assert set(kept) == {"taper_profile", "smart_charge"}


@pytest.mark.asyncio
async def test_captured_min_soc_and_session(hass: HomeAssistant) -> None:
    """Losing it would leave the user's own floor unrestored (issue #4)."""
    kept = await _after(
        hass,
        _save_captured_min_soc(hass, 0),
        save_session(hass.data[DOMAIN].store, "smart_discharge", {"tick": 1}),
    )
    assert len(kept) == 2
    assert 0 in kept.values()


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_first", [True, False])
async def test_last_reading_as_the_session_ends(
    hass: HomeAssistant, profile_first: bool
) -> None:
    """Nor may the ended session come back, to be resumed at a restart."""
    store = hass.data[DOMAIN].store
    await store.async_save({"smart_charge": {"tick": 1}})
    saves = [
        _save_taper_profile(hass, DOMAIN, _PROFILE),
        clear_stored_session(store, "smart_charge"),
    ]
    kept = await _after(hass, *(saves if profile_first else reversed(saves)))
    assert set(kept) == {"taper_profile"}
