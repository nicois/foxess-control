"""Tests for E2E HAClient health-check resilience.

Verifies that ``is_ready`` reports transient OS-level errors (e.g.
``OSError: [Errno 9] Bad file descriptor``) as "not ready", so that the
caller retries, instead of propagating the exception.  This reproduces a CI flake where
the HA container's health-check socket was torn down during startup,
causing ``OSError`` to escape the retry loop and fail fixture setup.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import requests

from tests.e2e.ha_client import HAClient


class TestIsReady:
    """HAClient.is_ready must tolerate transient OS errors."""

    def test_returns_false_on_os_error(self) -> None:
        """OSError (bad file descriptor) should return False, not propagate."""
        client = HAClient("http://localhost:9999", "fake-token")
        with patch.object(
            client._session, "get", side_effect=OSError(9, "Bad file descriptor")
        ):
            result = client.is_ready()

        assert result is False

    def test_returns_false_on_connection_error(self) -> None:
        """ConnectionError should still return False (existing behaviour)."""
        client = HAClient("http://localhost:9999", "fake-token")
        with patch.object(
            client._session, "get", side_effect=requests.ConnectionError("refused")
        ):
            result = client.is_ready()

        assert result is False

    def test_returns_true_on_200(self) -> None:
        """200 response means ready."""
        client = HAClient("http://localhost:9999", "fake-token")
        mock_response = MagicMock()
        mock_response.status_code = 200
        with patch.object(client._session, "get", return_value=mock_response):
            result = client.is_ready()

        assert result is True

    def test_returns_false_on_non_200(self) -> None:
        """Non-200 response means not ready."""
        client = HAClient("http://localhost:9999", "fake-token")
        mock_response = MagicMock()
        mock_response.status_code = 503
        with patch.object(client._session, "get", return_value=mock_response):
            result = client.is_ready()

        assert result is False
