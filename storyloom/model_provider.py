"""Provider-neutral model adapter. Transport is always explicitly injected."""
from __future__ import annotations
import hashlib, json, math, os, re, time
from dataclasses import dataclass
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
    def __post_init__(self):
        if not isinstance(self.enabled, bool): raise ModelProviderError("invalid_input")
        for n, lo, hi in (("timeout_seconds", 0, 300), ("max_attempts", 1, 8), ("max_input_chars", 1, 10_000_000), ("max_output_bytes", 1, 20_000_000)):
            v = getattr(self, n)
            if isinstance(v, bool) or not isinstance(v, (int,float)) or not lo < v <= hi: raise ModelProviderError("invalid_input")
        if self.max_attempts != int(self.max_attempts) or self.max_input_chars != int(self.max_input_chars) or self.max_output_bytes != int(self.max_output_bytes): raise ModelProviderError("invalid_input")
        if not isinstance(self.api_key_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.api_key_env): raise ModelProviderError("invalid_input")
        if not isinstance(self.prompt_version, str) or not self.prompt_version.strip() or len(self.prompt_version)>128: raise ModelProviderError("invalid_input")
        if self.enabled:
            if any(not isinstance(getattr(self,n),str) or not getattr(self,n).strip() or len(getattr(self,n))>128 for n in ("provider","model")): raise ModelProviderError("invalid_input")
            if not isinstance(self.base_url,str): raise ModelProviderError("invalid_input")
            try: p=urlsplit(self.base_url)
            except ValueError: raise ModelProviderError("invalid_input") from None
            if p.scheme!="https" or not p.hostname or p.username or p.password or p.query or p.fragment: raise ModelProviderError("invalid_input")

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
        self.config=config; self.transport=transport; self.sleep=sleep; self.records=[]; self._calls=0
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
        key=os.environ.get(c.api_key_env)
        if not key: raise ModelProviderError("missing_api_key")
        if self.transport is None: raise ModelProviderError("network_error")
        self._calls+=1; started=time.monotonic(); last="network_error"
        for attempt in range(1,c.max_attempts+1):
            try:
                result=self.transport(task=task,payload=payload,api_key=key,base_url=c.base_url,model=c.model,prompt_version=c.prompt_version,timeout=c.timeout_seconds)
                if isinstance(result,(str,bytes)):
                    rb=result.encode("utf-8") if isinstance(result,str) else result
                    if len(rb)>c.max_output_bytes: raise ModelProviderError("output_too_large")
                    try: result=json.loads(rb)
                    except Exception: raise ModelProviderError("invalid_output") from None
                ob=_bytes(result)
                if len(ob)>c.max_output_bytes: raise ModelProviderError("output_too_large")
                out=validate_model_output(task,result)
                usage=result.get("usage")
                if not isinstance(usage,(int,float)) or isinstance(usage,bool) or not math.isfinite(usage): usage=None
                self.records.append(ModelCallRecord(task,c.provider,c.model,c.prompt_version,"sha256:"+hashlib.sha256(raw).hexdigest(),"sha256:"+hashlib.sha256(ob).hexdigest(),attempt,int((time.monotonic()-started)*1000),usage))
                return out
            except ModelProviderError: raise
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
