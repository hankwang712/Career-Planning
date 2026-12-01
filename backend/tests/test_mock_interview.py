"""Regression coverage for the interview lifecycle and recording boundaries."""

import io
import json

from services import llm_env, mock_interview


def test_quick_practice_starts_without_model_or_setup(make_account, monkeypatch):
    account = make_account("quick-studio")
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("", "", ""))

    response = account.post(mock_interview.API, json={"goal": "quick"})
    assert response.status_code == 201
    practice = response.get_json()
    assert practice["goal"] == "quick"
    assert practice["role"] == "快速模拟" and practice["total"] == 3
    assert "自我介绍" in practice["questions"][0]["text"]
    assert not practice["has_resume"]


def test_studio_goals_and_persisted_case_material(make_account, monkeypatch):
    account = make_account("interview-studio")
    outsider = make_account("other-studio")
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("https://model.example", "mock-key", "mock-model"))
    cases_seen = []

    def fake_chat(*args, system_prompt, **kwargs):
        data = json.loads(args[3][0]["content"])
        if system_prompt == mock_interview.PLAN_PROMPT:
            if data["goal"] == "explore":
                assert data["role"] == "职业探索" and not data["resume"]
                return {"questions": [{"text": "聊聊一次团队作业。"}]}
            if data["goal"] == "project":
                assert data["project"] == "课程项目"
                return {"questions": [{"text": "你负责哪部分？"}]}
            result = {"questions": [{"text": "订单数发生了什么变化？"}]}
            if data["role"] == "数据分析师":
                result["case"] = {"title": "业务记录", "background": "以下为模拟数据。",
                                  "table": [["月份", "订单"], ["四月", 120], ["五月", 100]]}
            return result
        cases_seen.append(data["interview"]["case"])
        return {"scores": dict.fromkeys(mock_interview.DIMENSIONS, 70)}

    monkeypatch.setattr(mock_interview, "call_structured_chat", fake_chat)
    api = mock_interview.API
    for goal, extra in (("explore", {}), ("project", {"project": "课程项目"})):
        response = account.post(api, json={"goal": goal, "count": 1, **extra})
        assert response.status_code == 201 and response.get_json()["goal"] == goal
    assert account.post(api, json={"goal": "mock"}).status_code == 400
    assert account.post(api, json={"goal": "case", "role": "运营", "count": 1}).status_code == 502
    response = account.post(api, json={"goal": "case", "role": "数据分析师", "count": 1})
    assert response.status_code == 201
    state = response.get_json()
    path = f"{api}/{state['id']}"
    case = state["setup"]["case"]
    assert case["table"][1] == ["四月", "120"]
    assert account.get(path).get_json()["setup"]["case"] == case
    assert account.get(api).get_json()["studio"]["active"]["id"] == state["id"]
    assert outsider.get(api).get_json()["studio"]["active"] is None

    answer_path = f"{path}/answers/{state['current']}"
    assert account.post(answer_path, json={"text": "订单减少了 20 单"}).get_json()["completed"]
    assert cases_seen == [case]
    studio = account.get(api).get_json()["studio"]
    assert studio["role"] == "数据分析师"
    assert studio["retry"]["session"] == state["id"]
    assert account.post(answer_path + "/retry").get_json()["setup"]["case"] == case


def test_recorded_interview_followups_revision_and_retry(make_account, monkeypatch):
    account = make_account("interviewer")
    outsider = make_account("other-interviewer")
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("https://model.example", "mock-key", "mock-model"))
    calls = []

    def fake_chat(*args, system_prompt, **kwargs):
        data = json.loads(args[3][0]["content"])
        calls.append(data)
        if system_prompt == mock_interview.PLAN_PROMPT:
            assert data["jd"] == "负责数据核对"
            return {"questions": [{"text": "你如何验证数据质量？", "criteria": ["举例"]}]}
        if system_prompt == mock_interview.REWRITE_PROMPT:
            return {"rewrite": data["answer"] + "。"}
        return {
            "scores": dict.fromkeys(mock_interview.DIMENSIONS, 88 if "修正" in data["answer"] else 68),
            "summary": "请说明验证过程",
            "evidence": [{"quote": "我比对了日志"}, {"quote": "未曾出现的证据"}],
            "followup": f"你会怎么解释第 {len(calls)} 个差异？" if data["allow_followup"] else "",
        }

    monkeypatch.setattr(mock_interview, "call_structured_chat", fake_chat)
    api = mock_interview.API
    page = account.get("/mock-interview?session=demo")
    assert page.location.endswith("/main.html?session=demo#mock-interview")
    workspace = account.get("/main.html")
    assert workspace.status_code == 200 and b'id="miApp"' in workspace.data
    assert b'class="mi-topbar"' not in workspace.data
    assert account.client.post(api, json={"role": "测试"}).status_code == 403
    response = account.post(api, json={"role": "数据分析师", "jd": "负责数据核对", "count": 1})
    assert response.status_code == 201
    session = response.get_json()
    path = f"{api}/{session['id']}"
    qid = session["current"]
    answer_url = f"{path}/answers/{qid}"
    assert outsider.get(path).status_code == 404

    recording = b"\x1a\x45\xdf\xa3mock-webm"
    response = account.post(answer_url, data={
        "answer": json.dumps({"text": "我比对了日志", "seconds": 20, "segments": [{"text": "我比对了日志", "at": 6}]}),
        "recording": (io.BytesIO(recording), "reply.webm", "audio/webm"),
    })
    assert response.status_code == 200
    state = response.get_json()
    result = state["answers"][qid]["evaluation"]
    assert result["evidence"] == [{"quote": "我比对了日志", "note": "", "at": 6}]
    media_url = state["answers"][qid]["media"]
    assert account.get(media_url).data == recording
    assert account.get(media_url, headers={"Range": "bytes=0-3"}).status_code == 206
    assert outsider.get(media_url).status_code == 404
    assert account.post(answer_url, json={"text": "重复提交"}).get_json() == state

    for index in range(2):
        assert state["questions"][-1]["parent"] == qid
        state = account.post(f"{path}/answers/{state['current']}", json={"text": f"回答 {index}"}).get_json()
    assert state["completed"] and state["total"] == 3
    assert [call.get("allow_followup") for call in calls[1:]] == [True, True, False]
    assert len(account.get(api).get_json()["mistakes"]) == 1

    state = account.request("patch", answer_url, json={"text": "修正：我比对了日志"}).get_json()
    assert state["answers"][qid]["revisions"][0]["evaluation"]["score"] == 68
    assert state["answers"][qid]["evaluation"]["score"] == 88
    assert account.get(api).get_json()["mistakes"] == []
    state = account.post(f"{answer_url}/rewrite").get_json()
    assert state["answers"][qid]["rewrite"].endswith("。")
    retry = account.post(f"{answer_url}/retry").get_json()
    assert retry["total"] == 1 and retry["retry_of"]["score"] == 88
    assert retry["retry_of"]["guide"] == state["answers"][qid]["rewrite"]
    assert account.delete(media_url).status_code == 200
    assert account.get(media_url).status_code == 404
    assert account.delete(path).status_code == 204
    assert account.get(path).status_code == 404


def test_media_only_answer_survives_transcription_failure(make_account, monkeypatch):
    account = make_account("transcriber")
    monkeypatch.setattr(mock_interview, "_asr_settings", lambda: ("https://asr.example", "mock-key", "mock-model"))
    from flask import abort

    def fail_asr(*_):
        abort(502, "未能转写")

    monkeypatch.setattr(mock_interview, "_transcribe", fail_asr)
    state = account.post(mock_interview.API, json={"role": "测试岗位", "questions": ["请自我介绍"]}).get_json()
    qid = state["current"]
    path = f"{mock_interview.API}/{state['id']}/answers/{qid}"
    assert account.post(path, data={
        "answer": "{}",
        "recording": (io.BytesIO(b"<svg>"), "reply.webm", "video/webm"),
    }).status_code == 415
    response = account.post(path, data={
        "answer": '{"transcribe":true}',
        "recording": (io.BytesIO(b"\x1a\x45\xdf\xa3mock"), "reply.webm", "video/webm"),
    })
    assert response.status_code == 200
    answer = response.get_json()["answers"][qid]
    assert not answer["text"] and not answer["evaluation"] and answer["media"]
    assert account.post(f"{path}/transcribe").status_code == 502


def test_growth_task_is_preserved_and_repractice_carries_unverified_evidence(make_account):
    from services.report.tracker import _build_career_report_tracker
    from services.user_state import _load_user_state

    account = make_account("growth-practice")
    outsider = make_account("growth-outsider")
    session = account.post(mock_interview.API, json={
        "role": "数据分析", "questions": ["如何核对数据？"],
    }).get_json()
    answer_path = f"{mock_interview.API}/{session['id']}/answers/{session['current']}"
    account.post(answer_path, json={"text": "我对照了原始记录"})
    payload = {"title": "核对并解释一份数据", "deliverable": "核对记录",
               "acceptance_criteria": "解释一次差异的来源", "hours": 3, "weekly_hours": 2,
               "evidence": "本人记录：发现重复数据"}
    assert outsider.post(answer_path + "/growth", json=payload).status_code == 404
    state = account.post(answer_path + "/growth", json=payload).get_json()
    task = state["growth_tasks"][session["current"]]
    assert task["week"] == 1 and task["end_week"] == 2
    assert task["evidence_status"] == "self_reported" and task["source_answer"] == "我对照了原始记录"
    payload["weekly_hours"] = 1
    updated = account.post(answer_path + "/growth", json=payload).get_json()
    assert updated["growth_tasks"][session["current"]]["end_week"] == 3
    assert len(updated["growth_tasks"]) == 1
    assert account.post(answer_path + "/growth", json={**payload, "hours": "nan"}).status_code == 400
    tracker = _load_user_state(account.email)["career_report"]["tracker"]
    rebuilt = _build_career_report_tracker({"meta": {"report_id": "new-report"}}, tracker)
    assert rebuilt["plan_items"][0]["id"] == task["id"]
    assert rebuilt["plan_items"][0]["evidence"] == payload["evidence"]
    assert account.post("/api/career-report/tracker/item", json={
        "item_type": "plan", "item_id": task["id"], "status": "done",
    }).status_code == 200
    retry = account.post(answer_path + "/retry").get_json()
    assert retry["retry_of"]["practice_evidence"] == payload["evidence"]
    assert retry["retry_of"]["evidence_status"] == "self_reported"


def test_structured_findings_verbatim_quote_check_and_evidence_first(make_account, monkeypatch):
    account = make_account("findings-user")
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("https://model.example", "mock-key", "mock-model"))

    def fake_chat(*args, system_prompt, **kwargs):
        data = json.loads(args[3][0]["content"])
        if "多卡" in data["answer"]:
            return {
                "scores": dict.fromkeys(mock_interview.DIMENSIONS, 58),
                "summary": "明确表示尚无多卡训练经历",
                "evidence": [
                    {"quote": "我还没做过多卡分布式训练", "note": "明确说明未实践"},
                    {"quote": "我在集群上跑过 64 卡", "note": "模型幻觉引文"},
                ],
                "findings": [{
                    "requirement": "分布式训练",
                    "capability_status": "confirmed_gap",
                    "reason": "候选人明确表示尚未实践多卡分布式训练",
                    "uncertainties": ["尚不清楚是否了解单机多进程通信原理"],
                }],
                "followup": "",
            }
        return {
            "scores": dict.fromkeys(mock_interview.DIMENSIONS, 66),
            "summary": "提到了项目但未展开细节",
            "evidence": [{"quote": "我做过清洗脚本", "note": "提到过脚本"}],
            "findings": [{
                "requirement": "数据清洗与验证",
                "capability_status": "evidence_missing",
                "reason": "回答较简略，可能已有代码但未展开说明",
                "uncertainties": ["未说明数据规模和异常校验逻辑"],
            }],
            "followup": "",
        }

    monkeypatch.setattr(mock_interview, "call_structured_chat", fake_chat)
    session = account.post(mock_interview.API, json={
        "role": "算法工程师",
        "questions": ["请介绍你的数据清洗项目", "请介绍你的分布式训练经验"],
    }).get_json()
    q1, q2 = session["questions"][0]["id"], session["questions"][1]["id"]

    # Q1: evidence_missing -> supplement original evidence first
    s1 = account.post(f"{mock_interview.API}/{session['id']}/answers/{q1}", json={
        "text": "我做过清洗脚本，处理过表格。",
    }).get_json()
    ev1 = s1["answers"][q1]["evaluation"]
    assert ev1["quote_verifiable"] is True
    assert ev1["unverifiable_quotes"] == []
    assert ev1["capability_status"] == "evidence_missing"
    assert ev1["findings"][0]["action_mode"] == "supplement_evidence"
    assert "补充原始证据" in ev1["recommended_action"]
    assert "未说明数据规模和异常校验逻辑" in ev1["uncertainties"]

    # Q2: confirmed_gap + hallucinated quote -> quote_verifiable=False, rejected from verified evidence
    s2 = account.post(f"{mock_interview.API}/{session['id']}/answers/{q2}", json={
        "text": "我还没做过多卡分布式训练，只在单卡跑过。",
    }).get_json()
    ev2 = s2["answers"][q2]["evaluation"]
    assert ev2["capability_status"] == "confirmed_gap"
    assert ev2["findings"][0]["action_mode"] == "practice_task"
    assert ev2["quote_verifiable"] is False
    assert [e["quote"] for e in ev2["evidence"]] == ["我还没做过多卡分布式训练"]
    assert len(ev2["unverifiable_quotes"]) == 1
    assert ev2["unverifiable_quotes"][0]["quote"] == "我在集群上跑过 64 卡"
    assert ev2["unverifiable_quotes"][0]["verifiable"] is False


def test_artifact_verification_return_for_revision_writeback_and_isolation(make_account, monkeypatch):
    from services import career
    from services.report.tracker import _build_career_report_tracker
    from services.user_state import _load_user_state

    account = make_account("verify-owner")
    outsider = make_account("verify-outsider")
    recorded = []

    def fake_record(owner, **kwargs):
        recorded.append((owner, kwargs))

    monkeypatch.setattr(career, "record_career_evidence", fake_record, raising=False)

    session = account.post(mock_interview.API, json={
        "role": "AI 工程师", "questions": ["请解释 PyTorch DDP 梯度同步"],
    }).get_json()
    qid = session["current"]
    base = f"{mock_interview.API}/{session['id']}/answers/{qid}"
    account.post(base, json={"text": "我还没做过 DDP 实践"})

    # Create growth task (idempotent on repeated POST)
    growth_payload = {
        "title": "完成 PyTorch DDP 最小训练实验",
        "requirement": "分布式训练",
        "capability_status": "confirmed_gap",
        "deliverable": "训练脚本与运行日志",
        "acceptance_criteria": "提供真实运行记录并解释梯度同步机制",
        "hours": 3,
        "weekly_hours": 4,
    }
    first = account.post(base + "/growth", json=growth_payload).get_json()
    second = account.post(base + "/growth", json=growth_payload).get_json()
    assert len(first["growth_tasks"]) == len(second["growth_tasks"]) == 1
    task_id = first["growth_tasks"][qid]["id"]

    # Cross-user isolation on verify endpoint
    assert outsider.post(base + "/growth/verify", json={"action": "verify", "artifact_text": "详细日志与脚本"}).status_code == 404

    # Marking task done in tracker does NOT verify evidence
    assert account.post("/api/career-report/tracker/item", json={
        "item_type": "plan", "item_id": task_id, "status": "done",
    }).status_code == 200
    after_done = account.get(f"{mock_interview.API}/{session['id']}").get_json()["growth_tasks"][qid]
    assert after_done["status"] == "done"
    assert after_done["evidence_status"] == "missing"

    # Insufficient artifact -> returned_for_revision with feedback, cannot write back
    weak = account.post(base + "/growth/verify", json={
        "action": "verify", "artifact_text": "已完成", "write_back": True,
    }).get_json()
    assert weak["verification"]["evidence_status"] == "returned_for_revision"
    assert weak["verification"]["feedback"]
    assert weak["verification"]["evidence_written_back"] is False
    assert recorded == []
    assert account.post(base + "/growth/verify", json={"action": "write_back", "write_back": True}).status_code == 400

    # Explicit return action also marks returned_for_revision
    ret = account.post(base + "/growth/verify", json={
        "action": "return", "feedback": "缺少梯度同步日志",
    }).get_json()
    assert ret["verification"]["evidence_status"] == "returned_for_revision"
    assert ret["verification"]["feedback"] == "缺少梯度同步日志"

    # Substantive deliverable passes verification without overwriting task completion semantics
    verified = account.post(base + "/growth/verify", json={
        "action": "verify",
        "artifact_text": "运行 2 进程 gloo DDP 实验，记录 all-reduce 梯度同步耗时与 loss 收敛日志。",
        "artifact_ref": "https://github.com/example/ddp-min",
    }).get_json()
    assert verified["verification"]["evidence_status"] == "artifact_verified"
    assert verified["verification"]["evidence_written_back"] is False
    assert recorded == []

    # Explicit user confirmation writes back to career evidence
    written = account.post(base + "/growth/verify", json={
        "action": "write_back", "write_back": True,
    }).get_json()
    assert written["verification"]["evidence_written_back"] is True
    assert len(recorded) == 1
    assert recorded[0][0] == account.email
    assert recorded[0][1]["source_type"] == "growth_task"
    assert recorded[0][1]["source_id"] == task_id
    assert recorded[0][1]["verification_status"] == "artifact_verified"
    assert recorded[0][1]["requirement"] == "分布式训练"

    # Tracker preserves all verification fields across report rebuilds
    tracker = _load_user_state(account.email)["career_report"]["tracker"]
    rebuilt = _build_career_report_tracker({"meta": {"report_id": "rebuilt-report"}}, tracker)
    preserved = next(item for item in rebuilt["plan_items"] if item["id"] == task_id)
    assert preserved["requirement"] == "分布式训练"
    assert preserved["capability_status"] == "confirmed_gap"
    assert preserved["evidence_status"] == "artifact_verified"
    assert preserved["artifact_ref"] == "https://github.com/example/ddp-min"
    assert preserved["evidence_written_back"] is True


def test_repractice_before_after_evidence_diff_and_uncertainties(make_account, monkeypatch):
    account = make_account("repractice-diff")
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("https://model.example", "mock-key", "mock-model"))

    def fake_chat(*args, system_prompt, **kwargs):
        data = json.loads(args[3][0]["content"])
        if "all-reduce" in data["answer"]:
            return {
                "scores": dict.fromkeys(mock_interview.DIMENSIONS, 84),
                "summary": "结合实验日志说明了梯度同步机制",
                "evidence": [{"quote": "我运行了 DDP 实验并用 all-reduce 观察梯度同步", "note": "新增实验依据"}],
                "findings": [{
                    "requirement": "分布式训练",
                    "capability_status": "partial",
                    "reason": "已完成单机多进程实验，仍缺多机多卡经验",
                    "uncertainties": ["尚未验证多机 NCCL 通信调优"],
                }],
                "followup": "",
            }
        return {
            "scores": dict.fromkeys(mock_interview.DIMENSIONS, 55),
            "summary": "缺少实际动手记录",
            "evidence": [{"quote": "我只看过文档", "note": "仅概念了解"}],
            "findings": [{
                "requirement": "分布式训练",
                "capability_status": "confirmed_gap",
                "reason": "尚未有实际分布式训练记录",
                "uncertainties": ["缺少动手实验记录"],
            }],
            "followup": "",
        }

    monkeypatch.setattr(mock_interview, "call_structured_chat", fake_chat)
    s1 = account.post(mock_interview.API, json={"role": "算法工程师", "questions": ["请解释 DDP 梯度同步"]}).get_json()
    q1 = s1["current"]
    base = f"{mock_interview.API}/{s1['id']}/answers/{q1}"
    account.post(base, json={"text": "我只看过文档"})
    account.post(base + "/growth", json={
        "title": "DDP 最小实验", "requirement": "分布式训练", "capability_status": "confirmed_gap",
        "deliverable": "脚本和日志", "acceptance_criteria": "解释梯度同步", "hours": 2, "weekly_hours": 4,
    })
    account.post(base + "/growth/verify", json={
        "action": "verify", "artifact_text": "运行 2 进程 DDP 实验，记录 all-reduce 同步耗时和 loss 日志。",
    })

    retry = account.post(base + "/retry").get_json()
    assert retry["retry_of"]["capability_status"] == "confirmed_gap"
    assert retry["retry_of"]["evidence_status"] == "artifact_verified"
    assert retry["retry_of"]["verified_quotes"] == ["我只看过文档"]

    rq = retry["current"]
    done = account.post(f"{mock_interview.API}/{retry['id']}/answers/{rq}", json={
        "text": "我运行了 DDP 实验并用 all-reduce 观察梯度同步，单机两进程收敛正常。",
    }).get_json()
    diff = done["answers"][rq]["evaluation"]["before_after_diff"]
    assert done["before_after_diff"] == diff
    assert diff["previous_capability_status"] == "confirmed_gap"
    assert diff["current_capability_status"] == "partial"
    assert diff["previous_evidence"] == ["我只看过文档"]
    assert diff["added_evidence"] == ["我运行了 DDP 实验并用 all-reduce 观察梯度同步"]
    assert diff["practice_artifact_status"] == "artifact_verified"
    assert "尚未验证多机 NCCL 通信调优" in diff["remaining_uncertainties"]


def test_resume_propose_from_evidence_diff_and_version_history(make_account):
    from services.career import record_career_evidence, withdraw_career_evidence

    owner = make_account("resume-bridge-owner")
    outsider = make_account("resume-bridge-outsider")
    draft = owner.post("/api/resume-editor/drafts", json={
        "title": "算法实习简历",
        "contact": {"name": "林晓"},
        "sections": [{"title": "项目经历", "content": "数据清洗工具 | 开发者 | 2025\n- 实现脚本自动化清洗"}],
    }).get_json()
    draft_id = draft["id"]
    evidence = record_career_evidence(
        owner.email, source_type="growth_task", source_id="interview-1",
        quote="完成 PyTorch DDP 最小训练实验并记录梯度同步日志", requirement="分布式训练",
        verification_status="artifact_verified",
    )
    payload = {"draft_id": draft_id, "source_id": "interview-1", "target_section": "项目经历"}

    assert outsider.post("/api/resume-editor/propose-from-evidence", json=payload).status_code == 404
    assert outsider.get(f"/api/resume-editor/drafts/{draft_id}/history").status_code == 404
    assert owner.post("/api/resume-editor/propose-from-evidence", json={
        **payload, "source_id": "fabricated", "evidence_text": "完成 DDP 实验",
    }).status_code == 404

    proposal = owner.post("/api/resume-editor/propose-from-evidence", json=payload)
    assert proposal.status_code == 200
    diff = proposal.get_json()
    assert diff["requires_confirmation"] is True
    assert diff["changes"][0]["section"] == "项目经历"
    assert any("PyTorch DDP" in line for line in diff["changes"][0]["added_lines"])
    assert diff["evidence_source"]["requirement"] == "分布式训练"
    # Saved draft is unchanged before confirmation
    unchanged = owner.get(f"/api/resume-editor/drafts/{draft_id}").get_json()
    assert unchanged["revision"] == 1
    assert "PyTorch DDP" not in unchanged["document"]["sections"][0]["content"]

    # Explicit save updates draft and preserves previous version snapshot in history
    confirmation = {**payload, "revision": diff["revision"], "evidence_id": evidence["id"]}
    saved = owner.post("/api/resume-editor/propose-from-evidence", json=confirmation)
    assert saved.status_code == 200
    assert saved.get_json()["revision"] == 2
    history = owner.get(f"/api/resume-editor/drafts/{draft_id}/history").get_json()
    assert history["revision"] == 2
    assert len(history["revision_history"]) == 1
    assert history["revision_history"][0]["revision"] == 1
    assert "PyTorch DDP" not in history["revision_history"][0]["document"]["sections"][0]["content"]
    # Also accessible via ?include_history=1 without breaking default GET shape
    with_hist = owner.get(f"/api/resume-editor/drafts/{draft_id}?include_history=1").get_json()
    assert len(with_hist["revision_history"]) == 1
    assert owner.post("/api/resume-editor/propose-from-evidence", json=confirmation).status_code == 409
    withdraw_career_evidence(owner.email, evidence["id"], status="expired")
    assert owner.post("/api/resume-editor/propose-from-evidence", json={
        **confirmation, "revision": 2,
    }).status_code == 404


def test_voice_turn_barge_in_evidence_grounding_and_voice_ui(make_account, monkeypatch):
    owner = make_account("voice-owner")
    outsider = make_account("voice-outsider")
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("https://model.example", "mock-key", "mock-model"))
    captured = []

    def fake_chat(*args, system_prompt, **kwargs):
        data = json.loads(args[3][0]["content"])
        captured.append((system_prompt, data))
        assert system_prompt == mock_interview.VOICE_TURN_PROMPT
        if data["interrupted"]:
            return {
                "reply": "你用分段锁避免全局竞争的思路很清晰，具体压测时锁冲突降了多少？",
                "signals": [
                    {"type": "counterpoint", "quote": "用了分段锁加本地缓存", "note": "提出架构反驳"},
                    {"type": "evidence", "quote": "编造的不存在引文", "note": "应被过滤"},
                ],
                "ready_to_advance": True,
            }
        return {
            "reply": "你提到用 Redis 做了缓存，如果热点 key 突然失效，你会怎么防击穿？",
            "signals": [{"type": "evidence", "quote": "用 Redis 做了热点缓存", "note": "可沉淀项目做法"}],
            "ready_to_advance": False,
        }

    monkeypatch.setattr(mock_interview, "call_structured_chat", fake_chat)

    # Confirm video loops are replaced by interactive voice stage in workspace and voice overlay exists in assistant
    workspace_html = owner.get("/main.html").data
    assert b'id="miVoiceStage"' in workspace_html
    assert b'id="miVoiceOrb"' in workspace_html
    assert b"interviewer-idle.mp4" not in workspace_html
    assistant_html = owner.get("/assistant").data
    assert b'id="openVoiceChat"' in assistant_html
    assert b'id="voiceDialog"' in assistant_html

    session = owner.post(mock_interview.API, json={
        "role": "后端工程师",
        "jd": "熟悉高并发缓存与分布式锁",
        "resume": "主导订单服务缓存重构",
        "questions": ["请介绍你在高并发场景下的缓存设计？"],
    }).get_json()
    assert session["has_resume"] is True
    sid = session["id"]
    qid = session["current"]
    turn_url = f"{mock_interview.API}/{sid}/voice-turn"

    # Cross-account isolation
    assert outsider.post(turn_url, json={"question_id": qid, "user_text": "偷看"}).status_code == 404
    assert owner.post(turn_url, json={"question_id": qid, "user_text": "   "}).status_code == 400

    # Turn 1: normal spoken utterance
    t1 = owner.post(turn_url, json={
        "question_id": qid,
        "user_text": "我在订单服务里用 Redis 做了热点缓存，降低了数据库压力。",
    })
    assert t1.status_code == 200
    d1 = t1.get_json()
    assert d1["ready_to_advance"] is False
    assert d1["signals"] == [{"type": "evidence", "quote": "用 Redis 做了热点缓存", "note": "可沉淀项目做法"}]
    assert len(d1["voice_turns"]) == 2

    # Turn 2: user interrupts AI mid-sentence with a counterpoint; fabricated quote must be dropped
    t2 = owner.post(turn_url, json={
        "question_id": qid,
        "user_text": "其实我用了分段锁加本地缓存，所以并没有全局锁竞争。",
        "interrupted": True,
        "interrupted_assistant_text": "如果热点 key 突然失效",
    })
    assert t2.status_code == 200
    d2 = t2.get_json()
    assert d2["ready_to_advance"] is True
    assert d2["signals"] == [{"type": "counterpoint", "quote": "用了分段锁加本地缓存", "note": "提出架构反驳"}]
    assert captured[-1][1]["interrupted"] is True
    assert captured[-1][1]["interrupted_assistant_text"] == "如果热点 key 突然失效"
    assert len(d2["session"]["voice_turns"][qid]) == 4
