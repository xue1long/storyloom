"""Safe, read-only query facade for currently approved Storyloom cards."""
from pathlib import Path
import re
from .sqlite_source import SourceRepository, NMLError, InvalidInput

_FIELDS = ("card_id", "revision", "type", "title", "mechanism", "conditions",
           "use_cases", "limits", "evidence", "uncertainties", "tags")

def _safe_card(card):
    content = card.get("content") or {}
    evidence = []
    for item in content.get("evidence", []) if isinstance(content.get("evidence", []), list) else []:
        if not isinstance(item, dict):
            continue
        clean = {}
        for key in ("source_id", "version_id", "locator", "anchor", "anchors"):
            value = item.get(key)
            if isinstance(value, str) and (len(value) > 512 or "\x00" in value or re.match(r"^(?:[A-Za-z]:[\\/]|/|\\\\)", value)):
                continue
            if key == "anchors" and isinstance(value, list):
                value = [v for v in value if isinstance(v, str) and len(v) <= 512 and not re.match(r"^(?:[A-Za-z]:[\\/]|/|\\\\)", v)]
            if isinstance(value, (str, list)):
                clean[key] = value
        evidence.append(clean)
    out = {key: card.get(key, content.get(key)) for key in _FIELDS}
    out["status"] = "approved"
    out["evidence"] = evidence
    for key in _FIELDS:
        if key in ("card_id", "revision", "type", "title", "mechanism"):
            out[key] = out[key] if isinstance(out[key], (str, int)) else None
        elif key != "evidence":
            out[key] = out[key] if isinstance(out[key], list) else []
    return out

def formal_search(db_path, *, query=None, type=None, tags=None, source_id=None, limit=5, actor="local"):
    if limit.__class__ is not int or not 1 <= limit <= 20:
        raise InvalidInput()
    if query is not None and (not isinstance(query, str) or len(query) > 512 or "\x00" in query): raise InvalidInput()
    if type is not None and (not isinstance(type, str) or len(type) > 128 or "\x00" in type): raise InvalidInput()
    if source_id is not None and (not isinstance(source_id, str) or len(source_id) > 128 or "\x00" in source_id): raise InvalidInput()
    if tags is not None and (not isinstance(tags, list) or any(not isinstance(t, str) or len(t) > 128 or "\x00" in t for t in tags)): raise InvalidInput()
    try:
        with SourceRepository(Path(db_path), initialize=False) as repo:
            report = repo.search_report(query=query, type=type, tags=tags, source_id=source_id,
                                        limit=limit, actor=actor)
            if report.get("status") == "blocked":
                return {"status": "blocked", "reason": report.get("reason") or "authority_blocked", "cards": []}
            cards = [_safe_card(card) for card in report.get("cards", [])]
            return {"status": "ok" if cards else "no_match", "cards": cards}
    except NMLError as exc:
        return {"status": "blocked", "reason": exc.code, "cards": []}
    except Exception:
        return {"status": "blocked", "reason": "storage_failure", "cards": []}
