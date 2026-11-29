"""报告存储与接口：保存、读取、历史版本、导出、快照、行动追踪与删除（不需要模型）。"""
import pytest


def make_bundle(report_id, title="职业发展报告"):
    return {
        "meta": {"report_id": report_id, "title": title, "generated_at": "2026-01-01 10:00:00", "version": "v1",
                 "generation_mode": "test"},
        "report_document": {
            "title": title,
            "markdown": f"# {title}\n\n## 方向建议\n\n补强系统设计。\n\n## 行动计划\n\n- 准备项目讲述\n",
        },
    }


@pytest.fixture()
def seeded(make_account):
    from services.report.writer import _save_career_report_bundle

    account = make_account("report")
    _save_career_report_bundle(account.email, make_bundle("r-first"))
    return account, _save_career_report_bundle


def test_new_account_has_no_report(make_account):
    account = make_account("empty")
    response = account.get("/api/career-report/current")
    assert response.status_code == 200
    assert response.get_json()["data"] is None


def test_saved_report_is_returned_as_current(seeded):
    account, _ = seeded
    data = account.get("/api/career-report/current").get_json()["data"]
    assert data["meta"]["report_id"] == "r-first"
    # 对外返回的报告不带整份 Markdown / HTML，避免每次轮询都传一大段正文。
    assert "markdown" not in data["report_document"] and "html" not in data["report_document"]


def test_saving_a_second_report_archives_the_first(seeded):
    account, save = seeded
    save(account.email, make_bundle("r-second", "第二份报告"))
    assert account.get("/api/career-report/current").get_json()["data"]["meta"]["report_id"] == "r-second"
    old = account.get("/api/career-report/version", query_string={"report_id": "r-first"})
    assert old.status_code == 200, old.get_data(as_text=True)[:300]
    assert old.get_json()["data"]["meta"]["report_id"] == "r-first"


def test_report_identifiers_are_validated_before_any_lookup(seeded):
    account, _ = seeded
    for bad in ("../secret", "a/b", "x" * 200, "has space"):
        response = account.get("/api/career-report/version", query_string={"report_id": bad})
        assert response.status_code == 400, bad


@pytest.mark.parametrize("fmt,marker", [("md", b"# "), ("html", b"<"), ("docx", b"PK"), ("pdf", b"%PDF-")])
def test_report_exports(seeded, fmt, marker):
    account, _ = seeded
    response = account.get("/api/career-report/export", query_string={"format": fmt, "report_id": "r-first"})
    assert response.status_code == 200, response.get_data(as_text=True)[:200]
    assert marker in response.data[:400]
    assert "attachment" in response.headers.get("Content-Disposition", "")


def test_export_rejects_an_unknown_format(seeded):
    account, _ = seeded
    assert account.get("/api/career-report/export", query_string={"format": "exe"}).status_code == 400


def test_export_of_a_missing_report_is_404(make_account):
    account = make_account("noreport")
    assert account.get("/api/career-report/export", query_string={"format": "md"}).status_code == 404


def test_feedback_is_recorded_and_validated(seeded):
    account, _ = seeded
    assert account.post("/api/career-report/feedback", json={"verdict": "meh"}).status_code == 400
    response = account.post("/api/career-report/feedback", json={"verdict": "accurate", "note": "有帮助"})
    assert response.status_code == 200, response.get_data(as_text=True)[:300]
    assert response.get_json()["feedback"]


def test_snapshot_can_be_saved_and_checked(seeded):
    account, _ = seeded
    assert account.post("/api/career-report/snapshot/save", json={"report_id": "r-first"}).status_code == 400
    saved = account.post("/api/career-report/snapshot/save", json={"report_id": "r-first", "markdown": "# 快照\n\n内容"})
    assert saved.status_code == 200, saved.get_data(as_text=True)[:300]
    checked = account.post("/api/career-report/snapshot/check", json={"report_id": "r-first"})
    assert checked.status_code == 200 and checked.get_json()["report_id"] == "r-first"
    assert account.post("/api/career-report/snapshot/save", json={"report_id": "nope", "markdown": "x"}).status_code == 404


def test_tracker_sync_builds_a_tracker_for_the_report(seeded):
    account, _ = seeded
    response = account.post("/api/career-report/tracker/sync", json={})
    assert response.status_code == 200, response.get_data(as_text=True)[:300]
    assert isinstance(response.get_json()["tracker"], dict)


def test_tracker_requires_a_report(make_account):
    account = make_account("notracker")
    assert account.post("/api/career-report/tracker/sync", json={}).status_code == 404
    assert account.post("/api/career-report/tracker/item", json={"item_type": "plan", "item_id": "x"}).status_code == 404


def test_polish_without_a_configured_model_reports_it(seeded):
    account, _ = seeded
    response = account.post("/api/career-report/polish", json={"report_id": "r-first", "markdown": "# 草稿\n内容", "instruction": "更简洁"})
    assert response.status_code in {400, 503}, response.get_data(as_text=True)[:200]
    assert response.get_json()["message"]


def test_generation_status_is_readable_for_a_new_account(make_account):
    account = make_account("idle")
    response = account.get("/api/career-report/generate/status")
    assert response.status_code == 200, response.get_data(as_text=True)[:300]


def test_generation_requires_a_model(make_account):
    account = make_account("nomodel")
    response = account.post("/api/career-report/generate/start", json={})
    assert response.status_code in {400, 503}
    assert response.get_json()["message"]


def test_generation_uses_latest_nonempty_resume_draft(make_account, monkeypatch):
    from services.report import api
    from services.user_state import _save_user_state

    account = make_account("report-draft")
    other = make_account("other-draft")
    source_url = "/api/career-report/resume-source"
    start_url = "/api/career-report/generate/start"
    drafts_url = "/api/resume-editor/drafts"
    assert account.get(source_url).get_json() == {"source": None, "options": []}
    assert "个人中心" in account.post(start_url, json={}).get_json()["message"]

    _save_user_state(account.email, {"resume_profile": {"file_name": "old.pdf", "resume_source_text": "求职意向\n测试工程师"}})
    upload_resp = account.get(source_url).get_json()
    assert upload_resp["source"] == {"id": "upload", "kind": "upload", "title": "old.pdf", "targets": ["测试工程师"]}
    assert upload_resp["options"] == [upload_resp["source"]]
    section = {"title": "项目经历", "content": "开发简历分析工具"}
    older_draft = account.post(drafts_url, json={"title": "历史版本", "sections": [{**section, "content": "旧项目"}]})
    assert older_draft.status_code == 201
    older_id = f"draft:{older_draft.get_json()['id']}"
    newer_draft = account.post(drafts_url, json={"title": "求职版", "sections": [section],
                                                 "contact": {"email": "private@example.com", "target": "AI 算法｜Agent 开发"}})
    assert newer_draft.status_code == 201
    newer_id = f"draft:{newer_draft.get_json()['id']}"
    assert account.post(drafts_url, json={"title": "空白版"}).status_code == 201
    draft_resp = account.get(source_url).get_json()
    assert draft_resp["source"] == {
        "id": newer_id, "kind": "draft", "title": "求职版", "targets": ["AI 算法", "Agent 开发"]
    }
    assert [item["title"] for item in draft_resp["options"]] == ["求职版", "历史版本", "old.pdf"]
    assert other.get(source_url).get_json() == {"source": None, "options": []}

    seen_resumes = []

    def validate(_workflow, raw_resume, *, file_path):
        seen_resumes.append((raw_resume, file_path))
        raise ValueError("validated")

    monkeypatch.setattr(api, "validate_report_request", validate)
    response = account.post(start_url, json={"workflow": {"targets": ["开发工程师"], "raw_resume": "客户端替代内容"}})
    assert response.status_code == 400
    assert response.get_json()["message"] == "validated"
    assert seen_resumes[-1] == ("求职意向：AI 算法｜Agent 开发\n\n## 项目经历\n开发简历分析工具", "")

    # 显式选择旧版本简历时，应使用所选草稿而非最新草稿
    selected_resp = account.post(start_url, json={
        "resume_source_id": older_id,
        "workflow": {"targets": ["开发工程师"]},
    })
    assert selected_resp.status_code == 400
    assert selected_resp.get_json()["message"] == "validated"
    assert seen_resumes[-1] == ("## 项目经历\n旧项目", "")


def test_deleting_the_current_version_promotes_the_archived_one(seeded):
    account, save = seeded
    save(account.email, make_bundle("r-second", "第二份"))
    deleted = account.delete("/api/career-report/version", json={"report_id": "r-second"})
    assert deleted.status_code == 200, deleted.get_data(as_text=True)[:300]
    assert deleted.get_json()["replacement_report_id"] == "r-first"
    assert account.get("/api/career-report/current").get_json()["data"]["meta"]["report_id"] == "r-first"
    account.delete("/api/career-report/version", json={"report_id": "r-first"})
    assert account.get("/api/career-report/current").get_json()["data"] is None
    assert account.delete("/api/career-report/version", json={"report_id": "r-first"}).status_code == 404


def test_next_report_retains_practice_and_application_observations(monkeypatch):
    from services.report.context import append_learning_context
    from services import recruitment_pipeline

    monkeypatch.setattr(recruitment_pipeline, "planning_outcome_context", lambda owner: [
        {"title": "Target role", "status": "replied", "confirmation_source": "user"}
    ])
    state = {"career_report": {"tracker": {"plan_items": [{
        "source_type": "mock_interview", "source_session": "session-one",
        "source_question": "question-one", "source_answer": "Original answer",
        "title": "Explain a project", "evidence": "Practice notes",
        "evidence_status": "self_reported", "status": "done",
    }]}}}
    original = {"additional_evidence": "Current facts", "preferences": "Current city"}
    result = append_learning_context(original, state, "student")
    assert result["additional_evidence"].startswith("Current facts")
    assert "Practice notes" in result["additional_evidence"]
    assert '"evidence_status": "self_reported"' in result["additional_evidence"]
    assert '"status": "replied"' in result["additional_evidence"]
    assert result["preferences"] == "Current city"
    assert original["additional_evidence"] == "Current facts"
    assert len(append_learning_context({"additional_evidence": "x" * 20000}, state, "student")["additional_evidence"]) == 20000


def test_weekly_hours_reduction_replan_requires_confirmation_and_respects_cap(make_account):
    from services.user_state import _load_user_state, _save_user_state

    account = make_account("replan-hours")
    initial_items = [
        {"id": "t-critical", "title": "补齐 FastAPI 接口实战", "requirement": "FastAPI",
         "priority": "critical", "capability_status": "confirmed_gap", "hours": 1.0, "status": "pending"},
        {"id": "t-medium", "title": "整理 SQL 查询练习", "requirement": "SQL",
         "priority": "medium", "hours": 1.5, "status": "pending"},
        {"id": "t-low", "title": "阅读行业趋势文章", "requirement": "行业背景",
         "priority": "low", "hours": 1.5, "status": "pending"},
    ]
    _save_user_state(account.email, {
        "career_report": {
            "status": "done",
            "tracker": {"weekly_hours": 4.0, "plan_version": 1, "plan_items": initial_items},
        }
    })

    resp = account.post("/api/career-report/plan/replan", json={"weekly_hours": 1.0})
    assert resp.status_code == 200, resp.get_data(as_text=True)[:300]
    body = resp.get_json()
    assert body["confirmation_status"] == "proposed"
    assert body["old_version"] == 1 and body["new_version"] == 2
    assert body["total_active_hours"] <= 1.0 + 1e-6
    assert [item["id"] for item in body["diff"]["kept"]] == ["t-critical"]
    assert {item["id"] for item in body["diff"]["deferred"]} == {"t-medium", "t-low"}
    assert "1" in body["reason"] and "暂缓" in body["reason"]

    # Before confirmation, active tracker must NOT be overwritten.
    before_confirm = _load_user_state(account.email)["career_report"]["tracker"]
    assert before_confirm["weekly_hours"] == 4.0
    assert before_confirm["plan_version"] == 1
    assert all(not item.get("deferred") for item in before_confirm["plan_items"])

    # Rejecting a proposal must also leave active tasks untouched.
    reject_resp = account.post("/api/career-report/plan/replan", json={"weekly_hours": 0.5})
    assert reject_resp.status_code == 200
    rej_id = reject_resp.get_json()["revision_id"]
    rej_confirm = account.post(f"/api/career-report/plan/replan/{rej_id}/confirm", json={"status": "rejected"})
    assert rej_confirm.status_code == 200
    assert rej_confirm.get_json()["confirmation_status"] == "rejected"
    assert rej_confirm.get_json()["applied"] is False
    assert _load_user_state(account.email)["career_report"]["tracker"]["weekly_hours"] == 4.0

    # Confirming applies proposed items, updates weekly_hours, and increments version.
    rev_id = body["revision_id"]
    confirm_resp = account.post(f"/api/career-report/plan/replan/{rev_id}/confirm", json={"status": "confirmed"})
    assert confirm_resp.status_code == 200, confirm_resp.get_data(as_text=True)[:300]
    confirm_body = confirm_resp.get_json()
    assert confirm_body["confirmation_status"] == "confirmed"
    assert confirm_body["applied"] is True
    after_confirm = _load_user_state(account.email)["career_report"]["tracker"]
    assert after_confirm["weekly_hours"] == 1.0
    assert after_confirm["plan_version"] == 2
    active_hours = sum(item["hours"] for item in after_confirm["plan_items"] if not item.get("deferred"))
    assert active_hours <= 1.0 + 1e-6

    # Revision history records source, reason, versions, and confirmation status.
    revs = account.get("/api/career/revisions").get_json()["data"]
    by_id = {rev["id"]: rev for rev in revs}
    assert by_id[rev_id]["trigger_event"] == "constraint_change"
    assert by_id[rev_id]["old_version"] == 1 and by_id[rev_id]["new_version"] == 2
    assert by_id[rev_id]["confirmation_status"] == "confirmed"
    assert by_id[rev_id]["reason"]
    assert by_id[rej_id]["confirmation_status"] == "rejected"


def test_job_change_and_scheduled_review_are_scoped_and_stale_preview_is_rejected(make_account):
    from datetime import date, timedelta
    from services.career import list_career_findings, upsert_career_finding
    from services.user_state import _save_user_state

    account = make_account("plan-review-triggers")
    today = date.today()
    due = today.isoformat()
    unrelated = {"id": "sql", "title": "SQL 查询", "status": "pending", "hours": 1,
                 "due_date": (today + timedelta(days=7)).isoformat(), "requirement": "SQL"}
    _save_user_state(account.email, {"career_report": {"tracker": {
        "focus_role_name": "数据分析", "weekly_hours": 2, "plan_version": 1,
        "plan_items": [{"id": "api", "title": "接口练习", "requirement": "FastAPI",
                        "status": "pending", "hours": 1, "due_date": due}, unrelated],
    }}})
    finding = upsert_career_finding(account.email, target="数据分析", requirement="FastAPI",
                                    capability_status="partial", rationale="原岗位所需")
    endpoint = "/api/career-report/plan/replan"

    def propose(payload):
        response = account.post(endpoint, json=payload)
        assert response.status_code == 200, response.get_json()
        return response.get_json()

    def approve(proposal):
        return account.post(f"{endpoint}/{proposal['revision_id']}/confirm", json={"status": "confirmed"})

    assert account.post(endpoint, json={"review_due": True}).status_code == 400
    assert account.post(endpoint, json={"new_evidence": {"id": "made-up", "verification_status": "artifact_verified"}}).status_code == 400
    schedule = propose({"review_date": due})
    stale = propose({"weekly_hours": 1})
    assert approve(schedule).status_code == 200
    assert approve(stale).status_code == 409
    summary = account.get("/api/career-report/workspace-summary").get_json()
    assert summary["review_due"] is True and summary["review_date"] == due
    review = propose({"review_due": True})
    assert review["trigger_event"] == "review_due"
    assert [item["id"] for item in review["diff"]["needs_review"]] == ["api"]
    assert approve(review).status_code == 200
    assert not account.get("/api/career-report/workspace-summary").get_json()["review_due"]
    change = propose({"job_change": {"task_id": "api", "requirement": "FastAPI 异步接口与负载测试"}})
    assert change["trigger_event"] == "job_requirements_changed"
    assert change["diff"]["review"]["source"] == "user_reported"
    tracker = approve(change).get_json()["tracker"]
    assert tracker["plan_items"][1] == unrelated
    assert tracker["plan_items"][0]["needs_review"] is True
    findings = {item["id"]: item for item in list_career_findings(account.email)}
    assert findings[finding["id"]]["needs_review"] is True
    assert findings[finding["id"]]["capability_status"] == "partial"


def test_scoped_partial_replan_only_updates_matching_requirement():
    from services.report.planning import replan_active_plan

    plan_items = [
        {"id": "t-sql", "title": "SQL 清洗与分析", "requirement": "SQL",
         "status": "done", "evidence_status": "artifact_verified", "evidence_ids": ["ev-sql-1"], "hours": 1.0},
        {"id": "t-api", "title": "构建最小 FastAPI 服务", "requirement": "FastAPI",
         "status": "pending", "evidence_status": "missing", "hours": 2.0},
        {"id": "t-git", "title": "Git 协作流程", "requirement": "Git",
         "status": "done", "evidence_status": "artifact_verified", "evidence_ids": ["ev-git-1"], "hours": 1.0},
    ]
    result = replan_active_plan(
        plan_items,
        new_evidence={
            "id": "ev-api-2",
            "requirement": "FastAPI",
            "verification_status": "artifact_verified",
            "quote": "已通过 FastAPI CRUD 与 pytest 接口测试",
        },
    )
    assert result["untouched_count"] == 2
    assert result["changed_count"] == 1
    by_id = {item["id"]: item for item in result["proposed_items"]}
    assert by_id["t-api"]["status"] == "done"
    assert by_id["t-api"]["evidence_status"] == "artifact_verified"
    assert "ev-api-2" in by_id["t-api"]["evidence_ids"]
    # Unaffected verified items remain completely untouched.
    assert by_id["t-sql"] == plan_items[0]
    assert by_id["t-git"] == plan_items[2]


def test_evidence_withdrawal_propagates_needs_review_and_traces_impact(make_account):
    from services.career import list_career_findings, record_career_evidence, upsert_career_finding
    from services.user_state import _load_user_state, _save_user_state

    account = make_account("withdraw-ev")
    other = make_account("withdraw-other")

    payload = {
        "source_type": "growth_task",
        "source_id": "t-api",
        "quote": "提交了 FastAPI Demo 仓库",
        "verification_status": "artifact_verified",
        "target": "Python 后端开发",
        "requirement": "FastAPI",
    }
    assert account.post("/api/career/evidence", json=payload).status_code == 400
    ev_id = record_career_evidence(account.email, **payload)["id"]

    # Cross-user isolation on evidence listing and withdrawal.
    assert other.get("/api/career/evidence").get_json()["data"] == []
    assert other.post(f"/api/career/evidence/{ev_id}/withdraw", json={"reason": "越权测试"}).status_code == 404

    finding = upsert_career_finding(
        account.email,
        target="Python 后端开发",
        requirement="FastAPI",
        capability_status="supported",
        personal_evidence_ids=[ev_id],
        rationale="已有仓库代码验证",
    )
    unrelated_finding = upsert_career_finding(
        account.email,
        target="Python 后端开发",
        requirement="SQL",
        capability_status="supported",
        personal_evidence_ids=["ev-other"],
        rationale="已有 SQL 练习验证",
    )
    _save_user_state(account.email, {
        "career_report": {
            "status": "done",
            "tracker": {
                "plan_items": [
                    {"id": "t-api", "title": "构建 FastAPI 服务", "requirement": "FastAPI",
                     "status": "done", "evidence_ids": [ev_id], "hours": 1.0},
                    {"id": "t-sql", "title": "SQL 练习", "requirement": "SQL",
                     "status": "done", "evidence_ids": ["ev-other"], "hours": 1.0},
                ]
            },
        }
    })

    withdraw_resp = account.post(
        f"/api/career/evidence/{ev_id}/withdraw",
        json={"reason": "仓库链接已失效，需重新提交"},
    )
    assert withdraw_resp.status_code == 200, withdraw_resp.get_data(as_text=True)[:300]
    wdata = withdraw_resp.get_json()["data"]
    assert wdata["evidence_id"] == ev_id
    assert wdata["verification_status"] == "withdrawn"
    assert [f["id"] for f in wdata["affected_findings"]] == [finding["id"]]
    assert [t["id"] for t in wdata["affected_tasks"]] == ["t-api"]

    findings_after = {f["id"]: f for f in list_career_findings(account.email)}
    assert findings_after[finding["id"]]["needs_review"] is True
    assert "撤回" in findings_after[finding["id"]]["review_reason"]
    assert findings_after[unrelated_finding["id"]]["needs_review"] is False

    # User progress is preserved on the task, only flagged needs_review.
    tasks_after = {t["id"]: t for t in _load_user_state(account.email)["career_report"]["tracker"]["plan_items"]}
    assert tasks_after["t-api"]["status"] == "done"
    assert tasks_after["t-api"]["needs_review"] is True
    assert tasks_after["t-sql"].get("needs_review") is not True


def test_real_feedback_enters_replan_and_unreplied_never_downgrades(make_account):
    from services.career import record_career_evidence, upsert_career_finding
    from services.report.context import append_learning_context
    from services.report.planning import replan_active_plan

    account = make_account("feedback-flow")
    ev = record_career_evidence(
        account.email,
        source_type="growth_task",
        source_id="task-1",
        quote="完成数据清洗脚本并通过单测",
        verification_status="artifact_verified",
        target="数据分析",
        requirement="Pandas 清洗",
    )
    upsert_career_finding(
        account.email,
        target="数据分析",
        requirement="SQL 调优",
        capability_status="partial",
        needs_review=True,
        review_reason="面试追问索引优化未答出",
    )
    ctx = append_learning_context({"additional_evidence": "基础背景"}, {}, account.email)
    assert ev["id"] in ctx["additional_evidence"]
    assert "needs_review_finding" in ctx["additional_evidence"]

    items = [
        {"id": "t-sql", "title": "SQL 索引与执行计划复练", "requirement": "SQL 调优",
         "priority": "medium", "hours": 1.0, "status": "pending"},
        {"id": "t-doc", "title": "整理个人项目文档", "requirement": "文档",
         "priority": "medium", "hours": 1.0, "status": "pending"},
    ]
    res = replan_active_plan(
        items,
        weekly_hours=1.0,
        feedback_events=[
            {"title": "某互联网数据分析岗", "business_status": "sent_confirmed", "unreplied": True},
            {"title": "一面技术复盘", "business_status": "interview_feedback",
             "gap_requirement": "SQL 调优", "note": "面试官追问 SQL 慢查询优化"},
        ],
    )
    notes = res["diff"]["feedback_notes"]
    assert any(n["effect"] == "recorded_no_downgrade" and "不推断为能力不足" in n["note"] for n in notes)
    assert any(n["effect"] == "incorporated" for n in notes)
    # Confirmed interview feedback boosted t-sql so it is kept within 1h cap.
    assert [k["id"] for k in res["diff"]["kept"]] == ["t-sql"]
    assert [d["id"] for d in res["diff"]["deferred"]] == ["t-doc"]


def test_workspace_summary_restores_real_state_and_enforces_isolation(make_account):
    from services.career import record_career_evidence, upsert_career_finding
    from services.user_state import _save_user_state

    alice = make_account("ws-alice")
    bob = make_account("ws-bob")

    # Brand new user gets empty real state, never placeholder progress.
    empty = alice.get("/api/career-report/workspace-summary")
    assert empty.status_code == 200
    empty_data = empty.get_json()
    assert empty_data["has_active_progress"] is False
    assert empty_data["current_goal"] == ""
    assert empty_data["task_progress"] is None
    assert empty_data["next_steps"] == []

    # Seed Alice's real goal, findings, verified artifact, and tracker tasks.
    ev = record_career_evidence(
        alice.email,
        source_type="growth_task",
        source_id="t-clean",
        quote="提交数据分析清洗与可视化 Notebook",
        verification_status="artifact_verified",
        target="Python 开发",
        requirement="数据清洗",
    )
    upsert_career_finding(
        alice.email,
        target="Python 开发",
        requirement="REST API 接口开发",
        capability_status="evidence_missing",
        rationale="尚未提交可运行的后端接口代码",
    )
    _save_user_state(alice.email, {
        "career_discovery": {"selected_title": "Python 开发", "constraints": {"weekly_hours": 2.0}},
        "career_report": {
            "status": "done",
            "tracker": {
                "weekly_hours": 2.0,
                "plan_version": 2,
                "plan_items": [
                    {"id": "t-clean", "title": "数据分析清洗练习", "status": "done",
                     "evidence": "cleaning.py", "evidence_status": "artifact_verified", "hours": 1.0},
                    {"id": "t-api", "title": "完成最小 FastAPI 接口", "status": "pending",
                     "evidence_status": "missing", "requirement": "REST API 接口开发", "hours": 2.0,
                     "parent_phase": "p-practice", "phase": "实战练习"},
                    {"id": "p-practice", "title": "实战练习", "status": "pending", "is_phase": True},
                    {"id": "t-deferred", "title": "后续优化", "status": "pending", "hours": 4, "deferred": True},
                    {"id": "t-conditional", "title": "远期行动", "status": "pending", "conditional": True},
                ],
            },
        },
    })

    # Create a pending replan revision for Alice.
    replan_resp = alice.post("/api/career-report/plan/replan", json={"weekly_hours": 1.5})
    assert replan_resp.status_code == 200

    summary_resp = alice.get("/api/career-report/workspace-summary")
    assert summary_resp.status_code == 200
    summary = summary_resp.get_json()
    assert summary["has_active_progress"] is True
    assert summary["current_goal"] == "Python 开发"
    assert summary["weekly_hours"] == 2.0
    assert summary["task_progress"] == {"completed": 1, "total": 2, "remaining_hours": 2.0, "phase": "实战练习"}
    assert summary["last_finding"]["requirement"] == "REST API 接口开发"
    assert any(a["id"] == ev["id"] or a["id"] == "t-clean" for a in summary["recent_completed_artifacts"])
    assert any(u["title"] == "REST API 接口开发" for u in summary["unverified_items"])
    assert len(summary["pending_revisions"]) == 1
    assert 1 <= len(summary["next_steps"]) <= 2

    # Strict cross-user isolation: Bob sees nothing from Alice.
    bob_summary = bob.get("/api/career-report/workspace-summary").get_json()
    assert bob_summary["has_active_progress"] is False
    assert bob_summary["current_goal"] == ""
    assert bob_summary["recent_completed_artifacts"] == []
    assert bob_summary["pending_revisions"] == []
    assert bob.get("/api/career/revisions").get_json()["data"] == []
