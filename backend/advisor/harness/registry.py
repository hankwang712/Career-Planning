"""Typed Tool Registry and Security Fence."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import inspect
import json
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, ValidationError

from .schemas import Observation, RiskLevel


class RetryableToolError(RuntimeError):
    """Transient failure (timeout, network jitter, bad query) the agent may recover from."""


class FatalToolError(RuntimeError):
    """Non-retryable permission, fence, or invariant violation."""


class FenceViolationError(FatalToolError):
    """Raised when a tool call tries to escape workspace/owner/target boundaries."""


@dataclass
class ToolSpec:
    name: str
    description: str
    handler: Callable[..., Observation | dict[str, Any]]
    input_model: type[BaseModel] | None = None
    risk_level: RiskLevel = "readonly"
    idempotent: bool = False
    when_to_use: str = ""
    when_not_to_use: str = ""
    allowed_in_subagent: bool = True
    rule_version: str | None = None
    json_schema: dict[str, Any] = field(default_factory=dict)

    def schema_for_llm(self) -> dict[str, Any]:
        params = (
            self.input_model.model_json_schema()
            if self.input_model is not None
            else (self.json_schema or {"type": "object", "properties": {}})
        )
        desc = self.description
        if self.when_to_use:
            desc += f" Use when: {self.when_to_use}."
        if self.when_not_to_use:
            desc += f" Do NOT use when: {self.when_not_to_use}."
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": desc,
                "parameters": params,
            },
        }


class WorkspaceFence:
    """Enforces path, owner, and allowed-target boundaries for every tool call."""

    def __init__(
        self,
        *,
        workspace_root: str | Path | None = None,
        owner: str = "default",
        allowed_targets: set[str] | None = None,
    ):
        self.workspace_root = Path(workspace_root).resolve() if workspace_root else None
        self.owner = owner
        self.allowed_targets = set(allowed_targets) if allowed_targets is not None else None

    def check_path(self, raw_path: str | Path) -> Path:
        if self.workspace_root is None:
            raise FenceViolationError("Workspace root is not configured; filesystem access denied.")
        candidate = Path(raw_path)
        resolved = (self.workspace_root / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()
        if resolved != self.workspace_root and self.workspace_root not in resolved.parents:
            raise FenceViolationError(f"Path '{raw_path}' escapes workspace boundary '{self.workspace_root}'.")
        return resolved

    def check_owner(self, requested_owner: str | None) -> None:
        if requested_owner and requested_owner != self.owner:
            raise FenceViolationError(f"Cross-owner access denied: requested '{requested_owner}', active '{self.owner}'.")

    def check_target(self, target_id: str | None) -> None:
        if self.allowed_targets is not None and target_id and target_id not in self.allowed_targets:
            raise FenceViolationError(f"Target '{target_id}' is outside authorized report targets.")


class ToolRegistry:
    """Central toolbox: adding tools never modifies the core agent loop."""

    def __init__(
        self,
        *,
        fence: WorkspaceFence | None = None,
        input_version: str = "v1",
        rule_version: str = "v1",
    ):
        self.fence = fence or WorkspaceFence()
        self.input_version = input_version
        self.rule_version = rule_version
        self._tools: dict[str, ToolSpec] = {}
        self._idempotency_cache: dict[str, Observation] = {}
        self._idempotency_meta: dict[str, dict[str, str]] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"Tool already registered: {spec.name}")
        if spec.risk_level == "forbidden":
            raise ValueError(f"Refusing to register forbidden tool: {spec.name}")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools)

    def llm_definitions(self) -> list[dict[str, Any]]:
        return [spec.schema_for_llm() for spec in self._tools.values()]

    def clone_for_subagent(self, *, exclude: set[str] | None = None) -> ToolRegistry:
        """Create an isolated subagent toolbox stripping disallowed tools (e.g. spawn_subagent)."""
        blocked = set(exclude or set())
        child = ToolRegistry(
            fence=self.fence,
            input_version=self.input_version,
            rule_version=self.rule_version,
        )
        for name, spec in self._tools.items():
            if name in blocked or not spec.allowed_in_subagent:
                continue
            child.register(spec)
        return child

    def _resolve_versions(
        self,
        name: str,
        args: dict[str, Any],
        *,
        input_version: str | None = None,
        rule_version: str | None = None,
    ) -> tuple[str, str]:
        spec = self._tools.get(name)
        iv = str(input_version if input_version is not None else (args.get("input_version") or self.input_version))
        rv = str(
            rule_version
            if rule_version is not None
            else (spec.rule_version if (spec is not None and spec.rule_version is not None) else self.rule_version)
        )
        return iv, rv

    def _cache_key(
        self,
        name: str,
        args: dict[str, Any],
        *,
        input_version: str | None = None,
        rule_version: str | None = None,
    ) -> str:
        iv, rv = self._resolve_versions(name, args, input_version=input_version, rule_version=rule_version)
        args_hash = hashlib.sha256(
            json.dumps(args, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        raw = json.dumps(
            {
                "owner": self.fence.owner,
                "tool_name": name,
                "args_hash": args_hash,
                "input_version": iv,
                "rule_version": rv,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def invalidate_cache(
        self,
        *,
        owner: str | None = None,
        tool_name: str | None = None,
        input_version: str | None = None,
        rule_version: str | None = None,
    ) -> int:
        """Invalidate cached idempotent results matching the given scope filters (all if omitted)."""
        if owner is None and tool_name is None and input_version is None and rule_version is None:
            removed = len(self._idempotency_cache)
            self._idempotency_cache.clear()
            self._idempotency_meta.clear()
            return removed
        to_delete: list[str] = []
        for key in list(self._idempotency_cache):
            meta = self._idempotency_meta.get(key, {"owner": self.fence.owner})
            if owner is not None and meta.get("owner") != owner:
                continue
            if tool_name is not None and meta.get("tool_name") != tool_name:
                continue
            if input_version is not None and meta.get("input_version") != input_version:
                continue
            if rule_version is not None and meta.get("rule_version") != rule_version:
                continue
            to_delete.append(key)
        for key in to_delete:
            self._idempotency_cache.pop(key, None)
            self._idempotency_meta.pop(key, None)
        return len(to_delete)

    def export_cache(self) -> dict[str, Any]:
        """Serialize owner-scoped idempotency records for durable checkpoint persistence."""
        exported: dict[str, Any] = {}
        for key, obs in self._idempotency_cache.items():
            meta = dict(self._idempotency_meta.get(key, {"owner": self.fence.owner}))
            if meta.get("owner", self.fence.owner) != self.fence.owner:
                continue
            exported[key] = {
                "meta": meta,
                "observation": obs.model_dump(mode="json"),
            }
        return exported

    def import_cache(self, data: dict[str, Any] | None) -> int:
        """Restore idempotency records strictly scoped to this registry's fence.owner."""
        if not isinstance(data, dict):
            return 0
        imported = 0
        for key, entry in data.items():
            if not isinstance(entry, dict):
                continue
            meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
            if meta.get("owner") != self.fence.owner:
                continue
            obs_payload = entry.get("observation")
            if not isinstance(obs_payload, dict):
                continue
            try:
                obs = Observation.model_validate(obs_payload)
            except ValidationError:
                continue
            self._idempotency_cache[str(key)] = obs
            self._idempotency_meta[str(key)] = {str(k): str(v) for k, v in meta.items()}
            imported += 1
        return imported

    def execute(self, name: str, arguments: dict[str, Any] | None = None) -> Observation:
        spec = self._tools.get(name)
        if spec is None:
            return Observation(
                ok=False,
                status="fatal_error",
                summary=f"Tool '{name}' is not registered in the toolbox.",
                error=f"unregistered_tool:{name}",
            )

        args = dict(arguments or {})
        if "owner" in args:
            try:
                self.fence.check_owner(args.get("owner"))
            except FenceViolationError as exc:
                return Observation(ok=False, status="fatal_error", summary=str(exc), error=f"fence_violation:{exc}")
        if "path" in args and isinstance(args["path"], str):
            try:
                self.fence.check_path(args["path"])
            except FenceViolationError as exc:
                return Observation(ok=False, status="fatal_error", summary=str(exc), error=f"fence_violation:{exc}")

        if spec.input_model is not None:
            try:
                validated = spec.input_model.model_validate(args)
                call_args = validated.model_dump()
            except ValidationError as exc:
                detail = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:4])
                return Observation(
                    ok=False,
                    status="retryable_error",
                    summary=f"Invalid arguments for '{name}': {detail}",
                    error=f"validation_error:{detail}",
                )
        else:
            call_args = args

        cache_key = self._cache_key(name, call_args) if spec.idempotent else None
        if cache_key and cache_key in self._idempotency_cache:
            cached = self._idempotency_cache[cache_key].model_copy(deep=True)
            cached.warnings = [*cached.warnings, "reused_idempotent_result"]
            return cached

        try:
            raw = spec.handler(**call_args)
            obs = raw if isinstance(raw, Observation) else Observation(
                ok=True,
                status="ok",
                summary=str(raw.get("summary") or f"Tool '{name}' completed."),
                data=raw if isinstance(raw, dict) else {"value": raw},
            )
        except FenceViolationError as exc:
            return Observation(ok=False, status="fatal_error", summary=str(exc), error=f"fence_violation:{exc}")
        except RetryableToolError as exc:
            return Observation(ok=False, status="retryable_error", summary=str(exc), error=f"retryable_error:{exc}")
        except FatalToolError as exc:
            return Observation(ok=False, status="fatal_error", summary=str(exc), error=f"fatal_error:{exc}")
        except Exception as exc:
            return Observation(
                ok=False,
                status="retryable_error",
                summary=f"Tool '{name}' raised {type(exc).__name__}: {exc}",
                error=f"tool_exception:{type(exc).__name__}",
            )

        if cache_key and obs.ok and obs.status == "ok":
            iv, rv = self._resolve_versions(name, call_args)
            self._idempotency_cache[cache_key] = obs.model_copy(deep=True)
            self._idempotency_meta[cache_key] = {
                "owner": self.fence.owner,
                "tool_name": name,
                "input_version": iv,
                "rule_version": rv,
            }
        return obs

    async def aexecute(self, name: str, arguments: dict[str, Any] | None = None) -> Observation:
        """Async counterpart to execute() supporting both sync and async tool handlers."""
        spec = self._tools.get(name)
        if spec is None:
            return Observation(
                ok=False,
                status="fatal_error",
                summary=f"Tool '{name}' is not registered in the toolbox.",
                error=f"unregistered_tool:{name}",
            )

        args = dict(arguments or {})
        if "owner" in args:
            try:
                self.fence.check_owner(args.get("owner"))
            except FenceViolationError as exc:
                return Observation(ok=False, status="fatal_error", summary=str(exc), error=f"fence_violation:{exc}")
        if "path" in args and isinstance(args["path"], str):
            try:
                self.fence.check_path(args["path"])
            except FenceViolationError as exc:
                return Observation(ok=False, status="fatal_error", summary=str(exc), error=f"fence_violation:{exc}")

        if spec.input_model is not None:
            try:
                validated = spec.input_model.model_validate(args)
                call_args = validated.model_dump()
            except ValidationError as exc:
                detail = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:4])
                return Observation(
                    ok=False,
                    status="retryable_error",
                    summary=f"Invalid arguments for '{name}': {detail}",
                    error=f"validation_error:{detail}",
                )
        else:
            call_args = args

        cache_key = self._cache_key(name, call_args) if spec.idempotent else None
        if cache_key and cache_key in self._idempotency_cache:
            cached = self._idempotency_cache[cache_key].model_copy(deep=True)
            cached.warnings = [*cached.warnings, "reused_idempotent_result"]
            return cached

        try:
            raw = spec.handler(**call_args)
            if inspect.isawaitable(raw):
                raw = await raw
            obs = raw if isinstance(raw, Observation) else Observation(
                ok=True,
                status="ok",
                summary=str(raw.get("summary") or f"Tool '{name}' completed."),
                data=raw if isinstance(raw, dict) else {"value": raw},
            )
        except FenceViolationError as exc:
            return Observation(ok=False, status="fatal_error", summary=str(exc), error=f"fence_violation:{exc}")
        except RetryableToolError as exc:
            return Observation(ok=False, status="retryable_error", summary=str(exc), error=f"retryable_error:{exc}")
        except FatalToolError as exc:
            return Observation(ok=False, status="fatal_error", summary=str(exc), error=f"fatal_error:{exc}")
        except Exception as exc:
            return Observation(
                ok=False,
                status="retryable_error",
                summary=f"Tool '{name}' raised {type(exc).__name__}: {exc}",
                error=f"tool_exception:{type(exc).__name__}",
            )

        if cache_key and obs.ok and obs.status == "ok":
            iv, rv = self._resolve_versions(name, call_args)
            self._idempotency_cache[cache_key] = obs.model_copy(deep=True)
            self._idempotency_meta[cache_key] = {
                "owner": self.fence.owner,
                "tool_name": name,
                "input_version": iv,
                "rule_version": rv,
            }
        return obs
