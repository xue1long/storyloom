---
name: novel-distillation
description: "综合研究既有小说、短故事、剧本等叙事作品，筛查 M01–M16 研究视角、路由六个专项并蒸馏可迁移机制。"
metadata:
  version: "0.1.0"
  source: "SKILL(6).md"
  source-status: "新增研究 Skill 候选；不是找回的历史原件"
---

# 小说综合拆解与知识蒸馏

用于整部作品、章节或批量素材的综合拆解，以及跨研究视角的候选发现、专项路由、去重和复核。先读取[归档原件](references/original-source.md)，其 S01–S08 工作流与输出契约是本 Skill 的研究方法来源。

按任务选择 SCAN、DEEP、DISTILL 或 REVIEW，不要求每次覆盖全部 M01–M16。综合研究关注 M01–M15 的适用覆盖并由 M16 归纳；局部任务可直接调用人物、创意、结构、场景、世界观或领域知识专项。

遵循[上位 NML-STD-001 V1.0](../../docs/standards/NML-STD-001_小说作品多维度拆解与知识蒸馏标准_V1.0.md)、[十六研究视角规范](../../docs/standards/NML-STD-001-APP-001_十六研究视角素材卡填写规范_V1.1.md)及[六份专项素材卡规范](../../docs/standards/)。每张卡使用一个主要视角和一个现有合法 type；M16 不增加 type。案例报告可保留事件索引、人物表、研究字段和跨视角关系，只有筛选后的候选进入统一 Candidate / MaterialCard。

专项入口：[人物](../character-analysis-distillation/SKILL.md)、[创意与故事内核](../story-idea-core-distillation/SKILL.md)、[故事结构与叙事机制](../story-structure-narrative-distillation/SKILL.md)、[场景与戏剧表达](../scene-dramatic-expression-distillation/SKILL.md)、[世界观与组织运行](../world-organization-distillation/SKILL.md)、[题材事实与领域知识](../subject-domain-fact-research/SKILL.md)。

## StoryLoom handoff

- 来源、版本、授权和锚点必须来自真实登记/获准上下文；不得补造 ID、EvidenceRef 或审核记录。
- 区分作品观察、解释、未决假设和原创迁移；domain_knowledge 需要独立现实来源。
- 复用现有 Extract → Distill → Validate、质量门禁、SQLite 和审批路径。Skill 不直接写库或批准。
- 当前自动 pipeline 以单一 SourceVersion 为上下文；无法逐条保留证据身份的跨来源综合留在研究稿/待核稿中。
- 门禁和分析质量建议不等于人工审批；没有宿主运行证据时不宣称 Skill 已由宿主成功调用。
