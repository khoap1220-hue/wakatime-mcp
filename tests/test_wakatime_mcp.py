"""Comprehensive offline unit and loopback HTTP tests for `wakatime-mcp`."""

from __future__ import annotations

import asyncio
import base64
import json
import socket
import threading
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from wakatime_mcp.analytics import (
    build_diagnostics_report,
    build_goals_progress_report,
    build_recent_activity_report,
    build_standup_brief,
    format_duration_human,
)
from wakatime_mcp.client import WakaTimeClient, WakaTimeError
from wakatime_mcp.config import (
    DEFAULT_API_URL,
    WakaTimeConfig,
    WakaTimeConfigError,
    load_wakatime_config,
    normalize_api_url,
    redact_secrets,
)
from wakatime_mcp.server import (
    mcp,
    set_client_factory,
    wakatime_diagnostics,
    wakatime_goals_progress,
    wakatime_recent_activity,
    wakatime_standup_brief,
)


class _StubRouter:
    """Deterministic fake WakaTime API v1 transport for offline tests."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        headers = {k.lower(): v for k, v in req.header_items()}
        self.calls.append((req.full_url, headers))
        for pattern, handler in self.routes.items():
            if pattern in req.full_url:
                if isinstance(handler, Exception):
                    raise handler
                if callable(handler):
                    return handler(req, timeout)
                status, payload, resp_headers = handler
                body = json.dumps(payload).encode("utf-8") if not isinstance(payload, bytes) else payload
                return status, resp_headers, body
        return 404, {}, json.dumps({"error": "Not found"}).encode("utf-8")


def _make_config(api_key: str = "waka_9f8e7d6c-5b4a-3210-fedc-ba9876543210") -> WakaTimeConfig:
    return WakaTimeConfig(api_key=api_key, api_url=DEFAULT_API_URL, timeout_seconds=5.0)


# ---------------------------------------------------------------------------
# 1. Config & ~/.wakatime.cfg Parsing + Basic Auth Encoding Tests
# ---------------------------------------------------------------------------


def test_parse_wakatime_cfg_with_waka_prefix_and_heartbeat_url_normalization(tmp_path: Path) -> None:
    cfg_file = tmp_path / ".wakatime.cfg"
    cfg_file.write_text(
        "[settings]\n"
        "debug = false\n"
        "api_key = waka_11112222-3333-4444-5555-666677778888 # inline comment\n"
        "api_url = https://api.wakatime.com/api/v1/users/current/heartbeats/\n"
        "hostname = workstation-pro\n"
        "timeout = 25\n",
        encoding="utf-8",
    )
    cfg = load_wakatime_config(env={}, config_path=cfg_file)
    assert cfg.source == "wakatime_cfg"
    assert cfg.api_url == "https://api.wakatime.com/api/v1"
    assert cfg.cfg_hostname == "workstation-pro"
    assert cfg.cfg_http_timeout == 25
    expected_b64 = base64.b64encode(b"waka_11112222-3333-4444-5555-666677778888").decode("ascii")
    assert cfg.basic_auth_header() == f"Basic {expected_b64}"


def test_parse_legacy_uuid_key_and_env_override_precedence(tmp_path: Path) -> None:
    cfg_file = tmp_path / ".wakatime.cfg"
    legacy_key = "a1b2c3d4-e5f6-4789-abcd-0123456789ab"
    cfg_file.write_text(f'[settings]\napi_key = "{legacy_key}"\n', encoding="utf-8")

    cfg_from_file = load_wakatime_config(env={}, config_path=cfg_file)
    expected_legacy_b64 = base64.b64encode(legacy_key.encode("utf-8")).decode("ascii")
    assert cfg_from_file.basic_auth_header() == f"Basic {expected_legacy_b64}"

    env_key = "waka_env_override_secret_9999"
    cfg_from_env = load_wakatime_config(env={"WAKATIME_API_KEY": env_key}, config_path=cfg_file)
    assert cfg_from_env.source == "env"
    assert cfg_from_env.api_key == env_key


def test_wakatime_home_discovery_and_missing_key_error(tmp_path: Path) -> None:
    waka_home = tmp_path / "custom_waka_home"
    waka_home.mkdir()
    (waka_home / ".wakatime.cfg").write_text("[settings]\napi_key = waka_home_secret_123456\n", encoding="utf-8")

    cfg = load_wakatime_config(env={"WAKATIME_HOME": str(waka_home)})
    assert cfg.api_key == "waka_home_secret_123456"

    with pytest.raises(WakaTimeConfigError, match="Missing WakaTime API key"):
        load_wakatime_config(env={}, config_path=tmp_path / "nonexistent.cfg")


def test_cleartext_remote_http_url_rejected_by_default() -> None:
    with pytest.raises(WakaTimeConfigError, match="Refusing cleartext http://"):
        normalize_api_url("http://insecure.example.com/api/v1")

    assert normalize_api_url("http://localhost:3000/api/v1/") == "http://localhost:3000/api/v1"
    assert (
        normalize_api_url("http://wakapi.internal/api/v1", allow_insecure_http=True)
        == "http://wakapi.internal/api/v1"
    )


# ---------------------------------------------------------------------------
# 2. Secret Redaction & DLP Invariant Tests
# ---------------------------------------------------------------------------


def test_secret_redaction_never_leaks_raw_or_base64_keys() -> None:
    raw_secret = "waka_super_secret_token_987654321"
    legacy_secret = "00112233-4455-6677-8899-aabbccddeeff"
    cfg = _make_config(raw_secret)
    assert raw_secret not in repr(cfg)
    assert raw_secret not in str(cfg)

    b64_legacy = base64.b64encode(legacy_secret.encode("utf-8")).decode("ascii")
    dirty_msg = (
        f"Failed GET https://api.wakatime.com/api/v1/users/current?api_key={legacy_secret} "
        f"with header Authorization: Basic {b64_legacy} and token {raw_secret}"
    )
    scrubbed = redact_secrets(dirty_msg, extra_secrets=(raw_secret, legacy_secret))
    assert raw_secret not in scrubbed
    assert legacy_secret not in scrubbed
    assert b64_legacy not in scrubbed
    assert "<REDACTED>" in scrubbed

    err = WakaTimeError(dirty_msg, code="auth_error", status_code=401, extra_secrets=(raw_secret, legacy_secret))
    assert raw_secret not in str(err)
    assert legacy_secret not in repr(err)
    assert legacy_secret not in json.dumps(err.to_dict())


# ---------------------------------------------------------------------------
# 3. HTTP Error, Rate-Limit, TimeoutError & socket.timeout Compatibility Tests
# ---------------------------------------------------------------------------


def test_http_401_and_429_rate_limit_handling() -> None:
    secret = "waka_secret_for_401_test_abcd1234"
    router = _StubRouter(
        {
            "/users/current/goals": (
                429,
                {"error": "Too Many Requests"},
                {"retry-after": "45"},
            ),
            "/users/current": (
                401,
                {"error": f"Invalid key {secret}"},
                {},
            ),
        }
    )
    client = WakaTimeClient(_make_config(secret), transport=router, max_retries=0)

    with pytest.raises(WakaTimeError) as rl_exc:
        client.get_goals()
    assert rl_exc.value.code == "rate_limited"
    assert rl_exc.value.status_code == 429
    assert rl_exc.value.retry_after_seconds == 45

    with pytest.raises(WakaTimeError) as auth_exc:
        client.get_current_user()
    assert auth_exc.value.code == "auth_error"
    assert auth_exc.value.status_code == 401
    assert secret not in auth_exc.value.message


@pytest.mark.parametrize(
    "exc_instance,expected_code",
    [
        (TimeoutError("read timed out"), "timeout_error"),
        (socket.timeout("socket timed out"), "timeout_error"),
        (urllib.error.URLError(socket.timeout("nested socket timeout")), "timeout_error"),
        (urllib.error.URLError("DNS lookup failed"), "network_error"),
    ],
)
def test_timeout_and_socket_timeout_compatibility(exc_instance: Exception, expected_code: str) -> None:
    router = _StubRouter({"/users/current": exc_instance})
    client = WakaTimeClient(_make_config(), transport=router, sleep_fn=lambda _: None, max_retries=1)
    with pytest.raises(WakaTimeError) as caught:
        client.get_current_user()
    assert caught.value.code == expected_code
    assert len(router.calls) == 2  # initial attempt + 1 retry


def test_transient_503_recovers_on_retry() -> None:
    attempts = {"n": 0}

    def _flaky_handler(_req: urllib.request.Request, _timeout: float) -> tuple[int, dict[str, str], bytes]:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return 503, {}, b'{"error": "Service temporarily unavailable"}'
        return 200, {}, b'{"data": {"id": "u1", "timezone": "Asia/Ho_Chi_Minh"}}'

    router = _StubRouter({"/users/current": _flaky_handler})
    client = WakaTimeClient(_make_config(), transport=router, sleep_fn=lambda _: None, max_retries=1)
    res = client.get_current_user()
    assert res["data"]["timezone"] == "Asia/Ho_Chi_Minh"
    assert attempts["n"] == 2


# ---------------------------------------------------------------------------
# 4. Tool 1: Recent Activity ("What have I been working on?")
# ---------------------------------------------------------------------------


def test_recent_activity_aggregation_and_human_durations() -> None:
    assert format_duration_human(0) == "0m"
    assert format_duration_human(45) == "45s"
    assert format_duration_human(3600) == "1h"
    assert format_duration_human(8100) == "2h 15m"

    summaries = {
        "data": [
            {
                "grand_total": {"total_seconds": 5400},
                "range": {"date": "2026-11-25"},
                "projects": [{"name": "wakatime-cli", "total_seconds": 3600}, {"name": "docs", "total_seconds": 1800}],
                "languages": [{"name": "Go", "total_seconds": 3600}, {"name": "Markdown", "total_seconds": 1800}],
                "editors": [{"name": "VS Code", "total_seconds": 5400}],
                "branches": [{"name": "feat/mcp", "total_seconds": 3600}],
                "categories": [{"name": "Coding", "total_seconds": 5400}],
            },
            {
                "grand_total": {"total_seconds": 0},
                "range": {"date": "2026-11-26"},
                "projects": [],
                "languages": [],
                "editors": [],
                "branches": [],
                "categories": [],
            },
            {
                "grand_total": {"total_seconds": 3600},
                "range": {"date": "2026-11-27"},
                "projects": [{"name": "wakatime-cli", "total_seconds": 3600}],
                "languages": [{"name": "Go", "total_seconds": 3600}],
                "editors": [{"name": "VS Code", "total_seconds": 3600}],
                "branches": [{"name": "feat/mcp", "total_seconds": 3600}],
                "categories": [{"name": "Debugging", "total_seconds": 3600}],
            },
        ]
    }
    report = build_recent_activity_report(summaries, range_label="last_7_days")
    assert report["ok"] is True
    assert report["total_seconds"] == 9000.0
    assert report["total_text"] == "2h 30m"
    assert report["active_days"] == 2
    assert report["daily_average_active_text"] == "1h 15m"
    assert report["projects"][0] == {
        "name": "wakatime-cli",
        "total_seconds": 7200.0,
        "text": "2h",
        "percent": 80.0,
    }
    assert report["languages"][0]["name"] == "Go"


# ---------------------------------------------------------------------------
# 5. Tool 2: Standup Brief + Weekend Fallback ("What should I say in standup?")
# ---------------------------------------------------------------------------


def test_standup_brief_weekend_zero_seconds_falls_back_to_friday() -> None:
    # Monday 2026-11-23: Sunday (11-22) & Saturday (11-21) were 0s; Friday (11-20) had 2h 30m!
    monday = date(2026, 11, 23)
    summaries_payload = {
        "data": [
            {
                "range": {"date": "2026-11-20"},
                "grand_total": {"total_seconds": 9000},
                "projects": [{"name": "wakatime-mcp", "total_seconds": 9000}],
                "languages": [{"name": "Python", "total_seconds": 9000}],
            },
            {"range": {"date": "2026-11-21"}, "grand_total": {"total_seconds": 0}, "projects": []},
            {"range": {"date": "2026-11-22"}, "grand_total": {"total_seconds": 0}, "projects": []},
            {
                "range": {"date": "2026-11-23"},
                "grand_total": {"total_seconds": 2700},
                "projects": [{"name": "wakatime-mcp", "total_seconds": 2700}],
                "languages": [{"name": "Python", "total_seconds": 2700}],
            },
        ]
    }

    def _durations_router(req: urllib.request.Request, _timeout: float) -> tuple[int, dict[str, str], bytes]:
        if "date=2026-11-20" in req.full_url:
            data = [
                {"project": "wakatime-mcp", "branch": "feat/standup", "duration": 5400},
                {"project": "wakatime-mcp", "branch": "fix/auth", "duration": 3600},
            ]
        else:
            data = [{"project": "wakatime-mcp", "branch": "feat/diagnostics", "duration": 2700}]
        return 200, {}, json.dumps({"data": data}).encode("utf-8")

    router = _StubRouter(
        {
            "/users/current/summaries": (200, summaries_payload, {}),
            "/users/current/durations": _durations_router,
        }
    )
    client = WakaTimeClient(_make_config(), transport=router)
    brief = build_standup_brief(client, target_date="yesterday", reference_today=monday)

    assert brief["used_offday_fallback"] is True
    assert brief["requested_date"] == "2026-11-22"
    assert brief["reported_previous_date"] == "2026-11-20"
    assert brief["previous_session"]["total_text"] == "2h 30m"
    assert "wakatime-mcp (feat/standup, fix/auth): 2h 30m" in brief["standup_bullets"]["yesterday"][0]
    assert "wakatime-mcp (feat/diagnostics): 45m" in brief["standup_bullets"]["today"][0]


# ---------------------------------------------------------------------------
# 6. Tool 3: Goals Pace Math ("Am I on track?")
# ---------------------------------------------------------------------------


def test_goals_progress_daily_and_weekly_pace_math() -> None:
    today_dt = date(2026, 11, 26)  # Day 4 of 7 in 2026-11-23..2026-11-29 week
    goals_payload = {
        "data": [
            {
                "id": "g-daily-behind",
                "title": "Code 2 hrs per day",
                "delta": "day",
                "target_direction": "more",
                "is_enabled": True,
                "chart_data": [
                    {
                        "actual_seconds": 3000,
                        "goal_seconds": 7200,
                        "range": {"date": "2026-11-26"},
                    }
                ],
            },
            {
                "id": "g-weekly-ahead",
                "title": "Code 14 hrs per week",
                "delta": "week",
                "target_direction": "more",
                "is_enabled": True,
                "chart_data": [
                    {
                        "actual_seconds": 36000,  # 10h by day 4 (expected 8h) -> ahead!
                        "goal_seconds": 50400,  # 14h
                        "range": {"start": "2026-11-23T00:00:00Z", "end": "2026-11-29T23:59:59Z"},
                    }
                ],
            },
            {
                "id": "g-disabled",
                "title": "Disabled legacy goal",
                "is_enabled": False,
                "chart_data": [],
            },
        ]
    }
    # Live status bar is fresher than chart_data (3600s = 1h vs 3000s cached) -> needs 60m today!
    status_bar = {"data": {"grand_total": {"total_seconds": 3600}}}

    report = build_goals_progress_report(goals_payload, status_bar, reference_today=today_dt)
    assert report["overall_status"] == "behind"
    assert report["goals_count"] == 2
    assert report["behind_count"] == 1
    assert report["ahead_count"] == 1
    assert report["remaining_minutes_needed_today"] == 60

    daily_goal = report["goals"][0]
    assert daily_goal["pace_status"] == "behind"
    assert daily_goal["actual_seconds"] == 3600.0
    assert daily_goal["recommended_minutes_today"] == 60

    weekly_goal = report["goals"][1]
    assert weekly_goal["pace_status"] == "ahead"
    assert weekly_goal["remaining_minutes_in_period"] == 240  # 4h left across remaining 4 days -> 60m/day
    assert weekly_goal["recommended_minutes_today"] == 60


# ---------------------------------------------------------------------------
# 7. Tool 4: Weird-Numbers Diagnostics ("Why is WakaTime showing weird numbers?")
# ---------------------------------------------------------------------------


def test_diagnostics_detects_stale_heartbeat_timezone_machines_unknown_project_and_timeout() -> None:
    now_utc = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)
    user_payload = {
        "data": {
            "timezone": "",
            "last_heartbeat_at": "2026-11-25T06:00:00Z",  # 54h stale!
            "last_plugin_name": "vscode",
            "timeout": 5,  # custom 5m timeout (< 15m default)
            "writes_only": True,
        }
    }
    machines_payload = {
        "data": [
            {"id": "m1", "value": "laptop-win11"},
            {"id": "m2", "value": "wsl-ubuntu-24"},
        ]
    }
    user_agents_payload = {"data": [{"id": "ua1", "value": "wakatime/v1.102 vscode/1.95"}]}
    durations_payload = {
        "data": [
            {"project": "Unknown Project", "branch": "", "duration": 1800},
            {"project": "core-api", "branch": "", "duration": 600},
        ]
    }

    diag = build_diagnostics_report(
        user_payload=user_payload,
        machines_payload=machines_payload,
        user_agents_payload=user_agents_payload,
        durations_payload=durations_payload,
        config=_make_config(),
        date_str="2026-11-27",
        now_utc=now_utc,
    )
    assert diag["status"] == "attention_needed"
    codes = {f["code"] for f in diag["findings"]}
    assert "STALE_LAST_HEARTBEAT" in codes
    assert "TIMEZONE_UNSET_ON_PROFILE" in codes
    assert "NON_DEFAULT_KEYSTROKE_TIMEOUT" in codes
    assert "WRITES_ONLY_ENABLED" in codes
    assert "MULTIPLE_MACHINES_DETECTED" in codes
    assert "UNKNOWN_PROJECT_SLICES" in codes
    assert "UNTRACKED_GIT_BRANCHES" in codes


def test_diagnostics_clean_healthy_profile() -> None:
    now_utc = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)
    cfg = WakaTimeConfig(api_key="waka_healthy_key_1234", cfg_hostname="devbox")
    diag = build_diagnostics_report(
        user_payload={
            "data": {
                "timezone": "Asia/Ho_Chi_Minh",
                "last_heartbeat_at": "2026-11-27T11:45:00Z",
                "timeout": 15,
                "writes_only": False,
            }
        },
        machines_payload={"data": [{"id": "m1", "value": "devbox"}]},
        user_agents_payload={"data": [{"id": "ua1", "value": "vscode"}]},
        durations_payload={"data": [{"project": "wakatime-mcp", "branch": "main", "duration": 3600}]},
        config=cfg,
        date_str="2026-11-27",
        now_utc=now_utc,
    )
    assert diag["status"] == "healthy"
    assert diag["findings_count"] == 0
    assert len(diag["healthy_checks"]) >= 3


# ---------------------------------------------------------------------------
# 8. End-to-End FastMCP Tool Registration & Loopback HTTP Integration Tests
# ---------------------------------------------------------------------------


def test_fastmcp_exposes_exact_four_tools_without_eager_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WAKATIME_API_KEY", raising=False)
    tools = asyncio.run(mcp.list_tools())
    tool_names = {t.name for t in tools}
    assert tool_names == {
        "wakatime_recent_activity",
        "wakatime_standup_brief",
        "wakatime_goals_progress",
        "wakatime_diagnostics",
    }


def test_mcp_tool_wrappers_and_structured_error_envelope() -> None:
    router = _StubRouter(
        {
            "/users/current/summaries": (
                200,
                {
                    "data": [
                        {
                            "range": {"date": "2026-11-27"},
                            "grand_total": {"total_seconds": 1800},
                            "projects": [{"name": "demo", "total_seconds": 1800}],
                            "languages": [{"name": "Python", "total_seconds": 1800}],
                            "editors": [{"name": "Cursor", "total_seconds": 1800}],
                            "branches": [{"name": "main", "total_seconds": 1800}],
                            "categories": [{"name": "Coding", "total_seconds": 1800}],
                        }
                    ]
                },
                {},
            ),
            "/users/current/goals": (200, {"data": []}, {}),
            "/users/current/status_bar/today": (200, {"data": {"grand_total": {"total_seconds": 1800}}}, {}),
            "/users/current/machine_names": (200, {"data": [{"value": "macbook"}]}, {}),
            "/users/current/user_agents": (200, {"data": [{"value": "cursor"}]}, {}),
            "/users/current/durations": (
                200,
                {"data": [{"project": "demo", "branch": "main", "duration": 1800}]},
                {},
            ),
            "/users/current": (
                200,
                {
                    "data": {
                        "timezone": "America/Los_Angeles",
                        "last_heartbeat_at": datetime.now(timezone.utc).isoformat(),
                        "timeout": 15,
                        "writes_only": False,
                    }
                },
                {},
            ),
        }
    )
    set_client_factory(lambda: WakaTimeClient(_make_config(), transport=router))
    try:
        r1 = wakatime_recent_activity(range_str="2026-11-20..2026-11-27", project="demo")
        assert r1["ok"] is True and r1["total_text"] == "30m"

        r2 = wakatime_standup_brief(target_date="2026-11-27")
        assert r2["ok"] is True

        r3 = wakatime_goals_progress()
        assert r3["ok"] is True and r3["overall_status"] == "no_goals_configured"

        r4 = wakatime_diagnostics(date_str="today")
        assert r4["ok"] is True and r4["status"] == "healthy"
    finally:
        set_client_factory(None)


def test_live_loopback_http_server_basic_auth_wire_verification() -> None:
    expected_key = "waka_loopback_wire_key_42"
    expected_auth = "Basic " + base64.b64encode(expected_key.encode("utf-8")).decode("ascii")
    captured_auth: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            captured_auth.append(self.headers.get("Authorization", ""))
            body = json.dumps({"data": {"grand_total": {"total_seconds": 4200}}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cfg = WakaTimeConfig(api_key=expected_key, api_url=f"http://127.0.0.1:{port}/api/v1", timeout_seconds=5.0)
        client = WakaTimeClient(cfg)
        payload = client.get_status_bar_today()
        assert payload["data"]["grand_total"]["total_seconds"] == 4200
        assert captured_auth == [expected_auth]
    finally:
        server.shutdown()
        server.server_close()


def test_unexpanded_user_config_placeholder_falls_back_or_errors_lazily(tmp_path: Path) -> None:
    cfg_file = tmp_path / ".wakatime.cfg"
    cfg_file.write_text("[settings]\napi_key = waka_cfg_fallback_key_8888\n", encoding="utf-8")
    cfg = load_wakatime_config(
        env={"WAKATIME_API_KEY": "${user_config.wakatime_api_key}"},
        config_path=cfg_file,
    )
    assert cfg.source == "wakatime_cfg"
    assert cfg.api_key == "waka_cfg_fallback_key_8888"

    with pytest.raises(WakaTimeConfigError, match="Missing WakaTime API key"):
        load_wakatime_config(
            env={"WAKATIME_API_KEY": "${user_config.wakatime_api_key}"},
            config_path=tmp_path / "missing.cfg",
        )


def test_launcher_python_S_zero_env_and_lazy_validation(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    launcher = root / "wakatime_mcp_launcher.py"
    payload = (
        "\n".join(
            [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {},
                            "clientInfo": {"name": "probe", "version": "1.0"},
                        },
                    }
                ),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "wakatime_goals_progress", "arguments": {}},
                    }
                ),
            ]
        )
        + "\n"
    )
    clean_env = {
        "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
        "PATH": os.path.dirname(sys.executable),
        "PYTHONDONTWRITEBYTECODE": "1",
        "WAKATIME_API_KEY": "${user_config.wakatime_api_key}",
        "WAKATIME_CONFIG": str(tmp_path / "nonexistent.cfg"),
    }
    proc = subprocess.run(
        [sys.executable, "-S", "-B", str(launcher)],
        input=payload,
        text=True,
        capture_output=True,
        cwd=str(tmp_path),
        env=clean_env,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    frames = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert len(frames) == 3
    assert frames[0]["result"]["serverInfo"]["version"] == "0.1.2"
    assert len(frames[1]["result"]["tools"]) == 4
    assert frames[2]["result"]["isError"] is True
    assert frames[2]["result"]["structuredContent"]["error"]["code"] == "config_error"


def test_prompts_list_and_get_stdio_and_fastmcp() -> None:
    from wakatime_mcp.server import WakaTimeStdioServer

    prompts = asyncio.run(mcp.list_prompts())
    assert {p.name for p in prompts} == {
        "generate-async-standup-report",
        "audit-weekly-deep-work-pace",
    }
    got = asyncio.run(
        mcp.get_prompt("generate-async-standup-report", {"target_date": "yesterday", "project": "wakatime-mcp"})
    )
    assert "wakatime_standup_brief" in got.messages[0].content.text

    srv = WakaTimeStdioServer()
    plist = srv.handle_message({"jsonrpc": "2.0", "id": 20, "method": "prompts/list", "params": {}})
    assert plist is not None
    assert [p["name"] for p in plist["result"]["prompts"]] == [
        "generate-async-standup-report",
        "audit-weekly-deep-work-pace",
    ]
    pget = srv.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 21,
            "method": "prompts/get",
            "params": {"name": "audit-weekly-deep-work-pace", "arguments": {"range_str": "last_14_days"}},
        }
    )
    assert pget is not None
    assert "last_14_days" in pget["result"]["messages"][0]["content"]["text"]
    perr = srv.handle_message(
        {"jsonrpc": "2.0", "id": 22, "method": "prompts/get", "params": {"name": "nonexistent", "arguments": {}}}
    )
    assert perr is not None and perr["error"]["code"] == -32602


def test_unpacked_mcpb_v03_bundle_external_cwd_wiped_env_under_150ms() -> None:
    import os
    import shutil
    import struct
    import subprocess
    import sys
    import tempfile
    import time
    import zipfile

    root = Path(__file__).resolve().parents[1]
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == "0.3"
    assert manifest["icon"] == "icon.png"
    assert manifest["user_config"]["wakatime_api_key"]["required"] is False

    icon_bytes = (root / "icon.png").read_bytes()
    assert icon_bytes[:8] == b"\x89PNG\r\n\x1a\n" and len(icon_bytes) > 2048
    assert struct.unpack(">IIBB", icon_bytes[16:26]) == (256, 256, 8, 6)

    ext_base = Path(tempfile.mkdtemp(prefix="wakatime_mcpb_ext_"))
    try:
        bundle_zip = ext_base / "wakatime-mcp.mcpb"
        with zipfile.ZipFile(bundle_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel in (
                "manifest.json",
                "icon.png",
                "wakatime_mcp_launcher.py",
                "pyproject.toml",
                "README.md",
                "LICENSE",
                "src/wakatime_mcp/__init__.py",
                "src/wakatime_mcp/__main__.py",
                "src/wakatime_mcp/analytics.py",
                "src/wakatime_mcp/client.py",
                "src/wakatime_mcp/config.py",
                "src/wakatime_mcp/py.typed",
                "src/wakatime_mcp/server.py",
            ):
                zf.write(root / rel, arcname=rel)
        unpack_dir = ext_base / "unpacked"
        with zipfile.ZipFile(bundle_zip, "r") as zf:
            zf.extractall(unpack_dir)

        wiped_env = {
            "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
            "PATH": os.path.dirname(sys.executable),
            "PYTHONDONTWRITEBYTECODE": "1",
            "WAKATIME_API_KEY": "${user_config.wakatime_api_key}",
            "WAKATIME_CONFIG": str(ext_base / "missing.cfg"),
        }
        for lib_key in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
            if lib_key in os.environ:
                wiped_env[lib_key] = os.environ[lib_key]
        req_lines = (
            "\n".join(
                [
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "clientInfo": {"name": "claude-desktop", "version": "1.0"},
                            },
                        }
                    ),
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                    json.dumps({"jsonrpc": "2.0", "id": 3, "method": "prompts/list", "params": {}}),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 4,
                            "method": "prompts/get",
                            "params": {
                                "name": "generate-async-standup-report",
                                "arguments": {"target_date": "yesterday"},
                            },
                        }
                    ),
                ]
            )
            + "\n"
        )
        proc_manifest = subprocess.run(
            [sys.executable, "-B", str(unpack_dir / "wakatime_mcp_launcher.py")],
            input=req_lines,
            text=True,
            capture_output=True,
            cwd=tempfile.gettempdir(),
            env=wiped_env,
            timeout=10,
        )
        assert proc_manifest.returncode == 0, proc_manifest.stderr
        best_ms = 9999.0
        proc = proc_manifest
        for _ in range(3):
            t0 = time.perf_counter()
            proc = subprocess.run(
                [sys.executable, "-S", "-B", str(unpack_dir / "wakatime_mcp_launcher.py")],
                input=req_lines,
                text=True,
                capture_output=True,
                cwd=tempfile.gettempdir(),
                env=wiped_env,
                timeout=10,
            )
            best_ms = min(best_ms, (time.perf_counter() - t0) * 1000.0)
        assert proc.returncode == 0, proc.stderr
        assert best_ms < 150.0, f"Boot exceeded 150ms: {best_ms:.2f}ms"
        frames = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        assert len(frames) == 4
        assert frames[0]["result"]["serverInfo"]["version"] == "0.1.2"
        assert len(frames[1]["result"]["tools"]) == 4
        assert len(frames[2]["result"]["prompts"]) == 2
        assert "wakatime_standup_brief" in frames[3]["result"]["messages"][0]["content"]["text"]
    finally:
        shutil.rmtree(ext_base, ignore_errors=True)

