"""Stdio MCP server exposing 4 personal read-only WakaTime tools (`wakatime-cli#1184`).

Supports both ``FastMCP`` (when ``mcp`` is installed) and a built-in zero-dependency
Python stdlib JSON-RPC 2.0 ``stdio`` runner so ``wakatime-mcp.mcpb`` boots in ``<50ms``
offline with ``0`` env vars or third-party packages installed.
"""

from __future__ import annotations

import io
import json
import sys
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, BinaryIO

from . import __version__
from .analytics import (
    build_diagnostics_report,
    build_goals_progress_report,
    build_recent_activity_report,
    build_standup_brief,
)
from .client import WakaTimeClient, WakaTimeError

try:
    from mcp.server.fastmcp import FastMCP  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - exercised in python -S stdlib mode
    FastMCP = None  # type: ignore[assignment,misc]

SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602

_MAX_MESSAGE_BYTES = 4 * 1024 * 1024

_client: WakaTimeClient | None = None
_client_factory: Callable[[], WakaTimeClient] = WakaTimeClient


def set_client_factory(factory: Callable[[], WakaTimeClient] | None = None) -> None:
    """Swap or reset the client factory (used by unit tests)."""
    global _client, _client_factory
    _client = None
    _client_factory = factory if factory is not None else WakaTimeClient


def _get_client() -> WakaTimeClient:
    global _client
    if _client is None:
        _client = _client_factory()
    return _client


def _run_tool(action: Callable[[WakaTimeClient], dict[str, Any]]) -> dict[str, Any]:
    try:
        return action(_get_client())
    except WakaTimeError as exc:
        return {"ok": False, "error": exc.to_dict()}
    except ValueError as exc:
        return {"ok": False, "error": {"code": "invalid_argument", "message": str(exc)}}


def wakatime_recent_activity(
    range_str: str = "last_7_days",
    project: str | None = None,
) -> dict[str, Any]:
    """Answer "What have I been working on?" by aggregating WakaTime summaries.

    Args:
        range_str: WakaTime range preset (`today`, `yesterday`, `last_7_days`,
            `last_14_days`, `last_30_days`, `this_week`, `last_week`, `this_month`)
            or `YYYY-MM-DD..YYYY-MM-DD` date span.
        project: Optional project name filter.
    """

    def _op(client: WakaTimeClient) -> dict[str, Any]:
        cleaned = (range_str or "last_7_days").strip()
        if ".." in cleaned:
            start_s, end_s = [part.strip() for part in cleaned.split("..", 1)]
            payload = client.get_summaries(start=start_s, end=end_s, project=project)
        elif cleaned.lower() == "today":
            today_iso = datetime.now(timezone.utc).date().isoformat()
            payload = client.get_summaries(start=today_iso, end=today_iso, project=project)
        elif cleaned.lower() == "yesterday":
            y_iso = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
            payload = client.get_summaries(start=y_iso, end=y_iso, project=project)
        else:
            payload = client.get_summaries(range_str=cleaned, project=project)
        return build_recent_activity_report(payload, range_label=cleaned, project_filter=project)

    return _run_tool(_op)


def wakatime_standup_brief(target_date: str = "yesterday") -> dict[str, Any]:
    """Answer "What should I say in standup?" with Yesterday / Today / Focus bullets.

    Automatically falls back to the last active coding day (up to 7 days back)
    when `yesterday` had 0 seconds logged (e.g., Monday standup after a weekend).

    Args:
        target_date: `"yesterday"` (default) or an explicit ISO date `"YYYY-MM-DD"`.
    """
    return _run_tool(lambda client: build_standup_brief(client, target_date=target_date))


def wakatime_goals_progress() -> dict[str, Any]:
    """Answer "Am I on track?" by evaluating daily and weekly coding goals vs live pace."""

    def _op(client: WakaTimeClient) -> dict[str, Any]:
        goals_payload = client.get_goals()
        status_bar_payload = client.get_status_bar_today()
        return build_goals_progress_report(goals_payload, status_bar_payload)

    return _run_tool(_op)


def wakatime_diagnostics(date_str: str = "today") -> dict[str, Any]:
    """Answer "Why is WakaTime showing weird numbers?" by auditing heartbeats, timezone, machines, and slices.

    Args:
        date_str: `"today"` (default), `"yesterday"`, or an ISO date `"YYYY-MM-DD"`.
    """

    def _op(client: WakaTimeClient) -> dict[str, Any]:
        cleaned = (date_str or "today").strip().lower()
        if cleaned == "today":
            resolved_date = datetime.now(timezone.utc).date().isoformat()
        elif cleaned == "yesterday":
            resolved_date = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
        else:
            resolved_date = cleaned[:10]

        user_payload = client.get_current_user()
        machines_payload = client.get_machine_names()
        user_agents_payload = client.get_user_agents()
        durations_payload = client.get_durations(date_str=resolved_date)
        return build_diagnostics_report(
            user_payload=user_payload,
            machines_payload=machines_payload,
            user_agents_payload=user_agents_payload,
            durations_payload=durations_payload,
            config=client.config,
            date_str=resolved_date,
        )

    return _run_tool(_op)


def generate_async_standup_report_prompt(
    target_date: str = "yesterday",
    project: str = "",
) -> str:
    """Build a written Yesterday / Today / Focus async standup prompt from WakaTime telemetry."""
    clean_date = (target_date or "yesterday").strip() or "yesterday"
    clean_proj = (project or "").strip()
    proj_clause = f" filtering on project `{clean_proj}`" if clean_proj else ""
    return (
        f"Prepare a concise written async standup update for target date `{clean_date}`{proj_clause}:\n"
        f'1. Call `wakatime_standup_brief` with `target_date="{clean_date}"` '
        "(automatic weekend fallback enabled).\n"
        "2. Call `wakatime_goals_progress` to check today's remaining coding pace.\n"
        "3. Output three crisp Markdown sections (`Yesterday / Last Active Session`, `Today So Far`, "
        "`Remaining Focus Pace`) citing exact durations, repositories, and branches."
    )


def audit_weekly_deep_work_pace_prompt(range_str: str = "last_7_days") -> str:
    """Audit weekly deep-work coding volume, goal trajectory, and heartbeat telemetry health."""
    clean_range = (range_str or "last_7_days").strip() or "last_7_days"
    return (
        f"Audit my deep-work coding pace and telemetry hygiene over `{clean_range}`:\n"
        f"1. Call `wakatime_recent_activity` with `range_str=\"{clean_range}\"`.\n"
        "2. Call `wakatime_goals_progress` to inspect daily and weekly target deltas.\n"
        "3. Call `wakatime_diagnostics` with `date_str=\"today\"` to verify heartbeat freshness, "
        "timezone configuration, and untracked `Unknown Project` slices.\n"
        "4. Summarize active hours, top projects/languages, goal deficit/surplus, and setup fixes."
    )


WAKATIME_MCP_PROMPTS: tuple[dict[str, Any], ...] = (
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
)


def dispatch_wakatime_prompt(name: str, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Render an MCP GetPromptResult payload or raise KeyError on unknown prompt."""
    pargs = args if isinstance(args, Mapping) else {}
    if name == "generate-async-standup-report":
        text = generate_async_standup_report_prompt(
            target_date=str(pargs.get("target_date", "yesterday") or "yesterday"),
            project=str(pargs.get("project", "") or ""),
        )
        return {
            "description": WAKATIME_MCP_PROMPTS[0]["description"],
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }
    if name == "audit-weekly-deep-work-pace":
        text = audit_weekly_deep_work_pace_prompt(
            range_str=str(pargs.get("range_str", "last_7_days") or "last_7_days"),
        )
        return {
            "description": WAKATIME_MCP_PROMPTS[1]["description"],
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }
    raise KeyError(name)


if FastMCP is not None:
    mcp = FastMCP("wakatime")
    mcp.tool()(wakatime_recent_activity)
    mcp.tool()(wakatime_standup_brief)
    mcp.tool()(wakatime_goals_progress)
    mcp.tool()(wakatime_diagnostics)
    mcp.prompt(
        name="generate-async-standup-report",
        description=WAKATIME_MCP_PROMPTS[0]["description"],
    )(generate_async_standup_report_prompt)
    mcp.prompt(
        name="audit-weekly-deep-work-pace",
        description=WAKATIME_MCP_PROMPTS[1]["description"],
    )(audit_weekly_deep_work_pace_prompt)
else:  # pragma: no cover
    mcp = None


def _ro_annotations(title: str) -> dict[str, Any]:
    return {
        "title": title,
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }


WAKATIME_MCP_TOOLS: tuple[dict[str, Any], ...] = (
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
)


def _dispatch_wakatime_tool(name: str, args: Mapping[str, Any]) -> dict[str, Any]:
    if name == "wakatime_recent_activity":
        proj = args.get("project")
        return wakatime_recent_activity(
            range_str=str(args.get("range_str", "last_7_days")),
            project=str(proj) if proj is not None else None,
        )
    if name == "wakatime_standup_brief":
        return wakatime_standup_brief(target_date=str(args.get("target_date", "yesterday")))
    if name == "wakatime_goals_progress":
        return wakatime_goals_progress()
    if name == "wakatime_diagnostics":
        return wakatime_diagnostics(date_str=str(args.get("date_str", "today")))
    raise KeyError(name)


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


class WakaTimeStdioServer:
    """Zero-dependency JSON-RPC 2.0 MCP stdio dispatcher for WakaTime."""

    def __init__(self) -> None:
        self.negotiated_version = DEFAULT_PROTOCOL_VERSION

    def _handle_tools_call(self, req_id: Any, params_map: Mapping[str, Any]) -> dict[str, Any]:
        tool_name = params_map.get("name")
        raw_args = params_map.get("arguments")
        if raw_args is None:
            raw_args = {}
        if not isinstance(tool_name, str) or not isinstance(raw_args, Mapping):
            return _jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, "Invalid tool call parameters.")
        try:
            out = _dispatch_wakatime_tool(tool_name, raw_args)
        except KeyError:
            return _jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, f"Unknown tool: {tool_name!r}")
        except (TypeError, ValueError) as exc:
            return _jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, str(exc))
        is_err = bool(isinstance(out, dict) and out.get("ok") is False)
        return _jsonrpc_result(
            req_id,
            {
                "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                "structuredContent": out,
                "isError": is_err,
            },
        )

    def _handle_prompts_get(self, req_id: Any, params_map: Mapping[str, Any]) -> dict[str, Any]:
        prompt_name = params_map.get("name")
        raw_args = params_map.get("arguments")
        if raw_args is None:
            raw_args = {}
        if not isinstance(prompt_name, str) or not isinstance(raw_args, Mapping):
            return _jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, "Invalid prompt parameters.")
        try:
            return _jsonrpc_result(req_id, dispatch_wakatime_prompt(prompt_name, raw_args))
        except KeyError:
            return _jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, f"Unknown prompt: {prompt_name!r}")
        except ValueError as exc:
            return _jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, str(exc))

    def handle_message(self, payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, Mapping):
            return _jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "JSON-RPC payload must be an object.")
        has_id = "id" in payload
        req_id = payload.get("id")
        if payload.get("jsonrpc") != "2.0":
            return _jsonrpc_error(req_id if has_id else None, JSONRPC_INVALID_REQUEST, "'jsonrpc' must be '2.0'.")
        method = payload.get("method")
        if not isinstance(method, str) or not method.strip():
            return _jsonrpc_error(req_id if has_id else None, JSONRPC_INVALID_REQUEST, "'method' must be a string.")
        if not has_id:
            return None

        params = payload.get("params")
        if params is not None and not isinstance(params, Mapping):
            return _jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, "'params' must be an object.")
        params_map: Mapping[str, Any] = params or {}

        if method == "initialize":
            requested = str(params_map.get("protocolVersion") or "").strip()
            self.negotiated_version = (
                requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            )
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": self.negotiated_version,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                        "prompts": {"listChanged": False},
                    },
                    "serverInfo": {"name": "wakatime", "version": __version__},
                    "instructions": "Read-only personal WakaTime MCP analytics server.",
                },
            )
        if method == "ping":
            return _jsonrpc_result(req_id, {})
        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": list(WAKATIME_MCP_TOOLS)})
        if method == "resources/list":
            return _jsonrpc_result(req_id, {"resources": []})
        if method == "resources/templates/list":
            return _jsonrpc_result(req_id, {"resourceTemplates": []})
        if method == "prompts/list":
            return _jsonrpc_result(req_id, {"prompts": list(WAKATIME_MCP_PROMPTS)})
        if method == "prompts/get":
            return self._handle_prompts_get(req_id, params_map)
        if method == "tools/call":
            return self._handle_tools_call(req_id, params_map)
        return _jsonrpc_error(req_id, JSONRPC_METHOD_NOT_FOUND, f"Method not found: {method}")


def _read_frame(stream: BinaryIO) -> tuple[bytes | None, bool]:
    while True:
        first_line = stream.readline(_MAX_MESSAGE_BYTES + 1)
        if not first_line:
            return None, False
        stripped = first_line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            parts = stripped.split(b":", 1)
            length = int(parts[1].strip())
            if length < 0 or length > _MAX_MESSAGE_BYTES:
                raise ValueError(f"Invalid Content-Length: {length}")
            while True:
                hdr = stream.readline(4096)
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            return (body, True) if body else (None, True)
        return stripped, False


def _write_frame(stream: BinaryIO, payload: Mapping[str, Any], *, content_length: bool) -> None:
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if content_length:
        stream.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii"))
        stream.write(encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def run_stdio_server(stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> int:
    """Run the zero-dependency JSON-RPC 2.0 stdio loop until EOF."""
    in_stream = (
        stdin
        if stdin is not None
        else (sys.stdin.buffer if hasattr(sys.stdin, "buffer") else io.BytesIO(sys.stdin.read().encode("utf-8")))
    )
    out_stream = stdout if stdout is not None else sys.stdout.buffer
    dispatcher = WakaTimeStdioServer()
    while True:
        try:
            raw, use_cl = _read_frame(in_stream)
        except ValueError as exc:
            _write_frame(out_stream, _jsonrpc_error(None, JSONRPC_INVALID_REQUEST, str(exc)), content_length=False)
            continue
        if raw is None:
            break
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            _write_frame(
                out_stream,
                _jsonrpc_error(None, JSONRPC_PARSE_ERROR, f"Parse error: {exc}"),
                content_length=use_cl,
            )
            continue
        resp = dispatcher.handle_message(parsed)
        if resp is not None:
            _write_frame(out_stream, resp, content_length=use_cl)
    return 0


def main() -> None:
    """Start the WakaTime MCP server over standard I/O."""
    raise SystemExit(run_stdio_server())


if __name__ == "__main__":
    main()
