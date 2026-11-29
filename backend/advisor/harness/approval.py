"""Request-Response Approval Gate with unique approval IDs."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .schemas import short_id, utc_now

ApprovalStatus = Literal["pending", "approved", "edited", "rejected"]


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_id: str = Field(default_factory=lambda: short_id("apr"))
    tool_name: str
    action_summary: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    preview: dict[str, Any] = Field(default_factory=dict)
    status: ApprovalStatus = "pending"
    edited_arguments: dict[str, Any] | None = None
    reviewer_note: str = ""
    created_at: str = Field(default_factory=utc_now)
    resolved_at: str | None = None


class ApprovalGate:
    """Tracks high-risk actions requiring explicit user approval before continuing."""

    def __init__(self) -> None:
        self._requests: dict[str, ApprovalRequest] = {}

    def create(
        self,
        *,
        tool_name: str,
        action_summary: str,
        arguments: dict[str, Any],
        preview: dict[str, Any] | None = None,
    ) -> ApprovalRequest:
        req = ApprovalRequest(
            tool_name=tool_name,
            action_summary=action_summary,
            arguments=dict(arguments),
            preview=dict(preview or {}),
        )
        self._requests[req.approval_id] = req
        return req

    def get(self, approval_id: str) -> ApprovalRequest | None:
        return self._requests.get(approval_id)

    def pending(self) -> list[ApprovalRequest]:
        return [req for req in self._requests.values() if req.status == "pending"]

    def resolve(
        self,
        approval_id: str,
        *,
        decision: Literal["approved", "edited", "rejected"],
        edited_arguments: dict[str, Any] | None = None,
        note: str = "",
    ) -> ApprovalRequest:
        req = self._requests.get(approval_id)
        if req is None:
            raise KeyError(f"Unknown approval_id: {approval_id}")
        if req.status != "pending":
            raise ValueError(f"Approval '{approval_id}' already resolved as '{req.status}'.")
        req.status = decision
        req.edited_arguments = dict(edited_arguments) if edited_arguments is not None else None
        req.reviewer_note = note
        req.resolved_at = utc_now()
        return req

    def to_dict(self) -> dict[str, Any]:
        return {
            "requests": [req.model_dump(mode="json") for req in self._requests.values()],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any] | None) -> ApprovalGate:
        gate = cls()
        if not payload:
            return gate
        raw_reqs = payload.get("requests")
        if isinstance(raw_reqs, list):
            for item in raw_reqs:
                req = ApprovalRequest.model_validate(item)
                gate._requests[req.approval_id] = req
        elif isinstance(raw_reqs, dict):
            for item in raw_reqs.values():
                req = ApprovalRequest.model_validate(item)
                gate._requests[req.approval_id] = req
        return gate
