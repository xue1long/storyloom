"""Offline orchestration service for the collection pipeline.

The service layer ties the collection adapters (Tavily search/extract,
Firecrawl scrape, direct-origin fetch) and local manual imports to the
authoritative SQLite repository.  It never performs network or filesystem I/O
while a database write transaction is open, never persists raw collected text
in run reports or events, and exposes only bounded, path-free reason tokens in
errors.

Public functions
----------------
``discover``          search proposals through Tavily (dry-run supported)
``approve_source``    record an explicit rights approval for a proposal
``collect``           collect an approved source through its approved path
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import stat
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..sqlite_source import Conflict, InvalidInput, NMLError, NotFound
from . import config as _config_module
from . import direct_origin as _direct_origin_module
from . import firecrawl as _firecrawl_module
from . import tavily as _tavily_module
from .config import CollectionConfigError, firecrawl_section, load_collection_config, tavily_section
from .direct_origin import DirectOriginError, direct_origin_fetch
from .firecrawl import FirecrawlError, firecrawl_effective_max_bytes, firecrawl_fetch
from .tavily import TavilyError, extract as tavily_extract, search as tavily_search

__all__ = ["CollectionError", "discover", "approve_source", "collect", "sync"]

MANUAL_IMPORT_MAX_BYTES = 2_000_000
DIRECT_ORIGIN_TIMEOUT = 15.0
DIRECT_ORIGIN_MAX_BYTES = 2_000_000
_TAVILY_PROVIDER = "tavily"
_SQLITE_MAX_INT = 9_223_372_036_854_775_807

_REASON_RE = re.compile(r"^[A-Za-z0-9_=.-]{1,64}$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SUBKEY_MAX = 128

# Mirrors the repository's report-tree host-path guard so a provider-supplied
# warning/label can never make a safe run report unsaveable or leak a path.
_WIN_ABS_PATH = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z]:[\\/](?!/)")
_UNC_ABS_PATH = re.compile(r"\\\\[^\\\s\"']+\\[^\\\s\"']+")
_SLASH_ABS_PATH = re.compile(r"(?<![A-Za-z0-9._~%+@-])/(?=/|[A-Za-z0-9._~-])")
_URL_SPAN = re.compile(r"(?i)\b(?:https?|ftps?|wss?)://[^\s\"'<>]*")
_FILE_URI = re.compile(r"(?i)(?<![A-Za-z0-9])file:/")

_PROVIDER_BY_PATH = {
    "firecrawl_scrape": "firecrawl",
    "tavily_extract": "tavily",
    "direct_origin_fetch": "direct_origin",
    "manual_import": "manual",
}
_DEFAULT_EXECUTION_MODE = {
    "firecrawl_scrape": "local",
    "tavily_extract": "remote",
    "direct_origin_fetch": "local",
    "manual_import": "local",
}

# Adapter functions are bound at import time for readability, but calls go
# through ``_adapter`` so tests may patch either this module's binding or the
# originating adapter module's function.
_ORIGINAL_ADAPTERS = {
    "load_collection_config": (
        _config_module, "load_collection_config", load_collection_config
    ),
    "firecrawl_fetch": (_firecrawl_module, "firecrawl_fetch", firecrawl_fetch),
    "direct_origin_fetch": (
        _direct_origin_module, "direct_origin_fetch", direct_origin_fetch
    ),
    "tavily_search": (_tavily_module, "search", tavily_search),
    "tavily_extract": (_tavily_module, "extract", tavily_extract),
}


class CollectionError(Exception):
    """Safe collection failure carrying only a bounded reason token."""

    def __init__(self, reason: str):
        self.reason = _safe_reason(reason)
        super().__init__(self.reason)


def _adapter(name: str) -> Any:
    module, attribute, original = _ORIGINAL_ADAPTERS[name]
    bound = globals().get(name)
    if bound is not original:
        return bound
    return getattr(module, attribute)


def _safe_reason(value: Any, default: str = "collection_failed") -> str:
    if isinstance(value, str) and _REASON_RE.fullmatch(value):
        return value
    return default


def _has_host_path(value: str) -> bool:
    if _WIN_ABS_PATH.search(value) or _UNC_ABS_PATH.search(value) or _FILE_URI.search(value):
        return True
    return _SLASH_ABS_PATH.search(_URL_SPAN.sub(" ", value)) is not None


def _safe_label(value: Any, default: str, *, max_len: int = 128) -> str:
    if not isinstance(value, str):
        return default
    text = value.strip()
    if not text or len(text) > max_len:
        return default
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        return default
    if _has_host_path(text):
        return default
    return text


def _safe_warnings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        cleaned = "".join(ch for ch in item if ord(ch) >= 0x20 and ord(ch) != 0x7F)
        text = re.sub(r"\s+", " ", cleaned).strip()[:300].strip()
        if not text or _has_host_path(text):
            continue
        out.append(text)
        if len(out) >= 50:
            break
    return out


def _subkey(key: str, suffix: str) -> str:
    candidate = f"{key}:{suffix}"
    if len(candidate) <= _SUBKEY_MAX and _ID_RE.fullmatch(candidate):
        return candidate
    digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:40]
    return "k-" + digest


def _validate_key(idempotency_key: Any) -> str:
    if not isinstance(idempotency_key, str) or not _ID_RE.fullmatch(idempotency_key):
        raise InvalidInput()
    return idempotency_key


def _validate_run_id(run_id: Any) -> str:
    if not isinstance(run_id, str) or not _ID_RE.fullmatch(run_id):
        raise InvalidInput()
    return run_id


def _default_run_id(scope: str, idempotency_key: str, proposal_id: str | None = None) -> str:
    seed = f"{scope}:{idempotency_key}"
    if proposal_id is not None:
        seed = f"{seed}:{proposal_id}"
    return "run-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _resolve_config(config: Any) -> dict[str, Any]:
    if isinstance(config, dict):
        return config
    if config is None or isinstance(config, (str, os.PathLike)):
        try:
            return _adapter("load_collection_config")(config)
        except CollectionConfigError as exc:
            raise CollectionError(exc.reason) from None
    raise CollectionError("invalid_config")


def _current_period() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _usage_value(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    if number > _SQLITE_MAX_INT:
        return None
    return int(number)


def _tavily_api_key(api_key: Any) -> str | None:
    if isinstance(api_key, str) and api_key.strip():
        return api_key.strip()
    env_value = os.environ.get("TAVILY_API_KEY", "")
    if isinstance(env_value, str) and env_value.strip():
        return env_value.strip()
    return None


def _tavily_precheck(repo: Any, tavily_cfg: dict[str, Any], api_key: Any) -> tuple[str, str]:
    if tavily_cfg.get("enabled") is not True:
        raise CollectionError("disabled")
    key = _tavily_api_key(api_key)
    if key is None:
        raise CollectionError("missing_api_key")
    period = _current_period()
    ceiling = tavily_cfg.get("monthly_free_credit_ceiling", 1000)
    if isinstance(ceiling, bool) or not isinstance(ceiling, int):
        ceiling = 1000
    current = repo.get_provider_usage(_TAVILY_PROVIDER, period)
    if not isinstance(current, int) or isinstance(current, bool):
        raise CollectionError("collection_failed")
    if current >= ceiling:
        raise CollectionError("budget_exhausted")
    return key, period


# ---------------------------------------------------------------------------
# discover
# ---------------------------------------------------------------------------

def _record_discover_failure(repo: Any, run_id: str, reason: str, *,
                             actor: str, idempotency_key: str) -> None:
    report = {
        "command": "discover",
        "status": "failed",
        "provider": "tavily",
        "failure_reason": reason,
        "counts": {"proposals": 0, "duplicates": 0, "rejected": 0, "usage": None},
        "warnings": [],
    }
    try:
        with repo.transaction():
            repo.save_collection_run(
                run_id, report, actor=actor,
                idempotency_key=_subkey(idempotency_key, "run"),
            )
    except Exception:
        # Recording a failure run must never mask the original safe error.
        pass


def _clean_proposal_item(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    pid = raw.get("proposal_id")
    url = raw.get("url")
    domain = raw.get("domain")
    if not isinstance(pid, str) or not isinstance(url, str) or not isinstance(domain, str):
        return None
    domain = domain.strip()
    if not domain:
        return None
    title = raw.get("title")
    if not isinstance(title, str):
        title = ""
    title = title.replace("\x00", "").strip()
    if not title:
        title = domain
    title = title[:512]
    snippet = raw.get("snippet")
    if not isinstance(snippet, str):
        snippet = ""
    snippet = snippet.replace("\x00", "")[:4096]
    score = raw.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        score = None
    else:
        try:
            if not math.isfinite(float(score)):
                score = None
        except (OverflowError, ValueError):
            score = None
    return {
        "proposal_id": pid,
        "url": url,
        "title": title,
        "snippet": snippet,
        "domain": domain,
        "score": score,
    }


def discover(repo: Any, query: Any, *, config: Any = None, api_key: Any = None,
             dry_run: bool = False, run_id: str | None = None,
             actor: str = "local", idempotency_key: str | None = None,
             transport: Any = None) -> dict[str, Any]:
    """Discover collection proposals through Tavily search (offline-testable)."""
    if not isinstance(query, str):
        raise CollectionError("invalid_query")
    clean_query = query.strip()
    if not clean_query or len(clean_query) > 500:
        raise CollectionError("invalid_query")

    cfg = _resolve_config(config)
    tavily_cfg = tavily_section(cfg)

    if dry_run:
        report: dict[str, Any] = {
            "command": "discover",
            "status": "dry_run",
            "provider": "tavily",
            "network_calls": 0,
            "provider_enabled": tavily_cfg.get("enabled") is True,
            "counts": {"proposals": 0, "duplicates": 0, "rejected": 0},
            "items": [],
            "warnings": [],
        }
        if run_id is not None:
            report["run_id"] = run_id
        return report

    key = _validate_key(idempotency_key)
    if run_id is None:
        effective_run_id = "run-" + uuid.uuid4().hex[:16]
    else:
        effective_run_id = _validate_run_id(run_id)

    key_value, period = _tavily_precheck(repo, tavily_cfg, api_key)

    try:
        result = _adapter("tavily_search")(
            clean_query, tavily_cfg, api_key=key_value, transport=transport
        )
        if not isinstance(result, dict):
            raise TavilyError("invalid_response")
    except TavilyError as exc:
        reason = _safe_reason(exc.reason)
        _record_discover_failure(
            repo, effective_run_id, reason, actor=actor, idempotency_key=key
        )
        raise CollectionError(reason) from None
    except CollectionError as exc:
        reason = _safe_reason(exc.reason)
        _record_discover_failure(
            repo, effective_run_id, reason, actor=actor, idempotency_key=key
        )
        raise CollectionError(reason) from None
    except Exception:
        reason = "collection_failed"
        _record_discover_failure(
            repo, effective_run_id, reason, actor=actor, idempotency_key=key
        )
        raise CollectionError(reason) from None

    raw_items = result.get("items", [])
    if not isinstance(raw_items, list):
        raw_items = []
    raw_rejected = result.get("rejected", [])
    rejected_count = len(raw_rejected) if isinstance(raw_rejected, list) else 0
    usage_value = _usage_value(result.get("usage"))

    created = 0
    duplicates = 0
    report_items: list[dict[str, str]] = []
    with repo.transaction():
        for raw in raw_items:
            item = _clean_proposal_item(raw)
            if item is None:
                rejected_count += 1
                continue
            pid = item["proposal_id"]
            try:
                existing = repo.get_collection_proposal(pid)
            except NotFound:
                existing = None
            except InvalidInput:
                rejected_count += 1
                continue
            if existing is not None:
                duplicates += 1
                report_items.append({"proposal_id": pid, "status": "duplicate"})
                continue
            try:
                repo.create_collection_proposal(
                    pid,
                    item["url"],
                    item["title"],
                    item["snippet"],
                    item["domain"],
                    item["score"],
                    _TAVILY_PROVIDER,
                    actor=actor,
                    idempotency_key=_subkey(key, f"proposal:{pid}"),
                )
            except InvalidInput:
                rejected_count += 1
                continue
            except Conflict:
                duplicates += 1
                report_items.append({"proposal_id": pid, "status": "duplicate"})
                continue
            created += 1
            report_items.append({"proposal_id": pid, "status": "created"})

        if usage_value is not None:
            repo.add_provider_usage(
                _TAVILY_PROVIDER, period, usage_value, actor=actor,
                idempotency_key=_subkey(key, "usage"),
            )
        report = {
            "command": "discover",
            "status": "success",
            "provider": _TAVILY_PROVIDER,
            "counts": {
                "proposals": created,
                "duplicates": duplicates,
                "rejected": rejected_count,
                "usage": usage_value,
            },
            "items": report_items,
            "warnings": [],
        }
        repo.save_collection_run(
            effective_run_id, report, actor=actor,
            idempotency_key=_subkey(key, "run"),
        )

    out = dict(report)
    out["run_id"] = effective_run_id
    return out


# ---------------------------------------------------------------------------
# approve_source
# ---------------------------------------------------------------------------

def approve_source(repo: Any, proposal_id: str, *, path: str, access: str,
                   processing: str, raw_retention: str, rights_basis: str,
                   reviewer: str, run_id: str | None = None,
                   actor: str = "local", idempotency_key: str) -> dict[str, Any]:
    """Record an explicit human rights approval and its audit run atomically."""
    key = _validate_key(idempotency_key)
    if run_id is None:
        effective_run_id = _default_run_id("approve-source", key, proposal_id)
    else:
        effective_run_id = _validate_run_id(run_id)
    report = {
        "command": "approve-source",
        "status": "success",
        "proposal_id": proposal_id,
        "collection_path": path,
        "counts": {"approved": 1},
        "warnings": [],
    }
    with repo.transaction():
        approval = repo.approve_collection(
            proposal_id,
            path=path,
            access=access,
            processing=processing,
            raw_retention=raw_retention,
            rights_basis=rights_basis,
            reviewer=reviewer,
            actor=actor,
            idempotency_key=_subkey(key, "approve"),
        )
        repo.save_collection_run(
            effective_run_id, report, actor=actor,
            idempotency_key=_subkey(key, "run"),
        )
    result = {
        "proposal_id": approval["proposal_id"],
        "source_id": approval["source_id"],
        "state": approval["state"],
        "path": approval["path"],
        "collection_path": approval["collection_path"],
        "access": approval["access"],
        "processing": approval["processing"],
        "raw_retention": approval["raw_retention"],
        "rights_basis": approval["rights_basis"],
        "reviewer": approval["reviewer"],
        "approval_revision": approval["approval_revision"],
        "run_id": effective_run_id,
        "approval": approval,
    }
    return result


# ---------------------------------------------------------------------------
# collect
# ---------------------------------------------------------------------------

def _read_manual_input(input_path: Any) -> str:
    if input_path is None:
        raise CollectionError("missing_input")
    if not isinstance(input_path, (str, os.PathLike)):
        raise CollectionError("invalid_input_path")
    raw_value = os.fspath(input_path)
    if isinstance(raw_value, bytes):
        raise CollectionError("invalid_input_path")
    if not raw_value.strip():
        raise CollectionError("missing_input")
    if "\x00" in raw_value:
        raise CollectionError("invalid_input_path")
    path = Path(raw_value)
    try:
        info = path.stat()
    except FileNotFoundError:
        raise CollectionError("input_not_found") from None
    except (OSError, ValueError):
        raise CollectionError("input_unreadable") from None
    if not stat.S_ISREG(info.st_mode):
        raise CollectionError("input_not_regular_file")
    if info.st_size > MANUAL_IMPORT_MAX_BYTES:
        raise CollectionError("input_too_large")
    try:
        with path.open("rb") as handle:
            raw = handle.read(MANUAL_IMPORT_MAX_BYTES + 1)
    except FileNotFoundError:
        raise CollectionError("input_not_found") from None
    except OSError:
        raise CollectionError("input_unreadable") from None
    if len(raw) > MANUAL_IMPORT_MAX_BYTES:
        raise CollectionError("input_too_large")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CollectionError("invalid_encoding") from None
    if "\x00" in text:
        raise CollectionError("invalid_encoding")
    if not text.strip():
        raise CollectionError("empty_content")
    return text


def _fetch_firecrawl(approval: dict[str, Any], config: Any, transport: Any) -> dict[str, Any]:
    cfg = _resolve_config(config)
    fc = firecrawl_section(cfg)
    try:
        budget = {
            "max_attempts": fc.get("max_attempts", 2),
            "max_body_bytes": firecrawl_effective_max_bytes(fc),
        }
        result = _adapter("firecrawl_fetch")(
            approval["url"], budget, fc, transport=transport
        )
    except FirecrawlError as exc:
        raise CollectionError(exc.reason) from None
    except CollectionError:
        raise
    except Exception:
        raise CollectionError("collection_failed") from None
    if not isinstance(result, dict) or not isinstance(result.get("markdown"), str):
        raise CollectionError("collection_failed")
    text = result["markdown"]
    if not text.strip():
        raise CollectionError("empty_content")
    target_status = result.get("target_status", 200)
    if isinstance(target_status, bool) or not isinstance(target_status, int):
        target_status = 200
    return {
        "text": text,
        "provider": "firecrawl",
        "execution_mode": _safe_label(result.get("execution_mode"), "local"),
        "upstream_version": _safe_label(
            result.get("upstream_version"), "unknown", max_len=256
        ),
        "target_status": target_status,
        "warnings": _safe_warnings(result.get("warnings")),
        "usage": None,
        "period": None,
    }


def _fetch_direct_origin(approval: dict[str, Any], config: Any, transport: Any) -> dict[str, Any]:
    cfg = _resolve_config(config)
    domains_raw = cfg.get("direct_fetch_allowed_domains", [])
    if not isinstance(domains_raw, list):
        domains_raw = []
    domains = [item for item in domains_raw if isinstance(item, str)]
    try:
        result = _adapter("direct_origin_fetch")(
            approval["url"],
            allowed_domains=domains,
            timeout=DIRECT_ORIGIN_TIMEOUT,
            max_bytes=DIRECT_ORIGIN_MAX_BYTES,
            transport=transport,
        )
    except DirectOriginError as exc:
        raise CollectionError(exc.reason) from None
    except CollectionError:
        raise
    except Exception:
        raise CollectionError("collection_failed") from None
    if not isinstance(result, dict) or not isinstance(result.get("text"), str):
        raise CollectionError("collection_failed")
    text = result["text"]
    if not text.strip():
        raise CollectionError("empty_content")
    return {
        "text": text,
        "provider": "direct_origin",
        "execution_mode": "local",
        "upstream_version": "unknown",
        "target_status": 200,
        "warnings": [],
        "usage": None,
        "period": None,
    }


def _fetch_tavily_extract(repo: Any, approval: dict[str, Any], config: Any,
                          api_key: Any, transport: Any) -> dict[str, Any]:
    cfg = _resolve_config(config)
    tv = tavily_section(cfg)
    key_value, period = _tavily_precheck(repo, tv, api_key)
    try:
        result = _adapter("tavily_extract")(
            approval["url"], tv, api_key=key_value, transport=transport
        )
    except TavilyError as exc:
        raise CollectionError(exc.reason) from None
    except CollectionError:
        raise
    except Exception:
        raise CollectionError("collection_failed") from None
    if not isinstance(result, dict) or not isinstance(result.get("raw_content"), str):
        raise CollectionError("collection_failed")
    text = result["raw_content"]
    if not text.strip():
        raise CollectionError("empty_content")
    return {
        "text": text,
        "provider": "tavily",
        "execution_mode": "remote",
        "upstream_version": "unknown",
        "target_status": 200,
        "warnings": [],
        "usage": _usage_value(result.get("usage")),
        "period": period,
    }


def _fetch_manual(input_path: Any) -> dict[str, Any]:
    text = _read_manual_input(input_path)
    return {
        "text": text,
        "provider": "manual",
        "execution_mode": "local",
        "upstream_version": "unknown",
        "target_status": 200,
        "warnings": [],
        "usage": None,
        "period": None,
    }


def _collect_fetch(repo: Any, path: str, approval: dict[str, Any], *, config: Any,
                   input_path: Any, api_key: Any, transport: Any) -> dict[str, Any]:
    if path == "firecrawl_scrape":
        return _fetch_firecrawl(approval, config, transport)
    if path == "direct_origin_fetch":
        return _fetch_direct_origin(approval, config, transport)
    if path == "tavily_extract":
        return _fetch_tavily_extract(repo, approval, config, api_key, transport)
    if path == "manual_import":
        return _fetch_manual(input_path)
    raise CollectionError("invalid_path")


def _record_collect_failure(repo: Any, run_id: str, proposal_id: str, path: str,
                            provider: str, execution_mode: str, reason: str,
                            warnings: list[str], *, actor: str,
                            idempotency_key: str, approval: dict[str, Any] | None = None) -> None:
    reason = _safe_reason(reason)
    report = {
        "command": "collect",
        "status": "failed",
        "proposal_id": proposal_id,
        "collection_path": path,
        "provider": provider,
        "execution_mode": execution_mode,
        "failure_reason": reason,
        "warnings": list(warnings) if isinstance(warnings, list) else [],
    }
    try:
        with repo.transaction():
            repo.mark_collection_reapproval(
                proposal_id, reason, actor=actor,
                idempotency_key=_subkey(idempotency_key, "reapproval"),
            )
            repo.save_collection_run(
                run_id, report, actor=actor,
                idempotency_key=_subkey(idempotency_key, "run"),
            )
            if approval:
                repo.set_collection_watermark(proposal_id, source_id=approval["source_id"], url=approval["url"], approval_revision=approval["approval_revision"], status="failed", checked_at_ms=int(time.time()*1000), failure_reason=reason)
    except Exception:
        # Failure recording is best effort and must never mask the safe error.
        pass


def collect(repo: Any, proposal_id: str, *, config: Any = None, input_path: Any = None,
            dry_run: bool = False, run_id: str | None = None,
            actor: str = "local", idempotency_key: str | None = None,
            api_key: Any = None, transport: Any = None) -> dict[str, Any]:
    """Collect one explicitly approved source through its approved path only."""
    approval = repo.get_collection_approval(proposal_id)
    if not isinstance(approval, dict):
        raise CollectionError("not_approved")
    rights_basis = approval.get("rights_basis")
    if (
        approval.get("state") != "approved"
        or approval.get("access") != "allowed"
        or approval.get("processing") != "allowed"
        or approval.get("raw_retention") not in ("allowed", "denied")
        or not isinstance(rights_basis, str)
        or not rights_basis.strip()
    ):
        raise CollectionError("not_approved")

    path = approval.get("collection_path") or approval.get("path")
    provider = _PROVIDER_BY_PATH.get(path) if isinstance(path, str) else None
    if provider is None:
        raise CollectionError("invalid_path")

    if dry_run:
        report: dict[str, Any] = {
            "command": "collect",
            "status": "dry_run",
            "proposal_id": approval["proposal_id"],
            "collection_path": path,
            "provider": provider,
            "network_calls": 0,
            "counts": {"ingest": 0},
            "warnings": [],
        }
        if run_id is not None:
            report["run_id"] = run_id
        return report

    key = _validate_key(idempotency_key)
    if run_id is None:
        effective_run_id = _default_run_id("collect", key, proposal_id)
    else:
        effective_run_id = _validate_run_id(run_id)

    execution_mode = _DEFAULT_EXECUTION_MODE[path]
    try:
        fetched = _collect_fetch(
            repo, path, approval,
            config=config, input_path=input_path, api_key=api_key, transport=transport,
        )
    except CollectionError as exc:
        reason = _safe_reason(exc.reason)
        _record_collect_failure(
            repo, effective_run_id, approval["proposal_id"], path, provider,
            execution_mode, reason, [], actor=actor, idempotency_key=key, approval=approval,
        )
        raise CollectionError(reason) from None
    except NMLError:
        raise
    except Exception:
        reason = "collection_failed"
        _record_collect_failure(
            repo, effective_run_id, approval["proposal_id"], path, provider,
            execution_mode, reason, [], actor=actor, idempotency_key=key, approval=approval,
        )
        raise CollectionError(reason) from None

    text = fetched["text"]
    content_sha256 = "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    provider = fetched.get("provider") or provider
    if provider not in ("firecrawl", "tavily", "direct_origin", "manual"):
        provider = _PROVIDER_BY_PATH[path]
    execution_mode = _safe_label(fetched.get("execution_mode"), execution_mode)
    upstream_version = _safe_label(fetched.get("upstream_version"), "unknown", max_len=256)
    target_status = fetched.get("target_status")
    if isinstance(target_status, bool) or not isinstance(target_status, int):
        target_status = 200
    warnings = _safe_warnings(fetched.get("warnings"))
    usage_value = _usage_value(fetched.get("usage"))
    period = fetched.get("period") if isinstance(fetched.get("period"), str) else _current_period()
    version_id = "v-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    if path == "manual_import":
        source_ref = f"manual://{approval['proposal_id']}"
    else:
        source_ref = approval["url"]

    try:
        with repo.transaction():
            previous_watermark = repo.get_collection_watermark(approval["proposal_id"])
            unchanged = bool(previous_watermark and previous_watermark.get("last_content_sha256") == content_sha256)
            ingest_result = repo.ingest_text(
                approval["source_id"],
                version_id,
                text,
                raw_retention=approval["raw_retention"],
                source_ref=source_ref,
                actor=actor,
                idempotency_key=_subkey(key, "ingest"),
            )
            if usage_value is not None and provider == "tavily":
                repo.add_provider_usage(
                    _TAVILY_PROVIDER, period, usage_value, actor=actor,
                    idempotency_key=_subkey(key, "usage"),
                )
            anchors = 0
            if isinstance(ingest_result, dict) and isinstance(ingest_result.get("anchors"), list):
                anchors = len(ingest_result["anchors"])
            counts = {
                "ingest": 1,
                "version_id": version_id,
                "anchors": anchors,
                "usage": usage_value if provider == "tavily" else None,
            }
            report = {
                "command": "collect",
                "status": "success",
                "proposal_id": approval["proposal_id"],
                "collection_path": path,
                "provider": provider,
                "execution_mode": execution_mode,
                "upstream_version": upstream_version,
                "target_status": target_status,
                "failure_reason": None,
                "warnings": warnings,
                "counts": counts,
                "source_id": approval["source_id"],
                "version_id": version_id,
            }
            repo.save_collection_run(
                effective_run_id, report, actor=actor,
                idempotency_key=_subkey(key, "run"),
            )
            repo.set_collection_watermark(approval["proposal_id"], source_id=approval["source_id"], url=approval["url"], approval_revision=approval["approval_revision"], status="unchanged" if unchanged else "success", checked_at_ms=int(time.time()*1000), success_at_ms=int(time.time()*1000), content_sha256=content_sha256, version_id=version_id)
    except NMLError:
        reason = "ingest_failed"
        _record_collect_failure(
            repo, effective_run_id, approval["proposal_id"], path, provider,
            execution_mode, reason, warnings, actor=actor, idempotency_key=key,
        )
        raise CollectionError(reason) from None
    except Exception:
        reason = "ingest_failed"
        _record_collect_failure(
            repo, effective_run_id, approval["proposal_id"], path, provider,
            execution_mode, reason, warnings, actor=actor, idempotency_key=key,
        )
        raise CollectionError(reason) from None

    result = {
        "status": "unchanged" if unchanged else "success",
        "proposal_id": approval["proposal_id"],
        "source_id": approval["source_id"],
        "version_id": version_id,
        "collection_path": path,
        "provider": provider,
        "execution_mode": execution_mode,
        "upstream_version": upstream_version,
        "target_status": target_status,
        "failure_reason": None,
        "warnings": warnings,
        "counts": dict(counts),
        "run_id": effective_run_id,
    }
    if isinstance(ingest_result, dict):
        result["existing"] = bool(ingest_result.get("existing"))
    return result


def sync(repo: Any, *, due_after_seconds: int = 3600, max_items: int = 10,
         dry_run: bool = False, run_id: str | None = None, actor: str = "local",
         idempotency_key: str | None = None, config: Any = None, api_key: Any = None,
         transport: Any = None, budget_seconds: float = 300.0) -> dict[str, Any]:
    """Run a bounded one-shot sync over explicitly approved eligible proposals."""
    if isinstance(due_after_seconds, bool) or not isinstance(due_after_seconds, int) or due_after_seconds < 0:
        raise CollectionError("invalid_due_after")
    if isinstance(max_items, bool) or not isinstance(max_items, int):
        raise CollectionError("invalid_max_items")
    if isinstance(budget_seconds, bool) or not isinstance(budget_seconds, (int, float)) or not math.isfinite(budget_seconds) or budget_seconds <= 0 or budget_seconds > 3600:
        raise CollectionError("invalid_budget")
    limit = max(1, min(50, max_items))
    now = int(time.time() * 1000)
    threshold = now - due_after_seconds * 1000
    pending = []
    blocked = 0
    for proposal in repo.list_collection_proposals():
        try:
            approval = repo.get_collection_approval(proposal["proposal_id"])
        except NMLError:
            continue
        if (approval.get("state") != "approved" or approval.get("access") != "allowed"
                or approval.get("processing") != "allowed" or approval.get("raw_retention") not in ("allowed", "denied")
                or not isinstance(approval.get("rights_basis"), str) or not approval["rights_basis"].strip()):
            blocked += 1
            continue
        watermark = repo.get_collection_watermark(proposal["proposal_id"])
        if watermark is None or watermark["last_checked_at_ms"] <= threshold:
            pending.append(proposal["proposal_id"])
    selected = pending[:limit]
    if dry_run:
        return {"status": "dry_run", "planned": len(selected), "eligible": len(pending), "blocked": blocked, "proposal_ids": selected, "network_calls": 0}
    if not idempotency_key:
        raise CollectionError("key_required")
    owner = run_id or uuid.uuid4().hex
    if not repo.collection_sync_lock(owner):
        return {"status": "blocked", "reason": "sync_locked", "planned": len(selected), "succeeded": 0, "failed": 0}
    started = time.monotonic()
    results = []
    try:
        for index, pid in enumerate(selected):
            if time.monotonic() - started >= budget_seconds:
                results.append({"proposal_id": pid, "status": "failed", "reason": "budget_exhausted"})
                break
            try:
                item = collect(repo, pid, config=config, run_id=f"{owner}.{index}", actor=actor,
                               idempotency_key=f"{idempotency_key}.{index}", api_key=api_key, transport=transport)
                results.append({"proposal_id": pid, "status": item["status"]})
            except CollectionError as exc:
                results.append({"proposal_id": pid, "status": "failed", "reason": exc.reason})
    finally:
        repo.release_collection_sync_lock(owner)
    succeeded = sum(1 for item in results if item["status"] in ("success", "unchanged"))
    failed = len(results) - succeeded
    return {"status": "success" if failed == 0 else ("partial" if succeeded else "failed"), "planned": len(selected), "succeeded": succeeded, "failed": failed, "blocked": blocked, "results": results}
