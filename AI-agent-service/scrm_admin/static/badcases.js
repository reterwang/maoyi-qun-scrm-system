(function () {
  "use strict";

  const state = {
    tab: "selection",
    groups: [],
    counts: {selection: 0, feedback: 0, library: 0},
    selected: new Set(),
    currentGroup: null,
    currentRun: null,
    splitSamples: new Set(),
    loading: 0,
  };

  const tabStatus = {
    selection: "pending_selection",
    feedback: "pending_feedback",
    library: "library",
  };
  const tabLabels = {
    selection: "待挑选",
    feedback: "待客服反馈",
    library: "已反馈案例库",
  };
  const severityLabels = {
    critical: "严重",
    high: "高",
    medium: "中",
    low: "低",
  };
  const statusLabels = {
    draft: "待挑选",
    pending_selection: "待挑选",
    selected: "已选中",
    publishing: "发布中",
    published: "待客服反馈",
    pending_feedback: "待客服反馈",
    awaiting_feedback: "待客服反馈",
    needs_supplement: "待补充",
    supplement: "待客服补充",
    feedback_review: "待最终确认",
    confirmed: "确认有问题",
    normal: "正常回复",
    insufficient: "信息不足",
    feedback_complete: "已反馈",
    excluded: "已排除",
    failed: "处理失败",
  };

  const $ = (id) => document.getElementById(id);
  const first = (...values) => values.find((value) => value !== undefined && value !== null && value !== "");
  const arrayOf = (value) => Array.isArray(value) ? value : [];
  const escapeHtml = (value) => String(value == null ? "" : value).replace(/[&<>"']/g, (char) => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"})[char]);
  const numberOf = (value) => Number.isFinite(Number(value)) ? Number(value) : 0;
  const idOf = (item) => String(first(item && item.id, item && item.group_id, item && item.case_group_id, ""));
  const fmtDateTime = (value) => {
    if (!value) return "-";
    const raw = Number(value);
    const date = Number.isFinite(raw) ? new Date(raw < 100000000000 ? raw * 1000 : raw) : new Date(value);
    return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString("zh-CN", {hour12: false});
  };
  const isoDay = (date) => {
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, "0");
    const day = String(date.getDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
  };

  function setDefaultDates() {
    const now = new Date();
    const end = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    end.setDate(end.getDate() - 1);
    const start = new Date(end);
    start.setDate(start.getDate() - 6);
    $("startDate").value = isoDay(start);
    $("endDate").value = isoDay(end);
  }

  function setLoading(active) {
    state.loading += active ? 1 : -1;
    state.loading = Math.max(0, state.loading);
    $("loadingLine").classList.toggle("active", state.loading > 0);
  }

  function toast(message, kind) {
    const node = document.createElement("div");
    node.className = `toast ${kind || ""}`.trim();
    node.textContent = message;
    $("toastRegion").appendChild(node);
    window.setTimeout(() => node.remove(), kind === "error" ? 6500 : 3800);
  }

  async function api(path, options) {
    const request = options || {};
    const headers = Object.assign({}, request.headers || {});
    if (request.body !== undefined && !(request.body instanceof FormData)) headers["Content-Type"] = "application/json";
    setLoading(true);
    try {
      const response = await fetch(path, Object.assign({}, request, {headers}));
      const contentType = response.headers.get("content-type") || "";
      const data = contentType.includes("application/json") ? await response.json().catch(() => ({})) : await response.text();
      if (!response.ok) {
        const detail = data && data.detail ? data.detail : data;
        const message = typeof detail === "string" ? detail : first(detail && detail.message, detail && detail.error, `请求失败（HTTP ${response.status}）`);
        throw new Error(message);
      }
      return data;
    } finally {
      setLoading(false);
    }
  }

  function filters() {
    return {
      start_at: $("startDate").value || null,
      end_at: $("endDate").value || null,
      account_id: $("accountFilter").value || null,
      case_pool: $("casePoolFilter").value || null,
      business_scope: $("businessFilter").value || null,
      test_label: $("testLabelFilter").value || null,
    };
  }

  function apiFilters() {
    const values = filters();
    const start = values.start_at ? Date.parse(`${values.start_at}T00:00:00+08:00`) : NaN;
    const end = values.end_at ? Date.parse(`${values.end_at}T00:00:00+08:00`) : NaN;
    return {
      start_at: Number.isNaN(start) ? null : Math.floor(start / 1000),
      end_at: Number.isNaN(end) ? null : Math.floor(end / 1000) + 86400,
      account_id: values.account_id,
      case_pool: values.case_pool,
      business_scope: values.business_scope,
      test_label: values.test_label,
    };
  }

  function queryString(values) {
    const query = new URLSearchParams();
    Object.entries(values).forEach(([key, value]) => {
      if (value !== null && value !== undefined && value !== "") query.set(key, value);
    });
    const rendered = query.toString();
    return rendered ? `?${rendered}` : "";
  }

  function normalizeItems(data) {
    if (Array.isArray(data)) return data;
    return arrayOf(first(data && data.items, data && data.groups, data && data.results, data && data.runs, []));
  }

  function severityOf(group) {
    return String(first(group.severity, group.suspected_severity, group.priority, "medium")).toLowerCase();
  }

  function statusOf(group) {
    return String(first(group.status, group.workflow_status, group.feedback_status, "draft")).toLowerCase();
  }

  function titleOf(group) {
    return first(group.title, group.summary, group.issue_summary, group.problem_summary, "未命名问题");
  }

  function representativeOf(group) {
    return first(
      group.representative_excerpt,
      group.representative_question,
      group.representative && first(group.representative.customer_message, group.representative.trigger_message, group.representative.content),
      group.representative_sample && first(group.representative_sample.customer_message, group.representative_sample.trigger_message, group.representative_sample.content),
      first(group.case_number, group.category, "详情中查看代表案例")
    );
  }

  function badge(text, style) {
    return `<span class="badge badge-${escapeHtml(style || "neutral")}">${escapeHtml(text)}</span>`;
  }

  function severityBadge(group) {
    const severity = severityOf(group);
    return badge(severityLabels[severity] || severity || "未评估", severityLabels[severity] ? severity : "neutral");
  }

  function statusBadge(group) {
    const status = statusOf(group);
    const good = ["confirmed", "normal", "feedback_complete"].includes(status);
    const severe = ["failed"].includes(status);
    return badge(statusLabels[status] || status || "未知", good ? "good" : severe ? "high" : "neutral");
  }

  function runCounts(run) {
    const coverage = first(run.coverage, {});
    const scanned = numberOf(first(coverage.reply_rows_in_range, run.total_candidates, run.scanned_count, run.total_count, run.source_count, run.analyzed_replies));
    const analyzed = numberOf(first(run.analyzed_replies, run.analyzed_count, run.scored_count, run.success_count, run.processed_count));
    const failed = numberOf(first(run.failed_replies, run.failed_count, run.failure_count));
    const skipped = numberOf(first(coverage.non_final_without_output, run.skipped_count, run.excluded_count));
    return {scanned, analyzed, failed, skipped};
  }

  function renderRun(run) {
    state.currentRun = run || null;
    if (!run) {
      $("runId").textContent = "尚未生成";
      $("scannedCount").textContent = "0";
      $("analyzedCount").textContent = "0";
      $("failedCount").textContent = "0";
      $("runStatus").textContent = "-";
      $("coverageAlert").className = "coverage-alert info";
      $("coverageAlert").textContent = "尚无分析批次。生成后会在这里显示实际覆盖量与失败量。";
      return;
    }
    const counts = runCounts(run);
    const status = String(first(run.status, "unknown"));
    $("runId").textContent = first(run.display_id, run.run_key, run.id, "-");
    $("scannedCount").textContent = counts.scanned.toLocaleString("zh-CN");
    $("analyzedCount").textContent = counts.analyzed.toLocaleString("zh-CN");
    $("failedCount").textContent = `${counts.failed} / ${counts.skipped}`;
    $("runStatus").textContent = statusLabels[status] || status;

    const errors = arrayOf(first(run.errors, run.failure_details, [])).map((item) => typeof item === "string" ? item : first(item.message, item.error)).filter(Boolean);
    const errorText = first(run.error, errors.slice(0, 2).join("；"));
    const incomplete = counts.failed > 0 || counts.skipped > 0 || (counts.scanned > 0 && counts.analyzed < counts.scanned);
    if (status === "running" || status === "pending" || status === "queued") {
      $("coverageAlert").className = "coverage-alert info";
      $("coverageAlert").textContent = `批次正在处理。当前已分析 ${counts.analyzed} / ${counts.scanned} 条，结果会随刷新更新。`;
    } else if (status === "failed") {
      $("coverageAlert").className = "coverage-alert error";
      $("coverageAlert").textContent = `本批次失败，不能视为生成完成。${errorText ? ` 原因：${errorText}` : " 请查看服务端任务记录后重试。"}`;
    } else if (incomplete) {
      $("coverageAlert").className = "coverage-alert warning";
      $("coverageAlert").textContent = `本次扫描 ${counts.scanned} 条，其中 ${counts.skipped} 条非最终状态且没有 AI 输出，已从 Badcase 中排除；分析失败 ${counts.failed} 条。页面频次按独立会话与问题去重。${errorText ? ` ${errorText}` : ""}`;
    } else {
      $("coverageAlert").className = "coverage-alert info";
      $("coverageAlert").textContent = `本次扫描 ${counts.scanned} 条，已分析 ${counts.analyzed} 条。页面频次按独立会话与问题去重，原始记录数单独展示。`;
    }
  }

  function renderModelCoverage(run) {
    const coverage = run && run.coverage || {};
    const note = coverage.model_screen_configured
      ? `模型复核：已检查 ${numberOf(coverage.model_screened)} 条（缓存 ${numberOf(coverage.model_cached)} 条），失败 ${numberOf(coverage.model_failed)} 条；结论仅为候选，需人工确认。`
      : "模型复核未启用：当前仅进行线索筛选，不代表业务正确性已通过模型检查。";
    $("coverageAlert").textContent += ` ${note}`;
  }

  async function loadRuns() {
    const data = await api(`/api/badcases/runs${queryString({limit: 10})}`);
    const runs = normalizeItems(data);
    renderRun(runs[0] || (data && data.latest) || null);
    renderModelCoverage(runs[0] || (data && data.latest) || null);
  }

  function updateFilterOptions(data) {
    const accounts = arrayOf(first(data && data.accounts, data && data.filter_options && data.filter_options.accounts, []));
    const scopes = arrayOf(first(data && data.business_scopes, data && data.filter_options && data.filter_options.business_scopes, []));
    const testLabels = arrayOf(first(data && data.test_labels, data && data.filter_options && data.filter_options.test_labels, []));
    const casePools = arrayOf(first(data && data.case_pools, data && data.filter_options && data.filter_options.case_pools, []));
    const accountSelect = $("accountFilter");
    const scopeSelect = $("businessFilter");
    const testLabelSelect = $("testLabelFilter");
    const casePoolSelect = $("casePoolFilter");
    const currentAccount = accountSelect.value;
    const currentScope = scopeSelect.value;
    const currentTestLabel = testLabelSelect.value;
    const currentCasePool = casePoolSelect.value;
    accounts.forEach((account) => {
      const value = String(first(account.id, account.account_id, account.value, account));
      if (!value || accountSelect.querySelector(`option[value="${CSS.escape(value)}"]`)) return;
      const option = document.createElement("option");
      option.value = value;
      option.textContent = first(account.name, account.account_name, account.label, value);
      accountSelect.appendChild(option);
    });
    scopes.forEach((scope) => {
      const value = String(first(scope.id, scope.scope_key, scope.value, scope));
      if (!value || scopeSelect.querySelector(`option[value="${CSS.escape(value)}"]`)) return;
      const option = document.createElement("option");
      option.value = value;
      option.textContent = first(scope.name, scope.label, value);
      scopeSelect.appendChild(option);
    });
    testLabels.forEach((label) => {
      const value = String(first(label.id, label.value, label));
      if (!value || testLabelSelect.querySelector(`option[value="${CSS.escape(value)}"]`)) return;
      const option = document.createElement("option");
      option.value = value;
      option.textContent = first(label.name, label.label, value);
      testLabelSelect.appendChild(option);
    });
    casePools.forEach((pool) => {
      const value = String(first(pool.id, pool.value, pool));
      if (!value || casePoolSelect.querySelector(`option[value="${CSS.escape(value)}"]`)) return;
      const option = document.createElement("option");
      option.value = value;
      option.textContent = first(pool.name, pool.label, value);
      casePoolSelect.appendChild(option);
    });
    accountSelect.value = currentAccount;
    scopeSelect.value = currentScope;
    testLabelSelect.value = currentTestLabel;
    casePoolSelect.value = currentCasePool;
  }

  function testLabelsOf(group) {
    return arrayOf(first(group.test_labels, group.testing_labels, group.case_labels, []));
  }

  function testLabelBadge(label) {
    const style = label === "典型案例" ? "typical" : label === "边界案例" ? "boundary" : label === "高风险" ? "risk" : "test";
    return badge(label, style);
  }

  function casePoolBadge(group) {
    const pool = first(group.case_pool, "answer_quality");
    const name = first(group.case_pool_name, {answer_quality: "回答质量", operational: "运行异常", needs_evidence: "待补证"}[pool], "待分类");
    const style = pool === "answer_quality" ? "good" : pool === "operational" ? "risk" : "boundary";
    return badge(name, style);
  }

  function renderGroups() {
    const rows = $("groupRows");
    $("emptyState").classList.toggle("hidden", state.groups.length > 0);
    rows.innerHTML = state.groups.map((group) => {
      const id = idOf(group);
      const reason = first(group.classification_reason, group.selection_reason, group.inclusion_reason, group.evidence_summary, "暂无分类依据");
      const testLabels = testLabelsOf(group);
      const testFocus = first(group.test_focus, "打开详情查看建议的测试重点");
      const occurrences = numberOf(first(group.suspected_count, group.occurrence_count));
      const rawSamples = numberOf(first(group.raw_sample_count, group.sample_count, occurrences));
      const conversations = numberOf(first(group.conversation_count, group.unique_conversation_count));
      const accounts = numberOf(first(group.account_count, group.unique_account_count));
      const assignee = "共享协作";
      const checked = state.selected.has(id);
      return `<tr data-group-id="${escapeHtml(id)}" class="${checked ? "selected" : ""}">
        <td class="check-cell">${state.tab === "selection" ? `<input type="checkbox" data-select-group="${escapeHtml(id)}" ${checked ? "checked" : ""} aria-label="选择 ${escapeHtml(titleOf(group))}">` : ""}</td>
        <td><div class="issue-title">${escapeHtml(titleOf(group))}</div><div class="issue-reason">${escapeHtml(reason)}</div></td>
        <td><div class="test-tags">${casePoolBadge(group)}${testLabels.length ? testLabels.map(testLabelBadge).join("") : badge("待分类", "neutral")}</div></td>
        <td><div class="test-focus">${escapeHtml(testFocus)}</div></td>
        <td>${severityBadge(group)}</td>
        <td class="number">${occurrences} / ${rawSamples}</td>
        <td class="number">${conversations} / ${accounts}</td>
        <td><div class="representative">${escapeHtml(representativeOf(group))}</div></td>
        <td>${escapeHtml(assignee)}</td>
        <td>${statusBadge(group)}</td>
      </tr>`;
    }).join("");
    updateSelectionControls();
  }

  function updateSelectionControls() {
    const size = state.selected.size;
    $("selectionSummary").textContent = size ? `已选择 ${size} 类问题` : "未选择案例";
    $("mergeButton").disabled = size < 2 || state.tab !== "selection";
    $("previewPublishButton").disabled = size < 1 || state.tab !== "selection";
    $("selectAll").checked = state.groups.length > 0 && state.groups.every((group) => state.selected.has(idOf(group)));
    $("selectAll").indeterminate = size > 0 && !$("selectAll").checked;
  }

  function applyCounts(data) {
    const counts = first(data && data.counts, data && data.status_counts, {});
    if (counts && typeof counts === "object") {
      state.counts.selection = numberOf(first(counts.pending_selection, counts.draft, counts.selection, state.counts.selection));
      state.counts.feedback = numberOf(first(counts.pending_feedback, counts.published, counts.feedback, state.counts.feedback));
      state.counts.library = numberOf(first(counts.feedback_complete, counts.confirmed, counts.library, state.counts.library));
    } else {
      state.counts[state.tab] = state.groups.length;
    }
    $("selectionCount").textContent = state.counts.selection;
    $("feedbackCount").textContent = state.counts.feedback;
    $("libraryCount").textContent = state.counts.library;
  }

  async function loadGroups() {
    const params = Object.assign({}, apiFilters(), {status: tabStatus[state.tab]});
    const data = await api(`/api/badcases/groups${queryString(params)}`);
    state.groups = normalizeItems(data);
    state.selected.clear();
    updateFilterOptions(data);
    applyCounts(data);
    renderGroups();
  }

  async function refresh() {
    try {
      await Promise.all([loadRuns(), loadGroups()]);
    } catch (error) {
      toast(error.message, "error");
    }
  }

  function sampleId(sample) {
    return String(first(sample.id, sample.sample_id, sample.source_key, ""));
  }

  function representativeSample(group) {
    const direct = first(group.representative, group.representative_sample);
    if (direct) return direct;
    const samples = samplesOf(group);
    const representativeId = String(first(group.representative_sample_id, ""));
    return samples.find((sample) => String(sampleId(sample)) === representativeId || sample.sample_role === "representative") || samples[0] || {};
  }

  function contextMessages(group) {
    const representative = representativeSample(group);
    const messages = arrayOf(first(representative.context, representative.context_messages, group.context, group.context_messages, []));
    if (messages.length) return messages;
    const trigger = first(representative.customer_message, representative.trigger_message, representative.question, group.customer_message);
    return trigger ? [{role: "customer", content: trigger, sent_at: first(representative.sent_at, representative.created_at)}] : [];
  }

  function samplesOf(group) {
    return arrayOf(first(group.samples, group.supporting_samples, group.other_samples, []));
  }

  function replyValue(group, key) {
    const representative = representativeSample(group);
    const maps = {
      ai: [representative.ai_draft, representative.ai_reply, representative.original_reply, group.ai_draft],
      edited: [representative.edited_reply, representative.human_edited_reply, representative.reviewed_reply, group.edited_reply],
      sent: [representative.sent_reply, representative.final_reply, representative.actual_reply, group.sent_reply],
    };
    return first.apply(null, maps[key] || []);
  }

  function renderMessage(message) {
    const role = String(first(message.role, message.sender_type, message.direction, "customer")).toLowerCase();
    const agent = ["assistant", "agent", "outbound", "service", "ai"].includes(role);
    const label = first(message.sender_name, message.sender, agent ? "客服 / 系统" : "客户");
    const content = first(message.content, message.text, message.message, "[非文本消息]");
    return `<div class="message ${agent ? "agent" : "customer"}"><span class="message-role">${escapeHtml(label)} · ${escapeHtml(fmtDateTime(first(message.sent_at, message.send_time, message.created_at)))}</span>${escapeHtml(content)}</div>`;
  }

  function replyBox(label, content, style, marker) {
    return `<div class="reply-box ${style || ""}"><div class="reply-label"><span>${escapeHtml(label)}</span>${marker ? `<span>${escapeHtml(marker)}</span>` : ""}</div><div class="reply-content">${escapeHtml(first(content, "未记录"))}</div></div>`;
  }

  function testSpecBlock(label, values) {
    const items = arrayOf(values).filter(Boolean);
    return `<div class="test-spec-block"><strong>${escapeHtml(label)}</strong><ul>${items.length ? items.map((item) => `<li>${escapeHtml(item)}</li>`).join("") : "<li>待客服补充</li>"}</ul></div>`;
  }

  function evidenceOf(group) {
    const representative = representativeSample(group);
    const raw = first(group.objective_evidence, group.evidence, group.selection_signals, representative.clues, []);
    const values = Array.isArray(raw) ? raw : Object.entries(raw || {}).filter((entry) => Boolean(entry[1])).map((entry) => entry[0]);
    return values.map((item) => typeof item === "string" ? item : first(item.label, item.type, item.reason)).filter(Boolean);
  }

  function renderSample(sample, representativeId) {
    const id = sampleId(sample);
    const selected = state.splitSamples.has(id);
    const isRepresentative = id && id === representativeId;
    const account = first(sample.account_name, sample.account_id, "未知账号");
    const content = first(sample.customer_message, sample.trigger_message, sample.question, sample.content, "暂无摘要");
    const exact = first(sample.association_strength, sample.evidence_level, "");
    return `<article class="sample" data-sample-id="${escapeHtml(id)}">
      <div class="sample-head">
        <input type="checkbox" data-split-sample="${escapeHtml(id)}" ${selected ? "checked" : ""} style="width:16px;min-height:16px;margin:0" aria-label="选择样本">
        <strong>${escapeHtml(account)}${isRepresentative ? " · 当前代表" : ""}</strong>
        ${exact ? badge(exact, exact === "exact" ? "good" : "neutral") : ""}
      </div>
      <div class="sample-copy">${escapeHtml(content)}</div>
      <div class="sample-actions">
        ${isRepresentative ? "" : `<button type="button" class="button-secondary" data-make-representative="${escapeHtml(id)}">设为代表案例</button>`}
      </div>
    </article>`;
  }

  function renderDetail(group) {
    const id = idOf(group);
    const representative = representativeSample(group);
    const representativeId = sampleId(representative) || String(first(group.representative_sample_id, ""));
    const context = contextMessages(group);
    const samples = samplesOf(group);
    const evidence = evidenceOf(group);
    const feedback = first(group.feedback, {});
    $("detailTitle").textContent = titleOf(group);
    $("detailKicker").textContent = `${first(group.case_no, group.case_code, `案例组 ${id}`)} · ${first(group.business_scope_name, group.business_scope, "未标明业务范围")}`;
    const readOnly = state.tab !== "selection";
    const aiDraft = replyValue(group, "ai");
    const editedReply = replyValue(group, "edited");
    const sentReply = replyValue(group, "sent");
    const sent = first(representative.send_status, representative.delivery_status, group.send_status, sentReply ? "已发送" : "未发送");
    const testLabels = testLabelsOf(group);
    const testSpec = first(group.test_spec, {});

    $("drawerBody").innerHTML = `
      <section class="detail-section">
        <h3>案例设置</h3>
        <div class="detail-grid">
          <label>问题摘要<input id="editTitle" maxlength="160" value="${escapeHtml(titleOf(group))}" ${readOnly ? "disabled" : ""}></label>
          <label>疑似严重程度
            <select id="editSeverity" ${readOnly ? "disabled" : ""}>
              ${["critical", "high", "medium", "low"].map((level) => `<option value="${level}" ${severityOf(group) === level ? "selected" : ""}>${severityLabels[level]}</option>`).join("")}
            </select>
          </label>
          <label>当前状态<input value="${escapeHtml(statusLabels[statusOf(group)] || statusOf(group))}" disabled></label>
        </div>
      </section>
      <section class="detail-section">
        <h3>测试分类与重点</h3>
        <div class="detail-meta">${casePoolBadge(group)}${testLabels.length ? testLabels.map(testLabelBadge).join("") : badge("待分类", "neutral")}</div>
        ${replyBox("分类依据", first(group.classification_reason, "暂无分类依据"), "")}
        ${replyBox("建议测试重点", first(group.test_focus, "暂无测试建议"), "sent")}
      </section>
      <section class="detail-section">
        <h3>回归测试卡片</h3>
        <div class="detail-meta">${badge(first(testSpec.readiness, "待整理"), testSpec.readiness === "可回归" ? "good" : "boundary")}</div>
        <div class="test-spec-grid">
          ${testSpecBlock("前置条件", testSpec.preconditions)}
          ${testSpecBlock("输入变体", testSpec.input_variants)}
          ${testSpecBlock("期望行为", testSpec.expected_behaviors)}
          ${testSpecBlock("禁止行为", testSpec.prohibited_behaviors)}
        </div>
        ${replyBox("判断依据", first(testSpec.oracle_basis, "待客服补充"), "")}
      </section>
      <section class="detail-section">
        <h3>客户当时在问什么</h3>
        <div class="message-stream">${context.length ? context.map(renderMessage).join("") : `<div class="form-note">没有同步到可展示的前文，当前案例应视为证据不足。</div>`}</div>
      </section>
      <section class="detail-section">
        <h3>系统当时怎么处理</h3>
        <div class="reply-compare">
          ${replyBox("AI 原稿", aiDraft, "", aiDraft ? "原始生成" : "缺失")}
          ${editedReply ? replyBox("人工修改稿", editedReply, "changed", "人工调整") : ""}
          ${replyBox("实际发送内容", sentReply, "sent", sent)}
        </div>
      </section>
      <section class="detail-section">
        <h3>为什么被选中</h3>
        <div class="evidence-list">${evidence.length ? evidence.map((item) => `<span class="evidence">${escapeHtml(item)}</span>`).join("") : `<span class="form-note">没有客观筛选线索记录。</span>`}</div>
        <p class="form-note">这里仅展示人工修改、驳回、质检和转人工等客观线索，不展示系统推测的业务原因。</p>
      </section>
      <section class="detail-section">
        <h3>同类案例</h3>
        <div id="sampleList">${samples.length ? samples.map((sample) => renderSample(sample, representativeId)).join("") : `<div class="form-note">没有辅助样本。</div>`}</div>
        ${readOnly ? "" : `<button id="openSplitButton" type="button" class="button-secondary" ${samples.length < 2 ? "disabled" : ""}>拆分选中样本</button>`}
      </section>
      ${state.tab === "feedback" ? `<section class="detail-section">
        <h3>客服反馈</h3>
        <div class="detail-grid">
          <label>你的判断
            <select id="feedbackJudgment" ${statusOf(group) === "feedback_review" ? "disabled" : ""}>
              <option value="">请选择</option>
              ${["确实有问题", "属于正常回复", "信息不足"].map((value) => `<option value="${value}" ${first(feedback.judgment, group.judgment) === value ? "selected" : ""}>${value}</option>`).join("")}
            </select>
          </label>
          <label>适用范围
            <select id="feedbackApplicability" ${statusOf(group) === "feedback_review" ? "disabled" : ""}>
              <option value="">请选择</option>
              ${["通用规则", "仅限本次个案", "尚待核实"].map((value) => `<option value="${value}" ${first(feedback.applicability, group.applicability) === value ? "selected" : ""}>${value}</option>`).join("")}
            </select>
          </label>
          <label>反馈人<input id="feedbackReviewer" maxlength="128" value="${escapeHtml(first(feedback.reviewer_open_id, group.reviewer_open_id, ""))}" ${statusOf(group) === "feedback_review" ? "disabled" : ""}></label>
          <label>辅助分类<input id="feedbackCategory" maxlength="128" value="${escapeHtml(first(feedback.business_category, group.business_category, ""))}" ${statusOf(group) === "feedback_review" ? "disabled" : ""}></label>
        </div>
        <label>哪里不对<textarea id="feedbackIssue" ${statusOf(group) === "feedback_review" ? "disabled" : ""}>${escapeHtml(first(feedback.issue_detail, group.issue_detail, ""))}</textarea></label>
        <label>为什么 / 业务原因<textarea id="feedbackReason" ${statusOf(group) === "feedback_review" ? "disabled" : ""}>${escapeHtml(first(feedback.reason, group.reason, ""))}</textarea></label>
        <label>正确应该怎么处理<textarea id="feedbackHandling" ${statusOf(group) === "feedback_review" ? "disabled" : ""}>${escapeHtml(first(feedback.correct_handling, group.correct_handling, ""))}</textarea></label>
        <label>规则依据<textarea id="feedbackBasis" ${statusOf(group) === "feedback_review" ? "disabled" : ""}>${escapeHtml(first(feedback.rule_basis, group.rule_basis, ""))}</textarea></label>
        <p class="form-note">提交完整反馈后进入待最终确认，不会自动成为正式 Badcase。</p>
      </section>` : ""}
      ${state.tab === "library" ? `<section class="detail-section">
        <h3>客服反馈</h3>
        <div class="detail-meta">${badge(first(feedback.judgment, group.judgment, group.feedback_judgment, "未填写"), "good")} ${badge(first(feedback.applicability, group.applicability, "未标明适用范围"), "neutral")}</div>
        ${replyBox("哪里不对", first(feedback.what_is_wrong, feedback.issue_detail, group.issue_detail, group.what_is_wrong), "")}
        ${replyBox("业务原因和依据", first(feedback.reason, feedback.business_reason, group.business_reason), "")}
        ${replyBox("正确处理方式", first(feedback.correct_action, feedback.correct_reply, group.correct_handling, group.correct_action), "sent")}
        <p class="form-note">确认人：${escapeHtml(first(feedback.reviewer_name, group.reviewer_name, "-"))} · ${escapeHtml(fmtDateTime(first(feedback.confirmed_at, feedback.updated_at, group.feedback_at)))}</p>
      </section>` : ""}
    `;
    $("excludeButton").classList.toggle("hidden", readOnly);
    $("saveButton").classList.toggle("hidden", readOnly);
    const awaitingFinal = statusOf(group) === "feedback_review";
    $("submitFeedbackButton").classList.toggle("hidden", state.tab !== "feedback" || awaitingFinal);
    $("requestSupplementButton").classList.toggle("hidden", state.tab !== "feedback" || !awaitingFinal);
    $("confirmBadcaseButton").classList.toggle("hidden", state.tab !== "feedback" || !awaitingFinal || first(group.judgment, "") !== "确实有问题");
    $("archiveFeedbackButton").classList.toggle("hidden", state.tab !== "feedback" || !awaitingFinal || first(group.judgment, "") === "确实有问题");
    $("drawerBackdrop").classList.remove("hidden");
    $("detailDrawer").classList.remove("hidden");
    $("detailDrawer").setAttribute("aria-hidden", "false");
    document.body.style.overflow = "hidden";
    $("closeDrawerButton").focus();

    const splitButton = $("openSplitButton");
    if (splitButton) splitButton.addEventListener("click", openSplitDialog);
  }

  async function openGroup(id) {
    try {
      state.splitSamples.clear();
      const data = await api(`/api/badcases/groups/${encodeURIComponent(id)}`);
      state.currentGroup = first(data.group, data.item, data);
      renderDetail(state.currentGroup);
    } catch (error) {
      toast(error.message, "error");
    }
  }

  function closeDrawer() {
    $("drawerBackdrop").classList.add("hidden");
    $("detailDrawer").classList.add("hidden");
    $("detailDrawer").setAttribute("aria-hidden", "true");
    document.body.style.overflow = "";
    state.currentGroup = null;
    state.splitSamples.clear();
  }

  async function saveGroup() {
    if (!state.currentGroup) return;
    const id = idOf(state.currentGroup);
    const payload = {
      title: $("editTitle").value.trim(),
      severity: $("editSeverity").value,
    };
    if (!payload.title) {
      toast("问题摘要不能为空", "error");
      return;
    }
    try {
      await api(`/api/badcases/groups/${encodeURIComponent(id)}`, {method: "PATCH", body: JSON.stringify(payload)});
      toast("案例设置已保存", "success");
      closeDrawer();
      await loadGroups();
    } catch (error) {
      toast(error.message, "error");
    }
  }

  async function excludeGroup() {
    if (!state.currentGroup || !window.confirm("确认将该问题排除为误判？排除记录仍会保留，避免重复推荐。")) return;
    try {
      await api(`/api/badcases/groups/${encodeURIComponent(idOf(state.currentGroup))}/exclude`, {method: "POST"});
      toast("已排除该问题", "success");
      closeDrawer();
      await loadGroups();
    } catch (error) {
      toast(error.message, "error");
    }
  }

  async function submitFeedback() {
    if (!state.currentGroup) return;
    const payload = {
      judgment: $("feedbackJudgment").value,
      applicability: $("feedbackApplicability").value,
      reviewer_open_id: $("feedbackReviewer").value.trim(),
      business_category: $("feedbackCategory").value.trim(),
      issue_detail: $("feedbackIssue").value.trim(),
      reason: $("feedbackReason").value.trim(),
      correct_handling: $("feedbackHandling").value.trim(),
      rule_basis: $("feedbackBasis").value.trim(),
    };
    if (!payload.judgment) {
      toast("请选择客服判断", "error");
      return;
    }
    try {
      await api(`/api/badcases/groups/${encodeURIComponent(idOf(state.currentGroup))}/feedback`, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      toast("客服反馈已提交", "success");
      closeDrawer();
      await loadGroups();
    } catch (error) {
      toast(error.message, "error");
    }
  }

  async function finalizeFeedback(decision) {
    if (!state.currentGroup) return;
    const messages = {
      confirm_badcase: "确认将该案例收入正式 Badcase 库？",
      archive: "确认归档该客服结论？该案例不会进入 Badcase 库。",
      request_supplement: "确认退回客服补充？",
    };
    if (!window.confirm(messages[decision])) return;
    try {
      await api(`/api/badcases/groups/${encodeURIComponent(idOf(state.currentGroup))}/finalize`, {
        method: "POST",
        body: JSON.stringify({decision}),
      });
      toast(decision === "confirm_badcase" ? "已收入正式 Badcase 库" : decision === "archive" ? "结论已归档" : "已退回补充", "success");
      closeDrawer();
      await loadGroups();
    } catch (error) {
      toast(error.message, "error");
    }
  }

  async function makeRepresentative(sampleIdValue) {
    if (!state.currentGroup) return;
    try {
      await api(`/api/badcases/groups/${encodeURIComponent(idOf(state.currentGroup))}/representative`, {method: "POST", body: JSON.stringify({sample_id: sampleIdValue})});
      toast("代表案例已替换", "success");
      await openGroup(idOf(state.currentGroup));
      await loadGroups();
    } catch (error) {
      toast(error.message, "error");
    }
  }

  async function mergeSelected() {
    const ids = Array.from(state.selected);
    if (ids.length < 2) return;
    if (!window.confirm(`确认合并这 ${ids.length} 类问题？仅应合并业务范围和适用规则一致的案例。`)) return;
    try {
      await api("/api/badcases/merge", {method: "POST", body: JSON.stringify({group_ids: ids})});
      toast("问题组已合并", "success");
      await loadGroups();
    } catch (error) {
      toast(error.message, "error");
    }
  }

  function openSplitDialog() {
    if (state.splitSamples.size === 0) {
      toast("请先勾选要拆出的同类样本", "error");
      return;
    }
    $("splitTitle").value = "";
    $("splitDialog").showModal();
    $("splitTitle").focus();
  }

  async function confirmSplit() {
    const title = $("splitTitle").value.trim();
    if (!state.currentGroup || !title) {
      toast("请填写新问题摘要", "error");
      return;
    }
    try {
      await api(`/api/badcases/groups/${encodeURIComponent(idOf(state.currentGroup))}/split`, {
        method: "POST",
        body: JSON.stringify({title, sample_ids: Array.from(state.splitSamples)}),
      });
      $("splitDialog").close();
      toast("选中样本已拆分", "success");
      closeDrawer();
      await loadGroups();
    } catch (error) {
      toast(error.message, "error");
    }
  }

  function previewItems(data) {
    return arrayOf(first(data && data.items, data && data.cases, data && data.preview, []));
  }

  function renderPublishPreview(data) {
    const items = previewItems(data);
    const blockedItems = arrayOf(first(data && data.blocked, []));
    const itemIssues = items.flatMap((item) => arrayOf(item.issues).map((issue) => ({item, issue: String(issue)})));
    const checks = arrayOf(first(data && data.redaction_issues, data && data.privacy_issues, data && data.warnings, [])).concat(itemIssues.map((entry) => entry.issue));
    const redactionRequired = items.some((item) => Boolean(item.redaction_required));
    const hardIssues = itemIssues.filter((entry) => !entry.issue.includes("脱敏确认"));
    const blocked = blockedItems.length > 0 || hardIssues.length > 0;
    $("publishPreviewBody").innerHTML = `
      <div class="redaction-check">
        <strong>脱敏检查：${blocked ? "存在阻断项" : checks.length ? "存在提醒" : "未发现阻断项"}</strong>
        <div>${checks.length ? checks.map((item) => escapeHtml(typeof item === "string" ? item : first(item.message, item.type))).join("；") : "仍请核对订单号、账号、联系方式和特殊权限信息；仅个案内容不得提炼为通用规则。"}</div>
        ${redactionRequired && !blocked ? `<label style="display:flex;gap:8px;align-items:flex-start;margin-top:10px"><input id="redactionConfirmed" type="checkbox" style="width:16px;min-height:16px;margin:2px 0 0"> 已核对并确认交付内容已按需要脱敏</label>` : ""}
      </div>
      ${items.length ? items.map((item) => `<article class="preview-item"><h3>${escapeHtml(titleOf(item))}</h3><div class="preview-meta">案例编号：${escapeHtml(first(item.case_number, item.case_no, item.case_code, idOf(item), "待生成"))}<br>协作方式：系统内共享<br>交付样本：1 个代表案例${arrayOf(item.supporting_samples).length ? ` + ${arrayOf(item.supporting_samples).length} 个辅助样本` : ""}</div></article>`).join("") : `<div class="empty"><div class="empty-title">没有可提交的案例</div><div class="empty-copy">所选案例可能缺少必要证据。</div></div>`}
    `;
    $("confirmPublishButton").disabled = blocked || items.length === 0 || redactionRequired;
    $("publishDialog").dataset.groupIds = JSON.stringify(Array.from(state.selected));
    $("publishDialog").dataset.redactionRequired = String(redactionRequired);
    const checkbox = $("redactionConfirmed");
    if (checkbox) checkbox.addEventListener("change", () => { $("confirmPublishButton").disabled = !checkbox.checked; });
  }

  async function previewPublish() {
    try {
      const data = await api("/api/badcases/submit/preview", {method: "POST", body: JSON.stringify({group_ids: Array.from(state.selected)})});
      renderPublishPreview(data);
      $("publishDialog").showModal();
    } catch (error) {
      toast(error.message, "error");
    }
  }

  async function confirmPublish() {
    const ids = JSON.parse($("publishDialog").dataset.groupIds || "[]");
    const redactionConfirmed = $("publishDialog").dataset.redactionRequired === "true" && Boolean($("redactionConfirmed") && $("redactionConfirmed").checked);
    try {
      $("confirmPublishButton").disabled = true;
      const result = await api("/api/badcases/submit", {method: "POST", body: JSON.stringify({group_ids: ids, redaction_confirmed: redactionConfirmed})});
      $("publishDialog").close();
      const failed = numberOf(first(result.failed_count, arrayOf(result.failures).length));
      if (failed) toast(`已提交发布，但有 ${failed} 条失败。失败项保留，可修正后重试。`, "error");
      else toast("已确认交给客服", "success");
      await Promise.all([loadGroups(), loadRuns()]);
    } catch (error) {
      $("confirmPublishButton").disabled = false;
      toast(error.message, "error");
    }
  }

  async function generateCases() {
    const visibleRange = filters();
    const range = apiFilters();
    if (!visibleRange.start_at || !visibleRange.end_at) {
      toast("请选择完整的分析时间范围", "error");
      return;
    }
    if (visibleRange.start_at > visibleRange.end_at) {
      toast("开始日期不能晚于结束日期", "error");
      return;
    }
    try {
      $("generateButton").disabled = true;
      const data = await api("/api/badcases/runs", {method: "POST", body: JSON.stringify(range)});
      renderRun(first(data.run, data));
      toast("分析任务已创建，结果会在后台持续更新", "success");
      await loadGroups();
    } catch (error) {
      toast(error.message, "error");
    } finally {
      $("generateButton").disabled = false;
    }
  }

  async function exportCases(format) {
    const params = Object.assign({}, filters(), {format});
    setLoading(true);
    try {
      const response = await fetch(`/api/badcases/export${queryString(params)}`);
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(first(data.detail && data.detail.message, data.detail, `导出失败（HTTP ${response.status}）`));
      }
      const blob = await response.blob();
      const href = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = href;
      anchor.download = `badcases-${isoDay(new Date())}.${format}`;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      URL.revokeObjectURL(href);
    } catch (error) {
      toast(error.message, "error");
    } finally {
      setLoading(false);
    }
  }

  function activateTab(tab) {
    if (!tabStatus[tab]) return;
    state.tab = tab;
    document.querySelectorAll(".tab").forEach((button) => button.setAttribute("aria-selected", String(button.dataset.tab === tab)));
    $("emptyCopy").textContent = tab === "selection" ? "调整筛选条件，或等待每日分析生成候选。" : tab === "feedback" ? "当前没有等待客服反馈或最终确认的案例。" : "当前筛选范围还没有正式入库的 Badcase。";
    loadGroups().catch((error) => toast(error.message, "error"));
  }

  function bindEvents() {
    $("refreshButton").addEventListener("click", refresh);
    $("applyFilterButton").addEventListener("click", refresh);
    $("generateButton").addEventListener("click", generateCases);
    $("mergeButton").addEventListener("click", mergeSelected);
    $("previewPublishButton").addEventListener("click", previewPublish);
    $("exportJsonButton").addEventListener("click", () => exportCases("json"));
    $("exportCsvButton").addEventListener("click", () => exportCases("csv"));
    $("closeDrawerButton").addEventListener("click", closeDrawer);
    $("drawerBackdrop").addEventListener("click", closeDrawer);
    $("saveButton").addEventListener("click", saveGroup);
    $("excludeButton").addEventListener("click", excludeGroup);
    $("submitFeedbackButton").addEventListener("click", submitFeedback);
    $("requestSupplementButton").addEventListener("click", () => finalizeFeedback("request_supplement"));
    $("archiveFeedbackButton").addEventListener("click", () => finalizeFeedback("archive"));
    $("confirmBadcaseButton").addEventListener("click", () => finalizeFeedback("confirm_badcase"));
    $("selectAll").addEventListener("change", (event) => {
      state.groups.forEach((group) => event.target.checked ? state.selected.add(idOf(group)) : state.selected.delete(idOf(group)));
      renderGroups();
    });
    document.querySelectorAll(".tab").forEach((button) => button.addEventListener("click", () => activateTab(button.dataset.tab)));
    $("groupRows").addEventListener("click", (event) => {
      const checkbox = event.target.closest("[data-select-group]");
      if (checkbox) {
        event.stopPropagation();
        checkbox.checked ? state.selected.add(checkbox.dataset.selectGroup) : state.selected.delete(checkbox.dataset.selectGroup);
        renderGroups();
        return;
      }
      const row = event.target.closest("[data-group-id]");
      if (row) openGroup(row.dataset.groupId);
    });
    $("drawerBody").addEventListener("change", (event) => {
      const checkbox = event.target.closest("[data-split-sample]");
      if (!checkbox) return;
      checkbox.checked ? state.splitSamples.add(checkbox.dataset.splitSample) : state.splitSamples.delete(checkbox.dataset.splitSample);
    });
    $("drawerBody").addEventListener("click", (event) => {
      const button = event.target.closest("[data-make-representative]");
      if (button) makeRepresentative(button.dataset.makeRepresentative);
    });
    $("closePublishDialog").addEventListener("click", () => $("publishDialog").close());
    $("cancelPublishButton").addEventListener("click", () => $("publishDialog").close());
    $("confirmPublishButton").addEventListener("click", confirmPublish);
    $("closeSplitDialog").addEventListener("click", () => $("splitDialog").close());
    $("cancelSplitButton").addEventListener("click", () => $("splitDialog").close());
    $("confirmSplitButton").addEventListener("click", confirmSplit);
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !$("detailDrawer").classList.contains("hidden") && !$("publishDialog").open && !$("splitDialog").open) closeDrawer();
    });
  }

  async function start() {
    $("app").classList.remove("hidden");
    setDefaultDates();
    bindEvents();
    await refresh();
  }

  start().catch((error) => toast(error.message, "error"));
})();
