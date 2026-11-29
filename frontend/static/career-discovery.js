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

  function owner() {
    return window.getCurrentUser?.()?.username || "";
  }

  function element(tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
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

  function render(data) {
    results.replaceChildren();
    if (!data.directions?.length) return;
    results.append(element("p", "这些方向等待你亲自验证。岗位记录可帮助理解工作内容，当前招聘状态需要到原平台核对。"));
    for (const direction of data.directions) {
      const card = element("article", "");
      card.append(element("h3", direction.title), element("blockquote", direction.quote));
      card.append(element("p", direction.reason), element("p", `还需确认 · ${direction.question}`));
      card.append(element("p", `本周试一试 · ${direction.task}（约 ${direction.hours} 小时）`));
      card.append(element("p", `交付物 · ${direction.deliverable}`), element("p", `完成时核对 · ${direction.acceptance}`));
      if (direction.job_examples?.length) {
        const sources = element("details", "");
        sources.append(element("summary", "查看本地岗位原文示例"));
        for (const source of direction.job_examples) sources.append(element("p", source.label), element("pre", source.text));
        card.append(sources);
      } else card.append(element("p", "当前本地岗位库未提供示例，建议继续查找该方向的近期岗位要求。"));
      const confirm = element("button", "选择这个方向，继续规划");
      confirm.type = "button";
      confirm.className = "ca-button primary";
      confirm.addEventListener("click", async () => {
        const selectedOwner = owner();
        confirm.disabled = true;
        try {
          await request("POST", { title: direction.title }, "/select");
          await window.refreshReportResumePanel?.();
          if (owner() !== selectedOwner) return;
          window.showSection("report");
          window.showReportWizardStage?.(2);
          const targets = document.getElementById("reportWorkflowTargets");
          targets.value = direction.title;
          targets.dataset.edited = "true";
          targets.dispatchEvent(new Event("input", { bubbles: true }));
          const preferences = document.getElementById("reportWorkflowPreferences");
          if (preferences && !preferences.value) preferences.value = data.preferences || "";
          dialog.close();
        } catch (error) { status.textContent = error.message; }
        finally { confirm.disabled = false; }
      });
      card.append(confirm);
      results.append(card);
    }
  }

  async function updateContinue() {
    const version = ++continueVersion;
    const container = document.getElementById("careerContinue");
    const account = owner();
    container.replaceChildren();
    container.hidden = true;
    if (!account) return;
    try {
      const [report, discovery] = await Promise.all([
        window.fetchScopedUserState?.("career_report", true), request("GET"),
      ]);
      if (account !== owner() || version !== continueVersion) return;
      const task = report?.tracker?.plan_items?.find(item => item.source_type === "mock_interview" && item.status !== "done");
      let link;
      if (task) {
        container.append(element("p", "继续上次的面试练习"), element("strong", task.title));
        link = element("a", "补充成果，再练一次 →");
        link.href = `/?session=${encodeURIComponent(task.source_session || "")}#mock-interview`;
      } else if (["waiting_input", "waiting_review"].includes(report?.status)) {
        container.append(element("strong", "你的职业规划正在等待确认"));
        link = element("button", "继续确认方向与安排 →");
        link.type = "button";
        link.addEventListener("click", () => window.showSection("report"));
      } else if (discovery.directions?.length) {
        container.append(element("p", "继续探索职业方向"), element("strong", discovery.selected_title || discovery.directions.map(item => item.title).join("、")));
        link = element("button", "查看尝试任务 →");
        link.type = "button";
        link.addEventListener("click", () => document.querySelector("[data-open-discovery]").click());
      }
      if (link) { link.className = "ca-button"; container.append(link); container.hidden = false; }
    } catch { /* Home entry paths stay available when saved state cannot load. */ }
  }

  window.addEventListener("app:auth-changed", () => {
    ++requestVersion;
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
        status.textContent = data.directions?.length ? "可以继续上次的方向，也可以补充经历重新探索。" : "先讲一件事，之后再决定探索哪些方向。";
      } catch (error) { if (version === requestVersion) status.textContent = error.message; }
    });
  });
  dialog.querySelector("[data-close-discovery]").addEventListener("click", () => dialog.close());
  document.addEventListener("workspace:section-change", async event => {
    if (event.detail !== "report" || !owner()) return;
    const account = owner();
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
    if (busy || !form.reportValidity()) return;
    busy = true;
    const version = ++requestVersion;
    const account = owner();
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    status.textContent = "正在梳理经历、寻找方向并对照本地岗位记录…";
    const input = new FormData(form);
    try {
      const data = await request("POST", {
        experience: input.get("experience"), preferences: input.get("preferences"),
        weekly_hours: Number(input.get("weekly_hours")), use_resume: input.has("use_resume"),
      });
      if (version !== requestVersion || account !== owner()) return;
      render(data);
      status.textContent = "选择一个愿意尝试的方向，或补充经历再探索。";
    } catch (error) { if (version === requestVersion) status.textContent = error.message; }
    finally { busy = false; button.disabled = false; }
  });
})();
