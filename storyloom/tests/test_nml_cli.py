"""Tests for storyloom.nml_cli (stdio/JSON contract, dispatch, safety)."""
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from storyloom import nml_cli
from storyloom.sqlite_source import NotFound, SCHEMA_VERSION, SourceRepository, Unauthorized


def _sha(data: bytes = b"synthetic") -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class _FakeStdin:
    def __init__(self, text: str):
        self.buffer = io.BytesIO(text.encode("utf-8"))


def run_main(args, *, stdin_text=None):
    out = io.StringIO()
    old_stdin = sys.stdin
    if stdin_text is not None:
        sys.stdin = _FakeStdin(stdin_text)
    try:
        with contextlib.redirect_stdout(out):
            rc = nml_cli.main(args)
    finally:
        sys.stdin = old_stdin
    return rc, out.getvalue()


def parse_single_json(text: str):
    lines = [line for line in text.splitlines() if line.strip()]
    assert len(lines) == 1, f"expected one JSON line, got {len(lines)}: {text!r}"
    return json.loads(lines[0])


def run_subprocess(args, *, stdin_text=None, cwd=None):
    cmd = [sys.executable, "-m", "storyloom.nml_cli", *args]
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + existing if existing else "")
    return subprocess.run(
        cmd,
        cwd=str(cwd or ROOT),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = str(self.tmp / "nml.sqlite3")

    def tearDown(self):
        self._tmp.cleanup()

    def cli(self, *args, stdin_text=None):
        rc, text = run_main(["--db", self.db, *args], stdin_text=stdin_text)
        return rc, parse_single_json(text), text

    def write(self, name: str, content) -> str:
        path = self.tmp / name
        if isinstance(content, (bytes, bytearray)):
            path.write_bytes(content)
        elif isinstance(content, str):
            path.write_text(content, encoding="utf-8")
        else:
            path.write_text(json.dumps(content), encoding="utf-8")
        return str(path)

    def assert_safe_error(self, rc, payload, text, *, codes=None, statuses=("error", "blocked")):
        self.assertEqual(rc, 2)
        self.assertIn(payload.get("status"), statuses)
        self.assertFalse(payload.get("ok"))
        self.assertTrue(isinstance(payload.get("error_code"), str))
        self.assertTrue(isinstance(payload.get("message"), str))
        if codes is not None:
            self.assertIn(payload["error_code"], codes)
        self.assertNotIn("Traceback", text)
        self.assertNotIn(str(self.tmp), text)
        self.assertNotIn("SELECT ", text)


class SourceCommandTests(CliTestCase):
    def test_flat_and_grouped_source_lifecycle(self):
        rc, payload, _ = self.cli("register", "src-1", "Synthetic Source", "--key", "reg-1")
        self.assertEqual(rc, 0)
        self.assertEqual("ok", payload["status"])
        self.assertEqual("src-1", payload["result"]["source_id"])
        self.assertEqual("active", payload["result"]["status"])

        rc, payload, _ = self.cli("source", "grant", "src-1", "local", "--key", "g-1")
        self.assertEqual(rc, 0)
        self.assertTrue(payload["result"]["granted"])

        rc, payload, _ = self.cli(
            "version", "src-1", "v1", "synthetic://ref/1", _sha(b"v1"), "--key", "ver-1"
        )
        self.assertEqual(rc, 0)
        self.assertEqual(1, payload["result"]["version_order"])

        rc, payload, _ = self.cli("versions", "src-1")
        self.assertEqual(rc, 0)
        self.assertEqual(["v1"], [row["version_id"] for row in payload["result"]])

        rc, payload, _ = self.cli("list", "src-1")
        self.assertEqual(rc, 0)
        self.assertEqual(["v1"], [row["version_id"] for row in payload["result"]])

        rc, payload, _ = self.cli("list")
        self.assertEqual(rc, 0)
        self.assertEqual(["src-1"], [row["source_id"] for row in payload["result"]])

        rc, payload, _ = self.cli("show", "src-1")
        self.assertEqual(rc, 0)
        self.assertEqual("src-1", payload["result"]["source_id"])
        self.assertEqual("active", payload["result"]["lifecycle"])

        rc, payload, _ = self.cli("--json", "status")
        self.assertEqual(rc, 0)
        self.assertEqual(True, payload["result"]["foreign_keys"])
        self.assertGreaterEqual(payload["result"]["schema_version"], 1)

        rc, payload, _ = self.cli("doctor")
        self.assertEqual(rc, 0)
        self.assertTrue(payload["result"]["ok"])

    def test_source_revoked_grant_is_visible_in_show(self):
        self.assertEqual(0, self.cli("register", "src-1", "S", "--key", "r")[0])
        self.assertEqual(0, self.cli("grant", "src-1", "local", "--key", "g")[0])
        self.assertEqual(0, self.cli("revoke", "src-1", "local", "--key", "rv")[0])
        rc, payload, _ = self.cli("show", "src-1")
        self.assertEqual(rc, 0)
        grants = payload["result"]["grants"]
        self.assertEqual(1, len(grants))
        self.assertEqual(0, grants[0]["granted"])
        self.assertEqual(2, grants[0]["grant_revision"])

    def test_show_missing_source_is_not_found(self):
        self.assertEqual(0, self.cli("register", "src-1", "S", "--key", "r")[0])
        rc, payload, text = self.cli("show", "src-missing")
        self.assert_safe_error(rc, payload, text, codes=("not_found",))

    def test_invalid_id_and_conflict_are_safe(self):
        rc, payload, text = self.cli("register", "bad/id", "S", "--key", "k")
        self.assert_safe_error(rc, payload, text, codes=("invalid_input",))
        self.assertNotIn("bad/id", payload["message"])

        rc, _, _ = self.cli("register", "src-1", "Title", "--key", "reg")
        self.assertEqual(rc, 0)
        rc, payload, text = self.cli("register", "src-1", "Other", "--key", "reg2")
        self.assert_safe_error(rc, payload, text, codes=("conflict",))

    def test_unknown_command_and_argument_errors_are_json(self):
        rc, payload, text = self.cli("ingest", "file.txt")
        self.assert_safe_error(rc, payload, text, codes=("invalid_args",))
        self.assertEqual("error", payload["status"])
        self.assertEqual([], list(self.tmp.iterdir()))

        rc, text = run_main(["--db", self.db, "register", "src-1", "T"])
        payload = parse_single_json(text)
        self.assert_safe_error(rc, payload, text, codes=("invalid_args",))

        rc, text = run_main(["status"])
        payload = parse_single_json(text)
        self.assert_safe_error(rc, payload, text, codes=("invalid_args",))
        self.assertFalse(Path(self.db).exists())

        rc, text = run_main(["--db", self.db, "approve", "c1", "--revision", "abc", "--key", "k"])
        payload = parse_single_json(text)
        self.assert_safe_error(rc, payload, text, codes=("invalid_args",))

    def test_help_and_script_invocation(self):
        rc, text = run_main(["--help"])
        self.assertEqual(rc, 0)
        self.assertIn("Exit codes", text)
        self.assertIn("--db", text)

        p = run_subprocess(
            ["--db", self.db, "status"], cwd=self.tmp
        )
        # A fresh DB is not silently created by a read-only diagnostic.
        self.assertEqual(2, p.returncode)
        payload = json.loads(p.stdout)
        self.assertEqual("not_found", payload["error_code"])
        self.assertNotIn("Traceback", p.stderr)
        self.assertFalse(Path(self.db).exists())

        script = ROOT / "storyloom" / "nml_cli.py"
        p = subprocess.run(
            [sys.executable, str(script), "--db", self.db, "register", "s1", "T", "--key", "k1"],
            cwd=str(self.tmp),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(0, p.returncode, p.stderr)
        self.assertTrue(json.loads(p.stdout)["ok"])
        # Explicit script runs do not create legacy file-based storage in cwd.
        names = {entry.name for entry in self.tmp.iterdir()}
        self.assertIn(Path(self.db).name, names)
        for legacy in ("sources", "candidates", "drafts", "cards", "index", "runs"):
            self.assertNotIn(legacy, names)

    def test_missing_db_for_readonly_diagnostics_does_not_create(self):
        commands = [
            ("status",),
            ("doctor",),
            ("index-status",),
            ("search", "--query", "x"),
            ("show", "src-1"),
            ("versions", "src-1"),
            ("list",),
            ("list", "src-1"),
            ("candidate", "show", "c1"),
            ("candidate", "list"),
            ("card", "show", "m1"),
            ("card", "history", "m1"),
        ]
        for command in commands:
            rc, payload, text = self.cli(*command)
            self.assert_safe_error(rc, payload, text, codes=("not_found",))
            self.assertNotEqual("no_match", payload.get("status"))
            self.assertFalse(Path(self.db).exists(), command)

    def test_search_missing_db_is_an_error_and_creates_no_directory(self):
        missing = self.tmp / "no-such" / "nml.sqlite3"
        rc, text = run_main(["--db", str(missing), "search", "--query", "x"])
        payload = parse_single_json(text)
        self.assert_safe_error(rc, payload, text, codes=("not_found",))
        self.assertEqual("error", payload["status"])
        self.assertNotIn("no_match", text)
        self.assertNotIn("cards", payload)
        self.assertFalse(missing.exists())
        self.assertFalse(missing.parent.exists())

    def test_unexpected_exception_is_generic_exit_one(self):
        secret = "SECRET-RAW-CONTENT /abs/sensitive/path SELECT * FROM approvals"

        class BoomRepo:
            def __init__(self, *args, **kwargs):
                pass

            def status(self):
                raise RuntimeError(secret)

            def close(self):
                pass

        with mock.patch.object(nml_cli._sqlite_source, "SourceRepository", BoomRepo):
            rc, payload, text = self.cli("status")
        self.assertEqual(rc, 1)
        self.assertEqual("error", payload["status"])
        self.assertEqual("internal_error", payload["error_code"])
        self.assertEqual("unexpected internal error", payload["message"])
        self.assertNotIn("SECRET", text)
        self.assertNotIn("/abs/sensitive", text)
        self.assertNotIn("SELECT", text)

    def test_unhealthy_doctor_is_blocked(self):
        class SickRepo:
            def __init__(self, *args, **kwargs):
                pass

            def doctor(self):
                return {"ok": False, "issues": ["integrity_check"]}

            def close(self):
                pass

        with mock.patch.object(nml_cli._sqlite_source, "SourceRepository", SickRepo):
            rc, payload, text = self.cli("doctor")
        self.assertEqual(2, rc)
        self.assertEqual("blocked", payload["status"])
        self.assertEqual("unhealthy_database", payload["error_code"])
        self.assertEqual(["integrity_check"], payload["result"]["issues"])
        self.assertNotIn(str(self.tmp), text)

    def test_index_status_unsupported_is_graceful_and_supported_uses_result(self):
        self.assertEqual(0, self.cli("register", "src-1", "S", "--key", "r")[0])
        rc, payload, _ = self.cli("index-status")
        self.assertEqual(0, rc)
        if hasattr(SourceRepository, "index_status"):
            self.assertEqual("ok", payload["status"])
        else:
            self.assertEqual("unsupported", payload["status"])
            self.assertFalse(payload["result"])

        class IndexedRepo:
            def __init__(self, *args, **kwargs):
                pass

            def index_status(self):
                return {"built": True, "generation": 7}

            def close(self):
                pass

        with mock.patch.object(nml_cli._sqlite_source, "SourceRepository", IndexedRepo):
            rc, payload, _ = self.cli("index-status")
        self.assertEqual(0, rc)
        self.assertEqual("ok", payload["status"])
        self.assertEqual(7, payload["result"]["generation"])

    def test_repository_source_methods_are_preferred_when_present(self):
        class Repo:
            def __init__(self, *args, **kwargs):
                pass

            def get_source(self, source_id):
                return {"source_id": source_id, "title": "dynamic"}

            def list_sources(self):
                return [{"source_id": "a"}, {"source_id": "b"}]

            def close(self):
                pass

        with mock.patch.object(nml_cli._sqlite_source, "SourceRepository", Repo):
            rc, payload, _ = self.cli("show", "src-x")
            self.assertEqual(0, rc)
            self.assertEqual("dynamic", payload["result"]["title"])
            rc, payload, _ = self.cli("list")
            self.assertEqual(0, rc)
            self.assertEqual(["a", "b"], [row["source_id"] for row in payload["result"]])


class InputValidationTests(CliTestCase):
    def test_invalid_json_files_rejected_before_repository(self):
        invalid = self.write("bad.json", "{not json")
        array = self.write("array.json", "[]")
        secret = self.write("secret.json", '{"secret": "TOP-SECRET-CONTENT"')
        nan = self.write("nan.json", '{"x": NaN}')
        utf8 = self.write("utf8.json", b"\xff\xfe\x00\x01")

        cases = [
            (invalid, "invalid_input"),
            (array, "invalid_input"),
            (secret, "invalid_input"),
            (nan, "invalid_input"),
            (utf8, "invalid_input"),
            (str(self.tmp / "missing.json"), "invalid_input"),
        ]
        for index, (path, code) in enumerate(cases):
            rc, payload, text = self.cli(
                "candidate", "create", "c1", "--source-id", "s1", "--version-id", "v1",
                "--payload-file", path, "--key", f"k{index}",
            )
            self.assert_safe_error(rc, payload, text, codes=(code,))
            self.assertNotIn("TOP-SECRET-CONTENT", text)
            self.assertNotIn("missing.json", text)
            self.assertFalse(Path(self.db).exists())

    def test_content_file_validation_for_card(self):
        array = self.write("array.json", "[1, 2, 3]")
        rc, payload, text = self.cli(
            "card", "create", "m1", "--candidate", "c1", "--content-file", array, "--key", "k"
        )
        self.assert_safe_error(rc, payload, text, codes=("invalid_input",))
        self.assertFalse(Path(self.db).exists())

        rc, payload, text = self.cli(
            "card", "revise", "m1", "--expected-revision", "0", "--candidate", "c1",
            "--content-file", array, "--key", "k2",
        )
        self.assert_safe_error(rc, payload, text, codes=("invalid_input",))

    def test_oversized_input_file_is_rejected(self):
        huge = self.write("huge.json", b'{"x":"' + b"a" * (nml_cli.MAX_INPUT_JSON_BYTES + 10) + b'"}')
        rc, payload, text = self.cli(
            "candidate", "create", "c1", "--source-id", "s1", "--version-id", "v1",
            "--payload-file", huge, "--key", "k",
        )
        self.assert_safe_error(rc, payload, text, codes=("input_too_large",))
        self.assertFalse(Path(self.db).exists())

    def test_stdin_invalid_json_is_rejected(self):
        rc, payload, text = self.cli(
            "candidate", "create", "c1", "--source-id", "s1", "--version-id", "v1",
            "--payload-file", "-", "--key", "k",
            stdin_text="{bad",
        )
        self.assert_safe_error(rc, payload, text, codes=("invalid_input",))
        self.assertFalse(Path(self.db).exists())

    def test_bad_search_limit_rejected(self):
        self.assertEqual(0, self.cli("register", "s1", "S", "--key", "r")[0])
        for limit in ("0", "-1", "201"):
            if hasattr(SourceRepository, "search_report"):
                rc, payload, text = self.cli("search", "--query", "x", "--limit", limit)
                self.assertEqual(2, rc)
                self.assertEqual("error", payload["status"])
                self.assertEqual("invalid_input", payload["error_code"])
            else:
                rc, payload, text = self.cli("search", "--query", "x", "--limit", limit)
                self.assert_safe_error(rc, payload, text, codes=("invalid_input",))


class OperationsDispatchTests(CliTestCase):
    def _fake_migration(self):
        calls = []

        class FakeMigration:
            @staticmethod
            def migrate_legacy(old_root, db_path, *, dry_run=False, backup_path=None):
                calls.append((old_root, db_path, dry_run, backup_path))
                return {"status": "dry_run" if dry_run else "applied", "rejected": []}

        return FakeMigration, calls

    def test_migrate_dispatch_dry_run_apply_and_backup_arg(self):
        fake, calls = self._fake_migration()
        old_root = str(self.tmp / "legacy")
        backup = str(self.tmp / "pre.sqlite3")
        with mock.patch.object(nml_cli, "_load_optional", return_value=fake):
            rc, payload, _ = self.cli("migrate", old_root)
            self.assertEqual(0, rc)
            self.assertEqual("ok", payload["status"])
            rc, payload, _ = self.cli("migrate", old_root, "--dry-run", "--backup", backup)
            self.assertEqual(0, rc)
            rc, payload, _ = self.cli("migrate", old_root, "--apply", "--backup", backup)
            self.assertEqual(0, rc)
            self.assertEqual("ok", payload["status"])
        self.assertEqual(calls[0], (old_root, self.db, True, None))
        self.assertEqual(calls[1], (old_root, self.db, True, backup))
        self.assertEqual(calls[2], (old_root, self.db, False, backup))

    def test_migrate_conflicting_modes_and_blocked_report(self):
        fake, _ = self._fake_migration()
        with mock.patch.object(nml_cli, "_load_optional", return_value=fake):
            rc, payload, text = self.cli("migrate", str(self.tmp / "legacy"), "--dry-run", "--apply")
        self.assert_safe_error(rc, payload, text, codes=("invalid_args",))

        class BlockedMigration:
            @staticmethod
            def migrate_legacy(old_root, db_path, *, dry_run=False, backup_path=None):
                return {
                    "status": "blocked",
                    "ok": False,
                    "old_root": str(old_root),
                    "backup": {"output": str(Path(db_path).parent / "b.sqlite3")},
                    "rejected": ["legacy_needs_review"],
                }

        with mock.patch.object(nml_cli, "_load_optional", return_value=BlockedMigration):
            rc, payload, text = self.cli("migrate", str(self.tmp / "legacy"))
        self.assertEqual(2, rc)
        self.assertEqual("blocked", payload["status"])
        self.assertEqual("migration_blocked", payload["error_code"])
        self.assertEqual(["legacy_needs_review"], payload["result"]["rejected"])
        self.assertNotIn(str(self.tmp), text)
        self.assertEqual("legacy", payload["result"]["old_root"])
        self.assertEqual("b.sqlite3", payload["result"]["backup"]["output"])

    def test_migrate_success_output_strips_absolute_host_paths(self):
        old_root = self.tmp / "legacy-root"
        backup_file = self.tmp / "pre-backup.sqlite3"
        sha = "sha256:" + "a" * 64

        class PathMigration:
            @staticmethod
            def migrate_legacy(root, db_path, *, dry_run=False, backup_path=None):
                return {
                    "status": "dry_run",
                    "ok": True,
                    "dry_run": True,
                    "old_root": str(root),
                    "source_sha256": sha,
                    "counts": {"sources": 1, "cards": 1, "rejected": 0},
                    "backup": {
                        "status": "ok",
                        "output": str(backup_file),
                        "sha256": sha,
                        "bytes": 4096,
                    },
                    "items": [
                        {
                            "kind": "card",
                            "id": "m1",
                            "status": "planned",
                            "path": "data/production/cards/m1.json",
                        }
                    ],
                    "rollback": {
                        "status": "ok",
                        "backup": str(backup_file),
                        "restored": str(self.tmp / "nml.sqlite3"),
                    },
                }

        with mock.patch.object(nml_cli, "_load_optional", return_value=PathMigration):
            rc, payload, text = self.cli(
                "migrate", str(old_root), "--dry-run", "--backup", str(backup_file)
            )
        self.assertEqual(0, rc, text)
        self.assertEqual("ok", payload["status"])
        result = payload["result"]
        self.assertEqual("legacy-root", result["old_root"])
        self.assertEqual(sha, result["source_sha256"])
        self.assertEqual({"sources": 1, "cards": 1, "rejected": 0}, result["counts"])
        self.assertEqual("pre-backup.sqlite3", result["backup"]["output"])
        self.assertEqual(sha, result["backup"]["sha256"])
        self.assertEqual(4096, result["backup"]["bytes"])
        self.assertEqual("data/production/cards/m1.json", result["items"][0]["path"])
        self.assertEqual("pre-backup.sqlite3", result["rollback"]["backup"])
        self.assertEqual("nml.sqlite3", result["rollback"]["restored"])
        self.assertNotIn(str(self.tmp), text)
        self.assertNotIn("AppData", text)

    def test_migrate_domain_error_and_missing_module_are_safe(self):
        class MigrationFailure(Exception):
            code = "legacy_root_missing"

            def __init__(self):
                super().__init__("SECRET-EXCEPTION /abs/path")

        class FailingMigration:
            @staticmethod
            def migrate_legacy(*args, **kwargs):
                raise MigrationFailure()

        with mock.patch.object(nml_cli, "_load_optional", return_value=FailingMigration):
            rc, payload, text = self.cli("migrate", str(self.tmp / "legacy"))
        self.assert_safe_error(rc, payload, text, codes=("legacy_root_missing",), statuses=("error",))
        self.assertEqual("migration operation failed", payload["message"])
        self.assertNotIn("SECRET", text)
        self.assertNotIn("/abs/path", text)

        with mock.patch.object(
            nml_cli, "_load_optional",
            side_effect=nml_cli._CliError("unsupported", "migration module is not available"),
        ):
            rc, payload, text = self.cli("migrate", str(self.tmp / "legacy"))
        self.assert_safe_error(rc, payload, text, codes=("unsupported",))

    def test_unknown_command_never_reaches_migration_or_legacy_fallback(self):
        legacy = self.tmp / "legacy"
        legacy.mkdir()
        (legacy / "marker.txt").write_text("keep", encoding="utf-8")
        with mock.patch.object(nml_cli, "_load_optional") as loader:
            rc, payload, text = self.cli("migrate-old", str(legacy))
        self.assert_safe_error(rc, payload, text, codes=("invalid_args",))
        loader.assert_not_called()
        self.assertEqual(["marker.txt"], [p.name for p in legacy.iterdir()])

    def test_backup_and_backup_verify_real_module(self):
        self.assertEqual(0, self.cli("register", "src-1", "S", "--key", "r")[0])
        backup_path = self.tmp / "backups" / "b1.sqlite3"
        rc, payload, text = self.cli("backup", "--output", str(backup_path))
        self.assertEqual(0, rc, text)
        self.assertEqual("ok", payload["status"])
        self.assertEqual("ok", payload["result"]["status"])
        self.assertEqual("b1.sqlite3", payload["result"]["output"])
        self.assertNotIn(str(self.tmp), text)
        self.assertNotIn("AppData", text)
        self.assertTrue(backup_path.is_file())

        # Existing output is refused safely without leaking paths.
        rc, payload, text = self.cli("backup", "--output", str(backup_path))
        self.assert_safe_error(rc, payload, text, codes=("output_exists",))

        rc, payload, text = self.cli("backup-verify", str(backup_path))
        self.assertEqual(0, rc, text)
        self.assertEqual("ok", payload["status"])
        self.assertTrue(payload["result"]["ok"])
        self.assertEqual("b1.sqlite3", payload["result"]["path"])
        self.assertNotIn(str(self.tmp), text)

        # Missing and corrupt backups are blocked errors without path leakage.
        missing = str(self.tmp / "missing-backup.sqlite3")
        rc, payload, text = self.cli("backup-verify", missing)
        self.assertEqual(2, rc)
        self.assertEqual("blocked", payload["status"])
        self.assertEqual("missing_file", payload["error_code"])
        self.assertNotIn(str(self.tmp), text)
        self.assertNotIn("missing-backup", text)

        corrupt = self.tmp / "corrupt.sqlite3"
        corrupt.write_bytes(b"not a sqlite database")
        rc, payload, text = self.cli("backup-verify", str(corrupt))
        self.assertEqual(2, rc)
        self.assertEqual("blocked", payload["status"])
        self.assertNotIn(str(self.tmp), text)

    def test_backup_missing_source_and_missing_module(self):
        missing_db = str(self.tmp / "none.sqlite3")
        rc, text = run_main(["--db", missing_db, "backup", "--output", str(self.tmp / "out.sqlite3")])
        payload = parse_single_json(text)
        self.assertEqual(2, rc)
        self.assertEqual("error", payload["status"])
        self.assertEqual("source_missing", payload["error_code"])
        self.assertEqual("backup operation failed", payload["message"])
        self.assertNotIn(str(self.tmp), text)
        self.assertFalse(Path(missing_db).exists())

        with mock.patch.object(
            nml_cli, "_load_optional",
            side_effect=nml_cli._CliError("unsupported", "backup module is not available"),
        ):
            rc, payload, text = self.cli("backup", "--output", str(self.tmp / "x.sqlite3"))
        self.assert_safe_error(rc, payload, text, codes=("unsupported",))


_CORE_METHODS = (
    "create_candidate",
    "get_candidate",
    "list_candidates",
    "create_card",
    "revise_card",
    "get_card",
    "list_card_revisions",
    "approve",
    "revoke_approval",
    "search_report",
    "rebuild_index",
)
_CORE_READY = all(hasattr(SourceRepository, name) for name in _CORE_METHODS)


@unittest.skipUnless(_CORE_READY, "candidate/card/approval/search repository API not landed yet")
class FullFlowCliTests(CliTestCase):
    def _setup_source(self):
        self.assertEqual(0, self.cli("register", "src-1", "Synthetic Source", "--key", "reg")[0])
        self.assertEqual(0, self.cli("grant", "src-1", "local", "--key", "g")[0])
        self.assertEqual(
            0,
            self.cli("version", "src-1", "v1", "synthetic://ref/1", _sha(b"v1"), "--key", "v1")[0],
        )
        payload = self.write("payload.json", {"summary": "synthetic candidate"})
        content = self.write(
            "content.json",
            {
                "title": "Synthetic",
                "type": "plot",
                "mechanism": "Synthetic mechanism",
                "tags": ["synth"],
                "evidence": [{"source_id": "src-1", "version_id": "v1"}],
            },
        )
        return payload, content

    def test_source_candidate_card_approve_search_revise_and_revoke(self):
        payload_file, content_file = self._setup_source()

        rc, payload, text = self.cli(
            "candidate", "create", "c1", "--source-id", "src-1", "--version-id", "v1",
            "--payload-file", payload_file, "--key", "cand-1",
        )
        self.assertEqual(0, rc, text)
        self.assertEqual("ok", payload["status"])
        rc, payload, _ = self.cli("candidate", "show", "c1")
        self.assertEqual(0, rc)
        rc, payload, _ = self.cli("candidate", "list", "--source-id", "src-1")
        self.assertEqual(0, rc)
        self.assertGreaterEqual(len(payload["result"]), 1)

        rc, payload, text = self.cli(
            "card", "create", "m1", "--candidate", "c1", "--content-file", content_file,
            "--key", "card-1",
        )
        self.assertEqual(0, rc, text)
        rc, payload, _ = self.cli("card", "show", "m1")
        self.assertEqual(0, rc)
        rc, payload, _ = self.cli("card", "history", "m1")
        self.assertEqual(0, rc)
        self.assertGreaterEqual(len(payload["result"]), 1)

        rc, payload, text = self.cli("approve", "m1", "--revision", "1", "--key", "app-1")
        self.assertEqual(0, rc, text)

        rc, payload, text = self.cli("search", "--query", "Synthetic", "--limit", "5")
        self.assertEqual(0, rc, text)
        self.assertEqual("ok", payload["status"])
        self.assertEqual(["m1"], [card.get("card_id") or card.get("id") for card in payload["cards"]])

        rc, payload, _ = self.cli("rebuild-index", "--key", "idx-1")
        self.assertEqual(0, rc)
        rc, payload, _ = self.cli("search", "--query", "Synthetic", "--tag", "synth", "--source-id", "src-1")
        self.assertEqual(0, rc)
        self.assertEqual("ok", payload["status"])
        self.assertEqual(1, len(payload["cards"]))

        # No-match is a normal empty result.
        rc, payload, _ = self.cli("search", "--query", "zzzz-no-such-term")
        self.assertEqual(0, rc)
        self.assertIn(payload["status"], ("no_match", "filtered"))
        self.assertEqual([], payload.get("cards", []))

        # Revision invalidates the old approval binding.
        revised_content = self.write(
            "content2.json",
            {
                "title": "Changed",
                "type": "plot",
                "mechanism": "Changed mechanism",
                "tags": ["synth", "changed"],
                "evidence": [{"source_id": "src-1", "version_id": "v1"}],
            },
        )
        rc, payload, text = self.cli(
            "card", "revise", "m1", "--expected-revision", "1", "--candidate", "c1",
            "--content-file", revised_content, "--key", "rev-1",
        )
        self.assertEqual(0, rc, text)
        rc, payload, _ = self.cli("card", "history", "m1")
        self.assertEqual(0, rc)
        self.assertGreaterEqual(len(payload["result"]), 2)

        rc, payload, _ = self.cli("search", "--query", "Synthetic")
        self.assertEqual(0, rc)
        self.assertIn(payload["status"], ("no_match", "filtered"))
        self.assertEqual([], payload.get("cards", []))

        rc, payload, text = self.cli("approve", "m1", "--revision", "2", "--key", "app-2")
        self.assertEqual(0, rc, text)
        rc, payload, text = self.cli("search", "--query", "Changed")
        self.assertEqual(0, rc, text)
        self.assertEqual("ok", payload["status"])
        self.assertEqual(1, len(payload["cards"]))

        # Revoking approval removes current eligibility.
        rc, payload, text = self.cli("revoke-approval", "m1", "--key", "unapp-1")
        self.assertEqual(0, rc, text)
        rc, payload, text = self.cli("search", "--query", "Changed")
        self.assertIn(rc, (0, 2))
        if rc == 0:
            self.assertIn(payload["status"], ("no_match", "filtered"))
        self.assertEqual([], payload.get("cards", []))

        # Re-approve, then revoke source authorization: search must fail closed.
        rc, payload, text = self.cli("approve", "m1", "--revision", "2", "--key", "app-3")
        self.assertEqual(0, rc, text)
        rc, payload, text = self.cli("revoke", "src-1", "local", "--key", "rv-src")
        self.assertEqual(0, rc, text)
        rc, payload, text = self.cli("search", "--query", "Changed")
        self.assertEqual(2, rc, text)
        self.assertIn(payload["status"], ("blocked", "error"))
        self.assertEqual([], payload.get("cards", []))
        self.assertNotIn("Changed mechanism", text)
        self.assertNotIn("Traceback", text)

    def test_candidate_payload_from_stdin(self):
        payload_file, content_file = self._setup_source()
        rc, payload, text = self.cli(
            "candidate", "create", "c-stdin", "--source-id", "src-1", "--version-id", "v1",
            "--payload-file", "-", "--key", "cand-stdin",
            stdin_text=json.dumps({"summary": "from stdin"}),
        )
        self.assertEqual(0, rc, text)
        self.assertEqual("ok", payload["status"])

    def test_card_archive_and_restore_dispatch(self):
        if not (hasattr(SourceRepository, "archive_card") and hasattr(SourceRepository, "restore_card")):
            self.skipTest("archive/restore repository API not landed yet")
        payload_file, content_file = self._setup_source()
        self.assertEqual(
            0,
            self.cli("candidate", "create", "c1", "--source-id", "src-1", "--version-id", "v1",
                     "--payload-file", payload_file, "--key", "c1")[0],
        )
        self.assertEqual(
            0,
            self.cli("card", "create", "m1", "--candidate", "c1", "--content-file", content_file,
                     "--key", "m1")[0],
        )
        self.assertEqual(0, self.cli("approve", "m1", "--revision", "1", "--key", "a1")[0])
        rc, payload, text = self.cli("card", "archive", "m1", "--key", "arch-1")
        self.assertEqual(0, rc, text)
        rc, payload, text = self.cli("search", "--query", "Synthetic")
        self.assertIn(rc, (0, 2))
        if rc == 0:
            self.assertEqual([], payload["cards"])
        rc, payload, text = self.cli("card", "restore", "m1", "--key", "rest-1")
        self.assertEqual(0, rc, text)


class _IngestRepo:
    """Fake repository recording preflight and ingest calls."""

    calls = []
    inits = []
    preflights = []
    grants = ({"principal": "local", "granted": 1},)

    def __init__(self, *args, initialize=True, **kwargs):
        type(self).inits.append(initialize)
        self._db = str(args[0]) if args else "/abs/db/nml.sqlite3"

    @classmethod
    def preflight_source_ingest(cls, db_path, source_id, *, actor="local"):
        cls.preflights.append((db_path, source_id, actor))
        if source_id not in ("src-1", "src-2"):
            raise NotFound()
        if not any(grant["principal"] == actor and grant["granted"] == 1 for grant in cls.grants):
            raise Unauthorized()
        return {"source_id": source_id, "lifecycle": "active", "principal": actor, "granted": True}

    def ingest_text(
        self,
        source_id,
        version_id,
        text,
        *,
        raw_retention="allowed",
        source_ref="local-text",
        actor="local",
        idempotency_key=None,
    ):
        type(self).calls.append(
            {
                "source_id": source_id,
                "version_id": version_id,
                "text": text,
                "raw_retention": raw_retention,
                "source_ref": source_ref,
                "actor": actor,
                "idempotency_key": idempotency_key,
            }
        )
        return {
            "status": "ok",
            "source_id": source_id,
            "version_id": version_id,
            "version_order": 1,
            "source_ref": source_ref,
            "content_sha256": _sha(text.encode("utf-8")),
            "raw_retention": raw_retention,
            "raw_retained": raw_retention == "allowed",
            "anchors": [
                {
                    "anchor_id": "a0",
                    "order": 1,
                    "path": str(Path(self._db).parent / "anchor.txt"),
                    "text": "SECRET-RAW-BODY",
                }
            ],
            "paragraphs": [{"index": 0, "paragraph_text": "SECRET-RAW-BODY"}],
            "abs_path": str(Path(self._db).parent),
        }

    def close(self):
        pass


class SourceIngestCliTests(CliTestCase):
    def setUp(self):
        super().setUp()
        _IngestRepo.calls = []
        _IngestRepo.inits = []
        _IngestRepo.preflights = []

    def test_ingest_allowed_and_denied_summary_is_safe(self):
        text = self.write(
            "source.txt", b"Synthetic paragraph one.\n\nSynthetic paragraph two.\n"
        )
        with mock.patch.object(nml_cli._sqlite_source, "SourceRepository", _IngestRepo):
            rc, payload, out_text = self.cli(
                "source", "ingest", "src-1", "v1", "--text-file", text, "--key", "k1"
            )
            self.assertEqual(0, rc, out_text)
            self.assertEqual("ok", payload["status"])
            result = payload["result"]
            self.assertEqual("src-1", result["source_id"])
            self.assertEqual("v1", result["version_id"])
            self.assertEqual(1, result["version_order"])
            self.assertTrue(result["raw_retained"])
            self.assertEqual("local-text", result["source_ref"])
            self.assertEqual(1, len(result["anchors"]))
            self.assertEqual("a0", result["anchors"][0]["anchor_id"])
            # Raw source text and host paths never appear in ingest output.
            self.assertNotIn("SECRET-RAW-BODY", out_text)
            self.assertNotIn("Synthetic paragraph one", out_text)
            self.assertNotIn(str(self.tmp), out_text)
            self.assertNotIn("paragraphs", result)
            call = _IngestRepo.calls[0]
            self.assertEqual(
                "Synthetic paragraph one.\n\nSynthetic paragraph two.\n", call["text"]
            )
            self.assertEqual("allowed", call["raw_retention"])
            self.assertEqual("local-text", call["source_ref"])
            self.assertEqual("local", call["actor"])
            self.assertEqual("k1", call["idempotency_key"])
            self.assertEqual([True], _IngestRepo.inits)
            self.assertEqual([(self.db, "src-1", "local")], _IngestRepo.preflights)

            # Flat command, denied raw retention, explicit source ref.
            rc, payload, out_text = self.cli(
                "ingest", "src-2", "v1", "--text-file", text,
                "--raw-retention", "denied", "--source-ref", "synthetic://ref/2",
                "--key", "k2",
            )
            self.assertEqual(0, rc, out_text)
            self.assertFalse(payload["result"]["raw_retained"])
            self.assertEqual("denied", _IngestRepo.calls[1]["raw_retention"])
            self.assertEqual("synthetic://ref/2", _IngestRepo.calls[1]["source_ref"])
            self.assertEqual("k2", _IngestRepo.calls[1]["idempotency_key"])
            self.assertEqual([True, True], _IngestRepo.inits)
            self.assertEqual([(self.db, "src-1", "local"), (self.db, "src-2", "local")],
                             _IngestRepo.preflights)

    def test_ingest_reads_text_from_stdin(self):
        with mock.patch.object(nml_cli._sqlite_source, "SourceRepository", _IngestRepo):
            rc, payload, out_text = self.cli(
                "ingest", "src-1", "v1", "--text-file", "-", "--key", "k1",
                stdin_text="Synthetic stdin body.",
            )
        self.assertEqual(0, rc, out_text)
        self.assertEqual("Synthetic stdin body.", _IngestRepo.calls[0]["text"])
        self.assertNotIn("Synthetic stdin body", out_text)
        self.assertEqual([True], _IngestRepo.inits)
        self.assertEqual([(self.db, "src-1", "local")], _IngestRepo.preflights)

    def test_ingest_invalid_input_rejected_before_open_for_write(self):
        missing = str(self.tmp / "missing.txt")
        utf8 = self.write("bad.txt", b"\xff\xfe\x00\x01")
        huge = self.write("huge.txt", b"a" * (nml_cli.MAX_INPUT_TEXT_BYTES + 10))
        secret = self.write("secret.txt", "TOP-SECRET-INGEST-BODY")
        cases = [
            ((missing,), "invalid_input"),
            ((utf8,), "invalid_input"),
            ((huge,), "input_too_large"),
            ((secret, "--raw-retention", "maybe"), "invalid_args"),
        ]
        with mock.patch.object(nml_cli._sqlite_source, "SourceRepository", _IngestRepo):
            for index, (extra, code) in enumerate(cases):
                rc, payload, out_text = self.cli(
                    "ingest", "src-1", "v1", "--text-file", extra[0],
                    *extra[1:], "--key", f"k{index}",
                )
                self.assert_safe_error(rc, payload, out_text, codes=(code,))
                self.assertNotIn("TOP-SECRET-INGEST-BODY", out_text)
                self.assertNotIn("missing.txt", out_text)
                self.assertNotIn("secret.txt", out_text)
        self.assertEqual([], _IngestRepo.calls)
        self.assertEqual([], _IngestRepo.inits)
        self.assertEqual([(self.db, "src-1", "local")] * 3, _IngestRepo.preflights)
        self.assertFalse(Path(self.db).exists())

        # Missing --key is rejected without touching the database.
        secret_text = self.write("ok.txt", "Synthetic")
        rc, payload, out_text = self.cli(
            "ingest", "src-1", "v1", "--text-file", secret_text
        )
        self.assert_safe_error(rc, payload, out_text, codes=("invalid_args",))
        self.assertFalse(Path(self.db).exists())

    def test_ingest_denied_grant_rejected_before_input_read(self):
        text = self.write("private.txt", "Synthetic private content.")
        for grants in ((), ({"principal": "local", "granted": 0},)):
            with (
                self.subTest(grants=grants),
                mock.patch.object(nml_cli._sqlite_source, "SourceRepository", _IngestRepo),
                mock.patch.object(_IngestRepo, "grants", grants),
                mock.patch.object(nml_cli, "_read_text_input") as read_input,
            ):
                rc, payload, out_text = self.cli(
                    "source", "ingest", "src-1", "v1", "--text-file", text, "--key", "k1",
                )
                self.assert_safe_error(rc, payload, out_text, codes=("unauthorized",))
                read_input.assert_not_called()
        self.assertEqual([], _IngestRepo.inits)
        self.assertEqual([(self.db, "src-1", "local")] * 2, _IngestRepo.preflights)
        self.assertEqual([], _IngestRepo.calls)
        self.assertFalse(Path(self.db).exists())

    def test_ingest_unsupported_when_repository_lacks_method(self):
        class NoIngestRepo:
            def __init__(self, *args, **kwargs):
                pass

            def close(self):
                pass

        text = self.write("source.txt", "Synthetic text")
        with mock.patch.object(nml_cli._sqlite_source, "SourceRepository", NoIngestRepo):
            rc, payload, out_text = self.cli(
                "ingest", "src-1", "v1", "--text-file", text, "--key", "k1"
            )
        self.assert_safe_error(rc, payload, out_text, codes=("unsupported",))

    def test_anchors_and_paragraphs_readonly_dispatch(self):
        class SliceRepo:
            inits = []

            def __init__(self, *args, initialize=True, **kwargs):
                type(self).inits.append(initialize)

            def list_anchors(self, source_id, version_id, *, actor="local"):
                return [
                    {
                        "anchor_id": "a0",
                        "order": 1,
                        "source_id": source_id,
                        "version_id": version_id,
                        "actor": actor,
                        "note": str(Path(self._db).parent / "nested.txt"),
                    }
                ]

            def get_paragraphs(self, source_id, version_id, *, actor="local"):
                return [
                    {
                        "paragraph_index": 0,
                        "source_id": source_id,
                        "version_id": version_id,
                        "text": "Synthetic paragraph body.",
                    }
                ]

            def close(self):
                pass

        def factory(db_path, **kwargs):
            repo = SliceRepo(db_path, **kwargs)
            repo._db = db_path
            return repo

        with mock.patch.object(nml_cli._sqlite_source, "SourceRepository", factory):
            rc, payload, out_text = self.cli("source", "anchors", "src-1", "v1")
            self.assertEqual(0, rc, out_text)
            anchor = payload["result"][0]
            self.assertEqual("a0", anchor["anchor_id"])
            self.assertEqual("local", anchor["actor"])
            self.assertEqual("nested.txt", anchor["note"])
            self.assertNotIn(str(self.tmp), out_text)

            rc, payload, out_text = self.cli("paragraphs", "src-1", "v1")
            self.assertEqual(0, rc, out_text)
            self.assertEqual(
                "Synthetic paragraph body.", payload["result"][0]["text"]
            )
        self.assertEqual([False, False], SliceRepo.inits)

    def test_anchors_and_paragraphs_missing_method_and_missing_db(self):
        class EmptyRepo:
            def __init__(self, *args, **kwargs):
                pass

            def close(self):
                pass

        with mock.patch.object(nml_cli._sqlite_source, "SourceRepository", EmptyRepo):
            for command in (("anchors", "s", "v"), ("paragraphs", "s", "v")):
                rc, payload, out_text = self.cli(*command)
                self.assert_safe_error(rc, payload, out_text, codes=("unsupported",))

        for command in (
            ("source", "anchors", "src-1", "v1"),
            ("source", "paragraphs", "src-1", "v1"),
        ):
            rc, payload, out_text = self.cli(*command)
            self.assert_safe_error(rc, payload, out_text, codes=("not_found",))
            self.assertFalse(Path(self.db).exists(), command)


class _FakePipelineModule:
    def __init__(self, report=None, *, exc=None, provider_mode="positional"):
        self.report = (
            report
            if report is not None
            else {
                "status": "ok",
                "ok": True,
                "run_id": "run-1",
                "source_id": "src-1",
                "version_id": "v1",
                "steps": [{"stage": "extract", "status": "ok"}],
                "raw_text": "SECRET-RAW-PIPELINE-BODY",
                "full_text": "SECRET-RAW-PIPELINE-BODY",
                "report_path": str(Path(__file__).resolve().parent / "report.json"),
            }
        )
        self.exc = exc
        self.calls = []
        module = self

        if provider_mode == "positional":
            class OfflineFixtureExtractProvider:
                def __init__(self, fixture):
                    module.calls.append(("extract_provider", fixture))
                    self.fixture = fixture

            class OfflineFixtureDistillProvider:
                def __init__(self, fixture):
                    module.calls.append(("distill_provider", fixture))
                    self.fixture = fixture
        else:
            class OfflineFixtureExtractProvider:
                def __init__(self, *, fixture):
                    module.calls.append(("extract_provider", fixture))
                    self.fixture = fixture

            class OfflineFixtureDistillProvider:
                def __init__(self, *, fixture):
                    module.calls.append(("distill_provider", fixture))
                    self.fixture = fixture

        self.OfflineFixtureExtractProvider = OfflineFixtureExtractProvider
        self.OfflineFixtureDistillProvider = OfflineFixtureDistillProvider

    def run_pipeline(
        self,
        repository,
        source_id,
        version_id,
        extract_provider,
        distill_provider,
        **kwargs,
    ):
        self.calls.append(
            {
                "repository": repository,
                "source_id": source_id,
                "version_id": version_id,
                "extract_fixture": extract_provider.fixture,
                "distill_fixture": distill_provider.fixture,
                "kwargs": kwargs,
            }
        )
        if self.exc is not None:
            raise self.exc
        return dict(self.report)


class PipelineCliTests(CliTestCase):
    def _fixtures(self):
        extract = self.write("extract.json", {"candidates": [{"title": "Synthetic"}]})
        distill = self.write("distill.json", {"drafts": [{"title": "Synthetic draft"}]})
        return extract, distill

    def test_dry_run_does_not_require_key_or_write(self):
        # Dry-run against a missing database is fail-closed and creates nothing.
        extract, distill = self._fixtures()
        module = _FakePipelineModule()
        with mock.patch.object(nml_cli, "_load_optional", return_value=module):
            rc, payload, out_text = self.cli(
                "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
                "--extract-file", extract, "--distill-file", distill, "--dry-run",
            )
        self.assert_safe_error(rc, payload, out_text, codes=("not_found",))
        self.assertFalse(Path(self.db).exists())
        self.assertEqual([], [c for c in module.calls if isinstance(c, dict)])

        # With an existing database the dry-run runs read-only and needs no key.
        self.assertEqual(0, self.cli("register", "src-1", "S", "--key", "r")[0])
        module = _FakePipelineModule()
        with mock.patch.object(nml_cli, "_load_optional", return_value=module):
            rc, payload, out_text = self.cli(
                "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
                "--extract-file", extract, "--distill-file", distill,
                "--run-id", "run-1", "--dry-run",
            )
        self.assertEqual(0, rc, out_text)
        self.assertEqual("ok", payload["status"])
        self.assertEqual("run-1", payload["result"]["run_id"])
        # Raw text fields and absolute host paths are stripped from the report.
        self.assertNotIn("SECRET-RAW-PIPELINE-BODY", out_text)
        self.assertNotIn("raw_text", payload["result"])
        self.assertNotIn(str(self.tmp), out_text)
        self.assertEqual("report.json", payload["result"]["report_path"])
        call = [c for c in module.calls if isinstance(c, dict)][0]
        self.assertEqual("src-1", call["source_id"])
        self.assertEqual("v1", call["version_id"])
        self.assertEqual({"candidates": [{"title": "Synthetic"}]}, call["extract_fixture"])
        self.assertEqual({"drafts": [{"title": "Synthetic draft"}]}, call["distill_fixture"])
        self.assertTrue(call["kwargs"]["dry_run"])
        self.assertIsNone(call["kwargs"]["idempotency_key"])
        self.assertEqual("run-1", call["kwargs"]["run_id"])
        self.assertEqual("local", call["kwargs"]["actor"])

    def test_pipeline_run_requires_key_unless_dry_run(self):
        extract, distill = self._fixtures()
        module = _FakePipelineModule()
        with mock.patch.object(nml_cli, "_load_optional", return_value=module):
            rc, payload, out_text = self.cli(
                "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
                "--extract-file", extract, "--distill-file", distill,
            )
        self.assert_safe_error(rc, payload, out_text, codes=("invalid_args",))
        self.assertEqual([], module.calls)
        self.assertFalse(Path(self.db).exists())

    def test_pipeline_run_with_key_dispatches_and_never_approves(self):
        self.assertEqual(0, self.cli("register", "src-1", "S", "--key", "r")[0])
        extract, distill = self._fixtures()
        module = _FakePipelineModule()
        with mock.patch.object(nml_cli, "_load_optional", return_value=module):
            rc, payload, out_text = self.cli(
                "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
                "--extract-file", extract, "--distill-file", distill,
                "--run-id", "run-7", "--key", "pipe-1",
            )
        self.assertEqual(0, rc, out_text)
        self.assertEqual("ok", payload["status"])
        call = [c for c in module.calls if isinstance(c, dict)][0]
        self.assertFalse(call["kwargs"]["dry_run"])
        self.assertEqual("pipe-1", call["kwargs"]["idempotency_key"])
        self.assertEqual("run-7", call["kwargs"]["run_id"])
        # No approval command is ever invoked by the pipeline CLI path.
        rc, payload, _ = self.cli("card", "show", "any-card")
        self.assertEqual(2, rc)
        self.assertEqual("not_found", payload["error_code"])
        self.assertNotIn("approved", out_text)

    def test_pipeline_keyword_only_provider_constructor_supported(self):
        self.assertEqual(0, self.cli("register", "src-1", "S", "--key", "r")[0])
        extract, distill = self._fixtures()
        module = _FakePipelineModule(provider_mode="keyword")
        with mock.patch.object(nml_cli, "_load_optional", return_value=module):
            rc, payload, out_text = self.cli(
                "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
                "--extract-file", extract, "--distill-file", distill,
                "--dry-run",
            )
        self.assertEqual(0, rc, out_text)

    def test_pipeline_failed_blocked_and_exception_mapping(self):
        self.assertEqual(0, self.cli("register", "src-1", "S", "--key", "r")[0])
        extract, distill = self._fixtures()
        cases = [
            ({"status": "blocked", "ok": False, "reasons": ["missing_anchor"]},
             "blocked", "pipeline_blocked"),
            ({"status": "failed", "ok": False, "stage": "extract"},
             "error", "pipeline_failed"),
            ({"status": "error", "ok": False}, "error", "pipeline_failed"),
            ({"status": "ok", "ok": False}, "error", "pipeline_failed"),
        ]
        for report, status, code in cases:
            module = _FakePipelineModule(report=report)
            with mock.patch.object(nml_cli, "_load_optional", return_value=module):
                rc, payload, out_text = self.cli(
                    "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
                    "--extract-file", extract, "--distill-file", distill, "--key", "k",
                )
            self.assertEqual(2, rc, out_text)
            self.assertEqual(status, payload["status"])
            self.assertEqual(code, payload["error_code"])
            self.assertFalse(payload["ok"])
            self.assertEqual(report, payload["result"])

        secret = "SECRET-EXCEPTION /abs/sensitive/path SELECT * FROM approvals"
        module = _FakePipelineModule(exc=RuntimeError(secret))
        with mock.patch.object(nml_cli, "_load_optional", return_value=module):
            rc, payload, out_text = self.cli(
                "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
                "--extract-file", extract, "--distill-file", distill, "--key", "k",
            )
        self.assertEqual(1, rc)
        self.assertEqual("internal_error", payload["error_code"])
        self.assertNotIn("SECRET", out_text)
        self.assertNotIn("/abs/sensitive", out_text)
        self.assertNotIn("SELECT", out_text)

        class DomainFailure(Exception):
            code = "invariant_violation"

            def __init__(self):
                super().__init__("SECRET-DOMAIN /abs/path")

        module = _FakePipelineModule(exc=DomainFailure())
        with mock.patch.object(nml_cli, "_load_optional", return_value=module):
            rc, payload, out_text = self.cli(
                "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
                "--extract-file", extract, "--distill-file", distill, "--key", "k",
            )
        self.assertEqual(2, rc)
        self.assertEqual("blocked", payload["status"])
        self.assertEqual("invariant_violation", payload["error_code"])
        self.assertNotIn("SECRET", out_text)

    def test_pipeline_fixture_input_validation_before_repo(self):
        extract, distill = self._fixtures()
        bad = self.write("bad.json", "{not json")
        array = self.write("array.json", "[]")
        nan = self.write("nan.json", '{"x": NaN}')
        utf8 = self.write("utf8.json", b"\xff\xfe\x00\x01")
        secret = self.write("secret.json", '{"secret": "TOP-SECRET-FIXTURE"')
        huge = self.write("huge.json", b'{"x":"' + b"a" * (nml_cli.MAX_INPUT_JSON_BYTES + 10) + b'"}')
        missing = str(self.tmp / "missing.json")
        cases = [
            ((bad, extract), "invalid_input"),
            ((extract, array), "invalid_input"),
            ((nan, extract), "invalid_input"),
            ((utf8, extract), "invalid_input"),
            ((secret, extract), "invalid_input"),
            ((extract, missing), "invalid_input"),
            ((huge, extract), "input_too_large"),
            ((extract, huge), "input_too_large"),
            (("-", "-"), "invalid_input"),
        ]
        module = _FakePipelineModule()
        with mock.patch.object(nml_cli, "_load_optional", return_value=module):
            for index, ((extract_path, distill_path), code) in enumerate(cases):
                rc, payload, out_text = self.cli(
                    "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
                    "--extract-file", extract_path, "--distill-file", distill_path,
                    "--key", f"k{index}",
                )
                self.assert_safe_error(rc, payload, out_text, codes=(code,))
                self.assertNotIn("TOP-SECRET-FIXTURE", out_text)
                self.assertNotIn("missing.json", out_text)
        self.assertEqual([], module.calls)
        self.assertFalse(Path(self.db).exists())

    def test_pipeline_stdin_fixture_and_missing_module(self):
        self.assertEqual(0, self.cli("register", "src-1", "S", "--key", "r")[0])
        distill = self.write("distill.json", {"drafts": []})
        module = _FakePipelineModule()
        with mock.patch.object(nml_cli, "_load_optional", return_value=module):
            rc, payload, out_text = self.cli(
                "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
                "--extract-file", "-", "--distill-file", distill, "--dry-run",
                stdin_text=json.dumps({"candidates": [{"from": "stdin"}]}),
            )
        self.assertEqual(0, rc, out_text)
        call = [c for c in module.calls if isinstance(c, dict)][0]
        self.assertEqual({"candidates": [{"from": "stdin"}]}, call["extract_fixture"])

        extract, distill = self._fixtures()
        with mock.patch.object(
            nml_cli, "_load_optional",
            side_effect=nml_cli._CliError("unsupported", "pipeline module is not available"),
        ):
            rc, payload, out_text = self.cli(
                "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
                "--extract-file", extract, "--distill-file", distill, "--key", "k",
            )
        self.assert_safe_error(rc, payload, out_text, codes=("unsupported",))

    def test_pipeline_missing_provider_and_missing_run_function(self):
        self.assertEqual(0, self.cli("register", "src-1", "S", "--key", "r")[0])
        extract, distill = self._fixtures()

        class NoProviderModule:
            @staticmethod
            def run_pipeline(*args, **kwargs):
                raise AssertionError("must not run")

        with mock.patch.object(nml_cli, "_load_optional", return_value=NoProviderModule):
            rc, payload, out_text = self.cli(
                "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
                "--extract-file", extract, "--distill-file", distill, "--key", "k",
            )
        self.assert_safe_error(rc, payload, out_text, codes=("unsupported",))

        module = _FakePipelineModule()
        module.run_pipeline = None
        with mock.patch.object(nml_cli, "_load_optional", return_value=module):
            rc, payload, out_text = self.cli(
                "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
                "--extract-file", extract, "--distill-file", distill, "--key", "k",
            )
        self.assert_safe_error(rc, payload, out_text, codes=("unsupported",))

    def test_pipeline_invalid_fixture_shape_is_input_error(self):
        self.assertEqual(0, self.cli("register", "src-1", "S", "--key", "r")[0])
        extract, distill = self._fixtures()

        class ShapeErrorModule:
            class OfflineFixtureExtractProvider:
                def __init__(self, fixture):
                    pass

            class OfflineFixtureDistillProvider:
                def __init__(self, fixture):
                    raise ValueError("SECRET-SHAPE-DETAIL /abs/path")

            @staticmethod
            def run_pipeline(*args, **kwargs):
                raise AssertionError("must not run")

        with mock.patch.object(nml_cli, "_load_optional", return_value=ShapeErrorModule):
            rc, payload, out_text = self.cli(
                "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
                "--extract-file", extract, "--distill-file", distill, "--key", "k",
            )
        self.assert_safe_error(rc, payload, out_text, codes=("invalid_input",))
        self.assertNotIn("SECRET-SHAPE-DETAIL", out_text)
        self.assertNotIn("/abs/path", out_text)

    def test_pipeline_show_and_list_readonly_dispatch(self):
        class RunsRepo:
            inits = []
            filters = []

            def __init__(self, *args, initialize=True, **kwargs):
                type(self).inits.append(initialize)

            def get_pipeline_run(self, run_id):
                if run_id != "run-1":
                    return None
                return {
                    "run_id": "run-1",
                    "status": "ok",
                    "source_id": "src-1",
                    "version_id": "v1",
                    "raw_text": "SECRET-RAW-RUN",
                    "artifact": str(Path(self._db).parent / "report.json"),
                }

            def list_pipeline_runs(self, source_id=None, version_id=None):
                type(self).filters.append((source_id, version_id))
                return [{"run_id": "run-1", "source_id": source_id, "version_id": version_id}]

            def close(self):
                pass

        def factory(db_path, **kwargs):
            repo = RunsRepo(db_path, **kwargs)
            repo._db = db_path
            return repo

        with mock.patch.object(nml_cli._sqlite_source, "SourceRepository", factory):
            rc, payload, out_text = self.cli("pipeline", "show", "run-1")
            self.assertEqual(0, rc, out_text)
            self.assertEqual("run-1", payload["result"]["run_id"])
            self.assertEqual("report.json", payload["result"]["artifact"])
            self.assertNotIn("SECRET-RAW-RUN", out_text)
            self.assertNotIn(str(self.tmp), out_text)

            rc, payload, out_text = self.cli("pipeline", "show", "run-missing")
            self.assert_safe_error(rc, payload, out_text, codes=("not_found",))

            rc, payload, out_text = self.cli(
                "pipeline", "list", "--source-id", "src-1", "--version-id", "v1"
            )
            self.assertEqual(0, rc, out_text)
            self.assertEqual(
                [{"run_id": "run-1", "source_id": "src-1", "version_id": "v1"}],
                payload["result"],
            )
            rc, payload, out_text = self.cli("pipeline", "list")
            self.assertEqual(0, rc, out_text)
        self.assertEqual([False, False, False, False], RunsRepo.inits)
        self.assertEqual([("src-1", "v1"), (None, None)], RunsRepo.filters)

    def test_pipeline_show_list_missing_method_missing_db_and_bad_args(self):
        class EmptyRepo:
            def __init__(self, *args, **kwargs):
                pass

            def close(self):
                pass

        with mock.patch.object(nml_cli._sqlite_source, "SourceRepository", EmptyRepo):
            for command in (("pipeline", "show", "r1"), ("pipeline", "list")):
                rc, payload, out_text = self.cli(*command)
                self.assert_safe_error(rc, payload, out_text, codes=("unsupported",))

        for command in (("pipeline", "show", "r1"), ("pipeline", "list")):
            rc, payload, out_text = self.cli(*command)
            self.assert_safe_error(rc, payload, out_text, codes=("not_found",))
            self.assertFalse(Path(self.db).exists(), command)

        for command in (
            ("pipeline",),
            ("pipeline", "run", "--source-id", "s1"),
            ("pipeline", "show"),
            ("pipeline", "list", "--unknown"),
        ):
            rc, payload, out_text = self.cli(*command)
            self.assert_safe_error(rc, payload, out_text, codes=("invalid_args",))
            self.assertFalse(Path(self.db).exists(), command)


_SOURCE_TEXT_READY = all(
    hasattr(SourceRepository, name)
    for name in ("ingest_text", "list_anchors", "get_paragraphs")
)
_PIPELINE_READY = all(
    hasattr(SourceRepository, name)
    for name in (
        "ingest_text",
        "save_pipeline_run",
        "get_pipeline_run",
        "list_pipeline_runs",
    )
)


@unittest.skipUnless(_SOURCE_TEXT_READY, "source text ingest/anchors API not landed yet")
class SourceTextIntegrationTests(CliTestCase):
    def _setup(self, source_id="src-1"):
        self.assertEqual(0, self.cli("register", source_id, "Synthetic Source", "--key", f"reg-{source_id}")[0])
        self.assertEqual(0, self.cli("grant", source_id, "local", "--key", f"grant-{source_id}")[0])

    def test_ingest_anchors_paragraphs_roundtrip(self):
        self._setup("src-1")
        text = self.write(
            "sample.txt",
            "第一段合成内容，用于测试锚点。\n\n第二段合成内容，包含另一段文字。\n",
        )
        rc, payload, out_text = self.cli(
            "source", "ingest", "src-1", "v1", "--text-file", text, "--key", "ing-1"
        )
        self.assertEqual(0, rc, out_text)
        result = payload["result"]
        self.assertEqual("src-1", result.get("source_id", "src-1"))
        self.assertEqual("v1", result.get("version_id", "v1"))
        self.assertTrue(result.get("raw_retained", result.get("raw_retention") == "allowed"))
        self.assertGreaterEqual(len(result.get("anchors", [])), 1)
        self.assertNotIn(str(self.tmp), out_text)
        self.assertNotIn("第一段合成内容", out_text)

        rc, payload, out_text = self.cli("source", "anchors", "src-1", "v1")
        self.assertEqual(0, rc, out_text)
        anchors = payload["result"]
        if isinstance(anchors, dict):
            anchors = anchors.get("anchors", [])
        self.assertGreaterEqual(len(anchors), 1)
        self.assertNotIn(str(self.tmp), out_text)

        rc, payload, out_text = self.cli("source", "paragraphs", "src-1", "v1")
        self.assertEqual(0, rc, out_text)
        paragraphs = payload["result"]
        if isinstance(paragraphs, dict):
            paragraphs = paragraphs.get("paragraphs", [])
        self.assertGreaterEqual(len(paragraphs), 1)
        joined = json.dumps(paragraphs, ensure_ascii=False)
        self.assertIn("合成内容", joined)

        # Denied raw retention must not claim retained raw text.
        self._setup("src-2")
        rc, payload, out_text = self.cli(
            "source", "ingest", "src-2", "v1", "--text-file", text,
            "--raw-retention", "denied", "--key", "ing-2",
        )
        self.assertEqual(0, rc, out_text)
        self.assertFalse(
            payload["result"].get("raw_retained", payload["result"].get("raw_retention") == "allowed")
        )

    def test_ingest_unknown_source_is_safe_error(self):
        self.assertEqual(0, self.cli("register", "src-1", "S", "--key", "r")[0])
        text = self.write("sample.txt", "合成文本")
        rc, payload, out_text = self.cli(
            "source", "ingest", "src-1", "v1", "--text-file", text, "--key", "ing-1"
        )
        self.assertEqual(2, rc, out_text)
        self.assertIn(payload["status"], ("error", "blocked"))
        self.assertFalse(payload["ok"])
        self.assertNotIn("Traceback", out_text)
        self.assertNotIn(str(self.tmp), out_text)

    def make_v5_database(self, *, drop_required_trigger=False):
        self._setup("legacy-src")
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DROP TABLE collection_watermarks")
            db.execute("DROP TABLE collection_sync_locks")
            db.execute("UPDATE schema_meta SET schema_version=5 WHERE singleton=1")
            if drop_required_trigger:
                db.execute("DROP TRIGGER events_no_update")

    def test_ingest_authorized_v5_upgrades_only_after_input_is_read(self):
        self.make_v5_database()
        body = "Synthetic body for v5 source ingest."
        text = self.write("legacy-input.txt", body)
        original_read = nml_cli._read_text_input

        def read_with_schema_check(path):
            with contextlib.closing(sqlite3.connect(self.db)) as db:
                self.assertEqual((5,), db.execute("SELECT schema_version FROM schema_meta").fetchone())
            return original_read(path)

        with mock.patch.object(nml_cli, "_read_text_input", side_effect=read_with_schema_check) as read:
            rc, payload, out_text = self.cli(
                "source", "ingest", "legacy-src", "v1", "--text-file", text, "--key", "legacy-ingest",
            )
        self.assertEqual(0, rc, out_text)
        read.assert_called_once_with(text)
        self.assertEqual("legacy-src", payload["result"]["source_id"])
        self.assertNotIn(body, out_text)
        with SourceRepository(self.db, initialize=False) as repo:
            self.assertEqual(SCHEMA_VERSION, repo.status()["schema_version"])
            self.assertTrue(repo.doctor()["ok"])
            paragraph, = repo.get_paragraphs("legacy-src", "v1")
            self.assertEqual(("p0001", body), (paragraph["anchor"], paragraph["text"]))

    def test_ingest_v5_missing_required_trigger_blocks_before_input_read(self):
        self.make_v5_database(drop_required_trigger=True)
        text = self.write("private-legacy.txt", "Synthetic body from an invalid v5 authority.")
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            before = tuple(db.iterdump())
        with mock.patch.object(nml_cli, "_read_text_input") as read:
            rc, payload, out_text = self.cli(
                "source", "ingest", "legacy-src", "v1", "--text-file", text, "--key", "legacy-ingest",
            )
        self.assert_safe_error(rc, payload, out_text, codes=("schema_mismatch",))
        self.assertNotIn("private-legacy.txt", out_text)
        read.assert_not_called()
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(before, tuple(db.iterdump()))


@unittest.skipUnless(_PIPELINE_READY, "pipeline module/repository API not landed yet")
class PipelineIntegrationTests(CliTestCase):
    def test_pipeline_dry_run_and_run_show_list(self):
        try:
            from storyloom import pipeline as pipeline_module
        except ImportError:
            self.skipTest("pipeline module not landed yet")
        if not callable(getattr(pipeline_module, "run_pipeline", None)):
            self.skipTest("pipeline run_pipeline not available")

        self.assertEqual(0, self.cli("register", "src-1", "Synthetic Source", "--key", "r")[0])
        self.assertEqual(0, self.cli("grant", "src-1", "local", "--key", "g")[0])
        text = self.write("sample.txt", "Synthetic paragraph one.\n\nSynthetic paragraph two.\n")
        rc, payload, out_text = self.cli(
            "source", "ingest", "src-1", "v1", "--text-file", text, "--key", "ing"
        )
        self.assertEqual(0, rc, out_text)
        extract = self.write("extract.json", {"candidates": [], "warnings": []})
        distill = self.write("distill.json", {"cards": []})

        rc, payload, out_text = self.cli(
            "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
            "--extract-file", extract, "--distill-file", distill, "--dry-run",
        )
        self.assertEqual(0, rc, out_text)
        self.assertNotIn(str(self.tmp), out_text)
        self.assertNotIn("Traceback", out_text)

        rc, payload, out_text = self.cli(
            "pipeline", "run", "--source-id", "src-1", "--version-id", "v1",
            "--extract-file", extract, "--distill-file", distill,
            "--run-id", "run-1", "--key", "run-key-1",
        )
        self.assertEqual(0, rc, out_text)
        self.assertEqual("ok", payload["status"])

        rc, payload, out_text = self.cli("pipeline", "show", "run-1")
        self.assertEqual(0, rc, out_text)
        rc, payload, out_text = self.cli("pipeline", "list", "--source-id", "src-1")
        self.assertEqual(0, rc, out_text)
        self.assertGreaterEqual(len(payload["result"]), 1)
        self.assertNotIn(str(self.tmp), out_text)


if __name__ == "__main__":
    unittest.main()
