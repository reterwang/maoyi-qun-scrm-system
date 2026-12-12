"""Exercise the populated settings form with every HTTP request intercepted."""

import json
from pathlib import Path

import pytest


def test_broadcast_form_filters_checks_and_saves_without_sending(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    html = (Path(__file__).parents[1] / "app" / "knowledge_review.html").read_text(encoding="utf-8")
    current = {
        "enabled": True, "delivery_mode": "group", "chat_id": "oc_alpha", "chat_name": "运营日报群",
        "time": "11:00", "timezone": "Asia/Shanghai", "send_empty": True,
        "app_configured": True, "webhook_configured": True,
    }
    calls, saved, errors, unexpected = [], [], [], []

    def respond(route):
        request = route.request
        path = request.url.split("?")[0]
        calls.append((request.method, path))
        if path.endswith("/knowledge-review"):
            return route.fulfill(body=html, content_type="text/html")
        if path.endswith("/knowledge-broadcast/settings"):
            if request.method == "PUT":
                saved.append(request.post_data_json)
                current.update(saved[-1])
            payload = current
        elif path.endswith("/knowledge-broadcast/groups"):
            payload = {"items": [{"chat_id": "oc_alpha", "name": "运营日报群"}, {"chat_id": "oc_beta", "name": "知识审核群"}]}
        elif path.endswith("/knowledge-broadcast/check"):
            payload = {"chat_id": "oc_beta", "name": "知识审核群", "in_chat": True}
        elif path.endswith("/knowledge-gaps") or path.endswith("/knowledge-candidates"):
            payload = {"items": []}
        elif path.endswith("/knowledge-review/settings"):
            payload = {"credentials": {}}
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
            page = browser.new_page(viewport={"width": 1100, "height": 950})
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", respond)
            page.goto("http://127.0.0.1:19099/knowledge-review?scope_token=offline-scope")
            page.get_by_role("button", name="设置", exact=True).click()
            page.get_by_role("button", name="播报设置", exact=True).click()
            playwright.expect(page.locator("#settingsStatus")).to_contain_text("已加载 2 个群聊")
            page.get_by_label("筛选群聊", exact=True).fill("知识")
            page.get_by_label("播报群聊", exact=True).select_option("oc_beta")
            page.get_by_role("button", name="检查配置", exact=True).click()
            playwright.expect(page.locator("#settingsStatus")).to_contain_text("检查通过")
            page.locator("#broadcastTime").fill("18:35")
            page.locator("#broadcastSendEmpty").uncheck()
            page.locator("#saveBroadcastSettings").click()
            playwright.expect(page.locator("#settingsStatus")).to_contain_text("已保存")
            assert saved[-1]["chat_id"] == "oc_beta"
            assert saved[-1]["time"] == "18:35"
            assert saved[-1]["send_empty"] is False
            assert any(path.endswith("/knowledge-broadcast/groups") for _, path in calls)
            assert any(path.endswith("/knowledge-broadcast/check") for _, path in calls)
            assert not any(method == "POST" for method, _ in calls)
            assert not unexpected
            assert not errors
            page.screenshot(path=str(tmp_path / "broadcast-settings.png"), full_page=True)
            page.get_by_role("dialog", name="审核设置", exact=True).get_by_role("button", name="关闭", exact=True).click()
            page.get_by_role("button", name="设置", exact=True).click()
            page.get_by_role("button", name="播报设置", exact=True).click()
            playwright.expect(page.locator("#broadcastTime")).to_have_value("18:35")
            playwright.expect(page.locator("#broadcastGroup")).to_have_value("oc_beta")
        finally:
            browser.close()
