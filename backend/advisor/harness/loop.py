"""Core immutable Agent Harness loop with subagent isolation and governance."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from .approval import ApprovalGate
from .artifacts import ArtifactStore
from .background import BackgroundTaskRunner
from .checkpoint import CheckpointSnapshot, CheckpointStore
from .context import ContextCompactor
from .registry import FenceViolationError, ToolRegistry, ToolSpec, WorkspaceFence
from .schemas import ModelTurn, Observation, RunBudget, RunEvent, RunResult, ToolCallRequest, short_id
from .skills import SkillLoader
from .tasks import TaskGraphStore
from .todo import TodoTracker

_SENSITIVE_KEY_EXACT = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "api_key",
        "apikey",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "auth_header",
        "cookie",
        "private_key",
        "credential",
        "credentials",
    }
)
_SENSITIVE_KEY_SUFFIXES = (
    "_password",
    "_passwd",
    "_secret",
    "_api_key",
    "_apikey",
    "_access_token",
    "_refresh_token",
    "_auth_token",
    "_private_key",
)
_OPENAI_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{8,}")
_INLINE_SECRET_RE = re.compile(r"(?i)\b(api[_-]?key|password|passwd|secret|authorization)\s*([:=])\s*[^\s,;\"']+")
_NON_RETRYABLE_ERROR_MARKERS = ("permission", "forbidden", "unauthorized", "fence_violation", "validation_error")


def _mask_pii_safe(text: str) -> tuple[str, dict[str, str]]:
    try:
        from backend.services.privacy_shield import mask_pii

        return mask_pii(text)
    except Exception:
        return text, {}


def _unmask_pii_safe(text: str, token_map: dict[str, str]) -> str:
    if not token_map:
        return text
    try:
        from backend.services.privacy_shield import unmask_pii

        return unmask_pii(text, token_map)
    except Exception:
        return text


def _record_llm_audit_safe(
    model: str,
    *,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    latency_ms: float = 0.0,
    ok: bool = True,
    error_type: str = "",
    feature: str | None = None,
) -> None:
    try:
        from backend.services.llm_audit import record_usage

        record_usage(
            model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            latency_ms=latency_ms,
            ok=ok,
            error_type=error_type,
            feature=feature,
        )
    except Exception:
        pass


def _is_sensitive_key(key: str) -> bool:
    low = str(key or "").strip().lower()
    return low in _SENSITIVE_KEY_EXACT or low.endswith(_SENSITIVE_KEY_SUFFIXES)


def _redact_sensitive(obj: Any) -> Any:
    """Recursively redact PII and secret/API-key patterns before logging or checkpointing."""
    if isinstance(obj, str):
        text = _OPENAI_KEY_RE.sub("[REDACTED_KEY]", obj)
        text = _BEARER_RE.sub("Bearer [REDACTED]", text)
        text = _INLINE_SECRET_RE.sub(r"\1\2[REDACTED]", text)
        text, _ = _mask_pii_safe(text)
        return text
    if isinstance(obj, dict):
        return {
            k: ("[REDACTED]" if _is_sensitive_key(str(k)) else _redact_sensitive(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact_sensitive(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(_redact_sensitive(v) for v in obj)
    return obj


def _summarize_args(arguments: dict[str, Any], *, max_str: int = 120) -> dict[str, Any]:
    """Return a compact, redacted argument summary safe for RunEvent logging."""
    redacted = _redact_sensitive(arguments or {})
    if not isinstance(redacted, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in redacted.items():
        if isinstance(v, str) and len(v) > max_str:
            out[k] = v[:max_str] + "..."
        elif isinstance(v, (list, dict)):
            rendered = json.dumps(v, ensure_ascii=False, default=str)
            out[k] = rendered[:max_str] + "..." if len(rendered) > max_str else v
        else:
            out[k] = v
    return out


class ChatModel(Protocol):
    """Any synchronous model backend (real OpenAI adapter or deterministic test double)."""

    def generate(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ModelTurn:
        ...


class OpenAIChatModelAdapter:
    """Adapter bridging an OpenAI-compatible client into the Harness ChatModel protocol."""

    def __init__(
        self,
        client: Any,
        model: str,
        *,
        max_tokens: int = 4096,
        feature: str | None = None,
        enable_privacy_shield: bool = True,
    ):
        self.client = client
        self.model = model
        self.max_tokens = max_tokens
        self.feature = feature
        self.enable_privacy_shield = enable_privacy_shield

    def generate(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ModelTurn:
        token_map: dict[str, str] = {}
        val_to_token: dict[str, str] = {}

        def _mask_text_consistent(raw_text: str) -> str:
            masked_text, local_map = _mask_pii_safe(raw_text)
            if not local_map:
                return masked_text
            remap: dict[str, str] = {}
            for local_tok, orig_val in local_map.items():
                if orig_val in val_to_token:
                    global_tok = val_to_token[orig_val]
                elif local_tok not in token_map:
                    global_tok = local_tok
                    token_map[global_tok] = orig_val
                    val_to_token[orig_val] = global_tok
                else:
                    prefix = local_tok.strip("[]").rsplit("_", 1)[0]
                    idx = 1
                    while f"[{prefix}_{idx}]" in token_map:
                        idx += 1
                    global_tok = f"[{prefix}_{idx}]"
                    token_map[global_tok] = orig_val
                    val_to_token[orig_val] = global_tok
                remap[local_tok] = global_tok
            pattern = re.compile("|".join(re.escape(k) for k in remap))
            return pattern.sub(lambda m: remap[m.group(0)], masked_text)

        sanitized: list[dict[str, Any]] = []
        for msg in messages:
            clean = {k: v for k, v in msg.items() if not k.startswith("_")}
            if self.enable_privacy_shield and isinstance(clean.get("content"), str) and clean["content"]:
                clean["content"] = _mask_text_consistent(clean["content"])
            if self.enable_privacy_shield and isinstance(clean.get("tool_calls"), list):
                clean_tcs = deepcopy(clean["tool_calls"])
                for tc in clean_tcs:
                    fn = tc.get("function") if isinstance(tc, dict) else None
                    if isinstance(fn, dict) and isinstance(fn.get("arguments"), str) and fn["arguments"]:
                        fn["arguments"] = _mask_text_consistent(fn["arguments"])
                clean["tool_calls"] = clean_tcs
            sanitized.append(clean)
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": sanitized,
            "max_tokens": self.max_tokens,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        t0 = time.perf_counter()
        try:
            response = self.client.chat.completions.create(**kwargs)
        except Exception as exc:
            _record_llm_audit_safe(
                self.model,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                ok=False,
                error_type=type(exc).__name__,
                feature=self.feature,
            )
            raise
        latency_ms = (time.perf_counter() - t0) * 1000.0
        choice = response.choices[0].message
        calls: list[ToolCallRequest] = []
        for tc in getattr(choice, "tool_calls", None) or []:
            raw_args = getattr(tc.function, "arguments", "{}") or "{}"
            if self.enable_privacy_shield and token_map and isinstance(raw_args, str):
                raw_args = _unmask_pii_safe(raw_args, token_map)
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
        prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
        _record_llm_audit_safe(
            self.model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
            ok=True,
            feature=self.feature,
        )
        content = choice.content or ""
        if self.enable_privacy_shield and token_map and content:
            content = _unmask_pii_safe(content, token_map)
        return ModelTurn(
            content=content,
            tool_calls=calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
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
        checkpoint_store: CheckpointStore | None = None,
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
        self.checkpoint_store = checkpoint_store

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
        self._waiting_user_input: bool = False
        self._pending_user_prompt: str | None = None
        self._remaining_calls_after_input: list[ToolCallRequest] = []
        self._status: str = "queued"
        self._run_started_at: float | None = None
        self._accumulated_wall_seconds: float = 0.0
        self._cancelled = False
        self._event_lock = threading.Lock()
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

        if self.checkpoint_store is not None and run_id is not None:
            self.restore_checkpoint(run_id)

    def _emit(self, kind: str, detail: dict[str, Any] | None = None) -> None:
        safe_detail = _redact_sensitive(detail or {})
        with self._event_lock:
            self._event_seq += 1
            self.events.append(RunEvent(seq=self._event_seq, kind=kind, turn=self.turns_used, detail=safe_detail))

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

    def _start_wall_timer(self) -> None:
        if self._run_started_at is None:
            self._run_started_at = time.monotonic()

    def _pause_wall_timer(self) -> float:
        if self._run_started_at is not None:
            self._accumulated_wall_seconds += max(0.0, time.monotonic() - self._run_started_at)
            self._run_started_at = None
        return self._accumulated_wall_seconds

    def _elapsed_wall_seconds(self) -> float:
        if self._run_started_at is not None:
            return self._accumulated_wall_seconds + max(0.0, time.monotonic() - self._run_started_at)
        return self._accumulated_wall_seconds

    def _wall_budget_exceeded(self) -> bool:
        return self.budget.max_wall_seconds is not None and self._elapsed_wall_seconds() >= self.budget.max_wall_seconds

    def _token_budget_exceeded(self) -> bool:
        return self.budget.max_tokens is not None and (self.prompt_tokens + self.completion_tokens) >= self.budget.max_tokens

    def _build_partial_result_answer(self, *, reason: str, stop_reason: str) -> str:
        recent_steps: list[dict[str, Any]] = []
        last_assistant = ""
        for msg in self.messages:
            role = msg.get("role")
            if role == "assistant":
                content = str(msg.get("content", "")).strip()
                if content:
                    last_assistant = content[:400]
            elif role == "tool":
                tool_name = str(msg.get("name") or "tool")
                summary = str(msg.get("content", ""))[:200]
                try:
                    parsed = json.loads(str(msg.get("content", "")))
                    if isinstance(parsed, dict) and parsed.get("summary"):
                        summary = str(parsed["summary"])[:200]
                except json.JSONDecodeError:
                    pass
                recent_steps.append({"tool": tool_name, "summary": summary})
        payload = {
            "partial": True,
            "status": "budget_exhausted",
            "reason": reason,
            "stop_reason": stop_reason,
            "progress": {
                "turns_used": self.turns_used,
                "tool_calls_used": self.tool_calls_used,
                "total_tokens": self.prompt_tokens + self.completion_tokens,
                "wall_seconds": round(self._elapsed_wall_seconds(), 3),
            },
            "completed_artifacts": [
                {"artifact_id": ref.artifact_id, "kind": ref.kind, "summary": ref.summary}
                for ref in self.artifacts.list_refs()
            ],
            "recent_steps": recent_steps[-5:],
            "last_assistant_note": last_assistant,
        }
        return json.dumps(payload, ensure_ascii=False)

    def _budget_exhausted_result(self, *, reason: str, stop_reason: str) -> RunResult:
        self._emit(
            "budget_exhausted",
            {
                "reason": reason,
                "turns_used": self.turns_used,
                "tool_calls_used": self.tool_calls_used,
                "total_tokens": self.prompt_tokens + self.completion_tokens,
                "wall_seconds": round(self._elapsed_wall_seconds(), 3),
            },
        )
        partial_answer = self._build_partial_result_answer(reason=reason, stop_reason=stop_reason)
        return self._result("budget_exhausted", final_answer=partial_answer, stop_reason=stop_reason)

    def save_checkpoint(
        self,
        *,
        status: str | None = None,
        next_steps: tuple[str, ...] | list[str] | None = None,
    ) -> CheckpointSnapshot | None:
        if self.checkpoint_store is None:
            return None
        effective_status = status or self._status
        if next_steps is not None:
            effective_next = tuple(next_steps)
        elif effective_status == "waiting_approval":
            effective_next = ("resume_approval",)
        elif effective_status == "waiting_user_input":
            effective_next = ("resume_user_input",)
        elif effective_status == "running":
            effective_next = ("loop",)
        else:
            effective_next = ()

        values: dict[str, Any] = {
            "run_id": self.run_id,
            "owner": self.owner,
            "status": effective_status,
            "messages": deepcopy(self.messages),
            "event_seq": self._event_seq,
            "turns_used": self.turns_used,
            "tool_calls_used": self.tool_calls_used,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_prompt_tokens": self.cached_prompt_tokens,
            "last_progress_signature": self._last_progress_signature,
            "no_progress_streak": self._no_progress_streak,
            "verification_retries": self._verification_retries,
            "pending_tool_call": self._pending_tool_call.model_dump(mode="json") if self._pending_tool_call else None,
            "pending_approval_id": self._pending_approval_id,
            "remaining_calls_after_approval": [c.model_dump(mode="json") for c in self._remaining_calls_after_approval],
            "waiting_user_input": self._waiting_user_input,
            "pending_user_prompt": self._pending_user_prompt,
            "remaining_calls_after_input": [c.model_dump(mode="json") for c in self._remaining_calls_after_input],
            "accumulated_wall_seconds": self._elapsed_wall_seconds(),
            "cancelled": self._cancelled,
            "approvals": self.approvals.to_dict(),
            "idempotency_cache": self.registry.export_cache(),
            "pinned_state": self.compactor.get_pinned_state() if self.compactor is not None else None,
            "todo": (
                {
                    "items": [item.model_dump(mode="json") for item in self.todo.items],
                    "turns_since_update": self.todo.turns_since_update,
                    "nudge_count": self.todo.nudge_count,
                }
                if self.todo is not None
                else None
            ),
            "subagent_runs": deepcopy(self.subagent_runs),
        }
        review = None
        if self._pending_approval_id:
            req = self.approvals.get(self._pending_approval_id)
            if req is not None:
                review = req.model_dump(mode="json")
        events = [ev.model_dump(mode="json") for ev in self.events]
        return self.checkpoint_store.save(
            self.run_id,
            status=effective_status,
            next_steps=effective_next,
            values=values,
            review=review,
            errors=[],
            events=events,
        )

    def restore_checkpoint(self, thread_id: str | None = None) -> bool:
        if self.checkpoint_store is None:
            return False
        tid = thread_id or self.run_id
        snap = self.checkpoint_store.load(tid)
        if not snap.checkpoint_id or snap.status == "empty":
            return False
        values = snap.values or {}
        saved_owner = values.get("owner")
        if saved_owner and saved_owner != self.owner:
            raise FenceViolationError(
                f"Checkpoint owner mismatch: checkpoint belongs to '{saved_owner}', active owner is '{self.owner}'."
            )
        self.run_id = tid
        self._status = snap.status
        self.messages = deepcopy(values.get("messages") or self.messages)
        self.events = [RunEvent.model_validate(ev) for ev in (snap.events or [])]
        self._event_seq = int(values.get("event_seq", len(self.events)))
        self.turns_used = int(values.get("turns_used", 0))
        self.tool_calls_used = int(values.get("tool_calls_used", 0))
        self.prompt_tokens = int(values.get("prompt_tokens", 0))
        self.completion_tokens = int(values.get("completion_tokens", 0))
        self.cached_prompt_tokens = int(values.get("cached_prompt_tokens", 0))
        self._last_progress_signature = values.get("last_progress_signature")
        self._no_progress_streak = int(values.get("no_progress_streak", 0))
        self._verification_retries = int(values.get("verification_retries", 0))
        raw_pending_tc = values.get("pending_tool_call")
        self._pending_tool_call = ToolCallRequest.model_validate(raw_pending_tc) if raw_pending_tc else None
        self._pending_approval_id = values.get("pending_approval_id")
        self._remaining_calls_after_approval = [
            ToolCallRequest.model_validate(c) for c in (values.get("remaining_calls_after_approval") or [])
        ]
        self._waiting_user_input = bool(values.get("waiting_user_input", False))
        self._pending_user_prompt = values.get("pending_user_prompt")
        self._remaining_calls_after_input = [
            ToolCallRequest.model_validate(c) for c in (values.get("remaining_calls_after_input") or [])
        ]
        self._accumulated_wall_seconds = float(values.get("accumulated_wall_seconds", 0.0))
        self._run_started_at = None
        self._cancelled = bool(values.get("cancelled", False))
        self.subagent_runs = deepcopy(values.get("subagent_runs") or [])
        self.approvals = ApprovalGate.from_dict(values.get("approvals"))
        self.registry.import_cache(values.get("idempotency_cache"))
        if self.compactor is not None:
            self.compactor.set_pinned_state(values.get("pinned_state"))
        if self.todo is not None and isinstance(values.get("todo"), dict):
            from .todo import TodoItem

            todo_state = values["todo"]
            self.todo.items = [TodoItem.model_validate(item) for item in (todo_state.get("items") or [])]
            self.todo.turns_since_update = int(todo_state.get("turns_since_update", 0))
            self.todo.nudge_count = int(todo_state.get("nudge_count", 0))
        return True

    def _should_retry_observation(self, obs: Observation) -> bool:
        if obs.ok or obs.status != "retryable_error":
            return False
        err = (obs.error or "").lower()
        return not any(marker in err for marker in _NON_RETRYABLE_ERROR_MARKERS)

    def _is_parallelizable_readonly(self, call: ToolCallRequest) -> bool:
        spec = self.registry.get(call.name)
        return spec is not None and spec.risk_level == "readonly"

    def _execute_with_retry_sync(self, call: ToolCallRequest) -> Observation:
        attempts = 0
        max_retries = self.budget.max_tool_retries
        while True:
            obs = self.registry.execute(call.name, call.arguments)
            if attempts >= max_retries or not self._should_retry_observation(obs) or self._cancelled or self._wall_budget_exceeded():
                return obs
            attempts += 1
            self._emit(
                "tool_retry",
                {
                    "tool_name": call.name,
                    "call_id": call.id,
                    "attempt": attempts,
                    "max_retries": max_retries,
                    "error": obs.error or obs.summary[:120],
                },
            )

    async def _execute_with_retry_async(self, call: ToolCallRequest) -> Observation:
        attempts = 0
        max_retries = self.budget.max_tool_retries
        while True:
            obs = await self.registry.aexecute(call.name, call.arguments)
            if attempts >= max_retries or not self._should_retry_observation(obs) or self._cancelled or self._wall_budget_exceeded():
                return obs
            attempts += 1
            self._emit(
                "tool_retry",
                {
                    "tool_name": call.name,
                    "call_id": call.id,
                    "attempt": attempts,
                    "max_retries": max_retries,
                    "error": obs.error or obs.summary[:120],
                },
            )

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
        self._pause_wall_timer()
        self._status = str(status)
        if self.checkpoint_store is not None:
            self.save_checkpoint(status=self._status)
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
            pending_user_prompt=self._pending_user_prompt,
            artifacts=self.artifacts.list_refs(),
            events=list(self.events),
            verification_errors=list(verification_errors or []),
        )

    def run(self, user_goal: str) -> RunResult:
        """Start a run with a user goal."""
        self._status = "running"
        self._start_wall_timer()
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
        self._status = "running"
        self._start_wall_timer()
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
        if obs.status == "needs_input":
            prompt = str(obs.data.get("prompt") or obs.data.get("question") or obs.summary)
            self._waiting_user_input = True
            self._pending_user_prompt = prompt
            self._remaining_calls_after_input = remaining
            self._emit("user_input_requested", {"tool_name": call.name, "call_id": call.id, "prompt": prompt})
            return self._result("waiting_user_input", stop_reason=f"waiting_user_input:{call.name}")

        # Execute any remaining tool calls from the paused turn
        paused = self._execute_tool_batch(remaining)
        if paused is not None:
            return paused
        return self._loop()

    def resume_user_input(
        self,
        user_input: str,
        *,
        extra_context: dict[str, Any] | None = None,
    ) -> RunResult:
        """Provide missing user input and resume a run paused in waiting_user_input."""
        if not self._waiting_user_input:
            raise ValueError(f"Run '{self.run_id}' is not waiting for user input.")
        self._status = "running"
        self._start_wall_timer()
        remaining = list(self._remaining_calls_after_input)
        self._waiting_user_input = False
        self._pending_user_prompt = None
        self._remaining_calls_after_input = []
        self._emit("user_input_received", {"input": user_input[:200], "has_extra_context": bool(extra_context)})
        content = user_input
        if extra_context:
            content = f"{user_input}\n\n<user-input-context>\n{json.dumps(extra_context, ensure_ascii=False)}\n</user-input-context>"
        self.messages.append({"role": "user", "content": content})
        if remaining:
            paused = self._execute_tool_batch(remaining)
            if paused is not None:
                return paused
        return self._loop()

    def _execute_tool_batch(self, calls: list[ToolCallRequest]) -> RunResult | None:
        todo_updated = False
        batch_signatures: list[str] = []

        idx = 0
        while idx < len(calls):
            if self._cancelled:
                self._emit("run_cancelled")
                return self._result("cancelled", stop_reason="cancelled_by_user")
            if self._wall_budget_exceeded():
                return self._budget_exhausted_result(reason="max_wall_seconds", stop_reason="max_wall_seconds_exceeded")
            if self.tool_calls_used >= self.budget.max_tool_calls:
                return self._budget_exhausted_result(reason="max_tool_calls", stop_reason="max_tool_calls_exceeded")

            call = calls[idx]
            if self._is_parallelizable_readonly(call):
                remaining_budget = max(1, self.budget.max_tool_calls - self.tool_calls_used)
                seg_end = idx + 1
                while (
                    seg_end < len(calls)
                    and (seg_end - idx) < remaining_budget
                    and self._is_parallelizable_readonly(calls[seg_end])
                ):
                    seg_end += 1
                segment = calls[idx:seg_end]
                if len(segment) > 1:
                    for seg_call in segment:
                        self._emit(
                            "tool_started",
                            {
                                "tool_name": seg_call.name,
                                "call_id": seg_call.id,
                                "arguments": _summarize_args(seg_call.arguments),
                                "parallel": True,
                            },
                        )
                    with ThreadPoolExecutor(max_workers=min(len(segment), 8)) as pool:
                        observations = list(pool.map(self._execute_with_retry_sync, segment))
                    needs_input_call: ToolCallRequest | None = None
                    needs_input_prompt: str | None = None
                    for seg_call, obs in zip(segment, observations):
                        self.tool_calls_used += 1
                        self._emit(
                            "tool_finished",
                            {
                                "tool_name": seg_call.name,
                                "call_id": seg_call.id,
                                "status": obs.status,
                                "ok": obs.ok,
                                "parallel": True,
                            },
                        )
                        self._append_tool_observation(seg_call, obs)
                        sig_source = json.dumps(
                            {"name": seg_call.name, "args": seg_call.arguments, "status": obs.status, "error": obs.error, "summary": obs.summary},
                            ensure_ascii=False,
                            sort_keys=True,
                        )
                        batch_signatures.append(hashlib.sha256(sig_source.encode("utf-8")).hexdigest()[:16])
                        if obs.status == "needs_input" and needs_input_call is None:
                            needs_input_call = seg_call
                            needs_input_prompt = str(obs.data.get("prompt") or obs.data.get("question") or obs.summary)
                    if needs_input_call is not None:
                        self._waiting_user_input = True
                        self._pending_user_prompt = needs_input_prompt
                        self._remaining_calls_after_input = calls[seg_end:]
                        self._emit(
                            "user_input_requested",
                            {"tool_name": needs_input_call.name, "call_id": needs_input_call.id, "prompt": needs_input_prompt},
                        )
                        return self._result("waiting_user_input", stop_reason=f"waiting_user_input:{needs_input_call.name}")
                    idx = seg_end
                    continue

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
                self._emit(
                    "approval_requested",
                    {"approval_id": req.approval_id, "tool_name": call.name, "arguments": _summarize_args(call.arguments)},
                )
                return self._result("waiting_approval", stop_reason=f"waiting_approval:{req.approval_id}")

            self._emit("tool_started", {"tool_name": call.name, "call_id": call.id, "arguments": _summarize_args(call.arguments)})
            obs = self._execute_with_retry_sync(call)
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

            if obs.status == "needs_input":
                prompt = str(obs.data.get("prompt") or obs.data.get("question") or obs.summary)
                self._waiting_user_input = True
                self._pending_user_prompt = prompt
                self._remaining_calls_after_input = calls[idx + 1 :]
                self._emit("user_input_requested", {"tool_name": call.name, "call_id": call.id, "prompt": prompt})
                return self._result("waiting_user_input", stop_reason=f"waiting_user_input:{call.name}")

            idx += 1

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

            if self._wall_budget_exceeded():
                return self._budget_exhausted_result(reason="max_wall_seconds", stop_reason="max_wall_seconds_exceeded")

            if self._token_budget_exceeded():
                return self._budget_exhausted_result(reason="max_tokens", stop_reason="max_tokens_exceeded")

            if self.turns_used >= self.budget.max_turns:
                return self._budget_exhausted_result(reason="max_turns", stop_reason="max_turns_exceeded")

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

            if self._token_budget_exceeded():
                return self._budget_exhausted_result(reason="max_tokens", stop_reason="max_tokens_exceeded")
            if self._wall_budget_exceeded():
                return self._budget_exhausted_result(reason="max_wall_seconds", stop_reason="max_wall_seconds_exceeded")

            paused = self._execute_tool_batch(turn.tool_calls)
            if paused is not None:
                return paused
            if self.checkpoint_store is not None:
                self.save_checkpoint(status="running")

    async def arun(self, user_goal: str) -> RunResult:
        """Async entry point for runs whose tools include async coroutines."""
        self._status = "running"
        self._start_wall_timer()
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
        self._status = "running"
        self._start_wall_timer()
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
        if obs.status == "needs_input":
            prompt = str(obs.data.get("prompt") or obs.data.get("question") or obs.summary)
            self._waiting_user_input = True
            self._pending_user_prompt = prompt
            self._remaining_calls_after_input = remaining
            self._emit("user_input_requested", {"tool_name": call.name, "call_id": call.id, "prompt": prompt})
            return self._result("waiting_user_input", stop_reason=f"waiting_user_input:{call.name}")

        paused = await self._aexecute_tool_batch(remaining)
        if paused is not None:
            return paused
        return await self._aloop()

    async def aresume_user_input(
        self,
        user_input: str,
        *,
        extra_context: dict[str, Any] | None = None,
    ) -> RunResult:
        """Async counterpart to resume_user_input()."""
        if not self._waiting_user_input:
            raise ValueError(f"Run '{self.run_id}' is not waiting for user input.")
        self._status = "running"
        self._start_wall_timer()
        remaining = list(self._remaining_calls_after_input)
        self._waiting_user_input = False
        self._pending_user_prompt = None
        self._remaining_calls_after_input = []
        self._emit("user_input_received", {"input": user_input[:200], "has_extra_context": bool(extra_context)})
        content = user_input
        if extra_context:
            content = f"{user_input}\n\n<user-input-context>\n{json.dumps(extra_context, ensure_ascii=False)}\n</user-input-context>"
        self.messages.append({"role": "user", "content": content})
        if remaining:
            paused = await self._aexecute_tool_batch(remaining)
            if paused is not None:
                return paused
        return await self._aloop()

    async def _aexecute_tool_batch(self, calls: list[ToolCallRequest]) -> RunResult | None:
        todo_updated = False
        batch_signatures: list[str] = []

        idx = 0
        while idx < len(calls):
            if self._cancelled:
                self._emit("run_cancelled")
                return self._result("cancelled", stop_reason="cancelled_by_user")
            if self._wall_budget_exceeded():
                return self._budget_exhausted_result(reason="max_wall_seconds", stop_reason="max_wall_seconds_exceeded")
            if self.tool_calls_used >= self.budget.max_tool_calls:
                return self._budget_exhausted_result(reason="max_tool_calls", stop_reason="max_tool_calls_exceeded")

            call = calls[idx]
            if self._is_parallelizable_readonly(call):
                remaining_budget = max(1, self.budget.max_tool_calls - self.tool_calls_used)
                seg_end = idx + 1
                while (
                    seg_end < len(calls)
                    and (seg_end - idx) < remaining_budget
                    and self._is_parallelizable_readonly(calls[seg_end])
                ):
                    seg_end += 1
                segment = calls[idx:seg_end]
                if len(segment) > 1:
                    for seg_call in segment:
                        self._emit(
                            "tool_started",
                            {
                                "tool_name": seg_call.name,
                                "call_id": seg_call.id,
                                "arguments": _summarize_args(seg_call.arguments),
                                "parallel": True,
                            },
                        )
                    observations = await asyncio.gather(*(self._execute_with_retry_async(c) for c in segment))
                    needs_input_call: ToolCallRequest | None = None
                    needs_input_prompt: str | None = None
                    for seg_call, obs in zip(segment, observations):
                        self.tool_calls_used += 1
                        self._emit(
                            "tool_finished",
                            {
                                "tool_name": seg_call.name,
                                "call_id": seg_call.id,
                                "status": obs.status,
                                "ok": obs.ok,
                                "parallel": True,
                            },
                        )
                        self._append_tool_observation(seg_call, obs)
                        sig_source = json.dumps(
                            {"name": seg_call.name, "args": seg_call.arguments, "status": obs.status, "error": obs.error, "summary": obs.summary},
                            ensure_ascii=False,
                            sort_keys=True,
                        )
                        batch_signatures.append(hashlib.sha256(sig_source.encode("utf-8")).hexdigest()[:16])
                        if obs.status == "needs_input" and needs_input_call is None:
                            needs_input_call = seg_call
                            needs_input_prompt = str(obs.data.get("prompt") or obs.data.get("question") or obs.summary)
                    if needs_input_call is not None:
                        self._waiting_user_input = True
                        self._pending_user_prompt = needs_input_prompt
                        self._remaining_calls_after_input = calls[seg_end:]
                        self._emit(
                            "user_input_requested",
                            {"tool_name": needs_input_call.name, "call_id": needs_input_call.id, "prompt": needs_input_prompt},
                        )
                        return self._result("waiting_user_input", stop_reason=f"waiting_user_input:{needs_input_call.name}")
                    idx = seg_end
                    continue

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
                self._emit(
                    "approval_requested",
                    {"approval_id": req.approval_id, "tool_name": call.name, "arguments": _summarize_args(call.arguments)},
                )
                return self._result("waiting_approval", stop_reason=f"waiting_approval:{req.approval_id}")

            self._emit("tool_started", {"tool_name": call.name, "call_id": call.id, "arguments": _summarize_args(call.arguments)})
            obs = await self._execute_with_retry_async(call)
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

            if obs.status == "needs_input":
                prompt = str(obs.data.get("prompt") or obs.data.get("question") or obs.summary)
                self._waiting_user_input = True
                self._pending_user_prompt = prompt
                self._remaining_calls_after_input = calls[idx + 1 :]
                self._emit("user_input_requested", {"tool_name": call.name, "call_id": call.id, "prompt": prompt})
                return self._result("waiting_user_input", stop_reason=f"waiting_user_input:{call.name}")

            idx += 1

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

            if self._wall_budget_exceeded():
                return self._budget_exhausted_result(reason="max_wall_seconds", stop_reason="max_wall_seconds_exceeded")

            if self._token_budget_exceeded():
                return self._budget_exhausted_result(reason="max_tokens", stop_reason="max_tokens_exceeded")

            if self.turns_used >= self.budget.max_turns:
                return self._budget_exhausted_result(reason="max_turns", stop_reason="max_turns_exceeded")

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

            if self._token_budget_exceeded():
                return self._budget_exhausted_result(reason="max_tokens", stop_reason="max_tokens_exceeded")
            if self._wall_budget_exceeded():
                return self._budget_exhausted_result(reason="max_wall_seconds", stop_reason="max_wall_seconds_exceeded")

            paused = await self._aexecute_tool_batch(turn.tool_calls)
            if paused is not None:
                return paused
            if self.checkpoint_store is not None:
                self.save_checkpoint(status="running")

    def close(self) -> None:
        if self.background:
            self.background.shutdown()
