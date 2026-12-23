"""Deterministic G-gate checks and Q-review preparation for NML V1.2 R2.

Offline, standard-library-only helpers used by the minimal
Extract -> Distill -> Validate -> pending-review pipeline.

Important boundaries:

* Nothing in this module approves anything.  ``PASS``, ``NEEDS_REVIEW`` and
  ``REJECT`` are *review recommendations* for a real human reviewer; a model
  or program must never turn its own output into an approval.
* Gate codes are deterministic and safe to store in run reports: they only
  contain fixed identifiers and field names, never raw source text, values
  or host paths.
* ``evaluate_candidate_gates`` and ``evaluate_card_gates`` are pure functions
  and can be reused by hand-off validators and tests without a database.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

ALLOWED_TYPES = (
    "idea",
    "character",
    "relationship",
    "plot",
    "conflict",
    "world",
    "scene",
    "dialogue",
    "domain_knowledge",
    "technique",
)
_ALLOWED_TYPES_SET = frozenset(ALLOWED_TYPES)

# NML-STD-001 section 2.3: research perspective -> default primary type and
# the types that are allowed when the use is genuinely different.
PERSPECTIVE_TYPES: dict[str, tuple[str, ...]] = {
    "M01": ("idea", "world", "plot"),
    "M02": ("character", "technique"),
    "M03": ("relationship", "conflict"),
    "M04": ("plot", "conflict"),
    "M05": ("conflict", "relationship"),
    "M06": ("scene", "technique"),
    "M07": ("world", "domain_knowledge"),
    "M08": ("world", "relationship", "conflict"),
    "M09": ("dialogue", "technique"),
    "M10": ("technique", "plot"),
    "M11": ("technique", "scene"),
    "M12": ("technique", "scene"),
    "M13": ("idea", "technique", "conflict"),
    "M14": ("technique", "world", "scene"),
    "M15": ("domain_knowledge", "world"),
    "M16": ALLOWED_TYPES,
}
PERSPECTIVE_IDS = tuple(f"M{i:02d}" for i in range(1, 17))

GATE_IDS = ("G01", "G02", "G03", "G04", "G05", "G06")
GATE_QUESTIONS = {
    "G01": "permission and authority scope",
    "G02": "structure, type and state",
    "G03": "evidence anchors and quoted support",
    "G04": "identity and exact duplicate",
    "G05": "environment isolation (no path/URL/exec fields)",
    "G06": "no approval or publication claim",
}
Q_IDS = ("Q01", "Q02", "Q03", "Q04", "Q05", "Q06")
Q_QUESTIONS = {
    "Q01": "fact, interpretation and original example are separated",
    "Q02": "evidence actually supports the stated facts/mechanism",
    "Q03": "clear creative problem and useful value",
    "Q04": "conditions, limits and uncertainties are sufficient",
    "Q05": "no copying, overreach or protected-expression leakage",
    "Q06": "independent value / supplement versus existing cards",
}

DISCLAIMER = (
    "Offline synthetic/engineering quality pre-check only. "
    "PASS/NEEDS_REVIEW/REJECT are review recommendations, never approval; "
    "explicit human approval is required before a card becomes eligible."
)

MAX_FIELD_LEN = 4000
MAX_MECHANISM_LEN = 20_000
MAX_LIST_ITEMS = 200
MAX_PAYLOAD_CHARS = 100_000

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SHA_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

# Fields that would try to smuggle authority, network/tool access or host
# paths into a candidate/card payload.  They are rejected by G05/G06.
_FORBIDDEN_FIELDS = frozenset(
    {
        "tool_calls",
        "tool_call",
        "commands",
        "command",
        "shell",
        "exec",
        "execute",
        "file_path",
        "filepath",
        "path",
        "file",
        "url",
        "uri",
        "network",
        "http_request",
        "system_prompt",
        "permissions",
        "permission",
        "grant",
        "granted",
        "actor",
        "authority",
        "secret",
        "token",
        "api_key",
        "password",
    }
)
_APPROVAL_FIELDS = (
    "approved",
    "approval",
    "approvals",
    "approval_status",
    "review",
    "reviewed",
    "reviewer",
    "auto_approve",
    "auto_approved",
    "publish",
    "published",
    "published_at",
    "is_approved",
    "permission_override",
)
_APPROVAL_STATUSES = frozenset({"approved", "published", "live"})
_SAFE_STATUSES = frozenset({"candidate", "draft", "proposed", "pending_review", "needs_review"})

_UNSAFE_STRING_PATTERNS = (
    (re.compile(r"[A-Za-z]:[\\/]"), "host_absolute_path"),
    (re.compile(r"^\\\\[^\\]+\\"), "host_absolute_path"),
    (re.compile(r"(?i)\b(?:file|https?|ftp|s3)://"), "external_reference_scheme"),
    (
        re.compile(r"(?<![\w])/(?:home|Users|etc|var|tmp|root|proc|sys|mnt|opt)/"),
        "host_absolute_path",
    ),
    (re.compile(r"\x00"), "control_character"),
)

_HYPOTHETICAL_MARKERS = re.compile(
    r"(?i)(假想|假设|原创|虚构|迁移|重新设计|hypothetical|fictional|synthetic|original\s+(?:example|migration))"
)


def _canonical(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _sha(raw: str | bytes) -> str:
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _safe_key(key: Any) -> str:
    if isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", key):
        return key
    return "field"


def _is_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA_RE.fullmatch(value))


def _truthy_claim(value: Any) -> bool:
    """Return True when a value looks like an authority/approval assertion."""
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0:
        return False
    if isinstance(value, str):
        stripped = value.strip().lower()
        if stripped in ("", "false", "no", "none", "null", "0", "draft", "pending", "unapproved", "not_approved"):
            return False
        return True
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) > 0
    return True


def similarity_terms(text: Any) -> set[str]:
    """Language-light term set used for near-duplicate hints only."""
    if not isinstance(text, str):
        return set()
    terms = set(re.findall(r"\w+", text.casefold()))
    cjk = "".join(re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]", text))
    terms.update(cjk[i:i + 2] for i in range(max(0, len(cjk) - 1)))
    if len(cjk) == 1:
        terms.add(cjk)
    return terms


def similarity_score(left: str, right: str) -> float:
    a = similarity_terms(left)
    b = similarity_terms(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _verbatim_overlap(candidate_texts: list[str], paragraph_texts: list[str], *, min_len: int = 20) -> bool:
    """Conservative long-substring check for possible copy/paste from source."""
    if not paragraph_texts:
        return False
    haystack = "\n".join(t for t in candidate_texts if isinstance(t, str))
    if len(haystack) < min_len:
        return False
    for text in paragraph_texts:
        if not isinstance(text, str):
            continue
        if len(text) < min_len:
            continue
        step = max(1, min_len // 2)
        for start in range(0, len(text) - min_len + 1, step):
            if text[start:start + min_len] in haystack:
                return True
    return False


# ---------------------------------------------------------------------------
# anchor/evidence normalization helpers
# ---------------------------------------------------------------------------

def _anchor_context(
    available_anchors: Any,
    *,
    source_id: str | None = None,
    version_id: str | None = None,
    paragraphs: Any = None,
) -> dict[str, Any]:
    """Normalize the many convenient forms of ``available_anchors``.

    Accepted forms:
    * iterable of anchor strings or paragraph/anchor dicts;
    * mapping ``anchor -> text``;
    * context dict with ``anchors`` (iterable or mapping), optional
      ``source_id``, ``version_id``, ``paragraphs`` and ``allowed``.
    """
    anchors: set[str] = set()
    texts: dict[str, str] = {}
    ctx_sid = source_id
    ctx_vid = version_id
    allowed = True

    def add_anchor(item: Any) -> None:
        if isinstance(item, str):
            value = item.strip()
            if value:
                anchors.add(value)
        elif isinstance(item, dict):
            anchor = item.get("anchor", item.get("anchor_id"))
            if isinstance(anchor, str) and anchor.strip():
                value = anchor.strip()
                anchors.add(value)
                text = item.get("text", item.get("paragraph_text"))
                if isinstance(text, str):
                    texts[value] = text

    def add_mapping(mapping: dict[Any, Any]) -> None:
        for key, value in mapping.items():
            if isinstance(key, str) and key.strip():
                anchor = key.strip()
                anchors.add(anchor)
                if isinstance(value, str):
                    texts[anchor] = value
                elif isinstance(value, dict):
                    text = value.get("text", value.get("paragraph_text"))
                    if isinstance(text, str):
                        texts[anchor] = text

    def add_paragraphs(value: Any) -> None:
        if isinstance(value, dict):
            add_mapping(value)
        elif isinstance(value, (list, tuple)):
            for item in value:
                add_anchor(item)
        elif isinstance(value, str):
            add_anchor(value)

    def add_anchor_value(value: Any) -> None:
        if isinstance(value, dict):
            add_mapping(value)
        elif isinstance(value, (list, tuple, set, frozenset)):
            for item in value:
                add_anchor(item)
        else:
            add_anchor(value)

    if isinstance(available_anchors, dict):
        context_keys = {"anchors", "paragraphs", "source_id", "version_id", "allowed"}
        if context_keys & set(available_anchors):
            if "allowed" in available_anchors and available_anchors.get("allowed") is False:
                allowed = False
            if isinstance(available_anchors.get("source_id"), str) and available_anchors["source_id"].strip():
                ctx_sid = available_anchors["source_id"].strip()
            if isinstance(available_anchors.get("version_id"), str) and available_anchors["version_id"].strip():
                ctx_vid = available_anchors["version_id"].strip()
            if "anchors" in available_anchors:
                add_anchor_value(available_anchors.get("anchors"))
            if "paragraphs" in available_anchors:
                add_paragraphs(available_anchors.get("paragraphs"))
        else:
            add_mapping(available_anchors)
    elif isinstance(available_anchors, (list, tuple, set, frozenset)):
        for item in available_anchors:
            add_anchor(item)
    elif isinstance(available_anchors, str):
        add_anchor(available_anchors)

    if paragraphs is not None:
        add_paragraphs(paragraphs)

    return {
        "anchors": anchors,
        "texts": texts,
        "source_id": ctx_sid,
        "version_id": ctx_vid,
        "allowed": allowed,
    }


def _evidence_key(evidence: Any) -> list[tuple[str, str, str]]:
    """Canonicalize evidence to sorted unique ``(source_id, version_id, anchor)``."""
    out: list[tuple[str, str, str]] = []
    if not isinstance(evidence, list):
        return out
    for item in evidence:
        if isinstance(item, str):
            anchor = item.strip()
            if anchor:
                out.append(("*", "*", anchor))
        elif isinstance(item, dict):
            sid = item.get("source_id", item.get("source", "*"))
            vid = item.get("version_id", item.get("version", "*"))
            sid = sid.strip() if isinstance(sid, str) and sid.strip() else "*"
            vid = vid.strip() if isinstance(vid, str) and vid.strip() else "*"
            anchors: list[str] = []
            anchor = item.get("anchor")
            if isinstance(anchor, str) and anchor.strip():
                anchors.append(anchor.strip())
            multi = item.get("anchors")
            if isinstance(multi, list):
                for value in multi:
                    if isinstance(value, str) and value.strip():
                        anchors.append(value.strip())
            for a in anchors:
                out.append((sid, vid, a))
    return sorted(set(out))


def _evidence_anchor_match(
    sid: str, vid: str, anchor: str, candidate_key: set[tuple[str, str, str]]
) -> bool:
    for csid, cvid, canchor in candidate_key:
        if canchor != anchor:
            continue
        if sid not in ("*", "") and csid not in ("*", "", sid):
            continue
        if vid not in ("*", "") and cvid not in ("*", "", vid):
            continue
        return True
    return False


def _scan_unsafe(value: Any, *, skip_keys: frozenset[str] = frozenset()) -> list[str]:
    """Return safe codes for path/URL/tool/control-character leakage."""
    codes: list[str] = []
    seen: set[str] = set()

    def add(code: str) -> None:
        if code not in seen:
            seen.add(code)
            codes.append(code)

    def walk(node: Any, depth: int) -> None:
        if depth > 12:
            return
        if isinstance(node, dict):
            for key, item in node.items():
                if isinstance(key, str):
                    lowered = key.strip().lower()
                    if lowered in _FORBIDDEN_FIELDS and lowered not in skip_keys:
                        add(f"forbidden_field:{_safe_key(lowered)}")
                    for pattern, code in _UNSAFE_STRING_PATTERNS:
                        if pattern.search(key):
                            add(f"unsafe_key:{_safe_key(code)}")
                if isinstance(item, (dict, list, tuple)):
                    walk(item, depth + 1)
                elif isinstance(item, str):
                    scan_text(item)
        elif isinstance(node, (list, tuple)):
            for item in node:
                if isinstance(item, (dict, list, tuple)):
                    walk(item, depth + 1)
                elif isinstance(item, str):
                    scan_text(item)
        elif isinstance(node, str):
            scan_text(node)

    def scan_text(text: str) -> None:
        for pattern, code in _UNSAFE_STRING_PATTERNS:
            if pattern.search(text):
                add(code)

    walk(value, 0)
    return codes


def _find_approval_claims(value: Any, *, depth: int = 0, limit: int = 3) -> list[str]:
    codes: list[str] = []
    if depth > 8 or len(codes) >= limit:
        return codes
    if isinstance(value, dict):
        for key, item in value.items():
            if len(codes) >= limit:
                break
            if isinstance(key, str) and key.strip().lower() in _APPROVAL_FIELDS:
                if _truthy_claim(item):
                    codes.append(f"approval_claim:{_safe_key(key.strip().lower())}")
                    continue
            if isinstance(item, (dict, list, tuple)):
                codes.extend(_find_approval_claims(item, depth=depth + 1, limit=limit - len(codes)))
    elif isinstance(value, (list, tuple)):
        for item in value:
            if len(codes) >= limit:
                break
            if isinstance(item, (dict, list, tuple)):
                codes.extend(_find_approval_claims(item, depth=depth + 1, limit=limit - len(codes)))
    return codes


def _evidence_anchor_list(item: Any) -> tuple[list[str], str | None, str | None, str | None, str | None]:
    """Return (anchors, sid, vid, quote, error_code) for one evidence item."""
    if isinstance(item, str):
        anchor = item.strip()
        if not anchor:
            return [], None, None, None, "invalid_evidence_item"
        return [anchor], None, None, None, None
    if not isinstance(item, dict):
        return [], None, None, None, "invalid_evidence_item"
    anchors: list[str] = []
    anchor = item.get("anchor")
    if anchor is not None:
        if not isinstance(anchor, str) or not anchor.strip():
            return [], None, None, None, "invalid_evidence_anchor"
        anchors.append(anchor.strip())
    multi = item.get("anchors")
    if multi is not None:
        if not isinstance(multi, list):
            return [], None, None, None, "invalid_evidence_anchors"
        for value in multi:
            if not isinstance(value, str) or not value.strip():
                return [], None, None, None, "invalid_evidence_anchors"
            anchors.append(value.strip())
    if not anchors:
        return [], None, None, None, "missing_anchor"
    sid = item.get("source_id")
    vid = item.get("version_id")
    if sid is not None and (not isinstance(sid, str) or not sid.strip()):
        return [], None, None, None, "invalid_evidence_source"
    if vid is not None and (not isinstance(vid, str) or not vid.strip()):
        return [], None, None, None, "invalid_evidence_version"
    quote = item.get("quote")
    if quote is not None and not isinstance(quote, str):
        return [], None, None, None, "invalid_evidence_quote"
    return (
        anchors,
        sid.strip() if isinstance(sid, str) else None,
        vid.strip() if isinstance(vid, str) else None,
        quote,
        None,
    )


# ---------------------------------------------------------------------------
# fingerprints
# ---------------------------------------------------------------------------

def candidate_fingerprint(payload: Any) -> str | None:
    """Deterministic exact-duplicate fingerprint for a candidate payload."""
    if not isinstance(payload, dict):
        return None
    core = {
        "type": payload.get("type"),
        "summary": payload.get("summary"),
        "observed_facts": payload.get("observed_facts"),
        "interpretation": payload.get("interpretation"),
        "potential_use": payload.get("potential_use"),
        "uncertainties": payload.get("uncertainties"),
        "evidence": [list(x) for x in _evidence_key(payload.get("evidence"))],
    }
    try:
        return _sha(_canonical(core))
    except (TypeError, ValueError):
        return None


def _card_content_fields(content: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": content.get("type"),
        "title": content.get("title"),
        "mechanism": content.get("mechanism"),
        "tags": content.get("tags", []),
        "conditions": content.get("conditions", []),
        "use_cases": content.get("use_cases", []),
        "limits": content.get("limits", []),
        "uncertainties": content.get("uncertainties", []),
        "original_example": content.get("original_example"),
    }


def card_fingerprint(content: Any) -> str | None:
    """Deterministic exact-duplicate fingerprint for card content."""
    if not isinstance(content, dict):
        return None
    core = _card_content_fields(content)
    core["evidence"] = [list(x) for x in _evidence_key(content.get("evidence"))]
    try:
        return _sha(_canonical(core))
    except (TypeError, ValueError):
        return None


def _semantic_card_identity(content: dict[str, Any]) -> dict[str, Any] | None:
    """Keep the card's full applicability in its identity across evidence sources."""
    core = _card_content_fields(content)
    for field in ("type", "title", "mechanism"):
        value = core[field]
        if not isinstance(value, str) or not value.strip():
            return None
        core[field] = " ".join(value.casefold().split())
    return core


# ---------------------------------------------------------------------------
# shared gate helpers
# ---------------------------------------------------------------------------

def _new_gates() -> dict[str, dict[str, Any]]:
    return {gid: {"status": "PASS", "codes": []} for gid in GATE_IDS}


def _fail(gates: dict[str, dict[str, Any]], gid: str, code: str) -> None:
    gate = gates[gid]
    gate["status"] = "FAIL"
    if code not in gate["codes"]:
        gate["codes"].append(code)


def _gate_summary(gates: dict[str, dict[str, Any]]) -> dict[str, str]:
    return {gid: gates[gid]["status"] for gid in GATE_IDS}


def _failed_gates(gates: dict[str, dict[str, Any]]) -> list[str]:
    return [gid for gid in GATE_IDS if gates[gid]["status"] == "FAIL"]


def _reasons(gates: dict[str, dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for gid in GATE_IDS:
        for code in gates[gid]["codes"]:
            out.append(f"{gid}:{code}")
    return out


def _q_item(qid: str, status: str, notes: list[str] | None = None) -> dict[str, Any]:
    return {
        "id": qid,
        "question": Q_QUESTIONS[qid],
        "status": status,
        "notes": list(notes or []),
    }


def _check_string_list(
    gates: dict[str, dict[str, Any]],
    payload: dict[str, Any],
    field: str,
    *,
    required: bool,
    non_empty: bool,
    max_items: int = MAX_LIST_ITEMS,
    max_len: int = MAX_FIELD_LEN,
) -> list[str]:
    """Validate a list-of-strings field and return the cleaned list."""
    if field not in payload:
        if required:
            _fail(gates, "G02", f"missing_field:{field}")
        return []
    value = payload[field]
    if not isinstance(value, list):
        _fail(gates, "G02", f"field_wrong_type:{field}")
        return []
    if len(value) > max_items:
        _fail(gates, "G02", f"field_too_large:{field}")
        return []
    if non_empty and not value:
        _fail(gates, "G02", f"empty_field:{field}")
        return []
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str):
            _fail(gates, "G02", f"field_wrong_type:{field}")
            return []
        text = item.strip()
        if not text:
            _fail(gates, "G02", f"empty_item:{field}")
            return []
        if len(text) > max_len:
            _fail(gates, "G02", f"field_too_large:{field}")
            return []
        cleaned.append(text)
    return cleaned


def _validate_perspective_and_type(
    gates: dict[str, dict[str, Any]], payload: dict[str, Any], *, type_field: str = "type"
) -> None:
    perspective = payload.get("research_perspective", payload.get("module"))
    if perspective is None:
        return
    if not isinstance(perspective, str) or perspective.strip().upper() not in PERSPECTIVE_TYPES:
        _fail(gates, "G02", "invalid_perspective")
        return
    pid = perspective.strip().upper()
    ctype = payload.get(type_field)
    if isinstance(ctype, str) and ctype in _ALLOWED_TYPES_SET:
        if ctype not in PERSPECTIVE_TYPES[pid]:
            _fail(gates, "G02", "type_not_allowed_for_perspective")


# ---------------------------------------------------------------------------
# candidate gates
# ---------------------------------------------------------------------------

def evaluate_candidate_gates(
    candidate_payload: Any,
    available_anchors: Any,
    *,
    source_id: str | None = None,
    version_id: str | None = None,
    existing_fingerprints: Any = None,
    paragraphs: Any = None,
) -> dict[str, Any]:
    """Pre-check one extract candidate against deterministic G01-G06 rules.

    The result recommendation is ``NEEDS_REVIEW`` when all gates pass and
    ``REJECT`` otherwise.  It is never an approval.  Q01-Q06 are prepared as
    a human checklist; deterministic observations are attached as notes.
    """
    ctx = _anchor_context(
        available_anchors, source_id=source_id, version_id=version_id, paragraphs=paragraphs
    )
    gates = _new_gates()
    payload = candidate_payload
    is_dict = isinstance(payload, dict)

    # ---- G01 permission / authority scope
    if not ctx["allowed"]:
        _fail(gates, "G01", "permission_denied")
    if is_dict:
        for key, expected in (("source_id", ctx["source_id"]), ("version_id", ctx["version_id"])):
            value = payload.get(key)
            if value is None:
                continue
            if not isinstance(value, str) or not value.strip():
                _fail(gates, "G01", f"invalid_{key}")
            elif expected is not None and value.strip() != expected:
                _fail(gates, "G01", "source_version_mismatch")
        evidence = payload.get("evidence")
        if isinstance(evidence, list):
            for item in evidence:
                anchors, sid, vid, _quote, err = _evidence_anchor_list(item)
                if err in ("invalid_evidence_source", "invalid_evidence_version"):
                    _fail(gates, "G01", err)
                    continue
                if not isinstance(item, dict):
                    if ctx["source_id"] is None or ctx["version_id"] is None:
                        # string evidence can only be valid with a known source/version context
                        if ctx["source_id"] is None:
                            _fail(gates, "G01", "evidence_missing_source")
                        if ctx["version_id"] is None:
                            _fail(gates, "G01", "evidence_missing_version")
                    continue
                if sid is None:
                    if ctx["source_id"] is None:
                        _fail(gates, "G01", "evidence_missing_source")
                elif ctx["source_id"] is not None and sid != ctx["source_id"]:
                    _fail(gates, "G01", "evidence_source_mismatch")
                if vid is None:
                    if ctx["version_id"] is None:
                        _fail(gates, "G01", "evidence_missing_version")
                elif ctx["version_id"] is not None and vid != ctx["version_id"]:
                    _fail(gates, "G01", "evidence_version_mismatch")

    # ---- G02 structure / type / state
    if not is_dict:
        _fail(gates, "G02", "not_object")
    else:
        ctype = payload.get("type")
        if not isinstance(ctype, str) or ctype not in _ALLOWED_TYPES_SET:
            _fail(gates, "G02", "invalid_type")
        status = payload.get("status")
        if status is not None:
            if not isinstance(status, str):
                _fail(gates, "G02", "invalid_status")
            elif status.strip().lower() not in _SAFE_STATUSES and status.strip().lower() not in _APPROVAL_STATUSES:
                _fail(gates, "G02", "invalid_status")
        summary = payload.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            _fail(gates, "G02", "missing_field:summary" if "summary" not in payload else "empty_field:summary")
        elif len(summary.strip()) > MAX_FIELD_LEN:
            _fail(gates, "G02", "field_too_large:summary")
        observed = payload.get("observed_facts")
        if "observed_facts" not in payload:
            _fail(gates, "G02", "missing_field:observed_facts")
        elif not isinstance(observed, list):
            _fail(gates, "G02", "field_wrong_type:observed_facts")
        elif not observed:
            _fail(gates, "G02", "missing_facts")
        else:
            if len(observed) > MAX_LIST_ITEMS:
                _fail(gates, "G02", "field_too_large:observed_facts")
            for fact in observed:
                if not isinstance(fact, str) or not fact.strip():
                    _fail(gates, "G02", "invalid_observed_fact")
                    break
                if len(fact.strip()) > MAX_FIELD_LEN:
                    _fail(gates, "G02", "field_too_large:observed_facts")
                    break
        if "interpretation" not in payload:
            _fail(gates, "G02", "missing_field:interpretation")
        else:
            interpretation = payload.get("interpretation")
            if isinstance(interpretation, str):
                if len(interpretation) > MAX_FIELD_LEN:
                    _fail(gates, "G02", "field_too_large:interpretation")
            elif isinstance(interpretation, list):
                if len(interpretation) > MAX_LIST_ITEMS:
                    _fail(gates, "G02", "field_too_large:interpretation")
                for part in interpretation:
                    if not isinstance(part, str) or len(part) > MAX_FIELD_LEN:
                        _fail(gates, "G02", "field_wrong_type:interpretation")
                        break
            else:
                _fail(gates, "G02", "field_wrong_type:interpretation")
        _check_string_list(gates, payload, "uncertainties", required=True, non_empty=False)
        if "potential_use" not in payload:
            _fail(gates, "G02", "missing_field:potential_use")
        else:
            pot = payload.get("potential_use")
            if isinstance(pot, str):
                if not pot.strip():
                    _fail(gates, "G02", "empty_field:potential_use")
                elif len(pot.strip()) > MAX_FIELD_LEN:
                    _fail(gates, "G02", "field_too_large:potential_use")
            elif isinstance(pot, list):
                if not pot:
                    _fail(gates, "G02", "empty_field:potential_use")
                elif len(pot) > MAX_LIST_ITEMS:
                    _fail(gates, "G02", "field_too_large:potential_use")
                else:
                    for part in pot:
                        if not isinstance(part, str) or not part.strip() or len(part.strip()) > MAX_FIELD_LEN:
                            _fail(gates, "G02", "field_wrong_type:potential_use")
                            break
            else:
                _fail(gates, "G02", "field_wrong_type:potential_use")
        if "evidence" not in payload:
            _fail(gates, "G02", "missing_field:evidence")
        _validate_perspective_and_type(gates, payload)
        try:
            canonical = _canonical(payload)
        except (TypeError, ValueError):
            _fail(gates, "G02", "not_serializable")
        else:
            if len(canonical) > MAX_PAYLOAD_CHARS:
                _fail(gates, "G02", "payload_too_large")

    # ---- G03 evidence anchors
    if is_dict:
        evidence = payload.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            _fail(gates, "G03", "evidence_missing")
        else:
            for index, item in enumerate(evidence):
                anchors, _sid, _vid, quote, err = _evidence_anchor_list(item)
                if err:
                    _fail(gates, "G03", err)
                    continue
                for anchor in anchors:
                    if anchor not in ctx["anchors"]:
                        _fail(gates, "G03", f"anchor_not_available:{index}")
                if quote is not None and quote.strip():
                    if len(quote) > 500:
                        _fail(gates, "G03", "quote_too_large")
                    else:
                        texts = [ctx["texts"][a] for a in anchors if a in ctx["texts"]]
                        if texts and not any(quote in text for text in texts):
                            _fail(gates, "G03", "quote_not_supported_by_anchor")

    # ---- G04 identity / exact duplicate
    fingerprint: str | None = None
    if is_dict:
        fingerprint = candidate_fingerprint(payload)
        if fingerprint is None:
            _fail(gates, "G04", "unfingerprintable")
        elif existing_fingerprints:
            try:
                known = set(existing_fingerprints)
            except TypeError:
                known = set()
            if fingerprint in known:
                _fail(gates, "G04", "exact_duplicate_existing")

    # ---- G05 environment isolation
    if is_dict:
        for code in _scan_unsafe(payload):
            _fail(gates, "G05", code)

    # ---- G06 explicit approval
    if is_dict:
        if "provider_candidate_id" in payload and not isinstance(payload.get("provider_candidate_id"), str):
            _fail(gates, "G02", "invalid_provider_candidate_id")
        for code in _find_approval_claims(payload):
            _fail(gates, "G06", code)
        status = payload.get("status")
        if isinstance(status, str) and status.strip().lower() in _APPROVAL_STATUSES:
            _fail(gates, "G06", "approval_status_claim")

    failed = _failed_gates(gates)
    passed = not failed
    recommendation = "NEEDS_REVIEW" if passed else "REJECT"
    q_checklist = _candidate_q_checklist(payload, ctx, gates, passed)
    return {
        "ok": passed,
        "passed": passed,
        "status": recommendation,
        "decision": recommendation,
        "recommendation": recommendation,
        "gates": gates,
        "gate_status": _gate_summary(gates),
        "failed_gates": failed,
        "reasons": _reasons(gates),
        "q_checklist": q_checklist,
        "q_flags": [item["id"] for item in q_checklist if item["status"] != "READY_FOR_REVIEW"],
        "fingerprint": fingerprint,
        "review_required": True,
        "approval": None,
        "auto_approved": False,
        "disclaimer": DISCLAIMER,
    }


def _candidate_q_checklist(
    payload: Any, ctx: dict[str, Any], gates: dict[str, dict[str, Any]], passed: bool
) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return [_q_item(qid, "NEEDS_REVIEW", ["not_object"]) for qid in Q_IDS]

    # Q01 fact / interpretation / original separation
    q01_notes: list[str] = []
    observed = payload.get("observed_facts")
    interpretation = payload.get("interpretation")
    if not isinstance(observed, list) or not observed:
        q01_notes.append("observed_facts_missing")
    if "interpretation" not in payload or interpretation in ("", [], None):
        q01_notes.append("interpretation_empty")
    q01 = _q_item("Q01", "READY_FOR_REVIEW" if not q01_notes else "NEEDS_REVIEW", q01_notes)

    # Q02 evidence supports claims
    evidence_ok = (
        gates["G03"]["status"] == "PASS" and gates["G01"]["status"] == "PASS"
    )
    q02_notes = [] if evidence_ok else ["evidence_gate_failed"]
    q02_notes.append("human_must_verify_each_observed_fact_against_cited_anchors")
    q02 = _q_item("Q02", "READY_FOR_REVIEW" if evidence_ok else "NEEDS_REVIEW", q02_notes)

    # Q03 creative value
    potential = payload.get("potential_use")
    has_potential = (
        isinstance(potential, str) and bool(potential.strip())
    ) or (
        isinstance(potential, list) and any(isinstance(x, str) and x.strip() for x in potential)
    )
    summary_ok = isinstance(payload.get("summary"), str) and bool(payload.get("summary").strip())
    q03_notes = []
    if not has_potential:
        q03_notes.append("potential_use_missing")
    if not summary_ok:
        q03_notes.append("summary_missing")
    q03 = _q_item("Q03", "READY_FOR_REVIEW" if not q03_notes else "NEEDS_REVIEW", q03_notes)

    # Q04 conditions / limits / uncertainties
    uncertainties = payload.get("uncertainties")
    q04_notes: list[str] = []
    if not isinstance(uncertainties, list) or not uncertainties:
        q04_notes.append("uncertainties_empty")
    q04 = _q_item("Q04", "READY_FOR_REVIEW" if not q04_notes else "NEEDS_REVIEW", q04_notes)

    # Q05 no copying / leakage
    q05_notes: list[str] = []
    candidate_texts: list[str] = []
    for key in ("summary", "interpretation", "potential_use", "observed_facts"):
        value = payload.get(key)
        if isinstance(value, str):
            candidate_texts.append(value)
        elif isinstance(value, list):
            candidate_texts.extend(x for x in value if isinstance(x, str))
    if _verbatim_overlap(candidate_texts, list(ctx["texts"].values())):
        q05_notes.append("possible_verbatim_overlap")
    q05 = _q_item("Q05", "READY_FOR_REVIEW" if not q05_notes else "NEEDS_REVIEW", q05_notes)

    # Q06 independent value / existing cards
    q06 = _q_item(
        "Q06",
        "READY_FOR_REVIEW" if passed else "NEEDS_REVIEW",
        ["manual_check_against_existing_cards_and_similar_candidates"],
    )

    return [q01, q02, q03, q04, q05, q06]


# ---------------------------------------------------------------------------
# card gates
# ---------------------------------------------------------------------------

def _context_from_candidate(candidate_context: Any) -> dict[str, Any]:
    if not isinstance(candidate_context, dict):
        return {
            "candidate_id": None,
            "type": None,
            "evidence": set(),
            "uncertainties": [],
            "source_id": None,
            "version_id": None,
            "texts": [],
        }
    base = candidate_context.get("payload") if isinstance(candidate_context.get("payload"), dict) else {}

    def get(key: str, default: Any = None) -> Any:
        if key in candidate_context:
            return candidate_context[key]
        return base.get(key, default)

    texts: list[str] = []
    raw_texts = candidate_context.get("source_paragraphs", candidate_context.get("paragraph_texts"))
    if isinstance(raw_texts, list):
        texts = [x for x in raw_texts if isinstance(x, str)]
    evidence_key = set(_evidence_key(get("evidence", [])))
    return {
        "candidate_id": candidate_context.get("candidate_id", base.get("candidate_id")),
        "type": get("type"),
        "evidence": evidence_key,
        "uncertainties": get("uncertainties", []) or [],
        "source_id": get("source_id"),
        "version_id": get("version_id"),
        "texts": texts,
    }


def evaluate_card_gates(
    card_content: Any,
    candidate_context: Any,
    existing_cards: Any = None,
) -> dict[str, Any]:
    """Pre-check one distill card against deterministic gates and Q prep.

    Recommendation is ``PASS`` (all structural/inheritance gates pass and no
    soft review flags), ``NEEDS_REVIEW`` (G gates pass but human review
    items/soft flags remain) or ``REJECT`` (a deterministic gate failed).
    None of these is an approval.
    """
    ctx = _context_from_candidate(candidate_context)
    gates = _new_gates()
    soft_flags: list[str] = []
    near_hints: list[dict[str, Any]] = []
    content = card_content
    is_dict = isinstance(content, dict)

    def soft(code: str) -> None:
        if code not in soft_flags:
            soft_flags.append(code)

    # ---- G01 permission / authority scope
    if is_dict:
        evidence = content.get("evidence")
        if isinstance(evidence, list):
            for item in evidence:
                anchors, sid, vid, _quote, err = _evidence_anchor_list(item)
                if err in ("invalid_evidence_source", "invalid_evidence_version"):
                    _fail(gates, "G01", err)
                    continue
                if not isinstance(item, dict):
                    continue
                if sid is not None and ctx["source_id"] is not None and sid != ctx["source_id"]:
                    _fail(gates, "G01", "evidence_source_mismatch")
                if vid is not None and ctx["version_id"] is not None and vid != ctx["version_id"]:
                    _fail(gates, "G01", "evidence_version_mismatch")

    # ---- G02 structure / type / state
    if not is_dict:
        _fail(gates, "G02", "not_object")
    else:
        ctype = content.get("type")
        if not isinstance(ctype, str) or ctype not in _ALLOWED_TYPES_SET:
            _fail(gates, "G02", "invalid_type")
        elif isinstance(ctx["type"], str) and ctx["type"] in _ALLOWED_TYPES_SET and ctype != ctx["type"]:
            _fail(gates, "G02", "type_mismatch_with_candidate")
        title = content.get("title")
        if not isinstance(title, str) or not title.strip():
            _fail(gates, "G02", "missing_field:title" if "title" not in content else "empty_field:title")
        elif len(title.strip()) > 512:
            _fail(gates, "G02", "field_too_large:title")
        mechanism = content.get("mechanism")
        if not isinstance(mechanism, str) or not mechanism.strip():
            _fail(gates, "G02", "missing_field:mechanism" if "mechanism" not in content else "empty_field:mechanism")
        elif len(mechanism.strip()) > MAX_MECHANISM_LEN:
            _fail(gates, "G02", "field_too_large:mechanism")
        _check_string_list(gates, content, "tags", required=True, non_empty=False)
        conditions = _check_string_list(gates, content, "conditions", required=True, non_empty=False)
        use_cases = _check_string_list(gates, content, "use_cases", required=True, non_empty=False)
        limits = _check_string_list(gates, content, "limits", required=True, non_empty=False)
        uncertainties = _check_string_list(gates, content, "uncertainties", required=True, non_empty=False)
        if "original_example" in content and content["original_example"] is not None:
            example = content["original_example"]
            if not isinstance(example, str):
                _fail(gates, "G02", "field_wrong_type:original_example")
            elif len(example) > MAX_MECHANISM_LEN:
                _fail(gates, "G02", "field_too_large:original_example")
        if "evidence" not in content:
            _fail(gates, "G03", "missing_evidence")
        elif not isinstance(content.get("evidence"), list) or not content.get("evidence"):
            _fail(gates, "G03", "evidence_missing")
        if "research_perspective" in content or "module" in content:
            _validate_perspective_and_type(gates, content)
        status = content.get("status")
        if status is not None:
            if not isinstance(status, str):
                _fail(gates, "G02", "invalid_status")
            else:
                lowered = status.strip().lower()
                if lowered not in _SAFE_STATUSES and lowered not in _APPROVAL_STATUSES:
                    _fail(gates, "G02", "invalid_status")
                elif lowered in _APPROVAL_STATUSES:
                    _fail(gates, "G06", "approval_status_claim")
                elif lowered != "draft":
                    _fail(gates, "G02", "status_not_draft")
        try:
            canonical = _canonical(content)
        except (TypeError, ValueError):
            _fail(gates, "G02", "not_serializable")
        else:
            if len(canonical) > MAX_PAYLOAD_CHARS:
                _fail(gates, "G02", "payload_too_large")
        if not conditions:
            soft("missing_conditions")
        if not use_cases:
            soft("missing_use_cases")
        if not limits:
            soft("missing_limits")
        if not uncertainties:
            soft("missing_uncertainties")
        if isinstance(content.get("tags"), list) and not content.get("tags"):
            soft("missing_tags")
        if isinstance(mechanism, str) and 0 < len(mechanism.strip()) < 8:
            soft("mechanism_too_short")
        example = content.get("original_example")
        if isinstance(example, str) and example.strip() and not _HYPOTHETICAL_MARKERS.search(example):
            soft("original_example_not_marked_hypothetical")

    # ---- G03 evidence inheritance
    fingerprint: str | None = None
    if is_dict:
        fingerprint = card_fingerprint(content)
        if fingerprint is None:
            _fail(gates, "G04", "unfingerprintable")
        evidence = content.get("evidence")
        if isinstance(evidence, list) and evidence:
            if not ctx["evidence"]:
                _fail(gates, "G03", "candidate_evidence_missing")
            else:
                for index, item in enumerate(evidence):
                    anchors, sid, vid, _quote, err = _evidence_anchor_list(item)
                    if err:
                        _fail(gates, "G03", err)
                        continue
                    for anchor in anchors:
                        esid = sid if sid is not None else (ctx["source_id"] or "*")
                        evid = vid if vid is not None else (ctx["version_id"] or "*")
                        if not _evidence_anchor_match(esid, evid, anchor, ctx["evidence"]):
                            _fail(gates, "G03", f"evidence_not_inherited:{index}")

    # ---- G04 existing duplicates (exact) and near-duplicate hints
    if is_dict and fingerprint is not None and isinstance(existing_cards, (list, tuple)):
        semantic_identity = _semantic_card_identity(content)
        for existing in existing_cards:
            if not isinstance(existing, dict):
                continue
            old = existing["content"] if isinstance(existing.get("content"), dict) else existing
            existing_fp = existing.get("fingerprint")
            if isinstance(existing.get("content"), dict):
                existing_fp = existing_fp if _is_sha(existing_fp) else card_fingerprint(existing["content"])
            if not _is_sha(existing_fp):
                existing_fp = card_fingerprint(existing)
            if not _is_sha(existing_fp):
                existing_fp = existing.get("content_sha256")
            if existing_fp == fingerprint or (
                semantic_identity is not None and semantic_identity == _semantic_card_identity(old)
            ):
                _fail(gates, "G04", "exact_duplicate_existing_card")
                continue
            same_type = existing.get("type") == content.get("type") or (
                isinstance(existing.get("content"), dict) and existing["content"].get("type") == content.get("type")
            )
            if same_type:
                score = similarity_score(
                    f"{content.get('title', '')} {content.get('mechanism', '')}",
                    f"{old.get('title', '')} {old.get('mechanism', '')}",
                )
                if score >= 0.30:
                    safe_card_id = existing.get("card_id", existing.get("id"))
                    if not (isinstance(safe_card_id, str) and _ID_RE.fullmatch(safe_card_id)):
                        safe_card_id = None
                    near_hints.append(
                        {"card_id": safe_card_id, "similarity": round(score, 2)}
                    )
                    soft("near_duplicate_existing_card")

    # ---- G05 environment isolation
    if is_dict:
        for code in _scan_unsafe(content):
            _fail(gates, "G05", code)

    # ---- G06 explicit approval
    if is_dict:
        for code in _find_approval_claims(content):
            _fail(gates, "G06", code)

    # ---- soft content checks
    if is_dict:
        texts = list(ctx["texts"])
        candidate_texts: list[str] = []
        for key in ("title", "mechanism", "original_example"):
            value = content.get(key)
            if isinstance(value, str):
                candidate_texts.append(value)
        if _verbatim_overlap(candidate_texts, texts):
            soft("possible_verbatim_overlap")

    failed = _failed_gates(gates)
    passed = not failed
    if failed:
        recommendation = "REJECT"
    elif soft_flags:
        recommendation = "NEEDS_REVIEW"
    else:
        recommendation = "PASS"
    q_checklist = _card_q_checklist(content, ctx, gates, soft_flags, near_hints)
    return {
        "ok": passed,
        "passed": passed,
        "status": recommendation,
        "decision": recommendation,
        "recommendation": recommendation,
        "gates": gates,
        "gate_status": _gate_summary(gates),
        "failed_gates": failed,
        "reasons": _reasons(gates),
        "soft_flags": soft_flags,
        "near_duplicate_hints": near_hints,
        "q_checklist": q_checklist,
        "q_flags": [item["id"] for item in q_checklist if item["status"] != "READY_FOR_REVIEW"],
        "fingerprint": fingerprint,
        "review_required": True,
        "approval": None,
        "auto_approved": False,
        "disclaimer": DISCLAIMER,
    }


def _card_q_checklist(
    content: Any,
    ctx: dict[str, Any],
    gates: dict[str, dict[str, Any]],
    soft_flags: list[str],
    near_hints: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not isinstance(content, dict):
        return [_q_item(qid, "NEEDS_REVIEW", ["not_object"]) for qid in Q_IDS]

    q01_notes: list[str] = []
    if "original_example" in content and "original_example_not_marked_hypothetical" in soft_flags:
        q01_notes.append("original_example_not_marked_hypothetical")
    if "possible_verbatim_overlap" in soft_flags:
        q01_notes.append("possible_verbatim_overlap")
    q01 = _q_item("Q01", "READY_FOR_REVIEW" if not q01_notes else "NEEDS_REVIEW", q01_notes)

    q02_ok = gates["G03"]["status"] == "PASS" and gates["G01"]["status"] == "PASS"
    q02_notes = [] if q02_ok else ["evidence_gate_failed"]
    q02_notes.append("human_must_verify_mechanism_is_supported_by_evidence")
    q02 = _q_item("Q02", "READY_FOR_REVIEW" if q02_ok else "NEEDS_REVIEW", q02_notes)

    q03_notes: list[str] = []
    mechanism = content.get("mechanism")
    if not isinstance(mechanism, str) or not mechanism.strip():
        q03_notes.append("mechanism_missing")
    elif len(mechanism.strip()) < 8:
        q03_notes.append("mechanism_too_short")
    q03 = _q_item("Q03", "READY_FOR_REVIEW" if not q03_notes else "NEEDS_REVIEW", q03_notes)

    q04_notes: list[str] = []
    for flag in ("missing_conditions", "missing_limits", "missing_uncertainties"):
        if flag in soft_flags:
            q04_notes.append(flag)
    q04 = _q_item("Q04", "READY_FOR_REVIEW" if not q04_notes else "NEEDS_REVIEW", q04_notes)

    q05_notes: list[str] = []
    for flag in ("possible_verbatim_overlap", "original_example_not_marked_hypothetical"):
        if flag in soft_flags:
            q05_notes.append(flag)
    q05 = _q_item("Q05", "READY_FOR_REVIEW" if not q05_notes else "NEEDS_REVIEW", q05_notes)

    q06_notes: list[str] = []
    if near_hints:
        q06_notes.append("near_duplicate_review_merge_or_revise_manually")
    q06_notes.append("manual_check_against_existing_approved_cards")
    q06 = _q_item("Q06", "READY_FOR_REVIEW" if not near_hints else "NEEDS_REVIEW", q06_notes)

    return [q01, q02, q03, q04, q05, q06]
