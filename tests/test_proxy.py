"""Proxy tests: schemas must match the child's 1:1, minus the truncation tools."""

import asyncio
import json
import sys
from typing import Final
lazy from collections.abc import Sequence

from mcp import types as mcp_types
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from umodal.proxy import TRUNCATION_TOOLS

PROXY_ARGS: Final[Sequence[str]] = [sys.executable, "-c", "from umodal.proxy import main; main()", "--"]
CHILD: Final[Sequence[str]] = [sys.executable, "-c", "from umodal.server import main; main()"]

FAKE_CHILD: Final[str] = """
from typing import Annotated

import pydantic
from mcp.server import MCPServer

mcp = MCPServer("fake-child")


@mcp.tool()
async def echo(
    text: str,
    greeting: Annotated[str, pydantic.Field(description="Greeting")] = "hello",
) -> str:
    return f"{greeting}: {text}"


mcp.run()
"""


def _text(block: mcp_types.ContentBlock) -> str:
    assert isinstance(block, mcp_types.TextContent)
    return block.text


async def _schemas(cmd: Sequence[str]) -> dict[str, str]:
    params = StdioServerParameters(command=cmd[0], args=cmd[1:])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return {t.name: json.dumps(t.input_schema, sort_keys=True) for t in (await session.list_tools()).tools}


def test_schema_parity() -> None:
    async def run() -> None:
        direct = await _schemas(CHILD)
        proxied = await _schemas([*PROXY_ARGS, *CHILD])
        assert set(proxied) - set(direct) == set(TRUNCATION_TOOLS)
        assert {k: v for k, v in proxied.items() if k not in TRUNCATION_TOOLS} == direct

    asyncio.run(run())


def test_proxy_truncates_and_regex_searches_cached_text() -> None:
    async def run() -> None:
        params = StdioServerParameters(command=PROXY_ARGS[0], args=[*PROXY_ARGS[1:], sys.executable, "-c", FAKE_CHILD])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                # Omitted optional must reach the child as omitted, so its default applies.
                defaulted = await session.call_tool("echo", {"text": "hi"})
                assert _text(defaulted.content[0]) == "hello: hi"

                payload = "HEAD-" + "x" * 7_000 + "NEEDLE-42" + "y" * 7_000 + "-TAIL"
                shown = _text((await session.call_tool("echo", {"text": payload})).content[0])
                assert "HEAD-" in shown
                assert "-TAIL" in shown
                assert "NEEDLE-42" not in shown
                assert "elided from block 0" in shown

                matches = await session.call_tool("truncated_regex", {"pattern": "NEEDLE-42"})
                assert [_text(c) for c in matches.content] == ["NEEDLE-42"]

                needle_at = len("hello: ") + payload.index("NEEDLE-42")
                sliced = await session.call_tool(
                    "truncated_range", {"start": needle_at, "end": needle_at + len("NEEDLE-42")}
                )
                assert _text(sliced.content[0]) == "NEEDLE-42"

    asyncio.run(run())
