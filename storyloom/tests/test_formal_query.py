import hashlib, sqlite3, tempfile, unittest
from pathlib import Path
from storyloom.formal_query import formal_search
from storyloom.sqlite_source import SourceRepository, InvalidInput

def sha(s): return "sha256:" + hashlib.sha256(s.encode()).hexdigest()
def content(**kw):
    d={"type":"character","title":"Synthetic title","tags":["tag-a"],"mechanism":"safe mechanism", "conditions":["c"],"use_cases":["u"],"limits":["l"],"evidence":[{"source_id":"src-a","version_id":"v1","anchor":"a1","quote":"SECRET BODY","locator":"section-1"}],"uncertainties":["unknown"]}; d.update(kw); return d

class FormalQueryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.path=Path(self.tmp.name)/"db.sqlite"
        self.repo=SourceRepository(self.path)
        self.repo.register("src-a","Source",idempotency_key="reg")
        self.repo.grant("src-a","local",idempotency_key="grant")
        self.repo.version("src-a","v1","https://example.invalid/source",sha("v1"),idempotency_key="ver")
        self.repo.create_candidate("cand","src-a","v1",{"summary":"synthetic"},idempotency_key="cand")
        self.repo.create_card("card","cand",content(),idempotency_key="card")
        self.repo.approve("card",1,idempotency_key="approve")
    def tearDown(self): self.repo.close(); self.tmp.cleanup()
    def test_approved_fields_are_allowlisted_and_safe(self):
        r=formal_search(self.path); self.assertEqual("ok",r["status"]); c=r["cards"][0]
        self.assertEqual({"card_id","revision","type","title","status","mechanism","conditions","use_cases","limits","evidence","uncertainties","tags"},set(c)); self.assertEqual("approved",c["status"]); self.assertNotIn("SECRET BODY",str(r))
    def test_query_filter(self): self.assertEqual("no_match",formal_search(self.path,query="missing")["status"])
    def test_type_filter(self): self.assertEqual("no_match",formal_search(self.path,type="scene")["status"])
    def test_tags_filter(self): self.assertEqual("no_match",formal_search(self.path,tags=["absent"])["status"])
    def test_source_id_filter(self): self.assertEqual("no_match",formal_search(self.path,source_id="other")["status"])
    def test_limit_validation(self):
        for n in (0,21,True,"1"):
            with self.assertRaises(InvalidInput): formal_search(self.path,limit=n)
    def test_bad_query_and_tags_rejected(self):
        for kw in ({"query":1},{"query":"x\0"},{"tags":"tag-a"},{"tags":[1]},{"source_id":[]},{"type":[]}):
            with self.assertRaises(InvalidInput): formal_search(self.path,**kw)
    def test_missing_db_not_created(self):
        missing=self.path.parent/"absent"; self.assertEqual("blocked",formal_search(missing)["status"]); self.assertFalse(missing.exists())
    def test_unapproved_card_not_returned(self):
        self.repo.create_candidate("draftcand","src-a","v1",{"summary":"d"},idempotency_key="dc")
        self.repo.create_card("draft","draftcand",content(title="draft"),idempotency_key="draft")
        self.assertEqual(["card"],[c["card_id"] for c in formal_search(self.path)["cards"]])
    def test_revoked_source_fail_closed(self):
        self.repo.revoke("src-a","local",idempotency_key="revoke")
        self.assertEqual("blocked",formal_search(self.path)["status"])
    def test_damage_fails_closed(self):
        self.repo.db.execute("DROP TRIGGER card_revisions_no_update")
        self.assertEqual("blocked",formal_search(self.path)["status"])
    def test_db_is_read_only(self):
        before=self.path.read_bytes(); formal_search(self.path); self.assertEqual(before,self.path.read_bytes())

if __name__ == "__main__": unittest.main()
