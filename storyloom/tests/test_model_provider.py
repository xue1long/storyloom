import json, os, time, unittest
from unittest.mock import Mock, patch
from storyloom.model_provider import *

def cfg(**kw):
 d=dict(enabled=True,provider="p",base_url="https://example.test/api",model="m"); d.update(kw); return ModelProviderConfig(**d)
def perm(**kw):
 d=dict(access="allowed",processing="allowed",transfer_to_provider="allowed",rights_basis="basis",provider="p",model="m"); d.update(kw); return EgressPermission(**d)
class ProviderTests(unittest.TestCase):
 def test_default_disabled_constructs_and_blocks(self):
  c=ModelProviderConfig(); t=Mock(); p=ModelProvider(c,t)
  with patch.dict(os.environ,{},clear=True), self.assertRaisesRegex(ModelProviderError,"disabled"): p.call("extract",{},perm())
  t.assert_not_called()
 def test_config_enabled_validation(self):
  for kw in ({"provider":"p","model":""},{"provider":"p","model":"m","base_url":"http://x"},{"provider":"p","model":"m","base_url":"https://u:p@x"},{"provider":"p","model":"m","base_url":"https://x?q=1"},{"provider":"p","model":"m","base_url":"https://x#f"},{"provider":"p","model":"m","base_url":"https://x","max_attempts":9}):
   with self.assertRaises(ModelProviderError): cfg(**kw)
 def test_permission_matrix_precedes_key(self):
  t=Mock(); p=ModelProvider(cfg(),t)
  ps=[None,perm(access="denied"),perm(processing="unknown"),perm(transfer_to_provider="denied"),perm(rights_basis=""),perm(provider="z"),perm(model="z")]
  with patch.dict(os.environ,{},clear=True):
   for x in ps:
    with self.subTest(x=x), self.assertRaisesRegex(ModelProviderError,"permission_denied"): p.call("extract",{},x)
  t.assert_not_called()
 def test_missing_key(self):
  t=Mock(); p=ModelProvider(cfg(),t)
  with patch.dict(os.environ,{},clear=True),self.assertRaisesRegex(ModelProviderError,"missing_api_key"): p.call("extract",{},perm())
  t.assert_not_called()
 def test_extract_dict_and_record_usage(self):
  t=Mock(return_value={"candidates":[],"warnings":[],"usage":12})
  with patch.dict(os.environ,{"STORYLOOM_MODEL_API_KEY":"secret"}): p=ModelProvider(cfg(prompt_version="pv2"),t); out=p.extract({"a":1},perm())
  self.assertEqual(out["candidates"],[]); self.assertFalse(hasattr(p,"approve")); self.assertEqual(p.records[0].usage,12)
  rec=p.records[0]; self.assertEqual(rec.prompt_version,"pv2"); self.assertEqual(rec.input_sha256,"sha256:"+__import__('hashlib').sha256(b'{"a":1}').hexdigest())
  self.assertEqual(t.call_args.kwargs["prompt_version"],"pv2"); self.assertNotIn("secret",repr(rec))
 def test_distill_json_string_and_bytes(self):
  for raw in ('{"cards":[]}',b'{"cards":[]}'):
   with patch.dict(os.environ,{"STORYLOOM_MODEL_API_KEY":"s"}): self.assertEqual(ModelProvider(cfg(),lambda **k:raw).distill({},perm()),{"cards":[]})
 def test_invalid_input_and_size(self):
  p=ModelProvider(cfg(max_input_chars=2),Mock())
  with patch.dict(os.environ,{"STORYLOOM_MODEL_API_KEY":"s"}):
   for value in (None,object(),{"abc":1}):
    with self.assertRaises(ModelProviderError): p.call("extract",value,perm())
 def test_invalid_json_shape_and_approval_not_retried(self):
  for result in ("oops",{"cards":[]},{"candidates":{},"warnings":[]},{"candidates":[{"nest":{"ApPrOvEd":True}}]}):
   t=Mock(return_value=result); p=ModelProvider(cfg(),t)
   with patch.dict(os.environ,{"STORYLOOM_MODEL_API_KEY":"key"}),self.assertRaises(ModelProviderError): p.call("extract",{},perm())
   self.assertEqual(t.call_count,1)
 def test_output_too_large_not_retried(self):
  t=Mock(return_value={"cards":["long payload"]}); p=ModelProvider(cfg(max_output_bytes=2),t)
  with patch.dict(os.environ,{"STORYLOOM_MODEL_API_KEY":"key"}),self.assertRaisesRegex(ModelProviderError,"output_too_large"): p.distill({},perm())
  self.assertEqual(t.call_count,1)
 def test_retries_timeout_429_503_and_backoff(self):
  for exc in (TimeoutError("payload secret"),type("E",(Exception,),{"status_code":429})(),type("E",(Exception,),{"status_code":503})()):
   t=Mock(side_effect=[exc,exc,{"cards":[]}]); delays=[]
   with patch.dict(os.environ,{"STORYLOOM_MODEL_API_KEY":"secret"}): ModelProvider(cfg(max_attempts=3),t,sleep=delays.append).distill({},perm())
   self.assertEqual(t.call_count,3); self.assertEqual(delays,[.25,.5])
 def test_400_not_retried_and_error_safe(self):
  e=type("E",(Exception,),{"status_code":400}) ("raw response secret payload C:\\private")
  t=Mock(side_effect=e); p=ModelProvider(cfg(),t)
  with patch.dict(os.environ,{"STORYLOOM_MODEL_API_KEY":"secret"}),self.assertRaises(ModelProviderError) as ctx: p.call("extract",{"payload":"sensitive"},perm())
  self.assertEqual(t.call_count,1)
  self.assertNotIn("secret",str(ctx.exception)); self.assertNotIn("private",str(ctx.exception)); self.assertEqual(ctx.exception.reason,"http_status=400")
 def test_exhaustion_has_no_final_sleep(self):
  t=Mock(side_effect=TimeoutError("sensitive")); delays=[]
  with patch.dict(os.environ,{"STORYLOOM_MODEL_API_KEY":"s"}),self.assertRaisesRegex(ModelProviderError,"timeout"): ModelProvider(cfg(max_attempts=2),t,sleep=delays.append).call("extract",{},perm())
  self.assertEqual(t.call_count,2); self.assertEqual(delays,[.25])
 def test_budget_accumulates_across_calls(self):
  t=Mock(return_value={"cards":[]})
  with patch.dict(os.environ,{"STORYLOOM_MODEL_API_KEY":"s"}):
   p=ModelProvider(cfg(),t); p.call("distill",{},perm(),{"max_calls":1});
   with self.assertRaisesRegex(ModelProviderError,"budget_exhausted"): p.call("distill",{},perm(),{"max_calls":1})
  self.assertEqual(t.call_count,1)
 def test_invalid_budget(self):
  t=Mock(); p=ModelProvider(cfg(),t)
  with patch.dict(os.environ,{"STORYLOOM_MODEL_API_KEY":"s"}):
   for b in ([],{"max_calls":0},{"max_calls":"1"},{"unknown":2}):
    with self.assertRaises(ModelProviderError): p.call("extract",{},perm(),b)
  t.assert_not_called()
 def test_mock_transport_only_and_reprs_safe(self):
  t=Mock(return_value={"candidates":[]})
  with patch.dict(os.environ,{"STORYLOOM_MODEL_API_KEY":"TOPSECRET"}): p=ModelProvider(cfg(),t); p.call("extract",{"text":"private"},perm())
  self.assertTrue(t.called); self.assertNotIn("TOPSECRET",repr(p)); self.assertNotIn("private",repr(p.records))
if __name__=="__main__": unittest.main()
