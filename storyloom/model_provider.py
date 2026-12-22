"""Offline-safe, provider-neutral model adapter with explicit egress consent."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit


class ModelProviderError(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class ModelProviderConfig:
    enabled: bool = False
    provider: str = ""
    base_url: str = ""
    model: str = ""
    prompt_version: str = "v1"
    timeout_seconds: float = 30
    max_attempts: int = 3
    max_input_chars: int = 100_000
    max_output_bytes: int = 1_000_000
    api_key_env: str = "STORYLOOM_MODEL_API_KEY"

    def __post_init__(self):
        if not isinstance(self.enabled, bool): raise ModelProviderError("invalid_input")
        for name in ("provider", "model", "prompt_version", "api_key_env"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip() or len(value) > 128: raise ModelProviderError("invalid_input")
        if self.api_key_env != self.api_key_env.strip() or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", self.api_key_env): raise ModelProviderError("invalid_input")
        if not isinstance(self.base_url, str): raise ModelProviderError("invalid_input")
        parts = urlsplit(self.base_url)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment: raise ModelProviderError("invalid_input")
        if not (0 < self.timeout_seconds <= 300 and 1 <= self.max_attempts <= 8 and 1 <= self.max_input_chars <= 10_000_000 and 1 <= self.max_output_bytes <= 20_000_000): raise ModelProviderError("invalid_input")


@dataclass(frozen=True)
class EgressPermission:
    access: str = "unknown"
    processing: str = "unknown"
    transfer_to_provider: str = "unknown"
    rights_basis: str = ""
    provider: str = ""
    model: str = ""

    def allows(self, config: ModelProviderConfig) -> bool:
        return (self.access == self.processing == self.transfer_to_provider == "allowed" and bool(self.rights_basis.strip()) and self.provider == config.provider and self.model == config.model)


DataEgressPolicy = EgressPermission


@dataclass
class ModelCallRecord:
    task: str
    provider: str
    model: str
    prompt_version: str
    input_sha256: str
    output_sha256: str
    attempts: int
    duration_ms: int
    usage: Any = None


def _canonical(value: Any) -> bytes:
    try: return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except Exception: raise ModelProviderError("invalid_input") from None


def _validate_output(task: str, value: Any) -> dict[str, Any]:
    key = "candidates" if task == "extract" else "cards"
    if not isinstance(value, dict) or not isinstance(value.get(key), list): raise ModelProviderError("invalid_output")
    if task == "extract" and not isinstance(value.get("warnings", []), list): raise ModelProviderError("invalid_output")
    forbidden = {"approved", "approval", "approved_at", "approver", "approval_id"}
    def check(x):
        if isinstance(x, dict):
            if forbidden.intersection(k.lower() for k in x): raise ModelProviderError("invalid_output")
            for v in x.values(): check(v)
        elif isinstance(x, list):
            for v in x: check(v)
        elif not isinstance(x, (str, int, float, bool, type(None))): raise ModelProviderError("invalid_output")
    check(value)
    return value


class ModelProvider:
    """Injected transport is the only call seam; this class has no approval or DB API."""
    provider_type = "model"

    def __init__(self, config: ModelProviderConfig, transport: Callable[..., Any] | None = None, *, sleep: Callable[[float], None] = time.sleep):
        self.config, self.transport, self.sleep = config, transport, sleep
        self.records: list[ModelCallRecord] = []

    def call(self, task: str, payload: Any, permission: EgressPermission | None, budget: Any = None) -> dict[str, Any]:
        c = self.config
        if not c.enabled: raise ModelProviderError("disabled")
        if permission is None or not permission.allows(c): raise ModelProviderError("permission_denied")
        if task not in ("extract", "distill"): raise ModelProviderError("invalid_input")
        raw = _canonical(payload)
        if len(raw.decode("utf-8")) > c.max_input_chars: raise ModelProviderError("invalid_input")
        if budget is not None:
            if isinstance(budget, dict) and (budget.get("max_calls", 1) < 1 or budget.get("max_input_chars", c.max_input_chars) < len(raw.decode("utf-8"))): raise ModelProviderError("budget_exhausted")
        key = os.environ.get(c.api_key_env)
        if not key: raise ModelProviderError("missing_api_key")
        if self.transport is None: raise ModelProviderError("network_error")
        started, last = time.monotonic(), None
        for attempt in range(1, c.max_attempts + 1):
            try:
                result = self.transport(task=task, payload=payload, api_key=key, base_url=c.base_url, model=c.model, timeout=c.timeout_seconds)
                if isinstance(result, (str, bytes)):
                    if len(result.encode() if isinstance(result, str) else result) > c.max_output_bytes: raise ModelProviderError("output_too_large")
                    result = json.loads(result)
                out = _validate_output(task, result)
                outbytes = _canonical(out)
                if len(outbytes) > c.max_output_bytes: raise ModelProviderError("output_too_large")
                self.records.append(ModelCallRecord(task,c.provider,c.model,c.prompt_version,"sha256:"+hashlib.sha256(raw).hexdigest(),"sha256:"+hashlib.sha256(outbytes).hexdigest(),attempt,int((time.monotonic()-started)*1000),None))
                return out
            except ModelProviderError: raise
            except TimeoutError: last = "timeout"
            except Exception as exc:
                status = getattr(exc, "status_code", None)
                if status == 429 or isinstance(status, int) and 500 <= status <= 599: last = f"http_status={status}"
                elif isinstance(status, int): raise ModelProviderError(f"http_status={status}") from None
                else: raise ModelProviderError("network_error") from None
            if attempt < c.max_attempts: self.sleep(min(0.25 * (2 ** (attempt-1)), 2))
        raise ModelProviderError(last or "network_error")

    def extract(self, request: dict[str, Any], permission: EgressPermission | None = None, budget: Any = None) -> dict[str, Any]: return self.call("extract", request, permission, budget)
    def distill(self, request: dict[str, Any], permission: EgressPermission | None = None, budget: Any = None) -> dict[str, Any]: return self.call("distill", request, permission, budget)


HttpModelProvider = ModelProvider
validate_model_output = _validate_output
