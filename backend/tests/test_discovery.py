"""Discovery keeps personal evidence, time budgets and account ownership intact."""
import json

from services import discovery, llm_env


def test_discovery_grounding_and_account_isolation(make_account, monkeypatch):
    account = make_account("discoverer")
    outsider = make_account("other-discoverer")
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("https://model.example", "test", "test"))
    contexts = []
    result = {"directions": [{"title": title, "quote": "我为社团整理报名表", "reason": "值得探索数据核对工作",
        "question": "你喜欢核对数据吗？", "task": "复盘报名表的一个问题", "hours": 1,
        "deliverable": "一份复盘", "acceptance": "包含原始问题和核对步骤"}
        for title in ("数据运营", "活动运营")]}

    def fake_chat(*args, **kwargs):
        contexts.append(json.loads(args[3][0]["content"]))
        return result

    monkeypatch.setattr(discovery, "call_structured_chat", fake_chat)
    monkeypatch.setattr(discovery, "job_examples", lambda title: [{"text": "核对业务数据", "label": "本地记录"}])
    data = {"experience": "我为社团整理报名表，也负责核对重复报名。", "weekly_hours": 2}
    path = "/api/career-discovery"
    assert account.client.post(path, json=data).status_code == 403
    response = account.post(path, json=data)
    assert response.status_code == 201
    assert contexts[0]["personal_text"] == data["experience"]
    assert response.get_json()["directions"][0]["status"] == "hypothesis"
    assert account.get(path).get_json() == response.get_json()
    assert outsider.get(path).get_json() == {}
    assert outsider.post(path + "/select", json={"title": "数据运营"}).status_code == 400
    assert account.post(path + "/select", json={"title": "数据运营"}).get_json()["selected_title"] == "数据运营"
    saved = account.get(path).get_json()
    result["directions"][0]["quote"] = "我实现过分布式训练"
    assert account.post(path, json=data).status_code == 502
    assert account.get(path).get_json() == saved
    result["directions"][0]["quote"] = "我为社团整理报名表"
    result["directions"][0]["hours"] = 3
    assert account.post(path, json=data).status_code == 502
    assert account.post(path, json={**data, "weekly_hours": 0}).status_code == 400


def test_discovery_without_model_or_resume_remains_accessible(make_account):
    account = make_account("discovery-no-model")
    page = account.get("/main.html")
    assert b'data-open-discovery' in page.data
    assert b'career-discovery.js' in page.data
    assert account.get("/api/career-discovery").get_json() == {}
    assert account.post("/api/career-discovery", json={
        "experience": "我负责社团活动现场协调和整理报名表。", "weekly_hours": 2}).status_code == 400
