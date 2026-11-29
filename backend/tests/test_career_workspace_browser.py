"""Opt-in browser acceptance against the local app and an isolated recruitment page."""

from contextlib import contextmanager
import json
import os
from threading import Thread

import pytest


@pytest.fixture
def browser():
    executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
    if not executable:
        pytest.skip("Set PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH to run browser acceptance.")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch(executable_path=executable, headless=True)
        try:
            yield chromium
        finally:
            chromium.close()


@contextmanager
def local_site(app):
    from werkzeug.serving import make_server

    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_workspace_exploration_resume_and_agent_continuation(browser, server, make_account, monkeypatch):
    from playwright.sync_api import expect
    from backend.advisor.harness import ModelTurn, ToolCallRequest
    from services import discovery, llm_env, mock_interview

    account = make_account("browser-career")
    monkeypatch.setattr(llm_env, "chat_runtime", lambda: ("", "", ""))
    monkeypatch.setattr(discovery, "job_examples", lambda _: [{
        "id": "fixture-jd-1", "source": "fixture#jd-1", "label": "验收用岗位记录",
        "text": "数据分析实习生，使用 Python 和 SQL 完成数据清洗与可视化。",
    }])
    service = server.app.extensions["career_agent_service"]

    class TestModel:
        def generate(self, messages, _tools):
            if not any(message.get("role") == "tool" for message in messages):
                return ModelTurn(tool_calls=[
                    ToolCallRequest(name="read_career_context", arguments={}),
                    ToolCallRequest(name="request_user_input", arguments={"prompt": "本周可以投入几小时？"}),
                ])
            return ModelTurn(content="已记录本周可用时间。")

    monkeypatch.setattr(service, "model_factory", TestModel)
    draft = account.post("/api/resume-editor/drafts", json={
        "title": "验收简历", "contact": {"name": "验收学生"},
        "sections": [{"title": "项目经历", "content": "- 原始项目"}],
    }).get_json()
    interview = account.post(mock_interview.API, json={
        "role": "数据分析实习生", "questions": ["如何核对清洗后的数据？"],
    }).get_json()
    qid = interview["current"]
    session_path = f"{mock_interview.API}/{interview['id']}"
    answer_path = f"{session_path}/answers/{qid}"
    account.post(answer_path, json={"text": "我会检查缺失值和重复行。"})
    account.post(f"{session_path}/finish")
    assert account.post(f"{answer_path}/growth", json={
        "title": "记录数据清洗结果", "requirement": "数据清洗", "hours": 1,
        "deliverable": "运行日志", "acceptance_criteria": "包含去重前后行数和核对方法",
    }).status_code == 200
    session_cookie = account.client.get_cookie(server.app.config["SESSION_COOKIE_NAME"])
    with local_site(server.app) as url, browser.new_context() as context:
        context.add_cookies([{"name": session_cookie.key, "value": session_cookie.value, "url": url}])
        context.add_init_script(
            f'localStorage.setItem("dp_workspace_guide_v9_{account.email}", "done")'
        )
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(url + "/") else route.abort())
        page = context.new_page()
        page.goto(url + "/main.html?acceptance=workspace#dashboard", wait_until="domcontentloaded")
        card = page.locator("#careerContinue")
        expect(card.get_by_role("button")).to_have_count(2)
        card.get_by_role("button", name="继续任务").click()
        expect(page.locator("#mock-interview")).to_be_visible()
        expect(page.get_by_label("成果说明")).to_be_visible()
        page.goto(url + "/main.html?acceptance=workspace#dashboard", wait_until="domcontentloaded")
        page.get_by_role("button", name="探索我的职业方向").click()
        page.locator("#discoveryForm textarea[name=experience]").fill("我在数学建模比赛中用 Python 清洗数据，负责处理缺失值和绘图。")
        page.get_by_role("button", name="开始探索").click()
        expect(page.get_by_text("验收用岗位记录", exact=False).first).to_be_attached()
        candidate = page.locator(".discovery-card").filter(has_text="数据分析").first
        candidate.get_by_role("button", name="选择这个方向").click()
        expect(page.locator("#reportWorkflowTargets")).to_have_value("数据分析")
        page.goto(url + "/main.html#dashboard", wait_until="domcontentloaded")
        page.get_by_role("button", name="职业决策助手").click()
        page.locator("#careerAgentGoal textarea").fill("规划数据分析实习准备")
        page.get_by_role("button", name="开始任务").click()
        expect(page.get_by_role("heading", name="等待补充信息")).to_be_visible()
        page.reload(wait_until="domcontentloaded")
        page.get_by_role("button", name="职业决策助手").click()
        answer = page.get_by_label("本周可以投入几小时？")
        answer.fill("每周两小时")
        page.get_by_role("button", name="提交并继续").click()
        expect(page.get_by_text("已记录本周可用时间。")).to_be_visible()
        page.get_by_role("button", name="关闭职业决策助手").click()
        plan = page.locator("#careerPlanDialog")
        page.set_viewport_size({"width": 390, "height": 900})
        card.get_by_role("button", name="管理计划").click()
        expect(plan.get_by_role("heading", name="管理计划")).to_be_visible()
        expect(card.locator("input, select, textarea")).to_have_count(0)
        assert plan.evaluate("dialog => dialog.scrollWidth <= dialog.clientWidth")
        plan.get_by_label("本周可用工时（小时）").fill("1.5")
        plan.get_by_role("button", name="预览调整").click()
        expect(plan.get_by_text("本周可用 1.5 小时")).to_be_visible()
        expect(plan.get_by_text("记录数据清洗结果 · 保留 1 小时")).to_be_visible()
        plan.get_by_role("button", name="关闭计划管理").click()
        card.get_by_role("button", name="确认计划调整").click()
        expect(plan.get_by_text("记录数据清洗结果 · 保留 1 小时")).to_be_visible()
        plan.get_by_role("button", name="暂不调整").click()
        expect(plan).to_be_hidden()
        card.get_by_role("button", name="管理计划").click()
        plan.get_by_text("复核安排", exact=True).click()
        plan.get_by_label("更新后的岗位要求").fill("补充清洗前后数据质量指标")
        plan.get_by_role("button", name="预览岗位变化").click()
        expect(plan.get_by_text("用户报告岗位要求变化：补充清洗前后数据质量指标", exact=False)).to_be_visible()
        plan.get_by_role("button", name="暂不调整").click()
        card.get_by_role("button", name="管理计划").click()
        plan.get_by_text("复核安排", exact=True).click()
        plan.get_by_label("下次复核日期").fill("2020-01-01")
        plan.get_by_role("button", name="设置日期").click()
        plan.get_by_role("button", name="确认应用").click()
        card.get_by_role("button", name="复核计划").click()
        plan.get_by_role("button", name="开始到期复核").click()
        expect(plan.get_by_text("复核日期 2020-01-01 已到", exact=False)).to_be_visible()
        plan.get_by_role("button", name="确认应用").click()
        expect(plan).to_be_hidden()
        page.set_viewport_size({"width": 1160, "height": 900})

        page.goto(url + f"/main.html?session={interview['id']}#mock-interview", wait_until="domcontentloaded")
        page.get_by_label("成果说明").fill("用脚本对照原始表，去除三条重复行，并复查清洗后的 97 条记录。")
        page.get_by_role("button", name="核对后确认成果").click()
        page.get_by_role("button", name="写回职业证据").click()
        page.get_by_role("button", name="用这项证据更新简历").click()
        page.get_by_role("button", name="预览修改").click()
        expect(page.get_by_text("+ 数据清洗：用脚本", exact=False)).to_be_visible()
        assert account.get(f"/api/resume-editor/drafts/{draft['id']}").get_json()["revision"] == 1
        page.get_by_role("button", name="确认保存新版本").click()
        expect(page.get_by_text("已保存为第 2 版。")).to_be_visible()
        history = account.get(f"/api/resume-editor/drafts/{draft['id']}/history").get_json()
        assert history["revision_history"][0]["revision"] == 1
        page.get_by_role("button", name="复练原题").click()
        expect(page.locator("#miQuestionText")).to_have_text("如何核对清洗后的数据？")


def test_recruitment_opens_local_queue_without_loading_conversion_metrics(browser, server, make_account):
    from playwright.sync_api import expect

    account = make_account("browser-recruitment")
    session = account.client.get_cookie(server.app.config["SESSION_COOKIE_NAME"])
    with local_site(server.app) as url, browser.new_context() as context:
        context.add_cookies([{"name": session.key, "value": session.value, "url": url}])
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(url + "/") else route.abort())
        page = context.new_page()
        requested = []
        page.on("request", lambda request: requested.append(request.url))
        page.goto(url + "/recruitment", wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name="进度概览")).to_be_visible()
        overview = page.locator("#rpOverview")
        expect(overview.locator(".rp-funnel-label")).to_have_text(["全网抓取", "规则清洗", "AI评估", "待审批", "待准备", "材料已准备"])
        expect(overview.locator("[data-progress]")).to_have_text(["0"] * 6)
        expect(overview.locator(".rp-funnel-arrow")).to_have_count(5)
        expect(overview.locator(".rp-funnel-arrow").first).to_be_visible()
        expect(overview.locator(".rp-funnel-tile .rp-icon-tile")).to_have_count(6)
        expect(overview.locator(".rp-funnel-tile").first).to_have_css("border-top-width", "2px")
        expect(page.get_by_role("heading", name="求职流程")).to_be_visible()
        expect(page.get_by_role("heading", name="岗位状态看板")).to_be_visible()
        expect(page.get_by_text("确认发送率", exact=True)).to_have_count(0)
        page.locator("#rpRail").get_by_role("button", name="投递队列").click()
        expect(page.get_by_role("heading", name="投递执行台")).to_be_visible()
        assert not any(request.endswith("/funnel") for request in requested)


def test_bridge_fills_browser_draft_without_platform_click_or_submit(browser, monkeypatch):
    from services import recruitment_chrome as chrome

    url = "https://www.zhipin.com/job_detail/qa-fixture.html"
    with browser.new_context() as context:
        context.route("**/*", lambda route: route.fulfill(content_type="text/html", body="""
            <form><button type="button" class="btn-startchat">立即沟通</button>
            <textarea id="chat-input"></textarea><button type="submit">发送</button></form>
            <script>
              window.actions = [];
              for (const event of ["click", "keydown", "submit"]) {
                document.addEventListener(event, event => { actions.push(event.type); event.preventDefault(); });
              }
            </script>
        """) if route.request.url == url else route.abort())
        page = context.new_page()

        class LocalBridge:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def get(self, path, **kwargs):
                return chrome.httpx.Response(
                    200, request=chrome.httpx.Request("GET", "http://localhost" + path),
                    json={"connected": True, "targetId": "a" * 32},
                )

        monkeypatch.setattr(chrome.httpx, "Client", lambda **_: LocalBridge())
        monkeypatch.setattr(chrome.ChromeTab, "navigate", lambda _tab, target, timeout: page.goto(target))
        monkeypatch.setattr(chrome.ChromeTab, "read", lambda _tab, expr, timeout: (
            {"url": url, "title": "", "verification": False, "bossAuth": "ready"}
            if expr == chrome.SNAPSHOT else json.loads(page.evaluate(expr))
        ))
        monkeypatch.setattr(chrome, "platform_session", lambda *_: "ready")
        greeting = "这是一条浏览器验收草稿。"
        response = chrome.open_platform_draft_chat("boss", url, greeting)
        assert response["status"] == "draft_filled"
        assert page.locator("#chat-input").input_value() == greeting
        assert page.evaluate("window.actions") == []

        def navigate_to_existing(_tab, target, timeout):
            page.goto(target)
            page.locator("#chat-input").fill("现有草稿")

        monkeypatch.setattr(chrome.ChromeTab, "navigate", navigate_to_existing)
        occupied = chrome.open_platform_draft_chat("boss", url, greeting)
        assert occupied["status"] == "draft_occupied"
        assert page.locator("#chat-input").input_value() == "现有草稿"
        assert page.evaluate("window.actions") == []
