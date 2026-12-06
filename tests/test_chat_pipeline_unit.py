# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
from contextlib import nullcontext
from queue import Full
from threading import Event
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from chat_downloader.errors import FormatError, FormatNotFound
from chat_downloader.models import ChatRequest, SiteDefault
from chat_downloader.output.continuous_write import ContinuousWriter
from chat_downloader.runtime import chat_pipeline
from chat_downloader.sites.base import BaseChatDownloader
from chat_downloader.sites.models import Chat
from chat_downloader.utils.timed_generator import TimedGenerator

apply_message_limit = chat_pipeline._apply_message_limit
configure_chat = chat_pipeline.configure_chat
configure_formatter = chat_pipeline._configure_formatter
configure_timeouts = chat_pipeline._configure_timeouts


@pytest.mark.parametrize(("limit", "expected"), [(2, [0, 1]), (None, [0, 1, 2, 3, 4])])
def test_message_limit_preserves_selected_items(limit, expected) -> None:
    chat = Chat(iter(range(5)), title="Example")
    apply_message_limit(chat, limit)
    assert list(cast("Any", chat.chat)) == expected


@pytest.mark.parametrize("stoppable", [True, False])
def test_message_limit_preserves_optional_deadline_cancellation(stoppable):
    source = MagicMock() if stoppable else iter(())
    chat = Chat(source)
    apply_message_limit(chat, 10)
    chat.chat.request_stop()
    if stoppable:
        source.request_stop.assert_called_once()


@pytest.mark.parametrize("interrupted", [False, True])
def test_message_limit_closes_source_once(interrupted):
    source = MagicMock()
    source.__next__.side_effect = KeyboardInterrupt if interrupted else [{"id": "1"}]
    chat = Chat(source)
    apply_message_limit(chat, 1)
    limited = cast("Any", chat.chat)
    if interrupted:
        with pytest.raises(KeyboardInterrupt):
            next(limited)
    else:
        assert next(limited) == {"id": "1"}
        chat.close()
        limited.close()
    source.close.assert_called_once()


def test_message_limit_retries_interrupted_source_close():
    source = MagicMock()
    chat = Chat(source)
    apply_message_limit(chat, 1)
    limited = chat.chat

    def close():
        limited.close()
        if source.close.call_count == 1:
            raise KeyboardInterrupt

    source.close.side_effect = close
    with pytest.raises(KeyboardInterrupt):
        chat.close()

    chat.close()
    chat.close()
    assert source.close.call_count == 2


@pytest.mark.parametrize(("timeout", "inactivity"), [(5, 7), (None, 7), (5, None)])
def test_timeout_callbacks_record_termination(monkeypatch, timeout, inactivity) -> None:
    class FakeTimedGenerator:
        on_timeout = None
        on_inactivity_timeout = None

        def __init__(self, source, timeout, inactivity_timeout) -> None:
            self.source = source

    chat = Chat(iter(()))
    monkeypatch.setattr(chat_pipeline, "TimedGenerator", FakeTimedGenerator)
    configure_timeouts(chat, timeout, inactivity)
    wrapped = cast("Any", chat.chat)
    for callback, duration, reason in (
        (wrapped.on_timeout, timeout, "timeout"),
        (wrapped.on_inactivity_timeout, inactivity, "inactivity_timeout"),
    ):
        if duration is None:
            assert callback is None
        else:
            callback()
            assert chat.diagnostics["termination_reason"] == reason


@pytest.mark.parametrize("has_source", [True, False])
def test_timeouts_leave_absent_source_or_disabled_deadlines_untouched(
    has_source,
) -> None:
    source = iter(()) if has_source else None
    chat = SimpleNamespace(chat=source)
    configure_timeouts(chat, None if has_source else 30, None)
    assert chat.chat is source


class _FakeSite:
    def __init__(self, live=False):
        self.live = live

    def is_live_status(self, status):
        return self.live and status == "live"

    def resolve_live_format(self, format_name):
        return {"default": "live_default", "custom": "live_custom"}.get(
            format_name, format_name
        )


@pytest.mark.parametrize(
    ("status", "format_name", "has_site", "expected"),
    [
        ("live", "default", True, "live-default:hello"),
        ("live", "custom", True, "live-custom:hello"),
        ("past", "default", True, "default:hello"),
        ("live", "neutral", True, "neutral:hello"),
        ("live", "default", False, "default:hello"),
        ("live", SiteDefault("default"), True, "default:hello"),
    ],
)
def test_formatter_resolves_live_overrides_and_custom_file(
    tmp_path, status, format_name, has_site, expected
) -> None:
    formats = tmp_path / "formats.json"
    formats.write_text(
        json.dumps(
            {
                name: {"template": prefix + ":{message}"}
                for name, prefix in (
                    ("default", "default"),
                    ("custom", "custom"),
                    ("live_default", "live-default"),
                    ("live_custom", "live-custom"),
                    ("neutral", "neutral"),
                )
            }
        )
    )
    chat = Chat(iter(()), status=status)
    if has_site:
        chat.site = cast("Any", _FakeSite(live=True))
    configure_formatter(chat, str(formats), format_name)
    assert chat.format({"message": "hello"}) == expected


@pytest.mark.parametrize(
    ("presets", "format_name", "error", "message"),
    [
        ({}, "typo", FormatNotFound, "Format not found"),
        ([], "custom", FormatError, "JSON object"),
        ({"custom": []}, "custom", FormatError, "at least one choice"),
        ({"custom": [123]}, "custom", FormatError, "nonempty objects"),
        ({"custom": {"template": 123}}, "custom", FormatError, "string template"),
        (
            {"custom": {"template": "{message}", "keys": []}},
            "custom",
            FormatError,
            "object for keys",
        ),
        (
            {"custom": {"inherit": "missing"}},
            "custom",
            FormatError,
            "inherits an unknown preset",
        ),
    ],
)
def test_invalid_formats_fail_during_configuration(
    tmp_path, presets, format_name, error, message
):
    raw, formatted = tmp_path / "chat.jsonl", tmp_path / "chat.txt"
    raw.write_text('{"existing":true}\n')
    formatted.write_text("existing\n")
    formats = tmp_path / "formats.json"
    formats.write_text(json.dumps(presets))
    chat = Chat(iter([{"message": "new"}]))
    request = ChatRequest(
        output=[str(raw), str(formatted)],
        format=format_name,
        format_file=str(formats),
    )

    with pytest.raises(error, match=message):
        configure_chat(chat, request, cast("Any", _FakeSite()))

    assert raw.read_text() == '{"existing":true}\n'
    assert formatted.read_text() == "existing\n"


@pytest.mark.parametrize(
    ("preset", "error"),
    [
        ({"inherit": "custom"}, ValueError),
        ({"template": "{message}", "keys": {"message": {"template": 123}}}, TypeError),
    ],
)
def test_initial_record_formatting_fails_before_activation(tmp_path, preset, error):
    raw, formatted = tmp_path / "chat.jsonl", tmp_path / "chat.txt"
    raw.write_text('{"existing":true}\n')
    formatted.write_text("existing\n")
    formats = tmp_path / "formats.json"
    formats.write_text(json.dumps({"custom": preset}))
    chat = Chat(iter([{"message": "new"}]))
    request = ChatRequest(
        output=[str(raw), str(formatted)],
        format="custom",
        format_file=str(formats),
    )
    configure_chat(chat, request, cast("Any", _FakeSite()))

    with pytest.raises(error):
        next(chat)

    assert raw.read_text() == '{"existing":true}\n'
    assert formatted.read_text() == "existing\n"


@pytest.mark.parametrize("value", [object(), float("nan")])
def test_invalid_first_jsonl_record_leaves_every_output_intact(tmp_path, value):
    raw, formatted = tmp_path / "chat.jsonl", tmp_path / "chat.txt"
    raw.write_bytes(b'{"existing":true}\n')
    formatted.write_bytes(b"existing\n")
    chat = Chat(iter([{"message": "new", "invalid": value}]))
    request = ChatRequest(output=[str(raw), str(formatted)], format="default")
    configure_chat(chat, request, cast("Any", _FakeSite()))

    with pytest.raises((TypeError, ValueError)):
        next(chat)

    assert raw.read_bytes() == b'{"existing":true}\n'
    assert formatted.read_bytes() == b"existing\n"


def test_output_options_preserve_append_sort_order_and_multiple_formats(
    tmp_path,
) -> None:
    raw, formatted = tmp_path / "chat.jsonl", tmp_path / "chat.txt"
    raw.write_text('{"existing": true}\n')
    formatted.write_text("existing\n")
    message = {"z": 1, "a": 2}
    (tmp_path / "formats.json").write_text(
        json.dumps({"custom": {"template": "hello"}})
    )
    chat = Chat(iter([message]))
    request = ChatRequest(
        output=[str(raw), str(formatted)],
        sort_keys=False,
        overwrite=False,
        format="custom",
        format_file=str(tmp_path / "formats.json"),
    )
    configure_chat(chat, request, cast("Any", _FakeSite()))
    assert list(chat) == [message]
    assert raw.read_text() == '{"existing": true}\n{"z": 1, "a": 2}\n'
    assert formatted.read_text() == "existing\nhello\n"


@pytest.mark.parametrize(
    ("suffix", "template", "existing"),
    [
        ("txt", False, True),
        ("jsonl", True, True),
        ("jsonl", False, False),
    ],
)
def test_output_aliases_write_each_item_once(tmp_path, suffix, template, existing):
    output = tmp_path / f"same.{suffix}"
    old = "existing\n" if suffix == "txt" else '{"old": true}\n'
    if existing:
        output.write_text(old, encoding="utf-8")
    alias = (
        str(tmp_path / "{title}.jsonl") if template else f"{tmp_path}/./same.{suffix}"
    )
    (tmp_path / "formats.json").write_text(
        json.dumps({"custom": {"template": "hello"}})
    )
    request = ChatRequest(
        output=[alias, str(output)],
        overwrite=False,
        format="custom",
        format_file=str(tmp_path / "formats.json"),
    )
    message = {"message_type": "text_message", "message": "hello"}
    chat = Chat(iter([message]), title="same", status="live")
    configure_chat(chat, request, cast("Any", _FakeSite()))
    if template and existing:
        with pytest.raises(FileExistsError, match="Generated output filename"):
            list(chat)
        assert output.read_text(encoding="utf-8") == old
        return
    assert list(chat) == [message]
    lines = output.read_text(encoding="utf-8").splitlines()
    if existing:
        assert lines.pop(0) == old.strip()
    assert len(lines) == 1
    assert (lines[0] if suffix == "txt" else json.loads(lines[0])) == (
        "hello" if suffix == "txt" else message
    )


def test_configuration_rejects_json_output(tmp_path):
    with pytest.raises(ValueError, match=r"Use a \.jsonl or \.txt output path"):
        configure_chat(
            Chat(status="live"),
            ChatRequest(output=str(tmp_path / "out.json")),
            cast("Any", _FakeSite()),
        )


def test_configure_chat_composes_real_limit_formatter_and_writer(tmp_path) -> None:
    output = tmp_path / "chat.jsonl"
    chat = Chat(
        iter(
            [
                {"message_id": "one", "message_type": "text_message"},
                {"message_id": "two", "message_type": "text_message"},
            ]
        ),
        status="live",
        title="Example",
        id="abc",
    )
    request = ChatRequest(
        url="https://www.youtube.com/watch?v=abc",
        max_messages=1,
        output=str(output),
    )
    site = _FakeSite()

    configure_chat(chat, request, cast("Any", site))

    assert chat.site is site
    assert list(chat) == [{"message_id": "one", "message_type": "text_message"}]
    assert '"message_id": "one"' in output.read_text(encoding="utf-8")
    assert "two" not in output.read_text(encoding="utf-8")


@pytest.mark.parametrize("consumer_failure", [False, True])
def test_chat_context_closes_backpressured_pipeline_and_keeps_session_reusable(
    tmp_path, monkeypatch, consumer_failure
):
    class Source:
        def __init__(self):
            self.next_calls = 0
            self.close_calls = 0
            self.stop_calls = 0

        def __iter__(self):
            return self

        def __next__(self):
            self.next_calls += 1
            return {
                "message_id": str(self.next_calls),
                "message_type": "text_message",
                "message": "hello",
            }

        def request_stop(self):
            self.stop_calls += 1

        def close(self):
            self.close_calls += 1

    output = tmp_path / "chat.jsonl"
    source = Source()
    site = BaseChatDownloader()
    session = site.session
    chat = Chat(source, title="Example", status="live")
    configure_chat(
        chat,
        ChatRequest(output=str(output), timeout=60, max_messages=10, format="default"),
        site,
    )
    timed = chat.chat
    assert isinstance(timed, TimedGenerator)
    backpressured = Event()
    put = timed._result_queue.put

    def observe_put(result, *args, **kwargs):
        try:
            return put(result, *args, **kwargs)
        except Full:
            if result[0] == "item" and result[1]["message_id"] == "3":
                backpressured.set()
            raise

    # Observe an actual full bounded queue, without replacing its put or
    # cancellation behavior. The consumer does not advance after its first item.
    monkeypatch.setattr(timed._result_queue, "put", observe_put)
    consumer_error = RuntimeError("consumer failed after first item")
    expectation = pytest.raises(RuntimeError) if consumer_failure else nullcontext()
    try:
        with expectation as raised, chat as managed:
            for item in managed:
                assert item["message_id"] == "1"
                assert chat._output_dispatcher is not None
                writer = chat._output_dispatcher.writers[0]
                assert isinstance(writer, ContinuousWriter)
                assert writer.writer is not None
                stream = writer.writer.file
                assert stream is not None
                assert not stream.closed
                assert backpressured.wait(timeout=5)
                assert timed._worker.is_alive()
                if consumer_failure:
                    raise consumer_error
                break

        if consumer_failure:
            assert raised.value is consumer_error
        timed._worker.join(timeout=5)
        assert not timed._worker.is_alive()
        assert timed._stop_requested.is_set()
        assert source.stop_calls == source.close_calls == 1
        assert stream.closed
        assert [json.loads(line) for line in output.read_text().splitlines()] == [item]

        chat.close()
        chat.close()
        assert source.stop_calls == source.close_calls == 1

        # The next chat still passes through the real provider-session open
        # guard. Only the HTTP boundary is synthetic; no network is needed.
        response = SimpleNamespace(status_code=200, text="reused session")
        get = MagicMock(return_value=response)
        monkeypatch.setattr(session, "get", get)

        def next_chat_source():
            yield {"message": site._session_get("https://example.test/chat").text}

        next_chat = Chat(next_chat_source(), title="Next", status="live")
        configure_chat(next_chat, ChatRequest(format="default"), site)
        with next_chat:
            assert list(next_chat) == [{"message": "reused session"}]
        assert site.session is session
        get.assert_called_once()
    finally:
        chat.close()
        timed._worker.join(timeout=5)
        site.close()
