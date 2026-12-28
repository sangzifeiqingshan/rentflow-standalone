"""Explicit synthetic delivery scope. Never available to normal or recovery apps."""
import copy
import json
import secrets
import threading
from functools import wraps
from contextlib import contextmanager
from contextvars import ContextVar
from email.message import EmailMessage
from email.utils import format_datetime
from datetime import datetime,timezone

_scope=ContextVar('local_simulation',default=None)
_lock=threading.RLock()


def serialized(function):
    @wraps(function)
    def wrapped(*args,**kwargs):
        with _lock:return function(*args,**kwargs)
    return wrapped


def active(app):
    if _scope.get() is None:return False
    require_demo(app)
    return True


def require_demo(app):
    if (not app.config.get('DEMO_MODE') or not app.config.get('TESTING') or app.config.get('DATABASE_URL')
            or app.config.get('RENTAL_OPERATING_MODE')!='local_review'):
        raise ValueError('完整收发演练只允许在隔离的本地演示实例中运行')


@contextmanager
def scope(app,account_id,raw,down=False,profile=None):
    require_demo(app)
    payload={'account_id':account_id,'extraction':copy.deepcopy(raw),'down':down,'outbox':[],'profile':profile}
    token=_scope.set(payload)
    try:yield payload
    finally:_scope.reset(token)


def model_result():
    current=_scope.get()
    if current is None:return None
    from .runtime import current_runtime
    require_demo(current_runtime)
    return copy.deepcopy(current['extraction'])


def policy_override():
    current=_scope.get()
    if not current or not current.get('profile'):return {}
    from .runtime import current_runtime
    require_demo(current_runtime)
    return {'company_profile':current['profile']}


def capture(account,job):
    current=_scope.get()
    if current is None:return False
    from .runtime import current_runtime
    require_demo(current_runtime)
    from .mailer import build_message
    if account['id']!=current['account_id'] or account['email_address']!='tenant@simulation.test':raise ValueError('演练不允许使用真实账号')
    message,targets=build_message(account,job)
    if any(not address.lower().endswith('@simulation.test') for address in targets):raise ValueError('本地演练不允许真实收件人')
    if current['down']:raise ConnectionError('本地合成故障：模拟SMTP服务暂时中断')
    current['outbox'].append({'message_id':str(message['Message-ID']),'parent_id':str(message.get('In-Reply-To','')),
        'body':(message.get_body(preferencelist=('plain',)).get_content() if message.is_multipart() else message.get_content()),'subject':str(message['Subject']),'recipient':','.join(targets)})
    return True


@serialized
def create(db,app,label,with_profile=False):
    require_demo(app)
    label=str(label).strip()
    if not label or len(label)>150:raise ValueError('请填写演练名称，最多150字')
    account=db.execute("SELECT * FROM mail_accounts WHERE email_address='tenant@simulation.test'").fetchone()
    if account and account['smtp_host']!='smtp.invalid':raise ValueError('演练账号与已有配置冲突，拒绝覆盖')
    if not account:
        from .security import encrypt_secret
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('本地收发演练','tenant@simulation.test','smtp.invalid',587,'starttls','tenant@simulation.test',?)",(encrypt_secret('synthetic-only'),))
        account=db.execute("SELECT * FROM mail_accounts WHERE email_address='tenant@simulation.test'").fetchone()
    ident=secrets.token_hex(10);peer='landlord-'+ident+'@simulation.test'
    from .rental_contacts import save_contact
    save_contact(db,peer,'演练：'+label,'America/New_York',account['id'],source='local_simulation')
    db.execute('INSERT INTO local_simulation_runs(id,label,peer,account_id) VALUES(?,?,?,?)',(ident,label,peer,account['id']))
    if with_profile:db.execute('INSERT INTO settings(key,value) VALUES(?,?)',('simulation_profile:'+ident,'[LOCAL SIMULATION ONLY] Synthetic Tenant B LLC. This is fictional application information for a local test, not a real company or application.'))
    db.commit()
    return ident


@serialized
def deliver(db,app,ident,scenario_name,key,down=False,retry=False):
    require_demo(app)
    run=db.execute('SELECT * FROM local_simulation_runs WHERE id=?',(ident,)).fetchone()
    if not run:raise ValueError('演练不存在')
    if not isinstance(key,str) or not key or len(key)>80:raise ValueError('请求编号无效')
    from .trial_scenarios import scenario
    from .auto_reply import _handle_message
    account=db.execute('SELECT * FROM mail_accounts WHERE id=?',(run['account_id'],)).fetchone()
    if retry:
        pending=db.execute("SELECT * FROM auto_reply_messages WHERE account_id=? AND sender=? AND status='retrying' ORDER BY id DESC LIMIT 1",(account['id'],run['peer'])).fetchone()
        if not pending:raise ValueError('没有等待重试的演练邮件')
        saved=db.execute('SELECT * FROM local_simulation_inputs WHERE message_id=?',(pending['message_id'],)).fetchone()
        raw=json.loads(saved['extraction_json']);message_id=pending['message_id'];wire=None
        # Explicit synthetic clock advance, scoped to this run's one message.
        db.execute("UPDATE auto_reply_messages SET next_retry_at='2000-01-01 00:00:00' WHERE id=?",(pending['id'],))
    else:
        content,raw=scenario(scenario_name)
        message_id='<sim-'+ident+'-'+key+'@simulation.test>'
        old=db.execute('SELECT * FROM local_simulation_inputs WHERE message_id=?',(message_id,)).fetchone()
        if old:
            if old['scenario']!=scenario_name:raise ValueError('同一请求不能替换场景')
            return
        if db.execute("SELECT 1 FROM auto_reply_messages WHERE account_id=? AND sender=? AND status IN ('processing','retrying')",(account['id'],run['peer'])).fetchone():raise ValueError('请先处理此前待重试邮件')
        previous=db.execute('SELECT outbound_id FROM auto_reply_messages WHERE account_id=? AND sender=? ORDER BY id DESC LIMIT 1',(account['id'],run['peer'])).fetchone()
        parent=previous['outbound_id'] if previous else ''
        message=EmailMessage();message['From']=run['peer'];message['To']=account['email_address'];message['Subject']='[本地演练] '+run['label'];message['Message-ID']=message_id
        message['Date']=format_datetime(datetime.now(timezone.utc))
        if parent:message['In-Reply-To']=parent;message['References']=parent
        message.set_content(content);wire=message.as_bytes()
        db.execute('INSERT INTO local_simulation_inputs(message_id,run_id,scenario,extraction_json) VALUES(?,?,?,?)',(message_id,ident,scenario_name,json.dumps(raw)))
    db.execute("UPDATE send_limits SET available_at=0,owner='' WHERE account_id=?",(account['id'],))
    db.commit()
    profile=db.execute('SELECT value FROM settings WHERE key=?',('simulation_profile:'+ident,)).fetchone()
    with scope(app,account['id'],raw,down,profile['value'] if profile else None) as local:
        _handle_message(app,account,wire,message_id)
    for output in local['outbox']:
        db.execute('''INSERT INTO local_simulation_outbox(run_id,message_id,parent_id,body,subject,recipient)
            VALUES(?,?,?,?,?,?) ON CONFLICT(message_id) DO NOTHING''',(ident,output['message_id'],output['parent_id'],output['body'],output['subject'],output['recipient']))
    from .landlord_knowledge import backfill_live
    backfill_live(db)
    row=db.execute('SELECT * FROM auto_reply_messages WHERE account_id=? AND message_id=?',(account['id'],message_id)).fetchone()
    if row:
        detail={'uid':1000000+row['id'],'subject':row['subject'],'sender':run['peer'],'date':row['received_at'],
            'body':row['question'],'message_id':row['message_id'],'in_reply_to':row['parent_id'],'references':row['thread_key'],
            'attachments':[],'questions':[],'materials':[],'information':[{'text':'本地合成来信，非真实房东信息','source':'模拟正文'}]}
        db.execute("INSERT INTO inbox_sync_messages(account_id,uid_validity,message_uid,status,result_json) VALUES(?,1,?,'done',?) ON CONFLICT(account_id,uid_validity,message_uid) DO UPDATE SET result_json=excluded.result_json",(account['id'],detail['uid'],json.dumps(detail,ensure_ascii=False)))
    db.commit()


def snapshot(db,app,ident=''):
    require_demo(app)
    runs=[dict(r) for r in db.execute('SELECT * FROM local_simulation_runs ORDER BY created_at DESC,id DESC LIMIT 100')]
    ident=ident or (runs[0]['id'] if runs else '')
    run=next((r for r in runs if r['id']==ident),None)
    if ident and not run:raise ValueError('演练不存在')
    data={'runs':runs,'selected':run,'messages':[],'outbox':[],'cases':[],'problems':[]}
    if run:
        data['messages']=[dict(r) for r in db.execute('SELECT id,message_id,question,reply_body,status,error_message,next_retry_at,retry_count,thread_key FROM auto_reply_messages WHERE account_id=? AND sender=? ORDER BY id',(run['account_id'],run['peer']))]
        data['outbox']=[dict(r) for r in db.execute('SELECT * FROM local_simulation_outbox WHERE run_id=? ORDER BY id',(ident,))]
        from .rental_application import view
        data['cases']=[view(r) for r in db.execute('SELECT * FROM rental_application_cases WHERE account_id=? AND recipient=? ORDER BY id',(run['account_id'],run['peer']))]
        from .mail_problems import pending
        ids={r['id'] for r in data['messages']};data['problems']=[r for r in pending(db) if r['kind']=='reply' and r['source_id'] in ids]
        from .follow_up import contact_rental_progress
        data['board']=contact_rental_progress(db,run['account_id'],run['peer'])
        data['archive_count']=db.execute('SELECT COUNT(*) n FROM landlord_archive_messages WHERE landlord_email=?',(run['peer'],)).fetchone()['n']
    return data
