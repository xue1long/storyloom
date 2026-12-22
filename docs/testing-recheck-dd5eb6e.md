# Storyloom V1.2 R1–R2 补完独立测试复验摘要 V1.0

- 日期：2026-12-22
- 验证对象：Storyloom 新架构候选 Commit `dd5eb6ee119d8f89a1bc977d1f9183ddc34e0c3f`（父提交 `ea6eb2b7900cde5848fa5b0405db265541731817`）
- 结论：**定向复验通过（工程/离线范围）**；G6（`doctor` 对同名弱化触发器定义的诊断）已关闭；F-01、F-02、F-03 与写门禁不回归；全量 unittest 164/164 通过；本轮未发现新阻断。

> 本摘要为公开脱敏版本，依据独立测试复验报告整理。全部证据为合成 fixture / 合成文本的离线工程证据，不代表真实模型、真实内容、人工审核、生产运行、外部采集或 R3–R5 通过。

## 复验范围与方式

- 一次性极简增量独立确认：只读候选源码与本轮增量 diff，另以独立探针脚本运行检查，并执行全量 unittest；候选只读，未修改、未提交、未推送；未联网、未调用模型/provider、未读写生产数据或真实素材库。
- 增量范围（相对 `ea6eb2b`）：`sqlite_source.py` 的 `doctor` 触发器定义诊断与 `test_sqlite_source_slice.py` 对应测试（2 文件 +175/-12）。
- 验证对象为源仓库候选 `dd5eb6e`；本独立仓库拆仓后另行运行全部测试，结果见 README 与提交记录。

## 结果汇总

| 项目 | 结果 | 摘要 |
|---|---|---|
| 开工/收工核对 | PASS | 候选 Commit 精确为 `dd5eb6ee119d8f89a1bc977d1f9183ddc34e0c3f`，工作区 clean，跟踪文件树哈希前后一致，候选全程只读 |
| G6 doctor / 触发器独立探针 | PASS 949/949 | 完整规范定义 3/3；名称/空白/大小写等价 40/40；metadata-only 兼容 10/10；14 种同名弱化变体 × 同连接/独立外部连接 896/896 |
| F-01/F-02/F-03 与写门禁探针 | PASS 181/181 | F-01 摘要篡改 fail-closed 68/68；F-02 删除/marker 降级 41/41；F-03 `save_pipeline_run` 报告路径校验 65/65；额外写门禁 7/7 |
| 全量 unittest（源候选） | PASS 164/164 | 退出码 0，`Ran 164 tests in 110.506s`，`OK`（含源仓库 legacy `test_nml.py` 37 项） |
| 候选保护与隔离清理 | PASS | 探针/日志仅写入隔离临时目录并已清理；未污染候选工作区 |

### G6（`doctor` 对同名弱化触发器定义的诊断）

- 7 个必需触发器：`events_no_update`、`events_no_delete`、`card_revisions_no_update`、`card_revisions_no_delete`、`source_ingest_meta_no_update`、`source_ingest_meta_no_delete`、`source_ingest_meta_no_replace`。
- 14 种同名弱化变体（`WHEN 0`、`RAISE(IGNORE)`、错误表、错误消息、`AFTER`、去掉 `WHEN` 等）在两种通道下（运行中 repository 同连接改写；独立外部连接改写并提交）均使 `doctor()` 返回 `ok=false` 且 `issues` 含 `schema_triggers`；重复调用结论一致。
- `doctor()` 只读、不修复：调用前后弱化触发器定义原样保留，逻辑转储、`db_generation` 与主库文件字节不变。
- 弱化触发器存在时，运行中 repository 的 12 个读写方法全部抛 `SchemaMismatch` 且无写入；以 `initialize=True/False` 新建/重开均 fail-closed；恢复原始精确触发器定义后重开成功、`doctor.ok=True`、查询正常。
- 完整规范定义以及名称/空白/大小写等价改写（按规范化契约）时 `doctor.ok=True, issues=[]`，查询、写入与实际触发器阻断功能均正常；真实 metadata-only 混合库兼容。

### F-01 / F-02 / F-03 与写门禁（不回归）

- F-01（锚点/正文摘要篡改 fail-closed，68/68）：锚点摘要、存储正文、锚点名称/索引篡改以及 `raw_retention=denied` 下锚点摘要篡改，查询、候选/卡片创建、修订、批准等路径均 fail-closed，`search_report` 被阻断，`doctor` 报告对应 issue，且篡改值不被自动修复。
- F-02（内容/锚点删除与 marker 降级，41/41）：同时删除 `source_contents` 与 `source_anchors`、仅删除全部锚点、混合 marker（metadata_only + 注入内容）均 fail-closed；marker 的 `DELETE`、普通重复 `INSERT`、`INSERT OR REPLACE`、`REPLACE INTO`、`UPDATE` 降级等均被触发器拒绝。
- F-03（`save_pipeline_run` 报告路径校验，65/65）：30 个路径拒绝用例（反斜杠/正斜杠 UNC、Windows 驱动器路径、POSIX 绝对路径、`file:` URI、嵌入/引号/嵌套字段等）均抛 `InvalidInput` 且错误消息不含路径敏感片段、未落库；合法 URL/相对路径/锚点数组等报告可保存并回读。
- 额外写门禁（7/7）：外部连接删除触发器后，`save_pipeline_run`、`register`、`revise_card` 均抛 `SchemaMismatch`，逻辑转储与 generation 不变；`doctor()` 报告 `schema_triggers` 且不修复。

## 未验证范围与 NEEDS_REVIEW

- NOT_RUN：真实模型/provider/外部 API/网络抓取；生产数据库/备份/真实素材库；真实内容采集、人工审核、发布与 R3–R5；性能/压力/长稳；非 Windows 或非 Python 3.14.3 / SQLite 3.50.4 环境；CLI/UI 端到端演练（仅 unittest 内既有 CLI 子进程测试）；旧库触发器自动迁移（代码无自动补建逻辑）。
- NEEDS_REVIEW：并发进程恰逢 schema DDL 的运行级竞态、逐语句硬崩溃/断电 canary、Windows junction/mount/UNC/TOCTOU 故障注入。
- 本轮未独立重跑“三个 marker trigger 逐一缺失”的完整打开/运行时 14 变体矩阵（属父候选既有验证；本轮以候选自带测试在全量 unittest 中回归，并对 `source_ingest_meta_no_replace` 缺失做 `doctor` 报告与 3 个写方法门禁抽测）。
- 本摘要仅提供工程/离线范围结论，不构成生产可用、真实内容质量或外部集成批准。
