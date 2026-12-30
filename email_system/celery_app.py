"""Celery entrypoint for Redis-backed mail delivery."""

from celery import Celery
from celery.signals import beat_init
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from . import create_app
from .worker import process_one
from .auto_reply import poll_all_accounts
from .events import deliver_batch
from .db import get_db
from .rentflow import process_one as process_rentflow_case
from .rentflow_agent.finance import start_listener as start_finance_listener
from .rentflow_progress_sync import sync_progress as sync_rentflow_progress
from .scheduled_inquiry import enqueue_scheduled_inquiries
from .inbox_export import process_export
from .inbox_sync import scan_mailboxes, extract_one_reply


runtime = create_app({"START_WORKER": False, "QUEUE_BACKEND": "celery"})
celery = Celery("mailpilot", broker=runtime.config["REDIS_URL"], backend=runtime.config["REDIS_URL"])
if runtime.config.get('OUTREACH_DAILY_LIMIT_ENABLED'):
    celery.conf.task_routes={'email_system.celery_app.dispatch_due_jobs':{'queue':'mail_send'}}
celery.conf.update(
    timezone=runtime.config["APP_TIMEZONE"],
    beat_schedule={
        "inspect-mail-resources": {
            "task":"email_system.celery_app.inspect_mail_resources",
            "schedule":15.0,"options":{"expires":15},
        },
        "sync-board-inbox": {
            "task": "email_system.celery_app.sync_board_inbox",
            "schedule": 5.0,
            "options": {"expires": 5},
        },
        "extract-board-replies": {
            "task": "email_system.celery_app.extract_board_replies",
            "schedule": 3.0,
            "options": {"expires": 3},
        },
        "process-inbox-exports": {
            "task": "email_system.celery_app.process_inbox_exports",
            "schedule": 5.0,
            "options": {"expires": 5},
        },
        "schedule-opening-inquiries": {
            "task": "email_system.celery_app.schedule_opening_inquiries",
            "schedule": 60.0,
            "options": {"expires": 60},
        },
        "dispatch-due-mail-jobs": {
            "task": "email_system.celery_app.dispatch_due_jobs",
            "schedule": 3.0,
            "options": {"expires": 3},
        },
        "poll-auto-replies": {
            "task": "email_system.celery_app.poll_auto_replies",
            "schedule": runtime.config["AUTO_REPLY_POLL_INTERVAL_SECONDS"],
            "options": {"expires": runtime.config["AUTO_REPLY_POLL_INTERVAL_SECONDS"]},
        },
        "dispatch-webhook-events": {
            "task": "email_system.celery_app.dispatch_webhook_events",
            "schedule": 5.0,
        },
        "process-rentflow-case": {
            "task": "email_system.celery_app.process_rentflow",
            "schedule": 5.0,
            "options": {"expires": 5},
        },
        "sync-rentflow-progress": {
            "task": "email_system.celery_app.sync_rentflow_progress",
            "schedule": 30.0,
            "options": {"expires": 30},
        },
    },
)


@celery.task(name="email_system.celery_app.sync_board_inbox")
def sync_board_inbox():
    """Synchronize new headers even while automatic replies are disabled."""
    return scan_mailboxes(runtime)


@celery.task(name='email_system.celery_app.inspect_mail_resources')
def inspect_mail_resources():
    from .reply_resources import process_one
    return process_one(runtime)


@celery.task(name='email_system.celery_app.local_probe')
def local_probe(marker):
    """Non-mail acceptance probe, available only in explicit local/recovery mode."""
    import os
    import re
    from .operating_mode import local_only
    if not local_only(runtime) or not isinstance(marker,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',marker):
        raise ValueError('Local probe requires an isolated operating mode and valid marker')
    with runtime.context():
        db=get_db()
        db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING',
                   ('p2-probe:'+marker,datetime.now(timezone.utc).isoformat()));db.commit()
    return {'marker':marker,'worker_pid':os.getpid(),'mail_sent':False}


@celery.task(name="email_system.celery_app.extract_board_replies")
def extract_board_replies():
    """Extract one pending reply and its supported attachments without sending mail."""
    return extract_one_reply(runtime)


@celery.task(name="email_system.celery_app.process_inbox_exports")
def process_inbox_exports():
    """Advance one durable page of the all-mailbox export."""
    return process_export(runtime)


@celery.task(name="email_system.celery_app.schedule_opening_inquiries")
def schedule_opening_inquiries():
    """Queue new knowledge-base inquiries for each recipient's working window."""
    from .rental_workflow import tick,process_candidates
    tick(runtime)
    process_candidates(runtime)
    return enqueue_scheduled_inquiries(runtime)


@beat_init.connect
def start_rentflow_feishu(**_kwargs):
    """Only the scheduler opens the Feishu event connection in the Celery deployment."""
    start_finance_listener(runtime)


@celery.task(name="email_system.celery_app.dispatch_due_jobs",bind=True)
def dispatch_due_jobs(self):
    """并发处理到期邮件；SQLite 原子领取机制防止重复发送。"""
    processed = 0
    if (runtime.config.get('OUTREACH_DAILY_LIMIT_ENABLED') and not self.request.called_directly
            and self.request.delivery_info.get('routing_key')!='mail_send'):
        # Old broker ticks are disposable: durable mail jobs stay in PostgreSQL.
        return 0
    # A paused campaign with 40k queued rows must not consume the worker pool
    # repeatedly scanning an ineligible queue while recovery waits behind it.
    with runtime.context():
        database=get_db()
        from .launch_campaign import current
        campaign=current(database)
        if campaign and campaign['status']=='paused':
            retry=bool(campaign['resume_after'])
            due=database.execute("SELECT 1 FROM mail_jobs WHERE status='queued' AND scheduled_at<=? AND (external_thread_key<>'' OR (?=1 AND attempts BETWEEN 1 AND 3)) LIMIT 1",(datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),int(retry))).fetchone()
            if not due:
                database.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('dispatch_heartbeat',?)",(datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),))
                database.commit();return 0
        database.commit()
    concurrency = max(1, int(runtime.config.get("MAIL_SEND_CONCURRENCY", 4)))
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="celery-mail-send") as executor:
        while True:
            results = list(executor.map(lambda _item: process_one(runtime), range(concurrency)))
            with runtime.context():
                database = get_db()
                database.execute(
                    "INSERT OR REPLACE INTO settings(key,value) VALUES('dispatch_heartbeat',?)",
                    (datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),),
                )
                database.commit()
            completed = sum(bool(result) for result in results)
            processed += completed
            if not completed:
                break
    return processed


@celery.task(name="email_system.celery_app.poll_auto_replies")
def poll_auto_replies():
    """Run one IMAP polling cycle for automatic replies."""
    return poll_all_accounts(runtime)


@celery.task(name="email_system.celery_app.dispatch_webhook_events")
def dispatch_webhook_events():
    """Deliver a bounded batch of pending callbacks."""
    return deliver_batch(runtime)


@celery.task(name="email_system.celery_app.process_rentflow")
def process_rentflow():
    """Process a single due RentFlow turn."""
    return process_rentflow_case(runtime)


@celery.task(name="email_system.celery_app.sync_rentflow_progress")
def sync_rentflow_progress_task():
    """Backfill progress tables from stored turns missing a projection."""
    return sync_rentflow_progress(runtime)
