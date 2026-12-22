import hashlib
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from storyloom.sqlite_source import (
    SCHEMA_VERSION,
    Conflict,
    InvalidInput,
    InvariantViolation,
    NotFound,
    SchemaMismatch,
    SourceRepository,
    StorageFailure,
    Unauthorized,
)

COLLECTION_TABLES = (
    "collection_proposals",
    "collection_approvals",
    "collection_runs",
    "provider_usage",
)
EXPECTED_COLLECTION_COLUMNS = {
    "collection_proposals": [
        "proposal_id", "url", "title", "snippet", "domain", "score",
        "provider", "status", "created_at_ms", "updated_at_ms",
    ],
    "collection_approvals": [
        "proposal_id", "source_id", "approval_revision", "collection_path",
        "access", "processing", "raw_retention", "rights_basis", "reviewer",
        "state", "failure_reason", "approved_at_ms", "updated_at_ms",
    ],
    "collection_runs": [
        "run_id", "command", "proposal_id", "collection_path", "provider",
        "execution_mode", "upstream_version", "status", "target_status",
        "failure_reason", "warnings_json", "report_json", "report_sha256",
        "created_at_ms",
    ],
    "provider_usage": ["provider", "period", "credits", "updated_at_ms"],
}


def _sha(value):
    if isinstance(value, str):
        value = value.encode("utf-8")
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _tables(path):
    con = sqlite3.connect(str(path))
    try:
        return {
            row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    finally:
        con.close()


def _triggers(path):
    con = sqlite3.connect(str(path))
    try:
        return {
            row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            ).fetchall()
        }
    finally:
        con.close()


def _schema_version(path):
    con = sqlite3.connect(str(path))
    try:
        return con.execute("SELECT schema_version FROM schema_meta WHERE singleton=1").fetchone()[0]
    finally:
        con.close()


def _make_v4_db(path, *, missing_trigger=None, conflict_table=None, conflict_view=None):
    """Create a populated v4 database by removing v5 objects from a v5 DB."""
    repo = SourceRepository(path)
    try:
        repo.register("src-1", "Original Source", idempotency_key="reg-1")
        repo.grant("src-1", "alice", idempotency_key="grant-1")
        repo.ingest_text(
            "src-1", "v1", "First paragraph.\n\nSecond paragraph.",
            raw_retention="allowed", actor="alice", idempotency_key="ing-1",
        )
    finally:
        repo.close()
    con = sqlite3.connect(str(path))
    try:
        con.execute("PRAGMA foreign_keys=OFF")
        for table in ("collection_approvals", "collection_proposals", "collection_runs", "provider_usage"):
            con.execute(f"DROP TABLE IF EXISTS {table}")
        if conflict_table:
            con.execute(conflict_table)
        if conflict_view:
            con.execute(conflict_view)
        if missing_trigger:
            con.execute(f"DROP TRIGGER {missing_trigger}")
        con.execute("UPDATE schema_meta SET schema_version=4 WHERE singleton=1")
        con.commit()
    finally:
        con.close()


def _proposal_kwargs(**overrides):
    base = {
        "proposal_id": "PROP-abc123",
        "url": "https://example.org/article",
        "title": "Example Article",
        "snippet": "A short snippet.",
        "domain": "example.org",
        "score": 0.75,
        "provider": "tavily",
    }
    base.update(overrides)
    return base


def _approval_kwargs(**overrides):
    base = {
        "path": "direct_origin_fetch",
        "access": "allowed",
        "processing": "allowed",
        "raw_retention": "allowed",
        "rights_basis": "Site terms permit local research use.",
        "reviewer": "reviewer-1",
    }
    base.update(overrides)
    return base


def _run_report(**overrides):
    base = {
        "command": "collect",
        "status": "completed",
        "proposal_id": "PROP-abc123",
        "collection_path": "direct_origin_fetch",
        "provider": "tavily",
        "execution_mode": "local",
        "upstream_version": "1.2.3",
        "target_status": 200,
        "failure_reason": None,
        "warnings": ["slow_origin"],
        "counts": {"items": 2, "bytes": 1024},
        "items": [
            {"url": "https://example.org/a/b?x=1", "title": "A"},
            {"url": "https://example.org/c/d#frag", "title": "C"},
        ],
        "artifact": "docs/report.json",
    }
    base.update(overrides)
    return base


class _RepoTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "collection.sqlite3"
        self._repos = []
        self.r = self.open_repo(self.db)

    def tearDown(self):
        for repo in reversed(self._repos):
            try:
                repo.close()
            except Exception:
                pass
        self._repos.clear()
        self.tmp.cleanup()

    def open_repo(self, path=None, *, initialize=True):
        repo = SourceRepository(self.db if path is None else path, initialize=initialize)
        self._repos.append(repo)
        return repo

    def create_proposal(self, proposal_id="PROP-abc123", **overrides):
        kwargs = _proposal_kwargs(proposal_id=proposal_id)
        kwargs.update(overrides)
        return self.r.create_collection_proposal(**kwargs, idempotency_key=f"create-{proposal_id}")

    def approve(self, proposal_id="PROP-abc123", actor="alice", key=None, **overrides):
        kwargs = _approval_kwargs()
        kwargs.update(overrides)
        if key is None:
            key = f"approve-{proposal_id}-{len(overrides)}"
        return self.r.approve_collection(
            proposal_id, actor=actor, idempotency_key=key, **kwargs
        )

    def event_count(self, event_type=None):
        if event_type is None:
            return self.r.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        return self.r.db.execute(
            "SELECT COUNT(*) FROM events WHERE event_type=?", (event_type,)
        ).fetchone()[0]


class SchemaAndMigrationTests(_RepoTestCase):
    def setUp(self):
        # Migration tests build their own database files and open only the
        # connections they need.
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "collection.sqlite3"
        self._repos = []
        self.r = None

    def test_new_database_has_v5_schema_and_doctor_ok(self):
        self.r = self.open_repo()
        self.assertEqual(6, SCHEMA_VERSION)
        self.assertEqual(6, _schema_version(self.db))
        status = self.r.status()
        self.assertEqual(6, status["schema_version"])
        self.assertEqual(0, status["generation"])
        tables = _tables(self.db)
        for table in COLLECTION_TABLES:
            self.assertIn(table, tables)
            columns = [
                row[1] for row in self.r.db.execute(f"PRAGMA table_info({table})").fetchall()
            ]
            self.assertEqual(EXPECTED_COLLECTION_COLUMNS[table], columns, table)
        doctor = self.r.doctor()
        self.assertTrue(doctor["ok"], doctor)
        self.assertEqual([], doctor["issues"])
        self.assertEqual(6, doctor["schema_version"])

    def test_read_only_open_supports_all_collection_reads(self):
        self.r = self.open_repo()
        self.create_proposal()
        self.approve()
        self.r.add_provider_usage("tavily", "2026-12", 4, idempotency_key="usage-1")
        self.r.save_collection_run("RUN-1", _run_report(), idempotency_key="run-1")
        generation = self.r.status()["generation"]
        events = self.event_count()

        ro = self.open_repo(initialize=False)
        self.assertEqual(6, ro.status()["schema_version"])
        self.assertTrue(ro.doctor()["ok"], ro.doctor())
        self.assertEqual("PROP-abc123", ro.get_collection_proposal("PROP-abc123")["proposal_id"])
        self.assertEqual(["PROP-abc123"], [p["proposal_id"] for p in ro.list_collection_proposals()])
        self.assertEqual(1, ro.get_collection_approval("PROP-abc123")["approval_revision"])
        self.assertEqual("RUN-1", ro.get_collection_run("RUN-1")["run_id"])
        self.assertEqual(["RUN-1"], [x["run_id"] for x in ro.list_collection_runs()])
        self.assertEqual(["RUN-1"], [
            x["run_id"] for x in ro.list_collection_runs(proposal_id="PROP-abc123")
        ])
        self.assertEqual(4, ro.get_provider_usage("tavily", "2026-12"))
        with self.assertRaises(NotFound):
            ro.get_collection_run("RUN-missing")
        with self.assertRaises(StorageFailure):
            ro.add_provider_usage("tavily", "2026-12", 1, idempotency_key="ro-write")
        self.assertEqual(generation, ro.status()["generation"])
        self.assertEqual(events, ro.db.execute("SELECT COUNT(*) FROM events").fetchone()[0])

    def test_v4_to_v5_upgrade_preserves_data_and_new_api_works(self):
        _make_v4_db(self.db)
        self.assertEqual(4, _schema_version(self.db))
        self.assertFalse(set(COLLECTION_TABLES) & _tables(self.db))

        repo = self.open_repo()
        self.assertEqual(6, repo.status()["schema_version"])
        self.assertEqual(6, _schema_version(self.db))
        self.assertTrue(set(COLLECTION_TABLES) <= _tables(self.db))
        self.assertTrue(repo.doctor()["ok"], repo.doctor())

        # Original source/grant/version/content/anchor data is intact.
        self.assertEqual("active", repo.query_version("src-1", "v1")["lifecycle"])
        self.assertEqual(["v1"], [v["version_id"] for v in repo.list_versions("src-1")])
        self.assertEqual(2, len(repo.list_anchors("src-1", "v1")))
        paragraphs = repo.get_paragraphs("src-1", "v1", actor="alice")
        self.assertEqual(["First paragraph.", "Second paragraph."], [p["text"] for p in paragraphs])
        grant = repo.db.execute(
            "SELECT granted,grant_revision FROM source_grants WHERE source_id='src-1' AND principal='alice'"
        ).fetchone()
        self.assertEqual((1, 1), (grant["granted"], grant["grant_revision"]))
        self.assertEqual({"events_no_update", "events_no_delete", "card_revisions_no_update",
                          "card_revisions_no_delete", "source_ingest_meta_no_update",
                          "source_ingest_meta_no_delete", "source_ingest_meta_no_replace"},
                         _triggers(self.db) & {
                             "events_no_update", "events_no_delete", "card_revisions_no_update",
                             "card_revisions_no_delete", "source_ingest_meta_no_update",
                             "source_ingest_meta_no_delete", "source_ingest_meta_no_replace",
                         })

        # The upgraded database supports the v5 collection API.
        repo.create_collection_proposal(**_proposal_kwargs(), idempotency_key="up-p")
        repo.approve_collection("PROP-abc123", **_approval_kwargs(), actor="alice", idempotency_key="up-a")
        self.assertEqual("approved", repo.get_collection_proposal("PROP-abc123")["status"])
        self.assertTrue(repo.doctor()["ok"], repo.doctor())

        # Read-only open of the upgraded db works and a v5->v5 reopen is idempotent.
        ro = self.open_repo(initialize=False)
        self.assertEqual(6, ro.status()["schema_version"])
        self.assertEqual("approved", ro.get_collection_approval("PROP-abc123")["state"])
        repo.close()
        reopened = self.open_repo(initialize=True)
        self.assertEqual(6, reopened.status()["schema_version"])
        self.assertTrue(reopened.doctor()["ok"], reopened.doctor())

    def test_v4_upgrade_missing_trigger_fails_without_changes(self):
        _make_v4_db(self.db, missing_trigger="source_ingest_meta_no_delete")
        with self.assertRaises(SchemaMismatch):
            SourceRepository(self.db, initialize=True)
        self.assertEqual(4, _schema_version(self.db))
        self.assertFalse(set(COLLECTION_TABLES) & _tables(self.db))
        self.assertNotIn("source_ingest_meta_no_delete", _triggers(self.db))
        con = sqlite3.connect(str(self.db))
        try:
            self.assertEqual(1, con.execute("SELECT COUNT(*) FROM sources WHERE source_id='src-1'").fetchone()[0])
            self.assertEqual(1, con.execute("SELECT COUNT(*) FROM source_versions WHERE source_id='src-1'").fetchone()[0])
            self.assertEqual(2, con.execute("SELECT COUNT(*) FROM source_anchors WHERE source_id='src-1'").fetchone()[0])
            self.assertEqual("alice", con.execute(
                "SELECT principal FROM source_grants WHERE source_id='src-1'"
            ).fetchone()[0])
        finally:
            con.close()

    def test_v4_upgrade_is_atomic_on_mid_ddl_failure(self):
        # A pre-existing object named provider_usage passes the CREATE TABLE
        # IF NOT EXISTS statements for the other tables and then fails the
        # exact-schema validation, exercising rollback after partial DDL.
        _make_v4_db(self.db, conflict_table="CREATE TABLE provider_usage(x TEXT)")
        with self.assertRaises(SchemaMismatch):
            SourceRepository(self.db, initialize=True)
        self.assertEqual(4, _schema_version(self.db))
        tables = _tables(self.db)
        for table in ("collection_proposals", "collection_approvals", "collection_runs"):
            self.assertNotIn(table, tables)
        self.assertIn("provider_usage", tables)
        con = sqlite3.connect(str(self.db))
        try:
            self.assertEqual(["x"], [r[1] for r in con.execute("PRAGMA table_info(provider_usage)").fetchall()])
            self.assertEqual(1, con.execute("SELECT COUNT(*) FROM source_versions WHERE source_id='src-1'").fetchone()[0])
        finally:
            con.close()

    def test_v4_upgrade_rejects_conflicting_view_object(self):
        # A view squatting on a v5 table name is a schema mismatch and must
        # not leave any partially created collection table behind.
        _make_v4_db(self.db, conflict_view="CREATE VIEW collection_runs AS SELECT 1 AS x")
        with self.assertRaises(SchemaMismatch):
            SourceRepository(self.db, initialize=True)
        self.assertEqual(4, _schema_version(self.db))
        tables = _tables(self.db)
        for table in ("collection_proposals", "collection_approvals", "provider_usage"):
            self.assertNotIn(table, tables)
        self.assertNotIn("collection_runs", tables)
        con = sqlite3.connect(str(self.db))
        try:
            self.assertEqual(
                ("collection_runs", "view"),
                con.execute(
                    "SELECT name,type FROM sqlite_master WHERE name='collection_runs'"
                ).fetchone(),
            )
        finally:
            con.close()

    def test_v4_read_only_and_unknown_version_are_schema_mismatch_without_writes(self):
        _make_v4_db(self.db)
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        with self.assertRaises(SchemaMismatch):
            SourceRepository(self.db, initialize=False)
        self.assertEqual(before, hashlib.sha256(self.db.read_bytes()).hexdigest())
        self.assertEqual(4, _schema_version(self.db))
        self.assertFalse(set(COLLECTION_TABLES) & _tables(self.db))

        for version in (99, 3, 5):
            con = sqlite3.connect(str(self.db))
            try:
                con.execute("UPDATE schema_meta SET schema_version=? WHERE singleton=1", (version,))
                con.commit()
            finally:
                con.close()
            for initialize in (True, False):
                with self.assertRaises(SchemaMismatch):
                    SourceRepository(self.db, initialize=initialize)
            self.assertEqual(version, _schema_version(self.db))
            self.assertFalse(set(COLLECTION_TABLES) & _tables(self.db))

    def test_doctor_reports_missing_collection_table_and_does_not_repair(self):
        self.r = self.open_repo()
        con = sqlite3.connect(str(self.db))
        try:
            con.execute("PRAGMA foreign_keys=OFF")
            con.execute("DROP TABLE collection_runs")
            con.commit()
        finally:
            con.close()
        repo = self.open_repo()
        doctor = repo.doctor()
        self.assertFalse(doctor["ok"])
        self.assertIn("schema_tables", doctor["issues"])
        self.assertNotIn("collection_runs", _tables(self.db))
        with self.assertRaises(SchemaMismatch):
            repo.get_collection_run("RUN-x")
        with self.assertRaises(SchemaMismatch):
            repo.save_collection_run("RUN-x", {"command": "collect", "status": "ok"}, idempotency_key="x")
        # doctor itself did not recreate the table
        self.assertFalse(repo.doctor()["ok"])
        self.assertNotIn("collection_runs", _tables(self.db))


class ProposalTests(_RepoTestCase):
    def test_create_proposal_fields_and_idempotent_replay(self):
        result = self.r.create_collection_proposal(
            "PROP-abc123", "  https://example.org/article  ", " Title ",
            " snippet ", "example.org", 1, "tavily", idempotency_key="p-1",
        )
        self.assertFalse(result["existing"])
        self.assertEqual("PROP-abc123", result["proposal_id"])
        self.assertEqual("https://example.org/article", result["url"])
        self.assertEqual("Title", result["title"])
        self.assertEqual("snippet", result["snippet"])
        self.assertEqual("example.org", result["domain"])
        self.assertEqual(1.0, result["score"])
        self.assertIsInstance(result["score"], float)
        self.assertEqual("tavily", result["provider"])
        self.assertEqual("pending", result["status"])
        self.assertIsInstance(result["created_at_ms"], int)
        self.assertIsInstance(result["updated_at_ms"], int)
        self.assertEqual(result["created_at_ms"], result["updated_at_ms"])
        self.assertEqual(1, self.event_count("collection.proposal.create"))
        generation = self.r.status()["generation"]

        # Same key + same data returns the stored result without side effects.
        replay_same_key = self.r.create_collection_proposal(
            "PROP-abc123", "https://example.org/article", "Title",
            "snippet", "example.org", 1, "tavily", idempotency_key="p-1",
        )
        self.assertEqual(result, replay_same_key)
        self.assertEqual(generation, self.r.status()["generation"])
        self.assertEqual(1, self.event_count("collection.proposal.create"))

        # Same proposal fields under a new idempotency key reports existing.
        replay_new_key = self.r.create_collection_proposal(
            "PROP-abc123", "https://example.org/article", "Title",
            "snippet", "example.org", 1.0, "tavily", idempotency_key="p-2",
        )
        self.assertTrue(replay_new_key["existing"])
        self.assertEqual("PROP-abc123", replay_new_key["proposal_id"])
        self.assertEqual("Title", replay_new_key["title"])
        # A fresh key is its own audited command (existing=True), so it adds
        # one event/generation step without creating a second proposal.
        self.assertEqual(2, self.event_count("collection.proposal.create"))
        self.assertEqual(generation + 1, self.r.status()["generation"])
        self.assertEqual(1, len(self.r.list_collection_proposals()))
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_create_proposal_conflicts_do_not_write(self):
        self.create_proposal()
        generation = self.r.status()["generation"]
        events = self.event_count()
        variants = [
            _proposal_kwargs(title="Different"),
            _proposal_kwargs(snippet="Other snippet"),
            _proposal_kwargs(domain="other.org"),
            _proposal_kwargs(provider="firecrawl"),
            _proposal_kwargs(score=0.1),
            _proposal_kwargs(score=None),
            _proposal_kwargs(url="https://example.org/other"),
            _proposal_kwargs(proposal_id="PROP-other", url="https://example.org/article"),
            # Case-variant proposal id would derive the same source_id on approval.
            _proposal_kwargs(proposal_id="PROP-ABC123", url="https://example.org/case"),
        ]
        for idx, kwargs in enumerate(variants):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(Conflict):
                    self.r.create_collection_proposal(**kwargs, idempotency_key=f"conflict-{idx}")
        # Same idempotency key with changed parameters also conflicts.
        with self.assertRaises(Conflict):
            self.r.create_collection_proposal(
                **_proposal_kwargs(title="Changed"), idempotency_key="create-PROP-abc123"
            )
        self.assertEqual(generation, self.r.status()["generation"])
        self.assertEqual(events, self.event_count())
        self.assertEqual(["PROP-abc123"], [p["proposal_id"] for p in self.r.list_collection_proposals()])
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_create_proposal_invalid_inputs(self):
        bad_cases = [
            ("proposal_id", "bad"), ("proposal_id", "PROP-"),
            ("proposal_id", "PROP-" + "a" * 124), ("proposal_id", "prop-abc"),
            ("proposal_id", "PROP-a\x00b"), ("proposal_id", None), ("proposal_id", 7),
            ("url", "http://example.org/a"), ("url", "ftp://example.org/a"),
            ("url", "https://user:pass@example.org/a"), ("url", "https://user@example.org/a"),
            ("url", "https://example.org/" + "a" * 2048), ("url", "https://example.org/\x00"),
            ("url", "https://example.org/a b"), ("url", "https:///a"),
            ("url", "https://example.org:99999/a"), ("url", "https://example.org\\a"),
            ("url", "https://"), ("url", None),
            ("title", ""), ("title", "   "), ("title", "x" * 513),
            ("title", "a\x00b"), ("title", None),
            ("snippet", "x" * 4097), ("snippet", "a\x00b"), ("snippet", None),
            ("domain", ""), ("domain", "a/b"), ("domain", "user@host"),
            ("domain", "example.org:443"), ("domain", "exa mple.org"),
            ("domain", "x" * 254), ("domain", None),
            ("provider", ""), ("provider", "bad provider"), ("provider", "x" * 65),
            ("provider", "-bad"), ("provider", None),
            ("score", float("nan")), ("score", float("inf")), ("score", float("-inf")),
            ("score", True), ("score", "0.5"), ("score", 10 ** 400),
        ]
        for idx, (field, value) in enumerate(bad_cases):
            with self.subTest(field=field, value=repr(value)[:40]):
                kwargs = _proposal_kwargs(**{field: value})
                with self.assertRaises(InvalidInput):
                    self.r.create_collection_proposal(**kwargs, idempotency_key=f"bad-{idx}")
        for key in (None, "", "bad/key", "a" * 129, 5):
            with self.subTest(key=repr(key)):
                with self.assertRaises(InvalidInput):
                    self.r.create_collection_proposal(**_proposal_kwargs(), idempotency_key=key)
        # The keyword is required by the public signature, so omitting it is
        # rejected before any write happens.
        with self.assertRaises(TypeError):
            self.r.create_collection_proposal(**_proposal_kwargs())
        with self.assertRaises(InvalidInput):
            self.r.create_collection_proposal(**_proposal_kwargs(), actor="bad/actor", idempotency_key="bad-actor")
        self.assertEqual([], self.r.list_collection_proposals())
        self.assertEqual(0, self.event_count())
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_empty_snippet_and_null_score_are_allowed(self):
        created = self.create_proposal(proposal_id="PROP-empty", snippet="", score=None)
        self.assertEqual("", created["snippet"])
        self.assertIsNone(created["score"])
        got = self.r.get_collection_proposal("PROP-empty")
        self.assertEqual("", got["snippet"])
        self.assertIsNone(got["score"])
        self.assertEqual(created["proposal_id"], got["proposal_id"])
        self.assertEqual(created["url"], got["url"])

    def test_get_and_list_proposals_order_and_not_found(self):
        self.create_proposal(proposal_id="PROP-b", url="https://example.org/b")
        time.sleep(0.002)
        self.create_proposal(proposal_id="PROP-a", url="https://example.org/a")
        time.sleep(0.002)
        self.create_proposal(proposal_id="PROP-c", url="https://example.org/c")
        items = self.r.list_collection_proposals()
        self.assertEqual(["PROP-b", "PROP-a", "PROP-c"], [p["proposal_id"] for p in items])
        expected_order = sorted(items, key=lambda p: (p["created_at_ms"], p["proposal_id"]))
        self.assertEqual([p["proposal_id"] for p in expected_order], [p["proposal_id"] for p in items])
        for item in items:
            self.assertNotIn("existing", item)
        got = self.r.get_collection_proposal("PROP-a")
        self.assertEqual("https://example.org/a", got["url"])
        with self.assertRaises(NotFound):
            self.r.get_collection_proposal("PROP-missing")
        for bad in ("bad", "PROP-", "PROP-" + "a" * 124, None):
            with self.assertRaises(InvalidInput):
                self.r.get_collection_proposal(bad)


class ApprovalTests(_RepoTestCase):
    def test_approve_creates_source_grant_and_approval(self):
        self.create_proposal()
        generation = self.r.status()["generation"]
        result = self.approve(actor="reviewer-1", key="app-1")
        self.assertEqual("PROP-abc123", result["proposal_id"])
        self.assertEqual("prop-abc123", result["source_id"])
        self.assertEqual("https://example.org/article", result["url"])
        self.assertEqual("Example Article", result["title"])
        self.assertEqual(1, result["approval_revision"])
        self.assertEqual("direct_origin_fetch", result["path"])
        self.assertEqual("direct_origin_fetch", result["collection_path"])
        self.assertEqual("allowed", result["access"])
        self.assertEqual("allowed", result["processing"])
        self.assertEqual("allowed", result["raw_retention"])
        self.assertEqual("Site terms permit local research use.", result["rights_basis"])
        self.assertEqual("reviewer-1", result["reviewer"])
        self.assertEqual("approved", result["state"])
        self.assertIsNone(result["failure_reason"])
        self.assertEqual("approved", result["proposal_status"])
        self.assertIsInstance(result["approved_at_ms"], int)
        self.assertIsInstance(result["updated_at_ms"], int)

        source = self.r.db.execute(
            "SELECT title,lifecycle,auth_revision FROM sources WHERE source_id='prop-abc123'"
        ).fetchone()
        self.assertEqual(("Example Article", "active", 1), tuple(source))
        grant = self.r.db.execute(
            "SELECT granted,grant_revision FROM source_grants "
            "WHERE source_id='prop-abc123' AND principal='reviewer-1'"
        ).fetchone()
        self.assertEqual((1, 1), (grant["granted"], grant["grant_revision"]))
        self.assertEqual("approved", self.r.get_collection_proposal("PROP-abc123")["status"])
        self.assertEqual(result, self.r.get_collection_approval("PROP-abc123"))
        self.assertEqual(1, self.event_count("collection.approve"))
        self.assertEqual(generation + 1, self.r.status()["generation"])

        # Same idempotency key replays the stored result without a new revision.
        replay = self.approve(actor="reviewer-1", key="app-1")
        self.assertEqual(result, replay)
        self.assertEqual(1, self.event_count("collection.approve"))
        self.assertEqual(generation + 1, self.r.status()["generation"])
        self.assertEqual(1, self.r.get_collection_approval("PROP-abc123")["approval_revision"])
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_reapproval_increments_revision_and_updates_fields(self):
        self.create_proposal()
        first = self.approve(actor="alice", key="a1")
        second = self.approve(
            actor="alice", key="a2",
            path="tavily_extract", access="denied", processing="unknown",
            raw_retention="denied", rights_basis="Updated basis.", reviewer="reviewer-2",
        )
        self.assertEqual(2, second["approval_revision"])
        self.assertEqual("tavily_extract", second["path"])
        self.assertEqual("denied", second["access"])
        self.assertEqual("unknown", second["processing"])
        self.assertEqual("denied", second["raw_retention"])
        self.assertEqual("Updated basis.", second["rights_basis"])
        self.assertEqual("reviewer-2", second["reviewer"])
        self.assertEqual("approved", second["state"])
        self.assertEqual("approved", second["proposal_status"])
        self.assertEqual(first["source_id"], second["source_id"])
        self.assertEqual(1, self.r.db.execute("SELECT COUNT(*) FROM collection_approvals").fetchone()[0])
        self.assertEqual(1, self.r.db.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
        # Re-approval by the same already-granted actor does not churn grants/auth_revision.
        grant = self.r.db.execute(
            "SELECT granted,grant_revision FROM source_grants "
            "WHERE source_id='prop-abc123' AND principal='alice'"
        ).fetchone()
        self.assertEqual((1, 1), (grant["granted"], grant["grant_revision"]))
        self.assertEqual(1, self.r.db.execute(
            "SELECT auth_revision FROM sources WHERE source_id='prop-abc123'"
        ).fetchone()[0])
        self.assertEqual(second, self.r.get_collection_approval("PROP-abc123"))

        # Repeating identical parameters with a fresh key is still a new revision.
        third = self.approve(
            actor="alice", key="a3",
            path="tavily_extract", access="denied", processing="unknown",
            raw_retention="denied", rights_basis="Updated basis.", reviewer="reviewer-2",
        )
        self.assertEqual(3, third["approval_revision"])
        self.assertEqual(3, self.event_count("collection.approve"))
        # Reusing an idempotency key with different approval parameters conflicts.
        with self.assertRaises(Conflict):
            self.approve(actor="alice", key="a3", path="manual_import")
        self.assertEqual(3, self.r.get_collection_approval("PROP-abc123")["approval_revision"])
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_approve_invalid_inputs_and_missing_proposal(self):
        self.create_proposal()
        generation = self.r.status()["generation"]
        bad_overrides = [
            {"path": ""}, {"path": "web"}, {"path": None},
            {"access": "yes"}, {"access": None}, {"access": "allow"},
            {"processing": "yes"}, {"raw_retention": "maybe"},
            {"rights_basis": ""}, {"rights_basis": "   "}, {"rights_basis": "x" * 513},
            {"rights_basis": "a\x00b"}, {"rights_basis": "/home/user/terms"},
            {"rights_basis": "C:\\Users\\x\\terms"}, {"rights_basis": None},
            {"reviewer": ""}, {"reviewer": "   "}, {"reviewer": "x" * 257},
            {"reviewer": "a\x00b"}, {"reviewer": "/etc/passwd"}, {"reviewer": None},
        ]
        for idx, overrides in enumerate(bad_overrides):
            with self.subTest(overrides=overrides):
                with self.assertRaises(InvalidInput):
                    self.approve(key=f"bad-{idx}", **overrides)
        with self.assertRaises(InvalidInput):
            self.approve(actor="bad/actor", key="bad-actor")
        for key in ("", "bad/key", "a" * 129, 5):
            with self.subTest(key=repr(key)):
                with self.assertRaises(InvalidInput):
                    self.approve(key=key)
        with self.assertRaises(InvalidInput):
            self.r.approve_collection(
                "PROP-abc123", **_approval_kwargs(), idempotency_key=None,
            )
        with self.assertRaises(InvalidInput):
            self.approve("bad-id")
        with self.assertRaises(NotFound):
            self.approve("PROP-missing", key="missing-approval")

        self.assertEqual("pending", self.r.get_collection_proposal("PROP-abc123")["status"])
        self.assertEqual(generation, self.r.status()["generation"])
        self.assertEqual(0, self.r.db.execute("SELECT COUNT(*) FROM collection_approvals").fetchone()[0])
        self.assertEqual(0, self.r.db.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
        self.assertEqual(0, self.r.db.execute("SELECT COUNT(*) FROM source_grants").fetchone()[0])
        self.assertEqual(0, self.event_count("collection.approve"))
        self.assertEqual(1, self.event_count())
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_approve_source_lifecycle_conflicts_and_regrant_after_revoke(self):
        self.create_proposal()
        first = self.approve(actor="alice", key="a1")
        source_id = first["source_id"]

        for lifecycle in ("revoked", "archived"):
            self.r.db.execute(
                "UPDATE sources SET lifecycle=? WHERE source_id=?", (lifecycle, source_id)
            )
            with self.assertRaises(Conflict):
                self.approve(actor="alice", key=f"conflict-{lifecycle}")
            with self.assertRaises(Conflict):
                self.r.ingest_text(source_id, "v1", "Body", actor="alice", idempotency_key=f"ing-{lifecycle}")
            self.r.db.execute("UPDATE sources SET lifecycle='active' WHERE source_id=?", (source_id,))

        self.r.revoke(source_id, "alice", idempotency_key="revoke-grant")
        with self.assertRaises(Unauthorized):
            self.r.ingest_text(source_id, "v1", "Body", actor="alice", idempotency_key="ing-revoked")
        second = self.approve(actor="alice", key="a2")
        self.assertEqual(2, second["approval_revision"])
        grant = self.r.db.execute(
            "SELECT granted,grant_revision FROM source_grants "
            "WHERE source_id=? AND principal='alice'", (source_id,)
        ).fetchone()
        self.assertEqual((1, 3), (grant["granted"], grant["grant_revision"]))
        self.assertEqual(3, self.r.db.execute(
            "SELECT auth_revision FROM sources WHERE source_id=?", (source_id,)
        ).fetchone()[0])
        self.r.ingest_text(source_id, "v1", "Body", actor="alice", idempotency_key="ing-ok")
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_approve_reuses_preexisting_active_source(self):
        self.create_proposal()
        self.r.register("prop-abc123", "Existing Source", idempotency_key="reg-existing")
        approved = self.approve(actor="alice", key="a1")
        self.assertEqual("prop-abc123", approved["source_id"])
        source = self.r.db.execute(
            "SELECT title,lifecycle FROM sources WHERE source_id='prop-abc123'"
        ).fetchone()
        self.assertEqual(("Existing Source", "active"), (source["title"], source["lifecycle"]))
        grant = self.r.db.execute(
            "SELECT granted FROM source_grants WHERE source_id='prop-abc123' AND principal='alice'"
        ).fetchone()
        self.assertEqual(1, grant["granted"])

    def test_approve_then_ingest_text_chain(self):
        self.create_proposal()
        approved = self.approve(
            actor="alice", key="a1", raw_retention="allowed",
        )
        source_id = approved["source_id"]
        ingested = self.r.ingest_text(
            source_id, "v1", "First para.\n\nSecond para.", raw_retention="allowed",
            actor="alice", idempotency_key="ing-allowed",
        )
        self.assertEqual(1, ingested["version_order"])
        self.assertEqual(2, len(ingested["anchors"]))
        self.assertEqual(["p0001", "p0002"], [a["anchor"] for a in self.r.list_anchors(source_id, "v1")])
        paragraphs = self.r.get_paragraphs(source_id, "v1", actor="alice")
        self.assertEqual(["First para.", "Second para."], [p["text"] for p in paragraphs])
        with self.assertRaises(Unauthorized):
            self.r.ingest_text(source_id, "v2", "Denied", actor="mallory", idempotency_key="ing-mallory")

        second = self.approve(actor="alice", key="a2", raw_retention="denied")
        self.assertEqual(2, second["approval_revision"])
        denied = self.r.ingest_text(
            source_id, "v2", "Hidden body.\n\nHidden end.", raw_retention="denied",
            actor="alice", idempotency_key="ing-denied",
        )
        self.assertEqual(2, denied["version_order"])
        self.assertEqual(2, len(self.r.list_anchors(source_id, "v2")))
        self.assertIsNone(self.r.db.execute(
            "SELECT normalized_text FROM source_contents WHERE source_id=? AND version_id='v2'",
            (source_id,),
        ).fetchone()[0])
        with self.assertRaises(NotFound):
            self.r.get_paragraphs(source_id, "v2", actor="alice")
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

        # Revoking the grant blocks ingest until re-approval re-grants it.
        self.r.revoke(source_id, "alice", idempotency_key="revoke-chain")
        with self.assertRaises(Unauthorized):
            self.r.ingest_text(source_id, "v3", "Blocked", actor="alice", idempotency_key="ing-blocked")
        third = self.approve(actor="alice", key="a3", raw_retention="denied")
        self.assertEqual(3, third["approval_revision"])
        self.r.ingest_text(source_id, "v3", "Allowed again.", actor="alice", idempotency_key="ing-v3")
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())


class ReapprovalTests(_RepoTestCase):
    def setUp(self):
        super().setUp()
        self.create_proposal()
        self.approve(actor="alice", key="approve-initial")

    def test_mark_reapproval_updates_state_without_changing_proposal(self):
        generation = self.r.status()["generation"]
        marked = self.r.mark_collection_reapproval(
            "PROP-abc123", "origin content changed", idempotency_key="mr-1"
        )
        self.assertEqual("reapproval_required", marked["state"])
        self.assertEqual("origin content changed", marked["failure_reason"])
        self.assertEqual("approved", marked["proposal_status"])
        self.assertEqual(1, marked["approval_revision"])
        self.assertEqual("approved", self.r.get_collection_proposal("PROP-abc123")["status"])
        self.assertEqual(generation + 1, self.r.status()["generation"])
        self.assertEqual(1, self.event_count("collection.reapproval"))

        # Same key replays without a new event or generation bump.
        replay = self.r.mark_collection_reapproval(
            "PROP-abc123", "origin content changed", idempotency_key="mr-1"
        )
        self.assertEqual(marked, replay)
        self.assertEqual(generation + 1, self.r.status()["generation"])
        self.assertEqual(1, self.event_count("collection.reapproval"))

        # Repeated call with a new key is allowed and replaces the reason.
        again = self.r.mark_collection_reapproval(
            "PROP-abc123", "second check failed", idempotency_key="mr-2"
        )
        self.assertEqual("reapproval_required", again["state"])
        self.assertEqual("second check failed", again["failure_reason"])
        self.assertEqual(1, again["approval_revision"])
        self.assertEqual("approved", again["proposal_status"])

        # Re-approving clears the failure reason and increments the revision.
        reapproved = self.approve(actor="alice", key="approve-again")
        self.assertEqual(2, reapproved["approval_revision"])
        self.assertEqual("approved", reapproved["state"])
        self.assertIsNone(reapproved["failure_reason"])
        self.assertEqual("approved", self.r.get_collection_proposal("PROP-abc123")["status"])
        # Revoked approval state conflicts with reapproval marking.
        self.r.db.execute(
            "UPDATE collection_approvals SET state='revoked',failure_reason=NULL "
            "WHERE proposal_id='PROP-abc123'"
        )
        with self.assertRaises(Conflict):
            self.r.mark_collection_reapproval(
                "PROP-abc123", "anything", idempotency_key="mr-revoked"
            )
        self.r.db.execute(
            "UPDATE collection_approvals SET state='approved' WHERE proposal_id='PROP-abc123'"
        )
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_mark_reapproval_missing_and_invalid_reasons(self):
        with self.assertRaises(NotFound):
            self.r.mark_collection_reapproval("PROP-missing", "reason", idempotency_key="mr-missing")
        for idx, reason in enumerate([
            "", "   ", "x" * 257, "a\x00b", "/home/user/file", "C:\\Users\\x\\file",
            "//server/share/file", "file:///etc/passwd", "line\nbreak", None, 5,
        ]):
            with self.subTest(reason=repr(reason)[:40]):
                with self.assertRaises(InvalidInput):
                    self.r.mark_collection_reapproval(
                        "PROP-abc123", reason, idempotency_key=f"mr-bad-{idx}"
                    )
        for key in (None, "", "bad/key", "a" * 129, 5):
            with self.subTest(key=repr(key)):
                with self.assertRaises(InvalidInput):
                    self.r.mark_collection_reapproval("PROP-abc123", "ok", idempotency_key=key)
        with self.assertRaises(InvalidInput):
            self.r.mark_collection_reapproval(
                "PROP-abc123", "ok", actor="bad/actor", idempotency_key="mr-actor"
            )
        with self.assertRaises(InvalidInput):
            self.r.mark_collection_reapproval("bad-id", "ok", idempotency_key="mr-id")
        current = self.r.get_collection_approval("PROP-abc123")
        self.assertEqual("approved", current["state"])
        self.assertIsNone(current["failure_reason"])
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())


class CollectionRunTests(_RepoTestCase):
    def test_save_get_list_run_and_digests(self):
        report = _run_report()
        saved = self.r.save_collection_run("RUN-1", report, idempotency_key="r1")
        self.assertFalse(saved["existing"])
        self.assertEqual("RUN-1", saved["run_id"])
        self.assertEqual("collect", saved["command"])
        self.assertEqual("PROP-abc123", saved["proposal_id"])
        self.assertEqual("direct_origin_fetch", saved["collection_path"])
        self.assertEqual("tavily", saved["provider"])
        self.assertEqual("local", saved["execution_mode"])
        self.assertEqual("1.2.3", saved["upstream_version"])
        self.assertEqual("completed", saved["status"])
        self.assertEqual(200, saved["target_status"])
        self.assertIsNone(saved["failure_reason"])
        self.assertEqual(["slow_origin"], saved["warnings"])
        self.assertEqual(report, saved["report"])
        self.assertEqual(_sha(_canonical(report)), saved["report_sha256"])
        self.assertIsInstance(saved["created_at_ms"], int)
        self.assertEqual(1, self.event_count("collection.run.save"))
        generation = self.r.status()["generation"]

        stored = self.r.db.execute(
            "SELECT report_json,report_sha256,warnings_json FROM collection_runs WHERE run_id='RUN-1'"
        ).fetchone()
        self.assertEqual(_canonical(report), stored["report_json"])
        self.assertEqual(_sha(stored["report_json"]), stored["report_sha256"])
        self.assertEqual(_canonical(["slow_origin"]), stored["warnings_json"])

        got = self.r.get_collection_run("RUN-1")
        self.assertEqual(report, got["report"])
        self.assertEqual(saved["report_sha256"], got["report_sha256"])
        self.assertEqual(["slow_origin"], got["warnings"])
        self.assertNotIn("existing", got)

        # Idempotent replay: same key returns cached result with no side effects.
        same_key = self.r.save_collection_run("RUN-1", report, idempotency_key="r1")
        self.assertEqual(saved, same_key)
        self.assertEqual(generation, self.r.status()["generation"])
        self.assertEqual(1, self.event_count("collection.run.save"))
        # New key with identical report reports existing.
        new_key = self.r.save_collection_run("RUN-1", report, idempotency_key="r1b")
        self.assertTrue(new_key["existing"])
        self.assertEqual(saved["report_sha256"], new_key["report_sha256"])
        # The fresh key is audited as its own command.
        self.assertEqual(2, self.event_count("collection.run.save"))
        self.assertEqual(generation + 1, self.r.status()["generation"])
        self.assertEqual(1, len(self.r.list_collection_runs()))

        # Differing report for an existing run conflicts without side effects.
        changed = _run_report(status="failed")
        for key in ("r1", "r1c"):
            with self.subTest(key=key):
                with self.assertRaises(Conflict):
                    self.r.save_collection_run("RUN-1", changed, idempotency_key=key)
        self.assertEqual(generation + 1, self.r.status()["generation"])
        self.assertEqual(2, self.event_count("collection.run.save"))
        self.assertEqual(report, self.r.get_collection_run("RUN-1")["report"])
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_list_collection_runs_filtering_and_order(self):
        self.r.save_collection_run("RUN-b", _run_report(status="ok"), idempotency_key="rb")
        time.sleep(0.002)
        self.r.save_collection_run(
            "RUN-other", _run_report(command="discover", proposal_id="PROP-other", status="ok"),
            idempotency_key="ro",
        )
        time.sleep(0.002)
        self.r.save_collection_run("RUN-a", _run_report(status="completed"), idempotency_key="ra")

        all_runs = self.r.list_collection_runs()
        self.assertEqual(["RUN-b", "RUN-other", "RUN-a"], [x["run_id"] for x in all_runs])
        ordered = sorted(all_runs, key=lambda x: (x["created_at_ms"], x["run_id"]))
        self.assertEqual(["RUN-b", "RUN-other", "RUN-a"], [x["run_id"] for x in ordered])
        filtered = self.r.list_collection_runs(proposal_id="PROP-abc123")
        self.assertEqual(["RUN-b", "RUN-a"], [x["run_id"] for x in filtered])
        self.assertEqual([], self.r.list_collection_runs(proposal_id="PROP-none"))
        self.assertEqual(["RUN-b", "RUN-other", "RUN-a"],
                         [x["run_id"] for x in self.r.list_collection_runs(proposal_id=None)])
        with self.assertRaises(InvalidInput):
            self.r.list_collection_runs(proposal_id="bad-id")
        with self.assertRaises(InvalidInput):
            self.r.get_collection_run("bad/run")

    def test_save_run_accepts_urls_and_boundary_values(self):
        report = {
            "command": "discover",
            "status": "completed",
            "notes": "See https://example.org/path?q=1 and http://example.net/x#y",
            "docs": "docs/report.json",
            "relative": "a/b/c.json",
            "url": "HTTP://EXAMPLE.ORG:8443/a/b",
            "anchors": ["p0001"],
            "warnings": [],
            "target_status": 2 ** 63 - 1,
            "proposal_id": None,
            "collection_path": None,
            "provider": None,
            "execution_mode": None,
            "upstream_version": None,
            "failure_reason": None,
        }
        saved = self.r.save_collection_run("RUN-urls", report, idempotency_key="urls")
        self.assertEqual(report, saved["report"])
        self.assertEqual([], saved["warnings"])
        self.assertEqual(2 ** 63 - 1, saved["target_status"])
        self.assertIsNone(saved["provider"])
        self.assertEqual(report, self.r.get_collection_run("RUN-urls")["report"])
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_save_run_invalid_inputs(self):
        bad_reports = [
            None, [], "report", 5,
            {},
            {"status": "ok"},
            {"command": "bad", "status": "ok"},
            {"command": 5, "status": "ok"},
            {"command": "collect"},
            {"command": "collect", "status": ""},
            {"command": "collect", "status": "1bad"},
            {"command": "collect", "status": "bad status"},
            {"command": "collect", "status": "a" * 49},
            {"command": "collect", "status": True},
            {"command": "collect", "status": "ok", "note": "C:\\Users\\hp\\secret.txt"},
            {"command": "collect", "status": "ok", "note": "D:/data/secret.txt"},
            {"command": "collect", "status": "ok", "note": "/home/hp/secret.txt"},
            {"command": "collect", "status": "ok", "note": "//server/share/secret"},
            {"command": "collect", "status": "ok", "note": "\\\\server\\share\\secret"},
            {"command": "collect", "status": "ok", "note": "file:///etc/passwd"},
            {"command": "collect", "status": "ok", "nested": [{"p": "x /tmp/a/b y"}]},
            {"/home/hp/secret": 1, "command": "collect", "status": "ok"},
            {"command": "collect", "status": "ok", "note": "see https://x.org/a and /home/hp"},
            {"command": "collect", "status": "ok", "body": "x" * 1_000_001},
            {"command": "collect", "status": "ok", "a": "x" * 600_000, "b": "y" * 600_000},
            {"command": "collect", "status": "ok", "warnings": "x"},
            {"command": "collect", "status": "ok", "warnings": [1]},
            {"command": "collect", "status": "ok", "warnings": [""]},
            {"command": "collect", "status": "ok", "warnings": [f"w{i}" for i in range(201)]},
            {"command": "collect", "status": "ok", "warnings": ["w" * 4001]},
            {"command": "collect", "status": "ok", "warnings": ["/home/hp/x"]},
            {"command": "collect", "status": "ok", "target_status": "200"},
            {"command": "collect", "status": "ok", "target_status": True},
            {"command": "collect", "status": "ok", "target_status": 200.5},
            {"command": "collect", "status": "ok", "target_status": 10 ** 30},
            {"command": "collect", "status": "ok", "target_status": -(10 ** 30)},
            {"command": "collect", "status": "ok", "proposal_id": "bad-id"},
            {"command": "collect", "status": "ok", "proposal_id": ""},
            {"command": "collect", "status": "ok", "collection_path": "web"},
            {"command": "collect", "status": "ok", "provider": "bad provider"},
            {"command": "collect", "status": "ok", "execution_mode": ""},
            {"command": "collect", "status": "ok", "execution_mode": "a\x00b"},
            {"command": "collect", "status": "ok", "execution_mode": "x" * 129},
            {"command": "collect", "status": "ok", "upstream_version": ""},
            {"command": "collect", "status": "ok", "upstream_version": "x" * 257},
            {"command": "collect", "status": "ok", "failure_reason": ""},
            {"command": "collect", "status": "ok", "failure_reason": "x" * 257},
            {"command": "collect", "status": "ok", "failure_reason": "/home/hp/x"},
            {"command": "collect", "status": "ok", "failure_reason": "line\nbreak"},
            {"command": "collect", "status": "ok", "bad": float("nan")},
            {"command": "collect", "status": "ok", "bad": float("inf")},
            {"command": "collect", "status": "ok", "bad": object()},
        ]
        for idx, report in enumerate(bad_reports):
            with self.subTest(idx=idx, report=repr(report)[:60]):
                with self.assertRaises(InvalidInput):
                    self.r.save_collection_run(f"RUN-bad-{idx}", report, idempotency_key=f"bad-{idx}")
        for idx, run_id in enumerate(["", "bad/run", "a" * 129, None, 5]):
            with self.subTest(run_id=repr(run_id)):
                with self.assertRaises(InvalidInput):
                    self.r.save_collection_run(run_id, _run_report(), idempotency_key=f"bad-id-{idx}")
        for key in (None, "", "bad/key", "a" * 129, 5):
            with self.subTest(key=repr(key)):
                with self.assertRaises(InvalidInput):
                    self.r.save_collection_run("RUN-key", _run_report(), idempotency_key=key)
        with self.assertRaises(InvalidInput):
            self.r.save_collection_run(
                "RUN-actor", _run_report(), actor="bad/actor", idempotency_key="bad-actor"
            )
        self.assertEqual([], self.r.list_collection_runs())
        self.assertEqual(0, self.event_count())
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_tampered_run_report_or_digest_fails_closed(self):
        report = _run_report()
        self.r.save_collection_run("RUN-1", report, idempotency_key="r1")
        original = self.r.db.execute(
            "SELECT report_json,warnings_json,report_sha256,target_status,provider "
            "FROM collection_runs WHERE run_id='RUN-1'"
        ).fetchone()
        original_sha = original["report_sha256"]

        tamper_statements = [
            ("report content only", "UPDATE collection_runs SET report_json=? WHERE run_id='RUN-1'",
             (_canonical(dict(report, counts={"items": 99})),)),
            ("report_json + matching digest, unsafe content",
             "UPDATE collection_runs SET report_json=?,report_sha256=? WHERE run_id='RUN-1'",
             (_canonical(dict(report, note="/home/hp/secret")),
              _sha(_canonical(dict(report, note="/home/hp/secret"))))),
            ("report_json + matching digest, command mismatch",
             "UPDATE collection_runs SET report_json=?,report_sha256=? WHERE run_id='RUN-1'",
             (_canonical(dict(report, command="discover")),
              _sha(_canonical(dict(report, command="discover"))))),
            ("report_json non-canonical", "UPDATE collection_runs SET report_json=? WHERE run_id='RUN-1'",
             (json.dumps(report, sort_keys=True),)),
            ("report_sha256", "UPDATE collection_runs SET report_sha256=? WHERE run_id='RUN-1'",
             ("sha256:" + "0" * 64,)),
            ("warnings_json host path", "UPDATE collection_runs SET warnings_json=? WHERE run_id='RUN-1'",
             (_canonical(["/home/hp/x"]),)),
            ("warnings_json empty item", "UPDATE collection_runs SET warnings_json=? WHERE run_id='RUN-1'",
             (_canonical([""]),)),
            ("warnings_json non-list", "UPDATE collection_runs SET warnings_json=? WHERE run_id='RUN-1'",
             (_canonical("slow"),)),
            ("warnings_json mismatch with report",
             "UPDATE collection_runs SET warnings_json=? WHERE run_id='RUN-1'",
             (_canonical(["other"]),)),
            ("target_status text", "UPDATE collection_runs SET target_status=? WHERE run_id='RUN-1'",
             ("not-an-int",)),
            ("provider scalar", "UPDATE collection_runs SET provider=? WHERE run_id='RUN-1'",
             ("firecrawl",)),
            ("failure_reason scalar", "UPDATE collection_runs SET failure_reason=? WHERE run_id='RUN-1'",
             ("changed",)),
            ("created_at_ms", "UPDATE collection_runs SET created_at_ms=? WHERE run_id='RUN-1'",
             ("not-an-int",)),
        ]
        for label, sql, params in tamper_statements:
            with self.subTest(label=label):
                self.r.db.execute("SAVEPOINT tamper")
                try:
                    self.r.db.execute(sql, params)
                    with self.assertRaises(InvariantViolation):
                        self.r.get_collection_run("RUN-1")
                    with self.assertRaises(InvariantViolation):
                        self.r.list_collection_runs()
                finally:
                    self.r.db.execute("ROLLBACK TO SAVEPOINT tamper")
                    self.r.db.execute("RELEASE SAVEPOINT tamper")

        # Committed tamper is visible to doctor (and is not repaired by it)
        # and to a read-only opener.
        self.r.db.execute("UPDATE collection_runs SET report_json=? WHERE run_id='RUN-1'",
                          (_canonical(dict(report, warnings=["changed"])),))
        with self.assertRaises(InvariantViolation):
            self.r.get_collection_run("RUN-1")
        doctor = self.r.doctor()
        self.assertFalse(doctor["ok"])
        self.assertIn("collection_run", doctor["issues"])
        ro = self.open_repo(initialize=False)
        with self.assertRaises(InvariantViolation):
            ro.get_collection_run("RUN-1")

        # Restoring the exact original columns makes the run readable again.
        self.r.db.execute(
            "UPDATE collection_runs SET report_json=?,warnings_json=?,report_sha256=?,"
            "target_status=?,provider=? WHERE run_id='RUN-1'",
            (original["report_json"], original["warnings_json"], original_sha,
             original["target_status"], original["provider"]),
        )
        self.assertEqual(report, self.r.get_collection_run("RUN-1")["report"])
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_tampered_proposal_and_approval_fail_closed(self):
        self.create_proposal()
        self.approve(actor="alice", key="a1")

        # Invalid provider value passes the loose table CHECK but fails read
        # validation and doctor reporting.
        self.r.db.execute(
            "UPDATE collection_proposals SET provider='bad provider' WHERE proposal_id='PROP-abc123'"
        )
        with self.assertRaises(InvariantViolation):
            self.r.get_collection_proposal("PROP-abc123")
        with self.assertRaises(InvariantViolation):
            self.r.list_collection_proposals()
        doctor = self.r.doctor()
        self.assertFalse(doctor["ok"])
        self.assertIn("collection_proposal", doctor["issues"])
        self.r.db.execute(
            "UPDATE collection_proposals SET provider='tavily' WHERE proposal_id='PROP-abc123'"
        )
        self.assertEqual("tavily", self.r.get_collection_proposal("PROP-abc123")["provider"])

        # Approved state with a failure_reason is inconsistent.
        self.r.db.execute(
            "UPDATE collection_approvals SET failure_reason='unexpected' WHERE proposal_id='PROP-abc123'"
        )
        with self.assertRaises(InvariantViolation):
            self.r.get_collection_approval("PROP-abc123")
        self.assertIn("collection_approval", self.r.doctor()["issues"])
        self.r.db.execute(
            "UPDATE collection_approvals SET failure_reason=NULL WHERE proposal_id='PROP-abc123'"
        )
        self.assertEqual("approved", self.r.get_collection_approval("PROP-abc123")["state"])

        # Reviewer text carrying a host path is rejected on read as well.
        self.r.db.execute(
            "UPDATE collection_approvals SET reviewer='/home/hp/reviewer' WHERE proposal_id='PROP-abc123'"
        )
        with self.assertRaises(InvariantViolation):
            self.r.get_collection_approval("PROP-abc123")
        self.assertIn("collection_approval", self.r.doctor()["issues"])
        self.r.db.execute(
            "UPDATE collection_approvals SET reviewer='reviewer-1' WHERE proposal_id='PROP-abc123'"
        )
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())


class ProviderUsageTests(_RepoTestCase):
    def test_usage_accumulates_and_is_idempotent(self):
        self.assertEqual(0, self.r.get_provider_usage("tavily", "2026-12"))
        generation = self.r.status()["generation"]
        first = self.r.add_provider_usage("tavily", "2026-12", 5, idempotency_key="u1")
        self.assertEqual({"provider": "tavily", "period": "2026-12", "credits": 5}, first)
        self.assertEqual(5, self.r.get_provider_usage("tavily", "2026-12"))
        self.assertEqual(generation + 1, self.r.status()["generation"])
        self.assertEqual(1, self.event_count("provider_usage.add"))
        stored = self.r.db.execute(
            "SELECT credits,updated_at_ms FROM provider_usage WHERE provider='tavily' AND period='2026-12'"
        ).fetchone()
        self.assertEqual(5, stored["credits"])
        self.assertIsInstance(stored["updated_at_ms"], int)

        # Same idempotency key does not accumulate again.
        replay = self.r.add_provider_usage("tavily", "2026-12", 5, idempotency_key="u1")
        self.assertEqual(5, replay["credits"])
        self.assertEqual(5, self.r.get_provider_usage("tavily", "2026-12"))
        self.assertEqual(generation + 1, self.r.status()["generation"])
        self.assertEqual(1, self.event_count("provider_usage.add"))

        # Different key adds again.
        second = self.r.add_provider_usage("tavily", "2026-12", 7, idempotency_key="u2")
        self.assertEqual(12, second["credits"])
        self.assertEqual(12, self.r.get_provider_usage("tavily", "2026-12"))
        self.assertEqual(12, self.r.add_provider_usage("tavily", "2026-12", 0, idempotency_key="u3")["credits"])
        self.assertEqual(12, self.r.get_provider_usage("tavily", "2026-12"))

        # Independent provider/period buckets.
        self.assertEqual(3, self.r.add_provider_usage("firecrawl", "2026-12", 3, idempotency_key="u4")["credits"])
        self.assertEqual(2, self.r.add_provider_usage("tavily", "2027-01", 2, idempotency_key="u5")["credits"])
        self.assertEqual(0, self.r.get_provider_usage("tavily", "2026-11"))
        self.assertEqual(12, self.r.get_provider_usage("tavily", "2026-12"))
        # Reusing an idempotency key with a different amount conflicts.
        with self.assertRaises(Conflict):
            self.r.add_provider_usage("tavily", "2026-12", 6, idempotency_key="u1")
        with self.assertRaises(Conflict):
            self.r.add_provider_usage("tavily", "2026-12", 5, idempotency_key="u2")
        self.assertEqual(12, self.r.get_provider_usage("tavily", "2026-12"))

        ro = self.open_repo(initialize=False)
        self.assertEqual(12, ro.get_provider_usage("tavily", "2026-12"))
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_usage_rejects_invalid_inputs_and_overflow(self):
        bad_cases = [
            ("", "2026-12", 1), ("bad provider", "2026-12", 1), ("-bad", "2026-12", 1),
            ("x" * 65, "2026-12", 1), (None, "2026-12", 1), (5, "2026-12", 1),
            ("tavily", "2026-13", 1), ("tavily", "2026-00", 1), ("tavily", "2026-1", 1),
            ("tavily", "2026-12-01", 1), ("tavily", "26-12", 1), ("tavily", "abcd-ef", 1),
            ("tavily", "", 1), ("tavily", None, 1), ("tavily", 202612, 1),
            ("tavily", "2026-12", -1), ("tavily", "2026-12", True),
            ("tavily", "2026-12", False), ("tavily", "2026-12", 1.5),
            ("tavily", "2026-12", "5"), ("tavily", "2026-12", None),
            ("tavily", "2026-12", 9_223_372_036_854_775_808),
            ("tavily", "2026-12", 10 ** 30),
        ]
        for idx, (provider, period, credits) in enumerate(bad_cases):
            with self.subTest(provider=provider, period=period, credits=repr(credits)[:30]):
                with self.assertRaises(InvalidInput):
                    self.r.add_provider_usage(
                        provider, period, credits, idempotency_key=f"bad-{idx}"
                    )
        for key in (None, "", "bad/key", "a" * 129, 5):
            with self.subTest(key=repr(key)):
                with self.assertRaises(InvalidInput):
                    self.r.add_provider_usage("tavily", "2026-12", 1, idempotency_key=key)
        with self.assertRaises(InvalidInput):
            self.r.add_provider_usage("tavily", "2026-12", 1, actor="bad/actor", idempotency_key="actor")
        for provider, period in [
            ("", "2026-12"), ("bad provider", "2026-12"), ("tavily", "2026-13"),
            ("tavily", "2026-1"), ("tavily", None),
        ]:
            with self.assertRaises(InvalidInput):
                self.r.get_provider_usage(provider, period)
        self.assertEqual(0, self.event_count())
        self.assertEqual([], self.r.db.execute("SELECT * FROM provider_usage").fetchall())

        # Accumulation overflow is rejected without changing the stored total.
        limit = 9_223_372_036_854_775_807
        self.r.add_provider_usage("tavily", "2026-12", limit, idempotency_key="max")
        with self.assertRaises(InvalidInput):
            self.r.add_provider_usage("tavily", "2026-12", 1, idempotency_key="overflow")
        self.assertEqual(limit, self.r.get_provider_usage("tavily", "2026-12"))
        self.assertEqual(1, self.event_count("provider_usage.add"))
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())


class TransactionAtomicityTests(_RepoTestCase):
    def test_transaction_rollback_discards_approval_and_side_effects(self):
        self.create_proposal()
        generation = self.r.status()["generation"]
        events = self.event_count()
        with self.assertRaises(RuntimeError):
            with self.r.transaction():
                self.approve(actor="alice", key="tx-approve")
                raise RuntimeError("abort")

        self.assertEqual("pending", self.r.get_collection_proposal("PROP-abc123")["status"])
        self.assertEqual(generation, self.r.status()["generation"])
        self.assertEqual(events, self.event_count())
        self.assertEqual(0, self.r.db.execute("SELECT COUNT(*) FROM collection_approvals").fetchone()[0])
        self.assertEqual(0, self.r.db.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
        self.assertEqual(0, self.r.db.execute("SELECT COUNT(*) FROM source_grants").fetchone()[0])
        self.assertEqual(0, self.r.db.execute(
            "SELECT COUNT(*) FROM command_dedup WHERE idempotency_key='tx-approve'"
        ).fetchone()[0])
        with self.assertRaises(NotFound):
            self.r.get_collection_approval("PROP-abc123")
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

        # The same idempotency key works after the rolled-back transaction.
        approved = self.approve(actor="alice", key="tx-approve")
        self.assertEqual(1, approved["approval_revision"])
        self.assertEqual("approved", approved["proposal_status"])

    def test_transaction_rollback_discards_multiple_collection_writes(self):
        generation = self.r.status()["generation"]
        with self.assertRaises(RuntimeError):
            with self.r.transaction():
                self.create_proposal()
                self.approve(actor="alice", key="tx-approve")
                self.r.add_provider_usage("tavily", "2026-12", 5, idempotency_key="tx-usage")
                self.r.save_collection_run("RUN-tx", _run_report(), idempotency_key="tx-run")
                raise RuntimeError("abort")

        self.assertEqual(generation, self.r.status()["generation"])
        self.assertEqual(0, self.event_count())
        self.assertEqual([], self.r.list_collection_proposals())
        self.assertEqual([], self.r.list_collection_runs())
        self.assertEqual(0, self.r.get_provider_usage("tavily", "2026-12"))
        self.assertEqual(0, self.r.db.execute("SELECT COUNT(*) FROM collection_approvals").fetchone()[0])
        self.assertEqual(0, self.r.db.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
        self.assertEqual(0, self.r.db.execute("SELECT COUNT(*) FROM command_dedup").fetchone()[0])
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

        # Retrying all operations outside the aborted batch succeeds cleanly.
        self.create_proposal()
        self.assertEqual(1, self.approve(actor="alice", key="tx-approve")["approval_revision"])
        self.assertEqual(5, self.r.add_provider_usage(
            "tavily", "2026-12", 5, idempotency_key="tx-usage"
        )["credits"])
        self.r.save_collection_run("RUN-tx", _run_report(), idempotency_key="tx-run")
        self.assertEqual(generation + 4, self.r.status()["generation"])
        self.assertEqual(4, self.event_count())
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_failed_save_run_conflict_leaves_no_partial_state(self):
        self.create_proposal()
        self.approve(actor="alice", key="a1")
        self.r.save_collection_run("RUN-1", _run_report(), idempotency_key="r1")
        generation = self.r.status()["generation"]
        events = self.event_count()
        with self.assertRaises(Conflict):
            self.r.save_collection_run("RUN-1", _run_report(status="failed"), idempotency_key="r2")
        self.assertEqual(generation, self.r.status()["generation"])
        self.assertEqual(events, self.event_count())
        self.assertEqual("completed", self.r.get_collection_run("RUN-1")["status"])
        self.assertIsNone(self.r.db.execute(
            "SELECT 1 FROM command_dedup WHERE idempotency_key='r2'"
        ).fetchone())
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    def test_approve_internal_failure_rolls_back_source_grant_and_approval(self):
        self.create_proposal()
        generation = self.r.status()["generation"]
        events = self.event_count()
        with mock.patch.object(
            self.r, "_collection_approval_dict", side_effect=InvariantViolation()
        ):
            with self.assertRaises(InvariantViolation):
                self.approve(actor="alice", key="approve-fail")
        self.assertEqual("pending", self.r.get_collection_proposal("PROP-abc123")["status"])
        self.assertEqual(generation, self.r.status()["generation"])
        self.assertEqual(events, self.event_count())
        self.assertEqual(0, self.r.db.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
        self.assertEqual(0, self.r.db.execute("SELECT COUNT(*) FROM source_grants").fetchone()[0])
        self.assertEqual(0, self.r.db.execute("SELECT COUNT(*) FROM collection_approvals").fetchone()[0])
        self.assertIsNone(self.r.db.execute(
            "SELECT 1 FROM command_dedup WHERE idempotency_key='approve-fail'"
        ).fetchone())
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())


if __name__ == "__main__":
    unittest.main()
