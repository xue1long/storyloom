"""Minimal local stdio MCP server exposing approved-card search only."""
import argparse
import json
import os
import sys
from .formal_query import formal_search

NAME = "search_approved_cards"
SCHEMA = {"type":"object", "properties": {
    "query":{"type":"string"}, "type":{"type":"string"},
    "tags":{"type":"array", "items":{"type":"string"}},
    "source_id":{"type":"string"}, "limit":{"type":"integer", "default":5, "minimum":1, "maximum":20}}, "additionalProperties":False}

def dispatch(msg, db_path):
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return {"jsonrpc":"2.0", "id":msg.get("id") if isinstance(msg,dict) else None, "error":{"code":-32600,"message":"Invalid request"}}
    method, ident, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method == "notifications/initialized": return None
    if method == "initialize":
        version = params.get("protocolVersion", "2024-11-05") if isinstance(params,dict) else "2024-11-05"
        if version not in ("2024-11-05", "2025-03-26", "2025-06-18"): version = "2024-11-05"
        result = {"protocolVersion":version,"capabilities":{"tools":{}},"serverInfo":{"name":"storyloom","version":"0.1.0"}}
    elif method == "ping": result = {}
    elif method == "tools/list": result = {"tools":[{"name":NAME,"description":"Read-only search of currently approved cards only.","inputSchema":SCHEMA}]}
    elif method == "tools/call":
        if not isinstance(params,dict) or params.get("name") != NAME:
            return {"jsonrpc":"2.0","id":ident,"error":{"code":-32602,"message":"Unknown tool or invalid parameters"}}
        args = params.get("arguments", {})
        if not isinstance(args,dict) or set(args)-set(SCHEMA["properties"]):
            return {"jsonrpc":"2.0","id":ident,"error":{"code":-32602,"message":"Invalid parameters"}}
        valid = (("query" not in args or isinstance(args["query"],str)) and
                 ("type" not in args or isinstance(args["type"],str)) and
                 ("source_id" not in args or isinstance(args["source_id"],str)) and
                 ("tags" not in args or isinstance(args["tags"],list) and all(isinstance(t,str) for t in args["tags"])) and
                 ("limit" not in args or args["limit"].__class__ is int and 1 <= args["limit"] <= 20))
        if not valid:
            return {"jsonrpc":"2.0","id":ident,"error":{"code":-32602,"message":"Invalid parameters"}}
        try:
            result = formal_search(db_path, **args)
        except Exception:
            return {"jsonrpc":"2.0","id":ident,"error":{"code":-32602,"message":"Invalid parameters"}}
        return {"jsonrpc":"2.0","id":ident,"result":{"isError":result["status"]=="blocked","content":[{"type":"text","text":json.dumps(result,separators=(",",":"))}]}}
    else:
        return {"jsonrpc":"2.0","id":ident,"error":{"code":-32601,"message":"Method not found"}}
    return {"jsonrpc":"2.0","id":ident,"result":result}

def main(argv=None):
    parser=argparse.ArgumentParser(); parser.add_argument("--db",default=os.environ.get("STORYLOOM_DB")); args=parser.parse_args(argv)
    if not args.db: parser.error("--db or STORYLOOM_DB is required")
    for line in sys.stdin:
        try:
            msg=json.loads(line); response=dispatch(msg,args.db)
            if response is not None: sys.stdout.write(json.dumps(response,separators=(",",":"))+"\n"); sys.stdout.flush()
        except Exception:
            sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":None,"error":{"code":-32600,"message":"Invalid request"}})+"\n"); sys.stdout.flush()

if __name__ == "__main__": main()
