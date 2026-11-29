from copy import deepcopy
import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from pydantic import ValidationError, model_validator

from ..prompt.career_decision import CAREER_DECISION_PROMPT
from ..schemas.career_decision import CareerDecision, CareerDecisionInput, CareerTarget
from ..schemas.job import JobAnalysis, JobSource
from ..utils.evidence import copy_source_quote
from ..utils.dates import education_timeline_context, resume_date_context, verify_education_timeline_claims
from ..utils.decision_grounding import verify_candidate_boundaries, preparation_only_attendance_quote, model_attribution_questions
from ..utils.resume_digest import build_resume_evidence_digest
from .base import BaseAgent


def recruitment_context(result: dict) -> dict:
    """传递可追溯的原文和招聘汇总线索，保留证据等级与未确认条件。"""
    status = result.get("status", "skipped")
    data = result.get("data") or {}
    context = {"status": status, "outcome": data.get("outcome"), "findings": [], "limitations": [],
               "channel": "radar" if result.get("channel") == "radar" or result.get("radar") else "historical", "coverage": result.get("coverage", {})}
    if status == "skipped":
        return context
    context["limitations"].append("招聘搜索仅提供核实线索，不证明岗位仍开放或用户符合任职条件。")
    if status != "ok":
        context["limitations"].append("招聘搜索未提供可用结果，不能据此判断没有招聘机会。")
        return context
    sources = {source["source_id"]: source for source in result.get("sources", [])
               if source.get("source_id") and (source.get("read_state") == "read" or
                   source.get("origin") == "radar" and source.get("read_state") in {"listing", "partial"}
                   and source.get("source_type") in {"aggregate", "snapshot", "import", "official_site", "jobhunter"}
                   and isinstance(source.get("job"), dict) and source["job"].get("role"))}
    omitted = False
    for finding in data.get("findings", []):
        source = sources.get(finding.get("source_id"))
        if source is None:
            omitted = True
            continue
        original = str(source.get("title", "")) + "\n" + str(source.get("content", ""))
        quotes = [copy_source_quote(quote, original) for quote in finding.get("evidence_quotes", [])]
        if not quotes or any(quote is None for quote in quotes):
            omitted = True
            continue
        listing = source.get("read_state") == "listing"
        partial = source.get("read_state") == "partial"
        unverified = list(finding.get("unverified_conditions", []))
        if listing:
            unverified.append("依据为招聘汇总条目，未读取具体岗位全文，不能证明岗位职责、开放状态或用户符合任职条件")
        elif partial:
            unverified.append("岗位原文仅部分读取，只能引用已读部分，不能推断未读图片或段落中的条件")
        context["findings"].append({
            "reference": "search:" + source["source_id"], "title": source.get("title", ""),
            "url": source.get("url", ""), "published_at": source.get("published_at"),
            "match_status": "needs_confirmation" if listing or partial else finding.get("match_status", "needs_confirmation"),
            "evidence_kind": "recruitment_listing" if listing else "partial_page" if partial else "read_page", "source_type": source.get("source_type", "historical"),
            "updated_at": source.get("updated_at"), "verification_details": source.get("verification_details", {}),
            "evidence_quotes": quotes, "unverified_conditions": list(dict.fromkeys(unverified)),
        })
    if omitted:
        context["limitations"].append("部分招聘线索只有摘要、图片或引文无法核对，未作为决策材料。")
    context["limitations"].extend(data.get("limitations", []))
    return context


def _prepare_target(target: CareerTarget, index: int) -> tuple[dict, list[dict]]:
    """复用上游数据结构，隔离各目标的来源编号；不重复验证上游分析引文。"""
    result = target.job_analysis
    if result.get("status") == "insufficient_evidence" and not result.get("sources"):
        job = {"summary": "本次筛选条件下岗位证据不足，要求待核实。", "findings": [],
               "related_roles": [], "source_assessments": [], "limitations": ["不能据此断言没有合适岗位。"]}
    else:
        job = JobAnalysis.model_validate(result.get("data")).model_dump()
    originals = [JobSource.model_validate(source) for source in result["sources"]]
    source_map = {source.chunk_id: f"T{index}JD{number}" for number, source in enumerate(originals, 1)}
    if len(source_map) != len(originals):
        raise ValueError(f"目标 {target.target_id} 的岗位来源 chunk_id 重复")
    if target.target_type == "job":
        paths = {source.file_path for source in originals if source.file_path != "unknown_source"}
        if len(paths) > 1:
            raise ValueError(f"目标 {target.target_id} 包含多条岗位来源，请拆分或使用 direction")
    for finding in job["findings"] + job["related_roles"]:
        for evidence in finding["evidence"]:
            if evidence["chunk_id"] not in source_map:
                raise ValueError(f"目标 {target.target_id} 引用了不存在的岗位来源")
            evidence["chunk_id"] = source_map[evidence["chunk_id"]]
    core_evidence = {}
    declared = result.get("scope", {}).get("requirement_source_ids")
    for finding in job["findings"]:
        if finding["category"] == "other":
            continue
        for evidence in finding["evidence"]:
            original_id = next(key for key, mapped in source_map.items() if mapped == evidence["chunk_id"])
            if declared is not None and original_id not in declared:
                continue
            core_evidence.setdefault(evidence["chunk_id"], []).append({
                "quote": evidence["quote"], "requirement": finding["requirement"],
                "statement": finding["statement"], "category": finding["category"]})
    for assessment in job.get("source_assessments", []):
        if assessment["chunk_id"] in source_map:
            assessment["chunk_id"] = source_map[assessment["chunk_id"]]
    sources = [{
        "source_id": source_map[source.chunk_id], "kind": "job", "target_id": target.target_id,
        "content": source.content, "chunk_id": source.chunk_id, "file_path": source.file_path,
        "metadata": source.metadata,
        "usable_for_requirements": bool(core_evidence.get(source_map[source.chunk_id])),
        "requirement_evidence": core_evidence.get(source_map[source.chunk_id], []),
    } for source in originals]
    return {
        "target_id": target.target_id, "title": target.title, "target_type": target.target_type,
        "job_analysis": job, "source_ids": list(source_map.values()),
        "requirement_source_ids": list(core_evidence),
        "retrieval_scope": result.get("scope", {}),
    }, sources


def verify_career_decision(data: dict, prepared: dict) -> list[str]:
    """只检查引用、关联和具体岗位的硬条件；不替模型决定能力取舍。"""
    analysis = CareerDecision.model_validate(data)
    errors = verify_education_timeline_claims(data, "\n".join(
        source["content"] for source in prepared["sources"] if source["kind"] == "resume"))
    factual_text = "\n".join(source["content"] for source in prepared["sources"] if source["kind"] in {"resume", "additional_evidence"})
    errors.extend(verify_candidate_boundaries(data, factual_text))
    sources = {source["source_id"]: source for source in prepared["sources"]}
    originals = {key: re.sub(r"\s+", " ", source["content"]).strip() for key, source in sources.items()}
    targets = {target["target_id"]: target for target in prepared["targets"]}
    decisions = {item.target_id: item.decision for item in analysis.assessments}
    if len(decisions) != len(analysis.assessments) or set(decisions) != set(targets):
        errors.append("assessments 必须各一次覆盖全部可用 target_id")

    checks = {}
    def asserts_confirmed_conflict(text):
        text = re.sub(r"(?:不构成|不能(?:据此)?判定|不能(?:视为|认定)|不存在|没有).{0,12}(?:明确资格差距|明确硬条件冲突|确定不符合)", "", text)
        return bool(re.search(r"明确资格差距|明确硬条件冲突|确定不符合", text))
    if not any(check.status == "confirmed_gap" for item in analysis.assessments for check in item.checks) and asserts_confirmed_conflict(analysis.summary):
        errors.append("摘要与检查项不一致：没有confirmed_gap，不可写明确资格差距/明确硬条件冲突；应写资格未知、待核实，不能把材料缺项升级为结论")
    for assessment in analysis.assessments:
        if not any(check.status == "confirmed_gap" for check in assessment.checks) and asserts_confirmed_conflict(assessment.conclusion):
            errors.append(f"目标{assessment.target_id}的conclusion与checks不一致：没有已确认差距，不能写明确资格差距或冲突")
        target = targets.get(assessment.target_id, {})
        if not target.get("requirement_source_ids", target.get("source_ids", [])):
            if assessment.checks or assessment.decision != "insufficient_information":
                errors.append(f"目标 {assessment.target_id} 没有相关核心岗位要求，checks应为空且结论为insufficient_information，不能用相邻岗位凑门槛")
        elif not assessment.checks:
            errors.append(f"目标 {assessment.target_id} 已有相关要求，应逐项对照，不可用空检查绕过证据校验")
        if assessment.exploration:
            errors.extend(verify_exploration(assessment, target))
        for check in assessment.checks:
            if check.status == "confirmed_gap" and check.kind == "hard_condition" and re.search(r"学历|学位|硕士|博士|本科|工作经验|研发经验|年.{0,6}经验", check.requirement):
                quoted = "\n".join(item.quote for item in check.candidate_evidence)
                if not re.search(r"最高学历|没有|不具备|未取得|仅有|只有|无相关|累计.{0,8}(?:工作|经验)|(?:工作|研发|相关)经验(?:为|共|累计|：|:)\s*\d+", quoted):
                    errors.append(f"{check.check_id} 缺少用户明示最高学历/完整工作年限或明确不满足的证据，不能用可见教育或实习片段判confirmed_gap")
            if check.status == "confirmed_gap" and re.search(r"未说明|没有说明|没有显示|未显示|缺少.{0,12}证据|没有.{0,12}证据|未提供|未体现|目前可见", check.reasoning):
                explicit = "\n".join(item.quote for item in check.candidate_evidence)
                if not re.search(r"没有|不具备|不满足|未取得|最高学历|仅有|只有|无相关|无法|不能|不接受|累计.{0,6}(?:工作|经验)|相关工作经验(?:为|共)", explicit):
                    errors.append(f"{check.check_id} 仅依据材料未说明/未显示，不能判confirmed_gap；应unknown/evidence_missing，并独立核实最高学历或完整工作年限")
            if check.status == "supported" and re.search(r"兴趣", check.requirement) and re.search(r"明确.{0,12}兴趣|浓厚兴趣", check.reasoning):
                if not any(re.search(r"兴趣|热爱|喜欢|希望从事|有志于|愿意持续", item.quote) for item in check.candidate_evidence):
                    errors.append(f"{check.check_id} 将比较/探索方向当成明确兴趣；引用没有表达兴趣的原句时保留未知，不推断个人意愿")
            if check.check_id in checks:
                errors.append(f"check_id 重复：{check.check_id}")
            checks[check.check_id] = assessment.target_id
            for side, citations in (("job", check.job_evidence), ("candidate", check.candidate_evidence)):
                for citation in citations:
                    source = sources.get(citation.source_id)
                    if source is None:
                        errors.append(f"引用了不存在的 source_id：{citation.source_id}")
                        continue
                    if side == "job":
                        valid = source["kind"] == "job" and source.get("target_id") == assessment.target_id
                        if not source.get("usable_for_requirements", True):
                            errors.append(f"{assessment.target_id}/{check.check_id} 使用了无关或仅排除说明的岗位来源，不能作为目标要求")
                        approved = source.get("requirement_evidence")
                        if approved is not None:
                            normalize = lambda text: re.sub(r"\s+", "", text)
                            supports = [item for item in approved if normalize(citation.quote) in normalize(item["quote"])
                                        or normalize(item["quote"]) in normalize(citation.quote)]
                            if not supports:
                                errors.append(f"{check.check_id} 的岗位引文未对应上游已核实核心要求，请使用requirement_evidence中的原文")
                            elif check.importance == "required" and not any(item["requirement"] == "required" for item in supports):
                                errors.append(f"{check.check_id} 把优先或未明确强制的条件提升成required，请保留原强制程度")
                    else:
                        valid = source["kind"] in {"resume", "additional_evidence", "preferences"}
                        if check.kind == "hard_condition" and re.search(r"到岗|出勤|每周.{0,6}天|连续.{0,8}月", check.requirement):
                            if preparation_only_attendance_quote(citation.quote):
                                errors.append(f"{check.check_id} 用准备工时/预算证明出勤资格，请独立核实到岗条件")
                    if not valid:
                        errors.append(f"{assessment.target_id}/{check.check_id} 的证据来源归属错误：{citation.source_id}")
                    if re.sub(r"\s+", " ", citation.quote).strip() not in originals[citation.source_id]:
                        prefix = copy_source_quote(citation.quote[:12], source["content"])
                        offset = source["content"].find(prefix) if prefix else -1
                        context = source["content"][offset:offset + 350] if offset >= 0 else "请重新定位该来源"
                        errors.append(f"{assessment.target_id}/{check.check_id} 的引文不是 {citation.source_id} 的连续原文，错误引文：{citation.quote!r}；请直接复制。原文上下文：{context!r}")

        if targets.get(assessment.target_id, {}).get("target_type") == "job":
            hard = [check for check in assessment.checks
                    if check.kind == "hard_condition" and check.importance == "required"]
            if any(check.status == "confirmed_gap" for check in hard):
                if assessment.decision != "not_recommended":
                    errors.append(f"目标 {assessment.target_id} 有明确硬条件冲突，当前不应推荐")
            elif any(check.status != "supported" for check in hard) and assessment.decision == "recommended":
                errors.append(f"目标 {assessment.target_id} 有待确认的硬条件，应保留条件性结论")
        elif assessment.decision == "not_recommended" and not any(check.status == "confirmed_gap" for check in assessment.checks):
            errors.append(f"目标 {assessment.target_id} 没有已确认冲突，仅有材料缺项或相邻任务差异，不能否定整个方向；保留conditional或insufficient_information并说明样本范围")

    for action in analysis.next_actions:
        if checks.get(action.check_id) != action.target_id:
            errors.append(f"行动未关联同一目标下的有效 check：{action.check_id}")
        elif action.kind == "apply" and decisions[action.target_id] in {"not_recommended", "insufficient_information"}:
            errors.append(f"目标 {action.target_id} 当前结论不支持投递行动")
    for request in analysis.evidence_requests:
        if request.target_id not in targets:
            errors.append(f"补查请求引用了不可用的 target_id：{request.target_id}")
        if re.search(r"用户|候选人|求职者|你的|你是否|我是否|简历|学生是否具备|有没有做过|会不会", request.question):
            errors.append("岗位补查只能查询公开岗位要求，不能查询用户是否会某项能力；个人材料不足时给追问或分支式能力验证路径")
    return list(dict.fromkeys(errors))


def verify_exploration(assessment, target):
    """Development opportunities are hypotheses tied to approved capability checks."""
    path = assessment.exploration
    if path is None:
        return []
    errors, seen = [], set()
    checks = {item.check_id: item for item in assessment.checks}
    blocked = target.get("target_type") == "job" and any(
        item.kind == "hard_condition" and item.importance == "required" and item.status == "confirmed_gap"
        for item in assessment.checks)
    if blocked:
        errors.append("具体岗位有明确硬条件冲突，不能用能力探索路径绕过资格要求")
    for step in path.steps:
        check = checks.get(step.check_id)
        if check is None or check.kind != "capability":
            errors.append("职业探索步骤必须关联同一目标下有岗位依据的能力要求，不能用练习解决学历、地点或到岗条件")
        elif check.status == "supported":
            errors.append("职业探索应优先验证或发展尚未支持的能力，不要求已充分支持的能力重新从零练习")
        if step.check_id in seen:
            errors.append("职业探索能力要求不能重复")
        seen.add(step.check_id)
    text = path.summary + "\n" + "\n".join(
        "\n".join((step.if_already_done, step.if_not_done, step.deliverable, step.acceptance_criteria)) for step in path.steps)
    for promise in re.finditer(r"(?:就能|就可以|即可|便能|一定能|必定能|保证)(?:胜任|入职|录用|拿到.{0,6}offer)|保证.{0,6}录用", text, re.I):
        prefix = text[max(0, promise.start() - 18):promise.start()]
        if re.search(r"(?:(?:不|不能|无法)(?:据此|就此|直接)?|并非|不等于|不代表|不意味着)(?:完成(?:练习|任务|项目)(?:后)?)?$", prefix):
            continue
        errors.append("职业探索不能承诺完成练习就能胜任或保证录用，应在成果验证后重新对照岗位")
        break
    return errors


def exploration_required(assessment, target):
    if target.get("target_type") == "job" and any(
        item.kind == "hard_condition" and item.importance == "required" and item.status == "confirmed_gap"
        for item in assessment.checks):
        return False
    return any(item.kind == "capability" and item.status != "supported" for item in assessment.checks)


class CareerDecisionAgent(BaseAgent):
    """接收学生原文和 1—5 个目标的岗位 Agent 结果，不重复读取文件或检索岗位。"""

    name = "career_decision"
    system_prompt = CAREER_DECISION_PROMPT

    @staticmethod
    def prepare(payload: dict) -> dict:
        request = CareerDecisionInput.model_validate(payload)
        analysis_date = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        sources = [
            {"source_id": source_id, "kind": kind, "content": content}
            for source_id, kind, content in (
                ("R1", "resume", request.raw_resume),
                ("U1", "additional_evidence", request.additional_evidence),
                ("P1", "preferences", request.preferences),
            ) if content
        ]
        sources.extend({
            "source_id": f"U{index + 2}", "kind": "additional_evidence",
            "content": item.answer, "question": item.question,
        } for index, item in enumerate(request.clarifications))
        targets, limitations = [], []
        document = request.resume_analysis.get("document") or {}
        if document.get("status") == "partial":
            limitations.append("简历仅部分读取成功，未读取内容不能用于否定学生能力。")
        limitations.extend(document.get("warnings") or [])
        if request.resume_analysis and request.resume_analysis.get("status") != "ok":
            limitations.append("简历 Agent 未成功完成诊断，当前仅依据提供的学生原文判断。")
        recruitment = recruitment_context(request.recruitment_search)
        limitations.extend(recruitment["limitations"])
        for feedback in request.evidence_feedback:
            if feedback.outcome != "added":
                outcome = "未取得新证据" if feedback.outcome == "no_new_evidence" else "暂不可用"
                limitations.append(f"目标 {feedback.target_id} 的岗位补查{outcome}，相关条件仍需核实：{feedback.question}")

        for index, target in enumerate(request.targets, 1):
            result = target.job_analysis
            if result.get("status") == "insufficient_evidence" and not result.get("sources"):
                prepared_target, _ = _prepare_target(target, index)
                targets.append(prepared_target)
                limitations.append(f"目标 {target.target_id} 在本次筛选条件下缺少岗位证据，应保留未知，可在预算内补查，不能断言没有岗位。")
                continue
            if result.get("status") != "ok" or not result.get("sources"):
                limitations.append(f"目标 {target.target_id} 的岗位分析未成功或缺少原文，本次不形成匹配结论。")
                continue
            prepared_target, job_sources = _prepare_target(target, index)
            targets.append(prepared_target)
            sources.extend(job_sources)
            # Recruiting opportunities remain separately traceable context. A page has not
            # been reviewed against every direction merely because it was read successfully.
            # Only the target's JobAnalysis can authorize requirement evidence.
            limitations.append(f"目标 {target.target_id} 仅依据本次岗位样本，不代表整个方向或当前仍在招聘。")
            scope = result.get("scope") or {}
            # 上游模型的局限可能只适用于岗位分析阶段；保留在 job_analysis 中供复核，
            # 不将“该阶段未接收简历”等说明直接升级为本次决策的事实性限制。
            details = [
                scope[field] for field in ("description", "completeness") if scope.get(field)
            ]
            limitations.extend(f"目标 {target.target_id}：{detail}" for detail in details)
        resume_digest = build_resume_evidence_digest(request.raw_resume, request.resume_analysis)
        return {
            "model_attribution_questions": model_attribution_questions(request.raw_resume),
            "analysis_date": analysis_date.isoformat(), "date_context": resume_date_context(request.raw_resume, analysis_date),
            "education_timeline": education_timeline_context(request.raw_resume),
            "question": request.question, "sources": sources, "targets": targets,
            "capacity_boundary": "准备/学习工时和预算仅约束准备计划，不代表工作出勤、实习时长或到岗能力；这些条件须独立确认。",
            "recruitment_context": recruitment,
            "evidence_rounds_remaining": request.evidence_rounds_remaining,
            "evidence_feedback": [item.model_dump() for item in request.evidence_feedback],
            # 简历质量诊断不是能力事实来源；隔离其未经验证的推断，避免错误意见被下游复述。
            "resume_analysis": {"status": request.resume_analysis.get("status"), "document": document,
                "diagnostics": {key: request.resume_analysis.get("data", {}).get(key, [])
                                for key in ("highlights", "missing_information")}},
            "input_limitations": list(dict.fromkeys(limitations)),
            "_resume_digest": resume_digest,
        }

    def make_inputs(self, prepared: dict):
        """Send verbatim resume evidence excerpts and usable job sources to the LLM while keeping full prepared data for local verification."""
        digest = prepared.get("_resume_digest") or {}
        prompt_payload = {key: value for key, value in prepared.items() if not key.startswith("_")}

        compact_sources = []
        omitted_by_target: dict[str, int] = {}
        for source in prompt_payload.get("sources", []):
            kind = source.get("kind")
            if kind == "resume" and source.get("source_id") == "R1" and digest.get("mode") == "evidence_digest":
                compact_sources.append({**source, "content": digest["content"]})
            elif kind == "job":
                if not source.get("usable_for_requirements", True):
                    tid = str(source.get("target_id") or "")
                    omitted_by_target[tid] = omitted_by_target.get(tid, 0) + 1
                    continue
                meta = source.get("metadata") if isinstance(source.get("metadata"), dict) else {}
                compact_job_source = {
                    "source_id": source.get("source_id"),
                    "kind": kind,
                    "target_id": source.get("target_id"),
                    "content": source.get("content", ""),
                    "usable_for_requirements": True,
                    "requirement_evidence": source.get("requirement_evidence", []),
                }
                if meta.get("unverified_conditions"):
                    compact_job_source["metadata"] = {"unverified_conditions": meta["unverified_conditions"]}
                compact_sources.append(compact_job_source)
            else:
                compact_sources.append(source)
        prompt_payload["sources"] = compact_sources

        if isinstance(prompt_payload.get("targets"), list):
            compact_targets = []
            for target in prompt_payload["targets"]:
                if not isinstance(target, dict):
                    compact_targets.append(target)
                    continue
                ja = target.get("job_analysis") if isinstance(target.get("job_analysis"), dict) else {}
                compact_findings = [
                    {
                        "category": f.get("category"),
                        "requirement": f.get("requirement"),
                        "statement": f.get("statement"),
                        "source_ids": list(dict.fromkeys(ev.get("chunk_id") for ev in (f.get("evidence") or []) if ev.get("chunk_id"))),
                    }
                    for f in (ja.get("findings") or [])
                    if isinstance(f, dict)
                ]
                compact_target = {
                    "target_id": target.get("target_id"),
                    "title": target.get("title"),
                    "target_type": target.get("target_type"),
                    "source_ids": target.get("requirement_source_ids") or target.get("source_ids", []),
                    "requirement_source_ids": target.get("requirement_source_ids", []),
                    "retrieval_scope": target.get("retrieval_scope", {}),
                    "job_analysis": {
                        "summary": ja.get("summary", ""),
                        "findings": compact_findings,
                        "limitations": ja.get("limitations", []),
                    },
                }
                omitted = omitted_by_target.get(str(target.get("target_id") or ""), 0)
                if omitted:
                    compact_target["omitted_unusable_job_sources"] = omitted
                compact_targets.append(compact_target)
            prompt_payload["targets"] = compact_targets

        if digest.get("mode") == "evidence_digest":
            prompt_payload["resume_prompt_note"] = (
                "R1 已按上游 resume_analysis 提炼为逐字原文证据摘录，所有片段均取自完整简历原文；"
                "引用时直接复制 R1 连续片段，未出现的经历仍保持未知。"
            )
        return {"messages": [HumanMessage(content=json.dumps(prompt_payload, ensure_ascii=False))]}

    def should_run(self, prepared: dict) -> bool:
        return bool(prepared["targets"]) and any(
            source["kind"] in {"resume", "additional_evidence"} for source in prepared["sources"]
        )

    async def _arun_prepared(self, prepared, config=None):
        return await self._arun_validated_json(prepared, config=config)

    def get_output_schema(self, prepared: dict):
        originals = {source["source_id"]: source["content"] for source in prepared["sources"]}

        class GroundedCareerDecision(CareerDecision):
            @model_validator(mode="after")
            def check_evidence(self):
                for assessment in self.assessments:
                    for check in assessment.checks:
                        for evidence in check.job_evidence + check.candidate_evidence:
                            copied = copy_source_quote(evidence.quote, originals.get(evidence.source_id, ""))
                            if copied is not None:
                                evidence.quote = copied
                errors = verify_career_decision(self.model_dump(), prepared)
                targets = {target["target_id"]: target for target in prepared["targets"]}
                for assessment in self.assessments:
                    if exploration_required(assessment, targets.get(assessment.target_id, {})):
                        if assessment.exploration is None:
                            errors.append("能力证据不足时不能只要求补简历：请给出基于岗位要求的exploration，包含已有成果与尚未做过两条路径")
                        capabilities = [item for item in assessment.checks if item.kind == "capability"]
                        if capabilities and all(item.status in {"evidence_missing", "unknown"} for item in capabilities):
                            if assessment.decision != "conditional":
                                errors.append("已有岗位要求而个人能力材料不足时，应使用conditional给出探索前提，不因缺少简历证据停止分析或直接认定已胜任")
                if errors:
                    raise ValueError("；".join(errors))
                return self

        return GroundedCareerDecision

    async def arun(self, payload: dict, config: RunnableConfig | None = None) -> dict:
        prepared = self.prepare(payload)
        result = await self._arun_prepared(prepared, config=config)
        digest = prepared.get("_resume_digest") or {}
        if digest:
            result.setdefault("execution", {})["resume_prompt"] = {
                "mode": digest.get("mode"),
                "raw_chars": digest.get("raw_chars", 0),
                "sent_chars": digest.get("sent_chars", 0),
                "saved_chars": digest.get("saved_chars", 0),
            }
        result.update(sources=prepared["sources"], input_limitations=prepared["input_limitations"])
        if result["status"] == "ok":
            try:
                errors = verify_career_decision(result["data"], prepared)
            except ValidationError as error:
                errors = [str(error)]
            if errors:
                result.update(status="validation_failed", data={}, error="；".join(errors))
            else:
                result["data"]["limitations"] = list(dict.fromkeys(
                    prepared["input_limitations"] + result["data"].get("limitations", [])
                ))
        return result
