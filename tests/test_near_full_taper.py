"""Batteries slow down when nearly full, and the plan has to allow for it.

Brand-agnostic (C-040), D-081.  How much they slow varies from hardly to
severely, so the default is mild and gives way to what the battery shows.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from smart_battery import listeners
from smart_battery.algorithms import is_charge_target_reachable
from smart_battery.taper import MIN_TRUST_COUNT, TaperBin, TaperProfile

_MAX_W = 10500


def _tick(
    taper: TaperProfile, soc: float, asked_w: int, actual_w: float, temp: float = 24.0
) -> None:
    """One charge tick through the listener's own recording rule."""
    _session(taper, [(soc, actual_w)], asked_w, temp)


def _session(
    taper: TaperProfile,
    readings: list[tuple[float, float]],
    asked_w: int = _MAX_W,
    temp: float = 24.0,
) -> None:
    state: dict[str, Any] = {"last_power_w": asked_w, "max_power_w": _MAX_W}
    for soc, actual_w in readings:
        data = {"batChargePower": actual_w / 1000, "bmsBatteryTemperature": temp}
        with patch.object(
            listeners,
            "_get_coordinator_value",
            lambda _h, _d, var, data=data: data.get(var),
        ):
            listeners._record_taper_observation(
                SimpleNamespace(async_create_task=lambda *_a, **_k: None),  # type: ignore[arg-type]
                "test",
                taper,
                state,
                soc,
                "batChargePower",
                "record_charge",
                request_w=asked_w,
                save_every=10**6,
                interval_seconds=300,
            )


# What a 42 kWh battery accepted on 2027-01-02, asked for full power.
_SEEN: list[tuple[float, float]] = [
    (soc, 11000.0 if soc < 90 else 6825.0 if soc < 95 else 5120.0)
    for soc in range(80, 100)
]


class TestTheDefault:
    @pytest.mark.parametrize(
        ("soc", "ratio"),
        [(89, 1.0), (90, 0.8), (94, 0.8), (95, 0.6), (98, 0.6), (99, 0.4)],
    )
    def test_assumed_until_seen(self, soc: int, ratio: float) -> None:
        assert TaperProfile().charge_ratio(soc) == ratio

    def test_discharge_has_no_such_default(self) -> None:
        assert TaperProfile().discharge_ratio(99) == 1.0
        assert TaperProfile().discharge_ratio(5) == 1.0

    def test_full_speed_below_90_says_nothing_about_above(self) -> None:
        taper = TaperProfile()
        taper.charge[89] = TaperBin(1.0, MIN_TRUST_COUNT)
        assert taper.charge_ratio(91) == 0.8

    def test_a_worse_limit_below_90_carries_on_above(self) -> None:
        taper = TaperProfile()
        taper.charge[88] = TaperBin(0.38, MIN_TRUST_COUNT)
        assert taper.charge_ratio(91) == 0.38

    def test_does_not_raise_the_unreachable_warning(self) -> None:
        """C-022 is for targets known to be out of reach."""
        taper = TaperProfile()

        def reachable() -> bool:
            # 4.2 kWh at 9.45 kW with 10 % headroom takes 0.49 h.
            return is_charge_target_reachable(
                90, 100, 42.0, 0.55, _MAX_W, 0.0, 0.1, taper, 24.0
            )

        assert reachable()
        for soc in range(90, 100):
            taper.charge[soc] = TaperBin(0.6, MIN_TRUST_COUNT)
        assert not reachable()


class TestGivesWayToRealReadings:
    def test_measured_limits_replace_it(self) -> None:
        taper = TaperProfile()
        for _ in range(2):
            _session(taper, _SEEN)
        assert taper.charge_ratio(92) == pytest.approx(0.65)
        assert taper.charge_ratio(97) == pytest.approx(0.49, abs=0.01)

    def test_a_paced_charge_raises_it_to_what_was_accepted(self) -> None:
        """Most charges are paced, so full power may never be asked for."""
        taper = TaperProfile()
        _tick(taper, 96, asked_w=8400, actual_w=8400)
        assert taper.charge_ratio(96) == pytest.approx(0.8)
        # Fuller batteries accept less, so 92 % takes at least as much.
        assert taper.charge_ratio(92) == pytest.approx(0.8)
        assert taper.charge_ratio(98) == 0.6

    def test_accepted_power_below_the_default_changes_nothing(self) -> None:
        taper = TaperProfile()
        _tick(taper, 96, asked_w=3000, actual_w=3000)
        assert taper.charge_ratio(96) == 0.6

    def test_accepted_power_is_not_a_measured_limit(self) -> None:
        """It took 8.4 kW when asked for 8.4 kW: that is no evidence of a
        limit, so the unreachable check must not see one.
        """
        taper = TaperProfile()
        for soc in range(90, 100):
            _tick(taper, soc, asked_w=8400, actual_w=8400)
        hours = taper.estimate_charge_hours(90, 100, 42.0, _MAX_W, learned_only=True)
        assert hours == pytest.approx(0.4)

    def test_what_was_accepted_survives_a_restart(self) -> None:
        taper = TaperProfile()
        _tick(taper, 96, asked_w=8400, actual_w=8400)
        again = TaperProfile.from_stored(taper.to_dict())
        assert again.charge_ratio(96) == pytest.approx(0.8)


class TestTheSlowFinishStaysAtTheFinish:
    def test_not_applied_to_the_rest_of_the_charge(self) -> None:
        """Only shortfalls are recorded, so there may be none lower down."""
        taper = TaperProfile()
        for soc in range(91, 97):
            taper.charge[soc] = TaperBin(0.65, MIN_TRUST_COUNT)
        assert taper.charge_ratio(40) == 1.0
        assert taper.charge_ratio(98) == pytest.approx(0.6)

    def test_a_slow_end_of_discharge_neither(self) -> None:
        taper = TaperProfile()
        taper.discharge[12] = TaperBin(0.4, MIN_TRUST_COUNT)
        assert taper.discharge_ratio(80) == 1.0
        assert taper.discharge_ratio(5) == 0.4

    def test_not_learned_as_a_temperature_limit(self) -> None:
        """One session left "57 % at 24 degrees", for every later charge."""
        taper = TaperProfile()
        _session(taper, _SEEN)
        assert taper.charge_temp_factor(24.0) == 1.0

    def test_cold_is_still_learned_lower_down(self) -> None:
        taper = TaperProfile()
        _session(taper, [(float(s), 4000.0) for s in range(40, 50)], temp=5.0)
        assert taper.charge_temp_factor(5.0) == pytest.approx(0.38, abs=0.01)
