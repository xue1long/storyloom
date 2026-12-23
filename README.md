# 叙事织库 Storyloom

叙事织库（Storyloom）是面向原创小说、短故事及影视剧本开发的本地故事素材库：把有来源、可追溯的素材拆解、蒸馏为可检索、可组合、可迁移的故事机制与知识卡片，并以单一 SQLite 事务权威库保证审批、版本、证据与查询的一致性。

- 项目名称：**叙事织库 / Storyloom**
- 仓库/包名：`storyloom`（Python 包 `storyloom`；本仓库是独立项目）
- 来源：由 `screenwriting-skills` 仓库的新架构模块拆分为独立仓库；来源功能提交 `dd5eb6ee119d8f89a1bc977d1f9183ddc34e0c3f`（上一基线 `0e4eedbd2e60562abc94c4d9217e0974a0905800` 保留为历史）、文档提交 `7b0a27fca6c14ed4fb1549fd9ee3f2fcc27b588a`。源仓库包名 `novel_material_library` 在本仓库统一替换为 `storyloom`（仅包名替换，不改变功能逻辑）。
- 历史兼容：`NML-*` 文档编号、旧文件库 `nml.py`、历史报告保留在原项目/归档中，不在本仓库的运行时权威路径内；本仓库只包含新架构实现、测试与文档副本。

## 范围与状态

- 当前实现为本地离线工程候选（SQLite 单一事务权威，schema v6），不依赖第三方包，仅使用 Python 标准库与 `sqlite3`。
- V1.2 R1–R2 已补完：
  - **本地正文 ingest**：授权来源正文规范化、段落锚点 `p0001...`、`raw_retention=allowed|denied`（`denied` 不保存原文，仅保存摘要、锚点元数据与权利标记）。
  - **provider-neutral 离线 pipeline**：`Extract → Distill → Validate → 待审`，仅使用离线 fixture provider，不联网、不调用真实模型；dry-run 零写入、零候选合法、永不 approve、失败保留已完成阶段、幂等与 run 记录持久化。
  - **quality**：G01–G06 确定性门禁与 Q01–Q06 审阅准备，只给 PASS/NEEDS_REVIEW/REJECT 审阅建议，不产生批准。
  - **合成 P0 样本**：5 份明确合成样本 M02 人物、M04 情节、M05 冲突、M06 场景、M11 信息控制，见 `storyloom/tests/fixtures/pipeline_p0_samples.json`。
  - **schema v4 与触发器校验**：`source_ingest_meta` 不可变 marker + `anchors_manifest_sha256` + `no_update`/`no_delete`/`no_replace` 触发器；Repository 初始化与运行期校验必需触发器（缺失/弱化 fail-closed）；`doctor` 以规范化定义诊断触发器且只读不修复。
- **P1–P2 全离线采集适配器已恢复（本仓库本地新增，非源候选导入）**：
  - `storyloom/collection/` 移植旧 `nml.py` 的 Firecrawl FX1（local-only `/v2/scrape`）、Tavily discover/extract、`direct_origin_fetch`、`manual_import` 适配层；不恢复旧文件库权威，采集结果统一经 `SourceRepository.ingest_text` 进入 SQLite 权威库。
  - schema v6 包含 `collection_proposals`、`collection_approvals`、`collection_runs`、`provider_usage`、`collection_watermarks` 与 `collection_sync_locks`；支持 v4/v5 库单事务升级到 v6（失败回滚、数据保留）。
  - 默认配置 `config/collection.example.json` 全部禁用；只有显式 `collection` 命令并配置本地 `config/collection.local.json`（gitignore）后才可能发起网络请求；测试全部注入 transport、不访问真实网络。真实联网采集（P3）仍 `NOT_RUN`，需另行授权。
  - R3 传输层加固覆盖超时、响应校验与重定向安全；direct_origin 会校验 DNS 返回的全部地址、将 HTTPS 连接 pin 到选定 IP，并按原主机名执行 TLS SNI/证书验证。默认仍禁用；真实网络、证书链与 DNS 实机行为未验证。
- **R4 增量同步离线实现**：schema v6 增加 `collection_watermarks` 与 `collection_sync_locks`，支持 v4/v5→v6 升级、水位、同步服务与 `collection sync` CLI；没有真实发现或调度运行。
- **R5 离线接口**：新增 formal query、MCP server 与 model provider 适配器；没有真实模型/内容/审核/消费，也未接入宿主 MCP。
- 阶段1范围和证据见 `docs/r3-r5-phase1-offline.md`；P3、R4 真实启用、R5 真实消费仍待单独授权。
- 自动化功能模块方案及本轮实现状态分别见[实施方案](docs/StoryLoom_自动化功能模块实施方案_V1.0.md)和[实施进展报告](docs/StoryLoom_自动化功能模块实施进展报告_V1.0.md)。进展报告记录了 AT-01–AT-25 状态、离线测试证据和真实环境未运行项。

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
| `storyloom/sqlite_source.py` | SQLite schema v6、单事务 Repository/UseCase：来源/授权/版本、Candidate、MaterialCard/Revision、审批绑定与撤销、权威查询、派生索引、事件与 doctor；正文 ingest/锚点/段落、pipeline run 持久化、`source_ingest_meta` marker 与触发器初始化/运行期校验；采集提案/审批/运行/额度记录、水位/同步锁与 v4/v5→v6 升级 |
| `storyloom/nml_cli.py` | 统一安全 CLI：JSON 输出、错误分类与退出码、只读命令不建库、成功响应去除宿主绝对路径；含 `source ingest/anchors/paragraphs`、`pipeline run/show/list`、`collection discover/proposals/proposal/approval/approve-source/collect/runs/run` |
| `storyloom/pipeline.py` | provider-neutral 离线 `Extract → Distill → Validate → 待审` 编排：离线 fixture provider、dry-run 零写入、零候选合法、永不 approve、失败保留已完成阶段、幂等与 run 报告 |
| `storyloom/quality.py` | 确定性 G01–G06 门禁与 Q01–Q06 审阅准备/建议、指纹与近似提示；只给建议，不产生批准 |
| `storyloom/collection/` | 离线采集适配层：`config.py`（统一配置、默认禁用）、`firecrawl.py`（FX1 校验/解析/重试/transport）、`direct_origin.py`（URL/私网拦截、无重定向抓取、HTML 转文本）、`tavily.py`（discover/extract）、`service.py`（提案/审批/采集编排、额度、失败重审批、安全运行报告） |
| `storyloom/formal_query.py` / `storyloom/mcp_server.py` | R5 formal query 接口与可独立启动的 MCP server；离线工具列表/初始化接口 |
| `storyloom/model_provider.py` | R5 provider-neutral 模型适配接口；本阶段不调用真实模型 |
| `storyloom/migration.py` | 显式只读旧数据迁移：预检/拒绝/歧义报告、dry-run、单事务导入与迁移前备份 |
| `storyloom/backup.py` | SQLite 一致性备份、校验与显式恢复辅助 |
| `storyloom/source_cli.py` | Source 切片小型 CLI（步骤2 兼容入口） |
| `storyloom/tests/` | 当前 13 个测试模块，含 collection 真实传输/增量同步、formal query、MCP 与 model provider；测试模块包括：`test_sqlite_source_slice.py`、`test_core_repository.py`、`test_nml_cli.py`、`test_migration_backup.py`、`test_pipeline.py`、`test_collection_adapters.py`、`test_collection_repository.py`、`test_collection_service.py`；合成 fixture `storyloom/tests/fixtures/pipeline_p0_samples.json`（5 份 P0 样本） |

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

# 采集提案/审批/采集（P1–P2 离线适配层；默认配置全部禁用，真实联网需本地启用配置并另行授权）
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 collection discover --query "示例研究主题" --dry-run
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 collection proposals
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 collection approve-source PROP-<id> --path direct_origin_fetch --access allowed --processing allowed --raw-retention denied --rights-basis "documented permission" --reviewer "<name>" --key k-approve
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 collection collect PROP-<id> --dry-run
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 collection approval PROP-<id>
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 collection runs --proposal-id PROP-<id>

# 显式迁移（默认 dry-run；--apply 前先备份）
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 migrate .\legacy-root --dry-run
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 migrate .\legacy-root --apply --backup .\backup.sqlite3

# 备份与校验
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 backup --output .\backup.sqlite3
python -m storyloom.nml_cli --db .\data\storyloom.sqlite3 backup-verify .\backup.sqlite3
```

完整命令参数与错误码见 `python -m storyloom.nml_cli --help`（子命令可用 `source --help`、`pipeline --help`、`collection --help` 查看）。`collection` 的配置示例为 `config/collection.example.json`（默认 `enabled=false`）；本地配置 `config/collection.local.json` 已 gitignore；Tavily 密钥只从环境变量 `TAVILY_API_KEY` 读取。真实联网采集属于 P3 未授权范围，先仅做离线/合成验证。输入 JSON 仅来自显式文件参数或 stdin（上限 2,000,000 字节）；错误输出为单行安全 JSON，不包含 traceback、SQL、原始内容或宿主绝对路径。`pipeline run` 的 `--dry-run` 只读、在缺库时也不建库且不需要 `--key`；非 dry-run 需要 `--key`，返回内容仅为待审草稿与安全 run 报告。

## 数据与事务不变量

- **单一权威**：SQLite 数据库是唯一领域权威；`search_index` 等派生表可重建且不决定资格。
- **单事务写入**：领域写命令在一个 `BEGIN IMMEDIATE` 事务内完成幂等校验、领域写入、事件、去重与 generation 更新；异常回滚。迁移批次在同一 Repository 事务中导入并写入 `migration_runs`。
- **审批与证据**：审批绑定精确 card revision 与内容摘要；每卡最多一个当前有效 approved；修订/归档使旧批准失效；Candidate/Evidence/SourceVersion 摘要与证据行在查询、批准与 doctor 中复验。
- **正文 ingest 与锚点**：文本规范化（`\r\n`/`\r` → `\n`、逐行去尾空白、去首尾空行）后按空行切分段落并锚定 `p0001...`；`raw_retention=denied` 不存原文，仅存哈希与锚点元数据，`get_paragraphs` 按 fail-closed 拒绝。`source_ingest_meta`（`ingested`/`metadata_only` marker）与 `anchors_manifest_sha256` 不可变，并受 `no_update`/`no_delete`/`no_replace` 触发器保护；摘要/锚点篡改或删除均 fail-closed。
- **触发器门禁**：Repository 初始化与运行期读写快照校验 7 个必需触发器（`events`、`card_revisions`、`source_ingest_meta` 的不可变触发器），缺失/弱化抛 `SchemaMismatch`；`doctor` 以规范化定义只读诊断并报告 `schema_triggers`，不自动修复。
- **pipeline 与 quality 边界**：pipeline 仅使用离线 fixture provider，不联网、不调用真实模型，永不 approve；gate/review 结果（PASS/NEEDS_REVIEW/REJECT）只是审阅建议，不构成批准。
- **采集审批与失败处理**：`collection_proposals` 仅保存发现元数据（不抓正文）；`approve-source` 必须显式给出 path、access/processing/raw_retention、rights_basis 与 reviewer，并绑定 proposal/URL；`collect` 只按批准路径执行，失败后审批转 `reapproval_required` 并记录安全失败分类，不自动切换路径；`collection_runs` 报告经安全校验并绑定摘要；`provider_usage` 记录月度额度。所有成功采集正文统一经 `ingest_text` 进入 SQLite 权威库，`raw_retention=denied` 不保存原文。
- **失败关闭**：来源撤权/失效、版本或证据摘要不符、证据缺失、schema 缺失/不匹配、缺库只读查询均拒绝；派生索引损坏不改变权威资格。
- **不可变审计**：`events` 与 `card_revisions` 受不变量/触发器保护。
- **幂等可追溯**：所有写操作接受幂等键与 actor；pipeline 以确定性 ID/幂等键复用已有资产；未知结果先核对权威状态，不盲目重放。

## 威胁模型与明确非目标

本候选按**本地单用户、可信宿主**设计。宿主需通过目录 ACL/运行方式确保模型或普通消费者不能改写权威数据库、备份或可执行文件。明确不保证：同 OS 权限主体整体替换/回滚数据库或备份；UNC/网络共享、Windows junction/reparse point 等特殊路径及 TOCTOU；硬件/断电故障；分布式多机并发；真实模型或 Firecrawl 外部行为与内容质量。

采集适配层（P1–P2）仅提供离线可测试的适配器与本地配置门禁：Firecrawl 仅允许 loopback local-only 端点、拒绝 Cloud/非 local 响应与重定向/截断/导航内容；direct_origin 仅允许显式 allowlist HTTPS 域名；Tavily 默认禁用、仅显式启用并读取 `TAVILY_API_KEY`。direct_origin 的 DNS 全地址校验与选定 IP pinning、原主机名 TLS SNI/证书验证由离线 mock 覆盖；真实 DNS/网络/证书链未验证。Firecrawl Local 的 DNS guard、真实联网 P3、AGPL-3.0 与来源许可条款仍为 `NOT_RUN`/OPEN；真实模型/真实内容/人工审核/生产数据及完整 TX 矩阵仍为 `NOT_RUN`，不得据此宣称生产可用。

## 测试

```powershell
python -B -m unittest discover -s storyloom/tests -p "test_*.py"
```

阶段1集成全量实测（2026-12-22）：**Ran 288 tests in 42.184s — OK**（退出码 0）。覆盖基础仓库、采集传输与增量同步、formal query、MCP、model provider 等测试；细节见 `docs/r3-r5-phase1-offline.md`。此前 P1–P2 离线恢复记录为 220 tests OK。

研究 Skill 整合检查（2026-12-23）：当前工作区原地回归 **Ran 303 tests，2 failures**，原因是被 Git 忽略的本机 `config/collection.local.json` 启用了 Tavily，而两项 dry-run 测试假设默认 provider disabled；未查看或修改该本地文件。相同代码在不含该忽略文件的临时副本中 **Ran 303 tests in 38.836s — OK**。本轮没有真实网络调用。详见[整合报告](docs/StoryLoom%20专项研究能力整合报告%20V1.0.md)。

本轮实施候选在不含本机采集配置的临时副本中全量回归 **337 tests，2 skipped — OK**；两个 skip 对应 AT-03 中尚无 transient review artifact 和公开导出 API 的阻塞项。逐项 AT 状态见[实施进展报告](docs/StoryLoom_自动化功能模块实施进展报告_V1.0.md)。

## 研究 Skills 与素材卡规范

- [storyloom-research-router](skills/storyloom-research-router/SKILL.md) 是总路由入口：根据你的任务选一个主要研究 Skill，只有存在独立子问题或证据缺口时再增加专项；库查询和来源/卡片生命周期操作则转到现有 StoryLoom 接口。它不会默认调用全部七个。
- 七个独立入口位于 [`skills/`](skills/README.md)。七份研究 Skill 原件均保存在各自目录的 `references/original-source.md`。新增收到的小说综合拆解 Skill 自述为 V0.1.0 新增候选，不是找回的历史原件；该说明已原样保留。
- 在支持 Skill 的宿主中，按 `storyloom-research-router` 名称调用总路由；宿主若不支持嵌套 Skill 调用，路由会退回到读取本仓库相应的 `SKILL.md`。直接使用仓库时，也可打开 [`skills/README.md`](skills/README.md) 选入口。项目文件不保证某个宿主支持具体触发命令或已经成功加载 Skill；本仓库没有接入宿主 Skill/MCP。
- 十六研究视角是 M01–M16 的发现/分析角度，六份专项规范分别帮助深入研究创意与故事内核、情节、人物、世界观、场景表达和领域事实。它们共同使用现有十种正式素材类型和统一 Candidate / MaterialCard，不建立专项数据库或审批流。M16 负责综合归纳与去重，不是新类型。
- 独立研究可交付证据索引和专项研究稿；全面拆解由 novel-distillation 组合多个视角并按需路由专项；正式入库只提交经筛选的 Candidate 和 MaterialCard 草稿，需经过现有验证和人工审批后才进入正式查询。
- StoryLoom 负责创作知识的生产、管理、SQLite 存储与检索；研究 Skill 负责作品研究、专项分析和机制蒸馏；`screenwriting-skills` 在职责上消费已审核知识并辅助原创剧本开发。两仓当前没有被本次接入为自动联动系统。
- 规范正文唯一权威位置为 [`docs/standards/`](docs/standards/NML-STD-001-APP-001_十六研究视角素材卡填写规范_V1.1.md)：用户列出的 APP-001 和六份专项规范之外，另归档了 novel-distillation 明确引用的 NML-STD-001 V1.0 上位标准。原始路径、编号/版本和 SHA-256 见[资产清单](docs/standards/研究资产清单.md)，字段和冲突审查见[兼容性矩阵](docs/StoryLoom%20研究%20Skill%20与素材卡规范兼容性矩阵.md)，整合状态见[专项研究能力整合报告](docs/StoryLoom%20专项研究能力整合报告%20V1.0.md)。

本次 M02 人物专项预检使用仓库内 `P0-M02-CHARACTER` 合成样本，经现有离线 Extract → Distill → Validate 产生待审草稿；这只验证既有 fixture 接口和门禁，不代表真实模型、真实作品研究、人工审批或生产接入。详见整合报告。

## 自动化功能模块实施方案

- [StoryLoom 自动化功能模块实施方案 V1.0](docs/StoryLoom_%E8%87%AA%E5%8A%A8%E5%8C%96%E5%8A%9F%E8%83%BD%E6%A8%A1%E5%9D%97%E5%AE%9E%E6%96%BD%E6%96%B9%E6%A1%88_V1.0.md) 以 NML-PLAN-001 的 P0–P4 阶段和 AT-01–AT-25 为追踪基线，注明当前复用能力、待补缺口和每阶段退出条件。AT 状态须以绑定当前候选的实测证据为准；原始方案归档及 SHA-256 见[研究资产清单](docs/standards/%E7%A0%94%E7%A9%B6%E8%B5%84%E4%BA%A7%E6%B8%85%E5%8D%95.md)。

## 目录

```
storyloom/                      # 本独立仓库根目录
├── README.md
├── LICENSE
├── PROVENANCE.md
├── .gitignore
├── config/
│   └── collection.example.json   # 默认禁用；本地 collection.local.json 已 gitignore
├── docs/
│   ├── standards/                 # 七份目标规范及一份补充上位标准；每份只有一个权威位置
│   ├── StoryLoom 研究 Skill 与素材卡规范兼容性矩阵.md
│   ├── StoryLoom 专项研究能力整合报告 V1.0.md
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
│   ├── development-report-v1.2-r1r2.md
│   ├── collection-offline-p1-p2.md
│   └── r3-r5-phase1-offline.md
├── skills/                       # 一个总路由、七个研究入口与七份原始 Skill 副本
│   ├── README.md
│   ├── storyloom-research-router/
│   ├── novel-distillation/
│   └── six received specialist Skills/
└── storyloom/
    ├── __init__.py
    ├── sqlite_source.py
    ├── nml_cli.py
    ├── pipeline.py
    ├── quality.py
    ├── migration.py
    ├── backup.py
    ├── source_cli.py
    ├── collection/
    │   ├── __init__.py
    │   ├── config.py
    │   ├── firecrawl.py
    │   ├── direct_origin.py
    │   ├── tavily.py
    │   └── service.py
    └── tests/
        ├── __init__.py
        ├── test_sqlite_source_slice.py
        ├── test_core_repository.py
        ├── test_nml_cli.py
        ├── test_migration_backup.py
        ├── test_pipeline.py
        ├── test_collection_adapters.py
        ├── test_collection_repository.py
        ├── test_collection_service.py
        └── fixtures/
            └── pipeline_p0_samples.json
```

## 已知限制

- 迁移仅支持限定旧布局子集；`needs_review`、歧义审批、缺失/非法 `version_order`、多修订历史、旧 P2 审批等按规则拒绝/报告，需人工处理；旧根只读，不隐式双写。
- 未包含旧文件库 `nml.py`、旧测试 `test_nml.py`、源 `config/`、`prompts/` 与源目录 README；历史报告原件保留在源 `screenwriting-skills` 仓库/归档中作为追溯证据。采集适配器只移植了旧 `nml.py` 的适配层，状态与流程改为 Storyloom SQLite 权威库。
- 真实模型、真实小说内容、人工审核、生产数据、R3–R5 与真实联网采集（P3：Firecrawl Local 实机、Tavily 实网调用、直连外网抓取）未纳入验证（`NOT_RUN`/需另行授权）；FX2+（Map/Search/Batch/Crawl、增量、调度、Cloud）不在范围。
- 并发 DDL、逐语句硬崩溃/断电注入、Windows junction/mount/UNC/TOCTOU 实机等运行级场景为 `NEEDS_REVIEW`，未验证。
- pipeline 仅支持离线 fixture provider（不联网、不调用真实模型）；`quality` 的 PASS/NEEDS_REVIEW/REJECT 仅是审阅建议，不产生批准；真实内容质量与真实人工审核未验证。

## 许可证

本项目采用 **MIT License**，完整条款见 [LICENSE](LICENSE)。Copyright (c) 2026 xue1long。
