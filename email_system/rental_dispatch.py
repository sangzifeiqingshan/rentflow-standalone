"""Contact-first openings with one stable sender, explicit time zones and stop rules."""
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .db import begin_write, get_db
from .rental_contacts import canonical, list_contacts, outreach_block_reason, owner_for, registered, suppression
from .mailer import PermanentDeliveryError


class SuppressedRentalContact(PermanentDeliveryError):
    pass


def contact_zone(db, email, record, config):
    from .contact_timezone import fixed_california_hours
    if fixed_california_hours(config):
        return {'status':'configured','timezone':'America/Los_Angeles','candidates':['America/Los_Angeles'],'source':'fixed_sending_policy'}
    from .contact_timezone import estimate_contact_timezone
    override=str(config.get('RENTAL_SEND_TIMEZONE')or'').strip()
    if override:
        ZoneInfo(override)
        return {'status':'configured','timezone':override,'candidates':[override],'source':'unified_sending_timezone'}
    contact = db.execute('SELECT timezone FROM rental_contacts WHERE email=?',(canonical(db,email),)).fetchone()
    zone = contact['timezone'] if contact else ''
    if zone:
        try:
            ZoneInfo(zone)
            return {'status':'configured','timezone':zone,'candidates':[zone],'source':'contact'}
        except (ValueError,ZoneInfoNotFoundError):
            return {'status':'unknown','timezone':None,'candidates':[],'source':'invalid_contact_timezone'}
    estimate = estimate_contact_timezone(record)
    if estimate.get('timezone'):
        return estimate
    fallback = config.get('RENTAL_CONTACT_DEFAULT_TIMEZONE','')
    if fallback:
        try:
            ZoneInfo(fallback)
            return {'status':'configured','timezone':fallback,'candidates':[fallback],'source':'configured_default'}
        except (ValueError,ZoneInfoNotFoundError):
            pass
    return estimate


def schedule_openings(app, now=None):
    from .operating_mode import local_only
    if local_only(app):return 0
    from .scheduled_inquiry import inquiry_settings
    from .knowledge import lookup
    from .contact_timezone import next_working_window, working_hours_config
    from .rentflow_agent.service import opening_for_mail
    from .outreach_quota import LIMIT as RECIPIENT_LIMIT
    import random
    now=now or datetime.now(timezone.utc)
    with app.context():
        db=get_db();enabled,_=inquiry_settings(db);db.commit()
        if not enabled:
            return 0
        accounts=[row['id'] for row in db.execute('SELECT id FROM mail_accounts ORDER BY id')]
        if not accounts:
            return 0
        contacts=list_contacts(db);created=0;start,end=working_hours_config(app.config);db.commit()
        begin_write(db)
        try:
            from . import launch_campaign as launch
            campaign=launch.current(db)
            if not campaign and app.config.get('RENTAL_LAUNCH_REQUIRED'):
                db.commit();return 0
            if campaign:
                if launch.expire(db,campaign,now):db.commit();return 0
                launch.check_reply_health(db,campaign,now)
                campaign=launch.current(db)
                launch.maybe_resume(app,db,campaign,now)
                campaign=launch.current(db)
                if campaign['status']=='paused':db.commit();return 0
                try:launch.assert_clean_queue(db,campaign)
                except ValueError as exc:
                    launch.pause(db,campaign,str(exc));db.commit();return 0
                remaining,available=launch.capacity(db,campaign,accounts)
                if remaining<=0 or not available:db.commit();return 0
                if launch.stamp(now)>=campaign['starts_at'] and campaign['status']=='scheduled':
                    db.execute("UPDATE rental_launch_campaigns SET status='running' WHERE id=?",(campaign['id'],))
                counts={row['account_id']:row['n'] for row in db.execute(
                    'SELECT account_id,COUNT(*) n FROM rental_launch_openings WHERE campaign_id=? GROUP BY account_id',
                    (campaign['id'],))}
                total_openings=sum(counts.values())
                used_by_recipient={}
                for row in db.execute('SELECT recipient,account_id FROM rental_launch_openings WHERE campaign_id=?',(campaign['id'],)):
                    used_by_recipient.setdefault(row['recipient'],set()).add(row['account_id'])
                batch_limit=max(1,min(200,int(app.config['MAX_CAMPAIGN_RECIPIENTS'])))
                for contact in contacts:
                    if created>=batch_limit:break
                    email=contact['email']
                    if not contact['active'] or outreach_block_reason(db,email):
                        continue
                    used_accounts=set(used_by_recipient.get(email,()))
                    if len(used_accounts)>=RECIPIENT_LIMIT:
                        continue
                    if total_openings>=campaign['max_openings']:
                        break
                    if not used_accounts:
                        previous=db.execute("SELECT id,account_id FROM mail_jobs WHERE LOWER(recipients)=? AND external_thread_key='' "
                            "AND NOT(status='cancelled' AND error_message=? AND attempts=0 AND outbound_id='' AND delivery_stage='') ORDER BY id LIMIT 1",(email,launch.QUARANTINE_NOTE)).fetchone()
                        if previous:
                            db.execute("INSERT INTO rental_contacts(email,owner_account_id,source) VALUES(?,?,'history') ON CONFLICT(email) DO NOTHING",(email,previous['account_id']))
                            continue
                    record=lookup(db,[email])[email][0]
                    estimate=contact_zone(db,email,record,app.config)
                    if not estimate.get('timezone'):
                        if not used_accounts:
                            db.execute("INSERT INTO rental_tasks(task_key,account_id,recipient,kind,status,due_at,note) VALUES(?,?,?,'opening','blocked',?,?) "
                                "ON CONFLICT(task_key) DO UPDATE SET note=excluded.note,updated_at=CURRENT_TIMESTAMP",
                                ('opening:'+email,accounts[0],email,now.strftime('%Y-%m-%d %H:%M:%S'),
                                 '请配置联系人时区或明确的默认时区；未静默跳过，也未猜测时区'))
                        continue
                    scheduled=next_working_window(estimate['timezone'],now,start,end,weekdays_only=True)
                    scheduled=max(scheduled,datetime.strptime(campaign['starts_at'],'%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc))
                    if launch.stamp(scheduled)>=campaign['ends_at']:
                        continue
                    snapshot=json.dumps({'email':email,'records':[record],'personalize_opening':True,
                        'recipient_timezone':estimate,'contact_only':not bool(record.get('address'))},ensure_ascii=False)
                    subject,body=opening_for_mail(snapshot)
                    first_slot=not used_accounts
                    while len(used_accounts)<RECIPIENT_LIMIT and created<batch_limit:
                        if total_openings>=campaign['max_openings']:break
                        candidates=[aid for aid in accounts if aid not in used_accounts and counts.get(aid,0)<campaign['max_per_account']]
                        if not candidates:break
                        lowest=min(counts.get(aid,0) for aid in candidates)
                        account=random.choice([aid for aid in candidates if counts.get(aid,0)==lowest])
                        remaining_now=campaign['max_openings']-total_openings
                        account_count=counts.get(account,0)
                        job=db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,knowledge_snapshot,knowledge_required,scheduled_inquiry,account_pool) VALUES(?,?,?,?,?,?,0,1,0) RETURNING id",
                            (account,email,subject,body,scheduled.strftime('%Y-%m-%d %H:%M:%S'),snapshot)).fetchone()['id']
                        launch.link(db,campaign,job,email,account,remaining=remaining_now,account_count=account_count)
                        counts[account]=account_count+1;total_openings+=1
                        used_accounts.add(account);used_by_recipient.setdefault(email,set()).add(account)
                        key=('opening:'+email) if first_slot else f'opening:{email}:{account}'
                        db.execute("INSERT INTO rental_tasks(task_key,account_id,recipient,kind,status,due_at,job_id) VALUES(?,?,?,'opening','queued',?,?) "
                            "ON CONFLICT(task_key) DO UPDATE SET status='queued',job_id=excluded.job_id,due_at=excluded.due_at,note='',updated_at=CURRENT_TIMESTAMP",
                            (key,account,email,scheduled.strftime('%Y-%m-%d %H:%M:%S'),job))
                        if first_slot:
                            db.execute("UPDATE rental_contacts SET owner_account_id=? WHERE email=? AND owner_account_id IS NULL",(account,email))
                            first_slot=False
                        created+=1
                    if created>=batch_limit:break
            else:
                for contact in contacts:
                    email=contact['email'];key='opening:'+email
                    if not contact['active'] or outreach_block_reason(db,email):
                        continue
                    task=db.execute('SELECT * FROM rental_tasks WHERE task_key=?',(key,)).fetchone()
                    if task and task['status'] not in {'blocked'}:
                        continue
                    previous=db.execute("SELECT id,account_id FROM mail_jobs WHERE LOWER(recipients)=? AND external_thread_key='' "
                        "AND NOT(status='cancelled' AND error_message=? AND attempts=0 AND outbound_id='' AND delivery_stage='') ORDER BY id LIMIT 1",(email,launch.QUARANTINE_NOTE)).fetchone()
                    if previous:
                        db.execute("INSERT INTO rental_contacts(email,owner_account_id,source) VALUES(?,?,'history') ON CONFLICT(email) DO NOTHING",(email,previous['account_id']))
                        continue
                    account=owner_for(db,email,accounts)
                    record=lookup(db,[email])[email][0]
                    estimate=contact_zone(db,email,record,app.config)
                    if not estimate.get('timezone'):
                        db.execute("INSERT INTO rental_tasks(task_key,account_id,recipient,kind,status,due_at,note) VALUES(?,?,?,'opening','blocked',?,?) "
                            "ON CONFLICT(task_key) DO UPDATE SET note=excluded.note,updated_at=CURRENT_TIMESTAMP",
                            (key,account,email,now.strftime('%Y-%m-%d %H:%M:%S'),'请配置联系人时区或明确的默认时区；未静默跳过，也未猜测时区'))
                        continue
                    scheduled=next_working_window(estimate['timezone'],now,start,end,weekdays_only=True)
                    snapshot=json.dumps({'email':email,'records':[record],'personalize_opening':True,
                        'recipient_timezone':estimate,'contact_only':not bool(record.get('address'))},ensure_ascii=False)
                    subject,body=opening_for_mail(snapshot)
                    job=db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,knowledge_snapshot,knowledge_required,scheduled_inquiry,account_pool) VALUES(?,?,?,?,?,?,0,1,0) RETURNING id",
                        (account,email,subject,body,scheduled.strftime('%Y-%m-%d %H:%M:%S'),snapshot)).fetchone()['id']
                    db.execute("INSERT INTO rental_tasks(task_key,account_id,recipient,kind,status,due_at,job_id) VALUES(?,?,?,'opening','queued',?,?) "
                        "ON CONFLICT(task_key) DO UPDATE SET status='queued',job_id=excluded.job_id,due_at=excluded.due_at,note='',updated_at=CURRENT_TIMESTAMP",
                        (key,account,email,scheduled.strftime('%Y-%m-%d %H:%M:%S'),job))
                    created+=1
                    if created>=min(100,int(app.config['MAX_CAMPAIGN_RECIPIENTS'])):
                        break
            db.commit()
        except Exception:
            db.rollback();raise
        return created


def guard_send(db, job):
    from .launch_campaign import guard
    guard(db,job)
    from .rental_workflow import guard_task
    guard_task(db,job)
    email=job['recipients'].strip().lower()
    task=db.execute('SELECT root_key,case_id FROM rental_tasks WHERE job_id=?',(job['id'],)).fetchone()
    root=task['root_key'] if task else ''
    office=''
    if task and task['case_id']:
        row=db.execute('SELECT conversation_key FROM rental_application_cases WHERE id=?',(task['case_id'],)).fetchone()
        office=row['conversation_key'] if row else ''
    if not root and job['external_thread_key']:
        external=job['external_case_id']
        root='case:'+external[9:] if external.startswith('rentflow:') and not external.startswith('rentflow:followup:') else f"mail:{job['account_id']}:{job['external_thread_key']}"
    from email.utils import getaddresses
    groups=[value for value in (job['recipients'],job['cc'],job['bcc']) if value and value.strip()]
    addresses={address.lower() for _,address in getaddresses(groups) if address}
    for email in addresses:
        guard_conversation(db,job['account_id'],job['external_thread_key'],email,root,office)


def guard_conversation(db,account_id,thread_key,email,root='',office=''):
    """Shared last-mile check for queued mail and direct automatic replies."""
    reason=suppression(db,email,root,office)
    if reason:
        raise SuppressedRentalContact('已停止相应范围联系：'+reason)
    if thread_key:
        thread=db.execute('SELECT state FROM auto_reply_threads WHERE account_id=? AND thread_key=?',(account_id,thread_key)).fetchone()
        if thread and thread['state'] in {'paused','handoff'}:
            raise SuppressedRentalContact('此会话已暂停，不发送过时排队邮件')


def registered_opening(db, job_id):
    row=db.execute('SELECT * FROM mail_jobs WHERE id=?',(job_id,)).fetchone()
    if not row or not registered(db,row['recipients']):
        return False
    try:
        guard_send(db,row)
    except SuppressedRentalContact:
        return False
    return True
