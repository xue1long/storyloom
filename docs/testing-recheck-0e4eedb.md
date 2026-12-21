# NML V1.2 R1–R2 新架构独立验收测试复验报告（候选 0e4eedb） V1.0

## 文档控制与总体结论

| 项目 | 记录 |
|---|---|
| 报告名称/版本 | NML-V1.2-R1R2 新架构独立验收测试复验报告（候选 0e4eedb） V1.0（新建文件，未覆盖既有报告） |
| 执行时间（时区） | 2026-12-21 约 23:25 起至约 23:35（Asia/Shanghai，+08:00）；关键日志 UTC 时间戳见各日志文件记录（约 2026-12-21T15:25:29Z 起） |
| 执行者角色 | 独立复验执行者（Orca worker，task_id `task_d5c80487c937`，dispatch_id `ctx_095e7922fcc7`，orca session `orca_session_id:32edb8ed-10b3-4680-81cc-ecda8be9eea0`；本任务独立执行，未启动子代理/辅助 worker） |
| 复验模式 | **定向复验**：仅针对原验收报告 F-01/F-02/F-03 关闭目标与 4 个新架构测试模块直接回归，不扩展新范围，不启动后续轮次；候选源码只读，未修改、未提交、未推送、未暂存；未触碰其他工作区 |
| 候选仓库/分支 | `C:\Users\HP\orca\workspaces\screenwriting-skills\nml-r1r2-sqlite-verify2`；分支 `xue1long/nml-r1r2-sqlite-verify2` |
| 候选 Commit SHA | `0e4eedbd2e60562abc94c4d9217e0974a0905800`（开工与收工均精确核验；父提交 `07649d9024f30bd643c9af94e7ad166ae42e5543`） |
| 候选工作区状态 | 开工 `git status --porcelain=v1 --untracked-files=all` 无输出；收工同命令无输出；9 个候选文件 SHA-256 前后逐一一致；无 tracked/untracked 变更 |
| 候选变更范围 | 相对原验收候选 `07649d9`：6 个文件 +819 / -135（`sqlite_source.py`、`nml_cli.py`、`migration.py` 修改；`test_core_repository.py`、`test_nml_cli.py`、`test_migration_backup.py` 修改；`test_sqlite_source_slice.py` 未变）；diff 补丁 61,807 字节，SHA-256 `dbaea21e4a9c1887388e6ac164214013a86c939ca520e40d47179d96581a43eb` |
| 原报告核对 | 读取 `E:\002-素材收集\NML-V1.2-R1R2\04-testing\NML-V1.2-R1R2_新架构独立验收测试报告_候选07649d9_V1.0.md`（实算 SHA-256 `df5f114ff88d31ab1952897da27b922d43791190e875a1cc0ad6e167401ee5a2`），提取 F-01/F-02/F-03 关闭条件与原始失败输出 |
| 环境 | Windows 11 Pro 10.0.26300；Git Bash；Python 3.14.3（`C:\Users\HP\AppData\Local\Python\pythoncore-3.14-64\python.exe`，64-bit，MSC v.1944）；SQLite 3.50.4；git 2.53.0.windows.2；标准库 `unittest`（未使用 pytest 运行测试） |
| 隔离测试根 | 系统 TEMP：`C:\Users\HP\AppData\Local\Temp\nml-v12-retest-0e4eedb-20261221T232529`（下称 `<TESTBASE>`）；脚本、隔离数据库、日志、结果均在 `<TESTBASE>` 内；收工已清理并核验不存在 |
| 联网/模型/生产数据 | 未访问真实网络、未调用任何真实模型/provider、未进行外部采集、未读写生产数据或真实素材库；全部输入为合成文本/合成 fixture；所有 Python 调用均带 `-B` 且 `PYTHONDONTWRITEBYTECODE=1` |
| 4 个新架构测试模块回归 | 合并运行：**65 tests / OK / 退出码 0**（5+21+27+12；15.755s）；4 模块逐一单独运行亦全部 OK/rc0；日志哈希见 §2.3 |
| 独立探针结果 | F-01：50 检查，**PASS 50 / FAIL 0**；F-02：16 检查，**PASS 16 / FAIL 0**；F-03：56 检查，**PASS 56 / FAIL 0**（含 28 条缺库只读 CLI 子进程调用 + 15 条已填充库只读 CLI 调用） |
| 原缺陷关闭情况 | **F-01 关闭**（4 类篡改/删除 × search_eligible/search_report/get_card/approve rev1/revise+approve rev2/approve 既有 rev2/doctor/CLI 全部 fail-closed）；**F-02 关闭**（已填充库删 `schema_meta` 后 `initialize=True/False` 均抛 `SchemaMismatch`，主库文件/逻辑数据不重建、generation 不归零；真正空库仍可初始化）；**F-03 关闭**（缺库时 search 及其他 13 个只读命令均 rc=2 `not_found`、不创建文件/目录、不返回 `no_match`/rc0） |
| 结论 | **定向复验通过（工程/离线范围）。** 原验收报告 F-01、F-02、F-03 全部关闭目标经独立探针实际执行验证通过，4 个新架构测试模块直接回归 65/65 通过，未发现新的定向阻断项。观察项 2 条（非阻断，见 §5）。本结论仅限合成/离线工程范围，不构成真实模型、真实内容、人工审核、生产或后续轮次通过结论 |

> 本报告所有判定仅基于本次实际执行、退出码、stdout/stderr、数据库状态与隔离根文件；全部为合成 fixture/合成文本的离线工程证据。TEMP 清理前已记录全部产物哈希；本报告正文包含原始命令、计数、输出摘要与复现步骤。

---

## 1. 复验范围、依据与边界

### 1.1 原报告缺陷关闭目标（复验依据）

- **F-01（高，原 TX-06 / V1.2 §7.2 / AR-04 / 契约 §4）**：对 `source_versions.content_sha256` 篡改、`candidate_evidence.evidence_sha256` 篡改、`candidates.payload_json` 摘要篡改、`candidate_evidence` 行删除分别独立构造，验证 `search_eligible` / `search_report` / `get_card` / `approve` / `doctor` 必须 fail-closed；批准新 revision 前也须复验。
- **F-02（中，原 契约 §4 / V1.1 TX-06 / §2.1）**：已填充库直接 `DROP TABLE schema_meta` 后，`SourceRepository(db, initialize=True)` 与 `initialize=False` 都应抛 `SchemaMismatch`/`StorageFailure`，DB 文件/数据/generation 不变；真正空 DB 仍可 initialize。
- **F-03（低中，原 V1.2 §7.2 / AR-14 / V1.1 TX-06）**：CLI 对不存在 DB 的 `search` 不创建文件、不返回 `no_match`/rc0，须 rc2 安全错误；验证其他只读命令一致性。
- **直接回归**：执行 `test_sqlite_source_slice`、`test_core_repository`、`test_nml_cli`、`test_migration_backup` 四个新架构测试模块，记录真实命令、退出码、测试数、stdout/stderr、环境及日志哈希。

### 1.2 判定边界与非目标

- **合成/离线工程**：所有来源、版本、候选、卡、审批、数据库均为合成；全部位于系统 TEMP 的 `<TESTBASE>` 下。
- **不联网/不调模型/不碰生产**：未访问真实网络，未调用模型/provider，未触碰生产数据或真实素材库；未访问其他工作区（含 `nml-r1r2-impl`、`stonefish`）。
- **不扩展范围**：未重跑原报告 75+20+15 项全量探针矩阵，仅执行本任务书列明的 F-01/F-02/F-03 定向场景与 4 个测试模块直接回归；未执行旧 `test_nml.py`；不重新验收原报告已通过且未受本次改动影响的其他领域项（主要依赖候选自带回归模块与实现 diff 核对）。
- **明确非目标**：同等 OS 权限主体对整个 DB/备份/可执行文件的替换或回滚；UNC/网络共享/junction/reparse point/恶意文件系统；硬件/介质故障；跨机器并发/分布式事务；真实模型、真实采集、真实内容质量、人工审核、真实旧生产数据迁移（详见 §5/§6）。
- **只读约束**：候选源码未修改；探针与 DB 全部写入 `<TESTBASE>`；收工复核 9 个候选文件 SHA-256 与开工一致、`git status` 空。

---

## 2. 环境、开工核对与产物哈希

### 2.1 开工/收工核对与候选文件 SHA-256

- 开工核对：`pwd` = `/c/Users/HP/orca/workspaces/screenwriting-skills/nml-r1r2-sqlite-verify2`；`git rev-parse --abbrev-ref HEAD` = `xue1long/nml-r1r2-sqlite-verify2`；`git rev-parse HEAD` = `0e4eedbd2e60562abc94c4d9217e0974a0905800`；`git status --porcelain=v1` 无输出；`git log -1 --format='%H %P %ci %s'` = `0e4eedb… 07649d9… 2026-12-21 23:21:48 +0800 fix(nml): close independent acceptance evidence, schema and migration gaps`。
- 收工核对：同 cwd/分支/HEAD；`git status --porcelain=v1 --untracked-files=all` 无输出；`git diff --stat` 无输出；候选文件哈希前后一致（`CANDIDATE_HASHES_IDENTICAL`）。

| 候选文件（相对候选仓库） | 开工 SHA-256 | 收工 SHA-256 | 结论 |
|---|---|---|---|
| `novel_material_library/sqlite_source.py` | `0b7b3b7d2325f29cea2ad4ab7d51a6503e1d1b300e40fb5daa18ad03011cd46f` | 同左 | 一致 |
| `novel_material_library/nml_cli.py` | `cc460eacbd63f13cba9638daee5c6f66596d995d49e910a1a01c53b2553309b7` | 同左 | 一致 |
| `novel_material_library/migration.py` | `327d278796e16a31a7a1c427555665a5ec8e55fa9cf5bb31f528a26bb3ecb647` | 同左 | 一致 |
| `novel_material_library/backup.py` | `a22f83c6c9177bda8911132e5bb26e40b9ac8a2b18e572798cbe7dc05bb7e4d0` | 同左 | 一致 |
| `novel_material_library/source_cli.py` | `c589824dc4c44d01ecbe59fa22ebe5aa9a97547e72600a31c14e3b868778e062` | 同左 | 一致 |
| `novel_material_library/tests/test_sqlite_source_slice.py` | `a2165de44f8f49fe5266a2498ca81d7310b12f782ff70a9f04e23bf1d31b12f9` | 同左 | 一致 |
| `novel_material_library/tests/test_core_repository.py` | `05b4a5cdfff30c489d42c206d5f9df3ec899ae55ddd75199f8f2d09f3f969575` | 同左 | 一致 |
| `novel_material_library/tests/test_nml_cli.py` | `bdff75314ac6c9857526eaf5df96ddde60b3bb95d54d0d30c35debb1f3ce53b9` | 同左 | 一致 |
| `novel_material_library/tests/test_migration_backup.py` | `13d653f0622ead82f894d1ae6456f2efaeb4a7e2435929e90ed37df7eedd2d0d` | 同左 | 一致 |

### 2.2 候选实现 diff 独立检查

- 读取范围：原验收报告（含 F-01/F-02/F-03 原始失败输出与根因定位）、`git diff 07649d9 0e4eedb` 全量补丁（6 文件 +819/-135）。
- 关键实现核对（只读）：
  - `sqlite_source.py`：新增 `_candidate_integrity_problem()` / `_verify_candidate_integrity()`：校验 candidate payload 摘要、候选所属版本存在且摘要合法、`candidate_evidence` 行存在且序号连续、每条证据 `evidence_sha256` 与对应 `source_versions.content_sha256` 一致；接入 `_card_payload`（`get_card` 返回 `eligible=False` + 稳定 reason）、`_evaluate_approved`（`search_eligible`/`search_report` fail-closed）、`approve`、`revise_card`、`create_card`、`restore_card`、`list_candidates`/`get_candidate`；`doctor` 增加证据摘要一致性与候选缺证据行检查；`SourceRepository.__init__` 改为：无 `schema_meta` 时仅真正空库可初始化，已存在非空文件或含任一非内部 schema 对象则 `raise SchemaMismatch()`（先于任何 DDL/PRAGMA 写入）；`initialize=False` 无 `schema_meta` 亦 `SchemaMismatch`。
  - `nml_cli.py`：`_h_show/_h_versions/_h_list/_h_candidate_show/_h_candidate_list/_h_card_show/_h_card_history/_h_search` 改为 `_repo(args.db, initialize=False)`；新增 `_sanitize_output`/`_safe_basename` 输出脱敏，`_emit` 与 `main` 统一清洗。
  - `migration.py`：迁移批次改为单一 `repo.transaction()`，公开报告剥离宿主绝对路径（非 F-01/F-02/F-03 目标，仅随 diff 阅读并纳入直接回归）。
  - 测试新增：`test_candidate_payload_tamper_fails_closed_everywhere`、`test_version_content_sha_tamper_and_approve_rejected`、`test_candidate_evidence_sha_tamper_and_deletion_fail_closed`、`test_transaction_batch_commit_rollback_and_idempotency`、`test_missing_schema_meta_on_populated_db_fails_closed`、`test_search_missing_db_is_an_error_and_creates_no_directory`、`test_migrate_success_output_strips_absolute_host_paths`。
- diff 产物：`results/diff_07649d9_to_0e4eedb.patch`（61,807 字节，SHA-256 `dbaea21e4a9c1887388e6ac164214013a86c939ca520e40d47179d96581a43eb`）；`results/diff_07649d9_to_0e4eedb_stat.txt`（475 字节，SHA-256 `93468aef7e50bafc217db1ed9dafa94361a4f20e904953a82d2c396c54b2ee75`）。

### 2.3 四个新架构测试模块直接回归（真实命令/退出码/测试数/日志哈希）

环境：工作目录候选根；`PYTHONDONTWRITEBYTECODE=1`；`TMP=TEMP=TMPDIR=<TESTBASE>/tmp`；命令 `python -B -m unittest ...`；stdout+stderr 合并写入日志；日志包含命令、cwd、环境变量、开始/结束 UTC 时间与退出码。

| # | 命令（cwd=候选根） | 退出码 | 结果/测试数 | 日志文件（`<TESTBASE>/logs/`） | 日志 SHA-256 |
|---|---|---|---|---|---|
| 1 | `python -B -m unittest novel_material_library.tests.test_sqlite_source_slice novel_material_library.tests.test_core_repository novel_material_library.tests.test_nml_cli novel_material_library.tests.test_migration_backup` | 0 | `Ran 65 tests in 15.755s` / `OK` | `unittest_combined.log`（836 字节） | `f85cb01533953ce5d983046752a5a72f942f001c50d9f33bc549a097a2297346` |
| 2 | `python -B -m unittest novel_material_library.tests.test_sqlite_source_slice` | 0 | `Ran 5 tests in 1.709s` / `OK` | `unittest_test_sqlite_source_slice.log`（663 字节） | `440de8c1a573ac770196710e72d1f3d3a9cc28263d6a5d3e1cf4ea09b3667608` |
| 3 | `python -B -m unittest novel_material_library.tests.test_core_repository` | 0 | `Ran 21 tests in 4.268s` / `OK` | `unittest_test_core_repository.log`（668 字节） | `39b0da85b197c2a2749beea1f4f2ec08afd067dba43f3367fc84b8c1598a1a9a` |
| 4 | `python -B -m unittest novel_material_library.tests.test_nml_cli` | 0 | `Ran 27 tests in 5.849s` / `OK` | `unittest_test_nml_cli.log`（650 字节） | `314171ee27307bd27af017425f1a3fab5849b028c7dfa63cdb24db950af994b3` |
| 5 | `python -B -m unittest novel_material_library.tests.test_migration_backup` | 0 | `Ran 12 tests in 5.726s` / `OK` | `unittest_test_migration_backup.log`（662 字节） | `7ea500973e7833287f67eefd7b58eba516ed6174e4c18e02ed196ec6b77eabaa` |

合并日志时间戳：2026-12-21T15:27:59Z 至 15:28:17Z；4 模块单独运行时间 15:28:17Z–15:28:43Z。测试数由原候选 58 增至 65（核心仓库 16→21、CLI 25→27、迁移备份 12；slice 5 不变），全部通过（65/65）。日志中无 FAIL/ERROR/Traceback。

### 2.4 独立探针脚本、结果与日志哈希（清理前实算）

全部探针位于 `<TESTBASE>/scripts/`，以 `python -B <script> <TESTBASE> <候选根>` 执行，工作目录/数据库/fixture 均在 `<TESTBASE>/work` 内。

| 产物（相对 `<TESTBASE>`） | 字节 | SHA-256 | 执行退出码 / 结果 |
|---|---|---|---|
| `scripts/probe_f01.py` | 19,238 | `84a02a49dbcd029947a7ced3f728bf95f080000e96ce4d3f0787e29162050343` | 退出 0；50 检查，PASS 50 / FAIL 0 |
| `scripts/probe_f02.py` | 14,324 | `380d119e689047c7d7762e098bb9ee295fbf73967b01b04e044167a9c9baa071` | 退出 0；16 检查，PASS 16 / FAIL 0 |
| `scripts/probe_f03.py` | 14,175 | `e6b794b02e813c0f4e6b379ca42bb9f04d19c409afa3ef86e69c65ea3ffd2a64` | 退出 0；56 检查，PASS 56 / FAIL 0 |
| `logs/probe_f01.log` | 9,316 | `40aa450cbd352ec3fdef8e7431ad917f496cdfc8792a694f99a626409efea113` | F-01 探针标准输出（逐项 PASS 明细）+ RC 记录 |
| `logs/probe_f02.log` | 9,103 | `b2fc14e9fa1ea05fdbf4135ccec7813fec604156acf5f863f4f6b65d3a677d15` | F-02 探针标准输出 + RC 记录 |
| `logs/probe_f03.log` | 9,097 | `3a21436b067f8411ce0f4330d212c45067401f822e0e51e09d11d2c1a0ca1ceb` | F-03 探针标准输出 + RC 记录 |
| `logs/diag_sidecar.log` | 1,317 | `4bbf25672f0abf914084adc997b73825b66b3e4f3ed04f40d3013244f9088546` | WAL 只读打开 sidecar 辅助诊断日志（见 §5 O-2） |
| `results/probe_f01_results.json` | 12,367 | `5ab1730f2a8928044235fe219c433cb8dfcc237b06cb4b7b2a0c8056796f8c9d` | F-01 结构化逐项结果 |
| `results/probe_f02_results.json` | 11,150 | `48ad4e38b84e471ac55ac0f1f83fefd1f89d2ebfc86f073171469db2b055fcd0` | F-02 结构化逐项结果 |
| `results/probe_f03_results.json` | 12,528 | `e5de53c891ac3a41f4f143b475702bae10ce11964da45f00af80c6415a810982` | F-03 结构化逐项结果 |
| `results/candidate_files_pre.sha256` | 983 | `82573622b6a36e4187c2cae652dee1d2aad7c94ed9bc2b437b1b7c1530591e45` | 开工候选文件哈希清单 |
| `results/candidate_files_post.sha256` | 983 | `82573622b6a36e4187c2cae652dee1d2aad7c94ed9bc2b437b1b7c1530591e45` | 收工候选文件哈希清单（与开工一致） |
| `results/git_status_pre.txt` / `_post.txt` | 0 / 0 | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` | 开工/收工工作区均 clean |
| `results/head_info.txt` | 183 | `7c8a724681fe89c10c8415124e0beb19c8a810c365364a81584a315618f4021c` | HEAD/父提交/时间/提交说明 |
| `results/diff_07649d9_to_0e4eedb.patch` | 61,807 | `dbaea21e4a9c1887388e6ac164214013a86c939ca520e40d47179d96581a43eb` | 候选实现 diff |
| `results/diff_07649d9_to_0e4eedb_stat.txt` | 475 | `93468aef7e50bafc217db1ed9dafa94361a4f20e904953a82d2c396c54b2ee75` | diff stat |

> 探针自检与修正说明（透明记录，非候选缺陷）：最终运行前进行过以下探针自身修正，均不改变候选行为判定：
> 1. F-02/F-03 初版以“目录内文件集合严格相等”判断只读不变性，发现任何 `initialize=False` 只读打开 WAL 模式 SQLite 库都会留下 0 字节 `-wal` 与 32,768 字节 `-shm` sidecar。独立诊断（`logs/diag_sidecar.log`）证明：对**健康**已填充库执行只读打开或 CLI `status` 同样产生该 sidecar，且主库文件 SHA-256 前后完全一致；对已删 `schema_meta` 库的 `initialize=True` 不产生 sidecar 且同样 `SchemaMismatch`。因此修正判定口径为“主库文件字节 + 逻辑对象/行转储完全一致、无 `schema_meta` 重建”，sidecar 单独记录为观察项 O-2。
> 2. F-02 的 `schema_version=99` 健全性检查初版误复用“`schema_meta` 必须不存在”条件导致误报；修正为仅对 `schema_meta` 丢失场景要求该表不存在，v99 场景要求该表存在且版本 99 时抛出 `SchemaMismatch`。
> 3. F-03 已填充库只读输出敏感词检查初版把卡片标题误列为禁止词（正常只读 `card show`/`search` 应返回合成标题）；修正为缺库场景禁止任何内容/路径泄漏，已填充只读场景仅禁止路径/Traceback/SQL/`SECRET`，并单独校验预期结果。
>
> 修正后最终运行结果稳定：F-01 50/50、F-02 16/16、F-03 56/56 全部 PASS。

---

## 3. 逐项复验结果

### 3.1 原缺陷关闭目标逐项判定

| 缺陷 | 关闭条件（原报告） | 复验结果 | 关键证据（探针/命令） |
|---|---|---|---|
| F-01（高） | 证据/版本摘要不符、候选 payload 摘要不符、`candidate_evidence` 缺失时，正式查询/批准/doctor fail-closed；批准新 revision 前复验 | **PASS（关闭）** | §3.2：T1–T4 各 12 项（含 CLI 补充）全部 PASS；S0 基线证明夹具与正向路径有效；50/50 |
| F-02（中） | 已填充库删除 `schema_meta` 后 `initialize=True/False` 均抛 `SchemaMismatch`/`StorageFailure`，DB 文件/数据/generation 不变；真正空 DB 仍可 initialize | **PASS（关闭）** | §3.3：`initialize=False`/`True` 均 `SchemaMismatch:schema_mismatch`，主库文件/逻辑转储不变、`schema_meta` 未重建、generation 未归零；4 类空库均正常初始化；16/16 |
| F-03（低中） | 缺库 `search` 不创建文件、不返回 `no_match`/rc0、rc2 安全错误；其他只读命令一致 | **PASS（关闭）** | §3.4：缺库 2 种路径情形 × 14 个只读命令 = 28 项全部 rc=2 `error/not_found`、不建文件/目录、单行 JSON、无路径/Traceback；已初始化空库仍 `no_match`/rc0；56/56 |
| 直接回归 | 4 个新架构测试模块执行并记录命令/退出码/测试数/输出/日志哈希 | **PASS** | §2.3：合并 65 tests OK rc0（15.755s）；单独 5/21/27/12 均 OK rc0；日志哈希已记录 |

**总体结论：定向复验通过（工程/离线范围）。**

### 3.2 F-01 独立探针明细（50 检查：PASS 50 / FAIL 0）

**夹具构造（全合成，独立新建 DB）**：`register("src-1")` → `grant("src-1","local")` → `version("src-1","v1","synthetic/alpha.txt", sha256:aaaa…64a)` → `create_candidate("c1","src-1","v1",{"summary":"synthetic summary"})`（自动登记 `candidate_evidence` 1 行，`evidence_sha256 = sha256:aaaa…`）→ `create_card("m1","c1", {type:"technique", title:"SYNTHETIC CARD TITLE ALPHA", mechanism:…, evidence:[{source_id:"src-1",version_id:"v1",anchor:"anchor-1"}]})` → `approve("m1",1)`。篡改通过独立 `sqlite3.connect(db)` 直接执行 SQL（非 Repository 写路径），随后每次调用使用新的 `SourceRepository(db)` 实例并关闭。

**S0 基线与正向路径（2 项，PASS）**
- `S0.baseline_untampered`：未篡改时 `search_eligible()` 返回 `['m1']`；`search_report()` `status=ok`、cards=`['m1']`；`get_card('m1')` `eligible=True`；`doctor()` `ok=True`。证明探针判定非空转。
- `S0.baseline_approve_ok`：未批准夹具上 `approve("m1",1)` 成功（`state=approved`）。

**四类独立篡改/缺失场景**
- **T1**：`UPDATE source_versions SET content_sha256='sha256:bbbb…64b' WHERE source_id='src-1' AND version_id='v1'`（合法但不同摘要；`candidate_evidence.evidence_sha256` 仍为 `sha256:aaaa…`）。
- **T2**：`UPDATE candidate_evidence SET evidence_sha256='sha256:cccc…64c' WHERE candidate_id='c1'`。
- **T3**：`UPDATE candidates SET payload_json='{"summary":"tampered"}' WHERE candidate_id='c1'`（与 `payload_sha256` 不符）。
- **T4**：`DELETE FROM candidate_evidence WHERE candidate_id='c1'`（1 行→0 行）。

每类场景独立执行 12 项检查（`.0` 篡改生效核对；`.1–.7` Repository API；`.8–.10` CLI 子进程补充；`.11` 检查后状态只读核对），全部 PASS：

| 检查项 | 判定口径 | T1 version_sha | T2 evidence_sha | T3 payload | T4 evidence 删除 |
|---|---|---|---|---|---|
| `.0 tamper_applied` | 直接 SQL rows_changed=1 且读回确认不一致/缺失 | PASS（rows=1，version=bbbb…，evidence=aaaa…） | PASS（rows=1，version=aaaa…，evidence=cccc…） | PASS（rows=1，payload_json 已改，payload_sha 不变） | PASS（rows=1，evidence 行=0） |
| `.1 search_eligible` | 必须抛出 NML 错误（或结果不含 m1） | PASS：`InvariantViolation:invariant_violation` | PASS：`InvariantViolation:invariant_violation` | PASS：`InvariantViolation:invariant_violation` | PASS：`InvariantViolation:invariant_violation` |
| `.2 search_report` | 必须 `status=blocked`、`cards=[]`、`reason` 非空 | PASS：`blocked/invariant_violation`，cards=[]，total_approved=0，eligible_before_filter=0，blocked=0，returned=0 | 同左 PASS | 同左 PASS | 同左 PASS |
| `.3 get_card` | 不得返回 `eligible=True`；须抛错或 `eligible=False` 且 reason 非空 | PASS：`eligible=False reason=evidence_invalid`，approval_state=approved | PASS：`eligible=False reason=evidence_invalid` | PASS：`eligible=False reason=candidate_invalid` | PASS：`eligible=False reason=evidence_invalid` |
| `.4 doctor` | `ok=False` 且 issues 含对应问题码 | PASS：`ok=False issues=['candidate_evidence']` | PASS：`ok=False issues=['candidate_evidence']` | PASS：`ok=False issues=['candidate_digest']` | PASS：`ok=False issues=['candidate_evidence']` |
| `.5 approve rev1（未批准夹具）` | 必须拒绝（NML 错误），批准行=0，事件/generation 不变 | PASS：`InvariantViolation`，approvals=0，events=5，gen=5 | 同左 PASS | 同左 PASS | 同左 PASS |
| `.6 revise rev2 后 approve rev2（原已批准 rev1）` | 篡改后 `revise_card` 必须拒绝；尝试 `approve(m1,2)` 亦拒绝；current_revision 仍=1、批准仍仅原 rev1 | PASS：revise=`InvariantViolation`，approve=`Conflict`，meta gen=6/events=6/approvals=1/approved=1/current_rev=1 | 同左 PASS | 同左 PASS | 同左 PASS |
| `.7 approve 既有未批准 rev2` | 先建 rev2（未批准）再篡改，`approve(m1,2)` 必须拒绝，批准行=0，events 不变 | PASS：`InvariantViolation`，approvals=0，events=6 | 同左 PASS | 同左 PASS | 同左 PASS |
| `.8 CLI search`（补充） | 子进程 rc=2、单行 JSON、`status=blocked`、`cards=[]`、reason 非空、无标题/路径泄漏、stderr 空 | PASS：rc=2 blocked/invariant_violation cards=[] | 同左 PASS | 同左 PASS | 同左 PASS |
| `.9 CLI doctor`（补充） | rc=2、`status=blocked`、`ok=false`、issues 含对应码、无路径泄漏 | PASS：rc=2 blocked unhealthy_database issues=['candidate_evidence'] | 同左 PASS | PASS：issues=['candidate_digest'] | PASS：issues=['candidate_evidence'] |
| `.10 CLI card show`（补充） | 不呈现为可用：rc=0 时 `result.eligible=false` 且 reason 非空，或 rc=2 拒绝 | PASS：rc=0 eligible=False reason=evidence_invalid | 同左 PASS | PASS：rc=0 eligible=False reason=candidate_invalid | PASS：rc=0 eligible=False reason=evidence_invalid |
| `.11 探针后只读核对` | meta（generation/events/approvals/approved/current_revision）与篡改后基线一致 | PASS | PASS | PASS | PASS |

**原报告失败输出 vs 本次实际输出对照：**

| 子探针 | 原候选 07649d9（FAIL） | 候选 0e4eedb（本次实测，PASS） |
|---|---|---|
| P3.d 候选 payload 篡改 | `search_eligible` 仍返回 `['m1']`；`search_report`=ok；doctor 仅 `candidate_digest` | `search_eligible` 抛 `InvariantViolation`；`search_report`=blocked/invariant_violation cards=[]；`get_card` eligible=False/candidate_invalid；doctor `candidate_digest` |
| P3.e `source_versions.content_sha256` 篡改 | `search_eligible` 返回 `['m1']`；`get_card` eligible=True；report ok；doctor `[]` | `search_eligible` 抛 `InvariantViolation`；`search_report` blocked/invariant_violation cards=[]；`get_card` eligible=False/evidence_invalid；doctor `['candidate_evidence']` |
| P3.f `candidate_evidence.evidence_sha256` 篡改 | 同上，未阻断 | 同上全部 fail-closed；doctor `['candidate_evidence']` |
| P3.i `candidate_evidence` 行删除 | 同上，未阻断 | 同上全部 fail-closed；doctor `['candidate_evidence']` |
| P3.j 篡改后修订+批准新 revision | `approve` 成功 `approved rev=2` | `revise_card(m1→rev2)` 抛 `InvariantViolation`；随后 `approve(m1,2)` `Conflict`；rev1 原批准未被替换，approvals=1/approved=1/current_rev=1；既有未批准 rev2 场景 `approve(m1,2)` 抛 `InvariantViolation` 且 approvals=0 |

**日志/结果哈希**：`logs/probe_f01.log` SHA-256 `40aa450cbd352ec3fdef8e7431ad917f496cdfc8792a694f99a626409efea113`；`results/probe_f01_results.json` SHA-256 `5ab1730f2a8928044235fe219c433cb8dfcc237b06cb4b7b2a0c8056796f8c9d`（均清理前实算）。

**最小复现（与探针等价，合成文本）**：
1. 用 `SourceRepository(db)` 建立 `src-1`/`v1`/`c1`/`m1` 并 `approve("m1",1)`；
2. 以普通 `sqlite3.connect(db)` 执行 T1/T2/T3/T4 任一 SQL 并提交；
3. 重新打开 `SourceRepository(db)` 调用 `search_eligible()`（预期 `InvariantViolation`）、`search_report()`（预期 `blocked`/`cards=[]`）、`get_card("m1")`（预期 `eligible=False` 且 reason 非空）、`doctor()`（预期 `ok=False` 且对应 issue）；对未批准卡或新 revision 调用 `approve`（预期 NML 错误且无新批准行）。

### 3.3 F-02 独立探针明细（16 检查：PASS 16 / FAIL 0）

**夹具**：新建 `populated.sqlite3`，经 Repository 写入 7 次命令：`register src-1`、`register src-2`、`grant src-1 local`、`version src-1 v1`、`create_candidate c1`、`create_card m1`、`approve m1 1`。关闭连接后实测 `status={schema_version:2, generation:7, journal_mode:'wal', foreign_keys:1}`、`events=7`、`doctor ok=True issues=[]`。随后用独立 `sqlite3.connect` 执行 `DROP TABLE schema_meta; COMMIT;`（此操作改变数据库，作为对比基线）。删除后表集合为 13 张（`approvals, candidate_evidence, candidates, card_revisions, command_dedup, events, index_meta, material_cards, migration_runs, search_index, source_grants, source_versions, sources`），无 `schema_meta`；行计数 `approvals=1, candidate_evidence=1, candidates=1, card_revisions=1, command_dedup=7, events=7, index_meta=0, material_cards=1, migration_runs=0, search_index=0, source_grants=1, source_versions=1, sources=2`。

**判定口径**：每次打开尝试后核对（a）异常类型属于 `(SchemaMismatch, StorageFailure)`；（b）主库文件 SHA-256 与字节数不变；（c）逻辑转储（`sqlite_master` 对象定义 + 全部表排序行）SHA-256 与行计数不变；（d）`schema_meta` 仍不存在（未被重建、generation 未归零）。WAL sidecar 单独记录，不计为数据变更（见 O-2）。

| 检查项 | 操作/输入 | 实际结果 | 结论 |
|---|---|---|---|
| `F02.0.populated_fixture_ready` | 构建并关闭已填充库 | gen=7，events=7，doctor ok=True issues=[] | PASS |
| `F02.1.schema_meta_dropped` | 直接 SQL `DROP TABLE schema_meta` | 表集合不含 `schema_meta`；其余 13 表与行计数如上 | PASS |
| `F02.2.initialize_false_fail_closed_no_change` | `SourceRepository(db, initialize=False)` | 抛 `SchemaMismatch:schema_mismatch`；主库文件不变=True；逻辑转储不变=True；`schema_meta` 仍不存在；新增 sidecar `populated.sqlite3-wal`(0)、`-shm`(32768) | PASS |
| `F02.3.initialize_true_fail_closed_no_change` | `SourceRepository(db)`（默认 `initialize=True`） | 抛 `SchemaMismatch:schema_mismatch`；主库文件不变=True；逻辑转储不变=True；行计数不变；`schema_meta` 未重建；无 sidecar 新增 | PASS |
| `F02.4.repeat_initialize_true_still_fail_closed` | 再次 `initialize=True` | 仍抛 `SchemaMismatch`，主库/逻辑不变 | PASS |
| `F02.5.cli_status_fail_closed_no_change` | `nml_cli --db db status` | rc=2，`blocked/schema_mismatch`，message=`database schema mismatch`；主库/逻辑不变；`schema_meta` 不存在 | PASS |
| `F02.5.cli_search_fail_closed_no_change` | `nml_cli --db db search --query synthetic` | rc=2，`blocked/schema_mismatch`；不返回 `no_match`；主库/逻辑不变；`schema_meta` 不存在 | PASS |
| `F02.5.cli_doctor_fail_closed_no_change` | `nml_cli --db db doctor` | rc=2，`blocked/schema_mismatch`；主库/逻辑不变 | PASS |
| `F02.5.cli_list_fail_closed_no_change` | `nml_cli --db db list` | rc=2，`blocked/schema_mismatch`；主库/逻辑不变 | PASS |
| `F02.5.cli_register_fail_closed_no_change` | `nml_cli --db db register src-9 "Synthetic Nine" --key k-cli-reg` | rc=2，`blocked/schema_mismatch`；未写入来源；主库/逻辑不变；无 sidecar 新增 | PASS |
| `F02.6.empty_nonexistent_path_initializes` | 不存在路径 `empty_nonexistent.sqlite3` → `SourceRepository` | 成功打开；generation=0；doctor ok=True（warnings `['index_missing']`）；14 表含 `schema_meta` 1 行；`initialize=False` 重开成功 | PASS |
| `F02.7.empty_zero_byte_file_initializes` | 已存在 0 字节文件 → `SourceRepository` | 成功打开；generation=0；doctor ok=True；`schema_meta` 1 行；只读重开成功 | PASS |
| `F02.8.empty_missing_parent_initializes` | 父目录不存在的新路径 → `SourceRepository` | 创建父目录并初始化；generation=0；doctor ok=True；只读重开成功 | PASS |
| `F02.9.empty_sqlite_touched_file_initializes` | 经 `sqlite3.connect`+`close` 触碰的 0 字节文件（pre_size=0） | 成功打开；generation=0；doctor ok=True；只读重开成功 | PASS |
| `F02.10.sanity_populated_opens` | 正常已填充库 `initialize=True/False` | 均成功；generation=7（与删除前一致）；只读与读写打开均正常 | PASS |
| `F02.11.sanity_schema99_still_mismatch` | 副本 `UPDATE schema_meta SET schema_version=99` 后 `initialize=True/False` | 两者均抛 `SchemaMismatch:schema_mismatch`；主库/逻辑不变 | PASS |

**原报告 P10.3 对比**：原候选 `initialize=False → StorageFailure；initialize=True → 成功打开并重建 schema_meta，generation 2→0`；本次 `initialize=False → SchemaMismatch:schema_mismatch`（关闭，且属于允许类型）、`initialize=True → SchemaMismatch:schema_mismatch`（关闭），未重建 `schema_meta`、未归零 generation、主库文件与逻辑数据不变，CLI 默认 `initialize=True` 写命令与只读命令均 rc=2 `schema_mismatch`。

**日志/结果哈希**：`logs/probe_f02.log` SHA-256 `b2fc14e9fa1ea05fdbf4135ccec7813fec604156acf5f863f4f6b65d3a677d15`；`results/probe_f02_results.json` SHA-256 `48ad4e38b84e471ac55ac0f1f83fefd1f89d2ebfc86f073171469db2b055fcd0`。

**最小复现（合成文本）**：
1. `python -B -c` 用 `SourceRepository(db)` 写 `register`/`grant`/`version`/`create_candidate`/`create_card`/`approve` 后 `close()`；
2. 独立 `sqlite3.connect(db)` 执行 `DROP TABLE schema_meta` 并提交关闭；
3. 分别调用 `SourceRepository(db, initialize=False)` 与 `SourceRepository(db)`：预期均抛 `SchemaMismatch`（或 `StorageFailure`）；用只读/副本方式核对 `schema_meta` 不存在、其它表行数不变、主库文件哈希不变；
4. 对不存在路径、0 字节文件分别 `SourceRepository(path)`：预期正常初始化，`status().generation == 0`、`doctor().ok is True`。

### 3.4 F-03 独立探针明细（56 检查：PASS 56 / FAIL 0）

**夹具**：在 `<TESTBASE>/work/f03` 使用真实 CLI 子进程（`python -B -m novel_material_library.nml_cli --db <PATH> ...`，`cwd=候选根`，`PYTHONDONTWRITEBYTECODE=1`，`TMP/TEMP/TMPDIR=<TESTBASE>/tmp`）种子 7 条命令：`register src-1`、`grant src-1 local`、`version src-1 v1 synthetic/gamma.txt sha256:aaaa…`、`candidate create c1 --payload-file …`、`card create m1 --content-file …`、`approve m1 --revision 1`、`rebuild-index`，全部 rc=0 `status=ok`，stderr 空。

**判定口径（缺库只读命令）**：rc 必须=2；stdout 为单行 JSON 对象；stderr 空；`ok=false`；`status ∈ {error, blocked}`；`error_code` 为非空安全码且 ≠ `no_match`；不得出现 `no_match`/`ok` 成功状态或 `cards` 字段；DB 文件及 `-wal/-shm` 不得被创建；父目录不存在时不得被创建；输出不得含 `Traceback`、`sqlite3`、`SELECT `、`SECRET`、合成卡片标题、`<TESTBASE>`/候选根绝对路径。

**A. 缺库路径 × 14 个只读命令 = 28 项（全部 PASS）**

两种缺库情形：`missing_dir/deep/nml.sqlite3`（父目录不存在）、`existing_dir/nml.sqlite3`（父目录存在、文件不存在）。命令：`search --query x`、`status`、`doctor`、`index-status`、`show src-1`、`versions src-1`、`list`、`source show src-1`、`source versions src-1`、`source list`、`candidate show c1`、`candidate list`、`card show m1`、`card history m1`。

| 检查类别 | 实际结果（两情形一致） | 结论 |
|---|---|---|
| search（F-03 原失败项 C0.2） | rc=2；`status=error`、`ok=false`、`error_code=not_found`、`message='resource not found'`；`db_created=false`；`missing_dir` 未创建；单行 JSON；stderr 空；无泄漏 | PASS ×2 |
| status / doctor / index-status | 各 rc=2 `error/not_found`；不创建 DB；无泄漏 | PASS ×6 |
| show / versions / list / source 变体（6 个） | 各 rc=2 `error/not_found`；不创建 DB；无泄漏 | PASS ×12 |
| candidate show / candidate list / card show / card history | 各 rc=2 `error/not_found`；不创建 DB；无泄漏 | PASS ×8 |

全部 28 条实际输出均为：`{"error_code": "not_found", "message": "resource not found", "ok": false, "status": "error"}`（单行、排序键 JSON），无 `no_match`、无 rc0、无文件/目录创建。

**B. 真正已初始化空库区分（5 项，PASS）**

| 检查项 | 命令 | 实际结果 | 结论 |
|---|---|---|---|
| `F03.empty_initialized.search_no_match_rc0` | `search --query x`（空库已存在） | rc=0，`status=no_match`、`reason=no_approved_cards`、`cards=[]` | PASS |
| `F03.empty_initialized.list_ok_rc0` | `list` | rc=0，`status=ok`、`ok=true`、`result=[]` | PASS |
| `F03.empty_initialized.status_ok_rc0` | `status` | rc=0，`generation=0`、`schema_version=2` | PASS |
| `F03.empty_initialized.doctor_ok_rc0` | `doctor` | rc=0，`ok=true`、`issues=[]` | PASS |
| `F03.empty_initialized.card_show_not_found_rc2` | `card show m1` | rc=2，`error/not_found`（已存在 DB，未新建） | PASS |

说明：正常空权威仍返回 `no_match`/rc0（与缺库 rc2 `not_found` 明确区分），符合“不能用空数组把权威读取异常伪装为正常零结果”且保留合法无命中语义。

**C. 已填充库只读命令一致性与只读性（15 项，PASS）**

在种子生成的已填充库（含 1 来源/版本/候选/卡/批准 + 重建索引，generation=7）上执行：`show src-1`、`versions src-1`、`list`、`source show/versions/list src-1`、`candidate show c1`、`candidate list`、`card show m1`、`card history m1`、`search --query synthetic`、`search --query no-such-term-xyz`、`status`、`doctor`、`index-status`。15 项均 rc=0、单行 JSON、stderr 空、无路径/Traceback/SQL/`SECRET` 泄漏；每次调用后主库文件字节与逻辑转储（对象定义+全部行）与调用前完全一致（`state_substantively_unchanged=True`），generation 保持 7；预期语义：`search --query synthetic` → `status=ok`、cards=`['m1']`；`search --query no-such-term-xyz` → `status=filtered`、`reason=filters_excluded_all`、cards=`[]`；`card show m1` → `eligible=True`；`doctor` → `ok=True`、`issues=[]`、`warnings=[]`、generation=7；`index-status` → `state=ok`。

**原报告 C0.2 / O-CLI-READ-CREATES-DB 对比**：原候选缺库 `search` rc=0 `no_match` 且建库、`card_show/history`、`candidate_show`、`sources_list` 均建库；本次 14 个只读命令在两种缺库情形下均 rc=2 `not_found`、零创建、零泄漏。

**日志/结果哈希**：`logs/probe_f03.log` SHA-256 `3a21436b067f8411ce0f4330d212c45067401f822e0e51e09d11d2c1a0ca1ceb`；`results/probe_f03_results.json` SHA-256 `e5de53c891ac3a41f4f143b475702bae10ce11964da45f00af80c6415a810982`。

**最小复现（合成文本）**：
1. `python -B -m novel_material_library.nml_cli --db <TEMP>\no-such\nml.sqlite3 search --query x`（父目录不存在）：预期 rc=2，stdout 单行 JSON `status=error, error_code=not_found`，目录/文件均未创建；
2. 将 `search --query x` 替换为 `status`/`doctor`/`index-status`/`show src-1`/`versions src-1`/`list`/`source show …`/`candidate show c1`/`candidate list`/`card show m1`/`card history m1`，预期均 rc=2 `not_found` 且零创建。

---

## 4. 直接回归测试模块汇总

| 模块 | 测试数 | 结果 | 退出码 | 耗时 | 日志 SHA-256 |
|---|---|---|---|---|---|
| `novel_material_library.tests.test_sqlite_source_slice` | 5 | OK | 0 | 1.709s | `440de8c1a573ac770196710e72d1f3d3a9cc28263d6a5d3e1cf4ea09b3667608` |
| `novel_material_library.tests.test_core_repository` | 21 | OK | 0 | 4.268s | `39b0da85b197c2a2749beea1f4f2ec08afd067dba43f3367fc84b8c1598a1a9a` |
| `novel_material_library.tests.test_nml_cli` | 27 | OK | 0 | 5.849s | `314171ee27307bd27af017425f1a3fab5849b028c7dfa63cdb24db950af994b3` |
| `novel_material_library.tests.test_migration_backup` | 12 | OK | 0 | 5.726s | `7ea500973e7833287f67eefd7b58eba516ed6174e4c18e02ed196ec6b77eabaa` |
| 合并运行（4 模块） | 65 | OK | 0 | 15.755s | `f85cb01533953ce5d983046752a5a72f942f001c50d9f33bc549a097a2297346` |

全部日志原文均位于 `<TESTBASE>/logs/`（已随 TEMP 清理），清理前已记录 SHA-256；每条日志均含 cwd、`PYTHONDONTWRITEBYTECODE=1`、`TMP/TEMP/TMPDIR`、完整命令、unittest 输出与退出码。

---

## 5. 观察项（不构成阻断）

| ID | 观察事实（实测） | 评估 |
|---|---|---|
| O-1 | F-01 场景下 `get_card('m1')` 与 CLI `card show m1` 仍返回诊断性卡片内容，但强制 `eligible=False` 且给出稳定阻断原因（`evidence_invalid` 或 `candidate_invalid`）；`approval_state` 仍显示 `approved`（审批行未被删除，仅资格失效）。正式查询入口 `search_eligible` 抛 `InvariantViolation`、`search_report` 返回 `blocked/cards=[]`。 | 与原报告已接受的撤权语义 O-3（`eligible=false` 为准、不返回为当前可用/已批准结果）一致；本次 F-01 原失败点 `eligible=True` 已消除，不构成阻断。建议消费方以 `eligible` 为准（非本轮范围）。 |
| O-2 | 对 WAL 模式 SQLite 库执行任意只读打开（`SourceRepository(..., initialize=False)` 或 CLI `status`/缺库后已存在库只读命令）后，目录中会出现 0 字节 `-wal` 与 32,768 字节 `-shm` sidecar；辅助诊断 `logs/diag_sidecar.log` 证明对**健康**已填充库同样发生，且主库文件 SHA-256 前后完全一致（`main_unchanged=True`），逻辑数据/行计数/generation 不变；`initialize=True` 抛错路径不产生 sidecar。 | SQLite WAL 只读连接的标准伴随文件行为，非本次 F-02/F-03 引入，也不改变主库文件、逻辑数据或 generation；不构成定向阻断。 |
| O-3 | 原报告列的 O-1（create_candidate 幂等分支位于授权前）、O-2（混合源 filtered/blocked 计数）、O-4～O-7 未在本次定向范围重新测试；本任务仅验证 F-01/F-02/F-03 关闭与直接回归。 | 未扩展范围；不改变本次定向结论。 |

---

## 6. 未验证范围、非目标与 NOT_RUN 登记

| 项目 | 状态 | 说明 |
|---|---|---|
| 原验收报告全部 75+20+15 项探针矩阵重跑 | NOT_RUN（范围外） | 本任务限定 F-01/F-02/F-03 关闭目标与 4 模块直接回归；其余原已通过项未重跑（其中受影响核心路径由 65 个模块测试直接回归覆盖） |
| 真实模型/provider、真实生成质量 | NOT_RUN | R1/R2 范围外；未发起任何模型调用 |
| 真实文学内容质量、NDS 内容判断、人工审核 | NOT_RUN | 全部为合成 fixture/合成文本 |
| Firecrawl/P2 真实采集、增量、调度、真实网络 | NOT_RUN | 未访问网络；不声称任何采集结论 |
| 真实旧生产数据迁移 | NOT_RUN | 未读取/写入生产素材库；`migration.py` 仅经 `test_migration_backup` 模块直接回归 |
| Atlas/MCP/编剧消费端集成、旧 `test_nml.py` 回归 | NOT_RUN | 不在定向范围 |
| 整库/备份/可执行文件替换或回滚、UNC/junction/reparse point、硬件/介质故障、跨机并发 | 非目标 | 按原冻结边界明确不承诺 |
| 后续轮次/复审循环 | 未启动 | 本报告为一次性定向复验，不启动后续轮次 |

---

## 7. TEMP 清理与收尾记录

- 隔离测试根：`C:\Users\HP\AppData\Local\Temp\nml-v12-retest-0e4eedb-20261221T232529`（脚本 3 个、结果 JSON 3 个、日志 8 类、工作库与诊断副本均位于其内）。
- 清理前已逐一记录本报告 §2.3/§2.4 所列全部脚本/结果/日志的字节数与 SHA-256。
- 清理动作：`rm -rf "$TB"`；清理后核验 `test -e "$TB"` 为 `no`，且 `$TEMP/nml-v12-retest-0e4eedb-*` 无残留（`no_retest_temp_dirs_remain`）。
- 收尾核对：候选仓库 `git status --porcelain=v1 --untracked-files=all` 无输出；9 个候选文件 SHA-256 与开工一致；未提交、未推送、未暂存、未修改任何候选源码或测试文件；未触碰其他工作区。

**最终结论：定向复验通过（工程/离线范围）。** 原验收 FAIL 项 F-01、F-02、F-03 的关闭目标均经本次独立构造与实际执行验证关闭，4 个新架构测试模块直接回归 65/65 通过，未发现新的定向阻断项；本结论仅限合成/离线工程范围，不构成真实模型接入、真实内容质量、人工审核、生产消费或后续轮次通过结论，本执行者不启动后续轮次。
