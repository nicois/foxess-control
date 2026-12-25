"""Plant selection for the real-time WebSocket.

``Inverter.get_plant_id`` used to return ``plants[0]`` from
``/op/v0/plant/list``. On an account with two plants that subscribes the
WebSocket (and BMS discovery) to whichever station the cloud lists first,
which is not necessarily the configured inverter. These tests pin the
serial match against the simulator (C-028).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from custom_components.foxess_control.foxess.client import FoxESSClient
from custom_components.foxess_control.foxess.inverter import Inverter

if TYPE_CHECKING:
    from .conftest import SimulatorHandle

_LOGGER_NAME = "custom_components.foxess_control.foxess.inverter"
_SERIAL = "SIM0001"
_OTHER_SN = "H3PROSERIAL"
_PLANT_OTHER = "plant-h3"
_PLANT_OURS = "plant-kh10"

# Other plant listed first — the old plants[0] bug.
_TWO_PLANTS: list[dict[str, object]] = [
    {
        "stationID": _PLANT_OTHER,
        "name": "Other site",
        "devices": [{"deviceSN": _OTHER_SN, "moduleSN": "logger-h3"}],
    },
    {
        "stationID": _PLANT_OURS,
        "name": "Home",
        "devices": [{"deviceSN": _SERIAL, "moduleSN": "logger-kh10"}],
    },
]


@pytest.fixture(autouse=True)
def _disable_throttle() -> None:
    """Disable request throttling in tests."""
    FoxESSClient.MIN_REQUEST_INTERVAL = 0.0


def _inv(sim: SimulatorHandle, serial: str = _SERIAL) -> Inverter:
    client = FoxESSClient("test-api-key", base_url=sim.url)
    return Inverter(client, serial)


def test_single_plant_returns_that_station(foxess_sim: SimulatorHandle) -> None:
    """One plant: same station id as the simulator default."""
    assert _inv(foxess_sim).get_plant_id() == "sim-plant-001"


def test_multi_plant_matches_serial_at_index_1(foxess_sim: SimulatorHandle) -> None:
    """The configured serial lives on the second plant, not plants[0]."""
    foxess_sim.set(plants=_TWO_PLANTS)
    assert _inv(foxess_sim).get_plant_id() == _PLANT_OURS


def test_multi_plant_no_match_raises_and_does_not_use_first_plant(
    foxess_sim: SimulatorHandle,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No station contains the serial: error, and plants[0] is not returned."""
    foxess_sim.set(
        plants=[
            {
                "stationID": _PLANT_OTHER,
                "name": "Other site",
                "devices": [{"deviceSN": _OTHER_SN, "moduleSN": "logger-h3"}],
            },
            {
                "stationID": "plant-spare",
                "name": "Spare",
                "devices": [{"deviceSN": "SPARESERIAL", "moduleSN": "logger-spare"}],
            },
        ]
    )
    with (
        caplog.at_level(logging.ERROR, logger=_LOGGER_NAME),
        pytest.raises(RuntimeError, match="refusing to use the first plant"),
    ):
        _inv(foxess_sim).get_plant_id()
    assert _SERIAL in caplog.text
    assert _PLANT_OTHER in caplog.text
    assert "REST" in caplog.text


def test_multi_plant_uses_device_detail_when_list_has_no_station_id(
    foxess_sim: SimulatorHandle,
) -> None:
    """device/list names the serial but omits stationID; detail supplies it."""
    foxess_sim.set(plants=_TWO_PLANTS, device_list_omits_station=True)
    assert _inv(foxess_sim).get_plant_id() == _PLANT_OURS


def test_multi_plant_matches_module_list_when_records_omit_station(
    foxess_sim: SimulatorHandle,
) -> None:
    """Last resort: /op/v0/plant/detail modules name the inverter."""
    foxess_sim.set(
        plants=_TWO_PLANTS,
        device_list_omits_station=True,
        device_detail_omits_station=True,
    )
    assert _inv(foxess_sim).get_plant_id() == _PLANT_OURS


def test_multi_plant_match_on_second_device_page(foxess_sim: SimulatorHandle) -> None:
    """The serial is past the first device-list page."""
    others = [
        {"deviceSN": f"OTHER{i:02d}", "moduleSN": f"logger-{i:02d}"} for i in range(10)
    ]
    foxess_sim.set(
        plants=[
            {
                "stationID": _PLANT_OTHER,
                "name": "Other site",
                "devices": others,
            },
            {
                "stationID": _PLANT_OURS,
                "name": "Home",
                "devices": [{"deviceSN": _SERIAL, "moduleSN": "logger-kh10"}],
            },
        ]
    )
    assert _inv(foxess_sim).get_plant_id() == _PLANT_OURS


def test_serial_match_is_case_insensitive(foxess_sim: SimulatorHandle) -> None:
    foxess_sim.set(
        plants=[
            {
                "stationID": _PLANT_OTHER,
                "name": "Other site",
                "devices": [{"deviceSN": _OTHER_SN}],
            },
            {
                "stationID": _PLANT_OURS,
                "name": "Home",
                "devices": [{"deviceSN": "sim0001"}],
            },
        ]
    )
    assert _inv(foxess_sim, "SIM0001").get_plant_id() == _PLANT_OURS
