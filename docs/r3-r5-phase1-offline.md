# R3–R5 Phase 1 Offline Integration

## Scope

This integration brings together four locally completed branches. It is offline engineering evidence only and does not claim real-world acceptance. No network, real model, collection service, production data, or host MCP integration was used.

## Integrated lanes

- **R3 transport hardening:** hardened direct-origin, Firecrawl, and Tavily transport handling with timeout/response validation and redirect protections; default provider configuration remains disabled. `test_collection_real_transport.py` exercises injected transports.
- **R4 incremental sync:** schema v6 adds `collection_watermarks` and `collection_sync_locks`, with v4/v5→v6 upgrades, watermark handling, sync service, and `collection sync` CLI. No real discovery or scheduling was run.
- **R5 formal query and MCP:** adds `formal_query.py` and `mcp_server.py` with offline query/tool interfaces. Host integration remains pending.
- **R5 model provider:** adds provider-neutral adapter contracts in `model_provider.py`; no real model was called.

## Test evidence

Command: `python -B -m unittest discover -s storyloom/tests -p "test_*.py"`

Result: `Ran 285 tests in 39.212s`, `OK`, exit code 0 (2026-12-22). Offline CLI help probes passed for `collection sync --help` and `python -B -m storyloom.mcp_server --help`.

## Not done; authorization still needed

- R3 real-device/provider and network collection (P3).
- R4 real discovery, scheduler enablement, and production operation.
- R5 real model/content, human review, downstream consumption, and host MCP integration.
- Production data and external service credentials.

These items remain outside this offline phase and require separate authorization.
