"""Disk-persisted Task DAG System with blockedBy auto-unlocking."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .registry import ToolRegistry, ToolSpec
from .schemas import Observation, utc_now

TaskStatus = Literal["pending", "in_progress", "completed", "failed"]


class TaskNode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    title: str
    description: str = ""
    status: TaskStatus = "pending"
    blocked_by: list[str] = Field(default_factory=list)
    result_summary: str = ""
    updated_at: str = Field(default_factory=utc_now)


class TaskCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=1000)
    blocked_by: list[str] = Field(default_factory=list)


class TaskUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str = Field(min_length=1, max_length=64)
    status: TaskStatus | None = None
    blocked_by: list[str] | None = None
    result_summary: str | None = None


class TaskGetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str = Field(min_length=1, max_length=64)


class TaskGraphStore:
    """Stores each task as an independent JSON file and auto-unlocks dependents on completion."""

    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._seq = self._scan_max_seq()

    def _scan_max_seq(self) -> int:
        highest = 0
        for file in self.root.glob("task_*.json"):
            try:
                highest = max(highest, int(file.stem.split("_")[1]))
            except (IndexError, ValueError):
                continue
        return highest

    def _path(self, task_id: str) -> Path:
        if "/" in task_id or "\\" in task_id or ".." in task_id:
            raise ValueError(f"Invalid task_id: {task_id}")
        target = (self.root / f"{task_id}.json").resolve()
        if self.root not in target.parents:
            raise ValueError("Task path escaped task store")
        return target

    def _save(self, node: TaskNode) -> None:
        node.updated_at = utc_now()
        self._path(node.id).write_text(node.model_dump_json(indent=2), encoding="utf-8")

    def _load(self, task_id: str) -> TaskNode | None:
        path = self._path(task_id)
        if not path.exists():
            return None
        return TaskNode.model_validate_json(path.read_text(encoding="utf-8"))

    def all_tasks(self) -> list[TaskNode]:
        nodes: list[TaskNode] = []
        for path in sorted(self.root.glob("task_*.json")):
            nodes.append(TaskNode.model_validate_json(path.read_text(encoding="utf-8")))
        return nodes

    def _would_create_cycle(self, task_id: str, deps: list[str]) -> bool:
        nodes = {node.id: node for node in self.all_tasks()}
        visited: set[str] = set()
        stack = list(deps)
        while stack:
            current = stack.pop()
            if current == task_id:
                return True
            if current in visited:
                continue
            visited.add(current)
            upstream = nodes.get(current)
            if upstream:
                stack.extend(upstream.blocked_by)
        return False

    def create(self, title: str, description: str = "", blocked_by: list[str] | None = None) -> Observation:
        deps = list(dict.fromkeys(blocked_by or []))
        missing = [dep for dep in deps if self._load(dep) is None]
        if missing:
            return Observation(
                ok=False,
                status="retryable_error",
                summary=f"Dependency tasks do not exist: {', '.join(missing)}",
                error="missing_dependency",
            )
        # Filter out already completed dependencies immediately
        active_deps = [dep for dep in deps if (node := self._load(dep)) is not None and node.status != "completed"]
        self._seq += 1
        task_id = f"task_{self._seq}"
        node = TaskNode(id=task_id, title=title, description=description, blocked_by=active_deps)
        self._save(node)
        return Observation(
            ok=True,
            status="ok",
            summary=f"Created {task_id} ('{title}')" + (f" blocked by {active_deps}" if active_deps else " (ready)"),
            data={"task": node.model_dump()},
        )

    def update(
        self,
        task_id: str,
        *,
        status: TaskStatus | None = None,
        blocked_by: list[str] | None = None,
        result_summary: str | None = None,
    ) -> Observation:
        node = self._load(task_id)
        if node is None:
            return Observation(ok=False, status="empty", summary=f"Task '{task_id}' not found.", error="unknown_task")

        if blocked_by is not None:
            deps = list(dict.fromkeys(blocked_by))
            missing = [dep for dep in deps if self._load(dep) is None]
            if missing:
                return Observation(
                    ok=False,
                    status="retryable_error",
                    summary=f"Unknown dependency tasks: {', '.join(missing)}",
                    error="missing_dependency",
                )
            if self._would_create_cycle(task_id, deps):
                return Observation(
                    ok=False,
                    status="retryable_error",
                    summary=f"Cyclic dependency rejected for {task_id} -> {deps}.",
                    error="cyclic_dependency",
                )
            node.blocked_by = [dep for dep in deps if (up := self._load(dep)) is not None and up.status != "completed"]

        if status == "in_progress" and node.blocked_by:
            return Observation(
                ok=False,
                status="retryable_error",
                summary=f"Cannot start {task_id}: still blocked by {node.blocked_by}.",
                error="task_blocked",
            )

        if status is not None:
            node.status = status
        if result_summary is not None:
            node.result_summary = result_summary
        self._save(node)

        unlocked: list[str] = []
        if node.status == "completed":
            for other in self.all_tasks():
                if task_id in other.blocked_by:
                    other.blocked_by = [dep for dep in other.blocked_by if dep != task_id]
                    self._save(other)
                    if not other.blocked_by and other.status == "pending":
                        unlocked.append(other.id)

        msg = f"Updated {task_id} -> {node.status}"
        if unlocked:
            msg += f"; auto-unlocked: {', '.join(unlocked)}"
        return Observation(
            ok=True,
            status="ok",
            summary=msg,
            data={"task": node.model_dump(), "unlocked": unlocked},
        )

    def get(self, task_id: str) -> Observation:
        node = self._load(task_id)
        if node is None:
            return Observation(ok=False, status="empty", summary=f"Task '{task_id}' not found.", error="unknown_task")
        return Observation(ok=True, status="ok", summary=f"{node.id}: {node.title} [{node.status}]", data={"task": node.model_dump()})

    def list_tasks(self) -> Observation:
        nodes = self.all_tasks()
        ready = [n.id for n in nodes if n.status == "pending" and not n.blocked_by]
        return Observation(
            ok=True,
            status="ok",
            summary=f"{len(nodes)} tasks total; ready={ready}",
            data={"tasks": [n.model_dump() for n in nodes], "ready": ready},
        )

    def register_tools(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="task_create",
                description="Create a persistent DAG task node with optional blocked_by dependencies.",
                input_model=TaskCreateInput,
                handler=lambda title, description="", blocked_by=None: self.create(title, description, blocked_by),
                risk_level="local_write",
            )
        )
        registry.register(
            ToolSpec(
                name="task_update",
                description="Update task status/dependencies. Completing a task automatically unlocks downstream tasks.",
                input_model=TaskUpdateInput,
                handler=lambda task_id, status=None, blocked_by=None, result_summary=None: self.update(
                    task_id, status=status, blocked_by=blocked_by, result_summary=result_summary
                ),
                risk_level="local_write",
            )
        )
        registry.register(
            ToolSpec(
                name="task_list",
                description="List all persisted tasks, their statuses, and which tasks are currently unblocked.",
                handler=lambda: self.list_tasks(),
                risk_level="readonly",
            )
        )
        registry.register(
            ToolSpec(
                name="task_get",
                description="Read a single persisted task node by task_id.",
                input_model=TaskGetInput,
                handler=lambda task_id: self.get(task_id),
                risk_level="readonly",
            )
        )
