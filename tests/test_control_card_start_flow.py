"""The control card's guided start flow.

Picking Charge or Discharge opens one panel that offers two ways to start:

* **Start now** — quick 1 h / 2 h buttons that call ``force_charge`` /
  ``force_discharge`` with a ``duration``;
* **Or schedule** — start, end and a SoC limit, validated on the card,
  that call ``smart_charge`` / ``smart_discharge``.

While the panel is open the idle Charge/Discharge pair is hidden, so the
card never shows two sets of Charge/Discharge buttons at once.

Same technique as ``tests/test_control_card_stale.py``: the real shipped
card in a real Chromium DOM with a stub ``hass``.  The browser clock is
pinned to midday so the "would run past midnight" rule cannot make these
tests depend on when they run.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

from .card_dom import load_card, serve_cards

if TYPE_CHECKING:
    from playwright.sync_api import Page

_HARNESS_JS = r"""
window.__fx = {serviceCalls: []};

window.__fxMakeHass = function(opts) {
  return {
    connected: opts.connected !== false,
    language: "en",
    states: {
      "sensor.foxess_smart_operations": {
        entity_id: "sensor.foxess_smart_operations",
        state: "idle",
        attributes: {},
      },
      "sensor.foxess_battery_soc": {
        entity_id: "sensor.foxess_battery_soc",
        state: "55",
        attributes: {data_source: "api"},
      },
      "sensor.foxess_data_freshness": {
        entity_id: "sensor.foxess_data_freshness",
        state: "api",
        attributes: {last_update: new Date(Date.now() - 30000).toISOString()},
      },
    },
    callWS: async () => ({}),
    callService: function(domain, service, data) {
      window.__fx.serviceCalls.push({domain: domain, service: service, data: data});
      return Promise.resolve();
    },
  };
};

window.__fxMount = function(opts) {
  const root = document.getElementById("root");
  root.replaceChildren();
  window.__fx.serviceCalls = [];
  const el = document.createElement("foxess-control-card");
  el.setConfig(opts.config || {});
  el._entityMap = {
    smart_operations: "sensor.foxess_smart_operations",
    battery_soc: "sensor.foxess_battery_soc",
    data_freshness: "sensor.foxess_data_freshness",
  };
  root.appendChild(el);
  window.__fxCard = el;
  el.hass = window.__fxMakeHass(opts);
  return window.__fxProbe();
};

window.__fxProbe = function() {
  const r = window.__fxCard.shadowRoot;
  const form = r.querySelector(".form-overlay");
  const err = r.querySelector("#form-error");
  const val = (id) => { const e = r.getElementById(id); return e ? e.value : null; };
  return {
    formMode: form ? form.dataset.mode : null,
    actionRow: Array.from(r.querySelectorAll(".action-row .action-btn"))
      .map((b) => b.dataset.action),
    quick: Array.from(r.querySelectorAll('.action-btn[data-action="quick"]'))
      .map((b) => ({hours: b.dataset.hours, disabled: b.disabled})),
    error: err && !err.hidden ? err.textContent.trim() : "",
    start: val("form-start"),
    end: val("form-end"),
    soc: val("form-soc"),
    serviceCalls: window.__fx.serviceCalls.slice(),
  };
};

window.__fxClick = function(selector) {
  const b = window.__fxCard.shadowRoot.querySelector(selector);
  if (!b) return null;
  b.click();
  return window.__fxProbe();
};

window.__fxFill = function(values) {
  const r = window.__fxCard.shadowRoot;
  for (const [id, v] of Object.entries(values)) r.getElementById(id).value = v;
  return window.__fxProbe();
};
"""


def _mount(page: Page, **opts: Any) -> dict[str, Any]:
    page.clock.set_fixed_time(dt.datetime(2026, 1, 15, 12, 0))
    errors = serve_cards(page)
    page.add_script_tag(content=_HARNESS_JS)
    load_card(page, "foxess-control-card.js", "foxess-control-card", errors=errors)
    result: dict[str, Any] = page.evaluate("(o) => window.__fxMount(o)", opts)
    return result


def _click(page: Page, selector: str) -> dict[str, Any]:
    page.evaluate("(s) => window.__fxClick(s)", selector)
    # callService resolves on a microtask; let the card re-render after it.
    page.wait_for_function("() => !window.__fxCard._busy")
    result: dict[str, Any] = page.evaluate("() => window.__fxProbe()")
    return result


def _btn(action: str) -> str:
    return f'.action-btn[data-action="{action}"]'


def test_idle_card_offers_charge_and_discharge(page: Page) -> None:
    probe = _mount(page)
    assert probe["formMode"] is None
    assert probe["actionRow"] == ["charge", "discharge"]


def test_open_panel_hides_the_idle_buttons(page: Page) -> None:
    _mount(page)
    probe = _click(page, _btn("charge"))
    assert probe["formMode"] == "charge"
    # The panel owns the actions now: no second Charge/Discharge pair.
    assert probe["actionRow"] == []
    assert [q["hours"] for q in probe["quick"]] == ["1", "2"]
    assert not any(q["disabled"] for q in probe["quick"])


def test_panel_prefills_now_plus_two_hours_and_default_soc(page: Page) -> None:
    _mount(page)
    probe = _click(page, _btn("discharge"))
    assert (probe["start"], probe["end"], probe["soc"]) == ("12:00", "14:00", "10")


def test_quick_charge_calls_force_charge_with_duration(page: Page) -> None:
    _mount(page)
    _click(page, _btn("charge"))
    probe = _click(page, '.action-btn[data-action="quick"][data-hours="1"]')
    assert probe["serviceCalls"] == [
        {
            "domain": "foxess_control",
            "service": "force_charge",
            "data": {"duration": "01:00:00"},
        }
    ]
    assert probe["formMode"] is None


def test_quick_discharge_passes_replace_conflicts_when_configured(page: Page) -> None:
    _mount(page, config={"replace_conflicts": True})
    _click(page, _btn("discharge"))
    probe = _click(page, '.action-btn[data-action="quick"][data-hours="2"]')
    assert probe["serviceCalls"][0]["service"] == "force_discharge"
    assert probe["serviceCalls"][0]["data"] == {
        "duration": "02:00:00",
        "replace_conflicts": True,
    }


def test_quick_buttons_past_midnight_are_disabled(page: Page) -> None:
    page.clock.set_fixed_time(dt.datetime(2026, 1, 15, 22, 30))
    errors = serve_cards(page)
    page.add_script_tag(content=_HARNESS_JS)
    load_card(page, "foxess-control-card.js", "foxess-control-card", errors=errors)
    page.evaluate("() => window.__fxMount({})")
    probe = _click(page, _btn("charge"))
    assert probe["quick"] == [
        {"hours": "1", "disabled": False},
        {"hours": "2", "disabled": True},
    ]


def test_schedule_rejects_an_invalid_window_without_calling(page: Page) -> None:
    _mount(page)
    _click(page, _btn("charge"))
    page.evaluate("() => window.__fxFill({'form-start': '13:00', 'form-end': '12:00'})")
    probe = _click(page, _btn("submit-form"))
    assert probe["error"] == "End must be after start, on the same day."
    assert probe["serviceCalls"] == []
    assert probe["formMode"] == "charge"


def test_schedule_rejects_a_window_over_four_hours(page: Page) -> None:
    _mount(page)
    _click(page, _btn("discharge"))
    page.evaluate("() => window.__fxFill({'form-start': '12:00', 'form-end': '16:30'})")
    probe = _click(page, _btn("submit-form"))
    assert probe["error"] == "The window can be at most 4 hours."
    assert probe["serviceCalls"] == []


def test_schedule_calls_smart_discharge(page: Page) -> None:
    _mount(page)
    _click(page, _btn("discharge"))
    page.evaluate(
        "() => window.__fxFill({'form-start': '17:00', 'form-end': '19:00', "
        "'form-soc': '25'})"
    )
    probe = _click(page, _btn("submit-form"))
    assert probe["serviceCalls"] == [
        {
            "domain": "foxess_control",
            "service": "smart_discharge",
            "data": {"start_time": "17:00", "end_time": "19:00", "min_soc": 25},
        }
    ]
    assert probe["formMode"] is None
    assert probe["actionRow"] == ["charge", "discharge"]


def test_back_returns_to_idle(page: Page) -> None:
    _mount(page)
    _click(page, _btn("charge"))
    probe = _click(page, ".form-back")
    assert probe["formMode"] is None
    assert probe["actionRow"] == ["charge", "discharge"]
    assert probe["serviceCalls"] == []


def test_disconnected_card_does_not_start(page: Page) -> None:
    # Opening the panel is refused too: no service call can be delivered.
    probe = _mount(page, connected=False)
    assert probe["formMode"] is None
    probe = _click(page, _btn("charge"))
    assert probe["formMode"] is None
    assert probe["serviceCalls"] == []
