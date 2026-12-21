"""Explicit, consistent SQLite backup / verification / restore for NML R1/R2.

Design rules (see product baseline section 4 and transaction contract section 4):
- Backup uses ``sqlite3.Connection.backup`` on an open connection; active
  database/WAL files are never copied directly.
- Backups are written to a temporary sibling file, verified, and only then
  atomically placed at the requested path.
- Existing backup files are refused unless ``force=True``.
- ``restore_backup`` is an explicit operator action. It is never invoked by
  normal CLI commands. Restore builds a verified temporary database with the
  SQLite backup API, removes stale SQLite sidecar files of the replaced
  target, and atomically replaces the target.
- Errors are stable codes (``BackupError.code``); raw sqlite/OS exception text
  and shell commands are never exposed or executed.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import uuid
from pathlib import Path
from typing import Any

REQUIRED_TABLES = (
    "schema_meta",
    "sources",
    "source_grants",
    "source_versions",
    "candidates",
    "candidate_evidence",
    "material_cards",
    "card_revisions",
    "approvals",
    "index_meta",
    "search_index",
    "events",
    "command_dedup",
    "migration_runs",
)
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
_CHUNK = 1024 * 1024


class BackupError(Exception):
    """Safe, stable backup/restore failure."""

    def __init__(self, code: str, *, verify: dict[str, Any] | None = None):
        self.code = code
        self.verify = verify
        super().__init__(code)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _remove_quietly(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _sidecars(path: Path) -> list[Path]:
    return [path.with_name(path.name + suffix) for suffix in _SIDECAR_SUFFIXES]


def _cleanup_db_files(path: Path) -> None:
    _remove_quietly(path)
    for sidecar in _sidecars(path):
        _remove_quietly(sidecar)


def _readonly_uri(path: Path, *, immutable: bool) -> str:
    query = "mode=ro&immutable=1" if immutable else "mode=ro"
    return f"{path.resolve().as_uri()}?{query}"


def _open_readonly(path: Path, *, immutable: bool = True) -> sqlite3.Connection:
    connection = sqlite3.connect(
        _readonly_uri(path, immutable=immutable),
        uri=True,
        timeout=10,
        isolation_level=None,
    )
    try:
        connection.execute("PRAGMA busy_timeout=10000")
    except Exception:
        try:
            connection.close()
        except sqlite3.Error:
            pass
        raise
    return connection


def _schema_sanity(connection: sqlite3.Connection, expected_schema_version: int | None) -> tuple[list[str], int | None]:
    errors: list[str] = []
    schema_version: int | None = None
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    except sqlite3.Error:
        return ["schema_unreadable"], None
    for table in REQUIRED_TABLES:
        if table not in tables:
            errors.append(f"missing_table:{table}")
    if "schema_meta" in tables:
        try:
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(schema_meta)").fetchall()
            }
            required_columns = {"singleton", "schema_version", "db_generation", "created_at_ms"}
            if not required_columns.issubset(columns):
                errors.append("invalid_schema_meta")
            else:
                rows = connection.execute(
                    "SELECT schema_version, db_generation FROM schema_meta WHERE singleton=1"
                ).fetchall()
                if len(rows) != 1:
                    errors.append("invalid_schema_meta")
                else:
                    version, generation = rows[0]
                    if (
                        not isinstance(version, int)
                        or isinstance(version, bool)
                        or version <= 0
                        or not isinstance(generation, int)
                        or isinstance(generation, bool)
                        or generation < 0
                    ):
                        errors.append("invalid_schema_meta")
                    else:
                        schema_version = version
        except sqlite3.Error:
            errors.append("invalid_schema_meta")
    if (
        expected_schema_version is not None
        and schema_version is not None
        and schema_version != expected_schema_version
    ):
        errors.append("schema_version_mismatch")
    return errors, schema_version


def verify_backup(
    output_path: str | os.PathLike[str],
    *,
    expected_schema_version: int | None = None,
) -> dict[str, Any]:
    """Verify a backup artifact read-only.

    Returns a dict with stable ``status`` (``ok``/``error``), ``ok``,
    ``errors`` (list of codes), ``schema_version``, ``sha256`` (lowercase hex
    of the file bytes) and ``bytes``. Missing or corrupt files are reported as
    errors instead of raising.
    """
    path = Path(output_path)
    result: dict[str, Any] = {
        "status": "error",
        "ok": False,
        "path": str(path),
        "errors": [],
        "schema_version": None,
        "sha256": None,
        "bytes": None,
    }
    errors: list[str] = result["errors"]
    try:
        if not path.exists():
            errors.append("missing_file")
            return result
        if not path.is_file():
            errors.append("not_a_file")
            return result
        try:
            stat = path.stat()
            result["bytes"] = stat.st_size
            result["sha256"] = _sha256_file(path)
        except OSError:
            errors.append("unreadable_file")
            return result
        if result["bytes"] == 0:
            errors.append("empty_file")
            return result
        connection = None
        try:
            connection = _open_readonly(path, immutable=True)
            try:
                integrity = connection.execute("PRAGMA integrity_check").fetchall()
            except sqlite3.DatabaseError:
                errors.append("not_a_database")
                return result
            if integrity != [("ok",)]:
                errors.append("integrity_check_failed")
            try:
                fk_rows = connection.execute("PRAGMA foreign_key_check").fetchall()
                if fk_rows:
                    errors.append("foreign_key_check_failed")
            except sqlite3.Error:
                errors.append("foreign_key_check_failed")
            schema_errors, schema_version = _schema_sanity(
                connection, expected_schema_version
            )
            errors.extend(schema_errors)
            result["schema_version"] = schema_version
        except sqlite3.Error:
            errors.append("database_unreadable")
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass
    except OSError:
        errors.append("unreadable_file")
    if not errors and result["sha256"] is not None and result["bytes"] is not None:
        result["status"] = "ok"
        result["ok"] = True
    result["errors"] = sorted(set(errors))
    return result


def _open_source_for_backup(source: Path) -> sqlite3.Connection:
    """Open source DB without creating it; read-only when possible."""
    connection: sqlite3.Connection | None = None
    try:
        connection = _open_readonly(source, immutable=False)
        # Force a read of the header so an unusable read-only connection is
        # detected before reaching the backup call.
        connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return connection
    except Exception as error:
        # Always release the read-only handle before falling back or raising;
        # on Windows an open handle blocks temporary-directory cleanup.
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass
            connection = None
        if not isinstance(error, sqlite3.Error):
            raise
        # A WAL database without sidecars may not open read-only. Opening it
        # normally lets SQLite recover/checkpoint the live database; this does
        # not copy WAL files. Never create a missing database.
        if not source.is_file():
            raise
        return sqlite3.connect(str(source), timeout=10, isolation_level=None)


def _copy_backup_api(source: Path, destination: Path) -> None:
    """Copy a database through the SQLite online backup API into ``destination``."""
    src_conn = None
    dst_conn = None
    try:
        src_conn = _open_source_for_backup(source)
        try:
            src_conn.execute("PRAGMA busy_timeout=10000")
        except Exception:
            try:
                src_conn.close()
            except sqlite3.Error:
                pass
            src_conn = None
            raise
        dst_conn = sqlite3.connect(str(destination), timeout=10, isolation_level=None)
        try:
            dst_conn.execute("PRAGMA busy_timeout=10000")
        except Exception:
            try:
                dst_conn.close()
            except sqlite3.Error:
                pass
            dst_conn = None
            raise
        src_conn.backup(dst_conn)
        # Normalize the destination to rollback-journal mode so the artifact is
        # self-contained and does not depend on WAL sidecar state.
        dst_conn.execute("PRAGMA journal_mode=DELETE").fetchone()
    finally:
        for connection in (dst_conn, src_conn):
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass


def _fsync_file(path: Path) -> None:
    try:
        with path.open("rb") as handle:
            os.fsync(handle.fileno())
    except OSError:
        pass


def backup_database(
    db_path: str | os.PathLike[str],
    output_path: str | os.PathLike[str],
    *,
    force: bool = False,
    expected_schema_version: int | None = None,
) -> dict[str, Any]:
    """Create a verified consistent backup of ``db_path`` at ``output_path``.

    The source database must already exist. An existing output file is
    refused unless ``force=True``. On any failure the temporary artifact is
    removed and ``BackupError`` (with a stable ``code``) is raised.
    """
    source = Path(db_path)
    output = Path(output_path)
    if not source.exists():
        raise BackupError("source_missing")
    if not source.is_file():
        raise BackupError("source_not_file")
    if not output.name:
        raise BackupError("invalid_output_path")
    try:
        same = output.exists() and output.resolve() == source.resolve()
    except OSError:
        raise BackupError("invalid_output_path") from None
    if same:
        raise BackupError("same_path")
    if output.exists():
        if not output.is_file():
            raise BackupError("output_not_file")
        if not force:
            raise BackupError("output_exists")
    parent = output.parent
    if parent.exists() and not parent.is_dir():
        raise BackupError("parent_not_directory")
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise BackupError("output_parent_failed") from None
    temp = parent / f".{output.name}.tmp-{uuid.uuid4().hex}"
    try:
        try:
            _copy_backup_api(source, temp)
        except sqlite3.Error:
            raise BackupError("backup_failed") from None
        except OSError:
            raise BackupError("output_write_failed") from None
        verification = verify_backup(
            temp, expected_schema_version=expected_schema_version
        )
        if not verification["ok"]:
            raise BackupError("verification_failed", verify=verification)
        sha256 = verification["sha256"]
        size = verification["bytes"]
        _fsync_file(temp)
        if output.exists():
            if not output.is_file():
                raise BackupError("output_not_file")
            if not force:
                raise BackupError("output_exists")
        try:
            os.replace(temp, output)
        except OSError:
            raise BackupError("output_write_failed") from None
        return {
            "status": "ok",
            "output": str(output),
            "sha256": sha256,
            "bytes": size,
            "schema_version": verification["schema_version"],
        }
    finally:
        # Remove the temporary database and any sidecars only while it still
        # exists as a temp artifact (after a successful replace it is gone).
        _cleanup_db_files(temp)


def restore_backup(
    backup_path: str | os.PathLike[str],
    db_path: str | os.PathLike[str],
    *,
    force: bool = False,
    expected_schema_version: int | None = None,
) -> dict[str, Any]:
    """Explicit operator restore of ``backup_path`` over ``db_path``.

    Operator action required before calling: stop every process using
    ``db_path`` and ensure no writers are active. The backup is verified,
    copied into a temporary database via the SQLite backup API, verified
    again, and atomically replaces the target. Existing target databases are
    refused unless ``force=True``. Stale ``-wal``/``-shm``/``-journal``
    sidecars of a replaced target are removed so they cannot be replayed
    against the restored database.
    """
    backup = Path(backup_path)
    target = Path(db_path)
    if not backup.exists():
        raise BackupError("backup_missing")
    if not backup.is_file():
        raise BackupError("backup_not_file")
    if not target.name:
        raise BackupError("invalid_target_path")
    try:
        same = target.exists() and backup.resolve() == target.resolve()
    except OSError:
        raise BackupError("invalid_target_path") from None
    if same:
        raise BackupError("same_path")
    verification = verify_backup(
        backup, expected_schema_version=expected_schema_version
    )
    if not verification["ok"]:
        raise BackupError("invalid_backup", verify=verification)
    if target.exists():
        if not target.is_file():
            raise BackupError("target_not_file")
        if not force:
            raise BackupError("target_exists")
    parent = target.parent
    if parent.exists() and not parent.is_dir():
        raise BackupError("parent_not_directory")
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise BackupError("target_parent_failed") from None
    temp = parent / f".{target.name}.restore-{uuid.uuid4().hex}"
    try:
        try:
            _copy_backup_api(backup, temp)
        except sqlite3.Error:
            raise BackupError("restore_copy_failed", verify=verification) from None
        except OSError:
            raise BackupError("target_write_failed", verify=verification) from None
        temp_verification = verify_backup(
            temp, expected_schema_version=expected_schema_version
        )
        if not temp_verification["ok"]:
            raise BackupError("restore_verification_failed", verify=temp_verification)
        _fsync_file(temp)
        replaced = target.exists()
        removed_sidecars: list[str] = []
        if replaced:
            # Checkpoint the old target when possible so that removing stale
            # sidecars cannot discard committed WAL frames if the replace is
            # interrupted. Failure to checkpoint a corrupt old target is
            # tolerated because the operator explicitly asked to replace it.
            if any(sidecar.exists() for sidecar in _sidecars(target)):
                try:
                    old = sqlite3.connect(
                        str(target), timeout=10, isolation_level=None
                    )
                    try:
                        old.execute("PRAGMA journal_mode").fetchone()
                        old.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    finally:
                        old.close()
                except sqlite3.Error:
                    pass
            for sidecar in _sidecars(target):
                if sidecar.exists():
                    _remove_quietly(sidecar)
                    removed_sidecars.append(sidecar.name)
        try:
            os.replace(temp, target)
        except OSError:
            raise BackupError("target_write_failed", verify=temp_verification) from None
        post = verify_backup(target, expected_schema_version=expected_schema_version)
        if not post["ok"]:
            raise BackupError("restored_verification_failed", verify=post)
        return {
            "status": "ok",
            "restored": str(target),
            "backup": str(backup),
            "sha256": verification["sha256"],
            "bytes": verification["bytes"],
            "schema_version": temp_verification["schema_version"],
            "restored_sha256": post["sha256"],
            "restored_bytes": post["bytes"],
            "replaced_existing": replaced,
            "stale_sidecars_removed": removed_sidecars,
        }
    finally:
        _cleanup_db_files(temp)
