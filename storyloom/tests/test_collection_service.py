"""End-to-end offline tests for the collection service and CLI integration.

Every test is offline: provider network calls are replaced with injected
transports or patched adapter functions, temporary directories isolate the
SQLite database / config / manual input files, and no real model is used.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from storyloom import nml_cli
from storyloom.collection import service
from storyloom.collection.direct_origin import DirectOriginError
from storyloom.collection.firecrawl import FirecrawlError
from storyloom.collection.tavily import TavilyError, proposal_id_for_url
from storyloom.sqlite_source import (
    Conflict,
    InvalidInput,
    NMLError,
    NotFound,
    SourceRepository,
    Unauthorized,
)

FC_URL = "https://example.org/approved/chapter"
FC_MARKDOWN = (
    "Synthetic paragraph one is long enough for anchors.\n\n"
    "Synthetic paragraph two is also long enough."
)
SECRET_API_KEY = "tvly-test-secret-key-do-not-leak"
PERIOD = datetime.now(timezone.utc).strftime("%Y-%m")


def version_for(text: str) -> str:
    return "v-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def firecrawl_config(enabled: bool = True, **overrides) -> dict:
    fc = {
        "provider": "firecrawl",
        "enabled": enabled,
        "base_url": "http://127.0.0.1:3002",
        "mode": "local_only",
        "allow_cloud": False,
        "cloud_fallback": False,
        "timeout_seconds": 5,
        "max_attempts": 1,
        "retry_backoff_seconds": 0,
        "max_body_bytes": 2_000_000,
        "allowed_hosts": ["example.org"],
        "allowed_path_prefixes": ["/approved/"],
        "allow_subdomains": False,
        "upstream_version": "firecrawl-local test",
    }
    fc.update(overrides)
    return {
        "schema_version": 1,
        "direct_fetch_allowed_domains": [],
        "tavily": {"enabled": False},
        "firecrawl": fc,
    }


def tavily_config(enabled: bool = True, **overrides) -> dict:
    tv = {
        "provider": "tavily",
        "enabled": enabled,
        "max_results": 5,
        "monthly_free_credit_ceiling": 1000,
        "timeout_seconds": 15,
        "max_retries": 0,
    }
    tv.update(overrides)
    return {
        "schema_version": 1,
        "direct_fetch_allowed_domains": [],
        "tavily": tv,
        "firecrawl": {"enabled": False},
    }


def direct_config(domains=("example.org",)) -> dict:
    return {
        "schema_version": 1,
        "direct_fetch_allowed_domains": list(domains),
        "tavily": {"enabled": False},
        "firecrawl": {"enabled": False},
    }


def fc_payload(url=FC_URL, *, markdown=FC_MARKDOWN, status=200, source="local",
               warning=None, resolved_url=None) -> dict:
    metadata = {
        "statusCode": status,
        "url": resolved_url or url,
        "sourceURL": url,
        "title": "Synthetic title",
    }
    data = {"markdown": markdown, "metadata": metadata}
    if source is not None:
        data["source"] = source
    if warning is not None:
        data["warning"] = warning
    return {"success": True, "data": data}


def fc_transport(payload: dict) -> mock.Mock:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return mock.Mock(return_value=(200, raw))


def direct_transport(url: str, body: bytes, *, status: int = 200,
                     final_url: str | None = None,
                     content_type: str | None = "text/html; charset=utf-8") -> mock.Mock:
    headers = {"Content-Type": content_type} if content_type else {}
    return mock.Mock(return_value=(status, final_url or url, headers, body))


def no_network_patches():
    return (
        mock.patch("urllib.request.urlopen", side_effect=AssertionError("network called")),
        mock.patch("urllib.request.build_opener", side_effect=AssertionError("network called")),
    )


class _NoRepo:
    """Sentinel proving a dry-run never touches the repository."""

    def __getattr__(self, name):
        raise AssertionError(f"repository accessed: {name}")


class ServiceTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "nml.sqlite3"
        self.repo = SourceRepository(self.db_path)
        self.addCleanup(self.repo.close)
        self._counter = 0

    def key(self, prefix: str = "k") -> str:
        self._counter += 1
        return f"{prefix}{self._counter}"

    def make_proposal(self, url: str = FC_URL, *, pid: str | None = None,
                      title: str = "Synthetic proposal",
                      snippet: str = "Synthetic snippet.") -> str:
        pid = pid or proposal_id_for_url(url)
        domain = url.split("/")[2]
        self.repo.create_collection_proposal(
            pid, url, title, snippet, domain, 0.5, "tavily",
            idempotency_key=self.key("prop"),
        )
        return pid

    def approve(self, pid: str, *, path: str = "manual_import",
                access: str = "allowed", processing: str = "allowed",
                raw_retention: str = "allowed",
                rights: str = "Synthetic rights basis",
                reviewer: str = "Reviewer One",
                key: str | None = None, run_id: str | None = None) -> dict:
        return service.approve_source(
            self.repo, pid, path=path, access=access, processing=processing,
            raw_retention=raw_retention, rights_basis=rights, reviewer=reviewer,
            run_id=run_id, idempotency_key=key or self.key("ap"),
        )


# ---------------------------------------------------------------------------
# discover
# ---------------------------------------------------------------------------

class DiscoverServiceTests(ServiceTestCase):
    def test_dry_run_zero_db_access_zero_network(self):
        transport = mock.Mock(side_effect=AssertionError("transport called"))
        for bad in ("", "   ", "x" * 501, None, 123):
            with self.assertRaises(service.CollectionError) as ctx:
                service.discover(_NoRepo(), bad, dry_run=True, transport=transport)
            self.assertEqual(ctx.exception.reason, "invalid_query")
        report = service.discover(
            _NoRepo(), "synthetic query", dry_run=True, transport=transport,
            config=None, idempotency_key=None,
        )
        self.assertEqual(report["command"], "discover")
        self.assertEqual(report["status"], "dry_run")
        self.assertEqual(report["provider"], "tavily")
        self.assertEqual(report["network_calls"], 0)
        self.assertFalse(report["provider_enabled"])
        self.assertEqual(report["counts"], {"proposals": 0, "duplicates": 0, "rejected": 0})
        self.assertEqual(report["items"], [])
        self.assertEqual(report["warnings"], [])
        self.assertNotIn("run_id", report)
        enabled = service.discover(
            _NoRepo(), "synthetic query", dry_run=True, transport=transport,
            config=tavily_config(enabled=True),
        )
        self.assertTrue(enabled["provider_enabled"])
        self.assertEqual(transport.call_count, 0)

        # Existing repository is untouchable during dry-run.
        before_approvals = self.repo.list_collection_runs()
        before_proposals = self.repo.list_collection_proposals()
        db_stat = self.db_path.stat().st_size
        report = service.discover(
            self.repo, "synthetic query", dry_run=True, transport=transport,
            config=tavily_config(enabled=True), run_id="run-dry-echo",
        )
        self.assertEqual(report["run_id"], "run-dry-echo")
        self.assertEqual(self.repo.list_collection_runs(), before_approvals)
        self.assertEqual(self.repo.list_collection_proposals(), before_proposals)
        self.assertEqual(self.db_path.stat().st_size, db_stat)
        self.assertEqual(transport.call_count, 0)

    def test_prechecks_reject_before_transport(self):
        transport = mock.Mock(side_effect=AssertionError("transport called"))
        with mock.patch.dict(os.environ, {"TAVILY_API_KEY": ""}):
            cases = [
                (tavily_config(enabled=False), SECRET_API_KEY, "disabled"),
                (tavily_config(enabled=True), None, "missing_api_key"),
                (tavily_config(enabled=True), "", "missing_api_key"),
            ]
            for index, (cfg, api_key, reason) in enumerate(cases):
                with self.subTest(reason=reason, index=index):
                    with self.assertRaises(service.CollectionError) as ctx:
                        service.discover(
                            self.repo, "synthetic query", config=cfg,
                            api_key=api_key, idempotency_key=f"pre-{index}",
                            run_id=f"run-pre-{index}", transport=transport,
                        )
                    self.assertEqual(ctx.exception.reason, reason)
        # Missing idempotency key on a non-dry-run is rejected.
        with self.assertRaises(InvalidInput):
            service.discover(
                self.repo, "synthetic query", config=tavily_config(enabled=True),
                api_key=SECRET_API_KEY, idempotency_key=None, transport=transport,
            )
        # Budget exhausted blocks before the adapter is called.
        self.repo.add_provider_usage(
            "tavily", PERIOD, 1000, idempotency_key="seed-usage-1000"
        )
        with self.assertRaises(service.CollectionError) as ctx:
            service.discover(
                self.repo, "synthetic query", config=tavily_config(enabled=True),
                api_key=SECRET_API_KEY, idempotency_key="disc-budget",
                run_id="run-budget", transport=transport,
            )
        self.assertEqual(ctx.exception.reason, "budget_exhausted")
        self.assertEqual(transport.call_count, 0)
        self.assertEqual(self.repo.list_collection_proposals(), [])
        self.assertEqual(self.repo.list_collection_runs(), [])
        self.assertEqual(self.repo.get_provider_usage("tavily", PERIOD), 1000)

    def test_success_creates_proposals_usage_run_and_duplicates(self):
        def handler(endpoint, payload, timeout):
            self.assertEqual(endpoint, "search")
            self.assertEqual(payload["api_key"], SECRET_API_KEY)
            self.assertEqual(payload["query"], "synthetic query term")
            return {
                "results": [
                    {"url": "https://example.org/a", "title": "Proposal A",
                     "content": "Snippet A", "score": 0.9},
                    {"url": "https://example.org/b", "title": "",
                     "content": "Snippet B", "score": "not-a-number"},
                    {"url": "http://insecure.example/c", "title": "Bad",
                     "content": "Bad"},
                ],
                "usage": 3,
            }

        transport = mock.Mock(side_effect=handler)
        cfg = tavily_config(enabled=True)
        report = service.discover(
            self.repo, "  synthetic query term  ", config=cfg,
            api_key=SECRET_API_KEY, idempotency_key="disc-1", transport=transport,
        )
        self.assertEqual(report["command"], "discover")
        self.assertEqual(report["status"], "success")
        self.assertEqual(report["provider"], "tavily")
        self.assertTrue(report["run_id"].startswith("run-"))
        self.assertEqual(
            report["counts"],
            {"proposals": 2, "duplicates": 0, "rejected": 1, "usage": 3},
        )
        self.assertEqual(len(report["items"]), 2)
        self.assertTrue(all(item["status"] == "created" for item in report["items"]))
        rendered = json.dumps(report, ensure_ascii=False)
        self.assertNotIn("synthetic query term", rendered)
        self.assertNotIn(SECRET_API_KEY, rendered)
        self.assertEqual(transport.call_count, 1)

        pid_a = proposal_id_for_url("https://example.org/a")
        pid_b = proposal_id_for_url("https://example.org/b")
        proposals = {p["proposal_id"]: p for p in self.repo.list_collection_proposals()}
        self.assertEqual(set(proposals), {pid_a, pid_b})
        self.assertEqual(proposals[pid_a]["title"], "Proposal A")
        self.assertEqual(proposals[pid_a]["snippet"], "Snippet A")
        self.assertEqual(proposals[pid_a]["provider"], "tavily")
        self.assertEqual(proposals[pid_a]["status"], "pending")
        self.assertAlmostEqual(proposals[pid_a]["score"], 0.9)
        self.assertEqual(proposals[pid_b]["title"], "example.org")
        self.assertIsNone(proposals[pid_b]["score"])
        self.assertEqual(self.repo.get_provider_usage("tavily", PERIOD), 3)
        stored = self.repo.get_collection_run(report["run_id"])
        self.assertEqual(stored["status"], "success")
        self.assertEqual(stored["command"], "discover")
        self.assertEqual(stored["report"]["counts"]["proposals"], 2)
        self.assertEqual(stored["report"]["provider"], "tavily")
        self.assertNotIn("query", stored["report"])

        # A second discovery yielding the same URLs counts duplicates, never
        # duplicates rows or usage ledger entries.
        second = service.discover(
            self.repo, "synthetic query term", config=cfg,
            api_key=SECRET_API_KEY, idempotency_key="disc-2", transport=transport,
        )
        self.assertEqual(
            second["counts"],
            {"proposals": 0, "duplicates": 2, "rejected": 1, "usage": 3},
        )
        self.assertTrue(all(item["status"] == "duplicate" for item in second["items"]))
        self.assertNotEqual(second["run_id"], report["run_id"])
        self.assertEqual(len(self.repo.list_collection_proposals()), 2)
        self.assertEqual(self.repo.get_provider_usage("tavily", PERIOD), 6)
        self.assertEqual(len(self.repo.list_collection_runs()), 2)

    def test_adapter_failure_records_failed_run_and_leaves_no_writes(self):
        transport = mock.Mock(side_effect=TavilyError("api_error"))
        with self.assertRaises(service.CollectionError) as ctx:
            service.discover(
                self.repo, "synthetic query", config=tavily_config(enabled=True),
                api_key=SECRET_API_KEY, idempotency_key="disc-fail-1",
                run_id="run-dfail-1", transport=transport,
            )
        self.assertEqual(ctx.exception.reason, "api_error")
        self.assertNotIn(SECRET_API_KEY, str(ctx.exception))
        self.assertEqual(self.repo.list_collection_proposals(), [])
        self.assertEqual(self.repo.get_provider_usage("tavily", PERIOD), 0)
        runs = self.repo.list_collection_runs()
        self.assertEqual(len(runs), 1)
        failed = self.repo.get_collection_run("run-dfail-1")
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["command"], "discover")
        self.assertEqual(failed["provider"], "tavily")
        self.assertEqual(failed["failure_reason"], "api_error")
        self.assertEqual(
            failed["report"]["counts"],
            {"proposals": 0, "duplicates": 0, "rejected": 0, "usage": None},
        )
        self.assertEqual(failed["report"]["warnings"], [])
        self.assertTrue(transport.called)

        # Unexpected adapter exceptions never leak raw text and are classified.
        secret_transport = mock.Mock(side_effect=RuntimeError(
            "SECRET-UPSTREAM-BODY /tmp/host/path " + SECRET_API_KEY
        ))
        boom = mock.Mock(side_effect=RuntimeError(
            "SECRET-UPSTREAM-BODY /tmp/host/path " + SECRET_API_KEY
        ))
        with mock.patch.object(service, "tavily_search", boom):
            with self.assertRaises(service.CollectionError) as ctx:
                service.discover(
                    self.repo, "synthetic query", config=tavily_config(enabled=True),
                    api_key=SECRET_API_KEY, idempotency_key="disc-fail-2",
                    run_id="run-dfail-2", transport=secret_transport,
                )
        self.assertEqual(ctx.exception.reason, "collection_failed")
        self.assertEqual(str(ctx.exception), "collection_failed")
        failed2 = self.repo.get_collection_run("run-dfail-2")
        rendered = json.dumps(failed2, ensure_ascii=False)
        self.assertNotIn("SECRET-UPSTREAM-BODY", rendered)
        self.assertNotIn("/tmp/host/path", rendered)
        self.assertNotIn(SECRET_API_KEY, rendered)
        self.assertEqual(self.repo.list_collection_proposals(), [])
        self.assertEqual(self.repo.get_provider_usage("tavily", PERIOD), 0)


# ---------------------------------------------------------------------------
# approve_source
# ---------------------------------------------------------------------------

class ApproveSourceTests(ServiceTestCase):
    def test_approve_creates_source_grant_approval_and_run_atomically(self):
        pid = self.make_proposal(FC_URL)
        result = service.approve_source(
            self.repo, pid, path="manual_import", access="allowed",
            processing="allowed", raw_retention="allowed",
            rights_basis="Synthetic rights basis", reviewer="Reviewer One",
            run_id="run-ap-1", idempotency_key="ap-key-1",
        )
        self.assertEqual(result["proposal_id"], pid)
        self.assertEqual(result["source_id"], pid.lower())
        self.assertEqual(result["state"], "approved")
        self.assertEqual(result["path"], "manual_import")
        self.assertEqual(result["collection_path"], "manual_import")
        self.assertEqual(result["access"], "allowed")
        self.assertEqual(result["processing"], "allowed")
        self.assertEqual(result["raw_retention"], "allowed")
        self.assertEqual(result["rights_basis"], "Synthetic rights basis")
        self.assertEqual(result["reviewer"], "Reviewer One")
        self.assertEqual(result["approval_revision"], 1)
        self.assertEqual(result["run_id"], "run-ap-1")
        self.assertEqual(result["approval"]["state"], "approved")

        approval = self.repo.get_collection_approval(pid)
        self.assertEqual(approval["state"], "approved")
        self.assertEqual(approval["approval_revision"], 1)
        self.assertEqual(self.repo.get_collection_proposal(pid)["status"], "approved")
        run = self.repo.get_collection_run("run-ap-1")
        self.assertEqual(run["command"], "approve-source")
        self.assertEqual(run["status"], "success")
        self.assertEqual(run["report"]["proposal_id"], pid)
        self.assertEqual(run["report"]["collection_path"], "manual_import")
        self.assertEqual(run["report"]["counts"], {"approved": 1})
        self.assertEqual(run["report"]["warnings"], [])

        connection = sqlite3.connect(str(self.db_path))
        try:
            source = connection.execute(
                "SELECT lifecycle FROM sources WHERE source_id=?", (pid.lower(),)
            ).fetchone()
            self.assertEqual(source, ("active",))
            grant = connection.execute(
                "SELECT granted FROM source_grants WHERE source_id=? AND principal=?",
                (pid.lower(), "local"),
            ).fetchone()
            self.assertEqual(grant, (1,))
        finally:
            connection.close()

        # Replaying the exact same command key is idempotent.
        replay = service.approve_source(
            self.repo, pid, path="manual_import", access="allowed",
            processing="allowed", raw_retention="allowed",
            rights_basis="Synthetic rights basis", reviewer="Reviewer One",
            run_id="run-ap-1", idempotency_key="ap-key-1",
        )
        self.assertEqual(replay["approval_revision"], 1)
        self.assertEqual(len(self.repo.list_collection_runs(proposal_id=pid)), 1)

        # A new approval key bumps the revision and replaces the path.
        second = service.approve_source(
            self.repo, pid, path="firecrawl_scrape", access="allowed",
            processing="allowed", raw_retention="denied",
            rights_basis="Updated rights basis", reviewer="Reviewer Two",
            run_id="run-ap-2", idempotency_key="ap-key-2",
        )
        self.assertEqual(second["approval_revision"], 2)
        self.assertEqual(second["path"], "firecrawl_scrape")
        self.assertEqual(second["raw_retention"], "denied")
        self.assertEqual(second["state"], "approved")
        self.assertEqual(self.repo.get_collection_approval(pid)["approval_revision"], 2)
        self.assertEqual(len(self.repo.list_collection_runs(proposal_id=pid)), 2)

    def test_approve_rejects_invalid_inputs_without_writes(self):
        pid = self.make_proposal(FC_URL)
        base = dict(
            path="manual_import", access="allowed", processing="allowed",
            raw_retention="allowed", rights_basis="Synthetic rights basis",
            reviewer="Reviewer One",
        )
        bad_cases = [
            {"path": "bad_path"},
            {"path": "manual_import\\evil"},
            {"access": "maybe"},
            {"processing": "yes"},
            {"raw_retention": "keep"},
            {"rights_basis": ""},
            {"rights_basis": "   "},
            {"rights_basis": "C:\\secret\\path\\rights.txt"},
            {"rights_basis": "/home/user/rights.txt"},
            {"rights_basis": "line\nbreak"},
            {"reviewer": ""},
            {"reviewer": "Reviewer\x00One"},
            {"reviewer": "C:\\secret\\reviewer.txt"},
        ]
        for index, override in enumerate(bad_cases):
            params = dict(base)
            params.update(override)
            with self.subTest(index=index, override=override):
                with self.assertRaises((InvalidInput, NMLError)):
                    service.approve_source(
                        self.repo, pid, run_id=f"run-bad-{index}",
                        idempotency_key=f"ap-bad-{index}", **params,
                    )
                with self.assertRaises(NotFound):
                    self.repo.get_collection_approval(pid)
                self.assertEqual(self.repo.get_collection_proposal(pid)["status"], "pending")
        self.assertEqual(self.repo.list_collection_runs(), [])

        with self.assertRaises(NotFound):
            service.approve_source(
                self.repo, "PROP-DOESNOTEXIST", idempotency_key="ap-missing",
                run_id="run-missing", **base,
            )
        with self.assertRaises(InvalidInput):
            service.approve_source(self.repo, "bad id", idempotency_key="ap-bad-id", **base)
        # Missing / invalid idempotency key is rejected before any write.
        with self.assertRaises((InvalidInput, NMLError)):
            service.approve_source(self.repo, pid, idempotency_key="", **base)
        self.assertEqual(self.repo.list_collection_runs(), [])

    def test_approve_rolls_back_approval_if_run_save_fails(self):
        pid = self.make_proposal(FC_URL)
        self.repo.save_collection_run(
            "run-pre", {"command": "discover", "status": "success", "provider": "tavily"},
            idempotency_key="seed-run-pre",
        )
        with self.assertRaises(Conflict):
            service.approve_source(
                self.repo, pid, path="manual_import", access="allowed",
                processing="allowed", raw_retention="allowed",
                rights_basis="Synthetic rights basis", reviewer="Reviewer One",
                run_id="run-pre", idempotency_key="ap-conflict",
            )
        with self.assertRaises(NotFound):
            self.repo.get_collection_approval(pid)
        self.assertEqual(self.repo.get_collection_proposal(pid)["status"], "pending")
        runs = self.repo.list_collection_runs()
        self.assertEqual([run["run_id"] for run in runs], ["run-pre"])


# ---------------------------------------------------------------------------
# collect: firecrawl_scrape
# ---------------------------------------------------------------------------

class CollectFirecrawlTests(ServiceTestCase):
    def test_firecrawl_success_ingests_and_is_replay_safe(self):
        pid = self.make_proposal(FC_URL)
        self.approve(pid, path="firecrawl_scrape")
        cfg = firecrawl_config()
        transport = fc_transport(fc_payload(
            warning=["Benign synthetic warning.", "C:\\host\\secret\\file.txt"]
        ))
        with no_network_patches()[0], no_network_patches()[1]:
            result = service.collect(
                self.repo, pid, config=cfg, idempotency_key="fc-1",
                transport=transport,
            )
        expected_vid = version_for(FC_MARKDOWN)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["proposal_id"], pid)
        self.assertEqual(result["source_id"], pid.lower())
        self.assertEqual(result["version_id"], expected_vid)
        self.assertEqual(result["collection_path"], "firecrawl_scrape")
        self.assertEqual(result["provider"], "firecrawl")
        self.assertEqual(result["execution_mode"], "local")
        self.assertEqual(result["upstream_version"], "firecrawl-local test")
        self.assertEqual(result["target_status"], 200)
        self.assertEqual(result["warnings"], ["Benign synthetic warning."])
        self.assertIsNone(result["failure_reason"])
        self.assertEqual(result["counts"]["ingest"], 1)
        self.assertEqual(result["counts"]["version_id"], expected_vid)
        self.assertEqual(result["counts"]["anchors"], 2)
        self.assertIsNone(result["counts"]["usage"])
        self.assertTrue(result["run_id"].startswith("run-"))
        rendered = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("Synthetic paragraph", rendered)
        self.assertNotIn(str(self.tmp), rendered)

        transport.assert_called_once()
        args = transport.call_args.args
        self.assertEqual(args[0], "http://127.0.0.1:3002/v2/scrape")
        self.assertEqual(json.loads(args[1].decode("utf-8")), {"url": FC_URL, "formats": ["markdown"]})
        self.assertEqual(args[2], 5.0)
        self.assertEqual(args[3], 2_000_000)

        approval = self.repo.get_collection_approval(pid)
        self.assertEqual(approval["state"], "approved")
        self.assertIsNone(approval["failure_reason"])
        self.assertEqual(approval["approval_revision"], 1)
        versions = self.repo.list_versions(pid.lower())
        self.assertEqual([item["version_id"] for item in versions], [expected_vid])
        anchors = self.repo.list_anchors(pid.lower(), expected_vid)
        self.assertEqual([a["anchor"] for a in anchors], ["p0001", "p0002"])
        paragraphs = self.repo.get_paragraphs(pid.lower(), expected_vid)
        self.assertIn("Synthetic paragraph one", paragraphs[0]["text"])
        run = self.repo.get_collection_run(result["run_id"])
        self.assertEqual(run["status"], "success")
        self.assertEqual(run["command"], "collect")
        self.assertEqual(run["proposal_id"], pid)
        self.assertEqual(run["collection_path"], "firecrawl_scrape")
        self.assertEqual(run["provider"], "firecrawl")
        self.assertEqual(run["execution_mode"], "local")
        self.assertEqual(run["upstream_version"], "firecrawl-local test")
        self.assertEqual(run["target_status"], 200)
        self.assertEqual(run["warnings"], ["Benign synthetic warning."])
        report_text = json.dumps(run["report"], ensure_ascii=False)
        self.assertNotIn("Synthetic paragraph", report_text)
        self.assertNotIn(str(self.tmp), report_text)
        self.assertNotIn("host", report_text)

        # Same key replay (no explicit run id) is idempotent: same run id,
        # same version, no extra rows.
        replay = service.collect(
            self.repo, pid, config=cfg, idempotency_key="fc-1", transport=transport
        )
        self.assertEqual(replay["run_id"], result["run_id"])
        self.assertEqual(replay["version_id"], expected_vid)
        self.assertEqual(len(self.repo.list_versions(pid.lower())), 1)
        collect_runs = [
            item for item in self.repo.list_collection_runs(proposal_id=pid)
            if item["command"] == "collect"
        ]
        self.assertEqual(len(collect_runs), 1)

        # New key with identical content reuses the same version and records a
        # new successful run.
        again = service.collect(
            self.repo, pid, config=cfg, idempotency_key="fc-2", transport=transport
        )
        self.assertNotEqual(again["run_id"], result["run_id"])
        self.assertEqual(again["version_id"], expected_vid)
        self.assertTrue(again.get("existing"))
        self.assertEqual(len(self.repo.list_versions(pid.lower())), 1)
        collect_runs = [
            item for item in self.repo.list_collection_runs(proposal_id=pid)
            if item["command"] == "collect"
        ]
        self.assertEqual(len(collect_runs), 2)
        self.assertEqual(self.repo.get_collection_approval(pid)["state"], "approved")

    def test_firecrawl_failure_marks_reapproval_and_never_switches_path(self):
        # Non-2xx target status.
        pid = self.make_proposal(FC_URL)
        self.approve(pid, path="firecrawl_scrape")
        cfg = firecrawl_config()
        transport = fc_transport(fc_payload(status=403))
        with self.assertRaises(service.CollectionError) as ctx:
            service.collect(
                self.repo, pid, config=cfg, idempotency_key="fcf-1",
                run_id="run-fcf-1", transport=transport,
            )
        self.assertEqual(ctx.exception.reason, "target_status=403")
        self.assertEqual(str(ctx.exception), "target_status=403")
        self.assertEqual(transport.call_count, 1)
        approval = self.repo.get_collection_approval(pid)
        self.assertEqual(approval["state"], "reapproval_required")
        self.assertEqual(approval["failure_reason"], "target_status=403")
        self.assertEqual(approval["approval_revision"], 1)
        self.assertEqual(approval["collection_path"], "firecrawl_scrape")
        self.assertEqual(self.repo.list_versions(pid.lower()), [])
        with self.assertRaises(NotFound):
            self.repo.get_paragraphs(pid.lower(), version_for(FC_MARKDOWN))
        failed = self.repo.get_collection_run("run-fcf-1")
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["command"], "collect")
        self.assertEqual(failed["proposal_id"], pid)
        self.assertEqual(failed["collection_path"], "firecrawl_scrape")
        self.assertEqual(failed["provider"], "firecrawl")
        self.assertEqual(failed["failure_reason"], "target_status=403")
        report_text = json.dumps(failed["report"], ensure_ascii=False)
        self.assertNotIn("Synthetic paragraph", report_text)
        self.assertNotIn(str(self.tmp), report_text)
        self.assertNotIn("SECRET", report_text)

        # A reapproval_required approval refuses further collection.
        with self.assertRaises(service.CollectionError) as ctx:
            service.collect(
                self.repo, pid, config=cfg, idempotency_key="fcf-2",
                run_id="run-fcf-2", transport=transport,
            )
        self.assertEqual(ctx.exception.reason, "not_approved")
        self.assertEqual(transport.call_count, 1)
        self.assertEqual(len(self.repo.list_collection_runs(proposal_id=pid)), 2)
        self.assertEqual(self.repo.get_collection_approval(pid)["state"], "reapproval_required")

        # Redirect (resolved URL differs) is blocked, never followed.
        url2 = "https://example.org/approved/redirected"
        pid2 = self.make_proposal(url2)
        self.approve(pid2, path="firecrawl_scrape")
        redirect_transport = fc_transport(fc_payload(
            url=url2, resolved_url="https://other.example.org/approved/elsewhere"
        ))
        with self.assertRaises(service.CollectionError) as ctx:
            service.collect(
                self.repo, pid2, config=cfg, idempotency_key="fcf-3",
                run_id="run-fcf-3", transport=redirect_transport,
            )
        self.assertEqual(ctx.exception.reason, "redirect_blocked")
        approval2 = self.repo.get_collection_approval(pid2)
        self.assertEqual(approval2["state"], "reapproval_required")
        self.assertEqual(approval2["failure_reason"], "redirect_blocked")
        self.assertEqual(approval2["collection_path"], "firecrawl_scrape")
        self.assertEqual(redirect_transport.call_count, 1)
        self.assertEqual(self.repo.list_versions(pid2.lower()), [])
        self.assertEqual(self.repo.get_collection_run("run-fcf-3")["status"], "failed")

        # Disabled firecrawl never calls the transport and needs reapproval.
        url3 = "https://example.org/approved/disabled"
        pid3 = self.make_proposal(url3)
        self.approve(pid3, path="firecrawl_scrape")
        dead_transport = mock.Mock(side_effect=AssertionError("transport called"))
        with self.assertRaises(service.CollectionError) as ctx:
            service.collect(
                self.repo, pid3, config=firecrawl_config(enabled=False),
                idempotency_key="fcf-4", run_id="run-fcf-4",
                transport=dead_transport,
            )
        self.assertEqual(ctx.exception.reason, "disabled")
        self.assertEqual(dead_transport.call_count, 0)
        approval3 = self.repo.get_collection_approval(pid3)
        self.assertEqual(approval3["state"], "reapproval_required")
        self.assertEqual(approval3["failure_reason"], "disabled")
        self.assertEqual(approval3["collection_path"], "firecrawl_scrape")
        self.assertEqual(self.repo.get_collection_run("run-fcf-4")["failure_reason"], "disabled")

        # Missing explicit config file is a safe failure too.
        url4 = "https://example.org/approved/noconfig"
        pid4 = self.make_proposal(url4)
        self.approve(pid4, path="firecrawl_scrape")
        with self.assertRaises(service.CollectionError) as ctx:
            service.collect(
                self.repo, pid4, config=str(self.tmp / "missing-config.json"),
                idempotency_key="fcf-5", run_id="run-fcf-5", transport=dead_transport,
            )
        self.assertEqual(ctx.exception.reason, "config_not_found")
        self.assertEqual(dead_transport.call_count, 0)
        approval4 = self.repo.get_collection_approval(pid4)
        self.assertEqual(approval4["state"], "reapproval_required")
        self.assertEqual(approval4["failure_reason"], "config_not_found")
        self.assertEqual(self.repo.get_collection_run("run-fcf-5")["failure_reason"], "config_not_found")


# ---------------------------------------------------------------------------
# collect: direct_origin_fetch
# ---------------------------------------------------------------------------

class CollectDirectOriginTests(ServiceTestCase):
    URL = "https://example.org/direct/article"
    HTML = (
        b"<html><head><title>Synthetic Title</title></head><body>"
        b"<p>First visible paragraph text.</p>"
        b"<p>Second visible paragraph text.</p></body></html>"
    )

    def test_direct_origin_success_ingests_html(self):
        pid = self.make_proposal(self.URL)
        self.approve(pid, path="direct_origin_fetch")
        transport = direct_transport(self.URL, self.HTML)
        with no_network_patches()[0], no_network_patches()[1]:
            result = service.collect(
                self.repo, pid, config=direct_config(["example.org"]),
                idempotency_key="do-1", run_id="run-do-1", transport=transport,
            )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["provider"], "direct_origin")
        self.assertEqual(result["execution_mode"], "local")
        self.assertEqual(result["target_status"], 200)
        self.assertEqual(result["version_id"], version_for(
            "Synthetic Title\n\nFirst visible paragraph text.\n\nSecond visible paragraph text."
        ))
        self.assertEqual(result["counts"]["anchors"], 3)
        self.assertEqual(result["collection_path"], "direct_origin_fetch")
        transport.assert_called_once()
        self.assertEqual(transport.call_args.args[0], self.URL)
        self.assertEqual(transport.call_args.args[2], 15.0)
        paragraphs = self.repo.get_paragraphs(pid.lower(), result["version_id"])
        texts = [item["text"] for item in paragraphs]
        self.assertIn("First visible paragraph text.", texts)
        self.assertIn("Second visible paragraph text.", texts)
        self.assertEqual(self.repo.get_collection_approval(pid)["state"], "approved")
        run = self.repo.get_collection_run("run-do-1")
        self.assertEqual(run["status"], "success")
        self.assertEqual(run["provider"], "direct_origin")
        self.assertEqual(run["execution_mode"], "local")
        rendered = json.dumps(run, ensure_ascii=False) + json.dumps(result, ensure_ascii=False)
        self.assertNotIn("First visible paragraph", rendered)
        self.assertNotIn(str(self.tmp), rendered)

    def test_direct_origin_rejections_reapproval(self):
        # Unlisted host: adapter rejects before transport.
        url_unlisted = "https://unlisted.example.net/page"
        pid = self.make_proposal(url_unlisted)
        self.approve(pid, path="direct_origin_fetch")
        dead = mock.Mock(side_effect=AssertionError("transport called"))
        with self.assertRaises(service.CollectionError) as ctx:
            service.collect(
                self.repo, pid, config=direct_config(["example.org"]),
                idempotency_key="dof-1", run_id="run-dof-1", transport=dead,
            )
        self.assertEqual(ctx.exception.reason, "blocked")
        self.assertEqual(dead.call_count, 0)
        approval = self.repo.get_collection_approval(pid)
        self.assertEqual(approval["state"], "reapproval_required")
        self.assertEqual(approval["failure_reason"], "blocked")
        self.assertEqual(approval["collection_path"], "direct_origin_fetch")
        self.assertEqual(self.repo.list_versions(pid.lower()), [])
        self.assertEqual(self.repo.get_collection_run("run-dof-1")["status"], "failed")

        # Redirect detected via resolved URL mismatch.
        url_redir = "https://example.org/direct/redirect"
        pid2 = self.make_proposal(url_redir)
        self.approve(pid2, path="direct_origin_fetch")
        redirect = direct_transport(
            url_redir, b"Body text that is long enough.",
            final_url="https://example.org/direct/other",
        )
        with self.assertRaises(service.CollectionError) as ctx:
            service.collect(
                self.repo, pid2, config=direct_config(["example.org"]),
                idempotency_key="dof-2", run_id="run-dof-2", transport=redirect,
            )
        self.assertEqual(ctx.exception.reason, "redirect_blocked")
        self.assertEqual(redirect.call_count, 1)
        self.assertEqual(self.repo.get_collection_approval(pid2)["state"], "reapproval_required")
        self.assertEqual(
            self.repo.get_collection_approval(pid2)["failure_reason"], "redirect_blocked"
        )
        self.assertEqual(self.repo.list_versions(pid2.lower()), [])
        self.assertEqual(
            self.repo.get_collection_run("run-dof-2")["failure_reason"], "redirect_blocked"
        )

        # Non-200 status.
        url_503 = "https://example.org/direct/unavailable"
        pid3 = self.make_proposal(url_503)
        self.approve(pid3, path="direct_origin_fetch")
        unavailable = direct_transport(url_503, b"", status=503, content_type=None)
        with self.assertRaises(service.CollectionError) as ctx:
            service.collect(
                self.repo, pid3, config=direct_config(["example.org"]),
                idempotency_key="dof-3", run_id="run-dof-3", transport=unavailable,
            )
        self.assertEqual(ctx.exception.reason, "http_status=503")
        self.assertEqual(self.repo.get_collection_approval(pid3)["state"], "reapproval_required")
        self.assertEqual(
            self.repo.get_collection_approval(pid3)["failure_reason"], "http_status=503"
        )
        self.assertEqual(self.repo.list_versions(pid3.lower()), [])
        self.assertEqual(self.repo.get_collection_run("run-dof-3")["status"], "failed")

        # Direct fetch exception from the adapter is converted to a safe error.
        url_err = "https://example.org/direct/error"
        pid4 = self.make_proposal(url_err)
        self.approve(pid4, path="direct_origin_fetch")
        boom = mock.Mock(side_effect=DirectOriginError("timeout"))
        with self.assertRaises(service.CollectionError) as ctx:
            service.collect(
                self.repo, pid4, config=direct_config(["example.org"]),
                idempotency_key="dof-4", run_id="run-dof-4", transport=boom,
            )
        self.assertEqual(ctx.exception.reason, "timeout")
        self.assertEqual(self.repo.get_collection_run("run-dof-4")["failure_reason"], "timeout")
        self.assertEqual(self.repo.list_versions(pid4.lower()), [])


# ---------------------------------------------------------------------------
# collect: tavily_extract
# ---------------------------------------------------------------------------

class CollectTavilyExtractTests(ServiceTestCase):
    URL = "https://example.org/extract/article"
    RAW = (
        "Extracted paragraph one is long enough.\n\n"
        "Extracted paragraph two is also long enough."
    )

    def test_tavily_extract_success_ingests_and_records_usage(self):
        pid = self.make_proposal(self.URL)
        self.approve(pid, path="tavily_extract")

        def post(endpoint, payload, timeout):
            self.assertEqual(endpoint, "extract")
            self.assertEqual(payload, {"api_key": SECRET_API_KEY, "urls": [self.URL]})
            return {
                "results": [{"url": self.URL, "raw_content": self.RAW}],
                "usage": 2,
            }

        transport = mock.Mock(side_effect=post)
        result = service.collect(
            self.repo, pid, config=tavily_config(enabled=True),
            idempotency_key="tv-1", run_id="run-tv-1",
            api_key=SECRET_API_KEY, transport=transport,
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["provider"], "tavily")
        self.assertEqual(result["execution_mode"], "remote")
        self.assertEqual(result["target_status"], 200)
        self.assertEqual(result["version_id"], version_for(self.RAW))
        self.assertEqual(result["counts"]["anchors"], 2)
        self.assertEqual(result["counts"]["usage"], 2)
        self.assertEqual(transport.call_count, 1)
        self.assertEqual(self.repo.get_provider_usage("tavily", PERIOD), 2)
        paragraphs = self.repo.get_paragraphs(pid.lower(), result["version_id"])
        self.assertIn("Extracted paragraph one", paragraphs[0]["text"])
        self.assertEqual(self.repo.get_collection_approval(pid)["state"], "approved")
        run = self.repo.get_collection_run("run-tv-1")
        self.assertEqual(run["status"], "success")
        self.assertEqual(run["report"]["counts"]["usage"], 2)
        self.assertEqual(run["provider"], "tavily")
        rendered = json.dumps(run, ensure_ascii=False) + json.dumps(result, ensure_ascii=False)
        self.assertNotIn(SECRET_API_KEY, rendered)
        self.assertNotIn("Extracted paragraph", rendered)

    def test_tavily_extract_disabled_missing_key_budget_and_failure(self):
        cfg_on = tavily_config(enabled=True)

        # Disabled: no transport call, reapproval + failed run.
        pid = self.make_proposal("https://example.org/extract/disabled")
        self.approve(pid, path="tavily_extract")
        dead = mock.Mock(side_effect=AssertionError("transport called"))
        with self.assertRaises(service.CollectionError) as ctx:
            service.collect(
                self.repo, pid, config=tavily_config(enabled=False),
                idempotency_key="tvf-1", run_id="run-tvf-1",
                api_key=SECRET_API_KEY, transport=dead,
            )
        self.assertEqual(ctx.exception.reason, "disabled")
        self.assertEqual(dead.call_count, 0)
        self.assertEqual(self.repo.get_collection_approval(pid)["state"], "reapproval_required")
        self.assertEqual(self.repo.get_collection_approval(pid)["failure_reason"], "disabled")
        self.assertEqual(self.repo.get_collection_run("run-tvf-1")["status"], "failed")

        # Missing API key.
        pid2 = self.make_proposal("https://example.org/extract/nokey")
        self.approve(pid2, path="tavily_extract")
        with mock.patch.dict(os.environ, {"TAVILY_API_KEY": ""}):
            with self.assertRaises(service.CollectionError) as ctx:
                service.collect(
                    self.repo, pid2, config=cfg_on, idempotency_key="tvf-2",
                    run_id="run-tvf-2", api_key=None, transport=dead,
                )
        self.assertEqual(ctx.exception.reason, "missing_api_key")
        self.assertEqual(dead.call_count, 0)
        approval2 = self.repo.get_collection_approval(pid2)
        self.assertEqual(approval2["state"], "reapproval_required")
        self.assertEqual(approval2["failure_reason"], "missing_api_key")
        self.assertEqual(self.repo.list_versions(pid2.lower()), [])
        failed2 = self.repo.get_collection_run("run-tvf-2")
        self.assertEqual(failed2["status"], "failed")
        self.assertEqual(failed2["failure_reason"], "missing_api_key")
        self.assertNotIn("tvf-2-secret", json.dumps(failed2, ensure_ascii=False))

        # Budget exhausted before any request.
        pid3 = self.make_proposal("https://example.org/extract/budget")
        self.approve(pid3, path="tavily_extract")
        with self.assertRaises(service.CollectionError) as ctx:
            service.collect(
                self.repo, pid3, config=tavily_config(enabled=True, monthly_free_credit_ceiling=0),
                idempotency_key="tvf-3", run_id="run-tvf-3",
                api_key=SECRET_API_KEY, transport=dead,
            )
        self.assertEqual(ctx.exception.reason, "budget_exhausted")
        self.assertEqual(dead.call_count, 0)
        self.assertEqual(self.repo.get_collection_approval(pid3)["state"], "reapproval_required")
        self.assertEqual(
            self.repo.get_collection_approval(pid3)["failure_reason"], "budget_exhausted"
        )
        self.assertEqual(self.repo.list_versions(pid3.lower()), [])
        self.assertEqual(
            self.repo.get_collection_run("run-tvf-3")["failure_reason"], "budget_exhausted"
        )

        # Adapter failure (invalid response) is safe and records reapproval.
        pid4 = self.make_proposal("https://example.org/extract/badresponse")
        self.approve(pid4, path="tavily_extract")
        bad = mock.Mock(return_value={"results": [], "usage": None})
        with self.assertRaises(service.CollectionError) as ctx:
            service.collect(
                self.repo, pid4, config=cfg_on, idempotency_key="tvf-4",
                run_id="run-tvf-4", api_key=SECRET_API_KEY, transport=bad,
            )
        self.assertEqual(ctx.exception.reason, "invalid_response")
        approval4 = self.repo.get_collection_approval(pid4)
        self.assertEqual(approval4["state"], "reapproval_required")
        self.assertEqual(approval4["failure_reason"], "invalid_response")
        self.assertEqual(self.repo.list_versions(pid4.lower()), [])
        self.assertEqual(self.repo.get_collection_run("run-tvf-4")["status"], "failed")
        self.assertNotIn(SECRET_API_KEY, json.dumps(
            self.repo.get_collection_run("run-tvf-4"), ensure_ascii=False
        ))


# ---------------------------------------------------------------------------
# collect: manual_import
# ---------------------------------------------------------------------------

class CollectManualImportTests(ServiceTestCase):
    def test_manual_utf8_bom_file_ingests_without_leaking_path(self):
        pid = self.make_proposal("https://example.org/manual/ok")
        self.approve(pid, path="manual_import")
        raw = (
            b"\xef\xbb\xbf"
            + "Manual paragraph one is long enough.\n\nManual paragraph two is also long enough.\n".encode("utf-8")
        )
        source_file = self.tmp / "manual_input_secret_name.txt"
        source_file.write_bytes(raw)
        decoded = raw.decode("utf-8-sig")
        result = service.collect(
            self.repo, pid, input_path=str(source_file),
            idempotency_key="mn-1", run_id="run-mn-1",
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["provider"], "manual")
        self.assertEqual(result["execution_mode"], "local")
        self.assertEqual(result["version_id"], version_for(decoded))
        self.assertEqual(result["counts"]["anchors"], 2)
        self.assertEqual(result["collection_path"], "manual_import")
        paragraphs = self.repo.get_paragraphs(pid.lower(), result["version_id"])
        self.assertIn("Manual paragraph one is long enough.", paragraphs[0]["text"])
        self.assertIn("Manual paragraph two is also long enough.", paragraphs[1]["text"])
        versions = self.repo.list_versions(pid.lower())
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["source_ref"], f"manual://{pid}")
        self.assertNotIn(str(source_file), versions[0]["source_ref"])
        self.assertNotIn(str(self.tmp), versions[0]["source_ref"])
        run = self.repo.get_collection_run("run-mn-1")
        self.assertEqual(run["status"], "success")
        rendered = json.dumps(run, ensure_ascii=False) + json.dumps(result, ensure_ascii=False)
        self.assertNotIn("manual_input_secret_name", rendered)
        self.assertNotIn(str(self.tmp), rendered)
        self.assertNotIn("Manual paragraph", rendered)
        self.assertEqual(self.repo.get_collection_approval(pid)["state"], "approved")

    def test_manual_import_rejections_are_safe_and_reapproval(self):
        non_utf8 = self.tmp / "manual_non_utf8_secret.bin"
        non_utf8.write_bytes(b"\xff\xfe\x00\x01\x80\x81")
        huge = self.tmp / "manual_huge_secret.txt"
        huge.write_bytes(b"a" * (service.MANUAL_IMPORT_MAX_BYTES + 5))
        empty = self.tmp / "manual_empty_secret.txt"
        empty.write_bytes(b"")
        blank = self.tmp / "manual_blank_secret.txt"
        blank.write_bytes(b"   \n\n  \n")
        missing = self.tmp / "manual_missing_secret.txt"
        directory = self.tmp / "manual_dir_secret"
        directory.mkdir()
        cases = [
            (None, "missing_input"),
            ("   ", "missing_input"),
            (str(missing), "input_not_found"),
            (str(directory), "input_not_regular_file"),
            (str(non_utf8), "invalid_encoding"),
            (str(huge), "input_too_large"),
            (str(empty), "empty_content"),
            (str(blank), "empty_content"),
        ]
        for index, (input_path, reason) in enumerate(cases):
            with self.subTest(index=index, reason=reason):
                url = f"https://example.org/manual/fail/{index}"
                pid = self.make_proposal(url)
                self.approve(pid, path="manual_import")
                key = f"mn-fail-{index}"
                run_id = f"run-mn-fail-{index}"
                with self.assertRaises(service.CollectionError) as ctx:
                    service.collect(
                        self.repo, pid, input_path=input_path,
                        idempotency_key=key, run_id=run_id,
                    )
                self.assertEqual(ctx.exception.reason, reason)
                self.assertNotIn("secret", str(ctx.exception))
                self.assertNotIn(str(self.tmp), str(ctx.exception))
                approval = self.repo.get_collection_approval(pid)
                self.assertEqual(approval["state"], "reapproval_required")
                self.assertEqual(approval["failure_reason"], reason)
                self.assertEqual(self.repo.list_versions(pid.lower()), [])
                failed = self.repo.get_collection_run(run_id)
                self.assertEqual(failed["status"], "failed")
                self.assertEqual(failed["failure_reason"], reason)
                self.assertNotIn(str(self.tmp), json.dumps(failed, ensure_ascii=False))
                self.assertNotIn("secret.txt", json.dumps(failed, ensure_ascii=False))
                self.assertNotIn("secret.bin", json.dumps(failed, ensure_ascii=False))

    def test_raw_retention_denied_stores_no_text_anywhere(self):
        pid = self.make_proposal("https://example.org/manual/denied")
        self.approve(pid, path="manual_import", raw_retention="denied")
        secret_body = (
            "SECRET-RAW-BODY-PARAGRAPH-ONE-xyz is long enough.\n\n"
            "SECRET-RAW-BODY-PARAGRAPH-TWO-xyz is also long enough."
        )
        source_file = self.tmp / "manual_denied_secret.txt"
        source_file.write_bytes(secret_body.encode("utf-8"))
        result = service.collect(
            self.repo, pid, input_path=str(source_file),
            idempotency_key="mn-deny-1", run_id="run-mn-deny-1",
        )
        self.assertEqual(result["status"], "success")
        vid = version_for(secret_body)
        self.assertEqual(result["version_id"], vid)
        self.assertEqual([a["anchor"] for a in self.repo.list_anchors(pid.lower(), vid)],
                         ["p0001", "p0002"])
        with self.assertRaises(NotFound):
            self.repo.get_paragraphs(pid.lower(), vid)

        connection = sqlite3.connect(str(self.db_path))
        try:
            row = connection.execute(
                "SELECT raw_retention,normalized_text FROM source_contents "
                "WHERE source_id=? AND version_id=?",
                (pid.lower(), vid),
            ).fetchone()
            self.assertEqual(row[0], "denied")
            self.assertIsNone(row[1])
            events = connection.execute("SELECT payload_json FROM events").fetchall()
            reports = connection.execute(
                "SELECT report_json,warnings_json FROM collection_runs"
            ).fetchall()
        finally:
            connection.close()
        for (payload,) in events:
            self.assertNotIn("SECRET-RAW-BODY", payload)
        for report_json, warnings_json in reports:
            self.assertNotIn("SECRET-RAW-BODY", report_json)
            self.assertNotIn("SECRET-RAW-BODY", warnings_json)
        rendered = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("SECRET-RAW-BODY", rendered)
        self.assertNotIn(str(self.tmp), rendered)
        run = self.repo.get_collection_run("run-mn-deny-1")
        self.assertNotIn("SECRET-RAW-BODY", json.dumps(run, ensure_ascii=False))
        self.assertEqual(self.repo.get_collection_approval(pid)["raw_retention"], "denied")
        self.assertEqual(self.repo.get_collection_approval(pid)["state"], "approved")


# ---------------------------------------------------------------------------
# collect: dry-run, approval gate, ingest failure
# ---------------------------------------------------------------------------

class CollectGateAndDryRunTests(ServiceTestCase):
    def test_dry_run_zero_network_zero_write_and_approval_unchanged(self):
        pid = self.make_proposal("https://example.org/direct/dry")
        self.approve(pid, path="direct_origin_fetch")
        before_approval = self.repo.get_collection_approval(pid)
        before_runs = self.repo.list_collection_runs()
        before_versions = self.repo.list_versions(pid.lower())
        dead = mock.Mock(side_effect=AssertionError("transport called"))
        with no_network_patches()[0], no_network_patches()[1]:
            report = service.collect(
                self.repo, pid, config=direct_config(["example.org"]),
                dry_run=True, run_id="run-dry-echo", transport=dead,
                idempotency_key=None, api_key=None,
            )
        self.assertEqual(report, {
            "command": "collect",
            "status": "dry_run",
            "proposal_id": pid,
            "collection_path": "direct_origin_fetch",
            "provider": "direct_origin",
            "network_calls": 0,
            "counts": {"ingest": 0},
            "warnings": [],
            "run_id": "run-dry-echo",
        })
        self.assertEqual(dead.call_count, 0)
        self.assertEqual(self.repo.get_collection_approval(pid), before_approval)
        self.assertEqual(self.repo.list_collection_runs(), before_runs)
        self.assertEqual(self.repo.list_versions(pid.lower()), before_versions)

        # Manual dry-run does not require input_path either.
        pid_m = self.make_proposal("https://example.org/manual/dry")
        self.approve(pid_m, path="manual_import")
        manual = service.collect(
            self.repo, pid_m, dry_run=True, input_path=None, transport=dead,
        )
        self.assertEqual(manual["status"], "dry_run")
        self.assertEqual(manual["provider"], "manual")
        self.assertEqual(manual["collection_path"], "manual_import")
        self.assertNotIn("run_id", manual)
        self.assertEqual(dead.call_count, 0)

    def test_approval_gate_rejects_missing_or_denied_or_unknown(self):
        pid = self.make_proposal("https://example.org/gate/noapproval")
        with self.assertRaises(NotFound):
            service.collect(self.repo, pid, dry_run=True)
        with self.assertRaises(NotFound):
            service.collect(self.repo, pid, idempotency_key="gate-0")

        pid_denied = self.make_proposal("https://example.org/gate/denied")
        self.approve(pid_denied, path="manual_import", access="denied")
        before = self.repo.get_collection_approval(pid_denied)
        for dry_run in (False, True):
            with self.assertRaises(service.CollectionError) as ctx:
                service.collect(
                    self.repo, pid_denied, dry_run=dry_run,
                    idempotency_key="gate-1", run_id="run-gate-1",
                )
            self.assertEqual(ctx.exception.reason, "not_approved")
        self.assertEqual(self.repo.get_collection_approval(pid_denied), before)
        self.assertEqual(self.repo.get_collection_approval(pid_denied)["state"], "approved")
        denied_runs = self.repo.list_collection_runs(proposal_id=pid_denied)
        self.assertEqual([run["command"] for run in denied_runs], ["approve-source"])

        pid_proc = self.make_proposal("https://example.org/gate/processing")
        self.approve(pid_proc, path="manual_import", processing="unknown")
        with self.assertRaises(service.CollectionError) as ctx:
            service.collect(self.repo, pid_proc, dry_run=True)
        self.assertEqual(ctx.exception.reason, "not_approved")

        pid_ret = self.make_proposal("https://example.org/gate/retention")
        self.approve(pid_ret, path="manual_import", raw_retention="unknown")
        before_ret = self.repo.get_collection_approval(pid_ret)
        with self.assertRaises(service.CollectionError) as ctx:
            service.collect(
                self.repo, pid_ret, idempotency_key="gate-2", run_id="run-gate-2",
            )
        self.assertEqual(ctx.exception.reason, "not_approved")
        self.assertEqual(self.repo.get_collection_approval(pid_ret), before_ret)
        self.assertEqual(
            len(self.repo.list_collection_runs(proposal_id=pid_ret)), 1
        )

    def test_ingest_failure_rolls_back_and_marks_reapproval(self):
        pid = self.make_proposal("https://example.org/manual/revoked")
        self.approve(pid, path="manual_import")
        self.repo.revoke(pid.lower(), "local", idempotency_key="revoke-local-1")
        source_file = self.tmp / "manual_revoked.txt"
        source_file.write_text(
            "Revoked source paragraph one is long enough.\n\n"
            "Revoked source paragraph two is also long enough.",
            encoding="utf-8",
        )
        with self.assertRaises(service.CollectionError) as ctx:
            service.collect(
                self.repo, pid, input_path=str(source_file),
                idempotency_key="mn-ing-1", run_id="run-mn-ing-1",
            )
        self.assertEqual(ctx.exception.reason, "ingest_failed")
        self.assertEqual(str(ctx.exception), "ingest_failed")
        self.assertEqual(self.repo.list_versions(pid.lower()), [])
        approval = self.repo.get_collection_approval(pid)
        self.assertEqual(approval["state"], "reapproval_required")
        self.assertEqual(approval["failure_reason"], "ingest_failed")
        failed = self.repo.get_collection_run("run-mn-ing-1")
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["failure_reason"], "ingest_failed")
        self.assertNotIn("Revoked source paragraph", json.dumps(failed, ensure_ascii=False))
        self.assertNotIn(str(self.tmp), json.dumps(failed, ensure_ascii=False))
        # The failed ingest may not leave a usage or version row behind.
        connection = sqlite3.connect(str(self.db_path))
        try:
            counts = connection.execute(
                "SELECT (SELECT COUNT(*) FROM source_versions),"
                " (SELECT COUNT(*) FROM source_anchors),"
                " (SELECT COUNT(*) FROM provider_usage)"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(tuple(counts), (0, 0, 0))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

class CollectionCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "nml.sqlite3"
        self._counter = 0

    def key(self, prefix: str = "k") -> str:
        self._counter += 1
        return f"{prefix}{self._counter}"

    def run_raw(self, *args, env=None):
        argv = ["--db", str(self.db_path), *args]
        environment = {
            "STORYLOOM_COLLECTION_CONFIG": "",
            "TAVILY_API_KEY": "",
        }
        if env:
            environment.update(env)
        out = io.StringIO()
        with mock.patch.dict(os.environ, environment):
            with contextlib.redirect_stdout(out):
                rc = nml_cli.main(argv)
        return rc, out.getvalue()

    def cli(self, *args, env=None):
        rc, text = self.run_raw(*args, env=env)
        lines = [line for line in text.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, f"expected one JSON line, got {text!r}")
        return rc, json.loads(lines[0]), text

    def seed_proposal(self, url="https://example.org/approved/chapter", *,
                      title="Synthetic proposal") -> str:
        pid = proposal_id_for_url(url)
        with SourceRepository(self.db_path) as repo:
            repo.create_collection_proposal(
                pid, url, title, "Synthetic snippet.", url.split("/")[2],
                0.5, "tavily", idempotency_key="seed-" + pid[-12:],
            )
        return pid

    def write_config(self, name: str, payload: dict) -> str:
        path = self.tmp / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def test_help_outputs_and_never_creates_db(self):
        for args in (
            ("collection", "--help"),
            ("collection", "discover", "--help"),
            ("collection", "proposals", "--help"),
            ("collection", "proposal", "--help"),
            ("collection", "approval", "--help"),
            ("collection", "approve-source", "--help"),
            ("collection", "collect", "--help"),
            ("collection", "runs", "--help"),
            ("collection", "run", "--help"),
        ):
            with self.subTest(args=args):
                rc, text = self.run_raw(*args)
                self.assertEqual(rc, 0, text)
                self.assertIn("usage:", text)
        self.assertFalse(self.db_path.exists())

    def test_discover_dry_run_does_not_create_db_and_works_when_db_exists(self):
        local_config = ROOT / "config" / "collection.local.json"
        existed_before = local_config.exists()
        rc, payload, text = self.cli(
            "collection", "discover", "--query", "synthetic query", "--dry-run"
        )
        self.assertEqual(rc, 2, text)
        self.assertEqual(payload["error_code"], "not_found")
        self.assertFalse(self.db_path.exists())

        with SourceRepository(self.db_path) as repo:
            repo.register("src-1", "Synthetic", idempotency_key="reg-1")
        rc, payload, text = self.cli(
            "collection", "discover", "--query", "synthetic query", "--dry-run"
        )
        self.assertEqual(rc, 0, text)
        result = payload["result"]
        self.assertEqual(result["command"], "discover")
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(result["provider"], "tavily")
        self.assertEqual(result["network_calls"], 0)
        self.assertFalse(result["provider_enabled"])
        self.assertEqual(result["counts"], {"proposals": 0, "duplicates": 0, "rejected": 0})
        self.assertEqual(local_config.exists(), existed_before)

        cfg_path = self.write_config("enabled-config.json", tavily_config(enabled=True))
        rc, payload, text = self.cli(
            "collection", "discover", "--query", "synthetic query", "--dry-run",
            "--config", cfg_path, "--run-id", "run-dry-echo",
        )
        self.assertEqual(rc, 0, text)
        self.assertTrue(payload["result"]["provider_enabled"])
        self.assertEqual(payload["result"]["run_id"], "run-dry-echo")
        # Dry-run wrote nothing.
        with SourceRepository(self.db_path) as repo:
            self.assertEqual(repo.list_collection_runs(), [])
            self.assertEqual(repo.list_collection_proposals(), [])

    def test_readonly_commands_missing_db_are_not_found_without_creating_db(self):
        commands = (
            ("collection", "proposals"),
            ("collection", "proposal", "PROP-1"),
            ("collection", "approval", "PROP-1"),
            ("collection", "runs"),
            ("collection", "run", "run-1"),
        )
        for args in commands:
            with self.subTest(args=args):
                rc, payload, text = self.cli(*args)
                self.assertEqual(rc, 2, text)
                self.assertEqual(payload["error_code"], "not_found")
                self.assertFalse(payload["ok"])
                self.assertNotIn("Traceback", text)
                self.assertFalse(self.db_path.exists())

    def test_write_commands_require_key_without_creating_db(self):
        cases = (
            ("collection", "discover", "--query", "synthetic query"),
            ("collection", "collect", "PROP-1"),
            ("collection", "approve-source", "PROP-1", "--path", "manual_import",
             "--access", "allowed", "--processing", "allowed",
             "--raw-retention", "allowed", "--rights-basis", "Synthetic rights",
             "--reviewer", "Reviewer One"),
        )
        for args in cases:
            with self.subTest(args=args):
                rc, payload, text = self.cli(*args)
                self.assertEqual(rc, 2, text)
                self.assertEqual(payload["error_code"], "invalid_args")
                self.assertFalse(payload["ok"])
                self.assertFalse(self.db_path.exists())
        rc, payload, text = self.cli("collection", "collect", "PROP-1", "--dry-run")
        self.assertEqual(rc, 2, text)
        self.assertEqual(payload["error_code"], "not_found")
        self.assertFalse(self.db_path.exists())

    def test_approve_read_flow_and_dry_run(self):
        pid = self.seed_proposal()
        rc, payload, text = self.cli("collection", "proposals")
        self.assertEqual(rc, 0, text)
        self.assertEqual(len(payload["result"]), 1)
        self.assertEqual(payload["result"][0]["proposal_id"], pid)
        rc, payload, text = self.cli("collection", "proposal", pid)
        self.assertEqual(rc, 0, text)
        self.assertEqual(payload["result"]["proposal_id"], pid)
        self.assertIsNone(payload["result"]["approval"])
        rc, payload, text = self.cli("collection", "approval", pid)
        self.assertEqual(rc, 2, text)
        self.assertEqual(payload["error_code"], "not_found")

        rc, payload, text = self.cli(
            "collection", "approve-source", pid, "--path", "manual_import",
            "--access", "allowed", "--processing", "allowed",
            "--raw-retention", "allowed", "--rights-basis", "Synthetic rights basis",
            "--reviewer", "Reviewer One", "--run-id", "run-ap-cli",
            "--key", "ap-cli-1",
        )
        self.assertEqual(rc, 0, text)
        result = payload["result"]
        self.assertEqual(result["proposal_id"], pid)
        self.assertEqual(result["source_id"], pid.lower())
        self.assertEqual(result["state"], "approved")
        self.assertEqual(result["path"], "manual_import")
        self.assertEqual(result["access"], "allowed")
        self.assertEqual(result["processing"], "allowed")
        self.assertEqual(result["raw_retention"], "allowed")
        self.assertEqual(result["rights_basis"], "Synthetic rights basis")
        self.assertEqual(result["reviewer"], "Reviewer One")
        self.assertEqual(result["approval_revision"], 1)
        self.assertEqual(result["run_id"], "run-ap-cli")

        rc, payload, text = self.cli("collection", "proposal", pid)
        self.assertEqual(rc, 0, text)
        self.assertEqual(payload["result"]["approval"]["state"], "approved")
        rc, payload, text = self.cli("collection", "approval", pid)
        self.assertEqual(rc, 0, text)
        self.assertEqual(payload["result"]["collection_path"], "manual_import")
        rc, payload, text = self.cli("collection", "runs", "--proposal-id", pid)
        self.assertEqual(rc, 0, text)
        self.assertEqual([run["run_id"] for run in payload["result"]], ["run-ap-cli"])
        self.assertEqual(payload["result"][0]["command"], "approve-source")
        rc, payload, text = self.cli("collection", "run", "run-ap-cli")
        self.assertEqual(rc, 0, text)
        self.assertEqual(payload["result"]["command"], "approve-source")
        self.assertEqual(payload["result"]["report"]["counts"], {"approved": 1})

        rc, payload, text = self.cli(
            "collection", "collect", pid, "--dry-run", "--run-id", "run-dry-1"
        )
        self.assertEqual(rc, 0, text)
        dry = payload["result"]
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual(dry["provider"], "manual")
        self.assertEqual(dry["collection_path"], "manual_import")
        self.assertEqual(dry["network_calls"], 0)
        self.assertEqual(dry["counts"], {"ingest": 0})
        self.assertEqual(dry["run_id"], "run-dry-1")
        self.assertNotIn(str(self.tmp), text)

        # Invalid choice is an argument error and does not modify the DB.
        rc, payload, text = self.cli(
            "collection", "approve-source", pid, "--path", "not_a_path",
            "--access", "allowed", "--processing", "allowed",
            "--raw-retention", "allowed", "--rights-basis", "Synthetic rights",
            "--reviewer", "Reviewer One", "--key", "ap-bad-choice",
        )
        self.assertEqual(rc, 2, text)
        self.assertEqual(payload["error_code"], "invalid_args")
        # Host-path rights basis is rejected by the repository and never leaked.
        rc, payload, text = self.cli(
            "collection", "approve-source", pid, "--path", "manual_import",
            "--access", "allowed", "--processing", "allowed",
            "--raw-retention", "allowed", "--rights-basis", "C:\\secret\\rights.txt",
            "--reviewer", "Reviewer One", "--key", "ap-bad-rights",
        )
        self.assertEqual(rc, 2, text)
        self.assertEqual(payload["error_code"], "invalid_input")
        self.assertNotIn("C:\\secret", text)
        self.assertNotIn("secret", text)
        with SourceRepository(self.db_path, initialize=False) as repo:
            approval = repo.get_collection_approval(pid)
        self.assertEqual(approval["approval_revision"], 1)
        self.assertEqual(approval["rights_basis"], "Synthetic rights basis")

    def test_cli_collect_manual_success_and_replay(self):
        pid = self.seed_proposal("https://example.org/manual/cli")
        rc, payload, text = self.cli(
            "collection", "approve-source", pid, "--path", "manual_import",
            "--access", "allowed", "--processing", "allowed",
            "--raw-retention", "allowed", "--rights-basis", "Synthetic rights basis",
            "--reviewer", "Reviewer One", "--run-id", "run-ap-cli-m",
            "--key", "ap-cli-m1",
        )
        self.assertEqual(rc, 0, text)
        body = "CLI manual paragraph one is long enough.\n\nCLI manual paragraph two is also long enough.\n"
        source_file = self.tmp / "cli_manual_secret_input.txt"
        source_file.write_bytes(b"\xef\xbb\xbf" + body.encode("utf-8"))
        expected_vid = version_for(body)
        rc, payload, text = self.cli(
            "collection", "collect", pid, "--input", str(source_file),
            "--run-id", "run-cli-m", "--key", "cli-m-1",
        )
        self.assertEqual(rc, 0, text)
        result = payload["result"]
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["proposal_id"], pid)
        self.assertEqual(result["source_id"], pid.lower())
        self.assertEqual(result["version_id"], expected_vid)
        self.assertEqual(result["collection_path"], "manual_import")
        self.assertEqual(result["provider"], "manual")
        self.assertEqual(result["execution_mode"], "local")
        self.assertEqual(result["target_status"], 200)
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["run_id"], "run-cli-m")
        self.assertNotIn("CLI manual paragraph", text)
        self.assertNotIn("cli_manual_secret_input", text)
        self.assertNotIn(str(self.tmp), text)
        self.assertNotIn("Traceback", text)

        rc, payload, text = self.cli("collection", "run", "run-cli-m")
        self.assertEqual(rc, 0, text)
        self.assertEqual(payload["result"]["command"], "collect")
        self.assertEqual(payload["result"]["status"], "success")
        self.assertNotIn("CLI manual paragraph", text)

        # Replaying the same key/run is idempotent and creates no new version.
        rc, payload, text = self.cli(
            "collection", "collect", pid, "--input", str(source_file),
            "--run-id", "run-cli-m", "--key", "cli-m-1",
        )
        self.assertEqual(rc, 0, text)
        self.assertEqual(payload["result"]["version_id"], expected_vid)
        with SourceRepository(self.db_path, initialize=False) as repo:
            self.assertEqual(len(repo.list_versions(pid.lower())), 1)
            collect_runs = [
                run for run in repo.list_collection_runs(proposal_id=pid)
                if run["command"] == "collect"
            ]
            self.assertEqual([run["run_id"] for run in collect_runs], ["run-cli-m"])
            self.assertEqual(repo.get_collection_approval(pid)["state"], "approved")

    def test_cli_discover_success_and_failure_with_mocked_adapter(self):
        cfg_path = self.write_config("tavily-config.json", tavily_config(enabled=True))
        found_url = "https://example.org/found/article"
        found_pid = proposal_id_for_url(found_url)
        fake_search = mock.Mock(return_value={
            "items": [{
                "proposal_id": found_pid,
                "url": found_url,
                "title": "Found proposal",
                "snippet": "Found snippet.",
                "domain": "example.org",
                "score": 0.4,
            }],
            "rejected": [],
            "usage": 1,
        })
        with mock.patch("storyloom.collection.service.tavily_search", fake_search):
            rc, payload, text = self.cli(
                "collection", "discover", "--query", "synthetic query",
                "--config", cfg_path, "--key", "cli-disc-1",
                env={"TAVILY_API_KEY": SECRET_API_KEY},
            )
        self.assertEqual(rc, 0, text)
        result = payload["result"]
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["provider"], "tavily")
        self.assertEqual(result["counts"], {
            "proposals": 1, "duplicates": 0, "rejected": 0, "usage": 1,
        })
        self.assertEqual(result["items"], [{"proposal_id": found_pid, "status": "created"}])
        self.assertTrue(result["run_id"].startswith("run-"))
        self.assertNotIn(SECRET_API_KEY, text)
        self.assertNotIn("synthetic query", text)
        self.assertEqual(fake_search.call_count, 1)
        call = fake_search.call_args
        self.assertEqual(call.args[0], "synthetic query")
        self.assertEqual(call.kwargs["api_key"], SECRET_API_KEY)
        self.assertEqual(call.kwargs["transport"], None)
        self.assertTrue(call.args[1]["enabled"])
        with SourceRepository(self.db_path, initialize=False) as repo:
            self.assertEqual(repo.get_collection_proposal(found_pid)["title"], "Found proposal")
            self.assertEqual(repo.get_provider_usage("tavily", PERIOD), 1)
            self.assertEqual(repo.get_collection_run(result["run_id"])["status"], "success")

        # Adapter failure maps to a safe blocked payload and a failed run.
        failing_search = mock.Mock(side_effect=TavilyError("api_error"))
        with mock.patch("storyloom.collection.service.tavily_search", failing_search):
            rc, payload, text = self.cli(
                "collection", "discover", "--query", "synthetic query",
                "--config", cfg_path, "--key", "cli-disc-2",
                env={"TAVILY_API_KEY": SECRET_API_KEY},
            )
        self.assertEqual(rc, 2, text)
        self.assertEqual(payload, {
            "status": "blocked",
            "ok": False,
            "error_code": "collection_blocked",
            "message": "collection operation blocked",
            "failure_reason": "api_error",
        })
        self.assertNotIn(SECRET_API_KEY, text)
        self.assertNotIn(str(self.tmp), text)
        with SourceRepository(self.db_path, initialize=False) as repo:
            failed = [run for run in repo.list_collection_runs() if run["status"] == "failed"]
            self.assertEqual(len(failed), 1)
            self.assertEqual(failed[0]["failure_reason"], "api_error")

        # Patching the adapter module function directly also works.
        module_search = mock.Mock(return_value={"items": [], "rejected": [], "usage": None})
        with mock.patch("storyloom.collection.tavily.search", module_search):
            rc, payload, text = self.cli(
                "collection", "discover", "--query", "another synthetic query",
                "--config", cfg_path, "--key", "cli-disc-3",
                env={"TAVILY_API_KEY": SECRET_API_KEY},
            )
        self.assertEqual(rc, 0, text)
        self.assertEqual(module_search.call_count, 1)
        self.assertEqual(payload["result"]["counts"]["usage"], None)

    def test_cli_collect_firecrawl_success_and_failure_are_safe(self):
        cfg_path = self.write_config("firecrawl-config.json", firecrawl_config())
        pid = self.seed_proposal("https://example.org/approved/cli-success")
        rc, payload, text = self.cli(
            "collection", "approve-source", pid, "--path", "firecrawl_scrape",
            "--access", "allowed", "--processing", "allowed",
            "--raw-retention", "allowed", "--rights-basis", "Synthetic rights basis",
            "--reviewer", "Reviewer One", "--key", "ap-cli-fc1",
        )
        self.assertEqual(rc, 0, text)
        fake_result = {
            "requested_url": "https://example.org/approved/cli-success",
            "resolved_url": "https://example.org/approved/cli-success",
            "title": "Synthetic title",
            "markdown": (
                "CLI firecrawl paragraph one is long enough.\n\n"
                "CLI firecrawl paragraph two is also long enough."
            ),
            "target_status": 200,
            "provider": "firecrawl",
            "execution_mode": "local",
            "upstream_version": "firecrawl-local cli",
            "warnings": ["Benign CLI warning."],
        }
        fake_fetch = mock.Mock(return_value=fake_result)
        with mock.patch("storyloom.collection.service.firecrawl_fetch", fake_fetch):
            rc, payload, text = self.cli(
                "collection", "collect", pid, "--config", cfg_path,
                "--run-id", "run-cli-fc", "--key", "cli-fc-1",
            )
        self.assertEqual(rc, 0, text)
        result = payload["result"]
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["provider"], "firecrawl")
        self.assertEqual(result["execution_mode"], "local")
        self.assertEqual(result["upstream_version"], "firecrawl-local cli")
        self.assertEqual(result["target_status"], 200)
        self.assertEqual(result["warnings"], ["Benign CLI warning."])
        self.assertEqual(result["version_id"], version_for(fake_result["markdown"]))
        self.assertEqual(fake_fetch.call_count, 1)
        fetch_args = fake_fetch.call_args
        self.assertEqual(fetch_args.args[0], "https://example.org/approved/cli-success")
        self.assertEqual(fetch_args.args[1]["max_attempts"], 1)
        self.assertEqual(fetch_args.args[1]["max_body_bytes"], 2_000_000)
        self.assertTrue(fetch_args.args[2]["enabled"])
        self.assertEqual(fetch_args.kwargs["transport"], None)
        self.assertNotIn("CLI firecrawl paragraph", text)
        self.assertNotIn(cfg_path, text)
        self.assertNotIn(str(self.tmp), text)
        with SourceRepository(self.db_path, initialize=False) as repo:
            paragraphs = repo.get_paragraphs(pid.lower(), result["version_id"])
            self.assertIn("CLI firecrawl paragraph one", paragraphs[0]["text"])
            self.assertEqual(repo.get_collection_approval(pid)["state"], "approved")

        # Adapter failure: blocked JSON, safe token, reapproval + failed run.
        pid_fail = self.seed_proposal("https://example.org/approved/cli-failure")
        rc, payload, text = self.cli(
            "collection", "approve-source", pid_fail, "--path", "firecrawl_scrape",
            "--access", "allowed", "--processing", "allowed",
            "--raw-retention", "allowed", "--rights-basis", "Synthetic rights basis",
            "--reviewer", "Reviewer One", "--key", "ap-cli-fc2",
        )
        self.assertEqual(rc, 0, text)
        failing_fetch = mock.Mock(side_effect=FirecrawlError("target_status=403"))
        with mock.patch("storyloom.collection.service.firecrawl_fetch", failing_fetch):
            rc, payload, text = self.cli(
                "collection", "collect", pid_fail, "--config", cfg_path,
                "--run-id", "run-cli-fc-fail", "--key", "cli-fc-fail-1",
            )
        self.assertEqual(rc, 2, text)
        self.assertEqual(payload, {
            "status": "blocked",
            "ok": False,
            "error_code": "collection_blocked",
            "message": "collection operation blocked",
            "failure_reason": "target_status=403",
        })
        self.assertNotIn("SECRET", text)
        self.assertNotIn(cfg_path, text)
        self.assertNotIn(str(self.tmp), text)
        with SourceRepository(self.db_path, initialize=False) as repo:
            approval = repo.get_collection_approval(pid_fail)
            self.assertEqual(approval["state"], "reapproval_required")
            self.assertEqual(approval["failure_reason"], "target_status=403")
            self.assertEqual(approval["collection_path"], "firecrawl_scrape")
            self.assertEqual(repo.list_versions(pid_fail.lower()), [])
            failed = repo.get_collection_run("run-cli-fc-fail")
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["failure_reason"], "target_status=403")

    def test_cli_collect_tavily_missing_key_is_blocked_without_network(self):
        cfg_path = self.write_config("tavily-collect-config.json", tavily_config(enabled=True))
        pid = self.seed_proposal("https://example.org/extract/cli-nokey")
        rc, payload, text = self.cli(
            "collection", "approve-source", pid, "--path", "tavily_extract",
            "--access", "allowed", "--processing", "allowed",
            "--raw-retention", "allowed", "--rights-basis", "Synthetic rights basis",
            "--reviewer", "Reviewer One", "--key", "ap-cli-tv1",
        )
        self.assertEqual(rc, 0, text)
        with no_network_patches()[0], no_network_patches()[1]:
            rc, payload, text = self.cli(
                "collection", "collect", pid, "--config", cfg_path,
                "--run-id", "run-cli-tv-nokey", "--key", "cli-tv-nokey-1",
                env={"TAVILY_API_KEY": ""},
            )
        self.assertEqual(rc, 2, text)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["error_code"], "collection_blocked")
        self.assertEqual(payload["failure_reason"], "missing_api_key")
        with SourceRepository(self.db_path, initialize=False) as repo:
            approval = repo.get_collection_approval(pid)
            self.assertEqual(approval["state"], "reapproval_required")
            self.assertEqual(approval["failure_reason"], "missing_api_key")
            self.assertEqual(repo.list_versions(pid.lower()), [])
            run = repo.get_collection_run("run-cli-tv-nokey")
            self.assertEqual(run["status"], "failed")
            self.assertEqual(run["provider"], "tavily")


if __name__ == "__main__":
    unittest.main()
