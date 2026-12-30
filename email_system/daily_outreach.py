"""California calendar-day outreach slots; ordinary conversation replies are exempt."""
from datetime import datetime,timezone,timedelta
from zoneinfo import ZoneInfo
import json
from .runtime import current_runtime

ZONE=ZoneInfo('America/Los_Angeles')
ACTIVE="state IN ('reserved','sent','uncertain')"


def enabled():
    return current_runtime.config.get('OUTREACH_DAILY_LIMIT_ENABLED',False) and not current_runtime.config.get('MAIL_TEST_MODE',False)


def clock(now=None):
    now=now or datetime.now(timezone.utc)
    return now,now.astimezone(ZONE).date().isoformat()


def next_day(now):
    local=now.astimezone(ZONE)+timedelta(days=1)
    due=local.replace(hour=8,minute=0,second=0,microsecond=0)
    while due.weekday()>=5:due+=timedelta(days=1)
    return due.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def event(db,kind,payload):
    db.execute('INSERT INTO rental_events(kind,actor,payload_json) VALUES(?,?,?)',(kind,'system',json.dumps(payload,ensure_ascii=False)))


def eligible(db,job,recipients,now=None):
    if not enabled():return True
    now,day=clock(now);reason='';scope='recipient'
    slots=[db.execute('SELECT * FROM outreach_daily_limits WHERE local_day=? AND recipient=?',(day,email)).fetchone()for email in recipients]
    if any(row and row['state']!='released' and row['job_id']!=job['id']for row in slots):reason='该收件邮箱在加州当日已有首询或投递待确认，顺延下一工作日'
    owned=sum(bool(row and row['job_id']==job['id'] and row['state']!='released')for row in slots)
    if not reason and owned<len(recipients):
        total=db.execute('SELECT COUNT(*) n FROM outreach_daily_limits WHERE local_day=? AND '+ACTIVE,(day,)).fetchone()['n']
        account=db.execute('SELECT COUNT(*) n FROM outreach_daily_limits WHERE local_day=? AND account_id=? AND '+ACTIVE,(day,job['account_id'])).fetchone()['n']
        if total+len(recipients)-owned>current_runtime.config['OUTREACH_DAILY_TOTAL']:reason='加州当日首询总额度已用完';scope='all'
        elif account+len(recipients)-owned>current_runtime.config['OUTREACH_DAILY_PER_ACCOUNT']:reason='该发件账号加州当日首询额度已用完';scope='account'
    if not reason:return True
    due=next_day(now)
    where="status='queued' AND scheduled_at<? AND external_thread_key='' AND (campaign_send=1 OR scheduled_inquiry=1)";args=[due,reason,due]
    if scope=='account':where+=' AND account_id=?';args.append(job['account_id'])
    elif scope=='recipient':where+=' AND LOWER(recipients)=?';args.append(job['recipients'].lower())
    changed=db.execute('UPDATE mail_jobs SET scheduled_at=?,error_message=? WHERE '+where,tuple(args))
    if changed.rowcount:event(db,'outreach_daily.deferred',{'job_id':job['id'],'reason':reason,'local_day':day,'next_at':due,'queued_count':changed.rowcount})
    return False


def reserve(db,job,recipients,now=None):
    if not enabled():return
    now,day=clock(now)
    for email in recipients:
        db.execute("INSERT INTO outreach_daily_limits(local_day,recipient,job_id,account_id,state) VALUES(?,?,?,?,'reserved') ON CONFLICT(local_day,recipient) DO UPDATE SET job_id=excluded.job_id,account_id=excluded.account_id,state='reserved',updated_at=CURRENT_TIMESTAMP WHERE outreach_daily_limits.state='released' OR outreach_daily_limits.job_id=excluded.job_id",(day,email,job['id'],job['account_id']))
        row=db.execute('SELECT job_id FROM outreach_daily_limits WHERE local_day=? AND recipient=?',(day,email)).fetchone()
        if row['job_id']!=job['id']:raise RuntimeError('每日收件人名额竞争，已阻止重复提交')
        # Future senders stay queued; no duplicate task is discarded.
        db.execute("UPDATE mail_jobs SET scheduled_at=? WHERE status='queued' AND id<>? AND LOWER(recipients)=? AND external_thread_key='' AND (campaign_send=1 OR scheduled_inquiry=1) AND scheduled_at<?",(next_day(now),job['id'],email,next_day(now)))


def finish(db,job,success=False,uncertain=False):
    state='sent'if success else'uncertain'if uncertain else'released'
    db.execute("UPDATE outreach_daily_limits SET state=?,updated_at=CURRENT_TIMESTAMP WHERE job_id=? AND state='reserved'",(state,job['id']))


def backfill(db):
    """Explicit maintenance: retain accepted/unknown history, never enqueue or resend."""
    from .outreach_quota import recipients
    rows=db.execute("SELECT * FROM mail_jobs WHERE external_thread_key='' AND (campaign_send=1 OR scheduled_inquiry=1) AND (status='sent' OR delivery_stage='unknown') ORDER BY id").fetchall()
    for job in rows:
        timestamp=job['sent_at']or job['started_at']or job['created_at']
        day=datetime.fromisoformat(timestamp).replace(tzinfo=timezone.utc).astimezone(ZONE).date().isoformat()
        for address in recipients(job):
            db.execute('INSERT INTO outreach_daily_limits(local_day,recipient,job_id,account_id,state) VALUES(?,?,?,?,?) ON CONFLICT(local_day,recipient) DO NOTHING',(day,address,job['id'],job['account_id'],'sent'if job['status']=='sent'else'uncertain'))
    event(db,'outreach_daily.backfill',{'jobs_checked':len(rows)})
    return len(rows)


def summary(db):
    _,day=clock()
    counts={r['state']:r['n']for r in db.execute('SELECT state,COUNT(*) n FROM outreach_daily_limits WHERE local_day=? GROUP BY state',(day,))}
    return {'enabled':bool(enabled()),'local_day':day,'timezone':'America/Los_Angeles','total_limit':current_runtime.config['OUTREACH_DAILY_TOTAL'],
        'per_account_limit':current_runtime.config['OUTREACH_DAILY_PER_ACCOUNT'],'sent':counts.get('sent',0),'reserved':counts.get('reserved',0),'uncertain':counts.get('uncertain',0),
        'used':sum(counts.get(k,0)for k in ('sent','reserved','uncertain'))}
