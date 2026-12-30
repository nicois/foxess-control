"""Playwright browser tests for FoxESS Lovelace cards.

Run with: pytest tests/e2e/test_ui.py -m slow
Requires: podman, playwright (chromium), PyJWT
"""

from __future__ import annotations

import contextlib
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from playwright.sync_api import Error as PlaywrightError

from ._window import tight_window
from .conftest import (
    E2EConditionTimeout,
    E2EPanelLoadError,
    attach_page_diagnostics,
    open_lovelace_dashboard,
    set_inverter_state,
    wait_for_condition,
)
from .ha_client import FATAL_FOR_ACTIVE
from .selectors import ControlCard, OverviewCard

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import Locator, Page

    from .conftest import SimulatorHandle
    from .ha_client import HAClient

pytestmark = pytest.mark.slow

_WORKER = os.environ.get("PYTEST_XDIST_WORKER", "main")
SCREENSHOT_DIR = Path(__file__).parent / "screenshots" / _WORKER


def _robust_reload(page: Page, settle_ms: int = 1000) -> None:
    """Reload the page without the ``net::ERR_ABORTED`` race.

    ``page.reload()`` can throw when a previous navigation or frame
    detach is still in flight.  Using ``page.goto(page.url, ...)``
    is safer because it starts a *fresh* navigation and Playwright
    waits for the load event rather than racing against an existing
    one.  We also wait for ``networkidle`` so HA's WebSocket
    connection is re-established before tests interact with the DOM.

    If the first ``goto`` fails (e.g. ``net::ERR_ABORTED``), we let
    the browser settle via ``wait_for_load_state("load")`` before
    retrying.  This prevents the retry from racing with the first
    navigation's teardown — which causes "interrupted by another
    navigation" errors under CI load.
    """
    url = page.url
    try:
        page.goto(url, wait_until="networkidle", timeout=30000)
    except PlaywrightError:
        with contextlib.suppress(PlaywrightError):
            page.wait_for_load_state("load", timeout=5000)
        page.goto(url, wait_until="networkidle", timeout=30000)
    if settle_ms > 0:
        # networkidle fires before HA's Lovelace JS has finished re-rendering
        # cards; without this settle, element locators may hit stale DOM.
        page.wait_for_timeout(settle_ms)


def _wait_for_card_text(
    page: Page,
    locator: Locator,
    predicate: str,
    *,
    timeout: int = 15000,
) -> str:
    """Wait until *locator* has text matching *predicate* (substring).

    Returns the matched text content.  Raises on timeout.
    """
    from playwright.sync_api import expect

    expect(locator.first).to_contain_text(predicate, timeout=timeout)
    return locator.first.text_content() or ""


_UNSET: object = object()


def _evaluate_on_card(
    page: Page, expression: str, arg: object, *, card_timeout_s: float = 30
) -> Any:
    """``page.evaluate``, waiting for the card the expression works on.

    An expression that finds no card (or one without ``_hass``) returns
    ``{no_card: true}`` before touching anything, so it is safe to run again.
    Waiting for the card *beforehand* cannot rule this out: a background
    navigation between that wait and this call leaves a page whose card is
    not wired up yet, and raises nothing (E2E run 52660446762).
    """
    deadline = time.monotonic() + card_timeout_s
    while True:
        result = (
            page.evaluate(expression)
            if arg is _UNSET
            else page.evaluate(expression, arg)
        )
        missing = isinstance(result, dict) and result.get("no_card")
        if not missing or time.monotonic() >= deadline:
            return result
        page.wait_for_timeout(250)


def _safe_evaluate(
    page: Page,
    expression: str,
    arg: object = _UNSET,
    *,
    retries: int = 3,
    settle_timeout_ms: int = 3000,
) -> Any:
    """Run ``page.evaluate`` with retry on navigation-induced context destruction.

    HA fires background navigations (WebSocket reconnect, dashboard
    auto-refresh, auth refresh ~1-15s after initial load) that destroy
    the JS execution context mid-evaluate.  Playwright surfaces this as
    ``PlaywrightError("Execution context was destroyed, most likely
    because of a navigation")`` — observed on Flaky Test Detection run
    24990047496 against
    ``TestTaperCard::test_bars_render_with_seeded_profile[cloud]``.

    On each context-destroyed error we wait for ``domcontentloaded``
    (best effort) to let the new context attach, then retry with a
    fresh context.  Unrelated Playwright errors propagate unchanged.

    Per-retry settle is capped at 3000ms on ``domcontentloaded``, NOT
    15000ms on ``networkidle``.  Under sustained CI churn (entity-mode
    WS state-burst), ``networkidle`` may never fire — the suppressed
    PlaywrightError would then consume the full 15000ms cap on every
    retry, and 3 back-to-back retries would exhaust 45000ms of the
    overall budget on settle waits alone.  ``domcontentloaded`` fires
    synchronously on HTML parse and 3000ms is comfortably enough on any
    realistic CI shard — same fix that landed in
    ``conftest._wait_for_stage`` (commit 74d7f75) for the v1.0.17-beta.2
    flake on ``test_card_renders[entity]``.

    Matches the pattern in ``_find_card`` (which wraps
    ``wait_for_function``) and ``TestFormInputPersistence._safe_evaluate``
    (class-scoped for form workflows).  This module-level version is
    used by evaluate blocks that mutate card state and read results in
    a single sync JS block — they cannot themselves resume where they
    left off on context destruction, so the whole evaluate must restart.

    The optional ``arg`` parameter mirrors Playwright's
    ``page.evaluate(expression, arg)`` two-argument form for JS
    expressions that take a parameter (a single value or a tuple of
    values destructured by the JS).  Backwards-compatible: the
    sentinel default keeps the one-arg call shape identical to the
    pre-extension signature.
    """
    last_exc: PlaywrightError | None = None
    for attempt in range(retries + 1):
        try:
            return _evaluate_on_card(page, expression, arg)
        except PlaywrightError as exc:
            msg = str(exc)
            if "Execution context was destroyed" not in msg and "navigating" not in msg:
                raise
            last_exc = exc
            if attempt == retries:
                break
            # Wait for the post-navigation page to settle before retrying.
            with contextlib.suppress(PlaywrightError):
                page.wait_for_load_state("domcontentloaded", timeout=settle_timeout_ms)
    from .conftest import _capture_failure

    _capture_failure(page, "safe_evaluate")
    assert last_exc is not None  # noqa: S101
    raise last_exc


def _safe_screenshot(
    page: Page,
    tag: str,
    path: str | Path,
    *,
    retries: int = 3,
    settle_timeout_ms: int = 3000,
) -> None:
    """Screenshot a custom card, retrying on navigation-induced detach.

    ``page.locator(f"{tag} >>> ha-card").first`` resolves lazily — the
    handle points to whatever element matches *at call time*.  Between
    that resolve and ``element.screenshot()``, HA's frontend can push
    a WebSocket state update, auth refresh, or router rebuild that
    causes Lit to detach and replace the ``ha-card``.  Playwright
    surfaces this as:

    - ``PlaywrightError("Locator.screenshot: Element is not attached
      to the DOM")`` — the original handle's target is gone,
    - ``PlaywrightError("Execution context was destroyed, most likely
      because of a navigation")`` — full navigation mid-screenshot,
    - ``PlaywrightError("... Cannot find context with specified id")`` —
      the same, reported by Chromium rather than Playwright,
    - ``PlaywrightError("Target closed")`` — tab/frame torn down.

    All are the same root cause (DOM swap between resolve and
    use) and all recover on a fresh locator.  On each, we wait
    for ``domcontentloaded`` (best-effort) to let the new context
    attach, then re-resolve the locator and retry.  Observed on Flaky
    Test Detection run 24994690563 against
    ``test_gallery_control_charging[entity]``.

    Per-retry settle is capped at 3000ms on ``domcontentloaded``, NOT
    15000ms on ``networkidle``: under sustained CI churn (entity-mode
    WS state-burst), ``networkidle`` may never fire and the suppressed
    PlaywrightError would consume the full 15000ms cap every retry —
    3 retries × 15000ms = 45000ms dead time.  ``domcontentloaded``
    fires synchronously on HTML parse, so 3000ms is comfortably enough.
    Same fix that landed in ``conftest._wait_for_stage`` (commit
    74d7f75) for the v1.0.17-beta.2 ``test_card_renders[entity]`` flake.

    Mirrors the retry pattern in :func:`_safe_evaluate` and
    :func:`_find_card`.  Unrelated Playwright errors (e.g. a genuine
    ``Timeout``) propagate unchanged — we don't swallow real failures.
    """
    _RETRYABLE = (
        "Element is not attached to the DOM",
        "Execution context was destroyed",
        "Cannot find context with specified id",
        "Target closed",
    )
    last_exc: PlaywrightError | None = None
    for attempt in range(retries + 1):
        try:
            card = page.locator(f"{tag} >>> ha-card").first
            card.screenshot(path=str(path))
            return
        except PlaywrightError as exc:
            msg = str(exc)
            if not any(s in msg for s in _RETRYABLE):
                raise
            last_exc = exc
            if attempt == retries:
                break
            # Settle the post-navigation page before re-resolving.
            with contextlib.suppress(PlaywrightError):
                page.wait_for_load_state("domcontentloaded", timeout=settle_timeout_ms)
    assert last_exc is not None  # noqa: S101
    raise last_exc


def _wait_for_card_hass(page: Page, tag: str, timeout_ms: int = 30000) -> None:
    """Wait until ``<tag>._hass`` is truthy (HA has wired the card into its
    state tree).  Retries on context-destroyed navigation churn.

    ``_find_card`` returns as soon as the element exists, but the element
    constructor runs synchronously on DOM insertion — before HA's
    partial-panel-resolver has called ``card.hass = {...}``.  Tests that
    mutate ``card._hass`` need the initial hass to be in place first;
    otherwise they either see ``{no_card: true}`` (if they guard on
    ``!card._hass``) or, worse, inject into a card that HA overwrites
    with its own ``hass`` update moments later, producing the
    "expected 4 bar rows, got 0" flake (run 24972009514).
    """
    js = f"""() => {{
        function find(root) {{
            const el = root.querySelector('{tag}');
            if (el) return el;
            for (const n of root.querySelectorAll('*')) {{
                if (n.shadowRoot) {{
                    const f = find(n.shadowRoot);
                    if (f) return f;
                }}
            }}
            return null;
        }}
        const card = find(document);
        // Truthy _hass AND at least one render cycle completed
        // (shadowRoot populated).  Either condition alone is insufficient:
        // _hass can be set between ticks with no render yet, and an
        // empty shadowRoot can mean pre-setConfig.
        return !!(
            card
            && card._hass
            && card.shadowRoot
            && card.shadowRoot.childNodes.length > 0
        );
    }}"""
    # Delegates to ``wait_for_condition``, which retries on Playwright
    # context-destroyed navigation churn and captures the DOM on failure.
    # Preserves the contract: raises (E2EConditionTimeout) on failure.
    wait_for_condition(
        page,
        js,
        timeout_ms=timeout_ms,
        description=f"card-hass:{tag}",
    )


def _find_card(page: Page, tag: str, timeout: int = 30000) -> bool:
    """Return True if a custom card element exists anywhere in the page DOM.

    HA nests custom cards deep inside shadow DOM hierarchies
    (home-assistant >>> home-assistant-main >>> ha-panel-lovelace >>>
    hui-root >>> hui-view >>> hui-card >>> {card}); this predicate pierces
    every shadow root rather than relying on Playwright's ``>>>`` selector.

    Delegates to ``wait_for_condition``, which polls the predicate, retries
    on Playwright context-destroyed navigation churn (WebSocket reconnect,
    dashboard auto-refresh), and captures the DOM (HTML + screenshot +
    summary) on failure.  Preserves the original contract: returns ``False``
    on timeout (never raises) by swallowing ``E2EConditionTimeout``.
    """
    js = f"""() => {{
        function findInShadows(root, tag) {{
            if (root.querySelector(tag)) return true;
            for (const el of root.querySelectorAll('*')) {{
                if (el.shadowRoot && findInShadows(el.shadowRoot, tag))
                    return true;
            }}
            return false;
        }}
        return findInShadows(document, '{tag}');
    }}"""
    try:
        return bool(
            wait_for_condition(
                page,
                js,
                timeout_ms=timeout,
                description=f"find-card:{tag}",
            )
        )
    except E2EConditionTimeout:
        return False


def _safe_wait_for_value(
    page: Page,
    expression: str,
    *,
    timeout: int = 10000,
    retries: int = 3,
    settle_timeout_ms: int = 3000,
) -> Any:
    """Run ``page.wait_for_function`` with retry on context destruction
    and return the resolved value (``json_value()`` of the handle).

    The value is read *inside* the retry loop.  Returning the JSHandle and
    letting callers call ``.json_value()`` left a window between the wait
    resolving and the read in which a navigation destroyed the context —
    and that read was not retried (``test_custom_boxes_hides_unconfigured
    [entity]`` on merge a6eb63d: ``JSHandle.json_value: Execution context
    was destroyed``).

    Mirrors ``_safe_evaluate`` for the ``page.wait_for_function`` primitive
    in test bodies that need a return value (typically followed by
    ``.json_value()``).  ``_find_card`` and ``_wait_for_card_hass`` already
    cover the boolean / void variants of ``wait_for_function``; this
    helper covers the value-returning variant — e.g. polling for a
    rendered DOM property and reading it back as the test's observable.

    Without this wrapper, every test-body
    ``cursor = page.wait_for_function(...).json_value()`` fails on the
    same ``Execution context was destroyed`` race that bit
    ``test_safety_floor_row_appears_when_tracked[cloud]`` (run id
    26137320539, v1.0.17-beta.4 release-blocker).

    Per-retry settle is capped at ``settle_timeout_ms`` (default 3000ms)
    on ``domcontentloaded`` — same justification as
    :func:`_safe_evaluate` and :func:`_find_card`.
    """
    import time as _time

    from .conftest import _capture_failure

    deadline = _time.monotonic() + (timeout / 1000) * (retries + 1)
    last_exc: PlaywrightError | None = None
    for attempt in range(retries + 1):
        remaining = int((deadline - _time.monotonic()) * 1000)
        if remaining <= 0:
            break
        try:
            return page.wait_for_function(
                expression,
                timeout=min(remaining, timeout),
            ).json_value()
        except PlaywrightError as exc:
            msg = str(exc)
            if "Execution context was destroyed" not in msg and "navigating" not in msg:
                _capture_failure(page, "safe_wait_for_value")
                raise
            last_exc = exc
            if attempt == retries:
                break
            with contextlib.suppress(PlaywrightError):
                page.wait_for_load_state("domcontentloaded", timeout=settle_timeout_ms)
    _capture_failure(page, "safe_wait_for_value")
    assert last_exc is not None  # noqa: S101
    raise last_exc


def _parse_power_kw(text: str) -> float:
    """Parse a formatted power string like '3.00 kW' or '500 W' to kW."""
    m = re.search(r"([\d.]+)\s*(kW|W)", text)
    if not m:
        msg = f"Cannot parse power from {text!r}"
        raise ValueError(msg)
    value = float(m.group(1))
    if m.group(2) == "W":
        value /= 1000
    return value


# ---------------------------------------------------------------------------
# Overview card tests
# ---------------------------------------------------------------------------


_JS_FIND_OVERVIEW_CARD = """
function findCard(root) {
    const c = root.querySelector('foxess-overview-card');
    if (c) return c;
    for (const el of root.querySelectorAll('*')) {
        if (el.shadowRoot) {
            const f = findCard(el.shadowRoot);
            if (f) return f;
        }
    }
    return null;
}
"""


class TestOverviewCard:
    def test_card_renders(self, page: Page) -> None:
        """Overview card is present on the dashboard."""
        assert _find_card(page, "foxess-overview-card")

    def test_node_click_opens_more_info(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """Clicking a node fires hass-more-info with the correct entity."""
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, load_kw=0.5)
        _robust_reload(page, settle_ms=2000)

        assert _find_card(page, "foxess-overview-card"), "Overview card not found"
        results = _safe_evaluate(
            page,
            f"""() => {{
                {_JS_FIND_OVERVIEW_CARD}
                const card = findCard(document);
                if (!card || !card.shadowRoot) return null;
                const sr = card.shadowRoot;

                const captured = [];
                card.addEventListener('hass-more-info', (e) => {{
                    captured.push(e.detail.entityId);
                }});

                const nodes = sr.querySelectorAll('.node[data-entity]');
                const clicked = [];
                for (const node of nodes) {{
                    const entity = node.getAttribute('data-entity');
                    clicked.push(entity);
                    node.click();
                }}
                return {{ clicked, captured }};
            }}""",
        )
        assert results is not None, "Overview card not found"
        assert len(results["clicked"]) >= 3, (
            f"Expected at least 3 clickable nodes, got {len(results['clicked'])}"
        )
        assert results["clicked"] == results["captured"], (
            f"Events mismatch: clicked {results['clicked']}, "
            f"captured {results['captured']}"
        )

    def test_node_has_cursor_pointer(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """Clickable nodes show pointer cursor."""
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, load_kw=0.5)
        _robust_reload(page, settle_ms=2000)

        cursor = _safe_wait_for_value(
            page,
            f"""() => {{
                {_JS_FIND_OVERVIEW_CARD}
                const card = findCard(document);
                if (!card || !card.shadowRoot) return null;
                const node = card.shadowRoot.querySelector('.node[data-entity]');
                if (!node) return null;
                return getComputedStyle(node).cursor;
            }}""",
            timeout=10000,
        )
        assert cursor == "pointer", f"Expected pointer cursor, got '{cursor}'"

    def test_sub_link_click_opens_more_info(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """Clicking a sub-detail (e.g. cell temp) opens that entity's history."""
        if connection_mode != "cloud":
            pytest.skip("sub-detail entities only present in cloud mode")
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, load_kw=0.5)
        _robust_reload(page, settle_ms=2000)

        assert _find_card(page, "foxess-overview-card"), "Overview card not found"
        results = _safe_evaluate(
            page,
            f"""() => {{
                {_JS_FIND_OVERVIEW_CARD}
                const card = findCard(document);
                if (!card || !card.shadowRoot) return null;
                const sr = card.shadowRoot;

                const captured = [];
                card.addEventListener('hass-more-info', (e) => {{
                    captured.push(e.detail.entityId);
                }});

                const links = sr.querySelectorAll('.sub-link[data-entity]');
                const clicked = [];
                for (const link of links) {{
                    const entity = link.getAttribute('data-entity');
                    clicked.push(entity);
                    link.click();
                }}
                return {{ clicked, captured }};
            }}""",
        )
        assert results is not None, "Overview card not found"
        assert len(results["clicked"]) >= 1, (
            f"Expected at least 1 clickable sub-link, got {len(results['clicked'])}"
        )
        assert results["clicked"] == results["captured"], (
            f"Sub-link events mismatch: clicked {results['clicked']}, "
            f"captured {results['captured']}"
        )

    def test_custom_boxes_hides_unconfigured(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """A card with boxes=[battery, solar] should not render grid or house."""
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, load_kw=0.5)
        _robust_reload(page, settle_ms=2000)

        node_types = _safe_wait_for_value(
            page,
            """() => {
                function findAllCards(root) {
                    const cards = [];
                    const c = root.querySelectorAll('foxess-overview-card');
                    cards.push(...c);
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) {
                            cards.push(...findAllCards(el.shadowRoot));
                        }
                    }
                    return cards;
                }
                const cards = findAllCards(document);
                if (cards.length < 2) return null;
                const card = cards[1];
                if (!card || !card.shadowRoot) return null;
                const nodes = card.shadowRoot.querySelectorAll('.node');
                const types = [];
                for (const node of nodes) {
                    if (node.classList.contains('battery')) types.push('battery');
                    else if (node.classList.contains('solar')) types.push('solar');
                    else if (node.classList.contains('house')) types.push('house');
                    else if (node.classList.contains('grid')) types.push('grid');
                }
                return types.length > 0 ? types : null;
            }""",
            timeout=10000,
        )
        assert node_types is not None, "Second overview card not found"
        assert "battery" in node_types, "Battery node should be present"
        assert "solar" in node_types, "Solar node should be present"
        assert "house" not in node_types, "House node should not be present"
        assert "grid" not in node_types, "Grid node should not be present"

    def test_custom_boxes_label_override(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """A box with label override should display the custom label."""
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, solar_kw=1.0)
        _robust_reload(page, settle_ms=2000)

        label_text = _safe_wait_for_value(
            page,
            """() => {
                function findAllCards(root) {
                    const cards = [];
                    const c = root.querySelectorAll('foxess-overview-card');
                    cards.push(...c);
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) {
                            cards.push(...findAllCards(el.shadowRoot));
                        }
                    }
                    return cards;
                }
                const cards = findAllCards(document);
                if (cards.length < 2) return null;
                const card = cards[1];
                if (!card || !card.shadowRoot) return null;
                const solar = card.shadowRoot.querySelector('.node.solar .node-label');
                return solar ? solar.textContent : null;
            }""",
            timeout=10000,
        )
        assert label_text is not None, "Solar node label not found"
        assert "PV" in label_text, f"Expected 'PV' in label, got '{label_text}'"

    def test_custom_boxes_order(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """Boxes render in the order specified in config (battery, then solar)."""
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, load_kw=0.5)
        _robust_reload(page, settle_ms=2000)

        order = _safe_wait_for_value(
            page,
            """() => {
                function findAllCards(root) {
                    const cards = [];
                    const c = root.querySelectorAll('foxess-overview-card');
                    cards.push(...c);
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) {
                            cards.push(...findAllCards(el.shadowRoot));
                        }
                    }
                    return cards;
                }
                const cards = findAllCards(document);
                if (cards.length < 2) return null;
                const card = cards[1];
                if (!card || !card.shadowRoot) return null;
                const nodes = card.shadowRoot.querySelectorAll('.node');
                const types = [];
                for (const node of nodes) {
                    if (node.classList.contains('battery')) types.push('battery');
                    else if (node.classList.contains('solar')) types.push('solar');
                    else if (node.classList.contains('house')) types.push('house');
                    else if (node.classList.contains('grid')) types.push('grid');
                }
                return types.length > 0 ? types : null;
            }""",
            timeout=10000,
        )
        assert order is not None, "Second overview card not found"
        assert order == ["battery", "solar"], (
            f"Expected order ['battery', 'solar'], got {order}"
        )

    def test_default_config_renders_all_four_boxes(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """Card with no boxes config renders all four nodes in default order."""
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, load_kw=0.5)
        _robust_reload(page, settle_ms=2000)

        types = _safe_wait_for_value(
            page,
            f"""() => {{
                {_JS_FIND_OVERVIEW_CARD}
                const card = findCard(document);
                if (!card || !card.shadowRoot) return null;
                const nodes = card.shadowRoot.querySelectorAll('.node');
                if (nodes.length < 4) return null;
                const types = [];
                for (const node of nodes) {{
                    if (node.classList.contains('battery')) types.push('battery');
                    else if (node.classList.contains('solar')) types.push('solar');
                    else if (node.classList.contains('house')) types.push('house');
                    else if (node.classList.contains('grid')) types.push('grid');
                }}
                return types.length >= 4 ? types : null;
            }}""",
            timeout=10000,
        )
        assert types is not None, "Overview card not found"
        assert types == ["solar", "house", "grid", "battery"], (
            f"Expected order ['solar', 'house', 'grid', 'battery'], got {types}"
        )

    def test_render_survives_corrupted_boxes_config(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """Overview card degrades gracefully when boxes config is corrupted.

        Verifies the card's try/catch wrapper in _render() catches
        TypeErrors from malformed config (e.g. HA energy-dashboard
        patterns like flow_from/flow_to accidentally passed to our card).
        Before the fix, corrupted internal state could produce uncaught
        TypeErrors like ``t.flow_from is undefined`` that crash the card.
        """
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, load_kw=0.5)
        _robust_reload(page, settle_ms=2000)
        assert _find_card(page, "foxess-overview-card"), "Overview card not found"

        js_errors: list[str] = []
        page.on("pageerror", lambda exc: js_errors.append(str(exc)))

        # Corrupt the card's internal _boxes to simulate a state where
        # box entries have unexpected shape (e.g. from energy-dashboard
        # config patterns).  Before the fix, this would produce an
        # uncaught TypeError when _renderBox tries to access box.type
        # on an entry that has flow_from instead.
        render_result = _safe_evaluate(
            page,
            f"""() => {{
                {_JS_FIND_OVERVIEW_CARD}
                var card = findCard(document);
                if (!card) return 'card_not_found';
                card._boxes = [
                    {{ type: 'solar' }},
                    {{ flow_from: ['sensor.test'] }},
                    null,
                    undefined,
                ];
                try {{
                    card._render();
                    return 'ok';
                }} catch (e) {{
                    return 'error: ' + e.message;
                }}
            }}""",
        )

        # The card's _render() must not throw — it should handle
        # corrupted box entries gracefully.
        assert render_result == "ok", f"Overview card _render() threw: {render_result}"

        # The card should still show ha-card (graceful degradation)
        has_card = _safe_wait_for_value(
            page,
            f"""() => {{
                {_JS_FIND_OVERVIEW_CARD}
                const card = findCard(document);
                if (!card || !card.shadowRoot) return false;
                return !!card.shadowRoot.querySelector('ha-card');
            }}""",
            timeout=10000,
        )
        assert has_card, (
            "Overview card should render ha-card even with corrupted config"
        )

        assert not js_errors, (
            f"JavaScript errors during overview card render: {js_errors}"
        )

    def test_shows_soc(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """Battery SoC is displayed."""
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=75)
        _robust_reload(page)
        soc = page.locator(OverviewCard.BATTERY_SOC)
        if soc.count() > 0:
            _wait_for_card_text(page, soc, "75")
            text = soc.first.text_content() or ""
            assert "75" in text or "%" in text

    def test_house_load_never_greyed(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """House node should not be greyed out even at very low load."""
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, load_kw=0.003)
        _robust_reload(page, settle_ms=2000)
        house = page.locator(OverviewCard.HOUSE_NODE)
        if house.count() > 0:
            classes = house.get_attribute("class") or ""
            assert "inactive" not in classes

    def test_data_source_badge_matches_mode(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
        data_source: str,
    ) -> None:
        """Data source badge reflects the active data path (cloud only)."""
        if connection_mode != "cloud":
            pytest.skip("data source badge is cloud-specific")
        assert foxess_sim is not None
        foxess_sim.set(soc=80, solar_kw=0, load_kw=0.5)
        start, end = tight_window(10)
        ha_e2e.call_service(
            "foxess_control",
            "smart_discharge",
            {"start_time": start, "end_time": end, "min_soc": 30},
        )
        ha_e2e.wait_for_state(
            "sensor.foxess_smart_operations",
            "discharging",
            timeout_s=120,
            fatal_states=FATAL_FOR_ACTIVE,
        )
        # WS needs time to: web login → discover plantId → connect
        # WS → receive first message → coordinator sets data_source.
        ha_e2e.wait_for_attribute(
            "sensor.foxess_solar_power",
            "data_source",
            data_source,
            timeout_s=90,
        )
        _robust_reload(page)

        badge_text = _safe_wait_for_value(
            page,
            """() => {
                function findCard(root) {
                    const c = root.querySelector(
                        'foxess-overview-card'
                    );
                    if (c) return c;
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) {
                            const f = findCard(el.shadowRoot);
                            if (f) return f;
                        }
                    }
                    return null;
                }
                const card = findCard(document);
                if (!card || !card.shadowRoot) return null;
                const badge = card.shadowRoot.querySelector(
                    '.data-source'
                );
                return badge ? badge.textContent : null;
            }""",
            timeout=10000,
        )
        expected = data_source.upper()
        assert badge_text is not None and badge_text.startswith(expected), (
            f"Badge shows '{badge_text}', expected to start with '{expected}'"
        )

    def test_normal_api_age_is_not_flagged_stale(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        data_source: str,
        connection_mode: str,
    ) -> None:
        """A healthy API install must look live between polls.

        This test previously asserted the opposite — that the badge went
        stale once data aged past 30 s. That threshold was the defect: the
        REST poll runs every 300 s, so a perfectly healthy install rendered
        the stale badge for roughly 90% of every interval, which trained
        users to ignore it. Production report 2026-08-27: a user could not
        tell a genuinely disconnected dashboard ("API - 45m") from the
        "API - 2m" it showed the rest of the time.

        Thresholds are now anchored to each source's cadence (WS 60 s,
        REST 900 s = three missed polls). Boundary conditions and the
        disconnected-frontend treatment are covered without wall-clock
        waiting in ``tests/test_overview_card_stale.py``, which drives the
        shipped card in a real Chromium DOM.
        """
        if connection_mode != "cloud":
            pytest.skip("data freshness badge is cloud-specific")
        if data_source != "api":
            pytest.skip("staleness indicator only relevant for API mode")
        assert foxess_sim is not None
        foxess_sim.set(soc=80, solar_kw=0, load_kw=0.5)
        ha_e2e.wait_for_attribute(
            "sensor.foxess_solar_power",
            "data_source",
            "api",
            timeout_s=60,
        )
        _robust_reload(page)
        # Genuinely time-dependent: card JS compares Date.now() to
        # last_updated — data must physically age past the 10s threshold.
        page.wait_for_timeout(32000)
        _robust_reload(page)

        badge_info = _safe_wait_for_value(
            page,
            """() => {
                function findCard(root) {
                    const c = root.querySelector('foxess-overview-card');
                    if (c) return c;
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) {
                            const f = findCard(el.shadowRoot);
                            if (f) return f;
                        }
                    }
                    return null;
                }
                const card = findCard(document);
                if (!card || !card.shadowRoot) return null;
                const badge = card.shadowRoot.querySelector('.data-source');
                if (!badge) return null;
                const haCard = card.shadowRoot.querySelector('ha-card');
                const banner = card.shadowRoot.querySelector('.stale-banner');
                return {
                    text: badge.textContent,
                    classes: badge.className,
                    cardClasses: haCard ? (haCard.getAttribute('class') || '') : null,
                    banner: banner ? banner.textContent.trim() : null,
                };
            }""",
            timeout=10000,
        )
        assert badge_info is not None, "data-source badge not found"
        assert "stale" not in badge_info["classes"], (
            f"32s of age is normal for a 300s poll interval, so the badge "
            f"must not cry stale, got: {badge_info}"
        )
        assert "API" in badge_info["text"], (
            f"Badge should contain 'API', got: {badge_info['text']}"
        )
        assert badge_info["cardClasses"] is not None
        assert "stale" not in badge_info["cardClasses"], (
            f"a healthy card must not be dimmed, got: {badge_info['cardClasses']}"
        )
        assert badge_info["banner"] is None, (
            f"a healthy card must show no stale banner, got: {badge_info['banner']!r}"
        )

    def test_pv_values_consistent_with_solar_total(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        data_source: str,
        connection_mode: str,
    ) -> None:
        """PV1 + PV2 ≈ solar total on overview card (cloud only)."""
        if connection_mode != "cloud":
            pytest.skip("PV1/PV2 entities don't exist in entity mode")
        assert foxess_sim is not None
        # PV sensors are disabled by default — enable them and reload.
        for eid in ("sensor.foxess_pv1_power", "sensor.foxess_pv2_power"):
            ha_e2e.enable_entity(eid)
        foxess_sim.set(soc=80, solar_kw=3.0, load_kw=0.5)
        ha_e2e.reload_integration()
        ha_e2e.wait_for_numeric_state(
            "sensor.foxess_solar_power", "ge", 2.5, timeout_s=120
        )
        _robust_reload(page, settle_ms=3000)

        # Extract solar node text from deep shadow DOM.
        #
        # Gate the wait on the OBSERVABLE we assert on — a *parseable*
        # numeric solar value and PV detail — not merely on the solar
        # node existing.  After ``_robust_reload`` the card renders its
        # structure immediately, but the browser's ``hass.states`` may
        # not yet carry the fresh ``sensor.foxess_solar_power`` value, so
        # ``_formatKw(null)`` paints the ``—`` placeholder for a beat.
        # The backend-sensor wait above (``wait_for_numeric_state``) gates
        # on the wrong thing: it confirms the *sensor* crossed 2.5, not
        # that the *card frontend* re-rendered with it.  Returning ``null``
        # here keeps ``wait_for_function`` polling until the rendered text
        # parses with the same ``W|kW`` pattern ``_parse_power_kw`` uses —
        # eliminating the ``Cannot parse power from '—'`` race (C-031).
        solar_texts = _safe_wait_for_value(
            page,
            """() => {
                function findCard(root) {
                    const card = root.querySelector(
                        'foxess-overview-card'
                    );
                    if (card) return card;
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) {
                            const found = findCard(el.shadowRoot);
                            if (found) return found;
                        }
                    }
                    return null;
                }
                const card = findCard(document);
                if (!card || !card.shadowRoot) return null;
                const sr = card.shadowRoot;
                const solar = sr.querySelector('.node.solar');
                if (!solar) return null;
                const value = solar.querySelector('.node-value');
                const sub = solar.querySelector('.node-sub');
                const total = value ? value.textContent : null;
                const detail = sub ? sub.textContent : null;
                // Mirror _parse_power_kw's pattern: keep polling until the
                // card shows a real power value (not the '—' placeholder)
                // and the PV detail is populated.
                const powerRe = /[\\d.]+\\s*(kW|W)/;
                if (!total || !powerRe.test(total)) return null;
                if (!detail || !powerRe.test(detail)) return null;
                return { total, detail };
            }""",
            timeout=30000,
        )
        assert solar_texts, "Solar node never rendered a parseable value"
        assert solar_texts["total"], "Solar total not displayed"

        assert solar_texts["detail"], "PV detail not displayed"
        total_kw = _parse_power_kw(solar_texts["total"])
        pv_parts = solar_texts["detail"].split("·")
        pv_sum = sum(_parse_power_kw(part) for part in pv_parts)
        assert abs(pv_sum - total_kw) < 0.15, (
            f"PV sum {pv_sum:.3f} kW != solar total {total_kw:.3f} kW"
        )


# ---------------------------------------------------------------------------
# Control card tests
# ---------------------------------------------------------------------------


class TestControlCard:
    def test_card_renders(self, page: Page) -> None:
        """Control card is present on the dashboard."""
        assert _find_card(page, "foxess-control-card")

    def test_soc_displayed(self, page: Page) -> None:
        """SoC percentage is shown in the header."""
        soc = page.locator(ControlCard.SOC_TEXT)
        if soc.count() > 0:
            text = soc.text_content() or ""
            assert "%" in text

    def test_progress_hidden_when_idle(self, page: Page) -> None:
        """No progress section when no session is active."""
        progress = page.locator(ControlCard.PROGRESS_SECTION)
        # Should either not exist or not be visible
        assert progress.count() == 0 or not progress.is_visible()

    def test_progress_visible_during_discharge(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        data_source: str,
        connection_mode: str,
    ) -> None:
        """Progress section appears during active discharge."""
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=80, load_kw=0.5)
        start, end = tight_window(10)
        ha_e2e.call_service(
            "foxess_control",
            "smart_discharge",
            {"start_time": start, "end_time": end, "min_soc": 30},
        )
        ha_e2e.wait_for_state(
            "sensor.foxess_smart_operations",
            "discharging",
            timeout_s=120,
            fatal_states=FATAL_FOR_ACTIVE,
        )
        _robust_reload(page, settle_ms=3000)

        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(SCREENSHOT_DIR / "discharge-progress.png"))

        # Poll until the card renders a progress section — the card
        # may take several seconds to re-render after discharge starts,
        # especially in the WS data-source variant.
        _safe_wait_for_value(
            page,
            """() => {
                function findCard(root) {
                    const card = root.querySelector('foxess-control-card');
                    if (card) return card;
                    for (const child of root.querySelectorAll('*')) {
                        if (child.shadowRoot) {
                            const found = findCard(child.shadowRoot);
                            if (found) return found;
                        }
                    }
                    return null;
                }
                const card = findCard(document);
                if (!card || !card.shadowRoot) return false;
                return !!card.shadowRoot.querySelector('.progress-section');
            }""",
            timeout=30000,
        )

    def test_schedule_horizon_during_discharge(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """Schedule horizon attribute is set and marker renders on card."""
        if connection_mode != "cloud":
            pytest.skip("progressive schedule extension is cloud-adapter only")
        # SoC=55/min=30 gives ~15 min discharge at max power (no deferral)
        # but horizon = 15/1.5 = ~10 min < 12 min window (marker visible).
        assert foxess_sim is not None
        set_inverter_state("cloud", foxess_sim, ha_e2e, soc=55, solar_kw=0, load_kw=0.5)
        ha_e2e.wait_for_numeric_state(
            "sensor.foxess_battery_soc", "le", 56, timeout_s=120
        )
        start, end = tight_window(12)
        ha_e2e.call_service(
            "foxess_control",
            "smart_discharge",
            {"start_time": start, "end_time": end, "min_soc": 30},
        )
        ha_e2e.wait_for_state(
            "sensor.foxess_smart_operations",
            "discharging",
            timeout_s=120,
            fatal_states=FATAL_FOR_ACTIVE,
        )

        # Wait for the first listener tick to set the horizon
        # (apply_mode runs on power adjustments, ~60s tick interval)
        import time as _time

        deadline = _time.monotonic() + 90
        horizon = None
        while _time.monotonic() < deadline:
            attrs = ha_e2e.get_attributes("sensor.foxess_smart_operations")
            horizon = attrs.get("discharge_schedule_horizon")
            if horizon:
                break
            _time.sleep(2)
        assert horizon, "discharge_schedule_horizon not set within 90s"
        assert "T" in horizon, f"Expected ISO timestamp, got: {horizon}"

        # Verify the horizon is between now and the session end
        end_time = attrs.get("discharge_end_time")
        assert horizon < end_time, (
            f"Horizon {horizon} should be before session end {end_time}"
        )

        # Verify the marker renders on the card
        _robust_reload(page)

        has_marker = _safe_wait_for_value(
            page,
            """() => {
                function findCard(root) {
                    const card = root.querySelector(
                        'foxess-control-card'
                    );
                    if (card) return card;
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) {
                            const f = findCard(el.shadowRoot);
                            if (f) return f;
                        }
                    }
                    return null;
                }
                const card = findCard(document);
                if (!card || !card.shadowRoot) return null;
                const marker = card.shadowRoot.querySelector(
                    '.horizon-marker'
                );
                if (!marker) return null;
                return {
                    left: marker.style.left,
                    visible: marker.offsetWidth > 0,
                };
            }""",
            timeout=10000,
        )
        assert has_marker, "Horizon marker not found in control card"
        assert has_marker["left"], "Horizon marker has no position"

    def test_show_cancel_false_hides_button(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """Cancel button hidden when card config has show_cancel: false (D-039)."""
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=80, load_kw=0.5)
        start, end = tight_window(10)
        ha_e2e.call_service(
            "foxess_control",
            "smart_discharge",
            {"start_time": start, "end_time": end, "min_soc": 30},
        )
        ha_e2e.wait_for_state(
            "sensor.foxess_smart_operations",
            "discharging",
            timeout_s=120,
            fatal_states=FATAL_FOR_ACTIVE,
        )
        _robust_reload(page, settle_ms=3000)

        has_cancel = _safe_wait_for_value(
            page,
            """() => {
                function findCard(root) {
                    const card = root.querySelector('foxess-control-card');
                    if (card) return card;
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) {
                            const f = findCard(el.shadowRoot);
                            if (f) return f;
                        }
                    }
                    return null;
                }
                const card = findCard(document);
                if (!card || !card.shadowRoot) return null;
                const btn = card.shadowRoot.querySelector('.cancel');
                return btn !== null;
            }""",
            timeout=15000,
        )
        assert has_cancel is True, "Cancel button should be visible by default"

        _safe_evaluate(
            page,
            """() => {
                function findCard(root) {
                    const card = root.querySelector('foxess-control-card');
                    if (card) return card;
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) {
                            const f = findCard(el.shadowRoot);
                            if (f) return f;
                        }
                    }
                    return null;
                }
                const card = findCard(document);
                if (card) {
                    card.setConfig({...card._config, show_cancel: false});
                    card._render();
                }
            }""",
        )

        no_cancel = _safe_wait_for_value(
            page,
            """() => {
                function findCard(root) {
                    const card = root.querySelector('foxess-control-card');
                    if (card) return card;
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) {
                            const f = findCard(el.shadowRoot);
                            if (f) return f;
                        }
                    }
                    return null;
                }
                const card = findCard(document);
                if (!card || !card.shadowRoot) return false;
                return card.shadowRoot.querySelector('.cancel') === null;
            }""",
            timeout=5000,
        )
        assert no_cancel is True, (
            "Cancel button should be hidden when show_cancel: false"
        )

    def test_charge_section_title_distinguishes_scheduled_deferred_active(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """Charge section title distinguishes scheduled/deferred/active (C-020).

        Regression for user report: "the smart card on the dashboard says
        'charge scheduled' 'starts in 1m' despite the start time being
        over an hour ago -- shouldn't it say it is deferred?"

        The discharge side has 4 labels (Discharge Scheduled / Discharge
        Deferred / Discharge Suspended / Smart Discharge); the charge
        side only had 2 (Charge Scheduled / Smart Charge), conflating
        pre-window "scheduled" with within-window "deferred" phases.
        Users could not distinguish these genuinely-different states
        from the UI alone -- violating C-020 (operational transparency).

        Rather than drive a full deferred session (timing-sensitive), we
        inject a synthetic ``sensor.foxess_smart_operations`` state into
        the card's ``_hass`` and call ``_render()`` directly.  This
        exercises the exact JS branch that produces the section title
        for each of the three phases.
        """
        # Card must be present.  No session is required -- the test
        # synthesizes one by injecting attributes directly.
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, load_kw=0.5)
        _robust_reload(page, settle_ms=3000)
        assert _find_card(page, "foxess-control-card")

        def section_title_for_phase(phase: str) -> str | None:
            """Inject a charge-active state with the given phase and return
            the rendered section title (or None)."""
            result = _safe_evaluate(
                page,
                """(phase) => {
                    function findCard(root) {
                        const card = root.querySelector(
                            'foxess-control-card'
                        );
                        if (card) return card;
                        for (const el of root.querySelectorAll('*')) {
                            if (el.shadowRoot) {
                                const f = findCard(el.shadowRoot);
                                if (f) return f;
                            }
                        }
                        return null;
                    }
                    const card = findCard(document);
                    if (!card || !card._hass) return null;
                    const opsId = card._resolve('operations_entity');
                    const orig = card._hass.states[opsId] || {
                        state: 'deferred',
                        attributes: {},
                    };
                    // Minimal synthetic charge-active attrs.  Window is
                    // 11:00-14:00 (arbitrary -- only charge_start_time
                    // matters, and the card only uses it for a future
                    // pre-window check if added).
                    const origAttrs = orig.attributes || {};
                    const synth = {
                        ...origAttrs,
                        charge_active: true,
                        charge_phase: phase,
                        charge_target_soc: 90,
                        charge_current_soc: 70,
                        charge_window: '11:00 – 13:59',
                        charge_remaining: '',
                        charge_power_w: phase === 'charging' ? 5000 : 0,
                        charge_start_time: '2026-04-24T11:00:00+10:00',
                        charge_end_time: '2026-04-24T13:59:00+10:00',
                    };
                    card._hass = {
                        ...card._hass,
                        states: {
                            ...card._hass.states,
                            [opsId]: {
                                ...orig,
                                state: phase,
                                attributes: synth,
                            },
                        },
                    };
                    card._render();
                    const charge = card.shadowRoot.querySelector(
                        '.section.charge'
                    );
                    if (!charge) return null;
                    const title = charge.querySelector('.section-title');
                    return title ? title.textContent.trim() : null;
                }""",
                phase,
            )
            return result if isinstance(result, str) or result is None else str(result)

        scheduled = section_title_for_phase("scheduled")
        deferred = section_title_for_phase("deferred")
        charging = section_title_for_phase("charging")

        # All three labels must exist and be distinct.  The bug was that
        # "scheduled" and "deferred" both mapped to "Charge Scheduled".
        assert scheduled, "No section title rendered for phase='scheduled'"
        assert deferred, "No section title rendered for phase='deferred'"
        assert charging, "No section title rendered for phase='charging'"

        assert scheduled != deferred, (
            f"'scheduled' and 'deferred' produce the same section title "
            f"({scheduled!r} == {deferred!r}) -- card conflates two "
            f"genuinely-different states, violating C-020"
        )
        assert deferred != charging, (
            f"'deferred' and 'charging' produce the same section title "
            f"({deferred!r} == {charging!r})"
        )

    def test_clamp_split_power_row_renders_when_export_limit_configured(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """UX #8: with ``discharge_grid_export_limit_w`` set, the
        discharge power row splits into ``inverter kW / export kW``.

        Exercises the card JS render branch directly via synthetic
        attribute injection — the observable contract is that
        ``.inverter-power`` AND ``.export-power`` spans both exist
        when an export limit is configured.
        """
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, load_kw=0.5)
        _robust_reload(page, settle_ms=3000)
        assert _find_card(page, "foxess-control-card")

        raw = _safe_evaluate(
            page,
            """() => {
                function findCard(root) {
                    const card = root.querySelector('foxess-control-card');
                    if (card) return card;
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) {
                            const f = findCard(el.shadowRoot);
                            if (f) return f;
                        }
                    }
                    return null;
                }
                const card = findCard(document);
                if (!card || !card._hass) return { no_card: true };
                const opsId = card._resolve('operations_entity');
                const orig = card._hass.states[opsId] || {
                    state: 'discharging',
                    attributes: {},
                };
                const synth = {
                    ...(orig.attributes || {}),
                    discharge_active: true,
                    discharge_power_w: 8900,
                    discharge_min_soc: 30,
                    discharge_current_soc: 70,
                    discharge_window: '18:00 – 18:30',
                    discharge_remaining: '20m',
                    discharge_grid_export_limit_w: 5000,
                    discharge_clamp_active: false,
                };
                card._hass = {
                    ...card._hass,
                    states: {
                        ...card._hass.states,
                        [opsId]: {
                            ...orig,
                            state: 'discharging',
                            attributes: synth,
                        },
                    },
                };
                card._render();
                const shadow = card.shadowRoot;
                const inv = shadow?.querySelector('.inverter-power');
                const exp = shadow?.querySelector('.export-power');
                return {
                    has_inv: !!inv,
                    has_exp: !!exp,
                    exp_text: exp ? exp.textContent : null,
                    inv_text: inv ? inv.textContent : null,
                    exp_classes: exp ? exp.className : null,
                };
            }""",
        )
        result: dict[str, object] = dict(raw) if isinstance(raw, dict) else {}
        assert not result.get("no_card"), "control card not found"
        assert result["has_inv"], "inverter-power span missing"
        assert result["has_exp"], "export-power span missing"
        exp_text = str(result.get("exp_text") or "")
        exp_classes = str(result.get("exp_classes") or "")
        # The formatted power uses "kW" suffix for >= 1000 W.
        assert "5" in exp_text, (
            f"export-power text missing expected 5 kW value: {exp_text!r}"
        )
        # With clamp inactive, class should not include clamp-active.
        assert "clamp-active" not in exp_classes

    def test_clamp_active_class_toggles_with_attribute(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """UX #8: ``.clamp-active`` class + ``mdi:fence`` icon appear
        iff ``discharge_clamp_active`` is true.

        Render the card twice via synthetic injection — once with the
        attribute false, once with it true — and verify the DOM
        reflects the attribute in both directions.
        """
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, load_kw=0.5)
        _robust_reload(page, settle_ms=3000)
        assert _find_card(page, "foxess-control-card")
        # The card element exists, but ``render_with`` mutates ``card._hass``
        # and calls ``_render()`` directly — so HA must have wired the initial
        # ``_hass`` in first.  Without this gate the eval can run against a
        # not-yet-hass-ready card and return ``{no_card: true}``, which then
        # KeyErrors on ``result["has_clamp_active"]`` (flaky on slow/loaded CI).
        _wait_for_card_hass(page, "foxess-control-card")

        def render_with(clamp_active: bool) -> dict[str, bool]:
            result = _safe_evaluate(
                page,
                """(clampActive) => {
                    function findCard(root) {
                        const card = root.querySelector('foxess-control-card');
                        if (card) return card;
                        for (const el of root.querySelectorAll('*')) {
                            if (el.shadowRoot) {
                                const f = findCard(el.shadowRoot);
                                if (f) return f;
                            }
                        }
                        return null;
                    }
                    const card = findCard(document);
                    if (!card || !card._hass) return { no_card: true };
                    const opsId = card._resolve('operations_entity');
                    const orig = card._hass.states[opsId] || {
                        state: 'discharging',
                        attributes: {},
                    };
                    const synth = {
                        ...(orig.attributes || {}),
                        discharge_active: true,
                        discharge_power_w: 8900,
                        discharge_min_soc: 30,
                        discharge_current_soc: 70,
                        discharge_window: '18:00 – 18:30',
                        discharge_remaining: '20m',
                        discharge_grid_export_limit_w: 5000,
                        discharge_clamp_active: clampActive,
                    };
                    card._hass = {
                        ...card._hass,
                        states: {
                            ...card._hass.states,
                            [opsId]: {
                                ...orig,
                                state: 'discharging',
                                attributes: synth,
                            },
                        },
                    };
                    card._render();
                    const shadow = card.shadowRoot;
                    const exp = shadow?.querySelector('.export-power');
                    const icon = shadow?.querySelector('.clamp-icon');
                    return {
                        has_clamp_active: !!(
                            exp && exp.classList.contains('clamp-active')
                        ),
                        has_icon: !!icon,
                    };
                }""",
                clamp_active,
            )
            return dict(result) if isinstance(result, dict) else {}

        inactive = render_with(False)
        active = render_with(True)
        assert inactive and active, "control card not found"
        assert not inactive["has_clamp_active"], (
            "clamp-active class should be absent when attribute is false"
        )
        assert not inactive["has_icon"], (
            "clamp-icon should be absent when attribute is false"
        )
        assert active["has_clamp_active"], (
            "clamp-active class should be present when attribute is true"
        )
        assert active["has_icon"], "clamp-icon should be present when attribute is true"

    def test_safety_floor_row_appears_when_tracked(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """UX #6: a ``safety_floor`` row renders when
        ``discharge_safety_floor_w > 0``.

        The floor derives from tracked peak consumption × 1.5 (C-001).
        When no peak has been sampled yet the attribute is 0 and no
        row should appear; once non-zero, the row renders.  An
        upward-arrow icon appears when paced power is *below* the
        floor — the informative case where the floor is actively
        raising the target.
        """
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, load_kw=0.5)
        _robust_reload(page, settle_ms=3000)
        assert _find_card(page, "foxess-control-card")

        def render_with(floor_w: float, paced_w: float | None) -> dict[str, object]:
            raw = _safe_evaluate(
                page,
                """([floorW, pacedW]) => {
                    function findCard(root) {
                        const card = root.querySelector('foxess-control-card');
                        if (card) return card;
                        for (const el of root.querySelectorAll('*')) {
                            if (el.shadowRoot) {
                                const f = findCard(el.shadowRoot);
                                if (f) return f;
                            }
                        }
                        return null;
                    }
                    const card = findCard(document);
                    if (!card || !card._hass) return { no_card: true };
                    const opsId = card._resolve('operations_entity');
                    const orig = card._hass.states[opsId] || {
                        state: 'discharging',
                        attributes: {},
                    };
                    const synth = {
                        ...(orig.attributes || {}),
                        discharge_active: true,
                        discharge_power_w: 3000,
                        discharge_min_soc: 30,
                        discharge_current_soc: 70,
                        discharge_window: '18:00 – 18:30',
                        discharge_remaining: '20m',
                        discharge_safety_floor_w: floorW,
                        discharge_paced_target_w: pacedW,
                    };
                    card._hass = {
                        ...card._hass,
                        states: {
                            ...card._hass.states,
                            [opsId]: {
                                ...orig,
                                state: 'discharging',
                                attributes: synth,
                            },
                        },
                    };
                    card._render();
                    const shadow = card.shadowRoot;
                    const rows = Array.from(
                        shadow.querySelectorAll('.section.discharge .detail-row')
                    );
                    const safetyLabel = (card._t('safety_floor') || '').trim();
                    let floorRow = null;
                    for (const row of rows) {
                        const lbl = row.querySelector('.detail-label');
                        if (lbl && (lbl.textContent || '').trim() === safetyLabel) {
                            floorRow = row;
                            break;
                        }
                    }
                    const icon = floorRow
                        ? floorRow.querySelector('.floor-active-hint')
                        : null;
                    return {
                        has_row: !!floorRow,
                        has_icon: !!icon,
                    };
                }""",
                [floor_w, paced_w],
            )
            return dict(raw) if isinstance(raw, dict) else {}

        # Zero floor — no row.
        zero = render_with(0.0, None)
        assert zero and not zero.get("no_card")
        assert not zero["has_row"], "safety_floor row must not render when floor is 0"
        # Non-zero floor with paced above — row renders, no arrow.
        above = render_with(1500.0, 3000.0)
        assert above["has_row"], "safety_floor row should render when floor > 0"
        assert not above["has_icon"], (
            "floor-active-hint arrow should be absent when paced >= floor"
        )
        # Paced below floor — arrow indicates active clamping.
        below = render_with(1500.0, 800.0)
        assert below["has_row"]
        assert below["has_icon"], (
            "floor-active-hint arrow should be present when paced < floor"
        )

    def test_safety_floor_row_is_expandable_and_shows_peak(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """The safety-floor row is click-expandable and the tip
        includes the formatted peak consumption (so users can see
        where the number came from).

        C-020 (operational transparency): hover tooltips are
        invisible on mobile; the expand-on-click pattern makes
        the explanation discoverable on any viewport.
        """
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, load_kw=0.5)
        _robust_reload(page, settle_ms=3000)
        assert _find_card(page, "foxess-control-card")

        raw = _safe_evaluate(
            page,
            """() => {
                function findCard(root) {
                    const card = root.querySelector('foxess-control-card');
                    if (card) return card;
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) {
                            const f = findCard(el.shadowRoot);
                            if (f) return f;
                        }
                    }
                    return null;
                }
                const card = findCard(document);
                if (!card || !card._hass) return { no_card: true };
                const opsId = card._resolve('operations_entity');
                const orig = card._hass.states[opsId] || {
                    state: 'discharging',
                    attributes: {},
                };
                const synth = {
                    ...(orig.attributes || {}),
                    discharge_active: true,
                    discharge_power_w: 3000,
                    discharge_min_soc: 30,
                    discharge_current_soc: 70,
                    discharge_window: '18:00 – 18:30',
                    discharge_remaining: '20m',
                    discharge_safety_floor_w: 1500,
                    discharge_paced_target_w: 3000,
                    discharge_peak_consumption_kw: 1.0,
                };
                card._hass = {
                    ...card._hass,
                    states: {
                        ...card._hass.states,
                        [opsId]: {
                            ...orig,
                            state: 'discharging',
                            attributes: synth,
                        },
                    },
                };
                card._render();
                const shadow = card.shadowRoot;
                const sel =
                    '.section.discharge .detail-row.has-tip'
                    + '[data-tip-key="safety_floor"]';
                const row = shadow.querySelector(sel);
                if (!row) return { no_row: true };
                const tipBefore = row.querySelector('.detail-tip');
                const beforeExpanded = row.classList.contains('expanded');
                // Simulate a click — click handler toggles expanded class.
                row.click();
                const afterExpanded = row.classList.contains('expanded');
                return {
                    has_row: true,
                    has_tip_element: !!tipBefore,
                    tip_text: tipBefore ? tipBefore.textContent.trim() : null,
                    expanded_before: beforeExpanded,
                    expanded_after: afterExpanded,
                };
            }""",
        )
        result: dict[str, object] = dict(raw) if isinstance(raw, dict) else {}
        assert not result.get("no_card"), "control card not found"
        assert not result.get("no_row"), "expandable safety_floor row missing"
        assert result["has_tip_element"], "detail-tip element not rendered"
        tip = str(result.get("tip_text") or "")
        # Peak = 1.0 kW (injected); _formatPower renders it as "1 kW"
        # (integer kW is displayed without trailing zeros).  The tip
        # must include the formatted peak so the user sees where the
        # safety-floor number came from.
        assert "1 kW" in tip or "1.0 kW" in tip or "1000" in tip, (
            f"expected formatted peak value in tip, got: {tip!r}"
        )
        # Click toggles expansion.
        assert result["expanded_before"] is False
        assert result["expanded_after"] is True, (
            "clicking the row should expand the tip"
        )

    def test_discharge_deferred_reason_renders_when_attribute_present(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """UX #4: ``discharge_deferred_reason`` renders as a wide
        row when present.  Reproduces the user's primary complaint
        that 'deferred' with no explanation is opaque — the reason
        text (populated by ``_explain_discharge_deferral()``) should
        surface directly on the card.
        """
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, load_kw=0.5)
        _robust_reload(page, settle_ms=3000)
        assert _find_card(page, "foxess-control-card")

        reason = "Feed-in limit reached — holding until more solar is available"
        raw = _safe_evaluate(
            page,
            """(reason) => {
                function findCard(root) {
                    const card = root.querySelector('foxess-control-card');
                    if (card) return card;
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) {
                            const f = findCard(el.shadowRoot);
                            if (f) return f;
                        }
                    }
                    return null;
                }
                const card = findCard(document);
                if (!card || !card._hass) return { no_card: true };
                const opsId = card._resolve('operations_entity');
                const orig = card._hass.states[opsId] || {
                    state: 'deferred',
                    attributes: {},
                };
                const synth = {
                    ...(orig.attributes || {}),
                    discharge_active: true,
                    discharge_power_w: 0,
                    discharge_min_soc: 30,
                    discharge_current_soc: 70,
                    discharge_window: '18:00 – 18:30',
                    discharge_remaining: '',
                    discharge_deferred_reason: reason,
                };
                card._hass = {
                    ...card._hass,
                    states: {
                        ...card._hass.states,
                        [opsId]: {
                            ...orig,
                            state: 'deferred',
                            attributes: synth,
                        },
                    },
                };
                card._render();
                const shadow = card.shadowRoot;
                const wrap = shadow.querySelector(
                    '.section.discharge .detail-value-wrap'
                );
                return {
                    has_row: !!wrap,
                    text: wrap ? wrap.textContent.trim() : null,
                };
            }""",
            reason,
        )
        result: dict[str, object] = dict(raw) if isinstance(raw, dict) else {}
        assert not result.get("no_card"), "control card not found"
        assert result["has_row"], "detail-value-wrap row should render"
        assert reason in str(result.get("text") or ""), (
            f"deferred reason text missing: {result.get('text')!r}"
        )

    def test_charge_deferred_reason_renders_when_attribute_present(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """UX #4: ``charge_deferred_reason`` renders on the charge
        section when present — mirror of the discharge test.
        """
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, load_kw=0.5)
        _robust_reload(page, settle_ms=3000)
        assert _find_card(page, "foxess-control-card")

        reason = "Paused — solar forecast exceeds target"
        raw = _safe_evaluate(
            page,
            """(reason) => {
                function findCard(root) {
                    const card = root.querySelector('foxess-control-card');
                    if (card) return card;
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) {
                            const f = findCard(el.shadowRoot);
                            if (f) return f;
                        }
                    }
                    return null;
                }
                const card = findCard(document);
                if (!card || !card._hass) return { no_card: true };
                const opsId = card._resolve('operations_entity');
                const orig = card._hass.states[opsId] || {
                    state: 'deferred',
                    attributes: {},
                };
                const synth = {
                    ...(orig.attributes || {}),
                    charge_active: true,
                    charge_phase: 'deferred',
                    charge_target_soc: 90,
                    charge_current_soc: 70,
                    charge_window: '11:00 – 13:59',
                    charge_remaining: '',
                    charge_power_w: 0,
                    charge_deferred_reason: reason,
                };
                card._hass = {
                    ...card._hass,
                    states: {
                        ...card._hass.states,
                        [opsId]: {
                            ...orig,
                            state: 'deferred',
                            attributes: synth,
                        },
                    },
                };
                card._render();
                const shadow = card.shadowRoot;
                const wrap = shadow.querySelector(
                    '.section.charge .detail-value-wrap'
                );
                return {
                    has_row: !!wrap,
                    text: wrap ? wrap.textContent.trim() : null,
                };
            }""",
            reason,
        )
        result: dict[str, object] = dict(raw) if isinstance(raw, dict) else {}
        assert not result.get("no_card"), "control card not found"
        assert result["has_row"], "detail-value-wrap row should render on charge"
        assert reason in str(result.get("text") or ""), (
            f"charge deferred reason text missing: {result.get('text')!r}"
        )


# ---------------------------------------------------------------------------
# Control-card staleness + cancel acknowledgement
#
# Production report (1.0.22-beta.5): a user cancelled a charge session, the
# cancel worked twice and the session stayed idle for 45 minutes, but their
# browser had stopped receiving updates and the card had no staleness
# indication at all — so they concluded cancel was broken.  Boundary
# conditions and per-source thresholds are covered without wall-clock
# waiting in ``tests/test_control_card_stale.py``; what needs real HA is
# that the *healthy* path is untouched and that cancel works end to end.
# ---------------------------------------------------------------------------


# Locate the control card through HA's nested shadow roots.
_FIND_CONTROL_CARD = """
function findCard(root) {
    const card = root.querySelector('foxess-control-card');
    if (card) return card;
    for (const el of root.querySelectorAll('*')) {
        if (el.shadowRoot) {
            const f = findCard(el.shadowRoot);
            if (f) return f;
        }
    }
    return null;
}
"""

# Report the card's staleness treatment and action-button state.  Reads
# *computed* style, so it fails if the CSS stops actually dimming anything.
_CONTROL_CARD_PROBE_BODY = (
    _FIND_CONTROL_CARD
    + """
const card = findCard(document);
if (!card || !card.shadowRoot) return null;
const r = card.shadowRoot;
const haCard = r.querySelector('ha-card');
const banner = r.querySelector('.stale-banner');
const content = r.querySelector('.content');
const notice = r.querySelector('.action-notice');
const socEl = r.querySelector('.soc-text');
const out = {
    stale: haCard ? haCard.classList.contains('stale') : null,
    banner: banner ? banner.textContent.trim() : null,
    contentOpacity: content ? getComputedStyle(content).opacity : null,
    contentFilter: content ? getComputedStyle(content).filter : null,
    notice: notice ? notice.textContent.trim() : null,
    soc: socEl ? socEl.textContent.trim() : null,
    buttons: Array.from(r.querySelectorAll('.action-btn')).map((b) => ({
        action: b.dataset.action || '',
        text: b.textContent.trim(),
        disabled: b.disabled === true || b.hasAttribute('disabled'),
    })),
};
"""
)


def _control_probe_expr(gate: str = "true") -> str:
    """A page function returning the control-card probe, or ``null`` until
    *gate* (a JS expression over ``out``) holds.

    The nullable form is what ``wait_for_condition`` needs: it polls until
    the predicate returns something truthy, so the gate expresses *what we
    are waiting for* while the returned probe is what we then assert on.
    """
    return "() => {" + _CONTROL_CARD_PROBE_BODY + f"return ({gate}) ? out : null;\n}}"


def _probe_control_card(page: Page) -> dict[str, Any]:
    raw = _safe_evaluate(page, _control_probe_expr())
    assert isinstance(raw, dict), f"control card not found in the DOM, got {raw!r}"
    return dict(raw)


def _button_state(probe: dict[str, Any], action: str) -> dict[str, Any] | None:
    for b in probe.get("buttons") or []:
        if b.get("action") == action:
            return dict(b)
    return None


class TestControlCardStaleness:
    """C-020: the user must be able to tell a frozen card from a live one."""

    def test_healthy_card_is_completely_normal(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """The regression guard that matters most: with a live connection
        and fresh data, nothing about the card changes — no banner, no
        dimming, and every control usable.
        """
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=70, load_kw=0.5)
        _robust_reload(page, settle_ms=3000)
        assert _find_card(page, "foxess-control-card")

        probe = _probe_control_card(page)
        assert probe["banner"] is None, (
            f"a healthy card must show no stale banner, got {probe['banner']!r}"
        )
        assert probe["stale"] is False, (
            f"a healthy card must not be marked stale: {probe!r}"
        )
        assert float(probe["contentOpacity"]) == 1.0, (
            f"healthy readings must be at full strength, got {probe!r}"
        )
        assert probe["contentFilter"] in (None, "none"), (
            f"healthy readings must not be desaturated, got {probe!r}"
        )
        assert probe["buttons"], "no action buttons rendered"
        for btn in probe["buttons"]:
            assert btn["disabled"] is False, (
                f"a healthy card must leave its controls usable, got {btn!r}"
            )

    def test_disconnected_frontend_freezes_the_controls_and_says_so(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """The production scenario, inside real HA.

        ``connected: false`` is pushed through the card's own ``hass``
        setter — the same property HA sets when the frontend loses its
        WebSocket — rather than by taking the browser context offline,
        which is session-scoped here and would poison sibling tests
        (C-031).  Everything else is the real card with real HA state.
        """
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=70, load_kw=0.5)
        _robust_reload(page, settle_ms=3000)
        assert _find_card(page, "foxess-control-card")

        _wait_for_card_hass(page, "foxess-control-card")

        # Hold the disconnect.  HA hands the card a new, connected ``hass``
        # on every state change, so setting it once can be undone before
        # the banner is read.
        _safe_evaluate(
            page,
            "() => {"
            + _FIND_CONTROL_CARD
            + """
            const card = findCard(document);
            const proto = Object.getPrototypeOf(card);
            const real = Object.getOwnPropertyDescriptor(proto, 'hass');
            Object.defineProperty(card, 'hass', {
                configurable: true,
                set(h) { real.set.call(this, {...h, connected: false}); },
            });
            card.hass = card._hass;
            // An ordinary update from HA must not bring the card back.
            card.hass = {...card._hass, connected: true};
            }""",
        )

        probe = wait_for_condition(
            page,
            _control_probe_expr("out.banner"),
            timeout_ms=10000,
            description="control card stale banner after disconnect",
        )
        assert "connect" in str(probe["banner"]).lower(), (
            "the banner must name the connection, not the inverter data, "
            f"got {probe['banner']!r}"
        )
        assert float(probe["contentOpacity"]) < 0.8, (
            f"a frozen card must be visibly dimmed, got {probe!r}"
        )
        assert probe["contentFilter"] not in (None, "none"), (
            f"a frozen card must be desaturated, got {probe!r}"
        )
        assert probe["buttons"], "no action buttons rendered"
        for btn in probe["buttons"]:
            assert btn["disabled"] is True, (
                f"a control that cannot reach HA must not look clickable, got {btn!r}"
            )

        # Not sticky: reconnecting must restore the card completely.
        _safe_evaluate(
            page,
            "() => {"
            + _FIND_CONTROL_CARD
            + """
            const card = findCard(document);
            if (card && card._hass) {
                delete card.hass;  // drop the hold; HA's updates apply again
                card.hass = {...card._hass, connected: true};
            }
            }""",
        )
        recovered = _probe_control_card(page)
        assert recovered["banner"] is None, (
            f"reconnecting must clear the banner, got {recovered['banner']!r}"
        )
        for btn in recovered["buttons"]:
            assert btn["disabled"] is False, (
                f"reconnecting must re-enable the controls, got {btn!r}"
            )
        assert recovered["soc"], "the card lost its readings on reconnect"

    def test_cancel_acknowledges_and_ends_the_session(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """Cancel still works end to end, and now says so immediately.

        The reported user could not tell "my click didn't register" from
        "it worked and the session is ending", because the confirming
        click fired the service and re-rendered from unchanged state.
        """
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=80, load_kw=0.5)
        start, end = tight_window(20)
        ha_e2e.call_service(
            "foxess_control",
            "smart_discharge",
            {"start_time": start, "end_time": end, "min_soc": 30},
        )
        ha_e2e.wait_for_state(
            "sensor.foxess_smart_operations",
            "discharging",
            timeout_s=120,
            fatal_states=FATAL_FOR_ACTIVE,
        )
        _robust_reload(page, settle_ms=3000)
        assert _find_card(page, "foxess-control-card")

        before = _probe_control_card(page)
        cancel = _button_state(before, "cancel")
        assert cancel is not None, f"no cancel button during a session: {before!r}"
        assert cancel["disabled"] is False

        # Both clicks in one evaluate: the confirm window is 3 s, and a
        # round trip per click would race it under CI load.
        acked = _safe_evaluate(
            page,
            "() => {"
            + _FIND_CONTROL_CARD
            + """
            const card = findCard(document);
            if (!card || !card.shadowRoot) return {no_card: true};
            const sel = '.action-btn[data-action="cancel"]';
            const first = card.shadowRoot.querySelector(sel);
            if (!first) return {no_button: true};
            first.click();
            const second = card.shadowRoot.querySelector(sel);
            if (second) second.click();
            const after = card.shadowRoot.querySelector(sel);
            return {
                label: after ? after.textContent.trim() : null,
                disabled: after
                    ? (after.disabled === true || after.hasAttribute('disabled'))
                    : null,
            };
            }""",
        )
        result: dict[str, Any] = dict(acked) if isinstance(acked, dict) else {}
        assert not result.get("no_card"), "control card vanished mid-cancel"
        assert not result.get("no_button"), "cancel button vanished mid-cancel"
        assert result["disabled"] is True, (
            "the confirming click must acknowledge itself immediately — an "
            f"in-flight cancel must not stay clickable, got {result!r}"
        )

        # The cancel really cancelled.
        ha_e2e.wait_for_state("sensor.foxess_smart_operations", "idle", timeout_s=120)

        idle = wait_for_condition(
            page,
            _control_probe_expr("out.buttons.some((b) => b.action === 'charge')"),
            timeout_ms=30000,
            description="control card returns to idle after cancel",
        )
        assert _button_state(idle, "cancel") is None, (
            f"the session ended, so Cancel must be gone: {idle['buttons']!r}"
        )
        assert idle["notice"] is None, (
            f"a completed cancel must leave no notice behind, got {idle['notice']!r}"
        )
        for action in ("charge", "discharge"):
            btn = _button_state(idle, action)
            assert btn is not None, f"idle card must offer {action}: {idle!r}"
            assert btn["disabled"] is False, f"idle {action} disabled: {btn!r}"


# ---------------------------------------------------------------------------
# Taper card (UX #5)
# ---------------------------------------------------------------------------


class TestTaperCard:
    """Verify foxess-taper-card renders the BMS acceptance histogram."""

    def test_card_renders(self, page: Page) -> None:
        """Taper card is present on the dashboard."""
        assert _find_card(page, "foxess-taper-card")

    def test_empty_state_when_no_profile(self, page: Page) -> None:
        """With no observations recorded yet, the empty-state text
        (translated) appears inside the card."""
        assert _find_card(page, "foxess-taper-card")
        text = _safe_evaluate(
            page,
            """() => {
                function find(root) {
                    const el = root.querySelector('foxess-taper-card');
                    if (el) return el;
                    for (const n of root.querySelectorAll('*')) {
                        if (n.shadowRoot) {
                            const f = find(n.shadowRoot);
                            if (f) return f;
                        }
                    }
                    return null;
                }
                const card = find(document);
                if (!card || !card.shadowRoot) return null;
                const empty = card.shadowRoot.querySelector('.empty');
                return empty ? empty.textContent.trim() : null;
            }""",
        )
        # The empty state contains translated "no observations" text.
        # Accept any locale rendering by checking for a non-empty string.
        assert text, "empty-state text not rendered on taper card"

    def test_bars_render_with_seeded_profile(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """With a synthetic taper profile injected, the card renders
        charge bars with widths proportional to the ratios.  A
        low-confidence bin (count < 3) gets a marker dot in the row.
        """
        set_inverter_state(connection_mode, foxess_sim, ha_e2e, soc=60, load_kw=0.5)
        _robust_reload(page, settle_ms=3000)
        assert _find_card(page, "foxess-taper-card")
        # Pre-condition for the injection evaluate below: the card must
        # already have ``_hass`` wired AND have rendered once.  Without
        # this wait, two races produce flaky failures:
        #   (1) ``_hass`` still null → ``{no_card: true}`` branch triggers
        #       before we get to inject.
        #   (2) HA pushes its own ``hass`` update between our injection
        #       and the shadow-DOM query — effectively wiping our
        #       synthetic state.  Symptom: "expected 4 bar rows, got 0"
        #       (run 24972009514, 2026-04-27).
        # Waiting for both ``_hass`` truthy AND the shadowRoot populated
        # (proof a render cycle completed) ensures the card has passed
        # HA's initial wire-up churn before we mutate it.
        _wait_for_card_hass(page, "foxess-taper-card")

        # _safe_evaluate retries on "Execution context was destroyed"
        # — HA can fire a navigation (WS reconnect, auth refresh) mid
        # evaluate.  Observed on run 24990047496 against this test.
        # The injection + render + query must all complete in a single
        # synchronous JS block, so a destroyed context forces a full
        # restart: wait for networkidle, then re-evaluate.
        raw = _safe_evaluate(
            page,
            """() => {
                function find(root) {
                    const el = root.querySelector('foxess-taper-card');
                    if (el) return el;
                    for (const n of root.querySelectorAll('*')) {
                        if (n.shadowRoot) {
                            const f = find(n.shadowRoot);
                            if (f) return f;
                        }
                    }
                    return null;
                }
                const card = find(document);
                if (!card || !card._hass) return { no_card: true };
                const opsId = card._resolve('entity');
                const orig = card._hass.states[opsId] || {
                    state: 'idle',
                    attributes: {},
                };
                const synth = {
                    ...(orig.attributes || {}),
                    taper_profile: {
                        charge: [
                            { soc: 80, ratio: 0.90, count: 12 },
                            { soc: 85, ratio: 0.75, count: 8  },
                            { soc: 90, ratio: 0.40, count: 1  },
                        ],
                        discharge: [
                            { soc: 20, ratio: 0.70, count: 5 },
                        ],
                    },
                };
                card._hass = {
                    ...card._hass,
                    states: {
                        ...card._hass.states,
                        [opsId]: {
                            ...orig,
                            state: 'idle',
                            attributes: synth,
                        },
                    },
                };
                card._render();
                const shadow = card.shadowRoot;
                const rows = Array.from(shadow.querySelectorAll('.bar-row'));
                const lowConf = rows.filter(r => r.classList.contains('low-conf'));
                const widths = rows.map(r => {
                    const fill = r.querySelector('.bar-fill');
                    return fill ? fill.style.width : null;
                });
                return {
                    row_count: rows.length,
                    low_conf_count: lowConf.length,
                    widths: widths,
                };
            }""",
        )
        result: dict[str, object] = dict(raw) if isinstance(raw, dict) else {}
        assert not result.get("no_card"), "taper card not found"
        # 3 charge + 1 discharge = 4 bar-row elements.
        assert result["row_count"] == 4, (
            f"expected 4 bar rows, got {result['row_count']}"
        )
        # Only the 90% SoC bin (count=1) is low-confidence.
        assert result["low_conf_count"] == 1, (
            f"expected 1 low-conf row, got {result['low_conf_count']}"
        )
        # Widths should be "90%", "75%", "40%", "70%" (in order).
        widths = result["widths"]
        assert widths == ["90%", "75%", "40%", "70%"], (
            f"unexpected bar widths: {widths}"
        )


# ---------------------------------------------------------------------------
# Form input persistence tests (C-020: operational transparency)
# ---------------------------------------------------------------------------

_JS_FIND_CONTROL_CARD = """
function findCard(root) {
    const card = root.querySelector('foxess-control-card');
    if (card) return card;
    for (const el of root.querySelectorAll('*')) {
        if (el.shadowRoot) {
            const f = findCard(el.shadowRoot);
            if (f) return f;
        }
    }
    return null;
}
"""


class TestFormInputPersistence:
    """Verify form inputs survive card re-renders (hass property updates)."""

    # Track which form type is expected, so _safe_evaluate can re-open
    # the form after a page navigation destroys the execution context.
    _current_form_action: str | None = None

    # Track form values set via _set_form_value so that _recover_form
    # can restore them after a page navigation recreates the card.
    _saved_form_values: dict[str, str] = {}  # noqa: RUF012

    def _recover_form(self, page: Page, *, _depth: int = 0) -> None:
        """Wait for the page and card to be ready, then re-open the form.

        If a second navigation destroys the execution context during
        recovery (e.g. HA rapid-fire WebSocket reconnections), this
        method retries up to ``_MAX_RECOVER_DEPTH`` times.  Each retry
        waits for the *new* navigation to finish (``networkidle``)
        before attempting to find the card and re-open the form.

        After re-opening the form, previously-set form values (tracked
        by ``_saved_form_values``) are injected into the new card's
        ``_formValues`` and DOM inputs so the form appears as it did
        before the navigation.
        """
        _MAX_RECOVER_DEPTH = 3
        try:
            page.wait_for_load_state("networkidle", timeout=30000)
            _find_card(page, "foxess-control-card")
            if self._current_form_action:
                _safe_evaluate(
                    page,
                    f"""() => {{
                        {_JS_FIND_CONTROL_CARD}
                        const card = findCard(document);
                        if (!card || !card.shadowRoot) return;
                        const btn = card.shadowRoot.querySelector(
                            '[data-action="{self._current_form_action}"]'
                        );
                        if (btn) btn.click();
                    }}""",
                )
                # Restore previously-set form values into the new card
                # instance.  Navigation creates a fresh card with empty
                # _formValues; clicking the action button also resets them.
                if self._saved_form_values:
                    self._restore_form_values(page)
        except PlaywrightError as exc:
            if (
                "Execution context was destroyed" not in str(exc)
                or _depth >= _MAX_RECOVER_DEPTH
            ):
                raise
            # Another navigation hit during recovery — recurse with
            # incremented depth to wait for the new page to settle.
            self._recover_form(page, _depth=_depth + 1)

    def _restore_form_values(self, page: Page) -> None:
        """Inject saved form values into the card's _formValues and DOM inputs.

        Called by ``_recover_form`` after a page navigation destroyed the
        card and a fresh form was opened.  Sets both the card-level
        ``_formValues`` object (so subsequent renders preserve the values)
        and the DOM input elements (so reads return the expected values).
        """
        vals = self._saved_form_values
        start = vals.get("form-start", "")
        end = vals.get("form-end", "")
        soc = vals.get("form-soc", "")
        _safe_evaluate(
            page,
            f"""() => {{
                {_JS_FIND_CONTROL_CARD}
                const card = findCard(document);
                if (!card || !card.shadowRoot) return;
                // Update the card's internal state so renders preserve values
                if (card._formValues) {{
                    card._formValues.start = '{start}';
                    card._formValues.end = '{end}';
                    card._formValues.soc = '{soc}';
                }}
                // Update DOM inputs
                const nativeSetter = Object.getOwnPropertyDescriptor(
                    window.HTMLInputElement.prototype, 'value'
                ).set;
                for (const [id, val] of [
                    ['form-start', '{start}'],
                    ['form-end', '{end}'],
                    ['form-soc', '{soc}'],
                ]) {{
                    const el = card.shadowRoot.getElementById(id);
                    if (el && val) {{
                        nativeSetter.call(el, val);
                        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                    }}
                }}
            }}""",
        )

    def _safe_evaluate(  # type: ignore[return]
        self, page: Page, expression: str, *, retries: int = 2
    ) -> object:
        """Run page.evaluate with retry on navigation-induced context destruction.

        HA can trigger a full page navigation (WebSocket reconnect, dashboard
        auto-refresh) between Playwright calls, destroying the JS execution
        context.  When that happens, wait for the page to settle, re-open
        the form if one was expected, and retry.
        """
        from .conftest import capture_and_annotate

        for attempt in range(retries + 1):
            try:
                return page.evaluate(expression)
            except PlaywrightError as exc:
                if "Execution context was destroyed" not in str(exc):
                    raise capture_and_annotate(
                        page, "form-input: safe_evaluate", exc
                    ) from exc
                if attempt == retries:
                    raise capture_and_annotate(
                        page, "form-input: safe_evaluate", exc
                    ) from exc
                # Page navigated — wait for it to settle, then
                # re-open the form (navigation resets card state).
                self._recover_form(page)
                self._wait_for_form(page)

    def _open_form(self, page: Page, action: str) -> None:
        """Click a button on the control card to open the form overlay.

        Waits for the form element to appear after clicking, so callers
        do not need a separate ``_wait_for_form`` call.  If a navigation
        destroys the context between the click and the form appearing,
        the retry in ``_wait_for_form`` handles it.
        """
        self._current_form_action = action
        self._saved_form_values = {}
        self._safe_evaluate(
            page,
            f"""() => {{
                {_JS_FIND_CONTROL_CARD}
                const card = findCard(document);
                if (!card || !card.shadowRoot) return;
                const btn = card.shadowRoot.querySelector(
                    '[data-action="{action}"]'
                );
                if (btn) btn.click();
            }}""",
        )
        self._wait_for_form(page)

    def _get_form_values(self, page: Page) -> dict[str, str]:
        """Read form-start, form-end, form-soc values from the control card."""
        result: dict[str, str] = self._safe_evaluate(  # type: ignore[assignment]
            page,
            f"""() => {{
                {_JS_FIND_CONTROL_CARD}
                const card = findCard(document);
                if (!card || !card.shadowRoot) return null;
                const sr = card.shadowRoot;
                const start = sr.getElementById('form-start');
                const end = sr.getElementById('form-end');
                const soc = sr.getElementById('form-soc');
                return {{
                    start: start ? start.value : null,
                    end: end ? end.value : null,
                    soc: soc ? soc.value : null,
                }};
            }}""",
        )
        return result

    def _set_form_value(self, page: Page, input_id: str, value: str) -> None:
        """Set the value of a form input inside the control card shadow DOM.

        Returns after the value is confirmed set.  If the form is not
        open (e.g. after a page navigation closed it), re-opens the form
        and retries.

        Tracks the value in ``_saved_form_values`` so that
        ``_recover_form`` can restore it after a page navigation.
        """
        self._saved_form_values[input_id] = value
        found = self._safe_evaluate(
            page,
            f"""() => {{
                {_JS_FIND_CONTROL_CARD}
                const card = findCard(document);
                if (!card || !card.shadowRoot) return false;
                const input = card.shadowRoot.getElementById('{input_id}');
                if (!input) return false;
                const nativeSetter = Object.getOwnPropertyDescriptor(
                    window.HTMLInputElement.prototype, 'value'
                ).set;
                nativeSetter.call(input, '{value}');
                input.dispatchEvent(new Event('input', {{ bubbles: true }}));
                input.dispatchEvent(new Event('change', {{ bubbles: true }}));
                return true;
            }}""",
        )
        if not found and self._current_form_action:
            # Form was closed (e.g. by a navigation that completed
            # without triggering a context error).  Re-open and retry.
            self._recover_form(page)
            self._wait_for_form(page)
            self._safe_evaluate(
                page,
                f"""() => {{
                    {_JS_FIND_CONTROL_CARD}
                    const card = findCard(document);
                    if (!card || !card.shadowRoot) return;
                    const input = card.shadowRoot.getElementById(
                        '{input_id}'
                    );
                    if (!input) return;
                    const nativeSetter = Object.getOwnPropertyDescriptor(
                        window.HTMLInputElement.prototype, 'value'
                    ).set;
                    nativeSetter.call(input, '{value}');
                    input.dispatchEvent(
                        new Event('input', {{ bubbles: true }})
                    );
                    input.dispatchEvent(
                        new Event('change', {{ bubbles: true }})
                    );
                }}""",
            )

    def _trigger_hass_update(self, page: Page) -> None:
        """Simulate HA pushing a state update by re-setting the hass property."""
        self._safe_evaluate(
            page,
            f"""() => {{
                {_JS_FIND_CONTROL_CARD}
                const card = findCard(document);
                if (card && card._hass) {{
                    card.hass = card._hass;
                }}
            }}""",
        )

    def _wait_for_form(self, page: Page) -> None:
        from .conftest import capture_and_annotate

        for attempt in range(3):
            try:
                page.wait_for_function(
                    f"""() => {{
                        {_JS_FIND_CONTROL_CARD}
                        const card = findCard(document);
                        if (!card || !card.shadowRoot) return false;
                        return !!card.shadowRoot.getElementById('form-start');
                    }}""",
                    timeout=10000,
                )
                return
            except PlaywrightError as exc:
                # PlaywrightError covers both the genuine TimeoutError (the
                # real flake — form overlay never renders 'form-start' in 10s)
                # and context-destroyed navigations. Capture DOM before any
                # raise that exits the method so the next occurrence is
                # diagnosable; control flow / retry count is unchanged.
                #
                # capture_and_annotate re-raises the *same exception type*
                # with the capture summary appended.  Playwright's own text
                # ("Timeout 10000ms exceeded.") does not even say that
                # artefacts exist, which is how run 33380962649 reached a
                # human as an unexplained timeout.
                if "Execution context was destroyed" not in str(exc):
                    raise capture_and_annotate(
                        page, "form-input: wait_for_form", exc
                    ) from exc
                if attempt == 2:
                    raise capture_and_annotate(
                        page, "form-input: wait_for_form", exc
                    ) from exc
                # Page navigated — recover card + form
                self._recover_form(page)

    def test_time_input_survives_rerender(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """Time selector value persists after card re-render (C-020).

        Regression: the time <input type="time"> resets to empty when
        the card re-renders due to a hass property update (~5s with WS).
        """
        assert _find_card(page, "foxess-control-card")

        self._open_form(page, "charge")

        self._set_form_value(page, "form-start", "02:30")
        self._set_form_value(page, "form-end", "06:45")
        self._set_form_value(page, "form-soc", "85")

        vals_before = self._get_form_values(page)
        assert vals_before["start"] == "02:30", (
            f"Start time not set correctly: {vals_before}"
        )
        assert vals_before["end"] == "06:45", (
            f"End time not set correctly: {vals_before}"
        )

        self._trigger_hass_update(page)
        self._wait_for_form(page)

        vals_after = self._get_form_values(page)
        assert vals_after["start"] == "02:30", (
            f"Time input RESET after re-render: start was '02:30', "
            f"now '{vals_after['start']}'"
        )
        assert vals_after["end"] == "06:45", (
            f"Time input RESET after re-render: end was '06:45', "
            f"now '{vals_after['end']}'"
        )
        assert vals_after["soc"] == "85", (
            f"SoC input RESET after re-render: soc was '85', now '{vals_after['soc']}'"
        )

    def test_time_input_survives_multiple_rerenders(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """Form values persist through multiple rapid state updates."""
        assert _find_card(page, "foxess-control-card")

        self._open_form(page, "discharge")

        self._set_form_value(page, "form-start", "14:00")
        self._set_form_value(page, "form-end", "18:30")
        self._set_form_value(page, "form-soc", "20")

        for _ in range(3):
            self._trigger_hass_update(page)

        self._wait_for_form(page)

        vals = self._get_form_values(page)
        assert vals["start"] == "14:00", (
            f"Start time lost after 3 re-renders: '{vals['start']}'"
        )
        assert vals["end"] == "18:30", (
            f"End time lost after 3 re-renders: '{vals['end']}'"
        )
        assert vals["soc"] == "20", f"SoC lost after 3 re-renders: '{vals['soc']}'"

    def test_rerender_between_field_edits(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """A re-render between editing different fields preserves earlier values.

        Scenario: user sets start time, hass update fires, user then sets
        end time — the start time must still be present.
        """
        assert _find_card(page, "foxess-control-card")

        self._open_form(page, "charge")

        # Set only start time
        self._set_form_value(page, "form-start", "03:15")

        # Re-render fires before user fills the next field
        self._trigger_hass_update(page)
        self._wait_for_form(page)

        # Now set end time
        self._set_form_value(page, "form-end", "07:00")

        # Another re-render
        self._trigger_hass_update(page)
        self._wait_for_form(page)

        vals = self._get_form_values(page)
        assert vals["start"] == "03:15", (
            f"Start time lost after interleaved re-render: '{vals['start']}'"
        )
        assert vals["end"] == "07:00", (
            f"End time lost after interleaved re-render: '{vals['end']}'"
        )

    def test_time_picker_stays_open_during_rerender(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """Focused time input keeps focus and DOM identity through re-render.

        Regression: the form overlay was rebuilt via innerHTML on every hass
        update, destroying native time picker popups and losing focus.  With
        targeted DOM updates, the form-overlay element must survive intact.
        """
        assert _find_card(page, "foxess-control-card")

        self._open_form(page, "charge")
        self._set_form_value(page, "form-start", "02:30")

        # Mark the DOM element with a sentinel and focus it
        self._safe_evaluate(
            page,
            f"""() => {{
                {_JS_FIND_CONTROL_CARD}
                const card = findCard(document);
                if (!card || !card.shadowRoot) return;
                const input = card.shadowRoot.getElementById('form-start');
                if (input) {{
                    input._sentinel = 'alive';
                    input.focus();
                }}
            }}""",
        )

        # Verify focus before the update
        focused_before = self._safe_evaluate(
            page,
            f"""() => {{
                {_JS_FIND_CONTROL_CARD}
                const card = findCard(document);
                if (!card || !card.shadowRoot) return false;
                const input = card.shadowRoot.getElementById('form-start');
                return input === card.shadowRoot.activeElement;
            }}""",
        )
        assert focused_before, "form-start should be focused before hass update"

        # Trigger hass update (re-render)
        self._trigger_hass_update(page)
        self._wait_for_form(page)

        # DOM element must be the SAME node (sentinel survives)
        sentinel = self._safe_evaluate(
            page,
            f"""() => {{
                {_JS_FIND_CONTROL_CARD}
                const card = findCard(document);
                if (!card || !card.shadowRoot) return null;
                const input = card.shadowRoot.getElementById('form-start');
                return input ? input._sentinel : null;
            }}""",
        )
        assert sentinel == "alive", (
            f"DOM element was destroyed and recreated (sentinel={sentinel})"
        )

        # Focus must be preserved
        focused_after = self._safe_evaluate(
            page,
            f"""() => {{
                {_JS_FIND_CONTROL_CARD}
                const card = findCard(document);
                if (!card || !card.shadowRoot) return false;
                const input = card.shadowRoot.getElementById('form-start');
                return input === card.shadowRoot.activeElement;
            }}""",
        )
        assert focused_after, "form-start lost focus after hass update"

        # Value must also survive
        vals = self._get_form_values(page)
        assert vals["start"] == "02:30", f"Start value lost: '{vals['start']}'"

    def test_form_recovers_from_page_navigation(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """Form interaction recovers after a page navigation closes the form.

        Regression: HA can navigate the page (WebSocket reconnect, dashboard
        auto-refresh) between _open_form and _set_form_value, destroying the
        JS execution context.  The recovery infrastructure (_safe_evaluate,
        _recover_form, _set_form_value's ``if not found`` path) must detect
        the closed form, re-open it, and set values.

        This test opens the form, reloads the page (simulating HA
        navigation), then verifies _set_form_value recovers.  Without
        recovery, values silently fail to be set.
        """
        assert _find_card(page, "foxess-control-card")

        self._open_form(page, "discharge")

        # Simulate HA navigating: reload destroys the form overlay.
        _robust_reload(page)

        # _set_form_value must detect the form is closed, re-open it
        # via _recover_form, and set the value.
        self._set_form_value(page, "form-start", "14:00")
        self._set_form_value(page, "form-end", "18:30")
        self._set_form_value(page, "form-soc", "20")

        vals = self._get_form_values(page)
        assert vals["start"] == "14:00", (
            f"Start time not set after navigation recovery: '{vals['start']}'"
        )
        assert vals["end"] == "18:30", (
            f"End time not set after navigation recovery: '{vals['end']}'"
        )
        assert vals["soc"] == "20", (
            f"SoC not set after navigation recovery: '{vals['soc']}'"
        )


# ---------------------------------------------------------------------------
# Screenshot regression
# ---------------------------------------------------------------------------


class TestScreenshots:
    def test_idle_screenshot(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """Capture idle state for visual regression review."""
        set_inverter_state(
            connection_mode, foxess_sim, ha_e2e, soc=60, solar_kw=2.0, load_kw=0.5
        )
        _robust_reload(page, settle_ms=2000)
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(SCREENSHOT_DIR / "idle.png"))

    def test_discharging_screenshot(
        self,
        page: Page,
        ha_e2e: HAClient,
        foxess_sim: SimulatorHandle | None,
        connection_mode: str,
    ) -> None:
        """Capture discharging state for visual regression review."""
        set_inverter_state(
            connection_mode, foxess_sim, ha_e2e, soc=80, solar_kw=1.0, load_kw=0.8
        )
        start, end = tight_window(10)
        ha_e2e.call_service(
            "foxess_control",
            "smart_discharge",
            {"start_time": start, "end_time": end, "min_soc": 30},
        )
        ha_e2e.wait_for_state(
            "sensor.foxess_smart_operations",
            "discharging",
            timeout_s=120,
            fatal_states=FATAL_FOR_ACTIVE,
        )
        _robust_reload(page, settle_ms=2000)
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(SCREENSHOT_DIR / "discharging.png"))


class TestGalleryScreenshots:
    """Element-level card screenshots for the README gallery.

    Captures cropped images of individual cards in representative states.
    Run with: pytest tests/e2e/test_ui.py::TestGalleryScreenshots -m slow
    Output: tests/e2e/screenshots/{worker}/gallery/
    """

    GALLERY_DIR = SCREENSHOT_DIR / "gallery"

    def _screenshot_card(
        self, page: Page, tag: str, filename: str, *, timeout: int = 30000
    ) -> None:
        self.GALLERY_DIR.mkdir(parents=True, exist_ok=True)
        page.wait_for_function(
            f"""() => {{
                function find(root) {{
                    const el = root.querySelector('{tag}');
                    if (el && el.shadowRoot && el.shadowRoot.querySelector('ha-card'))
                        return true;
                    for (const c of root.querySelectorAll('*'))
                        if (c.shadowRoot && find(c.shadowRoot)) return true;
                    return false;
                }}
                return find(document);
            }}""",
            timeout=timeout,
        )
        # Delegate the actual capture to ``_safe_screenshot`` so HA
        # re-renders between ``page.locator(...).first`` and
        # ``card.screenshot()`` are recovered with a fresh locator.
        _safe_screenshot(page, tag, self.GALLERY_DIR / filename)

    def test_gallery_overview_idle(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """Overview card: idle with solar generation and house load."""
        set_inverter_state(
            connection_mode, foxess_sim, ha_e2e, soc=72, solar_kw=3.2, load_kw=1.4
        )
        _robust_reload(page, settle_ms=3000)
        self._screenshot_card(page, "foxess-overview-card", "overview-idle.png")

    def test_gallery_overview_discharging(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """Overview card: during active discharge with battery output visible.

        The 15-minute window is deliberately tight relative to the battery's
        natural drain time (SoC=65% → min_soc=20% is ~45 min at 12 kW inverter
        with 1.3 kW net consumption).  This forces the deferred-start algorithm
        to clamp to the window ``start`` regardless of coordinator-data
        freshness at service-call time, eliminating the boundary fragility
        that caused the 2026-04-30 flake in GH CI run 25195325664.  See
        ``TestGalleryDischargingScenarioBoundary`` for the contract.
        """
        set_inverter_state(
            connection_mode, foxess_sim, ha_e2e, soc=65, solar_kw=0.5, load_kw=1.8
        )
        ha_e2e.wait_for_numeric_state(
            "sensor.foxess_battery_soc", "ge", 64, timeout_s=90
        )
        start, end = tight_window(15)
        ha_e2e.call_service(
            "foxess_control",
            "smart_discharge",
            {"start_time": start, "end_time": end, "min_soc": 20},
        )
        ha_e2e.wait_for_state(
            "sensor.foxess_smart_operations",
            "discharging",
            timeout_s=120,
            fatal_states=FATAL_FOR_ACTIVE,
        )
        _robust_reload(page, settle_ms=3000)
        self._screenshot_card(page, "foxess-overview-card", "overview-discharging.png")

    def test_gallery_control_idle(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """Control card: idle state with charge/discharge buttons."""
        set_inverter_state(
            connection_mode, foxess_sim, ha_e2e, soc=72, solar_kw=3.2, load_kw=1.4
        )
        _robust_reload(page, settle_ms=3000)
        self._screenshot_card(page, "foxess-control-card", "control-idle.png")

    def test_gallery_control_charging(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """Control card: active smart charge with progress bars."""
        set_inverter_state(
            connection_mode, foxess_sim, ha_e2e, soc=35, solar_kw=0, load_kw=0.5
        )
        ha_e2e.wait_for_numeric_state(
            "sensor.foxess_battery_soc", "le", 36, timeout_s=90
        )
        start, end = tight_window(30)
        ha_e2e.call_service(
            "foxess_control",
            "smart_charge",
            {"start_time": start, "end_time": end, "target_soc": 90},
        )
        ha_e2e.wait_for_state(
            "sensor.foxess_smart_operations",
            "charging",
            timeout_s=120,
            fatal_states=FATAL_FOR_ACTIVE,
        )
        _robust_reload(page, settle_ms=3000)
        self._screenshot_card(page, "foxess-control-card", "control-charging.png")

    def test_gallery_control_discharging(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """Control card: active smart discharge with progress bars."""
        set_inverter_state(
            connection_mode, foxess_sim, ha_e2e, soc=80, solar_kw=0.5, load_kw=1.2
        )
        ha_e2e.wait_for_numeric_state(
            "sensor.foxess_battery_soc", "ge", 79, timeout_s=90
        )
        start, end = tight_window(30)
        ha_e2e.call_service(
            "foxess_control",
            "smart_discharge",
            {"start_time": start, "end_time": end, "min_soc": 20},
        )
        ha_e2e.wait_for_state(
            "sensor.foxess_smart_operations",
            "discharging",
            timeout_s=120,
            fatal_states=FATAL_FOR_ACTIVE,
        )
        _robust_reload(page, settle_ms=3000)
        self._screenshot_card(page, "foxess-control-card", "control-discharging.png")

    def test_gallery_control_deferred(
        self,
        page: Page,
        foxess_sim: SimulatorHandle | None,
        ha_e2e: HAClient,
        connection_mode: str,
    ) -> None:
        """Control card: deferred discharge showing countdown."""
        if connection_mode != "cloud":
            pytest.skip("deferred state requires simulator timing control")
        assert foxess_sim is not None
        foxess_sim.set(soc=25, solar_kw=0, load_kw=0.3)
        ha_e2e.wait_for_numeric_state(
            "sensor.foxess_battery_soc", "le", 26, timeout_s=90
        )
        start, end = tight_window(10)
        ha_e2e.call_service(
            "foxess_control",
            "smart_discharge",
            {"start_time": start, "end_time": end, "min_soc": 20},
        )
        ha_e2e.wait_for_state(
            "sensor.foxess_smart_operations",
            "discharge_deferred",
            timeout_s=60,
        )
        _robust_reload(page, settle_ms=3000)
        self._screenshot_card(page, "foxess-control-card", "control-deferred.png")


# ---------------------------------------------------------------------------
# Panel-load failure recovery (Flaky Test Detection root cause)
#
# HA loads the Lovelace panel as a ``Promise.all`` over 51 lazily-imported
# webpack chunks.  One lost asset request rejects the whole import,
# ``hass-router-page`` swaps the panel for ``<hass-error-screen error="Error
# while loading page lovelace.">`` and never retries — the document is
# terminally broken.  On GitHub runners that happened on roughly 1 in 100
# dashboard loads, which is why ``Flaky Test Detection`` (20 jobs x ~98
# tests) had never once passed.
#
# The trigger is environmental (a lost request on a starved runner) and does
# not reproduce on a developer machine: 820 consecutive local dashboard
# loads — 500 unconstrained, 320 pinned to 4 cores, both at high xdist
# parallelism — produced zero failures.  So the trigger is *injected*
# instead of waited for: a context-level route aborts the panel's own chunk
# request exactly once.  That reproduces the CI failure deterministically
# and in full fidelity (real container, real frontend, real error screen,
# pixel-identical failure capture), and proves the recovery works against
# the real thing rather than against a mock.
#
# Refs C-031, C-029.
# ---------------------------------------------------------------------------

# A lazily-loaded webpack chunk, e.g. ``/frontend_latest/71508.4a19….js``.
# The shell's own entry points (``core.…``, ``app.…``) are named, not
# numbered, so this pattern cannot match them — blocking those would stop
# HA booting at all, which is *not* the failure under test (the CI capture
# shows a fully-booted HA).
_LAZY_CHUNK_RE = re.compile(r"/frontend_latest/\d+\.[0-9a-f]+\.js$")

# Identifies the chunk that defines the Lovelace panel element.  Verified
# against the shipped bundle: the literal ``ha-panel-lovelace`` occurs in
# exactly one chunk (``71508.*.js``) and in no entry point — HA's router
# builds the tag name as ``ha-panel-${component_name}`` at runtime.
# Sniffing the body rather than hard-coding the chunk id keeps this working
# across HA frontend releases, where ids and hashes both change.
_PANEL_CHUNK_MARKER = "ha-panel-lovelace"

# Only dashboard documents and lazy chunks are intercepted, so the rest of
# the load (translations, icons, fonts, /api) keeps its normal latency.
_DASHBOARD_URL_RE = re.compile(r"/lovelace/")


@contextlib.contextmanager
def _panel_chunk_fault(
    browser_context: Any,
    *,
    once: bool,
) -> Generator[dict[str, Any], None, None]:
    """Abort the Lovelace panel's chunk request on ``browser_context``.

    Registered on the *context* (not the page) so it is already active when
    the ``page`` fixture performs its own navigation — that navigation is
    what is under test.

    Only the one chunk that defines ``ha-panel-lovelace`` is aborted, so HA
    still boots, renders its sidebar and appends ``hass-error-screen`` —
    exactly the state in the CI failure capture.  With ``once=True`` the
    harness's recovery navigation sees a healthy server; with
    ``once=False`` every attempt fails, which is how the exhausted-recovery
    diagnostics are exercised.

    Arming is deliberately *not* keyed on a navigation count: the very
    first ``goto`` always redirects
    ``/lovelace/0`` → ``/auth/authorize`` → ``/lovelace/0?auth_callback=1``
    (trusted-networks auto-login), so the panel's chunks are requested
    during the *second* document navigation.
    """
    state: dict[str, Any] = {
        "blocked": [],
        "navigations_after_block": 0,
        "handler_errors": [],
    }

    def _on_document(route: Any) -> None:
        try:
            if route.request.resource_type == "document" and state["blocked"]:
                state["navigations_after_block"] += 1
            route.continue_()
        except PlaywrightError as exc:  # see _on_chunk
            state["handler_errors"].append(str(exc)[:120])

    def _on_chunk(route: Any) -> None:
        # A route callback must never raise: Playwright re-reports an
        # exception from a handler on the *next* API call, which lands as a
        # TargetClosedError at the setup of an unrelated test and — because
        # ``BrowserType.launch`` then fails too — poisons the whole worker
        # (observed: 35 errors on gw7).  ``route.fetch`` legitimately fails
        # whenever a navigation or page close cancels the request mid-flight,
        # which happens on every recovery navigation.
        try:
            if once and state["blocked"]:
                route.continue_()
                return
            # Sniff the body to find the panel's own chunk.  Every other
            # chunk is fulfilled from the same fetch, so the shell is
            # unaffected.
            response = route.fetch()
            if _PANEL_CHUNK_MARKER in response.text():
                state["blocked"].append(route.request.url)
                route.abort("connectionreset")
            else:
                route.fulfill(response=response)
        except PlaywrightError as exc:
            state["handler_errors"].append(str(exc)[:120])
            with contextlib.suppress(PlaywrightError):
                route.abort()

    browser_context.route(_DASHBOARD_URL_RE, _on_document)
    browser_context.route(_LAZY_CHUNK_RE, _on_chunk)
    try:
        yield state
    finally:
        # ``unroute_all`` rather than two ``unroute`` calls: a ``route.fetch``
        # still in flight when the page closes otherwise raises inside the
        # route callback, and Playwright reports that on the *next* API call
        # — landing as a ``TargetClosedError`` at the setup of an unrelated
        # test on the same worker (observed on gw11).  ``ignoreErrors``
        # drains them, which is what Playwright's own message advises.
        with contextlib.suppress(PlaywrightError):
            browser_context.unroute_all(behavior="ignoreErrors")


@pytest.fixture
def abort_panel_chunk_on_first_load(
    browser_context: Any,
) -> Generator[dict[str, Any], None, None]:
    """Lose the panel chunk once.  Request *before* ``page`` in a signature."""
    with _panel_chunk_fault(browser_context, once=True) as state:
        yield state


@pytest.fixture
def abort_panel_chunk_always(
    browser_context: Any,
) -> Generator[dict[str, Any], None, None]:
    """Lose the panel chunk on every navigation — recovery cannot succeed."""
    with _panel_chunk_fault(browser_context, once=False) as state:
        yield state


class TestPanelLoadFailureRecovery:
    """A lost frontend asset must not end the test run.

    Without recovery this test reproduces the CI signature exactly: the
    ``page`` fixture errors at setup with ``E2EConditionTimeout:
    lovelace-stage:ha-panel-lovelace`` after burning its full budget on a
    document that had already rendered ``hass-error-screen``.
    """

    @pytest.fixture
    def browser_context(self, playwright: Any) -> Generator[Any, None, None]:
        """Class-scoped override: a *cold* context, only for this test.

        The suite's session-scoped ``browser_context`` is shared by every
        test on the worker, so by the time this test runs the frontend
        chunks are in the HTTP disk cache and Home Assistant's service
        worker is active.  Playwright cannot intercept either — a cache hit
        and a service-worker-fulfilled fetch never reach the network layer —
        so the injected fault silently failed to fire and the test passed
        for the wrong reason (observed: passed standalone, "fault injection
        did not fire" in a full ``-n auto`` run).  A dedicated context has
        an empty cache and no service worker, which makes the injection
        deterministic (C-031).

        Incidentally this is also why the *real* failure is concentrated on
        cache-cold loads: the more of the 51 chunks a context already has
        cached, the fewer requests there are to lose.

        A private browser (rather than the suite's session-scoped one) keeps
        the node id free of pytest-playwright's ``browser_name`` parameter,
        so the E2E workflow's per-nodeid timing database stays stable.
        """
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context()
            try:
                yield context
            finally:
                context.close()
        finally:
            browser.close()

    def test_dashboard_recovers_from_lost_panel_chunk(
        self,
        abort_panel_chunk_on_first_load: dict[str, Any],
        page: Page,
    ) -> None:
        state = abort_panel_chunk_on_first_load
        assert state["blocked"], (
            "fault injection did not fire — the Lovelace panel chunk was "
            "never aborted, so this test proves nothing"
        )
        assert state["navigations_after_block"] >= 1, (
            "the harness must re-navigate after the panel-load error; no "
            "dashboard navigation happened after the chunk was lost"
        )
        assert _find_card(page, "foxess-overview-card"), (
            "after recovery the dashboard must render the FoxESS cards"
        )

    def test_unrecoverable_panel_load_error_names_the_cause(
        self,
        abort_panel_chunk_always: dict[str, Any],
        browser_context: Any,
        ha_port: int,
        ha_e2e: HAClient,  # noqa: ARG002 — ensure the container is up
    ) -> None:
        """When recovery is exhausted, the error must explain itself.

        The chronic CI failure reported only "pass_check not satisfied
        within 74991ms" plus a list of two elements — three months of
        artefacts with the symptom and none of the cause.  The message must
        now name HA's own error text, the lost asset and the net error.
        """
        p = browser_context.new_page()
        attach_page_diagnostics(p)
        try:
            with pytest.raises(E2EPanelLoadError) as caught:
                open_lovelace_dashboard(p, ha_port, timeout_ms=20000, attempts=2)
        finally:
            p.close()

        message = str(caught.value)
        assert "Error while loading page lovelace" in message, (
            f"the failure must quote HA's own error text; got {message}"
        )
        assert "frontend_latest" in message, (
            f"the failure must name the lost asset; got {message}"
        )
        assert "ERR_CONNECTION_RESET" in message or "net::" in message, (
            f"the failure must name the network error; got {message}"
        )
        blocked = abort_panel_chunk_always["blocked"]
        assert len(blocked) >= 2, (
            "every attempt must have lost the chunk (otherwise the recovery "
            f"path was not exhausted); blocked: {blocked}"
        )
