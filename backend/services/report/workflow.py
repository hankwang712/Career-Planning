import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
import re
import sys
import threading
import time
from weakref import WeakValueDictionary

from ..paths import APP_DATA_DIR, PROJECT_ROOT
from .provenance import capture_provenance, freeze_profile, execution_context
from .review import REVIEW_POLICY, build_review_ui

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class ReportNeedsInput(Exception):
    pass


_locks = WeakValueDictionary()
_locks_guard = threading.Lock()


def _thread_id(username, report_id):
    if not re.fullmatch(r"report-[a-f0-9]{12}", report_id):
        raise ValueError("报告编号格式不正确")
    return sha256(username.encode("utf-8")).hexdigest() + ":" + report_id


def _lock_for(thread_id):
    with _locks_guard:
        lock = _locks.get(thread_id)
        if lock is None:
            lock = threading.Lock()
            _locks[thread_id] = lock
        return lock


@asynccontextmanager
async def _graph(runtime=None, stage_callback=None, agent_status_callback=None, *, operation_store=None, loop_callback=None):
    from openai import DefaultAsyncHttpxClient, DefaultHttpxClient
    from backend.advisor.harness import SqliteCheckpointStore, build_report_harness
    from backend.advisor.agents import CareerDecisionAgent, RecruitmentSearchAgent, ResumeAnalysisAgent
    from backend.advisor.agents.job import JobAnalysisAgent
    from backend.advisor.agents.job_constraints import JobConstraintsAgent
    from .planning import ReportActionPlanningAgent

    def model_provider():
        from langchain_core.callbacks import BaseCallbackHandler
        from langchain_openai import ChatOpenAI
        config = runtime or {}
        if not all(config.get(key) for key in ("base_url", "api_key", "model")):
            raise ValueError("请先配置主系统的对话模型")

        class _AuditHandler(BaseCallbackHandler):
            def __init__(self, model_name):
                self._model = model_name
                self._t0 = {}

            def on_llm_start(self, serialized, prompts, *, run_id=None, **kwargs):
                self._t0[run_id] = time.perf_counter()

            def on_llm_end(self, response, *, run_id=None, **kwargs):
                t0 = self._t0.pop(run_id, None)
                latency = (time.perf_counter() - t0) * 1000.0 if t0 else 0.0
                usage = (getattr(response, "llm_output", None) or {}).get("token_usage") or {}
                p_tok = usage.get("prompt_tokens", 0)
                c_tok = usage.get("completion_tokens", 0)
                t_tok = usage.get("total_tokens", 0)
                if not t_tok and getattr(response, "generations", None):
                    for gen_list in response.generations:
                        for gen in gen_list:
                            meta = getattr(getattr(gen, "message", None), "usage_metadata", None) or {}
                            p_tok += int(meta.get("input_tokens") or 0)
                            c_tok += int(meta.get("output_tokens") or 0)
                            t_tok += int(meta.get("total_tokens") or 0)
                try:
                    from services import llm_audit
                    llm_audit.record_usage(
                        self._model, prompt_tokens=p_tok, completion_tokens=c_tok,
                        total_tokens=t_tok, latency_ms=latency, ok=True, feature="career_report",
                    )
                except Exception:
                    pass

            def on_llm_error(self, error, *, run_id=None, **kwargs):
                t0 = self._t0.pop(run_id, None)
                latency = (time.perf_counter() - t0) * 1000.0 if t0 else 0.0
                try:
                    from services import llm_audit
                    llm_audit.record_usage(
                        self._model, latency_ms=latency, ok=False,
                        error_type=type(error).__name__, feature="career_report",
                    )
                except Exception:
                    pass

        from urllib.parse import urlsplit
        options = {}
        if (urlsplit(config["base_url"]).hostname or "").endswith(".deepseek.com") or urlsplit(config["base_url"]).hostname == "deepseek.com":
            # 与独立报告脚本保持一致；兼容接口需要原始 max_tokens 字段，
            # 顶层参数会被 ChatOpenAI 改写为 max_completion_tokens。
            options["extra_body"] = {"thinking": {"type": "disabled"}, "max_tokens": 16384}
        return ChatOpenAI(base_url=config["base_url"], api_key=config["api_key"], model=config["model"],
                          temperature=0, timeout=180, max_retries=1, http_client=sync_client,
                          callbacks=[_AuditHandler(config["model"])],
                          # Own clients preserve the SDK's default system/environment proxy handling.
                          http_async_client=async_client, http_socket_options=(), **options)

    classes = {"job_constraints": JobConstraintsAgent, "resume_analysis": ResumeAnalysisAgent, "job_analysis": JobAnalysisAgent,
               "recruitment_search": RecruitmentSearchAgent, "career_decision": CareerDecisionAgent}

    def agent_factory(name):
        if name == "action_planning":
            return ReportActionPlanningAgent(model_provider(), stage_callback=stage_callback,
                                             resume_planning=bool(runtime and runtime.get("continuation") is not None))
        agent = classes[name](model_provider())
        if name == "career_decision":
            agent.system_prompt += "\n" + REVIEW_POLICY
        return agent

    APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
    # Flask 每次恢复都有独立的 asyncio.run；连接不得从已关闭的 loop 缓存中复用。
    with DefaultHttpxClient() as sync_client:
        async with DefaultAsyncHttpxClient() as async_client:
            saver = SqliteCheckpointStore(APP_DATA_DIR / "agent_checkpoints.sqlite3")
            yield build_report_harness(
                model_provider,
                checkpointer=saver,
                stage_callback=stage_callback,
                agent_factory=agent_factory,
                agent_status_callback=agent_status_callback,
                loop_callback=loop_callback,
                operation_store=operation_store,
                operation_context=execution_context(runtime) if operation_store is not None else None,
            )


def _snapshot(snapshot):
    from backend.advisor.report_collaboration import collaboration_summary

    review = getattr(snapshot, "review", None)
    errors = list(getattr(snapshot, "errors", []) or [])
    return {
        "checkpoint_id": (snapshot.config or {}).get("configurable", {}).get("checkpoint_id", ""),
        "next": list(snapshot.next), "review": review,
        "results": snapshot.values.get("results", {}),
        "errors": errors,
        "complete": bool(snapshot.values) and not snapshot.next,
        "provenance": snapshot.values.get("provenance", {}),
        "collaboration": collaboration_summary(snapshot.values),
        "loops": list(snapshot.values.get("loops") or []),
        "review_auto_skipped": snapshot.values.get("review_auto_skipped"),
        "review_ui": build_review_ui(review, snapshot.values.get("input"),
                                    snapshot.values.get("profile_snapshot")),
    }


async def _read(username, report_id):
    async with _graph() as graph:
        return _snapshot(await graph.aget_state({"configurable": {"thread_id": _thread_id(username, report_id)}}))


def read_report_workflow(username, report_id):
    return asyncio.run(_read(username, report_id))


def validate_report_request(payload, raw_resume="", *, file_path=""):
    from backend.advisor.harness.report_runner import ReportInput
    supplied = dict(payload)
    # Resume text and file paths come from the account's server-side resume source.
    supplied["raw_resume"] = "" if file_path else raw_resume
    schema = ReportInput
    if file_path:
        from pydantic import create_model
        schema = create_model("UploadedReportInput", __base__=ReportInput, raw_resume=(str, ""))
    validated = schema.model_validate(supplied).model_dump(mode="json")
    if file_path:
        validated["file_path"] = str(file_path)
    return validated


def validate_report_continuation(payload, snapshot):
    from backend.advisor.harness.report_runner import validate_review
    if not snapshot["checkpoint_id"]:
        raise ValueError("没有找到此账户的报告工作流")
    if snapshot["complete"]:
        if payload:
            raise ValueError("此报告已经生成，请重新启动新的报告")
        return None
    if snapshot["review"]:
        return validate_review(payload, snapshot["review"])
    if payload:
        raise ValueError("当前应重试失败步骤，不接受补充回答")
    return None


async def _execute(username, report_id, inputs, runtime, callback, profile=None, agent_status_callback=None, *, operation_store=None, loop_callback=None):
    from backend.advisor.harness.report_runner import ReviewResume

    document_metadata = None
    if runtime.get("continuation") is None and inputs.get("file_path"):
        from backend.advisor.tools.document import read_document
        if callback:
            callback("resume_analysis", "简历分析", "正在使用文档工具读取上传的简历")
        if agent_status_callback:
            agent_status_callback("resume_analysis", "active", "正在读取上传的简历文档")
        supplied = dict(inputs)
        file_path = supplied.pop("file_path")
        if runtime.get("document_cache") is not None:
            document = await asyncio.to_thread(runtime["document_cache"].read, username, {"path": file_path})
        else:
            document = await read_document.ainvoke({"file_path": file_path, "max_pages": 20})
        markdown = str(document.get("markdown") or "").strip()
        if document.get("status") not in {"ok", "partial"} or not markdown:
            raise ValueError(document.get("error") or "简历文档读取失败，请检查上传文件后重试")
        inputs = validate_report_request(supplied, markdown)
        document_metadata = {key: document[key] for key in ("status", "warnings", "processed_pages", "total_pages") if key in document}

    config = {"configurable": {"thread_id": _thread_id(username, report_id)},
              "metadata": {"username": username}, "recursion_limit": 100}
    activity_options = {"agent_status_callback": agent_status_callback} if agent_status_callback else {}
    if loop_callback is not None:
        activity_options["loop_callback"] = loop_callback
    async with _graph(runtime, callback, operation_store=operation_store, **activity_options) as graph:
        continuation = runtime.get("continuation")
        if continuation is not None:
            current = _snapshot(await graph.aget_state(config))
            if current["checkpoint_id"] != continuation["checkpoint_id"]:
                raise ValueError("工作流已有更新，请刷新后继续")
            response = validate_report_continuation(continuation.get("response", {}), current)
            if current["complete"]:
                return (await graph.aget_state(config)).values
            value = ReviewResume(response) if current["review"] else None
        else:
            frozen = freeze_profile(profile)
            value = {"input": inputs, "profile_snapshot": frozen,
                     "provenance": capture_provenance(inputs, frozen, runtime.get("model", ""))}
            value["provenance"]["review_policy_revision"] = sha256(REVIEW_POLICY.encode("utf-8")).hexdigest()
            value["provenance"]["action_planning_output_mode"] = "validated_json_v1"
            if document_metadata is not None:
                value["provenance"]["resume_document"] = document_metadata
        await graph.ainvoke(value, config, durability="sync")
        state = await graph.aget_state(config)
        if _snapshot(state)["review"]:
            raise ReportNeedsInput("请补充信息并确认目标与时间安排")
        if state.next:
            raise RuntimeError("工作流尚未完成")
        return state.values


def generate_career_report_bundle(*, username, report_id, profile_payload, runtime_llm, stage_callback=None,
                                  role_payload=None, news_payload=None, focus_role_id="", model_name="", agent_status_callback=None,
                                  loop_callback=None):
    lock = _lock_for(_thread_id(username, report_id))
    if not lock.acquire(blocking=False):
        raise ValueError("此报告正在执行，请等待当前任务完成")
    try:
        from backend.advisor.operations import OperationStore
        operations = OperationStore(APP_DATA_DIR / "report_operations.sqlite3")
        scope = _thread_id(username, report_id)
        # Unlike the in-process lock above, the OS lock excludes other workers and
        # is released automatically on process exit, including an abrupt crash.
        with operations.workflow_lock(scope):
            state = asyncio.run(_execute(username, report_id, profile_payload.get("agent_workflow"), runtime_llm,
                                         stage_callback, profile_payload, agent_status_callback,
                                         operation_store=operations, loop_callback=loop_callback))
            if stage_callback:
                stage_callback("report_writer", "报告合成", "正在将已校验的 Agent 结果整理为报告")
            from .workflow_report import build_report_bundle
            outcome = operations.call_sync(scope, "report_writer", {"state": state, "model_name": model_name},
                execution_context(runtime_llm),
                lambda: build_report_bundle(username, report_id, state.get("profile_snapshot", {}), state, model_name))
            return outcome.result
    finally:
        lock.release()
