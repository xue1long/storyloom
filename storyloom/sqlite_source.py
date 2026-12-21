"""Transactional SQLite source/core repository for NML R1/R2.

Single write gate: every domain mutation is one BEGIN IMMEDIATE transaction
(input validation -> authority checks -> entity writes -> audit event/dedup ->
COMMIT).  Queries read a consistent snapshot and compute eligibility from the
authoritative tables; derived index tables never decide eligibility.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 2
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SHA = re.compile(r"^sha256:[0-9a-f]{64}$")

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
"""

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
}
_REQUIRED_TRIGGERS = ("events_no_update", "events_no_delete", "card_revisions_no_update", "card_revisions_no_delete")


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

    def __init__(self, db_path: str | Path, *, initialize: bool = True):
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
                if row is None or row[0] != SCHEMA_VERSION:
                    raise SchemaMismatch()
                if initialize:
                    self.db.execute("PRAGMA journal_mode=WAL")
                    self.db.execute("PRAGMA synchronous=FULL")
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
        except SchemaMismatch:
            self.db.close()
            raise
        except sqlite3.Error:
            self.db.close()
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
    def _snapshot(self):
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
            "SELECT v.source_id,v.version_id,v.content_sha256,s.lifecycle "
            "FROM source_versions v JOIN sources s ON s.source_id=v.source_id "
            "WHERE v.source_id=? AND v.version_id=?",
            (sid, vid),
        ).fetchone()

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
            "SELECT 1 FROM source_versions WHERE source_id=? AND version_id=?",
            (candidate_row["source_id"], candidate_row["version_id"]),
        ).fetchone()
        if version is None:
            raise InvariantViolation()
        reason: str | None = None
        if source["lifecycle"] != "active":
            reason = "source_inactive"
        grant = self.db.execute(
            "SELECT granted FROM source_grants WHERE source_id=? AND principal=?",
            (candidate_row["source_id"], actor),
        ).fetchone()
        if grant is None or grant["granted"] != 1:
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
            if row["lifecycle"] != "active":
                reason = reason or "source_inactive"
            ev_grant = self.db.execute(
                "SELECT granted FROM source_grants WHERE source_id=? AND principal=?",
                (sid, actor),
            ).fetchone()
            if ev_grant is None or ev_grant["granted"] != 1:
                return "authorization_invalid"
        return reason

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
                return {
                    "source_id": sid,
                    "principal": who,
                    "granted": bool(granted),
                    "grant_revision": old["grant_revision"],
                    "unchanged": True,
                }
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
            return {"source_id": sid, "principal": who, "granted": bool(granted), "grant_revision": rev}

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
                        "version_order": old["version_order"], "existing": True}
            order = self.db.execute(
                "SELECT COALESCE(MAX(version_order),0)+1 FROM source_versions WHERE source_id=?",
                (sid,),
            ).fetchone()[0]
            self.db.execute(
                "INSERT INTO source_versions(source_id,version_id,version_order,source_ref,content_sha256,created_at_ms) "
                "VALUES(?,?,?,?,?,?)",
                (sid, vid, order, source_ref, content_sha256, _now()),
            )
            return {"source_id": sid, "version_id": vid, "version_order": order, "existing": False}

        return self._write("source.version", data, idempotency_key, actor, op,
                           subject_type="source", subject_id=sid)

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
                    if locator is None:
                        locator = f"evidence-{index}"
                    rows_to_insert.append((
                        item["source_id"], item["version_id"],
                        locator[:2048], item["_version_sha"],
                    ))
            else:
                rows_to_insert.append((sid, vid, "candidate", version_row["content_sha256"]))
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
    def search_eligible(self, query: str | None = None, type: str | None = None,
                        tags: list[str] | None = None, source_id: str | None = None,
                        limit: int = 20, *, actor: str = "local"):
        query, type_, clean_tags, sid, limit, actor = self._validate_search_args(
            query, type, tags, source_id, limit, actor
        )
        try:
            with self._snapshot():
                eligible, blocked = self._evaluate_approved(actor)
                if not eligible and blocked:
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
                    for candidate_reason in ("authorization_invalid", "source_inactive", "card_inactive"):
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
            with self._snapshot():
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
                triggers = {
                    row[0] for row in self.db.execute(
                        "SELECT name FROM sqlite_master WHERE type='trigger'"
                    ).fetchall()
                }
                for trigger in _REQUIRED_TRIGGERS:
                    if trigger not in triggers:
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
