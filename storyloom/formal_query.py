"""Safe, read-only query facade for currently approved Storyloom cards."""
from pathlib import Path
from .sqlite_source import SourceRepository, NMLError, InvalidInput

_FIELDS = ("card_id", "revision", "type", "title", "mechanism", "conditions",
           "use_cases", "limits", "evidence", "uncertainties", "tags")

def _safe_card(card):
    content = card.get("content") or {}
    evidence = []
    for item in content.get("evidence", []) if isinstance(content.get("evidence", []), list) else []:
        if not isinstance(item, dict):
            continue
        clean = {k: item[k] for k in ("source_id", "version_id", "locator", "anchor", "anchors") if k in item}
        evidence.append(clean)
    out = {key: card.get(key, content.get(key)) for key in _FIELDS}
    out["status"] = "approved"
    out["evidence"] = evidence
    for key in ("conditions", "use_cases", "limits", "uncertainties", "tags"):
        if out[key] is None: out[key] = []
    return out

def formal_search(db_path, *, query=None, type=None, tags=None, source_id=None, limit=5, actor="local"):
    if limit.__class__ is not int or not 1 <= limit <= 20:
        raise InvalidInput()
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
