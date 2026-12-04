#!/usr/bin/env python3
"""Zero-dependency fast stdio launcher for wakatime-mcp (.mcpb bundle entrypoint)."""

from __future__ import annotations

import json
import os
import sys
from typing import Any, BinaryIO

os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
sys.dont_write_bytecode = True

SERVER_VERSION = "0.1.1"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
_MAX_MESSAGE_BYTES = 4 * 1024 * 1024


def _ro_annotations(title: str) -> dict[str, Any]:
    return {
        "title": title,
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }


TOOLS: list[dict[str, Any]] = [
    {
        "name": "wakatime_recent_activity",
        "description": (
            'Answer "What have I been working on?" by aggregating WakaTime summaries across '
            "projects, languages, editors, branches, and categories."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "range_str": {
                    "type": "string",
                    "default": "last_7_days",
                    "description": (
                        "WakaTime range preset (today, yesterday, last_7_days, last_14_days, "
                        "last_30_days, this_week, last_week, this_month) or YYYY-MM-DD..YYYY-MM-DD."
                    ),
                },
                "project": {
                    "type": "string",
                    "description": "Optional project name filter.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": _ro_annotations("WakaTime Recent Coding Activity"),
    },
    {
        "name": "wakatime_standup_brief",
        "description": (
            'Answer "What should I say in standup?" with Yesterday / Today / Focus bullets '
            "and automatic weekend/off-day fallback."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_date": {
                    "type": "string",
                    "default": "yesterday",
                    "description": '"yesterday" (default) or an explicit ISO date "YYYY-MM-DD".',
                }
            },
            "additionalProperties": False,
        },
        "annotations": _ro_annotations("WakaTime Daily Standup Brief"),
    },
    {
        "name": "wakatime_goals_progress",
        "description": 'Answer "Am I on track?" by evaluating daily and weekly coding goals vs live pace.',
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": _ro_annotations("WakaTime Coding Goals Pace"),
    },
    {
        "name": "wakatime_diagnostics",
        "description": (
            'Answer "Why is WakaTime showing weird numbers?" by auditing heartbeats, timezone, '
            "machines, plugins, and unknown project slices."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "date_str": {
                    "type": "string",
                    "default": "today",
                    "description": '"today" (default), "yesterday", or an ISO date "YYYY-MM-DD".',
                }
            },
            "additionalProperties": False,
        },
        "annotations": _ro_annotations("WakaTime Setup & Heartbeat Diagnostics"),
    },
]

_lazy_delegate: Any = None


def _get_delegate() -> Any:
    global _lazy_delegate
    if _lazy_delegate is None:
        src_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")
        if src_dir not in sys.path:
            sys.path.insert(0, src_dir)
        from wakatime_mcp.server import WakaTimeStdioServer

        _lazy_delegate = WakaTimeStdioServer()
    return _lazy_delegate


def _read_frame(stream: BinaryIO) -> tuple[bytes | None, bool]:
    while True:
        first_line = stream.readline(_MAX_MESSAGE_BYTES + 1)
        if not first_line:
            return None, False
        stripped = first_line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = stream.readline(4096)
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            return (body, True) if body else (None, True)
        return stripped, False


def _write_frame(stream: BinaryIO, payload: dict[str, Any], use_cl: bool) -> None:
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if use_cl:
        stream.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii"))
        stream.write(encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def _route_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        req_ver = str(params.get("protocolVersion") or "").strip() if isinstance(params, dict) else ""
        ver = req_ver if req_ver in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": ver,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                    "prompts": {"listChanged": False},
                },
                "serverInfo": {"name": "wakatime", "version": SERVER_VERSION},
                "instructions": "Read-only personal WakaTime MCP analytics server.",
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method in ("resources/list", "resources/templates/list", "prompts/list"):
        list_keys = {
            "resources/list": "resources",
            "resources/templates/list": "resourceTemplates",
            "prompts/list": "prompts",
        }
        return {"jsonrpc": "2.0", "id": req_id, "result": {list_keys[method]: []}}
    if method == "tools/call":
        return _get_delegate().handle_message(msg)
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> int:
    in_stream = sys.stdin.buffer
    out_stream = sys.stdout.buffer
    while True:
        raw, use_cl = _read_frame(in_stream)
        if raw is None:
            break
        try:
            msg = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
            _write_frame(out_stream, err, use_cl)
            continue
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            _write_frame(
                out_stream,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
                use_cl,
            )
            continue
        if "id" not in msg:
            continue
        resp = _route_message(msg)
        if resp is not None:
            _write_frame(out_stream, resp, use_cl)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
