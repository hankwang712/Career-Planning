"""Prompt-cache-friendly Context Compaction keeping long sessions bounded without data loss."""
from __future__ import annotations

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
    def _default_summarize(messages: list[dict[str, Any]], focus: str = "") -> str:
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
        return header + "\n" + "\n".join(bullets[-12:])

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
        ref = self.artifacts.save(
            "transcript",
            {"reason": reason, "focus": focus, "messages": history_msgs},
            summary=f"Archived transcript ({len(history_msgs)} msgs, reason={reason})",
        )
        self.archived_transcript_ids.append(ref.artifact_id)
        summary_text = self.summarizer(history_msgs, focus)
        # Keep system messages + compacted summary + last 2 non-system messages for continuity
        tail = history_msgs[-2:] if len(history_msgs) > 2 else []
        compacted = [
            *system_msgs,
            {
                "role": "user",
                "content": (
                    f"<compacted-history archive_artifact=\"{ref.artifact_id}\">\n"
                    f"{summary_text}\n"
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
