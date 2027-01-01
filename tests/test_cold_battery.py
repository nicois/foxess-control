"""Issue #70: a cold battery charges slowly, and the plan has to know.

Brand-agnostic (C-040).  The battery is the reporter's: 9.6 kWh, 5 kW asked,
2.25 kW accepted below 11 degrees C and 4.12 kW from there, and it warms by
about 3 degrees an hour while charging.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from smart_battery import listeners
from smart_battery.algorithms import (
    calculate_deferred_start,
    is_charge_target_reachable,
)
from smart_battery.sensor_base import project_soc_series
from smart_battery.taper import (
    COLD_CHARGE_RATIO,
    MIN_TEMP_TRUST_COUNT,
    TaperBin,
    TaperProfile,
)

_CAPACITY = 9.6
_MAX_W = 5000
_START = dt.datetime(2027, 1, 1, 1, 30)
_END = dt.datetime(2027, 1, 1, 5, 30)
_TICK = dt.timedelta(minutes=5)


def _cold_limited(temp: float) -> float:
    return 2250.0 if temp < 11 else 4120.0


def _unlimited(_temp: float) -> float:
    return 5000.0


def _plan(taper: TaperProfile, temp: float | None, soc: float = 19.0) -> dt.datetime:
    return calculate_deferred_start(
        soc,
        98,
        _CAPACITY,
        _MAX_W,
        _END,
        net_consumption_kw=0.78,
        start=_START,
        headroom=0.1,
        taper_profile=taper,
        bms_temp_c=temp,
    )


def _observe(
    taper: TaperProfile, state: dict[str, Any], soc: float, temp: float, actual_w: float
) -> None:
    """One charge tick through the listener's own recording rule."""
    data = {"batChargePower": actual_w / 1000, "bmsBatteryTemperature": temp}
    with patch.object(
        listeners, "_get_coordinator_value", lambda _h, _d, var: data.get(var)
    ):
        listeners._record_taper_observation(
            SimpleNamespace(async_create_task=lambda *_a, **_k: None),  # type: ignore[arg-type]
            "test",
            taper,
            state,
            soc,
            "batChargePower",
            "record_charge",
            request_w=state["last_power_w"],
            save_every=10**6,
            interval_seconds=300,
        )


def _night(
    taper: TaperProfile, temp: float, limit: Any, asked_w: int = _MAX_W
) -> tuple[dt.datetime, float]:
    """Charge through one window; returns (start, final SoC)."""
    soc, now, began = 19.0, _START, None
    state: dict[str, Any] = {"last_power_w": asked_w, "max_power_w": _MAX_W}
    while now < _END:
        actual = min(asked_w, limit(temp))
        if began is None:
            if now >= _plan(taper, temp):
                began = now
        elif soc < 98:
            _observe(taper, state, soc, temp, actual)
        if began is not None and soc < 98:
            soc = min(98.0, soc + actual / 1000 / 12 / _CAPACITY * 100)
            temp += 0.27
        now += _TICK
    assert began is not None
    return began, soc


class TestFirstColdNight:
    def test_the_reporters_night_reaches_the_target(self) -> None:
        """It ended at 87 %, having started at 03:30."""
        _, soc = _night(TaperProfile(), 8.7, _cold_limited)
        assert soc == 98

    def test_the_guess_is_only_for_the_cold(self) -> None:
        taper = TaperProfile()
        assert taper.charge_temp_factor(10.9) == COLD_CHARGE_RATIO
        assert taper.charge_temp_factor(11.0) == 1.0
        assert taper.charge_temp_factor(None) == 1.0
        assert taper.discharge_temp_factor(5.0) == 1.0

    def test_warm_learning_says_nothing_about_the_cold(self) -> None:
        taper = TaperProfile()
        taper.charge_temp[12] = TaperBin(0.82, MIN_TEMP_TRUST_COUNT)
        assert taper.charge_temp_factor(10.0) == COLD_CHARGE_RATIO
        assert taper.charge_temp_factor(2.0) == COLD_CHARGE_RATIO

    def test_a_guess_does_not_raise_the_unreachable_warning(self) -> None:
        """C-022 is for targets known to be out of reach."""
        taper = TaperProfile()

        def reachable() -> bool:
            return is_charge_target_reachable(
                19.0, 98, _CAPACITY, 3.9, _MAX_W, 0.78, 0.1, taper, 8.7
            )

        assert reachable()
        taper.charge_temp[8] = TaperBin(0.3, MIN_TEMP_TRUST_COUNT)
        assert not reachable()


class TestTheColdIsCountedOnce:
    def test_repeated_cold_nights_do_not_compound(self) -> None:
        taper = TaperProfile()
        for _ in range(5):
            _, soc = _night(taper, 8.7, _cold_limited)
            assert soc == 98
        assert taper.charge_ratio(25, 8.7) == pytest.approx(0.45, abs=0.02)
        assert taper.charge_ratio(70, 13.0) == pytest.approx(0.82, abs=0.03)

    def test_the_cold_is_forgotten_when_it_is_warm(self) -> None:
        taper = TaperProfile()
        for _ in range(5):
            _night(taper, 8.7, _cold_limited)
        assert taper.charge_ratio(25, 20.0) == pytest.approx(1.0, abs=0.02)
        assert _plan(taper, 20.0) == _plan(TaperProfile(), 20.0)

    def test_taper_near_full_is_still_learned_in_the_cold(self) -> None:
        taper = TaperProfile()
        for _ in range(5):
            _night(taper, 8.7, _cold_limited)
        state: dict[str, Any] = {"last_power_w": _MAX_W, "max_power_w": _MAX_W}
        for _ in range(6):
            _observe(taper, state, 97.0, 8.7, 1000.0)
        assert taper.charge_ratio(97, 8.7) == pytest.approx(0.2, abs=0.03)


class TestABatteryThatCopesWithCold:
    def test_full_power_replaces_the_guess(self) -> None:
        taper = TaperProfile()
        _night(taper, 8.7, _unlimited)
        assert taper.charge_temp_factor(8.7) == pytest.approx(1.0)
        assert _plan(taper, 8.7) == _plan(TaperProfile(), 20.0)

    def test_paced_power_raises_it_as_far_as_was_seen(self) -> None:
        """A met request is a lower bound, not a measurement."""
        taper = TaperProfile()
        _night(taper, 8.7, _unlimited, asked_w=3500)
        assert taper.charge_temp_factor(8.7) == pytest.approx(0.7)

    def test_paced_power_below_the_guess_changes_nothing(self) -> None:
        taper = TaperProfile()
        _night(taper, 8.7, _unlimited, asked_w=1000)
        assert taper.charge_temp_factor(8.7) == COLD_CHARGE_RATIO
        assert not taper.charge_temp


def test_the_forecast_allows_for_the_cold() -> None:
    def end_soc(temp: float) -> float:
        points = project_soc_series(
            _START,
            _START + dt.timedelta(hours=1),
            _START,
            20.0,
            0.0,
            100.0,
            taper_profile=TaperProfile(),
            max_power_w=_MAX_W,
            capacity_kwh=_CAPACITY,
            bms_temp_c=temp,
        )
        return float(points[-1]["soc"])

    assert end_soc(8.0) - 20 == pytest.approx((end_soc(20.0) - 20) * 0.45, rel=0.05)
