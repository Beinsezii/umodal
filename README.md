# UModal

Minimal MCP server for token-efficient fetching of rich content with multi-modal agents.

## Servers

- `umodal` (`uv run umodal`): fetches images from URLs and returns them as
  model vision input, with downscaling, cropping, and seeking into animated
  images. Also reads image metadata without spending vision tokens.
- `umodal-proxy` (`uv run umodal-proxy -- <child server command>`): sits in
  front of any stdio MCP server, forwards every tool call, truncates oversized
  text blocks, and keeps the full text cached so models can read slices or
  search it. Forwarded tools keep the child's schema exactly as published.

Configure both servers with environment variables; see [CONFIGURATION.md](CONFIGURATION.md).

## MCP client config

```json
{
  "mcpServers": {
    "umodal": {
      "command": "umodal"
    },
    "scrapling": {
      "command": "umodal-proxy",
      "args": ["--", "scrapling-mcp"]
    }
  }
}
```

## Tools

### umodal

| Tool | What it does |
| --- | --- |
| `view_image` | Fetch an image and show it to the model, resized to fit a target area and optionally cropped or seeked into an animation. |
| `read_image` | Check what an image is: dimensions, format, EXIF, and text chunks, without spending vision tokens. |
| `clear_cache` | Drop cached fetches, e.g. after a one-off fault. |

### umodal-proxy

| Tool | What it does |
| --- | --- |
| `truncated_range` | Read any slice of a truncated result back in full. |
| `truncated_regex` | Search a truncated result with a regex, one match per block. |

## Security

- Only `http` and `https` URLs are fetched.
- Private, reserved, and link-local hosts are blocked by default, and every
  redirect hop is re-checked against the same guard.
- Downloads have a hard size cap.
