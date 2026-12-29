"""Tests for FoxESS Control integration setup and service handlers."""

import asyncio
import datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.foxess_control import (
    _build_override_group,
    _calculate_charge_power,
    _calculate_deferred_start,
    _calculate_discharge_power,
    _check_schedule_safe,
    _get_current_soc,
    _get_feedin_energy_kwh,
    _get_net_consumption,
    _groups_overlap,
    _is_expired,
    _is_placeholder,
    _maybe_start_realtime_ws,
    _merge_with_existing,
    _remove_mode_from_schedule,
    _resolve_start_end,
    _resolve_start_end_explicit,
    _sanitize_group,
    _should_start_realtime_ws,
    _should_suspend_discharge,
    _stop_realtime_ws,
)
from custom_components.foxess_control.const import (
    CONF_WEB_USERNAME,
    CONF_WS_MODE,
    DOMAIN,
    WS_MODE_AUTO,
    WS_MODE_SMART_SESSIONS,
)
from custom_components.foxess_control.domain_data import (
    FoxESSControlData,
    FoxESSEntryData,
    build_config,
)
from custom_components.foxess_control.foxess.inverter import (
    Inverter,
    ScheduleGroup,
    WorkMode,
)


class TestResolveStartEnd:
    """Tests for _resolve_start_end."""

    def test_defaults_to_now(self) -> None:
        with patch(
            "custom_components.foxess_control.dt_util.now",
            return_value=datetime.datetime(2026, 4, 7, 10, 0, 0),
        ):
            start, end = _resolve_start_end(datetime.timedelta(hours=1))
            assert start == datetime.datetime(2026, 4, 7, 10, 0, 0)
            assert end == datetime.datetime(2026, 4, 7, 11, 0, 0)

    def test_explicit_start_time(self) -> None:
        with patch(
            "custom_components.foxess_control.dt_util.now",
            return_value=datetime.datetime(2026, 4, 7, 10, 0, 0),
        ):
            start, end = _resolve_start_end(
                datetime.timedelta(hours=2), datetime.time(14, 30)
            )
            assert start == datetime.datetime(2026, 4, 7, 14, 30, 0)
            assert end == datetime.datetime(2026, 4, 7, 16, 30, 0)

    def test_zero_duration_rejected(self) -> None:
        with pytest.raises(ServiceValidationError, match="positive"):
            _resolve_start_end(datetime.timedelta(0))

    def test_negative_duration_rejected(self) -> None:
        with pytest.raises(ServiceValidationError, match="positive"):
            _resolve_start_end(datetime.timedelta(hours=-1))

    def test_exceeds_max_hours(self) -> None:
        with pytest.raises(ServiceValidationError, match="4 hours"):
            _resolve_start_end(datetime.timedelta(hours=5))

    def test_exactly_max_hours(self) -> None:
        with patch(
            "custom_components.foxess_control.dt_util.now",
            return_value=datetime.datetime(2026, 4, 7, 10, 0, 0),
        ):
            start, end = _resolve_start_end(datetime.timedelta(hours=4))
            assert end == datetime.datetime(2026, 4, 7, 14, 0, 0)

    def test_crosses_midnight_rejected(self) -> None:
        with (
            patch(
                "custom_components.foxess_control.dt_util.now",
                return_value=datetime.datetime(2026, 4, 7, 23, 0, 0),
            ),
            pytest.raises(ServiceValidationError, match="midnight"),
        ):
            _resolve_start_end(datetime.timedelta(hours=2))

    def test_explicit_start_crosses_midnight_rejected(self) -> None:
        with (
            patch(
                "custom_components.foxess_control.dt_util.now",
                return_value=datetime.datetime(2026, 4, 7, 10, 0, 0),
            ),
            pytest.raises(ServiceValidationError, match="midnight"),
        ):
            _resolve_start_end(datetime.timedelta(hours=2), datetime.time(23, 0))

    def test_just_before_midnight_ok(self) -> None:
        with patch(
            "custom_components.foxess_control.dt_util.now",
            return_value=datetime.datetime(2026, 4, 7, 23, 0, 0),
        ):
            _, end = _resolve_start_end(datetime.timedelta(minutes=59))
            assert end.date() == datetime.date(2026, 4, 7)


class TestBuildOverrideGroup:
    """Tests for _build_override_group."""

    def test_force_charge_group(self) -> None:
        inverter = MagicMock(spec=Inverter)
        inverter.max_power_w = 10500

        now = datetime.datetime(2026, 4, 7, 14, 30, 0)
        end = datetime.datetime(2026, 4, 7, 15, 30, 0)

        group = _build_override_group(
            now, end, WorkMode.FORCE_CHARGE, inverter, min_soc_on_grid=15, fd_soc=100
        )

        assert group == {
            "enable": 1,
            "startHour": 14,
            "startMinute": 30,
            "endHour": 15,
            "endMinute": 30,
            "workMode": "ForceCharge",
            "minSocOnGrid": 15,
            "fdSoc": 100,
            "fdPwr": 10500,
        }

    def test_force_discharge_group(self) -> None:
        inverter = MagicMock(spec=Inverter)
        inverter.max_power_w = 8400

        now = datetime.datetime(2026, 4, 7, 18, 0, 0)
        end = datetime.datetime(2026, 4, 7, 20, 0, 0)

        group = _build_override_group(
            now, end, WorkMode.FORCE_DISCHARGE, inverter, min_soc_on_grid=10, fd_soc=20
        )

        assert group["workMode"] == "ForceDischarge"
        assert group["fdSoc"] == 20
        assert group["fdPwr"] == 8400
        assert group["minSocOnGrid"] == 10

    def test_custom_power(self) -> None:
        inverter = MagicMock(spec=Inverter)
        inverter.max_power_w = 10500

        now = datetime.datetime(2026, 4, 7, 14, 0, 0)
        end = datetime.datetime(2026, 4, 7, 15, 0, 0)

        group = _build_override_group(
            now,
            end,
            WorkMode.FORCE_CHARGE,
            inverter,
            min_soc_on_grid=15,
            fd_soc=100,
            fd_pwr=6000,
        )

        assert group["fdPwr"] == 6000

    def test_fd_soc_clamped_to_minimum(self) -> None:
        """fdSoc below default api_min_soc (11) is clamped."""
        inverter = MagicMock(spec=Inverter)
        inverter.max_power_w = 10500

        now = datetime.datetime(2026, 4, 7, 18, 0, 0)
        end = datetime.datetime(2026, 4, 7, 20, 0, 0)

        group = _build_override_group(
            now, end, WorkMode.FORCE_DISCHARGE, inverter, min_soc_on_grid=15, fd_soc=10
        )

        assert group["fdSoc"] == 11
        assert group["minSocOnGrid"] == 11  # clamped to <= fdSoc

    def test_fd_soc_clamped_to_custom_api_min_soc(self) -> None:
        """fdSoc is clamped to the custom api_min_soc value."""
        inverter = MagicMock(spec=Inverter)
        inverter.max_power_w = 10500

        now = datetime.datetime(2026, 4, 7, 18, 0, 0)
        end = datetime.datetime(2026, 4, 7, 20, 0, 0)

        group = _build_override_group(
            now,
            end,
            WorkMode.FORCE_DISCHARGE,
            inverter,
            min_soc_on_grid=15,
            fd_soc=5,
            api_min_soc=8,
        )

        assert group["fdSoc"] == 8
        assert group["minSocOnGrid"] == 8  # clamped to <= fdSoc

    def test_min_soc_on_grid_clamped_to_fd_soc(self) -> None:
        """minSocOnGrid exceeding fdSoc is clamped down."""
        inverter = MagicMock(spec=Inverter)
        inverter.max_power_w = 10500

        now = datetime.datetime(2026, 4, 7, 18, 0, 0)
        end = datetime.datetime(2026, 4, 7, 20, 0, 0)

        group = _build_override_group(
            now, end, WorkMode.FORCE_DISCHARGE, inverter, min_soc_on_grid=30, fd_soc=20
        )

        assert group["fdSoc"] == 20
        assert group["minSocOnGrid"] == 20

    def test_default_power_uses_inverter_max(self) -> None:
        inverter = MagicMock(spec=Inverter)
        inverter.max_power_w = 10500

        now = datetime.datetime(2026, 4, 7, 14, 0, 0)
        end = datetime.datetime(2026, 4, 7, 15, 0, 0)

        group = _build_override_group(
            now,
            end,
            WorkMode.FORCE_CHARGE,
            inverter,
            min_soc_on_grid=15,
            fd_soc=100,
        )

        assert group["fdPwr"] == 10500


class TestGroupsOverlap:
    """Tests for _groups_overlap."""

    @staticmethod
    def _g(sh: int, sm: int, eh: int, em: int) -> ScheduleGroup:
        return {
            "enable": 1,
            "startHour": sh,
            "startMinute": sm,
            "endHour": eh,
            "endMinute": em,
            "workMode": "SelfUse",
            "minSocOnGrid": 10,
            "fdSoc": 10,
            "fdPwr": 10500,
        }

    def test_no_overlap(self) -> None:
        assert not _groups_overlap(self._g(10, 0, 11, 0), self._g(12, 0, 13, 0))

    def test_adjacent_no_overlap(self) -> None:
        assert not _groups_overlap(self._g(10, 0, 11, 0), self._g(11, 0, 12, 0))

    def test_overlap(self) -> None:
        assert _groups_overlap(self._g(10, 0, 12, 0), self._g(11, 0, 13, 0))

    def test_contained(self) -> None:
        assert _groups_overlap(self._g(10, 0, 14, 0), self._g(11, 0, 12, 0))


class TestMergeWithExisting:
    """Tests for _merge_with_existing."""

    def _make_group(
        self,
        mode: str,
        start_h: int,
        start_m: int,
        end_h: int,
        end_m: int,
        enable: int = 1,
    ) -> ScheduleGroup:
        return {
            "enable": enable,
            "startHour": start_h,
            "startMinute": start_m,
            "endHour": end_h,
            "endMinute": end_m,
            "workMode": mode,
            "minSocOnGrid": 10,
            "fdSoc": 100,
            "fdPwr": 10500,
        }

    def test_removes_same_mode_keeps_other(self) -> None:
        inverter = MagicMock(spec=Inverter)
        inverter.get_schedule.return_value = {
            "enable": 1,
            "groups": [
                self._make_group("ForceCharge", 8, 0, 10, 0),
                self._make_group("ForceDischarge", 17, 0, 20, 0),
            ],
        }

        new_group = self._make_group("ForceCharge", 12, 0, 14, 0)
        result = _merge_with_existing(
            inverter,
            new_group,
            WorkMode.FORCE_CHARGE,
        )

        modes = [g["workMode"] for g in result]
        assert modes == ["ForceDischarge", "ForceCharge"]
        assert result[-1]["startHour"] == 12

    def test_conflict_with_different_mode_aborts(self) -> None:
        inverter = MagicMock(spec=Inverter)
        inverter.get_schedule.return_value = {
            "enable": 1,
            "groups": [
                self._make_group("ForceDischarge", 13, 0, 15, 0),
            ],
        }

        new_group = self._make_group("ForceCharge", 14, 0, 16, 0)
        with pytest.raises(ServiceValidationError, match="conflicts"):
            _merge_with_existing(
                inverter,
                new_group,
                WorkMode.FORCE_CHARGE,
            )

    def test_force_removes_conflicting_group(self) -> None:
        """With force=True, overlapping groups are removed instead of raising."""
        inverter = MagicMock(spec=Inverter)
        inverter.get_schedule.return_value = {
            "enable": 1,
            "groups": [
                self._make_group("ForceDischarge", 13, 0, 15, 0),
            ],
        }

        new_group = self._make_group("ForceCharge", 14, 0, 16, 0)
        result = _merge_with_existing(
            inverter,
            new_group,
            WorkMode.FORCE_CHARGE,
            force=True,
        )

        assert len(result) == 1
        assert result[0]["workMode"] == "ForceCharge"

    def test_placeholder_groups_ignored(self) -> None:
        """API placeholder groups (workMode 'Invalid') are dropped."""
        inverter = MagicMock(spec=Inverter)
        inverter.get_schedule.return_value = {
            "enable": 1,
            "groups": [
                self._make_group("Invalid", 0, 0, 0, 0, enable=0),
            ],
        }

        new_group = self._make_group("ForceCharge", 14, 0, 16, 0)
        result = _merge_with_existing(
            inverter,
            new_group,
            WorkMode.FORCE_CHARGE,
        )

        assert len(result) == 1
        assert result[0]["workMode"] == "ForceCharge"

    def test_auto_disabled_group_re_enabled(self) -> None:
        """Groups disabled by the API after their window are re-enabled."""
        inverter = MagicMock(spec=Inverter)
        inverter.ledger.enable_for.return_value = 1
        inverter.get_schedule.return_value = {
            "enable": 1,
            "groups": [
                self._make_group("ForceCharge", 11, 0, 14, 0, enable=0),
            ],
        }

        new_group = self._make_group("ForceDischarge", 17, 0, 20, 0)
        result = _merge_with_existing(
            inverter,
            new_group,
            WorkMode.FORCE_DISCHARGE,
        )

        assert len(result) == 2
        fc = [g for g in result if g["workMode"] == "ForceCharge"][0]
        assert fc["enable"] == 1

    def test_empty_schedule(self) -> None:
        inverter = MagicMock(spec=Inverter)
        inverter.get_schedule.return_value = {"enable": 0, "groups": []}

        new_group = self._make_group("ForceCharge", 10, 0, 12, 0)
        result = _merge_with_existing(
            inverter,
            new_group,
            WorkMode.FORCE_CHARGE,
        )

        assert len(result) == 1

    def test_non_overlapping_different_mode_retained(self) -> None:
        inverter = MagicMock(spec=Inverter)
        inverter.get_schedule.return_value = {
            "enable": 1,
            "groups": [
                self._make_group("ForceDischarge", 17, 0, 20, 0),
            ],
        }

        new_group = self._make_group("ForceCharge", 10, 0, 12, 0)
        result = _merge_with_existing(
            inverter,
            new_group,
            WorkMode.FORCE_CHARGE,
        )

        assert len(result) == 2
        modes = [g["workMode"] for g in result]
        assert "ForceDischarge" in modes
        assert "ForceCharge" in modes

    def test_past_groups_retained(self) -> None:
        """Past groups may be recurring daily schedules and must be kept."""
        inverter = MagicMock(spec=Inverter)
        inverter.get_schedule.return_value = {
            "enable": 1,
            "groups": [
                self._make_group("ForceCharge", 8, 0, 10, 0),
            ],
        }

        new_group = self._make_group("ForceDischarge", 14, 0, 16, 0)
        result = _merge_with_existing(
            inverter,
            new_group,
            WorkMode.FORCE_DISCHARGE,
        )

        assert len(result) == 2
        modes = [g["workMode"] for g in result]
        assert "ForceCharge" in modes
        assert "ForceDischarge" in modes

    def test_extra_fields_stripped(self) -> None:
        inverter = MagicMock(spec=Inverter)
        inverter.get_schedule.return_value = {
            "enable": 1,
            "groups": [
                {
                    **self._make_group("ForceDischarge", 17, 0, 20, 0),
                    "extraField": "unexpected",
                },
            ],
        }

        new_group = self._make_group("ForceCharge", 10, 0, 12, 0)
        with patch(
            "custom_components.foxess_control.dt_util.now",
            return_value=datetime.datetime(2026, 4, 7, 10, 0, 0),
        ):
            result = _merge_with_existing(
                inverter,
                new_group,
                WorkMode.FORCE_CHARGE,
            )

        retained = result[0]
        assert "extraField" not in retained

    def test_self_use_baseline_dropped(self) -> None:
        """A full-day SelfUse group should not block force actions."""
        inverter = MagicMock(spec=Inverter)
        inverter.get_schedule.return_value = {
            "enable": 1,
            "groups": [
                self._make_group("SelfUse", 0, 0, 23, 59),
            ],
        }

        new_group = self._make_group("ForceCharge", 14, 0, 16, 0)
        result = _merge_with_existing(
            inverter,
            new_group,
            WorkMode.FORCE_CHARGE,
        )

        assert len(result) == 1
        assert result[0]["workMode"] == "ForceCharge"

    def test_keeps_a_non_overlapping_backup_group(self) -> None:
        """Backup is managed (PR #29): a Backup group made in the FoxESS app
        no longer blocks other overrides; it is kept when it does not
        overlap the new window."""
        inverter = MagicMock(spec=Inverter)
        inverter.get_schedule.return_value = {
            "enable": 1,
            "groups": [self._make_group("Backup", 1, 0, 5, 0)],
        }
        new_group = self._make_group("ForceCharge", 14, 0, 16, 0)
        result = _merge_with_existing(inverter, new_group, WorkMode.FORCE_CHARGE)
        assert [g["workMode"] for g in result] == ["Backup", "ForceCharge"]

    def test_overlapping_backup_group_is_a_conflict(self) -> None:
        """An overlapping Backup group is an ordinary override conflict."""
        inverter = MagicMock(spec=Inverter)
        inverter.get_schedule.return_value = {
            "enable": 1,
            "groups": [self._make_group("Backup", 13, 0, 15, 0)],
        }
        new_group = self._make_group("ForceCharge", 14, 0, 16, 0)
        with pytest.raises(ServiceValidationError, match="conflicts"):
            _merge_with_existing(inverter, new_group, WorkMode.FORCE_CHARGE)

    def test_rejects_schedule_with_unmanaged_mode(self) -> None:
        """Merge refuses if the schedule contains an unmanaged mode."""
        inverter = MagicMock(spec=Inverter)
        inverter.get_schedule.return_value = {
            "enable": 1,
            "groups": [
                self._make_group("ForceDischarge(BAT)", 0, 0, 23, 59),
            ],
        }
        new_group = self._make_group("ForceCharge", 14, 0, 16, 0)
        with pytest.raises(ServiceValidationError, match=r"ForceDischarge\(BAT\)"):
            _merge_with_existing(inverter, new_group, WorkMode.FORCE_CHARGE)


class TestSanitizeGroup:
    """Tests for _sanitize_group."""

    def test_strips_unknown_keys(self) -> None:
        raw: dict[str, Any] = {
            "enable": 1,
            "startHour": 10,
            "startMinute": 0,
            "endHour": 12,
            "endMinute": 0,
            "workMode": "ForceCharge",
            "minSocOnGrid": 15,
            "fdSoc": 100,
            "fdPwr": 10500,
            "id": 12345,
            "properties": {},
        }
        result = _sanitize_group(raw)
        assert "id" not in result
        assert "properties" not in result
        assert result["workMode"] == "ForceCharge"

    def test_clamps_fd_soc_to_api_minimum(self) -> None:
        raw: dict[str, Any] = {
            "enable": 1,
            "startHour": 0,
            "startMinute": 0,
            "endHour": 6,
            "endMinute": 0,
            "workMode": "ForceCharge",
            "minSocOnGrid": 10,
            "fdSoc": 10,
            "fdPwr": 6000,
        }
        result = _sanitize_group(raw)
        assert result["fdSoc"] == 11
        assert result["minSocOnGrid"] <= result["fdSoc"]

    def test_clamps_min_soc_on_grid_to_fd_soc(self) -> None:
        raw: dict[str, Any] = {
            "enable": 1,
            "startHour": 17,
            "startMinute": 0,
            "endHour": 20,
            "endMinute": 0,
            "workMode": "ForceDischarge",
            "minSocOnGrid": 50,
            "fdSoc": 20,
            "fdPwr": 5000,
        }
        result = _sanitize_group(raw)
        assert result["fdSoc"] == 20
        assert result["minSocOnGrid"] == 20

    def test_self_use_keeps_min_soc_on_grid(self) -> None:
        """Issue #59: a Self Use group's floor is not lowered to its fdSoc.

        fdSoc does nothing in Self Use, so it is raised to the floor
        (satisfying C-008) rather than the floor being dropped (P-002).
        """
        raw: dict[str, Any] = {
            "enable": 1,
            "startHour": 0,
            "startMinute": 0,
            "endHour": 23,
            "endMinute": 59,
            "workMode": "SelfUse",
            "minSocOnGrid": 15,
            "fdSoc": 11,
            "fdPwr": 10500,
        }
        result = _sanitize_group(raw)
        assert result["minSocOnGrid"] == 15
        assert result["fdSoc"] == 15


class TestIsPlaceholder:
    """Tests for _is_placeholder."""

    def test_invalid_mode_is_placeholder(self) -> None:
        assert _is_placeholder({"workMode": "Invalid", "enable": 0})

    def test_empty_mode_is_placeholder(self) -> None:
        assert _is_placeholder({"workMode": "", "enable": 0})

    def test_missing_mode_is_placeholder(self) -> None:
        assert _is_placeholder({"enable": 0})

    def test_real_mode_is_not_placeholder(self) -> None:
        assert not _is_placeholder({"workMode": "ForceCharge", "enable": 1})

    def test_disabled_real_mode_is_not_placeholder(self) -> None:
        assert not _is_placeholder({"workMode": "ForceCharge", "enable": 0})

    def test_zero_duration_selfuse_is_placeholder(self) -> None:
        """SelfUse groups with 00:00-00:00 are API fillers, not real entries."""
        assert _is_placeholder(
            {
                "workMode": "SelfUse",
                "enable": 1,
                "startHour": 0,
                "startMinute": 0,
                "endHour": 0,
                "endMinute": 0,
            }
        )

    def test_zero_duration_any_mode_is_placeholder(self) -> None:
        """Any zero-duration group (e.g. 14:00-14:00) is a placeholder."""
        assert _is_placeholder(
            {
                "workMode": "ForceCharge",
                "enable": 1,
                "startHour": 14,
                "startMinute": 0,
                "endHour": 14,
                "endMinute": 0,
            }
        )

    def test_nonzero_duration_is_not_placeholder(self) -> None:
        assert not _is_placeholder(
            {
                "workMode": "SelfUse",
                "enable": 1,
                "startHour": 0,
                "startMinute": 0,
                "endHour": 23,
                "endMinute": 59,
            }
        )


class TestIsExpired:
    """Tests for _is_expired."""

    def test_expired(self) -> None:
        group: ScheduleGroup = {
            "enable": 1,
            "startHour": 8,
            "startMinute": 0,
            "endHour": 10,
            "endMinute": 0,
            "workMode": "ForceCharge",
            "minSocOnGrid": 10,
            "fdSoc": 100,
            "fdPwr": 10500,
        }
        with patch(
            "custom_components.foxess_control.dt_util.now",
            return_value=datetime.datetime(2026, 4, 7, 14, 0, 0),
        ):
            assert _is_expired(group)

    def test_not_expired(self) -> None:
        group: ScheduleGroup = {
            "enable": 1,
            "startHour": 14,
            "startMinute": 0,
            "endHour": 16,
            "endMinute": 0,
            "workMode": "ForceCharge",
            "minSocOnGrid": 10,
            "fdSoc": 100,
            "fdPwr": 10500,
        }
        with patch(
            "custom_components.foxess_control.dt_util.now",
            return_value=datetime.datetime(2026, 4, 7, 14, 0, 0),
        ):
            assert not _is_expired(group)


class TestCalculateChargePower:
    """Tests for _calculate_charge_power."""

    def test_basic_calculation(self) -> None:
        # 50% -> 100% of 10 kWh in 2h; effective = 1.8h → 5/1.8 = 2778W
        # × 1.1 headroom = 3056W
        result = _calculate_charge_power(50.0, 100, 10.0, 2.0, 10000)
        assert result == 3055

    def test_result_is_int(self) -> None:
        result = _calculate_charge_power(50.0, 100, 10.0, 3.0, 10000)
        assert isinstance(result, int)

    def test_clamped_to_min(self) -> None:
        # Very small energy needed → clamped to 100W
        result = _calculate_charge_power(99.0, 100, 10.0, 4.0, 10000)
        assert result == 100

    def test_clamped_to_max(self) -> None:
        # Large energy in short time → clamped to max_power_w
        result = _calculate_charge_power(0.0, 100, 20.0, 0.5, 5000)
        assert result == 5000

    def test_zero_remaining_hours(self) -> None:
        result = _calculate_charge_power(50.0, 100, 10.0, 0.0, 8000)
        assert result == 8000

    def test_negative_remaining_hours(self) -> None:
        result = _calculate_charge_power(50.0, 100, 10.0, -1.0, 8000)
        assert result == 8000

    def test_soc_at_target(self) -> None:
        # energy_needed <= 0, returns 100
        result = _calculate_charge_power(80.0, 80, 10.0, 2.0, 10000)
        assert result == 100

    def test_soc_above_target(self) -> None:
        result = _calculate_charge_power(90.0, 80, 10.0, 2.0, 10000)
        assert result == 100

    def test_consumption_increases_power(self) -> None:
        # 5kWh / 1.8h = 2778W battery + 1500W consumption = 4278W
        # × 1.1 headroom = 4706W
        result = _calculate_charge_power(
            50.0, 100, 10.0, 2.0, 10000, net_consumption_kw=1.5
        )
        assert result == 4705

    def test_consumption_clamped_to_max(self) -> None:
        # 5kWh / 2h = 2500W + 8000W consumption = 10500W → clamped to 10000
        result = _calculate_charge_power(
            50.0, 100, 10.0, 2.0, 10000, net_consumption_kw=8.0
        )
        assert result == 10000

    def test_negative_consumption_ignored(self) -> None:
        # Solar surplus → net negative; should not reduce charge power
        base = _calculate_charge_power(50.0, 100, 10.0, 2.0, 10000)
        with_solar = _calculate_charge_power(
            50.0, 100, 10.0, 2.0, 10000, net_consumption_kw=-3.0
        )
        assert with_solar == base


class TestGetNetConsumption:
    """Tests for _get_net_consumption."""

    def test_returns_loads_minus_pv(self) -> None:
        hass = MagicMock()
        coordinator = MagicMock()
        coordinator.data = {"loadsPower": 3.5, "pvPower": 1.2}
        hass.data = {DOMAIN: {"entry1": {"coordinator": coordinator}}}
        result = _get_net_consumption(hass)
        assert result == pytest.approx(2.3)

    def test_returns_negative_when_solar_exceeds(self) -> None:
        hass = MagicMock()
        coordinator = MagicMock()
        coordinator.data = {"loadsPower": 1.0, "pvPower": 4.0}
        hass.data = {DOMAIN: {"entry1": {"coordinator": coordinator}}}
        result = _get_net_consumption(hass)
        assert result == pytest.approx(-3.0)

    def test_returns_zero_when_no_domain_data(self) -> None:
        hass = MagicMock()
        hass.data = {}
        assert _get_net_consumption(hass) == 0.0

    def test_returns_zero_when_coordinator_data_none(self) -> None:
        hass = MagicMock()
        coordinator = MagicMock()
        coordinator.data = None
        hass.data = {DOMAIN: {"entry1": {"coordinator": coordinator}}}
        assert _get_net_consumption(hass) == 0.0

    def test_returns_zero_when_values_missing(self) -> None:
        hass = MagicMock()
        coordinator = MagicMock()
        coordinator.data = {"SoC": 50}
        hass.data = {DOMAIN: {"entry1": {"coordinator": coordinator}}}
        # loadsPower/pvPower missing → default to 0
        assert _get_net_consumption(hass) == 0.0

    def test_skips_underscore_keys(self) -> None:
        hass = MagicMock()
        coordinator = MagicMock()
        coordinator.data = {"loadsPower": 5.0, "pvPower": 1.0}
        hass.data = {
            DOMAIN: {
                "_state": {"some": "data"},
                "entry1": {"coordinator": coordinator},
            }
        }
        assert _get_net_consumption(hass) == pytest.approx(4.0)


class TestCalculateDeferredStart:
    """Tests for _calculate_deferred_start."""

    def test_basic_deferral(self) -> None:
        # 10kWh * 60% = 6kWh; 10.5kW - 10% headroom = 9.45kW; 6/9.45 = 0.635h
        # + 10% time buffer: 0.635/0.9 = 0.706h ≈ 42min
        end = datetime.datetime(2026, 4, 7, 6, 0, 0)
        result = _calculate_deferred_start(20.0, 80, 10.0, 10500, end)
        # deferred = 06:00 - 42.3min ≈ 05:17
        assert result.hour == 5
        assert result.minute == 17

    def test_soc_at_target_returns_end(self) -> None:
        end = datetime.datetime(2026, 4, 7, 6, 0, 0)
        result = _calculate_deferred_start(80.0, 80, 10.0, 10500, end)
        assert result == end

    def test_soc_above_target_returns_end(self) -> None:
        end = datetime.datetime(2026, 4, 7, 6, 0, 0)
        result = _calculate_deferred_start(90.0, 80, 10.0, 10500, end)
        assert result == end

    def test_large_battery_defers_less(self) -> None:
        # 60kWh * 60% = 36kWh; 9.45kW effective; 36/9.45 = 3.81h
        # + 10% time buffer: 3.81/0.9 = 4.233h ≈ 4h14min
        end = datetime.datetime(2026, 4, 7, 6, 0, 0)
        result = _calculate_deferred_start(20.0, 80, 60.0, 10500, end)
        # 06:00 - 4h14m = 01:46
        assert result.hour == 1
        assert result.minute == 46

    def test_small_charge_needed_defers_more(self) -> None:
        # 10kWh * 10% = 1kWh; 9.45kW effective; 1/9.45 = 0.106h
        # + 10% time buffer: 0.106/0.9 = 0.118h ≈ 7min
        end = datetime.datetime(2026, 4, 7, 6, 0, 0)
        result = _calculate_deferred_start(70.0, 80, 10.0, 10500, end)
        assert result.hour == 5
        assert result.minute == 52

    def test_consumption_brings_start_earlier(self) -> None:
        # 6kWh needed; 10.5kW - 3kW consumption = 7.5kW effective; 6/7.5 = 0.8h
        # + 10% time buffer: 0.8/0.9 = 0.889h ≈ 53min
        end = datetime.datetime(2026, 4, 7, 6, 0, 0)
        result = _calculate_deferred_start(
            20.0, 80, 10.0, 10500, end, net_consumption_kw=3.0
        )
        assert result.hour == 5
        assert result.minute == 6

    def test_high_consumption_uses_remaining_capacity(self) -> None:
        # Consumption nearly equals max power — effective charge is tiny
        # 6kWh needed; 10.5kW - 10kW = 0.5kW; 6/0.5 = 12h
        # + 10% time buffer: 12/0.9 = 13.33h
        end = datetime.datetime(2026, 4, 7, 6, 0, 0)
        result = _calculate_deferred_start(
            20.0, 80, 10.0, 10500, end, net_consumption_kw=10.0
        )
        # 06:00 - 13.33h = 16:40 previous day
        assert result.hour == 16

    def test_negative_consumption_ignored(self) -> None:
        # Solar exceeding load → net negative; treated as 0 → min headroom applies
        end = datetime.datetime(2026, 4, 7, 6, 0, 0)
        no_consumption = _calculate_deferred_start(20.0, 80, 10.0, 10500, end)
        with_solar = _calculate_deferred_start(
            20.0, 80, 10.0, 10500, end, net_consumption_kw=-2.0
        )
        assert with_solar == no_consumption

    def test_clamps_to_start(self) -> None:
        """Deferred start never precedes the window opening."""
        start = datetime.datetime(2026, 4, 7, 11, 0, 0)
        end = datetime.datetime(2026, 4, 7, 12, 0, 0)
        # 90% of 10kWh at 10.5kW needs ~1.14h with headroom — exceeds 1h window
        unclamped = _calculate_deferred_start(10.0, 100, 10.0, 10500, end)
        assert unclamped < start
        clamped = _calculate_deferred_start(10.0, 100, 10.0, 10500, end, start=start)
        assert clamped == start

    def test_start_not_clamped_when_within_window(self) -> None:
        """When deferred start is after window start, no clamping occurs."""
        start = datetime.datetime(2026, 4, 7, 2, 0, 0)
        end = datetime.datetime(2026, 4, 7, 6, 0, 0)
        # Small energy need → deferred start well within window
        result = _calculate_deferred_start(70.0, 80, 10.0, 10500, end, start=start)
        assert result > start


class TestResolveStartEndExplicit:
    """Tests for _resolve_start_end_explicit."""

    def test_valid_window(self) -> None:
        with patch(
            "custom_components.foxess_control.dt_util.now",
            return_value=datetime.datetime(2026, 4, 7, 10, 0, 0),
        ):
            start, end = _resolve_start_end_explicit(
                datetime.time(17, 0), datetime.time(20, 0)
            )
            assert start == datetime.datetime(2026, 4, 7, 17, 0, 0)
            assert end == datetime.datetime(2026, 4, 7, 20, 0, 0)

    def test_end_before_start_rejected(self) -> None:
        with (
            patch(
                "custom_components.foxess_control.dt_util.now",
                return_value=datetime.datetime(2026, 4, 7, 10, 0, 0),
            ),
            pytest.raises(ServiceValidationError, match="after start"),
        ):
            _resolve_start_end_explicit(datetime.time(20, 0), datetime.time(17, 0))

    def test_equal_times_rejected(self) -> None:
        with (
            patch(
                "custom_components.foxess_control.dt_util.now",
                return_value=datetime.datetime(2026, 4, 7, 10, 0, 0),
            ),
            pytest.raises(ServiceValidationError, match="after start"),
        ):
            _resolve_start_end_explicit(datetime.time(17, 0), datetime.time(17, 0))

    def test_exceeds_max_hours(self) -> None:
        with (
            patch(
                "custom_components.foxess_control.dt_util.now",
                return_value=datetime.datetime(2026, 4, 7, 10, 0, 0),
            ),
            pytest.raises(ServiceValidationError, match="4 hours"),
        ):
            _resolve_start_end_explicit(datetime.time(10, 0), datetime.time(15, 0))

    def test_window_already_over_today_means_tomorrow(self) -> None:
        """Issue #61: at 20:00, 02:00-06:00 is the coming night."""
        with patch(
            "custom_components.foxess_control.dt_util.now",
            return_value=datetime.datetime(2026, 12, 24, 20, 0, 0),
        ):
            start, end = _resolve_start_end_explicit(
                datetime.time(2, 0), datetime.time(6, 0)
            )
        assert start == datetime.datetime(2026, 12, 25, 2, 0, 0)
        assert end == datetime.datetime(2026, 12, 25, 6, 0, 0)

    def test_window_under_way_stays_today(self) -> None:
        with patch(
            "custom_components.foxess_control.dt_util.now",
            return_value=datetime.datetime(2026, 12, 24, 3, 0, 0),
        ):
            start, end = _resolve_start_end_explicit(
                datetime.time(2, 0), datetime.time(6, 0)
            )
        assert start == datetime.datetime(2026, 12, 24, 2, 0, 0)
        assert end == datetime.datetime(2026, 12, 24, 6, 0, 0)


class TestResolveStartEndTomorrow:
    def test_start_time_whose_window_is_over_means_tomorrow(self) -> None:
        """Issue #61 for force_charge and the other timed actions."""
        with patch(
            "custom_components.foxess_control.dt_util.now",
            return_value=datetime.datetime(2026, 12, 24, 20, 0, 0),
        ):
            start, end = _resolve_start_end(
                datetime.timedelta(hours=4), datetime.time(2, 0)
            )
        assert start == datetime.datetime(2026, 12, 25, 2, 0, 0)
        assert end == datetime.datetime(2026, 12, 25, 6, 0, 0)

    def test_start_time_inside_its_window_stays_today(self) -> None:
        with patch(
            "custom_components.foxess_control.dt_util.now",
            return_value=datetime.datetime(2026, 12, 24, 3, 0, 0),
        ):
            start, end = _resolve_start_end(
                datetime.timedelta(hours=4), datetime.time(2, 0)
            )
        assert start == datetime.datetime(2026, 12, 24, 2, 0, 0)


class TestRemoveModeFromSchedule:
    """Tests for _remove_mode_from_schedule."""

    @staticmethod
    def _make_group(mode: str, sh: int, eh: int) -> dict[str, Any]:
        return {
            "enable": 1,
            "startHour": sh,
            "startMinute": 0,
            "endHour": eh,
            "endMinute": 0,
            "workMode": mode,
            "minSocOnGrid": 15,
            "fdSoc": 100,
            "fdPwr": 10500,
        }

    def test_removes_target_mode_keeps_others(self) -> None:
        inv = MagicMock(spec=Inverter)
        inv.get_schedule.return_value = {
            "groups": [
                self._make_group("ForceCharge", 2, 6),
                self._make_group("ForceDischarge", 17, 20),
            ]
        }

        _remove_mode_from_schedule(inv, WorkMode.FORCE_DISCHARGE, 15)

        inv.set_schedule.assert_called_once()
        groups = inv.set_schedule.call_args.args[0]
        assert len(groups) == 1
        assert groups[0]["workMode"] == "ForceCharge"

    def test_falls_back_to_self_use_when_empty(self) -> None:
        inv = MagicMock(spec=Inverter)
        inv.get_schedule.return_value = {
            "groups": [self._make_group("ForceDischarge", 17, 20)]
        }

        _remove_mode_from_schedule(inv, WorkMode.FORCE_DISCHARGE, 15)

        inv.self_use.assert_called_once_with(15)
        inv.set_schedule.assert_not_called()

    def test_skips_placeholders(self) -> None:
        inv = MagicMock(spec=Inverter)
        inv.get_schedule.return_value = {
            "groups": [
                {"workMode": "Invalid", "enable": 0},
                self._make_group("ForceCharge", 2, 6),
                self._make_group("ForceDischarge", 17, 20),
            ]
        }

        _remove_mode_from_schedule(inv, WorkMode.FORCE_DISCHARGE, 15)

        inv.set_schedule.assert_called_once()
        groups = inv.set_schedule.call_args.args[0]
        assert len(groups) == 1
        assert groups[0]["workMode"] == "ForceCharge"

    def test_re_enables_auto_disabled_groups(self) -> None:
        inv = MagicMock(spec=Inverter)
        inv.ledger.enable_for.return_value = 1
        inv.get_schedule.return_value = {
            "groups": [
                {**self._make_group("ForceCharge", 2, 6), "enable": 0},
                self._make_group("ForceDischarge", 17, 20),
            ]
        }

        _remove_mode_from_schedule(inv, WorkMode.FORCE_DISCHARGE, 15)

        groups = inv.set_schedule.call_args.args[0]
        assert groups[0]["enable"] == 1

    def test_rejects_schedule_with_unmanaged_mode(self) -> None:
        inv = MagicMock(spec=Inverter)
        inv.get_schedule.return_value = {
            "groups": [
                self._make_group("ForceCharge", 2, 6),
                self._make_group("ForceDischarge(BAT)", 22, 6),
            ]
        }

        with pytest.raises(ServiceValidationError, match=r"ForceDischarge\(BAT\)"):
            _remove_mode_from_schedule(inv, WorkMode.FORCE_CHARGE, 15)

        inv.set_schedule.assert_not_called()
        inv.self_use.assert_not_called()

    def test_skips_zero_duration_selfuse_placeholders(self) -> None:
        """API returns 8 groups; unused slots are 00:00-00:00 SelfUse.

        After removing ForceDischarge, these must be filtered out to
        avoid API error 42023 (Time overlap).
        """
        filler = {
            "enable": 1,
            "startHour": 0,
            "startMinute": 0,
            "endHour": 0,
            "endMinute": 0,
            "workMode": "SelfUse",
            "minSocOnGrid": 11,
            "fdSoc": 11,
            "fdPwr": 0,
        }
        inv = MagicMock(spec=Inverter)
        inv.get_schedule.return_value = {
            "groups": [
                self._make_group("ForceDischarge", 17, 20),
                *[filler.copy() for _ in range(7)],
            ]
        }

        _remove_mode_from_schedule(inv, WorkMode.FORCE_DISCHARGE, 15)

        # All groups were either the target mode or placeholders — self_use fallback
        inv.self_use.assert_called_once_with(15)
        inv.set_schedule.assert_not_called()

    def test_keeps_real_groups_alongside_zero_duration_fillers(self) -> None:
        """Real groups survive even when surrounded by zero-duration fillers."""
        filler = {
            "enable": 1,
            "startHour": 0,
            "startMinute": 0,
            "endHour": 0,
            "endMinute": 0,
            "workMode": "SelfUse",
            "minSocOnGrid": 11,
            "fdSoc": 11,
            "fdPwr": 0,
        }
        inv = MagicMock(spec=Inverter)
        inv.get_schedule.return_value = {
            "groups": [
                self._make_group("ForceCharge", 2, 6),
                self._make_group("ForceDischarge", 17, 20),
                *[filler.copy() for _ in range(6)],
            ]
        }

        _remove_mode_from_schedule(inv, WorkMode.FORCE_DISCHARGE, 15)

        inv.set_schedule.assert_called_once()
        groups = inv.set_schedule.call_args.args[0]
        assert len(groups) == 1
        assert groups[0]["workMode"] == "ForceCharge"


class TestGetCurrentSoc:
    """Tests for _get_current_soc helper."""

    def _make_hass(
        self,
        coordinator_soc: float | None = None,
    ) -> MagicMock:
        hass = MagicMock()

        # Coordinator
        mock_coordinator = MagicMock()
        if coordinator_soc is not None:
            mock_coordinator.data = {"SoC": coordinator_soc}
        else:
            mock_coordinator.data = None

        hass.data = {
            DOMAIN: {
                "entry1": {
                    "inverter": MagicMock(),
                    "coordinator": mock_coordinator,
                },
            }
        }
        return hass

    def test_returns_coordinator_soc(self) -> None:
        hass = self._make_hass(coordinator_soc=60.0)
        assert _get_current_soc(hass) == 60.0

    def test_returns_none_when_unavailable(self) -> None:
        hass = self._make_hass(coordinator_soc=None)
        assert _get_current_soc(hass) is None


class TestGetNetConsumptionParseErrors:
    """Tests for _get_net_consumption when coordinator returns bad values."""

    def test_string_value_returns_zero_and_logs(self) -> None:
        hass = MagicMock()
        coordinator = MagicMock()
        coordinator.data = {"loadsPower": "12.5kW", "pvPower": 1.0}
        hass.data = {DOMAIN: {"entry1": {"coordinator": coordinator}}}
        result = _get_net_consumption(hass)
        assert result == 0.0

    def test_none_values_returns_zero(self) -> None:
        hass = MagicMock()
        coordinator = MagicMock()
        coordinator.data = {"loadsPower": None, "pvPower": None}
        hass.data = {DOMAIN: {"entry1": {"coordinator": coordinator}}}
        result = _get_net_consumption(hass)
        assert result == 0.0

    def test_empty_coordinator_data_returns_zero(self) -> None:
        """loadsPower/pvPower absent → defaults to 0, so net = 0."""
        hass = MagicMock()
        coordinator = MagicMock()
        coordinator.data = {}
        hass.data = {DOMAIN: {"entry1": {"coordinator": coordinator}}}
        assert _get_net_consumption(hass) == 0.0


class TestGetFeedinEnergyKwh:
    """Tests for _get_feedin_energy_kwh."""

    def test_returns_feedin_energy(self) -> None:
        hass = MagicMock()
        coordinator = MagicMock()
        coordinator.data = {"feedin": 657.1}
        hass.data = {DOMAIN: {"entry1": {"coordinator": coordinator}}}
        assert _get_feedin_energy_kwh(hass) == 657.1

    def test_returns_none_when_no_domain_data(self) -> None:
        hass = MagicMock()
        hass.data = {}
        assert _get_feedin_energy_kwh(hass) is None

    def test_returns_none_when_no_coordinator(self) -> None:
        hass = MagicMock()
        hass.data = {DOMAIN: {"entry1": {"inverter": MagicMock()}}}
        assert _get_feedin_energy_kwh(hass) is None

    def test_returns_none_when_feedin_missing(self) -> None:
        hass = MagicMock()
        coordinator = MagicMock()
        coordinator.data = {"SoC": 80.0}
        hass.data = {DOMAIN: {"entry1": {"coordinator": coordinator}}}
        assert _get_feedin_energy_kwh(hass) is None

    def test_returns_none_for_bad_value(self) -> None:
        hass = MagicMock()
        coordinator = MagicMock()
        coordinator.data = {"feedin": "bad"}
        hass.data = {DOMAIN: {"entry1": {"coordinator": coordinator}}}
        assert _get_feedin_energy_kwh(hass) is None

    def test_skips_underscore_keys(self) -> None:
        hass = MagicMock()
        coordinator = MagicMock()
        coordinator.data = {"feedin": 100.0}
        hass.data = {DOMAIN: {"_internal": {"coordinator": coordinator}}}
        assert _get_feedin_energy_kwh(hass) is None


class TestCalculateChargePowerEdgeCases:
    """Edge case tests for _calculate_charge_power with consumption."""

    def test_consumption_exceeds_max_power(self) -> None:
        # 5kWh/2h = 2500W + 20000W consumption → clamped to 10000
        result = _calculate_charge_power(
            50.0, 100, 10.0, 2.0, 10000, net_consumption_kw=20.0
        )
        assert result == 10000

    def test_zero_battery_capacity(self) -> None:
        # 0 capacity → 0 energy needed → min power 100
        result = _calculate_charge_power(
            50.0, 100, 0.0, 2.0, 10000, net_consumption_kw=3.0
        )
        assert result == 100

    def test_very_small_remaining_with_consumption(self) -> None:
        # Tiny remaining time → max power regardless of consumption
        result = _calculate_charge_power(
            50.0, 100, 10.0, 0.001, 10000, net_consumption_kw=2.0
        )
        assert result == 10000


class TestCalculateChargePowerTrajectory:
    """Tests for trajectory catch-up logic in _calculate_charge_power."""

    def test_behind_trajectory_returns_max_power(self) -> None:
        """When actual energy is behind the ideal trajectory, charge at max."""
        # 10 kWh battery, target 100%, started at 5 kWh (50%)
        # 4-hour window with 10% headroom → effective 3.6h
        # Energy to add = 10 - 5 = 5 kWh
        # 1h elapsed → progress = 1/3.6 = 0.278 → ideal = 5 + 0.278*5 = 6.39 kWh
        # Actual = 5.5 kWh (55%) < 6.39 → behind schedule → max power
        result = _calculate_charge_power(
            55.0,
            100,
            10.0,
            3.0,
            10000,
            headroom=0.10,
            charging_started_energy_kwh=5.0,
            elapsed_since_charge_started=1.0,
            effective_charge_window=4.0,
        )
        assert result == 10000

    def test_ahead_of_trajectory_uses_normal_pacing(self) -> None:
        """When actual energy is ahead of trajectory, use normal pacing."""
        # Same setup but actual = 7 kWh (70%) > ideal 6.39 → normal pacing
        result = _calculate_charge_power(
            70.0,
            100,
            10.0,
            3.0,
            10000,
            headroom=0.10,
            charging_started_energy_kwh=5.0,
            elapsed_since_charge_started=1.0,
            effective_charge_window=4.0,
        )
        assert result < 10000

    def test_on_trajectory_uses_normal_pacing(self) -> None:
        """When exactly on trajectory, use normal pacing (not max)."""
        # ideal at 1h = 5 + (1/3.6)*5 = 6.389 kWh → soc ~63.89%
        # Set actual just above ideal
        result = _calculate_charge_power(
            64.0,
            100,
            10.0,
            3.0,
            10000,
            headroom=0.10,
            charging_started_energy_kwh=5.0,
            elapsed_since_charge_started=1.0,
            effective_charge_window=4.0,
        )
        assert result < 10000

    def test_no_started_energy_skips_trajectory_check(self) -> None:
        """When charging_started_energy_kwh is None, no trajectory check."""
        result = _calculate_charge_power(
            55.0,
            100,
            10.0,
            3.0,
            10000,
            headroom=0.10,
            charging_started_energy_kwh=None,
            elapsed_since_charge_started=1.0,
            effective_charge_window=4.0,
        )
        # Normal pacing, not max power
        assert result < 10000

    def test_zero_elapsed_skips_trajectory_check(self) -> None:
        """At the very start (elapsed=0), no trajectory check."""
        result = _calculate_charge_power(
            50.0,
            100,
            10.0,
            4.0,
            10000,
            headroom=0.10,
            charging_started_energy_kwh=5.0,
            elapsed_since_charge_started=0.0,
            effective_charge_window=4.0,
        )
        assert result < 10000

    def test_trajectory_behind_triggers_max_power(self) -> None:
        """When SoC is behind the ideal trajectory, return max power."""
        # Started at 50% (5 kWh), target 100% (10 kWh), 4h window.
        # After 1h at headroom=0.10, effective window = 3.6h,
        # ideal progress = 1/3.6 = 27.8%, ideal energy = 5 + 0.278*5 = 6.39 kWh
        # SoC 55% = 5.5 kWh < 6.39 → behind → max power
        result = _calculate_charge_power(
            55.0,
            100,
            10.0,
            3.0,
            10000,
            headroom=0.10,
            charging_started_energy_kwh=5.0,
            elapsed_since_charge_started=1.0,
            effective_charge_window=4.0,
        )
        assert result == 10000

    def test_trajectory_regained_resumes_normal(self) -> None:
        """Once ahead of trajectory again, reverts to normal pacing."""
        # Started at 50% (5 kWh), now at 70% (7 kWh), ideal is ~6.39 kWh
        result = _calculate_charge_power(
            70.0,
            100,
            10.0,
            3.0,
            10000,
            headroom=0.10,
            charging_started_energy_kwh=5.0,
            elapsed_since_charge_started=1.0,
            effective_charge_window=4.0,
        )
        assert result < 10000

    def test_small_deficit_within_tolerance_uses_normal_pacing(self) -> None:
        """A deficit smaller than the tolerance does not trigger max power."""
        # ideal = 6.39, actual = 6.2 → deficit = 0.19 kWh
        # tolerance = 100W / 1000 * 3h = 0.3 kWh → deficit < tolerance
        result = _calculate_charge_power(
            62.0,
            100,
            10.0,
            3.0,
            10000,
            headroom=0.10,
            charging_started_energy_kwh=5.0,
            elapsed_since_charge_started=1.0,
            effective_charge_window=4.0,
            min_power_change_w=100,
        )
        assert result < 10000

    def test_large_deficit_exceeding_tolerance_returns_max(self) -> None:
        """A deficit larger than the tolerance triggers max power."""
        # ideal = 6.39, actual = 5.5 → deficit = 0.89 kWh
        # tolerance = 100W / 1000 * 3h = 0.3 kWh → deficit > tolerance
        result = _calculate_charge_power(
            55.0,
            100,
            10.0,
            3.0,
            10000,
            headroom=0.10,
            charging_started_energy_kwh=5.0,
            elapsed_since_charge_started=1.0,
            effective_charge_window=4.0,
            min_power_change_w=100,
        )
        assert result == 10000

    def test_tolerance_shrinks_as_window_closes(self) -> None:
        """With little time remaining, tolerance is smaller → easier to burst."""
        # ideal at 3.5h elapsed (of 3.6 effective) ≈ 97% progress
        # ideal = 5 + 0.972*5 = 9.86 kWh; actual = 9.5 → deficit = 0.36 kWh
        # tolerance = 100W / 1000 * 0.5h = 0.05 kWh → deficit > tolerance
        result = _calculate_charge_power(
            95.0,
            100,
            10.0,
            0.5,
            10000,
            headroom=0.10,
            charging_started_energy_kwh=5.0,
            elapsed_since_charge_started=3.5,
            effective_charge_window=4.0,
            min_power_change_w=100,
        )
        assert result == 10000


class TestCalculateDeferredStartEdgeCases:
    """Edge case tests for _calculate_deferred_start with consumption."""

    def test_consumption_equals_max_power(self) -> None:
        # Net consumption = max power → fallback to 10% headroom
        end = datetime.datetime(2026, 4, 7, 6, 0, 0)
        result = _calculate_deferred_start(
            20.0, 80, 10.0, 10500, end, net_consumption_kw=10.5
        )
        # effective = 10% of 10.5 = 1.05kW; 6kWh / 1.05 = 5.71h
        # + 10% time buffer: 5.71/0.9 = 6.35h
        # Start = 06:00 - 6.35h = 23:39 previous day
        assert result.hour == 23
        assert result.minute == 39

    def test_consumption_exceeds_max_power(self) -> None:
        # Net consumption > max power → same fallback to 10%
        end = datetime.datetime(2026, 4, 7, 6, 0, 0)
        result = _calculate_deferred_start(
            20.0, 80, 10.0, 10500, end, net_consumption_kw=15.0
        )
        # Same as above: effective = 1.05kW; + 10% buffer → 6.35h
        assert result.hour == 23
        assert result.minute == 39

    def test_zero_battery_capacity(self) -> None:
        end = datetime.datetime(2026, 4, 7, 6, 0, 0)
        result = _calculate_deferred_start(
            50.0, 100, 0.0, 10500, end, net_consumption_kw=3.0
        )
        # 0 energy needed → returns end
        assert result == end


class TestCheckScheduleSafe:
    """Tests for _check_schedule_safe validation."""

    def test_empty_groups_passes(self) -> None:
        _check_schedule_safe([])

    def test_self_use_groups_pass(self) -> None:
        groups: list[dict[str, Any]] = [
            {
                "workMode": "SelfUse",
                "startHour": 0,
                "startMinute": 0,
                "endHour": 23,
                "endMinute": 59,
            },
        ]
        _check_schedule_safe(groups)

    def test_managed_modes_pass(self) -> None:
        groups: list[dict[str, Any]] = [
            {
                "workMode": "ForceCharge",
                "startHour": 1,
                "startMinute": 0,
                "endHour": 5,
                "endMinute": 0,
            },
            {
                "workMode": "ForceDischarge",
                "startHour": 17,
                "startMinute": 0,
                "endHour": 20,
                "endMinute": 0,
            },
            {
                "workMode": "Feedin",
                "startHour": 12,
                "startMinute": 0,
                "endHour": 16,
                "endMinute": 0,
            },
        ]
        _check_schedule_safe(groups)

    def test_placeholder_groups_ignored(self) -> None:
        groups: list[dict[str, Any]] = [
            {
                "workMode": "Invalid",
                "startHour": 0,
                "startMinute": 0,
                "endHour": 0,
                "endMinute": 0,
            },
            {
                "workMode": "",
                "startHour": 0,
                "startMinute": 0,
                "endHour": 0,
                "endMinute": 0,
            },
        ]
        _check_schedule_safe(groups)

    def test_unmanaged_mode_raises(self) -> None:
        groups: list[dict[str, Any]] = [
            {
                "workMode": "ForceDischarge(BAT)",
                "startHour": 0,
                "startMinute": 0,
                "endHour": 23,
                "endMinute": 59,
            },
        ]
        with pytest.raises(ServiceValidationError, match=r"ForceDischarge\(BAT\)"):
            _check_schedule_safe(groups)

    def test_unknown_mode_raises(self) -> None:
        groups: list[dict[str, Any]] = [
            {
                "workMode": "PeakShaving",
                "startHour": 8,
                "startMinute": 0,
                "endHour": 20,
                "endMinute": 0,
            },
        ]
        with pytest.raises(ServiceValidationError, match="PeakShaving"):
            _check_schedule_safe(groups)

    def test_unmanaged_among_managed_raises(self) -> None:
        """A single unmanaged group among managed ones still raises."""
        groups: list[dict[str, Any]] = [
            {
                "workMode": "ForceCharge",
                "startHour": 1,
                "startMinute": 0,
                "endHour": 5,
                "endMinute": 0,
            },
            {
                "workMode": "ForceDischarge(BAT)",
                "startHour": 22,
                "startMinute": 0,
                "endHour": 6,
                "endMinute": 0,
            },
        ]
        with pytest.raises(ServiceValidationError, match=r"ForceDischarge\(BAT\)"):
            _check_schedule_safe(groups)


class TestCalculateDischargePower:
    """Tests for _calculate_discharge_power."""

    def test_basic_calculation(self) -> None:
        # 80% -> 10% of 10 kWh in 2h; energy=7kWh, effective=1.8h → 3889W
        # × 1.1 headroom = 4278W
        result = _calculate_discharge_power(80.0, 10, 10.0, 2.0, 10000)
        assert result == 4277

    def test_result_is_int(self) -> None:
        result = _calculate_discharge_power(80.0, 10, 10.0, 3.0, 10000)
        assert isinstance(result, int)

    def test_clamped_to_min(self) -> None:
        # Very small energy to discharge → clamped to 100W
        result = _calculate_discharge_power(11.0, 10, 10.0, 4.0, 10000)
        assert result == 100

    def test_clamped_to_max(self) -> None:
        # Large energy in short time → clamped to max_power_w
        result = _calculate_discharge_power(100.0, 10, 20.0, 0.5, 5000)
        assert result == 5000

    def test_zero_remaining_hours(self) -> None:
        result = _calculate_discharge_power(80.0, 10, 10.0, 0.0, 8000)
        assert result == 8000

    def test_negative_remaining_hours(self) -> None:
        result = _calculate_discharge_power(80.0, 10, 10.0, -1.0, 8000)
        assert result == 8000

    def test_soc_at_min(self) -> None:
        # energy <= 0, returns 100
        result = _calculate_discharge_power(10.0, 10, 10.0, 2.0, 10000)
        assert result == 100

    def test_soc_below_min(self) -> None:
        result = _calculate_discharge_power(5.0, 10, 10.0, 2.0, 10000)
        assert result == 100

    def test_consumption_decreases_power(self) -> None:
        # House load assists discharge: net consumption is subtracted
        base = _calculate_discharge_power(80.0, 10, 10.0, 2.0, 10000)
        with_load = _calculate_discharge_power(
            80.0, 10, 10.0, 2.0, 10000, net_consumption_kw=1.5
        )
        assert with_load < base

    def test_consumption_exceeds_needed_floors_at_consumption(self) -> None:
        # House load exceeds paced rate → safety floor at consumption × 1.5
        # to prevent grid import with margin for inter-poll spikes
        result = _calculate_discharge_power(
            20.0, 10, 10.0, 2.0, 10000, net_consumption_kw=5.0
        )
        assert result == 7500  # 5kW × 1.5 safety factor

    def test_negative_consumption_ignored(self) -> None:
        # Solar surplus → net negative; should not increase discharge power
        base = _calculate_discharge_power(80.0, 10, 10.0, 2.0, 10000)
        with_solar = _calculate_discharge_power(
            80.0, 10, 10.0, 2.0, 10000, net_consumption_kw=-3.0
        )
        assert with_solar == base

    def test_custom_headroom(self) -> None:
        # Higher headroom → shorter effective time → higher power
        low_headroom = _calculate_discharge_power(
            80.0, 10, 10.0, 2.0, 10000, headroom=0.05
        )
        high_headroom = _calculate_discharge_power(
            80.0, 10, 10.0, 2.0, 10000, headroom=0.20
        )
        assert high_headroom > low_headroom

    def test_explicit_power_as_ceiling(self) -> None:
        # Even with pacing, result should not exceed max_power_w
        result = _calculate_discharge_power(100.0, 0, 50.0, 1.0, 3000)
        assert result == 3000


class TestDischargePowerFeedinConstraint:
    """Tests for feedin_remaining_kwh in _calculate_discharge_power."""

    def test_feedin_none_has_no_effect(self) -> None:
        base = _calculate_discharge_power(80.0, 10, 10.0, 2.0, 10000)
        with_none = _calculate_discharge_power(
            80.0, 10, 10.0, 2.0, 10000, feedin_remaining_kwh=None
        )
        assert with_none == base

    def test_generous_feedin_has_no_effect(self) -> None:
        # feedin budget (20 kWh) > energy to drain (7 kWh) → no capping
        base = _calculate_discharge_power(80.0, 10, 10.0, 2.0, 10000)
        with_feedin = _calculate_discharge_power(
            80.0, 10, 10.0, 2.0, 10000, feedin_remaining_kwh=20.0
        )
        assert with_feedin == base

    def test_tight_feedin_reduces_power(self) -> None:
        # 7 kWh to drain, only 3 kWh feedin budget, no house load
        # max drain = 3 + 0*2 = 3 kWh < 7 → energy capped to 3
        base = _calculate_discharge_power(80.0, 10, 10.0, 2.0, 10000)
        constrained = _calculate_discharge_power(
            80.0, 10, 10.0, 2.0, 10000, feedin_remaining_kwh=3.0
        )
        assert constrained < base

    def test_house_load_increases_effective_budget(self) -> None:
        # feedin=3 kWh, house load=1 kW, 2h → house absorbs 2 kWh
        # max drain = 3 + 1*2 = 5 kWh
        no_load = _calculate_discharge_power(
            80.0,
            10,
            10.0,
            2.0,
            10000,
            net_consumption_kw=0.0,
            feedin_remaining_kwh=3.0,
        )
        with_load = _calculate_discharge_power(
            80.0,
            10,
            10.0,
            2.0,
            10000,
            net_consumption_kw=1.0,
            feedin_remaining_kwh=3.0,
        )
        # With house load the effective budget is larger, but house load
        # is also subtracted from power. Net result: more total drain
        # is achievable so pacing can be more aggressive.
        # The key test: both are less than the unconstrained base.
        unconstrained = _calculate_discharge_power(80.0, 10, 10.0, 2.0, 10000)
        assert no_load < unconstrained
        assert with_load < unconstrained

    def test_feedin_zero_with_no_load_returns_min(self) -> None:
        # No feedin budget and no house load → can't drain anything → 100W
        result = _calculate_discharge_power(
            80.0, 10, 10.0, 2.0, 10000, feedin_remaining_kwh=0.0
        )
        assert result == 100

    def test_feedin_zero_with_house_load(self) -> None:
        # No feedin budget but house load absorbs energy
        # max drain = 0 + 1.5*2 = 3 kWh; energy needed = 7 kWh → capped to 3
        # Paced power ~183W < 1500W consumption → floored at consumption
        result = _calculate_discharge_power(
            80.0,
            10,
            10.0,
            2.0,
            10000,
            net_consumption_kw=1.5,
            feedin_remaining_kwh=0.0,
        )
        assert result == 2250  # floored at consumption × 1.5 safety factor
        unconstrained = _calculate_discharge_power(
            80.0,
            10,
            10.0,
            2.0,
            10000,
            net_consumption_kw=1.5,
        )
        assert result < unconstrained

    def test_feedin_exactly_energy_no_cap(self) -> None:
        # feedin = energy to drain → no capping needed
        # 7 kWh to drain, 7 kWh feedin budget
        base = _calculate_discharge_power(80.0, 10, 10.0, 2.0, 10000)
        at_limit = _calculate_discharge_power(
            80.0, 10, 10.0, 2.0, 10000, feedin_remaining_kwh=7.0
        )
        assert at_limit == base

    def test_feedin_with_house_load_reaches_budget(self) -> None:
        # feedin=5, house_load=1kW, 4h → max drain = 5 + 4 = 9 kWh
        # energy to drain (80→10% of 10kWh) = 7 kWh < 9 → no capping
        base = _calculate_discharge_power(
            80.0,
            10,
            10.0,
            4.0,
            10000,
            net_consumption_kw=1.0,
        )
        with_feedin = _calculate_discharge_power(
            80.0,
            10,
            10.0,
            4.0,
            10000,
            net_consumption_kw=1.0,
            feedin_remaining_kwh=5.0,
        )
        assert with_feedin == base


class TestShouldSuspendDischarge:
    """Tests for _should_suspend_discharge."""

    def test_no_consumption_never_suspends(self) -> None:
        # No house load — forced discharge can't breach min SoC
        assert not _should_suspend_discharge(80.0, 30, 42.0, 2.0, 0.0)

    def test_high_consumption_suspends(self) -> None:
        # 60% SoC, min 30%, 42kWh battery → 12.6kWh above floor
        # 5kW consumption over 3h → 15kWh drain, exceeds buffer
        # hours_to_min = 12.6/5 = 2.52, window*1.1 = 3.3 → suspend
        assert _should_suspend_discharge(60.0, 30, 42.0, 3.0, 5.0)

    def test_low_consumption_does_not_suspend(self) -> None:
        # 80% SoC, min 30%, 42kWh → 21kWh buffer
        # 1kW consumption over 2h → 2kWh drain, well within buffer
        assert not _should_suspend_discharge(80.0, 30, 42.0, 2.0, 1.0)

    def test_soc_at_min_suspends(self) -> None:
        # Already at min SoC — should suspend regardless
        assert _should_suspend_discharge(30.0, 30, 42.0, 2.0, 1.0)

    def test_soc_below_min_suspends(self) -> None:
        assert _should_suspend_discharge(25.0, 30, 42.0, 2.0, 0.5)

    def test_exact_boundary_suspends(self) -> None:
        # energy = (60-30)/100 * 10 = 3kWh, consumption=1kW, remaining=3h
        # hours_to_min = 3.0, window * (1+0.1) = 3.3 → 3.0 <= 3.3 → suspend
        assert _should_suspend_discharge(60.0, 30, 10.0, 3.0, 1.0, headroom=0.10)

    def test_just_outside_boundary_does_not_suspend(self) -> None:
        # energy = 3kWh, consumption=1kW, remaining=2.5h
        # hours_to_min = 3.0, window * 1.1 = 2.75 → 3.0 > 2.75 → no suspend
        assert not _should_suspend_discharge(60.0, 30, 10.0, 2.5, 1.0, headroom=0.10)

    def test_zero_remaining_hours(self) -> None:
        assert not _should_suspend_discharge(80.0, 30, 42.0, 0.0, 5.0)

    def test_negative_consumption_never_suspends(self) -> None:
        # Negative consumption (solar surplus) — battery is charging
        assert not _should_suspend_discharge(50.0, 30, 42.0, 2.0, -3.0)


def _make_ws_hass(
    ws_mode: str = WS_MODE_AUTO,
    entity_mode: bool = False,
) -> MagicMock:
    """Create a mock hass suitable for _should_start_realtime_ws tests.

    Sets up FoxESSControlData with web credentials and the given ws_mode,
    so the function gets past the early-return guards.
    """
    hass = MagicMock()

    inv = MagicMock(spec=Inverter)
    inv.max_power_w = 10500

    dd = FoxESSControlData()
    dd.entries["entry1"] = FoxESSEntryData(inverter=inv)
    dd.config = build_config(
        {CONF_WS_MODE: ws_mode},
        inverter_max_power_w=inv.max_power_w,
    )
    # Override entity_mode if requested
    if entity_mode:
        object.__setattr__(dd.config, "entity_mode", True)
    hass.data = {DOMAIN: dd}

    # Mock config entry with web credentials
    mock_entry = MagicMock()
    mock_entry.data = {CONF_WEB_USERNAME: "user@example.com"}
    hass.config_entries.async_get_entry = MagicMock(return_value=mock_entry)

    return hass


class TestShouldStartRealtimeWs:
    """Tests for _should_start_realtime_ws WebSocket guard function.

    Verifies the function correctly blocks WS during the scheduled phase
    (service called before window opens, now < start) and allows it once
    the window actually starts.
    """

    def test_discharge_scheduled_phase_blocks_ws_auto(self) -> None:
        """WS must NOT connect during discharge_scheduled phase (auto mode).

        Scenario: user calls smart_discharge at 14:25 for a 14:28-14:35
        window. should_defer=False (not deferral), so discharging_started=True.
        But now < start, so the sensor shows 'discharge_scheduled'.
        WS should NOT connect until 14:28.
        """
        hass = _make_ws_hass(ws_mode=WS_MODE_AUTO)
        dd: FoxESSControlData = hass.data[DOMAIN]

        start = datetime.datetime(2026, 4, 22, 14, 28, 0)
        dd.smart_discharge_state = dict(
            discharging_started=True,
            start=start,
            end=datetime.datetime(2026, 4, 22, 14, 35, 0),
            min_soc=30,
            last_power_w=5000,
            max_power_w=10500,
        )

        # now=14:25, before window opens
        now = datetime.datetime(2026, 4, 22, 14, 25, 0)
        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is False

    def test_discharge_scheduled_phase_blocks_ws_smart_sessions(self) -> None:
        """WS must NOT connect during scheduled phase (smart_sessions)."""
        hass = _make_ws_hass(ws_mode=WS_MODE_SMART_SESSIONS)
        dd: FoxESSControlData = hass.data[DOMAIN]

        start = datetime.datetime(2026, 4, 22, 14, 28, 0)
        dd.smart_discharge_state = dict(
            discharging_started=True,
            start=start,
            end=datetime.datetime(2026, 4, 22, 14, 35, 0),
            min_soc=30,
            last_power_w=5000,
            max_power_w=10500,
        )

        now = datetime.datetime(2026, 4, 22, 14, 25, 0)
        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is False

    def test_discharge_window_started_allows_ws_auto(self) -> None:
        """WS SHOULD connect once window has started (auto, paced)."""
        hass = _make_ws_hass(ws_mode=WS_MODE_AUTO)
        dd: FoxESSControlData = hass.data[DOMAIN]

        start = datetime.datetime(2026, 4, 22, 14, 28, 0)
        dd.smart_discharge_state = dict(
            discharging_started=True,
            start=start,
            end=datetime.datetime(2026, 4, 22, 14, 35, 0),
            min_soc=30,
            last_power_w=5000,
            max_power_w=10500,
        )

        # now=14:28, exactly at window start
        now = datetime.datetime(2026, 4, 22, 14, 28, 0)
        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is True

    def test_discharge_window_started_allows_ws_smart_sessions(self) -> None:
        """WS SHOULD connect once window has started (smart_sessions)."""
        hass = _make_ws_hass(ws_mode=WS_MODE_SMART_SESSIONS)
        dd: FoxESSControlData = hass.data[DOMAIN]

        start = datetime.datetime(2026, 4, 22, 14, 28, 0)
        dd.smart_discharge_state = dict(
            discharging_started=True,
            start=start,
            end=datetime.datetime(2026, 4, 22, 14, 35, 0),
            min_soc=30,
            last_power_w=5000,
            max_power_w=10500,
        )

        now = datetime.datetime(2026, 4, 22, 14, 28, 0)
        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is True

    def test_deferred_discharge_blocks_ws(self) -> None:
        """WS must NOT connect for deferred sessions (discharging_started=False)."""
        hass = _make_ws_hass(ws_mode=WS_MODE_AUTO)
        dd: FoxESSControlData = hass.data[DOMAIN]

        dd.smart_discharge_state = dict(
            discharging_started=False,
            start=datetime.datetime(2026, 4, 22, 14, 28, 0),
            end=datetime.datetime(2026, 4, 22, 14, 35, 0),
            min_soc=30,
            last_power_w=5000,
            max_power_w=10500,
        )

        now = datetime.datetime(2026, 4, 22, 14, 25, 0)
        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is False

    def test_charge_scheduled_phase_blocks_ws_smart_sessions(self) -> None:
        """WS must NOT connect during charge scheduled phase (before window).

        Charge sessions can also be created before the window opens.
        The same now < start guard must apply.
        """
        hass = _make_ws_hass(ws_mode=WS_MODE_SMART_SESSIONS)
        dd: FoxESSControlData = hass.data[DOMAIN]

        start = datetime.datetime(2026, 4, 22, 2, 0, 0)
        dd.smart_charge_state = dict(
            charging_started=True,
            start=start,
            end=datetime.datetime(2026, 4, 22, 5, 0, 0),
            target_soc=100,
            last_power_w=5000,
            max_power_w=10500,
        )

        # now=1:55, before charge window opens at 2:00
        now = datetime.datetime(2026, 4, 22, 1, 55, 0)
        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is False

    def test_charge_window_started_allows_ws_smart_sessions(self) -> None:
        """WS SHOULD connect once charge window has started (smart_sessions)."""
        hass = _make_ws_hass(ws_mode=WS_MODE_SMART_SESSIONS)
        dd: FoxESSControlData = hass.data[DOMAIN]

        start = datetime.datetime(2026, 4, 22, 2, 0, 0)
        dd.smart_charge_state = dict(
            charging_started=True,
            start=start,
            end=datetime.datetime(2026, 4, 22, 5, 0, 0),
            target_soc=100,
            last_power_w=5000,
            max_power_w=10500,
        )

        # now=2:00, at window start
        now = datetime.datetime(2026, 4, 22, 2, 0, 0)
        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is True


class TestWsGateSelfUseLull:
    """Regression: WS must NOT stay alive while a discharge session is in a
    self-use lull (``last_power_w == 0``).

    Live evidence (2026-06-02, ``ws_mode=smart_sessions``, cloud mode):
    the system was in self-use (``betriebsmodus=SelfUse``) with no active
    forced discharge, yet the WebSocket kept delivering ~5s frames during
    confirmed idle (``data_freshness=ws age_seconds=0``, 60 frames over
    182s). The data-source badge oscillated ``ws → api → ws`` on the
    REST-poll cadence all day (278 transitions in ~12h) — consistent with
    the WS being torn down at each poll and immediately RE-STARTED because
    ``_should_start_realtime_ws`` returned True during idle.

    Root cause: the gate's "paced forced discharge" branch computes
    ``paced = not min_soc >= 100 and last_power_w < max_power_w``. When the
    listener parks the inverter in self-use during a session (the
    suspend path — ``_handle_suspend_resume`` — or the feed-in self-use
    path — both set ``last_power_w = 0`` while leaving
    ``discharging_started=True`` and the session window open until the
    end timer fires), ``last_power_w == 0`` still satisfies ``0 <
    max_power_w`` so ``paced`` is True and the gate keeps the WebSocket
    up.

    But ``last_power_w == 0`` means the inverter is NOT force-discharging
    at all — it is in self-use. There is no modulated discharge rate to
    monitor and no P-001 grid-import risk to track at sub-second
    resolution (P-001 only applies while a ForceDischarge override is
    active). D-008 scopes ``auto`` WS to *paced forced discharge*
    (``discharging_started=True`` AND ``last_power_w < max_power_w``); the
    intent is an actively-modulated discharge, not the
    ``last_power_w == 0`` self-use floor. Keeping a WS badge lit during
    self-use misleads the user about system state — a direct C-020
    violation.

    Fix: ``paced`` must require ``last_power_w > 0`` (genuine modulated
    forced discharge), not merely ``last_power_w < max_power_w``.

    These tests assert the observable gate contract; on current
    ``develop`` the ``last_power_w == 0`` cases return True and FAIL.
    """

    def _make_active_discharge(
        self,
        dd: "FoxESSControlData",
        *,
        last_power_w: int,
        min_soc: int = 30,
        max_power_w: int = 10500,
    ) -> datetime.datetime:
        """Seed an ACTIVE (window-open) discharge session and return ``now``.

        Window 14:28–15:35, ``now`` = 14:40 (inside the window), so the
        scheduled-phase guard does not apply — the only thing under test
        is whether ``last_power_w`` gates the WS correctly.
        """
        dd.smart_discharge_state = dict(
            discharging_started=True,
            start=datetime.datetime(2026, 4, 22, 14, 28, 0),
            end=datetime.datetime(2026, 4, 22, 15, 35, 0),
            min_soc=min_soc,
            last_power_w=last_power_w,
            max_power_w=max_power_w,
        )
        return datetime.datetime(2026, 4, 22, 14, 40, 0)

    def test_self_use_lull_blocks_ws_auto(self) -> None:
        """auto: WS must NOT be active when last_power_w == 0 (self-use)."""
        hass = _make_ws_hass(ws_mode=WS_MODE_AUTO)
        dd: FoxESSControlData = hass.data[DOMAIN]
        now = self._make_active_discharge(dd, last_power_w=0)

        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is False

    def test_self_use_lull_blocks_ws_smart_sessions(self) -> None:
        """smart_sessions: WS must NOT be active when last_power_w == 0.

        The active-discharge ("paced") branch runs for ALL ws_modes
        before the smart_sessions fall-through; a self-use lull must not
        re-arm WS via that branch on the poll cadence.
        """
        hass = _make_ws_hass(ws_mode=WS_MODE_SMART_SESSIONS)
        dd: FoxESSControlData = hass.data[DOMAIN]
        now = self._make_active_discharge(dd, last_power_w=0)

        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is False

    def test_paced_discharge_still_allows_ws_auto(self) -> None:
        """Inverse: genuine paced discharge (0 < last < max) keeps WS on."""
        hass = _make_ws_hass(ws_mode=WS_MODE_AUTO)
        dd: FoxESSControlData = hass.data[DOMAIN]
        now = self._make_active_discharge(dd, last_power_w=4000)

        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is True

    def test_full_power_discharge_blocks_ws_auto(self) -> None:
        """Boundary (unchanged): full-power discharge has import headroom,
        so auto mode does NOT need WS (last_power_w == max_power_w)."""
        hass = _make_ws_hass(ws_mode=WS_MODE_AUTO)
        dd: FoxESSControlData = hass.data[DOMAIN]
        now = self._make_active_discharge(dd, last_power_w=10500)

        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is False


class _FakeRunningWS:
    """Minimal stand-in for a *running* FoxESSRealtimeWS.

    ``is_active`` is True (a live listen task) and ``is_connected`` is
    False so ``_stop_realtime_ws`` skips the 30s linger branch (which
    needs live coordinator data) and goes straight to
    ``async_disconnect``.  Records whether teardown was requested so the
    test can assert the running connection was actually stopped.
    """

    def __init__(self) -> None:
        self.disconnected = False
        self.stop_requested = False

    @property
    def is_active(self) -> bool:
        return not self.disconnected

    @property
    def is_connected(self) -> bool:
        return False

    def request_stop(self) -> None:
        self.stop_requested = True

    async def async_disconnect(self) -> None:
        self.disconnected = True


class TestWsTornDownWhenGateFlipsFalse:
    """Regression: a *running* WS must be torn down once the start-gate
    flips to False — the reconcile path, not just session-end cancel.

    Live evidence (2026-06-02, ``ws_mode=smart_sessions``, cloud mode):
    the realtime WebSocket kept delivering ~5s frames for hours of
    confirmed idle (``betriebsmodus=SelfUse``, both laden/entladen
    binary sensors off, ``data_freshness=ws age_seconds=0``), and the
    data-source badge sawtoothed ``ws → api → ws`` on the ~5.5-min
    REST-poll cadence.

    Root cause (this fix, distinct from the sibling gate fix 1837f10):
    ``_should_start_realtime_ws`` correctly returns False during a
    discharge self-use lull / after a session has ended, but
    ``_maybe_start_realtime_ws`` is *start-only* — when the gate says
    False AND a WS is already running it returns early WITHOUT tearing
    the connection down.  Nothing reconciles a running WS down on a
    gate→False transition.  A WS started during genuine paced discharge
    therefore keeps streaming through every subsequent self-use lull
    (``last_power_w`` drops to 0 while the session window stays open
    until the end timer fires) — a C-020 leak: the UI shows a live WS
    badge while the system is effectively idle.

    The WS-aware listener wrappers (``_ws_aware_discharge_cb`` /
    ``_ws_aware_charge_cb``) and the ``always``-mode watchdog all call
    ``_maybe_start_realtime_ws`` on every tick, so making that function
    *reconcile* (start when the gate is True, stop when it is False)
    closes the leak at the single shared chokepoint.

    These tests drive the observable contract: with a running WS and a
    gate that returns False, ``_maybe_start_realtime_ws`` must leave the
    WS torn down.  On current ``develop`` the WS stays connected and the
    tests FAIL.
    """

    def _seed_self_use_lull(self, dd: "FoxESSControlData") -> datetime.datetime:
        """Open discharge session parked in self-use (last_power_w == 0).

        Window 14:28–15:35, ``now`` = 14:40 (inside the window).  The
        gate returns False for this state (sibling fix 1837f10), so a
        running WS must be reconciled down.
        """
        dd.smart_discharge_state = dict(
            discharging_started=True,
            start=datetime.datetime(2026, 4, 22, 14, 28, 0),
            end=datetime.datetime(2026, 4, 22, 15, 35, 0),
            min_soc=30,
            last_power_w=0,
            max_power_w=10500,
        )
        return datetime.datetime(2026, 4, 22, 14, 40, 0)

    @pytest.mark.asyncio
    async def test_running_ws_torn_down_during_self_use_lull(self) -> None:
        """smart_sessions: running WS is stopped when gate flips False."""
        hass = _make_ws_hass(ws_mode=WS_MODE_SMART_SESSIONS)
        dd: FoxESSControlData = hass.data[DOMAIN]
        now = self._seed_self_use_lull(dd)

        fake_ws = _FakeRunningWS()
        dd.realtime_ws = fake_ws  # type: ignore[assignment]

        # Sanity: the gate must agree the WS should be DOWN for this state.
        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is False
            await _maybe_start_realtime_ws(hass)

        assert fake_ws.disconnected, (
            "Running WS was not torn down when the start-gate returned False "
            "(self-use lull) — WS keeps streaming during effective idle "
            "(C-020 leak)."
        )
        assert dd.realtime_ws is None, (
            "dd.realtime_ws should be cleared after teardown so a stale "
            "reference does not linger."
        )

    @pytest.mark.asyncio
    async def test_running_ws_torn_down_after_session_ended(self) -> None:
        """No session at all (fully ended) + running WS → teardown.

        Mirrors the live observation: the last smart session had ended
        ~2h46m earlier (no smart_discharge_state, no smart_charge_state),
        yet a WS was still connected and streaming.
        """
        hass = _make_ws_hass(ws_mode=WS_MODE_SMART_SESSIONS)
        dd: FoxESSControlData = hass.data[DOMAIN]
        dd.smart_discharge_state = None
        dd.smart_charge_state = None

        fake_ws = _FakeRunningWS()
        dd.realtime_ws = fake_ws  # type: ignore[assignment]

        now = datetime.datetime(2026, 4, 22, 22, 47, 0)
        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is False
            await _maybe_start_realtime_ws(hass)

        assert fake_ws.disconnected, (
            "Running WS was not torn down after the session fully ended — "
            "WS stayed connected during idle (the live 2h46m leak)."
        )
        assert dd.realtime_ws is None

    @pytest.mark.asyncio
    async def test_active_paced_session_keeps_ws_up(self) -> None:
        """Inverse (must NOT regress): genuine paced discharge keeps WS up.

        With ``0 < last_power_w < max_power_w`` the gate returns True, so
        a running WS must be left alone — the reconcile must not be
        over-eager and tear down a connection that is still earning its
        keep.
        """
        hass = _make_ws_hass(ws_mode=WS_MODE_SMART_SESSIONS)
        dd: FoxESSControlData = hass.data[DOMAIN]
        dd.smart_discharge_state = dict(
            discharging_started=True,
            start=datetime.datetime(2026, 4, 22, 14, 28, 0),
            end=datetime.datetime(2026, 4, 22, 15, 35, 0),
            min_soc=30,
            last_power_w=4000,
            max_power_w=10500,
        )
        now = datetime.datetime(2026, 4, 22, 14, 40, 0)

        fake_ws = _FakeRunningWS()
        dd.realtime_ws = fake_ws  # type: ignore[assignment]

        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is True
            await _maybe_start_realtime_ws(hass)

        assert not fake_ws.disconnected, (
            "Reconcile tore down a WS that the gate still authorises "
            "(active paced discharge) — over-eager teardown."
        )
        assert dd.realtime_ws is not None


class TestWsGateClosesAtWindowEnd:
    """Regression (THIRD distinct WS idle leak): the WebSocket stays
    connected and streaming for HOURS after a smart CHARGE session ends
    in ``ws_mode=smart_sessions``.

    Live evidence (2026-06-02, deployed v1.0.21-beta.1 with both prior
    WS fixes 1837f10 + 5d09045 present):

      * A smart CHARGE session ran 11:00–13:59 (Melbourne).  After it
        ended at 13:59 the system was idle until a discharge session at
        17:50 — a ~3h50m idle gap.
      * Throughout the gap ``sensor.foxess_data_freshness`` flipped
        ``ws → api → ws`` 44 times (one per REST poll), i.e. WS frames
        kept arriving.  The WS streamed straight through the
        charge-session-end boundary with no teardown.
      * Fix 5d09045's reconcile-teardown debug line ("WS: gate now False
        with WS running — tearing down") appeared ZERO times in the gap —
        the reconcile branch never fired, because the gate returned
        *True* every time it was consulted during the idle gap.

    Root cause (distinct from both prior fixes): ``_should_start_realtime_ws``
    guards the *scheduled* phase (``now < start`` → block) but has NO
    symmetric ``now >= end`` guard.  A session whose window has ENDED
    but whose state has not yet been cleared (the end-of-window timer's
    teardown is async — it awaits override removal plus the 30s WS
    linger before ``cancel_smart_*`` clears the state) still satisfies
    ``charging_started``/``discharging_started`` and the paced-power
    test, so the gate returns True.  The WS-aware interval wrapper
    (``_ws_aware_charge_cb``) keeps ticking on its own HA timer until it
    is unsubscribed, and each tick re-arms (or refuses to reconcile
    down) the very WS that session-end teardown is concurrently trying
    to stop — producing the ``ws → api → ws`` sawtooth and leaving the
    WS streaming during effective idle.  C-020 (UI must reflect true
    state) and C-025 (session boundary cleanliness — no resource left
    streaming past the window end).

    These tests assert the observable gate/lifecycle contract:
    once ``now >= end`` the gate must return False for BOTH charge and
    discharge, and a running WS must be torn down (not re-armed) by the
    reconcile chokepoint.  On current ``develop`` the gate returns True
    past window end and the tests FAIL.
    """

    def _make_hass(self) -> tuple[MagicMock, "FoxESSControlData"]:
        hass = _make_ws_hass(ws_mode=WS_MODE_SMART_SESSIONS)
        dd: FoxESSControlData = hass.data[DOMAIN]
        return hass, dd

    def test_charge_state_lingering_past_window_end_blocks_ws(self) -> None:
        """Gate must return False once a charge window has ended.

        Models the live case: a charge session 11:00–13:59 whose state
        has not yet been cleared (async teardown in flight) while
        ``now`` has advanced past ``end``.
        """
        hass, dd = self._make_hass()
        dd.smart_charge_state = dict(
            charging_started=True,
            start=datetime.datetime(2026, 4, 22, 11, 0, 0),
            end=datetime.datetime(2026, 4, 22, 13, 59, 0),
            target_soc=100,
            last_power_w=0,
            max_power_w=10500,
        )
        # now well past the window end, before the state is cleared.
        now = datetime.datetime(2026, 4, 22, 15, 0, 0)
        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is False, (
                "Gate kept WS armed for a charge session whose window has "
                "already ended (now >= end) — C-020/C-025 idle leak."
            )

    def test_discharge_state_lingering_past_window_end_blocks_ws(self) -> None:
        """Gate must return False once a discharge window has ended,
        even with paced power still recorded in the lingering state."""
        hass, dd = self._make_hass()
        dd.smart_discharge_state = dict(
            discharging_started=True,
            start=datetime.datetime(2026, 4, 22, 17, 50, 0),
            end=datetime.datetime(2026, 4, 22, 18, 30, 0),
            min_soc=30,
            last_power_w=4000,
            max_power_w=10500,
        )
        now = datetime.datetime(2026, 4, 22, 20, 0, 0)
        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is False, (
                "Gate kept WS armed for a discharge session whose window "
                "has already ended (now >= end) — C-020/C-025 idle leak."
            )

    def test_charge_window_open_still_allows_ws(self) -> None:
        """Inverse (must NOT regress): an active charge session whose
        window is still open keeps WS up."""
        hass, dd = self._make_hass()
        dd.smart_charge_state = dict(
            charging_started=True,
            start=datetime.datetime(2026, 4, 22, 11, 0, 0),
            end=datetime.datetime(2026, 4, 22, 13, 59, 0),
            target_soc=100,
            last_power_w=5000,
            max_power_w=10500,
        )
        now = datetime.datetime(2026, 4, 22, 12, 30, 0)  # inside the window
        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is True, (
                "Gate wrongly blocked WS during an active (window-open) charge session."
            )

    def test_discharge_window_open_still_allows_ws(self) -> None:
        """Inverse (must NOT regress): paced discharge inside its window
        keeps WS up."""
        hass, dd = self._make_hass()
        dd.smart_discharge_state = dict(
            discharging_started=True,
            start=datetime.datetime(2026, 4, 22, 17, 50, 0),
            end=datetime.datetime(2026, 4, 22, 18, 30, 0),
            min_soc=30,
            last_power_w=4000,
            max_power_w=10500,
        )
        now = datetime.datetime(2026, 4, 22, 18, 0, 0)  # inside the window
        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is True, (
                "Gate wrongly blocked WS during an active (window-open) "
                "paced discharge session."
            )

    @pytest.mark.asyncio
    async def test_stale_tick_after_charge_window_end_tears_ws_down(self) -> None:
        """Lifecycle: a WS-aware interval tick firing AFTER the charge
        window ended (state not yet cleared) must tear the running WS
        DOWN, not keep re-arming it.

        This is the mechanism behind the live ``ws → api → ws`` sawtooth:
        the WS-aware charge interval keeps ticking on its own HA timer
        until ``cancel_smart_charge`` unsubscribes it (which only
        completes after the async override-removal + 30s WS linger).
        Between window-end and that clear, every tick routes through
        ``_maybe_start_realtime_ws``.  With the gate returning True past
        ``end`` the connection is held up / re-armed; the gate must
        instead return False so the reconcile chokepoint tears it down.
        """
        hass, dd = self._make_hass()
        dd.smart_charge_state = dict(
            charging_started=True,
            start=datetime.datetime(2026, 4, 22, 11, 0, 0),
            end=datetime.datetime(2026, 4, 22, 13, 59, 0),
            target_soc=100,
            last_power_w=0,
            max_power_w=10500,
        )

        fake_ws = _FakeRunningWS()
        dd.realtime_ws = fake_ws  # type: ignore[assignment]

        now = datetime.datetime(2026, 4, 22, 14, 0, 30)  # 90s past end
        with patch("custom_components.foxess_control.dt_util.now", return_value=now):
            assert _should_start_realtime_ws(hass) is False
            await _maybe_start_realtime_ws(hass)

        assert fake_ws.disconnected, (
            "A WS-aware interval tick after the charge window ended kept "
            "the WS connected (re-armed) instead of tearing it down — the "
            "live ws->api->ws idle sawtooth (C-020/C-025)."
        )
        assert dd.realtime_ws is None


class _SlowConnectWs:
    """A WebSocket whose connect stays in flight until ``release`` is set."""

    instances: list["_SlowConnectWs"] = []
    release: asyncio.Event

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.is_active = False
        self.is_connected = False
        type(self).instances.append(self)

    async def async_connect(self) -> None:
        await self.release.wait()
        self.is_active = self.is_connected = True

    def request_stop(self) -> None:
        pass

    _on_data: Any = None

    async def async_disconnect(self) -> None:
        self.is_active = self.is_connected = False


class TestRealtimeWsStartIsSerialised:
    """Two callers arriving together must not open two WebSockets.

    Only the last one was remembered, so the other was never stopped: the two
    fought over the cloud's stream during the session, and the orphan kept
    streaming after it, turning the data source back to ``ws``.
    """

    @staticmethod
    def _hass() -> MagicMock:
        _SlowConnectWs.instances = []
        _SlowConnectWs.release = asyncio.Event()
        hass = _make_ws_hass(ws_mode="always")
        dd: FoxESSControlData = hass.data[DOMAIN]
        dd.plant_id = "plant"
        dd.web_session = MagicMock()
        entry = hass.config_entries.async_get_entry.return_value
        entry.data = {CONF_WEB_USERNAME: "user", "web_password": "0" * 32}
        return hass

    @pytest.mark.asyncio
    async def test_concurrent_starts_open_one_connection(self) -> None:
        hass = self._hass()
        with patch("custom_components.foxess_control.FoxESSRealtimeWS", _SlowConnectWs):
            starts = [
                asyncio.create_task(_maybe_start_realtime_ws(hass)) for _ in range(2)
            ]
            await asyncio.sleep(0)  # both reach their first suspension
            _SlowConnectWs.release.set()
            await asyncio.gather(*starts)

        assert len(_SlowConnectWs.instances) == 1
        assert hass.data[DOMAIN].realtime_ws is _SlowConnectWs.instances[0]

    @pytest.mark.asyncio
    async def test_stop_during_a_start_leaves_nothing_connected(self) -> None:
        hass = self._hass()
        with patch("custom_components.foxess_control.FoxESSRealtimeWS", _SlowConnectWs):
            start = asyncio.create_task(_maybe_start_realtime_ws(hass))
            await asyncio.sleep(0)
            stop = asyncio.create_task(_stop_realtime_ws(hass))
            await asyncio.sleep(0)
            _SlowConnectWs.release.set()
            # The stop lingers for one last frame; none will come here.
            with patch("custom_components.foxess_control._WS_LINGER_TIMEOUT", 0):
                await asyncio.gather(start, stop)

        assert hass.data[DOMAIN].realtime_ws is None
        assert not any(ws.is_connected for ws in _SlowConnectWs.instances)
