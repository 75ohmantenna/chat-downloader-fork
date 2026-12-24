# SPDX-License-Identifier: MIT

"""YouTube bootstrap counters and capture publication."""

from __future__ import annotations

from typing import TYPE_CHECKING

from requests.exceptions import RequestException

from chat_downloader.sites.base import CaptureDiagnostics, get_request_diagnostics
from chat_downloader.utils.json_types import add_count

if TYPE_CHECKING:
    from collections.abc import Callable

    import requests

    from chat_downloader.models import ChatRequest


_BOOTSTRAP_COUNTERS = (
    "bootstrap_request_count",
    "bootstrap_http_error_count",
    "bootstrap_network_error_count",
    "bootstrap_fallback_count",
    "bootstrap_profile_switch_count",
)


class BootstrapRequests:
    """Count actual bootstrap HTTP calls across retries without retaining bodies."""

    def __init__(self, capture: CaptureDiagnostics) -> None:
        """Initialize the counters that ``capture`` does not have yet."""
        self._capture = capture
        for key in _BOOTSTRAP_COUNTERS:
            capture.data.setdefault(key, 0)

    @classmethod
    def for_request(
        cls, site: object, request: ChatRequest | None
    ) -> BootstrapRequests:
        """Use the active capture, or the provider's setup diagnostics without one."""
        capture = get_request_diagnostics(site, request)
        if capture is None:
            setup = getattr(site, "_request_diagnostics", None)
            capture = CaptureDiagnostics({} if setup is None else setup)
        return cls(capture)

    def increment(self, key: str) -> None:
        """Count at once, so that the count survives a failed bootstrap."""
        add_count(self._capture.data, key)
        self._capture.publish()

    def profile(self, name: str) -> None:
        """Keep initial and active profiles even when bootstrap raises."""
        self._capture.data.setdefault("initial_request_profile", name)
        self._capture.data["active_request_profile"] = name
        self._capture.publish()

    def request(
        self,
        method: Callable[..., requests.Response],
        url: str,
        **kwargs: object,
    ) -> requests.Response:
        """Count each transport attempt before it can block."""
        self.increment("bootstrap_request_count")
        try:
            response = method(url, **kwargs)
        except (RequestException, OSError):
            self.increment("bootstrap_network_error_count")
            raise
        if getattr(response, "status_code", 200) >= 400:
            self.increment("bootstrap_http_error_count")
        return response
