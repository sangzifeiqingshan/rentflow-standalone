"""Durable rental operations. Only the mail worker submits queued messages."""
import csv
import io
import json
import re
from datetime import datetime, timedelta, timezone
from email.utils import make_msgid

from .rental_contacts import canonical, event, suppression, suppress
from .rental_location_policy import active_field, render_location_policy
from .rental_requirements import LABELS, QUESTIONS, RequirementsError
from .rental_due import parse_due


def now_utc():
    return datetime.now(timezone.utc)


def stamp(value=None):
    return (value or now_utc()).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def task(db,key,kind,*,root='',case=None,account=None,recipient='',thread='',due=None,status='open',note='',payload=None,max_attempts=2):
    db.execute('''INSERT INTO rental_tasks(task_key,root_key,case_id,account_id,recipient,thread_key,
        kind,status,due_at,note,payload_json,max_attempts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(task_key) DO NOTHING''',(key,root,case,account,recipient,thread,kind,status,
        stamp(due),note,json.dumps(payload or {},ensure_ascii=False),max_attempts))


def record_turn(app,db,root,message_key,state,output,inbound_id=None):
    from .rental_autonomy import enabled as autonomous
    rows=db.execute('SELECT * FROM rental_application_cases WHERE root_key=? OR conversation_key=?',(root,root)).fetchall()
    # Any real incoming message supersedes a queued silence reminder.
    db.execute("UPDATE rental_tasks SET status='superseded',updated_at=CURRENT_TIMESTAMP WHERE root_key=? AND kind='no_reply' AND status IN ('open','queued','blocked')",(root,))
    if autonomous():db.execute("UPDATE rental_tasks SET status='superseded',note='已收到新来信，按最新条件重新准备申请信息' WHERE root_key=? AND kind IN ('auto_application','auto_documents') AND status IN ('open','queued','blocked')",(root,))
    metadata=output['metadata']
    if output.get('human_control') and rows:
        row=rows[0]
        task(db,f'contact_review:{root}:{message_key}','contact_review',root=root,case=row['id'],
             account=row['account_id'],recipient=row['recipient'],thread=row['thread_key'],
             note=metadata.get('control_reason','对方请求人工处理'),payload={'message_key':message_key})
    if output.get('scope_ambiguous') and rows:
        row=rows[0]
        task(db,f'office_scope:{root}:{message_key}','office_scope',root=root,account=row['account_id'],recipient=row['recipient'],
             note='已自动询问本轮各项报价分别属于哪一间办公室；保留旧办公室已核实的条件')
    if output['stop_contact']:
        if rows:suppress(db,metadata['stop_scope'],rows[0]['recipient'] if metadata['stop_scope']=='contact' else root,'对方明确要求停止联系')
        if rows and metadata.get('control_reason'):
            row=rows[0]
            task(db,f'contact_review:{root}:{message_key}','contact_review',root=root,case=row['id'],
                 account=row['account_id'],recipient=row['recipient'],thread=row['thread_key'],note=metadata['control_reason'])
    for row in rows:
        if row['last_message_key']!=message_key:continue
        child=json.loads(row['state_json']);decision=json.loads(row['plan_json'])
        from .rental_promises import settle
        settle(db,row,child,message_key)
        if decision['status']=='withdrawn' and metadata['stop_scope']=='office':
            suppress(db,'office',row['conversation_key'],'对方要求停止此办公室的沟通')
        if row['status'] in {'ready_for_application','review_required'}:
            task(db,f"handoff:{row['id']}",'handoff',root=root,case=row['id'],account=row['account_id'],
                 recipient=row['recipient'],thread=row['thread_key'],due=now_utc()+timedelta(hours=24),
                 note='24小时内认领并检查报价、材料和例外；接手不等于成交')
        zone_row=db.execute('SELECT timezone FROM rental_contacts WHERE email=?',(row['recipient'],)).fetchone()
        zone=zone_row['timezone'] if zone_row else ''
        if child.get('intent')=='wait' and not child.get('commitments'):
            task(db,f'wait:{root}:{message_key}','promise',root=root,case=row['id'],account=row['account_id'],thread=row['thread_key'],recipient=row['recipient'],status='blocked',payload={'source_message_key':str(message_key)},
                 note='对方要求等待，尚无明确再次联系时间；请人工明确期限后处理')
            if autonomous():db.execute("UPDATE rental_tasks SET status='open',due_at=?,note='按默认48小时等待后自动跟进' WHERE task_key=?",(stamp(now_utc()+timedelta(hours=48)),f'wait:{root}:{message_key}'))
        for index,item in enumerate(child.get('commitments',[])):
            due=parse_due(item['evidence'],zone)
            if autonomous() and not due:due=now_utc()+timedelta(hours=48)
            task(db,f"promise:{row['id']}:{message_key}:{index}",'promise',root=root,case=row['id'],account=row['account_id'],
                 recipient=row['recipient'],thread=row['thread_key'],due=due,status='open' if due else 'blocked',
                 note=item['evidence'] if due else '承诺时间或联系人时区待人工明确：'+item['evidence'],payload={**item,'source_message_key':str(message_key)})
            material_type={'walkthrough_video':'interior_video','exterior_video':'exterior_video',
                'door_sign_video':'company_sign_outdoor','independent_water_bill':'water_bill',
                'independent_electricity_bill':'electricity_bill','garbage_bill':'garbage_bill','internet_bill':'internet_bill'}.get(item['field'])
            if material_type:
                db.execute("INSERT INTO rental_materials(case_id,material_type,status,evidence,due_at) VALUES(?,?,'promised',?,?) ON CONFLICT(case_id,material_type,filename) DO NOTHING",(row['id'],material_type,item['evidence'],stamp(due) if due else ''))
        for field,item in child.get('conditions',{}).items():
            task(db,f"condition:{row['id']}:{field}",'condition',root=root,case=row['id'],recipient=row['recipient'],
                 status='blocked',note=f"{LABELS[field]}有前置条件：{item['evidence']}",payload=item)
        for field in ('video_fee','mail_fee'):
            quote=child.get('facts',{}).get(field)
            if quote:
                def signature(value):
                    return sorted((str(i.get('scope')),i.get('amount'),str(i.get('currency')),str(i.get('unit','')).strip().casefold())
                                  for i in value.get('items',[]))
                latest=db.execute("SELECT payload_json,status FROM rental_tasks WHERE case_id=? AND kind IN ('fee_decision','auto_fee') AND task_key LIKE ? ORDER BY id DESC LIMIT 1",
                                  (row['id'],f"fee:{row['id']}:{field}:%")).fetchone()
                if latest and latest['status'] not in {'superseded','cancelled'}:
                    old_quote=json.loads(latest['payload_json']).get('quote',{}).get('value',{})
                    if signature(old_quote)==signature(quote['value']):continue
                prefix=f"fee:{row['id']}:{field}:"
                db.execute("UPDATE rental_tasks SET status='superseded',note='对方报价已更新，旧决定不适用于新报价' WHERE case_id=? AND kind IN ('fee_decision','auto_fee') AND task_key LIKE ? AND task_key<>? AND status IN ('open','blocked','done')",(row['id'],prefix+'%',prefix+quote.get('message_key','')))
                if autonomous():
                    accepted=field in child.get('automation',{}).get('accepted_service_quotes',{})
                    task(db,f"fee:{row['id']}:{field}:{quote.get('message_key','')}",'auto_fee',root=root,case=row['id'],
                         recipient=row['recipient'],status='done' if accepted else 'open',note='按预设上限自动接受报价' if accepted else '自动还价或澄清计费方式',
                         payload={'field':field,'quote':quote,'stage':'auto_accepted' if accepted else 'auto_negotiating'})
                else:
                    task(db,f"fee:{row['id']}:{field}:{quote.get('message_key','')}",'fee_decision',root=root,case=row['id'],
                         recipient=row['recipient'],note='已记录对方报价；我方尚未同意，需负责人决定',payload={'field':field,'quote':quote,'stage':'awaiting_our_decision'})
        if inbound_id and len(rows)==1:
            for attachment in db.execute("SELECT id,filename FROM external_attachments WHERE inbound_id=? AND direction='received'",(inbound_id,)):
                db.execute("INSERT INTO rental_materials(case_id,material_type,status,attachment_id,filename,evidence) VALUES(?,'unclassified','received_unverified',?,?,?) ON CONFLICT(case_id,material_type,filename) DO UPDATE SET attachment_id=excluded.attachment_id,status='received_unverified',verified_by='',evidence=excluded.evidence,updated_at=CURRENT_TIMESTAMP",
                    (row['id'],attachment['id'],attachment['filename'],'已收到邮件附件，尚未核验内容与办公室归属'))
                event(db,'material.received',{'attachment_id':attachment['id'],'filename':attachment['filename']},root,row['id'])
        from .landlord_knowledge import archive_case
        archive_case(db,row)
        event(db,'turn.recorded',{'message_key':message_key,'status':row['status'],'issues':child.get('validation_issues',[])},root,row['id'])


def note_manual_inbound(db,thread,message_key,inbound_id):
    """Receive and surface later mail while the automatic reply remains paused."""
    rows=db.execute('SELECT * FROM rental_application_cases WHERE account_id=? AND thread_key=?',
                    (thread['account_id'],thread['thread_key'])).fetchall()
    for row in rows:
        if row['status'] not in {'ready_for_application','review_required','application_in_progress'} and not thread['manual_handoff']:continue
        db.execute("UPDATE rental_application_cases SET needs_attention='new_mail',last_inbound_at=? WHERE id=?",(stamp(),row['id']))
        task(db,f"human_reply:{row['id']}:{message_key}",'human_reply',root=row['root_key'] or row['conversation_key'],case=row['id'],
             account=row['account_id'],recipient=row['recipient'],thread=row['thread_key'],
             note='人工跟进期间收到新邮件，请查看原文及附件；系统没有自动回复',
             payload={'message_key':message_key,'inbound_id':inbound_id})
        db.execute('UPDATE rental_tasks SET owner=? WHERE task_key=?',(row['assigned_to'],f"human_reply:{row['id']}:{message_key}"))


def after_sent(app,db,account_id,thread_key,recipient,job_id=None):
    roots=db.execute('SELECT DISTINCT root_key FROM rental_application_cases WHERE account_id=? AND thread_key=?',(account_id,thread_key)).fetchall()
    thread=db.execute('SELECT state FROM auto_reply_threads WHERE account_id=? AND thread_key=?',(account_id,thread_key)).fetchone()
    root=roots[0]['root_key'] if roots else f'mail:{account_id}:{thread_key}'
    if job_id:
        application=db.execute("SELECT case_id,payload_json FROM rental_tasks WHERE job_id=? AND kind IN ('auto_application','auto_documents')",(job_id,)).fetchone()
        if application:
            from .rental_autonomy import delivered as auto_delivered
            case=db.execute('SELECT * FROM rental_application_cases WHERE id=?',(application['case_id'],)).fetchone()
            auto_delivered(db,case,case['last_message_key'])
            from .rental_fulfillment import record_documents_delivered
            record_documents_delivered(db,account_id,thread_key,case['last_message_key'],json.loads(application['payload_json']).get('application_documents',[]))
        db.execute("UPDATE rental_tasks SET status='sent',updated_at=CURRENT_TIMESTAMP WHERE job_id=? AND status='queued'",(job_id,))
    from .contact_timezone import fixed_california_hours
    if fixed_california_hours(app.config):return
    if not thread or thread['state'] in {'paused','handoff'} or suppression(db,recipient,root):return
    latest=db.execute('SELECT result_json FROM rentflow_turns WHERE conversation_key=? ORDER BY version DESC LIMIT 1',(root,)).fetchone()
    from .rental_autonomy import enabled as autonomous
    if latest and json.loads(latest['result_json']).get('application_status')=='waiting_options' and not autonomous():return
    offices=db.execute('SELECT status,outcome,conversation_key FROM rental_application_cases WHERE root_key=?',(root,)).fetchall()
    if offices and not any(o['status'] in {'collecting','not_suitable'} and o['outcome'] not in {'leased','lost'}
            and not suppression(db,recipient,root,o['conversation_key']) for o in offices):return
    if db.execute("SELECT 1 FROM rental_tasks WHERE root_key=? AND kind='promise' AND status='blocked'",(root,)).fetchone():return
    limit=int(app.config.get('RENTAL_FOLLOWUP_MAX_ATTEMPTS',2))
    if limit<=0:return
    count=db.execute("SELECT COUNT(*) AS n FROM rental_tasks WHERE root_key=? AND kind='no_reply' AND status='sent'",(root,)).fetchone()['n']
    if count>=limit:return
    if db.execute("SELECT 1 FROM rental_tasks WHERE root_key=? AND kind='no_reply' AND status IN ('open','queued','blocked')",(root,)).fetchone():return
    # Respect a promised deadline before sending a silence reminder.
    due=now_utc()+timedelta(hours=int(app.config.get('RENTAL_FOLLOWUP_HOURS',48)))
    promises=db.execute("SELECT MAX(due_at) AS due FROM rental_tasks WHERE root_key=? AND kind='promise' AND status='open'",(root,)).fetchone()['due']
    if promises:due=max(due,datetime.strptime(promises,'%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)+timedelta(hours=24))
    task(db,f"no_reply:{root}:{count}:{make_msgid(domain='rentflow.local')}", 'no_reply',root=root,account=account_id,recipient=canonical(db,recipient),thread=thread_key,
         due=due,max_attempts=limit,note=f'无回复跟进 {count+1}/{limit}；开启自动跟进后按联系人工作时间排队')


def guard_task(db,job):
    row=db.execute('SELECT * FROM rental_tasks WHERE job_id=?',(job['id'],)).fetchone()
    if not row:return
    from .rental_dispatch import SuppressedRentalContact
    if row['status']!='queued':raise SuppressedRentalContact('此跟进任务已撤销或被新来信替代')
    if row['kind']=='participant_confirmation':
        from .runtime import current_runtime
        switch=db.execute("SELECT value FROM settings WHERE key='auto_reply_enabled'").fetchone()
        if not (switch['value']=='1' if switch else current_runtime.config.get('AUTO_REPLY_ENABLED')):raise SuppressedRentalContact('自动沟通已暂停')
        candidate=db.execute('SELECT status FROM rental_contact_candidates WHERE id=?',(json.loads(row['payload_json'])['candidate_id'],)).fetchone()
        if not candidate or candidate['status']!='awaiting_confirmation':raise SuppressedRentalContact('参与人确认已处理，取消旧确认邮件')
    if row['kind'] in {'auto_application','auto_documents'}:
        from .rental_autonomy import application_payload
        from .rental_fulfillment import document_payload
        from .runtime import current_runtime
        switch=db.execute("SELECT value FROM settings WHERE key='auto_reply_enabled'").fetchone()
        if not (switch['value']=='1' if switch else current_runtime.config.get('AUTO_REPLY_ENABLED')):raise SuppressedRentalContact('自动沟通已暂停，不发送申请信息')
        case=db.execute('SELECT * FROM rental_application_cases WHERE id=?',(row['case_id'],)).fetchone()
        if case and current_runtime.config.get('REPLY_PIPELINE_ENABLED') and json.loads(case['state_json']).get('pipeline_application_allowed') is False:
            raise SuppressedRentalContact('当前回复决策尚未允许申请推进，保留资料等待条件澄清')
        current=(document_payload(db,case) if row['kind']=='auto_documents' else application_payload(db,case)) if case else None;previous=json.loads(row['payload_json'])
        if not current or current['profile_hash']!=previous['profile_hash'] or current['source_message_key']!=previous['source_message_key']:
            raise SuppressedRentalContact('申请条件或资料已更新，取消旧申请信息任务')
    if row['kind'] in {'no_reply','promise_followup'}:
        from .contact_timezone import fixed_california_hours
        from .runtime import current_runtime
        if fixed_california_hours(current_runtime.config):raise SuppressedRentalContact('仅一次主动首询，禁止未回复催发')
        switch=db.execute("SELECT value FROM settings WHERE key='rental_followup_enabled'").fetchone()
        from .runtime import current_runtime
        if not (switch['value']=='1' if switch else current_runtime.config.get('RENTAL_FOLLOWUP_ENABLED',False)):raise SuppressedRentalContact('自动跟进已暂停')
        latest=db.execute('SELECT last_inbound_at FROM rental_application_cases WHERE root_key=? ORDER BY last_inbound_at DESC LIMIT 1',(row['root_key'],)).fetchone()
        if row['kind']=='no_reply' and latest and latest['last_inbound_at']>row['created_at']:raise SuppressedRentalContact('已有新来信，不再发送无回复跟进')


def queue_task(app,db,row,now=None):
    now=now or now_utc()
    from .contact_timezone import fixed_california_hours
    if fixed_california_hours(app.config) and row['kind'] in {'no_reply','promise_followup'}:return False
    if row['kind'] not in {'no_reply','promise_followup','return_question','auto_application','auto_documents','participant_confirmation'}:raise ValueError('该事项不属于自动邮件任务')
    thread=db.execute('SELECT * FROM auto_reply_threads WHERE account_id=? AND thread_key=?',(row['account_id'],row['thread_key'])).fetchone()
    if not thread or thread['state'] in {'paused','handoff'} or suppression(db,row['recipient'],row['root_key']):return False
    from .rental_dispatch import contact_zone
    from .knowledge import lookup
    from .contact_timezone import next_working_window,working_hours_config
    info=lookup(db,[row['recipient']]).get(row['recipient'],[{}])[0]
    zone=contact_zone(db,row['recipient'],info,app.config).get('timezone')
    if not zone:
        db.execute("UPDATE rental_tasks SET status='blocked',note='需明确联系人时区后才能发送跟进' WHERE id=?",(row['id'],));return False
    start,end=working_hours_config(app.config)
    due=next_working_window(zone,now,start,end,weekdays_only=True)
    if row['kind']=='promise_followup':
        field=json.loads(row['payload_json']).get('field')
        materials={'independent_water_bill':'water bill','independent_electricity_bill':'electricity bill','garbage_bill':'waste collection bill','internet_bill':'internet bill','walkthrough_video':'indoor video','exterior_video':'outdoor video','door_sign_video':'outdoor company-name sign video'}
        topic=('Could you send the promised '+materials[field]+' for this office, or let us know the updated timing?') if field in materials else (QUESTIONS.get(field,'Could you share the update you mentioned, or let us know when you expect it?') if active_field(field) else 'Could you share the update you mentioned, or let us know when you expect it?')
        body='Hello,\n\nI am following up on the update you mentioned for this office. '+topic+'\n\nKind regards,'
    elif row['kind']=='participant_confirmation':
        switch=db.execute("SELECT value FROM settings WHERE key='auto_reply_enabled'").fetchone()
        if not (switch['value']=='1' if switch else app.config.get('AUTO_REPLY_ENABLED')):return False
        candidate=db.execute("SELECT c.*,v.token FROM rental_contact_candidates c JOIN rental_contact_challenges v ON v.candidate_id=c.id WHERE c.id=? AND c.status='awaiting_confirmation'",(json.loads(row['payload_json'])['candidate_id'],)).fetchone()
        if not candidate:return False
        body='Hello,\n\nWe received a message from '+candidate['sender']+' referring to this rental enquiry. Before sharing application information, please confirm whether this person is authorized to participate in this conversation. If so, reply with this exact line:\n\nAUTHORIZE '+candidate['sender']+' '+candidate['token']+'\n\nOtherwise, please let us know and we will keep their message separate.\n\nKind regards,'
    elif row['kind'] in {'auto_application','auto_documents'}:
        from .rental_autonomy import application_payload
        from .rental_fulfillment import document_payload
        switch=db.execute("SELECT value FROM settings WHERE key='auto_reply_enabled'").fetchone()
        if not (switch['value']=='1' if switch else app.config.get('AUTO_REPLY_ENABLED')):return False
        case=db.execute('SELECT * FROM rental_application_cases WHERE id=?',(row['case_id'],)).fetchone()
        payload=(document_payload(db,case) if row['kind']=='auto_documents' else application_payload(db,case)) if case else None
        if not payload:return False
        body=payload['reply']
        from .rental_state import save_case_state
        save_case_state(db,case,payload['state'],payload['decision'])
    elif row['kind']=='return_question':
        payload=json.loads(row['payload_json']);questions=[QUESTIONS[f] for f in payload['fields'] if f in QUESTIONS and active_field(f)]
        if not questions:questions=['Could you share the update you mentioned, or let us know when you expect it?']
        if payload.get('request_lower_fee'):
            questions=['Could you offer a lower fee for '+('the requested filming' if f=='video_fee' else 'receiving letters and sending photos')+'? Please confirm the exact scope, amount, currency and billing basis of any revised quote. We have not accepted additional charges.' for f in payload['fields']]
        body='Hello,\n\nOur application team would appreciate clarification on the following:\n\n'+'\n'.join(questions)+'\n\nKind regards,'
    else:
        body='Hello,\n\nI am following up on our office rental enquiry. Is the office still available, and have you had a chance to review our outstanding questions? If you need more time or have another suitable office, please let us know.\n\nKind regards,'
    from .external_mail import MESSAGE_ID_PATTERN
    incoming=db.execute('SELECT message_id,references_header,subject FROM external_inbound WHERE account_id=? AND thread_key=? ORDER BY id DESC LIMIT 1',
                        (row['account_id'],row['thread_key'])).fetchone()
    original=db.execute("SELECT subject,outbound_id FROM mail_jobs WHERE account_id=? AND (outbound_id=? OR external_thread_key=?) AND status='sent' ORDER BY id LIMIT 1",
                        (row['account_id'],row['thread_key'],row['thread_key'])).fetchone()
    parent=(incoming['message_id'] if incoming else '') or (original['outbound_id'] if original else '') or row['thread_key']
    parent=parent if MESSAGE_ID_PATTERN.fullmatch(parent) else ''
    references=list(dict.fromkeys(MESSAGE_ID_PATTERN.findall(' '.join([row['thread_key'],incoming['references_header'] if incoming else '',parent]))))[-20:]
    topic=' '.join(((incoming['subject'] if incoming else '') or (original['subject'] if original else '') or 'Office rental enquiry').splitlines())
    subject=topic if re.match(r'^(?:re|回复|答复)\s*[:：]',topic,re.I) else 'Re: '+topic
    account=db.execute('SELECT email_address FROM mail_accounts WHERE id=?',(row['account_id'],)).fetchone()
    domain=account['email_address'].split('@')[-1]
    result=db.execute('''INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,
        external_thread_key,external_case_id,outbound_id,knowledge_snapshot,knowledge_required,account_pool,reply_to_id,references_header)
        VALUES(?,?,?, ?,?,'queued',?,?,?,?,0,0,?,?) RETURNING id''',(row['account_id'],row['recipient'],subject,body,
        stamp(due),row['thread_key'],'rentflow:followup:'+str(row['id']),make_msgid(domain=domain),json.dumps({'recipient_timezone':{'timezone':zone}}),parent,' '.join(references))).fetchone()['id']
    db.execute("UPDATE rental_tasks SET status='queued',job_id=?,attempts=attempts+1,updated_at=CURRENT_TIMESTAMP WHERE id=?",(result,row['id']))
    event(db,'followup.queued',{'task_id':row['id'],'job_id':result},row['root_key'],row['case_id'])
    return True


def tick(app):
    from .operating_mode import local_only
    if local_only(app):return 0
    from .rental_requirements import enabled
    if not enabled(app.config):return 0
    from .db import get_db,begin_write
    with app.context():
        db=get_db();begin_write(db);count=0
        try:
            from .rental_autonomy import schedule_applications
            schedule_applications(app,db)
            setting=db.execute("SELECT value FROM settings WHERE key='rental_followup_enabled'").fetchone()
            from .contact_timezone import fixed_california_hours
            enabled_followup=not fixed_california_hours(app.config) and (setting['value']=='1' if setting else app.config.get('RENTAL_FOLLOWUP_ENABLED',False))
            if enabled_followup:
                from .rental_promises import due
                due(app,db)
            from .rental_autonomy import enabled as autonomous
            if autonomous():
                from .rental_contacts import schedule_identity_confirmation
                for candidate in db.execute("SELECT account_id,message_id FROM rental_contact_candidates WHERE status='pending' ORDER BY id LIMIT 50").fetchall():schedule_identity_confirmation(db,candidate['account_id'],candidate['message_id'])
            for row in db.execute("SELECT * FROM rental_tasks WHERE status='open' AND due_at<=? AND kind IN ('no_reply','promise_followup','return_question','auto_application','auto_documents','participant_confirmation') ORDER BY id LIMIT 50",(stamp(),)).fetchall():
                if row['kind'] in {'no_reply','promise_followup'} and not enabled_followup:continue
                if row['attempts']>=row['max_attempts']:
                    db.execute("UPDATE rental_tasks SET status='exhausted' WHERE id=?",(row['id'],));continue
                count+=bool(queue_task(app,db,row))
            for row in db.execute("SELECT t.id,j.status,j.error_message FROM rental_tasks t JOIN mail_jobs j ON j.id=t.job_id WHERE t.status='queued' AND j.status IN ('failed','uncertain','cancelled')").fetchall():
                uncertain=row['status']=='uncertain' or '投递结果待确认' in row['error_message']
                db.execute("UPDATE rental_tasks SET status=?,note='发送未完成，请核对发送记录后处理；不会盲目重发' WHERE id=?",('uncertain' if uncertain else 'blocked',row['id']))
            db.commit()
        except Exception:db.rollback();raise
    return count


def process_candidates(app):
    from .operating_mode import local_only
    if local_only(app):return 0
    from .db import get_db,begin_write
    from .rental_requirements import enabled
    from .auto_reply import _handle_message,is_enabled
    if not enabled(app.config) or not is_enabled(app):return 0
    processed=0
    with app.context():
        db=get_db()
        ids=[r['id'] for r in db.execute("SELECT id FROM rental_contact_candidates WHERE status='approved' ORDER BY id LIMIT 10")]
        for candidate_id in ids:
            begin_write(db)
            row=db.execute("SELECT * FROM rental_contact_candidates WHERE id=? AND status='approved'",(candidate_id,)).fetchone()
            if not row:db.commit();continue
            account=db.execute('SELECT * FROM mail_accounts WHERE id=?',(row['account_id'],)).fetchone()
            db.execute("UPDATE rental_contact_candidates SET status='processing' WHERE id=?",(candidate_id,))
            db.execute('DELETE FROM auto_reply_dedup WHERE account_id=? AND message_id=?',(row['account_id'],row['message_id']))
            db.commit()
            try:
                _handle_message(app,account,bytes(row['raw_message']),row['message_id'])
            except Exception:
                db.rollback()
                db.execute("UPDATE rental_contact_candidates SET status='approved',note='处理暂时失败，将按原消息重试' WHERE id=?",(candidate_id,))
            else:
                db.execute("UPDATE rental_contact_candidates SET status='processed' WHERE id=?",(candidate_id,));processed+=1
            db.commit()
    return processed


def update_case(db,case_id,action,owner,note='',fields=None):
    from .rental_autonomy import enabled as autonomous
    if autonomous():raise ValueError('全自动模式通过邮件与连接服务回执推进，不使用人工接手或手填成交结果')
    row=db.execute('SELECT * FROM rental_application_cases WHERE id=?',(case_id,)).fetchone()
    if not row:raise LookupError('办公室记录不存在')
    if not str(owner).strip() or len(owner)>100 or len(note)>4000:raise ValueError('请填写负责人及有效备注')
    root=row['root_key'] or row['conversation_key']
    if action in {'submitted','leased','lost'}:
        if not note.strip():raise ValueError('请记录申请、成交或失败的实际依据')
        if action=='leased' and row['status']!='application_in_progress':raise ValueError('请先由人工接手申请，再记录真实成交')
        db.execute('UPDATE rental_application_cases SET outcome=?,outcome_note=?,outcome_at=?,assigned_to=?,needs_attention=\'\',updated_at=? WHERE id=?',
            (action,note,stamp(),owner,stamp(),case_id))
        if action in {'leased','lost'}:
            db.execute("UPDATE rental_tasks SET status='done' WHERE case_id=? AND status IN ('open','blocked','queued')",(case_id,))
            suppress(db,'office',row['conversation_key'],'人工已记录'+('成交' if action=='leased' else '未成交'))
            others=db.execute("SELECT 1 FROM rental_application_cases WHERE root_key=? AND id<>? AND status='collecting' AND outcome NOT IN ('leased','lost')",(root,case_id)).fetchone()
            if not others:
                db.execute("UPDATE rental_tasks SET status='cancelled' WHERE root_key=? AND kind='no_reply' AND status IN ('open','blocked','queued')",(root,))
                db.execute("UPDATE auto_reply_threads SET state='handoff' WHERE account_id=? AND thread_key=? AND state<>'paused'",(row['account_id'],row['thread_key']))
    elif action=='return_questions':
        if row['status']!='application_in_progress':raise ValueError('只有人工已接手的申请可以退回补问')
        fields=list(dict.fromkeys(fields or []))
        if not fields or any(f not in QUESTIONS or not active_field(f) for f in fields):raise ValueError('请选择需补问的事项')
        if suppression(db,row['recipient'],root,row['conversation_key']):raise ValueError('该范围已停止联系，请先明确解除停止状态')
        child=json.loads(row['state_json']);child['reask_fields']=fields
        decision=json.loads(row['plan_json']);decision.update(status='collecting',missing=list(dict.fromkeys([*fields,*decision['missing']])),next_fields=fields[:2],manual_reask=True)
        db.execute('UPDATE rental_application_cases SET state_json=?,plan_json=? WHERE id=?',(json.dumps(child,ensure_ascii=False),json.dumps(decision,ensure_ascii=False),case_id))
        latest=db.execute('SELECT version,state_json FROM rentflow_turns WHERE conversation_key=? ORDER BY version DESC LIMIT 1',(root,)).fetchone()
        if latest:
            state=json.loads(latest['state_json']);office_id=row['conversation_key'].split('#office:',1)[1] if '#office:' in row['conversation_key'] else 'base'
            if office_id in state.get('office_contexts',{}):state['office_contexts'][office_id]['state']['reask_fields']=fields
            if state.get('active_office','base')==office_id:state['reask_fields']=fields
            db.execute('INSERT INTO rentflow_turns(conversation_key,message_key,version,state_json,result_json) VALUES(?,?,?,?,?)',
                (root,'operator:'+make_msgid(domain='rentflow.local'),latest['version']+1,json.dumps(state,ensure_ascii=False),json.dumps({'action':'none','reply':'','reason':'人工指定退回补问'},ensure_ascii=False)))
        db.execute("UPDATE rental_application_cases SET status='collecting',operator_note=?,needs_attention='',updated_at=? WHERE id=?",(note,stamp(),case_id))
        db.execute("UPDATE auto_reply_threads SET state='waiting_customer',manual_handoff=0,updated_at=CURRENT_TIMESTAMP WHERE account_id=? AND thread_key=? AND state<>'paused'",(row['account_id'],row['thread_key']))
        task(db,f"return:{case_id}:{make_msgid(domain='rentflow.local')}", 'return_question',root=root,case=case_id,account=row['account_id'],recipient=row['recipient'],thread=row['thread_key'],
             payload={'fields':fields},note=note,max_attempts=1)
    else:raise ValueError('未知申请操作')
    event(db,'application.'+action,{'note':note,'fields':fields},root,case_id,owner)


def workboard(db,*,query='',pages=None,applications=False):
    from .rental_application import view
    from .rental_metrics import summary
    pages=pages or {};pagination={}
    pattern='%'+str(query).strip().lower().replace('!','!!').replace('%','!%').replace('_','!_')+'%'
    def paged(key,table,columns,order,extra='',values=(),projection='*'):
        clauses=[];args=[]
        if query:
            clauses.append('('+' OR '.join(f"LOWER(COALESCE({column},'')) LIKE ? ESCAPE '!'" for column in columns)+')')
            args.extend([pattern]*len(columns))
        if extra:clauses.append(extra);args.extend(values)
        where=' WHERE '+' AND '.join(clauses) if clauses else ''
        total=db.execute('SELECT COUNT(*) n FROM '+table+where,args).fetchone()['n']
        page=max(1,min(int(pages.get(key,1) or 1),max(1,(total+49)//50)))
        pagination[key]={'page':page,'total':total,'pages':max(1,(total+49)//50)}
        return db.execute('SELECT '+projection+' FROM '+table+where+' ORDER BY '+order+' LIMIT 50 OFFSET ?',[*args,(page-1)*50]).fetchall()
    phases=('application_preparing','awaiting_application_configuration','application_sent','awaiting_contract','awaiting_handover','leased')
    extra='('+' OR '.join("REPLACE(state_json,' ','') LIKE ?" for _ in phases)+')' if applications else ''
    cases=[view(row) for row in paged('cases','rental_application_cases',('recipient','office_reference','property_id','status','state_json'),'updated_at DESC,id DESC',extra,tuple('%"phase":"'+p+'"%' for p in phases))]
    from .rental_autonomy import enabled as autonomous
    visible_tasks="kind NOT IN ('handoff','fee_decision','human_reply','contact_review','return_question')" if autonomous() else ''
    tasks=[dict(row) for row in paged('tasks','rental_tasks',('recipient','kind','status','note'),"CASE WHEN status IN ('open','blocked') THEN 0 ELSE 1 END,due_at,id DESC",visible_tasks)]
    for row in tasks:
        row['payload']=json.loads(row.pop('payload_json'));row['overdue']=row['status']=='open' and row['due_at']<stamp()
    from .rental_autonomy import policy
    for case in cases:
        # The visible task list is capped; case state must not inherit a sibling
        # office's task or lose its next step beyond that display limit.
        pending=[dict(t) for t in db.execute("SELECT * FROM rental_tasks WHERE (case_id=? OR (case_id IS NULL AND root_key<>'' AND root_key=?)) AND status IN ('open','queued','blocked','uncertain') ORDER BY due_at,id",(case['id'],case['root_key']))]
        case['next_task']=min(pending,key=lambda t:t['due_at']) if pending else None
        auto=case.get('automation',{})
        case['blockers']=[*auto.get('configuration_missing',[]),*['申请材料待配置：'+i['role']+'/'+i['category'] for i in auto.get('missing_documents',[])]]
        case['blockers'] += [t['note'] for t in pending if t['status'] in {'blocked','uncertain'}]
    funnel=[{'name':'已登记联系人','value':db.execute('SELECT COUNT(*) n FROM rental_contacts WHERE active=1').fetchone()['n'],'basis':'联系人数量'},
        {'name':'已实际发起联系','value':db.execute("SELECT COUNT(DISTINCT c.email) n FROM rental_contacts c JOIN mail_jobs j ON LOWER(j.recipients)=c.email WHERE j.status='sent'").fetchone()['n'],'basis':'SMTP已接收，不保证进箱'},
        {'name':'已有租赁回复','value':db.execute('SELECT COUNT(DISTINCT recipient) n FROM rental_application_cases').fetchone()['n'],'basis':'按联系人去重'},
        {'name':'申请信息已发送','value':db.execute("SELECT COUNT(DISTINCT c.id) n FROM rental_application_cases c JOIN rental_events e ON e.case_id=c.id WHERE e.kind='automation.application_information_sent'").fetchone()['n'],'basis':'按实际发送成功事件统计办公室'},
        {'name':'正式申请回执','value':db.execute("SELECT COUNT(DISTINCT case_id) n FROM rental_execution_receipts WHERE kind='application_received'").fetchone()['n'],'basis':'连接服务已核对的回执'},
        {'name':'租赁交付已完成','value':db.execute("SELECT COUNT(*) n FROM rental_application_cases c WHERE c.outcome='leased' AND EXISTS (SELECT 1 FROM rental_execution_receipts r WHERE r.case_id=c.id AND r.kind='handover_verified')").fetchone()['n'],'basis':'签约、付款及交付回执完整'}]
    materials=[dict(row) for row in paged('materials','rental_materials',('filename','material_type','status','note'),'id DESC')]
    receipts=[{k:r[k] for k in ('id','case_id','provider','external_id','kind','status','created_at')} for r in paged('receipts','rental_execution_receipts',('provider','external_id','kind'),'id DESC')]
    attachments=[dict(r) for r in paged('attachments','external_attachments',('filename','content_type'),'id DESC',"direction='received' AND data IS NOT NULL",projection='id,filename,inbound_id,content_type,size_bytes,direction')]
    for attachment in attachments:
        attachment.pop('data',None)
        parent=db.execute('SELECT sender,thread_key FROM external_inbound WHERE id=?',(attachment['inbound_id'],)).fetchone()
        attachment.update(dict(parent) if parent else {})
    events=[dict(r) for r in paged('events','rental_events',('kind','root_key','actor'),'id DESC')]
    return {'autonomy_policy':policy(db),'cases':cases,'tasks':tasks,'materials':materials,'pagination':pagination,'query':str(query),
        'funnel':funnel,'analytics':summary(db),
        'receipts':receipts,'attachments':attachments,'events':events,
        'counts':{'contacts':db.execute('SELECT COUNT(DISTINCT recipient) AS n FROM rental_application_cases').fetchone()['n'],
            'offices':db.execute('SELECT COUNT(*) AS n FROM rental_application_cases').fetchone()['n'],
            **{name:db.execute('SELECT COUNT(*) AS n FROM rental_application_cases WHERE outcome=?',(name,)).fetchone()['n'] for name in ('submitted','leased','lost')}},
        'fields':[{'value':f,'label':l} for f,l in LABELS.items() if f in QUESTIONS and active_field(f)]}


def export_cases(db):
    output=io.StringIO();writer=csv.writer(output)
    writer.writerow(['案件','联系人','办公室','状态','负责人','实际结果','结果依据','结果时间','条件与原话','例外','前置条件','任务','材料'])
    for row in db.execute('SELECT * FROM rental_application_cases ORDER BY id'):
        state=json.loads(row['state_json']);decision=json.loads(row['plan_json'])
        values=[row['id'],row['recipient'],row['office_reference'] or row['property_id'],row['status'],row['assigned_to'],row['outcome'],row['outcome_note'],row['outcome_at'],
            json.dumps(state.get('facts',{}),ensure_ascii=False),json.dumps(decision.get('review_reasons',[]),ensure_ascii=False),json.dumps(state.get('conditions',{}),ensure_ascii=False),
            json.dumps([dict(t) for t in db.execute('SELECT kind,status,due_at,note FROM rental_tasks WHERE case_id=?',(row['id'],))],ensure_ascii=False),
            json.dumps([dict(m) for m in db.execute('SELECT material_type,status,filename,evidence,verified_by,note FROM rental_materials WHERE case_id=?',(row['id'],))],ensure_ascii=False)]
        writer.writerow([("'"+str(v)) if str(v).lstrip().startswith(('=','+','-','@')) else v for v in values])
    return ('\ufeff'+output.getvalue()).encode('utf-8')
