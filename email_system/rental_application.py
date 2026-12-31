"""Rental qualification turns, durable application handoff and read models."""
import json
from datetime import datetime, timezone

from .db import begin_write
from .rental_location_policy import active_field
from .rental_requirements import (VERSION, LABELS, QUESTIONS, BUDGET_USD,
    RequirementsError, apply_extraction, extraction_messages, plan, reply_for,
    upgrade_state, compensation_question, append_note)
from .rentflow_agent.llm_client import OpenAICompatibleClient,model_connection_scope

HANDOFF_STATUSES = {'ready_for_application', 'review_required', 'not_suitable', 'withdrawn'}


def _stamp():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def _identity(db, conversation_key, message_key):
    if conversation_key.startswith('mail:'):
        _, account, thread = conversation_key.split(':', 2)
        if not account.isdigit():
            raise RequirementsError('会话缺少有效邮箱账号')
        row = db.execute('SELECT sender FROM auto_reply_messages WHERE account_id=? AND message_id=?',
                         (int(account), message_key)).fetchone()
        if not row:
            row = db.execute('SELECT sender FROM external_inbound WHERE account_id=? AND message_id=?',
                             (int(account), message_key)).fetchone()
        if row:
            from .rental_contacts import canonical
            return int(account), canonical(db,row['sender'],int(account),thread), thread
    elif conversation_key.startswith('case:'):
        row = db.execute('SELECT c.account_id,c.recipient,j.outbound_id FROM rentflow_cases c '
                         'LEFT JOIN mail_jobs j ON j.id=c.first_job_id WHERE c.id=?',
                         (conversation_key[5:],)).fetchone()
        if row:
            return row['account_id'], row['recipient'].strip().lower(), row['outbound_id'] or ''
    raise RequirementsError('租赁会话无法关联到真实的账号和联系人')


def save_projection(db, conversation_key, message_key, property_id, version, state, decision, root_key=None, office_reference=""):
    root_key=root_key or conversation_key
    account, recipient, thread = _identity(db, root_key, message_key)
    delivery = 'pending' if decision['status'] in HANDOFF_STATUSES and decision['status'] != 'withdrawn' else 'not_required'
    db.execute('''INSERT INTO rental_application_cases
        (conversation_key,account_id,recipient,thread_key,property_id,status,state_json,plan_json,
         version,last_message_key,handoff_delivery,updated_at,root_key,office_reference,last_inbound_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(conversation_key) DO UPDATE SET
          recipient=excluded.recipient,thread_key=excluded.thread_key,property_id=excluded.property_id,
          status=excluded.status,state_json=excluded.state_json,plan_json=excluded.plan_json,
          version=excluded.version,last_message_key=excluded.last_message_key,
          handoff_delivery=excluded.handoff_delivery,updated_at=excluded.updated_at,
          root_key=excluded.root_key,office_reference=excluded.office_reference,last_inbound_at=excluded.last_inbound_at''',
        (conversation_key, account, recipient, thread, str(property_id), decision['status'],
         json.dumps(state, ensure_ascii=False), json.dumps(decision, ensure_ascii=False),
         version, str(message_key), delivery, _stamp(),root_key,office_reference,_stamp()))


@model_connection_scope
def run_turn(app, db, conversation_key, message_key, property_id, content, history, inbound_id=None):
    row = db.execute('SELECT version,state_json,result_json FROM rentflow_turns WHERE conversation_key=? AND message_key=?',
                     (conversation_key, str(message_key))).fetchone()
    if row:
        owned=db.execute("SELECT 1 FROM rental_application_cases WHERE (root_key=? OR conversation_key=?) AND last_message_key=? AND (status='application_in_progress' OR outcome IN ('leased','lost'))",(conversation_key,conversation_key,str(message_key))).fetchone()
        superseded=db.execute("SELECT 1 FROM rentflow_turns WHERE conversation_key=? AND version>? AND message_key LIKE ?",(conversation_key,row['version'],'operator:%')).fetchone()
        db.commit()
        if owned:return {'action':'handoff','reply':'','handoff':True,'completed':False,'reason':'该邮件的申请已由人工接手，旧草稿不再自动发送','workflow_version':VERSION}
        if superseded:return {'action':'none','reply':'','handoff':False,'completed':False,'reason':'人工已明确退回补问，旧草稿已被替代','workflow_version':VERSION}
        from .rental_autonomy import enabled as autonomous
        result=json.loads(row['result_json'])
        if autonomous():
            newer=db.execute('SELECT 1 FROM rentflow_turns WHERE conversation_key=? AND version>?',(conversation_key,row['version'])).fetchone()
            if newer:return {**result,'action':'none','reply':'','application_documents':[],'reason':'已有新来信与处理结果，取消此邮件的旧拟回复'}
            from .rental_fulfillment import refresh_cached_application
            result=refresh_cached_application(db,conversation_key,message_key,result,content,inbound_id)
            if app.config.get('REPLY_PIPELINE_ENABLED'):
                return _pipeline_cached(app,db,conversation_key,message_key,result,content,history,inbound_id)
            return result
        return result
    from .rental_dialogue import process_turn, DIALOGUE_EXTENSION, SWITCH, REFERENCE, case_key
    controlled = db.execute("SELECT * FROM rental_application_cases WHERE (root_key=? OR conversation_key=?) AND (status='application_in_progress' OR outcome IN ('leased','lost'))",(conversation_key,conversation_key)).fetchall()
    # Continue receiving human-owned conversations, while explicitly new offices
    # may be qualified independently in the same broker relationship.
    if controlled and not SWITCH.search(content) and not REFERENCE.search(content):
        for item in controlled:
            db.execute("UPDATE rental_application_cases SET needs_attention='new_mail',last_inbound_at=? WHERE id=?",(_stamp(),item['id']))
        db.commit()
        return {'action':'handoff','reply':'','handoff':True,'completed':False,
                'reason':'人工负责的申请收到新邮件，请负责人查看','workflow_version':VERSION}
    previous = db.execute('SELECT version,state_json FROM rentflow_turns WHERE conversation_key=? ORDER BY version DESC LIMIT 1',
                          (conversation_key,)).fetchone()
    version = previous['version'] if previous else 0
    state = json.loads(previous['state_json']) if previous else {}
    # Execution receipts and delivery confirmations can update an existing
    # turn's projection without creating another email version.
    source_state = previous['state_json'] if previous else None
    def case_revisions():
        return [tuple(r[k] for k in ('id','state_json','plan_json','status','outcome','last_message_key'))
                for r in db.execute('SELECT * FROM rental_application_cases WHERE root_key=? OR conversation_key=? ORDER BY id',
                                    (conversation_key,conversation_key))]
    source_cases = case_revisions()
    from .rental_fulfillment import configuration_hash
    source_configuration = configuration_hash(db)
    from .rentflow_agent.styles import DEFAULT_STYLE, assigned_style, variation_enabled
    if not state.get('style_id'):
        style_key = conversation_key.split(':', 2)[-1] if conversation_key.startswith('mail:') else conversation_key
        state['style_id'] = assigned_style(style_key or conversation_key, app.config)
    if not variation_enabled(app.config):
        state['style_id'] = DEFAULT_STYLE
    from .rental_contacts import suppression
    office_stops={r['target'] for r in db.execute("SELECT target FROM rental_suppressions WHERE scope='office'") if r['target']==conversation_key or r['target'].startswith(conversation_key+'#office:')}
    from .mail_content import conversation_control
    from .rental_autonomy import enabled as autonomous
    direct_action,_=conversation_control(content,autonomous())
    from .local_simulation import active as simulation_active
    if not app.config.get('LLM_API_KEY') and not direct_action and not simulation_active(app):
        db.commit()
        raise RuntimeError('请配置 LLM_API_KEY 后使用租赁条件识别；不会自动发信或付款')
    # Mail adapters supply only successfully submitted replies. A generated draft
    # saved before an SMTP failure must never establish the meaning of "Yes".
    # Replies whose delivery is unknown stay visible as context but are never
    # treated as delivered history for bare-answer targeting.
    actual_history = history[-24:]
    delivered_assistant = [item for item in actual_history
                           if item.get('speaker') == 'assistant' and (item.get('delivered') is True if app.config.get('REPLY_PIPELINE_ENABLED') else item.get('delivered',True))]
    prior_assistant = [{'text': str(item.get('text', ''))[:4000],
                        'delivered': item.get('delivered') is True if app.config.get('REPLY_PIPELINE_ENABLED') else bool(item.get('delivered',True))}
                       for item in actual_history if item.get('speaker') == 'assistant'][-6:]
    from .mail_content import current_business_text
    sources = {'current': current_business_text(content[:50000])}
    for index, item in enumerate(actual_history):
        if item.get('speaker') == 'customer':
            value=str(item.get('text', ''))[:12000]
            sources[f'history_{index}'] = current_business_text(value) if app.config.get('REPLY_PIPELINE_ENABLED') else value
    from .reply_attachments import attachment_context
    documents = attachment_context(db, inbound_id)
    if documents:
        for index, source in enumerate(documents.get('sources', [])[:10]):
            sources[f'attachment_{index}'] = source['text'][:24000]
    resource_row=db.execute("SELECT r.result_json FROM reply_resources r JOIN auto_reply_messages m ON m.id=r.reply_id WHERE m.account_id=? AND m.message_id=? AND r.status IN ('done','partial')",(_identity(db,conversation_key,message_key)[0],str(message_key))).fetchone() if conversation_key.startswith(('mail:','case:')) else None
    if resource_row:
        resources=json.loads(resource_row['result_json'])
        for index,source in enumerate(resources.get('sources',[])[:8]):
            sources[f'link_{index}']=source['text'][:24000]
    last_question = next((item.get('text', '') for item in reversed(delivered_assistant)), '')
    saved_draft = next((item.get('text', '') for item in reversed(state.get('history', []))
                        if item.get('speaker') == 'assistant'), '')
    if last_question and last_question!=saved_draft:
        returned=db.execute("SELECT t.payload_json,c.conversation_key FROM rental_tasks t JOIN mail_jobs j ON j.id=t.job_id JOIN rental_application_cases c ON c.id=t.case_id WHERE t.root_key=? AND t.kind='return_question' AND j.status='sent' AND j.body=? ORDER BY t.id DESC LIMIT 1",(conversation_key,last_question)).fetchone()
        if returned:
            office_id=returned['conversation_key'].split('#office:',1)[1] if '#office:' in returned['conversation_key'] else 'base'
            state['last_question_targets']=[{'office_id':office_id,'field':f} for f in json.loads(returned['payload_json'])['fields']]
            saved_draft=last_question
    question_confirmed = bool(last_question and last_question == saved_draft)
    pipeline_sent_targets=list(state.get('last_question_targets',[])) if question_confirmed else []
    pipeline_sent_ask_ids=list(state.get('_pipeline_asked_ids',[])) if question_confirmed else []
    if not question_confirmed:
        state['last_asked_fields'] = []
        state['last_negotiation_fields'] = []
        state['last_question_targets'] = []
    from .rental_preferences import reply_preferences
    scoped_preferences=reply_preferences(db,conversation_key,pin=True)
    from . import reply_memory
    memory_account,memory_contact,_memory_thread=_identity(db,conversation_key,message_key)
    memory=reply_memory.prepare(app,db,conversation_key,memory_account,memory_contact,state,content,scoped_preferences)
    state=reply_memory.restore(state,memory,content)
    db.commit()
    client = OpenAICompatibleClient(app.config['LLM_BASE_URL'], app.config['LLM_API_KEY'],
        app.config['LLM_MODEL'], timeout=app.config['LLM_TIMEOUT'], connect_retries=app.config['LLM_RETRIES'])
    messages=extraction_messages(state, sources, last_question, prior_assistant=prior_assistant)
    messages[0]['content'] += DIALOGUE_EXTENSION
    from .rental_materials import EXTRACTION_EXTENSION
    messages[0]['content'] += EXTRACTION_EXTENSION
    if state.get('office_contexts'):
        messages.append({'role':'system','content':'Existing office references: '+json.dumps(
            {k:v['reference'] for k,v in state['office_contexts'].items()},ensure_ascii=False)})
    understanding=None
    if app.config.get('REPLY_PIPELINE_ENABLED'):
        from .reply_pipeline import understand
        from .pipeline_semantics import control_understanding
        if direct_action:
            raw={'intent':'business','updates':[],'questions':[]}
            understanding=control_understanding(sources['current'],direct_action)
        else:
            raw,understanding=understand(client,messages,state,sources,actual_history)
    else:
        raw = {'intent':'business','updates':[],'questions':[]} if direct_action else client.complete(messages)
    protected={r['conversation_key'].split('#office:',1)[1] if '#office:' in r['conversation_key'] else 'base' for r in controlled}
    protected|={k.split('#office:',1)[1] if '#office:' in k else 'base' for k in office_stops}
    state, office_results, output = process_turn(state,raw,sources,str(message_key),property_id,last_question,
                                                question_confirmed,protected,
                                                preferences=scoped_preferences)
    if understanding is not None:
        from .pipeline_semantics import apply_certainty
        state,office_results,output=apply_certainty(state,office_results,output,understanding,str(message_key),actual_history)
    if understanding is not None:
        state['_pipeline_sent_targets']=pipeline_sent_targets
        state['_pipeline_sent_ask_ids']=pipeline_sent_ask_ids
    application_documents=[]
    if not output.get('scope_ambiguous') and not output.get('stop_contact') and not direct_action:
        output['reply'],memory_answers_used=reply_memory.answer_notes(memory,state,content,output.get('reply',''))
    else: memory_answers_used=[]
    from .rental_autonomy import enabled as autonomous
    if autonomous() and len(office_results)==1 and output['reply']:
        from .rental_fulfillment import package,package_note,prepare_forms
        _,office,child,office_plan=office_results[0]
        existing=db.execute('SELECT * FROM rental_application_cases WHERE conversation_key=?',(case_key(conversation_key,office_results[0][0]),)).fetchone()
        pack=package(db,child,content,existing)
        if child.get('automation',{}).get('application_proposed') or child.get('automation',{}).get('phase')=='awaiting_contract':
            forms=prepare_forms(db,inbound_id)
            child['automation']['application_forms']=forms
            pack['forms']=forms
            for form in forms:
                if form['document_id']:
                    document=db.execute('SELECT id,sha256 FROM rental_company_documents WHERE id=?',(form['document_id'],)).fetchone()
                    pack['references'].append(dict(document))
        note=package_note(db,pack)
        if note:output['reply']=append_note(output['reply'],note)
        application_documents=pack['references']
        office_plan['automation']=child.get('automation',{})
        state['automation']=child.get('automation',{})
    decision=output['active_plan'];reply=output['reply']
    state['history'] = [*actual_history, {'speaker': 'customer', 'text': content},
                        *([{'speaker': 'assistant', 'text': reply}] if reply else [])][-48:]
    state['property_id'] = str(property_id)
    result = {'action': 'send_email' if reply else 'none', 'reply': reply,
              'handoff': False, 'completed': False, 'finance_pending': False,
              'handoff_after_send': output['handoff_after_send'],
              'stop_contact': output['stop_contact'],
              'human_control': bool(output.get('human_control')),
              'application_status': decision['status'], 'reason': '；'.join(decision['review_reasons']),
              'requirements': decision, 'workflow_version': VERSION}
    result['history_memory']={'environment':memory['environment'],'company_id':memory['scope']['company_id'],
        'contact':memory_contact,'references':sorted({int(f['source_id'].split(':',1)[1])
            for _oid,_office,child,_plan in office_results for f in child.get('facts',{}).values()
            if str(f.get('source_id','')).startswith('memory:') and str(f['source_id']).split(':',1)[1].isdigit()}),
        'qa_retrieved':[r['id'] for r in memory['answers']],'qa_used':memory_answers_used,
        'historic_outgoing_answers_reused':0}
    if application_documents:result['application_documents']=application_documents
    if understanding is not None:
        result['_pipeline_requirements']=[note] if application_documents and note else []
        result['_pipeline_understanding']=understanding
        result['_pipeline_scope_ambiguous']=bool(output.get('scope_ambiguous'))
    if application_documents or result['requirements'].get('automation',{}).get('application_proposed'):
        from .rental_fulfillment import configuration_hash
        result['application_configuration_hash']=configuration_hash(db)
    if output.get('human_control'):
        result.update(action='handoff',handoff=True,reply='',handoff_after_send=False)
    # Form/cache preparation may have written immutable document versions.
    # Commit those before the optimistic turn transaction; progress still uses
    # the version/source checks below and cannot become sent at this point.
    db.commit()
    begin_write(db)
    try:
        cached = db.execute('SELECT result_json FROM rentflow_turns WHERE conversation_key=? AND message_key=?',
                            (conversation_key, str(message_key))).fetchone()
        if cached:
            db.commit()
            if app.config.get('REPLY_PIPELINE_ENABLED'):
                return _pipeline_cached(app,db,conversation_key,message_key,json.loads(cached['result_json']),content,history,inbound_id)
            return json.loads(cached['result_json'])
        current = db.execute('SELECT MAX(version) AS version FROM rentflow_turns WHERE conversation_key=?',
                             (conversation_key,)).fetchone()['version'] or 0
        if current != version:
            raise RuntimeError('租赁会话已更新，请按原消息重试')
        latest_source=db.execute('SELECT state_json FROM rentflow_turns WHERE conversation_key=? ORDER BY version DESC LIMIT 1',
                                 (conversation_key,)).fetchone()
        if ((latest_source['state_json'] if latest_source else None) != source_state
                or case_revisions() != source_cases or configuration_hash(db) != source_configuration):
            raise RuntimeError('案件进度或申请配置已更新，系统将按原消息重新读取后继续')
        if not reply_memory.validate_context(app,db,memory):
            raise RuntimeError('公司或联系人资料已更新，按原消息重新检索回复记忆')
        latest_control={r['conversation_key'] for r in db.execute("SELECT conversation_key FROM rental_application_cases WHERE (root_key=? OR conversation_key=?) AND (status='application_in_progress' OR outcome IN ('leased','lost'))",(conversation_key,conversation_key))}
        if latest_control!={r['conversation_key'] for r in controlled}:
            raise RuntimeError('人工处理状态已更新，请按原消息重新处理')
        from .rental_workflow import record_turn
        for office_id,office,child,office_plan in office_results:
            key=case_key(conversation_key,office_id)
            old=db.execute('SELECT status,outcome FROM rental_application_cases WHERE conversation_key=?',(key,)).fetchone()
            if old and output.get('scope_ambiguous'):
                continue
            if old and (old['status']=='application_in_progress' or old['outcome'] in {'leased','lost'}):
                # Human ownership wins over any automatic extraction.
                db.execute("UPDATE rental_application_cases SET needs_attention='new_mail',last_inbound_at=? WHERE conversation_key=?",(_stamp(),key))
                continue
            save_projection(db,key,str(message_key),office.get('property_id') or property_id,version+1,child,office_plan,
                            root_key=conversation_key,office_reference=office['reference'])
            if output.get('human_control'):
                db.execute("UPDATE rental_application_cases SET handoff_delivery='not_required' WHERE conversation_key=?",(key,))
        record_turn(app,db,conversation_key,str(message_key),state,output,inbound_id=inbound_id)
        reply_memory.remember_turn(app,db,conversation_key)
        if autonomous() and inbound_id:
            from .rental_materials import process as process_materials
            cases=db.execute('SELECT * FROM rental_application_cases WHERE root_key=? OR conversation_key=?',(conversation_key,conversation_key)).fetchall()
            material_reports=process_materials(db,inbound_id,cases,documents,raw)
            questions=list(dict.fromkeys(r['question'] for r in material_reports if r.get('question')))
            if questions and result['reply'] and not result.get('stop_contact'):
                result['reply']=append_note(result['reply'],questions[0])
                state['history'][-1]['text']=result['reply']
                state['last_question_targets']=[];state['last_asked_fields']=[];state['last_negotiation_fields']=[]
                for office in state.get('office_contexts',{}).values():
                    office['state']['last_asked_fields']=[];office['state']['last_negotiation_fields']=[]
            result['material_reports']=material_reports
        if result.get('reply'):
            from .rentflow_agent.prompt_guard import sanitize_live_reply
            guarded, guard_report = sanitize_live_reply(result['reply'])
            if guarded and guarded != result['reply']:
                result['reply'] = guarded
                for item in reversed(state.get('history', [])):
                    if item.get('speaker') == 'assistant':
                        item['text'] = guarded
                        break
            if guard_report.get('hits') or guard_report.get('issues') or guard_report.get('final_hits'):
                result['style_guard'] = guard_report
        db.execute('INSERT INTO rentflow_turns(conversation_key,message_key,version,state_json,result_json) VALUES(?,?,?,?,?)',
                   (conversation_key, str(message_key), version + 1, json.dumps(state, ensure_ascii=False),
                    json.dumps(result, ensure_ascii=False)))
        db.commit()
    except Exception:
        db.rollback()
        raise
    from .rental_business import contact_name, with_signature
    signature_name=contact_name(scoped_preferences)
    if result.get('reply') and signature_name:
        signed=with_signature(result['reply'],signature_name)
        if signed!=result['reply']:
            result['reply']=signed
            for item in reversed(state.get('history',[])):
                if item.get('speaker')=='assistant':
                    item['text']=signed;break
    if understanding is not None:
        from .reply_pipeline import finalize
        requirements=[*result.get('_pipeline_requirements',[]),
            *[report['question'] for report in result.get('material_reports',[]) if report.get('question')]]
        return finalize(app,db,client,conversation_key,message_key,memory_account,memory_contact,
            state,result,understanding,sources['current'],extra_requirements=requirements)
    return result


def _pipeline_cached(app,db,root,message_key,result,content,history,inbound_id):
    from .reply_pipeline import resume_cached
    from .mail_content import current_business_text
    account,recipient,_thread=_identity(db,root,message_key)
    latest=db.execute('SELECT state_json FROM rentflow_turns WHERE conversation_key=? ORDER BY version DESC LIMIT 1',(root,)).fetchone()
    state=json.loads(latest['state_json']) if latest else {}
    for case in db.execute('SELECT * FROM rental_application_cases WHERE root_key=? OR conversation_key=?',(root,root)):
        oid=case['conversation_key'].split('#office:',1)[1] if '#office:' in case['conversation_key'] else 'base'
        state.setdefault('office_contexts',{})[oid]={'reference':case['office_reference'],
            'property_id':case['property_id'],'state':json.loads(case['state_json']),'decision':json.loads(case['plan_json'])}
    sources={'current':current_business_text(content[:50000])}
    for i,item in enumerate(history[-24:]):
        if item.get('speaker')=='customer':sources['history_'+str(i)]=current_business_text(str(item.get('text',''))[:12000])
    from .reply_attachments import attachment_context
    docs=attachment_context(db,inbound_id)
    for i,source in enumerate(docs.get('sources',[])[:10]):sources['attachment_'+str(i)]=source['text'][:24000]
    resources=db.execute("SELECT r.result_json FROM reply_resources r JOIN auto_reply_messages m ON m.id=r.reply_id WHERE m.account_id=? AND m.message_id=? AND r.status IN ('done','partial')",(account,str(message_key))).fetchone()
    if resources:
        for i,source in enumerate(json.loads(resources['result_json']).get('sources',[])[:8]):sources['link_'+str(i)]=source['text'][:24000]
    client=OpenAICompatibleClient(app.config['LLM_BASE_URL'],app.config['LLM_API_KEY'],app.config['LLM_MODEL'],
        timeout=app.config['LLM_TIMEOUT'],connect_retries=app.config['LLM_RETRIES'])
    return resume_cached(app,db,client,root,message_key,account,recipient,state,result,sources['current'],sources,history)


def delivered(db, account_id, thread_key, *, message_key=None, job_id=None):
    """Pause only after the corresponding acknowledgement actually sends."""
    from .runtime import current_runtime
    if current_runtime.config.get('REPLY_PIPELINE_ENABLED'):
        from .question_loop import confirm_delivery
        confirm_delivery(db,account_id,message_key=message_key,job_id=job_id)
    rows = db.execute('SELECT * FROM rental_application_cases WHERE account_id=? AND thread_key=?',
                      (account_id, thread_key)).fetchall()
    from .rental_autonomy import enabled as autonomous,delivered as auto_delivered
    if autonomous():
        for row in rows:
            if message_key is not None:auto_delivered(db,row,message_key)
        return
    for row in rows:
        if row['status'] not in HANDOFF_STATUSES:
            continue
        matched = message_key is not None and row['last_message_key'] == str(message_key)
        if job_id is not None and row['conversation_key'].startswith('case:'):
            inbound = db.execute('SELECT id FROM external_inbound WHERE reply_job_id=?', (str(job_id),)).fetchone()
            matched = bool(inbound and row['last_message_key'] == str(inbound['id']))
        if not matched:
            continue
        db.execute("UPDATE rental_application_cases SET handoff_delivery=?,updated_at=? WHERE id=?",
                   ('not_required' if row['status'] == 'withdrawn' else 'sent', _stamp(), row['id']))
        if json.loads(row['plan_json']).get('continue_contact'):
            continue
        others=db.execute("SELECT COUNT(*) AS n FROM rental_application_cases WHERE account_id=? AND thread_key=? AND status IN ('collecting','waiting_options')",(account_id,thread_key)).fetchone()['n']
        if others:
            continue
        db.execute("UPDATE auto_reply_threads SET state=CASE WHEN state='paused' THEN state ELSE 'handoff' END,"
                   "updated_at=CURRENT_TIMESTAMP WHERE account_id=? AND thread_key=?", (account_id, thread_key))
        if row['conversation_key'].startswith('case:'):
            db.execute("UPDATE rentflow_cases SET state='handoff',updated_at=? WHERE id=?",
                       (_stamp(), (row['root_key'] or row['conversation_key']).split('#office:',1)[0][5:]))


def _display(field, item):
    if type(item) is bool:
        return '是' if item else '否'
    if field == 'monthly_rent':
        return f"{item['amount']:g} {item['currency']} / {item['period']}"
    if field in {'video_fee', 'mail_fee'}:
        scopes = {'both': '两项合计', 'all': '三项拍摄内容合计', 'walkthrough': '室内视频',
                  'exterior': '室外实况视频', 'door_sign': '室外公司名视频',
                  'interior_exterior': '室内与室外合计', 'walkthrough_door_sign': '室内与室外公司名合计',
                  'exterior_door_sign': '室外实况与室外公司名合计',
                  'receiving': '代收', 'photo': '拍照发送'}
        return '；'.join(f"{scopes[i['scope']]}：" + ('免费' if i['amount'] == 0 else
            f"{i['amount']:g} {i['currency']} / {i['unit'] or '计费周期待确认'}") for i in item['items'])
    return str(item)


def view(row):
    from .rental_location_policy import render_handler_identity
    data = dict(row)
    state = json.loads(data.pop('state_json'))
    decision = json.loads(data.pop('plan_json'))
    for holder in (state, decision):
        auto = holder.get('automation')
        if isinstance(auto, dict) and isinstance(auto.get('questions'), list):
            auto['questions'] = [render_handler_identity(q) if isinstance(q, str) else q
                                 for q in auto['questions']]
        if isinstance(holder.get('questions'), list):
            holder['questions'] = [render_handler_identity(q) if isinstance(q, str) else q
                                   for q in holder['questions']]
    if state.get('workflow_version') == 'rental-application-v1':
        state = upgrade_state(state)
        decision = plan(state)
        if data['status'] != 'application_in_progress':
            data['status'] = decision['status']
    data['plan'] = decision
    data['automation']=decision.get('automation',{})
    data['requirements'] = [
        {'field': field, 'label': label, 'confirmed': field in state.get('facts', {}),
         'value': state.get('facts', {}).get(field, {}).get('value'),
         'display': _display(field, state['facts'][field]['value']) if field in state.get('facts', {}) else '待确认',
         'evidence': state.get('facts', {}).get(field, {}).get('evidence', ''),
         'conflict': field in state.get('conflicts', {})}
        for field, label in LABELS.items() if field != 'rent_negotiable' and active_field(field)]
    data['missing_labels'] = [LABELS[f] for f in decision['missing'] if active_field(f)]
    data['review_reasons'] = decision['review_reasons']
    data['next_questions'] = [compensation_question(f) if f in decision.get('negotiation_fields', []) else QUESTIONS[f]
                              for f in decision['next_fields'] if active_field(f)]
    data['negotiating'] = [LABELS[f] for f in decision.get('negotiation_fields', [])]
    data['conditions']=state.get('conditions',{})
    data['reask_fields']=state.get('reask_fields',[])
    data['validation_issues']=state.get('validation_issues',[])
    data['budget_usd'] = BUDGET_USD
    data['lease_term_policy'] = '租期不限，记录对方条件'
    return data


def contact_cases(db, account_id, recipient):
    from .rental_contacts import canonical
    recipient=canonical(db,recipient)
    return [view(row) for row in db.execute(
        'SELECT * FROM rental_application_cases WHERE account_id=? AND recipient=? ORDER BY updated_at DESC,id DESC',
        (account_id, recipient.strip().lower())).fetchall()]


def application_queue(db):
    from .rental_autonomy import enabled as autonomous
    if autonomous():return [view(r) for r in db.execute("SELECT * FROM rental_application_cases WHERE outcome NOT IN ('leased','lost') ORDER BY updated_at DESC,id DESC")]
    rows = [view(row) for row in db.execute(
        "SELECT * FROM rental_application_cases WHERE status IN ('ready_for_application','review_required','application_in_progress') "
        'ORDER BY created_at,id').fetchall()]
    return [row for row in rows if row['status'] in {'ready_for_application', 'review_required', 'application_in_progress'}]


def claim(db, case_id, owner, note=''):
    row = db.execute('SELECT * FROM rental_application_cases WHERE id=?', (case_id,)).fetchone()
    if row is None:
        raise LookupError('申请记录不存在')
    if view(row)['status'] not in {'ready_for_application', 'review_required', 'application_in_progress'}:
        raise RequirementsError('尚未移交的房源不能进入人工申请')
    owner, note = str(owner or '').strip(), str(note or '').strip()
    if not owner or len(owner) > 100 or len(note) > 2000:
        raise RequirementsError('请填写负责人（最多100字）及有效备注（最多2000字）')
    db.execute("UPDATE rental_application_cases SET status='application_in_progress',assigned_to=?,operator_note=?,"
               'claimed_at=?,updated_at=? WHERE id=?', (owner, note, row['claimed_at'] or _stamp(), _stamp(), case_id))
    db.execute("UPDATE rental_tasks SET status='done',owner=? WHERE case_id=? AND kind='handoff' AND status IN ('open','blocked')",(owner,case_id))
    db.execute("UPDATE rental_tasks SET status='cancelled',note='申请由人工接手' WHERE root_key=? AND kind IN ('no_reply','return_question') AND status IN ('open','queued','blocked')",(row['root_key'] or row['conversation_key'],))
    from .rental_contacts import event
    event(db,'application.claimed',{'note':note},row['root_key'] or row['conversation_key'],case_id,owner)
    # An operator claim is an explicit handoff, even if the final reply failed.
    others=db.execute("SELECT 1 FROM rental_application_cases WHERE account_id=? AND thread_key=? AND id<>? AND status IN ('collecting','waiting_options')",(row['account_id'],row['thread_key'],case_id)).fetchone()
    if not others:
        db.execute("UPDATE auto_reply_threads SET state='handoff',updated_at=CURRENT_TIMESTAMP WHERE account_id=? AND thread_key=? AND state<>'paused'",(row['account_id'],row['thread_key']))
    if row['conversation_key'].startswith('case:'):
        db.execute("UPDATE rentflow_cases SET state='handoff',updated_at=? WHERE id=?", (_stamp(), (row['root_key'] or row['conversation_key']).split('#office:',1)[0][5:]))
    return view(db.execute('SELECT * FROM rental_application_cases WHERE id=?', (case_id,)).fetchone())
