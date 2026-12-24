# SPDX-License-Identifier: MIT

"""Connect the tools to the MCP SDK over the client's standard streams."""

from __future__ import annotations

import signal
from typing import IO, TYPE_CHECKING, cast

import anyio
import mcp_types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import MCPError
from pydantic import ValidationError

from chat_downloader.metadata import __version__

from .catalog import INSTRUCTIONS, TOOLS
from .diagnostics import PROGRAM, Diagnostics
from .errors import Failure, ToolFailure
from .results import compact
from .supervisor import Supervisor
from .tools import Toolbox
from .wire import Gate

if TYPE_CHECKING:
    from collections.abc import Mapping

    from mcp.server.context import ServerRequestContext

    from .archive_files import Archive
    from .wire import RequestId

_TOOL_NAMES = frozenset(spec.name for spec in TOOLS)


def _describe_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name=spec.name,
            description=spec.description,
            input_schema=spec.input_schema,
            output_schema=spec.output_schema,
            annotations=types.ToolAnnotations(
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=not spec.contacts_provider,
                open_world_hint=spec.contacts_provider,
            ),
        )
        for spec in TOOLS
    ]


def _validates(line: str, request_id: RequestId) -> bool:
    """Whether the SDK's reader takes a line for this request or notification.

    The reader runs the same validation. Newer SDK versions then also reject a
    request that only passed as a notification, because its ID is invalid.
    """
    try:
        message = types.jsonrpc_message_adapter.validate_json(line, by_name=False)
    except ValidationError:
        return False
    if request_id is None:
        return isinstance(message, types.JSONRPCNotification)
    return isinstance(message, types.JSONRPCRequest) and message.id == request_id


def _failed(failure: ToolFailure) -> types.CallToolResult:
    text = types.TextContent(type="text", text=str(failure))
    return types.CallToolResult(content=[text], is_error=True)


def build_server(toolbox: Toolbox, gate: Gate, diagnostics: Diagnostics) -> Server:
    """Create a server that offers tools and nothing else."""
    tools = _describe_tools()

    async def list_tools(
        _context: ServerRequestContext, _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tools)

    async def call_tool(
        context: ServerRequestContext, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        if params.name not in _TOOL_NAMES:
            raise MCPError(types.INVALID_PARAMS, "Unknown tool")
        try:
            result = await toolbox.run(params.name, params.arguments)
        except ToolFailure as failure:
            return _failed(failure)
        except anyio.get_cancelled_exc_class():
            # The SDK sends no reply after this, so nothing else releases it.
            gate.release(context.request_id)
            raise
        except Exception:  # noqa: BLE001 — its text could hold private data
            diagnostics.event("internal error in a tool call")
            return _failed(ToolFailure(Failure.INTERNAL_ERROR))
        text = types.TextContent(type="text", text=compact(result))
        return types.CallToolResult(content=[text], structured_content=result)

    return Server(
        PROGRAM,
        version=__version__,
        instructions=INSTRUCTIONS,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


async def _close_on_signal(gate: Gate) -> None:
    with anyio.open_signal_receiver(signal.SIGINT, signal.SIGTERM) as signals:
        async for _signal in signals:
            gate.close()


async def _serve(
    stdin: int, stdout: int, diagnostics: Diagnostics, archives: Mapping[str, Archive]
) -> None:
    """Serve one client until its input ends or a signal arrives.

    The signal receiver outlives the supervisor, so a repeated signal cannot
    interrupt the cleanup of the child processes.
    """
    gate = Gate(stdin, stdout, diagnostics, _validates)
    async with anyio.create_task_group() as signals:
        signals.start_soon(_close_on_signal, gate)
        async with Supervisor() as supervisor:
            server = build_server(Toolbox(archives, supervisor), gate, diagnostics)
            stream = anyio.wrap_file(cast("IO[str]", gate))
            async with stdio_server(stream, stream) as (reader, writer):
                options = server.create_initialization_options()
                await server.run(reader, writer, options)
                # A client that no longer reads must not hold up the exit.
                gate.close()
        signals.cancel_scope.cancel()


def serve(
    stdin: int, stdout: int, diagnostics: Diagnostics, archives: Mapping[str, Archive]
) -> None:
    """Run the server on private descriptors of the client's streams."""
    anyio.run(_serve, stdin, stdout, diagnostics, archives)
