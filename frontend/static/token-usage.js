(() => {
  let activeDays = 14;
  const $ = (id) => document.getElementById(id);
  const tooltip = $("tuTooltip");

  function fmtNum(n) {
    const num = Number(n || 0);
    if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(2)}M`;
    if (num >= 10_000) return `${(num / 1000).toFixed(1)}K`;
    return num.toLocaleString("zh-CN");
  }

  function fmtLatency(ms) {
    const v = Number(ms || 0);
    if (!v) return "—";
    return v >= 1000 ? `${(v / 1000).toFixed(2)}s` : `${Math.round(v)}ms`;
  }

  function fmtTime(ts) {
    if (!ts) return "—";
    const d = new Date(Number(ts) * 1000);
    const pad = (x) => String(x).padStart(2, "0");
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }

  function esc(str) {
    return String(str ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function renderDailyChart(daily) {
    const wrap = $("tuDailyChart");
    if (!Array.isArray(daily) || !daily.length) {
      wrap.innerHTML = `<div class="tu-empty">暂无每日 Token 记录</div>`;
      return;
    }
    const maxTot = Math.max(...daily.map((d) => Number(d.total_tokens || 0)), 1);
    const cols = `repeat(${daily.length}, minmax(0, 1fr))`;
    const todayKey = daily[daily.length - 1]?.date;

    const barsHtml = daily.map((d, idx) => {
      const tot = Number(d.total_tokens || 0);
      const p = Number(d.prompt_tokens || 0);
      const c = Number(d.completion_tokens || 0);
      const hPct = tot > 0 ? Math.max(4, Math.round((tot / maxTot) * 100)) : 0;
      const pRatio = tot > 0 ? Math.round((p / tot) * 100) : 0;
      const cRatio = tot > 0 ? Math.max(0, 100 - pRatio) : 0;
      const valText = tot > 0 ? fmtNum(tot) : "";
      return `
        <div class="tu-bar-col" data-idx="${idx}">
          <span class="tu-bar-val">${esc(valText)}</span>
          <div class="tu-bar-stack" style="height:${hPct}%;">
            ${pRatio ? `<div class="tu-bar-seg-prompt" style="height:${pRatio}%;"></div>` : ""}
            ${cRatio ? `<div class="tu-bar-seg-comp" style="height:${cRatio}%;"></div>` : ""}
          </div>
        </div>
      `;
    }).join("");

    const labelsHtml = daily.map((d, idx) => {
      const showLabel = daily.length <= 14 || idx % 2 === 0 || idx === daily.length - 1;
      return `<div class="tu-bar-day${d.date === todayKey ? " is-today" : ""}">${showLabel ? esc(d.label) : ""}</div>`;
    }).join("");

    wrap.innerHTML = `
      <div class="tu-bars" style="grid-template-columns:${cols};">${barsHtml}</div>
      <div class="tu-bar-labels" style="grid-template-columns:${cols};">${labelsHtml}</div>
    `;

    wrap.querySelectorAll(".tu-bar-col").forEach((col) => {
      const d = daily[Number(col.dataset.idx)];
      col.addEventListener("mouseenter", (e) => {
        tooltip.innerHTML = `
          <div><strong>${esc(d.date)}</strong></div>
          <div>总计：${Number(d.total_tokens).toLocaleString("zh-CN")} tokens（${d.calls} 次）</div>
          <div>输入：${Number(d.prompt_tokens).toLocaleString("zh-CN")} · 输出：${Number(d.completion_tokens).toLocaleString("zh-CN")}</div>
          <div>平均耗时：${fmtLatency(d.avg_latency_ms)}</div>
        `;
        tooltip.hidden = false;
        positionTooltip(e);
      });
      col.addEventListener("mousemove", positionTooltip);
      col.addEventListener("mouseleave", () => { tooltip.hidden = true; });
    });
  }

  function positionTooltip(e) {
    const pad = 14;
    const x = Math.min(window.innerWidth - 240, e.clientX + pad);
    const y = Math.max(12, e.clientY - 76);
    tooltip.style.left = `${x}px`;
    tooltip.style.top = `${y}px`;
  }

  function renderDistribution(containerId, items, nameKey) {
    const box = $(containerId);
    if (!Array.isArray(items) || !items.length) {
      box.innerHTML = `<div class="tu-empty">当前时间段暂无调用记录</div>`;
      return;
    }
    const maxVal = Math.max(...items.map((x) => Number(x.total_tokens || 0)), 1);
    box.innerHTML = items.map((item) => {
      const pct = Math.max(3, Math.round((Number(item.total_tokens || 0) / maxVal) * 100));
      const share = item.share_pct != null ? ` · ${item.share_pct}%` : "";
      return `
        <div class="tu-dist-row">
          <div class="tu-dist-top">
            <span class="tu-dist-name">${esc(item[nameKey])}</span>
            <span class="tu-dist-nums">${fmtNum(item.total_tokens)} tokens · ${item.calls} 次${share} · ${fmtLatency(item.avg_latency_ms)}</span>
          </div>
          <div class="tu-dist-track"><div class="tu-dist-fill" style="width:${pct}%;"></div></div>
        </div>
      `;
    }).join("");
  }

  function renderRecent(recent) {
    const body = $("tuRecentBody");
    $("tuRecentCount").textContent = `${Array.isArray(recent) ? recent.length : 0} 条`;
    if (!Array.isArray(recent) || !recent.length) {
      body.innerHTML = `<tr><td colspan="8" class="tu-empty-cell">暂无调用记录，使用 AI 对话、报告、改写或评估后将自动记录</td></tr>`;
      return;
    }
    body.innerHTML = recent.map((row) => `
      <tr>
        <td>${esc(fmtTime(row.created_at))}</td>
        <td><strong>${esc(row.feature_label || row.feature)}</strong></td>
        <td><code>${esc(row.model)}</code></td>
        <td class="num">${Number(row.prompt_tokens || 0).toLocaleString("zh-CN")}</td>
        <td class="num">${Number(row.completion_tokens || 0).toLocaleString("zh-CN")}</td>
        <td class="num"><strong>${Number(row.total_tokens || 0).toLocaleString("zh-CN")}</strong></td>
        <td class="num">${esc(fmtLatency(row.latency_ms))}</td>
        <td>${row.ok ? `<span class="tu-badge-ok">正常</span>` : `<span class="tu-badge-err" title="${esc(row.error_type)}">失败</span>`}</td>
      </tr>
    `).join("");
  }

  async function loadData(days = activeDays) {
    activeDays = days;
    document.querySelectorAll(".tu-range-btn").forEach((btn) => {
      btn.classList.toggle("is-active", Number(btn.dataset.days) === days);
    });
    const refreshBtn = $("tuRefreshBtn");
    if (refreshBtn) refreshBtn.disabled = true;
    try {
      const resp = await fetch(`/api/system-settings/llm-usage?days=${days}`, { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      const today = data.today || {};
      const win = data.window || {};

      $("kpiTodayTokens").textContent = fmtNum(today.total_tokens);
      $("kpiTodaySplit").textContent = `输入 ${fmtNum(today.prompt_tokens)} · 输出 ${fmtNum(today.completion_tokens)}`;
      $("kpiTodayCalls").textContent = `${today.calls || 0} 次`;
      $("kpiTodayRate").textContent = `成功率 ${today.success_rate ?? 100}%`;
      $("kpiWindowLabel").textContent = `近 ${data.window_days || days} 天总计 Token`;
      $("kpiWindowTokens").textContent = fmtNum(win.total_tokens);
      $("kpiWindowAvg").textContent = `日均 ${fmtNum(win.daily_avg_tokens)} · 共 ${win.calls || 0} 次`;
      $("kpiAvgLatency").textContent = fmtLatency(win.avg_latency_ms || today.avg_latency_ms);
      $("kpiActiveDays").textContent = `活跃 ${win.active_days || 0} / ${data.window_days || days} 天`;

      renderDailyChart(data.daily || []);
      renderDistribution("tuFeatureList", data.by_feature || [], "label");
      renderDistribution("tuModelList", data.by_model || [], "model");
      renderRecent(data.recent || []);
    } catch (err) {
      $("tuDailyChart").innerHTML = `<div class="tu-empty">加载失败：${esc(err.message)}</div>`;
    } finally {
      if (refreshBtn) refreshBtn.disabled = false;
    }
  }

  document.querySelectorAll(".tu-range-btn").forEach((btn) => {
    btn.addEventListener("click", () => void loadData(Number(btn.dataset.days) || 14));
  });
  $("tuRefreshBtn")?.addEventListener("click", () => void loadData(activeDays));
  $("tuClearBtn")?.addEventListener("click", async () => {
    if (!window.confirm("确定清空所有本地 Token 计量记录吗？此操作不可撤销。")) return;
    await fetch("/api/system-settings/llm-usage", { method: "DELETE" });
    void loadData(activeDays);
  });

  void loadData(14);
})();
