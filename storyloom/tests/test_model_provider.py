import os
import unittest
from unittest.mock import patch

from storyloom.model_provider import EgressPermission, ModelProvider, ModelProviderConfig, ModelProviderError


def config(**kw):
    vals = dict(enabled=True, provider="demo", base_url="https://api.example.test/v1", model="model-a")
    vals.update(kw)
    return ModelProviderConfig(**vals)


def permission():
    return EgressPermission("allowed", "allowed", "allowed", "licensed", "demo", "model-a")


class ProviderTests(unittest.TestCase):
    def test_disabled_and_permission_precede_key_and_transport(self):
        transport = unittest.mock.Mock()
        p = ModelProvider(config(enabled=False), transport)
        with self.assertRaises(ModelProviderError) as e: p.call("extract", {}, permission())
        self.assertEqual(e.exception.reason, "disabled")
        p = ModelProvider(config(), transport)
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ModelProviderError) as e: p.call("extract", {}, None)
        self.assertEqual(e.exception.reason, "permission_denied")
        transport.assert_not_called()

    def test_success_records_hashes_and_no_approval_api(self):
        transport = lambda **kw: {"candidates": [], "warnings": []}
        with patch.dict(os.environ, {"STORYLOOM_MODEL_API_KEY": "SECRET"}):
            p = ModelProvider(config(), transport)
            out = p.extract({"x": 1}, permission())
        self.assertEqual(out, {"candidates": [], "warnings": []})
        self.assertFalse(hasattr(p, "approve"))
        self.assertEqual(p.records[0].input_sha256[:7], "sha256:")
        self.assertEqual(p.records[0].output_sha256[:7], "sha256:")
        self.assertNotIn("SECRET", repr(p.records))

    def test_retries_and_output_validation(self):
        calls, delays = [], []
        class Failure(Exception): status_code = 503
        def transport(**kw):
            calls.append(1)
            if len(calls) < 3: raise Failure()
            return {"cards": []}
        with patch.dict(os.environ, {"STORYLOOM_MODEL_API_KEY": "SECRET"}):
            p = ModelProvider(config(max_attempts=3), transport, sleep=delays.append)
            self.assertEqual(p.distill({}, permission()), {"cards": []})
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(delays), 2)
        p = ModelProvider(config(), lambda **kw: {"cards": [], "approved": True})
        with patch.dict(os.environ, {"STORYLOOM_MODEL_API_KEY": "SECRET"}):
            with self.assertRaises(ModelProviderError) as e: p.distill({}, permission())
        self.assertEqual(e.exception.reason, "invalid_output")

    def test_budget_and_input_size(self):
        p = ModelProvider(config(max_input_chars=2), lambda **kw: {})
        with patch.dict(os.environ, {"STORYLOOM_MODEL_API_KEY": "SECRET"}):
            with self.assertRaises(ModelProviderError): p.call("extract", {"long": 1}, permission())


if __name__ == "__main__": unittest.main()
