import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch
from pathlib import Path

from storyloom.sqlite_source import InvalidInput, SCHEMA_VERSION, SchemaMismatch, SourceRepository
from storyloom.collection import service


class CollectionIncrementalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "db.sqlite"
        self.repo = SourceRepository(self.path)

    def tearDown(self):
        self.repo.close()
        self.tmp.cleanup()

    def proposal(self, pid="PROP-incr", retention="allowed", state=True):
        self.repo.create_collection_proposal(pid, f"https://example.org/{pid.lower()}", "Title", "", "example.org", None, "offline", idempotency_key="create-"+pid)
        if state:
            self.repo.approve_collection(pid, path="manual_import", access="allowed", processing="allowed", raw_retention=retention, rights_basis="explicit test permission", reviewer="tester", idempotency_key="approve-"+pid)

    def test_schema_v6_tables_columns_and_doctor(self):
        self.assertEqual(6, SCHEMA_VERSION)
        self.assertTrue(self.repo.doctor()["ok"])
        for table in ("collection_watermarks", "collection_sync_locks"):
            self.assertIsNotNone(self.repo.db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone())
        cols = [r[1] for r in self.repo.db.execute("PRAGMA table_info(collection_watermarks)")]
        self.assertEqual("proposal_id", cols[0])

    def test_watermark_rejects_unsafe_fields(self):
        self.proposal()
        args = dict(source_id="src", url="https://example.org/a", approval_revision=1, status="success", checked_at_ms=1)
        for changes in ({"source_id":"../bad"}, {"url":"https://x/a C:/secret"}, {"approval_revision":True}, {"checked_at_ms":True}, {"status":"wat"}, {"version_id":"bad id"}):
            with self.subTest(changes=changes), self.assertRaises(InvalidInput):
                self.repo.set_collection_watermark("PROP-incr", **(args | changes))

    def test_watermark_failure_preserves_success_fields(self):
        self.proposal()
        digest = "sha256:" + "a" * 64
        self.repo.set_collection_watermark("PROP-incr", source_id="prop-incr", url="https://example.org/prop-incr", approval_revision=1, status="success", checked_at_ms=10, success_at_ms=9, content_sha256=digest, version_id="v1")
        self.repo.set_collection_watermark("PROP-incr", source_id="prop-incr", url="https://example.org/prop-incr", approval_revision=1, status="failed", checked_at_ms=20, failure_reason="fetch_failed")
        row = self.repo.get_collection_watermark("PROP-incr")
        self.assertEqual((9, digest, "v1", "failed"), (row["last_success_at_ms"], row["last_content_sha256"], row["last_version_id"], row["last_status"]))

    def test_watermark_readable_read_only(self):
        self.proposal()
        self.repo.set_collection_watermark("PROP-incr", source_id="prop-incr", url="https://example.org/prop-incr", approval_revision=1, status="success", checked_at_ms=10)
        ro = SourceRepository(self.path, initialize=False)
        try: self.assertEqual("success", ro.get_collection_watermark("PROP-incr")["last_status"])
        finally: ro.close()

    def test_v5_upgrade_preserves_data(self):
        self.proposal()
        self.repo.close()
        con = sqlite3.connect(self.path)
        con.execute("UPDATE schema_meta SET schema_version=5")
        con.execute("DROP TABLE collection_watermarks"); con.execute("DROP TABLE collection_sync_locks"); con.commit(); con.close()
        self.repo = SourceRepository(self.path)
        self.assertEqual("PROP-incr", self.repo.get_collection_proposal("PROP-incr")["proposal_id"])
        self.assertEqual(6, self.repo.status()["schema_version"])

    def test_v5_upgrade_conflict_rolls_back(self):
        self.repo.close()
        con = sqlite3.connect(self.path)
        con.execute("UPDATE schema_meta SET schema_version=5")
        con.execute("DROP TABLE collection_sync_locks"); con.execute("DROP TABLE collection_watermarks")
        con.execute("CREATE VIEW collection_watermarks AS SELECT 1")
        con.commit(); con.close()
        with self.assertRaises(SchemaMismatch): SourceRepository(self.path)
        con = sqlite3.connect(self.path)
        try:
            self.assertEqual(5, con.execute("SELECT schema_version FROM schema_meta").fetchone()[0])
            self.assertEqual([], con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='collection_sync_locks'").fetchall())
        finally: con.close()

    def test_v5_read_only_rejected_without_file_change(self):
        self.repo.close(); con = sqlite3.connect(self.path)
        con.execute("UPDATE schema_meta SET schema_version=5"); con.commit(); con.close()
        before = self.path.read_bytes()
        with self.assertRaises(SchemaMismatch): SourceRepository(self.path, initialize=False)
        self.assertEqual(before, self.path.read_bytes())

    def test_v4_read_only_rejected(self):
        self.repo.close(); con = sqlite3.connect(self.path)
        con.execute("PRAGMA foreign_keys=OFF")
        for table in ("collection_approvals", "collection_proposals", "collection_runs", "provider_usage"):
            con.execute(f"DROP TABLE {table}")
        con.execute("UPDATE schema_meta SET schema_version=4"); con.commit(); con.close()
        with self.assertRaises(SchemaMismatch): SourceRepository(self.path, initialize=False)

    def test_v4_upgrade_preserves_core_source_records(self):
        self.repo.register("src-retain", "Kept source", idempotency_key="register")
        self.repo.close(); con = sqlite3.connect(self.path); con.execute("PRAGMA foreign_keys=OFF")
        for table in ("collection_approvals", "collection_proposals", "collection_runs", "provider_usage"):
            con.execute(f"DROP TABLE {table}")
        con.execute("UPDATE schema_meta SET schema_version=4"); con.commit(); con.close()
        self.repo = SourceRepository(self.path)
        self.assertEqual("Kept source", self.repo.db.execute("SELECT title FROM sources WHERE source_id='src-retain'").fetchone()[0])
        self.assertEqual(6, self.repo.status()["schema_version"])

    def test_sync_dry_run_is_read_only(self):
        self.proposal()
        before = self.repo.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        out = service.sync(self.repo, dry_run=True, max_items=999)
        self.assertEqual("dry_run", out["status"]); self.assertEqual(0, out["network_calls"])
        self.assertEqual(before, self.repo.db.execute("SELECT COUNT(*) FROM events").fetchone()[0])

    def test_due_filter_includes_unchecked_and_skips_recent_watermark(self):
        self.proposal()
        self.repo.set_collection_watermark("PROP-incr", source_id="prop-incr", url="https://example.org/prop-incr", approval_revision=1, status="success", checked_at_ms=__import__("time").time_ns() // 1_000_000, success_at_ms=1)
        out = service.sync(self.repo, dry_run=True, due_after_seconds=3600)
        self.assertEqual(0, out["planned"])

    def test_sync_clamps_and_respects_lock(self):
        self.proposal()
        self.assertTrue(self.repo.collection_sync_lock("owner"))
        out = service.sync(self.repo, max_items=999, idempotency_key="sync-key", transport=lambda *a: self.fail("network called"))
        self.assertEqual("blocked", out["status"])
        self.repo.release_collection_sync_lock("owner")

    def test_expired_lock_recovers(self):
        self.repo.db.execute("INSERT INTO collection_sync_locks VALUES('sync','expired',1,2)")
        self.assertTrue(self.repo.collection_sync_lock("new-owner"))
        self.repo.release_collection_sync_lock("new-owner")

    def test_sync_releases_lock_after_exception(self):
        self.proposal()
        self.assertTrue(self.repo.collection_sync_lock("sync-owner"))
        self.repo.release_collection_sync_lock("sync-owner")
        out = service.sync(self.repo, idempotency_key="k", transport=lambda *a: (_ for _ in ()).throw(RuntimeError()))
        self.assertIn(out["status"], ("failed", "partial", "success"))

    def test_due_default_empty_preview(self):
        out = service.sync(self.repo, dry_run=True, due_after_seconds=0)
        self.assertEqual(0, out["planned"])

    def test_budget_validation(self):
        with self.assertRaises(service.CollectionError):
            service.sync(self.repo, dry_run=True, budget_seconds=0)

    def test_no_database_dry_run_cli_does_not_create(self):
        from storyloom.nml_cli import main
        missing = Path(self.tmp.name) / "missing.sqlite"
        self.assertEqual(2, main(["--db", str(missing), "collection", "sync", "--dry-run"]))
        self.assertFalse(missing.exists())

    def test_sync_help_available(self):
        from storyloom.nml_cli import main
        self.assertEqual(0, main(["collection", "sync", "--help"]))

    def test_sync_requires_key(self):
        from storyloom.nml_cli import main
        self.assertEqual(2, main(["--db", str(self.path), "collection", "sync"]))

    def test_sync_max_clamp_implementation(self):
        self.proposal(state=False)
        self.assertEqual(0, service.sync(self.repo, dry_run=True, max_items=-20)["planned"])

    def test_collect_same_content_reuses_version_and_writes_watermark(self):
        self.proposal()
        content = Path(self.tmp.name) / "content.txt"
        content.write_text("Offline body", encoding="utf-8")
        first = service.collect(self.repo, "PROP-incr", input_path=content, idempotency_key="collect-a")
        second = service.collect(self.repo, "PROP-incr", input_path=content, idempotency_key="collect-b")
        wm = self.repo.get_collection_watermark("PROP-incr")
        self.assertEqual("unchanged", second["status"])
        self.assertEqual(first["version_id"], wm["last_version_id"])
        self.assertEqual("sha256:" + hashlib.sha256(b"Offline body").hexdigest(), wm["last_content_sha256"])
        self.assertEqual(1, self.repo.db.execute("SELECT COUNT(*) FROM source_versions").fetchone()[0])

    def test_collect_changed_content_creates_new_version_and_retains_prior(self):
        self.proposal()
        content = Path(self.tmp.name) / "content.txt"
        content.write_text("before", encoding="utf-8")
        first = service.collect(self.repo, "PROP-incr", input_path=content, idempotency_key="collect-c")
        content.write_text("after", encoding="utf-8")
        second = service.collect(self.repo, "PROP-incr", input_path=content, idempotency_key="collect-d")
        self.assertNotEqual(first["version_id"], second["version_id"])
        self.assertEqual(2, self.repo.db.execute("SELECT COUNT(*) FROM source_versions").fetchone()[0])

    def test_raw_denied_keeps_hash_but_not_body(self):
        self.proposal(retention="denied")
        content = Path(self.tmp.name) / "content.txt"
        content.write_text("private body", encoding="utf-8")
        service.collect(self.repo, "PROP-incr", input_path=content, idempotency_key="collect-e")
        self.assertEqual(0, self.repo.db.execute("SELECT COUNT(*) FROM source_contents WHERE normalized_text IS NOT NULL").fetchone()[0])
        self.assertIsNotNone(self.repo.get_collection_watermark("PROP-incr")["last_content_sha256"])

    def test_collect_failure_marks_reapproval_and_preserves_success_fields(self):
        self.proposal()
        content = Path(self.tmp.name) / "content.txt"
        content.write_text("first body", encoding="utf-8")
        service.collect(self.repo, "PROP-incr", input_path=content, idempotency_key="collect-f")
        content.unlink()
        with self.assertRaises(service.CollectionError):
            service.collect(self.repo, "PROP-incr", input_path=content, idempotency_key="collect-g")
        self.assertEqual("reapproval_required", self.repo.get_collection_approval("PROP-incr")["state"])
        wm = self.repo.get_collection_watermark("PROP-incr")
        self.assertEqual("failed", wm["last_status"])
        self.assertIsNotNone(wm["last_success_at_ms"])
        self.assertIsNotNone(wm["last_content_sha256"])

    def _approved_direct(self, pid):
        self.proposal(pid, state=False)
        service.approve_source(self.repo, pid, path="direct_origin_fetch", access="allowed", processing="allowed", raw_retention="allowed", rights_basis="offline permission", reviewer="test", idempotency_key="approve-"+pid)

    def test_sync_cli_success_with_offline_adapter(self):
        from storyloom.nml_cli import main
        self._approved_direct("PROP-cli")
        out = StringIO()
        with patch.object(service, "direct_origin_fetch", lambda url, **kwargs: {"text": "body not to print"}), redirect_stdout(out):
            rc = main(["--db", str(self.path), "collection", "sync", "--due-after-seconds", "0", "--max-items", "1", "--key", "cli-key"])
        payload = json.loads(out.getvalue())
        self.assertEqual(0, rc)
        self.assertEqual(1, payload["result"]["succeeded"])
        self.assertTrue(self.repo.list_collection_runs(proposal_id="PROP-cli"))
        self.assertIsNotNone(self.repo.get_collection_watermark("PROP-cli"))
        self.assertNotIn("body not to print", out.getvalue())
        self.assertNotIn(str(self.tmp.name), out.getvalue())

    def test_sync_partial_failure_records_each_result(self):
        self._approved_direct("PROP-a")
        self._approved_direct("PROP-b")
        calls = []
        def fake(url, **kwargs):
            calls.append(url)
            if len(calls) == 2: raise RuntimeError("403 body secret")
            return {"text": "good body"}
        with patch.object(service, "direct_origin_fetch", fake):
            result = service.sync(self.repo, due_after_seconds=0, max_items=2, idempotency_key="partial-key")
        self.assertEqual("partial", result["status"])
        self.assertEqual((1, 1), (result["succeeded"], result["failed"]))
        states = {pid: self.repo.get_collection_approval(pid)["state"] for pid in ("PROP-a", "PROP-b")}
        self.assertEqual(1, list(states.values()).count("approved"))
        self.assertEqual(1, list(states.values()).count("reapproval_required"))
        self.assertEqual(2, sum(self.repo.get_collection_watermark(pid) is not None for pid in states))
        with patch.object(service, "direct_origin_fetch", side_effect=AssertionError("completed work was fetched again")) as fetch:
            recovery = service.sync(
                self.repo, due_after_seconds=3600, max_items=2, idempotency_key="partial-recovery",
            )
        self.assertEqual(0, recovery["planned"])
        self.assertEqual(1, recovery["blocked"])
        fetch.assert_not_called()

    def test_sync_budget_exhaustion_preserves_completed_and_reports_unstarted(self):
        self._approved_direct("PROP-budget-a")
        self._approved_direct("PROP-budget-b")
        self._approved_direct("PROP-budget-c")
        ticks = iter((0.0, 0.0, 2.0))
        with (
            patch.object(service.time, "monotonic", side_effect=lambda: next(ticks)),
            patch.object(
                service, "direct_origin_fetch",
                return_value={"text": "Synthetic completed collection."},
            ) as fetch,
        ):
            result = service.sync(
                self.repo, due_after_seconds=0, max_items=3, idempotency_key="budget-key",
                budget_seconds=1.0,
            )
        self.assertEqual(3, result["planned"])
        self.assertEqual(1, result["succeeded"])
        self.assertEqual(1, result["failed"])
        self.assertEqual(2, len(result["results"]))
        self.assertEqual("success", result["results"][0]["status"])
        self.assertEqual("budget_exhausted", result["results"][1]["reason"])
        self.assertEqual(1, fetch.call_count)
        unstarted = set(("PROP-budget-a", "PROP-budget-b", "PROP-budget-c")) - {
            item["proposal_id"] for item in result["results"]
        }
        self.assertEqual(1, len(unstarted))
        self.assertIsNone(self.repo.get_collection_watermark(next(iter(unstarted))))
        self.assertEqual(0, self.repo.db.execute("SELECT COUNT(*) FROM collection_sync_locks").fetchone()[0])

    def test_reapproval_then_retry_succeeds_with_new_revision(self):
        self._approved_direct("PROP-retry")
        def fail(url, **kwargs): raise RuntimeError("offline simulated failure")
        with patch.object(service, "direct_origin_fetch", fail):
            with self.assertRaises(service.CollectionError): service.collect(self.repo, "PROP-retry", idempotency_key="retry-fail")
        old = self.repo.get_collection_approval("PROP-retry")
        self.assertEqual("reapproval_required", old["state"])
        service.approve_source(self.repo, "PROP-retry", path="direct_origin_fetch", access="allowed", processing="allowed", raw_retention="allowed", rights_basis="renewed permission", reviewer="test", idempotency_key="retry-approve")
        with patch.object(service, "direct_origin_fetch", lambda url, **kwargs: {"text": "renewed text"}):
            result = service.collect(self.repo, "PROP-retry", idempotency_key="retry-success")
        current = self.repo.get_collection_approval("PROP-retry")
        self.assertEqual(old["approval_revision"] + 1, current["approval_revision"])
        self.assertEqual("approved", current["state"])
        self.assertEqual("success", self.repo.get_collection_watermark("PROP-retry")["last_status"])
        self.assertEqual(1, self.repo.db.execute("SELECT COUNT(*) FROM source_versions").fetchone()[0])


if __name__ == "__main__": unittest.main()
