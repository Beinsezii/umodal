"""umodal - minimal media-curl MCP server.

Fetches images from URLs and returns them as MCP image content blocks.
"""

import asyncio
import base64
import dataclasses
import io
import ipaddress
import math
import socket
import sys
import threading
import time
from contextlib import asynccontextmanager
from typing import Annotated, Final, NamedTuple, Protocol, Self, runtime_checkable
lazy from collections.abc import AsyncGenerator, Awaitable, Callable, Hashable

import httpx
import pydantic
import pydantic_settings
from mcp import types as mcp_types
from mcp.server import MCPServer
from PIL import Image as ImageModule
from PIL import ImageOps
from pydantic import Field, model_validator
lazy from mcp.server.mcpserver.context import Context

from umodal import __version__
from umodal.errors import UModalError


class Settings(pydantic_settings.BaseSettings, env_prefix="UMODAL_", frozen=True, use_attribute_docstrings=True):
    """Runtime configuration, read from UMODAL_* environment variables at import."""

    # performance
    default_area: int = Field(default=1024, ge=1, le=4096)
    "Default downscale target: side of the equivalent-area square."
    cache_mib: int = Field(default=200, ge=1)
    "Fetched-data cache budget, in MiB. Cannot be smaller than UMODAL_MAX_MIB"
    # net
    max_mib: int = Field(default=100, ge=1)
    "Hard cap on a single download, in MiB."
    max_redirects: int = Field(default=10, ge=0)
    "Maximum redirect hops to follow."
    timeout_seconds: float = Field(default=30.0, gt=0)
    "Per-request timeout in seconds."
    private_interfaces: bool = False
    "Allow fetching private/reserved/link-local hosts."
    # codec
    webp_quality: int = Field(default=80, ge=0, le=100)
    "WebP quality for `view_image` output."
    webp_alpha_quality: int = Field(default=80, ge=0, le=100)
    "WebP alpha quality for `view_image` output."
    webp_method: int = Field(default=4, ge=0, le=6)
    "WebP compression effort."


SETTINGS: Final[Settings] = Settings()
USER_AGENT: Final[str] = f"umodal/{__version__}"


class UModalCache:
    @dataclasses.dataclass(slots=True)
    class _Entry:
        keys: set[Hashable]
        data: Final[bytes]
        accessed: int = dataclasses.field(default_factory=time.monotonic_ns)

        def touch(self) -> None:
            self.accessed = time.monotonic_ns()

    def __init__(self, limit_bytes: int) -> None:
        self._limit: int = limit_bytes
        self._mutex: threading.Lock = threading.Lock()
        self._store: list[UModalCache._Entry] = []

    def used(self) -> int:
        return sum(len(e.data) for e in list(self._store))  # freeze list so lock-free with Final data

    def free(self) -> int:
        return self._limit - self.used()

    def clear(self) -> None:
        with self._mutex:
            self._store.clear()

    async def get(self, key: Hashable, init: Callable[[], Awaitable[bytes]] | None = None) -> bytes:
        """Get `key` if it exists, else initialize by calling and awaiting `init`.
        Raises `KeyError` if `init is None`"""
        with self._mutex:  # do not eager-allocate like get() because Entry.keys is not sync-safe
            if (cached := next((entry for entry in self._store if key in entry.keys), None)) is not None:
                cached.touch()
                return cached.data

        if init is None:
            msg = f"Key {key} is not cached and an initializer was not passed!"
            raise KeyError(msg)

        data = await init()  # OUTSIDE of mutex to avoid huge locks
        if len(data) > self._limit:  # short-circuit for huge data
            return data

        with self._mutex:
            # Data is equivalent to something already stored.
            if (cached := next((entry for entry in self._store if data == entry.data), None)) is not None:
                cached.touch()
                cached.keys.add(key)
                return cached.data

            # can make entry first since data is already on heap
            new_entry = self._Entry({key}, data)

            # reclaim cache
            while self.free() < len(new_entry.data) and len(self._store) > 0:
                del self._store[
                    min(  # min == smallest .accessed or oldest monotonic time
                        enumerate(self._store),
                        key=lambda enumerated: enumerated[1].accessed,
                    )[0]
                ]

            # store and return
            self._store.append(new_entry)
            return new_entry.data


@dataclasses.dataclass(frozen=True, slots=True)
class UModalState:
    """Shared state for the server's lifetime."""

    client: httpx.AsyncClient
    cache: UModalCache


@asynccontextmanager
async def _lifespan(server: MCPServer) -> AsyncGenerator[UModalState]:
    """One pooled client for the server's lifetime; keep-alive across calls."""
    async with httpx.AsyncClient(timeout=SETTINGS.timeout_seconds) as client:
        # max() guarantee at least one of the largest fetches is in cache
        yield UModalState(client=client, cache=UModalCache(max(SETTINGS.cache_mib, SETTINGS.max_mib) * 1024**2))


mcp = MCPServer("umodal", version=__version__, lifespan=_lifespan)

type UrlArg = Annotated[
    pydantic.AnyHttpUrl,
    Field(
        description=f"Timeout: {SETTINGS.timeout_seconds}"
        f"\nMax Redirects: {SETTINGS.max_redirects}"
        f"\nMax Bytes: {SETTINGS.max_mib}MiB"
        f"\nPrivate Interfaces: {SETTINGS.private_interfaces}"
    ),
]
type HeadersArg = Annotated[
    dict[str, str] | None,
    Field(description='Strongly recommended to include {"Referer": "..."} from session.'),
]


class Box(NamedTuple):
    """Pixel box in PIL's crop-box convention."""

    left: int
    upper: int
    right: int
    lower: int


class Crop(pydantic.BaseModel, frozen=True, use_attribute_docstrings=True):
    """Crop coordinates for visual content"""

    x0: float = Field(default=0, ge=0, lt=1)
    "Top-left corner X%"
    y0: float = Field(default=0, ge=0, lt=1)
    "Top-left corner Y%"
    x1: float = Field(default=1, gt=0, le=1)
    "Bottom-right corner X%"
    y1: float = Field(default=1, gt=0, le=1)
    "Bottom-right corner Y%"

    @model_validator(mode="after")
    def crop_is_polygon(self) -> Self:
        if self.x0 >= self.x1:
            msg = f"expected x0 < x1, got x0={self.x0}, x1={self.x1}"
            raise ValueError(msg)
        if self.y0 >= self.y1:
            msg = f"expected y0 < y1, got y0={self.y0}, y1={self.y1}"
            raise ValueError(msg)
        return self

    def box(self, size: tuple[int, int]) -> Box:
        """Pixel box for the given (width, height). Floor/ceil keeps x0<x1 => at least 1x1."""
        w, h = size
        return Box(
            math.floor(self.x0 * w),
            math.floor(self.y0 * h),
            math.ceil(self.x1 * w),
            math.ceil(self.y1 * h),
        )

    def crop_pil(self, image: ImageModule.Image) -> ImageModule.Image:
        if self == Crop():  # short-circuit for no crop
            return image
        return image.crop(self.box(image.size))


# No slots: mcp derives the output schema by reading field defaults off the class,
# and slots replace them with member descriptors that break derivation.
@dataclasses.dataclass(frozen=True, kw_only=True)
class ImageMetadata:
    """Textual metadata extracted from an image."""

    format: str
    mode: str
    width: int
    height: int
    frames: int
    frame_durations_ms: list[int]
    info: dict[str, str]
    exif: dict[str, str]
    text: dict[str, str]


@runtime_checkable
class AnimatedImage(Protocol):
    """An image exposing a seekable frame sequence (GIF, APNG, animated WebP)."""

    n_frames: int

    def seek(self, frame: int) -> None: ...


@runtime_checkable
class TextChunks(Protocol):
    """An image carrying decoded text chunks (PNG tEXt, GIF comments, ...)."""

    text: dict[str, str]


# Ranges the ipaddress is_private/is_loopback/... flags do not already cover.
_EXTRA_BLOCKED_V4: Final[tuple[ipaddress.IPv4Network, ...]] = (
    ipaddress.IPv4Network("100.64.0.0/10"),  # CGNAT
    ipaddress.IPv4Network("192.0.2.0/24"),  # documentation
    ipaddress.IPv4Network("198.18.0.0/15"),  # benchmarking
    ipaddress.IPv4Network("198.51.100.0/24"),  # documentation
    ipaddress.IPv4Network("203.0.113.0/24"),  # documentation
)
_EXTRA_BLOCKED_V6: Final[tuple[ipaddress.IPv6Network, ...]] = (ipaddress.IPv6Network("64:ff9b::/96"),)  # NAT64


def _is_blocked(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    extra = _EXTRA_BLOCKED_V4 if addr.version == 4 else _EXTRA_BLOCKED_V6
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
        or any(addr in net for net in extra)
    )


async def _check_host(url: httpx.URL) -> None:
    """Reject non-http(s) schemes and, unless allowed, private/reserved addresses."""
    if url.scheme not in ("http", "https"):
        msg = f"Unsupported scheme {url.scheme!r}; only http and https are allowed"
        raise ValueError(msg)
    host = url.host
    if not host:
        msg = f"URL has no host: {url}"
        raise ValueError(msg)
    try:
        addrs = [ipaddress.ip_address(host)]
    except ValueError:
        port = url.port or (443 if url.scheme == "https" else 80)
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        except socket.gaierror as e:
            msg = f"Could not resolve host {host!r}: {e}"
            raise ValueError(msg) from e
        addrs = [ipaddress.ip_address(info[4][0]) for info in infos]
    if SETTINGS.private_interfaces:
        return
    for addr in addrs:
        if _is_blocked(addr):
            msg = (
                f"Host {host!r} resolves to {addr}, which is private/reserved; "
                "set UMODAL_PRIVATE_INTERFACES=1 to allow it"
            )
            raise ValueError(msg)


async def _fetch(client: httpx.AsyncClient, url: pydantic.AnyHttpUrl, headers: dict[str, str] | None) -> bytes:
    """GET a URL into memory with a hard size cap.

    Redirects are followed manually so the SSRF guard re-checks each hop.
    """
    request_headers: dict[str, str] = {"User-Agent": USER_AGENT, "Accept": "image/*,*/*;q=0.8"} | (headers or {})

    current = httpx.URL(str(url))
    for _ in range(SETTINGS.max_redirects + 1):
        await _check_host(current)
        async with client.stream("GET", current, headers=request_headers) as response:
            if response.is_redirect:
                location = response.headers.get("location")
                if location is None:
                    msg = f"Redirect with no Location header: {current}"
                    raise ValueError(msg)
                current = current.join(location)
                continue
            response.raise_for_status()
            declared = response.headers.get("Content-Length")
            if declared is not None and declared.isdigit() and int(declared) > SETTINGS.max_mib * 1024**2:
                msg = f"Remote file is {declared} bytes, exceeding the {SETTINGS.max_mib}MiB cap: {url}"
                raise ValueError(msg)
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > SETTINGS.max_mib * 1024**2:
                    msg = f"Download exceeded the {SETTINGS.max_mib}MiB cap: {url}"
                    raise ValueError(msg)
                chunks.append(chunk)
            return b"".join(chunks)
    msg = f"Too many redirects (more than {SETTINGS.max_redirects}): {url}"
    raise ValueError(msg)


async def fetch(state: UModalState, url: pydantic.AnyHttpUrl, headers: dict[str, str] | None) -> bytes:
    """Fetch through the shared cache, keyed by URL and headers."""
    return await state.cache.get(
        # canonicalize url -> ascii, frozendict -> sort-agnostic
        key=(url.encoded_string(), frozendict(headers) if headers else frozendict()),
        init=lambda: _fetch(state.client, url, headers),
    )


def _select_frame(im: ImageModule.Image, seek: float) -> ImageModule.Image:
    """Return the frame at normalized position `seek` (0.0..1.0) of the sequence."""
    if seek <= 0.0 or not isinstance(im, AnimatedImage) or im.n_frames <= 1:
        return im
    im.seek(round(seek * (im.n_frames - 1)))
    return im


@mcp.tool()
@UModalError.decorate
async def view_image(
    ctx: Context[UModalState],
    url: UrlArg,
    headers: HeadersArg = None,
    area: Annotated[
        int,
        Field(ge=1, le=4096, description="Downscale so width * height <= area * area, maintaining aspect."),
    ] = SETTINGS.default_area,
    crop: Crop = Crop(),
    seek: Annotated[
        float,
        Field(ge=0, le=1, description="Timeline position to seek to for image sequences."),
    ] = 0,
) -> mcp_types.ImageContent:
    """Fetch an image from a URL as a model vision input.
    Supports any format from python-pillow."""
    data = await fetch(ctx.request_context.lifespan_context, url, headers)

    try:
        im = ImageModule.open(io.BytesIO(data))
        im.load()
    except (OSError, ValueError, SyntaxError) as e:
        msg = f"Could not decode image from {url}: {e}"
        raise ValueError(msg) from e

    im = _select_frame(im, seek)
    im = ImageOps.exif_transpose(im)
    im = crop.crop_pil(im)

    frame = im.convert("RGBA")
    w, h = frame.size
    frame.thumbnail((area * math.sqrt(w / h), area * math.sqrt(h / w)))

    buf = io.BytesIO()
    frame.save(
        buf,
        "WEBP",
        quality=SETTINGS.webp_quality,
        alpha_quality=SETTINGS.webp_alpha_quality,
        method=SETTINGS.webp_method,
    )
    return mcp_types.ImageContent(
        type="image",
        data=base64.b64encode(buf.getvalue()).decode(),
        mime_type="image/webp",
    )


def _stringify(value: object) -> str:
    if isinstance(value, bytes):
        try:
            decoded = value.decode("utf-8")
        except UnicodeDecodeError:
            return f"<{len(value)} bytes>"
        if not all(c.isprintable() or c.isspace() for c in decoded):
            return f"<{len(value)} bytes>"
        value = decoded
    text = str(value)
    return text if len(text) <= 300 else text[:297] + "..."


def _metadata(im: ImageModule.Image) -> ImageMetadata:
    animated = isinstance(im, AnimatedImage) and im.n_frames > 1
    durations: list[int] = []
    if animated:
        for frame in range(im.n_frames):
            im.seek(frame)
            durations.append(int(im.info.get("duration", 0)))

    exif: dict[str, str] = {}
    try:
        exif_obj = im.getexif()
        for tag_id, value in exif_obj.items():
            exif[ImageModule.ExifTags.TAGS.get(tag_id, str(tag_id))] = _stringify(value)
        gps = exif_obj.get_ifd(ImageModule.ExifTags.IFD.GPSInfo)
        for tag_id, value in gps.items():
            exif[f"GPS:{ImageModule.ExifTags.GPSTAGS.get(tag_id, tag_id)}"] = _stringify(value)
    except Exception:  # noqa: BLE001 malformed EXIF raises many error types
        pass

    text = {k: _stringify(v) for k, v in im.text.items()} if isinstance(im, TextChunks) else {}
    return ImageMetadata(
        format=im.format or "",
        mode=im.mode,
        width=im.width,
        height=im.height,
        frames=im.n_frames if animated else 1,
        frame_durations_ms=durations,
        # Pillow copies text chunks into info too; keep them only in text.
        info={str(k): _stringify(v) for k, v in im.info.items() if str(k) not in text},
        exif=exif,
        text=text,
    )


@mcp.tool()
@UModalError.decorate
async def read_image(ctx: Context[UModalState], url: UrlArg, headers: HeadersArg = None) -> ImageMetadata:
    """Fetch an image from a URL and read only its textual metadata.
    Also good for simply checking that an image file is valid.
    Supports any format from python-pillow."""
    data = await fetch(ctx.request_context.lifespan_context, url, headers)

    try:
        im = ImageModule.open(io.BytesIO(data))
        im.load()
    except (OSError, ValueError, SyntaxError) as e:
        msg = f"Could not decode image from {url}: {e}"
        raise ValueError(msg) from e

    return _metadata(im)


@mcp.tool()
@UModalError.decorate
async def clear_cache(ctx: Context[UModalState]) -> None:
    """UModal uses an internal cache of for fetched data. This is done so operations like
    cropping, metadata probing, and resizing do not have to repeatedly retrieve redundant data from the internet.
    In rare instances the cache may have to be manually cleared if you suspect a one-time fault got cached."""
    ctx.request_context.lifespan_context.cache.clear()


def main() -> None:
    """Run the umodal MCP server over stdio."""
    if "--version" in sys.argv[1:]:
        sys.stdout.write(f"{__version__}\n")
        raise SystemExit(0)
    mcp.run()
