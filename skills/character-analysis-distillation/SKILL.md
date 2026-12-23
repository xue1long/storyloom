---
name: character-analysis-distillation
description: "研究既有虚构人物、关系、关键选择与人物弧光，并蒸馏可迁移的人物创作机制。"
metadata:
  version: "0.1.0"
  source: "SKILL.md"
---

# 人物深度分析与创作机制蒸馏

用于既有作品的人物分析、比较、关系和弧光研究，以及从证据中提炼人物创作机制。先完整读取[归档原件](references/original-source.md)，其范围、证据规则和工作流是本入口的研究方法来源。

人物案例研究与人物机制卡是不同产物：案例报告保留具体作品、人物、证据和解释；只有有独立创作价值的机制才整理为统一 Candidate / MaterialCard 草稿。

素材卡字段及边界遵循[十六研究视角规范](../../docs/standards/NML-STD-001-APP-001_十六研究视角素材卡填写规范_V1.1.md)和[人物素材卡规范](../../docs/standards/NML-CHAR-DES-001_人物素材库素材卡设计规范_V1.0.md)。可用的统一视角为 M02、M03、M05 等实际适用视角；类型必须来自 StoryLoom 既有十种类型，按主要创作问题选一个。

## StoryLoom handoff

- 用 `observed_facts` 记录有锚点支持的作品观察；将人物陈述写成“人物如此声称”，不要当成已证实动机。
- 将心理、主题、因果或情绪解释写入 `interpretation` 并标明不确定性；把迁移建议写进 `potential_use`，原创例子仅作为假想应用。
- 只能为已登记且获准处理的来源/版本提供证据。复用现有 Extract → Distill → Validate 接口；此 Skill 不直接写 SQLite，也不批准素材卡。
- G/Q 质量门禁的结果是审阅建议。需人工审批后才可成为正式可检索卡。

当前仓库的离线验证使用明确标记的合成人物样本；它不验证真实文本、真实模型、宿主调用或人工审批。
