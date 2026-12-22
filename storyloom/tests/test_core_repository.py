import hashlib
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from storyloom.sqlite_source import (
    ALLOWED_TYPES,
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


def _content(source_id="src-1", version_id="v1", **overrides):
    base = {
        "type": "character",
        "title": "Title",
        "tags": ["tag-a"],
        "mechanism": "Mechanism text",
        "conditions": ["condition-a"],
        "use_cases": ["use-a"],
        "limits": ["limit-a"],
        "original_example": "Example text",
        "evidence": [{"source_id": source_id, "version_id": version_id, "anchor": "anchor-1"}],
        "uncertainties": ["unknown-a"],
    }
    base.update(overrides)
    return base


class CoreRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "nml.sqlite3"
        self.r = SourceRepository(self.db)
        self._key_counter = 0

    def tearDown(self):
        try:
            self.r.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def key(self, prefix="k"):
        self._key_counter += 1
        return f"{prefix}-{self._key_counter}"

    def setup_source(self, source_id="src-1", version_id="v1", title="Source 1"):
        self.r.register(source_id, title, idempotency_key=self.key("reg"))
        self.r.grant(source_id, "local", idempotency_key=self.key("grant"))
        if version_id is not None:
            self.r.version(
                source_id,
                version_id,
                f"https://example.invalid/{source_id}/{version_id}",
                _sha(f"{source_id}:{version_id}"),
                idempotency_key=self.key("ver"),
            )

    def approved_card(self, card_id="m1", candidate_id="c1", source_id="src-1", version_id="v1", **content_overrides):
        if not self.r.list_versions(source_id):
            self.setup_source(source_id, version_id)
        try:
            self.r.get_candidate(candidate_id)
        except NotFound:
            self.r.create_candidate(
                candidate_id,
                source_id,
                version_id,
                {"summary": "synthetic", "source": source_id},
                idempotency_key=self.key("cand"),
            )
        content = _content(source_id=source_id, version_id=version_id, **content_overrides)
        self.r.create_card(card_id, candidate_id, content, idempotency_key=self.key("card"))
        self.r.approve(card_id, 1, idempotency_key=self.key("approve"))
        return content

    def build_approved(self, filename="tamper.sqlite3", *, approved=True):
        path = Path(self.tmp.name) / filename
        repo = SourceRepository(path)
        repo.register("src-1", "Source 1", idempotency_key="b-reg")
        repo.grant("src-1", "local", idempotency_key="b-grant")
        sha = _sha("v1")
        repo.version("src-1", "v1", "https://example.invalid/v1", sha, idempotency_key="b-ver")
        repo.create_candidate(
            "c1", "src-1", "v1", {"summary": "synthetic"}, idempotency_key="b-cand"
        )
        repo.create_card("m1", "c1", _content(), idempotency_key="b-card")
        if approved:
            repo.approve("m1", 1, idempotency_key="b-approve")
        return repo, sha

    # ----------------------------------------------------------- lifecycle
    def test_full_lifecycle_persistence_and_revisions(self):
        self.setup_source()
        candidate = self.r.create_candidate(
            "c1",
            "src-1",
            "v1",
            {
                "summary": "synthetic",
                "evidence": [
                    {"source_id": "src-1", "version_id": "v1", "anchors": ["a1", "a2"], "locator": "L1"}
                ],
            },
            idempotency_key="c1-key",
        )
        self.assertEqual("c1", candidate["candidate_id"])
        self.assertTrue(candidate["evidence"])
        self.assertEqual(candidate["candidate_id"], self.r.get_candidate("c1")["candidate_id"])
        self.assertEqual(["c1"], [c["candidate_id"] for c in self.r.list_candidates("src-1")])

        content1 = _content()
        created = self.r.create_card("m1", "c1", content1, idempotency_key="m1-key")
        self.assertEqual(1, created["revision"])
        self.assertEqual("active", created["lifecycle"])
        self.assertEqual(_sha(json_canonical(created["content"])), created["content_sha256"])
        self.assertEqual(71, len(created["content_sha256"]))
        self.assertEqual(["tag-a"], created["content"]["tags"])

        approved = self.r.approve("m1", 1, idempotency_key="a1-key")
        self.assertEqual("approved", approved["state"])
        self.assertEqual(created["content_sha256"], approved["content_sha256"])
        self.assertEqual(1, approved["revision"])

        card = self.r.get_card("m1")
        self.assertTrue(card["eligible"])
        self.assertEqual("approved", card["approval"]["state"])
        self.assertEqual(created["content_sha256"], card["content_sha256"])
        eligible = self.r.search_eligible(actor="local")
        self.assertEqual(["m1"], [c["card_id"] for c in eligible])
        self.assertEqual(created["content_sha256"], eligible[0]["content_sha256"])
        self.assertEqual("character", eligible[0]["type"])
        self.assertEqual("src-1", eligible[0]["source_id"])
        self.assertEqual("v1", eligible[0]["version_id"])

        report = self.r.search_report(actor="local")
        self.assertEqual("ok", report["status"])
        self.assertEqual(["m1"], [c["card_id"] for c in report["cards"]])

        # restart persistence
        self.r.close()
        self.r = SourceRepository(self.db)
        self.assertEqual(["m1"], [c["card_id"] for c in self.r.search_eligible(actor="local")])
        self.assertEqual("Title", self.r.get_card("m1")["content"]["title"])

        # revise -> old approval revoked, no stale eligible result
        revised = self.r.revise_card(
            "m1",
            1,
            "c1",
            _content(title="Title Two", mechanism="Second mechanism", tags=["tag-b"]),
            idempotency_key="m2-key",
        )
        self.assertEqual(2, revised["revision"])
        self.assertIsNotNone(revised["revoked_approval_id"])
        self.assertIsNone(revised["approval"])
        self.assertEqual([], self.r.search_eligible(actor="local"))
        self.assertEqual("no_match", self.r.search_report(actor="local")["status"])
        self.assertFalse(self.r.get_card("m1")["eligible"])

        revs = self.r.list_card_revisions("m1")
        self.assertEqual([1, 2], [r["revision"] for r in revs])
        self.assertEqual([False, True], [r["current"] for r in revs])
        self.assertEqual("Title", self.r.get_revision("m1", 1)["content"]["title"])
        self.assertEqual("Title Two", self.r.get_revision("m1", 2)["content"]["title"])
        with self.assertRaises(NotFound):
            self.r.get_revision("m1", 3)
        with self.assertRaises(NotFound):
            self.r.get_revision("missing", 1)
        with self.assertRaises(NotFound):
            self.r.list_card_revisions("missing")
        with self.assertRaises(NotFound):
            self.r.get_card("missing")

        self.r.approve("m1", 2, idempotency_key="a2-key")
        self.assertEqual(["m1"], [c["card_id"] for c in self.r.search_eligible(query="second", actor="local")])
        self.assertEqual([], self.r.search_eligible(query="first", actor="local"))
        filtered = self.r.search_report(query="first", actor="local")
        self.assertEqual("filtered", filtered["status"])
        self.assertEqual([], filtered["cards"])

    def test_revision_immutability_stale_revision_and_old_approval(self):
        self.setup_source()
        self.r.create_candidate("c1", "src-1", "v1", {"s": 1}, idempotency_key="c1")
        self.r.create_card("m1", "c1", _content(), idempotency_key="m1")
        self.r.approve("m1", 1, idempotency_key="a1")
        with self.assertRaises(InvalidInput):
            self.r.revise_card("m1", 0, "c1", _content(title="X"), idempotency_key=self.key("bad"))
        with self.assertRaises(Conflict):
            self.r.revise_card("m1", 99, "c1", _content(title="X"), idempotency_key=self.key("bad"))
        self.r.revise_card("m1", 1, "c1", _content(title="Rev 2"), idempotency_key="rev2")
        with self.assertRaises(Conflict):
            self.r.approve("m1", 1, idempotency_key=self.key("old"))
        with self.assertRaises(Conflict):
            self.r.revise_card("m1", 1, "c1", _content(title="Stale"), idempotency_key=self.key("stale"))
        self.assertEqual(2, self.r.get_card("m1")["current_revision"])
        with self.assertRaises(sqlite3.IntegrityError):
            self.r.db.execute(
                "UPDATE card_revisions SET content_json='{}' WHERE card_id='m1' AND revision=1"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.r.db.execute("DELETE FROM card_revisions WHERE card_id='m1' AND revision=1")
        self.r.approve("m1", 2, idempotency_key="a2")
        self.assertEqual(["m1"], [c["card_id"] for c in self.r.search_eligible()])

    # ----------------------------------------------------------- approvals
    def test_double_approval_unique_and_tamper_fail_closed(self):
        self.approved_card()
        with self.assertRaises(Conflict):
            self.r.approve("m1", 1, idempotency_key=self.key("dup"))
        with self.assertRaises(Conflict):
            self.r.approve("m1", 2, idempotency_key=self.key("badrev"))
        with self.assertRaises(NotFound):
            self.r.approve("missing", 1, idempotency_key=self.key("missing"))

        wrong_sha = _sha("tampered")
        self.r.db.execute("UPDATE approvals SET content_sha256=? WHERE card_id='m1'", (wrong_sha,))
        with self.assertRaises(InvariantViolation):
            self.r.search_eligible(actor="local")
        report = self.r.search_report(actor="local")
        self.assertEqual("blocked", report["status"])
        self.assertEqual([], report["cards"])
        self.assertEqual("invariant_violation", report["reason"])
        doctor = self.r.doctor()
        self.assertFalse(doctor["ok"])
        self.assertIn("approval_binding", doctor["issues"])
        self.assertEqual(1, self.r.db.execute("SELECT COUNT(*) FROM approvals WHERE state='approved'").fetchone()[0])
        # doctor must not repair authority
        self.assertEqual(
            wrong_sha,
            self.r.db.execute("SELECT content_sha256 FROM approvals WHERE card_id='m1'").fetchone()[0],
        )

    def test_tampered_stored_content_fails_closed(self):
        self.approved_card()
        sha_before = self.r.get_card("m1")["content_sha256"]
        self.r.db.execute("DROP TRIGGER card_revisions_no_update")
        self.r.db.execute(
            "UPDATE card_revisions SET content_json=? WHERE card_id='m1' AND revision=1",
            ('{"type":"character","title":"Tampered"}',),
        )
        with self.assertRaises(InvariantViolation):
            self.r.search_eligible()
        with self.assertRaises(InvariantViolation):
            self.r.get_card("m1")
        with self.assertRaises(InvariantViolation):
            self.r.approve("m1", 1, idempotency_key=self.key("reapprove"))
        doctor = self.r.doctor()
        self.assertFalse(doctor["ok"])
        self.assertTrue({"card_content", "card_digest"} & set(doctor["issues"]))
        self.assertNotEqual(sha_before, _sha("something-else"))
        # No silent success / no new approval
        self.assertEqual(1, self.r.db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0])

    def test_revoke_approval_and_regrant_source(self):
        self.approved_card()
        self.r.revoke("src-1", "local", idempotency_key="revoke-1")
        with self.assertRaises(Unauthorized):
            self.r.search_eligible(actor="local")
        report = self.r.search_report(actor="local")
        self.assertEqual("blocked", report["status"])
        self.assertEqual([], report["cards"])
        self.assertEqual("authorization_invalid", report["reason"])
        card = self.r.get_card("m1")
        self.assertFalse(card["eligible"])
        self.assertEqual("authorization_invalid", card["reason"])
        with self.assertRaises(Unauthorized):
            self.r.create_candidate("c-new", "src-1", "v1", {"s": 2}, idempotency_key=self.key("c"))
        with self.assertRaises(Unauthorized):
            self.r.create_card(
                "m-new", "c1", _content(title="New"), idempotency_key=self.key("m")
            )
        self.r.grant("src-1", "local", idempotency_key=self.key("regrant"))
        self.assertEqual(["m1"], [c["card_id"] for c in self.r.search_eligible(actor="local")])
        self.r.revoke_approval("m1", idempotency_key="ra-1")
        self.assertEqual([], self.r.search_eligible(actor="local"))
        self.assertEqual("no_match", self.r.search_report(actor="local")["status"])
        noop = self.r.revoke_approval("m1", idempotency_key="ra-2")
        self.assertEqual("none", noop["state"])
        self.assertFalse(noop["revoked"])
        with self.assertRaises(NotFound):
            self.r.revoke_approval("missing", idempotency_key=self.key("ra"))

    def test_archive_restore_lifecycle(self):
        self.approved_card()
        archived = self.r.archive_card("m1", idempotency_key="arch-1")
        self.assertEqual("archived", archived["lifecycle"])
        self.assertIsNotNone(archived["revoked_approval_id"])
        self.assertEqual([], self.r.search_eligible())
        self.assertEqual("no_match", self.r.search_report()["status"])
        self.assertFalse(self.r.get_card("m1")["eligible"])
        with self.assertRaises(Conflict):
            self.r.archive_card("m1", idempotency_key=self.key("arch"))
        restored = self.r.restore_card("m1", idempotency_key="restore-1")
        self.assertEqual("active", restored["lifecycle"])
        self.assertIsNone(restored["approval"])
        # restore does not auto-restore approval
        self.assertEqual([], self.r.search_eligible())
        with self.assertRaises(Conflict):
            self.r.restore_card("m1", idempotency_key=self.key("restore"))
        self.r.approve("m1", 1, idempotency_key="approve-again")
        self.assertEqual(["m1"], [c["card_id"] for c in self.r.search_eligible()])

        # restore validates current authorization; failure is rollback-only
        self.r.archive_card("m1", idempotency_key="arch-2")
        self.r.revoke("src-1", "local", idempotency_key="revoke-2")
        with self.assertRaises(Unauthorized):
            self.r.restore_card("m1", idempotency_key=self.key("restore"))
        self.assertEqual("archived", self.r.get_card("m1")["lifecycle"])
        self.r.grant("src-1", "local", idempotency_key="grant-3")
        self.assertEqual("active", self.r.restore_card("m1", idempotency_key="restore-2")["lifecycle"])
        with self.assertRaises(NotFound):
            self.r.archive_card("missing", idempotency_key=self.key("arch"))
        with self.assertRaises(NotFound):
            self.r.restore_card("missing", idempotency_key=self.key("restore"))

    # ----------------------------------------------------------- validation
    def test_candidate_and_content_validation(self):
        self.setup_source()
        self.setup_source("src-2", "v2", "Source 2")
        self.r.create_candidate("c1", "src-1", "v1", {"summary": "ok"}, idempotency_key="c1")

        bad_ids = ["", "../x", "a/b", ".hidden", "x" * 129, "a b", "a\\b", "x';drop"]
        for bad in bad_ids:
            with self.assertRaises(InvalidInput):
                self.r.register(bad, "Title", idempotency_key=self.key("bad"))
            with self.assertRaises(InvalidInput):
                self.r.create_candidate(bad, "src-1", "v1", {"x": 1}, idempotency_key=self.key("bad"))
            with self.assertRaises(InvalidInput):
                self.r.get_card(bad)
            with self.assertRaises(InvalidInput):
                self.r.create_card(bad, "c1", _content(), idempotency_key=self.key("bad"))
        with self.assertRaises(InvalidInput):
            self.r.create_candidate("c-bad", "src-1", "v1", ["not-dict"], idempotency_key=self.key("bad"))
        with self.assertRaises(NotFound):
            self.r.create_candidate(
                "c-bad", "src-1", "v2", {}, idempotency_key=self.key("bad")
            )
        with self.assertRaises(NotFound):
            self.r.create_candidate(
                "c-bad",
                "src-1",
                "v1",
                {"evidence": [{"source_id": "src-1", "version_id": "missing"}]},
                idempotency_key=self.key("bad"),
            )
        with self.assertRaises(InvalidInput):
            self.r.create_candidate(
                "c-bad",
                "src-1",
                "v1",
                {"evidence": [{"source_id": "src-1", "version_id": "v1", "anchor": 123}]},
                idempotency_key=self.key("bad"),
            )
        with self.assertRaises(InvalidInput):
            self.r.create_candidate("c-bad", "src-1", "v1", {"x": float("nan")}, idempotency_key=self.key("bad"))
        with self.assertRaises(InvalidInput):
            self.r.create_candidate(
                "c-bad",
                "src-1",
                "v1",
                {"evidence": [{"source_id": "src-1", "version_id": "v1", "content_sha256": _sha("other")}]},
                idempotency_key=self.key("bad"),
            )

        base_bad_contents = [
            _content(type="not-a-type"),
            _content(tags="not-a-list"),
            _content(tags=[1]),
            _content(tags=[""]),
            _content(conditions="not-a-list"),
            _content(mechanism=""),
            _content(title=""),
            _content(original_example=123),
            _content(evidence=[]),
            _content(evidence=[{"source_id": "src-1", "version_id": "missing"}]),
            _content(evidence=[{"source_id": "src-1", "version_id": "v1", "anchor": 123}]),
            _content(evidence=[{"source_id": "src-1", "version_id": "v1", "content_sha256": _sha("other")}]),
        ]
        missing_type = _content()
        del missing_type["type"]
        missing_title = _content()
        del missing_title["title"]
        missing_mech = _content()
        del missing_mech["mechanism"]
        missing_ev = _content()
        del missing_ev["evidence"]
        base_bad_contents.extend([missing_type, missing_title, missing_mech, missing_ev, "not-a-dict"])
        for i, content in enumerate(base_bad_contents):
            with self.assertRaises(NMLError):
                self.r.create_card("m-bad", "c1", content, idempotency_key=self.key(f"bad{i}"))
            with self.assertRaises(NotFound):
                self.r.get_card("m-bad")

        # allowed types all accepted through normalization
        for idx, ctype in enumerate(ALLOWED_TYPES):
            self.r.create_card(
                f"m-type-{idx}",
                "c1",
                _content(type=ctype, title=f"Type {idx}"),
                idempotency_key=self.key("type"),
            )

        before = self.r.status()["generation"]
        with self.assertRaises(InvalidInput):
            self.r.register("src-3", "Title", actor="bad/actor", idempotency_key=self.key("bad"))
        with self.assertRaises(InvalidInput):
            self.r.register("src-3", "Title", idempotency_key="bad/key")
        self.assertEqual(before, self.r.status()["generation"])

        with self.assertRaises(InvalidInput):
            self.r.version("src-1", "vx", "ref", "sha256:" + "A" * 64, idempotency_key=self.key("bad"))
        with self.assertRaises(InvalidInput):
            self.r.version("src-1", "vx", "", _sha("x"), idempotency_key=self.key("bad"))
        with self.assertRaises(NotFound):
            self.r.version("missing", "vx", "ref", _sha("x"), idempotency_key=self.key("bad"))

    # ------------------------------------------------------- idempotency/tx
    def test_idempotency_dedup_conflict_and_rollback(self):
        first = self.r.register("src-1", "Source", idempotency_key="reg-key")
        gen = self.r.status()["generation"]
        events = len(self.r.list_events())
        replay = self.r.register("src-1", "Source", idempotency_key="reg-key")
        self.assertEqual(first, replay)
        self.assertEqual(gen, self.r.status()["generation"])
        self.assertEqual(events, len(self.r.list_events()))
        self.assertEqual(1, self.r.db.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
        with self.assertRaises(Conflict):
            self.r.register("src-1", "Other title", idempotency_key="reg-key")
        with self.assertRaises(Conflict):
            self.r.grant("src-1", "local", idempotency_key="reg-key")
        with self.assertRaises(Conflict):
            self.r.register("src-1", "Source", actor="other", idempotency_key="reg-key")
        self.assertEqual(gen, self.r.status()["generation"])

        def failing_op():
            self.r.db.execute(
                "INSERT INTO sources(source_id,title,lifecycle,auth_revision,created_at_ms,updated_at_ms) "
                "VALUES('tx-fail','T','active',0,1,1)"
            )
            raise RuntimeError("injected")

        with self.assertRaises(RuntimeError):
            self.r._execute("test.rollback", {"source_id": "tx-fail"}, "roll-key", "local", failing_op)
        self.assertFalse(self.r.db.in_transaction)
        self.assertIsNone(
            self.r.db.execute("SELECT 1 FROM sources WHERE source_id='tx-fail'").fetchone()
        )
        self.assertEqual(
            0,
            self.r.db.execute("SELECT COUNT(*) FROM command_dedup WHERE idempotency_key='roll-key'").fetchone()[0],
        )
        self.assertEqual(
            0,
            self.r.db.execute("SELECT COUNT(*) FROM events WHERE event_type='test.rollback'").fetchone()[0],
        )
        self.assertEqual(gen, self.r.status()["generation"])

    def test_concurrent_approvals_and_revise_order(self):
        self.setup_source()
        self.r.create_candidate("c1", "src-1", "v1", {"s": 1}, idempotency_key="c1")
        self.r.create_card("m1", "c1", _content(), idempotency_key="m1")
        barrier = threading.Barrier(2)
        results = []
        errors = []
        lock = threading.Lock()

        def worker(i):
            repo = SourceRepository(self.db)
            try:
                barrier.wait(timeout=5)
                res = repo.approve("m1", 1, idempotency_key=f"conc-approve-{i}")
                with lock:
                    results.append(res)
            except Exception as exc:
                with lock:
                    errors.append(exc)
            finally:
                repo.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(1, len(results))
        self.assertEqual(1, len(errors))
        self.assertIsInstance(errors[0], Conflict)
        self.assertEqual(1, self.r.db.execute("SELECT COUNT(*) FROM approvals WHERE state='approved'").fetchone()[0])
        self.assertEqual(["m1"], [c["card_id"] for c in self.r.search_eligible()])

        # Concurrent revise vs approve: final state must be revision 2 with
        # no active approval, regardless of commit order.
        self.r.create_candidate("c2", "src-1", "v1", {"s": 2}, idempotency_key="c2")
        self.r.create_card("m2", "c2", _content(), idempotency_key="m2")
        barrier2 = threading.Barrier(2)
        revise_result = []
        approve_result = []
        errors2 = []

        def do_revise():
            repo = SourceRepository(self.db)
            try:
                barrier2.wait(timeout=5)
                revise_result.append(
                    repo.revise_card("m2", 1, "c2", _content(title="Rev 2"), idempotency_key="conc-rev")
                )
            except Exception as exc:
                errors2.append(exc)
            finally:
                repo.close()

        def do_approve():
            repo = SourceRepository(self.db)
            try:
                barrier2.wait(timeout=5)
                approve_result.append(repo.approve("m2", 1, idempotency_key="conc-app"))
            except Exception as exc:
                errors2.append(exc)
            finally:
                repo.close()

        t1 = threading.Thread(target=do_revise)
        t2 = threading.Thread(target=do_approve)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(1, len(revise_result))
        self.assertTrue(all(isinstance(e, Conflict) for e in errors2))
        card = self.r.get_card("m2")
        self.assertEqual(2, card["current_revision"])
        self.assertIsNone(card["approval"])
        self.assertEqual(
            0,
            self.r.db.execute(
                "SELECT COUNT(*) FROM approvals WHERE card_id='m2' AND state='approved'"
            ).fetchone()[0],
        )
        self.assertTrue(self.r.doctor()["ok"])

    # ------------------------------------------------------------ search
    def test_search_filters_limit_and_report_statuses(self):
        # no approved cards yet
        empty = self.r.search_report()
        self.assertEqual("no_match", empty["status"])
        self.assertEqual([], empty["cards"])
        self.assertEqual("no_approved_cards", empty["reason"])
        self.assertEqual([], self.r.search_eligible())

        self.setup_source("src-1", "v1", "Source 1")
        self.r.create_candidate("c1", "src-1", "v1", {"n": 1}, idempotency_key="c1")
        self.r.create_card(
            "m1",
            "c1",
            _content(title="Alpha", tags=["character", "shared"], mechanism="first mechanism"),
            idempotency_key="m1",
        )
        self.r.approve("m1", 1, idempotency_key="a1")
        self.r.create_candidate("c2", "src-1", "v1", {"n": 2}, idempotency_key="c2")
        self.r.create_card(
            "m2",
            "c2",
            _content(type="plot", title="Beta", tags=["plot", "shared"], mechanism="second mechanism"),
            idempotency_key="m2",
        )
        self.r.approve("m2", 1, idempotency_key="a2")
        self.setup_source("src-2", "v2", "Source 2")
        self.r.create_candidate("c3", "src-2", "v2", {"n": 3}, idempotency_key="c3")
        self.r.create_card(
            "m3",
            "c3",
            _content(
                source_id="src-2",
                version_id="v2",
                type="scene",
                title="Gamma",
                tags=["scene"],
                mechanism="third mechanism",
            ),
            idempotency_key="m3",
        )
        self.r.approve("m3", 1, idempotency_key="a3")

        self.assertEqual(["m1", "m2", "m3"], [c["card_id"] for c in self.r.search_eligible()])
        self.assertEqual(["m1"], [c["card_id"] for c in self.r.search_eligible(query="alpha")])
        self.assertEqual(["m2"], [c["card_id"] for c in self.r.search_eligible(type="plot")])
        self.assertEqual(["m1", "m2"], [c["card_id"] for c in self.r.search_eligible(tags=["shared"])])
        self.assertEqual(["m1"], [c["card_id"] for c in self.r.search_eligible(tags=["character", "shared"])])
        self.assertEqual([], self.r.search_eligible(tags=["shared", "missing"]))
        self.assertEqual(["m3"], [c["card_id"] for c in self.r.search_eligible(source_id="src-2")])
        self.assertEqual(["m1", "m2"], [c["card_id"] for c in self.r.search_eligible(limit=2)])
        self.assertEqual("ok", self.r.search_report(tags=["shared"])["status"])
        filtered = self.r.search_report(tags=["shared", "missing"])
        self.assertEqual("filtered", filtered["status"])
        self.assertEqual([], filtered["cards"])
        self.assertEqual("filters_excluded_all", filtered["reason"])
        self.assertIn("index_ok", filtered)

        for kwargs in (
            {"query": 123},
            {"type": "bogus"},
            {"tags": "shared"},
            {"tags": [""]},
            {"source_id": "../x"},
            {"limit": 0},
            {"limit": -1},
            {"limit": True},
            {"limit": "5"},
        ):
            with self.assertRaises(InvalidInput):
                self.r.search_eligible(**kwargs)
            with self.assertRaises(InvalidInput):
                self.r.search_report(**kwargs)
        with self.assertRaises(InvalidInput):
            self.r.search_eligible(actor="bad/actor")

    # ------------------------------------------------------------- index
    def test_index_rebuild_derived_only_and_corruption(self):
        self.setup_source()
        self.r.create_candidate("c1", "src-1", "v1", {"n": 1}, idempotency_key="c1")
        self.r.create_card("m1", "c1", _content(title="Indexed"), idempotency_key="m1")
        self.r.approve("m1", 1, idempotency_key="a1")
        # unapproved card is in authority but index must not make it eligible
        self.r.create_candidate("c2", "src-1", "v1", {"n": 2}, idempotency_key="c2")
        self.r.create_card("m2", "c2", _content(title="Unapproved"), idempotency_key="m2")

        status = self.r.index_status()
        self.assertFalse(status["ok"])
        self.assertEqual("missing", status["state"])
        self.assertEqual(["m1"], [c["card_id"] for c in self.r.search_eligible()])

        rebuilt = self.r.rebuild_index(idempotency_key="idx-1")
        self.assertTrue(rebuilt["rebuilt"])
        self.assertEqual(2, rebuilt["indexed_cards"])
        self.assertEqual(self.r.status()["generation"], rebuilt["index_generation"])
        index_status = self.r.index_status()
        self.assertTrue(index_status["ok"])
        self.assertEqual("ok", index_status["state"])
        self.assertEqual(2, index_status["expected_cards"])
        self.assertEqual(2, index_status["indexed_cards"])
        self.assertEqual(["m1"], [c["card_id"] for c in self.r.search_eligible()])
        doctor = self.r.doctor()
        self.assertTrue(doctor["ok"])
        self.assertTrue(doctor["index_ok"])

        # bogus/ghost index row never becomes eligible
        self.r.db.execute(
            "INSERT INTO search_index(card_id,revision,title,search_text) VALUES('ghost',1,'Ghost','ghost')"
        )
        self.assertEqual("corrupt", self.r.index_status()["state"])
        self.assertEqual(["m1"], [c["card_id"] for c in self.r.search_eligible()])
        self.r.rebuild_index(idempotency_key="idx-2")
        self.assertIsNone(
            self.r.db.execute("SELECT 1 FROM search_index WHERE card_id='ghost'").fetchone()
        )

        # deleted rows are rebuilt
        self.r.db.execute("DELETE FROM search_index")
        self.assertEqual("corrupt", self.r.index_status()["state"])
        self.r.rebuild_index(idempotency_key="idx-3")
        self.assertEqual("ok", self.r.index_status()["state"])

        # dropped / wrong-schema derived tables are rebuilt inside one tx
        self.r.db.execute("DROP TABLE search_index")
        self.assertEqual("corrupt", self.r.index_status()["state"])
        self.r.rebuild_index(idempotency_key="idx-4")
        self.assertEqual("ok", self.r.index_status()["state"])
        self.r.db.execute("DROP TABLE search_index")
        self.r.db.execute("CREATE TABLE search_index(card_id TEXT)")
        self.assertEqual("corrupt", self.r.index_status()["state"])
        self.r.rebuild_index(idempotency_key="idx-5")
        self.assertEqual("ok", self.r.index_status()["state"])
        self.r.db.execute("DROP TABLE search_index")
        self.r.db.execute("DROP TABLE index_meta")
        self.assertEqual("missing", self.r.index_status()["state"])
        self.r.rebuild_index(idempotency_key="idx-6")
        self.assertEqual("ok", self.r.index_status()["state"])

        # domain change makes index stale; search remains authoritative
        card_before = self.r.get_card("m1")
        self.r.revise_card("m1", 1, "c1", _content(title="Renamed"), idempotency_key="rev")
        self.assertEqual("stale", self.r.index_status()["state"])
        self.assertFalse(self.r.doctor()["ok"])
        self.assertIn("index_generation", self.r.doctor()["issues"])
        self.assertEqual([], self.r.search_eligible())
        self.r.approve("m1", 2, idempotency_key="a2")
        self.assertEqual(["m1"], [c["card_id"] for c in self.r.search_eligible(query="renamed")])
        rebuilt2 = self.r.rebuild_index(idempotency_key="idx-7")
        self.assertTrue(self.r.index_status()["ok"])
        self.assertEqual(self.r.status()["generation"], rebuilt2["index_generation"])
        self.assertTrue(self.r.doctor()["ok"])
        self.assertEqual("Renamed", self.r.get_card("m1")["content"]["title"])
        self.assertNotEqual(card_before["content_sha256"], self.r.get_card("m1")["content_sha256"])

        # idempotent replay returns stored result, no extra generation bump
        gen = self.r.status()["generation"]
        replay = self.r.rebuild_index(idempotency_key="idx-7")
        self.assertEqual(rebuilt2, replay)
        self.assertEqual(gen, self.r.status()["generation"])

    # ------------------------------------------------------------ doctor
    def test_doctor_detects_issues_without_repair(self):
        self.approved_card()
        self.r.rebuild_index(idempotency_key="idx")
        clean = self.r.doctor()
        self.assertTrue(clean["ok"])
        self.assertEqual([], clean["issues"])
        gen = self.r.status()["generation"]
        self.r.doctor()
        self.assertEqual(gen, self.r.status()["generation"])

        # version sequence gap
        self.setup_source("src-x", "v1", "Source X")
        self.r.version("src-x", "v2", "ref2", _sha("x2"), idempotency_key="x2")
        self.r.version("src-x", "v3", "ref3", _sha("x3"), idempotency_key="x3")
        # The ingest-marker delete guard normally blocks this cascade; drop it
        # in this tamper test to create the version-sequence gap, then restore
        # the exact trigger definition so normal reads remain available.
        self.r.db.execute("DROP TRIGGER source_ingest_meta_no_delete")
        self.r.db.execute("DELETE FROM source_versions WHERE source_id='src-x' AND version_id='v2'")
        self.r.db.execute(
            "CREATE TRIGGER source_ingest_meta_no_delete BEFORE DELETE ON source_ingest_meta "
            "BEGIN SELECT RAISE(ABORT,'immutable_ingest_meta'); END"
        )
        gen = self.r.status()["generation"]
        doctor = self.r.doctor()
        self.assertFalse(doctor["ok"])
        self.assertIn("version_sequence", doctor["issues"])
        self.assertEqual(
            ["v1", "v3"],
            [v["version_id"] for v in self.r.list_versions("src-x")],
        )
        self.assertEqual(gen, self.r.status()["generation"])

        # approval binding tamper
        self.r.db.execute(
            "UPDATE approvals SET content_sha256=? WHERE card_id='m1'",
            (_sha("bad"),),
        )
        doctor2 = self.r.doctor()
        self.assertIn("approval_binding", doctor2["issues"])
        self.assertEqual(
            _sha("bad"),
            self.r.db.execute("SELECT content_sha256 FROM approvals WHERE card_id='m1'").fetchone()[0],
        )
        self.assertEqual(gen, self.r.status()["generation"])

        # schema version mismatch reported when tampered after open
        self.r.db.execute("UPDATE schema_meta SET schema_version=1 WHERE singleton=1")
        doctor3 = self.r.doctor()
        self.assertIn("schema_version", doctor3["issues"])
        self.assertEqual(
            1,
            self.r.db.execute("SELECT schema_version FROM schema_meta WHERE singleton=1").fetchone()[0],
        )

    def test_schema_version_mismatch_on_open(self):
        self.r.register("src-1", "Source", idempotency_key="reg")
        self.r.close()
        conn = sqlite3.connect(str(self.db))
        conn.execute("UPDATE schema_meta SET schema_version=1 WHERE singleton=1")
        conn.commit()
        conn.close()
        with self.assertRaises(SchemaMismatch):
            SourceRepository(self.db)
        with self.assertRaises(SchemaMismatch):
            SourceRepository(self.db, initialize=False)
        conn = sqlite3.connect(str(self.db))
        self.assertEqual(1, conn.execute("SELECT schema_version FROM schema_meta").fetchone()[0])
        conn.close()
        missing = Path(self.tmp.name) / "missing.sqlite3"
        with self.assertRaises(NotFound):
            SourceRepository(missing, initialize=False)

    # ------------------------------------------------------------ events
    def test_events_append_only_and_filters(self):
        self.approved_card()
        self.r.rebuild_index(idempotency_key="idx")
        events = self.r.list_events(limit=100)
        types = [e["event_type"] for e in events]
        for expected in (
            "source.register",
            "source.grant",
            "source.version",
            "candidate.create",
            "card.create",
            "approval.approve",
            "index.rebuild",
        ):
            self.assertIn(expected, types)
        self.assertEqual(events, sorted(events, key=lambda e: e["event_seq"]))
        self.assertTrue(all(e["payload"]["actor"] == "local" for e in events))
        only_approve = self.r.list_events(event_type="approval.approve")
        self.assertEqual(["approval.approve"], [e["event_type"] for e in only_approve])
        card_events = self.r.list_events(subject_type="card", subject_id="m1")
        self.assertTrue(any(e["event_type"] == "approval.approve" for e in card_events))
        count = len(events)
        with self.assertRaises(sqlite3.IntegrityError):
            self.r.db.execute("UPDATE events SET payload_json='{}' WHERE event_seq=1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.r.db.execute("DELETE FROM events WHERE event_seq=1")
        self.assertEqual(count, len(self.r.list_events(limit=100)))
        # failed write does not add an event
        with self.assertRaises(Conflict):
            self.r.approve("m1", 1, idempotency_key=self.key("dup"))
        self.assertEqual(count, len(self.r.list_events(limit=100)))
        for bad_limit in (0, -1, "5", True, 100_000):
            with self.assertRaises(InvalidInput):
                self.r.list_events(limit=bad_limit)
        with self.assertRaises(InvalidInput):
            self.r.list_events(subject_id="../x")

    # ------------------------------------------------- evidence chain (P3.d/e/f/i/j)
    def test_candidate_payload_tamper_fails_closed_everywhere(self):
        repo, _sha_before = self.build_approved("p3d.sqlite3")
        try:
            repo.db.execute(
                "UPDATE candidates SET payload_json=? WHERE candidate_id='c1'",
                ('{"summary":"tampered"}',),
            )
            with self.assertRaises(InvariantViolation):
                repo.get_candidate("c1")
            with self.assertRaises(InvariantViolation):
                repo.search_eligible()
            report = repo.search_report()
            self.assertEqual("blocked", report["status"])
            self.assertEqual([], report["cards"])
            self.assertEqual("invariant_violation", report["reason"])
            card = repo.get_card("m1")
            self.assertFalse(card["eligible"])
            self.assertEqual("candidate_invalid", card["reason"])
            doctor = repo.doctor()
            self.assertFalse(doctor["ok"])
            self.assertIn("candidate_digest", doctor["issues"])
            with self.assertRaises(InvariantViolation):
                repo.approve("m1", 1, idempotency_key="reapprove-p3d")
            with self.assertRaises(InvariantViolation):
                repo.revise_card("m1", 1, "c1", _content(title="New"), idempotency_key="rev-p3d")
            self.assertEqual(1, repo.get_card("m1")["current_revision"])
        finally:
            repo.close()

    def test_version_content_sha_tamper_and_approve_rejected(self):
        repo, original_sha = self.build_approved("p3e.sqlite3")
        try:
            new_sha = _sha("changed-content")
            self.assertNotEqual(original_sha, new_sha)
            repo.db.execute(
                "UPDATE source_versions SET content_sha256=? WHERE source_id='src-1' AND version_id='v1'",
                (new_sha,),
            )
            stored_evidence = repo.db.execute(
                "SELECT evidence_sha256 FROM candidate_evidence WHERE candidate_id='c1'"
            ).fetchone()[0]
            self.assertEqual(original_sha, stored_evidence)
            with self.assertRaises(InvariantViolation):
                repo.search_eligible()
            report = repo.search_report()
            self.assertEqual("blocked", report["status"])
            self.assertEqual([], report["cards"])
            self.assertEqual("invariant_violation", report["reason"])
            card = repo.get_card("m1")
            self.assertFalse(card["eligible"])
            self.assertEqual("evidence_invalid", card["reason"])
            doctor = repo.doctor()
            self.assertFalse(doctor["ok"])
            self.assertIn("candidate_evidence", doctor["issues"])
            with self.assertRaises(NMLError):
                repo.revise_card("m1", 1, "c1", _content(title="Rev 2"), idempotency_key="rev-p3e")
            with self.assertRaises(NMLError):
                repo.approve("m1", 2, idempotency_key="app-p3e")
            self.assertEqual(
                0,
                repo.db.execute(
                    "SELECT COUNT(*) FROM approvals WHERE card_id='m1' AND revision=2"
                ).fetchone()[0],
            )
        finally:
            repo.close()

        # P3.j: approve on a fresh card must reject when the evidence chain is
        # already inconsistent.
        repo2, sha2 = self.build_approved("p3j.sqlite3", approved=False)
        try:
            repo2.db.execute(
                "UPDATE source_versions SET content_sha256=? WHERE source_id='src-1' AND version_id='v1'",
                (_sha("other-content"),),
            )
            with self.assertRaises(InvariantViolation):
                repo2.approve("m1", 1, idempotency_key="app-p3j")
            self.assertEqual(
                0, repo2.db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0]
            )
            self.assertEqual(1, repo2.get_card("m1")["current_revision"])
        finally:
            repo2.close()

    def test_candidate_evidence_sha_tamper_and_deletion_fail_closed(self):
        repo, _sha_before = self.build_approved("p3f.sqlite3")
        try:
            repo.db.execute(
                "UPDATE candidate_evidence SET evidence_sha256=? WHERE candidate_id='c1'",
                (_sha("wrong-evidence"),),
            )
            with self.assertRaises(InvariantViolation):
                repo.search_eligible()
            report = repo.search_report()
            self.assertEqual("blocked", report["status"])
            self.assertEqual([], report["cards"])
            self.assertEqual("invariant_violation", report["reason"])
            card = repo.get_card("m1")
            self.assertFalse(card["eligible"])
            self.assertEqual("evidence_invalid", card["reason"])
            doctor = repo.doctor()
            self.assertFalse(doctor["ok"])
            self.assertIn("candidate_evidence", doctor["issues"])
            with self.assertRaises(InvariantViolation):
                repo.approve("m1", 1, idempotency_key="app-p3f")
        finally:
            repo.close()

        repo2, _ = self.build_approved("p3i.sqlite3")
        try:
            self.assertEqual(
                1,
                repo2.db.execute(
                    "SELECT COUNT(*) FROM candidate_evidence WHERE candidate_id='c1'"
                ).fetchone()[0],
            )
            repo2.db.execute("DELETE FROM candidate_evidence WHERE candidate_id='c1'")
            with self.assertRaises(InvariantViolation):
                repo2.search_eligible()
            report = repo2.search_report()
            self.assertEqual("blocked", report["status"])
            self.assertEqual([], report["cards"])
            self.assertEqual("invariant_violation", report["reason"])
            card = repo2.get_card("m1")
            self.assertFalse(card["eligible"])
            self.assertEqual("evidence_invalid", card["reason"])
            with self.assertRaises(InvariantViolation):
                repo2.get_candidate("c1")
            doctor = repo2.doctor()
            self.assertFalse(doctor["ok"])
            self.assertIn("candidate_evidence", doctor["issues"])
            with self.assertRaises(NMLError):
                repo2.revise_card("m1", 1, "c1", _content(title="Rev 2"), idempotency_key="rev-p3i")
        finally:
            repo2.close()

    # ------------------------------------------------------- batch transaction API
    def test_transaction_batch_commit_rollback_and_idempotency(self):
        path = Path(self.tmp.name) / "batch.sqlite3"
        repo = SourceRepository(path)
        other = sqlite3.connect(str(path), timeout=5)
        other.isolation_level = None
        try:
            gen0 = repo.status()["generation"]
            with repo.transaction():
                self.assertTrue(repo.db.in_transaction)
                repo.register("src-b", "Batch", idempotency_key="b-reg")
                repo.grant("src-b", "local", idempotency_key="b-grant")
                sha = _sha("batch")
                repo.version("src-b", "v1", "ref", sha, idempotency_key="b-ver")
                replay = repo.register("src-b", "Batch", idempotency_key="b-reg")
                self.assertIsInstance(replay, dict)
                self.assertFalse(replay["existing"])
                self.assertIsNone(
                    other.execute("SELECT 1 FROM sources WHERE source_id='src-b'").fetchone()
                )
                repo.db.execute(
                    "INSERT INTO migration_runs(migration_id,source_sha256,backup_path,report_json,created_at_ms) "
                    "VALUES('MIG-TEST',?,?,?,1)",
                    (sha, "backup-ref", "{}"),
                )
                self.assertTrue(repo.db.in_transaction)
            self.assertFalse(repo.db.in_transaction)
            self.assertIsNotNone(
                other.execute("SELECT 1 FROM sources WHERE source_id='src-b'").fetchone()
            )
            self.assertIsNotNone(
                other.execute("SELECT 1 FROM migration_runs WHERE migration_id='MIG-TEST'").fetchone()
            )
            self.assertEqual(gen0 + 3, repo.status()["generation"])
            self.assertEqual(
                1, len(repo.list_events(event_type="source.register"))
            )
            self.assertEqual(
                1,
                repo.db.execute(
                    "SELECT COUNT(*) FROM command_dedup WHERE idempotency_key='b-reg'"
                ).fetchone()[0],
            )

            gen1 = repo.status()["generation"]
            events_before = len(repo.list_events(limit=1000))
            with self.assertRaises(RuntimeError):
                with repo.transaction():
                    repo.register("src-roll", "Roll", idempotency_key="roll-reg")
                    repo.db.execute(
                        "INSERT INTO migration_runs(migration_id,source_sha256,backup_path,report_json,created_at_ms) "
                        "VALUES('MIG-ROLL',?,?,?,1)",
                        (sha, "backup-ref", "{}"),
                    )
                    raise RuntimeError("boom")
            self.assertFalse(repo.db.in_transaction)
            self.assertEqual(gen1, repo.status()["generation"])
            self.assertEqual(events_before, len(repo.list_events(limit=1000)))
            self.assertIsNone(
                repo.db.execute("SELECT 1 FROM sources WHERE source_id='src-roll'").fetchone()
            )
            self.assertIsNone(
                repo.db.execute("SELECT 1 FROM migration_runs WHERE migration_id='MIG-ROLL'").fetchone()
            )
            # rolled-back dedup key is reusable
            res = repo.register("src-roll", "Roll", idempotency_key="roll-reg")
            self.assertFalse(res["existing"])

            # A command error caught inside the batch only rolls back that
            # command's savepoint; the batch keeps its single transaction.
            gen2 = repo.status()["generation"]
            with repo.transaction():
                repo.register("src-catch", "Catch", idempotency_key="catch-reg")
                with self.assertRaises(NotFound):
                    repo.grant("missing", "local", idempotency_key="catch-grant")
                repo.register("src-catch2", "Catch2", idempotency_key="catch-reg2")
            self.assertEqual(gen2 + 2, repo.status()["generation"])
            self.assertIsNotNone(
                repo.db.execute("SELECT 1 FROM sources WHERE source_id='src-catch2'").fetchone()
            )

            # nested transaction rolls back only its savepoint on error
            with repo.transaction():
                repo.register("src-n1", "N1", idempotency_key="n1-reg")
                with self.assertRaises(ValueError):
                    with repo.transaction():
                        repo.register("src-n2", "N2", idempotency_key="n2-reg")
                        raise ValueError("inner")
                repo.register("src-n3", "N3", idempotency_key="n3-reg")
            self.assertIsNotNone(
                repo.db.execute("SELECT 1 FROM sources WHERE source_id='src-n1'").fetchone()
            )
            self.assertIsNone(
                repo.db.execute("SELECT 1 FROM sources WHERE source_id='src-n2'").fetchone()
            )
            self.assertIsNotNone(
                repo.db.execute("SELECT 1 FROM sources WHERE source_id='src-n3'").fetchone()
            )
        finally:
            other.close()
            repo.close()

    # ------------------------------------------------- schema_meta fail-closed (P10.3)
    def test_missing_schema_meta_on_populated_db_fails_closed(self):
        path = Path(self.tmp.name) / "p103.sqlite3"
        repo = SourceRepository(path)
        repo.register("src-1", "One", idempotency_key="r1")
        repo.register("src-2", "Two", idempotency_key="r2")
        self.assertEqual(2, repo.status()["generation"])
        self.assertEqual(2, len(repo.list_events()))
        repo.close()

        conn = sqlite3.connect(str(path))
        conn.execute("DROP TABLE schema_meta")
        conn.commit()
        self.assertEqual(2, conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
        self.assertEqual(2, conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        conn.close()

        with self.assertRaises(SchemaMismatch):
            SourceRepository(path, initialize=False)
        with self.assertRaises(SchemaMismatch):
            SourceRepository(path)

        conn = sqlite3.connect(str(path))
        try:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_meta'"
                ).fetchone()
            )
            self.assertEqual(2, conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
            self.assertEqual(2, conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        finally:
            conn.close()

        # A truly empty file / new path still initializes normally.
        empty = Path(self.tmp.name) / "empty.sqlite3"
        empty.touch()
        fresh = SourceRepository(empty)
        try:
            self.assertEqual(0, fresh.status()["generation"])
            # Schema v4 adds source_contents, source_anchors, source_ingest_meta and pipeline_runs.
            self.assertEqual(4, fresh.status()["schema_version"])
        finally:
            fresh.close()

    # ------------------------------------------------- V1.2 R1/R2 ingest/pipeline
    def test_ingested_source_card_evidence_and_fail_closed(self):
        self.setup_source("src-1", None, "Source 1")
        ingested = self.r.ingest_text(
            "src-1", "v-in", "Para A.\n\nPara B.", idempotency_key=self.key("ing")
        )
        self.assertTrue(ingested["raw_retained"])
        self.assertEqual(2, len(ingested["anchors"]))
        cand = self.r.create_candidate(
            "c-in", "src-1", "v-in",
            {"summary": "s", "evidence": [
                {"source_id": "src-1", "version_id": "v-in", "anchor": "p0002"}
            ]},
            idempotency_key=self.key("c"),
        )
        self.assertEqual("p0002", cand["evidence"][0]["locator"])
        self.assertEqual(ingested["content_sha256"], cand["evidence"][0]["evidence_sha256"])
        content = _content(
            source_id="src-1", version_id="v-in",
            evidence=[{"source_id": "src-1", "version_id": "v-in", "anchor": "p0002"}],
        )
        self.r.create_card("m-in", "c-in", content, idempotency_key=self.key("m"))
        self.r.approve("m-in", 1, idempotency_key=self.key("a"))
        self.assertEqual(["m-in"], [c["card_id"] for c in self.r.search_eligible(actor="local")])
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())
        with self.assertRaises(InvalidInput):
            self.r.create_card(
                "m-bad", "c-in",
                _content(
                    source_id="src-1", version_id="v-in",
                    evidence=[{"source_id": "src-1", "version_id": "v-in", "anchor": "p0003"}],
                ),
                idempotency_key=self.key("bad"),
            )

        # Deleting registered anchors makes an ingested version fail closed in
        # queries (it must not silently fall back to metadata-only behaviour).
        self.r.db.execute(
            "DELETE FROM source_anchors WHERE source_id='src-1' AND version_id='v-in'"
        )
        with self.assertRaises(InvariantViolation):
            self.r.search_eligible(actor="local")
        report = self.r.search_report(actor="local")
        self.assertEqual("blocked", report["status"])
        self.assertEqual([], report["cards"])
        self.assertEqual("invariant_violation", report["reason"])
        doctor = self.r.doctor()
        self.assertFalse(doctor["ok"])
        self.assertIn("source_anchors", doctor["issues"])
        with self.assertRaises(InvariantViolation):
            self.r.get_card("m-in")

    def test_ingested_version_text_tamper_blocks_reads_and_writes(self):
        self.setup_source("src-1", None, "Source 1")
        self.r.ingest_text("src-1", "v1", "Alpha\n\nBeta", idempotency_key=self.key("ing"))
        ev = [{"source_id": "src-1", "version_id": "v1", "anchor": "p0001"}]
        self.r.create_candidate(
            "c1", "src-1", "v1", {"evidence": ev}, idempotency_key=self.key("c1")
        )
        content = _content(source_id="src-1", version_id="v1", evidence=ev)
        self.r.create_card("m1", "c1", content, idempotency_key=self.key("m1"))
        self.r.approve("m1", 1, idempotency_key=self.key("a1"))
        self.r.create_candidate(
            "c2", "src-1", "v1", {"evidence": ev}, idempotency_key=self.key("c2")
        )
        self.r.create_card("m2", "c2", content, idempotency_key=self.key("m2"))
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

        # Tamper the retained normalized text while leaving version digest as is.
        self.r.db.execute(
            "UPDATE source_contents SET normalized_text=? "
            "WHERE source_id='src-1' AND version_id='v1'",
            ("Alpha\n\nEVIL",),
        )
        with self.assertRaises(InvariantViolation):
            self.r.search_eligible(actor="local")
        report = self.r.search_report(actor="local")
        self.assertEqual("blocked", report["status"])
        self.assertEqual([], report["cards"])
        self.assertEqual("invariant_violation", report["reason"])
        with self.assertRaises(InvariantViolation):
            self.r.get_card("m1")
        with self.assertRaises(InvariantViolation):
            self.r.approve("m2", 1, idempotency_key=self.key("a2"))
        with self.assertRaises(InvariantViolation):
            self.r.create_candidate(
                "c3", "src-1", "v1", {"summary": "auto"}, idempotency_key=self.key("c3")
            )
        with self.assertRaises(InvariantViolation):
            self.r.create_card("m3", "c1", content, idempotency_key=self.key("m3"))
        with self.assertRaises(InvariantViolation):
            self.r.revise_card("m1", 1, "c1", content, idempotency_key=self.key("r1"))
        with self.assertRaises(InvariantViolation):
            self.r.list_anchors("src-1", "v1")
        with self.assertRaises(InvariantViolation):
            self.r.get_candidate("c1")
        self.assertEqual(
            0,
            self.r.db.execute("SELECT COUNT(*) FROM approvals WHERE card_id='m2'").fetchone()[0],
        )
        self.assertIsNone(
            self.r.db.execute("SELECT 1 FROM candidates WHERE candidate_id='c3'").fetchone()
        )
        self.assertIsNone(
            self.r.db.execute("SELECT 1 FROM material_cards WHERE card_id='m3'").fetchone()
        )
        doctor = self.r.doctor()
        self.assertFalse(doctor["ok"])
        self.assertIn("source_content", doctor["issues"])
        self.assertEqual(
            "Alpha\n\nEVIL",
            self.r.db.execute(
                "SELECT normalized_text FROM source_contents WHERE source_id='src-1' AND version_id='v1'"
            ).fetchone()[0],
        )

    def test_transaction_batch_with_ingest_and_pipeline_run_rollback(self):
        self.setup_source("src-1", None, "Source 1")
        gen0 = self.r.status()["generation"]
        with self.r.transaction():
            self.r.ingest_text("src-1", "v1", "One\n\nTwo", idempotency_key="tx-ing")
            self.r.save_pipeline_run(
                "RUN-tx", "src-1", "v1", "completed", {"ok": True},
                idempotency_key="tx-run",
            )
            self.assertTrue(self.r.db.in_transaction)
            self.assertEqual(2, len(self.r.list_anchors("src-1", "v1")))
            self.assertEqual("RUN-tx", self.r.get_pipeline_run("RUN-tx")["run_id"])
        self.assertFalse(self.r.db.in_transaction)
        self.assertEqual(gen0 + 2, self.r.status()["generation"])
        self.assertEqual(["v1"], [v["version_id"] for v in self.r.list_versions("src-1")])
        self.assertEqual("RUN-tx", self.r.get_pipeline_run("RUN-tx")["run_id"])

        gen1 = self.r.status()["generation"]
        events_before = len(self.r.list_events(limit=1000))
        with self.assertRaises(RuntimeError):
            with self.r.transaction():
                self.r.ingest_text("src-1", "v2", "Rollback\n\ncontent", idempotency_key="tx-ing2")
                self.r.save_pipeline_run(
                    "RUN-roll", "src-1", "v2", "completed", {"ok": True},
                    idempotency_key="tx-run2",
                )
                raise RuntimeError("boom")
        self.assertFalse(self.r.db.in_transaction)
        self.assertEqual(gen1, self.r.status()["generation"])
        self.assertEqual(events_before, len(self.r.list_events(limit=1000)))
        self.assertEqual(["v1"], [v["version_id"] for v in self.r.list_versions("src-1")])
        for table in ("source_contents", "source_anchors", "pipeline_runs"):
            condition = "run_id='RUN-roll'" if table == "pipeline_runs" else "version_id='v2'"
            self.assertIsNone(
                self.r.db.execute(f"SELECT 1 FROM {table} WHERE {condition}").fetchone()
            )
        # Rolled-back dedup keys are reusable.
        retried = self.r.ingest_text("src-1", "v2", "Rollback\n\ncontent", idempotency_key="tx-ing2")
        self.assertFalse(retried["existing"])
        self.assertEqual(2, retried["version_order"])

    def test_schema_v4_initialized_with_new_tables(self):
        self.assertEqual(4, self.r.status()["schema_version"])
        cols = {
            table: [r[1] for r in self.r.db.execute(f"PRAGMA table_info({table})").fetchall()]
            for table in ("source_contents", "source_anchors", "source_ingest_meta", "pipeline_runs")
        }
        self.assertEqual(
            ["source_id", "version_id", "raw_retention", "normalized_text", "normalized_sha256", "created_at_ms"],
            cols["source_contents"],
        )
        self.assertEqual(
            ["source_id", "version_id", "anchor", "paragraph_index", "paragraph_sha256"],
            cols["source_anchors"],
        )
        self.assertEqual(
            ["source_id", "version_id", "ingest_mode", "raw_retention",
             "anchors_manifest_sha256", "created_at_ms"],
            cols["source_ingest_meta"],
        )
        self.assertEqual(
            ["run_id", "source_id", "version_id", "status", "config_sha256",
             "report_json", "report_sha256", "created_at_ms"],
            cols["pipeline_runs"],
        )
        triggers = {
            r[0] for r in self.r.db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            ).fetchall()
        }
        self.assertIn("source_ingest_meta_no_update", triggers)
        self.assertIn("source_ingest_meta_no_delete", triggers)
        self.assertIn("source_ingest_meta_no_replace", triggers)
        self.assertTrue(self.r.doctor()["ok"], self.r.doctor())

    # ------------------------------------------------------- read-only/safety
    def test_read_only_repository_queries(self):
        self.approved_card()
        gen = self.r.status()["generation"]
        self.r.close()
        ro = SourceRepository(self.db, initialize=False)
        try:
            self.assertEqual(gen, ro.status()["generation"])
            self.assertEqual(["m1"], [c["card_id"] for c in ro.search_eligible()])
            self.assertEqual("Title", ro.get_card("m1")["content"]["title"])
            self.assertEqual("filtered", ro.search_report(query="nope")["status"])
            self.assertTrue(ro.doctor()["ok"])
            self.assertEqual("missing", ro.index_status()["state"])
            self.assertEqual(gen, ro.status()["generation"])
            with self.assertRaises(NMLError):
                ro.register("src-x", "Title", idempotency_key="ro-write")
            self.assertEqual(gen, ro.status()["generation"])
        finally:
            ro.close()
        self.r = SourceRepository(self.db)
        self.assertEqual(gen, self.r.status()["generation"])
        self.assertEqual(["m1"], [c["card_id"] for c in self.r.search_eligible()])

    def test_error_messages_are_safe(self):
        self.approved_card(title="SECRET-TITLE-VALUE", mechanism="SECRET-MECHANISM-VALUE")
        self.r.revise_card("m1", 1, "c1", _content(title="New"), idempotency_key="rev")
        with self.assertRaises(Conflict) as caught:
            self.r.approve("m1", 1, idempotency_key=self.key("stale"))
        text = str(caught.exception)
        self.assertNotIn("SECRET", text)
        self.assertNotIn(str(self.db), text)
        self.assertEqual("conflict", caught.exception.code)

        bad_content = _content(type="bogus", title="SECRET-INVALID-TITLE")
        with self.assertRaises(InvalidInput) as caught2:
            self.r.create_card("m-bad", "c1", bad_content, idempotency_key=self.key("bad"))
        self.assertNotIn("SECRET", str(caught2.exception))
        self.assertNotIn(str(self.db), str(caught2.exception))
        self.assertEqual("invalid_input", caught2.exception.code)
        with self.assertRaises(NotFound) as caught3:
            self.r.get_card("SECRET-NOT-FOUND-ID")
        self.assertNotIn("SECRET", str(caught3.exception))


def json_canonical(value):
    import json

    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


if __name__ == "__main__":
    unittest.main()
