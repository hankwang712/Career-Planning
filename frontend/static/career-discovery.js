(() => {
  const dialog = document.getElementById("careerDiscovery");
  if (!dialog) return;
  const form = document.getElementById("discoveryForm");
  const results = document.getElementById("discoveryResults");
  const status = document.getElementById("discoveryStatus");
  let busy = false;
  let requestVersion = 0;
  let formOwner = null;
  let continueVersion = 0;

  const STATUS_META = {
    exploratory: { label: "可探索", cls: "is-exploratory" },
    hypothesis: { label: "探索假设", cls: "is-hypothesis" },
    insufficient_evidence: { label: "证据不足", cls: "is-insufficient" },
  };

  function owner() {
    return window.getCurrentUser?.()?.username || "";
  }

  function element(tag, text = "", className = "") {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  async function request(method, payload, suffix = "") {
    const headers = method === "POST" ? await window.CareerAuth.headers() : {};
    if (payload) headers["Content-Type"] = "application/json";
    const response = await fetch("/api/career-discovery" + suffix, {
      method, headers, body: payload ? JSON.stringify(payload) : undefined, cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.message || "暂时无法探索，请稍后重试。");
    return data;
  }

  function syncReportDiscoveryNote() {
    const note = document.getElementById("reportDiscoverySourceNote");
    const label = document.getElementById("reportResumeSourceLabel");
    if (!note) return;
    note.hidden = !(label && label.textContent.includes("用户探索自述"));
  }

  function renderFallbackBanner(data) {
    if (data.mode !== "rule_fallback") return null;
    const banner = element("div", "", "discovery-banner is-fallback");
    banner.append(element("span", "当前未配置对话模型，以下为基于关键词规则与本地岗位库的基础探索。"));
    const link = element("a", "配置模型 →", "discovery-settings-link");
    link.href = data.settings_url || "/system-settings";
    banner.append(link);
    return banner;
  }

  function renderChangesSummary(data) {
    if (!data.changes_summary) return null;
    const box = element("div", "", "discovery-banner is-changes");
    box.append(element("strong", "本次复核变化："), element("span", data.changes_summary));
    return box;
  }

  function renderLimitations(data) {
    if (!data.limitations?.length) return null;
    const box = element("div", "", "discovery-limitations");
    for (const item of data.limitations) {
      box.append(element("p", item));
    }
    return box;
  }

  function renderConstraintRefine(data) {
    if (!data.discovery_id) return null;
    const wrap = element("form", "", "discovery-refine-bar");
    const c = data.constraints || {};
    const hoursLabel = element("label", "调整每周小时数");
    const hoursInput = document.createElement("input");
    hoursInput.type = "number";
    hoursInput.name = "weekly_hours";
    hoursInput.min = "0.5";
    hoursInput.max = "40";
    hoursInput.step = "0.5";
    hoursInput.placeholder = "如 2";
    if (c.weekly_hours != null) hoursInput.value = String(c.weekly_hours);
    hoursLabel.append(hoursInput);

    const cityLabel = element("label", "调整意向城市");
    const cityInput = document.createElement("input");
    cityInput.type = "text";
    cityInput.name = "city";
    cityInput.maxLength = 100;
    cityInput.placeholder = "如 武汉";
    cityInput.value = c.city || "";
    cityLabel.append(cityInput);

    const submit = element("button", "按新限制复核", "ca-button");
    submit.type = "submit";
    wrap.append(hoursLabel, cityLabel, submit);

    wrap.addEventListener("submit", async event => {
      event.preventDefault();
      if (busy) return;
      const newConstraints = {};
      if (hoursInput.value.trim()) newConstraints.weekly_hours = Number(hoursInput.value);
      if (cityInput.value.trim() !== (c.city || "")) newConstraints.city = cityInput.value.trim();
      if (!Object.keys(newConstraints).length) {
        status.textContent = "请修改时间或城市后再复核。";
        return;
      }
      busy = true;
      submit.disabled = true;
      const version = ++requestVersion;
      const account = owner();
      status.textContent = "正在按新限制复核候选方向…";
      try {
        const updated = await request("POST", {
          discovery_id: data.discovery_id,
          constraints: newConstraints,
        }, "/followup");
        if (version !== requestVersion || account !== owner()) return;
        render(updated);
        status.textContent = "已按新限制完成复核。";
      } catch (error) {
        if (version === requestVersion) status.textContent = error.message;
      } finally {
        busy = false;
        submit.disabled = false;
      }
    });
    return wrap;
  }

  function renderFollowupBox(data) {
    if (!data.discovery_id || !data.followup_questions?.length) return null;
    const box = element("form", "", "discovery-followup");
    box.append(element("h4", "补充信息以细化判断"));
    const inputs = [];
    for (const question of data.followup_questions) {
      const label = element("label", question);
      const input = document.createElement("input");
      input.type = "text";
      input.maxLength = 1000;
      input.placeholder = "简要回答（可只填有把握的项）";
      label.append(input);
      box.append(label);
      inputs.push({ question, input });
    }
    const submit = element("button", "提交补充并重新评估", "ca-button primary");
    submit.type = "submit";
    box.append(submit);

    box.addEventListener("submit", async event => {
      event.preventDefault();
      if (busy) return;
      const answers = inputs
        .map(({ question, input }) => ({ question, answer: input.value.trim() }))
        .filter(item => item.answer);
      if (!answers.length) {
        status.textContent = "请至少回答一个问题。";
        return;
      }
      busy = true;
      submit.disabled = true;
      const version = ++requestVersion;
      const account = owner();
      status.textContent = "正在结合补充回答更新判断…";
      try {
        const updated = await request("POST", {
          discovery_id: data.discovery_id,
          answers,
        }, "/followup");
        if (version !== requestVersion || account !== owner()) return;
        render(updated);
        status.textContent = "已结合补充信息更新候选方向。";
      } catch (error) {
        if (version === requestVersion) status.textContent = error.message;
      } finally {
        busy = false;
        submit.disabled = false;
      }
    });
    return box;
  }

  async function handleDefer(button) {
    if (busy) return;
    busy = true;
    button.disabled = true;
    const version = ++requestVersion;
    const account = owner();
    try {
      const updated = await request("POST", {}, "/defer");
      if (version !== requestVersion || account !== owner()) return;
      render(updated);
      status.textContent = "已标记为暂不确定，可随时回来继续探索。";
      void updateContinue();
    } catch (error) {
      if (version === requestVersion) status.textContent = error.message;
    } finally {
      busy = false;
      button.disabled = false;
    }
  }

  function render(data) {
    results.replaceChildren();
    if (!data || (!data.discovery_id && !data.directions?.length)) return;

    const fallbackBanner = renderFallbackBanner(data);
    if (fallbackBanner) results.append(fallbackBanner);
    const changesBox = renderChangesSummary(data);
    if (changesBox) results.append(changesBox);
    const limitationsBox = renderLimitations(data);
    if (limitationsBox) results.append(limitationsBox);

    if (data.deferred) {
      results.append(element("p", "当前状态：暂不确定（可随时补充经历或限制后重新选择）。", "discovery-deferred-note"));
    }

    const directions = data.directions || [];
    for (const direction of directions) {
      const card = element("article", "", "discovery-card");
      const head = element("div", "", "discovery-card-head");
      head.append(element("h3", direction.title));
      const meta = STATUS_META[direction.status] || STATUS_META.hypothesis;
      head.append(element("span", meta.label, `discovery-badge ${meta.cls}`));
      card.append(head);

      if (direction.quote) card.append(element("blockquote", direction.quote));
      card.append(element("p", direction.rationale || direction.reason || ""));

      const uncertainties = direction.uncertainties?.length
        ? direction.uncertainties
        : (direction.question ? [direction.question] : []);
      if (uncertainties.length) {
        const ul = element("ul", "", "discovery-uncertainties");
        for (const item of uncertainties) ul.append(element("li", `待确认：${item}`));
        card.append(ul);
      }

      card.append(
        element("p", `本周验证 · ${direction.task}（约 ${direction.hours} 小时）`),
        element("p", `交付物 · ${direction.deliverable}`),
        element("p", `核对标准 · ${direction.acceptance}`),
      );

      if (direction.job_examples?.length) {
        const sources = element("details", "");
        sources.append(element("summary", `查看真实岗位依据（${direction.job_examples.length} 条）`));
        for (const source of direction.job_examples) {
          const metaLine = [source.label, source.source].filter(Boolean).join(" · ");
          sources.append(element("p", metaLine, "discovery-source-meta"), element("pre", source.text));
        }
        card.append(sources);
      } else {
        card.append(element("p", "本地岗位库暂无匹配记录，建议结合真实招聘 JD 核实要求。", "discovery-empty-source"));
      }

      const actions = element("div", "", "discovery-card-actions");
      const confirm = element("button", "选择这个方向", "ca-button primary");
      confirm.type = "button";
      confirm.addEventListener("click", async () => {
        const selectedOwner = owner();
        confirm.disabled = true;
        try {
          await request("POST", { title: direction.title }, "/select");
          await window.refreshReportResumePanel?.();
          if (owner() !== selectedOwner) return;
          window.showSection("report");
          window.showReportWizardStage?.(2);
          syncReportDiscoveryNote();
          const targets = document.getElementById("reportWorkflowTargets");
          if (targets) {
            targets.value = direction.title;
            targets.dataset.edited = "true";
            targets.dispatchEvent(new Event("input", { bubbles: true }));
          }
          const preferences = document.getElementById("reportWorkflowPreferences");
          if (preferences && !preferences.value) {
            preferences.value = data.constraints?.preferences || data.preferences || "";
          }
          dialog.close();
        } catch (error) {
          status.textContent = error.message;
        } finally {
          confirm.disabled = false;
        }
      });

      const deferBtn = element("button", "暂不确定", "ca-button");
      deferBtn.type = "button";
      deferBtn.addEventListener("click", () => void handleDefer(deferBtn));
      actions.append(confirm, deferBtn);
      card.append(actions);
      results.append(card);
    }

    const followupBox = renderFollowupBox(data);
    if (followupBox) results.append(followupBox);
    const refineBar = renderConstraintRefine(data);
    if (refineBar) results.append(refineBar);
  }

  async function jsonFetch(url, method = "GET", payload = null) {
    const headers = method === "POST" ? await window.CareerAuth.headers() : {};
    if (payload) headers["Content-Type"] = "application/json";
    const response = await fetch(url, {
      method,
      headers,
      body: payload ? JSON.stringify(payload) : undefined,
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.message || "操作失败，请稍后重试。");
    return data;
  }

  const agentDialog = document.getElementById("careerAgent");
  const agentForm = document.getElementById("careerAgentGoal");
  const agentHistory = document.getElementById("careerAgentHistory");
  const agentSelect = agentHistory.querySelector("select");
  const agentStatus = document.getElementById("careerAgentStatus");
  const agentResult = document.getElementById("careerAgentResult");
  const agentUrl = "/api/agent/runs";
  const agentStatuses = {
    waiting_user_input: "等待补充信息", waiting_approval: "等待确认", succeeded: "已完成",
    blocked: "已暂停", cancelled: "已取消", failed: "执行失败", budget_exhausted: "已用完运行预算",
    verification_failed: "结果未通过校验", queued: "等待执行", running: "正在执行",
  };
  let agentBusy = false;

  function agentRunUrl(id) {
    return agentUrl + "/" + encodeURIComponent(id);
  }

  async function loadAgentHistory(selected) {
    const currentOwner = owner();
    const { runs } = await jsonFetch(agentUrl);
    if (!currentOwner || owner() !== currentOwner) return null;
    agentSelect.replaceChildren(...runs.map(run => {
      const option = element("option", run.goal);
      option.value = run.run_id;
      return option;
    }));
    if (selected && runs.some(run => run.run_id === selected)) agentSelect.value = selected;
    agentHistory.hidden = !runs.length;
    return agentSelect.value;
  }

  async function runAgentAction(message, action) {
    if (agentBusy || !owner()) return;
    const currentOwner = owner();
    agentBusy = true;
    const controls = [...agentDialog.querySelectorAll("button:not(:disabled), select:not(:disabled)")]
      .filter(node => !node.hasAttribute("data-close-career-agent"));
    controls.forEach(control => { control.disabled = true; });
    agentStatus.textContent = message;
    try {
      const run = await action();
      if (owner() !== currentOwner) return;
      if (run) renderAgentRun(run);
      agentStatus.textContent = "";
    } catch (error) {
      if (owner() === currentOwner) agentStatus.textContent = error.message;
    } finally {
      controls.forEach(control => { control.disabled = false; });
      agentBusy = false;
    }
  }

  function renderAgentRun(run) {
    const url = agentRunUrl(run.run_id);
    const action = (label, path, payload) => {
      const button = element("button", label, "ca-button");
      button.type = "button";
      button.onclick = () => void runAgentAction("正在处理任务…", () => jsonFetch(url + path, "POST", payload));
      return button;
    };
    agentResult.replaceChildren(element("h3", agentStatuses[run.status] || run.status));
    if (run.final_answer) agentResult.append(element("p", run.final_answer, "career-agent-answer"));
    if (run.stop_reason === "model_not_configured") {
      const link = element("a", "配置模型", "ca-button");
      link.href = "/system-settings";
      agentResult.append(link);
    }
    if (run.status === "waiting_user_input") {
      const inputForm = element("form");
      const label = element("label", run.pending_user_prompt || "补充信息");
      const input = element("textarea");
      input.required = true;
      input.maxLength = 4000;
      label.append(input);
      const submit = element("button", "提交并继续", "ca-button primary");
      submit.type = "submit";
      inputForm.append(label, submit);
      inputForm.onsubmit = event => {
        event.preventDefault();
        void runAgentAction("正在继续任务…", () => jsonFetch(url + "/input", "POST", { user_input: input.value.trim() }));
      };
      agentResult.append(inputForm);
    }
    const approval = run.pending_approval;
    if (run.status === "waiting_approval" && run.pending_approval_id && approval) {
      const label = {
        verify_task_artifact: "请对照任务验收标准，核对实际交付物后确认。",
        propose_resume_revision: "请确认生成简历修改提案。",
        prepare_application: "请确认准备本地申请材料。",
      }[approval.tool_name];
      agentResult.append(element("p", label || "请确认此操作"));
      const details = element("details");
      details.append(element("summary", "查看本次操作"), element("pre", JSON.stringify(approval.preview || {}, null, 2)));
      agentResult.append(details);
      const path = "/approvals/" + encodeURIComponent(run.pending_approval_id);
      agentResult.append(action("确认操作", path, { decision: "approved" }), action("拒绝操作", path, { decision: "rejected" }));
    }
    if (["waiting_user_input", "waiting_approval", "running"].includes(run.status)) {
      agentResult.append(action("取消任务", "/cancel", {}));
    }
    for (const error of run.verification_errors || []) agentResult.append(element("p", String(error)));
    for (const artifact of run.artifacts || []) {
      const details = element("details");
      const contents = element("pre");
      details.append(element("summary", artifact.summary), contents);
      let loaded = false;
      details.ontoggle = async () => {
        if (!details.open || loaded) return;
        loaded = true;
        contents.textContent = "正在读取产物…";
        try {
          const result = await jsonFetch(url + "/artifacts/" + encodeURIComponent(artifact.artifact_id));
          contents.textContent = typeof result.content === "string" ? result.content : JSON.stringify(result.content, null, 2);
        } catch (error) {
          contents.textContent = error.message;
          loaded = false;
        }
      };
      agentResult.append(details);
    }
    const tools = [...new Set((run.events || []).map(event => event.tool_name || event.detail?.tool_name).filter(Boolean))];
    if (tools.length) {
      const details = element("details");
      details.append(element("summary", "查看工具记录"), element("p", tools.join("、")));
      agentResult.append(details);
    }
  }

  document.querySelector("[data-open-career-agent]").onclick = () => {
    agentDialog.showModal();
    if (!owner()) {
      agentStatus.textContent = "请先打开本地工作台。";
      return;
    }
    void runAgentAction("正在加载任务…", async () => {
      const id = await loadAgentHistory(agentSelect.value);
      return id ? jsonFetch(agentRunUrl(id)) : null;
    });
  };
  agentDialog.querySelector("[data-close-career-agent]").onclick = () => agentDialog.close();
  agentSelect.onchange = () => void runAgentAction("正在加载任务…", () => jsonFetch(agentRunUrl(agentSelect.value)));
  agentForm.onsubmit = event => {
    event.preventDefault();
    const goal = agentForm.elements.goal.value.trim();
    if (!goal) return;
    void runAgentAction("正在推进目标…", async () => {
      const currentOwner = owner();
      const run = await jsonFetch(agentUrl, "POST", { goal });
      if (owner() === currentOwner) {
        agentForm.reset();
        await loadAgentHistory(run.run_id).catch(() => {});
      }
      return run;
    });
  };

  const planDialog = document.getElementById("careerPlanDialog");
  const planTitle = document.getElementById("careerPlanTitle");
  const planBody = document.getElementById("careerPlanBody");
  const planStatus = document.getElementById("careerPlanStatus");
  let planBusy = false;

  planDialog.querySelector("[data-close-career-plan]").onclick = () => {
    if (!planBusy) planDialog.close();
  };
  planDialog.addEventListener("cancel", event => {
    if (planBusy) event.preventDefault();
  });
  planDialog.addEventListener("close", () => { void updateContinue(true); });

  function planButton(label, primary = false) {
    const button = element("button", label, primary ? "career-plan-button primary" : "career-plan-button");
    button.type = "button";
    return button;
  }

  async function runPlanAction(message, action, onSuccess) {
    if (planBusy) return;
    const account = owner();
    const controls = [...planDialog.querySelectorAll("button:not(:disabled), input:not(:disabled), select:not(:disabled)")];
    planBusy = true;
    planDialog.setAttribute("aria-busy", "true");
    controls.forEach(control => { control.disabled = true; });
    planStatus.textContent = message;
    planStatus.classList.remove("is-error");
    try {
      const result = await action();
      if (account !== owner() || !planDialog.open) return;
      planStatus.textContent = "";
      onSuccess(result);
    } catch (error) {
      if (account !== owner() || !planDialog.open) return;
      planStatus.textContent = error.message;
      planStatus.classList.add("is-error");
    } finally {
      controls.forEach(control => { control.disabled = false; });
      planDialog.removeAttribute("aria-busy");
      planBusy = false;
    }
  }

  function renderPlanProposal(revision) {
    planTitle.textContent = "确认计划调整";
    const diff = revision.diff || {};
    const hours = revision.weekly_hours;
    const overview = element("p", hours == null
      ? revision.reason || "确认后将应用这份调整。"
      : "本周可用 " + hours + " 小时", "career-plan-overview");
    const notes = [
      ...(diff.kept || []).map(item => item.title + " · 保留 " + item.hours + " 小时"),
      ...(diff.trimmed || []).map(item => item.title + " · 缩减为 " + item.new_hours + " 小时"),
      ...(diff.deferred || []).map(item => item.title + " · 暂缓"),
      ...(diff.needs_review || []).map(item => [item.title, item.reason].filter(Boolean).join(" · ")),
      ...(diff.feedback_notes || []).map(item => [item.title, item.note].filter(Boolean).join(" · ")),
    ];
    const footer = element("div", "", "career-plan-footer");
    const id = encodeURIComponent(revision.revision_id || revision.id);
    function decide(state) {
      void runPlanAction("正在保存…", () => jsonFetch(
        '/api/career-report/plan/replan/' + id + '/confirm', "POST", { status: state },
      ), () => planDialog.close());
    }
    const apply = planButton("确认应用", true);
    apply.onclick = () => decide("confirmed");
    const reject = planButton("暂不调整");
    reject.onclick = () => decide("rejected");
    footer.append(reject, apply);
    planBody.replaceChildren(overview);
    if (notes.length) {
      const list = element("ul", "", "career-plan-notes");
      for (const note of notes) list.append(element("li", note));
      planBody.append(list);
    }
    planBody.append(footer);
    planTitle.focus();
  }

  function renderPlanSettings(summary) {
    planTitle.textContent = "管理计划";
    function propose(payload) {
      void runPlanAction("正在生成调整方案…", () => jsonFetch(
        "/api/career-report/plan/replan", "POST", payload,
      ), renderPlanProposal);
    }
    function labeled(text, field) {
      const label = element("label", text);
      label.append(field);
      return label;
    }
    function planForm(fields, action, submit, primary = false) {
      const form = element("form", "", "career-plan-form");
      const button = planButton(action, primary);
      button.type = "submit";
      form.append(...fields, button);
      form.onsubmit = event => { event.preventDefault(); submit(); };
      return form;
    }

    planBody.replaceChildren();
    if (summary.review_due || summary.application_outcomes_count) {
      const quick = element("div", "", "career-plan-section career-plan-quick");
      const label = summary.review_due ? "计划已到复核日期" : "有已记录的求职反馈";
      const button = planButton(summary.review_due ? "开始到期复核" : "结合求职反馈复核");
      button.onclick = () => propose({ review_due: summary.review_due, include_real_feedback: true });
      quick.append(element("p", label), button);
      planBody.append(quick);
    }

    if (summary.reviewable_tasks?.length) {
      const hours = element("input");
      hours.type = "number";
      hours.min = "0.5";
      hours.max = "40";
      hours.step = "0.5";
      hours.required = true;
      hours.value = summary.weekly_hours ?? "";
      const section = element("div", "", "career-plan-section");
      section.append(planForm([labeled("本周可用工时（小时）", hours)], "预览调整", () => {
        propose({ weekly_hours: hours.valueAsNumber });
      }, true));
      planBody.append(section);
    }

    const review = element("details", "", "career-plan-review");
    review.append(element("summary", "复核安排"));
    const date = element("input");
    date.type = "date";
    date.required = true;
    date.value = summary.review_date || "";
    review.append(planForm([labeled("下次复核日期", date)], "设置日期", () => {
      propose({ review_date: date.value });
    }));
    if (summary.reviewable_tasks?.length) {
      const task = element("select");
      for (const item of summary.reviewable_tasks) {
        const option = element("option", item.title);
        option.value = item.id;
        task.append(option);
      }
      const requirement = element("textarea");
      requirement.required = true;
      requirement.maxLength = 1000;
      requirement.rows = 2;
      review.append(planForm([
        labeled("受影响的任务", task),
        labeled("更新后的岗位要求", requirement),
      ], "预览岗位变化", () => {
        const text = requirement.value.trim();
        if (text) propose({ job_change: { task_id: task.value, requirement: text } });
      }));
    }
    planBody.append(review);
  }

  function openPlan(summary) {
    planStatus.replaceChildren();
    planStatus.classList.remove("is-error");
    const revision = summary.pending_revisions?.[0];
    if (revision) renderPlanProposal(revision);
    else renderPlanSettings(summary);
    if (!planDialog.open) planDialog.showModal();
    planTitle.focus();
  }

  function navigateNextStep(step, hasTasks) {
    if (step?.url) {
      window.location.href = step.url;
    } else if (step?.target_section === "discovery") {
      document.querySelector("[data-open-discovery]")?.click();
    } else if (hasTasks && !step) {
      window.location.href = "/user-center#plan-workspace";
    } else {
      window.showSection?.("report");
    }
  }

  async function updateContinue(restoreFocus = false) {
    const version = ++continueVersion;
    const container = document.getElementById("careerContinue");
    const account = owner();
    if (!account) {
      container.replaceChildren();
      container.hidden = true;
      return;
    }
    try {
      const summary = await jsonFetch("/api/career-report/workspace-summary", "GET");
      if (account !== owner() || version !== continueVersion) return;
      const progress = summary?.task_progress;
      const next = summary?.next_steps?.find(step => step.action_type !== "discovery" || !summary.discovery_deferred);
      const pending = summary?.pending_revisions?.[0];
      const canManage = Boolean(summary?.reviewable_tasks?.length || pending || summary?.review_date);
      if (!summary?.has_active_progress || (!next && !canManage && !summary.current_goal)) {
        container.replaceChildren();
        container.hidden = true;
        return;
      }

      const art = element("div", "", "career-continue-art");
      art.setAttribute("aria-hidden", "true");
      const content = element("div", "", "career-continue-content");
      const title = summary.current_goal || next?.title || "本周计划";
      if (progress?.phase) {
        const phase = progress.phase.replace(/^第\s*(\d+)\s*—\s*\1\s*周$/, "第 $1 周");
        content.append(element("span", phase, "career-continue-phase"));
      }
      content.append(element("h2", title, "career-continue-goal"));
      const detail = next?.title || summary.last_finding?.rationale;
      if (detail && detail !== title) content.append(element("p", detail, "career-continue-description"));

      if (progress?.total) {
        const percent = Math.round(progress.completed / progress.total * 100);
        const meter = element("progress");
        meter.max = 100;
        meter.value = percent;
        meter.setAttribute("aria-label", "任务完成进度");
        const meterRow = element("div", "", "career-continue-meter");
        meterRow.append(meter, element("span", percent + "%"));
        const stats = element("div", "", "career-continue-stats");
        stats.append(element("span", "已完成 " + progress.completed + "/" + progress.total + " 项"));
        if (progress.remaining_hours > 0) {
          stats.append(element("span", "预计剩余 " + progress.remaining_hours + " 小时"));
        }
        content.append(meterRow, stats);
      }

      const actions = element("div", "", "career-continue-controls");
      if (!pending && (next || canManage || summary.current_goal)) {
        const label = next ? "继续任务" : canManage ? "查看成长计划" : "查看职业报告";
        const button = planButton(label, true);
        const arrow = element("span", "→", "career-plan-button-mark");
        arrow.setAttribute("aria-hidden", "true");
        button.append(arrow);
        button.onclick = () => navigateNextStep(next, canManage);
        actions.append(button);
      }
      if (canManage) {
        const button = planButton(
          pending ? "确认计划调整" : summary.review_due ? "复核计划" : "管理计划",
          Boolean(pending),
        );
        button.setAttribute("aria-haspopup", "dialog");
        button.onclick = () => openPlan(summary);
        actions.append(button);
      }
      content.append(actions);
      container.replaceChildren(content, art);
      container.hidden = false;
      if (restoreFocus) actions.querySelector('[aria-haspopup="dialog"], button')?.focus();
    } catch {
      // Keep the current card available if a refresh fails.
    }
  }

  window.addEventListener("app:auth-changed", () => {
    ++requestVersion;
    planDialog.close();
    planBody.replaceChildren();
    planStatus.replaceChildren();
    document.getElementById("careerContinue").hidden = true;
    agentDialog.close();
    agentForm.reset();
    agentSelect.replaceChildren();
    agentHistory.hidden = true;
    agentResult.replaceChildren();
    agentStatus.textContent = "";
    form.reset();
    results.replaceChildren();
    status.textContent = "";
    if (dialog.open) dialog.close();
    void updateContinue();
  });
  document.addEventListener("workspace:section-change", event => {
    if (event.detail === "dashboard") void updateContinue();
  });
  window.addEventListener("load", () => void updateContinue());

  document.querySelectorAll("[data-open-discovery]").forEach(button => {
    button.addEventListener("click", async () => {
      if (busy) { dialog.showModal(); return; }
      const version = ++requestVersion;
      const account = owner();
      if (formOwner !== account) { form.reset(); formOwner = account; }
      results.replaceChildren();
      status.textContent = "正在读取上次的探索…";
      dialog.showModal();
      try {
        const data = await request("GET");
        if (version !== requestVersion || account !== owner()) return;
        render(data);
        status.textContent = data.directions?.length
          ? "可以继续上次的方向，也可以补充回答或调整限制。"
          : "写下一段真实经历，或勾选参考已有简历开始探索。";
      } catch (error) {
        if (version === requestVersion) status.textContent = error.message;
      }
    });
  });

  dialog.querySelector("[data-close-discovery]").addEventListener("click", () => dialog.close());

  document.addEventListener("workspace:section-change", async event => {
    if (event.detail !== "report" || !owner()) return;
    const account = owner();
    syncReportDiscoveryNote();
    try {
      const data = await request("GET");
      const targets = document.getElementById("reportWorkflowTargets");
      if (account !== owner() || !data.selected_title || !targets || targets.dataset.edited) return;
      targets.value = data.selected_title;
      targets.dataset.edited = "true";
      targets.dispatchEvent(new Event("input", { bubbles: true }));
    } catch { /* The report's existing target input remains available. */ }
  });

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (busy) return;
    const input = new FormData(form);
    const experience = String(input.get("experience") || "").trim();
    const useResume = input.has("use_resume");
    if (!useResume && experience.length < 6) {
      status.textContent = "请至少写 6 个字的真实经历，或勾选参考已有简历。";
      return;
    }
    const rawHours = String(input.get("weekly_hours") || "").trim();
    const weeklyHours = rawHours ? Number(rawHours) : null;
    if (weeklyHours !== null && (Number.isNaN(weeklyHours) || weeklyHours <= 0 || weeklyHours > 40)) {
      status.textContent = "每周小时数需在 0.5 到 40 之间，或留空跳过。";
      return;
    }

    busy = true;
    const version = ++requestVersion;
    const account = owner();
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    status.textContent = "正在梳理经历并检索本地岗位依据…";

    const constraints = {};
    if (weeklyHours !== null) constraints.weekly_hours = weeklyHours;
    const city = String(input.get("city") || "").trim();
    if (city) constraints.city = city;
    const preferences = String(input.get("preferences") || "").trim();
    if (preferences) constraints.preferences = preferences;

    try {
      const data = await request("POST", {
        experience,
        use_resume: useResume,
        constraints,
      });
      if (version !== requestVersion || account !== owner()) return;
      render(data);
      status.textContent = data.directions?.length
        ? "可选择方向继续规划、回答追问细化判断，或暂不确定。"
        : "当前证据不足以确定方向，请补充下方追问信息。";
    } catch (error) {
      if (version === requestVersion) status.textContent = error.message;
    } finally {
      busy = false;
      button.disabled = false;
    }
  });
})();
