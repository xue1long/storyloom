"""Transactional SQLite source/core repository for NML R1/R2.

Single write gate: every domain mutation is one BEGIN IMMEDIATE transaction
(input validation -> authority checks -> entity writes -> audit event/dedup ->
COMMIT).  Queries read a consistent snapshot and compute eligibility from the
authoritative tables; derived index tables never decide eligibility.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SCHEMA_VERSION = 6
_UPGRADABLE_SCHEMA_VERSION = 4
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SHA = re.compile(r"^sha256:[0-9a-f]{64}$")

# P1-P2 offline collection adapters: proposals, explicit rights approvals,
# collection run records and provider credit accounting.
_COLLECTION_PATHS = (
    "direct_origin_fetch",
    "tavily_extract",
    "manual_import",
    "firecrawl_scrape",
)
_COLLECTION_GRANT_VALUES = ("allowed", "denied", "unknown")
_COLLECTION_PROPOSAL_STATUSES = ("pending", "approved", "rejected")
_COLLECTION_APPROVAL_STATES = ("approved", "reapproval_required", "revoked")
_COLLECTION_RUN_COMMANDS = ("discover", "approve-source", "collect")
_COLLECTION_RUN_STATUS_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,47}$")
_PROPOSAL_ID_RE = re.compile(r"^PROP-[A-Za-z0-9][A-Za-z0-9._:-]{0,122}$")
_PROVIDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_PERIOD_RE = re.compile(r"^[0-9]{4}-(0[1-9]|1[0-2])$")
_COLLECTION_MAX_URL = 2048
_COLLECTION_MAX_TITLE = 512
_COLLECTION_MAX_SNIPPET = 4096
_COLLECTION_MAX_DOMAIN = 253
_COLLECTION_MAX_RIGHTS_BASIS = 512
_COLLECTION_MAX_REVIEWER = 256
_COLLECTION_MAX_REASON = 256
_SQLITE_MAX_INT = 9_223_372_036_854_775_807
_SQLITE_MIN_INT = -9_223_372_036_854_775_808

# V1.2 R1/R2 source text ingestion, paragraph anchors and pipeline run records.
_RAW_RETENTIONS = ("allowed", "denied")
_MAX_TEXT_CHARS = 2_000_000
_MAX_PARAGRAPHS = 50_000
_PIPELINE_RUN_STATUSES = frozenset(
    {
        "completed",
        "completed_with_rejections",
        "failed",
        "dry_run",
        "blocked",
        "partial",
        "success",
        "error",
        "ok",
    }
)
# Host absolute path shapes that must never be persisted in a run report.
# Detection searches anywhere in a string (sentence-start, embedded, quoted):
# - drive paths like C:\x or D:/x, but not URL schemes such as https:// (the
#   scheme letter is preceded by another scheme character) nor scheme:// forms;
# - UNC paths \\server\share (backslash form, anywhere);
# - POSIX/UNC-root paths starting with "/" at a token boundary (single or
#   multiple segments, with/without trailing slash, e.g. /home, /home/,
#   /etc/, /tmp/a/b, //server/share, path:/home/x); a "/" inside a relative
#   path (docs/report.json, ./x, ../x) is not at a boundary;
# - file:/ URIs which name host filesystem paths.
# URL spans (scheme://...) are masked before slash detection so legitimate
# https://example.org/a/b, HTTP://...#, https://host:8443/a/b URLs pass,
# while embedded host paths outside the URL (e.g. "see https://x/y and /home")
# are still rejected.
_WIN_ABS_PATH = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z]:[\\/](?!/)")
_UNC_ABS_PATH = re.compile(r"\\\\[^\\\s\"']+\\[^\\\s\"']+")
_SLASH_ABS_PATH = re.compile(r"(?<![A-Za-z0-9._~%+@-])/(?=/|[A-Za-z0-9._~-])")
_URL_SPAN = re.compile(r"(?i)\b(?:https?|ftps?|wss?)://[^\s\"'<>]*")
_FILE_URI = re.compile(r"(?i)(?<![A-Za-z0-9])file:/")


def _contains_host_path(value: str) -> bool:
    """Return True when a report string contains a host filesystem path."""
    if (
        _WIN_ABS_PATH.search(value)
        or _UNC_ABS_PATH.search(value)
        or _FILE_URI.search(value)
    ):
        return True
    without_urls = _URL_SPAN.sub(" ", value)
    return _SLASH_ABS_PATH.search(without_urls) is not None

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
_MAX_JSON_CHARS = 1_000_000
_MAX_LIMIT = 1000


class NMLError(Exception):
    code = "storage_failure"

    def __init__(self, message: str | None = None):
        super().__init__(self.code if message is None else message)


class InvalidInput(NMLError): code = "invalid_input"
class NotFound(NMLError): code = "not_found"
class Conflict(NMLError): code = "conflict"
class Unauthorized(NMLError): code = "unauthorized"
class InvariantViolation(NMLError): code = "invariant_violation"
class SchemaMismatch(NMLError): code = "schema_mismatch"
class StorageFailure(NMLError): code = "storage_failure"


_V5_TABLE_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS collection_proposals(
  proposal_id TEXT PRIMARY KEY CHECK(substr(proposal_id,1,5)='PROP-' AND length(proposal_id)<=128),
  url TEXT NOT NULL UNIQUE CHECK(length(url) BETWEEN 1 AND 2048),
  title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 512),
  snippet TEXT NOT NULL CHECK(length(snippet)<=4096),
  domain TEXT NOT NULL CHECK(length(domain) BETWEEN 1 AND 253),
  score REAL CHECK(score IS NULL OR abs(score)<=1.7976931348623157e308),
  provider TEXT NOT NULL CHECK(length(provider) BETWEEN 1 AND 64),
  status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected')),
  created_at_ms INTEGER NOT NULL,
  updated_at_ms INTEGER NOT NULL
);""",
    """CREATE TABLE IF NOT EXISTS collection_approvals(
  proposal_id TEXT PRIMARY KEY REFERENCES collection_proposals(proposal_id),
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  approval_revision INTEGER NOT NULL CHECK(approval_revision>0),
  collection_path TEXT NOT NULL CHECK(collection_path IN ('direct_origin_fetch','tavily_extract','manual_import','firecrawl_scrape')),
  access TEXT NOT NULL CHECK(access IN ('allowed','denied','unknown')),
  processing TEXT NOT NULL CHECK(processing IN ('allowed','denied','unknown')),
  raw_retention TEXT NOT NULL CHECK(raw_retention IN ('allowed','denied','unknown')),
  rights_basis TEXT NOT NULL CHECK(length(rights_basis) BETWEEN 1 AND 512),
  reviewer TEXT NOT NULL CHECK(length(reviewer) BETWEEN 1 AND 256),
  state TEXT NOT NULL CHECK(state IN ('approved','reapproval_required','revoked')),
  failure_reason TEXT CHECK(failure_reason IS NULL OR length(failure_reason) BETWEEN 1 AND 256),
  approved_at_ms INTEGER NOT NULL,
  updated_at_ms INTEGER NOT NULL,
  CHECK(state!='reapproval_required' OR failure_reason IS NOT NULL)
);""",
    """CREATE TABLE IF NOT EXISTS collection_runs(
  run_id TEXT PRIMARY KEY CHECK(length(run_id) BETWEEN 1 AND 128),
  command TEXT NOT NULL CHECK(command IN ('discover','approve-source','collect')),
  proposal_id TEXT CHECK(proposal_id IS NULL OR length(proposal_id) BETWEEN 1 AND 128),
  collection_path TEXT CHECK(collection_path IS NULL OR collection_path IN ('direct_origin_fetch','tavily_extract','manual_import','firecrawl_scrape')),
  provider TEXT CHECK(provider IS NULL OR length(provider) BETWEEN 1 AND 64),
  execution_mode TEXT CHECK(execution_mode IS NULL OR length(execution_mode) BETWEEN 1 AND 128),
  upstream_version TEXT CHECK(upstream_version IS NULL OR length(upstream_version) BETWEEN 1 AND 256),
  status TEXT NOT NULL CHECK(length(status) BETWEEN 1 AND 64),
  target_status INTEGER,
  failure_reason TEXT CHECK(failure_reason IS NULL OR length(failure_reason) BETWEEN 1 AND 256),
  warnings_json TEXT NOT NULL,
  report_json TEXT NOT NULL,
  report_sha256 TEXT NOT NULL CHECK(length(report_sha256)=71 AND substr(report_sha256,1,7)='sha256:'),
  created_at_ms INTEGER NOT NULL
);""",
    """CREATE TABLE IF NOT EXISTS provider_usage(
  provider TEXT NOT NULL CHECK(length(provider) BETWEEN 1 AND 64),
  period TEXT NOT NULL CHECK(length(period)=7 AND substr(period,5,1)='-'),
  credits INTEGER NOT NULL CHECK(credits>=0),
  updated_at_ms INTEGER NOT NULL,
  PRIMARY KEY(provider, period)
);""",
)

_V6_TABLE_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS collection_watermarks(
  proposal_id TEXT PRIMARY KEY REFERENCES collection_proposals(proposal_id),
  source_id TEXT NOT NULL,
  url TEXT NOT NULL CHECK(length(url) BETWEEN 1 AND 2048),
  approval_revision INTEGER NOT NULL CHECK(approval_revision>0),
  last_checked_at_ms INTEGER NOT NULL,
  last_success_at_ms INTEGER,
  last_content_sha256 TEXT CHECK(last_content_sha256 IS NULL OR (length(last_content_sha256)=71 AND substr(last_content_sha256,1,7)='sha256:')),
  last_version_id TEXT,
  last_status TEXT NOT NULL CHECK(last_status IN ('success','unchanged','failed','reapproval_required')),
  last_failure_reason TEXT,
  updated_at_ms INTEGER NOT NULL
);""",
    """CREATE TABLE IF NOT EXISTS collection_sync_locks(
  name TEXT PRIMARY KEY,
  owner TEXT NOT NULL,
  acquired_at_ms INTEGER NOT NULL,
  expires_at_ms INTEGER NOT NULL CHECK(expires_at_ms>acquired_at_ms)
);""",
)

DDL = """
CREATE TABLE IF NOT EXISTS schema_meta(
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  schema_version INTEGER NOT NULL CHECK(schema_version>0),
  db_generation INTEGER NOT NULL CHECK(db_generation>=0),
  created_at_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sources(
  source_id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  lifecycle TEXT NOT NULL CHECK(lifecycle IN ('active','revoked','archived')),
  auth_revision INTEGER NOT NULL DEFAULT 0 CHECK(auth_revision>=0),
  created_at_ms INTEGER NOT NULL,
  updated_at_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS source_grants(
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  principal TEXT NOT NULL,
  granted INTEGER NOT NULL CHECK(granted IN (0,1)),
  grant_revision INTEGER NOT NULL CHECK(grant_revision>0),
  changed_at_ms INTEGER NOT NULL,
  PRIMARY KEY(source_id,principal)
);
CREATE TABLE IF NOT EXISTS source_versions(
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  version_id TEXT NOT NULL,
  version_order INTEGER NOT NULL CHECK(version_order>0),
  source_ref TEXT NOT NULL,
  content_sha256 TEXT NOT NULL CHECK(length(content_sha256)=71 AND substr(content_sha256,1,7)='sha256:'),
  created_at_ms INTEGER NOT NULL,
  PRIMARY KEY(source_id,version_id),
  UNIQUE(source_id,version_order)
);
CREATE TABLE IF NOT EXISTS source_contents(
  source_id TEXT NOT NULL,
  version_id TEXT NOT NULL,
  raw_retention TEXT NOT NULL CHECK(raw_retention IN ('allowed','denied')),
  normalized_text TEXT,
  normalized_sha256 TEXT NOT NULL CHECK(length(normalized_sha256)=71 AND substr(normalized_sha256,1,7)='sha256:'),
  created_at_ms INTEGER NOT NULL,
  PRIMARY KEY(source_id,version_id),
  FOREIGN KEY(source_id,version_id) REFERENCES source_versions(source_id,version_id),
  CHECK((raw_retention='allowed' AND normalized_text IS NOT NULL)
        OR (raw_retention='denied' AND normalized_text IS NULL))
);
CREATE TABLE IF NOT EXISTS source_anchors(
  source_id TEXT NOT NULL,
  version_id TEXT NOT NULL,
  anchor TEXT NOT NULL,
  paragraph_index INTEGER NOT NULL CHECK(paragraph_index>=0),
  paragraph_sha256 TEXT NOT NULL CHECK(length(paragraph_sha256)=71 AND substr(paragraph_sha256,1,7)='sha256:'),
  PRIMARY KEY(source_id,version_id,anchor),
  UNIQUE(source_id,version_id,paragraph_index),
  FOREIGN KEY(source_id,version_id) REFERENCES source_versions(source_id,version_id)
);
CREATE TABLE IF NOT EXISTS source_ingest_meta(
  source_id TEXT NOT NULL,
  version_id TEXT NOT NULL,
  ingest_mode TEXT NOT NULL CHECK(ingest_mode IN ('ingested','metadata_only')),
  raw_retention TEXT CHECK(raw_retention IN ('allowed','denied')),
  anchors_manifest_sha256 TEXT CHECK(anchors_manifest_sha256 IS NULL OR (length(anchors_manifest_sha256)=71 AND substr(anchors_manifest_sha256,1,7)='sha256:')),
  created_at_ms INTEGER NOT NULL,
  PRIMARY KEY(source_id,version_id),
  FOREIGN KEY(source_id,version_id) REFERENCES source_versions(source_id,version_id) ON DELETE CASCADE,
  CHECK((ingest_mode='ingested' AND raw_retention IS NOT NULL AND anchors_manifest_sha256 IS NOT NULL)
        OR (ingest_mode='metadata_only' AND raw_retention IS NULL AND anchors_manifest_sha256 IS NULL))
);
CREATE TABLE IF NOT EXISTS pipeline_runs(
  run_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL,
  version_id TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('completed','completed_with_rejections','failed','dry_run','blocked','partial','success','error','ok')),
  config_sha256 TEXT CHECK(config_sha256 IS NULL OR (length(config_sha256)=71 AND substr(config_sha256,1,7)='sha256:')),
  report_json TEXT NOT NULL,
  report_sha256 TEXT NOT NULL CHECK(length(report_sha256)=71 AND substr(report_sha256,1,7)='sha256:'),
  created_at_ms INTEGER NOT NULL,
  FOREIGN KEY(source_id,version_id) REFERENCES source_versions(source_id,version_id)
);
CREATE TABLE IF NOT EXISTS candidates(
  candidate_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL,
  version_id TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  payload_sha256 TEXT NOT NULL CHECK(length(payload_sha256)=71 AND substr(payload_sha256,1,7)='sha256:'),
  created_at_ms INTEGER NOT NULL,
  FOREIGN KEY(source_id,version_id) REFERENCES source_versions(source_id,version_id)
);
CREATE TABLE IF NOT EXISTS candidate_evidence(
  candidate_id TEXT NOT NULL REFERENCES candidates(candidate_id),
  evidence_no INTEGER NOT NULL CHECK(evidence_no>=0),
  source_id TEXT NOT NULL,
  version_id TEXT NOT NULL,
  locator TEXT NOT NULL,
  evidence_sha256 TEXT NOT NULL CHECK(length(evidence_sha256)=71 AND substr(evidence_sha256,1,7)='sha256:'),
  PRIMARY KEY(candidate_id,evidence_no),
  FOREIGN KEY(source_id,version_id) REFERENCES source_versions(source_id,version_id)
);
CREATE TABLE IF NOT EXISTS material_cards(
  card_id TEXT PRIMARY KEY,
  current_revision INTEGER NOT NULL CHECK(current_revision>0),
  lifecycle TEXT NOT NULL CHECK(lifecycle IN ('active','archived')),
  created_at_ms INTEGER NOT NULL,
  updated_at_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS card_revisions(
  card_id TEXT NOT NULL REFERENCES material_cards(card_id),
  revision INTEGER NOT NULL CHECK(revision>0),
  candidate_id TEXT NOT NULL REFERENCES candidates(candidate_id),
  content_json TEXT NOT NULL,
  content_sha256 TEXT NOT NULL CHECK(length(content_sha256)=71 AND substr(content_sha256,1,7)='sha256:'),
  created_at_ms INTEGER NOT NULL,
  PRIMARY KEY(card_id,revision)
);
CREATE TABLE IF NOT EXISTS approvals(
  approval_id TEXT PRIMARY KEY,
  card_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  content_sha256 TEXT NOT NULL CHECK(length(content_sha256)=71 AND substr(content_sha256,1,7)='sha256:'),
  state TEXT NOT NULL CHECK(state IN ('approved','revoked')),
  reviewer TEXT NOT NULL,
  note TEXT NOT NULL,
  approved_at_ms INTEGER NOT NULL,
  revoked_at_ms INTEGER,
  FOREIGN KEY(card_id,revision) REFERENCES card_revisions(card_id,revision),
  CHECK((state='approved' AND revoked_at_ms IS NULL) OR (state='revoked' AND revoked_at_ms IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS one_current_approval_per_card
  ON approvals(card_id) WHERE state='approved';
CREATE TABLE IF NOT EXISTS index_meta(
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  source_db_generation INTEGER NOT NULL,
  built_at_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS search_index(
  card_id TEXT PRIMARY KEY,
  revision INTEGER NOT NULL,
  title TEXT NOT NULL,
  search_text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS migration_runs(
  migration_id TEXT PRIMARY KEY,
  source_sha256 TEXT NOT NULL,
  backup_path TEXT NOT NULL,
  report_json TEXT NOT NULL,
  created_at_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events(
  event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL UNIQUE,
  event_type TEXT NOT NULL,
  subject_type TEXT NOT NULL,
  subject_id TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  created_at_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS command_dedup(
  idempotency_key TEXT PRIMARY KEY,
  command_type TEXT NOT NULL,
  request_sha256 TEXT NOT NULL,
  result_json TEXT NOT NULL,
  committed_at_ms INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT,'append_only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT,'append_only'); END;
CREATE TRIGGER IF NOT EXISTS card_revisions_no_update BEFORE UPDATE ON card_revisions
BEGIN SELECT RAISE(ABORT,'immutable_revision'); END;
CREATE TRIGGER IF NOT EXISTS card_revisions_no_delete BEFORE DELETE ON card_revisions
BEGIN SELECT RAISE(ABORT,'immutable_revision'); END;
CREATE TRIGGER IF NOT EXISTS source_ingest_meta_no_update BEFORE UPDATE ON source_ingest_meta
BEGIN SELECT RAISE(ABORT,'immutable_ingest_meta'); END;
CREATE TRIGGER IF NOT EXISTS source_ingest_meta_no_delete BEFORE DELETE ON source_ingest_meta
BEGIN SELECT RAISE(ABORT,'immutable_ingest_meta'); END;
CREATE TRIGGER IF NOT EXISTS source_ingest_meta_no_replace BEFORE INSERT ON source_ingest_meta
WHEN EXISTS(SELECT 1 FROM source_ingest_meta WHERE source_id=NEW.source_id AND version_id=NEW.version_id)
BEGIN SELECT RAISE(ABORT,'immutable_ingest_meta'); END;
""" + "\n".join(_V5_TABLE_STATEMENTS + _V6_TABLE_STATEMENTS) + "\n"

_INDEX_DDL = """
CREATE TABLE IF NOT EXISTS index_meta(
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  source_db_generation INTEGER NOT NULL,
  built_at_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS search_index(
  card_id TEXT PRIMARY KEY,
  revision INTEGER NOT NULL,
  title TEXT NOT NULL,
  search_text TEXT NOT NULL
);
"""

_REQUIRED_TABLE_COLUMNS = {
    "schema_meta": ["singleton", "schema_version", "db_generation", "created_at_ms"],
    "sources": ["source_id", "title", "lifecycle", "auth_revision", "created_at_ms", "updated_at_ms"],
    "source_grants": ["source_id", "principal", "granted", "grant_revision", "changed_at_ms"],
    "source_versions": ["source_id", "version_id", "version_order", "source_ref", "content_sha256", "created_at_ms"],
    "source_contents": ["source_id", "version_id", "raw_retention", "normalized_text", "normalized_sha256", "created_at_ms"],
    "source_anchors": ["source_id", "version_id", "anchor", "paragraph_index", "paragraph_sha256"],
    "source_ingest_meta": ["source_id", "version_id", "ingest_mode", "raw_retention", "anchors_manifest_sha256", "created_at_ms"],
    "pipeline_runs": ["run_id", "source_id", "version_id", "status", "config_sha256", "report_json", "report_sha256", "created_at_ms"],
    "candidates": ["candidate_id", "source_id", "version_id", "payload_json", "payload_sha256", "created_at_ms"],
    "candidate_evidence": ["candidate_id", "evidence_no", "source_id", "version_id", "locator", "evidence_sha256"],
    "material_cards": ["card_id", "current_revision", "lifecycle", "created_at_ms", "updated_at_ms"],
    "card_revisions": ["card_id", "revision", "candidate_id", "content_json", "content_sha256", "created_at_ms"],
    "approvals": ["approval_id", "card_id", "revision", "content_sha256", "state", "reviewer", "note", "approved_at_ms", "revoked_at_ms"],
    "index_meta": ["singleton", "source_db_generation", "built_at_ms"],
    "search_index": ["card_id", "revision", "title", "search_text"],
    "migration_runs": ["migration_id", "source_sha256", "backup_path", "report_json", "created_at_ms"],
    "events": ["event_seq", "event_id", "event_type", "subject_type", "subject_id", "payload_json", "created_at_ms"],
    "command_dedup": ["idempotency_key", "command_type", "request_sha256", "result_json", "committed_at_ms"],
    "collection_proposals": ["proposal_id", "url", "title", "snippet", "domain", "score", "provider", "status", "created_at_ms", "updated_at_ms"],
    "collection_approvals": ["proposal_id", "source_id", "approval_revision", "collection_path", "access", "processing", "raw_retention", "rights_basis", "reviewer", "state", "failure_reason", "approved_at_ms", "updated_at_ms"],
    "collection_runs": ["run_id", "command", "proposal_id", "collection_path", "provider", "execution_mode", "upstream_version", "status", "target_status", "failure_reason", "warnings_json", "report_json", "report_sha256", "created_at_ms"],
    "provider_usage": ["provider", "period", "credits", "updated_at_ms"],
    "collection_watermarks": ["proposal_id", "source_id", "url", "approval_revision", "last_checked_at_ms", "last_success_at_ms", "last_content_sha256", "last_version_id", "last_status", "last_failure_reason", "updated_at_ms"],
    "collection_sync_locks": ["name", "owner", "acquired_at_ms", "expires_at_ms"],
}
# Schema v4 and v5 share the same protection triggers; v4 databases are
# validated against this tuple before any upgrade DDL runs.
_REQUIRED_TRIGGERS_V4 = (
    "events_no_update",
    "events_no_delete",
    "card_revisions_no_update",
    "card_revisions_no_delete",
    "source_ingest_meta_no_update",
    "source_ingest_meta_no_delete",
    "source_ingest_meta_no_replace",
)
_REQUIRED_TRIGGERS = _REQUIRED_TRIGGERS_V4
_MARKER_TRIGGERS = (
    "source_ingest_meta_no_update",
    "source_ingest_meta_no_delete",
    "source_ingest_meta_no_replace",
)


def _normalize_trigger_sql(sql: str) -> str:
    text = re.sub(r"\s+", " ", sql.strip().rstrip(";")).strip().lower()
    # Treat whitespace around punctuation/operators as equivalent so
    # reformatted-but-identical trigger definitions still validate.
    return re.sub(r"\s*([(),;=])\s*", r"\1", text)


# Expected trigger definitions (as stored in sqlite_master.sql).  Opening a
# database verifies both presence and normalized definition so a trigger
# removed or weakened while schema_version stays unchanged fails closed.
_EXPECTED_TRIGGER_SQL = {
    name: _normalize_trigger_sql(sql)
    for name, sql in {
        "events_no_update": (
            "CREATE TRIGGER events_no_update BEFORE UPDATE ON events "
            "BEGIN SELECT RAISE(ABORT,'append_only'); END"
        ),
        "events_no_delete": (
            "CREATE TRIGGER events_no_delete BEFORE DELETE ON events "
            "BEGIN SELECT RAISE(ABORT,'append_only'); END"
        ),
        "card_revisions_no_update": (
            "CREATE TRIGGER card_revisions_no_update BEFORE UPDATE ON card_revisions "
            "BEGIN SELECT RAISE(ABORT,'immutable_revision'); END"
        ),
        "card_revisions_no_delete": (
            "CREATE TRIGGER card_revisions_no_delete BEFORE DELETE ON card_revisions "
            "BEGIN SELECT RAISE(ABORT,'immutable_revision'); END"
        ),
        "source_ingest_meta_no_update": (
            "CREATE TRIGGER source_ingest_meta_no_update BEFORE UPDATE ON source_ingest_meta "
            "BEGIN SELECT RAISE(ABORT,'immutable_ingest_meta'); END"
        ),
        "source_ingest_meta_no_delete": (
            "CREATE TRIGGER source_ingest_meta_no_delete BEFORE DELETE ON source_ingest_meta "
            "BEGIN SELECT RAISE(ABORT,'immutable_ingest_meta'); END"
        ),
        "source_ingest_meta_no_replace": (
            "CREATE TRIGGER source_ingest_meta_no_replace BEFORE INSERT ON source_ingest_meta "
            "WHEN EXISTS(SELECT 1 FROM source_ingest_meta WHERE source_id=NEW.source_id "
            "AND version_id=NEW.version_id) "
            "BEGIN SELECT RAISE(ABORT,'immutable_ingest_meta'); END"
        ),
    }.items()
}


def _now() -> int:
    return time.time_ns() // 1_000_000


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raise InvalidInput() from None


# Backward-compatible alias used by the initial slice.
def _json(value: Any) -> str:
    return _canonical_json(value)


def _digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_json_tree(value: Any, depth: int = 0) -> None:
    if depth > 32:
        raise InvalidInput()
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, str):
        if len(value) > _MAX_JSON_CHARS:
            raise InvalidInput()
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise InvalidInput()
        return
    if isinstance(value, list):
        if len(value) > 10_000:
            raise InvalidInput()
        for item in value:
            _check_json_tree(item, depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > 1_000:
            raise InvalidInput()
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > 256 or key == "":
                raise InvalidInput()
            _check_json_tree(item, depth + 1)
        return
    raise InvalidInput()


def _clean_text(value: Any, *, max_len: int) -> str:
    if not isinstance(value, str):
        raise InvalidInput()
    text = value.strip()
    if not text or len(text) > max_len or "\x00" in text:
        raise InvalidInput()
    return text


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def _collection_score(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidInput()
    try:
        number = float(value)
    except (OverflowError, ValueError):
        raise InvalidInput() from None
    if not math.isfinite(number):
        raise InvalidInput()
    return number


def _clean_safe_text(value: Any, *, max_len: int) -> str:
    """Clean bounded single-record text that must not carry host paths."""
    if not isinstance(value, str):
        raise InvalidInput()
    text = value.strip()
    if not text or len(text) > max_len or "\x00" in text:
        raise InvalidInput()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        raise InvalidInput()
    if _contains_host_path(text):
        raise InvalidInput()
    return text


def _validate_collection_url(value: Any) -> str:
    if not isinstance(value, str):
        raise InvalidInput()
    url = value.strip()
    if not url or len(url) > _COLLECTION_MAX_URL or "\x00" in url:
        raise InvalidInput()
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise InvalidInput()
    if "\\" in url:
        raise InvalidInput()
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        _port = parts.port
    except ValueError:
        raise InvalidInput() from None
    if parts.scheme.lower() != "https":
        raise InvalidInput()
    if not parts.netloc or not hostname:
        raise InvalidInput()
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise InvalidInput()
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in hostname):
        raise InvalidInput()
    return url


def _clean_collection_snippet(value: Any) -> str:
    if not isinstance(value, str):
        raise InvalidInput()
    text = value.strip()
    if len(text) > _COLLECTION_MAX_SNIPPET or "\x00" in text:
        raise InvalidInput()
    return text


def _clean_collection_domain(value: Any) -> str:
    text = _clean_text(value, max_len=_COLLECTION_MAX_DOMAIN)
    if any(ch.isspace() or ch in "/\\@:" or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        raise InvalidInput()
    return text


def _validate_provider(value: Any) -> str:
    if not isinstance(value, str):
        raise InvalidInput()
    text = value.strip()
    if not _PROVIDER_RE.fullmatch(text):
        raise InvalidInput()
    return text


def _validate_period(value: Any) -> str:
    if not isinstance(value, str) or not _PERIOD_RE.fullmatch(value):
        raise InvalidInput()
    return value


def _validate_run_status(value: Any) -> str:
    if not isinstance(value, str) or not _COLLECTION_RUN_STATUS_RE.fullmatch(value):
        raise InvalidInput()
    return value


def _split_paragraphs(normalized: str) -> list[str]:
    """Split normalized text on one or more blank lines into paragraphs.

    ``normalized`` is expected to have ``\\n`` line endings and no trailing
    whitespace on any line.  Blank lines close the current paragraph; runs of
    blank lines act as one separator.  A non-empty text without any blank line
    yields a single paragraph.
    """
    paragraphs: list[str] = []
    current: list[str] = []
    for line in normalized.split("\n"):
        if line == "":
            if current:
                paragraphs.append("\n".join(current))
                current = []
        else:
            current.append(line)
    if current:
        paragraphs.append("\n".join(current))
    return paragraphs


def _normalize_source_text(text: Any) -> tuple[str, list[str]]:
    """Normalize ingested text and return (normalized_text, paragraphs).

    Normalization: ``\\r\\n``/``\\r`` -> ``\\n``; strip trailing whitespace
    from every line; drop leading/trailing blank lines.  The canonical
    normalized text is what its ``sha256`` commits to.  Paragraphs are split
    on one or more blank lines and receive stable anchors ``p0001``,
    ``p0002``, ... (1-based, matching the legacy NML convention).
    """
    if not isinstance(text, str):
        raise InvalidInput()
    if len(text) > _MAX_TEXT_CHARS or "\x00" in text:
        raise InvalidInput()
    unified = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in unified.split("\n")]
    while lines and lines[0] == "":
        lines.pop(0)
    while lines and lines[-1] == "":
        lines.pop()
    normalized = "\n".join(lines)
    if not normalized.strip():
        raise InvalidInput()
    paragraphs = _split_paragraphs(normalized)
    if not paragraphs or len(paragraphs) > _MAX_PARAGRAPHS:
        raise InvalidInput()
    return normalized, paragraphs


def _anchors_manifest_sha(sid: str, vid: str, content_sha: str, raw_retention: str,
                          anchors: list[Any]) -> str:
    """Canonical digest binding a version's ingest mode and ordered anchors.

    Committed to ``source_ingest_meta.anchors_manifest_sha256`` in the same
    transaction as ingest.  It covers source/version identity, content digest,
    retention decision and every ordered ``(anchor, paragraph_index,
    paragraph_sha256)`` triple, so even ``raw_retention='denied'`` versions
    (whose text is not stored) can detect any later anchor/sha substitution.
    """
    payload = {
        "source_id": sid,
        "version_id": vid,
        "content_sha256": content_sha,
        "raw_retention": raw_retention,
        "anchors": [
            {
                "anchor": item["anchor"],
                "paragraph_index": item["paragraph_index"],
                "paragraph_sha256": item["paragraph_sha256"],
            }
            for item in anchors
        ],
    }
    return _digest(_canonical_json(payload))


def _check_report_tree(value: Any, depth: int = 0) -> None:
    """Validate a pipeline run report: JSON-safe, bounded, no host paths."""
    if depth > 32:
        raise InvalidInput()
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, str):
        if len(value) > _MAX_JSON_CHARS or "\x00" in value:
            raise InvalidInput()
        if _contains_host_path(value):
            raise InvalidInput()
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise InvalidInput()
        return
    if isinstance(value, list):
        if len(value) > 10_000:
            raise InvalidInput()
        for item in value:
            _check_report_tree(item, depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > 1_000:
            raise InvalidInput()
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > 256 or key == "":
                raise InvalidInput()
            _check_report_tree(key, depth + 1)
            _check_report_tree(item, depth + 1)
        return
    raise InvalidInput()


def _search_text(content: dict[str, Any]) -> str:
    parts: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    parts.append(item)

    add(content.get("type"))
    add(content.get("title"))
    add(content.get("mechanism"))
    add(content.get("tags"))
    add(content.get("conditions"))
    add(content.get("use_cases"))
    add(content.get("limits"))
    add(content.get("uncertainties"))
    add(content.get("original_example"))
    for item in content.get("evidence", []):
        if isinstance(item, dict):
            add(item.get("locator"))
            add(item.get("anchor"))
            add(item.get("anchors"))
            add(item.get("quote"))
    return "\n".join(parts)


class SourceRepository:
    """Single write gate; every mutation is one BEGIN IMMEDIATE transaction."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        initialize: bool = True,
        _allow_legacy_source_preflight: bool = False,
    ):
        self.path = Path(db_path)
        self._tx_depth = 0
        self._savepoint_seq = 0
        if not initialize and not self.path.is_file():
            raise NotFound()
        if initialize:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        pre_exists = self.path.exists()
        pre_size = 0
        try:
            if pre_exists and self.path.is_file():
                pre_size = self.path.stat().st_size
        except OSError:
            raise StorageFailure() from None
        target = str(self.path) if initialize else self.path.resolve().as_uri() + "?mode=ro"
        try:
            self.db = sqlite3.connect(target, timeout=10.0, isolation_level=None, uri=not initialize)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA busy_timeout=10000")
        except sqlite3.Error:
            raise StorageFailure() from None
        try:
            has_meta = self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_meta'"
            ).fetchone() is not None
            if has_meta:
                row = self.db.execute(
                    "SELECT schema_version FROM schema_meta WHERE singleton=1"
                ).fetchone()
                if row is None:
                    raise SchemaMismatch()
                if row[0] == SCHEMA_VERSION:
                    # Fail closed on missing/weakened protection triggers even
                    # when schema_version matches (they guard immutability).
                    self._validate_required_triggers()
                    if initialize:
                        self.db.execute("PRAGMA journal_mode=WAL")
                        self.db.execute("PRAGMA synchronous=FULL")
                elif (
                    row[0] in (_UPGRADABLE_SCHEMA_VERSION, 5)
                    and not initialize
                    and _allow_legacy_source_preflight
                ):
                    # The source-ingest CLI needs a read-only rights check
                    # before it opens local input. Keep this opt-in path
                    # narrow: validate only the exact legacy source/grant
                    # contract and immutable-write protection triggers.
                    self._validate_legacy_source_preflight_schema()
                    self._validate_required_triggers(_REQUIRED_TRIGGERS_V4)
                elif row[0] in (_UPGRADABLE_SCHEMA_VERSION, 5) and initialize:
                    # v4 -> v5: validate the v4 protection triggers first,
                    # then create the collection tables and bump the version
                    # in one atomic transaction.  Read-only opens of v4 (or
                    # any unknown version) stay SchemaMismatch.
                    self._validate_required_triggers(_REQUIRED_TRIGGERS_V4)
                    self._upgrade_v4_to_v5()
                    self.db.execute("PRAGMA journal_mode=WAL")
                    self.db.execute("PRAGMA synchronous=FULL")
                else:
                    raise SchemaMismatch()
            else:
                if not initialize:
                    raise SchemaMismatch()
                # Only a truly new/empty database may be initialized.  An
                # existing non-empty file (or one containing any non-internal
                # schema object) without schema_meta is corrupt/unknown and
                # must fail closed without writing anything.
                non_empty = pre_exists and pre_size > 0
                if not non_empty:
                    existing_object = self.db.execute(
                        "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1"
                    ).fetchone()
                    if existing_object is not None:
                        non_empty = True
                if non_empty:
                    raise SchemaMismatch()
                self.db.execute("PRAGMA journal_mode=WAL")
                self.db.execute("PRAGMA synchronous=FULL")
                self.db.executescript(DDL)
                self.db.execute(
                    "INSERT OR IGNORE INTO schema_meta(singleton,schema_version,db_generation,created_at_ms) VALUES(1,?,?,?)",
                    (SCHEMA_VERSION, 0, _now()),
                )
                row = self.db.execute(
                    "SELECT schema_version FROM schema_meta WHERE singleton=1"
                ).fetchone()
                if row is None or row[0] != SCHEMA_VERSION:
                    raise SchemaMismatch()
                # Verify our own freshly created trigger definitions too.
                self._validate_required_triggers()
        except NMLError:
            try:
                self.db.close()
            except sqlite3.Error:
                pass
            raise
        except sqlite3.Error:
            try:
                self.db.close()
            except sqlite3.Error:
                pass
            raise StorageFailure() from None

    def __enter__(self) -> "SourceRepository":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        try:
            self.db.close()
        except sqlite3.Error:
            raise StorageFailure() from None

    def _rollback_quietly(self) -> None:
        try:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def _validate_collection_schema_unlocked(self) -> None:
        """Verify the v6 collection tables exist with their exact columns."""
        try:
            tables = {
                row[0] for row in self.db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        except sqlite3.Error:
            raise SchemaMismatch() from None
        for table in ("collection_proposals", "collection_approvals",
                      "collection_runs", "provider_usage", "collection_watermarks",
                      "collection_sync_locks"):
            if table not in tables:
                raise SchemaMismatch()
            try:
                actual_cols = [
                    r[1] for r in self.db.execute(f"PRAGMA table_info({table})").fetchall()
                ]
            except sqlite3.Error:
                raise SchemaMismatch() from None
            if actual_cols != _REQUIRED_TABLE_COLUMNS[table]:
                raise SchemaMismatch()

    def _validate_legacy_source_preflight_schema(self) -> None:
        """Validate only exact core columns needed for legacy source checks."""
        for table in ("schema_meta", "sources", "source_grants"):
            expected = _REQUIRED_TABLE_COLUMNS[table]
            try:
                actual = [
                    row[1] for row in self.db.execute(f"PRAGMA table_info({table})").fetchall()
                ]
            except sqlite3.Error:
                raise SchemaMismatch() from None
            if actual != expected:
                raise SchemaMismatch()

    def _upgrade_v4_to_v5(self) -> None:
        """Atomically upgrade an initialized v4/v5 database to schema v6.

        Runs in one BEGIN IMMEDIATE transaction; any failure rolls back all
        v5 DDL and the version bump so no partially upgraded state is left.
        """
        try:
            self.db.execute("BEGIN IMMEDIATE")
        except sqlite3.Error:
            raise StorageFailure() from None
        try:
            row = self.db.execute(
                "SELECT schema_version FROM schema_meta WHERE singleton=1"
            ).fetchone()
            if row is None:
                raise SchemaMismatch()
            if row[0] == SCHEMA_VERSION:
                # Another opener upgraded concurrently between the initial
                # check and taking the write lock; verify and finish.
                self._validate_collection_schema_unlocked()
                self._validate_required_triggers()
                self.db.execute("COMMIT")
                return
            old_version = row[0]
            if old_version not in (_UPGRADABLE_SCHEMA_VERSION, 5):
                raise SchemaMismatch()
            # A view/index/trigger squatting on a v5 table name would make the
            # upgrade DDL fail mid-way; fail closed as a schema mismatch and
            # let the rollback discard anything already done.
            conflict = self.db.execute(
                "SELECT name FROM sqlite_master WHERE type!='table' AND name IN "
                "('collection_proposals','collection_approvals','collection_runs','provider_usage',"
                "'collection_watermarks','collection_sync_locks') "
                "LIMIT 1"
            ).fetchone()
            if conflict is not None:
                raise SchemaMismatch()
            if old_version == _UPGRADABLE_SCHEMA_VERSION:
                for statement in _V5_TABLE_STATEMENTS:
                    self.db.execute(statement)
            for statement in _V6_TABLE_STATEMENTS:
                self.db.execute(statement)
            cursor = self.db.execute(
                "UPDATE schema_meta SET schema_version=? "
                "WHERE singleton=1 AND schema_version=?",
                (SCHEMA_VERSION, old_version),
            )
            if cursor.rowcount != 1:
                raise SchemaMismatch()
            self._validate_collection_schema_unlocked()
            self._validate_required_triggers()
            self.db.execute("COMMIT")
        except SchemaMismatch:
            self._rollback_quietly()
            raise
        except sqlite3.Error:
            self._rollback_quietly()
            raise StorageFailure() from None
        except BaseException:
            self._rollback_quietly()
            raise

    def _validate_required_triggers(self, names: tuple[str, ...] | None = None) -> None:
        """Verify required triggers exist with their expected definitions.

        Presence plus normalized CREATE TRIGGER SQL (table, event, WHEN clause
        and RAISE body) are checked.  Missing or altered definitions raise
        ``SchemaMismatch``; doctor stays read-only and reports instead.
        """
        wanted = _REQUIRED_TRIGGERS if names is None else names
        try:
            rows = self.db.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='trigger'"
            ).fetchall()
        except sqlite3.Error:
            raise SchemaMismatch() from None
        found = {
            row["name"].lower(): row["sql"]
            for row in rows
            if isinstance(row["name"], str)
        }
        for name in wanted:
            key = name.lower()
            sql = found.get(key)
            expected = _EXPECTED_TRIGGER_SQL.get(key)
            if not isinstance(sql, str) or expected is None:
                raise SchemaMismatch()
            if _normalize_trigger_sql(sql) != expected:
                raise SchemaMismatch()

    # ------------------------------------------------------------------ helpers
    def _id(self, value: Any) -> str:
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise InvalidInput()
        return value

    @contextmanager
    def transaction(self):
        """Single BEGIN IMMEDIATE batch transaction.

        Repository write methods called inside participate in this
        transaction (without committing individually); the whole batch
        commits once on normal exit and rolls back entirely on exceptions.
        Nested uses are supported via savepoints.
        """
        if self._tx_depth > 0:
            self._savepoint_seq += 1
            name = f"nml_tx_sp_{self._savepoint_seq}"
            try:
                self.db.execute(f"SAVEPOINT {name}")
            except sqlite3.Error:
                raise StorageFailure() from None
            self._tx_depth += 1
            try:
                yield self
            except BaseException:
                self._tx_depth -= 1
                try:
                    if self.db.in_transaction:
                        self.db.execute(f"ROLLBACK TO SAVEPOINT {name}")
                        self.db.execute(f"RELEASE SAVEPOINT {name}")
                except sqlite3.Error:
                    pass
                raise
            else:
                self._tx_depth -= 1
                try:
                    self.db.execute(f"RELEASE SAVEPOINT {name}")
                except sqlite3.Error:
                    raise StorageFailure() from None
            return
        if self.db.in_transaction:
            raise StorageFailure()
        try:
            self.db.execute("BEGIN IMMEDIATE")
        except sqlite3.Error:
            raise StorageFailure() from None
        self._tx_depth = 1
        try:
            yield self
        except BaseException:
            self._tx_depth = 0
            if self.db.in_transaction:
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        else:
            self._tx_depth = 0
            try:
                if self.db.in_transaction:
                    self.db.execute("COMMIT")
            except sqlite3.Error:
                if self.db.in_transaction:
                    try:
                        self.db.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise StorageFailure() from None

    @contextmanager
    def _snapshot(self, *, validate_triggers: bool = True):
        if validate_triggers:
            # Re-check marker protection triggers on every read snapshot so a
            # trigger dropped on the current connection cannot unlock reads.
            self._validate_required_triggers(_MARKER_TRIGGERS)
        if self.db.in_transaction:
            yield
            return
        try:
            self.db.execute("BEGIN")
        except sqlite3.Error:
            raise StorageFailure() from None
        try:
            yield
        except Exception:
            if self.db.in_transaction:
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        else:
            if self.db.in_transaction:
                try:
                    self.db.execute("COMMIT")
                except sqlite3.Error:
                    try:
                        self.db.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise StorageFailure() from None

    def _execute(self, command: str, data: dict[str, Any], key: str, actor: str, fn, *,
                 subject_type: str = "source", subject_id: str | None = None):
        key = self._id(key)
        actor = self._id(actor)
        # Re-check marker protection triggers before every write transaction.
        self._validate_required_triggers(_MARKER_TRIGGERS)
        req = _digest(_canonical_json({"actor": actor, "data": data}))
        managed = self._tx_depth > 0
        savepoint: str | None = None
        if managed:
            self._savepoint_seq += 1
            savepoint = f"nml_cmd_sp_{self._savepoint_seq}"
            try:
                self.db.execute(f"SAVEPOINT {savepoint}")
            except sqlite3.Error:
                raise StorageFailure() from None
        else:
            try:
                if self.db.in_transaction:
                    raise StorageFailure()
                self.db.execute("BEGIN IMMEDIATE")
            except sqlite3.Error:
                raise StorageFailure() from None
        try:
            prior = self.db.execute(
                "SELECT command_type,request_sha256,result_json FROM command_dedup WHERE idempotency_key=?",
                (key,),
            ).fetchone()
            if prior:
                if prior[0] != command or prior[1] != req:
                    raise Conflict()
                result = json.loads(prior[2])
                if managed:
                    self.db.execute(f"RELEASE SAVEPOINT {savepoint}")
                else:
                    self.db.execute("COMMIT")
                return result
            result = fn()
            result_json = _canonical_json(result)
            now = _now()
            if subject_id is None:
                subject_id = data.get("source_id") or data.get("card_id") or data.get("candidate_id") or ""
            self.db.execute(
                "INSERT INTO events(event_id,event_type,subject_type,subject_id,payload_json,created_at_ms) VALUES(?,?,?,?,?,?)",
                (str(uuid.uuid4()), command, subject_type, str(subject_id),
                 _canonical_json({"actor": actor, "result": result}), now),
            )
            self.db.execute(
                "INSERT INTO command_dedup(idempotency_key,command_type,request_sha256,result_json,committed_at_ms) VALUES(?,?,?,?,?)",
                (key, command, req, result_json, now),
            )
            self.db.execute("UPDATE schema_meta SET db_generation=db_generation+1 WHERE singleton=1")
            if managed:
                self.db.execute(f"RELEASE SAVEPOINT {savepoint}")
            else:
                self.db.execute("COMMIT")
            return result
        except Exception:
            if managed:
                try:
                    if self.db.in_transaction:
                        self.db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                        self.db.execute(f"RELEASE SAVEPOINT {savepoint}")
                except sqlite3.Error:
                    pass
            else:
                if self.db.in_transaction:
                    try:
                        self.db.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
            raise

    def _write(self, command: str, data: dict[str, Any], idempotency_key: str, actor: str, fn, *,
               subject_type: str = "source", subject_id: str | None = None):
        try:
            return self._execute(command, data, idempotency_key, actor, fn,
                                 subject_type=subject_type, subject_id=subject_id)
        except NMLError:
            raise
        except sqlite3.IntegrityError:
            raise Conflict() from None
        except sqlite3.OperationalError as exc:
            text = str(exc).lower()
            if "no such table" in text or "no such column" in text:
                raise SchemaMismatch() from None
            raise StorageFailure() from None
        except sqlite3.Error:
            raise StorageFailure() from None

    def _normalize_list_field(self, value: Any, *, max_items: int = 200, max_len: int = 4000,
                              dedupe: bool = False) -> list[str]:
        if not isinstance(value, list):
            raise InvalidInput()
        if len(value) > max_items:
            raise InvalidInput()
        out: list[str] = []
        seen: set[str] = set()
        for item in value:
            if not isinstance(item, str):
                raise InvalidInput()
            text = item.strip()
            if not text or len(text) > max_len or "\x00" in text:
                raise InvalidInput()
            if dedupe:
                marker = text.casefold()
                if marker in seen:
                    continue
                seen.add(marker)
            out.append(text)
        return out

    def _validate_evidence_item_syntax(self, item: Any) -> tuple[str, str]:
        if not isinstance(item, dict):
            raise InvalidInput()
        _check_json_tree(item)
        sid = self._id(item.get("source_id"))
        vid = self._id(item.get("version_id"))
        for key in ("anchor", "locator", "quote"):
            if key in item and item[key] is not None:
                _clean_text(item[key], max_len=2048)
        if "anchors" in item and item["anchors"] is not None:
            anchors = item["anchors"]
            if not isinstance(anchors, list) or len(anchors) > 64:
                raise InvalidInput()
            for anchor in anchors:
                _clean_text(anchor, max_len=2048)
        for key in ("content_sha256", "sha256", "version_sha256"):
            if key in item and item[key] is not None:
                if not isinstance(item[key], str) or not _SHA.fullmatch(item[key]):
                    raise InvalidInput()
        return sid, vid

    def _evidence_version_row(self, sid: str, vid: str):
        return self.db.execute(
            "SELECT v.source_id,v.version_id,v.content_sha256,v.version_order,"
            "(SELECT MAX(latest.version_order) FROM source_versions latest "
            " WHERE latest.source_id=v.source_id) AS latest_version_order,s.lifecycle "
            "FROM source_versions v JOIN sources s ON s.source_id=v.source_id "
            "WHERE v.source_id=? AND v.version_id=?",
            (sid, vid),
        ).fetchone()

    def _active_card_ids_for_source(
        self, source_id: str, *, older_than_version_order: int | None = None
    ) -> list[str]:
        """List active current cards linked to a source through normalized refs.

        Candidate source/version and candidate_evidence are the authoritative
        source relationships. This includes pending and approved cards while
        excluding archived cards and unrelated sources.
        """
        sid = self._id(source_id)
        base = (
            "SELECT DISTINCT c.card_id "
            "FROM material_cards c "
            "JOIN card_revisions r ON r.card_id=c.card_id AND r.revision=c.current_revision "
            "JOIN candidates cand ON cand.candidate_id=r.candidate_id "
            "WHERE c.lifecycle='active' AND ("
        )
        if older_than_version_order is None:
            rows = self.db.execute(
                base
                + "cand.source_id=? OR EXISTS ("
                "SELECT 1 FROM candidate_evidence ce "
                "WHERE ce.candidate_id=cand.candidate_id AND ce.source_id=?)) "
                "ORDER BY c.card_id",
                (sid, sid),
            ).fetchall()
        else:
            if not _is_int(older_than_version_order) or older_than_version_order < 1:
                raise InvalidInput()
            rows = self.db.execute(
                base
                + "(cand.source_id=? AND EXISTS ("
                "SELECT 1 FROM source_versions cv "
                "WHERE cv.source_id=cand.source_id AND cv.version_id=cand.version_id "
                "AND cv.version_order<?)) OR EXISTS ("
                "SELECT 1 FROM candidate_evidence ce "
                "JOIN source_versions ev ON ev.source_id=ce.source_id AND ev.version_id=ce.version_id "
                "WHERE ce.candidate_id=cand.candidate_id AND ce.source_id=? AND ev.version_order<?)) "
                "ORDER BY c.card_id",
                (sid, older_than_version_order, sid, older_than_version_order),
            ).fetchall()
        return [row["card_id"] for row in rows]

    def _ingested_version_state(self, sid: str, vid: str, version_sha: Any) -> dict[str, Any] | None:
        """Verify an ingested source version end to end (fail-closed).

        Every v4 source version carries an immutable marker row in
        ``source_ingest_meta`` written in the same transaction as the version:
        ``metadata_only`` for ``version(...)`` and ``ingested`` for
        ``ingest_text(...)``.  A missing/unknown marker is corruption and
        never treated as metadata-only.

        Returns ``None`` only for ``metadata_only`` versions (which must have
        no ``source_contents``/``source_anchors`` rows).  Any ``ingested``
        version must satisfy all of:

        - both ``source_contents`` and ``source_anchors`` exist and are non-empty;
        - marker retention/manifest match the content row and anchor rows;
        - ``source_contents.normalized_sha256 == source_versions.content_sha256``;
        - anchors are contiguous ``p0001..pNNNN`` with ``paragraph_index`` 0..n-1;
        - the ordered anchors/content digest equals the manifest digest
          committed at ingest (this also protects ``raw_retention='denied'``
          versions whose text is not stored);
        - ``raw_retention='denied'`` stores no text (only digests/anchors);
        - ``raw_retention='allowed'`` stores canonical normalized text whose
          digest equals ``content_sha256`` and whose paragraphs match every
          anchor's ``paragraph_index``/``anchor``/``paragraph_sha256``.

        Missing or inconsistent marker/content/anchor metadata raises
        ``InvariantViolation`` so queries, approvals, candidate/card writes,
        listings and anchor reads all fail closed on tampering.
        """
        marker = self.db.execute(
            "SELECT ingest_mode,raw_retention,anchors_manifest_sha256,created_at_ms "
            "FROM source_ingest_meta WHERE source_id=? AND version_id=?",
            (sid, vid),
        ).fetchone()
        content_row = self.db.execute(
            "SELECT raw_retention,normalized_text,normalized_sha256 FROM source_contents "
            "WHERE source_id=? AND version_id=?",
            (sid, vid),
        ).fetchone()
        anchor_rows = self.db.execute(
            "SELECT anchor,paragraph_index,paragraph_sha256 FROM source_anchors "
            "WHERE source_id=? AND version_id=? ORDER BY paragraph_index",
            (sid, vid),
        ).fetchall()
        if marker is None:
            raise InvariantViolation()
        mode = marker["ingest_mode"]
        if mode == "metadata_only":
            if (marker["raw_retention"] is not None
                    or marker["anchors_manifest_sha256"] is not None
                    or content_row is not None
                    or anchor_rows):
                raise InvariantViolation()
            return None
        if mode != "ingested":
            raise InvariantViolation()
        if content_row is None or not anchor_rows:
            raise InvariantViolation()
        if not isinstance(version_sha, str) or not _SHA.fullmatch(version_sha):
            raise InvariantViolation()
        raw_retention = marker["raw_retention"]
        if raw_retention not in _RAW_RETENTIONS:
            raise InvariantViolation()
        manifest = marker["anchors_manifest_sha256"]
        if not isinstance(manifest, str) or not _SHA.fullmatch(manifest):
            raise InvariantViolation()
        if content_row["raw_retention"] != raw_retention:
            raise InvariantViolation()
        if content_row["normalized_sha256"] != version_sha:
            raise InvariantViolation()
        for idx, row in enumerate(anchor_rows):
            sha_value = row["paragraph_sha256"]
            if (row["anchor"] != f"p{idx + 1:04d}"
                    or row["paragraph_index"] != idx
                    or not isinstance(sha_value, str)
                    or not _SHA.fullmatch(sha_value)):
                raise InvariantViolation()
        anchor_dicts = [dict(row) for row in anchor_rows]
        if _anchors_manifest_sha(sid, vid, version_sha, raw_retention, anchor_dicts) != manifest:
            raise InvariantViolation()
        if raw_retention == "denied":
            if content_row["normalized_text"] is not None:
                raise InvariantViolation()
            return {
                "raw_retention": "denied",
                "anchors": anchor_dicts,
                "paragraphs": None,
            }
        stored_text = content_row["normalized_text"]
        if not isinstance(stored_text, str):
            raise InvariantViolation()
        if _digest(stored_text) != version_sha:
            raise InvariantViolation()
        try:
            normalized, paragraphs = _normalize_source_text(stored_text)
        except NMLError:
            raise InvariantViolation() from None
        if normalized != stored_text or len(anchor_rows) != len(paragraphs):
            raise InvariantViolation()
        for row, paragraph in zip(anchor_rows, paragraphs):
            if row["paragraph_sha256"] != _digest(paragraph):
                raise InvariantViolation()
        return {
            "raw_retention": "allowed",
            "anchors": [dict(row) for row in anchor_rows],
            "paragraphs": paragraphs,
        }

    def _verify_version_integrity(self, sid: str, vid: str, version_sha: Any = None) -> None:
        """Fail-closed integrity check for one source version's ingested data."""
        if version_sha is None:
            row = self.db.execute(
                "SELECT content_sha256 FROM source_versions WHERE source_id=? AND version_id=?",
                (sid, vid),
            ).fetchone()
            if row is None:
                raise InvariantViolation()
            version_sha = row["content_sha256"]
        self._ingested_version_state(sid, vid, version_sha)

    def _register_anchors_for(self, sid: str, vid: str) -> set[str] | None:
        """Return the registered anchors for an exact source/version.

        ``None`` means the version is metadata-only (registered through
        ``version(...)`` with no ingested text); such versions keep the
        legacy free-form locator behaviour so existing callers stay valid.
        Ingested versions are fully re-verified first, so tampered or deleted
        content/anchors raise ``InvariantViolation`` instead of silently
        degrading to metadata-only behaviour.
        """
        row = self.db.execute(
            "SELECT content_sha256 FROM source_versions WHERE source_id=? AND version_id=?",
            (sid, vid),
        ).fetchone()
        if row is None:
            raise InvariantViolation()
        state = self._ingested_version_state(sid, vid, row["content_sha256"])
        if state is None:
            return None
        return {item["anchor"] for item in state["anchors"]}

    def _validate_evidence_item_anchors(self, item: dict[str, Any], sid: str, vid: str) -> None:
        """When a version has registered anchors, every referenced anchor must exist.

        References are taken from ``anchor``, every item of ``anchors`` and
        ``locator``.  If none of those is supplied the evidence has no anchor
        and is rejected for an anchored version.  Unknown anchors raise
        ``InvalidInput`` (typed, no content echoed).
        """
        known = self._register_anchors_for(sid, vid)
        if known is None:
            return
        refs: list[str] = []
        anchor = item.get("anchor")
        if anchor is not None:
            refs.append(_clean_text(anchor, max_len=2048))
        anchors = item.get("anchors")
        if anchors is not None:
            for value in anchors:
                refs.append(_clean_text(value, max_len=2048))
        locator = item.get("locator")
        if locator is not None:
            refs.append(_clean_text(locator, max_len=2048))
        if not refs:
            raise InvalidInput()
        for ref in refs:
            if ref not in known:
                raise InvalidInput()

    def _normalize_content(self, content: Any) -> tuple[dict[str, Any], str]:
        if not isinstance(content, dict):
            raise InvalidInput()
        _check_json_tree(content)
        ctype = content.get("type")
        if not isinstance(ctype, str) or ctype not in _ALLOWED_TYPES_SET:
            raise InvalidInput()
        title = _clean_text(content.get("title"), max_len=512)
        mechanism = _clean_text(content.get("mechanism"), max_len=20_000)
        out = dict(content)
        out["type"] = ctype
        out["title"] = title
        out["mechanism"] = mechanism
        for field in ("tags", "conditions", "use_cases", "limits", "uncertainties"):
            if field in content:
                if content[field] is None:
                    raise InvalidInput()
                out[field] = self._normalize_list_field(content[field], dedupe=(field == "tags"))
            else:
                out[field] = []
        if "original_example" in out:
            if out["original_example"] is not None:
                out["original_example"] = _clean_text(out["original_example"], max_len=20_000)
        evidence = content.get("evidence")
        if not isinstance(evidence, list) or not evidence or len(evidence) > 64:
            raise InvalidInput()
        norm_evidence: list[dict[str, Any]] = []
        for item in evidence:
            sid, vid = self._validate_evidence_item_syntax(item)
            row = self._evidence_version_row(sid, vid)
            if row is None:
                raise NotFound()
            for key in ("content_sha256", "sha256", "version_sha256"):
                if key in item and item[key] is not None and item[key] != row["content_sha256"]:
                    raise InvalidInput()
            self._validate_evidence_item_anchors(item, sid, vid)
            copied = dict(item)
            copied["source_id"] = sid
            copied["version_id"] = vid
            norm_evidence.append(copied)
        out["evidence"] = norm_evidence
        text = _canonical_json(out)
        if len(text) > _MAX_JSON_CHARS:
            raise InvalidInput()
        return out, _digest(text)

    def _stored_content(self, content_json: Any, expected_sha: Any) -> tuple[dict[str, Any], str]:
        if not isinstance(content_json, str) or not isinstance(expected_sha, str):
            raise InvariantViolation()
        try:
            parsed = json.loads(content_json)
        except (ValueError, TypeError):
            raise InvariantViolation() from None
        if not isinstance(parsed, dict):
            raise InvariantViolation()
        try:
            normalized, sha = self._normalize_content(parsed)
        except NMLError:
            raise InvariantViolation() from None
        if sha != expected_sha or _canonical_json(normalized) != content_json:
            raise InvariantViolation()
        return normalized, sha

    def _validate_candidate_payload(self, payload: Any) -> tuple[str, str, list[dict[str, Any]]]:
        if not isinstance(payload, dict):
            raise InvalidInput()
        _check_json_tree(payload)
        evidence_items: list[dict[str, Any]] = []
        if "evidence" in payload:
            evidence = payload["evidence"]
            if not isinstance(evidence, list) or not evidence or len(evidence) > 64:
                raise InvalidInput()
            for item in evidence:
                sid, vid = self._validate_evidence_item_syntax(item)
                row = self._evidence_version_row(sid, vid)
                if row is None:
                    raise NotFound()
                for key in ("content_sha256", "sha256", "version_sha256"):
                    if key in item and item[key] is not None and item[key] != row["content_sha256"]:
                        raise InvalidInput()
                self._validate_evidence_item_anchors(item, sid, vid)
                copied = dict(item)
                copied["source_id"] = sid
                copied["version_id"] = vid
                copied["_version_sha"] = row["content_sha256"]
                evidence_items.append(copied)
        text = _canonical_json(payload)
        if len(text) > _MAX_JSON_CHARS:
            raise InvalidInput()
        return text, _digest(text), evidence_items

    def _check_source_authority(self, source_id: str, actor: str) -> None:
        source = self.db.execute(
            "SELECT lifecycle FROM sources WHERE source_id=?", (source_id,)
        ).fetchone()
        if source is None:
            raise InvariantViolation()
        if source["lifecycle"] != "active":
            raise Conflict()
        grant = self.db.execute(
            "SELECT granted FROM source_grants WHERE source_id=? AND principal=?",
            (source_id, actor),
        ).fetchone()
        if grant is None or grant["granted"] != 1:
            raise Unauthorized()

    def _check_content_authority(self, content: dict[str, Any], actor: str) -> None:
        seen: set[tuple[str, str]] = set()
        for item in content.get("evidence", []):
            sid = item["source_id"]
            vid = item["version_id"]
            key = (sid, vid)
            if key in seen:
                continue
            seen.add(key)
            row = self._evidence_version_row(sid, vid)
            if row is None:
                raise InvariantViolation()
            self._ingested_version_state(sid, vid, row["content_sha256"])
            if row["lifecycle"] != "active":
                raise Conflict()
            grant = self.db.execute(
                "SELECT granted FROM source_grants WHERE source_id=? AND principal=?",
                (sid, actor),
            ).fetchone()
            if grant is None or grant["granted"] != 1:
                raise Unauthorized()

    def _candidate_row(self, candidate_id: str):
        return self.db.execute(
            "SELECT candidate_id,source_id,version_id,payload_json,payload_sha256,created_at_ms "
            "FROM candidates WHERE candidate_id=?",
            (candidate_id,),
        ).fetchone()

    def _candidate_integrity_problem(self, row) -> str | None:
        """Verify candidate payload digest and candidate evidence chain."""
        if row is None:
            return "candidate_invalid"
        try:
            payload = json.loads(row["payload_json"])
        except (ValueError, TypeError):
            return "candidate_invalid"
        if not isinstance(payload, dict):
            return "candidate_invalid"
        try:
            canonical = _canonical_json(payload)
        except NMLError:
            return "candidate_invalid"
        if _digest(canonical) != row["payload_sha256"]:
            return "candidate_invalid"
        version = self.db.execute(
            "SELECT content_sha256 FROM source_versions WHERE source_id=? AND version_id=?",
            (row["source_id"], row["version_id"]),
        ).fetchone()
        if version is None:
            return "candidate_invalid"
        if not isinstance(version["content_sha256"], str) or not _SHA.fullmatch(version["content_sha256"]):
            return "candidate_invalid"
        try:
            self._ingested_version_state(row["source_id"], row["version_id"], version["content_sha256"])
        except InvariantViolation:
            return "evidence_invalid"
        ev_rows = self.db.execute(
            "SELECT evidence_no,source_id,version_id,evidence_sha256 "
            "FROM candidate_evidence WHERE candidate_id=? ORDER BY evidence_no",
            (row["candidate_id"],),
        ).fetchall()
        if not ev_rows:
            return "evidence_invalid"
        numbers = [ev["evidence_no"] for ev in ev_rows]
        if numbers != list(range(len(ev_rows))):
            return "evidence_invalid"
        for ev in ev_rows:
            evidence_sha = ev["evidence_sha256"]
            if not isinstance(evidence_sha, str) or not _SHA.fullmatch(evidence_sha):
                return "evidence_invalid"
            ev_version = self.db.execute(
                "SELECT content_sha256 FROM source_versions WHERE source_id=? AND version_id=?",
                (ev["source_id"], ev["version_id"]),
            ).fetchone()
            if ev_version is None:
                return "evidence_invalid"
            version_sha = ev_version["content_sha256"]
            if not isinstance(version_sha, str) or not _SHA.fullmatch(version_sha):
                return "evidence_invalid"
            if evidence_sha != version_sha:
                return "evidence_invalid"
            try:
                self._ingested_version_state(ev["source_id"], ev["version_id"], version_sha)
            except InvariantViolation:
                return "evidence_invalid"
        return None

    def _verify_candidate_integrity(self, row) -> None:
        if self._candidate_integrity_problem(row) is not None:
            raise InvariantViolation()

    def _candidate_dict(self, row) -> dict[str, Any]:
        problem = self._candidate_integrity_problem(row)
        if problem is not None:
            raise InvariantViolation()
        try:
            payload = json.loads(row["payload_json"])
        except (ValueError, TypeError):
            raise InvariantViolation() from None
        ev_rows = self.db.execute(
            "SELECT evidence_no,source_id,version_id,locator,evidence_sha256 "
            "FROM candidate_evidence WHERE candidate_id=? ORDER BY evidence_no",
            (row["candidate_id"],),
        ).fetchall()
        return {
            "candidate_id": row["candidate_id"],
            "source_id": row["source_id"],
            "version_id": row["version_id"],
            "payload": payload,
            "payload_sha256": row["payload_sha256"],
            "created_at_ms": row["created_at_ms"],
            "evidence": [dict(ev) for ev in ev_rows],
        }

    def _card_authority_reason(self, card_row, candidate_row, content: dict[str, Any], actor: str) -> str | None:
        """Return safe blocking reason or None.  Structural missing refs raise."""
        if card_row["lifecycle"] != "active":
            return "card_inactive"
        source = self.db.execute(
            "SELECT lifecycle FROM sources WHERE source_id=?", (candidate_row["source_id"],)
        ).fetchone()
        if source is None:
            raise InvariantViolation()
        version = self.db.execute(
            "SELECT version_order,(SELECT MAX(latest.version_order) "
            "FROM source_versions latest WHERE latest.source_id=source_versions.source_id) "
            "AS latest_version_order FROM source_versions "
            "WHERE source_id=? AND version_id=?",
            (candidate_row["source_id"], candidate_row["version_id"]),
        ).fetchone()
        if version is None:
            raise InvariantViolation()
        version_stale = version["version_order"] < version["latest_version_order"]
        reason: str | None = None
        if source["lifecycle"] != "active":
            reason = "source_inactive"
        grant = self.db.execute(
            "SELECT granted FROM source_grants WHERE source_id=? AND principal=?",
            (candidate_row["source_id"], actor),
        ).fetchone()
        if grant is None or grant["granted"] != 1:
            return "authorization_invalid"
        candidate_evidence = self.db.execute(
            "SELECT source_id,version_id FROM candidate_evidence "
            "WHERE candidate_id=? ORDER BY evidence_no",
            (candidate_row["candidate_id"],),
        ).fetchall()
        for item in candidate_evidence:
            row = self._evidence_version_row(item["source_id"], item["version_id"])
            if row is None:
                raise InvariantViolation()
            self._ingested_version_state(
                item["source_id"], item["version_id"], row["content_sha256"]
            )
            if row["version_order"] < row["latest_version_order"]:
                version_stale = True
            if row["lifecycle"] != "active":
                reason = reason or "source_inactive"
            evidence_grant = self.db.execute(
                "SELECT granted FROM source_grants WHERE source_id=? AND principal=?",
                (item["source_id"], actor),
            ).fetchone()
            if evidence_grant is None or evidence_grant["granted"] != 1:
                return "authorization_invalid"
        seen: set[tuple[str, str]] = set()
        for item in content.get("evidence", []):
            sid = item["source_id"]
            vid = item["version_id"]
            key = (sid, vid)
            if key in seen:
                continue
            seen.add(key)
            row = self._evidence_version_row(sid, vid)
            if row is None:
                raise InvariantViolation()
            self._ingested_version_state(sid, vid, row["content_sha256"])
            if row["version_order"] < row["latest_version_order"]:
                version_stale = True
            if row["lifecycle"] != "active":
                reason = reason or "source_inactive"
            ev_grant = self.db.execute(
                "SELECT granted FROM source_grants WHERE source_id=? AND principal=?",
                (sid, actor),
            ).fetchone()
            if ev_grant is None or ev_grant["granted"] != 1:
                return "authorization_invalid"
        return reason or ("source_version_stale" if version_stale else None)

    def _card_payload(self, card_id: str, *, actor: str = "local", include_eligibility: bool = True) -> dict[str, Any]:
        card = self.db.execute(
            "SELECT card_id,current_revision,lifecycle,created_at_ms,updated_at_ms "
            "FROM material_cards WHERE card_id=?",
            (card_id,),
        ).fetchone()
        if card is None:
            raise NotFound()
        rev = self.db.execute(
            "SELECT card_id,revision,candidate_id,content_json,content_sha256,created_at_ms "
            "FROM card_revisions WHERE card_id=? AND revision=?",
            (card_id, card["current_revision"]),
        ).fetchone()
        if rev is None:
            raise InvariantViolation()
        content, sha = self._stored_content(rev["content_json"], rev["content_sha256"])
        candidate = self._candidate_row(rev["candidate_id"])
        if candidate is None:
            raise InvariantViolation()
        integrity_problem = self._candidate_integrity_problem(candidate)
        approvals = self.db.execute(
            "SELECT approval_id,card_id,revision,content_sha256,state,reviewer,note,approved_at_ms,revoked_at_ms "
            "FROM approvals WHERE card_id=? AND state='approved'",
            (card_id,),
        ).fetchall()
        if len(approvals) > 1:
            raise InvariantViolation()
        approval_row = approvals[0] if approvals else None
        approval = None
        if approval_row is not None:
            if approval_row["revision"] != card["current_revision"] or approval_row["content_sha256"] != sha:
                raise InvariantViolation()
            approval = dict(approval_row)
        result: dict[str, Any] = {
            "card_id": card["card_id"],
            "current_revision": card["current_revision"],
            "revision": card["current_revision"],
            "lifecycle": card["lifecycle"],
            "created_at_ms": card["created_at_ms"],
            "updated_at_ms": card["updated_at_ms"],
            "candidate_id": rev["candidate_id"],
            "source_id": candidate["source_id"],
            "version_id": candidate["version_id"],
            "content": content,
            "content_sha256": sha,
            "approval": approval,
            "approval_state": approval["state"] if approval else None,
        }
        for key in ("type", "title", "tags", "mechanism", "conditions", "use_cases", "limits", "uncertainties"):
            result[key] = content.get(key)
        if "original_example" in content:
            result["original_example"] = content["original_example"]
        if include_eligibility:
            if integrity_problem is not None:
                result["eligible"] = False
                result["reason"] = integrity_problem
            elif approval is None:
                result["eligible"] = False
                result["reason"] = "not_approved"
            else:
                reason = self._card_authority_reason(card, candidate, content, actor)
                result["eligible"] = reason is None
                result["reason"] = reason
        return result

    def _index_expected_rows(self) -> dict[str, tuple[int, str, str]]:
        expected: dict[str, tuple[int, str, str]] = {}
        rows = self.db.execute(
            "SELECT c.card_id AS card_id,c.current_revision AS current_revision,"
            "r.content_json AS content_json,r.content_sha256 AS content_sha256 "
            "FROM material_cards c JOIN card_revisions r "
            "ON r.card_id=c.card_id AND r.revision=c.current_revision"
        ).fetchall()
        for row in rows:
            content, _sha = self._stored_content(row["content_json"], row["content_sha256"])
            title = content["title"]
            expected[row["card_id"]] = (row["current_revision"], title, _search_text(content))
        return expected

    def _index_status_unlocked(self) -> dict[str, Any]:
        db_generation = self.db.execute(
            "SELECT db_generation FROM schema_meta WHERE singleton=1"
        ).fetchone()[0]
        result: dict[str, Any] = {
            "ok": False,
            "state": "missing",
            "index_generation": None,
            "db_generation": db_generation,
            "indexed_cards": 0,
            "expected_cards": 0,
            "built_at_ms": None,
            "schema_version": SCHEMA_VERSION,
        }
        tables = {
            row[0]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('index_meta','search_index')"
            )
        }
        if not tables:
            result["state"] = "missing"
            return result
        if "index_meta" not in tables or "search_index" not in tables:
            result["state"] = "corrupt"
            return result
        try:
            meta_cols = [r[1] for r in self.db.execute("PRAGMA table_info(index_meta)").fetchall()]
            index_cols = [r[1] for r in self.db.execute("PRAGMA table_info(search_index)").fetchall()]
        except sqlite3.Error:
            result["state"] = "corrupt"
            return result
        if meta_cols != _REQUIRED_TABLE_COLUMNS["index_meta"] or index_cols != _REQUIRED_TABLE_COLUMNS["search_index"]:
            result["state"] = "corrupt"
            return result
        meta = self.db.execute(
            "SELECT source_db_generation,built_at_ms FROM index_meta WHERE singleton=1"
        ).fetchone()
        actual_rows = self.db.execute(
            "SELECT card_id,revision,title,search_text FROM search_index"
        ).fetchall()
        result["indexed_cards"] = len(actual_rows)
        if meta is None:
            result["state"] = "corrupt" if actual_rows else "missing"
            return result
        result["index_generation"] = meta["source_db_generation"]
        result["built_at_ms"] = meta["built_at_ms"]
        if not _is_int(meta["source_db_generation"]) or not _is_int(meta["built_at_ms"]):
            result["state"] = "corrupt"
            return result
        if meta["source_db_generation"] != db_generation:
            result["state"] = "stale"
            return result
        try:
            expected = self._index_expected_rows()
        except NMLError:
            result["state"] = "corrupt"
            return result
        result["expected_cards"] = len(expected)
        actual: dict[str, tuple[int, str, str]] = {}
        for row in actual_rows:
            if row["card_id"] in actual:
                result["state"] = "corrupt"
                return result
            actual[row["card_id"]] = (row["revision"], row["title"], row["search_text"])
        if actual != expected:
            result["state"] = "corrupt"
            return result
        result["ok"] = True
        result["state"] = "ok"
        return result

    def _evaluate_approved(self, actor: str):
        """Compute authoritative eligibility for all current approved cards.

        Returns (eligible_cards, blocked_reasons). Structural authority
        corruption raises InvariantViolation.
        """
        dup = self.db.execute(
            "SELECT card_id FROM approvals WHERE state='approved' GROUP BY card_id HAVING COUNT(*)>1"
        ).fetchone()
        if dup is not None:
            raise InvariantViolation()
        rows = self.db.execute(
            "SELECT c.card_id AS card_id,c.current_revision AS current_revision,"
            "c.lifecycle AS card_lifecycle,c.created_at_ms AS card_created_at_ms,"
            "c.updated_at_ms AS card_updated_at_ms,"
            "r.revision AS rev_revision,r.candidate_id AS candidate_id,"
            "r.content_json AS content_json,r.content_sha256 AS content_sha256,"
            "a.approval_id AS approval_id,a.revision AS approval_revision,"
            "a.content_sha256 AS approval_sha256,a.reviewer AS reviewer,"
            "a.approved_at_ms AS approved_at_ms "
            "FROM approvals a JOIN material_cards c ON c.card_id=a.card_id "
            "LEFT JOIN card_revisions r ON r.card_id=a.card_id AND r.revision=a.revision "
            "WHERE a.state='approved' ORDER BY c.card_id"
        ).fetchall()
        eligible: list[dict[str, Any]] = []
        blocked: list[tuple[str, str]] = []
        seen_cards: set[str] = set()
        for row in rows:
            card_id = row["card_id"]
            if card_id in seen_cards:
                raise InvariantViolation()
            seen_cards.add(card_id)
            if row["rev_revision"] is None or row["rev_revision"] != row["current_revision"]:
                raise InvariantViolation()
            if row["approval_revision"] != row["current_revision"]:
                raise InvariantViolation()
            content, sha = self._stored_content(row["content_json"], row["content_sha256"])
            if row["approval_sha256"] != sha:
                raise InvariantViolation()
            candidate = self._candidate_row(row["candidate_id"])
            if candidate is None:
                raise InvariantViolation()
            self._verify_candidate_integrity(candidate)
            card_row = {
                "card_id": card_id,
                "current_revision": row["current_revision"],
                "lifecycle": row["card_lifecycle"],
                "created_at_ms": row["card_created_at_ms"],
                "updated_at_ms": row["card_updated_at_ms"],
            }
            reason = self._card_authority_reason(card_row, candidate, content, actor)
            if reason is not None:
                blocked.append((card_id, reason))
                continue
            item: dict[str, Any] = {
                "card_id": card_id,
                "revision": row["current_revision"],
                "current_revision": row["current_revision"],
                "lifecycle": row["card_lifecycle"],
                "candidate_id": row["candidate_id"],
                "source_id": candidate["source_id"],
                "version_id": candidate["version_id"],
                "content": content,
                "content_sha256": sha,
                "approval_id": row["approval_id"],
                "approved_at_ms": row["approved_at_ms"],
                "reviewer": row["reviewer"],
            }
            for key in ("type", "title", "tags", "mechanism", "conditions", "use_cases", "limits", "uncertainties"):
                item[key] = content.get(key)
            if "original_example" in content:
                item["original_example"] = content["original_example"]
            eligible.append(item)
        return eligible, blocked

    def _validate_search_args(self, query, type_, tags, source_id, limit, actor):
        actor = self._id(actor)
        if query is not None:
            if not isinstance(query, str) or len(query) > 512 or "\x00" in query:
                raise InvalidInput()
            if not query.strip():
                query = None
        if type_ is not None:
            if not isinstance(type_, str) or type_ not in _ALLOWED_TYPES_SET:
                raise InvalidInput()
        if tags is not None:
            if not isinstance(tags, (list, tuple)) or len(tags) > 64:
                raise InvalidInput()
            clean_tags: list[str] = []
            for tag in tags:
                clean_tags.append(_clean_text(tag, max_len=128))
            tags = clean_tags
        else:
            tags = []
        if source_id is not None:
            source_id = self._id(source_id)
        if not _is_int(limit) or limit < 1 or limit > _MAX_LIMIT:
            raise InvalidInput()
        return query, type_, tags, source_id, limit, actor

    def _apply_filters(self, cards, *, query, type_, tags, source_id, limit):
        out: list[dict[str, Any]] = []
        wanted_tags = [t.casefold() for t in tags]
        needle = query.casefold() if query else None
        for card in cards:
            content = card["content"]
            if type_ is not None and content.get("type") != type_:
                continue
            if wanted_tags:
                card_tags = {str(t).casefold() for t in content.get("tags", [])}
                if not all(tag in card_tags for tag in wanted_tags):
                    continue
            if source_id is not None and card["source_id"] != source_id:
                continue
            if needle is not None and needle not in _search_text(content).casefold():
                continue
            out.append(card)
            if len(out) >= limit:
                break
        return out

    # -------------------------------------------------------------- source API
    @classmethod
    def preflight_source_ingest(
        cls, db_path: str | Path, source_id: str, *, actor: str = "local"
    ) -> dict[str, Any]:
        """Read-only source/lifecycle/grant check, including validated v4/v5.

        Legacy schema access is opt-in and stays inside this method. It reads
        only source metadata and the actor grant; it never opens a write
        connection, upgrades a schema, reads source content, or returns a
        repository handle. The ingest transaction must still recheck authority.
        """
        repository = cls(
            db_path,
            initialize=False,
            _allow_legacy_source_preflight=True,
        )
        try:
            sid, principal = repository._id(source_id), repository._id(actor)
            source = repository.db.execute(
                "SELECT title,lifecycle FROM sources WHERE source_id=?", (sid,)
            ).fetchone()
            if source is None:
                raise NotFound()
            if source["lifecycle"] != "active":
                raise Conflict()
            grant = repository.db.execute(
                "SELECT granted FROM source_grants WHERE source_id=? AND principal=?",
                (sid, principal),
            ).fetchone()
            if grant is None or grant["granted"] != 1:
                raise Unauthorized()
            return {
                "source_id": sid,
                "title": source["title"],
                "lifecycle": source["lifecycle"],
                "principal": principal,
                "granted": True,
            }
        finally:
            repository.close()

    def register(self, source_id: str, title: str, *, actor: str = "local", idempotency_key: str):
        sid = self._id(source_id)
        if not isinstance(title, str) or not title.strip() or len(title) > 512 or "\x00" in title:
            raise InvalidInput()
        data = {"source_id": sid, "title": title.strip()}

        def op():
            row = self.db.execute(
                "SELECT title,lifecycle FROM sources WHERE source_id=?", (sid,)
            ).fetchone()
            if row:
                if row["title"] != data["title"] or row["lifecycle"] != "active":
                    raise Conflict()
                return {"source_id": sid, "status": "active", "existing": True}
            now = _now()
            self.db.execute(
                "INSERT INTO sources(source_id,title,lifecycle,auth_revision,created_at_ms,updated_at_ms) "
                "VALUES(?,?,'active',0,?,?)",
                (sid, data["title"], now, now),
            )
            return {"source_id": sid, "status": "active", "existing": False}

        return self._write("source.register", data, idempotency_key, actor, op,
                           subject_type="source", subject_id=sid)

    def _grant_change(self, source_id, principal, granted, *, actor, idempotency_key):
        sid, who = self._id(source_id), self._id(principal)
        data = {"source_id": sid, "principal": who, "granted": bool(granted)}

        def op():
            src = self.db.execute(
                "SELECT lifecycle,auth_revision FROM sources WHERE source_id=?", (sid,)
            ).fetchone()
            if not src:
                raise NotFound()
            if src["lifecycle"] != "active":
                raise Conflict()
            old = self.db.execute(
                "SELECT granted,grant_revision FROM source_grants WHERE source_id=? AND principal=?",
                (sid, who),
            ).fetchone()
            rev = 1 if not old else old["grant_revision"] + 1
            if old and old["granted"] == int(granted):
                result = {
                    "source_id": sid,
                    "principal": who,
                    "granted": bool(granted),
                    "grant_revision": old["grant_revision"],
                    "unchanged": True,
                }
                if not granted:
                    result["affected_card_ids"] = self._active_card_ids_for_source(sid)
                return result
            now = _now()
            self.db.execute(
                "INSERT INTO source_grants(source_id,principal,granted,grant_revision,changed_at_ms) "
                "VALUES(?,?,?,?,?) ON CONFLICT(source_id,principal) DO UPDATE SET "
                "granted=excluded.granted,grant_revision=excluded.grant_revision,changed_at_ms=excluded.changed_at_ms",
                (sid, who, int(granted), rev, now),
            )
            self.db.execute(
                "UPDATE sources SET auth_revision=auth_revision+1,updated_at_ms=? WHERE source_id=?",
                (now, sid),
            )
            result = {"source_id": sid, "principal": who, "granted": bool(granted), "grant_revision": rev}
            if not granted:
                result["affected_card_ids"] = self._active_card_ids_for_source(sid)
            return result

        return self._write("source.grant" if granted else "source.revoke", data,
                           idempotency_key, actor, op, subject_type="source", subject_id=sid)

    def grant(self, source_id, principal, *, actor="local", idempotency_key):
        return self._grant_change(source_id, principal, True, actor=actor, idempotency_key=idempotency_key)

    def revoke(self, source_id, principal, *, actor="local", idempotency_key):
        return self._grant_change(source_id, principal, False, actor=actor, idempotency_key=idempotency_key)

    def version(self, source_id, version_id, source_ref, content_sha256, *, actor="local", idempotency_key):
        sid, vid = self._id(source_id), self._id(version_id)
        if not isinstance(source_ref, str) or not source_ref.strip() or len(source_ref) > 2048 or "\x00" in source_ref:
            raise InvalidInput()
        if not isinstance(content_sha256, str) or not _SHA.fullmatch(content_sha256):
            raise InvalidInput()
        data = {"source_id": sid, "version_id": vid, "source_ref": source_ref,
                "content_sha256": content_sha256}

        def op():
            src = self.db.execute(
                "SELECT lifecycle FROM sources WHERE source_id=?", (sid,)
            ).fetchone()
            if not src:
                raise NotFound()
            if src["lifecycle"] != "active":
                raise Conflict()
            grant_row = self.db.execute(
                "SELECT granted FROM source_grants WHERE source_id=? AND principal=?",
                (sid, actor),
            ).fetchone()
            if grant_row is None or grant_row["granted"] != 1:
                raise Unauthorized()
            old = self.db.execute(
                "SELECT version_order,source_ref,content_sha256 FROM source_versions "
                "WHERE source_id=? AND version_id=?",
                (sid, vid),
            ).fetchone()
            if old:
                if old["source_ref"] != source_ref or old["content_sha256"] != content_sha256:
                    raise Conflict()
                return {"source_id": sid, "version_id": vid,
                        "version_order": old["version_order"], "existing": True,
                        "affected_card_ids": []}
            order = self.db.execute(
                "SELECT COALESCE(MAX(version_order),0)+1 FROM source_versions WHERE source_id=?",
                (sid,),
            ).fetchone()[0]
            affected_card_ids = self._active_card_ids_for_source(
                sid, older_than_version_order=order
            )
            now = _now()
            self.db.execute(
                "INSERT INTO source_versions(source_id,version_id,version_order,source_ref,content_sha256,created_at_ms) "
                "VALUES(?,?,?,?,?,?)",
                (sid, vid, order, source_ref, content_sha256, now),
            )
            # Immutable ingest marker: metadata-only versions keep legacy
            # free-form locators and can never be confused with ingested ones.
            self.db.execute(
                "INSERT INTO source_ingest_meta(source_id,version_id,ingest_mode,raw_retention,"
                "anchors_manifest_sha256,created_at_ms) VALUES(?,?,'metadata_only',NULL,NULL,?)",
                (sid, vid, now),
            )
            return {
                "source_id": sid,
                "version_id": vid,
                "version_order": order,
                "existing": False,
                "affected_card_ids": affected_card_ids,
            }

        return self._write("source.version", data, idempotency_key, actor, op,
                           subject_type="source", subject_id=sid)

    def ingest_text(self, source_id: str, version_id: str, text: str, *,
                    raw_retention: str = "allowed", source_ref: str = "local-text",
                    actor: str = "local", idempotency_key: str):
        """Ingest explicit text as a new source version with paragraph anchors.

        Text normalization: ``\\r\\n``/``\\r`` -> ``\\n``, trailing whitespace
        stripped per line, leading/trailing blank lines dropped.  The
        canonical normalized text digest is ``sha256:<64hex>``.  Paragraphs
        are separated by one or more blank lines and anchored ``p0001``,
        ``p0002``, ... (1-based, legacy NML convention); a text without blank
        lines is one paragraph.  ``content_sha256`` commits to the normalized
        text and every anchor commits to its paragraph digest.

        ``raw_retention`` must be ``allowed`` or ``denied``.  When ``denied``
        no raw or normalized text is stored anywhere (DB, event, dedup or
        result): only the text/paragraph digests, anchor metadata and rights
        flag are persisted.  ``get_paragraphs`` then fails closed.

        Duplicate ``(source_id, version_id)``: identical content, source_ref
        and retention return the stored safe result with ``existing: True``;
        any difference (including targeting a metadata-only version created
        by ``version(...)``) raises ``Conflict``.  Existing source/version
        authority semantics apply (active source + actor grant required).
        """
        sid, vid = self._id(source_id), self._id(version_id)
        if raw_retention not in _RAW_RETENTIONS:
            raise InvalidInput()
        if (not isinstance(source_ref, str) or not source_ref.strip()
                or len(source_ref) > 2048 or "\x00" in source_ref):
            raise InvalidInput()
        normalized, paragraphs = _normalize_source_text(text)
        content_sha = _digest(normalized)
        anchors: list[dict[str, Any]] = []
        for idx, paragraph in enumerate(paragraphs):
            anchors.append({
                "anchor": f"p{idx + 1:04d}",
                "paragraph_index": idx,
                "paragraph_sha256": _digest(paragraph),
            })
        manifest_sha = _anchors_manifest_sha(sid, vid, content_sha, raw_retention, anchors)
        data = {
            "source_id": sid,
            "version_id": vid,
            "source_ref": source_ref,
            "raw_retention": raw_retention,
            "text_sha256": _digest(text),
            "content_sha256": content_sha,
        }
        stored_text = normalized if raw_retention == "allowed" else None

        def safe_result(
            order: int, *, existing: bool, affected_card_ids: list[str] | None = None
        ) -> dict[str, Any]:
            return {
                "source_id": sid,
                "version_id": vid,
                "version_order": order,
                "source_ref": source_ref,
                "content_sha256": content_sha,
                "raw_retention": raw_retention,
                "raw_retained": raw_retention == "allowed",
                "anchors": [dict(item) for item in anchors],
                "existing": existing,
                "affected_card_ids": list(affected_card_ids or []),
            }

        def op():
            src = self.db.execute(
                "SELECT lifecycle FROM sources WHERE source_id=?", (sid,)
            ).fetchone()
            if not src:
                raise NotFound()
            if src["lifecycle"] != "active":
                raise Conflict()
            grant_row = self.db.execute(
                "SELECT granted FROM source_grants WHERE source_id=? AND principal=?",
                (sid, actor),
            ).fetchone()
            if grant_row is None or grant_row["granted"] != 1:
                raise Unauthorized()
            old = self.db.execute(
                "SELECT version_order,source_ref,content_sha256 FROM source_versions "
                "WHERE source_id=? AND version_id=?",
                (sid, vid),
            ).fetchone()
            if old:
                if old["source_ref"] != source_ref or old["content_sha256"] != content_sha:
                    raise Conflict()
                content_row = self.db.execute(
                    "SELECT raw_retention,normalized_text,normalized_sha256 FROM source_contents "
                    "WHERE source_id=? AND version_id=?",
                    (sid, vid),
                ).fetchone()
                if content_row is None:
                    # Metadata-only version from version(...): refuse to
                    # change its evidence semantics or upgrade it implicitly.
                    raise Conflict()
                if content_row["raw_retention"] != raw_retention:
                    raise Conflict()
                marker = self.db.execute(
                    "SELECT ingest_mode,raw_retention,anchors_manifest_sha256 "
                    "FROM source_ingest_meta WHERE source_id=? AND version_id=?",
                    (sid, vid),
                ).fetchone()
                if (marker is None or marker["ingest_mode"] != "ingested"
                        or marker["raw_retention"] != raw_retention
                        or marker["anchors_manifest_sha256"] != manifest_sha):
                    raise InvariantViolation()
                if content_row["normalized_sha256"] != content_sha:
                    raise InvariantViolation()
                if raw_retention == "allowed":
                    if content_row["normalized_text"] != normalized:
                        raise InvariantViolation()
                elif content_row["normalized_text"] is not None:
                    raise InvariantViolation()
                stored_anchors = self.db.execute(
                    "SELECT anchor,paragraph_index,paragraph_sha256 FROM source_anchors "
                    "WHERE source_id=? AND version_id=? ORDER BY paragraph_index",
                    (sid, vid),
                ).fetchall()
                if len(stored_anchors) != len(anchors):
                    raise InvariantViolation()
                for expected, got in zip(anchors, stored_anchors):
                    if (got["anchor"] != expected["anchor"]
                            or got["paragraph_index"] != expected["paragraph_index"]
                            or got["paragraph_sha256"] != expected["paragraph_sha256"]):
                        raise InvariantViolation()
                return safe_result(old["version_order"], existing=True)
            order = self.db.execute(
                "SELECT COALESCE(MAX(version_order),0)+1 FROM source_versions WHERE source_id=?",
                (sid,),
            ).fetchone()[0]
            affected_card_ids = self._active_card_ids_for_source(
                sid, older_than_version_order=order
            )
            now = _now()
            self.db.execute(
                "INSERT INTO source_versions(source_id,version_id,version_order,source_ref,content_sha256,created_at_ms) "
                "VALUES(?,?,?,?,?,?)",
                (sid, vid, order, source_ref, content_sha, now),
            )
            self.db.execute(
                "INSERT INTO source_contents(source_id,version_id,raw_retention,normalized_text,normalized_sha256,created_at_ms) "
                "VALUES(?,?,?,?,?,?)",
                (sid, vid, raw_retention, stored_text, content_sha, now),
            )
            # Immutable ingest marker + ordered anchor manifest digest: binds
            # this version to raw_retention and the exact anchors even when
            # raw text is not retained (raw_retention='denied').
            self.db.execute(
                "INSERT INTO source_ingest_meta(source_id,version_id,ingest_mode,raw_retention,"
                "anchors_manifest_sha256,created_at_ms) VALUES(?,?,'ingested',?,?,?)",
                (sid, vid, raw_retention, manifest_sha, now),
            )
            for item in anchors:
                self.db.execute(
                    "INSERT INTO source_anchors(source_id,version_id,anchor,paragraph_index,paragraph_sha256) "
                    "VALUES(?,?,?,?,?)",
                    (sid, vid, item["anchor"], item["paragraph_index"], item["paragraph_sha256"]),
                )
            return safe_result(order, existing=False, affected_card_ids=affected_card_ids)

        return self._write("source.ingest", data, idempotency_key, actor, op,
                           subject_type="source", subject_id=sid)

    def list_anchors(self, source_id: str, version_id: str, *, actor: str = "local"):
        """List paragraph anchor metadata for one source version (no raw text).

        Ingested versions are re-verified end to end before returning
        metadata: tampered content/paragraph digests or missing content/anchor
        rows raise ``InvariantViolation``.  Metadata-only versions return ``[]``.
        """
        sid, vid = self._id(source_id), self._id(version_id)
        self._id(actor)
        try:
            with self._snapshot():
                exists = self.db.execute(
                    "SELECT content_sha256 FROM source_versions WHERE source_id=? AND version_id=?",
                    (sid, vid),
                ).fetchone()
                if exists is None:
                    raise NotFound()
                state = self._ingested_version_state(sid, vid, exists["content_sha256"])
                if state is None:
                    return []
                return [
                    {
                        "anchor": item["anchor"],
                        "paragraph_index": item["paragraph_index"],
                        "paragraph_sha256": item["paragraph_sha256"],
                    }
                    for item in state["anchors"]
                ]
        except NMLError:
            raise
        except sqlite3.OperationalError as exc:
            text = str(exc).lower()
            if "no such table" in text or "no such column" in text:
                raise SchemaMismatch() from None
            raise StorageFailure() from None
        except sqlite3.Error:
            raise StorageFailure() from None

    def get_paragraphs(self, source_id: str, version_id: str, *, actor: str = "local"):
        """Return retained normalized paragraphs for an ingested source version.

        Requires an active source and a current actor grant.  Fails closed
        (typed ``NMLError``) when the version is metadata-only, raw retention
        was denied (text was never stored), or stored text/anchors disagree
        with ``content_sha256``.
        """
        sid, vid, actor = self._id(source_id), self._id(version_id), self._id(actor)
        try:
            with self._snapshot():
                version = self.db.execute(
                    "SELECT v.content_sha256,s.lifecycle FROM source_versions v "
                    "JOIN sources s ON s.source_id=v.source_id "
                    "WHERE v.source_id=? AND v.version_id=?",
                    (sid, vid),
                ).fetchone()
                if version is None:
                    raise NotFound()
                if version["lifecycle"] != "active":
                    raise Conflict()
                grant_row = self.db.execute(
                    "SELECT granted FROM source_grants WHERE source_id=? AND principal=?",
                    (sid, actor),
                ).fetchone()
                if grant_row is None or grant_row["granted"] != 1:
                    raise Unauthorized()
                state = self._ingested_version_state(sid, vid, version["content_sha256"])
                if state is None:
                    # Metadata-only version: no ingested text/anchors.
                    raise NotFound()
                if state["raw_retention"] == "denied":
                    # Text was intentionally not retained; only hashes/anchors.
                    raise NotFound()
                paragraphs = state["paragraphs"]
                if paragraphs is None:
                    raise InvariantViolation()
                result: list[dict[str, Any]] = []
                for idx, (item, paragraph) in enumerate(zip(state["anchors"], paragraphs)):
                    result.append({
                        "anchor": item["anchor"],
                        "paragraph_index": idx,
                        "paragraph_sha256": item["paragraph_sha256"],
                        "text": paragraph,
                    })
                return result
        except NMLError:
            raise
        except sqlite3.OperationalError as exc:
            text = str(exc).lower()
            if "no such table" in text or "no such column" in text:
                raise SchemaMismatch() from None
            raise StorageFailure() from None
        except sqlite3.Error:
            raise StorageFailure() from None

    def list_versions(self, source_id: str):
        sid = self._id(source_id)
        try:
            with self._snapshot():
                rows = self.db.execute(
                    "SELECT version_id,version_order,source_ref,content_sha256,created_at_ms "
                    "FROM source_versions WHERE source_id=? ORDER BY version_order",
                    (sid,),
                ).fetchall()
        except NMLError:
            raise
        except sqlite3.Error:
            raise StorageFailure() from None
        return [dict(r) for r in rows]

    def query_version(self, source_id: str, version_id: str):
        sid, vid = self._id(source_id), self._id(version_id)
        try:
            with self._snapshot():
                row = self.db.execute(
                    "SELECT v.version_id,v.version_order,v.source_ref,v.content_sha256,s.lifecycle "
                    "FROM source_versions v JOIN sources s ON s.source_id=v.source_id "
                    "WHERE v.source_id=? AND v.version_id=?",
                    (sid, vid),
                ).fetchone()
        except NMLError:
            raise
        except sqlite3.Error:
            raise StorageFailure() from None
        if not row:
            raise NotFound()
        return dict(row)

    # ----------------------------------------------------------- candidate API
    def create_candidate(self, candidate_id: str, source_id: str, version_id: str, payload: dict[str, Any], *,
                         actor: str = "local", idempotency_key: str):
        cid, sid, vid = self._id(candidate_id), self._id(source_id), self._id(version_id)
        if not isinstance(payload, dict):
            raise InvalidInput()
        payload_json, payload_sha, evidence_items = self._validate_candidate_payload(payload)
        data = {"candidate_id": cid, "source_id": sid, "version_id": vid,
                "payload": payload}

        def op():
            existing = self._candidate_row(cid)
            if existing is not None:
                if (existing["source_id"] == sid and existing["version_id"] == vid
                        and existing["payload_sha256"] == payload_sha):
                    result = self._candidate_dict(existing)
                    result["existing"] = True
                    return result
                raise Conflict()
            source = self.db.execute(
                "SELECT lifecycle FROM sources WHERE source_id=?", (sid,)
            ).fetchone()
            if source is None:
                raise NotFound()
            if source["lifecycle"] != "active":
                raise Conflict()
            grant_row = self.db.execute(
                "SELECT granted FROM source_grants WHERE source_id=? AND principal=?",
                (sid, actor),
            ).fetchone()
            if grant_row is None or grant_row["granted"] != 1:
                raise Unauthorized()
            version_row = self.db.execute(
                "SELECT version_id,content_sha256 FROM source_versions WHERE source_id=? AND version_id=?",
                (sid, vid),
            ).fetchone()
            if version_row is None:
                raise NotFound()
            # Ingested versions must be internally consistent before any new
            # candidate (with or without payload evidence) can reference them.
            self._verify_version_integrity(sid, vid, version_row["content_sha256"])
            now = _now()
            self.db.execute(
                "INSERT INTO candidates(candidate_id,source_id,version_id,payload_json,payload_sha256,created_at_ms) "
                "VALUES(?,?,?,?,?,?)",
                (cid, sid, vid, payload_json, payload_sha, now),
            )
            rows_to_insert: list[tuple[str, str, str, str]] = []
            if evidence_items:
                for index, item in enumerate(evidence_items):
                    locator = None
                    for key in ("locator", "anchor", "quote"):
                        if isinstance(item.get(key), str) and item[key].strip():
                            locator = item[key].strip()
                            break
                    if locator is None and isinstance(item.get("anchors"), list):
                        for value in item["anchors"]:
                            if isinstance(value, str) and value.strip():
                                locator = value.strip()
                                break
                    if locator is None:
                        locator = f"evidence-{index}"
                    rows_to_insert.append((
                        item["source_id"], item["version_id"],
                        locator[:2048], item["_version_sha"],
                    ))
            else:
                # Auto-evidence: metadata-only versions keep the historical
                # "candidate" locator; ingested versions bind the first
                # registered paragraph anchor so default evidence also points
                # at a real anchor.  Ingested versions whose anchors are
                # missing/corrupt fail closed via _register_anchors_for() and
                # must never fall back to metadata-only behaviour.
                known_anchors = self._register_anchors_for(sid, vid)
                if known_anchors is None:
                    default_locator = "candidate"
                else:
                    anchor_row = self.db.execute(
                        "SELECT anchor FROM source_anchors WHERE source_id=? AND version_id=? "
                        "ORDER BY paragraph_index LIMIT 1",
                        (sid, vid),
                    ).fetchone()
                    if anchor_row is None:
                        raise InvariantViolation()
                    default_locator = anchor_row["anchor"]
                rows_to_insert.append((sid, vid, default_locator, version_row["content_sha256"]))
            for index, (ev_sid, ev_vid, locator, ev_sha) in enumerate(rows_to_insert):
                self.db.execute(
                    "INSERT INTO candidate_evidence(candidate_id,evidence_no,source_id,version_id,locator,evidence_sha256) "
                    "VALUES(?,?,?,?,?,?)",
                    (cid, index, ev_sid, ev_vid, locator, ev_sha),
                )
            result = {
                "candidate_id": cid,
                "source_id": sid,
                "version_id": vid,
                "payload": payload,
                "payload_sha256": payload_sha,
                "created_at_ms": now,
                "evidence": [
                    {"evidence_no": i, "source_id": r[0], "version_id": r[1],
                     "locator": r[2], "evidence_sha256": r[3]}
                    for i, r in enumerate(rows_to_insert)
                ],
                "existing": False,
            }
            return result

        return self._write("candidate.create", data, idempotency_key, actor, op,
                           subject_type="candidate", subject_id=cid)

    def get_candidate(self, candidate_id: str):
        cid = self._id(candidate_id)
        try:
            with self._snapshot():
                row = self._candidate_row(cid)
                if row is None:
                    raise NotFound()
                return self._candidate_dict(row)
        except NMLError:
            raise
        except sqlite3.Error:
            raise StorageFailure() from None

    def list_candidates(self, source_id: str | None = None):
        sid = None if source_id is None else self._id(source_id)
        try:
            with self._snapshot():
                if sid is None:
                    rows = self.db.execute(
                        "SELECT candidate_id,source_id,version_id,payload_json,payload_sha256,created_at_ms "
                        "FROM candidates ORDER BY created_at_ms,candidate_id"
                    ).fetchall()
                else:
                    rows = self.db.execute(
                        "SELECT candidate_id,source_id,version_id,payload_json,payload_sha256,created_at_ms "
                        "FROM candidates WHERE source_id=? ORDER BY created_at_ms,candidate_id",
                        (sid,),
                    ).fetchall()
                return [self._candidate_dict(row) for row in rows]
        except NMLError:
            raise
        except sqlite3.Error:
            raise StorageFailure() from None

    # ---------------------------------------------------------------- card API
    def create_card(self, card_id: str, candidate_id: str, content: dict[str, Any], *,
                    actor: str = "local", idempotency_key: str):
        card_key, cid = self._id(card_id), self._id(candidate_id)
        normalized, content_sha = self._normalize_content(content)
        content_json = _canonical_json(normalized)
        data = {"card_id": card_key, "candidate_id": cid, "content": normalized}

        def op():
            existing = self.db.execute(
                "SELECT card_id,current_revision,lifecycle,created_at_ms,updated_at_ms "
                "FROM material_cards WHERE card_id=?",
                (card_key,),
            ).fetchone()
            candidate = self._candidate_row(cid)
            if candidate is None:
                raise NotFound()
            self._verify_candidate_integrity(candidate)
            self._check_source_authority(candidate["source_id"], actor)
            version_row = self.db.execute(
                "SELECT 1 FROM source_versions WHERE source_id=? AND version_id=?",
                (candidate["source_id"], candidate["version_id"]),
            ).fetchone()
            if version_row is None:
                raise InvariantViolation()
            self._check_content_authority(normalized, actor)
            if existing is not None:
                if existing["current_revision"] != 1:
                    raise Conflict()
                rev = self.db.execute(
                    "SELECT candidate_id,content_json,content_sha256 FROM card_revisions "
                    "WHERE card_id=? AND revision=1",
                    (card_key,),
                ).fetchone()
                if (rev is not None and rev["candidate_id"] == cid
                        and rev["content_sha256"] == content_sha
                        and rev["content_json"] == content_json):
                    result = self._card_payload(card_key, actor=actor, include_eligibility=True)
                    result["existing"] = True
                    return result
                raise Conflict()
            now = _now()
            self.db.execute(
                "INSERT INTO material_cards(card_id,current_revision,lifecycle,created_at_ms,updated_at_ms) "
                "VALUES(?,1,'active',?,?)",
                (card_key, now, now),
            )
            self.db.execute(
                "INSERT INTO card_revisions(card_id,revision,candidate_id,content_json,content_sha256,created_at_ms) "
                "VALUES(?,1,?,?,?,?)",
                (card_key, cid, content_json, content_sha, now),
            )
            result = self._card_payload(card_key, actor=actor, include_eligibility=True)
            result["existing"] = False
            return result

        return self._write("card.create", data, idempotency_key, actor, op,
                           subject_type="card", subject_id=card_key)

    def revise_card(self, card_id: str, expected_revision: int, candidate_id: str,
                    content: dict[str, Any], *, actor: str = "local", idempotency_key: str):
        card_key, cid = self._id(card_id), self._id(candidate_id)
        if not _is_int(expected_revision) or expected_revision < 1:
            raise InvalidInput()
        normalized, content_sha = self._normalize_content(content)
        content_json = _canonical_json(normalized)
        data = {"card_id": card_key, "expected_revision": expected_revision,
                "candidate_id": cid, "content": normalized}

        def op():
            card = self.db.execute(
                "SELECT card_id,current_revision,lifecycle,created_at_ms,updated_at_ms "
                "FROM material_cards WHERE card_id=?",
                (card_key,),
            ).fetchone()
            if card is None:
                raise NotFound()
            if card["lifecycle"] != "active":
                raise Conflict()
            if card["current_revision"] != expected_revision:
                raise Conflict()
            candidate = self._candidate_row(cid)
            if candidate is None:
                raise NotFound()
            self._verify_candidate_integrity(candidate)
            self._check_source_authority(candidate["source_id"], actor)
            version_row = self.db.execute(
                "SELECT 1 FROM source_versions WHERE source_id=? AND version_id=?",
                (candidate["source_id"], candidate["version_id"]),
            ).fetchone()
            if version_row is None:
                raise InvariantViolation()
            self._check_content_authority(normalized, actor)
            now = _now()
            new_revision = card["current_revision"] + 1
            self.db.execute(
                "INSERT INTO card_revisions(card_id,revision,candidate_id,content_json,content_sha256,created_at_ms) "
                "VALUES(?,?,?,?,?,?)",
                (card_key, new_revision, cid, content_json, content_sha, now),
            )
            active = self.db.execute(
                "SELECT approval_id FROM approvals WHERE card_id=? AND state='approved'",
                (card_key,),
            ).fetchall()
            revoked_ids: list[str] = []
            for row in active:
                self.db.execute(
                    "UPDATE approvals SET state='revoked',revoked_at_ms=? "
                    "WHERE approval_id=? AND state='approved'",
                    (now, row["approval_id"]),
                )
                revoked_ids.append(row["approval_id"])
            self.db.execute(
                "UPDATE material_cards SET current_revision=?,updated_at_ms=? WHERE card_id=?",
                (new_revision, now, card_key),
            )
            result = self._card_payload(card_key, actor=actor, include_eligibility=True)
            result["revoked_approval_id"] = revoked_ids[0] if revoked_ids else None
            return result

        return self._write("card.revise", data, idempotency_key, actor, op,
                           subject_type="card", subject_id=card_key)

    def get_card(self, card_id: str, *, actor: str = "local"):
        card_key = self._id(card_id)
        actor = self._id(actor)
        try:
            with self._snapshot():
                return self._card_payload(card_key, actor=actor, include_eligibility=True)
        except NMLError:
            raise
        except sqlite3.Error:
            raise StorageFailure() from None

    def get_revision(self, card_id: str, revision: int):
        card_key = self._id(card_id)
        if not _is_int(revision) or revision < 1:
            raise InvalidInput()
        try:
            with self._snapshot():
                row = self.db.execute(
                    "SELECT card_id,revision,candidate_id,content_json,content_sha256,created_at_ms "
                    "FROM card_revisions WHERE card_id=? AND revision=?",
                    (card_key, revision),
                ).fetchone()
                if row is None:
                    raise NotFound()
                content, sha = self._stored_content(row["content_json"], row["content_sha256"])
                approvals = self.db.execute(
                    "SELECT approval_id,revision,content_sha256,state,reviewer,note,approved_at_ms,revoked_at_ms "
                    "FROM approvals WHERE card_id=? AND revision=? ORDER BY approved_at_ms DESC",
                    (card_key, revision),
                ).fetchall()
                active = [dict(a) for a in approvals if a["state"] == "approved"]
                result = {
                    "card_id": row["card_id"],
                    "revision": row["revision"],
                    "candidate_id": row["candidate_id"],
                    "content": content,
                    "content_sha256": sha,
                    "created_at_ms": row["created_at_ms"],
                    "approval": active[0] if active else None,
                    "approval_state": active[0]["state"] if active else None,
                }
                for key in ("type", "title", "tags", "mechanism", "conditions", "use_cases", "limits", "uncertainties"):
                    result[key] = content.get(key)
                if "original_example" in content:
                    result["original_example"] = content["original_example"]
                return result
        except NMLError:
            raise
        except sqlite3.Error:
            raise StorageFailure() from None

    def list_card_revisions(self, card_id: str):
        card_key = self._id(card_id)
        try:
            with self._snapshot():
                card = self.db.execute(
                    "SELECT card_id,current_revision FROM material_cards WHERE card_id=?",
                    (card_key,),
                ).fetchone()
                if card is None:
                    raise NotFound()
                rows = self.db.execute(
                    "SELECT card_id,revision,candidate_id,content_json,content_sha256,created_at_ms "
                    "FROM card_revisions WHERE card_id=? ORDER BY revision",
                    (card_key,),
                ).fetchall()
                out: list[dict[str, Any]] = []
                for row in rows:
                    content, sha = self._stored_content(row["content_json"], row["content_sha256"])
                    active = self.db.execute(
                        "SELECT approval_id,revision,content_sha256,state,reviewer,note,approved_at_ms,revoked_at_ms "
                        "FROM approvals WHERE card_id=? AND revision=? AND state='approved'",
                        (card_key, row["revision"]),
                    ).fetchone()
                    item = {
                        "card_id": row["card_id"],
                        "revision": row["revision"],
                        "candidate_id": row["candidate_id"],
                        "content": content,
                        "content_sha256": sha,
                        "created_at_ms": row["created_at_ms"],
                        "current": row["revision"] == card["current_revision"],
                        "approval": dict(active) if active else None,
                        "approval_state": active["state"] if active else None,
                    }
                    for key in ("type", "title", "tags", "mechanism", "conditions", "use_cases", "limits", "uncertainties"):
                        item[key] = content.get(key)
                    if "original_example" in content:
                        item["original_example"] = content["original_example"]
                    out.append(item)
                return out
        except NMLError:
            raise
        except sqlite3.Error:
            raise StorageFailure() from None

    # ----------------------------------------------------------- approval API
    def approve(self, card_id: str, revision: int, *, actor: str = "local", idempotency_key: str):
        card_key = self._id(card_id)
        if not _is_int(revision) or revision < 1:
            raise InvalidInput()
        data = {"card_id": card_key, "revision": revision}

        def op():
            card = self.db.execute(
                "SELECT card_id,current_revision,lifecycle FROM material_cards WHERE card_id=?",
                (card_key,),
            ).fetchone()
            if card is None:
                raise NotFound()
            if card["lifecycle"] != "active":
                raise Conflict()
            if card["current_revision"] != revision:
                raise Conflict()
            rev = self.db.execute(
                "SELECT card_id,revision,candidate_id,content_json,content_sha256,created_at_ms "
                "FROM card_revisions WHERE card_id=? AND revision=?",
                (card_key, revision),
            ).fetchone()
            if rev is None:
                raise InvariantViolation()
            content, sha = self._stored_content(rev["content_json"], rev["content_sha256"])
            if sha != rev["content_sha256"]:
                raise InvariantViolation()
            candidate = self._candidate_row(rev["candidate_id"])
            if candidate is None:
                raise InvariantViolation()
            self._verify_candidate_integrity(candidate)
            version_row = self.db.execute(
                "SELECT 1 FROM source_versions WHERE source_id=? AND version_id=?",
                (candidate["source_id"], candidate["version_id"]),
            ).fetchone()
            if version_row is None:
                raise InvariantViolation()
            self._check_source_authority(candidate["source_id"], actor)
            self._check_content_authority(content, actor)
            existing = self.db.execute(
                "SELECT approval_id,revision,content_sha256 FROM approvals "
                "WHERE card_id=? AND state='approved'",
                (card_key,),
            ).fetchall()
            if existing:
                raise Conflict()
            approval_id = "apr-" + uuid.uuid4().hex
            now = _now()
            self.db.execute(
                "INSERT INTO approvals(approval_id,card_id,revision,content_sha256,state,reviewer,note,approved_at_ms,revoked_at_ms) "
                "VALUES(?,?,?,?,'approved',?,'',?,NULL)",
                (approval_id, card_key, revision, sha, actor, now),
            )
            return {
                "approval_id": approval_id,
                "card_id": card_key,
                "revision": revision,
                "content_sha256": sha,
                "state": "approved",
                "reviewer": actor,
                "note": "",
                "approved_at_ms": now,
                "revoked_at_ms": None,
            }

        return self._write("approval.approve", data, idempotency_key, actor, op,
                           subject_type="card", subject_id=card_key)

    def revoke_approval(self, card_id: str, *, actor: str = "local", idempotency_key: str):
        card_key = self._id(card_id)
        data = {"card_id": card_key}

        def op():
            card = self.db.execute(
                "SELECT card_id FROM material_cards WHERE card_id=?", (card_key,)
            ).fetchone()
            if card is None:
                raise NotFound()
            active = self.db.execute(
                "SELECT approval_id,revision,content_sha256 FROM approvals "
                "WHERE card_id=? AND state='approved'",
                (card_key,),
            ).fetchall()
            if not active:
                return {
                    "card_id": card_key,
                    "approval_id": None,
                    "revision": None,
                    "content_sha256": None,
                    "state": "none",
                    "revoked": False,
                    "existing": True,
                    "revoked_at_ms": None,
                }
            now = _now()
            row = active[0]
            self.db.execute(
                "UPDATE approvals SET state='revoked',revoked_at_ms=? "
                "WHERE approval_id=? AND state='approved'",
                (now, row["approval_id"]),
            )
            return {
                "card_id": card_key,
                "approval_id": row["approval_id"],
                "revision": row["revision"],
                "content_sha256": row["content_sha256"],
                "state": "revoked",
                "revoked": True,
                "existing": False,
                "revoked_at_ms": now,
            }

        return self._write("approval.revoke", data, idempotency_key, actor, op,
                           subject_type="card", subject_id=card_key)

    # ----------------------------------------------------------- lifecycle API
    def archive_card(self, card_id: str, *, actor: str = "local", idempotency_key: str):
        card_key = self._id(card_id)
        data = {"card_id": card_key}

        def op():
            card = self.db.execute(
                "SELECT card_id,current_revision,lifecycle FROM material_cards WHERE card_id=?",
                (card_key,),
            ).fetchone()
            if card is None:
                raise NotFound()
            if card["lifecycle"] != "active":
                raise Conflict()
            now = _now()
            active = self.db.execute(
                "SELECT approval_id FROM approvals WHERE card_id=? AND state='approved'",
                (card_key,),
            ).fetchall()
            revoked_ids: list[str] = []
            for row in active:
                self.db.execute(
                    "UPDATE approvals SET state='revoked',revoked_at_ms=? "
                    "WHERE approval_id=? AND state='approved'",
                    (now, row["approval_id"]),
                )
                revoked_ids.append(row["approval_id"])
            self.db.execute(
                "UPDATE material_cards SET lifecycle='archived',updated_at_ms=? WHERE card_id=?",
                (now, card_key),
            )
            return {
                "card_id": card_key,
                "lifecycle": "archived",
                "current_revision": card["current_revision"],
                "revoked_approval_id": revoked_ids[0] if revoked_ids else None,
                "updated_at_ms": now,
            }

        return self._write("card.archive", data, idempotency_key, actor, op,
                           subject_type="card", subject_id=card_key)

    def restore_card(self, card_id: str, *, actor: str = "local", idempotency_key: str):
        card_key = self._id(card_id)
        data = {"card_id": card_key}

        def op():
            card = self.db.execute(
                "SELECT card_id,current_revision,lifecycle FROM material_cards WHERE card_id=?",
                (card_key,),
            ).fetchone()
            if card is None:
                raise NotFound()
            if card["lifecycle"] != "archived":
                raise Conflict()
            rev = self.db.execute(
                "SELECT card_id,revision,candidate_id,content_json,content_sha256,created_at_ms "
                "FROM card_revisions WHERE card_id=? AND revision=?",
                (card_key, card["current_revision"]),
            ).fetchone()
            if rev is None:
                raise InvariantViolation()
            content, sha = self._stored_content(rev["content_json"], rev["content_sha256"])
            candidate = self._candidate_row(rev["candidate_id"])
            if candidate is None:
                raise InvariantViolation()
            self._verify_candidate_integrity(candidate)
            version_row = self.db.execute(
                "SELECT 1 FROM source_versions WHERE source_id=? AND version_id=?",
                (candidate["source_id"], candidate["version_id"]),
            ).fetchone()
            if version_row is None:
                raise InvariantViolation()
            # Revalidate current authorization and active sources; restore does
            # not restore any approval.
            self._check_source_authority(candidate["source_id"], actor)
            self._check_content_authority(content, actor)
            active = self.db.execute(
                "SELECT approval_id FROM approvals WHERE card_id=? AND state='approved'",
                (card_key,),
            ).fetchall()
            if active:
                raise InvariantViolation()
            now = _now()
            self.db.execute(
                "UPDATE material_cards SET lifecycle='active',updated_at_ms=? WHERE card_id=?",
                (now, card_key),
            )
            return {
                "card_id": card_key,
                "lifecycle": "active",
                "current_revision": card["current_revision"],
                "content_sha256": sha,
                "approval": None,
                "approval_state": None,
                "updated_at_ms": now,
            }

        return self._write("card.restore", data, idempotency_key, actor, op,
                           subject_type="card", subject_id=card_key)

    # --------------------------------------------------------------- search API
    def list_approved_card_comparisons(self, *, actor: str = "local") -> list[dict[str, Any]]:
        """Return non-evidence fields for at most ``_MAX_LIMIT`` eligible cards.

        The approved-card snapshot is ordered by card id before applying this
        deterministic bound. Evidence and source identity are never exposed.
        """
        actor = self._id(actor)
        try:
            with self._snapshot():
                eligible, _ = self._evaluate_approved(actor)
                fields = (
                    "type", "title", "mechanism", "tags", "conditions", "use_cases",
                    "limits", "uncertainties", "original_example",
                )
                out: list[dict[str, Any]] = []
                for card in eligible[:_MAX_LIMIT]:
                    comparison = {"card_id": card["card_id"]}
                    for field in fields:
                        if field in card:
                            comparison[field] = card[field]
                    out.append(comparison)
                return out
        except sqlite3.Error:
            raise StorageFailure() from None

    def search_eligible(self, query: str | None = None, type: str | None = None,
                        tags: list[str] | None = None, source_id: str | None = None,
                        limit: int = 20, *, actor: str = "local"):
        query, type_, clean_tags, sid, limit, actor = self._validate_search_args(
            query, type, tags, source_id, limit, actor
        )
        try:
            with self._snapshot():
                eligible, blocked = self._evaluate_approved(actor)
                if not eligible and any(
                    reason != "source_version_stale" for _, reason in blocked
                ):
                    raise Unauthorized()
                return self._apply_filters(eligible, query=query, type_=type_,
                                           tags=clean_tags, source_id=sid, limit=limit)
        except NMLError:
            raise
        except sqlite3.OperationalError as exc:
            text = str(exc).lower()
            if "no such table" in text or "no such column" in text:
                raise SchemaMismatch() from None
            raise StorageFailure() from None
        except sqlite3.Error:
            raise StorageFailure() from None

    def search_report(self, query: str | None = None, type: str | None = None,
                      tags: list[str] | None = None, source_id: str | None = None,
                      limit: int = 20, *, actor: str = "local"):
        query, type_, clean_tags, sid, limit, actor = self._validate_search_args(
            query, type, tags, source_id, limit, actor
        )
        try:
            with self._snapshot():
                index_state = self._index_status_unlocked()
                try:
                    eligible, blocked = self._evaluate_approved(actor)
                except NMLError as exc:
                    return {
                        "status": "blocked",
                        "cards": [],
                        "reason": exc.code,
                        "total_approved": 0,
                        "eligible_before_filter": 0,
                        "filtered": 0,
                        "blocked": 0,
                        "returned": 0,
                        "index_ok": bool(index_state.get("ok")),
                        "index_state": index_state.get("state"),
                    }
                filtered = self._apply_filters(eligible, query=query, type_=type_,
                                               tags=clean_tags, source_id=sid, limit=limit)
                # Recompute full filtered count without limit for diagnostics.
                filtered_all = self._apply_filters(eligible, query=query, type_=type_,
                                                   tags=clean_tags, source_id=sid, limit=_MAX_LIMIT)
                total_approved = len(eligible) + len(blocked)
                if filtered:
                    status = "ok"
                    reason = None
                elif blocked and not eligible:
                    status = "blocked"
                    reasons = {r for _, r in blocked}
                    for candidate_reason in (
                        "authorization_invalid", "source_inactive", "card_inactive",
                        "source_version_stale",
                    ):
                        if candidate_reason in reasons:
                            reason = candidate_reason
                            break
                    else:
                        reason = "blocked"
                elif total_approved == 0:
                    status = "no_match"
                    reason = "no_approved_cards"
                elif not eligible:
                    status = "blocked"
                    reason = "authorization_invalid"
                else:
                    status = "filtered"
                    reason = "filters_excluded_all"
                return {
                    "status": status,
                    "cards": filtered,
                    "reason": reason,
                    "total_approved": total_approved,
                    "eligible_before_filter": len(eligible),
                    "filtered": len(filtered_all),
                    "blocked": len(blocked),
                    "returned": len(filtered),
                    "index_ok": bool(index_state.get("ok")),
                    "index_state": index_state.get("state"),
                }
        except NMLError:
            raise
        except sqlite3.OperationalError as exc:
            text = str(exc).lower()
            if "no such table" in text or "no such column" in text:
                return {
                    "status": "blocked", "cards": [], "reason": "schema_mismatch",
                    "total_approved": 0, "eligible_before_filter": 0,
                    "filtered": 0, "blocked": 0, "returned": 0,
                    "index_ok": False, "index_state": "missing",
                }
            raise StorageFailure() from None
        except sqlite3.Error:
            raise StorageFailure() from None

    # ---------------------------------------------------------------- index API
    def index_status(self):
        try:
            with self._snapshot():
                return self._index_status_unlocked()
        except NMLError:
            raise
        except sqlite3.Error:
            raise StorageFailure() from None

    def rebuild_index(self, *, actor: str = "local", idempotency_key: str):
        data = {"actor": actor}

        def op():
            # Derived tables can be recreated safely if missing/corrupt.
            # Use plain execute() statements (not executescript) so the
            # rebuild stays inside this single BEGIN IMMEDIATE transaction.
            expected_meta = _REQUIRED_TABLE_COLUMNS["index_meta"]
            expected_index = _REQUIRED_TABLE_COLUMNS["search_index"]
            for table, expected_cols in (("index_meta", expected_meta), ("search_index", expected_index)):
                exists = self.db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone()
                recreate = exists is None
                if exists is not None:
                    try:
                        cols = [r[1] for r in self.db.execute(f"PRAGMA table_info({table})").fetchall()]
                    except sqlite3.Error:
                        cols = []
                    if cols != expected_cols:
                        recreate = True
                if recreate:
                    self.db.execute(f"DROP TABLE IF EXISTS {table}")
                    if table == "index_meta":
                        self.db.execute(
                            "CREATE TABLE index_meta("
                            "singleton INTEGER PRIMARY KEY CHECK(singleton=1),"
                            "source_db_generation INTEGER NOT NULL,"
                            "built_at_ms INTEGER NOT NULL)"
                        )
                    else:
                        self.db.execute(
                            "CREATE TABLE search_index("
                            "card_id TEXT PRIMARY KEY,"
                            "revision INTEGER NOT NULL,"
                            "title TEXT NOT NULL,"
                            "search_text TEXT NOT NULL)"
                        )
            expected = self._index_expected_rows()
            now = _now()
            target_generation = self.db.execute(
                "SELECT db_generation FROM schema_meta WHERE singleton=1"
            ).fetchone()[0] + 1
            self.db.execute("DELETE FROM search_index")
            for card_id in sorted(expected):
                revision, title, text = expected[card_id]
                self.db.execute(
                    "INSERT INTO search_index(card_id,revision,title,search_text) VALUES(?,?,?,?)",
                    (card_id, revision, title, text),
                )
            self.db.execute(
                "INSERT INTO index_meta(singleton,source_db_generation,built_at_ms) VALUES(1,?,?) "
                "ON CONFLICT(singleton) DO UPDATE SET "
                "source_db_generation=excluded.source_db_generation,built_at_ms=excluded.built_at_ms",
                (target_generation, now),
            )
            return {
                "rebuilt": True,
                "indexed_cards": len(expected),
                "index_generation": target_generation,
                "db_generation": target_generation,
                "source_db_generation": target_generation,
                "built_at_ms": now,
                "schema_version": SCHEMA_VERSION,
            }

        return self._write("index.rebuild", data, idempotency_key, actor, op,
                           subject_type="index", subject_id="search_index")

    # ------------------------------------------------------------ pipeline runs
    _PIPELINE_RUN_COLUMNS = (
        "run_id,source_id,version_id,status,config_sha256,report_json,report_sha256,created_at_ms"
    )

    def _pipeline_run_dict(self, row) -> dict[str, Any]:
        if row is None:
            raise InvariantViolation()
        try:
            report = json.loads(row["report_json"])
            canonical = _canonical_json(report)
        except (ValueError, TypeError, NMLError):
            raise InvariantViolation() from None
        if not isinstance(report, dict) or canonical != row["report_json"]:
            raise InvariantViolation()
        if _digest(row["report_json"]) != row["report_sha256"]:
            raise InvariantViolation()
        return {
            "run_id": row["run_id"],
            "source_id": row["source_id"],
            "version_id": row["version_id"],
            "status": row["status"],
            "config_sha256": row["config_sha256"],
            "report": report,
            "report_sha256": row["report_sha256"],
            "created_at_ms": row["created_at_ms"],
        }

    def save_pipeline_run(self, run_id: str, source_id: str, version_id: str,
                          status: str, report: dict[str, Any], *,
                          config_sha256: str | None = None, actor: str = "local",
                          idempotency_key: str | None = None):
        """Persist one pipeline run record bound to an exact source version.

        ``status`` is one of ``completed``, ``completed_with_rejections``,
        ``failed``, ``dry_run``, ``blocked``, ``partial`` (``success``/
        ``error``/``ok`` are accepted aliases for thin orchestrators).
        ``report`` must be
        a JSON-safe object without raw text or host absolute paths; it is
        stored as canonical JSON with a digest.  Runs are insert-once: a
        retry with identical data (same or explicit idempotency key) returns
        the stored result with ``existing: True``; any differing data for an
        existing ``run_id`` or a reused key raises ``Conflict``.  When
        ``idempotency_key`` is omitted a deterministic key derived from
        ``run_id`` is used.
        """
        rid, sid, vid = self._id(run_id), self._id(source_id), self._id(version_id)
        if not isinstance(status, str) or status not in _PIPELINE_RUN_STATUSES:
            raise InvalidInput()
        if config_sha256 is not None:
            if not isinstance(config_sha256, str) or not _SHA.fullmatch(config_sha256):
                raise InvalidInput()
        if not isinstance(report, dict):
            raise InvalidInput()
        _check_report_tree(report)
        report_json = _canonical_json(report)
        if len(report_json) > _MAX_JSON_CHARS:
            raise InvalidInput()
        report_sha = _digest(report_json)
        if idempotency_key is None:
            if len(rid) <= 115:
                idempotency_key = "pipeline.run:" + rid
            else:
                idempotency_key = "pipeline.run:" + hashlib.sha256(rid.encode("utf-8")).hexdigest()[:32]
        data = {
            "run_id": rid,
            "source_id": sid,
            "version_id": vid,
            "status": status,
            "config_sha256": config_sha256,
            "report": report,
        }

        def op():
            existing = self.db.execute(
                f"SELECT {self._PIPELINE_RUN_COLUMNS} FROM pipeline_runs WHERE run_id=?",
                (rid,),
            ).fetchone()
            if existing is not None:
                if (existing["source_id"] == sid and existing["version_id"] == vid
                        and existing["status"] == status
                        and existing["config_sha256"] == config_sha256
                        and existing["report_json"] == report_json
                        and existing["report_sha256"] == report_sha):
                    result = self._pipeline_run_dict(existing)
                    result["existing"] = True
                    return result
                raise Conflict()
            version_row = self.db.execute(
                "SELECT 1 FROM source_versions WHERE source_id=? AND version_id=?",
                (sid, vid),
            ).fetchone()
            if version_row is None:
                raise NotFound()
            now = _now()
            self.db.execute(
                "INSERT INTO pipeline_runs(run_id,source_id,version_id,status,config_sha256,report_json,report_sha256,created_at_ms) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (rid, sid, vid, status, config_sha256, report_json, report_sha, now),
            )
            return {
                "run_id": rid,
                "source_id": sid,
                "version_id": vid,
                "status": status,
                "config_sha256": config_sha256,
                "report": json.loads(report_json),
                "report_sha256": report_sha,
                "created_at_ms": now,
                "existing": False,
            }

        return self._write("pipeline.run.save", data, idempotency_key, actor, op,
                           subject_type="pipeline_run", subject_id=rid)

    def get_pipeline_run(self, run_id: str):
        rid = self._id(run_id)
        try:
            with self._snapshot():
                row = self.db.execute(
                    f"SELECT {self._PIPELINE_RUN_COLUMNS} FROM pipeline_runs WHERE run_id=?",
                    (rid,),
                ).fetchone()
                if row is None:
                    raise NotFound()
                return self._pipeline_run_dict(row)
        except NMLError:
            raise
        except sqlite3.OperationalError as exc:
            text = str(exc).lower()
            if "no such table" in text or "no such column" in text:
                raise SchemaMismatch() from None
            raise StorageFailure() from None
        except sqlite3.Error:
            raise StorageFailure() from None

    def list_pipeline_runs(self, source_id: str | None = None, version_id: str | None = None):
        """List safe pipeline run summaries (metadata and digests, no report body)."""
        sid = None if source_id is None else self._id(source_id)
        vid = None if version_id is None else self._id(version_id)
        try:
            with self._snapshot():
                clauses: list[str] = []
                params: list[Any] = []
                if sid is not None:
                    clauses.append("source_id=?")
                    params.append(sid)
                if vid is not None:
                    clauses.append("version_id=?")
                    params.append(vid)
                sql = (
                    "SELECT run_id,source_id,version_id,status,config_sha256,report_sha256,created_at_ms "
                    "FROM pipeline_runs"
                )
                if clauses:
                    sql += " WHERE " + " AND ".join(clauses)
                sql += " ORDER BY created_at_ms,run_id"
                rows = self.db.execute(sql, params).fetchall()
                return [dict(row) for row in rows]
        except NMLError:
            raise
        except sqlite3.OperationalError as exc:
            text = str(exc).lower()
            if "no such table" in text or "no such column" in text:
                raise SchemaMismatch() from None
            raise StorageFailure() from None
        except sqlite3.Error:
            raise StorageFailure() from None

    # ------------------------------------------------------- collection API
    _COLLECTION_PROPOSAL_COLUMNS = (
        "proposal_id,url,title,snippet,domain,score,provider,status,created_at_ms,updated_at_ms"
    )
    _COLLECTION_APPROVAL_COLUMNS = (
        "a.proposal_id AS proposal_id,a.source_id AS source_id,"
        "a.approval_revision AS approval_revision,a.collection_path AS collection_path,"
        "a.access AS access,a.processing AS processing,a.raw_retention AS raw_retention,"
        "a.rights_basis AS rights_basis,a.reviewer AS reviewer,a.state AS state,"
        "a.failure_reason AS failure_reason,a.approved_at_ms AS approved_at_ms,"
        "a.updated_at_ms AS updated_at_ms,p.url AS url,p.title AS title,"
        "p.status AS proposal_status"
    )
    _COLLECTION_RUN_COLUMNS = (
        "run_id,command,proposal_id,collection_path,provider,execution_mode,"
        "upstream_version,status,target_status,failure_reason,warnings_json,"
        "report_json,report_sha256,created_at_ms"
    )

    def _proposal_id(self, value: Any) -> str:
        if not isinstance(value, str) or not _PROPOSAL_ID_RE.fullmatch(value):
            raise InvalidInput()
        return value

    def _snapshot_read(self, fn):
        try:
            with self._snapshot():
                return fn()
        except NMLError:
            raise
        except sqlite3.OperationalError as exc:
            text = str(exc).lower()
            if "no such table" in text or "no such column" in text:
                raise SchemaMismatch() from None
            raise StorageFailure() from None
        except sqlite3.Error:
            raise StorageFailure() from None

    def _collection_proposal_dict(self, row) -> dict[str, Any]:
        if row is None:
            raise InvariantViolation()
        proposal_id = row["proposal_id"]
        url = row["url"]
        title = row["title"]
        snippet = row["snippet"]
        domain = row["domain"]
        provider = row["provider"]
        status = row["status"]
        if not isinstance(proposal_id, str) or not _PROPOSAL_ID_RE.fullmatch(proposal_id):
            raise InvariantViolation()
        if status not in _COLLECTION_PROPOSAL_STATUSES:
            raise InvariantViolation()
        score = row["score"]
        if score is not None and not _is_finite_number(score):
            raise InvariantViolation()
        if not _is_int(row["created_at_ms"]) or not _is_int(row["updated_at_ms"]):
            raise InvariantViolation()
        try:
            if not isinstance(url, str) or _validate_collection_url(url) != url:
                raise InvariantViolation()
            if not isinstance(title, str) or _clean_text(title, max_len=_COLLECTION_MAX_TITLE) != title:
                raise InvariantViolation()
            if not isinstance(snippet, str) or _clean_collection_snippet(snippet) != snippet:
                raise InvariantViolation()
            if not isinstance(domain, str) or _clean_collection_domain(domain) != domain:
                raise InvariantViolation()
            if not isinstance(provider, str) or _validate_provider(provider) != provider:
                raise InvariantViolation()
        except NMLError:
            raise InvariantViolation() from None
        return {
            "proposal_id": proposal_id,
            "url": url,
            "title": title,
            "snippet": snippet,
            "domain": domain,
            "score": score,
            "provider": provider,
            "status": status,
            "created_at_ms": row["created_at_ms"],
            "updated_at_ms": row["updated_at_ms"],
        }

    def _collection_approval_dict(self, row) -> dict[str, Any]:
        if row is None:
            raise InvariantViolation()
        proposal_id = row["proposal_id"]
        source_id = row["source_id"]
        url = row["url"]
        title = row["title"]
        proposal_status = row["proposal_status"]
        state = row["state"]
        if not isinstance(proposal_id, str) or not _PROPOSAL_ID_RE.fullmatch(proposal_id):
            raise InvariantViolation()
        if not isinstance(source_id, str) or not _ID.fullmatch(source_id):
            raise InvariantViolation()
        if proposal_status not in _COLLECTION_PROPOSAL_STATUSES:
            raise InvariantViolation()
        if state not in _COLLECTION_APPROVAL_STATES:
            raise InvariantViolation()
        if row["collection_path"] not in _COLLECTION_PATHS:
            raise InvariantViolation()
        for key in ("access", "processing", "raw_retention"):
            if row[key] not in _COLLECTION_GRANT_VALUES:
                raise InvariantViolation()
        if not _is_int(row["approval_revision"]) or row["approval_revision"] < 1:
            raise InvariantViolation()
        if not _is_int(row["approved_at_ms"]) or not _is_int(row["updated_at_ms"]):
            raise InvariantViolation()
        failure_reason = row["failure_reason"]
        if state == "reapproval_required":
            if not isinstance(failure_reason, str) or not failure_reason:
                raise InvariantViolation()
        elif failure_reason is not None:
            raise InvariantViolation()
        try:
            if not isinstance(url, str) or _validate_collection_url(url) != url:
                raise InvariantViolation()
            if not isinstance(title, str) or _clean_text(title, max_len=_COLLECTION_MAX_TITLE) != title:
                raise InvariantViolation()
            if not isinstance(row["rights_basis"], str) or (
                _clean_safe_text(row["rights_basis"], max_len=_COLLECTION_MAX_RIGHTS_BASIS)
                != row["rights_basis"]
            ):
                raise InvariantViolation()
            if not isinstance(row["reviewer"], str) or (
                _clean_safe_text(row["reviewer"], max_len=_COLLECTION_MAX_REVIEWER)
                != row["reviewer"]
            ):
                raise InvariantViolation()
            if failure_reason is not None and (
                _clean_safe_text(failure_reason, max_len=_COLLECTION_MAX_REASON)
                != failure_reason
            ):
                raise InvariantViolation()
        except NMLError:
            raise InvariantViolation() from None
        return {
            "proposal_id": proposal_id,
            "source_id": source_id,
            "url": url,
            "title": title,
            "approval_revision": row["approval_revision"],
            "path": row["collection_path"],
            "collection_path": row["collection_path"],
            "access": row["access"],
            "processing": row["processing"],
            "raw_retention": row["raw_retention"],
            "rights_basis": row["rights_basis"],
            "reviewer": row["reviewer"],
            "state": state,
            "failure_reason": failure_reason,
            "approved_at_ms": row["approved_at_ms"],
            "updated_at_ms": row["updated_at_ms"],
            "proposal_status": proposal_status,
        }

    def _collection_run_fields(self, report: Any) -> dict[str, Any]:
        """Validate and derive the stored columns of one collection run report."""
        if not isinstance(report, dict):
            raise InvalidInput()
        _check_report_tree(report)
        report_json = _canonical_json(report)
        if len(report_json) > _MAX_JSON_CHARS:
            raise InvalidInput()
        command = report.get("command")
        if not isinstance(command, str) or command not in _COLLECTION_RUN_COMMANDS:
            raise InvalidInput()
        status = _validate_run_status(report.get("status"))
        proposal_raw = report.get("proposal_id")
        proposal_id = None if proposal_raw is None else self._proposal_id(proposal_raw)
        path_raw = report.get("collection_path")
        if path_raw is None:
            collection_path = None
        elif isinstance(path_raw, str) and path_raw in _COLLECTION_PATHS:
            collection_path = path_raw
        else:
            raise InvalidInput()
        provider_raw = report.get("provider")
        provider = None if provider_raw is None else _validate_provider(provider_raw)
        execution_raw = report.get("execution_mode")
        if execution_raw is None:
            execution_mode = None
        else:
            execution_mode = _clean_safe_text(execution_raw, max_len=128)
        upstream_raw = report.get("upstream_version")
        if upstream_raw is None:
            upstream_version = None
        else:
            upstream_version = _clean_safe_text(upstream_raw, max_len=256)
        target_raw = report.get("target_status")
        if target_raw is None:
            target_status = None
        elif _is_int(target_raw) and _SQLITE_MIN_INT <= target_raw <= _SQLITE_MAX_INT:
            target_status = target_raw
        else:
            raise InvalidInput()
        failure_raw = report.get("failure_reason")
        if failure_raw is None:
            failure_reason = None
        else:
            failure_reason = _clean_safe_text(failure_raw, max_len=_COLLECTION_MAX_REASON)
        warnings_raw = report.get("warnings", [])
        if not isinstance(warnings_raw, list):
            raise InvalidInput()
        warnings = self._normalize_list_field(warnings_raw, max_items=200, max_len=4000)
        warnings_json = _canonical_json(warnings)
        if len(warnings_json) > _MAX_JSON_CHARS:
            raise InvalidInput()
        return {
            "command": command,
            "status": status,
            "proposal_id": proposal_id,
            "collection_path": collection_path,
            "provider": provider,
            "execution_mode": execution_mode,
            "upstream_version": upstream_version,
            "target_status": target_status,
            "failure_reason": failure_reason,
            "warnings": warnings,
            "warnings_json": warnings_json,
            "report_json": report_json,
            "report_sha256": _digest(report_json),
        }

    def _collection_run_dict(self, row) -> dict[str, Any]:
        if row is None:
            raise InvariantViolation()
        run_id = row["run_id"]
        if not isinstance(run_id, str) or not (1 <= len(run_id) <= 128):
            raise InvariantViolation()
        report_json = row["report_json"]
        warnings_json = row["warnings_json"]
        report_sha = row["report_sha256"]
        if not isinstance(report_json, str) or not isinstance(warnings_json, str):
            raise InvariantViolation()
        if len(report_json) > _MAX_JSON_CHARS or len(warnings_json) > _MAX_JSON_CHARS:
            raise InvariantViolation()
        if not isinstance(report_sha, str) or not _SHA.fullmatch(report_sha):
            raise InvariantViolation()
        if _digest(report_json) != report_sha:
            raise InvariantViolation()
        try:
            report = json.loads(report_json)
            warnings = json.loads(warnings_json)
            canonical = _canonical_json(report)
            warnings_canonical = _canonical_json(warnings)
        except (ValueError, TypeError, NMLError):
            raise InvariantViolation() from None
        if not isinstance(report, dict) or canonical != report_json:
            raise InvariantViolation()
        if not isinstance(warnings, list) or warnings_canonical != warnings_json:
            raise InvariantViolation()
        try:
            fields = self._collection_run_fields(report)
        except NMLError:
            raise InvariantViolation() from None
        for key in (
            "command", "status", "proposal_id", "collection_path", "provider",
            "execution_mode", "upstream_version", "target_status", "failure_reason",
            "warnings_json", "report_json", "report_sha256",
        ):
            if row[key] != fields[key]:
                raise InvariantViolation()
        if not _is_int(row["created_at_ms"]):
            raise InvariantViolation()
        return {
            "run_id": run_id,
            "command": fields["command"],
            "proposal_id": fields["proposal_id"],
            "collection_path": fields["collection_path"],
            "provider": fields["provider"],
            "execution_mode": fields["execution_mode"],
            "upstream_version": fields["upstream_version"],
            "status": fields["status"],
            "target_status": fields["target_status"],
            "failure_reason": fields["failure_reason"],
            "warnings": fields["warnings"],
            "report": report,
            "report_sha256": report_sha,
            "created_at_ms": row["created_at_ms"],
        }

    # proposals
    def create_collection_proposal(self, proposal_id: str, url: str, title: str, snippet: str,
                                   domain: str, score: float | int | None, provider: str, *,
                                   actor: str = "local", idempotency_key: str) -> dict[str, Any]:
        pid = self._proposal_id(proposal_id)
        clean_url = _validate_collection_url(url)
        clean_title = _clean_text(title, max_len=_COLLECTION_MAX_TITLE)
        clean_snippet = _clean_collection_snippet(snippet)
        clean_domain = _clean_collection_domain(domain)
        clean_score = _collection_score(score)
        clean_provider = _validate_provider(provider)
        data = {
            "proposal_id": pid,
            "url": clean_url,
            "title": clean_title,
            "snippet": clean_snippet,
            "domain": clean_domain,
            "score": clean_score,
            "provider": clean_provider,
        }

        def op():
            existing = self.db.execute(
                f"SELECT {self._COLLECTION_PROPOSAL_COLUMNS} FROM collection_proposals "
                "WHERE proposal_id=?",
                (pid,),
            ).fetchone()
            if existing is not None:
                stored_score = existing["score"]
                same_score = (
                    (stored_score is None and clean_score is None)
                    or (stored_score is not None and clean_score is not None
                        and float(stored_score) == clean_score)
                )
                if (existing["url"] != clean_url
                        or existing["title"] != clean_title
                        or existing["snippet"] != clean_snippet
                        or existing["domain"] != clean_domain
                        or existing["provider"] != clean_provider
                        or not same_score):
                    raise Conflict()
                result = self._collection_proposal_dict(existing)
                result["existing"] = True
                return result
            same_url = self.db.execute(
                "SELECT proposal_id FROM collection_proposals WHERE url=?", (clean_url,)
            ).fetchone()
            if same_url is not None:
                raise Conflict()
            # The approval source_id is derived as proposal_id.lower(), so two
            # proposal ids differing only by case would alias one source.
            alias = self.db.execute(
                "SELECT proposal_id FROM collection_proposals WHERE lower(proposal_id)=?",
                (pid.lower(),),
            ).fetchone()
            if alias is not None:
                raise Conflict()
            now = _now()
            self.db.execute(
                "INSERT INTO collection_proposals(proposal_id,url,title,snippet,domain,score,"
                "provider,status,created_at_ms,updated_at_ms) VALUES(?,?,?,?,?,?,?,'pending',?,?)",
                (pid, clean_url, clean_title, clean_snippet, clean_domain, clean_score,
                 clean_provider, now, now),
            )
            row = self.db.execute(
                f"SELECT {self._COLLECTION_PROPOSAL_COLUMNS} FROM collection_proposals "
                "WHERE proposal_id=?",
                (pid,),
            ).fetchone()
            result = self._collection_proposal_dict(row)
            result["existing"] = False
            return result

        return self._write("collection.proposal.create", data, idempotency_key, actor, op,
                           subject_type="collection_proposal", subject_id=pid)

    def get_collection_proposal(self, proposal_id: str) -> dict[str, Any]:
        pid = self._proposal_id(proposal_id)

        def read():
            row = self.db.execute(
                f"SELECT {self._COLLECTION_PROPOSAL_COLUMNS} FROM collection_proposals "
                "WHERE proposal_id=?",
                (pid,),
            ).fetchone()
            if row is None:
                raise NotFound()
            return self._collection_proposal_dict(row)

        return self._snapshot_read(read)

    def list_collection_proposals(self) -> list[dict[str, Any]]:
        def read():
            rows = self.db.execute(
                f"SELECT {self._COLLECTION_PROPOSAL_COLUMNS} FROM collection_proposals "
                "ORDER BY created_at_ms,proposal_id"
            ).fetchall()
            return [self._collection_proposal_dict(row) for row in rows]

        return self._snapshot_read(read)

    # approvals
    def approve_collection(self, proposal_id: str, *, path: str, access: str, processing: str,
                           raw_retention: str, rights_basis: str, reviewer: str,
                           actor: str = "local", idempotency_key: str) -> dict[str, Any]:
        pid = self._proposal_id(proposal_id)
        if not isinstance(path, str) or path not in _COLLECTION_PATHS:
            raise InvalidInput()
        for value in (access, processing, raw_retention):
            if not isinstance(value, str) or value not in _COLLECTION_GRANT_VALUES:
                raise InvalidInput()
        clean_rights = _clean_safe_text(rights_basis, max_len=_COLLECTION_MAX_RIGHTS_BASIS)
        clean_reviewer = _clean_safe_text(reviewer, max_len=_COLLECTION_MAX_REVIEWER)
        source_id = self._id(pid.lower())
        data = {
            "proposal_id": pid,
            "path": path,
            "access": access,
            "processing": processing,
            "raw_retention": raw_retention,
            "rights_basis": clean_rights,
            "reviewer": clean_reviewer,
        }

        def op():
            proposal = self.db.execute(
                "SELECT proposal_id,url,title,domain FROM collection_proposals WHERE proposal_id=?",
                (pid,),
            ).fetchone()
            if proposal is None:
                raise NotFound()
            now = _now()
            source = self.db.execute(
                "SELECT lifecycle,title FROM sources WHERE source_id=?", (source_id,)
            ).fetchone()
            if source is None:
                source_title = (proposal["title"] or "").strip()[:512]
                if not source_title:
                    source_title = (proposal["domain"] or proposal["url"] or source_id).strip()[:512]
                if not source_title:
                    source_title = source_id
                self.db.execute(
                    "INSERT INTO sources(source_id,title,lifecycle,auth_revision,created_at_ms,updated_at_ms) "
                    "VALUES(?,?,'active',0,?,?)",
                    (source_id, source_title, now, now),
                )
            elif source["lifecycle"] != "active":
                raise Conflict()
            grant = self.db.execute(
                "SELECT granted,grant_revision FROM source_grants "
                "WHERE source_id=? AND principal=?",
                (source_id, actor),
            ).fetchone()
            if grant is None:
                self.db.execute(
                    "INSERT INTO source_grants(source_id,principal,granted,grant_revision,changed_at_ms) "
                    "VALUES(?,?,1,1,?)",
                    (source_id, actor, now),
                )
                self.db.execute(
                    "UPDATE sources SET auth_revision=auth_revision+1,updated_at_ms=? "
                    "WHERE source_id=?",
                    (now, source_id),
                )
            elif grant["granted"] != 1:
                self.db.execute(
                    "UPDATE source_grants SET granted=1,grant_revision=grant_revision+1,"
                    "changed_at_ms=? WHERE source_id=? AND principal=?",
                    (now, source_id, actor),
                )
                self.db.execute(
                    "UPDATE sources SET auth_revision=auth_revision+1,updated_at_ms=? "
                    "WHERE source_id=?",
                    (now, source_id),
                )
            existing = self.db.execute(
                "SELECT approval_revision,state FROM collection_approvals WHERE proposal_id=?",
                (pid,),
            ).fetchone()
            if existing is None:
                revision = 1
                self.db.execute(
                    "INSERT INTO collection_approvals(proposal_id,source_id,approval_revision,"
                    "collection_path,access,processing,raw_retention,rights_basis,reviewer,"
                    "state,failure_reason,approved_at_ms,updated_at_ms) "
                    "VALUES(?,?,?,?,?,?,?,?,?,'approved',NULL,?,?)",
                    (pid, source_id, revision, path, access, processing, raw_retention,
                     clean_rights, clean_reviewer, now, now),
                )
            else:
                old_revision = existing["approval_revision"]
                if not _is_int(old_revision) or old_revision < 1:
                    raise InvariantViolation()
                revision = old_revision + 1
                self.db.execute(
                    "UPDATE collection_approvals SET source_id=?,approval_revision=?,"
                    "collection_path=?,access=?,processing=?,raw_retention=?,rights_basis=?,"
                    "reviewer=?,state='approved',failure_reason=NULL,approved_at_ms=?,"
                    "updated_at_ms=? WHERE proposal_id=?",
                    (source_id, revision, path, access, processing, raw_retention,
                     clean_rights, clean_reviewer, now, now, pid),
                )
            self.db.execute(
                "UPDATE collection_proposals SET status='approved',updated_at_ms=? "
                "WHERE proposal_id=?",
                (now, pid),
            )
            row = self.db.execute(
                f"SELECT {self._COLLECTION_APPROVAL_COLUMNS} FROM collection_approvals a "
                "JOIN collection_proposals p ON p.proposal_id=a.proposal_id "
                "WHERE a.proposal_id=?",
                (pid,),
            ).fetchone()
            return self._collection_approval_dict(row)

        return self._write("collection.approve", data, idempotency_key, actor, op,
                           subject_type="collection_approval", subject_id=pid)

    def get_collection_approval(self, proposal_id: str) -> dict[str, Any]:
        pid = self._proposal_id(proposal_id)

        def read():
            row = self.db.execute(
                f"SELECT {self._COLLECTION_APPROVAL_COLUMNS} FROM collection_approvals a "
                "JOIN collection_proposals p ON p.proposal_id=a.proposal_id "
                "WHERE a.proposal_id=?",
                (pid,),
            ).fetchone()
            if row is None:
                raise NotFound()
            return self._collection_approval_dict(row)

        return self._snapshot_read(read)

    def get_collection_watermark(self, proposal_id: str) -> dict[str, Any] | None:
        pid = self._proposal_id(proposal_id)
        def read():
            row = self.db.execute("SELECT * FROM collection_watermarks WHERE proposal_id=?", (pid,)).fetchone()
            if row is None:
                return None
            value = dict(row)
            if (not _is_int(value["approval_revision"]) or value["approval_revision"] < 1
                    or (value["last_content_sha256"] is not None and not _SHA.fullmatch(value["last_content_sha256"]))):
                raise InvariantViolation()
            return value
        return self._snapshot_read(read)

    def set_collection_watermark(self, proposal_id: str, *, source_id: str, url: str,
                                 approval_revision: int, status: str, checked_at_ms: int,
                                 success_at_ms: int | None = None, content_sha256: str | None = None,
                                 version_id: str | None = None, failure_reason: str | None = None) -> None:
        pid = self._proposal_id(proposal_id)
        clean_source = self._id(source_id)
        clean_url = _validate_collection_url(url)
        if not _is_int(approval_revision) or approval_revision < 1:
            raise InvalidInput()
        if not _is_int(checked_at_ms) or (success_at_ms is not None and not _is_int(success_at_ms)):
            raise InvalidInput()
        if version_id is not None:
            version_id = self._id(version_id)
        if failure_reason is not None:
            failure_reason = _clean_safe_text(failure_reason, max_len=_COLLECTION_MAX_REASON)
        if status not in ("success", "unchanged", "failed", "reapproval_required"):
            raise InvalidInput()
        if content_sha256 is not None and not _SHA.fullmatch(content_sha256):
            raise InvalidInput()
        def op():
            prior = self.db.execute("SELECT last_success_at_ms,last_content_sha256,last_version_id FROM collection_watermarks WHERE proposal_id=?", (pid,)).fetchone()
            self.db.execute("INSERT INTO collection_watermarks VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(proposal_id) DO UPDATE SET source_id=excluded.source_id,url=excluded.url,approval_revision=excluded.approval_revision,last_checked_at_ms=excluded.last_checked_at_ms,last_success_at_ms=COALESCE(excluded.last_success_at_ms,collection_watermarks.last_success_at_ms),last_content_sha256=COALESCE(excluded.last_content_sha256,collection_watermarks.last_content_sha256),last_version_id=COALESCE(excluded.last_version_id,collection_watermarks.last_version_id),last_status=excluded.last_status,last_failure_reason=excluded.last_failure_reason,updated_at_ms=excluded.updated_at_ms",
                (pid, clean_source, clean_url, approval_revision, checked_at_ms, success_at_ms if success_at_ms is not None else (prior[0] if prior else None), content_sha256 if content_sha256 is not None else (prior[1] if prior else None), version_id if version_id is not None else (prior[2] if prior else None), status, failure_reason, checked_at_ms))
        self._write("collection.watermark", {"proposal_id": pid, "status": status}, "wm-" + uuid.uuid4().hex, "local", op, subject_type="collection_proposal", subject_id=pid)

    def collection_sync_lock(self, owner: str, *, ttl_ms: int = 300000) -> bool:
        now = _now()
        def op():
            self.db.execute("DELETE FROM collection_sync_locks WHERE name='sync' AND expires_at_ms<=?", (now,))
            cur = self.db.execute("INSERT OR IGNORE INTO collection_sync_locks VALUES('sync',?,?,?)", (owner, now, now + ttl_ms))
            return cur.rowcount == 1
        return self._write("collection.sync.lock", {"owner": owner}, "lock-" + uuid.uuid4().hex, "local", op, subject_type="collection_sync", subject_id="sync")

    def release_collection_sync_lock(self, owner: str) -> None:
        def op(): self.db.execute("DELETE FROM collection_sync_locks WHERE name='sync' AND owner=?", (owner,))
        self._write("collection.sync.unlock", {"owner": owner}, "unlock-" + uuid.uuid4().hex, "local", op, subject_type="collection_sync", subject_id="sync")

    def mark_collection_reapproval(self, proposal_id: str, failure_reason: str, *,
                                   actor: str = "local", idempotency_key: str) -> dict[str, Any]:
        pid = self._proposal_id(proposal_id)
        clean_reason = _clean_safe_text(failure_reason, max_len=_COLLECTION_MAX_REASON)
        data = {"proposal_id": pid, "failure_reason": clean_reason}

        def op():
            approval = self.db.execute(
                "SELECT state FROM collection_approvals WHERE proposal_id=?", (pid,)
            ).fetchone()
            if approval is None:
                raise NotFound()
            if approval["state"] not in ("approved", "reapproval_required"):
                raise Conflict()
            now = _now()
            self.db.execute(
                "UPDATE collection_approvals SET state='reapproval_required',"
                "failure_reason=?,updated_at_ms=? WHERE proposal_id=?",
                (clean_reason, now, pid),
            )
            row = self.db.execute(
                f"SELECT {self._COLLECTION_APPROVAL_COLUMNS} FROM collection_approvals a "
                "JOIN collection_proposals p ON p.proposal_id=a.proposal_id "
                "WHERE a.proposal_id=?",
                (pid,),
            ).fetchone()
            return self._collection_approval_dict(row)

        return self._write("collection.reapproval", data, idempotency_key, actor, op,
                           subject_type="collection_approval", subject_id=pid)

    # runs
    def save_collection_run(self, run_id: str, report: dict[str, Any], *,
                            actor: str = "local", idempotency_key: str) -> dict[str, Any]:
        rid = self._id(run_id)
        if not isinstance(report, dict):
            raise InvalidInput()
        fields = self._collection_run_fields(report)
        command = fields["command"]
        proposal_id = fields["proposal_id"]
        collection_path = fields["collection_path"]
        provider = fields["provider"]
        execution_mode = fields["execution_mode"]
        upstream_version = fields["upstream_version"]
        status = fields["status"]
        target_status = fields["target_status"]
        failure_reason = fields["failure_reason"]
        warnings_json = fields["warnings_json"]
        report_json = fields["report_json"]
        report_sha = fields["report_sha256"]
        data = {"run_id": rid, "report": report}

        def op():
            existing = self.db.execute(
                f"SELECT {self._COLLECTION_RUN_COLUMNS} FROM collection_runs WHERE run_id=?",
                (rid,),
            ).fetchone()
            if existing is not None:
                same = (
                    existing["command"] == command
                    and existing["proposal_id"] == proposal_id
                    and existing["collection_path"] == collection_path
                    and existing["provider"] == provider
                    and existing["execution_mode"] == execution_mode
                    and existing["upstream_version"] == upstream_version
                    and existing["status"] == status
                    and existing["target_status"] == target_status
                    and existing["failure_reason"] == failure_reason
                    and existing["warnings_json"] == warnings_json
                    and existing["report_json"] == report_json
                    and existing["report_sha256"] == report_sha
                )
                if not same:
                    raise Conflict()
                result = self._collection_run_dict(existing)
                result["existing"] = True
                return result
            now = _now()
            self.db.execute(
                "INSERT INTO collection_runs(run_id,command,proposal_id,collection_path,provider,"
                "execution_mode,upstream_version,status,target_status,failure_reason,warnings_json,"
                "report_json,report_sha256,created_at_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, command, proposal_id, collection_path, provider, execution_mode,
                 upstream_version, status, target_status, failure_reason, warnings_json,
                 report_json, report_sha, now),
            )
            row = self.db.execute(
                f"SELECT {self._COLLECTION_RUN_COLUMNS} FROM collection_runs WHERE run_id=?",
                (rid,),
            ).fetchone()
            result = self._collection_run_dict(row)
            result["existing"] = False
            return result

        return self._write("collection.run.save", data, idempotency_key, actor, op,
                           subject_type="collection_run", subject_id=rid)

    def get_collection_run(self, run_id: str) -> dict[str, Any]:
        rid = self._id(run_id)

        def read():
            row = self.db.execute(
                f"SELECT {self._COLLECTION_RUN_COLUMNS} FROM collection_runs WHERE run_id=?",
                (rid,),
            ).fetchone()
            if row is None:
                raise NotFound()
            return self._collection_run_dict(row)

        return self._snapshot_read(read)

    def list_collection_runs(self, *, proposal_id: str | None = None) -> list[dict[str, Any]]:
        pid = None if proposal_id is None else self._proposal_id(proposal_id)

        def read():
            if pid is None:
                rows = self.db.execute(
                    f"SELECT {self._COLLECTION_RUN_COLUMNS} FROM collection_runs "
                    "ORDER BY created_at_ms,rowid"
                ).fetchall()
            else:
                rows = self.db.execute(
                    f"SELECT {self._COLLECTION_RUN_COLUMNS} FROM collection_runs "
                    "WHERE proposal_id=? ORDER BY created_at_ms,rowid",
                    (pid,),
                ).fetchall()
            return [self._collection_run_dict(row) for row in rows]

        return self._snapshot_read(read)

    # provider usage
    def get_provider_usage(self, provider: str, period: str) -> int:
        clean_provider = _validate_provider(provider)
        clean_period = _validate_period(period)

        def read():
            row = self.db.execute(
                "SELECT credits FROM provider_usage WHERE provider=? AND period=?",
                (clean_provider, clean_period),
            ).fetchone()
            if row is None:
                return 0
            credits = row["credits"]
            if not _is_int(credits) or credits < 0:
                raise InvariantViolation()
            return credits

        return self._snapshot_read(read)

    def add_provider_usage(self, provider: str, period: str, credits: int, *,
                           actor: str = "local", idempotency_key: str) -> dict[str, Any]:
        clean_provider = _validate_provider(provider)
        clean_period = _validate_period(period)
        if not _is_int(credits) or credits < 0 or credits > _SQLITE_MAX_INT:
            raise InvalidInput()
        data = {"provider": clean_provider, "period": clean_period, "credits": credits}

        def op():
            row = self.db.execute(
                "SELECT credits FROM provider_usage WHERE provider=? AND period=?",
                (clean_provider, clean_period),
            ).fetchone()
            old = 0 if row is None else row["credits"]
            if not _is_int(old) or old < 0:
                raise InvariantViolation()
            new_total = old + credits
            if new_total > _SQLITE_MAX_INT:
                raise InvalidInput()
            now = _now()
            self.db.execute(
                "INSERT INTO provider_usage(provider,period,credits,updated_at_ms) "
                "VALUES(?,?,?,?) ON CONFLICT(provider,period) DO UPDATE SET "
                "credits=excluded.credits,updated_at_ms=excluded.updated_at_ms",
                (clean_provider, clean_period, new_total, now),
            )
            return {
                "provider": clean_provider,
                "period": clean_period,
                "credits": new_total,
            }

        return self._write("provider_usage.add", data, idempotency_key, actor, op,
                           subject_type="provider_usage",
                           subject_id=f"{clean_provider}:{clean_period}")

    # -------------------------------------------------------------- audit/status
    def list_events(self, *, limit: int = 100, event_type: str | None = None,
                    subject_type: str | None = None, subject_id: str | None = None):
        if not _is_int(limit) or limit < 1 or limit > 10_000:
            raise InvalidInput()
        for value in (event_type, subject_type):
            if value is not None and (not isinstance(value, str) or not value or len(value) > 128):
                raise InvalidInput()
        if subject_id is not None:
            subject_id = self._id(subject_id)
        try:
            with self._snapshot():
                sql = ("SELECT event_seq,event_id,event_type,subject_type,subject_id,payload_json,created_at_ms "
                       "FROM events")
                clauses = []
                params: list[Any] = []
                if event_type is not None:
                    clauses.append("event_type=?")
                    params.append(event_type)
                if subject_type is not None:
                    clauses.append("subject_type=?")
                    params.append(subject_type)
                if subject_id is not None:
                    clauses.append("subject_id=?")
                    params.append(subject_id)
                if clauses:
                    sql += " WHERE " + " AND ".join(clauses)
                sql += " ORDER BY event_seq LIMIT ?"
                params.append(limit)
                rows = self.db.execute(sql, params).fetchall()
                out = []
                for row in rows:
                    try:
                        payload = json.loads(row["payload_json"])
                    except (ValueError, TypeError):
                        raise InvariantViolation() from None
                    out.append({
                        "event_seq": row["event_seq"],
                        "event_id": row["event_id"],
                        "event_type": row["event_type"],
                        "subject_type": row["subject_type"],
                        "subject_id": row["subject_id"],
                        "payload": payload,
                        "created_at_ms": row["created_at_ms"],
                    })
                return out
        except NMLError:
            raise
        except sqlite3.Error:
            raise StorageFailure() from None

    def status(self):
        try:
            meta = self.db.execute(
                "SELECT schema_version,db_generation FROM schema_meta WHERE singleton=1"
            ).fetchone()
            if meta is None:
                raise SchemaMismatch()
            return {
                "schema_version": SCHEMA_VERSION,
                "generation": meta["db_generation"],
                "journal_mode": self.db.execute("PRAGMA journal_mode").fetchone()[0],
                "foreign_keys": self.db.execute("PRAGMA foreign_keys").fetchone()[0],
            }
        except NMLError:
            raise
        except sqlite3.Error:
            raise StorageFailure() from None

    def doctor(self):
        issues: list[str] = []
        warnings: list[str] = []

        def add_issue(code: str) -> None:
            if code not in issues:
                issues.append(code)

        def add_warning(code: str) -> None:
            if code not in warnings:
                warnings.append(code)

        status_info = {
            "schema_version": SCHEMA_VERSION,
            "generation": None,
            "journal_mode": None,
            "foreign_keys": None,
        }
        index_info: dict[str, Any] = {"ok": False, "state": "missing"}
        try:
            # doctor stays a read-only reporter: it must run even when a
            # protection trigger is missing so it can report schema_triggers.
            with self._snapshot(validate_triggers=False):
                try:
                    integrity = self.db.execute("PRAGMA integrity_check").fetchall()
                    if [tuple(r) for r in integrity] != [("ok",)]:
                        add_issue("integrity_check")
                except sqlite3.Error:
                    add_issue("integrity_check")
                try:
                    if self.db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                        add_issue("foreign_key_check")
                except sqlite3.Error:
                    add_issue("foreign_key_check")

                tables = {
                    row[0] for row in self.db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                schema_ok = True
                for table, columns in _REQUIRED_TABLE_COLUMNS.items():
                    if table not in tables:
                        add_issue("schema_tables")
                        schema_ok = False
                        continue
                    try:
                        actual_cols = [r[1] for r in self.db.execute(f"PRAGMA table_info({table})").fetchall()]
                    except sqlite3.Error:
                        actual_cols = []
                    if actual_cols != columns:
                        add_issue("schema_tables")
                        schema_ok = False
                # Same normalized definition check used by open/runtime
                # gates: missing or weakened/altered triggers are reported.
                try:
                    self._validate_required_triggers()
                except SchemaMismatch:
                    add_issue("schema_triggers")
                indexes = {
                    row[0] for row in self.db.execute(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    ).fetchall()
                }
                if "one_current_approval_per_card" not in indexes:
                    add_issue("schema_index")

                try:
                    meta = self.db.execute(
                        "SELECT schema_version,db_generation,created_at_ms FROM schema_meta WHERE singleton=1"
                    ).fetchone()
                except sqlite3.Error:
                    meta = None
                if meta is None:
                    add_issue("schema_meta")
                else:
                    if meta["schema_version"] != SCHEMA_VERSION:
                        add_issue("schema_version")
                    if not _is_int(meta["db_generation"]) or meta["db_generation"] < 0:
                        add_issue("schema_meta")
                    else:
                        status_info["generation"] = meta["db_generation"]
                    if not _is_int(meta["created_at_ms"]):
                        add_issue("schema_meta")

                if "sources" in tables and "source_grants" in tables:
                    try:
                        for row in self.db.execute(
                            "SELECT source_id,title,lifecycle,auth_revision,created_at_ms,updated_at_ms FROM sources"
                        ).fetchall():
                            if row["lifecycle"] not in ("active", "revoked", "archived"):
                                add_issue("source_state")
                            if not _is_int(row["auth_revision"]) or row["auth_revision"] < 0:
                                add_issue("source_state")
                            if not isinstance(row["title"], str) or not row["title"]:
                                add_issue("source_state")
                            if not _is_int(row["created_at_ms"]) or not _is_int(row["updated_at_ms"]):
                                add_issue("source_state")
                        for row in self.db.execute(
                            "SELECT source_id,principal,granted,grant_revision,changed_at_ms FROM source_grants"
                        ).fetchall():
                            if row["granted"] not in (0, 1) or not _is_int(row["grant_revision"]) or row["grant_revision"] < 1:
                                add_issue("grant_state")
                            if not _is_int(row["changed_at_ms"]):
                                add_issue("grant_state")
                            if self.db.execute(
                                "SELECT 1 FROM sources WHERE source_id=?", (row["source_id"],)
                            ).fetchone() is None:
                                add_issue("orphan_grant")
                    except sqlite3.Error:
                        add_issue("storage_error")

                if "source_versions" in tables:
                    try:
                        for row in self.db.execute(
                            "SELECT source_id,COUNT(*) AS n,MIN(version_order) AS mn,"
                            "MAX(version_order) AS mx,COUNT(DISTINCT version_order) AS d "
                            "FROM source_versions GROUP BY source_id"
                        ).fetchall():
                            if row["n"] != row["mx"] or row["mn"] != 1 or row["d"] != row["n"]:
                                add_issue("version_sequence")
                        for row in self.db.execute(
                            "SELECT source_id,version_id,version_order,source_ref,content_sha256 "
                            "FROM source_versions"
                        ).fetchall():
                            if not _is_int(row["version_order"]) or row["version_order"] < 1:
                                add_issue("version_sequence")
                            if not isinstance(row["content_sha256"], str) or not _SHA.fullmatch(row["content_sha256"]):
                                add_issue("version_digest")
                            if row["source_id"] not in {
                                r[0] for r in self.db.execute("SELECT source_id FROM sources").fetchall()
                            }:
                                add_issue("orphan_version")
                    except sqlite3.Error:
                        add_issue("storage_error")

                if "source_contents" in tables and "source_anchors" in tables:
                    try:
                        version_shas = {
                            (r["source_id"], r["version_id"]): r["content_sha256"]
                            for r in self.db.execute(
                                "SELECT source_id,version_id,content_sha256 FROM source_versions"
                            ).fetchall()
                        }
                        content_rows: dict[tuple[str, str], Any] = {}
                        for row in self.db.execute(
                            "SELECT source_id,version_id,raw_retention,normalized_text,"
                            "normalized_sha256,created_at_ms FROM source_contents"
                        ).fetchall():
                            key = (row["source_id"], row["version_id"])
                            content_rows[key] = row
                            version_sha = version_shas.get(key)
                            if version_sha is None:
                                add_issue("source_content")
                                continue
                            if row["raw_retention"] not in _RAW_RETENTIONS:
                                add_issue("source_content")
                                continue
                            if (not isinstance(row["normalized_sha256"], str)
                                    or row["normalized_sha256"] != version_sha):
                                add_issue("source_content")
                            if not _is_int(row["created_at_ms"]):
                                add_issue("source_content")
                            if row["raw_retention"] == "denied":
                                if row["normalized_text"] is not None:
                                    add_issue("source_content")
                            else:
                                stored_text = row["normalized_text"]
                                if not isinstance(stored_text, str):
                                    add_issue("source_content")
                                else:
                                    try:
                                        normalized_again, _paras = _normalize_source_text(stored_text)
                                        if normalized_again != stored_text or _digest(stored_text) != version_sha:
                                            add_issue("source_content")
                                    except NMLError:
                                        add_issue("source_content")
                        anchors_by_key: dict[tuple[str, str], list[Any]] = {}
                        for row in self.db.execute(
                            "SELECT source_id,version_id,anchor,paragraph_index,paragraph_sha256 "
                            "FROM source_anchors ORDER BY source_id,version_id,paragraph_index"
                        ).fetchall():
                            key = (row["source_id"], row["version_id"])
                            anchors_by_key.setdefault(key, []).append(row)
                            if key not in version_shas:
                                add_issue("source_anchors")
                        for key, rows in anchors_by_key.items():
                            if key not in content_rows:
                                add_issue("source_anchors")
                                continue
                            content_row = content_rows[key]
                            paragraphs: list[str] | None = None
                            if (content_row["raw_retention"] == "allowed"
                                    and isinstance(content_row["normalized_text"], str)):
                                try:
                                    _norm, paragraphs = _normalize_source_text(content_row["normalized_text"])
                                except NMLError:
                                    paragraphs = None
                            if paragraphs is not None and len(rows) != len(paragraphs):
                                add_issue("source_anchors")
                            for idx, row in enumerate(rows):
                                if row["anchor"] != f"p{idx + 1:04d}" or row["paragraph_index"] != idx:
                                    add_issue("source_anchors")
                                sha_value = row["paragraph_sha256"]
                                if not isinstance(sha_value, str) or not _SHA.fullmatch(sha_value):
                                    add_issue("source_anchors")
                                elif (paragraphs is not None and idx < len(paragraphs)
                                      and sha_value != _digest(paragraphs[idx])):
                                    add_issue("source_anchors")
                        for key in content_rows:
                            if not anchors_by_key.get(key):
                                add_issue("source_anchors")
                    except sqlite3.Error:
                        add_issue("storage_error")

                if ("source_ingest_meta" in tables and "source_versions" in tables
                        and "source_contents" in tables and "source_anchors" in tables):
                    try:
                        versions = {
                            (r["source_id"], r["version_id"]): r["content_sha256"]
                            for r in self.db.execute(
                                "SELECT source_id,version_id,content_sha256 FROM source_versions"
                            ).fetchall()
                        }
                        content_by_key = {
                            (r["source_id"], r["version_id"]): r
                            for r in self.db.execute(
                                "SELECT source_id,version_id,raw_retention FROM source_contents"
                            ).fetchall()
                        }
                        anchors_map: dict[tuple[str, str], list[Any]] = {}
                        for row in self.db.execute(
                            "SELECT source_id,version_id,anchor,paragraph_index,paragraph_sha256 "
                            "FROM source_anchors ORDER BY source_id,version_id,paragraph_index"
                        ).fetchall():
                            anchors_map.setdefault((row["source_id"], row["version_id"]), []).append(row)
                        markers: dict[tuple[str, str], Any] = {}
                        for row in self.db.execute(
                            "SELECT source_id,version_id,ingest_mode,raw_retention,"
                            "anchors_manifest_sha256,created_at_ms FROM source_ingest_meta"
                        ).fetchall():
                            key = (row["source_id"], row["version_id"])
                            markers[key] = row
                            if key not in versions:
                                add_issue("source_ingest")
                                continue
                            if row["ingest_mode"] not in ("ingested", "metadata_only"):
                                add_issue("source_ingest")
                                continue
                            if not _is_int(row["created_at_ms"]):
                                add_issue("source_ingest")
                            content_row = content_by_key.get(key)
                            anchor_rows = anchors_map.get(key) or []
                            if row["ingest_mode"] == "metadata_only":
                                if (row["raw_retention"] is not None
                                        or row["anchors_manifest_sha256"] is not None
                                        or content_row is not None
                                        or anchor_rows):
                                    add_issue("source_ingest")
                                continue
                            if row["raw_retention"] not in _RAW_RETENTIONS:
                                add_issue("source_ingest")
                                continue
                            manifest = row["anchors_manifest_sha256"]
                            if not isinstance(manifest, str) or not _SHA.fullmatch(manifest):
                                add_issue("source_ingest")
                            if content_row is None:
                                add_issue("source_content")
                                add_issue("source_ingest")
                            elif content_row["raw_retention"] != row["raw_retention"]:
                                add_issue("source_ingest")
                            if not anchor_rows:
                                add_issue("source_anchors")
                                add_issue("source_ingest")
                            else:
                                computed = _anchors_manifest_sha(
                                    key[0], key[1], versions[key], row["raw_retention"],
                                    [dict(a) for a in anchor_rows],
                                )
                                if manifest != computed:
                                    add_issue("source_anchors")
                        for key in versions:
                            if key not in markers:
                                add_issue("source_ingest")
                    except sqlite3.Error:
                        add_issue("storage_error")

                if "pipeline_runs" in tables:
                    try:
                        for row in self.db.execute(
                            "SELECT run_id,source_id,version_id,status,config_sha256,"
                            "report_json,report_sha256,created_at_ms FROM pipeline_runs"
                        ).fetchall():
                            if row["status"] not in _PIPELINE_RUN_STATUSES:
                                add_issue("pipeline_run")
                            if row["config_sha256"] is not None and (
                                not isinstance(row["config_sha256"], str)
                                or not _SHA.fullmatch(row["config_sha256"])
                            ):
                                add_issue("pipeline_run")
                            if not _is_int(row["created_at_ms"]):
                                add_issue("pipeline_run")
                            if self.db.execute(
                                "SELECT 1 FROM source_versions WHERE source_id=? AND version_id=?",
                                (row["source_id"], row["version_id"]),
                            ).fetchone() is None:
                                add_issue("pipeline_run_ref")
                            try:
                                parsed = json.loads(row["report_json"])
                                canonical = _canonical_json(parsed)
                            except Exception:
                                add_issue("pipeline_run")
                                continue
                            if not isinstance(parsed, dict) or canonical != row["report_json"]:
                                add_issue("pipeline_run")
                            if _digest(row["report_json"]) != row["report_sha256"]:
                                add_issue("pipeline_run")
                    except sqlite3.Error:
                        add_issue("storage_error")

                if "collection_proposals" in tables:
                    try:
                        for row in self.db.execute(
                            "SELECT proposal_id,url,title,snippet,domain,score,provider,status,"
                            "created_at_ms,updated_at_ms FROM collection_proposals"
                        ).fetchall():
                            try:
                                self._collection_proposal_dict(row)
                            except NMLError:
                                add_issue("collection_proposal")
                    except sqlite3.Error:
                        add_issue("storage_error")

                if "collection_approvals" in tables:
                    try:
                        for row in self.db.execute(
                            "SELECT proposal_id,source_id,approval_revision,collection_path,"
                            "access,processing,raw_retention,rights_basis,reviewer,state,"
                            "failure_reason,approved_at_ms,updated_at_ms FROM collection_approvals"
                        ).fetchall():
                            if (row["state"] not in _COLLECTION_APPROVAL_STATES
                                    or row["collection_path"] not in _COLLECTION_PATHS):
                                add_issue("collection_approval")
                            for key in ("access", "processing", "raw_retention"):
                                if row[key] not in _COLLECTION_GRANT_VALUES:
                                    add_issue("collection_approval")
                            if (not _is_int(row["approval_revision"]) or row["approval_revision"] < 1
                                    or not _is_int(row["approved_at_ms"])
                                    or not _is_int(row["updated_at_ms"])
                                    or not isinstance(row["rights_basis"], str)
                                    or not row["rights_basis"]
                                    or not isinstance(row["reviewer"], str)
                                    or not row["reviewer"]):
                                add_issue("collection_approval")
                            if row["state"] == "reapproval_required":
                                if not isinstance(row["failure_reason"], str) or not row["failure_reason"]:
                                    add_issue("collection_approval")
                            elif row["failure_reason"] is not None:
                                add_issue("collection_approval")
                            try:
                                if isinstance(row["rights_basis"], str) and (
                                    _clean_safe_text(row["rights_basis"], max_len=_COLLECTION_MAX_RIGHTS_BASIS)
                                    != row["rights_basis"]
                                ):
                                    add_issue("collection_approval")
                                if isinstance(row["reviewer"], str) and (
                                    _clean_safe_text(row["reviewer"], max_len=_COLLECTION_MAX_REVIEWER)
                                    != row["reviewer"]
                                ):
                                    add_issue("collection_approval")
                                if isinstance(row["failure_reason"], str) and (
                                    _clean_safe_text(row["failure_reason"], max_len=_COLLECTION_MAX_REASON)
                                    != row["failure_reason"]
                                ):
                                    add_issue("collection_approval")
                            except NMLError:
                                add_issue("collection_approval")
                            if self.db.execute(
                                "SELECT 1 FROM collection_proposals WHERE proposal_id=?",
                                (row["proposal_id"],),
                            ).fetchone() is None:
                                add_issue("collection_approval_ref")
                            if self.db.execute(
                                "SELECT 1 FROM sources WHERE source_id=?", (row["source_id"],)
                            ).fetchone() is None:
                                add_issue("collection_approval_ref")
                    except sqlite3.Error:
                        add_issue("storage_error")

                if "collection_runs" in tables:
                    try:
                        for row in self.db.execute(
                            "SELECT run_id,command,proposal_id,collection_path,provider,"
                            "execution_mode,upstream_version,status,target_status,failure_reason,"
                            "warnings_json,report_json,report_sha256,created_at_ms "
                            "FROM collection_runs"
                        ).fetchall():
                            try:
                                self._collection_run_dict(row)
                            except NMLError:
                                add_issue("collection_run")
                    except sqlite3.Error:
                        add_issue("storage_error")

                if "provider_usage" in tables:
                    try:
                        for row in self.db.execute(
                            "SELECT provider,period,credits,updated_at_ms FROM provider_usage"
                        ).fetchall():
                            if (not isinstance(row["provider"], str)
                                    or not _PROVIDER_RE.fullmatch(row["provider"])
                                    or not isinstance(row["period"], str)
                                    or not _PERIOD_RE.fullmatch(row["period"])
                                    or not _is_int(row["credits"]) or row["credits"] < 0
                                    or not _is_int(row["updated_at_ms"])):
                                add_issue("provider_usage")
                    except sqlite3.Error:
                        add_issue("storage_error")

                candidate_ids = set()
                if "candidates" in tables:
                    try:
                        for row in self.db.execute(
                            "SELECT candidate_id,source_id,version_id,payload_json,payload_sha256 FROM candidates"
                        ).fetchall():
                            candidate_ids.add(row["candidate_id"])
                            try:
                                payload = json.loads(row["payload_json"])
                                canonical = _canonical_json(payload)
                            except Exception:
                                add_issue("candidate_digest")
                                continue
                            if not isinstance(payload, dict) or _digest(canonical) != row["payload_sha256"]:
                                add_issue("candidate_digest")
                            if self.db.execute(
                                "SELECT 1 FROM source_versions WHERE source_id=? AND version_id=?",
                                (row["source_id"], row["version_id"]),
                            ).fetchone() is None:
                                add_issue("candidate_ref")
                    except sqlite3.Error:
                        add_issue("storage_error")
                if "candidate_evidence" in tables:
                    try:
                        per_candidate: dict[str, list[int]] = {}
                        for row in self.db.execute(
                            "SELECT candidate_id,evidence_no,source_id,version_id,evidence_sha256 "
                            "FROM candidate_evidence ORDER BY candidate_id,evidence_no"
                        ).fetchall():
                            per_candidate.setdefault(row["candidate_id"], []).append(row["evidence_no"])
                            if not isinstance(row["evidence_sha256"], str) or not _SHA.fullmatch(row["evidence_sha256"]):
                                add_issue("candidate_evidence")
                            ev_version = self.db.execute(
                                "SELECT content_sha256 FROM source_versions WHERE source_id=? AND version_id=?",
                                (row["source_id"], row["version_id"]),
                            ).fetchone()
                            if ev_version is None:
                                add_issue("candidate_evidence")
                            else:
                                version_sha = ev_version["content_sha256"]
                                if not isinstance(version_sha, str) or not _SHA.fullmatch(version_sha):
                                    add_issue("candidate_evidence")
                                elif row["evidence_sha256"] != version_sha:
                                    add_issue("candidate_evidence")
                        for cid, numbers in per_candidate.items():
                            if numbers != list(range(len(numbers))):
                                add_issue("candidate_evidence")
                        for cid in candidate_ids:
                            if cid not in per_candidate:
                                add_issue("candidate_evidence")
                    except sqlite3.Error:
                        add_issue("storage_error")

                if "material_cards" in tables and "card_revisions" in tables:
                    try:
                        card_ids = set()
                        for card in self.db.execute(
                            "SELECT card_id,current_revision,lifecycle,created_at_ms,updated_at_ms FROM material_cards"
                        ).fetchall():
                            card_ids.add(card["card_id"])
                            if card["lifecycle"] not in ("active", "archived"):
                                add_issue("card_state")
                            if not _is_int(card["current_revision"]) or card["current_revision"] < 1:
                                add_issue("card_state")
                            if not _is_int(card["created_at_ms"]) or not _is_int(card["updated_at_ms"]):
                                add_issue("card_state")
                            rev_numbers = [
                                r[0] for r in self.db.execute(
                                    "SELECT revision FROM card_revisions WHERE card_id=? ORDER BY revision",
                                    (card["card_id"],),
                                ).fetchall()
                            ]
                            if not rev_numbers or rev_numbers != list(range(1, len(rev_numbers) + 1)):
                                add_issue("card_revision_sequence")
                            if card["current_revision"] != (rev_numbers[-1] if rev_numbers else None):
                                add_issue("card_state")
                        for rev in self.db.execute(
                            "SELECT card_id,revision,candidate_id,content_json,content_sha256 FROM card_revisions"
                        ).fetchall():
                            if rev["card_id"] not in card_ids:
                                add_issue("orphan_card_revision")
                                continue
                            if rev["candidate_id"] not in candidate_ids:
                                add_issue("card_candidate_ref")
                            try:
                                parsed = json.loads(rev["content_json"])
                            except Exception:
                                add_issue("card_content")
                                continue
                            if not isinstance(parsed, dict):
                                add_issue("card_content")
                                continue
                            try:
                                normalized, sha = self._normalize_content(parsed)
                                if sha != rev["content_sha256"] or _canonical_json(normalized) != rev["content_json"]:
                                    add_issue("card_digest")
                            except NMLError:
                                add_issue("card_content")
                            # verify evidence refs directly
                            if isinstance(parsed.get("evidence"), list):
                                for item in parsed["evidence"]:
                                    if not isinstance(item, dict):
                                        add_issue("card_content")
                                        continue
                                    sid, vid = item.get("source_id"), item.get("version_id")
                                    if not isinstance(sid, str) or not isinstance(vid, str):
                                        add_issue("card_content")
                                        continue
                                    if self.db.execute(
                                        "SELECT 1 FROM source_versions WHERE source_id=? AND version_id=?",
                                        (sid, vid),
                                    ).fetchone() is None:
                                        add_issue("evidence_refs")
                    except sqlite3.Error:
                        add_issue("storage_error")

                if "approvals" in tables:
                    try:
                        for row in self.db.execute(
                            "SELECT approval_id,card_id,revision,content_sha256,state,approved_at_ms,revoked_at_ms "
                            "FROM approvals"
                        ).fetchall():
                            if row["state"] not in ("approved", "revoked"):
                                add_issue("approval_state")
                            if row["state"] == "approved" and row["revoked_at_ms"] is not None:
                                add_issue("approval_state")
                            if row["state"] == "revoked" and row["revoked_at_ms"] is None:
                                add_issue("approval_state")
                            if not _is_int(row["approved_at_ms"]):
                                add_issue("approval_state")
                            rev = self.db.execute(
                                "SELECT card_id,revision,content_sha256 FROM card_revisions "
                                "WHERE card_id=? AND revision=?",
                                (row["card_id"], row["revision"]),
                            ).fetchone()
                            if rev is None:
                                add_issue("approval_binding")
                                continue
                            if rev["content_sha256"] != row["content_sha256"]:
                                add_issue("approval_binding")
                            if self.db.execute(
                                "SELECT 1 FROM material_cards WHERE card_id=?", (row["card_id"],)
                            ).fetchone() is None:
                                add_issue("approval_binding")
                            elif row["state"] == "approved":
                                current = self.db.execute(
                                    "SELECT current_revision FROM material_cards WHERE card_id=?",
                                    (row["card_id"],),
                                ).fetchone()[0]
                                if current != row["revision"]:
                                    add_issue("approval_binding")
                        dup = self.db.execute(
                            "SELECT card_id FROM approvals WHERE state='approved' "
                            "GROUP BY card_id HAVING COUNT(*)>1"
                        ).fetchone()
                        if dup is not None:
                            add_issue("approval_duplicate")
                    except sqlite3.Error:
                        add_issue("storage_error")

                if "events" in tables:
                    try:
                        for row in self.db.execute("SELECT payload_json FROM events").fetchall():
                            try:
                                json.loads(row["payload_json"])
                            except Exception:
                                add_issue("event_payload")
                    except sqlite3.Error:
                        add_issue("storage_error")

                if "index_meta" in tables and "search_index" in tables and schema_ok:
                    try:
                        index_info = self._index_status_unlocked()
                    except Exception:
                        index_info = {"ok": False, "state": "corrupt"}
                        add_issue("index_integrity")
                    state = index_info.get("state")
                    if state == "missing":
                        add_warning("index_missing")
                    elif state == "stale":
                        add_issue("index_generation")
                    elif state == "corrupt":
                        add_issue("index_integrity")
                elif not schema_ok:
                    index_info = {"ok": False, "state": "missing"}
        except sqlite3.Error:
            add_issue("storage_error")
        except NMLError as exc:
            add_issue(exc.code)
        try:
            status_info["journal_mode"] = self.db.execute("PRAGMA journal_mode").fetchone()[0]
            status_info["foreign_keys"] = self.db.execute("PRAGMA foreign_keys").fetchone()[0]
        except sqlite3.Error:
            add_issue("storage_error")

        return {
            "ok": not issues,
            "issues": issues,
            "warnings": warnings,
            "index": index_info,
            "index_ok": bool(index_info.get("ok")),
            **status_info,
        }
