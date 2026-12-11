# SPDX-License-Identifier: MIT

from __future__ import annotations

import argparse
import dataclasses
import io
import logging
import socket
from contextlib import nullcontext, redirect_stderr
from unittest.mock import patch

import pytest

import chat_downloader.cli_args as cli_args_module
from chat_downloader.chat_downloader import run
from chat_downloader.cli import _build_arg_parser, main
from chat_downloader.cli_args import (
    _build_request_headers,
    parse_header,
    splitter,
    str2bool,
)
from chat_downloader.debugging import loggers
from chat_downloader.models import ChatRequest, DownloaderConfig, RunConfig
from chat_downloader.runtime.runner import RunResult

URL = "https://example.com/watch?v=fake"


def _run_and_capture(*extra_args) -> dict:
    with patch("chat_downloader.cli.run", return_value=RunResult(success=True)) as run:
        main([URL, *extra_args])
    return run.call_args.kwargs


@pytest.mark.parametrize(
    "result",
    [
        RunResult(success=False, error_message="boom"),
        RunResult(success=True, interrupted=True),
        RunResult(success=True),
    ],
    ids=["failed", "interrupted", "success"],
)
def test_cli_exit_status(result) -> None:
    failed = not result.success or result.interrupted
    with (
        patch("chat_downloader.cli.run", return_value=result),
        pytest.raises(SystemExit) if failed else nullcontext() as exc_info,
    ):
        main([URL])
    if failed:
        assert exc_info.value.code == 1


def test_cli_malformed_cookie_file_reports_safe_error(tmp_path, caplog) -> None:
    cookie_path = tmp_path / "cookies.txt"
    cookie_path.write_text(
        "# Netscape HTTP Cookie File\n"
        ".youtube.com TRUE / TRUE 0 LOGIN_INFO PRIVATE_SENTINEL\n",
        encoding="utf-8",
    )
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    message = "Could not load the cookie file. Expected UTF-8 Netscape format."
    caplog.set_level("ERROR")

    result = run(url=url, cookies=str(cookie_path))
    assert not result.success
    assert result.error_message == message
    assert message in caplog.text
    assert "PRIVATE_SENTINEL" not in caplog.text

    caplog.clear()
    with pytest.raises(SystemExit) as error:
        main([url, "--cookies", str(cookie_path)])

    assert error.value.code == 1
    assert message in caplog.text
    assert "PRIVATE_SENTINEL" not in caplog.text


def test_cli_invalid_request_exits_without_traceback(caplog) -> None:
    caplog.set_level("ERROR")
    with pytest.raises(SystemExit) as exc_info:
        main([URL, "--max_attempts", "0"])
    assert exc_info.value.code == 1
    assert "max_attempts" in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize(
    ("start_option", "end_option"), [("--start_time", "--end_time"), ("-s", "-e")]
)
def test_cli_accepts_negative_clock_offsets(start_option, end_option) -> None:
    params = _run_and_capture(start_option, "-00:01:30", end_option, "-00:00:05")

    assert params["start_time"] == "-00:01:30"
    assert params["end_time"] == "-00:00:05"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (("--start_time=-00:01:30", "--end_time=-5"), ("-00:01:30", "-5")),
        (("-s", "-90", "-e", "-5.5"), ("-90", "-5.5")),
        (("-s", "00:01:30", "--end_time", "1:00"), ("00:01:30", "1:00")),
        (("--start_time", "10", "-e", "20"), ("10", "20")),
    ],
    ids=["equals", "negative-number", "positive-clock", "number"],
)
def test_cli_preserves_existing_time_bound_forms(args, expected) -> None:
    params = _run_and_capture(*args)

    assert (params["start_time"], params["end_time"]) == expected


@pytest.mark.parametrize("scheme", ["http", "socks5h"])
@pytest.mark.parametrize("environment", [False, True], ids=["explicit", "environment"])
def test_cli_refused_proxy_reports_safe_proxy_guidance(
    scheme, environment, monkeypatch, caplog
) -> None:
    caplog.set_level("DEBUG")
    with socket.socket() as refused:
        refused.bind(("127.0.0.1", 0))
        port = refused.getsockname()[1]
        proxy = f"{scheme}://PRIVATE_USER:PRIVATE_PASSWORD@127.0.0.1:{port}"
        args = [
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "--max_attempts",
            "1",
            "--logging",
            "debug",
        ]
        if environment:
            monkeypatch.setenv("https_proxy", proxy)
            monkeypatch.setenv("no_proxy", "")
        else:
            args.extend(["--proxy", proxy])
        with pytest.raises(SystemExit) as error:
            main(args)

    assert error.value.code == 1
    assert "Unable to connect through the proxy" in caplog.text
    assert "internet connection" not in caplog.text
    assert "PRIVATE_USER" not in caplog.text
    assert "PRIVATE_PASSWORD" not in caplog.text


@pytest.mark.parametrize("value", ["a,b,c", "a b c", "a;b;c", "a, b; c", "only"])
def test_splitter(value) -> None:
    assert splitter(value) == (["only"] if value == "only" else ["a", "b", "c"])


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([True, "true", "yes", "t", "y", "1", "enable", "True", "YES"], True),
        ([False, "false", "no", "f", "n", "0", "disable", "False", "NO"], False),
    ],
)
def test_str2bool(values, expected) -> None:
    for value in values:
        assert str2bool(value) is expected


@pytest.mark.parametrize(
    ("parse", "value"),
    [(str2bool, "maybe")]
    + [
        (parse_header, value)
        for value in (
            "BrokenHeader",
            "X-Test: hello\r\nInjected: nope",
            "Bad Header: value",
            ":somevalue",
        )
    ],
)
def test_cli_value_parsers_reject_invalid_input(parse, value) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        parse(value)


@pytest.mark.parametrize(
    ("flags", "level", "disabled"),
    [
        (["--testing"], "debug", False),
        (["--verbose"], "debug", False),
        (["--quiet"], "info", False),
        (["--logging", "none"], None, True),
        (["--quiet", "--logging", "debug"], "debug", False),
    ],
)
def test_logging_controls(flags, level, disabled) -> None:
    with (
        patch("chat_downloader.cli.set_log_level") as set_level,
        patch("chat_downloader.cli.disable_logger") as disable,
    ):
        kwargs = _run_and_capture(*flags)
    assert disable.called is disabled
    if level is not None:
        set_level.assert_called_once_with(level)
    assert "logging" not in kwargs
    assert kwargs["quiet"] is ("--quiet" in flags)
    assert kwargs["pause_on_debug"] is ("--testing" in flags)


def test_cli_logging_follows_redirects_and_does_not_emit_child_warnings_when_muted():
    child = logging.getLogger("urllib3.connectionpool")
    state = [(logger.handlers[:], logger.level, logger.disabled) for logger in loggers]

    def emit(**_options):
        child.warning("synthetic connection warning")
        return RunResult(success=True)

    enabled, muted, next_stream = io.StringIO(), io.StringIO(), io.StringIO()
    with patch("chat_downloader.cli.run", emit):
        with redirect_stderr(enabled):
            main([URL, "--logging", "warning"])
        with redirect_stderr(muted):
            main([URL, "--logging", "none"])
        with redirect_stderr(next_stream):
            main([URL, "--logging", "warning"])

    assert enabled.getvalue().count("synthetic connection warning") == 1
    assert muted.getvalue() == ""
    assert next_stream.getvalue().count("synthetic connection warning") == 1
    assert [
        (logger.handlers, logger.level, logger.disabled) for logger in loggers
    ] == state


@pytest.mark.parametrize("flag", ["pause_on_debug", "exit_on_debug"])
def test_debug_control_flag(flag) -> None:
    assert _run_and_capture(f"--{flag}")[flag] is True


@pytest.mark.parametrize(
    ("arguments", "headers"),
    [
        (["--user-agent", "MyBot/1.0"], {"User-Agent": "MyBot/1.0"}),
        (["--header", "Accept-Language: en"], {"Accept-Language": "en"}),
        (["--header", "X-Foo:   bar   "], {"X-Foo": "bar"}),
        (["--header", "X-Key:value"], {"X-Key": "value"}),
        (
            ["--header", "X-A: one", "--header", "X-B: two"],
            {"X-A": "one", "X-B": "two"},
        ),
        (
            ["--user-agent", "TestAgent/2.0", "--header", "Accept: application/json"],
            {"User-Agent": "TestAgent/2.0", "Accept": "application/json"},
        ),
        (["--user-agent", "UA", "--header", "user-agent: CLI"], {"User-Agent": "CLI"}),
        (
            ["--header", "Authorization: Bearer tok:en"],
            {"Authorization": "Bearer tok:en"},
        ),
        (
            ["--request_profile", "youtube_ios", "--user-agent", "Override/9.9"],
            {"User-Agent": "Override/9.9"},
        ),
        (
            [
                "--request_profile",
                "twitch_web",
                "--header",
                "Accept-Language: de-DE,de;q=0.8",
            ],
            {"Accept-Language": "de-DE,de;q=0.8"},
        ),
    ],
)
def test_explicit_headers_are_normalized_and_merged(arguments, headers) -> None:
    assert _run_and_capture(*arguments)["headers"] == headers


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ([], {"auto_profile_fallback": True}),
        (
            ["--request_profile", "youtube_android"],
            {"request_profile": "youtube_android"},
        ),
        (
            ["--twitch_client_id", "custom-client"],
            {"twitch_client_id": "custom-client"},
        ),
        (["--auto_profile_fallback", "false"], {"auto_profile_fallback": False}),
        (
            ["-c", "/tmp/cookies.txt", "-p", "socks5://127.0.0.1:1080"],
            {"cookies": "/tmp/cookies.txt", "proxy": "socks5://127.0.0.1:1080"},
        ),
        (
            [
                "--cookies",
                "/tmp/cookies.txt",
                "--proxy",
                "socks5://127.0.0.1:1080",
                "--connect_timeout",
                "12.5",
                "--read_timeout",
                "33.5",
                "--request_profile",
                "youtube_web",
                "--auto_profile_fallback",
                "false",
            ],
            {
                "cookies": "/tmp/cookies.txt",
                "proxy": "socks5://127.0.0.1:1080",
                "connect_timeout": 12.5,
                "read_timeout": 33.5,
                "request_profile": "youtube_web",
                "auto_profile_fallback": False,
            },
        ),
    ],
)
def test_init_session_arguments(arguments, expected) -> None:
    actual = _run_and_capture(*arguments)
    assert {key: actual[key] for key in expected} == expected
    assert "headers" not in actual


@pytest.mark.parametrize("missing", [False, True])
def test_cli_registration_uses_dataclass_metadata(monkeypatch, missing) -> None:
    original = cli_args_module._build_field_info

    def build_field_info(dc_class):
        info = original(dc_class)
        if missing and dc_class is ChatRequest:
            info.pop("url")
        elif not missing and dc_class is DownloaderConfig:
            info["connect_timeout"]["flags"] = ["-T"]
        return info

    monkeypatch.setattr(cli_args_module, "_build_field_info", build_field_info)
    if missing:
        with pytest.raises(RuntimeError, match="no matching dataclass CLI metadata"):
            main([URL])
    else:
        assert _run_and_capture("-T", "12.5")["connect_timeout"] == 12.5


@pytest.mark.parametrize(
    "value",
    ["Authorization=Bearer SYNTHETIC", ":SYNTHETIC", "SYNTHETIC bad name: value"],
)
def test_invalid_header_flag_redacts_parse_error(value, capsys) -> None:
    with pytest.raises(SystemExit) as error:
        main([URL, "--header", value])
    assert error.value.code == 2
    stderr = capsys.readouterr().err
    assert "Invalid header" in stderr
    assert "SYNTHETIC" not in stderr


def test_main_restores_logger_state(monkeypatch) -> None:
    def snapshot():
        return [
            (logger.handlers.copy(), logger.level, logger.disabled)
            for logger in loggers
        ]

    def fake_run(**kwargs):
        observed.append(snapshot())
        return RunResult(success=True)

    observed = []
    monkeypatch.setattr("chat_downloader.cli.run", fake_run)
    for logger in loggers:
        monkeypatch.setattr(logger, "disabled", True)
    original = snapshot()

    main([URL, "--logging", "none"])
    assert all(disabled for _, _, disabled in observed[0])
    assert snapshot() == original

    main([URL, "--logging", "debug"])
    assert all(
        level == logging.DEBUG and not disabled for _, level, disabled in observed[1]
    )
    assert snapshot() == original


def test_parse_header_returns_key_value_pair() -> None:
    assert parse_header("X-Test: value") == ("X-Test", "value")


@pytest.mark.parametrize("model", [ChatRequest, DownloaderConfig, RunConfig])
def test_every_dataclass_cli_field_is_registered_with_the_parser(model) -> None:
    """CLI metadata lives on the models; parser registration stays explicit."""
    destinations = {action.dest for action in _build_arg_parser()._actions}
    cli_fields = {f.name for f in dataclasses.fields(model) if f.metadata.get("cli")}
    assert cli_fields
    assert cli_fields <= destinations


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"request_profile": None}, {}),
        (
            {"request_profile": None, "user_agent": "UA", "headers_list": {}},
            {"User-Agent": "UA"},
        ),
        (
            {
                "request_profile": None,
                "user_agent": "from-ua",
                "headers_list": {"User-Agent": "from-header"},
            },
            {"User-Agent": "from-header"},
        ),
        (
            {"request_profile": "youtube_web", "user_agent": "custom-ua"},
            {"User-Agent": "custom-ua"},
        ),
    ],
)
def test_build_request_headers_removes_cli_keys_and_respects_precedence(
    arguments, expected
):
    assert _build_request_headers(arguments) == expected
    assert "user_agent" not in arguments
    assert "headers_list" not in arguments
