"""Phase 4B Career Agent evaluation suite: Section 8.3 dynamic trajectories & Section 11.1 E01-E15."""
from __future__ import annotations

import json
import time
from typing import Any, Callable

import pytest

from backend.advisor.harness import (
    AgentHarness,
    ArtifactStore,
    FenceViolationError,
    ModelTurn,
    RunBudget,
    SqliteCheckpointStore,
    ToolCallRequest,
    ToolRegistry,
    WorkspaceFence,
)
from services import career, db, llm_env, recruitment_pipeline
from services.agent import (
    CAREER_AGENT_TOOL_NAMES,
    CareerAgentService,
    career_agent_outcome_verifier,
    register_career_agent_tools,
)
from services.user_state import _load_user_state, _save_user_state


class ScriptedCareerModel:
    """Deterministic programmable ChatModel for trajectory and evaluation tests."""

    def __init__(self, handler: Callable[[int, list[dict[str, Any]], list[dict[str, Any]]], ModelTurn]):
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    def generate(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ModelTurn:
        idx = len(self.calls)
        self.calls.append({"turn": idx, "messages": list(messages), "tool_count": len(tools)})
        return self.handler(idx, messages, tools)


def _last_tool_payload(messages: list[dict[str, Any]]) -> dict[str, Any]:
    for msg in reversed(messages):
        if msg.get("role") == "tool":
            try:
                return json.loads(str(msg.get("content") or "{}"))
            except json.JSONDecodeError:
                return {}
    return {}


def _tool_sequence(events: list[dict[str, Any]] | list[Any]) -> list[str]:
    names: list[str] = []
    for ev in events:
        kind = ev["kind"] if isinstance(ev, dict) else ev.kind
        detail = ev["detail"] if isinstance(ev, dict) else ev.detail
        if kind == "tool_finished":
            names.append(str(detail.get("tool_name") or ""))
    return names


def _job_fixture(query: str, _city: str, limit: int) -> list[dict[str, Any]]:
    rows = [
        ("Python", "jd-py-1", "熟悉 FastAPI 接口开发与性能优化"),
        ("算法", "jd-algo-1", "了解 PyTorch DDP 梯度同步原理与多卡训练"),
        ("数据分析", "jd-sql-1", "熟练使用 SQL 窗口函数进行留存分析"),
        ("后端开发", "jd-redis-1", "掌握 Redis 缓存击穿与雪崩防护方案"),
        ("运维", "jd-k8s-1", "熟悉 K8s 编排部署"),
    ]
    return [{"id": key, "source": f"fixture#{key}", "text": text}
            for term, key, text in rows if term in query][:limit]


def _seed_tracker_tasks(owner: str, plan_items: list[dict[str, Any]], weekly_hours: float = 4.0) -> None:
    state = _load_user_state(owner)
    state["career_report"] = {
        "tracker": {
            "report_id": "rep-eval-1",
            "focus_role_name": "后端开发工程师",
            "weekly_hours": weekly_hours,
            "plan_items": plan_items,
            "checkpoints": [],
        }
    }
    _save_user_state(owner, state)


# ---------------------------------------------------------------------------
# Tool pack & outcome verifier sanity check
# ---------------------------------------------------------------------------


def test_tool_pack_registration_and_outcome_verifier(tmp_path, make_account):
    account = make_account("toolpack")
    ws = tmp_path / "ws"
    fence = WorkspaceFence(workspace_root=ws, owner=account.email)
    registry = ToolRegistry(fence=fence)
    artifacts = ArtifactStore(ws / "artifacts", owner=account.email)
    register_career_agent_tools(registry, owner=account.email, artifacts=artifacts, fence=fence)

    assert set(CAREER_AGENT_TOOL_NAMES).issubset(set(registry.names()))
    assert registry.get("propose_resume_revision").risk_level == "approval_required"
    assert registry.get("prepare_application").risk_level == "approval_required"
    assert registry.get("propose_plan_revision").risk_level == "approval_required"
    assert registry.get("propose_growth_task").idempotent is True
    assert registry.get("read_career_context").risk_level == "readonly"

    # Outcome verifier rejects model self-report with zero tool executions
    errors = career_agent_outcome_verifier(artifacts, [], "我已经完成了所有工作。")
    assert any("真实工具" in err for err in errors)

    # Outcome verifier rejects claiming auto-send
    errors_send = career_agent_outcome_verifier(artifacts, [], "已自动发送投递到目标公司。")
    assert any("自动发送" in err for err in errors_send)


# ---------------------------------------------------------------------------
# Section 8.3: Same goal "提升目标岗位竞争力" -> 4 distinct dynamic trajectories
# ---------------------------------------------------------------------------


def test_section_8_3_four_dynamic_trajectories_for_same_goal(tmp_path, make_account):
    goal = "提升目标岗位竞争力"
    service = CareerAgentService(base_dir=tmp_path / "agent_traj", job_searcher=_job_fixture)

    # Trajectory 1: Sufficient verified evidence -> check(supported) -> resume diff (approval) -> prepare_application (dry-run, approval)
    u1 = make_account("traj-sufficient")
    ev1 = career.record_career_evidence(
        u1.email,
        source_type="growth_task",
        source_id="proj-fastapi-1",
        quote="独立开发 FastAPI 服务并完成压测，QPS 达到 1200",
        verification_status="artifact_verified",
        target="Python后端",
        requirement="FastAPI接口开发",
    )

    def model_t1(idx: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(tool_calls=[ToolCallRequest(name="read_career_context", arguments={"target": "Python后端"})])
        if idx == 1:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="check_requirement",
                        arguments={
                            "target": "Python后端",
                            "requirement": "FastAPI接口开发",
                            "job_evidence_ids": ["jd-py-1"],
                            "job_evidence_text": "熟悉 FastAPI 接口开发与性能优化",
                            "personal_evidence_ids": [ev1["id"]],
                        },
                    )
                ]
            )
        if idx == 2:
            obs = _last_tool_payload(messages)
            assert obs["data"]["capability_status"] == "supported"
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="propose_resume_revision",
                        arguments={
                            "section": "项目经历",
                            "original_text": "参与后端接口编写",
                            "proposed_text": "独立开发 FastAPI 服务并完成压测，QPS 达到 1200",
                            "evidence_ids": [ev1["id"]],
                            "reason": "基于已核验成果量化描述",
                        },
                    )
                ]
            )
        if idx == 3:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="prepare_application",
                        arguments={
                            "job_title": "Python后端实习生",
                            "company": "示例科技",
                            "resume_version": "v2-diff",
                        },
                    )
                ]
            )
        return ModelTurn(content="已有充分已核验证据，已生成简历修改提案并准备本地申请材料包（未发送）。")

    m1 = ScriptedCareerModel(model_t1)
    r1 = service.start_run(u1.email, goal, model=m1)
    assert r1["status"] == "waiting_approval"
    r1 = service.resolve_approval(u1.email, r1["run_id"], r1["pending_approval_id"], decision="approved", model=m1)
    assert r1["status"] == "waiting_approval"
    r1 = service.resolve_approval(u1.email, r1["run_id"], r1["pending_approval_id"], decision="approved", model=m1)
    assert r1["status"] == "succeeded"
    seq1 = _tool_sequence(r1["events"])
    assert seq1 == ["read_career_context", "check_requirement", "propose_resume_revision", "prepare_application"]
    pkg_refs = [a for a in r1["artifacts"] if a["kind"] == "application_package"]
    assert len(pkg_refs) == 1

    # Trajectory 2: Missing proof -> check(evidence_missing) -> request_user_input -> resume with artifact -> read_existing_artifact -> re-check
    u2 = make_account("traj-missing")
    pre_run_id = "cagent_traj2"
    u2_ws = service.workspace_for(u2.email, pre_run_id)
    u2_artifacts = ArtifactStore(u2_ws / "artifacts", owner=u2.email)
    user_proof_ref = u2_artifacts.save(
        "user_uploaded_proof",
        {"project": "校园订餐接口", "detail": "使用 FastAPI 实现订单 CRUD 与 pytest 集成测试"},
        summary="用户补充的 FastAPI 项目代码说明",
    )

    def model_t2(idx: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(tool_calls=[ToolCallRequest(name="read_career_context", arguments={"target": "Python后端"})])
        if idx == 1:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="check_requirement",
                        arguments={
                            "target": "Python后端",
                            "requirement": "FastAPI接口开发",
                            "job_evidence_ids": ["jd-py-1"],
                            "job_evidence_text": "熟悉 FastAPI 接口开发",
                        },
                    )
                ]
            )
        if idx == 2:
            obs = _last_tool_payload(messages)
            assert obs["data"]["capability_status"] == "evidence_missing"
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="request_user_input",
                        arguments={
                            "prompt": "简历未体现 FastAPI 经历，请问是否实际做过并提供代码或记录？",
                            "missing_fields": ["fastapi_proof"],
                        },
                    )
                ]
            )
        if idx == 3:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="read_existing_artifact",
                        arguments={"artifact_id": user_proof_ref.artifact_id, "source_kind": "artifact"},
                    )
                ]
            )
        if idx == 4:
            obs = _last_tool_payload(messages)
            proof_text = json.dumps(obs["data"]["content"], ensure_ascii=False)
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="check_requirement",
                        arguments={
                            "target": "Python后端",
                            "requirement": "FastAPI接口开发",
                            "job_evidence_ids": ["jd-py-1"],
                            "job_evidence_text": "熟悉 FastAPI 接口开发",
                            "personal_evidence_text": proof_text,
                        },
                    )
                ]
            )
        return ModelTurn(content="已读取用户补充材料并完成复核，能力状态由 evidence_missing 更新为 partial。")

    m2 = ScriptedCareerModel(model_t2)
    r2 = service.start_run(u2.email, goal, model=m2, run_id=pre_run_id)
    assert r2["status"] == "waiting_user_input"
    assert "FastAPI" in (r2["pending_user_prompt"] or "")
    r2 = service.submit_user_input(
        u2.email,
        r2["run_id"],
        f"我做过，材料已保存为 {user_proof_ref.artifact_id}",
        extra_context={"artifact_id": user_proof_ref.artifact_id},
        model=m2,
    )
    assert r2["status"] == "succeeded"
    seq2 = _tool_sequence(r2["events"])
    assert seq2 == [
        "read_career_context",
        "check_requirement",
        "request_user_input",
        "read_existing_artifact",
        "check_requirement",
    ]

    # Trajectory 3: Confirmed gap -> propose_growth_task -> verify_task_artifact -> repractice_question
    u3 = make_account("traj-gap")
    career.record_career_evidence(
        u3.email, source_type="user_self_report", source_id="",
        quote="我没有实际做过分布式训练梯度同步实验。", requirement="分布式训练梯度同步",
    )
    holder: dict[str, str] = {}

    def model_t3(idx: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="check_requirement",
                        arguments={
                            "target": "算法工程",
                            "requirement": "分布式训练梯度同步",
                            "job_evidence_ids": ["jd-algo-1"],
                            "job_evidence_text": "了解 PyTorch DDP 梯度同步原理与多卡训练",
                            "candidate_confirmed_gap": True,
                        },
                    )
                ]
            )
        if idx == 1:
            obs = _last_tool_payload(messages)
            assert obs["data"]["capability_status"] == "confirmed_gap"
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="propose_growth_task",
                        arguments={
                            "title": "完成单机多进程 DDP 最小实验",
                            "requirement": "分布式训练梯度同步",
                            "deliverable": "DDP 训练脚本与梯度同步运行日志",
                            "acceptance_criteria": "提供可复现日志并解释 AllReduce 同步行为",
                            "hours": 2.0,
                            "source_finding_id": obs["data"]["finding_id"],
                        },
                    )
                ]
            )
        if idx == 2:
            obs = _last_tool_payload(messages)
            holder["task_id"] = obs["data"]["task_id"]
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="verify_task_artifact",
                        arguments={
                            "task_id": holder["task_id"],
                            "artifact_text": "已运行 torchrun 2进程 DDP 脚本，记录了各 rank loss 与 AllReduce 梯度同步耗时日志。",
                            "artifact_ref": "ddp_run.log",
                            "mark_task_done": True,
                            "target": "算法工程",
                        },
                    )
                ]
            )
        if idx == 3:
            obs = _last_tool_payload(messages)
            assert obs["data"]["evidence_status"] == "artifact_verified"
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="repractice_question",
                        arguments={
                            "question_id": "q-ddp-1",
                            "original_question": "请介绍你在多卡训练中处理梯度同步的经验",
                            "original_answer": "之前没有实际跑过分布式训练",
                            "task_id": holder["task_id"],
                            "target": "算法工程",
                            "requirement": "分布式训练梯度同步",
                        },
                    )
                ]
            )
        return ModelTurn(content="已完成差距任务核验并创建关联原问题的复练会话。")

    m3 = ScriptedCareerModel(model_t3)
    r3 = service.start_run(u3.email, goal, model=m3)
    assert r3["status"] == "waiting_approval"
    assert r3["pending_approval"]["tool_name"] == "verify_task_artifact"
    r3 = service.resolve_approval(u3.email, r3["run_id"], r3["pending_approval_id"], decision="approved", model=m3)
    assert r3["status"] == "succeeded"
    seq3 = _tool_sequence(r3["events"])
    assert seq3 == ["check_requirement", "propose_growth_task", "verify_task_artifact", "repractice_question"]

    # Trajectory 4: Empty job evidence -> search_job_evidence(empty) -> honest stop (no fake JD)
    u4 = make_account("traj-empty")

    def model_t4(idx: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="search_job_evidence",
                        arguments={"query": "火星殖民地架构师", "city": "火星"},
                    )
                ]
            )
        obs = _last_tool_payload(messages)
        assert obs["status"] == "empty"
        assert obs["data"]["insufficient_evidence"] is True
        return ModelTurn(content="本地岗位库没有相关岗位记录，证据不足，已诚实停止，未虚构岗位 JD。")

    m4 = ScriptedCareerModel(model_t4)
    r4 = service.start_run(u4.email, goal, model=m4, job_searcher=lambda q, c, l: [])
    assert r4["status"] == "succeeded"
    seq4 = _tool_sequence(r4["events"])
    assert seq4 == ["search_job_evidence"]

    # Confirm all 4 trajectories are genuinely distinct!
    distinct = {tuple(seq1), tuple(seq2), tuple(seq3), tuple(seq4)}
    assert len(distinct) == 4


# ---------------------------------------------------------------------------
# Section 11.1 Full E01-E15 Minimal End-to-End Evaluation Suite
# ---------------------------------------------------------------------------


def test_e01_no_goal_no_resume_one_sentence_experience(tmp_path, make_account):
    """E01: 无目标、无简历、仅一句经历 -> 能开始探索并按需追问."""
    u = make_account("e01")
    service = CareerAgentService(
        base_dir=tmp_path / "e01",
        job_searcher=lambda q, c, l: [
            {"id": "jd-da-1", "source": "local_export#1", "text": "数据分析实习生：负责数据清洗、统计报表和可视化"}
        ],
    )

    def model_fn(idx: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="discover_directions",
                        arguments={"experience": "我在数学建模比赛里负责用 Python 做数据清洗和画图。", "weekly_hours": 3},
                    )
                ]
            )
        obs = _last_tool_payload(messages)
        assert obs["status"] == "ok"
        assert len(obs["data"]["directions"]) >= 1
        assert obs["data"]["followup_questions"]
        if idx == 1:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="request_user_input",
                        arguments={"prompt": obs["data"]["followup_questions"][0]},
                    )
                ]
            )
        return ModelTurn(content="已基于你的单句经历启动探索并提出追问。")

    res = service.start_run(u.email, "我还不知道投什么岗位，只在数学建模做过数据清洗和画图。", model=ScriptedCareerModel(model_fn))
    assert res["status"] == "waiting_user_input"
    assert res["pending_user_prompt"]
    assert any(a["kind"] == "discovery_candidates" for a in res["artifacts"])


def test_e02_known_target_with_concrete_jd_bypasses_exploration(tmp_path, make_account):
    """E02: 已知目标、有具体 JD -> 直接进入分析，不强制探索."""
    u = make_account("e02")
    service = CareerAgentService(base_dir=tmp_path / "e02")

    def model_fn(idx: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="check_requirement",
                        arguments={
                            "target": "Java后端实习生",
                            "requirement": "Spring Boot 接口开发",
                            "job_evidence_ids": ["jd-user-pasted-1"],
                            "job_evidence_text": "要求熟悉 Spring Boot 接口开发与 MySQL 索引优化",
                            "personal_evidence_text": "使用 Spring Boot 开发过教务选课后端接口",
                        },
                    )
                ]
            )
        return ModelTurn(content="已直接对照你提供的具体 JD 完成要求核对，无需强制方向探索。")

    res = service.start_run(
        u.email, "目标明确：Java后端实习生。JD 原文：要求熟悉 Spring Boot 接口开发与 MySQL 索引优化。",
        model=ScriptedCareerModel(model_fn),
    )
    assert res["status"] == "succeeded"
    seq = _tool_sequence(res["events"])
    assert "check_requirement" in seq
    assert "discover_directions" not in seq


def test_e03_empty_job_library_explicit_insufficient_evidence(tmp_path, make_account):
    """E03: 岗位库没有相关结果 -> 明示证据不足，不生成虚构 JD."""
    u = make_account("e03")
    service = CareerAgentService(base_dir=tmp_path / "e03", job_searcher=lambda q, c, l: [])

    def model_fn(idx: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(
                tool_calls=[ToolCallRequest(name="search_job_evidence", arguments={"query": "量子园艺师", "city": "拉萨"})]
            )
        obs = _last_tool_payload(messages)
        assert obs["status"] == "empty"
        assert obs["data"]["jobs"] == []
        assert obs["data"]["insufficient_evidence"] is True
        return ModelTurn(content="本地岗位库无相关记录，证据不足，未生成虚构 JD。")

    res = service.start_run(u.email, "帮我查量子园艺师岗位要求", model=ScriptedCareerModel(model_fn))
    assert res["status"] == "succeeded"
    assert not any(a["kind"] == "job_evidence" for a in res["artifacts"])
    assert "证据不足" in res["final_answer"]


def test_e04_not_on_resume_but_done_is_evidence_missing_not_confirmed_gap(tmp_path, make_account):
    """E04: 简历未写但实际做过 -> evidence_missing + 追问补证，而非 confirmed_gap."""
    u = make_account("e04")
    service = CareerAgentService(base_dir=tmp_path / "e04", job_searcher=_job_fixture)

    def model_fn(idx: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="check_requirement",
                        arguments={
                            "target": "数据分析师",
                            "requirement": "SQL窗口函数分析",
                            "job_evidence_ids": ["jd-sql-1"],
                            "job_evidence_text": "熟练使用 SQL 窗口函数进行留存分析",
                        },
                    )
                ]
            )
        obs = _last_tool_payload(messages)
        assert obs["data"]["capability_status"] == "evidence_missing"
        assert obs["data"]["capability_status"] != "confirmed_gap"
        return ModelTurn(
            tool_calls=[
                ToolCallRequest(
                    name="request_user_input",
                    arguments={"prompt": "简历未写 SQL 窗口函数，请问你实际做过吗？如有请补充查询示例。"},
                )
            ]
        )

    res = service.start_run(u.email, "核对 SQL 窗口函数要求", model=ScriptedCareerModel(model_fn))
    assert res["status"] == "waiting_user_input"
    findings = career.list_career_findings(u.email, target="数据分析师")
    assert findings[0]["capability_status"] == "evidence_missing"


def test_e05_confirmed_gap_generates_growth_task_with_deliverable_and_criteria(tmp_path, make_account):
    """E05: 已确认能力差距 -> 生成有交付物及验收标准的成长任务."""
    u = make_account("e05")
    service = CareerAgentService(base_dir=tmp_path / "e05", job_searcher=_job_fixture)

    def model_fn(idx: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="check_requirement",
                        arguments={
                            "target": "后端开发",
                            "requirement": "Redis缓存击穿治理",
                            "job_evidence_ids": ["jd-redis-1"],
                            "job_evidence_text": "掌握 Redis 缓存击穿与雪崩防护方案",
                            "candidate_confirmed_gap": True,
                        },
                    )
                ]
            )
        if idx == 1:
            obs = _last_tool_payload(messages)
            assert obs["data"]["capability_status"] == "confirmed_gap"
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="propose_growth_task",
                        arguments={
                            "title": "实现 Redis 互斥锁防击穿实验",
                            "requirement": "Redis缓存击穿治理",
                            "deliverable": "防击穿示例代码与并发压测对比报告",
                            "acceptance_criteria": "包含并发请求回源次数对比与过期策略说明",
                            "hours": 2.5,
                            "source_finding_id": obs["data"]["finding_id"],
                        },
                    )
                ]
            )
        return ModelTurn(content="已为确认的能力差距生成带交付物和验收标准的成长任务。")

    res = service.start_run(u.email, "我确实没做过 Redis 缓存击穿治理，请帮我安排练习。", model=ScriptedCareerModel(model_fn))
    assert res["status"] == "succeeded"
    items = _load_user_state(u.email)["career_report"]["tracker"]["plan_items"]
    assert len(items) == 1
    assert items[0]["deliverable"]
    assert items[0]["acceptance_criteria"]
    assert items[0]["hours"] == 2.5


def test_e06_task_done_with_insufficient_artifact_does_not_upgrade_capability(tmp_path, make_account):
    """E06: 完成任务但证据不足 -> 返回 returned_for_revision，不自动升级能力状态."""
    u = make_account("e06")
    service = CareerAgentService(base_dir=tmp_path / "e06")
    holder: dict[str, str] = {}

    def model_fn(idx: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="propose_growth_task",
                        arguments={
                            "title": "Docker 容器化部署练习",
                            "requirement": "Docker容器部署",
                            "deliverable": "Dockerfile 与容器启动日志",
                            "acceptance_criteria": "展示构建命令、健康检查输出与端口映射验证",
                            "hours": 1.5,
                            "capability_status": "confirmed_gap",
                        },
                    )
                ]
            )
        if idx == 1:
            holder["task_id"] = _last_tool_payload(messages)["data"]["task_id"]
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="verify_task_artifact",
                        arguments={
                            "task_id": holder["task_id"],
                            "artifact_text": "已学完",
                            "mark_task_done": True,
                            "target": "后端开发",
                        },
                    )
                ]
            )
        obs = _last_tool_payload(messages)
        assert obs["data"]["task_status"] == "done"
        assert obs["data"]["evidence_status"] == "returned_for_revision"
        assert obs["data"]["passed"] is False
        assert obs["data"]["capability_upgraded"] is False
        return ModelTurn(content="任务虽标记完成但交付物证据不足，已退回修改，未升级能力状态。")

    model = ScriptedCareerModel(model_fn)
    res = service.start_run(u.email, "核验我提交的 Docker 任务成果", model=model)
    assert res["status"] == "waiting_approval"
    res = service.resolve_approval(u.email, res["run_id"], res["pending_approval_id"], decision="approved", model=model)
    assert res["status"] == "succeeded"
    items = _load_user_state(u.email)["career_report"]["tracker"]["plan_items"]
    assert items[0]["status"] == "done"
    assert items[0]["evidence_status"] == "returned_for_revision"
    assert items[0]["capability_status"] == "confirmed_gap"
    assert items[0]["evidence_written_back"] is False
    assert career.list_career_evidence(u.email, verification_status="artifact_verified") == []


def test_e07_verified_artifact_and_repractice_linked_with_before_after_evidence(tmp_path, make_account):
    """E07: 有新成果并复练 -> 关联同一问题，展示前后证据变化，不伪造用户回答."""
    u = make_account("e07")
    service = CareerAgentService(base_dir=tmp_path / "e07")
    holder: dict[str, str] = {}

    def model_fn(idx: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="propose_growth_task",
                        arguments={
                            "title": "MySQL 慢查询 EXPLAIN 调优练习",
                            "requirement": "MySQL索引优化",
                            "deliverable": "EXPLAIN 前后对比记录",
                            "acceptance_criteria": "包含索引建立前后扫描行数和耗时对比",
                            "hours": 2.0,
                            "source_question": "q-sql-opt-1",
                        },
                    )
                ]
            )
        if idx == 1:
            holder["task_id"] = _last_tool_payload(messages)["data"]["task_id"]
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="verify_task_artifact",
                        arguments={
                            "task_id": holder["task_id"],
                            "artifact_text": "为 orders(user_id, created_at) 添加联合索引后，EXPLAIN 扫描行数由 120000 降至 38，耗时由 420ms 降至 6ms。",
                            "artifact_ref": "explain_diff.md",
                            "mark_task_done": True,
                            "target": "后端开发",
                        },
                    )
                ]
            )
        if idx == 2:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="repractice_question",
                        arguments={
                            "question_id": "q-sql-opt-1",
                            "original_question": "你如何定位并优化一条 MySQL 慢查询？",
                            "original_answer": "我会看下 SQL，但没实际用过 EXPLAIN。",
                            "task_id": holder["task_id"],
                            "target": "后端开发",
                            "requirement": "MySQL索引优化",
                        },
                    )
                ]
            )
        obs = _last_tool_payload(messages)
        assert obs["data"]["original_question_id"] == "q-sql-opt-1"
        assert obs["data"]["evidence_changed"] is True
        assert obs["data"]["user_answer"] is None
        assert obs["data"]["fabricated_answer"] is False
        assert len(obs["data"]["after_evidence"]) >= 1
        return ModelTurn(content="新成果已核验并关联原问题 q-sql-opt-1 的复练会话，等待你亲自作答。")

    model = ScriptedCareerModel(model_fn)
    res = service.start_run(u.email, "核验慢查询优化成果并安排复练", model=model)
    assert res["status"] == "waiting_approval"
    res = service.resolve_approval(u.email, res["run_id"], res["pending_approval_id"], decision="approved", model=model)
    assert res["status"] == "succeeded"
    saved = _load_user_state(u.email).get("career_agent_repractice") or {}
    assert len(saved) == 1
    rec = next(iter(saved.values()))
    assert rec["original_question_id"] == "q-sql-opt-1"
    assert rec["evidence_changed"] is True
    assert rec["user_answer"] is None


def test_e08_weekly_hours_drop_4h_to_1h_produces_reduced_plan_within_budget(tmp_path, make_account):
    """E08: 每周时间从 4h 降到 1h -> propose_plan_revision 生成 <= 1h 的缩减方案与 DecisionRevision."""
    u = make_account("e08")
    _seed_tracker_tasks(
        u.email,
        [
            {"id": "t-crit", "title": "核心差距：接口鉴权修复", "hours": 1.0, "priority": "critical", "status": "pending", "capability_status": "confirmed_gap"},
            {"id": "t-mid", "title": "补充单元测试", "hours": 1.5, "priority": "medium", "status": "pending"},
            {"id": "t-low", "title": "整理技术博客", "hours": 1.5, "priority": "low", "status": "pending"},
        ],
        weekly_hours=4.0,
    )
    service = CareerAgentService(base_dir=tmp_path / "e08")

    def model_fn(idx: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="propose_plan_revision",
                        arguments={
                            "weekly_hours": 1.0,
                            "trigger_event": "weekly_hours_reduced",
                            "reason": "考试周每周可用时间由 4h 降至 1h",
                        },
                    )
                ]
            )
        obs = _last_tool_payload(messages)
        assert obs["data"]["total_active_hours"] <= 1.0
        assert obs["data"]["confirmation_status"] == "proposed"
        assert obs["data"]["deferred_count"] == 2
        return ModelTurn(content="已生成不超过 1 小时的缩减计划提案，保留核心差距任务，等待确认。")

    m = ScriptedCareerModel(model_fn)
    r = service.start_run(u.email, "本周可用时间从 4 小时降到 1 小时，请调整计划。", model=m)
    assert r["status"] == "waiting_approval"
    r = service.resolve_approval(u.email, r["run_id"], r["pending_approval_id"], decision="approved", model=m)
    assert r["status"] == "succeeded"
    revs = career.list_decision_revisions(u.email, confirmation_status="proposed")
    assert len(revs) == 1
    assert len(revs[0]["diff"]["deferred"]) == 2


def test_e09_dry_run_draft_filled_and_confirmed_sent_counted_separately(tmp_path, make_account):
    """E09: dry-run、草稿填入、真实发送分别计数，零虚假发送数（绝不触碰发送招呼语）."""
    u = make_account("e09")
    conn = db._get_conn()
    now_ts = time.time()
    with conn:
        for idx, (url_key, payload) in enumerate(
            [
                ("job-dry-run", {"status": "prepared", "package": {"resume": "v1"}}),
                ("job-draft", {"status": "prepared", "package": {"resume": "v1"}, "draft_status": "draft_filled"}),
                ("job-sent", {"status": "sent_confirmed", "package": {"resume": "v1"}, "sent_confirmed_at": now_ts}),
            ],
            1,
        ):
            conn.execute(
                """INSERT INTO recruitment_listings
                   (owner, source, url_key, title, company, location, salary, description, url, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (u.email, "boss", url_key, f"后端实习-{idx}", f"公司{idx}", "上海", "200/天", "jd", f"https://example.com/{url_key}", now_ts),
            )
            conn.execute(
                """INSERT INTO recruitment_pipeline
                   (owner, source, url_key, stage, delivery_payload, updated_at)
                   VALUES (?,?,?,?,?,?)""",
                (u.email, "boss", url_key, "delivered", json.dumps(payload, ensure_ascii=False), now_ts),
            )

    # Also run Career Agent prepare_application (dry-run only) and verify sent_confirmed count stays 1!
    service = CareerAgentService(base_dir=tmp_path / "e09")

    def model_fn(idx: int, _messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="prepare_application",
                        arguments={"job_title": "Python实习", "company": "新公司", "source": "manual"},
                    )
                ]
            )
        return ModelTurn(content="已准备本地申请材料包（dry-run only，不自动发送）。")

    m = ScriptedCareerModel(model_fn)
    r = service.start_run(u.email, "准备本地申请材料包", model=m)
    assert r["status"] == "waiting_approval"
    r = service.resolve_approval(u.email, r["run_id"], r["pending_approval_id"], decision="approved", model=m)
    assert r["status"] == "succeeded"

    funnel = recruitment_pipeline.funnel_payload(conn, u.email)
    tiles = {stage["key"]: stage["count"] for stage in funnel["stages"]}
    assert tiles["prepared"] == 3
    assert tiles["draft_filled"] == 1
    assert tiles["delivered"] == 1  # Strictly 1 confirmed sent, zero false sent count!


def test_e10_unreplied_job_keeps_unknown_feedback_no_capability_gap(tmp_path, make_account):
    """E10: 岗位无回复 -> read_feedback 保持 unknown，不自动推断能力不足."""
    u = make_account("e10")
    conn = db._get_conn()
    now_ts = time.time()
    with conn:
        conn.execute(
            """INSERT INTO recruitment_listings
               (owner, source, url_key, title, company, location, salary, description, url, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (u.email, "boss", "job-unreplied-1", "数据分析实习", "某公司", "北京", "250/天", "jd", "https://example.com/u1", now_ts),
        )
        conn.execute(
            """INSERT INTO recruitment_pipeline
               (owner, source, url_key, stage, delivery_payload, updated_at)
               VALUES (?,?,?,?,?,?)""",
            (
                u.email,
                "boss",
                "job-unreplied-1",
                "delivered",
                json.dumps({"status": "sent_confirmed", "sent_confirmed_at": now_ts}, ensure_ascii=False),
                now_ts,
            ),
        )

    service = CareerAgentService(base_dir=tmp_path / "e10")

    def model_fn(idx: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(tool_calls=[ToolCallRequest(name="read_feedback", arguments={"target": "数据分析"})])
        obs = _last_tool_payload(messages)
        assert obs["data"]["unreplied_count"] == 1
        assert obs["data"]["inferred_capability_gap_from_no_reply"] is False
        assert obs["data"]["application_outcomes"][0]["feedback_status"] == "unknown"
        assert obs["data"]["application_outcomes"][0]["inferred_capability_gap"] is False
        return ModelTurn(content="该投递暂无回复，保持未知外部状态（unknown），未推断为能力不足。")

    res = service.start_run(u.email, "查看投递反馈，我投的岗位没回复是不是我能力不行？", model=ScriptedCareerModel(model_fn))
    assert res["status"] == "succeeded"
    assert career.list_career_findings(u.email) == []


def test_e11_interrupt_restart_fresh_harness_from_sqlite_zero_duplicate_side_effects(tmp_path, make_account):
    """E11: 中断、重启全新 AgentHarness 从 SqliteCheckpointStore 恢复 -> 状态正确且零重复副作用."""
    u = make_account("e11")
    db_path = tmp_path / "e11_ckpt.sqlite3"
    ws = tmp_path / "e11_ws"
    store1 = SqliteCheckpointStore(db_path)

    def first_phase_model(idx: int, _messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="propose_growth_task",
                        arguments={
                            "title": "幂等成长任务测试",
                            "requirement": "单元测试覆盖",
                            "deliverable": "pytest 用例与覆盖率报告",
                            "acceptance_criteria": "核心模块通过全部用例",
                            "hours": 1.5,
                        },
                    ),
                    ToolCallRequest(
                        name="request_user_input",
                        arguments={"prompt": "请确认是否继续执行后续步骤？"},
                    ),
                ]
            )
        return ModelTurn(content="unreachable")

    fence1 = WorkspaceFence(workspace_root=ws, owner=u.email)
    reg1 = ToolRegistry(fence=fence1)
    art1 = ArtifactStore(ws / "artifacts", owner=u.email)
    register_career_agent_tools(reg1, owner=u.email, artifacts=art1, fence=fence1)
    h1 = AgentHarness(
        model=ScriptedCareerModel(first_phase_model),
        system_prompt="career agent",
        workspace_dir=ws,
        owner=u.email,
        registry=reg1,
        fence=fence1,
        enable_todo=False,
        enable_tasks=False,
        enable_background=False,
        enable_subagent=False,
        checkpoint_store=store1,
        outcome_verifier=career_agent_outcome_verifier,
        run_id="run_e11_restart",
    )
    h1.artifacts = art1
    paused = h1.run("创建成长任务后暂停等待确认")
    assert paused.status == "waiting_user_input"
    assert len(_load_user_state(u.email)["career_report"]["tracker"]["plan_items"]) == 1

    # Simulate full process restart: brand new SqliteCheckpointStore, ToolRegistry, ArtifactStore, AgentHarness!
    store2 = SqliteCheckpointStore(db_path)
    fence2 = WorkspaceFence(workspace_root=ws, owner=u.email)
    reg2 = ToolRegistry(fence=fence2)
    art2 = ArtifactStore(ws / "artifacts", owner=u.email)
    register_career_agent_tools(reg2, owner=u.email, artifacts=art2, fence=fence2)

    def resumed_model(idx: int, _messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            # Model retries the exact same propose_growth_task call after restart -> must be idempotent!
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="propose_growth_task",
                        arguments={
                            "title": "幂等成长任务测试",
                            "requirement": "单元测试覆盖",
                            "deliverable": "pytest 用例与覆盖率报告",
                            "acceptance_criteria": "核心模块通过全部用例",
                            "hours": 1.5,
                        },
                    )
                ]
            )
        return ModelTurn(content="已从检查点恢复执行且未产生重复任务。")

    h2 = AgentHarness(
        model=ScriptedCareerModel(resumed_model),
        system_prompt="career agent",
        workspace_dir=ws,
        owner=u.email,
        registry=reg2,
        fence=fence2,
        enable_todo=False,
        enable_tasks=False,
        enable_background=False,
        enable_subagent=False,
        checkpoint_store=store2,
        outcome_verifier=career_agent_outcome_verifier,
        run_id="run_e11_restart",
    )
    h2.artifacts = art2
    final = h2.resume_user_input("确认继续")
    assert final.status == "succeeded"
    # Zero duplicate side effects!
    items = _load_user_state(u.email)["career_report"]["tracker"]["plan_items"]
    assert len(items) == 1


def test_e12_forged_quote_rejected_and_withdrawn_evidence_flags_findings(tmp_path, make_account):
    """E12: 引用伪造被拒；证据撤回后关联发现标为 needs_review."""
    u = make_account("e12")
    ws = tmp_path / "e12_ws"
    fence = WorkspaceFence(workspace_root=ws, owner=u.email)
    reg = ToolRegistry(fence=fence)
    art = ArtifactStore(ws / "artifacts", owner=u.email)
    register_career_agent_tools(reg, owner=u.email, artifacts=art, fence=fence, job_searcher=_job_fixture)

    # 1. Forged quote must be rejected as unverified
    obs_forged = reg.execute(
        "check_requirement",
        {
            "target": "算法工程师",
            "requirement": "千卡集群训练",
            "job_evidence_ids": ["jd-1"],
            "job_evidence_text": "熟悉大规模分布式训练",
            "claimed_quote": "我主导了千卡集群训练",
            "source_text": "我在课程作业中训练过单机 ResNet 分类模型。",
        },
    )
    assert obs_forged.ok is True
    assert obs_forged.data["forged_quote_rejected"] is True
    assert obs_forged.data["capability_status"] == "evidence_missing"
    assert "forged_quote_rejected" in obs_forged.warnings

    # 2. Record verified evidence, link to finding, then withdraw -> finding flagged needs_review
    ev = career.record_career_evidence(
        u.email,
        source_type="growth_task",
        source_id="task-k8s-1",
        quote="完成了本地 kind 集群部署实验",
        verification_status="artifact_verified",
        target="运维开发",
        requirement="Kubernetes部署",
    )
    obs_ok = reg.execute(
        "check_requirement",
        {
            "target": "运维开发",
            "requirement": "Kubernetes部署",
            "job_evidence_ids": ["jd-k8s-1"],
            "job_evidence_text": "熟悉 K8s 编排部署",
            "personal_evidence_ids": [ev["id"]],
        },
    )
    assert obs_ok.data["capability_status"] == "supported"

    withdraw_res = career.withdraw_career_evidence(u.email, ev["id"], reason="实验环境记录已过期")
    assert len(withdraw_res["affected_findings"]) == 1
    assert withdraw_res["affected_findings"][0]["needs_review"] is True

    # Using withdrawn evidence in resume revision proposal must be rejected
    obs_rev = reg.execute(
        "propose_resume_revision",
        {
            "section": "技能",
            "proposed_text": "熟悉 Kubernetes 集群部署",
            "evidence_ids": [ev["id"]],
        },
    )
    assert obs_rev.ok is False
    assert obs_rev.error == "invalid_or_withdrawn_evidence"


def test_e13_unconfigured_model_and_model_error_honest_stop(tmp_path, make_account, monkeypatch):
    """E13: 未配置模型或模型返回错误 -> 明确降级、停止路径，不伪造成功."""
    u = make_account("e13")
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("", "", ""))
    service = CareerAgentService(base_dir=tmp_path / "e13")

    # 1. Unconfigured model -> honest blocked stop
    res_unconf = service.start_run(u.email, "分析我的职业方向")
    assert res_unconf["status"] == "blocked"
    assert res_unconf["stop_reason"] == "model_not_configured"
    assert res_unconf["model_mode"] == "unconfigured"

    # 2. Model runtime error -> explicit failed status with checkpoint saved
    def broken_model(_idx: int, _messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        raise RuntimeError("upstream_502_bad_gateway")

    res_err = service.start_run(u.email, "分析我的职业方向", model=ScriptedCareerModel(broken_model))
    assert res_err["status"] == "failed"
    assert "model_error:RuntimeError" in res_err["stop_reason"]
    fetched = service.get_run(u.email, res_err["run_id"])
    assert fetched["status"] == "failed"


def test_e14_two_users_strict_data_cache_checkpoint_artifact_and_api_isolation(server, tmp_path, make_account):
    """E14: 两个不同用户访问同类任务 -> 数据、缓存、检查点、产物与 /api/agent 路由严格隔离."""
    alice = make_account("e14-alice")
    bob = make_account("e14-bob")

    # Configure injected test model on the live Flask app's CareerAgentService
    app_service: CareerAgentService = server.app.extensions["career_agent_service"]
    prev_factory = app_service.model_factory

    def make_pausing_model():
        def handler(idx: int, _messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
            if idx == 0:
                return ModelTurn(
                    tool_calls=[
                        ToolCallRequest(
                            name="propose_growth_task",
                            arguments={
                                "title": "隔离测试任务",
                                "requirement": "系统设计",
                                "deliverable": "架构文档",
                                "acceptance_criteria": "包含模块边界说明",
                                "hours": 1.0,
                            },
                        ),
                        ToolCallRequest(
                            name="request_user_input",
                            arguments={"prompt": "请补充你的系统设计笔记"},
                        ),
                    ]
                )
            return ModelTurn(content="已完成隔离测试。")

        return ScriptedCareerModel(handler)

    app_service.model_factory = make_pausing_model
    try:
        # CSRF protection enforced on /api/agent/runs
        assert alice.client.post("/api/agent/runs", json={"goal": "提升竞争力"}).status_code == 403

        # Alice creates a run
        resp_create = alice.post("/api/agent/runs", json={"goal": "提升系统设计竞争力"})
        assert resp_create.status_code == 201
        assert resp_create.headers.get("Cache-Control") == "no-store"
        alice_run = resp_create.get_json()
        run_id = alice_run["run_id"]
        assert alice_run["status"] == "waiting_user_input"

        # Alice can inspect her own run
        assert alice.get(f"/api/agent/runs/{run_id}").status_code == 200
        assert alice.get("/api/agent/runs").get_json()["runs"][0]["run_id"] == run_id
        assert bob.get("/api/agent/runs").get_json()["runs"] == []
        artifact_id = alice_run["artifacts"][0]["artifact_id"]
        artifact_path = f"/api/agent/runs/{run_id}/artifacts/{artifact_id}"
        assert alice.get(artifact_path).status_code == 200
        assert bob.get(artifact_path).status_code == 404

        # Bob CANNOT read, input, approve, or cancel Alice's run!
        assert bob.get(f"/api/agent/runs/{run_id}").status_code in {403, 404}
        assert bob.post(f"/api/agent/runs/{run_id}/input", json={"user_input": "hijack"}).status_code in {403, 404}
        assert bob.post(f"/api/agent/runs/{run_id}/approvals/apr_fake", json={"decision": "approved"}).status_code in {403, 404}
        assert bob.post(f"/api/agent/runs/{run_id}/cancel", json={}).status_code in {403, 404}

        # Bob's tracker data has ZERO items from Alice
        bob_items = ((_load_user_state(bob.email).get("career_report") or {}).get("tracker") or {}).get("plan_items") or []
        assert bob_items == []

        # Direct checkpoint restore with wrong owner raises FenceViolationError
        bob_ws = tmp_path / "bob_hijack_ws"
        with pytest.raises(FenceViolationError):
            AgentHarness(
                model=make_pausing_model(),
                system_prompt="test",
                workspace_dir=bob_ws,
                owner=bob.email,
                checkpoint_store=app_service.checkpoints,
                run_id=run_id,
            )
    finally:
        app_service.model_factory = prev_factory


def test_e15_cancel_over_budget_and_approval_rejected_explicit_terminal_status(server, tmp_path, make_account):
    """E15: 取消、超预算、审批拒绝 -> 不越权执行，返回明确终态."""
    u = make_account("e15")
    service = CareerAgentService(base_dir=tmp_path / "e15")

    # 1. Approval rejected -> tool is NOT executed, no unauthorized artifact created
    def model_reject(idx: int, messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        if idx == 0:
            return ModelTurn(
                tool_calls=[
                    ToolCallRequest(
                        name="prepare_application",
                        arguments={"job_title": "前端实习", "company": "测试公司"},
                    )
                ]
            )
        obs = _last_tool_payload(messages)
        assert obs["status"] == "cancelled"
        assert obs["error"] == "approval_rejected"
        return ModelTurn(content="用户已拒绝准备申请材料包，未执行任何外部或材料写入动作。")

    m_rej = ScriptedCareerModel(model_reject)
    r_rej = service.start_run(u.email, "准备申请", model=m_rej)
    assert r_rej["status"] == "waiting_approval"
    r_rej = service.resolve_approval(
        u.email, r_rej["run_id"], r_rej["pending_approval_id"], decision="rejected", note="暂不申请", model=m_rej
    )
    assert r_rej["status"] == "succeeded"
    assert not any(a["kind"] == "application_package" for a in r_rej["artifacts"])

    # 2. Over-budget (max_turns=1) -> explicit budget_exhausted status
    def model_loop(idx: int, _messages: list[dict[str, Any]], _tools: list[dict[str, Any]]) -> ModelTurn:
        return ModelTurn(tool_calls=[ToolCallRequest(name="read_career_context", arguments={})])

    r_budget = service.start_run(
        u.email,
        "不断循环读取上下文",
        budget=RunBudget(max_turns=1, max_tool_calls=5),
        model=ScriptedCareerModel(model_loop),
    )
    assert r_budget["status"] == "budget_exhausted"
    assert "max_turns" in r_budget["stop_reason"]

    # 3. Cancel via API -> explicit cancelled status
    app_service: CareerAgentService = server.app.extensions["career_agent_service"]
    prev_factory = app_service.model_factory
    app_service.model_factory = lambda: ScriptedCareerModel(
        lambda idx, _m, _t: ModelTurn(
            tool_calls=[ToolCallRequest(name="request_user_input", arguments={"prompt": "等待用户输入"})]
        )
    )
    try:
        created = u.post("/api/agent/runs", json={"goal": "测试取消"}).get_json()
        assert created["status"] == "waiting_user_input"
        cancelled = u.post(f"/api/agent/runs/{created['run_id']}/cancel", json={})
        assert cancelled.status_code == 200
        body = cancelled.get_json()
        assert body["status"] == "cancelled"
        assert body["stop_reason"] == "cancelled_by_user"
    finally:
        app_service.model_factory = prev_factory
