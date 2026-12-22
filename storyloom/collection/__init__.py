"""Offline collection adapters (Firecrawl FX1, direct-origin, Tavily)."""
from __future__ import annotations

from .config import (
    COLLECTION_CONFIG_ENV,
    CollectionConfigError,
    default_collection_config,
    firecrawl_section,
    load_collection_config,
    tavily_section,
)
from .direct_origin import (
    DIRECT_ORIGIN_USER_AGENT,
    DirectOriginError,
    decode_http_body,
    direct_origin_fetch,
    response_text,
    validate_direct_origin_url,
)
from .firecrawl import (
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
from .tavily import (
    TavilyError,
    extract,
    normalize_tavily_config,
    proposal_id_for_url,
    search,
    tavily_post,
)

__all__ = [
    "COLLECTION_CONFIG_ENV",
    "CollectionConfigError",
    "default_collection_config",
    "firecrawl_section",
    "load_collection_config",
    "tavily_section",
    "DIRECT_ORIGIN_USER_AGENT",
    "DirectOriginError",
    "decode_http_body",
    "direct_origin_fetch",
    "response_text",
    "validate_direct_origin_url",
    "FirecrawlError",
    "firecrawl_effective_max_bytes",
    "firecrawl_fetch",
    "firecrawl_http_transport",
    "firecrawl_upstream_version",
    "normalize_firecrawl_config",
    "parse_firecrawl_response",
    "validate_firecrawl_base_url",
    "validate_firecrawl_target_url",
    "TavilyError",
    "extract",
    "normalize_tavily_config",
    "proposal_id_for_url",
    "search",
    "tavily_post",
]
