"""Read-only summaries of the current instance's durable operation journals."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta
from typing import Callable

from scrm_operations import CHINA_TZ


def _request_customers(conn, current: float) -> tuple[dict, dict]:
    """Reconstruct first accepted requests using explicit, instance-local links.

    Historical action timestamps are evidence of submission; only a binding
    event (or a saved confirmation) proves connection. Never infer either from
    customer refresh timestamps. This is a read-only view, not a data migration.
    """
    bindings = {str(row[0]): float(row[1]) for row in conn.execute(
        "SELECT c.uid_hash, MIN(e.created_at) FROM proactive_lifecycle_events e "
        "JOIN proactive_customers c ON c.uid=e.uid "
        "WHERE e.reason='conversation_bound' AND e.created_at<=? GROUP BY c.uid_hash",
        (current,),
    )}
    candidates = {int(row['id']): dict(row) for row in conn.execute(
        "SELECT id,uid_hash,proactive_action_id,request_submitted_at,confirmed_at,"
        "verify_template_id,verify_template_version FROM proactive_batch_candidates"
    )}
    by_action = {}
    for candidate in candidates.values():
        if candidate['proactive_action_id'] is not None:
            by_action.setdefault(int(candidate['proactive_action_id']), []).append(candidate)
    requests = []
    linked_candidates = set()
    unmapped = 0
    historical = 0
    for action in conn.execute(
        "SELECT id,proactive_candidate_id,status,created_at,dry_run FROM proactive_actions "
        "WHERE action_type='contact_request'",
    ):
        matches = {c['id']: c for c in by_action.get(int(action['id']), [])}
        candidate = candidates.get(action['proactive_candidate_id'])
        if candidate:
            matches[candidate['id']] = candidate
        linked_candidates.update(matches)
        if (action['dry_run'] or action['created_at'] > current
                or action['status'] not in {'success', 'pending_confirmation'}):
            continue
        if len(matches) != 1:
            unmapped += 1
            continue
        candidate = next(iter(matches.values()))
        requested = candidate['request_submitted_at'] or action['created_at']
        historical += int(candidate['request_submitted_at'] is None)
        requests.append((candidate, float(requested)))
    for candidate in candidates.values():
        if candidate['id'] not in linked_candidates and candidate['request_submitted_at']:
            requests.append((candidate, float(candidate['request_submitted_at'])))
    # First accepted request per UID fixes the cohort and template attribution.
    customers = {}
    for candidate, requested in sorted(requests, key=lambda item: (item[1], item[0]['id'])):
        uid = str(candidate['uid_hash'] or '')
        if not uid or requested > current or requested <= 0:
            continue
        bound = bindings.get(uid)
        if bound is not None and bound < requested:
            continue  # An existing contact is not a new successful acquisition.
        saved = candidate['confirmed_at']
        confirmed = min((float(value) for value in (bound, saved)
                         if value is not None and requested <= float(value) <= current), default=None)
        if uid not in customers:
            customers[uid] = dict(requested=requested, confirmed=confirmed,
                                 template_id=candidate['verify_template_id'] or 'legacy',
                                 template_version=candidate['verify_template_version'] or 0)
        elif confirmed is not None:
            prior = customers[uid]['confirmed']
            customers[uid]['confirmed'] = min(prior, confirmed) if prior is not None else confirmed
    history = dict(reconstructed_requests=historical, unmapped_requests=unmapped,
                   attributed_customers=len(customers),
                   unattributed_connections=sum(uid not in customers for uid in bindings))
    return customers, history


def _customer_engagement(conn, customers: dict, first_ids: tuple, current: float) -> None:
    """Annotate confirmed applicants from successful SOP sends and durable replies."""
    marks = ','.join('?' for _ in first_ids) or 'NULL'
    for row in conn.execute(
        "SELECT c.uid_hash,c.conversation_id,"
        f"MIN(CASE WHEN m.rule_id IN ({marks}) THEN m.sent_at END) AS greeting,"
        f"MAX(CASE WHEN m.rule_id NOT IN ({marks}) THEN m.sent_at END) AS followup "
        "FROM proactive_customers c JOIN proactive_lifecycle_messages m ON m.uid=c.uid "
        "WHERE m.status='sent' AND m.sent_at<=? GROUP BY c.uid_hash,c.conversation_id",
        (*first_ids, *first_ids, current),
    ):
        customer = customers.get(row['uid_hash'])
        if not customer or customer['confirmed'] is None:
            continue
        confirmed = customer['confirmed']
        customer['followed_up'] = row['followup'] is not None and row['followup'] >= confirmed
        greeting = row['greeting']
        if greeting is None or greeting < confirmed or not row['conversation_id']:
            continue
        # Verification notices are inbound too; they must never count as replies.
        customer['replied'] = conn.execute(
            "SELECT 1 FROM messages WHERE conversation_id=? AND conversation_type='private' "
            "AND direction='in' AND COALESCE(account_id,'') NOT LIKE 'simulation%' "
            "AND COALESCE(sender_id,'')<>'' AND sender_id<>COALESCE(account_id,'') "
            "AND message_type IN ('text','image','voice','video','file','link','location') "
            "AND COALESCE(content_type,0)<>1011 "
            "AND (event_type IS NULL OR event_type IN (11041,11042,11043)) "
            "AND received_at>=? AND received_at<=? "
            "AND COALESCE(NULLIF(send_time,0),received_at)>=? "
            "AND COALESCE(NULLIF(send_time,0),received_at)<=? "
            "AND rtrim(trim(COALESCE(content,'')),'。.!！') NOT IN "
            "('我通过了你的联系人验证请求，现在我们可以开始聊天了',"
            "'我通过了你的朋友验证请求，现在我们可以开始聊天了') "
            "AND CASE WHEN json_valid(raw_json) THEN "
            "COALESCE(json_extract(raw_json,'$.data.appinfo'),'') NOT LIKE "
            "'add_openim_contact_delaywork_cmd5_verify_hello_%' "
            "AND NOT COALESCE(json_extract(raw_json,'$.simulation_mode'),0) "
            "AND NOT COALESCE(json_extract(raw_json,'$.data.simulation_mode'),0) ELSE 1 END "
            "LIMIT 1",
            (row['conversation_id'], greeting, current, greeting, current),
        ).fetchone() is not None


def _funnel_rates(customers: dict, lower: float, upper: float) -> dict:
    """Keep all numerators within the same first-request customer cohort."""
    cohort = [c for c in customers.values() if lower <= c['requested'] < upper]
    connected = [c for c in cohort if c['confirmed'] is not None]
    def ratio(numerator, denominator):
        return dict(numerator=numerator, denominator=denominator,
                    rate=round(numerator / denominator, 4) if denominator else None)
    return dict(
        acceptance=ratio(len(connected), len(cohort)),
        first_reply=ratio(sum(bool(c.get('replied')) for c in connected), len(connected)),
        followup=ratio(sum(bool(c.get('followed_up')) for c in connected), len(connected)),
    )


def monitor_metrics(connect: Callable, *, first_greeting_rule_ids, current: float) -> dict:
    """Count all persisted rows, independent of dashboard list pagination.

    Intake means newly admitted UIDs, not profile refreshes or raw Doris hits.
    Request success means API acceptance; only conversation binding is connection.
    Message sends are counted from delivery checkpoints, never Base writebacks.
    """
    now = datetime.fromtimestamp(current, CHINA_TZ)
    start = datetime.combine(now.date(), datetime.min.time(), CHINA_TZ)
    end = start + timedelta(days=1)
    result = {
        "date": now.date().isoformat(), "timezone": "Asia/Shanghai",
        "scope": "current_instance", "updated_at": current,
    }
    first_ids = tuple(first_greeting_rule_ids)
    with closing(connect()) as conn:
        # One SQLite snapshot keeps related totals consistent while workers write.
        conn.execute("BEGIN")
        customers, history = _request_customers(conn, current)
        _customer_engagement(conn, customers, first_ids, current)
        for period, lower, upper in (("today", start.timestamp(), end.timestamp()),
                                     ("total", 0, end.timestamp())):
            values = {}
            def count(sql, parameters=()):
                return int(conn.execute(sql, parameters).fetchone()[0] or 0)

            values["collected_customers"] = count(
                "SELECT COUNT(*) FROM proactive_customers "
                "WHERE dimension_collected_at>=? AND dimension_collected_at<?", (lower, upper))
            rows = conn.execute(
                "SELECT status, COUNT(*) "
                "FROM proactive_actions WHERE action_type='contact_request' AND dry_run=0 "
                "AND status IN ('success','pending_confirmation','failed','executing') "
                "AND created_at>=? AND created_at<? GROUP BY status", (lower, upper)).fetchall()
            states = {row[0]: int(row[1]) for row in rows}
            values.update(
                contact_requests=sum(states.values()),
                contact_requests_accepted=states.get("success", 0) + states.get("pending_confirmation", 0),
                contact_requests_failed=states.get("failed", 0),
                contact_requests_pending=states.get("executing", 0),
            )
            values["contact_customers"] = count(
                "SELECT COUNT(DISTINCT NULLIF(target_key,'')) FROM proactive_actions "
                "WHERE action_type='contact_request' AND dry_run=0 "
                "AND status IN ('success','pending_confirmation','failed','executing') "
                "AND created_at>=? AND created_at<?", (lower, upper))
            # The first binding event survives later lifecycle changes and retries.
            values["connected_customers"] = count(
                "SELECT COUNT(*) FROM (SELECT uid, MIN(created_at) AS bound_at "
                "FROM proactive_lifecycle_events WHERE reason='conversation_bound' "
                "GROUP BY uid) WHERE bound_at>=? AND bound_at<?", (lower, upper))
            marks = ",".join("?" for _ in first_ids) or "NULL"
            for key, operator in (("greeting_sent", "IN"), ("followup_sent", "NOT IN")):
                values[key] = count(
                    "SELECT COUNT(*) FROM proactive_lifecycle_messages "
                    "WHERE status='sent' AND sent_at>=? AND sent_at<? "
                    f"AND rule_id {operator} ({marks})", (lower, upper, *first_ids))
            values["pick_records_sent"] = count(
                "SELECT COUNT(*) FROM pick_record_dispatches "
                "WHERE status='sent' AND sent_at>=? AND sent_at<?", (lower, upper))
            result[period] = values
            values['rates'] = _funnel_rates(customers, lower, upper)
        result['rate_history'] = history
    return result
