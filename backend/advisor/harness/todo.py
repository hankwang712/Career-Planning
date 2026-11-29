"""Todo Checklist preventing attention drift during multi-turn runs."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .registry import ToolRegistry, ToolSpec
from .schemas import Observation

TodoStatus = Literal["pending", "in_progress", "completed"]


class TodoItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=300)
    status: TodoStatus = "pending"


class TodoUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[TodoItem] = Field(max_length=20)


class TodoTracker:
    """Enforces at most one in_progress item and nudges the agent on drift."""

    def __init__(self, *, nudge_interval: int = 3):
        self.nudge_interval = nudge_interval
        self.items: list[TodoItem] = []
        self.turns_since_update: int = 0
        self.nudge_count: int = 0

    def update(self, items: list[dict] | list[TodoItem]) -> Observation:
        parsed = [item if isinstance(item, TodoItem) else TodoItem.model_validate(item) for item in items]
        seen_ids: set[str] = set()
        in_progress = 0
        for item in parsed:
            if item.id in seen_ids:
                return Observation(
                    ok=False,
                    status="retryable_error",
                    summary=f"Duplicate todo id '{item.id}'.",
                    error="duplicate_todo_id",
                )
            seen_ids.add(item.id)
            if item.status == "in_progress":
                in_progress += 1
        if in_progress > 1:
            return Observation(
                ok=False,
                status="retryable_error",
                summary=f"Only ONE todo item may be 'in_progress' at a time (got {in_progress}).",
                error="multiple_in_progress_todos",
            )
        self.items = parsed
        self.turns_since_update = 0
        done = sum(1 for item in self.items if item.status == "completed")
        active = next((item.text for item in self.items if item.status == "in_progress"), None)
        return Observation(
            ok=True,
            status="ok",
            summary=f"Todo updated ({done}/{len(self.items)} done" + (f", active: {active})" if active else ")"),
            data={"items": [item.model_dump() for item in self.items]},
        )

    def tick_turn(self, *, updated_this_turn: bool) -> str | None:
        """Called once per agent turn; returns an invisible harness nudge on drift."""
        if updated_this_turn:
            self.turns_since_update = 0
            return None
        self.turns_since_update += 1
        if self.turns_since_update >= self.nudge_interval:
            self.turns_since_update = 0
            self.nudge_count += 1
            pending = [f"{item.id}:{item.text}({item.status})" for item in self.items if item.status != "completed"]
            state_hint = "; ".join(pending) if pending else "尚未创建 Todo 清单"
            return (
                "<harness-reminder>"
                f"你已连续 {self.nudge_interval} 轮未更新 Todo 清单，请先调用 todo_write 刷新当前步骤状态，"
                f"确保同一时间仅有一项为 in_progress。当前清单：{state_hint}"
                "</harness-reminder>"
            )
        return None

    def register_tools(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="todo_write",
                description="Update the structured step checklist for this run. At most one item can be in_progress.",
                input_model=TodoUpdateInput,
                handler=lambda items: self.update(items),
                risk_level="local_write",
                when_to_use="At task start and whenever completing or switching a step",
            )
        )
