import hashlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from storyloom.sqlite_source import Conflict, SourceRepository, Unauthorized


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
