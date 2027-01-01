"""The FoxESS Cloud address for a config entry (issue #46)."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from .const import CLOUD_REGIONS, CONF_CLOUD_REGION, DEFAULT_CLOUD_REGION

if TYPE_CHECKING:
    from collections.abc import Mapping


def cloud_base_url(data: Mapping[str, Any]) -> str:
    """Base URL for the Open API and the web login.

    ``FOXESS_SIMULATOR_URL`` replaces every region, for the E2E tests.
    """
    # A region this version does not know (after a downgrade) means global.
    url = CLOUD_REGIONS.get(
        data.get(CONF_CLOUD_REGION, ""), CLOUD_REGIONS[DEFAULT_CLOUD_REGION]
    )
    return os.environ.get("FOXESS_SIMULATOR_URL") or url


def cloud_ws_url(data: Mapping[str, Any]) -> str:
    """URL of the live-data WebSocket."""
    return cloud_base_url(data).replace("http", "ws", 1) + "/dew/v0/wsmaitian"
