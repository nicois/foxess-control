"""Sensors for FoxESS Control inverter override status."""

from __future__ import annotations

import collections
import datetime
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util  # noqa: F401 — test patching target

from ._helpers import _dd
from .cloud_region import cloud_base_url
from .const import CONF_DEVICE_SERIAL, CONF_WEB_USERNAME, DOMAIN
from .coordinator import FoxESSDataCoordinator
from .foxess.inverter import REPORTED_WORK_MODES
from .smart_battery.logging import SessionContextFilter
from .smart_battery.sensor_base import (
    BatteryForecastSensor as _BatteryForecastSensor,
)
from .smart_battery.sensor_base import (
    ChargePowerSensor as _ChargePowerSensor,
)
from .smart_battery.sensor_base import (
    ChargeRemainingSensor as _ChargeRemainingSensor,
)
from .smart_battery.sensor_base import (
    ChargeSlackSensor as _ChargeSlackSensor,
)
from .smart_battery.sensor_base import (
    ChargeWindowSensor as _ChargeWindowSensor,
)
from .smart_battery.sensor_base import (
    DischargePowerSensor as _DischargePowerSensor,
)
from .smart_battery.sensor_base import (
    DischargeRemainingSensor as _DischargeRemainingSensor,
)
from .smart_battery.sensor_base import (
    DischargeWindowSensor as _DischargeWindowSensor,
)
from .smart_battery.sensor_base import (
    OverrideStatusSensor as _OverrideStatusSensor,
)
from .smart_battery.sensor_base import (
    SmartDischargeExportLimitSensor as _SmartDischargeExportLimitSensor,
)
from .smart_battery.sensor_base import (
    SmartOperationsOverviewSensor as _SmartOperationsOverviewSensor,
)
from .smart_battery.sensor_base import (
    get_coordinator_value,
    get_soc_value,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

PARALLEL_UPDATES = 0
SCAN_INTERVAL = datetime.timedelta(seconds=30)

# If this input_boolean exists and is "on", the integration captures log
# messages into a sensor entity queryable via the HA REST API.
DEBUG_LOG_ENTITY = "input_boolean.foxess_control_debug_log"
_DEBUG_LOG_BUFFER_SIZE = 75


def _device_info(entry: ConfigEntry, *, model: str | None = None) -> DeviceInfo:
    """Build DeviceInfo so all sensors are grouped under one device."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="FoxESS",
        manufacturer="FoxESS",
        model=model,
        serial_number=entry.data.get(CONF_DEVICE_SERIAL),
        configuration_url=cloud_base_url(entry.data),
    )


# ---------------------------------------------------------------------------
# FoxESS-specific thin subclasses — bind DOMAIN + _device_info
# ---------------------------------------------------------------------------


class InverterOverrideStatusSensor(_OverrideStatusSensor):
    """FoxESS override status sensor."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, DOMAIN, _device_info(entry))


class SmartOperationsOverviewSensor(_SmartOperationsOverviewSensor):
    """FoxESS smart operations overview sensor."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, DOMAIN, _device_info(entry))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = super().extra_state_attributes
        from .domain_data import FoxESSControlData

        dd = self.hass.data.get(DOMAIN)
        if isinstance(dd, FoxESSControlData):
            if dd.upcoming_conflicts:
                attrs["upcoming_conflicts"] = dd.upcoming_conflicts
            if dd.replay_pending is not None:
                attrs["replay_pending"] = True
                attrs["replay_type"] = dd.replay_pending.get("type")
                attrs["replay_attempts"] = dd.replay_attempts
        return attrs


class ChargePowerSensor(_ChargePowerSensor):
    """FoxESS charge power sensor."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, DOMAIN, _device_info(entry))


class ChargeWindowSensor(_ChargeWindowSensor):
    """FoxESS charge window sensor."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, DOMAIN, _device_info(entry))


class ChargeRemainingSensor(_ChargeRemainingSensor):
    """FoxESS charge remaining sensor."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, DOMAIN, _device_info(entry))


class ChargeSlackSensor(_ChargeSlackSensor):
    """FoxESS charge reachability-slack sensor (minutes of margin)."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, DOMAIN, _device_info(entry))


class DischargePowerSensor(_DischargePowerSensor):
    """FoxESS discharge power sensor."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, DOMAIN, _device_info(entry))


class DischargeWindowSensor(_DischargeWindowSensor):
    """FoxESS discharge window sensor."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, DOMAIN, _device_info(entry))


class DischargeRemainingSensor(_DischargeRemainingSensor):
    """FoxESS discharge remaining sensor."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, DOMAIN, _device_info(entry))


class BatteryForecastSensor(_BatteryForecastSensor):
    """FoxESS battery forecast sensor."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, DOMAIN, _device_info(entry))


class SmartDischargeExportLimitSensor(_SmartDischargeExportLimitSensor):
    """FoxESS smart discharge export-limit sensor."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, DOMAIN, _device_info(entry))


# ---------------------------------------------------------------------------
# Re-export helpers used by tests
# ---------------------------------------------------------------------------


def _get_soc_value(hass: Any) -> float | None:
    """Read the current SoC from the coordinator."""
    return get_soc_value(hass, DOMAIN)


def _get_coordinator_value(hass: HomeAssistant, key: str) -> float | None:
    """Read a numeric value from the first available coordinator."""
    return get_coordinator_value(hass, DOMAIN, key)


# ---------------------------------------------------------------------------
# Platform setup
# ---------------------------------------------------------------------------


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up FoxESS Control sensors."""
    entities: list[SensorEntity] = [
        InverterOverrideStatusSensor(hass, entry),
        SmartOperationsOverviewSensor(hass, entry),
        ChargePowerSensor(hass, entry),
        ChargeWindowSensor(hass, entry),
        ChargeRemainingSensor(hass, entry),
        ChargeSlackSensor(hass, entry),
        DischargePowerSensor(hass, entry),
        DischargeWindowSensor(hass, entry),
        DischargeRemainingSensor(hass, entry),
        BatteryForecastSensor(hass, entry),
        SmartDischargeExportLimitSensor(hass, entry),
    ]

    entry_data = entry.runtime_data
    coordinator: FoxESSDataCoordinator | None = (
        entry_data.coordinator if entry_data else None
    )
    if coordinator is not None:
        inverter = entry_data.inverter
        model: str | None = inverter.device_type if inverter else None
        entities.extend(
            FoxESSPolledSensor(coordinator, entry, desc, model=model)
            for desc in POLLED_SENSOR_DESCRIPTIONS
        )
        entities.append(FoxESSWorkModeSensor(coordinator, entry))
        entities.append(FoxESSDataFreshnessSensor(coordinator, entry))

    # Opt-in debug log capture
    result = setup_debug_log(hass, entry)
    if result is not None:
        sensors, handlers = result
        entities.extend(sensors)
        _dd(hass).debug_log_handlers.extend(handlers)

    async_add_entities(entities)


# ---------------------------------------------------------------------------
# Coordinator-backed sensors — polled from the FoxESS Cloud API
# ---------------------------------------------------------------------------


class _PolledSensorDescription:
    """Descriptor for a coordinator-backed sensor."""

    __slots__ = (
        "variable",
        "name",
        "unique_id_suffix",
        "device_class",
        "unit",
        "state_class",
        "icon",
        "entity_category",
        "enabled_default",
        "display_precision",
    )

    def __init__(
        self,
        variable: str,
        name: str,
        unique_id_suffix: str,
        device_class: SensorDeviceClass | None,
        unit: str,
        state_class: SensorStateClass,
        icon: str,
        *,
        entity_category: EntityCategory | None = None,
        enabled_default: bool = True,
        display_precision: int | None = None,
    ) -> None:
        self.variable = variable
        self.name = name
        self.unique_id_suffix = unique_id_suffix
        self.device_class = device_class
        self.unit = unit
        self.state_class = state_class
        self.icon = icon
        self.entity_category = entity_category
        self.enabled_default = enabled_default
        self.display_precision = display_precision


POLLED_SENSOR_DESCRIPTIONS: list[_PolledSensorDescription] = [
    _PolledSensorDescription(
        "SoC",
        "Battery SoC",
        "battery_soc",
        SensorDeviceClass.BATTERY,
        "%",
        SensorStateClass.MEASUREMENT,
        "mdi:battery",
        display_precision=0,
    ),
    _PolledSensorDescription(
        "batChargePower",
        "Charge Rate",
        "bat_charge_power",
        SensorDeviceClass.POWER,
        "kW",
        SensorStateClass.MEASUREMENT,
        "mdi:battery-charging",
        display_precision=2,
    ),
    _PolledSensorDescription(
        "batDischargePower",
        "Discharge Rate",
        "bat_discharge_power",
        SensorDeviceClass.POWER,
        "kW",
        SensorStateClass.MEASUREMENT,
        "mdi:battery-arrow-down",
        display_precision=2,
    ),
    _PolledSensorDescription(
        "loadsPower",
        "House Load",
        "loads_power",
        SensorDeviceClass.POWER,
        "kW",
        SensorStateClass.MEASUREMENT,
        "mdi:home-lightning-bolt",
        display_precision=2,
    ),
    _PolledSensorDescription(
        "pvPower",
        "Solar Power",
        "pv_power",
        SensorDeviceClass.POWER,
        "kW",
        SensorStateClass.MEASUREMENT,
        "mdi:solar-power",
        display_precision=2,
    ),
    _PolledSensorDescription(
        "batTemperature",
        "Battery Temperature",
        "bat_temperature",
        SensorDeviceClass.TEMPERATURE,
        "°C",
        SensorStateClass.MEASUREMENT,
        "mdi:thermometer",
        entity_category=EntityCategory.DIAGNOSTIC,
        display_precision=1,
    ),
    _PolledSensorDescription(
        "bmsBatteryTemperature",
        "BMS Battery Temperature",
        "bms_battery_temperature",
        SensorDeviceClass.TEMPERATURE,
        "°C",
        SensorStateClass.MEASUREMENT,
        "mdi:thermometer-low",
        display_precision=1,
    ),
    _PolledSensorDescription(
        "gridConsumptionPower",
        "Grid Consumption",
        "grid_consumption",
        SensorDeviceClass.POWER,
        "kW",
        SensorStateClass.MEASUREMENT,
        "mdi:transmission-tower-import",
        display_precision=2,
    ),
    _PolledSensorDescription(
        "feedinPower",
        "Grid Feed-in",
        "feedin_power",
        SensorDeviceClass.POWER,
        "kW",
        SensorStateClass.MEASUREMENT,
        "mdi:transmission-tower-export",
        display_precision=2,
    ),
    # `generationPower` is the inverter's AC *output* power — PV plus
    # battery discharge, minus grid import.  Deliberately NOT a solar name
    # or icon: users wired the old "Generation"/solar-icon sensors into the
    # HA Energy dashboard as their solar source and double-counted the
    # battery.  For solar use `pvPower` / `PVEnergyTotal`.
    _PolledSensorDescription(
        "generationPower",
        "Inverter Output",
        "generation_power",
        SensorDeviceClass.POWER,
        "kW",
        SensorStateClass.MEASUREMENT,
        "mdi:flash",
        display_precision=2,
    ),
    _PolledSensorDescription(
        "batVolt",
        "Battery Voltage",
        "bat_volt",
        SensorDeviceClass.VOLTAGE,
        "V",
        SensorStateClass.MEASUREMENT,
        "mdi:flash-triangle",
        entity_category=EntityCategory.DIAGNOSTIC,
        enabled_default=False,
        display_precision=1,
    ),
    _PolledSensorDescription(
        "batCurrent",
        "Battery Current",
        "bat_current",
        SensorDeviceClass.CURRENT,
        "A",
        SensorStateClass.MEASUREMENT,
        "mdi:current-dc",
        entity_category=EntityCategory.DIAGNOSTIC,
        enabled_default=False,
        display_precision=1,
    ),
    _PolledSensorDescription(
        "pv1Power",
        "PV1 Power",
        "pv1_power",
        SensorDeviceClass.POWER,
        "kW",
        SensorStateClass.MEASUREMENT,
        "mdi:solar-panel",
        entity_category=EntityCategory.DIAGNOSTIC,
        enabled_default=False,
        display_precision=2,
    ),
    _PolledSensorDescription(
        "pv2Power",
        "PV2 Power",
        "pv2_power",
        SensorDeviceClass.POWER,
        "kW",
        SensorStateClass.MEASUREMENT,
        "mdi:solar-panel",
        entity_category=EntityCategory.DIAGNOSTIC,
        enabled_default=False,
        display_precision=2,
    ),
    # Third and fourth MPPT strings (issue #15). Models with only two
    # strings omit these variables, so the entities read unavailable.
    _PolledSensorDescription(
        "pv3Power",
        "PV3 Power",
        "pv3_power",
        SensorDeviceClass.POWER,
        "kW",
        SensorStateClass.MEASUREMENT,
        "mdi:solar-panel",
        entity_category=EntityCategory.DIAGNOSTIC,
        enabled_default=False,
        display_precision=2,
    ),
    _PolledSensorDescription(
        "pv4Power",
        "PV4 Power",
        "pv4_power",
        SensorDeviceClass.POWER,
        "kW",
        SensorStateClass.MEASUREMENT,
        "mdi:solar-panel",
        entity_category=EntityCategory.DIAGNOSTIC,
        enabled_default=False,
        display_precision=2,
    ),
    _PolledSensorDescription(
        "ambientTemperation",
        "Ambient Temperature",
        "ambient_temp",
        SensorDeviceClass.TEMPERATURE,
        "°C",
        SensorStateClass.MEASUREMENT,
        "mdi:thermometer",
        entity_category=EntityCategory.DIAGNOSTIC,
        enabled_default=False,
        display_precision=1,
    ),
    _PolledSensorDescription(
        "invTemperation",
        "Inverter Temperature",
        "inverter_temp",
        SensorDeviceClass.TEMPERATURE,
        "°C",
        SensorStateClass.MEASUREMENT,
        "mdi:thermometer-alert",
        entity_category=EntityCategory.DIAGNOSTIC,
        enabled_default=False,
        display_precision=1,
    ),
    # Cumulative energy counters (lifetime kWh)
    _PolledSensorDescription(
        "feedin",
        "Grid Feed-in Energy",
        "feedin_energy",
        SensorDeviceClass.ENERGY,
        "kWh",
        SensorStateClass.TOTAL_INCREASING,
        "mdi:transmission-tower-export",
        display_precision=2,
    ),
    _PolledSensorDescription(
        "gridConsumption",
        "Grid Consumption Energy",
        "grid_consumption_energy",
        SensorDeviceClass.ENERGY,
        "kWh",
        SensorStateClass.TOTAL_INCREASING,
        "mdi:transmission-tower-import",
        display_precision=2,
    ),
    # Photovoltaic-only lifetime yield — the correct HA Energy dashboard
    # *solar* source.  Reads unavailable on models that do not report
    # `PVEnergyTotal` (the variable is simply absent from the poll
    # response); the rest of the poll is unaffected.
    _PolledSensorDescription(
        "PVEnergyTotal",
        "Solar PV Energy",
        "pv_energy",
        SensorDeviceClass.ENERGY,
        "kWh",
        SensorStateClass.TOTAL_INCREASING,
        "mdi:solar-power",
        display_precision=2,
    ),
    # Inverter cumulative AC *output* energy — everything the inverter put
    # out, whether it came from the panels or the battery.  Not solar; see
    # the `generationPower` note above.
    _PolledSensorDescription(
        "generation",
        "Inverter Output Energy",
        "generation_energy",
        SensorDeviceClass.ENERGY,
        "kWh",
        SensorStateClass.TOTAL_INCREASING,
        "mdi:flash-outline",
        display_precision=2,
    ),
    _PolledSensorDescription(
        "chargeEnergyToTal",
        "Battery Charge Energy",
        "charge_energy_total",
        SensorDeviceClass.ENERGY,
        "kWh",
        SensorStateClass.TOTAL_INCREASING,
        "mdi:battery-charging",
        display_precision=2,
    ),
    _PolledSensorDescription(
        "dischargeEnergyToTal",
        "Battery Discharge Energy",
        "discharge_energy_total",
        SensorDeviceClass.ENERGY,
        "kWh",
        SensorStateClass.TOTAL_INCREASING,
        "mdi:battery-arrow-down",
        display_precision=2,
    ),
    # The battery totals on FoxESS's energy page (issue #19, D-082).
    _PolledSensorDescription(
        "batChargeEnergyToTal",
        "Battery Total Charge Energy",
        "battery_total_charge_energy",
        SensorDeviceClass.ENERGY,
        "kWh",
        SensorStateClass.TOTAL_INCREASING,
        "mdi:battery-charging",
        display_precision=2,
    ),
    _PolledSensorDescription(
        "totalDischargeKW",
        "Battery Total Discharge Energy",
        "battery_total_discharge_energy",
        SensorDeviceClass.ENERGY,
        "kWh",
        SensorStateClass.TOTAL_INCREASING,
        "mdi:battery-arrow-down",
        display_precision=2,
    ),
    _PolledSensorDescription(
        "loads",
        "House Load Energy",
        "loads_energy",
        SensorDeviceClass.ENERGY,
        "kWh",
        SensorStateClass.TOTAL_INCREASING,
        "mdi:home-lightning-bolt",
        display_precision=2,
    ),
    _PolledSensorDescription(
        "energyThroughput",
        "Battery Throughput",
        "energy_throughput",
        SensorDeviceClass.ENERGY,
        "kWh",
        SensorStateClass.TOTAL_INCREASING,
        "mdi:battery-sync",
        entity_category=EntityCategory.DIAGNOSTIC,
        enabled_default=False,
        display_precision=2,
    ),
    # Grid connection
    _PolledSensorDescription(
        "meterPower",
        "Grid Meter Power",
        "meter_power",
        SensorDeviceClass.POWER,
        "kW",
        SensorStateClass.MEASUREMENT,
        "mdi:meter-electric",
        entity_category=EntityCategory.DIAGNOSTIC,
        display_precision=2,
    ),
    _PolledSensorDescription(
        "RVolt",
        "Grid Voltage",
        "grid_voltage",
        SensorDeviceClass.VOLTAGE,
        "V",
        SensorStateClass.MEASUREMENT,
        "mdi:flash-triangle",
        entity_category=EntityCategory.DIAGNOSTIC,
        display_precision=1,
    ),
    _PolledSensorDescription(
        "RCurrent",
        "Grid Current",
        "grid_current",
        SensorDeviceClass.CURRENT,
        "A",
        SensorStateClass.MEASUREMENT,
        "mdi:current-ac",
        entity_category=EntityCategory.DIAGNOSTIC,
        enabled_default=False,
        display_precision=1,
    ),
    _PolledSensorDescription(
        "RFreq",
        "Grid Frequency",
        "grid_frequency",
        None,
        "Hz",
        SensorStateClass.MEASUREMENT,
        "mdi:sine-wave",
        entity_category=EntityCategory.DIAGNOSTIC,
        enabled_default=False,
        display_precision=1,
    ),
    # EPS / backup
    _PolledSensorDescription(
        "epsPower",
        "EPS Power",
        "eps_power",
        SensorDeviceClass.POWER,
        "kW",
        SensorStateClass.MEASUREMENT,
        "mdi:power-plug-battery",
        entity_category=EntityCategory.DIAGNOSTIC,
        enabled_default=False,
        display_precision=2,
    ),
]


# Coordinator keys (WebSocket-fed instantaneous power channels, kW) that
# receive a 3-sample rolling median at the *display* layer to mask
# single-frame artefacts in the ~5 s WS cadence (partial/stale frames,
# energy-counter quantisation glitches).  The filter lives on the sensor
# entity — coordinator.data[...] retains the raw value for the control
# path (smart_battery listeners read it directly for safety floors; see
# C-001, C-017).  Only instantaneous power is filtered: cumulative energy
# counters, SoC, voltage, current, temperature and frequency are not,
# because smoothing would distort their semantics (HA statistics,
# dashboards, controlling logic).  See production incident 2026-04-27.
_WS_MEDIAN_FILTERED_VARIABLES: frozenset[str] = frozenset(
    {
        "batChargePower",
        "batDischargePower",
        "loadsPower",
        "pvPower",
        "gridConsumptionPower",
        "feedinPower",
        "meterPower",
    }
)

_MEDIAN_WINDOW_SIZE = 3


def _median_of_three(samples: collections.deque[float]) -> float:
    """Return the display value for a rolling-median window.

    With fewer than three samples, returns the most recent one (no
    smoothing before enough history exists, so the first push still
    surfaces fresh data immediately).  With three, returns the median.
    """
    if len(samples) < _MEDIAN_WINDOW_SIZE:
        return samples[-1]
    a, b, c = samples
    # Median of three without heap/sort overhead.
    return max(min(a, b), min(max(a, b), c))


class FoxESSPolledSensor(CoordinatorEntity[FoxESSDataCoordinator], SensorEntity):
    """Sensor backed by the DataUpdateCoordinator."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: FoxESSDataCoordinator,
        entry: ConfigEntry,
        desc: _PolledSensorDescription,
        *,
        model: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._variable = desc.variable
        self._attr_unique_id = f"{entry.entry_id}_{desc.unique_id_suffix}"
        self._attr_translation_key = desc.unique_id_suffix
        self._attr_device_class = desc.device_class
        self._attr_native_unit_of_measurement = desc.unit
        self._attr_state_class = desc.state_class
        self._attr_icon = desc.icon
        self._attr_device_info = _device_info(entry, model=model)
        if desc.entity_category is not None:
            self._attr_entity_category = desc.entity_category
        if not desc.enabled_default:
            self._attr_entity_registry_enabled_default = False
        if desc.display_precision is not None:
            self._attr_suggested_display_precision = desc.display_precision
        # Only expose data_source when multiple sources are configured
        self._has_multiple_sources = bool(entry.data.get(CONF_WEB_USERNAME))
        # Per-entity rolling-median window for WS power artefact masking
        # (display-only; coordinator.data is never mutated by this path).
        self._median_window: collections.deque[float] | None = (
            collections.deque(maxlen=_MEDIAN_WINDOW_SIZE)
            if desc.variable in _WS_MEDIAN_FILTERED_VARIABLES
            else None
        )

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        val = self.coordinator.data.get(self._variable)
        if val is None:
            # Genuine unavailability — do not paper over with a stale
            # median value.  The filter window is intentionally preserved
            # across transient None frames so that recovery produces a
            # clean median, but the displayed state goes unavailable now.
            return None
        try:
            fval = float(val)
        except (ValueError, TypeError):
            return None
        window = self._median_window
        if window is None:
            return fval
        window.append(fval)
        return _median_of_three(window)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if not self._has_multiple_sources or self.coordinator.data is None:
            return None
        source = self.coordinator.data.get("_data_source")
        if source is None:
            return None
        return {"data_source": source}


class FoxESSWorkModeSensor(CoordinatorEntity[FoxESSDataCoordinator], SensorEntity):
    """Sensor showing the inverter's current work mode."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:state-machine"
    # ENUM device-class + options are required for HA's automation editor
    # to surface a dropdown of valid states when authoring a state-trigger
    # or state-condition (C-020).  They come from the WorkMode enum, plus
    # PeakShaving, which the inverter can be in but we never schedule.
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(REPORTED_WORK_MODES)

    def __init__(
        self,
        coordinator: FoxESSDataCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_work_mode"
        self._attr_translation_key = "work_mode"
        self._attr_device_info = _device_info(entry)

    @property
    def native_value(self) -> str | None:
        if self.coordinator.data is None:
            return None
        val: str | None = self.coordinator.data.get("_work_mode")
        return val


class FoxESSDataFreshnessSensor(CoordinatorEntity[FoxESSDataCoordinator], SensorEntity):
    """Sensor exposing data source and staleness for Lovelace cards."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:clock-check-outline"
    # ENUM device-class + options for the automation-editor dropdown
    # (C-020).  The values come from coordinator.py, foxess/local_client.py
    # ("local", the foxess-local gateway) and smart_battery/coordinator.py —
    # the only writers of _data_source.  A value missing here makes HA reject
    # the state outright, so every writer's value must be listed.
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["ws", "api", "modbus", "local"]

    def __init__(
        self,
        coordinator: FoxESSDataCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_data_freshness"
        self._attr_translation_key = "data_freshness"
        self._attr_name = "Data Freshness"
        self._attr_device_info = _device_info(entry)

    @property
    def native_value(self) -> str | None:
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.get("_data_source")

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.coordinator.data is None:
            return None
        last_update = self.coordinator.data.get("_data_last_update")
        if last_update is None:
            return None
        now = dt_util.utcnow()
        try:
            updated_at = datetime.datetime.fromisoformat(last_update)
            age_seconds = round((now - updated_at).total_seconds())
        except (ValueError, TypeError):
            return {"last_update": last_update}
        return {
            "last_update": last_update,
            "age_seconds": max(0, age_seconds),
        }


# ---------------------------------------------------------------------------
# Debug log capture — opt-in via input_boolean.foxess_control_debug_log
# ---------------------------------------------------------------------------


class _DebugLogHandler(logging.Handler):
    """Logging handler that captures records into a bounded deque."""

    def __init__(
        self,
        buffer: collections.deque[dict[str, Any]],
        original_level: int = logging.NOTSET,
    ) -> None:
        super().__init__()
        self._buffer = buffer
        self.original_level = original_level

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry: dict[str, Any] = {
                "t": datetime.datetime.fromtimestamp(
                    record.created, tz=datetime.UTC
                ).isoformat(timespec="seconds"),
                "level": record.levelname,
                "msg": self.format(record),
            }
            session: dict[str, Any] = getattr(record, "session", {})
            if session:
                entry["session"] = session
            event = getattr(record, "event", None)
            if event is not None:
                entry["event"] = event
                entry["payload"] = getattr(record, "payload", {})
                entry["schema_version"] = getattr(record, "schema_version", None)
            self._buffer.append(entry)
        except Exception:  # noqa: BLE001
            self.handleError(record)


class DebugLogSensor(SensorEntity):
    """Sensor exposing recent foxess_control log entries as attributes."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:math-log"
    _attr_entity_registry_enabled_default = True
    _unrecorded_attributes = frozenset({"entries"})

    def __init__(
        self,
        entry: ConfigEntry,
        buffer: collections.deque[dict[str, Any]],
    ) -> None:
        self._buffer = buffer
        self._attr_unique_id = f"{entry.entry_id}_debug_log"
        self._attr_translation_key = "debug_log"
        self._attr_device_info = _device_info(entry)

    @property
    def native_value(self) -> int:
        return len(self._buffer)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"entries": list(self._buffer)}


class InfoLogSensor(SensorEntity):
    """Sensor exposing recent INFO+ log entries as attributes.

    Same rolling buffer as DebugLogSensor but captures only INFO and
    above, so operational messages (session events, BMS fetches, mode
    changes) are retained much longer than in the DEBUG buffer.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:information-outline"
    _attr_entity_registry_enabled_default = True
    _unrecorded_attributes = frozenset({"entries"})

    def __init__(
        self,
        entry: ConfigEntry,
        buffer: collections.deque[dict[str, Any]],
    ) -> None:
        self._buffer = buffer
        self._attr_unique_id = f"{entry.entry_id}_info_log"
        self._attr_translation_key = "info_log"
        self._attr_device_info = _device_info(entry)

    @property
    def native_value(self) -> int:
        return len(self._buffer)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"entries": list(self._buffer)}


class _InitDebugLogHandler(logging.Handler):
    """Logging handler that captures the first N records, then stops."""

    def __init__(
        self,
        buffer: list[dict[str, Any]],
        maxlen: int,
        original_level: int = logging.NOTSET,
    ) -> None:
        super().__init__()
        self._buffer = buffer
        self._maxlen = maxlen
        self.original_level = original_level

    def emit(self, record: logging.LogRecord) -> None:
        if len(self._buffer) >= self._maxlen:
            return
        try:
            entry: dict[str, Any] = {
                "t": datetime.datetime.fromtimestamp(
                    record.created, tz=datetime.UTC
                ).isoformat(timespec="seconds"),
                "level": record.levelname,
                "msg": self.format(record),
            }
            session: dict[str, Any] = getattr(record, "session", {})
            if session:
                entry["session"] = session
            event = getattr(record, "event", None)
            if event is not None:
                entry["event"] = event
                entry["payload"] = getattr(record, "payload", {})
                entry["schema_version"] = getattr(record, "schema_version", None)
            self._buffer.append(entry)
        except Exception:  # noqa: BLE001
            self.handleError(record)


class InitDebugLogSensor(SensorEntity):
    """Sensor capturing startup log entries (non-wrapping)."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:flag-checkered"
    _attr_entity_registry_enabled_default = True
    _unrecorded_attributes = frozenset({"entries"})

    def __init__(
        self,
        entry: ConfigEntry,
        buffer: list[dict[str, Any]],
        maxlen: int,
    ) -> None:
        self._buffer = buffer
        self._maxlen = maxlen
        self._attr_unique_id = f"{entry.entry_id}_init_debug_log"
        self._attr_translation_key = "init_debug_log"
        self._attr_device_info = _device_info(entry)

    @property
    def native_value(self) -> int:
        return len(self._buffer)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"entries": list(self._buffer), "capacity": self._maxlen}


def setup_debug_log(
    hass: Any,
    entry: ConfigEntry,
) -> tuple[list[SensorEntity], list[logging.Handler]] | None:
    """Attach log handlers and return sensors if debug logging is opted-in."""
    state = hass.states.get(DEBUG_LOG_ENTITY)
    if state is None or state.state != "on":
        return None

    logger = logging.getLogger("custom_components.foxess_control")
    original_level = logger.level
    sensors: list[SensorEntity] = []
    handlers: list[logging.Handler] = []

    # Session context must be attached at the handler level, not the
    # logger level: Python's logging module does NOT run parent-logger
    # filters on records emitted from child loggers (e.g.
    # smart_battery.listeners), so a logger-level filter would miss
    # every structured event.
    def _session_context() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        if DOMAIN not in hass.data:
            return (None, None)
        dd = _dd(hass)
        return (dd.smart_charge_state, dd.smart_discharge_state)

    def _attach_session_filter(h: logging.Handler) -> None:
        h.addFilter(SessionContextFilter(_session_context))

    buf: collections.deque[dict[str, Any]] = collections.deque(
        maxlen=_DEBUG_LOG_BUFFER_SIZE
    )
    handler = _DebugLogHandler(buf, original_level=original_level)
    handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
    handler.setLevel(logging.DEBUG)
    _attach_session_filter(handler)
    logger.addHandler(handler)
    sensors.append(DebugLogSensor(entry, buf))
    handlers.append(handler)

    info_buf: collections.deque[dict[str, Any]] = collections.deque(
        maxlen=_DEBUG_LOG_BUFFER_SIZE
    )
    info_handler = _DebugLogHandler(info_buf, original_level=original_level)
    info_handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
    info_handler.setLevel(logging.INFO)
    _attach_session_filter(info_handler)
    logger.addHandler(info_handler)
    sensors.append(InfoLogSensor(entry, info_buf))
    handlers.append(info_handler)

    init_buf: list[dict[str, Any]] = []
    init_handler = _InitDebugLogHandler(
        init_buf, maxlen=_DEBUG_LOG_BUFFER_SIZE, original_level=original_level
    )
    init_handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
    init_handler.setLevel(logging.DEBUG)
    _attach_session_filter(init_handler)
    logger.addHandler(init_handler)
    sensors.append(InitDebugLogSensor(entry, init_buf, _DEBUG_LOG_BUFFER_SIZE))
    handlers.append(init_handler)

    if logger.getEffectiveLevel() > logging.DEBUG:
        logger.setLevel(logging.DEBUG)

    return sensors, handlers
