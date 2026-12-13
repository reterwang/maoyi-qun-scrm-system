"""Offline synthetic checks of the current dashboard handoff composer; no app import."""

USER_CONFIG = {
    "module_path": r"C:\project1\AI-agent-service\wecom_customer_service_demo.py",
    "node_path": r"C:\Program Files\nodejs\node.exe",
    "timeout_seconds": 20,
}

import argparse
import ast
from contextlib import contextmanager
from copy import deepcopy
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading


class DashboardNodes(HTMLParser):
    def __init__(self):
        super().__init__()
        self.nodes = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("id"):
            self.nodes[attrs["id"]] = {
                "classes": (attrs.get("class") or "").split(),
                "disabled": "disabled" in attrs,
                "attributes": attrs,
            }


def extract_dashboard(tree):
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "DASHBOARD_HTML"
            for target in statement.targets
        ) and isinstance(statement.value, ast.Constant):
            return ast.literal_eval(statement.value)
    raise AssertionError("DASHBOARD_HTML literal not found")


def extract_function(html, name):
    match = re.search(
        rf"(?m)^    (?:async )?function {re.escape(name)}\([^\n]*\{{\n[\s\S]*?^    \}}",
        html,
    )
    if not match:
        raise AssertionError(f"dashboard function not found: {name}")
    return match.group()


def extract_const(html, name, multiline=False):
    ending = r"[\s\S]*?^    \};" if multiline else r"[^\n]*;"
    match = re.search(rf"(?m)^    const {re.escape(name)} = {ending}", html)
    if not match:
        raise AssertionError(f"dashboard constant not found: {name}")
    return match.group()


NODE_SETUP = r"""
'use strict';
const assert = require('node:assert/strict');
const nodes = new Map();
function makeNode(initial = {}) {
  const classes = new Set(initial.classes || []);
  const listeners = new Map();
  const attributes = new Map(Object.entries(initial.attributes || {}));
  return {
    value: '', dataset: {}, checked: false, disabled: !!initial.disabled,
    textContent: '', innerHTML: '', scrollTop: 0, scrollHeight: 0,
    classList: {
      contains: name => classes.has(name),
      add: (...names) => names.forEach(name => classes.add(name)),
      remove: (...names) => names.forEach(name => classes.delete(name)),
      toggle(name, force) {
        const enabled = force === undefined ? !classes.has(name) : force;
        enabled ? classes.add(name) : classes.delete(name);
        return !!enabled;
      },
    },
    addEventListener(name, callback) {
      if (!listeners.has(name)) listeners.set(name, []);
      listeners.get(name).push(callback);
    },
    dispatchEvent(event) {
      const results = (listeners.get(event.type) || []).map(callback => callback(event));
      return Promise.all(results);
    },
    querySelectorAll: () => [],
    setAttribute: (name, value) => attributes.set(name, String(value)),
    getAttribute: name => attributes.get(name), focus() {},
  };
}
const $ = id => {
  assert(nodes.has(id), `unknown DOM node: ${id}`);
  return nodes.get(id);
};
let dock;
const document = {
  body: makeNode(),
  querySelector: selector => {
    if (selector === '.reply-dock') return dock;
    assert.match(selector, /^\[data-review-(reply|handoff|extra|hint)=/);
    return null;
  },
  querySelectorAll: () => [],
};
const CSS = {escape: value => String(value)};
const window = {innerWidth: 1440};
const localStorage = {setItem() {}};
const setTimeout = () => 1; // No timer or network runs; drive each poll explicitly.
const clearTimeout = () => {};
const fetch = () => { throw new Error('network is forbidden in this fixture'); };
const esc = text => String(text || '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
const noop = () => {};
const stopMessageNotification = noop, setMessageFeedbackOpen = noop, resetSupportDraft = noop;
const applyLayoutCollapse = noop, updateSimulationTimingHint = noop, scheduleConversationRender = noop;
const markConversationRead = noop, renderMessages = noop, clearReviewDraft = noop;
const conversationReadAt = () => 0, dryRunText = () => '合成离线发送';
const layoutCollapsedKey = side => side, chainAnnotationPayload = () => ({});
let currentId, conversations, currentReplyProgress, replyComposerState;
let replyComposerView, replyComposerViewExplicit, manualReplyDraft;
let currentPendingRecords, activeAiReply, replyDecisionBusy, manualReplyImages;
let currentMessages, simulationReplyRecords, aiDraftAutoValue;
let aiReplyWaitStartedAt, aiReplyWaitRecordId, replyProgressDeadline;
let simulationStageTimer, replyProgressTimer, manualReplyCollapsed, manualImageReadsInFlight;
let manualReplySending, calls, approvals, simulationDecisions, simulationPolls;
let refreshedProgress, refreshedRecords, refreshedSimulationRecords, sendResponse, imageResponse;
let pendingReviewLoadState, aiProgressRequestId, pendingReviewsRequestId, pendingPayloadSignature;
let progressResponse, pendingResponse, pendingReviewRenderDeferred;
let messagesPayloadSignature, recordsPayloadSignature, replyDockMode;
let activeMessageId, activeRecordId, recordsPage, feedbackPage, needsPage, initialUnreadAnchorAt, activeRightTab;
const pendingReviewRequests = new Map(), reviewSendingIds = new Set(), simulationQuietDeadlines = new Map();
const isImeComposing = () => false;
const config = {manual_reply_max_images: 5};
const recordSourceIds = record => record.source_message_ids || [];
const parseJsonObject = value => typeof value === 'object' && value !== null ? value : JSON.parse(value || '{}');
const readManualReplyImage = file => imageResponse(file);
const api = async (url, options = {}) => {
  const method = options.method || 'GET';
  const conversationId = currentId;
  const call = {url, method, body: JSON.parse(options.body || '{}')};
  calls.push(call);
  if (method === 'POST') {
    const encoded = encodeURIComponent(conversationId);
    const approval = url.match(/^\/api\/reply-records\/(\d+)\/approve-send$/);
    const decision = url === `/api/simulations/${encoded}/decision`;
    assert(approval || decision || url === `/api/conversations/${encoded}/manual-reply`
      || url === `/api/simulations/${encoded}/manual-reply`, 'unexpected POST: ' + url);
    if (approval) approvals.push(Number(approval[1]));
    if (decision) simulationDecisions.push(call.body.decision);
    const result = await sendResponse(call);
    // Model the server's record refresh, never the UI state being tested.
    if (currentId === conversationId) {
      if (approval) currentPendingRecords = currentPendingRecords.filter(record => record.id !== Number(approval[1]));
      if (decision) simulationReplyRecords = simulationReplyRecords.map(record =>
        record.id === call.body.record_id ? {...record, status: 'simulated', result: {
          simulation_decision: {action: call.body.decision, final: call.body.content},
        }} : record);
    }
    return result;
  }
  assert.equal(method, 'GET');
  const target = new URL(url, 'http://synthetic.invalid');
  assert.equal(target.searchParams.get('conversation_id'), conversationId);
  if (target.pathname === '/api/ai-progress') return progressResponse();
  assert.equal(target.pathname, '/api/reply-records', 'unexpected GET');
  assert.equal(target.searchParams.get('status'), 'reviewable');
  return pendingResponse();
};
const postCalls = () => calls.filter(call => call.method === 'POST');
const loadMessages = async () => {
  if (refreshedSimulationRecords !== null) simulationReplyRecords = refreshedSimulationRecords;
};
const loadRecords = async () => {}, loadConversations = async () => {};
const loadNeeds = async () => {}, loadMembers = async () => {}, loadFeedbackRecords = async () => {};
const showSimulationStatus = noop;
const pollSimulationTurn = (...args) => simulationPolls.push(args);
function reset({paused = false, progress = {}, id = 'SYNTHETIC:handoff'} = {}) {
  nodes.clear();
  for (const [key, initial] of Object.entries(fixture.nodes)) nodes.set(key, makeNode(initial));
  dock = makeNode();
  currentId = id;
  conversations = [{conversation_id: id, paused}];
  currentReplyProgress = progress;
  replyComposerState = 'waiting'; replyComposerView = 'ai'; replyComposerViewExplicit = false; manualReplyDraft = null;
  currentPendingRecords = []; activeAiReply = null; replyDecisionBusy = false;
  manualReplyImages = []; currentMessages = []; simulationReplyRecords = [];
  aiDraftAutoValue = ''; aiReplyWaitStartedAt = 0; aiReplyWaitRecordId = null;
  replyProgressDeadline = 0; simulationStageTimer = null; replyProgressTimer = null;
  manualReplyCollapsed = true; manualImageReadsInFlight = 0; manualReplySending = false;
  calls = []; approvals = []; simulationDecisions = []; simulationPolls = [];
  refreshedProgress = null; refreshedRecords = null; refreshedSimulationRecords = null;
  pendingReviewLoadState = 'idle'; aiProgressRequestId = 0; pendingReviewsRequestId = 0;
  pendingPayloadSignature = ''; pendingReviewRenderDeferred = false; pendingReviewRequests.clear();
  reviewSendingIds.clear(); simulationQuietDeadlines.clear();
  messagesPayloadSignature = ''; recordsPayloadSignature = ''; replyDockMode = 'review';
  activeMessageId = ''; activeRecordId = ''; recordsPage = 1; feedbackPage = 1; needsPage = 1;
  initialUnreadAnchorAt = 0; activeRightTab = 'records';
  progressResponse = () => refreshedProgress || currentReplyProgress;
  pendingResponse = () => ({reply_records: refreshedRecords === null ? currentPendingRecords : refreshedRecords});
  sendResponse = () => ({status: 'sent'});
  imageResponse = async file => ({
    id: 'synthetic-image', name: file.name, content_type: file.type,
    data_url: 'data:image/png;base64,c3ludGhldGlj',
  });
  bindRealListeners();
  updateManualReplySendState();
}
function tabs(view, enabled = true) {
  assert.equal(replyComposerView, view);
  assert.equal($('manualReplyPanel').classList.contains('hidden'), false);
  assert.equal(dock.classList.contains('hidden'), false);
  for (const [id, tabView] of [['manualReplyAiTab', 'ai'], ['manualReplyToggle', 'manual']]) {
    const node = $(id);
    assert.equal(node.classList.contains('hidden'), false, id + ' hidden');
    assert.equal(node.disabled, !enabled, id + ' disabled');
    assert.equal(node.getAttribute('role'), 'tab');
    assert.equal(node.getAttribute('aria-selected'), String(tabView === view));
    assert.equal(node.getAttribute('aria-expanded'), undefined, 'obsolete disclosure ARIA');
    assert.equal(node.getAttribute('tabindex'), tabView === view ? '0' : '-1');
  }
}
function hiddenComposer(expected = 'waiting', enabled = true) {
  assert.equal(replyComposerState, expected);
  tabs('ai', enabled);
  assert.equal($('manualReplyBody').classList.contains('hidden'), true);
}
function openComposer(expected = 'manual', enabled = true) {
  assert.equal(replyComposerState, expected);
  tabs('manual', enabled);
  assert.equal($('manualReplyBody').classList.contains('hidden'), false);
  assert.equal($('aiReplyDecision').classList.contains('hidden'), true);
  assert.equal($('manualReplyInput').disabled, false);
  assert.equal($('manualReplySend').disabled, !enabled);
}
const clickManual = () => $('manualReplyToggle').dispatchEvent({type: 'click'});
const clickAi = () => $('manualReplyAiTab').dispatchEvent({type: 'click'});
const typeManual = value => {
  $('manualReplyInput').value = value;
  return $('manualReplyInput').dispatchEvent({type: 'input'});
};
const draft = (id = 101) => ({id, reply_content: `合成推荐答复 ${id}`, status: 'pending_review', created_at: id});
function setDraft(record) {
  if (isSimulationConversation()) {
    currentMessages = [{direction: 'in', message_id: 'sim-in'}];
    simulationReplyRecords = record ? [{...record, source_message_ids: ['sim-in']}] : [];
  } else currentPendingRecords = record ? [record] : [];
}
function setStage(stage) {
  const active = ['waiting_quiet', 'calling_ai', 'processing'].includes(stage);
  if (isSimulationConversation()) {
    currentMessages = stage === 'idle' ? [] : [{direction: 'in', message_id: 'sim-in'}];
    simulationReplyRecords = stage === 'idle' ? [] : [
      {...draft(90), reply_content: '', source_message_ids: ['sim-in'], status: stage === 'waiting_quiet' ? 'queued' : 'processing'},
    ];
    if (stage === 'waiting_quiet') simulationQuietDeadlines.set(currentId, Date.now() + 15000);
  }
  renderAiProgress({stage, active, paused: false, remaining_seconds: stage === 'waiting_quiet' ? 15 : 0});
}
const imageFile = {name: 'synthetic.png', type: 'image/png'};
const imagePayload = images => images.map(({name, content_type, data_url}) => ({name, content_type, data_url}));
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((done, fail) => { resolve = done; reject = fail; });
  return {promise, resolve, reject};
};
const flushMicrotasks = async () => { for (let i = 0; i < 8; i++) await Promise.resolve(); };
"""

NODE_CASES = r"""
(async () => {
  let failures = 0;
  async function group(name, check) {
    try { await check(); console.log(`PASS ${name}`); }
    catch (error) { failures++; console.error(`FAIL ${name}: ${error.stack}`); }
  }
  await group('1 handoff auto-opens; explicit unpaused progress overrides stale list; idle/failure keep manual entry', () => {
    reset({paused: true}); syncLatestAiDraftToManualReply(); openComposer('handoff_ready');
    for (const stage of ['handoff', 'idle', 'completed', 'no_reply', 'failed', 'runtime_failed', 'send_failed', 'waiting_quiet', 'calling_ai']) {
      for (const paused of [true, false]) {
        reset({paused: true}); renderAiProgress({stage, paused, active: stage === 'calling_ai'});
        syncLatestAiDraftToManualReply();
        if (paused || stage === 'handoff') {
          openComposer('handoff_ready');
          assert.equal($('manualReplyTitle').textContent, '人工接管 · 回复商户');
        } else hiddenComposer();
        assert.equal($('aiReplyDecision').classList.contains('hidden'), true);
      }
    }
  });
  await group('2 actual manual button opens a blank temporary text/image editor', async () => {
    reset(); syncLatestAiDraftToManualReply(); hiddenComposer();
    $('manualReplyInput').value = '合成旧输入'; $('manualReplyInput').dataset.aiDraftRecordId = 'old';
    aiDraftAutoValue = '合成旧草稿';
    clickManual(); openComposer();
    assert.equal($('manualReplyInput').value, ''); assert.equal(aiDraftAutoValue, '');
    assert.equal($('manualReplyInput').dataset.aiDraftRecordId, undefined);
    assert.equal(manualReplyImages.length, 0);
    $('manualReplyInput').value = '合成临时人工输入';
    $('manualReplyInput').dispatchEvent({type: 'input'});
    await addManualReplyImageFiles([imageFile]); openComposer();
    assert.equal(manualReplyImages.length, 1);
    assert.equal($('manualReplyInput').value, '合成临时人工输入');
    clickManual(); openComposer(); // Repeated invocation cannot clear an open editor.
    assert.equal($('manualReplyInput').value, '合成临时人工输入'); assert.equal(manualReplyImages.length, 1);
    manualImageReadsInFlight = 1; updateManualReplySendState(); assert.equal($('manualReplySend').disabled, true);
    manualImageReadsInFlight = 0; updateManualReplySendState(); openComposer();
  });
  await group('3 polling preserves handoff input, empty edits and attached images', async () => {
    for (const value of ['合成人工输入', '']) {
      reset({paused: true}); syncLatestAiDraftToManualReply(); openComposer('handoff_ready');
      $('manualReplyInput').value = value; $('manualReplyInput').dispatchEvent({type: 'input'});
      assert.equal(replyComposerState, 'manual');
      await addManualReplyImageFiles([imageFile]);
      const images = JSON.stringify(manualReplyImages);
      for (const id of [102, 103]) {
        currentPendingRecords = [draft(id)];
        syncLatestAiDraftToManualReply(); renderAiProgress({stage: 'pending_review', paused: true});
        openComposer(); assert.equal($('manualReplyInput').value, value);
        assert.equal(JSON.stringify(manualReplyImages), images);
      }
    }
    reset({progress: {stage: 'handoff', paused: false}}); syncLatestAiDraftToManualReply();
    await addManualReplyImageFiles([imageFile]); openComposer();
    currentPendingRecords = [draft(105)]; syncLatestAiDraftToManualReply();
    assert.equal(manualReplyImages.length, 1); assert.equal($('manualReplyInput').value, '');
    reset(); currentPendingRecords = [draft()]; syncLatestAiDraftToManualReply();
    await handleAiReplyDecision('edit'); $('manualReplyInput').value = '';
    currentPendingRecords = [draft(104)]; syncLatestAiDraftToManualReply(); openComposer('edit');
    assert.equal($('manualReplyInput').value, '', 'empty explicit AI editor overwritten');
  });
  await group('4 successful manual sends return to AI, clear bookmarks and keep handoff paused', async () => {
    for (const paused of [true, false]) {
      for (const nextDraft of [null, draft(110)]) {
        reset({paused, progress: {paused, paused_until: paused ? 2000000000 : null, stage: paused ? 'handoff' : 'idle'}});
        syncLatestAiDraftToManualReply();
        if (paused) openComposer('handoff_ready');
        else { hiddenComposer(); await clickManual(); }
        await typeManual(' 合成手动回复 ');
        await addManualReplyImageFiles([imageFile]); const expectedImages = imagePayload(manualReplyImages);
        await clickAi(); assert.equal(manualReplyDraft.content, ' 合成手动回复 ');
        await clickManual();
        // Stale draft identity must not route a manual send to approve-send.
        currentPendingRecords = [draft()]; $('manualReplyInput').dataset.aiDraftRecordId = '101';
        refreshedRecords = nextDraft ? [nextDraft] : [];
        refreshedProgress = {paused, paused_until: paused ? 2000000000 : null, stage: 'completed'};
        await sendManualReply();
        const sent = postCalls();
        assert.equal(sent.length, 1); assert.equal(sent[0].body.reply_content, '合成手动回复');
        assert.deepEqual(sent[0].body.images, expectedImages); assert.equal(sent[0].body.handoff_required, false);
        assert.equal(approvals.length, 0); assert.equal(manualReplySending, false);
        assert.equal(conversations[0].paused, paused); assert.equal(currentReplyProgress.paused, paused);
        assert.equal(calls.some(call => /resume/.test(call.url)), false);
        assert.equal(manualReplyImages.length, 0); assert.equal(manualReplyDraft, null);
        hiddenComposer(nextDraft ? 'preview' : 'waiting');
        if (nextDraft) assert.equal(activeAiReply.id, nextDraft.id);
        assert.equal($('manualReplyInput').value, nextDraft ? nextDraft.reply_content : '');
        updateReplyComposerVisibility(); tabs('ai'); // A paused conversation cannot steal the view back.
        await clickManual(); openComposer(); assert.equal($('manualReplyInput').value, '');
      }
    }
    reset({progress: {stage: 'handoff', paused: false}}); syncLatestAiDraftToManualReply();
    $('manualReplyInput').value = '合成直接发送'; await sendManualReply();
    assert.equal(postCalls().length, 1); hiddenComposer();
    // A late success cannot clear the actually selected conversation's editor.
    for (const id of ['SYNTHETIC:other', 'SIM:other']) {
      reset(); syncLatestAiDraftToManualReply(); await clickManual(); await typeManual('合成原会话');
      const waiting = deferred(); sendResponse = () => waiting.promise;
      const sending = sendManualReply();
      await selectConversation(id); hiddenComposer('waiting', false);
      // Synthetic sentinels test the late-response guard; the global send lock still blocks tab clicks.
      $('manualReplyInput').value = '合成新会话';
      manualReplyImages = [{name: imageFile.name, content_type: imageFile.type, data_url: 'data:image/png;base64,bmV3'}];
      waiting.resolve({status: 'sent'}); await sending;
      hiddenComposer(); assert.equal($('manualReplyInput').value, '合成新会话');
      assert.equal(manualReplyImages.length, 1); assert.equal(manualReplyDraft, null);
    }
  });
  await group('5 failed send preserves text/images for retry and blocks duplicate sends', async () => {
    reset(); syncLatestAiDraftToManualReply(); clickManual();
    $('manualReplyInput').value = '合成失败重试'; await addManualReplyImageFiles([imageFile]);
    const images = imagePayload(manualReplyImages);
    let reject; sendResponse = () => new Promise((resolve, fail) => { reject = fail; });
    const sending = sendManualReply();
    assert.equal(manualReplySending, true); assert.equal($('manualReplySend').disabled, true);
    await sendManualReply(); assert.equal(postCalls().length, 1, 'duplicate request escaped in-flight guard');
    toggleManualReply(); assert.equal($('manualReplyInput').value, '合成失败重试');
    reject(new Error('synthetic send failure')); await sending;
    openComposer(); assert.equal(manualReplySending, false);
    assert.equal($('manualReplyInput').value, '合成失败重试'); assert.deepEqual(imagePayload(manualReplyImages), images);
    assert.match($('manualReplyHint').textContent, /synthetic send failure/);
    replyDecisionBusy = true; updateManualReplySendState(); assert.equal($('manualReplySend').disabled, true);
    await sendManualReply(); assert.equal(postCalls().length, 1);
    replyDecisionBusy = false; updateManualReplySendState();
    sendResponse = () => ({status: 'sent'}); await sendManualReply();
    assert.equal(postCalls().length, 2); assert.deepEqual(postCalls()[1].body, postCalls()[0].body); hiddenComposer();
    reset({progress: {stage: 'handoff', paused: false}}); syncLatestAiDraftToManualReply();
    $('manualReplyInput').value = '合成接管发送失败';
    sendResponse = () => { throw new Error('synthetic handoff send failure'); };
    await sendManualReply(); openComposer('handoff_ready');
    assert.equal($('manualReplyInput').value, '合成接管发送失败');
  });
  await group('6 normal recommendation keeps adopt/edit; manual input temporarily masks draft', async () => {
    reset(); renderAiProgress({stage: 'calling_ai', paused: false, active: true}); hiddenComposer();
    currentPendingRecords = [draft()]; syncLatestAiDraftToManualReply(); hiddenComposer('preview');
    assert.equal($('aiReplyDecision').classList.contains('hidden'), false);
    assert.equal($('aiReplyDirectSend').disabled, false); assert.equal($('aiReplyEdit').disabled, false);
    assert.equal($('aiReplyPreviewText').textContent, draft().reply_content);
    await sendManualReply(); assert.equal(postCalls().length, 0); assert.equal(approvals.length, 0);
    clickManual(); openComposer(); assert.equal($('manualReplyInput').value, '');
    assert.equal($('aiReplyDecision').classList.contains('hidden'), true);
    assert.equal($('manualReplyInput').dataset.aiDraftRecordId, undefined);
    await sendManualReply(); openComposer(); assert.equal(postCalls().length, 0, 'blank reply submitted');
    await addManualReplyImageFiles([imageFile]); await sendManualReply();
    assert.equal(postCalls()[0].body.reply_content, ''); assert.equal(postCalls()[0].body.images.length, 1);
    hiddenComposer('preview'); assert.equal(activeAiReply.id, 101);
    await handleAiReplyDecision('edit'); openComposer('edit');
    assert.equal($('manualReplyInput').value, draft().reply_content);
    await sendManualReply(); assert.deepEqual(approvals, [101]);
  });
  await group('7 simulation keeps adopt/edit and both tabs; no selection/busy/sending guard switches', async () => {
    reset({id: 'SIM:synthetic', paused: true}); renderAiProgress({stage: 'handoff', paused: true});
    hiddenComposer(); await clickManual(); openComposer(); await clickAi(); hiddenComposer();
    setDraft(draft()); syncLatestAiDraftToManualReply(); hiddenComposer('preview');
    await handleAiReplyDecision('send'); assert.deepEqual(simulationDecisions, ['accept']);
    hiddenComposer(); assert.equal(manualReplyDraft, null);
    setDraft(draft(106)); syncLatestAiDraftToManualReply();
    await handleAiReplyDecision('edit'); openComposer('edit');
    await typeManual('合成修改采用'); await clickAi(); hiddenComposer('preview');
    await clickManual(); openComposer('edit'); assert.equal($('manualReplyInput').dataset.aiDraftRecordId, '106');
    await sendManualReply(); assert.deepEqual(simulationDecisions, ['accept', 'edit']); hiddenComposer();
    assert.equal(postCalls().length, 2); assert.equal(manualReplyDraft, null);
    reset({id: ''}); renderAiProgress({stage: 'idle', paused: true}); hiddenComposer('waiting', false);
    await clickManual(); assert.equal(replyComposerState, 'waiting');
    assert.equal($('manualReplySend').disabled, true);
    for (const id of ['SYNTHETIC:guard', 'SIM:guard']) {
      for (const flag of ['busy', 'sending']) {
        reset({id}); replyDecisionBusy = flag === 'busy'; manualReplySending = flag === 'sending';
        updateReplyComposerVisibility(); hiddenComposer('waiting', false);
        await clickManual(); assert.equal(replyComposerState, 'waiting');
        replyDecisionBusy = false; manualReplySending = false;
        await clickManual(); await typeManual('合成保护输入');
        replyDecisionBusy = flag === 'busy'; manualReplySending = flag === 'sending';
        updateReplyComposerVisibility(); updateManualReplySendState(); openComposer('manual', false);
        await clickAi(); assert.equal(replyComposerView, 'manual');
        assert.equal($('manualReplyInput').value, '合成保护输入');
      }
    }
  });
  await group('8 generated recommendation stays visible while draft sync loads, fails and recovers', async () => {
    for (const record_status of ['pending_review', 'suggested']) {
      reset();
      const progress = {stage: 'pending_review', record_status, reply_preview: '合成已生成答复', active: true, paused: false};
      const waiting = deferred(); progressResponse = () => progress; pendingResponse = () => waiting.promise;
      const loading = loadAiProgress(); await flushMicrotasks();
      assert.equal(pendingReviewLoadState, 'loading'); assert.equal(currentReplyProgress.stage, 'pending_review');
      assert.equal(activeAiReply, null); assert.equal($('manualReplyTitle').textContent, '推荐答复已生成'); hiddenComposer();
      waiting.reject(new Error('synthetic draft sync failure')); await loading;
      assert.equal(pendingReviewLoadState, 'failed'); assert.equal(currentReplyProgress, progress);
      assert.equal($('manualReplyTitle').textContent, '推荐答复同步失败');
      progressResponse = () => { throw new Error('synthetic progress interruption'); };
      await loadAiProgress(); assert.equal(currentReplyProgress, progress);
      assert.equal($('manualReplyTitle').textContent, '推荐答复同步失败');
      pendingResponse = () => ({reply_records: [draft(120)]}); await loadPendingReviews();
      assert.equal(pendingReviewLoadState, 'ready'); hiddenComposer('preview');
      assert.equal(activeAiReply.id, 120); assert.equal($('manualReplyTitle').textContent, '选择推荐答复');
    }
  });
  await group('9 progress failure preserves active draft and stage-only pending review', async () => {
    reset(); currentPendingRecords = [draft(121)]; syncLatestAiDraftToManualReply();
    const active = activeAiReply; const previous = {stage: 'pending_review', active: true, paused: false};
    renderAiProgress(previous); progressResponse = () => { throw new Error('synthetic progress failure'); };
    await loadAiProgress(); assert.equal(currentReplyProgress, previous); assert.equal(activeAiReply, active);
    hiddenComposer('preview'); assert.equal($('aiReplyPreviewText').textContent, draft(121).reply_content);
    reset(); const pending = {stage: 'pending_review', active: true, paused: false}; renderAiProgress(pending);
    progressResponse = () => { throw new Error('synthetic stage-only failure'); };
    await loadAiProgress(); assert.equal(currentReplyProgress, pending);
    assert.equal($('manualReplyTitle').textContent, '推荐答复已生成');
  });
  await group('10 progress request guard ignores stale success/failure and changed conversation', async () => {
    for (const rejectOld of [false, true]) {
      reset(); const old = deferred(), newest = deferred(); let request = 0;
      progressResponse = () => (++request === 1 ? old.promise : newest.promise);
      const first = loadAiProgress(), second = loadAiProgress();
      newest.resolve({stage: 'completed', paused: false, active: false}); await second;
      if (rejectOld) old.reject(new Error('synthetic stale failure'));
      else old.resolve({stage: 'handoff', paused: true});
      await first; assert.equal(aiProgressRequestId, 2); assert.equal(currentReplyProgress.stage, 'completed'); hiddenComposer();
      assert.equal($('manualReplyTitle').textContent, '本轮已处理');
    }
    reset(); const old = deferred(); progressResponse = () => old.promise;
    const loading = loadAiProgress(); currentId = 'SYNTHETIC:other';
    renderAiProgress({stage: 'no_reply', paused: false}); old.resolve({stage: 'handoff', paused: true});
    await loading; assert.equal(currentReplyProgress.stage, 'no_reply'); hiddenComposer();
  });
  await group('11 explicit completed/no-reply/failure titles never fall back to idle', () => {
    for (const [stage, title] of Object.entries({no_reply: '本轮无需回复', runtime_failed: 'AI 调用失败', send_failed: '回复发送失败', completed: '本轮已处理', failed: '状态读取失败'})) {
      reset(); renderAiProgress({stage, paused: false, active: false}); hiddenComposer();
      assert.equal($('manualReplyTitle').textContent, title);
    }
  });
  await group('12 real/SIM waiting, quiet and processing tabs preserve handwriting, empty edits and images', async () => {
    for (const id of ['SYNTHETIC:bookmark', 'SIM:bookmark']) {
      for (const stage of ['idle', 'waiting_quiet', 'calling_ai', 'processing']) {
        reset({id}); setStage(stage); hiddenComposer();
        if (stage === 'waiting_quiet') assert.match($('manualReplyTitle').textContent, /15s等待，剩余 \d+ 秒/);
        if (['calling_ai', 'processing'].includes(stage)) assert.match($('replyWaitTimer').textContent, /已等待/);
        await clickManual(); openComposer(); await typeManual(`合成手写 ${stage}`);
        if (isSimulationConversation() && stage === 'waiting_quiet') assert.equal($('simulationMerchantPanel').classList.contains('hidden'), true);
        $('manualReplyHandoff').checked = true; $('manualReplyKnowledgeExtra').checked = true;
        await addManualReplyImageFiles([imageFile]); const images = imagePayload(manualReplyImages);
        for (let attempt = 0; attempt < 2; attempt++) {
          await clickAi(); hiddenComposer();
          if (isSimulationConversation() && stage === 'waiting_quiet') assert.equal($('simulationMerchantPanel').classList.contains('hidden'), false);
          assert.equal(manualReplyDraft.content, `合成手写 ${stage}`);
          assert.deepEqual(imagePayload(manualReplyDraft.images), images);
          assert.equal(manualReplyImages.length, 0);
          assert.equal(manualReplyDraft.knowledgeExtra, true); assert.equal(manualReplyDraft.handoff, true);
          setStage(stage); hiddenComposer();
          await clickManual(); openComposer(); assert.equal($('manualReplyInput').value, `合成手写 ${stage}`);
          assert.deepEqual(imagePayload(manualReplyImages), images);
          assert.equal($('manualReplyHandoff').checked, true); assert.equal($('manualReplyKnowledgeExtra').checked, true);
        }
        await typeManual(''); await clickAi(); await clickManual(); openComposer();
        assert.equal($('manualReplyInput').value, ''); assert.deepEqual(imagePayload(manualReplyImages), images);
        assert.equal(postCalls().length, 0);
      }
    }
    reset({paused: true}); syncLatestAiDraftToManualReply(); openComposer('handoff_ready');
    await clickAi(); hiddenComposer();
    for (const stage of ['handoff', 'completed', 'waiting_quiet', 'calling_ai']) {
      renderAiProgress({stage, paused: true, active: stage === 'calling_ai'});
      syncLatestAiDraftToManualReply(); hiddenComposer(); assert.equal(replyComposerViewExplicit, true);
    }
    await clickManual(); openComposer();
  });
  await group('13 real/SIM new AI draft updates preview without overwriting manual/edit text, images or record ID', async () => {
    for (const id of ['SYNTHETIC:draft', 'SIM:draft']) {
      for (const edit of [false, true]) {
        reset({id}); setDraft(draft(130)); syncLatestAiDraftToManualReply(); hiddenComposer('preview');
        if (edit) await handleAiReplyDecision('edit'); else await clickManual();
        await typeManual(edit ? '' : '合成人工保留'); await addManualReplyImageFiles([imageFile]);
        const images = imagePayload(manualReplyImages);
        for (const recordId of [131, 132]) {
          setDraft(draft(recordId)); syncLatestAiDraftToManualReply();
          openComposer(edit ? 'edit' : 'manual');
          assert.equal(activeAiReply.id, recordId); assert.equal($('aiReplyPreviewText').textContent, draft(recordId).reply_content);
          assert.equal($('manualReplyInput').value, edit ? '' : '合成人工保留');
          assert.equal($('manualReplyInput').dataset.aiDraftRecordId, edit ? '130' : undefined);
          assert.deepEqual(imagePayload(manualReplyImages), images);
        }
        await clickAi(); hiddenComposer('preview');
        assert.equal($('aiReplyPreviewText').textContent, draft(132).reply_content);
        assert.equal($('manualReplyInput').value, draft(132).reply_content);
        assert.equal($('manualReplyInput').dataset.aiDraftRecordId, '132');
        assert.equal(manualReplyDraft.state, edit ? 'edit' : 'manual');
        assert.equal(manualReplyDraft.recordId, edit ? '130' : '');
        setDraft(draft(133)); syncLatestAiDraftToManualReply(); hiddenComposer('preview');
        assert.equal($('aiReplyPreviewText').textContent, draft(133).reply_content);
        await clickManual(); openComposer(edit ? 'edit' : 'manual');
        assert.equal($('manualReplyInput').value, edit ? '' : '合成人工保留');
        assert.equal($('manualReplyInput').dataset.aiDraftRecordId, edit ? '130' : undefined);
        assert.deepEqual(imagePayload(manualReplyImages), images);
      }
    }
  });
  await group('14 SIM waiting text/image sends POST, draft rewrite remains decision, success/failure and duplicate guard', async () => {
    for (const stage of ['idle', 'waiting_quiet', 'processing']) {
      for (const imageOnly of [false, true]) {
        reset({id: 'SIM:waiting-send'}); setStage(stage); await clickManual(); openComposer();
        await sendManualReply(); assert.equal(postCalls().length, 0, 'blank waiting reply submitted');
        await typeManual(imageOnly ? '' : ' 合成等待期人工回复 ');
        if (imageOnly) await addManualReplyImageFiles([imageFile]);
        const images = imagePayload(manualReplyImages);
        await clickAi(); await clickManual();
        const waiting = deferred(); sendResponse = () => waiting.promise;
        const sending = sendManualReply();
        assert.equal(manualReplySending, true); tabs('manual', false);
        await sendManualReply(); assert.equal(postCalls().length, 1);
        await clickAi(); assert.equal(replyComposerView, 'manual');
        waiting.resolve({status: 'sent'}); await sending;
        const sent = postCalls()[0]; assert.match(sent.url, /^\/api\/simulations\/SIM%3Awaiting-send\/manual-reply$/);
        assert.equal(sent.body.content, imageOnly ? '' : '合成等待期人工回复'); assert.deepEqual(sent.body.images, images);
        hiddenComposer(); assert.equal(manualReplyDraft, null); assert.equal(manualReplyImages.length, 0);
        await clickManual(); openComposer(); assert.equal($('manualReplyInput').value, '');
      }
    }
    for (const withImage of [false, true]) {
      reset({id: 'SIM:recommendation'}); setDraft(draft(140)); syncLatestAiDraftToManualReply();
      await clickManual(); await typeManual('合成另写回复');
      if (withImage) await addManualReplyImageFiles([imageFile]);
      await clickAi(); await clickManual();
      await sendManualReply(); hiddenComposer(activeAiReply ? 'preview' : 'waiting');
      assert.equal(postCalls().length, 1); assert.equal(manualReplyDraft, null); assert.equal(manualReplyImages.length, 0);
      if (withImage) { assert.match(postCalls()[0].url, /\/manual-reply$/); assert.equal(postCalls()[0].body.images.length, 1); }
      else { assert.deepEqual(simulationDecisions, ['rewrite']); assert.equal(postCalls()[0].body.content, '合成另写回复'); }
    }
    reset({id: 'SIM:retry'}); setStage('processing'); await clickManual(); await typeManual('合成失败重试');
    await addManualReplyImageFiles([imageFile]); const images = imagePayload(manualReplyImages);
    sendResponse = () => { throw new Error('synthetic simulation failure'); };
    await sendManualReply(); openComposer(); assert.equal($('manualReplyInput').value, '合成失败重试');
    assert.deepEqual(imagePayload(manualReplyImages), images); assert.match($('manualReplyHint').textContent, /synthetic simulation failure/);
    await clickAi(); await clickManual(); assert.equal($('manualReplyInput').value, '合成失败重试');
    sendResponse = () => ({status: 'sent'}); await sendManualReply(); hiddenComposer();
    assert.equal(postCalls().length, 2); assert.deepEqual(postCalls()[0].body, postCalls()[1].body);
    for (const edit of [false, true]) {
      reset({id: 'SIM:decision-guard'}); setDraft(draft(141)); syncLatestAiDraftToManualReply();
      if (edit) await handleAiReplyDecision('edit'); else await clickManual();
      await typeManual('合成决策回复');
      const waiting = deferred(); sendResponse = () => waiting.promise;
      const sending = sendManualReply(); assert.equal(replyDecisionBusy, true);
      await sendManualReply(); assert.equal(postCalls().length, 1, 'duplicate simulation decision');
      waiting.resolve({status: 'sent'}); await sending; hiddenComposer();
      assert.deepEqual(simulationDecisions, [edit ? 'edit' : 'rewrite']);
    }
  });
  await group('15 actual selection resets real/SIM bookmarks and late image reads cannot cross conversations', async () => {
    for (const sourceId of ['SYNTHETIC:source', 'SIM:source']) {
      for (const targetId of ['SYNTHETIC:target', 'SIM:target']) {
        reset({id: sourceId}); setDraft(draft(150)); syncLatestAiDraftToManualReply();
        await handleAiReplyDecision('edit'); await typeManual('合成不可跨会话草稿');
        await addManualReplyImageFiles([imageFile]); await clickAi();
        assert.equal(manualReplyDraft.recordId, '150');
        await selectConversation(targetId); hiddenComposer();
        assert.equal(manualReplyDraft, null); assert.equal(replyComposerViewExplicit, false);
        assert.equal(activeAiReply, null); assert.deepEqual(currentPendingRecords, []); assert.deepEqual(manualReplyImages, []);
        assert.equal($('manualReplyInput').value, ''); assert.equal($('manualReplyInput').dataset.aiDraftRecordId || '', '');
        await clickManual(); openComposer(); assert.equal($('manualReplyInput').value, '');
        await selectConversation(sourceId); hiddenComposer(); await clickManual(); openComposer();
        assert.equal(manualReplyDraft, null); assert.equal($('manualReplyInput').value, '');
      }
    }
    for (const id of ['SYNTHETIC:reading', 'SIM:reading']) {
      reset({id}); syncLatestAiDraftToManualReply(); await clickManual();
      const reading = deferred(); imageResponse = () => reading.promise;
      const adding = addManualReplyImageFiles([imageFile]);
      assert.equal(manualImageReadsInFlight, 1); assert.equal($('manualReplySend').disabled, true);
      await clickAi(); assert.equal(replyComposerView, 'manual', 'tab switched during an unfinished image read');
      await selectConversation('SYNTHETIC:image-target');
      reading.resolve({id: 'late-image', name: imageFile.name, content_type: imageFile.type, data_url: 'data:image/png;base64,bGF0ZQ=='});
      await adding; assert.equal(manualImageReadsInFlight, 0); assert.deepEqual(manualReplyImages, []);
      await clickManual(); openComposer(); assert.equal($('manualReplyInput').value, ''); assert.equal(manualReplyDraft, null);
    }
  });
  if (failures) process.exitCode = 1;
})().catch(error => { console.error(error.stack); process.exitCode = 1; });
"""


def verify_frontend(html, node_path, timeout):
    parser = DashboardNodes()
    parser.feed(html)
    names = (
        "saveManualReplyDraft", "setReplyComposerView", "toggleManualReply",
        "conversationIsHandoff", "updateReplyComposerVisibility",
        "syncLatestAiDraftToManualReply", "sendManualReply", "renderAiProgress",
        "updateManualReplySendState", "manualImagesReady", "renderManualReplyImages",
        "addManualReplyImageFiles", "handleAiReplyDecision", "loadAiProgress",
        "loadPendingReviews", "fetchPendingReviews", "renderPendingReviews",
        "simulationQuietDeadline", "simulationTurnBlocked", "simulationDecision",
        "submitSimulationDecision", "approveReview", "selectConversation", "setReplyDockMode",
    )
    functions = "\n".join(extract_function(html, name) for name in names)
    listener = re.search(
        r'(?m)^    \$\("manualReplyInput"\)\.addEventListener\("input", [\s\S]*?^    \}\);',
        html,
    )
    if not listener:
        raise AssertionError("actual manualReplyInput input listener not found")
    toggle_listener = re.search(
        r'(?m)^    \$\("manualReplyToggle"\)\.addEventListener\("click", toggleManualReply\);',
        html,
    )
    if not toggle_listener:
        raise AssertionError("actual manualReplyToggle click listener not found")
    ai_listener = re.search(
        r'(?m)^    \$\("manualReplyAiTab"\)\.addEventListener\("click", [^\n]+\);',
        html,
    )
    if not ai_listener:
        raise AssertionError("actual manualReplyAiTab click listener not found")
    for node_id, label in (("manualReplyAiTab", "AI 回复"), ("manualReplyToggle", "人工输入")):
        if not re.search(rf'<button\b[^>]*\bid="{node_id}"[^>]*>{label}</button>', html):
            raise AssertionError(f"reply composer tab label changed: {node_id}")
        attrs = parser.nodes[node_id]["attributes"]
        if attrs.get("role") != "tab" or "aria-selected" not in attrs or "aria-expanded" in attrs:
            raise AssertionError(f"invalid reply composer tab ARIA: {node_id}")
    code = "\n".join((
        "const fixture = " + json.dumps({"nodes": parser.nodes}) + ";",
        NODE_SETUP,
        extract_const(html, "isSimulationConversation"),
        extract_const(html, "setManualReplyCollapsed", multiline=True),
        functions,
        "function bindRealListeners() {\n" + listener.group() + "\n" + toggle_listener.group()
        + "\n" + ai_listener.group() + "\n}",
        NODE_CASES,
    ))
    result = subprocess.run(
        [str(node_path), "--input-type=commonjs", "-"], input=code,
        text=True, encoding="utf-8", capture_output=True, timeout=timeout,
    )
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    return result.returncode == 0


def verify_backend(tree, module_path):
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "conversation_ai_progress")
    extracted = ast.Module(body=[function], type_ignores=[])
    state = {"handoff_paused_until": {"synthetic-paused": 2000000000}}
    with TemporaryDirectory(prefix="verify-handoff-") as directory:
        database = Path(directory) / "synthetic.sqlite3"

        @contextmanager
        def db_connect():
            connection = sqlite3.connect(database)
            connection.row_factory = sqlite3.Row
            try:
                yield connection
            finally:
                connection.close()

        with db_connect() as connection:
            connection.executescript("""
                CREATE TABLE messages (id INTEGER PRIMARY KEY, conversation_id TEXT,
                    direction TEXT, sender_id TEXT, send_time REAL, received_at REAL, message_id TEXT);
                CREATE TABLE reply_records (id INTEGER PRIMARY KEY, conversation_id TEXT,
                    status TEXT, source_message_ids TEXT, ai_provider TEXT, rule TEXT,
                    error TEXT, created_at REAL, result TEXT, reply_content TEXT, trace_id TEXT);
            """)
        pending = {}
        namespace = {
            "STATE": state, "is_paused": lambda key: state["handoff_paused_until"].get(key, 0) > 1000,
            "PENDING": pending, "PENDING_CONDITION": threading.Condition(), "deepcopy": deepcopy,
            "now_ts": lambda: 1000, "db_connect": db_connect,
            "conversation_chain_ids_with_conn": lambda connection, key: [key],
            "configured_internal_sender_ids": set, "configured_self_user_ids": set,
            "json": json, "row_dict": dict,
            "parse_json_object": lambda value: value if isinstance(value, dict) else json.loads(value or "{}"),
        }
        exec(compile(extracted, str(module_path), "exec"), namespace)
        progress = namespace["conversation_ai_progress"]
        for key, stage, paused in (("synthetic-paused", "handoff", True), ("synthetic-normal", "idle", False)):
            result = progress(key)
            assert result["stage"] == stage, result
            assert result["paused"] is paused and result["active"] is False, result
            assert result["paused_until"] == (2000000000 if paused else None), result
        pending["synthetic-task"] = {"conversation_id": "synthetic-paused", "ready_at": 1010, "message_ids": ["synthetic-in"]}
        result = progress("synthetic-paused")
        assert result["stage"] == "waiting_quiet" and result["paused"] is True, result
        assert result["paused_until"] == 2000000000 and result["message_count"] == 1, result
        pending.clear()
        with db_connect() as connection:
            connection.execute("INSERT INTO reply_records (conversation_id,status,rule,created_at,result) VALUES (?,?,?,?,?)", ("synthetic-paused", "sent", "manual_reply", 1000, "{}"))
            connection.commit()
        result = progress("synthetic-paused")
        assert result["stage"] == "completed" and result["paused"] is True, result
        assert result["paused_until"] == 2000000000, result
        cases = [
            ("suggested-draft", "suggested", "ai_runtime", "合成建议答复", {}, "pending_review", True),
            ("suggested-empty", "suggested", "ai_runtime", "   ", {}, "no_reply", False),
            ("transfer-empty", "suggested", "ai_runtime", "", {"handoff_required": True}, "handoff", False),
            ("transfer-control", "suggested", "ai_runtime", "", {"ai_result": {"control_state": "human_operator_required"}}, "handoff", False),
            ("fallback-failed", "failed", "ai_runtime_unavailable", "", {}, "runtime_failed", False),
            ("fallback-suggested", "suggested", "ai_runtime_unavailable", "", {}, "runtime_failed", False),
            *[(f"control-{status}", status, "control_state_human_operator_required", "合成转人工确认语" if status != "skipped" else "", {}, "handoff", False)
              for status in ("sent", "simulated", "skipped")],
        ]
        for index, (key, status, rule, reply, payload, stage, active) in enumerate(cases, 200):
            conversation = f"synthetic-{key}"
            payload = {**payload, "processing_started_at": 990, "ai_result": {"trace_id": f"fallback-{index}", **payload.get("ai_result", {})}}
            with db_connect() as connection:
                connection.execute(
                    "INSERT INTO reply_records (id,conversation_id,status,source_message_ids,ai_provider,rule,created_at,result,reply_content,trace_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (index, conversation, status, "[]", "local_runtime", rule, 1000, json.dumps(payload), reply, f"synthetic-trace-{index}"),
                )
                connection.commit()
            result = progress(conversation)
            assert result["stage"] == stage and result["active"] is active, (key, result)
            assert result["record_id"] == index and result["record_status"] == status, (key, result)
            assert result["reply_preview"] == reply.strip() and result["trace_id"] == f"synthetic-trace-{index}", (key, result)
            assert result["processing_started_at"] == 990 and result["updated_at"] == 1000, (key, result)
            assert result["paused"] is False and result["paused_until"] is None, (key, result)
    print("PASS backend AST + temporary SQLite: pause/pending/completed, suggested draft/empty, handoff, runtime fallback and metadata")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module-path", default=USER_CONFIG["module_path"], type=Path)
    parser.add_argument("--node-path", default=USER_CONFIG["node_path"], type=Path)
    parser.add_argument("--timeout-seconds", default=USER_CONFIG["timeout_seconds"], type=float)
    args = parser.parse_args()
    source = args.module_path.read_text(encoding="utf-8-sig")
    tree = ast.parse(source, filename=str(args.module_path))
    frontend_ok = verify_frontend(extract_dashboard(tree), args.node_path, args.timeout_seconds)
    backend_ok = True
    try:
        verify_backend(tree, args.module_path)
    except Exception as error:
        backend_ok = False
        print(f"FAIL backend: {type(error).__name__}: {error}", file=sys.stderr)
    return 0 if frontend_ok and backend_ok else 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
