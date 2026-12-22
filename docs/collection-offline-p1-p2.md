# Storyloom 采集适配器 P1–P2（全离线）说明

- 日期：2026-12-22
- 项目：叙事织库 / Storyloom（独立仓库）
- 状态：实现完成，待独立测试/安全复验；未推送、未合并 main
- 范围：按主人确认的方案 P1–P2（全离线）恢复旧 `nml.py` 的 P2/Firecrawl 适配器；P3 真实联网另行授权

## 1. 目标与边界

- 复用旧 `nml.py` 的采集适配层语义：Firecrawl FX1（local-only `/v2/scrape`）、Tavily discover/extract、`direct_origin_fetch`、`manual_import`、显式 `approve-source → collect` 流程。
- 不恢复旧 JSON 文件库权威、旧 `extract/distill/approve/search` 与旧 `nml.py` 入口；采集状态与结果统一进入 Storyloom 的 SQLite 单一事务权威库。
- 默认全部禁用；测试通过注入 transport 离线执行，不访问真实网络/模型/生产数据。
- 不在范围：FX2+（Map/Search/Batch/Crawl、增量、调度、Cloud）、真实模型/内容/人工审核、R3–R5。

## 2. 模块

- `storyloom/collection/config.py`：统一配置加载；默认本地路径 `config/collection.local.json`（不存在则全禁用默认）；环境变量 `STORYLOOM_COLLECTION_CONFIG` 可覆盖路径。
- `storyloom/collection/firecrawl.py`：FX1 配置/目标 URL/响应校验、重试与安全失败分类、`firecrawl_fetch(..., transport=...)`；仅 loopback local-only 端点，拒绝 Cloud/非 local 响应/重定向/截断/导航内容。
- `storyloom/collection/direct_origin.py`：URL/私网/回环/IP 字面量校验、无重定向抓取、HTML 转文本；允许域名列表为空则拒绝全部。
- `storyloom/collection/tavily.py`：Tavily `search`/`extract`，仅显式启用且提供 `TAVILY_API_KEY` 时调用；输出仅提案元数据或已批准 URL 的提取正文。
- `storyloom/collection/service.py`：`discover` / `approve_source` / `collect` 编排；额度门禁、失败重审批、安全运行报告；采集成功经 `SourceRepository.ingest_text` 入库。
- `storyloom/sqlite_source.py`：schema v5 新增 `collection_proposals`、`collection_approvals`、`collection_runs`、`provider_usage`；Repository 采集 API；v4→v5 单事务升级。
- `storyloom/nml_cli.py`：`collection discover|proposals|proposal|approval|approve-source|collect|runs|run` 子命令。

## 3. 流程与不变量

1. `collection discover --query ... [--dry-run]`：Tavily 搜索只保存提案元数据（title/URL/snippet/domain/score），不抓正文、不自动批准；`--dry-run` 零网络、零写入。
2. `collection approve-source <proposal> --path ... --access ... --processing ... --raw-retention ... --rights-basis ... --reviewer ... --key ...`：显式权限与权利依据审批；同一事务内登记/激活 source 与本地 grant，并递增 approval revision。
3. `collection collect <proposal> [--dry-run] [--input PATH] --key ...`：只按已批准 path 与精确 URL 执行；正文经 `ingest_text` 规范化/锚点入库（`raw_retention=denied` 不保存原文）。
4. 采集失败：审批状态转 `reapproval_required` 并记录安全 `failure_reason` 与失败 run；不自动切换 path、不产生半个来源版本；改路径必须重新审批。
5. `collection_runs` 报告经安全校验并绑定 `report_sha256`；读取时复验摘要/字段，篡改 fail-closed；报告不含正文、密钥、宿主绝对路径。
6. `provider_usage` 记录 Tavily 月度额度；请求前检查额度上限。

## 4. 配置与门禁

示例：`config/collection.example.json`（全部 `enabled=false`、空 allowlist）；本地 `config/collection.local.json` 已加入 `.gitignore`，不提交。`TAVILY_API_KEY` 仅从环境变量读取，不落盘、不进日志/报告。

## 5. CLI 摘要

```text
collection discover --query Q [--dry-run] [--run-id ID] [--key K] [--config PATH]
collection proposals
collection proposal PROPOSAL_ID
collection approval PROPOSAL_ID
collection approve-source PROPOSAL_ID --path <4 paths> --access ... --processing ... --raw-retention ... --rights-basis ... --reviewer ... [--run-id ID] --key K
collection collect PROPOSAL_ID [--dry-run] [--input PATH] [--run-id ID] [--key K] [--config PATH]
collection runs [--proposal-id ID]
collection run RUN_ID
```

只读命令与 `--dry-run` 使用只读连接，缺库返回 `not_found` 且不建库；写命令需要 `--key`。

## 6. 测试与验证

- 全量：`python -B -m unittest discover -s storyloom/tests -p "test_*.py"` → 220 tests OK（2026-12-22；127 项既有 + 93 项新增采集适配器/Repository/service+CLI 离线测试）。
- 采集测试全部使用合成输入与注入 transport，不访问真实网络。
- 独立测试部/安全部复验对 `feat/collection-p1-p2` 候选提交另行记录；在通过前不合并 main、不推送。

## 7. 未验证/待授权（NOT_RUN / OPEN）

- P3 真实联网采集：Firecrawl Local 实机、Tavily 实网请求、direct_origin 外网抓取（需另行授权与证据）。
- Firecrawl Local DNS guard/抓包证据、AGPL-3.0 与来源许可条款（需主人/法务确认）。
- 真实模型/内容/人工审核/生产数据、R3–R5、FX2+。
