"""Run RentFlow business decisions through MailPilot's durable mail queue."""

import json
import secrets
from datetime import datetime, timedelta, timezone

from .db import begin_write, get_db
from .external_mail import enqueue_thread_reply
from .knowledge import UNREGISTERED_SENDER, has_registered_email
from .rentflow_agent.finance import activate_payment, deliver_one as deliver_finance_notification
from .rentflow_agent.service import opening_message, run_turn


def configured(app):
    return bool(app.config["LLM_API_KEY"])


def get_case(db, case_id):
    return db.execute(
        """SELECT c.id,c.property_id,c.account_id,c.recipient,c.subject,c.state,
                  c.first_job_id,c.last_job_id,c.last_inbound_id,c.attempts,c.last_result,
                  c.error_message,c.updated_at,j.status AS mail_status,
                  CASE WHEN f.status='sent' THEN f.outbound_id ELSE '' END AS thread_key
           FROM rentflow_cases c LEFT JOIN mail_jobs j ON j.id=c.last_job_id
           LEFT JOIN mail_jobs f ON f.id=c.first_job_id WHERE c.id=?""", (case_id,),
    ).fetchone()


def _utc(seconds=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")


def _claim(db):
    begin_write(db)
    row = db.execute(
        """SELECT c.*, m.id AS inbound_id, f.outbound_id AS thread_key
           FROM rentflow_cases c
           LEFT JOIN mail_jobs f ON f.id=c.first_job_id
           LEFT JOIN mail_jobs j ON j.id=c.last_job_id
           LEFT JOIN auto_reply_threads t ON t.account_id=c.account_id AND t.thread_key=f.outbound_id
           LEFT JOIN external_inbound m ON m.id=(
               SELECT MIN(i.id) FROM external_inbound i
               WHERE i.account_id=c.account_id AND i.thread_key=t.thread_key AND i.id>c.last_inbound_id
           )
           WHERE c.ready_at<=? AND (c.state='starting' OR
               (c.state='active' AND t.state='waiting_customer' AND m.id IS NOT NULL AND (
                   j.status='sent' OR (j.status='failed' AND j.external_thread_key<>''
                     AND j.error_message NOT LIKE ? AND j.error_message NOT LIKE ?))))
           ORDER BY c.ready_at,c.id LIMIT 1""", (_utc(), "%投递结果待确认%", "%部分提交%"),
    ).fetchone()
    if not row:
        db.commit()
        return None, None, None
    token = secrets.token_hex(16)
    db.execute("UPDATE rentflow_cases SET claim_token=?,ready_at=? WHERE id=?", (token, _utc(120), row["id"]))
    inbound = db.execute("SELECT * FROM external_inbound WHERE id=?", (row["inbound_id"],)).fetchone() if row["inbound_id"] else None
    db.commit()
    return row, inbound, token


def _generate_content(app, db, case, inbound):
    if not inbound:
        return {"action": "send_email", "reply": opening_message()}
    if not has_registered_email(db, inbound["sender"]):
        return {"action": "none", "reason": UNREGISTERED_SENDER}
    content = inbound["body"][:50000].strip()
    if not content and not app.config.get("AUTO_REPLY_ALL_REGISTERED", True) and not db.execute(
            'SELECT 1 FROM external_attachments WHERE inbound_id=? LIMIT 1', (inbound['id'],)).fetchone():
        return {"action": "handoff", "reason": "来信没有可交给 RentFlow 的正文，请人工查看附件。"}
    if not content:
        content = "The incoming email has no written body. Use extracted attachment text if provided; otherwise acknowledge receipt and ask for clarification. Do not claim to have reviewed unavailable content."
    history = [{"speaker": "assistant", "text": opening_message()}]
    prior = db.execute(
        """SELECT i.body AS incoming,j.body AS outgoing FROM external_inbound i
           JOIN mail_jobs j ON i.reply_job_id=j.id AND j.status='sent'
           WHERE i.account_id=? AND i.thread_key=? AND i.id<=? ORDER BY i.id DESC LIMIT 20""",
        (case["account_id"], inbound["thread_key"], case["last_inbound_id"]),
    ).fetchall()
    for turn in reversed(prior):
        history.extend(({"speaker": "customer", "text": turn["incoming"]},
                        {"speaker": "assistant", "text": turn["outgoing"]}))
    result = run_turn(app, db, "case:" + case["id"], str(inbound["id"]), case["property_id"], content, history,
                      require_reply=bool(app.config.get("AUTO_REPLY_ALL_REGISTERED", True)), inbound_id=inbound['id'],
                      style_key=inbound['sender'])
    if result["action"] == "retry":
        raise RuntimeError(result["reason"])
    return result


def _finish(db, case, inbound, token, result, error):
    begin_write(db)
    current = db.execute("SELECT claim_token FROM rentflow_cases WHERE id=?", (case["id"],)).fetchone()
    if current["claim_token"] != token:
        db.commit()
        return
    if error:
        attempts = case["attempts"] + 1
        if attempts >= 5 and inbound:
            _record_generation_failure(db, inbound, error)
            db.execute("""UPDATE rentflow_cases SET last_inbound_id=?,attempts=0,error_message=?,
                          claim_token='',ready_at=?,updated_at=? WHERE id=?""",
                       (inbound["id"], error, _utc(), _utc(), case["id"]))
            db.commit()
            return
        state = "failed" if attempts >= 5 else case["state"]
        db.execute(
            """UPDATE rentflow_cases SET state=?,attempts=?,error_message=?,claim_token='',ready_at=?,updated_at=?
               WHERE id=?""",
            (state, attempts, error, _utc(min(600, 15 * 2 ** (attempts - 1))), _utc(), case["id"]),
        )
        db.commit()
        return

    if inbound:
        thread = db.execute(
            "SELECT state,external_case_id FROM auto_reply_threads WHERE account_id=? AND thread_key=?",
            (inbound["account_id"], inbound["thread_key"]),
        ).fetchone()
        if not thread or thread["state"] != "waiting_customer":
            db.execute("UPDATE rentflow_cases SET claim_token='',ready_at=? WHERE id=?", (_utc(15), case["id"]))
            db.commit()
            return
        inbound = db.execute("SELECT * FROM external_inbound WHERE id=?", (inbound["id"],)).fetchone()
        if not has_registered_email(db, inbound["sender"]):
            result = {"action": "none", "reason": UNREGISTERED_SENDER}
            db.execute("""UPDATE auto_reply_messages SET status='ignored',error_message=?
                          WHERE account_id=? AND message_id=? AND status='forwarded'""",
                       (UNREGISTERED_SENDER, inbound["account_id"], inbound["message_id"]))
        if result["action"] == "failed":
            _record_generation_failure(db, inbound, result["reason"])

    handoff = result["action"] == "handoff" or result.get("handoff") is True
    handoff = handoff or bool(result.get('stop_contact'))
    state = "handoff" if handoff else "active"
    if not handoff and result.get("completed"):
        state = "completed"
    job_id = case["last_job_id"]
    first_job_id = case["first_job_id"]
    if result["action"] == "send_email" and not handoff:
        if inbound:
            job_id = int(inbound["reply_job_id"]) if inbound["reply_job_id"] else enqueue_thread_reply(
                db, dict(inbound, external_case_id="rentflow:" + case["id"]), result["reply"],
            )
        else:
            job_id = db.execute(
                """INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,external_case_id,knowledge_required)
                   VALUES(?,?,?,?,CURRENT_TIMESTAMP,?,0) RETURNING id""",
                (case["account_id"], case["recipient"], case["subject"], result["reply"], "rentflow:" + case["id"]),
            ).fetchone()["id"]
            first_job_id = job_id
    elif not inbound and not handoff:
        state = "handoff"
    if state in ("handoff", "completed") and inbound:
        db.execute(
            """UPDATE auto_reply_threads SET state=?,updated_at=CURRENT_TIMESTAMP
               WHERE account_id=? AND thread_key=?""", (state, inbound["account_id"], inbound["thread_key"]),
        )
    if result["action"] == "finance_pending" or result.get("finance_pending"):
        activate_payment(db, result["case_id"])
    db.execute(
        """UPDATE rentflow_cases SET state=?,first_job_id=?,last_job_id=?,last_inbound_id=?,
              last_result=?,error_message='',attempts=0,claim_token='',ready_at=?,updated_at=? WHERE id=?""",
        (state, first_job_id, job_id, inbound["id"] if inbound else 0,
         json.dumps(result, ensure_ascii=False), _utc(), _utc(), case["id"]),
    )
    db.commit()


def _record_generation_failure(db, inbound, reason):
    from .runtime import current_runtime
    from .rentflow_agent.llm_client import configuration_fingerprint
    db.execute("""UPDATE auto_reply_messages SET status='failed',error_message=?,failed_at=CURRENT_TIMESTAMP,model_config_hash=?
                  WHERE account_id=? AND message_id=? AND status='forwarded'""",
               (reason, configuration_fingerprint(current_runtime.config), inbound["account_id"], inbound["message_id"]))


def process_one(app):
    from .operating_mode import local_only
    if local_only(app):return False
    """Claim one case or inbound turn, then apply its result exactly once to the local queue."""
    notified = deliver_finance_notification(app)
    if not configured(app):
        return notified
    with app.context():
        db = get_db()
        case, inbound, token = _claim(db)
        if case is None:
            return notified
        try:
            result = _generate_content(app, db, case, inbound)
        except (ValueError, RuntimeError) as exc:
            _finish(db, case, inbound, token, None, str(exc)[:300])
        else:
            _finish(db, case, inbound, token, result, None)
        return True
