# Storyloom V1.2 R1–R2 新架构最终交付报告摘要 V1.1

- 日期：2026-12-22
- 项目：叙事织库 / Storyloom（独立仓库）
- 功能验证候选 Commit：`dd5eb6ee119d8f89a1bc977d1f9183ddc34e0c3f`（父提交 `ea6eb2b7900cde5848fa5b0405db265541731817`）

**交付部核对结论：可交付（仅限本地离线工程范围）/ 建议主人验收。** 该结论不等于主人验收通过、不关闭任务，也不接受或豁免残留风险。候选身份、独立测试复验与独立安全复验支持该范围内交付；产品基线 TX-01–TX-15 等未运行条目仍为 `NOT_RUN`，本报告不将其提升为完整通过，也不宣称生产可用。

> 说明：交付部原报告在内部归档；本文件为公开脱敏摘要，保留原报告结论与范围边界，去除宿主路径与内部标识。

## 版本变更记录（V1.0 → V1.1）

- 候选由 `0e4eedbd2e60562abc94c4d9217e0974a0905800` 更新为 `dd5eb6ee119d8f89a1bc977d1f9183ddc34e0c3f`。
- 新增 V1.2 R1–R2 补完功能与多轮独立复验修复；受影响产物为候选代码、对应测试/安全复验及本交付报告。
- 旧 V1.0 报告（`docs/delivery-report-v1.0.md`）仍对 `0e4eedb` 有效，保留为历史版本，不覆盖历史失败记录；其中 TX-01–TX-15 `NOT_RUN` 结论不因本次补完自动变为通过。

## 1. 候选身份与范围

- 提交脉络：`0e4eedb`（前序已交付）→ `7b0a27f`（Storyloom README/文档提交）→ `72981f6`（R1–R2 缺口补完初版）→ `ed3f98b` → `6603503` → `0b3dd5b` → `ea6eb2b` → `dd5eb6e`。
- 范围基线：SQLite 单一事务权威；P2/Firecrawl 外部采集移出本阶段；威胁模型冻结为本地单用户可信宿主 / 本地离线工程范围。
- 交付部只读实查确认候选 HEAD、分支与父提交匹配、工作区 clean；未对远端 push/merge/发布状态作独立验证（交接称未 push/merge/发布），此处只核对本地候选。
- 本摘要所列具体功能行为以候选实现和独立报告为依据；交付部核对未重跑测试或重新审计代码行为。

## 2. 交付内容清单

| 模块 | 职责 |
|---|---|
| `sqlite_source.py` | SQLite 权威存储、schema v4、事务及来源/版本/候选/证据/卡片/审批/检索/迁移入口/doctor；含 `ingest_text`、`list_anchors`、`get_paragraphs`、`save_pipeline_run`、`get_pipeline_run`、`list_pipeline_runs`；`source_contents`、`source_anchors`、`source_ingest_meta`（不可变 marker、manifest 与 `no_update`/`no_delete`/`no_replace` 触发器）、`pipeline_runs`；必需触发器初始化及运行期校验、doctor 规范化定义诊断。 |
| `pipeline.py` | provider-neutral / offline fixture 自动 Extract→Distill→Validate→待审（草稿）编排；dry-run 零写入、零候选合法、永不 approve、失败保留已完成阶段、幂等及 run 报告。 |
| `quality.py` | G01–G06 门禁、Q01–Q06 审阅准备/建议、指纹及近似提示；只给建议，不产生批准。 |
| `nml_cli.py` | `source ingest/anchors/paragraphs`、`pipeline run/show/list`；安全 JSON/退出码；只读命令不建库，路径与原文脱敏。 |
| `migration.py`、`backup.py` | 单事务迁移、SQLite 在线备份/校验/恢复（沿用前序）。 |
| 测试与 fixture | 5 个测试模块（`test_sqlite_source_slice.py`、`test_core_repository.py`、`test_nml_cli.py`、`test_migration_backup.py`、`test_pipeline.py`）；合成 fixture `tests/fixtures/pipeline_p0_samples.json`，含 5 份明确合成 P0 样本：M02 人物、M04 情节、M05 冲突、M06 场景、M11 信息控制。 |

- 源仓库包名为 `novel_material_library`，本独立仓库统一重命名为 `storyloom`（仅包名替换，未改变功能逻辑）。
- 旧文件库 `nml.py` 保留在源仓库作历史参考，不作为新 CLI 权威，不随本独立仓库迁移。

## 3. 验收映射与证据边界

- 产品范围基线：`docs/product-baseline-v1.1.md`（新架构基线 V1.1）。按该基线，原始 TX-01–TX-15 等仍为 `NOT_RUN` 的条目继续保持 `NOT_RUN`，不提升为通过。真实模型、真实内容、人工审核、生产运行、外部采集（Firecrawl/P2）及 R3–R5 均未批准、未验证。
- 测试部最终复验（候选 `dd5eb6e`）：结论 PASS（工程/离线范围）。G6 doctor/触发器探针 949/949 PASS（14 种同名弱化定义 × 同连接/外部连接通道均报 `ok=false`、`schema_triggers`，且只读不修复）；F-01/F-02/F-03 与写门禁探针 181/181 PASS；全量 unittest 164/164 OK，退出码 0。详见 `docs/testing-recheck-dd5eb6e.md`。
- 安全部最终复验（候选 `dd5eb6e`）：结论 PASS（静态/范围内）。doctor 缺失/弱化 trigger 诊断、等价合法定义不误报、只读不修复、Repository 初始化/运行期门禁、marker/manifest/审批/查询不变量回归通过；全量 164 tests OK。残留 `NOT_RUN`：真实内容/模型/生产/外部系统；`NEEDS_REVIEW`：并发 DDL/硬崩溃/Windows junction 等。详见 `docs/security-recheck-dd5eb6e.md`。
- 开发自测：源仓库 `python -B -m unittest discover -s novel_material_library/tests -p "test_*.py"` → 164 tests OK（65.801s，含源仓库 legacy `test_nml.py`）。
- 历史失败/中间复验报告均保留，不覆盖或删除：测试部 `72981f6` FAIL、`ed3f98b` FAIL、`6603503` PASS、`0b3dd5b` PASS、`ea6eb2b` FAIL；安全部 `72981f6` 更正版 PASS、`ed3f98b`/`6603503`/`0b3dd5b` 阶段 FAIL、`ea6eb2b` PASS。最终候选判断以 `dd5eb6e` 的测试部与安全部报告为准，历史结论仍各自绑定其候选。修复演进详见 `docs/development-report-v1.2-r1r2.md`。

## 4. 使用、运维与回滚

- CLI 入口为 `storyloom/nml_cli.py`（源仓库为 `nml_cli.py`）。`source ingest` 用于导入；`source anchors`、`source paragraphs` 用于读取锚点及段落；`pipeline run/show/list` 用于离线编排与运行记录查看。受支持的只读命令不会建库，输出含路径/原文脱敏。pipeline 仅使用离线 fixture，不联网、不调用真实模型；自动流程最多生成待审草稿，永不 approve。
- 迁移通过 `migration.py` 的单事务入口执行；应先使用 dry-run 检视迁移计划，再在目标库备份后执行。`backup.py` 提供 SQLite 在线备份、校验与恢复能力。迁移失败应依事务回滚语义保留原库状态，并根据错误定位后重试；执行恢复前保留当前库副本并核验备份。
- 回滚边界为本地数据库和候选文件层面的操作；本报告不宣称真实生产升级、外部系统回滚或内容恢复已验证。具体命令参数以 `python -m storyloom.nml_cli --help` 和项目文档为准。

## 5. 残留风险、未批准范围与下一步

- `NOT_RUN`：产品基线中原始 TX-01–TX-15 等未运行条目、真实内容/模型/人工审核/生产/外部系统，以及 Firecrawl/P2、R3–R5。
- `NEEDS_REVIEW`：安全报告列出的并发 DDL、硬崩溃、Windows junction 等。
- 未独立验证远端 push/merge/发布状态；本地候选身份及干净工作区不构成远端状态证据。
- 不得据此宣称生产可用、真实模型或外部采集可用、TX 全量通过；本结论不等同于主人验收或风险接受。
- 其他 `NOT_RUN`/`NEEDS_REVIEW` 项须由相应责任方按授权另行安排验证。

## 6. 交付核对结论

**可交付（仅限本地离线工程范围）/ 建议主人验收。** 该结论不等于主人验收通过，不关闭任务，也不接受或豁免残留风险。
