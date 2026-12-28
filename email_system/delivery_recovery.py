"""Settle ambiguous SMTP submissions only from a configured trusted connector.

A missing message in Sent is not proof of non-delivery. No mailbox probing or
resending occurs here; rejected receipts return the original task to its worker.
"""
import json


def install(db):
    db.execute('''CREATE TABLE IF NOT EXISTS mail_delivery_receipts (
        account_id INTEGER NOT NULL, outbound_id TEXT NOT NULL, provider TEXT NOT NULL,
        external_id TEXT NOT NULL, payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(account_id,outbound_id),UNIQUE(provider,external_id))''')
    # Preserve legacy ambiguous records, using a stable state rather than UI text.
    db.execute("UPDATE mail_jobs SET delivery_stage='unknown' WHERE status='failed' AND error_message LIKE '%投递结果待确认%'")


def receive(app,db,payload):
    from .operating_mode import local_only
    if local_only(app):raise ValueError('隔离模式不接收正式投递回执')
    fields={'account_id','outbound_id','provider','external_id','result','evidence'}
    if not isinstance(payload,dict) or set(payload)!=fields:raise ValueError('投递回执字段无效')
    if not app.config.get('MAIL_DELIVERY_RECEIPT_PROVIDER') or payload['provider']!=app.config['MAIL_DELIVERY_RECEIPT_PROVIDER']:
        raise ValueError('投递核对服务尚未配置或来源不符')
    if type(payload['account_id']) is not int or payload['result'] not in {'accepted','not_submitted'}:raise ValueError('回执结果无效')
    if any(not isinstance(payload[k],str) or not payload[k].strip() or len(payload[k])>300 for k in ('outbound_id','provider','external_id','evidence')):
        raise ValueError('缺少可核对的服务日志编号或依据')
    encoded=json.dumps(payload,sort_keys=True,ensure_ascii=False,allow_nan=False)
    prior=db.execute('SELECT payload_json FROM mail_delivery_receipts WHERE (account_id=? AND outbound_id=?) OR (provider=? AND external_id=?)',
                     (payload['account_id'],payload['outbound_id'],payload['provider'],payload['external_id'])).fetchone()
    if prior:
        if prior['payload_json']!=encoded:raise ValueError('投递回执发生冲突')
        return {'duplicate':True}
    args=(payload['account_id'],payload['outbound_id'])
    job=db.execute('SELECT * FROM mail_jobs WHERE account_id=? AND outbound_id=?',args).fetchone()
    reply=db.execute('SELECT * FROM auto_reply_messages WHERE account_id=? AND outbound_id=?',args).fetchone()
    if bool(job)==bool(reply):raise ValueError('回执必须对应唯一投递记录')
    row=job or reply
    if not (row['status']=='uncertain' or (job and row['status']=='failed' and row['delivery_stage']=='unknown')):
        raise ValueError('该投递不处于结果未知状态')
    accepted=payload['result']=='accepted'
    if job:
        db.execute("UPDATE mail_jobs SET status=?,delivery_stage=?,error_message='',scheduled_at=CURRENT_TIMESTAMP,sent_at=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE sent_at END WHERE id=?",
                   ('sent' if accepted else 'queued','accepted' if accepted else 'prepared',accepted,row['id']))
        if accepted:
            db.execute("UPDATE rental_tasks SET status='queued' WHERE job_id=? AND status='uncertain'",(row['id'],))
            if row['external_thread_key']:
                db.execute("UPDATE auto_reply_threads SET expected_id=?,reply_count=reply_count+1,last_replied_at=CURRENT_TIMESTAMP WHERE account_id=? AND thread_key=?",
                           (row['outbound_id'],row['account_id'],row['external_thread_key']))
                from .rental_application import delivered
                delivered(db,row['account_id'],row['external_thread_key'],job_id=row['id'])
            else:
                db.execute("INSERT INTO auto_reply_threads(account_id,thread_key,peer,expected_id,state,external_case_id) VALUES(?,?,?,?,'waiting_customer',?) ON CONFLICT(account_id,thread_key) DO NOTHING",
                           (row['account_id'],row['outbound_id'],row['recipients'].strip().lower(),row['outbound_id'],row['external_case_id']))
            from .rental_workflow import after_sent
            after_sent(app,db,row['account_id'],row['external_thread_key'] or row['outbound_id'],row['recipients'],row['id'])
        else:
            db.execute("UPDATE rental_tasks SET status='queued',note='服务日志确认未提交，原任务自动恢复' WHERE job_id=? AND status IN ('queued','blocked','uncertain')",(row['id'],))
    else:
        decision=json.loads(row['evidence_json'] or '{}')
        db.execute("UPDATE auto_reply_messages SET status=?,delivery_stage=?,next_retry_at=CURRENT_TIMESTAMP,error_message='',replied_at=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE replied_at END WHERE id=?",
                   ('replied' if accepted else 'retrying','accepted' if accepted else 'prepared',accepted,row['id']))
        # Do not undo an operator pause, suppression, or a newer response.
        newer=db.execute("SELECT 1 FROM auto_reply_messages WHERE account_id=? AND thread_key=? AND id>? AND status='replied'",
                         (row['account_id'],row['thread_key'],row['id'])).fetchone()
        if not newer:
            db.execute("UPDATE auto_reply_threads SET state=?,pending_id=?,expected_id=?,reply_count=reply_count+?,updated_at=CURRENT_TIMESTAMP WHERE account_id=? AND thread_key=? AND manual_handoff=0 AND state<>'paused'",
                       ('waiting_customer' if accepted else 'processing','' if accepted else row['message_id'],row['outbound_id'] if accepted else row['parent_id'],int(accepted),row['account_id'],row['thread_key']))
        if accepted:
            from .rental_application import delivered
            from .rental_fulfillment import record_documents_delivered
            from .rental_workflow import after_sent
            delivered(db,row['account_id'],row['thread_key'],message_key=row['message_id'])
            record_documents_delivered(db,row['account_id'],row['thread_key'],row['message_id'],decision.get('application_documents',[]))
            after_sent(app,db,row['account_id'],row['thread_key'],row['sender'])
    from .mail_problems import finish
    finish(db,'job' if job else 'reply',row['id'])
    from .events import enqueue_event
    enqueue_event(db,'mail.delivery_reconciled',{'account_id':row['account_id'],'outbound_id':row['outbound_id'],'result':payload['result']})
    db.execute('INSERT INTO mail_delivery_receipts(account_id,outbound_id,provider,external_id,payload_json) VALUES(?,?,?,?,?)',
               (*args,payload['provider'],payload['external_id'],encoded))
    return {'duplicate':False,'result':payload['result']}
