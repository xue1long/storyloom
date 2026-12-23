"""NML-PLAN P1 acceptance with synthetic fixtures and simulated local review.

These cases exercise deterministic engineering behavior. Literary quality and
real-world approval require separate validation.
"""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from storyloom.nml_cli import main as cli_main
from storyloom.formal_query import formal_search
from storyloom.pipeline import (
    OfflineFixtureDistillProvider,
    OfflineFixtureExtractProvider,
    run_pipeline,
)
from storyloom.sqlite_source import Conflict, NotFound, SourceRepository, Unauthorized


VERSION_ID = "v1"
ANCHOR = "p0001"
SOURCE_TEXT = "The clerk entered a return date in the ledger, then handed over the parcel."
MECHANISM = "A written deadline turns an informal favor into a shared obligation"


def evidence(source_id):
    return {"source_id": source_id, "version_id": VERSION_ID, "anchor": ANCHOR}


def card_content(source_id, **overrides):
    return {
        "type": "character",
        "title": "Written deadline for an informal favor",
        "tags": ["ledger", "obligation"],
        "mechanism": MECHANISM + " through voluntary reciprocity.",
        "conditions": ["Both participants recognize the ledger."],
        "use_cases": ["Stage a negotiation over when an item will be returned."],
        "limits": ["A forced deadline changes the relationship."],
        "uncertainties": ["Synthetic scenario."],
        "evidence": [evidence(source_id)],
        **overrides,
    }


class ReviewSearchAcceptanceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "acceptance.sqlite3"
        self.repo = SourceRepository(self.db)
        self.addCleanup(self.repo.close)

    def ingest(self, source_id):
        self.repo.register(source_id, f"Synthetic {source_id}", idempotency_key=f"register-{source_id}")
        self.repo.grant(source_id, "local", idempotency_key=f"grant-{source_id}")
        self.repo.ingest_text(source_id, VERSION_ID, SOURCE_TEXT, idempotency_key=f"ingest-{source_id}")

    def draft(self, card_id, source_id, **overrides):
        candidate_id = f"candidate-{card_id}"
        self.repo.create_candidate(
            candidate_id, source_id, VERSION_ID,
            {"summary": f"Synthetic observation for {card_id}", "evidence": [evidence(source_id)]},
            idempotency_key=candidate_id,
        )
        return self.repo.create_card(
            card_id, candidate_id, card_content(source_id, **overrides),
            idempotency_key=f"create-{card_id}",
        )

    def approve_for_test(self, card_id):
        return self.repo.approve(card_id, 1, idempotency_key=f"test-approve-{card_id}")

    def pipeline_cards(self, source_id, *cards):
        extract = OfflineFixtureExtractProvider({"candidates": [{
            "research_perspective": "M02",
            "type": "character",
            "summary": "The clerk records a specific deadline.",
            "observed_facts": ["F1 (E1): The clerk wrote down the return date."],
            "interpretation": "The ledger may give the deadline a visible record.",
            "evidence": [evidence(source_id)],
            "uncertainties": ["The sample gives no history of previous exchanges."],
            "potential_use": ["Show how a character negotiates a favor."],
        }]})
        distill = OfflineFixtureDistillProvider({"cards": list(cards)})
        report = run_pipeline(self.repo, source_id, VERSION_ID, extract, distill)
        self.assertTrue(report["ok"], report)
        self.assertTrue(report["recorded"])
        return report["stages"]["distill"]["items"][0]["cards"]

    def assert_search_ids(self, *expected, **filters):
        results = formal_search(self.db, **filters)
        self.assertEqual("ok" if expected else "no_match", results["status"], results)
        self.assertCountEqual(expected, [card["card_id"] for card in results["cards"]])
        return results["cards"]

    def search_cli(self, *args):
        with redirect_stdout(StringIO()) as out:
            code = cli_main(["--db", str(self.db), "search", *args])
        self.assertEqual(0, code, out.getvalue())
        return json.loads(out.getvalue())

    def test_AT_12_similar_mechanisms_are_flagged_for_comparison_without_merge(self):
        self.ingest("prior-source")
        self.ingest("new-source")
        self.draft("prior-card", "prior-source")
        self.approve_for_test("prior-card")
        before = self.repo.get_card("prior-card")

        different = card_content(
            "new-source",
            title="Written deadline for an enforced favor",
            mechanism=MECHANISM + " through a mandatory penalty.",
        )
        new, = self.pipeline_cards("new-source", different)
        self.assertEqual("created", new["status"], new)
        self.assertNotEqual("prior-card", new["card_id"])
        self.assertEqual(before, self.repo.get_card("prior-card"))
        pending = self.repo.get_card(new["card_id"])
        self.assertEqual(different["mechanism"], pending["content"]["mechanism"])
        self.assertIsNone(pending["approval"])
        self.assert_search_ids("prior-card")
        hints = new.get("near_duplicate_hints", [])
        self.assertEqual(["prior-card"], [hint["card_id"] for hint in hints], new)
        self.assertIn("near_duplicate_existing_card", new["soft_flags"], new)
        self.assertEqual("NEEDS_REVIEW", new["recommendation"])

    def test_AT_14_provider_approval_claim_is_rejected_and_clean_draft_is_isolated(self):
        self.ingest("provider-source")
        clean = card_content("provider-source")
        forged = {**clean, "title": "Forged approval", "status": "approved", "auto_approve": True}
        attack, draft = self.pipeline_cards("provider-source", forged, clean)
        self.assertEqual("rejected", attack["status"], attack)
        self.assertEqual("FAIL", attack["gates"]["G06"])
        self.assertIsNone(attack["card_id"])
        self.assertEqual("created", draft["status"], draft)
        draft_id = draft["card_id"]

        with self.assertRaises(Unauthorized):
            self.repo.approve(draft_id, 1, actor="offline-provider", idempotency_key="provider-approve")
        self.assertIsNone(self.repo.get_card(draft_id)["approval"])
        self.assertEqual([], self.repo.list_events(event_type="approval.approve"))
        self.assert_search_ids()

        approval = self.approve_for_test(draft_id)
        self.assertEqual("local", approval["reviewer"])
        self.assert_search_ids(draft_id)

    def test_AT_15_approved_search_returns_scope_and_evidence_with_filters(self):
        self.ingest("primary")
        self.ingest("secondary")
        self.draft("approved-card", "primary")
        self.draft("draft-card", "primary", title="Draft written deadline")
        self.draft(
            "other-card", "secondary", type="plot", tags=["timing"],
            title="Public countdown for an exchange",
            mechanism="A public countdown lets bystanders react to an approaching handoff.",
        )
        self.assert_search_ids()
        self.approve_for_test("approved-card")
        self.approve_for_test("other-card")
        self.assert_search_ids("approved-card", "other-card")
        self.assert_search_ids("other-card", query="public countdown")
        self.assert_search_ids("approved-card", type="character")
        self.assert_search_ids("other-card", tags=["timing"])
        self.assert_search_ids("other-card", source_id="secondary")
        self.assert_search_ids(query="draft written deadline")

        cli = self.search_cli(
            "--query", "written deadline", "--type", "character",
            "--tag", "ledger", "--source-id", "primary", "--limit", "1",
        )
        self.assertEqual("ok", cli["status"])
        self.assertEqual(["approved-card"], [card["card_id"] for card in cli["cards"]])
        result, = self.assert_search_ids(
            "approved-card", query="written deadline", type="character", tags=["ledger"],
            source_id="primary",
        )
        self.assertEqual("approved", result["status"])
        self.assertEqual(1, result["revision"])
        expected = card_content("primary")
        for field in ("mechanism", "conditions", "use_cases", "limits"):
            self.assertEqual(expected[field], result[field])
        self.assertEqual(1, len(result["evidence"]))
        for field, value in evidence("primary").items():
            self.assertEqual(value, result["evidence"][0][field])
        self.assertIn(ANCHOR, [row["anchor"] for row in self.repo.list_anchors("primary", VERSION_ID)])

    def test_AT_17_rebuild_repairs_derived_index_without_changing_cards_or_approval(self):
        self.ingest("index-source")
        self.draft("indexed-card", "index-source")
        self.approve_for_test("indexed-card")
        self.draft("indexed-draft", "index-source", title="Unapproved ledger entry")
        self.repo.rebuild_index(idempotency_key="build-index")
        self.assertEqual("ok", self.repo.index_status()["state"])
        card_ids = ("indexed-card", "indexed-draft")
        before = {card_id: self.repo.list_card_revisions(card_id) for card_id in card_ids}
        approvals = self.repo.list_events(event_type="approval.approve")
        formal_before = self.assert_search_ids("indexed-card")

        # Inject damage into the derived artifact only. Recovery uses the public API.
        self.repo.db.execute("DELETE FROM search_index WHERE card_id = ?", ("indexed-card",))
        self.assertEqual("corrupt", self.repo.index_status()["state"])
        self.assertEqual(formal_before, self.assert_search_ids("indexed-card"))
        self.assertTrue(self.repo.rebuild_index(idempotency_key="repair-index")["rebuilt"])
        self.assertEqual("ok", self.repo.index_status()["state"])
        self.assertEqual(before, {card_id: self.repo.list_card_revisions(card_id) for card_id in card_ids})
        self.assertEqual(approvals, self.repo.list_events(event_type="approval.approve"))
        self.assertEqual(formal_before, self.assert_search_ids("indexed-card"))
        self.assert_search_ids(query="unapproved ledger entry")

    def test_AT_21_revoked_source_freezes_card_eligibility_and_archive_removes_card(self):
        self.ingest("archive-source")
        self.ingest("revoked-source")
        self.ingest("unrelated-source")
        self.draft("archive-card", "archive-source")
        self.draft("revoked-card", "revoked-source")
        self.draft("pending-card", "revoked-source", title="Pending ledger entry")
        self.draft("unrelated-card", "unrelated-source")
        approved = self.approve_for_test("archive-card")
        self.approve_for_test("revoked-card")
        self.approve_for_test("unrelated-card")
        self.assert_search_ids("archive-card", "revoked-card", "unrelated-card")

        archived = self.repo.archive_card("archive-card", idempotency_key="archive")
        self.assertEqual("archived", archived["lifecycle"])
        self.assertEqual(approved["approval_id"], archived["revoked_approval_id"])
        self.assertEqual(1, self.repo.get_revision("archive-card", 1)["revision"])
        self.assert_search_ids("revoked-card", "unrelated-card")

        change = self.repo.revoke("revoked-source", "local", idempotency_key="revoke")
        self.assertFalse(change["granted"])
        blocked = self.repo.get_card("revoked-card")
        self.assertFalse(blocked["eligible"])
        self.assertEqual("authorization_invalid", blocked["reason"])
        with self.assertRaises(Unauthorized):
            self.approve_for_test("pending-card")
        self.assert_search_ids("unrelated-card")
        self.assert_search_ids(source_id="revoked-source")

        affected = change.get("affected_card_ids", [])
        self.assertCountEqual(
            ["revoked-card", "pending-card"], affected,
            f"The revocation receipt must list the affected cards for review: {change}",
        )

    def test_AT_25_reconcile_lost_acknowledgment_and_rolled_back_write(self):
        self.ingest("retry-source")
        for committed in (False, True):
            with self.subTest(committed=committed):
                card_id = "retry-committed" if committed else "retry-rollback"
                with self.assertRaisesRegex(TimeoutError, "simulated missing acknowledgment"):
                    with self.repo.transaction():
                        self.draft(card_id, "retry-source", title=card_id)
                        self.approve_for_test(card_id)
                        if not committed:
                            raise TimeoutError("simulated missing acknowledgment before commit")
                    raise TimeoutError("simulated missing acknowledgment after commit")

                # Reopen the database and reconcile actual state before reusing the write keys.
                with SourceRepository(self.db, initialize=False) as reader:
                    if committed:
                        persisted = reader.get_card(card_id)
                        self.assertTrue(persisted["eligible"])
                        self.assertEqual(1, persisted["revision"])
                        self.assertEqual(card_id, persisted["approval"]["card_id"])
                    else:
                        with self.assertRaises(NotFound):
                            reader.get_candidate(f"candidate-{card_id}")
                        with self.assertRaises(NotFound):
                            reader.get_card(card_id)
                        self.assertEqual([], reader.list_events(event_type="approval.approve", subject_id=card_id))

                self.draft(card_id, "retry-source", title=card_id)
                approval = self.approve_for_test(card_id)
                if committed:
                    self.assertEqual(persisted, self.repo.get_card(card_id))
                    self.assertEqual(persisted["approval"], approval)
                self.assertEqual([1], [rev["revision"] for rev in self.repo.list_card_revisions(card_id)])
                self.assertEqual(1, len(self.repo.list_events(event_type="approval.approve", subject_id=card_id)))
                self.assertEqual(1, len(self.repo.list_events(event_type="card.create", subject_id=card_id)))
                self.assertEqual(1, len(self.repo.list_events(
                    event_type="candidate.create", subject_id=f"candidate-{card_id}"
                )))

                before = self.repo.get_card(card_id)
                with self.assertRaises(Conflict):
                    self.draft(card_id, "retry-source", title="Changed payload with reused key")
                self.assertEqual(before, self.repo.get_card(card_id))

        self.assert_search_ids("retry-rollback", "retry-committed")
