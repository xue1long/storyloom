# StoryLoom 研究 Skill 与素材卡规范兼容性矩阵

审查基线：当前 checkout 的 `storyloom/sqlite_source.py`、`storyloom/quality.py`、`storyloom/pipeline.py`、`storyloom/nml_cli.py`、`storyloom/formal_query.py`，以及归档的 NML-STD-001 V1.0（补充依赖）、APP-001 V1.1、六份专项规范 V1.0 和七份 Skill 原件。未把历史报告当作当前实现证据。

状态定义：**PASS** 表示代码与规范可直接对应；**ADAPT** 表示使用现有字段/接口做轻量整理即可；**CONFLICT** 表示所要求行为超出现有已验证路径；**BLOCKED** 表示缺少输入、证据或能力，不能判定/执行。

## 1. M01–M16 与专项研究分工

下表“允许类型”来自当前运行时 `quality.PERSPECTIVE_TYPES`；“默认类型”来自 APP-001。研究视角表达发现素材的角度，正式 `type` 表达素材的主要创作用途。

| 视角 | 研究焦点 | 允许正式类型（代码） | 默认/通常类型 | 专项归属与边界 | 状态 |
|---|---|---|---|---|---|
| M01 | 创意与故事假设 | idea, world, plot | idea | 创意与故事内核；规则本身的运行归 M07，事件展开归 M04 | PASS |
| M02 | 人物 | character, technique | character | 人物深度分析与人物规范 | PASS |
| M03 | 关系 | relationship, conflict | relationship | 人物专项；当核心是目标冲突时可归 conflict | PASS |
| M04 | 情节因果 | plot, conflict | plot | 情节专项/结构 Skill；人物与规则只作为因果条件 | PASS |
| M05 | 冲突 | conflict, relationship | conflict | 人物、情节交叉；按主要创作问题归属 | PASS |
| M06 | 场景与情境 | scene, technique | scene | 场景与戏剧表达专项 | PASS |
| M07 | 世界观与规则 | world, domain_knowledge | world | 世界观专项；现实事实只有独立证据时可用 domain_knowledge | PASS |
| M08 | 组织与权力运行 | world, relationship, conflict | world | 世界观与组织运行；关系或冲突是主要用途时改选相应 type | PASS |
| M09 | 对白与语言表达 | dialogue, technique | dialogue | 场景与戏剧表达专项 | PASS |
| M10 | 叙事结构 | technique, plot | technique | 故事结构与叙事机制 Skill；若素材本身是事件因果链可用 plot | PASS |
| M11 | 叙事技法与信息控制 | technique, scene | technique | 故事结构 Skill；具体场景是主要用途时可用 scene | PASS |
| M12 | 情绪与阅读体验 | technique, scene | technique | 场景专项；读者效果是解释/假设，非未经测试的事实 | PASS |
| M13 | 主题与价值问题 | idea, technique, conflict | idea | 创意与故事内核；主题解释需证据与替代读法 | PASS |
| M14 | 道具、意象与象征 | technique, world, scene | technique | 场景专项；虚构规则归 M07，具体场景表达归 M06 | PASS |
| M15 | 题材事实与生活知识 | domain_knowledge, world | domain_knowledge | 领域知识 Skill/规范；小说线索不能证明现实事实，作品内规则才归 world | PASS |
| M16 | 跨模块综合归纳与去重 | 既有十种全部允许 | 按主要用途选 | 不新增素材类型或视角专属模型；多来源综合需核对来源身份和现行多源审核能力 | PASS / 多源路径 BLOCKED |

专项研究可以覆盖相邻视角，但一张正式卡只应选一个主要 `research_perspective` 和一个主要 `type`。其他视角可放入自由标签/研究笔记；现有运行时只验证单个主视角，不提供多视角专用关系表。

## 2. 当前正式素材类型

`sqlite_source.py` 与 `quality.py` 共同允许以下十种类型，没有第十一种“研究报告卡”或第十七种 M16 类型：

`idea`、`character`、`relationship`、`plot`、`conflict`、`world`、`scene`、`dialogue`、`domain_knowledge`、`technique`。

## 3. Extract / Distill 到正式模型的字段映射

| 研究/规范概念 | Extract Candidate | Distill MaterialCard 草稿 | 当前 SQLite/接口承载 | 判定 |
|---|---|---|---|---|
| 视角与主要用途 | `research_perspective`, `type` | `research_perspective`, `type` | JSON payload/content；质量门禁检查合法 M01–M16 与 type 映射 | PASS |
| 研究摘要/素材名称 | `summary` | `title` | Candidate `payload_json`; Revision `content_json` | PASS |
| 原作观察 | `observed_facts` | 可压缩进 `mechanism` 或作为研究报告内容 | Candidate payload；正式卡无独立 observed_facts 列 | ADAPT |
| 解释、因果/心理分析 | `interpretation` | 只保留对迁移机制必要的说明 | Candidate payload；MaterialCard 无独立 interpretation 字段 | ADAPT |
| 证据 | `evidence` | `evidence` | source/version、locator/anchor、摘要校验；流水线可将当前源版本锚点补全为 EvidenceRef | PASS（单源上下文） |
| 创作问题/检索主题 | `potential_use` | `use_cases`, `tags` | JSON 字段与既有标签检索 | ADAPT |
| 机制及生效条件 | 可在 summary/interpretation 中解释 | `mechanism`, `conditions` | Revision `content_json` 经统一卡校验 | PASS |
| 适用、失效和边界 | `uncertainties` | `limits`, `uncertainties` | Candidate/Revision JSON | PASS |
| 原创迁移例子 | 可作为 `potential_use` 的假设，不能作原作证据 | 可选 `original_example` | Revision JSON；不证明已验证的原创应用效果 | PASS |
| 研究专用丰富字段 | 专项报告、证据索引、角色表、事件图等 | 归纳并映射到上述字段 | 不增加 SQL 列、类型、审批流程；需时留在研究稿 | ADAPT |
| 系统身份/状态/审批 | 不由 Skill/模型臆造 | 不输出批准声明或伪造 ID | 由 StoryLoom 创建 Candidate、MaterialCard Revision 和审批记录 | PASS |

数据库的权威数据在 SQLite：来源版本、授权、Candidate、Evidence、MaterialCard Revision、Approval 和审计事件有既有职责；候选/卡内容采用 JSON 存储，证据引用另有约束和运行期核验。`research_perspective` 不是独立 SQL 列，也不是当前 formal query 的显式过滤参数；主视角可保存在 JSON 中，辅助视角可用标签/研究稿承载。若未来必须按视角过滤，需要另行做最小接口设计，本轮不改 schema。

## 4. 事实、证据、解释、假设和迁移

| 项目 | 应记录什么 | 不能替代什么 |
|---|---|---|
| Source / SourceVersion | 真实来源身份、当前处理授权、版本引用、内容摘要和获准范围 | 不能由研究者写个来源 ID/锚点冒充已登记来源 |
| EvidenceRef | 指向确切 source/version 和可复核 locator/anchor 的依据 | 锚点存在只证明定位，不自动证明结论受到支持 |
| Observed fact（F） | 原作/来源明确呈现的事件、言行、状态；逐条可回查 | 不能把人物自述自动提升成叙事客观事实 |
| Interpretation（I） | 对动机、因果、主题、效果或象征的解释；标明所依事实及替代解释 | 不是原文事实，也不因写得确定就成为证据 |
| Hypothesis / uncertainty（H） | 未读范围、解释不唯一、后续发展、现实事实或效果待核实事项 | 不能作为已验证事实、审批依据或完成验证的宣称 |
| Transfer / original example（P） | 将机制放入新人物/情境的原创假想，用于讨论条件与限制 | 不是原作证据，也不是已经完成的真实创作效果测试 |

`domain_knowledge`（包括现实历史、职业、科学等主张）必须有独立现实来源；小说只能提供研究问题。作品内部虚构规则归 `world`。缺少授权、版本、真实锚点或独立事实来源时应阻止相应入库。

## 5. 重叠研究、归属和去重

1. 以一张卡主要解决的创作问题确定主视角和主类型：人物如何行动/变化归 M02；关系变化归 M03；事件因果归 M04；场景内行动/表达归 M06；规则如何约束行动归 M07；组织分工和权力如何运行归 M08；对白归 M09；结构/信息分配归 M10/M11；现实事实归 M15。
2. 多个角度共用同一机制且目的、条件、作用过程一致时，合并为一个候选/卡；交叉角度用 tags 或研究稿注明。若机制解决不同创作问题、条件或作用过程不同，再分卡。
3. M16 在既有 Candidate/卡之间比较机制、证据和反例。相同机制优先补证或修订现有卡；不要因标题、人物或题材标签不同而重复建卡。
4. 单一 `pipeline run` 绑定一个 SourceVersion。跨来源综合不得把不同来源的锚点伪装成同一上下文。独立来源候选可分别形成；在多源正式入库及审批路径得到验证前，综合结论标记 BLOCKED/待审。

## 6. 兼容性结论

| 项目 | 状态 | 依据/处理 |
|---|---|---|
| SQLite 是唯一素材权威；不为六专项创建数据库 | PASS | 当前 schema/Repository 已覆盖统一 Source、Candidate、Revision、Evidence 与 Approval |
| 十种正式 type 与 M01–M16 语义 | PASS | 当前运行时枚举/映射与 APP-001 相符；M16 映射到既有十种 |
| 六个专项案例稿与机制卡分层 | ADAPT | 案例报告留在研究文档；只将筛选后的机制映射到统一卡字段 |
| 丰富研究字段、多个案例子类型、专题目录 | ADAPT | 不当成新增 SQL 字段/类型；压缩到统一字段或保留在研究附属稿 |
| 当前源/版本上下文中的证据锚点和 G01–G06/Q01–Q06 | PASS | 复用既有 pipeline 和质量门禁；门禁只是审阅建议 |
| 跨来源 M16 归纳到一个正式卡的端到端身份保持 | BLOCKED | 公开自动 pipeline 是单 SourceVersion 上下文；未验证现行多源审核写入路径 |
| research_perspective 的独立搜索筛选 | ADAPT / 缺口 | 字段存在于 JSON/校验路径，但 formal query 没有专用 perspective 参数；本轮不改运行时 |
| Skill 直接写 SQLite/自动审批 | CONFLICT | 与现有安全边界冲突；Skill 只能给研究/候选内容，正式动作由 StoryLoom 现有入口处理 |
| 小说综合拆解 Skill 原件 | PASS | 后续收到 SKILL(6).md，按原始字节归档；其自述为新增 V0.1.0 候选，不是找回的历史原件 |
| 宿主实际加载/调用任一 Skill | NOT_RUN | 仓库格式和相对引用通过静态检查；未接入宿主或 MCP |
| 真实王熙凤样本研究 | BLOCKED | 本轮无获准的真实原文/处理权限证据；不伪造引用或审核 |
