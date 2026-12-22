# Storyloom V1.2 R1–R2 补完独立安全复验摘要 V1.0

- 日期：2026-12-22
- 验证对象：Storyloom 新架构候选 Commit `dd5eb6ee119d8f89a1bc977d1f9183ddc34e0c3f`（父提交 `ea6eb2b7900cde5848fa5b0405db265541731817`）
- 结论：**独立安全复验通过（静态/范围内）**；G6 诊断缺口已关闭，运行时保护未削弱。

> 本摘要为公开脱敏版本，依据安全部最终复验报告整理；原报告在内部归档，结论未改动。

## 复验范围

- 仅复核 `ea6eb2b..dd5eb6e` 对 `doctor` 触发器定义诊断的改动及运行时门禁回归；安全部在独立验证副本上只读检查并独立执行全量测试：`python -B -m unittest discover -s novel_material_library/tests -p "test_*.py"` → `Ran 164 tests ... OK`。测试中 argparse usage 与 HTTPError ResourceWarning 属既有预期错误/mock 场景；未访问真实网络。
- 验证对象为源仓库候选 `dd5eb6e`；本独立仓库拆仓后另行运行全部测试，结果见 README 与提交记录。

## 复验结果

| 项目 | 状态 | 结论摘要 |
|---|---|---|
| Doctor 对缺失/弱化 trigger 诊断 | PASS | `doctor()` 复用 `_validate_required_triggers()`，以规范化定义校验必需触发器，捕获 `SchemaMismatch` 报告 `schema_triggers`；覆盖同连接及外部连接改写、多种弱化形式，报错时 generation 与 marker 不变。 |
| 等价合法定义不误报 | PASS | 规范化仅处理空白、标点周围空白与大小写；大小写/换行重建的等价定义下 `doctor` 正常、查询可用。 |
| Doctor 只读、不自动修复 | PASS | 弱化触发器场景下调用前后 `sqlite_master` 定义一致，generation 不变；`doctor` 只报告 issue，不重建触发器。 |
| Repository 初始化及运行时门禁 | PASS | `_validate_required_triggers` 的名称与定义检查未削弱；初始化全量校验，`_snapshot` 与 `_execute` 复核 marker 触发器；缺失/弱化时读写抛 `SchemaMismatch`。 |
| Marker、manifest、审批/查询不变量 | PASS | 本次增量仅改规范化比较与 `doctor` 调用；marker 保护与 ingest manifest 不变量未改；全量 164 项测试通过。 |
| 真实内容/模型/生产/外部系统 | NOT_RUN | 不在本轮范围，未联网或调用模型。 |
| 并发 DDL/硬崩溃/Windows junction 等 | NEEDS_REVIEW | 本轮未做运行级竞态、崩溃或平台特殊路径验证。 |

## 威胁模型与边界

- 威胁模型（冻结）：本地单用户、可信宿主；宿主通过目录 ACL/运行方式限制模型或普通消费者改写数据库、备份与可执行文件。
- 明确非目标/未验证：同权限 OS 主体整体替换或回滚 DB/备份；UNC/网络共享、Windows junction/reparse point 与 TOCTOU 实机验证；硬件/断电故障；真实模型/内容/人工审核/生产/外部采集/R3–R5；运行级崩溃与并发 canary。
- 本摘要仅代表上述冻结范围内的静态/测试复验结论，不构成真实内容、生产运行或外部集成的安全批准。
