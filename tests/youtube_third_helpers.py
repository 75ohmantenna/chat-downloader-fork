# SPDX-License-Identifier: MIT

from __future__ import annotations

from collections import deque
from http.cookiejar import CookieJar
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import Mock

import pytest

from chat_downloader.models import ChatRequest
from chat_downloader.sites.youtube.continuation import _ContinuationLoop

if TYPE_CHECKING:
    from collections.abc import Iterable


def wrap(path, value):
    for key in reversed(path.split(".")):
        value = {key: value}
    return value


def response(actions=(), *, continuations=None, **extra):
    chat = {"actions": list(actions)}
    if continuations is not None:
        chat["continuations"] = continuations
    return {**wrap("continuationContents.liveChatContinuation", chat), **extra}


def watch_chat(renderer):
    return wrap(
        "contents.twoColumnWatchNextResults.conversationBar.liveChatRenderer", renderer
    )


def submenu_item(token, endpoint="reloadContinuationData", title=None):
    if endpoint == "reloadContinuationData":
        item = wrap(f"continuation.{endpoint}.continuation", token)
    else:
        key = "token" if endpoint == "continuationCommand" else "continuation"
        item = wrap(f"continuationEndpoint.{endpoint}.{key}", token)
    if title is not None:
        item["title"] = title
    return item


def item_action(renderer, content):
    return wrap(f"addChatItemAction.item.{renderer}", content)


def video_info(status="live", *, top="top-token", live="live-token", **extra):
    return {
        "continuation_info": {"Top chat": top, "Live chat": live},
        "status": status,
        **extra,
    }


def patch(monkeypatch, target, value):
    monkeypatch.setattr(f"chat_downloader.sites.youtube.{target}", value)


def returns(monkeypatch, target, value):
    patch(monkeypatch, target, Mock(return_value=value))


def http_response(status_code=200, payload=None, text=""):
    return SimpleNamespace(
        status_code=status_code, text=text, json=Mock(return_value=payload)
    )


class Downloader:
    def __init__(self):
        self.session = SimpleNamespace(headers={}, cookies=CookieJar())
        self._session_post = object()
        self.header_updates = []
        self.applied_profiles = []
        self._request_profile = "youtube_web"
        self._auto_profile_fallback = True

    def update_session_headers(self, headers):
        self.header_updates.append(headers)
        self.session.headers.update(headers)

    def replace_session_headers(self, headers, managed_names):
        for name in managed_names:
            self.session.headers.pop(name, None)
        self.update_session_headers(headers)

    def apply_request_profile(self, profile_name):
        self.applied_profiles.append(profile_name)
        self._request_profile = profile_name
        return True


def script_pages(
    loop: _ContinuationLoop, pages: Iterable[object]
) -> list[tuple[str, str]]:
    """Serve one page per POST and record the active profile and requested token."""
    downloader = loop.downloader
    assert isinstance(downloader, Downloader)
    remaining = deque(pages)
    requests: list[tuple[str, str]] = []

    def post(_url, *, json, **_kwargs):
        requests.append((downloader._request_profile, json["continuation"]))
        if not remaining:
            pytest.fail("Unexpected extra YouTube continuation request")
        return http_response(payload=remaining.popleft())

    downloader._session_post = post
    return requests


def live_loop(message_groups: list[str] | None = None) -> _ContinuationLoop:
    return _ContinuationLoop(
        cast("Any", Downloader()),
        {"continuation_info": {"Live chat": "token"}, "status": "live"},
        {"INNERTUBE_API_KEY": "key"},
        ChatRequest(
            url="https://www.youtube.com/watch?v=abc",
            chat_type="live",
            message_groups=message_groups or ["messages"],
            max_attempts=2,
            retry_timeout=0,
        ),
    )
