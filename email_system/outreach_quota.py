"""Durable lifetime cap for manual campaigns and automatic opening inquiries."""

import re
from email.utils import getaddresses

LIMIT = 20
CAP_MESSAGE = "该收件人已达到首封群发累计20封上限（含在途预留），自动回复不计入"


def is_outreach(job):
    """Exclude thread replies and other mail interfaces from the campaign cap."""
    return not job["external_thread_key"] and bool(job["campaign_send"] or job["scheduled_inquiry"])


def recipients(job):
    """Normalize recipient identities for persistent cross-account counting."""
    return {address.strip().casefold() for _, address in getaddresses(
        [job[field] for field in ("recipients", "cc", "bcc") if job[field] and job[field].strip()]) if address.strip()}


def used(database, recipient):
    """Count accepted, uncertain and reserved deliveries, independently of UI history."""
    return database.execute(
        """SELECT COUNT(*) AS n FROM outreach_deliveries WHERE recipient=?
           AND state IN ('reserved','sent','uncertain')""", (recipient.strip().casefold(),),
    ).fetchone()["n"]


def eligible(database, job):
    """Check every destination inside the worker's atomic claim transaction."""
    if not is_outreach(job):
        return True
    for address in recipients(job):
        prior = database.execute("SELECT state FROM outreach_deliveries WHERE job_id=? AND recipient=?",
                                 (job["id"], address)).fetchone()
        if prior and prior["state"] in ("sent", "uncertain"):
            reason = "该任务已有成功或待确认的投递记录，已停止重复发送"
        elif not (prior and prior["state"] == "reserved") and used(database, address) >= LIMIT:
            reason = CAP_MESSAGE
        else:
            continue
        database.execute("UPDATE mail_jobs SET status='cancelled',error_message=? WHERE id=? AND status='queued'",
                         (reason, job["id"]))
        return False
    return True


def reserve_outreach(database, job):
    """Reserve one lifetime slot after the sender quota succeeds, in the same transaction."""
    if is_outreach(job):
        for address in recipients(job):
            database.execute(
                """INSERT INTO outreach_deliveries(job_id,recipient,state) VALUES(?,?,'reserved')
                   ON CONFLICT(job_id,recipient) DO UPDATE SET state='reserved'""", (job["id"], address),
            )


def finish_outreach(database, job, success=False, uncertain=False):
    """Refund explicit failures; retain slots when SMTP may already have accepted mail."""
    if is_outreach(job):
        state = "sent" if success else "uncertain" if uncertain else "released"
        database.execute("UPDATE outreach_deliveries SET state=? WHERE job_id=? AND state='reserved'",
                         (state, job["id"]))


def migrate_history(database):
    """Backfill old UI campaign batches and automatic openings once, without sending mail."""
    if database.execute("SELECT 1 FROM settings WHERE key='outreach_quota_v1'").fetchone():
        return
    rows = database.execute("SELECT * FROM mail_jobs WHERE external_thread_key=''").fetchall()
    for job in rows:
        # The UI used token_hex(8) for its batch IDs before campaign_send existed.
        if job["knowledge_snapshot"] and re.fullmatch(r"[0-9a-f]{16}", job["batch_id"] or ""):
            database.execute("UPDATE mail_jobs SET campaign_send=1 WHERE id=?", (job["id"],))
            job = dict(job, campaign_send=1)
        if not is_outreach(job):
            continue
        state = "sent" if job["status"] == "sent" else "reserved" if job["status"] == "sending" else ""
        if job["status"] == "failed" and any(text in (job["error_message"] or "")
                                             for text in ("待确认", "部分提交")):
            state = "uncertain"
        if state:
            for address in recipients(job):
                database.execute("""INSERT INTO outreach_deliveries(job_id,recipient,state) VALUES(?,?,?)
                                    ON CONFLICT(job_id,recipient) DO NOTHING""", (job["id"], address, state))
    database.execute("INSERT INTO settings(key,value) VALUES('outreach_quota_v1','1')")
