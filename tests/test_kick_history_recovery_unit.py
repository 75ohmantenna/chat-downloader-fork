# SPDX-License-Identifier: MIT

"""Composition contracts for initial and reconnect history recovery."""

from __future__ import annotations

from datetime import datetime
from threading import Event
from unittest.mock import MagicMock, patch

import pytest

from chat_downloader.sites.kick import live_service
from chat_downloader.sites.kick.api_client import PreloadedChatState
from chat_downloader.sites.kick.constants import (
    CHAT_MESSAGE_EVENT,
    PUSHER_SUBSCRIPTION_SUCCEEDED,
)
from chat_downloader.sites.kick.errors import KickError, KickServerError
from chat_downloader.sites.kick.live_iterator import KickLiveIterator
from chat_downloader.sites.kick.live_recovery import HistoryWindow
from chat_downloader.utils.retry_utils import RetryPolicy
from chat_downloader.utils.timed_generator import TimedGenerator
from tests.kick_helpers import (
    PRIMARY_CHANNEL,
    FakeDownloader,
    FakeKickSession,
    FakeResponse,
    FakeTransport,
    build_live_chat,
    empty_response,
    load_fixture,
    message_page,
    primary_frame,
    pusher_frame,
    raw_message,
    recovery_clock,
    request,
    session_patch,
)


@pytest.mark.parametrize("filtered", [False, True])
def test_initial_subscription_recovers_recorded_dense_history_before_live(filtered):
    fixture = load_fixture("history_dense_recorded.json")
    start, end = map(datetime.fromisoformat, fixture["provenance"]["capture_interval"])
    retained = {
        row["id"]: row
        for page in fixture["reverse_pages"]
        for row in page["data"]["messages"]
        if start <= datetime.fromisoformat(row["created_at"]) <= end
    }
    preload = min(retained.values(), key=lambda row: row["created_at"])
    live = fixture["reverse_pages"][0]["data"]["messages"][0]
    session = FakeKickSession(
        [
            FakeResponse(200, load_fixture("channel_live.json")),
            FakeResponse(200, message_page([preload])),
            *(FakeResponse(200, page) for page in fixture["reverse_pages"]),
            empty_response(),
        ]
    )

    def frames(_transport):
        assert len(session.calls) == 2
        yield {"event": PUSHER_SUBSCRIPTION_SUCCEEDED, "channel": "channel.12345"}
        assert len(session.calls) == 2
        yield {"event": PUSHER_SUBSCRIPTION_SUCCEEDED, "channel": "chatrooms.54321.v2"}
        assert len(session.calls) == 7
        yield pusher_frame(CHAT_MESSAGE_EVENT, live)

    with (
        session_patch(session),
        patch.object(live_service, "time", return_value=end.timestamp() - 2),
        patch.object(
            live_service, "time_ns", return_value=int(end.timestamp() * 1_000_000_000)
        ),
        patch.object(
            live_service,
            "iter_reverse_history",
            wraps=live_service.iter_reverse_history,
        ) as recovery,
    ):
        chat = build_live_chat(
            FakeDownloader(),
            transport_factory=FakeTransport,
            frame_iterator=frames,
            request_kwargs={"message_groups": ["moderation"] if filtered else ["all"]},
        )
        messages = list(chat.chat)
    assert recovery.call_count == 1
    assert recovery.call_args.args[2] == start
    assert recovery.call_args.args[3].replace(microsecond=0) == end
    assert {row["message_id"] for row in messages} == (
        set() if filtered else set(retained)
    )
    assert len(messages) == (0 if filtered else len(retained))
    assert [row["timestamp"] for row in messages] == sorted(
        row["timestamp"] for row in messages
    )
    assert chat.diagnostics["startup_backfill_emitted_count"] == (
        0 if filtered else len(retained) - 1
    )
    assert chat.diagnostics["preloaded_filtered_count"] == int(filtered)
    assert chat.diagnostics["startup_backfill_duplicate_count"] == 1
    assert chat.diagnostics["startup_backfill_filtered_count"] == (
        len(retained) - 1 if filtered else 0
    )
    assert chat.diagnostics["live_duplicate_count"] == 1
    assert chat.diagnostics["live_filtered_count"] == 0
    assert chat.diagnostics["history_recovery_failure_count"] == 0
    assert chat.diagnostics["reconnect_backfill_emitted_count"] == 0


@pytest.mark.parametrize("preload", [empty_response(), OSError("preload unavailable")])
def test_startup_recovers_capture_start_after_slow_connection_without_preload(preload):
    epoch = 1_767_225_600
    missed = raw_message("during-setup", "2026-01-01T00:00:04Z")
    session = FakeKickSession(
        [
            FakeResponse(200, load_fixture("channel_live.json")),
            preload,
            FakeResponse(
                200,
                message_page([missed, raw_message("boundary", "2026-01-01T00:00:00Z")]),
            ),
            empty_response(),
        ]
    )
    with (
        session_patch(session),
        patch.object(live_service, "time", return_value=epoch + 0.75),
        patch.object(
            live_service, "time_ns", return_value=(epoch + 20) * 1_000_000_000
        ),
    ):
        chat = build_live_chat(
            FakeDownloader(),
            transport_factory=FakeTransport,
            frame_iterator=lambda _transport: iter(
                [primary_frame(PUSHER_SUBSCRIPTION_SUCCEEDED, {})]
            ),
        )
        assert [row["message_id"] for row in chat.chat] == ["boundary", "during-setup"]
    assert chat.diagnostics["startup_backfill_emitted_count"] == 2


def test_stop_during_backfill_leaves_one_confirming_live_event_pending():
    epoch = 1_767_225_600
    first = raw_message("first", "2026-01-01T00:00:02Z")
    live = raw_message("live", "2026-01-01T00:00:04Z")
    session = FakeKickSession(
        [
            FakeResponse(200, load_fixture("channel_live.json")),
            empty_response(),
            FakeResponse(200, message_page([first])),
            empty_response(),
        ]
    )
    with (
        session_patch(session),
        patch.object(live_service, "time", return_value=epoch),
        patch.object(live_service, "time_ns", return_value=(epoch + 4) * 10**9),
    ):
        chat = build_live_chat(
            FakeDownloader(),
            transport_factory=FakeTransport,
            frame_iterator=lambda _: iter([primary_frame(CHAT_MESSAGE_EVENT, live)]),
        )
        assert next(chat.chat)["message_id"] == "first"
        chat.close()
    assert chat.diagnostics["startup_backfill_emitted_count"] == 1
    assert chat.diagnostics["parsed_event_count"] == 1
    assert chat.diagnostics["live_pending_count"] == 1
    assert chat.diagnostics["live_emitted_count"] == 0


@pytest.mark.parametrize(
    ("duplicate", "recovered"),
    [(False, ["earlier", "later"]), (True, ["later"])],
)
def test_preload_duplicates_advance_startup_recovery_but_pins_do_not(
    duplicate, recovered
):
    epoch = 1_767_225_600
    history = [raw_message("preloaded", "2026-01-01T00:00:13Z")]
    if duplicate:
        history.insert(0, raw_message("preloaded", "2026-01-01T00:00:16Z"))
    preload = message_page(history)
    preload["data"]["pinned_message"] = {
        "id": "current-pin",
        "created_at": "2026-01-01T00:00:19Z",
    }
    session = FakeKickSession(
        [
            FakeResponse(200, load_fixture("channel_live.json")),
            FakeResponse(200, preload),
            FakeResponse(
                200,
                message_page(
                    [
                        raw_message("later", "2026-01-01T00:00:18Z"),
                        raw_message("earlier", "2026-01-01T00:00:15Z"),
                    ]
                ),
            ),
            empty_response(),
        ]
    )
    with (
        session_patch(session),
        patch.object(live_service, "time", return_value=epoch + 20),
        patch.object(
            live_service, "time_ns", return_value=(epoch + 22) * 1_000_000_000
        ),
    ):
        chat = build_live_chat(
            FakeDownloader(),
            transport_factory=FakeTransport,
            frame_iterator=lambda _: iter(
                [primary_frame(PUSHER_SUBSCRIPTION_SUCCEEDED, {})]
            ),
            request_kwargs={"message_groups": ["messages", "pins"]},
        )
        messages = list(chat.chat)

    assert [row["message_id"] for row in messages] == [
        "preloaded",
        "current-pin",
        *recovered,
    ]
    assert messages[0]["timestamp"] == (epoch + 13) * 1_000_000
    assert chat.diagnostics["preloaded_duplicate_count"] == int(duplicate)
    assert chat.diagnostics["startup_backfill_emitted_count"] == len(recovered)


def test_negotiated_capture_waits_for_scoped_primary_confirmation(monkeypatch):
    session = FakeKickSession(
        [
            FakeResponse(200, load_fixture("channel_live.json")),
            empty_response(),
            FakeResponse(
                200, message_page([raw_message("retained", "2026-01-01T00:00:07Z")])
            ),
            empty_response(),
        ]
    )
    monkeypatch.setattr(
        live_service, "KickPublicTransport", lambda **_: FakeTransport()
    )

    def frames(_transport):
        yield pusher_frame(PUSHER_SUBSCRIPTION_SUCCEEDED, {})
        yield pusher_frame(
            CHAT_MESSAGE_EVENT, raw_message("untagged", "2026-01-01T00:00:09Z")
        )
        assert len(session.calls) == 2
        yield {"event": PUSHER_SUBSCRIPTION_SUCCEEDED, "channel": "chatrooms.54321.v2"}

    with (
        session_patch(session),
        patch.object(live_service, "time", return_value=1_767_225_600),
        patch.object(live_service, "time_ns", return_value=1_767_225_612_000_000_000),
    ):
        chat = build_live_chat(FakeDownloader(), frame_iterator=frames)
        messages = list(chat.chat)

    assert [row["message_id"] for row in messages] == ["untagged", "retained"]
    assert chat.diagnostics["startup_backfill_emitted_count"] == 1


def _chat_frame(kind, second, **envelope):
    if kind == "ack":
        return {**pusher_frame(PUSHER_SUBSCRIPTION_SUCCEEDED, {}), **envelope}
    row = raw_message(f"at-{second}", f"2026-01-01T00:00:{second:02d}Z")
    return {**pusher_frame(CHAT_MESSAGE_EVENT, row), **envelope}


@pytest.mark.parametrize("confirming", ["ack", "text"])
@pytest.mark.parametrize(
    ("kind", "envelope"),
    [
        ("ack", {}),
        ("text", {}),
        ("ack", {"channel": "channel.12345"}),
        ("text", {"channel": "chatrooms.54321"}),
        ("text", {"channel": "chatrooms.99999.v2"}),
        ("text", {"channel": PRIMARY_CHANNEL, "source": "public_rest"}),
    ],
    ids=[
        "untagged-ack",
        "untagged-text",
        "global-ack",
        "other-feed-text",
        "other-chatroom-text",
        "public-rest-text",
    ],
)
def test_injected_and_default_transports_recover_from_primary_frames_only(
    monkeypatch, kind, envelope, confirming
):
    """Other frames never open a window or advance progress on either path."""
    epoch = 1_767_225_600

    def capture(**transport):
        session = FakeKickSession(
            [
                FakeResponse(200, load_fixture("channel_live.json")),
                empty_response(),
                FakeResponse(
                    200, message_page([raw_message("setup", "2026-01-01T00:00:05Z")])
                ),
                empty_response(),
                FakeResponse(
                    200, message_page([raw_message("missed", "2026-01-01T00:00:12Z")])
                ),
                empty_response(),
            ]
        )
        requests = []
        connections = iter(
            [
                [
                    _chat_frame(kind, 10, **envelope),
                    _chat_frame(confirming, 11, channel=PRIMARY_CHANNEL),
                    _chat_frame(kind, 16, **envelope),
                    ConnectionError("drop"),
                ],
                [
                    _chat_frame(kind, 17, **envelope),
                    _chat_frame(confirming, 18, channel=PRIMARY_CHANNEL),
                ],
            ]
        )

        def frames(_transport):
            for frame in next(connections):
                if isinstance(frame, Exception):
                    raise frame
                yield frame
                requests.append(len(session.calls))

        with (
            session_patch(session),
            recovery_clock((10, 11, 16, 17, 18)),
            patch.object(
                live_service,
                "iter_reverse_history",
                wraps=live_service.iter_reverse_history,
            ) as history,
        ):
            chat = build_live_chat(FakeDownloader(), frame_iterator=frames, **transport)
            delivered = [row["message_id"] for row in chat.chat]
        windows = [
            tuple(int(bound.timestamp()) - epoch for bound in call.args[2:4])
            for call in history.call_args_list
        ]
        return requests, windows, delivered, session.calls, chat.diagnostics

    monkeypatch.setattr(
        live_service, "KickPublicTransport", lambda **_: FakeTransport()
    )
    injected, default = capture(transport_factory=FakeTransport), capture()
    assert injected == default

    requests, windows, delivered, _calls, diagnostics = injected
    # Only the second frame of each connection may request history.
    assert requests == [2, 4, 4, 4, 6]
    # Progress comes from the primary message, or else from startup history.
    text = confirming == "text"
    assert windows == [(0, 11), (11 if text else 8, 18)]
    stray = kind == "text"
    assert delivered == [
        *["at-10"] * stray,
        "setup",
        *["at-11"] * text,
        *["at-16", "at-17"] * stray,
        "missed",
        *["at-18"] * text,
    ]
    assert diagnostics["startup_backfill_emitted_count"] == 1
    assert diagnostics["reconnect_backfill_emitted_count"] == 1
    assert diagnostics["reconnect_backfill_truncated_microseconds"] == (
        0 if text else 3_000_000
    )


def test_failed_recovery_sorts_partial_pages_and_records_failure():
    client = MagicMock()
    client.fetch_message_page.side_effect = [
        message_page(
            [raw_message("newer", "2026-01-01T00:00:19Z")], cursor="1767225619000000"
        ),
        message_page(
            [raw_message("older", "2026-01-01T00:00:12Z")], cursor="1767225612000000"
        ),
        KickError("history unavailable"),
    ]
    client.fetch_preloaded_chat_state.side_effect = OSError("snapshot unavailable")
    diagnostics = live_service._KickLiveDiagnostics()
    messages = list(
        live_service._iter_reconnect_backfill(
            MagicMock(_kick_client=client),
            "123",
            "creator",
            HistoryWindow(1_767_225_610_000_000, 1_767_225_620_000_000),
            request(),
            record_diagnostic=diagnostics.increment,
        )
    )
    assert [row["message_id"] for row in messages] == ["older", "newer"]
    assert diagnostics.summary["history_recovery_failure_count"] == 1


@pytest.mark.parametrize("cancel_before_fetch", [True, False])
def test_cancelled_recovery_does_not_refresh_or_emit(cancel_before_fetch):
    cancelled = Event()
    client = MagicMock()

    def fetch(*args, **kwargs):
        cancelled.set()
        return message_page([raw_message("late", "2026-01-01T00:00:19Z")])

    client.fetch_message_page.side_effect = fetch
    if cancel_before_fetch:
        cancelled.set()
    assert (
        list(
            live_service._iter_reconnect_backfill(
                MagicMock(_kick_client=client),
                "123",
                "creator",
                HistoryWindow(1_767_225_610_000_000, 1_767_225_620_000_000),
                request(),
                cancelled=cancelled,
            )
        )
        == []
    )
    client.fetch_preloaded_chat_state.assert_not_called()
    assert client.fetch_message_page.call_count == int(not cancel_before_fetch)


@pytest.mark.parametrize("retry_timeout", [0, -1])
@pytest.mark.parametrize("failure", [OSError, KickServerError])
def test_cancelled_failing_history_request_stops_worker_before_retry(
    retry_timeout, failure
):
    entered, release = Event(), Event()
    client = MagicMock()
    control = KickLiveIterator()

    def fetch(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        if client.fetch_message_page.call_count == 1:
            raise failure("request failed after cancellation")
        return message_page([raw_message("late", "2026-01-01T00:00:19Z")])

    client.fetch_message_page.side_effect = fetch
    control.source = live_service._iter_reconnect_backfill(
        MagicMock(_kick_client=client),
        "123",
        "creator",
        HistoryWindow(1_767_225_610_000_000, 1_767_225_620_000_000),
        request(max_attempts=3, retry_timeout=retry_timeout),
        cancelled=control.stopped,
    )
    with (
        patch.object(RetryPolicy, "wait") as wait,
        patch.object(control, "close", wraps=control.close) as close,
    ):
        source = TimedGenerator(control)
        try:
            assert entered.wait(5)
            source.close()
            assert control.stopped.is_set()
        finally:
            # Release the in-flight request even when a regression assertion fails.
            control.request_stop()
            release.set()
            source._worker.join(5)
            source.close()
        assert not source._worker.is_alive()
        close.assert_called_once()
        assert list(source) == []
        wait.assert_not_called()
    assert client.fetch_message_page.call_count == 1
    client.fetch_preloaded_chat_state.assert_not_called()


def test_cancellation_during_pin_refresh_discards_late_results():
    cancelled = Event()
    client = MagicMock()
    client.fetch_message_page.return_value = message_page(
        [raw_message("late", "2026-01-01T00:00:19Z")]
    )

    def refresh(*args):
        cancelled.set()
        return PreloadedChatState([], None)

    client.fetch_preloaded_chat_state.side_effect = refresh
    assert (
        list(
            live_service._iter_reconnect_backfill(
                MagicMock(_kick_client=client),
                "123",
                "creator",
                HistoryWindow(1_767_225_610_000_000, 1_767_225_620_000_000),
                request(),
                cancelled=cancelled,
            )
        )
        == []
    )
    client.fetch_preloaded_chat_state.assert_called_once()
