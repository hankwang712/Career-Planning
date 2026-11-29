"""Durable checkpoint persistence for Agent Harness runs across pauses and restarts."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Protocol
from uuid import uuid4


class CheckpointStore(Protocol):
    """Protocol implemented by in-memory and SQLite checkpoint stores."""

    def load(self, thread_id: str) -> CheckpointSnapshot:
        ...

    def save(
        self,
        thread_id: str,
        *,
        status: str,
        next_steps: tuple[str, ...] | list[str],
        values: dict[str, Any],
        review: dict[str, Any] | None = None,
        errors: list[str] | None = None,
        events: list[dict[str, Any]] | None = None,
    ) -> CheckpointSnapshot:
        ...


@dataclass
class CheckpointSnapshot:
    """Saved point-in-time state of a Harness run."""

    thread_id: str
    checkpoint_id: str = ""
    status: str = "empty"
    next: tuple[str, ...] = ()
    values: dict[str, Any] = field(default_factory=dict)
    review: dict[str, Any] | None = None
    errors: list[str] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def config(self) -> dict[str, Any]:
        return {"configurable": {"thread_id": self.thread_id, "checkpoint_id": self.checkpoint_id}}


class InMemoryCheckpointStore:
    """Process-local checkpoint store for unit tests and ephemeral runs."""

    def __init__(self) -> None:
        self._records: dict[str, CheckpointSnapshot] = {}

    def load(self, thread_id: str) -> CheckpointSnapshot:
        snap = self._records.get(thread_id)
        if snap is None:
            return CheckpointSnapshot(thread_id=thread_id)
        return deepcopy(snap)

    def save(
        self,
        thread_id: str,
        *,
        status: str,
        next_steps: tuple[str, ...] | list[str],
        values: dict[str, Any],
        review: dict[str, Any] | None = None,
        errors: list[str] | None = None,
        events: list[dict[str, Any]] | None = None,
    ) -> CheckpointSnapshot:
        snap = CheckpointSnapshot(
            thread_id=thread_id,
            checkpoint_id=uuid4().hex,
            status=status,
            next=tuple(next_steps),
            values=deepcopy(values),
            review=deepcopy(review) if review is not None else None,
            errors=list(errors or []),
            events=deepcopy(list(events or [])),
        )
        self._records[thread_id] = snap
        return deepcopy(snap)


class SqliteCheckpointStore:
    """SQLite-backed checkpoint store safe across Flask requests and process restarts."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS harness_checkpoints (
                    thread_id TEXT PRIMARY KEY,
                    checkpoint_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    next_json TEXT NOT NULL,
                    values_json TEXT NOT NULL,
                    review_json TEXT,
                    errors_json TEXT NOT NULL,
                    events_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )"""
            )

    @contextmanager
    def _connection(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def load(self, thread_id: str) -> CheckpointSnapshot:
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM harness_checkpoints WHERE thread_id=?", (thread_id,)).fetchone()
        if row is None:
            return CheckpointSnapshot(thread_id=thread_id)
        return CheckpointSnapshot(
            thread_id=thread_id,
            checkpoint_id=row["checkpoint_id"],
            status=row["status"],
            next=tuple(json.loads(row["next_json"])),
            values=json.loads(row["values_json"]),
            review=json.loads(row["review_json"]) if row["review_json"] else None,
            errors=json.loads(row["errors_json"]),
            events=json.loads(row["events_json"]),
        )

    def save(
        self,
        thread_id: str,
        *,
        status: str,
        next_steps: tuple[str, ...] | list[str],
        values: dict[str, Any],
        review: dict[str, Any] | None = None,
        errors: list[str] | None = None,
        events: list[dict[str, Any]] | None = None,
    ) -> CheckpointSnapshot:
        checkpoint_id = uuid4().hex
        next_tuple = tuple(next_steps)
        err_list = list(errors or [])
        event_list = list(events or [])
        with self._connection() as conn:
            conn.execute(
                """INSERT INTO harness_checkpoints
                   (thread_id, checkpoint_id, status, next_json, values_json, review_json, errors_json, events_json, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(thread_id) DO UPDATE SET
                     checkpoint_id=excluded.checkpoint_id,
                     status=excluded.status,
                     next_json=excluded.next_json,
                     values_json=excluded.values_json,
                     review_json=excluded.review_json,
                     errors_json=excluded.errors_json,
                     events_json=excluded.events_json,
                     updated_at=excluded.updated_at""",
                (
                    thread_id,
                    checkpoint_id,
                    status,
                    json.dumps(list(next_tuple), ensure_ascii=False),
                    json.dumps(values, ensure_ascii=False),
                    json.dumps(review, ensure_ascii=False) if review is not None else None,
                    json.dumps(err_list, ensure_ascii=False),
                    json.dumps(event_list, ensure_ascii=False),
                    time.time(),
                ),
            )
        return CheckpointSnapshot(
            thread_id=thread_id,
            checkpoint_id=checkpoint_id,
            status=status,
            next=next_tuple,
            values=deepcopy(values),
            review=deepcopy(review) if review is not None else None,
            errors=err_list,
            events=deepcopy(event_list),
        )
