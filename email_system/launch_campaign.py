"""Durable, date-bounded opening budget and SMTP circuit breaker.

The 200 budget counts distinct opening reservations, including failed/unknown
and deleted jobs. Replies are not openings. Reservations and queue insertion
share the scheduler's write transaction.
"""
from datetime import datetime,timezone,timedelta,date,time
from zoneinfo import ZoneInfo
import smtplib
import json

from .mailer import PermanentDeliveryError,DeliveryUncertain


class CampaignCancelled(PermanentDeliveryError):
    pass


class CampaignHold(RuntimeError):
    pass


QUARANTINE_NOTE='首轮隔离：未提交旧任务，等待后续明确授权'


def assert_clean_queue(db,campaign):
    """No legacy first-contact work may bypass the current launch ledger."""
    row=db.execute("SELECT j.id FROM mail_jobs j WHERE j.external_thread_key='' "
        "AND (j.status IN ('queued','sending') OR (j.status='sent' AND j.sent_at>=?)) "
        "AND NOT EXISTS(SELECT 1 FROM rental_launch_openings o WHERE o.job_id=j.id AND o.campaign_id=?) LIMIT 1",
        (campaign['local_date']+' 00:00:00',campaign['id'])).fetchone()
    if row:raise ValueError('发现未计入本轮额度的旧首封任务，保持暂停：'+str(row['id']))


def reconcile_legacy_queue(db,accepted_job_ids):
    """Explicit incident repair; caller holds write lock and commits atomically.

    Preserve every job, count accepted mail against same-sender slots, and only
    quarantine work proven never submitted. Never clear the incident pause.
    """
    campaign=current(db)
    if not campaign or campaign['status']!='paused':raise ValueError('必须先暂停本轮活动')
    if db.execute("SELECT 1 FROM mail_jobs WHERE status='sending' LIMIT 1").fetchone():
        raise ValueError('仍有进行中的投递，禁止整理')
    accepted_job_ids=list(dict.fromkeys(accepted_job_ids))
    legacy=db.execute("SELECT j.* FROM mail_jobs j WHERE j.external_thread_key='' AND j.status IN ('queued','sent','failed') "
        "AND NOT EXISTS(SELECT 1 FROM rental_launch_openings o WHERE o.job_id=j.id)").fetchall()
    queued=[];accepted=[]
    for row in legacy:
        if row['status']=='queued':
            if row['attempts'] or row['outbound_id'] or row['delivery_stage']:
                raise ValueError('旧任务存在投递尝试，需先核对：'+str(row['id']))
            queued.append(row)
        elif row['id'] in accepted_job_ids:
            if row['status']!='sent' or row['delivery_stage']!='accepted' or not row['outbound_id']:
                raise ValueError('不能确认服务器接收：'+str(row['id']))
            accepted.append(row)
        elif row['status']=='sent' and row['sent_at']>=campaign['local_date']+' 00:00:00':
            raise ValueError('存在未明确核对的本日已发任务：'+str(row['id']))
        elif row['delivery_stage'] in ('unknown','submitting'):
            raise ValueError('存在结果未知的旧任务：'+str(row['id']))
    linked={r['job_id']for r in db.execute('SELECT job_id FROM rental_launch_openings WHERE campaign_id=?',(campaign['id'],))}
    if {r['id']for r in accepted}|(set(accepted_job_ids)&linked)!=set(accepted_job_ids):
        raise ValueError('指定已发任务不存在或不符合核对条件')
    cancelled=[r['id']for r in queued];adopted=[]
    for row in accepted:
        replacement=db.execute("SELECT j.id FROM rental_launch_openings o JOIN mail_jobs j ON j.id=o.job_id "
            "WHERE o.campaign_id=? AND o.account_id=? AND j.status='queued' AND j.attempts=0 "
            "AND j.outbound_id='' AND j.delivery_stage='' ORDER BY j.id DESC LIMIT 1",
            (campaign['id'],row['account_id'])).fetchone()
        if not replacement:raise ValueError('没有同账号可替换的未发送额度')
        cancelled.append(replacement['id'])
        db.execute("UPDATE rental_launch_openings SET recipient=?,job_id=?,last_status='sent',last_error='',last_attempt=? WHERE job_id=?",
            (row['recipients'].strip().lower(),row['id'],row['attempts'],replacement['id']))
        adopted.append({'accepted_job_id':row['id'],'replaced_job_id':replacement['id'],'account_id':row['account_id']})
    for ident in cancelled:
        db.execute("UPDATE mail_jobs SET status='cancelled',error_message=? WHERE id=?",(QUARANTINE_NOTE,ident))
        db.execute("UPDATE rental_tasks SET status='blocked',job_id=NULL,note=?,updated_at=CURRENT_TIMESTAMP WHERE job_id=? AND kind='opening'",(QUARANTINE_NOTE,ident))
    for row in accepted:
        db.execute("UPDATE rental_tasks SET status='sent',note='旧队列已发记录计入本轮总额',updated_at=CURRENT_TIMESTAMP WHERE job_id=?",(row['id'],))
    result={'adopted':adopted,'quarantined_count':len(cancelled)}
    if adopted or cancelled:
        db.execute("INSERT INTO rental_events(kind,actor,payload_json) VALUES('launch_legacy_reconciliation','system',?)",(json.dumps(result,ensure_ascii=False),))
    assert_clean_queue(db,campaign)
    return result


def stamp(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def current(db):
    setting=db.execute("SELECT value FROM settings WHERE key='rental_launch_campaign'").fetchone()
    if not setting or not setting['value']:return None
    row=db.execute('SELECT * FROM rental_launch_campaigns WHERE id=?',(setting['value'],)).fetchone()
    if not row:raise RuntimeError('首轮活动配置缺失，已阻止新增外联')
    return dict(row)


def configure(db,local_date,total=200,per_account=10,zone='America/Los_Angeles',start=8,end=18,days=1):
    day=date.fromisoformat(local_date);tz=ZoneInfo(zone)
    if days<1 or total<1 or per_account<1 or not 0<=start<end<=23:raise ValueError('首轮额度或工作时段无效')
    starts=stamp(datetime.combine(day,time(start),tz));ends=stamp(datetime.combine(day+timedelta(days=days-1),time(end),tz))
    ident='opening-'+local_date
    old=db.execute('SELECT * FROM rental_launch_campaigns WHERE id=?',(ident,)).fetchone()
    values=(local_date,zone,starts,ends,total,per_account)
    if old:
        if tuple(old[k]for k in ('local_date','timezone','starts_at','ends_at','max_openings','max_per_account'))!=values:
            raise ValueError('已有活动不能通过重新配置重置额度')
    else:
        db.execute('INSERT INTO rental_launch_campaigns(id,local_date,timezone,starts_at,ends_at,max_openings,max_per_account) VALUES(?,?,?,?,?,?,?)',(ident,*values))
    db.execute("INSERT INTO settings(key,value) VALUES('rental_launch_campaign',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(ident,))
    return ident


def extend(db,campaign_id,total=None,per_account=None,ends_at=None):
    """Raise an existing campaign's durable caps or end time without touching queued work."""
    campaign=db.execute('SELECT * FROM rental_launch_campaigns WHERE id=?',(campaign_id,)).fetchone()
    if not campaign:raise ValueError('首轮活动配置缺失')
    campaign=dict(campaign)
    if campaign['status']=='expired':raise ValueError('已结束的活动不能直接延长')
    updates=[];values=[]
    if total is not None:
        if int(total)<1:raise ValueError('首轮额度无效')
        updates.append('max_openings=?');values.append(int(total))
    if per_account is not None:
        if int(per_account)<1:raise ValueError('单账号额度无效')
        updates.append('max_per_account=?');values.append(int(per_account))
    if ends_at is not None:
        ends_at=str(ends_at)
        try:datetime.strptime(ends_at,'%Y-%m-%d %H:%M:%S')
        except ValueError:raise ValueError('活动结束时间格式无效') from None
        if ends_at<=campaign['starts_at']:raise ValueError('活动结束时间必须晚于开始时间')
        updates.append('ends_at=?');values.append(ends_at)
    if updates:
        db.execute('UPDATE rental_launch_campaigns SET '+','.join(updates)+' WHERE id=?',(*values,campaign['id']))
    return dict(db.execute('SELECT * FROM rental_launch_campaigns WHERE id=?',(campaign['id'],)).fetchone())


def expire(db,campaign,now=None):
    if stamp(now)>=campaign['ends_at']:
        db.execute("UPDATE rental_launch_campaigns SET status='expired',pause_reason='本轮加州工作日已结束，不自动顺延次日' WHERE id=?",(campaign['id'],))
        db.execute("UPDATE mail_jobs SET status='cancelled',error_message='本轮工作日已结束，未继续外联' WHERE status='queued' AND id IN (SELECT job_id FROM rental_launch_openings WHERE campaign_id=?)",(campaign['id'],))
        db.execute("UPDATE rental_launch_openings SET last_status='cancelled',last_error='本轮工作日已结束' WHERE campaign_id=? AND job_id IN (SELECT id FROM mail_jobs WHERE status='cancelled')",(campaign['id'],))
        return True
    return False


def capacity(db,campaign,accounts):
    counts={r['account_id']:r['n']for r in db.execute('SELECT account_id,COUNT(*) n FROM rental_launch_openings WHERE campaign_id=? GROUP BY account_id',(campaign['id'],))}
    remaining=campaign['max_openings']-sum(counts.values())
    return remaining,[aid for aid in accounts if counts.get(aid,0)<campaign['max_per_account']]


def link(db,campaign,job_id,email,account,remaining=None,account_count=None):
    if remaining is None or account_count is None:
        remaining,allowed=capacity(db,campaign,[account])
        if remaining<=0 or account not in allowed:raise ValueError('本轮首封额度已用完')
    elif remaining<=0 or account_count>=campaign['max_per_account']:
        raise ValueError('本轮首封额度已用完')
    db.execute('INSERT INTO rental_launch_openings(campaign_id,recipient,account_id,job_id) VALUES(?,?,?,?)',(campaign['id'],email,account,job_id))


def guard(db,job,now=None):
    if job['external_thread_key']:return
    campaign=current(db)
    if not campaign:
        from .runtime import current_runtime
        if current_runtime.config.get('RENTAL_LAUNCH_REQUIRED'):
            raise CampaignCancelled('本轮额度配置缺失，首封外联保持关闭')
        return
    row=db.execute('SELECT campaign_id,recipient,account_id FROM rental_launch_openings WHERE job_id=?',(job['id'],)).fetchone()
    if not row or row['campaign_id']!=campaign['id']:
        raise CampaignCancelled('首封任务未归属当日限额活动，已阻止绕过首轮上限')
    if (row['recipient']!=job['recipients'].strip().lower() or row['account_id']!=job['account_id']
            or job['cc'].strip() or job['bcc'].strip()):
        raise CampaignCancelled('首封实际收件人或发件账号与额度台账不符，禁止额外抄送或密送')
    if campaign['status']=='expired' or expire(db,campaign,now):raise CampaignCancelled('本轮工作时段已结束')
    if campaign['status']=='paused' and not (campaign['resume_after'] and 2<=job['attempts']<=4):
        raise CampaignHold(campaign['pause_reason'])
    if stamp(now)<campaign['starts_at']:raise CampaignHold('等待加州工作时段')


def pause(db,campaign,reason,transient=False,now=None):
    resume=stamp((now or datetime.now(timezone.utc))+timedelta(minutes=30)) if transient else ''
    if campaign['status']!='paused' or campaign['pause_reason']!=reason:
        from .daily_outreach import event
        event(db,'launch.paused',{'reason':reason,'resume_after':resume})
    db.execute("UPDATE rental_launch_campaigns SET status='paused',pause_reason=?,resume_after=? WHERE id=?",(reason,resume,campaign['id']))


def observe(db,job,error=None,now=None):
    opening=db.execute('SELECT campaign_id FROM rental_launch_openings WHERE job_id=?',(job['id'],)).fetchone()
    if not opening:return
    campaign=dict(db.execute('SELECT * FROM rental_launch_campaigns WHERE id=?',(opening['campaign_id'],)).fetchone())
    row=db.execute('SELECT status,delivery_stage,attempts,error_message FROM mail_jobs WHERE id=?',(job['id'],)).fetchone()
    if not row:return
    if isinstance(error,CampaignHold):return
    status='unknown' if row['delivery_stage']=='unknown'else row['status']
    db.execute('UPDATE rental_launch_openings SET last_status=?,last_error=?,last_attempt=? WHERE job_id=?',(status,row['error_message'],row['attempts'],job['id']))
    if isinstance(error,CampaignCancelled) or status=='cancelled':return
    # A circuit break stops NEW recipients immediately. Already attempted jobs
    # retain their original bounded 10/20/30-second retry round.
    result='sent'if status=='sent'else'failed'if status in ('failed','unknown')or error is not None else''
    if not result:return
    from .operation_logs import redact
    db.execute('INSERT INTO rental_launch_events(campaign_id,job_id,attempt,result,detail) VALUES(?,?,?,?,?) ON CONFLICT(campaign_id,job_id,attempt) DO NOTHING',
               (campaign['id'],job['id'],row['attempts'],result,redact(type(error).__name__+': '+str(error)) if error else ''))
    if status=='unknown':
        pause(db,campaign,'出现SMTP提交结果未知；暂停新外联，等待可信投递核对',now=now);return
    if isinstance(error,smtplib.SMTPAuthenticationError) or '535' in str(error) or '认证失败' in str(error):
        pause(db,campaign,'SMTP认证失败；暂停新外联等待账号配置恢复',now=now);return
    recent=db.execute('SELECT e.result,e.job_id FROM rental_launch_events e JOIN '
        '(SELECT job_id,MAX(id) latest_id FROM rental_launch_events WHERE campaign_id=? AND id>? GROUP BY job_id) latest '
        'ON e.id=latest.latest_id ORDER BY e.id DESC LIMIT 20',(campaign['id'],campaign['failure_baseline_id'])).fetchall()
    distinct=[];seen=set()
    for item in recent:
        if item['job_id']not in seen:distinct.append(item['result']);seen.add(item['job_id'])
    if (len(distinct)>=3 and distinct[:3]==['failed']*3)or sum(r=='failed'for r in distinct)>=5:
        pause(db,campaign,'连续3个首封任务失败或最近20个中累计5个失败；已自动暂停新外联',transient=True,now=now)


def maybe_resume(app,db,campaign,now=None):
    if campaign['status']!='paused' or not campaign['resume_after'] or stamp(now)<campaign['resume_after']:return
    from .mailer import test_account
    account=db.execute('SELECT * FROM mail_accounts ORDER BY id LIMIT 1').fetchone()
    try:
        if not account or not test_account(account,timeout=10):raise RuntimeError('SMTP探测未通过')
        if campaign['pause_reason'].startswith('自动回复'):
            from .rentflow_agent.llm_client import OpenAICompatibleClient
            client=OpenAICompatibleClient(timeout=30,connect_retries=0)
            if client.complete([{'role':'user','content':'Return only JSON: {"ready":true}'}]).get('ready')is not True:
                raise RuntimeError('模型探测未通过')
    except Exception:
        db.execute('UPDATE rental_launch_campaigns SET resume_after=? WHERE id=?',(stamp((now or datetime.now(timezone.utc))+timedelta(minutes=30)),campaign['id']))
        return
    baseline=db.execute('SELECT COALESCE(MAX(id),0) n FROM rental_launch_events WHERE campaign_id=?',(campaign['id'],)).fetchone()['n']
    reply_baseline=db.execute('SELECT COALESCE(MAX(id),0) n FROM auto_reply_messages').fetchone()['n']
    db.execute("UPDATE rental_launch_campaigns SET status='running',pause_reason='',resume_after='',failure_baseline_id=?,reply_failure_baseline_id=? WHERE id=?",(baseline,reply_baseline,campaign['id']))
    from .daily_outreach import event
    event(db,'launch.resumed',{'reason':'冷却结束，连接探测通过后自动恢复'})


def recover_from_monitor(app,now=None):
    """Probe outside a write transaction, then compare-and-set the same pause.

    This path does not depend on the Celery mailbox-poll queue being responsive.
    A newer/harder pause always wins over an old successful probe.
    """
    from .db import get_db,begin_write
    db=get_db();campaign=current(db)
    if not campaign or campaign['status']!='paused' or not campaign['resume_after'] or stamp(now)<campaign['resume_after']:db.commit();return False
    account=db.execute('SELECT * FROM mail_accounts ORDER BY id LIMIT 1').fetchone();db.commit()
    passed=False;detail=''
    try:
        from .mailer import test_account
        if not account or not test_account(account,timeout=10):raise RuntimeError('SMTP探测未通过')
        if campaign['pause_reason'].startswith('自动回复'):
            from .rentflow_agent.llm_client import OpenAICompatibleClient
            if OpenAICompatibleClient(timeout=30,connect_retries=0).complete([{'role':'user','content':'Return only JSON: {"ready":true}'}]).get('ready')is not True:raise RuntimeError('模型探测未通过')
        passed=True
    except Exception as exc:detail=type(exc).__name__
    begin_write(db)
    latest=current(db)
    if not latest or any(latest[k]!=campaign[k]for k in ('status','pause_reason','resume_after')):
        db.rollback();return False
    from .daily_outreach import event
    if passed:
        baseline=db.execute('SELECT COALESCE(MAX(id),0) n FROM rental_launch_events WHERE campaign_id=?',(campaign['id'],)).fetchone()['n']
        replies=db.execute('SELECT COALESCE(MAX(id),0) n FROM auto_reply_messages').fetchone()['n']
        db.execute("UPDATE rental_launch_campaigns SET status='running',pause_reason='',resume_after='',failure_baseline_id=?,reply_failure_baseline_id=? WHERE id=?",(baseline,replies,campaign['id']))
        event(db,'launch.resumed',{'reason':'独立监控冷却探测通过，恢复新外联'})
    else:
        due=stamp((now or datetime.now(timezone.utc))+timedelta(minutes=30))
        db.execute('UPDATE rental_launch_campaigns SET resume_after=? WHERE id=?',(due,campaign['id']))
        event(db,'launch.probe_failed',{'reason':'独立监控探测未通过：'+detail,'resume_after':due})
    db.commit();return passed


def check_reply_health(db,campaign,now=None):
    if db.execute("SELECT 1 FROM rental_launch_openings o JOIN mail_jobs j ON j.id=o.job_id WHERE o.campaign_id=? AND j.delivery_stage='unknown' LIMIT 1",(campaign['id'],)).fetchone():
        pause(db,campaign,'首封出现投递结果未知，暂停新外联等待可信核对',now=now);return
    rows=db.execute("SELECT status,delivery_stage,error_message,retry_count FROM auto_reply_messages WHERE received_at>=? AND id>? ORDER BY id DESC LIMIT 20",(campaign['starts_at'],campaign['reply_failure_baseline_id'])).fetchall()
    if any(r['delivery_stage']=='unknown'for r in rows):
        pause(db,campaign,'自动回复出现投递结果未知，暂停新外联等待可信核对',now=now)
    elif campaign['status']!='paused' and any(r['status']=='retrying' and r['retry_count']>=4 and r['error_message'].startswith('模型或接口链路暂时故障')for r in rows):
        pause(db,campaign,'自动回复模型短重试已耗尽，暂停新外联并等待模型及邮箱探测恢复',transient=True,now=now)
    elif sum(r['status']=='failed'for r in rows)>=3 and campaign['status']!='paused':
        pause(db,campaign,'自动回复最近20封中3封处理失败，暂停新外联并等待模型及邮箱探测恢复',transient=True,now=now)


def summary(db):
    campaign=current(db)
    if not campaign:return None
    totals={r['actual_status']:r['n']for r in db.execute("SELECT CASE WHEN j.delivery_stage='unknown' THEN 'unknown' ELSE COALESCE(j.status,o.last_status) END actual_status,COUNT(*) n FROM rental_launch_openings o LEFT JOIN mail_jobs j ON j.id=o.job_id WHERE o.campaign_id=? GROUP BY CASE WHEN j.delivery_stage='unknown' THEN 'unknown' ELSE COALESCE(j.status,o.last_status) END",(campaign['id'],))}
    return {**campaign,'reserved':sum(totals.values()),'sent':totals.get('sent',0),
            'queued':totals.get('queued',0),'failed':totals.get('failed',0),'unknown':totals.get('unknown',0),
            'per_account':[dict(r)for r in db.execute('SELECT account_id,COUNT(*) n FROM rental_launch_openings WHERE campaign_id=? GROUP BY account_id ORDER BY account_id',(campaign['id'],))]}
