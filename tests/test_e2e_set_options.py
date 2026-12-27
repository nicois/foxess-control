"""``HAClient.set_options`` must not return while a reload is still to come.

Changing an option makes the integration's update listener reload the entry,
some time after the options flow has answered.  Switching scheduler handback
on delays it further, because the listener reads the device first.  A service
call made in that window fails with "Integration not fully loaded".
"""

from __future__ import annotations

from typing import Any

from tests.e2e.ha_client import HAClient


class _Response:
    ok = True

    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self) -> Any:
        return self._payload


class _FakeHA:
    """An entry whose listener reload lands on the third state read."""

    def __init__(self, current: bool) -> None:
        self.current = current
        self.submitted = False
        self.reads_since_submit = 0
        self.reload_requests = 0

    def get(self, url: str, **_kw: Any) -> _Response:
        if url.endswith("/entry"):
            return _Response([{"domain": "foxess_control", "entry_id": "e1"}])
        if self.submitted:
            self.reads_since_submit += 1
        # The battery level moves on its own; idle operations change only
        # when a reload re-adds the entity.
        if url.endswith("sensor.foxess_battery_soc"):
            moved = self.submitted
            return _Response({"state": "79", "last_changed": str(moved)})
        return _Response(
            {"state": "idle", "last_changed": "new" if self.reloaded else "old"}
        )

    @property
    def reloaded(self) -> bool:
        return self.reads_since_submit >= 3

    def post(self, url: str, json: Any = None, **_kw: Any) -> _Response:
        if url.endswith("/reload"):
            self.reload_requests += 1
        elif url.endswith("/flow"):
            field = {"name": "scheduler_handback", "default": self.current}
            return _Response({"flow_id": "f1", "data_schema": [field]})
        else:
            self.submitted = True
        return _Response({})


def _client(fake: _FakeHA) -> HAClient:
    client = HAClient.__new__(HAClient)
    client.base_url = "http://ha.invalid"
    client._session = fake  # type: ignore[assignment]
    return client


def test_a_changed_option_waits_for_the_listeners_reload() -> None:
    fake = _FakeHA(current=False)
    _client(fake).set_options(scheduler_handback=True)
    assert fake.reloaded
    assert fake.reload_requests == 0, "a second reload would race the first"


def test_an_unchanged_option_still_reloads() -> None:
    """The listener is not called, so the helper has to ask."""
    fake = _FakeHA(current=True)
    _client(fake).set_options(scheduler_handback=True)
    assert fake.reload_requests == 1
