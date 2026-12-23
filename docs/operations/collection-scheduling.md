# 在 Windows 上定时运行 StoryLoom 采集

`scripts/collection_sync_once.ps1` 调用一次 `collection sync` 后退出。仓库没有安装、注册或启用计划任务，示例采集配置保持禁用。先用 dry-run 检查候选范围，再在真实来源的访问、加工、留存、频率和费用获得明确授权后，手动完成小批次验证。小批次通过后，经用户批准才启用计划任务。

## 运行账户和配置

- 使用专用低权限账户。该账户需要读取仓库、Python 和采集配置，写入已初始化的 StoryLoom SQLite 库及其所在目录，并写入用于记录日志的目录。优先把数据库置于本机磁盘，确保计划账户与手动运维使用同一份权威库。使用明确版本的 `python.exe` 和完整路径。
- 从 `config/collection.example.json` 创建受本机访问权限保护的配置。核定来源的审批、允许访问的域名和路径、提供方额度、单条响应大小、超时和有限重试。`-ConfigPath` 始终指向这份配置。若选用 Tavily，由运维在计划任务账户的运行环境中提供 `TAVILY_API_KEY`，任务参数、配置示例和日志中均不记录密钥。
- 先使用计划任务同一账户，从仓库根目录执行以下命令。替换示例中的绝对路径。预览使用只读数据库连接，查看 `result.planned`、`result.eligible`、`result.blocked`、`result.proposal_ids` 和 `result.network_calls`（应为 `0`）。预览仅验证候选范围。真实来源可达性、配置和额度还需按获准范围验证。

```powershell
& .\scripts\collection_sync_once.ps1 `
  -PythonExe 'C:\Apps\Python\python.exe' `
  -DatabasePath 'D:\StoryLoom Data\storyloom.sqlite' `
  -ConfigPath 'D:\StoryLoom Data\collection.local.json' `
  -DueAfterSeconds 86400 -MaxItems 10 -DryRun
```

`-DueAfterSeconds` 是自上次检查水位起算的最短等待秒数，默认 `86400`，接受 `0` 到 `2147483647`。`0` 允许已有水位的来源再次进入本轮候选，使用前需确认获准频率。`-MaxItems` 默认 `10`，接受 `1` 到 `50`，只限制每轮处理的候选数。水位间隔与 Windows 的任务触发频率均需设置。服务层按 300 秒的单轮软预算在条目之间判断是否停止，已开始的条目仍受提供方自身的超时、体量和重试限制。

## 手动配置任务计划程序

1. 打开 Windows「任务计划程序」，选择「创建任务」。在「常规」中使用前述账户，避免勾选「使用最高权限运行」。暂用禁用的触发器，审核所有设置后再启用。
2. 在「触发器」中新建每日一次的触发器，例如主机本地时间 `03:00`。记录所用时区和期望的夏令时行为。若需要固定 UTC 时间，使用同步时区选项，并核对任务显示的下次运行时间。初次设置时取消勾选触发器的「已启用」。
3. 在「操作」中新建「启动程序」。程序填写 Windows PowerShell 的完整路径，例如 `C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe`。将「起始于」填写为仓库根目录，例如 `D:\StoryLoom`。在「添加参数」中填写一行并替换示例路径。预建任务账户可写的日志目录，遵守主机现有的脚本执行策略。

   ```text
   -NoLogo -NoProfile -NonInteractive -File "D:\StoryLoom\scripts\collection_sync_once.ps1" -PythonExe "C:\Apps\Python\python.exe" -DatabasePath "D:\StoryLoom Data\storyloom.sqlite" -ConfigPath "D:\StoryLoom Data\collection.local.json" -LogDirectory "D:\StoryLoom Logs" -DueAfterSeconds 86400 -MaxItems 10
   ```

4. 在「设置」中，将「如果任务已在运行」设为「不启动新实例」。关闭失败后自动重启和错过后立即补跑。按已配置的请求超时和重试预留条目收尾时间，可将「任务运行时间超过以下时长则停止」初设为 15 分钟，并根据小批次实测调整。每个库只配置一条写入任务。安排手动写入前先停用触发器，并确认已有实例结束。程序仍会使用数据库采集锁，锁的租约会过期。
5. 经批准后再启用触发器。核对首次运行的账户、实际触发时间、日志、退出结果及后续水位。暂停时在任务库中右键选择「禁用」，防止再次触发。已经开始的实例通常应等待收尾。若必须立即中断，到同一菜单选择「结束」，随后检查任务状态和数据库运行报告，再决定何时恢复。
6. 恢复时先确认上次实例已结束，且权限、额度及未确认的写入已核实。在任务属性的「触发器」中编辑目标触发器，勾选「已启用」并保存。若任务本身已禁用，在任务库中右键选择「启用」。刷新任务列表，核对「下次运行时间」与计划的主机时区和频率。下一次触发后检查任务历史、新日志、退出结果和水位。

## 日志、退出和恢复

- `-LogDirectory` 可选。设置后，脚本先创建独立的 `sync-<ID>.jsonl` 并写入运行 ID、UTC 开始时间和预览标记。创建或写入首行失败时，脚本以 `2` 退出，采集 CLI 尚未启动。CLI 结束后，脚本追加退出码和 CLI 的 JSON 输出（如有）。即使采集成功，日志仍可能追加失败。此时脚本向 stderr 报告错误并保留原退出码，检查任务历史和库中条目报告后再决定是否重跑。仅有首行表示完成结果未写入日志。预览也可选择保存日志。按主机策略限制日志访问并定期清理。SQLite 中已记录的条目报告可通过同一个库的 `collection runs` 和 `collection run <ID>` 查看。条目运行 ID 由本轮 ID 加索引组成。
- 「上次运行结果」和任务历史用于检查启动和进程退出。脚本原样返回 CLI 的退出码。只要 CLI 正常返回同步结果，退出码就可能为 `0`，包括 `result.status` 为 `blocked`、`partial` 或 `failed` 的情况。检查 `result.reason` 和 `result.results[*].reason`。出现 `sync_locked` 时，本轮未处理的数量为 `result.planned`。出现 `budget_exhausted` 时，`result.planned - result.results.length` 是预算标记后未列入结果的条目数，另有一条预算标记对应的条目也未启动。
- 额度不足、锁冲突或中断后，先检查日志和水位。未开始的条目留待后续符合条件的正常运行。暂停任务可用于核实权限、费用或未确认的写入结果。恢复后继续沿用数据库审批、锁、增量水位和额度门禁。
- AT-20 的真实宿主重叠、停止与恢复需在目标宿主验证。AT-23 需按许可范围实际完成小批次外部验证。
