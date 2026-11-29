"""Keep current form preferences separate from historical experience facts."""


def append_learning_context(request, state, owner=None):
    """Carry attributable practice observations into the next decision without certifying skills."""
    request = dict(request)
    tracker = (state.get("career_report") or {}).get("tracker") or {}
    observations = []
    for item in tracker.get("plan_items") or []:
        if not isinstance(item, dict) or item.get("source_type") != "mock_interview":
            continue
        observations.append({
            "source_session": item.get("source_session"),
            "source_question": item.get("source_question"),
            "question": item.get("question"),
            "original_answer": str(item.get("source_answer") or "")[:800],
            "task": item.get("title"),
            "status": item.get("status"),
            "submitted_evidence": str(item.get("evidence") or "")[:1200],
            "evidence_status": item.get("evidence_status") or "missing",
        })
    if owner:
        from services.recruitment_pipeline import planning_outcome_context

        observations = observations[-4:]
        for outcome in planning_outcome_context(owner)[-4:]:
            observations.append({"application_observation": outcome,
                                 "interpretation": "用户确认的申请结果；回复或面试不等同于录用，无回复不推断为拒绝。"})
        try:
            from services.career import list_career_evidence, list_career_findings

            verified_refs = list_career_evidence(owner, verification_status="artifact_verified", limit=4)
            for ref in verified_refs:
                observations.append({
                    "verified_evidence": {
                        "id": ref.get("id"),
                        "source_type": ref.get("source_type"),
                        "target": ref.get("target"),
                        "requirement": ref.get("requirement"),
                        "quote": str(ref.get("quote") or "")[:500],
                        "verification_status": ref.get("verification_status"),
                    }
                })
            review_findings = list_career_findings(owner, only_needs_review=True, limit=4)
            for finding in review_findings:
                observations.append({
                    "needs_review_finding": {
                        "id": finding.get("id"),
                        "target": finding.get("target"),
                        "requirement": finding.get("requirement"),
                        "capability_status": finding.get("capability_status"),
                        "review_reason": str(finding.get("review_reason") or "")[:300],
                    }
                })
        except Exception:
            pass
    if not observations:
        return request
    import json

    evidence = str(request.get("additional_evidence") or "")
    prefix = "\n历史面试与练习记录（用户提交，能力仍需核对；任务完成状态不等同于能力验证）：\n"
    remaining = 20000 - len(evidence) - len(prefix)
    if remaining > 0:
        records = []
        for observation in observations[-12:]:
            line = json.dumps(observation, ensure_ascii=False)
            if len("\n".join(records + [line])) > remaining:
                break
            records.append(line)
        request["additional_evidence"] = evidence + prefix + "\n".join(records)
    return request


def apply_report_memory(request, memory):
    request = dict(request)
    # An explicitly empty field is a user choice, not a request to restore history.
    if "preferences" not in request:
        request["preferences"] = memory.get("preferences", "")
    facts = memory.get("evidence", "")
    if facts:
        evidence = str(request.get("additional_evidence") or "")
        prefix = "\n记忆中的已确认经历事实（当前简历和当前输入优先；不代表当前求职偏好）：\n"
        remaining = 20000 - len(evidence) - len(prefix)
        if remaining > 0:
            request["additional_evidence"] = evidence + prefix + facts[:remaining]
    # 用户做过的测评（没做的不出现）：自评结果，只用于理解动机与风格，不当作经历或能力证据。
    personality = memory.get("personality", "")
    if personality:
        evidence = str(request.get("additional_evidence") or "")
        remaining = 20000 - len(evidence) - 1
        if remaining > 0:
            request["additional_evidence"] = evidence + "\n" + personality[:remaining]
    return request


def explicit_report_cities(preferences, search):
    """Only accept parsed cities actually named in the newly submitted field."""
    intent = (search.get("search_plan") or {}).get("intent") or {}
    cities = intent.get("cities") or []
    if not preferences or not cities or not all(isinstance(city, str) and city and city in preferences for city in cities):
        return ""
    # An additive statement is not permission to remove existing destinations.
    if any(word in preferences for word in ("也考虑", "也可以", "还考虑", "同时考虑", "不考虑", "不去", "排除")):
        return ""
    return "、".join(dict.fromkeys(cities))
