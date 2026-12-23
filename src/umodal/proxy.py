"""umodal-proxy - truncate-and-search shim over any stdio MCP server.

Sits in front of a child stdio server, forwards every tool call, truncates
oversized text blocks in the result (first HEAD + last TAIL chars), keeps the
full text in a per-conversation slot, and exposes `truncated_range` to read slices
of it. Image/audio blocks pass through untouched.
"""

import functools
import operator
import threading
import time
from contextlib import asynccontextmanager
from typing import Annotated, Any, Final
lazy from collections.abc import AsyncGenerator, Sequence

import pydantic
import pydantic_settings
import re2
from mcp import types as mcp_types
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server import MCPServer
lazy from mcp.server.mcpserver.context import Context
lazy from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase
lazy from pydantic.json_schema import SkipJsonSchema

from umodal import __version__
from umodal.errors import UModalError


class Settings(pydantic_settings.BaseSettings, env_prefix="UMODAL_PROXY_", frozen=True, use_attribute_docstrings=True):
    """Runtime configuration, read from UMODAL_PROXY_* environment variables at import."""

    truncate_tokens: int = pydantic.Field(default=4096, ge=1)
    "Truncation threshold in tokens; estimated at 3 characters per token."


SETTINGS: Final[Settings] = Settings()

TOKENIZATION_RATIO: Final[int] = 3  # 2.913
"Mean chars/token measured using raw web data on mistral 5, glimmer 1.5, gemma 4, qwen 4"
TRUNCATE_AT_CHARS: Final[int] = SETTINGS.truncate_tokens * TOKENIZATION_RATIO
HEAD_CHARS: Final[int] = TRUNCATE_AT_CHARS // 2
TAIL_CHARS: Final[int] = TRUNCATE_AT_CHARS // 2
IDLE_NS: Final[int] = 3600 * 10**9  # drop a slot after an hour without access
DEFAULT_CONVERSATION: Final[str] = ""  # slot key when no conversation_id is given


class OutputStore:
    """One full-text slot per conversation; expired slots swept on every put."""

    def __init__(self) -> None:
        self._slots: dict[tuple[str, int], tuple[str, int]] = {}
        self._mutex = threading.Lock()

    def get(self, key: tuple[str, int]) -> str | None:
        with self._mutex:
            slot = self._slots.pop(key, None)
            if slot is None:
                return None
            text, accessed = slot
            if time.monotonic_ns() - accessed > IDLE_NS:
                return None
            self._slots[key] = (text, time.monotonic_ns())
            return text

    def put(self, key: tuple[str, int], text: str) -> None:
        with self._mutex:
            now = time.monotonic_ns()
            for stale in [k for k, (_, ts) in self._slots.items() if now - ts > IDLE_NS]:
                del self._slots[stale]
            self._slots[key] = (text, now)


@asynccontextmanager
async def _lifespan(server: MCPServer) -> AsyncGenerator[OutputStore]:
    yield OutputStore()


mcp = MCPServer("umodal-proxy", version=__version__, lifespan=_lifespan)


class UModalProxyError(UModalError):
    """Failure originating in the proxy itself, as opposed to the child server."""


@mcp.tool()
@UModalProxyError.decorate
async def truncated_range(
    ctx: Context[OutputStore],
    start: Annotated[int, pydantic.Field(ge=0, description="First character index.")],
    end: Annotated[int, pydantic.Field(gt=0, description="Exclusive last character index.")],
    block: Annotated[int, pydantic.Field(ge=0, description="Text block index from the truncated result.")] = 0,
    *,
    conversation_id: SkipJsonSchema[str | None] = None,
) -> str:
    """Read a character range from the last truncated output of this conversation.
    No limit on range size."""
    # mcpserver Context exposes no transport session id; conversation_id is the key.
    key = (conversation_id or DEFAULT_CONVERSATION, block)
    text = ctx.request_context.lifespan_context.get(key)
    if text is None:
        msg = f"No truncated output cached for conversation {key!r}."
        raise KeyError(msg)
    return text[start:end]


@mcp.tool()
@UModalProxyError.decorate
async def truncated_regex(
    ctx: Context[OutputStore],
    pattern: Annotated[
        str,
        pydantic.Field(description="Regex matched against the cached block. Google/RE2 syntax."),
    ],
    # half because you can in theory have first match be (TRUNCATE_AT-1) then match >= TRUNCATE_AT next
    limit: Annotated[
        int,
        pydantic.Field(ge=1, description="Regex matches will be limited to this many returned characters."),
    ] = TRUNCATE_AT_CHARS // 2,
    block: Annotated[int, pydantic.Field(ge=0, description="Text block index from the truncated result.")] = 0,
    *,
    conversation_id: SkipJsonSchema[str | None] = None,
) -> list[mcp_types.TextContent]:
    """Match a regular expression against the last truncated output of this conversation.
    Returns one TextContent block per reponse."""
    key = (conversation_id or DEFAULT_CONVERSATION, block)
    text = ctx.request_context.lifespan_context.get(key)
    if text is None:
        msg = f"No truncated output cached for conversation {key[0]!r} block {block}."
        raise KeyError(msg)
    try:
        matches = re2.finditer(pattern, text)
    except re2.error as e:
        msg = f"Invalid regex {pattern!r}: {e}"
        raise ValueError(msg) from e
    out: list[str] = []
    for match in matches:
        found = match.group(0)
        if (full := len(found)) > limit:
            found = found[:limit] + f" ...[+{full - limit} characters elided due to {limit=}]"
        out.append(found)
        if sum(map(len, out)) > limit:
            break
    if not out:
        msg = f"No matches for {pattern!r} in block {block}."
        raise KeyError(msg)
    return [mcp_types.TextContent(type="text", text=found) for found in out]


TRUNCATION_TOOLS: Final[Sequence[str]] = (  # sequence not set for order preserving
    truncated_range.__name__,
    truncated_regex.__name__,
)


def _truncate(text: str, block: int) -> str:
    return (
        text[:HEAD_CHARS] + f"\n...[{len(text) - HEAD_CHARS - TAIL_CHARS} chars elided from block {block}; "
        f"use {','.join(TRUNCATION_TOOLS)} to inspect]...\n" + text[-TAIL_CHARS:]
    )


_JSON_TYPES: Final[dict[str, type]] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}


def _prop_kind(prop: dict, defs: dict) -> type | None:
    """Python type for a schema property, following $refs and anyOf unions."""
    if "$ref" in prop:
        return _prop_kind(defs.get(prop["$ref"].rsplit("/", 1)[-1], {}), defs)
    if (kind := _JSON_TYPES.get(prop.get("type", ""))) is not None:
        return kind
    if "anyOf" in prop:
        kinds: list[type] = []
        for branch in prop["anyOf"]:
            if branch.get("type") == "null":
                continue
            branch_kind = _prop_kind(branch, defs)
            if branch_kind is None:
                return None
            kinds.append(branch_kind)
        return kinds[0] if len(kinds) == 1 else functools.reduce(operator.or_, kinds)
    if "items" in prop:
        return list
    return None


def _arg_model(schema: dict) -> type[ArgModelBase]:
    """Pydantic arg model mirroring a child tool's inputSchema, plus hidden conversation_id."""
    required = set(schema.get("required", []))
    fields: dict[str, Any] = {
        "conversation_id": (str | None, pydantic.Field(default=None)),
    }
    for name, prop in schema.get("properties", {}).items():
        defs = schema.get("$defs", {})
        kind = _prop_kind(prop, defs)
        if kind is None:
            msg = f"Unsupported property type {prop.get('type') or prop.get('anyOf')!r} for {name!r}"
            raise ValueError(msg)
        if name in required:
            fields[name] = (kind, pydantic.Field(description=prop.get("description")))
        else:
            fields[name] = (kind | None, pydantic.Field(default=None, description=prop.get("description")))
    return pydantic.create_model("ChildArgs", __base__=ArgModelBase, **fields)


def _wrap(child: ClientSession, name: str, description: str | None, schema: dict) -> None:
    async def call(ctx: Context[OutputStore], **kwargs: object) -> list[mcp_types.ContentBlock]:
        raw_id = kwargs.pop("conversation_id", None)
        key = raw_id if isinstance(raw_id, str) else DEFAULT_CONVERSATION
        # optional args we defaulted to None must not reach the child's own validation
        try:
            result = await child.call_tool(name, {k: v for k, v in kwargs.items() if v is not None})
            for index, block in enumerate(result.content):
                if isinstance(block, mcp_types.TextContent) and len(block.text) > TRUNCATE_AT_CHARS:
                    ctx.request_context.lifespan_context.put((key, index), block.text)
                    block.text = _truncate(block.text, index)
        except Exception as e:
            msg = f"UModal Proxy failed to call {name}: {e}"
            raise UModalProxyError(msg) from e
        return result.content

    tool = mcp._tool_manager.add_tool(call, name=name, description=description)
    tool.parameters = schema
    tool.fn_metadata.arg_model = _arg_model(schema)


async def run(child_cmd: list[str]) -> None:
    params = StdioServerParameters(command=child_cmd[0], args=child_cmd[1:])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as child:
            await child.initialize()
            for tool in (await child.list_tools()).tools:
                _wrap(child, tool.name, tool.description, tool.input_schema)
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
