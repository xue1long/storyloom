# 叙事织库 Storyloom

叙事织库（Storyloom）是面向原创小说、短故事及影视剧本开发的本地故事素材库：把有来源、可追溯的素材拆解、蒸馏为可检索、可组合、可迁移的故事机制与知识卡片，并以单一 SQLite 事务权威库保证审批、版本、证据与查询的一致性。

- 项目名称：**叙事织库 / Storyloom**
- 仓库/包名：`storyloom`（Python 包 `storyloom`；本仓库是独立项目）
- 来源：由 `screenwriting-skills` 仓库的新架构模块拆分为独立仓库；来源功能提交 `dd5eb6ee119d8f89a1bc977d1f9183ddc34e0c3f`（上一基线 `0e4eedbd2e60562abc94c4d9217e0974a0905800` 保留为历史）、文档提交 `7b0a27fca6c14ed4fb1549fd9ee3f2fcc27b588a`。源仓库包名 `novel_material_library` 在本仓库统一替换为 `storyloom`（仅包名替换，不改变功能逻辑）。
- 历史兼容：`NML-*` 文档编号、旧文件库 `nml.py`、历史报告保留在原项目/归档中，不在本仓库的运行时权威路径内；本仓库只包含新架构实现、测试与文档副本。

## 范围与状态

- 当前实现为本地离线工程候选（SQLite 单一事务权威，schema v4），不依赖第三方包，仅使用 Python 标准库与 `sqlite3`。
- V1.2 R1–R2 已补完：
  - **本地正文 ingest**：授权来源正文规范化、段落锚点 `p0001...`、`raw_retention=allowed|denied`（`denied` 不保存原文，仅保存摘要、锚点元数据与权利标记）。
  - **provider-neutral 离线 pipeline**：`Extract → Distill → Validate → 待审`，仅使用离线 fixture provider，不联网、不调用真实模型；dry-run 零写入、零候选合法、永不 approve、失败保留已完成阶段、幂等与 run 记录持久化。
  - **quality**：G01–G06 确定性门禁与 Q01–Q06 审阅准备，只给 PASS/NEEDS_REVIEW/REJECT 审阅建议，不产生批准。
  - **合成 P0 样本**：5 份明确合成样本 M02 人物、M04 情节、M05 冲突、M06 场景、M11 信息控制，见 `storyloom/tests/fixtures/pipeline_p0_samples.json`。
  - **schema v4 与触发器校验**：`source_ingest_meta` 不可变 marker + `anchors_manifest_sha256` + `no_update`/`no_delete`/`no_replace` 触发器；Repository 初始化与运行期校验必需触发器（缺失/弱化 fail-closed）；`doctor` 以规范化定义诊断触发器且只读不修复。
- P2/Firecrawl 外部采集不在本仓库当前范围；真实模型/真实内容/人工审核/生产数据/外部集成未验证或未授权。

## 独立验证

- 独立验证以源仓库候选 `dd5eb6e` 的测试部/安全部最终 PASS 为准：
  - 测试部最终 PASS（工程/离线范围）：G6 doctor/触发器探针 949/949；F-01/F-02/F-03 与写门禁探针 181/181；全量 unittest 164/164 OK（含源仓库 legacy `test_nml.py` 37 项）。详见 `docs/testing-recheck-dd5eb6e.md`。
  - 安全部最终 PASS（静态/范围内）：doctor 缺失/弱化触发器诊断、等价合法定义不误报、只读不修复、Repository 初始化/运行期门禁、marker/manifest/审批/查询不变量回归；全量 164 tests OK。详见 `docs/security-recheck-dd5eb6e.md`。
  - 开发自测：源仓库 164 tests OK（65.801s）。最终交付摘要见 `docs/delivery-report-v1.1.md`，开发报告摘要见 `docs/development-report-v1.2-r1r2.md`。
- 历史基线 `0e4eedb` 的验证记录见 `docs/testing-recheck-0e4eedb.md`、`docs/security-recheck-0e4eedb.md`、`docs/delivery-report-v1.0.md`（保留为历史）。
- 本独立仓库不含源仓库 legacy `test_nml.py`；拆仓后全量测试以本仓库实际运行结果为准（见下方“测试”）。

## 模块结构

| 文件 | 职责 |
|---|---|
| `storyloom/sqlite_source.py` | SQLite schema v4、单事务 Repository/UseCase：来源/授权/版本、Candidate、MaterialCard/Revision、审批绑定与撤销、权威查询、派生索引、事件与 doctor；正文 ingest/锚点/段落、pipeline run 持久化、`source_ingest_meta` marker 与触发器初始化/运行期校验 |
| `storyloom/nml_cli.py` | 统一安全 CLI：JSON 输出、错误分类与退出码、只读命令不建库、成功响应去除宿主绝对路径；含 `source ingest/anchors/paragraphs`、`pipeline run/show/list` |
| `storyloom/pipeline.py` | provider-neutral 离线 `Extract → Distill → Validate → 待审` 编排：离线 fixture provider、dry-run 零写入、零候选合法、永不 approve、失败保留已完成阶段、幂等与 run 报告 |
| `storyloom/quality.py` | 确定性 G01–G06 门禁与 Q01–Q06 审阅准备/建议、指纹与近似提示；只给建议，不产生批准 |
| `storyloom/migration.py` | 显式只读旧数据迁移：预检/拒绝/歧义报告、dry-run、单事务导入与迁移前备份 |
| `storyloom/backup.py` | SQLite 一致性备份、校验与显式恢复辅助 |
| `storyloom/source_cli.py` | Source 切片小型 CLI（步骤2 兼容入口） |
| `storyloom/tests/` | 5 个测试模块：`test_sqlite_source_slice.py`、`test_core_repository.py`、`test_nml_cli.py`、`test_migration_backup.py`、`test_pipeline.py`；合成 fixture `storyloom/tests/fixtures/pipeline_p0_samples.json`（5 份 P0 样本） |

## 快速开始

以下命令在本仓库根目录执行；`--db` 为 SQLite 权威数据库路径，所有写命令需要 `--key` 幂等键。

```powershell
# 来源登记、授权与版本
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 source register src-1 "示例来源" --key k-reg
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 source grant src-1 local --key k-grant
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 source version src-1 v1 "https://example.org/src-1/v1" "sha256:<64位小写十六进制内容摘要>" --key k-ver

# Candidate / Card / 审批
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 candidate create c1 --source-id src-1 --version-id v1 --payload-file .\payload.json --key k-cand
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 card create m1 --candidate c1 --content-file .\content.json --key k-card
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 approve m1 --revision 1 --key k-appr

# 查询、索引、健康检查
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 search --query "授权 冲突" --limit 5
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 rebuild-index --key k-idx
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 doctor

# 本地正文 ingest 与锚点/段落（ingest 直接创建新版本，需使用未登记的 version_id；denied 时不保存原文）
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 source ingest src-1 v-ingest --text-file .\sample.txt --raw-retention allowed --key k-ingest
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 source ingest src-1 v-denied --text-file .\sample.txt --raw-retention denied --source-ref "synthetic://ref/2" --key k-ingest-2
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 source anchors src-1 v-ingest
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 source paragraphs src-1 v-ingest

# 离线 pipeline（仅离线 fixture；不联网、不调用真实模型；永不 approve）
# extract.json 形如 {"candidates": [...]}，distill.json 形如 {"cards": [...]}；零候选/零卡片合法
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 pipeline run --source-id src-1 --version-id v-ingest --extract-file .\extract.json --distill-file .\distill.json --dry-run
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 pipeline run --source-id src-1 --version-id v-ingest --extract-file .\extract.json --distill-file .\distill.json --run-id run-1 --key k-run
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 pipeline show run-1
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 pipeline list --source-id src-1 --version-id v-ingest

# 显式迁移（默认 dry-run；--apply 前先备份）
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 migrate .\legacy-root --dry-run
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 migrate .\legacy-root --apply --backup .\backup.sqlite3

# 备份与校验
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 backup --output .\backup.sqlite3
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 backup-verify .\backup.sqlite3
```

完整命令参数与错误码见 `python -m storyloom.nml_cli --help`（子命令可用 `source --help`、`pipeline --help` 查看）。输入 JSON 仅来自显式文件参数或 stdin（上限 2,000,000 字节）；错误输出为单行安全 JSON，不包含 traceback、SQL、原始内容或宿主绝对路径。`pipeline run` 的 `--dry-run` 只读、在缺库时也不建库且不需要 `--key`；非 dry-run 需要 `--key`，返回内容仅为待审草稿与安全 run 报告。

## 数据与事务不变量

- **单一权威**：SQLite 数据库是唯一领域权威；`search_index` 等派生表可重建且不决定资格。
- **单事务写入**：领域写命令在一个 `BEGIN IMMEDIATE` 事务内完成幂等校验、领域写入、事件、去重与 generation 更新；异常回滚。迁移批次在同一 Repository 事务中导入并写入 `migration_runs`。
- **审批与证据**：审批绑定精确 card revision 与内容摘要；每卡最多一个当前有效 approved；修订/归档使旧批准失效；Candidate/Evidence/SourceVersion 摘要与证据行在查询、批准与 doctor 中复验。
- **正文 ingest 与锚点**：文本规范化（`\r\n`/`\r` → `\n`、逐行去尾空白、去首尾空行）后按空行切分段落并锚定 `p0001...`；`raw_retention=denied` 不存原文，仅存哈希与锚点元数据，`get_paragraphs` 按 fail-closed 拒绝。`source_ingest_meta`（`ingested`/`metadata_only` marker）与 `anchors_manifest_sha256` 不可变，并受 `no_update`/`no_delete`/`no_replace` 触发器保护；摘要/锚点篡改或删除均 fail-closed。
- **触发器门禁**：Repository 初始化与运行期读写快照校验 7 个必需触发器（`events`、`card_revisions`、`source_ingest_meta` 的不可变触发器），缺失/弱化抛 `SchemaMismatch`；`doctor` 以规范化定义只读诊断并报告 `schema_triggers`，不自动修复。
- **pipeline 与 quality 边界**：pipeline 仅使用离线 fixture provider，不联网、不调用真实模型，永不 approve；gate/review 结果（PASS/NEEDS_REVIEW/REJECT）只是审阅建议，不构成批准。
- **失败关闭**：来源撤权/失效、版本或证据摘要不符、证据缺失、schema 缺失/不匹配、缺库只读查询均拒绝；派生索引损坏不改变权威资格。
- **不可变审计**：`events` 与 `card_revisions` 受不变量/触发器保护。
- **幂等可追溯**：所有写操作接受幂等键与 actor；pipeline 以确定性 ID/幂等键复用已有资产；未知结果先核对权威状态，不盲目重放。

## 威胁模型与明确非目标

本候选按**本地单用户、可信宿主**设计。宿主需通过目录 ACL/运行方式确保模型或普通消费者不能改写权威数据库、备份或可执行文件。明确不保证：同 OS 权限主体整体替换/回滚数据库或备份；UNC/网络共享、Windows junction/reparse point 等特殊路径及 TOCTOU；硬件/断电故障；分布式多机并发；真实模型或 Firecrawl 外部行为与内容质量。真实模型/真实内容/人工审核/外部采集/R3–R5 及完整 TX 矩阵仍为 `NOT_RUN`，不得据此宣称生产可用。

## 测试

```powershell
python -B -m unittest discover -s storyloom/tests -p "test_*.py"
```

拆仓后本独立仓库实际运行结果（2026-12-22）：**Ran 127 tests in 44.967s — OK**（退出码 0）。覆盖 5 个测试模块（Source 切片、Core 仓库、CLI、迁移/备份、离线 pipeline/quality）及合成 fixture `storyloom/tests/fixtures/pipeline_p0_samples.json`（5 份明确合成 P0 样本）。源仓库同候选全量 164 tests OK（含 legacy `test_nml.py` 37 项）；该旧测试不随本仓库迁移，因此本仓库测试数为 127。验证结果以本仓库最终测试记录与提交为准；已冻结的产品/测试/安全历史证据见 `docs/`。

## 目录

```
storyloom/                      # 本独立仓库根目录
├── README.md
├── LICENSE
├── PROVENANCE.md
├── .gitignore
├── docs/
│   ├── product-baseline-v1.1.md
│   ├── architecture-root-cause-v1.0.md
│   ├── transaction-schema-contract-v1.0.md
│   ├── naming-record-v1.0.md
│   ├── testing-recheck-0e4eedb.md
│   ├── security-recheck-0e4eedb.md
│   ├── delivery-report-v1.0.md
│   ├── testing-recheck-dd5eb6e.md
│   ├── security-recheck-dd5eb6e.md
│   ├── delivery-report-v1.1.md
│   └── development-report-v1.2-r1r2.md
└── storyloom/
    ├── __init__.py
    ├── sqlite_source.py
    ├── nml_cli.py
    ├── pipeline.py
    ├── quality.py
    ├── migration.py
    ├── backup.py
    ├── source_cli.py
    └── tests/
        ├── __init__.py
        ├── test_sqlite_source_slice.py
        ├── test_core_repository.py
        ├── test_nml_cli.py
        ├── test_migration_backup.py
        ├── test_pipeline.py
        └── fixtures/
            └── pipeline_p0_samples.json
```

## 已知限制

- 迁移仅支持限定旧布局子集；`needs_review`、歧义审批、缺失/非法 `version_order`、多修订历史、旧 P2 审批等按规则拒绝/报告，需人工处理；旧根只读，不隐式双写。
- 未包含旧文件库 `nml.py`、旧测试 `test_nml.py`、源 `config/`、`prompts/` 与源目录 README；历史报告原件保留在源 `screenwriting-skills` 仓库/归档中作为追溯证据。
- 真实模型、真实小说内容、人工审核、生产数据、P2/Firecrawl 实机采集与 R3–R5 未纳入验证（`NOT_RUN`）。
- 并发 DDL、逐语句硬崩溃/断电注入、Windows junction/mount/UNC/TOCTOU 实机等运行级场景为 `NEEDS_REVIEW`，未验证。
- pipeline 仅支持离线 fixture provider（不联网、不调用真实模型）；`quality` 的 PASS/NEEDS_REVIEW/REJECT 仅是审阅建议，不产生批准；真实内容质量与真实人工审核未验证。

## 许可证

本项目采用 **MIT License**，完整条款见 [LICENSE](LICENSE)。Copyright (c) 2026 xue1long。
