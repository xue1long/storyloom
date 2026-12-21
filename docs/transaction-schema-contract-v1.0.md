# NML V1.2 R1–R2 事务 Schema 与不变量契约 V1.0

> 来源说明（研发秘书办）：本文件由研发秘书办按架构部回复原文转录保存，未改动结论。架构部在当前只读沙箱中未写入目标文件；其说明未读取旧分支代码/标准原件，旧缺陷语义依据交接标签与摘要；字段类型和命令细节为可实施建议，需实现时对照 V1.2/STD 原文复核；本轮未运行测试。

状态：架构契约建议稿；对应已批准的新架构基线，非实现验收结果。依据交接确认事项及《NML V1.2 R1–R2 根因与事务架构重构方案 V1.0》。该方案已核验可读，SHA-256 为 `7177F7DA2B368D350C0D5109B23D21EAFBAEDD032D358B07631BD303DBDE4FF9`。未读取旧分支代码/标准原件，以下旧缺陷语义依据交接标签与摘要；字段类型和命令细节为可实施建议，需实现时对照 V1.2/STD 原文复核。未运行测试。

**plan_ref：** `NML-V1.2-R1R2-事务基线-V1.0`
**依赖：** 已确认单一 stdlib SQLite 权威库、单一事务 Repository/UseCase 写入口、索引/导出可重建、P2/Firecrawl 移出核心、遗留数据仅显式迁移、交接中冻结的威胁边界。重大架构项仍由责任人确认；本契约不自签审批。

## 1. 缺陷→不变量矩阵

| 缺陷 | 新不变量与 SQLite 保证 | 必需验证；旧文件库难保证之处 |
|---|---|---|
| D-01 旧版回退 | I1：批准资格只由 DB 当前状态计算；批准指向不可变精确 revision，旧 revision 不能覆盖当前指针 | 旧版/并发 revise 后查询必须拒绝旧审批；多文件 current-state 与 approval 易出现提交顺序不一致 |
| D-03/D-04 撤权与旧版本冻结 | I2：查询时复验当前 source 状态、grant、精确 source_version；revoke 与事件原子提交，撤权后任何旧审批/索引均不使内容可用 | revoke 后立即查询拒绝；读快照并发语义测试。文件库需协调 registry、授权和缓存，存在陈旧窗口 |
| D-05 重复 ID | I3：所有 ID 主键唯一；外部 ID 冲突报冲突而不覆盖 | 重复注册/card/candidate 幂等键测试；文件名碰撞/覆盖难形成全局约束 |
| D-06 归档恢复 | I4：归档不是第二权威；恢复只能显式事务转移且须重新验证引用、授权、版本/审批 | 故障注入恢复及孤儿/悬空引用拒绝；跨目录复制和回滚难原子协调 |
| D-07/RT-D07r 权威缺失 | I5：DB 是唯一领域真相；history 仅审计，P2/JSON/index 不授予资格 | 尝试绕过 Repository/篡改派生物须不影响资格；文件多权威无法确定唯一裁决者 |
| NEW-02 路径/ID 注入 | I6：用户 ID 是受限文本标识并参数化 SQL；内容对象路径由内部摘要生成，不接受调用方路径作为权威定位 | 注入、路径分隔符、绝对路径、Unicode/规范化碰撞测试；路径即身份时容易越界/别名 |
| NEW-R3-01 部分写入 | I7：每个领域命令单个 `BEGIN IMMEDIATE` → 校验 → 写实体/事件 → COMMIT；异常全回滚 | 每条写语句前后注入异常/杀进程，重启后状态只能全旧或全新；多文件 rename 无统一事务 |
| F-01 输入边界/authority 前检 | I8：先做类型/长度/枚举/authority 校验，再取权威数据或写；失败不泄露内容 | 非法输入、无权调用及错误路径无副作用；旧流程可能在拒绝前读取敏感内容 |
| NEW-03/03r 版本排序 | I9：每 source `version_order` 正整数、唯一、连续；归属不可变，创建版本在事务内分配下一序号 | 并发创建、重复/跳号/错 source、删除后补号均验证；文件计数器与版本文件竞争、断档难修复 |
| NEW-05 P2 权威与冲突 | I10：核心 approval 唯一权威；P2 不在核心写路径/查询裁决，外部输入只能作为候选建议 | P2 不可单独令 card approved；冲突必须拒绝/明确裁决，不能 last-write-wins |
| F-02 source_id | I11：Candidate 必须引用存在且匹配的 source/version；复合 FK 保证版本归属 | 错配 source/version 创建拒绝；文件间字符串关联无法声明外键 |
| F-03 回滚/恢复 | I12：应用回滚不维护第二套标记；SQLite 未提交事务恢复为旧状态；已提交以 DB 为准；备份恢复为显式运维操作 | commit 前后故障、完整性检查、备份恢复演练；补偿文件与回滚标记会扩展不一致状态 |
| F-04 历史读取 | I13：历史事件追加、不可变、按 DB 提交序列读取；历史不授权 | 更新/删除历史拒绝，审计时间线与事务状态一致；分散日志可能先写或漏写 |
| 输入缺失、摘要漂移/双批准（交接基线） | I14：approval 绑定精确 card revision、内容摘要；每 card 最多一个有效批准 | revise 后旧 approval 不再当前；篡改 DB 外内容时 fail-closed；跨文件无法保证单点唯一性 |

SQLite 的事务/外键/唯一索引提供单文件内原子性和关系约束；应用仍需验证摘要、连续序号、授权语义、路径与宿主边界，SQLite 本身不证明这些事实。

## 2. SQLite schema 契约

建议 `PRAGMA foreign_keys=ON`、明确 journal/synchronous 策略；每次写 `BEGIN IMMEDIATE`。整数时间为 UTC epoch ms；UUID/稳定外部 ID 存 TEXT；摘要存小写 `sha256:<64hex>`。启用严格表（若目标 SQLite 版本支持），否则 Repository 逐字段校验。下列为最小草案，领域字段可按 STD 增补：

```sql
CREATE TABLE schema_meta (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  schema_version INTEGER NOT NULL CHECK(schema_version>0),
  db_generation INTEGER NOT NULL CHECK(db_generation>=0),
  created_at_ms INTEGER NOT NULL
);
CREATE TABLE sources (
  source_id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  lifecycle TEXT NOT NULL CHECK(lifecycle IN ('active','revoked','archived')),
  auth_revision INTEGER NOT NULL DEFAULT 0 CHECK(auth_revision>=0),
  created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL
);
CREATE TABLE source_grants (
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  principal TEXT NOT NULL,
  granted INTEGER NOT NULL CHECK(granted IN (0,1)),
  grant_revision INTEGER NOT NULL CHECK(grant_revision>0),
  changed_at_ms INTEGER NOT NULL,
  PRIMARY KEY(source_id,principal)
);
CREATE TABLE source_versions (
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  version_id TEXT NOT NULL,
  version_order INTEGER NOT NULL CHECK(version_order>0),
  source_ref TEXT NOT NULL,
  content_sha256 TEXT NOT NULL CHECK(length(content_sha256)=71 AND substr(content_sha256,1,7)='sha256:'),
  created_at_ms INTEGER NOT NULL,
  PRIMARY KEY(source_id,version_id), UNIQUE(source_id,version_order)
);
CREATE TABLE candidates (
  candidate_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL,
  version_id TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  payload_sha256 TEXT NOT NULL,
  created_at_ms INTEGER NOT NULL,
  FOREIGN KEY(source_id,version_id) REFERENCES source_versions(source_id,version_id)
);
CREATE TABLE material_cards (
  card_id TEXT PRIMARY KEY,
  current_revision INTEGER NOT NULL CHECK(current_revision>0),
  lifecycle TEXT NOT NULL CHECK(lifecycle IN ('active','archived')),
  created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL
);
CREATE TABLE card_revisions (
  card_id TEXT NOT NULL REFERENCES material_cards(card_id),
  revision INTEGER NOT NULL CHECK(revision>0),
  candidate_id TEXT NOT NULL REFERENCES candidates(candidate_id),
  content_json TEXT NOT NULL,
  content_sha256 TEXT NOT NULL,
  created_at_ms INTEGER NOT NULL,
  PRIMARY KEY(card_id,revision), UNIQUE(card_id,content_sha256)
);
CREATE TABLE approvals (
  approval_id TEXT PRIMARY KEY,
  card_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  content_sha256 TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('approved','revoked')),
  approved_at_ms INTEGER NOT NULL,
  revoked_at_ms INTEGER,
  FOREIGN KEY(card_id,revision) REFERENCES card_revisions(card_id,revision),
  CHECK((state='approved' AND revoked_at_ms IS NULL) OR (state='revoked' AND revoked_at_ms IS NOT NULL))
);
CREATE UNIQUE INDEX one_current_approval_per_card ON approvals(card_id) WHERE state='approved';
CREATE TABLE events (
  event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL UNIQUE,
  event_type TEXT NOT NULL,
  subject_type TEXT NOT NULL,
  subject_id TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  created_at_ms INTEGER NOT NULL
);
CREATE TABLE command_dedup (
  idempotency_key TEXT PRIMARY KEY,
  command_type TEXT NOT NULL,
  result_json TEXT NOT NULL,
  committed_at_ms INTEGER NOT NULL
);
```

审批资格还要求 `approvals.content_sha256 = card_revisions.content_sha256` 且 revision 等于 `material_cards.current_revision`，来源仍 active、授权仍有效。普通 CHECK/FK 无法表达跨表条件，必须由 Repository 在同一写事务执行；查询也联查复验。对 revise，事务内更新 current_revision 并撤销该卡旧的 approved 行，再写 revision/event。`UNIQUE(card_id,content_sha256)` 可按 STD 决定是否允许内容相同但不同修订；若允许重复内容，应删除此唯一约束，用修订号保证身份清晰。一个 source_version 的连续序号由持锁事务计算 `max+1`，禁止删除序号；不变量由迁移/doctor 检查，唯一约束防重。可加 `candidate_evidence(candidate_id,evidence_id)` 与 `evidence_refs` 表；EvidenceRef 至少含稳定 ID、source/version 复合 FK、locator、摘要、类型，避免仅存路径。若证据需外置，保存内容寻址对象摘要与受限相对定位，先落对象再登记引用。

DB 内存放所有资格所需的身份、版本、授权、候选/card 内容或其不可变快照、审批绑定摘要、事件和迁移映射。大内容可外置为不可变 `objects/<sha256>`；只允许内部生成路径，写完校验摘要并原子落地后再提交引用。DB 提交失败可留孤儿，由 doctor 安全清理；绝不允许 DB 指向尚未持久化对象。需要的派生物：FTS/搜索索引及 JSON 导出，记录 `source_db_generation`、schema/version 和 build time；它们可全删重建，不能做审批/授权裁决。Generation 随领域提交递增。

## 3. Repository/事务接口

唯一写门面 `Repository.execute(command, actor, idempotency_key)`；CLI、迁移器、索引器不得直接写表。读门面提供 `get_card`、`search_eligible`、`status`、`doctor`。每个领域写命令：输入边界校验 → `BEGIN IMMEDIATE` → 权限/当前状态复核 → 写记录与事件/dedup → COMMIT → 安全响应；错误则 rollback。只读查询使用一致性快照，资格 fail-closed。

| 命令 | 边界与前置条件/重复行为 |
|---|---|
| `source register` | 唯一 ID；完全相同幂等返回已有记录，内容冲突 `Conflict`，不覆盖 |
| `source grant/revoke` | 校验 actor authority；revision 单调增加并写事件；重放相同 idempotency key 返回原结果；撤权提交即刻影响后续查询 |
| `source version` | 来源 active 且 actor 有权；事务分配连续 `version_order`；重复 key 返回原 version，另一个 key 同内容按策略返回冲突/明确复用 |
| `candidate create` | 引用精确 source/version；摘要、EvidenceRef 全校验；ID 冲突拒绝或幂等返回 |
| `card revise/show` | revise 递增 revision，冻结快照，撤销旧批准同事务；show 默认返回资格状态和阻断原因，敏感路径不回显 |
| `approve/revoke` | approve 复验来源授权、当前修订及摘要；部分唯一索引挡双批准；revoke 精确 approval，同事务事件化；重放幂等 |
| `search/rebuild-index` | search 先权威 SQL 过滤资格，再用索引候选集；索引 miss 可退化/提示重建，绝不把未经复验项返回为合格。rebuild 不写领域表 |
| `status/doctor` | 只读；检查 schema、FK、摘要、序号连续、孤儿/索引 generation；报告问题，不静默修复权威状态 |
| `migrate/backup` | migrate 是显式隔离工具，先一致性备份、预检、dry-run/拒绝报告，再单事务导入；backup 用 SQLite 一致性备份接口，不复制活跃 WAL 文件拼装 |

错误类型至少为 `InvalidInput`、`Unauthorized`、`NotFound`、`Conflict`、`InvariantViolation`、`SchemaMismatch`、`StorageFailure`。资格查询遇到未知 schema、摘要不符、悬空外部对象、授权缺失/撤销、重复 current approval 时返回拒绝/不合格和稳定错误码；不得降级为批准。安全响应仅含必要 ID、状态、错误码、摘要前缀；不含原始敏感内容、宿主绝对路径、SQL/异常栈。Idempotency key 与结果同事务提交；同 key 不同命令或参数摘要冲突。

## 4. 查询、索引、备份恢复与迁移

正式 `search_eligible` 对每项联查当前 card revision、approval、批准摘要、candidate、精确 source_version、source lifecycle、当前 actor grant、证据引用及摘要；必要外置对象逐个验证内容摘要。任一环节缺失或不一致则排除并给可审计拒绝原因，不能从 FTS/导出结果反推资格。索引按 DB generation 重建，索引错误只影响召回；索引有结果也必须权威复验。

SQLite 事务恢复未提交事务，应用不得维护自制回滚标志作为第二权威。启动检查 schema 版本、连接 pragma 与轻量 integrity/FK 状态；损坏时只读诊断并 fail-closed，保留现场供恢复。备份使用一致性 API；恢复是停写的运维替换流程，恢复后跑 doctor、核对 generation/对象摘要并重建索引。范围不含抵御同权限攻击者替换/回滚整库。

显式迁移输入：冻结的旧目录只读快照、来源清单、版本/card/approval/历史映射规则。输出：新 DB、逐条成功/拒绝/歧义报告、源到目标 ID 映射、摘要清单和备份引用。旧 `needs_review` 不自动提升批准；缺 version_order 不猜测，只有规则可唯一推导且经预检才映射，否则拒绝待人工裁决；重复 ID、悬空 source、歧义审批、内容摘要不一致均拒绝。事务失败整体回滚；外置对象先写后登记，失败留可清理孤儿。旧数据迁移后保持只读。回滚点是迁移前备份与可丢弃新库；不得对旧库和新库双写，也不得把迁移后的新状态反写旧格式。

## 5. 安全边界与验证清单

保证目标：单用户可信宿主；异常/进程崩溃无半领域事务；唯一当前批准；批准绑定准确内容；撤权对后续查询即时有效；查询 fail-closed；索引可重建。需要的测试包括事务每个语句边界崩溃注入、并发 approve/revoke/revise 的串行结果、双批准约束、摘要篡改拒绝、输入/路径/ID 注入、版本并发/连续性、迁移拒绝矩阵、FK/doctor、索引删除后重建等。当前状态：`NEEDS_REVIEW`（契约尚待开发与独立验收）；`NOT_RUN`（本次未执行任何测试）。

非目标：同 OS 权限整库/备份/可执行回滚；UNC、junction/reparse point、恶意文件系统、硬件故障；分布式多机并发；真实外部模型或 Firecrawl 能力/正确性；多租户 IAM、签名服务。宿主需限制 DB、对象目录、备份的 ACL，避免不可信同权限进程写入；确保本地磁盘和 SQLite 版本/锁语义受支持；备份和恢复操作由可信操作者执行。残余风险包括同权限篡改 DB、外置对象与 DB 跨文件系统耐久性、磁盘满/硬件损坏、摘要碰撞的理论可能、进程外备份恢复竞态。扩大边界需另立决策与测试计划。

## 6. 复用与实施切片

现有 `nml-r1r2-impl` 仅只读证据与可挑选的纯领域逻辑参考；不得续修其存储/恢复补丁。基线提交 `83bd963aa36ab7a0c53cadabbf4d82188881ee8d`（交接所述约 1321 行）只作为新隔离工作区的参考起点，不修改现分支；工作区名称建议 `nml-r1r2-sqlite-v1`，新分支从该基线另起。纯校验、领域状态转换和测试夹具可逐项挑选并审查；不得搬运旧多文件持久化、current-state、回滚/恢复路径或 P2 权威实现。具体可复用文件因本会话未能核读代码，标为 `NEEDS_REVIEW`。

1. **步骤0：证据封存**：核标准/缺陷原件、基线 SHA/工作树、映射矩阵。验收为清单与哈希；回退为不触碰旧分支。当前已核方案哈希，其他原件未核。
2. **步骤1：事务模型/schema**：落实字段/状态转换/错误契约与 DDL 审阅；验收为 schema 约束表、迁移例、失败语义；回退仅文档版本回退。
3. **步骤2：Source 单库切片**：新隔离工作区实现 source/grant/revoke/version 与 Repository；验收为约束、崩溃注入及并发验证；回退丢弃新库/新分支，旧数据不写。
4. **步骤3：Candidate/Card/Approval**：精确快照、摘要、唯一审批与权威查询；验收为 revise 撤旧审、撤权、并发顺序和 fail-closed；回退仍为隔离新库，不混合写入。
5. **步骤4：索引/迁移/恢复验收**：派生索引重建、拒绝报告、备份恢复演练与独立复审；验收通过冻结矩阵；回退丢弃新库并从迁移前备份重做，旧快照只读。

重大变更使原审批失效；复审前不得扩大威胁模型或以文件库补丁混入新架构。

## 交付状态

当前文件系统权限为只读，指定路径无法写入；以上为完整 Markdown 交付内容。未生成目标文件，因此没有该产物的 SHA-256，不能声称已落盘。方案原件哈希已按交接值核实。任务完成。
