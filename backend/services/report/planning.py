import json
import logging
import re
from copy import deepcopy
from datetime import datetime
from zoneinfo import ZoneInfo

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.runnables.config import merge_configs
from pydantic import ValidationError, model_validator

from backend.advisor.agents.action_planning import ActionPlanningAgent, verify_action_plan
from backend.advisor.schemas.action_planning import ActionPlan, PlanningConstraints
from backend.advisor.telemetry import AgentMetrics
from backend.advisor.utils.dates import verify_education_timeline_claims

logger = logging.getLogger(__name__)


def validation_detail(error):
    """只返回字段与校验原因，不记录整份模型输出或用户材料。"""
    parts = []
    for item in error.errors(include_input=False, include_context=False, include_url=False)[:8]:
        path = ".".join(str(key) for key in item["loc"]) or "plan"
        parts.append(f"{path}: {item['msg']}")
    return "；".join(parts)[:1600]


def repair_reduced_dependencies(plan, prepared):
    """Repair only a reduced subset; never change task content, evidence or resource limits."""
    errors = verify_action_plan(plan, prepared)
    if not any(error.startswith(("缩减方案遗漏", "缩减方案第 ")) for error in errors):
        return None
    if any(not error.startswith(("缩减方案遗漏", "缩减方案第 ")) for error in errors):
        return None

    tasks = {task.task_id: task for task in plan.tasks}
    before = list(plan.reduced_plan.keep_task_ids)
    required = set(before)
    pending = list(before)
    while pending:
        for dependency in tasks[pending.pop()].depends_on:
            if dependency not in required:
                required.add(dependency)
                pending.append(dependency)

    weeks = {week["week"]: week for week in prepared["weeks"]}
    kept, hours = set(), {}
    for task in plan.tasks:
        if task.task_id not in required or not set(task.depends_on) <= kept:
            continue
        capacity = plan.reduced_plan.weekly_hours * weeks[task.week]["days"] / 7
        if hours.get(task.week, 0) + task.hours <= capacity + 1e-6:
            kept.add(task.task_id)
            hours[task.week] = hours.get(task.week, 0) + task.hours
    if not kept:
        return None

    after = [task.task_id for task in plan.tasks if task.task_id in kept]
    deferred = [task for task in plan.tasks if task.task_id in set(before) - kept]
    added = [task for task in plan.tasks if task.task_id in kept - set(before)]
    explanation = f"每周按 {plan.reduced_plan.weekly_hours:g} 小时安排，保留任务及其必要的前置准备。"
    if added:
        explanation += "补入前置任务：" + "、".join(task.title for task in added) + "。"
    if deferred:
        explanation += "缩减时间下暂缓：" + "、".join(task.title for task in deferred) + "。"
    repaired = plan.model_copy(deep=True)
    repaired.reduced_plan.keep_task_ids = after
    repaired.reduced_plan.reason = explanation
    if verify_action_plan(repaired, prepared):
        return None
    plan.reduced_plan = repaired.reduced_plan
    return {"requested_task_ids": before, "kept_task_ids": after,
            "added_dependency_ids": [task.task_id for task in added],
            "deferred_task_ids": [task.task_id for task in deferred]}


class ReportActionPlanningAgent(ActionPlanningAgent):
    def __init__(self, model, *, stage_callback=None, resume_planning=False, **kwargs):
        super().__init__(model, **kwargs)
        self.stage_callback = stage_callback
        self.resume_planning = resume_planning

    def prepare(self, payload):
        supplied = deepcopy(payload)
        constraints = PlanningConstraints.model_validate(supplied["constraints"])
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        adjustment = None
        if self.resume_planning and constraints.start_date and constraints.start_date < today:
            if constraints.deadline < today:
                raise ValueError("原行动规划的截止日期已过去，请重新确认规划日期后再生成")
            adjustment = {"requested_start_date": constraints.start_date.isoformat(),
                          "effective_start_date": today.isoformat(), "deadline": constraints.deadline.isoformat()}
            supplied["constraints"] = {**constraints.model_dump(mode="json"), "start_date": today.isoformat()}
        prepared = super().prepare(supplied)
        if adjustment:
            prepared["start_date_adjustment"] = adjustment
            prepared["input_limitations"].append(
                f"原计划起点 {adjustment['requested_start_date']} 已过去，恢复时从 {today.isoformat()} 起安排剩余任务；"
                "截止日期、每周可用时间和预算保持不变。")
            self.notify("原计划开始日期已过去，正在从今天起重算剩余时间，截止日期不变")
        return prepared

    def get_output_schema(self, prepared):
        parent = super().get_output_schema(prepared)

        class CareerDevelopmentPlan(parent):
            @model_validator(mode="after")
            def require_roadmap(self):
                errors = verify_education_timeline_claims(self.model_dump(), "\n".join(
                    source["content"] for source in prepared.get("sources", []) if source["kind"] == "resume"))
                if errors:
                    raise ValueError("；".join(errors))
                if len(self.development_roadmap) != 3:
                    raise ValueError("请提供 short、mid、long 三阶段成长路线，每阶段包含具体准备事项、交付物、验收标准和调整条件")
                return self

        return CareerDevelopmentPlan

    def notify(self, message):
        if self.stage_callback:
            self.stage_callback("action_planning", "行动规划", message)

    async def _arun_prepared(self, prepared, config=None):
        schema = self.get_output_schema(prepared)
        metrics = AgentMetrics()
        contract = json.dumps(schema.model_json_schema(mode="validation"), ensure_ascii=False)
        messages = [SystemMessage(content=self.system_prompt + "\n\n直接返回一个符合以下 JSON Schema 的 JSON 对象，不调用工具，不使用 Markdown 围栏：\n" + contract),
                    *self.make_inputs(prepared)["messages"]]
        attempts = min(self.max_model_calls, 4)
        result = None
        accepted_adjustment = None
        for attempt in range(1, attempts + 1):
            self.notify(f"正在生成行动计划（第 {attempt}/{attempts} 次），随后校验工时、预算与依赖")
            try:
                # 该 Agent 无外部工具。JSON 模式避免 provider 未提交结构化工具调用时空转。
                model = self.model.bind(response_format={"type": "json_object"}, temperature=0)
                message = await model.ainvoke(messages, config=merge_configs(config, {"callbacks": [metrics]}))
            except Exception as error:
                logger.warning("行动规划模型请求失败：%s", type(error).__name__)
                result = self.format_result(error=error)
                break

            content = message.content
            if isinstance(content, list):
                content = "".join(block if isinstance(block, str) else block.get("text", "")
                                  for block in content if isinstance(block, (str, dict)))
            if not isinstance(content, str):
                content = ""
            fenced = re.fullmatch(r"\s*```(?:json)?\s*([\s\S]*?)\s*```\s*", content)
            if fenced:
                content = fenced[1]
            if (message.response_metadata or {}).get("finish_reason") == "length":
                detail = "输出被截断，请减少任务数量、精简说明，同时保留所有必填字段与约束。"
            else:
                try:
                    candidate = ActionPlan.model_validate_json(content)
                    adjustment = repair_reduced_dependencies(candidate, prepared)
                    draft = schema.model_validate(candidate.model_dump(mode="json"))
                except ValidationError as error:
                    detail = validation_detail(error)
                else:
                    accepted_adjustment = adjustment
                    if adjustment:
                        self.notify("已核对缩减方案的前置依赖，并按缩减工时保留可执行任务")
                    self.notify("行动计划已通过结构、工时、预算与依赖校验")
                    result = self.format_result(draft)
                    break

            logger.warning("行动规划校验未通过（%s/%s）：%s", attempt, attempts, detail)
            action = "正在修正" if attempt < attempts else "已停止本次生成"
            self.notify(f"行动计划未通过校验，{action}（第 {attempt}/{attempts} 次）：{detail[:400]}")
            result = {"agent": self.name, "status": "validation_failed", "data": {},
                      "error": f"行动规划结果在 {attempt} 次尝试后仍未通过校验：{detail}"}
            if attempt < attempts:
                messages.extend([AIMessage(content=content), HumanMessage(content=
                    "上次 JSON 未通过校验，原因如下：\n" + detail +
                    "\n请逐项修正后返回完整 JSON。输出前请逐周加总 tasks 的 hours 以及 reduced_plan.keep_task_ids 对应任务的 hours，确保每周期均不超过上限；保持原始证据和 check_id，不增加用户时间或预算，无法安排的任务放入 deferred_actions。")])

        result["execution"] = {**metrics.summary(), "output_mode": "validated_json", "attempts": attempt}
        if accepted_adjustment:
            result["execution"]["reduced_plan_adjustment"] = accepted_adjustment
        if prepared.get("start_date_adjustment"):
            result["execution"]["start_date_adjustment"] = prepared["start_date_adjustment"]
        model_name = getattr(self.model, "model_name", None) or getattr(self.model, "model", None)
        if isinstance(model_name, str):
            result["execution"]["model"] = model_name
        return result


def _coerce_hours(value, default=1.0):
    try:
        hours = float(value)
    except (TypeError, ValueError):
        return default
    if hours != hours or hours <= 0:
        return default
    return round(hours, 2)


def _priority_rank(item):
    priority = str(item.get("priority") or "").strip().lower()
    cap_status = str(item.get("capability_status") or "").strip().lower()
    if priority == "critical" or item.get("critical") or item.get("is_critical_gap") or cap_status == "confirmed_gap":
        return 0
    if priority == "high" or item.get("feedback_boost") or item.get("source_type") == "mock_interview":
        return 1
    if priority == "low":
        return 3
    return 2


def replan_active_plan(
    plan_items,
    *,
    weekly_hours=None,
    constraints=None,
    new_evidence=None,
    withdrawn_evidence_ids=None,
    feedback_events=None,
    review=None,
):
    """Generate a scoped, explainable plan adjustment proposal without mutating caller inputs."""
    items = [deepcopy(item) for item in (plan_items or []) if isinstance(item, dict)]
    constraint_map = dict(constraints or {})
    if weekly_hours is None and constraint_map.get("weekly_hours") is not None:
        weekly_hours = constraint_map.get("weekly_hours")
    if weekly_hours is not None:
        try:
            weekly_hours = round(float(weekly_hours), 2)
        except (TypeError, ValueError) as exc:
            raise ValueError("每周可用时间必须是有效数字。") from exc
        if weekly_hours != weekly_hours or weekly_hours <= 0:
            raise ValueError("每周可用时间需大于 0 小时。")

    diff = {
        "kept": [],
        "trimmed": [],
        "deferred": [],
        "updated": [],
        "needs_review": [],
        "feedback_notes": [],
    }
    reasons = []
    touched_keys = set()

    def _item_key(idx, item):
        return str(item.get("id") or f"__idx_{idx}")

    if review:
        task_id = review.get("task_id")
        for idx, item in enumerate(items):
            if task_id:
                matches = item.get("id") == task_id
            else:
                due_date = str(item.get("due_date") or "")
                matches = (
                    item.get("status") != "done" and not item.get("deferred")
                    and (not due_date or due_date <= review["due_date"])
                )
            if not matches:
                continue
            item["needs_review"] = True
            item["review_reason"] = (
                f"用户报告岗位要求变化：{review['requirement']}"
                if task_id else "已到计划复核日期，请对照交付物和验收标准检查进度。"
            )
            entry = {"id": item.get("id"), "title": item.get("title"), "reason": item["review_reason"]}
            diff["needs_review"].append(entry)
            diff["updated"].append({**entry, "needs_review": True})
            touched_keys.add(_item_key(idx, item))
        if task_id and not touched_keys:
            raise ValueError("找不到需要核对的任务。")
        reasons.append(
            "用户提供了更新后的岗位要求，请核对对应任务和原有职业判断。"
            if task_id else f"复核日期 {review['due_date']} 已到，找到 {len(touched_keys)} 项待检查任务。"
        )

    # 1. Scoped partial update for newly arrived evidence (only touch matching requirement/task_id).
    ev_list = []
    if isinstance(new_evidence, dict):
        ev_list = [new_evidence]
    elif isinstance(new_evidence, list):
        ev_list = [ev for ev in new_evidence if isinstance(ev, dict)]
    if ev_list:
        matched_titles = []
        for ev in ev_list:
            ev_id = str(ev.get("id") or ev.get("evidence_id") or "").strip()
            ev_task_id = str(ev.get("task_id") or ev.get("source_id") or "").strip()
            ev_req = str(ev.get("requirement") or "").strip().lower()
            vstatus = str(ev.get("verification_status") or "self_reported").strip()
            for idx, item in enumerate(items):
                item_id = str(item.get("id") or "").strip()
                item_req = str(item.get("requirement") or "").strip().lower()
                item_title = str(item.get("title") or "").strip()
                match_by_id = bool(ev_task_id and item_id and ev_task_id == item_id)
                match_by_req = bool(
                    ev_req
                    and (
                        (item_req and (ev_req == item_req or ev_req in item_req or item_req in ev_req))
                        or (not item_req and ev_req in item_title.lower())
                    )
                )
                if not (match_by_id or match_by_req):
                    continue
                if ev_id:
                    ev_ids = list(item.get("evidence_ids") or [])
                    if ev_id not in ev_ids:
                        ev_ids.append(ev_id)
                    item["evidence_ids"] = ev_ids
                item["evidence_status"] = vstatus
                if vstatus == "artifact_verified":
                    item["needs_review"] = False
                    item["review_reason"] = ""
                    item["status"] = "done"
                touched_keys.add(_item_key(idx, item))
                matched_titles.append(item_title or item_id)
                diff["updated"].append({
                    "id": item_id,
                    "title": item_title,
                    "requirement": item.get("requirement") or "",
                    "verification_status": vstatus,
                    "reason": "新证据局部更新对应任务，未影响其他已核验条目",
                })
        if matched_titles:
            reasons.append(f"新证据仅局部更新了「{'、'.join(dict.fromkeys(matched_titles))}」，其余未受影响条目保持不变")

    # 2. Evidence withdrawal: flag dependent items needs_review without deleting user progress.
    withdrawn_set = {str(x).strip() for x in (withdrawn_evidence_ids or []) if str(x).strip()}
    if withdrawn_set:
        flagged_titles = []
        for idx, item in enumerate(items):
            item_ev_ids = {str(x).strip() for x in (item.get("evidence_ids") or []) if str(x).strip()}
            single_ev_id = str(item.get("evidence_id") or "").strip()
            if single_ev_id:
                item_ev_ids.add(single_ev_id)
            overlap = sorted(item_ev_ids & withdrawn_set)
            if not overlap:
                continue
            item["needs_review"] = True
            item["review_reason"] = f"关联证据（{', '.join(overlap)}）已撤回或过期，需重新核对"
            touched_keys.add(_item_key(idx, item))
            title = str(item.get("title") or item.get("id") or "")
            flagged_titles.append(title)
            entry = {
                "id": str(item.get("id") or ""),
                "title": title,
                "evidence_ids": overlap,
                "reason": item["review_reason"],
            }
            diff["needs_review"].append(entry)
            diff["updated"].append({**entry, "needs_review": True})
        if flagged_titles:
            reasons.append(f"证据撤回后已标记「{'、'.join(dict.fromkeys(flagged_titles))}」待复核，未删除已有进度")

    # 3. Real application & interview feedback integration (never downgrade on unreplied jobs).
    if isinstance(feedback_events, list) and feedback_events:
        incorporated_count = 0
        unreplied_count = 0
        for event in feedback_events:
            if not isinstance(event, dict):
                continue
            biz_status = str(event.get("business_status") or event.get("status") or "").strip().lower()
            is_unreplied = bool(event.get("unreplied")) or biz_status in {
                "sent_confirmed", "sent", "unreplied", "no_reply", "unknown", "pending"
            }
            event_title = str(event.get("title") or event.get("company") or "").strip()
            origin = {key: event[key] for key in ("event_id", "event_source", "occurred_at", "url_key") if event.get(key)}
            if is_unreplied:
                unreplied_count += 1
                diff["feedback_notes"].append({
                    "title": event_title,
                    "status": biz_status or "sent_confirmed",
                    "effect": "recorded_no_downgrade",
                    "note": "已投递未回复不推断为能力不足，不降级任何能力判断或任务。",
                    **origin,
                })
                continue
            incorporated_count += 1
            gap_req = str(event.get("gap_requirement") or event.get("requirement") or "").strip().lower()
            note_text = str(event.get("note") or event.get("feedback") or "").strip()
            diff["feedback_notes"].append({
                "title": event_title,
                "status": biz_status or "feedback",
                "effect": "incorporated",
                "note": note_text or f"已纳入真实求职/面试反馈（{biz_status or 'feedback'}）。",
                **origin,
            })
            is_conversation = biz_status in {"interview_scheduled", "reply_received", "interview", "replied"}
            if gap_req or is_conversation:
                for idx, item in enumerate(items):
                    if item.get("status") == "done":
                        continue
                    item_req = str(item.get("requirement") or "").strip().lower()
                    item_title = str(item.get("title") or "").strip().lower()
                    matched = False
                    if gap_req:
                        matched = gap_req in item_req or gap_req in item_title
                    elif is_conversation and item.get("source_type") == "mock_interview":
                        item_role = str(item.get("role") or "").strip().casefold()
                        job_role = event_title.casefold()
                        matched = bool(item_role and job_role and (item_role in job_role or job_role in item_role))
                    if matched:
                        if _priority_rank(item) > 1:
                            item["priority"] = "high"
                        item["feedback_boost"] = True
                        if note_text:
                            item["feedback_context"] = note_text[:300]
                        touched_keys.add(_item_key(idx, item))
                        diff["updated"].append({
                            "id": str(item.get("id") or ""),
                            "title": str(item.get("title") or ""),
                            "priority": item.get("priority") or "high",
                            "reason": f"结合真实反馈（{biz_status or 'feedback'}）提升优先级",
                        })
        if incorporated_count:
            reasons.append(f"已纳入 {incorporated_count} 条真实求职/面试反馈")
        if unreplied_count:
            reasons.append(f"{unreplied_count} 条未回复投递已记录为未知状态，未推断为能力不足")

    # 4. Weekly hours constraint reduction (strictly enforce cap, prioritize critical-gap tasks).
    total_active_hours = 0.0
    if weekly_hours is not None:
        active_entries = [
            (idx, item)
            for idx, item in enumerate(items)
            if str(item.get("status") or "").strip().lower() != "done"
        ]
        active_entries.sort(
            key=lambda pair: (
                _priority_rank(pair[1]),
                0 if str(pair[1].get("status") or "").strip().lower() == "doing" else 1,
                int(pair[1].get("week") or 999) if str(pair[1].get("week") or "").isdigit() else 999,
                pair[0],
            )
        )
        budget = float(weekly_hours)
        used = 0.0
        for idx, item in active_entries:
            item_id = str(item.get("id") or f"item-{idx + 1}")
            title = str(item.get("title") or item_id)
            item_hours = _coerce_hours(item.get("hours"), default=1.0)
            tier = _priority_rank(item)
            remaining = round(budget - used, 2)
            if item_hours <= remaining + 1e-6:
                if item.get("deferred"):
                    item["deferred"] = False
                    item.pop("defer_reason", None)
                    touched_keys.add(_item_key(idx, item))
                used = round(used + item_hours, 2)
                diff["kept"].append({"id": item_id, "title": title, "hours": item_hours})
            elif remaining >= 0.5 and (tier <= 1 or not diff["kept"]):
                item["original_hours"] = item_hours
                item["hours"] = remaining
                item["trimmed"] = True
                item["deferred"] = False
                item["trim_reason"] = f"每周工时调整为 {budget:g} 小时，保留核心任务并将工时由 {item_hours:g}h 缩减至 {remaining:g}h"
                used = round(used + remaining, 2)
                touched_keys.add(_item_key(idx, item))
                diff["trimmed"].append({
                    "id": item_id,
                    "title": title,
                    "old_hours": item_hours,
                    "new_hours": remaining,
                    "reason": item["trim_reason"],
                })
            else:
                item["deferred"] = True
                item["defer_reason"] = f"超出每周 {budget:g} 小时上限，优先保留高优先级/关键差距任务，本项暂缓"
                touched_keys.add(_item_key(idx, item))
                diff["deferred"].append({
                    "id": item_id,
                    "title": title,
                    "hours": item_hours,
                    "reason": item["defer_reason"],
                })
        total_active_hours = round(used, 2)
        summary_parts = [f"每周可用时间调整为 {budget:g} 小时，当前安排 {total_active_hours:g} 小时"]
        if diff["kept"]:
            summary_parts.append("保留：" + "、".join(entry["title"] for entry in diff["kept"]))
        if diff["trimmed"]:
            summary_parts.append(
                "缩减：" + "、".join(f"{e['title']}({e['old_hours']:g}h→{e['new_hours']:g}h)" for e in diff["trimmed"])
            )
        if diff["deferred"]:
            summary_parts.append("暂缓：" + "、".join(entry["title"] for entry in diff["deferred"]))
        reasons.append("；".join(summary_parts))
    else:
        for item in items:
            if str(item.get("status") or "").strip().lower() != "done" and not item.get("deferred"):
                total_active_hours = round(total_active_hours + _coerce_hours(item.get("hours"), default=1.0), 2)

    all_keys = {_item_key(idx, item) for idx, item in enumerate(items)}
    untouched_count = len(all_keys - touched_keys)

    return {
        "proposed_items": items,
        "diff": diff,
        "reason": "；".join(reasons) if reasons else "未发现需要调整的计划项，保持当前计划。",
        "weekly_hours": weekly_hours,
        "total_active_hours": total_active_hours,
        "untouched_count": untouched_count,
        "changed_count": len(touched_keys),
    }
