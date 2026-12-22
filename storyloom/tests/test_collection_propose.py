"""Offline CLI coverage for explicit collection proposals."""
import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from storyloom.nml_cli import main
from storyloom.sqlite_source import SourceRepository

class CollectionProposeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "test.sqlite"

    def tearDown(self):
        self.temp.cleanup()

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = main(["--db", str(self.db), "collection", *args])
        return rc, out.getvalue(), json.loads(out.getvalue())

    def propose(self, *extra):
        return self.run_cli("propose", "https://example.org/page", "--title", "Page", "--key", "k1", *extra)

    def test_help(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(0, main(["collection", "--help"]))
        self.assertIn("propose", out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(0, main(["collection", "propose", "--help"]))
        for flag in ("--title", "--snippet", "--provider", "--score", "--key"):
            self.assertIn(flag, out.getvalue())

    def test_create_and_existing(self):
        rc, _, payload = self.propose()
        self.assertEqual(0, rc)
        result = payload["result"]
        self.assertEqual("PROP-" + hashlib.sha256(b"https://example.org/page").hexdigest()[:20], result["proposal_id"])
        self.assertEqual("example.org", result["domain"])
        self.assertEqual("pending", result["status"])
        self.assertFalse(result["existing"])
        self.assertTrue(self.propose()[2]["result"]["existing"])
        self.assertTrue(self.propose("--key", "k2")[2]["result"]["existing"])

    def test_invalid_input_no_proposal(self):
        for argv in (("propose", "https://example.org/x", "--title", "x"),
                     ("propose", "http://example.org/x", "--title", "x", "--key", "k"),
                     ("propose", "https://user@example.org/x", "--title", "x", "--key", "k"),
                     ("propose", "https://example.org/x", "--title", " ", "--key", "k"),
                     ("propose", "https://example.org/x", "--title", "x", "--key", "k", "--score", "nan"),
                     ("propose", "https://example.org/x", "--title", "x", "--key", "k", "--score", "bad")):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                rc = main(["--db", str(self.db), "collection", *argv])
            self.assertEqual(2, rc)
            self.assertNotIn("Traceback", out.getvalue())
        self.assertFalse(self.db.exists())

    def test_conflict_and_table_scope(self):
        self.propose()
        rc, output, payload = self.run_cli("propose", "https://example.org/page", "--title", "Other", "--key", "k3")
        self.assertEqual(2, rc)
        self.assertNotIn(str(self.db), output)
        with SourceRepository(self.db) as repo:
            self.assertEqual(1, len(repo.list_collection_proposals()))
            self.assertEqual([], repo.list_collection_runs())
            with self.assertRaises(Exception):
                repo.get_collection_approval("PROP-" + hashlib.sha256(b"https://example.org/page").hexdigest()[:20])

if __name__ == "__main__":
    unittest.main()
