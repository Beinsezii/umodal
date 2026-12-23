`umodal` Environment Variables
---

| Variable | Description | Default | Bounds |
| --- | --- | --- | --- |
| `UMODAL_DEFAULT_AREA` | Default downscale target: side of the equivalent-area square. | `1024` | >= 1, <= 4096 |
| `UMODAL_CACHE_MIB` | Fetched-data cache budget, in MiB. Cannot be smaller than UMODAL_MAX_MIB | `200` | >= 1 |
| `UMODAL_MAX_MIB` | Hard cap on a single download, in MiB. | `100` | >= 1 |
| `UMODAL_MAX_REDIRECTS` | Maximum redirect hops to follow. | `10` | >= 0 |
| `UMODAL_TIMEOUT_SECONDS` | Per-request timeout in seconds. | `30.0` | > 0 |
| `UMODAL_PRIVATE_INTERFACES` | Allow fetching private/reserved/link-local hosts. | `False` |  |
| `UMODAL_WEBP_QUALITY` | WebP quality for `view_image` output. | `80` | >= 0, <= 100 |
| `UMODAL_WEBP_ALPHA_QUALITY` | WebP alpha quality for `view_image` output. | `80` | >= 0, <= 100 |
| `UMODAL_WEBP_METHOD` | WebP compression effort. | `4` | >= 0, <= 6 |

`umodal-proxy` Environment Variables
---

| Variable | Description | Default | Bounds |
| --- | --- | --- | --- |
| `UMODAL_PROXY_TRUNCATE_TOKENS` | Truncation threshold in tokens; estimated at 3 characters per token. | `4096` | >= 1 |
