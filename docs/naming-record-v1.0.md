# 叙事织库 Storyloom 命名与文档更新记录 V1.0

- 日期：2026-12-21
- 决定人：主人
- 决定内容：项目名称采用 **叙事织库 / Storyloom**（英文项目/仓库名可用 `storyloom`），统一更新项目名称与活跃文档。

## 1. 名称与兼容标识

| 项目 | 内容 |
|---|---|
| 中文名 | 叙事织库 |
| 英文名 | Storyloom |
| 旧代号/技术兼容标识（保留） | `NML` 文档编号前缀（如 NML-PLAN-001、NML-STD-001、NML-REUSE-001 V1.2、NML-V1.2-R1R2 报告编号）；Python 包目录 `novel_material_library`；CLI 模块 `nml_cli.py`；分支名 `xue1long/nml-r1r2-sqlite-v1`；工作目录 `E:\002-素材收集\NML-V1.2-R1R2\` |
| 兼容原因 | 保留既有规范编号、证据报告路径、SHA-256 哈希链与已验证候选身份的可追溯性；避免因改名破坏历史引用 |

## 2. 本次文档更新

| 文件/位置 | 更新内容 | 状态 |
|---|---|---|
| `novel_material_library/README.md`（仓库分支内） | 全新架构 README：标题改为“叙事织库 Storyloom”，补全模块结构、CLI 快速开始、事务不变量、威胁模型、测试与已知限制 | 已更新并提交 `7b0a27fca6c14ed4fb1549fd9ee3f2fcc27b588a` |
| `E:\002-素材收集\NML-V1.2-R1R2\00-README_叙事织库Storyloom.md` | 项目说明与交付索引，说明新名称及兼容标识 | 已创建 |
| 本文件 | 命名与文档更新记录 | 已创建 |
| 测试/安全/产品/架构历史报告 | **不修改**；保留原始 SHA-256 与 NML 历史编号以维持证据链 | 保留原样 |
| 功能代码/验证候选 | 功能代码未改动；功能验证候选仍为 `0e4eedbd2e60562abc94c4d9217e0974a0905800` | 未改动 |

## 3. 版本与验证绑定

- 功能验证候选：`0e4eedbd2e60562abc94c4d9217e0974a0905800`（独立测试定向复验 + 安全复验通过；详见 `04-testing\..._候选0e4eedb_V1.0.md` 与 `05-security\..._候选0e4eedb_V1.0.md`）。
- 文档提交：`7b0a27fca6c14ed4fb1549fd9ee3f2fcc27b588a`（`docs(storyloom): rename project documentation to 叙事织库 Storyloom`，仅改 `novel_material_library/README.md`）。
- 文档提交后重新运行 `python -B -m unittest discover -s novel_material_library/tests -p "test_*.py"`：102 tests OK（本地开发回归；不替代独立复验）。
- 未执行 push/merge/发布；未修改原 Stonefish 工作区；旧分支 `nml-r1r2-impl` 保留。

## 4. 后续约定

- 新产生的项目文档、页面与对外说明统一使用“叙事织库 / Storyloom”。
- 既有标准/报告/需求编号 `NML-*` 不改写；新增编号如需沿用历史体系可标注“叙事织库（Storyloom，原 NML）”。
- 若后续需要物理重命名 Python 包 `novel_material_library` 为 `storyloom`、迁移数据目录或仓库名，应另立变更方案与版本绑定/回归验证，避免无计划破坏已有证据链。
