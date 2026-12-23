# StoryLoom 专项研究能力整合报告 V1.0

日期：2026-12-23  
仓库：E:\002-素材收集\storyloom  
分支：main  
起始 HEAD：21e234e09109556b217203bfdeb248fe619a1d32（本轮未提交、未推送、未合并）

## 结论摘要

已将七份 Skill 原件和用户列出的七份规范原件归档，增加独立 Skill 入口、资产追溯清单、兼容性矩阵，并更新 README。另归档了一份 Skill 明确引用的 NML-STD-001 V1.0 补充上位标准；下载目录有两个同 SHA 副本，仓库只保留一个。审查以当前代码为准：现有 SQLite schema v6、十种素材类型、M01–M16 类型映射，以及离线 Extract → Distill → Validate → 待审路径均可复用；没有增加运行时字段、数据库或审批流程。

“小说综合拆解 Skill”原件在用户后续消息中补充为 SKILL(6).md，现已原样归档。该文件自述为 V0.1.0 新增研究候选、不是找回的历史原件；此声明完整保留。王熙凤真实案例因没有合规原文和处理授权证据而 BLOCKED。本轮 M02 合成样本预检已走通，形成一张 SQLite 待审草稿；该结果不证明真实内容、真实模型、宿主调用或人工审核。

## 状态口径

- PASS：在本轮当前 checkout 中实际检查/运行并得到预期结果。
- FAIL：已实际运行但未满足断言。
- BLOCKED：缺少输入、权限或当前路径能力，无法执行。
- NOT_RUN：本轮没有执行，或明确不属于本轮验证范围。
- 合成样本的 PASS 仅限对应工程接口与校验行为，不外推到真实知识或生产质量。

## 阶段 A：现有架构审计

| 检查 | 结果 | 当前实现发现 |
|---|---|---|
| Git 工作区、分支 | PASS | 起始状态 main...origin/main、无未提交改动；基础 HEAD 以本地 Git 为准。本轮文件保留未提交。 |
| README、架构与数据契约 | PASS | 阅读 README、docs/transaction-schema-contract-v1.0.md、产品基线及实现入口；结论按代码校正，不沿用旧报告作为当前功能证据。 |
| 唯一素材权威 | PASS | SQLite Repository/schema v6。派生检索索引可重建；规范和 Skill 不直接写库。 |
| Source / SourceVersion | PASS | 来源身份、生命周期、授权主体、版本序号、来源引用和内容摘要由 Repository 管理。文本 ingest 可生成段落锚点并记录原文保留策略。 |
| Candidate | PASS | 候选绑定 SourceVersion，payload 为 JSON；候选证据包含来源/版本/locator 或锚点，校验实际来源和锚点。候选不是批准素材。 |
| MaterialCard / Revision | PASS | 卡片身份与内容修订保存在 material_cards / card_revisions；内容为 JSON。更新创建 revision，审批绑定指定 revision 和摘要。 |
| Evidence | PASS | SourceVersion 和锚点受约束；Candidate/卡片写入与查询会复验来源、版本、摘要、锚点及授权。局部自动 pipeline 使用单一 source/version 上下文。 |
| Extract / Distill / Validate | PASS | pipeline.py 有离线 fixture provider；quality.py 提供 G01–G06 门禁及 Q01–Q06 审阅准备；CLI 提供 pipeline run/show/list。 |
| 审批与正式查询 | PASS | quality 的 PASS/NEEDS_REVIEW/REJECT 是审阅建议，不批准。批准经单独现有接口写入；formal query 只返回满足当前资格的正式卡。 |
| 类型与研究视角 | PASS | 现有十种类型为 idea, character, relationship, plot, conflict, world, scene, dialogue, domain_knowledge, technique。quality.PERSPECTIVE_TYPES 校验 M01–M16 与允许 type 的映射。 |
| 视角查询能力 | ADAPT | research_perspective 在 JSON 与质量校验路径中；无独立 SQL 列和 formal query 参数。主要视角可保留在 payload/content，辅助角度可放标签/研究稿。 |
| 复用与冲突 | PASS | 当前无 skills/ 或 docs/standards/。本轮只新增文档/Skill 归档层，没有发现必须修改运行时契约的接入阻塞。 |

跨来源边界：每次自动 pipeline 以一个 SourceVersion 的锚点上下文运行。规范要求 M16 综合多个来源时保持来源身份，不能把多源证据改写成一个来源。自动化多源综合和审核路径当前未完成实证，相关综合保持独立候选/研究稿并标记 BLOCKED，直到该路径实际核验。

## 阶段 B：目录整合与原件追溯

| 项目 | 结果 | 说明 |
|---|---|---|
| 七个独立 SKILL.md 入口 | PASS | 七个入口各自路由到完整原件；小说综合拆解入口注明来源自述为新增候选。 |
| 七个 Skill 原件 | PASS | 原始字节副本放在各自 references/original-source.md；入口路由到原件并补充 StoryLoom 边界。 |
| 七份目标规范及一份补充上位标准 | PASS | 原件保存在 docs/standards/；每份规范只有一个仓库权威位置。 |
| 相对引用完整性 | PASS | 所有新入口引用的原件和规范路径存在；具体检查见验证记录。 |
| 原件版本/编号/SHA-256 清单 | PASS | 见研究资产清单。SKILL(6).md 的编号未声明；其版本候选说明按原文保留。NML-STD-001 两个下载副本摘要一致。 |

## 阶段 C：联合规范审查

审查结果详见[《StoryLoom 研究 Skill 与素材卡规范兼容性矩阵》](StoryLoom%20研究%20Skill%20与素材卡规范兼容性矩阵.md)。核心映射如下：

| 规范层 | 与 StoryLoom 的关系 |
|---|---|
| 七个研究 Skill | 定义任务入口、研究流程、证据与分析纪律；不能自行写 SQLite 或批准。 |
| M01–M16 | 研究/发现视角，选一个主要视角并按代码允许映射选一个既有 type；不是数据库模型。 |
| 六份专项规范 | 提供更丰富的案例稿和机制卡研究字段；案例稿不等于正式卡，丰富字段不自动成为数据库字段。 |
| StoryLoom | 负责来源授权/版本、Candidate、Evidence、MaterialCard revision、审批、正式查询和审计。 |
| screenwriting-skills | 消费已审核知识、协助原创剧本开发；与 StoryLoom 的职责区分已在 README 说明，本轮没有做仓库间联动。 |

证据层次保持分开：来源与版本定义“从哪里来”；EvidenceRef 指向实际锚点；原文观察是 F；人物动机、因果、主题、象征和观众效果通常是 I；未核实解释/覆盖范围是 H 或 uncertainty；原创迁移示例是 P，只是新情境假设，不是原作证据或真实消费测试。现实事实素材必须有独立现实来源。

正式卡映射遵循现有统一字段：Candidate 的 research_perspective/type/summary/observed_facts/interpretation/evidence/uncertainties/potential_use；MaterialCard 的 research_perspective/type/title/tags/mechanism/conditions/use_cases/limits/evidence/uncertainties 和可选 original_example。研究稿可保留事件表、人物表、规则表等专项内容，不需要增设六种卡类型或数据库结构。

## 阶段 D：M02 人物专项最小接入预检

| 项目 | 结果 | 证据与边界 |
|---|---|---|
| 选择合成样本 | PASS | 现有 fixture P0-M02-CHARACTER，根对象 synthetic=true，样本文字及事件均明确标为合成。 |
| Extract/Distill 映射 | PASS | 把 fixture 的 extract / distill 作为现有 CLI --extract-file / --distill-file 输入；没有调用真实模型。 |
| 现有离线 pipeline | PASS | 在系统临时目录的隔离 SQLite 库中，通过 CLI 执行来源登记、授权、文本 ingest、pipeline run；临时目录在脚本退出后清理。 |
| 质量门禁 | PASS | 1 Candidate 接受、1 MaterialCard 创建；G01–G06 均 PASS，审阅推荐为 PASS。Q01–Q06 清单仍需审阅。 |
| 待审状态 | PASS | 创建 revision 1，approval=null，approval_performed=false、approved_cards=0。门禁 PASS 不是批准。 |
| 真实人物/作品研究 | NOT_RUN | 未调用真实模型、未取用真实小说文本、未连接宿主 MCP。 |
| 王熙凤研究 | BLOCKED | 没有提供可核验的合法原文处理授权与实际来源/锚点；没有伪造来源、锚点、报告或审核结论。 |

离线运行摘要：样本 P0-M02-CHARACTER，隔离 Source SYN-P0-M02 / Version v1，Run RUN-SYN-P0-M02；状态 completed，offline_only=true，real_model=false，2 个锚点，1 个 Candidate，1 张草稿卡，2 次 fixture stage 调用。返回 Candidate CAND-52ccef6e2afd4c1534e8、Card MAT-57482cfd8ab0ba6d50ce revision 1，卡片内容摘要 sha256:4bbce1776a7654d11bc0f949ce5aa3251abeacc38fa2017d1333e9d6a36d35bf；G01–G06 PASS，review recommendation PASS，但 approval=null、未批准。临时库已清理。合成样本仅证明 M02 研究结构可映射到现有接口并创建待审修订；没有真实模型/宿主执行 Skill，所以不证明 Skill 被宿主调用或人物分析质量。

## 阶段 E：文档与验证

| 验证 | 状态 | 实际结果 |
|---|---|---|
| 原件归档 SHA-256 对照 | PASS | 七份 Skill 原件、七份目标规范及一份补充上位标准的仓库副本均与资产清单中的输入 SHA-256 一致。 |
| 新增相对 Markdown 引用 | PASS | 入口中的源原件、规范和清单链接目标存在。 |
| Skill 入口格式静态检查 | PASS | 七个入口均有 YAML frontmatter 的 name、description、metadata、版本和来源映射。未声称宿主真实调用成功。 |
| M02 合成离线预检 | PASS | 见阶段 D；独立临时库，离线 fixture provider。 |
| StoryLoom 现有离线回归测试（工作区原地） | FAIL | python -B -m unittest discover -s storyloom/tests -p "test_*.py"：Ran 303 tests in 53.330s，2 failures。两个失败均为 dry-run 断言预期 provider_enabled=false，但被本机 Git 忽略的 config/collection.local.json 设为 true。 |
| StoryLoom 现有离线回归测试（隔离副本） | PASS | 同一命令在临时副本中执行：复制当前 storyloom/、config/collection.example.json 和 .gitignore，不复制被忽略的本地配置；Ran 303 tests in 38.836s — OK，退出码 0。测试均使用离线/mock transport。 |
| 真实模型、真实网络采集、宿主/MCP 调用 | NOT_RUN | 明确不在本轮执行。 |
| 生产数据库写入 | NOT_RUN | 未指向仓库 data/ 下的数据库；预检临时库已自动清理。 |

## 未完成事项和阻塞原因

1. 王熙凤真实案例：BLOCKED。需要可核验的真实原文来源、具体版本/范围和合法处理授权；之后才能建立锚点并运行研究。当前合成验证不能替代该证据。
2. 多来源综合入库：BLOCKED。现行自动流水线以一个 SourceVersion 为上下文。需要先单独实测能否保持各条 SourceVersion/EvidenceRef 身份并在审核中逐条校验，再决定是否需要最小接口调整。
3. 视角维度正式查询：NOT_RUN / 可选改进。规范语义和主视角字段已有支持，但 formal query 没有专用 perspective 参数。本轮已保留主视角 JSON 与标签语义，没有扩大运行时契约。
4. 宿主实际调用：NOT_RUN。仓库入口、格式和引用有效不等于宿主识别/执行成功；本轮未接入宿主或 MCP。
5. 原地回归受本地忽略配置影响：FAIL（环境限定）。未查看或修改该配置；在不含该用户本地文件的隔离副本中同一套 303 项测试全部 PASS。

## 下一阶段建议

1. 若要真实验证人物专项，先提供明确授权的真实文本/版本/范围；分离事实、解释、假设和原创迁移，再由指定人员独立审批。
2. 把 M16 多源归纳作为单独的只读接口验证任务；在来源身份可追溯前不发布正式跨源综合卡。
3. 如果创作者确实需要按 M01–M16 过滤正式查询，再基于消费场景提出最小 query 变更；避免为视角新增 schema 或专项审批。

## Git 变更和文件清单

- 修改：README.md。
- 新增：skills/README.md、七个 skills/*/SKILL.md 入口、七个原始 Skill 副本、七份目标规范原件、一份补充上位标准、研究资产清单、兼容性矩阵、本报告。
- storyloom/ 运行时代码、schema、数据文件和审批实现没有修改；没有新建数据库/模型/依赖。
- 所有变更留在本地未提交工作区；未提交、未推送、未合并。详细清单以 git status --short 和 git diff -- README.md 为准。
