(function () {
  let formInitialized = false;
  let toastTimer = null;

  // 删除记录分页与作品筛选状态
  let delPage = 1;
  let delTotalPages = 1;
  let delWorkFilter = "";
  let lastRunSignature = "";

  const $ = (id) => document.getElementById(id);

  function showToast(msg, isError = false) {
    const el = $("toast");
    el.textContent = msg;
    el.style.background = isError ? "#dc2626" : "#0f172a";
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 4200);
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function splitTokens(raw) {
    return String(raw || "")
      .split(/[、,，\n\r]+/)
      .map((s) => s.trim())
      .filter(Boolean);
  }

  async function apiPost(url, body = {}) {
    const resp = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    return resp.json();
  }

  // ==================== 动态多作品列表管理（含快捷时长 + 截止日期） ====================
  function calcDateOffsetStr(days) {
    const d = new Date();
    d.setHours(0, 0, 0, 0);
    d.setDate(d.getDate() + days);
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }

  function calcDaysRemaining(dateStr) {
    if (!dateStr) return null;
    const parts = String(dateStr).slice(0, 10).split("-");
    if (parts.length !== 3) return null;
    const exp = new Date(Number(parts[0]), Number(parts[1]) - 1, Number(parts[2]));
    if (Number.isNaN(exp.getTime())) return null;
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    return Math.round((exp.getTime() - today.getTime()) / 86400000);
  }

  function updateRowExpireVisual(row) {
    const dateVal = (row.querySelector(".work-expire-inp").value || "").trim();
    const badge = row.querySelector(".expire-badge");
    const days = calcDaysRemaining(dateVal);
    row.classList.remove("is-expired");
    if (days === null) {
      badge.className = "expire-badge exp-forever";
      badge.textContent = "长期有效";
    } else if (days < 0) {
      row.classList.add("is-expired");
      badge.className = "expire-badge exp-over";
      badge.textContent = `已到期 (${dateVal})`;
    } else if (days === 0) {
      badge.className = "expire-badge exp-soon";
      badge.textContent = "今日到期";
    } else if (days <= 2) {
      badge.className = "expire-badge exp-soon";
      badge.textContent = `剩 ${days} 天`;
    } else {
      badge.className = "expire-badge exp-ok";
      badge.textContent = `剩 ${days} 天`;
    }
  }

  function refreshActiveWorksBadge() {
    const rows = document.querySelectorAll("#worksListContainer .work-item-row");
    let activeCnt = 0;
    rows.forEach((row, idx) => {
      row.querySelector(".work-idx").textContent = `#${idx + 1}`;
      updateRowExpireVisual(row);
      const chk = row.querySelector(".work-chk");
      const inp = row.querySelector(".work-inp");
      const days = calcDaysRemaining((row.querySelector(".work-expire-inp").value || "").trim());
      if (chk.checked && inp.value.trim() && (days === null || days >= 0)) activeCnt++;
    });
    $("activeWorksCountBadge").textContent = `已启用 ${activeCnt} 个`;
  }

  function appendWorkRow(titleKeyword = "", enabled = true, expiresAt = "") {
    const cleanTitle = titleKeyword.startsWith("示例投流作品") ? "" : titleKeyword;
    const cleanDate = String(expiresAt || "").trim().slice(0, 10);
    const presetVal = !cleanDate
      ? ""
      : cleanDate === calcDateOffsetStr(14)
      ? "14"
      : cleanDate === calcDateOffsetStr(7)
      ? "7"
      : cleanDate === calcDateOffsetStr(21)
      ? "21"
      : cleanDate === calcDateOffsetStr(28)
      ? "28"
      : cleanDate === calcDateOffsetStr(3)
      ? "3"
      : "custom";

    const container = $("worksListContainer");
    const row = document.createElement("div");
    row.className = "work-item-row";
    row.innerHTML = `
      <div class="work-row-main">
        <span class="work-idx">#1</span>
        <label class="check-inline" title="勾选后参与自动巡检">
          <input type="checkbox" class="work-chk" ${enabled ? "checked" : ""} /> 启用
        </label>
        <input type="text" class="input work-inp" value="${escapeHtml(cleanTitle)}" placeholder="输入视频标题关键词（如前 6~10 个字）..." />
        <button type="button" class="btn-icon-del" title="移除该作品">✕</button>
      </div>
      <div class="work-row-expire">
        <span>有效期：</span>
        <select class="input work-duration-sel" title="快捷设置执行时长">
          <option value="" ${presetVal === "" ? "selected" : ""}>长期有效</option>
          <option value="3" ${presetVal === "3" ? "selected" : ""}>3 天</option>
          <option value="7" ${presetVal === "7" ? "selected" : ""}>1 周</option>
          <option value="14" ${presetVal === "14" ? "selected" : ""}>2 周</option>
          <option value="21" ${presetVal === "21" ? "selected" : ""}>3 周</option>
          <option value="28" ${presetVal === "28" ? "selected" : ""}>4 周</option>
          <option value="custom" ${presetVal === "custom" ? "selected" : ""}>指定截止日</option>
        </select>
        <input type="date" class="input work-expire-inp" value="${escapeHtml(cleanDate)}" title="截止日期（含当天全天有效，留空表示长期有效）" />
        <span class="expire-badge exp-forever">长期有效</span>
      </div>
    `;
    const chkEl = row.querySelector(".work-chk");
    const inpEl = row.querySelector(".work-inp");
    const selEl = row.querySelector(".work-duration-sel");
    const dateEl = row.querySelector(".work-expire-inp");

    chkEl.addEventListener("change", refreshActiveWorksBadge);
    inpEl.addEventListener("input", refreshActiveWorksBadge);
    selEl.addEventListener("change", () => {
      const v = selEl.value;
      const wasExpired = row.classList.contains("is-expired");
      if (v === "") {
        dateEl.value = "";
        if (wasExpired) chkEl.checked = true;
      } else if (v !== "custom") {
        dateEl.value = calcDateOffsetStr(parseInt(v, 10));
        if (wasExpired) chkEl.checked = true;
      } else if (!dateEl.value) {
        dateEl.value = calcDateOffsetStr(14);
      }
      refreshActiveWorksBadge();
    });
    dateEl.addEventListener("change", () => {
      const wasExpired = row.classList.contains("is-expired");
      if (!dateEl.value) {
        selEl.value = "";
      } else {
        selEl.value = "custom";
        const d = calcDaysRemaining(dateEl.value);
        if (wasExpired && d !== null && d >= 0) chkEl.checked = true;
      }
      refreshActiveWorksBadge();
    });
    row.querySelector(".btn-icon-del").addEventListener("click", () => {
      row.remove();
      if (container.children.length === 0) {
        appendWorkRow("", true, calcDateOffsetStr(14));
      }
      refreshActiveWorksBadge();
    });
    container.appendChild(row);
    refreshActiveWorksBadge();
  }

  function renderWorksForm(works) {
    const container = $("worksListContainer");
    container.innerHTML = "";
    const list =
      Array.isArray(works) && works.length > 0
        ? works
        : [{ title_keyword: "", enabled: true, expires_at: calcDateOffsetStr(14) }];
    list.forEach((w) => appendWorkRow(w.title_keyword || "", w.enabled !== false, w.expires_at || ""));
  }

  function collectWorksForm() {
    const rows = document.querySelectorAll("#worksListContainer .work-item-row");
    const out = [];
    rows.forEach((row) => {
      const title = row.querySelector(".work-inp").value.trim();
      const enabled = row.querySelector(".work-chk").checked;
      const expires_at = (row.querySelector(".work-expire-inp").value || "").trim().slice(0, 10);
      if (title) {
        out.push({ title_keyword: title, enabled, expires_at });
      }
    });
    return out;
  }

  // ==================== 配置读写 ====================
  function populateConfigForm(cfg) {
    renderWorksForm(cfg.target_works || []);

    const c = cfg.cleaner || {};
    $("intervalMinutes").value = c.interval_minutes || 30;
    $("activeStart").value = c.active_start_time || "08:00";
    $("activeEnd").value = c.active_end_time || "23:59";
    $("maxWorksPerCycle").value = c.max_works_per_cycle !== undefined ? c.max_works_per_cycle : 3;
    $("workRestMin").value = c.work_rest_min_sec !== undefined ? c.work_rest_min_sec : 15;
    $("workRestMax").value = c.work_rest_max_sec !== undefined ? c.work_rest_max_sec : 35;
    $("maxDeletesPerCycle").value = c.max_deletes_per_cycle !== undefined ? c.max_deletes_per_cycle : 120;
    $("scanMode").value = c.scan_mode || "stream";
    $("preventSleep").checked = c.prevent_sleep !== false;
    $("protectAuthor").checked = c.protect_author_and_pinned !== false;
    $("incrementalStop").checked = c.incremental_stop_enabled !== false;

    const b = cfg.browser || {};
    $("realWindowMode").checked = b.headless === false;

    const r = cfg.rules || {};
    $("directKeywords").value = (r.direct_delete_keywords || []).join("、");
    $("emojiTokens").value = (r.pure_emoji_tokens || []).join("、");
    $("aiKeywords").value = (r.ai_review_keywords || []).join("、");
    $("maxEmojisBeforeDelete").value =
      r.max_emojis_before_delete !== undefined ? r.max_emojis_before_delete : 3;
    $("autoLearnKeywords").checked = r.auto_learn_keywords !== false;
    $("reviewAllWithLlm").checked = Boolean(r.review_all_new_in_stream_mode);

    const l = cfg.llm || {};
    $("llmEnabled").checked = l.enabled !== false;
    $("llmBaseUrl").value = l.base_url || "";
    $("llmApiKey").value = l.api_key || "";
    $("llmModel").value = l.model || "gemini-2.5-flash";
    $("llmContext").value = l.business_context || "";

    const f = cfg.feishu || {};
    $("feishuEnabled").checked = f.enabled !== false;
    $("feishuWebhook").value = f.webhook_url || "";
    $("feishuSecret").value = f.secret || "";
  }

  function collectConfigForm() {
    return {
      target_works: collectWorksForm(),
      cleaner: {
        interval_minutes: parseInt($("intervalMinutes").value || "30", 10),
        active_start_time: $("activeStart").value || "08:00",
        active_end_time: $("activeEnd").value || "23:59",
        max_works_per_cycle: parseInt($("maxWorksPerCycle").value || "0", 10),
        work_rest_min_sec: parseFloat($("workRestMin").value || "15"),
        work_rest_max_sec: parseFloat($("workRestMax").value || "35"),
        max_deletes_per_cycle: parseInt($("maxDeletesPerCycle").value || "120", 10),
        scan_mode: $("scanMode").value,
        prevent_sleep: $("preventSleep").checked,
        protect_author_and_pinned: $("protectAuthor").checked,
        incremental_stop_enabled: $("incrementalStop").checked,
      },
      browser: {
        headless: !$("realWindowMode").checked,
      },
      rules: {
        direct_delete_keywords: splitTokens($("directKeywords").value),
        pure_emoji_tokens: splitTokens($("emojiTokens").value),
        ai_review_keywords: splitTokens($("aiKeywords").value),
        max_emojis_before_delete: parseInt($("maxEmojisBeforeDelete").value || "0", 10),
        auto_learn_keywords: $("autoLearnKeywords").checked,
        review_all_new_in_stream_mode: $("reviewAllWithLlm").checked,
      },
      llm: {
        enabled: $("llmEnabled").checked,
        base_url: $("llmBaseUrl").value.trim(),
        api_key: $("llmApiKey").value.trim(),
        model: $("llmModel").value.trim(),
        business_context: $("llmContext").value.trim(),
      },
      feishu: {
        enabled: $("feishuEnabled").checked,
        webhook_url: $("feishuWebhook").value.trim(),
        secret: $("feishuSecret").value.trim(),
      },
    };
  }

  // ==================== 删除记录按作品筛选 + 分页加载 ====================
  async function loadDeletedLogs() {
    const pageSize = parseInt($("pageSizeSelect").value || "15", 10);
    const params = new URLSearchParams({
      work: delWorkFilter,
      page: String(delPage),
      page_size: String(pageSize),
    });
    try {
      const resp = await fetch(`/api/deleted-logs?${params.toString()}`);
      const json = await resp.json();
      if (!json.ok) return;
      const p = json.data;
      delTotalPages = p.total_pages || 1;
      if (delPage > delTotalPages) delPage = delTotalPages;

      // 更新作品筛选下拉框（保留当前已选中的作品）
      const sel = $("filterWorkSelect");
      const currentVal = delWorkFilter;
      const optionsHtml = ['<option value="">全部投流作品</option>'].concat(
        (p.works || []).map(
          (w) => `<option value="${escapeHtml(w)}" ${w === currentVal ? "selected" : ""}>《${escapeHtml(w)}》</option>`
        )
      );
      sel.innerHTML = optionsHtml.join("");

      $("deletedTotalTip").textContent = `共 ${p.total} 条记录（最新删除排在最上方）`;
      $("pageIndicator").textContent = `第 ${p.page} / ${delTotalPages} 页`;
      $("btnFirstPage").disabled = p.page <= 1;
      $("btnPrevPage").disabled = p.page <= 1;
      $("btnNextPage").disabled = p.page >= delTotalPages;

      const delBody = $("deletedTableBody");
      const rows = p.items || [];
      if (rows.length === 0) {
        delBody.innerHTML = '<tr><td colspan="6" class="empty-cell">当前筛选条件下暂无水贴记录</td></tr>';
      } else {
        delBody.innerHTML = rows
          .map((r) => {
            const badgeHtml = r.dry_run
              ? '<span class="pill pill-warn">仅识别(未删)</span>'
              : '<span class="pill pill-ok">已删除</span>';
            return `<tr>
              <td>${badgeHtml}</td>
              <td>${escapeHtml(r.logged_at)}</td>
              <td>《${escapeHtml(r.work_title)}》</td>
              <td>@${escapeHtml(r.user_name)}</td>
              <td>${escapeHtml(r.content)}</td>
              <td>${escapeHtml(r.reason)}</td>
            </tr>`;
          })
          .join("");
      }
    } catch (e) {
      // 忽略网络瞬时抖动
    }
  }

  function formatRemain(sec) {
    if (sec === null || sec === undefined) return "已暂停";
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return m > 0 ? `${m}分${s}秒后` : `${s}秒后`;
  }

  function renderDashboard(d) {
    const badge = $("stateBadge");
    const busy = d.state !== "idle";
    $("btnRunNow").disabled = busy;
    $("btnRunHeaded").disabled = busy;

    if (d.state === "logging_in") {
      $("btnLogin").classList.add("hidden");
      $("btnFinishLogin").classList.remove("hidden");
    } else {
      $("btnLogin").classList.remove("hidden");
      $("btnLogin").disabled = busy;
      $("btnFinishLogin").classList.add("hidden");
    }

    if (d.state === "running") {
      badge.className = "badge badge-running";
      badge.textContent = "🔄 正在拟人巡检清理评论中...";
    } else if (d.state === "logging_in") {
      badge.className = "badge badge-running";
      badge.textContent = "📱 请在弹出的 Chrome 中登录，进入后台后点右侧绿色按钮";
    } else if (!d.has_login_profile) {
      badge.className = "badge badge-warn";
      badge.textContent = "⚠️ 首次使用请先点右侧「扫码登录抖音」";
    } else {
      badge.className = "badge badge-idle";
      badge.textContent = d.in_active_window ? "✅ 待机值守中（处于可执行时段）" : "🌙 非执行时段休息中";
    }

    const alertEl = $("alertBanner");
    if (d.auth_warning) {
      alertEl.textContent = "⚠️ " + d.auth_warning;
      alertEl.classList.remove("hidden");
    } else {
      alertEl.classList.add("hidden");
    }

    $("toggleDelete").checked = Boolean(d.delete_enabled);
    const delCard = $("deleteSwitchCard");
    const delTag = $("deleteModeTag");
    if (d.delete_enabled) {
      delCard.classList.add("active-danger");
      delTag.className = "pill pill-ok";
      delTag.textContent = "当前：已开启（自动批量删除水贴）";
    } else {
      delCard.classList.remove("active-danger");
      delTag.className = "pill pill-warn";
      delTag.textContent = "当前：已关闭（仅识别测试，不删评论）";
    }

    $("toggleAuto").checked = Boolean(d.auto_enabled);
    const autoTag = $("autoModeTag");
    if (d.auto_enabled) {
      autoTag.className = "pill pill-ok";
      autoTag.textContent = d.in_active_window ? "自动值守中" : "等待进入可执行时段";
    } else {
      autoTag.className = "pill pill-warn";
      autoTag.textContent = "已手动暂停";
    }

    $("metricLastDeleted").textContent = d.last_deleted_count;
    $("metricLastSub").textContent = `上次扫描 ${d.last_scanned_count} 条 ｜ 识别水贴 ${d.last_marked_spam_count} 条`;
    $("metricTodayDeleted").textContent = d.today_deleted_count;
    $("metricTotalSub").textContent = `历史累计已删除 ${d.total_deleted_count} 条`;

    if (!d.auto_enabled) {
      $("metricNextRun").textContent = "已暂停";
    } else if (!d.in_active_window) {
      const st = (d.config && d.config.cleaner && d.config.cleaner.active_start_time) || "08:00";
      $("metricNextRun").textContent = `待 ${st} 启动`;
    } else {
      $("metricNextRun").textContent = `${d.next_run_time} (${formatRemain(d.next_run_remain_sec)})`;
    }
    $("metricWindowSub").textContent = `上次执行：${d.last_run_time}`;
    $("metricLeadsCount").textContent = (d.recent_leads || []).length;

    if (!formInitialized && d.config) {
      populateConfigForm(d.config);
      formInitialized = true;
    } else if (
      formInitialized &&
      d.config &&
      d.config.rules &&
      document.activeElement !== $("directKeywords")
    ) {
      const serverKws = d.config.rules.direct_delete_keywords || [];
      const localKws = splitTokens($("directKeywords").value);
      if (serverKws.length > localKws.length) {
        $("directKeywords").value = serverKws.join("、");
      }
    }

    // 当产生新的执行或删除计数变化时，自动刷新删除记录分页表（保持用户当前页码与筛选）
    const sig = `${d.last_run_time}_${d.total_deleted_count}_${d.last_marked_spam_count}_${d.state}`;
    if (sig !== lastRunSignature) {
      lastRunSignature = sig;
      loadDeletedLogs();
    }

    const leadBody = $("leadsTableBody");
    const leads = d.recent_leads || [];
    if (leads.length === 0) {
      leadBody.innerHTML = '<tr><td colspan="4" class="empty-cell">本轮暂无高意向客户询盘记录</td></tr>';
    } else {
      leadBody.innerHTML = leads
        .map(
          (l) => `<tr>
            <td>《${escapeHtml(l.work_title)}》</td>
            <td><strong>@${escapeHtml(l.user_name)}</strong></td>
            <td>${escapeHtml(l.content)}</td>
            <td>${escapeHtml(l.reason)}</td>
          </tr>`
        )
        .join("");
    }

    const logEl = $("logConsole");
    const logs = d.logs || [];
    logEl.textContent = logs.length ? logs.join("\n") : "系统就绪，等待执行巡检任务...";
  }

  async function refreshStatus() {
    try {
      const resp = await fetch("/api/status");
      const json = await resp.json();
      if (json.ok) renderDashboard(json.data);
    } catch (e) {
      $("stateBadge").className = "badge badge-warn";
      $("stateBadge").textContent = "⚠️ 本地服务连接中断（请重新双击启动助手）";
    }
  }

  // ==================== 事件绑定 ====================
  $("btnAddWork").addEventListener("click", () => appendWorkRow("", true, calcDateOffsetStr(14)));

  $("filterWorkSelect").addEventListener("change", (e) => {
    delWorkFilter = e.target.value;
    delPage = 1;
    loadDeletedLogs();
  });
  $("pageSizeSelect").addEventListener("change", () => {
    delPage = 1;
    loadDeletedLogs();
  });
  $("btnRefreshDeleted").addEventListener("click", () => loadDeletedLogs());
  $("btnFirstPage").addEventListener("click", () => {
    delPage = 1;
    loadDeletedLogs();
  });
  $("btnPrevPage").addEventListener("click", () => {
    if (delPage > 1) {
      delPage--;
      loadDeletedLogs();
    }
  });
  $("btnNextPage").addEventListener("click", () => {
    if (delPage < delTotalPages) {
      delPage++;
      loadDeletedLogs();
    }
  });

  $("toggleDelete").addEventListener("change", async (e) => {
    const res = await apiPost("/api/toggle-delete", { delete_enabled: e.target.checked });
    showToast(res.message, !res.ok);
    if (res.data) renderDashboard(res.data);
  });

  $("toggleAuto").addEventListener("change", async (e) => {
    const res = await apiPost("/api/toggle-auto", { auto_enabled: e.target.checked });
    showToast(res.message, !res.ok);
    if (res.data) renderDashboard(res.data);
  });

  async function handleSaveConfig() {
    const payload = collectConfigForm();
    const res = await apiPost("/api/config", payload);
    showToast(res.message, !res.ok);
    if (res.data) {
      populateConfigForm(res.data.config);
      renderDashboard(res.data);
      loadDeletedLogs();
    }
  }

  $("btnSaveMain").addEventListener("click", handleSaveConfig);
  $("btnSaveAdv").addEventListener("click", handleSaveConfig);

  $("btnRunNow").addEventListener("click", async () => {
    await handleSaveConfig();
    const res = await apiPost("/api/run-now", { headed: false });
    showToast(res.message, !res.ok);
    refreshStatus();
  });

  $("btnRunHeaded").addEventListener("click", async () => {
    await handleSaveConfig();
    const res = await apiPost("/api/run-now", { headed: true });
    showToast(res.message, !res.ok);
    refreshStatus();
  });

  $("btnLogin").addEventListener("click", async () => {
    const res = await apiPost("/api/login");
    showToast(res.message, !res.ok);
    refreshStatus();
  });

  $("btnFinishLogin").addEventListener("click", async () => {
    const res = await apiPost("/api/finish-login");
    showToast(res.message, !res.ok);
    if (res.data) renderDashboard(res.data);
  });

  $("btnTestLlm").addEventListener("click", async () => {
    showToast("正在请求中转站大模型测试，请稍候...");
    const res = await apiPost("/api/test-llm", {
      base_url: $("llmBaseUrl").value.trim(),
      api_key: $("llmApiKey").value.trim(),
      model: $("llmModel").value.trim(),
      business_context: $("llmContext").value.trim(),
    });
    showToast(res.message, !res.ok);
  });

  $("btnTestFeishu").addEventListener("click", async () => {
    const res = await apiPost("/api/test-feishu", {
      webhook_url: $("feishuWebhook").value.trim(),
      secret: $("feishuSecret").value.trim(),
    });
    showToast(res.message, !res.ok);
  });

  document.querySelectorAll(".chip[data-mins]").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("intervalMinutes").value = btn.getAttribute("data-mins");
    });
  });

  $("btnAllDay").addEventListener("click", () => {
    $("activeStart").value = "00:00";
    $("activeEnd").value = "23:59";
  });

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-pane").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $(btn.getAttribute("data-tab")).classList.add("active");
    });
  });

  refreshStatus();
  loadDeletedLogs();
  setInterval(refreshStatus, 2500);
})();
