# SPDX-License-Identifier: MIT

"""Exercise YouTube inspection through real polling, writers, and the runner."""

from __future__ import annotations

import base64
import hashlib
import json
from copy import deepcopy
from pathlib import Path
from urllib.parse import quote, unquote

import pytest

from chat_downloader import run
from chat_downloader.sites.youtube.extractor import YouTubeChatDownloader
from tests.youtube_third_helpers import http_response, item_action, response, video_info


@pytest.fixture
def youtube(monkeypatch):
    actions = []

    def initial(_site, _video_id, _params, video_type="video"):
        extra = (
            {"clip_start_time": 0, "clip_end_time": 30} if video_type == "clip" else {}
        )
        return video_info("was_live", duration=30, **extra), {
            "INNERTUBE_API_KEY": "fixture"
        }

    def post(_site, _url, **_kwargs):
        return http_response(payload=response(deepcopy(actions)))

    monkeypatch.setattr(YouTubeChatDownloader, "_get_initial_video_info", initial)
    monkeypatch.setattr(YouTubeChatDownloader, "_session_post", post)
    return actions


def _text(number):
    return {
        "replayChatItemAction": {
            "videoOffsetTimeMsec": str(number * 1000),
            "actions": [
                item_action(
                    "liveChatTextMessageRenderer",
                    {
                        "id": str(number),
                        "message": {"runs": [{"text": f"Record {number}"}]},
                    },
                )
            ],
        }
    }


def _params(tmp_path, **changes):
    return {
        "url": "https://www.youtube.com/watch?v=abcdefghijk",
        "message_groups": ["all"],
        "quiet": True,
        "verify_output": True,
        "output": [str(tmp_path / "chat.jsonl"), str(tmp_path / "chat.txt")],
        "run_manifest": str(tmp_path / "run.json"),
        **changes,
    }


@pytest.fixture
def channel_url(monkeypatch):
    monkeypatch.setattr(
        YouTubeChatDownloader,
        "get_user_videos",
        lambda *_args, **_kwargs: iter(
            [{"video_id": "abcdefghijk", "video_type": "LIVE", "title": "Fixture"}]
        ),
    )
    return "https://www.youtube.com/@fixture"


@pytest.mark.parametrize("route", ["watch?v=abcdefghijk", "clip/fixture"])
def test_video_and_clip_verification_include_content_free_inspection(
    tmp_path, youtube, route
):
    youtube.extend(
        [
            _text(1),
            {"removeBannerForLiveChatCommand": {"targetActionId": "private-banner"}},
        ]
    )
    result = run(
        **_params(tmp_path, url=f"https://www.youtube.com/{route}"),
        require_complete=True,
    )
    assert result.success
    assert result.parity_status == "passed"
    report = result.provider_inspection
    assert report["status"] == "ok"
    assert report["records"] == 3
    assert report["message_types"] == {
        "text_message": 1,
        "remove_banner": 1,
        "chat_ended": 1,
    }
    assert report["missing_source_timestamps"] == 2
    assert "private-banner" not in json.dumps(report)
    manifest = json.loads((tmp_path / "run.json").read_text())
    assert manifest["provider_inspection"] == report


def test_parser_loss_fails_verified_capture_even_when_outputs_match(tmp_path, youtube):
    youtube.extend([_text(1), {"unknownAction": {"private": "PRIVATE_SENTINEL"}}])
    result = run(**_params(tmp_path))
    assert not result.success
    assert result.parity_status == "passed"
    assert result.provider_inspection["status"] == "review"
    assert result.provider_inspection["run_accounting"]["counters"]["parse_error"] == 1
    assert "PRIVATE_SENTINEL" not in json.dumps(result.provider_inspection)


def test_empty_filtered_capture_inspects_without_creating_outputs(tmp_path, youtube):
    youtube.append(_text(1))
    result = run(**_params(tmp_path, message_types=["paid_message"]))
    assert result.success
    assert result.provider_inspection["status"] == "ok"
    assert result.provider_inspection["records"] == 0
    assert not (tmp_path / "chat.jsonl").exists()
    assert not (tmp_path / "chat.txt").exists()


def test_unverified_capture_does_not_run_inspection(tmp_path, youtube):
    youtube.append(_text(1))
    result = run(**_params(tmp_path, verify_output=False))
    assert result.success
    assert result.provider_inspection is None


def test_partial_capture_inspection_preserves_retrieval_failure(
    tmp_path, youtube, monkeypatch
):
    calls = 0

    def post(_site, _url, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("primary retrieval failure")
        return http_response(
            payload=response(
                [_text(1)],
                continuations=[
                    {
                        "timedContinuationData": {
                            "continuation": "next",
                            "timeoutMs": 500,
                        }
                    }
                ],
            )
        )

    monkeypatch.setattr(YouTubeChatDownloader, "_session_post", post)
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation.polling_sleep", lambda _: None
    )
    result = run(**_params(tmp_path))
    assert not result.success
    assert result.error_message == "primary retrieval failure"
    assert result.parity_status == "not_run"
    assert result.provider_inspection["records"] == 1
    assert result.provider_inspection["run_accounting"]["run_failed"] is True


def _notice_id(second):
    # Web and mobile embed the request time in the replay notice's ID.
    raw = f"\n#\n!REPLAY_VEM2026/12/20-08:42:{second:02}.000".encode()
    return quote(base64.urlsafe_b64encode(raw).decode())


@pytest.mark.parametrize(
    "fixture", ["youtube-replay-opening-notice.json", "mobile-replay-elements.json"]
)
def test_resume_at_zero_keeps_one_request_specific_notice(tmp_path, youtube, fixture):
    path = Path(__file__).parent / "fixtures/youtube/live_events" / fixture
    page = json.loads(path.read_text())["continuationContents"]["liveChatContinuation"]
    notice = page["actions"][0]
    item = notice["replayChatItemAction"]["actions"][0]["addChatItemAction"]["item"]
    youtube.extend([notice, _text(0)])
    params = _params(tmp_path, resume=str(tmp_path / "checkpoint.json"), end_time=0)
    for attempt, count in enumerate((1, 1, 0, 0)):
        if "elementRenderer" in item:
            options = item["elementRenderer"]["compatibilityOptions"]
            options["liveChatId"] = _notice_id(attempt)
        else:
            renderer = item["liveChatViewerEngagementMessageRenderer"]
            renderer["id"] = _notice_id(attempt)
            renderer["timestampUsec"] = str(1_000_000 + attempt)
        params["run_manifest"] = str(tmp_path / f"run-{attempt}.json")
        result = run(**params, max_messages=1 if not attempt else None)
        assert result.success
        assert result.parity_status == "passed"
        assert result.message_count == count
    rows = [json.loads(s) for s in (tmp_path / "chat.jsonl").read_text().splitlines()]
    assert [row["message_id"] for row in rows] == [_notice_id(0), "0"]
    if "elementRenderer" in item:
        assert "timestamp" not in rows[0]
    else:
        assert rows[0]["timestamp"] == 1_000_000
    assert len((tmp_path / "chat.txt").read_text().splitlines()) == 2


def test_replay_notice_key_requires_a_recognized_id_and_preserves_content():
    site = YouTubeChatDownloader()
    message = {
        "message_type": "viewer_engagement_message",
        "action_type": "add_chat_item",
        "time_in_seconds": 0,
        "message_id": _notice_id(0),
        "message": "Notice",
    }
    try:
        key = site.get_checkpoint_key(message)
        assert key is not None
        assert (
            site.get_checkpoint_key({**message, "message_id": unquote(_notice_id(1))})
            == key
        )
        assert site.get_checkpoint_key({**message, "message": "Changed"}) != key
        for override in (
            {"message_type": "text_message"},
            {"action_type": "replace_chat_item"},
            {"time_in_seconds": 1},
            {"message": ""},
            {"message_id": "unrecognized"},
            {"message_id": "!" * 52},
            {"message_id": "A" * 52},
            {"message_id": _notice_id(0)[:-6] + "AA"},
        ):
            assert site.get_checkpoint_key({**message, **override}) is None
    finally:
        site.close()


def test_legacy_notice_checkpoint_retains_peers_and_counts_new_occurrences(
    tmp_path, youtube, monkeypatch
):
    def notice(second, text="Notice"):
        return {
            "replayChatItemAction": {
                "videoOffsetTimeMsec": "0",
                "actions": [
                    item_action(
                        "liveChatViewerEngagementMessageRenderer",
                        {
                            "id": _notice_id(second),
                            "message": {"runs": [{"text": text}]},
                        },
                    )
                ],
            }
        }

    youtube.extend([notice(0), _text(0)])
    checkpoint = tmp_path / "checkpoint.json"
    params = _params(tmp_path, resume=str(checkpoint), end_time=0)
    with monkeypatch.context() as legacy:
        legacy.delattr(YouTubeChatDownloader, "get_checkpoint_key")
        assert run(**params).success
    peer = hashlib.sha256(b'["0", "text_message", "add_chat_item"]').hexdigest()
    assert json.loads(checkpoint.read_text())["events"][peer] == 1

    # A legacy request-ID hash can't identify the notice on the next request.
    for attempt, expected in enumerate((1, 0, 2, 0), start=1):
        youtube[0] = notice(attempt)
        if attempt == 3:
            youtube.extend([notice(10), notice(11, "Changed")])
        params["run_manifest"] = str(tmp_path / f"resume-{attempt}.json")
        result = run(**params, require_complete=True)
        assert result.success
        assert result.message_count == expected
    assert json.loads(checkpoint.read_text())["events"][peer] == 1
    assert "Notice" not in checkpoint.read_text()


def test_resume_inspection_reconciles_prior_records(tmp_path, youtube):
    youtube.extend([_text(1), _text(2), _text(3)])
    params = _params(tmp_path, resume=str(tmp_path / "checkpoint.json"))
    assert run(**params, max_messages=2).success
    params["run_manifest"] = str(tmp_path / "resumed.json")
    result = run(**params, require_complete=True)
    assert result.success
    report = result.provider_inspection
    assert report["status"] == "ok"
    assert report["records"] == 3
    assert report["run_accounting"]["summary_minus_records"] == 0
    assert report["run_accounting"]["type_counts_comparable"] is False
    assert report["run_accounting"]["resumed_type_count_mismatches"] == 0
    params["run_manifest"] = str(tmp_path / "already-completed.json")
    finished = run(**params, require_complete=True)
    assert finished.success
    assert finished.message_count == 0
    assert finished.provider_inspection["records"] == 3
    assert finished.provider_inspection["run_accounting"]["summary_minus_records"] == 0
    assert (
        finished.provider_inspection["run_accounting"]["resumed_type_count_mismatches"]
        == 0
    )


def test_resume_inspection_retains_known_prior_parser_loss(tmp_path, youtube):
    youtube.extend([_text(1), {"unknownAction": {}}])
    params = _params(tmp_path, resume=str(tmp_path / "checkpoint.json"))
    assert not run(**params).success
    youtube.pop()
    params["run_manifest"] = str(tmp_path / "resumed.json")
    result = run(**params)
    assert not result.success
    assert result.parity_status == "passed"
    assert result.provider_inspection["run_accounting"]["prior_record_loss"] is True


@pytest.mark.parametrize(
    "route",
    [
        "channel/UC84kgKHP0mid0gB7Yzuu9IA",
        "@ReviewMikeyUSA",
        "user/fixture",
        "c/fixture",
    ],
)
def test_lazy_user_routes_attach_inspection_before_discovery(
    tmp_path, youtube, monkeypatch, route
):
    youtube.append(_text(1))
    monkeypatch.setattr(
        YouTubeChatDownloader,
        "get_user_videos",
        lambda *_args, **_kwargs: iter(
            [{"video_id": "abcdefghijk", "video_type": "LIVE", "title": "Fixture"}]
        ),
    )
    result = run(
        **_params(tmp_path, url=f"https://www.youtube.com/{route}"), max_messages=1
    )
    assert result.success
    assert result.provider_inspection["status"] == "ok"
    assert result.provider_inspection["records"] == 1


@pytest.mark.parametrize("title", ["Fixture", "Fixture {id}"])
def test_lazy_channel_manifest_hashes_resolved_output_names(
    tmp_path, youtube, monkeypatch, title
):
    youtube.append(_text(1))
    monkeypatch.setattr(
        YouTubeChatDownloader,
        "get_user_videos",
        lambda *_args, **_kwargs: iter(
            [{"video_id": "abcdefghijk", "video_type": "LIVE", "title": title}]
        ),
    )
    result = run(
        **_params(
            tmp_path,
            url="https://www.youtube.com/@fixture",
            output=[
                str(tmp_path / "{title}-{id}.jsonl"),
                str(tmp_path / "{title}-{id}.txt"),
            ],
        ),
        max_messages=1,
    )
    assert result.success
    manifest = json.loads((tmp_path / "run.json").read_text())
    for writer in manifest["outputs"]:
        name = writer["file_name"]
        assert "abcdefghijk" in name
        assert (
            writer["sha256"]
            == hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
        )


def test_late_manifest_collision_prevents_capture(tmp_path, youtube, channel_url):
    youtube.append(_text(1))
    existing = tmp_path / "chat.txt"
    existing.write_text("preserve", encoding="utf-8")
    manifest = tmp_path / "abcdefghijk.jsonl"
    result = run(
        **_params(
            tmp_path,
            url=channel_url,
            output=[str(existing), str(tmp_path / "{id}.jsonl")],
            run_manifest=str(manifest),
        ),
        max_messages=1,
    )
    assert not result.success
    assert result.failure_stage == "capture"
    assert "Run manifest must be distinct from chat outputs" in result.error_message
    assert result.message_count == 0
    assert not manifest.exists()
    assert existing.read_text(encoding="utf-8") == "preserve"


@pytest.mark.parametrize("converges", [True, False])
def test_channel_verification_checks_final_output_pair(
    tmp_path, youtube, channel_url, converges
):
    youtube.append(_text(1))
    text = tmp_path / "chat.txt"
    explicit = tmp_path / ("abcdefghijk.jsonl" if converges else "distinct.jsonl")
    if not converges:
        text.write_text("preserve", encoding="utf-8")
    result = run(
        **_params(
            tmp_path,
            url=channel_url,
            output=[str(text), str(tmp_path / "{id}.jsonl"), str(explicit)],
        ),
        max_messages=1,
    )
    if converges:
        assert result.success
        assert result.parity_status == "passed"
        assert result.message_count == 1
        outputs = json.loads((tmp_path / "run.json").read_text())["outputs"]
        assert {entry["file_name"] for entry in outputs} == {str(text), str(explicit)}
    else:
        assert not result.success
        assert result.failure_stage == "capture"
        assert result.message_count == 0
        assert "requires one JSONL and one TXT file" in result.error_message
        assert text.read_text(encoding="utf-8") == "preserve"
        assert not explicit.exists()
        assert not (tmp_path / "abcdefghijk.jsonl").exists()


def test_provisional_channel_name_does_not_reserve_manifest(
    tmp_path, youtube, channel_url
):
    youtube.append(_text(1))
    manifest = tmp_path / "fixture.jsonl"
    result = run(
        **_params(
            tmp_path,
            url=channel_url,
            output=[str(tmp_path / "{id}.jsonl"), str(tmp_path / "chat.txt")],
            run_manifest=str(manifest),
        ),
        max_messages=1,
    )
    assert result.success
    assert json.loads(manifest.read_text())["outputs"][0]["file_name"].endswith(
        "abcdefghijk.jsonl"
    )


def test_channel_verification_ignores_aliases_at_literal_template_paths(
    tmp_path, youtube, channel_url
):
    youtube.append(_text(1))
    raw, text = (tmp_path / name for name in ("{id}.jsonl", "{id}.txt"))
    raw.write_text("preserve", encoding="utf-8")
    text.hardlink_to(raw)

    result = run(
        **_params(tmp_path, url=channel_url, output=[str(raw), str(text)]),
        max_messages=1,
    )

    assert result.success
    assert result.parity_status == "passed"
    assert (
        raw.read_text(encoding="utf-8")
        == text.read_text(encoding="utf-8")
        == "preserve"
    )
