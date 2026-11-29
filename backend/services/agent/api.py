"""Flask blueprint for /api/agent orchestration endpoints."""
from __future__ import annotations

from typing import Any, Literal

from flask import Blueprint, jsonify, request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

try:
    from backend.advisor.harness import RunBudget
except ImportError:
    from advisor.harness import RunBudget

from .service import AgentAccessError, AgentStateError, CareerAgentService


class CreateRunPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    goal: str = Field(min_length=1, max_length=2000)
    max_turns: int | None = Field(default=None, ge=1, le=50)
    max_tool_calls: int | None = Field(default=None, ge=1, le=100)
    max_tokens: int | None = Field(default=None, ge=1)


class SubmitInputPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    user_input: str = Field(min_length=1, max_length=4000)
    extra_context: dict[str, Any] | None = None


class ApprovalDecisionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    decision: Literal["approved", "edited", "rejected"]
    edited_arguments: dict[str, Any] | None = None
    note: str = Field(default="", max_length=1000)


def create_blueprint(current_user, login_required, service: CareerAgentService | None = None) -> Blueprint:
    blueprint = Blueprint("career_agent", __name__)
    agent_service = service or CareerAgentService()
    blueprint.agent_service = agent_service

    def _owner() -> str:
        user = current_user()
        return str((user or {}).get("username") or "").strip()

    @blueprint.get("/api/agent/runs")
    @login_required
    def list_runs():
        return jsonify(runs=agent_service.list_runs(_owner()))

    @blueprint.post("/api/agent/runs")
    @login_required
    def create_run():
        raw = request.get_json(silent=True)
        if not isinstance(raw, dict):
            return jsonify(message="请提供有效的 JSON 请求体。"), 400
        try:
            body = CreateRunPayload.model_validate(raw)
        except ValidationError as exc:
            return jsonify(message="请求参数无效。", errors=exc.errors(include_input=False)), 400

        budget_kwargs: dict[str, Any] = {}
        if body.max_turns is not None:
            budget_kwargs["max_turns"] = body.max_turns
        if body.max_tool_calls is not None:
            budget_kwargs["max_tool_calls"] = body.max_tool_calls
        if body.max_tokens is not None:
            budget_kwargs["max_tokens"] = body.max_tokens
        budget = RunBudget(**budget_kwargs) if budget_kwargs else None

        result = agent_service.start_run(_owner(), body.goal, budget=budget)
        return jsonify(result), 201

    @blueprint.get("/api/agent/runs/<run_id>")
    @login_required
    def get_run(run_id: str):
        try:
            result = agent_service.get_run(_owner(), run_id)
        except AgentAccessError as exc:
            return jsonify(message=exc.message), exc.status_code
        return jsonify(result), 200

    @blueprint.get("/api/agent/runs/<run_id>/artifacts/<artifact_id>")
    @login_required
    def get_artifact(run_id: str, artifact_id: str):
        try:
            return jsonify(agent_service.get_artifact(_owner(), run_id, artifact_id))
        except AgentAccessError as exc:
            return jsonify(message=exc.message), exc.status_code

    @blueprint.post("/api/agent/runs/<run_id>/input")
    @login_required
    def submit_input(run_id: str):
        raw = request.get_json(silent=True)
        if not isinstance(raw, dict):
            return jsonify(message="请提供有效的 JSON 请求体。"), 400
        normalized = dict(raw)
        if "input" in normalized and "user_input" not in normalized:
            normalized["user_input"] = normalized.pop("input")
        try:
            body = SubmitInputPayload.model_validate(normalized)
        except ValidationError as exc:
            return jsonify(message="输入参数无效。", errors=exc.errors(include_input=False)), 400
        try:
            with agent_service.transition_lock(run_id):
                result = agent_service.submit_user_input(
                    _owner(), run_id, body.user_input, extra_context=body.extra_context,
                )
        except AgentAccessError as exc:
            return jsonify(message=exc.message), exc.status_code
        except AgentStateError as exc:
            return jsonify(message=exc.message), exc.status_code
        return jsonify(result), 200

    @blueprint.post("/api/agent/runs/<run_id>/approvals/<approval_id>")
    @login_required
    def resolve_approval(run_id: str, approval_id: str):
        raw = request.get_json(silent=True)
        if not isinstance(raw, dict):
            return jsonify(message="请提供有效的 JSON 请求体。"), 400
        try:
            body = ApprovalDecisionPayload.model_validate(raw)
        except ValidationError as exc:
            return jsonify(message="审批参数无效。", errors=exc.errors(include_input=False)), 400
        try:
            with agent_service.transition_lock(run_id):
                result = agent_service.resolve_approval(
                    _owner(), run_id, approval_id, decision=body.decision,
                    edited_arguments=body.edited_arguments, note=body.note,
                )
        except AgentAccessError as exc:
            return jsonify(message=exc.message), exc.status_code
        except AgentStateError as exc:
            return jsonify(message=exc.message), exc.status_code
        return jsonify(result), 200

    @blueprint.post("/api/agent/runs/<run_id>/cancel")
    @login_required
    def cancel_run(run_id: str):
        try:
            with agent_service.transition_lock(run_id):
                result = agent_service.cancel_run(_owner(), run_id)
        except AgentAccessError as exc:
            return jsonify(message=exc.message), exc.status_code
        return jsonify(result), 200

    return blueprint
