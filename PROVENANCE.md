# Storyloom Provenance and Traceability

- Project name: 叙事织库 / Storyloom
- Repository creation date: 2026-12-22
- Source repository: `https://github.com/xue1long/screenwriting-skills`
- Source functional candidate commit (current sync baseline, validated): `dd5eb6ee119d8f89a1bc977d1f9183ddc34e0c3f`
- Previous source functional candidate commit (initial import baseline, retained as history): `0e4eedbd2e60562abc94c4d9217e0974a0905800`
- Source docs naming commit: `7b0a27fca6c14ed4fb1549fd9ee3f2fcc27b588a`

## What was imported

The following new-architecture modules were copied from the source candidate and have the package name changed from `novel_material_library` to `storyloom` (imports, test expectations and references adjusted accordingly; no functional logic was intentionally changed).

### Initial import (source candidate 0e4eedb)

- `storyloom/sqlite_source.py` (updated by the dd5eb6e sync)
- `storyloom/nml_cli.py` (updated by the dd5eb6e sync)
- `storyloom/migration.py`
- `storyloom/backup.py`
- `storyloom/source_cli.py`
- `storyloom/tests/test_sqlite_source_slice.py` (updated by the dd5eb6e sync)
- `storyloom/tests/test_core_repository.py` (updated by the dd5eb6e sync)
- `storyloom/tests/test_nml_cli.py` (updated by the dd5eb6e sync)
- `storyloom/tests/test_migration_backup.py`

### V1.2 R1–R2 sync (source candidate dd5eb6e)

Same package rename rule (`novel_material_library` → `storyloom`); no functional logic changed:

- Updated: `storyloom/sqlite_source.py`, `storyloom/nml_cli.py`, `storyloom/tests/test_sqlite_source_slice.py`, `storyloom/tests/test_core_repository.py`, `storyloom/tests/test_nml_cli.py`
- Newly imported: `storyloom/pipeline.py`, `storyloom/quality.py`, `storyloom/tests/test_pipeline.py`, `storyloom/tests/fixtures/pipeline_p0_samples.json` (5 clearly synthetic P0 samples: M02, M04, M05, M06, M11)
- Unchanged by the candidate and kept as-is: `storyloom/migration.py`, `storyloom/backup.py`, `storyloom/source_cli.py`, `storyloom/tests/test_migration_backup.py`, `storyloom/tests/__init__.py`

Historical legacy implementation (`novel_material_library/nml.py`, old `test_nml.py`), source `config/`, `prompts/`, source directory README, old reports and original evidence remain in the source repository/archive; they are not part of this standalone repository runtime path.

### Post-sync local additions (P1–P2 offline collection adapters, not imported from a source candidate)

Implemented directly in this standalone repository on branch `feat/collection-p1-p2` (owner-approved P1–P2 scope; offline-only). The legacy `nml.py` adapter layer was used as a design/test reference only; no legacy file-library authority was restored and no source-candidate commit is claimed for these additions:

- `storyloom/collection/__init__.py`, `config.py`, `firecrawl.py`, `direct_origin.py`, `tavily.py`, `service.py`
- `config/collection.example.json` (all providers disabled by default)
- Schema v5 tables in `storyloom/sqlite_source.py`: `collection_proposals`, `collection_approvals`, `collection_runs`, `provider_usage`; atomic v4→v5 upgrade path
- CLI `collection` subcommands in `storyloom/nml_cli.py`
- Tests: `storyloom/tests/test_collection_adapters.py`, `test_collection_repository.py`, `test_collection_service.py`
- `docs/collection-offline-p1-p2.md`

These additions are offline-only in P1–P2: all tests inject transports, no real network/model calls are made, and real collection (P3) remains NOT_RUN and requires separate owner authorization. Fresh independent test/security verification is required for this branch before merge/push.

### R3–R5 phase 1 offline integration (four local branches)

Merged locally as four no-ff commits; this records implementation provenance only, not real-world acceptance:

- R3 transport hardening: `direct_origin.py`, `firecrawl.py`, `tavily.py`, and real-transport tests.
- R4 incremental scheduler: schema v6 watermarks and sync locks, v4/v5 upgrade, sync service/CLI, incremental tests.
- R5 formal query and MCP: `formal_query.py`, `mcp_server.py`, and offline interface tests.
- R5 model adapter: `model_provider.py` and provider contract tests.
- Full offline suite: 285 tests OK (39.212s, exit code 0). No real network, model, content, production data, or host MCP integration was used.
- Details and outstanding authorization boundaries: `docs/r3-r5-phase1-offline.md`.

Copied documentation snapshot (public/sanitized documents under `docs/`; original internal reports remain authoritative for the source candidate provenance):

- `docs/product-baseline-v1.1.md`
- `docs/architecture-root-cause-v1.0.md`
- `docs/transaction-schema-contract-v1.0.md`
- `docs/naming-record-v1.0.md`
- `docs/testing-recheck-0e4eedb.md` (historical, candidate 0e4eedb)
- `docs/security-recheck-0e4eedb.md` (historical, candidate 0e4eedb)
- `docs/delivery-report-v1.0.md` (historical, candidate 0e4eedb)
- `docs/delivery-report-v1.1.md` (new, candidate dd5eb6e)
- `docs/testing-recheck-dd5eb6e.md` (new, candidate dd5eb6e)
- `docs/security-recheck-dd5eb6e.md` (new, candidate dd5eb6e)
- `docs/development-report-v1.2-r1r2.md` (new, candidate dd5eb6e)

## Verification provenance

- Independent verification for the current sync baseline is anchored on the test and security department final PASS for source candidate `dd5eb6e`:
  - Test department final recheck: PASS (engineering/offline scope); G6 doctor/trigger probes 949/949 PASS; F-01/F-02/F-03 and write-gate probes 181/181 PASS; full unittest 164/164 OK on the source repository (exit code 0).
  - Security department final recheck: PASS (static/in-scope); doctor trigger diagnostic, equivalent definition compatibility, read-only non-repair, Repository init/runtime trigger gates and marker/manifest/approval/query invariants all passed; full 164 tests OK.
  - Developer self-test on the source candidate: 164 tests OK (65.801s).
- Fix evolution on the path to `dd5eb6e` (historical failures retained, not overwritten): `72981f6` (initial V1.2 R1–R2 candidate; test FAIL, security corrected PASS) → `ed3f98b` (test FAIL, security stage FAIL) → `6603503` (test PASS, security stage FAIL) → `0b3dd5b` (test PASS, security stage FAIL) → `ea6eb2b` (test FAIL, security PASS) → `dd5eb6e` (test PASS, security PASS). Each historical conclusion remains bound to its candidate; final judgment uses the `dd5eb6e` reports.
- The previously imported candidate `0e4eedb` keeps its historical verification records (`docs/testing-recheck-0e4eedb.md`, `docs/security-recheck-0e4eedb.md`, `docs/delivery-report-v1.0.md`).
- After the repository split, tests must be re-run in this standalone repository; results are governed by this repository's own test record and commit. Recorded standalone run (2026-12-22): `python -B -m unittest discover -s storyloom/tests -p "test_*.py"` → `Ran 127 tests in 44.967s`, `OK`, exit code 0. The source total of 164 tests includes the legacy `test_nml.py` (37 tests) and the source package test `__init__` layout; those legacy tests are not migrated here.
- Any behavior-changing change in this new repository requires fresh verification.
