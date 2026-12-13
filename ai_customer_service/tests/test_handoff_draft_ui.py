"""Offline Chromium coverage for standalone draft decisions and edit retention."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest


HTML = Path(__file__).parents[1] / "app" / "knowledge_review.html"


@pytest.fixture(scope="module")
def node_browser():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable for offline browser checks")
    env = os.environ.copy()
    bundled = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules"
    if bundled.is_dir():
        env["NODE_PATH"] = os.pathsep.join(filter(None, [str(bundled), env.get("NODE_PATH")]))
    check = subprocess.run(
        [node, "-e", "require.resolve('playwright')"],
        capture_output=True, text=True, env=env, timeout=15,
    )
    if check.returncode:
        pytest.skip("Playwright Node dependency is unavailable")
    return node, env


def test_handoff_draft_ui_security_and_accessibility_contract():
    html = HTML.read_text(encoding="utf-8")
    assert "只记录审核判断，不会发送给客户" in html
    assert "仅本次使用时不会形成共享知识" in html
    assert "引用只供审核，不代表答案已经验证正确" in html
    assert "模拟模型草稿仅供演示，不代表真实业务事实" in html
    start = html.index("function renderEditor(")
    end = html.index("function renderConflict(", start)
    assert "innerHTML" not in html[start:end]
    start = html.index("async function decide(")
    end = html.index("async function rejectCandidate(", start)
    decision = html[start:end]
    assert "/draft-decision" in decision
    assert "/publish" not in decision
    assert "sendMessage(" not in decision
    for field in ("revision", "facts_confirmed", "knowledge_question", "knowledge_answer", "knowledge_notes"):
        assert field in decision
    assert 'addAction("采纳为候选"' in html
    for label in ("知识问题 Q（改写后）", "标准答案 A", "说明（选填）"):
        assert f'field("{label}"' in html


@pytest.mark.parametrize("scenario", ["accept", "facts", "high_risk", "errors", "fallback"])
def test_handoff_draft_review_in_offline_browser(node_browser, scenario, tmp_path):
    node, env = node_browser
    result = subprocess.run(
        [node, "-e", BROWSER_CHECK, str(HTML), scenario, str(tmp_path / (scenario + ".png"))],
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=65,
    )
    if result.returncode == 77:
        pytest.skip("No installed Chromium browser for offline UI verification")
    assert result.returncode == 0, result.stdout + result.stderr


BROWSER_CHECK = r"""
const fs = require('fs');
const assert = require('assert/strict');
const {chromium} = require('playwright');
const {expect} = require('playwright/test');
const [htmlPath, scenario, screenshotPath] = process.argv.slice(1);
const html = fs.readFileSync(htmlPath, 'utf8');
const chrome = 'C:/Program Files/Google/Chrome/Application/chrome.exe';
const executablePath = fs.existsSync(chrome) ? chrome : chromium.executablePath();
if (!fs.existsSync(executablePath)) process.exit(77);
const gap = {
  gap_id:'gap-offline', question:'怎样查看演示权益？', reason:'knowledge_gap', status:'awaiting_human',
  conversation_type:'real', support_draft_status:'ready', support_draft_revision:'revision-1',
  support_draft_json:{
    reply_draft:'请打开演示权益页。', knowledge_question:'怎样查看演示权益？',
    knowledge_draft:{title:'查看演示权益', standard_answer:'在演示权益页查看。', notes:'以页面显示为准'},
    missing_facts:[], evidence:[{title:'人工构造资料 <script>invalid()</script>', document_id:'doc-offline', quote:'演示权益页可查看权益。'}],
    risk_level:'low', reusable:true, mock:false, prompt_version:'handoff-v1'
  }
};
if (scenario === 'facts') {gap.support_draft_status='needs_facts'; gap.support_draft_json.missing_facts=['待业务确认入口'];}
if (scenario === 'high_risk') {gap.support_draft_json.risk_level='high'; gap.support_draft_json.reusable=false;}
if (scenario === 'errors') gap.support_draft_status='failed';
if (scenario === 'fallback') gap.support_draft_status='generating';
const calls = [];
const errors = [];
const unexpected = [];
let candidates = [];
let retryFails = true;
let conflict = false;
(async () => {
  const browser = await chromium.launch({executablePath, headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1280,height:1000}});
    page.on('pageerror', error => errors.push(String(error)));
    page.on('dialog', dialog => dialog.accept());
    await page.route('**/*', async route => {
      const request = route.request();
      const url = new URL(request.url());
      const path = url.pathname;
      const method = request.method();
      calls.push({path, method, query:url.search, body:method==='POST' ? request.postDataJSON() : null});
      if (path === '/knowledge-review') return route.fulfill({body:html,contentType:'text/html'});
      let payload = {};
      let status = 200;
      if (path === '/api/knowledge-gaps' && method === 'GET') payload={items:[gap]};
      else if (path === '/api/knowledge-candidates' && method === 'GET') payload={items:candidates};
      else if (path.endsWith('/draft-retry') && method === 'POST') {
        if (retryFails) {status=503;payload={detail:'暂不可用'};}
        else {gap.support_draft_status='ready';gap.support_draft_revision='revision-2';payload={gap};}
      } else if (path.endsWith('/draft-decision') && method === 'POST') {
        if (conflict) {
          gap.support_draft_revision='revision-3';
          gap.support_draft_json.knowledge_draft.standard_answer='服务端新修订答案。';
          status=409;payload={detail:'stale revision'};
        } else {
          const decision=request.postDataJSON();
          gap.support_draft_status={accept:'accepted',case_only:'case_only',reject:'rejected'}[decision.decision];
          gap.support_draft_decision_json=decision;
          if (decision.decision==='accept') candidates=[{
            candidate_id:'candidate-offline',gap_id:gap.gap_id,revision:'candidate-revision-1',
            knowledge_question:decision.knowledge_question,question:gap.question,
            standard_answer:decision.knowledge_answer,notes:decision.knowledge_notes,
            human_reply:decision.reply,risk_level:'low',conversation_type:'real',status:'pending_review'
          }];
          payload={gap,candidate:candidates[0] || null};
        }
      } else if (path.endsWith('/human-reply') && method === 'POST') {
        const decision=request.postDataJSON();
        gap.support_draft_status=decision.used_extra_data ? 'case_only' : 'superseded';
        gap.status=decision.used_extra_data ? 'case_only' : 'candidate_ready';
        gap.human_reply=decision.reply;
        payload={gap};
      } else {unexpected.push({path,method});status=500;payload={detail:'unexpected request'};}
      return route.fulfill({status,body:JSON.stringify(payload),contentType:'application/json'});
    });
    const stage=['accept','high_risk'].includes(scenario) ? 'review' : 'needs';
    await page.goto('http://127.0.0.1:19100/knowledge-review?scope_token=offline-scope#stage='+stage);
    await expect(page.locator('#queueSummary')).toContainText('已加载 1 条');
    const detail=page.getByRole('region',{name:'所选知识详情',exact:true});
    const question=detail.getByLabel('知识问题 Q（改写后）',{exact:true});
    const answer=detail.getByLabel('标准答案 A',{exact:true});
    const notes=detail.getByLabel('说明（选填）',{exact:true});
    const confirmed=detail.getByRole('checkbox',{name:'已核实业务事实、适用范围和例外，可作为通用知识',exact:true});
    const accept=detail.getByRole('button',{name:'采纳为候选',exact:true});
    const refresh=page.getByRole('button',{name:'刷新',exact:true});
    const selectStage=async name => page.locator('#stages [data-stage="'+name+'"]').click();
    if (scenario === 'accept') {
      await expect(accept).toBeDisabled();
      await detail.getByRole('button',{name:'本次回复…',exact:true}).click();
      await page.getByLabel('本次建议回复',{exact:true}).fill('客服修订的演示回复。');
      await page.getByRole('button',{name:'完成',exact:true}).click();
      await question.fill('演示权益在哪里查看？');
      await answer.fill('经确认的通用演示规则。');
      await notes.fill('仅适用于演示权益。');
      await confirmed.check();
      await refresh.click();
      await expect(refresh).toBeEnabled();
      await expect(answer).toHaveValue('经确认的通用演示规则。');
      await selectStage('needs');
      await selectStage('review');
      await expect(question).toHaveValue('演示权益在哪里查看？');
      await expect(notes).toHaveValue('仅适用于演示权益。');
      await page.reload();
      await expect(page.locator('#queueSummary')).toContainText('已加载 1 条');
      await expect(answer).toHaveValue('经确认的通用演示规则。');
      await expect(confirmed).toBeChecked();
      await detail.getByRole('button',{name:'本次回复…',exact:true}).click();
      await expect(page.getByLabel('本次建议回复',{exact:true})).toHaveValue('客服修订的演示回复。');
      await page.getByRole('button',{name:'完成',exact:true}).click();
      await page.getByRole('tab',{name:'依据',exact:true}).click();
      await expect(detail.getByText('人工构造资料 <script>invalid()</script>',{exact:true})).toBeVisible();
      assert.equal(await detail.locator('script').count(),0);
      await page.getByRole('tab',{name:'知识内容',exact:true}).click();
      await accept.click();
      await expect(detail.getByRole('button',{name:'保存修改',exact:true})).toBeVisible();
      const decisions=calls.filter(call=>call.path.endsWith('/draft-decision'));
      assert.equal(decisions.length,1);
      assert.deepEqual(decisions[0].body,{
        decision:'accept',revision:'revision-1',knowledge_question:'演示权益在哪里查看？',
        knowledge_answer:'经确认的通用演示规则。',knowledge_notes:'仅适用于演示权益。',
        facts_confirmed:true,reason:'',reply:'客服修订的演示回复。'
      });
      assert(decisions[0].query.includes('account_id=1'));
      assert(!decisions[0].query.includes('review_token=') && !decisions[0].query.includes('scope_token='));
      assert.equal(calls.filter(call=>call.method==='POST').length,1);
      await expect(question).toHaveValue('演示权益在哪里查看？');
      await expect(notes).toHaveValue('仅适用于演示权益。');
      const before=calls.length;
      await detail.getByRole('button',{name:'模拟写入知识库',exact:true}).click();
      assert.equal(calls.length,before);
      assert.equal(candidates[0].status,'pending_review');
      await expect(page.locator('#detailMeta')).toContainText('候选待审核');
    } else if (scenario === 'facts') {
      await confirmed.check();
      await expect(accept).toBeDisabled();
      await expect(detail).toContainText('待核实：待业务确认入口');
      await answer.fill('人工确认入口为演示权益页。');
      await expect(accept).toBeEnabled();
      await accept.click();
      await expect(detail.getByRole('button',{name:'保存修改',exact:true})).toBeVisible();
      assert(calls.find(call=>call.path.endsWith('/draft-decision')).body.facts_confirmed);
      assert.equal(candidates[0].standard_answer,'人工确认入口为演示权益页。');
    } else if (scenario === 'high_risk') {
      await expect(accept).toBeVisible();
      await expect(accept).toBeDisabled();
      await expect(detail).toContainText('不能采纳为共享知识');
      await detail.getByRole('button',{name:'仅本次使用',exact:true}).click();
      await expect(page.locator('#detailMeta')).toContainText('仅本次使用');
      await expect(accept).toHaveCount(0);
      assert.equal(calls.find(call=>call.path.endsWith('/draft-decision')).body.decision,'case_only');
      assert.equal(calls.filter(call=>call.method==='POST').length,1);
      assert.deepEqual(candidates,[]);
    } else if (scenario === 'errors') {
      const retry=detail.getByRole('button',{name:'重试生成',exact:true});
      await retry.click();
      await expect(page.locator('#actionStatus')).toContainText('暂不可用');
      await expect(retry).toBeEnabled();
      retryFails=false;
      await retry.click();
      await expect(page.locator('#detailMeta')).toContainText('修订 revision-2');
      await selectStage('review');
      assert.deepEqual(calls.filter(call=>call.path.endsWith('/draft-retry')).map(call=>call.body),[{revision:'revision-1'},{revision:'revision-1'}]);
      conflict=true;
      await answer.fill('编辑仍保留');
      await confirmed.check();
      await accept.click();
      await expect(page.locator('#conflict')).toBeVisible();
      await expect(page.locator('#actionStatus')).toContainText('本地编辑仍保留');
      await expect(answer).toHaveValue('编辑仍保留');
      await expect(accept).toBeDisabled();
      assert.equal(calls.find(call=>call.path.endsWith('/draft-decision')).body.revision,'revision-2');
      await page.getByRole('button',{name:'对照最新内容',exact:true}).click();
      const compare=page.getByRole('dialog',{name:'对照当前服务端版本',exact:true});
      await expect(compare).toContainText('编辑仍保留');
      await expect(compare).toContainText('服务端新修订答案。');
      await compare.getByRole('button',{name:'关闭',exact:true}).click();
      await page.getByRole('button',{name:'保留编辑，合并到最新版本',exact:true}).click();
      await expect(page.locator('#conflict')).toBeHidden();
      await expect(answer).toHaveValue('编辑仍保留');
      await expect(confirmed).not.toBeChecked();
      await expect(accept).toBeDisabled();
      conflict=false;
      await detail.getByRole('button',{name:'不采纳',exact:true}).click();
      await expect(page.locator('#detailMeta')).toContainText('已拒绝');
      const last=calls.filter(call=>call.path.endsWith('/draft-decision')).at(-1).body;
      assert.equal(last.decision,'reject');
      assert.equal(last.revision,'revision-3');
      assert.equal(last.knowledge_answer,'编辑仍保留');
    } else if (scenario === 'fallback') {
      await detail.getByRole('button',{name:'人工实际回复…',exact:true}).click();
      const manual=page.getByRole('dialog',{name:'记录人工实际回复',exact:true});
      await manual.getByLabel('人工实际回复',{exact:true}).fill('人工已核实的个案回复。');
      await manual.getByLabel('使用了订单、账号或特殊权限数据，仅保留本次处理',{exact:true}).check();
      await manual.getByRole('button',{name:'取消',exact:true}).click();
      await refresh.click();
      await expect(refresh).toBeEnabled();
      await detail.getByRole('button',{name:'人工实际回复…',exact:true}).click();
      await expect(manual.getByLabel('人工实际回复',{exact:true})).toHaveValue('人工已核实的个案回复。');
      await expect(manual.getByLabel('使用了订单、账号或特殊权限数据，仅保留本次处理',{exact:true})).toBeChecked();
      await manual.getByRole('button',{name:'生成候选',exact:true}).click();
      await expect(manual).not.toBeVisible();
      await expect(page.locator('#detailMeta')).toContainText('仅本次使用');
      assert.deepEqual(calls.find(call=>call.path.endsWith('/human-reply')).body,{reply:'人工已核实的个案回复。',used_extra_data:true,source_note:''});
      assert.deepEqual(candidates,[]);
    }
    assert.equal(calls.filter(call=>/\/(publish|rollback|verify)$/.test(call.path)).length,0);
    assert.equal(calls.filter(call=>call.path==='/api/chat' || call.path==='/api/handoff-events' || call.path.startsWith('/api/quality') || call.path==='/api/knowledge-review/source').length,0);
    assert.deepEqual(unexpected,[]);
    assert.deepEqual(errors,[]);
    await page.screenshot({path:screenshotPath,fullPage:true});
    console.log('passed: '+scenario);
  } finally {await browser.close();}
})().catch(error=>{console.error(error.stack || error);process.exitCode=1;});
"""
