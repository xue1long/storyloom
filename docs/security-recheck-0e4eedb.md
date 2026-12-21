# NML 新架构安全定向复验报告（候选 0e4eedb）

> 来源说明（研发秘书办）：本文件由研发秘书办按安全部回复原文转录保存，未改动结论。安全部在只读环境中未写入 E: 报告文件。

## 对象与结论

- 候选 HEAD：`0e4eedbd2e60562abc94c4d9217e0974a0905800`
- 复验副本：`nml-r1r2-sqlite-verify2`，分支 `xue1long/nml-r1r2-sqlite-verify2`；工作树干净。
- 基础候选：`07649d9024f30bd643c9af94e7ad166ae42e5543`；本次只看 `07649d9..0e4eedb` 定向修复及指定重要回归。
- 复验方式：静态代码检查；在独立 verify2 副本运行 `python -B -m unittest discover -s novel_material_library/tests -p 'test_*.py'`，`Ran 102 tests ... OK`。测试过程中的 argparse usage 文本由预期错误用例输出，测试进程最终成功。
- **结论：独立安全复验通过（静态/范围内）**。F-01/F-02 均关闭；指定回归未见阻断性问题。未将此结论扩展至真实数据/外部集成或运行级崩溃演练。

## 定向结论表

| 项目 | 状态 | 严重度 | 结论 |
|---|---|---:|---|
| F-01：迁移单事务 | PASS | 提示 | 全部领域导入、旧根迁移后复验与 migration_runs 元数据写入处于同一个 `SourceRepository.transaction()`；单次 `BEGIN IMMEDIATE`，正常一次 COMMIT，异常整体 rollback。未将 restore backup 用作正常回滚。 |
| F-01：备份与 dry-run | PASS | 提示 | 真实写入前创建并验证 SQLite 一致性备份；dry-run 在返回前完成预检，不创建/变更 DB 或备份。旧根只读且应用前后签名复验。 |
| F-01：savepoint/幂等/事件/generation | PASS | 提示 | 批事务中的 Repository 命令用内部 savepoint；命令去重、事件与 generation 与相应领域变更同事务；批次异常回滚覆盖全部命令。 |
| F-02：CLI 绝对路径输出 | PASS | 提示 | 成功和错误输出均递归清理 Windows/POSIX/UNC/file URI 绝对路径；备份验证、backup、migrate 的已有路径字段被缩为安全 basename。 |
| 批事务失败回滚测试 | PASS | 提示 | 新增合成异常用例确认领域数据、事件、dedup/generation 与 migration_runs 一起回滚；备份保留为人工回退副本。 |
| 审批/查询/撤权/摘要与证据回归 | PASS | 提示 | 原有权威查询复验保持；另增加 Candidate/Evidence 完整性复核；批准仍绑定当前 revision 与内容摘要，撤权阻断资格。 |
| schema_meta 缺失处理 | PASS | 提示 | 仅空的新库允许初始化；已有非空 DB 缺少 schema_meta 时拒绝，不补建或重置成合法空库。 |
| 真实模型/内容/外部采集/R3–R5 | NOT_RUN | 提示 | 不属于本次定向复验，未进行外呼或接触生产数据。 |

## 证据与说明

### F-01：已关闭

- `novel_material_library/migration.py:1919–1922`：备份在应用写入前创建并验证；失败直接返回，不执行领域导入。
- `migration.py:1960–1990`：迁移把 precheck、`_apply_plan` 全部 source/grant/version/candidate/card/draft 导入、旧根应用后签名复验及 migration metadata 组装放在同一 `with repo.transaction()` 中。`migration.py:1995–2000` 对 Repository 错误、迁移拒绝与意外异常均走 `transaction_rolled_back=True`。
- `migration.py:1743–1759`：migration_runs 通过当前事务连接直接插入；不另开或提交事务。
- `sqlite_source.py:404–493`：外层事务在无活动事务时执行一次 `BEGIN IMMEDIATE`，正常退出时一次 COMMIT，异常时 rollback；嵌套事务用内部生成的 savepoint 名称。
- `sqlite_source.py:497–568`：领域写方法在受管事务内使用命令 savepoint，不提交外层批事务；同一事务内处理 idempotency key、请求摘要、事件、dedup 结果和 schema generation。命令失败回滚自身 savepoint；若错误向外传播，批事务整体回滚。
- `migration.py:1863–1880`：失败报告将已标记 imported 项改成 rolled_back、pending 改成 not_processed；保留预迁移备份供显式运维回退，不自动 restore。
- 独立测试证据：`tests/test_core_repository.py:959–1059` 覆盖批提交、跨连接提交可见性、异常整批回滚、幂等重放、事件/generation、一条命令失败的 savepoint 隔离与嵌套事务。`tests/test_migration_backup.py:801–825` 注入 `create_candidate` 异常并确认迁移前 DB 计数/来源/版本/迁移记录不变、失败状态为 `rolled_back`、备份仍可验证。

属性说明：代码事务边界和合成异常回滚有静态与测试证据。真实进程终止/硬崩溃/断电没有注入；其原子恢复保证依赖 SQLite 事务语义，不声称已通过运行级崩溃演练。

### F-02：已关闭

- `novel_material_library/nml_cli.py:133–177`：识别盘符路径、UNC、POSIX 绝对路径和 file URI；递归遍历 dict/list/tuple，对匹配值改为安全 basename 或 `redacted`。错误输出也经 `_emit` 清理。
- `nml_cli.py:875–905`：成功 dispatch JSON 在 stdout 前经过 `_sanitize_output`；异常响应通过 `_emit` 同样清理。
- `novel_material_library/migration.py:1390–1444`：公共 backup/rollback metadata 去掉 output/path/restored/backup 路径字段；旧根在报告中仅保留根目录 basename。数据库内部 `migration_runs.backup_path` 仍保留操作者指定位置，未作为 CLI 报告路径输出。
- `tests/test_nml_cli.py:473–524` 覆盖迁移成功报告路径脱敏；`test_nml_cli.py:566–585` 真实 backup 和 backup-verify 路径输出只保留 basename，并断言输出不含临时目录。错误路径用例亦断言不回显目录/输入路径。

属性说明：通过 CLI 成功响应处理函数及已有测试断言确认；未将包含在用户提供的卡片正文中的文本路径视为 F-02 所指的系统路径字段。本复验没有额外扩展到任意业务内容清理规则。

## 重要回归

- `sqlite_source.py:331–376`：对既有库先检查 schema_meta；已有非空/有 schema 对象但缺 schema_meta 时抛 `SchemaMismatch`，新空库才运行 DDL 初始化。测试 `test_core_repository.py:1061–1100` 覆盖损坏非空库拒绝与新库初始化。
- `sqlite_source.py:819–850` 起的 `_verify_candidate_integrity` 被批准、读取、查询等关键路径调用；`_evaluate_approved`（约 1042 起）持续检查批准 revision 是当前 revision、批准摘要等于重算内容摘要，并检验 Candidate 完整性。审批入口 `approve`（约 1655 起）和撤销入口仍走 Repository 事务；`search_eligible`/`search_report`（约 1872 起）权威联查来源授权、版本和批准状态。独立测试套件 102 项通过。
- 本次无改动的备份底层仍通过 SQLite backup API；CLI 输出层脱敏发生在所有 command 成功/错误响应序列化边界。

## 残余与范围限制

- **NOT_RUN**：真实模型或 Agent 工具外发、真实小说内容/审核、生产 DB、外部采集、Atlas/编剧 Skill 集成及 R3–R5。
- **NOT_RUN**：逐语句硬崩溃/断电注入、真实并发审批/撤权/迁移 canary、Windows junction/mount/UNC/TOCTOU 实机验证；102 项测试及静态检查不能替代这些运行级证据。
- **NEEDS_REVIEW（冻结威胁边界）**：宿主 ACL 与同权限人员/进程可整体替换或回滚 DB/备份。候选按本地单用户可信宿主设计；此处未要求多租户 IAM 或签名服务。
- 本复验未联网、未调用模型、未访问生产或原 stonefish，未修改候选源码/提交。报告正文在回复中，未写 E: 报告文件。

## 最终结论

**独立安全复验通过（静态/范围内）**。F-01 单事务迁移与 F-02 路径脱敏均由代码及定向测试支持；当前指定的审批/摘要/证据、schema_meta、查询、撤权和批事务回归未发现新的阻断性风险。

任务完成
