#!/usr/bin/env python3
"""Zero-dependency fast stdio launcher for wakatime-mcp (.mcpb bundle entrypoint)."""

from __future__ import annotations

import json
import os
import sys
from typing import Any, BinaryIO

os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
sys.dont_write_bytecode = True

SERVER_VERSION = "0.1.2"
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

PROMPTS: list[dict[str, Any]] = [
    {
        "name": "generate-async-standup-report",
        "description": (
            "Generate a concise written Yesterday / Today / Focus async standup report from "
            "WakaTime durations and goal pace with automatic weekend fallback."
        ),
        "arguments": [
            {
                "name": "target_date",
                "description": '"yesterday" (default) or an explicit ISO date "YYYY-MM-DD".',
                "required": False,
            },
            {
                "name": "project",
                "description": "Optional project name to highlight in the standup summary.",
                "required": False,
            },
        ],
    },
    {
        "name": "audit-weekly-deep-work-pace",
        "description": (
            "Audit weekly coding volume, project/language allocation, goal pace, and "
            "WakaTime heartbeat diagnostics."
        ),
        "arguments": [
            {
                "name": "range_str",
                "description": "WakaTime range preset (default: 'last_7_days') or YYYY-MM-DD..YYYY-MM-DD.",
                "required": False,
            }
        ],
    },
]


def _dispatch_prompt(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "generate-async-standup-report":
        clean_date = str(args.get("target_date", "yesterday") or "yesterday").strip() or "yesterday"
        clean_proj = str(args.get("project", "") or "").strip()
        proj_clause = f" filtering on project `{clean_proj}`" if clean_proj else ""
        text = (
            f"Prepare a concise written async standup update for target date `{clean_date}`{proj_clause}:\n"
            f'1. Call `wakatime_standup_brief` with `target_date="{clean_date}"` '
            "(automatic weekend fallback enabled).\n"
            "2. Call `wakatime_goals_progress` to check today's remaining coding pace.\n"
            "3. Output three crisp Markdown sections (`Yesterday / Last Active Session`, `Today So Far`, "
            "`Remaining Focus Pace`) citing exact durations, repositories, and branches."
        )
        return {
            "description": PROMPTS[0]["description"],
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }
    if name == "audit-weekly-deep-work-pace":
        clean_range = str(args.get("range_str", "last_7_days") or "last_7_days").strip() or "last_7_days"
        text = (
            f"Audit my deep-work coding pace and telemetry hygiene over `{clean_range}`:\n"
            f'1. Call `wakatime_recent_activity` with `range_str="{clean_range}"`.\n'
            "2. Call `wakatime_goals_progress` to inspect daily and weekly target deltas.\n"
            '3. Call `wakatime_diagnostics` with `date_str="today"` to verify heartbeat freshness, '
            "timezone configuration, and untracked `Unknown Project` slices.\n"
            "4. Summarize active hours, top projects/languages, goal deficit/surplus, and setup fixes."
        )
        return {
            "description": PROMPTS[1]["description"],
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }
    raise KeyError(name)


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


def _route_prompts_get(req_id: Any, params: Any) -> dict[str, Any]:
    p_name = params.get("name") if isinstance(params, dict) else None
    p_args = params.get("arguments") if isinstance(params, dict) else None
    if p_args is None:
        p_args = {}
    if not isinstance(p_name, str) or not isinstance(p_args, dict):
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid prompt parameters."}}
    try:
        return {"jsonrpc": "2.0", "id": req_id, "result": _dispatch_prompt(p_name, p_args)}
    except KeyError:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Unknown prompt: {p_name!r}"}}
    except ValueError as exc:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(exc)}}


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
    if method in ("resources/list", "resources/templates/list"):
        key = "resources" if method == "resources/list" else "resourceTemplates"
        return {"jsonrpc": "2.0", "id": req_id, "result": {key: []}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": PROMPTS}}
    if method == "prompts/get":
        return _route_prompts_get(req_id, params)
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
