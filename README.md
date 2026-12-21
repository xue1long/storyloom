# 叙事织库 Storyloom

叙事织库（Storyloom）是面向原创小说、短故事及影视剧本开发的本地故事素材库：把有来源、可追溯的素材拆解、蒸馏为可检索、可组合、可迁移的故事机制与知识卡片，并以单一 SQLite 事务权威库保证审批、版本、证据与查询的一致性。

- 项目名称：**叙事织库 / Storyloom**
- 仓库/包名：`storyloom`（Python 包 `storyloom`；本仓库是独立项目）
- 来源：由 `screenwriting-skills` 仓库的新架构模块拆分为独立仓库；来源功能提交 `0e4eedbd2e60562abc94c4d9217e0974a0905800`、文档提交 `7b0a27fca6c14ed4fb1549fd9ee3f2fcc27b588a`
- 历史兼容：`NML-*` 文档编号、旧文件库 `nml.py`、历史报告保留在原项目/归档中，不在本仓库的运行时权威路径内；本仓库只包含新架构实现、测试与文档副本。

## 范围与状态

- 当前实现为本地离线工程候选（SQLite 单一事务权威），不依赖第三方包，仅使用 Python 标准库与 `sqlite3`。
- P2/Firecrawl 外部采集不在本仓库当前范围；真实模型/真实内容/人工审核/生产数据/外部集成未验证或未授权。
- 独立验证：独立测试定向复验与本仓库功能候选 `0e4eedb` 的通过记录见 `docs/testing-recheck-0e4eedb.md`；独立安全复验见 `docs/security-recheck-0e4eedb.md`；最终交付报告见 `docs/delivery-report-v1.0.md`。拆仓后的本仓库重新运行测试的结果见本文件下方及提交记录。

## 模块结构

| 文件 | 职责 |
|---|---|
| `storyloom/sqlite_source.py` | SQLite schema、单事务 Repository/UseCase：来源/授权/版本、Candidate、MaterialCard/Revision、审批绑定与撤销、权威查询、派生索引、事件与 doctor |
| `storyloom/nml_cli.py` | 统一安全 CLI：JSON 输出、错误分类与退出码、只读命令不建库、成功响应去除宿主绝对路径 |
| `storyloom/migration.py` | 显式只读旧数据迁移：预检/拒绝/歧义报告、dry-run、单事务导入与迁移前备份 |
| `storyloom/backup.py` | SQLite 一致性备份、校验与显式恢复辅助 |
| `storyloom/source_cli.py` | Source 切片小型 CLI（步骤2 兼容入口） |
| `storyloom/tests/` | 事务、领域不变量、CLI、迁移/备份测试 |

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

# 显式迁移（默认 dry-run；--apply 前先备份）
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 migrate .\legacy-root --dry-run
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 migrate .\legacy-root --apply --backup .\backup.sqlite3

# 备份与校验
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 backup --output .\backup.sqlite3
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 backup-verify .\backup.sqlite3
```

完整命令参数与错误码见 `python -m storyloom.nml_cli --help`。输入 JSON 仅来自显式文件参数或 stdin（上限 2,000,000 字节）；错误输出为单行安全 JSON，不包含 traceback、SQL、原始内容或宿主绝对路径。

## 数据与事务不变量

- **单一权威**：SQLite 数据库是唯一领域权威；`search_index` 等派生表可重建且不决定资格。
- **单事务写入**：领域写命令在一个 `BEGIN IMMEDIATE` 事务内完成幂等校验、领域写入、事件、去重与 generation 更新；异常回滚。迁移批次在同一 Repository 事务中导入并写入 `migration_runs`。
- **审批与证据**：审批绑定精确 card revision 与内容摘要；每卡最多一个当前有效 approved；修订/归档使旧批准失效；Candidate/Evidence/SourceVersion 摘要与证据行在查询、批准与 doctor 中复验。
- **失败关闭**：来源撤权/失效、版本或证据摘要不符、证据缺失、schema 缺失/不匹配、缺库只读查询均拒绝；派生索引损坏不改变权威资格。
- **不可变审计**：`events` 与 `card_revisions` 受不变量/触发器保护。
- **幂等可追溯**：所有写操作接受幂等键与 actor；未知结果先核对权威状态，不盲目重放。

## 威胁模型与明确非目标

本候选按**本地单用户、可信宿主**设计。宿主需通过目录 ACL/运行方式确保模型或普通消费者不能改写权威数据库、备份或可执行文件。明确不保证：同 OS 权限主体整体替换/回滚数据库或备份；UNC/网络共享、Windows junction/reparse point 等特殊路径及 TOCTOU；硬件/断电故障；分布式多机并发；真实模型或 Firecrawl 外部行为与内容质量。真实模型/真实内容/人工审核/外部采集/R3–R5 及完整 TX 矩阵仍为 `NOT_RUN`，不得据此宣称生产可用。

## 测试

```powershell
python -B -m unittest discover -s storyloom/tests -p "test_*.py"
```

当前独立仓库完整新架构测试集合（4 个模块：Source 切片、Core 仓库、CLI、迁移/备份）在 2026-12-22 拆仓后独立运行：**65 tests OK（13.782s）**。旧文件库 `test_nml.py` 不随本仓库迁移。验证结果以本仓库最终测试日志与提交记录为准；已冻结的产品/测试/安全历史证据见 `docs/`。

## 目录

```
storyloom/
├── README.md
├── LICENSE
├── PROVENANCE.md
├── .gitignore
├── docs/                    # 产品/架构/契约/验证/交付文档副本
└── storyloom/
    ├── __init__.py
    ├── sqlite_source.py
    ├── nml_cli.py
    ├── migration.py
    ├── backup.py
    └── tests/
```

## 已知限制

- 迁移仅支持限定旧布局子集；`needs_review`、歧义审批、缺失/非法 `version_order`、多修订历史、旧 P2 审批等按规则拒绝/报告，需人工处理；旧根只读，不隐式双写。
- 未包含旧文件库实现与历史报告原件；它们保留在原 `screenwriting-skills` 仓库/归档中作为追溯证据。
- 真实模型、真实小说内容、人工审核、生产数据、P2/Firecrawl 实机采集与 R3–R5 未纳入验证。

## 许可证

本项目采用 **MIT License**，完整条款见 [LICENSE](LICENSE)。Copyright (c) 2026 xue1long。
