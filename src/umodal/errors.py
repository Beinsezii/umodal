"""Shared tool-error type and boundary decorator for the umodal servers."""

import functools
lazy from collections.abc import Awaitable, Callable

from mcp.server.mcpserver.exceptions import ToolError


class UModalError(ToolError):
    """Tool failure whose message reaches the model instead of being dropped."""

    @classmethod
    def from_exception(cls, e: Exception) -> UModalError:
        return cls(f"{type(e).__name__}: {e}")

    @classmethod
    def decorate[**P, R](cls, fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        """Wrap an async tool so non-ToolError crashes keep their message."""

        @functools.wraps(fn)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            try:
                return await fn(*args, **kwargs)
            except ToolError:
                raise
            except Exception as e:
                raise cls.from_exception(e) from e

        return wrapper
