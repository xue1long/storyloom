import tempfile
import unittest
from pathlib import Path

from storyloom.sqlite_source import SCHEMA_VERSION, SourceRepository
from storyloom.collection import service


class CollectionIncrementalTests(unittest.TestCase):
    def test_schema_v6_and_watermark_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = SourceRepository(Path(tmp) / "db.sqlite")
            self.assertEqual(6, SCHEMA_VERSION)
            self.assertIsNotNone(repo.db.execute("SELECT 1 FROM sqlite_master WHERE name='collection_watermarks'").fetchone())
            repo.create_collection_proposal("PROP-one", "https://example.org/a", "Title", "", "example.org", None, "test", idempotency_key="prop")
            repo.set_collection_watermark("PROP-one", source_id="src", url="https://example.org/a", approval_revision=1, status="success", checked_at_ms=10, success_at_ms=10, content_sha256="sha256:" + "a" * 64, version_id="v1")
            self.assertEqual("v1", repo.get_collection_watermark("PROP-one")["last_version_id"])
            repo.close()

    def test_sync_dry_run_is_network_free_and_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = SourceRepository(Path(tmp) / "db.sqlite")
            result = service.sync(repo, dry_run=True, max_items=99)
            self.assertEqual("dry_run", result["status"])
            self.assertEqual(0, result["network_calls"])
            self.assertEqual(0, result["planned"])
            repo.close()

    def test_v5_upgrade_adds_v6_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db.sqlite"
            repo = SourceRepository(path)
            repo.db.execute("UPDATE schema_meta SET schema_version=5")
            repo.db.execute("DROP TABLE collection_watermarks")
            repo.db.execute("DROP TABLE collection_sync_locks")
            repo.close()
            upgraded = SourceRepository(path)
            self.assertEqual(6, upgraded.status()["schema_version"])
            upgraded.close()


if __name__ == "__main__":
    unittest.main()
