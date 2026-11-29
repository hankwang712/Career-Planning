"""Prompt-cache-friendly Context Compaction keeping long sessions bounded without data loss."""
from __future__ import annotations

from copy import deepcopy
import json
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field

from .artifacts import ArtifactStore
from .registry import ToolRegistry, ToolSpec
from .schemas import Observation


def estimate_message_tokens(messages: list[dict[str, Any]]) -> int:
    total_chars = 0
    for msg in messages:
        content = msg.get("content", "")
        total_chars += len(content if isinstance(content, str) else json.dumps(content, ensure_ascii=False))
    # Conservative Chinese/English mixed estimate (~2 chars per token)
    return max(1, total_chars // 2)


class CompactContextInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    focus: str = Field(default="", max_length=300, description="Key state to preserve in the compacted summary.")


class ContextCompactor:
    """Prompt-cache-aware context manager with three defenses against context overflow:

    - Append-time Artifact Offloading: oversized tool payloads are persisted to ArtifactStore
      BEFORE entering the conversation prefix, keeping each tool message naturally short and
      preserving an immutable prefix for OpenAI/DeepSeek/Anthropic Prompt Caching.
    - Threshold Full Compaction: when estimated tokens exceed the window trigger, archives the
      full transcript to disk first and replaces history with one clean summary block.
    - Optional Micro-Compaction (when `cache_friendly=False`): collapses older tool messages
      beyond `keep_recent_turns` into short markers for non-cached or tiny-window backends.
    - Explicit `compact_context` tool callable by the agent on demand.
    """

    def __init__(
        self,
        artifact_store: ArtifactStore,
        *,
        keep_recent_turns: int = 3,
        max_context_tokens: int = 12000,
        cache_friendly: bool = True,
        max_tool_result_chars: int = 1200,
        compact_trigger_ratio: float = 0.85,
        summarizer: Callable[[list[dict[str, Any]], str], str] | None = None,
    ):
        self.artifacts = artifact_store
        self.keep_recent_turns = keep_recent_turns
        self.max_context_tokens = max_context_tokens
        self.cache_friendly = cache_friendly
        self.max_tool_result_chars = max_tool_result_chars
        self.compact_trigger_ratio = compact_trigger_ratio
        self.summarizer = summarizer or self._default_summarize
        self.micro_compacted_count: int = 0
        self.full_compaction_count: int = 0
        self.prefix_mutations: int = 0
        self.offloaded_tool_results: int = 0
        self.archived_transcript_ids: list[str] = []
        self.pinned_state: dict[str, Any] = {
            "user_constraints": [],
            "fact_sources": [],
            "confirmation_status": {},
            "active_task_ids": [],
        }

    def pin_state(
        self,
        *,
        user_constraints: list[str] | None = None,
        fact_sources: list[str] | None = None,
        confirmation_status: dict[str, Any] | str | None = None,
        active_task_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Register critical state that must survive context compaction verbatim."""
        if user_constraints:
            for item in user_constraints:
                text = str(item).strip()
                if text and text not in self.pinned_state["user_constraints"]:
                    self.pinned_state["user_constraints"].append(text)
        if fact_sources:
            for src in fact_sources:
                text = str(src).strip()
                if text and text not in self.pinned_state["fact_sources"]:
                    self.pinned_state["fact_sources"].append(text)
        if confirmation_status is not None:
            if isinstance(confirmation_status, dict):
                self.pinned_state["confirmation_status"].update(confirmation_status)
            else:
                self.pinned_state["confirmation_status"]["status"] = str(confirmation_status)
        if active_task_ids is not None:
            self.pinned_state["active_task_ids"] = list(
                dict.fromkeys(str(tid).strip() for tid in active_task_ids if str(tid).strip())
            )
        return self.get_pinned_state()

    def get_pinned_state(self) -> dict[str, Any]:
        return deepcopy(self.pinned_state)

    def set_pinned_state(self, state: dict[str, Any] | None) -> None:
        if not isinstance(state, dict):
            return
        self.pinned_state = {
            "user_constraints": list(state.get("user_constraints") or []),
            "fact_sources": list(state.get("fact_sources") or []),
            "confirmation_status": dict(state.get("confirmation_status") or {})
            if isinstance(state.get("confirmation_status"), dict)
            else ({"status": str(state.get("confirmation_status"))} if state.get("confirmation_status") else {}),
            "active_task_ids": list(state.get("active_task_ids") or []),
        }

    @staticmethod
    def _extract_pinned_from_messages(
        messages: list[dict[str, Any]],
        base_pinned: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        merged: dict[str, Any] = {
            "user_constraints": list((base_pinned or {}).get("user_constraints") or []),
            "fact_sources": list((base_pinned or {}).get("fact_sources") or []),
            "confirmation_status": dict((base_pinned or {}).get("confirmation_status") or {})
            if isinstance((base_pinned or {}).get("confirmation_status"), dict)
            else {},
            "active_task_ids": list((base_pinned or {}).get("active_task_ids") or []),
        }
        completed_tasks: set[str] = set()
        for msg in messages:
            if msg.get("role") != "tool":
                continue
            for aid in msg.get("_artifact_ids") or []:
                if aid and str(aid) not in merged["fact_sources"]:
                    merged["fact_sources"].append(str(aid))
            raw_text = str(msg.get("content", ""))
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict):
                continue
            for ref in parsed.get("artifact_refs") or []:
                if isinstance(ref, dict) and ref.get("artifact_id"):
                    aid = str(ref["artifact_id"])
                    if aid not in merged["fact_sources"]:
                        merged["fact_sources"].append(aid)
            if parsed.get("approval_id"):
                aid = str(parsed["approval_id"])
                merged["confirmation_status"][aid] = parsed.get("status", "unknown")
            data = parsed.get("data")
            if isinstance(data, dict):
                for key in ("source_id", "chunk_id", "evidence_artifact_id"):
                    val = data.get(key)
                    if val and str(val) not in merged["fact_sources"]:
                        merged["fact_sources"].append(str(val))
                task = data.get("task")
                if isinstance(task, dict) and task.get("id"):
                    tid = str(task["id"])
                    if task.get("status") == "completed":
                        completed_tasks.add(tid)
                    elif tid not in merged["active_task_ids"]:
                        merged["active_task_ids"].append(tid)
                for tid in data.get("ready") or []:
                    if str(tid) not in merged["active_task_ids"]:
                        merged["active_task_ids"].append(str(tid))
        merged["active_task_ids"] = [tid for tid in merged["active_task_ids"] if tid not in completed_tasks]
        return merged

    @staticmethod
    def _format_pinned_block(pinned_state: dict[str, Any] | None) -> str:
        if not pinned_state:
            return ""
        constraints = pinned_state.get("user_constraints") or []
        sources = pinned_state.get("fact_sources") or []
        confirmations = pinned_state.get("confirmation_status") or {}
        tasks = pinned_state.get("active_task_ids") or []
        if not (constraints or sources or confirmations or tasks):
            return ""
        lines = ["[PINNED_STATE]"]
        if constraints:
            lines.append("user_constraints: " + " | ".join(str(c) for c in constraints))
        if sources:
            lines.append("fact_sources: " + ", ".join(str(s) for s in sources))
        if confirmations:
            lines.append("confirmation_status: " + json.dumps(confirmations, ensure_ascii=False, sort_keys=True))
        if tasks:
            lines.append("active_task_ids: " + ", ".join(str(t) for t in tasks))
        lines.append("[/PINNED_STATE]")
        return "\n".join(lines)

    def prepare_tool_message(
        self,
        *,
        call_id: str,
        tool_name: str,
        obs: Observation,
        turn: int,
    ) -> dict[str, Any]:
        """Keep newly appended tool messages lean via Artifact handles so the prefix stays immutable."""
        rendered = obs.to_model_text()
        artifact_ids = [ref.artifact_id for ref in obs.artifact_refs]

        if tool_name != "compact_context" and len(rendered) > self.max_tool_result_chars:
            offload_ref = self.artifacts.save(
                "tool_output",
                {
                    "tool_name": tool_name,
                    "call_id": call_id,
                    "turn": turn,
                    "observation": obs.model_dump(mode="json"),
                },
                summary=f"Full output of {tool_name} ({len(rendered)} chars)",
            )
            self.offloaded_tool_results += 1
            compact_refs = [*obs.artifact_refs, offload_ref]
            artifact_ids = [ref.artifact_id for ref in compact_refs]
            compact_payload: dict[str, Any] = {
                "ok": obs.ok,
                "status": obs.status,
                "summary": obs.summary[:260],
                "artifact_refs": [
                    {"artifact_id": ref.artifact_id, "kind": ref.kind, "summary": ref.summary[:120]}
                    for ref in compact_refs
                ],
                "offloaded": True,
            }
            if obs.warnings:
                compact_payload["warnings"] = obs.warnings[:4]
            if obs.error:
                compact_payload["error"] = obs.error
            if obs.approval_id:
                compact_payload["approval_id"] = obs.approval_id
            rendered = json.dumps(compact_payload, ensure_ascii=False)

        return {
            "role": "tool",
            "tool_call_id": call_id,
            "name": tool_name,
            "content": rendered,
            "_turn": turn,
            "_artifact_ids": artifact_ids,
        }

    @staticmethod
    def _default_summarize(
        messages: list[dict[str, Any]],
        focus: str = "",
        *,
        pinned_state: dict[str, Any] | None = None,
    ) -> str:
        bullets: list[str] = []
        for msg in messages:
            role = msg.get("role", "")
            if role == "system":
                continue
            if role == "tool":
                tool_name = msg.get("name", "tool")
                text = str(msg.get("content", ""))
                try:
                    parsed = json.loads(text)
                    summary = parsed.get("summary") or text[:120]
                    refs = [r.get("artifact_id") for r in parsed.get("artifact_refs", []) if isinstance(r, dict)]
                    ref_tag = f" [artifacts: {', '.join(refs)}]" if refs else ""
                    bullets.append(f"- tool:{tool_name} -> {summary}{ref_tag}")
                except json.JSONDecodeError:
                    bullets.append(f"- tool:{tool_name} -> {text[:120]}")
            elif role in {"user", "assistant"}:
                text = str(msg.get("content", "")).strip()
                if text and not text.startswith("<harness-reminder>"):
                    bullets.append(f"- {role}: {text[:160]}")
        header = f"上下文已压缩（保留重点：{focus}）" if focus else "上下文已压缩，历史摘要如下："
        pinned_block = ContextCompactor._format_pinned_block(pinned_state)
        parts = [header]
        if pinned_block:
            parts.append(pinned_block)
        if bullets:
            parts.append("\n".join(bullets[-12:]))
        return "\n".join(parts)

    def micro_compact(self, messages: list[dict[str, Any]], current_turn: int) -> int:
        """Replace tool outputs older than `keep_recent_turns` with short markers (non-cached mode)."""
        replaced = 0
        cutoff = current_turn - self.keep_recent_turns
        for msg in messages:
            if msg.get("role") != "tool" or msg.get("_micro_compacted"):
                continue
            msg_turn = msg.get("_turn", 0)
            if msg_turn <= cutoff:
                tool_name = msg.get("name", "tool")
                artifact_ids = msg.get("_artifact_ids") or []
                suffix = f" -> artifacts:{','.join(artifact_ids)}" if artifact_ids else ""
                msg["content"] = f"[Previous: used {tool_name}{suffix}]"
                msg["_micro_compacted"] = True
                replaced += 1
        if replaced:
            self.micro_compacted_count += replaced
            self.prefix_mutations += replaced
        return replaced

    def compact_now(self, messages: list[dict[str, Any]], *, focus: str = "", reason: str = "auto") -> dict[str, Any]:
        """Archive full transcript to disk first, then replace history with a single stable summary."""
        system_msgs = [msg for msg in messages if msg.get("role") == "system"]
        history_msgs = [msg for msg in messages if msg.get("role") != "system"]
        merged_pinned = self._extract_pinned_from_messages(history_msgs, self.pinned_state)
        self.pinned_state = deepcopy(merged_pinned)
        ref = self.artifacts.save(
            "transcript",
            {"reason": reason, "focus": focus, "pinned_state": merged_pinned, "messages": history_msgs},
            summary=f"Archived transcript ({len(history_msgs)} msgs, reason={reason})",
        )
        self.archived_transcript_ids.append(ref.artifact_id)
        if self.summarizer == self._default_summarize:
            summary_text = self._default_summarize(history_msgs, focus, pinned_state=merged_pinned)
        else:
            summary_text = self.summarizer(history_msgs, focus)
            pinned_block = self._format_pinned_block(merged_pinned)
            if pinned_block and "[PINNED_STATE]" not in summary_text:
                summary_text = pinned_block + "\n" + summary_text
        # Keep system messages + compacted summary + last 2 non-system messages for continuity
        tail = history_msgs[-2:] if len(history_msgs) > 2 else []
        compacted = [
            *system_msgs,
            {
                "role": "user",
                "content": (
                    f"<compacted-history archive_artifact=\"{ref.artifact_id}\">\n"
                    f"{summary_text}\n"
                    f"(Full transcript persisted in artifact: {ref.artifact_id})\n"
                    "</compacted-history>"
                ),
            },
            *tail,
        ]
        messages[:] = compacted
        self.full_compaction_count += 1
        self.prefix_mutations += 1
        return {
            "archive_artifact_id": ref.artifact_id,
            "remaining_messages": len(messages),
            "estimated_tokens": estimate_message_tokens(messages),
            "pinned_state": merged_pinned,
        }

    def enforce(self, messages: list[dict[str, Any]], current_turn: int) -> dict[str, Any]:
        """Preserve immutable prefix under cache_friendly=True; compact only when approaching window limit."""
        micro_count = 0
        if not self.cache_friendly:
            micro_count = self.micro_compact(messages, current_turn)
        tokens_before = estimate_message_tokens(messages)
        trigger_tokens = int(self.max_context_tokens * self.compact_trigger_ratio) if self.cache_friendly else self.max_context_tokens
        auto_result = None
        if tokens_before > trigger_tokens:
            auto_result = self.compact_now(messages, reason="token_threshold")
        return {
            "cache_friendly": self.cache_friendly,
            "cache_prefix_preserved": micro_count == 0 and auto_result is None,
            "micro_compacted": micro_count,
            "tokens_before": tokens_before,
            "trigger_tokens": trigger_tokens,
            "auto_compacted": auto_result,
        }

    def register_tools(self, registry: ToolRegistry, messages_getter: Callable[[], list[dict[str, Any]]]) -> None:
        def _handle(focus: str = "") -> Observation:
            info = self.compact_now(messages_getter(), focus=focus, reason="agent_requested")
            ref = self.artifacts.get_ref(info["archive_artifact_id"])
            return Observation(
                ok=True,
                status="ok",
                summary=f"Context compacted and archived to {info['archive_artifact_id']} ({info['estimated_tokens']} est. tokens).",
                data=info,
                artifact_refs=[ref] if ref else [],
            )

        registry.register(
            ToolSpec(
                name="compact_context",
                description="Archive the full conversation transcript to disk and compact current context into a clean summary.",
                input_model=CompactContextInput,
                handler=_handle,
                risk_level="local_write",
                when_to_use="When conversation history becomes noisy or approaches the context limit",
            )
        )
