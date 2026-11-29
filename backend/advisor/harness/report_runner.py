"""Harness-based Career Planning Report runner preserving full compatibility with existing report APIs and UI."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import re
import tempfile
from time import perf_counter
from typing import Annotated, Any, Literal, TypedDict
from zoneinfo import ZoneInfo

from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import merge_configs
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..activity import AgentActivity
from ..agents import ActionPlanningAgent, CareerDecisionAgent, RecruitmentSearchAgent, ResumeAnalysisAgent
from ..agents.job import JobAnalysisAgent
from ..agents.job_constraints import JobConstraintsAgent
from ..report_collaboration import MAX_EVIDENCE_ROUNDS, merge_job_evidence, pending_evidence_requests
from ..schemas.action_planning import PlanningConstraints
from ..schemas.followup import Clarification
from ..schemas.job_filters import JobFilters
from ..schemas.recruitment_search import RecruitmentSearchInput
from .checkpoint import CheckpointSnapshot, InMemoryCheckpointStore
from .loop import AgentHarness
from .registry import ToolRegistry, ToolSpec, WorkspaceFence
from .schemas import ModelTurn, Observation, RunBudget, ToolCallRequest

STAGE_LABELS = {
    "job_constraints": "岗位筛选条件",
    "resume_analysis": "简历分析",
    "job_analysis": "岗位分析",
    "recruitment_search": "招聘雷达",
    "career_decision": "职业决策",
    "review": "补充与确认",
    "action_planning": "行动规划",
    "parallel_analysis": "并行分析",
}

DATE_SENSITIVE_STAGES = {"resume_analysis", "career_decision", "action_planning", "recruitment_search"}
DEFAULT_AUTO_WEEKLY_HOURS = 10
DEFAULT_AUTO_PLAN_DAYS = 90

logger = logging.getLogger(__name__)


def _format_agent_error(exc: BaseException) -> str:
    """Produce a complete, readable error message for terminal logs and frontend agent details."""
    text = str(exc or "").strip() or type(exc).__name__
    text = re.sub(r"^\s*\w+\s*:\s*validation_failed[；;:\s]*", "结构/事实校验未通过：", text)
    text = re.sub(r"\bValue error,\s*", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:4000]


class AgentExecutionError(RuntimeError):
    def __init__(self, result: dict):
        self.result = result
        message = f"{result['agent']}: {result['status']}"
        if result.get("error"):
            message += f"；{result['error']}"
        super().__init__(message)


@dataclass(frozen=True)
class ReviewResume:
    """Resume payload carrying validated user answers and constraints for the paused review step."""

    payload: dict[str, Any]


def followup_questions(result: dict) -> list[str]:
    data = result.get("data", {})
    questions = list(data.get("followup_questions", []))
    if result.get("agent") == "resume_analysis":
        questions.extend(data.get("missing_information", []))
        questions.extend(question for item in data.get("experiences", []) for question in item.get("followup_questions", []))
    return list(dict.fromkeys(question for question in questions if question.strip()))


class ReportInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    raw_resume: Annotated[str, Field(min_length=1, max_length=100000)]
    targets: list[Annotated[str, Field(min_length=1, max_length=300)]] = Field(min_length=1, max_length=5)
    preferences: str = Field(default="", max_length=5000)
    additional_evidence: str = Field(default="", max_length=20000)
    recruitment: RecruitmentSearchInput | None = None
    job_filters: JobFilters | None = None

    @model_validator(mode="after")
    def unique_targets(self):
        if len(set(self.targets)) != len(self.targets):
            raise ValueError("目标方向不能重复")
        return self


class ReportReview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    target_id: str = Field(min_length=1)
    constraints: PlanningConstraints
    answers: dict[Literal["resume_analysis", "career_decision", "recruitment_search"], list[Clarification]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid_period(self):
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        start = self.constraints.start_date or today
        if start < today or self.constraints.deadline < start:
            raise ValueError("开始日期不得早于今天，截止日期不得早于开始日期")
        if (self.constraints.deadline - start).days >= 366:
            raise ValueError("本阶段规划最多覆盖 366 天")
        self.constraints.start_date = start
        return self


def merge_results(current: dict, updates: dict) -> dict:
    """Each parallel branch owns its result key; later revisions replace that key."""
    return {**current, **updates}


class JobTask(TypedDict):
    target_id: str
    title: str
    filters: dict


class ReportState(TypedDict, total=False):
    input: dict
    results: dict
    job_targets: dict
    decision_input: dict
    review: dict
    review_auto_skipped: dict
    profile_snapshot: dict
    provenance: dict
    evidence_rounds: int
    evidence_attempts: list[dict]
    loops: list[dict]
    job_filters: dict


def needs_human_review(state: ReportState) -> tuple[bool, str]:
    """Determine whether the report must pause for user confirmation or can proceed automatically.

    Pauses only when at least one of three clear conditions holds:
    1. Multiple candidate targets were requested (user must pick a primary direction).
    2. The single target lacks verifiable job requirements (insufficient_information / empty checks).
    3. High-impact unresolved followup questions remain after filtering already-known info.
    """
    targets = list((state.get("input") or {}).get("targets") or [])
    if len(targets) != 1:
        return True, "multi_target"

    decision_data = (state.get("results") or {}).get("career_decision", {}).get("data", {})
    assessments = decision_data.get("assessments") or []
    assessment = next((item for item in assessments if item.get("target_id") == "T1"), None)
    if assessment is None:
        return True, "missing_target_assessment"
    if assessment.get("decision") == "insufficient_information" and not assessment.get("checks"):
        return True, "insufficient_target_evidence"

    pending = review_request(state)
    try:
        from backend.services.report.review import build_review_ui

        review_ui = build_review_ui(pending, state.get("input"), state.get("profile_snapshot"))
        questions = list((review_ui or {}).get("questions") or [])
    except Exception:
        questions = [q for qs in pending.get("questions", {}).values() for q in qs]
    if questions:
        return True, "followup_questions"

    return False, "single_target_clear"


def build_auto_review(state: ReportState) -> dict:
    """Create a validated default review decision when single-target context is already clear."""
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    deadline = today + timedelta(days=DEFAULT_AUTO_PLAN_DAYS)
    payload = {
        "target_id": "T1",
        "constraints": {
            "start_date": today.isoformat(),
            "deadline": deadline.isoformat(),
            "weekly_hours": DEFAULT_AUTO_WEEKLY_HOURS,
        },
        "answers": {},
    }
    return ReportReview.model_validate(payload).model_dump(mode="json")


def review_request(state: ReportState) -> dict:
    results = state.get("results", {})
    return {
        "kind": "report_review",
        "targets": [{"target_id": f"T{i}", "title": title} for i, title in enumerate(state["input"]["targets"], 1)],
        "questions": {
            name: questions
            for name, result in results.items()
            if (questions := followup_questions(result))
        },
        "summary": results.get("career_decision", {}).get("data", {}).get("summary", ""),
        "assessments": results.get("career_decision", {}).get("data", {}).get("assessments", []),
    }


def validate_review(payload: dict, pending: dict) -> dict:
    review = ReportReview.model_validate(payload)
    if review.target_id not in {target["target_id"] for target in pending["targets"]}:
        raise ValueError("请选择本次已分析的目标")
    assessment = next((item for item in pending.get("assessments", []) if item["target_id"] == review.target_id), None)
    if assessment and assessment["decision"] == "insufficient_information" and not assessment.get("checks"):
        raise ValueError("所选方向尚无可核对的岗位要求，暂不能生成有依据的行动计划；请先补充该方向的岗位材料或选择已有对照证据的方向")
    for agent, answers in review.answers.items():
        allowed = set(pending["questions"].get(agent, []))
        questions = [answer.question for answer in answers]
        if len(set(questions)) != len(questions) or any(question not in allowed for question in questions):
            raise ValueError("只能回答本次 Agent 实际提出的问题，每个问题回答一次")
    return review.model_dump(mode="json")


async def gather_results(*operations):
    """Run operations concurrently; cancel remaining siblings immediately on first failure and drain them cleanly."""
    tasks = [asyncio.create_task(op) for op in operations]
    try:
        pending = set(tasks)
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            real_error = None
            for task in done:
                if task.cancelled():
                    continue
                exc = task.exception()
                if exc is not None and not isinstance(exc, asyncio.CancelledError):
                    real_error = exc
                    break
            if real_error is not None:
                for sibling in pending:
                    sibling.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                raise real_error
        return [task.result() for task in tasks]
    except asyncio.CancelledError:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


class _ReportPolicyModel:
    """Deterministic Harness policy controller driving the report stages inside AgentHarness._aloop()."""

    def __init__(self, state_ref: dict[str, Any], next_step_ref: list[str], fatal_error_ref: list[BaseException | None]):
        self.state_ref = state_ref
        self.next_step_ref = next_step_ref
        self.fatal_error_ref = fatal_error_ref

    def generate(self, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if self.fatal_error_ref[0] is not None:
            return ModelTurn(content=f"执行中止：{self.fatal_error_ref[0]}")
        if not self.next_step_ref:
            return ModelTurn(content="职业规划报告全部阶段已完成并通过校验。")

        step = self.next_step_ref[0]
        tool_map = {
            "job_constraints": "run_job_constraints",
            "parallel_analysis": "run_parallel_analyses",
            "career_decision": "run_career_decision",
            "supplement_evidence": "run_supplement_evidence",
            "reconsider": "run_reconsider",
            "review": "request_report_review",
            "revise": "run_revise",
            "action_planning": "run_action_planning",
        }
        tool_name = tool_map.get(step)
        if not tool_name:
            return ModelTurn(content="职业规划报告流程已收敛。")
        return ModelTurn(tool_calls=[ToolCallRequest(name=tool_name, arguments={})])


class ReportHarnessRunner:
    """Executes the full Career Planning Report through AgentHarness with durable SQLite checkpoints."""

    def __init__(
        self,
        model_provider,
        *,
        checkpointer=None,
        stage_callback=None,
        agent_factory=None,
        agent_status_callback=None,
        loop_callback=None,
        max_parallel_agents: int = 3,
        operation_store=None,
        operation_context=None,
        workspace_dir: str | Path | None = None,
        auto_skip_review: bool = True,
    ):
        if not 1 <= max_parallel_agents <= 10:
            raise ValueError("并发 Agent 数量必须在 1~10 之间")
        self.model_provider = model_provider
        self.checkpointer = checkpointer if checkpointer is not None else InMemoryCheckpointStore()
        self.stage_callback = stage_callback
        self.agent_factory = agent_factory
        self.agent_status_callback = agent_status_callback
        self.loop_callback = loop_callback
        self.max_parallel_agents = max_parallel_agents
        self.operation_store = operation_store
        self.operation_context = dict(operation_context or {}) if operation_context is not None else None
        self.workspace_dir = Path(workspace_dir) if workspace_dir else None
        self.auto_skip_review = auto_skip_review

        self._classes = {
            "job_constraints": JobConstraintsAgent,
            "resume_analysis": ResumeAnalysisAgent,
            "job_analysis": JobAnalysisAgent,
            "recruitment_search": RecruitmentSearchAgent,
            "career_decision": CareerDecisionAgent,
            "action_planning": ActionPlanningAgent,
        }

    @staticmethod
    def _thread_id(config: RunnableConfig | dict[str, Any] | None) -> str:
        thread_id = str(((config or {}).get("configurable") or {}).get("thread_id") or "").strip()
        if not thread_id:
            raise ValueError("缺少报告运行标识 thread_id")
        return thread_id

    async def aget_state(self, config: RunnableConfig | dict[str, Any]) -> CheckpointSnapshot:
        return self.checkpointer.load(self._thread_id(config))

    async def ainvoke(
        self,
        value: dict[str, Any] | ReviewResume | None,
        config: RunnableConfig | dict[str, Any],
        **_kwargs,
    ) -> dict[str, Any]:
        thread_id = self._thread_id(config)
        existing = self.checkpointer.load(thread_id)
        pending_review: dict[str, Any] | None = None

        if isinstance(value, ReviewResume):
            if not existing.checkpoint_id or existing.review is None:
                raise ValueError("当前报告不处于等待确认状态")
            validated = validate_review(value.payload, existing.review)
            state: dict[str, Any] = deepcopy(existing.values)
            state["review"] = validated
            next_steps: list[str] = ["revise"]
            self.checkpointer.save(
                thread_id,
                status="running",
                next_steps=next_steps,
                values=state,
                review=None,
                errors=[],
                events=existing.events,
            )
        elif value is None:
            if not existing.checkpoint_id:
                raise ValueError("没有找到可恢复的报告检查点")
            state = deepcopy(existing.values)
            if not existing.next:
                return state
            next_steps = list(existing.next)
            pending_review = deepcopy(existing.review)
        else:
            state = deepcopy(value)
            state.setdefault("results", {})
            state.setdefault("job_targets", {})
            state.setdefault("evidence_rounds", 0)
            state.setdefault("evidence_attempts", [])
            state.setdefault("loops", [])
            next_steps = ["job_constraints"]
            self.checkpointer.save(
                thread_id,
                status="running",
                next_steps=next_steps,
                values=state,
                review=None,
                errors=[],
                events=[],
            )

        slots = asyncio.Semaphore(self.max_parallel_agents)
        activities: dict[str, dict[Any, tuple[str, str]]] = {}
        activity_failures: dict[str, str] = {}
        fatal_error: list[BaseException | None] = [None]
        runnable_config: RunnableConfig = dict(config or {})

        def notify(name: str, detail: str) -> None:
            if self.stage_callback:
                self.stage_callback(name, STAGE_LABELS[name], detail)

        def activity(name: str, token: Any, status: str, detail: str) -> None:
            tasks = activities.setdefault(name, {})
            if status in {"active", "pending"}:
                tasks[token] = (status, detail)
            else:
                tasks.pop(token, None)
            if status == "failed":
                activity_failures[name] = detail
            running = [item for item in tasks.values() if item[0] == "active"]
            if running:
                status, detail = running[-1]
                if len(running) > 1:
                    detail += f"（共 {len(running)} 项并行任务）"
            elif tasks and status != "failed":
                status, detail = "pending", "等待执行其余目标岗位分析"
            if name in activity_failures:
                status, detail = "failed", activity_failures[name]
            if self.agent_status_callback:
                self.agent_status_callback(name, status, detail)

        async def run_agent(
            name: str,
            payload: dict[str, Any],
            *,
            detail: str | None = None,
            parallel: bool = False,
            abort_event: asyncio.Event | None = None,
            fatal_on_error: bool = True,
        ) -> dict[str, Any]:
            token = object()
            if abort_event is not None and abort_event.is_set():
                raise asyncio.CancelledError()
            activity(name, token, "pending", "等待空闲执行位置")
            try:
                async with slots:
                    if abort_event is not None and abort_event.is_set():
                        raise asyncio.CancelledError()
                    message = detail or {
                        "resume_analysis": "正在梳理简历中的经历、技能与项目证据",
                        "career_decision": "正在汇总各方分析，对照经历与岗位要求比较方向",
                        "action_planning": "正在根据目标与可投入时间安排行动计划",
                        "recruitment_search": "正在理解岗位需求，准备筛选招聘机会",
                    }.get(name, f"正在执行{STAGE_LABELS[name]}")
                    notify("parallel_analysis" if parallel else name, message)
                    activity(name, token, "active", message)
                    started = perf_counter()

                    async def execute():
                        agent = self.agent_factory(name) if self.agent_factory else self._classes[name](self.model_provider())
                        monitor = AgentActivity(lambda text: activity(name, token, "active", text))
                        result = await agent.arun(deepcopy(payload), config=merge_configs(runnable_config, {"callbacks": [monitor]}))
                        result.setdefault("execution", {})["stage_elapsed_seconds"] = round(perf_counter() - started, 3)
                        allowed = {"ok", "insufficient_evidence"} if name in {"recruitment_search", "job_analysis"} else {"ok"}
                        if result["status"] not in allowed:
                            raise AgentExecutionError(result)
                        return result

                    if self.operation_store is None:
                        result = await execute()
                    else:
                        context = dict(self.operation_context or {})
                        if name in DATE_SENSITIVE_STAGES:
                            context["analysis_date"] = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
                        outcome = await self.operation_store.call(
                            thread_id,
                            name,
                            payload,
                            context,
                            execute,
                            cache_if=lambda item: item["status"] == "ok",
                        )
                        result = outcome.result
                        result.setdefault("execution", {}).update(
                            operation_id=outcome.operation_id,
                            operation_reused=outcome.reused,
                            operation_attempts=outcome.attempts,
                            invocation_model_calls=0 if outcome.reused else result["execution"].get("model_calls"),
                        )
                        if outcome.reused:
                            notify("parallel_analysis" if parallel else name, "已复用此步骤保存的成功结果，无需重复调用模型")
                    activity(name, token, "done", "分析已完成，结果已交给后续步骤")
                    return result
            except asyncio.CancelledError:
                activity(name, token, "canceled", "上游或并行节点失败，已自动中止以节省耗时与 Token")
                raise
            except Exception as exc:
                if abort_event is not None and fatal_on_error:
                    abort_event.set()
                reason = _format_agent_error(exc)
                logger.error("[report-agent] %s (%s) 执行失败：%s", STAGE_LABELS.get(name, name), name, reason)
                activity(name, token, "failed", reason)
                raise

        async def search_with_fallback(payload: dict[str, Any], *, parallel: bool = False, abort_event: asyncio.Event | None = None) -> dict[str, Any]:
            validated = RecruitmentSearchInput.model_validate(payload).model_dump(mode="json")
            try:
                return await run_agent("recruitment_search", validated, parallel=parallel, abort_event=abort_event, fatal_on_error=False)
            except AgentExecutionError as error:
                notify("parallel_analysis" if parallel else "recruitment_search", "招聘搜索暂不可用，将保留限制说明并继续已有材料分析")
                return {
                    **error.result,
                    "error": "招聘搜索暂不可用，请稍后重试。",
                    "sources": [],
                    "data": {
                        "outcome": "unavailable",
                        "summary": "本次招聘搜索暂不可用，继续依据简历与岗位知识库分析。",
                        "findings": [],
                        "followup_questions": [],
                        "limitations": ["未获取可核实的招聘线索，不代表没有招聘机会，招聘状态需另行核实。"],
                    },
                }

        async def evaluate_decision(payload: dict[str, Any], *, detail: str | None = None) -> None:
            prepared = deepcopy(payload)
            prepared["evidence_rounds_remaining"] = MAX_EVIDENCE_ROUNDS - state.get("evidence_rounds", 0)
            prepared["evidence_feedback"] = [
                {"target_id": item["request"]["target_id"], "question": item["request"]["question"], "outcome": item["outcome"]}
                for item in state.get("evidence_attempts", [])
            ]
            result = await run_agent("career_decision", prepared, detail=detail)
            state["results"] = merge_results(state.get("results", {}), {"career_decision": result})
            if result.get("data", {}).get("evidence_requests") and not pending_evidence_requests(state):
                limitations = result["data"].setdefault("limitations", [])
                limitations.append("岗位证据补查已达轮次上限或问题已查过，尚未核实的条件继续保留为未知。")
            state["decision_input"] = prepared

        def record_loop(
            loop_id: str,
            *,
            kind: str,
            source: str,
            target: str,
            label: str,
            round_num: int,
            max_rounds: int,
            status: str,
            detail: str,
        ) -> None:
            loops = list(state.get("loops") or [])
            entry = {
                "id": loop_id,
                "kind": kind,
                "from": source,
                "to": target,
                "label": label,
                "round": round_num,
                "max_rounds": max_rounds,
                "status": status,
                "detail": detail,
            }
            updated = False
            for idx, existing_item in enumerate(loops):
                if existing_item.get("id") == loop_id:
                    loops[idx] = entry
                    updated = True
                    break
            if not updated:
                loops.append(entry)
            state["loops"] = loops
            if self.loop_callback:
                self.loop_callback(deepcopy(loops))

        def route_after_decision() -> str:
            if pending_evidence_requests(state):
                return "supplement_evidence"
            if state.get("review"):
                return "action_planning"
            if self.auto_skip_review:
                required, reason = needs_human_review(state)
                if not required:
                    state["review"] = build_auto_review(state)
                    state["review_auto_skipped"] = {"reason": reason}
                    activity("review", None, "skipped", "目标明确且无待补充问题，已自动进入行动规划")
                    notify("action_planning", "目标与约束已明确，跳过人工确认直接生成行动计划")
                    return "action_planning"
            return "review"

        def persist_step(harness_obj: AgentHarness, *, status: str, review_payload: dict[str, Any] | None = None, errors: list[str] | None = None) -> None:
            self.checkpointer.save(
                thread_id,
                status=status,
                next_steps=next_steps,
                values=state,
                review=review_payload,
                errors=errors,
                events=[ev.model_dump(mode="json") for ev in harness_obj.events],
            )

        # Workspace directory for ArtifactStore (ephemeral temp dir if caller did not specify one)
        temp_ctx = tempfile.TemporaryDirectory(prefix="career-report-harness-") if self.workspace_dir is None else None
        run_workspace = Path(temp_ctx.name) if temp_ctx is not None else (self.workspace_dir / thread_id.replace(":", "_"))

        try:
            fence = WorkspaceFence(workspace_root=run_workspace, owner=thread_id)
            registry = ToolRegistry(fence=fence)
            policy_model = _ReportPolicyModel(state, next_steps, fatal_error)

            def _verify_report_end_state(_artifacts, _events, _final_answer) -> list[str]:
                if fatal_error[0] is not None:
                    return []
                missing = [key for key in ("resume_analysis", "job_analysis", "career_decision", "action_planning") if key not in state.get("results", {})]
                return [f"缺少必需阶段结果：{', '.join(missing)}"] if missing else []

            harness = AgentHarness(
                model=policy_model,
                system_prompt="职业规划报告 Harness 执行器",
                workspace_dir=run_workspace,
                owner=thread_id,
                registry=registry,
                fence=fence,
                budget=RunBudget(max_turns=24, max_tool_calls=32, max_no_progress_turns=5),
                enable_todo=False,
                enable_tasks=False,
                enable_background=False,
                enable_subagent=False,
                enable_compaction=False,
                outcome_verifier=_verify_report_end_state,
            )

            async def _guarded(step_name: str, fn):
                try:
                    return await fn()
                except BaseException as exc:
                    fatal_error[0] = exc
                    persist_step(harness, status="failed", errors=[str(exc)])
                    return Observation(ok=False, status="fatal_error", summary=f"Stage '{step_name}' failed: {exc}", error=type(exc).__name__)

            async def _tool_job_constraints() -> Observation:
                async def _body():
                    inputs = ReportInput.model_validate(state["input"])
                    if inputs.job_filters is not None:
                        state["job_filters"] = inputs.job_filters.model_dump()
                    elif not inputs.preferences:
                        state["job_filters"] = JobFilters().model_dump()
                    else:
                        result = await run_agent(
                            "job_constraints",
                            {"preferences": inputs.preferences},
                            detail="正在从本次求职偏好确认城市、学历和薪资筛选条件",
                        )
                        data = {key: val for key, val in result["data"].items() if key != "evidence"}
                        state["job_filters"] = JobFilters.model_validate(data).model_dump()
                        state["results"] = merge_results(state.get("results", {}), {"job_constraints": result})
                    next_steps[:] = ["parallel_analysis"]
                    persist_step(harness, status="running")
                    return Observation(ok=True, status="ok", summary="岗位筛选条件已确认", data={"job_filters": state["job_filters"]})

                return await _guarded("job_constraints", _body)

            async def _tool_parallel_analyses() -> Observation:
                async def _body():
                    inputs = ReportInput.model_validate(state["input"])
                    filters = state.get("job_filters", state["input"].get("job_filters") or {})
                    abort_event = asyncio.Event()

                    async def _do_resume():
                        return await run_agent(
                            "resume_analysis",
                            {
                                "raw_resume": inputs.raw_resume,
                                "additional_evidence": inputs.additional_evidence,
                                "target_role": "、".join(inputs.targets),
                                "preferences": inputs.preferences,
                            },
                            parallel=True,
                            abort_event=abort_event,
                        )

                    async def _do_recruitment():
                        payload = state["input"].get("recruitment")
                        if not payload:
                            notify("parallel_analysis", "未请求招聘搜索，跳过此步骤")
                            activity("recruitment_search", None, "skipped", "本次未启用招聘雷达")
                            return {"agent": "recruitment_search", "status": "skipped", "data": {}}
                        context = "\n".join(filter(None, [state["input"].get("raw_resume", "")[:8000], state["input"].get("additional_evidence", "")[:3000]]))
                        req_payload = {**payload, "candidate_context": context}
                        preferences = state["input"].get("preferences", "")
                        if preferences:
                            current = "\n本次用户求职偏好（优先于历史材料，不从经历推断城市或实习意向）：\n" + preferences[:2000]
                            req_payload["request"] = str(req_payload.get("request") or "")[: 3000 - len(current)] + current
                        return await search_with_fallback(req_payload, parallel=True, abort_event=abort_event)

                    async def _do_target(target_id: str, title: str):
                        res = await run_agent(
                            "job_analysis",
                            {"target_role": title, "filters": filters},
                            detail=f"正在分析目标岗位：{title}",
                            parallel=True,
                            abort_event=abort_event,
                        )
                        return target_id, title, res

                    target_ops = [_do_target(f"T{index}", title) for index, title in enumerate(inputs.targets, 1)]
                    results_all = await gather_results(_do_resume(), _do_recruitment(), *target_ops)
                    resume_res = results_all[0]
                    recruit_res = results_all[1]
                    target_results = results_all[2:]

                    job_targets = {tid: res for tid, _title, res in target_results}
                    state["job_targets"] = merge_results(state.get("job_targets", {}), job_targets)
                    targets_list = [
                        {"target_id": f"T{index}", "title": title, "job_analysis": state["job_targets"][f"T{index}"]}
                        for index, title in enumerate(inputs.targets, 1)
                    ]
                    state["results"] = merge_results(
                        state.get("results", {}),
                        {
                            "resume_analysis": resume_res,
                            "recruitment_search": recruit_res,
                            "job_analysis": {"agent": "job_analysis", "status": "ok", "data": {"targets": targets_list}},
                        },
                    )
                    ref = harness.artifacts.save(
                        "parallel_analysis",
                        {"targets": [t["title"] for t in targets_list], "recruitment_status": recruit_res.get("status")},
                        summary=f"并行分析完成：{len(targets_list)} 个目标岗位",
                    )
                    next_steps[:] = ["career_decision"]
                    persist_step(harness, status="running")
                    return Observation(ok=True, status="ok", summary="简历、岗位与招聘雷达并行分析完成", artifact_refs=[ref])

                return await _guarded("parallel_analysis", _body)

            async def _tool_career_decision() -> Observation:
                async def _body():
                    inputs = state["input"]
                    payload = {
                        "raw_resume": inputs["raw_resume"],
                        "additional_evidence": inputs.get("additional_evidence", ""),
                        "preferences": inputs.get("preferences", ""),
                        "resume_analysis": state["results"]["resume_analysis"],
                        "recruitment_search": state["results"].get("recruitment_search", {}),
                        "targets": state["results"]["job_analysis"]["data"]["targets"],
                    }
                    await evaluate_decision(payload)
                    next_steps[:] = [route_after_decision()]
                    persist_step(harness, status="running")
                    return Observation(ok=True, status="ok", summary=f"职业决策评估完成，下一阶段：{next_steps[0]}")

                return await _guarded("career_decision", _body)

            async def _tool_supplement_evidence() -> Observation:
                async def _body():
                    results = deepcopy(state["results"])
                    targets = {target["target_id"]: target for target in results["job_analysis"]["data"]["targets"]}
                    attempts = deepcopy(state.get("evidence_attempts", []))
                    round_number = state.get("evidence_rounds", 0) + 1
                    requests = pending_evidence_requests(state)
                    record_loop(
                        "evidence_supplement",
                        kind="evidence_supplement",
                        source="career_decision",
                        target="job_analysis",
                        label="证据补查循环",
                        round_num=round_number,
                        max_rounds=MAX_EVIDENCE_ROUNDS,
                        status="active",
                        detail=f"第 {round_number}/{MAX_EVIDENCE_ROUNDS} 轮：为决策补查 {len(requests)} 项岗位要求",
                    )

                    async def lookup(request_item: dict[str, Any]):
                        target = targets[request_item["target_id"]]
                        try:
                            return await run_agent(
                                "job_analysis",
                                {
                                    "target_role": target["title"],
                                    "question": request_item["question"],
                                    "filters": state.get("job_filters", state["input"].get("job_filters") or {}),
                                },
                                detail=f"正在为{target['title']}补查影响决策的岗位要求（第 {round_number}/{MAX_EVIDENCE_ROUNDS} 轮）",
                            )
                        except AgentExecutionError as error:
                            return error.result

                    supplements = await gather_results(*(lookup(req) for req in requests))
                    for req, res in zip(requests, supplements):
                        target = targets[req["target_id"]]
                        target["job_analysis"], outcome = merge_job_evidence(target["job_analysis"], res)
                        attempts.append({"round": round_number, "request": req, "outcome": outcome, "execution": res.get("execution", {})})
                        if outcome != "added":
                            notify("job_analysis", "本次补查未取得可合并的新证据，保留已有材料和未知条件")
                    state["results"] = results
                    state["evidence_rounds"] = round_number
                    state["evidence_attempts"] = attempts
                    next_steps[:] = ["reconsider"]
                    persist_step(harness, status="running")
                    return Observation(ok=True, status="ok", summary=f"第 {round_number} 轮定向补查完成（{len(requests)} 项）")

                return await _guarded("supplement_evidence", _body)

            async def _tool_reconsider() -> Observation:
                async def _body():
                    payload = deepcopy(state["decision_input"])
                    payload["targets"] = state["results"]["job_analysis"]["data"]["targets"]
                    await evaluate_decision(payload, detail="正在结合岗位补查结果重新核对职业建议")
                    next_step = route_after_decision()
                    record_loop(
                        "evidence_supplement",
                        kind="evidence_supplement",
                        source="career_decision",
                        target="job_analysis",
                        label="证据补查循环",
                        round_num=state.get("evidence_rounds", 1),
                        max_rounds=MAX_EVIDENCE_ROUNDS,
                        status="active" if next_step == "supplement_evidence" else "done",
                        detail=f"已完成第 {state.get('evidence_rounds', 1)}/{MAX_EVIDENCE_ROUNDS} 轮补查与复核",
                    )
                    next_steps[:] = [next_step]
                    persist_step(harness, status="running")
                    return Observation(ok=True, status="ok", summary=f"补查复核完成，下一阶段：{next_steps[0]}")

                return await _guarded("reconsider", _body)

            async def _tool_request_review() -> Observation:
                return Observation(ok=True, status="ok", summary="用户确认已提交")

            async def _tool_revise() -> Observation:
                async def _body():
                    results = dict(state["results"])
                    payload = deepcopy(state["decision_input"])
                    answers = state["review"].get("answers", {})
                    operations, names = [], []
                    if answers.get("resume_analysis"):
                        names.append("resume_analysis")
                        operations.append(
                            run_agent(
                                "resume_analysis",
                                {
                                    "raw_resume": state["input"]["raw_resume"],
                                    "additional_evidence": payload["additional_evidence"],
                                    "target_role": "、".join(state["input"]["targets"]),
                                    "clarifications": answers["resume_analysis"],
                                    "preferences": payload.get("preferences", ""),
                                },
                            )
                        )
                    if answers.get("recruitment_search"):
                        search = deepcopy(state["input"]["recruitment"])
                        preferences = payload.get("preferences", "")
                        if preferences:
                            current = "\n本次用户求职偏好（优先于历史材料）：\n" + preferences[:2000]
                            search["request"] = str(search.get("request") or "")[: 3000 - len(current)] + current
                        search.setdefault("clarifications", []).extend(answers["recruitment_search"])
                        names.append("recruitment_search")
                        operations.append(search_with_fallback(search))
                    if operations:
                        for name, res in zip(names, await gather_results(*operations)):
                            results[name] = res
                            payload[name] = res
                    state["results"] = results
                    payload["clarifications"] = answers.get("resume_analysis", []) + answers.get("career_decision", [])
                    state["decision_input"] = payload
                    if payload["clarifications"] or answers.get("recruitment_search"):
                        record_loop(
                            "review_revise",
                            kind="review_revise",
                            source="review",
                            target="career_decision",
                            label="补充修订循环",
                            round_num=1,
                            max_rounds=1,
                            status="active",
                            detail="根据补充回答回流复核职业决策",
                        )
                        await evaluate_decision(payload)
                        record_loop(
                            "review_revise",
                            kind="review_revise",
                            source="review",
                            target="career_decision",
                            label="补充修订循环",
                            round_num=1,
                            max_rounds=1,
                            status="done",
                            detail="已完成补充回答修订与重新评估",
                        )
                    next_steps[:] = [route_after_decision()]
                    persist_step(harness, status="running")
                    return Observation(ok=True, status="ok", summary=f"补充回答修订完成，下一阶段：{next_steps[0]}")

                return await _guarded("revise", _body)

            async def _tool_action_planning() -> Observation:
                async def _body():
                    payload = {
                        "decision_input": state["decision_input"],
                        "decision_result": state["results"]["career_decision"],
                        "target_id": state["review"]["target_id"],
                        "constraints": state["review"]["constraints"],
                    }
                    result = await run_agent("action_planning", payload)
                    review = deepcopy(state["review"])
                    if result.get("constraints"):
                        review["constraints"] = result["constraints"]
                    state["results"] = merge_results(state.get("results", {}), {"action_planning": result})
                    state["review"] = review
                    ref = harness.artifacts.save(
                        "action_planning",
                        {"target_id": review["target_id"], "task_count": len(result.get("data", {}).get("tasks", []))},
                        summary="行动规划已生成",
                    )
                    next_steps[:] = []
                    persist_step(harness, status="succeeded")
                    return Observation(ok=True, status="ok", summary="行动规划生成完成", artifact_refs=[ref])

                return await _guarded("action_planning", _body)

            registry.register(ToolSpec(name="run_job_constraints", description="Extract job filters", handler=_tool_job_constraints, risk_level="local_write"))
            registry.register(ToolSpec(name="run_parallel_analyses", description="Run resume, radar, and target job analyses in parallel", handler=_tool_parallel_analyses, risk_level="local_write"))
            registry.register(ToolSpec(name="run_career_decision", description="Evaluate targets against candidate evidence", handler=_tool_career_decision, risk_level="local_write"))
            registry.register(ToolSpec(name="run_supplement_evidence", description="Supplement missing job requirements", handler=_tool_supplement_evidence, risk_level="local_write"))
            registry.register(ToolSpec(name="run_reconsider", description="Reconsider career decision after evidence supplement", handler=_tool_reconsider, risk_level="local_write"))
            registry.register(ToolSpec(name="request_report_review", description="Pause for user review and direction confirmation", handler=_tool_request_review, risk_level="approval_required"))
            registry.register(ToolSpec(name="run_revise", description="Revise analyses with user clarifications", handler=_tool_revise, risk_level="local_write"))
            registry.register(ToolSpec(name="run_action_planning", description="Generate stage-by-stage action plan", handler=_tool_action_planning, risk_level="local_write"))

            run_result = await harness.arun(f"生成职业规划报告：{thread_id}")
            if fatal_error[0] is not None:
                raise fatal_error[0]

            if run_result.status == "waiting_approval":
                notify("review", "请补充信息、选择目标并确认可投入时间")
                pending = pending_review or review_request(state)
                persist_step(harness, status="waiting_approval", review_payload=pending)
                return state

            if run_result.status != "succeeded":
                err_msg = "; ".join(run_result.verification_errors) or run_result.stop_reason or "报告流程未完成"
                persist_step(harness, status="failed", errors=[err_msg])
                raise RuntimeError(err_msg)

            persist_step(harness, status="succeeded", review_payload=None, errors=[])
            return state
        finally:
            if temp_ctx is not None:
                temp_ctx.cleanup()


def build_report_harness(
    model_provider,
    *,
    checkpointer=None,
    stage_callback=None,
    agent_factory=None,
    agent_status_callback=None,
    loop_callback=None,
    max_parallel_agents: int = 3,
    operation_store=None,
    operation_context=None,
    workspace_dir: str | Path | None = None,
    auto_skip_review: bool = True,
) -> ReportHarnessRunner:
    """Factory creating the Harness-wrapped career planning report runner."""
    return ReportHarnessRunner(
        model_provider,
        checkpointer=checkpointer,
        stage_callback=stage_callback,
        agent_factory=agent_factory,
        agent_status_callback=agent_status_callback,
        loop_callback=loop_callback,
        max_parallel_agents=max_parallel_agents,
        operation_store=operation_store,
        operation_context=operation_context,
        workspace_dir=workspace_dir,
        auto_skip_review=auto_skip_review,
    )
