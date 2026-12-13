"""Dashboard controls for independently runnable proactive operations."""

OPERATIONS_DASHBOARD_SCRIPT = r"""
<script>
(() => {
  "use strict";
  const monitor = $("proactiveMonitor");
  const settingsPanel = $("monitorSettings");
  if (!monitor || !settingsPanel) return;
  const state = {
    dirty: false, saving: false, composing: false, revision: 0,
    savedRevision: 0, refreshing: false, captured: null, activeRunId: "",
    stopRunId: "", stopTimer: null,
  };
  const editable = node => node instanceof Element &&
    (node.matches("input,textarea,select") || node.isContentEditable);
  const visible = () => monitor.classList.contains("open") &&
    monitor.getAttribute("aria-hidden") !== "true" && !document.hidden;
  window.scrmMonitorRefreshBlocked = () => !visible() || state.dirty ||
    state.saving || state.composing ||
    (monitor.contains(document.activeElement) && editable(document.activeElement));
  const hint = text => { $("monitorLimitsHint").textContent = text; };
  const dirty = event => {
    if (!editable(event.target)) return;
    state.revision += 1;
    state.dirty = true;
    hint("有未保存的修改");
  };
  settingsPanel.addEventListener("input", dirty);
  settingsPanel.addEventListener("change", dirty);
  monitor.addEventListener("compositionstart", () => { state.composing = true; });
  monitor.addEventListener("compositionend", () => { state.composing = false; });
  $("monitorLimitsSaveBtn").addEventListener("click", () => {
    state.saving = true;
    state.savedRevision = state.revision;
  }, true);
  window.scrmMonitorSaved = () => {
    state.dirty = state.savedRevision !== state.revision;
    state.saving = false;
    if (state.dirty) hint("有未保存的修改");
  };
  window.scrmMonitorSaveFinished = () => { state.saving = false; };

  const fields = [
    ["monitorOperationsEnabled", "high_intent_pipeline_enabled", "自动运行总开关", true],
    ["monitorAutoCollection", "high_intent_collection_enabled", "自动取数", true],
    ["monitorAutoChain", "high_intent_auto_chain_enabled", "自动串联后续流程", true],
    ["monitorAutoGreeting", "high_intent_first_greeting_enabled", "自动首次打招呼", true],
    ["monitorAutoFollowup", "high_intent_followup_enabled", "自动后续跟进", true],
    ["monitorAutoPick", "high_intent_pick_records_enabled", "自动发挑货记录", true],
    ["monitorPickGroupDispatch", "high_intent_pick_group_dispatch_enabled", "允许挑货记录发送到群聊", false],
    ["monitorPickRequiresGreeting", "high_intent_pick_requires_first_greeting", "挑货前先完成首次打招呼", true],
    ["monitorContactAutoResume", "proactive_contact_auto_resume_enabled", "加人风控/连续失败后自动恢复", true],
    ["monitorContactResumeInterval", "proactive_contact_resume_interval_minutes", "账号暂停恢复间隔（分钟）", 60, 1],
    ["monitorContactResumeMax", "proactive_contact_resume_max_retries", "账号每天最多自动恢复次数（0 为禁用）", 3, 0],
    ["monitorContactMidnightReset", "proactive_contact_midnight_reset_enabled", "北京时间零点重置次数并恢复加人暂停", true],
    ["monitorCustomerAutoRetry", "proactive_contact_customer_retry_enabled", "自动重试明确失败的客户", true],
    ["monitorCustomerRetryInterval", "proactive_contact_customer_retry_interval_minutes", "失败客户重试间隔（分钟）", 60, 1],
    ["monitorCustomerRetryMax", "proactive_contact_customer_retry_max_retries", "每个客户每天最多自动重试次数（0 为禁用）", 3, 0],
    ["monitorCollectionInterval", "high_intent_collection_interval_minutes", "取数间隔（分钟）", 180, 1],
    ["monitorGreetingInterval", "high_intent_first_greeting_poll_seconds", "首次招呼检查间隔（秒）", 60, 1],
    ["monitorFollowupInterval", "high_intent_followup_interval_minutes", "后续跟进间隔（分钟）", 1440, 1],
    ["monitorPickInterval", "high_intent_pick_records_poll_seconds", "挑货检查间隔（秒）", 60, 1],
    ["monitorGreetingBatch", "high_intent_greeting_batch_size", "单次首次招呼人数", 20, 1],
    ["monitorFollowupBatch", "high_intent_followup_batch_size", "单次后续跟进人数", 20, 1],
    ["monitorPickBatch", "high_intent_pick_batch_size", "单次挑货记录数", 20, 1],
    ["monitorMessageIntervalMin", "high_intent_message_interval_min_seconds", "消息间隔最小值（秒）", 8, 0, 0.1],
    ["monitorMessageIntervalMax", "high_intent_message_interval_max_seconds", "消息间隔最大值（秒）", 15, 0, 0.1],
    ["monitorMessageDailyUnlimited", "high_intent_message_daily_unlimited", "消息每日不限量", true],
    ["monitorMessageDailyLimit", "high_intent_message_daily_limit", "消息每日上限", 50, 1],
    ["monitorPickDailyUnlimited", "high_intent_pick_daily_unlimited", "挑货每日不限量", true],
    ["monitorPickDailyLimit", "high_intent_pick_daily_limit", "挑货每日上限", 50, 1],
  ];
  const grid = settingsPanel.querySelector(".grid2");
  const toggles = document.createDocumentFragment();
  for (const [id, key, label, defaultValue, min, step] of fields) {
    const input = document.createElement("input");
    input.id = id;
    input.dataset.operationKey = key;
    const wrapper = document.createElement(typeof defaultValue === "boolean" ? "label" : "div");
    if (typeof defaultValue === "boolean") {
      wrapper.className = "check";
      input.type = "checkbox";
      wrapper.append(input, document.createTextNode(" " + label));
      toggles.append(wrapper);
    } else {
      input.type = "number";
      input.min = String(min);
      input.step = String(step || 1);
      const labelNode = document.createElement("label");
      labelNode.htmlFor = id;
      labelNode.textContent = label;
      wrapper.append(labelNode, input);
      grid.append(wrapper);
    }
  }
  grid.prepend(toggles);
  const relabel = (id, label) => {
    const node = settingsPanel.querySelector(`label[for="${id}"]`);
    if (node) node.textContent = label;
  };
  relabel("monitorBatchInterval", "加人批次间隔（分钟）");
  relabel("monitorAddStart", "公共执行开始时间");
  relabel("monitorAddEnd", "公共执行结束时间");
  settingsPanel.querySelector(".monitor-card-head strong").textContent = "运行参数";
  monitor.querySelector(".monitor-head strong").textContent = "主动运营";
  window.scrmOperationSettingsPayload = () => Object.fromEntries(fields.map(([id, key, , defaultValue]) => {
    const input = $(id);
    return [key, typeof defaultValue === "boolean" ? input.checked : input.valueAsNumber];
  }));
  window.scrmHydrateOperationSettings = (settings = {}, status = {}) => {
    if (state.dirty || state.saving || state.composing ||
        (settingsPanel.contains(document.activeElement) && editable(document.activeElement))) return;
    for (const [id, key, , defaultValue] of fields) {
      const value = settings[key] ?? config[key] ?? defaultValue;
      if (typeof defaultValue === "boolean") $(id).checked = value === true;
      else $(id).value = value;
    }
  };
  window.scrmHydrateLegacyContactSettings = (settings = {}, controls = {}) => {
    if (state.dirty || state.saving || state.composing ||
        (settingsPanel.contains(document.activeElement) && editable(document.activeElement))) return;
    $("monitorAutoAdd").checked = !!settings.high_intent_auto_execute;
    $("monitorAllowRequests").checked = !!settings.proactive_contacts_enabled;
    $("monitorAddDryRun").checked = !!settings.proactive_action_dry_run;
    $("monitorSenderUserId").value = controls.sender?.user_id || settings.proactive_sender_user_id || "";
    $("monitorSenderUserId").disabled = !!config.binding_id;
    $("monitorBatchInterval").value = settings.high_intent_contact_interval_minutes ?? 60;
    $("monitorRequestIntervalMin").value = settings.proactive_contact_interval_min_seconds ?? 8;
    $("monitorRequestIntervalMax").value = settings.proactive_contact_interval_max_seconds ?? 15;
    $("monitorSearchValidity").value = Number(settings.proactive_search_cache_ttl_seconds ?? 900) / 60;
    $("monitorTargetCooldown").value = Number(settings.proactive_contact_cooldown_seconds ?? 86400) / 3600;
    $("monitorFailureThreshold").value = settings.proactive_contact_failure_threshold ?? 3;
    $("monitorAddStart").value = settings.high_intent_contact_start_time || "09:00";
    $("monitorAddEnd").value = settings.high_intent_contact_end_time || "18:00";
    document.querySelectorAll("#monitorAddWeekdays input").forEach(input => { input.checked = (settings.high_intent_contact_weekdays || [0,1,2,3,4]).includes(Number(input.value)); });
  };
  window.scrmHydrateOperationSettings();

  const toolbar = $("monitorCollectionBtn").parentElement;
  toolbar.className = "scrm-operation-commands";
  toolbar.parentElement.classList.add("scrm-commands-head");
  const single = document.createElement("div");
  single.className = "tools scrm-single-commands";
  single.setAttribute("role", "group");
  single.setAttribute("aria-label", "单步运行");
  const full = document.createElement("div");
  full.className = "tools scrm-flow-commands";
  full.setAttribute("role", "group");
  full.setAttribute("aria-label", "全流程运行");
  $("monitorRunBtn").classList.remove("primary");
  single.append($("monitorCollectionBtn"), $("monitorRunBtn"));
  const command = (id, label, parent) => {
    const button = document.createElement("button");
    button.type = "button";
    button.id = id;
    button.textContent = label;
    parent.append(button);
    return button;
  };
  const newCommands = [
    ["monitorGreetingBtn", "立即打招呼一次", "/api/high-intent/greetings"],
    ["monitorFollowupBtn", "立即后续跟进一次", "/api/high-intent/followups"],
    ["monitorPickBtn", "立即发挑货记录一次", "/api/high-intent/pick-dispatches"],
  ];
  for (const [id, label] of newCommands) command(id, label, single);
  command("monitorFullRunBtn", "立即运行全流程", full).className = "primary";
  const stop = command("monitorFullStopBtn", "停止本次全流程", full);
  stop.disabled = true;
  full.append($("monitorRefreshBtn"));
  toolbar.append(single, full);
  const warning = "再次点击确认：执行当前账户符合条件的任务。";
  for (const [id, label, endpoint] of [...newCommands,
    ["monitorFullRunBtn", "全流程", "/api/high-intent/full-runs"]]) {
    guardedHighIntentAction(id, warning, async () => {
      $("monitorRuntime").textContent = label + "处理中…";
      await api(endpoint, {method: "POST", body: "{}"});
      refreshMonitorAfterQueuedJob();
    });
  }
  stop.addEventListener("click", () => {
    if (!state.stopRunId) {
      state.stopRunId = state.activeRunId;
      clearTimeout(state.stopTimer);
      state.stopTimer = setTimeout(() => { state.stopRunId = ""; }, 10000);
    }
  }, true);
  guardedHighIntentAction("monitorFullStopBtn", "再次点击确认：停止本次全流程。", async () => {
    const runId = state.stopRunId;
    state.stopRunId = "";
    clearTimeout(state.stopTimer);
    if (!runId || runId !== state.activeRunId) throw new Error("运行任务已变化，请刷新后重新确认。");
    await api("/api/high-intent/full-runs/stop", {
      method: "POST", body: JSON.stringify({run_id: runId, confirmed: true}),
    });
    state.activeRunId = "";
    stop.disabled = true;
    refreshMonitorAfterQueuedJob();
    setTimeout(() => { stop.disabled = !state.activeRunId; }, 1100);
  });

  const statusNode = document.createElement("div");
  statusNode.id = "scrmOperationsStatus";
  statusNode.className = "monitor-card-body scrm-operation-status";
  $("monitorRuntime").after(statusNode);
  const stageLabels = {collection: "取数", contact: "加人", greeting: "首次招呼", followup: "后续跟进", pick: "挑货记录"};
  const jobLabels = {running: "运行中", waiting_window: "等待允许运行时段", completed: "已完成", error: "失败", skipped: "已跳过"};
  const flowLabels = {active: "进行中", attention: "待处理", completed: "已完成", stopped: "已停止"};
  const dateText = value => {
    if (!value) return "未安排";
    const date = new Date(typeof value === "number" ? value * 1000 : value);
    return Number.isNaN(date.getTime()) ? "未安排" : date.toLocaleString("zh-CN", {hour12: false});
  };
  const count = value => Number.isFinite(Number(value)) ? Math.max(0, Number(value)) : 0;
  const cell = (row, text, tag = "td") => {
    const node = document.createElement(tag);
    node.textContent = text;
    row.append(node);
    return node;
  };
  const metricsPanel = document.createElement("section");
  metricsPanel.className = "monitor-card scrm-metrics";
  metricsPanel.setAttribute("aria-label", "运行指标汇总");
  const metricsHead = document.createElement("div");
  metricsHead.className = "monitor-card-head";
  const metricsTitle = document.createElement("strong");
  metricsTitle.textContent = "运行汇总";
  const metricsPeriods = document.createElement("div");
  metricsPeriods.className = "tools";
  metricsPeriods.setAttribute("role", "group");
  metricsPeriods.setAttribute("aria-label", "指标统计周期");
  let metricsPeriod = "today", metricsData = null;
  for (const [period, label] of [["today", "今日"], ["total", "累计"]]) {
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.metricsPeriod = period;
    button.textContent = label;
    button.addEventListener("click", () => { metricsPeriod = period; window.scrmRenderMetrics(metricsData); });
    metricsPeriods.append(button);
  }
  metricsHead.append(metricsTitle, metricsPeriods);
  const metricsHint = document.createElement("div");
  metricsHint.className = "meta scrm-metrics-hint";
  const metricsGrid = document.createElement("div");
  metricsGrid.className = "scrm-metrics-grid";
  metricsPanel.append(metricsHead, metricsHint, metricsGrid);
  const oldStats = $("monitorRuns").querySelector(".monitor-stats");
  oldStats.style.display = "none";
  oldStats.before(metricsPanel);
  const metricFields = [
    ["collected_customers", "取数入池", "人", "新纳入客户池的 UID 去重人数"],
    ["contact_customers", "申请加人", "人", "按目标联系人去重，同一人多次申请计一人"],
    ["contact_requests", "加人申请", "次", "真实加人动作尝试，包含失败；排除模拟和搜索"],
    ["contact_requests_accepted", "申请成功", "人", "本期首次申请成功且能关联客户的人数，与通过率分母一致"],
    ["contact_requests_failed", "申请失败", "次", "加人动作执行失败次数"],
    ["contact_requests_pending", "申请执行中", "次", "已开始、尚未记录最终执行结果"],
    ["connected_customers", "确认建联", "人", "本期申请成功客户中已确认建联的人数，与通过率分子一致"],
    ["greeting_sent", "打招呼已发", "次", "首次招呼成功发送次数，按消息去重"],
    ["followup_sent", "后续跟进已发", "次", "成功发送的后续跟进消息数"],
    ["pick_records_sent", "挑货记录已发", "条", "按飞书记录去重，文字和全部图片发送完成计一条"],
  ];
  const metricsDetails = document.createElement("details");
  metricsDetails.className = "meta scrm-metrics-details";
  const metricsDetailsSummary = document.createElement("summary");
  metricsDetailsSummary.textContent = "原始操作与未归因历史数据";
  const metricsDetailsContent = document.createElement("div");
  metricsDetails.append(metricsDetailsSummary, metricsDetailsContent);
  metricsPanel.append(metricsDetails);
  window.scrmRenderMetrics = data => {
    metricsData = data;
    const values = data?.[metricsPeriod];
    for (const button of metricsPeriods.children) {
      const selected = button.dataset.metricsPeriod === metricsPeriod;
      button.classList.toggle("active", selected);
      button.setAttribute("aria-pressed", String(selected));
    }
    metricsHint.textContent = values
      ? `${metricsPeriod === "today" ? data.date + " · " : "本工作台保留的全部历史 · "}北京时间 · 当前账户所有批次 · 每 10 秒刷新，编辑时暂停`
      : String(data?.error || "正在读取运行汇总…");
    const cards = document.createDocumentFragment();
    for (const [key, label, unit, description] of metricFields) {
      const card = document.createElement("div");
      card.className = "scrm-metric";
      card.dataset.metric = key;
      card.title = description;
      const name = document.createElement("div");
      name.className = "meta";
      name.textContent = label;
      const value = document.createElement("strong");
      value.className = "scrm-metric-value";
      const displayCount = key === "contact_requests_accepted"
        ? values?.rates?.acceptance?.denominator
        : key === "connected_customers" ? values?.rates?.acceptance?.numerator : values?.[key];
      value.textContent = displayCount != null && Number.isFinite(Number(displayCount))
        ? count(displayCount).toLocaleString("zh-CN") : "—";
      const suffix = document.createElement("span");
      suffix.className = "meta";
      suffix.textContent = " " + unit;
      value.append(suffix);
      card.append(name, value);
      cards.append(card);
    }
    for (const [key, label, numeratorLabel, denominatorLabel] of [
      ["acceptance", "通过率", "确认建联", "申请成功"],
      ["first_reply", "首次回复率", "招呼后回复", "确认建联"],
      ["followup", "后续跟进率", "已跟进", "确认建联"],
    ]) {
      const metric = values?.rates?.[key];
      const card = document.createElement("div");
      card.className = "scrm-metric";
      card.dataset.metric = "rate_" + key;
      card.title = `${numeratorLabel}人数 ÷ ${denominatorLabel}人数；按首次申请成功的客户去重，排除模拟、失败发送和系统通知`;
      const name = document.createElement("div");
      name.className = "meta";
      name.textContent = label;
      const value = document.createElement("strong");
      value.className = "scrm-metric-value";
      value.textContent = metric && metric.rate != null && Number.isFinite(Number(metric.rate))
        ? (Number(metric.rate) * 100).toFixed(1) + "%" : "—";
      card.append(name, value);
      const detail = document.createElement("div");
      detail.className = "meta";
      detail.textContent = metric
        ? `${numeratorLabel} ${count(metric.numerator)} / ${denominatorLabel} ${count(metric.denominator)} 人`
        : "暂无有效样本";
      card.append(detail);
      cards.append(card);
    }
    if (values?.rates) {
      metricsHint.textContent += " · 三项比例按本期首次申请成功的同一批客户计算，截至当前的结果，按人去重";
      const history = data.rate_history || {};
      metricsHint.title = `含历史还原 ${count(history.reconstructed_requests)} 次申请；无法归因的申请 ${count(history.unmapped_requests)} 次、建联 ${count(history.unattributed_connections)} 人未计入比例`;
      metricsDetailsContent.textContent = `本期原始记录：申请成功 ${count(values.contact_requests_accepted)} 次，确认建联 ${count(values.connected_customers)} 人。全部历史未归因：申请 ${count(history.unmapped_requests)} 次，建联 ${count(history.unattributed_connections)} 人，未计入主卡片及比例。重复申请按客户去重。`;
      metricsDetails.hidden = false;
    } else {
      metricsHint.title = "";
      metricsDetailsContent.textContent = "";
      metricsDetails.hidden = true;
    }
    metricsGrid.replaceChildren(cards);
  };
  window.scrmRenderMetrics(null);
  window.scrmRenderOperations = (operations = {}) => {
    const stages = Array.isArray(operations.stages) ? operations.stages : [];
    const jobs = Array.isArray(operations.jobs) ? operations.jobs : [];
    const flows = Array.isArray(operations.flows) ? operations.flows : [];
    state.activeRunId = String(flows.find(flow => ["active", "attention"].includes(flow.status))?.run_id || "");
    stop.disabled = !state.activeRunId;
    const table = document.createElement("table");
    table.className = "scrm-operation-table";
    const thead = table.createTHead();
    const header = thead.insertRow();
    for (const text of ["板块", "自动", "下次运行", "最近结果"]) cell(header, text, "th");
    const body = table.createTBody();
    for (const stage of stages) {
      const row = body.insertRow();
      const job = jobs.filter(item => item.stage === stage.stage).sort((a, b) => Number(b.updated_at || 0) - Number(a.updated_at || 0))[0];
      const result = job?.result || {};
      const summary = [];
      if (operations.window_open === false) summary.push("时段外已暂停，开放后继续");
      if (job) summary.push(jobLabels[job.status] || String(job.status || ""));
      if (result.sent != null) summary.push(`已发 ${count(result.sent)}`);
      if (result.candidate_count != null) summary.push(`客户 ${count(result.candidate_count)}`);
      if (result.simulated != null && result.simulated !== false) summary.push(`模拟 ${typeof result.simulated === "boolean" ? "" : count(result.simulated)}`.trim());
      if (result.failed) summary.push(`失败 ${count(result.failed)}`);
      if (job?.error) summary.push(String(job.error));
      cell(row, stageLabels[stage.stage] || String(stage.stage || ""));
      cell(row, stage.enabled ? "开启" : "关闭");
      cell(row, stage.enabled ? dateText(stage.next_at) : "未安排");
      cell(row, summary.join(" · ") || "暂无运行");
    }
    const flowList = document.createElement("div");
    flowList.className = "scrm-flow-summary meta";
    for (const flow of flows.slice(0, 5)) {
      const line = document.createElement("div");
      line.textContent = `全流程 ${String(flow.run_id || "").slice(0, 8)} · ${flowLabels[flow.status] || String(flow.status || "")} · 客户 ${count(flow.member_count)} · 待处理 ${count(flow.pending_count)} · 已完成 ${count(flow.completed_count)} · 异常 ${count(flow.attention_count)}`;
      const detail = document.createElement("button");
      detail.type = "button";
      detail.textContent = "查看明细";
      detail.dataset.runId = String(flow.run_id || "");
      detail.addEventListener("click", async () => {
        const runId = detail.dataset.runId;
        if (!runId) return;
        detail.disabled = true;
        try {
          const result = await api(`/api/high-intent/full-runs/${encodeURIComponent(runId)}`, {method: "GET"});
          const members = Array.isArray(result.members) ? result.members : [];
          const table = document.createElement("table");
          table.className = "scrm-operation-members";
          const head = table.createTHead().insertRow();
          for (const label of ["客户", "当前阶段", "错误", "更新时间"]) cell(head, label, "th");
          const body = table.createTBody();
          for (const member of members) {
            const row = body.insertRow();
            cell(row, String(member.uid || ""));
            cell(row, stageLabels[member.stage] || String(member.stage || ""));
            cell(row, String(member.error || ""));
            cell(row, dateText(member.updated_at));
          }
          table.dataset.operationDetailFor = runId;
          line.append(table);
          detail.textContent = "收起明细";
          detail.onclick = () => { table.remove(); detail.textContent = "查看明细"; };
        } catch (error) {
          hint("全流程明细读取失败：" + String(error.message || error));
        } finally { detail.disabled = false; }
      });
      line.append(document.createTextNode(" "), detail);
      flowList.append(line);
    }
    statusNode.replaceChildren(table, flowList);
  };

  window.scrmMonitorCaptureState = () => {
    state.captured = {
      details: Array.from($("monitorBatchRows").querySelectorAll(".monitor-detail-row")),
      radios: Array.from($("monitorExceptionRows").querySelectorAll('input[type="radio"]:checked')).map(input => [input.name, input.value]),
      scrollTop: monitor.querySelector(".monitor-body")?.scrollTop || 0,
    };
  };
  window.scrmMonitorRestoreState = async () => {
    const captured = state.captured;
    state.captured = null;
    if (!captured) return;
    const refreshes = [];
    const buttons = Array.from($("monitorBatchRows").querySelectorAll(".monitor-batch-toggle"));
    for (const detail of captured.details) {
      const batchId = detail.id.slice("monitor-detail-".length);
      const button = buttons.find(node => node.dataset.batchId === batchId);
      if (button) {
        button.closest("tr").after(detail);
        button.textContent = "收起";
        if (typeof toggleMonitorBatchDetail === "function") {
          refreshes.push(toggleMonitorBatchDetail(batchId, button, true));
        }
      }
    }
    const radios = Array.from($("monitorExceptionRows").querySelectorAll('input[type="radio"]'));
    for (const [name, value] of captured.radios) {
      const input = radios.find(node => node.name === name && node.value === value);
      if (input) input.checked = true;
    }
    const scrollBody = monitor.querySelector(".monitor-body");
    if (scrollBody) scrollBody.scrollTop = captured.scrollTop;
    await Promise.allSettled(refreshes);
  };

  const style = document.createElement("style");
  style.textContent = `
    .monitor-card-head.scrm-commands-head { align-items:stretch; flex-direction:column; }
    .scrm-operation-commands { display:flex; flex-wrap:wrap; gap:10px; width:100%; min-width:0; }
    .scrm-operation-commands .tools { display:flex; flex-wrap:wrap; gap:6px; min-width:0; }
    .scrm-operation-commands button { min-height:34px; max-width:100%; white-space:normal; }
    .scrm-flow-commands { border-inline-start:1px solid var(--line,#ddd); padding-inline-start:10px; }
    .scrm-operation-status { border-top:1px solid var(--line,#ddd); min-width:0; overflow-x:auto; }
    .scrm-metrics { margin-bottom:12px; }
    .scrm-metrics-hint { padding:0 14px 10px; }
    .scrm-metrics-grid { display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); gap:10px; padding:0 14px 14px; }
    .scrm-metric { min-width:0; padding:12px; border:1px solid var(--line,#ddd); border-radius:8px; }
    .scrm-metric-value { display:block; margin-top:6px; font-size:24px; font-variant-numeric:tabular-nums; }
    .scrm-metric-value .meta { font-size:12px; font-weight:400; }
    .scrm-metrics [aria-pressed="true"] { background:var(--accent,#315efb); color:#fff; border-color:transparent; }
    .scrm-operation-table { width:100%; border-collapse:collapse; font-size:12px; table-layout:fixed; }
    .scrm-operation-table th, .scrm-operation-table td { text-align:left; vertical-align:top; padding:6px 4px; overflow-wrap:anywhere; }
    .scrm-operation-table th:nth-child(1) { width:16%; }
    .scrm-operation-table th:nth-child(2) { width:12%; }
    .scrm-operation-table th:nth-child(3) { width:30%; }
    .scrm-flow-summary { display:grid; gap:4px; margin-top:8px; overflow-wrap:anywhere; }
    .scrm-flow-summary > div { min-width:0; }
    .scrm-operation-members { width:100%; margin-top:4px; border-collapse:collapse; table-layout:fixed; font-size:11px; }
    .scrm-operation-members th, .scrm-operation-members td { padding:3px; text-align:left; overflow-wrap:anywhere; vertical-align:top; }
    @media(max-width:620px) {
      .scrm-metrics-grid { grid-template-columns:repeat(2,minmax(0,1fr)); gap:8px; }
      .scrm-flow-commands { border-inline-start:0; border-top:1px solid var(--line,#ddd); padding:8px 0 0; width:100%; }
      .scrm-operation-commands { gap:8px; }
      .scrm-operation-table { font-size:11px; }
    }
  `;
  document.head.append(style);
  setInterval(async () => {
    if (state.refreshing || window.scrmMonitorRefreshBlocked()) return;
    state.refreshing = true;
    try { await loadProactiveMonitor(); }
    finally { state.refreshing = false; }
  }, 10000);
})();
</script>
"""
