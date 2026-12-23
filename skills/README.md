# StoryLoom 研究 Skills

每个目录中的 `SKILL.md` 是独立入口。可先调用[路由 Skill](storyloom-research-router/SKILL.md)，由它选择最小必要研究路径或转到现有 StoryLoom 接口。七份原始研究 Skill 按原始内容保存在对应的 `references/original-source.md`；每个研究入口要求研究前先读取其原件。来源、版本与 SHA-256 见 [原始资产清单](../docs/standards/研究资产清单.md)。

| Skill | 适用任务 | 状态 |
|---|---|---|
| [storyloom-research-router](storyloom-research-router/SKILL.md) | 路由研究/创意辅助请求，识别应使用现有 StoryLoom 接口的库操作 | 本仓库新增路由入口 |
| [novel-distillation](novel-distillation/SKILL.md) | 小说作品综合拆解、跨视角发现和六个专项路由 | 原件已归档；V0.1.0 候选 |
| [character-analysis-distillation](character-analysis-distillation/SKILL.md) | 人物深度分析、关系/弧光研究、人物机制蒸馏 | 原件已归档 |
| [story-idea-core-distillation](story-idea-core-distillation/SKILL.md) | 创意假设、故事内核、主题问题及机制蒸馏 | 原件已归档 |
| [story-structure-narrative-distillation](story-structure-narrative-distillation/SKILL.md) | 情节因果、结构、时间/视角和信息控制研究 | 原件已归档 |
| [scene-dramatic-expression-distillation](scene-dramatic-expression-distillation/SKILL.md) | 场景行动、对白、情绪、物件及戏剧表达研究 | 原件已归档 |
| [world-organization-distillation](world-organization-distillation/SKILL.md) | 世界规则、资源、组织权力及运行机制研究 | 原件已归档 |
| [subject-domain-fact-research](subject-domain-fact-research/SKILL.md) | 历史、文化、职业、科学等现实事实研究 | 原件已归档 |

七个研究 Skill 是研究任务入口，storyloom-research-router 是按需选择它们的入口；它们都不是新的数据库结构。M01–M16 是研究视角；六份专项规范指导更深入的研究和素材卡设计。正式入库仍使用 StoryLoom 现有 Candidate、MaterialCard、证据、版本、审批与查询路径。规范正文及兼容性说明见 [docs/standards](../docs/standards/)。
