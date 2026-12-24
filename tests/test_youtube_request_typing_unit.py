# SPDX-License-Identifier: MIT

"""Unit tests for typed request flow through YouTube site entry methods."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from chat_downloader.errors import ParsingError
from chat_downloader.models import ChatRequest
from chat_downloader.runtime.capture_manifest import RunManifest, effective_window
from chat_downloader.sites.base import BaseChatDownloader
from chat_downloader.sites.models import Chat
from chat_downloader.sites.youtube.chat_streams import YouTubeChatStreamsMixin
from chat_downloader.sites.youtube.chat_users_retrieval import (
    YouTubeChatUsersRetrievalMixin,
)


class _Streams(YouTubeChatStreamsMixin):
    _coerce_chat_request = staticmethod(BaseChatDownloader._coerce_chat_request)

    def __init__(self, **details):
        self.details = {"title": "Example", **details}
        self.initial_request = self.message_params = None

    def _get_initial_video_info(self, video_id, params, video_type="video"):
        self.initial_request = params
        return self.details, {}

    def _get_chat_messages(self, initial_info, ytcfg, params, diagnostics=None):
        self.message_params = params
        return iter(())


def test_youtube_video_entry_accepts_chat_request_and_bridges_later() -> None:
    request = ChatRequest(url="https://www.youtube.com/watch?v=abc", max_messages=3)
    downloader = _Streams()

    chat = downloader.get_chat_by_video_id("abc", request)

    assert isinstance(chat, Chat)
    assert downloader.initial_request is request
    assert downloader.message_params is request


def test_youtube_live_time_bounds_warn_and_record_an_unbounded_window(caplog) -> None:
    request = ChatRequest(url="https://www.youtube.com/watch?v=abc", end_time=30)

    with _Streams(status="live").get_chat_by_video_id("abc", request) as chat:
        assert chat._request_window == {
            "start_time": None,
            "end_time": None,
            "time_basis": "recording",
        }

    assert "--start_time and --end_time apply only to YouTube replay" in caplog.text
    assert "Use --timeout to limit live capture duration" in caplog.text


def test_youtube_live_manifest_keeps_requested_and_nulls_effective_window(
    tmp_path,
) -> None:
    parameters = {"start_time": "-00:01:30", "end_time": 30}
    request = ChatRequest(url="https://www.youtube.com/watch?v=abc", **parameters)
    manifest = RunManifest(str(tmp_path / "run.json"), None, parameters=parameters)

    with _Streams(status="live").get_chat_by_video_id("abc", request) as chat:
        assert manifest.selected_window == {"start_time": -90, "end_time": 30}
        assert effective_window(chat, parameters) == {
            "start_time": None,
            "end_time": None,
            "time_basis": "recording",
        }


def test_youtube_channel_live_time_bounds_warn_once_and_report_unbounded(
    caplog,
) -> None:
    class Users(YouTubeChatUsersRetrievalMixin, _Streams):
        def get_user_videos(self, **_kwargs):
            return iter([{"video_id": "abc", "video_type": "LIVE", "title": "Live"}])

        def _get_chat_messages(self, initial_info, ytcfg, params, diagnostics=None):
            self.message_params = params
            return iter([{"message_type": "text_message"}])

    parameters = {"start_time": "-00:01:30", "end_time": 30}
    request = ChatRequest(url="https://www.youtube.com/@example/live", **parameters)
    downloader = Users(status="live")

    chat_item = downloader._get_chat_by_user_args({"handle": "example"}, request)
    assert next(chat_item.chat) == {"message_type": "text_message"}

    assert effective_window(chat_item, parameters) == {
        "start_time": None,
        "end_time": None,
        "time_basis": "recording",
    }
    assert downloader.message_params.start_time is None
    assert downloader.message_params.end_time is None
    assert caplog.text.count("apply only to YouTube replay") == 1


@pytest.mark.parametrize("status", ["past", "was_live", "post_live"])
def test_youtube_replay_time_bounds_stay_in_effect(caplog, status) -> None:
    request = ChatRequest(
        url="https://www.youtube.com/watch?v=abc", start_time=10, end_time=30
    )
    downloader = _Streams(status=status)

    with downloader.get_chat_by_video_id("abc", request) as chat:
        assert chat._request_window is None
        assert effective_window(chat, {"start_time": 10, "end_time": 30}) == {
            "start_time": 10,
            "end_time": 30,
            "time_basis": "recording",
        }

    assert downloader.message_params is request
    assert "apply only to YouTube replay" not in caplog.text


@pytest.mark.parametrize(
    ("kind", "identifier"), [("video", "vid-1"), ("clip", "clip-1")]
)
def test_youtube_match_wrapper_dispatches_identifier_and_request(
    kind, identifier
) -> None:
    class Streams(YouTubeChatStreamsMixin):
        pass

    setattr(
        Streams, f"get_chat_by_{kind}_id", lambda self, value, params: (value, params)
    )
    request = ChatRequest(url="https://www.youtube.com/watch?v=abc")
    result = getattr(Streams(), f"_get_chat_by_{kind}_id")(
        SimpleNamespace(group=lambda _name: identifier),
        request,
    )
    assert result == (identifier, request)
    assert result[1] is request


def test_youtube_video_initialization_keeps_request_typed_for_video_metadata() -> None:
    class DummyVideoInitialization:
        _coerce_chat_request = staticmethod(BaseChatDownloader._coerce_chat_request)

        def __init__(self) -> None:
            self.parse_request = None

        def _parse_video_data(self, video_id, params, video_type="video"):
            self.parse_request = params
            return (
                {"status": "live", "continuation_info": {"Live chat": "token"}},
                {},
                {"contents": {}},
                {},
            )

    from chat_downloader.sites.youtube.video_initialization import (
        YouTubeVideoInitializationMixin,
    )

    class DummyDownloader(YouTubeVideoInitializationMixin, DummyVideoInitialization):
        pass

    request = ChatRequest(url="https://www.youtube.com/watch?v=abc")
    downloader = DummyDownloader()

    downloader._get_initial_video_info("abc", request)

    assert downloader.parse_request is request


def test_youtube_clip_entry_updates_times_without_mutating_request() -> None:
    request = ChatRequest(
        url="https://www.youtube.com/clip/abc",
        start_time=5,
        end_time=None,
    )
    downloader = _Streams(clip_start_time=10, clip_end_time=70)

    chat = downloader.get_chat_by_clip_id("abc", request)

    assert downloader.initial_request is request
    assert request.start_time == 5
    assert request.end_time is None
    assert isinstance(downloader.message_params, ChatRequest)
    assert downloader.message_params.start_time == 15
    assert downloader.message_params.end_time == 70
    assert chat._request_window == {
        "start_time": 15,
        "end_time": 70,
        "time_basis": "recording",
    }


def test_youtube_user_retrieval_keeps_request_typed_until_discovery_boundary() -> None:
    class DummyYouTubeUsers(YouTubeChatUsersRetrievalMixin):
        _coerce_chat_request = staticmethod(BaseChatDownloader._coerce_chat_request)

        def __init__(self) -> None:
            self.discovery_params = None
            self.video_request = None

        def get_user_videos(self, **kwargs):
            self.discovery_params = kwargs["params"]
            return iter(
                [
                    {
                        "video_id": "abc123",
                        "video_type": "LIVE",
                        "title": "Active stream",
                    },
                ],
            )

        def get_chat_by_video_id(self, video_id, params):
            self.video_request = params
            return Chat(
                iter([{"message_type": "text_message"}]),
                title="Live",
                id=video_id,
            )

    request = ChatRequest(
        url="https://www.youtube.com/@example/live",
        ignore=["skip-me"],
    )
    downloader = DummyYouTubeUsers()

    chat_item = downloader._get_chat_by_user_args({"handle": "example"}, request)
    first_message = next(chat_item.chat)

    assert first_message["message_type"] == "text_message"
    assert downloader.discovery_params is request
    assert downloader.video_request is request


@pytest.mark.parametrize(
    ("start", "end", "window", "polls"),
    [
        (-5, 90, (10, 70), True),
        (10, 90, (20, 70), True),
        (61, None, (70, 70), False),
        (None, -1, (10, 10), False),
    ],
)
def test_clip_windows_are_restricted_to_the_clip(start, end, window, polls) -> None:
    downloader = _Streams(clip_start_time=10, clip_end_time=70)
    request = ChatRequest(start_time=start, end_time=end)
    chat = downloader.get_chat_by_clip_id("abc", request)
    assert list(chat) == []
    # The clip keeps its own length, whatever part of it was requested.
    assert chat._recording_duration == 60
    assert chat._request_window == {
        "start_time": window[0],
        "end_time": window[1],
        "time_basis": "recording",
    }
    if polls:
        assert (
            downloader.message_params.start_time,
            downloader.message_params.end_time,
        ) == window
    else:
        assert downloader.message_params is None


def test_inverted_clip_metadata_fails_before_clamping() -> None:
    downloader = _Streams(clip_start_time=70, clip_end_time=10)
    with pytest.raises(ParsingError, match="Could not determine clip time range"):
        downloader.get_chat_by_clip_id("abc", ChatRequest())
    assert downloader.message_params is None
