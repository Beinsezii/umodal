#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.15"
# dependencies = ["umodal"]
#
# [tool.uv.sources]
# umodal = { path = "..", editable = true }
# ///
"""Print configuration tables generated from the Settings classes."""

lazy from pydantic_settings import BaseSettings

from umodal import proxy, server


def render(settings_cls: type[BaseSettings]) -> str:
    prefix = settings_cls.model_config.get("env_prefix", "")
    lines = ["| Variable | Description | Default | Bounds |", "| --- | --- | --- | --- |"]
    for name, prop in settings_cls.model_json_schema()["properties"].items():
        bounds = []
        if "minimum" in prop:
            bounds.append(f">= {prop['minimum']}")
        if "maximum" in prop:
            bounds.append(f"<= {prop['maximum']}")
        if "exclusiveMinimum" in prop:
            bounds.append(f"> {prop['exclusiveMinimum']}")
        if "exclusiveMaximum" in prop:
            bounds.append(f"< {prop['exclusiveMaximum']}")
        lines.append(
            f"| `{prefix}{name.upper()}` | {prop.get('description', '')} "
            f"| `{prop.get('default', '')}` | {', '.join(bounds)} |"
        )
    return "\n".join(lines)


def main() -> None:
    print("`umodal` Environment Variables\n---\n")
    print(render(server.Settings))
    print()
    print("`umodal-proxy` Environment Variables\n---\n")
    print(render(proxy.Settings))


if __name__ == "__main__":
    main()
