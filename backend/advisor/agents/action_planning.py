from datetime import datetime, timedelta
import json
import math
import re
from zoneinfo import ZoneInfo

from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from pydantic import model_validator

from ..prompt.action_planning import ACTION_PLANNING_PROMPT
from ..schemas.action_planning import ActionPlan, ActionPlanningInput
from ..schemas.career_decision import CareerDecision
from ..utils.decision_grounding import verify_candidate_boundaries
from .base import BaseAgent
from .career_decision import CareerDecisionAgent, verify_career_decision


def verify_action_plan(plan: ActionPlan, prepared: dict) -> list[str]:
    """校验关联、依赖及资源约束；任务语义和工时合理性仍需业务复核。"""
    checks = {item["check_id"]: item for item in prepared["assessment"]["checks"]}
    weeks = {item["week"]: item for item in prepared["weeks"]}
    factual_text = "\n".join(source["content"] for source in prepared.get("sources", [])
                             if source["kind"] in {"resume", "additional_evidence"})
    tasks, hours, week_tasks = {}, {}, {}
    errors = verify_candidate_boundaries(plan.model_dump(mode="json"), factual_text)
    blocked_job = prepared["target"]["target_type"] == "job" and any(
        check["kind"] == "hard_condition" and check["importance"] == "required"
        and check["status"] == "confirmed_gap" for check in checks.values()
    )
    for task in plan.tasks:
        if task.task_id in tasks:
            errors.append(f"task_id 重复：{task.task_id}")
        check = checks.get(task.check_id)
        if check is None:
            errors.append(f"任务 {task.task_id} 未关联所选目标的有效 check_id")
        elif check["kind"] == "hard_condition" and task.kind == "practice":
            errors.append(f"任务 {task.task_id} 不能用能力练习解决硬条件")
        text = "\n".join((task.title, task.deliverable, task.acceptance_criteria))
        if check and check["kind"] == "hard_condition" and check["status"] == "unknown" and re.search(
            r"对要求.{0,35}(?:岗位|岗).{0,12}(?:标注|列为).{0,8}(?:暂不匹配|不匹配|不满足|不符合)", text) and not re.search(r"若|如果|确认不满足|已确认", text):
            errors.append(f"任务 {task.task_id} 的资格仍未知，不能把有经验门槛的岗位直接标为不匹配；应先核实完整经历，确认不满足才排除，未确认保留待核实")
        if task.kind == "practice" and check and check["status"] in {"evidence_missing", "unknown", "partial"}:
            if re.search(r"搭建|从零|开发|实现|构建|跑通", text) and not re.search(r"已有|现有|先检查|先核实|若|如果|未做过|没有.{0,8}(?:实践|实现|代码|项目)|缺少.{0,8}(?:实践|实现|代码|项目)", text):
                errors.append(f"任务 {task.task_id} 的能力证据未知：先检查已有实践，已有则补证据、缺少才最小实践，不直接要求重做")
        if task.kind == "practice" and prepared["constraints"].get("budget") == 0 and re.search(r"模型|Agent|RAG|向量", text, re.I):
            if not re.search(r"本地|CPU|免费|模拟|固定响应|已有.{0,8}(?:额度|授权)|无需.{0,5}(?:付费|GPU)|不调用付费", text, re.I):
                errors.append(f"任务 {task.task_id} 预算为零：请明确CPU本地/模拟响应等无需新增付费资源的执行路径，真实模型效果另行核实")
        if blocked_job and task.kind in {"practice", "apply"}:
            errors.append("具体岗位存在明确硬条件冲突，只能先核实或整理材料")
        if task.kind == "apply" and prepared["assessment"]["decision"] != "recommended":
            errors.append("当前决策不支持安排投递任务，请先核实条件")
        if task.week not in weeks:
            errors.append(f"任务 {task.task_id} 超出规划期限")
        for dependency in task.depends_on:
            if dependency not in tasks or tasks[dependency].week > task.week:
                errors.append(f"任务 {task.task_id} 的依赖 {dependency} 必须排列在前且不晚于本周期")
        if len(set(task.depends_on)) != len(task.depends_on):
            errors.append(f"任务 {task.task_id} 的依赖重复")
        tasks[task.task_id] = task
        hours[task.week] = hours.get(task.week, 0) + task.hours
        week_tasks.setdefault(task.week, []).append(f"{task.task_id}({task.hours:g}h)")
    for week, total in hours.items():
        if week in weeks and total > weeks[week]["hours_capacity"] + 1e-6:
            capacity = math.floor(weeks[week]["hours_capacity"] * 100 + 1e-9) / 100
            days = weeks[week]["days"]
            breakdown = " + ".join(week_tasks.get(week, []))
            errors.append(
                f"第 {week} 周工时超出可用时间：当前任务合计 {total:g} 小时（{breakdown}），"
                f"上限 {capacity:g} 小时（每周 {prepared['constraints']['weekly_hours']:g} 小时 × {days}/7）；"
                "请减少该周任务工时、调整到有余量的周期，或将超量任务移入 deferred_actions"
            )
    exploration = prepared.get("assessment", {}).get("exploration") or {}
    exploration_ids = {step["check_id"] for step in exploration.get("steps", [])}
    if exploration_ids and not any(task.check_id in exploration_ids and task.kind in {"practice", "document"} for task in plan.tasks):
        errors.append("职业探索路径必须在本阶段落实至少一项能力验证或已有成果整理，不能只追问或核实岗位信息")
    for task in plan.tasks:
        check = checks.get(task.check_id, {})
        if task.check_id in exploration_ids and task.kind in {"practice", "document"} and check.get("status") in {"evidence_missing", "unknown", "partial"}:
            text = "\n".join((task.title, task.deliverable, task.acceptance_criteria))
            if not re.search(r"已有|现有|做过|若有|如果有", text) or not re.search(r"没有|未做|缺少|尚未|否则", text):
                errors.append(f"任务 {task.task_id} 属于能力尚未确认的探索任务，必须同时给出已有成果时的处理和没有成果时的最小验证路径，不等待补充信息才继续")
    budget = prepared["constraints"]["budget"]
    total_cost = sum(task.cost for task in plan.tasks)
    if budget is not None and total_cost > budget + 1e-6:
        errors.append(f"任务支出超出本阶段预算：当前合计 {total_cost:g} 元，上限 {budget:g} 元")

    reduced = plan.reduced_plan
    keep = set(reduced.keep_task_ids)
    if len(keep) != len(reduced.keep_task_ids) or not keep <= tasks.keys():
        errors.append("缩减方案必须保留非空、无重复的有效任务子集")
    if reduced.weekly_hours >= prepared["constraints"]["weekly_hours"]:
        errors.append("缩减方案每周工时必须小于原可用时间")
    reduced_hours, reduced_week_tasks = {}, {}
    for task in plan.tasks:
        if task.task_id not in keep:
            continue
        if not set(task.depends_on) <= keep:
            errors.append(f"缩减方案遗漏了任务 {task.task_id} 的前置依赖")
        reduced_hours[task.week] = reduced_hours.get(task.week, 0) + task.hours
        reduced_week_tasks.setdefault(task.week, []).append(f"{task.task_id}({task.hours:g}h)")
    for week, total in reduced_hours.items():
        if week in weeks and total > reduced.weekly_hours * weeks[week]["days"] / 7 + 1e-6:
            capacity = math.floor((reduced.weekly_hours * weeks[week]["days"] / 7) * 100 + 1e-9) / 100
            breakdown = " + ".join(reduced_week_tasks.get(week, []))
            errors.append(f"缩减方案第 {week} 周工时超出可用时间：保留任务合计 {total:g} 小时（{breakdown}），"
                          f"上限 {capacity:g} 小时（每周 {reduced.weekly_hours:g} 小时 × {weeks[week]['days']}/7）；"
                          "请从 keep_task_ids 中移除该周部分任务并保留依赖，或在小于原每周时间的范围内调高 weekly_hours")
    if plan.development_roadmap:
        if [item.horizon for item in plan.development_roadmap] != ["short", "mid", "long"]:
            errors.append("成长路线必须按 short、mid、long 顺序各提供一个阶段")
        for milestone in plan.development_roadmap:
            for action in milestone.actions:
                check = checks.get(action.check_id)
                if check is None:
                    errors.append(f"成长路线 {milestone.horizon} 阶段引用了无效 check_id：{action.check_id}")
                elif check["kind"] == "hard_condition" and action.kind == "practice":
                    errors.append(f"成长路线 {milestone.horizon} 阶段不能用能力练习解决硬条件（{action.title}）")
                if blocked_job and action.kind in {"practice", "apply"}:
                    errors.append(f"具体岗位存在硬条件冲突，成长路线 {milestone.horizon} 阶段应先核实或重新选择目标（{action.title}）")
                if action.kind == "apply" and prepared["assessment"]["decision"] != "recommended":
                    errors.append(f"当前决策不支持成长路线 {milestone.horizon} 阶段中的投递任务（{action.title}）")
    return list(dict.fromkeys(errors))


class ActionPlanningAgent(BaseAgent):
    name = "action_planning"
    system_prompt = ACTION_PLANNING_PROMPT

    def prepare(self, payload: dict) -> dict:
        request = ActionPlanningInput.model_validate(payload)
        if request.decision_result.get("status") != "ok":
            raise ValueError("行动规划需要成功的职业决策结果")
        upstream = CareerDecisionAgent.prepare(request.decision_input.model_dump())
        decision = CareerDecision.model_validate(request.decision_result.get("data", {})).model_dump()
        errors = verify_career_decision(decision, upstream)
        if errors:
            raise ValueError("职业决策与原始输入不一致：" + "；".join(errors))
        target = next((item for item in upstream["targets"] if item["target_id"] == request.target_id), None)
        if target is None:
            raise ValueError("所选目标没有可用的岗位分析")
        assessment = next(item for item in decision["assessments"]
                          if item["target_id"] == request.target_id)
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        start = request.constraints.start_date or today
        deadline = request.constraints.deadline
        if start < today or deadline < start:
            raise ValueError("规划起始日期不得早于今天，截止日期不得早于起始日期")
        if (deadline - start).days >= 366:
            raise ValueError("本阶段规划最多覆盖 366 天")
        constraints = request.constraints.model_dump(mode="json")
        constraints["start_date"] = start.isoformat()
        weeks = []
        cursor = start
        while cursor <= deadline:
            end = min(cursor + timedelta(days=6), deadline)
            days = (end - cursor).days + 1
            weeks.append({"week": len(weeks) + 1, "start_date": cursor.isoformat(),
                          "end_date": end.isoformat(), "days": days,
                          "hours_capacity": request.constraints.weekly_hours * days / 7})
            cursor = end + timedelta(days=1)
        return {
            "target": target, "assessment": assessment,
            "sources": [source for source in upstream["sources"]
                        if source["kind"] != "job" or source.get("target_id") == request.target_id],
            "constraints": constraints, "weeks": weeks,
            "capacity_boundary": "本阶段工时仅用于求职准备，不推断工作出勤；实践未知时先检查已有成果，缺少才做最小实践。",
            "education_timeline": upstream["education_timeline"],
            "resume_diagnostics": upstream["resume_analysis"].get("diagnostics", {}),
            "recruitment_context": upstream["recruitment_context"],
            "input_limitations": list(dict.fromkeys(
                upstream["input_limitations"] + decision["limitations"]
            )),
            "_resume_digest": upstream.get("_resume_digest") or {},
        }

    def make_inputs(self, prepared: dict):
        """Send compact verbatim resume & requirement excerpts to ActionPlanning LLM while keeping full sources for local verification."""
        digest = prepared.get("_resume_digest") or {}
        prompt_payload = {key: value for key, value in prepared.items() if not key.startswith("_")}

        compact_sources = []
        for source in prompt_payload.get("sources", []):
            kind = source.get("kind")
            if kind == "resume" and digest.get("mode") == "evidence_digest":
                compact_sources.append({
                    "source_id": source.get("source_id"),
                    "kind": kind,
                    "content": digest["content"],
                })
            elif kind == "job":
                # Keep only requirement-bearing job sources without duplicated requirement_evidence/metadata bloat.
                if not source.get("usable_for_requirements", True):
                    continue
                compact_sources.append({
                    "source_id": source.get("source_id"),
                    "kind": kind,
                    "target_id": source.get("target_id"),
                    "content": source.get("content", ""),
                })
            else:
                compact_sources.append(source)
        prompt_payload["sources"] = compact_sources

        target = prompt_payload.get("target")
        if isinstance(target, dict):
            job_analysis = target.get("job_analysis") if isinstance(target.get("job_analysis"), dict) else {}
            prompt_payload["target"] = {
                "target_id": target.get("target_id"),
                "title": target.get("title"),
                "target_type": target.get("target_type"),
                "summary": job_analysis.get("summary", ""),
                "limitations": job_analysis.get("limitations", []),
            }

        recruitment = prompt_payload.get("recruitment_context")
        if isinstance(recruitment, dict) and isinstance(recruitment.get("findings"), list):
            prompt_payload["recruitment_context"] = {
                **recruitment,
                "findings": [
                    {
                        "reference": item.get("reference"),
                        "title": item.get("title"),
                        "match_status": item.get("match_status"),
                        "evidence_kind": item.get("evidence_kind"),
                        "published_at": item.get("published_at"),
                        "unverified_conditions": item.get("unverified_conditions", []),
                    }
                    for item in recruitment.get("findings", [])
                    if isinstance(item, dict)
                ],
            }

        return {"messages": [HumanMessage(content=json.dumps(prompt_payload, ensure_ascii=False))]}

    def get_output_schema(self, prepared: dict):
        class FeasibleActionPlan(ActionPlan):
            @model_validator(mode="after")
            def check_constraints(self):
                errors = verify_action_plan(self, prepared)
                if errors:
                    raise ValueError("；".join(errors))
                self.limitations = list(dict.fromkeys(prepared["input_limitations"] + self.limitations))
                return self

        return FeasibleActionPlan

    async def arun(self, payload: dict, config: RunnableConfig | None = None) -> dict:
        prepared = self.prepare(payload)
        result = await self._arun_prepared(prepared, config=config)
        result.update(target_id=prepared["target"]["target_id"],
                      constraints=prepared["constraints"], weeks=prepared["weeks"])
        return result
