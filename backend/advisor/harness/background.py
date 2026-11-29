"""Non-blocking Background Task Runner with notification queue injection."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from queue import Empty, Queue
import threading
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .registry import ToolRegistry, ToolSpec
from .schemas import Observation, short_id


class BackgroundRunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool_name: str = Field(min_length=1, max_length=100)
    arguments: dict[str, Any] = Field(default_factory=dict)


class BackgroundTaskRunner:
    """Runs slow read/analysis tools in background threads and injects completions before the next turn."""

    def __init__(self, registry: ToolRegistry, *, max_workers: int = 4):
        self.registry = registry
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="harness-bg")
        self._notifications: Queue[dict[str, Any]] = Queue()
        self._lock = threading.Lock()
        self._tasks: dict[str, dict[str, Any]] = {}

    def submit(self, tool_name: str, arguments: dict[str, Any] | None = None) -> Observation:
        spec = self.registry.get(tool_name)
        if spec is None:
            return Observation(
                ok=False,
                status="fatal_error",
                summary=f"Cannot launch background task: unknown tool '{tool_name}'.",
                error=f"unregistered_tool:{tool_name}",
            )
        if spec.risk_level == "approval_required":
            return Observation(
                ok=False,
                status="fatal_error",
                summary=f"Approval-required tool '{tool_name}' cannot be launched in background.",
                error="background_approval_forbidden",
            )
        if tool_name in {"background_run", "spawn_subagent"}:
            return Observation(
                ok=False,
                status="fatal_error",
                summary=f"Meta-tool '{tool_name}' cannot be launched in background.",
                error="background_meta_forbidden",
            )

        bg_id = short_id("bg")
        started = time.perf_counter()
        with self._lock:
            self._tasks[bg_id] = {"bg_id": bg_id, "tool_name": tool_name, "status": "running"}

        def _worker() -> None:
            obs = self.registry.execute(tool_name, dict(arguments or {}))
            elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
            payload = {
                "bg_id": bg_id,
                "tool_name": tool_name,
                "status": "completed" if obs.ok else "failed",
                "elapsed_ms": elapsed_ms,
                "observation": obs.model_dump(mode="json"),
            }
            with self._lock:
                self._tasks[bg_id] = payload
            self._notifications.put(payload)

        self._executor.submit(_worker)
        return Observation(
            ok=True,
            status="ok",
            summary=f"Background task {bg_id} started for '{tool_name}'. Continue other work; result will be injected when ready.",
            data={"bg_id": bg_id, "tool_name": tool_name, "status": "running"},
        )

    def drain_notifications(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        while True:
            try:
                items.append(self._notifications.get_nowait())
            except Empty:
                break
        return items

    def wait_all(self, timeout: float = 5.0) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                still_running = any(item["status"] == "running" for item in self._tasks.values())
            if not still_running:
                break
            time.sleep(0.01)
        return self.drain_notifications()

    def pending_count(self) -> int:
        with self._lock:
            return sum(1 for item in self._tasks.values() if item["status"] == "running")

    def shutdown(self) -> None:
        self._executor.shutdown(wait=True)

    def register_tools(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="background_run",
                description="Launch a slow readonly/analysis tool in the background and return immediately with bg_id.",
                input_model=BackgroundRunInput,
                handler=lambda tool_name, arguments=None: self.submit(tool_name, arguments),
                risk_level="local_write",
                allowed_in_subagent=False,
                when_to_use="When a search or analysis tool is slow and you have independent work to do in parallel",
            )
        )
