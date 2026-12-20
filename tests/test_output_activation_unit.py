# SPDX-License-Identifier: MIT

"""A lazy output must be safe to activate alongside its existing peers."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from chat_downloader.output.continuous_write import ContinuousWriter
from chat_downloader.runtime.runner import execute_run
from chat_downloader.sites.models import Chat
from tests.test_capture_checkpoint_unit import Downloader, parameters


@pytest.mark.parametrize("late", [False, True], ids=["eager", "late-attachment"])
@pytest.mark.parametrize("active_format", ["jsonl", "txt"])
def test_active_peer_failure_preserves_lazy_destination(tmp_path, late, active_format):
    first = {"message": "accepted"}
    second = {"message": "invalid"}
    chat = Chat(iter([first, second] if late else [second]))
    active = tmp_path / f"active.{active_format}"
    pending = tmp_path / ("new.txt" if active_format == "jsonl" else "new.jsonl")
    pending.write_bytes(b"preserve")
    if active_format == "jsonl":
        second["value"] = float("nan")
        reason = "Out of range float"
    else:
        reason = "formatter failed"

        def render(item):
            if item is second:
                raise ValueError(reason)
            return item["message"]

        chat.set_formatter(render)
    chat.attach_writer(ContinuousWriter(str(active), lazy_initialise=late))
    if late:
        assert next(chat) == first
    original = active.read_bytes()
    chat.attach_writer(ContinuousWriter(str(pending), lazy_initialise=True))

    with pytest.raises(ValueError, match=reason):
        next(chat)

    assert pending.read_bytes() == b"preserve"
    assert active.read_bytes() == original


@pytest.mark.parametrize("overwrite", [False, True])
def test_unencodable_text_preserves_entire_group(tmp_path, overwrite):
    raw, text = tmp_path / "capture.jsonl", tmp_path / "capture.txt"
    raw.write_bytes(b'{"prior":true}\n{"torn":')
    text.write_bytes(b"unfinished")
    chat = Chat(iter([{"message": "new"}]))
    chat.set_formatter(lambda _: "invalid \ud800")
    for path in (raw, text):
        chat.attach_writer(
            ContinuousWriter(str(path), overwrite=overwrite, lazy_initialise=True)
        )

    with pytest.raises(UnicodeEncodeError):
        next(chat)

    assert raw.read_bytes() == b'{"prior":true}\n{"torn":'
    assert text.read_bytes() == b"unfinished"


@pytest.mark.parametrize("overwrite_first", [False, True])
def test_later_append_change_prevents_earlier_activation(tmp_path, overwrite_first):
    raw, text = tmp_path / "capture.jsonl", tmp_path / "capture.txt"
    raw.write_bytes(b'{"prior":true}')
    text.write_bytes(b"unfinished")

    def render(item):
        with text.open("ab") as stream:
            stream.write(b" update")
        return item["message"]

    chat = Chat(iter([{"message": "new"}]))
    chat.set_formatter(render)
    chat.attach_writer(
        ContinuousWriter(str(raw), overwrite=overwrite_first, lazy_initialise=True)
    )
    chat.attach_writer(
        ContinuousWriter(str(text), overwrite=False, lazy_initialise=True)
    )

    with pytest.raises(OSError, match="changed during append setup"):
        next(chat)

    assert raw.read_bytes() == b'{"prior":true}'
    assert text.read_bytes() == b"unfinished update"


def test_formatter_replacement_is_detected_before_group_activation(tmp_path):
    raw, text = tmp_path / "capture.jsonl", tmp_path / "capture.txt"
    previous = tmp_path / "previous.txt"
    raw.write_bytes(b'{"prior":true}\n')
    text.write_bytes(b"original")

    def render(item):
        text.rename(previous)
        text.write_bytes(b"replacement")
        return item["message"]

    chat = Chat(iter([{"message": "new"}]))
    chat.set_formatter(render)
    for path in (raw, text):
        chat.attach_writer(ContinuousWriter(str(path), lazy_initialise=True))

    with pytest.raises(OSError, match="changed"):
        next(chat)

    assert previous.read_bytes() == b"original"
    assert text.read_bytes() == b"replacement"
    assert raw.read_bytes() == b'{"prior":true}\n'


def test_mixed_writers_preserve_first_error_and_release_reservations(tmp_path):
    raw, text = tmp_path / "capture.jsonl", tmp_path / "{id}.txt"
    raw.write_bytes(b'{"prior":true}\n')
    chat = Chat(iter([{"message": "new"}]), id="stream")
    chat.set_formatter(Mock(side_effect=ValueError("formatter failed")))
    custom = Mock(file_name="custom", output_mode="raw")
    custom.is_initialised.return_value = False
    custom.close.side_effect = LookupError("cleanup failed")
    chat.attach_writer(custom)
    for path in (raw, text):
        chat.attach_writer(ContinuousWriter(str(path), lazy_initialise=True))

    with pytest.raises(ValueError, match="formatter failed"):
        next(chat)

    assert raw.read_bytes() == b'{"prior":true}\n'
    assert not (tmp_path / "stream.txt").exists()
    custom.initialize.assert_called_once_with()
    custom.write.assert_not_called()
    custom.close.assert_called_once_with()
    assert chat.write_error_count == 1
    with ContinuousWriter(str(raw), overwrite=False):
        pass


@pytest.mark.parametrize("change", ["close", "attach", "close_peer"])
def test_formatter_cannot_invalidate_group_during_activation(tmp_path, change):
    raw, text = tmp_path / "capture.jsonl", tmp_path / "capture.txt"
    raw.write_bytes(b"keep")
    chat = Chat(iter([{"message": "new"}]))
    peer = ContinuousWriter(str(text), lazy_initialise=change != "close_peer")
    extra = tmp_path / "{id}.txt"

    def render(item):
        if change == "close":
            chat.close()
        elif change == "close_peer":
            peer.close()
        else:
            chat.attach_writer(ContinuousWriter(str(extra), lazy_initialise=True))
        return item["message"]

    chat.set_formatter(render)
    chat.attach_writer(ContinuousWriter(str(raw), lazy_initialise=True))
    chat.attach_writer(peer)
    reason = "during output dispatch" if change == "attach" else "during activation"
    with pytest.raises(RuntimeError, match=reason):
        next(chat)

    assert raw.read_bytes() == b"keep"
    assert not extra.exists()
    assert next(chat, None) is None


def test_custom_initializer_cannot_reopen_reservations_after_chat_close(tmp_path):
    path = tmp_path / "capture.txt"
    path.write_bytes(b"keep")
    chat = Chat(iter([{"message": "new"}]))
    custom = Mock(file_name="custom", output_mode="raw")
    custom.is_initialised.return_value = False
    custom.initialize.side_effect = chat.close
    chat.attach_writer(custom)
    chat.attach_writer(ContinuousWriter(str(path), lazy_initialise=True))
    with pytest.raises(RuntimeError, match="closed during activation"):
        next(chat)
    custom.write.assert_not_called()
    assert path.read_bytes() == b"keep"
    with ContinuousWriter(str(path), overwrite=False):
        pass


def test_custom_formatted_writer_owns_its_encoding(tmp_path):
    raw = tmp_path / "capture.jsonl"
    chat = Chat(iter([{"message": "new"}]))
    chat.set_formatter(lambda _: "\ud800")
    custom = Mock(file_name="custom", output_mode="formatted")
    chat.attach_writer(custom)
    chat.attach_writer(ContinuousWriter(str(raw), lazy_initialise=True))

    assert list(chat) == [json.loads(raw.read_text())]
    custom.write.assert_called_once_with("\ud800", flush=True)


@pytest.mark.parametrize("checkpointed", [False, True])
@pytest.mark.parametrize("accepted", [0, 1])
def test_formatter_exhaustion_fails_capture_at_last_accepted_record(
    tmp_path, checkpointed, accepted
):
    class ExhaustedFormatter(Downloader):
        def get_chat(self, **kwargs):
            chat = super().get_chat(**kwargs)
            lines = [chat.format(item) for item in self.records[:accepted]]
            chat.set_formatter(Mock(side_effect=lines))
            return chat

    options = parameters(tmp_path)
    options["verify_output"] = False
    if not checkpointed:
        options.pop("resume")
        for name in ("chat.jsonl", "chat.txt"):
            (tmp_path / name).write_bytes(b"previous capture")
    result = execute_run(ExhaustedFormatter, **options)
    assert not result.success
    assert result.failure_stage == "capture"
    assert result.message_count == accepted
    assert "StopIteration" in result.error_message
    for name in ("chat.jsonl", "chat.txt"):
        path = tmp_path / name
        if accepted:
            assert len(path.read_bytes().splitlines()) == accepted
        elif checkpointed:
            assert not path.exists()
        else:
            assert path.read_bytes() == b"previous capture"

    if checkpointed:
        state = json.loads((tmp_path / "checkpoint.json").read_text())
        assert state["total"] == accepted
        assert not state["completed"]
        resumed = execute_run(Downloader, **{**options, "verify_output": True})
        assert resumed.success
        assert resumed.parity_status == "passed"
        assert resumed.message_count == len(Downloader.records) - accepted


def test_rejected_first_record_preserves_resumable_pair(tmp_path):
    options = parameters(tmp_path)
    assert execute_run(Downloader, **options, max_messages=1).success
    paths = [tmp_path / name for name in ("chat.jsonl", "chat.txt", "checkpoint.json")]
    before = [path.read_bytes() for path in paths]

    class Unencodable(Downloader):
        def get_chat(self, **kwargs):
            chat = super().get_chat(**kwargs)
            chat.set_formatter(lambda _: "\ud800")
            return chat

    manifest = tmp_path / "report.json"
    result = execute_run(Unencodable, run_manifest=str(manifest), **options)
    assert not result.success
    assert result.message_count == 0
    assert result.failure_stage == "capture"
    assert [path.read_bytes() for path in paths] == before
    report = json.loads(manifest.read_text())
    assert not report["success"]
    expected = json.loads(before[2])["artifacts"]
    assert [entry["sha256"] for entry in report["outputs"]] == expected
    assert all(not entry["file_created"] for entry in report["outputs"])
    resumed = execute_run(Downloader, **options)
    assert resumed.success
    assert resumed.message_count == 3
    assert resumed.parity_status == "passed"


def test_rejected_first_record_cannot_certify_changed_checkpoint_files(tmp_path):
    options = parameters(tmp_path)
    assert execute_run(Downloader, **options, max_messages=1).success
    checkpoint = tmp_path / "checkpoint.json"
    before = checkpoint.read_bytes()
    manifest = tmp_path / "report.json"

    class Changed(Downloader):
        def get_chat(self, **kwargs):
            chat = super().get_chat(**kwargs)
            chat.set_formatter(Mock(side_effect=ValueError("bad format")))
            return chat

        def close(self):
            (tmp_path / "chat.txt").write_bytes(b"changed")

    result = execute_run(Changed, run_manifest=str(manifest), **options)
    assert not result.success
    assert result.error_message == "bad format"
    assert checkpoint.read_bytes() == before
    assert not manifest.exists()


def test_group_shares_rendering_and_preserves_per_writer_sorting(tmp_path):
    class Formatted(str):
        pass

    first, second = {"z": 2, "a": 1}, {"z": 4, "a": 3}
    chat = Chat(iter([first, second]))
    empty = Formatted("")
    render = Mock(side_effect=[empty, "second"])
    chat.set_formatter(render)
    sorted_path = tmp_path / "sorted.jsonl"
    original_path = tmp_path / "original.jsonl"
    text = tmp_path / "capture.txt"
    custom = Mock(file_name="custom", output_mode="formatted")
    custom.is_initialised.return_value = True
    chat.attach_writer(ContinuousWriter(str(sorted_path)))
    chat.attach_writer(custom)
    chat.attach_writer(
        ContinuousWriter(str(original_path), lazy_initialise=True, sort_keys=False)
    )
    chat.attach_writer(ContinuousWriter(str(text), lazy_initialise=True))

    assert list(chat) == [first, second]
    assert sorted_path.read_text().splitlines() == [
        json.dumps(item, sort_keys=True) for item in (first, second)
    ]
    assert original_path.read_text().splitlines() == [
        json.dumps(item) for item in (first, second)
    ]
    assert text.read_text() == "\nsecond\n"
    assert [call.args[0] for call in custom.write.call_args_list] == ["", "second"]
    assert custom.write.call_args_list[0].args[0] is empty
    assert render.call_count == 2


def test_none_from_formatter_is_not_a_duplicate(tmp_path):
    text = tmp_path / "capture.txt"
    chat = Chat(iter([{}, {}]))
    chat.set_formatter(lambda _: None)
    custom = Mock(file_name="custom", output_mode="formatted")
    chat.attach_writer(custom)
    chat.attach_writer(ContinuousWriter(str(text), lazy_initialise=True))

    assert list(chat) == [{}, {}]
    assert text.read_text() == "None\nNone\n"
    assert [call.args[0] for call in custom.write.call_args_list] == [None, None]
    assert chat._output_dispatcher.formatted_duplicates_suppressed == 0


@pytest.mark.parametrize("lazy", [False, True])
def test_custom_write_cannot_consume_the_staged_chat_record(tmp_path, lazy):
    raw = tmp_path / "capture.jsonl"
    writer = ContinuousWriter(str(raw), lazy_initialise=lazy)
    custom = Mock(file_name="custom", output_mode="raw")
    custom.write.side_effect = lambda *args, **kwargs: writer.write({"meta": 1})
    chat = Chat(iter([{"message": "chat"}]))
    chat.attach_writer(custom)
    chat.attach_writer(writer)
    chat.attach_writer(
        ContinuousWriter(str(tmp_path / "chat.txt"), lazy_initialise=True)
    )

    assert list(chat) == [{"message": "chat"}]
    assert [json.loads(line) for line in raw.read_text().splitlines()] == [
        {"meta": 1},
        {"message": "chat"},
    ]


@pytest.mark.parametrize("fail", [False, True])
def test_custom_initialization_keeps_peer_in_the_group(tmp_path, fail):
    path = tmp_path / "capture.txt"
    path.write_bytes(b"original")
    peer = ContinuousWriter(str(path), lazy_initialise=True)
    custom = Mock(file_name="custom", output_mode="raw")
    custom.is_initialised.return_value = False
    custom.initialize.side_effect = peer.initialize
    chat = Chat(iter([{"message": "chat"}]))
    chat.attach_writer(custom)
    chat.attach_writer(peer)
    if fail:
        chat.set_formatter(Mock(side_effect=ValueError("bad format")))
        with pytest.raises(ValueError, match="bad format"):
            next(chat)
        assert path.read_bytes() == b"original"
    else:
        chat.set_formatter(lambda item: item["message"])
        assert list(chat) == [{"message": "chat"}]
        assert path.read_text() == "chat\n"


@pytest.mark.parametrize("where", ["custom_initializer", "later_record"])
def test_attachment_during_dispatch_cannot_write_unresolved_template(tmp_path, where):
    template = tmp_path / "{id}.jsonl"
    template.write_bytes(b"original")
    unexpected = ContinuousWriter(str(template), lazy_initialise=True)
    chat = Chat(iter([{"message": "one"}, {"message": "two"}]), id="video")
    if where == "custom_initializer":
        custom = Mock(file_name="custom", output_mode="raw")
        custom.is_initialised.return_value = False
        custom.initialize.side_effect = lambda: chat.attach_writer(unexpected)
        chat.attach_writer(custom)
    else:
        text = tmp_path / "capture.txt"
        chat.attach_writer(ContinuousWriter(str(text), lazy_initialise=True))
        assert next(chat) == {"message": "one"}
        chat.set_formatter(lambda _: chat.attach_writer(unexpected) or "two")
    with pytest.raises(RuntimeError, match="during output dispatch"):
        next(chat)
    assert template.read_bytes() == b"original"
    assert not (tmp_path / "video.jsonl").exists()
