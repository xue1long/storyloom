"""Tavily search/extract adapter (standard library only, no file I/O).

Ported from the legacy offline NML Tavily helpers. Quota/ledger accounting is
deliberately left to the service/repository layer; these functions only
validate inputs, build the request payloads and classify responses safely.
"""
from __future__ import annotations

import hashlib
import json
import re
import socket
import time
import urllib.parse
import urllib.request
import urllib.error
from typing import Any

TAVILY_API_BASE = "https://api.tavily.com/"
TAVILY_RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504}
TAVILY_MAX_RESPONSE_BYTES = 2_000_000


class TavilyError(ValueError):
    """Safe failure classification for the Tavily adapter."""

    def __init__(self, reason: str, message: str | None = None):
        self.reason = reason
        super().__init__(message or reason)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def default_tavily_config() -> dict[str, Any]:
    return {
        "provider": "tavily",
        "enabled": False,
        "max_results": 5,
        "monthly_free_credit_ceiling": 1000,
        "timeout_seconds": 15,
        "max_retries": 1,
    }


def normalize_tavily_config(raw: Any) -> dict[str, Any]:
    """Return a complete Tavily config dict with safe defaults filled in.

    Never mutates ``raw``. Wrongly typed values fall back to the disabled
    defaults.
    """
    base = default_tavily_config()
    if not isinstance(raw, dict):
        return base
    out = dict(base)
    out["enabled"] = raw.get("enabled") is True
    provider = raw.get("provider")
    if isinstance(provider, str) and provider.strip():
        out["provider"] = provider
    max_results = raw.get("max_results")
    if isinstance(max_results, int) and not isinstance(max_results, bool) and max_results >= 1:
        out["max_results"] = max_results
    ceiling = raw.get("monthly_free_credit_ceiling")
    if isinstance(ceiling, int) and not isinstance(ceiling, bool) and ceiling >= 0:
        out["monthly_free_credit_ceiling"] = ceiling
    timeout = raw.get("timeout_seconds")
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0:
        out["timeout_seconds"] = timeout
    retries = raw.get("max_retries")
    if isinstance(retries, int) and not isinstance(retries, bool) and retries >= 0:
        out["max_retries"] = retries
    return out


def _clamped_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        return min(max(default, minimum), maximum)
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return min(max(number, minimum), maximum)


def _search_timeout(config: dict[str, Any]) -> float:
    return _clamped_int(config.get("timeout_seconds", 15), 15, 1, 60)


def _search_retries(config: dict[str, Any]) -> int:
    return _clamped_int(config.get("max_retries", 1), 1, 0, 2)


def _require_enabled(config: Any) -> None:
    if not isinstance(config, dict) or config.get("enabled") is not True:
        raise TavilyError("disabled")


def _require_api_key(api_key: Any) -> str:
    if not isinstance(api_key, str) or not api_key.strip():
        raise TavilyError("missing_api_key")
    return api_key.strip()


def _usage_or_none(data: dict[str, Any]) -> Any:
    usage = data.get("usage")
    if isinstance(usage, (int, float)) and not isinstance(usage, bool):
        return usage
    return None


def proposal_id_for_url(url: str) -> str:
    return "PROP-" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]


def _default_tavily_transport(endpoint: str, payload: dict[str, Any], timeout: float) -> Any:
    if not isinstance(endpoint, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", endpoint):
        raise TavilyError("api_error")
    req = urllib.request.Request(
        TAVILY_API_BASE + endpoint,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as response:
            raw = response.read(TAVILY_MAX_RESPONSE_BYTES + 1)
    except Exception:
        raise TavilyError("network_error") from None
    if len(raw) > TAVILY_MAX_RESPONSE_BYTES:
        raise TavilyError("content_too_large")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise TavilyError("invalid_response") from None


def tavily_post(endpoint: str, payload: dict[str, Any], timeout: float, retries: int, *, transport: Any = None) -> dict[str, Any]:
    if not isinstance(endpoint, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", endpoint):
        raise TavilyError("api_error")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise TavilyError("api_error")
    if isinstance(retries, bool):
        retry_limit = 0
    else:
        try:
            retry_limit = int(retries)
        except (TypeError, ValueError):
            retry_limit = 0
        retry_limit = max(0, min(retry_limit, 2))
    post = transport or _default_tavily_transport
    for attempt in range(retry_limit + 1):
        try:
            data = post(endpoint, payload, timeout)
        except TavilyError:
            raise
        except urllib.error.HTTPError as error:
            code = error.code
            try:
                close = getattr(error, "close", None)
                if callable(close):
                    close()
            except Exception:
                pass
            if code not in TAVILY_RETRYABLE_HTTP or attempt >= retry_limit:
                raise TavilyError("api_error") from None
            time.sleep(min(0.25 * (attempt + 1), 0.5))
            continue
        except urllib.error.URLError:
            if attempt >= retry_limit:
                raise TavilyError("network_error") from None
            time.sleep(min(0.25 * (attempt + 1), 0.5))
            continue
        except (socket.timeout, TimeoutError):
            raise TavilyError("network_error") from None
        except OSError:
            raise TavilyError("network_error") from None
        except Exception:
            raise TavilyError("network_error") from None
        if not isinstance(data, dict):
            raise TavilyError("invalid_response")
        return data
    raise TavilyError("network_error")


def _parse_search_url(url: Any) -> urllib.parse.SplitResult | None:
    if not isinstance(url, str) or not url:
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        return None
    return parsed


def search(query: Any, tavily_config: Any, *, api_key: Any, transport: Any = None) -> dict[str, Any]:
    if not isinstance(query, str):
        raise TavilyError("invalid_query")
    cleaned_query = query.strip()
    if not cleaned_query or len(cleaned_query) > 500:
        raise TavilyError("invalid_query")
    _require_enabled(tavily_config)
    key = _require_api_key(api_key)
    maximum = _clamped_int(tavily_config.get("max_results", 5), 5, 1, 20)
    timeout = _search_timeout(tavily_config)
    retries = _search_retries(tavily_config)
    payload = {
        "api_key": key,
        "query": cleaned_query,
        "search_depth": "basic",
        "max_results": maximum,
        "include_answer": False,
        "include_raw_content": False,
        "include_images": False,
    }
    data = tavily_post("search", payload, timeout, retries, transport=transport)
    results = data.get("results", [])
    if not isinstance(results, list):
        raise TavilyError("invalid_response")
    items: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    for item in results[:maximum]:
        if not isinstance(item, dict):
            continue
        url = item.get("url", "")
        parsed = _parse_search_url(url)
        if parsed is None:
            rejected.append({"reason": "invalid_url"})
            continue
        items.append({
            "proposal_id": proposal_id_for_url(url),
            "url": url,
            "title": str(item.get("title", ""))[:500],
            "snippet": str(item.get("content", ""))[:2000],
            "domain": parsed.hostname,
            "score": item.get("score"),
        })
    return {"items": items, "rejected": rejected, "usage": _usage_or_none(data)}


def extract(url: Any, tavily_config: Any, *, api_key: Any, transport: Any = None) -> dict[str, Any]:
    _require_enabled(tavily_config)
    key = _require_api_key(api_key)
    if _parse_search_url(url) is None:
        raise TavilyError("invalid_url")
    timeout = _search_timeout(tavily_config)
    retries = _search_retries(tavily_config)
    payload = {"api_key": key, "urls": [url]}
    data = tavily_post("extract", payload, timeout, retries, transport=transport)
    results = data.get("results")
    if not isinstance(results, list) or not results:
        raise TavilyError("invalid_response")
    first = results[0]
    if not isinstance(first, dict):
        raise TavilyError("invalid_response")
    raw_content = first.get("raw_content")
    if not isinstance(raw_content, str) or not raw_content.strip():
        raise TavilyError("invalid_response")
    return {"raw_content": raw_content, "usage": _usage_or_none(data)}
