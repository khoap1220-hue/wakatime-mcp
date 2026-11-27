"""FastMCP stdio server exposing 4 personal read-only WakaTime tools (`wakatime-cli#1184`)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from mcp.server.fastmcp import FastMCP

from .analytics import (
    build_diagnostics_report,
    build_goals_progress_report,
    build_recent_activity_report,
    build_standup_brief,
)
from .client import WakaTimeClient, WakaTimeError

mcp = FastMCP("wakatime")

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


@mcp.tool()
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
            from datetime import timedelta

            y_iso = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
            payload = client.get_summaries(start=y_iso, end=y_iso, project=project)
        else:
            payload = client.get_summaries(range_str=cleaned, project=project)
        return build_recent_activity_report(payload, range_label=cleaned, project_filter=project)

    return _run_tool(_op)


@mcp.tool()
def wakatime_standup_brief(target_date: str = "yesterday") -> dict[str, Any]:
    """Answer "What should I say in standup?" with Yesterday / Today / Focus bullets.

    Automatically falls back to the last active coding day (up to 7 days back)
    when `yesterday` had 0 seconds logged (e.g., Monday standup after a weekend).

    Args:
        target_date: `"yesterday"` (default) or an explicit ISO date `"YYYY-MM-DD"`.
    """
    return _run_tool(lambda client: build_standup_brief(client, target_date=target_date))


@mcp.tool()
def wakatime_goals_progress() -> dict[str, Any]:
    """Answer "Am I on track?" by evaluating daily and weekly coding goals vs live pace."""

    def _op(client: WakaTimeClient) -> dict[str, Any]:
        goals_payload = client.get_goals()
        status_bar_payload = client.get_status_bar_today()
        return build_goals_progress_report(goals_payload, status_bar_payload)

    return _run_tool(_op)


@mcp.tool()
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
            from datetime import timedelta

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


def main() -> None:
    """Start the WakaTime MCP server over standard I/O."""
    mcp.run()


if __name__ == "__main__":
    main()
