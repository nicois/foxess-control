"""Tests for taper observation recording in the listener layer.

A tick tells us what the BMS accepts only when it delivered less than the
battery was asked for: then ``actual / max_power_w`` measures the limit.
When the request was met, the limit is only known to be at least
``actual / max_power_w`` (D-011).

Bug (issue #50 diagnostics): every paced tick recorded ``actual / max``
as taper, so a 2 kW discharge on a 10.5 kW inverter taught the profile
that the BMS accepts 19 % at that SoC, and every paced tick counted as a
temperature deficit (``taper_deficit_streak`` == ``taper_tick``).

Related: C-014 (taper plausibility), D-011 (SoC-indexed taper),
D-012 (quality gates), D-014 (temperature correction).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from smart_battery.taper import TaperBin, TaperProfile


def _state(
    *,
    last_power_w: int,
    max_power_w: int = 10500,
    taper_deficit_streak: int = 0,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "last_power_w": last_power_w,
        "max_power_w": max_power_w,
        "taper_deficit_streak": taper_deficit_streak,
        **extra,
    }


def _record(
    cur_state: dict[str, Any],
    taper: TaperProfile,
    soc: float,
    coordinator: dict[str, float | None],
    *,
    discharge: bool = False,
    bms_temp: float | None = None,
    export_limit_w: int = 0,
    export_entity: bool = False,
    interval_seconds: int = 300,
) -> None:
    """Run one taper observation the way the listener tick does."""
    from smart_battery.listeners import (
        _discharge_taper_request_w,
        _record_taper_observation,
    )

    hass = MagicMock()
    hass.async_create_task = MagicMock()
    with (
        patch(
            "smart_battery.listeners._get_coordinator_value",
            side_effect=lambda _h, _d, var: coordinator.get(var),
        ),
        patch(
            "smart_battery.listeners._get_bms_temperature",
            return_value=bms_temp,
        ),
        patch(
            "smart_battery.listeners._get_grid_export_limit",
            return_value=export_limit_w,
        ),
        patch(
            "smart_battery.listeners._has_export_limit_entity",
            return_value=export_entity,
        ),
    ):
        request_w = (
            _discharge_taper_request_w(hass, "test_domain", cur_state)
            if discharge
            else cur_state["last_power_w"]
        )
        _record_taper_observation(
            hass,
            "test_domain",
            taper,
            cur_state,
            soc,
            "batDischargePower" if discharge else "batChargePower",
            "record_discharge" if discharge else "record_charge",
            request_w=request_w,
            save_every=100,
            interval_seconds=interval_seconds,
        )


class TestMetRequestIsNotTaper:
    """A paced request the battery met says nothing about a BMS limit."""

    def test_paced_charge_met_records_no_taper(self) -> None:
        taper = TaperProfile()
        state = _state(last_power_w=4552)
        _record(state, taper, 81.0, {"batChargePower": 4.55})

        assert 81 not in taper.charge
        assert state["taper_deficit_streak"] == 0

    def test_paced_discharge_met_records_no_taper(self) -> None:
        """The #50 session: ~2 kW paced discharge on a 10.5 kW inverter."""
        taper = TaperProfile()
        state = _state(last_power_w=2000)
        for _ in range(15):
            _record(
                state,
                taper,
                60.0,
                {"batDischargePower": 2.0, "pvPower": 0.0},
                discharge=True,
                bms_temp=20.0,
                interval_seconds=60,
            )

        assert 60 not in taper.discharge
        assert not taper.discharge_temp
        assert state["taper_deficit_streak"] == 0
        assert state["taper_tick"] == 15

    def test_met_request_raises_a_lower_bin_to_the_bound(self) -> None:
        """The limit is at least actual/max, so a bin below that is wrong."""
        taper = TaperProfile(charge={81: TaperBin(ratio=0.3, count=3)})
        state = _state(last_power_w=6000)
        _record(state, taper, 81.0, {"batChargePower": 6.0})

        assert taper.charge[81].ratio == pytest.approx(6000 / 10500, abs=0.01)
        assert taper.charge[81].count == 3

    def test_met_request_keeps_a_higher_bin(self) -> None:
        taper = TaperProfile(charge={81: TaperBin(ratio=0.9, count=3)})
        state = _state(last_power_w=6000)
        _record(state, taper, 81.0, {"batChargePower": 6.0})

        assert taper.charge[81] == TaperBin(ratio=0.9, count=3)

    def test_charge_above_request_is_not_taper(self) -> None:
        """Solar can push charge above the grid request: still no limit seen."""
        taper = TaperProfile()
        state = _state(last_power_w=4552)
        _record(state, taper, 81.0, {"batChargePower": 6.38})

        assert 81 not in taper.charge


class TestShortfallIsTaper:
    """Delivering less than asked is the BMS limit, measured against max."""

    def test_paced_charge_shortfall_records_ratio_against_max(self) -> None:
        taper = TaperProfile()
        state = _state(last_power_w=8000)
        _record(state, taper, 92.0, {"batChargePower": 6.38})

        assert taper.charge[92].ratio == pytest.approx(6380 / 10500, abs=0.01)
        assert state["taper_deficit_streak"] == 1

    def test_full_power_charge_records_ratio(self) -> None:
        """A met full-power request measures 'no taper' at this SoC."""
        taper = TaperProfile()
        state = _state(last_power_w=10500)
        _record(state, taper, 69.0, {"batChargePower": 10.4})

        assert taper.charge[69].ratio == pytest.approx(10400 / 10500, abs=0.01)

    def test_discharge_shortfall_at_low_soc(self) -> None:
        taper = TaperProfile()
        state = _state(last_power_w=5000)
        _record(
            state,
            taper,
            12.0,
            {"batDischargePower": 3.5, "pvPower": 0.0},
            discharge=True,
            interval_seconds=60,
        )

        assert taper.discharge[12].ratio == pytest.approx(3500 / 10500, abs=0.01)

    def test_sustained_shortfall_records_temperature(self) -> None:
        taper = TaperProfile()
        state = _state(last_power_w=8000, taper_deficit_streak=1)
        _record(
            state,
            taper,
            81.0,
            {"batChargePower": 6.38},
            bms_temp=19.0,
            interval_seconds=300,
        )

        # raw 6380/10500, SoC ratio untrusted (one observation) -> 1.0
        assert taper.charge_temp[19].ratio == pytest.approx(6380 / 10500, abs=0.01)


class TestDischargeRequestExcludesOtherLimits:
    """Solar and the export limit also make the battery deliver less."""

    def test_solar_covering_part_of_the_output_is_not_taper(self) -> None:
        taper = TaperProfile()
        state = _state(last_power_w=5000)
        _record(
            state,
            taper,
            50.0,
            {"batDischargePower": 3.0, "pvPower": 2.0},
            discharge=True,
        )

        assert 50 not in taper.discharge

    def test_configured_export_limit_is_not_taper(self) -> None:
        """5 kW asked, 3 kW export limit + 0.5 kW house: 3.5 kW is all it can do."""
        taper = TaperProfile()
        state = _state(last_power_w=5000)
        _record(
            state,
            taper,
            50.0,
            {"batDischargePower": 3.5, "pvPower": 0.0, "loadsPower": 0.5},
            discharge=True,
            export_limit_w=3000,
        )

        assert 50 not in taper.discharge

    def test_export_actuator_limit_is_not_taper(self) -> None:
        """fdPwr pinned at max; the written export limit paces the output."""
        taper = TaperProfile()
        state = _state(last_power_w=10500, last_export_limit_written_w=3000)
        _record(
            state,
            taper,
            50.0,
            {"batDischargePower": 3.5, "pvPower": 0.0, "loadsPower": 0.5},
            discharge=True,
            export_entity=True,
            export_limit_w=5000,
        )

        assert 50 not in taper.discharge

    def test_unwritten_export_actuator_is_unknown(self) -> None:
        """Before the session writes the actuator, its limit is unknown."""
        taper = TaperProfile(discharge={50: TaperBin(ratio=0.2, count=4)})
        state = _state(last_power_w=10500)
        _record(
            state,
            taper,
            50.0,
            {"batDischargePower": 3.5, "pvPower": 0.0, "loadsPower": 0.5},
            discharge=True,
            export_entity=True,
            export_limit_w=5000,
        )

        assert taper.discharge[50].ratio == pytest.approx(3500 / 10500, abs=0.01)
        assert taper.discharge[50].count == 4
        assert state["taper_deficit_streak"] == 0

    def test_unknown_inputs_only_raise_bounds(self) -> None:
        """Without a PV reading nothing can be measured, only bounded."""
        taper = TaperProfile(discharge={50: TaperBin(ratio=0.2, count=4)})
        state = _state(last_power_w=5000)
        _record(
            state,
            taper,
            50.0,
            {"batDischargePower": 3.0, "pvPower": None},
            discharge=True,
        )

        assert taper.discharge[50].ratio == pytest.approx(3000 / 10500, abs=0.01)
        assert taper.discharge[50].count == 4
        assert state["taper_deficit_streak"] == 0


class TestQualityGates:
    """D-012 gates are unchanged."""

    def test_actual_below_min_actual_w_skipped(self) -> None:
        taper = TaperProfile()
        state = _state(last_power_w=5000)
        _record(state, taper, 50.0, {"batChargePower": 0.03})

        assert 50 not in taper.charge

    def test_low_last_power_skips_observation(self) -> None:
        taper = TaperProfile()
        state = _state(last_power_w=400)
        _record(state, taper, 50.0, {"batChargePower": 0.3})

        assert 50 not in taper.charge
        assert "taper_tick" not in state
