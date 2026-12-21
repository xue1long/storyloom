"""Small safe CLI for the SQLite source slice."""
import argparse
import json
import sys
try:
    from .sqlite_source import NMLError, SourceRepository
except ImportError:  # direct script invocation
    from sqlite_source import NMLError, SourceRepository

def main(argv=None):
    p=argparse.ArgumentParser(prog="nml-source"); p.add_argument("--db",required=True)
    sub=p.add_subparsers(dest="command",required=True)
    r=sub.add_parser("register"); r.add_argument("source_id"); r.add_argument("title"); r.add_argument("--key",required=True)
    for name in ("grant","revoke"):
        x=sub.add_parser(name); x.add_argument("source_id"); x.add_argument("principal"); x.add_argument("--key",required=True)
    v=sub.add_parser("version"); v.add_argument("source_id"); v.add_argument("version_id"); v.add_argument("source_ref"); v.add_argument("sha256"); v.add_argument("--key",required=True)
    l=sub.add_parser("list"); l.add_argument("source_id")
    q=sub.add_parser("query"); q.add_argument("source_id"); q.add_argument("version_id")
    sub.add_parser("status"); sub.add_parser("doctor")
    a=p.parse_args(argv); repo=None
    try:
        repo=SourceRepository(a.db, initialize=a.command not in ("status", "doctor"))
        if a.command=="register": out=repo.register(a.source_id,a.title,idempotency_key=a.key)
        elif a.command in ("grant","revoke"): out=getattr(repo,a.command)(a.source_id,a.principal,idempotency_key=a.key)
        elif a.command=="version": out=repo.version(a.source_id,a.version_id,a.source_ref,a.sha256,idempotency_key=a.key)
        elif a.command=="list": out=repo.list_versions(a.source_id)
        elif a.command=="query": out=repo.query_version(a.source_id,a.version_id)
        elif a.command=="status": out=repo.status()
        else: out=repo.doctor()
        print(json.dumps({"ok":True,"result":out},ensure_ascii=False,sort_keys=True)); return 0
    except NMLError as e:
        print(json.dumps({"ok":False,"error":e.code},sort_keys=True),file=sys.stderr); return 2
    except Exception:
        print('{"ok":false,"error":"storage_failure"}',file=sys.stderr); return 2
    finally:
        if repo: repo.close()

if __name__=="__main__": raise SystemExit(main())
