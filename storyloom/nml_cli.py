"""Safe command-line interface for the NML R1/R2 SQLite authoritative store.

All domain writes go through :class:`storyloom.sqlite_source.SourceRepository`
(one transactional write gate).  This module never falls back to the legacy
file-based ``nml.py`` storage, never uses the network, and only reads the
explicit JSON input files named on the command line (or stdin when ``-`` is
given).

Output contract
---------------
Every invocation writes one JSON document to stdout.  Successes are
``{"status": "ok", "ok": true, "result": ...}`` except ``search`` which prints
the repository ``search_report`` document directly and ``index-status`` which
may report ``"unsupported"`` when the repository does not expose that read
method.  Failures are ``{"status": "error"|"blocked", "ok": false,
"error_code": ..., "message": ...}`` with stable, generic messages; no
tracebacks, raw exception text, absolute paths, raw content or SQL are
emitted.

Exit codes
----------
0  success (including ``search`` statuses ``ok``, ``filtered`` and ``no_match``)
2  domain rejection or blocked operation: invalid arguments/input, conflict,
   not found, unauthorized, invariant violation, schema mismatch, storage or
   backup failure, unhealthy doctor result, blocked search/migration result
1  unexpected internal error

Commands
--------
source:       register, grant, revoke, version, ingest, anchors, paragraphs,
              show, versions, list (also available flat without the
              ``source`` prefix)
candidate:    create, show, list
card:         create, revise, show, history, archive, restore
approval:     approve, revoke-approval
query:        search, rebuild-index, index-status
pipeline:     run, show, list
diagnostics:  status, doctor
operations:   migrate, backup, backup-verify

The global ``--db PATH`` option is required for every command.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Iterator

try:  # package import (python -m storyloom.nml_cli)
    from . import sqlite_source as _sqlite_source
except ImportError:  # direct script execution
    import sqlite_source as _sqlite_source


MAX_INPUT_JSON_BYTES = 2_000_000
MAX_INPUT_TEXT_BYTES = 2_000_000
MAX_SEARCH_LIMIT = 200
DEFAULT_ACTOR = "local"
DEFAULT_SOURCE_REF = "local-text"

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

_SAFE_MESSAGES = {
    "invalid_args": "invalid command arguments",
    "invalid_input": "invalid input",
    "input_too_large": "input exceeds size limit",
    "unsupported": "operation is not supported",
    "not_found": "resource not found",
    "conflict": "conflict with existing state",
    "unauthorized": "operation not authorized",
    "invariant_violation": "domain invariant rejected the operation",
    "schema_mismatch": "database schema mismatch",
    "storage_failure": "storage operation failed",
    "verification_failed": "verification failed",
    "unhealthy_database": "database health check failed",
    "migration_blocked": "migration reported a blocking condition",
    "backup_failed": "backup operation failed",
    "pipeline_blocked": "pipeline run is blocked",
    "pipeline_failed": "pipeline run failed",
    "missing_api_key": "provider configuration is incomplete",
    "permission_denied": "provider transfer is not authorized",
    "invalid_config": "provider configuration is invalid",
    "internal_error": "unexpected internal error",
}
_BLOCKED_CODES = {
    "unauthorized",
    "invariant_violation",
    "schema_mismatch",
    "unhealthy_database",
    "migration_blocked",
}


class _CliError(Exception):
    """Static, safe CLI error."""

    def __init__(
        self,
        error_code: str,
        message: str,
        *,
        status: str = "error",
        exit_code: int = 2,
    ) -> None:
        self.error_code = error_code if _CODE_RE.fullmatch(error_code) else "operation_rejected"
        self.message = message
        self.status = status if status in ("error", "blocked") else "error"
        self.exit_code = exit_code
        super().__init__(self.error_code)

    def payload(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "ok": False,
            "error_code": self.error_code,
            "message": self.message,
        }


class _SafeArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that never prints raw usage/errors or calls sys.exit."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> None:  # pragma: no cover - exercised via main
        raise _CliError("invalid_args", "invalid command arguments")


_ABS_WINDOWS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SAFE_BASENAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _looks_absolute_path(value: str) -> bool:
    if not value or len(value) > 4096:
        return False
    if _ABS_WINDOWS_RE.match(value):
        return True
    if value.startswith("\\\\") and len(value) > 2:
        return True
    if value.lower().startswith("file:"):
        return True
    if value.startswith("/") and value.strip("/"):
        return True
    return False


def _safe_basename(value: str) -> str:
    """Reduce an absolute host path to a safe, non-revealing basename."""
    raw = value
    if raw.lower().startswith("file:"):
        raw = raw[5:]
    parts = [part for part in re.split(r"[\\/]+", raw) if part]
    if parts and re.fullmatch(r"[A-Za-z]:", parts[0]):
        parts = parts[1:]
    name = parts[-1] if parts else ""
    if name in ("", ".", "..") or not _SAFE_BASENAME_RE.fullmatch(name):
        return "redacted"
    return name


def _sanitize_output(value: Any) -> Any:
    """Recursively remove absolute host paths from CLI output values.

    Non-path metadata (status, counts, digests, IDs, relative paths) is kept.
    Absolute Windows/POSIX/UNC/file-URI host paths become safe basenames.
    """
    if isinstance(value, dict):
        return {key: _sanitize_output(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_output(item) for item in value]
    if isinstance(value, str) and _looks_absolute_path(value):
        return _safe_basename(value)
    return value


def _emit(payload: dict[str, Any]) -> None:
    safe_payload = _sanitize_output(payload)
    sys.stdout.write(json.dumps(safe_payload, ensure_ascii=False, sort_keys=True) + "\n")
    sys.stdout.flush()


def _ok(result: Any) -> tuple[dict[str, Any], int]:
    return {"status": "ok", "ok": True, "result": result}, 0


def _payload_for_exception(exc: BaseException, context: str | None) -> tuple[dict[str, Any], int]:
    code = getattr(exc, "code", None)
    if isinstance(code, str) and _CODE_RE.fullmatch(code):
        status = "blocked" if code in _BLOCKED_CODES else "error"
        message = _SAFE_MESSAGES.get(code)
        if message is None:
            if context == "backup":
                message = "backup operation failed"
            elif context == "migrate":
                message = "migration operation failed"
            else:
                message = "operation rejected"
        return {
            "status": status,
            "ok": False,
            "error_code": code,
            "message": message,
        }, 2
    if isinstance(exc, (sqlite3.Error, OSError)):
        return {
            "status": "error",
            "ok": False,
            "error_code": "storage_failure",
            "message": _SAFE_MESSAGES["storage_failure"],
        }, 2
    return {
        "status": "error",
        "ok": False,
        "error_code": "internal_error",
        "message": _SAFE_MESSAGES["internal_error"],
    }, 1


@contextlib.contextmanager
def _repo(db_path: str, *, initialize: bool = True) -> Iterator[Any]:
    repository = _sqlite_source.SourceRepository(db_path, initialize=initialize)
    try:
        yield repository
    finally:
        close = getattr(repository, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


def _load_optional(name: str) -> Any:
    """Lazily import an optional sibling module (migration/backup)."""
    if __package__:
        try:
            return importlib.import_module(f"{__package__}.{name}")
        except ImportError:
            raise _CliError(
                "unsupported", f"{name} module is not available"
            ) from None
    try:
        return importlib.import_module(name)
    except ImportError:
        raise _CliError(
            "unsupported", f"{name} module is not available"
        ) from None


def _reject_constant(value: str) -> Any:
    raise ValueError("invalid JSON constant")


def _read_json_object(path_arg: str) -> dict[str, Any]:
    """Read and validate one explicit JSON object input (file or stdin)."""
    if path_arg == "-":
        stream = getattr(sys.stdin, "buffer", sys.stdin)
        try:
            raw = stream.read(MAX_INPUT_JSON_BYTES + 1)
        except Exception:
            raise _CliError("invalid_input", "input is not readable") from None
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
    else:
        path = Path(path_arg)
        try:
            if not path.is_file():
                raise _CliError("invalid_input", "input file is not readable")
            if path.stat().st_size > MAX_INPUT_JSON_BYTES:
                raise _CliError("input_too_large", "input file exceeds size limit")
            with path.open("rb") as handle:
                raw = handle.read(MAX_INPUT_JSON_BYTES + 1)
        except _CliError:
            raise
        except OSError:
            raise _CliError("invalid_input", "input file is not readable") from None
    if len(raw) > MAX_INPUT_JSON_BYTES:
        raise _CliError("input_too_large", "input exceeds size limit")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _CliError("invalid_input", "input is not valid UTF-8") from None
    try:
        value = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, TypeError):
        raise _CliError("invalid_input", "input is not valid JSON") from None
    if not isinstance(value, dict):
        raise _CliError("invalid_input", "input JSON must be an object")
    return value


def _read_text_input(path_arg: str) -> str:
    """Read one explicit UTF-8 text input (file or stdin) within the size limit."""
    if path_arg == "-":
        stream = getattr(sys.stdin, "buffer", sys.stdin)
        try:
            raw = stream.read(MAX_INPUT_TEXT_BYTES + 1)
        except Exception:
            raise _CliError("invalid_input", "input is not readable") from None
        if isinstance(raw, str):
            try:
                raw = raw.encode("utf-8")
            except UnicodeError:
                raise _CliError("invalid_input", "input is not valid UTF-8") from None
    else:
        path = Path(path_arg)
        try:
            if not path.is_file():
                raise _CliError("invalid_input", "input file is not readable")
            if path.stat().st_size > MAX_INPUT_TEXT_BYTES:
                raise _CliError("input_too_large", "input file exceeds size limit")
            with path.open("rb") as handle:
                raw = handle.read(MAX_INPUT_TEXT_BYTES + 1)
        except _CliError:
            raise
        except OSError:
            raise _CliError("invalid_input", "input file is not readable") from None
    if len(raw) > MAX_INPUT_TEXT_BYTES:
        raise _CliError("input_too_large", "input exceeds size limit")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _CliError("invalid_input", "input is not valid UTF-8") from None


_RAW_TEXT_KEYS = frozenset(
    {"raw_text", "full_text", "source_text", "paragraph_text", "original_text"}
)


def _strip_raw_text(value: Any) -> Any:
    """Drop raw source-text fields from reports before they reach stdout."""
    if isinstance(value, dict):
        return {
            key: _strip_raw_text(item)
            for key, item in value.items()
            if not (isinstance(key, str) and key.lower() in _RAW_TEXT_KEYS)
        }
    if isinstance(value, (list, tuple)):
        return [_strip_raw_text(item) for item in value]
    return value


def _safe_result_dict(out: Any) -> dict[str, Any]:
    if not isinstance(out, dict):
        raise _CliError(
            "internal_error", _SAFE_MESSAGES["internal_error"], exit_code=1
        )
    return _strip_raw_text(out)


_INGEST_DROP_KEYS = frozenset(
    {
        "text",
        "raw_text",
        "full_text",
        "source_text",
        "paragraph_text",
        "original_text",
        "paragraphs",
        "content",
        "raw_content",
        "body",
    }
)


def _ingest_summary(out: Any) -> dict[str, Any]:
    """Return a metadata-only summary of an ingest result (no raw source text)."""
    if not isinstance(out, dict):
        raise _CliError(
            "internal_error", _SAFE_MESSAGES["internal_error"], exit_code=1
        )

    def clean(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: clean(item)
                for key, item in value.items()
                if not (isinstance(key, str) and key.lower() in _INGEST_DROP_KEYS)
            }
        if isinstance(value, (list, tuple)):
            return [clean(item) for item in value]
        return value

    return clean(out)


def _optional_method(repository: Any, name: str, unavailable: str) -> Any:
    method = getattr(repository, name, None)
    if not callable(method):
        raise _CliError("unsupported", unavailable)
    return method


def _row_dict(cursor: sqlite3.Cursor, row: Any) -> dict[str, Any]:
    if isinstance(row, sqlite3.Row):
        return dict(row)
    columns = [item[0] for item in cursor.description or ()]
    return dict(zip(columns, row))


def _source_dynamic(repository: Any, names: tuple[str, ...], *args: Any) -> Any:
    for name in names:
        method = getattr(repository, name, None)
        if callable(method):
            return True, method(*args)
    return False, None


def _show_source(repository: Any, source_id: str) -> dict[str, Any]:
    found, result = _source_dynamic(
        repository, ("get_source", "show_source", "query_source"), source_id
    )
    if found:
        if result is None:
            raise _CliError("not_found", "resource not found")
        return result
    db = getattr(repository, "db", None)
    if db is None:
        raise _CliError("unsupported", "source lookup is not available")
    if not isinstance(source_id, str) or not _ID_RE.fullmatch(source_id):
        raise _CliError("invalid_input", "invalid input")
    try:
        cursor = db.execute(
            "SELECT source_id,title,lifecycle,auth_revision,created_at_ms,updated_at_ms "
            "FROM sources WHERE source_id=?",
            (source_id,),
        )
        row = cursor.fetchone()
        if row is None:
            raise _CliError("not_found", "resource not found")
        record = _row_dict(cursor, row)
        try:
            grants_cursor = db.execute(
                "SELECT principal,granted,grant_revision,changed_at_ms "
                "FROM source_grants WHERE source_id=? ORDER BY principal",
                (source_id,),
            )
            record["grants"] = [
                _row_dict(grants_cursor, item) for item in grants_cursor.fetchall()
            ]
        except sqlite3.Error:
            pass
        return record
    except _CliError:
        raise
    except sqlite3.Error:
        raise _CliError("storage_failure", _SAFE_MESSAGES["storage_failure"]) from None


def _list_sources(repository: Any) -> list[Any]:
    found, result = _source_dynamic(repository, ("list_sources",))
    if found:
        return result
    db = getattr(repository, "db", None)
    if db is None:
        raise _CliError("unsupported", "source listing is not available")
    try:
        cursor = db.execute(
            "SELECT source_id,title,lifecycle,auth_revision,created_at_ms,updated_at_ms "
            "FROM sources ORDER BY source_id"
        )
        return [_row_dict(cursor, row) for row in cursor.fetchall()]
    except sqlite3.Error:
        raise _CliError("storage_failure", _SAFE_MESSAGES["storage_failure"]) from None


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

def _h_register(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db) as repository:
        out = repository.register(
            args.source_id, args.title, actor=DEFAULT_ACTOR, idempotency_key=args.key
        )
    return _ok(out)


def _h_grant(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db) as repository:
        out = repository.grant(
            args.source_id,
            args.principal,
            actor=DEFAULT_ACTOR,
            idempotency_key=args.key,
        )
    return _ok(out)


def _h_revoke(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db) as repository:
        out = repository.revoke(
            args.source_id,
            args.principal,
            actor=DEFAULT_ACTOR,
            idempotency_key=args.key,
        )
    return _ok(out)


def _h_version(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db) as repository:
        out = repository.version(
            args.source_id,
            args.version_id,
            args.source_ref,
            args.sha256,
            actor=DEFAULT_ACTOR,
            idempotency_key=args.key,
        )
    return _ok(out)


def _h_show(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        out = _show_source(repository, args.source_id)
    return _ok(out)


def _h_versions(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        out = repository.list_versions(args.source_id)
    return _ok(out)


def _h_list(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        if getattr(args, "source_id", None):
            out = repository.list_versions(args.source_id)
        else:
            out = _list_sources(repository)
    return _ok(out)


def _h_source_ingest(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    repository_type = _sqlite_source.SourceRepository
    if not callable(getattr(repository_type, "ingest_text", None)):
        raise _CliError("unsupported", "source ingestion is not supported")
    preflight = getattr(repository_type, "preflight_source_ingest", None)
    if not callable(preflight):
        raise _CliError("unsupported", "source authorization preflight is not supported")
    preflight(args.db, args.source_id, actor=DEFAULT_ACTOR)

    text = _read_text_input(args.text_file)
    with _repo(args.db) as repository:
        # New writes still recheck the grant within the ingest transaction.
        ingest_text = _optional_method(
            repository, "ingest_text", "source ingestion is not supported"
        )
        out = ingest_text(
            args.source_id,
            args.version_id,
            text,
            raw_retention=args.raw_retention,
            source_ref=args.source_ref,
            actor=DEFAULT_ACTOR,
            idempotency_key=args.key,
        )
    return _ok(_ingest_summary(out))


def _h_source_anchors(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        list_anchors = _optional_method(
            repository, "list_anchors", "source anchors are not available"
        )
        out = list_anchors(args.source_id, args.version_id, actor=DEFAULT_ACTOR)
    return _ok(out)


def _h_source_paragraphs(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        get_paragraphs = _optional_method(
            repository, "get_paragraphs", "source paragraphs are not available"
        )
        out = get_paragraphs(args.source_id, args.version_id, actor=DEFAULT_ACTOR)
    return _ok(_strip_raw_text(out))


def _h_candidate_create(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    payload = _read_json_object(args.payload_file)
    with _repo(args.db) as repository:
        out = repository.create_candidate(
            args.candidate_id,
            args.source_id,
            args.version_id,
            payload,
            actor=DEFAULT_ACTOR,
            idempotency_key=args.key,
        )
    return _ok(out)


def _h_candidate_show(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        out = repository.get_candidate(args.candidate_id)
    if out is None:
        raise _CliError("not_found", "resource not found")
    return _ok(out)


def _h_candidate_list(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        if args.source_id is not None:
            out = repository.list_candidates(args.source_id)
        else:
            out = repository.list_candidates()
    return _ok(out)


def _h_card_create(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    content = _read_json_object(args.content_file)
    with _repo(args.db) as repository:
        out = repository.create_card(
            args.card_id,
            args.candidate_id,
            content,
            actor=DEFAULT_ACTOR,
            idempotency_key=args.key,
        )
    return _ok(out)


def _h_card_revise(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.expected_revision < 1:
        raise _CliError("invalid_input", "invalid revision")
    content = _read_json_object(args.content_file)
    with _repo(args.db) as repository:
        out = repository.revise_card(
            args.card_id,
            args.expected_revision,
            args.candidate_id,
            content,
            actor=DEFAULT_ACTOR,
            idempotency_key=args.key,
        )
    return _ok(out)


def _h_card_show(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        out = repository.get_card(args.card_id)
    if out is None:
        raise _CliError("not_found", "resource not found")
    return _ok(out)


def _h_card_history(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        out = repository.list_card_revisions(args.card_id)
    return _ok(out)


def _h_card_archive(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db) as repository:
        out = repository.archive_card(
            args.card_id, actor=DEFAULT_ACTOR, idempotency_key=args.key
        )
    return _ok(out)


def _h_card_restore(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db) as repository:
        out = repository.restore_card(
            args.card_id, actor=DEFAULT_ACTOR, idempotency_key=args.key
        )
    return _ok(out)


def _h_approve(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.revision < 1:
        raise _CliError("invalid_input", "invalid revision")
    with _repo(args.db) as repository:
        out = repository.approve(
            args.card_id,
            args.revision,
            actor=DEFAULT_ACTOR,
            idempotency_key=args.key,
        )
    return _ok(out)


def _h_revoke_approval(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db) as repository:
        out = repository.revoke_approval(
            args.card_id, actor=DEFAULT_ACTOR, idempotency_key=args.key
        )
    return _ok(out)


def _h_search(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if not isinstance(args.limit, int) or args.limit < 1 or args.limit > MAX_SEARCH_LIMIT:
        raise _CliError("invalid_input", "invalid search limit")
    tags = args.tags if args.tags else None
    with _repo(args.db, initialize=False) as repository:
        report = repository.search_report(
            query=args.query,
            type=args.type,
            tags=tags,
            source_id=args.source_id,
            limit=args.limit,
            actor=args.actor,
        )
    if not isinstance(report, dict):
        raise _CliError("internal_error", "unexpected internal error", exit_code=1)
    status = report.get("status")
    if status in ("blocked", "error", "failed"):
        return report, 2
    return report, 0


def _h_rebuild_index(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db) as repository:
        out = repository.rebuild_index(
            actor=DEFAULT_ACTOR, idempotency_key=args.key
        )
    return _ok(out)


def _h_index_status(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        method = getattr(repository, "index_status", None)
        if not callable(method):
            return (
                {
                    "status": "unsupported",
                    "ok": True,
                    "result": None,
                    "message": "index status is not available",
                },
                0,
            )
        out = method()
    return _ok(out)


def _build_fixture_provider(module: Any, class_name: str, payload: dict[str, Any]) -> Any:
    provider_cls = getattr(module, class_name, None)
    if not callable(provider_cls):
        raise _CliError("unsupported", "pipeline provider is not available")
    try:
        try:
            return provider_cls(payload)
        except TypeError:
            pass
        # Support providers that declare a keyword-only fixture argument.
        try:
            return provider_cls(fixture=payload)
        except TypeError:
            return provider_cls(payload=payload)
    except ValueError:
        # Fixture shape errors (for example missing "candidates"/"cards") are
        # user input problems, not internal failures.
        raise _CliError("invalid_input", "pipeline fixture is not valid") from None


def _h_pipeline_run(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    dry_run = bool(args.dry_run)
    if not dry_run and not args.key:
        raise _CliError("invalid_args", "idempotency key is required")
    if args.provider_config and (args.extract_file is not None or args.distill_file is not None):
        raise _CliError("invalid_args", "invalid command arguments")
    if not args.provider_config and args.extract_file == "-" and args.distill_file == "-":
        raise _CliError("invalid_input", "only one input may be read from stdin")
    module = _load_optional("pipeline")
    run_pipeline = getattr(module, "run_pipeline", None)
    if not callable(run_pipeline):
        raise _CliError("unsupported", "pipeline execution is not supported")
    if args.provider_config:
        try:
            from .model_provider import load_provider_config_file, ModelProviderError, ModelProvider
            config, permission = load_provider_config_file(args.provider_config)
            shared_provider = ModelProvider(config)
            extract_provider = module.ModelStageProvider(config, permission, "extract", model_provider=shared_provider)
            distill_provider = module.ModelStageProvider(config, permission, "distill", model_provider=shared_provider)
        except ModelProviderError as exc:
            reason = exc.reason if exc.reason in ("invalid_config", "missing_api_key", "permission_denied") else "invalid_config"
            raise _CliError(reason, _SAFE_MESSAGES[reason]) from None
        except Exception:
            raise _CliError("invalid_config", _SAFE_MESSAGES["invalid_config"]) from None
    else:
        if not args.extract_file or not args.distill_file:
            raise _CliError("invalid_args", "invalid command arguments")
        # Validate both fixture inputs before opening the database: invalid input
        # must never create a database or write partial state.
        extract_fixture = _read_json_object(args.extract_file)
        distill_fixture = _read_json_object(args.distill_file)
        extract_provider = _build_fixture_provider(module, "OfflineFixtureExtractProvider", extract_fixture)
        distill_provider = _build_fixture_provider(module, "OfflineFixtureDistillProvider", distill_fixture)
    # Dry runs are read-only: never initialize or create a database.
    with _repo(args.db, initialize=not dry_run) as repository:
        out = run_pipeline(
            repository,
            args.source_id,
            args.version_id,
            extract_provider,
            distill_provider,
            run_id=args.run_id,
            dry_run=dry_run,
            actor=DEFAULT_ACTOR,
            idempotency_key=args.key,
        )
    report = _safe_result_dict(out)
    status = report.get("status")
    if status == "blocked":
        return (
            {
                "status": "blocked",
                "ok": False,
                "error_code": "pipeline_blocked",
                "message": _SAFE_MESSAGES["pipeline_blocked"],
                "result": report,
            },
            2,
        )
    if status in ("failed", "error") or report.get("ok") is False:
        return (
            {
                "status": "error",
                "ok": False,
                "error_code": "pipeline_failed",
                "message": _SAFE_MESSAGES["pipeline_failed"],
                "result": report,
            },
            2,
        )
    return _ok(report)


def _h_pipeline_show(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        get_pipeline_run = _optional_method(
            repository, "get_pipeline_run", "pipeline runs are not available"
        )
        out = get_pipeline_run(args.run_id)
    if out is None:
        raise _CliError("not_found", "resource not found")
    return _ok(_strip_raw_text(out))


def _h_pipeline_list(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        list_pipeline_runs = _optional_method(
            repository, "list_pipeline_runs", "pipeline runs are not available"
        )
        out = list_pipeline_runs(
            source_id=args.source_id, version_id=args.version_id
        )
    return _ok(_strip_raw_text(out))


def _h_status(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        out = repository.status()
    return _ok(out)


def _h_doctor(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        out = repository.doctor()
    if isinstance(out, dict) and out.get("ok") is False:
        return (
            {
                "status": "blocked",
                "ok": False,
                "error_code": "unhealthy_database",
                "message": _SAFE_MESSAGES["unhealthy_database"],
                "result": out,
            },
            2,
        )
    return _ok(out)


def _h_migrate(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    module = _load_optional("migration")
    migrate = getattr(module, "migrate_legacy", None)
    if not callable(migrate):
        raise _CliError("unsupported", "migration operation is not supported")
    dry_run = not bool(args.apply)
    out = migrate(args.old_root, args.db, dry_run=dry_run, backup_path=args.backup)
    if isinstance(out, dict):
        status = out.get("status")
        if status in ("blocked", "error", "failed") or out.get("ok") is False:
            return (
                {
                    "status": "blocked",
                    "ok": False,
                    "error_code": "migration_blocked",
                    "message": _SAFE_MESSAGES["migration_blocked"],
                    "result": out,
                },
                2,
            )
    return _ok(out)


def _h_backup(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    module = _load_optional("backup")
    backup_database = getattr(module, "backup_database", None)
    if not callable(backup_database):
        raise _CliError("unsupported", "backup operation is not supported")
    out = backup_database(args.db, args.output)
    if isinstance(out, dict) and out.get("status") not in (None, "ok"):
        return (
            {
                "status": "blocked",
                "ok": False,
                "error_code": "backup_failed",
                "message": _SAFE_MESSAGES["backup_failed"],
                "result": out,
            },
            2,
        )
    return _ok(out)


def _h_backup_verify(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    module = _load_optional("backup")
    verify_backup = getattr(module, "verify_backup", None)
    if not callable(verify_backup):
        raise _CliError("unsupported", "backup verification is not supported")
    out = verify_backup(args.path)
    if not isinstance(out, dict):
        raise _CliError("internal_error", "unexpected internal error", exit_code=1)
    ok = out.get("ok") if "ok" in out else out.get("status") == "ok"
    if ok:
        return _ok(out)
    raw_errors = out.get("errors")
    errors = raw_errors if isinstance(raw_errors, list) else []
    safe_errors = [
        item for item in errors if isinstance(item, str) and _CODE_RE.fullmatch(item)
    ]
    code = safe_errors[0] if safe_errors else "verification_failed"
    safe_result = {key: value for key, value in out.items() if key != "path"}
    safe_result["errors"] = safe_errors
    return (
        {
            "status": "blocked",
            "ok": False,
            "error_code": code,
            "message": _SAFE_MESSAGES["verification_failed"],
            "result": safe_result,
        },
        2,
    )


# ---------------------------------------------------------------------------
# Collection commands (offline adapters; network only through the service)
# ---------------------------------------------------------------------------

_COLLECTION_REASON_RE = re.compile(r"^[A-Za-z0-9_=.-]{1,64}$")
_COLLECTION_ERROR_NAMES = (
    "CollectionError",
    "CollectionConfigError",
    "FirecrawlError",
    "DirectOriginError",
    "TavilyError",
)


def _collection_blocked_payload(exc: BaseException) -> dict[str, Any]:
    reason = getattr(exc, "reason", None)
    if not isinstance(reason, str) or not _COLLECTION_REASON_RE.fullmatch(reason):
        reason = "collection_failed"
    return {
        "status": "blocked",
        "ok": False,
        "error_code": "collection_blocked",
        "message": "collection operation blocked",
        "failure_reason": reason,
    }


def _collection_exception_types(service_module: Any) -> tuple[type, ...]:
    found = []
    for name in _COLLECTION_ERROR_NAMES:
        candidate = getattr(service_module, name, None)
        if isinstance(candidate, type) and issubclass(candidate, BaseException):
            found.append(candidate)
    return tuple(found)


def _run_collection(operation: Any) -> tuple[dict[str, Any], int]:
    service_module = _load_optional("collection.service")
    try:
        out = operation(service_module)
    except Exception as exc:
        error_types = _collection_exception_types(service_module)
        if error_types and isinstance(exc, error_types):
            return _collection_blocked_payload(exc), 2
        raise
    return _ok(out)


def _h_collection_discover(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    dry_run = bool(args.dry_run)
    if not dry_run and not args.key:
        raise _CliError("invalid_args", "idempotency key is required")

    def operation(service_module: Any) -> Any:
        discover = getattr(service_module, "discover", None)
        if not callable(discover):
            raise _CliError("unsupported", "collection discovery is not supported")
        with _repo(args.db, initialize=not dry_run) as repository:
            return discover(
                repository,
                args.query,
                config=args.config,
                api_key=os.environ.get("TAVILY_API_KEY") or None,
                dry_run=dry_run,
                run_id=args.run_id,
                actor=DEFAULT_ACTOR,
                idempotency_key=args.key,
                transport=None,
            )

    return _run_collection(operation)


def _h_collection_propose(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if not isinstance(args.key, str) or not args.key.strip():
        raise _CliError("invalid_args", "idempotency key is required")
    if not isinstance(args.title, str) or not args.title.strip():
        raise _CliError("invalid_args", "title is required")
    try:
        from urllib.parse import urlsplit
        parsed = urlsplit(args.url)
        domain = parsed.hostname
        if (parsed.scheme.lower() != "https" or not domain or parsed.username is not None
                or parsed.password is not None or parsed.fragment):
            raise ValueError
    except (ValueError, UnicodeError):
        raise _CliError("invalid_input", "invalid collection URL") from None
    try:
        import math
        score = None if args.score is None else float(args.score)
        if score is not None and not math.isfinite(score):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise _CliError("invalid_args", "invalid score") from None
    from .collection.tavily import proposal_id_for_url
    try:
        with _repo(args.db, initialize=True) as repository:
            proposal_id = proposal_id_for_url(args.url)
            already_present = False
            try:
                repository.get_collection_proposal(proposal_id)
                already_present = True
            except _sqlite_source.NotFound:
                pass
            out = repository.create_collection_proposal(
                proposal_id, args.url, args.title, args.snippet or "",
                domain, score, args.provider, actor=DEFAULT_ACTOR,
                idempotency_key=args.key,
            )
            if already_present:
                out["existing"] = True
    except Exception as exc:
        if isinstance(exc, (_sqlite_source.InvalidInput, _sqlite_source.Conflict)):
            raise _CliError(getattr(exc, "code", "invalid_input"), "invalid collection proposal") from None
        raise
    return _ok(out)


def _h_collection_proposals(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        out = repository.list_collection_proposals()
    return _ok(out)


def _h_collection_proposal(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        proposal = repository.get_collection_proposal(args.proposal_id)
        try:
            approval = repository.get_collection_approval(args.proposal_id)
        except _sqlite_source.NotFound:
            approval = None
    result = dict(proposal)
    result["approval"] = approval
    return _ok(result)


def _h_collection_approval(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        out = repository.get_collection_approval(args.proposal_id)
    return _ok(out)


def _h_collection_approve_source(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if not args.key:
        raise _CliError("invalid_args", "idempotency key is required")

    def operation(service_module: Any) -> Any:
        approve_source = getattr(service_module, "approve_source", None)
        if not callable(approve_source):
            raise _CliError("unsupported", "collection approval is not supported")
        with _repo(args.db) as repository:
            return approve_source(
                repository,
                args.proposal_id,
                path=args.path,
                access=args.access,
                processing=args.processing,
                raw_retention=args.raw_retention,
                rights_basis=args.rights_basis,
                reviewer=args.reviewer,
                run_id=args.run_id,
                actor=DEFAULT_ACTOR,
                idempotency_key=args.key,
            )

    return _run_collection(operation)


def _h_collection_collect(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    dry_run = bool(args.dry_run)
    if not dry_run and not args.key:
        raise _CliError("invalid_args", "idempotency key is required")

    def operation(service_module: Any) -> Any:
        collect_source = getattr(service_module, "collect", None)
        if not callable(collect_source):
            raise _CliError("unsupported", "collection is not supported")
        with _repo(args.db, initialize=not dry_run) as repository:
            return collect_source(
                repository,
                args.proposal_id,
                config=args.config,
                input_path=args.input,
                dry_run=dry_run,
                run_id=args.run_id,
                actor=DEFAULT_ACTOR,
                idempotency_key=args.key,
                api_key=os.environ.get("TAVILY_API_KEY") or None,
                transport=None,
            )

    return _run_collection(operation)


def _h_collection_sync(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    dry_run = bool(args.dry_run)
    if not dry_run and not args.key:
        raise _CliError("invalid_args", "idempotency key is required")
    def operation(service_module: Any) -> Any:
        sync_sources = getattr(service_module, "sync", None)
        if not callable(sync_sources):
            raise _CliError("unsupported", "collection sync is not supported")
        with _repo(args.db, initialize=not dry_run) as repository:
            return sync_sources(repository, due_after_seconds=args.due_after_seconds,
                max_items=args.max_items, dry_run=dry_run, run_id=args.run_id,
                actor=DEFAULT_ACTOR, idempotency_key=args.key, config=args.config,
                api_key=os.environ.get("TAVILY_API_KEY") or None)
    return _run_collection(operation)


def _h_collection_runs(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        out = repository.list_collection_runs(proposal_id=args.proposal_id)
    return _ok(out)


def _h_collection_run(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with _repo(args.db, initialize=False) as repository:
        out = repository.get_collection_run(args.run_id)
    return _ok(out)


_HANDLERS = {
    "register": _h_register,
    "grant": _h_grant,
    "revoke": _h_revoke,
    "version": _h_version,
    "show": _h_show,
    "versions": _h_versions,
    "list": _h_list,
    "candidate.create": _h_candidate_create,
    "candidate.show": _h_candidate_show,
    "candidate.list": _h_candidate_list,
    "card.create": _h_card_create,
    "card.revise": _h_card_revise,
    "card.show": _h_card_show,
    "card.history": _h_card_history,
    "card.archive": _h_card_archive,
    "card.restore": _h_card_restore,
    "approve": _h_approve,
    "revoke-approval": _h_revoke_approval,
    "ingest": _h_source_ingest,
    "anchors": _h_source_anchors,
    "paragraphs": _h_source_paragraphs,
    "pipeline.run": _h_pipeline_run,
    "pipeline.show": _h_pipeline_show,
    "pipeline.list": _h_pipeline_list,
    "search": _h_search,
    "rebuild-index": _h_rebuild_index,
    "index-status": _h_index_status,
    "status": _h_status,
    "doctor": _h_doctor,
    "migrate": _h_migrate,
    "backup": _h_backup,
    "backup-verify": _h_backup_verify,
    "collection.discover": _h_collection_discover,
    "collection.propose": _h_collection_propose,
    "collection.proposals": _h_collection_proposals,
    "collection.proposal": _h_collection_proposal,
    "collection.approval": _h_collection_approval,
    "collection.approve-source": _h_collection_approve_source,
    "collection.collect": _h_collection_collect,
    "collection.sync": _h_collection_sync,
    "collection.runs": _h_collection_runs,
    "collection.run": _h_collection_run,
}


def _dispatch(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    command = args.command
    if command == "source":
        command = args.source_cmd
    elif command == "candidate":
        command = "candidate." + args.candidate_cmd
    elif command == "card":
        command = "card." + args.card_cmd
    elif command == "pipeline":
        command = "pipeline." + args.pipeline_cmd
    elif command == "collection":
        command = "collection." + args.collection_cmd
    handler = _HANDLERS.get(command)
    if handler is None:
        raise _CliError("invalid_args", "invalid command arguments")
    return handler(args)


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------

def _add_source_ops(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("register", help="register a source record")
    parser.add_argument("source_id")
    parser.add_argument("title")
    parser.add_argument("--key", required=True, metavar="KEY", help="idempotency key")

    for name, help_text in (
        ("grant", "grant local authorization for a source"),
        ("revoke", "revoke local authorization for a source"),
    ):
        parser = subparsers.add_parser(name, help=help_text)
        parser.add_argument("source_id")
        parser.add_argument("principal")
        parser.add_argument("--key", required=True, metavar="KEY")

    parser = subparsers.add_parser("version", help="register a source version")
    parser.add_argument("source_id")
    parser.add_argument("version_id")
    parser.add_argument("source_ref")
    parser.add_argument("sha256")
    parser.add_argument("--key", required=True, metavar="KEY")

    parser = subparsers.add_parser("show", help="show one source record")
    parser.add_argument("source_id")

    parser = subparsers.add_parser("versions", help="list versions of one source")
    parser.add_argument("source_id")

    parser = subparsers.add_parser("list", help="list sources, or versions if SOURCE_ID given")
    parser.add_argument("source_id", nargs="?")

    parser = subparsers.add_parser(
        "ingest", help="ingest an explicit UTF-8 text file as a source version"
    )
    parser.add_argument("source_id")
    parser.add_argument("version_id")
    parser.add_argument("--text-file", required=True, metavar="PATH|-")
    parser.add_argument(
        "--raw-retention",
        dest="raw_retention",
        choices=("allowed", "denied"),
        default="allowed",
    )
    parser.add_argument("--source-ref", dest="source_ref", default=DEFAULT_SOURCE_REF)
    parser.add_argument("--key", required=True, metavar="KEY")

    for name, help_text in (
        ("anchors", "list anchors of one source version"),
        ("paragraphs", "show stored paragraphs of one source version"),
    ):
        parser = subparsers.add_parser(name, help=help_text)
        parser.add_argument("source_id")
        parser.add_argument("version_id")


def _build_parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(
        prog="nml-cli",
        description=__doc__,
        epilog=(
            "Exit codes: 0 success; 2 domain rejection/blocked or invalid arguments; "
            "1 unexpected internal error. All output is JSON on stdout."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--db", required=True, metavar="PATH", help="authoritative SQLite database path"
    )
    parser.add_argument(
        "--json", action="store_true", help="JSON output (always enabled; compatibility flag)"
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    # Source commands are available flat and under ``source``.
    _add_source_ops(sub)
    source = sub.add_parser("source", help="source registry commands")
    source_sub = source.add_subparsers(
        dest="source_cmd", required=True, metavar="ACTION"
    )
    _add_source_ops(source_sub)

    # Candidate commands.
    candidate = sub.add_parser("candidate", help="candidate commands")
    candidate_sub = candidate.add_subparsers(
        dest="candidate_cmd", required=True, metavar="ACTION"
    )
    p = candidate_sub.add_parser("create", help="create a candidate from an explicit JSON payload")
    p.add_argument("candidate_id")
    p.add_argument("--source-id", "--source", dest="source_id", required=True)
    p.add_argument("--version-id", dest="version_id", required=True)
    p.add_argument("--payload-file", required=True, metavar="PATH|-")
    p.add_argument("--key", required=True, metavar="KEY")
    p = candidate_sub.add_parser("show", help="show one candidate")
    p.add_argument("candidate_id")
    p = candidate_sub.add_parser("list", help="list candidates, optionally by source")
    p.add_argument("--source-id", "--source", dest="source_id", default=None)

    # Card commands.
    card = sub.add_parser("card", help="material card commands")
    card_sub = card.add_subparsers(dest="card_cmd", required=True, metavar="ACTION")
    p = card_sub.add_parser("create", help="create a material card revision 1")
    p.add_argument("card_id")
    p.add_argument("--candidate", dest="candidate_id", required=True)
    p.add_argument("--content-file", required=True, metavar="PATH|-")
    p.add_argument("--key", required=True, metavar="KEY")
    p = card_sub.add_parser("revise", help="create a new revision of a material card")
    p.add_argument("card_id")
    p.add_argument("--expected-revision", type=int, required=True)
    p.add_argument("--candidate", dest="candidate_id", required=True)
    p.add_argument("--content-file", required=True, metavar="PATH|-")
    p.add_argument("--key", required=True, metavar="KEY")
    p = card_sub.add_parser("show", help="show one material card")
    p.add_argument("card_id")
    p = card_sub.add_parser("history", help="list revisions of one material card")
    p.add_argument("card_id")
    for name, help_text in (
        ("archive", "archive a material card"),
        ("restore", "restore an archived material card"),
    ):
        p = card_sub.add_parser(name, help=help_text)
        p.add_argument("card_id")
        p.add_argument("--key", required=True, metavar="KEY")

    # Automatic extract/distill pipeline commands (offline fixtures only).
    pipeline = sub.add_parser(
        "pipeline", help="offline-fixture extract/distill pipeline commands"
    )
    pipeline_sub = pipeline.add_subparsers(
        dest="pipeline_cmd", required=True, metavar="ACTION"
    )
    p = pipeline_sub.add_parser(
        "run", help="run extract and distill over one source version (never auto-approves)"
    )
    p.add_argument("--source-id", "--source", dest="source_id", required=True)
    p.add_argument("--version-id", dest="version_id", required=True)
    p.add_argument("--extract-file", required=False, default=None, metavar="PATH|-")
    p.add_argument("--distill-file", required=False, default=None, metavar="PATH|-")
    p.add_argument("--provider-config", default=None, metavar="PATH", help="explicit provider JSON config")
    p.add_argument("--run-id", dest="run_id", default=None)
    p.add_argument("--dry-run", action="store_true", help="preview without writing")
    p.add_argument(
        "--key", default=None, metavar="KEY", help="idempotency key (required unless --dry-run)"
    )
    p = pipeline_sub.add_parser("show", help="show one pipeline run report")
    p.add_argument("run_id")
    p = pipeline_sub.add_parser("list", help="list pipeline run reports")
    p.add_argument("--source-id", "--source", dest="source_id", default=None)
    p.add_argument("--version-id", dest="version_id", default=None)

    # Offline collection commands (proposals, rights approvals, collection).
    collection = sub.add_parser("collection", help="offline collection commands")
    collection_sub = collection.add_subparsers(
        dest="collection_cmd", required=True, metavar="ACTION"
    )
    p = collection_sub.add_parser(
        "discover", help="discover candidate proposals through Tavily search"
    )
    p.add_argument("--query", required=True, metavar="Q")
    p.add_argument("--dry-run", action="store_true", help="preview without network or writes")
    p.add_argument("--run-id", dest="run_id", default=None)
    p.add_argument(
        "--key", default=None, metavar="KEY", help="idempotency key (required unless --dry-run)"
    )
    p.add_argument("--config", default=None, metavar="PATH", help="collection config JSON path")
    p = collection_sub.add_parser("propose", help="register one explicit page proposal locally")
    p.add_argument("url")
    p.add_argument("--title", required=True, metavar="TITLE")
    p.add_argument("--snippet", default="", metavar="TEXT")
    p.add_argument("--provider", default="explicit", metavar="PROVIDER")
    p.add_argument("--score", default=None, metavar="FLOAT")
    p.add_argument("--key", default=None, metavar="KEY")
    collection_sub.add_parser("proposals", help="list collection proposals")
    p = collection_sub.add_parser("proposal", help="show one collection proposal")
    p.add_argument("proposal_id")
    p = collection_sub.add_parser("approval", help="show the approval of one proposal")
    p.add_argument("proposal_id")
    p = collection_sub.add_parser(
        "approve-source", help="record an explicit rights approval for a proposal"
    )
    p.add_argument("proposal_id")
    p.add_argument(
        "--path",
        required=True,
        choices=(
            "direct_origin_fetch",
            "tavily_extract",
            "manual_import",
            "firecrawl_scrape",
        ),
    )
    for flag, dest in (
        ("--access", "access"),
        ("--processing", "processing"),
        ("--raw-retention", "raw_retention"),
    ):
        p.add_argument(
            flag, dest=dest, required=True, choices=("allowed", "denied", "unknown")
        )
    p.add_argument("--rights-basis", dest="rights_basis", required=True, metavar="TEXT")
    p.add_argument("--reviewer", required=True, metavar="TEXT")
    p.add_argument("--run-id", dest="run_id", default=None)
    p.add_argument("--key", required=True, metavar="KEY")
    p = collection_sub.add_parser(
        "collect", help="collect an approved source through its approved path"
    )
    p.add_argument("proposal_id")
    p.add_argument("--input", dest="input", default=None, metavar="PATH")
    p.add_argument("--dry-run", action="store_true", help="preview without network or writes")
    p.add_argument("--run-id", dest="run_id", default=None)
    p.add_argument(
        "--key", default=None, metavar="KEY", help="idempotency key (required unless --dry-run)"
    )
    p.add_argument("--config", default=None, metavar="PATH", help="collection config JSON path")
    p = collection_sub.add_parser("sync", help="run one bounded incremental sync")
    p.add_argument("--due-after-seconds", type=int, default=3600)
    p.add_argument("--max-items", type=int, default=10)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--run-id", default=None)
    p.add_argument("--key", default=None, metavar="KEY")
    p.add_argument("--config", default=None, metavar="PATH")
    p = collection_sub.add_parser("runs", help="list collection run reports")
    p.add_argument("--proposal-id", dest="proposal_id", default=None)
    p = collection_sub.add_parser("run", help="show one collection run report")
    p.add_argument("run_id")

    # Approval commands.
    p = sub.add_parser("approve", help="approve an exact card revision")
    p.add_argument("card_id")
    p.add_argument("--revision", type=int, required=True)
    p.add_argument("--key", required=True, metavar="KEY")
    p = sub.add_parser("revoke-approval", help="revoke the current approval of a card")
    p.add_argument("card_id")
    p.add_argument("--key", required=True, metavar="KEY")

    # Query/index commands.
    p = sub.add_parser("search", help="query eligible approved cards")
    p.add_argument("--query", default=None)
    p.add_argument("--type", dest="type", default=None)
    p.add_argument("--tag", dest="tags", action="append", default=None)
    p.add_argument("--source-id", "--source", dest="source_id", default=None)
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--actor", default=DEFAULT_ACTOR)
    p = sub.add_parser("rebuild-index", help="rebuild the derived search index")
    p.add_argument("--key", required=True, metavar="KEY")
    sub.add_parser("index-status", help="show derived index status if supported")

    # Diagnostics.
    sub.add_parser("status", help="show database status")
    sub.add_parser("doctor", help="run read-only health checks")

    # Explicit migration/backup operations.
    p = sub.add_parser("migrate", help="explicitly migrate read-only legacy data")
    p.add_argument("old_root")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="precheck only (default)")
    mode.add_argument("--apply", action="store_true", help="apply the migration")
    p.add_argument("--backup", default=None, metavar="PATH")
    p = sub.add_parser("backup", help="create a consistent verified SQLite backup")
    p.add_argument("--output", required=True, metavar="PATH")
    p = sub.add_parser("backup-verify", help="verify a backup artifact read-only")
    p.add_argument("path")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except _CliError as exc:
        _emit(exc.payload())
        return exc.exit_code
    except SystemExit as exc:  # --help / -h
        if exc.code is None:
            return 0
        return exc.code if isinstance(exc.code, int) else 2
    context = args.command if args.command in ("backup", "migrate") else None
    try:
        payload, exit_code = _dispatch(args)
        try:
            text = json.dumps(
                _sanitize_output(payload), ensure_ascii=False, sort_keys=True
            )
        except (TypeError, ValueError):
            raise _CliError(
                "internal_error", _SAFE_MESSAGES["internal_error"], exit_code=1
            ) from None
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
        return exit_code
    except _CliError as exc:
        _emit(exc.payload())
        return exc.exit_code
    except Exception as exc:
        payload, exit_code = _payload_for_exception(exc, context)
        _emit(payload)
        return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
