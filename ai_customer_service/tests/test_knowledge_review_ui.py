"""Offline browser coverage for simulated publication and preserved review state."""

import json
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("status", "stage", "controls"),
    [
        ("pending_review", "review", [("模拟写入知识库", "模拟：写入成功")]),
        ("published", "processed", [("模拟回滚", "模拟：回滚成功")]),
        (
            "awaiting_verification",
            "processed",
            [("模拟回滚", "模拟：回滚成功"), ("模拟验证", "模拟：验证成功，未执行线上发布验证")],
        ),
    ],
)
def test_publication_controls_simulate_without_requests_or_state_changes(tmp_path, status, stage, controls):
    playwright = pytest.importorskip("playwright.sync_api")
    html = (Path(__file__).parents[1] / "app" / "knowledge_review.html").read_text(encoding="utf-8")
    candidate = {
        "candidate_id": "candidate-1",
        "gap_id": "gap-1",
        "knowledge_id": "knowledge-1",
        "revision": "revision-1",
        "title": "订单取消规则",
        "question": "这个订单怎么取消",
        "resolved_query": "抢单大厅订单怎么取消",
        "knowledge_question": "抢单大厅订单怎么取消？",
        "human_reply": "客服确认后，可在订单详情申请取消。",
        "standard_answer": "请在订单详情中申请取消。",
        "notes": "以页面状态为准",
        "risk_level": "low",
        "conversation_type": "real",
        "status": status,
    }
    original = dict(candidate)
    calls, dialogs, errors = [], [], []
    unexpected = []

    def respond(route):
        request = route.request
        path = request.url.split("?", 1)[0]
        calls.append((request.method, path))
        if path.endswith("/knowledge-review"):
            return route.fulfill(body=html, content_type="text/html")
        if path.endswith("/knowledge-gaps") and request.method == "GET":
            payload = {"items": []}
        elif path.endswith("/knowledge-candidates") and request.method == "GET":
            payload = {"items": [candidate]}
        else:
            unexpected.append((request.method, path))
            return route.fulfill(status=500, body='{"detail":"unexpected request"}', content_type="application/json")
        route.fulfill(body=json.dumps(payload, ensure_ascii=False), content_type="application/json")

    with playwright.sync_playwright() as manager:
        chrome = Path("C:/Program Files/Google/Chrome/Application/chrome.exe")
        executable = chrome if chrome.exists() else Path(manager.chromium.executable_path)
        if not executable.exists():
            pytest.skip("No installed Chromium browser for UI verification")
        browser = manager.chromium.launch(executable_path=str(executable), headless=True)
        try:
            page = browser.new_page(viewport={"width": 1100, "height": 900})
            page.on("pageerror", lambda error: errors.append(str(error)))

            def accept_dialog(dialog):
                dialogs.append((dialog.type, dialog.message))
                dialog.accept()

            page.on("dialog", accept_dialog)
            page.route("**/*", respond)
            page.goto(f"http://127.0.0.1:19098/knowledge-review?scope_token=offline-scope#stage={stage}")
            playwright.expect(page.locator("#queueSummary")).to_contain_text("已加载 1 条")
            page.get_by_role("button", name="抢单大厅订单怎么取消？", exact=False).click()
            question = page.get_by_label("知识问题 Q（改写后）", exact=True)
            answer = page.get_by_label("标准答案 A", exact=True)
            notes = page.get_by_label("说明（选填）", exact=True)
            playwright.expect(question).to_have_value(candidate["knowledge_question"])
            playwright.expect(answer).to_have_value(candidate["standard_answer"])
            playwright.expect(notes).to_have_value(candidate["notes"])
            assert question.evaluate("element => element.readOnly") is (status != "pending_review")

            page.get_by_role("tab", name="来源 / 上下文", exact=True).click()
            playwright.expect(page.get_by_text(candidate["human_reply"], exact=True)).to_be_visible()
            page.get_by_role("tab", name="知识内容", exact=True).click()
            original_url = page.url
            original_meta = page.locator("#detailMeta").inner_text()
            original_counts = [page.locator(f"#{name}Count").inner_text() for name in ("needs", "review", "processed")]
            before_calls = list(calls)
            for label, message in controls:
                page.get_by_role("button", name=label, exact=True).click()
                assert dialogs[-1] == ("alert", message)
                assert calls == before_calls
                assert page.url == original_url
                assert page.locator("#detailMeta").inner_text() == original_meta
                assert [page.locator(f"#{name}Count").inner_text() for name in ("needs", "review", "processed")] == original_counts
                playwright.expect(question).to_have_value(candidate["knowledge_question"])
                playwright.expect(answer).to_have_value(candidate["standard_answer"])
                playwright.expect(notes).to_have_value(candidate["notes"])
            assert len(dialogs) == len(controls)

            page.get_by_role("button", name="刷新", exact=True).click()
            playwright.expect(page.get_by_role("button", name="刷新", exact=True)).to_be_enabled()
            assert page.locator("#detailMeta").inner_text() == original_meta
            assert page.url == original_url
            assert candidate == original
            assert not any(method != "GET" for method, _ in calls)
            assert not unexpected
            assert not errors
            page.screenshot(path=str(tmp_path / f"knowledge-{status}-simulated.png"), full_page=True)
        finally:
            browser.close()
