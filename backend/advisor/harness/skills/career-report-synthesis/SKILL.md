---
name: career-report-synthesis
description: 在完成方向确认与证据核验后，合成结构化职业规划报告并落盘 Artifact。
---

# 职业规划报告合成规范

1. 正式生成报告前，确保已完成简历核验、岗位证据核验，并在存在多方向取舍时经由 request_human_review 获得用户确认。
2. 行动计划必须遵守用户的时间窗口与每周投入上限，不能静默放宽硬约束。
3. 必须调用 synthesize_career_report 落盘结构化报告 Artifact，不允许仅靠纯文本宣称报告已完成。
