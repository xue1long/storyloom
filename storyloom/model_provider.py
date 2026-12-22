"""Provider-neutral model adapter with a safe OpenAI-compatible transport."""
from __future__ import annotations
import hashlib, json, math, os, re, time
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
import urllib.request
import uuid
from urllib.request import Request, HTTPRedirectHandler
from typing import Any, Callable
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
    protocol: str = "openai_chat_completions"
    max_output_tokens: int = 4096
    temperature: float = 0.2
    def __post_init__(self):
        if not isinstance(self.enabled, bool): raise ModelProviderError("invalid_input")
        for n, lo, hi in (("timeout_seconds", 0, 300), ("max_attempts", 1, 8), ("max_input_chars", 1, 10_000_000), ("max_output_bytes", 1, 20_000_000)):
            v = getattr(self, n)
            if isinstance(v, bool) or not isinstance(v, (int,float)) or not lo < v <= hi: raise ModelProviderError("invalid_input")
        if self.max_attempts != int(self.max_attempts) or self.max_input_chars != int(self.max_input_chars) or self.max_output_bytes != int(self.max_output_bytes): raise ModelProviderError("invalid_input")
        if not isinstance(self.api_key_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.api_key_env): raise ModelProviderError("invalid_input")
        if self.protocol != "openai_chat_completions": raise ModelProviderError("invalid_config")
        if isinstance(self.max_output_tokens, bool) or not isinstance(self.max_output_tokens, int) or not 1 <= self.max_output_tokens <= 200_000: raise ModelProviderError("invalid_config")
        if isinstance(self.temperature, bool) or not isinstance(self.temperature, (int, float)) or not math.isfinite(self.temperature) or not 0 <= self.temperature <= 2: raise ModelProviderError("invalid_config")
        if not isinstance(self.prompt_version, str) or not self.prompt_version.strip() or len(self.prompt_version)>128: raise ModelProviderError("invalid_input")
        if self.enabled:
            if any(not isinstance(getattr(self,n),str) or not getattr(self,n).strip() or len(getattr(self,n))>128 for n in ("provider","model")): raise ModelProviderError("invalid_input")
            if not isinstance(self.base_url,str): raise ModelProviderError("invalid_input")
            try: p=urlsplit(self.base_url); port=p.port
            except ValueError: raise ModelProviderError("invalid_input") from None
            if p.scheme!="https" or not p.hostname or p.username or p.password or p.query or p.fragment: raise ModelProviderError("invalid_config")
            if port not in (None, 443): raise ModelProviderError("invalid_config")
            if not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}",self.provider) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}",self.model): raise ModelProviderError("invalid_config")

@dataclass(frozen=True)
class EgressPermission:
    access: str="unknown"; processing: str="unknown"; transfer_to_provider: str="unknown"
    rights_basis: str=""; provider: str=""; model: str=""
    def allows(self,c):
        return (self.access==self.processing==self.transfer_to_provider=="allowed" and isinstance(self.rights_basis,str) and bool(self.rights_basis.strip()) and self.provider==c.provider and self.model==c.model)
DataEgressPolicy=EgressPermission

@dataclass(frozen=True)
class ModelCallRecord:
    task: str; provider: str; model: str; prompt_version: str; input_sha256: str; output_sha256: str; attempts: int; duration_ms: int; usage: Any=None

    def __repr__(self):
        return (f"ModelCallRecord(task={self.task!r}, provider={self.provider!r}, model={self.model!r}, "
                f"prompt_version={self.prompt_version!r}, input_sha256={self.input_sha256!r}, "
                f"output_sha256={self.output_sha256!r}, attempts={self.attempts!r}, "
                f"duration_ms={self.duration_ms!r}, usage={self.usage!r})")


class ProviderRuntimeConfig:
    """Non-dataclass runtime wrapper; the credential is never part of config serialization."""
    __slots__ = ("_config", "_key")
    def __init__(self, config, key):
        self._config = config
        self._key = key
    def __getattr__(self, name):
        if name == "api_key": return self._key
        return getattr(self._config, name)
    def __repr__(self):
        return f"ProviderRuntimeConfig(provider={self.provider!r}, model={self.model!r}, protocol={self.protocol!r})"


_PLACEHOLDER_RE = re.compile(r"(?i)(?:^\s*$|FILL_|PLACEHOLDER|CHANGE_ME|YOUR[_ -])")

def _configured(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not _PLACEHOLDER_RE.search(value)

def load_provider_config_file(path):
    """Load only an explicitly named local config, never echoing its path or contents."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        raise ModelProviderError("invalid_config") from None
    if not isinstance(raw, dict): raise ModelProviderError("invalid_config")
    required = ("provider", "protocol", "base_url", "model", "prompt_version", "reviewer", "raw_retention")
    if any(not _configured(raw.get(k)) for k in required): raise ModelProviderError("invalid_config")
    egress = raw.get("data_egress")
    if not isinstance(egress, dict): raise ModelProviderError("permission_denied")
    for name in ("access", "processing", "transfer_to_provider"):
        if not _configured(egress.get(name)): raise ModelProviderError("permission_denied")
    if egress.get("transfer_to_provider") != "allowed" or not _configured(egress.get("rights_basis")) or raw.get("raw_retention") not in ("allowed", "denied"):
        raise ModelProviderError("permission_denied")
    if raw.get("protocol") != "openai_chat_completions": raise ModelProviderError("invalid_config")
    # Validate all non-secret fields before resolving or retaining a key.
    if not _configured(raw.get("api_key_env", "STORYLOOM_MODEL_API_KEY")):
        raise ModelProviderError("invalid_config")
    try:
        cfg = ModelProviderConfig(enabled=True, provider=raw["provider"], protocol=raw["protocol"], base_url=raw["base_url"], model=raw["model"], prompt_version=raw["prompt_version"], timeout_seconds=raw.get("timeout_seconds",30), max_attempts=raw.get("max_attempts",3), max_input_chars=raw.get("max_input_chars",100000), max_output_bytes=raw.get("max_output_bytes",1000000), max_output_tokens=raw.get("max_output_tokens",4096), temperature=raw.get("temperature",0.2), api_key_env=raw.get("api_key_env","STORYLOOM_MODEL_API_KEY"))
    except ModelProviderError as exc:
        raise ModelProviderError("invalid_config") from None
    permission = EgressPermission(egress.get("access"), egress.get("processing"), egress.get("transfer_to_provider"), egress.get("rights_basis"), cfg.provider, cfg.model)
    if not permission.allows(cfg): raise ModelProviderError("permission_denied")
    key = raw.get("api_key")
    if not _configured(key):
        key = os.environ.get(cfg.api_key_env, "")
    if not _configured(key): raise ModelProviderError("missing_api_key")
    # Keep the credential outside dataclass/asdict and all reportable config fields.
    return ProviderRuntimeConfig(cfg, key), permission


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ModelProviderError("redirect_rejected")

class OpenAIChatCompletionsTransport:
    """Bounded HTTPS urllib transport; tests should inject a fake opener/transport."""
    def __init__(self, *, opener=None, session_id=None):
        if session_id is None:
            session_id = uuid.uuid4().hex
        if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", session_id):
            raise ModelProviderError("invalid_config")
        self.session_id = session_id
        # An empty ProxyHandler map disables urllib's implicit HTTP(S)_PROXY lookup.
        self.opener = opener if opener is not None else urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()
        )

    def __call__(self, *, task, payload, api_key, base_url, model, prompt_version, timeout, max_output_bytes=1_000_000, max_output_tokens=4096, temperature=0.2):
        try:
            from .pipeline import template_text
        except ImportError:
            from pipeline import template_text  # type: ignore
        stage_template = template_text(task)
        types = "idea, character, relationship, plot, conflict, world, scene, dialogue, domain_knowledge, technique"
        if task == "extract":
            stage_shape = (
                'Return exactly one strict JSON object shaped as {"candidates":[...],"warnings":[string,...]}. '
                'Each candidate must have: type, summary, observed_facts, interpretation, uncertainties, potential_use, evidence. '
                f'type must be exactly one lowercase English literal: {types}. '
                'summary is a non-empty string; observed_facts is a non-empty string array; interpretation is a string or string array; '
                'uncertainties is a required string array (it may be empty); potential_use is a non-empty string or non-empty string array. '
                'evidence is a non-empty array; each item is {"anchor":"pXXXX"} or {"anchors":["pXXXX",...]}, optionally with quote. '
                'Every anchor must be an exact real anchor from the request anchors/paragraphs, never invented. '
                'A quote, if provided, must be an exact substring of its corresponding paragraph and at most 500 characters; omit quote if uncertain. '
                'If no high-value candidate has verifiable evidence, return an empty candidates array. Return at most 5 candidates. '
                'Do not include approval, approved, approver, or status=approved fields; do not include path, command, URL, or execution fields.'
            )
        else:
            stage_shape = (
                'Return exactly one strict JSON object shaped as {"cards":[...]}. Each card must have: type, title, mechanism, tags, conditions, use_cases, limits, uncertainties, evidence. '
                f'type must be exactly one lowercase English literal from {types} and must equal the input candidate type. '
                'title and mechanism are non-empty strings; tags, conditions, use_cases, limits, and uncertainties are required string arrays. '
                'evidence is a non-empty array that inherits a valid anchor from the input candidate; each item is {"anchor":"pXXXX"} or {"anchors":["pXXXX",...]}, optionally with quote. '
                'A quote, if provided, must be an exact substring of its corresponding paragraph and at most 500 characters; omit quote if uncertain. '
                'original_example is optional, must be a string clearly labeled as fictional, and must not copy source text or an original work. '
                'Do not include approval, approved, approver, or status fields except status="draft"; do not include path, URL, command, or execution fields. '
                'Return at most 3 cards; if no card qualifies, return an empty cards array.'
            )
        system = (
            stage_template + "\n\n"
            "Storyloom output contract. Prompt version: " + prompt_version + ".\n"
            + stage_shape + " Do not include approval or approved fields. Never approve, "
            "write to a system, or perform any external operation. Return JSON only, "
            "without markdown fences or explanatory text."
        )
        body = json.dumps({"model": model, "messages": [{"role":"system","content":system},{"role":"user","content":json.dumps(payload,ensure_ascii=False,separators=(",",":"))}], "temperature":temperature,"max_tokens":max_output_tokens},ensure_ascii=False,separators=(",",":"),allow_nan=False).encode("utf-8")
        req = Request(base_url.rstrip("/") + "/chat/completions", data=body, method="POST", headers={
            "Authorization":"Bearer " + api_key, "Content-Type":"application/json",
            "User-Agent":"Storyloom/0.1 (local research client)",
            "x-opencode-session":self.session_id,
        })
        try:
            with self.opener.open(req, timeout=timeout) as response:
                status = getattr(response,"status",200)
                if status < 200 or status >= 300: raise _HttpStatus(status)
                raw = response.read(max_output_bytes + 1)
        except HTTPError as exc:
            raise _HttpStatus(exc.code) from None
        except ModelProviderError: raise
        except TimeoutError: raise
        except Exception as exc:
            status = getattr(exc,"status_code",None)
            if isinstance(status,int): raise _HttpStatus(status) from None
            raise ModelProviderError("network_error") from None
        if len(raw) > max_output_bytes: raise ModelProviderError("output_too_large")
        try: envelope = json.loads(raw)
        except Exception: raise ModelProviderError("invalid_output") from None
        try: content = envelope["choices"][0]["message"]["content"]
        except Exception: raise ModelProviderError("invalid_output") from None
        if not isinstance(content,str) or not content.strip(): raise ModelProviderError("invalid_output")
        stripped = content.strip()
        if stripped.startswith("```json") and stripped.endswith("```"): stripped = stripped[7:-3].strip()
        try: value = json.loads(stripped)
        except Exception: raise ModelProviderError("invalid_output") from None
        if not isinstance(value,dict): raise ModelProviderError("invalid_output")
        usage = envelope.get("usage")
        if not isinstance(usage,dict): usage = None
        return {**value, "usage": usage}

class _HttpStatus(Exception):
    def __init__(self,status): self.status_code=status

def _bytes(v):
    try: return json.dumps(v,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode("utf-8")
    except Exception: raise ModelProviderError("invalid_input") from None

def validate_model_output(task, value):
    k="candidates" if task=="extract" else "cards"
    if not isinstance(value,dict) or not isinstance(value.get(k),list) or (task=="extract" and not isinstance(value.get("warnings",[]),list)): raise ModelProviderError("invalid_output")
    bad={"approved","approval","approver","approved_at","approval_id","approval_revision","approval_status"}
    def visit(x):
        if isinstance(x,dict):
            if any(isinstance(key,str) and key.lower() in bad for key in x): raise ModelProviderError("invalid_output")
            for y in x.values(): visit(y)
        elif isinstance(x,list):
            for y in x: visit(y)
        elif not isinstance(x,(str,int,float,bool,type(None))) or isinstance(x,float) and not math.isfinite(x): raise ModelProviderError("invalid_output")
    visit(value); return value

class ModelProvider:
    provider_type="model"
    def __init__(self,config,transport=None,*,sleep=time.sleep):
        self.config=config; self.transport=transport if transport is not None else OpenAIChatCompletionsTransport(); self.sleep=sleep; self.records=[]; self._calls=0
    def call(self,task,payload,permission,budget=None):
        c=self.config
        if not c.enabled: raise ModelProviderError("disabled")
        if not isinstance(permission,EgressPermission) or not permission.allows(c): raise ModelProviderError("permission_denied")
        if task not in ("extract","distill") or not isinstance(payload,(dict,list,str,int,float,bool)) or payload is None: raise ModelProviderError("invalid_input")
        raw=_bytes(payload); chars=len(raw.decode("utf-8"))
        if chars>c.max_input_chars: raise ModelProviderError("invalid_input")
        if budget is not None:
            if not isinstance(budget,dict) or set(budget)-{"max_calls","max_input_chars"}: raise ModelProviderError("invalid_input")
            for k in budget:
                v=budget[k]
                if isinstance(v,bool) or not isinstance(v,int) or v<1: raise ModelProviderError("invalid_input")
            if budget.get("max_input_chars",c.max_input_chars)<chars or self._calls>=budget.get("max_calls",10**9): raise ModelProviderError("budget_exhausted")
        key=getattr(c, "api_key", "") or os.environ.get(c.api_key_env)
        if not key: raise ModelProviderError("missing_api_key")
        transport=self.transport
        self._calls+=1; started=time.monotonic(); last="network_error"
        for attempt in range(1,c.max_attempts+1):
            try:
                result=transport(task=task,payload=payload,api_key=key,base_url=c.base_url,model=c.model,prompt_version=c.prompt_version,timeout=c.timeout_seconds,max_output_bytes=c.max_output_bytes,max_output_tokens=c.max_output_tokens,temperature=c.temperature)
                if isinstance(result,(str,bytes)):
                    rb=result.encode("utf-8") if isinstance(result,str) else result
                    if len(rb)>c.max_output_bytes: raise ModelProviderError("output_too_large")
                    try: result=json.loads(rb)
                    except Exception: raise ModelProviderError("invalid_output") from None
                ob=_bytes(result)
                if len(ob)>c.max_output_bytes: raise ModelProviderError("output_too_large")
                out=validate_model_output(task,result)
                usage=result.get("usage")
                if isinstance(usage,dict):
                    usage={k:v for k,v in usage.items() if isinstance(k,str) and isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v)} or None
                elif not isinstance(usage,(int,float)) or isinstance(usage,bool) or not math.isfinite(usage): usage=None
                self.records.append(ModelCallRecord(task,c.provider,c.model,c.prompt_version,"sha256:"+hashlib.sha256(raw).hexdigest(),"sha256:"+hashlib.sha256(ob).hexdigest(),attempt,int((time.monotonic()-started)*1000),usage))
                return {k:v for k,v in out.items() if k != "usage"}
            except ModelProviderError as exc:
                if exc.reason in ("output_too_large", "invalid_output", "redirect_rejected"): raise
                last=exc.reason
                if last not in ("timeout", "network_error") and not last.startswith("http_status=429") and not re.fullmatch(r"http_status=5\d\d",last): raise
            except TimeoutError: last="timeout"
            except Exception as exc:
                status=getattr(exc,"status_code",None)
                if status==429 or isinstance(status,int) and 500<=status<=599: last=f"http_status={status}"
                elif isinstance(status,int) and 400<=status<=499: raise ModelProviderError(f"http_status={status}") from None
                else: raise ModelProviderError("network_error") from None
            if attempt<c.max_attempts: self.sleep(min(.25*2**(attempt-1),2))
        raise ModelProviderError(last)
    def extract(self,request,permission=None,budget=None): return self.call("extract",request,permission,budget)
    def distill(self,request,permission=None,budget=None): return self.call("distill",request,permission,budget)
HttpModelProvider=ModelProvider
