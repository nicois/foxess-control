"""Tests for suggesting foxess_modbus entities for a given inverter."""

from __future__ import annotations

from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from custom_components.foxess_control.const import (
    CONF_CHARGE_POWER_ENTITY,
    CONF_DEVICE_SERIAL,
    CONF_MIN_SOC_ON_GRID,
    CONF_SOC_ENTITY,
    CONF_WORK_MODE_ENTITY,
)

from .test_config_flow import _make_options_flow


async def _mapping_form(
    inverters: list[dict[str, Any]],
    *,
    data: dict[str, Any] | None = None,
    options: dict[str, object] | None = None,
    separate_entries: bool = False,
) -> dict[str, Any]:
    """Open the options mapping form for foxess_modbus inverters.

    foxess_modbus can hold several inverters in one config entry, and its
    devices carry no serial number: the friendly name is part of the device
    identifier.
    """
    flow: Any = _make_options_flow(options or {}, has_modbus=True)
    flow._config_entry.data = MappingProxyType(
        {CONF_DEVICE_SERIAL: "KH10SERIAL"} if data is None else data
    )
    flow.async_show_form = MagicMock(return_value={"type": "form"})
    flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})

    entries: dict[str, list[SimpleNamespace]] = {}
    devices: dict[str, SimpleNamespace] = {}
    for index, inverter in enumerate(inverters):
        name: str = inverter["name"]
        prefix: str = inverter["prefix"]
        entry_id = f"modbus-{index}" if separate_entries else "modbus"
        device_id = f"device-{index}"
        devices[device_id] = SimpleNamespace(
            id=device_id,
            serial_number=inverter.get("serial_number"),
            name=f"FoxESS - Modbus ({name})",
            name_by_user=inverter.get("name_by_user"),
            identifiers={("foxess_modbus", "KH", "TCP", name)},
        )
        entities = entries.setdefault(entry_id, [])
        for original_name, domain, suffix in (
            ("Work Mode", "select", "work_mode"),
            ("Force Charge Power", "number", "force_charge_power"),
            ("Battery SoC", "sensor", "battery_soc"),
            ("Inverter Temperature", "sensor", "inverter_temperature"),
        ):
            if suffix in inverter.get("missing", ()):
                continue
            entity_id = f"{domain}.{prefix}_{suffix}"
            if suffix == "work_mode" and "work_mode_entity" in inverter:
                entity_id = inverter["work_mode_entity"]
            entities.append(
                SimpleNamespace(
                    original_name=original_name,
                    entity_id=entity_id,
                    unique_id=f"foxess_modbus_{prefix}_{suffix}",
                    device_id=None if inverter.get("no_device") else device_id,
                )
            )

    hass = MagicMock()
    # foxess_modbus is installed even when it has no entities registered yet.
    if not entries:
        entries["modbus"] = []
    hass.config_entries.async_entries.side_effect = lambda domain: (
        [SimpleNamespace(entry_id=entry_id) for entry_id in entries]
        if domain == "foxess_modbus"
        else []
    )
    flow.hass = hass
    devices_registry = MagicMock()
    devices_registry.async_get.side_effect = devices.get

    with (
        patch(
            "custom_components.foxess_control.smart_battery.config_flow_base.er.async_get",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.foxess_control.smart_battery.config_flow_base.er.async_entries_for_config_entry",
            side_effect=lambda _registry, entry_id: entries[entry_id],
        ),
        patch(
            "homeassistant.helpers.device_registry.async_get",
            return_value=devices_registry,
        ),
    ):
        await flow.async_step_init({CONF_MIN_SOC_ON_GRID: 25})

    flow.async_create_entry.assert_not_called()
    flow.async_show_form.assert_called_once()
    assert flow.async_show_form.call_args.kwargs["step_id"] == "modbus"
    schema = flow.async_show_form.call_args.kwargs["data_schema"]
    return {
        str(key): key.description["suggested_value"]
        for key in schema.schema
        if key.description and key.description.get("suggested_value")
    }


def _suggestions(prefix: str) -> dict[str, str]:
    return {
        CONF_WORK_MODE_ENTITY: f"select.{prefix}_work_mode",
        CONF_CHARGE_POWER_ENTITY: f"number.{prefix}_force_charge_power",
        CONF_SOC_ENTITY: f"sensor.{prefix}_battery_soc",
    }


OTHER = {"name": "Other site", "prefix": "other"}
HOME = {"name": "Home", "prefix": "home"}


@pytest.mark.parametrize("separate_entries", [False, True])
@pytest.mark.asyncio
async def test_serial_match_suggests_only_matching_inverter(
    separate_entries: bool,
) -> None:
    ours = {
        "name": "kh10serial",
        "prefix": "kh10serial",
        "missing": ("force_charge_power",),
    }
    result = await _mapping_form([OTHER, ours], separate_entries=separate_entries)
    # The other inverter's charge power must not fill a missing mapping.
    assert result == {
        CONF_WORK_MODE_ENTITY: "select.kh10serial_work_mode",
        CONF_SOC_ENTITY: "sensor.kh10serial_battery_soc",
    }


@pytest.mark.asyncio
async def test_serial_match_includes_entities_of_renamed_device() -> None:
    ours = {
        "name": "KH10SERIAL",
        "prefix": "home",
        "work_mode_entity": "select.renamed_work_mode",
    }
    result = await _mapping_form([OTHER, ours])
    expected = _suggestions("home")
    expected[CONF_WORK_MODE_ENTITY] = "select.renamed_work_mode"
    assert result == expected


@pytest.mark.asyncio
async def test_serial_match_on_user_names() -> None:
    by_device = {"name": "Home", "prefix": "home", "name_by_user": "KH10SERIAL"}
    assert await _mapping_form([OTHER, by_device]) == _suggestions("home")

    by_entity = {
        "name": "Home",
        "prefix": "home",
        "no_device": True,
        "work_mode_entity": "select.kh10serial_work_mode",
    }
    assert await _mapping_form([OTHER, by_entity]) == {
        CONF_WORK_MODE_ENTITY: "select.kh10serial_work_mode"
    }


@pytest.mark.asyncio
async def test_recorded_device_serial_is_authoritative() -> None:
    mismatched = {
        "name": "KH10SERIAL",
        "prefix": "other",
        "serial_number": "H3PRO999",
    }
    ours = {"name": "Home", "prefix": "home", "serial_number": "kh10serial"}
    assert await _mapping_form([mismatched, ours]) == _suggestions("home")


@pytest.mark.parametrize("data", [{CONF_DEVICE_SERIAL: "KH10SERIAL"}, {}])
@pytest.mark.asyncio
async def test_no_match_with_single_inverter_suggests_its_entities(
    data: dict[str, Any],
) -> None:
    assert await _mapping_form([HOME], data=data) == _suggestions("home")


@pytest.mark.parametrize("separate_entries", [False, True])
@pytest.mark.parametrize("data", [{CONF_DEVICE_SERIAL: "KH10SERIAL"}, {}])
@pytest.mark.asyncio
async def test_no_match_with_several_inverters_leaves_fields_empty(
    separate_entries: bool, data: dict[str, Any]
) -> None:
    assert (
        await _mapping_form([OTHER, HOME], data=data, separate_entries=separate_entries)
        == {}
    )


@pytest.mark.asyncio
async def test_no_entities_still_shows_mapping_form() -> None:
    assert await _mapping_form([]) == {}


@pytest.mark.asyncio
async def test_several_inverters_keep_saved_mapping() -> None:
    result = await _mapping_form(
        [OTHER, HOME], options={CONF_WORK_MODE_ENTITY: "select.saved_work_mode"}
    )
    assert result == {CONF_WORK_MODE_ENTITY: "select.saved_work_mode"}
