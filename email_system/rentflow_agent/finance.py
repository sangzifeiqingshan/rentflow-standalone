"""Send RentFlow finance reminders and record authorized Feishu receipt events."""

import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import httpx

from ..db import begin_write, get_db


@lru_cache(maxsize=1)
def _adapter():
    from .feishu import FeishuAdapter

    return FeishuAdapter.from_env()


def _utc(delay=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=delay)).strftime("%Y-%m-%d %H:%M:%S")


def queue_payment(db, conversation_key, state):
    """Record the case and reminder in the same transaction as the RentFlow turn."""
    case_id = "RF-" + secrets.token_hex(4).upper()
    db.execute("INSERT OR IGNORE INTO rentflow_finance_cases(case_id,conversation_key) VALUES(?,?)",
               (case_id, conversation_key))
    case = db.execute("SELECT case_id FROM rentflow_finance_cases WHERE conversation_key=?",
                      (conversation_key,)).fetchone()
    if not case:
        raise RuntimeError("RentFlow 案件编号冲突，请重试")
    case_id = case["case_id"]
    facts = state.get("facts", {})
    payload = {"case_id": case_id, "property_id": state["property_id"],
               "rent": str(facts["quote"]), "payment_method": facts["payment"]}
    _enqueue(db, "payment:" + case_id, "payment", payload, status="staged")
    return case_id


def activate_payment(db, case_id):
    """Release the reminder only after the originating reply still passes its workflow checks."""
    db.execute("UPDATE rentflow_finance_outbox SET status='pending' WHERE id=? AND status='staged'",
               ("payment:" + case_id,))


def _enqueue(db, event_id, kind, payload, status="pending"):
    db.execute("INSERT OR IGNORE INTO rentflow_finance_outbox(id,kind,payload_json,status) VALUES(?,?,?,?)",
               (event_id, kind, json.dumps(payload, ensure_ascii=False), status))


def deliver_one(app):
    """Submit one queued Feishu notification, keeping ambiguous submissions for review."""
    if not os.getenv("FEISHU_BOT_WEBHOOK_URL", "").strip():
        return False
    with app.context():
        db = get_db()
        begin_write(db)
        now = _utc()
        db.execute("""UPDATE rentflow_finance_outbox SET status='uncertain',last_error='飞书接收结果待人工确认'
                      WHERE status='sending' AND ready_at<=?""", (now,))
        row = db.execute("""SELECT * FROM rentflow_finance_outbox WHERE status='pending' AND ready_at<=?
                            ORDER BY ready_at,id LIMIT 1""", (now,)).fetchone()
        if row:
            db.execute("UPDATE rentflow_finance_outbox SET status='sending',attempts=attempts+1,ready_at=? WHERE id=?",
                       (_utc(120), row["id"]))
        db.commit()
        if not row:
            return False
        payload = json.loads(row["payload_json"])
        status, error = "sent", ""
        try:
            adapter = _adapter()
            if row["kind"] == "payment":
                adapter.payment_reminder(**payload)
            else:
                adapter.notify_receipt(**payload)
        except (httpx.ConnectError, httpx.ConnectTimeout, RuntimeError) as exc:
            status, error = "pending", type(exc).__name__
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            status = "pending" if code == 429 else "failed" if 400 <= code < 500 else "uncertain"
            error = f"Feishu HTTP {code}"
        except (httpx.RequestError, ValueError):
            status, error = "uncertain", "飞书接收结果待人工确认"
        if status == "pending" and row["attempts"] >= 4:
            status = "failed"
        db.execute("""UPDATE rentflow_finance_outbox SET status=?,last_error=?,ready_at=?
                      WHERE id=? AND status='sending'""",
                   (status, error, _utc(15 * (row["attempts"] + 1)), row["id"]))
        if status == "sent" and row["kind"] == "payment":
            _mark_payment_notified(db, payload.get("case_id", ""), _utc())
        db.commit()
        return True


def _mark_payment_notified(db, case_id, now):
    """Record when the finance reminder actually reached Feishu for the board."""
    if not case_id:
        return
    case = db.execute("SELECT conversation_key FROM rentflow_finance_cases WHERE case_id=?",
                      (case_id,)).fetchone()
    if case:
        db.execute("""UPDATE rentflow_case_progress SET payment_notified_at=?
                      WHERE conversation_key=? AND payment_notified_at=''""",
                   (now, case["conversation_key"]))


def start_listener(app):
    from ..operating_mode import local_only
    if local_only(app):return None
    """Start the Feishu listener from the scheduler or the local worker."""
    if not all(os.getenv(key, "").strip() for key in (
        "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_TARGET_CHAT_ID", "FEISHU_FINANCE_OPEN_IDS",
    )):
        return
    adapter = _adapter()

    def on_message(message):
        try:
            handle_event(app, adapter, message)
        except (httpx.HTTPError, RuntimeError, ValueError):
            app.logger.exception("RentFlow 飞书回执处理失败")

    adapter.start_listener(on_message)


def handle_event(app, adapter, message):
    """Recognize an authorized finance reference or a screenshot replying to it."""
    if (message.get("chat_id") != adapter.chat_id or message.get("sender_type") != "user"
            or message.get("sender_open_id") not in adapter.finance_open_ids):
        return False
    content = json.loads(message.get("content") or "{}")
    if not isinstance(content, dict):
        return False
    message_id, chat, sender = message["message_id"], message["chat_id"], message["sender_open_id"]
    with app.context():
        db = get_db()
        if message["message_type"] == "text":
            reference = re.search(r"\bRF-[A-F0-9]{8}\b", str(content.get("text", "")), re.IGNORECASE)
            if not reference:
                return False
            case_id = reference.group().upper()
            notified = db.execute("SELECT 1 FROM rentflow_finance_outbox WHERE id=? AND status='sent'",
                                  ("payment:" + case_id,)).fetchone()
            if not notified:
                return False
            db.execute("INSERT OR IGNORE INTO rentflow_finance_refs(message_id,case_id,chat_id,sender_id) VALUES(?,?,?,?)",
                       (message_id, case_id, chat, sender))
            db.commit()
            return True
        if message["message_type"] != "image" or not isinstance(content.get("image_key"), str) or not content["image_key"]:
            return False
        if db.execute("SELECT 1 FROM rentflow_finance_receipts WHERE message_id=?", (message_id,)).fetchone():
            return False
        ref = db.execute("""SELECT r.case_id,c.conversation_key FROM rentflow_finance_refs r
                            JOIN rentflow_finance_cases c ON c.case_id=r.case_id
                            WHERE r.message_id IN (?,?) AND r.chat_id=? AND r.sender_id=?
                            ORDER BY CASE WHEN r.message_id=? THEN 0 ELSE 1 END LIMIT 1""",
                         (message.get("parent_id"), message.get("root_id"), chat, sender, message.get("parent_id"))).fetchone()
        db.commit()
        data, suffix = adapter.download_image(message_id, content["image_key"])
        if not data or len(data) > 10 * 1024 * 1024:
            raise ValueError("飞书付款截图超出 10 MiB 保存上限或文件为空")
        suffix = suffix if suffix in (".png", ".jpg", ".jpeg", ".webp") else ".img"
        return _store_receipt(db, message_id, data, suffix, ref)


def _store_receipt(db, message_id, data, suffix, ref):
    begin_write(db)
    case_id = ref["case_id"] if ref else ""
    filename = (case_id or "unmatched") + suffix
    saved = db.execute("""INSERT INTO rentflow_finance_receipts(message_id,case_id,filename,data) VALUES(?,?,?,?)
                          ON CONFLICT(message_id) DO NOTHING RETURNING id""", (message_id, case_id, filename, data)).fetchone()
    if not saved:
        db.commit()
        return False
    receipt_id = saved["id"]
    if ref:
        _record_receipt_turn(db, ref["conversation_key"], case_id, receipt_id)
    _enqueue(db, f"receipt:{receipt_id}", "receipt",
             {"case_id": case_id, "filename": f"receipt #{receipt_id} ({filename})", "manual": not bool(ref)})
    db.commit()
    if ref:
        from ..rentflow_progress_sync import project_turn_safely
        project_turn_safely(db, ref["conversation_key"], f"finance:{receipt_id}")
    return True


def _record_receipt_turn(db, conversation_key, case_id, receipt_id):
    latest = db.execute("""SELECT version,state_json FROM rentflow_turns WHERE conversation_key=?
                           ORDER BY version DESC LIMIT 1""", (conversation_key,)).fetchone()
    state = json.loads(latest["state_json"])
    state["statuses"]["payment_receipt"] = "completed"
    state["facts"]["payment_receipt"] = receipt_id
    state["history"].append({"speaker": "finance", "text": f"Payment screenshot received for case {case_id}."})
    state["events"].append({"type": "payment_receipt_received", "case_id": case_id, "receipt_id": receipt_id})
    db.execute("INSERT INTO rentflow_turns(conversation_key,message_key,version,state_json,result_json) VALUES(?,?,?,?,?)",
               (conversation_key, f"finance:{receipt_id}", latest["version"] + 1,
                json.dumps(state, ensure_ascii=False), '{"action":"receipt_received"}'))
