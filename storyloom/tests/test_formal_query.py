import tempfile, unittest
from pathlib import Path
from storyloom.formal_query import formal_search

class FormalQueryTests(unittest.TestCase):
    def test_missing_database_is_blocked_without_creation(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"missing.sqlite"
            result=formal_search(path)
            self.assertEqual("blocked", result["status"])
            self.assertFalse(path.exists())

    def test_limit_rejected(self):
        with self.assertRaises(Exception): formal_search("missing", limit=21)

if __name__ == "__main__": unittest.main()
