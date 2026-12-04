"""Configuration loader and secret redaction for WakaTime MCP (`~/.wakatime.cfg` + env)."""

from __future__ import annotations

import base64
import configparser
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_API_URL = "https://api.wakatime.com/api/v1"
DEFAULT_HTTP_TIMEOUT_SECONDS = 20.0

_LOCAL_CLEARTEXT_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_HEARTBEAT_PATH_SUFFIXES = (
    "/users/current/heartbeats.bulk",
    "/users/current/heartbeats",
    "/heartbeats.bulk",
    "/heartbeats",
)

_WAKA_TOKEN_RE = re.compile(r"waka_[A-Za-z0-9_-]{6,}")
_AUTH_SCHEME_RE = re.compile(r"\b(Basic|Bearer)\s+[A-Za-z0-9._+/=-]{6,}", re.IGNORECASE)
_QUERY_API_KEY_RE = re.compile(r"(api_key=)[^&\s\"']+", re.IGNORECASE)
_INI_API_KEY_RE = re.compile(r"(api_?key\s*=\s*)[^\r\n\"']+", re.IGNORECASE)


class WakaTimeConfigError(ValueError):
    """Raised when WakaTime credentials or API URL configuration are missing or unsafe."""

    def __init__(self, message: str, *, extra_secrets: Iterable[str] = ()) -> None:
        clean = redact_secrets(message, extra_secrets=extra_secrets)
        super().__init__(clean)
        self.message = clean


def redact_secrets(text: str, *, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub WakaTime API keys, base64 Basic tokens, and query keys from any string."""
    if not text:
        return text
    sanitized = str(text)
    for raw_secret in extra_secrets:
        secret = (raw_secret or "").strip()
        if len(secret) >= 4:
            sanitized = sanitized.replace(secret, "<REDACTED>")
            encoded = base64.b64encode(secret.encode("utf-8")).decode("ascii")
            if len(encoded) >= 4:
                sanitized = sanitized.replace(encoded, "<REDACTED_B64>")
    sanitized = _WAKA_TOKEN_RE.sub("waka_<REDACTED>", sanitized)
    sanitized = _AUTH_SCHEME_RE.sub(r"\1 <REDACTED>", sanitized)
    sanitized = _QUERY_API_KEY_RE.sub(r"\1<REDACTED>", sanitized)
    sanitized = _INI_API_KEY_RE.sub(r"\1<REDACTED>", sanitized)
    return sanitized


def _strip_wrapping_quotes(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {'"', "'"}:
        return cleaned[1:-1].strip()
    return cleaned


def _clean_env_placeholder(value: str | None) -> str:
    """Strip quotes and treat unexpanded ``${user_config.*}`` templates as empty."""
    cleaned = _strip_wrapping_quotes(value or "")
    if not cleaned or cleaned.startswith("${user_config.") or (cleaned.startswith("${") and cleaned.endswith("}")):
        return ""
    return cleaned


def normalize_api_url(raw_url: str | None, *, allow_insecure_http: bool = False) -> str:
    """Normalize WakaTime API v1 base URL and enforce TLS on non-loopback hosts."""
    candidate = _strip_wrapping_quotes(raw_url or "") or DEFAULT_API_URL
    candidate = candidate.rstrip("/")

    lowered = candidate.lower()
    for suffix in _HEARTBEAT_PATH_SUFFIXES:
        if lowered.endswith(suffix):
            candidate = candidate[: -len(suffix)].rstrip("/")
            break

    parsed = urlparse(candidate)
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").lower()
    if scheme not in {"https", "http"} or not hostname:
        raise WakaTimeConfigError(
            f"Invalid WakaTime api_url {candidate!r}: expected an https:// URL (or localhost http://)."
        )
    if scheme == "http" and not allow_insecure_http and hostname not in _LOCAL_CLEARTEXT_HOSTS:
        raise WakaTimeConfigError(
            f"Refusing cleartext http:// WakaTime api_url for remote host {hostname!r}; "
            "use https:// or set WAKATIME_ALLOW_INSECURE_HTTP=1 for trusted local tunnels."
        )
    return candidate


@dataclass(frozen=True)
class WakaTimeConfig:
    """Resolved personal WakaTime configuration with leak-safe string representations."""

    api_key: str
    api_url: str = DEFAULT_API_URL
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS
    cfg_hostname: str | None = None
    cfg_http_timeout: int | None = None
    source: str = "env"
    config_path: str | None = None

    def basic_auth_header(self) -> str:
        """Encode raw `waka_...` or legacy UUID key per WakaTime HTTP Basic Auth spec."""
        token_b64 = base64.b64encode(self.api_key.encode("utf-8")).decode("ascii")
        return f"Basic {token_b64}"

    def __repr__(self) -> str:
        return (
            f"WakaTimeConfig(api_key='<REDACTED>', api_url={self.api_url!r}, "
            f"timeout_seconds={self.timeout_seconds!r}, source={self.source!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


def resolve_config_path(
    env: Mapping[str, str] | None = None,
    home_dir: Path | None = None,
) -> Path:
    """Locate `.wakatime.cfg` honoring `WAKATIME_CONFIG` and `WAKATIME_HOME`."""
    env_map = env if env is not None else os.environ
    explicit_cfg = _clean_env_placeholder(env_map.get("WAKATIME_CONFIG"))
    if explicit_cfg:
        return Path(explicit_cfg).expanduser()

    waka_home = _clean_env_placeholder(env_map.get("WAKATIME_HOME"))
    if waka_home:
        return Path(waka_home).expanduser() / ".wakatime.cfg"

    base_home = home_dir if home_dir is not None else Path.home()
    return base_home / ".wakatime.cfg"


def _parse_cfg_settings(cfg_path: Path) -> dict[str, str]:
    if not cfg_path.is_file():
        return {}
    parser = configparser.RawConfigParser(strict=False, inline_comment_prefixes=("#", ";"))
    try:
        content = cfg_path.read_text(encoding="utf-8-sig")
        parser.read_string(content, source=str(cfg_path))
    except (OSError, configparser.Error) as exc:
        raise WakaTimeConfigError(f"Failed to parse {cfg_path}: {exc}") from exc

    if not parser.has_section("settings"):
        return {}
    return {k.strip().lower(): _strip_wrapping_quotes(v) for k, v in parser.items("settings") if v is not None}


def load_wakatime_config(
    *,
    env: Mapping[str, str] | None = None,
    config_path: Path | None = None,
    home_dir: Path | None = None,
) -> WakaTimeConfig:
    """Load WakaTime credentials from `WAKATIME_API_KEY` env var or `~/.wakatime.cfg`."""
    env_map = env if env is not None else os.environ
    resolved_path = config_path if config_path is not None else resolve_config_path(env_map, home_dir)
    cfg_settings = _parse_cfg_settings(resolved_path)

    env_key = _clean_env_placeholder(env_map.get("WAKATIME_API_KEY"))
    cfg_key = cfg_settings.get("api_key") or cfg_settings.get("apikey") or ""
    api_key = env_key or cfg_key
    if not api_key:
        raise WakaTimeConfigError(
            "Missing WakaTime API key. Set WAKATIME_API_KEY or configure [settings] api_key in ~/.wakatime.cfg."
        )

    source = "env" if env_key else "wakatime_cfg"
    raw_url = _clean_env_placeholder(env_map.get("WAKATIME_API_URL")) or cfg_settings.get("api_url") or DEFAULT_API_URL
    allow_http = _clean_env_placeholder(env_map.get("WAKATIME_ALLOW_INSECURE_HTTP")).lower() in {"1", "true", "yes"}
    api_url = normalize_api_url(raw_url, allow_insecure_http=allow_http)

    cfg_http_timeout: int | None = None
    raw_cfg_timeout = cfg_settings.get("timeout")
    if raw_cfg_timeout:
        try:
            parsed_timeout = int(raw_cfg_timeout)
            if parsed_timeout > 0:
                cfg_http_timeout = parsed_timeout
        except ValueError:
            cfg_http_timeout = None

    timeout_seconds = DEFAULT_HTTP_TIMEOUT_SECONDS
    raw_env_timeout = _clean_env_placeholder(env_map.get("WAKATIME_HTTP_TIMEOUT"))
    if raw_env_timeout:
        try:
            timeout_seconds = max(1.0, float(raw_env_timeout))
        except ValueError:
            timeout_seconds = DEFAULT_HTTP_TIMEOUT_SECONDS
    elif cfg_http_timeout is not None:
        timeout_seconds = float(max(5, min(cfg_http_timeout, 120)))

    cfg_hostname = (cfg_settings.get("hostname") or "").strip() or None
    return WakaTimeConfig(
        api_key=api_key,
        api_url=api_url,
        timeout_seconds=timeout_seconds,
        cfg_hostname=cfg_hostname,
        cfg_http_timeout=cfg_http_timeout,
        source=source,
        config_path=str(resolved_path) if resolved_path.is_file() else None,
    )
