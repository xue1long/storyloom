# NML V1.2 R1–R2 新架构最终交付报告 V1.0

**交付核对结论：可交付 / 验收通过（仅限本地离线工程范围）。** 候选版本身份与工作区状态已核对；测试部和安全部提供的定向复验结论支持本范围内交付。产品基线中的 TX-01–TX-15 均仍标为 `NOT_RUN`，所以本报告不将其提升为完整验收通过，也不据此宣称生产可用。

> **报告落盘状态：** 当前会话文件系统为只读，无法写入建议路径 `E:\002-素材收集\NML-V1.2-R1R2\06-delivery\NML-V1.2-R1R2_新架构最终交付报告_V1.0.md`。以下为完整报告正文，供研发秘书办转录保存。报告文件尚未落盘，因此没有报告文件 SHA-256。

## 1. 候选版本与核对范围

- **最终候选 Commit：** `0e4eedbd2e60562abc94c4d9217e0974a0905800`
- **分支：** `xue1long/nml-r1r2-sqlite-v1`
- **候选工作区：** `C:\Users\HP\orca\workspaces\screenwriting-skills\nml-r1r2-sqlite-v1`
- **核对结果：** 实际 HEAD 与指定 SHA 完全一致；分支匹配；`git status --short --branch` 无未提交改动。HEAD 父提交为 `07649d9024f30bd643c9af94e7ad166ae42e5543`。
- **候选来源脉络：** 步骤 2 `6d6de83`；基线 `83bd963`。
- **范围：** 路线 B 新架构，以 SQLite 为单一事务权威；P2/Firecrawl 移出本阶段；威胁边界按产品基线冻结。旧文件库分支 `nml-r1r2-impl` 保留作参考，不纳入本交付、不合并；Stonefish 原工作区未改动。
- **本次工作：** 只读核对交接证据、候选身份和实现文件；没有修改候选代码或提交，没有合并、推送或发布。

## 2. 交付内容清单

已核对下列实现文件在候选仓库中的实际位置，均位于 `novel_material_library/` 下：

| 模块 | 实际文件 | 交付职责 |
|---|---|---|
| SQLite 权威存储与领域仓库 | `novel_material_library/sqlite_source.py` | Schema、事务与领域状态、来源/版本/候选/证据/卡片、资格与完整性校验 |
| CLI | `novel_material_library/nml_cli.py` | 命令入口、状态与错误响应、只读命令失败关闭及输出清理 |
| 迁移 | `novel_material_library/migration.py` | 从旧根进行只读迁移输入处理、批次事务、迁移报告与元数据 |
| 备份 | `novel_material_library/backup.py` | SQLite 一致性备份及验证能力 |
| SQLite 切片测试 | `novel_material_library/tests/test_sqlite_source_slice.py` | SQLite 新架构切片回归 |
| 仓库核心测试 | `novel_material_library/tests/test_core_repository.py` | 事务、领域不变量、证据与批准等回归 |
| CLI 测试 | `novel_material_library/tests/test_nml_cli.py` | CLI 命令、错误语义与输出回归 |
| 迁移/备份测试 | `novel_material_library/tests/test_migration_backup.py` | 迁移批次、备份与恢复相关回归 |

候选 HEAD 的提交摘要显示本次最终修复变更涉及 6 个文件，合计 `819 insertions(+), 135 deletions(-)`。旧 `nml.py` 保留，但不作为新 CLI 权威；Stonefish 原工作区不在变更范围内。

## 3. 产品范围、标准与验收映射

### 路线与边界

产品范围基线 V1.1 确认本阶段为新架构路线：SQLite 是单一事务权威，P2/Firecrawl 不属于本阶段交付，威胁边界冻结于本地工程/离线范围。真实外部采集、真实模型或 Agent 外发、真实内容与人工审核、生产数据及后续集成不由本轮证据覆盖。

### TX-01–TX-15

产品基线列出的 TX-01 至 TX-15 当前状态均为 `NOT_RUN`。本次测试复验和安全复验覆盖若干定向缺陷、回归模块及静态检查，但没有逐项执行并关闭产品基线中全部 TX 条目。因此：

- 不将 TX-01–TX-15 整体标记为通过。
- 对 TX-06 相关的摘要/证据完整性、schema 缺失及缺库 CLI 场景，只记录对应复验实际通过的子项。
- 不把 TX-02 的真实硬崩溃或断电注入、TX-09 的实机并发流程、TX-12 的全部迁移验收等未提供的证据推定为已完成。

### B01–B05 与 AT/AR

产品基线说明 B01–B05 是 REUSE 可行性/实施门槛，AT-01–AT-25、AR-01–AR-16 为继承验收/复用编号；外部采集 FX-AT-01–FX-AT-30 不属于本阶段真实采集范围。本轮可确认的是交接报告实际列明的独立定向证据与开发回归结果。未提供逐项完整通过记录的 B、AT、AR 条目仍以基线状态或未核实处理，不推断整体满足。

## 4. 测试与安全证据

### 独立测试复验

测试部报告记录候选 `0e4eedbd2e60562abc94c4d9217e0974a0905800` 的定向复验结果：

- **F-01：50/50 PASS，关闭。** 覆盖来源版本/证据摘要、候选 payload 摘要及证据行缺失等篡改情形；关键查询、批准、doctor 与 CLI 路径按报告记录 fail-closed。
- **F-02：16/16 PASS，关闭。** 已填充数据库缺少 `schema_meta` 时，初始化路径拒绝并保持主库内容不变；空库初始化场景仍能初始化。
- **F-03：56/56 PASS，关闭。** 缺库时相关只读 CLI 命令返回安全错误，不创建数据库或目录，也不将缺库误报为 `no_match`。
- **4 个新架构测试模块：65/65 OK。** 单模块数为 5、21、27、12。
- 报告特别说明，曾修正 WAL/SHM sidecar、`schema_version=99` 检查条件及合成标题敏感词判定口径；最终报告中的重跑结果为上述 PASS 数。

测试复验报告的 SHA-256 已实算，与交接给出的值一致：

`020F94BB4D1A8195DACDBBF16EEDF024C3FA2AE9C524A2B117FC26A45A53B6C6`

报告说明其结论限于合成/离线工程范围，不构成真实模型、真实内容、人工审核、生产或后续轮次通过结论。

### 安全部独立复验

安全部报告记录：

- 候选 HEAD 与最终 SHA 一致。
- 独立安全复验以静态代码检查及独立副本中的测试为证据，记录 `Ran 102 tests ... OK`。
- **F-01 迁移单事务及备份/dry-run：PASS。**
- **F-02 CLI 绝对路径输出清理：PASS。**
- 批事务失败整体回滚、审计事件/generation 一致性，以及审批、查询、撤权、摘要/证据完整性和 `schema_meta` 缺失处理的指定回归未发现新的阻断。
- 结论为**独立安全复验通过（静态/范围内）**。

安全复验报告 SHA-256 经本次实算：

`67D9EC2743A7C6C81B74B91876AD951F1B193F08AC2CEAC1D7E6CCABA51811EB`

未验证范围包括真实模型/内容/外部采集/R3–R5、逐语句硬崩溃或断电注入、实机并发审批/撤权/迁移 canary，以及 Windows junction/mount/UNC/TOCTOU 实机验证。报告中明确未把这些范围纳入安全通过结论。

### 开发自测与历史失败报告

交接说明开发自测 `discover` 为 **102 tests OK**。这是开发证据；独立测试部与安全部报告分别保留其各自的独立验证结论。

候选 `07649d9` 的测试与安全独立验收报告记录了原始 FAIL，作为修复前证据保留。本次最终判断以候选 `0e4eedb` 的测试定向复验和安全定向复验为准，没有覆盖或删除历史失败记录。

## 5. 证据文档及 SHA-256

本次核对确认以下 10 份交接文档均存在。实算 SHA-256 与已提供摘要相符的项目列出完整值：

| 文档 | SHA-256 |
|---|---|
| `01-product\NML-V1.2-R1R2_产品范围与验收清单_新架构基线_V1.1.md` | `6B15600A31B9A7FE12D46487E7E78C64B0665BE967C37EBC1A299BABE5BB4B03` |
| `02-architecture\NML-V1.2-R1R2_根因与事务架构重构方案_V1.0.md` | `7177F7DA2B368D350C0D5109B23D21EAFBAEDD032D358B07631BD303DBDE4FF9` |
| `02-architecture\NML-V1.2-R1R2_事务Schema与不变量契约_V1.0.md` | `729B0C6C3FCF4DAEA90F75994A3E2E897475D7CD7E40AE615D734D8A94670AE9` |
| `02-architecture\NML-V1.2-R1R2_步骤0_基线封存清单_2026-12-21.md` | `B91056979CAEFB0209A31770DAAC2D8C3E54B1CC2951161167B88A83F01DB9B7` |
| `03-development\NML-V1.2-R1R2_步骤2_Source切片开发报告_V1.0.md` | `2B88C680F84618C766B99D7BC83869FAF361E7CE03F818FD72D0D060E0E66433` |
| `03-development\NML-V1.2-R1R2_新架构完整功能开发与全量测试报告_V1.0.md` | `9CEB79CB41CE26C7C8E84018AFBA183D9611CE3394078E225929BF8F07E7D8AF` |
| `04-testing\NML-V1.2-R1R2_新架构独立验收测试报告_候选07649d9_V1.0.md` | `DF5F114FF88D31AB1952897DA27B922D43791190E875A1CC0AD6E167401EE5A2` |
| `04-testing\NML-V1.2-R1R2_新架构独立验收测试复验报告_候选0e4eedb_V1.0.md` | `020F94BB4D1A8195DACDBBF16EEDF024C3FA2AE9C524A2B117FC26A45A53B6C6` |
| `05-security\NML-V1.2-R1R2_新架构独立安全审查报告_候选07649d9_V1.0.md` | `D73E522C8D42DF9DA174D524AAD0E2C7E28E6AAE80D7C9FF5E90B6B1A59E8207` |
| `05-security\NML-V1.2-R1R2_安全定向复验报告_候选0e4eedb_V1.0.md` | `67D9EC2743A7C6C81B74B91876AD951F1B193F08AC2CEAC1D7E6CCABA51811EB` |

## 6. 使用、运维与回滚说明

- CLI 入口：候选树内 `novel_material_library/nml_cli.py`；数据库操作以 SQLite `SourceRepository` 为唯一事务权威。实际交付文件为 `novel_material_library/sqlite_source.py`、`novel_material_library/nml_cli.py`、`novel_material_library/migration.py`、`novel_material_library/backup.py`，以及 `novel_material_library/tests/test_sqlite_source_slice.py`、`test_core_repository.py`、`test_nml_cli.py`、`test_migration_backup.py`。其中 `backup.py` 及其调用由开发和安全报告核对；独立定向测试直接回归上述四个测试模块。旧 `nml.py` 保留，不作为新 CLI 权威。
- 备份/恢复：使用显式 CLI 备份操作和 SQLite backup API；备份校验通过后由操作者决定恢复。备份是人工回退副本，不是迁移失败时自动恢复或正常事务回滚手段。生产恢复流程尚未获批或验证。
- 迁移：旧根作为只读输入；真实写入前先生成并验证一致性备份。dry-run 只做预检，不创建或更改数据库/备份。迁移批次及 `migration_runs` 元数据处于同一 Repository 事务；失败整体回滚。按报告记录，迁移执行前后复验旧根签名，公开报告剥离宿主绝对路径。迁移报告需由操作者检查逐项结果，再决定是否应用。
- 失败处理：拒绝/校验失败/事务异常应返回非成功结果；缺库、schema 不匹配、摘要或证据不一致均 fail-closed。先保留原始数据库与诊断输出并核对状态；不要将 `no_match` 当作缺库成功，也不要盲目重复迁移。SQLite WAL 只读打开可能留下 sidecar；独立复验观察到主库字节及逻辑转储未变，报告列为观察项。
- 回滚：代码层可将工作分支/部署候选切回旧分支或旧版本；数据层需先由操作者显式保存并核验当前库，再选择经验证的备份恢复。切回旧代码不自动把新架构权威数据库转换成旧库，也不应丢弃迁移后数据；旧文件库分支 `nml-r1r2-impl` 仅保留参考，不属于本次交付/合并目标。实际恢复、数据反向迁移与生产回滚未验证。
- README/发布文档：本候选未更新仓库 README 或 CHANGELOG；未进行推送、合并或发布。

## 7. 验收状态、残留风险与未批准范围

产品基线 V1.1 的 TX-01–TX-15 原始状态均为 `NOT_RUN`。本轮独立复验是针对原报告 F-01/F-02/F-03 的定向关闭验证及四个模块回归，不能替代 TX 全量验收。开发全量自测 `discover` 记录 102 tests OK；安全复验也在其独立副本记录 102 tests OK；测试部定向复验记录的四模块合计为 65/65。各报告结论按自身证据范围分别保留。

已独立验证通过：测试部 F-01/F-02/F-03 的指定场景，及四模块直接回归；安全部静态/范围内检查、单事务迁移、备份与 dry-run、savepoint/幂等/事件/generation、CLI 绝对路径输出及指定审批/摘要/证据/schema 回归。观察项包括 SQLite WAL 只读 sidecar（详见测试复验报告）；不视作主库内容被改写。

以下仍为 `NOT_RUN` 或 `NOT_APPROVED`：真实模型/Agent 外发、真实内容与人工审核、生产数据库/生产运行、外部采集及 R3–R5、Atlas/编剧 Skill 集成、真实采集或真实创作价值；宿主 ACL、Windows junction/mount/UNC/TOCTOU 实机验证；逐语句硬崩溃/断电注入；真实并发审批/撤权/迁移 canary。不得据本报告宣称生产可用、真实内容或审核通过、外部采集通过或 TX-01–TX-15 整体通过。

本次核对确认候选工作区 HEAD 为 `0e4eedbd2e60562abc94c4d9217e0974a0905800`，分支 `xue1long/nml-r1r2-sqlite-v1`，状态干净；父提交 `07649d9`。文档证据及摘要哈希已核对存在并与实算一致。实现文件均位于 `novel_material_library/` 下；交接中未带包目录的简写路径不应照抄为仓库根路径。

## 8. 最终交付结论

**可交付/验收通过，仅限已冻结的本地离线工程范围。** 依据是最终候选 SHA、干净工作区、测试部对 F-01/F-02/F-03 的独立定向复验与四模块 65/65 回归，以及安全部范围内静态/测试复验结果。TX-01–TX-15 仍为 NOT_RUN，真实模型、内容、审核、生产、外部采集及运行级故障场景未获通过。

未发现阻止该冻结本地工程候选交付整理的已知阻断。建议报告路径 `E:\002-素材收集\NML-V1.2-R1R2\06-delivery\NML-V1.2-R1R2_新架构最终交付报告_V1.0.md` 当前无法由本会话写入（只读权限），故正文通过此回复提供，未形成落盘报告文件，报告文件 SHA-256 不适用。未经主人进一步授权，不推送、合并或发布。
