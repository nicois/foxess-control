"""Tests for clearing entity mappings in the options form."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
import voluptuous as vol

from custom_components.foxess_control.const import (
    CONF_CHARGE_POWER_ENTITY,
    CONF_INVERTER_POWER,
    CONF_MIN_SOC_ON_GRID,
    CONF_SOC_ENTITY,
    CONF_WORK_MODE_ENTITY,
)
from custom_components.foxess_control.smart_battery.config_flow_base import (
    entity_mapping_schema,
)

from .test_config_flow import _make_options_flow


@pytest.mark.parametrize(
    "key",
    [CONF_WORK_MODE_ENTITY, CONF_CHARGE_POWER_ENTITY, CONF_SOC_ENTITY],
)
@pytest.mark.parametrize("blank", ["", None, "   "])
@pytest.mark.asyncio
async def test_modbus_step_accepts_and_drops_blank_entities(
    key: str, blank: Any
) -> None:
    flow: Any = _make_options_flow({}, has_modbus=True)
    flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})
    flow._init_data = {CONF_MIN_SOC_ON_GRID: 20}
    other = CONF_SOC_ENTITY if key != CONF_SOC_ENTITY else CONF_WORK_MODE_ENTITY
    other_value = (
        "sensor.foxess_soc" if other == CONF_SOC_ENTITY else "select.foxess_wm"
    )

    validated = entity_mapping_schema(None, {})({key: blank, other: other_value})
    await flow.async_step_modbus(validated)

    saved = flow.async_create_entry.call_args.kwargs["data"]
    assert key not in saved
    assert saved[other] == other_value
    assert saved[CONF_MIN_SOC_ON_GRID] == 20
    assert CONF_INVERTER_POWER in saved


@pytest.mark.parametrize("blank", ["", None])
@pytest.mark.asyncio
async def test_modbus_step_drops_unvalidated_blank_entities(blank: Any) -> None:
    flow: Any = _make_options_flow({}, has_modbus=True)
    flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})
    await flow.async_step_modbus(
        {CONF_WORK_MODE_ENTITY: blank, CONF_SOC_ENTITY: "sensor.foxess_soc"}
    )
    flow.async_create_entry.assert_called_once_with(
        data={CONF_SOC_ENTITY: "sensor.foxess_soc"}
    )


def test_entity_mapping_schema_still_rejects_invalid_entity() -> None:
    with pytest.raises(vol.Invalid):
        entity_mapping_schema(None, {})({CONF_WORK_MODE_ENTITY: "not a valid entity"})


@pytest.mark.parametrize("blank", ["", "   "])
def test_entity_mapping_schema_ignores_blank_saved_value(blank: str) -> None:
    entry = MagicMock()
    entry.options = {CONF_WORK_MODE_ENTITY: blank}
    schema = entity_mapping_schema(entry, {})
    suggested = {
        str(key): (key.description or {}).get("suggested_value")
        for key in schema.schema
    }
    assert suggested[CONF_WORK_MODE_ENTITY] is None
