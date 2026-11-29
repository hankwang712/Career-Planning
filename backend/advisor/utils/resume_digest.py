"""Verbatim resume evidence digest builder to avoid repeatedly sending full raw resumes to downstream LLMs."""
from __future__ import annotations

import re
from typing import Any

from .evidence import copy_source_quote

DEFAULT_DIGEST_THRESHOLD = 1800
DEFAULT_DIGEST_MAX_CHARS = 2000

_FACT_LINE_RE = re.compile(
    r"(?:教育|学历|学校|专业|本科|硕士|博士|研究生|毕业|入学|20\d{2}|技能|技术栈|实习|项目|工作经历|获奖|论文|英语|CET|雅思|托福|求职意向|城市)",
    re.IGNORECASE,
)


def _collect_analysis_quotes(resume_analysis: dict[str, Any] | None) -> list[str]:
    """Collect verbatim quotes already surfaced by ResumeAnalysisAgent."""
    if not isinstance(resume_analysis, dict) or resume_analysis.get("status") != "ok":
        return []
    data = resume_analysis.get("data")
    if not isinstance(data, dict):
        return []
    quotes: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for key in ("source_quote", "quote"):
                val = node.get(key)
                if isinstance(val, str) and val.strip():
                    quotes.append(val.strip())
            for val in node.values():
                if isinstance(val, (dict, list)):
                    _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(data)
    return list(dict.fromkeys(quotes))


def build_resume_evidence_digest(
    raw_resume: str,
    resume_analysis: dict[str, Any] | None = None,
    *,
    threshold_chars: int = DEFAULT_DIGEST_THRESHOLD,
    max_chars: int = DEFAULT_DIGEST_MAX_CHARS,
) -> dict[str, Any]:
    """Build a compact, 100%-verbatim excerpt of raw_resume for LLM prompts.

    Every included segment is a verbatim substring of `raw_resume`, so any quote
    cited by downstream LLMs remains valid against the full original `raw_resume`.
    When `raw_resume` is already short or `resume_analysis` is unavailable,
    returns the full text without trimming.
    """
    text = str(raw_resume or "")
    raw_len = len(text)
    if not text or raw_len <= threshold_chars:
        return {
            "mode": "full_short",
            "content": text,
            "raw_chars": raw_len,
            "sent_chars": raw_len,
            "saved_chars": 0,
        }

    if not isinstance(resume_analysis, dict) or resume_analysis.get("status") != "ok":
        return {
            "mode": "full_fallback",
            "content": text,
            "raw_chars": raw_len,
            "sent_chars": raw_len,
            "saved_chars": 0,
        }

    # Collect non-overlapping verbatim spans (start, end) in raw_resume
    spans: list[tuple[int, int]] = []

    def _add_verbatim(snippet: str) -> None:
        exact = copy_source_quote(snippet, text)
        if not exact:
            return
        idx = text.find(exact)
        if idx >= 0:
            spans.append((idx, idx + len(exact)))

    # 1. Always preserve key factual/header/education/timeline lines verbatim (cap giant single-line blocks)
    cursor = 0
    for line in text.splitlines(keepends=True):
        clean_line = line.rstrip("\r\n")
        stripped = clean_line.strip()
        if stripped and (cursor < 320 or _FACT_LINE_RE.search(stripped)):
            end_pos = cursor + min(len(clean_line), 280)
            spans.append((cursor, end_pos))
        cursor += len(line)

    # 2. Include every verbatim quote already grounded by ResumeAnalysisAgent
    for quote in _collect_analysis_quotes(resume_analysis):
        _add_verbatim(quote)

    if not spans:
        return {
            "mode": "full_fallback",
            "content": text,
            "raw_chars": raw_len,
            "sent_chars": raw_len,
            "saved_chars": 0,
        }

    # Merge overlapping or adjacent spans in original reading order
    spans.sort()
    merged: list[list[int]] = []
    for start, end in spans:
        if start >= end:
            continue
        if merged and start <= merged[-1][1] + 2:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])

    parts: list[str] = []
    used = 0
    sep = "\n...\n"
    for start, end in merged:
        chunk = text[start:end].strip()
        if not chunk:
            continue
        addition = len(chunk) + (len(sep) if parts else 0)
        if used + addition > max_chars:
            remaining = max_chars - used - (len(sep) if parts else 0)
            if remaining >= 80:
                parts.append(chunk[:remaining].rstrip())
                used += remaining + (len(sep) if len(parts) > 1 else 0)
            break
        parts.append(chunk)
        used += addition

    digest = sep.join(parts)
    if not digest or len(digest) >= raw_len:
        return {
            "mode": "full_fallback",
            "content": text,
            "raw_chars": raw_len,
            "sent_chars": raw_len,
            "saved_chars": 0,
        }

    return {
        "mode": "evidence_digest",
        "content": digest,
        "raw_chars": raw_len,
        "sent_chars": len(digest),
        "saved_chars": raw_len - len(digest),
    }
