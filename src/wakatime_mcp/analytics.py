"""Pure analytics and root-cause engines for the 4 WakaTime MCP core tools."""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .client import WakaTimeClient
from .config import WakaTimeConfig

DEFAULT_KEYSTROKE_TIMEOUT_MINUTES = 15


def format_duration_human(total_seconds: float | int) -> str:
    """Format seconds into concise human text (`2h 15m`, `42m`, `19s`, `0m`)."""
    secs = max(0, int(round(float(total_seconds))))
    if secs == 0:
        return "0m"
    if secs < 60:
        return f"{secs}s"
    hours, rem = divmod(secs, 3600)
    minutes = rem // 60
    if hours > 0 and minutes > 0:
        return f"{hours}h {minutes}m"
    if hours > 0:
        return f"{hours}h"
    return f"{minutes}m"


def _aggregate_bucket(
    days: list[dict[str, Any]],
    key: str,
    *,
    grand_total_seconds: float,
    top_n: int = 8,
) -> list[dict[str, Any]]:
    totals: dict[str, float] = defaultdict(float)
    for day in days:
        items = day.get(key)
        if not isinstance(items, list):
            continue
        for entry in items:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "Unknown").strip() or "Unknown"
            seconds = float(entry.get("total_seconds") or 0.0)
            if seconds > 0:
                totals[name] += seconds

    ranked = sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))[:top_n]
    out: list[dict[str, Any]] = []
    for name, secs in ranked:
        pct = round((secs / grand_total_seconds) * 100.0, 1) if grand_total_seconds > 0 else 0.0
        out.append(
            {
                "name": name,
                "total_seconds": round(secs, 2),
                "text": format_duration_human(secs),
                "percent": pct,
            }
        )
    return out


def build_recent_activity_report(
    summaries_payload: dict[str, Any],
    *,
    range_label: str,
    project_filter: str | None = None,
    top_n: int = 8,
) -> dict[str, Any]:
    """Aggregate `/users/current/summaries` across projects, languages, editors, branches, and categories."""
    raw_days = summaries_payload.get("data")
    days = [d for d in raw_days if isinstance(d, dict)] if isinstance(raw_days, list) else []

    cumulative = summaries_payload.get("cumulative_total")
    total_seconds = 0.0
    daily_breakdown: list[dict[str, Any]] = []
    active_days = 0

    for day in days:
        grand = day.get("grand_total") if isinstance(day.get("grand_total"), dict) else {}
        day_secs = float(grand.get("total_seconds") or 0.0)
        total_seconds += day_secs
        if day_secs > 0:
            active_days += 1
        range_info = day.get("range") if isinstance(day.get("range"), dict) else {}
        day_date = str(range_info.get("date") or range_info.get("start") or "")[:10]
        proj_list = day.get("projects") if isinstance(day.get("projects"), list) else []
        top_proj = (
            str(proj_list[0].get("name"))
            if proj_list and isinstance(proj_list[0], dict) and proj_list[0].get("name")
            else None
        )
        daily_breakdown.append(
            {
                "date": day_date,
                "total_seconds": round(day_secs, 2),
                "text": format_duration_human(day_secs),
                "top_project": top_proj,
            }
        )

    if isinstance(cumulative, dict) and float(cumulative.get("seconds") or 0.0) > total_seconds:
        total_seconds = float(cumulative["seconds"])

    avg_active_secs = (total_seconds / active_days) if active_days > 0 else 0.0
    return {
        "ok": True,
        "question": "What have I been working on?",
        "range": range_label,
        "project_filter": project_filter,
        "total_seconds": round(total_seconds, 2),
        "total_text": format_duration_human(total_seconds),
        "days_in_range": len(days),
        "active_days": active_days,
        "daily_average_active_text": format_duration_human(avg_active_secs),
        "projects": _aggregate_bucket(days, "projects", grand_total_seconds=total_seconds, top_n=top_n),
        "languages": _aggregate_bucket(days, "languages", grand_total_seconds=total_seconds, top_n=top_n),
        "editors": _aggregate_bucket(days, "editors", grand_total_seconds=total_seconds, top_n=top_n),
        "branches": _aggregate_bucket(days, "branches", grand_total_seconds=total_seconds, top_n=top_n),
        "categories": _aggregate_bucket(days, "categories", grand_total_seconds=total_seconds, top_n=top_n),
        "daily_breakdown": daily_breakdown,
    }


def _resolve_target_date(target_date: str, today_date: date) -> date:
    cleaned = (target_date or "yesterday").strip().lower()
    if cleaned in {"", "yesterday"}:
        return today_date - timedelta(days=1)
    if cleaned == "today":
        return today_date
    return date.fromisoformat(cleaned[:10])


def _extract_day_seconds(day: dict[str, Any]) -> float:
    grand = day.get("grand_total") if isinstance(day.get("grand_total"), dict) else {}
    return float(grand.get("total_seconds") or 0.0)


def _extract_day_date(day: dict[str, Any]) -> str:
    rng = day.get("range") if isinstance(day.get("range"), dict) else {}
    raw = str(rng.get("date") or rng.get("start") or "")
    return raw[:10]


def _group_durations_by_project_branch(durations_payload: dict[str, Any]) -> list[dict[str, Any]]:
    slices = durations_payload.get("data")
    if not isinstance(slices, list):
        return []
    proj_totals: dict[str, float] = defaultdict(float)
    proj_branches: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for item in slices:
        if not isinstance(item, dict):
            continue
        dur = float(item.get("duration") or 0.0)
        if dur <= 0:
            continue
        proj = str(item.get("project") or "Unknown Project").strip() or "Unknown Project"
        branch = str(item.get("branch") or "").strip()
        proj_totals[proj] += dur
        if branch:
            proj_branches[proj][branch] += dur

    ranked = sorted(proj_totals.items(), key=lambda kv: (-kv[1], kv[0]))
    summary: list[dict[str, Any]] = []
    for proj, secs in ranked[:6]:
        branches_ranked = sorted(proj_branches[proj].items(), key=lambda kv: (-kv[1], kv[0]))
        summary.append(
            {
                "project": proj,
                "total_seconds": round(secs, 2),
                "text": format_duration_human(secs),
                "branches": [
                    {"name": b_name, "text": format_duration_human(b_secs)}
                    for b_name, b_secs in branches_ranked[:4]
                ],
            }
        )
    return summary


def _format_day_standup_lines(
    day_summary: dict[str, Any] | None,
    duration_projects: list[dict[str, Any]],
) -> list[str]:
    if duration_projects:
        bullets: list[str] = []
        for item in duration_projects[:4]:
            branch_names = [b["name"] for b in item.get("branches", []) if b.get("name")]
            branch_tag = f" ({', '.join(branch_names[:2])})" if branch_names else ""
            bullets.append(f"{item['project']}{branch_tag}: {item['text']}")
        return bullets

    if not day_summary:
        return []
    projs = day_summary.get("projects") if isinstance(day_summary.get("projects"), list) else []
    fallback_bullets: list[str] = []
    for p in projs[:4]:
        if isinstance(p, dict) and float(p.get("total_seconds") or 0.0) > 0:
            p_name = str(p.get("name") or "Unknown Project")
            p_text = format_duration_human(float(p.get("total_seconds") or 0.0))
            fallback_bullets.append(f"{p_name}: {p_text}")
    return fallback_bullets


def build_standup_brief(
    client: WakaTimeClient,
    *,
    target_date: str = "yesterday",
    reference_today: date | None = None,
    max_lookback_days: int = 7,
) -> dict[str, Any]:
    """Build a concise Yesterday / Today / Focus standup brief with automatic weekend fallback."""
    today_dt = reference_today or datetime.now(timezone.utc).date()
    requested_prev_dt = _resolve_target_date(target_date, today_dt)
    lookback_start_dt = requested_prev_dt - timedelta(days=max(0, max_lookback_days - 1))

    window_summaries = client.get_summaries(
        start=lookback_start_dt.isoformat(),
        end=today_dt.isoformat(),
    )
    raw_days = window_summaries.get("data")
    days = [d for d in raw_days if isinstance(d, dict)] if isinstance(raw_days, list) else []
    by_date: dict[str, dict[str, Any]] = {_extract_day_date(d): d for d in days if _extract_day_date(d)}

    requested_iso = requested_prev_dt.isoformat()
    today_iso = today_dt.isoformat()

    chosen_prev_iso = requested_iso
    used_fallback = False
    if _extract_day_seconds(by_date.get(requested_iso, {})) <= 0:
        for step in range(1, max_lookback_days):
            cand_iso = (requested_prev_dt - timedelta(days=step)).isoformat()
            if _extract_day_seconds(by_date.get(cand_iso, {})) > 0:
                chosen_prev_iso = cand_iso
                used_fallback = True
                break

    prev_day = by_date.get(chosen_prev_iso, {})
    today_day = by_date.get(today_iso, {})
    prev_secs = _extract_day_seconds(prev_day)
    today_secs = _extract_day_seconds(today_day)

    prev_durations = client.get_durations(date_str=chosen_prev_iso) if prev_secs > 0 else {"data": []}
    today_durations = client.get_durations(date_str=today_iso) if today_secs > 0 else {"data": []}

    prev_proj_breakdown = _group_durations_by_project_branch(prev_durations)
    today_proj_breakdown = _group_durations_by_project_branch(today_durations)

    prev_lines = _format_day_standup_lines(prev_day, prev_proj_breakdown)
    today_lines = _format_day_standup_lines(today_day, today_proj_breakdown)

    top_focus_project = None
    if today_proj_breakdown:
        top_focus_project = today_proj_breakdown[0]["project"]
    elif prev_proj_breakdown:
        top_focus_project = prev_proj_breakdown[0]["project"]
    elif prev_lines:
        top_focus_project = prev_lines[0].split(":")[0]

    focus_line = (
        f"Continue active work on {top_focus_project}."
        if top_focus_project
        else "No recent tracked coding sessions in lookback window."
    )

    return {
        "ok": True,
        "question": "What should I say in standup?",
        "requested_date": requested_iso,
        "reported_previous_date": chosen_prev_iso,
        "used_offday_fallback": used_fallback,
        "today_date": today_iso,
        "previous_session": {
            "date": chosen_prev_iso,
            "total_seconds": round(prev_secs, 2),
            "total_text": format_duration_human(prev_secs),
            "projects": prev_proj_breakdown,
            "languages": _aggregate_bucket(
                [prev_day] if prev_day else [],
                "languages",
                grand_total_seconds=prev_secs,
                top_n=4,
            ),
        },
        "today_so_far": {
            "date": today_iso,
            "total_seconds": round(today_secs, 2),
            "total_text": format_duration_human(today_secs),
            "projects": today_proj_breakdown,
        },
        "standup_bullets": {
            "yesterday": prev_lines or [f"No coding activity logged on {chosen_prev_iso}."],
            "today": today_lines or ["Starting today's session."],
            "focus": focus_line,
        },
    }


def _compute_period_fraction(chart_entry: dict[str, Any], delta: str, today_dt: date) -> tuple[int, int]:
    """Return `(elapsed_days, total_days)` for weekly or daily goal pace calculation."""
    if delta != "week":
        return 1, 1
    rng = chart_entry.get("range") if isinstance(chart_entry.get("range"), dict) else {}
    start_raw = str(rng.get("start") or "")[:10]
    end_raw = str(rng.get("end") or "")[:10]
    try:
        start_dt = date.fromisoformat(start_raw)
        end_dt = date.fromisoformat(end_raw)
        total_days = max(1, (end_dt - start_dt).days + 1)
        elapsed_days = max(1, min(total_days, (today_dt - start_dt).days + 1))
        return elapsed_days, total_days
    except ValueError:
        return 1, 7


def _evaluate_single_goal(
    goal: dict[str, Any],
    *,
    status_bar_seconds: float,
    today_dt: date,
) -> dict[str, Any]:
    delta = str(goal.get("delta") or "day").lower()
    direction = str(goal.get("target_direction") or "more").lower()
    chart_data = goal.get("chart_data") if isinstance(goal.get("chart_data"), list) else []
    latest = chart_data[-1] if chart_data and isinstance(chart_data[-1], dict) else {}

    goal_secs = float(latest.get("goal_seconds") or goal.get("seconds") or 0.0)
    actual_secs = float(latest.get("actual_seconds") or 0.0)
    projects = goal.get("projects") if isinstance(goal.get("projects"), list) else []
    languages = goal.get("languages") if isinstance(goal.get("languages"), list) else []

    if delta == "day" and not projects and not languages and status_bar_seconds > actual_secs:
        actual_secs = status_bar_seconds

    elapsed_days, total_days = _compute_period_fraction(latest, delta, today_dt)
    expected_by_now = goal_secs * (elapsed_days / total_days) if goal_secs > 0 else 0.0

    if direction == "less":
        if actual_secs > goal_secs > 0:
            pace = "behind"
        elif expected_by_now > 0 and actual_secs <= expected_by_now * 0.85:
            pace = "ahead"
        else:
            pace = "on_track"
        remaining_period_mins = 0
        needed_today_mins = 0
    else:
        remaining_secs = max(0.0, goal_secs - actual_secs)
        remaining_period_mins = int(math.ceil(remaining_secs / 60.0)) if remaining_secs > 0 else 0
        days_left = max(1, total_days - elapsed_days + 1)
        needed_today_mins = (
            int(math.ceil((remaining_secs / days_left) / 60.0)) if remaining_secs > 0 else 0
        )
        if goal_secs <= 0:
            pace = "on_track"
        elif actual_secs >= goal_secs:
            pace = "ahead" if actual_secs >= goal_secs * 1.1 else "on_track"
        elif delta == "week" and actual_secs >= expected_by_now * 1.1:
            pace = "ahead"
        elif delta == "week" and actual_secs >= expected_by_now * 0.9:
            pace = "on_track"
        else:
            pace = "behind"

    progress_pct = round((actual_secs / goal_secs) * 100.0, 1) if goal_secs > 0 else 100.0
    return {
        "id": goal.get("id"),
        "title": str(goal.get("title") or "Coding Goal"),
        "delta": delta,
        "target_direction": direction,
        "pace_status": pace,
        "actual_seconds": round(actual_secs, 2),
        "actual_text": format_duration_human(actual_secs),
        "goal_seconds": round(goal_secs, 2),
        "goal_text": format_duration_human(goal_secs),
        "progress_percent": progress_pct,
        "remaining_minutes_in_period": remaining_period_mins,
        "recommended_minutes_today": needed_today_mins,
    }


def build_goals_progress_report(
    goals_payload: dict[str, Any],
    status_bar_payload: dict[str, Any],
    *,
    reference_today: date | None = None,
) -> dict[str, Any]:
    """Compare `/users/current/goals` and `/users/current/status_bar/today` to determine pace."""
    today_dt = reference_today or datetime.now(timezone.utc).date()
    sb_data = status_bar_payload.get("data") if isinstance(status_bar_payload.get("data"), dict) else {}
    sb_grand = sb_data.get("grand_total") if isinstance(sb_data.get("grand_total"), dict) else {}
    sb_secs = float(sb_grand.get("total_seconds") or 0.0)

    raw_goals = goals_payload.get("data")
    goals_list = [g for g in raw_goals if isinstance(g, dict)] if isinstance(raw_goals, list) else []
    enabled_goals = [g for g in goals_list if g.get("is_enabled", True) is not False]

    evaluated = [
        _evaluate_single_goal(g, status_bar_seconds=sb_secs, today_dt=today_dt) for g in enabled_goals
    ]
    behind_count = sum(1 for item in evaluated if item["pace_status"] == "behind")
    ahead_count = sum(1 for item in evaluated if item["pace_status"] == "ahead")
    on_track_count = sum(1 for item in evaluated if item["pace_status"] == "on_track")

    if not evaluated:
        overall = "no_goals_configured"
    elif behind_count > 0:
        overall = "behind"
    elif ahead_count == len(evaluated):
        overall = "ahead"
    else:
        overall = "on_track"

    max_needed_today = max((item["recommended_minutes_today"] for item in evaluated), default=0)
    return {
        "ok": True,
        "question": "Am I on track?",
        "overall_status": overall,
        "today_logged_seconds": round(sb_secs, 2),
        "today_logged_text": format_duration_human(sb_secs),
        "goals_count": len(evaluated),
        "ahead_count": ahead_count,
        "on_track_count": on_track_count,
        "behind_count": behind_count,
        "remaining_minutes_needed_today": max_needed_today,
        "goals": evaluated,
    }


def _parse_iso_utc(raw_ts: Any) -> datetime | None:
    if not raw_ts or not isinstance(raw_ts, str):
        return None
    cleaned = raw_ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _check_heartbeat_freshness(
    user_data: dict[str, Any],
    agents_list: list[dict[str, Any]],
    now_dt: datetime,
) -> tuple[list[dict[str, str]], list[str]]:
    findings: list[dict[str, str]] = []
    healthy: list[str] = []
    last_hb = _parse_iso_utc(user_data.get("last_heartbeat_at"))
    if last_hb is None:
        findings.append(
            {
                "code": "NO_HEARTBEATS_RECORDED",
                "severity": "high",
                "summary": "No heartbeats have ever been received for this WakaTime account.",
                "remediation": (
                    "Verify your editor WakaTime extension is installed and ~/.wakatime/wakatime-cli "
                    "can reach api_url without firewall errors."
                ),
            }
        )
        return findings, healthy

    age_hours = max(0.0, (now_dt - last_hb).total_seconds() / 3600.0)
    if age_hours > 24.0:
        findings.append(
            {
                "code": "STALE_LAST_HEARTBEAT",
                "severity": "high",
                "summary": f"Last heartbeat arrived {age_hours:.1f} hours ago ({last_hb.isoformat()}).",
                "remediation": (
                    "Check ~/.wakatime/wakatime.log for CLI errors, offline queue backlog in "
                    "~/.wakatime/offline_heartbeats.bdb, or a disabled IDE plugin."
                ),
            }
        )
    else:
        healthy.append(f"Recent heartbeat received ({age_hours:.1f}h ago).")

    if not agents_list:
        findings.append(
            {
                "code": "NO_EDITOR_USER_AGENTS",
                "severity": "medium",
                "summary": "No editor plugins are listed under /users/current/user_agents.",
                "remediation": "Install and enable an official WakaTime IDE plugin in your active editor.",
            }
        )
    return findings, healthy


def _check_timezone_and_preferences(user_data: dict[str, Any]) -> tuple[list[dict[str, str]], list[str]]:
    findings: list[dict[str, str]] = []
    healthy: list[str] = []

    tz_name = str(user_data.get("timezone") or "").strip()
    if not tz_name:
        findings.append(
            {
                "code": "TIMEZONE_UNSET_ON_PROFILE",
                "severity": "high",
                "summary": "Account timezone is unset, causing daily totals to split at midnight UTC.",
                "remediation": "Set your local Olson timezone at https://wakatime.com/settings/account.",
            }
        )
    elif tz_name.upper() in {"UTC", "ETC/UTC", "GMT"}:
        findings.append(
            {
                "code": "PROFILE_TIMEZONE_IS_UTC",
                "severity": "low",
                "summary": f"Account timezone is set to {tz_name}; evening sessions may spill into the next UTC day.",
                "remediation": "Confirm UTC is intentional or switch to your local region in Account Settings.",
            }
        )
    else:
        healthy.append(f"Profile timezone configured ({tz_name}).")

    timeout_val = user_data.get("timeout")
    if isinstance(timeout_val, (int, float)) and int(timeout_val) != DEFAULT_KEYSTROKE_TIMEOUT_MINUTES:
        t_int = int(timeout_val)
        direction = "shorter" if t_int < DEFAULT_KEYSTROKE_TIMEOUT_MINUTES else "longer"
        findings.append(
            {
                "code": "NON_DEFAULT_KEYSTROKE_TIMEOUT",
                "severity": "medium",
                "summary": (
                    f"Keystroke timeout is {t_int}m ({direction} than the 15m default), "
                    "which changes how pauses between edits merge into durations."
                ),
                "remediation": "Adjust keystroke timeout in WakaTime Account Settings -> Preferences if unintended.",
            }
        )
    else:
        healthy.append("Keystroke timeout matches standard 15m window.")

    if user_data.get("writes_only") is True:
        findings.append(
            {
                "code": "WRITES_ONLY_ENABLED",
                "severity": "medium",
                "summary": (
                    "Account preference writes_only=true ignores code reading/navigation "
                    "and counts only file saves."
                ),
                "remediation": (
                    "Disable Writes Only in WakaTime Preferences if reading/debugging "
                    "time feels undercounted."
                ),
            }
        )
    return findings, healthy


def _check_machines_and_durations(
    machines_list: list[dict[str, Any]],
    durations_list: list[dict[str, Any]],
    config: WakaTimeConfig | None,
) -> tuple[list[dict[str, str]], list[str]]:
    findings: list[dict[str, str]] = []
    healthy: list[str] = []

    machine_values = [
        str(m.get("value") or m.get("name") or "").strip()
        for m in machines_list
        if str(m.get("value") or m.get("name") or "").strip()
    ]
    if len(machine_values) > 1 and (config is None or not config.cfg_hostname):
        preview = ", ".join(machine_values[:4])
        findings.append(
            {
                "code": "MULTIPLE_MACHINES_DETECTED",
                "severity": "low",
                "summary": (
                    f"{len(machine_values)} distinct machine names have sent heartbeats ({preview}) "
                    "without a local [settings] hostname override."
                ),
                "remediation": (
                    "If WSL, Docker devcontainers, or SSH remotes represent the same workstation, "
                    "set hostname = <name> in ~/.wakatime.cfg or enable per-machine filtering carefully."
                ),
            }
        )
    elif len(machine_values) == 1:
        healthy.append(f"Single consistent machine identifier ({machine_values[0]}).")

    total_dur = 0.0
    unknown_proj_dur = 0.0
    missing_branch_dur = 0.0
    for item in durations_list:
        dur = float(item.get("duration") or 0.0)
        if dur <= 0:
            continue
        total_dur += dur
        proj = str(item.get("project") or "").strip()
        if not proj or proj.lower() in {"unknown", "unknown project"}:
            unknown_proj_dur += dur
        if not str(item.get("branch") or "").strip():
            missing_branch_dur += dur

    if total_dur > 0 and (unknown_proj_dur >= 600.0 or (unknown_proj_dur / total_dur) >= 0.15):
        pct = round((unknown_proj_dur / total_dur) * 100.0, 1)
        findings.append(
            {
                "code": "UNKNOWN_PROJECT_SLICES",
                "severity": "medium",
                "summary": (
                    f"{format_duration_human(unknown_proj_dur)} ({pct}% of inspected day) logged under "
                    "'Unknown Project'."
                ),
                "remediation": (
                    "Open the workspace root folder containing .git in your IDE or place a "
                    ".wakatime-project file in the directory."
                ),
            }
        )
    if total_dur > 0 and (missing_branch_dur / total_dur) >= 0.5:
        findings.append(
            {
                "code": "UNTRACKED_GIT_BRANCHES",
                "severity": "info",
                "summary": (
                    f"{format_duration_human(missing_branch_dur)} logged without a git branch name "
                    "(non-git folder, detached HEAD, or branch privacy rule)."
                ),
                "remediation": "Ensure git is installed on PATH and files sit inside an initialized git worktree.",
            }
        )
    return findings, healthy


def build_diagnostics_report(
    *,
    user_payload: dict[str, Any],
    machines_payload: dict[str, Any],
    user_agents_payload: dict[str, Any],
    durations_payload: dict[str, Any],
    config: WakaTimeConfig | None = None,
    date_str: str = "today",
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Inspect user profile, machines, plugins, and durations to explain unexpected WakaTime numbers."""
    now_dt = now_utc or datetime.now(timezone.utc)
    user_data = user_payload.get("data") if isinstance(user_payload.get("data"), dict) else user_payload
    if not isinstance(user_data, dict):
        user_data = {}

    raw_machines = machines_payload.get("data")
    machines_list = [m for m in raw_machines if isinstance(m, dict)] if isinstance(raw_machines, list) else []

    raw_agents = user_agents_payload.get("data")
    agents_list = [a for a in raw_agents if isinstance(a, dict)] if isinstance(raw_agents, list) else []

    raw_durations = durations_payload.get("data")
    durations_list = [d for d in raw_durations if isinstance(d, dict)] if isinstance(raw_durations, list) else []

    findings: list[dict[str, str]] = []
    healthy: list[str] = []

    for f_part, h_part in (
        _check_heartbeat_freshness(user_data, agents_list, now_dt),
        _check_timezone_and_preferences(user_data),
        _check_machines_and_durations(machines_list, durations_list, config),
    ):
        findings.extend(f_part)
        healthy.extend(h_part)

    total_day_seconds = sum(max(0.0, float(d.get("duration") or 0.0)) for d in durations_list)
    return {
        "ok": True,
        "question": "Why is WakaTime showing weird numbers?",
        "inspected_date": date_str,
        "status": "attention_needed" if findings else "healthy",
        "findings_count": len(findings),
        "findings": findings,
        "healthy_checks": healthy,
        "snapshot": {
            "timezone": user_data.get("timezone"),
            "last_heartbeat_at": user_data.get("last_heartbeat_at"),
            "last_plugin_name": user_data.get("last_plugin_name"),
            "keystroke_timeout_minutes": user_data.get("timeout", DEFAULT_KEYSTROKE_TIMEOUT_MINUTES),
            "writes_only": bool(user_data.get("writes_only", False)),
            "machines_count": len(machines_list),
            "editor_plugins_count": len(agents_list),
            "inspected_day_duration_text": format_duration_human(total_day_seconds),
            "config_source": config.source if config is not None else None,
            "api_url": config.api_url if config is not None else None,
        },
    }
