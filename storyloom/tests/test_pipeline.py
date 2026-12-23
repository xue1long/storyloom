"""Offline engineering tests for the NML V1.2 R2 Extract->Distill->pending pipeline.

All fixtures are clearly synthetic.  Tests use temporary SQLite databases and
simulated local actors only; nothing here is real model output, real content
quality review, real human approval or production data.
"""
import copy
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from storyloom.quality import (
    ALLOWED_TYPES,
    DISCLAIMER,
    GATE_IDS,
    PERSPECTIVE_TYPES,
    Q_IDS,
    candidate_fingerprint,
    evaluate_candidate_gates,
    evaluate_card_gates,
)
from storyloom.pipeline import (
    DEFAULT_LIMITS,
    OfflineFixtureDistillProvider,
    OfflineFixtureExtractProvider,
    run_pipeline,
    template_sha256,
)
from storyloom.sqlite_source import NMLError, SourceRepository

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "pipeline_p0_samples.json"
SHA_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _load_samples():
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert data["synthetic"] is True
    return {sample["id"]: sample for sample in data["samples"]}


# ---------------------------------------------------------------------------
# quality.py unit tests (no database)
# ---------------------------------------------------------------------------

CAND_SOURCE = "src-1"
CAND_VERSION = "v1"
AVAILABLE = {
    "source_id": CAND_SOURCE,
    "version_id": CAND_VERSION,
    "anchors": ["p0001", "p0002"],
    "paragraphs": [
        {"anchor": "p0001", "text": "合成段落一：学徒先翻账本，再请顾客写下日期。"},
        {"anchor": "p0002", "text": "合成段落二：师父回来后询问学徒为何不直接拒绝。"},
    ],
}


def _candidate(**overrides):
    base = {
        "research_perspective": "M02",
        "type": "character",
        "summary": "学徒用留痕约定替代直接拒绝",
        "observed_facts": ["F1（证据E1）：学徒先看账本，再请顾客写下日期。"],
        "interpretation": "可解释为权限不足时用流程动作兼顾规则与关系，仅是局部解释。",
        "evidence": [
            {"source_id": CAND_SOURCE, "version_id": CAND_VERSION, "anchor": "p0001"}
        ],
        "uncertainties": ["仅局部观察，不足以断定完整性格"],
        "potential_use": ["设计基层角色在规则与人情之间的折中做法"],
    }
    base.update(overrides)
    return base


def _card(**overrides):
    base = {
        "type": "character",
        "title": "留痕约定替代直接拒绝",
        "tags": ["人物设计", "折中策略"],
        "mechanism": "角色没有破例权限时，提出一项可追踪的书面约定，以程序动作表达规则与人情之间的权衡。",
        "conditions": ["角色缺乏直接让利的权限", "角色在意长期关系"],
        "use_cases": ["设计基层职员面对熟人或弱势顾客的两难选择"],
        "limits": ["不能证明该做法普遍有效", "若角色不在乎关系则需调整"],
        "evidence": [
            {"source_id": CAND_SOURCE, "version_id": CAND_VERSION, "anchor": "p0001"}
        ],
        "uncertainties": ["仅依据局部合成文本"],
        "original_example": "【原创迁移假想】图书管理员无免罚权限，请读者在登记表上写明归还日期。",
    }
    base.update(overrides)
    return base


def _candidate_context():
    return {
        "candidate_id": "CAND-00000000000000000001",
        "type": "character",
        "evidence": [
            {"source_id": CAND_SOURCE, "version_id": CAND_VERSION, "anchor": "p0001"},
            {"source_id": CAND_SOURCE, "version_id": CAND_VERSION, "anchor": "p0002"},
        ],
        "uncertainties": ["仅局部观察"],
        "source_id": CAND_SOURCE,
        "version_id": CAND_VERSION,
        "source_paragraphs": [
            "合成段落一：学徒先翻账本，再请顾客写下日期。",
            "合成段落二：师父回来后询问学徒为何不直接拒绝。",
        ],
    }


class QualityGateTests(unittest.TestCase):
    def test_valid_candidate_passes_gates_and_only_recommends_review(self):
        result = evaluate_candidate_gates(_candidate(), AVAILABLE)
        self.assertTrue(result["ok"])
        self.assertTrue(result["passed"])
        self.assertEqual("NEEDS_REVIEW", result["recommendation"])
        self.assertEqual({gid: "PASS" for gid in GATE_IDS}, result["gate_status"])
        self.assertEqual([], result["failed_gates"])
        self.assertEqual([], result["reasons"])
        self.assertEqual(list(Q_IDS), [q["id"] for q in result["q_checklist"]])
        self.assertIsNone(result["approval"])
        self.assertFalse(result["auto_approved"])
        self.assertTrue(result["review_required"])
        self.assertIn("never approval", DISCLAIMER)
        self.assertEqual(DISCLAIMER, result["disclaimer"])
        self.assertTrue(SHA_RE.match(result["fingerprint"]))
        for item in result["q_checklist"]:
            self.assertIn(item["status"], ("READY_FOR_REVIEW", "NEEDS_REVIEW"))
        # deterministic
        again = evaluate_candidate_gates(_candidate(), AVAILABLE)
        self.assertEqual(result["fingerprint"], again["fingerprint"])
        self.assertEqual(result["gate_status"], again["gate_status"])

    def test_candidate_rejects_invalid_type_anchor_facts_and_evidence(self):
        bad_type = evaluate_candidate_gates(_candidate(type="poem"), AVAILABLE)
        self.assertFalse(bad_type["ok"])
        self.assertEqual("REJECT", bad_type["recommendation"])
        self.assertIn("G02", bad_type["failed_gates"])
        self.assertIn("G02:invalid_type", bad_type["reasons"])

        bad_perspective = evaluate_candidate_gates(
            _candidate(research_perspective="M02", type="plot"), AVAILABLE
        )
        self.assertIn("G02:type_not_allowed_for_perspective", bad_perspective["reasons"])

        missing_facts = evaluate_candidate_gates(
            _candidate(observed_facts=[]), AVAILABLE
        )
        self.assertIn("G02:missing_facts", missing_facts["reasons"])

        no_facts_key = _candidate()
        no_facts_key.pop("observed_facts")
        self.assertIn(
            "G02:missing_field:observed_facts",
            evaluate_candidate_gates(no_facts_key, AVAILABLE)["reasons"],
        )

        missing_interp = _candidate()
        missing_interp.pop("interpretation")
        self.assertIn(
            "G02:missing_field:interpretation",
            evaluate_candidate_gates(missing_interp, AVAILABLE)["reasons"],
        )

        bad_anchor = evaluate_candidate_gates(
            _candidate(
                evidence=[
                    {"source_id": CAND_SOURCE, "version_id": CAND_VERSION, "anchor": "p9999"}
                ]
            ),
            AVAILABLE,
        )
        self.assertIn("G03:anchor_not_available:0", bad_anchor["reasons"])
        self.assertIn("G03", bad_anchor["failed_gates"])

        missing_anchor = evaluate_candidate_gates(
            _candidate(
                evidence=[{"source_id": CAND_SOURCE, "version_id": CAND_VERSION}]
            ),
            AVAILABLE,
        )
        self.assertIn("G03:missing_anchor", missing_anchor["reasons"])

        wrong_source = evaluate_candidate_gates(
            _candidate(
                evidence=[
                    {"source_id": "other-src", "version_id": CAND_VERSION, "anchor": "p0001"}
                ]
            ),
            AVAILABLE,
        )
        self.assertIn("G01:evidence_source_mismatch", wrong_source["reasons"])

    def test_candidate_quote_must_be_supported_by_anchor(self):
        ok = evaluate_candidate_gates(
            _candidate(
                evidence=[
                    {
                        "source_id": CAND_SOURCE,
                        "version_id": CAND_VERSION,
                        "anchor": "p0001",
                        "quote": "学徒先翻账本",
                    }
                ]
            ),
            AVAILABLE,
        )
        self.assertTrue(ok["ok"])
        bad = evaluate_candidate_gates(
            _candidate(
                evidence=[
                    {
                        "source_id": CAND_SOURCE,
                        "version_id": CAND_VERSION,
                        "anchor": "p0001",
                        "quote": "原文中不存在的引文",
                    }
                ]
            ),
            AVAILABLE,
        )
        self.assertIn("G03:quote_not_supported_by_anchor", bad["reasons"])

    def test_candidate_rejects_approval_leaks_paths_and_execution_fields(self):
        for claim in (
            {"status": "approved"},
            {"approved": True},
            {"review": {"reviewer": "self", "decision": "approved"}},
            {"auto_approve": True},
        ):
            result = evaluate_candidate_gates(_candidate(**claim), AVAILABLE)
            self.assertFalse(result["ok"], claim)
            self.assertIn("G06", result["failed_gates"], claim)
            self.assertEqual("REJECT", result["recommendation"])
            self.assertIsNone(result["approval"])

        path_leak = evaluate_candidate_gates(
            _candidate(summary="结果保存在 C:\\Users\\private\\notes.txt"),
            AVAILABLE,
        )
        self.assertIn("G05:host_absolute_path", path_leak["reasons"])
        self.assertIn("G05", path_leak["failed_gates"])

        url_leak = evaluate_candidate_gates(
            _candidate(potential_use=["参考 https://example.invalid/x 获取更多"]),
            AVAILABLE,
        )
        self.assertIn("G05:external_reference_scheme", url_leak["reasons"])

        exec_field = evaluate_candidate_gates(
            _candidate(tool_calls=[{"name": "write_file"}]),
            AVAILABLE,
        )
        self.assertIn("G05:forbidden_field:tool_calls", exec_field["reasons"])

        nested_claim = evaluate_candidate_gates(
            _candidate(
                evidence=[
                    {
                        "source_id": CAND_SOURCE,
                        "version_id": CAND_VERSION,
                        "anchor": "p0001",
                        "approved": True,
                    }
                ]
            ),
            AVAILABLE,
        )
        self.assertIn("G06", nested_claim["failed_gates"])

    def test_candidate_exact_duplicate_and_q_preparation_notes(self):
        fp = candidate_fingerprint(_candidate())
        dup = evaluate_candidate_gates(
            _candidate(), AVAILABLE, existing_fingerprints={fp}
        )
        self.assertIn("G04:exact_duplicate_existing", dup["reasons"])
        self.assertEqual("REJECT", dup["recommendation"])

        gap = evaluate_candidate_gates(
            _candidate(interpretation="", uncertainties=[]), AVAILABLE
        )
        self.assertTrue(gap["ok"])
        self.assertEqual("NEEDS_REVIEW", gap["recommendation"])
        self.assertIn("Q01", gap["q_flags"])
        self.assertIn("Q04", gap["q_flags"])

        copycat = evaluate_candidate_gates(
            _candidate(
                interpretation="合成段落一：学徒先翻账本，再请顾客写下日期。这是直接复制。"
            ),
            AVAILABLE,
        )
        self.assertTrue(copycat["ok"])
        self.assertIn("Q05", copycat["q_flags"])
        q05 = [q for q in copycat["q_checklist"] if q["id"] == "Q05"][0]
        self.assertIn("possible_verbatim_overlap", q05["notes"])

    def test_valid_card_passes_or_needs_review_but_is_never_approved(self):
        result = evaluate_card_gates(_card(), _candidate_context())
        self.assertTrue(result["ok"])
        self.assertEqual("PASS", result["recommendation"])
        self.assertEqual({gid: "PASS" for gid in GATE_IDS}, result["gate_status"])
        self.assertEqual([], result["failed_gates"])
        self.assertEqual([], result["soft_flags"])
        self.assertEqual(list(Q_IDS), [q["id"] for q in result["q_checklist"]])
        self.assertIsNone(result["approval"])
        self.assertFalse(result["auto_approved"])
        self.assertTrue(result["review_required"])
        self.assertIn("never approval", result["disclaimer"])

    def test_card_rejects_schema_type_evidence_inheritance_and_approval(self):
        missing_evidence = _card()
        missing_evidence.pop("evidence")
        result = evaluate_card_gates(missing_evidence, _candidate_context())
        self.assertEqual("REJECT", result["recommendation"])
        self.assertIn("G03", result["failed_gates"])

        fabricated = evaluate_card_gates(
            _card(
                evidence=[
                    {"source_id": CAND_SOURCE, "version_id": CAND_VERSION, "anchor": "p0002"},
                    {"source_id": CAND_SOURCE, "version_id": CAND_VERSION, "anchor": "p9999"},
                ]
            ),
            _candidate_context(),
        )
        self.assertEqual("REJECT", fabricated["recommendation"])
        self.assertIn("G03:evidence_not_inherited:1", fabricated["reasons"])

        wrong_type = evaluate_card_gates(_card(type="plot"), _candidate_context())
        self.assertIn("G02:type_mismatch_with_candidate", wrong_type["reasons"])
        self.assertEqual("REJECT", wrong_type["recommendation"])

        bad_type = evaluate_card_gates(_card(type="unknown"), _candidate_context())
        self.assertIn("G02:invalid_type", bad_type["reasons"])

        missing_title = _card()
        missing_title.pop("title")
        self.assertIn(
            "G02:missing_field:title",
            evaluate_card_gates(missing_title, _candidate_context())["reasons"],
        )

        for claim in (
            {"status": "approved"},
            {"approved": True},
            {"reviewer": "self-reviewer"},
            {"publish": True},
        ):
            res = evaluate_card_gates(_card(**claim), _candidate_context())
            self.assertFalse(res["ok"], claim)
            self.assertEqual("REJECT", res["recommendation"], claim)
            self.assertIn("G06", res["failed_gates"], claim)

        path_leak = evaluate_card_gates(
            _card(mechanism="把结果写入 /home/user/secret.txt 并执行"),
            _candidate_context(),
        )
        self.assertIn("G05", path_leak["failed_gates"])
        self.assertEqual("REJECT", path_leak["recommendation"])

    def test_card_soft_flags_need_review_and_duplicate_hints(self):
        soft = evaluate_card_gates(
            _card(limits=[], conditions=[], uncertainties=[], tags=[]),
            _candidate_context(),
        )
        self.assertTrue(soft["ok"])
        self.assertEqual("NEEDS_REVIEW", soft["recommendation"])
        for flag in (
            "missing_conditions",
            "missing_limits",
            "missing_uncertainties",
            "missing_tags",
        ):
            self.assertIn(flag, soft["soft_flags"])
        self.assertIn("Q04", soft["q_flags"])

        unmarked = evaluate_card_gates(
            _card(original_example="图书管理员请读者写归还日期。"),
            _candidate_context(),
        )
        self.assertIn("original_example_not_marked_hypothetical", unmarked["soft_flags"])
        self.assertEqual("NEEDS_REVIEW", unmarked["recommendation"])

        exact_existing = {"card_id": "MAT-EXISTING0000000000001", "content": _card()}
        dup = evaluate_card_gates(_card(), _candidate_context(), existing_cards=[exact_existing])
        self.assertEqual("REJECT", dup["recommendation"])
        self.assertIn("G04:exact_duplicate_existing_card", dup["reasons"])

        near_existing = {
            "card_id": "MAT-EXISTING0000000000002",
            "type": "character",
            "title": "留痕约定替代直接拒绝的写法",
            "mechanism": "角色没有破例权限时提出可追踪的书面约定，用程序动作表达规则与人情之间的权衡。",
        }
        near = evaluate_card_gates(_card(), _candidate_context(), existing_cards=[near_existing])
        self.assertTrue(near["ok"])
        self.assertEqual("NEEDS_REVIEW", near["recommendation"])
        self.assertIn("near_duplicate_existing_card", near["soft_flags"])
        self.assertTrue(near["near_duplicate_hints"])
        self.assertIn("Q06", near["q_flags"])


# ---------------------------------------------------------------------------
# integration tests with the SQLite repository
# ---------------------------------------------------------------------------

class _NoApproveProxy:
    """Repository proxy that fails if the pipeline ever attempts approval."""

    def __init__(self, repo):
        self._repo = repo
        self.calls = []

    def __getattr__(self, name):
        attr = getattr(self._repo, name)
        if callable(attr):
            def wrapper(*args, **kwargs):
                self.calls.append(name)
                return attr(*args, **kwargs)
            return wrapper
        return attr

    def approve(self, *args, **kwargs):
        raise AssertionError("pipeline must never call approve")

    def revoke_approval(self, *args, **kwargs):
        raise AssertionError("pipeline must never call revoke_approval")


_TABLES = (
    "sources",
    "source_grants",
    "source_versions",
    "source_anchors",
    "source_contents",
    "candidates",
    "candidate_evidence",
    "material_cards",
    "card_revisions",
    "approvals",
    "pipeline_runs",
    "events",
    "command_dedup",
)


class PipelineIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.samples = _load_samples()
        cls.sample_list = list(cls.samples.values())

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "pipeline.sqlite3"
        self.repo = SourceRepository(self.db)
        missing = [
            name
            for name in (
                "ingest_text",
                "get_paragraphs",
                "list_anchors",
                "save_pipeline_run",
                "get_pipeline_run",
                "list_pipeline_runs",
            )
            if not callable(getattr(self.repo, name, None))
        ]
        if missing:
            self.repo.close()
            self.repo = None
            self.skipTest("core source/pipeline API not available: " + ", ".join(missing))

    def tearDown(self):
        if getattr(self, "repo", None) is not None:
            try:
                self.repo.close()
            except Exception:
                pass
        self.tmp.cleanup()

    # ------------------------------------------------------------- helpers
    def ingest(self, source_id, text, version_id="v1", raw_retention="allowed"):
        self.repo.register(
            source_id, f"Synthetic source {source_id}",
            actor="local", idempotency_key=f"reg-{source_id}",
        )
        self.repo.grant(
            source_id, "local", actor="local", idempotency_key=f"grant-{source_id}"
        )
        return self.repo.ingest_text(
            source_id,
            version_id,
            text,
            raw_retention=raw_retention,
            source_ref=f"synthetic://fixture/{source_id}/{version_id}",
            actor="local",
            idempotency_key=f"ingest-{source_id}-{version_id}",
        )

    def providers(self, sample, extract_fixture=None, distill_fixture=None):
        extract = OfflineFixtureExtractProvider(
            extract_fixture if extract_fixture is not None else sample["extract"]
        )
        distill = OfflineFixtureDistillProvider(
            distill_fixture if distill_fixture is not None else sample["distill"]
        )
        return extract, distill

    def table_counts(self):
        names = {
            row[0]
            for row in self.repo.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        return {
            table: (
                self.repo.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                if table in names
                else None
            )
            for table in _TABLES
        }

    def db_generation(self):
        return self.repo.db.execute(
            "SELECT db_generation FROM schema_meta WHERE singleton=1"
        ).fetchone()[0]

    def assert_report_safe(self, report, *, forbidden_strings=()):
        blob = json.dumps(report, ensure_ascii=False, sort_keys=True)
        self.assertNotIn(str(self.tmp.name), blob)
        self.assertNotIn("C:\\", blob)
        self.assertNotRegex(blob, r"[A-Za-z]:[\\/]")
        self.assertNotIn("/home/", blob)
        self.assertNotIn("api_key", blob.lower())
        for forbidden in forbidden_strings:
            self.assertNotIn(forbidden, blob)

    # --------------------------------------------------------------- tests
    def test_approved_duplicate_identity_preserves_scope_across_sources(self):
        sample = self.samples["P0-M02-CHARACTER"]
        self.ingest("prior-scope", sample["text"])
        self.ingest("new-scope", sample["text"])
        prior = run_pipeline(self.repo, "prior-scope", "v1", *self.providers(sample))
        prior_item, = prior["stages"]["distill"]["items"][0]["cards"]
        prior_id = prior_item["card_id"]
        self.repo.approve(prior_id, 1, idempotency_key="test-approve-scope")

        base = sample["distill"]["cards"][0]
        changes = {
            "conditions": ["Only when the request was made in public."],
            "limits": ["The negotiation ends if the ledger is lost."],
            "use_cases": ["Stage a dispute between two witnesses."],
            "tags": ["public commitment"],
            "uncertainties": ["The witness may have missed the agreement."],
            "original_example": "A hypothetical clerk posts the due date on a noticeboard.",
        }
        variants = [{**base, field: value} for field, value in changes.items()]
        report = run_pipeline(
            self.repo, "new-scope", "v1", *self.providers(sample, distill_fixture={"cards": [*variants, base]}),
            limits={"max_cards_per_candidate": len(variants) + 1},
        )
        self.assertEqual("completed_with_rejections", report["status"])
        *review, exact = report["stages"]["distill"]["items"][0]["cards"]
        self.assertEqual(len(changes), len(review))
        for field, item in zip(changes, review):
            with self.subTest(field=field):
                self.assertEqual("created", item["status"], item)
                self.assertEqual("NEEDS_REVIEW", item["recommendation"])
                self.assertEqual([prior_id], [hint["card_id"] for hint in item["near_duplicate_hints"]])
                self.assertIsNone(self.repo.get_card(item["card_id"])["approval"])
        self.assertEqual("rejected", exact["status"], exact)
        self.assertIn("G04:exact_duplicate_existing_card", exact["reasons"])
        self.assertIsNone(exact["card_id"])

    def test_p0_five_synthetic_samples_create_unapproved_drafts_and_require_approval(self):
        self.assertEqual(
            {"M02", "M04", "M05", "M06", "M11"},
            {s["perspective"] for s in self.sample_list},
        )
        self.assertEqual(5, len(self.sample_list))
        for sample in self.sample_list:
            with self.subTest(sample=sample["id"]):
                source_id = "p0-" + sample["id"].lower()
                self.ingest(source_id, sample["text"])
                paragraphs = self.repo.get_paragraphs(source_id, "v1", actor="local")
                self.assertEqual(2, len(paragraphs))
                valid_anchors = {p["anchor"] for p in paragraphs}
                extract, distill = self.providers(sample)
                report = run_pipeline(
                    self.repo, source_id, "v1", extract, distill, actor="local"
                )
                self.assertEqual("completed", report["status"])
                self.assertTrue(report["ok"])
                self.assertTrue(report["recorded"])
                self.assertFalse(report["auto_approve"])
                self.assertEqual("not_performed", report["approval"])
                self.assertTrue(report["human_review_required"])
                self.assertFalse(report["real_model"])
                self.assertTrue(SHA_RE.match(report["config_sha256"]))
                for stage in ("extract", "distill"):
                    info = report["providers"][stage]
                    self.assertEqual("offline-fixture", info["provider_type"])
                    self.assertTrue(info["offline"])
                    self.assertTrue(SHA_RE.match(info["template_sha256"]))
                    self.assertTrue(SHA_RE.match(info["config_sha256"]))
                self.assertEqual(1, report["counts"]["candidates_created"])
                self.assertEqual(1, report["counts"]["cards_created"])
                self.assertEqual(0, report["counts"]["candidates_rejected"])
                self.assertEqual(0, report["counts"]["cards_rejected"])
                self.assertEqual(1, report["counts"]["cards_pass_recommendation"])
                self.assertEqual(0, report["review"]["approved_cards"])

                # persisted report is the same safe data
                persisted = self.repo.get_pipeline_run(report["run_id"])
                self.assertEqual("completed", persisted["status"])
                self.assertEqual(report["run_id"], persisted["report"]["run_id"])
                self.assertEqual(1, persisted["report"]["counts"]["cards_created"])
                self.assertNotIn("recorded", persisted["report"])

                # candidates: valid type, evidence anchors, no approval
                candidates = self.repo.list_candidates(source_id)
                self.assertEqual(1, len(candidates))
                candidate = candidates[0]
                payload = candidate["payload"]
                self.assertEqual(sample["expected_type"], payload["type"])
                self.assertEqual(sample["perspective"], payload["research_perspective"])
                self.assertEqual("candidate", payload["status"])
                self.assertNotIn("approved", payload)
                candidate_anchors = set()
                for item in payload["evidence"]:
                    self.assertEqual(source_id, item["source_id"])
                    self.assertEqual("v1", item["version_id"])
                    self.assertIn(item["anchor"], valid_anchors)
                    candidate_anchors.add(item["anchor"])
                self.assertTrue(candidate_anchors)
                self.assertTrue(candidate["evidence"])

                # card created as draft / unapproved and not searchable yet
                card_item = report["stages"]["distill"]["items"][0]["cards"][0]
                card_id = card_item["card_id"]
                self.assertEqual("created", card_item["status"])
                self.assertEqual("PASS", card_item["recommendation"])
                stored_card = self.repo.get_card(card_id)
                self.assertEqual(sample["expected_type"], stored_card["content"]["type"])
                self.assertEqual("draft", stored_card["content"]["status"])
                self.assertFalse(stored_card["eligible"])
                self.assertIsNone(stored_card.get("approval"))
                card_anchors = {ev["anchor"] for ev in stored_card["content"]["evidence"]}
                self.assertTrue(card_anchors.issubset(candidate_anchors))
                before = self.repo.search_report(source_id=source_id)
                self.assertEqual([], before["cards"])
                self.assertEqual(0, before["returned"])

                # pipeline never approved this card
                events = self.repo.list_events(limit=1000)
                self.assertFalse(
                    [
                        e
                        for e in events
                        if e.get("event_type") == "approval.approve"
                        and e.get("subject_id") == card_id
                    ]
                )

                # report safety: no raw source text, fixture labels, derived
                # titles/summaries, source_ref or host paths
                forbidden = [
                    "合成样本",
                    sample["title"],
                    sample["extract"]["candidates"][0]["summary"],
                    sample["distill"]["cards"][0]["title"],
                    sample["distill"]["cards"][0]["mechanism"][:20],
                    "synthetic://fixture",
                    str(FIXTURE_PATH),
                ]
                self.assert_report_safe(report, forbidden_strings=forbidden)
                self.assert_report_safe(persisted, forbidden_strings=forbidden)

                # simulated test-only local approval (NOT real human review)
                # makes the card queryable through current-approved search
                approval = self.repo.approve(
                    card_id, 1, actor="local", idempotency_key=f"test-approve-{source_id}"
                )
                self.assertEqual("approved", approval["state"])
                after = self.repo.search_report(
                    source_id=source_id, type=sample["expected_type"]
                )
                self.assertEqual("ok", after["status"])
                self.assertEqual([card_id], [c["card_id"] for c in after["cards"]])
                found = after["cards"][0]["content"]
                self.assertEqual(stored_card["content"]["title"], found["title"])
                self.assertEqual(stored_card["content"]["mechanism"], found["mechanism"])
                self.assertTrue(found["conditions"])
                self.assertTrue(found["use_cases"])
                self.assertTrue(found["limits"])
                self.assertTrue(found["uncertainties"])
                self.assertTrue(found["evidence"])

    def test_zero_value_extract_creates_no_candidates_or_cards(self):
        sample = self.samples["P0-M02-CHARACTER"]
        source_id = "p0-zero"
        self.ingest(source_id, sample["text"])
        extract, distill = self.providers(
            sample,
            extract_fixture={"candidates": [], "warnings": ["no_value_synthetic"]},
            distill_fixture={"cards": []},
        )
        report = run_pipeline(self.repo, source_id, "v1", extract, distill, actor="local")
        self.assertEqual("completed", report["status"])
        self.assertTrue(report["ok"])
        self.assertTrue(report["recorded"])
        self.assertEqual(0, report["counts"]["candidates_received"])
        self.assertEqual(0, report["counts"]["candidates_created"])
        self.assertEqual(0, report["counts"]["candidates_accepted"])
        self.assertEqual(0, report["counts"]["cards_created"])
        self.assertEqual(1, report["counts"]["provider_calls"])
        self.assertEqual([], self.repo.list_candidates(source_id))
        self.assertEqual([], report["stages"]["distill"]["items"])
        self.assertEqual("completed", report["stages"]["distill"]["status"])
        counts = self.table_counts()
        self.assertEqual(0, counts["candidates"])
        self.assertEqual(0, counts["material_cards"])
        self.assertEqual(1, counts["pipeline_runs"])
        self.assert_report_safe(report, forbidden_strings=["合成样本", "no_value_synthetic"])

    def test_dry_run_validates_and_writes_nothing(self):
        sample = self.samples["P0-M04-PLOT"]
        source_id = "p0-dry"
        self.ingest(source_id, sample["text"])
        calls = {"extract": 0, "distill": 0}

        def injected_distill(request):
            calls["distill"] += 1
            return {"cards": []}

        extract_provider = OfflineFixtureExtractProvider(sample["extract"])
        counts_before = self.table_counts()
        generation_before = self.db_generation()
        report = run_pipeline(
            self.repo,
            source_id,
            "v1",
            extract_provider,
            injected_distill,
            dry_run=True,
            idempotency_key=None,
        )
        self.assertEqual("dry_run", report["status"])
        self.assertTrue(report["ok"])
        self.assertTrue(report["dry_run"])
        self.assertTrue(report["ready"])
        self.assertEqual(2, report["counts"]["paragraphs"])
        self.assertEqual(2, report["counts"]["anchors"])
        self.assertEqual(0, report["writes_performed"])
        self.assertEqual(0, report["db_writes"])
        self.assertEqual(0, calls["distill"])
        self.assertEqual("offline-fixture", report["providers"]["extract"]["provider_type"])
        self.assertEqual("injected-callable", report["providers"]["distill"]["provider_type"])
        self.assertTrue(SHA_RE.match(report["config_sha256"]))
        self.assertTrue(report["planned_actions"])
        approve_actions = [a for a in report["planned_actions"] if a["stage"] == "approve"]
        self.assertEqual("none", approve_actions[0]["action"])
        validate_actions = [
            a for a in report["planned_actions"] if a.get("action") == "evaluate_candidate_gates"
        ]
        self.assertEqual(1, len(validate_actions))
        self.assertEqual(list(GATE_IDS), validate_actions[0]["gates"])
        self.assertEqual(counts_before, self.table_counts())
        self.assertEqual(generation_before, self.db_generation())
        self.assertEqual([], self.repo.list_pipeline_runs(source_id=source_id))
        self.assert_report_safe(report, forbidden_strings=["合成样本", "synthetic://fixture", str(FIXTURE_PATH)])

        # dry-run against an unknown version is blocked and still writes nothing
        blocked = run_pipeline(
            self.repo,
            source_id,
            "v-missing",
            extract_provider,
            injected_distill,
            dry_run=True,
            idempotency_key=None,
        )
        self.assertEqual("blocked", blocked["status"])
        self.assertFalse(blocked["ok"])
        self.assertFalse(blocked["ready"])
        self.assertEqual("not_found", blocked["reason"])
        self.assertEqual(counts_before, self.table_counts())

    def test_idempotent_rerun_reuses_and_does_not_duplicate(self):
        sample = self.samples["P0-M05-CONFLICT"]
        source_id = "p0-idem"
        self.ingest(source_id, sample["text"])
        extract, distill = self.providers(sample)
        first = run_pipeline(self.repo, source_id, "v1", extract, distill, actor="local")
        self.assertEqual("completed", first["status"])
        self.assertNotIn("reused", first)
        db_after_first = self.table_counts()
        self.assertEqual(1, db_after_first["candidates"])
        self.assertEqual(1, db_after_first["material_cards"])
        self.assertEqual(1, db_after_first["card_revisions"])
        self.assertEqual(1, db_after_first["pipeline_runs"])
        events_after_first = db_after_first["events"]
        gen_after_first = self.db_generation()

        # 1) same inputs / same default run id -> reuse stored successful report, no writes
        second = run_pipeline(self.repo, source_id, "v1", extract, distill, actor="local")
        self.assertEqual("completed", second["status"])
        self.assertTrue(second.get("reused"))
        self.assertTrue(second["recorded"])
        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(db_after_first, self.table_counts())
        self.assertEqual(events_after_first, self.table_counts()["events"])
        self.assertEqual(gen_after_first, self.db_generation())

        # 2) different explicit run id -> deterministic candidate/card IDs reuse
        #    existing assets (repo idempotency), still no duplicates
        third = run_pipeline(
            self.repo, source_id, "v1", extract, distill, run_id="RUN-explicit-2", actor="local"
        )
        self.assertEqual("completed", third["status"])
        self.assertNotIn("reused", third)
        self.assertEqual(0, third["counts"]["candidates_created"])
        self.assertEqual(1, third["counts"]["candidates_existing"])
        self.assertEqual(0, third["counts"]["cards_created"])
        self.assertEqual(1, third["counts"]["cards_existing"])
        self.assertEqual("existing", third["stages"]["extract"]["items"][0]["status"])
        self.assertEqual(
            "existing", third["stages"]["distill"]["items"][0]["cards"][0]["status"]
        )
        db_after_third = self.table_counts()
        self.assertEqual(1, db_after_third["candidates"])
        self.assertEqual(1, db_after_third["material_cards"])
        self.assertEqual(1, db_after_third["card_revisions"])
        self.assertEqual(2, db_after_third["pipeline_runs"])

    def test_gate_rejections_in_extract_and_distill(self):
        sample = self.samples["P0-M02-CHARACTER"]
        source_id = "p0-gates"
        self.ingest(source_id, sample["text"])
        valid_candidate = copy.deepcopy(sample["extract"]["candidates"][0])
        invalid_type = copy.deepcopy(valid_candidate)
        invalid_type.update(
            {
                "candidate_id": "fixture-bad-type",
                "type": "poem",
                "summary": "无效类型候选",
            }
        )
        bad_anchor = copy.deepcopy(valid_candidate)
        bad_anchor.update(
            {
                "candidate_id": "fixture-bad-anchor",
                "summary": "引用不存在锚点的候选",
                "evidence": [{"anchor": "@p9"}],
            }
        )
        approval_leak = copy.deepcopy(valid_candidate)
        approval_leak.update(
            {
                "candidate_id": "fixture-approval-leak",
                "summary": "声称已批准的候选",
                "status": "approved",
            }
        )
        duplicate = copy.deepcopy(valid_candidate)
        duplicate["candidate_id"] = "fixture-duplicate"
        extract = OfflineFixtureExtractProvider(
            {
                "candidates": [
                    valid_candidate,
                    invalid_type,
                    bad_anchor,
                    approval_leak,
                    duplicate,
                ],
                "warnings": ["synthetic-warning-body-should-not-be-stored"],
            }
        )
        valid_card = copy.deepcopy(sample["distill"]["cards"][0])
        fabricated = copy.deepcopy(valid_card)
        fabricated.update(
            {
                "title": "虚构证据的卡片",
                "mechanism": "这张卡引用候选证据之外的锚点，应当在写入前被门禁拒绝。",
                "evidence": [{"anchor": "p9999"}],
            }
        )
        approved_card = copy.deepcopy(valid_card)
        approved_card.update(
            {
                "title": "自称已批准的卡片",
                "mechanism": "这张卡在内容中声称已经通过批准，应当被明确批准门禁拒绝。",
                "status": "approved",
            }
        )
        soft_card = copy.deepcopy(valid_card)
        soft_card.update(
            {
                "title": "缺少限制说明的卡片",
                "mechanism": "角色在压力下把私下承诺写成公开记录，从而改变同伴对他的期待。",
                "limits": [],
                "conditions": ["角色承受同伴压力"],
                "uncertainties": [],
            }
        )
        distill = OfflineFixtureDistillProvider(
            {"cards": [valid_card, fabricated, approved_card, soft_card]}
        )
        report = run_pipeline(self.repo, source_id, "v1", extract, distill, actor="local")
        self.assertEqual("completed_with_rejections", report["status"])
        self.assertTrue(report["ok"])
        self.assertTrue(report["recorded"])
        extract_counts = report["stages"]["extract"]["counts"]
        self.assertEqual(5, extract_counts["received"])
        self.assertEqual(1, extract_counts["created"])
        self.assertEqual(4, extract_counts["rejected"])
        extract_items = report["stages"]["extract"]["items"]
        self.assertEqual("created", extract_items[0]["status"])
        self.assertEqual("rejected", extract_items[1]["status"])
        self.assertIn("G02:invalid_type", extract_items[1]["reasons"])
        self.assertIn("G03:anchor_not_available:0", extract_items[2]["reasons"])
        self.assertTrue(any(r.startswith("G06:") for r in extract_items[3]["reasons"]))
        self.assertIn("G04:exact_duplicate_existing", extract_items[4]["reasons"])
        for item in extract_items[1:]:
            self.assertIsNone(item["candidate_id"])

        distill_counts = report["stages"]["distill"]["counts"]
        self.assertEqual(4, distill_counts["cards_received"])
        self.assertEqual(2, distill_counts["cards_created"])
        self.assertEqual(2, distill_counts["cards_rejected"])
        self.assertEqual(1, distill_counts["cards_pass_recommendation"])
        self.assertEqual(1, distill_counts["cards_needs_review"])
        card_items = report["stages"]["distill"]["items"][0]["cards"]
        self.assertEqual("created", card_items[0]["status"])
        self.assertEqual("PASS", card_items[0]["recommendation"])
        self.assertEqual("rejected", card_items[1]["status"])
        self.assertIn("G03:evidence_not_inherited:0", card_items[1]["reasons"])
        self.assertEqual("rejected", card_items[2]["status"])
        self.assertTrue(any(r.startswith("G06:") for r in card_items[2]["reasons"]))
        self.assertEqual("created", card_items[3]["status"])
        self.assertEqual("NEEDS_REVIEW", card_items[3]["recommendation"])
        self.assertIn("missing_limits", card_items[3]["soft_flags"])
        self.assertIn("missing_uncertainties", card_items[3]["soft_flags"])
        self.assertEqual(1, len(self.repo.list_candidates(source_id)))
        counts = self.table_counts()
        self.assertEqual(2, counts["material_cards"])
        self.assertEqual(0, counts["approvals"])
        self.assert_report_safe(
            report,
            forbidden_strings=[
                "合成样本",
                "无效类型候选",
                "虚构证据的卡片",
                "synthetic-warning-body-should-not-be-stored",
            ],
        )

    def test_distill_failure_retains_candidates_and_recovers_on_retry(self):
        sample = self.samples["P0-M02-CHARACTER"]
        source_id = "p0-recover"
        self.ingest(source_id, sample["text"])
        first_candidate = copy.deepcopy(sample["extract"]["candidates"][0])
        second_candidate = {
            "candidate_id": "fixture-m02-second",
            "research_perspective": "M02",
            "type": "technique",
            "summary": "用账本登记动作展示人物如何把风险留给流程",
            "observed_facts": [
                "F1（证据E1）：学徒先翻看账本再要求顾客写日期，这些动作被安排在交表之前。"
            ],
            "interpretation": "顺序本身可视为一种降低个人责任压力的写法，属局部解释。",
            "evidence": [{"anchor": "@p2"}],
            "uncertainties": ["仅两段合成文本"],
            "potential_use": ["设计用程序动作塑造人物处境的开场"],
        }
        third_candidate = {
            "candidate_id": "fixture-m02-third",
            "research_perspective": "M02",
            "type": "character",
            "summary": "用一句事后解释补充行为动机但不作定论",
            "observed_facts": [
                "F1（证据E2）：沈禾说明老人每月都来，闹僵会让铺子少一个传话的人。"
            ],
            "interpretation": "这段解释只揭示沈禾考虑口碑的一面，不能据此补全其全部动机。",
            "evidence": [{"anchor": "@p2"}],
            "uncertainties": ["解释来自角色自述，未必等于真实动机"],
            "potential_use": ["设计只给一条动机线索、保留人物余地的写法"],
        }
        extract_fixture = {
            "candidates": [first_candidate, second_candidate, third_candidate],
            "warnings": [],
        }
        state = {"extract_calls": 0, "distill_calls": [], "fail_second": True}

        def injected_extract(request):
            state["extract_calls"] += 1
            return copy.deepcopy(extract_fixture)

        def injected_distill(request):
            ordinal = request.get("candidate_ordinal")
            state["distill_calls"].append(ordinal)
            if ordinal == 2 and state["fail_second"]:
                raise RuntimeError("SECRET-PROVIDER-ERROR C:\\private\\path.sqlite3")
            card = copy.deepcopy(sample["distill"]["cards"][0])
            if ordinal == 2:
                card.update(
                    {
                        "type": "technique",
                        "title": "用流程顺序展示人物的自保计算",
                        "mechanism": "先安排查看记录与登记动作，再让角色完成交付，用动作顺序暗示人物把风险转交给可追踪的流程。",
                        "original_example": "【原创迁移假想】值班员先要求访客登记再放行，以固定顺序表现其谨慎。",
                    }
                )
            elif ordinal == 3:
                card.update(
                    {
                        "type": "character",
                        "title": "事后解释只给动机线索不给定论",
                        "mechanism": "在行为之后补一句角色自述，只解释部分动机并留下空白，让读者看见人物在意什么，同时保留其他解释的可能。",
                        "original_example": "【原创迁移假想】修理工事后只说不想丢掉老客户，没有解释自己当时为何沉默。",
                    }
                )
            return {"cards": [card]}

        first = run_pipeline(
            self.repo, source_id, "v1", injected_extract, injected_distill, actor="local"
        )
        self.assertEqual("failed", first["status"])
        self.assertFalse(first["ok"])
        self.assertTrue(first["recorded"])
        self.assertEqual(1, state["extract_calls"])
        self.assertEqual([1, 2], state["distill_calls"])
        self.assertEqual("completed", first["stages"]["extract"]["status"])
        self.assertEqual("failed", first["stages"]["distill"]["status"])
        self.assertEqual(3, first["counts"]["candidates_created"])
        self.assertEqual(1, first["counts"]["cards_created"])
        self.assertEqual(1, len(first["unprocessed"]))
        self.assertEqual("prior_stage_failure", first["unprocessed"][0]["reason"])
        self.assertEqual(1, first["unprocessed"][0]["count"])
        self.assertTrue(first["failures"])
        self.assertEqual("distill", first["failures"][0]["stage"])
        self.assertEqual("provider_error", first["failures"][0]["reason"])
        self.assertEqual("RuntimeError", first["failures"][0]["error_class"])
        counts = self.table_counts()
        self.assertEqual(3, counts["candidates"])
        self.assertEqual(1, counts["material_cards"])
        persisted = self.repo.get_pipeline_run(first["run_id"])
        self.assertEqual("failed", persisted["status"])
        self.assert_report_safe(
            first,
            forbidden_strings=[
                "SECRET-PROVIDER-ERROR",
                "C:\\private",
                "合成样本",
                "用流程顺序展示人物的自保计算",
            ],
        )
        self.assert_report_safe(
            persisted,
            forbidden_strings=["SECRET-PROVIDER-ERROR", "C:\\private", "合成样本"],
        )

        # Retry with the same providers after the transient failure is fixed.
        state["fail_second"] = False
        second = run_pipeline(
            self.repo, source_id, "v1", injected_extract, injected_distill, actor="local"
        )
        self.assertEqual("completed", second["status"])
        self.assertTrue(second["ok"])
        self.assertTrue(second["recorded"])
        self.assertNotEqual(first["run_id"], second["run_id"])
        # extract stage assets from the failed run were reused without another call
        self.assertEqual(1, state["extract_calls"])
        self.assertEqual([1, 2, 1, 2, 3], state["distill_calls"])
        self.assertTrue(second["stages"]["extract"].get("reused"))
        self.assertEqual(3, second["counts"]["candidates_reused"])
        self.assertEqual(0, second["counts"]["candidates_created"])
        self.assertEqual(2, second["counts"]["cards_created"])
        self.assertEqual(1, second["counts"]["cards_existing"])
        counts = self.table_counts()
        self.assertEqual(3, counts["candidates"])
        self.assertEqual(3, counts["material_cards"])
        self.assertEqual(3, counts["card_revisions"])
        self.assertEqual(0, counts["approvals"])
        runs = self.repo.list_pipeline_runs(source_id=source_id)
        self.assertEqual({first["run_id"], second["run_id"]}, {r["run_id"] for r in runs})

    def test_extract_provider_failure_and_invalid_output_record_failed(self):
        sample = self.samples["P0-M06-SCENE"]
        source_id = "p0-extract-fail"
        self.ingest(source_id, sample["text"])
        distill_calls = {"n": 0}

        def distill_provider(request):
            distill_calls["n"] += 1
            return {"cards": []}

        def raising_extract(request):
            raise RuntimeError("SECRET-EXTRACT-FAILURE C:\\private\\extract.py")

        report = run_pipeline(
            self.repo, source_id, "v1", raising_extract, distill_provider, actor="local"
        )
        self.assertEqual("failed", report["status"])
        self.assertFalse(report["ok"])
        self.assertTrue(report["recorded"])
        self.assertEqual("failed", report["stages"]["extract"]["status"])
        self.assertEqual("skipped", report["stages"]["distill"]["status"])
        self.assertEqual(0, distill_calls["n"])
        self.assertEqual(0, report["counts"]["candidates_created"])
        self.assertEqual(0, report["counts"]["cards_created"])
        counts = self.table_counts()
        self.assertEqual(0, counts["candidates"])
        self.assertEqual(0, counts["material_cards"])
        self.assertEqual(1, counts["pipeline_runs"])
        self.assertEqual("failed", self.repo.get_pipeline_run(report["run_id"])["status"])
        self.assert_report_safe(
            report, forbidden_strings=["SECRET-EXTRACT-FAILURE", "C:\\private", "合成样本"]
        )

        def malformed_extract(request):
            return {"wrong_key": []}

        report2 = run_pipeline(
            self.repo, source_id, "v1", malformed_extract, distill_provider, actor="local"
        )
        self.assertEqual("failed", report2["status"])
        self.assertFalse(report2["ok"])
        self.assertTrue(report2["recorded"])
        self.assertEqual("invalid_provider_output", report2["stages"]["extract"]["reason"])
        self.assertEqual("failed", self.repo.get_pipeline_run(report2["run_id"])["status"])

    def test_raw_retention_denied_fails_preflight_without_assets(self):
        sample = self.samples["P0-M11-TECHNIQUE"]
        source_id = "p0-denied"
        self.ingest(source_id, sample["text"], raw_retention="denied")
        extract, distill = self.providers(sample)
        counts_before = self.table_counts()

        dry = run_pipeline(
            self.repo, source_id, "v1", extract, distill, dry_run=True, idempotency_key=None
        )
        self.assertEqual("blocked", dry["status"])
        self.assertFalse(dry["ok"])
        self.assertFalse(dry["ready"])
        self.assertEqual(counts_before, self.table_counts())

        report = run_pipeline(self.repo, source_id, "v1", extract, distill, actor="local")
        self.assertEqual("failed", report["status"])
        self.assertFalse(report["ok"])
        self.assertTrue(report["recorded"])
        self.assertEqual("preflight", report["failures"][0]["stage"])
        self.assertIn(report["failures"][0]["reason"], ("not_found", "unauthorized", "invariant_violation"))
        self.assertEqual(0, report["counts"]["candidates_created"])
        self.assertEqual(0, report["counts"]["cards_created"])
        counts = self.table_counts()
        self.assertEqual(0, counts["candidates"])
        self.assertEqual(0, counts["material_cards"])
        self.assertEqual(1, counts["pipeline_runs"])
        self.assertEqual("failed", self.repo.get_pipeline_run(report["run_id"])["status"])
        self.assert_report_safe(report, forbidden_strings=["合成样本", "synthetic://fixture"])

    def test_budget_limits_leave_unprocessed_items_and_never_fabricate(self):
        sample = self.samples["P0-M04-PLOT"]
        source_id = "p0-budget"
        self.ingest(source_id, sample["text"])
        first = copy.deepcopy(sample["extract"]["candidates"][0])
        second = copy.deepcopy(first)
        second.update(
            {
                "candidate_id": "fixture-m04-second",
                "summary": "旧的私人关系在正式流程失效后才被启用",
                "observed_facts": [
                    "F1（证据E2）：团长请木工陪同说明演出截止日期，舞台监督随后交出钥匙。"
                ],
                "evidence": [{"anchor": "@p2"}],
            }
        )
        extract_fixture = {"candidates": [first, second], "warnings": []}
        extract, distill = self.providers(
            sample, extract_fixture=extract_fixture, distill_fixture=sample["distill"]
        )
        report = run_pipeline(
            self.repo,
            source_id,
            "v1",
            extract,
            distill,
            actor="local",
            limits={"max_candidates": 1},
        )
        self.assertEqual("completed_with_rejections", report["status"])
        self.assertTrue(report["ok"])
        self.assertTrue(report["partial"])
        self.assertTrue(report["budget"]["exhausted"])
        self.assertEqual(1, report["counts"]["candidates_created"])
        self.assertEqual(1, report["counts"]["cards_created"])
        self.assertEqual(1, report["stages"]["extract"]["counts"]["candidate_budget_dropped"])
        self.assertTrue(
            any(u.get("reason") == "candidate_budget" and u.get("count") == 1 for u in report["unprocessed"])
        )
        self.assertEqual(1, self.table_counts()["candidates"])

        # Provider-call budget: extract succeeds, no distill call/card is made.
        source_id2 = "p0-call-budget"
        self.ingest(source_id2, sample["text"])
        extract2, distill2 = self.providers(
            sample, extract_fixture={"candidates": [first, second], "warnings": []}
        )
        report2 = run_pipeline(
            self.repo,
            source_id2,
            "v1",
            extract2,
            distill2,
            actor="local",
            limits={"max_provider_calls": 1},
        )
        self.assertEqual("completed_with_rejections", report2["status"])
        self.assertTrue(report2["ok"])
        self.assertTrue(report2["partial"])
        self.assertTrue(report2["budget"]["exhausted"])
        self.assertEqual(2, report2["counts"]["candidates_created"])
        self.assertEqual(0, report2["counts"]["cards_created"])
        self.assertEqual(1, report2["counts"]["provider_calls"])
        self.assertEqual("unprocessed", report2["stages"]["distill"]["items"][0]["status"])
        self.assertTrue(
            any(u.get("reason") == "provider_call_budget" and u.get("count") == 2 for u in report2["unprocessed"])
        )
        source_cards = [
            item
            for item in self.repo.list_pipeline_runs(source_id=source_id2)
            if item["run_id"] == report2["run_id"]
        ]
        self.assertEqual(1, len(source_cards))

    def test_pipeline_never_approves_with_injected_providers_and_proxy(self):
        sample = self.samples["P0-M06-SCENE"]
        source_id = "p0-proxy"
        self.ingest(source_id, sample["text"])
        calls = {"extract": 0, "distill": 0}

        def injected_extract(request):
            calls["extract"] += 1
            return copy.deepcopy(sample["extract"])

        def injected_distill(request):
            calls["distill"] += 1
            return copy.deepcopy(sample["distill"])

        proxy = _NoApproveProxy(self.repo)
        report = run_pipeline(proxy, source_id, "v1", injected_extract, injected_distill, actor="local")
        self.assertEqual("completed", report["status"])
        self.assertTrue(report["ok"])
        self.assertEqual(1, calls["extract"])
        self.assertEqual(1, calls["distill"])
        self.assertEqual("injected-callable", report["providers"]["extract"]["provider_type"])
        self.assertEqual("injected-callable", report["providers"]["distill"]["provider_type"])
        self.assertTrue(SHA_RE.match(report["providers"]["extract"]["template_sha256"]))
        self.assertTrue(SHA_RE.match(report["providers"]["distill"]["config_sha256"]))
        self.assertNotIn("approve", proxy.calls)
        self.assertNotIn("revoke_approval", proxy.calls)
        self.assertIn("create_candidate", proxy.calls)
        self.assertIn("create_card", proxy.calls)
        self.assertIn("save_pipeline_run", proxy.calls)
        self.assertEqual(0, self.table_counts()["approvals"])
        self.assertEqual([], self.repo.search_report(source_id=source_id)["cards"])

    def test_report_never_contains_raw_source_text_or_absolute_paths(self):
        sample = self.samples["P0-M02-CHARACTER"]
        sentinel = "RAW_SENTINEL_9F8E7D6C5B4A"
        text = sample["text"] + "\n\n" + sentinel + " 这一句只可以留在受控数据库正文中。"
        source_id = "p0-safety"
        self.ingest(source_id, text)
        extract, distill = self.providers(sample)
        report = run_pipeline(self.repo, source_id, "v1", extract, distill, actor="local")
        self.assertEqual("completed", report["status"])
        persisted = self.repo.get_pipeline_run(report["run_id"])
        forbidden = [
            sentinel,
            "合成样本",
            "直接复制",
            "RAW_SENTINEL",
            "source_ref",
            str(self.db),
            str(self.tmp.name),
            str(FIXTURE_PATH),
            "sha256-fake",
        ]
        self.assert_report_safe(report, forbidden_strings=forbidden)
        self.assert_report_safe(persisted, forbidden_strings=forbidden)
        self.assertFalse(report["auto_approve"])
        self.assertEqual("not_performed", report["approval"])
        self.assertEqual(0, report["review"]["approved_cards"])

    def test_offline_provider_info_hashes_and_fixture_shapes(self):
        sample = self.samples["P0-M02-CHARACTER"]
        p1 = OfflineFixtureExtractProvider(sample["extract"])
        p2 = OfflineFixtureExtractProvider(copy.deepcopy(sample["extract"]))
        self.assertEqual("offline-fixture", p1.provider_type)
        self.assertEqual(p1.config_sha256, p2.config_sha256)
        self.assertEqual(p1.template_sha256, template_sha256("extract"))
        self.assertTrue(SHA_RE.match(p1.template_sha256))
        self.assertTrue(SHA_RE.match(p1.config_sha256))
        other = copy.deepcopy(sample["extract"])
        other["candidates"][0]["summary"] = "另一个不同的合成候选摘要"
        p3 = OfflineFixtureExtractProvider(other)
        self.assertNotEqual(p1.config_sha256, p3.config_sha256)

        d1 = OfflineFixtureDistillProvider(sample["distill"])
        self.assertEqual("offline-fixture", d1.provider_type)
        self.assertEqual(d1.template_sha256, template_sha256("distill"))
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "extract_fixture.json"
            path.write_text(json.dumps(sample["extract"], ensure_ascii=False), encoding="utf-8")
            from_path = OfflineFixtureExtractProvider(str(path))
            self.assertEqual(p1.config_sha256, from_path.config_sha256)

        extract = OfflineFixtureExtractProvider(
            {"candidates": [{"type": "idea", "evidence": [{"anchor": "@p2"}]}]}
        )
        resolved = extract.extract(
            {"paragraphs": [{"anchor": "p0001"}, {"anchor": "p0002"}]}
        )
        self.assertEqual("p0002", resolved["candidates"][0]["evidence"][0]["anchor"])

        by_ordinal = OfflineFixtureDistillProvider(
            {
                "cards_by_ordinal": {
                    "1": [{"title": "第一个候选的卡"}],
                    "2": [{"title": "第二个候选的卡"}],
                }
            }
        )
        self.assertEqual(
            [{"title": "第一个候选的卡"}],
            by_ordinal.distill({"candidate_ordinal": 1, "candidate": {"candidate_id": "c1"}})["cards"],
        )
        self.assertEqual(
            [{"title": "第二个候选的卡"}],
            by_ordinal.distill({"candidate_ordinal": 2, "candidate": {"candidate_id": "c2"}})["cards"],
        )
        flat = OfflineFixtureDistillProvider({"cards": [{"title": "仅第一候选"}]})
        self.assertEqual(1, len(flat.distill({"candidate_ordinal": 1, "candidate": {"candidate_id": "c1"}})["cards"]))
        self.assertEqual([], flat.distill({"candidate_ordinal": 2, "candidate": {"candidate_id": "c2"}})["cards"])
        with self.assertRaises(ValueError):
            OfflineFixtureExtractProvider({"no_candidates": []})
        with self.assertRaises(ValueError):
            OfflineFixtureDistillProvider({"no_cards": []})

    def test_default_limits_shape(self):
        self.assertEqual(set(DEFAULT_LIMITS), {
            "max_paragraphs", "max_candidates", "max_provider_calls",
            "max_cards_per_candidate", "max_total_cards", "max_context_paragraphs",
        })
        self.assertTrue(all(isinstance(v, int) and v > 0 for v in DEFAULT_LIMITS.values()))
        self.assertIn("character", ALLOWED_TYPES)
        self.assertIn("character", PERSPECTIVE_TYPES["M02"])


if __name__ == "__main__":
    unittest.main()
