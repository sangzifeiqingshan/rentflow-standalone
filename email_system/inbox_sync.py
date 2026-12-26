"""Incrementally synchronize registered senders and extract replies without sending mail."""

import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr

from .db import begin_write, get_db
from .inbox import read_new_headers, read_message_detail
from .inbox_summary import summarize_message
from .knowledge import has_registered_email


def _stamp(seconds=0):
    """Use sortable UTC strings for durable leases and retry deadlines."""
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")


def scan_one_account(app):
    """Lease one due mailbox and persist its new headers before advancing the cursor."""
    from .operating_mode import local_only
    if local_only(app):return 0
    with app.context():
        db = get_db()
        begin_write(db)
        db.execute("""INSERT INTO inbox_sync_state(account_id)
                      SELECT id FROM mail_accounts WHERE 1=1 ON CONFLICT(account_id) DO NOTHING""")
        state = db.execute("""SELECT * FROM inbox_sync_state WHERE next_poll_at<=?
                            AND claimed_until<=? ORDER BY next_poll_at,account_id LIMIT 1""",
                           (_stamp(), _stamp())).fetchone()
        if not state:
            db.commit()
            return False
        state = dict(state)
        token = secrets.token_hex(16)
        db.execute("UPDATE inbox_sync_state SET claim_token=?,claimed_until=? WHERE account_id=?",
                   (token, _stamp(180), state["account_id"]))
        account = dict(db.execute("SELECT * FROM mail_accounts WHERE id=?", (state["account_id"],)).fetchone())
        db.commit()
        interval = max(30, int(app.config.get("INBOX_SYNC_INTERVAL_SECONDS", 60)))
        if account["email_address"].lower().endswith(("@163.com", "@126.com", "@yeah.net")):
            interval = max(300, interval)
        try:
            rows, validity, cursor, more = read_new_headers(
                app, account, state["last_uid"], state["uid_validity"])
            begin_write(db)
            current = db.execute("SELECT claim_token FROM inbox_sync_state WHERE account_id=?",
                                 (account["id"],)).fetchone()
            if not current or current["claim_token"] != token:
                db.rollback()
                return False
            for row in rows:
                if not has_registered_email(db, parseaddr(row["sender"])[1]):
                    continue
                value = {**row, "validity": validity, "account": account["email_address"],
                         "status": "processing", "questions": [], "materials": [],
                         "message": "新回信已同步，正在自动整理正文和附件。"}
                db.execute("""INSERT INTO inbox_sync_messages(account_id,uid_validity,message_uid,result_json)
                              VALUES(?,?,?,?) ON CONFLICT(account_id,uid_validity,message_uid) DO NOTHING""",
                           (account["id"], validity, row["uid"], json.dumps(value, ensure_ascii=False)))
            db.execute("""UPDATE inbox_sync_state SET uid_validity=?,last_uid=?,next_poll_at=?,
                          claim_token='',claimed_until='',error_message='' WHERE account_id=? AND claim_token=?""",
                       (validity, cursor, _stamp(5 if more and interval < 300 else interval), account["id"], token))
            db.commit()
            return True
        except Exception as exc:
            # One disconnected mailbox must not stop synchronization of the others.
            db.rollback()
            db.execute("""UPDATE inbox_sync_state SET next_poll_at=?,claim_token='',claimed_until='',
                          error_message=? WHERE account_id=? AND claim_token=?""",
                       (_stamp(interval), "收件同步失败，将自动重试。", account["id"], token))
            db.commit()
            app.logger.warning("看板收件同步失败，账号 ID=%s，错误类型=%s", account["id"], type(exc).__name__)
            return False


def extract_one_reply(app):
    from .operating_mode import local_only
    if local_only(app):return False
    """Atomically claim one extraction; retry failures without blocking newer replies."""
    if not app.config.get("LLM_API_KEY") or not app.config.get("LLM_BASE_URL"):
        return False
    with app.context():
        db = get_db()
        begin_write(db)
        row = db.execute("""SELECT * FROM inbox_sync_messages
                            WHERE (status IN ('queued','retrying') AND next_attempt_at<=?)
                               OR (status='processing' AND claimed_until<=?)
                            ORDER BY attempts,message_uid,account_id LIMIT 1""", (_stamp(), _stamp())).fetchone()
        if not row:
            db.commit()
            return False
        row = dict(row)
        key = (row["account_id"], row["uid_validity"], row["message_uid"])
        value = json.loads(row["result_json"])
        if not has_registered_email(db, parseaddr(value["sender"])[1]):
            db.execute("DELETE FROM inbox_sync_messages WHERE account_id=? AND uid_validity=? AND message_uid=?", key)
            db.commit()
            return True
        token = secrets.token_hex(16)
        db.execute("""UPDATE inbox_sync_messages SET status='processing',claim_token=?,claimed_until=?,
                      attempts=attempts+1 WHERE account_id=? AND uid_validity=? AND message_uid=?""",
                   (token, _stamp(7200), *key))
        account = dict(db.execute("SELECT * FROM mail_accounts WHERE id=?", (key[0],)).fetchone())
        db.commit()
        try:
            detail = read_message_detail(app, account, key[2], key[1])
            from .rental_requirements import enabled
            if enabled(app.config):
                from .landlord_knowledge import archive_detail
                archive_detail(db,key[0],detail,'inbox:'+':'.join(str(k) for k in key))
                db.commit()
            result = summarize_message(app, key[0], key[1], key[2], detail)
        except Exception as exc:
            db.rollback()
            app.logger.warning("看板回信整理失败，账号 ID=%s，错误类型=%s", key[0], type(exc).__name__)
            result = {"status": "unavailable", "message": "邮件读取或附件整理失败，将自动重试。"}
        ready = result.get("status") == "ready"
        attempts = row["attempts"] + 1
        status = "done" if ready else "failed" if attempts >= 5 else "retrying"
        value.update(result)
        if not ready:
            value["attachment_warnings"] = [result.get("message", "整理失败") + (
                " 自动重试已达上限，可点击整理按钮重新处理。" if status == "failed" else " 系统将自动重试。")]
        db.execute("""UPDATE inbox_sync_messages SET status=?,result_json=?,next_attempt_at=?,
                      claim_token='',claimed_until='' WHERE account_id=? AND uid_validity=?
                      AND message_uid=? AND claim_token=?""",
                   (status, json.dumps(value, ensure_ascii=False), _stamp(min(300, 10 * 2 ** min(attempts, 5))),
                    *key, token))
        db.commit()
        return True


def scan_mailboxes(app):
    """Scan four independently leased mailboxes concurrently per scheduling tick."""
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="inbox-sync") as executor:
        return sum(executor.map(lambda _: scan_one_account(app), range(4)))


def synchronize_inbox(app):
    """Advance independent scanning and extraction for Celery or the local worker."""
    scanned = scan_mailboxes(app)
    extracted = extract_one_reply(app)
    return bool(scanned or extracted)
