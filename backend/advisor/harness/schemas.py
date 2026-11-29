"""Typed protocols for the Career Advisor Agent Harness."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

ObservationStatus = Literal[
    "ok",
    "empty",
    "needs_input",
    "waiting_approval",
    "retryable_error",
    "fatal_error",
    "cancelled",
]

RiskLevel = Literal["readonly", "local_write", "approval_required", "forbidden"]

RunStatus = Literal[
    "queued",
    "running",
    "waiting_approval",
    "waiting_user_input",
    "blocked",
    "succeeded",
    "failed",
    "budget_exhausted",
    "verification_failed",
    "cancelled",
]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def short_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:10]}"


class ArtifactRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    artifact_id: str
    kind: str
    summary: str
    content_hash: str
    uri: str
    bytes_size: int = 0


class Observation(BaseModel):
    """Unified tool execution result consumed by the Harness and LLM."""

    model_config = ConfigDict(extra="forbid")
    ok: bool = True
    status: ObservationStatus = "ok"
    summary: str
    data: dict[str, Any] = Field(default_factory=dict)
    artifact_refs: list[ArtifactRef] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    approval_id: str | None = None

    def to_model_text(self) -> str:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "status": self.status,
            "summary": self.summary,
        }
        if self.data:
            payload["data"] = self.data
        if self.artifact_refs:
            payload["artifact_refs"] = [ref.model_dump(mode="json") for ref in self.artifact_refs]
        if self.warnings:
            payload["warnings"] = self.warnings
        if self.error:
            payload["error"] = self.error
        if self.approval_id:
            payload["approval_id"] = self.approval_id
        import json

        return json.dumps(payload, ensure_ascii=False)


class ToolCallRequest(BaseModel):
    """Normalized model tool call."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(default_factory=lambda: short_id("tc"))
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ModelTurn(BaseModel):
    """Normalized output from any LLM backend (real OpenAI/LangChain or mock)."""

    model_config = ConfigDict(extra="forbid")
    content: str = ""
    tool_calls: list[ToolCallRequest] = Field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_prompt_tokens: int = 0


class RunBudget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_turns: int = Field(default=16, ge=1, le=100)
    max_tool_calls: int = Field(default=32, ge=1, le=200)
    max_no_progress_turns: int = Field(default=3, ge=1, le=20)
    max_context_tokens: int = Field(default=12000, ge=200, le=200000)
    keep_recent_tool_turns: int = Field(default=3, ge=1, le=20)
    todo_nudge_interval: int = Field(default=3, ge=1, le=20)
    cache_friendly: bool = Field(
        default=True,
        description="Keep message prefix immutable across turns for provider Prompt Caching; offload large tool outputs at append time and only compact when near window limit.",
    )
    max_tool_result_chars: int = Field(default=1200, ge=200, le=20000)
    compact_trigger_ratio: float = Field(default=0.85, ge=0.5, le=1.0)
    max_tool_retries: int = Field(default=1, ge=0, le=5)
    max_tokens: int | None = Field(default=None, ge=1)
    max_wall_seconds: float | None = Field(default=None, gt=0)


class RunEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seq: int
    timestamp: str = Field(default_factory=utc_now)
    kind: str
    turn: int = 0
    detail: dict[str, Any] = Field(default_factory=dict)


class RunResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str
    status: RunStatus
    final_answer: str = ""
    stop_reason: str = ""
    turns_used: int = 0
    tool_calls_used: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_prompt_tokens: int = 0
    pending_approval_id: str | None = None
    pending_user_prompt: str | None = None
    artifacts: list[ArtifactRef] = Field(default_factory=list)
    events: list[RunEvent] = Field(default_factory=list)
    verification_errors: list[str] = Field(default_factory=list)
