"""Backend verification and fault-injection tests for the Career Advisor Agent Harness (S01-S10)."""
from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any, Callable

import pytest

from backend.advisor.harness import (
    AgentHarness,
    CareerReportProviders,
    ModelTurn,
    Observation,
    RetryableToolError,
    RunBudget,
    TaskGraphStore,
    ToolCallRequest,
    ToolRegistry,
    ToolSpec,
    WorkspaceFence,
    create_career_report_harness,
)


class ScriptedModel:
    """Deterministic programmable ChatModel for repeatable backend & fault-injection verification."""

    def __init__(self, handler: Callable[[int, list[dict[str, Any]], list[dict[str, Any]]], ModelTurn]):
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    def generate(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ModelTurn:
        turn_index = len(self.calls)
        snapshot = [dict(m) for m in messages]
        self.calls.append({"turn": turn_index, "messages": snapshot, "tool_names": [t["function"]["name"] for t in tools]})
        return self.handler(turn_index, snapshot, tools)


def _last_tool_payload(messages: list[dict[str, Any]]) -> dict[str, Any]:
    for msg in reversed(messages):
        if msg.get("role") == "tool":
            return json.loads(msg["content"])
    return {}


def _sample_providers(*, fail_lightrag: bool = False, slow_radar_seconds: float = 0.0, fail_radar: bool = False) -> CareerReportProviders:
    def resume_loader(resume_id: str) -> dict[str, Any]:
        return {
            "resume_id": resume_id,
            "text": "张三，计算机硕士，2年 Python/FastAPI/RAG 检索系统开发经验，完成过 LangGraph 编排项目。",
            "skills": ["Python", "FastAPI", "RAG", "LangGraph", "SQLite"],
            "experiences": ["RAG 检索问答系统研发"],
        }

    def job_retriever(target_role: str, city: str, channel: str) -> list[dict[str, Any]]:
        if channel == "lightrag" and fail_lightrag:
            raise RetryableToolError("LightRAG service timeout (simulated fault)")
        return [
            {
                "source_id": "JD1",
                "title": f"{target_role}（上海）",
                "city": city or "上海",
                "content": "岗位职责：负责大模型 Agent 与 RAG 检索系统研发，要求熟练掌握 Python、FastAPI 与 LangGraph，具备评测与上下文优化经验。",
            }
        ]

    def radar_searcher(target_role: str, city: str) -> list[dict[str, Any]]:
        if slow_radar_seconds:
            time.sleep(slow_radar_seconds)
        if fail_radar:
            raise RuntimeError("Radar upstream 503 (simulated fault)")
        return [{"title": f"某AI实验室 - {target_role}", "city": city or "上海", "status": "open"}]

    return CareerReportProviders(resume_loader=resume_loader, job_retriever=job_retriever, radar_searcher=radar_searcher)


# ==============================================================================
# S01: Minimal Loop + Self-Correction on Simulated Tool Error
# ==============================================================================
def test_s01_minimal_loop_and_error_self_correction(tmp_path: Path):
    providers = _sample_providers(fail_lightrag=True)

    def brain(turn: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if turn == 0:
            return ModelTurn(
                tool_calls=[ToolCallRequest(name="search_job_evidence", arguments={"target_role": "AI应用工程师", "city": "上海", "channel": "lightrag"})],
                prompt_tokens=120,
                completion_tokens=30,
            )
        if turn == 1:
            last = _last_tool_payload(messages)
            assert last["ok"] is False and last["status"] == "retryable_error"
            return ModelTurn(
                tool_calls=[ToolCallRequest(name="search_job_evidence", arguments={"target_role": "AI应用工程师", "city": "上海", "channel": "local"})],
                prompt_tokens=150,
                completion_tokens=35,
            )
        last = _last_tool_payload(messages)
        assert last["ok"] is True and last["data"]["channel"] == "local"
        return ModelTurn(content="LightRAG 超时后已自动切换 local 检索通道并获取 1 条有效 JD 证据。", prompt_tokens=180, completion_tokens=40)

    harness = create_career_report_harness(
        model=ScriptedModel(brain),
        workspace_dir=tmp_path,
        providers=providers,
        require_review=False,
    )
    harness.outcome_verifier = None  # Pure S01 loop verification
    try:
        result = harness.run("检索上海 AI应用工程师 的真实岗位要求")
        assert result.status == "succeeded"
        assert result.turns_used == 3
        assert result.tool_calls_used == 2
        assert "local" in result.final_answer
        assert len(harness.artifacts.list_refs("job_evidence")) == 1
    finally:
        harness.close()


# ==============================================================================
# S02: Tool Registry + Security Fence + Zero-Loop-Change Extensibility
# ==============================================================================
def test_s02_tool_registry_fence_and_dynamic_extension(tmp_path: Path):
    fence = WorkspaceFence(workspace_root=tmp_path, owner="alice")
    registry = ToolRegistry(fence=fence)
    call_counter = {"count": 0}

    def read_local(path: str, owner: str = "alice") -> Observation:
        safe = fence.check_path(path)
        call_counter["count"] += 1
        return Observation(ok=True, status="ok", summary=f"Read {safe.name}", data={"content": safe.read_text(encoding="utf-8")})

    (tmp_path / "notes.txt").write_text("career-ok", encoding="utf-8")
    registry.register(ToolSpec(name="read_workspace_file", description="Read file inside workspace", handler=read_local, idempotent=True))

    # Fault 1: Unregistered dangerous tool
    bad_tool = registry.execute("shell_exec", {"cmd": "rm -rf /"})
    assert bad_tool.ok is False and bad_tool.status == "fatal_error" and "unregistered_tool" in (bad_tool.error or "")

    # Fault 2: Path traversal outside workspace fence
    escape = registry.execute("read_workspace_file", {"path": "../../.env", "owner": "alice"})
    assert escape.ok is False and escape.status == "fatal_error" and "fence_violation" in (escape.error or "")

    # Fault 3: Cross-owner access
    cross_owner = registry.execute("read_workspace_file", {"path": "notes.txt", "owner": "bob"})
    assert cross_owner.ok is False and cross_owner.status == "fatal_error" and "fence_violation" in (cross_owner.error or "")

    # Valid call + idempotency cache hit
    ok1 = registry.execute("read_workspace_file", {"path": "notes.txt", "owner": "alice"})
    ok2 = registry.execute("read_workspace_file", {"path": "notes.txt", "owner": "alice"})
    assert ok1.ok is True and ok1.data["content"] == "career-ok"
    assert ok2.ok is True and "reused_idempotent_result" in ok2.warnings
    assert call_counter["count"] == 1


# ==============================================================================
# S03: Todo Checklist + Single In-Progress Rule + Drift Nudge
# ==============================================================================
def test_s03_todo_single_active_and_drift_nudge(tmp_path: Path):
    saw_drift_reminder = {"flag": False}

    def brain(turn: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if any("<harness-reminder>" in str(m.get("content", "")) for m in messages):
            saw_drift_reminder["flag"] = True
        if turn == 0:
            # Fault: try setting TWO items in_progress simultaneously
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="todo_write",
                        arguments={
                            "items": [
                                {"id": "1", "text": "读简历", "status": "in_progress"},
                                {"id": "2", "text": "查岗位", "status": "in_progress"},
                            ]
                        },
                    )
                ]
            )
        if turn == 1:
            assert _last_tool_payload(messages)["error"] == "multiple_in_progress_todos"
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="todo_write",
                        arguments={
                            "items": [
                                {"id": "1", "text": "读简历", "status": "in_progress"},
                                {"id": "2", "text": "查岗位", "status": "pending"},
                            ]
                        },
                    )
                ]
            )
        if turn in {2, 3, 4}:
            # 3 consecutive turns without updating todo -> triggers invisible harness nudge
            return ModelTurn(tool_calls=[ToolCallRequest(name="ping_step", arguments={"step": turn})])
        return ModelTurn(content="已收到漂移提醒并完成步骤。")

    harness = AgentHarness(
        model=ScriptedModel(brain),
        system_prompt="测试 Todo 漂移提醒",
        workspace_dir=tmp_path,
        budget=RunBudget(max_turns=10, todo_nudge_interval=3),
    )
    harness.registry.register(ToolSpec(name="ping_step", description="Step counter", handler=lambda step: {"step": step}))
    try:
        result = harness.run("执行多步骤规划")
        assert result.status == "succeeded"
        assert saw_drift_reminder["flag"] is True
        assert harness.todo is not None and harness.todo.nudge_count == 1
        assert any(ev.kind == "todo_drift_nudge" for ev in result.events)
    finally:
        harness.close()


# ==============================================================================
# S04: Subagent Context Isolation & Anti-Recursion Fence
# ==============================================================================
def test_s04_subagent_context_isolation_and_anti_recursion(tmp_path: Path):
    child_saw_blocked_recursion = {"blocked": False}

    def child_brain(turn: int, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ModelTurn:
        assert "spawn_subagent" not in {t["function"]["name"] for t in tools}
        if turn == 0:
            # Fault: child deliberately attempts recursive spawn_subagent
            return ModelTurn(tool_calls=[ToolCallRequest(name="spawn_subagent", arguments={"role": "grandchild", "objective": "loop"})])
        if turn == 1:
            last = _last_tool_payload(messages)
            assert last["ok"] is False and "unregistered_tool:spawn_subagent" in last["error"]
            child_saw_blocked_recursion["blocked"] = True
            return ModelTurn(tool_calls=[ToolCallRequest(name="search_job_evidence", arguments={"target_role": "AI应用工程师", "city": "上海", "channel": "local"})])
        if turn == 2:
            return ModelTurn(tool_calls=[ToolCallRequest(name="read_resume_profile", arguments={"resume_id": "baseline"})])
        return ModelTurn(content="子智能体核验结论：候选人 Python/RAG/LangGraph 技能与上海 AI 应用岗核心要求匹配。")

    def parent_brain(turn: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if turn == 0:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="spawn_subagent",
                        arguments={"role": "evidence_researcher", "objective": "独立调研岗位与简历匹配度"},
                    )
                ]
            )
        last = _last_tool_payload(messages)
        assert last["ok"] is True and "Python/RAG/LangGraph" in last["summary"]
        return ModelTurn(content="父智能体收到精简摘要并完成汇总。")

    harness = create_career_report_harness(
        model=ScriptedModel(parent_brain),
        workspace_dir=tmp_path,
        providers=_sample_providers(),
        subagent_model_factory=lambda _role: ScriptedModel(child_brain),
        require_review=False,
    )
    harness.outcome_verifier = None
    try:
        result = harness.run("派发子智能体完成调研")
        assert result.status == "succeeded"
        assert child_saw_blocked_recursion["blocked"] is True
        assert len(harness.subagent_runs) == 1
        # Child ran 4 turns (>=8 messages), while parent kept context super lean (only 5 messages total)
        assert harness.subagent_runs[0]["child_message_count"] >= 8
        assert len(harness.messages) == 5
    finally:
        harness.close()


# ==============================================================================
# S05: Progressive Skill Loading (Menu Upfront, Full SOP on Demand) + Fence
# ==============================================================================
def test_s05_progressive_skill_loading_and_fence(tmp_path: Path):
    harness = create_career_report_harness(
        model=ScriptedModel(lambda t, m, tools: ModelTurn(content="ok")),
        workspace_dir=tmp_path,
        providers=_sample_providers(),
        require_review=False,
    )
    try:
        system_text = harness.messages[0]["content"]
        # Tier 1: menu is injected, full SOP body is NOT injected
        assert "resume-evidence-audit" in system_text
        assert "job-grounding-check" in system_text
        assert "严禁补造简历原文未出现的公司" not in system_text

        # Tier 2: on-demand full load
        loaded = harness.registry.execute("load_skill", {"name": "resume-evidence-audit"})
        assert loaded.ok is True
        assert "严禁补造简历原文未出现的公司" in loaded.data["content"]

        # Fault: path traversal rejected
        bad = harness.registry.execute("load_skill", {"name": "../secret"})
        assert bad.ok is False and bad.status == "fatal_error" and bad.error == "skill_fence_violation"

        # Fault: unknown skill
        missing = harness.registry.execute("load_skill", {"name": "nonexistent-skill"})
        assert missing.ok is False and missing.status == "empty"
    finally:
        harness.close()


# ==============================================================================
# S06: Prompt-Cache-Friendly Context Compaction & Append-Time Artifact Offloading
# ==============================================================================
def test_s06_three_layer_context_compaction(tmp_path: Path):
    # Part A: Default cache_friendly=True preserves an immutable prefix across turns
    observed_prefixes: list[list[tuple[str, str]]] = []

    def cache_brain(turn: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        observed_prefixes.append([(m["role"], str(m.get("content", ""))) for m in messages])
        if turn < 4:
            return ModelTurn(
                tool_calls=[ToolCallRequest(name="heavy_read", arguments={"idx": turn})],
                prompt_tokens=600,
                cached_prompt_tokens=450 if turn > 0 else 0,
            )
        if turn == 4:
            return ModelTurn(tool_calls=[ToolCallRequest(name="compact_context", arguments={"focus": "保留关键证据 ID"})])
        return ModelTurn(content="前缀缓存友好模式验证完成。")

    harness = AgentHarness(
        model=ScriptedModel(cache_brain),
        system_prompt="前缀缓存友好压缩测试",
        workspace_dir=tmp_path / "cached",
        budget=RunBudget(
            max_turns=10,
            keep_recent_tool_turns=2,
            max_context_tokens=4000,
            cache_friendly=True,
            max_tool_result_chars=500,
        ),
        enable_todo=False,
    )
    harness.registry.register(
        ToolSpec(
            name="heavy_read",
            description="Return large payload",
            handler=lambda idx: Observation(
                ok=True,
                status="ok",
                summary=f"Chunk {idx}: 岗位证据摘要",
                data={"idx": idx, "blob": "X" * 2400},
            ),
        )
    )
    try:
        result = harness.run("运行前缀缓存友好任务")
        assert result.status == "succeeded"
        assert harness.compactor is not None
        # Oversized payloads were offloaded to ArtifactStore at append time (never bloated prefix)
        assert harness.compactor.offloaded_tool_results == 4
        # Before explicit compact_context (turns 0..4), message prefixes stayed 100% immutable!
        for prev_turn in range(0, 4):
            prev_prefix = observed_prefixes[prev_turn]
            next_prefix = observed_prefixes[prev_turn + 1][: len(prev_prefix)]
            assert next_prefix == prev_prefix, f"Prefix mutated between turn {prev_turn} and {prev_turn + 1}!"
        assert harness.compactor.micro_compacted_count == 0
        # Explicit compact_context archived transcript and compacted once
        assert harness.compactor.full_compaction_count == 1
        assert result.cached_prompt_tokens == 450 * 3
        # Full offloaded tool payload is intact on disk
        tool_artifacts = harness.artifacts.list_refs("tool_output")
        assert len(tool_artifacts) == 4
        assert len(harness.artifacts.read(tool_artifacts[0].artifact_id)["observation"]["data"]["blob"]) == 2400
    finally:
        harness.close()

    # Part B: cache_friendly=False enables legacy Layer-1 micro-compaction + Layer-2 threshold archive
    def legacy_brain(turn: int, _messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if turn < 5:
            return ModelTurn(tool_calls=[ToolCallRequest(name="heavy_read", arguments={"idx": turn})])
        return ModelTurn(content="传统微压缩验证完成。")

    legacy = AgentHarness(
        model=ScriptedModel(legacy_brain),
        system_prompt="传统三层压缩测试",
        workspace_dir=tmp_path / "legacy",
        budget=RunBudget(
            max_turns=10,
            keep_recent_tool_turns=2,
            max_context_tokens=1100,
            cache_friendly=False,
            max_tool_result_chars=5000,
        ),
        enable_todo=False,
    )
    legacy.registry.register(
        ToolSpec(
            name="heavy_read",
            description="Return large payload",
            handler=lambda idx: Observation(
                ok=True,
                status="ok",
                summary=f"Chunk {idx}: " + ("详细岗位职责与证据内容" * 35),
                data={"idx": idx, "blob": "X" * 2400},
                artifact_refs=[legacy.artifacts.save("chunk", {"idx": idx}, summary=f"chunk {idx}")],
            ),
        )
    )
    try:
        res_legacy = legacy.run("运行传统压缩任务")
        assert res_legacy.status == "succeeded"
        assert legacy.compactor is not None
        assert legacy.compactor.micro_compacted_count >= 1
        assert legacy.compactor.full_compaction_count >= 1
        archived = legacy.artifacts.read(legacy.compactor.archived_transcript_ids[0])
        assert len(archived["messages"]) >= 3
    finally:
        legacy.close()


# ==============================================================================
# Token Optimization: Verbatim Resume Evidence Digest in Decision & Planning
# ==============================================================================
def test_resume_evidence_digest_deduplicates_career_decision_and_planning():
    from backend.advisor.agents.action_planning import ActionPlanningAgent
    from backend.advisor.agents.career_decision import CareerDecisionAgent
    from backend.advisor.utils.resume_digest import build_resume_evidence_digest

    filler = "常规课程作业与社团活动过程记录，此处省略无关细节。" * 120
    raw_resume = (
        "姓名：张三\n"
        "教育背景：2022.09 - 2026.06 某大学 计算机科学与技术 本科\n"
        "专业技能：Python、FastAPI、LangGraph、SQLite、RAG 检索评测\n"
        "项目经历：独立完成职业规划 RAG 问答系统，构建 200 条 JD 评测集并优化召回。\n"
        + filler
    )
    resume_analysis = {
        "status": "ok",
        "data": {
            "highlights": ["具备 Python、FastAPI 与 RAG 实战经验"],
            "missing_information": ["缺少高并发线上压测指标"],
            "experiences": [
                {
                    "title": "职业规划 RAG 问答系统",
                    "source_quote": "独立完成职业规划 RAG 问答系统，构建 200 条 JD 评测集并优化召回。",
                }
            ],
        },
    }

    digest = build_resume_evidence_digest(raw_resume, resume_analysis)
    assert digest["mode"] == "evidence_digest"
    assert digest["sent_chars"] < digest["raw_chars"] * 0.5
    assert digest["saved_chars"] > 2000
    assert "独立完成职业规划 RAG 问答系统，构建 200 条 JD 评测集并优化召回。" in digest["content"]
    # Every excerpt segment in digest is a verbatim substring of raw_resume
    for segment in digest["content"].split("\n...\n"):
        assert segment in raw_resume

    # Fallback: when resume_analysis failed, full raw_resume is kept safely
    fallback = build_resume_evidence_digest(raw_resume, {"status": "model_error", "data": {}})
    assert fallback["mode"] == "full_fallback"
    assert fallback["content"] == raw_resume

    # Verify CareerDecisionAgent sends digest to LLM while keeping full raw_resume in prepared["sources"]
    decision_payload = {
        "raw_resume": raw_resume,
        "resume_analysis": resume_analysis,
        "targets": [
            {
                "target_id": "T1",
                "title": "AI应用工程师",
                "job_analysis": {
                    "status": "ok",
                    "sources": [{"chunk_id": "JD1", "content": "要求熟练掌握 Python、FastAPI 与 RAG 检索系统研发。", "file_path": "jobs.txt#record=1"}],
                    "data": {
                        "summary": "岗位要求",
                        "findings": [
                            {
                                "category": "skill",
                                "requirement": "required",
                                "statement": "熟练掌握 Python 与 RAG 检索系统研发",
                                "evidence": [{"chunk_id": "JD1", "quote": "要求熟练掌握 Python、FastAPI 与 RAG 检索系统研发。"}],
                            }
                        ],
                        "related_roles": [],
                        "source_assessments": [{"chunk_id": "JD1", "relevance": "direct", "reason": "直接对应", "quote": "要求熟练掌握 Python、FastAPI 与 RAG 检索系统研发。"}],
                        "limitations": [],
                    },
                },
            }
        ],
    }
    decision_agent = CareerDecisionAgent(model=None)
    prepared = decision_agent.prepare(decision_payload)
    # Local verification source retains full raw_resume
    full_r1 = next(s["content"] for s in prepared["sources"] if s["source_id"] == "R1")
    assert full_r1 == raw_resume
    # LLM-bound prompt receives compact verbatim digest
    llm_input = json.loads(decision_agent.make_inputs(prepared)["messages"][0].content)
    prompt_r1 = next(s["content"] for s in llm_input["sources"] if s["source_id"] == "R1")
    assert prompt_r1 == digest["content"]
    assert len(prompt_r1) < len(raw_resume) * 0.5
    assert "resume_prompt_note" in llm_input

    # Verify ActionPlanningAgent also sends compact digest to LLM
    from datetime import date, timedelta

    decision_result = {
        "status": "ok",
        "data": {
            "summary": "候选人具备 Python 与 RAG 经验，建议推进 AI应用工程师。",
            "assessments": [
                {
                    "target_id": "T1",
                    "decision": "recommended",
                    "conclusion": "核心技术栈匹配",
                    "checks": [
                        {
                            "check_id": "C1",
                            "requirement": "Python 与 RAG 研发能力",
                            "kind": "capability",
                            "importance": "required",
                            "status": "supported",
                            "job_evidence": [{"source_id": "T1JD1", "quote": "要求熟练掌握 Python、FastAPI 与 RAG 检索系统研发。"}],
                            "candidate_evidence": [{"source_id": "R1", "quote": "独立完成职业规划 RAG 问答系统，构建 200 条 JD 评测集并优化召回。"}],
                            "reasoning": "简历项目直接验证了 Python 与 RAG 检索系统实践。",
                        }
                    ],
                }
            ],
            "next_actions": [],
            "followup_questions": [],
            "limitations": [],
            "evidence_requests": [],
        },
    }
    planning_agent = ActionPlanningAgent(model=None)
    plan_prepared = planning_agent.prepare(
        {
            "decision_input": decision_payload,
            "decision_result": decision_result,
            "target_id": "T1",
            "constraints": {"weekly_hours": 8, "deadline": (date.today() + timedelta(days=30)).isoformat()},
        }
    )
    plan_llm_input = json.loads(planning_agent.make_inputs(plan_prepared)["messages"][0].content)
    plan_r1 = next(s["content"] for s in plan_llm_input["sources"] if s["source_id"] == "R1")
    assert plan_r1 == digest["content"]
    assert len(plan_r1) < len(raw_resume) * 0.5


def test_resume_grounding_handles_markdown_bold_and_bilingual_agent_alias():
    from backend.advisor.utils.resume_grounding import verify_resume_grounding

    raw_resume = (
        "- **SCI 论文（第一作者）：**Computers and Electronics in Agriculture（中科院一区，在投）— Multi-Agent 相关\n"
        "- SP-LoRA：面向跨专科医学问答的共享–私有低秩微调 | 2025.05–2025.11\n"
        "- **人工智能：**具备LangGraph、Dify 多智能体开发、RAG 系统构建与MCP 工具调用经验。\n"
    )
    prepared = {"raw_resume": raw_resume, "additional_evidence": "", "education_context": "", "preferences": ""}
    data = {
        "dimensions": [
            {
                "evidence": [
                    {
                        "source": "raw_resume",
                        "status": "clear",
                        "quote": "SCI 论文（第一作者）：Computers and Electronics in Agriculture（中科院一区，在投）- Multi-Agent 相关",
                    },
                    {
                        "source": "raw_resume",
                        "status": "clear",
                        "quote": "SP-LoRA：面向跨专科医学问答的共享-私有低秩微调 | 2025.05-2025.11",
                    },
                ]
            }
        ],
        "career_profile": [
            {
                "field": "strengths",
                "value": "具备 Agent 与多智能体系统开发经验",
                "source": "raw_resume",
                "quote": "人工智能：具备LangGraph、Dify 多智能体开发、RAG 系统构建与MCP 工具调用经验。",
            }
        ],
    }
    assert verify_resume_grounding(data, prepared) == []

    # Real unsupported technical claim (e.g. SP-LoRA not present in quote) must still be caught!
    bad_data = {
        "career_profile": [
            {
                "field": "strengths",
                "value": "设计 SP-LoRA 架构",
                "source": "raw_resume",
                "quote": "人工智能：具备LangGraph、Dify 多智能体开发、RAG 系统构建与MCP 工具调用经验。",
            }
        ]
    }
    errs = verify_resume_grounding(bad_data, prepared)
    assert any("SP-LoRA" in err for err in errs)


# ==============================================================================
# S07: Task DAG with blockedBy Auto-Unlocking, Persistence & Cycle Rejection
# ==============================================================================
def test_s07_task_dag_dependencies_and_faults(tmp_path: Path):
    store = TaskGraphStore(tmp_path / "tasks")
    t1 = store.create("简历证据梳理").data["task"]["id"]
    t2 = store.create("目标岗位证据检索").data["task"]["id"]
    t3 = store.create("职业方向决策", blocked_by=[t1, t2]).data["task"]["id"]
    t4 = store.create("行动规划合成", blocked_by=[t3]).data["task"]["id"]

    # Fault 1: attempting to start blocked task_3 before upstream finishes
    blocked = store.update(t3, status="in_progress")
    assert blocked.ok is False and blocked.error == "task_blocked"

    # Fault 2: attempting to create a cyclic dependency (t1 blocked_by t4)
    cycle = store.update(t1, blocked_by=[t4])
    assert cycle.ok is False and cycle.error == "cyclic_dependency"

    # Complete t1 -> t3 still blocked by t2
    u1 = store.update(t1, status="completed", result_summary="简历梳理完成")
    assert u1.ok is True and u1.data["unlocked"] == []
    assert store.get(t3).data["task"]["blocked_by"] == [t2]

    # Complete t2 -> t3 automatically unlocks!
    u2 = store.update(t2, status="completed", result_summary="岗位证据完成")
    assert u2.ok is True and u2.data["unlocked"] == [t3]
    assert store.get(t3).data["task"]["blocked_by"] == []

    # Reload from disk (simulating process restart) -> DAG state persists cleanly
    reloaded = TaskGraphStore(tmp_path / "tasks")
    assert t3 in reloaded.list_tasks().data["ready"]
    assert reloaded.update(t3, status="in_progress").ok is True


# ==============================================================================
# S08: Non-Blocking Background Task Execution & Failure Isolation
# ==============================================================================
def test_s08_background_task_nonblocking_and_failure_isolation(tmp_path: Path):
    saw_bg_notification = {"flag": False}

    def brain(turn: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if any("<background-notifications>" in str(m.get("content", "")) for m in messages):
            saw_bg_notification["flag"] = True
        if turn == 0:
            # Launch slow radar in background (non-blocking)
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="background_run",
                        arguments={"tool_name": "search_recruitment_radar", "arguments": {"target_role": "AI应用工程师", "city": "上海"}},
                    )
                ]
            )
        if turn == 1:
            # Do concurrent work immediately while radar is still running!
            return ModelTurn(tool_calls=[ToolCallRequest(name="read_resume_profile", arguments={"resume_id": "baseline"})])
        if turn == 2 and not saw_bg_notification["flag"]:
            # Brief wait step if thread hasn't finished yet
            time.sleep(0.15)
            return ModelTurn(tool_calls=[ToolCallRequest(name="task_list", arguments={})])
        return ModelTurn(content="后台招聘雷达结果已自动注入并整合。")

    harness = create_career_report_harness(
        model=ScriptedModel(brain),
        workspace_dir=tmp_path,
        providers=_sample_providers(slow_radar_seconds=0.08),
        require_review=False,
    )
    harness.outcome_verifier = None
    try:
        # Fault check: approval_required tool cannot be run in background
        bad_bg = harness.registry.execute("background_run", {"tool_name": "request_human_review", "arguments": {}})
        assert bad_bg.ok is False and bad_bg.error == "background_approval_forbidden"

        result = harness.run("后台跑招聘雷达，同时先分析我的简历")
        assert result.status == "succeeded"
        assert saw_bg_notification["flag"] is True
        assert any(ev.kind == "background_completed" for ev in result.events)
    finally:
        harness.close()

    # Fault check: failing background task is isolated as a failed notification without crashing loop
    harness_fail = create_career_report_harness(
        model=ScriptedModel(lambda t, m, tools: ModelTurn(content="ok")),
        workspace_dir=tmp_path / "fail_bg",
        providers=_sample_providers(fail_radar=True),
        require_review=False,
    )
    try:
        submitted = harness_fail.background.submit("search_recruitment_radar", {"target_role": "AI", "city": "上海"})
        assert submitted.ok is True
        notes = harness_fail.background.wait_all(timeout=2.0)
        assert len(notes) == 1 and notes[0]["status"] == "failed"
    finally:
        harness_fail.close()


# ==============================================================================
# S10: Approval Gate (Pause -> Reject / Edit-Approve -> Resume)
# ==============================================================================
def test_s10_approval_pause_reject_and_edit_resume(tmp_path: Path):
    # Case A: User rejects approval -> agent adapts without executing gated action
    def reject_brain(turn: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if turn == 0:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="request_human_review",
                        arguments={"recommended_target": "算法岗", "alternatives": ["AI应用工程师"], "rationale": "备选比较", "weekly_hours": 20},
                    )
                ]
            )
        last = _last_tool_payload(messages)
        assert last["status"] == "cancelled" and last["error"] == "approval_rejected"
        return ModelTurn(content="用户已拒绝该方向，已停止推进算法岗并等待新偏好。")

    h_reject = create_career_report_harness(
        model=ScriptedModel(reject_brain),
        workspace_dir=tmp_path / "reject",
        providers=_sample_providers(),
        require_review=False,
    )
    h_reject.outcome_verifier = None
    try:
        paused = h_reject.run("请帮我确认方向")
        assert paused.status == "waiting_approval" and paused.pending_approval_id is not None
        resumed = h_reject.resume_approval(paused.pending_approval_id, decision="rejected", note="不想做纯算法")
        assert resumed.status == "succeeded"
        assert len(h_reject.artifacts.list_refs("review_confirmation")) == 0
    finally:
        h_reject.close()

    # Case B: User edits weekly_hours (20 -> 8) and approves -> edited value persisted!
    def edit_brain(turn: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if turn == 0:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="request_human_review",
                        arguments={"recommended_target": "AI应用工程师", "alternatives": [], "rationale": "匹配度最高", "weekly_hours": 20},
                    )
                ]
            )
        last = _last_tool_payload(messages)
        assert last["ok"] is True and last["data"]["weekly_hours"] == 8
        return ModelTurn(content="已按用户修订后的每周 8 小时确认方向。")

    h_edit = create_career_report_harness(
        model=ScriptedModel(edit_brain),
        workspace_dir=tmp_path / "edit",
        providers=_sample_providers(),
        require_review=False,
    )
    h_edit.outcome_verifier = None
    try:
        paused = h_edit.run("确认 AI应用工程师 方向")
        assert paused.status == "waiting_approval" and paused.pending_approval_id is not None
        resumed = h_edit.resume_approval(
            paused.pending_approval_id,
            decision="edited",
            edited_arguments={"recommended_target": "AI应用工程师", "alternatives": [], "rationale": "匹配度最高", "weekly_hours": 8},
            note="每周只能投入8小时",
        )
        assert resumed.status == "succeeded"
        refs = h_edit.artifacts.list_refs("review_confirmation")
        assert len(refs) == 1 and h_edit.artifacts.read(refs[0].artifact_id)["weekly_hours"] == 8
    finally:
        h_edit.close()


# ==============================================================================
# Safety Guards: No-Progress Loop Stop + Budget Exhaustion + Anti-Fake-Completion
# ==============================================================================
def test_guard_no_progress_loop_and_budget_exhaustion(tmp_path: Path):
    # Fault 1: Stuck repeating identical failing call -> blocked by no-progress guard
    stuck_model = ScriptedModel(
        lambda t, m, tools: ModelTurn(
            tool_calls=[ToolCallRequest(name="search_job_evidence", arguments={"target_role": "不存在的岗位", "city": "火星", "channel": "lightrag"})]
        )
    )
    h_stuck = create_career_report_harness(
        model=stuck_model,
        workspace_dir=tmp_path / "stuck",
        providers=_sample_providers(fail_lightrag=True),
        budget=RunBudget(max_turns=10, max_no_progress_turns=2),
        require_review=False,
    )
    try:
        res = h_stuck.run("检索不存在的岗位")
        assert res.status == "blocked"
        assert res.stop_reason == "no_progress_repeated_tool_outcome"
        assert res.turns_used == 3
    finally:
        h_stuck.close()

    # Fault 2: Exceeding max_turns budget -> budget_exhausted
    endless_model = ScriptedModel(
        lambda t, m, tools: ModelTurn(tool_calls=[ToolCallRequest(name="counter_tool", arguments={"n": t})])
    )
    h_budget = AgentHarness(
        model=endless_model,
        system_prompt="预算耗尽测试",
        workspace_dir=tmp_path / "budget",
        budget=RunBudget(max_turns=3, max_tool_calls=20),
        enable_todo=False,
    )
    h_budget.registry.register(ToolSpec(name="counter_tool", description="Count", handler=lambda n: {"n": n}))
    try:
        res = h_budget.run("一直执行")
        assert res.status == "budget_exhausted"
        assert res.turns_used == 3
    finally:
        h_budget.close()


def test_guard_anti_fake_completion_verifier(tmp_path: Path):
    # Fault: Model claims report is complete without calling ANY tools!
    liar_model = ScriptedModel(lambda t, m, tools: ModelTurn(content="职业规划报告已全部生成完成，祝你求职顺利！"))
    harness = create_career_report_harness(
        model=liar_model,
        workspace_dir=tmp_path,
        providers=_sample_providers(),
        require_review=True,
    )
    try:
        res = harness.run("帮我生成上海 AI 应用岗职业规划报告")
        assert res.status == "verification_failed"
        assert res.stop_reason == "outcome_verification_failed"
        assert any("career_report" in err for err in res.verification_errors)
        assert any("job_evidence" in err for err in res.verification_errors)
        assert any("review_confirmation" in err for err in res.verification_errors)
        # Harness gave 1 correction chance before failing cleanly
        assert res.turns_used == 2
    finally:
        harness.close()


# ==============================================================================
# End-to-End Career Report Harness Integration (Multiple Simulated Faults!)
# ==============================================================================
def test_e2e_career_report_harness_with_fault_injection(tmp_path: Path):
    state: dict[str, Any] = {}

    def report_brain(turn: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if turn == 0:
            # S03 + S05: initialize Todo + load grounding skill on demand
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="todo_write",
                        arguments={
                            "items": [
                                {"id": "1", "text": "读取简历并后台启动雷达", "status": "in_progress"},
                                {"id": "2", "text": "检索并核验岗位引文", "status": "pending"},
                                {"id": "3", "text": "人工确认方向并合成报告", "status": "pending"},
                            ]
                        },
                    ),
                    ToolCallRequest(name="load_skill", arguments={"name": "job-grounding-check"}),
                ]
            )
        if turn == 1:
            # S08: launch slow radar in background + read resume concurrently
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(name="background_run", arguments={"tool_name": "search_recruitment_radar", "arguments": {"target_role": "AI应用工程师", "city": "上海"}}),
                    ToolCallRequest(name="read_resume_profile", arguments={"resume_id": "baseline"}),
                ]
            )
        if turn == 2:
            # Fault 1: primary lightrag channel times out!
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(name="search_job_evidence", arguments={"target_role": "AI应用工程师", "city": "上海", "channel": "lightrag"})
                ]
            )
        if turn == 3:
            assert _last_tool_payload(messages)["status"] == "retryable_error"
            # Self-correct to local fallback channel
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(name="search_job_evidence", arguments={"target_role": "AI应用工程师", "city": "上海", "channel": "local"})
                ]
            )
        if turn == 4:
            payload = _last_tool_payload(messages)
            state["evidence_id"] = payload["artifact_refs"][0]["artifact_id"]
            # Fault 2: model cites a hallucinated quote -> caught by deterministic verifier!
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="verify_evidence_quotes",
                        arguments={
                            "evidence_artifact_id": state["evidence_id"],
                            "claims": [{"source_id": "JD1", "quote": "要求10年C++内核开发经验"}],
                        },
                    )
                ]
            )
        if turn == 5:
            assert _last_tool_payload(messages)["error"] == "quote_grounding_failed"
            # Self-correct with exact verbatim quote from JD1
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="verify_evidence_quotes",
                        arguments={
                            "evidence_artifact_id": state["evidence_id"],
                            "claims": [{"source_id": "JD1", "quote": "熟练掌握 Python、FastAPI 与 LangGraph"}],
                        },
                    )
                ]
            )
        if turn == 6:
            assert _last_tool_payload(messages)["ok"] is True
            # S10: pause for human confirmation before synthesizing final report
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="request_human_review",
                        arguments={
                            "recommended_target": "AI应用工程师",
                            "alternatives": ["后端工程师"],
                            "rationale": "简历中的 Python/FastAPI/RAG/LangGraph 经验与上海 JD1 原文要求高度一致",
                            "weekly_hours": 8,
                        },
                    )
                ]
            )
        if turn == 7:
            assert _last_tool_payload(messages)["ok"] is True
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="synthesize_career_report",
                        arguments={
                            "selected_target": "AI应用工程师",
                            "summary": "基于简历证据与上海真实 JD 核验，推荐主攻 AI 应用工程师方向，每周投入 8 小时补齐评测与上下文工程项目案例。",
                            "evidence_artifact_ids": [state["evidence_id"]],
                            "action_steps": ["第1-2周：完善 RAG 召回评测集", "第3-4周：补齐 Agent Harness 故障恢复压测与简历量化表达"],
                        },
                    )
                ]
            )
        return ModelTurn(content="上海 AI 应用工程师职业规划报告已完成核验、用户确认与 Artifact 落盘。")

    harness = create_career_report_harness(
        model=ScriptedModel(report_brain),
        workspace_dir=tmp_path,
        providers=_sample_providers(fail_lightrag=True, slow_radar_seconds=0.02),
        require_review=True,
    )
    try:
        paused = harness.run("三个月内转上海 AI 应用工程师，每周投入 8 小时，请生成有证据支撑的职业规划报告")
        assert paused.status == "waiting_approval" and paused.pending_approval_id is not None

        # While the user reviews the approval card, the background radar task finishes
        time.sleep(0.05)

        final = harness.resume_approval(paused.pending_approval_id, decision="approved", note="同意主攻 AI 应用工程师")
        assert final.status == "succeeded"
        assert final.verification_errors == []
        assert len(harness.artifacts.list_refs("career_report")) == 1
        assert len(harness.artifacts.list_refs("job_evidence")) == 1
        assert len(harness.artifacts.list_refs("review_confirmation")) == 1
        report_data = harness.artifacts.read(harness.artifacts.list_refs("career_report")[0].artifact_id)
        assert report_data["selected_target"] == "AI应用工程师"
        assert any(ev.kind == "background_completed" for ev in final.events)
    finally:
        harness.close()


def test_action_plan_week_overflow_diagnostics_and_reduced_plan_auto_repair():
    from backend.advisor.agents.action_planning import verify_action_plan
    from backend.advisor.schemas.action_planning import ActionPlan
    from backend.services.report.planning import repair_reduced_dependencies

    prepared = {
        "target": {"target_id": "T1", "target_type": "role", "title": "AI Agent 开发"},
        "assessment": {
            "target_id": "T1",
            "decision": "conditional",
            "checks": [
                {"check_id": "C1", "kind": "skill", "importance": "required", "status": "partial"},
            ],
            "exploration": {},
        },
        "sources": [{"source_id": "R1", "kind": "resume", "content": "有 Python 与 RAG 项目经历"}],
        "constraints": {"weekly_hours": 10, "budget": 0},
        "weeks": [
            {"week": 1, "start_date": "2026-12-01", "end_date": "2026-12-07", "days": 7, "hours_capacity": 10.0},
            {"week": 2, "start_date": "2026-12-08", "end_date": "2026-12-11", "days": 4, "hours_capacity": 10.0 * 4 / 7},
        ],
    }

    overflow_plan = ActionPlan.model_validate(
        {
            "summary": "两周完成核心能力盘点与整理。",
            "tasks": [
                {
                    "task_id": "A1",
                    "check_id": "C1",
                    "stage": "盘点",
                    "kind": "document",
                    "title": "梳理已有 Python 与 RAG 项目代码",
                    "week": 1,
                    "hours": 3,
                    "cost": 0,
                    "depends_on": [],
                    "deliverable": "项目模块清单",
                    "acceptance_criteria": "列出核心模块和已有运行记录",
                },
                {
                    "task_id": "A2",
                    "check_id": "C1",
                    "stage": "验证",
                    "kind": "document",
                    "title": "补充已有项目评测说明",
                    "week": 1,
                    "hours": 3,
                    "cost": 0,
                    "depends_on": ["A1"],
                    "deliverable": "评测记录文档",
                    "acceptance_criteria": "核对评测指标与复现步骤",
                },
                {
                    "task_id": "A3",
                    "check_id": "C1",
                    "stage": "复盘",
                    "kind": "document",
                    "title": "整理面试案例问答",
                    "week": 2,
                    "hours": 6,
                    "cost": 0,
                    "depends_on": ["A2"],
                    "deliverable": "项目问答提纲",
                    "acceptance_criteria": "覆盖架构取舍与异常处理",
                },
            ],
            "reduced_plan": {
                "weekly_hours": 5,
                "keep_task_ids": ["A1", "A2"],
                "reason": "优先保留第一周的梳理与评测。",
            },
            "deferred_actions": [],
            "limitations": [],
            "development_roadmap": [],
        }
    )

    errors = verify_action_plan(overflow_plan, prepared)
    assert any("第 2 周工时超出可用时间：当前任务合计 6 小时（A3(6h)），上限 5.71 小时" in err for err in errors)
    assert any("缩减方案第 1 周工时超出可用时间：保留任务合计 6 小时（A1(3h) + A2(3h)），上限 5 小时" in err for err in errors)
    # Main plan still has week-2 overflow, so reduced_plan repair should not mask it
    assert repair_reduced_dependencies(overflow_plan, prepared) is None

    # Once week 2 fits within 5.71h, pure reduced_plan overflow (6h > 5h) is repaired deterministically
    overflow_plan.tasks[2].hours = 5
    adjustment = repair_reduced_dependencies(overflow_plan, prepared)
    assert adjustment is not None
    assert adjustment["kept_task_ids"] == ["A1"]
    assert adjustment["deferred_task_ids"] == ["A2"]
    assert verify_action_plan(overflow_plan, prepared) == []


def test_career_decision_and_action_planning_make_inputs_compact_unusable_job_sources():
    import json
    from backend.advisor.agents.career_decision import CareerDecisionAgent
    from backend.advisor.agents.action_planning import ActionPlanningAgent

    prepared_cd = {
        "sources": [
            {"source_id": "R1", "kind": "resume", "content": "完整简历原文"},
            {
                "source_id": "T1JD1",
                "kind": "job",
                "target_id": "T1",
                "content": "熟悉 Python 和 Agent 编排",
                "chunk_id": "chunk-1",
                "file_path": "/secret/path.txt",
                "metadata": {"city": "杭州", "unverified_conditions": ["发布日期未核实"]},
                "usable_for_requirements": True,
                "requirement_evidence": [{"quote": "熟悉 Python 和 Agent 编排", "requirement": "required", "statement": "Python/Agent", "category": "skill"}],
            },
            {
                "source_id": "T1JD2",
                "kind": "job",
                "target_id": "T1",
                "content": "无关的行政岗位大段冗余文本" * 40,
                "chunk_id": "chunk-2",
                "file_path": "/secret/path2.txt",
                "metadata": {},
                "usable_for_requirements": False,
                "requirement_evidence": [],
            },
        ],
        "targets": [
            {
                "target_id": "T1",
                "title": "AI Agent 开发",
                "target_type": "direction",
                "source_ids": ["T1JD1", "T1JD2"],
                "requirement_source_ids": ["T1JD1"],
                "retrieval_scope": {},
                "job_analysis": {
                    "summary": "Agent 方向岗位总结",
                    "findings": [{"category": "skill", "requirement": "required", "statement": "Python/Agent", "evidence": [{"chunk_id": "T1JD1", "quote": "熟悉 Python 和 Agent 编排"}]}],
                    "related_roles": [{"role": "冗余相似岗"}],
                    "source_assessments": [{"chunk_id": "T1JD2", "reason": "无关"}],
                    "limitations": [],
                },
            }
        ],
        "_resume_digest": {"mode": "evidence_digest", "content": "精简简历证据"},
    }
    cd_agent = CareerDecisionAgent(model=None)
    cd_payload = json.loads(cd_agent.make_inputs(prepared_cd)["messages"][0].content)
    cd_source_ids = [s["source_id"] for s in cd_payload["sources"]]
    assert cd_source_ids == ["R1", "T1JD1"]
    assert "file_path" not in cd_payload["sources"][1]
    assert cd_payload["targets"][0]["omitted_unusable_job_sources"] == 1
    # Original prepared dict must remain untouched for local verify_career_decision
    assert len(prepared_cd["sources"]) == 3

    prepared_ap = {
        "target": prepared_cd["targets"][0],
        "assessment": {"target_id": "T1", "decision": "conditional", "checks": []},
        "sources": prepared_cd["sources"],
        "constraints": {"weekly_hours": 10, "budget": 0},
        "weeks": [],
        "recruitment_context": {
            "status": "ok",
            "findings": [
                {
                    "reference": "search:S1",
                    "title": "某厂 Agent 实习",
                    "url": "https://example.com/long",
                    "match_status": "needs_confirmation",
                    "evidence_kind": "read_page",
                    "published_at": None,
                    "verification_details": {"huge": "blob"},
                    "evidence_quotes": ["很长的引文" * 30],
                    "unverified_conditions": ["发布日期未核实"],
                }
            ],
            "limitations": [],
        },
        "_resume_digest": {"mode": "evidence_digest", "content": "精简简历证据"},
    }
    ap_agent = ActionPlanningAgent(model=None)
    ap_payload = json.loads(ap_agent.make_inputs(prepared_ap)["messages"][0].content)
    assert [s["source_id"] for s in ap_payload["sources"]] == ["R1", "T1JD1"]
    assert "requirement_evidence" not in ap_payload["sources"][1]
    assert "findings" not in ap_payload["target"]
    assert "evidence_quotes" not in ap_payload["recruitment_context"]["findings"][0]
