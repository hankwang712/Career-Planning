"""Career Agent 12-tool pack + user-input helper + domain outcome verifier.

All tools call service-layer functions directly (zero self-HTTP calls), enforce
strict owner/path fences, never fabricate JDs or user answers, and never perform
external sending or touch greeting automation.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

try:
    from backend.advisor.harness import (
        ArtifactStore,
        FenceViolationError,
        Observation,
        RunEvent,
        ToolRegistry,
        ToolSpec,
        WorkspaceFence,
    )
except ImportError:
    from advisor.harness import (
        ArtifactStore,
        FenceViolationError,
        Observation,
        RunEvent,
        ToolRegistry,
        ToolSpec,
        WorkspaceFence,
    )

from .. import career, discovery, mock_interview, recruitment_pipeline
from ..report.planning import replan_active_plan
from ..report.tracker import _career_tracker_now, _refresh_tracker_progress
from ..user_state import APP_DATA_LOCK, _chat_resume_source, _load_user_state, _save_user_state

CAREER_AGENT_TOOL_NAMES: tuple[str, ...] = (
    "read_career_context",
    "search_job_evidence",
    "discover_directions",
    "check_requirement",
    "read_existing_artifact",
    "propose_growth_task",
    "verify_task_artifact",
    "repractice_question",
    "propose_resume_revision",
    "prepare_application",
    "read_feedback",
    "propose_plan_revision",
    "request_user_input",
)

JobSearcher = Callable[[str, str, int], list[dict[str, Any]]]
ResumeProvider = Callable[[str], dict[str, Any]]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_job_searcher(query: str, city: str = "", limit: int = 5) -> list[dict[str, Any]]:
    """Query real local job market candidates without ever fabricating JDs."""
    try:
        from backend.advisor.schemas.job import JobAnalysisInput
        from backend.advisor.tools.job_retrieval import local_job_candidates
    except ImportError:
        from advisor.schemas.job import JobAnalysisInput
        from advisor.tools.job_retrieval import local_job_candidates

    rows = local_job_candidates(JobAnalysisInput(target_role=query, question=query), limit=limit)
    out: list[dict[str, Any]] = []
    for idx, row in enumerate(rows or [], 1):
        text = str(row.get("content") or "").strip()
        if not text:
            continue
        out.append(
            {
                "id": str(row.get("chunk_id") or f"local-job-{idx}"),
                "source": str(row.get("file_path") or row.get("reference_id") or "local_export"),
                "text": text[:1800],
                "label": "本地岗位记录（招聘状态及适用性待核实）",
            }
        )
    return out


def _tokens(text: str) -> set[str]:
    low = str(text or "").casefold()
    raw = re.findall(r"[a-z0-9_+#.-]{2,}|[\u4e00-\u9fff]{2,}", low)
    expanded: set[str] = set()
    for tok in raw:
        expanded.add(tok)
        if re.fullmatch(r"[\u4e00-\u9fff]{3,}", tok):
            for i in range(len(tok) - 1):
                expanded.add(tok[i : i + 2])
    return expanded


def _text_matches_requirement(requirement: str, text: str) -> bool:
    req = str(requirement or "").strip().casefold()
    body = str(text or "").strip().casefold()
    if not req or not body:
        return False
    if req in body:
        return True
    req_tokens = _tokens(req)
    body_tokens = _tokens(body)
    if not req_tokens or not body_tokens:
        return False
    overlap = req_tokens & body_tokens
    return len(overlap) >= max(1, min(2, len(req_tokens)))


def _plain_quote(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold()


# ---------------------------------------------------------------------------
# Pydantic input schemas for all 12 Career Agent tools + request_user_input
# ---------------------------------------------------------------------------


class ReadCareerContextInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: str = Field(default="", max_length=200)
    include_withdrawn: bool = False


class SearchJobEvidenceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=200)
    city: str = Field(default="", max_length=100)
    limit: int = Field(default=5, ge=1, le=20)


class DiscoverDirectionsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    experience: str = Field(min_length=1, max_length=6000)
    weekly_hours: float | None = Field(default=None, gt=0, le=40)
    city: str = Field(default="", max_length=100)
    preferences: str = Field(default="", max_length=1000)
    answered_questions: list[str] = Field(default_factory=list, max_length=20)


class CheckRequirementInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: str = Field(min_length=1, max_length=200)
    requirement: str = Field(min_length=1, max_length=300)
    job_evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    job_evidence_text: str = Field(default="", max_length=4000)
    personal_evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    personal_evidence_text: str = Field(default="", max_length=4000)
    candidate_confirmed_gap: bool = False
    claimed_quote: str = Field(default="", max_length=1000)
    source_text: str = Field(default="", max_length=8000)
    persist_finding: bool = True


class ReadExistingArtifactInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    artifact_id: str = Field(default="", max_length=120)
    source_kind: Literal["artifact", "resume", "tracker"] = "artifact"
    path: str | None = Field(default=None, max_length=500)


class ProposeGrowthTaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    requirement: str = Field(min_length=1, max_length=300)
    deliverable: str = Field(min_length=1, max_length=400)
    acceptance_criteria: str = Field(min_length=1, max_length=500)
    hours: float = Field(default=2.0, gt=0, le=40)
    source_finding_id: str = Field(default="", max_length=120)
    source_type: str = Field(default="agent_finding", max_length=60)
    source_session: str = Field(default="", max_length=120)
    source_question: str = Field(default="", max_length=120)
    capability_status: str = Field(default="confirmed_gap", max_length=40)
    priority: Literal["critical", "high", "medium", "low"] = "high"
    task_id: str | None = Field(default=None, max_length=120)


class VerifyTaskArtifactInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str = Field(min_length=1, max_length=120)
    artifact_text: str = Field(default="", max_length=4000)
    artifact_ref: str = Field(default="", max_length=1000)
    deliverable_notes: str = Field(default="", max_length=2000)
    mark_task_done: bool = False
    write_back: bool = True
    target: str = Field(default="", max_length=200)


class RepracticeQuestionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question_id: str = Field(min_length=1, max_length=120)
    original_question: str = Field(min_length=1, max_length=1000)
    original_answer: str = Field(default="", max_length=4000)
    task_id: str = Field(default="", max_length=120)
    target: str = Field(default="", max_length=200)
    requirement: str = Field(default="", max_length=300)


class ProposeResumeRevisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    section: str = Field(min_length=1, max_length=120)
    original_text: str = Field(default="", max_length=4000)
    proposed_text: str = Field(min_length=1, max_length=4000)
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    reason: str = Field(default="", max_length=500)


class PrepareApplicationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_title: str = Field(min_length=1, max_length=200)
    company: str = Field(min_length=1, max_length=200)
    source: str = Field(default="manual", max_length=80)
    url_key: str = Field(default="", max_length=300)
    resume_version: str = Field(default="", max_length=120)
    cover_note: str = Field(default="", max_length=2000)


class ReadFeedbackInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: str = Field(default="", max_length=200)


class ProposePlanRevisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    weekly_hours: float | None = Field(default=None, gt=0, le=40)
    trigger_event: str = Field(default="constraint_change", max_length=120)
    goal_id: str = Field(default="", max_length=120)
    withdrawn_evidence_ids: list[str] = Field(default_factory=list, max_length=30)
    include_feedback: bool = True
    reason: str = Field(default="", max_length=500)


class RequestUserInputArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1, max_length=1000)
    missing_fields: list[str] = Field(default_factory=list, max_length=10)
    context: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Tool registration
# ---------------------------------------------------------------------------


def register_career_agent_tools(
    registry: ToolRegistry,
    *,
    owner: str,
    artifacts: ArtifactStore,
    fence: WorkspaceFence | None = None,
    job_searcher: JobSearcher | None = None,
    resume_provider: ResumeProvider | None = None,
    user_texts: tuple[str, ...] = (),
) -> ToolRegistry:
    """Register all 12 Career Agent tools + request_user_input into `registry`."""
    active_fence = fence or registry.fence
    active_fence.check_owner(owner)
    search_jobs = job_searcher or _default_job_searcher
    get_resume = resume_provider or _chat_resume_source

    # 1. read_career_context (readonly)
    def _read_career_context(target: str = "", include_withdrawn: bool = False) -> Observation:
        active_fence.check_owner(owner)
        snap = career.snapshot(owner)
        state = _load_user_state(owner)
        disc = state.get("career_discovery") if isinstance(state.get("career_discovery"), dict) else {}
        report_state = state.get("career_report") if isinstance(state.get("career_report"), dict) else {}
        tracker = report_state.get("tracker") if isinstance(report_state.get("tracker"), dict) else {}
        plan_items = list(tracker.get("plan_items") or [])

        evidence_refs = career.list_career_evidence(
            owner,
            target=target or None,
            include_withdrawn=include_withdrawn,
            limit=100,
        )
        verified_refs = [e for e in evidence_refs if e.get("verification_status") == "artifact_verified"]
        unverified_refs = [e for e in evidence_refs if e.get("verification_status") != "artifact_verified"]
        findings = career.list_career_findings(owner, target=target or None, limit=100)
        revisions = career.list_decision_revisions(owner, limit=10)

        active_goals = [g for g in (snap.get("goals") or []) if g.get("status") == "active"]
        constraints = {
            "weekly_hours": tracker.get("weekly_hours") or (disc.get("constraints") or {}).get("weekly_hours"),
            "city": (disc.get("constraints") or {}).get("city") or (snap.get("profile") or {}).get("city") or "",
            "timeline": (disc.get("constraints") or {}).get("timeline") or "",
        }
        payload = {
            "owner": owner,
            "goals": active_goals,
            "constraints": constraints,
            "discovery": {
                "discovery_id": disc.get("discovery_id", ""),
                "status": disc.get("status", ""),
                "selected_title": disc.get("selected_title", ""),
                "directions_count": len(disc.get("directions") or []),
            },
            "verified_evidence_refs": verified_refs,
            "unverified_evidence_refs": unverified_refs,
            "career_findings": findings,
            "plan_items": plan_items,
            "recent_revisions": revisions,
        }
        return Observation(
            ok=True,
            status="ok",
            summary=(
                f"已读取职业上下文：活跃目标 {len(active_goals)} 个，已核验证据 {len(verified_refs)} 条，"
                f"待核验/其他证据 {len(unverified_refs)} 条，能力判断 {len(findings)} 条，成长任务 {len(plan_items)} 项。"
            ),
            data=payload,
        )

    # 2. search_job_evidence (readonly)
    def _search_job_evidence(query: str, city: str = "", limit: int = 5) -> Observation:
        active_fence.check_owner(owner)
        raw_rows = search_jobs(query, city, limit) or []
        normalized: list[dict[str, Any]] = []
        for idx, row in enumerate(raw_rows, 1):
            if not isinstance(row, dict):
                continue
            text = str(row.get("text") or row.get("content") or "").strip()
            if not text:
                continue
            normalized.append(
                {
                    "id": str(row.get("id") or row.get("chunk_id") or f"local-job-{idx}"),
                    "source": str(row.get("source") or row.get("file_path") or "local_export"),
                    "text": text[:1800],
                    "label": str(row.get("label") or "本地岗位记录（招聘状态及适用性待核实）"),
                }
            )
        city_matched = True
        if city and normalized:
            matched = [row for row in normalized if city in row["text"]]
            if matched:
                normalized = matched
            else:
                city_matched = False

        if not normalized:
            return Observation(
                ok=True,
                status="empty",
                summary=f"本地岗位库未检索到与「{query}」匹配的真实岗位记录，证据不足，未生成虚构 JD。",
                data={
                    "query": query,
                    "city": city,
                    "jobs": [],
                    "count": 0,
                    "insufficient_evidence": True,
                },
                warnings=["no_matching_local_jobs"],
            )

        ref = artifacts.save(
            "job_evidence",
            {"query": query, "city": city, "city_matched": city_matched, "jobs": normalized},
            summary=f"检索到 {len(normalized)} 条与「{query}」相关的真实本地岗位记录",
        )
        return Observation(
            ok=True,
            status="ok",
            summary=f"检索到 {len(normalized)} 条与「{query}」相关的真实本地岗位记录。",
            data={
                "query": query,
                "city": city,
                "city_matched": city_matched,
                "jobs": normalized,
                "count": len(normalized),
                "insufficient_evidence": False,
            },
            artifact_refs=[ref],
        )

    # 3. discover_directions (readonly)
    def _discover_directions(
        experience: str,
        weekly_hours: float | None = None,
        city: str = "",
        preferences: str = "",
        answered_questions: list[str] | None = None,
    ) -> Observation:
        active_fence.check_owner(owner)
        constraints = {
            "weekly_hours": weekly_hours,
            "city": city,
            "timeline": "",
            "preferences": preferences,
        }
        answered = {str(q).strip().casefold() for q in (answered_questions or []) if str(q).strip()}

        # Ground on provided job_searcher rather than fabricating JDs.
        lowered = experience.lower()
        scored: list[tuple[int, dict[str, Any]]] = []
        for rule in discovery.RULE_DIRECTIONS:
            hits = [kw for kw in rule["keywords"] if kw in lowered]
            if hits:
                scored.append((len(hits), rule))
        scored.sort(key=lambda item: item[0], reverse=True)

        task_hours = (
            round(min(discovery.DEFAULT_TASK_HOURS, float(weekly_hours)), 1)
            if weekly_hours is not None
            else discovery.DEFAULT_TASK_HOURS
        )
        city_hint = f"「{city}」" if city else ""
        directions: list[dict[str, Any]] = []
        raw_questions: list[str] = []
        limitations: list[str] = []
        any_job_found = False

        for idx, (_, rule) in enumerate(scored[:3], 1):
            quote = discovery._extract_verbatim_quote(experience, rule["keywords"])
            if not quote or quote not in experience:
                continue
            raw_jobs = search_jobs(rule["title"], city, 3) or []
            job_records, city_matched = discovery._normalize_job_records(raw_jobs, rule["title"], city=city)
            if job_records:
                any_job_found = True
            task_text = rule["task_template"].format(city_hint=city_hint)
            if weekly_hours is not None and float(weekly_hours) <= 1.5:
                task_text = f"（压缩至 {task_hours:g} 小时内）" + task_text
            directions.append(
                discovery._build_candidate_dict(
                    index=idx,
                    title=rule["title"],
                    quote=quote,
                    reason=rule["reason"],
                    question=rule["question"],
                    uncertainties=list(rule["uncertainties"]),
                    task=task_text,
                    hours=task_hours,
                    deliverable=rule["deliverable"],
                    acceptance=rule["acceptance"],
                    job_records=job_records,
                    city=city,
                    city_matched=city_matched,
                )
            )
            raw_questions.append(rule["question"])

        if not directions:
            limitations.append("当前经历描述中的具体技能与行为信号较少，暂无法可靠生成候选方向，请补充具体实践细节。")
            raw_questions.extend(
                [
                    "你在过往课程、项目或活动中具体承担了哪部分动手工作（如写代码、整理数据、组织协调、文案设计）？",
                    "目前更倾向偏技术实现、数据分析，还是偏沟通协作类的岗位？",
                    "是否有明确的意向城市或每周可投入探索的时间？",
                ]
            )
            followups = discovery._dedupe_questions(raw_questions, answered, limit=3)
            return Observation(
                ok=True,
                status="empty",
                summary="经历证据不足，暂未生成确定候选方向，需按追问补充具体经历。",
                data={
                    "status": "insufficient_evidence",
                    "directions": [],
                    "followup_questions": followups,
                    "limitations": limitations,
                },
            )

        if not any_job_found:
            limitations.append("本地岗位库暂未检索到匹配岗位记录，当前候选方向仅作为个人经历假设（hypothesis），需补充真实岗位 JD。")
            overall_status = "hypothesis"
        else:
            overall_status = "exploratory" if any(d["status"] == "exploratory" for d in directions) else "hypothesis"

        followups = discovery._dedupe_questions(
            raw_questions or ["在这几个候选方向中，哪一项的日常工作内容最接近你愿意持续投入的方向？"],
            answered,
            limit=3,
        )
        payload = {
            "status": overall_status,
            "directions": directions,
            "followup_questions": followups,
            "limitations": limitations,
            "is_final_decision": False,
        }
        ref = artifacts.save(
            "discovery_candidates",
            payload,
            summary=f"生成 {len(directions)} 个候选探索方向（状态：{overall_status}）",
        )
        compact_directions = [
            {
                "candidate_id": d["candidate_id"],
                "title": d["title"],
                "status": d["status"],
                "quote": d["quote"][:120],
                "question": d["question"],
                "hours": d["hours"],
                "job_evidence_ids": d["job_evidence_ids"],
            }
            for d in directions
        ]
        return Observation(
            ok=True,
            status="ok",
            summary=f"基于个人经历与真实岗位记录生成 {len(directions)} 个候选方向（状态：{overall_status}，候选非最终决定）。",
            data={
                "status": overall_status,
                "directions": compact_directions,
                "followup_questions": followups,
                "limitations": limitations,
                "is_final_decision": False,
            },
            artifact_refs=[ref],
        )

    # 4. check_requirement (readonly + optional finding upsert)
    def _check_requirement(
        target: str,
        requirement: str,
        job_evidence_ids: list[str] | None = None,
        job_evidence_text: str = "",
        personal_evidence_ids: list[str] | None = None,
        personal_evidence_text: str = "",
        candidate_confirmed_gap: bool = False,
        claimed_quote: str = "",
        source_text: str = "",
        persist_finding: bool = True,
    ) -> Observation:
        active_fence.check_owner(owner)
        warnings: list[str] = []

        # Anti-hallucination: reject forged quotes that do not exist verbatim in source_text.
        forged_quote_rejected = False
        if claimed_quote and source_text and claimed_quote.strip() not in source_text:
            forged_quote_rejected = True
            warnings.append("forged_quote_rejected")

        # Load owner's stored evidence refs and strictly exclude withdrawn/expired/failed records.
        all_refs = career.list_career_evidence(owner, include_withdrawn=True, limit=200)
        ref_by_id = {r["id"]: r for r in all_refs}

        requested_p_ids = [str(x).strip() for x in (personal_evidence_ids or []) if str(x).strip()]
        invalid_p_ids: list[str] = []
        valid_verified_refs: list[dict[str, Any]] = []
        valid_self_reported_refs: list[dict[str, Any]] = []

        candidate_pool = (
            [ref_by_id[eid] for eid in requested_p_ids if eid in ref_by_id]
            if requested_p_ids
            else all_refs
        )
        for eid in requested_p_ids:
            ref_obj = ref_by_id.get(eid)
            if ref_obj is None or ref_obj.get("verification_status") in {"withdrawn", "expired", "verification_failed"}:
                invalid_p_ids.append(eid)

        for ref_obj in candidate_pool:
            vstatus = ref_obj.get("verification_status")
            if vstatus in {"withdrawn", "expired", "verification_failed"}:
                continue
            ref_req = str(ref_obj.get("requirement") or "")
            ref_quote = str(ref_obj.get("quote") or "")
            matched = (
                ref_obj["id"] in requested_p_ids
                or _text_matches_requirement(requirement, ref_req)
                or _text_matches_requirement(requirement, ref_quote)
            )
            if not matched:
                continue
            if vstatus == "artifact_verified":
                valid_verified_refs.append(ref_obj)
            else:
                valid_self_reported_refs.append(ref_obj)

        jd_quote = _plain_quote(job_evidence_text)
        requested_j_ids = set(job_evidence_ids or [])
        user_jd = bool(jd_quote and any(jd_quote in _plain_quote(source) for source in user_texts))
        persisted_jobs = [
            row for ref in artifacts.list_refs("job_evidence") if (record := artifacts.read(ref.artifact_id))
            for row in record.get("jobs", [])
        ]
        if not user_jd and requested_j_ids.difference(
            str(row.get("id") or row.get("chunk_id") or "") for row in persisted_jobs
        ):
            persisted_jobs.extend(search_jobs(target, "", 8) or [])
        job_sources = {}
        for row in persisted_jobs:
            key = str(row.get("id") or row.get("chunk_id") or "")
            text = str(row.get("text") or row.get("content") or "")
            if key in requested_j_ids and (not jd_quote or jd_quote in _plain_quote(text)):
                job_sources[key] = str(row.get("source") or row.get("file_path") or "local_export")
        if not job_sources and user_jd:
            job_sources["user-jd-" + hashlib.sha256(jd_quote.encode()).hexdigest()[:12]] = "user_provided"
        has_job_evidence = bool(job_sources)
        if not has_job_evidence and (requested_j_ids or jd_quote):
            warnings.append("unverified_job_reference")
        raw_personal_text = personal_evidence_text.strip()
        stored_texts = [str(ref.get("quote") or "") for ref in candidate_pool]
        resume = (get_resume(owner) or {}) if raw_personal_text else {}
        clean_personal_text = raw_personal_text if (
            not forged_quote_rejected and raw_personal_text and any(
                _plain_quote(raw_personal_text) in _plain_quote(source)
                for source in (*stored_texts, *user_texts, str(resume.get("text") or ""))
            )
        ) else ""
        gap_texts = [str(ref.get("quote") or "") for ref in valid_self_reported_refs]
        confirmed_gap = candidate_confirmed_gap and any(
            re.search(r"没做过|未做过|没有做过|没有实际|未实际|不会|不具备|never (?:used|worked|done)", sentence, re.I)
            and _text_matches_requirement(requirement, sentence)
            for source in (*user_texts, *gap_texts) for sentence in re.split(r"[。！？；\n]", source)
        )
        if candidate_confirmed_gap and not confirmed_gap:
            warnings.append("gap_confirmation_missing")
        personal_text_matched = bool(clean_personal_text and _text_matches_requirement(requirement, clean_personal_text))
        needs_review = bool(invalid_p_ids or forged_quote_rejected or warnings)

        if forged_quote_rejected:
            cap_status = "evidence_missing"
            rationale = "引用原文未在来源材料中逐字出现，已拒绝作为已核实事实，需补充可核对的真实依据。"
            recommended_next = "request_user_input"
        elif not has_job_evidence:
            cap_status = "unknown"
            rationale = f"缺少「{target}」关于「{requirement}」的真实岗位要求证据，暂无法判断匹配度。"
            recommended_next = "search_job_evidence"
        elif confirmed_gap and not valid_verified_refs:
            cap_status = "confirmed_gap"
            rationale = f"候选人已明确确认在「{requirement}」方面存在真实能力差距，建议生成带交付物和验收标准的成长任务。"
            recommended_next = "propose_growth_task"
        elif valid_verified_refs:
            cap_status = "supported"
            rationale = f"已有 {len(valid_verified_refs)} 条经核验的真实成果/经历证据支持「{requirement}」。"
            recommended_next = "propose_resume_revision"
        elif valid_self_reported_refs or personal_text_matched:
            cap_status = "partial"
            rationale = f"存在与「{requirement}」相关的自述或初步材料，但尚缺少已核验交付物，标记为部分支持（partial）。"
            recommended_next = "verify_task_artifact"
        else:
            cap_status = "evidence_missing"
            rationale = (
                f"当前简历与已有证据中未体现「{requirement}」，但这属于证据缺失（evidence_missing），"
                "不能直接判定为能力差距（confirmed_gap），请先向用户追问是否实际做过并补充证明材料。"
            )
            recommended_next = "request_user_input"

        used_p_ids = [r["id"] for r in (*valid_verified_refs, *valid_self_reported_refs)]
        used_j_ids = list(job_sources)

        finding_record = None
        if persist_finding:
            finding_record = career.upsert_career_finding(
                owner,
                target=target,
                requirement=requirement,
                capability_status=cap_status,
                personal_evidence_ids=used_p_ids,
                job_evidence_ids=used_j_ids,
                rationale=rationale,
                needs_review=needs_review,
                review_reason="引用校验未通过或关联证据已撤回/过期" if needs_review else "",
            )

        payload = {
            "target": target,
            "requirement": requirement,
            "capability_status": cap_status,
            "personal_evidence_ids": used_p_ids,
            "job_evidence_ids": used_j_ids,
            "job_sources": job_sources,
            "invalid_or_withdrawn_evidence_ids": invalid_p_ids,
            "forged_quote_rejected": forged_quote_rejected,
            "needs_review": needs_review,
            "rationale": rationale,
            "recommended_next_step": recommended_next,
            "finding_id": finding_record["id"] if finding_record else "",
        }
        ref = artifacts.save(
            "requirement_check",
            payload,
            summary=f"要求核对「{requirement}」-> {cap_status}",
        )
        return Observation(
            ok=True,
            status="ok",
            summary=f"「{requirement}」核对状态为 {cap_status}：{rationale}",
            data=payload,
            artifact_refs=[ref],
            warnings=warnings,
        )

    # 5. read_existing_artifact (readonly)
    def _read_existing_artifact(
        artifact_id: str = "",
        source_kind: Literal["artifact", "resume", "tracker"] = "artifact",
        path: str | None = None,
    ) -> Observation:
        active_fence.check_owner(owner)
        if path is not None:
            active_fence.check_path(path)

        if source_kind == "resume":
            text = discovery._load_resume_text(owner, get_resume)
            if not text:
                return Observation(
                    ok=True,
                    status="empty",
                    summary="当前用户尚未上传或保存简历内容。",
                    data={"source_kind": "resume", "content": ""},
                )
            return Observation(
                ok=True,
                status="ok",
                summary=f"已读取当前用户的简历材料（{len(text)} 字符）。",
                data={"source_kind": "resume", "content": text},
            )

        if source_kind == "tracker":
            state = _load_user_state(owner)
            tracker = (state.get("career_report") or {}).get("tracker") or {}
            return Observation(
                ok=True,
                status="ok",
                summary=f"已读取成长看板记录（任务 {len(tracker.get('plan_items') or [])} 项）。",
                data={"source_kind": "tracker", "tracker": tracker},
            )

        if not artifact_id.strip():
            return Observation(
                ok=False,
                status="fatal_error",
                summary="读取产物时必须提供 artifact_id。",
                error="missing_artifact_id",
            )
        try:
            content = artifacts.read(artifact_id.strip())
            ref = artifacts.get_ref(artifact_id.strip())
        except (KeyError, FileNotFoundError, ValueError) as exc:
            return Observation(
                ok=False,
                status="fatal_error",
                summary=f"无法读取产物 '{artifact_id}'：{exc}",
                error=f"artifact_read_error:{type(exc).__name__}",
            )
        return Observation(
            ok=True,
            status="ok",
            summary=f"已读取产物 {artifact_id}。",
            data={"source_kind": "artifact", "artifact_id": artifact_id, "content": content},
            artifact_refs=[ref] if ref else [],
        )

    # 6. propose_growth_task (local_write, idempotent)
    def _propose_growth_task(
        title: str,
        requirement: str,
        deliverable: str,
        acceptance_criteria: str,
        hours: float = 2.0,
        source_finding_id: str = "",
        source_type: str = "agent_finding",
        source_session: str = "",
        source_question: str = "",
        capability_status: str = "confirmed_gap",
        priority: Literal["critical", "high", "medium", "low"] = "high",
        task_id: str | None = None,
    ) -> Observation:
        active_fence.check_owner(owner)
        key_seed = f"{owner}|{source_finding_id}|{source_question}|{requirement.strip().casefold()}|{title.strip().casefold()}"
        stable_tid = (task_id or "").strip() or f"growth-{hashlib.sha256(key_seed.encode('utf-8')).hexdigest()[:12]}"

        created = False
        with APP_DATA_LOCK:
            state = _load_user_state(owner)
            report = state.setdefault("career_report", {})
            if not isinstance(report, dict):
                report = {}
                state["career_report"] = report
            tracker = report.setdefault("tracker", {})
            if not isinstance(tracker, dict):
                tracker = {}
                report["tracker"] = tracker
            items = tracker.setdefault("plan_items", [])
            existing = next((it for it in items if isinstance(it, dict) and it.get("id") == stable_tid), None)
            now_text = _career_tracker_now()
            if existing is None:
                task = {
                    "id": stable_tid,
                    "title": title,
                    "objective": title,
                    "requirement": requirement,
                    "deliverable": deliverable,
                    "acceptance_criteria": acceptance_criteria,
                    "hours": round(float(hours), 2),
                    "priority": priority,
                    "source_type": source_type,
                    "source_finding_id": source_finding_id,
                    "source_session": source_session,
                    "source_question": source_question,
                    "capability_status": capability_status,
                    "evidence_status": "missing",
                    "artifact_text": "",
                    "artifact_ref": "",
                    "deliverable_notes": "",
                    "verification_feedback": "",
                    "evidence_written_back": False,
                    "is_phase": True,
                    "is_action": True,
                    "phase_key": "short",
                    "status": "pending",
                    "editable": True,
                    "created_at": now_text,
                    "updated_at": now_text,
                }
                items.append(task)
                created = True
            else:
                existing.update(
                    title=title,
                    objective=title,
                    requirement=requirement,
                    deliverable=deliverable,
                    acceptance_criteria=acceptance_criteria,
                    hours=round(float(hours), 2),
                    priority=priority,
                    source_finding_id=source_finding_id or existing.get("source_finding_id", ""),
                    updated_at=now_text,
                )
                task = existing
            _refresh_tracker_progress(tracker)
            _save_user_state(owner, state)

        ref = artifacts.save(
            "growth_task",
            task,
            summary=f"{'新建' if created else '复用'}成长任务「{title}」（{hours:g}h）",
        )
        return Observation(
            ok=True,
            status="ok",
            summary=f"{'已创建' if created else '已幂等复用'}可编辑成长任务「{title}」（ID: {stable_tid}，预计 {hours:g}h）。",
            data={
                "task_id": stable_tid,
                "created": created,
                "title": task["title"],
                "requirement": task["requirement"],
                "hours": task["hours"],
                "deliverable": task["deliverable"],
                "acceptance_criteria": task["acceptance_criteria"],
                "status": task["status"],
                "evidence_status": task["evidence_status"],
            },
            artifact_refs=[ref],
        )

    # 7. verify_task_artifact (local_write)
    def _verify_task_artifact(
        task_id: str,
        artifact_text: str = "",
        artifact_ref: str = "",
        deliverable_notes: str = "",
        mark_task_done: bool = False,
        write_back: bool = True,
        target: str = "",
    ) -> Observation:
        active_fence.check_owner(owner)
        with APP_DATA_LOCK:
            state = _load_user_state(owner)
            tracker = (state.get("career_report") or {}).get("tracker")
            items = tracker.get("plan_items") if isinstance(tracker, dict) else None
            task = next((it for it in (items or []) if isinstance(it, dict) and it.get("id") == task_id), None)
            if task is None:
                return Observation(
                    ok=False,
                    status="fatal_error",
                    summary=f"未找到成长任务 '{task_id}'，无法核验交付物。",
                    error="task_not_found",
                )

            if artifact_text:
                task["artifact_text"] = artifact_text.strip()
                task["evidence"] = artifact_text.strip()
            if artifact_ref:
                task["artifact_ref"] = artifact_ref.strip()
            if deliverable_notes:
                task["deliverable_notes"] = deliverable_notes.strip()
            if mark_task_done:
                task["status"] = "done"

            now_text = _career_tracker_now()
            task["updated_at"] = now_text
            passed, reason = mock_interview._verify_deliverable(task)

            evidence_id = ""
            capability_upgraded = False
            if passed:
                task["evidence_status"] = "artifact_verified"
                task["verification_feedback"] = reason
                task["verified_at"] = now_text
                if write_back:
                    quote = (
                        task.get("artifact_text")
                        or task.get("deliverable_notes")
                        or task.get("artifact_ref")
                        or ""
                    )[:600]
                    ev = career.record_career_evidence(
                        owner,
                        source_type="growth_task",
                        source_id=task_id,
                        quote=quote,
                        verification_status="artifact_verified",
                        target=target or str(task.get("role") or ""),
                        requirement=str(task.get("requirement") or task.get("title") or ""),
                        metadata={"verification_source": "user_approved_artifact_review"},
                    )
                    evidence_id = ev["id"]
                    ev_ids = list(task.get("evidence_ids") or [])
                    if evidence_id not in ev_ids:
                        ev_ids.append(evidence_id)
                    task["evidence_ids"] = ev_ids
                    task["evidence_written_back"] = True
                    task["evidence_written_back_at"] = now_text
                    task["capability_status"] = "supported"
                    capability_upgraded = True
                    career.upsert_career_finding(
                        owner,
                        target=target or str(task.get("role") or "目标岗位"),
                        requirement=str(task.get("requirement") or task.get("title") or ""),
                        capability_status="supported",
                        personal_evidence_ids=[evidence_id],
                        rationale=f"成长任务 {task_id} 交付物已通过核验并写回职业证据。",
                    )
            else:
                # Task completion and artifact verification are strictly separate!
                task["evidence_status"] = "returned_for_revision"
                task["verification_feedback"] = reason
                task["evidence_written_back"] = False

            _refresh_tracker_progress(tracker)
            _save_user_state(owner, state)

        payload = {
            "task_id": task_id,
            "task_status": task.get("status", "pending"),
            "evidence_status": task.get("evidence_status", "returned_for_revision"),
            "passed": passed,
            "capability_status": task.get("capability_status", ""),
            "capability_upgraded": capability_upgraded,
            "evidence_id": evidence_id,
            "feedback": reason,
        }
        ref = artifacts.save(
            "artifact_verification",
            payload,
            summary=f"任务 {task_id} 核验结果：{payload['evidence_status']}",
        )
        return Observation(
            ok=True,
            status="ok",
            summary=(
                f"任务 {task_id} 交付物核验通过（artifact_verified），已写回职业证据。"
                if passed
                else f"任务 {task_id} 交付物核验未通过（returned_for_revision），未自动升级能力状态：{reason}"
            ),
            data=payload,
            artifact_refs=[ref],
        )

    # 8. repractice_question (local_write, idempotent)
    def _repractice_question(
        question_id: str,
        original_question: str,
        original_answer: str = "",
        task_id: str = "",
        target: str = "",
        requirement: str = "",
    ) -> Observation:
        active_fence.check_owner(owner)
        state = _load_user_state(owner)
        tracker = (state.get("career_report") or {}).get("tracker") or {}
        items = tracker.get("plan_items") or []
        linked_task = next((it for it in items if isinstance(it, dict) and it.get("id") == task_id), None) if task_id else None

        verified_refs = career.list_career_evidence(
            owner,
            requirement=requirement or (linked_task.get("requirement") if linked_task else None) or None,
            verification_status="artifact_verified",
            limit=20,
        )
        after_evidence = []
        if linked_task and linked_task.get("evidence_status") == "artifact_verified":
            after_evidence.append(
                {
                    "task_id": linked_task["id"],
                    "evidence_status": linked_task["evidence_status"],
                    "artifact_text": linked_task.get("artifact_text", ""),
                    "artifact_ref": linked_task.get("artifact_ref", ""),
                }
            )
        for ev in verified_refs:
            after_evidence.append(
                {
                    "evidence_id": ev["id"],
                    "source_type": ev["source_type"],
                    "quote": ev["quote"],
                    "verification_status": ev["verification_status"],
                }
            )

        repractice_id = f"repractice-{hashlib.sha256(f'{owner}|{question_id}|{task_id}'.encode('utf-8')).hexdigest()[:12]}"
        record = {
            "repractice_id": repractice_id,
            "original_question_id": question_id,
            "original_question": original_question,
            "target": target,
            "requirement": requirement or (linked_task.get("requirement") if linked_task else ""),
            "linked_task_id": task_id,
            "before_evidence": {
                "original_answer": original_answer,
                "had_verified_artifact": False,
            },
            "after_evidence": after_evidence,
            "evidence_changed": len(after_evidence) > 0,
            "user_answer": None,
            "fabricated_answer": False,
            "prompt_for_user": (
                f"请结合你已核验的新成果，重新回答原问题（{question_id}）：{original_question}。"
                "请用你实际完成的过程和结果作答，系统不会替你编造回答。"
            ),
            "created_at": _utc_now(),
        }

        with APP_DATA_LOCK:
            fresh_state = _load_user_state(owner)
            sessions = fresh_state.setdefault("career_agent_repractice", {})
            if not isinstance(sessions, dict):
                sessions = {}
                fresh_state["career_agent_repractice"] = sessions
            sessions[repractice_id] = record
            _save_user_state(owner, fresh_state)

        ref = artifacts.save(
            "repractice_session",
            record,
            summary=f"创建原问题 {question_id} 的复练会话（关联新证据 {len(after_evidence)} 条）",
        )
        return Observation(
            ok=True,
            status="ok",
            summary=f"已为原问题 {question_id} 创建复练记录（{repractice_id}），关联 {len(after_evidence)} 条新核验证据，等待用户本人作答。",
            data={
                "repractice_id": repractice_id,
                "original_question_id": question_id,
                "linked_task_id": task_id,
                "evidence_changed": record["evidence_changed"],
                "after_evidence": [
                    {
                        "id": e.get("evidence_id") or e.get("task_id") or "",
                        "status": e.get("verification_status") or e.get("evidence_status") or "",
                    }
                    for e in after_evidence[:3]
                ],
                "user_answer": None,
                "fabricated_answer": False,
            },
            artifact_refs=[ref],
        )

    # 9. propose_resume_revision (approval_required)
    def _propose_resume_revision(
        section: str,
        original_text: str = "",
        proposed_text: str = "",
        evidence_ids: list[str] | None = None,
        reason: str = "",
    ) -> Observation:
        active_fence.check_owner(owner)
        all_refs = career.list_career_evidence(owner, include_withdrawn=True, limit=200)
        ref_by_id = {r["id"]: r for r in all_refs}
        req_ids = [str(x).strip() for x in (evidence_ids or []) if str(x).strip()]
        verified_ids = [
            eid for eid in req_ids
            if eid in ref_by_id and ref_by_id[eid].get("verification_status") == "artifact_verified"
        ]
        invalid_ids = [
            eid for eid in req_ids
            if eid not in ref_by_id or ref_by_id[eid].get("verification_status") in {"withdrawn", "expired", "verification_failed"}
        ]
        if invalid_ids:
            return Observation(
                ok=False,
                status="fatal_error",
                summary=f"简历修改提案引用了无效或已撤回的证据：{', '.join(invalid_ids)}，已拒绝生成修改。",
                error="invalid_or_withdrawn_evidence",
                data={"invalid_evidence_ids": invalid_ids, "applied": False},
            )

        proposal_id = f"resdiff-{hashlib.sha256(f'{owner}|{section}|{proposed_text}'.encode('utf-8')).hexdigest()[:12]}"
        proposal = {
            "proposal_id": proposal_id,
            "section": section,
            "before": original_text,
            "after": proposed_text,
            "evidence_ids": req_ids,
            "verified_evidence_ids": verified_ids,
            "reason": reason,
            "applied": False,
            "requires_user_confirmation": True,
            "status": "proposed_diff",
            "created_at": _utc_now(),
        }
        ref = artifacts.save(
            "resume_revision_proposal",
            proposal,
            summary=f"简历「{section}」修改提案（未覆盖原简历）",
        )
        return Observation(
            ok=True,
            status="ok",
            summary=f"已生成简历「{section}」Diff 提案（{proposal_id}），未直接覆盖已保存简历。",
            data=proposal,
            artifact_refs=[ref],
        )

    # 10. prepare_application (approval_required, strictly local dry-run only)
    def _prepare_application(
        job_title: str,
        company: str,
        source: str = "manual",
        url_key: str = "",
        resume_version: str = "",
        cover_note: str = "",
    ) -> Observation:
        active_fence.check_owner(owner)
        pkg_id = f"apppkg-{hashlib.sha256(f'{owner}|{company}|{job_title}|{url_key}'.encode('utf-8')).hexdigest()[:12]}"
        package = {
            "package_id": pkg_id,
            "owner": owner,
            "job_title": job_title,
            "company": company,
            "source": source,
            "url_key": url_key,
            "resume_version": resume_version,
            "cover_note": cover_note,
            "mode": "dry_run_package_only",
            "application_status": "materials_prepared",
            "auto_send_allowed": False,
            "sent_confirmed": False,
            "sent_confirmed_at": None,
            "created_at": _utc_now(),
        }
        ref = artifacts.save(
            "application_package",
            package,
            summary=f"本地投递材料包：{company} - {job_title}（仅准备材料，不自动发送）",
        )
        return Observation(
            ok=True,
            status="ok",
            summary=f"已准备本地申请材料包（{company} - {job_title}，dry-run only，未发送，未计入确认发送）。",
            data=package,
            artifact_refs=[ref],
        )

    # 11. read_feedback (readonly)
    def _read_feedback(target: str = "") -> Observation:
        active_fence.check_owner(owner)
        raw_outcomes = recruitment_pipeline.planning_outcome_context(owner)
        outcomes: list[dict[str, Any]] = []
        unreplied_count = 0
        confirmed_feedback_count = 0
        for item in raw_outcomes:
            biz_status = str(item.get("business_status") or item.get("status") or "unknown")
            unreplied = biz_status == "sent_confirmed" or item.get("feedback_status") == "unknown"
            if unreplied:
                unreplied_count += 1
            else:
                confirmed_feedback_count += 1
            outcomes.append(
                {
                    **item,
                    "feedback_status": "unknown" if unreplied else biz_status,
                    "inferred_capability_gap": False,
                    "feedback_note": (
                        item.get("feedback_note")
                        or ("已投递未回复属于未知外部状态，不推断为能力不足。" if unreplied else "")
                    ),
                }
            )
        findings = career.list_career_findings(owner, target=target or None, limit=50)
        return Observation(
            ok=True,
            status="ok",
            summary=(
                f"已读取真实求职反馈：已记录投递结果 {len(outcomes)} 条（其中未回复/未知状态 {unreplied_count} 条，"
                f"明确外部反馈 {confirmed_feedback_count} 条），能力发现 {len(findings)} 条。"
            ),
            data={
                "application_outcomes": outcomes,
                "unreplied_count": unreplied_count,
                "confirmed_feedback_count": confirmed_feedback_count,
                "findings": findings,
                "inferred_capability_gap_from_no_reply": False,
            },
        )

    # 12. propose_plan_revision (approval_required)
    def _propose_plan_revision(
        weekly_hours: float | None = None,
        trigger_event: str = "constraint_change",
        goal_id: str = "",
        withdrawn_evidence_ids: list[str] | None = None,
        include_feedback: bool = True,
        reason: str = "",
    ) -> Observation:
        active_fence.check_owner(owner)
        state = _load_user_state(owner)
        tracker = (state.get("career_report") or {}).get("tracker") or {}
        plan_items = list(tracker.get("plan_items") or [])
        feedback_events = recruitment_pipeline.planning_outcome_context(owner) if include_feedback else None

        proposal = replan_active_plan(
            plan_items,
            weekly_hours=weekly_hours,
            withdrawn_evidence_ids=withdrawn_evidence_ids or None,
            feedback_events=feedback_events,
        )
        existing_revisions = career.list_decision_revisions(owner, goal_id=goal_id or None, limit=1)
        old_ver = int(existing_revisions[0]["new_version"]) if existing_revisions else 1
        proposal_reason = str(proposal.get("reason") or "")
        revision = career.record_decision_revision(
            owner,
            goal_id=goal_id,
            old_version=old_ver,
            new_version=old_ver + 1,
            trigger_event=trigger_event,
            reason=reason or proposal_reason,
            evidence_ids=list(withdrawn_evidence_ids or []),
            diff=proposal["diff"],
            confirmation_status="proposed",
        )
        payload = {
            "revision": revision,
            "proposal": proposal,
            "weekly_hours": weekly_hours,
            "total_active_hours": proposal["total_active_hours"],
            "confirmation_status": revision["confirmation_status"],
        }
        ref = artifacts.save(
            "plan_revision_proposal",
            payload,
            summary=f"计划调整提案（v{old_ver}->v{old_ver + 1}，待用户确认）：{proposal_reason[:120]}",
        )
        return Observation(
            ok=True,
            status="ok",
            summary=f"已生成计划调整提案（revision {revision['id']}，状态 proposed，待用户确认）：{proposal_reason}",
            data={
                "revision_id": revision["id"],
                "old_version": old_ver,
                "new_version": old_ver + 1,
                "weekly_hours": weekly_hours,
                "total_active_hours": proposal["total_active_hours"],
                "confirmation_status": revision["confirmation_status"],
                "kept_count": len(proposal["diff"]["kept"]),
                "trimmed_count": len(proposal["diff"]["trimmed"]),
                "deferred_count": len(proposal["diff"]["deferred"]),
                "deferred_titles": [d["title"] for d in proposal["diff"]["deferred"]],
            },
            artifact_refs=[ref],
        )

    # Helper tool: request_user_input (readonly -> returns needs_input)
    def _request_user_input(
        prompt: str,
        missing_fields: list[str] | None = None,
        context: dict[str, Any] | None = None,
    ) -> Observation:
        active_fence.check_owner(owner)
        return Observation(
            ok=True,
            status="needs_input",
            summary=prompt,
            data={
                "prompt": prompt,
                "question": prompt,
                "missing_fields": list(missing_fields or []),
                "context": dict(context or {}),
            },
        )

    specs = [
        ToolSpec(
            name="read_career_context",
            description="Read the user's current career goals, constraints, discovery state, verified/unverified evidence refs, career findings, and tracker plan items.",
            input_model=ReadCareerContextInput,
            handler=_read_career_context,
            risk_level="readonly",
            idempotent=False,
        ),
        ToolSpec(
            name="search_job_evidence",
            description="Search real local job market records by query and optional city. Returns empty when no real jobs match; never fabricates JDs.",
            input_model=SearchJobEvidenceInput,
            handler=_search_job_evidence,
            risk_level="readonly",
            idempotent=True,
        ),
        ToolSpec(
            name="discover_directions",
            description="Generate provisional career direction candidates grounded in verbatim personal experience and real local job evidence.",
            input_model=DiscoverDirectionsInput,
            handler=_discover_directions,
            risk_level="readonly",
            idempotent=False,
        ),
        ToolSpec(
            name="check_requirement",
            description="Evaluate a job requirement against personal and job evidence into one of 5 states: supported, partial, evidence_missing, confirmed_gap, or unknown.",
            input_model=CheckRequirementInput,
            handler=_check_requirement,
            risk_level="readonly",
            idempotent=False,
        ),
        ToolSpec(
            name="read_existing_artifact",
            description="Read an existing owner-scoped artifact from ArtifactStore, or the user's resume/tracker record.",
            input_model=ReadExistingArtifactInput,
            handler=_read_existing_artifact,
            risk_level="readonly",
            idempotent=True,
        ),
        ToolSpec(
            name="propose_growth_task",
            description="Propose or idempotently upsert an editable growth task with deliverable, acceptance criteria, and estimated hours.",
            input_model=ProposeGrowthTaskInput,
            handler=_propose_growth_task,
            risk_level="local_write",
            idempotent=True,
        ),
        ToolSpec(
            name="verify_task_artifact",
            description="Request user approval to confirm a submitted artifact against acceptance criteria. Keep task completion separate from artifact verification.",
            input_model=VerifyTaskArtifactInput,
            handler=_verify_task_artifact,
            risk_level="approval_required",
            idempotent=False,
        ),
        ToolSpec(
            name="repractice_question",
            description="Create a linked re-practice record for an original interview question with before/after evidence context without fabricating user answers.",
            input_model=RepracticeQuestionInput,
            handler=_repractice_question,
            risk_level="local_write",
            idempotent=True,
        ),
        ToolSpec(
            name="propose_resume_revision",
            description="Propose a resume Diff backed by verified evidence without mutating the saved resume until confirmed.",
            input_model=ProposeResumeRevisionInput,
            handler=_propose_resume_revision,
            risk_level="approval_required",
            idempotent=True,
        ),
        ToolSpec(
            name="prepare_application",
            description="Prepare a local dry-run application package ONLY. Strictly prohibits auto-sending and never increments sent_confirmed.",
            input_model=PrepareApplicationInput,
            handler=_prepare_application,
            risk_level="approval_required",
            idempotent=True,
        ),
        ToolSpec(
            name="read_feedback",
            description="Read real recorded application outcomes and interview findings; unreplied jobs remain unknown feedback, never capability gaps.",
            input_model=ReadFeedbackInput,
            handler=_read_feedback,
            risk_level="readonly",
            idempotent=False,
        ),
        ToolSpec(
            name="propose_plan_revision",
            description="Generate an explainable plan revision proposal via replan_active_plan and record a DecisionRevision awaiting user confirmation.",
            input_model=ProposePlanRevisionInput,
            handler=_propose_plan_revision,
            risk_level="approval_required",
            idempotent=False,
        ),
        ToolSpec(
            name="request_user_input",
            description="Pause the run and ask the user for missing evidence, clarification, or confirmation.",
            input_model=RequestUserInputArgs,
            handler=_request_user_input,
            risk_level="readonly",
            idempotent=False,
        ),
    ]

    for spec in specs:
        if registry.get(spec.name) is None:
            registry.register(spec)
    return registry


def career_agent_outcome_verifier(
    artifacts: ArtifactStore,
    events: list[RunEvent],
    final_answer: str,
) -> list[str]:
    """Verify final success relies on real tool observations/artifacts rather than model self-report."""
    errors: list[str] = []
    text = (final_answer or "").strip()
    if not text:
        errors.append("最终回复为空，需提供基于真实工具结果的结论")

    tool_finished_events = [ev for ev in events if ev.kind == "tool_finished"]
    approval_resolved_events = [ev for ev in events if ev.kind == "approval_resolved"]
    if not tool_finished_events and not approval_resolved_events:
        errors.append("未观察到任何真实工具执行结果，不能仅凭模型自述宣布完成")

    # Never allow model to claim it auto-sent an external application.
    auto_send_claims = ("已自动发送投递", "已代你发送", "自动投递成功", "sent_confirmed")
    if any(marker in text for marker in auto_send_claims):
        errors.append("禁止声称已自动发送外部投递，真实发送必须由用户在原平台确认")

    # If model claims resume revision or application package was created, require backing artifact.
    if "简历修改提案" in text and not artifacts.list_refs("resume_revision_proposal"):
        # Only flag if it wasn't explicitly rejected by user
        rejected = any(
            ev.detail.get("decision") == "rejected" and ev.detail.get("tool_name") == "propose_resume_revision"
            for ev in approval_resolved_events
        )
        if not rejected:
            errors.append("声明生成了简历修改提案，但缺少对应的 resume_revision_proposal 真实产物")

    if "申请材料包" in text and not artifacts.list_refs("application_package"):
        rejected = any(
            ev.detail.get("decision") == "rejected" and ev.detail.get("tool_name") == "prepare_application"
            for ev in approval_resolved_events
        )
        if not rejected:
            errors.append("声明准备了申请材料包，但缺少对应的 application_package 真实产物")

    return errors
