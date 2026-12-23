"""Regression tests for the umodal server: SSRF guard, fetch caps, tools, cache."""

import asyncio
import base64
import io
from typing import Any, Final

import httpx
import pydantic
import pytest
from mcp.server.context import ServerRequestContext
from mcp.server.mcpserver.context import Context
from PIL import Image, PngImagePlugin
lazy from mcp import types as mcp_types

import umodal.server as server
from umodal.server import UModalCache, UModalState

URL: Final[pydantic.AnyHttpUrl] = pydantic.AnyHttpUrl("https://example.com/image.png")


def _state() -> UModalState:
    return UModalState(client=httpx.AsyncClient(), cache=UModalCache(1024))


def _ctx(state: UModalState) -> Context[UModalState]:
    # ServerRequestContext has no constructor; tools only touch lifespan_context.
    request_context: ServerRequestContext[UModalState, Any] = object.__new__(ServerRequestContext)
    request_context.lifespan_context = state
    return Context(request_context=request_context)


def _png(size: tuple[int, int], color: tuple[int, int, int], text: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    pnginfo = None
    if text:
        pnginfo = PngImagePlugin.PngInfo()
        for key, value in text.items():
            pnginfo.add_text(key, value)
    Image.new("RGB", size, color).save(buf, format="PNG", pnginfo=pnginfo)
    return buf.getvalue()


def _stub_fetch(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    async def fake_fetch(state: UModalState, url: pydantic.AnyHttpUrl, headers: dict[str, str] | None) -> bytes:
        return data

    monkeypatch.setattr(server, "fetch", fake_fetch)


def _decode_image(content: mcp_types.ImageContent) -> Image.Image:
    im = Image.open(io.BytesIO(base64.b64decode(content.data)))
    im.load()
    return im


async def _allow_all(url: httpx.URL) -> None:
    return None


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/image.png",
        "http://10.0.0.1/",
        "http://169.254.1.1/",
        "http://100.64.0.1/",
        "http://192.0.2.1/",
        "http://[::1]/",
        "http://[fe80::1]/",
        "http://[::ffff:127.0.0.1]/",
    ],
)
def test_check_host_blocks_private_and_reserved(url: str) -> None:
    async def run() -> None:
        with pytest.raises(ValueError, match="private/reserved"):
            await server._check_host(httpx.URL(url))

    asyncio.run(run())


def test_check_host_allows_public_and_rejects_bad_scheme() -> None:
    async def run() -> None:
        await server._check_host(httpx.URL("http://93.184.216.34/image.png"))
        with pytest.raises(ValueError, match="Unsupported scheme"):
            await server._check_host(httpx.URL("ftp://93.184.216.34/image.png"))

    asyncio.run(run())


def test_fetch_rechecks_redirect_hops(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "SETTINGS", server.Settings(private_interfaces=False))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "93.184.216.34":
            return httpx.Response(302, headers={"location": "http://127.0.0.1/private.png"})
        return httpx.Response(200, content=b"unreachable")

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="private/reserved"):
                await server._fetch(client, pydantic.AnyHttpUrl("http://93.184.216.34/image.png"), None)

    asyncio.run(run())


def test_fetch_enforces_streamed_size_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "SETTINGS", server.Settings(max_mib=1))
    monkeypatch.setattr(server, "_check_host", _allow_all)

    def handler(request: httpx.Request) -> httpx.Response:
        # Streamed without a Content-Length header, so only the running cap can catch it.
        return httpx.Response(200, stream=httpx.ByteStream(b"x" * (1024 * 1024 + 1)))

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="Download exceeded"):
                await server._fetch(client, pydantic.AnyHttpUrl("http://93.184.216.34/image.png"), None)

    asyncio.run(run())


def test_view_image_downscales_without_upscaling(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        _stub_fetch(monkeypatch, _png((200, 100), (255, 0, 0)))
        big = await server.view_image(_ctx(_state()), URL, None, area=10)
        decoded = _decode_image(big)
        assert big.mime_type == "image/webp"
        assert decoded.width * decoded.height <= 10 * 10
        assert abs(decoded.width / decoded.height - 2.0) < 0.2

        _stub_fetch(monkeypatch, _png((4, 2), (0, 255, 0)))
        small = await server.view_image(_ctx(_state()), URL)
        decoded_small = _decode_image(small)
        assert (decoded_small.width, decoded_small.height) == (4, 2)

    asyncio.run(run())


def test_read_image_separates_text_chunks_from_info(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        _stub_fetch(monkeypatch, _png((8, 8), (0, 0, 255), text={"Title": "hello", "Author": "me"}))
        meta = await server.read_image(_ctx(_state()), URL)
        # Pillow copies tEXt chunks into info too; they belong only in text.
        assert meta.text == {"Title": "hello", "Author": "me"}
        assert "Title" not in meta.info
        assert "Author" not in meta.info

    asyncio.run(run())


def test_cache_dedupes_identical_bytes_under_new_key() -> None:
    async def run() -> None:
        cache = UModalCache(limit_bytes=1024)
        calls = 0

        async def init() -> bytes:
            nonlocal calls
            calls += 1
            return b"same-bytes"

        assert await cache.get("first", init) == b"same-bytes"
        assert await cache.get("second", init) == b"same-bytes"
        # One stored entry, both keys resolve without an initializer.
        assert cache.used() == len(b"same-bytes")
        assert await cache.get("first") == b"same-bytes"
        assert await cache.get("second") == b"same-bytes"
        assert calls == 2

    asyncio.run(run())
