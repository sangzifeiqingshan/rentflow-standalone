"""IMAP polling and controlled automatic replies."""

import email
import hashlib
import imaplib
import httpx
import json
import poplib
import re
import secrets
import socket
import ssl
import time
from contextlib import suppress
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.utils import parseaddr, make_msgid, parsedate_to_datetime
from .runtime import current_runtime

from .db import begin_write, get_db
from .events import enqueue_event
from .external_mail import MESSAGE_ID_PATTERN, THREAD_TOKEN_PATTERN, store_inbound, thread_token
from .knowledge import UNREGISTERED_SENDER, has_registered_email
from .limits import finish, recipient_key, reserve
from .mailer import send_job, DeliveryUncertain, PermanentDeliveryError
from .rentflow_agent.assistant import has_recorded_customer_quote
from .rentflow_agent.finance import activate_payment
from .rentflow_agent.llm_client import LLMConfigurationError, configuration_fingerprint
from .rentflow_agent.service import property_from_snapshot, run_turn
from .security import decrypt_secret


class RentFlowHandoff(Exception):
    """Pause automatic delivery when RentFlow hands the conversation over."""


class ReplyOutsideHours(Exception):
    def __init__(self,due):self.due=due


def reply_window_due(app,now=None):
    from .contact_timezone import fixed_california_hours,working_hours_config,is_within_working_hours,next_working_window
    fixed=fixed_california_hours(app.config)
    zone='America/Los_Angeles' if fixed else app.config.get('RENTAL_SEND_TIMEZONE','')
    if not zone or not (fixed or app.config.get('MAIL_WORK_HOURS_ENABLED')):return None
    start,end=working_hours_config(app.config);instant=now or datetime.now(timezone.utc)
    if not is_within_working_hours(zone,instant,start,end,weekdays_only=True):
        return next_working_window(zone,instant,start,end,weekdays_only=True)


RESUMED_REPLY = "会话已恢复，继续处理未回复邮件"


def resume_pending_replies(db, account_id, thread_key):
    """Requeue unsent retries, including retries cancelled by the old state control."""
    return db.execute("""UPDATE auto_reply_messages SET status='retrying',next_retry_at=NULL,error_message=?
        WHERE account_id=? AND thread_key=?
          AND (status='retrying' OR (status='ignored' AND error_message='会话状态已人工调整'))
          AND COALESCE(replied_at,'')='' AND outbound_id=''
          AND NOT EXISTS (SELECT 1 FROM external_inbound i
              WHERE i.account_id=auto_reply_messages.account_id
              AND i.message_id=auto_reply_messages.message_id AND i.reply_job_id<>'')""",
        (RESUMED_REPLY, account_id, thread_key)).rowcount


def is_enabled(app):
    """读取前端开关；没有数据库覆盖值时使用环境变量默认值。"""
    from .local_simulation import active
    if active(app):return True
    with app.context():
        row = get_db().execute("SELECT value FROM settings WHERE key='auto_reply_enabled'").fetchone()
        if row is not None:
            return row["value"] == "1"
    return bool(app.config.get("AUTO_REPLY_ENABLED"))


def _decode(value):
    """解码邮件头部文本。"""
    try:
        return str(make_header(decode_header(value or "")))
    except (LookupError, UnicodeError, email.errors.HeaderParseError):
        return str(value or "")


def _imap_host(app, account):
    """返回配置的 IMAP 地址，未配置时按常见 SMTP 主机推断。"""
    account_keys = account.keys() if hasattr(account, "keys") else ()
    if "imap_host" in account_keys and account["imap_host"]:
        return account["imap_host"]
    if app.config.get("IMAP_HOST"):
        return app.config["IMAP_HOST"]
    return {"smtp.163.com": "imap.163.com", "smtp.qq.com": "imap.qq.com"}.get(account["smtp_host"], "")


def _is_configured_account(database, sender):
    """判断发件人是否是系统已配置的邮箱，防止多个账号之间自动回复回环。"""
    return (
        database.execute(
            "SELECT 1 FROM mail_accounts WHERE LOWER(email_address)=LOWER(?) LIMIT 1",
            (sender,),
        ).fetchone()
        is not None
    )


def _message_body(message, limit=12000):
    """提取客户邮件正文，供多轮意图理解使用。"""
    parts = []
    items = message.walk() if message.is_multipart() else [message]
    for part in items:
        if part.get_content_disposition() == "attachment" or part.get_content_maintype() == "multipart":
            continue
        if part.get_content_type() not in ("text/plain", "text/html"):
            continue
        try:
            value = part.get_payload(decode=True)
            charset = part.get_content_charset() or "utf-8"
            text = (value or b"").decode(charset, "replace") if isinstance(value, bytes) else str(value or "")
        except (LookupError, UnicodeError):
            text = value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value or "")
        if part.get_content_type() == "text/html":
            text = re.sub(r"<[^>]+>", " ", text)
        parts.append(text.strip())
    return "\n".join(x for x in parts if x)[:limit]


def _stable_message_id(raw, protocol, remote_id=""):
    """为缺少 Message-ID 的邮件生成稳定指纹，避免轮询时重复回复。"""
    if remote_id:
        return f"{protocol}-{remote_id}"
    return f"{protocol}-sha256-{hashlib.sha256(raw).hexdigest()}"


def _message_fingerprint(message):
    """按邮件语义内容生成跨 IMAP/POP3 都一致的去重指纹。"""
    headers = "\n".join(
        f"{name.lower()}:{_decode(message.get(name, ''))}"
        for name in ("Message-ID", "Date", "From", "To", "Subject")
    )
    return hashlib.sha256((headers + "\n" + _message_body(message)).encode("utf-8")).hexdigest()


def _parent_id(message):
    """只认直接父邮件，缺失时使用引用链末尾，不根据主题猜测。"""
    ids = MESSAGE_ID_PATTERN.findall(str(message.get("In-Reply-To", "")))
    if not ids:
        ids = MESSAGE_ID_PATTERN.findall(str(message.get("References", "")))
    return ids[-1] if ids else ""


def _subject_key(value):
    """去掉常见回复前缀，用于邮件服务器改写 Message-ID 时的安全兜底匹配。"""
    text = re.sub(r"^(?:(?:re|回复|答复)\s*[:：]\s*)+", "", str(value or "").strip(), flags=re.I)
    return re.sub(r"\s+", " ", text).strip().casefold()


_SES_PARENT = re.compile(
    r"<[0-9a-f]{4}([0-9a-f]{12})-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}-[0-9a-f]{6}"
    r"@(?:[a-z0-9-]+\.)*amazonses\.com>", re.I,
)


def _waiting_for_new_mail(db, thread):
    """Allow new mail after a safe failure, while preserving explicit or uncertain handoff."""
    from .rental_requirements import enabled as application_enabled
    aid, key, state = thread["account_id"], thread["thread_key"], thread["state"]
    if state == "waiting_customer":
        return True
    if application_enabled(current_runtime.config) and state=='handoff':
        cases=db.execute('SELECT status FROM rental_application_cases WHERE account_id=? AND thread_key=?',(aid,key)).fetchall()
        if cases and not any(r['status'] in {'collecting','waiting_options'} for r in cases):return False
    if current_runtime.config.get("AUTO_REPLY_ALL_REGISTERED", True):
        # Explicit user controls still win; model completion/handoff does not end mail reception.
        return state in ("completed", "handoff") and not thread["manual_handoff"]
    if state == "processing" and thread["pending_id"]:
        return bool(db.execute("""SELECT 1 FROM auto_reply_messages
                                 WHERE account_id=? AND message_id=? AND status='retrying'""",
                               (aid, thread["pending_id"])).fetchone())
    if state != "handoff" or thread["manual_handoff"]:
        return False
    previous = db.execute("""SELECT status,error_message FROM auto_reply_messages WHERE account_id=? AND thread_key=?
                             AND status<>'ignored' ORDER BY id DESC LIMIT 1""", (aid, key)).fetchone()
    if previous and previous["status"] == "handoff" and previous["error_message"] == "付款提醒前置业务尚未完成":
        turn = db.execute("""SELECT state_json FROM rentflow_turns WHERE conversation_key=?
                             ORDER BY version DESC LIMIT 1""", (f"mail:{aid}:{key}",)).fetchone()
        if turn:
            state = json.loads(turn["state_json"])
            return (has_recorded_customer_quote(state)
                    and all(state["statuses"].get(item) == "completed" for item in ("rental", "bills", "video")))
    return bool(previous and (previous["status"] == "failed" or (
        previous["status"] == "handoff" and previous["error_message"].startswith("Expecting value: line ")
    )))


def _gateway_reply_thread(db, account_id, sender, subject, inbound_date, references=(), wire_parent=""):
    """Resolve a rewritten parent while keeping unrelated or ambiguous threads separate."""
    rows = db.execute(
        """SELECT t.*,COALESCE(j.subject,ar.subject) AS sent_subject,
                      COALESCE(j.sent_at,ar.replied_at) AS sent_at
           FROM auto_reply_threads t
           LEFT JOIN mail_jobs j ON j.account_id=t.account_id AND j.outbound_id=t.expected_id AND j.status='sent'
           LEFT JOIN auto_reply_messages ar
                  ON ar.account_id=t.account_id AND ar.outbound_id=t.expected_id AND ar.status='replied'
           WHERE t.account_id=? AND t.peer=? AND t.state IN ('waiting_customer','processing','handoff')
             AND (j.id IS NOT NULL OR ar.id IS NOT NULL)""", (account_id, sender),
    ).fetchall()
    rows = [row for row in rows if _waiting_for_new_mail(db, row)]
    referenced = [row for row in rows if row["expected_id"] in references]
    if referenced:
        return referenced[0] if len(referenced) == 1 else None
    ses_id = _SES_PARENT.fullmatch(wire_parent)
    try:
        relay_date = datetime.fromtimestamp(int(ses_id[1], 16) / 1000, timezone.utc) if ses_id else None
    except (OverflowError, OSError, ValueError):
        return None
    if relay_date and inbound_date and not -timedelta(minutes=5) <= inbound_date - relay_date <= timedelta(days=30):
        return None
    tokens = THREAD_TOKEN_PATTERN.findall(subject or "")
    if tokens:
        if len(set(tokens)) != 1:
            return None
        job_number, digest = tokens[0]
        job_id = int(job_number, 16)
        opening = db.execute("SELECT outbound_id FROM mail_jobs WHERE id=? AND account_id=? AND status='sent'",
                             (job_id, account_id)).fetchone()
        if not opening:
            return None
        root = opening["outbound_id"]
        if not secrets.compare_digest(f"[MP-{job_number.lower()}-{digest.lower()}]", thread_token(job_id, root)):
            return None
        for row in rows:
            if row["thread_key"] == root:
                if relay_date and row["expected_id"] != root and not _sent_near(row, relay_date):
                    return None
                return row
        return None
    if relay_date:
        matches = [row for row in rows if _subject_key(row["sent_subject"]) == _subject_key(subject)
                   and _sent_near(row, relay_date)]
        return matches[0] if len(matches) == 1 else None
    if not inbound_date or not subject:
        return None
    subject_key = _subject_key(subject)
    matching = []
    recent = []
    for row in rows:
        if _subject_key(row["sent_subject"]) != subject_key:
            continue
        try:
            sent_date = datetime.strptime(row["sent_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        age = inbound_date - sent_date
        if -timedelta(minutes=5) <= age <= timedelta(hours=12):
            matching.append(row)
            if -timedelta(minutes=5) <= age <= timedelta(minutes=15):
                recent.append(row)
    if len(recent) == 1:
        return recent[0]
    return matching[0] if len(matching) == 1 else None


def _sent_near(row, relay_date):
    """Match the time encoded in the observed SES ID only close to recorded SMTP acceptance."""
    try:
        sent_date = datetime.strptime(row["sent_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return False
    return abs(sent_date - relay_date) <= timedelta(seconds=15)


def _rentflow_reply(app, db, account_id, thread_key, message_id, question):
    """Seed existing conversations with their actual outgoing email and reply history."""
    require_reply = bool(app.config.get("AUTO_REPLY_ALL_REGISTERED", True))
    inbound = db.execute('SELECT id, sender FROM external_inbound WHERE account_id=? AND message_id=?',
                         (account_id, message_id)).fetchone()
    has_attachment = inbound and db.execute(
        'SELECT 1 FROM external_attachments WHERE inbound_id=? LIMIT 1', (inbound['id'],)).fetchone()
    if not question.strip() and not require_reply and not has_attachment:
        raise RentFlowHandoff("来信没有可供 RentFlow 处理的正文，请查看附件。")
    if not question.strip():
        question = "The incoming email has no written body. Use extracted attachment text if provided; otherwise acknowledge receipt and ask for clarification. Do not claim to have reviewed unavailable content."
    original = db.execute(
        "SELECT body,subject,knowledge_snapshot FROM mail_jobs WHERE account_id=? AND outbound_id=? AND status='sent'",
        (account_id, thread_key),
    ).fetchone()
    prior = db.execute(
        """SELECT question,reply_body,status,message_id,received_at FROM auto_reply_messages WHERE account_id=? AND thread_key=?
           AND status IN ('replied','uncertain') ORDER BY id DESC LIMIT 20""", (account_id, thread_key),
    ).fetchall()
    history = [{"speaker": "assistant", "text": (original["body"] or original["subject"])[:12000], "delivered": True}] if original else []
    for turn in reversed(prior):
        # Unknown delivery stays traceable as context but is never marked delivered.
        delivered = turn["status"] == "replied"
        customer={"speaker": "customer", "text": turn["question"], "delivered": True}
        if app.config.get('REPLY_PIPELINE_ENABLED'):customer.update(source_message_key=turn['message_id'],received_at=turn['received_at'])
        history.append(customer)
        if turn["reply_body"]:
            from .rental_location_policy import render_location_policy
            history.append({"speaker": "assistant", "text": render_location_policy(turn["reply_body"]), "delivered": delivered})
    conversation = f"mail:{account_id}:{thread_key}"
    record = property_from_snapshot(original["knowledge_snapshot"]) if original else {}
    property_id = str(record.get("code") or record.get("id") or conversation)
    db.commit()
    return run_turn(app, db, conversation, message_id, property_id, question, history,
                    require_reply=require_reply, inbound_id=inbound['id'] if inbound else None,
                    style_key=inbound['sender'] if inbound else None)


def _handle_message(app, account, raw, message_id):
    """同一会话只接受针对最新出站邮件的一次回复，重试沿用原始问题。"""
    db = get_db()
    aid = account["id"]
    all_registered = bool(app.config.get("AUTO_REPLY_ALL_REGISTERED", True))
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    begin_write(db)
    transaction_failed = False
    try:
        references = ()
        if db.execute(
            "SELECT 1 FROM auto_reply_dedup WHERE account_id=? AND message_id=?", (aid, message_id)
        ).fetchone():
            return 0
        row = db.execute(
            "SELECT * FROM auto_reply_messages WHERE account_id=? AND message_id=?", (aid, message_id)
        ).fetchone()
        if row:
            if row["status"] != "retrying" or ((row["next_retry_at"] or "") > now
                    and row["error_message"] != "等待换收件人的发送间隔"):
                return 0
            sender, subject, parent = row["sender"], row["subject"], row["parent_id"]
            question, retries = row["question"], row["retry_count"]
            automatic = False
            try:
                inbound_date = datetime.strptime(row["received_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                inbound_date = None
        else:
            if not raw:
                return 0
            if len(raw)>app.config.get('MAIL_MAX_RAW_BYTES',32*1024**2):raise ValueError('邮件超过原始内容上限')
            msg = email.message_from_bytes(raw)
            from .mail_ingest import check_shape
            check_shape(msg)
            sender = parseaddr(msg.get("From", ""))[1].lower()
            from .mail_test_policy import permits
            if not permits(app.config,account['email_address'],[sender]):
                db.execute('INSERT OR IGNORE INTO auto_reply_dedup(account_id,message_id) VALUES(?,?)',(aid,message_id))
                return 1
            subject = _decode(msg.get("Subject"))
            parent = _parent_id(msg)
            references = MESSAGE_ID_PATTERN.findall(str(msg.get("References", "")))[-20:]
            try:
                inbound_date = parsedate_to_datetime(msg.get("Date", ""))
                if inbound_date.tzinfo is None:
                    inbound_date = inbound_date.replace(tzinfo=timezone.utc)
                inbound_date = inbound_date.astimezone(timezone.utc)
            except (TypeError, ValueError, OverflowError):
                inbound_date = None
            automatic = (
                msg.get("Auto-Submitted", "").strip().lower() not in ("", "no")
                or msg.get("Return-Path") == "<>"
                or msg.get("List-Id")
                or msg.get("Precedence", "").lower() in ("bulk", "list", "junk")
                or msg.get("X-Autoreply")
                or msg.get("X-Autorespond")
            )
            question, retries = _message_body(msg), 0
            fingerprint = _message_fingerprint(msg)
            if db.execute(
                "SELECT 1 FROM auto_reply_messages WHERE account_id=? AND content_hash=?", (aid, fingerprint)
            ).fetchone():
                return 0
        peer = sender
        from .rental_requirements import enabled as application_enabled
        scoped_thread=''
        def registered_sender():
            return bool(scoped_thread) or has_registered_email(db,sender)
        if application_enabled(app.config):
            from .rental_contacts import canonical, inspect_unknown, suppression,participant_thread
            scoped_thread=participant_thread(db,aid,sender,None if row else msg,row['thread_key'] if row else '')
            if not row and sender and not automatic and not _is_configured_account(db,sender) and not registered_sender():
                inspect_unknown(db, aid, sender, msg, raw, message_id)
                scoped_thread=participant_thread(db,aid,sender,msg)
            peer = canonical(db, sender,aid,scoped_thread)
            if suppression(db, peer):
                db.execute('INSERT OR IGNORE INTO auto_reply_dedup(account_id,message_id) VALUES(?,?)', (aid, message_id))
                return 1
        wire_parent = parent
        if parent:
            known_alias = db.execute("SELECT outbound_id FROM mail_gateway_references WHERE account_id=? AND gateway_id=?",
                                     (aid, parent)).fetchone()
            if known_alias:
                parent = known_alias["outbound_id"]
        thread = db.execute(
            """SELECT * FROM auto_reply_threads
            WHERE account_id=? AND peer=? AND expected_id=? AND expected_id<>''""",
            (aid, peer, parent),
        ).fetchone()
        resumed = bool(row and row["error_message"] == RESUMED_REPLY)
        if resumed:
            thread = db.execute("""SELECT * FROM auto_reply_threads
                WHERE account_id=? AND thread_key=? AND peer=?""",
                (aid, row["thread_key"], peer)).fetchone()
            if thread:
                parent = thread["expected_id"]
        if not thread and parent:
            thread = db.execute(
                """SELECT t.* FROM auto_reply_threads t JOIN mail_jobs j ON j.account_id=t.account_id
                   AND t.thread_key=COALESCE(NULLIF(j.external_thread_key,''),j.outbound_id)
                   WHERE t.account_id=? AND t.peer=? AND t.external_case_id<>''
                   AND j.outbound_id=? AND j.status='sent' LIMIT 1""",
                (aid, peer, parent),
            ).fetchone()
        known_parent = not thread and parent and db.execute(
            """SELECT 1 FROM mail_jobs WHERE account_id=? AND outbound_id=?
               UNION ALL SELECT 1 FROM auto_reply_messages WHERE account_id=? AND outbound_id=? LIMIT 1""",
            (aid, parent, aid, parent),
        ).fetchone()
        if not thread and parent and not known_parent:
            thread = _gateway_reply_thread(db, aid, peer, subject, inbound_date, references, wire_parent)
            if thread:
                parent = thread["expected_id"]
        valid_sender = bool(sender and not automatic and not _is_configured_account(db, sender))
        known_sender = bool(valid_sender and registered_sender())
        if not row and sender and not automatic and not _is_configured_account(db,sender) and not registered_sender():
            # Unknown senders leave only an opaque dedup marker, not a reply-log entry.
            db.execute('INSERT OR IGNORE INTO auto_reply_dedup(account_id,message_id) VALUES(?,?)',
                       (aid, message_id))
            return 1
        if all_registered and known_sender:
            if row:
                thread = db.execute("SELECT * FROM auto_reply_threads WHERE account_id=? AND peer=? AND thread_key=?",
                                    (aid, peer, row["thread_key"])).fetchone()
            elif not thread and parent:
                # A new reply to an older outgoing message belongs to the same conversation.
                thread = db.execute(
                    """SELECT t.* FROM auto_reply_threads t WHERE t.account_id=? AND t.peer=? AND (
                       t.thread_key=? OR EXISTS (SELECT 1 FROM auto_reply_messages m
                       WHERE m.account_id=t.account_id AND m.thread_key=t.thread_key AND m.outbound_id=?)
                       OR EXISTS (SELECT 1 FROM mail_jobs j WHERE j.account_id=t.account_id AND j.outbound_id=?
                       AND j.external_thread_key=t.thread_key)) LIMIT 1""", (aid, peer, parent, parent, parent),
                ).fetchone()
            if not thread:
                # Do not guess which old property is intended when thread headers are missing.
                key = message_id
                db.execute("""INSERT INTO auto_reply_threads(account_id,thread_key,peer,expected_id,state)
                              VALUES(?,?,?,?,'waiting_customer') ON CONFLICT(account_id,thread_key) DO NOTHING""",
                           (aid, key, peer, parent))
                thread = db.execute("SELECT * FROM auto_reply_threads WHERE account_id=? AND thread_key=?",
                                    (aid, key)).fetchone()
            if thread and _waiting_for_new_mail(db, thread) and thread["state"] in ("completed", "handoff"):
                db.execute("UPDATE auto_reply_threads SET state='waiting_customer',pending_id='' WHERE account_id=? AND thread_key=?",
                           (aid, thread["thread_key"]))
                thread = db.execute("SELECT * FROM auto_reply_threads WHERE account_id=? AND thread_key=?",
                                    (aid, thread["thread_key"])).fetchone()
            if thread:
                parent = thread["expected_id"]
        key = thread["thread_key"] if thread else (row["thread_key"] if row else parent)
        if application_enabled(app.config) and thread:
            from .rental_contacts import remember_cc
            root_key = ('case:'+thread['external_case_id'][9:]) if thread['external_case_id'].startswith('rentflow:') else f'mail:{aid}:{key}'
            if suppression(db, sender, root_key):
                db.execute('INSERT OR IGNORE INTO auto_reply_dedup(account_id,message_id) VALUES(?,?)', (aid,message_id))
                return 1
            if not row and valid_sender and registered_sender():
                remember_cc(db,aid,thread,sender,msg)
                from .rental_contacts import confirm_participant
                confirm_participant(db,aid,key,sender,question)
        args = (aid, message_id)
        registered = bool(thread and valid_sender and registered_sender())
        if not row and registered and wire_parent and parent != wire_parent:
            db.execute("INSERT OR IGNORE INTO mail_gateway_references(account_id,gateway_id,outbound_id) VALUES(?,?,?)",
                       (aid, wire_parent, parent))
        if thread and thread["external_case_id"].startswith("rentflow:"):
            if not row and valid_sender:
                db.execute(
                    """INSERT INTO auto_reply_messages
                       (account_id,message_id,thread_key,sender,subject,content_hash,parent_id,status,error_message)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (*args, key, sender, subject, fingerprint, parent,
                     "forwarded" if registered else "ignored", "" if registered else UNREGISTERED_SENDER),
                )
                if registered:
                    store_inbound(db, thread, msg, message_id, sender, subject, _message_body(msg, limit=262144))
                return 1
            return 0
        enabled = db.execute("SELECT value FROM settings WHERE key='auto_reply_enabled'").fetchone()
        from .local_simulation import active as simulation_active
        auto_reply_enabled = simulation_active(app) or (enabled["value"] == "1" if enabled else app.config.get("AUTO_REPLY_ENABLED"))
        if row and not auto_reply_enabled:
            return 0
        error = ""
        if not valid_sender:
            error = "系统邮箱或自动邮件"
        elif not thread:
            error = "未匹配当前账号最近发出的邮件"
        elif not registered:
            error = UNREGISTERED_SENDER
        elif row and not all_registered and not (resumed and thread["state"] in ("waiting_customer", "processing")) and (thread["state"] != "processing" or thread["pending_id"] != message_id):
            error = "原回复任务已结束或被新来信替代"
        elif thread["state"] in ("paused", "handoff") and all_registered:
            error = "会话已暂停或人工接管"
        elif not row and not all_registered and not _waiting_for_new_mail(db, thread):
            error = "会话已暂停、人工接管或已有回复任务"
        saved_inbound = bool(not row and registered)
        if saved_inbound:
            store_inbound(db, thread, msg, message_id, sender, subject, _message_body(msg, limit=262144))
        if error and not auto_reply_enabled and not thread:
            return 0
        if not row:
            db.execute(
                """INSERT INTO auto_reply_messages
                (account_id,message_id,thread_key,sender,subject,content_hash,parent_id,question)
                VALUES(?,?,?,?,?,?,?,?)""",
                (*args, key, sender, subject, fingerprint, parent, question if not error else ""),
            )
            if raw and msg is not None:
                from .reply_resources import capture_message
                reply_row=db.execute('SELECT id FROM auto_reply_messages WHERE account_id=? AND message_id=?',args).fetchone()
                capture_message(db,reply_row['id'],msg,question)
                if error == "系统邮箱或自动邮件":
                    from .bounces import record_bounce
                    record_bounce(db,reply_row['id'],aid,sender=sender,subject=subject,body=question)
        if registered and valid_sender:
            from .call_requests import capture
            capture(db,aid,message_id,key,sender,question)
            from .rental_contacts import cancel_cold_outreach_for_recipient
            cancel_cold_outreach_for_recipient(db,sender,'收件人已回复，取消其他账号的冷外联')
        if not row and not error and thread['state']=='processing' and thread['pending_id']!=message_id:
            pending=db.execute('SELECT id,error_message FROM auto_reply_messages WHERE account_id=? AND message_id=?',(aid,thread['pending_id'])).fetchone()
            authenticated=db.execute('SELECT a.status FROM external_inbound i JOIN inbound_sender_auth a ON a.inbound_id=i.id WHERE i.account_id=? AND i.message_id=?',(aid,message_id)).fetchone()
            if pending and pending['error_message'].startswith('敏感公司资料等待可信收件认证') and authenticated and authenticated['status']=='verified':
                db.execute("UPDATE auto_reply_messages SET status='ignored',next_retry_at=NULL,error_message='已有可信新来信，旧申请拟回复被替代' WHERE id=?",(pending['id'],))
                db.execute("UPDATE auto_reply_threads SET state='waiting_customer',pending_id='' WHERE account_id=? AND thread_key=?",(aid,key))
                thread=db.execute('SELECT * FROM auto_reply_threads WHERE account_id=? AND thread_key=?',(aid,key)).fetchone()
        if error:
            db.execute(
                """UPDATE auto_reply_messages SET status='ignored',error_message=?,next_retry_at=NULL
                WHERE account_id=? AND message_id=?""",
                (error, *args),
            )
            if row and error == UNREGISTERED_SENDER:
                db.execute("""UPDATE auto_reply_threads SET state='waiting_customer',pending_id='',updated_at=CURRENT_TIMESTAMP
                              WHERE account_id=? AND thread_key=? AND state='processing' AND pending_id=?""",
                           (aid, key, message_id))
            return 1
        if (all_registered or resumed) and thread["state"] == "processing" and thread["pending_id"] != message_id:
            # A second real message waits for the first reply instead of being discarded.
            db.execute("""UPDATE auto_reply_messages SET status='retrying',question=?,
                          error_message=?,next_retry_at=?
                          WHERE account_id=? AND message_id=?""",
                       (question, RESUMED_REPLY if resumed else '上一封来信正在回复，本封已排队',
                        (datetime.now(timezone.utc) + timedelta(seconds=5)).strftime("%Y-%m-%d %H:%M:%S"), *args))
            return 1
        if not row and thread["state"] == "processing":
            db.execute("""UPDATE auto_reply_messages SET status='ignored',next_retry_at=NULL,
                          error_message='客户已发来新邮件，停止重试上一封'
                          WHERE account_id=? AND message_id=? AND status='retrying'""", (aid, thread["pending_id"]))
        db.execute(
            """UPDATE auto_reply_threads SET state='processing',pending_id=?,last_inbound_at=?,
            updated_at=CURRENT_TIMESTAMP WHERE account_id=? AND thread_key=?""",
            (message_id, now, aid, key),
        )
        if not auto_reply_enabled:
            db.execute(
                """UPDATE auto_reply_messages SET status='retrying',error_message='自动回复暂时关闭，开启后继续处理'
                   WHERE account_id=? AND message_id=?""", args,
            )
            return int(saved_inbound)
        due=reply_window_due(app)
        if due:
            db.execute("UPDATE auto_reply_messages SET status='retrying',error_message='等待下一个加州工作时段',next_retry_at=? WHERE account_id=? AND message_id=?",(due.strftime('%Y-%m-%d %H:%M:%S'),*args))
            return int(saved_inbound)
        owner = "reply-" + message_id + ':' + secrets.token_hex(12)
        destination = recipient_key(sender)
        if not reserve(db, aid, owner, destination, is_reply=True):
            now_utc = datetime.now(timezone.utc)
            next_retry = now_utc + timedelta(seconds=5)
            db.execute(
                """UPDATE auto_reply_messages SET status='retrying',error_message=?,
                next_retry_at=? WHERE account_id=? AND message_id=?""",
                ("等待账号发送额度",
                 next_retry.strftime("%Y-%m-%d %H:%M:%S"), *args),
            )
            return 0
        db.execute(
            """UPDATE auto_reply_messages SET status='processing',delivery_stage='preparing',received_at=?,next_retry_at=NULL,model_config_hash=?
                      WHERE account_id=? AND message_id=?""",
            (now, configuration_fingerprint(app.config), *args),
        )
    except Exception:
        transaction_failed = True
        db.rollback()
        raise
    finally:
        # 早期 return 也需要提交领取结果；异常路径绝不能在 rollback 后再次 commit。
        if not transaction_failed:
            db.commit()

    outbound = make_msgid(domain=account["email_address"].split("@")[-1])
    status, error, next_at = "ignored", "会话或账号已变更", None
    no_reply = completed = False
    decision = {}
    mail_attempt=False
    slow_error=None
    slow_model_error=None
    try:
        decision = _rentflow_reply(app, db, aid, key, message_id, question)
        if decision["action"] == "handoff":
            raise RentFlowHandoff(decision["reason"])
        if decision["action"] == "retry":
            raise RuntimeError(decision["reason"])
        if decision["action"] == "failed":
            raise LLMConfigurationError(decision["reason"])
        no_reply = decision["action"] in ("none", "finance_pending")
        completed = decision.get("completed", False)
        body = decision["reply"]
        begin_write(db)
        active = db.execute(
            """SELECT 1 FROM auto_reply_threads t JOIN send_limits l ON l.account_id=t.account_id
            WHERE t.account_id=? AND thread_key=? AND state='processing' AND pending_id=?
              AND expected_id=? AND l.owner=?""",
            (aid, key, message_id, parent, owner),
        ).fetchone()
        enabled = db.execute("SELECT value FROM settings WHERE key='auto_reply_enabled'").fetchone()
        allowed = simulation_active(app) or (enabled["value"] == "1" if enabled else app.config.get("AUTO_REPLY_ENABLED"))
        if active and application_enabled(app.config) and suppression(db,sender,root_key):
            no_reply,completed=True,False
            decision={**decision,'action':'none','reply':'','stop_contact':True,'reason':'该范围已停止联系'}
        if active and not registered_sender():
            db.commit()
            no_reply, completed = True, False
            status, error = "ignored", UNREGISTERED_SENDER
        elif active and allowed and no_reply:
            if decision["action"] == "finance_pending":
                activate_payment(db, decision["case_id"])
            db.execute("UPDATE auto_reply_messages SET evidence_json=? WHERE account_id=? AND message_id=?",
                       (json.dumps(decision, ensure_ascii=False), *args))
            db.commit()
            status, error = "ignored", decision.get("reason") or "RentFlow 本轮无需回复"
        elif active and allowed and not _is_configured_account(db, sender):
            if decision.get("finance_pending"):
                activate_payment(db, decision["case_id"])
            reply_subject = " ".join(subject.splitlines()).strip()
            inbound = db.execute("""SELECT references_header FROM external_inbound
                                    WHERE account_id=? AND thread_key=? AND message_id=?""",
                                 (aid, key, message_id)).fetchone()
            wire_references = inbound["references_header"] if inbound else ""
            from .rental_autonomy import enabled as autonomous
            if application_enabled(app.config) and autonomous():
                from .rentflow_agent.scenario_library import strip_human_handoff_promises
                body=strip_human_handoff_promises(body)
                decision={**decision,'reply':body}
            from .rental_location_policy import render_location_policy
            body=render_location_policy(body)
            decision={**decision,'reply':body}
            db.execute(
                """UPDATE auto_reply_messages SET reply_body=?,outbound_id=?,
                   evidence_json=?
                   WHERE account_id=? AND message_id=?""",
                (body, outbound, json.dumps(decision, ensure_ascii=False), *args),
            )
            db.commit()
            from .rental_fulfillment import authorized_attachments
            if decision.get('application_documents') or decision.get('requirements',{}).get('automation',{}).get('application_proposed'):
                from .mail_auth import require_verified
                require_verified(app,db,aid,key,message_id)
            if decision.get('application_configuration_hash'):
                from .rental_fulfillment import configuration_hash
                if decision['application_configuration_hash']!=configuration_hash(db):raise RuntimeError('申请资料配置已更新，系统将自动按新版本重新准备')
            application_files=authorized_attachments(db,decision.get('application_documents',[]))
            if application_enabled(app.config):
                from .rental_dispatch import guard_conversation
                guard_conversation(db,aid,key,sender,root_key)
            db.commit()
            due=reply_window_due(app)
            if due:raise ReplyOutsideHours(due)
            claim=db.execute("""UPDATE auto_reply_messages SET delivery_stage='connecting' WHERE account_id=? AND message_id=? AND status='processing'
                AND EXISTS (SELECT 1 FROM send_limits WHERE account_id=? AND owner=?)""",(*args,aid,owner))
            db.commit()
            if not claim.rowcount:return 1
            mail_attempt=True
            def mark_submitting():
                # Called right after the server accepts DATA and before the
                # message body is transmitted. Re-check ownership so a task
                # recovered by the timeout sweep can never send a duplicate.
                begin_write(db)
                updated=db.execute("""UPDATE auto_reply_messages SET delivery_stage='submitting'
                    WHERE account_id=? AND message_id=? AND status='processing'
                      AND EXISTS (SELECT 1 FROM send_limits WHERE account_id=? AND owner=?)""",(*args,aid,owner))
                if not updated.rowcount:
                    db.rollback()
                    raise RuntimeError('回复任务已重新排程，取消本次邮件提交')
                db.commit()
            send_job(
                account,
                {
                    "recipients": sender,
                    "cc": "",
                    "bcc": "",
                    "subject": reply_subject if reply_subject.lower().startswith("re:") else "Re: " + reply_subject,
                    "body": body,
                    "attachments": application_files,
                    "is_html": 0,
                    "outbound_id": outbound,
                    "auto_submitted": True,
                    "_reply_pipeline_audit_id": decision.get('reply_pipeline',{}).get('audit_id'),
                    "reply_to_id": message_id if MESSAGE_ID_PATTERN.fullmatch(message_id) else "",
                    "references_header": " ".join(dict.fromkeys(
                        MESSAGE_ID_PATTERN.findall(f"{key} {parent} {wire_references} {message_id}")
                    )),
                    "_before_data": mark_submitting,
                },
            )
            status, error = "replied", ""
        elif active and not allowed:
            db.commit()
            status, error = "retrying", "自动回复暂时关闭，开启后继续处理"
            next_at = (datetime.now(timezone.utc) + timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M:%S")
        else:
            db.commit()
    except ReplyOutsideHours as exc:
        db.rollback()
        status,error,next_at='retrying','等待下一个加州工作时段',exc.due.strftime('%Y-%m-%d %H:%M:%S')
    except RentFlowHandoff as exc:
        status, error = "handoff", str(exc)[:400]
    except DeliveryUncertain as exc:
        status, error = "uncertain", str(exc)[:400]
    except Exception as exc:
        # SMTP、模型、解码等异常都转为可观察状态，避免线程退出后会话永久 processing。
        db.rollback()
        status, error = "failed", str(exc)[:400]
        max_retries = max(0, int(app.config.get("MAIL_MAX_RETRIES", 3)))
        from .mail_auth import SenderAuthenticationPending
        if isinstance(exc,SenderAuthenticationPending):
            status='retrying';next_at=(datetime.now(timezone.utc)+timedelta(minutes=30)).strftime('%Y-%m-%d %H:%M:%S')
        elif (retries < max_retries and isinstance(exc, (OSError, RuntimeError))
                and not isinstance(exc, (LLMConfigurationError, PermanentDeliveryError))):
            retries += 1
            status = "retrying"
            delay = max(1, int(app.config.get("MAIL_RETRY_BACKOFF_SECONDS", 10))) * retries
            delay=max(delay,getattr(exc,'retry_after',None) or 0)
            next_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        elif mail_attempt:
            slow_error=exc
        else:
            from .rental_autonomy import enabled as autonomous
            from .rentflow_agent.llm_client import LLMTemporaryError
            if autonomous() and isinstance(exc,(LLMTemporaryError,httpx.TransportError)) and 'CERTIFICATE_VERIFY_FAILED' not in str(exc):
                slow_model_error=exc
    success = status == "replied"
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    begin_write(db)
    active_owner=db.execute('SELECT owner FROM send_limits WHERE account_id=?',(aid,)).fetchone()
    if not active_owner or active_owner['owner']!=owner:
        db.rollback();return 1
    if success:db.execute("UPDATE auto_reply_messages SET delivery_stage='accepted' WHERE account_id=? AND message_id=?",args)
    if slow_model_error is not None:
        from random import SystemRandom
        delay=max(SystemRandom().randint(1800,3600),getattr(slow_model_error,'retry_after',None) or 0)
        due=datetime.now(timezone.utc)+timedelta(seconds=delay)
        status='retrying';retries+=1;next_at=due.strftime('%Y-%m-%d %H:%M:%S')
        error='模型或接口链路暂时故障，系统将在30～60分钟后自动继续；'+str(slow_model_error)[:250]
        if delay>3600:error='模型或接口链路暂时故障，系统将按服务端等待时间自动继续；'+str(slow_model_error)[:250]
        from .rental_workflow import task
        task(db,f'model_retry:{aid}:{message_id}','model_retry',root=f'mail:{aid}:{key}',account=aid,recipient=peer,thread=key,due=due,note=error)
        db.execute("UPDATE rental_tasks SET status='open',due_at=?,note=?,attempts=attempts+1 WHERE task_key=?",(next_at,error,f'model_retry:{aid}:{message_id}'))
    if slow_error is not None:
        from .mail_problems import schedule
        source=db.execute('SELECT id FROM auto_reply_messages WHERE account_id=? AND message_id=?',args).fetchone()
        slow=schedule(app,db,'reply',source['id'],slow_error)
        if slow:
            next_at,error=slow;status='retrying';retries+=1
    if status!='retrying':
        from .mail_problems import finish as finish_problem
        source=db.execute('SELECT id FROM auto_reply_messages WHERE account_id=? AND message_id=?',args).fetchone()
        finish_problem(db,'reply',source['id'])
        db.execute("UPDATE rental_tasks SET status=?,note=? WHERE task_key=?",('done' if success else 'blocked','模型处理完成' if success else error,f'model_retry:{aid}:{message_id}'))
    finish(db, aid, owner, success or status == "uncertain")
    db.execute(
        """UPDATE auto_reply_messages SET status=?,error_message=?,retry_count=?,next_retry_at=?,
        replied_at=?,outbound_id=?,failed_at=? WHERE account_id=? AND message_id=?""",
        (
            status,
            error,
            retries,
            next_at,
            stamp if success else None,
            outbound if success or status == "uncertain" else "",
            stamp if status in ("failed", "uncertain") else "",
            *args,
        ),
    )
    from .reply_memory import safe_remember_reply
    remembered=db.execute('SELECT id FROM auto_reply_messages WHERE account_id=? AND message_id=?',args).fetchone()
    if remembered: safe_remember_reply(app,db,remembered['id'])
    if status != "retrying":
        next_state = "handoff"
        if success or status == "failed" or (no_reply and status == "ignored"):
            next_state = "completed" if completed else "waiting_customer"
        if (success and decision.get('handoff_after_send')) or (no_reply and decision.get('stop_contact')):
            next_state = 'handoff'
        db.execute(
            """UPDATE auto_reply_threads SET
            state=CASE WHEN state IN ('paused','handoff') THEN state ELSE ? END,
            manual_handoff=CASE WHEN ? THEN 1 ELSE manual_handoff END,
            pending_id='',expected_id=?,reply_count=reply_count+?,
            last_replied_at=COALESCE(?,last_replied_at),updated_at=CURRENT_TIMESTAMP
            WHERE account_id=? AND thread_key=? AND pending_id=?""",
            (
                next_state,
                bool(decision.get('human_control')),
                outbound if success else parent,
                int(success),
                stamp if success else None,
                aid,
                key,
                message_id,
            ),
        )
    if success or (no_reply and decision.get('stop_contact')):
        from .rental_application import delivered
        delivered(db, aid, key, message_key=message_id)
        if success and application_enabled(app.config):
            from .rental_workflow import after_sent
            after_sent(app,db,aid,key,peer)
    if success:
        from .rental_fulfillment import record_documents_delivered
        record_documents_delivered(db,aid,key,message_id,decision.get('application_documents',[]))
        enqueue_event(db, "auto_reply.sent", {"account_id": aid, "thread_key": key,
                                                "message_id": message_id, "recipient": sender})
    elif status in ("failed", "uncertain", "handoff"):
        enqueue_event(db, "auto_reply.failed", {"account_id": aid, "thread_key": key,
                                                  "message_id": message_id, "status": status})
    db.commit()
    return 1


def _retry_due_messages(app, account):
    """超时投递交人工核对，到期重试从数据库恢复上下文。"""
    db = get_db()
    stale = (
        datetime.now(timezone.utc)
        - timedelta(seconds=app.config.get("AUTO_REPLY_CLAIM_TIMEOUT_SECONDS", 600))
    ).strftime("%Y-%m-%d %H:%M:%S")
    begin_write(db)
    from .model_recovery import recover_failed_replies
    recover_failed_replies(app, db, account['id'], RESUMED_REPLY)
    db.execute("""UPDATE auto_reply_messages SET status='retrying',next_retry_at=CURRENT_TIMESTAMP,
        error_message='发送前处理中断，按原消息自动恢复' WHERE account_id=? AND status='processing'
        AND delivery_stage IN ('preparing','prepared','connecting') AND received_at<?""",(account['id'],stale))
    db.execute(
        """UPDATE auto_reply_threads SET state='handoff' WHERE account_id=? AND state='processing'
        AND pending_id IN (SELECT message_id FROM auto_reply_messages WHERE account_id=?
        AND status='processing' AND received_at<?)""",
        (account["id"], account["id"], stale),
    )
    db.execute(
        """UPDATE auto_reply_messages SET status='uncertain',failed_at=CURRENT_TIMESTAMP,
        error_message='处理超时，请人工核对' WHERE account_id=? AND status='processing' AND received_at<?""",
        (account["id"], stale),
    )
    rows = db.execute(
        """SELECT message_id FROM auto_reply_messages WHERE account_id=? AND status='retrying'
        AND (next_retry_at IS NULL OR next_retry_at<=CURRENT_TIMESTAMP
             OR error_message='等待换收件人的发送间隔') ORDER BY next_retry_at,id LIMIT 50""",
        (account["id"],),
    ).fetchall()
    db.commit()
    return sum(_handle_message(app, account, None, row["message_id"]) for row in rows)


def _claim_poll_slot(app, account):
    """按邮箱服务商限制领取收件轮询时段，避免 163 登录过于频繁。"""
    database = get_db()
    now = datetime.now(timezone.utc)
    now_text = now.strftime("%Y-%m-%d %H:%M:%S")
    # 网易明确要求 POP3 检测间隔至少数分钟；其他邮箱使用应用配置间隔。
    interval = (
        300
        if account["smtp_host"] == "smtp.163.com"
        else max(5, int(app.config.get("AUTO_REPLY_POLL_INTERVAL_SECONDS", 10)))
    )
    next_text = (now + timedelta(seconds=interval)).strftime("%Y-%m-%d %H:%M:%S")
    begin_write(database)
    row = database.execute(
        "SELECT next_poll_at FROM auto_reply_poll_state WHERE account_id=?",
        (account["id"],),
    ).fetchone()
    if row and row["next_poll_at"] > now_text:
        database.commit()
        return False
    database.execute(
        """INSERT INTO auto_reply_poll_state(account_id,next_poll_at) VALUES(?,?)
           ON CONFLICT(account_id) DO UPDATE SET next_poll_at=excluded.next_poll_at""",
        (account["id"], next_text),
    )
    database.commit()
    return True


def open_imap_connection(app, account, timeout=20, allow_fallback=True):
    """Open an encrypted IMAP connection using the saved account settings."""
    from .operating_mode import require_remote
    require_remote('连接真实IMAP服务器',app)
    host = _imap_host(app, account)
    if not host:
        raise ValueError("请配置 IMAP 服务器")
    account_keys = account.keys() if hasattr(account, "keys") else ()
    imap_security = (account["imap_security"] if "imap_security" in account_keys else "") or app.config.get(
        "IMAP_SECURITY", "ssl"
    )
    imap_port = int(
        (account["imap_port"] if "imap_port" in account_keys else 0) or app.config.get("IMAP_PORT", 993)
    )
    modes = [(imap_security, imap_port)]
    alternate = ("starttls", 143) if imap_security == "ssl" else ("ssl", 993)
    if allow_fallback and alternate not in modes:
        modes.append(alternate)
    client = None
    connection_errors = []
    for mode, port in modes:
        candidate = None
        try:
            if mode == "starttls":
                candidate = imaplib.IMAP4(host, port, timeout=timeout)
                candidate.starttls(ssl_context=ssl.create_default_context())
            else:
                candidate = imaplib.IMAP4_SSL(
                    host, port, timeout=timeout, ssl_context=ssl.create_default_context()
                )
            client = candidate
            break
        except (imaplib.IMAP4.error, OSError, ssl.SSLError) as exc:
            if candidate is not None:
                with suppress(imaplib.IMAP4.error, OSError):
                    candidate.shutdown()
            connection_errors.append(f"{mode}/{port}: {exc}")
    if client is None:
        raise RuntimeError("IMAP 连接失败；" + "；".join(connection_errors))
    return client


def poll_account(app, account):
    """读取一个发件邮箱的新邮件并按规则自动回复。"""
    host = _imap_host(app, account)
    client = open_imap_connection(app, account)
    processed = 0
    try:
        client.login(account["username"], decrypt_secret(account["encrypted_password"]))
        select_status, select_data = client.select("INBOX", readonly=True)
        if select_status != "OK":
            detail = select_data[0].decode("utf-8", "replace") if select_data else "未知错误"
            raise RuntimeError(f"IMAP 收件箱无法打开：{detail}")
        # Use unread mail on first connection, then track newly arrived UIDs regardless of read status.
        def mailbox_number(name):
            values = client.response(name)[1]
            return int(values[-1]) if values and values[-1] and values[-1].isdigit() else None

        validity, next_uid = mailbox_number("UIDVALIDITY"), mailbox_number("UIDNEXT")
        db = get_db()
        cursor_key = f"imap_cursor:{account['id']}:{host}"
        cursor = db.execute("SELECT value FROM settings WHERE key=?", (cursor_key,)).fetchone()
        previous = cursor["value"] if cursor else None
        db.commit()
        prefix = f"{validity}:"
        cursor_uid = int(previous[len(prefix):]) if validity and previous and previous.startswith(prefix) else None
        if cursor_uid is not None and next_uid is not None and cursor_uid >= next_uid:
            return 0
        initial=cursor_uid is None
        recovery_key=f'imap_recovery_high:{account["id"]}:{host}'
        recovery=db.execute('SELECT value FROM settings WHERE key=?',(recovery_key,)).fetchone()
        recovery_high=int(recovery['value'][len(prefix):]) if recovery and recovery['value'].startswith(prefix) and recovery['value'][len(prefix):].isdigit() else None
        if initial and validity and next_uid:
            recovery_high=next_uid
            db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)',(recovery_key,f'{validity}:{next_uid}'))
        db.commit()
        cutoff=(datetime.now(timezone.utc)-timedelta(days=app.config.get('MAIL_RECOVERY_DAYS',14))).strftime('%d-%b-%Y')
        criteria = ("UID", f"{cursor_uid}:*") if cursor_uid is not None else ('SINCE',cutoff)
        status, data = client.uid("SEARCH", None, *criteria)
        if status != "OK":
            raise RuntimeError("IMAP 查询未读邮件失败")
        numbers=sorted({int(n) for n in (data[0] or b'').split() if n.isdigit() and (cursor_uid is None or int(n)>=cursor_uid)})
        batch=numbers[:100]
        for number in batch:
            message_number=str(number).encode()
            if cursor_uid is not None and int(message_number) < cursor_uid:
                continue
            limit=app.config.get('MAIL_MAX_RAW_BYTES',32*1024**2)
            status, fetched = client.uid("FETCH", message_number, f"(BODY.PEEK[]<0.{limit+1}>)")
            if status != "OK":
                raise RuntimeError("IMAP 获取邮件失败")
            raw = next((item[1] for item in fetched if isinstance(item, tuple)), None)
            if not raw:
                raise RuntimeError('IMAP未返回完整内容，保留游标等待重试')
            if len(raw)>limit:
                db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)',(f'mail_ingest_issue:{account["id"]}:{validity}:{number}','原始邮件超过上限，已隔离；其他联系人继续处理'))
                db.commit();continue
            message = email.message_from_bytes(raw)
            from .mail_ingest import linked_recovery,check_shape
            try:check_shape(message)
            except ValueError:
                db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)',(f'mail_ingest_issue:{account["id"]}:{validity}:{number}','MIME结构超限，已隔离'))
                db.commit();continue
            if (initial or (recovery_high is not None and number<recovery_high)) and not linked_recovery(db,account['id'],message):continue
            message_id = message.get("Message-ID", "").strip() or _stable_message_id(raw, "imap")
            processed += _handle_message(app, account, raw, message_id)
            # BODY.PEEK 不改变人工收件箱的未读状态；去重由数据库负责。
        if validity and next_uid:
            begin_write(db)
            current = db.execute("SELECT value FROM settings WHERE key=?", (cursor_key,)).fetchone()
            if (current["value"] if current else None) == previous:
                db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                           (cursor_key, f"{validity}:{batch[-1]+1 if len(numbers)>len(batch) else next_uid}"))
            db.commit()
        return processed
    finally:
        try:
            client.logout()
        except Exception:
            client.shutdown()


def poll_pop3_account(app, account):
    """在 IMAP 不可用时，依次尝试 POP3 SSL 和 STARTTLS。"""
    from .operating_mode import require_remote
    require_remote('连接真实POP3服务器',app)
    host = {"smtp.163.com": "pop.163.com", "smtp.qq.com": "pop.qq.com"}.get(account["smtp_host"])
    if not host:
        return 0
    errors = []
    for mode in ("ssl", "starttls"):
        client = None
        try:
            # DNS 在部分网络中会短暂返回 11001，连接前做有限重试。
            for dns_attempt in range(3):
                try:
                    socket.getaddrinfo(host, 995 if mode == "ssl" else 110, type=socket.SOCK_STREAM)
                    break
                except socket.gaierror:
                    if dns_attempt == 2:
                        raise
                    time.sleep(1 + dns_attempt)
            client = (
                poplib.POP3_SSL(host, 995, timeout=20)
                if mode == "ssl"
                else poplib.POP3(host, 110, timeout=20)
            )
            if mode == "starttls":
                client.stls()
            client.user(account["username"])
            client.pass_(decrypt_secret(account["encrypted_password"]))
            processed = 0
            for item in client.uidl()[1]:
                number, uid = item.decode().split()[:2]
                limit=app.config.get('MAIL_MAX_RAW_BYTES',32*1024**2)
                listing=client.list(int(number))[1].split()
                if len(listing)<3 or not listing[-1].isdigit():raise RuntimeError('POP3未提供有效大小，保留原邮件等待重试')
                if int(listing[-1])>limit:
                    get_db().execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)',(f'mail_ingest_issue:{account["id"]}:pop3:{uid}','原始邮件超过上限，已隔离'))
                    get_db().commit();continue
                raw = b"\n".join(client.retr(int(number))[1])
                if len(raw)>limit:raise RuntimeError('POP3返回内容超过声明上限')
                header_id = email.message_from_bytes(raw).get("Message-ID", "").strip()
                processed += _handle_message(
                    app, account, raw, header_id or _stable_message_id(raw, "pop3", uid)
                )
            return processed
        except Exception as exc:
            # 登录被限流或凭据被拒绝时，换端口再次登录只会加重限制。
            if isinstance(exc, poplib.error_proto):
                detail = exc.args[0] if exc.args else str(exc)
                if isinstance(detail, bytes):
                    detail = detail.decode("gb18030", "replace")
                raise RuntimeError(f"POP3 服务拒绝请求：{detail}") from exc
            errors.append(f"{mode}: {exc}")
        finally:
            if client is not None:
                try:
                    client.quit()
                except Exception:
                    pass
    raise RuntimeError("；".join(errors))


def _retry_account_replies(app, account):
    """Run due reply retries in their own pass so slow IMAP polling cannot delay them."""
    with app.context():
        try:
            return _retry_due_messages(app, account)
        except Exception as exc:
            get_db().rollback()
            app.logger.warning("自动回复到期重试暂时失败，账号 ID=%s：%s", account["id"], exc)
            return 0


def _poll_one_account(app, account):
    """在线程中独立轮询一个账号，保证数据库连接和 执行上下文不共享。"""
    with app.context():
        database = get_db()
        try:
            if not _claim_poll_slot(app, account):
                return 0
            total = 0
            if account["smtp_host"] == "smtp.163.com":
                total += poll_pop3_account(app, account)
            else:
                try:
                    total += poll_account(app, account)
                except (imaplib.IMAP4.error, OSError):
                    if account["smtp_host"] != "smtp.qq.com":
                        raise
                    total += poll_pop3_account(app, account)
            database.execute(
                "UPDATE auto_reply_poll_state SET last_error_at='' WHERE account_id=?", (account["id"],)
            )
            database.commit()
            return total
        except Exception as exc:
            database.rollback()
            app.logger.warning("邮箱轮询暂时失败，账号 ID=%s，将在下一轮重试：%s", account["id"], exc)
            database.execute(
                "UPDATE auto_reply_poll_state SET last_error_at=CURRENT_TIMESTAMP WHERE account_id=?",
                (account["id"],),
            )
            from .daily_outreach import event
            from .operation_logs import redact
            event(database,'mailbox.poll_failed',{'reason':redact(type(exc).__name__+': '+str(exc)),'account_id':account['id']})
            database.commit()
            return 0


def poll_all_accounts(app):
    """并行轮询所有已配置发件邮箱的未读回复。"""
    from .operating_mode import local_only
    if local_only(app):return 0
    with app.context():
        db = get_db()
        if is_enabled(app):
            accounts = db.execute("SELECT * FROM mail_accounts ORDER BY id").fetchall()
        else:
            accounts = db.execute(
                """SELECT a.* FROM mail_accounts a WHERE EXISTS (
                   SELECT 1 FROM auto_reply_threads t WHERE t.account_id=a.id AND t.external_case_id<>''
                   ) ORDER BY a.id"""
            ).fetchall()
    if not accounts:
        return 0
    concurrency = max(
        1,
        min(
            len(accounts),
            int(app.config.get("AUTO_REPLY_POLL_CONCURRENCY", app.config.get("MAIL_SEND_CONCURRENCY", 4))),
        ),
    )
    # Retries first: due replies must not wait behind slow mailbox polling.
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="mail-retry") as executor:
        total = sum(executor.map(lambda account: _retry_account_replies(app, account), accounts))
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="mail-poll") as executor:
        total += sum(executor.map(lambda account: _poll_one_account(app, account), accounts))
    return total
