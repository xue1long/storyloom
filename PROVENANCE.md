# Storyloom Provenance and Traceability

- Project name: 叙事织库 / Storyloom
- Repository creation date: 2026-12-22
- Source repository/workspace: `C:\Users\HP\orca\workspaces\screenwriting-skills\nml-r1r2-sqlite-v1`
- Source repository remote/branch: `https://github.com/xue1long/screenwriting-skills.git` / `xue1long/nml-r1r2-sqlite-v1`
- Source functional candidate commit (validated): `0e4eedbd2e60562abc94c4d9217e0974a0905800`
- Source docs naming commit: `7b0a27fca6c14ed4fb1549fd9ee3f2fcc27b588a`

## What was imported

The following new-architecture modules were copied from the source candidate and have the package name changed from `novel_material_library` to `storyloom` (imports, test expectations and references adjusted accordingly; no functional logic was intentionally changed):

- `storyloom/sqlite_source.py`
- `storyloom/nml_cli.py`
- `storyloom/migration.py`
- `storyloom/backup.py`
- `storyloom/tests/test_sqlite_source_slice.py`
- `storyloom/tests/test_core_repository.py`
- `storyloom/tests/test_nml_cli.py`
- `storyloom/tests/test_migration_backup.py`

Historical legacy implementation (`novel_material_library/nml.py`, `source_cli.py`, old `test_nml.py`), old reports and original evidence remain in the source repository/archive; they are not part of this standalone repository runtime path.

Copied documentation snapshot (original content, renamed filenames under `docs/`):

- `docs/product-baseline-v1.1.md`
- `docs/architecture-root-cause-v1.0.md`
- `docs/transaction-schema-contract-v1.0.md`
- `docs/testing-recheck-0e4eedb.md`
- `docs/security-recheck-0e4eedb.md`
- `docs/delivery-report-v1.0.md`
- `docs/naming-record-v1.0.md`

## Verification provenance

- Test department targeted recheck on candidate `0e4eedb`: F-01 50/50, F-02 16/16, F-03 56/56 PASS; four new-architecture modules 65/65 OK.
- Security department targeted recheck: PASS (static/in-scope), 102 tests OK on source candidate.
- After standalone repository creation/package rename, run the complete repository test suite (`python -B -m unittest discover -s storyloom/tests -p "test_*.py"`); record results in the initial commit/report.
- Original evidence reports remain authoritative for the source candidate provenance; any behavior-changing change in this new repository requires fresh verification.
