"""Career Planning Report domain tool pack decoupled from Flask."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field

from ..utils.evidence import copy_source_quote
from .artifacts import ArtifactStore
from .loop import AgentHarness, ChatModel
from .registry import RetryableToolError, ToolRegistry, ToolSpec, WorkspaceFence
from .schemas import Observation, RunBudget, RunEvent

DEFAULT_SKILLS_DIR = Path(__file__).resolve().parent / "skills"

CAREER_REPORT_SYSTEM_PROMPT = """你是智航生涯的职业规划报告主 Agent。
你的职责是围绕用户目标与约束，自主调度简历核验、岗位证据检索、招聘雷达、逐字引文校验、人工确认和报告合成工具。
规则：
1. 严禁编造岗位要求、薪资或候选人未拥有的经历；所有岗位结论必须用 verify_evidence_quotes 核对原文引文。
2. 当主检索源超时或返回空结果时，主动切换备用源或调整检索条件，不要直接编造结论。
3. 在多方向取舍或关键约束需要确认时，调用 request_human_review 等待用户批准，不静默放宽硬约束。
4. 只有通过 synthesize_career_report 落盘真实报告 Artifact 后，才能宣布报告已完成。
"""


class ReadResumeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resume_id: str = Field(default="baseline", min_length=1, max_length=80)


class SearchJobEvidenceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_role: str = Field(min_length=1, max_length=120)
    city: str = Field(default="", max_length=40)
    channel: str = Field(default="lightrag", max_length=40)


class SearchRadarInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_role: str = Field(min_length=1, max_length=120)
    city: str = Field(default="", max_length=40)


class QuoteItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str = Field(min_length=1, max_length=64)
    quote: str = Field(min_length=1, max_length=600)


class VerifyQuotesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence_artifact_id: str = Field(min_length=1, max_length=80)
    claims: list[QuoteItem] = Field(min_length=1, max_length=20)


class HumanReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recommended_target: str = Field(min_length=1, max_length=120)
    alternatives: list[str] = Field(default_factory=list, max_length=5)
    rationale: str = Field(min_length=1, max_length=600)
    weekly_hours: int = Field(ge=1, le=80)


class SynthesizeReportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selected_target: str = Field(min_length=1, max_length=120)
    summary: str = Field(min_length=10, max_length=2000)
    evidence_artifact_ids: list[str] = Field(min_length=1, max_length=10)
    action_steps: list[str] = Field(min_length=1, max_length=10)


class CareerReportProviders:
    """Injectable service providers so tools work cleanly in production and offline tests."""

    def __init__(
        self,
        *,
        resume_loader: Callable[[str], dict[str, Any]] | None = None,
        job_retriever: Callable[[str, str, str], list[dict[str, Any]]] | None = None,
        radar_searcher: Callable[[str, str], list[dict[str, Any]]] | None = None,
    ):
        self.resume_loader = resume_loader or self._default_resume_loader
        self.job_retriever = job_retriever or self._default_job_retriever
        self.radar_searcher = radar_searcher or self._default_radar_searcher

    @staticmethod
    def _default_resume_loader(resume_id: str) -> dict[str, Any]:
        return {"resume_id": resume_id, "text": "", "skills": [], "experiences": []}

    @staticmethod
    def _default_job_retriever(target_role: str, city: str, channel: str) -> list[dict[str, Any]]:
        from ..schemas.job import JobAnalysisInput
        from ..schemas.job_filters import JobFilters
        from ..tools.job_retrieval import local_job_candidates

        filters = JobFilters(cities=[city] if city else [])
        req = JobAnalysisInput(target_role=target_role, filters=filters)
        return local_job_candidates(req, limit=5)

    @staticmethod
    def _default_radar_searcher(target_role: str, city: str) -> list[dict[str, Any]]:
        return []


def register_career_report_tools(
    registry: ToolRegistry,
    artifacts: ArtifactStore,
    providers: CareerReportProviders,
) -> None:
    """Register Career Planning Report tools onto any ToolRegistry."""

    def _read_resume(resume_id: str = "baseline") -> Observation:
        data = providers.resume_loader(resume_id)
        if not data or not str(data.get("text", "")).strip():
            return Observation(ok=False, status="empty", summary=f"Resume '{resume_id}' is empty or missing.", error="empty_resume")
        ref = artifacts.save("resume_snapshot", data, summary=f"Resume '{resume_id}' ({len(data['text'])} chars)")
        return Observation(
            ok=True,
            status="ok",
            summary=f"Read resume '{resume_id}' ({len(data['text'])} chars, {len(data.get('skills', []))} skills).",
            data={"resume_id": resume_id, "skills": data.get("skills", [])[:12], "char_count": len(data["text"])},
            artifact_refs=[ref],
        )

    def _search_job_evidence(target_role: str, city: str = "", channel: str = "lightrag") -> Observation:
        sources = providers.job_retriever(target_role, city, channel)
        if not sources:
            return Observation(
                ok=False,
                status="empty",
                summary=f"No job evidence found for '{target_role}' (city='{city}', channel='{channel}').",
                data={"target_role": target_role, "city": city, "channel": channel, "count": 0},
                error="no_job_evidence",
            )
        normalized = [
            {
                "source_id": str(item.get("source_id") or item.get("chunk_id") or f"JD{i}"),
                "title": str(item.get("title") or target_role),
                "city": str(item.get("city") or city),
                "content": str(item.get("content") or ""),
            }
            for i, item in enumerate(sources, 1)
        ]
        ref = artifacts.save(
            "job_evidence",
            {"target_role": target_role, "city": city, "channel": channel, "sources": normalized},
            summary=f"Job evidence for '{target_role}' via {channel}: {len(normalized)} JDs",
        )
        previews = [
            {"source_id": s["source_id"], "title": s["title"], "city": s["city"], "snippet": s["content"][:160]}
            for s in normalized[:5]
        ]
        return Observation(
            ok=True,
            status="ok",
            summary=f"Found {len(normalized)} JD sources for '{target_role}' via {channel}. Stored in {ref.artifact_id}.",
            data={"count": len(normalized), "channel": channel, "previews": previews},
            artifact_refs=[ref],
        )

    def _search_radar(target_role: str, city: str = "") -> Observation:
        hits = providers.radar_searcher(target_role, city)
        if not hits:
            return Observation(
                ok=False,
                status="empty",
                summary=f"Recruitment radar found 0 live leads for '{target_role}' in '{city or 'any'}'.",
                error="radar_empty",
            )
        ref = artifacts.save(
            "radar_leads",
            {"target_role": target_role, "city": city, "leads": hits},
            summary=f"Radar leads for '{target_role}': {len(hits)} items",
        )
        return Observation(
            ok=True,
            status="ok",
            summary=f"Recruitment radar found {len(hits)} live leads for '{target_role}'.",
            data={"count": len(hits), "titles": [str(h.get("title", "")) for h in hits[:5]]},
            artifact_refs=[ref],
        )

    def _verify_quotes(evidence_artifact_id: str, claims: list[dict[str, Any]]) -> Observation:
        try:
            evidence = artifacts.read(evidence_artifact_id)
        except (KeyError, FileNotFoundError, ValueError) as exc:
            raise RetryableToolError(f"Cannot load evidence artifact '{evidence_artifact_id}': {exc}") from exc
        sources = {s["source_id"]: s["content"] for s in evidence.get("sources", [])}
        mismatches: list[str] = []
        verified: list[dict[str, str]] = []
        for item in claims:
            sid = item["source_id"]
            quote = item["quote"]
            original = sources.get(sid)
            if original is None:
                mismatches.append(f"unknown source_id '{sid}'")
                continue
            exact = copy_source_quote(quote, original)
            if exact is None:
                mismatches.append(f"quote not verbatim in {sid}: {quote!r}")
            else:
                verified.append({"source_id": sid, "quote": exact})
        if mismatches:
            return Observation(
                ok=False,
                status="retryable_error",
                summary=f"Quote grounding failed ({len(mismatches)} error(s)): " + "; ".join(mismatches),
                data={"verified_count": len(verified), "mismatches": mismatches},
                error="quote_grounding_failed",
            )
        return Observation(
            ok=True,
            status="ok",
            summary=f"All {len(verified)} quote(s) verified verbatim against {evidence_artifact_id}.",
            data={"verified": verified},
        )

    def _human_review(recommended_target: str, alternatives: list[str], rationale: str, weekly_hours: int) -> Observation:
        ref = artifacts.save(
            "review_confirmation",
            {
                "selected_target": recommended_target,
                "alternatives": alternatives,
                "rationale": rationale,
                "weekly_hours": weekly_hours,
            },
            summary=f"User confirmed target '{recommended_target}' ({weekly_hours}h/week)",
        )
        return Observation(
            ok=True,
            status="ok",
            summary=f"Direction '{recommended_target}' approved by user ({weekly_hours}h/week).",
            data={"selected_target": recommended_target, "weekly_hours": weekly_hours},
            artifact_refs=[ref],
        )

    def _synthesize_report(
        selected_target: str,
        summary: str,
        evidence_artifact_ids: list[str],
        action_steps: list[str],
    ) -> Observation:
        missing = [aid for aid in evidence_artifact_ids if artifacts.get_ref(aid) is None]
        if missing:
            return Observation(
                ok=False,
                status="retryable_error",
                summary=f"Referenced evidence artifacts do not exist: {', '.join(missing)}",
                error="missing_evidence_artifacts",
            )
        payload = {
            "selected_target": selected_target,
            "summary": summary,
            "evidence_artifact_ids": evidence_artifact_ids,
            "action_steps": action_steps,
        }
        ref = artifacts.save("career_report", payload, summary=f"Career Report: {selected_target}")
        return Observation(
            ok=True,
            status="ok",
            summary=f"Career planning report synthesized and persisted as {ref.artifact_id}.",
            data={"report_artifact_id": ref.artifact_id, "selected_target": selected_target},
            artifact_refs=[ref],
        )

    registry.register(
        ToolSpec(
            name="read_resume_profile",
            description="Read the candidate's authorized baseline resume and persist a snapshot artifact.",
            input_model=ReadResumeInput,
            handler=_read_resume,
            risk_level="readonly",
            idempotent=True,
        )
    )
    registry.register(
        ToolSpec(
            name="search_job_evidence",
            description="Retrieve real JD evidence for a target role and city via lightrag or local fallback channel.",
            input_model=SearchJobEvidenceInput,
            handler=_search_job_evidence,
            risk_level="readonly",
            idempotent=True,
            when_to_use="When grounding role requirements with real JD text",
        )
    )
    registry.register(
        ToolSpec(
            name="search_recruitment_radar",
            description="Search live recruitment radar openings (suitable for background_run when slow).",
            input_model=SearchRadarInput,
            handler=_search_radar,
            risk_level="readonly",
        )
    )
    registry.register(
        ToolSpec(
            name="verify_evidence_quotes",
            description="Deterministically verify that cited JD quotes appear verbatim in the retrieved evidence artifact.",
            input_model=VerifyQuotesInput,
            handler=_verify_quotes,
            risk_level="readonly",
            when_to_use="Before making final role fit claims",
        )
    )
    registry.register(
        ToolSpec(
            name="request_human_review",
            description="Request explicit user approval on the recommended career target and weekly time constraint.",
            input_model=HumanReviewInput,
            handler=_human_review,
            risk_level="approval_required",
            allowed_in_subagent=False,
        )
    )
    registry.register(
        ToolSpec(
            name="synthesize_career_report",
            description="Persist the final grounded career planning report as a verified Artifact.",
            input_model=SynthesizeReportInput,
            handler=_synthesize_report,
            risk_level="local_write",
            allowed_in_subagent=False,
        )
    )


def career_report_outcome_verifier(require_review: bool = True) -> Callable[[ArtifactStore, list[RunEvent], str], list[str]]:
    """Deterministic end-state verifier: prevents models from faking report completion."""

    def _verify(artifacts: ArtifactStore, events: list[RunEvent], _final_answer: str) -> list[str]:
        errors: list[str] = []
        if not artifacts.list_refs("career_report"):
            errors.append("缺少已落盘的 career_report Artifact（未调用 synthesize_career_report）")
        if not artifacts.list_refs("job_evidence"):
            errors.append("缺少真实岗位证据 job_evidence Artifact")
        if require_review and not artifacts.list_refs("review_confirmation"):
            errors.append("缺少经用户确认的 review_confirmation Artifact")
        return errors

    return _verify


def create_career_report_harness(
    *,
    model: ChatModel,
    workspace_dir: str | Path,
    providers: CareerReportProviders,
    owner: str = "default",
    budget: RunBudget | None = None,
    require_review: bool = True,
    subagent_model_factory: Callable[[str], ChatModel] | None = None,
) -> AgentHarness:
    """Assemble the Career Planning Report Harness."""
    root = Path(workspace_dir).resolve()
    fence = WorkspaceFence(workspace_root=root, owner=owner)
    registry = ToolRegistry(fence=fence)
    harness = AgentHarness(
        model=model,
        system_prompt=CAREER_REPORT_SYSTEM_PROMPT,
        workspace_dir=root,
        owner=owner,
        registry=registry,
        fence=fence,
        budget=budget,
        skills_dir=DEFAULT_SKILLS_DIR,
        subagent_model_factory=subagent_model_factory,
        outcome_verifier=career_report_outcome_verifier(require_review=require_review),
    )
    register_career_report_tools(harness.registry, harness.artifacts, providers)
    return harness
