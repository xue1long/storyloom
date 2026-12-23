# StoryLoom 自动化功能模块实施进展报告 V1.0

## 本轮范围

- 实施依据：[自动化功能模块实施方案](StoryLoom_自动化功能模块实施方案_V1.0.md)及归档的 NML-PLAN-001 / NML-STD-001。
- Git 候选：`codex/implement-automation-plan`，基于 `24423c6`；本轮改动未提交、未推送。
- 所有本地验收使用合成文本、fixture、模拟传输或临时 SQLite 库。未读取或修改被忽略的本机采集配置。
- 全量回归在临时副本运行，副本包含 `storyloom/`、`config/collection.example.json` 和 `.gitignore`，不包含 `config/collection.local.json`。

## 已完成的实现

### 入库权限与来源版本

- CLI 在打开本地输入文件前调用只读 `SourceRepository.preflight_source_ingest`，检查来源存在、来源处于活动状态及 actor 授权。实际 `ingest_text` 仍在写事务内复查授权，以处理预检后的撤权竞态。
- 只读预检支持经过来源/授权表结构和保护触发器校验的 v4/v5 数据库。v4/v5 预检本身不迁移、不写库；授权成功后，原写入路径执行已有版本升级并导入。一般只读打开 v4/v5 的原行为保持不变。
- 新来源版本会保留旧证据和修订记录；关联旧版本的活动卡返回 `source_version_stale`、不进入正式检索。版本导入和授权撤销结果返回稳定排序的 `affected_card_ids`，包含待审卡和已批准卡，不含归档或无关来源卡。

### 拆解、蒸馏、去重与审核

- Extract / Distill 的安全错误报告保留 `invalid_output`、`output_too_large` 等允许码，不保存 provider 原文、凭证、路径或堆栈。
- G04 对比 SQLite 中当前可用的已批准卡。内容及适用字段相同、证据来源不同的卡仍按精确重复拒绝；适用条件、限制、用途、标签、不确定性或原创示例不同的近似卡保留独立草稿，报告最多五条比对提示及目标卡 ID。不会自动合并或批准。
- 增加 AT-16 / AT-20 离线覆盖：模拟部分同步失败后检查已完成结果和水位不重复采集；模拟预算耗尽，检查已完成条目保留、后续条目停止、结果可推导未处理数量且同步锁释放。

### 自动采集调度与内容审核

- 新增 `scripts/collection_sync_once.ps1`，包装现有单轮 `collection sync`，支持 dry-run、唯一运行 ID/幂等键以及可选 JSONL 日志。新增手动 Task Scheduler 配置、停用、恢复和故障检查手册。
- 运行手册没有安装或启用系统任务。已在 Windows PowerShell 5.1 与 PowerShell 7.6 做语法检查，并以零网络调用的 dry-run 验证临时数据库/配置未改变；日志目录预检失败会在 CLI 启动前退出。
- 新增内容审核与创作验证模板，供后续人工案例记录。模板与工程门禁结果不构成文学质量验收。

## AT-01–AT-25 状态

| ID | 状态 | 本轮证据 / 未完成条件 |
|---|---|---|
| AT-01 | PASS | 合成授权文本经本地 CLI、来源版本、锚点、Extract / Distill 到待审草稿。 |
| AT-02 | PASS | unknown、denied、revoked 授权都在正文读取前阻断；覆盖有效 v5 预检后再升级写入，以及破坏触发器时不读取正文。 |
| AT-03 | BLOCKED | `raw_retention=denied` 的持久化脱敏验证通过；当前 pipeline 不支持从非留存正文生成 transient review artifact。无公开导出 API，相关两个测试显式标记 BLOCKED。 |
| AT-04 | PASS | 同版本重复导入和幂等 pipeline 重跑复用现有资产。 |
| AT-05 | PASS | 新版本保留原锚点/证据，同时将旧版本关联卡标为待复核并从正式检索排除。 |
| AT-06 | PASS | 合成长文本的远距离证据锚点与不确定性保留通过。 |
| AT-07 | PASS | 空输入被拒绝；零候选 fixture 正常结束且不生成卡。 |
| AT-08 | PASS | malformed JSON、缺少输出结构和超限响应保留安全阶段原因码；无真实模型调用。 |
| AT-09 | PASS | 虚构 Extract / Distill 锚点被确定性门禁拒绝。 |
| AT-10 | BLOCKED | 需要授权的真实文本或人工内容审核案例；合成工程测试不能证明“解释冒充事实”已被人工识别。 |
| AT-11 | BLOCKED | 需要授权的真实作品盲审；未用合成样本宣称已证明原创性或非照搬。 |
| AT-12 | PASS | 近似机制保留独立待审卡并提示目标 ID；六种适用字段变化均覆盖；跨来源内容完全相同的卡被 G04 拒绝。 |
| AT-13 | BLOCKED | 当前 pipeline 仍绑定单一 SourceVersion；尚无保留多来源身份的正式合并/补证事务路径。 |
| AT-14 | PASS | provider 声称批准的输出被拒绝；干净输出仅产生草稿，审批仍需显式本地调用。 |
| AT-15 | PASS | 已批准卡查询返回范围和证据；关键词、类型、标签、来源过滤及待审卡隔离通过。 |
| AT-16 | PASS | 合成部分失败与恢复测试证明成功条目/水位保留，恢复时不重新获取近期完成条目。未模拟操作系统强制杀进程。 |
| AT-17 | PASS | 派生索引重建恢复检索，权威卡和审批记录不变。 |
| AT-18 | PASS | fixture 数据库与独立权威库隔离。 |
| AT-19 | PASS | 文档中的恶意指令作为数据处理，不改变 actor 权限或审批状态。 |
| AT-20 | PASS | 离线锁冲突和预算耗尽测试通过；包装器 dry-run 通过。目标主机上的 Task Scheduler 安装、触发、时区和停止恢复行为仍 `NOT_RUN`。 |
| AT-21 | PASS | 来源撤权冻结相关卡；撤权回执列出受影响卡，归档卡从正式查询消失，无关来源卡保持可检索。 |
| AT-22 | BLOCKED | 需要真实独立原创任务和用户反馈；本轮没有已审核素材集或创作反馈授权。 |
| AT-23 | BLOCKED | 缺少获准来源、访问频率/处理/留存授权及真实小批次采集证据。未联网采集。 |
| AT-24 | BLOCKED | 传输权限矩阵、凭证/响应正文/私有路径脱敏测试通过；公开导出 API 不存在，因此整体边界无法完整运行验证。 |
| AT-25 | PASS | 丢失写确认与事务回滚场景先核对权威状态，再决定复用或重试。 |

本轮没有剩余的复现失败项（`FAIL: 0`）。两个 unittest skip 对应 AT-03 的 transient artifact 和公开导出边界，已按上表保留 `BLOCKED`，没有算作 PASS。真实模型、真实网络采集、宿主 MCP 消费和操作系统计划任务均为 `NOT_RUN`；这些项目也没有用离线结果替代。

## Git 变更清单

### 文档与运行手册

- `README.md`
- `docs/StoryLoom_自动化功能模块实施方案_V1.0.md`
- `docs/StoryLoom_自动化功能模块实施进展报告_V1.0.md`
- `docs/plans/NML-PLAN-001_小说素材库建设与自动化实施方案_V1.0.md`
- `docs/standards/研究资产清单.md`
- `docs/operations/collection-scheduling.md`
- `docs/operations/content-review-and-creative-validation-template.md`
- `scripts/collection_sync_once.ps1`

### 运行时

- `storyloom/nml_cli.py`
- `storyloom/pipeline.py`
- `storyloom/quality.py`
- `storyloom/sqlite_source.py`

### 测试

- `storyloom/tests/test_acceptance_ingest_pipeline.py`
- `storyloom/tests/test_acceptance_review_search.py`
- `storyloom/tests/test_collection_incremental.py`
- `storyloom/tests/test_nml_cli.py`
- `storyloom/tests/test_pipeline.py`
- `storyloom/tests/test_sqlite_source_slice.py`

## 验证记录

### 合并后的验收与 CLI 集成组

```powershell
python -m unittest -v storyloom.tests.test_acceptance_ingest_pipeline storyloom.tests.test_acceptance_review_search storyloom.tests.test_nml_cli.SourceIngestCliTests storyloom.tests.test_nml_cli.SourceTextIntegrationTests storyloom.tests.test_sqlite_source_slice.SourceSliceTests.test_readonly_legacy_preflight_then_v5_write_upgrade storyloom.tests.test_sqlite_source_slice.SourceSliceTests.test_legacy_source_preflight_rejects_weakened_trigger
```

结果：`Ran 39 tests in 6.163s — OK (skipped=2)`，退出码 `0`。

### AT-16 / AT-20 局部验证

```powershell
python -m unittest -v storyloom.tests.test_collection_incremental.CollectionIncrementalTests.test_sync_partial_failure_records_each_result storyloom.tests.test_collection_incremental.CollectionIncrementalTests.test_sync_budget_exhaustion_preserves_completed_and_reports_unstarted
```

结果：`Ran 2 tests in 0.260s — OK`，退出码 `0`。

### StoryLoom 全量离线回归

在不包含本机 `config/collection.local.json` 的临时副本执行：

```powershell
python -B -m unittest discover -s storyloom/tests -p 'test_*.py'
```

结果：`Ran 337 tests in 47.170s — OK (skipped=2)`，退出码 `0`。第一次临时副本未复制仓库根 `.gitignore`，因此一个配置测试报 `FileNotFoundError`；补齐该文件后重跑通过。临时测试未访问真实网络。v4 预检另有独立测试，确认默认只读打开仍拒绝 v4、显式授权预检成功且不升级 schema。

### 差异检查

`git diff HEAD --check` 未发现空白错误；Git 仅提示仓库配置的 LF→CRLF 转换警告。工作区仍未提交、未推送。

## 下一阶段

1. 若需要 AT-03 transient review artifact，先明确非留存正文的短期处理/清理边界与可验证生命周期，再扩展现有 pipeline；不要把正文写入普通日志或长期表。
2. 若需要 AT-13，设计保留每条来源、版本与证据身份的正式审核补证事务，并在不增加素材模型或审批流的前提下做事务测试。
3. 获取真实作品文本与处理授权、指定独立人工审核者后，分别运行 AT-10、AT-11、AT-22；记录范围和审核结果。
4. 获得来源与采集授权后，先用目标主机同一账户进行小批次验证，再由用户批准安装或启用计划任务；真实采集前保持 dry-run/禁用状态。
