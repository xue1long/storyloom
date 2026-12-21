"""Explicit migration from frozen legacy NML JSON data into the SQLite authority.

The legacy root is treated as read-only input: migration only opens files for
reading and never writes under ``old_root``. Legacy layout understood (from the
pre-new-architecture ``nml.py``):

    config/sources.local.json (or sources.example.json)
    data/production/sources/<source_id>/<version_id>.json (+ optional .txt)
    data/production/candidates/<candidate_id>.json
    data/production/drafts/<draft_id>.json
    data/production/cards/<card_id>.json (+ cards/history/<card_id>/rN.json)

Policy (product baseline section 4 / transaction contract section 4):
- Only authorized ("allowed"/"allowed", state "ready", enabled) version records
  migrate. Revoked/denied/unknown/needs_review/archived records are rejected
  and reported, never repaired or auto-promoted.
- Missing version_order is never guessed. A single legacy version maps to
  order 1; multiple versions require explicit positive ``version_order`` values
  that form the exact contiguous sequence 1..N, otherwise all versions of that
  source are rejected as ambiguous.
- Duplicate IDs, identity mismatches, dangling source/version/candidate
  references, evidence anchors not present in the recorded anchors, evidence
  not inherited from the cited candidate, content digest mismatches, malformed
  reviews, and conflicts with already-existing SQLite authority state are
  rejected and reported item by item.
- Drafts are migrated as unapproved material cards (never approved); approved
  legacy cards are approved only when the legacy review is explicit, bound to
  an exact revision/content digest, and matched to an authorized evidence set.
- Multi-revision legacy cards/histories are rejected as unsupported rather
  than reconstructing approval history implicitly.
- Dry runs read the legacy root only and perform no DB or filesystem writes.
- Real runs create and verify a consistent SQLite backup before any domain
  write, then run all edits (precheck, source/version/candidate/card/draft
  imports, legacy-root re-check, and the ``migration_runs`` metadata row)
  inside one ``SourceRepository.transaction()`` (single BEGIN IMMEDIATE).
  Any error rolls the whole batch back in SQLite; the pre-migration backup is
  retained for explicit operator fallback and is not automatically restored
  as the normal error-recovery mechanism.
- Public reports avoid host absolute paths: the legacy root is reported by
  basename and backup metadata by filename/digest/size; the internal
  ``migration_runs.backup_path`` column keeps the operator location.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

try:  # package import or direct script import
    from . import backup as _backup
except ImportError:  # pragma: no cover - direct execution fallback
    import backup as _backup  # type: ignore

TYPES = {
    "idea", "character", "relationship", "plot", "conflict",
    "world", "scene", "dialogue", "domain_knowledge", "technique",
}
RIGHTS = {"allowed", "denied", "unknown"}
REVIEW_STRATEGIES = {
    "explicit-human-cli-approval",
    "explicit-human-evidence-merge",
}
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ANCHOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA_PREFIX_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_MAX_FILES = 5000
_MAX_FILE_BYTES = 8_000_000
_MAX_TOTAL_BYTES = 32_000_000
_MAX_JSON_CHARS = 1_000_000
_ACTOR = "local"

_INVALID = object()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest_value(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _clean_text_ok(value: Any, max_len: int) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    return bool(text) and len(text) <= max_len and "\x00" not in text


def _repo_list_ok(value: Any, *, max_items: int = 200, max_len: int = 4000) -> bool:
    if not isinstance(value, list) or len(value) > max_items:
        return False
    for item in value:
        if not _clean_text_ok(item, max_len):
            return False
    return True


def _json_tree_ok(value: Any, depth: int = 0) -> bool:
    """Mirror the Repository's JSON tree bounds to reject before apply."""
    if depth > 32:
        return False
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, str):
        return len(value) <= _MAX_JSON_CHARS
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return value == value and value not in (float("inf"), float("-inf"))
    if isinstance(value, list):
        if len(value) > 10_000:
            return False
        return all(_json_tree_ok(item, depth + 1) for item in value)
    if isinstance(value, dict):
        if len(value) > 1_000:
            return False
        for key, item in value.items():
            if not isinstance(key, str) or not key or len(key) > 256:
                return False
            if not _json_tree_ok(item, depth + 1):
                return False
        return True
    return False


def _canonical_size_ok(value: Any) -> bool:
    try:
        return len(_canonical_json(value)) <= _MAX_JSON_CHARS
    except (TypeError, ValueError):
        return False


def _normalize_content_for_precheck(content: dict[str, Any]) -> dict[str, Any] | None:
    """Reproduce Repository content normalization for existing-row comparison."""
    try:
        out = dict(content)
        out["type"] = content["type"]
        out["title"] = content["title"].strip()
        out["mechanism"] = content["mechanism"].strip()
        for field in ("tags", "conditions", "use_cases", "limits", "uncertainties"):
            if field in content:
                if content[field] is None:
                    return None
                values: list[str] = []
                seen: set[str] = set()
                for item in content[field]:
                    if not isinstance(item, str):
                        return None
                    text = item.strip()
                    if not text:
                        return None
                    if field == "tags":
                        marker = text.casefold()
                        if marker in seen:
                            continue
                        seen.add(marker)
                    values.append(text)
                out[field] = values
            else:
                out[field] = []
        if "original_example" in out and out["original_example"] is not None:
            out["original_example"] = out["original_example"].strip()
        return out
    except (KeyError, AttributeError, TypeError):
        return None


def _evidence_extra_reasons(item: dict[str, Any], version: dict[str, Any] | None) -> list[str]:
    reasons: list[str] = []
    for key in ("anchor", "locator", "quote"):
        if key in item and item[key] is not None and not _clean_text_ok(item[key], 2048):
            reasons.append("invalid_evidence")
    if "anchors" in item and item["anchors"] is not None:
        anchors = item["anchors"]
        if not isinstance(anchors, list) or len(anchors) > 64 or any(not _clean_text_ok(a, 2048) for a in anchors):
            reasons.append("invalid_evidence")
    for key in ("content_sha256", "sha256", "version_sha256"):
        if key in item and item[key] is not None:
            value = item[key]
            if (
                not isinstance(value, str)
                or not _SHA_PREFIX_RE.fullmatch(value)
                or version is None
                or value != version.get("content_sha256")
            ):
                reasons.append("invalid_evidence")
    return reasons


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value))


def _valid_anchor(value: Any) -> bool:
    return isinstance(value, str) and bool(_ANCHOR_RE.fullmatch(value))


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _json_parse(data: bytes) -> Any:
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return _INVALID


def _idempotency_key(kind: str, identity: str, digest: str = "") -> str:
    raw = f"{kind}\0{identity}\0{digest}".encode("utf-8")
    return "mig-" + hashlib.sha256(raw).hexdigest()[:40]


def _reasons(item_reasons: list[str]) -> list[str]:
    return sorted(set(item_reasons))


def _relative_parts(rel: str, prefix: str) -> tuple[str, ...] | None:
    if rel == prefix:
        return ()
    if rel.startswith(prefix + "/"):
        return tuple(rel[len(prefix) + 1:].split("/"))
    return None


# ---------------------------------------------------------------------------
# Read-only legacy tree snapshot
# ---------------------------------------------------------------------------

def _load_old_root(old_root: str | os.PathLike[str]) -> dict[str, Any]:
    """Read the legacy input into memory once, hashing exactly what was read.

    Only known legacy input locations are read. Symlinks are never followed;
    entries that are symlinks are reported and the enclosing directory link or
    root link is a fatal unsupported layout. Limits bound file count/size.
    """
    tree: dict[str, Any] = {
        "root": None,
        "files": {},
        "symlinks": [],
        "fatal": [],
        "p2_entries": [],
        "config_rel": None,
        "sha256": None,
    }
    fatal: list[str] = tree["fatal"]
    raw_root = Path(old_root)
    try:
        if not raw_root.exists():
            fatal.append("old_root_missing")
            return tree
        if raw_root.is_symlink():
            fatal.append("old_root_symlink")
            return tree
        if not raw_root.is_dir():
            fatal.append("old_root_not_directory")
            return tree
        root = raw_root.resolve()
    except OSError:
        fatal.append("old_root_unreadable")
        return tree
    tree["root"] = root

    files: dict[str, bytes] = tree["files"]
    total_bytes = 0
    file_count = 0

    def _record_symlink(parts: tuple[str, ...]) -> None:
        tree["symlinks"].append("/".join(parts))

    def _read_regular(parts: tuple[str, ...]) -> None:
        nonlocal total_bytes, file_count
        rel = "/".join(parts)
        path = root.joinpath(*parts)
        try:
            if path.is_symlink():
                _record_symlink(parts)
                return
            resolved = path.resolve(strict=True)
            resolved.relative_to(root)
            if not resolved.is_file():
                fatal.append(f"unsupported_entry:{rel}")
                return
            size = resolved.stat().st_size
            if size > _MAX_FILE_BYTES:
                fatal.append(f"limit_exceeded:file_bytes:{rel}")
                return
            file_count += 1
            total_bytes += size
            if file_count > _MAX_FILES:
                fatal.append("limit_exceeded:file_count")
                return
            if total_bytes > _MAX_TOTAL_BYTES:
                fatal.append("limit_exceeded:total_bytes")
                return
            with resolved.open("rb") as handle:
                data = handle.read(_MAX_FILE_BYTES + 1)
            if len(data) > _MAX_FILE_BYTES:
                fatal.append(f"limit_exceeded:file_bytes:{rel}")
                return
            files[rel] = data
        except ValueError:
            fatal.append(f"path_escape:{rel}")
        except OSError:
            fatal.append(f"unreadable_file:{rel}")

    def _walk(parts: tuple[str, ...]) -> None:
        path = root.joinpath(*parts)
        try:
            if path.is_symlink():
                _record_symlink(parts)
                return
            if not path.exists() or not path.is_dir():
                fatal.append(f"unsupported_layout:{'/'.join(parts)}")
                return
            with os.scandir(path) as scan:
                entries = sorted(scan, key=lambda e: e.name)
        except OSError:
            fatal.append(f"unreadable_directory:{'/'.join(parts)}")
            return
        for entry in entries:
            child = parts + (entry.name,)
            try:
                if entry.is_symlink():
                    _record_symlink(child)
                elif entry.is_dir(follow_symlinks=False):
                    _walk(child)
                elif entry.is_file(follow_symlinks=False):
                    _read_regular(child)
                else:
                    fatal.append(f"unsupported_entry:{'/'.join(child)}")
            except OSError:
                fatal.append(f"unreadable_entry:{'/'.join(child)}")

    # Configuration: local overrides example, matching legacy config_path().
    config_parts = None
    config_dir = root / "config"
    try:
        if config_dir.is_symlink():
            fatal.append("symlink_not_allowed:config")
        elif config_dir.exists() and not config_dir.is_dir():
            fatal.append("unsupported_layout:config")
        else:
            for name in ("sources.local.json", "sources.example.json"):
                candidate = config_dir / name
                if candidate.is_symlink():
                    _record_symlink(("config", name))
                    config_parts = ("config", name)
                    break
                if candidate.exists():
                    config_parts = ("config", name)
                    break
    except OSError:
        fatal.append("unreadable_directory:config")
    if config_parts is None:
        if not fatal:
            fatal.append("missing_config")
    elif "config/" + config_parts[1] not in tree["symlinks"]:
        tree["config_rel"] = "/".join(config_parts)
        _read_regular(config_parts)

    production = ("data", "production")
    prod_path = root.joinpath(*production)
    try:
        prod_ok = False
        if prod_path.is_symlink():
            fatal.append("symlink_not_allowed:data/production")
        elif not prod_path.exists() or not prod_path.is_dir():
            fatal.append("unsupported_layout:data/production")
        else:
            prod_ok = True
    except OSError:
        fatal.append("unreadable_directory:data/production")
        prod_ok = False
    if prod_ok:
        for name in ("sources", "candidates", "drafts", "cards"):
            sub = prod_path / name
            try:
                if sub.is_symlink():
                    fatal.append(f"symlink_not_allowed:data/production/{name}")
                elif sub.exists():
                    if sub.is_dir():
                        _walk(production + (name,))
                    else:
                        fatal.append(f"unsupported_layout:data/production/{name}")
            except OSError:
                fatal.append(f"unreadable_directory:data/production/{name}")
        # Legacy P2 proposals/approvals are never authority; report their
        # presence explicitly without reading them into the migration input.
        for name in ("proposals", "approvals"):
            sub = prod_path / name
            try:
                if sub.is_symlink():
                    _record_symlink(production + (name,))
                elif sub.exists() and sub.is_dir():
                    for entry in sorted(os.scandir(sub), key=lambda e: e.name):
                        rel = f"data/production/{name}/{entry.name}"
                        tree["p2_entries"].append(rel)
                elif sub.exists():
                    tree["p2_entries"].append(f"data/production/{name}")
            except OSError:
                fatal.append(f"unreadable_directory:data/production/{name}")

    if files and not any(code.startswith("limit_exceeded") for code in fatal):
        digest = hashlib.sha256()
        for rel in sorted(files):
            digest.update(rel.encode("utf-8"))
            digest.update(b"\0")
            digest.update(hashlib.sha256(files[rel]).digest())
        tree["sha256"] = "sha256:" + digest.hexdigest()
    return tree


# ---------------------------------------------------------------------------
# Preflight validation (pure, read-only)
# ---------------------------------------------------------------------------

def _normalize_config_source(entry: Any) -> tuple[list[str], dict[str, Any] | None]:
    if not isinstance(entry, dict):
        return ["invalid_source_config"], None
    reasons: list[str] = []
    sid = entry.get("source_id")
    if not _valid_id(sid):
        reasons.append("invalid_source_id")
    title = entry.get("title")
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 512 or "\x00" in title:
        reasons.append("invalid_title")
    locator = entry.get("locator")
    if not isinstance(locator, str) or not locator.strip() or len(locator) > 2048 or "\x00" in locator:
        reasons.append("invalid_locator")
    for field in ("access", "processing", "raw_retention"):
        if entry.get(field) not in RIGHTS:
            reasons.append(f"invalid_{field}")
    basis = entry.get("rights_basis")
    if not isinstance(basis, str) or not basis.strip() or len(basis) > 512 or "\x00" in basis:
        reasons.append("invalid_rights_basis")
    enabled = entry.get("enabled")
    if not isinstance(enabled, bool):
        reasons.append("invalid_enabled")
    elif not enabled:
        reasons.append("source_not_enabled")
    if entry.get("access") != "allowed" or entry.get("processing") != "allowed":
        if "invalid_access" not in reasons and "invalid_processing" not in reasons:
            reasons.append("source_not_authorized")
    if reasons:
        return _reasons(reasons), None
    return [], {
        "source_id": sid,
        "title": title.strip(),
        "access": entry["access"],
        "processing": entry["processing"],
        "raw_retention": entry["raw_retention"],
        "rights_basis": basis.strip(),
        "enabled": enabled,
    }


def _validate_version_record(
    record: Any,
    *,
    dir_source_id: str,
    file_version_id: str,
    config_entry: dict[str, Any] | None,
    source_dir_rel: str,
    files: dict[str, bytes],
) -> tuple[list[str], dict[str, Any] | None, str | None]:
    """Validate one legacy source version record.

    Returns ``(reasons, clean_or_none, referenced_content_name)``.
    """
    reasons: list[str] = []
    referenced_content: str | None = None
    if not isinstance(record, dict):
        return ["invalid_record"], None, None
    if config_entry is None:
        reasons.append("source_not_configured")
    if record.get("schema_version") != 1:
        reasons.append("unsupported_schema_version")
    if record.get("source_id") != dir_source_id or not _valid_id(record.get("source_id")):
        reasons.append("identity_mismatch")
    if record.get("version_id") != file_version_id or not _valid_id(record.get("version_id")):
        reasons.append("identity_mismatch")
    title = record.get("title")
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 512 or "\x00" in title:
        reasons.append("invalid_title")
    elif config_entry is not None and title.strip() != config_entry["title"]:
        reasons.append("title_conflict")
    if record.get("state") != "ready":
        reasons.append("source_state_not_ready")
    rights = record.get("rights")
    if not isinstance(rights, dict):
        reasons.append("invalid_rights")
        rights = {}
    else:
        if rights.get("access") != "allowed" or rights.get("processing") != "allowed":
            reasons.append("source_not_authorized")
        for field in ("access", "processing"):
            if rights.get(field) not in RIGHTS:
                reasons.append("invalid_rights")
        if rights.get("raw_retention") not in RIGHTS:
            reasons.append("invalid_rights")
        basis = rights.get("rights_basis")
        if not isinstance(basis, str) or not basis.strip() or len(basis) > 512 or "\x00" in basis:
            reasons.append("invalid_rights")
        if config_entry is not None:
            for field in ("access", "processing", "raw_retention"):
                if rights.get(field) != config_entry[field]:
                    reasons.append("rights_conflict")
            if isinstance(basis, str) and basis.strip() != config_entry["rights_basis"]:
                reasons.append("rights_conflict")

    content_hash = record.get("content_hash")
    if not isinstance(content_hash, str) or not _HEX64_RE.fullmatch(content_hash):
        reasons.append("invalid_content_hash")

    anchors: dict[str, str] = {}
    raw_anchors = record.get("anchors")
    if not isinstance(raw_anchors, list):
        reasons.append("invalid_anchors")
    else:
        for anchor in raw_anchors:
            if not isinstance(anchor, dict):
                reasons.append("invalid_anchors")
                continue
            name = anchor.get("anchor")
            text_sha = anchor.get("text_sha256")
            if not _valid_anchor(name) or not isinstance(text_sha, str) or not _HEX64_RE.fullmatch(text_sha):
                reasons.append("invalid_anchors")
                continue
            if name in anchors:
                reasons.append("duplicate_anchor")
                continue
            anchors[name] = text_sha

    content_ref = record.get("content_ref")
    retention = rights.get("raw_retention")
    if retention == "allowed":
        if not isinstance(content_ref, str) or not _FILENAME_RE.fullmatch(content_ref):
            if content_ref is None:
                reasons.append("content_ref_missing")
            else:
                reasons.append("invalid_content_ref")
        else:
            referenced_content = content_ref
            rel = source_dir_rel + "/" + content_ref
            data = files.get(rel)
            if data is None:
                reasons.append("content_file_missing")
            else:
                try:
                    data.decode("utf-8")
                except UnicodeDecodeError:
                    reasons.append("invalid_content_encoding")
                if isinstance(content_hash, str) and _sha256_bytes(data) != content_hash:
                    reasons.append("content_digest_mismatch")
    else:
        if content_ref is not None:
            reasons.append("content_ref_conflict")

    source_ref = record.get("source_ref")
    locator_sha = record.get("locator_sha256")
    normalized_ref: str | None
    if isinstance(source_ref, str) and "\x00" in source_ref:
        reasons.append("invalid_source_ref")
        normalized_ref = None
    elif isinstance(source_ref, str) and source_ref.strip():
        if len(source_ref) > 2048:
            reasons.append("invalid_source_ref")
            normalized_ref = None
        else:
            normalized_ref = source_ref
    elif isinstance(locator_sha, str) and _HEX64_RE.fullmatch(locator_sha):
        normalized_ref = "legacy:locator_sha256:" + locator_sha
    else:
        reasons.append("missing_source_ref")
        normalized_ref = None

    if reasons:
        return _reasons(reasons), None, referenced_content
    assert config_entry is not None and isinstance(content_hash, str) and normalized_ref is not None
    return [], {
        "source_id": dir_source_id,
        "version_id": file_version_id,
        "title": config_entry["title"],
        "source_ref": normalized_ref,
        "content_sha256": "sha256:" + content_hash,
        "anchors": anchors,
    }, referenced_content


def _validate_candidate_record(
    record: Any,
    *,
    file_stem: str,
    version_plans: dict[tuple[str, str], dict[str, Any]],
) -> tuple[list[str], dict[str, Any] | None]:
    reasons: list[str] = []
    if not isinstance(record, dict):
        return ["invalid_record"], None
    if not _json_tree_ok(record):
        reasons.append("invalid_json_structure")
    elif not _canonical_size_ok(record):
        reasons.append("payload_too_large")
    if record.get("schema_version") != 1:
        reasons.append("unsupported_schema_version")
    cid = record.get("candidate_id")
    if cid != file_stem or not _valid_id(cid):
        reasons.append("identity_mismatch")
    if record.get("status") != "candidate":
        reasons.append("invalid_candidate_status")
    required = (
        "source_id", "version_id", "type", "summary", "observed_facts",
        "interpretation", "evidence", "uncertainties", "potential_use",
    )
    for field in required:
        if field not in record:
            reasons.append(f"missing_field:{field}")
    source_id = record.get("source_id")
    version_id = record.get("version_id")
    if not _valid_id(source_id):
        reasons.append("invalid_source_id")
    if not _valid_id(version_id):
        reasons.append("invalid_version_id")
    if record.get("type") not in TYPES:
        reasons.append("invalid_type")
    summary = record.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        reasons.append("invalid_summary")
    if not isinstance(record.get("interpretation"), str):
        reasons.append("invalid_interpretation")
    for field in ("observed_facts", "uncertainties", "potential_use"):
        if not isinstance(record.get(field), list):
            reasons.append(f"invalid_{field}")
    evidence = record.get("evidence")
    normalized_evidence: list[dict[str, str]] = []
    version = None
    if _valid_id(source_id) and _valid_id(version_id):
        version = version_plans.get((source_id, version_id))
        if version is None:
            reasons.append("dangling_source_version")
    if not isinstance(evidence, list) or not evidence:
        reasons.append("invalid_evidence")
        evidence = []
    elif len(evidence) > 64:
        reasons.append("invalid_evidence")
        evidence = []
    seen: set[tuple[str, str, str]] = set()
    for ev in evidence:
        if not isinstance(ev, dict):
            reasons.append("invalid_evidence")
            continue
        ev_sid, ev_vid, anchor = ev.get("source_id"), ev.get("version_id"), ev.get("anchor")
        reasons.extend(_evidence_extra_reasons(ev, version))
        if not (_valid_id(ev_sid) and _valid_id(ev_vid) and _valid_anchor(anchor)):
            reasons.append("invalid_evidence")
            continue
        if isinstance(source_id, str) and isinstance(version_id, str) and (ev_sid, ev_vid) != (source_id, version_id):
            reasons.append("evidence_source_mismatch")
            continue
        key = (ev_sid, ev_vid, anchor)
        if key in seen:
            reasons.append("duplicate_evidence")
            continue
        seen.add(key)
        if version is not None:
            text_hash = version["anchors"].get(anchor)
            if text_hash is None:
                reasons.append("invalid_evidence")
                continue
            normalized_evidence.append({
                "source_id": ev_sid,
                "version_id": ev_vid,
                "locator": anchor,
                "evidence_sha256": "sha256:" + text_hash,
            })
    if reasons:
        return _reasons(reasons), None
    assert version is not None and isinstance(cid, str)
    return [], {
        "candidate_id": cid,
        "source_id": source_id,
        "version_id": version_id,
        "payload": record,
        "payload_sha256": _digest_value(record),
        "evidence": normalized_evidence,
        "evidence_tuples": seen,
    }


def _artifact_common_fields(record: dict[str, Any]) -> tuple[list[str], dict[str, Any] | None]:
    reasons: list[str] = []
    if not _json_tree_ok(record):
        reasons.append("invalid_json_structure")
    elif not _canonical_size_ok(record):
        reasons.append("content_too_large")
    if record.get("schema_version") != 1:
        reasons.append("unsupported_schema_version")
    required = (
        "draft_id", "id", "revision", "type", "title", "tags", "mechanism",
        "conditions", "use_cases", "limits", "evidence", "uncertainties",
        "status", "candidate_ids",
    )
    for field in required:
        if field not in record:
            reasons.append(f"missing_field:{field}")
    revision = record.get("revision")
    if not _is_int(revision) or revision != 1:
        reasons.append("unsupported_revision")
    if record.get("type") not in TYPES:
        reasons.append("invalid_type")
    if not _clean_text_ok(record.get("title"), 512):
        reasons.append("invalid_title")
    if not _clean_text_ok(record.get("mechanism"), 20_000):
        reasons.append("invalid_mechanism")
    for field in ("tags", "conditions", "use_cases", "limits", "uncertainties"):
        if not _repo_list_ok(record.get(field)):
            reasons.append(f"invalid_{field}")
    if "original_example" in record and record["original_example"] is not None:
        if not _clean_text_ok(record["original_example"], 20_000):
            reasons.append("invalid_original_example")
    if not _valid_id(record.get("draft_id")):
        reasons.append("invalid_draft_id")
    if not _valid_id(record.get("id")):
        reasons.append("invalid_card_id")
    if reasons:
        return _reasons(reasons), None
    return [], {"revision": revision}


def _validate_artifact(
    record: Any,
    *,
    file_stem: str,
    kind: str,
    version_plans: dict[tuple[str, str], dict[str, Any]],
    candidate_plans: dict[str, dict[str, Any]],
) -> tuple[list[str], dict[str, Any] | None]:
    reasons: list[str] = []
    if not isinstance(record, dict):
        return ["invalid_record"], None
    common_reasons, _ = _artifact_common_fields(record)
    reasons.extend(common_reasons)
    record_id = record.get("id")
    record_draft_id = record.get("draft_id")
    if kind == "draft":
        if record_draft_id != file_stem:
            reasons.append("identity_mismatch")
        status = record.get("status")
        if status != "draft":
            reasons.append("draft_status_not_draft")
    else:
        if record_id != file_stem:
            reasons.append("identity_mismatch")
        status = record.get("status")
        if status == "needs_review":
            reasons.append("legacy_needs_review")
        elif status == "archived":
            reasons.append("legacy_archived")
        elif status == "draft":
            reasons.append("legacy_draft_in_cards")
        elif status != "approved":
            reasons.append("unsupported_card_status")

    approval_info: dict[str, Any] | None = None
    if kind == "card" and status == "approved":
        review = record.get("review")
        if not isinstance(review, dict):
            reasons.append("invalid_review")
        else:
            reviewer = review.get("reviewer")
            decision = review.get("decision")
            strategy = review.get("strategy")
            reviewed_at = review.get("reviewed_at")
            review_reasons: list[str] = []
            if not isinstance(reviewer, str) or not reviewer.strip() or len(reviewer.strip()) > 256:
                review_reasons.append("invalid_review")
            if decision != "approved":
                review_reasons.append("ambiguous_approval")
            if strategy not in REVIEW_STRATEGIES:
                review_reasons.append("ambiguous_approval")
            if not isinstance(reviewed_at, str) or not reviewed_at.strip() or len(reviewed_at) > 64:
                review_reasons.append("invalid_review")
            if review_reasons:
                reasons.extend(review_reasons)
            else:
                approval_info = {
                    "reviewer": reviewer.strip(),
                    "note": f"legacy:{strategy}:{reviewed_at.strip()}"[:512],
                }

    candidate_ids = record.get("candidate_ids")
    candidate_plan = None
    if not isinstance(candidate_ids, list) or len(candidate_ids) != 1 or not _valid_id(candidate_ids[0] if isinstance(candidate_ids, list) and candidate_ids else None):
        reasons.append("ambiguous_candidate_reference")
    else:
        candidate_id = candidate_ids[0]
        candidate_plan = candidate_plans.get(candidate_id)
        if candidate_plan is None:
            reasons.append("dangling_candidate")

    evidence = record.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        reasons.append("invalid_evidence")
        evidence = []
    elif len(evidence) > 64:
        reasons.append("invalid_evidence")
        evidence = []
    seen: set[tuple[str, str, str]] = set()
    candidate_tuples = candidate_plan["evidence_tuples"] if candidate_plan is not None else set()
    for ev in evidence:
        if not isinstance(ev, dict):
            reasons.append("invalid_evidence")
            continue
        ev_sid, ev_vid, anchor = ev.get("source_id"), ev.get("version_id"), ev.get("anchor")
        version = version_plans.get((ev_sid, ev_vid)) if _valid_id(ev_sid) and _valid_id(ev_vid) else None
        reasons.extend(_evidence_extra_reasons(ev, version))
        if not (_valid_id(ev_sid) and _valid_id(ev_vid) and _valid_anchor(anchor)):
            reasons.append("invalid_evidence")
            continue
        key = (ev_sid, ev_vid, anchor)
        if key in seen:
            reasons.append("duplicate_evidence")
            continue
        seen.add(key)
        if version is None:
            reasons.append("dangling_source_version")
            continue
        if anchor not in version["anchors"]:
            reasons.append("invalid_evidence")
            continue
        if candidate_plan is not None and key not in candidate_tuples:
            reasons.append("evidence_not_inherited")
    if reasons:
        return _reasons(reasons), None
    assert isinstance(record_id, str) and candidate_plan is not None
    return [], {
        "card_id": record_id,
        "candidate_id": candidate_ids[0],
        "content": record,
        "content_sha256": _digest_value(record),
        "approved": kind == "card",
        "approval": approval_info if kind == "card" else None,
    }


def _artifact_semantic(record: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key not in {"status", "review"}}


def _preflight(tree: dict[str, Any]) -> dict[str, Any]:
    """Validate the legacy snapshot into a migration plan (no DB access)."""
    files: dict[str, bytes] = tree["files"]
    fatal: list[str] = list(tree["fatal"])
    items: list[dict[str, Any]] = []
    version_plans: dict[tuple[str, str], dict[str, Any]] = {}
    candidate_plans: dict[str, dict[str, Any]] = {}
    source_plans: dict[str, dict[str, Any]] = {}
    if fatal:
        return {
            "fatal": fatal,
            "items": items,
            "source_plans": source_plans,
            "version_plans": version_plans,
            "candidate_plans": candidate_plans,
        }

    def add_item(kind: str, ident: str, *, path: str | None = None, status: str = "pending", **extra: Any) -> dict[str, Any]:
        item: dict[str, Any] = {"kind": kind, "id": ident, "status": status}
        if path is not None:
            item["path"] = path
        for key, value in extra.items():
            if value is not None:
                item[key] = value
        items.append(item)
        return item

    def reject(kind: str, ident: str, reasons: list[str], *, path: str | None = None, **extra: Any) -> dict[str, Any]:
        return add_item(kind, ident, path=path, status="rejected", reasons=_reasons(reasons), **extra)

    # Symlinks and legacy P2 entries are reported as rejected input records.
    for rel in sorted(tree["symlinks"]):
        reject("file", rel, ["symlink_not_allowed"], path=rel)
    for rel in sorted(tree["p2_entries"]):
        reject("legacy_p2", rel, ["legacy_p2_not_authoritative"], path=rel)

    # --- config ---
    config_rel = tree.get("config_rel")
    raw_config = files.get(config_rel) if config_rel else None
    config = _json_parse(raw_config) if raw_config is not None else _INVALID
    if not isinstance(config, dict):
        fatal.append("invalid_config_json" if raw_config is not None else "missing_config")
        return {"fatal": fatal, "items": items, "source_plans": {}, "version_plans": {}, "candidate_plans": {}}
    if config.get("schema_version") != 1 or not isinstance(config.get("sources"), list):
        fatal.append("invalid_config")
        return {"fatal": fatal, "items": items, "source_plans": {}, "version_plans": {}, "candidate_plans": {}}
    config_by_id: dict[str, dict[str, Any]] = {}
    blocked_sources: set[str] = set()
    grouped_entries: dict[str, list[tuple[int, Any]]] = {}
    unnamed_entries: list[tuple[int, Any]] = []
    for index, entry in enumerate(config["sources"]):
        sid = entry.get("source_id") if isinstance(entry, dict) else None
        if isinstance(sid, str) and sid:
            grouped_entries.setdefault(sid, []).append((index, entry))
        else:
            unnamed_entries.append((index, entry))
    for index, entry in unnamed_entries:
        reasons, _ = _normalize_config_source(entry)
        reject("source_config", f"index:{index}", reasons or ["invalid_source_config"], path=config_rel)
    for sid, group in sorted(grouped_entries.items()):
        if len(group) > 1:
            blocked_sources.add(sid)
            for index, _entry in group:
                reject("source_config", sid, ["duplicate_source_id"], path=config_rel)
            continue
        _index, entry = group[0]
        reasons, normalized = _normalize_config_source(entry)
        if reasons:
            blocked_sources.add(sid)
            reject("source_config", sid, reasons, path=config_rel)
        else:
            assert normalized is not None
            config_by_id[sid] = normalized

    # --- source version records ---
    source_prefix = "data/production/sources"
    source_files: dict[str, list[str]] = {}
    for rel in sorted(files):
        parts = _relative_parts(rel, source_prefix)
        if parts is None or len(parts) == 0:
            continue
        if len(parts) == 1:
            reject("source_file", "sources/" + parts[0], ["unsupported_entry"], path=rel)
            continue
        source_files.setdefault(parts[0], []).append("/".join(parts[1:]))
    grouped_by_source: dict[str, list[dict[str, Any]]] = {}
    for dir_source_id, remaining in sorted(source_files.items()):
        source_dir_rel = f"{source_prefix}/{dir_source_id}"
        source_clean = _valid_id(dir_source_id)
        if not source_clean:
            for filename in sorted(remaining):
                reject("version", f"{dir_source_id}/{filename}", ["invalid_source_id"], path=f"{source_dir_rel}/{filename}", source_id=dir_source_id)
            continue
        config_entry = config_by_id.get(dir_source_id)
        source_blocked = dir_source_id in blocked_sources or config_entry is None
        records: list[dict[str, Any]] = []
        referenced_names: set[str] = set()
        nested_files: list[str] = []
        for filename in sorted(remaining):
            if "/" in filename:
                nested_files.append(filename)
                reject("source_file", f"{dir_source_id}/{filename}", ["unsupported_nested_path"], path=f"{source_dir_rel}/{filename}")
                continue
            rel = f"{source_dir_rel}/{filename}"
            if filename.endswith(".json"):
                stem = filename[:-5]
                data = files[rel]
                parsed = _json_parse(data)
                version_id = stem if _valid_id(stem) else filename
                reasons: list[str] = []
                clean = None
                referenced_content = None
                if parsed is _INVALID:
                    reasons = ["invalid_json"]
                elif not _valid_id(stem):
                    reasons = ["invalid_version_id"]
                else:
                    if config_entry is None:
                        reasons.append("source_not_in_config" if dir_source_id not in blocked_sources else "source_config_rejected")
                    if source_blocked:
                        reasons.append("source_not_authorized")
                    rec_reasons, clean, referenced_content = _validate_version_record(
                        parsed,
                        dir_source_id=dir_source_id,
                        file_version_id=stem,
                        config_entry=config_entry,
                        source_dir_rel=source_dir_rel,
                        files=files,
                    )
                    reasons.extend(rec_reasons)
                if referenced_content is not None:
                    referenced_names.add(referenced_content)
                elif isinstance(parsed, dict) and isinstance(parsed.get("content_ref"), str) and _FILENAME_RE.fullmatch(parsed["content_ref"]):
                    referenced_names.add(parsed["content_ref"])
                entry = {
                    "source_id": dir_source_id,
                    "version_id": version_id,
                    "filename": filename,
                    "path": rel,
                    "reasons": _reasons(reasons),
                    "clean": clean,
                    "explicit_order": parsed.get("version_order") if isinstance(parsed, dict) else None,
                    "has_explicit_order": isinstance(parsed, dict) and "version_order" in parsed,
                }
                records.append(entry)
            else:
                records.append({"non_json": True, "filename": filename, "path": rel})
        # Attach files are checked after parsing all JSON records of the source.
        # Account for content refs from both accepted and rejected-but-well-formed
        # records so referenced raw snapshots are not mislabeled unsupported.
        referenced_names: set[str] = set()
        for entry in records:
            if entry.get("non_json"):
                continue
            parsed = _json_parse(files[entry["path"]])
            if isinstance(parsed, dict) and isinstance(parsed.get("content_ref"), str) and _FILENAME_RE.fullmatch(parsed["content_ref"]):
                referenced_names.add(parsed["content_ref"])
        non_json = [r for r in records if r.get("non_json")]
        json_records = [r for r in records if not r.get("non_json")]
        for nf in non_json:
            if nf["filename"] not in referenced_names:
                reject("source_file", f"{dir_source_id}/{nf['filename']}", ["unreferenced_or_unsupported_source_file"], path=nf["path"])
        # Version order resolution for this source.
        raw_count = len(json_records)
        if raw_count == 0:
            continue
        if raw_count == 1:
            entry = json_records[0]
            if entry["has_explicit_order"]:
                explicit = entry["explicit_order"]
                if not _is_int(explicit) or explicit <= 0:
                    entry["reasons"] = _reasons(entry["reasons"] + ["invalid_version_order"])
                elif explicit != 1:
                    entry["reasons"] = _reasons(entry["reasons"] + ["invalid_version_order_sequence"])
            if entry["reasons"]:
                reject("version", entry["version_id"], entry["reasons"], path=entry["path"], source_id=dir_source_id)
            else:
                entry["resolved_order"] = 1
                grouped_by_source.setdefault(dir_source_id, []).append(entry)
        else:
            missing = [r for r in json_records if not r["has_explicit_order"]]
            invalid = [
                r for r in json_records
                if r["has_explicit_order"] and (not _is_int(r["explicit_order"]) or r["explicit_order"] <= 0)
            ]
            group_reasons: dict[int, list[str]] = {id(r): list(r["reasons"]) for r in json_records}
            if missing:
                for r in json_records:
                    if not r["has_explicit_order"]:
                        group_reasons[id(r)].append("missing_version_order")
                    else:
                        group_reasons[id(r)].append("ambiguous_version_order")
            elif invalid:
                for r in json_records:
                    group_reasons[id(r)].append("invalid_version_order")
            else:
                orders = [r["explicit_order"] for r in json_records]
                if len(set(orders)) != len(orders) or sorted(orders) != list(range(1, raw_count + 1)):
                    for r in json_records:
                        group_reasons[id(r)].append("invalid_version_order_sequence")
                if any(r["reasons"] for r in json_records):
                    # A rejected sibling makes the remaining sequence mapping
                    # ambiguous; fail closed for the whole source version set.
                    for r in json_records:
                        group_reasons[id(r)].append("ambiguous_version_order")
            for r in json_records:
                reasons = _reasons(group_reasons[id(r)])
                if reasons:
                    reject("version", r["version_id"], reasons, path=r["path"], source_id=dir_source_id)
                else:
                    r["resolved_order"] = r["explicit_order"]
                    grouped_by_source.setdefault(dir_source_id, []).append(r)

    # Accepted source/version items.
    for source_id, entries in sorted(grouped_by_source.items()):
        if any(r["reasons"] for r in entries):
            for r in entries:
                reject("version", r["version_id"], r["reasons"] or ["ambiguous_version_order"], path=r["path"], source_id=source_id)
            continue
        entries.sort(key=lambda r: r["resolved_order"])
        config_entry = config_by_id[source_id]
        source_item = add_item(
            "source", source_id, path=tree.get("config_rel"),
            _title=config_entry["title"],
        )
        source_plans[source_id] = {"item": source_item, "versions": []}
        for r in entries:
            clean = r["clean"]
            assert clean is not None
            version_item = add_item(
                "version", clean["version_id"], path=r["path"], source_id=source_id,
                _source_id=clean["source_id"],
                _version_id=clean["version_id"],
                _source_ref=clean["source_ref"],
                _content_sha256=clean["content_sha256"],
                _version_order=r["resolved_order"],
                _anchors=clean["anchors"],
            )
            version_plans[(source_id, clean["version_id"])] = {
                "item": version_item,
                "anchors": clean["anchors"],
                "content_sha256": clean["content_sha256"],
                "order": r["resolved_order"],
            }
            source_plans[source_id]["versions"].append(version_item)

    # --- candidates ---
    candidate_prefix = "data/production/candidates"
    for rel in sorted(files):
        parts = _relative_parts(rel, candidate_prefix)
        if parts is None:
            continue
        if len(parts) != 1:
            reject("candidate", rel, ["unsupported_nested_path"], path=rel)
            continue
        filename = parts[0]
        if not filename.endswith(".json"):
            reject("candidate", rel, ["unsupported_entry"], path=rel)
            continue
        stem = filename[:-5]
        parsed = _json_parse(files[rel])
        reasons, clean = _validate_candidate_record(parsed, file_stem=stem, version_plans=version_plans)
        # If a referenced version was itself rejected, make that explicit.
        if isinstance(parsed, dict):
            key = (parsed.get("source_id"), parsed.get("version_id"))
            if key not in version_plans:
                if "invalid_source_id" not in reasons and "invalid_version_id" not in reasons:
                    if "dangling_source_version" not in reasons:
                        reasons = _reasons(reasons + ["dangling_source_version"])
        if reasons:
            reject("candidate", stem if _valid_id(stem) else rel, reasons, path=rel)
        else:
            assert clean is not None
            item = add_item(
                "candidate", clean["candidate_id"], path=rel,
                _candidate_id=clean["candidate_id"],
                _source_id=clean["source_id"],
                _version_id=clean["version_id"],
                _payload=clean["payload"],
                _payload_sha256=clean["payload_sha256"],
                _evidence=clean["evidence"],
                _evidence_tuples=clean["evidence_tuples"],
            )
            candidate_plans[clean["candidate_id"]] = {**clean, "item": item}

    # --- cards and histories ---
    cards_prefix = "data/production/cards"
    card_items_by_id: dict[str, dict[str, Any]] = {}
    history_paths: dict[str, list[str]] = {}
    for rel in sorted(files):
        parts = _relative_parts(rel, cards_prefix)
        if parts is None or len(parts) == 0:
            continue
        if parts[0] == "history":
            if len(parts) >= 2:
                history_paths.setdefault(parts[1], []).append(rel)
            else:
                reject("card_history", rel, ["unsupported_history_entry"], path=rel)
            continue
        if len(parts) != 1:
            reject("card", rel, ["unsupported_nested_path"], path=rel)
            continue
        filename = parts[0]
        if not filename.endswith(".json"):
            reject("card", rel, ["unsupported_entry"], path=rel)
            continue
        stem = filename[:-5]
        parsed = _json_parse(files[rel])
        reasons, clean = _validate_artifact(
            parsed, file_stem=stem, kind="card",
            version_plans=version_plans, candidate_plans=candidate_plans,
        )
        record_id = parsed.get("id") if isinstance(parsed, dict) else None
        card_key = stem if _valid_id(stem) else rel
        if isinstance(record_id, str) and _valid_id(record_id) and record_id != stem:
            # Card is addressed by file identity; record id mismatch stays
            # rejected under the file identity.
            pass
        if reasons:
            item = reject("card", card_key, reasons, path=rel)
            card_items_by_id[stem] = {"status": "rejected", "item": item, "record": parsed}
        else:
            assert clean is not None
            item = add_item(
                "card", clean["card_id"], path=rel,
                _card_id=clean["card_id"],
                _candidate_id=clean["candidate_id"],
                _content=clean["content"],
                _content_sha256=clean["content_sha256"],
                _approved=True,
                _approval=clean["approval"],
            )
            card_items_by_id[clean["card_id"]] = {"status": "pending", "item": item, "record": parsed}

    # History presence makes multi-revision/ambiguous cards unsupported.
    for card_id, paths in sorted(history_paths.items()):
        existing = card_items_by_id.get(card_id)
        if existing is None:
            for rel in sorted(paths):
                reject("card_history", rel, ["orphan_history"], path=rel, card_id=card_id)
            continue
        item = existing["item"]
        record = existing["record"]
        if existing["status"] == "pending":
            item["reasons"] = _reasons(["unsupported_multi_revision_history"])
            item["status"] = "rejected"
            existing["status"] = "rejected"
        elif isinstance(record, dict) and _is_int(record.get("revision")) and record.get("revision") != 1:
            # already rejected; keep its reasons and mention the history
            if "unsupported_revision" in item.get("reasons", []):
                item["reasons"] = _reasons(item["reasons"] + ["unsupported_multi_revision_history"])
        for rel in sorted(paths):
            # Malformed history names are reported; valid rN.json snapshots are
            # represented by the rejected card item above.
            name = rel.rsplit("/", 1)[-1]
            if not re.fullmatch(r"r[1-9][0-9]*\.json", name):
                reject("card_history", rel, ["unsupported_history_entry"], path=rel, card_id=card_id)

    # --- drafts ---
    drafts_prefix = "data/production/drafts"
    draft_entries: list[dict[str, Any]] = []
    for rel in sorted(files):
        parts = _relative_parts(rel, drafts_prefix)
        if parts is None:
            continue
        if len(parts) != 1:
            reject("draft", rel, ["unsupported_nested_path"], path=rel)
            continue
        filename = parts[0]
        if not filename.endswith(".json"):
            reject("draft", rel, ["unsupported_entry"], path=rel)
            continue
        stem = filename[:-5]
        parsed = _json_parse(files[rel])
        reasons, clean = _validate_artifact(
            parsed, file_stem=stem, kind="draft",
            version_plans=version_plans, candidate_plans=candidate_plans,
        )
        draft_entries.append({
            "stem": stem,
            "rel": rel,
            "parsed": parsed,
            "reasons": reasons,
            "clean": clean,
        })

    # Group drafts by the card id they claim, to detect duplicate card IDs.
    drafts_by_card: dict[str, list[dict[str, Any]]] = {}
    for d in draft_entries:
        parsed = d["parsed"]
        card_id = parsed.get("id") if isinstance(parsed, dict) else None
        key = card_id if isinstance(card_id, str) and card_id else f"__invalid__:{d['rel']}"
        drafts_by_card.setdefault(key, []).append(d)
    for card_id, group in sorted(drafts_by_card.items()):
        card_file = card_items_by_id.get(card_id) if not card_id.startswith("__invalid__:") else None
        if len(group) > 1 and card_file is None:
            for d in group:
                reasons = d["reasons"] + ["duplicate_card_id"]
                reject("draft", d["stem"] if _valid_id(d["stem"]) else d["rel"], reasons, path=d["rel"])
            continue
        for d in group:
            if d["reasons"]:
                reject("draft", d["stem"] if _valid_id(d["stem"]) else d["rel"], d["reasons"], path=d["rel"])
                continue
            assert d["clean"] is not None
            parsed = d["parsed"]
            assert isinstance(parsed, dict)
            if card_file is not None:
                if card_file["status"] == "pending" and isinstance(card_file["record"], dict) and _artifact_semantic(card_file["record"]) == _artifact_semantic(parsed):
                    add_item(
                        "draft", d["stem"], path=d["rel"], status="skipped_superseded",
                        reasons=["approved_card_present"], _draft_id=d["stem"], _card_id=card_id,
                    )
                else:
                    reject("draft", d["stem"], ["duplicate_id_conflict"], path=d["rel"], card_id=card_id)
                continue
            item = add_item(
                "draft", d["stem"], path=d["rel"],
                _draft_id=d["stem"],
                _card_id=card_id,
                _candidate_id=d["clean"]["candidate_id"],
                _content=d["clean"]["content"],
                _content_sha256=d["clean"]["content_sha256"],
                _approved=False,
                _approval=None,
            )
            # Mark internal record for duplicate card-id grouping.
            item["_draft_card_id"] = card_id

    return {
        "fatal": _reasons(fatal),
        "items": items,
        "source_plans": source_plans,
        "version_plans": version_plans,
        "candidate_plans": candidate_plans,
    }


# ---------------------------------------------------------------------------
# Repository adapters / DB inspection
# ---------------------------------------------------------------------------

def _supported_kwargs(fn: Any, candidates: dict[str, Any]) -> dict[str, Any]:
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
        return dict(candidates)
    return {key: value for key, value in candidates.items() if key in parameters}


def _rows(connection: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cursor = connection.execute(sql, params)
    names = [column[0] for column in cursor.description or []]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _repo_call(fn: Any, *args: Any, actor: str = _ACTOR, key: str, optional: dict[str, Any] | None = None) -> Any:
    kwargs: dict[str, Any] = {"actor": actor, "idempotency_key": key}
    if optional:
        kwargs.update(_supported_kwargs(fn, optional))
    return fn(*args, **kwargs)


def _public_item(item: dict[str, Any]) -> dict[str, Any]:
    result = {key: value for key, value in item.items() if not key.startswith("_")}
    if "reasons" in result:
        result["reasons"] = list(dict.fromkeys(result["reasons"]))
        if not result["reasons"]:
            result.pop("reasons")
    return result


def _compute_counts(items: list[dict[str, Any]]) -> dict[str, Any]:
    status_keys = ("imported", "already_present", "rejected", "skipped", "would_import", "pending", "not_processed", "rolled_back")
    counts: dict[str, Any] = {"total": len(items)}
    for key in status_keys:
        counts[key] = 0
    by_kind: dict[str, dict[str, int]] = {}
    for item in items:
        status = item.get("status", "pending")
        bucket = "skipped" if status == "skipped_superseded" else status
        if bucket in counts:
            counts[bucket] += 1
        kind = item.get("kind", "unknown")
        kind_counts = by_kind.setdefault(kind, {"total": 0, "imported": 0, "already_present": 0, "rejected": 0, "skipped": 0, "would_import": 0, "pending": 0, "not_processed": 0})
        kind_counts["total"] += 1
        if bucket in kind_counts:
            kind_counts[bucket] += 1
    counts["by_kind"] = by_kind
    return counts


def _build_mapping(items: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    mapping: dict[str, dict[str, str]] = {"sources": {}, "versions": {}, "candidates": {}, "cards": {}, "drafts": {}}
    for item in items:
        status = item.get("status")
        if status == "rejected":
            continue
        kind, ident = item.get("kind"), item.get("id")
        if kind == "source":
            mapping["sources"][ident] = ident
        elif kind == "version":
            sid = item.get("source_id")
            if sid:
                mapping["versions"][f"{sid}/{ident}"] = f"{sid}/{ident}"
        elif kind == "candidate":
            mapping["candidates"][ident] = ident
        elif kind == "card":
            mapping["cards"][ident] = ident
        elif kind == "draft":
            card_id = item.get("_card_id")
            if card_id:
                mapping["drafts"][ident] = card_id
    return mapping


def _public_backup_metadata(meta: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strip host paths from backup metadata before returning it publicly."""
    if meta is None:
        return None
    result = {
        key: value
        for key, value in meta.items()
        if key not in {"output", "path", "restored", "backup"}
    }
    location = meta.get("output") if meta.get("output") is not None else meta.get("path")
    if isinstance(location, str) and location:
        name = Path(location).name
        if name:
            result["filename"] = name
    return result


def _public_rollback_info(info: dict[str, Any] | None) -> dict[str, Any] | None:
    if info is None:
        return None
    return {
        key: value
        for key, value in info.items()
        if key not in {"output", "path", "restored", "backup"}
    }


def _report(
    *,
    status: str,
    dry_run: bool,
    root: Path | None,
    source_sha256: str | None,
    items: list[dict[str, Any]],
    errors: list[str],
    backup: dict[str, Any] | None,
    migration_id: str | None,
    old_root_unchanged: bool | None,
    rollback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    public_items = [_public_item(item) for item in items]
    rejected = [item for item in public_items if item.get("status") == "rejected"]
    root_name = root.name if root is not None and root.name else None
    report: dict[str, Any] = {
        "status": status,
        "ok": status in {"dry_run", "completed", "completed_with_rejections"},
        "dry_run": dry_run,
        "old_root": root_name,
        "source_sha256": source_sha256,
        "backup": _public_backup_metadata(backup),
        "migration_id": migration_id,
        "old_root_unchanged": old_root_unchanged,
        "counts": _compute_counts(items),
        "mapping": _build_mapping(items),
        "items": public_items,
        "rejected": rejected,
        "errors": list(dict.fromkeys(errors)),
    }
    if rollback is not None:
        report["rollback"] = _public_rollback_info(rollback)
    return report


# ---------------------------------------------------------------------------
# Real migration: backup, precheck against existing authority, apply
# ---------------------------------------------------------------------------

class _Abort(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _root_signature(tree: dict[str, Any]) -> tuple[Any, ...]:
    return (
        tree.get("sha256"),
        tuple(sorted(tree.get("symlinks", []))),
        tuple(sorted(tree.get("fatal", []))),
    )


def _cascade(plan_items: dict[str, dict[str, Any]], items: list[dict[str, Any]], *, reason_override: dict[str, str] | None = None) -> None:
    """Reject dependants of rejected source/version/candidate items."""
    source_status: dict[str, str] = {}
    version_status: dict[tuple[str, str], str] = {}
    candidate_status: dict[str, str] = {}
    for item in items:
        if item.get("kind") == "source":
            source_status[item["id"]] = item["status"]
        elif item.get("kind") == "version":
            version_status[(item["source_id"], item["id"])] = item["status"]
        elif item.get("kind") == "candidate":
            candidate_status[item["id"]] = item["status"]

    def mark(item: dict[str, Any], reason: str) -> None:
        if item["status"] == "rejected":
            if reason not in item.get("reasons", []):
                item.setdefault("reasons", []).append(reason)
            return
        if item["status"] in {"skipped_superseded"}:
            return
        item["status"] = "rejected"
        item["reasons"] = _reasons(list(item.get("reasons", [])) + [reason])

    changed = True
    while changed:
        changed = False
        for item in items:
            prior = item["status"]
            kind = item["kind"]
            if kind == "version":
                if source_status.get(item.get("source_id")) == "rejected":
                    mark(item, "source_rejected")
            elif kind == "candidate" or (kind == "card" and item.get("_approved") is False and item.get("id") is not None):
                pass
            if kind == "candidate":
                if version_status.get((item.get("_source_id"), item.get("_version_id"))) == "rejected":
                    mark(item, "dangling_source_version")
            elif kind == "card":
                if candidate_status.get(item.get("_candidate_id")) == "rejected":
                    mark(item, "dangling_candidate")
            elif kind == "draft":
                if candidate_status.get(item.get("_candidate_id")) == "rejected":
                    mark(item, "dangling_candidate")
            # Re-sync status maps for next pass.
            if item["status"] != prior:
                changed = True
                if kind == "source":
                    source_status[item["id"]] = item["status"]
                elif kind == "version":
                    version_status[(item["source_id"], item["id"])] = item["status"]
                elif kind == "candidate":
                    candidate_status[item["id"]] = item["status"]


def _precheck_existing(repo: Any, plan: dict[str, Any]) -> None:
    """Mark matching pre-existing entities and reject DB-state conflicts."""
    connection: sqlite3.Connection = repo.db
    items: list[dict[str, Any]] = plan["items"]
    sources = {row["source_id"]: row for row in _rows(connection, "SELECT source_id,title,lifecycle FROM sources")}
    grants = {(row["source_id"], row["principal"]): row for row in _rows(connection, "SELECT source_id,principal,granted,grant_revision FROM source_grants")}
    versions = _rows(connection, "SELECT source_id,version_id,version_order,source_ref,content_sha256 FROM source_versions ORDER BY source_id,version_order")
    versions_by_id = {(row["source_id"], row["version_id"]): row for row in versions}
    candidates = {row["candidate_id"]: row for row in _rows(connection, "SELECT candidate_id,source_id,version_id,payload_json,payload_sha256 FROM candidates")}
    card_rows = {row["card_id"]: row for row in _rows(connection, "SELECT card_id,current_revision,lifecycle FROM material_cards")}
    revisions: dict[str, list[dict[str, Any]]] = {}
    for row in _rows(connection, "SELECT card_id,revision,candidate_id,content_json,content_sha256 FROM card_revisions ORDER BY card_id,revision"):
        revisions.setdefault(row["card_id"], []).append(row)
    approvals: dict[str, list[dict[str, Any]]] = {}
    for row in _rows(connection, "SELECT approval_id,card_id,revision,content_sha256,state FROM approvals"):
        approvals.setdefault(row["card_id"], []).append(row)

    # Sources and versions.
    max_orders: dict[str, int] = {}
    for row in versions:
        max_orders[row["source_id"]] = max(max_orders.get(row["source_id"], 0), row["version_order"])
    for source_id, source_plan in sorted(plan["source_plans"].items()):
        item = source_plan["item"]
        if item["status"] == "rejected":
            continue
        existing = sources.get(source_id)
        grant = grants.get((source_id, _ACTOR))
        if existing is not None:
            if existing["title"] != item["_title"]:
                item["status"] = "rejected"
                item["reasons"] = ["existing_source_conflict"]
                continue
            if existing["lifecycle"] != "active":
                item["status"] = "rejected"
                item["reasons"] = ["existing_source_state_conflict"]
                continue
            if grant is not None and not grant["granted"]:
                item["status"] = "rejected"
                item["reasons"] = ["existing_grant_revoked"]
                continue
            if grant is not None and grant["granted"]:
                item["_skip_apply"] = True
        for version_item in source_plan["versions"]:
            if version_item["status"] == "rejected":
                continue
            if item["status"] == "rejected":
                version_item["status"] = "rejected"
                version_item["reasons"] = ["source_rejected"]
                continue
            key = (version_item["_source_id"], version_item["_version_id"])
            existing_version = versions_by_id.get(key)
            desired_order = version_item["_version_order"]
            if existing_version is not None:
                if (
                    existing_version["version_order"] == desired_order
                    and existing_version["source_ref"] == version_item["_source_ref"]
                    and existing_version["content_sha256"] == version_item["_content_sha256"]
                ):
                    version_item["_skip_apply"] = True
                    version_item["status"] = "already_present"
                else:
                    version_item["status"] = "rejected"
                    version_item["reasons"] = ["existing_version_conflict"]
                max_orders[version_item["_source_id"]] = max(
                    max_orders.get(version_item["_source_id"], 0),
                    existing_version["version_order"],
                )
            else:
                next_order = max_orders.get(version_item["_source_id"], 0) + 1
                if next_order != desired_order:
                    version_item["status"] = "rejected"
                    version_item["reasons"] = ["existing_version_order_conflict"]
                else:
                    max_orders[version_item["_source_id"]] = next_order
        if item["status"] != "rejected":
            if item.get("_skip_apply"):
                item["status"] = "already_present"
            # else stays pending for apply (register and/or grant)

    # Candidates.
    for candidate_id, candidate_plan in sorted(plan["candidate_plans"].items()):
        item = candidate_plan["item"]
        if item["status"] == "rejected":
            continue
        existing = candidates.get(candidate_id)
        if existing is not None:
            try:
                existing_payload = json.loads(existing["payload_json"])
            except (TypeError, ValueError):
                existing_payload = _INVALID
            if (
                existing_payload == item["_payload"]
                and existing["source_id"] == item["_source_id"]
                and existing["version_id"] == item["_version_id"]
            ):
                item["_skip_apply"] = True
                item["status"] = "already_present"
            else:
                item["status"] = "rejected"
                item["reasons"] = ["existing_candidate_conflict"]

    # Cards and drafts (both become material cards).
    for item in items:
        if item["kind"] not in {"card", "draft"}:
            continue
        if item["status"] in {"rejected", "skipped_superseded"}:
            continue
        card_id = item.get("_card_id")
        existing_card = card_rows.get(card_id)
        if existing_card is not None:
            card_revs = revisions.get(card_id, [])
            if len(card_revs) == 1 and card_revs[0]["revision"] == 1 and card_revs[0]["candidate_id"] == item["_candidate_id"]:
                try:
                    existing_content = json.loads(card_revs[0]["content_json"])
                except (TypeError, ValueError):
                    existing_content = _INVALID
                normalized_expected = _normalize_content_for_precheck(item["_content"])
                stored_sha = card_revs[0]["content_sha256"]
                if existing_content == item["_content"] or (
                    normalized_expected is not None and existing_content == normalized_expected
                ):
                    if item["_approved"]:
                        active = [
                            row for row in approvals.get(card_id, [])
                            if row["state"] == "approved"
                            and row["revision"] == 1
                            and row["content_sha256"] == stored_sha
                        ]
                        if active:
                            item["_skip_apply"] = True
                            item["status"] = "already_present"
                        else:
                            item["status"] = "rejected"
                            item["reasons"] = ["existing_approval_conflict"]
                    else:
                        item["_skip_apply"] = True
                        item["status"] = "already_present"
                else:
                    item["status"] = "rejected"
                    item["reasons"] = ["existing_card_conflict"]
            else:
                item["status"] = "rejected"
                item["reasons"] = ["existing_card_conflict"]

    # Duplicate card ids among remaining planned cards/drafts.
    seen_cards: dict[str, dict[str, Any]] = {}
    for item in items:
        if item["kind"] not in {"card", "draft"} or item["status"] in {"rejected", "skipped_superseded"}:
            continue
        card_id = item.get("_card_id")
        if card_id in seen_cards:
            item["status"] = "rejected"
            item["reasons"] = ["duplicate_card_id"]
        else:
            seen_cards[card_id] = item

    _cascade({}, items)


def _apply_plan(repo: Any, plan: dict[str, Any]) -> None:
    items: list[dict[str, Any]] = plan["items"]
    # Rejected/skipped items may lack internal apply fields; only pending
    # items are sorted and applied.
    source_items = [i for i in items if i["kind"] == "source" and i["status"] == "pending"]
    version_items = [i for i in items if i["kind"] == "version" and i["status"] == "pending"]
    candidate_items = [i for i in items if i["kind"] == "candidate" and i["status"] == "pending"]
    artifact_items = [i for i in items if i["kind"] in {"card", "draft"} and i["status"] == "pending"]

    for item in source_items:
        if item["status"] != "pending":
            continue
        sid = item["id"]
        _repo_call(repo.register, sid, item["_title"], key=_idempotency_key("source.register", sid, item["_title"]))
        _repo_call(repo.grant, sid, _ACTOR, key=_idempotency_key("source.grant", sid))
        item["status"] = "imported"

    version_items.sort(key=lambda i: (i["_source_id"], i["_version_order"]))
    for item in version_items:
        if item["status"] != "pending":
            continue
        sid, vid = item["_source_id"], item["_version_id"]
        _repo_call(
            repo.version, sid, vid, item["_source_ref"], item["_content_sha256"],
            key=_idempotency_key("source.version", f"{sid}/{vid}", item["_content_sha256"]),
        )
        item["status"] = "imported"

    for item in candidate_items:
        if item["status"] != "pending":
            continue
        cid = item["_candidate_id"]
        optional = {"evidence": item["_evidence"]} if item.get("_evidence") is not None else None
        kwargs: dict[str, Any] = {"actor": _ACTOR, "idempotency_key": _idempotency_key("candidate.create", cid, item["_payload_sha256"])}
        if optional:
            kwargs.update(_supported_kwargs(repo.create_candidate, optional))
        repo.create_candidate(cid, item["_source_id"], item["_version_id"], item["_payload"], **kwargs)
        item["status"] = "imported"

    for item in artifact_items:
        if item["status"] != "pending":
            continue
        card_id = item["_card_id"]
        content_sha = item["_content_sha256"]
        create_kwargs: dict[str, Any] = {"actor": _ACTOR, "idempotency_key": _idempotency_key("card.create", card_id, content_sha)}
        repo.create_card(card_id, item["_candidate_id"], item["_content"], **create_kwargs)
        if item["_approved"]:
            approval = item["_approval"] or {}
            optional = {"reviewer": approval.get("reviewer"), "note": approval.get("note")}
            optional = {k: v for k, v in optional.items() if v is not None}
            approve_kwargs: dict[str, Any] = {
                "actor": _ACTOR,
                "idempotency_key": _idempotency_key("card.approve", f"{card_id}/1", content_sha),
            }
            approve_kwargs.update(_supported_kwargs(repo.approve, optional))
            repo.approve(card_id, 1, **approve_kwargs)
        item["status"] = "imported"


def _insert_migration_run(
    repo: Any,
    report: dict[str, Any],
    *,
    migration_id: str,
    source_sha256: str,
    backup_output: str,
    created_at_ms: int,
) -> None:
    """Insert migration metadata in the caller's single transaction."""
    payload = _canonical_json(report)
    repo.db.execute(
        "INSERT INTO migration_runs(migration_id,source_sha256,backup_path,report_json,created_at_ms) VALUES(?,?,?,?,?)",
        (migration_id, source_sha256, backup_output, payload, created_at_ms),
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def migrate_legacy(
    old_root: str | os.PathLike[str],
    db_path: str | os.PathLike[str],
    *,
    dry_run: bool = False,
    backup_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Explicitly migrate a frozen legacy NML data root into SQLite.

    See module docstring for validation/approval/order policy. Returns a
    report dict with ``status`` (``dry_run``/``completed``/
    ``completed_with_rejections``/``failed``), counts, per-item statuses,
    rejected list with reasons, ID mapping, backup metadata and migration id.
    Dry runs never create or mutate the SQLite file or backup files.
    """
    dry_run = bool(dry_run)
    tree = _load_old_root(old_root)
    root = tree.get("root")
    source_sha256 = tree.get("sha256")
    signature = _root_signature(tree)
    plan = _preflight(tree)
    items: list[dict[str, Any]] = plan["items"]
    fatal: list[str] = plan["fatal"]
    if fatal:
        return _report(
            status="failed", dry_run=dry_run, root=root, source_sha256=source_sha256,
            items=items, errors=fatal, backup=None, migration_id=None,
            old_root_unchanged=None,
        )

    if dry_run:
        for item in items:
            if item["status"] == "pending":
                item["status"] = "would_import"
        return _report(
            status="dry_run", dry_run=True, root=root, source_sha256=source_sha256,
            items=items, errors=[], backup=None, migration_id=None,
            old_root_unchanged=True,
        )

    # Lazy import keeps dry-run/preflight usable without the extended core.
    try:
        try:
            from . import sqlite_source as _sqlite_source
        except ImportError:
            import sqlite_source as _sqlite_source  # type: ignore
        repository_cls = _sqlite_source.SourceRepository
        nml_error = _sqlite_source.NMLError
        schema_version = getattr(_sqlite_source, "SCHEMA_VERSION", None)
    except Exception:
        return _report(
            status="failed", dry_run=False, root=root, source_sha256=source_sha256,
            items=items, errors=["core_api_unavailable"], backup=None, migration_id=None,
            old_root_unchanged=None,
        )

    db = Path(db_path)
    db_existed = db.exists()
    if db_existed and not db.is_file():
        return _report(
            status="failed", dry_run=False, root=root, source_sha256=source_sha256,
            items=items, errors=["db_not_file"], backup=None, migration_id=None,
            old_root_unchanged=None,
        )
    # Determine backup destination before any DB write.
    if backup_path is None:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        candidate = db.with_name(f"{db.name}.pre-migration-{stamp}.bak")
        counter = 0
        while candidate.exists():
            counter += 1
            candidate = db.with_name(f"{db.name}.pre-migration-{stamp}-{counter}.bak")
        backup_target = candidate
    else:
        backup_target = Path(backup_path)

    # The legacy root is frozen read-only input: never write the new authority
    # or its backup inside it.
    if root is not None:
        root_resolved = Path(root).resolve()
        for label, candidate_path in (("db", db), ("backup", backup_target)):
            try:
                candidate_resolved = candidate_path.resolve(strict=False)
                candidate_resolved.relative_to(root_resolved)
            except ValueError:
                continue
            except OSError:
                continue
            return _report(
                status="failed", dry_run=False, root=root, source_sha256=source_sha256,
                items=items, errors=[f"{label}_inside_old_root"], backup=None,
                migration_id=None, old_root_unchanged=True,
            )

    created_db_for_backup = False
    repo = None
    backup_meta: dict[str, Any] | None = None
    rollback_info: dict[str, Any] | None = None

    def fail(code: str, *, transaction_rolled_back: bool = False) -> dict[str, Any]:
        nonlocal repo, rollback_info
        errors = [code]
        if transaction_rolled_back:
            # Errors inside ``with repo.transaction():`` are rolled back by
            # SQLite as one transaction; the pre-migration backup is retained
            # as an operator fallback, not automatically restored here.
            if repo is not None:
                try:
                    if repo.db.in_transaction:
                        repo.db.execute("ROLLBACK")
                except Exception:
                    pass
            rollback_info = {"status": "rolled_back", "mechanism": "single_transaction"}
            for item in items:
                if item.get("status") == "imported":
                    item["status"] = "rolled_back"
                elif item.get("status") == "pending":
                    item["status"] = "not_processed"
        else:
            rollback_info = None
            for item in items:
                if item.get("status") == "pending":
                    item["status"] = "not_processed"
        if code.startswith("old_root_changed"):
            unchanged: bool | None = False
        elif root is not None:
            try:
                unchanged = _root_signature(_load_old_root(root)) == signature
            except Exception:
                unchanged = False
        else:
            unchanged = True
        return _report(
            status="failed", dry_run=False, root=root, source_sha256=source_sha256,
            items=items, errors=errors, backup=backup_meta, migration_id=None,
            old_root_unchanged=unchanged, rollback=rollback_info,
        )

    try:
        # Initialize an empty authority when the DB does not exist yet, then
        # immediately take the pre-write consistent backup.
        if not db_existed:
            try:
                tmp_repo = repository_cls(db, initialize=True)
                tmp_repo.close()
                created_db_for_backup = True
            except Exception:
                if not db_existed and db.exists():
                    try:
                        _backup._cleanup_db_files(db)
                    except Exception:
                        pass
                return fail("db_initialize_failed")
        try:
            kwargs = {"force": False}
            if schema_version is not None:
                kwargs["expected_schema_version"] = schema_version
            backup_meta = _backup.backup_database(db, backup_target, **kwargs)
        except _backup.BackupError as error:
            if created_db_for_backup:
                try:
                    _backup._cleanup_db_files(db)
                except Exception:
                    pass
            return fail("backup_failed:" + error.code)
        except Exception:
            if created_db_for_backup:
                try:
                    _backup._cleanup_db_files(db)
                except Exception:
                    pass
            return fail("backup_failed")

        # Open the authority for validation/application after the backup.
        try:
            repo = repository_cls(db, initialize=True)
        except Exception:
            return fail("db_open_failed")
        if "migration_runs" not in {
            row["name"] for row in _rows(repo.db, "SELECT name FROM sqlite_master WHERE type='table'")
        }:
            return fail("migration_table_missing")

        # Re-check that the legacy root is still frozen before applying.
        try:
            tree_now = _load_old_root(root)
        except Exception:
            return fail("old_root_changed_before_apply")
        if _root_signature(tree_now) != signature:
            return fail("old_root_changed_before_apply")

        if not callable(getattr(repo, "transaction", None)):
            return fail("transaction_api_unavailable")

        # Single atomic migration batch: precheck against authority, all
        # domain imports, post-apply legacy-root verification, and the
        # migration_runs metadata row share one BEGIN IMMEDIATE transaction.
        try:
            with repo.transaction():
                # DB-state precheck and conflict cascades run inside the same
                # write transaction so concurrent writers cannot interleave.
                try:
                    _precheck_existing(repo, plan)
                except Exception:
                    raise _Abort("precheck_failed")
                _apply_plan(repo, plan)

                try:
                    tree_after = _load_old_root(root)
                except Exception:
                    raise _Abort("old_root_changed_after_apply")
                if _root_signature(tree_after) != signature:
                    raise _Abort("old_root_changed_after_apply")

                assert backup_meta is not None
                backup_meta["verified"] = True
                migration_id = "MIG-" + uuid.uuid4().hex[:20]
                rejected_count = sum(1 for item in items if item["status"] == "rejected")
                status = "completed_with_rejections" if rejected_count else "completed"
                report = _report(
                    status=status, dry_run=False, root=root, source_sha256=source_sha256,
                    items=items, errors=[], backup=backup_meta, migration_id=migration_id,
                    old_root_unchanged=True,
                )
                _insert_migration_run(
                    repo, report,
                    migration_id=migration_id,
                    source_sha256=source_sha256,
                    backup_output=str(backup_target),
                    created_at_ms=_now_ms(),
                )
        except nml_error as error:
            return fail("repository_error:" + getattr(error, "code", "error"), transaction_rolled_back=True)
        except _Abort as error:
            return fail(error.code, transaction_rolled_back=True)
        except Exception:
            return fail("apply_failed", transaction_rolled_back=True)
        return report
    finally:
        if repo is not None:
            try:
                repo.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Convenience loaders (read-only)
# ---------------------------------------------------------------------------

def load_migration_json(path: str | os.PathLike[str], *, max_bytes: int = _MAX_FILE_BYTES) -> Any:
    """Read one legacy JSON document (bounded size) without following symlinks."""
    target = Path(path)
    if target.is_symlink():
        raise ValueError("symlink_not_allowed")
    if not target.is_file():
        raise ValueError("file_not_found")
    if target.stat().st_size > max_bytes:
        raise ValueError("file_too_large")
    try:
        with target.open("rb") as handle:
            data = handle.read(max_bytes + 1)
    except OSError:
        raise ValueError("unreadable_file") from None
    if len(data) > max_bytes:
        raise ValueError("file_too_large")
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise ValueError("invalid_json") from None


def load_legacy_records(old_root: str | os.PathLike[str]) -> dict[str, Any]:
    """Read-only helper returning the loaded legacy JSON records and snapshot hash.

    Intended for inspection/preflight tooling. Never writes under old_root.
    """
    tree = _load_old_root(old_root)
    records: dict[str, list[dict[str, Any]]] = {
        "sources": [], "candidates": [], "drafts": [], "cards": [], "issues": [],
    }
    for rel, data in sorted(tree["files"].items()):
        if rel.startswith("data/production/sources/") and rel.endswith(".json"):
            bucket = "sources"
        elif rel.startswith("data/production/candidates/") and rel.endswith(".json"):
            bucket = "candidates"
        elif rel.startswith("data/production/drafts/") and rel.endswith(".json"):
            bucket = "drafts"
        elif rel.startswith("data/production/cards/") and rel.endswith(".json") and "/history/" not in rel:
            bucket = "cards"
        else:
            continue
        parsed = _json_parse(data)
        if parsed is _INVALID:
            records["issues"].append({"path": rel, "reason": "invalid_json"})
        else:
            records[bucket].append({"path": rel, "record": parsed})
    return {
        "source_sha256": tree.get("sha256"),
        "fatal": list(tree.get("fatal", [])),
        "records": records,
    }
