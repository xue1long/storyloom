"""Offline engineering tests for explicit backup/restore and legacy migration.

All data is synthetic and lives in TemporaryDirectory. No network or model
calls are made. Core Repository tests are skipped only if the extended
candidate/card API has not been integrated yet.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT))

from storyloom import backup as backup_mod
from storyloom import migration as migration_mod
from storyloom.backup import (
    BackupError,
    backup_database,
    restore_backup,
    verify_backup,
)
from storyloom.sqlite_source import SourceRepository

FIXED_TIME = "2026-01-01T00:00:00+00:00"
CORE_CARD_API = all(
    hasattr(SourceRepository, name)
    for name in ("create_candidate", "create_card", "approve")
)


def digest_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def anchors_for(text: str) -> tuple[str, list[dict[str, str]]]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    chunks = [re.sub(r"\s+", " ", part).strip() for part in re.split(r"\n\s*\n", normalized) if part.strip()]
    return normalized, [
        {"anchor": f"p{index:04d}", "text_sha256": digest_text(chunk)}
        for index, chunk in enumerate(chunks, 1)
    ]


def tree_snapshot(root: Path) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    if not root.exists():
        return result
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


def db_counts(db_path: Path) -> dict[str, int]:
    tables = (
        "sources", "source_grants", "source_versions", "candidates",
        "material_cards", "card_revisions", "approvals", "migration_runs",
    )
    uri = db_path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        counts = {}
        for table in tables:
            try:
                counts[table] = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.Error:
                counts[table] = -1
        return counts
    finally:
        connection.close()


def db_rows(db_path: Path, sql: str, params: tuple = ()):
    uri = db_path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(sql, params).fetchall()]
    finally:
        connection.close()


class LegacyFixture:
    """Builds a synthetic legacy root matching the baseline nml.py layout."""

    def __init__(self, root: Path):
        self.root = root
        self.config = {"schema_version": 1, "inbox": "inbox", "sources": []}
        (root / "config").mkdir(parents=True, exist_ok=True)
        (root / "data" / "production").mkdir(parents=True, exist_ok=True)

    def _flush_config(self) -> None:
        path = self.root / "config" / "sources.local.json"
        path.write_text(json.dumps(self.config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def add_source(
        self,
        source_id: str,
        text: str,
        *,
        title: str | None = None,
        access: str = "allowed",
        processing: str = "allowed",
        raw_retention: str = "allowed",
        rights_basis: str = "synthetic-test-only",
        enabled: bool = True,
        version_order: int | None = None,
        corrupt_content_hash: bool = False,
        tamper_content_file: bool = False,
    ) -> dict:
        title = title or f"Synthetic {source_id}"
        if not any(entry.get("source_id") == source_id for entry in self.config["sources"]):
            self.config["sources"].append({
                "source_id": source_id,
                "title": title,
                "locator": source_id + ".txt",
                "access": access,
                "processing": processing,
                "raw_retention": raw_retention,
                "rights_basis": rights_basis,
                "enabled": enabled,
            })
        else:
            self.config["sources"] = [
                entry if entry.get("source_id") != source_id else {
                    **entry, "title": title, "access": access, "processing": processing,
                    "raw_retention": raw_retention, "rights_basis": rights_basis, "enabled": enabled,
                }
                for entry in self.config["sources"]
            ]
        normalized, anchors = anchors_for(text)
        content_hash = digest_text(normalized)
        version_id = "v-" + content_hash[:16]
        source_dir = self.root / "data" / "production" / "sources" / source_id
        source_dir.mkdir(parents=True, exist_ok=True)
        content_ref = None
        if raw_retention == "allowed":
            content_ref = version_id + ".txt"
            body = normalized
            if tamper_content_file:
                body = normalized + "\nTAMPERED"
            with (source_dir / content_ref).open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(body)
        record = {
            "schema_version": 1,
            "source_id": source_id,
            "title": title,
            "locator_sha256": digest_text(source_id + ".txt"),
            "version_id": version_id,
            "retrieved_at": FIXED_TIME,
            "content_hash": ("0" * 64) if corrupt_content_hash else content_hash,
            "rights": {
                "access": access,
                "processing": processing,
                "raw_retention": raw_retention,
                "rights_basis": rights_basis,
            },
            "state": "ready",
            "anchors": anchors,
            "content_ref": content_ref,
        }
        if version_order is not None:
            record["version_order"] = version_order
        (source_dir / (version_id + ".json")).write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        self._flush_config()
        return record

    def add_candidate(
        self,
        *,
        source_id: str,
        version_id: str,
        evidence: list[dict],
        card_type: str = "conflict",
        summary: str = "Synthetic repeated mechanism",
        candidate_id: str | None = None,
        status: str = "candidate",
    ) -> tuple[str, dict]:
        candidate = {
            "source_id": source_id,
            "version_id": version_id,
            "type": card_type,
            "summary": summary,
            "observed_facts": ["Synthetic observation"],
            "interpretation": summary,
            "evidence": evidence,
            "uncertainties": ["synthetic fixture only"],
            "potential_use": ["synthetic use"],
        }
        if candidate_id is None:
            ident = digest_text(canonical({
                k: candidate.get(k) for k in ("source_id", "version_id", "type", "summary", "evidence")
            }))[:20]
            candidate_id = "CAND-" + ident
        candidate = {
            **candidate,
            "schema_version": 1,
            "candidate_id": candidate_id,
            "status": status,
            "created_at": FIXED_TIME,
        }
        directory = self.root / "data" / "production" / "candidates"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / (candidate_id + ".json")).write_text(
            json.dumps(candidate, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return candidate_id, candidate

    def make_draft_record(
        self,
        *,
        candidate_id: str,
        evidence: list[dict],
        title: str = "License expansion triggers rule conflict",
        mechanism: str = "Repeatable scarce license becomes paid service and challenges rules.",
        card_type: str = "conflict",
    ) -> dict:
        card = {
            "type": card_type,
            "title": title,
            "tags": ["synthetic", "rule"],
            "mechanism": mechanism,
            "conditions": ["license repeatable"],
            "use_cases": ["escalate small event"],
            "limits": ["not valid when license unique"],
            "original_example": "Synthetic example only.",
            "evidence": evidence,
            "uncertainties": ["synthetic only"],
        }
        ident = digest_text(canonical({
            "type": card.get("type"), "title": card.get("title"),
            "mechanism": card.get("mechanism"), "evidence": card.get("evidence"),
        }))[:20]
        card.update({
            "schema_version": 1,
            "draft_id": "DRAFT-" + ident,
            "id": "MAT-" + ident,
            "revision": 1,
            "status": "draft",
            "candidate_ids": [candidate_id],
            "submitted_at": FIXED_TIME,
        })
        return card

    def add_draft_file(self, record: dict, *, stem: str | None = None) -> None:
        directory = self.root / "data" / "production" / "drafts"
        directory.mkdir(parents=True, exist_ok=True)
        filename = (stem or record["draft_id"]) + ".json"
        (directory / filename).write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def add_card_file(self, record: dict, *, status: str | None = None, review: dict | None = None, stem: str | None = None) -> dict:
        directory = self.root / "data" / "production" / "cards"
        directory.mkdir(parents=True, exist_ok=True)
        card = copy.deepcopy(record)
        card["status"] = status or "approved"
        if review is not None:
            card["review"] = review
        elif card["status"] == "approved":
            card["review"] = {
                "reviewer": "Synthetic Reviewer",
                "strategy": "explicit-human-cli-approval",
                "reviewed_at": FIXED_TIME,
                "decision": "approved",
            }
        filename = (stem or card["id"]) + ".json"
        (directory / filename).write_text(
            json.dumps(card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return card


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = self.root / "nml.sqlite3"
        self.repo = SourceRepository(self.db)
        self.repo.register("src-1", "Source One", idempotency_key="reg-1")
        self.repo.grant("src-1", "local", idempotency_key="g-1")
        self.sha = "sha256:" + digest_text("synthetic source content")
        self.repo.version("src-1", "v1", "https://example.invalid/a", self.sha, idempotency_key="v-1")

    def tearDown(self):
        try:
            self.repo.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def test_backup_uses_consistency_api_verifies_and_restores(self):
        # Keep the repository connection open so committed pages may still be
        # in an active WAL file; backup must capture committed state.
        wal = Path(str(self.db) + "-wal")
        self.assertTrue(wal.exists())
        out = self.root / "nested" / "backups" / "first.bak"
        meta = backup_database(self.db, out, expected_schema_version=self.repo.status()["schema_version"])
        self.assertEqual("ok", meta["status"])
        self.assertEqual(str(out), meta["output"])
        self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), meta["sha256"])
        self.assertEqual(out.stat().st_size, meta["bytes"])
        self.assertEqual(self.repo.status()["schema_version"], meta["schema_version"])
        verified = verify_backup(out, expected_schema_version=meta["schema_version"])
        self.assertTrue(verified["ok"], verified)
        self.assertEqual("ok", verified["status"])
        self.assertEqual(meta["sha256"], verified["sha256"])
        self.assertEqual([], verified["errors"])
        backup_rows = db_rows(out, "SELECT source_id FROM sources")
        self.assertEqual([{"source_id": "src-1"}], backup_rows)
        self.assertEqual(0, db_rows(out, "SELECT COUNT(*) AS c FROM migration_runs")[0]["c"])

        # Refuse overwrite by default; explicit force replaces atomically.
        old_bytes = out.read_bytes()
        with self.assertRaises(BackupError) as ctx:
            backup_database(self.db, out)
        self.assertEqual("output_exists", ctx.exception.code)
        self.assertEqual(old_bytes, out.read_bytes())
        with self.assertRaises(BackupError) as ctx:
            backup_database(self.db, self.db)
        self.assertEqual("same_path", ctx.exception.code)
        self.repo.close()
        meta2 = backup_database(self.db, out, force=True)
        self.assertEqual("ok", meta2["status"])

        # Mutate the authority, then restore explicitly with force.
        connection = sqlite3.connect(self.db)
        connection.execute("DELETE FROM sources")
        connection.commit()
        connection.close()
        with self.assertRaises(BackupError) as ctx:
            restore_backup(out, self.db)
        self.assertEqual("target_exists", ctx.exception.code)
        restored = restore_backup(out, self.db, force=True, expected_schema_version=meta["schema_version"])
        self.assertEqual("ok", restored["status"])
        self.assertEqual(meta2["sha256"], restored["sha256"])
        self.assertEqual([{"source_id": "src-1"}], db_rows(self.db, "SELECT source_id FROM sources"))
        self.assertTrue(verify_backup(self.db)["ok"])
        # Reopen through the public repository to confirm schema compatibility.
        reopened = SourceRepository(self.db, initialize=False)
        try:
            restored_version = reopened.query_version("src-1", "v1")
            self.assertEqual("v1", restored_version["version_id"])
            self.assertEqual(1, restored_version["version_order"])
            self.assertEqual(self.sha, restored_version["content_sha256"])
            self.assertEqual("active", restored_version["lifecycle"])
        finally:
            reopened.close()

    def test_backup_refuses_missing_source_and_cleans_partial_temp(self):
        with self.assertRaises(BackupError) as ctx:
            backup_database(self.root / "missing.sqlite3", self.root / "out.bak")
        self.assertEqual("source_missing", ctx.exception.code)
        self.assertFalse((self.root / "out.bak").exists())

        bad = self.root / "bad.sqlite3"
        bad.write_bytes(b"not a sqlite database" * 50)
        out = self.root / "bad.bak"
        with self.assertRaises(BackupError) as ctx:
            backup_database(bad, out)
        self.assertEqual("backup_failed", ctx.exception.code)
        self.assertFalse(out.exists())
        self.assertEqual([], list(self.root.glob(".*.tmp-*")))

        # Verification failure after copy must remove the temp artifact.
        out2 = self.root / "verify-fail.bak"
        with mock.patch.object(backup_mod, "verify_backup", return_value={
            "status": "error", "ok": False, "errors": ["synthetic_failure"],
            "schema_version": None, "sha256": None, "bytes": None,
        }):
            with self.assertRaises(BackupError) as ctx:
                backup_database(self.db, out2)
        self.assertEqual("verification_failed", ctx.exception.code)
        self.assertFalse(out2.exists())
        self.assertEqual([], list(self.root.glob(".*.tmp-*")))

    def test_verify_reports_corrupt_missing_and_bad_schema_files(self):
        missing = verify_backup(self.root / "absent.bak")
        self.assertFalse(missing["ok"])
        self.assertIn("missing_file", missing["errors"])

        junk = self.root / "junk.bak"
        junk.write_bytes(b"junk" * 64)
        self.assertIn("not_a_database", verify_backup(junk)["errors"])

        empty = self.root / "empty.bak"
        empty.write_bytes(b"")
        self.assertIn("empty_file", verify_backup(empty)["errors"])

        bare = self.root / "bare.sqlite3"
        connection = sqlite3.connect(bare)
        connection.execute("CREATE TABLE t(x)")
        connection.commit()
        connection.close()
        bare_result = verify_backup(bare)
        self.assertFalse(bare_result["ok"])
        self.assertIn("missing_table:schema_meta", bare_result["errors"])

        out = self.root / "valid.bak"
        meta = backup_database(self.db, out)
        mismatch = verify_backup(out, expected_schema_version=meta["schema_version"] + 99)
        self.assertIn("schema_version_mismatch", mismatch["errors"])

    def test_restore_removes_stale_sidecars_and_refuses_invalid_backup(self):
        out = self.root / "good.bak"
        meta = backup_database(self.db, out)
        # Close the repository first, then simulate stale sidecar files left
        # next to the target database (e.g. after an unclean shutdown).
        self.repo.close()
        stale_wal = Path(str(self.db) + "-wal")
        stale_shm = Path(str(self.db) + "-shm")
        stale_wal.write_bytes(b"stale wal bytes")
        stale_shm.write_bytes(b"stale shm bytes")
        restored = restore_backup(out, self.db, force=True)
        self.assertEqual("ok", restored["status"])
        self.assertFalse(stale_wal.exists())
        self.assertFalse(stale_shm.exists())
        self.assertEqual(meta["sha256"], restored["sha256"])
        self.assertTrue(restored["replaced_existing"])
        self.assertTrue(verify_backup(self.db)["ok"])

        bad = self.root / "bad.bak"
        bad.write_bytes(b"bad" * 100)
        with self.assertRaises(BackupError) as ctx:
            restore_backup(bad, self.root / "other.db", force=True)
        self.assertEqual("invalid_backup", ctx.exception.code)
        self.assertFalse((self.root / "other.db").exists())
        self.assertEqual([], list(self.root.glob(".*.restore-*")))


@unittest.skipUnless(CORE_CARD_API, "extended Repository candidate/card API not integrated")
class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / "legacy-root"
        self.root.mkdir()
        self.db = self.base / "new" / "nml.sqlite3"
        self.fixture = LegacyFixture(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def build_valid_root(self, *, include_unapproved=True):
        source = self.fixture.add_source("alpha", "Paragraph one about license.\n\nParagraph two about consequence.")
        evidence = [{"source_id": "alpha", "version_id": source["version_id"], "anchor": "p0001"}]
        candidate_id, _candidate = self.fixture.add_candidate(
            source_id="alpha", version_id=source["version_id"], evidence=evidence,
        )
        draft = self.fixture.make_draft_record(candidate_id=candidate_id, evidence=evidence)
        self.fixture.add_draft_file(draft)
        approved = self.fixture.add_card_file(draft)
        unapproved_draft = None
        if include_unapproved:
            evidence2 = [{"source_id": "alpha", "version_id": source["version_id"], "anchor": "p0002"}]
            candidate2_id, _ = self.fixture.add_candidate(
                source_id="alpha", version_id=source["version_id"], evidence=evidence2,
                summary="Second synthetic mechanism", card_type="plot",
            )
            unapproved_draft = self.fixture.make_draft_record(
                candidate_id=candidate2_id, evidence=evidence2,
                title="Unapproved draft mechanism", mechanism="Draft mechanism must stay unapproved.",
                card_type="plot",
            )
            self.fixture.add_draft_file(unapproved_draft)
        return source, candidate_id, draft, approved, unapproved_draft

    def test_dry_run_reports_without_creating_or_mutating_anything(self):
        source, _cid, draft, _approved, _unapproved = self.build_valid_root()
        before = tree_snapshot(self.root)
        report = migration_mod.migrate_legacy(self.root, self.db, dry_run=True)
        self.assertEqual("dry_run", report["status"])
        self.assertTrue(report["ok"])
        self.assertTrue(report["dry_run"])
        self.assertFalse(self.db.exists())
        self.assertFalse(self.db.parent.exists())
        self.assertIsNone(report["backup"])
        self.assertIsNone(report["migration_id"])
        self.assertEqual(self.root.name, report["old_root"])
        self.assertNotIn(str(self.base), json.dumps(report, ensure_ascii=False))
        statuses = {(item["kind"], item["id"]): item["status"] for item in report["items"]}
        self.assertEqual("would_import", statuses[("source", "alpha")])
        self.assertEqual("would_import", statuses[("version", source["version_id"])])
        self.assertEqual("would_import", statuses[("card", draft["id"])])
        self.assertEqual("skipped_superseded", statuses[("draft", draft["draft_id"])])
        self.assertGreaterEqual(report["counts"]["skipped"], 1)
        self.assertEqual(0, report["counts"]["rejected"])
        self.assertTrue(report["old_root_unchanged"])
        self.assertEqual(before, tree_snapshot(self.root))

        # Dry run against an existing DB must also leave DB bytes untouched.
        existing = self.base / "existing.sqlite3"
        repo = SourceRepository(existing)
        repo.register("preexisting", "Pre-existing", idempotency_key="pre-1")
        repo.close()
        db_before = existing.read_bytes()
        report2 = migration_mod.migrate_legacy(self.root, existing, dry_run=True)
        self.assertEqual("dry_run", report2["status"])
        self.assertEqual(db_before, existing.read_bytes())

    def test_successful_migration_backup_apply_and_idempotent_rerun(self):
        source, candidate_id, draft, approved, unapproved = self.build_valid_root()
        before = tree_snapshot(self.root)
        backup_path = self.base / "backups" / "before-migration.bak"
        report = migration_mod.migrate_legacy(self.root, self.db, backup_path=backup_path)
        self.assertEqual("completed", report["status"], report)
        self.assertTrue(report["ok"])
        self.assertEqual(0, report["counts"]["rejected"])
        self.assertEqual(1, report["counts"]["skipped"])
        self.assertGreaterEqual(report["counts"]["imported"], 4)
        self.assertEqual(before, tree_snapshot(self.root))
        self.assertTrue(report["old_root_unchanged"])
        self.assertTrue(backup_path.is_file())
        self.assertEqual(report["backup"]["sha256"], verify_backup(backup_path)["sha256"])
        self.assertTrue(report["backup"]["verified"])
        self.assertEqual(backup_path.name, report["backup"]["filename"])
        self.assertNotIn("output", report["backup"])
        self.assertEqual(self.root.name, report["old_root"])
        serialized_report = json.dumps(report, ensure_ascii=False)
        self.assertNotIn(str(self.base), serialized_report)
        self.assertNotIn(str(self.root), serialized_report)
        self.assertNotIn(str(backup_path), serialized_report)
        self.assertTrue(report["migration_id"])

        # Backup represents the pre-write state (schema, no migrated domain data).
        self.assertEqual(0, db_rows(backup_path, "SELECT COUNT(*) AS c FROM sources")[0]["c"])
        self.assertEqual(0, db_rows(backup_path, "SELECT COUNT(*) AS c FROM migration_runs")[0]["c"])

        # Authority state after apply.
        self.assertEqual([{"source_id": "alpha"}], db_rows(self.db, "SELECT source_id FROM sources"))
        self.assertEqual([{"version_order": 1, "version_id": source["version_id"]}],
                         db_rows(self.db, "SELECT version_order, version_id FROM source_versions"))
        self.assertEqual(1, db_rows(self.db, "SELECT COUNT(*) AS c FROM source_grants WHERE granted=1 AND principal='local'")[0]["c"])
        self.assertEqual(1, db_rows(self.db, "SELECT COUNT(*) AS c FROM candidates WHERE candidate_id=?", (candidate_id,))[0]["c"])
        # Approved card bound to exact revision; unapproved draft has no approval.
        approvals = db_rows(self.db, "SELECT card_id, revision, state, content_sha256 FROM approvals")
        self.assertEqual(1, len(approvals))
        self.assertEqual(approved["id"], approvals[0]["card_id"])
        self.assertEqual(1, approvals[0]["revision"])
        self.assertEqual("approved", approvals[0]["state"])
        revision_sha = db_rows(self.db, "SELECT content_sha256 FROM card_revisions WHERE card_id=? AND revision=1", (approved["id"],))[0]["content_sha256"]
        self.assertEqual(revision_sha, approvals[0]["content_sha256"])
        self.assertIsNotNone(unapproved)
        unapproved_cards = db_rows(self.db, "SELECT card_id FROM material_cards WHERE card_id=?", (unapproved["id"],))
        self.assertEqual(1, len(unapproved_cards))
        self.assertEqual(0, db_rows(self.db, "SELECT COUNT(*) AS c FROM approvals WHERE card_id=?", (unapproved["id"],))[0]["c"])
        run_rows = db_rows(self.db, "SELECT migration_id, source_sha256, backup_path FROM migration_runs")
        self.assertEqual(1, len(run_rows))
        self.assertEqual(report["migration_id"], run_rows[0]["migration_id"])
        self.assertEqual(report["source_sha256"], run_rows[0]["source_sha256"])
        self.assertEqual(str(backup_path), run_rows[0]["backup_path"])
        self.assertTrue(report["backup"]["verified"])

        # The migrated authority is healthy and query-eligible only for the
        # explicitly approved card; the migrated draft stays unapproved.
        reader = SourceRepository(self.db, initialize=False)
        try:
            eligible_ids = [row["card_id"] for row in reader.search_eligible(actor="local")]
            self.assertEqual([approved["id"]], eligible_ids)
            doctor = reader.doctor()
            self.assertTrue(doctor["ok"], doctor)
        finally:
            reader.close()

        counts_before = db_counts(self.db)
        second_backup = self.base / "backups" / "second.bak"
        rerun = migration_mod.migrate_legacy(self.root, self.db, backup_path=second_backup)
        self.assertEqual("completed", rerun["status"], rerun)
        self.assertEqual(0, rerun["counts"]["imported"])
        self.assertGreaterEqual(rerun["counts"]["already_present"], 4)
        self.assertEqual(1, rerun["counts"]["skipped"])
        self.assertEqual(0, rerun["counts"]["rejected"])
        statuses = {(item["kind"], item["id"]): item["status"] for item in rerun["items"] if item["status"] != "rejected"}
        self.assertEqual("already_present", statuses[("source", "alpha")])
        self.assertEqual("already_present", statuses[("card", approved["id"])])
        self.assertEqual("already_present", statuses[("draft", unapproved["draft_id"])])
        after_counts = db_counts(self.db)
        for table in ("sources", "source_versions", "candidates", "material_cards", "card_revisions", "approvals"):
            self.assertEqual(counts_before[table], after_counts[table], table)
        self.assertEqual(2, after_counts["migration_runs"])
        self.assertEqual(before, tree_snapshot(self.root))

    def test_rejects_ambiguous_needs_review_duplicate_and_invalid_records(self):
        # One valid approved card should still migrate.
        good = self.fixture.add_source("good", "Good paragraph.\n\nSecond good paragraph.")
        good_evidence = [{"source_id": "good", "version_id": good["version_id"], "anchor": "p0001"}]
        good_cand, _ = self.fixture.add_candidate(
            source_id="good", version_id=good["version_id"], evidence=good_evidence,
        )
        good_draft = self.fixture.make_draft_record(candidate_id=good_cand, evidence=good_evidence)
        self.fixture.add_draft_file(good_draft)
        self.fixture.add_card_file(good_draft)

        # Multi-version source without version_order must be rejected entirely.
        first = self.fixture.add_source("multi", "Multi first version.")
        second = self.fixture.add_source("multi", "Multi second version.")
        self.assertNotEqual(first["version_id"], second["version_id"])

        # Source with content digest mismatch and a dangling candidate request.
        self.fixture.add_source("tamper", "Tampered source body.", corrupt_content_hash=True)
        tamper_candidate_id = "CAND-tampered"
        self.fixture.add_candidate(
            source_id="tamper", version_id=first["version_id"],
            evidence=[{"source_id": "tamper", "version_id": first["version_id"], "anchor": "p0001"}],
            candidate_id=tamper_candidate_id, summary="Dangling candidate",
        )

        # needs_review card must not be promoted.
        needs_source = self.fixture.add_source("needs", "Needs review paragraph.")
        needs_evidence = [{"source_id": "needs", "version_id": needs_source["version_id"], "anchor": "p0001"}]
        needs_cand, _ = self.fixture.add_candidate(
            source_id="needs", version_id=needs_source["version_id"], evidence=needs_evidence,
        )
        needs_draft = self.fixture.make_draft_record(candidate_id=needs_cand, evidence=needs_evidence)
        self.fixture.add_card_file(needs_draft, status="needs_review")

        # Ambiguous approval (missing reviewer / bad decision).
        bad_review_draft = self.fixture.make_draft_record(
            candidate_id=needs_cand, evidence=needs_evidence,
            title="Ambiguous approval card", mechanism="Ambiguous approval mechanism.",
        )
        bad_review_draft["id"] = "MAT-ambiguous-review"
        self.fixture.add_card_file(
            bad_review_draft, status="approved",
            review={"reviewer": "", "strategy": "explicit-human-cli-approval", "decision": "maybe"},
        )

        # Invalid evidence anchor.
        bad_anchor_cand, _ = self.fixture.add_candidate(
            source_id="good", version_id=good["version_id"],
            evidence=[{"source_id": "good", "version_id": good["version_id"], "anchor": "p9999"}],
            candidate_id="CAND-bad-anchor", summary="Bad anchor",
        )

        # Duplicate card ID from two different draft files.
        dup_evidence = [{"source_id": "good", "version_id": good["version_id"], "anchor": "p0002"}]
        dup_cand, _ = self.fixture.add_candidate(
            source_id="good", version_id=good["version_id"], evidence=dup_evidence,
            candidate_id="CAND-dup", summary="Duplicate card draft",
        )
        dup_a = self.fixture.make_draft_record(
            candidate_id=dup_cand, evidence=dup_evidence,
            title="Duplicate title A", mechanism="Duplicate mechanism A.",
        )
        dup_a["draft_id"] = "DRAFT-dup-a"
        dup_a["id"] = "MAT-duplicate"
        dup_b = copy.deepcopy(dup_a)
        dup_b["draft_id"] = "DRAFT-dup-b"
        dup_b["title"] = "Duplicate title B"
        dup_b["mechanism"] = "Duplicate mechanism B."
        self.fixture.add_draft_file(dup_a)
        self.fixture.add_draft_file(dup_b)

        # Legacy P2 approval file is reported, never treated as authority.
        p2_dir = self.root / "data" / "production" / "approvals"
        p2_dir.mkdir(parents=True, exist_ok=True)
        (p2_dir / "PROP-synthetic.json").write_text(json.dumps({"status": "approved"}), encoding="utf-8")

        before = tree_snapshot(self.root)
        backup_path = self.base / "rejected.bak"
        report = migration_mod.migrate_legacy(self.root, self.db, backup_path=backup_path)
        self.assertEqual("completed_with_rejections", report["status"], report)
        self.assertTrue(report["ok"])
        self.assertGreater(report["counts"]["rejected"], 0)
        self.assertEqual(backup_path.name, report["backup"]["filename"])
        self.assertNotIn(str(self.base), json.dumps(report, ensure_ascii=False))
        rejected = report["rejected"]
        by_id = {}
        for item in rejected:
            by_id.setdefault(item["id"], set()).update(item.get("reasons", []))
        self.assertIn("missing_version_order", by_id.get(first["version_id"], set()))
        self.assertIn("missing_version_order", by_id.get(second["version_id"], set()))
        self.assertTrue(verify_backup(backup_path)["ok"])
        tamper_items = [i for i in rejected if i.get("source_id") == "tamper" or i.get("path", "").startswith("data/production/sources/tamper/")]
        tamper_reasons = set().union(*(set(i.get("reasons", [])) for i in tamper_items)) if tamper_items else set()
        self.assertIn("content_digest_mismatch", tamper_reasons)
        self.assertIn("dangling_source_version", by_id.get(tamper_candidate_id, set()))
        self.assertIn("legacy_needs_review", by_id.get(needs_draft["id"], set()))
        self.assertIn("invalid_review", by_id.get("MAT-ambiguous-review", set()))
        self.assertIn("invalid_evidence", by_id.get(bad_anchor_cand, set()))
        self.assertIn("duplicate_card_id", by_id.get("DRAFT-dup-a", set()))
        self.assertIn("duplicate_card_id", by_id.get("DRAFT-dup-b", set()))
        self.assertTrue(any("legacy_p2_not_authoritative" in i.get("reasons", []) for i in rejected))

        # Only authorized, valid sources/cards migrate; rejected records are absent.
        self.assertEqual(["good", "needs"], [row["source_id"] for row in db_rows(self.db, "SELECT source_id FROM sources ORDER BY source_id")])
        self.assertEqual([good_draft["id"]], [row["card_id"] for row in db_rows(self.db, "SELECT card_id FROM approvals")])
        for absent in (first["version_id"], second["version_id"], needs_draft["id"], "MAT-ambiguous-review", "MAT-duplicate"):
            self.assertEqual(0, db_rows(self.db, "SELECT COUNT(*) AS c FROM material_cards WHERE card_id=?", (absent,))[0]["c"])
        self.assertEqual(before, tree_snapshot(self.root))

    def test_unsupported_layout_dry_run_and_traversal_symlink_rejection(self):
        # Missing production layout fails closed.
        empty_root = self.base / "empty-root"
        (empty_root / "config").mkdir(parents=True)
        (empty_root / "config" / "sources.local.json").write_text(
            json.dumps({"schema_version": 1, "inbox": "inbox", "sources": []}), encoding="utf-8"
        )
        report = migration_mod.migrate_legacy(empty_root, self.db, dry_run=True)
        self.assertEqual("failed", report["status"])
        self.assertFalse(report["ok"])
        self.assertTrue(any("unsupported_layout" in error for error in report["errors"]))
        self.assertFalse(self.db.exists())

        # Traversal-like identifiers are rejected, never resolved as paths.
        root = self.base / "traversal-root"
        root.mkdir()
        fx = LegacyFixture(root)
        fx._flush_config()
        (root / "data" / "production" / "candidates").mkdir(parents=True, exist_ok=True)
        malicious = {
            "schema_version": 1, "candidate_id": "CAND-evil", "status": "candidate",
            "source_id": "../../outside", "version_id": "v-evil", "type": "conflict",
            "summary": "evil", "observed_facts": [], "interpretation": "evil",
            "evidence": [{"source_id": "../../outside", "version_id": "v-evil", "anchor": "../p1"}],
            "uncertainties": [], "potential_use": [],
        }
        (root / "data" / "production" / "candidates" / "CAND-evil.json").write_text(
            json.dumps(malicious), encoding="utf-8"
        )
        outside = self.base / "outside-secret.json"
        outside.write_text(json.dumps({"secret": "must-not-be-read"}), encoding="utf-8")
        symlink_supported = False
        try:
            os.symlink(outside, root / "data" / "production" / "candidates" / "CAND-link.json")
            symlink_supported = True
        except (OSError, NotImplementedError, AttributeError):
            symlink_supported = False
        before = tree_snapshot(root)
        report = migration_mod.migrate_legacy(root, self.db, dry_run=True)
        self.assertEqual("dry_run", report["status"])
        self.assertFalse(self.db.exists())
        rejected_ids = {item["id"] for item in report["rejected"]}
        self.assertIn("CAND-evil", rejected_ids)
        evil = next(item for item in report["rejected"] if item["id"] == "CAND-evil")
        self.assertTrue({"invalid_source_id", "invalid_evidence"} & set(evil.get("reasons", [])))
        if symlink_supported:
            self.assertTrue(any("symlink_not_allowed" in item.get("reasons", []) for item in report["rejected"]))
        self.assertEqual(before, tree_snapshot(root))

        # Directory symlink in the scanned tree is fatal.
        if symlink_supported:
            link_root = self.base / "link-root"
            link_root.mkdir()
            LegacyFixture(link_root)
            (link_root / "data" / "production").mkdir(parents=True, exist_ok=True)
            os.symlink(self.base, link_root / "data" / "production" / "sources")
            report = migration_mod.migrate_legacy(link_root, self.db, dry_run=True)
            self.assertEqual("failed", report["status"])
            self.assertTrue(any("symlink_not_allowed" in error for error in report["errors"]))
            self.assertFalse(self.db.exists())

    def test_backup_failure_leaves_existing_db_untouched(self):
        self.build_valid_root()
        existing = self.base / "existing.sqlite3"
        repo = SourceRepository(existing)
        repo.register("preexisting", "Pre-existing", idempotency_key="pre")
        repo.close()
        before = existing.read_bytes()
        occupied = self.base / "occupied.bak"
        occupied.write_bytes(b"keep me")
        report = migration_mod.migrate_legacy(self.root, existing, backup_path=occupied)
        self.assertEqual("failed", report["status"])
        self.assertFalse(report["ok"])
        self.assertTrue(any(error.startswith("backup_failed:") for error in report["errors"]))
        self.assertEqual(before, existing.read_bytes())
        self.assertEqual(b"keep me", occupied.read_bytes())
        self.assertEqual(["preexisting"], [row["source_id"] for row in db_rows(existing, "SELECT source_id FROM sources")])
        self.assertEqual(0, db_rows(existing, "SELECT COUNT(*) AS c FROM migration_runs")[0]["c"])

    def test_conflicting_preexisting_source_is_rejected_not_overwritten(self):
        self.build_valid_root(include_unapproved=False)
        existing = self.base / "existing-conflict.sqlite3"
        repo = SourceRepository(existing)
        repo.register("alpha", "Different title", idempotency_key="pre-alpha")
        repo.close()
        report = migration_mod.migrate_legacy(self.root, existing, backup_path=self.base / "conflict.bak")
        self.assertEqual("completed_with_rejections", report["status"])
        self.assertGreater(report["counts"]["rejected"], 0)
        self.assertTrue(any("existing_source_conflict" in item.get("reasons", []) for item in report["rejected"]))
        self.assertEqual("Different title", db_rows(existing, "SELECT title FROM sources WHERE source_id='alpha'")[0]["title"])
        self.assertEqual(0, db_rows(existing, "SELECT COUNT(*) AS c FROM source_versions")[0]["c"])
        self.assertEqual(0, db_rows(existing, "SELECT COUNT(*) AS c FROM approvals")[0]["c"])

    def test_apply_failure_rolls_back_to_pre_migration_backup(self):
        self.build_valid_root(include_unapproved=False)
        existing = self.base / "existing-rollback.sqlite3"
        repo = SourceRepository(existing)
        repo.register("preexisting", "Pre-existing", idempotency_key="pre")
        repo.close()
        before_counts = db_counts(existing)
        with mock.patch.object(SourceRepository, "create_candidate", side_effect=RuntimeError("synthetic failure")):
            report = migration_mod.migrate_legacy(self.root, existing, backup_path=self.base / "rollback.bak")
        self.assertEqual("failed", report["status"])
        self.assertFalse(report["ok"])
        self.assertIn("apply_failed", report["errors"])
        self.assertEqual("rolled_back", report["rollback"]["status"])
        self.assertEqual("single_transaction", report["rollback"]["mechanism"])
        self.assertNotIn("backup", report["rollback"])
        self.assertNotIn("restored", report["rollback"])
        self.assertNotIn(str(self.base), json.dumps(report, ensure_ascii=False))
        after_counts = db_counts(existing)
        self.assertEqual(before_counts, after_counts)
        self.assertEqual(["preexisting"], [row["source_id"] for row in db_rows(existing, "SELECT source_id FROM sources")])
        self.assertEqual(0, db_rows(existing, "SELECT COUNT(*) AS c FROM source_versions")[0]["c"])
        self.assertEqual(0, db_rows(existing, "SELECT COUNT(*) AS c FROM migration_runs")[0]["c"])
        self.assertTrue(verify_backup(existing)["ok"])
        # The pre-migration backup remains as an operator fallback.
        backup_file = self.base / "rollback.bak"
        self.assertTrue(backup_file.is_file())
        self.assertTrue(verify_backup(backup_file)["ok"])
        self.assertEqual(before_counts["sources"], db_rows(backup_file, "SELECT COUNT(*) AS c FROM sources")[0]["c"])

    def test_loader_reads_bounded_json_without_symlinks(self):
        root = self.base / "loader-root"
        root.mkdir()
        sample = root / "sample.json"
        sample.write_text('{"ok": true}', encoding="utf-8")
        self.assertEqual({"ok": True}, migration_mod.load_migration_json(sample))
        with self.assertRaises(ValueError):
            migration_mod.load_migration_json(root / "missing.json")
        big = root / "big.json"
        big.write_text('{"x": "' + "a" * 100 + '"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            migration_mod.load_migration_json(big, max_bytes=10)


if __name__ == "__main__":
    unittest.main()
