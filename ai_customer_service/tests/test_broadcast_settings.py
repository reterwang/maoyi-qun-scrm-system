"""Offline coverage for shared broadcast settings and application-bot delivery."""

import json
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.knowledge_broadcast_config import KnowledgeBroadcastConfig
from app.knowledge_broadcast_feishu import BroadcastFeishuClient, BroadcastFeishuError
from app.knowledge_broadcast_service import KnowledgeBroadcastService

HTTPX_CLIENT = httpx.Client


def settings(**values):
    return Settings(_env_file=None, **values)


def values(**overrides):
    return {"enabled": True, "delivery_mode": "group", "chat_id": "oc_sample",
            "time": "11:30", "timezone": "Asia/Shanghai", "send_empty": False, **overrides}


@pytest.mark.parametrize("change", [
    {"time": "24:00"}, {"time": "9:00"}, {"timezone": "../bad"},
    {"delivery_mode": "user"}, {"chat_id": "oc_bad/path"}, {"chat_id": ""},
    {"enabled": "false"}, {"send_empty": 1},
])
def test_invalid_settings_cannot_be_saved(change):
    with pytest.raises(ValueError):
        KnowledgeBroadcastConfig.normalize(values(**change))


def test_disabled_broadcast_can_have_no_target():
    assert KnowledgeBroadcastConfig.normalize(values(enabled=False, chat_id=""))["enabled"] is False


def test_shared_config_persists_audited_values_without_credentials(monkeypatch):
    state = {}

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, sql, params=None):
            if sql.lstrip().startswith("INSERT"):
                state["config"], state["actor"] = params[0].obj, params[1:]
            return SimpleNamespace(fetchone=lambda: {"config": state["config"]} if state else None)

        def commit(self):
            pass

    monkeypatch.setattr("app.knowledge_broadcast_config.psycopg.connect", lambda *a, **kw: Connection())
    configured = settings(knowledge_broadcast_app_id="app", knowledge_broadcast_app_secret="private-fixture-value")
    first, second = KnowledgeBroadcastConfig(configured), KnowledgeBroadcastConfig(configured)
    assert first.snapshot()["delivery_mode"] == "webhook"
    first.update(values(), "manager", "binding")
    assert second.snapshot()["chat_id"] == "oc_sample"
    assert state["actor"] == ("manager", "binding")
    assert "private-fixture-value" not in json.dumps(first.snapshot())
    second.update(values(enabled=False), "manager", "binding")
    assert first.snapshot()["enabled"] is False


def fake_feishu(monkeypatch, handler):
    original = HTTPX_CLIENT
    requests = []

    def dispatch(request):
        requests.append(request)
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "test-value"})
        assert request.headers["Authorization"] == "Bearer test-value"
        return handler(request)

    monkeypatch.setattr("app.knowledge_broadcast_feishu.httpx.Client", lambda **kw: original(
        **kw, transport=httpx.MockTransport(dispatch)
    ))
    configured = settings(knowledge_broadcast_app_id="app", knowledge_broadcast_app_secret="offline-secret-value")
    return BroadcastFeishuClient(configured), requests


def test_group_directory_paginates_and_send_uses_selected_group(monkeypatch):
    def handler(request):
        if request.url.path.endswith("/chats"):
            token = request.url.params.get("page_token")
            return httpx.Response(200, json={"code": 0, "data": {
                "items": [{"chat_id": "oc_second" if token else "oc_first", "name": "B" if token else "A"}],
                "has_more": not bool(token), "page_token": "next" if not token else "",
            }})
        if request.url.path.endswith("/members/is_in_chat"):
            return httpx.Response(200, json={"code": 0, "data": {"is_in_chat": True}})
        if request.method == "GET":
            return httpx.Response(200, json={"code": 0, "data": {"name": "B"}})
        assert request.url.params["receive_id_type"] == "chat_id"
        body = json.loads(request.content)
        assert body["receive_id"] == "oc_second"
        assert json.loads(body["content"]) == {"text": "审核日报"}
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "m1"}})

    client, calls = fake_feishu(monkeypatch, handler)
    assert [g["chat_id"] for g in client.groups()] == ["oc_first", "oc_second"]
    assert client.check("oc_second")["in_chat"]
    assert client.send("oc_second", "审核日报", {"date": "2026-10-20"})["sent"]
    assert len([r for r in calls if r.url.path.endswith("/messages")]) == 1


def test_directory_rejects_repeating_pagination(monkeypatch):
    client, calls = fake_feishu(monkeypatch, lambda r: httpx.Response(200, json={
        "code": 0, "data": {"has_more": True, "page_token": "same", "items": []},
    }))
    with pytest.raises(BroadcastFeishuError, match="未完整读取"):
        client.groups()
    assert len(calls) == 3


def test_nonmember_and_api_failure_do_not_leak_payloads(monkeypatch):
    client, _ = fake_feishu(monkeypatch, lambda r: httpx.Response(200, json={
        "code": 0, "data": {"is_in_chat": False},
    }))
    with pytest.raises(BroadcastFeishuError, match="不在该群"):
        client.check("oc_sample")
    client, _ = fake_feishu(monkeypatch, lambda r: httpx.Response(403, text="private-fixture-value"))
    with pytest.raises(BroadcastFeishuError) as error:
        client.groups()
    assert "private-fixture-value" not in str(error.value)


def test_runtime_config_changes_delivery_without_restart_and_never_sends_both(monkeypatch):
    configured = settings(knowledge_broadcast_webhook="https://example.invalid/webhook")
    current = values(send_empty=True)
    config = SimpleNamespace(snapshot=lambda: current.copy())
    report = lambda day: {"date": day.isoformat(), "total": 1, "accounts": {}}
    service = KnowledgeBroadcastService(configured, report, config=config)
    calls = []
    monkeypatch.setattr(KnowledgeBroadcastService, "_send_once", lambda self, day, callback, **kw: callback())
    monkeypatch.setattr(BroadcastFeishuClient, "send", lambda self, chat, text, report: calls.append(chat) or {"sent": True})
    monkeypatch.setattr(KnowledgeBroadcastService, "_post", staticmethod(lambda *args: calls.append("webhook") or {"sent": True}))
    assert service.send(date(2026, 10, 20))["sent"]
    current["chat_id"] = "oc_changed"
    service.send(date(2026, 10, 20))
    current["delivery_mode"] = "webhook"
    service.send(date(2026, 10, 20))
    current["enabled"] = False
    assert service.send()["reason"] == "disabled"
    assert calls == ["oc_sample", "oc_changed", "webhook"]
    assert configured.knowledge_broadcast_enabled is False


def test_empty_report_option_skips_before_send(monkeypatch):
    service = KnowledgeBroadcastService(settings(knowledge_broadcast_enabled=True), lambda day: {
        "date": day.isoformat(), "total": 0, "accounts": {},
    })
    monkeypatch.setattr(service, "_send_once", lambda *a, **kw: pytest.fail("must not send"))
    assert service._send_configured(date(2026, 10, 20), values=values())["reason"] == "empty_report"


def test_scheduler_starts_even_when_disabled_to_allow_enabling_in_page(monkeypatch):
    initialized, started = [], []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, *args):
            pass

        def commit(self):
            pass

    monkeypatch.setattr("app.knowledge_broadcast_service.psycopg.connect", lambda *a, **kw: Connection())
    service = KnowledgeBroadcastService(settings(), config=SimpleNamespace(initialize=lambda: initialized.append(True)))
    monkeypatch.setattr(service, "_start_scheduler", lambda: started.append(True))
    service.initialize()
    assert initialized == started == [True]


def test_scheduler_observes_new_saved_time_and_target_next_tick(monkeypatch):
    current = values(enabled=False)
    service = KnowledgeBroadcastService(settings(), config=SimpleNamespace(snapshot=lambda: current.copy()))
    checked, sent = [], []
    monkeypatch.setattr(KnowledgeBroadcastService, "should_run", lambda self: checked.append(self.settings.knowledge_broadcast_time) or True)
    monkeypatch.setattr(KnowledgeBroadcastService, "_send_configured", lambda self, **kw: sent.append(kw["values"]["chat_id"]))

    class Ticks:
        count = 0

        def wait(self, seconds):
            self.count += 1
            if self.count == 2:
                current.update(enabled=True, time="23:45", chat_id="oc_new")
            return self.count > 2

    service.run_loop(Ticks())
    assert checked == ["23:45"]
    assert sent == ["oc_new"]


def test_changing_target_preserves_existing_daily_send_guard(monkeypatch):
    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, *args):
            return SimpleNamespace(fetchone=lambda: (1,))

        def commit(self):
            pass

    monkeypatch.setattr("app.knowledge_broadcast_service.psycopg.connect", lambda *a, **kw: Connection())
    monkeypatch.setattr(BroadcastFeishuClient, "send", lambda *a: pytest.fail("already sent date cannot resend to new group"))
    service = KnowledgeBroadcastService(settings(), lambda day: {"date": day.isoformat(), "total": 1, "accounts": {}},
                                        config=SimpleNamespace(snapshot=lambda: values(chat_id="oc_new")))
    assert service.send(date(2026, 10, 20))["reason"] == "already_sent"


@pytest.fixture
def api(monkeypatch):
    import app.main as main
    from app.auth import generation_context
    monkeypatch.setattr(main.app.state, "settings", settings(), raising=False)
    original_overrides = main.app.dependency_overrides.copy()
    main.app.dependency_overrides[generation_context] = lambda: {"account_id": "reviewer", "binding_id": "binding"}
    # No lifespan: database and all network operations are explicitly faked.
    client = TestClient(main.app)
    yield main, client
    client.close()
    main.app.dependency_overrides.clear()
    main.app.dependency_overrides.update(original_overrides)


def test_all_authenticated_reviewers_can_manage_global_broadcast(api, monkeypatch):
    main, client = api
    monkeypatch.setattr(main.broadcast_config, "snapshot", lambda: {
        **values(enabled=False), "chat_name": "", "scope": "runtime_global",
        "app_configured": False, "webhook_configured": False,
    })
    monkeypatch.setattr(BroadcastFeishuClient, "groups", lambda self: [])
    monkeypatch.setattr(BroadcastFeishuClient, "check", lambda self, chat: {
        "chat_id": chat, "name": "审核群", "in_chat": True,
    })
    monkeypatch.setattr(main.broadcast_config, "update", lambda values, *actor: values)
    monkeypatch.setattr(main.broadcast_service, "send", lambda *args, **kwargs: {"sent": True})
    requests = [
        client.get("/api/knowledge-broadcast/settings"),
        client.get("/api/knowledge-broadcast/groups"),
        client.get("/api/knowledge-broadcast/check?chat_id=oc_sample"),
        client.put("/api/knowledge-broadcast/settings", json={
            "confirm": "UPDATE_BROADCAST_SETTINGS", **values(enabled=False, chat_id=""),
        }),
        client.post("/api/knowledge-broadcast"),
    ]
    assert [response.status_code for response in requests] == [200] * len(requests)


def test_open_access_ignores_missing_or_invalid_credentials(api, monkeypatch):
    main, client = api
    main.app.dependency_overrides.clear()
    monkeypatch.setattr(main.broadcast_config, "snapshot", lambda: {})
    assert client.get("/api/knowledge-broadcast/settings").status_code == 200
    assert client.get("/api/knowledge-broadcast/settings?review_token=invalid.expired").status_code == 200


def test_disable_succeeds_when_feishu_unavailable_and_never_sends(api, monkeypatch):
    main, client = api
    saved = []
    monkeypatch.setattr(BroadcastFeishuClient, "check", lambda *a: pytest.fail("disable cannot depend on Feishu"))
    monkeypatch.setattr(BroadcastFeishuClient, "send", lambda *a: pytest.fail("settings cannot send"))
    monkeypatch.setattr(main.broadcast_config, "update", lambda v, a, b: saved.append((v, a, b)) or v)
    result = client.put("/api/knowledge-broadcast/settings", json={"confirm": "UPDATE_BROADCAST_SETTINGS", **values(enabled=False)})
    assert result.status_code == 200
    assert saved[0][1:] == ("reviewer", "binding")


def test_enable_validates_group_and_uses_server_name(api, monkeypatch):
    main, client = api
    monkeypatch.setattr(BroadcastFeishuClient, "check", lambda self, chat: {"name": "服务端群名", "in_chat": True})
    monkeypatch.setattr(main.broadcast_config, "update", lambda v, *a: v)
    result = client.put("/api/knowledge-broadcast/settings", json={"confirm": "UPDATE_BROADCAST_SETTINGS", **values()})
    assert result.status_code == 200
    assert result.json()["chat_name"] == "服务端群名"


def test_unavailable_group_cannot_enable_or_save(api, monkeypatch):
    main, client = api

    def fail(*args):
        raise BroadcastFeishuError("机器人不在该群")

    monkeypatch.setattr(BroadcastFeishuClient, "check", fail)
    monkeypatch.setattr(main.broadcast_config, "update", lambda *a: pytest.fail("invalid target cannot persist"))
    assert client.put("/api/knowledge-broadcast/settings", json={"confirm": "UPDATE_BROADCAST_SETTINGS", **values()}).status_code == 502
