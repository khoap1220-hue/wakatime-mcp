"""Read-only Model Context Protocol (MCP) server for personal WakaTime analytics."""

from __future__ import annotations

__version__ = "0.1.2"

from .client import WakaTimeClient, WakaTimeError  # noqa: E402
from .config import (  # noqa: E402
    WakaTimeConfig,
    WakaTimeConfigError,
    load_wakatime_config,
    redact_secrets,
)
from .server import main, mcp, run_stdio_server  # noqa: E402

__all__ = [
    "__version__",
    "WakaTimeClient",
    "WakaTimeConfig",
    "WakaTimeConfigError",
    "WakaTimeError",
    "load_wakatime_config",
    "main",
    "mcp",
    "redact_secrets",
    "run_stdio_server",
]
