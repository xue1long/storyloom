# Storyloom V1.2 R1–R2 缺口补完开发报告摘要 V1.0

- 日期：2026-12-22
- 初版候选 Commit：`72981f695dc9ad4aad4eec06ab5283250dfa6c9e`（§1–§2 记录当时状态）
- **最终候选 Commit：`dd5eb6ee119d8f89a1bc977d1f9183ddc34e0c3f`**（经多轮独立复验修复后的交付候选，详见 §3）
- 父提交：`7b0a27fca6c14ed4fb1549fd9ee3f2fcc27b588a`（包含前序已交付功能 `0e4eedb` 与 Storyloom 文档提交）
- 源仓库包名 `novel_material_library`；本独立仓库重命名为 `storyloom`（仅包名替换，未改变功能逻辑）。

> 说明：原开发报告在内部归档；本文件为公开脱敏摘要，去除宿主路径与内部标识。

## 1. 补齐的功能

| 模块 | 新增/修改 | 说明 |
|---|---|---|
| `sqlite_source.py` | schema v3：`source_contents`、`source_anchors`、`pipeline_runs`；`ingest_text`、`list_anchors`、`get_paragraphs`、`save_pipeline_run`、`get_pipeline_run`、`list_pipeline_runs` | 本地授权正文规范化、段落锚点 `p0001...`、`raw_retention=allowed/denied`（denied 不存原文仅存哈希/锚点元数据）、证据锚点真实存在校验、运行记录持久化/幂等/doctor 检查 |
| `pipeline.py` | 新增（约 1933 行） | provider-neutral/offline fixture 自动 Extract→Distill→Validate→待审编排；dry-run 无写入；零候选合法；永不调用 approve；失败保留已完成阶段；run 报告/阶段配置哈希/幂等复用 |
| `quality.py` | 新增（约 1229 行） | G01–G06 确定性门禁检查、Q01–Q06 审阅准备/清单与相似度提示；只给 PASS/NEEDS_REVIEW/REJECT 建议，不产生批准 |
| `nml_cli.py` | 新增命令 | `source ingest/anchors/paragraphs`、`pipeline run/show/list`，安全 JSON/退出码、只读不建库、路径与原文输出保护 |
| `tests/test_pipeline.py` + `tests/fixtures/pipeline_p0_samples.json` | 新增 | 5 份明确合成的 P0 样本（M02 人物、M04 情节、M05 冲突、M06 场景、M11 信息控制）；离线 pipeline 生成未批准草稿、测试用本地批准后可查询、零候选/失败保留/dry-run/幂等/预算/禁存等验证 |
| `tests/test_sqlite_source_slice.py`、`test_core_repository.py`、`test_nml_cli.py` | 扩展 | 新核心 ingest/anchors/retention/run 记录/CLI/安全错误测试，保留原有全部回归 |

## 2. 开发自测（初版阶段）

- 全量命令：`python -B -m unittest discover -s novel_material_library/tests -p "test_*.py"`
- 结果：**Ran 156 tests in 62.340s — OK**（退出码 0；含原 102 项回归 + 新增 54 项）
- 首轮整合运行 155 项中曾 1 项 CLI pipeline 集成测试因 fixture 形状不匹配失败；已修复为合法 `{"cards":[]}` 形状，并让 CLI 将非法 fixture 映射为安全 `invalid_input`（exit 2），复跑 156 项全通过。

## 3. 独立复验后的修复演进与最终状态

初版候选 `72981f6` 之后独立复验发现的问题均已在最终候选 `dd5eb6e` 前修复；目标、范围与验收条件未变更。修复链如下：

| 候选 | 父提交 | 修复内容 | 开发自测 |
|---|---|---|---|
| `ed3f98b` | `72981f6` | F-01 已入源版本正文/锚点摘要篡改时查询与批准未 fail-closed；F-02 锚点删除自动回退；F-03 路径检测嵌入/引号/POSIX 漏检 | 160 tests OK |
| `6603503` | `ed3f98b` | schema v4：不可变 `source_ingest_meta`（`ingested`/`metadata_only`）+ `anchors_manifest_sha256` + 保护触发器；`raw_retention=denied` 锚点摘要替换与双表删除降级均可检出；路径 token 边界检测补全（含 URL 合法 `http(s)` 与相对路径不误报） | 162 tests OK |
| `0b3dd5b` | `6603503` | `source_ingest_meta` 增 `no_delete`/`no_replace` 触发器，`_REQUIRED_TRIGGERS` 与 doctor 检查，防 DELETE/REPLACE 重插降级 | 162 tests OK |
| `ea6eb2b` | `0b3dd5b` | Repository 初始化（`initialize=True/False` 与新建库自检）及运行期 `_execute`/`_snapshot` 校验必需触发器，缺失/弱化抛 `SchemaMismatch` fail-closed | 163 tests OK |
| **`dd5eb6e`** | `ea6eb2b` | doctor 改为比较规范化后的完整触发器定义，捕获 `SchemaMismatch` 转 `schema_triggers` issue；合法名称/空白/大小写等价定义不误报；只读不修复 | **164 tests OK**（65.801s） |

最终独立复验（均针对 `dd5eb6ee119d8f89a1bc977d1f9183ddc34e0c3f`）：

- 测试部：PASS（工程/离线范围）；G6 doctor/触发器探针 949/949 PASS（14 种同名弱化定义 × 同连接/外部连接均报 `ok=false`、`schema_triggers` 且只读不修复）；F-01/F-02/F-03 与写门禁探针 181/181 PASS；全量 unittest 164/164 OK。详见 `docs/testing-recheck-dd5eb6e.md`。
- 安全部：PASS（静态/范围内）；doctor 弱化/缺失诊断、等价定义兼容、只读不修复、Repository 初始化/运行期门禁、marker/manifest/审批/查询不变量回归均通过；全量 164 tests OK。详见 `docs/security-recheck-dd5eb6e.md`。

## 4. 范围与边界

- 仅实现离线/合成工程链路；不联网、不安装依赖、不调用真实模型/provider、不访问生产数据；真实模型生成、真实文学内容/人工审核、Firecrawl/P2/R3–R5 仍为 `NOT_RUN`/`BLOCKED`。
- 自动流水线使用 `offline-fixture` provider；测试中的“批准”仅为测试用本地 actor 模拟，不是真实人工审核证据。
- 旧文件库 `nml.py` 保留在源仓库作历史参考；新 CLI 不调用旧权威；P2/Firecrawl 不在本阶段。
- 仍为 `NOT_RUN`/`NEEDS_REVIEW`：真实模型/Agent 外发、真实内容与人工审核、生产数据库/运行、外部采集（Firecrawl/P2）及 R3–R5；并发 DDL、逐语句硬崩溃/断电注入、Windows junction/mount/UNC/TOCTOU 实机等运行级场景。
- 源仓库未 push/merge/发布；本独立仓库同步仅在本地分支提交，不推送、不合并 `main`。
