# SPDX-License-Identifier: MIT

"""Command-line entry point for chat-downloader."""

from __future__ import annotations

import argparse
import contextlib
import os
import signal
import sys
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from .chat_downloader import run
from .cli_args import (
    _add_chat_args,
    _add_debug_args,
    _add_format_site_output_args,
    _add_init_args,
    _add_retry_args,
    _build_request_headers,
    _ParamRegistrar,
    _rename_default_argument_groups,
)
from .debugging import (
    disable_logger,
    install_cli_log_handler,
    log,
    loggers,
    set_log_level,
)
from .metadata import __program__, __summary__, __version__
from .utils.interrupts import raise_or_defer_interrupt
from .utils.time_utils import ensure_seconds

if TYPE_CHECKING:
    from collections.abc import Sequence
    from types import FrameType

    from _typeshed import SupportsWrite


# Windows os.kill() calls TerminateProcess with the signal number as exit code.
_RESEND_SIGNALS = os.name == "posix"


class _ForcedInterrupt(KeyboardInterrupt):
    """Second CLI signal that ends the process after its warning is logged."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


def _exit_for_signal(signum: int) -> NoReturn:
    """End the process by ``signum`` without printing a Python traceback.

    On POSIX, re-raising the signal with its default action reports the
    termination to the parent shell the same way an uncaught interrupt does.
    Elsewhere, or if delivery fails, exit with the conventional ``128 + signum``.
    """
    sys.stderr.flush()
    if _RESEND_SIGNALS:
        with contextlib.suppress(AttributeError, ValueError, OSError):
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
    raise SystemExit(128 + signum)


def _install_cli_signal_handlers(restore: contextlib.ExitStack | None = None) -> None:
    """Finish the active record before interrupting and flushing CLI output.

    Provider reads stay immediately interruptible. A second signal restores its
    default handler and raises immediately, allowing cleanup to be force-killed.
    """
    state = {"triggered": False}

    def handler(signum: int, _frame: FrameType | None) -> None:
        if state["triggered"]:
            signal.signal(signum, signal.SIG_DFL)
            log("warning", "Second signal received; interrupting cleanup.")
            raise _ForcedInterrupt(signum)
        state["triggered"] = True
        log(
            "info",
            f"Signal {signum} received; finalizing output (send again to force exit).",
        )
        raise_or_defer_interrupt()

    for sig in (signal.SIGINT, signal.SIGTERM):
        # The signal may be unavailable (e.g. SIGTERM on some Windows
        # configs) or we may not be on the main thread; soft fail so
        # library callers using CLI helpers from a worker keep working.
        with contextlib.suppress(AttributeError, ValueError, OSError):
            previous = signal.getsignal(sig)
            # Python cannot reinstall a handler owned by native code.
            if previous is not None:
                signal.signal(sig, handler)
                if restore is not None:
                    restore.callback(signal.signal, sig, previous)


class _ArgumentParser(argparse.ArgumentParser):
    """Apply CLI parsing and output conventions to argparse."""

    def _parse_optional(
        self, arg_string: str
    ) -> list[tuple[argparse.Action | None, str, str | None, str | None]] | None:
        # argparse recognizes negative numbers as values, but skips clock offsets.
        if (
            arg_string.startswith("-")
            and ":" in arg_string
            and ensure_seconds(arg_string) is not None
        ):
            return None
        return super()._parse_optional(arg_string)

    def _print_message(
        self, message: str, file: SupportsWrite[str] | None = None
    ) -> None:
        """Let the CLI handle output failures, including unbuffered help/version."""
        if message:
            (file or sys.stderr).write(message)


def _build_arg_parser() -> argparse.ArgumentParser:
    """Build the fully-configured argparse parser for the CLI."""
    parser = _ArgumentParser(description=__summary__)
    parser.prog = __program__
    parser.add_argument("--version", action="version", version=__version__)

    reg = _ParamRegistrar()
    _add_chat_args(reg, parser)
    _add_retry_args(reg, parser)
    _add_format_site_output_args(reg, parser)
    _add_debug_args(reg, parser)
    _add_init_args(reg, parser)
    _rename_default_argument_groups(parser)

    return parser


def _run_cli(cli_args: Sequence[str] | None) -> None:
    """Parse cli_args (default sys.argv[1:]) and run the chat downloader."""
    parser = _build_arg_parser()
    args = parser.parse_args(args=cli_args)

    if args.testing:  # (only for CLI)
        args.logging = "debug"
        args.pause_on_debug = True

    if args.verbose:
        args.logging = "debug"

    if args.logging == "none":
        disable_logger()
    else:
        set_log_level(args.logging)
        install_cli_log_handler(args.logging)

    args_dict = vars(args).copy()
    for cli_only in ("logging", "testing", "verbose"):
        args_dict.pop(cli_only, None)

    headers = _build_request_headers(args_dict)
    if headers:
        args_dict["headers"] = headers

    result = run(**args_dict)
    if not result.success or result.interrupted:
        sys.exit(1)


def main(cli_args: Sequence[str] | None = None) -> None:
    """Run the CLI and prevent a closed stdout pipe from breaking finalization."""
    try:
        with contextlib.ExitStack() as restore:
            for logger in loggers:
                restore.callback(setattr, logger, "handlers", logger.handlers.copy())
                restore.callback(logger.setLevel, logger.level)
                restore.callback(setattr, logger, "disabled", logger.disabled)
            _install_cli_signal_handlers(restore)
            try:
                _run_cli(cli_args)
            finally:
                # A second signal may have interrupted a blocked stdout flush.
                # Retrying it here could prevent the forced exit.
                if not isinstance(sys.exception(), _ForcedInterrupt):
                    sys.stdout.flush()
    except BrokenPipeError:
        # The interpreter flushes stdout again at exit; keep that flush harmless.
        with Path(os.devnull).open("w", encoding="utf-8") as devnull:
            os.dup2(devnull.fileno(), sys.stdout.fileno())
        raise SystemExit(1) from None
    except _ForcedInterrupt as interrupt:
        # The handler already logged the forced exit; a traceback adds nothing.
        _exit_for_signal(interrupt.signum)
