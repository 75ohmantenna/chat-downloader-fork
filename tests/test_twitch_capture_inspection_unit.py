# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.inspect_twitch_capture import inspect_capture, main


def _write(path, rows):
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
        encoding="utf-8",
    )
    return path


def _text(message_id="one", timestamp=1000):
    return {
        "message_type": "text_message",
        "message_id": message_id,
        "author": {"id": "author", "badges": [{"name": "subscriber"}]},
        "timestamp": timestamp,
        "message": "日本語 Kappa Kappa",
        "emotes": [{"name": "Kappa", "locations": ["4-8", "10-14"]}],
    }


def _summary(received=5, benign=2, parsed=3):
    summary = {
        "provider_diagnostics": {
            "received_irc_frame_count": received,
            "benign_irc_control_frame_count": benign,
            "parsed_irc_message_count": parsed,
        }
    }
    return f"[DEBUG] Run summary: {summary!r}\n"


def _log(path, received=5, benign=2, parsed=3):
    path.write_text(_summary(received, benign, parsed), encoding="utf-8")
    return path


def _run_script(path, timeout, debug_log=None):
    script = (
        Path(__file__).resolve().parents[1] / "scripts" / "inspect_twitch_capture.py"
    )
    arguments = [sys.executable, str(script), str(path)]
    if debug_log is not None:
        arguments.extend(["--debug-log", str(debug_log)])
    return subprocess.run(  # noqa: S603 - fixed interpreter and project script
        arguments,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


@pytest.mark.parametrize("prefix", ["", "[2026-10-02 01:21:15 UTC] "])
def test_clean_inspection_counts_shapes_and_keeps_timestamp_backsteps_informational(
    tmp_path,
    prefix,
):
    rows = [{"message_type": "room_state"}, _text(), _text("two", 982)]
    rows[-1]["in_reply_to"] = {"message_id": "parent"}
    log = _log(tmp_path / "debug.log")
    log.write_text(prefix + log.read_text())
    report = inspect_capture(_write(tmp_path / "chat.jsonl", rows), log)
    assert report["status"] == "ok"
    assert report["records"] == 3
    assert report["message_types"] == {"room_state": 1, "text_message": 2}
    assert report["issues"] == {}
    assert report["shape_counts"] == {"emotes": 2, "replies": 1, "badges": 2}
    assert report["missing_timestamps"] == 1
    assert report["timestamp_backsteps"] == 1
    assert report["max_timestamp_backstep_microseconds"] == 18
    assert report["first_timestamp_backstep_line"] == 3
    assert report["frame_accounting"]["unaccounted_frames"] == 0


def test_inspection_scans_past_bad_records_and_never_echoes_content(tmp_path, capsys):
    path = tmp_path / "chat.jsonl"
    sentinel = "PRIVATE_SENTINEL"
    rows = [
        _text(sentinel),
        _text(sentinel),
        {"message_type": sentinel},
        _text("three", True),
    ]
    rows[-1]["emotes"] = [{"name": "Kappa", "locations": ["999-1000"]}]
    _write(path, rows)
    with path.open("ab") as stream:
        stream.write(b"[]\n{bad PRIVATE_SENTINEL\n\xff\n\n")
        stream.write(b'{"message_type":"text_message"}\n')
    assert main([str(path)]) == 1
    output = capsys.readouterr().out
    assert sentinel not in output
    report = json.loads(output)
    assert report["jsonl_lines"] == 9
    assert report["records"] == 5
    assert report["issues"] == {
        "duplicate_message_id": {"count": 1, "first_line": 2},
        "unknown_message_type": {"count": 1, "first_line": 3},
        "invalid_timestamp": {"count": 1, "first_line": 4},
        "invalid_emote_locations": {"count": 1, "first_line": 4},
        "non_object_record": {"count": 1, "first_line": 5},
        "invalid_jsonl": {"count": 3, "first_line": 6},
        "missing_text_message_id": {"count": 1, "first_line": 9},
        "missing_text_author_id": {"count": 1, "first_line": 9},
        "missing_text_timestamp": {"count": 1, "first_line": 9},
    }


@pytest.mark.parametrize(
    "emotes",
    [
        None,
        {},
        [None],
        [{}],
        [{"name": "Kappa", "locations": []}],
        [{"name": "Kappa", "locations": "4-8"}],
        [{"name": "Kappa", "locations": [None]}],
        [{"name": "Kappa", "locations": ["-1-3"]}],
        [{"name": "Kappa", "locations": ["8-4"]}],
        [{"name": "Wrong", "locations": ["4-8"]}],
        [{"name": "Kappa", "locations": ["1" * 5000 + "-8"]}],
    ],
)
def test_invalid_emote_shapes_are_findings_not_crashes(tmp_path, emotes):
    row = _text()
    row["emotes"] = emotes
    report = inspect_capture(_write(tmp_path / "chat.jsonl", [row]))
    assert report["issues"]["invalid_emote_locations"]["count"] == 1


@pytest.mark.parametrize("received", [4, 6])
def test_positive_and_negative_frame_gaps_need_review(tmp_path, received):
    report = inspect_capture(
        _write(tmp_path / "chat.jsonl", []), _log(tmp_path / "debug.log", received)
    )
    assert report["status"] == "review"
    assert report["frame_accounting"]["unaccounted_frames"] == received - 5


@pytest.mark.parametrize(
    "summary",
    [
        "",
        "[DEBUG] Run summary: []\n",
        "[DEBUG] Run summary: {'provider_diagnostics': {}}\n",
        "[DEBUG] Run summary: __import__('os').system('PRIVATE_SENTINEL')\n",
        "[DEBUG] Run summary: " + "x" * 65536,
        _summary() * 2,
        *[_summary(received=value) for value in (True, -1, "5", None)],
    ],
)
def test_bad_summary_fails_without_echoing_input(tmp_path, capsys, summary):
    path = _write(tmp_path / "chat.jsonl", [])
    log = tmp_path / "debug.log"
    log.write_text(summary, encoding="utf-8")
    assert main([str(path), "--debug-log", str(log)]) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "invalid_run_summary"}


@pytest.mark.parametrize("missing", [False, True])
def test_io_errors_are_content_free(tmp_path, capsys, missing):
    path = tmp_path / "PRIVATE_SENTINEL" if missing else tmp_path
    assert main([str(path)]) == 2
    assert json.loads(capsys.readouterr().out) == {
        "error": "input_or_temporary_storage_io"
    }


def test_usage_errors_are_content_free(capsys):
    with pytest.raises(SystemExit) as error:
        main(["--PRIVATE_SENTINEL"])
    assert error.value.code == 2
    assert "PRIVATE_SENTINEL" not in capsys.readouterr().out


def test_script_entry_point_handles_empty_capture(tmp_path):
    path = _write(tmp_path / "chat.jsonl", [])
    result = _run_script(path, timeout=10)
    assert result.returncode == 0
    report = json.loads(result.stdout)
    assert report["status"] == "ok"
    assert report["records"] == 0
    assert report["frame_accounting"] is None


def test_strict_reader_findings_compose_with_provider_validation(tmp_path):
    path = tmp_path / "chat.jsonl"
    path.write_text(
        '{"message_type":"room_state","message_type":"text_message"}'
        '\n{"message_type":"room_state"}\n',
        encoding="utf-8",
    )
    report = inspect_capture(path)
    assert report["records"] == 1
    assert report["issues"]["invalid_jsonl"] == {"count": 1, "first_line": 1}


def test_exact_duplicate_detection_includes_distant_ids_and_sql_characters(tmp_path):
    rows = [_text(str(i)) for i in range(12000)]
    rows.extend([_text("0"), _text("'); DROP TABLE ids; --"), _text("12001")])
    report = inspect_capture(_write(tmp_path / "chat.jsonl", rows))
    assert report["records"] == 12003
    assert report["issues"] == {
        "duplicate_message_id": {"count": 1, "first_line": 12001}
    }


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX special-file contract")
def test_fifo_input_fails_promptly_without_waiting_for_a_writer(tmp_path):
    path = tmp_path / "input.fifo"
    os.mkfifo(path)
    # Hang guard, not a speed budget: a loaded host can be slow to start Python.
    result = _run_script(path, timeout=60)
    assert result.returncode == 2
    assert json.loads(result.stdout) == {"error": "input_or_temporary_storage_io"}
    assert result.stderr == ""


def test_inspection_ignores_unrelated_debug_lines_without_echoing_them(
    tmp_path, capsys
):
    capture = _write(tmp_path / "chat.jsonl", [_text()])
    log = _log(tmp_path / "debug.log", received=1, benign=0, parsed=1)
    log.write_bytes(b"[DEBUG] PRIVATE_SENTINEL \xff\n" + log.read_bytes())
    assert main([str(capture), "--debug-log", str(log)]) == 0
    output = capsys.readouterr().out
    assert "PRIVATE_SENTINEL" not in output
    assert json.loads(output)["frame_accounting"]["unaccounted_frames"] == 0


def test_script_rejects_overflowing_literal_summary_without_echoing_input(tmp_path):
    capture = _write(tmp_path / "chat.jsonl", [])
    log = tmp_path / "debug.log"
    oversized_integer = "1" + "0" * 400
    log.write_text(
        "[DEBUG] Run summary: PRIVATE_SENTINEL({" + oversized_integer + " + 1j: 0})\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid_run_summary"):
        inspect_capture(capture, debug_log=log)
    result = _run_script(capture, timeout=10, debug_log=log)
    assert result.returncode == 2
    assert json.loads(result.stdout) == {"error": "invalid_run_summary"}
    assert result.stderr == ""


def test_script_rejects_duplicate_nested_summary_counters(tmp_path):
    capture = _write(tmp_path / "chat.jsonl", [])
    log = tmp_path / "debug.log"
    log.write_text(
        _summary().replace(
            "'parsed_irc_message_count': 3",
            "'parsed_irc_message_count': 99, 'parsed_irc_message_count': 3",
        ),
        encoding="utf-8",
    )
    result = _run_script(capture, timeout=10, debug_log=log)
    assert result.returncode == 2
    assert json.loads(result.stdout) == {"error": "invalid_run_summary"}
    assert result.stderr == ""


@pytest.mark.parametrize("offset", [65536, 65537, 131074])
def test_summary_framing_ignores_headers_inside_long_physical_lines(
    tmp_path, capsys, offset
):
    capture = _write(tmp_path / "chat.jsonl", [])
    log = tmp_path / "debug.log"
    log.write_bytes(
        b"x" * offset
        + _summary(received=99).encode()
        + _summary().encode()
        + b"PRIVATE_SENTINEL" * 10000
    )
    assert main([str(capture), "--debug-log", str(log)]) == 0
    output = capsys.readouterr().out
    assert "PRIVATE_SENTINEL" not in output
    report = json.loads(output)
    assert report["status"] == "ok"
    assert report["frame_accounting"]["received_irc_frame_count"] == 5
    assert report["frame_accounting"]["unaccounted_frames"] == 0


@pytest.mark.parametrize("line_size", [65536, 65537])
def test_summary_line_limit_counts_header_and_newline(tmp_path, capsys, line_size):
    capture = _write(tmp_path / "chat.jsonl", [])
    log = tmp_path / "debug.log"
    summary = _summary().rstrip("\n")
    log.write_text(
        summary + " " * (line_size - len(summary) - 1) + "\n", encoding="utf-8"
    )
    assert main([str(capture), "--debug-log", str(log)]) == (
        0 if line_size == 65536 else 2
    )
    report = json.loads(capsys.readouterr().out)
    if line_size == 65536:
        assert report["frame_accounting"]["unaccounted_frames"] == 0
    else:
        assert report == {"error": "invalid_run_summary"}


def _live_summary():
    return {
        "success": True,
        "message_count": 1,
        "message_type_counts": {"text_message": 1},
        "prefetched_after_deadline_count": 1,
        "deadline_prefetch_count_complete": True,
        "provider_diagnostics": {
            "received_irc_frame_count": 6,
            "benign_irc_control_frame_count": 2,
            "parsed_irc_message_count": 4,
            "live_emitted_count": 2,
            "filtered_message_count": 1,
            "duplicate_message_suppressed_count": 1,
        },
    }


@pytest.mark.parametrize(
    ("rows", "count_gap", "type_gap"),
    [
        ([_text()], 0, 0),
        ([], 1, 1),
        ([_text(), _text("two")], -1, 1),
        ([{"message_type": "room_state"}], 0, 2),
    ],
)
def test_offline_run_accounting_checks_saved_rows_independently_of_irc_frames(
    tmp_path, capsys, rows, count_gap, type_gap
):
    path = _write(tmp_path / "chat.jsonl", rows)
    summary = _live_summary()
    log = tmp_path / "debug.log"
    log.write_text(f"[DEBUG] Run summary: {summary!r}\n", encoding="utf-8")
    assert main([str(path), "--debug-log", str(log)]) == int(
        bool(count_gap or type_gap)
    )
    report = json.loads(capsys.readouterr().out)
    assert report == inspect_capture(path, run_summary=summary)
    assert report["frame_accounting"]["unaccounted_frames"] == 0
    assert report["run_accounting"] == {
        "summary_minus_records": count_gap,
        "message_type_count_mismatches": type_gap,
        "emitted_minus_records": count_gap,
        "run_failed": 0,
        "deadline_accounting_incomplete": 0,
    }


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("success", 1),
        ("message_count", True),
        ("message_type_counts", []),
        ("message_type_counts", {2: 3}),
        ("message_type_counts", {"PRIVATE": -1}),
        ("message_type_counts", {"PRIVATE": False}),
        ("deadline_prefetch_count_complete", 1),
        ("prefetched_after_deadline_count", -1),
        ("live_emitted_count", "1"),
    ],
)
def test_invalid_live_totals_are_rejected_without_exposing_values(
    tmp_path, capsys, key, value
):
    path = _write(tmp_path / "chat.jsonl", [])
    summary = _live_summary()
    target = summary if key in summary else summary["provider_diagnostics"]
    target[key] = value
    log = tmp_path / "debug.log"
    log.write_text(f"[DEBUG] Run summary: {summary!r}\n", encoding="utf-8")
    assert main([str(path), "--debug-log", str(log)]) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "invalid_run_summary"}


def test_legacy_frame_only_and_partial_summaries_use_available_evidence(tmp_path):
    path = _write(tmp_path / "chat.jsonl", [_text()])
    counters = _live_summary()["provider_diagnostics"]
    assert inspect_capture(path, diagnostics=counters)["run_accounting"] is None
    summary = {"provider_diagnostics": counters, "message_type_counts": {"PRIVATE": 1}}
    log = tmp_path / "log"
    log.write_text(f"[DEBUG] Run summary: {summary!r}\n", encoding="utf-8")
    report = inspect_capture(path, log)
    assert report["status"] == "review"
    assert report["run_accounting"] == {"message_type_count_mismatches": 2}
    assert "PRIVATE" not in json.dumps(report)
    with pytest.raises(ValueError, match="Supply only one"):
        inspect_capture(path, log, run_summary=summary)


def test_automatic_inspection_requires_complete_live_counters():
    summary = _live_summary()
    with pytest.raises(ValueError, match="invalid_run_summary"):
        inspect_capture(None, run_summary={**summary, "prior_message_count": 1})
    summary["provider_diagnostics"].pop("live_emitted_count")
    with pytest.raises(ValueError, match="invalid_run_summary"):
        inspect_capture(None, run_summary=summary)


def test_incomplete_prefetch_cannot_establish_an_emission_gap(tmp_path):
    summary = _live_summary()
    summary["deadline_prefetch_count_complete"] = False
    path = _write(tmp_path / "chat.jsonl", [_text()])
    report = inspect_capture(path, run_summary=summary)
    assert report["status"] == "review"
    assert report["run_accounting"]["deadline_accounting_incomplete"] == 1
    assert "emitted_minus_records" not in report["run_accounting"]
