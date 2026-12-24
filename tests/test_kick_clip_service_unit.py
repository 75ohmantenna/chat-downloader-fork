# SPDX-License-Identifier: MIT

"""Offline coverage for Kick clip replay metadata and composition."""

from __future__ import annotations

import json
from contextlib import closing
from unittest.mock import Mock

import pytest

from chat_downloader import ChatDownloader
from chat_downloader.errors import (
    CaptchaChallengeRequired,
    NoChatReplay,
    RetriesExceeded,
)
from chat_downloader.models import ChatRequest
from chat_downloader.runtime.capture_manifest import replay_complete
from chat_downloader.runtime.runner import RunResult, execute_run
from chat_downloader.sites.kick import clip_service
from chat_downloader.sites.kick.api_client import KickApiClient
from chat_downloader.sites.kick.errors import (
    KickCountryBlocked,
    KickError,
    KickVideoNotFound,
    KickVideoRestricted,
)
from chat_downloader.sites.kick.extractor import KickChatDownloader
from chat_downloader.sites.kick.replay_service import get_vod_chat
from tests.kick_helpers import (
    FakeKickSession,
    FakeResponse,
    load_fixture,
    message_page,
    raw_message,
)

CLIP_ID = "clip_01M0BHEHDAX2NEAGXG0DA8V9S5"
VIDEO_ID = "b190fd3b-82e6-4b88-b33c-4b6deae0f968"
WEBSITE_VIDEO_ID = "01a016f6-2428-7600-beea-25a1621e91a4"


def _video_metadata(**fields):
    return {
        "livestream": {
            "session_title": "N3on x Newman Family",
            "start_time": "2026-08-18T22:20:25+00:00",
            "duration": 16_617_000,
            "channel": {"id": 1227772},
            **fields,
        }
    }


def _website_video_metadata(**fields):
    return {
        "data": {
            "id": WEBSITE_VIDEO_ID,
            "channel": {"id": 1227772, "slug": "n3on"},
            "start_time": "2026-08-18T22:20:25Z",
            "duration": 16_617,
            "status": "public",
            "is_live": False,
            **fields,
        }
    }


def test_clip_malformed_timestamp_prevents_complete_certification() -> None:
    page = {
        "data": {
            "messages": [
                raw_message("inside", "2026-08-18T22:55:22Z", content="inside"),
                raw_message("broken", "not-a-timestamp", content="broken"),
            ],
            "cursor": None,
        }
    }
    session = FakeKickSession(
        [
            FakeResponse(200, load_fixture("clip_metadata.json")),
            FakeResponse(200, _video_metadata()),
            FakeResponse(200, page),
        ]
    )
    client = KickApiClient(session=session, mobile_session=session)
    chat = clip_service.get_clip_chat(
        "n3on",
        CLIP_ID,
        ChatRequest(max_attempts=1, interruptible_retry=False),
        api_client=client,
    )
    assert [item["message_id"] for item in chat] == ["inside"]
    assert chat.diagnostics["malformed_timestamp"] == 1
    result = RunResult(success=True, termination_reason="completed")
    result.observe_provider(chat, None)
    assert not replay_complete(chat, result)


def _client():
    client = Mock()
    client.fetch_clip_metadata.return_value = load_fixture("clip_metadata.json")
    client.fetch_video_metadata.return_value = _video_metadata()
    client.fetch_mobile_clip_metadata.return_value = load_fixture(
        "clip_metadata_mobile.json"
    )
    client.fetch_web_video_metadata.side_effect = KickVideoNotFound("missing")
    client.fetch_message_page.return_value = message_page([])
    return client


def _get_chat(client, *, request=None, clip_id=CLIP_ID):
    return clip_service.get_clip_chat(
        "n3on",
        clip_id,
        request or ChatRequest(max_attempts=1, interruptible_retry=False),
        api_client=client,
    )


@pytest.mark.parametrize(
    ("path", "mobile", "offset", "time_basis", "origin"),
    [
        pytest.param(
            f"videos/{VIDEO_ID}", False, 600, "recording", 1787091625000000, id="vod"
        ),
        pytest.param(
            f"clips/{CLIP_ID}", False, 10, "clip", 1787093663000000, id="web-clip"
        ),
        pytest.param(
            f"clips/{CLIP_ID}", True, 10, "clip", 1787093661000000, id="mobile-clip"
        ),
    ],
)
@pytest.mark.parametrize("empty", [True, False], ids=["empty", "seek"])
def test_run_manifest_uses_absolute_kick_replay_origin(
    monkeypatch, tmp_path, path, mobile, offset, time_basis, origin, empty
):
    client = _client()
    if mobile:
        client.fetch_clip_metadata.side_effect = KickError("web unavailable")
    monkeypatch.setattr(KickChatDownloader, "_kick_client", property(lambda _: client))
    manifest = tmp_path / "run.json"
    start, end = (0, 0) if empty else (offset, offset + 1)

    result = execute_run(
        ChatDownloader,
        url=f"https://kick.com/n3on/{path}",
        start_time=start,
        end_time=end,
        max_attempts=1,
        require_complete=True,
        run_manifest=str(manifest),
        quiet=True,
    )

    assert result.success, result.error_message
    report = json.loads(manifest.read_text())
    assert report["replay_complete"] is True
    assert report["message_count"] == 0
    counters = report["provider_diagnostics"]
    assert counters["raw_records"] == counters["emitted_records"] == 0
    assert counters["pages"] == counters.get("empty_pages", 0) == int(not empty)
    assert report["recording"]["start_time"] == origin
    assert report["effective_window"] == {
        "start_time": start,
        "end_time": end,
        "time_basis": time_basis,
    }
    if empty:
        assert report["termination_reason"] == "empty_window"
        client.fetch_message_page.assert_not_called()
    else:
        client.fetch_message_page.assert_called_once()


def test_kick_replay_manifest_reports_record_selection_and_loss(monkeypatch, tmp_path):
    client = _client()
    inside = "2026-08-18T22:20:28Z"
    client.fetch_message_page.side_effect = [
        message_page([], cursor="older"),
        message_page(
            [
                raw_message("early", "2026-08-18T22:20:25Z"),
                raw_message("late", "2026-08-18T22:20:31Z"),
                raw_message("keep", inside, content="PRIVATE"),
                raw_message("keep", inside),
                raw_message("filter", inside, type="subscription"),
                raw_message("bad-time", "invalid"),
                raw_message(None, inside),
                None,
            ]
        ),
    ]
    monkeypatch.setattr(KickChatDownloader, "_kick_client", property(lambda _: client))
    manifest = tmp_path / "run.json"
    result = execute_run(
        ChatDownloader,
        url=f"https://kick.com/n3on/videos/{VIDEO_ID}",
        start_time=1,
        end_time=5,
        message_groups=["messages"],
        run_manifest=str(manifest),
        quiet=True,
    )

    assert result.success, result.error_message
    report = json.loads(manifest.read_text())
    assert report["message_count"] == 1
    assert report["replay_complete"] is False
    assert "PRIVATE" not in manifest.read_text()
    assert report["provider_diagnostics"] == {
        "pages": 2,
        "empty_pages": 1,
        "raw_records": 8,
        "skipped_records": 5,
        "before_start": 1,
        "after_end": 1,
        "malformed_timestamp": 1,
        "malformed_object": 1,
        "parse_error": 1,
        "filtered_records": 1,
        "duplicate_records": 1,
        "selected_records": 1,
        "emitted_records": 1,
    }


def test_checkpoint_limits_kick_emissions_at_clip_start(monkeypatch, tmp_path):
    client = _client()
    client.fetch_message_page.return_value = message_page(
        [
            raw_message("later", "2026-08-18T22:54:26Z"),
            raw_message("second", "2026-08-18T22:54:23Z"),
            raw_message("first", "2026-08-18T22:54:23Z"),
        ]
    )
    monkeypatch.setattr(KickChatDownloader, "_kick_client", property(lambda _: client))
    output = tmp_path / "clip.jsonl"
    params = {
        "url": f"https://kick.com/n3on/clips/{CLIP_ID}",
        "output": [str(output), str(tmp_path / "clip.txt")],
        "resume": str(tmp_path / "checkpoint.json"),
        "verify_output": True,
        "quiet": True,
    }
    first = execute_run(ChatDownloader, **params, max_messages=1)
    assert first.success, first.error_message
    assert first.termination_reason == "message_limit"
    assert first.provider_diagnostics["selected_records"] == 3
    assert first.provider_diagnostics["emitted_records"] == first.message_count == 1

    second = execute_run(ChatDownloader, **params, require_complete=True)
    assert second.success, second.error_message
    assert second.provider_diagnostics["checkpoint_overlap_suppressed"] == 1
    assert second.provider_diagnostics["emitted_records"] == 3
    assert second.message_count == 2
    rows = [json.loads(line) for line in output.read_text().splitlines()]
    assert [row["message_id"] for row in rows] == ["first", "second", "later"]
    assert [row["time_in_seconds"] for row in rows] == [0, 0, 3]


def test_empty_clip_window_completes_on_capture_and_resume(monkeypatch, tmp_path):
    client = _client()
    monkeypatch.setattr(KickChatDownloader, "_kick_client", property(lambda _: client))
    checkpoint = tmp_path / "checkpoint.json"
    outputs = [tmp_path / "clip.jsonl", tmp_path / "clip.txt"]

    for name in ("initial", "resumed"):
        manifest = tmp_path / f"{name}.json"
        result = execute_run(
            ChatDownloader,
            url=f"https://kick.com/n3on/clips/{CLIP_ID}",
            start_time=9,
            end_time=9,
            output=[str(path) for path in outputs],
            resume=str(checkpoint),
            run_manifest=str(manifest),
            verify_output=True,
            require_complete=True,
            quiet=True,
        )
        assert result.success, result.error_message
        assert result.parity_status == "passed"
        assert result.termination_reason == "empty_window"
        assert json.loads(manifest.read_text())["replay_complete"] is True
        state = json.loads(checkpoint.read_text())
        assert state["completed"] is True
        assert state["total"] == 0
        assert state["offset"] is None
        assert not any(path.exists() for path in outputs)
    client.fetch_message_page.assert_not_called()


def test_subscriber_only_source_vod_uses_public_mobile_clip_replay():
    recorded = load_fixture("video_subscriber_only_recorded.json")
    primary = FakeKickSession(
        [
            FakeResponse(200, load_fixture("clip_metadata.json")),
            FakeResponse(recorded["http_status"], recorded["response"]),
            FakeResponse(
                200,
                message_page(
                    [
                        raw_message("end", "2026-08-18T22:55:21Z"),
                        raw_message("start", "2026-08-18T22:54:21Z"),
                        raw_message("before", "2026-08-18T22:54:20Z"),
                    ],
                    cursor=None,
                ),
            ),
        ]
    )
    mobile = FakeKickSession(
        [FakeResponse(200, load_fixture("clip_metadata_mobile.json"))]
    )
    website = FakeKickSession([])
    chat = _get_chat(
        KickApiClient(session=primary, mobile_session=mobile, web_session=website)
    )
    messages = list(chat)
    assert [item["message_id"] for item in messages] == ["start", "end"]
    assert [item["time_in_seconds"] for item in messages] == [0, 60]
    assert chat.diagnostics["transport"]["http_status_counts"] == {"200": 3, "403": 1}
    result = RunResult(success=True, termination_reason="completed")
    result.observe_provider(chat, None)
    assert replay_complete(chat, result)
    assert mobile.requested_urls == [f"https://mobile.kick.com/api/v1/clips/{CLIP_ID}"]
    assert website.calls == []


def test_subscriber_only_vod_replay_remains_unavailable():
    recorded = load_fixture("video_subscriber_only_recorded.json")
    primary = FakeKickSession(
        [FakeResponse(recorded["http_status"], recorded["response"])]
    )
    mobile = FakeKickSession([])
    with pytest.raises(KickVideoRestricted, match="requires a channel subscription"):
        get_vod_chat(
            "n3on",
            VIDEO_ID,
            ChatRequest(),
            api_client=KickApiClient(session=primary, mobile_session=mobile),
        )
    assert mobile.calls == []


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"channel": {"id": 999}}, "different channel ids"),
        ({"duration": 30}, "different durations"),
    ],
)
def test_restricted_vod_fallback_rejects_conflicting_mobile_evidence(changes, message):
    recorded = load_fixture("video_subscriber_only_recorded.json")
    primary = FakeKickSession(
        [
            FakeResponse(200, load_fixture("clip_metadata.json")),
            FakeResponse(recorded["http_status"], recorded["response"]),
        ]
    )
    payload = load_fixture("clip_metadata_mobile.json")
    payload["data"].update(changes)
    mobile = FakeKickSession([FakeResponse(200, payload)])
    with pytest.raises(KickError, match=message):
        _get_chat(KickApiClient(session=primary, mobile_session=mobile))
    assert len(primary.calls) == 2


@pytest.mark.parametrize("denial", ["challenge", "wrong_uuid", "country"])
def test_source_vod_denials_do_not_activate_mobile_fallback(denial):
    payload = load_fixture("video_subscriber_only_recorded.json")["response"]
    if denial == "wrong_uuid":
        payload["uuid"] = "00000000-0000-4000-8000-000000000001"
    response = (
        FakeResponse(403, payload, text="<html>challenge</html>")
        if denial == "challenge"
        else FakeResponse(423 if denial == "country" else 403, payload)
    )
    primary = FakeKickSession(
        [FakeResponse(200, load_fixture("clip_metadata.json")), response]
    )
    mobile = FakeKickSession([])
    error = KickCountryBlocked if denial == "country" else CaptchaChallengeRequired
    with pytest.raises(error):
        _get_chat(KickApiClient(session=primary, mobile_session=mobile))
    assert mobile.calls == []


@pytest.mark.parametrize(
    ("web_status", "timestamps", "cursor"),
    [
        (200, ["22:55:23", "22:55:22", "22:54:23", "22:54:22"], "1787093724000000"),
        (404, ["22:55:21", "22:54:22", "22:54:21", "22:54:20"], "1787093722000000"),
        (500, ["22:55:21", "22:54:22", "22:54:21", "22:54:20"], "1787093722000000"),
    ],
)
def test_clip_replay_composes_metadata_cursor_and_parser(
    web_status, timestamps, cursor
):
    records = [
        raw_message(identifier, f"2026-08-18T{timestamp}Z", content=identifier)
        for identifier, timestamp in zip(
            ["at-end", "inside", "at-start", "before"], timestamps, strict=True
        )
    ]
    web = web_status == 200
    session = FakeKickSession(
        [
            FakeResponse(web_status, load_fixture("clip_metadata.json") if web else {}),
            FakeResponse(
                200,
                _video_metadata() if web else load_fixture("clip_metadata_mobile.json"),
            ),
            FakeResponse(200, message_page(records, cursor=None)),
        ]
    )
    website = FakeKickSession([FakeResponse(404, {})])
    chat = _get_chat(
        KickApiClient(session=session, mobile_session=session, web_session=website)
    )
    assert (chat.title, chat.status, chat.video_type, chat.id) == (
        "woah",
        "completed",
        "clip",
        CLIP_ID,
    )
    assert (chat.start_time, chat.duration) == (0, 60)
    assert [row["message_id"] for row in chat] == ["at-start", "inside", "at-end"]
    replay_calls = [
        options
        for url, options in session.calls
        if url == "https://kick.com/api/v2/channels/1227772/messages"
    ]
    assert len(replay_calls) == 1
    assert replay_calls[0]["params"] == {"cursor": cursor}
    assert len(website.calls) == (0 if web else 1)


@pytest.mark.parametrize("missing_legacy", [False, True], ids=["clip", "source-vod"])
def test_mobile_website_vod_preserves_clip_boundaries(missing_legacy):
    primary = FakeKickSession(
        [
            *(
                [
                    FakeResponse(200, load_fixture("clip_metadata.json")),
                    FakeResponse(404, {}),
                    FakeResponse(200, {"id": 1227772, "slug": "n3on"}),
                ]
                if missing_legacy
                else [FakeResponse(404, {})]
            ),
            FakeResponse(
                200,
                message_page(
                    [
                        raw_message("after", "2026-08-18T22:55:24Z"),
                        raw_message("at-end", "2026-08-18T22:55:23Z"),
                        raw_message("at-start", "2026-08-18T22:54:23Z"),
                        raw_message("keyframe-lead", "2026-08-18T22:54:21Z"),
                    ]
                ),
            ),
        ]
    )
    mobile_payload = load_fixture("clip_metadata_mobile.json")
    if not missing_legacy:
        del mobile_payload["data"]["started_at"]
    mobile = FakeKickSession([FakeResponse(200, mobile_payload)])
    website = FakeKickSession(
        ([FakeResponse(404, {})] if missing_legacy else [])
        + [FakeResponse(200, _website_video_metadata(duration=2098))]
    )
    with (
        closing(
            KickApiClient(session=primary, mobile_session=mobile, web_session=website)
        ) as client,
        closing(_get_chat(client)) as chat,
    ):
        rows = list(chat)
    assert [(row["message_id"], row["time_in_seconds"]) for row in rows] == [
        ("at-start", 0),
        ("at-end", 60),
    ]
    assert chat._recording_start_time == 1787093663000000
    assert chat._recording_duration == 60
    assert chat._request_window == {
        "start_time": 0,
        "end_time": 60,
        "time_basis": "clip",
    }
    assert chat.diagnostics["history_complete"] is True
    assert primary.calls[-1][1]["params"] == {"cursor": "1787093724000000"}
    endpoint = "https://web.kick.com/api/v1/channels/1227772/videos/"
    expected_paths = (
        [VIDEO_ID, WEBSITE_VIDEO_ID] if missing_legacy else [WEBSITE_VIDEO_ID]
    )
    assert website.requested_urls == [endpoint + path for path in expected_paths]


@pytest.mark.parametrize(
    ("video", "web_offset"),
    [
        ({}, None),
        ({"id": "../other", "offset": 2038}, None),
        ({"id": WEBSITE_VIDEO_ID, "offset": None}, None),
        ({"id": WEBSITE_VIDEO_ID, "offset": True}, None),
        ({"id": WEBSITE_VIDEO_ID, "offset": -1}, None),
        ({"id": WEBSITE_VIDEO_ID, "offset": float("inf")}, None),
        ({"id": WEBSITE_VIDEO_ID, "offset": 1e100}, None),
        ({"id": WEBSITE_VIDEO_ID, "offset": 10**400}, None),
        ({"id": WEBSITE_VIDEO_ID, "offset": 2039}, 2038),
    ],
)
def test_unusable_or_conflicting_mobile_video_link_uses_timestamp(video, web_offset):
    client = _client()
    web_clip = client.fetch_clip_metadata.return_value["clip"]
    del web_clip["vod"]
    web_clip["vod_starts_at"] = web_offset
    client.fetch_mobile_clip_metadata.return_value["data"]["video"] = video

    chat = _get_chat(client)

    assert chat._recording_start_time == 1787093661000000
    client.fetch_web_video_metadata.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        {"id": VIDEO_ID},
        {"channel": {"id": 999, "slug": "n3on"}},
        {"channel": {"id": 1227772, "slug": "another-channel"}},
        {"status": "private"},
        {"is_live": None},
        {"start_time": "1970-01-01T00:00:00Z"},
        {"start_time": "bad"},
        {"duration": 2037},
        {"duration": 2097},
        {"duration": 10**400},
    ],
)
def test_unusable_mobile_source_vod_uses_timestamp(changes):
    client = _client()
    client.fetch_clip_metadata.side_effect = KickError("web clip unavailable")
    client.fetch_web_video_metadata.side_effect = None
    client.fetch_web_video_metadata.return_value = _website_video_metadata(**changes)

    chat = _get_chat(client)

    assert chat._recording_start_time == 1787093661000000
    client.fetch_web_video_metadata.assert_called_once_with("1227772", WEBSITE_VIDEO_ID)


@pytest.mark.parametrize("error_type", [CaptchaChallengeRequired, KickCountryBlocked])
def test_mobile_source_vod_challenge_and_country_block_remain_terminal(error_type):
    client = _client()
    primary = KickError("web clip unavailable")
    client.fetch_clip_metadata.side_effect = primary
    client.fetch_web_video_metadata.side_effect = error_type("blocked")

    with pytest.raises(error_type, match="blocked") as caught:
        _get_chat(client)

    assert caught.value.__cause__ is primary
    client.fetch_message_page.assert_not_called()


def test_mobile_source_vod_failure_keeps_timestamp_validation_and_original_cause():
    client = _client()
    primary = KickError("web clip unavailable")
    client.fetch_clip_metadata.side_effect = primary
    client.fetch_web_video_metadata.side_effect = RetriesExceeded("unavailable")
    del client.fetch_mobile_clip_metadata.return_value["data"]["started_at"]

    with pytest.raises(KickError, match="invalid started_at") as caught:
        _get_chat(client)

    assert caught.value.__cause__ is primary
    client.fetch_message_page.assert_not_called()


@pytest.mark.parametrize(
    ("mobile", "cursor"),
    [(False, "1787093724000000"), (True, "1787093722000000")],
)
def test_clip_bounds_are_relative_clamped_and_do_not_mutate_request(mobile, cursor):
    client = _client()
    if mobile:
        client.fetch_clip_metadata.side_effect = KickError("web unavailable")
    request = ChatRequest(start_time=10, end_time=90)
    chat = _get_chat(client, request=request)
    assert (request.start_time, request.end_time) == (10, 90)
    assert (chat.start_time, chat.duration) == (10, 50)
    assert chat._recording_duration == 60
    assert chat._request_window == {
        "start_time": 10,
        "end_time": 60,
        "time_basis": "clip",
    }
    assert list(chat) == []
    client.fetch_message_page.assert_called_once_with("1227772", cursor=cursor)
    if not mobile:
        client.fetch_mobile_clip_metadata.assert_not_called()


@pytest.mark.parametrize(
    ("mobile", "start", "end", "cursor"),
    [
        (False, 1.0, 10.0, "1787093674000000"),
        (True, 1.0000004, 10.0000004, "1787093672000000"),
    ],
)
def test_clip_window_precision_tracks_the_selected_origin(mobile, start, end, cursor):
    client = _client()
    if mobile:
        client.fetch_clip_metadata.side_effect = KickError("web unavailable")
    request = ChatRequest(start_time=1.0000004, end_time=10.0000004)
    chat = _get_chat(client, request=request)

    # Web offsets come from the bounded VOD datetimes. Mobile keeps the
    # requested offsets even when the transport window rounds to microseconds.
    assert (chat.start_time, chat.duration) == (start, 9.0)
    assert chat._request_window == {
        "start_time": start,
        "end_time": end,
        "time_basis": "clip",
    }
    assert list(chat) == []
    client.fetch_message_page.assert_called_once_with("1227772", cursor=cursor)


def test_clip_bounds_beyond_duration_yield_no_endpoint_messages():
    client = _client()
    client.fetch_message_page.return_value = message_page(
        [raw_message("at-end", "2026-08-18T22:55:23Z", content="at-end")]
    )
    chat = _get_chat(client, request=ChatRequest(start_time=70, end_time=90))
    assert (chat.start_time, chat.duration) == (60, 0)
    assert list(chat) == []
    client.fetch_message_page.assert_not_called()


@pytest.mark.parametrize(
    ("fields", "vod_issue", "clip_issue"),
    [
        (
            {"duration": True},
            "has no finite positive duration",
            "has no finite positive duration",
        ),
        ({"duration": 10**400}, "has an unusable duration", "has an unusable duration"),
        (
            {"channel": None, "duration": 0},
            "is missing a channel id",
            "has no finite positive duration",
        ),
        (
            {"start_time": None, "duration": None},
            "is missing a start_time",
            "has no finite positive duration",
        ),
    ],
)
def test_clip_and_vod_preserve_source_duration_error_order(
    fields, vod_issue, clip_issue
):
    client = _client()
    client.fetch_video_metadata.return_value = _video_metadata(**fields)
    with pytest.raises(KickError) as vod:
        get_vod_chat("n3on", VIDEO_ID, ChatRequest(max_attempts=1), api_client=client)
    assert str(vod.value) == f"Kick video for 'n3on' {vod_issue}."
    client.fetch_mobile_clip_metadata.assert_not_called()

    # A conflicting mobile result exposes the original source error as its cause.
    client.fetch_mobile_clip_metadata.return_value["data"]["duration"] = 30
    with pytest.raises(KickError, match="different durations") as clip:
        _get_chat(client)
    primary = clip.value.__cause__
    assert isinstance(primary, KickError)
    assert str(primary) == f"Kick video for 'n3on' {clip_issue}."
    if fields["duration"] == 10**400:
        assert isinstance(vod.value.__cause__, OverflowError)
        assert isinstance(primary.__cause__, OverflowError)
    client.fetch_message_page.assert_not_called()


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"duration": 2_068_000}, None),
        ({"channel": {"id": 999}}, "channel does not match"),
        ({"duration": 1_000}, "outside its source VOD"),
    ],
)
def test_clip_source_vod_window(changes, error):
    client = _client()
    client.fetch_video_metadata.return_value = _video_metadata(**changes)
    if error:
        with pytest.raises(KickError, match=error):
            _get_chat(client)
        if "channel" in changes:
            client.fetch_message_page.assert_not_called()
    else:
        chat = _get_chat(client)
        assert (chat.duration, chat._recording_duration) == (30, 60)
        assert chat._request_window == {
            "start_time": 0,
            "end_time": 30,
            "time_basis": "clip",
        }
        assert list(chat) == []
        client.fetch_message_page.assert_called_once_with(
            "1227772", cursor="1787093694000000"
        )


def test_resolve_clip_metadata_accepts_zero_offset():
    payload = load_fixture("clip_metadata.json")
    payload["clip"]["vod_starts_at"] = 0
    metadata = clip_service._resolve_clip_metadata(payload, CLIP_ID)
    assert (metadata.video_id, metadata.channel_id) == (VIDEO_ID, "1227772")
    assert (metadata.start_offset, metadata.duration) == (0, 60)


def test_resolve_mobile_clip_metadata_normalizes_timestamp():
    metadata = clip_service._resolve_mobile_clip_metadata(
        load_fixture("clip_metadata_mobile.json"), CLIP_ID
    )
    assert (metadata.channel_id, metadata.title, metadata.duration) == (
        "1227772",
        "woah",
        60,
    )
    started_at = clip_service._mobile_clip_timestamp(metadata, CLIP_ID)
    assert started_at.isoformat() == "2026-08-18T22:54:21+00:00"


@pytest.mark.parametrize(
    ("mobile", "changes", "message"),
    [
        *[
            (True, {"started_at": value}, "invalid started_at")
            for value in ["2026-08-18T22:54:21", "0001-01-01T00:00:00+01:00"]
        ],
        *[
            (True, {"started_at": value}, "unusable started_at sentinel")
            for value in [
                "0001-01-01T00:00:00Z",
                "0001-01-01T01:00:00+01:00",
                "1970-01-01T00:00:00.000Z",
                "1970-01-01T01:00:00+01:00",
            ]
        ],
        (True, {"started_at": "9999-12-31T23:59:59Z"}, "unusable time window"),
        (True, {"duration": 181}, "180-second duration limit"),
        *[
            (False, {"vod_starts_at": value}, "vod_starts_at")
            for value in [None, True, -1, float("inf")]
        ],
        *[
            (False, {"duration": value}, "duration")
            for value in [None, True, 0, float("nan")]
        ],
        (False, {"vod": {"id": "../channel"}}, "invalid source VOD id"),
        (False, {"channel": {"id": 999}}, "conflicting channel ids"),
        (False, {"channel_id": 0, "channel": {}}, "missing a valid channel id"),
    ],
)
def test_resolve_clip_metadata_rejects_invalid_fields(mobile, changes, message):
    payload = load_fixture(
        "clip_metadata_mobile.json" if mobile else "clip_metadata.json"
    )
    payload["data" if mobile else "clip"].update(changes)
    resolve = (
        clip_service._resolve_mobile_clip_metadata
        if mobile
        else clip_service._resolve_clip_metadata
    )
    with pytest.raises(KickError, match=message):
        metadata = resolve(payload, CLIP_ID)
        if isinstance(metadata, clip_service._MobileClipMetadata):
            clip_service._mobile_clip_timestamp(metadata, CLIP_ID)


@pytest.mark.parametrize(
    ("mobile", "payload", "error", "message"),
    [
        (True, {}, KickError, "missing its data object"),
        (True, {"data": {"id": "clip_other"}}, KickError, "returned id"),
        (
            True,
            {"data": {"id": CLIP_ID, "channel": {}}},
            KickError,
            "missing a valid channel id",
        ),
        (
            True,
            {
                "data": {
                    "id": CLIP_ID,
                    "channel": {"id": 1},
                    "duration": 60,
                    "started_at": "not-a-time",
                },
            },
            KickError,
            "invalid started_at",
        ),
        (False, {}, KickError, "missing its clip object"),
        (False, {"clip": {"id": "clip_other"}}, KickError, "returned id"),
        (False, {"clip": {"id": CLIP_ID}}, NoChatReplay, "source VOD is unavailable"),
    ],
)
def test_resolve_clip_metadata_rejects_invalid_contract(
    mobile, payload, error, message
):
    resolve = (
        clip_service._resolve_mobile_clip_metadata
        if mobile
        else clip_service._resolve_clip_metadata
    )
    with pytest.raises(error, match=message):
        metadata = resolve(payload, CLIP_ID)
        if isinstance(metadata, clip_service._MobileClipMetadata):
            clip_service._mobile_clip_timestamp(metadata, CLIP_ID)


@pytest.mark.parametrize(
    ("endpoint", "changes"),
    [
        ("clip", None),
        *[
            ("clip", {field: value})
            for field, value in [
                ("vod_starts_at", None),
                ("vod_starts_at", -1),
                ("duration", None),
                ("duration", 0),
            ]
        ],
        *[
            ("video", {"duration": value})
            for value in [None, "60000", True, 0, -1, float("nan"), float("inf"), 1e20]
        ],
        *[
            ("video", {"start_time": value, "duration": 1_000})
            for value in ["9999-12-31T23:59:59Z", "0001-01-01T00:00:00+01:00"]
        ],
    ],
)
def test_mobile_clip_fallback_handles_unusable_metadata(endpoint, changes):
    client = _client()
    if changes is None:
        client.fetch_clip_metadata.return_value = {"clip": {"id": CLIP_ID}}
    else:
        payload = getattr(client, f"fetch_{endpoint}_metadata").return_value
        payload["clip" if endpoint == "clip" else "livestream"].update(changes)
    chat = _get_chat(client)
    assert chat.duration == 60
    assert list(chat) == []
    if endpoint == "clip":
        assert chat.start_time == 0
        client.fetch_video_metadata.assert_not_called()


@pytest.mark.parametrize(
    ("web", "mobile", "vod_error", "message", "cause", "cause_text", "skip_vod"),
    [
        (
            {"duration": 0},
            {"channel": {"id": 999}},
            False,
            "different channel ids",
            KickError,
            "duration",
            False,
        ),
        (
            {"channel_id": 0, "channel": {}},
            {"duration": 30},
            False,
            "different durations",
            KickError,
            "channel id",
            False,
        ),
        (
            {"vod": {}},
            {"channel": {"id": 999}},
            False,
            "different channel ids",
            NoChatReplay,
            None,
            True,
        ),
        ({}, {"duration": 30}, True, "different durations", KickError, None, False),
        (
            {"vod": {}},
            {"duration": 30},
            False,
            "different durations",
            NoChatReplay,
            None,
            False,
        ),
    ],
)
def test_fallback_reconciles_web_metadata(
    web, mobile, vod_error, message, cause, cause_text, skip_vod
):
    client = _client()
    client.fetch_clip_metadata.return_value["clip"].update(web)
    client.fetch_mobile_clip_metadata.return_value["data"].update(mobile)
    if vod_error:
        client.fetch_video_metadata.side_effect = KickError("VOD unavailable")
    with pytest.raises(KickError, match=message) as captured:
        _get_chat(client)
    assert isinstance(captured.value.__cause__, cause)
    if cause_text:
        assert cause_text in str(captured.value.__cause__)
    if skip_vod:
        client.fetch_video_metadata.assert_not_called()
    client.fetch_message_page.assert_not_called()


def test_web_clip_identity_mismatch_does_not_fall_back():
    client = _client()
    client.fetch_clip_metadata.return_value["clip"]["id"] = "clip_other"
    with pytest.raises(KickError, match="returned id"):
        _get_chat(client)
    client.fetch_mobile_clip_metadata.assert_not_called()


def test_source_vod_unavailability_falls_back_to_mobile_metadata():
    session = FakeKickSession(
        [
            FakeResponse(200, load_fixture("clip_metadata.json")),
            FakeResponse(400, {}),
            FakeResponse(200, load_fixture("clip_metadata_mobile.json")),
            FakeResponse(200, message_page([])),
        ]
    )
    website = FakeKickSession([FakeResponse(404, {})])
    chat = _get_chat(
        KickApiClient(session=session, mobile_session=session, web_session=website)
    )
    assert chat.title == "woah"
    assert list(chat) == []
    assert session.requested_urls == [
        f"https://kick.com/api/v2/clips/{CLIP_ID}",
        f"https://kick.com/api/v1/video/{VIDEO_ID}",
        f"https://mobile.kick.com/api/v1/clips/{CLIP_ID}",
        "https://kick.com/api/v2/channels/1227772/messages",
    ]
    assert len(website.calls) == 1


@pytest.mark.parametrize("endpoint", ["fetch_clip_metadata", "fetch_video_metadata"])
@pytest.mark.parametrize(
    ("error", "message"),
    [(CaptchaChallengeRequired, "blocked"), (KickCountryBlocked, "country blocked")],
)
def test_security_failure_does_not_fall_back_to_mobile(endpoint, error, message):
    client = _client()
    getattr(client, endpoint).side_effect = error(message)
    with pytest.raises(error, match=message):
        _get_chat(client)
    client.fetch_mobile_clip_metadata.assert_not_called()


@pytest.mark.parametrize(
    ("error", "message"),
    [(KickError, "mobile unavailable"), (CaptchaChallengeRequired, "blocked")],
)
def test_dual_metadata_failure_retains_primary_error_as_cause(error, message):
    client = _client()
    client.fetch_clip_metadata.side_effect = KickError("web unavailable")
    client.fetch_mobile_clip_metadata.side_effect = error(message)
    with pytest.raises(error, match=message) as captured:
        _get_chat(client)
    assert isinstance(captured.value.__cause__, KickError)
    assert str(captured.value.__cause__) == "web unavailable"
    if error is CaptchaChallengeRequired:
        client.fetch_video_metadata.assert_not_called()


def test_get_clip_chat_rejects_unsafe_clip_id_before_request():
    client = _client()
    with pytest.raises(KickError, match="Invalid Kick clip id"):
        _get_chat(client, clip_id="../clip")
    client.fetch_clip_metadata.assert_not_called()
