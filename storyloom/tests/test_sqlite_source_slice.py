import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from storyloom.sqlite_source import (
    SCHEMA_VERSION,
    Conflict,
    InvalidInput,
    InvariantViolation,
    NMLError,
    NotFound,
    SchemaMismatch,
    SourceRepository,
    Unauthorized,
)


def _sha(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _content(source_id="src-1", version_id="v1", **overrides):
    base = {
        "type": "character",
        "title": "Synthetic",
        "tags": ["synthetic"],
        "mechanism": "Synthetic mechanism",
        "conditions": ["condition"],
        "use_cases": ["use case"],
        "limits": ["limit"],
        "evidence": [{"source_id": source_id, "version_id": version_id, "anchor": "anchor-1"}],
        "uncertainties": [],
    }
    base.update(overrides)
    return base


class SourceSliceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "nml.sqlite3"
        self.r = SourceRepository(self.db)

    def tearDown(self):
        self.r.close()
        self.tmp.cleanup()

    def register(self):
        return self.r.register("src-1", "Source", idempotency_key="reg-1")

    def make_v5_legacy_db(self, path: Path, *, weaken_trigger: bool = False) -> None:
        legacy = SourceRepository(path)
        legacy.register("legacy-src", "Synthetic legacy source", idempotency_key="legacy-register")
        legacy.grant("legacy-src", "local", idempotency_key="legacy-grant")
        legacy.close()
        db = sqlite3.connect(path)
        try:
            db.execute("DROP TABLE collection_watermarks")
            db.execute("DROP TABLE collection_sync_locks")
            db.execute("UPDATE schema_meta SET schema_version=5 WHERE singleton=1")
            if weaken_trigger:
                db.execute("DROP TRIGGER events_no_update")
            db.commit()
        finally:
            db.close()

    def test_readonly_legacy_preflight_then_v5_write_upgrade(self):
        path = Path(self.tmp.name) / "legacy-v5.sqlite3"
        self.make_v5_legacy_db(path)

        # Default read-only opens stay fail-closed; only the source preflight
        # classmethod opts into this validated, read-only legacy check.
        with self.assertRaises(SchemaMismatch):
            SourceRepository(path, initialize=False)
        result = SourceRepository.preflight_source_ingest(path, "legacy-src", actor="local")
        self.assertEqual("legacy-src", result["source_id"])
        self.assertTrue(result["granted"])
        check = sqlite3.connect(path)
        try:
            self.assertEqual(5, check.execute(
                "SELECT schema_version FROM schema_meta WHERE singleton=1"
            ).fetchone()[0])
        finally:
            check.close()

        writable = SourceRepository(path)
        try:
            ingested = writable.ingest_text(
                "legacy-src", "v1", "Synthetic v5 upgrade body.",
                idempotency_key="legacy-ingest",
            )
            self.assertEqual(1, ingested["version_order"])
            self.assertEqual(SCHEMA_VERSION, writable.status()["schema_version"])
            self.assertTrue(writable.doctor()["ok"])
        finally:
            writable.close()

    def test_readonly_legacy_preflight_supports_v4_without_upgrade(self):
        path = Path(self.tmp.name) / "legacy-v4.sqlite3"
        self.make_v5_legacy_db(path)
        check = sqlite3.connect(path)
        try:
            check.execute("UPDATE schema_meta SET schema_version=4 WHERE singleton=1")
            check.commit()
        finally:
            check.close()
        with self.assertRaises(SchemaMismatch):
            SourceRepository(path, initialize=False)
        result = SourceRepository.preflight_source_ingest(path, "legacy-src", actor="local")
        self.assertEqual("legacy-src", result["source_id"])
        check = sqlite3.connect(path)
        try:
            self.assertEqual(4, check.execute(
                "SELECT schema_version FROM schema_meta WHERE singleton=1"
            ).fetchone()[0])
        finally:
            check.close()

    def test_legacy_source_preflight_rejects_weakened_trigger(self):
        path = Path(self.tmp.name) / "legacy-v5-weakened.sqlite3"
        self.make_v5_legacy_db(path, weaken_trigger=True)
        with self.assertRaises(SchemaMismatch):
            SourceRepository.preflight_source_ingest(path, "legacy-src", actor="local")
        check = sqlite3.connect(path)
        try:
            self.assertEqual(5, check.execute(
                "SELECT schema_version FROM schema_meta WHERE singleton=1"
            ).fetchone()[0])
            self.assertIsNone(check.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='collection_sync_locks'"
            ).fetchone())
        finally:
            check.close()

    def test_register_grant_version_restart_and_revoke(self):
        self.register()
        self.r.grant("src-1", "local", idempotency_key="g1")
        sha = "sha256:" + hashlib.sha256(b"demo").hexdigest()
        self.assertEqual(
            1,
            self.r.version("src-1", "v1", "https://example.invalid/a", sha, idempotency_key="v1")["version_order"],
        )
        self.assertEqual(1, len(self.r.list_versions("src-1")))
        self.r.close()
        self.r = SourceRepository(self.db)
        self.assertEqual("v1", self.r.query_version("src-1", "v1")["version_id"])
        self.r.revoke("src-1", "local", idempotency_key="rv1")
        with self.assertRaises(Unauthorized):
            self.r.version("src-1", "v2", "ref", sha, idempotency_key="v2")

    def test_idempotency_conflict_and_rollback(self):
        self.register()
        before = self.r.status()["generation"]
        with self.assertRaises(Conflict):
            self.r.register("src-1", "Different", idempotency_key="reg-1")
        self.assertEqual(before, self.r.status()["generation"])
        with self.assertRaises(sqlite3.IntegrityError):
            self.r._execute(
                "test.failure",
                {"source_id": "src-1"},
                "failure",
                "local",
                lambda: self.r.db.execute(
                    "INSERT INTO source_versions VALUES('src-1','bad',0,'r','sha256:" + "0" * 64 + "',0)"
                ),
            )
        self.assertFalse(self.r.db.in_transaction)
        self.assertEqual([], self.r.list_versions("src-1"))

    def test_concurrent_next_versions_are_contiguous(self):
        self.register()
        self.r.grant("src-1", "local", idempotency_key="g")
        errors = []

        def add(i):
            db = SourceRepository(self.db)
            try:
                db.version(
                    "src-1",
                    f"v{i}",
                    f"ref{i}",
                    "sha256:" + hashlib.sha256(str(i).encode()).hexdigest(),
                    idempotency_key=f"v{i}",
                )
            except Exception as e:
                errors.append(e)
            finally:
                db.close()

        ts = [threading.Thread(target=add, args=(i,)) for i in range(1, 5)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual([], errors)
        self.assertEqual([1, 2, 3, 4], [x["version_order"] for x in self.r.list_versions("src-1")])
        self.assertTrue(self.r.doctor()["ok"])

    def test_candidate_card_revision_approval_binds_content_and_revoke_blocks_query(self):
        self.register()
        self.r.grant("src-1", "local", idempotency_key="g")
        sha = "sha256:" + hashlib.sha256(b"source").hexdigest()
        self.r.version("src-1", "v1", "ref", sha, idempotency_key="v1")
        candidate = self.r.create_candidate(
            "c1", "src-1", "v1", {"summary": "synthetic"}, actor="local", idempotency_key="c1"
        )
        self.assertEqual("src-1", candidate["source_id"])
        card = self.r.create_card(
            "m1", "c1", _content(), actor="local", idempotency_key="m1"
        )
        self.assertEqual(1, card["revision"])
        approved = self.r.approve("m1", 1, actor="local", idempotency_key="a1")
        self.assertEqual("approved", approved["state"])
        self.assertEqual(["m1"], [row["card_id"] for row in self.r.search_eligible(actor="local")])
        revised = self.r.revise_card(
            "m1",
            1,
            "c1",
            _content(title="Changed", mechanism="Changed mechanism"),
            actor="local",
            idempotency_key="m2",
        )
        self.assertEqual(2, revised["revision"])
        self.assertEqual([], self.r.search_eligible(actor="local"))
        self.r.approve("m1", 2, actor="local", idempotency_key="a2")
        self.r.revoke("src-1", "local", idempotency_key="rv")
        with self.assertRaises(Exception):
            self.r.search_eligible(actor="local")

    # --------------------------------------------------- V1.2 R1/R2 text ingest
    def setup_granted(self):
        self.register()
        self.r.grant("src-1", "local", idempotency_key="g")

    def test_ingest_text_allowed_anchors_and_paragraphs(self):
        self.setup_granted()
        raw = (
            "\r\n  First line  \r\nsecond line\t\r\n\r\n\r\n"
            "Second paragraph   \r\n\r\nThird\r\n\r\n"
        )
        normalized = "  First line\nsecond line\n\n\nSecond paragraph\n\nThird"
        paragraphs = ["  First line\nsecond line", "Second paragraph", "Third"]
        expected_anchors = [
            {"anchor": f"p{i + 1:04d}", "paragraph_index": i, "paragraph_sha256": _sha(p)}
            for i, p in enumerate(paragraphs)
        ]
        result = self.r.ingest_text(
            "src-1", "v1", raw, raw_retention="allowed", actor="local", idempotency_key="ing-1"
        )
        self.assertEqual("src-1", result["source_id"])
        self.assertEqual("v1", result["version_id"])
        self.assertEqual(1, result["version_order"])
        self.assertEqual(_sha(normalized), result["content_sha256"])
        self.assertTrue(result["raw_retained"])
        self.assertEqual("allowed", result["raw_retention"])
        self.assertEqual(expected_anchors, result["anchors"])
        self.assertFalse(result["existing"])
        self.assertNotIn("text", result)
        self.assertNotIn("normalized_text", result)

        version = self.r.query_version("src-1", "v1")
        self.assertEqual("local-text", version["source_ref"])
        self.assertEqual(_sha(normalized), version["content_sha256"])
        self.assertEqual(expected_anchors, self.r.list_anchors("src-1", "v1"))

        got = self.r.get_paragraphs("src-1", "v1", actor="local")
        self.assertEqual(
            [
                {"anchor": e["anchor"], "paragraph_index": e["paragraph_index"],
                 "paragraph_sha256": e["paragraph_sha256"], "text": p}
                for e, p in zip(expected_anchors, paragraphs)
            ],
            got,
        )

        # Same request -> existing result, single version, no duplicate anchors.
        replay = self.r.ingest_text(
            "src-1", "v1", raw, raw_retention="allowed", actor="local", idempotency_key="ing-2"
        )
        self.assertTrue(replay["existing"])
        self.assertEqual(result["anchors"], replay["anchors"])
        self.assertEqual(1, len(self.r.list_versions("src-1")))
        self.assertEqual(3, self.r.db.execute("SELECT COUNT(*) FROM source_anchors").fetchone()[0])

        # Differing content under the same version id conflicts.
        with self.assertRaises(Conflict):
            self.r.ingest_text("src-1", "v1", "Different text", idempotency_key="ing-3")
        # Differing retention request conflicts even with identical text.
        with self.assertRaises(Conflict):
            self.r.ingest_text(
                "src-1", "v1", raw, raw_retention="denied", idempotency_key="ing-4"
            )
        # Reusing an idempotency key for a different command/args conflicts.
        with self.assertRaises(Conflict):
            self.r.ingest_text("src-1", "v2", "Other text", idempotency_key="ing-1")
        self.assertEqual(1, len(self.r.list_versions("src-1")))
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

        # New content creates the next contiguous version order.
        second = self.r.ingest_text("src-1", "v2", "Only one paragraph", idempotency_key="ing-5")
        self.assertEqual(2, second["version_order"])
        self.assertEqual(1, len(second["anchors"]))
        self.assertEqual("p0001", second["anchors"][0]["anchor"])
        self.assertEqual(
            [1, 2], [v["version_order"] for v in self.r.list_versions("src-1")]
        )

    def test_ingest_metadata_only_version_not_implicitly_upgraded(self):
        self.setup_granted()
        normalized, paragraphs = "Meta paragraph", ["Meta paragraph"]
        sha = _sha(normalized)
        self.r.version("src-1", "v-meta", "local-text", sha, idempotency_key="vm")
        with self.assertRaises(Conflict):
            self.r.ingest_text(
                "src-1", "v-meta", "Meta paragraph", source_ref="local-text",
                idempotency_key="ing-meta",
            )
        self.assertEqual([], self.r.list_anchors("src-1", "v-meta"))
        with self.assertRaises(NotFound):
            self.r.get_paragraphs("src-1", "v-meta")
        self.assertIsNone(
            self.r.db.execute(
                "SELECT 1 FROM source_contents WHERE source_id='src-1' AND version_id='v-meta'"
            ).fetchone()
        )

    def test_ingest_text_denied_retains_no_raw_text(self):
        self.setup_granted()
        secret = "SECRET-DENIED-CONTENT token-xyz\r\n\r\nsecond SECRET-2 paragraph"
        result = self.r.ingest_text(
            "src-1", "v1", secret, raw_retention="denied", source_ref="private-ref",
            idempotency_key="deny-1",
        )
        self.assertFalse(result["raw_retained"])
        self.assertEqual("denied", result["raw_retention"])
        self.assertEqual(2, len(result["anchors"]))
        self.assertNotIn("SECRET", json.dumps(result))
        self.assertNotIn("token-xyz", json.dumps(result))
        self.assertEqual(
            _sha("SECRET-DENIED-CONTENT token-xyz\n\nsecond SECRET-2 paragraph"),
            result["content_sha256"],
        )
        row = self.r.db.execute(
            "SELECT raw_retention,normalized_text,normalized_sha256 FROM source_contents "
            "WHERE source_id='src-1' AND version_id='v1'"
        ).fetchone()
        self.assertEqual("denied", row["raw_retention"])
        self.assertIsNone(row["normalized_text"])
        self.assertEqual(result["content_sha256"], row["normalized_sha256"])
        self.assertEqual([], [
            r for r in self.r.list_events(limit=1000)
            if "SECRET" in json.dumps(r) or "token-xyz" in json.dumps(r)
        ])
        self.assertEqual([], [
            r for r in self.r.list_events(limit=1000)
            if "SECRET" in str(r)
        ])
        with self.assertRaises(NMLError) as caught:
            self.r.get_paragraphs("src-1", "v1")
        self.assertNotIn("SECRET", str(caught.exception))
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

        # Raw and normalized text must not appear in any database file bytes.
        self.r.close()
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self.db) + suffix)
            if candidate.exists():
                data = candidate.read_bytes()
                self.assertNotIn(b"SECRET", data)
                self.assertNotIn(b"token-xyz", data)
        self.r = SourceRepository(self.db)

        # Anchors are still registered and enforced for evidence.
        ok = self.r.create_candidate(
            "c-ok", "src-1", "v1",
            {"evidence": [{"source_id": "src-1", "version_id": "v1", "anchor": "p0001"}]},
            idempotency_key="c-ok",
        )
        self.assertEqual("p0001", ok["evidence"][0]["locator"])
        with self.assertRaises(InvalidInput):
            self.r.create_candidate(
                "c-bad", "src-1", "v1",
                {"evidence": [{"source_id": "src-1", "version_id": "v1", "anchor": "p0003"}]},
                idempotency_key="c-bad",
            )

    def test_evidence_anchor_validation_and_defaults(self):
        self.setup_granted()
        # Metadata-only version keeps legacy free-form evidence behaviour.
        sha = _sha("metadata content")
        self.r.version("src-1", "v-meta", "ref", sha, idempotency_key="vm")
        meta = self.r.create_candidate(
            "c-meta", "src-1", "v-meta",
            {"evidence": [{"source_id": "src-1", "version_id": "v-meta", "anchor": "anchor-1"}]},
            idempotency_key="c-meta",
        )
        self.assertEqual("anchor-1", meta["evidence"][0]["locator"])
        meta_default = self.r.create_candidate(
            "c-meta-d", "src-1", "v-meta", {"summary": "meta"}, idempotency_key="c-meta-d"
        )
        self.assertEqual("candidate", meta_default["evidence"][0]["locator"])
        self.r.create_card(
            "m-meta", "c-meta-d", _content(version_id="v-meta"), idempotency_key="m-meta"
        )

        # Ingested version has registered anchors.
        self.r.ingest_text("src-1", "v-text", "Paragraph one.\n\nParagraph two.", idempotency_key="it")
        ok = self.r.create_candidate(
            "c-ok", "src-1", "v-text",
            {"evidence": [{"source_id": "src-1", "version_id": "v-text", "anchors": ["p0001", "p0002"]}]},
            idempotency_key="c-ok",
        )
        self.assertEqual("p0001", ok["evidence"][0]["locator"])
        ok2 = self.r.create_candidate(
            "c-ok2", "src-1", "v-text",
            {"evidence": [{"source_id": "src-1", "version_id": "v-text", "anchor": "p0002"}]},
            idempotency_key="c-ok2",
        )
        self.assertEqual("p0002", ok2["evidence"][0]["locator"])
        auto = self.r.create_candidate(
            "c-auto", "src-1", "v-text", {"summary": "auto"}, idempotency_key="c-auto"
        )
        self.assertEqual("p0001", auto["evidence"][0]["locator"])
        self.assertEqual(_sha("Paragraph one.\n\nParagraph two."), auto["evidence"][0]["evidence_sha256"])

        bad_payloads = [
            {"evidence": [{"source_id": "src-1", "version_id": "v-text", "anchor": "p0003"}]},
            {"evidence": [{"source_id": "src-1", "version_id": "v-text", "anchors": ["p0001", "p9999"]}]},
            {"evidence": [{"source_id": "src-1", "version_id": "v-text", "locator": "L1"}]},
            {"evidence": [{"source_id": "src-1", "version_id": "v-text"}]},
        ]
        for idx, payload in enumerate(bad_payloads):
            with self.assertRaises(InvalidInput):
                self.r.create_candidate("c-bad", "src-1", "v-text", payload, idempotency_key=f"bad-{idx}")
        self.assertIsNone(self.r._candidate_row("c-bad"))

        # Cards referring to an anchored version must cite a real anchor.
        with self.assertRaises(InvalidInput):
            self.r.create_card(
                "m-bad", "c-ok", _content(version_id="v-text"), idempotency_key="m-bad"
            )
        self.r.create_card(
            "m-ok", "c-ok",
            _content(
                version_id="v-text",
                evidence=[{"source_id": "src-1", "version_id": "v-text", "anchor": "p0001"}],
            ),
            idempotency_key="m-ok",
        )
        self.r.approve("m-ok", 1, idempotency_key="a-ok")
        self.assertEqual(["m-ok"], [c["card_id"] for c in self.r.search_eligible()])
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_get_paragraphs_requires_authority_and_fails_closed(self):
        self.setup_granted()
        self.r.ingest_text("src-1", "v1", "Alpha\n\nBeta", idempotency_key="ing")
        self.r.revoke("src-1", "local", idempotency_key="rv")
        with self.assertRaises(Unauthorized):
            self.r.get_paragraphs("src-1", "v1")
        self.r.grant("src-1", "local", idempotency_key="re")
        self.assertEqual(2, len(self.r.get_paragraphs("src-1", "v1")))
        with self.assertRaises(NotFound):
            self.r.get_paragraphs("src-1", "missing")
        with self.assertRaises(NotFound):
            self.r.list_anchors("src-1", "missing")

        def fresh_ingested(name):
            repo = SourceRepository(Path(self.tmp.name) / name)
            repo.register("src-1", "Source", idempotency_key="reg")
            repo.grant("src-1", "local", idempotency_key="g")
            repo.ingest_text("src-1", "v1", "Alpha\n\nBeta", idempotency_key="ing")
            return repo

        # Anchor digest tamper.
        repo = fresh_ingested("tamper-anchor.sqlite3")
        try:
            repo.db.execute(
                "UPDATE source_anchors SET paragraph_sha256=? WHERE anchor='p0001'",
                (_sha("tampered"),),
            )
            with self.assertRaises(InvariantViolation):
                repo.get_paragraphs("src-1", "v1")
            doctor = repo.doctor()
            self.assertFalse(doctor["ok"])
            self.assertIn("source_anchors", doctor["issues"])
            self.assertEqual(
                _sha("tampered"),
                repo.db.execute(
                    "SELECT paragraph_sha256 FROM source_anchors WHERE anchor='p0001'"
                ).fetchone()[0],
            )
        finally:
            repo.close()

        # Stored text tamper.
        repo = fresh_ingested("tamper-text.sqlite3")
        try:
            repo.db.execute(
                "UPDATE source_contents SET normalized_text='Alpha\\n\\nChanged' "
                "WHERE source_id='src-1' AND version_id='v1'"
            )
            with self.assertRaises(InvariantViolation):
                repo.get_paragraphs("src-1", "v1")
            self.assertIn("source_content", repo.doctor()["issues"])
        finally:
            repo.close()

        # Anchors deleted while text remains.
        repo = fresh_ingested("tamper-delete-anchors.sqlite3")
        try:
            repo.db.execute("DELETE FROM source_anchors")
            with self.assertRaises(InvariantViolation):
                repo.get_paragraphs("src-1", "v1")
            self.assertIn("source_anchors", repo.doctor()["issues"])
        finally:
            repo.close()

        # Text row deleted while anchors remain.
        repo = fresh_ingested("tamper-delete-content.sqlite3")
        try:
            repo.db.execute("DELETE FROM source_contents")
            with self.assertRaises(InvariantViolation):
                repo.get_paragraphs("src-1", "v1")
            self.assertIn("source_anchors", repo.doctor()["issues"])
        finally:
            repo.close()

        # Version digest tamper.
        repo = fresh_ingested("tamper-version-sha.sqlite3")
        try:
            repo.db.execute(
                "UPDATE source_versions SET content_sha256=? WHERE source_id='src-1' AND version_id='v1'",
                (_sha("other"),),
            )
            with self.assertRaises(InvariantViolation):
                repo.get_paragraphs("src-1", "v1")
            issues = repo.doctor()["issues"]
            self.assertIn("source_content", issues)
        finally:
            repo.close()

    def test_ingest_text_input_validation_and_authority(self):
        self.register()
        self.r.grant("src-1", "local", idempotency_key="g")
        gen = self.r.status()["generation"]
        bad_calls = [
            {"text": "", "raw_retention": "allowed"},
            {"text": " \r\n \n\t ", "raw_retention": "allowed"},
            {"text": None, "raw_retention": "allowed"},
            {"text": 123, "raw_retention": "allowed"},
            {"text": "a\x00b", "raw_retention": "allowed"},
            {"text": "a" * 2_000_001, "raw_retention": "allowed"},
            {"text": "ok", "raw_retention": "unknown"},
            {"text": "ok", "raw_retention": None},
            {"text": "ok", "raw_retention": "allowed", "source_ref": ""},
            {"text": "ok", "raw_retention": "allowed", "source_ref": "bad\x00ref"},
            {"text": "ok", "raw_retention": "allowed", "source_ref": "x" * 2049},
        ]
        for idx, kwargs in enumerate(bad_calls):
            text = kwargs.pop("text")
            with self.assertRaises(InvalidInput):
                self.r.ingest_text("src-1", "v1", text, idempotency_key=f"bad-{idx}", **kwargs)
        with self.assertRaises(InvalidInput):
            self.r.ingest_text("src-1", "../v", "ok", idempotency_key="bad-id")
        with self.assertRaises(NotFound):
            self.r.ingest_text("missing", "v1", "ok", idempotency_key="bad-src")
        self.assertEqual(gen, self.r.status()["generation"])
        self.assertEqual([], self.r.list_versions("src-1"))

        self.r.revoke("src-1", "local", idempotency_key="rv")
        with self.assertRaises(Unauthorized):
            self.r.ingest_text("src-1", "v1", "ok", idempotency_key="no-grant")
        self.assertEqual([], self.r.list_versions("src-1"))

    def test_pipeline_runs_save_get_list_idempotency_and_conflict(self):
        self.setup_granted()
        self.r.ingest_text("src-1", "v1", "Alpha\n\nBeta", idempotency_key="ing")
        report = {
            "status": "completed",
            "counts": {"candidates": 1, "cards": 0},
            "items": [{"anchor": "p0001", "status": "ok"}],
            "warnings": [],
        }
        cfg = _sha("config")
        saved = self.r.save_pipeline_run(
            "RUN-1", "src-1", "v1", "completed", report, config_sha256=cfg,
            idempotency_key="run-key-1",
        )
        self.assertFalse(saved["existing"])
        self.assertEqual(_sha(_canonical(report)), saved["report_sha256"])
        self.assertEqual(report, saved["report"])
        self.assertEqual("local", self.r.list_events(event_type="pipeline.run.save")[0]["payload"]["actor"])

        got = self.r.get_pipeline_run("RUN-1")
        self.assertNotIn("existing", got)
        self.assertEqual(saved["report"], got["report"])
        self.assertEqual(saved["report_sha256"], got["report_sha256"])
        self.assertEqual(cfg, got["config_sha256"])
        with self.assertRaises(NotFound):
            self.r.get_pipeline_run("missing")

        listed = self.r.list_pipeline_runs()
        self.assertEqual(["RUN-1"], [row["run_id"] for row in listed])
        self.assertNotIn("report", listed[0])
        self.assertEqual(saved["report_sha256"], listed[0]["report_sha256"])
        self.assertEqual(["RUN-1"], [r["run_id"] for r in self.r.list_pipeline_runs("src-1", "v1")])
        self.assertEqual([], self.r.list_pipeline_runs("src-1", "other"))
        with self.assertRaises(InvalidInput):
            self.r.list_pipeline_runs("../bad")
        with self.assertRaises(InvalidInput):
            self.r.list_pipeline_runs("src-1", "../bad")

        # Idempotency replay: same key returns identical result without a new
        # generation/event; same data under a new key returns existing record.
        gen = self.r.status()["generation"]
        events_before = len(self.r.list_events(limit=1000))
        replay = self.r.save_pipeline_run(
            "RUN-1", "src-1", "v1", "completed", report, config_sha256=cfg,
            idempotency_key="run-key-1",
        )
        self.assertEqual(saved, replay)
        self.assertEqual(gen, self.r.status()["generation"])
        self.assertEqual(events_before, len(self.r.list_events(limit=1000)))
        replay2 = self.r.save_pipeline_run(
            "RUN-1", "src-1", "v1", "completed", report, config_sha256=cfg,
            idempotency_key="run-key-2",
        )
        self.assertTrue(replay2["existing"])
        self.assertEqual(saved["created_at_ms"], replay2["created_at_ms"])
        self.assertEqual(1, self.r.db.execute("SELECT COUNT(*) FROM pipeline_runs").fetchone()[0])
        self.assertEqual(events_before + 1, len(self.r.list_events(limit=1000)))

        # Conflicts on differing data or reused keys.
        with self.assertRaises(Conflict):
            self.r.save_pipeline_run(
                "RUN-1", "src-1", "v1", "completed", {"status": "different"},
                config_sha256=cfg, idempotency_key="run-key-1",
            )
        with self.assertRaises(Conflict):
            self.r.save_pipeline_run(
                "RUN-1", "src-1", "v1", "completed", {"status": "different"},
                config_sha256=cfg, idempotency_key="run-key-3",
            )
        with self.assertRaises(Conflict):
            self.r.save_pipeline_run(
                "RUN-1", "src-1", "v1", "failed", report,
                config_sha256=cfg, idempotency_key="run-key-4",
            )
        with self.assertRaises(Conflict):
            self.r.save_pipeline_run(
                "RUN-1", "src-1", "v1", "completed", report,
                config_sha256=_sha("other-config"), idempotency_key="run-key-5",
            )
        with self.assertRaises(Conflict):
            self.r.save_pipeline_run(
                "RUN-9", "src-1", "v1", "completed", report,
                config_sha256=cfg, idempotency_key="run-key-1",
            )

        # Deterministic default idempotency key derived from run_id.
        r2 = self.r.save_pipeline_run(
            "RUN-2", "src-1", "v1", "completed_with_rejections",
            {"status": "completed_with_rejections", "rejected": 2},
        )
        self.assertFalse(r2["existing"])
        self.assertIsNone(r2["config_sha256"])
        # Same derived key replay returns the identical stored result/event-free.
        gen_before_default_replay = self.r.status()["generation"]
        self.assertEqual(
            r2,
            self.r.save_pipeline_run(
                "RUN-2", "src-1", "v1", "completed_with_rejections",
                {"status": "completed_with_rejections", "rejected": 2},
            ),
        )
        self.assertEqual(gen_before_default_replay, self.r.status()["generation"])
        self.assertEqual(2, len(self.r.list_pipeline_runs()))
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

        # Invalid inputs / missing version / host paths in reports.
        with self.assertRaises(InvalidInput):
            self.r.save_pipeline_run("RUN-3", "src-1", "v1", "unknown", {"a": 1})
        with self.assertRaises(InvalidInput):
            self.r.save_pipeline_run("RUN-3", "src-1", "v1", "failed", ["not", "dict"])
        with self.assertRaises(InvalidInput):
            self.r.save_pipeline_run("RUN-3", "src-1", "v1", "failed", {"a": float("nan")})
        with self.assertRaises(InvalidInput):
            self.r.save_pipeline_run("RUN-3", "src-1", "v1", "failed", {"path": "C:\\Users\\hp\\secret.txt"})
        with self.assertRaises(InvalidInput):
            self.r.save_pipeline_run("RUN-3", "src-1", "v1", "failed", {"path": "/home/hp/secret/file.txt"})
        with self.assertRaises(InvalidInput):
            self.r.save_pipeline_run("RUN-3", "src-1", "v1", "failed", {}, config_sha256="plain")
        with self.assertRaises(InvalidInput):
            self.r.save_pipeline_run("../run", "src-1", "v1", "failed", {})
        with self.assertRaises(NotFound):
            self.r.save_pipeline_run("RUN-3", "src-1", "missing", "failed", {})
        with self.assertRaises(NotFound):
            self.r.save_pipeline_run("RUN-3", "missing", "v1", "failed", {})
        self.assertEqual(2, len(self.r.list_pipeline_runs()))

        # Different statuses are accepted and persisted verbatim.
        dry = self.r.save_pipeline_run("RUN-dry", "src-1", "v1", "dry_run", {"dry_run": True})
        self.assertEqual("dry_run", dry["status"])
        failed = self.r.save_pipeline_run("RUN-fail", "src-1", "v1", "failed", {"error": "provider_failed"})
        self.assertEqual("failed", failed["status"])
        self.assertEqual(4, len(self.r.list_pipeline_runs()))

    def test_doctor_detects_pipeline_run_tamper_and_fk_without_repair(self):
        self.setup_granted()
        self.r.ingest_text("src-1", "v1", "Alpha", idempotency_key="ing")
        self.r.save_pipeline_run("RUN-1", "src-1", "v1", "completed", {"ok": True}, idempotency_key="k1")
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

        # Report tamper is detected and fails closed on read; doctor does not repair.
        self.r.db.execute(
            "UPDATE pipeline_runs SET report_json='{\"ok\":false}' WHERE run_id='RUN-1'"
        )
        with self.assertRaises(InvariantViolation):
            self.r.get_pipeline_run("RUN-1")
        doctor = self.r.doctor()
        self.assertFalse(doctor["ok"])
        self.assertIn("pipeline_run", doctor["issues"])
        self.assertEqual(
            '{"ok":false}',
            self.r.db.execute(
                "SELECT report_json FROM pipeline_runs WHERE run_id='RUN-1'"
            ).fetchone()[0],
        )

        # A dangling source/version reference is reported.
        other = SourceRepository(Path(self.tmp.name) / "fk.sqlite3")
        try:
            other.register("src-1", "Source", idempotency_key="reg")
            other.grant("src-1", "local", idempotency_key="g")
            other.ingest_text("src-1", "v1", "Alpha", idempotency_key="ing")
            other.save_pipeline_run("RUN-1", "src-1", "v1", "completed", {"ok": True}, idempotency_key="k")
            bad_report = _canonical({"ok": False})
            other.db.execute("PRAGMA foreign_keys=OFF")
            other.db.execute(
                "INSERT INTO pipeline_runs(run_id,source_id,version_id,status,config_sha256,"
                "report_json,report_sha256,created_at_ms) VALUES(?,?,?,?,?,?,?,?)",
                ("RUN-orphan", "src-1", "missing", "completed", None,
                 bad_report, _sha(bad_report), 1),
            )
            other.db.execute("PRAGMA foreign_keys=ON")
            issues = other.doctor()["issues"]
            self.assertIn("pipeline_run_ref", issues)
            self.assertNotEqual([], issues)
            self.assertIsNotNone(
                other.db.execute("SELECT 1 FROM pipeline_runs WHERE run_id='RUN-orphan'").fetchone()
            )
        finally:
            other.close()

    def _build_ingested_card_scenario(self, path, filename_tamper_sql, *, raw_retention="allowed"):
        repo = SourceRepository(path)
        repo.register("src-1", "Source", idempotency_key="reg")
        repo.grant("src-1", "local", idempotency_key="grant")
        repo.ingest_text(
            "src-1", "v1", "One paragraph.\n\nTwo paragraph.",
            raw_retention=raw_retention, idempotency_key="ing",
        )
        ev = [{"source_id": "src-1", "version_id": "v1", "anchor": "p0001"}]
        repo.create_candidate(
            "c1", "src-1", "v1", {"summary": "one", "evidence": ev}, idempotency_key="c1"
        )
        repo.create_candidate(
            "c2", "src-1", "v1", {"summary": "two", "evidence": ev}, idempotency_key="c2"
        )
        repo.create_card(
            "m1", "c1", _content(version_id="v1", evidence=ev), idempotency_key="m1"
        )
        repo.approve("m1", 1, idempotency_key="a1")
        repo.create_card(
            "m2", "c2", _content(version_id="v1", evidence=ev), idempotency_key="m2"
        )
        self.assertTrue(repo.doctor()["ok"], repo.doctor())
        repo.close()
        conn = sqlite3.connect(str(path))
        try:
            conn.execute(filename_tamper_sql[0], filename_tamper_sql[1])
            conn.commit()
        finally:
            conn.close()
        return SourceRepository(path)

    def _assert_ingested_tamper_fail_closed(self, repo, issue_code):
        ev = [{"source_id": "src-1", "version_id": "v1", "anchor": "p0001"}]
        with self.assertRaises(InvariantViolation):
            repo.get_paragraphs("src-1", "v1")
        with self.assertRaises(InvariantViolation):
            repo.list_anchors("src-1", "v1")
        with self.assertRaises(InvariantViolation):
            repo.search_eligible()
        report = repo.search_report()
        self.assertEqual("blocked", report["status"])
        self.assertEqual([], report["cards"])
        self.assertEqual("invariant_violation", report["reason"])
        try:
            card = repo.get_card("m1")
        except InvariantViolation:
            pass
        else:
            self.assertFalse(card["eligible"])
        with self.assertRaises(InvariantViolation):
            repo.get_revision("m1", 1)
        with self.assertRaises(InvariantViolation):
            repo.list_card_revisions("m1")
        with self.assertRaises(InvariantViolation):
            repo.get_candidate("c1")
        with self.assertRaises(InvariantViolation):
            repo.list_candidates()
        with self.assertRaises(InvariantViolation):
            repo.approve("m2", 1, idempotency_key="a2")
        self.assertEqual(
            0,
            repo.db.execute("SELECT COUNT(*) FROM approvals WHERE card_id='m2'").fetchone()[0],
        )
        with self.assertRaises(InvariantViolation):
            repo.create_candidate(
                "c-new", "src-1", "v1", {"summary": "auto"}, idempotency_key="cnew"
            )
        with self.assertRaises(InvariantViolation):
            repo.create_candidate(
                "c-new2", "src-1", "v1", {"summary": "ev", "evidence": ev},
                idempotency_key="cnew2",
            )
        with self.assertRaises(InvariantViolation):
            repo.create_card(
                "m-new", "c1", _content(version_id="v1", evidence=ev),
                idempotency_key="mnew",
            )
        with self.assertRaises(InvariantViolation):
            repo.revise_card(
                "m1", 1, "c1", _content(version_id="v1", evidence=ev, title="Revised"),
                idempotency_key="rev",
            )
        for table, cond in (
            ("candidates", "candidate_id IN ('c-new','c-new2')"),
            ("material_cards", "card_id='m-new'"),
        ):
            self.assertIsNone(
                repo.db.execute(f"SELECT 1 FROM {table} WHERE {cond}").fetchone()
            )
        self.assertEqual(
            0,
            repo.db.execute("SELECT COUNT(*) FROM candidates WHERE candidate_id IN ('c-new','c-new2')").fetchone()[0],
        )
        self.assertEqual(
            0,
            repo.db.execute("SELECT COUNT(*) FROM material_cards WHERE card_id='m-new'").fetchone()[0],
        )
        doctor = repo.doctor()
        self.assertFalse(doctor["ok"])
        self.assertIn(issue_code, doctor["issues"])

    def test_tampered_anchor_and_text_fail_closed_all_paths(self):
        self.register()
        self.r.grant("src-1", "local", idempotency_key="g")
        evil = _sha("evil")
        # F-01: paragraph anchor digest tamper.
        anchor_path = Path(self.tmp.name) / "f01-anchor.sqlite3"
        repo = self._build_ingested_card_scenario(
            anchor_path,
            (
                "UPDATE source_anchors SET paragraph_sha256=? WHERE anchor='p0001'",
                (evil,),
                "SELECT paragraph_sha256 FROM source_anchors WHERE anchor='p0001'",
            ),
        )
        try:
            self._assert_ingested_tamper_fail_closed(repo, "source_anchors")
            # doctor must not repair tampered rows
            self.assertEqual(
                evil,
                repo.db.execute(
                    "SELECT paragraph_sha256 FROM source_anchors WHERE anchor='p0001'"
                ).fetchone()[0],
            )
        finally:
            repo.close()

        # F-01: stored normalized text tamper while version digest is unchanged.
        text_path = Path(self.tmp.name) / "f01-text.sqlite3"
        repo = self._build_ingested_card_scenario(
            text_path,
            (
                "UPDATE source_contents SET normalized_text=? WHERE source_id='src-1' AND version_id='v1'",
                ("One paragraph.\n\nEVIL.",),
                "SELECT normalized_text FROM source_contents WHERE source_id='src-1' AND version_id='v1'",
            ),
        )
        try:
            with self.assertRaises(InvariantViolation):
                repo.get_paragraphs("src-1", "v1")
            with self.assertRaises(InvariantViolation):
                repo.list_anchors("src-1", "v1")
            with self.assertRaises(InvariantViolation):
                repo.search_eligible()
            report = repo.search_report()
            self.assertEqual("blocked", report["status"])
            self.assertEqual("invariant_violation", report["reason"])
            try:
                card = repo.get_card("m1")
            except InvariantViolation:
                pass
            else:
                self.assertFalse(card["eligible"])
            with self.assertRaises(InvariantViolation):
                repo.approve("m2", 1, idempotency_key="a2-text")
            with self.assertRaises(InvariantViolation):
                repo.create_candidate(
                    "c-new", "src-1", "v1", {"summary": "auto"}, idempotency_key="cnew-text"
                )
            ev = [{"source_id": "src-1", "version_id": "v1", "anchor": "p0001"}]
            with self.assertRaises(InvariantViolation):
                repo.create_card(
                    "m-new", "c1", _content(version_id="v1", evidence=ev),
                    idempotency_key="mnew-text",
                )
            with self.assertRaises(InvariantViolation):
                repo.revise_card(
                    "m1", 1, "c1", _content(version_id="v1", evidence=ev, title="RevText"),
                    idempotency_key="rev-text",
                )
            doctor = repo.doctor()
            self.assertIn("source_content", doctor["issues"])
            self.assertEqual(
                "One paragraph.\n\nEVIL.",
                repo.db.execute(
                    "SELECT normalized_text FROM source_contents WHERE source_id='src-1' AND version_id='v1'"
                ).fetchone()[0],
            )
        finally:
            repo.close()

        # Anchor name/index set tamper (content untouched): must fail closed.
        set_path = Path(self.tmp.name) / "f01-set.sqlite3"
        repo = self._build_ingested_card_scenario(
            set_path,
            (
                "UPDATE source_anchors SET anchor='p0009' WHERE anchor='p0001'",
                (),
                "SELECT anchor FROM source_anchors WHERE paragraph_index=0",
            ),
        )
        try:
            self._assert_ingested_tamper_fail_closed(repo, "source_anchors")
            self.assertEqual(
                "p0009",
                repo.db.execute(
                    "SELECT anchor FROM source_anchors WHERE paragraph_index=0"
                ).fetchone()[0],
            )
        finally:
            repo.close()

    def test_denied_retention_anchor_digest_tamper_fail_closed(self):
        # Security F-01: denied retention stores no text, so the manifest
        # digest committed at ingest must still bind the anchor hashes.
        evil = _sha("substituted-paragraph-sha")
        path = Path(self.tmp.name) / "denied-anchor-tamper.sqlite3"
        repo = self._build_ingested_card_scenario(
            path,
            (
                "UPDATE source_anchors SET paragraph_sha256=? WHERE anchor='p0001'",
                (evil,),
            ),
            raw_retention="denied",
        )
        try:
            content_row = repo.db.execute(
                "SELECT raw_retention,normalized_text FROM source_contents "
                "WHERE source_id='src-1' AND version_id='v1'"
            ).fetchone()
            self.assertEqual("denied", content_row["raw_retention"])
            self.assertIsNone(content_row["normalized_text"])
            marker = repo.db.execute(
                "SELECT ingest_mode,raw_retention,anchors_manifest_sha256 "
                "FROM source_ingest_meta WHERE source_id='src-1' AND version_id='v1'"
            ).fetchone()
            self.assertEqual("ingested", marker["ingest_mode"])
            self.assertEqual("denied", marker["raw_retention"])
            self.assertIsNotNone(marker["anchors_manifest_sha256"])
            self.assertEqual(71, len(marker["anchors_manifest_sha256"]))
            self._assert_ingested_tamper_fail_closed(repo, "source_anchors")
            # doctor must not repair the tampered digest
            self.assertEqual(
                evil,
                repo.db.execute(
                    "SELECT paragraph_sha256 FROM source_anchors WHERE anchor='p0001'"
                ).fetchone()[0],
            )
        finally:
            repo.close()

        # A denied version with intact manifest still works and still hides text.
        ok_path = Path(self.tmp.name) / "denied-intact.sqlite3"
        repo = self._build_ingested_card_scenario(ok_path, ("SELECT 1", ()), raw_retention="denied")
        try:
            self.assertTrue(repo.doctor()["ok"], repo.doctor())
            self.assertEqual(2, len(repo.list_anchors("src-1", "v1")))
            with self.assertRaises(NotFound):
                repo.get_paragraphs("src-1", "v1")
        finally:
            repo.close()

    def test_both_contents_and_anchors_deleted_fail_closed_via_marker(self):
        # Security F-02: deleting every content/anchor row must not turn an
        # ingested version into a metadata-only legacy version.
        path = Path(self.tmp.name) / "both-deleted.sqlite3"
        repo = self._build_ingested_card_scenario(path, ("SELECT 1", ()))
        try:
            repo.db.execute(
                "DELETE FROM source_anchors WHERE source_id='src-1' AND version_id='v1'"
            )
            repo.db.execute(
                "DELETE FROM source_contents WHERE source_id='src-1' AND version_id='v1'"
            )
            marker = repo.db.execute(
                "SELECT ingest_mode FROM source_ingest_meta "
                "WHERE source_id='src-1' AND version_id='v1'"
            ).fetchone()
            self.assertEqual("ingested", marker["ingest_mode"])
            self._assert_ingested_tamper_fail_closed(repo, "source_ingest")
            issues = repo.doctor()["issues"]
            self.assertIn("source_content", issues)
            self.assertIn("source_anchors", issues)
            self.assertIn("source_ingest", issues)
            # The immutable marker cannot be flipped to metadata_only.
            with self.assertRaises(sqlite3.IntegrityError):
                repo.db.execute(
                    "UPDATE source_ingest_meta SET ingest_mode='metadata_only',"
                    "raw_retention=NULL,anchors_manifest_sha256=NULL "
                    "WHERE source_id='src-1' AND version_id='v1'"
                )
            self.assertEqual(
                "ingested",
                repo.db.execute(
                    "SELECT ingest_mode FROM source_ingest_meta "
                    "WHERE source_id='src-1' AND version_id='v1'"
                ).fetchone()[0],
            )
        finally:
            repo.close()

        # Marker rows are immutable: direct DELETE / reinsert / REPLACE and
        # UPDATE are rejected, so an ingested version cannot be downgraded to
        # metadata_only by deleting and reinserting the marker.
        marker_path = Path(self.tmp.name) / "marker-immutable.sqlite3"
        repo = self._build_ingested_card_scenario(marker_path, ("SELECT 1", ()))
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                repo.db.execute(
                    "DELETE FROM source_ingest_meta WHERE source_id='src-1' AND version_id='v1'"
                )
            self.assertEqual(
                "ingested",
                repo.db.execute(
                    "SELECT ingest_mode FROM source_ingest_meta "
                    "WHERE source_id='src-1' AND version_id='v1'"
                ).fetchone()[0],
            )
            # Attempted downgrade: delete contents/anchors, then try to insert
            # or REPLACE the marker as metadata_only.
            repo.db.execute(
                "DELETE FROM source_anchors WHERE source_id='src-1' AND version_id='v1'"
            )
            repo.db.execute(
                "DELETE FROM source_contents WHERE source_id='src-1' AND version_id='v1'"
            )
            marker_insert = (
                "INSERT INTO source_ingest_meta(source_id,version_id,ingest_mode,raw_retention,"
                "anchors_manifest_sha256,created_at_ms) VALUES('src-1','v1','metadata_only',NULL,NULL,1)"
            )
            with self.assertRaises(sqlite3.IntegrityError):
                repo.db.execute(marker_insert)
            with self.assertRaises(sqlite3.IntegrityError):
                repo.db.execute(marker_insert.replace("INSERT INTO", "INSERT OR REPLACE INTO", 1))
            with self.assertRaises(sqlite3.IntegrityError):
                repo.db.execute(
                    "UPDATE source_ingest_meta SET ingest_mode='metadata_only',"
                    "raw_retention=NULL,anchors_manifest_sha256=NULL "
                    "WHERE source_id='src-1' AND version_id='v1'"
                )
            self.assertEqual(
                "ingested",
                repo.db.execute(
                    "SELECT ingest_mode FROM source_ingest_meta "
                    "WHERE source_id='src-1' AND version_id='v1'"
                ).fetchone()[0],
            )
            self._assert_ingested_tamper_fail_closed(repo, "source_ingest")
            issues = repo.doctor()["issues"]
            self.assertIn("source_ingest", issues)
            self.assertIn("source_anchors", issues)
        finally:
            repo.close()

        # Doctor requires the marker immutability triggers; removing one is
        # reported (schema_triggers) and not silently repaired.
        trigger_path = Path(self.tmp.name) / "trigger-missing.sqlite3"
        repo = self._build_ingested_card_scenario(trigger_path, ("SELECT 1", ()))
        try:
            repo.db.execute("DROP TRIGGER source_ingest_meta_no_delete")
            self.assertNotIn("source_ingest_meta_no_delete", {
                row[0] for row in repo.db.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger'"
                ).fetchall()
            })
            doctor = repo.doctor()
            self.assertFalse(doctor["ok"])
            self.assertIn("schema_triggers", doctor["issues"])
        finally:
            repo.close()

        # Metadata-only marker present but contents/anchors injected: corrupt.
        mixed_path = Path(self.tmp.name) / "mixed-marker.sqlite3"
        repo = SourceRepository(mixed_path)
        try:
            repo.register("src-1", "Source", idempotency_key="reg")
            repo.grant("src-1", "local", idempotency_key="grant")
            sha = _sha("meta")
            repo.version("src-1", "v1", "ref", sha, idempotency_key="vm")
            self.assertEqual(
                ("metadata_only", None, None),
                tuple(repo.db.execute(
                    "SELECT ingest_mode,raw_retention,anchors_manifest_sha256 "
                    "FROM source_ingest_meta WHERE source_id='src-1' AND version_id='v1'"
                ).fetchone()),
            )
            self.assertEqual([], repo.list_anchors("src-1", "v1"))
            with self.assertRaises(NotFound):
                repo.get_paragraphs("src-1", "v1")
            auto = repo.create_candidate("c-meta", "src-1", "v1", {"summary": "m"}, idempotency_key="cm")
            self.assertEqual("candidate", auto["evidence"][0]["locator"])
            repo.create_card("m-meta", "c-meta", _content(version_id="v1"), idempotency_key="mm")
            repo.approve("m-meta", 1, idempotency_key="am")
            self.assertEqual(["m-meta"], [c["card_id"] for c in repo.search_eligible()])
            self.assertTrue(repo.doctor()["ok"], repo.doctor())
        finally:
            repo.close()

    def test_missing_or_weakened_marker_trigger_blocks_open_and_runtime(self):
        marker_triggers = (
            "source_ingest_meta_no_update",
            "source_ingest_meta_no_delete",
            "source_ingest_meta_no_replace",
        )
        for idx, trigger in enumerate(marker_triggers):
            path = Path(self.tmp.name) / f"missing-trigger-{idx}.sqlite3"
            repo = self._build_ingested_card_scenario(path, ("SELECT 1", ()))
            repo.db.execute(f"DROP TRIGGER {trigger}")
            # Runtime gate on the same open connection: reads and writes fail
            # closed before returning eligibility or committing changes.
            with self.assertRaises(SchemaMismatch):
                repo.search_eligible()
            with self.assertRaises(SchemaMismatch):
                repo.search_report()
            with self.assertRaises(SchemaMismatch):
                repo.get_card("m1")
            with self.assertRaises(SchemaMismatch):
                repo.list_anchors("src-1", "v1")
            with self.assertRaises(SchemaMismatch):
                repo.get_paragraphs("src-1", "v1")
            with self.assertRaises(SchemaMismatch):
                repo.list_versions("src-1")
            with self.assertRaises(SchemaMismatch):
                repo.create_candidate(
                    "c-new", "src-1", "v1", {"summary": "x"}, idempotency_key=f"missing-c-{idx}"
                )
            with self.assertRaises(SchemaMismatch):
                repo.approve("m2", 1, idempotency_key=f"missing-a-{idx}")
            with self.assertRaises(SchemaMismatch):
                repo.ingest_text(
                    "src-1", f"v{idx + 2}", "New text", idempotency_key=f"missing-i-{idx}"
                )
            self.assertIsNone(
                repo.db.execute("SELECT 1 FROM candidates WHERE candidate_id='c-new'").fetchone()
            )
            self.assertEqual(
                0,
                repo.db.execute("SELECT COUNT(*) FROM approvals WHERE card_id='m2'").fetchone()[0],
            )
            self.assertIsNone(
                repo.db.execute(
                    "SELECT 1 FROM source_versions WHERE source_id='src-1' AND version_id=?",
                    (f"v{idx + 2}",),
                ).fetchone()
            )
            # doctor remains read-only and reports the missing trigger.
            doctor = repo.doctor()
            self.assertFalse(doctor["ok"])
            self.assertIn("schema_triggers", doctor["issues"])
            repo.close()
            # Reopening in either mode fails closed before any query/write.
            with self.assertRaises(SchemaMismatch):
                SourceRepository(path)
            with self.assertRaises(SchemaMismatch):
                SourceRepository(path, initialize=False)
            # Failed opens did not silently repair the missing trigger.
            conn = sqlite3.connect(str(path))
            try:
                self.assertIsNone(
                    conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?",
                        (trigger,),
                    ).fetchone()
                )
            finally:
                conn.close()

        # A same-named trigger with weakened/incorrect definition also fails.
        weak_path = Path(self.tmp.name) / "weak-trigger.sqlite3"
        repo = self._build_ingested_card_scenario(weak_path, ("SELECT 1", ()))
        try:
            repo.db.execute("DROP TRIGGER source_ingest_meta_no_delete")
            repo.db.execute(
                "CREATE TRIGGER source_ingest_meta_no_delete BEFORE DELETE ON source_ingest_meta "
                "WHEN 0 BEGIN SELECT RAISE(ABORT,'immutable_ingest_meta'); END"
            )
        finally:
            repo.close()
        with self.assertRaises(SchemaMismatch):
            SourceRepository(weak_path)
        with self.assertRaises(SchemaMismatch):
            SourceRepository(weak_path, initialize=False)

        # Complete schema still opens read-write and read-only normally.
        ok_path = Path(self.tmp.name) / "complete-triggers.sqlite3"
        repo = self._build_ingested_card_scenario(ok_path, ("SELECT 1", ()))
        repo.close()
        for initialize in (True, False):
            reopened = SourceRepository(ok_path, initialize=initialize)
            try:
                self.assertTrue(reopened.doctor()["ok"], reopened.doctor())
                self.assertEqual(["m1"], [c["card_id"] for c in reopened.search_eligible()])
                self.assertEqual(2, len(reopened.get_paragraphs("src-1", "v1")))
            finally:
                reopened.close()

    def test_doctor_reports_weakened_trigger_definitions_readonly(self):
        originals = {
            "source_ingest_meta_no_update": ("UPDATE", ""),
            "source_ingest_meta_no_delete": ("DELETE", ""),
            "source_ingest_meta_no_replace": (
                "INSERT",
                "WHEN EXISTS(SELECT 1 FROM source_ingest_meta "
                "WHERE source_id=NEW.source_id AND version_id=NEW.version_id)",
            ),
        }
        path = Path(self.tmp.name) / "doctor-weak-triggers.sqlite3"
        repo = self._build_ingested_card_scenario(path, ("SELECT 1", ()))
        try:
            gen = repo.status()["generation"]
            original_sql = {
                name: repo.db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)
                ).fetchone()[0]
                for name in originals
            }

            def weakened_sql(name, variant):
                event, when = originals[name]
                timing = "BEFORE"
                table = "source_ingest_meta"
                body = "BEGIN SELECT RAISE(ABORT,'immutable_ingest_meta'); END"
                if variant == "when_zero":
                    when = "WHEN 0"
                elif variant == "raise_ignore":
                    body = "BEGIN SELECT RAISE(IGNORE); END"
                elif variant == "after":
                    timing = "AFTER"
                elif variant == "wrong_message":
                    body = "BEGIN SELECT RAISE(ABORT,'mutable'); END"
                elif variant == "wrong_table":
                    table = "source_versions"
                    when = ""
                elif variant == "missing_when":
                    when = ""
                return f"CREATE TRIGGER {name} {timing} {event} ON {table} {when} {body}"

            for name in originals:
                variants = ["when_zero", "raise_ignore", "after", "wrong_message", "wrong_table"]
                if name == "source_ingest_meta_no_replace":
                    variants.append("missing_when")
                for variant in variants:
                    weak = weakened_sql(name, variant)
                    # Same-connection weakening.
                    repo.db.execute(f"DROP TRIGGER {name}")
                    repo.db.execute(weak)
                    doctor = repo.doctor()
                    self.assertFalse(doctor["ok"], (name, variant, doctor))
                    self.assertIn("schema_triggers", doctor["issues"], (name, variant))
                    self.assertEqual(
                        weak,
                        repo.db.execute(
                            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                            (name,),
                        ).fetchone()[0],
                    )
                    self.assertEqual(gen, repo.status()["generation"])
                    self.assertEqual(
                        "ingested",
                        repo.db.execute(
                            "SELECT ingest_mode FROM source_ingest_meta "
                            "WHERE source_id='src-1' AND version_id='v1'"
                        ).fetchone()[0],
                    )
                    # Runtime reads/writes stay fail-closed while weakened.
                    with self.assertRaises(SchemaMismatch):
                        repo.search_eligible()
                    with self.assertRaises(SchemaMismatch):
                        repo.create_candidate(
                            "c-weak", "src-1", "v1", {"summary": "x"},
                            idempotency_key=f"weak-{name}-{variant}",
                        )
                    # Restore the original definition for the next variant.
                    repo.db.execute(f"DROP TRIGGER {name}")
                    repo.db.execute(original_sql[name])
                    self.assertTrue(repo.doctor()["ok"], repo.doctor())
            self.assertEqual(gen, repo.status()["generation"])
        finally:
            repo.close()

        # External connection weakens a trigger while the Repository stays open.
        ext_path = Path(self.tmp.name) / "doctor-external-weak.sqlite3"
        repo = self._build_ingested_card_scenario(ext_path, ("SELECT 1", ()))
        try:
            gen = repo.status()["generation"]
            orig = repo.db.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' "
                "AND name='source_ingest_meta_no_delete'"
            ).fetchone()[0]
            ext = sqlite3.connect(str(ext_path), timeout=5)
            try:
                ext.execute("DROP TRIGGER source_ingest_meta_no_delete")
                ext.execute(
                    "CREATE TRIGGER source_ingest_meta_no_delete BEFORE DELETE "
                    "ON source_ingest_meta BEGIN SELECT RAISE(IGNORE); END"
                )
                ext.commit()
            finally:
                ext.close()
            doctor = repo.doctor()
            self.assertFalse(doctor["ok"], doctor)
            self.assertIn("schema_triggers", doctor["issues"])
            self.assertEqual(gen, repo.status()["generation"])
            self.assertEqual(
                "ingested",
                repo.db.execute(
                    "SELECT ingest_mode FROM source_ingest_meta "
                    "WHERE source_id='src-1' AND version_id='v1'"
                ).fetchone()[0],
            )
            with self.assertRaises(SchemaMismatch):
                repo.search_eligible()
            ext = sqlite3.connect(str(ext_path), timeout=5)
            try:
                ext.execute("DROP TRIGGER source_ingest_meta_no_delete")
                ext.execute(orig)
                ext.commit()
            finally:
                ext.close()
            self.assertTrue(repo.doctor()["ok"], repo.doctor())
            self.assertEqual(["m1"], [c["card_id"] for c in repo.search_eligible()])
            self.assertEqual(gen, repo.status()["generation"])
        finally:
            repo.close()

        # Equivalent definition (case/whitespace differences only) stays healthy.
        eq_path = Path(self.tmp.name) / "doctor-equivalent-trigger.sqlite3"
        repo = self._build_ingested_card_scenario(eq_path, ("SELECT 1", ()))
        try:
            gen = repo.status()["generation"]
            orig = repo.db.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' "
                "AND name='source_ingest_meta_no_delete'"
            ).fetchone()[0]
            repo.db.execute("DROP TRIGGER source_ingest_meta_no_delete")
            repo.db.execute(
                "CREATE TRIGGER SOURCE_INGEST_META_NO_DELETE\n"
                "  BEFORE DELETE ON source_ingest_meta\n"
                "BEGIN\n"
                "    SELECT RAISE(ABORT, 'immutable_ingest_meta');\n"
                "END"
            )
            doctor = repo.doctor()
            self.assertTrue(doctor["ok"], doctor)
            self.assertEqual([], doctor["issues"])
            self.assertEqual(gen, repo.status()["generation"])
            self.assertEqual(["m1"], [c["card_id"] for c in repo.search_eligible()])
            repo.db.execute("DROP TRIGGER SOURCE_INGEST_META_NO_DELETE")
            repo.db.execute(orig)
            self.assertTrue(repo.doctor()["ok"], repo.doctor())
        finally:
            repo.close()

    def test_missing_anchors_on_ingested_version_fail_closed_auto_evidence(self):
        # F-02: deleting anchor rows must not let auto-evidence fall back to
        # "candidate" for an ingested version (source_contents still present).
        self.setup_granted()
        self.r.ingest_text("src-1", "v1", "One.\n\nTwo.", idempotency_key="ing")
        pre = self.r.create_candidate("c-pre", "src-1", "v1", {"summary": "pre"}, idempotency_key="cpre")
        self.assertEqual("p0001", pre["evidence"][0]["locator"])
        self.r.db.execute(
            "DELETE FROM source_anchors WHERE source_id='src-1' AND version_id='v1'"
        )
        ev = [{"source_id": "src-1", "version_id": "v1", "anchor": "p0001"}]
        with self.assertRaises(InvariantViolation):
            self.r.create_candidate("c-auto", "src-1", "v1", {"summary": "auto"}, idempotency_key="cauto")
        with self.assertRaises(InvariantViolation):
            self.r.create_candidate(
                "c-ev", "src-1", "v1", {"summary": "ev", "evidence": ev}, idempotency_key="cev"
            )
        self.assertIsNone(self.r._candidate_row("c-auto"))
        self.assertIsNone(self.r._candidate_row("c-ev"))
        with self.assertRaises(InvariantViolation):
            self.r.get_candidate("c-pre")
        with self.assertRaises(InvariantViolation):
            self.r.create_card(
                "m-pre", "c-pre", _content(version_id="v1", evidence=ev), idempotency_key="mpre"
            )
        with self.assertRaises(InvariantViolation):
            self.r.list_anchors("src-1", "v1")
        doctor = self.r.doctor()
        self.assertFalse(doctor["ok"])
        self.assertIn("source_anchors", doctor["issues"])

        # Metadata-only versions (no source_contents/anchors) keep legacy
        # compatibility: auto-evidence still uses locator="candidate".
        self.r.register("src-2", "Meta", idempotency_key="reg2")
        self.r.grant("src-2", "local", idempotency_key="g2")
        self.r.version("src-2", "v-meta", "ref", _sha("meta"), idempotency_key="vmeta")
        cmeta = self.r.create_candidate("c-meta", "src-2", "v-meta", {"summary": "m"}, idempotency_key="cmeta")
        self.assertEqual("candidate", cmeta["evidence"][0]["locator"])

    def test_pipeline_run_report_path_rejection(self):
        # F-03: embedded/quoted UNC, POSIX absolute paths and drive paths are
        # rejected; legitimate URLs and relative paths remain accepted.
        self.setup_granted()
        self.r.ingest_text("src-1", "v1", "Alpha", idempotency_key="ing")
        rejected = [
            # Backslash UNC at start/embedded/quoted/key.
            {"note": "see \\\\server\\share\\secret.txt here"},
            {"note": "\\\\server\\share\\secret.txt"},
            {"note": 'quote \\\\server\\share\\x end'},
            {"see \\\\server\\share\\x": 1},
            # Forward-slash UNC.
            {"note": "//server/share/secret.txt"},
            {"note": "see //server/share/x here"},
            # POSIX absolute paths: multi-segment, single-segment, trailing slash, quoted, label-prefixed.
            {"note": "/home/"},
            {"note": "/Users/"},
            {"note": "/etc/"},
            {"note": "/var/"},
            {"note": "/tmp/"},
            {"note": "/home"},
            {"note": '"/etc/"'},
            {"note": "read /home/hp/secret.txt now"},
            {"note": '"/etc/passwd"'},
            {"note": "path=/var/log/app.log"},
            {"note": "path:/home/hp/secret.txt"},
            {"note": "path://home/hp/secret.txt"},
            {"note": "see 'etc' vs '/etc/'"},
            {"note": "open /tmp/a/b now"},
            {"nested": [{"items": [{"p": "x /tmp/a/b y"}]}]},
            {"inner": {"k": "quote '/Users/hp/secret' end"}},
            # Drive paths and host file URIs.
            {"note": "C:\\Users\\hp\\secret.txt"},
            {"note": "D:/data/secret.txt"},
            {"note": "E:\\secret.txt"},
            {"note": "file:///C:/Users/hp/secret.txt"},
            {"note": "file:///home/hp/secret.txt"},
            {"note": "FILE:///etc/passwd"},
            {"note": "file://localhost/home/hp/secret.txt"},
            # Mixed URL plus embedded host path.
            {"note": "see https://example.org/a/b and /home/hp/secret.txt"},
        ]
        for idx, report in enumerate(rejected):
            rid = f"RUN-bad-{idx}"
            with self.assertRaises(InvalidInput) as caught:
                self.r.save_pipeline_run(
                    rid, "src-1", "v1", "completed", report, idempotency_key=f"badpath-{idx}"
                )
            text = str(caught.exception)
            self.assertEqual("invalid_input", getattr(caught.exception, "code", None))
            for secret in ("server", "share", "secret", "passwd", "/home", "/etc", "/var", "/tmp", "/Users", "C:\\", "D:/", "E:\\", "file:", "FILE:"):
                self.assertNotIn(secret, text)
            with self.assertRaises(NotFound):
                self.r.get_pipeline_run(rid)
        self.assertEqual([], self.r.list_pipeline_runs())

        allowed = {
            "source": "https://example.org/path",
            "docs": "docs/report.json",
            "message": "see https://example.org/a/b?x=1 now and http://example.com/x",
            "font": "HTTP://EXAMPLE.ORG/a/b",
            "port_url": "https://example.org:8443/a/b",
            "anchors": ["p0001"],
            "relative": "relative/path/file.txt",
            "relative2": "a/b/c.json",
            "label": "http://example.com/x",
        }
        saved = self.r.save_pipeline_run(
            "RUN-url", "src-1", "v1", "completed", allowed, idempotency_key="url-ok"
        )
        self.assertFalse(saved["existing"])
        self.assertEqual(allowed, self.r.get_pipeline_run("RUN-url")["report"])
        self.assertEqual(["RUN-url"], [r["run_id"] for r in self.r.list_pipeline_runs()])
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_concurrent_ingest_text_versions_stay_contiguous(self):
        self.setup_granted()
        errors = []

        def add(i):
            db = SourceRepository(self.db)
            try:
                db.ingest_text(
                    "src-1", f"v{i}", f"Title {i}\n\nBody {i}", idempotency_key=f"ing-{i}"
                )
            except Exception as exc:  # noqa: BLE001 - collected for assertion
                errors.append(exc)
            finally:
                db.close()

        threads = [threading.Thread(target=add, args=(i,)) for i in range(1, 5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([], errors)
        versions = self.r.list_versions("src-1")
        self.assertEqual([1, 2, 3, 4], [v["version_order"] for v in versions])
        self.assertEqual(8, self.r.db.execute("SELECT COUNT(*) FROM source_anchors").fetchone()[0])
        self.assertEqual(4, self.r.db.execute("SELECT COUNT(*) FROM source_contents").fetchone()[0])
        for version in versions:
            paragraphs = self.r.get_paragraphs("src-1", version["version_id"])
            self.assertEqual(2, len(paragraphs))
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_schema_version_exposes_new_tables(self):
        self.assertEqual(6, SCHEMA_VERSION)
        self.assertEqual(SCHEMA_VERSION, self.r.status()["schema_version"])
        tables = {
            row[0]
            for row in self.r.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for name in ("source_contents", "source_anchors", "source_ingest_meta", "pipeline_runs"):
            self.assertIn(name, tables)
        triggers = {
            row[0]
            for row in self.r.db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            ).fetchall()
        }
        self.assertIn("source_ingest_meta_no_update", triggers)
        self.assertIn("source_ingest_meta_no_delete", triggers)
        self.assertIn("source_ingest_meta_no_replace", triggers)
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_cli_safe_error(self):
        script = Path(__file__).resolve().parents[1] / "source_cli.py"
        p = subprocess.run(
            [sys.executable, str(script), "--db", str(self.db), "register", "bad/id", "title", "--key", "x"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(2, p.returncode)
        self.assertEqual('{"error": "invalid_input", "ok": false}', p.stderr.strip())
        self.assertNotIn("Traceback", p.stderr)


if __name__ == "__main__":
    unittest.main()
