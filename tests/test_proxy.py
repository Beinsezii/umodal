"""Proxy tests: schemas must match the child's 1:1, minus the truncation tools."""

import asyncio
import json
import sys
from typing import Final
lazy from collections.abc import Sequence

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from umodal.proxy import TRUNCATION_TOOLS

PROXY_ARGS: Final[Sequence[str]] = [sys.executable, "-c", "from umodal.proxy import main; main()", "--"]
CHILD: Final[Sequence[str]] = [sys.executable, "-c", "from umodal.server import main; main()"]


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
