"""Cloud schedule groups <-> foxess-local's 8-slot table."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.foxess_control.foxess.local_schedule import (
    ScheduleMappingError,
    groups_from_gateway,
    groups_to_gateway,
)


def _slot(index: int, **over: Any) -> dict[str, Any]:
    """A gateway group: disabled unless *over* gives it a window."""
    return {
        "index": index,
        "enabled": "start" in over,
        "start": "00:00",
        "end": "00:00",
        "work_mode": "self-use",
        "max_soc_pct": 100,
        "min_soc_on_grid_pct": 10,
        "fd_soc_pct": 10,
        "fd_pwr_w": 0,
        **over,
    }


def _held(*groups: dict[str, Any]) -> dict[str, Any]:
    by_slot = {g["index"]: g for g in groups}
    return {
        "enabled": True,
        "groups": [by_slot.get(i) or _slot(i) for i in range(1, 9)],
        "revision": "r1",
    }


def _cloud(start: str, end: str, mode: str, **over: Any) -> dict[str, Any]:
    return {
        "enable": 1,
        "startHour": int(start[:2]),
        "startMinute": int(start[3:]),
        "endHour": int(end[:2]),
        "endMinute": int(end[3:]),
        "workMode": mode,
        "minSocOnGrid": 15,
        "fdSoc": 20,
        "fdPwr": 3000,
        **over,
    }


# Every field the gateway serves, in a slot that is not the first free one.
OWNER = _slot(
    4,
    start="01:00",
    end="05:29",
    work_mode="force-charge",
    max_soc_pct=90,
    min_soc_on_grid_pct=5,
    fd_soc_pct=95,
    fd_pwr_w=0,
    import_limit_w=4000,
    export_limit_w=100000,
    after_cutoff="standby",
    pv=False,
)


class TestRead:
    def test_a_group_becomes_a_cloud_group(self) -> None:
        assert groups_from_gateway(_held(OWNER)) == [
            {
                "enable": 1,
                "startHour": 1,
                "startMinute": 0,
                "endHour": 5,
                "endMinute": 29,
                "workMode": "ForceCharge",
                "maxSoc": 90,
                "minSocOnGrid": 5,
                "fdSoc": 95,
                "fdPwr": 0,
            }
        ]

    def test_an_unmodelled_mode_stays_visible_as_unmanaged(self) -> None:
        """C-018 can only refuse a mode it can see."""
        from custom_components.foxess_control.foxess_adapter import (
            _check_schedule_safe,
        )

        group = _slot(1, start="10:00", end="11:00", work_mode="vpp-discharge")
        with pytest.raises(Exception, match="vpp-discharge"):
            _check_schedule_safe(groups_from_gateway(_held(group)))


class TestRoundTrip:
    @pytest.mark.parametrize("end", ["05:29", "23:58", "23:59"])
    def test_an_unchanged_table_is_sent_back_as_it_was_read(self, end: str) -> None:
        held = _held(
            {**OWNER, "end": end}, _slot(8, start="00:00", end="23:59", default=True)
        )
        assert groups_to_gateway(groups_from_gateway(held), held) == held["groups"]

    def test_adding_and_removing_a_group_leaves_the_owners_alone(self) -> None:
        held = _held(OWNER)
        ours = _cloud("17:00", "19:00", "ForceDischarge")
        table = groups_to_gateway([*groups_from_gateway(held), ours], held)
        assert table[3] == OWNER
        assert [g["index"] for g in table] == list(range(1, 9))
        assert [g["enabled"] for g in table].count(True) == 2

        after = {**held, "groups": table}
        owner_only = [
            g for g in groups_from_gateway(after) if g["workMode"] == "ForceCharge"
        ]
        assert groups_to_gateway(owner_only, after) == held["groups"]

    def test_a_power_change_keeps_the_slot_and_its_other_fields(self) -> None:
        held = _held(OWNER)
        (group,) = groups_from_gateway(held)
        table = groups_to_gateway([{**group, "fdPwr": 2500}], held)
        assert table[3] == {**OWNER, "fd_pwr_w": 2500}

    def test_a_missing_max_soc_keeps_the_held_one(self) -> None:
        """The cloud merge drops ``maxSoc``; the owner's ceiling must survive."""
        held = _held(OWNER)
        (group,) = groups_from_gateway(held)
        del group["maxSoc"]
        assert groups_to_gateway([group], held)[3] == OWNER


class TestNewGroup:
    def test_states_the_fields_the_slot_would_otherwise_keep(self) -> None:
        ours = _cloud("17:00", "19:00", "ForceDischarge")
        group = groups_to_gateway([ours], _held())[0]
        assert group == {
            "index": 1,
            "enabled": True,
            "start": "17:00",
            "end": "19:00",
            "work_mode": "force-discharge",
            "max_soc_pct": 100,
            "min_soc_on_grid_pct": 15,
            "fd_soc_pct": 20,
            "fd_pwr_w": 3000,
            "import_limit_w": 100000,
            "export_limit_w": 100000,
            "after_cutoff": "self-use",
            "pv": True,
        }

    @pytest.mark.parametrize("mode", ["SelfUse", "Feedin", "Backup"])
    def test_force_only_fields_are_left_out_of_other_modes(self, mode: str) -> None:
        group = groups_to_gateway([_cloud("17:00", "19:00", mode)], _held())[0]
        assert "after_cutoff" not in group
        assert "pv" not in group

    def test_takes_a_slot_before_the_window_it_lies_inside(self) -> None:
        """The lowest-numbered window holding the time is the one that runs."""
        all_day = _slot(3, start="00:00", end="23:59")
        held = _held(_slot(1, start="02:00", end="03:00"), all_day)
        ours = _cloud("17:00", "19:00", "ForceDischarge")
        table = groups_to_gateway([*groups_from_gateway(held), ours], held)
        assert table[1]["work_mode"] == "force-discharge"
        assert table[2] == all_day

    def test_no_slot_before_the_containing_window(self) -> None:
        held = _held(_slot(1, start="00:00", end="23:59"))
        ours = _cloud("17:00", "19:00", "ForceDischarge")
        with pytest.raises(ScheduleMappingError, match="no free"):
            groups_to_gateway([*groups_from_gateway(held), ours], held)

    def test_touching_windows_do_not_share_a_minute(self) -> None:
        before = _slot(1, start="12:00", end="12:30", work_mode="force-charge")
        after = _slot(2, start="13:00", end="14:00", work_mode="force-charge")
        held = _held(before, after)
        ours = _cloud("12:30", "13:00", "ForceDischarge")
        table = groups_to_gateway([*groups_from_gateway(held), ours], held)
        assert (table[2]["start"], table[2]["end"]) == ("12:31", "12:59")
        assert table[:2] == [before, after]

    def test_a_window_with_nothing_left_is_refused(self) -> None:
        after = _slot(1, start="12:31", end="14:00", work_mode="force-charge")
        held = _held(after)
        ours = _cloud("12:30", "12:31", "ForceDischarge")
        with pytest.raises(ScheduleMappingError, match="too short"):
            groups_to_gateway([*groups_from_gateway(held), ours], held)

    def test_disabled_cloud_groups_are_dropped(self) -> None:
        ours = _cloud("17:00", "19:00", "ForceDischarge", enable=0)
        assert groups_to_gateway([ours], _held()) == _held()["groups"]
