"""Plant selection for the real-time WebSocket.

``Inverter.get_plant_id`` used to return ``plants[0]`` from
``/op/v0/plant/list``. On an account with two plants that subscribes the
WebSocket (and BMS discovery) to whichever station the cloud lists first,
which is not necessarily the configured inverter. These tests pin the
serial match.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

import pytest

from custom_components.foxess_control.foxess.inverter import Inverter

if TYPE_CHECKING:
    from custom_components.foxess_control.foxess.client import FoxESSClient

_LOGGER_NAME = "custom_components.foxess_control.foxess.inverter"
_SERIAL = "KH10SERIAL"
_OTHER_SN = "H3PROSERIAL"
_PLANT_OTHER = "plant-h3"
_PLANT_OURS = "plant-kh10"


class _FakeClient:
    """Scripted Open API client. Unexpected calls fail the test."""

    def __init__(self, routes: dict[tuple[str, str], Any]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str, Any]] = []

    def post(self, path: str, body: dict[str, Any] | None = None) -> Any:
        self.calls.append(("post", path, body))
        page = str((body or {}).get("currentPage", 1))
        key = ("post", f"{path}#{page}")
        if key not in self.routes:
            raise AssertionError(f"unexpected POST {path} page {page}")
        payload = self.routes[key]
        if callable(payload):
            return payload(body)
        return payload

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append(("get", path, params))
        key = ("get", path)
        if key not in self.routes:
            raise AssertionError(f"unexpected GET {path} {params}")
        payload = self.routes[key]
        if callable(payload):
            return payload(params)
        return payload


def _inv(client: _FakeClient, serial: str = _SERIAL) -> Inverter:
    return Inverter(cast("FoxESSClient", client), serial)


def _plants(*stations: tuple[str, str]) -> dict[str, Any]:
    data = [{"stationID": station_id, "name": name} for station_id, name in stations]
    return {
        "data": data,
        "currentPage": 1,
        "pageSize": 10,
        "total": len(stations),
    }


def _devices(*rows: dict[str, Any], total: int | None = None) -> dict[str, Any]:
    return {
        "data": list(rows),
        "currentPage": 1,
        "pageSize": 10,
        "total": len(rows) if total is None else total,
    }


def test_single_plant_returns_that_station_without_device_lookup() -> None:
    """One plant: same station id as before, and no extra Open API calls."""
    client = _FakeClient(
        {
            ("post", "/op/v0/plant/list#1"): _plants((_PLANT_OURS, "Home")),
        }
    )
    assert _inv(client).get_plant_id() == _PLANT_OURS
    assert client.calls == [
        ("post", "/op/v0/plant/list", {"currentPage": 1, "pageSize": 10}),
    ]


def test_multi_plant_matches_serial_at_index_1() -> None:
    """The configured serial lives on the second plant, not plants[0]."""
    client = _FakeClient(
        {
            ("post", "/op/v0/plant/list#1"): _plants(
                (_PLANT_OTHER, "Other site"),
                (_PLANT_OURS, "Home"),
            ),
            ("post", "/op/v0/device/list#1"): _devices(
                {"deviceSN": _OTHER_SN, "stationID": _PLANT_OTHER},
                {"deviceSN": _SERIAL, "stationID": _PLANT_OURS},
            ),
        }
    )
    assert _inv(client).get_plant_id() == _PLANT_OURS
    assert not any(path == "/op/v0/device/detail" for _, path, _ in client.calls)


def test_multi_plant_no_match_raises_and_does_not_use_first_plant(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No station contains the serial: error, and plants[0] is not returned."""
    client = _FakeClient(
        {
            ("post", "/op/v0/plant/list#1"): _plants(
                (_PLANT_OTHER, "Other site"),
                ("plant-spare", "Spare"),
            ),
            ("post", "/op/v0/device/list#1"): _devices(
                {"deviceSN": _OTHER_SN, "stationID": _PLANT_OTHER},
            ),
            ("get", "/op/v0/device/detail"): {
                "deviceSN": _OTHER_SN,
                "capacity": 5,
            },
            ("get", "/op/v0/plant/detail"): lambda params: {
                "stationName": params.get("id"),
                "modules": [{"deviceSN": _OTHER_SN, "moduleSN": "logger-1"}],
            },
        }
    )
    with (
        caplog.at_level(logging.ERROR, logger=_LOGGER_NAME),
        pytest.raises(RuntimeError, match="refusing to use the first plant"),
    ):
        _inv(client).get_plant_id()
    assert _SERIAL in caplog.text
    assert _PLANT_OTHER in caplog.text
    assert "REST" in caplog.text


def test_multi_plant_uses_device_detail_when_list_has_no_station_id() -> None:
    """device/list names the serial but omits stationID; detail supplies it."""
    client = _FakeClient(
        {
            ("post", "/op/v0/plant/list#1"): _plants(
                (_PLANT_OTHER, "Other site"),
                (_PLANT_OURS, "Home"),
            ),
            ("post", "/op/v0/device/list#1"): _devices({"deviceSN": _SERIAL}),
            ("get", "/op/v0/device/detail"): {
                "deviceSN": _SERIAL,
                "stationID": _PLANT_OURS,
                "capacity": 10,
            },
        }
    )
    assert _inv(client).get_plant_id() == _PLANT_OURS
    assert any(path == "/op/v0/device/detail" for _, path, _ in client.calls)
    assert not any(path == "/op/v0/plant/detail" for _, path, _ in client.calls)


def test_multi_plant_matches_module_list_when_records_omit_station() -> None:
    """Last resort: /op/v0/plant/detail modules name the inverter."""
    client = _FakeClient(
        {
            ("post", "/op/v0/plant/list#1"): _plants(
                (_PLANT_OTHER, "Other site"),
                (_PLANT_OURS, "Home"),
            ),
            ("post", "/op/v0/device/list#1"): _devices({"deviceSN": _SERIAL}),
            ("get", "/op/v0/device/detail"): {"deviceSN": _SERIAL, "capacity": 10},
            ("get", "/op/v0/plant/detail"): lambda params: {
                "modules": [
                    {
                        "deviceSN": (
                            _SERIAL if params.get("id") == _PLANT_OURS else _OTHER_SN
                        ),
                    }
                ]
            },
        }
    )
    assert _inv(client).get_plant_id() == _PLANT_OURS


def test_multi_plant_match_on_second_device_page() -> None:
    """The serial is past the first device-list page."""
    page1 = [
        {"deviceSN": f"OTHER{i:02d}", "stationID": _PLANT_OTHER} for i in range(10)
    ]
    client = _FakeClient(
        {
            ("post", "/op/v0/plant/list#1"): _plants(
                (_PLANT_OTHER, "Other site"),
                (_PLANT_OURS, "Home"),
            ),
            ("post", "/op/v0/device/list#1"): _devices(*page1, total=11),
            ("post", "/op/v0/device/list#2"): _devices(
                {"deviceSN": _SERIAL, "stationID": _PLANT_OURS},
                total=11,
            ),
        }
    )
    assert _inv(client).get_plant_id() == _PLANT_OURS


def test_serial_match_is_case_insensitive() -> None:
    client = _FakeClient(
        {
            ("post", "/op/v0/plant/list#1"): _plants(
                (_PLANT_OTHER, "Other site"),
                (_PLANT_OURS, "Home"),
            ),
            ("post", "/op/v0/device/list#1"): _devices(
                {"deviceSN": "kh10serial", "stationID": _PLANT_OURS},
            ),
        }
    )
    assert _inv(client, "KH10SERIAL").get_plant_id() == _PLANT_OURS


def test_device_list_error_falls_through_to_detail() -> None:
    """A failed device list must not select plants[0] or hide a later match."""

    def _boom(_body: object) -> Any:
        raise RuntimeError("device list unavailable")

    client = _FakeClient(
        {
            ("post", "/op/v0/plant/list#1"): _plants(
                (_PLANT_OTHER, "Other site"),
                (_PLANT_OURS, "Home"),
            ),
            ("post", "/op/v0/device/list#1"): _boom,
            ("get", "/op/v0/device/detail"): {
                "deviceSN": _SERIAL,
                "stationID": _PLANT_OURS,
            },
        }
    )
    assert _inv(client).get_plant_id() == _PLANT_OURS
