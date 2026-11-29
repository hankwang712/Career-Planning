from datetime import datetime
from zoneinfo import ZoneInfo

from langchain_core.runnables import RunnableConfig
from pydantic import model_validator

from ..prompt.resume_analysis import RESUME_ANALYSIS_PROMPT
from ..resume_rubric import DEFAULT_EXPERIENCE_WEIGHTS, EXPERIENCE_WEIGHTS, RESUME_WEIGHTS
from ..schemas.resume import ResumeAnalysis, ResumeInput
from ..tools.document import read_document
from ..utils.dates import education_timeline_context, resume_date_context, verify_education_timeline_claims
from ..utils.resume_grounding import explicit_resume_role, normalized, verify_resume_grounding
from ..utils.decision_grounding import model_attribution_questions
from .base import BaseAgent


UNSPECIFIED = {"无", "暂无", "未定", "待定", "不限", "不确定", "都可以", "无明确意向", "未提供", "none", "null"}


class ResumeAnalysisAgent(BaseAgent):
    """文件输入先调用 read_document，再沿用 BaseAgent 执行分析。

    传 file_path 自动读取为 Markdown；也可直接传 raw_resume，二者择一。
    可选输入见 ResumeInput；additional_evidence 是补充的真实经历事实，需注明归属。
    只执行简历质量诊断；意向岗位及 JD 用于确定内容重点，不执行岗位匹配。
    读取警告自动送入分析，document 返回读取状态和页数信息。
    不进行外部岗位检索，也不根据关键词数量推算能力或录用概率。
    """

    name = "resume_analysis"
    system_prompt = RESUME_ANALYSIS_PROMPT

    def document_error(self, message: str, document: dict | None = None) -> dict:
        return {
            "agent": self.name, "status": "document_error",
            "data": {}, "error": message, "document": document or {},
        }

    async def arun(self, payload: dict, config: RunnableConfig | None = None) -> dict:
        request = ResumeInput.model_validate(payload)
        if not request.file_path:
            result = await super().arun(request.model_dump(), config=config)
            if request.document:
                result["document"] = request.document
            return result
        if not self.use_tools:
            return self.document_error("已禁用工具，无法读取简历文件")

        try:
            document = await read_document.ainvoke(
                {"file_path": request.file_path, "max_pages": request.max_pages},
                config=config,
            )
        except Exception as error:
            return self.document_error(f"文档工具调用失败：{type(error).__name__}")

        metadata = {
            key: document[key] for key in
            ("file_path", "status", "warnings", "processed_pages", "total_pages")
            if key in document
        }
        markdown = document.get("markdown", "").strip()
        if document.get("status") not in {"ok", "partial"} or not markdown:
            return self.document_error(document.get("error") or "文档未返回有效正文", metadata)

        warnings = list(document.get("warnings", []))
        if document["status"] == "partial":
            warnings.append("简历仅部分读取成功，分析仅覆盖已读取内容")
        metadata["warnings"] = list(dict.fromkeys(warnings))
        # 读取完成后，根据实际正文确定分析重点。
        inputs = request.model_dump()
        inputs.update(
            file_path="", raw_resume=markdown,
            _document=metadata,
        )
        result = await super().arun(inputs, config=config)
        result["document"] = metadata
        return result

    def prepare(self, payload: dict) -> dict:
        inputs = dict(payload)
        document = inputs.pop("_document", inputs.get("document", {}))
        prepared = ResumeInput.model_validate(inputs).model_dump()
        role = prepared["target_role"] or explicit_resume_role(prepared["raw_resume"])
        if role.lower() in UNSPECIFIED:
            role = ""
        prepared["target_role"] = role
        prepared["document"] = document
        prepared["analysis_boundaries"] = {
            "original_visual_layout_available": False,
            "text_extraction_limit": "仅有正文；双栏编号、断行和单字漏识别不能作为原稿排版或错别字扣分依据，只能建议核对原稿。",
            "rewrite_policy": "仅摘录重组本条证据已经明确的事实；未知个人分工、团队人数、实现细节只追问，rewrite=null。",
            "experience_policy": "只有奖项名称的列表不构成可评分经历；保留在教育成长维度。",
            "qualification_policy": "学段日期结束不等于已毕业或已取得学位；学校和专业不证明未写明的学历层次。",
        }
        prepared["additional_evidence"] = "\n".join(filter(None, [
            prepared["additional_evidence"],
            *(item["answer"] for item in prepared["clarifications"]),
        ]))
        prepared["rubrics"] = {
            "resume": RESUME_WEIGHTS,
            "experiences": EXPERIENCE_WEIGHTS,
            "default_experience": DEFAULT_EXPERIENCE_WEIGHTS,
        }
        analysis_date = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        prepared["analysis_date"] = analysis_date.isoformat()
        prepared["date_context"] = resume_date_context(prepared["raw_resume"], analysis_date)
        prepared["education_timeline"] = education_timeline_context(prepared["raw_resume"])
        return prepared

    def should_run(self, prepared: dict) -> bool:
        # 只有岗位或补充材料而没有简历正文时，不让模型虚构一份诊断。
        return bool(prepared["raw_resume"])

    async def _arun_prepared(self, prepared, config=None):
        return await self._arun_validated_json(prepared, config=config)

    def get_output_schema(self, prepared: dict):
        normalize_quote = normalized

        class EvidencedResumeAnalysis(ResumeAnalysis):
            @model_validator(mode="after")
            def verify_profile_quotes(self):
                for question in model_attribution_questions(prepared.get("raw_resume", "")):
                    if question not in self.missing_information:
                        self.missing_information.append(question)
                errors = verify_education_timeline_claims(self.model_dump(), prepared.get("raw_resume", ""))
                errors.extend(verify_resume_grounding(self.model_dump(), prepared))
                if errors:
                    raise ValueError("；".join(errors))
                raw_norm = normalize_quote(prepared.get("raw_resume", ""))
                add_norm = normalize_quote(prepared.get("additional_evidence", ""))
                for fact in self.career_profile:
                    quote = normalize_quote(fact.quote)
                    source = normalize_quote(prepared.get(fact.source, ""))
                    if quote and quote not in source and quote in raw_norm:
                        fact.source = "raw_resume"
                        source = raw_norm
                    if not quote or quote not in source:
                        raise ValueError(f"职业画像 {fact.field} 的 quote 不是 {fact.source} 的连续原文（错误引文：{fact.quote[:60]!r}，该来源{'为空' if not source else '未含此引文'}）；"
                                         "请删除该画像项或引用真实来源，不把 target_role/preferences 复制成 additional_evidence")
                for highlight in self.highlights:
                    for evidence in highlight.evidence:
                        q_norm = normalize_quote(evidence.quote)
                        if q_norm and evidence.source != "raw_resume" and q_norm in raw_norm:
                            evidence.source = "raw_resume"
                        elif q_norm and evidence.source != "additional_evidence" and add_norm and q_norm in add_norm:
                            evidence.source = "additional_evidence"
                        src_norm = normalize_quote(prepared.get(evidence.source, ""))
                        if evidence.source == "education_context" or evidence.status == "missing" or not q_norm or q_norm not in src_norm:
                            raise ValueError(
                                f"简历优势「{highlight.title}」的引文必须是用户材料中的真实连续原文"
                                f"（当前 source={evidence.source}, status={evidence.status}, 错误引文：{evidence.quote[:60]!r}）；"
                                "请直接逐字复制简历中的连续句子，不要拼接或改写"
                            )
                    if highlight.visibility == "understated" and not highlight.suggestion:
                        raise ValueError(f"表达不足的优势「{highlight.title}」必须说明如何突出已有事实")
                return self

        return EvidencedResumeAnalysis
