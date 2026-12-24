# SPDX-License-Identifier: MIT

"""The six read-only tools: check arguments, run one child, shape its result."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from pydantic import ValidationError

from chat_downloader.errors import InvalidParameter
from chat_downloader.runtime.site_dispatch import public_access_policies
from chat_downloader.sites.filters import MessageFilter

from . import inputs, limits, outputs
from .cursors import CursorSigner, Position
from .errors import Failure, ToolFailure
from .results import (
    RawArchive,
    RawRetrieval,
    parse_raw,
    public_activity,
    public_statistics,
    shape,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from chat_downloader.sites.public_access import PublicAccess, PublicRoute

    from .archive_files import Archive

_NO_CLIPS = "monitor_chat does not accept clips."
_NO_WINDOW = "Problems: start_time and end_time need the URL of a video or clip."


type Arguments = Mapping[str, object] | None
type Handler = Callable[[Arguments, float], Awaitable[dict[str, object]]]


class Caller(Protocol):
    """Runs one request in a child process."""

    async def call(
        self, request: Mapping[str, object], started: float, timeout: float
    ) -> dict[str, object]:
        """Return the child's raw result or raise a ``ToolFailure``."""


@dataclass(frozen=True, slots=True)
class _Target:
    """One accepted URL."""

    site: str
    access: PublicAccess
    route: PublicRoute
    url: str

    @property
    def scope(self) -> outputs.UrlScope:
        return outputs.UrlScope(site=self.site, kind=self.route.kind, url=self.url)


def _parse[A: inputs.Arguments](model: type[A], arguments: Arguments) -> A:
    try:
        return model.model_validate(dict(arguments or {}))
    except ValidationError as error:
        problems = inputs.describe_problems(error, model)
        raise ToolFailure(Failure.INVALID_ARGUMENTS, problems) from None


def _resolve_url(url: str) -> _Target:
    for site, access in public_access_policies().items():
        match = access.resolve(url)
        if match is not None:
            return _Target(site, access, *match)
    raise ToolFailure(Failure.UNSUPPORTED_URL)


def _resolve_types(
    access: PublicAccess, arguments: inputs.TypedArguments
) -> list[str] | None:
    """Apply the provider's own filter rules; None selects every type."""
    groups = {name: list(kinds) for name, kinds in access.message_groups.items()}
    try:
        selection = MessageFilter(
            groups, arguments.message_groups, arguments.message_types
        )
    except InvalidParameter:
        raise ToolFailure(Failure.UNKNOWN_MESSAGE_TYPE) from None
    if selection.should_add({}):
        # Only a filter without any restriction accepts a message without a type.
        return None
    return sorted(
        kind
        for kind in access.message_types
        if selection.should_add({"message_type": kind})
    )


def _url_counts(raw: RawRetrieval) -> outputs.UrlCounts:
    return outputs.UrlCounts(
        upstream_records=raw.upstream_records,
        scanned=raw.scanned,
        matched=raw.matched,
        untimed=raw.untimed,
        returned=len(raw.messages),
        malformed_fields=raw.malformed_fields,
    )


class Toolbox:
    """Handle tool calls for one session."""

    def __init__(self, archives: Mapping[str, Archive], caller: Caller) -> None:
        """Serve the pinned archives and run every call through ``caller``."""
        self._archives = archives
        self._caller = caller
        self._signer = CursorSigner()

        self._handlers: dict[str, Handler] = {
            "get_chat": self._get_chat,
            "search_chat": self._search_chat,
            "get_chat_stats": self._get_chat_stats,
            "get_stream_info": self._get_stream_info,
            "monitor_chat": self._monitor_chat,
            "analyze_archive": self._analyze_archive,
        }

    async def run(self, name: str, arguments: Arguments) -> dict[str, object]:
        """Run one of ``TOOLS`` and return its structured result."""
        started = time.monotonic()
        return await self._handlers[name](arguments, started)

    async def _get_chat(
        self, arguments: Arguments, started: float
    ) -> dict[str, object]:
        chat = _parse(inputs.GetChatArguments, arguments)
        criteria: dict[str, object] = {
            "max_messages": chat.max_messages,
            "full_reason": "message_limit",
        }
        return await self._messages("get_chat", chat, criteria, started)

    async def _search_chat(
        self, arguments: Arguments, started: float
    ) -> dict[str, object]:
        search = _parse(inputs.SearchChatArguments, arguments)
        criteria: dict[str, object] = {
            "keyword": search.keyword,
            "author": search.author,
            "max_messages": search.max_matches,
            "full_reason": "match_limit",
        }
        return await self._messages("search_chat", search, criteria, started)

    async def _retrieve(
        self, target: _Target, job: dict[str, object], started: float, timeout: float
    ) -> RawRetrieval:
        """Run one provider request; without any message a failure is an error."""
        request = {
            "site": target.site,
            "url": target.url,
            "kind": target.route.kind,
            "timeout_seconds": timeout,
            **job,
        }
        raw = parse_raw(
            RawRetrieval, await self._caller.call(request, started, timeout)
        )
        if not raw.scanned:
            if raw.stop_reason == "provider_error":
                raise ToolFailure(Failure.PROVIDER_ERROR)
            if raw.stop_reason == "resource_limit" and raw.stream is None:
                raise ToolFailure(Failure.RESOURCE_LIMIT)
        return raw

    async def _replay(
        self,
        tool: str,
        arguments: inputs.ReplayArguments,
        criteria: dict[str, object],
        started: float,
    ) -> tuple[_Target, RawRetrieval]:
        target = _resolve_url(arguments.url)
        window = arguments.start_time, arguments.end_time
        if window != (None, None) and not target.route.accepts_window:
            raise ToolFailure(Failure.INVALID_ARGUMENTS, _NO_WINDOW)
        job = {
            "tool": tool,
            "start_time": arguments.start_time,
            "end_time": arguments.end_time,
            "message_types": _resolve_types(target.access, arguments),
            "max_scan": arguments.max_scan,
            **criteria,
        }
        timeout = arguments.timeout_seconds
        return target, await self._retrieve(target, job, started, timeout)

    async def _messages(
        self,
        tool: str,
        arguments: inputs.ReplayArguments,
        criteria: dict[str, object],
        started: float,
    ) -> dict[str, object]:
        target, raw = await self._replay(tool, arguments, criteria, started)
        return shape(
            raw,
            lambda truncation: outputs.ChatResult(
                untrusted_content=True,
                stop_reason=raw.stop_reason,
                partial=raw.partial,
                record_loss=raw.record_loss,
                truncation=truncation,
                scope=target.scope,
                window=raw.window,
                stream=raw.stream,
                counts=_url_counts(raw),
                messages=raw.messages,
            ),
        )

    async def _get_chat_stats(
        self, arguments: Arguments, started: float
    ) -> dict[str, object]:
        wanted = _parse(inputs.GetChatStatsArguments, arguments)
        criteria: dict[str, object] = {"bucket_seconds": wanted.bucket_seconds}
        target, raw = await self._replay("get_chat_stats", wanted, criteria, started)
        statistics = raw.statistics
        if statistics is None:
            raise ToolFailure(Failure.WORKER_FAILED)
        return shape(
            raw,
            lambda truncation: outputs.ChatStatsResult(
                untrusted_content=True,
                stop_reason=raw.stop_reason,
                partial=raw.partial,
                record_loss=raw.record_loss,
                truncation=truncation,
                scope=target.scope,
                window=raw.window,
                stream=raw.stream,
                counts=_url_counts(raw),
                statistics=public_statistics(statistics),
            ),
        )

    async def _get_stream_info(
        self, arguments: Arguments, started: float
    ) -> dict[str, object]:
        wanted = _parse(inputs.GetStreamInfoArguments, arguments)
        target = _resolve_url(wanted.url)
        job: dict[str, object] = {"tool": "get_stream_info"}
        raw = await self._retrieve(target, job, started, wanted.timeout_seconds)
        fields = {} if raw.stream is None else raw.stream.model_dump()
        unknown = [
            name for name in outputs.Stream.model_fields if fields.get(name) is None
        ]
        return shape(
            raw,
            lambda truncation: outputs.StreamInfoResult(
                untrusted_content=True,
                stop_reason=raw.stop_reason,
                partial=raw.partial,
                record_loss=raw.record_loss,
                truncation=truncation,
                scope=target.scope,
                stream=raw.stream,
                unknown=unknown,
            ),
        )

    async def _monitor_chat(
        self, arguments: Arguments, started: float
    ) -> dict[str, object]:
        wanted = _parse(inputs.MonitorChatArguments, arguments)
        target = _resolve_url(wanted.url)
        if target.route.kind == "clip":
            raise ToolFailure(Failure.UNSUPPORTED_URL, _NO_CLIPS)
        duration = wanted.duration_seconds
        job: dict[str, object] = {
            "tool": "monitor_chat",
            "message_types": _resolve_types(target.access, wanted),
            "max_messages": wanted.max_messages,
            "full_reason": "message_limit",
            "duration_seconds": duration,
        }
        timeout = (
            limits.MONITOR_SETUP_SECONDS + duration + limits.MONITOR_MARGIN_SECONDS
        )
        raw = await self._retrieve(target, job, started, timeout)
        return shape(
            raw,
            lambda truncation: outputs.MonitorResult(
                untrusted_content=True,
                stop_reason=raw.stop_reason,
                partial=raw.partial,
                record_loss=raw.record_loss,
                truncation=truncation,
                scope=target.scope,
                stream=raw.stream,
                counts=_url_counts(raw),
                observed_seconds=raw.observed_seconds,
                before_observation=raw.before_observation,
                messages=raw.messages,
            ),
        )

    async def _analyze_archive(
        self, arguments: Arguments, started: float
    ) -> dict[str, object]:
        wanted = _parse(inputs.AnalyzeArchiveArguments, arguments)
        archive = self._archives.get(wanted.archive)
        if archive is None:
            raise ToolFailure(Failure.UNKNOWN_ARCHIVE)
        first = Position()
        if wanted.cursor is not None:
            first = self._signer.read(archive.index, wanted.cursor)
        job: dict[str, object] = {
            "descriptor": archive.descriptor,
            "position": {
                "offset": first.offset,
                "records": first.records,
                "state": first.state,
                "record_loss": first.record_loss,
            },
            "keyword": wanted.keyword,
            "author": wanted.author,
            "message_types": wanted.message_types,
            "offsets": [wanted.start_offset, wanted.end_offset],
            "timestamps": wanted.timestamps,
            "bucket_seconds": wanted.bucket_seconds,
            "peak_count": wanted.peak_count,
            "max_messages": wanted.max_messages,
            "max_records": wanted.max_records,
        }
        raw = parse_raw(
            RawArchive,
            await self._caller.call(job, started, wanted.timeout_seconds),
        )
        statistics = raw.statistics
        if statistics is None:
            raise ToolFailure(Failure.WORKER_FAILED)
        if raw.size is not None and raw.size < first.offset:
            raise ToolFailure(Failure.ARCHIVE_CHANGED)

        def assemble(truncation: list[str]) -> outputs.ArchiveResult:
            shown = public_statistics(statistics)
            shown.peaks = public_activity(statistics.time_basis, statistics.peaks)
            return outputs.ArchiveResult(
                untrusted_content=True,
                stop_reason=raw.stop_reason,
                partial=raw.partial,
                record_loss=raw.record_loss,
                truncation=truncation,
                scope=outputs.ArchiveScope(
                    archive=archive.name,
                    size_bytes=raw.size,
                    end_offset_bytes=raw.position.offset,
                    first_record=first.records + 1,
                    records=raw.records,
                ),
                counts=outputs.ArchiveCounts(
                    scanned=raw.scanned,
                    matched=raw.matched,
                    untimed=raw.untimed,
                    returned=len(raw.messages),
                    malformed=raw.issues.invalid_jsonl,
                    non_object=raw.issues.non_object_record,
                    oversized=raw.issues.oversized_record,
                    changed=raw.issues.changed_record,
                    malformed_fields=raw.malformed_fields,
                ),
                statistics=shown,
                messages=raw.messages,
                next_cursor=self._signer.issue(archive.index, raw.position),
            )

        return shape(raw, assemble)
