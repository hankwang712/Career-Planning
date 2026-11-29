"""岗位全链路流水线：临时库全链路 + 投递闸 + 漏斗口径 + 失败分诊 + 启发式校准。"""

import json
from pathlib import Path
import time

import pytest

API = "/api/job-market/collection"
PIPE = API + "/pipeline"

RESUME_TEXT = """求职意向：Python后端开发
工作经历
云杉科技 2021-2026 Python后端开发工程师（5年）
负责订单服务开发与维护，日常使用 Python、Flask、MySQL、Redis、Docker、Linux 交付服务。
从0到1搭建内部工具平台，覆盖率100%，上线后零事故。
精通Python异步编程，主导网关改造，人工智能方向数据处理经验丰富。
期望薪资：20k
"""

JOB_CUSTOM = {
    "title": "Python后端开发工程师", "company": "星河智能", "location": "北京",
    "salary": "25-40K", "experience": "3-5年", "education": "本科",
    "description": "负责后端服务开发。任职要求：Python、Flask、MySQL、Redis、Docker、Linux。提供技术培训与晋升通道。",
    "meta": {"skills": "Python, Flask, MySQL, Redis, Docker, Linux", "company_size": "20-99人",
             "funding": "天使轮", "industry": "人工智能", "category": "后端开发"},
}
JOB_MASS = {
    "title": "Java大数据工程师", "company": "云图数据", "location": "北京",
    "salary": "15-20K", "experience": "5-10年", "education": "本科",
    "description": "负责大数据平台建设。任职要求：Java、Spring、Kafka、Spark、Hadoop。",
    "meta": {"skills": "Java, Spring, Kafka, Spark, Hadoop", "company_size": "20-99人",
             "funding": "天使轮", "industry": "大数据", "category": "大数据"},
}
JOB_MASS_BIG = {**JOB_MASS, "company": "巨头网络", "meta": {**JOB_MASS["meta"], "company_size": "1000-9999人"}}
JOB_REJECTED = {
    "title": "销售代表", "company": "呼叫科技", "location": "北京", "salary": "8-10K",
    "experience": "1-3年", "education": "大专", "description": "负责电话销售与客户拓展。",
    "meta": {"company_size": "20-99人"},
}


def add_job(owner, key, spec, source="city_jobs"):
    from services import db
    with db._get_conn() as conn:
        conn.execute("""
            INSERT INTO recruitment_listings
                (owner, source, url_key, title, company, location, salary, description, experience, education, url, updated_at, profile)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'general')
        """, (owner.email, source, key, spec["title"], spec["company"], spec["location"], spec["salary"],
              spec["description"], spec["experience"], spec["education"], spec.get("url", ""), time.time()))
        conn.execute("""
            INSERT INTO recruitment_pipeline (owner, source, url_key, stage, follow_status, meta, updated_at)
            VALUES (?, ?, ?, 'collected', '新线索', ?, ?)
        """, (owner.email, source, key, json.dumps(spec.get("meta", {}), ensure_ascii=False), time.time()))
    return {"source": source, "url_key": key}


def set_baseline(server, owner, text=RESUME_TEXT, fingerprint="fp-baseline"):
    repo = server.app.extensions["chat_service"].documents.repository
    repo.save(owner.email, fingerprint, status="ready", content=text, source={"name": "基准简历.txt"})
    return fingerprint


def setup_account(server, make_account, prefix, *, mass_greeting="您好，我对贵司岗位很感兴趣，期待进一步沟通。",
                  threshold="B", rules=None):
    owner = make_account(prefix)
    baseline = set_baseline(server, owner)
    response = owner.post(PIPE + "/config", json={"baseline_resume_id": baseline,
                                                  "mass_greeting": mass_greeting, "threshold": threshold})
    assert response.status_code == 200, response.get_json()
    if rules is not None:
        assert owner.post(API + "/cleaning/save", json={"profile": "general", "rules": rules}).status_code == 200
    return owner


def run(owner, stage, **extra):
    response = owner.post(PIPE + "/run", json={"stage": stage, **extra})
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def job(owner, identity):
    response = owner.get(PIPE + "/job", query_string=identity)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def test_config_defaults_and_validation(make_account):
    owner = make_account("pipeline-config")
    settings = owner.get(PIPE + "/config").get_json()
    assert settings["settings"]["threshold"] == "B"
    assert settings["settings"]["auto_deliver_grades"] == ["C", "D", "F"]
    assert settings["settings"]["mass_apply_max_headcount"] == 1000
    assert settings["settings"]["dry_run"] is True
    assert settings["heuristic_active"] is True
    assert settings["resume_baseline"]["enabled"] is False
    assert owner.post(PIPE + "/config", json={"threshold": "D"}).status_code == 400
    assert owner.post(PIPE + "/config", json={"dry_run": False}).status_code == 400
    assert owner.post(PIPE + "/config", json={"auto_deliver_grades": []}).status_code == 400
    assert owner.post(PIPE + "/config", json={"baseline_resume_id": "missing"}).status_code == 400
    assert owner.post(PIPE + "/config", json={"mass_apply_max_headcount": 5000}).status_code == 200


def test_seed_idempotent_and_rail(make_account):
    owner = make_account("pipeline-seed")
    first = owner.post(PIPE + "/seed", json={"city": "北京", "limit": 5})
    assert first.status_code == 200
    assert first.get_json()["imported"] == 5
    again = owner.post(PIPE + "/seed", json={"city": "北京", "limit": 5})
    assert again.get_json()["imported"] == 5
    funnel = owner.get(PIPE + "/funnel").get_json()
    assert funnel["stages"][0]["count"] == 5
    rail = owner.get(PIPE + "/rail").get_json()
    scraping = next(step for step in rail["steps"] if step["key"] == "scraping")
    assert scraping["config_state"] == "configured"
    assert rail["resume_baseline"]["enabled"] is False
    jobs = owner.get(PIPE + "/jobs?tab=all").get_json()
    assert jobs["total"] == 5 and jobs["counts"]["all"] == 5
    assert all(item["source"] == "city_jobs" for item in jobs["items"])


def test_manual_clean_uses_saved_jd_criteria_and_continues_through_batches(make_account, monkeypatch):
    from services import recruitment_pipeline as pipeline

    owner = make_account("manual-clean")
    review = add_job(owner, "a-review", JOB_CUSTOM)
    rejected = add_job(owner, "b-rejected", JOB_CUSTOM)
    passed = add_job(owner, "c-passed", JOB_MASS)
    hard_rejected = add_job(owner, "d-hard-rejected", JOB_REJECTED)
    rule = {"keyword": "后端开发", "condition": "never", "desc": "服务端开发是岗位主要职责时命中"}
    assert owner.post(API + "/cleaning/save", json={"profile": "general", "rules": {
        "title_exclusions": ["销售"], "ai_scout_rules": [rule],
    }}).status_code == 200
    assert job(owner, rejected)["stage"] == "collected"
    runtime = ("https://example.test", "key", "cleaner")
    monkeypatch.setattr(pipeline.llm_env, "recruitment_cleaner_runtime", lambda: runtime)
    monkeypatch.setattr(pipeline, "LLM_BATCH_LIMIT", 1)
    verdicts = iter([
        {"verdict": "review", "reason": "职责待核实"},
        {"verdict": "rejected", "rule": "后端开发", "evidence": "负责后端服务开发"},
        {"verdict": "passed"},
    ])

    def screen(active_runtime, jd, rules):
        assert active_runtime == runtime
        assert jd["description"] and rules.ai_scout_rules[0].model_dump() == rule
        return next(verdicts)

    monkeypatch.setattr(pipeline.ai, "screen", screen)
    first = run(owner, "clean", use_cleaner=True)
    assert first["counts"]["review"] == 1 and first["next_cursor"] == ["city_jobs", "a-review"]
    second = run(owner, "clean", use_cleaner=True, after=first["next_cursor"])
    assert second["counts"]["rejected"] == 1 and second["next_cursor"] == ["city_jobs", "b-rejected"]
    third = run(owner, "clean", use_cleaner=True, after=second["next_cursor"])
    assert third["counts"]["passed"] == 1 and third["counts"]["rejected"] == 1
    assert third["next_cursor"] is None
    assert job(owner, review)["cleaning_status"] == "review"
    assert job(owner, rejected)["stage"] == job(owner, hard_rejected)["stage"] == "rejected"
    tally = {row["url_key"]: row["cleaning_reason"] for row in owner.get(PIPE + "/jobs?tab=rejected").get_json()["items"]}
    assert "负责后端服务开发" in tally[rejected["url_key"]]
    assert job(owner, passed)["stage"] == "cleaned"
    counts = {stage["key"]: stage["count"] for stage in owner.get(PIPE + "/funnel").get_json()["stages"]}
    assert counts["cleaned"] == 1 and counts["evaluated"] == 0

    assert owner.post(API + "/cleaning/save", json={"profile": "general", "rules": {}}).status_code == 200
    assert run(owner, "clean", use_cleaner=True)["counts"]["passed"] == 4
    assert job(owner, rejected)["stage"] == "cleaned"


def test_cleaning_releases_database_during_model_call_and_skips_changed_rules(make_account, monkeypatch):
    import sqlite3
    from services import db, recruitment_pipeline as pipeline

    owner = make_account("cleaning-concurrent")
    identity = add_job(owner, "concurrent", JOB_CUSTOM)
    assert owner.post(API + "/cleaning/save", json={"rules": {
        "ai_scout_rules": [{"keyword": "后端开发", "condition": "never"}],
    }}).status_code == 200
    assert owner.get(PIPE + "/cleaning/queue").get_json() == {"total": 1}
    monkeypatch.setattr(pipeline.llm_env, "recruitment_cleaner_runtime", lambda: ("https://example.test", "key", "cleaner"))
    updated = []

    def screen(*_):
        with sqlite3.connect(db.DB_PATH, timeout=0) as other, sqlite3.connect(db.DB_PATH, timeout=0) as reader:
            other.execute("BEGIN IMMEDIATE")
            other.execute("UPDATE recruitment_cleaning_profiles SET rules='{}' WHERE owner=?", (owner.email,))
            reader.row_factory = sqlite3.Row
            assert pipeline.funnel_payload(reader, owner.email)["stages"][0]["count"] == 1
        updated.append(True)
        return {"verdict": "rejected", "reason": "过时的结果"}

    monkeypatch.setattr(pipeline.ai, "screen", screen)
    result = run(owner, "clean", use_cleaner=True, limit=1)
    assert updated == [True] and result["counts"]["skipped"] == 1
    assert job(owner, identity)["stage"] == "collected"
    assert run(owner, "clean", use_cleaner=True, limit=1)["counts"]["passed"] == 1


def test_zhilian_summary_is_not_used_for_semantic_cleaning_or_evaluation(make_account, monkeypatch):
    from services import db, recruitment, recruitment_pipeline as pipeline

    owner = make_account("pipeline-zhilian-jd")
    url = "https://www.zhaopin.com/jobdetail/pipeline-detail"
    with db._get_conn() as conn:
        recruitment.save_rows(conn, owner.email, "zhilian", [{
            "url": url, "title": "Agent 开发", "description": "1-1.2万\n大专\n3-5年\nAGENT\nRAG",
            "education": "大专", "experience": "3-5年",
        }])
    identity = {"source": "zhilian", "url_key": url}
    assert owner.get(PIPE + "/jobs").get_json()["items"][0]["jd_missing"]
    assert job(owner, identity)["description"] == ""
    assert owner.post(API + "/ai/run/match", json={"source": "zhilian", "url": url, "profile": "general"}).status_code == 409

    endpoint = API + "/cleaning/save"
    assert owner.post(endpoint, json={"rules": {"require_education": ["本科"]}}).status_code == 200
    assert run(owner, "clean", use_cleaner=True)["counts"]["rejected"] == 1
    assert "大专" in job(owner, identity)["cleaning_reason"]
    assert owner.post(endpoint, json={"rules": {}}).status_code == 200
    assert run(owner, "clean", use_cleaner=True)["counts"]["passed"] == 1
    assert run(owner, "evaluate")["counts"]["missing_jd"] == 1

    rule = {"keyword": "销售", "condition": "never"}
    assert owner.post(endpoint, json={"rules": {"ai_scout_rules": [rule]}}).status_code == 200
    calls = []
    monkeypatch.setattr(pipeline.llm_env, "recruitment_cleaner_runtime", lambda: ("https://example.test", "key", "cleaner"))

    def screen(runtime, jd, rules):
        calls.append(jd["description"])
        return {"verdict": "passed"}

    monkeypatch.setattr(pipeline.ai, "screen", screen)
    assert run(owner, "clean", use_cleaner=True)["counts"]["review"] == 1
    assert not calls and job(owner, identity)["follow_status"] == "待补齐 JD"

    full_jd = "岗位职责\n负责 Agent 工具调用和任务编排。\n任职要求\n熟悉 Python。"
    monkeypatch.setenv("CAREER_RECRUITMENT_USE_LOCAL_CHROME", "1")
    monkeypatch.setattr(recruitment, "read_zhilian_detail", lambda _: ("ready", full_jd))
    assert owner.post(API + "/jobs/zhilian/detail", json={"url": url}).get_json()["description"] == full_jd
    assert not job(owner, identity)["jd_missing"] and job(owner, identity)["description"] == full_jd
    assert run(owner, "clean", use_cleaner=True)["counts"]["passed"] == 1
    assert calls == [full_jd] and run(owner, "evaluate")["counts"]["screened"] == 1


def test_full_pipeline_heuristic_chain(server, make_account):
    owner = setup_account(server, make_account, "pipeline-full", rules={"title_exclusions": ["销售"]})
    custom = add_job(owner, "t:custom", JOB_CUSTOM)
    mass = add_job(owner, "t:mass", JOB_MASS)
    big = add_job(owner, "t:big", JOB_MASS_BIG)
    rejected = add_job(owner, "t:rejected", JOB_REJECTED)

    result = run(owner, "clean")
    assert result["counts"]["rejected"] == 1 and result["counts"]["passed"] == 3
    assert job(owner, rejected)["stage"] == "rejected"
    assert job(owner, rejected)["follow_status"] == "清洗淘汰"

    result = run(owner, "evaluate")
    assert result["mode"] == "heuristic" and result["counts"]["screened"] == 3 and result["counts"]["deep"] == 1
    custom_row, mass_row, big_row = job(owner, custom), job(owner, mass), job(owner, big)
    assert custom_row["grade"] in ("A", "B") and custom_row["review_type"] == "custom"
    assert mass_row["grade"] == "C" and mass_row["review_type"] == "mass"
    assert big_row["review_type"] == "mass"
    assert custom_row["stage"] == "deep"
    assert set(custom_row["screen_payload"]["scores"]) == {
        "role_match", "skills_align", "seniority", "compensation",
        "interview_prob", "company_stage", "market_fit", "growth"}
    assert custom_row["screen_payload"]["mode"] == "heuristic"
    funnel = owner.get(PIPE + "/funnel").get_json()
    by_key = {item["key"]: item["count"] for item in funnel["stages"]}
    assert by_key == {"crawled": 4, "cleaned": 3, "evaluated": 3, "pending": 0, "ready": 0,
                      "prepared": 0, "draft_filled": 0, "delivered": 0, "replied": 0, "interview": 0,
                      "offer_received": 0, "rejected": 0, "withdrawn": 0, "unknown": 0}

    deep = custom_row["deep_payload"]
    assert set(deep) >= {"extracted_skills", "ats_ability_analysis", "resume_audit", "dream_picture",
                         "strong_fit_assessment", "risk_red_flags", "deep_action_plan"}
    assert deep["mode"] == "heuristic" and deep["missing_skills"] == []
    assert job(owner, mass)["stage"] == "screened"
    assert not mass_row["deep_payload"]

    result = run(owner, "rewrite")
    assert result["processed"] == 1
    rewrite = job(owner, custom)["rewrite_payload"]
    markdown = rewrite["markdown"]
    assert "云杉科技 2021-2026" in markdown
    assert "精通" not in markdown and "100%" not in markdown
    assert "从0到1搭建" not in markdown and "零事故" not in markdown
    assert "熟练掌握" in markdown and "99%+" in markdown and "参与搭建" in markdown and "极低事故率" in markdown
    assert rewrite["downgrades"] and rewrite["contract"]["experience_preserved"] is True
    assert job(owner, custom)["follow_status"] == "简历人工复核"

    result = run(owner, "greet")
    assert result["counts"]["queued"] == 1 and result["counts"]["approval"] == 2
    custom_row, mass_row, big_row = job(owner, custom), job(owner, mass), job(owner, big)
    assert custom_row["stage"] == "approval" and custom_row["follow_status"] == "简历人工复核"
    assert custom_row["delivery_payload"]["gate_ok"] is False
    greeting = custom_row["greeting_payload"]["text"]
    assert 150 <= len(greeting) <= 250 and custom_row["greeting_payload"]["legal"] is True
    assert mass_row["stage"] == "queued" and mass_row["follow_status"] == "待投递"
    assert mass_row["greeting_payload"]["mode"] == "manual"
    assert big_row["stage"] == "approval" and big_row["follow_status"] == "海投人工复核"
    assert "1000" in big_row["delivery_payload"]["reason"]

    tabs = owner.get(PIPE + "/jobs?tab=approval").get_json()
    assert tabs["total"] == 2 and tabs["counts"]["queued"] == 1
    assert owner.get(PIPE + "/jobs?tab=queued").get_json()["total"] == 1
    assert owner.get(PIPE + "/jobs?q=云图").get_json()["total"] == 1

    assert owner.post(PIPE + "/approve", json={**custom, "decision": "approve"}).get_json()["stage"] == "queued"
    assert job(owner, custom)["approval"] == "approved"
    rail = owner.get(PIPE + "/rail").get_json()
    delivery = next(step for step in rail["steps"] if step["key"] == "delivering")
    assert (delivery["pending"], delivery["prepared"]) == (2, 0)

    response = owner.post(PIPE + "/deliver_dry", json={"ids": [custom, mass]})
    assert response.status_code == 200
    body = response.get_json()
    assert body["prepared"] == 2 and body["delivered"] == 0 and body["failed"] == 0
    assert len(body["packages"]) == 2
    package = next(item for item in body["packages"] if item["url_key"] == custom["url_key"])
    assert package["resume_markdown"] and package["greeting"] and package["mode"] == "dry-run"
    assert job(owner, custom)["stage"] == "delivered" and job(owner, custom)["follow_status"] == "材料已准备"
    assert job(owner, mass)["stage"] == "delivered"
    rail = owner.get(PIPE + "/rail").get_json()
    delivery = next(step for step in rail["steps"] if step["key"] == "delivering")
    assert (delivery["pending"], delivery["prepared"]) == (0, 2)

    # Old dry-run archives also remain prepared until the user confirms sending.
    from services import db, recruitment_pipeline
    with server.app.app_context():
        with db._get_conn() as conn:
            legacy = job(owner, custom)["delivery_payload"]
            legacy.update(status="delivered", delivered_at=time.time())
            conn.execute("UPDATE recruitment_pipeline SET delivery_payload=? WHERE owner=? AND source=? AND url_key=?",
                         (json.dumps(legacy), owner.email, custom["source"], custom["url_key"]))
        assert recruitment_pipeline.planning_outcome_context(owner.email) == []
    assert job(owner, custom)["application_status"] == "prepared"
    funnel = owner.get(PIPE + "/funnel").get_json()
    by_key = {item["key"]: item["count"] for item in funnel["stages"]}
    assert by_key["prepared"] == 2 and by_key["delivered"] == 0 and by_key["ready"] == 0 and by_key["pending"] == 1
    assert funnel["delivery_rate"] == 0
    assert owner.post(PIPE + "/application-outcome", json={**custom, "outcome": "sent"}).status_code == 200
    sent_at = job(owner, custom)["delivery_payload"]["sent_confirmed_at"]
    assert owner.post(PIPE + "/application-outcome", json={**custom, "outcome": "sent"}).status_code == 200
    assert job(owner, custom)["delivery_payload"]["sent_confirmed_at"] == sent_at
    assert owner.post(PIPE + "/application-outcome", json={**custom, "outcome": "replied"}).status_code == 200
    assert owner.post(PIPE + "/application-outcome", json={**custom, "outcome": "interview"}).status_code == 200
    funnel = owner.get(PIPE + "/funnel").get_json()
    by_key = {item["key"]: item["count"] for item in funnel["stages"]}
    assert by_key["delivered"] == by_key["replied"] == by_key["interview"] == 1
    assert funnel["delivery_rate"] == round(1 / 3 * 100)
    assert job(owner, custom)["application_status"] == "interview"
    other = make_account("pipeline-other-outcomes")
    assert other.post(PIPE + "/application-outcome", json={**custom, "outcome": "sent"}).status_code == 404
    with server.app.app_context():
        observations = recruitment_pipeline.planning_outcome_context(owner.email)
        assert len(observations) == 1 and observations[0]["status"] == "interview"
        assert recruitment_pipeline.planning_outcome_context(other.email) == []
    counts = owner.get(PIPE + "/jobs").get_json()["counts"]
    assert sum(counts[tab] for tab in ("rejected", "in_progress", "reeval", "approval", "queued", "delivered", "failed")) == counts["all"]

    csv_response = owner.post(PIPE + "/deliver_dry", json={"ids": [], "format": "csv"})
    assert csv_response.status_code == 200 and csv_response.mimetype == "text/csv"


def test_mass_empty_master_goes_to_manual_review(server, make_account):
    owner = setup_account(server, make_account, "pipeline-mass-empty", mass_greeting="")
    identity = add_job(owner, "t:mass", JOB_MASS)
    run(owner, "clean")
    run(owner, "screen")
    result = run(owner, "greet")
    assert result["counts"]["mass_review"] == 1
    row = job(owner, identity)
    assert row["stage"] == "approval" and row["follow_status"] == "海投人工复核"
    assert row["greeting_payload"] == {}
    assert owner.post(PIPE + "/queue", json=identity).status_code == 409


def test_delivery_gate_units(make_account):
    from services.recruitment_pipeline import PipelineConfig, delivery_gate, grade_meets_threshold
    config = PipelineConfig()
    assert grade_meets_threshold("A", "B") and grade_meets_threshold("B", "B")
    assert not grade_meets_threshold("C", "B") and grade_meets_threshold("C", "C")
    assert not grade_meets_threshold("", "C")
    ok, reason = delivery_gate(config, "", "mass", "20-99人")
    assert not ok and "评级缺失" in reason
    ok, reason = delivery_gate(config, "C", "mass", "1000-9999人")
    assert not ok and "门槛" in reason
    ok, reason = delivery_gate(PipelineConfig(mass_apply_max_headcount=5000), "C", "mass", "1000-9999人")
    assert not ok, "规模区间必须按上限参与拦截"
    ok, _ = delivery_gate(config, "C", "mass", "20-99人")
    assert ok
    ok, reason = delivery_gate(config, "B", "custom", "20-99人")
    assert not ok and "白名单" in reason
    ok, reason = delivery_gate(config, "F", "mass", "", parse_failed=True)
    assert not ok and "解析失败" in reason


def test_threshold_routes_by_grade_only(server, make_account):
    owner = setup_account(server, make_account, "pipeline-threshold", threshold="B")
    identity = add_job(owner, "t:mass", JOB_MASS)
    run(owner, "clean")
    run(owner, "screen")
    assert job(owner, identity)["review_type"] == "mass"
    assert owner.post(PIPE + "/config", json={"threshold": "C"}).status_code == 200
    assert owner.post(PIPE + "/approve", json={**identity, "decision": "reeval"}).get_json()["stage"] == "reeval"
    assert job(owner, identity)["grade"] == ""
    run(owner, "screen")
    row = job(owner, identity)
    assert row["grade"] == "C" and row["review_type"] == "custom"


def test_combined_evaluation_finishes_previously_screened_jobs_within_batch_limit(server, make_account):
    owner = setup_account(server, make_account, "pipeline-evaluate-backlog")
    mass = add_job(owner, "t:mass", JOB_MASS)
    pending = add_job(owner, "t:pending", JOB_CUSTOM)
    run(owner, "clean")
    run(owner, "screen")
    assert job(owner, pending)["stage"] == "screened"
    fresh = add_job(owner, "t:fresh", JOB_CUSTOM)
    run(owner, "clean")

    result = run(owner, "evaluate", limit=1)
    assert result["processed"] == 1 and result["counts"]["screened"] == 0 and result["counts"]["deep"] == 1
    assert job(owner, pending)["stage"] == "deep"
    assert job(owner, mass)["stage"] == "screened"
    assert job(owner, fresh)["stage"] == "cleaned"

    result = run(owner, "evaluate", limit=1)
    assert result["processed"] == 1 and result["counts"]["screened"] == 1 and result["counts"]["deep"] == 1
    assert job(owner, fresh)["stage"] == "deep"
    assert run(owner, "evaluate")["processed"] == 0


def test_screen_parse_failed_never_fabricates_grade(server, make_account, monkeypatch):
    owner = setup_account(server, make_account, "pipeline-parse-fail")
    identity = add_job(owner, "t:custom", JOB_CUSTOM)
    run(owner, "clean")
    monkeypatch.setenv("AI_CHAT_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("AI_CHAT_API_KEY", "test-key")
    monkeypatch.setenv("AI_CHAT_MODEL", "test-model")
    # 启发式开关默认开启；本测试验证 LLM 解析失败路径，需显式切回模型模式
    assert owner.post(PIPE + "/config", json={"heuristic_mode": False}).status_code == 200
    from services import recruitment_pipeline as pipeline
    calls = []

    def broken(runtime, job, resume, config):
        calls.append(1)
        raise ValueError("模型输出不是合法 JSON")

    monkeypatch.setattr(pipeline, "_screen_llm", broken)
    result = run(owner, "evaluate")
    assert result["counts"]["parse_failed"] == 1 and result["counts"]["deep"] == 0
    assert len(calls) == 3, "解析失败应重试至多 2 次"
    row = job(owner, identity)
    assert row["stage"] == "failed" and row["follow_status"] == "AI评估失败"
    assert row["grade"] == "" and row["score"] is None
    assert row["screen_payload"]["parse_failed"] is True
    assert owner.post(PIPE + "/queue", json=identity).status_code == 409
    assert owner.get(PIPE + "/jobs?tab=failed").get_json()["total"] == 1
    assert owner.post(PIPE + "/retry", json=identity).get_json()["stage"] == "reeval"


def test_failure_triage_and_retry_limit(server, make_account):
    owner = setup_account(server, make_account, "pipeline-failure")
    identity = add_job(owner, "t:mass", JOB_MASS)
    run(owner, "clean")
    run(owner, "screen")
    run(owner, "greet")
    assert job(owner, identity)["stage"] == "queued"

    first = owner.post(PIPE + "/deliver_dry", json={"ids": [{**identity, "simulate": "transient"}]}).get_json()
    assert first["failed"] == 1
    row = job(owner, identity)
    assert row["stage"] == "queued" and row["failure_count"] == 1
    assert row["failure_payload"]["kind"] == "transient" and row["failure_payload"]["retryable"] is True

    second = owner.post(PIPE + "/deliver_dry", json={"ids": [{**identity, "simulate": "transient"}]}).get_json()
    assert second["results"][0]["failure"]["failure_count"] == 2
    row = job(owner, identity)
    assert row["stage"] == "failed" and row["follow_status"] == "投递失败"
    assert row["failure_payload"]["retryable"] is False

    assert owner.post(PIPE + "/retry", json=identity).get_json()["stage"] == "queued"
    persistent = owner.post(PIPE + "/deliver_dry", json={"ids": [{**identity, "simulate": "persistent"}]}).get_json()
    assert persistent["results"][0]["failure"]["kind"] == "persistent"
    row = job(owner, identity)
    assert row["stage"] == "failed" and row["failure_payload"]["retryable"] is False
    assert owner.post(PIPE + "/abandon", json=identity).get_json()["stage"] == "rejected"
    assert job(owner, identity)["follow_status"] == "已拒绝"


def test_delivery_lock_prevents_double_fire(server, make_account):
    owner = setup_account(server, make_account, "pipeline-lock")
    identity = add_job(owner, "t:mass", JOB_MASS)
    run(owner, "clean")
    run(owner, "screen")
    run(owner, "greet")
    from services import db
    with db._get_conn() as conn:
        conn.execute("UPDATE recruitment_pipeline SET delivery_lock=1 WHERE owner=? AND source=? AND url_key=?",
                     (owner.email, identity["source"], identity["url_key"]))
    body = owner.post(PIPE + "/deliver_dry", json={"ids": [identity]}).get_json()
    assert body["results"][0]["skipped"] is True and body["delivered"] == 0
    assert job(owner, identity)["stage"] == "queued"


def test_rewrite_requires_baseline_and_reject_flow(server, make_account):
    owner = make_account("pipeline-no-baseline")
    identity = add_job(owner, "t:custom", JOB_CUSTOM)
    run(owner, "clean")
    run(owner, "screen")
    run(owner, "deep")
    response = owner.post(PIPE + "/run", json={"stage": "rewrite"})
    assert response.status_code == 400 and "基准简历" in response.get_json()["message"]
    rail = owner.get(PIPE + "/rail").get_json()
    rewriting = next(step for step in rail["steps"] if step["key"] == "rewriting")
    assert rewriting["config_state"] == "required_missing" and "rewriting" in rail["warnings"]
    assert owner.post(PIPE + "/approve", json={**identity, "decision": "reject"}).get_json()["stage"] == "rejected"
    assert job(owner, identity)["follow_status"] == "已拒绝"


def test_stop_at_review_false_auto_delivers(server, make_account):
    owner = setup_account(server, make_account, "pipeline-auto")
    assert owner.post(PIPE + "/config", json={"stop_at_review": False}).status_code == 200
    identity = add_job(owner, "t:mass", JOB_MASS)
    run(owner, "clean")
    run(owner, "screen")
    result = run(owner, "greet")
    assert result["counts"]["prepared"] == 1 and result["counts"]["delivered"] == 0
    assert job(owner, identity)["stage"] == "delivered"


def test_saved_view_and_bulk_purge(server, make_account):
    owner = setup_account(server, make_account, "pipeline-saved")
    keep = add_job(owner, "t:keep", JOB_CUSTOM)
    drop = add_job(owner, "t:drop", JOB_MASS)
    run(owner, "clean")
    assert owner.post(PIPE + "/save", json={**keep, "saved": "yes"}).status_code == 400
    assert owner.post(PIPE + "/save", json={"source": "city_jobs", "url_key": "t:none", "saved": True}).status_code == 404
    assert owner.post(PIPE + "/save", json={**keep, "saved": True}).get_json()["saved"] is True
    jobs = owner.get(PIPE + "/jobs?tab=all").get_json()
    assert jobs["counts"]["all"] == 1 and jobs["counts"]["saved"] == 1
    assert jobs["total"] == 1 and jobs["items"][0]["url_key"] == drop["url_key"]
    saved = owner.get(PIPE + "/jobs?tab=saved").get_json()
    assert saved["total"] == 1 and saved["items"][0]["url_key"] == keep["url_key"]
    assert saved["items"][0]["saved"] == 1 and saved["items"][0]["saved_at"] > 0
    # 已保存岗位继续流转，saved 视图标注当前阶段
    run(owner, "evaluate")
    saved = owner.get(PIPE + "/jobs?tab=saved").get_json()
    assert saved["items"][0]["stage"] in ("screened", "deep")
    assert owner.get(PIPE + "/jobs?tab=in_progress").get_json()["counts"]["saved"] == 1
    assert owner.post(PIPE + "/purge", json={}).status_code == 400
    other = add_job(owner, "t:other", JOB_MASS)
    body = owner.post(PIPE + "/purge", json={"all": False, "ids": [drop, keep]}).get_json()
    assert body["deleted"] == 1 and body["kept"] == 1
    assert owner.get(PIPE + "/job", query_string=other).status_code == 200
    body = owner.post(PIPE + "/purge", json={"all": True, "ids": [other]}).get_json()
    assert body["deleted"] == 0 and body["kept"] == 1
    body = owner.post(PIPE + "/purge", json={"all": True}).get_json()
    assert body["deleted"] == 1 and body["kept"] == 1
    assert owner.get(PIPE + "/jobs?tab=all").get_json()["total"] == 0
    assert owner.get(PIPE + "/job", query_string=drop).status_code == 404
    assert owner.get(PIPE + "/job", query_string=keep).status_code == 200
    from services import db
    with db._get_conn() as conn:
        for table in ("recruitment_pipeline", "recruitment_cleaning_results"):
            assert conn.execute(f"SELECT count(*) FROM {table} WHERE owner=? AND url_key=?",
                                (owner.email, drop["url_key"])).fetchone()[0] == 0
    assert owner.post(PIPE + "/save", json={**keep, "saved": False}).get_json()["saved"] is False
    back = owner.get(PIPE + "/jobs?tab=all").get_json()
    assert back["total"] == 1 and back["counts"]["saved"] == 0


def test_daily_cleanup_keeps_only_saved_jobs(server, make_account):
    from services import db, recruitment_pipeline as pipeline

    owner = make_account("pipeline-day")
    keep = add_job(owner, "t:keep", JOB_CUSTOM)
    old = add_job(owner, "t:old", JOB_MASS)
    assert owner.post(PIPE + "/save", json={**keep, "saved": True}).status_code == 200
    yesterday = pipeline.board_day_start() - 1
    with db._get_conn() as conn:
        conn.execute("UPDATE recruitment_listings SET updated_at=? WHERE owner=?", (yesterday, owner.email))
    assert owner.get(PIPE + "/funnel").get_json()["stages"][0]["count"] == 1
    jobs = owner.get(PIPE + "/jobs?tab=all").get_json()
    assert jobs["counts"]["all"] == 0 and jobs["counts"]["saved"] == 1
    assert owner.get(PIPE + "/job", query_string=old).status_code == 404
    saved = owner.get(PIPE + "/jobs?tab=saved").get_json()
    assert saved["total"] == 1 and saved["items"][0]["url_key"] == keep["url_key"]
    # 当天新获取的岗位不受跨天清理影响
    add_job(owner, "t:fresh", JOB_MASS)
    jobs = owner.get(PIPE + "/jobs?tab=all").get_json()
    assert jobs["counts"]["all"] == 1 and jobs["counts"]["saved"] == 1
    assert owner.post(PIPE + "/save", json={**keep, "saved": False}).get_json()["expired"] is True
    assert owner.get(PIPE + "/job", query_string=keep).status_code == 404
    assert owner.get(PIPE + "/jobs?tab=all").get_json()["total"] == 1


STUDENT_RESUME = """求职意向：Python/AI 应用开发（后端/Agent/AIGC 方向）
教育经历
华东某大学 计算机科学与技术 本科 2026 应届
项目经历
校园智能问答 Agent 2024-2025
使用 Python、Flask、MySQL、Redis 搭建后端服务，接入大模型 API 实现 RAG 检索问答。
负责 Docker 部署与 Linux 日常运维，编写 Pytest 自动化测试，熟悉 Git 协作。
技能清单：Python、Flask、MySQL、Redis、Docker、Linux、Git、RAG、LLM、Prompt 工程
期望薪资：8k
"""


def test_heuristic_matches_data_fixture_if_present(server, make_account):
    fixture = Path(__file__).parent / "fixtures" / "pipeline_sample.json"
    if not fixture.exists():
        pytest.skip("DATA agent fixture 尚未产出")
    from services.recruitment_pipeline import DEFAULT_WEIGHTS, GRADE_RANK, heuristic_screen
    data = json.loads(fixture.read_text(encoding="utf-8"))
    samples = data.get("samples") or []
    if not samples:
        pytest.skip("fixture 中没有样本")
    owner = make_account("pipeline-fixture")
    baseline = set_baseline(server, owner, text=STUDENT_RESUME, fingerprint="fp-student")
    assert owner.post(PIPE + "/config", json={"baseline_resume_id": baseline}).status_code == 200
    rules = {"semantic_excluded": ["外包", "驻场", "单休", "兼职", "销售"]}
    assert owner.post(API + "/cleaning/save", json={"profile": "general", "rules": rules}).status_code == 200
    identities = {}
    for sample in samples:
        source_row = sample["input"]
        spec = {"title": source_row.get("岗位名称", ""), "company": source_row.get("公司名称", ""),
                "location": source_row.get("城市", ""), "salary": source_row.get("薪资", ""),
                "experience": source_row.get("经验要求", ""), "education": source_row.get("学历要求", ""),
                "description": source_row.get("岗位描述", ""),
                "meta": {"skills": source_row.get("技能要求", ""), "company_size": source_row.get("公司规模", ""),
                         "funding": source_row.get("融资阶段", ""), "industry": source_row.get("公司行业", ""),
                         "category": source_row.get("职位类别", ""), "collected_city": source_row.get("采集城市", "")}}
        identities[sample["id"]] = add_job(owner, f"fixture:{sample['id']}", spec)
    run(owner, "clean", limit=2000)
    run(owner, "screen", limit=2000)
    for sample in samples:
        row = job(owner, identities[sample["id"]])
        expected_verdict = sample["expected_semantic"]["verdict"]
        assert row["cleaning_status"] == expected_verdict, (
            f"{sample['id']}: 启发式 verdict {row['cleaning_status']} != fixture {expected_verdict}"
            f"（{row.get('cleaning_reason') or ''}）")
        expected_grade = sample["expected_deep"]["grade"]
        if expected_verdict == "rejected":
            assert row["stage"] == "rejected", f"{sample['id']}: rejected 样本应被清洗淘汰（fixture 强制 D 级）"
            continue
        if expected_verdict == "review":
            fields = {key: str(sample["input"].get(label) or "") for key, label in
                      (("title", "岗位名称"), ("company", "公司名称"), ("location", "城市"), ("salary", "薪资"),
                       ("experience", "经验要求"), ("education", "学历要求"), ("description", "岗位描述"))}
            result = heuristic_screen(fields, row["meta"], STUDENT_RESUME, DEFAULT_WEIGHTS)
            actual_grade = result["grade"]
        else:
            actual_grade = row["grade"]
        assert abs(GRADE_RANK[actual_grade] - GRADE_RANK[expected_grade]) <= 1, (
            f"{sample['id']}: 启发式 {actual_grade} 与 fixture {expected_grade} 偏差超过 1 级")


def test_baseline_resume_follows_resume_workshop(server, make_account):
    owner = setup_account(server, make_account, "pipeline-workshop")
    assert owner.get(PIPE + "/config").get_json()["settings"]["baseline_resume_id"] == "fp-baseline"
    document = {
        "title": "王帅工作简历",
        "contact": {"name": "王帅", "target": "Python后端开发", "phone": "", "email": ""},
        "sections": [
            {"title": "工作经历", "content": "云杉科技 2021-2026 Python后端开发工程师（5年）\n负责订单服务开发，日常使用 Python、Flask、MySQL、Redis、Docker、Linux 交付服务。"},
            {"title": "专业技能", "content": "Python、Flask、MySQL、Redis、Docker、Linux"},
        ],
    }
    created = owner.post("/api/resume-editor/drafts", json=document)
    assert created.status_code == 201, created.get_json()
    draft_id = created.get_json()["id"]
    # 旧配置指向解析上传库：读取配置时迁移到工作坊唯一草稿
    settings = owner.get(PIPE + "/config").get_json()
    assert settings["settings"]["baseline_resume_id"] == draft_id
    assert settings["resume_baseline"]["enabled"] is True
    assert settings["resume_baseline"]["name"] == "王帅工作简历"
    assert [item["id"] for item in settings["resume_baseline"]["options"]] == [draft_id]
    identity = add_job(owner, "t:custom", JOB_CUSTOM)
    run(owner, "clean")
    assert run(owner, "evaluate")["counts"]["screened"] == 1
    assert job(owner, identity)["stage"] == "deep"
    result = run(owner, "rewrite")
    assert result["processed"] == 1 and result["baseline"]["id"] == draft_id
    rewrite = job(owner, identity)["rewrite_payload"]
    assert rewrite["baseline_name"] == "王帅工作简历"
    assert "云杉科技 2021-2026" in rewrite["markdown"]


def test_deliver_draft_supports_boss_zhilian_and_51job(server, make_account, monkeypatch):
    from services import db, recruitment_chrome

    owner = setup_account(server, make_account, "pipeline-draft-platforms")
    calls = []

    def fake_open(source, url, greeting):
        calls.append((source, url, greeting))
        return {"ok": True, "status": "draft_filled", "message": f"已在 {source} 填入草稿（未发送）", "url": url}

    monkeypatch.setattr(recruitment_chrome, "open_platform_draft_chat", fake_open)

    cases = [
        ("boss", "https://www.zhipin.com/job_detail/demo-boss.html"),
        ("zhilian", "https://xiaoyuan.zhaopin.com/job/demo-zl"),
        ("51job", "https://jobs.51job.com/hangzhou/demo-51.html"),
    ]
    for source, url in cases:
        identity = add_job(owner, url, {**JOB_CUSTOM, "url": url}, source=source)
        with db._get_conn() as conn:
            conn.execute(
                "UPDATE recruitment_pipeline SET stage='queued', greeting_payload=? WHERE owner=? AND source=? AND url_key=?",
                ('{"text":"您好，我对贵司岗位很感兴趣，具备 Python 与 LangGraph 项目经验。","legal":true}', owner.email, source, identity["url_key"]),
            )
        resp = owner.post(PIPE + "/deliver_draft", json=identity)
        assert resp.status_code == 200, resp.get_json()
        body = resp.get_json()
        assert body["ok"] is True and body["status"] == "draft_filled"
        # Draft-only must NEVER auto-mark as delivered
        assert job(owner, identity)["stage"] == "queued"
    assert [c[0] for c in calls] == ["boss", "zhilian", "51job"]

    # Unsupported platform (xiaohongshu) is rejected cleanly
    xhs = add_job(owner, "https://www.xiaohongshu.com/explore/demo", {**JOB_CUSTOM, "url": "https://www.xiaohongshu.com/explore/demo"}, source="xiaohongshu")
    assert owner.post(PIPE + "/deliver_draft", json=xhs).status_code == 400


def test_combat_room_restore_cherrypick_and_sse_tasks(server, make_account):
    owner = setup_account(server, make_account, "pipeline-combat-sse")
    identity = add_job(owner, "t:combat", JOB_CUSTOM, source="boss")
    run(owner, "clean")
    run(owner, "evaluate")

    # 1. Cherry-pick rewrite save
    saved_rw = owner.post(PIPE + "/rewrite/save", json={**identity, "markdown": "## 个人简历\n- 精修版本"})
    assert saved_rw.status_code == 200 and saved_rw.get_json()["rewrite"]["mode"] == "manual_cherrypick"

    # 2. Job-specific interview prep
    prep = owner.post(PIPE + "/interview-prep", json=identity)
    assert prep.status_code == 200 and len(prep.get_json()["prep"]["tech_questions"]) >= 1

    # 3. Reject + 5s Undo restore
    assert owner.post(PIPE + "/approve", json={**identity, "decision": "reject"}).status_code == 200
    assert job(owner, identity)["stage"] == "rejected"
    restored = owner.post(PIPE + "/restore", json={"items": [{**identity, "stage": "deep", "follow_status": "已深评"}]})
    assert restored.status_code == 200 and restored.get_json()["restored"] == 1
    assert job(owner, identity)["stage"] == "deep"

    # 4. Async SSE task start & active query
    started = owner.post(PIPE + "/tasks/start", json={"stage": "rewrite", "ids": [identity]})
    assert started.status_code == 202
    task_id = started.get_json()["task"]["task_id"]
    deadline = time.time() + 5
    final_status = "running"
    while time.time() < deadline:
        snap = owner.get(PIPE + "/tasks/active").get_json()
        if snap["latest"] and snap["latest"]["task_id"] == task_id and snap["latest"]["status"] != "running":
            final_status = snap["latest"]["status"]
            break
        time.sleep(0.1)
    assert final_status == "completed"


def test_phase0_dry_run_draft_and_sent_confirmed_funnel_separation(server, make_account, monkeypatch):
    from services import db, recruitment_chrome, recruitment_pipeline

    owner = setup_account(server, make_account, "phase0-funnel-sep")
    url_dry = "https://www.zhipin.com/job_detail/phase0-dry.html"
    url_draft = "https://www.zhipin.com/job_detail/phase0-draft.html"
    dry_job = add_job(owner, url_dry, {**JOB_MASS, "url": url_dry}, source="boss")
    draft_job = add_job(owner, url_draft, {**JOB_MASS, "url": url_draft}, source="boss")
    with db._get_conn() as conn:
        for ident in (dry_job, draft_job):
            conn.execute(
                "UPDATE recruitment_pipeline SET stage='queued', greeting_payload=? WHERE owner=? AND source=? AND url_key=?",
                ('{"text":"您好，我对贵司岗位很感兴趣，期待进一步沟通。","legal":true}', owner.email, ident["source"], ident["url_key"]),
            )

    # 1. Dry-run prepares materials, never increments confirmed sent
    dry_res = owner.post(PIPE + "/deliver_dry", json={"ids": [dry_job]})
    assert dry_res.status_code == 200
    assert dry_res.get_json()["prepared"] == 1 and dry_res.get_json()["delivered"] == 0

    # 2. Chrome Bridge draft fill increments draft_filled, never increments confirmed sent
    monkeypatch.setattr(
        recruitment_chrome,
        "open_platform_draft_chat",
        lambda source, url, greeting: {"ok": True, "status": "draft_filled", "message": "ok", "url": url},
    )
    draft_res = owner.post(PIPE + "/deliver_draft", json=draft_job)
    assert draft_res.status_code == 200 and draft_res.get_json()["status"] == "draft_filled"

    funnel = owner.get(PIPE + "/funnel").get_json()
    by_key = {item["key"]: item["count"] for item in funnel["stages"]}
    assert by_key["prepared"] == 1
    assert by_key["draft_filled"] == 1
    assert by_key["delivered"] == 0
    assert job(owner, dry_job)["business_status"] == "materials_prepared"
    assert job(owner, draft_job)["business_status"] == "draft_filled"

    # 3. User confirms sent -> delivered becomes 1; repeat confirm is idempotent
    c1 = owner.post(PIPE + "/application-outcome", json={**dry_job, "outcome": "sent_confirmed"})
    assert c1.status_code == 200
    first_ts = c1.get_json()["delivery"]["sent_confirmed_at"]
    first_events = len(c1.get_json()["outcome_events"])
    c2 = owner.post(PIPE + "/application-outcome", json={**dry_job, "outcome": "sent"})
    assert c2.status_code == 200
    assert c2.get_json()["delivery"]["sent_confirmed_at"] == first_ts
    assert len(c2.get_json()["outcome_events"]) == first_events

    funnel = owner.get(PIPE + "/funnel").get_json()
    by_key = {item["key"]: item["count"] for item in funnel["stages"]}
    assert by_key["delivered"] == 1

    # 4. Unreplied confirmed-sent job remains unknown feedback (never inferred as rejection/gap)
    with server.app.app_context():
        obs = recruitment_pipeline.planning_outcome_context(owner.email)
        assert len(obs) == 1
        assert obs[0]["status"] == "sent"
        assert obs[0]["business_status"] == "sent_confirmed"
        assert obs[0]["feedback_status"] == "unknown"
        assert "无回复不推断为能力不足或拒绝" in obs[0]["feedback_note"]


def test_phase0_repeatable_legacy_delivery_migration(server, make_account):
    from services import db, recruitment_pipeline

    owner = make_account("phase0-legacy-mig")
    dry_legacy = add_job(owner, "legacy:dry", JOB_CUSTOM)
    ambig_legacy = add_job(owner, "legacy:ambig", JOB_MASS)
    confirmed = add_job(owner, "legacy:sent", JOB_MASS)
    now = time.time()

    with db._get_conn() as conn:
        conn.execute(
            "UPDATE recruitment_pipeline SET stage='delivered', follow_status='已投递', delivery_payload=? "
            "WHERE owner=? AND source=? AND url_key=?",
            (json.dumps({"status": "delivered", "mode": "dry-run", "delivered_at": now,
                         "package": {"mode": "dry-run", "title": JOB_CUSTOM["title"]}}),
             owner.email, dry_legacy["source"], dry_legacy["url_key"]),
        )
        conn.execute(
            "UPDATE recruitment_pipeline SET stage='delivered', follow_status='已投递', delivery_payload=? "
            "WHERE owner=? AND source=? AND url_key=?",
            (json.dumps({"status": "delivered", "delivered_at": now}),
             owner.email, ambig_legacy["source"], ambig_legacy["url_key"]),
        )
        conn.execute(
            "UPDATE recruitment_pipeline SET stage='delivered', follow_status='本人确认已发送', delivery_payload=? "
            "WHERE owner=? AND source=? AND url_key=?",
            (json.dumps({"status": "sent", "sent_confirmed_at": now}),
             owner.email, confirmed["source"], confirmed["url_key"]),
        )
        first = recruitment_pipeline.migrate_legacy_delivery_records(conn)
        assert first["migrated_prepared"] == 1
        assert first["migrated_unknown"] == 1
        assert first["total"] == 2
        # Repeatable / idempotent second run
        second = recruitment_pipeline.migrate_legacy_delivery_records(conn)
        assert second["total"] == 0

    dry_row = job(owner, dry_legacy)
    assert dry_row["application_status"] == "prepared"
    assert dry_row["business_status"] == "materials_prepared"
    assert dry_row["follow_status"] == "材料已准备"
    assert dry_row["delivery_payload"]["legacy_delivery_snapshot"]["payload"]["status"] == "delivered"
    assert "sent_confirmed_at" not in dry_row["delivery_payload"]

    ambig_row = job(owner, ambig_legacy)
    assert ambig_row["application_status"] == "unknown"
    assert ambig_row["business_status"] == "unknown"
    assert ambig_row["follow_status"] == "进度不明"
    assert ambig_row["delivery_payload"]["legacy_delivery_snapshot"]["follow_status"] == "已投递"
    assert "sent_confirmed_at" not in ambig_row["delivery_payload"]

    funnel = owner.get(PIPE + "/funnel").get_json()
    by_key = {item["key"]: item["count"] for item in funnel["stages"]}
    assert by_key["prepared"] == 1
    assert by_key["unknown"] == 1
    assert by_key["delivered"] == 1
    assert any("进度不明" in note for note in funnel["funnel_notes"])


def test_delivery_upgrade_keeps_pre_migration_sqlite_snapshot(make_account, monkeypatch, tmp_path):
    import sqlite3
    import threading

    from services import db, db_backup

    owner = make_account("delivery-backup")
    legacy = add_job(owner, "legacy:backup", JOB_CUSTOM)
    upgrade_db = tmp_path / "app.db"
    with sqlite3.connect(upgrade_db) as copy:
        db._get_conn().backup(copy)
        copy.execute("DELETE FROM auth_settings WHERE name=?", (db._DELIVERY_MIGRATION,))
        copy.execute(
            "UPDATE recruitment_pipeline SET stage='delivered', follow_status='已投递', delivery_payload=? "
            "WHERE owner=? AND source=? AND url_key=?",
            (json.dumps({"status": "delivered", "mode": "dry-run", "delivered_at": time.time()}),
             owner.email, legacy["source"], legacy["url_key"]),
        )
    copy.close()
    monkeypatch.setattr(db, "APP_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(db, "DB_PATH", str(upgrade_db))
    monkeypatch.setattr(db, "_local", threading.local())
    monkeypatch.setattr(db_backup, "BACKUP_DIR", tmp_path / "backups")
    query = "SELECT delivery_payload FROM recruitment_pipeline WHERE owner=?"

    db.init_db()
    try:
        assert json.loads(db._get_conn().execute(query, (owner.email,)).fetchone()[0])["status"] == "prepared"
        snapshot_path = db_backup.BACKUP_DIR / db_backup.DELIVERY_MIGRATION_BACKUP
        with sqlite3.connect(snapshot_path) as snapshot:
            assert json.loads(snapshot.execute(query, (owner.email,)).fetchone()[0])["status"] == "delivered"
        snapshot.close()
        backup_bytes = snapshot_path.read_bytes()
        db.init_db()
        assert snapshot_path.read_bytes() == backup_bytes
    finally:
        db._get_conn().close()


def test_phase0_nonlinear_external_direct_apply_and_cross_account_isolation(server, make_account):
    from services import recruitment_pipeline

    owner = make_account("phase0-external")
    other = make_account("phase0-other")
    ext_job = add_job(owner, "ext:direct-interview", JOB_CUSTOM, source="boss")

    # Directly record interview on a 'collected' job (external direct apply, no sent_confirmed_at)
    res = owner.post(PIPE + "/application-outcome", json={
        **ext_job,
        "outcome": "interview_scheduled",
        "record_source": "external_direct",
        "note": "外部直投直接约面",
    })
    assert res.status_code == 200
    body = res.get_json()
    assert body["application_status"] == "interview"
    assert body["business_status"] == "interview_scheduled"
    assert body["stage"] == "collected"
    assert "sent_confirmed_at" not in body["delivery"]

    funnel = owner.get(PIPE + "/funnel").get_json()
    by_key = {item["key"]: item["count"] for item in funnel["stages"]}
    assert by_key["delivered"] == 0, "External direct interview must NOT inflate confirmed sent count"
    assert by_key["interview"] == 1
    assert funnel["external_direct_outcomes"] == 1
    assert any("外部直接申请" in note for note in funnel["funnel_notes"])

    # Cross-account isolation
    assert other.post(PIPE + "/application-outcome", json={**ext_job, "outcome": "offer_received"}).status_code == 404
    with server.app.app_context():
        obs = recruitment_pipeline.planning_outcome_context(owner.email)
        assert len(obs) == 1
        assert obs[0]["status"] == "interview"
        assert obs[0]["business_status"] == "interview_scheduled"
        assert obs[0]["sent_confirmed_at"] is None
        assert obs[0]["external_direct"] is True
        assert recruitment_pipeline.planning_outcome_context(other.email) == []


def test_phase0_status_correction_preserves_event_history_and_all_statuses(server, make_account):
    owner = setup_account(server, make_account, "phase0-correction")
    ident = add_job(owner, "corr:1", JOB_CUSTOM, source="boss")

    # 1. Confirm sent
    r1 = owner.post(PIPE + "/application-outcome", json={**ident, "outcome": "sent_confirmed", "note": "在平台发出"})
    assert r1.status_code == 200
    events1 = r1.get_json()["outcome_events"]
    assert len(events1) == 1
    ev0 = events1[0]
    assert set(ev0) >= {
        "event_id", "outcome", "occurred_at", "source", "material_version",
        "platform", "job_id", "owner", "note", "is_correction", "replaces_event_id",
    }
    assert ev0["outcome"] == "sent_confirmed" and ev0["is_correction"] is False
    assert ev0["platform"] == "boss" and ev0["owner"] == owner.email
    assert {s["key"]: s["count"] for s in owner.get(PIPE + "/funnel").get_json()["stages"]}["delivered"] == 1

    # 2. Correct back to unknown -> clears sent_confirmed_at and decreases confirmed-sent count, keeps history
    r2 = owner.post(PIPE + "/application-outcome", json={
        **ident,
        "outcome": "unknown",
        "action": "correct",
        "note": "误点了已发送",
    })
    assert r2.status_code == 200
    body2 = r2.get_json()
    assert body2["application_status"] == "unknown"
    assert body2["business_status"] == "unknown"
    assert "sent_confirmed_at" not in body2["delivery"]
    events2 = body2["outcome_events"]
    assert len(events2) == 2
    assert events2[0]["event_id"] == ev0["event_id"]
    assert events2[1]["is_correction"] is True
    assert events2[1]["replaces_event_id"] == ev0["event_id"]
    assert events2[1]["outcome"] == "unknown"
    by_key = {s["key"]: s["count"] for s in owner.get(PIPE + "/funnel").get_json()["stages"]}
    assert by_key["delivered"] == 0 and by_key["unknown"] == 1

    # 3. Record offer_received, rejected, withdrawn on separate jobs
    j_offer = add_job(owner, "corr:offer", JOB_MASS)
    j_rej = add_job(owner, "corr:rej", JOB_MASS)
    j_wd = add_job(owner, "corr:wd", JOB_MASS)
    assert owner.post(PIPE + "/application-outcome", json={**j_offer, "outcome": "offer_received"}).status_code == 200
    assert owner.post(PIPE + "/application-outcome", json={**j_rej, "outcome": "rejected"}).status_code == 200
    assert owner.post(PIPE + "/application-outcome", json={**j_wd, "outcome": "withdrawn"}).status_code == 200
    by_key = {s["key"]: s["count"] for s in owner.get(PIPE + "/funnel").get_json()["stages"]}
    assert by_key["offer_received"] == 1
    assert by_key["rejected"] == 1
    assert by_key["withdrawn"] == 1
    assert by_key["delivered"] == 0
