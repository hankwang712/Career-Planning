"""Production CareerAgentService backed by AgentHarness, SqliteCheckpointStore, and ArtifactStore."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
from threading import Lock
import time
from typing import Any, Callable, Literal

try:
    from backend.advisor.harness import (
        AgentHarness,
        ArtifactStore,
        ChatModel,
        FenceViolationError,
        OpenAIChatModelAdapter,
        RunBudget,
        RunResult,
        SqliteCheckpointStore,
        ToolRegistry,
        WorkspaceFence,
    )
    from backend.advisor.harness.schemas import short_id
except ImportError:
    from advisor.harness import (
        AgentHarness,
        ArtifactStore,
        ChatModel,
        FenceViolationError,
        OpenAIChatModelAdapter,
        RunBudget,
        RunResult,
        SqliteCheckpointStore,
        ToolRegistry,
        WorkspaceFence,
    )
    from advisor.harness.schemas import short_id

from .. import llm_env
from ..paths import APP_DATA_DIR
from .tools import (
    JobSearcher,
    ResumeProvider,
    career_agent_outcome_verifier,
    register_career_agent_tools,
)

CAREER_AGENT_SYSTEM_PROMPT = """你是职业规划智能体（Career Agent）。
你必须遵循以下硬性原则：
1. 所有职业判断必须基于真实工具返回的用户经历、核验证据与本地岗位记录，绝不虚构 JD、经历或用户回答。
2. 严格区分五类能力状态：supported、partial、evidence_missing、confirmed_gap、unknown；简历未写但未确认不会时必须标记为 evidence_missing 并向用户追问补证，而非 confirmed_gap。
3. 未回复的投递记录属于 unknown 外部状态，绝不推断为用户能力不足。
4. 简历修改、本地投递材料包准备、计划调整等动作必须经过审批；严禁自动发送外部投递。
5. 若岗位库为空或证据不足，如实停止并说明证据缺口，不强行给出确定性结论。"""


class AgentAccessError(PermissionError):
    """Raised when a user tries to access another user's agent run."""

    def __init__(self, message: str = "无权访问该任务记录。", status_code: int = 404):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class AgentStateError(ValueError):
    """Raised when a run is not in a valid state for the requested transition."""

    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _owner_slug(owner: str) -> str:
    return hashlib.sha256(str(owner or "").encode("utf-8")).hexdigest()[:16]


class CareerAgentService:
    """Orchestrates Career Agent runs with durable SQLite checkpoints and strict owner isolation."""

    def __init__(
        self,
        *,
        base_dir: str | Path | None = None,
        model_factory: Callable[[], ChatModel | None] | None = None,
        job_searcher: JobSearcher | None = None,
        resume_provider: ResumeProvider | None = None,
    ) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else Path(APP_DATA_DIR) / "agent"
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.base_dir / "checkpoints.sqlite3"
        self.checkpoints = SqliteCheckpointStore(self.db_path)
        self.model_factory = model_factory
        self.job_searcher = job_searcher
        self.resume_provider = resume_provider
        self._transition_locks = tuple(Lock() for _ in range(32))
        self._init_meta_table()

    def transition_lock(self, run_id: str):
        return self._transition_locks[hash(run_id) % len(self._transition_locks)]

    @contextmanager
    def _meta_conn(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_meta_table(self) -> None:
        with self._meta_conn() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS career_agent_runs (
                    run_id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    status TEXT NOT NULL,
                    stop_reason TEXT NOT NULL DEFAULT '',
                    final_answer TEXT NOT NULL DEFAULT '',
                    pending_approval_id TEXT,
                    pending_user_prompt TEXT,
                    model_mode TEXT NOT NULL DEFAULT 'configured',
                    turns_used INTEGER NOT NULL DEFAULT 0,
                    tool_calls_used INTEGER NOT NULL DEFAULT 0,
                    artifacts_json TEXT NOT NULL DEFAULT '[]',
                    verification_errors_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )"""
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS career_agent_runs_owner ON career_agent_runs(owner, updated_at DESC)"
            )

    def workspace_for(self, owner: str, run_id: str) -> Path:
        root = (self.base_dir / "workspaces" / _owner_slug(owner) / run_id).resolve()
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _resolve_model(self, override_model: ChatModel | None = None) -> tuple[ChatModel | None, str]:
        if override_model is not None:
            return override_model, "injected"
        if self.model_factory is not None:
            model = self.model_factory()
            return (model, "factory") if model is not None else (None, "unconfigured")
        base_url, api_key, model_name = llm_env.chat_runtime()
        if not (base_url and api_key and model_name):
            return None, "unconfigured"
        from openai import OpenAI

        client = OpenAI(base_url=base_url, api_key=api_key, timeout=60.0)
        return (
            OpenAIChatModelAdapter(client, model_name, feature="career_agent"),
            f"openai:{model_name}",
        )

    def build_harness(
        self,
        *,
        owner: str,
        model: ChatModel,
        run_id: str | None = None,
        budget: RunBudget | None = None,
        job_searcher: JobSearcher | None = None,
        resume_provider: ResumeProvider | None = None,
        user_texts: tuple[str, ...] = (),
    ) -> AgentHarness:
        rid = run_id or short_id("cagent")
        ws = self.workspace_for(owner, rid)
        fence = WorkspaceFence(workspace_root=ws, owner=owner)
        registry = ToolRegistry(fence=fence)
        artifacts = ArtifactStore(ws / "artifacts", owner=owner)
        register_career_agent_tools(
            registry,
            owner=owner,
            artifacts=artifacts,
            fence=fence,
            job_searcher=job_searcher or self.job_searcher,
            resume_provider=resume_provider or self.resume_provider,
            user_texts=user_texts,
        )
        harness = AgentHarness(
            model=model,
            system_prompt=CAREER_AGENT_SYSTEM_PROMPT,
            workspace_dir=ws,
            owner=owner,
            registry=registry,
            fence=fence,
            budget=budget or RunBudget(max_turns=12, max_tool_calls=24),
            enable_todo=False,
            enable_tasks=False,
            enable_background=False,
            enable_subagent=False,
            enable_compaction=True,
            outcome_verifier=career_agent_outcome_verifier,
            checkpoint_store=self.checkpoints,
            run_id=rid,
        )
        # Ensure tool handlers share the exact ArtifactStore instance on the harness.
        harness.artifacts = artifacts
        return harness

    def _upsert_run_meta(
        self,
        *,
        run_id: str,
        owner: str,
        goal: str,
        status: str,
        stop_reason: str = "",
        final_answer: str = "",
        pending_approval_id: str | None = None,
        pending_user_prompt: str | None = None,
        model_mode: str = "configured",
        turns_used: int = 0,
        tool_calls_used: int = 0,
        artifacts: list[dict[str, Any]] | None = None,
        verification_errors: list[str] | None = None,
    ) -> None:
        now_ts = time.time()
        with self._meta_conn() as conn:
            conn.execute(
                """INSERT INTO career_agent_runs
                   (run_id, owner, goal, status, stop_reason, final_answer,
                    pending_approval_id, pending_user_prompt, model_mode,
                    turns_used, tool_calls_used, artifacts_json, verification_errors_json,
                    created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(run_id) DO UPDATE SET
                     status=excluded.status,
                     stop_reason=excluded.stop_reason,
                     final_answer=excluded.final_answer,
                     pending_approval_id=excluded.pending_approval_id,
                     pending_user_prompt=excluded.pending_user_prompt,
                     model_mode=excluded.model_mode,
                     turns_used=excluded.turns_used,
                     tool_calls_used=excluded.tool_calls_used,
                     artifacts_json=excluded.artifacts_json,
                     verification_errors_json=excluded.verification_errors_json,
                     updated_at=excluded.updated_at""",
                (
                    run_id,
                    owner,
                    goal,
                    status,
                    stop_reason,
                    final_answer,
                    pending_approval_id,
                    pending_user_prompt,
                    model_mode,
                    int(turns_used),
                    int(tool_calls_used),
                    json.dumps(artifacts or [], ensure_ascii=False),
                    json.dumps(verification_errors or [], ensure_ascii=False),
                    now_ts,
                    now_ts,
                ),
            )

    def _require_owner_row(self, owner: str, run_id: str) -> dict[str, Any]:
        with self._meta_conn() as conn:
            row = conn.execute("SELECT * FROM career_agent_runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None or row["owner"] != owner:
            raise AgentAccessError("任务不存在或无权访问。", status_code=404)
        return dict(row)

    def _serialize_result(
        self,
        *,
        owner: str,
        goal: str,
        result: RunResult,
        model_mode: str,
        pending_approval: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        artifact_list = [ref.model_dump(mode="json") for ref in result.artifacts]
        event_list = [ev.model_dump(mode="json") for ev in result.events]
        self._upsert_run_meta(
            run_id=result.run_id,
            owner=owner,
            goal=goal,
            status=result.status,
            stop_reason=result.stop_reason,
            final_answer=result.final_answer,
            pending_approval_id=result.pending_approval_id,
            pending_user_prompt=result.pending_user_prompt,
            model_mode=model_mode,
            turns_used=result.turns_used,
            tool_calls_used=result.tool_calls_used,
            artifacts=artifact_list,
            verification_errors=result.verification_errors,
        )
        return {
            "run_id": result.run_id,
            "owner": owner,
            "goal": goal,
            "status": result.status,
            "stop_reason": result.stop_reason,
            "final_answer": result.final_answer,
            "model_mode": model_mode,
            "turns_used": result.turns_used,
            "tool_calls_used": result.tool_calls_used,
            "pending_approval_id": result.pending_approval_id,
            "pending_approval": pending_approval,
            "pending_user_prompt": result.pending_user_prompt,
            "artifacts": artifact_list,
            "events": event_list,
            "verification_errors": result.verification_errors,
        }

    def start_run(
        self,
        owner: str,
        goal: str,
        *,
        budget: RunBudget | None = None,
        model: ChatModel | None = None,
        job_searcher: JobSearcher | None = None,
        resume_provider: ResumeProvider | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        rid = run_id or short_id("cagent")
        resolved_model, model_mode = self._resolve_model(model)
        if resolved_model is None:
            message = "当前未配置对话模型，职业规划智能体已诚实停止；请在系统设置中配置模型后再运行，或使用基础规则探索。"
            self._upsert_run_meta(
                run_id=rid,
                owner=owner,
                goal=goal,
                status="blocked",
                stop_reason="model_not_configured",
                final_answer=message,
                model_mode="unconfigured",
            )
            return {
                "run_id": rid,
                "owner": owner,
                "goal": goal,
                "status": "blocked",
                "stop_reason": "model_not_configured",
                "final_answer": message,
                "model_mode": "unconfigured",
                "turns_used": 0,
                "tool_calls_used": 0,
                "pending_approval_id": None,
                "pending_approval": None,
                "pending_user_prompt": None,
                "artifacts": [],
                "events": [],
                "verification_errors": [],
            }

        harness = self.build_harness(
            owner=owner,
            model=resolved_model,
            run_id=rid,
            budget=budget,
            job_searcher=job_searcher,
            resume_provider=resume_provider,
            user_texts=(goal,),
        )
        try:
            result = harness.run(goal)
        except Exception as exc:
            err_msg = f"模型调用失败（{type(exc).__name__}），已停止本次运行并保留检查点，请检查模型配置后重试。"
            harness.save_checkpoint(status="failed")
            self._upsert_run_meta(
                run_id=rid,
                owner=owner,
                goal=goal,
                status="failed",
                stop_reason=f"model_error:{type(exc).__name__}",
                final_answer=err_msg,
                model_mode=model_mode,
                turns_used=harness.turns_used,
                tool_calls_used=harness.tool_calls_used,
                artifacts=[ref.model_dump(mode="json") for ref in harness.artifacts.list_refs()],
            )
            return {
                "run_id": rid,
                "owner": owner,
                "goal": goal,
                "status": "failed",
                "stop_reason": f"model_error:{type(exc).__name__}",
                "final_answer": err_msg,
                "model_mode": model_mode,
                "turns_used": harness.turns_used,
                "tool_calls_used": harness.tool_calls_used,
                "pending_approval_id": None,
                "pending_approval": None,
                "pending_user_prompt": None,
                "artifacts": [ref.model_dump(mode="json") for ref in harness.artifacts.list_refs()],
                "events": [ev.model_dump(mode="json") for ev in harness.events],
                "verification_errors": [],
            }

        pending_approval = (
            harness.approvals.get(result.pending_approval_id).model_dump(mode="json")
            if result.pending_approval_id and harness.approvals.get(result.pending_approval_id)
            else None
        )
        return self._serialize_result(
            owner=owner,
            goal=goal,
            result=result,
            model_mode=model_mode,
            pending_approval=pending_approval,
        )

    def get_run(self, owner: str, run_id: str) -> dict[str, Any]:
        row = self._require_owner_row(owner, run_id)
        snap = self.checkpoints.load(run_id)
        if snap.values and snap.values.get("owner") and snap.values.get("owner") != owner:
            raise AgentAccessError("任务不存在或无权访问。", status_code=404)
        return {
            "run_id": row["run_id"],
            "owner": row["owner"],
            "goal": row["goal"],
            "status": row["status"],
            "stop_reason": row["stop_reason"],
            "final_answer": row["final_answer"],
            "model_mode": row["model_mode"],
            "turns_used": row["turns_used"],
            "tool_calls_used": row["tool_calls_used"],
            "pending_approval_id": row["pending_approval_id"],
            "pending_approval": snap.review,
            "pending_user_prompt": row["pending_user_prompt"],
            "artifacts": json.loads(row["artifacts_json"] or "[]"),
            "events": list(snap.events or []),
            "verification_errors": json.loads(row["verification_errors_json"] or "[]"),
        }

    def get_artifact(self, owner: str, run_id: str, artifact_id: str) -> dict[str, Any]:
        self._require_owner_row(owner, run_id)
        artifacts = ArtifactStore(self.workspace_for(owner, run_id) / "artifacts", owner=owner)
        ref = artifacts.get_ref(artifact_id)
        if not ref:
            raise AgentAccessError("找不到这项任务的产物。")
        try:
            content = artifacts.read(artifact_id)
        except (KeyError, OSError, ValueError) as exc:
            raise AgentAccessError("任务产物已不可用。") from exc
        return {"id": artifact_id, "kind": ref.kind, "summary": ref.summary, "content": content}

    def list_runs(self, owner: str, limit: int = 20) -> list[dict[str, Any]]:
        with self._meta_conn() as conn:
            rows = conn.execute(
                """SELECT run_id, owner, goal, status, stop_reason, turns_used, tool_calls_used,
                          pending_approval_id, pending_user_prompt, created_at, updated_at
                   FROM career_agent_runs
                   WHERE owner=?
                   ORDER BY updated_at DESC
                   LIMIT ?""",
                (owner, max(1, min(int(limit), 100))),
            ).fetchall()
        return [dict(r) for r in rows]

    def _user_texts(self, row, latest: str = "") -> tuple[str, ...]:
        snapshot = self.checkpoints.load(row["run_id"])
        prior_inputs = [
            str(event.get("detail", {}).get("input") or "")
            for event in snapshot.events or [] if event.get("kind") == "user_input_received"
        ]
        return (row["goal"], *prior_inputs, latest)

    def submit_user_input(
        self,
        owner: str,
        run_id: str,
        user_input: str,
        *,
        extra_context: dict[str, Any] | None = None,
        model: ChatModel | None = None,
        job_searcher: JobSearcher | None = None,
        resume_provider: ResumeProvider | None = None,
    ) -> dict[str, Any]:
        row = self._require_owner_row(owner, run_id)
        if row["status"] != "waiting_user_input":
            raise AgentStateError(f"当前任务状态为 {row['status']}，未处于等待用户输入状态。")
        resolved_model, model_mode = self._resolve_model(model)
        if resolved_model is None:
            raise AgentStateError("当前未配置对话模型，无法恢复运行。", status_code=503)
        try:
            harness = self.build_harness(
                owner=owner,
                model=resolved_model,
                run_id=run_id,
                job_searcher=job_searcher,
                resume_provider=resume_provider,
                user_texts=self._user_texts(row, user_input),
            )
            result = harness.resume_user_input(user_input, extra_context=extra_context)
        except FenceViolationError as exc:
            raise AgentAccessError(str(exc), status_code=403) from exc
        except ValueError as exc:
            raise AgentStateError(str(exc), status_code=409) from exc
        except Exception as exc:
            err_msg = f"恢复运行失败（{type(exc).__name__}），请稍后重试。"
            self._upsert_run_meta(
                run_id=run_id,
                owner=owner,
                goal=row["goal"],
                status="failed",
                stop_reason=f"model_error:{type(exc).__name__}",
                final_answer=err_msg,
                model_mode=model_mode,
            )
            return self.get_run(owner, run_id)

        pending_approval = (
            harness.approvals.get(result.pending_approval_id).model_dump(mode="json")
            if result.pending_approval_id and harness.approvals.get(result.pending_approval_id)
            else None
        )
        return self._serialize_result(
            owner=owner,
            goal=row["goal"],
            result=result,
            model_mode=model_mode,
            pending_approval=pending_approval,
        )

    def resolve_approval(
        self,
        owner: str,
        run_id: str,
        approval_id: str,
        *,
        decision: Literal["approved", "edited", "rejected"],
        edited_arguments: dict[str, Any] | None = None,
        note: str = "",
        model: ChatModel | None = None,
        job_searcher: JobSearcher | None = None,
        resume_provider: ResumeProvider | None = None,
    ) -> dict[str, Any]:
        row = self._require_owner_row(owner, run_id)
        if row["status"] != "waiting_approval":
            raise AgentStateError(f"当前任务状态为 {row['status']}，未处于等待审批状态。")
        if row["pending_approval_id"] != approval_id:
            raise AgentStateError(f"审批 ID '{approval_id}' 与当前待审批项不匹配。", status_code=404)
        resolved_model, model_mode = self._resolve_model(model)
        if resolved_model is None:
            raise AgentStateError("当前未配置对话模型，无法恢复运行。", status_code=503)
        try:
            harness = self.build_harness(
                owner=owner,
                model=resolved_model,
                run_id=run_id,
                job_searcher=job_searcher,
                resume_provider=resume_provider,
                user_texts=self._user_texts(row),
            )
            result = harness.resume_approval(
                approval_id,
                decision=decision,
                edited_arguments=edited_arguments,
                note=note,
            )
        except FenceViolationError as exc:
            raise AgentAccessError(str(exc), status_code=403) from exc
        except (KeyError, ValueError) as exc:
            raise AgentStateError(str(exc), status_code=409) from exc
        except Exception as exc:
            err_msg = f"审批恢复执行失败（{type(exc).__name__}）。"
            self._upsert_run_meta(
                run_id=run_id,
                owner=owner,
                goal=row["goal"],
                status="failed",
                stop_reason=f"model_error:{type(exc).__name__}",
                final_answer=err_msg,
                model_mode=model_mode,
            )
            return self.get_run(owner, run_id)

        pending_approval = (
            harness.approvals.get(result.pending_approval_id).model_dump(mode="json")
            if result.pending_approval_id and harness.approvals.get(result.pending_approval_id)
            else None
        )
        return self._serialize_result(
            owner=owner,
            goal=row["goal"],
            result=result,
            model_mode=model_mode,
            pending_approval=pending_approval,
        )

    def cancel_run(self, owner: str, run_id: str) -> dict[str, Any]:
        row = self._require_owner_row(owner, run_id)
        if row["status"] in {"succeeded", "cancelled"}:
            return self.get_run(owner, run_id)
        snap = self.checkpoints.load(run_id)
        if snap.checkpoint_id:
            values = dict(snap.values or {})
            values["cancelled"] = True
            values["status"] = "cancelled"
            values["pending_approval_id"] = None
            values["waiting_user_input"] = False
            values["pending_user_prompt"] = None
            events = list(snap.events or [])
            events.append(
                {
                    "seq": len(events) + 1,
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "kind": "run_cancelled",
                    "turn": int(values.get("turns_used") or 0),
                    "detail": {"reason": "cancelled_by_user"},
                }
            )
            self.checkpoints.save(
                run_id,
                status="cancelled",
                next_steps=(),
                values=values,
                review=None,
                errors=[],
                events=events,
            )
        self._upsert_run_meta(
            run_id=run_id,
            owner=owner,
            goal=row["goal"],
            status="cancelled",
            stop_reason="cancelled_by_user",
            final_answer=row["final_answer"],
            pending_approval_id=None,
            pending_user_prompt=None,
            model_mode=row["model_mode"],
            turns_used=row["turns_used"],
            tool_calls_used=row["tool_calls_used"],
            artifacts=json.loads(row["artifacts_json"] or "[]"),
            verification_errors=json.loads(row["verification_errors_json"] or "[]"),
        )
        return self.get_run(owner, run_id)
