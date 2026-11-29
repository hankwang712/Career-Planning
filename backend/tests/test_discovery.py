"""Phase 1 Career Discovery tests: evidence grounding, fallback, follow-up, constraints, defer, report handoff, and isolation."""
import json

from services import discovery, llm_env
from services.report import api as report_api


def test_discovery_grounding_and_account_isolation(make_account, monkeypatch):
    account = make_account("discoverer")
    outsider = make_account("other-discoverer")
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("https://model.example", "test", "test"))
    contexts = []
    result = {
        "directions": [
            {
                "title": title,
                "quote": "我为社团整理报名表",
                "reason": "值得探索数据核对工作",
                "question": f"你喜欢{title}的日常工作吗？",
                "uncertainties": ["缺少真实业务数据规模经验"],
                "task": "复盘报名表的一个问题",
                "hours": 1,
                "deliverable": "一份复盘",
                "acceptance": "包含原始问题和核对步骤",
            }
            for title in ("数据运营", "活动运营")
        ],
        "followup_questions": ["你更偏好数据处理还是现场协调？"],
        "limitations": [],
    }

    def fake_chat(*args, **kwargs):
        contexts.append(json.loads(args[3][0]["content"]))
        return result

    monkeypatch.setattr(discovery, "call_structured_chat", fake_chat)
    monkeypatch.setattr(
        discovery,
        "job_examples",
        lambda title: [{"id": f"jd-{title}-1", "source": "local_export#1", "text": f"{title} 核对业务数据", "label": "本地记录"}],
    )
    data = {"experience": "我为社团整理报名表，也负责核对重复报名。", "weekly_hours": 2}
    path = "/api/career-discovery"
    # CSRF / unauthenticated guard
    assert account.client.post(path, json=data).status_code == 403
    response = account.post(path, json=data)
    assert response.status_code == 201
    body = response.get_json()
    assert contexts[0]["personal_text"] == data["experience"]
    assert body["mode"] == "llm"
    assert body["status"] == "exploratory"
    assert body["discovery_id"].startswith("disc-")
    assert body["directions"][0]["status"] == "exploratory"
    assert body["directions"][0]["job_evidence_ids"] == ["jd-数据运营-1"]
    assert account.get(path).get_json() == body

    # Cross-user isolation
    assert outsider.get(path).get_json() == {}
    assert outsider.post(path + "/select", json={"title": "数据运营"}).status_code == 400
    assert outsider.post(path + "/followup", json={"discovery_id": body["discovery_id"], "answers": [{"question": "Q", "answer": "A"}]}).status_code == 404
    assert outsider.post(path + "/defer", json={}).status_code == 404

    # Select confirmed direction
    selected = account.post(path + "/select", json={"title": "数据运营"}).get_json()
    assert selected["selected_title"] == "数据运营"
    assert selected["decision_status"] == "confirmed"

    # LLM hallucinated quote or hours > weekly_hours returns 502 without overwriting previous state
    saved = account.get(path).get_json()
    result["directions"][0]["quote"] = "我实现过分布式训练"
    assert account.post(path, json=data).status_code == 502
    assert account.get(path).get_json() == saved

    result["directions"][0]["quote"] = "我为社团整理报名表"
    result["directions"][0]["hours"] = 3
    assert account.post(path, json=data).status_code == 502
    assert account.get(path).get_json() == saved

    # Invalid weekly_hours still returns 400
    assert account.post(path, json={**data, "weekly_hours": 0}).status_code == 400


def test_discovery_hypothesis_when_no_job_evidence_and_zero_candidates_allowed(make_account, monkeypatch):
    account = make_account("discovery-empty-jobs")
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("https://model.example", "test", "test"))
    monkeypatch.setattr(discovery, "job_examples", lambda title: [])

    # Case 1: LLM returns 1 candidate with personal quote but local job library is empty -> hypothesis + insufficient_evidence
    monkeypatch.setattr(
        discovery,
        "call_structured_chat",
        lambda *args, **kwargs: {
            "directions": [
                {
                    "title": "数据分析",
                    "quote": "我用 Python 做过数据清洗",
                    "reason": "与数据清洗直接相关",
                    "question": "是否接触过 SQL？",
                    "uncertainties": ["无真实岗位依据"],
                    "task": "查看 1 份真实 JD",
                    "hours": 1,
                    "deliverable": "JD 笔记",
                    "acceptance": "记录岗位来源",
                }
            ],
            "followup_questions": ["你更偏好技术还是业务分析？"],
            "limitations": [],
        },
    )
    res = account.post("/api/career-discovery", json={"experience": "我用 Python 做过数据清洗和画图。"})
    assert res.status_code == 201
    body = res.get_json()
    assert len(body["directions"]) == 1
    assert body["directions"][0]["status"] == "hypothesis"
    assert body["directions"][0]["job_evidence_ids"] == []
    assert body["status"] == "insufficient_evidence"
    assert any("本地岗位库" in lim for lim in body["limitations"])

    # Case 2: LLM returns 0 candidates when evidence is insufficient -> accepted (min_length=0)
    monkeypatch.setattr(
        discovery,
        "call_structured_chat",
        lambda *args, **kwargs: {
            "directions": [],
            "followup_questions": ["你在项目中具体负责哪部分？"],
            "limitations": ["经历过于宽泛，无法定位方向"],
        },
    )
    res2 = account.post("/api/career-discovery", json={"experience": "我平时上课比较多，还没想好未来做什么。"})
    assert res2.status_code == 201
    body2 = res2.get_json()
    assert body2["directions"] == []
    assert body2["status"] == "insufficient_evidence"
    assert body2["followup_questions"] == ["你在项目中具体负责哪部分？"]


def test_discovery_no_model_rule_fallback_and_skippable_constraints(make_account, monkeypatch):
    account = make_account("discovery-no-model")
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("", "", ""))
    monkeypatch.setattr(
        discovery,
        "job_examples",
        lambda title: [{"id": f"local-{title}", "source": "job_descriptions.txt#record=1", "text": f"武汉 {title} 实习生，熟悉 Python 数据清洗", "label": "本地岗位记录"}],
    )

    page = account.get("/main.html")
    assert b"data-open-discovery" in page.data
    assert b"career-discovery.js" in page.data
    assert account.get("/api/career-discovery").get_json() == {}

    # No resume, no target, skipped constraints (no weekly_hours, no city)
    res = account.post("/api/career-discovery", json={"experience": "我学计算机，会 Python，参加过数学建模比赛，负责数据清洗和画图。"})
    assert res.status_code == 201
    body = res.get_json()
    assert body["mode"] == "rule_fallback"
    assert body["settings_url"] == "/system-settings"
    assert body["status"] == "exploratory"
    assert any("未配置对话模型" in lim for lim in body["limitations"])
    titles = [d["title"] for d in body["directions"]]
    assert "数据分析" in titles
    assert "Python 开发" in titles
    for d in body["directions"]:
        assert d["quote"] in "我学计算机，会 Python，参加过数学建模比赛，负责数据清洗和画图。"
        assert d["job_evidence_ids"]
        assert d["status"] == "exploratory"


def test_discovery_rule_fallback_insufficient_when_job_library_empty(make_account, monkeypatch):
    account = make_account("discovery-fallback-empty")
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("", "", ""))
    monkeypatch.setattr(discovery, "job_examples", lambda title: [])

    res = account.post("/api/career-discovery", json={"experience": "我参加过数学建模比赛，主要写脚本和整理数据。"})
    assert res.status_code == 201
    body = res.get_json()
    assert body["mode"] == "rule_fallback"
    assert body["status"] == "insufficient_evidence"
    assert any("本地岗位库" in lim for lim in body["limitations"])
    assert body["followup_questions"]


def test_discovery_followup_constraint_change_and_defer(make_account, monkeypatch):
    account = make_account("discovery-followup")
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("", "", ""))
    monkeypatch.setattr(
        discovery,
        "job_examples",
        lambda title: [{"id": f"local-{title}", "source": "local#1", "text": f"上海 {title} 岗位要求 Python 与数据清洗", "label": "本地岗位记录"}],
    )

    # Initial brief experience (only 1 signal: 社团/活动)
    first = account.post("/api/career-discovery", json={
        "experience": "我参加过社团活动组织，每周大概有 4 小时。",
        "constraints": {"weekly_hours": 4, "city": "北京"},
    })
    assert first.status_code == 201
    d1 = first.get_json()
    disc_id = d1["discovery_id"]
    first_question = d1["followup_questions"][0]
    assert "活动与用户运营" in [d["title"] for d in d1["directions"]]

    # Follow-up answer introduces Python & 数据清洗 -> changes candidate set & does not repeat answered question
    second = account.post("/api/career-discovery/followup", json={
        "discovery_id": disc_id,
        "answers": [{"question": first_question, "answer": "其实我还用 Python 写了脚本做数据清洗和可视化画图"}],
    })
    assert second.status_code == 200
    d2 = second.get_json()
    assert d2["discovery_id"] == disc_id
    assert d2["revision"] == 2
    assert first_question not in d2["followup_questions"]
    assert "数据分析" in [d["title"] for d in d2["directions"]]
    assert "补充回答" in d2["changes_summary"]

    # Constraint change: weekly_hours 4 -> 1, city 北京 -> 武汉
    third = account.post("/api/career-discovery/followup", json={
        "discovery_id": disc_id,
        "constraints": {"weekly_hours": 1, "city": "武汉"},
    })
    assert third.status_code == 200
    d3 = third.get_json()
    assert d3["constraints"]["weekly_hours"] == 1
    assert d3["constraints"]["city"] == "武汉"
    assert all(d["hours"] <= 1 for d in d3["directions"])
    assert "1 小时" in d3["changes_summary"]
    assert "武汉" in d3["changes_summary"]

    # Defer action via /defer and via /select action="defer"
    deferred = account.post("/api/career-discovery/defer", json={"reason": "先看两份 JD 再决定"})
    assert deferred.status_code == 200
    d4 = deferred.get_json()
    assert d4["deferred"] is True
    assert d4["decision_status"] == "deferred"
    assert "selected_title" not in d4

    # Also test action="defer" on /select
    deferred2 = account.post("/api/career-discovery/select", json={"action": "defer", "reason": "暂缓"})
    assert deferred2.status_code == 200
    assert deferred2.get_json()["decision_status"] == "deferred"


def test_report_handoff_without_saved_resume(make_account, monkeypatch):
    account = make_account("discovery-no-resume-report")
    no_exp_account = make_account("no-resume-no-discovery")

    # Without saved resume AND without discovery -> resume-source is None, report start returns 400
    assert no_exp_account.get("/api/career-report/resume-source").get_json()["source"] is None
    blocked = no_exp_account.post("/api/career-report/generate/start", json={"workflow": {"targets": ["数据分析"]}})
    assert blocked.status_code == 400
    assert "简历" in blocked.get_json()["message"]

    # Complete discovery without a saved resume, then confirm a direction
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("", "", ""))
    monkeypatch.setattr(
        discovery,
        "job_examples",
        lambda title: [{"id": f"local-{title}", "source": "local#1", "text": f"{title} 实习岗位", "label": "本地岗位记录"}],
    )
    res = account.post("/api/career-discovery", json={"experience": "我学计算机，会 Python，做过数据清洗和可视化项目。"})
    assert res.status_code == 201
    title = res.get_json()["directions"][0]["title"]
    assert account.post("/api/career-discovery/select", json={"title": title}).status_code == 200

    # Now /api/career-report/resume-source exposes the synthesized self-reported discovery source
    rs = account.get("/api/career-report/resume-source").get_json()
    assert rs["source"] is not None
    assert rs["source"]["id"] == "discovery"
    assert rs["source"]["kind"] == "discovery"
    assert "用户探索自述" in rs["source"]["title"]
    assert title in rs["source"]["targets"]

    # Starting a report passes the resume-required gate and starts a job with synthesized resume memory
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("https://model.example", "test-key", "test-model"))
    captured = {}

    def fake_run_job(username, job_id, report_id, profile_payload, role_payload, focus_role_id, runtime_llm):
        captured["profile_payload"] = profile_payload

    monkeypatch.setattr(report_api, "_run_career_report_job", fake_run_job)
    start_res = account.post("/api/career-report/generate/start", json={
        "resume_source_id": "discovery",
        "workflow": {"targets": [title], "preferences": "武汉"},
    })
    assert start_res.status_code == 200, start_res.get_json()
    assert start_res.get_json()["job_id"]
    resume_mem = captured["profile_payload"]["agent_memory"]["resume_memory"]
    assert "用户探索自述（暂无正式简历）" in resume_mem["resume_source_text"]
    assert "数据清洗" in resume_mem["resume_source_text"]


def test_discovery_can_start_with_saved_resume_only(make_account, monkeypatch):
    account = make_account("discovery-resume-only")
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("", "", ""))
    monkeypatch.setattr(
        discovery,
        "job_examples",
        lambda title: [{"id": f"local-{title}", "source": "local#1", "text": f"{title} 岗位", "label": "本地岗位记录"}],
    )

    # Save a resume draft for this user via resume editor API or directly via user state
    from services import user_state
    state = user_state._load_user_state(account.email)
    state["resume_profile"] = {
        "resume_source_text": "项目经历：使用 Python 与 SQL 完成校园消费数据清洗和可视化看板搭建。",
    }
    user_state._save_user_state(account.email, state)

    res = account.post("/api/career-discovery", json={"experience": "", "use_resume": True})
    assert res.status_code == 201
    body = res.get_json()
    assert body["use_resume"] is True
    assert body["status"] == "exploratory"
    assert any(d["title"] == "数据分析" for d in body["directions"])
