import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from storyloom.model_provider import (
    ModelProvider,
    ModelProviderError,
    OpenAIChatCompletionsTransport,
    load_provider_config_file,
)
from storyloom import nml_cli
from storyloom.pipeline import ModelStageProvider, run_pipeline
from storyloom.pipeline import template_text
from storyloom.sqlite_source import SourceRepository


def config_dict(**updates):
    value = {
        "provider": "dummy-provider", "protocol": "openai_chat_completions",
        "base_url": "https://example.invalid/openai/v1", "model": "dummy-model",
        "api_key": "dummy-secret-key", "prompt_version": "test-v1",
        "timeout_seconds": 2, "max_attempts": 2, "max_input_chars": 10000,
        "max_output_bytes": 10000, "max_output_tokens": 321, "temperature": 0.3,
        "data_egress": {"access": "allowed", "processing": "allowed",
                         "transfer_to_provider": "allowed", "rights_basis": "synthetic-test"},
        "reviewer": "test-reviewer", "raw_retention": "denied",
    }
    value.update(updates)
    return value


class WiringTests(unittest.TestCase):
    def write_config(self, folder, value):
        path = Path(folder) / "provider.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def test_config_load_and_secret_safe_repr(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, permission = load_provider_config_file(self.write_config(tmp, config_dict()))
        self.assertEqual(cfg.protocol, "openai_chat_completions")
        self.assertEqual(cfg.api_key, "dummy-secret-key")
        self.assertTrue(permission.allows(cfg))
        self.assertNotIn(cfg.api_key, repr(cfg))

    def test_config_rejects_placeholders_and_unsafe_urls_without_path(self):
        bad_values = [
            config_dict(protocol="FILL_protocol"), config_dict(provider="FILL_provider"),
            config_dict(model="FILL_model"), config_dict(reviewer="FILL_reviewer"),
            config_dict(data_egress={"access":"allowed", "processing":"allowed",
                "transfer_to_provider":"FILL_allowed", "rights_basis":"basis"}),
            config_dict(data_egress={"access":"allowed", "processing":"allowed",
                "transfer_to_provider":"allowed", "rights_basis":"FILL_basis"}),
            config_dict(protocol="other-protocol"),
            config_dict(base_url="http://example.invalid/v1"),
            config_dict(base_url="https://user:pass@example.invalid/v1"),
            config_dict(base_url="https://example.invalid/v1?q=x"),
            config_dict(base_url="https://example.invalid/v1#fragment"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for value in bad_values:
                path = self.write_config(tmp, value)
                with self.subTest(value=value), self.assertRaises(ModelProviderError) as ctx:
                    load_provider_config_file(path)
                self.assertNotIn(str(path), str(ctx.exception))
                self.assertNotIn("dummy-secret-key", str(ctx.exception))

    def test_key_environment_fallback_and_missing_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            value = config_dict(api_key="", api_key_env="TEST_PROVIDER_KEY")
            path = self.write_config(tmp, value)
            with mock.patch.dict(os.environ, {"TEST_PROVIDER_KEY": "dummy-env-key"}):
                cfg, _ = load_provider_config_file(path)
            self.assertEqual(cfg.api_key, "dummy-env-key")
            with mock.patch.dict(os.environ, {}, clear=True), self.assertRaises(ModelProviderError) as ctx:
                load_provider_config_file(path)
            self.assertEqual(ctx.exception.reason, "missing_api_key")

    def test_openai_request_and_chat_content_parsing(self):
        class Response:
            status = 200
            def __init__(self, body): self.body = body
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, count): return self.body[:count]
        class Opener:
            def __init__(self): self.request = None
            def open(self, request, timeout):
                self.request = request
                return Response(b"{}")
        class JsonOpener(Opener):
            def open(self, request, timeout):
                self.request = request
                return Response(json.dumps({"choices":[{"message":{"content":"```json\n{\"candidates\":[],\"warnings\":[]}\n```"}}], "usage":{"total_tokens":9}}).encode())
        opener = JsonOpener()
        transport = OpenAIChatCompletionsTransport(opener=opener)
        cdict = config_dict()
        cfg, permission = load_provider_config_file_from_dict(cdict)
        provider = ModelProvider(cfg, transport)
        result = provider.call("extract", {"synthetic": True}, permission)
        self.assertEqual(result["candidates"], [])
        self.assertEqual(opener.request.full_url, "https://example.invalid/openai/v1/chat/completions")
        self.assertEqual(opener.request.get_method(), "POST")
        self.assertEqual(opener.request.get_header("Authorization"), "Bearer dummy-secret-key")
        self.assertEqual(opener.request.get_header("User-agent"), "Storyloom/0.1 (local research client)")
        self.assertNotIn("Python-urllib", opener.request.get_header("User-agent"))
        self.assertTrue(opener.request.get_header("X-opencode-session"))
        body = json.loads(opener.request.data)
        self.assertEqual(body["model"], "dummy-model")
        self.assertEqual(body["temperature"], 0.3)
        self.assertEqual(body["max_tokens"], 321)
        self.assertEqual(body["messages"][0]["role"], "system")
        self.assertNotIn("dummy-secret-key", opener.request.data.decode())
        self.assertEqual(provider.records[0].prompt_version, "test-v1")
        self.assertEqual(provider.records[0].usage["total_tokens"], 9)

    def test_provider_reuses_session_across_retry_and_tasks(self):
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, n): return json.dumps({"choices":[{"message":{"content":"{\"candidates\":[],\"warnings\":[],\"cards\":[]}"}}]}).encode()[:n]
        class StatusError(Exception):
            status_code = 503
        class Opener:
            def __init__(self): self.requests = []; self.count = 0
            def open(self, request, timeout):
                self.requests.append(request)
                self.count += 1
                if self.count == 1: raise StatusError()
                return Response()
        cfg, permission = load_provider_config_file_from_dict(config_dict())
        opener = Opener()
        transport = OpenAIChatCompletionsTransport(opener=opener)
        provider = ModelProvider(cfg, transport, sleep=lambda _: None)
        provider.call("extract", {}, permission)
        provider.call("distill", {}, permission)
        sessions = [r.get_header("X-opencode-session") for r in opener.requests]
        self.assertEqual(len(sessions), 3)
        self.assertTrue(sessions[0])
        self.assertEqual(len(set(sessions)), 1)
        self.assertTrue(all(r.get_header("User-agent") == "Storyloom/0.1 (local research client)" for r in opener.requests))

    def test_system_prompt_contains_pipeline_stage_template(self):
        class Response:
            status = 200
            def __init__(self, text): self.text = text
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, n): return self.text.encode()[:n]
        class Opener:
            def __init__(self): self.requests = []
            def open(self, request, timeout):
                self.requests.append(request)
                output = {"candidates": [], "warnings": []} if len(self.requests) == 1 else {"cards": []}
                return Response(json.dumps({"choices":[{"message":{"content":json.dumps(output)}}]}))
        cfg, permission = load_provider_config_file_from_dict(config_dict())
        opener = Opener()
        provider = ModelProvider(cfg, OpenAIChatCompletionsTransport(opener=opener))
        provider.call("extract", {"synthetic": "extract"}, permission)
        provider.call("distill", {"synthetic": "distill"}, permission)
        extract_system = json.loads(opener.requests[0].data)["messages"][0]["content"]
        distill_system = json.loads(opener.requests[1].data)["messages"][0]["content"]
        self.assertIn(template_text("extract"), extract_system)
        self.assertIn(template_text("distill"), distill_system)
        self.assertIn("candidates array", extract_system)
        self.assertIn("cards array", distill_system)
        for token in ("idea, character, relationship, plot, conflict, world, scene, dialogue, domain_knowledge, technique",
                      "observed_facts", "potential_use", '"anchor":"pXXXX"', '"anchors":["pXXXX",...]',
                      "at most 5 candidates", "500 characters", "never invented"):
            self.assertIn(token, extract_system)
        for token in ("title", "mechanism", "tags", "conditions", "use_cases", "limits", "uncertainties",
                      "must equal the input candidate type", "at most 3 cards", "status=\"draft\""):
            self.assertIn(token, distill_system)
        self.assertIn("warnings", extract_system)
        for system in (extract_system, distill_system):
            self.assertIn("strict JSON object", system)
            self.assertIn("Do not include approval or approved fields", system)
            self.assertIn("external operation", system)

    def test_default_opener_ignores_environment_proxy(self):
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, count):
                return json.dumps({"choices":[{"message":{"content":"{\"cards\":[]}"}}]}).encode()[:count]
        class DirectOpener:
            calls = 0
            def open(self, request, timeout):
                self.calls += 1
                return Response()
        direct = DirectOpener()
        proxy_env = {
            "HTTP_PROXY": "http://dummy-proxy.invalid:8123",
            "HTTPS_PROXY": "http://dummy-proxy.invalid:8123",
            "ALL_PROXY": "http://dummy-proxy.invalid:8123",
            "http_proxy": "http://dummy-proxy.invalid:8123",
            "https_proxy": "http://dummy-proxy.invalid:8123",
            "all_proxy": "http://dummy-proxy.invalid:8123",
        }
        with mock.patch.dict(os.environ, proxy_env):
            with mock.patch("storyloom.model_provider.urllib.request.build_opener", return_value=direct) as build:
                transport = OpenAIChatCompletionsTransport()
                self.assertEqual(transport(task="distill", payload={}, api_key="dummy-key",
                    base_url="https://example.invalid/v1", model="dummy", prompt_version="v1",
                    timeout=1)["cards"], [])
        self.assertEqual(direct.calls, 1)
        handlers = build.call_args.args
        self.assertGreaterEqual(len(handlers), 2)
        proxy_handlers = [h for h in handlers if isinstance(h, __import__("urllib.request", fromlist=["ProxyHandler"]).ProxyHandler)]
        self.assertEqual(len(proxy_handlers), 1)
        self.assertEqual(proxy_handlers[0].proxies, {})
        self.assertTrue(any(isinstance(h, __import__("urllib.request", fromlist=["HTTPRedirectHandler"]).HTTPRedirectHandler) for h in handlers))

    def test_bad_output_and_http_classification_safe(self):
        class Response:
            status = 200
            def __init__(self, content): self.content = content
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, n): return self.content[:n]
        class Opener:
            def __init__(self, response): self.response = response
            def open(self, *args, **kwargs): return self.response
        cfg, permission = load_provider_config_file_from_dict(config_dict())
        for content in (b"{}", b"{bad", json.dumps({"choices": []}).encode(),
                        json.dumps({"choices":[{"message":{"content":""}}]}).encode(),
                        json.dumps({"choices":[{"message":{"content":"[]"}}]}).encode()):
            p = ModelProvider(cfg, OpenAIChatCompletionsTransport(opener=Opener(Response(content))))
            with self.subTest(content=content), self.assertRaises(ModelProviderError):
                p.call("extract", {}, permission)
        class TooBig:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, n): return b"x" * n
        p = ModelProvider(cfg, OpenAIChatCompletionsTransport(opener=Opener(TooBig())))
        with self.assertRaisesRegex(ModelProviderError, "output_too_large"):
            p.call("extract", {}, permission)

    def test_cli_provider_dry_run_has_no_db_or_transport(self):
        import contextlib
        import io
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            self.assertEqual(nml_cli.main(["pipeline", "run", "--help"]), 0)
        self.assertIn("--provider-config", stream.getvalue())
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "not-created.sqlite3"
            cfg_path = self.write_config(tmp, config_dict())
            args = ["--db", str(db), "pipeline", "run", "--source-id", "s1",
                    "--version-id", "v1", "--provider-config", str(cfg_path), "--dry-run"]
            output = io.StringIO()
            with mock.patch("storyloom.model_provider.OpenAIChatCompletionsTransport.__call__", side_effect=AssertionError("transport called")), contextlib.redirect_stdout(output):
                self.assertEqual(nml_cli.main(args), 2)  # no source exists; dry-run stays read-only
            self.assertFalse(db.exists())
            self.assertNotIn(str(cfg_path), output.getvalue())
            self.assertNotIn("dummy-secret-key", output.getvalue())

    def test_pipeline_real_provider_mode_is_pending_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "synthetic.sqlite3"
            repo = SourceRepository(db)
            try:
                repo.register("wire-src", "Synthetic", actor="local", idempotency_key="reg")
                repo.grant("wire-src", "local", actor="local", idempotency_key="grant")
                repo.ingest_text("wire-src", "v1", "Synthetic paragraph for provider wiring.",
                                 source_ref="synthetic://wiring", actor="local", idempotency_key="ingest")
                cfg, permission = load_provider_config_file_from_dict(config_dict())
                calls = []
                def fake_transport(**kwargs):
                    calls.append(kwargs)
                    return {"candidates": [], "warnings": []} if kwargs["task"] == "extract" else {"cards": []}
                extract = ModelStageProvider(cfg, permission, "extract", transport=fake_transport)
                distill = ModelStageProvider(cfg, permission, "distill", transport=fake_transport)
                report = run_pipeline(repo, "wire-src", "v1", extract, distill,
                                      run_id="wire-run", idempotency_key="wire-key")
                self.assertEqual("completed", report["status"])
                self.assertEqual("openai-compatible", report["provider_type"])
                self.assertEqual("dummy-model", report["model"])
                self.assertTrue(report["real_model"])
                self.assertFalse(report["offline_only"])
                self.assertFalse(report["auto_approve"])
                self.assertEqual("not_performed", report["approval"])
                self.assertEqual(1, len(calls))  # zero candidates correctly skips distillation
                self.assertEqual(0, repo.db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0])
                self.assertNotIn("dummy-secret-key", json.dumps(report))
            finally:
                repo.close()

    def test_cli_provider_config_success_keeps_report_safe(self):
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "cli.sqlite3"
            repo = SourceRepository(db)
            repo.register("cli-src", "Synthetic", actor="local", idempotency_key="reg")
            repo.grant("cli-src", "local", actor="local", idempotency_key="grant")
            repo.ingest_text("cli-src", "v1", "Synthetic CLI provider paragraph.",
                             source_ref="synthetic://cli", actor="local", idempotency_key="ingest")
            repo.close()
            cfg_path = self.write_config(tmp, config_dict())
            args = ["--db", str(db), "pipeline", "run", "--source-id", "cli-src",
                    "--version-id", "v1", "--provider-config", str(cfg_path), "--key", "cli-run"]
            output = io.StringIO()
            with (
                mock.patch("storyloom.model_provider.OpenAIChatCompletionsTransport.__call__",
                           return_value={"candidates": [], "warnings": []}) as transport,
                contextlib.redirect_stdout(output),
            ):
                self.assertEqual(nml_cli.main(args), 0)
            self.assertEqual(1, transport.call_count)
            text = output.getvalue()
            self.assertNotIn("dummy-secret-key", text)
            self.assertNotIn(str(cfg_path), text)
            report = json.loads(text)["result"]
            self.assertEqual("openai-compatible", report["provider_type"])
            self.assertEqual("dummy-model", report["model"])
            self.assertFalse(report["offline_only"])
            self.assertFalse(report["auto_approve"])
            reopened = SourceRepository(db, initialize=False)
            try:
                self.assertEqual(0, reopened.db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0])
            finally:
                reopened.close()


def load_provider_config_file_from_dict(value):
    # Keep in-memory test configuration on disk only inside a short-lived temp directory.
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "provider.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        return load_provider_config_file(path)


if __name__ == "__main__":
    unittest.main()
