import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from storyloom.mcp_server import dispatch

class MCPServerTests(unittest.TestCase):
    def test_ping_and_initialized(self):
        self.assertEqual({},dispatch({"jsonrpc":"2.0","id":8,"method":"ping"},"x")["result"])
        self.assertIsNone(dispatch({"jsonrpc":"2.0","method":"notifications/initialized"},"x"))

    def test_unknown_method_keeps_id(self):
        r=dispatch({"jsonrpc":"2.0","id":"m","method":"nope"},"x")
        self.assertEqual("m",r["id"]); self.assertEqual(-32601,r["error"]["code"])

    def test_unknown_tool_keeps_id(self):
        r=dispatch({"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"other"}},"x")
        self.assertEqual(4,r["id"]); self.assertEqual(-32602,r["error"]["code"])

    def test_invalid_tool_arguments_rejected_with_id(self):
        for args in ({"db_path":"secret"},{"limit":True},{"tags":[2]},{"query":2}):
            r=dispatch({"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"search_approved_cards","arguments":args}},"x")
            self.assertEqual(5,r["id"]); self.assertEqual(-32602,r["error"]["code"])

    def test_invalid_json_rpc_shape(self):
        self.assertEqual(-32600,dispatch({},"x")["error"]["code"])

    def test_protocol_and_missing_db(self):
        with tempfile.TemporaryDirectory() as d:
            db=Path(d)/"missing.sqlite"
            proc=subprocess.Popen([sys.executable,"-B","-m","storyloom.mcp_server","--db",str(db)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,cwd=Path(__file__).resolve().parents[2])
            msgs=[{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}, {"jsonrpc":"2.0","id":2,"method":"tools/list"}, {"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"search_approved_cards","arguments":{}}}]
            out,err=proc.communicate("\n".join(map(json.dumps,msgs))+"\n",timeout=10)
            self.assertEqual(0,proc.returncode,err)
            rows=list(map(json.loads,out.splitlines()))
            self.assertEqual("2024-11-05",rows[0]["result"]["protocolVersion"])
            self.assertEqual(1,len(rows[1]["result"]["tools"]))
            payload=json.loads(rows[2]["result"]["content"][0]["text"])
            self.assertEqual("blocked",payload["status"])
            self.assertFalse(db.exists())

if __name__ == "__main__": unittest.main()
