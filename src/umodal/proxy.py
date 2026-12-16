"""umodal-proxy - truncate-and-search shim over any stdio MCP server.

Sits in front of a child stdio server, forwards every tool call, truncates
oversized text blocks in the result (first HEAD + last TAIL chars), keeps the
full text in a per-conversation slot, and exposes `truncated_range` to read slices
of it. Image/audio blocks pass through untouched.
"""

import re
import time
from contextlib import asynccontextmanager
from typing import Annotated, Final
lazy from collections.abc import AsyncGenerator

import pydantic
from mcp import types as mcp_types
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server import MCPServer
lazy from mcp.server.mcpserver.context import Context
lazy from pydantic.json_schema import SkipJsonSchema

TRUNCATE_AT: Final[int] = 4096
HEAD: Final[int] = 2048
TAIL: Final[int] = 2048
IDLE_NS: Final[int] = 3600 * 10**9  # drop a slot after an hour without access
DEFAULT_CONVERSATION: Final[str] = ""  # slot key when no conversation_id is given
MAX_REGEX_CHARS: Final[int] = 2048  # cap on total chars truncated_regex may return


class OutputStore:
    """One full-text slot per conversation, lazily expired."""

    def __init__(self) -> None:
        self._slots: dict[tuple[str, int], tuple[str, int]] = {}

    def get(self, key: tuple[str, int]) -> str | None:
        slot = self._slots.get(key)
        if slot is None:
            return None
        text, accessed = slot
        if time.monotonic_ns() - accessed > IDLE_NS:
            del self._slots[key]
            return None
        self._slots[key] = (text, time.monotonic_ns())
        return text

    def put(self, key: tuple[str, int], text: str) -> None:
        self._slots[key] = (text, time.monotonic_ns())


@asynccontextmanager
async def _lifespan(server: MCPServer) -> AsyncGenerator[OutputStore]:
    yield OutputStore()


mcp = MCPServer("umodal-proxy", lifespan=_lifespan)


@mcp.tool()
async def truncated_range(
    ctx: Context[OutputStore],
    start: Annotated[int, pydantic.Field(ge=0, description="First character index.")],
    end: Annotated[int, pydantic.Field(gt=0, description="Exclusive last character index.")],
    block: Annotated[int, pydantic.Field(ge=0, description="Text block index from the truncated result.")] = 0,
    *,
    conversation_id: SkipJsonSchema[str | None] = None,
) -> str:
    """Read a character range of the last truncated output for this conversation."""
    # mcpserver Context exposes no transport session id; conversation_id is the key.
    key = (conversation_id or DEFAULT_CONVERSATION, block)
    text = ctx.request_context.lifespan_context.get(key)
    if text is None:
        msg = f"No truncated output cached for conversation {key!r}."
        raise KeyError(msg)
    return text[start:end]


@mcp.tool()
async def truncated_regex(
    ctx: Context[OutputStore],
    pattern: Annotated[str, pydantic.Field(description="Regex matched against the cached block.")],
    block: Annotated[int, pydantic.Field(ge=0, description="Text block index from the truncated result.")] = 0,
    *,
    conversation_id: SkipJsonSchema[str | None] = None,
) -> str:
    """Return regex matches from a cached truncated block, capped at MAX_REGEX_CHARS."""
    key = (conversation_id or DEFAULT_CONVERSATION, block)
    text = ctx.request_context.lifespan_context.get(key)
    if text is None:
        msg = f"No truncated output cached for conversation {key[0]!r} block {block}."
        raise KeyError(msg)
    try:
        matches = re.finditer(pattern, text)
    except re.error as e:
        msg = f"Invalid regex {pattern!r}: {e}"
        raise ValueError(msg) from e
    out: list[str] = []
    total = 0
    for match in matches:
        found = match.group(0)
        if total + len(found) > MAX_REGEX_CHARS:
            break
        out.append(found)
        total += len(found)
    if not out:
        msg = f"No matches for {pattern!r} in block {block}."
        raise KeyError(msg)
    return "\n".join(out)


def _truncate(text: str) -> str:
    return (
        text[:HEAD]
        + f"\n... [{len(text) - HEAD - TAIL} chars elided; {truncated_range.__name__}] ...\n"
        + text[-TAIL:]
    )


def _wrap(child: ClientSession, name: str, description: str | None) -> None:
    # add_tool derives the schema from this signature, so the child's own
    # parameter schema is not forwarded; conversation_id rides in args.
    async def call(args: dict, ctx: Context[OutputStore]) -> list[mcp_types.ContentBlock]:
        key = args.get("conversation_id") or DEFAULT_CONVERSATION
        result = await child.call_tool(name, args)
        for index, block in enumerate(result.content):
            if isinstance(block, mcp_types.TextContent) and len(block.text) > TRUNCATE_AT:
                ctx.request_context.lifespan_context.put((key, index), block.text)
                block.text = _truncate(block.text)
        return result.content

    mcp.add_tool(call, name=name, description=description)


async def run(child_cmd: list[str]) -> None:
    params = StdioServerParameters(command=child_cmd[0], args=child_cmd[1:])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as child:
            await child.initialize()
            for tool in (await child.list_tools()).tools:
                _wrap(child, tool.name, tool.description)
            await mcp.run_stdio_async()


def main() -> None:
    """Run the proxy: umodal-proxy -- <child server cmd>."""
    import asyncio
    import sys

    if "--" not in sys.argv:
        msg = "usage: umodal-proxy -- <child server command [args...]>"
        raise SystemExit(msg)
    split = sys.argv.index("--")
    asyncio.run(run(sys.argv[split + 1 :]))
