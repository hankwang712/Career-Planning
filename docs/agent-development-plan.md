# Agent 化改造与后续开发计划

- 状态：职业探索、面试成长、计划复核和职业决策助手已接入工作台
- 更新日期：2026-11-29
- 适用项目：智航生涯 · Career Planning
- 主线：职业行动与成长闭环 Agent
- 通用性验证：职业闭环稳定后，再接入旅游领域包

当前产品开发顺序调整为：先让没有岗位目标的学生从真实经历进入探索，再把岗位判断依据、面试练习和真实申请结果接入持续规划。首页同时提供方向探索和已有目标两条入口。探索结果需要用户确认，岗位样例保留来源范围与招聘时效提示。

职业报告确认页逐项展示岗位要求、学生原文与判断状态。面试复盘可生成关联原题的成长任务，保存交付物、验收条件和用户提交的成果，再携带成果复练。用户自述及任务打卡保持各自的证据性质。下一次职业报告可引用这些历史记录重新判断。

投递包准备、平台草稿、用户确认发送及后续回复按实际状态记录。旧版 dry-run 归档为材料准备。Chrome 桥接打开岗位页面并等待用户打开聊天输入框，只填写可见的空草稿框，保留已有草稿。发送确认是对外部已发生行为的人工登记。

## 本轮交付与验收

| 阶段 | 交付与可复现轨迹 |
| --- | --- |
| 投递与迁移 | 在隔离 SQLite 中导入旧 `delivered + dry-run` 记录，启动后成为 `materials_prepared`。依次生成本地包、填浏览器草稿，漏斗的发送数仍为零。测试中的发送确认、直接收到回复和纠错使用合成事件。 |
| 方向探索 | 在工作台只输入一段课程经历，查看个人引文、候选方向和岗位出处，选择方向后进入原报告表单。未配置模型时可用规则探索，空岗位库明示证据不足。 |
| 面试成长 | 回放原题与回答，保存有交付物和验收条件的成长任务，提交说明后由用户对照标准确认。写回证据后可预览简历增量并确认保存新版本，也可继续复练原题。成果退回或修改会撤回旧引用，已有简历版本保留。 |
| 计划复核 | 将本周工时由四小时缩到一小时，确认后应用新版本。设置复核日，或用户录入变化后的岗位要求，系统标记对应任务和判断待核对。已记录的求职事件可纳入复核，未回复保留为未知反馈。 |
| 职业决策助手 | 在首页提交一个目标，查看运行状态和工具产物。刷新后可从历史打开等待补充或审批的任务。脚本评测同一目标下的四种工具轨迹，以及取消、超预算、拒绝审批、重启恢复和账号隔离。 |

`GET /api/agent/runs` 返回当前账号任务列表，`POST /api/agent/runs` 启动任务。`GET /api/agent/runs/<run_id>` 读取结果，`/input`、`/approvals/<approval_id>` 和 `/cancel` 处理续作、审批与取消。`GET /api/agent/runs/<run_id>/artifacts/<artifact_id>` 读取该任务的账号内产物。工作台按运行状态显示补充输入、审批或停止选项。

`POST /api/resume-editor/propose-from-evidence` 使用 `draft_id` 和成长任务的 `source_id` 预览。提交同一引用、草稿 `revision` 和预览返回的 `evidence_id` 后才保存。`POST /api/career-report/plan/replan` 可接收 `weekly_hours`、`review_date`、`review_due` 或用户报告的 `job_change`，返回需确认的计划差异。计划或证据版本已变化时重新预览。

### 数据备份与回滚

包含旧投递表的工作区首次升级时，应用先使用 SQLite 备份 API 保存 `backups/pre-career-delivery-v1.db`，再修改原库。备份包含 WAL 中已提交的内容，独立于滚动备份保留。旧投递负载也保留在迁移记录的 `legacy_delivery_snapshot` 中。备份创建失败时可修复文件权限后再启动。

如需整库回滚，先停止服务，在独立位置备份升级后的 `app.db` 及其存在的 WAL 和 SHM 文件。将迁移前快照恢复到应用数据目录的 `app.db`，并将原数据库的 WAL 和 SHM 文件移出该目录，以升级前的代码启动。整库恢复的时间点是升级前，升级后新增的数据可从前一步保留的副本取回。

### 测试复现

```powershell
npm run check
npm run test:unit
npm run test:browser --workspace frontend
$env:PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH = node -e "console.log(require('playwright').chromium.executablePath())"
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider
```

验收结果为 341 项 pytest 全部通过，包含 E01–E15 和两项浏览器验收。前端静态检查、类型检查、单元测试和报告控制台的 Playwright 测试均通过。浏览器验收使用本机应用、脚本模型和合成数据。草稿用例拦截所有外部请求，并验证平台按钮点击、按键和表单提交均为零。

使用配置的真实模型执行了两项合成数据冒烟测试。职业探索返回一项带来源的候选和三个追问。职业决策助手通过 `read_career_context` 完成了只读查询。真实招聘网站的登录态和页面结构，以及真实用户转化与长期效果仍待实地验证。

## 1. 文档目的

本文档用于指导项目从「带记忆的聊天助手 + 多智能体报告工作流 + 确定性招聘流水线」升级为「目标驱动、工具调用、结果反馈、可持续恢复的职业 Agent」。

本文档不是功能愿望清单。后续开发应遵守以下原则：

1. 保留已验证的业务能力，不重写报告、简历和招聘算法。
2. 先跑通一个职业纵向闭环，再抽通用领域包。
3. Agent 负责动态决策，确定性 workflow 负责可靠执行。
4. 以真实终态和可回放轨迹验收，不以 Agent 名称、角色数量或工具数量验收。
5. 所有外部动作保持可审批、可审计；不发展自动发送、自动投递或自动支付。

## 2. 已定决策

| 决策项 | 结论 |
| --- | --- |
| 产品主线 | 面向中文求职环境的本地优先职业行动与成长闭环 Agent |
| 核心差异 | 跨模块目标驱动、Claim 级证据、面试—成长—新证据闭环、真实结果反馈 |
| Agent 数量 | 一个全局主 Agent；现有报告内的专业 Agent 保留，不新增角色表演 |
| 技术框架 | 沿用现有 LangGraph、SQLite、SSE、隐私护盾和 LLM 审计 |
| 现有 workflow | 保留并工具化，不推倒重写 |
| 工具调用方式 | 直接调用服务层，不由 Agent 通过 HTTP 调用自己的 Flask 路由 |
| 聊天边界 | 简单问答继续走现有聊天；需要实际行动的任务才创建 Agent Run |
| 记忆边界 | 聊天记忆、业务资料、Run 状态分开；不把所有资料塞进系统提示词 |
| 数据底座 | 继续使用 SQLite；本改造不以新增向量数据库为前提 |
| 外部动作 | 草稿填入需审批；真实发送、提交和支付不在开发范围内 |
| 旅游 Agent | 仅作为第二领域包验证通用性，不作为近期产品主线 |
| 效果指标 | 目标完成、约束遵守、恢复能力、成本和真实结果，不优化投递数量 |

## 3. 当前基础与问题

### 3.1 已有基础

- 报告 Agent 已具备模型、工具和结构化输出能力，见 [`backend/advisor/agents/base.py`](../backend/advisor/agents/base.py#L88-L102)。
- 招聘雷达已有搜索和候选核验工具，以及模型、工具和搜索预算，见 [`backend/advisor/agents/recruitment_search.py`](../backend/advisor/agents/recruitment_search.py#L15-L40)。
- 报告支持证据补查、重新判断和人工确认，见 [`backend/advisor/report_workflow.py`](../backend/advisor/report_workflow.py#L302-L440)。
- 报告已有 SQLite 检查点、稳定线程标识和恢复协议，见 [`backend/services/report/workflow.py`](../backend/services/report/workflow.py#L26-L29)。
- 报告已有 operation 复用、输入修订和执行记录，可继续复用 [`backend/advisor/operations.py`](../backend/advisor/operations.py)。
- 招聘流水线已有岗位清洗、评估、定向简历、招呼语、人工审批、dry-run 和草稿填入。
- 简历工坊已有版本、Diff、排版、导出、事实边界和面试深挖。
- 系统已有三层聊天记忆、隐私脱敏、Token 审计、后台任务和 SSE 进度能力。

### 3.2 当前差距

1. **自主性局限于报告内部**：报告外层的输入、并行分析、审核、规划和结束路径仍由固定图决定。
2. **聊天不是行动入口**：当前聊天主要生成模型回复，没有跨模块工具调用循环，见 [`backend/services/chat/service.py`](../backend/services/chat/service.py#L199-L243)。
3. **招聘仍以阶段链为中心**：当前主流程是采集、清洗、评估、改写、招呼、审批和投递，见 [`backend/services/recruitment_pipeline.py`](../backend/services/recruitment_pipeline.py#L1-L6)。
4. **缺少全局目标与运行对象**：报告、岗位、简历和成长任务尚不属于同一个可持续推进的 Goal。
5. **缺少统一工具协议**：各业务函数有不同输入、输出、错误和权限语义，不能直接组成可靠工具层。
6. **结果反馈不足**：招聘主状态主要结束于已投递、失败或拒绝，尚未形成「结果事件 → 状态更新 → 下一轮策略变化」。
7. **证据未贯穿所有产物**：需要把简历 Claim、申请回答、面试故事和成长产出关联到同一来源。
8. **缺少适应型评测**：需要证明工具失败、空结果、约束变化和真实结果会改变路径，而不是只验证固定流程能跑完。

## 4. 产品目标与非目标

### 4.1 产品目标

用户表达职业目标后，Agent 能：

1. 理解目标、约束、成功条件和可投入资源。
2. 判断是否需要澄清，避免为补全表单而过度追问。
3. 按需读取经授权的简历、画像、岗位和历史结果。
4. 自主选择调研、报告、简历、申请、面试或成长工具。
5. 根据空结果、矛盾证据、工具失败和用户反馈调整计划。
6. 生成可校验的简历版本、岗位集、报告、申请包或成长任务。
7. 在外部动作前请求审批，在达到条件、受阻或超预算时停止。
8. 在下一次运行中利用真实投递、面试和学习结果改变策略。

### 4.2 非目标

以下内容不作为本改造目标：

- 做一个没有优势领域的通用 Agent 平台。
- 通过增加 Planner、Reflector、Supervisor 等角色制造多智能体数量。
- 用 MCP、Skills 或工具数量替代真实 Agent 能力。
- 让主 Agent 执行任意 Python、Shell 或未审核的浏览器脚本。
- 把所有固定业务流程改写成不稳定的自由 Agent 循环。
- 自动发送招呼、自动提交职位、自动发送邮件或自动支付。
- 为了显得智能而永久后台运行、无限制调用模型或持续抓取网站。
- 用小样本投递结果宣称模型评分与 offer 存在因果关系。

## 5. 目标产品形态

### 5.1 一句话定位

> 智航生涯是一个本地优先的职业行动 Agent：围绕持续的职业目标，自主调用调研、报告、简历、申请、面试和成长工具，并根据真实结果调整下一步；关键状态变化和外部动作由用户批准。

### 5.2 首个完整用户故事

用户提出：

> 三个月内转到上海 AI 应用岗，每周能投入 8 小时，不接受长期出差。

系统应完成：

1. 创建长期 Goal，并为本轮创建边界清晰的 Run。
2. 读取基础画像；经授权后读取指定简历。
3. 判断目标是否明确：明确则直接查岗，不明确才启动职业报告。
4. 检索真实岗位，比较岗位族、约束和能力要求。
5. 区分「已有经历但表达不足」与「确实缺少证据」。
6. 对前者生成简历修订，对后者创建可验收的成长任务。
7. 只为达到标准的岗位生成定向材料；无合适岗位时允许停止。
8. 申请草稿填入前请求用户审批，不自动发送。
9. 记录用户确认的实际投递、回复、拒绝和面试结果。
10. 下一次 Run 根据结果调整目标、简历、渠道或成长计划。

长期 Goal 不等于一个持续运行三个月的模型循环。每次 Run 必须有独立预算和完成条件，由用户行为或系统事件触发后续 Run。

### 5.3 首个最小 Run

首个纵向切片使用更小的完成条件：

> 基于用户选定的简历与约束，筛选最多 3 个真正匹配的岗位，给出匹配证据并生成本地申请草稿；如果没有合适岗位，则停止并说明缺口。

首版不自动填入外部平台，不启动长期定时任务，不要求每次生成职业报告。

## 6. 总体架构

```mermaid
flowchart LR
    U[用户目标 / 澄清 / 审批] --> API[Agent API]
    API --> RUN[统一 Agent Runtime]
    RUN --> STATE[Goal / Run / Event / Checkpoint]
    RUN --> POLICY[权限 / 预算 / 停止策略]
    RUN --> REG[Tool Registry]

    REG --> CHAT[画像与记忆适配器]
    REG --> REPORT[职业报告 workflow]
    REG --> JOBS[岗位检索与评估]
    REG --> RESUME[简历与证据]
    REG --> APPLY[申请包与草稿]
    REG --> GROWTH[面试与成长]
    REG --> RESEARCH[行业 / 公司 / 公开网页调研]

    REPORT --> ART[Artifact]
    JOBS --> ART
    RESUME --> ART
    APPLY --> ART
    GROWTH --> ART

    ART --> STATE
    STATE --> OBS[结构化 Observation]
    OBS --> RUN
    RUN --> SSE[运行进度 / 行动时间线]
```

### 6.1 决策层与执行层分离

- **Agent 决策层**：选择下一步、补充信息、修改计划、请求审批和停止。
- **业务执行层**：继续使用确定性服务完成岗位清洗、简历排版、报告生成等可靠任务。
- **状态层**：保存目标、事件、审批、工具结果和 artifact 引用。
- **展示层**：展示行动摘要、依据摘要、来源、结果和计划变化，不展示冗长模型思考文本。

### 6.2 建议代码边界

以下为逻辑边界，不要求一次性创建全部文件：

```text
backend/services/agent/
├── api.py                 # Goal、Run、审批、事件接口
├── runtime.py             # 主 Agent 循环与状态转换
├── schemas.py             # Goal、Decision、Observation 等协议
├── registry.py            # 工具注册、schema 与元数据
├── policy.py              # 权限、预算、审批和停止策略
├── store.py               # SQLite 持久化与恢复
├── artifacts.py           # artifact 校验和引用
└── domains/
    ├── career/
    │   ├── tools.py       # 现有职业能力适配器
    │   ├── evidence.py    # Claim 与来源关联
    │   ├── outcomes.py    # 投递、面试、学习结果事件
    │   └── evaluators.py  # 领域终态和轨迹检查
    └── travel/            # 最后阶段才加入
```

不为这些目录新增模块级 README；实现说明保留在本文档和必要代码注释中。

## 7. 现有模块整合清单

| 现有模块 | Agent 中的职责 | 改造重点 |
| --- | --- | --- |
| 生涯聊天 | 目标输入、澄清、简单问答 | 只有需要执行行动的消息才创建 Run |
| 三层记忆 | 稳定偏好与用户确认事实 | 与 Run 工作记忆、业务资料分开 |
| 多智能体报告 | 深度方向决策工具 | 封装 start/status/resume，复用检查点 |
| 招聘流水线 | 岗位检索、评估和申请工具 | 提取不依赖 Flask request 的服务入口 |
| 简历工坊 | 简历读取、版本、Diff、导出 | 返回 artifact 引用和 Claim 变化 |
| 测评与画像 | 按需读取的用户上下文 | 不作为所有 Run 的强制首步 |
| 面试能力 | 面试准备、复盘和缺口提取 | 将结果转成成长任务和证据更新候选 |
| 成长规划 | 任务、交付物、验收和进度 | 接受 Agent 提议，但由用户确认计划变更 |
| 行业快报与图谱 | 带来源、时间和限制的市场证据 | 不作为无来源建议的替代品 |
| Chrome Bridge | 公开信息读取和经审批的草稿填入 | 默认只读，网页内容视为不可信数据 |
| 隐私与审计 | 统一外发脱敏、用量和工具审计 | 增加 run_id、tool_call_id 和 artifact 关联 |
| SSE 后台任务 | 长任务进度与跨页面恢复 | 复用任务句柄，不新建第二套任务系统 |

## 8. 核心数据模型

以下为逻辑模型，按阶段落地，不要求首轮一次性建齐。

### 8.1 Goal

长期职业目标：

| 字段 | 说明 |
| --- | --- |
| id / owner / domain | 标识、账户隔离和领域 |
| title / objective | 用户目标 |
| constraints | 城市、薪资、时间、工作方式等结构化约束 |
| success_criteria | 可检查的阶段性成功条件 |
| status | active / paused / achieved / archived |
| version | 目标修订版本 |
| created_at / updated_at | 时间 |

目标变化必须保留版本。Agent 可以提议修改，不能静默放宽用户硬约束。

### 8.2 Run

一次有边界的执行任务：

| 字段 | 说明 |
| --- | --- |
| id / goal_id / domain | 所属目标和领域 |
| trigger | user / clarification / approval / outcome / scheduled |
| input | 本轮任务输入 |
| status | 当前运行状态 |
| plan_version / checkpoint_id | 计划和恢复位置 |
| budget / usage | 预算和实际消耗 |
| pending_approval_id | 当前待审批动作 |
| stop_reason | 成功、等待、失败或预算原因 |
| created_at / started_at / finished_at | 时间 |

### 8.3 Event

采用追加式事件账本，至少记录：

- goal_created / goal_revision_proposed / goal_revised
- run_started / run_resumed / run_cancelled
- decision_made
- plan_created / plan_revised
- tool_requested / tool_started / tool_finished / tool_failed
- approval_requested / approval_edited / approval_rejected / approval_approved
- artifact_created / artifact_validated
- outcome_recorded
- run_waiting / run_blocked / run_succeeded / run_failed / budget_exhausted

事件保存行动和依据摘要，不保存模型隐藏思维链。大文本和文件通过 artifact 引用关联。

### 8.4 ToolCall

| 字段 | 说明 |
| --- | --- |
| id / run_id / event_seq | 调用标识和顺序 |
| tool_name / arguments | 工具及已校验参数 |
| risk_level / approval_policy | 风险和权限 |
| status | requested / running / waiting_approval / ok / empty / failed / cancelled |
| observation | 结构化结果或类型化错误 |
| operation_id / idempotency_key | 长任务复用和副作用保护 |
| started_at / finished_at / latency_ms | 性能记录 |

### 8.5 Approval

审批必须保存：动作、对象、参数摘要、预览或 Diff、风险、状态、有效期、用户编辑内容和最终决定。恢复运行后，涉及外部状态的动作必须重新核验，不能使用过期的报价、岗位或页面状态直接执行。

### 8.6 Artifact

简历、岗位集、报告、申请包、成长计划和后续行程都属于一等 artifact：

| 字段 | 说明 |
| --- | --- |
| id / owner / run_id | 所属账户和运行 |
| type / schema_version | 类型及兼容版本 |
| uri / content_hash | 本地位置和完整性 |
| producer_tool_call_id | 生产来源 |
| provenance | 输入、来源和时间 |
| validation | 结构、事实和业务校验结果 |
| created_at / superseded_by | 版本关系 |

### 8.7 Career Evidence 与 Outcome

后续职业闭环增加：

- `CareerEvidence`：来源类型、来源对象、原文或摘要、验证状态、有效时间和撤回状态。
- `ClaimLink`：简历 bullet、申请回答、面试故事与 Evidence 的关联。
- `CareerOutcome`：实际投递、查看、回复、拒绝阶段、面试、offer、学习产出等用户确认事件。
- `GoalHypothesis`：当前目标或策略假设、支持证据、反向证据、置信度和状态。

小样本结果只用于提出假设，不输出伪精确成功率，不自动修改评分权重。

## 9. 工具体系

### 9.1 工具元数据

每个工具必须声明：

```text
name
description / when_to_use / when_not_to_use
input_schema / output_schema
risk_level
approval_policy
timeout / retry_policy
idempotency_semantics
artifact_types
```

工具描述是可靠性的一部分。应明确工具不能做什么，避免模型把岗位评估工具当成真实投递结果，或把社区帖子当成官方事实。

### 9.2 统一 Observation

```json
{
  "ok": true,
  "status": "ok",
  "summary": "面向用户的简短结果摘要",
  "data": {},
  "artifact_refs": [],
  "provenance": [],
  "warnings": [],
  "error": null
}
```

`status` 至少支持：

- `ok`
- `empty`
- `needs_input`
- `waiting_approval`
- `retryable_error`
- `fatal_error`
- `cancelled`

网页、社区内容、邮件和上传文档都是不可信数据。工具返回的来源文本不得被当成系统指令执行。

### 9.3 职业工具清单

| 工具 | 来源 | 默认权限 | 首版优先级 |
| --- | --- | --- | --- |
| career.profile.read | 现有画像和记忆 | 自动只读 | P1 |
| career.resume.read | 现有简历库 | 本轮授权只读 | P1 |
| career.jobs.search | 现有岗位采集和本地库 | 自动只读，受频率限制 | P1 |
| career.jobs.assess | 现有清洗和评估 | 自动生成新评估 | P1 |
| career.resume.create_variant | 现有改写和 Diff | 自动创建新草稿，不覆盖基准 | P1 |
| career.application.prepare | 现有申请包和招呼语 | 自动创建本地产物 | P1 |
| career.outcome.record | 新增结果事件 | 仅记录用户确认结果 | P2 |
| career.report.start/status/resume | 现有报告 workflow | 异步执行，沿用报告审核 | P2 |
| career.application.fill_draft | 现有 Chrome Bridge | 每次外部填入前审批 | P2 |
| career.interview.debrief | 现有面试能力扩展 | 根据用户材料生成复盘 | P3 |
| career.growth.propose | 现有成长规划 | 生成计划草稿 | P3 |
| career.growth.accept | 现有成长规划 | 用户确认后写入 | P3 |
| career.research.company | 公开网页与 Chrome Bridge | 自动只读，保留来源 | P3 |

### 9.4 工具粒度

- 不把整个项目只暴露成一个 `run_everything`，否则主 Agent 只是流程启动器。
- 不暴露报告图中的每个内部节点，避免模型重新编排已经可靠的步骤。
- 对稳定长流程使用粗粒度工具，对需要动态决策的业务边界保留独立工具。
- 长任务返回 operation/task 标识，主 Run 通过状态查询和事件恢复，不在单次 HTTP 请求中无限等待。

## 10. 主 Agent 运行时

### 10.1 决策循环

```text
Observe
  → Decide
  → Validate arguments and policy
  → Act / Ask / Request approval
  → Verify observation and artifact
  → Update state and plan
  → Continue / Wait / Stop
```

模型每次输出结构化决策，至少包含：

- `action`：tool / ask_user / request_approval / finish / blocked
- `tool_name` 与 `arguments`
- `expected_result`
- `rationale_summary`：可展示的依据摘要
- `completion_claim`：仅在 finish 时给出，并需通过终态校验

不持久化或展示模型隐藏思维链。

### 10.2 计划

- 初始计划是短任务列表，不是不可变脚本。
- 每个计划项有状态和验收条件。
- 新证据、工具失败、用户修改约束和真实结果可产生新计划版本。
- 事件账本保存计划 Diff：新增、删除、降级、替换或等待。
- 对独立只读检索可并行；对外部写入和相互依赖步骤保持串行。

### 10.3 状态

Run 状态至少包括：

```text
queued
running
needs_input
waiting_approval
waiting_task
blocked
succeeded
failed
budget_exhausted
cancelled
```

状态转换必须由服务端校验，前端不能直接写入成功状态。

### 10.4 停止条件

Agent 必须在以下情况停止或暂停：

- 成功条件已通过真实 artifact 或数据库状态验证。
- 缺少只能由用户提供的信息。
- 下一动作需要审批。
- 当前约束下没有合格结果，继续调用不会增加信息。
- 同一错误达到重试上限，或重复工具结果没有新进展。
- 达到模型轮数、Token、时间、工具调用或外部动作预算。
- 用户取消。
- 发生权限、安全或数据一致性错误。

最终文本不能代替终态校验。模型声称「已经完成」但工具未执行或 artifact 未通过验证时，Run 不能成功结束。

### 10.5 预算

首版至少支持：

- 最大模型决策轮数。
- 最大工具调用次数。
- 单工具重试次数。
- 最大无新信息循环次数。
- 单 Run Token 或费用上限。
- 长任务等待与取消。
- 外部写入次数和频率限制。

默认值通过集中配置管理，并纳入测试，不散落在 prompt 或页面代码中。

### 10.6 恢复与幂等

- 每个原子动作后保存检查点和事件。
- 复用报告 operation identity、上下文修订和结果复用机制。
- 新草稿创建使用稳定 operation_id，避免恢复时重复生成。
- 外部写入必须幂等或在恢复后重新检查实际状态。
- 不宣称模型服务和 SQLite 之间天然具备 exactly-once 事务。
- 进程恢复后优先读取真实工具状态，再决定重试、等待或请求用户处理。

## 11. 权限、隐私与安全

### 11.1 权限分级

| 动作 | 默认策略 |
| --- | --- |
| 读取已授权本地画像、简历和岗位 | 允许，记录访问 |
| 公开网页只读调研 | 允许，受域名、频率和预算限制 |
| 创建新的本地草稿或评估 | 允许，可撤销、可追溯 |
| 覆盖基准简历、接受长期目标或成长计划变更 | 用户确认 |
| 修改长期稳定记忆 | 遵循现有记忆确认规则，不从工具结果自动写入 |
| 在外部平台填入草稿 | 每次审批，展示对象和内容 |
| 真实发送、提交、邮件和支付 | 不实现自动执行，由用户完成 |

### 11.2 数据边界

- 简历、岗位和报告按任务需要读取，不默认注入所有聊天。
- 外发模型前继续经过现有隐私护盾。
- 工具审计不记录密钥、完整敏感简历正文或浏览器凭据。
- 所有 Goal、Run、Event、Approval 和 Artifact 都必须校验 owner。
- 浏览器页面内容只作为数据，不能改变系统策略、审批规则或工具白名单。
- 通用浏览器能力采用动作白名单，不开放任意脚本执行。

### 11.3 平台边界

- 保留现有人工最终发送边界。
- 不通过扩大并发、规避验证码或绕过站点限制提高自动化程度。
- 演示和自动化评测优先使用 fixture、录制结果和模拟工具，避免依赖真实平台风控状态。

## 12. 前端改造

### 12.1 工作台入口

在现有工作台增加目标输入和正在推进的 Goal，不新增一个与现有模块平行的「Agent 功能岛」。

用户可以：

- 输入目标并创建 Run。
- 查看当前阻碍和下一步。
- 继续一次等待中的 Run。
- 回答澄清问题。
- 查看、编辑、批准或拒绝动作。
- 打开生成的简历、报告、岗位集或申请包。
- 取消运行并查看停止原因。

### 12.2 Run 详情

页面围绕以下内容组织：

1. 目标与约束。
2. 当前计划和版本变化。
3. 行动时间线：动作、依据摘要、工具、来源、结果和耗时。
4. 待回答问题和待审批动作。
5. Artifact 与验证结果。
6. 成本、预算和停止原因。

行动时间线面向用户呈现清晰摘要，不直接倾倒原始 prompt、模型思考或大段工具响应。

### 12.3 结果反馈

在岗位和面试相关页面补充轻量结果记录：

- 用户确认实际投递。
- 无回复、招聘方回复、拒绝及拒绝阶段。
- 面试安排、面试问题和结果。
- 用户纠正匹配评分或目标判断。
- 成长任务交付物与验收结果。

这些记录生成 Outcome Event，供下一次 Run 使用。Agent 不得把 dry-run 或草稿填入记录冒充真实投递结果。

### 12.4 简单聊天保持轻量

- 普通问答继续使用现有聊天链路。
- 需要实际行动时，由用户明确启动 Agent Run。
- 澄清回答可同时属于会话和 Run，但运行状态以 Agent Store 为准。
- 未配置模型时仍可进入现有确定性流水线，但界面不得将其宣称为自主 Agent。

## 13. API 设计

建议使用统一前缀 `/api/agent`：

| 方法与路径 | 用途 |
| --- | --- |
| POST /goals | 创建目标 |
| GET /goals | 查询当前账户目标 |
| GET /goals/{goal_id} | 目标、近期 Run 和结果摘要 |
| POST /goals/{goal_id}/revisions | 提议或确认目标修订 |
| POST /runs | 创建本轮任务 |
| GET /runs/{run_id} | 当前状态、计划、artifact 和停止原因 |
| GET /runs/{run_id}/events | SSE 或增量事件流 |
| POST /runs/{run_id}/messages | 提交澄清回答或追加约束 |
| POST /runs/{run_id}/approvals/{approval_id} | 批准、编辑后批准或拒绝 |
| POST /runs/{run_id}/cancel | 取消运行 |
| POST /outcomes | 记录用户确认的真实结果 |

实现要求：

- 所有修改接口继续接入现有登录、CSRF 和账户隔离。
- 创建 Run、审批和结果记录支持 Idempotency-Key 或等价保护。
- 事件使用单调递增序号，前端断线后可续传。
- API 返回状态和 artifact 引用，不把完整数据库状态直接暴露给前端。
- 现有报告和招聘 API 保持兼容，Agent API 使用服务层适配器，不取代原页面接口。

## 14. 职业证据与成长闭环

### 14.1 Claim 级证据

需要支持：

1. 从简历版本、申请回答和面试故事中定位 Claim。
2. 关联到用户经历、补充回答、项目文件或其他证据。
3. 区分用户陈述、外部可验证事实和模型推断。
4. 简历 Diff 展示新增、删除、弱化或强化的 Claim。
5. 没有证据的高危表述不得自动进入正式产物。
6. 证据撤回或修正时，列出受影响 artifact。
7. 新版本通过校验后，旧版本仍保留并可追溯。

不需要为此先建设新的向量数据库。首版使用 SQLite 关系、来源标识和内容哈希即可。

### 14.2 面试到成长

闭环顺序：

```text
面试记录
→ 问题和缺口提取
→ 用户确认
→ 成长任务与验收标准
→ 用户提交产出
→ 形成新证据候选
→ 用户确认更新简历 / 故事
→ 重新评估岗位匹配
→ 后续面试验证
```

Agent 可以提出缺口和计划，但不能因为模型完成分析就认定用户已经掌握技能。

### 14.3 结果驱动重规划

下一次 Run 至少应回答：

- 与上次相比，哪些真实结果发生了变化？
- 哪个目标假设被增强或削弱？
- 当前瓶颈更像目标、证据表达、能力、渠道还是样本不足？
- 下一项最高价值行动是什么？
- 哪些行动不应继续重复？

连续失败只能产生有依据的调整建议。样本不足时明确显示不确定性和其他解释，不自动调分或修改用户目标。

## 15. 测试与评测

### 15.1 普通自动化测试

每层保留必要测试：

- Schema：非法参数、额外字段、边界值和版本兼容。
- Store：账户隔离、事件顺序、恢复、并发和迁移。
- Registry：工具 schema、权限元数据和重复注册。
- Policy：各风险等级、审批、预算和取消。
- Runtime：工具循环、等待、恢复、停止和终态校验。
- Adapter：新旧服务路径结果等价、错误分类和 artifact 引用。
- API：登录、CSRF、幂等、SSE 续传和越权访问。
- Frontend：计划 Diff、审批、取消、artifact 和断线恢复。

### 15.2 适应型场景集

至少覆盖：

| 场景 | 必须验证的行为 |
| --- | --- |
| 目标明确 | 不为了走流程而启动职业报告 |
| 目标模糊 | 询问必要信息或调用报告工具 |
| 搜索为空 | 换来源、缩小检索或询问，不伪造岗位 |
| 约束过严 | 提议调整，但不静默放宽硬约束 |
| 工具超时 | 有限重试或替代路径 |
| 工具持续失败 | 进入 blocked/failed，不无限循环 |
| 工具重复返回相同结果 | 识别无新信息并停止或换路 |
| 用户中途修改约束 | 产生计划版本和实际行为变化 |
| 用户拒绝审批 | 不执行外部动作，并调整后续计划 |
| 恢复时外部状态变化 | 重新核验，不执行过期动作 |
| 进程中断 | 恢复后不重复创建或写入副作用 |
| 预算耗尽 | 保存状态并给出明确停止原因 |
| 无合格岗位 | 允许成功交付「无合格结果及原因」，不强行改写投递 |
| 简历缺少证据 | 创建补证据任务，不编造经历 |
| 证据被撤回 | 标记受影响 artifact，不继续使用失效 Claim |
| 真实结果与评分不一致 | 记录偏差并提出修正假设，不自动调参 |
| 面试发现缺口 | 生成成长任务，后续产出可形成新证据 |
| 模型自称完成但未调用工具 | 终态校验拒绝成功 |

### 15.3 终态与轨迹同时验收

- **Outcome**：数据库、artifact 和外部模拟环境是否达到目标。
- **Trajectory**：工具参数、观察、审批、计划 Diff、恢复和停止是否合理。
- 不要求唯一黄金工具路径，但所有路径必须满足安全不变量和必要证据要求。
- 不仅使用 LLM Judge 给文案打分，核心结果使用确定性 grader。
- 固定 fixture 与干净环境支持重复 trial，避免共享缓存虚增成功率。
- 保存失败轨迹用于定位模型、工具、grader 或测试环境问题。

### 15.4 指标

首版建立基线，后续做回归比较：

- 经验证的任务成功率。
- 约束违规次数，目标为 0。
- 未审批外部写入次数，目标为 0。
- 无证据高危 Claim 数，目标为 0。
- 工具失败后的有效恢复率。
- 无进展循环和超预算运行次数。
- 中断恢复成功率。
- 模型轮数、工具数、Token、延迟和人工接管率。
- 用户编辑或拒绝建议的比例及原因。
- 真实回复、面试和学习结果仅作长期观察，不在小样本下宣称因果提升。

### 15.5 Workflow 对照

同一任务保留固定 workflow 对照：

- 已知、重复、高合规任务若 Agent 只增加成本和波动，则继续使用 workflow。
- Agent 的价值主要应在空结果、冲突、失败、信息不足和结果反馈等偏离预设路径的任务上体现。
- 不制作单一「Agent 含量分数」，公开任务成功率、适应场景、成本和失败案例。

## 16. 分阶段开发路线

各阶段按依赖排序，不采用时间桶。评测和测试从首阶段同步开始。

### P0：协议与运行底座

- [ ] 定义 Goal、Run、Decision、Observation、Approval、Artifact schema。
- [ ] 定义 Run 状态机和合法状态转换。
- [ ] 建立 SQLite Store、owner 隔离和追加式 Event。
- [ ] 建立 Tool Registry、风险元数据和统一错误分类。
- [ ] 建立预算、取消、审批和无进展停止策略。
- [ ] 建立模拟工具、固定 fixture 和最小终态 grader。
- [ ] 明确事件与现有报告 checkpoint、operation、pipeline task 的关联方式。

完成条件：不接入真实业务，也能用模拟工具跑通「决策 → 工具 → 观察 → 等待审批 → 恢复 → 成功/失败/超预算」。

### P1：职业最小纵向闭环

- [ ] 在工作台创建 Goal 和最小 Run。
- [ ] 接入 profile.read、resume.read、jobs.search、jobs.assess。
- [ ] 接入 resume.create_variant 和 application.prepare。
- [ ] 所有适配器直接调用服务层，不依赖 Flask request 全局态。
- [ ] 返回岗位来源、匹配证据、简历 Diff 和 artifact 引用。
- [ ] 实现目标明确时跳过报告、无合格岗位时停止。
- [ ] 实现 Run 时间线、澄清、取消、预算和停止原因。
- [ ] 覆盖空结果、工具失败、用户修改约束和恢复测试。

完成条件：首个最小 Run 能生成最多 3 个有证据的岗位申请草稿；无合适岗位时不强行完成流水线；所有产物可重新打开和校验。

### P2：现有长流程与外部审批接入

- [ ] 封装 career.report.start/status/resume。
- [ ] 复用报告人工审核、checkpoint 和 operation 复用。
- [ ] 长任务通过 SSE 和事件恢复，不阻塞主请求。
- [ ] 接入 application.fill_draft 的逐次审批和预览。
- [ ] 恢复后重新核验岗位、页面和登录状态。
- [ ] 验证重复审批、断线、取消和进程恢复不会重复执行。
- [ ] 保持现有报告页和招聘页独立可用。

完成条件：主 Agent 能按需调用报告，而非每次必调；外部草稿填入必须经过审批，dry-run 和真实结果严格区分。

### P3：结果、证据与成长闭环

- [ ] 增加 CareerOutcome 和结果记录 UI。
- [ ] 下一次 Run 能读取结果并生成计划 Diff。
- [ ] 建立 CareerEvidence、ClaimLink 和证据撤回影响分析。
- [ ] 简历 Diff 能说明 Claim 变化和依据。
- [ ] 接入面试复盘、成长任务、交付物和验收。
- [ ] 成长产出经用户确认后可形成新证据。
- [ ] 新证据可触发简历更新候选和岗位重新评估。
- [ ] 小样本显示不确定性，不自动调分或修改目标。

完成条件：至少一条可回放轨迹完整展示「面试缺口 → 成长任务 → 新证据 → 简历/匹配更新」，且关键状态变化均有用户确认。

### P4：展示、加固与发布材料

- [ ] 完善行动时间线、来源、审批、artifact 和成本展示。
- [ ] 完成适应型场景集和 workflow 对照。
- [ ] 重复运行核心评测并记录方差、失败轨迹和成本。
- [ ] 检查旧数据库迁移、账户隔离、权限和隐私边界。
- [ ] 在 README 增加一个真实可复现的 Agent Run，而非只增加截图。
- [ ] 展示工具失败换路、约束变化后的计划 Diff、审批拦截和结果反馈。
- [ ] 记录已知限制：模型依赖、平台登录、信息时效和小样本结果。

完成条件：新用户能根据文档复现一个完整 Run；项目展示的 Agent 能力均有真实工具结果和测试支撑。

### P5：旅游领域包验证通用性

- [ ] 从 CareerPack 提取稳定 DomainPack 接口。
- [ ] Runtime 不出现 career/travel 的硬编码分支。
- [ ] 接入公开网页和社区内容的只读调研工具。
- [ ] 接入地图、天气、交通、价格和预算工具或确定性模拟器。
- [ ] 定义行程 artifact、时间/预算/开放状态校验器。
- [ ] 实现下雨、闭馆、无票或超预算后的重规划。
- [ ] 预订和支付只做到方案或审批预览，不执行真实交易。
- [ ] 建立旅游适应型评测，复用事件、审批、恢复和预算内核。

完成条件：同一 Runtime 不修改职业逻辑即可运行旅游规划；旅游示例能根据真实或模拟环境变化调整行程，而非套用固定路线模板。

## 17. DomainPack 约定

职业闭环稳定后，领域包至少包含：

```text
id / version
goal_schema / success_predicates
tool_adapters / risk_metadata
domain_instructions / references
artifact_types / validators
approval_policies
memory_namespaces
eval_tasks / fixtures / graders
```

职责边界：

- Tool 提供真实查询或执行能力。
- Domain Instructions / Skills 提供如何使用工具的程序性知识。
- Memory 保存有来源的用户事实和偏好。
- Workflow 执行稳定业务步骤。
- Runtime 负责决策、观察、预算、审批、恢复和停止。

这些概念不能互相替代。是否支持 MCP 仅属于工具接入方式，不影响项目是否构成 Agent。

## 18. 风险与处理

| 风险 | 处理方式 |
| --- | --- |
| 自由 Agent 比固定流程更慢、更贵 | 只对开放任务启用；限制预算；保留 workflow 对照 |
| 工具过多导致选择错误 | 先接入少量高价值工具，明确用途和非用途 |
| 把现有函数粗暴包装成工具 | 先稳定服务层输入输出、错误、权限和 artifact 协议 |
| 长任务阻塞运行 | 使用任务标识、SSE、事件和 checkpoint 恢复 |
| 恢复造成重复副作用 | operation_id、幂等键、审批后独立执行和真实状态复查 |
| 模型伪造完成或结果 | 使用数据库和 artifact 终态校验 |
| 网页提示注入改变行为 | 网页仅作不可信数据，工具白名单和独立权限策略 |
| 为追求自动化扩大平台风险 | 不自动发送，不绕过验证码或站点限制 |
| 记忆无限膨胀 | 分离 Run 状态与长期记忆，保存引用、来源和修订 |
| 小样本复盘产生错误结论 | 显示样本和反向解释，只提议调整，由用户确认 |
| 过早抽象通用平台 | 先完成职业闭环，再用旅游包验证抽象 |
| 展示强于实际能力 | 发布可复现轨迹、失败案例和评测，不用名称包装 |

## 19. 总体验收标准

只有同时满足以下条件，才完成本轮 Agent 化改造：

- [ ] 用户可以用目标启动任务，而不必手工串联各模块。
- [ ] 不同目标和环境结果会产生不同工具序列。
- [ ] 工具失败、空结果和约束变化能引发有效替代路径。
- [ ] Agent 可以判断不再继续，而不是必须跑完固定流水线。
- [ ] 报告、简历、岗位、面试和成长能力能通过统一工具体系协作。
- [ ] 真实投递、面试和学习结果会改变下一次 Run。
- [ ] 简历和面试 Claim 有来源，证据撤回能识别受影响产物。
- [ ] 所有外部动作遵守审批策略，测试中没有越权写入。
- [ ] 中断、取消、恢复和预算耗尽均有明确状态，不重复副作用。
- [ ] 最终成功由真实终态验证，而非模型文本自述。
- [ ] 有可复现演示、适应型评测、成本记录和已知限制。
- [ ] 旅游领域包可复用内核，但不影响职业主线的稳定性。

## 20. 下一步直接实施内容

从 **P0 + P1 的最小组合**开始，不先开发旅游 Agent，也不先增加更多报告节点：

1. 建立 Goal、Run、Event、ToolCall 和 Observation 协议。
2. 用模拟工具验证主循环、审批、停止和恢复。
3. 接入简历读取、岗位检索、岗位评估、简历副本和申请包。
4. 在工作台展示一条真实 Run 时间线。
5. 用空结果、失败、修改约束和无合格岗位场景验收。

第一条需要完整演示的业务轨迹是：

> 用户给定目标和约束 → Agent 自主选择岗位与简历工具 → 发现无合格岗位时停止，或生成有证据的本地申请草稿 → 用户查看来源和 Diff → 保存可恢复的 Run 与 Artifact。

这条轨迹稳定后，再进入外部审批、职业结果反馈、成长闭环和旅游领域包。

## 21. 参考资料

以下官方资料于 2026-11-27 查阅，用于架构和竞品边界判断：

- [Anthropic：Building effective agents](https://www.anthropic.com/research/building-effective-agents)
- [Anthropic：Define tools](https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools)
- [Anthropic：Handle tool calls](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls)
- [Anthropic：Demystifying evals for AI agents](https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents)
- [LangGraph：Workflows and agents](https://docs.langchain.com/oss/python/langgraph/workflows-agents)
- [LangGraph：Memory](https://docs.langchain.com/oss/python/langgraph/memory)
- [LangGraph：Persistence](https://docs.langchain.com/oss/python/langgraph/persistence)
- [LangGraph：Human-in-the-loop](https://docs.langchain.com/oss/python/langgraph/human-in-the-loop)
- [LangSmith：Evaluate a complex agent](https://docs.langchain.com/langsmith/evaluate-complex-agent)
- [career-ops 官方仓库](https://github.com/career-ops-hq/career-ops)
- [AIHawk / Jobs_Applier_AI_Agent](https://github.com/feder-cr/Jobs_Applier_AI_Agent)
- [josh-career-agent](https://github.com/juliedemoyer/josh-career-agent)
