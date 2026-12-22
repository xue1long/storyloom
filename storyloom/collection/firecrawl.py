"""Firecrawl FX1 thin adapter (standard library only, no network at import time).

Ported from the legacy offline NML Firecrawl adapter. All validation and
failure-classification semantics are preserved: the adapter only talks to a
loopback HTTP endpoint, never requests a cloud service, rejects redirects and
returns safe, body-free error reasons.
"""
from __future__ import annotations

import ipaddress
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

FIRECRAWL_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
FIRECRAWL_MIN_VISIBLE_CHARS = 10
FIRECRAWL_MAX_BODY_LIMIT = 2_000_000
FIRECRAWL_RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504}
FIRECRAWL_NAV_WORDS = {
    "home", "menu", "login", "log in", "sign in", "register", "next", "previous", "prev",
    "contents", "navigation", "skip to content", "首页", "登录", "注册", "导航", "目录", "菜单", "下一页", "上一页", "返回",
}
PINNED_UPSTREAM_VERSION = "firecrawl-local 0.1.1 (firecrawl tag v2.11.984, commit 9d4422dcd4fd8894a565bffa9d9dfecc3dff73c0)"


class FirecrawlError(ValueError):
    """Safe, body-free failure classification for the Firecrawl thin adapter."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def default_firecrawl_config() -> dict[str, Any]:
    return {
        "provider": "firecrawl",
        "enabled": False,
        "base_url": "http://127.0.0.1:3002",
        "mode": "local_only",
        "allow_cloud": False,
        "cloud_fallback": False,
        "timeout_seconds": 30,
        "max_attempts": 2,
        "retry_backoff_seconds": 0.2,
        "max_body_bytes": FIRECRAWL_MAX_BODY_LIMIT,
        "allowed_hosts": [],
        "allowed_path_prefixes": [],
        "allow_subdomains": False,
        "upstream_version": "unknown",
        "pinned_upstream_version": PINNED_UPSTREAM_VERSION,
    }


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def normalize_firecrawl_config(raw: Any) -> dict[str, Any]:
    """Return a complete Firecrawl config dict with safe defaults filled in.

    Never mutates ``raw``. Unknown or wrongly typed values fall back to the
    disabled, local-only defaults so a malformed config can never enable a
    cloud capability or a less restrictive setting.
    """
    base = default_firecrawl_config()
    if not isinstance(raw, dict):
        return base
    out = dict(base)
    out["enabled"] = raw.get("enabled") is True
    provider = raw.get("provider")
    if isinstance(provider, str) and provider.strip():
        out["provider"] = provider
    base_url = raw.get("base_url")
    if isinstance(base_url, str) and base_url.strip():
        out["base_url"] = base_url.strip()
    mode = raw.get("mode")
    if isinstance(mode, str) and mode:
        out["mode"] = mode
    for flag in ("allow_cloud", "cloud_fallback", "allow_subdomains"):
        value = raw.get(flag)
        if isinstance(value, bool):
            out[flag] = value
    timeout = raw.get("timeout_seconds")
    if _is_number(timeout) and timeout > 0:
        out["timeout_seconds"] = timeout
    attempts = raw.get("max_attempts")
    if isinstance(attempts, int) and not isinstance(attempts, bool) and attempts >= 1:
        out["max_attempts"] = attempts
    backoff = raw.get("retry_backoff_seconds")
    if _is_number(backoff) and backoff >= 0:
        out["retry_backoff_seconds"] = backoff
    max_bytes = raw.get("max_body_bytes")
    if isinstance(max_bytes, int) and not isinstance(max_bytes, bool) and max_bytes >= 1:
        out["max_body_bytes"] = max_bytes
    hosts = raw.get("allowed_hosts")
    if isinstance(hosts, list):
        out["allowed_hosts"] = [item for item in hosts if isinstance(item, str)]
    prefixes = raw.get("allowed_path_prefixes")
    if isinstance(prefixes, list):
        out["allowed_path_prefixes"] = [item for item in prefixes if isinstance(item, str)]
    upstream = raw.get("upstream_version")
    if isinstance(upstream, str) and upstream.strip():
        out["upstream_version"] = upstream.strip()
    pinned = raw.get("pinned_upstream_version")
    if isinstance(pinned, str):
        out["pinned_upstream_version"] = pinned
    return out


def firecrawl_upstream_version(config: dict[str, Any]) -> str:
    value = config.get("upstream_version") if isinstance(config, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else "unknown"


def firecrawl_effective_max_bytes(config: dict[str, Any]) -> int:
    value = config.get("max_body_bytes", FIRECRAWL_MAX_BODY_LIMIT) if isinstance(config, dict) else FIRECRAWL_MAX_BODY_LIMIT
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise FirecrawlError("config_error")
    return min(value, FIRECRAWL_MAX_BODY_LIMIT)


def firecrawl_positive_number(value: Any, default: float, maximum: float) -> float:
    if value is None:
        value = default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FirecrawlError("config_error")
    if value <= 0:
        raise FirecrawlError("config_error")
    return float(min(value, maximum))


def validate_firecrawl_base_url(base_url: Any) -> str:
    if not isinstance(base_url, str) or not base_url.strip():
        raise FirecrawlError("config_error")
    try:
        parsed = urllib.parse.urlsplit(base_url.strip())
        port = parsed.port
    except ValueError:
        raise FirecrawlError("base_url_blocked") from None
    if parsed.scheme != "http" or parsed.username is not None or parsed.password is not None or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise FirecrawlError("base_url_blocked")
    hostname = (parsed.hostname or "").casefold()
    if hostname not in FIRECRAWL_LOOPBACK_HOSTS or port is None or not (1 <= port <= 65535):
        raise FirecrawlError("base_url_blocked")
    host = "[" + hostname + "]" if ":" in hostname else hostname
    return "http://" + host + ":" + str(port)


def _firecrawl_url_has_dot_segment(resource: str) -> bool:
    for segment in re.split(r"[/\\]", resource):
        normalized = segment.casefold().replace("%2e", ".")
        if normalized in {".", ".."}:
            return True
    return False


def validate_firecrawl_target_url(url: Any, config: dict[str, Any]) -> str:
    if not isinstance(url, str) or not url or url != url.strip() or re.search(r"[\x00-\x1f\x7f\s]", url):
        raise FirecrawlError("target_url_blocked")
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        raise FirecrawlError("target_url_blocked") from None
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None or port not in {None, 443} or parsed.fragment:
        raise FirecrawlError("target_url_blocked")
    if _firecrawl_url_has_dot_segment(parsed.path or "/"):
        raise FirecrawlError("target_url_blocked")
    hostname = parsed.hostname.casefold()
    if hostname.endswith(".") or hostname == "localhost" or hostname.endswith((".localhost", ".local", ".internal")):
        raise FirecrawlError("target_url_blocked")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", hostname):
        raise FirecrawlError("target_url_blocked")
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        raise FirecrawlError("target_url_blocked")
    allowed_hosts = config.get("allowed_hosts", [])
    if not isinstance(allowed_hosts, list) or not allowed_hosts:
        raise FirecrawlError("target_url_blocked")
    normalized_hosts = set()
    for domain in allowed_hosts:
        if not isinstance(domain, str):
            raise FirecrawlError("config_error")
        domain = domain.strip().rstrip(".").casefold()
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", domain):
            raise FirecrawlError("config_error")
        try:
            ipaddress.ip_address(domain)
        except ValueError:
            normalized_hosts.add(domain)
        else:
            raise FirecrawlError("config_error")
    allow_subdomains = config.get("allow_subdomains", False)
    if not isinstance(allow_subdomains, bool):
        raise FirecrawlError("config_error")
    host_ok = hostname in normalized_hosts or (allow_subdomains and any(hostname.endswith("." + domain) for domain in normalized_hosts))
    if not host_ok:
        raise FirecrawlError("target_url_blocked")
    prefixes = config.get("allowed_path_prefixes", [])
    if not isinstance(prefixes, list):
        raise FirecrawlError("config_error")
    if prefixes:
        path = parsed.path or "/"
        matched = False
        for prefix in prefixes:
            if not isinstance(prefix, str) or not prefix.startswith("/") or any(ch in prefix for ch in "?#\\") or _firecrawl_url_has_dot_segment(prefix):
                raise FirecrawlError("config_error")
            if prefix == "/" or path == prefix.rstrip("/") or path.startswith(prefix if prefix.endswith("/") else prefix + "/"):
                matched = True
                break
        if not matched:
            raise FirecrawlError("target_url_blocked")
    return url


def _firecrawl_safe_warning(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", "".join(ch for ch in value if ch >= " " or ch in "\t\n\r")).strip()[:300]


def _firecrawl_is_nav_only(text: str, visible_chars: int) -> bool:
    if visible_chars >= 300:
        return False
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return True
    nav_like = 0
    for line in lines:
        without_links = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", line)
        clean = re.sub(r"^[#>*\-\s]+", "", without_links).strip()
        clean_lower = clean.casefold()
        if re.fullmatch(r"\[[^\]]*\]\([^)]*\)", line) or re.fullmatch(r"(?:[-*]\s*)?(?:\[[^\]]*\]\([^)]*\)[\s|/>\-]*)+", line):
            nav_like += 1
        elif not clean or re.fullmatch(r"[|/>\-—–·\s]+", clean):
            nav_like += 1
        elif clean_lower in FIRECRAWL_NAV_WORDS or (len(clean) <= 8 and any(word in clean_lower for word in FIRECRAWL_NAV_WORDS)):
            nav_like += 1
    return nav_like == len(lines)


def _anchors_for(text: str) -> list[dict[str, str]]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    chunks = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n\s*\n", normalized) if p.strip()]
    return [{"anchor": f"p{i:04d}"} for i, _ in enumerate(chunks, 1)]


def parse_firecrawl_response(payload: Any, approved_url: str, max_bytes: int, config: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise FirecrawlError("invalid_response")
    success = payload.get("success")
    if success is False:
        raise FirecrawlError("api_error")
    if success is not True:
        raise FirecrawlError("invalid_response")
    doc = payload.get("data")
    if not isinstance(doc, dict):
        raise FirecrawlError("invalid_response")
    metadata = doc.get("metadata")
    if not isinstance(metadata, dict):
        raise FirecrawlError("invalid_response")
    if doc.get("blocked") is True:
        raise FirecrawlError("upstream_blocked")
    source = doc.get("source")
    if source == "local":
        execution_mode = "local"
    elif source in (None, ""):
        execution_mode = "unknown"
    else:
        raise FirecrawlError("cloud_fallback_blocked")
    if metadata.get("error"):
        raise FirecrawlError("content_error")
    target_status = metadata.get("statusCode")
    if isinstance(target_status, bool) or not isinstance(target_status, int) or not (100 <= target_status <= 599):
        raise FirecrawlError("invalid_response")
    resolved_url = metadata.get("url")
    if not isinstance(resolved_url, str) or not resolved_url.strip():
        raise FirecrawlError("invalid_response")
    if target_status == 304:
        raise FirecrawlError("target_status=304")
    if 300 <= target_status < 400:
        raise FirecrawlError("redirect_blocked")
    if not (200 <= target_status < 300):
        raise FirecrawlError("target_status=" + str(target_status))
    if resolved_url != approved_url:
        raise FirecrawlError("redirect_blocked")
    warnings: list[str] = []
    raw_warning = doc.get("warning")
    if isinstance(raw_warning, str):
        warning = _firecrawl_safe_warning(raw_warning)
        if warning:
            warnings.append(warning)
    elif isinstance(raw_warning, list):
        warnings.extend(w for w in (_firecrawl_safe_warning(item) for item in raw_warning) if w)
    warning_text = " ".join(warnings).casefold()
    if any(marker in warning_text for marker in ("probably incomplete", "no ocr", "text is missing", "truncated", "cut short", "could not render")):
        raise FirecrawlError("incomplete_content")
    if doc.get("truncated") is True or metadata.get("truncated") is True:
        raise FirecrawlError("truncated_content")
    markdown = doc.get("markdown")
    if not isinstance(markdown, str):
        raise FirecrawlError("invalid_response")
    normalized = markdown.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not normalized.strip():
        raise FirecrawlError("empty_content")
    if len(normalized.encode("utf-8")) > max_bytes:
        raise FirecrawlError("content_too_large")
    stripped = normalized.lstrip()
    if re.match(r"(?is)^(?:<!doctype\s+html\b|<html\b)", stripped):
        raise FirecrawlError("unexpected_content")
    if stripped.startswith("{"):
        try:
            unexpected = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            unexpected = None
        if isinstance(unexpected, dict) and ("error" in unexpected or unexpected.get("success") is False):
            raise FirecrawlError("invalid_response")
    if not _anchors_for(normalized):
        raise FirecrawlError("empty_content")
    visible_chars = len(re.sub(r"\s+", "", re.sub(r"[#>*_`~\-\[\]()!|]", "", normalized)))
    if visible_chars < FIRECRAWL_MIN_VISIBLE_CHARS:
        raise FirecrawlError("empty_content")
    if _firecrawl_is_nav_only(normalized, visible_chars):
        raise FirecrawlError("nav_only_content")
    raw_title = metadata.get("title")
    title = re.sub(r"\s+", " ", raw_title).strip()[:500] if isinstance(raw_title, str) else ""
    return {
        "requested_url": approved_url,
        "resolved_url": resolved_url,
        "title": title,
        "markdown": normalized,
        "target_status": target_status,
        "provider": "firecrawl",
        "execution_mode": execution_mode,
        "upstream_version": firecrawl_upstream_version(config),
        "warnings": warnings,
    }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def firecrawl_http_transport(endpoint: str, body: bytes, timeout: float, max_bytes: int) -> tuple[int, bytes]:
    req = urllib.request.Request(endpoint, data=body, headers={"Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            raw = response.read(max_bytes + 1)
            return int(status), bytes(raw)
    except urllib.error.HTTPError as error:
        try:
            code = int(error.code)
        finally:
            error.close()
        # Never read or log upstream error bodies or headers.
        return code, b""
    except urllib.error.URLError as error:
        if isinstance(error.reason, (socket.timeout, TimeoutError)):
            raise TimeoutError("firecrawl request timed out") from None
        raise FirecrawlError("network_error") from None
    except (socket.timeout, TimeoutError):
        raise TimeoutError("firecrawl request timed out") from None
    except Exception:
        raise FirecrawlError("network_error") from None


def firecrawl_fetch(approved_url: str, budget: dict[str, Any] | None, config: dict[str, Any], *, transport: Any = None) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise FirecrawlError("config_error")
    if config.get("enabled") is not True:
        raise FirecrawlError("disabled")
    if config.get("provider", "firecrawl") != "firecrawl":
        raise FirecrawlError("config_error")
    if config.get("mode") != "local_only":
        raise FirecrawlError("mode_not_allowed")
    if config.get("allow_cloud") is not False or config.get("cloud_fallback") is not False:
        raise FirecrawlError("cloud_not_allowed")
    base = validate_firecrawl_base_url(config.get("base_url"))
    target = validate_firecrawl_target_url(approved_url, config)
    budget = budget if isinstance(budget, dict) else {}
    raw_attempts = budget.get("max_attempts", config.get("max_attempts", 2))
    raw_timeout = config.get("timeout_seconds", 30)
    if isinstance(raw_attempts, bool) or not isinstance(raw_attempts, int) or raw_attempts < 1:
        raise FirecrawlError("config_error")
    max_attempts = min(raw_attempts, 5)
    timeout = firecrawl_positive_number(raw_timeout, 30.0, 120.0)
    max_bytes = firecrawl_effective_max_bytes(config)
    raw_backoff = config.get("retry_backoff_seconds", 0.2)
    if isinstance(raw_backoff, bool) or not isinstance(raw_backoff, (int, float)) or raw_backoff < 0:
        raise FirecrawlError("config_error")
    backoff = min(float(raw_backoff), 1.0)
    endpoint = base + "/v2/scrape"
    body = json.dumps({"url": target, "formats": ["markdown"]}, ensure_ascii=False).encode("utf-8")
    transport_fn = transport or firecrawl_http_transport
    attempts = 0
    while True:
        attempts += 1
        try:
            status, raw = transport_fn(endpoint, body, timeout, max_bytes)
        except FirecrawlError:
            raise
        except (socket.timeout, TimeoutError):
            if attempts < max_attempts:
                if backoff:
                    time.sleep(backoff * attempts)
                continue
            raise FirecrawlError("timeout") from None
        except OSError:
            raise FirecrawlError("network_error") from None
        except Exception:
            raise FirecrawlError("network_error") from None
        if isinstance(status, bool) or not isinstance(status, int):
            raise FirecrawlError("invalid_response")
        if status in FIRECRAWL_RETRYABLE_HTTP:
            if attempts < max_attempts:
                if backoff:
                    time.sleep(backoff * attempts)
                continue
            raise FirecrawlError("http_status=" + str(status))
        if status != 200:
            raise FirecrawlError("http_status=" + str(status))
        if not isinstance(raw, (bytes, bytearray)):
            raise FirecrawlError("invalid_response")
        if len(raw) > max_bytes:
            raise FirecrawlError("content_too_large")
        break
    try:
        payload = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise FirecrawlError("invalid_response") from None
    return parse_firecrawl_response(payload, target, max_bytes, config)
