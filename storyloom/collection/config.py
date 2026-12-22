"""Collection configuration loading and safe section accessors.

The unified collection config lives in ``config/collection.local.json`` (or
the path named by ``STORYLOOM_COLLECTION_CONFIG``). The checked-in example is
never loaded automatically, so every capability defaults to disabled.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

from .firecrawl import default_firecrawl_config, normalize_firecrawl_config
from .tavily import default_tavily_config, normalize_tavily_config

DEFAULT_LOCAL_CONFIG_RELPATH = Path("config") / "collection.local.json"
COLLECTION_CONFIG_ENV = "STORYLOOM_COLLECTION_CONFIG"


class CollectionConfigError(ValueError):
    """Safe configuration failure; messages never include host paths or secrets."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def default_collection_config() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "direct_fetch_allowed_domains": [],
        "tavily": default_tavily_config(),
        "firecrawl": default_firecrawl_config(),
    }


def _merge_collection_config(raw: dict[str, Any]) -> dict[str, Any]:
    merged = default_collection_config()
    merged.update(raw)
    domains = raw.get("direct_fetch_allowed_domains")
    if isinstance(domains, list):
        merged["direct_fetch_allowed_domains"] = [item for item in domains if isinstance(item, str)]
    else:
        merged["direct_fetch_allowed_domains"] = []
    merged["firecrawl"] = normalize_firecrawl_config(raw.get("firecrawl"))
    merged["tavily"] = normalize_tavily_config(raw.get("tavily"))
    return merged


def load_collection_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load the unified collection configuration.

    Resolution order: explicit ``path`` -> ``STORYLOOM_COLLECTION_CONFIG`` ->
    ``config/collection.local.json`` relative to the current working
    directory. A missing default local file returns the all-disabled default
    config; a missing explicitly named file, unreadable file, invalid JSON or
    non-object document raises ``CollectionConfigError`` with a safe reason.
    """
    source = "default"
    target: Path
    if path is not None:
        source = "explicit"
        target = Path(path)
    else:
        env_path = os.environ.get(COLLECTION_CONFIG_ENV, "").strip()
        if env_path:
            source = "env"
            target = Path(env_path)
        else:
            target = DEFAULT_LOCAL_CONFIG_RELPATH
    try:
        exists = target.exists()
    except OSError:
        raise CollectionConfigError("config_unreadable") from None
    if not exists:
        if source == "default":
            return default_collection_config()
        raise CollectionConfigError("config_not_found")
    try:
        with target.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        raise CollectionConfigError("invalid_json") from None
    except OSError:
        raise CollectionConfigError("config_unreadable") from None
    if not isinstance(raw, dict):
        raise CollectionConfigError("invalid_config")
    return _merge_collection_config(raw)


def firecrawl_section(config: Any) -> dict[str, Any]:
    """Return a normalized, independent copy of the Firecrawl section."""
    if not isinstance(config, dict):
        return default_firecrawl_config()
    section = config.get("firecrawl")
    if not isinstance(section, dict):
        return default_firecrawl_config()
    return normalize_firecrawl_config(copy.deepcopy(section))


def tavily_section(config: Any) -> dict[str, Any]:
    """Return a normalized, independent copy of the Tavily section."""
    if not isinstance(config, dict):
        return default_tavily_config()
    section = config.get("tavily")
    if not isinstance(section, dict):
        return default_tavily_config()
    return normalize_tavily_config(copy.deepcopy(section))
