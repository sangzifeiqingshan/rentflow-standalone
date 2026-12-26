"""Durable slow retry metadata; delivery is claimed by the existing mail workers."""
import random
import smtplib
import ssl
from datetime import datetime,timedelta,timezone


def temporary_delivery_failure(error):
    # Only positive transport/server evidence qualifies; programming and model
    # errors never become an indefinitely recurring mail task.
    from .mailer import DeliveryUncertain,PermanentDeliveryError,MailValidationError
    if isinstance(error,(DeliveryUncertain,PermanentDeliveryError,MailValidationError)):return False
    seen=set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error,(DeliveryUncertain,PermanentDeliveryError,MailValidationError)):return False
        if isinstance(error,(ssl.SSLCertVerificationError,smtplib.SMTPNotSupportedError)):return False
        if isinstance(error,smtplib.SMTPResponseException):return 400<=error.smtp_code<500
        if isinstance(error,smtplib.SMTPRecipientsRefused):
            return bool(error.recipients) and all(400<=code<500 for code,_ in error.recipients.values())
        if isinstance(error,(ConnectionError,TimeoutError,smtplib.SMTPServerDisconnected)):return True
        if isinstance(error,OSError) and not isinstance(error,(FileNotFoundError,PermissionError)):return True
        error=error.__cause__
    return False


def schedule(app,db,kind,source_id,error):
    if not app.config.get('MAIL_PROBLEM_RETRY_ENABLED',True) or not temporary_delivery_failure(error):return None
    delay=random.SystemRandom().randint(1800,3600)
    due=(datetime.now(timezone.utc)+timedelta(seconds=delay)).strftime('%Y-%m-%d %H:%M:%S')
    note='临时网络或邮件服务器故障，已进入问题队列，30～60分钟后重试：'+str(error).replace('\n',' ')[:350]
    db.execute('''INSERT INTO mail_problem_queue(kind,source_id,next_retry_at,last_error)
        VALUES(?,?,?,?) ON CONFLICT(kind,source_id) DO UPDATE SET status='pending',
        next_retry_at=excluded.next_retry_at,last_error=excluded.last_error,
        slow_attempts=mail_problem_queue.slow_attempts+1,updated_at=CURRENT_TIMESTAMP''',(kind,source_id,due,note))
    return due,note


def finish(db,kind,source_id):
    db.execute("UPDATE mail_problem_queue SET status='finished',updated_at=CURRENT_TIMESTAMP WHERE kind=? AND source_id=? AND status='pending'",(kind,source_id))


def pending(db):
    # Original rows remain the authority for cancellation, handoff and recovery.
    return [dict(r) for r in db.execute('''SELECT p.* FROM mail_problem_queue p
        LEFT JOIN mail_jobs j ON p.kind='job' AND j.id=p.source_id
        LEFT JOIN auto_reply_messages m ON p.kind='reply' AND m.id=p.source_id
        LEFT JOIN auto_reply_threads t ON t.account_id=m.account_id AND t.thread_key=m.thread_key
        WHERE p.status='pending' AND ((p.kind='job' AND j.status IN ('queued','sending')
            AND (j.external_thread_key='' OR EXISTS (SELECT 1 FROM auto_reply_threads jt
                WHERE jt.account_id=j.account_id AND jt.thread_key=j.external_thread_key AND jt.state NOT IN ('paused','handoff'))))
        OR (p.kind='reply' AND m.status IN ('retrying','processing') AND COALESCE(t.manual_handoff,0)=0
            AND COALESCE(t.state,'') NOT IN ('paused','handoff')))
        ORDER BY p.next_retry_at,p.id LIMIT 200''')]
