"""Read-only Model Context Protocol (MCP) server for personal WakaTime analytics."""

from __future__ import annotations

from .client import WakaTimeClient, WakaTimeError
from .config import WakaTimeConfig, WakaTimeConfigError, load_wakatime_config, redact_secrets
from .server import main, mcp

__version__ = "0.1.0"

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
]
