"""umodal - minimal media-curl MCP server.

Fetches images from URLs and returns them as MCP image content blocks.
"""

import base64
import io
import ipaddress
import os
import socket
from typing import Annotated, Final, Protocol, runtime_checkable

import httpx
import pydantic
from mcp import types as mcp_types
from mcp.server import MCPServer
from PIL import Image as ImageModule
from PIL import ImageOps
from pydantic import Field

# Human-tunable knobs.
UMODAL_DEFAULT_MAX_DIM: Final[int] = int(os.environ.get("UMODAL_MAX_DIM", "1024"))
# 8192 * 8192 rgb 50% compress
UMODAL_MAX_BYTES: Final[int] = int(os.environ.get("UMODAL_MAX_DOWNLOAD_BYTES", str(3 * 8192 * 8192 // 2)))
UMODAL_MAX_REDIRECTS: Final[int] = int(os.environ.get("UMODAL_MAX_REDIRECTS", "10"))
UMODAL_TIMEOUT_SECONDS: Final[float] = float(os.environ.get("UMODAL_FETCH_TIMEOUT_SECONDS", "30"))
UMODAL_USER_AGENT: Final[str] = "umodal/0.1"
UMODAL_WEBP_ALPHA_QUALITY: Final[int] = int(os.environ.get("UMODAL_WEBP_ALPHA_QUALITY", "80"))
UMODAL_WEBP_METHOD: Final[int] = int(os.environ.get("UMODAL_WEBP_METHOD", "4"))
UMODAL_WEBP_QUALITY: Final[int] = int(os.environ.get("UMODAL_WEBP_QUALITY", "80"))
UMODAL_ALLOW_PRIVATE: Final[bool] = os.environ.get("UMODAL_ALLOW_PRIVATE", "").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

mcp = MCPServer("umodal")


@runtime_checkable
class AnimatedImage(Protocol):
    """An image exposing a seekable frame sequence (GIF, APNG, animated WebP)."""

    n_frames: int

    def seek(self, frame: int) -> None: ...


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


def _check_host(url: httpx.URL) -> None:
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
            infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        except socket.gaierror as e:
            msg = f"Could not resolve host {host!r}: {e}"
            raise ValueError(msg) from e
        addrs = [ipaddress.ip_address(info[4][0]) for info in infos]
    if UMODAL_ALLOW_PRIVATE:
        return
    for addr in addrs:
        if _is_blocked(addr):
            msg = f"Host {host!r} resolves to {addr}, which is private/reserved; set UMODAL_ALLOW_PRIVATE=1 to allow it"
            raise ValueError(msg)


def _fetch(url: pydantic.AnyHttpUrl, referer: str | None, headers: dict[str, str] | None) -> bytes:
    """GET a URL into memory with a hard size cap.

    Redirects are followed manually so the SSRF guard re-checks each hop.
    """
    request_headers: dict[str, str] = {"User-Agent": UMODAL_USER_AGENT, "Accept": "image/*,*/*;q=0.8"}
    if referer:
        request_headers["Referer"] = referer
    if headers:
        request_headers.update(headers)

    current = httpx.URL(str(url))
    with httpx.Client(follow_redirects=False, timeout=UMODAL_TIMEOUT_SECONDS) as client:
        for _ in range(UMODAL_MAX_REDIRECTS + 1):
            _check_host(current)
            with client.stream("GET", current, headers=request_headers) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if location is None:
                        msg = f"Redirect with no Location header: {current}"
                        raise ValueError(msg)
                    current = current.join(location)
                    continue
                response.raise_for_status()
                declared = response.headers.get("Content-Length")
                if declared is not None and declared.isdigit() and int(declared) > UMODAL_MAX_BYTES:
                    msg = f"Remote file is {declared} bytes, exceeding the {UMODAL_MAX_BYTES} byte cap: {url}"
                    raise ValueError(msg)
                chunks: list[bytes] = []
                size = 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > UMODAL_MAX_BYTES:
                        msg = f"Download exceeded the {UMODAL_MAX_BYTES} byte cap: {url}"
                        raise ValueError(msg)
                    chunks.append(chunk)
                return b"".join(chunks)
    msg = f"Too many redirects (more than {UMODAL_MAX_REDIRECTS}): {url}"
    raise ValueError(msg)


def _select_frame(im: ImageModule.Image, seek: float) -> ImageModule.Image:
    """Return the frame at normalized position `seek` (0.0..1.0) of the sequence."""
    if seek <= 0.0 or not isinstance(im, AnimatedImage) or im.n_frames <= 1:
        return im
    im.seek(round(seek * (im.n_frames - 1)))
    return im


@mcp.tool()
async def view_image(
    url: Annotated[
        pydantic.AnyHttpUrl,
        Field(description="HTTP(S) URL of the image."),
    ],
    referer: Annotated[
        str | None,
        Field(description="Referer header for hosts that gate on it."),
    ] = None,
    headers: Annotated[
        dict[str, str] | None,
        Field(description="Extra request headers, e.g. {'Authorization': '...'} for private hosts."),
    ] = None,
    max_dim: Annotated[
        int,
        Field(
            default=UMODAL_DEFAULT_MAX_DIM,
            ge=1,
            le=4096,
            description="Downscale so the longest side is at most this many pixels. Never upscales.",
        ),
    ] = UMODAL_DEFAULT_MAX_DIM,
    seek: Annotated[
        float,
        Field(
            default=0.0,
            ge=0.0,
            le=1.0,
            description=(
                "Normalized position 0.0..1.0 into an animated image's frames; "
                "0.0 is the first frame. Ignored for stills."
            ),
        ),
    ] = 0.0,
) -> mcp_types.ImageContent:
    """Fetch an image from a URL and return it as an MCP image content block.

    Stills and animated images (GIF, APNG, animated WebP) are supported; an
    animated image is reduced to the frame chosen by `seek`. Output is
    downscaled to `max_dim` and re-encoded as lossy WebP.

    Only http(s) URLs are fetched; private addresses are rejected unless
    UMODAL_ALLOW_PRIVATE=1 is set.
    """
    data = _fetch(url, referer, headers)

    try:
        im = ImageModule.open(io.BytesIO(data))
        im.load()
    except (OSError, ValueError, SyntaxError) as e:
        msg = f"Could not decode image from {url}: {e}"
        raise ValueError(msg) from e

    im = _select_frame(im, seek)
    im = ImageOps.exif_transpose(im)

    frame = im.convert("RGBA")
    frame.thumbnail((max_dim, max_dim), ImageModule.Resampling.BICUBIC)

    buf = io.BytesIO()
    frame.save(
        buf,
        "WEBP",
        quality=UMODAL_WEBP_QUALITY,
        alpha_quality=UMODAL_WEBP_ALPHA_QUALITY,
        method=UMODAL_WEBP_METHOD,
    )
    return mcp_types.ImageContent(
        type="image",
        data=base64.b64encode(buf.getvalue()).decode(),
        mime_type="image/webp",
    )


def main() -> None:
    """Run the umodal MCP server over stdio."""
    mcp.run()
