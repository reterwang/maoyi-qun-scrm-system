from datetime import date, datetime
from threading import Event
from zoneinfo import ZoneInfo

from app.config import Settings
from app.knowledge_broadcast_service import KnowledgeBroadcastService


def configured_settings(**overrides):
    return Settings(
        model_mock_mode=True,
        knowledge_broadcast_enabled=True,
        knowledge_broadcast_webhook="https://example.invalid/webhook",
        **overrides,
    )


def test_daily_message_summarizes_reviewer_actions():
    service = KnowledgeBroadcastService(configured_settings())
    message = service.build_text({
        "date": "2026-09-23",
        "total": 4,
        "new_total": 4,
        "history_total": 12,
        "accounts": {"张三": {"published": 2, "rejected": 1}, "李四": {"rolled_back": 1}},
    })

    assert message.startswith("📊 知识审核日报\n统计日期：2026-09-23")
    assert "今日共审核 4 条｜参与审核 2 人" in message
    assert "发布 2 条｜驳回 1 条｜回滚 1 条" in message
    assert "新增 4 条｜历史共审核 12 条" in message
    assert "🥇 张三：审核 3 条" in message
    assert "发布 2 条 · 驳回 1 条" in message
    assert "🥈 李四：审核 1 条" in message
    assert "数据口径：真实会话" in message
    assert "统计时区：Asia/Shanghai" in message
    assert "模拟测试数据不计入日报" in message


def test_daily_message_ranks_reviewers_by_total_descending():
    service = KnowledgeBroadcastService(configured_settings())
    message = service.build_text({
        "date": "2026-09-23",
        "total": 8,
        "new_total": 8,
        "history_total": 20,
        "accounts": {
            "zhangsan": {"published": 2},
            "lisi": {"published": 5},
            "wangwu": {"rejected": 1},
        },
    })

    assert message.index("🥇 lisi：审核 5 条") < message.index("🥈 zhangsan：审核 2 条")
    assert message.index("🥈 zhangsan：审核 2 条") < message.index("🥉 wangwu：审核 1 条")


def test_daily_message_empty_report_matches_detailed_format():
    service = KnowledgeBroadcastService(configured_settings())

    message = service.build_text({
        "date": "2026-09-28",
        "total": 0,
        "new_total": 0,
        "history_total": 0,
        "accounts": {},
    })

    assert message == (
        "📊 知识审核日报\n"
        "统计日期：2026-09-28\n\n"
        "今日共审核 0 条｜参与审核 0 人\n"
        "发布 0 条｜驳回 0 条｜回滚 0 条\n"
        "新增 0 条｜历史共审核 0 条\n\n"
        "━━━━━━━━━━━━━━\n"
        "🏆 审核排行榜\n"
        "━━━━━━━━━━━━━━\n"
        "暂无审核记录\n\n"
        "数据口径：真实会话\n"
        "统计时区：Asia/Shanghai\n"
        "模拟测试数据不计入日报"
    )


def test_daily_message_uses_configured_reviewer_name_and_keeps_total():
    service = KnowledgeBroadcastService(configured_settings(
        knowledge_broadcast_names_json='{"zhangsan":"张三"}'
    ))
    message = service.build_text({
        "date": "2026-09-23",
        "total": 2,
        "accounts": {"zhangsan": {"published": 2}},
    })

    assert "🥇 张三：审核 2 条" in message
    assert "<at" not in message


def test_simulation_conversation_is_classified_separately():
    from app.knowledge_gap_service import KnowledgeGapService

    assert KnowledgeGapService.conversation_type({"conversation_type": "simulation"}) == "simulation"
    assert KnowledgeGapService.conversation_type({"simulation_mode": True}) == "simulation"
    assert KnowledgeGapService.conversation_type({"conversation_id": "SIM:abc"}) == "simulation"
    assert KnowledgeGapService.conversation_type({"conversation_id": "console-abc"}) == "simulation"
    assert KnowledgeGapService.conversation_type({"conversation_type": "private"}) == "real"


def test_review_report_includes_daily_and_historical_real_counts(monkeypatch):
    queries = []

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return self.rows[0] if self.rows else None

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params=None):
            queries.append((sql, params))
            if "GROUP BY" in sql:
                return Result([
                    {"account_id": "zhangsan", "action": "published", "count": 2},
                    {"account_id": "zhangsan", "action": "rejected", "count": 1},
                ])
            return Result([{"count": 11}])

    monkeypatch.setattr(
        "app.knowledge_broadcast_service.psycopg.connect",
        lambda *_args, **_kwargs: Connection(),
    )

    report = KnowledgeBroadcastService(configured_settings()).review_report(date(2026, 9, 23))

    assert report == {
        "date": "2026-09-23",
        "accounts": {"zhangsan": {"published": 2, "rejected": 1}},
        "total": 3,
        "new_total": 3,
        "history_total": 11,
    }
    assert len(queries) == 2
    assert all("<> 'simulation'" in sql for sql, _params in queries)
    assert "e.occurred_at < %s" in queries[1][0]


def test_scheduler_matches_configured_shanghai_time():
    service = KnowledgeBroadcastService(configured_settings(knowledge_broadcast_time="18:00"))
    scheduled = datetime(2026, 9, 23, 18, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert service.should_run(scheduled)
    assert not service.should_run(scheduled.replace(minute=1))


def test_webhook_payload_and_once_per_day(monkeypatch):
    service = KnowledgeBroadcastService(configured_settings())
    service.review_report = lambda day: {"date": day.isoformat(), "accounts": {"张三": {"published": 1}}, "total": 1}
    claims = []

    def fake_post(url, *, json, timeout):
        assert url == "https://example.invalid/webhook"
        assert json["msg_type"] == "text"
        assert "张三：审核 1 条" in json["content"]["text"]
        return type("Response", (), {"raise_for_status": lambda self: None, "json": lambda self: {"code": 0}})()

    monkeypatch.setattr("app.knowledge_broadcast_service.httpx.post", fake_post)
    monkeypatch.setattr(
        service,
        "_send_once",
        lambda day, callback, *, force=False: claims.append((day, force)) or callback(),
    )
    sent = service.send(date(2026, 9, 23))
    assert sent["sent"] is True
    assert claims == [(date(2026, 9, 23), False)]


def test_force_send_is_forwarded_to_daily_claim(monkeypatch):
    service = KnowledgeBroadcastService(configured_settings())
    service.review_report = lambda day: {"date": day.isoformat(), "accounts": {}, "total": 0}
    claims = []
    monkeypatch.setattr(
        service,
        "_send_once",
        lambda day, callback, *, force=False: claims.append((day, force)) or callback(),
    )
    monkeypatch.setattr(
        "app.knowledge_broadcast_service.httpx.post",
        lambda *_args, **_kwargs: type(
            "Response", (), {"raise_for_status": lambda self: None, "json": lambda self: {"code": 0}}
        )(),
    )

    assert service.send(date(2026, 9, 23), force=True)["sent"] is True
    assert claims == [(date(2026, 9, 23), True)]


def test_duplicate_daily_send_skips_webhook(monkeypatch):
    service = KnowledgeBroadcastService(configured_settings())
    service.review_report = lambda day: {"date": day.isoformat(), "accounts": {}, "total": 0}
    monkeypatch.setattr(
        service,
        "_send_once",
        lambda day, callback, *, force=False: {"sent": False, "reason": "already_sent"},
    )
    monkeypatch.setattr("app.knowledge_broadcast_service.httpx.post", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("duplicate must not send")))
    assert service.send(date(2026, 9, 23))["reason"] == "already_sent"


def test_force_send_replaces_existing_daily_record(monkeypatch):
    statements = []

    class Result:
        def fetchone(self):
            return (1,)

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params=None):
            statements.append((sql, params))
            return Result()

        def commit(self):
            pass

    monkeypatch.setattr(
        "app.knowledge_broadcast_service.psycopg.connect",
        lambda *_args, **_kwargs: Connection(),
    )
    service = KnowledgeBroadcastService(configured_settings())
    report = {"date": "2026-09-23", "accounts": {}, "total": 0}

    result = service._send_once(
        date(2026, 9, 23),
        lambda: {"sent": True, "report": report},
        force=True,
    )

    assert result["sent"] is True
    insert_sql = next(sql for sql, _params in statements if "INSERT INTO knowledge_broadcast_runs" in sql)
    assert "ON CONFLICT (report_date) DO UPDATE" in insert_sql


def test_scheduler_loop_is_stoppable():
    service = KnowledgeBroadcastService(configured_settings())
    stop = Event()
    stop.set()
    service.run_loop(stop)
