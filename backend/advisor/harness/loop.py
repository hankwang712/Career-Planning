"""Core immutable Agent Harness loop with subagent isolation and governance."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from .approval import ApprovalGate
from .artifacts import ArtifactStore
from .background import BackgroundTaskRunner
from .context import ContextCompactor
from .registry import ToolRegistry, ToolSpec, WorkspaceFence
from .schemas import ModelTurn, Observation, RunBudget, RunEvent, RunResult, ToolCallRequest, short_id
from .skills import SkillLoader
from .tasks import TaskGraphStore
from .todo import TodoTracker


class ChatModel(Protocol):
    """Any synchronous model backend (real OpenAI adapter or deterministic test double)."""

    def generate(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ModelTurn:
        ...


class OpenAIChatModelAdapter:
    """Adapter bridging an OpenAI-compatible client into the Harness ChatModel protocol."""

    def __init__(self, client: Any, model: str, *, max_tokens: int = 4096):
        self.client = client
        self.model = model
        self.max_tokens = max_tokens

    def generate(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ModelTurn:
        sanitized = [
            {k: v for k, v in msg.items() if not k.startswith("_")}
            for msg in messages
        ]
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": sanitized,
            "max_tokens": self.max_tokens,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        response = self.client.chat.completions.create(**kwargs)
        choice = response.choices[0].message
        calls: list[ToolCallRequest] = []
        for tc in getattr(choice, "tool_calls", None) or []:
            raw_args = getattr(tc.function, "arguments", "{}") or "{}"
            try:
                parsed = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except json.JSONDecodeError:
                parsed = {"_raw_invalid_json": raw_args}
            calls.append(ToolCallRequest(id=tc.id, name=tc.function.name, arguments=parsed))
        usage = getattr(response, "usage", None)
        details = getattr(usage, "prompt_tokens_details", None)
        cached_tokens = int(
            getattr(details, "cached_tokens", 0)
            or getattr(usage, "prompt_cache_hit_tokens", 0)
            or 0
        )
        return ModelTurn(
            content=choice.content or "",
            tool_calls=calls,
            prompt_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
            completion_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
            cached_prompt_tokens=cached_tokens,
        )


class SpawnSubagentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: str = Field(min_length=1, max_length=80)
    objective: str = Field(min_length=1, max_length=2000)
    max_turns: int = Field(default=6, ge=1, le=12)


OutcomeVerifier = Callable[[ArtifactStore, list[RunEvent], str], list[str]]


class AgentHarness:
    """Minimal immutable loop wrapped by modular Harness mechanisms."""

    def __init__(
        self,
        *,
        model: ChatModel,
        system_prompt: str,
        workspace_dir: str | Path,
        owner: str = "default",
        registry: ToolRegistry | None = None,
        fence: WorkspaceFence | None = None,
        budget: RunBudget | None = None,
        skills_dir: str | Path | None = None,
        enable_todo: bool = True,
        enable_tasks: bool = True,
        enable_background: bool = True,
        enable_subagent: bool = True,
        enable_compaction: bool = True,
        subagent_model_factory: Callable[[str], ChatModel] | None = None,
        outcome_verifier: OutcomeVerifier | None = None,
        is_subagent: bool = False,
        run_id: str | None = None,
    ):
        self.run_id = run_id or short_id("sub" if is_subagent else "run")
        self.model = model
        self.owner = owner
        self.is_subagent = is_subagent
        self.budget = budget or RunBudget()
        self.outcome_verifier = outcome_verifier
        self.subagent_model_factory = subagent_model_factory

        self.root_dir = Path(workspace_dir).resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.fence = fence or WorkspaceFence(workspace_root=self.root_dir, owner=owner)
        self.registry = registry or ToolRegistry(fence=self.fence)
        self.artifacts = ArtifactStore(self.root_dir / "artifacts", owner=owner)
        self.approvals = ApprovalGate()

        self.todo = TodoTracker(nudge_interval=self.budget.todo_nudge_interval) if enable_todo else None
        self.skills = SkillLoader(skills_dir) if skills_dir else None
        self.tasks = TaskGraphStore(self.root_dir / "tasks") if enable_tasks else None
        self.background = BackgroundTaskRunner(self.registry) if (enable_background and not is_subagent) else None
        self.compactor = (
            ContextCompactor(
                self.artifacts,
                keep_recent_turns=self.budget.keep_recent_tool_turns,
                max_context_tokens=self.budget.max_context_tokens,
                cache_friendly=self.budget.cache_friendly,
                max_tool_result_chars=self.budget.max_tool_result_chars,
                compact_trigger_ratio=self.budget.compact_trigger_ratio,
            )
            if enable_compaction
            else None
        )

        # Conversation and runtime state
        self.messages: list[dict[str, Any]] = []
        self.events: list[RunEvent] = []
        self._event_seq = 0
        self.turns_used = 0
        self.tool_calls_used = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cached_prompt_tokens = 0
        self._last_progress_signature: str | None = None
        self._no_progress_streak = 0
        self._verification_retries = 0
        self._pending_tool_call: ToolCallRequest | None = None
        self._pending_approval_id: str | None = None
        self._remaining_calls_after_approval: list[ToolCallRequest] = []
        self._cancelled = False
        self.subagent_runs: list[dict[str, Any]] = []

        # Register built-in Harness tools without touching the core loop
        if self.todo and self.registry.get("todo_write") is None:
            self.todo.register_tools(self.registry)
        if self.skills and self.registry.get("load_skill") is None:
            self.skills.register_tools(self.registry)
        if self.tasks and self.registry.get("task_create") is None:
            self.tasks.register_tools(self.registry)
        if self.background and self.registry.get("background_run") is None:
            self.background.register_tools(self.registry)
        if self.compactor and self.registry.get("compact_context") is None:
            self.compactor.register_tools(self.registry, lambda: self.messages)
        if enable_subagent and not is_subagent and self.registry.get("spawn_subagent") is None:
            self._register_subagent_tool()

        # Tier-1 system prompt assembly (only skill menu upfront, never full SKILL.md bodies)
        full_system = system_prompt.strip()
        if self.skills:
            menu = self.skills.render_menu()
            if menu:
                full_system += "\n\n" + menu
        self.messages.append({"role": "system", "content": full_system})

    def _emit(self, kind: str, detail: dict[str, Any] | None = None) -> None:
        self._event_seq += 1
        self.events.append(RunEvent(seq=self._event_seq, kind=kind, turn=self.turns_used, detail=detail or {}))

    def _register_subagent_tool(self) -> None:
        def _spawn(role: str, objective: str, max_turns: int = 6) -> Observation:
            # Strip spawn_subagent and background_run so child cannot infinitely recurse
            child_registry = self.registry.clone_for_subagent(exclude={"spawn_subagent", "background_run"})
            child_model = self.subagent_model_factory(role) if self.subagent_model_factory else self.model
            child_dir = self.root_dir / "subagents" / short_id(role.replace(" ", "_"))
            child = AgentHarness(
                model=child_model,
                system_prompt=f"你是专注的协作子智能体（角色：{role}）。请在干净上下文中完成子任务并给出精简、有证据的结论摘要。",
                workspace_dir=child_dir,
                owner=self.owner,
                registry=child_registry,
                fence=self.fence,
                budget=RunBudget(
                    max_turns=max_turns,
                    max_tool_calls=max_turns * 3,
                    max_no_progress_turns=self.budget.max_no_progress_turns,
                    max_context_tokens=self.budget.max_context_tokens,
                    keep_recent_tool_turns=self.budget.keep_recent_tool_turns,
                ),
                skills_dir=self.skills.skills_dir if self.skills else None,
                enable_todo=False,
                enable_tasks=False,
                enable_background=False,
                enable_subagent=False,
                enable_compaction=True,
                is_subagent=True,
            )
            result = child.run(objective)
            self.subagent_runs.append(
                {
                    "child_run_id": result.run_id,
                    "role": role,
                    "status": result.status,
                    "turns_used": result.turns_used,
                    "tool_calls_used": result.tool_calls_used,
                    "child_message_count": len(child.messages),
                }
            )
            self._emit(
                "subagent_finished",
                {
                    "child_run_id": result.run_id,
                    "role": role,
                    "status": result.status,
                    "turns_used": result.turns_used,
                    "tool_calls_used": result.tool_calls_used,
                },
            )
            # Parent receives ONLY concise summary + artifact refs; child intermediate messages are discarded
            summary_ref = self.artifacts.save(
                "subagent_summary",
                {
                    "role": role,
                    "child_run_id": result.run_id,
                    "status": result.status,
                    "summary": result.final_answer,
                    "child_artifacts": [ref.model_dump(mode="json") for ref in result.artifacts],
                },
                summary=f"Subagent({role}) -> {result.status}: {result.final_answer[:120]}",
            )
            return Observation(
                ok=result.status == "succeeded",
                status="ok" if result.status == "succeeded" else "retryable_error",
                summary=f"Subagent '{role}' finished ({result.status}): {result.final_answer}",
                data={"child_run_id": result.run_id, "role": role, "status": result.status},
                artifact_refs=[summary_ref],
                error=None if result.status == "succeeded" else result.stop_reason,
            )

        self.registry.register(
            ToolSpec(
                name="spawn_subagent",
                description="Delegate a self-contained subtask to an isolated subagent with clean context; returns only a compact summary.",
                input_model=SpawnSubagentInput,
                handler=_spawn,
                risk_level="local_write",
                allowed_in_subagent=False,
                when_to_use="When reading heavy evidence or running multi-step sub-analysis that would bloat parent context",
            )
        )

    def cancel(self) -> None:
        self._cancelled = True

    def _inject_background_notifications(self) -> None:
        if not self.background:
            return
        notes = self.background.drain_notifications()
        if not notes:
            return
        for note in notes:
            self._emit(
                "background_completed",
                {"bg_id": note["bg_id"], "tool_name": note["tool_name"], "status": note["status"], "elapsed_ms": note["elapsed_ms"]},
            )
        self.messages.append(
            {
                "role": "user",
                "content": "<background-notifications>\n"
                + json.dumps(notes, ensure_ascii=False)
                + "\n</background-notifications>",
            }
        )

    def _append_tool_observation(self, call: ToolCallRequest, obs: Observation) -> None:
        if self.compactor is not None:
            msg = self.compactor.prepare_tool_message(
                call_id=call.id,
                tool_name=call.name,
                obs=obs,
                turn=self.turns_used,
            )
        else:
            msg = {
                "role": "tool",
                "tool_call_id": call.id,
                "name": call.name,
                "content": obs.to_model_text(),
                "_turn": self.turns_used,
                "_artifact_ids": [ref.artifact_id for ref in obs.artifact_refs],
            }
        self.messages.append(msg)

    def _result(
        self,
        status: Any,
        *,
        final_answer: str = "",
        stop_reason: str = "",
        verification_errors: list[str] | None = None,
    ) -> RunResult:
        return RunResult(
            run_id=self.run_id,
            status=status,
            final_answer=final_answer,
            stop_reason=stop_reason,
            turns_used=self.turns_used,
            tool_calls_used=self.tool_calls_used,
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
            cached_prompt_tokens=self.cached_prompt_tokens,
            pending_approval_id=self._pending_approval_id,
            artifacts=self.artifacts.list_refs(),
            events=list(self.events),
            verification_errors=list(verification_errors or []),
        )

    def run(self, user_goal: str) -> RunResult:
        """Start a run with a user goal."""
        self._emit("run_started", {"goal": user_goal[:200]})
        self.messages.append({"role": "user", "content": user_goal})
        return self._loop()

    def resume_approval(
        self,
        approval_id: str,
        *,
        decision: Literal["approved", "edited", "rejected"],
        edited_arguments: dict[str, Any] | None = None,
        note: str = "",
    ) -> RunResult:
        """Resolve a pending approval request and resume the exact paused run."""
        if self._pending_approval_id != approval_id or self._pending_tool_call is None:
            raise ValueError(f"Run '{self.run_id}' is not waiting on approval '{approval_id}'.")
        req = self.approvals.resolve(approval_id, decision=decision, edited_arguments=edited_arguments, note=note)
        call = self._pending_tool_call
        remaining = list(self._remaining_calls_after_approval)
        self._pending_approval_id = None
        self._pending_tool_call = None
        self._remaining_calls_after_approval = []
        self._emit("approval_resolved", {"approval_id": approval_id, "decision": decision, "tool_name": call.name})

        if decision == "rejected":
            obs = Observation(
                ok=False,
                status="cancelled",
                summary=f"User rejected action '{call.name}' (approval {approval_id}). Note: {note or 'none'}. Adjust plan without executing it.",
                error="approval_rejected",
                approval_id=approval_id,
            )
        else:
            effective_args = req.edited_arguments if (decision == "edited" and req.edited_arguments is not None) else req.arguments
            obs = self.registry.execute(call.name, effective_args)
            obs.approval_id = approval_id
            self.tool_calls_used += 1
            self._emit("tool_finished", {"tool_name": call.name, "status": obs.status, "ok": obs.ok, "approval_id": approval_id})

        self._append_tool_observation(call, obs)
        # Execute any remaining tool calls from the paused turn
        paused = self._execute_tool_batch(remaining)
        if paused is not None:
            return paused
        return self._loop()

    def _execute_tool_batch(self, calls: list[ToolCallRequest]) -> RunResult | None:
        todo_updated = False
        batch_signatures: list[str] = []

        for idx, call in enumerate(calls):
            if self._cancelled:
                self._emit("run_cancelled")
                return self._result("cancelled", stop_reason="cancelled_by_user")
            if self.tool_calls_used >= self.budget.max_tool_calls:
                self._emit("budget_exhausted", {"reason": "max_tool_calls"})
                return self._result("budget_exhausted", stop_reason="max_tool_calls_exceeded")

            spec = self.registry.get(call.name)
            # Intercept approval_required tools before execution
            if spec is not None and spec.risk_level == "approval_required":
                req = self.approvals.create(
                    tool_name=call.name,
                    action_summary=f"Execute '{call.name}'",
                    arguments=call.arguments,
                    preview=call.arguments,
                )
                self._pending_approval_id = req.approval_id
                self._pending_tool_call = call
                self._remaining_calls_after_approval = calls[idx + 1 :]
                self._emit("approval_requested", {"approval_id": req.approval_id, "tool_name": call.name})
                return self._result("waiting_approval", stop_reason=f"waiting_approval:{req.approval_id}")

            self._emit("tool_started", {"tool_name": call.name, "call_id": call.id})
            obs = self.registry.execute(call.name, call.arguments)
            self.tool_calls_used += 1
            if call.name == "todo_write" and obs.ok:
                todo_updated = True
            self._emit("tool_finished", {"tool_name": call.name, "call_id": call.id, "status": obs.status, "ok": obs.ok})
            self._append_tool_observation(call, obs)

            sig_source = json.dumps(
                {"name": call.name, "args": call.arguments, "status": obs.status, "error": obs.error, "summary": obs.summary},
                ensure_ascii=False,
                sort_keys=True,
            )
            batch_signatures.append(hashlib.sha256(sig_source.encode("utf-8")).hexdigest()[:16])

        # Check todo attention drift
        if self.todo is not None:
            nudge = self.todo.tick_turn(updated_this_turn=todo_updated)
            if nudge:
                self._emit("todo_drift_nudge", {"nudge_count": self.todo.nudge_count})
                self.messages.append({"role": "user", "content": nudge})

        # No-progress guard: detect repeated identical non-advancing tool signatures
        turn_sig = "|".join(batch_signatures)
        if turn_sig and turn_sig == self._last_progress_signature:
            self._no_progress_streak += 1
            if self._no_progress_streak >= self.budget.max_no_progress_turns:
                self._emit("no_progress_stopped", {"streak": self._no_progress_streak})
                return self._result("blocked", stop_reason="no_progress_repeated_tool_outcome")
        else:
            self._last_progress_signature = turn_sig
            self._no_progress_streak = 0
        return None

    def _loop(self) -> RunResult:
        """The invariant core loop — all capabilities plug into the Harness around this loop."""
        tools_schema = self.registry.llm_definitions()
        while True:
            if self._cancelled:
                self._emit("run_cancelled")
                return self._result("cancelled", stop_reason="cancelled_by_user")

            if self.turns_used >= self.budget.max_turns:
                self._emit("budget_exhausted", {"reason": "max_turns"})
                return self._result("budget_exhausted", stop_reason="max_turns_exceeded")

            # Inject any completed background task notifications before calling model
            self._inject_background_notifications()

            # Run 3-layer context compaction guard
            if self.compactor is not None:
                comp_info = self.compactor.enforce(self.messages, self.turns_used + 1)
                if comp_info["micro_compacted"] or comp_info["auto_compacted"]:
                    self._emit("context_compacted", comp_info)

            self.turns_used += 1
            turn = self.model.generate(self.messages, tools_schema)
            self.prompt_tokens += turn.prompt_tokens
            self.completion_tokens += turn.completion_tokens
            self.cached_prompt_tokens += turn.cached_prompt_tokens
            self._emit(
                "model_turn",
                {"tool_call_count": len(turn.tool_calls), "has_text": bool(turn.content.strip())},
            )

            assistant_msg: dict[str, Any] = {"role": "assistant", "content": turn.content}
            if turn.tool_calls:
                assistant_msg["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.name, "arguments": json.dumps(tc.arguments, ensure_ascii=False)},
                    }
                    for tc in turn.tool_calls
                ]
            self.messages.append(assistant_msg)

            # Model decided to stop calling tools -> run deterministic outcome verification!
            if not turn.tool_calls:
                if self.outcome_verifier is not None:
                    errors = self.outcome_verifier(self.artifacts, self.events, turn.content)
                    if errors:
                        self._emit("verification_failed", {"errors": errors, "retry": self._verification_retries})
                        if self._verification_retries < 1 and self.turns_used < self.budget.max_turns:
                            self._verification_retries += 1
                            self.messages.append(
                                {
                                    "role": "user",
                                    "content": (
                                        "<harness-verification-error>"
                                        "终态校验未通过，不能直接宣布完成："
                                        + "；".join(errors)
                                        + "。请调用对应工具补齐真实产物后再结束。"
                                        "</harness-verification-error>"
                                    ),
                                }
                            )
                            continue
                        return self._result(
                            "verification_failed",
                            final_answer=turn.content,
                            stop_reason="outcome_verification_failed",
                            verification_errors=errors,
                        )
                self._emit("run_succeeded")
                return self._result("succeeded", final_answer=turn.content, stop_reason="model_finished_verified")

            paused = self._execute_tool_batch(turn.tool_calls)
            if paused is not None:
                return paused

    async def arun(self, user_goal: str) -> RunResult:
        """Async entry point for runs whose tools include async coroutines."""
        self._emit("run_started", {"goal": user_goal[:200]})
        self.messages.append({"role": "user", "content": user_goal})
        return await self._aloop()

    async def aresume_approval(
        self,
        approval_id: str,
        *,
        decision: Literal["approved", "edited", "rejected"],
        edited_arguments: dict[str, Any] | None = None,
        note: str = "",
    ) -> RunResult:
        """Async counterpart to resume_approval()."""
        if self._pending_approval_id != approval_id or self._pending_tool_call is None:
            raise ValueError(f"Run '{self.run_id}' is not waiting on approval '{approval_id}'.")
        req = self.approvals.resolve(approval_id, decision=decision, edited_arguments=edited_arguments, note=note)
        call = self._pending_tool_call
        remaining = list(self._remaining_calls_after_approval)
        self._pending_approval_id = None
        self._pending_tool_call = None
        self._remaining_calls_after_approval = []
        self._emit("approval_resolved", {"approval_id": approval_id, "decision": decision, "tool_name": call.name})

        if decision == "rejected":
            obs = Observation(
                ok=False,
                status="cancelled",
                summary=f"User rejected action '{call.name}' (approval {approval_id}). Note: {note or 'none'}. Adjust plan without executing it.",
                error="approval_rejected",
                approval_id=approval_id,
            )
        else:
            effective_args = req.edited_arguments if (decision == "edited" and req.edited_arguments is not None) else req.arguments
            obs = await self.registry.aexecute(call.name, effective_args)
            obs.approval_id = approval_id
            self.tool_calls_used += 1
            self._emit("tool_finished", {"tool_name": call.name, "status": obs.status, "ok": obs.ok, "approval_id": approval_id})

        self._append_tool_observation(call, obs)
        paused = await self._aexecute_tool_batch(remaining)
        if paused is not None:
            return paused
        return await self._aloop()

    async def _aexecute_tool_batch(self, calls: list[ToolCallRequest]) -> RunResult | None:
        todo_updated = False
        batch_signatures: list[str] = []

        for idx, call in enumerate(calls):
            if self._cancelled:
                self._emit("run_cancelled")
                return self._result("cancelled", stop_reason="cancelled_by_user")
            if self.tool_calls_used >= self.budget.max_tool_calls:
                self._emit("budget_exhausted", {"reason": "max_tool_calls"})
                return self._result("budget_exhausted", stop_reason="max_tool_calls_exceeded")

            spec = self.registry.get(call.name)
            if spec is not None and spec.risk_level == "approval_required":
                req = self.approvals.create(
                    tool_name=call.name,
                    action_summary=f"Execute '{call.name}'",
                    arguments=call.arguments,
                    preview=call.arguments,
                )
                self._pending_approval_id = req.approval_id
                self._pending_tool_call = call
                self._remaining_calls_after_approval = calls[idx + 1 :]
                self._emit("approval_requested", {"approval_id": req.approval_id, "tool_name": call.name})
                return self._result("waiting_approval", stop_reason=f"waiting_approval:{req.approval_id}")

            self._emit("tool_started", {"tool_name": call.name, "call_id": call.id})
            obs = await self.registry.aexecute(call.name, call.arguments)
            self.tool_calls_used += 1
            if call.name == "todo_write" and obs.ok:
                todo_updated = True
            self._emit("tool_finished", {"tool_name": call.name, "call_id": call.id, "status": obs.status, "ok": obs.ok})
            self._append_tool_observation(call, obs)

            sig_source = json.dumps(
                {"name": call.name, "args": call.arguments, "status": obs.status, "error": obs.error, "summary": obs.summary},
                ensure_ascii=False,
                sort_keys=True,
            )
            batch_signatures.append(hashlib.sha256(sig_source.encode("utf-8")).hexdigest()[:16])

        if self.todo is not None:
            nudge = self.todo.tick_turn(updated_this_turn=todo_updated)
            if nudge:
                self._emit("todo_drift_nudge", {"nudge_count": self.todo.nudge_count})
                self.messages.append({"role": "user", "content": nudge})

        turn_sig = "|".join(batch_signatures)
        if turn_sig and turn_sig == self._last_progress_signature:
            self._no_progress_streak += 1
            if self._no_progress_streak >= self.budget.max_no_progress_turns:
                self._emit("no_progress_stopped", {"streak": self._no_progress_streak})
                return self._result("blocked", stop_reason="no_progress_repeated_tool_outcome")
        else:
            self._last_progress_signature = turn_sig
            self._no_progress_streak = 0
        return None

    async def _aloop(self) -> RunResult:
        """Async invariant core loop for coroutine-backed domain tools."""
        tools_schema = self.registry.llm_definitions()
        while True:
            if self._cancelled:
                self._emit("run_cancelled")
                return self._result("cancelled", stop_reason="cancelled_by_user")

            if self.turns_used >= self.budget.max_turns:
                self._emit("budget_exhausted", {"reason": "max_turns"})
                return self._result("budget_exhausted", stop_reason="max_turns_exceeded")

            self._inject_background_notifications()
            if self.compactor is not None:
                comp_info = self.compactor.enforce(self.messages, self.turns_used + 1)
                if comp_info["micro_compacted"] or comp_info["auto_compacted"]:
                    self._emit("context_compacted", comp_info)

            self.turns_used += 1
            turn = self.model.generate(self.messages, tools_schema)
            self.prompt_tokens += turn.prompt_tokens
            self.completion_tokens += turn.completion_tokens
            self.cached_prompt_tokens += turn.cached_prompt_tokens
            self._emit("model_turn", {"tool_call_count": len(turn.tool_calls), "has_text": bool(turn.content.strip())})

            assistant_msg: dict[str, Any] = {"role": "assistant", "content": turn.content}
            if turn.tool_calls:
                assistant_msg["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.name, "arguments": json.dumps(tc.arguments, ensure_ascii=False)},
                    }
                    for tc in turn.tool_calls
                ]
            self.messages.append(assistant_msg)

            if not turn.tool_calls:
                if self.outcome_verifier is not None:
                    errors = self.outcome_verifier(self.artifacts, self.events, turn.content)
                    if errors:
                        self._emit("verification_failed", {"errors": errors, "retry": self._verification_retries})
                        if self._verification_retries < 1 and self.turns_used < self.budget.max_turns:
                            self._verification_retries += 1
                            self.messages.append(
                                {
                                    "role": "user",
                                    "content": (
                                        "<harness-verification-error>"
                                        "终态校验未通过，不能直接宣布完成："
                                        + "；".join(errors)
                                        + "。请调用对应工具补齐真实产物后再结束。"
                                        "</harness-verification-error>"
                                    ),
                                }
                            )
                            continue
                        return self._result(
                            "verification_failed",
                            final_answer=turn.content,
                            stop_reason="outcome_verification_failed",
                            verification_errors=errors,
                        )
                self._emit("run_succeeded")
                return self._result("succeeded", final_answer=turn.content, stop_reason="model_finished_verified")

            paused = await self._aexecute_tool_batch(turn.tool_calls)
            if paused is not None:
                return paused

    def close(self) -> None:
        if self.background:
            self.background.shutdown()
