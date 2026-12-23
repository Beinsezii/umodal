"""umodal: MCP server for fetching images, plus a truncation proxy."""

import importlib.metadata

if __package__ is None:
    msg = "umodal package is not correctly installed!"
    raise importlib.metadata.PackageNotFoundError(msg)
__version__ = importlib.metadata.version(__package__)
