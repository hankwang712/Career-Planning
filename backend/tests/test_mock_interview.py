"""Regression coverage for the interview lifecycle and recording boundaries."""

import io
import json

from services import llm_env, mock_interview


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
