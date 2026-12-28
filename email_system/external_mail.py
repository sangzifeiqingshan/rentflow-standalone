"""Persistence for mail handed to an external conversation owner."""

import hashlib
import re

from .events import enqueue_event

MAX_INBOUND_ATTACHMENTS_BYTES = 32 * 1024 * 1024
MAX_OUTBOUND_ATTACHMENTS_BYTES = 18 * 1024 * 1024
MAX_ATTACHMENTS = 30
MESSAGE_ID_PATTERN = re.compile(r"<[^<>\s]+@[^<>\s]+>")
THREAD_TOKEN_PATTERN = re.compile(r"\[MP-([1-7][0-9a-f]{0,15}|[89a-f][0-9a-f]{0,14})-([0-9a-f]{16})\]", re.I)


def thread_token(job_id, outbound_id):
    """Create the opaque part of an inquiry's subject reference."""
    digest = hashlib.sha256(outbound_id.encode()).hexdigest()[:16]
    return f"[MP-{job_id:x}-{digest}]"


def store_inbound(db, thread, message, message_id, sender, subject, body):
    """Save a matched reply and publish its durable reference in the same transaction."""
    aid, key = thread["account_id"], thread["thread_key"]
    references = list(dict.fromkeys(MESSAGE_ID_PATTERN.findall(
        f"{message.get('References', '')} {message.get('In-Reply-To', '')}"
    )))[-20:]
    inbound = db.execute(
        """INSERT INTO external_inbound(account_id,thread_key,message_id,sender,subject,body,references_header)
           VALUES(?,?,?,?,?,?,?) RETURNING id""",
        (aid, key, message_id, sender, subject, body, " ".join(references)),
    ).fetchone()["id"]
    from .mail_auth import record
    record(db,inbound,message)
    available = MAX_INBOUND_ATTACHMENTS_BYTES
    count = omitted = 0
    for part in message.walk():
        filename = part.get_filename()
        if not filename and part.get_content_disposition() != "attachment":
            continue
        if part.is_multipart() or count >= MAX_ATTACHMENTS:
            omitted += 1
            continue
        content = part.get_payload(decode=True) or b""
        size = len(content)
        data = content if size <= available else None
        store_attachment(db, inbound, filename or "attachment", part.get_content_type(),
                         size, data, "received")
        count += 1
        if data is not None:
            available -= size
    db.execute(
        "UPDATE auto_reply_threads SET last_inbound_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE account_id=? AND thread_key=?",
        (aid, key),
    )
    if omitted:
        db.execute("UPDATE external_inbound SET omitted_attachments=? WHERE id=?", (omitted, inbound))
    enqueue_event(db, "customer.replied", {
        "account_id": aid, "thread_key": key, "message_id": message_id, "sender": sender,
        "external_case_id": thread["external_case_id"], "received_message_id": inbound,
        "attachment_count": count, "omitted_attachments": omitted,
    })
    from .rental_requirements import enabled
    if enabled():
        db.execute("UPDATE mail_jobs SET status='cancelled',error_message='已有新来信，待发跟进已作废' WHERE status='queued' AND id IN (SELECT job_id FROM rental_tasks WHERE account_id=? AND thread_key=? AND kind IN ('no_reply','return_question') AND status IN ('open','queued','blocked'))",(aid,key))
        db.execute("UPDATE rental_tasks SET status='superseded',note='已有新来信，先处理原文；本待发跟进已作废',updated_at=CURRENT_TIMESTAMP WHERE account_id=? AND thread_key=? AND kind IN ('no_reply','return_question') AND status IN ('open','queued','blocked')",(aid,key))
        from .landlord_knowledge import archive_inbound
        archive_inbound(db,inbound)
        from .rental_workflow import note_manual_inbound
        note_manual_inbound(db,thread,message_id,inbound)
    return inbound


def store_attachment(db, inbound, filename, content_type, size, data, direction):
    """Store attachment bytes and expose only a safe filename and normalized MIME type."""
    filename = re.sub(r"[\x00-\x1f\x7f]", "", str(filename)).replace("\\", "/").rsplit("/", 1)[-1]
    filename = filename[:200] or "attachment"
    media = (content_type or "").lower()
    if not re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", media):
        media = "application/octet-stream"
    return db.execute(
        """INSERT INTO external_attachments(inbound_id,filename,content_type,size_bytes,data,direction)
           VALUES(?,?,?,?,?,?) RETURNING id""",
        (inbound, filename, media, size, data, direction),
    ).fetchone()["id"]


def enqueue_thread_reply(db, row, body, is_html=False, attachments=()):
    """Queue a reply using the original mailbox and incoming message's headers."""
    thread_key = row["thread_key"]
    parent = row["message_id"] if MESSAGE_ID_PATTERN.fullmatch(row["message_id"]) else thread_key
    references = " ".join(dict.fromkeys([thread_key, *row["references_header"].split(), parent]))
    topic = " ".join(row["subject"].splitlines())
    subject = topic if re.match(r"^(?:re|回复|答复)\s*[:：]", topic, re.I) else f"Re: {topic}"
    job_id = db.execute(
        """INSERT INTO mail_jobs(account_id,recipients,subject,body,is_html,scheduled_at,
           external_case_id,external_thread_key,reply_to_id,references_header,knowledge_required)
           VALUES(?,?,?,?,?,CURRENT_TIMESTAMP,?,?,?,?,0) RETURNING id""",
        (row["account_id"], row["sender"], subject, body, int(is_html),
         row["external_case_id"], thread_key, parent, references),
    ).fetchone()["id"]
    for attachment_id in attachments:
        db.execute("INSERT INTO mail_job_attachments(job_id,attachment_id) VALUES(?,?)", (job_id, attachment_id))
    db.execute("UPDATE external_inbound SET reply_job_id=? WHERE id=?", (str(job_id), row["id"]))
    return job_id
