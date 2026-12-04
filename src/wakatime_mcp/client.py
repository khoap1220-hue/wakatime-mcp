"""Read-only WakaTime REST API v1 client with secret-safe errors and retry handling."""

from __future__ import annotations

import http.client
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

from .config import WakaTimeConfig, WakaTimeConfigError, load_wakatime_config, redact_secrets

USER_AGENT = "wakatime-mcp/0.1.1 (+https://github.com/khoap1220-hue/wakatime-mcp)"
MAX_RETRY_AFTER_SECONDS = 60
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

TransportCallable = Callable[[urllib.request.Request, float], tuple[int, Mapping[str, str], bytes]]
_NETWORK_ERRORS = (
    TimeoutError,
    socket.timeout,
    urllib.error.URLError,
    http.client.HTTPException,
    OSError,
)


class WakaTimeError(Exception):
    """Structured, secret-redacted error returned by WakaTime API operations."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "api_error",
        status_code: int | None = None,
        endpoint: str | None = None,
        retry_after_seconds: int | None = None,
        extra_secrets: tuple[str, ...] = (),
    ) -> None:
        clean_message = redact_secrets(message, extra_secrets=extra_secrets)
        clean_endpoint = redact_secrets(endpoint or "", extra_secrets=extra_secrets) or None
        super().__init__(clean_message)
        self.code = code
        self.message = clean_message
        self.status_code = status_code
        self.endpoint = clean_endpoint
        self.retry_after_seconds = retry_after_seconds

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
        }
        if self.status_code is not None:
            payload["status_code"] = self.status_code
        if self.endpoint is not None:
            payload["endpoint"] = self.endpoint
        if self.retry_after_seconds is not None:
            payload["retry_after_seconds"] = self.retry_after_seconds
        return payload

    def __repr__(self) -> str:
        return f"WakaTimeError(code={self.code!r}, status_code={self.status_code!r}, message={self.message!r})"


def _default_transport(req: urllib.request.Request, timeout: float) -> tuple[int, Mapping[str, str], bytes]:
    host = (urllib.parse.urlparse(req.full_url).hostname or "").lower()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if host in _LOOPBACK_HOSTS
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return status, headers, resp.read()
    except urllib.error.HTTPError as exc:
        headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        body = exc.read() if exc.fp is not None else b""
        return int(exc.code), headers, body


def _parse_retry_after(headers: Mapping[str, str]) -> int | None:
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if not raw:
        return None
    try:
        parsed = int(str(raw).strip())
        return max(1, min(parsed, MAX_RETRY_AFTER_SECONDS))
    except ValueError:
        return None


def _extract_api_error_detail(raw_body: bytes) -> str:
    if not raw_body:
        return ""
    text = raw_body.decode("utf-8", errors="replace").strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        return text[:240]
    if isinstance(parsed, dict):
        if isinstance(parsed.get("error"), str):
            return parsed["error"]
        if isinstance(parsed.get("errors"), list) and parsed["errors"]:
            return "; ".join(str(item) for item in parsed["errors"][:3])
        if isinstance(parsed.get("message"), str):
            return parsed["message"]
    return text[:240]


class WakaTimeClient:
    """Minimal read-only client for WakaTime REST API v1 `/users/current/*` endpoints."""

    def __init__(
        self,
        config: WakaTimeConfig | None = None,
        *,
        transport: TransportCallable | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_retries: int = 1,
    ) -> None:
        try:
            self.config = config if config is not None else load_wakatime_config()
        except WakaTimeConfigError as exc:
            raise WakaTimeError(str(exc), code="config_error") from exc
        self._transport = transport or _default_transport
        self._sleep = sleep_fn
        self._max_retries = max(0, int(max_retries))

    def _secrets(self) -> tuple[str, ...]:
        return (self.config.api_key,)

    def _build_url(self, path: str, params: Mapping[str, Any] | None = None) -> str:
        rel_path = "/" + path.lstrip("/")
        base = f"{self.config.api_url}{rel_path}"
        if not params:
            return base
        clean_items: list[tuple[str, str]] = []
        for key, val in params.items():
            if val is None:
                continue
            if isinstance(val, bool):
                clean_items.append((key, "true" if val else "false"))
            else:
                text = str(val).strip()
                if text != "":
                    clean_items.append((key, text))
        if not clean_items:
            return base
        return f"{base}?{urllib.parse.urlencode(clean_items)}"

    def _classify_http_error(
        self,
        status: int,
        headers: Mapping[str, str],
        raw_body: bytes,
        endpoint: str,
    ) -> WakaTimeError:
        detail = _extract_api_error_detail(raw_body)
        suffix = f": {detail}" if detail else ""
        if status == 401:
            return WakaTimeError(
                f"WakaTime authentication failed (HTTP 401){suffix}. "
                "Verify WAKATIME_API_KEY or [settings] api_key in ~/.wakatime.cfg.",
                code="auth_error",
                status_code=401,
                endpoint=endpoint,
                extra_secrets=self._secrets(),
            )
        if status == 403:
            return WakaTimeError(
                f"WakaTime access forbidden (HTTP 403){suffix}.",
                code="forbidden",
                status_code=403,
                endpoint=endpoint,
                extra_secrets=self._secrets(),
            )
        if status == 404:
            return WakaTimeError(
                f"WakaTime resource not found (HTTP 404){suffix}.",
                code="not_found",
                status_code=404,
                endpoint=endpoint,
                extra_secrets=self._secrets(),
            )
        if status == 429:
            retry_after = _parse_retry_after(headers)
            return WakaTimeError(
                f"WakaTime API rate limit exceeded (HTTP 429){suffix}.",
                code="rate_limited",
                status_code=429,
                endpoint=endpoint,
                retry_after_seconds=retry_after,
                extra_secrets=self._secrets(),
            )
        return WakaTimeError(
            f"WakaTime API returned HTTP {status}{suffix}.",
            code="http_error",
            status_code=status,
            endpoint=endpoint,
            extra_secrets=self._secrets(),
        )

    def get_json(self, path: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Perform an authenticated GET request and decode a JSON object response."""
        url = self._build_url(path, params)
        headers = {
            "Accept": "application/json",
            "Authorization": self.config.basic_auth_header(),
            "User-Agent": USER_AGENT,
        }
        attempt = 0
        while True:
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                status, resp_headers, raw_body = self._transport(req, self.config.timeout_seconds)
            except _NETWORK_ERRORS as exc:
                is_timeout = isinstance(exc, (TimeoutError, socket.timeout)) or (
                    isinstance(exc, urllib.error.URLError)
                    and isinstance(exc.reason, (TimeoutError, socket.timeout))
                )
                if attempt < self._max_retries:
                    attempt += 1
                    self._sleep(0.25 * attempt)
                    continue
                err_code = "timeout_error" if is_timeout else "network_error"
                raise WakaTimeError(
                    f"Failed to reach WakaTime API ({err_code}): {exc}",
                    code=err_code,
                    endpoint=path,
                    extra_secrets=self._secrets(),
                ) from exc

            if 200 <= status < 300:
                try:
                    decoded = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise WakaTimeError(
                        "Invalid JSON payload returned by WakaTime API.",
                        code="invalid_json",
                        status_code=status,
                        endpoint=path,
                        extra_secrets=self._secrets(),
                    ) from exc
                if not isinstance(decoded, dict):
                    return {"data": decoded}
                return decoded

            if status in {502, 503, 504} and attempt < self._max_retries:
                attempt += 1
                self._sleep(0.25 * attempt)
                continue

            raise self._classify_http_error(status, resp_headers, raw_body, path)

    def get_summaries(
        self,
        *,
        start: str | None = None,
        end: str | None = None,
        range_str: str | None = None,
        project: str | None = None,
        branches: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"project": project, "branches": branches}
        if start and end:
            params["start"] = start
            params["end"] = end
        elif range_str:
            params["range"] = range_str
        else:
            params["range"] = "last_7_days"
        return self.get_json("/users/current/summaries", params)

    def get_durations(
        self,
        *,
        date_str: str,
        project: str | None = None,
        branches: str | None = None,
    ) -> dict[str, Any]:
        return self.get_json(
            "/users/current/durations",
            {"date": date_str, "project": project, "branches": branches},
        )

    def get_goals(self) -> dict[str, Any]:
        return self.get_json("/users/current/goals")

    def get_status_bar_today(self) -> dict[str, Any]:
        return self.get_json("/users/current/status_bar/today")

    def get_current_user(self) -> dict[str, Any]:
        return self.get_json("/users/current")

    def get_machine_names(self) -> dict[str, Any]:
        return self.get_json("/users/current/machine_names")

    def get_user_agents(self) -> dict[str, Any]:
        return self.get_json("/users/current/user_agents")
