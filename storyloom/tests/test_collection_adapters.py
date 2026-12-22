"""Offline adapter tests for storyloom.collection (no real network/model/file store).

Legacy coverage was adapted from the old NML P2 / Firecrawl / direct-origin
tests; SQLite, CLI, approval records and ledger accounting live in other
layers and are intentionally not exercised here.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import socket
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from storyloom.collection import config as collection_config
from storyloom.collection import direct_origin as direct_origin_module
from storyloom.collection import firecrawl as firecrawl_module
from storyloom.collection import tavily as tavily_module
from storyloom.collection.config import (
    COLLECTION_CONFIG_ENV,
    CollectionConfigError,
    default_collection_config,
    firecrawl_section,
    load_collection_config,
    tavily_section,
)
from storyloom.collection.direct_origin import (
    DirectOriginError,
    decode_http_body,
    direct_origin_fetch,
    response_text,
    validate_direct_origin_url,
)
from storyloom.collection.firecrawl import (
    FirecrawlError,
    firecrawl_effective_max_bytes,
    firecrawl_fetch,
    firecrawl_http_transport,
    firecrawl_upstream_version,
    normalize_firecrawl_config,
    parse_firecrawl_response,
    validate_firecrawl_base_url,
    validate_firecrawl_target_url,
)
from storyloom.collection.tavily import (
    TavilyError,
    extract,
    normalize_tavily_config,
    proposal_id_for_url,
    search,
    tavily_post,
)

ROOT = Path(__file__).resolve().parents[2]
FC_URL = "https://example.org/approved/chapter"
FC_MARKDOWN = "# 合成章节标题\n\n第一段：角色发现可重复授权可以改为收费服务。\n\n第二段：需求扩张后规则机构开始追责。"
_DEFAULT = object()


def no_network():
    return (
        mock.patch("urllib.request.urlopen", side_effect=AssertionError("network called")),
        mock.patch("urllib.request.build_opener", side_effect=AssertionError("network called")),
    )


def fc_config(**overrides):
    cfg = {
        "schema_version": 1,
        "provider": "firecrawl",
        "enabled": True,
        "base_url": "http://127.0.0.1:3002",
        "mode": "local_only",
        "allow_cloud": False,
        "cloud_fallback": False,
        "timeout_seconds": 5,
        "max_attempts": 2,
        "retry_backoff_seconds": 0,
        "max_body_bytes": 2_000_000,
        "allowed_hosts": ["example.org"],
        "allowed_path_prefixes": ["/approved/"],
        "allow_subdomains": False,
        "upstream_version": "unknown",
    }
    cfg.update(overrides)
    return cfg


def fc_payload(url=None, *, markdown=_DEFAULT, status=200, success=True, source="local", warning=None, blocked=False, extra_data=None, extra_meta=None, resolved_url=None, error_code=None, top_error=None):
    url = url or FC_URL
    resolved_url = resolved_url or url
    markdown = FC_MARKDOWN if markdown is _DEFAULT else markdown
    if success is False:
        return {"success": False, "code": error_code or "BAD_REQUEST", "error": top_error or "SYNTHETIC_UPSTREAM_ERROR_BODY_DO_NOT_LEAK"}
    metadata = {"statusCode": status, "url": resolved_url, "sourceURL": url, "title": "合成章节标题", "engine": "local-fetch", "creditsUsed": 0}
    if extra_meta:
        metadata.update(extra_meta)
    data = {"markdown": markdown, "metadata": metadata}
    if source is not None:
        data["source"] = source
    if warning is not None:
        data["warning"] = warning
    if blocked:
        data["blocked"] = True
    if extra_data:
        data.update(extra_data)
    return {"success": True, "data": data}


def tv_config(**overrides):
    cfg = {
        "provider": "tavily",
        "enabled": True,
        "max_results": 5,
        "monthly_free_credit_ceiling": 1000,
        "timeout_seconds": 15,
        "max_retries": 1,
    }
    cfg.update(overrides)
    return cfg


def paragraph_count(text):
    return len([chunk for chunk in re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n")) if chunk.strip()])


class CollectionConfigTests(unittest.TestCase):
    def test_example_config_is_disabled_complete_and_gitignored(self):
        example_path = ROOT / "config" / "collection.example.json"
        example = json.loads(example_path.read_text(encoding="utf-8"))
        self.assertEqual(example["schema_version"], 1)
        self.assertEqual(example["direct_fetch_allowed_domains"], [])
        tv = example["tavily"]
        self.assertEqual(tv["provider"], "tavily")
        self.assertIs(tv["enabled"], False)
        self.assertEqual(tv["max_results"], 5)
        self.assertEqual(tv["monthly_free_credit_ceiling"], 1000)
        self.assertEqual(tv["timeout_seconds"], 15)
        self.assertEqual(tv["max_retries"], 1)
        fc = example["firecrawl"]
        self.assertEqual(fc["provider"], "firecrawl")
        self.assertIs(fc["enabled"], False)
        self.assertEqual(fc["base_url"], "http://127.0.0.1:3002")
        self.assertEqual(fc["mode"], "local_only")
        self.assertIs(fc["allow_cloud"], False)
        self.assertIs(fc["cloud_fallback"], False)
        self.assertEqual(fc["timeout_seconds"], 30)
        self.assertEqual(fc["max_attempts"], 2)
        self.assertEqual(fc["retry_backoff_seconds"], 0.2)
        self.assertEqual(fc["max_body_bytes"], 2_000_000)
        self.assertEqual(fc["allowed_hosts"], [])
        self.assertEqual(fc["allowed_path_prefixes"], [])
        self.assertIs(fc["allow_subdomains"], False)
        self.assertEqual(fc["upstream_version"], "unknown")
        self.assertIn("firecrawl-local 0.1.1", fc["pinned_upstream_version"])
        serialized = json.dumps(fc).casefold()
        for forbidden in ("api_key", "apikey", "token", "secret", "authorization"):
            self.assertNotIn(forbidden, serialized)
        gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("config/collection.local.json", gitignore.splitlines())
        # Loading the disabled example must not enable anything and must not call a transport.
        loaded = load_collection_config(example_path)
        transport = mock.Mock(side_effect=AssertionError("network called"))
        with self.assertRaises(FirecrawlError) as ctx:
            firecrawl_fetch(FC_URL, None, firecrawl_section(loaded), transport=transport)
        self.assertEqual(ctx.exception.reason, "disabled")
        self.assertEqual(transport.call_count, 0)
        tv_transport = mock.Mock(side_effect=AssertionError("network called"))
        with self.assertRaises(TavilyError) as tv_ctx:
            search("safe target words", tavily_section(loaded), api_key="SYNTHETIC_KEY", transport=tv_transport)
        self.assertEqual(tv_ctx.exception.reason, "disabled")
        self.assertEqual(tv_transport.call_count, 0)

    def test_default_local_missing_returns_all_disabled_and_ignores_example(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            example = default_collection_config()
            example["tavily"]["enabled"] = True
            example["firecrawl"]["enabled"] = True
            (root / "config" / "collection.example.json").write_text(json.dumps(example), encoding="utf-8")
            previous = os.getcwd()
            try:
                os.chdir(root)
                with mock.patch.dict(os.environ, {}, clear=True):
                    loaded = load_collection_config()
            finally:
                os.chdir(previous)
        self.assertEqual(loaded, default_collection_config())
        self.assertIs(firecrawl_section(loaded)["enabled"], False)
        self.assertIs(tavily_section(loaded)["enabled"], False)
        self.assertEqual(firecrawl_section(loaded)["allowed_hosts"], [])

    def test_explicit_env_paths_and_safe_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            custom = root / "custom.json"
            custom.write_text(json.dumps({"tavily": {"enabled": True, "max_results": 7}}), encoding="utf-8")
            loaded = load_collection_config(custom)
            self.assertTrue(tavily_section(loaded)["enabled"])
            self.assertEqual(tavily_section(loaded)["max_results"], 7)
            self.assertIs(firecrawl_section(loaded)["enabled"], False)
            previous = os.getcwd()
            try:
                os.chdir(root)
                with mock.patch.dict(os.environ, {COLLECTION_CONFIG_ENV: str(custom)}, clear=True):
                    env_loaded = load_collection_config()
                self.assertTrue(tavily_section(env_loaded)["enabled"])
                sentinel_path = root / "SENTINEL_PATH_DO_NOT_LEAK" / "missing.json"
                with mock.patch.dict(os.environ, {}, clear=True):
                    with self.assertRaises(CollectionConfigError) as ctx:
                        load_collection_config(sentinel_path)
                self.assertEqual(ctx.exception.reason, "config_not_found")
                self.assertNotIn("SENTINEL_PATH_DO_NOT_LEAK", str(ctx.exception))
                self.assertNotIn(str(root), str(ctx.exception))
                bad_json = root / "bad.json"
                bad_json.write_text("{not json SENTINEL_BODY_DO_NOT_LEAK", encoding="utf-8")
                with self.assertRaises(CollectionConfigError) as ctx:
                    load_collection_config(bad_json)
                self.assertEqual(ctx.exception.reason, "invalid_json")
                self.assertNotIn("SENTINEL_BODY_DO_NOT_LEAK", str(ctx.exception))
                non_object = root / "list.json"
                non_object.write_text("[1, 2, 3]", encoding="utf-8")
                with self.assertRaises(CollectionConfigError) as ctx:
                    load_collection_config(non_object)
                self.assertEqual(ctx.exception.reason, "invalid_config")
                with mock.patch.dict(os.environ, {COLLECTION_CONFIG_ENV: str(sentinel_path)}, clear=True):
                    with self.assertRaises(CollectionConfigError) as ctx:
                        load_collection_config()
                self.assertEqual(ctx.exception.reason, "config_not_found")
                self.assertNotIn("SENTINEL_PATH_DO_NOT_LEAK", str(ctx.exception))
            finally:
                os.chdir(previous)

    def test_sections_are_independent_defaults_and_type_tolerant(self):
        raw = {
            "tavily": {"enabled": True, "max_results": 100},
            "firecrawl": {"enabled": True, "mode": "cloud", "allowed_hosts": ["example.org"]},
        }
        snapshot = copy.deepcopy(raw)
        fc = firecrawl_section(raw)
        self.assertIs(fc["enabled"], True)
        self.assertEqual(fc["mode"], "cloud")
        self.assertEqual(fc["base_url"], "http://127.0.0.1:3002")
        self.assertIs(fc["allow_cloud"], False)
        self.assertIs(fc["cloud_fallback"], False)
        self.assertEqual(fc["allowed_hosts"], ["example.org"])
        self.assertEqual(fc["allowed_path_prefixes"], [])
        fc["allowed_hosts"].append("mutated.example")
        fc["enabled"] = "mutated"
        self.assertEqual(raw, snapshot)
        tv = tavily_section(raw)
        self.assertIs(tv["enabled"], True)
        self.assertEqual(tv["max_results"], 100)
        self.assertEqual(tv["timeout_seconds"], 15)
        tv["enabled"] = False
        self.assertEqual(raw, snapshot)
        missing = firecrawl_section({"schema_version": 1})
        self.assertEqual(missing, firecrawl_module.default_firecrawl_config())
        self.assertIs(missing["enabled"], False)
        self.assertEqual(tavily_section({"schema_version": 1}), tavily_module.default_tavily_config())
        self.assertEqual(firecrawl_section(None), firecrawl_module.default_firecrawl_config())
        self.assertEqual(tavily_section("bad"), tavily_module.default_tavily_config())
        # Wrongly typed values fall back to disabled / restrictive defaults.
        tolerant = normalize_firecrawl_config({
            "enabled": "yes", "provider": 5, "base_url": 123, "mode": 7,
            "allow_cloud": "true", "cloud_fallback": 1, "allow_subdomains": "yes",
            "timeout_seconds": "x", "max_attempts": 0, "retry_backoff_seconds": -1,
            "max_body_bytes": True, "allowed_hosts": "example.org",
            "allowed_path_prefixes": [1, "/ok/"], "upstream_version": "  ",
        })
        self.assertIs(tolerant["enabled"], False)
        self.assertEqual(tolerant["provider"], "firecrawl")
        self.assertEqual(tolerant["base_url"], "http://127.0.0.1:3002")
        self.assertEqual(tolerant["mode"], "local_only")
        self.assertIs(tolerant["allow_cloud"], False)
        self.assertIs(tolerant["cloud_fallback"], False)
        self.assertIs(tolerant["allow_subdomains"], False)
        self.assertEqual(tolerant["timeout_seconds"], 30)
        self.assertEqual(tolerant["max_attempts"], 2)
        self.assertEqual(tolerant["retry_backoff_seconds"], 0.2)
        self.assertEqual(tolerant["max_body_bytes"], 2_000_000)
        self.assertEqual(tolerant["allowed_hosts"], [])
        self.assertEqual(tolerant["allowed_path_prefixes"], ["/ok/"])
        self.assertEqual(tolerant["upstream_version"], "unknown")
        self.assertEqual(normalize_firecrawl_config(None), firecrawl_module.default_firecrawl_config())
        tv_tolerant = normalize_tavily_config({"enabled": "yes", "max_results": 0, "timeout_seconds": "x", "max_retries": -1})
        self.assertIs(tv_tolerant["enabled"], False)
        self.assertEqual(tv_tolerant["max_results"], 5)
        self.assertEqual(tv_tolerant["timeout_seconds"], 15)
        self.assertEqual(tv_tolerant["max_retries"], 1)
        self.assertEqual(normalize_tavily_config(None), tavily_module.default_tavily_config())
        self.assertEqual(collection_config.default_collection_config(), default_collection_config())


class FirecrawlAdapterTests(unittest.TestCase):
    def test_firecrawl_disabled_and_config_errors_make_no_request(self):
        transport = mock.Mock(side_effect=AssertionError("network called"))
        with no_network()[0], no_network()[1]:
            for cfg, expected in [
                (normalize_firecrawl_config({}), "disabled"),
                (fc_config(enabled=False), "disabled"),
                ("not-a-dict", "config_error"),
                (fc_config(provider="other"), "config_error"),
                (fc_config(mode="cloud"), "mode_not_allowed"),
                (fc_config(mode=None), "mode_not_allowed"),
                (fc_config(allow_cloud=True), "cloud_not_allowed"),
                (fc_config(cloud_fallback=True), "cloud_not_allowed"),
                (fc_config(timeout_seconds=0), "config_error"),
                (fc_config(timeout_seconds="x"), "config_error"),
                (fc_config(max_attempts=0), "config_error"),
                (fc_config(max_attempts=True), "config_error"),
                (fc_config(retry_backoff_seconds=-1), "config_error"),
                (fc_config(retry_backoff_seconds="x"), "config_error"),
                (fc_config(max_body_bytes=0), "config_error"),
                (fc_config(max_body_bytes=True), "config_error"),
            ]:
                with self.subTest(expected=expected, cfg=cfg):
                    with self.assertRaises(FirecrawlError) as ctx:
                        firecrawl_fetch(FC_URL, None, cfg, transport=transport)
                    self.assertEqual(ctx.exception.reason, expected)
        self.assertEqual(transport.call_count, 0)
        self.assertEqual(firecrawl_effective_max_bytes({"max_body_bytes": 5_000_000}), 2_000_000)
        self.assertEqual(firecrawl_upstream_version({"upstream_version": "  v1  "}), "v1")
        self.assertEqual(firecrawl_upstream_version({}), "unknown")
        with self.assertRaises(FirecrawlError) as ctx:
            firecrawl_effective_max_bytes({"max_body_bytes": 0})
        self.assertEqual(ctx.exception.reason, "config_error")

    def test_firecrawl_base_url_only_loopback_http_with_port(self):
        self.assertEqual(validate_firecrawl_base_url("http://127.0.0.1:3002"), "http://127.0.0.1:3002")
        self.assertEqual(validate_firecrawl_base_url("http://localhost:3002"), "http://localhost:3002")
        self.assertEqual(validate_firecrawl_base_url("http://[::1]:3002"), "http://[::1]:3002")
        self.assertEqual(validate_firecrawl_base_url("http://127.0.0.1:3002/"), "http://127.0.0.1:3002")
        for bad in ("", "   ", None, 3002):
            with self.subTest(bad=bad):
                with self.assertRaises(FirecrawlError) as ctx:
                    validate_firecrawl_base_url(bad)
                self.assertEqual(ctx.exception.reason, "config_error")
        blocked = [
            "https://api.firecrawl.dev",
            "http://127.0.0.1.evil.example:3002",
            "http://10.0.0.1:3002",
            "http://localhost.evil:3002",
            "ftp://127.0.0.1:3002",
            "http://127.0.0.1:3002/v2",
            "http://user:pass@127.0.0.1:3002",
            "http://127.0.0.1",
            "http://127.0.0.1:3002?x=1",
            "http://127.0.0.1:3002#fragment",
            "http://[::ffff:127.0.0.1]:3002",
        ]
        for bad in blocked:
            with self.subTest(bad=bad):
                with self.assertRaises(FirecrawlError) as ctx:
                    validate_firecrawl_base_url(bad)
                self.assertEqual(ctx.exception.reason, "base_url_blocked")
        transport = mock.Mock(side_effect=AssertionError("network called"))
        with no_network()[0], no_network()[1]:
            for bad in blocked:
                with self.subTest(fetch_bad=bad):
                    with self.assertRaises(FirecrawlError) as ctx:
                        firecrawl_fetch(FC_URL, None, fc_config(base_url=bad), transport=transport)
                    self.assertEqual(ctx.exception.reason, "base_url_blocked")
        self.assertEqual(transport.call_count, 0)

    def test_firecrawl_target_url_validation(self):
        cfg = fc_config()
        self.assertEqual(validate_firecrawl_target_url(FC_URL, cfg), FC_URL)
        url_with_query = "https://example.org/approved/chapter?oldid=12345"
        self.assertEqual(validate_firecrawl_target_url(url_with_query, cfg), url_with_query)
        self.assertEqual(validate_firecrawl_target_url("https://example.org/approved", cfg), "https://example.org/approved")
        self.assertEqual(validate_firecrawl_target_url("https://example.org/approved/", cfg), "https://example.org/approved/")
        self.assertEqual(validate_firecrawl_target_url("https://example.org/other", fc_config(allowed_path_prefixes=["/"])), "https://example.org/other")
        invalid_urls = [
            "https://unlisted.example/approved/page",
            "https://example.org.evil.example/approved/page",
            "https://sub.example.org/approved/page",
            "https://example.org/other/page",
            "https://example.org/approved-other/page",
            "http://example.org/approved/page",
            "https://127.0.0.1/approved/page",
            "https://localhost/approved/page",
            "https://metadata.google.internal/approved/page",
            "https://169.254.169.254/approved/page",
            "https://user:pass@example.org/approved/page",
            "https://example.org:8443/approved/page",
            "https://example.org/approved/../secret",
            "https://example.org/approved/%2e%2e/secret",
            "https://example.org/approved/./page",
            "https://example.org/approved/page#fragment",
            " https://example.org/approved/page",
            "https://example.org/approved/page\n",
            "",
            None,
            123,
        ]
        for url in invalid_urls:
            with self.subTest(url=url):
                with self.assertRaises(FirecrawlError) as ctx:
                    validate_firecrawl_target_url(url, cfg)
                self.assertEqual(ctx.exception.reason, "target_url_blocked")
        sub_url = "https://sub.example.org/approved/page"
        self.assertEqual(validate_firecrawl_target_url(sub_url, fc_config(allow_subdomains=True)), sub_url)
        with self.assertRaises(FirecrawlError) as ctx:
            validate_firecrawl_target_url(FC_URL, fc_config(allowed_hosts=[]))
        self.assertEqual(ctx.exception.reason, "target_url_blocked")
        with self.assertRaises(FirecrawlError) as ctx:
            validate_firecrawl_target_url(FC_URL, fc_config(allowed_hosts="example.org"))
        self.assertEqual(ctx.exception.reason, "target_url_blocked")
        config_errors = [
            fc_config(allowed_hosts=[123]),
            fc_config(allowed_hosts=["192.168.1.10"]),
            fc_config(allowed_hosts=["bad domain"]),
            fc_config(allow_subdomains="yes"),
            fc_config(allowed_path_prefixes="x"),
            fc_config(allowed_path_prefixes=["approved"]),
            fc_config(allowed_path_prefixes=["/approved?x=1"]),
            fc_config(allowed_path_prefixes=["/approved/../x"]),
        ]
        for bad_cfg in config_errors:
            with self.subTest(cfg=bad_cfg):
                with self.assertRaises(FirecrawlError) as ctx:
                    validate_firecrawl_target_url(FC_URL, bad_cfg)
                self.assertEqual(ctx.exception.reason, "config_error")

    def test_firecrawl_response_failure_classification_and_no_leak(self):
        cfg = fc_config()
        cases = [
            ("api_error", fc_payload(success=False, error_code="UPSTREAM_BAD_REQUEST")),
            ("target_status=403", fc_payload(status=403)),
            ("target_status=404", fc_payload(status=404)),
            ("target_status=401", fc_payload(status=401)),
            ("target_status=304", fc_payload(status=304, markdown="")),
            ("redirect_blocked", fc_payload(status=302)),
            ("redirect_blocked", fc_payload(resolved_url="https://example.org/approved/other")),
            ("cloud_fallback_blocked", fc_payload(source="firecrawl-cloud")),
            ("upstream_blocked", fc_payload(blocked=True)),
            ("content_error", fc_payload(extra_meta={"error": "SYNTHETIC_TARGET_ERROR"})),
            ("invalid_response", {"success": True, "data": {"markdown": FC_MARKDOWN}}),
            ("invalid_response", {"success": True, "data": {"markdown": FC_MARKDOWN, "metadata": {"url": FC_URL}, "source": "local"}}),
            ("invalid_response", {"success": True}),
            ("invalid_response", {"success": "true", "data": fc_payload()["data"]}),
            ("invalid_response", {"success": True, "data": {"markdown": FC_MARKDOWN, "metadata": {"url": FC_URL, "statusCode": "200"}, "source": "local"}}),
            ("invalid_response", {"success": True, "data": {"markdown": FC_MARKDOWN, "metadata": {"url": "", "statusCode": 200}, "source": "local"}}),
            ("invalid_response", []),
            ("invalid_response", b"not-json-SYNTHETIC_RAW_BODY_DO_NOT_LEAK"),
        ]
        for index, (expected_reason, payload) in enumerate(cases):
            with self.subTest(reason=expected_reason, index=index):
                raw = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
                transport = mock.Mock(return_value=(200, raw))
                with no_network()[0], no_network()[1]:
                    with self.assertRaises(FirecrawlError) as ctx:
                        firecrawl_fetch(FC_URL, {"max_attempts": 1}, cfg, transport=transport)
                self.assertEqual(ctx.exception.reason, expected_reason)
                self.assertEqual(transport.call_count, 1)
                message = str(ctx.exception)
                self.assertNotIn("SYNTHETIC_UPSTREAM_ERROR_BODY_DO_NOT_LEAK", message)
                self.assertNotIn("SYNTHETIC_RAW_BODY_DO_NOT_LEAK", message)
                self.assertNotIn("SYNTHETIC_TARGET_ERROR", message)
                self.assertNotIn("firecrawl-cloud", message)

    def test_firecrawl_content_safety_rejections(self):
        cases = [
            ("empty_content", fc_payload(markdown="")),
            ("empty_content", fc_payload(markdown="   \n\t \n")),
            ("empty_content", fc_payload(markdown="短句")),
            ("empty_content", fc_payload(markdown="   ")),
            ("nav_only_content", fc_payload(markdown="[首页](https://example.org/) | [登录](https://example.org/login)\n\n[下一页](https://example.org/2)")),
            ("incomplete_content", fc_payload(warning="This page builds its content with JavaScript, so this result is probably incomplete. No Chrome or Chromium was found on this machine.")),
            ("incomplete_content", fc_payload(warning="Response was truncated by upstream")),
            ("incomplete_content", fc_payload(warning=["Benign warning", "text is missing from page"])),
            ("truncated_content", fc_payload(extra_data={"truncated": True})),
            ("truncated_content", fc_payload(extra_meta={"truncated": True})),
            ("unexpected_content", fc_payload(markdown="<!doctype html><html><body>SYNTHETIC_HTML_BODY_DO_NOT_STORE</body></html>")),
            ("invalid_response", fc_payload(markdown='{"success": false, "error": "SYNTHETIC_JSON_ERROR"}')),
            ("invalid_response", fc_payload(markdown=None)),
            ("invalid_response", fc_payload(markdown=123)),
        ]
        for index, (expected_reason, payload) in enumerate(cases):
            with self.subTest(reason=expected_reason, index=index):
                cfg = fc_config()
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                transport = mock.Mock(return_value=(200, raw))
                with self.assertRaises(FirecrawlError) as ctx:
                    firecrawl_fetch(FC_URL, {"max_attempts": 1}, cfg, transport=transport)
                self.assertEqual(ctx.exception.reason, expected_reason)
                self.assertEqual(transport.call_count, 1)
                message = str(ctx.exception)
                self.assertNotIn("SYNTHETIC_HTML_BODY_DO_NOT_STORE", message)
                self.assertNotIn("SYNTHETIC_JSON_ERROR", message)
        # Markdown byte budget (direct parse) and raw body budget (transport).
        big_markdown = "合成长文本。" * 100
        with self.assertRaises(FirecrawlError) as ctx:
            parse_firecrawl_response(fc_payload(markdown=big_markdown), FC_URL, 200, fc_config(max_body_bytes=200))
        self.assertEqual(ctx.exception.reason, "content_too_large")
        transport = mock.Mock(return_value=(200, b"x" * 201))
        with self.assertRaises(FirecrawlError) as ctx:
            firecrawl_fetch(FC_URL, {"max_attempts": 1}, fc_config(max_body_bytes=200), transport=transport)
        self.assertEqual(ctx.exception.reason, "content_too_large")
        self.assertEqual(transport.call_count, 1)

    def test_firecrawl_timeout_and_429_retry_limited_then_success(self):
        raw_ok = json.dumps(fc_payload(), ensure_ascii=False).encode("utf-8")
        with mock.patch.object(firecrawl_module.time, "sleep") as sleep:
            cfg = fc_config(max_attempts=2, retry_backoff_seconds=0.2)
            timeout_transport = mock.Mock(side_effect=[TimeoutError("synthetic timeout"), TimeoutError("synthetic timeout")])
            with self.assertRaises(FirecrawlError) as ctx:
                firecrawl_fetch(FC_URL, None, cfg, transport=timeout_transport)
            self.assertEqual(ctx.exception.reason, "timeout")
            self.assertEqual(timeout_transport.call_count, 2)
            self.assertEqual(sleep.call_args_list, [mock.call(0.2)])

            sleep.reset_mock()
            rate_transport = mock.Mock(return_value=(429, b""))
            with self.assertRaises(FirecrawlError) as ctx:
                firecrawl_fetch(FC_URL, None, cfg, transport=rate_transport)
            self.assertEqual(ctx.exception.reason, "http_status=429")
            self.assertEqual(rate_transport.call_count, 2)
            self.assertEqual(sleep.call_args_list, [mock.call(0.2)])

            sleep.reset_mock()
            client_transport = mock.Mock(return_value=(403, b""))
            with self.assertRaises(FirecrawlError) as ctx:
                firecrawl_fetch(FC_URL, None, cfg, transport=client_transport)
            self.assertEqual(ctx.exception.reason, "http_status=403")
            self.assertEqual(client_transport.call_count, 1)
            self.assertEqual(sleep.call_count, 0)

            retry_ok = mock.Mock(side_effect=[(503, b""), (200, raw_ok)])
            result = firecrawl_fetch(FC_URL, None, cfg, transport=retry_ok)
            self.assertEqual(retry_ok.call_count, 2)
            self.assertEqual(result["target_status"], 200)
            self.assertEqual(result["markdown"], FC_MARKDOWN)
            self.assertEqual(sleep.call_args_list, [mock.call(0.2)])

            once_transport = mock.Mock(return_value=(429, b""))
            with self.assertRaises(FirecrawlError) as ctx:
                firecrawl_fetch(FC_URL, None, fc_config(max_attempts=1, retry_backoff_seconds=0), transport=once_transport)
            self.assertEqual(ctx.exception.reason, "http_status=429")
            self.assertEqual(once_transport.call_count, 1)

            # budget max_attempts overrides config; invalid budget fails safely.
            budget_transport = mock.Mock(return_value=(429, b""))
            with self.assertRaises(FirecrawlError) as ctx:
                firecrawl_fetch(FC_URL, {"max_attempts": 1}, fc_config(max_attempts=3), transport=budget_transport)
            self.assertEqual(ctx.exception.reason, "http_status=429")
            self.assertEqual(budget_transport.call_count, 1)
            with self.assertRaises(FirecrawlError) as ctx:
                firecrawl_fetch(FC_URL, {"max_attempts": 0}, cfg, transport=budget_transport)
            self.assertEqual(ctx.exception.reason, "config_error")
            with self.assertRaises(FirecrawlError) as ctx:
                firecrawl_fetch(FC_URL, {"max_attempts": True}, cfg, transport=budget_transport)
            self.assertEqual(ctx.exception.reason, "config_error")
        for exc_type in (OSError, ValueError):
            transport = mock.Mock(side_effect=exc_type("SENTINEL_TRANSPORT_DETAIL_DO_NOT_LEAK"))
            with self.assertRaises(FirecrawlError) as ctx:
                firecrawl_fetch(FC_URL, None, fc_config(max_attempts=2), transport=transport)
            self.assertEqual(ctx.exception.reason, "network_error")
            self.assertEqual(transport.call_count, 1)
            self.assertNotIn("SENTINEL_TRANSPORT_DETAIL_DO_NOT_LEAK", str(ctx.exception))
        bad_status = mock.Mock(return_value=("200", b""))
        with self.assertRaises(FirecrawlError) as ctx:
            firecrawl_fetch(FC_URL, None, fc_config(), transport=bad_status)
        self.assertEqual(ctx.exception.reason, "invalid_response")
        bad_raw = mock.Mock(return_value=(200, "not-bytes-SENTINEL"))
        with self.assertRaises(FirecrawlError) as ctx:
            firecrawl_fetch(FC_URL, None, fc_config(), transport=bad_raw)
        self.assertEqual(ctx.exception.reason, "invalid_response")
        self.assertNotIn("SENTINEL", str(ctx.exception))

    def test_firecrawl_failure_does_not_fallback_and_safe_report(self):
        sentinel = "SYNTHETIC_HEADER_OR_KEY_DO_NOT_LEAK_9f2c"
        cfg = fc_config(max_attempts=1, retry_backoff_seconds=0)
        transport = mock.Mock(return_value=(403, sentinel.encode()))
        with no_network()[0] as urlopen, no_network()[1] as build_opener:
            with self.assertRaises(FirecrawlError) as ctx:
                firecrawl_fetch(FC_URL, None, cfg, transport=transport)
        self.assertEqual(ctx.exception.reason, "http_status=403")
        self.assertEqual(transport.call_count, 1)
        self.assertNotIn(sentinel, str(ctx.exception))
        urlopen.assert_not_called()
        build_opener.assert_not_called()

    def test_firecrawl_http_transport_no_redirect_and_byte_cap(self):
        endpoint = "http://127.0.0.1:3002/v2/scrape"
        response = mock.MagicMock()
        response.status = 200
        response.read.return_value = b"ok"
        response.__enter__.return_value = response
        response.__exit__.return_value = False
        opener = mock.Mock()
        opener.open.return_value = response
        with mock.patch("urllib.request.build_opener", return_value=opener) as build:
            status, raw = firecrawl_http_transport(endpoint, b"{}", 3.0, 10)
        self.assertEqual((status, raw), (200, b"ok"))
        self.assertTrue(any(isinstance(handler, firecrawl_module._NoRedirect) for handler in build.call_args.args))
        response.read.assert_called_once_with(11)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, endpoint)
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(opener.open.call_args.kwargs.get("timeout"), 3.0)

        redirect_error = urllib.error.HTTPError(endpoint, 302, "Found", {}, None)
        redirect_opener = mock.Mock()
        redirect_opener.open.side_effect = redirect_error
        with mock.patch("urllib.request.build_opener", return_value=redirect_opener):
            self.assertEqual(firecrawl_http_transport(endpoint, b"{}", 3.0, 10), (302, b""))

        timeout_opener = mock.Mock()
        timeout_opener.open.side_effect = urllib.error.URLError(socket.timeout("timed out"))
        with mock.patch("urllib.request.build_opener", return_value=timeout_opener):
            with self.assertRaises(TimeoutError):
                firecrawl_http_transport(endpoint, b"{}", 3.0, 10)

        offline_opener = mock.Mock()
        offline_opener.open.side_effect = urllib.error.URLError("offline SENTINEL")
        with mock.patch("urllib.request.build_opener", return_value=offline_opener):
            with self.assertRaises(FirecrawlError) as ctx:
                firecrawl_http_transport(endpoint, b"{}", 3.0, 10)
        self.assertEqual(ctx.exception.reason, "network_error")
        self.assertNotIn("SENTINEL", str(ctx.exception))

    def test_firecrawl_success_markdown_returns_complete_fields(self):
        cfg = fc_config(timeout_seconds=5, upstream_version="firecrawl-local 0.1.1")
        url = "https://example.org/approved/chapter?oldid=12345"
        payload = fc_payload(url=url, warning="Rendered with the synthetic local engine.")
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        transport = mock.Mock(return_value=(200, raw))
        with no_network()[0] as urlopen, no_network()[1] as build_opener:
            result = firecrawl_fetch(url, {"max_attempts": 2, "max_body_bytes": 2_000_000}, cfg, transport=transport)
        self.assertEqual(transport.call_count, 1)
        endpoint, body, timeout, max_bytes = transport.call_args.args
        self.assertEqual(endpoint, "http://127.0.0.1:3002/v2/scrape")
        self.assertEqual(json.loads(body.decode("utf-8")), {"url": url, "formats": ["markdown"]})
        self.assertEqual(timeout, 5.0)
        self.assertEqual(max_bytes, 2_000_000)
        self.assertEqual(result, {
            "requested_url": url,
            "resolved_url": url,
            "title": "合成章节标题",
            "markdown": FC_MARKDOWN,
            "target_status": 200,
            "provider": "firecrawl",
            "execution_mode": "local",
            "upstream_version": "firecrawl-local 0.1.1",
            "warnings": ["Rendered with the synthetic local engine."],
        })
        self.assertIn("角色发现", result["markdown"])
        urlopen.assert_not_called()
        build_opener.assert_not_called()
        # markdown normalization, warning sanitization and list warnings.
        normalized = parse_firecrawl_response(fc_payload(markdown="\r\n# 标题\r\n\r\n第一段内容足够长用于测试。\r\n", warning=["  spaced\twarning  ", 123, "\x00control"]), FC_URL, 2_000_000, cfg)
        self.assertEqual(normalized["markdown"], "# 标题\n\n第一段内容足够长用于测试。")
        self.assertEqual(normalized["warnings"], ["spaced warning", "control"])
        untyped_warning = parse_firecrawl_response(fc_payload(warning=123), FC_URL, 2_000_000, cfg)
        self.assertEqual(untyped_warning["warnings"], [])
        default_timeout = mock.Mock(return_value=(200, raw))
        firecrawl_fetch(url, None, fc_config(), transport=default_timeout)
        self.assertEqual(default_timeout.call_args.args[2], 5.0)

    def test_firecrawl_execution_mode_unknown_and_oversized_response_rejected(self):
        cfg = fc_config()
        payload = fc_payload(source=None, warning="Benign warning text")
        transport = mock.Mock(return_value=(200, json.dumps(payload, ensure_ascii=False).encode("utf-8")))
        result = firecrawl_fetch(FC_URL, {"max_attempts": 2, "max_body_bytes": 2_000_000}, cfg, transport=transport)
        self.assertEqual(result["requested_url"], FC_URL)
        self.assertEqual(result["resolved_url"], FC_URL)
        self.assertEqual(result["title"], "合成章节标题")
        self.assertEqual(result["target_status"], 200)
        self.assertEqual(result["provider"], "firecrawl")
        self.assertEqual(result["execution_mode"], "unknown")
        self.assertEqual(result["warnings"], ["Benign warning text"])
        self.assertIn("角色发现", result["markdown"])
        empty_source = fc_payload(source="")
        self.assertEqual(parse_firecrawl_response(empty_source, FC_URL, 2_000_000, cfg)["execution_mode"], "unknown")
        big_payload = fc_payload(markdown="合成长文本。" * 100)
        big_transport = mock.Mock(return_value=(200, json.dumps(big_payload, ensure_ascii=False).encode("utf-8")))
        with self.assertRaises(FirecrawlError) as ctx:
            firecrawl_fetch(FC_URL, None, fc_config(max_body_bytes=200, retry_backoff_seconds=0), transport=big_transport)
        self.assertEqual(ctx.exception.reason, "content_too_large")
        self.assertEqual(big_transport.call_count, 1)

    def test_firecrawl_disabled_dry_run_makes_no_request(self):
        # Dry-run orchestration lives in the service layer; the adapter must make zero
        # calls whenever the config is disabled or the example defaults are loaded.
        example = load_collection_config(ROOT / "config" / "collection.example.json")
        transport = mock.Mock(side_effect=AssertionError("network called"))
        with no_network()[0] as urlopen, no_network()[1] as build_opener:
            with self.assertRaises(FirecrawlError) as ctx:
                firecrawl_fetch(FC_URL, None, firecrawl_section(example), transport=transport)
        self.assertEqual(ctx.exception.reason, "disabled")
        self.assertEqual(transport.call_count, 0)
        urlopen.assert_not_called()
        build_opener.assert_not_called()


class DirectOriginAdapterTests(unittest.TestCase):
    def test_direct_origin_url_validation_without_dns(self):
        with mock.patch("socket.getaddrinfo", side_effect=AssertionError("DNS called")):
            parsed = validate_direct_origin_url("https://example.org/direct", ["example.org"])
            self.assertEqual(parsed.hostname, "example.org")
            self.assertEqual(validate_direct_origin_url("https://EXAMPLE.org./page", ["Example.org."]).hostname, "example.org.")
            with self.assertRaises(DirectOriginError) as ctx:
                validate_direct_origin_url("https://example.org/direct", [])
            self.assertEqual(ctx.exception.reason, "blocked")
            with self.assertRaises(DirectOriginError) as ctx:
                validate_direct_origin_url("https://example.org/direct", None)
            self.assertEqual(ctx.exception.reason, "blocked")
            with self.assertRaises(DirectOriginError) as ctx:
                validate_direct_origin_url("https://sub.example.org/direct", ["example.org"])
            self.assertEqual(ctx.exception.reason, "blocked")
            rejections = [
                ("https://192.168.1.10/private", ["192.168.1.10"], "blocked"),
                ("https://127.0.0.1/private", ["127.0.0.1"], "blocked"),
                ("https://localhost/private", ["localhost"], "blocked"),
                ("https://[::1]/private", ["example.org"], "blocked"),
                ("http://example.org/insecure", ["example.org"], "invalid_url"),
                ("https://user:pass@example.org/private", ["example.org"], "invalid_url"),
                ("https://example.org:bad/private", ["example.org"], "invalid_url"),
                ("https://example.org:8443/private", ["example.org"], "invalid_url"),
                ("https://example.org/private#fragment", ["example.org"], "invalid_url"),
                ("https://private.example/private", ["example.org"], "blocked"),
                ("ftp://example.org/private", ["example.org"], "invalid_url"),
                ("", ["example.org"], "invalid_url"),
                (None, ["example.org"], "invalid_url"),
                ("https://example.org/private", ["other.example"], "blocked"),
                ("https://example.org/private", "example.org", "blocked"),
                ("https://example.org/private", [123], "blocked"),
                ("https://example.org/private", ["192.168.1.10"], "blocked"),
                ("https://example.org/private", ["bad domain"], "blocked"),
            ]
            for url, domains, expected in rejections:
                with self.subTest(url=url, domains=domains):
                    with self.assertRaises(DirectOriginError) as ctx:
                        validate_direct_origin_url(url, domains)
                    self.assertEqual(ctx.exception.reason, expected)

    def test_direct_origin_allowlisted_host_ignores_dns_and_unlisted_blocked(self):
        url = "https://pilot.example.gov/page"
        transport = mock.Mock(return_value=(200, url, {"Content-Type": "text/plain; charset=utf-8"}, b"Synthetic fake-IP-approved body"))
        with mock.patch("socket.getaddrinfo", side_effect=AssertionError("DNS called")):
            result = direct_origin_fetch(url, allowed_domains=[url.split("/")[2]], transport=transport)
        self.assertEqual(result["text"], "Synthetic fake-IP-approved body")
        self.assertEqual(result["requested_url"], url)
        self.assertEqual(transport.call_count, 1)
        blocked_transport = mock.Mock(side_effect=AssertionError("transport called"))
        with mock.patch("socket.getaddrinfo", side_effect=AssertionError("DNS called")):
            with self.assertRaises(DirectOriginError) as ctx:
                direct_origin_fetch("https://unlisted.example.gov/page", allowed_domains=[], transport=blocked_transport)
        self.assertEqual(ctx.exception.reason, "blocked")
        self.assertEqual(blocked_transport.call_count, 0)

    def test_direct_origin_fetch_uses_approved_path_only(self):
        url = "https://example.org/direct"
        raw = b"Synthetic direct body"
        transport = mock.Mock(return_value=(200, url, {"Content-Type": "text/plain; charset=utf-8"}, raw))
        result = direct_origin_fetch(url, allowed_domains=["example.org"], timeout=7.5, transport=transport)
        self.assertEqual(transport.call_count, 1)
        self.assertEqual(transport.call_args.args, (url, {"User-Agent": "NML/1.0 (authorized collection)"}, 7.5))
        self.assertEqual(result, {
            "requested_url": url,
            "resolved_url": url,
            "text": "Synthetic direct body",
            "content_type": "text/plain; charset=utf-8",
            "bytes": len(raw),
        })

    def test_direct_origin_rejects_redirect_non200_oversized_and_errors(self):
        url = "https://example.org/direct"
        cases = [
            ("redirect_blocked", (302, url, {}, b""), {}),
            ("redirect_blocked", (301, url, {}, b""), {}),
            ("redirect_blocked", (200, "https://example.org/other", {"Content-Type": "text/plain"}, b"body"), {}),
            ("http_status=403", (403, url, {}, b""), {}),
            ("http_status=500", (500, url, {}, b""), {}),
            ("content_too_large", (200, url, {"Content-Type": "text/plain"}, b"x" * 21), {"max_bytes": 20}),
            ("empty_content", (200, url, {"Content-Type": "text/plain"}, b"   \n\t"), {}),
            ("network_error", None, {}),
            ("network_error", "bad-shape", {}),
        ]
        for expected, response, kwargs in cases:
            with self.subTest(expected=expected, response=response[0] if isinstance(response, tuple) else response):
                if response is None:
                    transport = mock.Mock(side_effect=OSError("SENTINEL_DIRECT_DETAIL_DO_NOT_LEAK"))
                else:
                    transport = mock.Mock(return_value=response)
                with self.assertRaises(DirectOriginError) as ctx:
                    direct_origin_fetch(url, allowed_domains=["example.org"], transport=transport, **kwargs)
                self.assertEqual(ctx.exception.reason, expected)
                self.assertNotIn("SENTINEL_DIRECT_DETAIL_DO_NOT_LEAK", str(ctx.exception))
        timeout_transport = mock.Mock(side_effect=TimeoutError("SENTINEL_TIMEOUT"))
        with self.assertRaises(DirectOriginError) as ctx:
            direct_origin_fetch(url, allowed_domains=["example.org"], transport=timeout_transport)
        self.assertEqual(ctx.exception.reason, "timeout")
        self.assertNotIn("SENTINEL_TIMEOUT", str(ctx.exception))
        with self.assertRaises(DirectOriginError) as ctx:
            direct_origin_fetch("https://192.168.1.10/private", allowed_domains=["192.168.1.10"], transport=mock.Mock(side_effect=AssertionError("transport called")))
        self.assertEqual(ctx.exception.reason, "blocked")
        with self.assertRaises(DirectOriginError) as ctx:
            direct_origin_fetch(url, allowed_domains=["example.org"], max_bytes=0, transport=mock.Mock(side_effect=AssertionError("transport called")))
        self.assertEqual(ctx.exception.reason, "blocked")
        with self.assertRaises(DirectOriginError) as ctx:
            direct_origin_fetch(url, allowed_domains=["example.org"], timeout=0, transport=mock.Mock(side_effect=AssertionError("transport called")))
        self.assertEqual(ctx.exception.reason, "blocked")
        # Header-object charset extraction through the transport headers object.
        class Headers:
            def get(self, name, default=""):
                return {"Content-Type": "text/html"}.get(name, default)
            def get_content_charset(self):
                return "windows-1252"
        char_transport = mock.Mock(return_value=(200, url, Headers(), b"<p>caf\xe9</p>"))
        result = direct_origin_fetch(url, allowed_domains=["example.org"], transport=char_transport)
        self.assertEqual(result["text"], "caf\xe9")

    def test_direct_origin_urllib_transport_no_redirect_and_cap(self):
        url = "https://example.org/direct"
        class Response:
            status = 200
            def __init__(self):
                self.headers = mock.Mock()
                self.headers.get.return_value = "text/plain; charset=utf-8"
                self.headers.get_content_charset.return_value = "utf-8"
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def geturl(self):
                return url
            def read(self, limit):
                self.limit = limit
                return b"ok"
        response = Response()
        opener = mock.Mock()
        opener.open.return_value = response
        public_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
        with mock.patch.object(direct_origin_module.socket, "getaddrinfo", return_value=public_dns), mock.patch("urllib.request.build_opener", return_value=opener) as build:
            result = direct_origin_fetch(url, allowed_domains=["example.org"], max_bytes=10)
        self.assertEqual(result["text"], "ok")
        self.assertEqual(result["bytes"], 2)
        self.assertTrue(any(isinstance(handler, direct_origin_module._NoRedirect) for handler in build.call_args.args))
        opener.open.assert_called_once()
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, url)
        self.assertEqual(request.get_header("User-agent"), "NML/1.0 (authorized collection)")
        self.assertEqual(response.limit, 11)
        self.assertEqual(opener.open.call_args.kwargs.get("timeout"), 15.0)

        for error, expected in [
            (urllib.error.HTTPError(url, 302, "Found", {}, None), "redirect_blocked"),
            (urllib.error.HTTPError(url, 500, "Error", {}, None), "http_status=500"),
            (urllib.error.URLError(socket.timeout("timed out")), "timeout"),
            (urllib.error.URLError("offline SENTINEL"), "network_error"),
            (OSError("offline SENTINEL"), "network_error"),
        ]:
            with self.subTest(expected=expected):
                failing_opener = mock.Mock()
                failing_opener.open.side_effect = error
                with mock.patch.object(direct_origin_module.socket, "getaddrinfo", return_value=public_dns), mock.patch("urllib.request.build_opener", return_value=failing_opener):
                    with self.assertRaises(DirectOriginError) as ctx:
                        direct_origin_fetch(url, allowed_domains=["example.org"])
                self.assertEqual(ctx.exception.reason, expected)
                self.assertNotIn("SENTINEL", str(ctx.exception))

    def test_direct_html_text_removes_noise_decodes_entities_and_creates_paragraph_anchors(self):
        raw = b"""<!doctype html><html><head><title>Research &amp; Notes</title><style>.bad{}</style></head><body><script>secret_script()</script><header>Header noise</header><nav>Navigation noise</nav><noscript>No script noise</noscript><template>Template noise</template><svg><text>SVG noise</text></svg><h1>Main &amp; heading</h1><p>First&nbsp;visible paragraph.</p><div>Second paragraph with &lt;entity&gt;.</div><footer>Footer noise</footer></body></html>"""
        text = response_text(raw, "text/html", "utf-8")
        self.assertTrue(text.startswith("Research & Notes\n\n"))
        self.assertIn("Main & heading", text)
        self.assertIn("First visible paragraph.", text)
        self.assertIn("Second paragraph with <entity>.", text)
        for noise in ("secret_script", "Header noise", "Navigation noise", "No script noise", "Template noise", "SVG noise", "Footer noise"):
            self.assertNotIn(noise, text)
        self.assertGreater(paragraph_count(text), 1)

    def test_direct_html_creates_blank_line_anchors_from_compact_markup(self):
        raw = b"<html><body><p>First paragraph</p><p>Second paragraph</p><p>Third paragraph</p></body></html>"
        text = response_text(raw, "text/plain", "utf-8")
        self.assertEqual(text, "First paragraph\n\nSecond paragraph\n\nThird paragraph")
        self.assertEqual(paragraph_count(text), 3)

    def test_direct_response_encoding_fallback_and_decode_error(self):
        header_encoded = b"<p>caf\xe9</p>"
        self.assertEqual(response_text(header_encoded, "text/html; charset=windows-1252"), "caf\xe9")
        meta_encoded = b'<html><head><meta charset="windows-1252"></head><body><p>caf\xe9</p></body></html>'
        self.assertEqual(response_text(meta_encoded, "text/html"), "caf\xe9")
        utf8_sig = b"\xef\xbb\xbf<html><body><p>caf\xc3\xa9</p></body></html>"
        self.assertEqual(response_text(utf8_sig, "text/html"), "caf\xe9")
        self.assertEqual(decode_http_body(b"plain", "text/plain"), "plain")
        with self.assertRaises(DirectOriginError) as ctx:
            response_text(b"\xff\xfe", "text/plain")
        self.assertEqual(ctx.exception.reason, "decode_error")
        self.assertIn("unable to decode response body", str(ctx.exception))

    def test_direct_plain_text_response_is_preserved_exactly(self):
        raw_text = "First line\r\nSecond   line & raw text"
        self.assertEqual(response_text(raw_text.encode("utf-8"), "text/plain", "utf-8"), raw_text)


class TavilyAdapterTests(unittest.TestCase):
    def test_tavily_disabled_and_missing_key_do_not_call_transport(self):
        transport = mock.Mock(side_effect=AssertionError("network called"))
        with no_network()[0] as urlopen, no_network()[1] as build_opener:
            for cfg in ({"enabled": False}, {}, None, "bad"):
                with self.subTest(disabled_cfg=cfg):
                    with self.assertRaises(TavilyError) as ctx:
                        search("safe target words", cfg, api_key="SYNTHETIC_KEY", transport=transport)
                    self.assertEqual(ctx.exception.reason, "disabled")
                    with self.assertRaises(TavilyError) as ctx:
                        extract("https://example.org/approved", cfg, api_key="SYNTHETIC_KEY", transport=transport)
                    self.assertEqual(ctx.exception.reason, "disabled")
            for key in (None, "", "   ", 123):
                with self.subTest(key=key):
                    with self.assertRaises(TavilyError) as ctx:
                        search("safe target words", tv_config(), api_key=key, transport=transport)
                    self.assertEqual(ctx.exception.reason, "missing_api_key")
                    self.assertNotIn("SYNTHETIC", str(ctx.exception))
                    with self.assertRaises(TavilyError) as ctx:
                        extract("https://example.org/approved", tv_config(), api_key=key, transport=transport)
                    self.assertEqual(ctx.exception.reason, "missing_api_key")
            for query in ("", "   ", "x" * 501, None, 123):
                with self.subTest(query=query):
                    with self.assertRaises(TavilyError) as ctx:
                        search(query, tv_config(), api_key="SYNTHETIC_KEY", transport=transport)
                    self.assertEqual(ctx.exception.reason, "invalid_query")
        self.assertEqual(transport.call_count, 0)
        urlopen.assert_not_called()
        build_opener.assert_not_called()

    def test_tavily_search_metadata_rejection_truncation_and_deterministic_ids(self):
        long_url = "https://example.org/page"
        second_url = "https://example.org/second"
        response = {
            "results": [
                {"url": long_url, "title": "T" * 600, "content": "C" * 2500, "score": 0.7},
                {"url": second_url},
                {"url": "http://insecure.example/x", "title": "bad scheme"},
                {"url": "https://user:pass@example.org/x", "title": "userinfo"},
                {"url": "https:///nohost", "title": "no host"},
                {"title": "missing url"},
                {"url": 123, "title": "non-string url"},
                "junk-item",
            ],
            "usage": 1,
        }
        transport = mock.Mock(return_value=response)
        cfg = tv_config(max_results=10, timeout_seconds=999, max_retries=9)
        result = search("  safe target words  ", cfg, api_key="SYNTHETIC_KEY", transport=transport)
        self.assertEqual(transport.call_count, 1)
        endpoint, payload, timeout = transport.call_args.args
        self.assertEqual(endpoint, "search")
        self.assertEqual(payload, {
            "api_key": "SYNTHETIC_KEY",
            "query": "safe target words",
            "search_depth": "basic",
            "max_results": 10,
            "include_answer": False,
            "include_raw_content": False,
            "include_images": False,
        })
        self.assertEqual(timeout, 60)
        self.assertEqual(result["usage"], 1)
        self.assertEqual(len(result["items"]), 2)
        first, second = result["items"]
        expected_id = "PROP-" + hashlib.sha256(long_url.encode("utf-8")).hexdigest()[:20]
        self.assertEqual(first["proposal_id"], expected_id)
        self.assertEqual(first["proposal_id"], proposal_id_for_url(long_url))
        self.assertEqual(first["url"], long_url)
        self.assertEqual(first["title"], "T" * 500)
        self.assertEqual(first["snippet"], "C" * 2000)
        self.assertEqual(first["domain"], "example.org")
        self.assertEqual(first["score"], 0.7)
        self.assertEqual(second["url"], second_url)
        self.assertEqual(second["title"], "")
        self.assertEqual(second["snippet"], "")
        self.assertEqual(second["domain"], "example.org")
        self.assertIsNone(second["score"])
        self.assertEqual(result["rejected"], [{"reason": "invalid_url"}] * 5)
        rejected_dump = json.dumps(result["rejected"])
        for leaked in ("insecure.example", "user:pass", "nohost", "123"):
            self.assertNotIn(leaked, rejected_dump)
        # Deterministic provider ids across repeated calls.
        result2 = search("safe target words", cfg, api_key="SYNTHETIC_KEY", transport=transport)
        self.assertEqual([item["proposal_id"] for item in result2["items"]], [item["proposal_id"] for item in result["items"]])
        self.assertEqual(transport.call_count, 2)

    def test_tavily_search_clamps_limits_and_handles_usage_and_invalid_results(self):
        transport = mock.Mock()
        transport.return_value = {"results": [{"url": "https://example.org/1"}, {"url": "https://example.org/2"}], "usage": "1"}
        low = search("q", tv_config(max_results=0, timeout_seconds=0), api_key="KEY", transport=transport)
        self.assertEqual(transport.call_args.args[1]["max_results"], 1)
        self.assertEqual(transport.call_args.args[2], 1)
        self.assertEqual(len(low["items"]), 1)
        self.assertIsNone(low["usage"])
        high = search("q", tv_config(max_results=100), api_key="KEY", transport=transport)
        self.assertEqual(transport.call_args.args[1]["max_results"], 20)
        self.assertEqual(len(high["items"]), 2)
        transport.return_value = {"results": [{"url": "https://example.org/1"}], "usage": True}
        self.assertIsNone(search("q", tv_config(), api_key="KEY", transport=transport)["usage"])
        transport.return_value = {"results": [{"url": "https://example.org/1"}], "usage": 2.5}
        self.assertEqual(search("q", tv_config(), api_key="KEY", transport=transport)["usage"], 2.5)
        transport.return_value = {"results": []}
        empty = search("q", tv_config(), api_key="KEY", transport=transport)
        self.assertEqual(empty, {"items": [], "rejected": [], "usage": None})
        transport.return_value = {}
        self.assertEqual(search("q", tv_config(), api_key="KEY", transport=transport)["items"], [])
        transport.return_value = {"results": "bad"}
        with self.assertRaises(TavilyError) as ctx:
            search("q", tv_config(), api_key="KEY", transport=transport)
        self.assertEqual(ctx.exception.reason, "invalid_response")
        transport.return_value = ["not", "a", "dict"]
        with self.assertRaises(TavilyError) as ctx:
            search("q", tv_config(), api_key="KEY", transport=transport)
        self.assertEqual(ctx.exception.reason, "invalid_response")
        transport.return_value = {"results": [{"url": "https://example.org/1"}], "usage": 1}
        max_query = "x" * 500
        search(max_query, tv_config(), api_key="KEY", transport=transport)
        self.assertEqual(transport.call_args.args[1]["query"], max_query)

    def test_tavily_post_retries_are_clamped_and_failures_are_safe(self):
        base = "https://api.tavily.com/search"
        sentinel = "SENTINEL_TAVILY_DETAIL_DO_NOT_LEAK"
        with mock.patch.object(tavily_module.time, "sleep") as sleep:
            transport = mock.Mock(side_effect=[
                urllib.error.HTTPError(base, 429, sentinel, {}, None),
                urllib.error.HTTPError(base, 503, sentinel, {}, None),
                {"ok": 1},
            ])
            result = tavily_post("search", {"x": 1}, 15, 5, transport=transport)
            self.assertEqual(result, {"ok": 1})
            self.assertEqual(transport.call_count, 3)
            self.assertEqual(sleep.call_args_list, [mock.call(0.25), mock.call(0.5)])

            sleep.reset_mock()
            exhausted = mock.Mock(side_effect=urllib.error.HTTPError(base, 500, sentinel, {}, None))
            with self.assertRaises(TavilyError) as ctx:
                tavily_post("search", {}, 15, 2, transport=exhausted)
            self.assertEqual(ctx.exception.reason, "api_error")
            self.assertEqual(exhausted.call_count, 3)
            self.assertNotIn(sentinel, str(ctx.exception))
            self.assertEqual(sleep.call_args_list, [mock.call(0.25), mock.call(0.5)])

            sleep.reset_mock()
            fatal = mock.Mock(side_effect=urllib.error.HTTPError(base, 403, sentinel, {}, None))
            with self.assertRaises(TavilyError) as ctx:
                tavily_post("search", {}, 15, 2, transport=fatal)
            self.assertEqual(ctx.exception.reason, "api_error")
            self.assertEqual(fatal.call_count, 1)
            self.assertEqual(sleep.call_count, 0)

            zero = mock.Mock(side_effect=urllib.error.HTTPError(base, 429, sentinel, {}, None))
            with self.assertRaises(TavilyError) as ctx:
                tavily_post("search", {}, 15, 0, transport=zero)
            self.assertEqual(ctx.exception.reason, "api_error")
            self.assertEqual(zero.call_count, 1)

            negative = mock.Mock(side_effect=urllib.error.HTTPError(base, 429, sentinel, {}, None))
            with self.assertRaises(TavilyError) as ctx:
                tavily_post("search", {}, 15, -3, transport=negative)
            self.assertEqual(ctx.exception.reason, "api_error")
            self.assertEqual(negative.call_count, 1)

            offline = mock.Mock(side_effect=urllib.error.URLError("offline " + sentinel))
            with self.assertRaises(TavilyError) as ctx:
                tavily_post("search", {}, 15, 1, transport=offline)
            self.assertEqual(ctx.exception.reason, "network_error")
            self.assertEqual(offline.call_count, 2)
            self.assertEqual(sleep.call_args_list, [mock.call(0.25)])
            self.assertNotIn(sentinel, str(ctx.exception))

            sleep.reset_mock()
            recover = mock.Mock(side_effect=[urllib.error.URLError("offline"), {"ok": True}])
            self.assertEqual(tavily_post("search", {}, 15, 1, transport=recover), {"ok": True})
            self.assertEqual(recover.call_count, 2)
            self.assertEqual(sleep.call_args_list, [mock.call(0.25)])

            non_dict = mock.Mock(return_value=["not", "dict"])
            with self.assertRaises(TavilyError) as ctx:
                tavily_post("search", {}, 15, 2, transport=non_dict)
            self.assertEqual(ctx.exception.reason, "invalid_response")
            self.assertEqual(non_dict.call_count, 1)

            timeout_fail = mock.Mock(side_effect=TimeoutError(sentinel))
            with self.assertRaises(TavilyError) as ctx:
                tavily_post("search", {}, 15, 2, transport=timeout_fail)
            self.assertEqual(ctx.exception.reason, "network_error")
            self.assertEqual(timeout_fail.call_count, 1)
            self.assertNotIn(sentinel, str(ctx.exception))

            unexpected = mock.Mock(side_effect=RuntimeError(sentinel))
            with self.assertRaises(TavilyError) as ctx:
                tavily_post("search", {}, 15, 2, transport=unexpected)
            self.assertEqual(ctx.exception.reason, "network_error")
            self.assertNotIn(sentinel, str(ctx.exception))

            untouched = mock.Mock(side_effect=AssertionError("transport called"))
            for endpoint, timeout in [("https://evil.example/search", 15), ("search", 0), ("search", -1), (None, 15)]:
                with self.subTest(endpoint=endpoint, timeout=timeout):
                    with self.assertRaises(TavilyError) as ctx:
                        tavily_post(endpoint, {}, timeout, 1, transport=untouched)
                    self.assertEqual(ctx.exception.reason, "api_error")
            self.assertEqual(untouched.call_count, 0)

    def test_tavily_extract_only_posts_approved_url(self):
        approved = "https://example.org/approved"
        transport = mock.Mock(return_value={"results": [{"url": approved, "raw_content": "Synthetic body"}], "usage": 1})
        result = extract(approved, tv_config(), api_key="SYNTHETIC_KEY", transport=transport)
        self.assertEqual(transport.call_count, 1)
        endpoint, payload, timeout = transport.call_args.args
        self.assertEqual(endpoint, "extract")
        self.assertEqual(payload, {"api_key": "SYNTHETIC_KEY", "urls": [approved]})
        self.assertEqual(timeout, 15)
        self.assertEqual(result, {"raw_content": "Synthetic body", "usage": 1})
        # Usage is only preserved when numeric; raw content is returned verbatim.
        transport.return_value = {"results": [{"raw_content": "  spaced body \n"}], "usage": "unknown"}
        spaced = extract(approved, tv_config(), api_key="SYNTHETIC_KEY", transport=transport)
        self.assertEqual(spaced, {"raw_content": "  spaced body \n", "usage": None})
        transport.return_value = {"results": [{"raw_content": "body"}], "usage": True}
        self.assertIsNone(extract(approved, tv_config(), api_key="SYNTHETIC_KEY", transport=transport)["usage"])
        for bad_url in ("http://example.org/approved", "https://user:pass@example.org/x", "https:///nohost", "", None, 123):
            with self.subTest(bad_url=bad_url):
                unused = mock.Mock(side_effect=AssertionError("transport called"))
                with self.assertRaises(TavilyError) as ctx:
                    extract(bad_url, tv_config(), api_key="SYNTHETIC_KEY", transport=unused)
                self.assertEqual(ctx.exception.reason, "invalid_url")
                self.assertEqual(unused.call_count, 0)

    def test_tavily_extract_invalid_responses(self):
        approved = "https://example.org/approved"
        cases = [
            {"results": []},
            {},
            {"results": "bad"},
            {"results": ["not-a-dict"]},
            {"results": [{}]},
            {"results": [{"raw_content": ""}]},
            {"results": [{"raw_content": "   "}]},
            {"results": [{"raw_content": 123}]},
            {"results": [{"raw_content": None}]},
            {"results": [{"raw_content": ""}], "usage": 1},
            ["not-a-dict"],
        ]
        for index, response in enumerate(cases):
            with self.subTest(index=index, response=response):
                transport = mock.Mock(return_value=response)
                with self.assertRaises(TavilyError) as ctx:
                    extract(approved, tv_config(), api_key="SYNTHETIC_KEY", transport=transport)
                self.assertEqual(ctx.exception.reason, "invalid_response")
                self.assertNotIn("SYNTHETIC_EXTRACT_BODY_DO_NOT_LEAK", str(ctx.exception))
        # Extra fields alongside a non-empty raw_content are accepted.
        extra_transport = mock.Mock(return_value={"results": [{"raw_content": "body", "other": 1, "url": approved}], "meta": "ok"})
        self.assertEqual(extract(approved, tv_config(), api_key="SYNTHETIC_KEY", transport=extra_transport), {"raw_content": "body", "usage": None})

    def test_tavily_extract_failure_does_not_fallback_to_direct_origin(self):
        approved = "https://example.org/approved"
        transport = mock.Mock(side_effect=urllib.error.URLError("offline SENTINEL"))
        with mock.patch.object(direct_origin_module, "direct_origin_fetch", side_effect=AssertionError("fallback path called")), \
             mock.patch.object(direct_origin_module, "validate_direct_origin_url", side_effect=AssertionError("fallback path called")), \
             mock.patch("urllib.request.build_opener", side_effect=AssertionError("fallback path called")), \
             mock.patch("urllib.request.urlopen", side_effect=AssertionError("network called")):
            with self.assertRaises(TavilyError) as ctx:
                extract(approved, tv_config(max_retries=0), api_key="SYNTHETIC_KEY", transport=transport)
        self.assertEqual(ctx.exception.reason, "network_error")
        self.assertNotIn("SENTINEL", str(ctx.exception))
        self.assertEqual(transport.call_count, 1)
        self.assertFalse(hasattr(tavily_module, "direct_origin_fetch"))

    def test_tavily_adapters_do_not_touch_filesystem(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            previous = os.getcwd()
            try:
                os.chdir(root)
                with mock.patch.dict(os.environ, {}, clear=True):
                    search_transport = mock.Mock(return_value={"results": [{"url": "https://example.org/page"}], "usage": 1})
                    search("safe words", tv_config(), api_key="SYNTHETIC_KEY", transport=search_transport)
                    extract_transport = mock.Mock(return_value={"results": [{"raw_content": "body"}], "usage": 1})
                    extract("https://example.org/approved", tv_config(), api_key="SYNTHETIC_KEY", transport=extract_transport)
            finally:
                os.chdir(previous)
            self.assertEqual(list(root.iterdir()), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
