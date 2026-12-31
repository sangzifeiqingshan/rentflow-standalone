"""Queue claiming, template refresh, and SMTP delivery."""

import json
import sqlite3
import threading
import time
import os
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import make_msgid
from .limits import account_blocked, finish, recipient_key, reserve

from .contact_timezone import (estimate_contact_timezone, is_within_working_hours, next_working_window,
                               working_hours_config)
from .db import get_db
from .external_mail import thread_token
from .knowledge import UNREGISTERED_SENDER, has_registered_email, lookup as lookup_knowledge
from .knowledge import render_personalized
from .mailer import send_job, DeliveryUncertain, MailValidationError, PermanentDeliveryError
from .notifier import notify_mail_sent
from .auto_reply import poll_all_accounts
from .events import deliver_batch, enqueue_event
from .rentflow import configured as rentflow_configured, process_one as process_rentflow_case
from .rentflow_agent.service import opening_for_mail
from .rentflow_agent.finance import start_listener as start_finance_listener
from .rentflow_progress_sync import sync_progress as sync_rentflow_progress
from .scheduled_inquiry import enqueue_scheduled_inquiries, inquiry_settings, registered_scheduled_inquiry
from .inbox_export import process_export
from .inbox_sync import synchronize_inbox
from .outreach_quota import eligible as outreach_eligible, reserve_outreach, finish_outreach


_CLAIM_LOCK = threading.Lock()
_ACTIVE_JOB = """(external_thread_key='' OR EXISTS (
    SELECT 1 FROM auto_reply_threads t WHERE t.account_id=mail_jobs.account_id
    AND t.thread_key=mail_jobs.external_thread_key AND t.state NOT IN ('paused','handoff')
)) AND (scheduled_inquiry=0 OR EXISTS (
    SELECT 1 FROM settings WHERE key='scheduled_inquiry_enabled' AND value='1'
)) AND NOT EXISTS (
    SELECT 1 FROM rental_launch_openings lo JOIN rental_launch_campaigns lc ON lc.id=lo.campaign_id
    WHERE lo.job_id=mail_jobs.id AND lc.status='paused'
      AND NOT (lc.resume_after<>'' AND mail_jobs.attempts BETWEEN 1 AND 3)
)"""


def utc_now_text():
    """返回当前 UTC 时间的数据库文本格式。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def merge_work_clock(job, now=None):
    """True when the recipient's local time (from the listing address) is inside working hours."""
    config = current_work_config()
    from .contact_timezone import fixed_california_hours
    fixed=fixed_california_hours(config)
    automatic = ("scheduled_inquiry" in job.keys() and bool(job["scheduled_inquiry"])) or ("external_case_id" in job.keys() and job["external_case_id"].startswith("rentflow:followup:"))
    if not automatic and not work_hours_enabled(config):
        return True
    zone = job_timezone(job)
    if not zone:
        return not automatic
    start, end = working_hours_config(config)
    return (not automatic or start < end) and is_within_working_hours(zone, now, start, end, weekdays_only=automatic or fixed)


def work_hours_enabled(config=None):
    """数据库设置优先（前端开关），没有设置时回落到环境变量配置。"""
    from .runtime import current_runtime
    from .contact_timezone import fixed_california_hours
    if fixed_california_hours(config if config is not None else current_work_config()):return True

    try:
        database = get_db()
        row = database.execute("SELECT value FROM settings WHERE key='work_hours_send_enabled'").fetchone()
    except Exception:
        row = None
    if row is not None:
        return row["value"] == "1"
    active = config if config is not None else current_work_config()
    return bool(active.get("MAIL_WORK_HOURS_ENABLED", True))


def current_work_config():
    from .runtime import current_runtime

    try:
        return current_runtime.config
    except RuntimeError:
        return {}


def job_timezone(job):
    """读取任务快照里的收件人时区（按房源地址估算）。"""
    from .contact_timezone import fixed_california_hours
    if fixed_california_hours(current_work_config()):return 'America/Los_Angeles'
    override=current_work_config().get('RENTAL_SEND_TIMEZONE','')
    if override:return override
    try:
        snapshot = job["knowledge_snapshot"] if "knowledge_snapshot" in job.keys() else ""
        payload = json.loads(snapshot) if snapshot else {}
    except (TypeError, ValueError):
        payload = {}
    estimate = payload.get("recipient_timezone") or {}
    if isinstance(estimate, dict):
        zone = estimate.get("timezone")
        if zone:
            return zone
        candidates = estimate.get("candidates") or []
        if len(candidates) == 1:
            return candidates[0]
    records = payload.get("records") or []
    if records and isinstance(records[0], dict):
        return estimate_contact_timezone(records[0]).get("timezone")
    return None


def claim_one_job(database):
    """原子领取任务，并执行每账号发送间隔和每日上限。"""
    with _CLAIM_LOCK:
        for attempt in range(5):
            clock = datetime.now(timezone.utc)
            now = clock.strftime("%Y-%m-%d %H:%M:%S")
            try:
                database.execute("BEGIN IMMEDIATE")
                database.execute("""UPDATE mail_jobs SET status='queued',delivery_stage='prepared',scheduled_at=CURRENT_TIMESTAMP,
                    error_message='发送前进程中断，原任务自动恢复' WHERE status='sending' AND delivery_stage IN ('preparing','prepared','connecting')
                    AND (started_at IS NULL OR started_at < ?)""",
                    ((clock-timedelta(minutes=10)).strftime('%Y-%m-%d %H:%M:%S'),))
                database.execute(
                    """UPDATE mail_jobs SET status='failed',delivery_stage='unknown',failed_at=CURRENT_TIMESTAMP,
                       error_message='发送超时，投递结果待确认；请核对收件箱后决定是否重试'
                       WHERE status='sending' AND (started_at IS NULL OR started_at < ?)""",
                    ((datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"),),
                )
                candidates = database.execute(
                    f"""SELECT account_id, MIN(scheduled_at) AS due FROM mail_jobs
                       WHERE status='queued' AND scheduled_at<=? AND {_ACTIVE_JOB}
                       AND account_pool=0
                       GROUP BY account_id ORDER BY due, account_id""",
                    (now,),
                ).fetchall()
                pool = [row["id"] for row in database.execute(
                    "SELECT id FROM mail_accounts ORDER BY id"
                ).fetchall()]
                job = None
                # 1) 先领自己名下的任务（沿用原有按账号的顺序与限额）
                for candidate in candidates:
                    account_id = candidate["account_id"]
                    blocked, reply_only = account_blocked(database, account_id)
                    if blocked:
                        continue
                    reply_filter = "AND external_thread_key<>''" if reply_only else ""
                    rows = database.execute(
                        f"""SELECT * FROM mail_jobs WHERE account_id=?
                        AND status='queued' AND scheduled_at<=? AND {_ACTIVE_JOB} AND account_pool=0
                        {reply_filter}
                        ORDER BY scheduled_at,id""",
                        (account_id, now),
                    )
                    for row in rows:
                        if not merge_work_clock(row, clock):
                            if row["scheduled_inquiry"] and (zone := job_timezone(row)):
                                start, end = working_hours_config(current_work_config())
                                when = next_working_window(zone, clock, start, end, weekdays_only=True)
                                if when > clock:
                                    database.execute("UPDATE mail_jobs SET scheduled_at=? WHERE id=?",
                                                     (when.strftime("%Y-%m-%d %H:%M:%S"), row["id"]))
                            continue
                        if not outreach_eligible(database, row):
                            continue
                        if reserve(database, account_id, f"job-{row['id']}",
                                   recipient_key(row["recipients"], row["cc"], row["bcc"]),
                                   serialize_recipient=bool(row["scheduled_inquiry"]),
                                   is_reply=bool(row["external_thread_key"])):
                            reserve_outreach(database, row)
                            job = row
                            break
                    if job is not None:
                        break
                # 2) "所有发件邮箱"池：account_pool=1 的任务没有固定账号，谁先有空位谁领，
                #    领取时写回真实账号并置 account_pool=0，同一任务只会被领一次。
                if job is None:
                    for account_id in pool:
                        rows = database.execute(
                            f"""SELECT * FROM mail_jobs WHERE account_pool=1
                            AND status='queued' AND scheduled_at<=? AND {_ACTIVE_JOB}
                            ORDER BY scheduled_at,id""",
                            (now,),
                        )
                        for row in rows:
                            if not outreach_eligible(database, row):
                                continue
                            if not merge_work_clock(row, clock):
                                continue
                            if reserve(database, account_id, f"job-{row['id']}",
                                       recipient_key(row["recipients"], row["cc"], row["bcc"]),
                                       serialize_recipient=bool(row["scheduled_inquiry"]),
                                       is_reply=bool(row["external_thread_key"])):
                                reserve_outreach(database, row)
                                database.execute(
                                    "UPDATE mail_jobs SET account_id=?, account_pool=0 WHERE id=? AND account_pool=1",
                                    (account_id, row["id"]),
                                )
                                job = database.execute("SELECT * FROM mail_jobs WHERE id=?", (row["id"],)).fetchone()
                                break
                        if job is not None:
                            break
                if job is None:
                    database.commit()
                    return None
                updated = database.execute(
                    """UPDATE mail_jobs SET status='sending',delivery_stage='preparing', started_at=?, attempts=attempts+1
                       WHERE id=? AND status='queued'""",
                    (now, job["id"]),
                )
                if not updated.rowcount:
                    database.rollback()
                    return None
                if not job["scheduled_inquiry"] and not job["external_thread_key"]:
                    # A manual opening covers this sender only, after pool assignment is known.
                    database.execute(
                        """UPDATE mail_jobs SET status='cancelled',error_message='本发件邮箱已改用一键发送'
                           WHERE scheduled_inquiry=1 AND status='queued' AND account_id=?
                           AND LOWER(recipients)=LOWER(?)""", (job["account_id"], job["recipients"]),
                    )
                database.commit()
                return (
                    database.execute("SELECT * FROM mail_jobs WHERE id=?", (job["id"],)).fetchone()
                    if updated.rowcount == 1
                    else None
                )
            except sqlite3.OperationalError as exc:
                database.rollback()
                if "locked" not in str(exc).lower() or attempt == 4:
                    raise
                time.sleep(0.2 * (attempt + 1))
            except Exception as exc:
                # PostgreSQL 在并发领取时会抛出 serialization/deadlock 类异常；
                # 与 SQLite locked 一样回滚后短暂退避，避免任务线程直接退出。
                database.rollback()
                detail = str(exc).lower()
                retryable = any(token in detail for token in ("locked", "deadlock", "serialization"))
                if not retryable or attempt == 4:
                    raise
                time.sleep(0.2 * (attempt + 1))
        return None


def refresh_job_knowledge(database, job):
    """Resolve the latest knowledge immediately before SMTP delivery."""
    template_subject = job["template_subject"]
    template_body = job["template_body"]
    if not template_subject and not template_body:
        return job
    email = job["recipients"].strip().lower()
    records = lookup_knowledge(database, [email]).get(email, [])
    if len(records) > 1:
        if job["knowledge_snapshot"]:
            # A later import can make a previously unambiguous task match several properties.
            return job
        raise PermanentDeliveryError(f"发送前检查失败：{email} 匹配多套房源，请重新创建任务并选择房源")
    if not records and job["knowledge_snapshot"]:
        try:
            stored = json.loads(job["knowledge_snapshot"])
            records = stored.get("records", []) if stored.get("email", "").lower() == email else []
        except (ValueError, TypeError, AttributeError):
            records = []
    if job["knowledge_required"] and not records:
        raise RuntimeError(f"发送前检查失败：知识库中未找到 {email}")
    subject = " ".join(render_personalized(template_subject or job["subject"], email, records, False).splitlines()).strip()
    if not subject:
        raise PermanentDeliveryError("渲染后的邮件主题为空，请检查模板和房源字段")
    body = render_personalized(template_body or job["body"], email, records, bool(job["is_html"]))
    snapshot = json.dumps({
        "email": email,
        "records": records,
        "recipient_timezone": estimate_contact_timezone(records[0] if records else {}),
    }, ensure_ascii=False)
    database.execute(
        "UPDATE mail_jobs SET subject=?, body=?, knowledge_snapshot=? WHERE id=?",
        (subject, body, snapshot, job["id"]),
    )
    database.commit()
    return database.execute("SELECT * FROM mail_jobs WHERE id=?", (job["id"],)).fetchone()


def process_one(app):
    """Send one due job and persist its final status."""
    from .operating_mode import local_only
    if local_only(app):return False
    with app.context():
        database = get_db()
        job = claim_one_job(database)
        if job is None:
            return False
        account = database.execute("SELECT * FROM mail_accounts WHERE id=?", (job["account_id"],)).fetchone()
        database.commit()
        sent_successfully = uncertain = False
        delivery_error=None
        try:
            if account is None:
                raise RuntimeError("发件邮箱已不存在")
            from .rental_requirements import enabled as rental_enabled
            if rental_enabled(app.config):
                from .rental_dispatch import guard_send
                guard_send(database,job)
            if job["external_thread_key"] and not job["external_case_id"].startswith("rentflow:"):
                raise PermanentDeliveryError("该回复任务由旧接口创建，现由 RentFlow 统一处理邮件回复")
            if job["external_thread_key"] and not has_registered_email(database, job["recipients"]):
                raise PermanentDeliveryError(UNREGISTERED_SENDER)
            outbound_id = make_msgid(domain=account["email_address"].split("@")[-1])
            if job["external_thread_key"]:
                job = dict(job, outbound_id=outbound_id)
            elif app.config["RENTFLOW_MANAGES_MAIL"]:
                subject, body = opening_for_mail(job["knowledge_snapshot"])
                job = dict(job, subject=f"{subject} {thread_token(job['id'], outbound_id)}", body=body,
                           outbound_id=outbound_id)
            else:
                job = refresh_job_knowledge(database, job)
                job = dict(job, outbound_id=outbound_id)
            if job["scheduled_inquiry"]:
                if not registered_scheduled_inquiry(database, job["id"]):
                    raise PermanentDeliveryError("收件邮箱与房源已不在知识库中，已停止自动投递")
                enabled, _ = inquiry_settings(database)
                now = datetime.now(timezone.utc)
                if not enabled or not merge_work_clock(job, now):
                    start, end = working_hours_config(app.config)
                    when = next_working_window(job_timezone(job), now, start, end, weekdays_only=True)
                    database.execute(
                        "UPDATE mail_jobs SET status='queued',started_at=NULL,attempts=attempts-1,scheduled_at=? WHERE id=?",
                        (when.strftime("%Y-%m-%d %H:%M:%S"), job["id"]),
                    )
                    finish(database, job["account_id"], f"job-{job['id']}", False)
                    finish_outreach(database, job)
                    database.commit()
                    return True
            if job["external_thread_key"]:
                from .rental_autonomy import policy
                profile=policy(database).get('company_profile','')
                if profile and profile in job['body']:
                    sensitive_case=database.execute('SELECT * FROM rental_application_cases WHERE account_id=? AND thread_key=? ORDER BY id LIMIT 1',(job['account_id'],job['external_thread_key'])).fetchone()
                    if sensitive_case:
                        from .mail_auth import require_verified
                        require_verified(app,database,sensitive_case['account_id'],sensitive_case['thread_key'],sensitive_case['last_message_key'])
                    else:
                        from .mail_auth import SenderAuthenticationPending
                        raise SenderAuthenticationPending('敏感公司资料缺少原始会话关联，保留任务等待自动核对')
                job["attachments"] = database.execute(
                    """SELECT a.filename,a.content_type,a.data FROM mail_job_attachments j
                       JOIN external_attachments a ON a.id=j.attachment_id WHERE j.job_id=? ORDER BY a.id""",
                    (job["id"],),
                ).fetchall()
                application=database.execute("SELECT payload_json FROM rental_tasks WHERE job_id=? AND kind IN ('auto_application','auto_documents')",(job['id'],)).fetchone()
                if application:
                    from .rental_fulfillment import authorized_attachments
                    task_case=database.execute('SELECT c.* FROM rental_tasks t JOIN rental_application_cases c ON c.id=t.case_id WHERE t.job_id=?',(job['id'],)).fetchone()
                    if task_case:
                        from .mail_auth import require_verified
                        require_verified(app,database,task_case['account_id'],task_case['thread_key'],task_case['last_message_key'])
                    job['attachments']=[*job['attachments'],*authorized_attachments(database,json.loads(application['payload_json']).get('application_documents',[]))]
            from .rental_autonomy import enabled as autonomous
            if rental_enabled(app.config) and autonomous() and (job['scheduled_inquiry'] or job['external_case_id'].startswith('rentflow:')):
                from .rentflow_agent.scenario_library import strip_human_handoff_promises
                job=dict(job,body=strip_human_handoff_promises(job['body']))
            from .rental_location_policy import render_location_policy
            job=dict(job,body=render_location_policy(job['body']))
            from .reply_pipeline import finalize_job
            job=finalize_job(app,database,job)
            # 在 SMTP 提交前先持久化 Message-ID；若进程在提交后崩溃，
            # 运维可据此核对投递结果，且超时任务不会被误判为可安全重发。
            from .contact_timezone import fixed_california_hours
            if fixed_california_hours(app.config) and not merge_work_clock(job):
                from .launch_campaign import CampaignHold
                raise CampaignHold('等待下一个加州工作时段')
            claim = database.execute(
                    "UPDATE mail_jobs SET outbound_id=?,subject=?,body=?,delivery_stage='connecting' WHERE id=? AND status='sending' AND started_at=?",
                (job["outbound_id"], job["subject"], job["body"], job["id"],job['started_at']),
            )
            database.commit()
            if not claim.rowcount:
                return True
            def mark_submitting():
                # Only mark the uncertain submission stage once the server
                # accepted DATA, and only while this exact claim is still active.
                updated = database.execute(
                    "UPDATE mail_jobs SET delivery_stage='submitting' WHERE id=? AND status='sending' AND started_at=?",
                    (job["id"], job["started_at"]),
                )
                if not updated.rowcount:
                    database.rollback()
                    raise RuntimeError("邮件任务已重新排程，取消本次邮件提交")
                database.commit()
            job = dict(job, _before_data=mark_submitting)
            send_job(account, job)
        except Exception as exc:
            delivery_error=exc
            database.rollback()
            current_claim=database.execute('SELECT started_at FROM mail_jobs WHERE id=?',(job['id'],)).fetchone()
            if not current_claim or current_claim['started_at']!=job['started_at']:
                database.rollback();return True
            # 发送边界必须兜底：任意 SMTP、数据库或模板异常都要落库，
            # 否则任务会永久停留在 sending，前端看起来像“卡住”。
            message = str(exc).replace("\n", " ")[:500]
            max_retries = max(0, int(app.config.get("MAIL_MAX_RETRIES", 3)))
            uncertain = isinstance(exc, DeliveryUncertain)
            from .mail_auth import SenderAuthenticationPending
            from .launch_campaign import CampaignHold,CampaignCancelled
            if isinstance(exc,CampaignHold):
                retry_at=(datetime.now(timezone.utc)+timedelta(minutes=5)).strftime('%Y-%m-%d %H:%M:%S')
                database.execute("UPDATE mail_jobs SET status='queued',delivery_stage='',attempts=CASE WHEN attempts>0 THEN attempts-1 ELSE 0 END,scheduled_at=?,error_message=? WHERE id=?",(retry_at,message,job['id']))
            elif uncertain:
                database.execute(
                    "UPDATE mail_jobs SET status='failed',delivery_stage='unknown', failed_at=CURRENT_TIMESTAMP, error_message=? WHERE id=?",
                    (message, job["id"]),
                )
            elif isinstance(exc,SenderAuthenticationPending):
                retry_at=(datetime.now(timezone.utc)+timedelta(minutes=30)).strftime('%Y-%m-%d %H:%M:%S')
                database.execute("UPDATE mail_jobs SET status='queued',scheduled_at=?,error_message=? WHERE id=?",(retry_at,message,job['id']))
            elif isinstance(exc, PermanentDeliveryError):
                from .rental_dispatch import SuppressedRentalContact
                database.execute(
                    "UPDATE mail_jobs SET status=?, failed_at=CURRENT_TIMESTAMP, error_message=? WHERE id=?",
                    ('cancelled' if isinstance(exc,(SuppressedRentalContact,CampaignCancelled)) else 'failed',message, job["id"]),
                )
            elif job["attempts"] <= max_retries:
                delay = int(app.config.get("MAIL_RETRY_BACKOFF_SECONDS", 10)) * job["attempts"]
                retry_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
                database.execute(
                    "UPDATE mail_jobs SET status='queued', scheduled_at=?, error_message=? WHERE id=?",
                    (retry_at, f"第 {job['attempts']} 次发送失败，将自动重试：{message}", job["id"]),
                )
            else:
                from .mail_problems import schedule
                slow=schedule(app,database,'job',job['id'],exc)
                if slow:
                    database.execute("UPDATE mail_jobs SET status='queued',scheduled_at=?,error_message=? WHERE id=?",(*slow,job['id']))
                else:
                    database.execute(
                        "UPDATE mail_jobs SET status='failed', failed_at=CURRENT_TIMESTAMP, error_message=? WHERE id=?",
                        (f"已达到最大重试次数：{message}", job["id"]),
                    )
        else:
            database.execute(
                "UPDATE mail_jobs SET status='sent',delivery_stage='accepted', sent_at=?, outbound_id=?, error_message='' WHERE id=?",
                (utc_now_text(), job["outbound_id"], job["id"]),
            )
            thread_key = job["external_thread_key"] or job["outbound_id"]
            if job["external_thread_key"]:
                database.execute(
                    """UPDATE auto_reply_threads SET expected_id=?,reply_count=reply_count+1,
                       updated_at=CURRENT_TIMESTAMP,last_replied_at=CURRENT_TIMESTAMP
                       WHERE account_id=? AND thread_key=?""",
                    (job["outbound_id"], account["id"], thread_key),
                )
            else:
                database.execute(
                    """INSERT INTO auto_reply_threads(account_id,thread_key,peer,expected_id,state,external_case_id)
                    VALUES(?,?,?,?,'waiting_customer',?)""",
                    (account["id"], thread_key, job["recipients"].strip().lower(),
                     job["outbound_id"], job["external_case_id"]),
                )
            sent_successfully = True
            if job['external_thread_key']:
                from .rental_application import delivered
                delivered(database, account['id'], thread_key, job_id=job['id'])
            enqueue_event(database, "mail.sent", {"job_id": job["id"], "account_id": account["id"],
                                                   "recipient": job["recipients"], "thread_key": thread_key,
                                                   "external_case_id": job["external_case_id"]})
        if not sent_successfully and database.execute(
            "SELECT status FROM mail_jobs WHERE id=?", (job["id"],)
        ).fetchone()["status"] == "failed":
            enqueue_event(database, "mail.failed", {"job_id": job["id"], "account_id": job["account_id"]})
        from .rental_requirements import enabled as rental_enabled
        if sent_successfully and rental_enabled(app.config):
            from .rental_workflow import after_sent
            after_sent(app,database,account['id'],job['external_thread_key'] or job['outbound_id'],job['recipients'],job['id'])
        finish(database, job["account_id"], f"job-{job['id']}", sent_successfully or uncertain)
        if uncertain:
            database.execute("UPDATE rental_tasks SET status='uncertain',note='SMTP投递结果待确认，禁止自动重发' WHERE job_id=?",(job['id'],))
        finish_outreach(database, job, sent_successfully, uncertain)
        from .reply_memory import safe_remember_job
        safe_remember_job(app,database,job['id'])
        current_status=database.execute('SELECT status FROM mail_jobs WHERE id=?',(job['id'],)).fetchone()['status']
        from .launch_campaign import observe
        observe(database,job,delivery_error)
        if current_status in ('sent','failed','cancelled'):
            from .mail_problems import finish as finish_problem
            finish_problem(database,'job',job['id'])
        database.commit()
        if sent_successfully:
            # 通知失败不能回滚或标记已经成功发送的邮件。
            try:
                notify_mail_sent(
                    app.config.get("FEISHU_WEBHOOK_URL", ""),
                    job,
                    app.config.get("FEISHU_NOTIFY_TIMEOUT", 10),
                    app.config.get("FEISHU_NOTIFY_RETRIES", 3),
                )
            except (RuntimeError, ValueError, OSError):
                app.logger.warning("飞书发送完成通知失败（邮件本身已发送）")
        return True
class MailWorker:
    """Legacy single-process worker used outside the Redis/Celery deployment."""

    def __init__(self, app, interval=3):
        """创建后台线程 worker。"""
        self.app = app
        self.interval = interval
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="mail-worker", daemon=True)
        self._lock_file = None

    def start(self):
        """启动后台发送线程。"""
        lock_file = open(Path(self.app.instance_path) / "mail-worker.lock", "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0)
                if not lock_file.read(1):
                    lock_file.write(b"0")
                    lock_file.flush()
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock_file.close()
            self.app.logger.warning("本地邮件 worker 已在其他进程运行，本进程不再启动后台轮询")
            return
        self._lock_file = lock_file
        self.thread.start()

    def stop(self):
        """请求线程停止并等待其退出。"""
        self.stop_event.set()
        if self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout=2)
        if not self.thread.is_alive() and self._lock_file is not None:
            self._lock_file.close()
            self._lock_file = None

    def _run(self):
        """并发领取发送任务，并与自动回复轮询并行执行。"""
        next_auto_reply = 0.0
        next_inquiry_scan = 0.0
        next_progress_sync = 0.0
        poll_future = None
        webhook_future = None
        rentflow_future = None
        export_future = None
        inbox_sync_future = None
        next_inbox_sync = 0.0
        has_rentflow = rentflow_configured(self.app) or bool(os.getenv("FEISHU_BOT_WEBHOOK_URL", "").strip())
        start_finance_listener(self.app)
        concurrency = max(1, int(self.app.config.get("MAIL_SEND_CONCURRENCY", 4)))
        with ThreadPoolExecutor(max_workers=concurrency + 4 + int(has_rentflow), thread_name_prefix="mail-send") as executor:
            while not self.stop_event.is_set():
                # 应用退出或解释器重载时线程池可能已经进入 shutdown；此时安全退出，
                # 不再向已关闭的执行器提交任务，避免后台线程抛出 RuntimeError。
                try:
                    if (inbox_sync_future is None or inbox_sync_future.done()) and time.monotonic() >= next_inbox_sync:
                        if inbox_sync_future is not None:
                            try:
                                inbox_sync_future.result()
                            except Exception:
                                self.app.logger.exception("看板收件自动整理异常，将自动重试")
                        inbox_sync_future = executor.submit(synchronize_inbox, self.app)
                        next_inbox_sync = time.monotonic() + 5
                    if export_future is None or export_future.done():
                        if export_future is not None:
                            try:
                                export_future.result()
                            except Exception:
                                self.app.logger.exception("收件箱批量整理失败，将在下一轮重试")
                        export_future = executor.submit(process_export, self.app)
                    if time.monotonic() >= next_inquiry_scan:
                        next_inquiry_scan = time.monotonic() + 60
                        try:
                            enqueue_scheduled_inquiries(self.app)
                            from .rental_workflow import tick,process_candidates
                            tick(self.app)
                            process_candidates(self.app)
                        except Exception:
                            self.app.logger.exception("定时询价排队失败")
                    if time.monotonic() >= next_progress_sync:
                        next_progress_sync = time.monotonic() + 30
                        try:
                            sync_rentflow_progress(self.app)
                        except Exception:
                            self.app.logger.exception("RentFlow 进度历史回填失败")
                    futures = [executor.submit(process_one, self.app) for _ in range(concurrency)]
                    if webhook_future is not None and webhook_future.done():
                        try:
                            webhook_future.result()
                        except Exception:
                            self.app.logger.exception("外部 Webhook 投递失败")
                        webhook_future = None
                    if webhook_future is None:
                        webhook_future = executor.submit(deliver_batch, self.app)
                    if rentflow_future is not None and rentflow_future.done():
                        try:
                            rentflow_future.result()
                        except Exception:
                            self.app.logger.exception("RentFlow 案件处理失败")
                        rentflow_future = None
                    if has_rentflow and rentflow_future is None:
                        rentflow_future = executor.submit(process_rentflow_case, self.app)
                except RuntimeError as exc:
                    if "shutdown" in str(exc).lower() or self.stop_event.is_set():
                        self.app.logger.info("邮件 worker 正在停止，跳过新的发送任务")
                        break
                    raise
                if poll_future is not None and poll_future.done():
                    try:
                        poll_future.result()
                    except Exception:
                        self.app.logger.exception("自动回复轮询失败")
                    poll_future = None
                if (
                    not self.stop_event.is_set()
                    and poll_future is None
                    and time.monotonic() >= next_auto_reply
                ):
                    try:
                        poll_future = executor.submit(poll_all_accounts, self.app)
                    except RuntimeError as exc:
                        if "shutdown" in str(exc).lower() or self.stop_event.is_set():
                            self.app.logger.info("邮件 worker 正在停止，跳过自动回复轮询")
                            break
                        raise
                    next_auto_reply = time.monotonic() + max(
                        5, self.app.config.get("AUTO_REPLY_POLL_INTERVAL_SECONDS", 10)
                    )
                worked = False
                for future in futures:
                    try:
                        worked = bool(future.result()) or worked
                    except Exception:
                        self.app.logger.exception("邮件发送或自动回复处理失败")
                wait_seconds = (
                    self.app.config.get("MAIL_SEND_INTERVAL_SECONDS", 2) if worked else self.interval
                )
                self.stop_event.wait(max(0.2, float(wait_seconds)))
