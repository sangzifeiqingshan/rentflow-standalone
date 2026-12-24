"""Rental qualification turns, durable application handoff and read models."""
import json
from datetime import datetime, timezone

from .db import begin_write
from .rental_requirements import (VERSION, LABELS, QUESTIONS, BUDGET_USD,
    RequirementsError, apply_extraction, extraction_messages, plan, reply_for,
    upgrade_state, compensation_question)
from .rentflow_agent.llm_client import OpenAICompatibleClient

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
            return int(account), row['sender'].strip().lower(), thread
    elif conversation_key.startswith('case:'):
        row = db.execute('SELECT c.account_id,c.recipient,j.outbound_id FROM rentflow_cases c '
                         'LEFT JOIN mail_jobs j ON j.id=c.first_job_id WHERE c.id=?',
                         (conversation_key[5:],)).fetchone()
        if row:
            return row['account_id'], row['recipient'].strip().lower(), row['outbound_id'] or ''
    raise RequirementsError('租赁会话无法关联到真实的账号和联系人')


def save_projection(db, conversation_key, message_key, property_id, version, state, decision):
    account, recipient, thread = _identity(db, conversation_key, message_key)
    delivery = 'pending' if decision['status'] in HANDOFF_STATUSES and decision['status'] != 'withdrawn' else 'not_required'
    db.execute('''INSERT INTO rental_application_cases
        (conversation_key,account_id,recipient,thread_key,property_id,status,state_json,plan_json,
         version,last_message_key,handoff_delivery,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(conversation_key) DO UPDATE SET
          recipient=excluded.recipient,thread_key=excluded.thread_key,property_id=excluded.property_id,
          status=excluded.status,state_json=excluded.state_json,plan_json=excluded.plan_json,
          version=excluded.version,last_message_key=excluded.last_message_key,
          handoff_delivery=excluded.handoff_delivery,updated_at=excluded.updated_at''',
        (conversation_key, account, recipient, thread, str(property_id), decision['status'],
         json.dumps(state, ensure_ascii=False), json.dumps(decision, ensure_ascii=False),
         version, str(message_key), delivery, _stamp()))


def run_turn(app, db, conversation_key, message_key, property_id, content, history, inbound_id=None):
    row = db.execute('SELECT result_json FROM rentflow_turns WHERE conversation_key=? AND message_key=?',
                     (conversation_key, str(message_key))).fetchone()
    if row:
        db.commit()
        return json.loads(row['result_json'])
    controlled = db.execute('SELECT status,assigned_to FROM rental_application_cases WHERE conversation_key=?',
                            (conversation_key,)).fetchone()
    if controlled and controlled['status'] == 'application_in_progress':
        db.commit()
        return {'action': 'handoff', 'reply': '', 'handoff': True, 'completed': False,
                'reason': '人工已接手租赁申请，自动沟通已停止', 'workflow_version': VERSION}
    if controlled and controlled['status'] == 'withdrawn':
        db.commit()
        return {'action': 'none', 'reply': '', 'handoff': False, 'completed': False,
                'stop_contact': True, 'reason': '对方已要求停止联系', 'workflow_version': VERSION}
    previous = db.execute('SELECT version,state_json FROM rentflow_turns WHERE conversation_key=? ORDER BY version DESC LIMIT 1',
                          (conversation_key,)).fetchone()
    version = previous['version'] if previous else 0
    previous_state = json.loads(previous['state_json']) if previous else {}
    state = upgrade_state(previous_state) if previous_state.get('workflow_version') in {VERSION, 'rental-application-v1'} else {
        'workflow_version': VERSION, 'facts': {}, 'conflicts': {}, 'history': history,
    }
    if not app.config.get('LLM_API_KEY'):
        db.commit()
        raise RuntimeError('请配置 LLM_API_KEY 后使用租赁条件识别；不会自动发信或付款')
    # Mail adapters supply only successfully submitted replies. A generated draft
    # saved before an SMTP failure must never establish the meaning of "Yes".
    actual_history = history[-24:]
    sources = {'current': content[:50000]}
    for index, item in enumerate(actual_history):
        if item.get('speaker') == 'customer':
            sources[f'history_{index}'] = str(item.get('text', ''))[:12000]
    from .reply_attachments import attachment_context
    documents = attachment_context(db, inbound_id)
    if documents:
        for index, source in enumerate(documents.get('sources', [])[:10]):
            sources[f'attachment_{index}'] = source['text'][:24000]
    last_question = next((item.get('text', '') for item in reversed(actual_history)
                          if item.get('speaker') == 'assistant'), '')
    saved_draft = next((item.get('text', '') for item in reversed(state.get('history', []))
                        if item.get('speaker') == 'assistant'), '')
    if not last_question or last_question != saved_draft:
        state['last_asked_fields'] = []
        state['last_negotiation_fields'] = []
    db.commit()
    client = OpenAICompatibleClient(app.config['LLM_BASE_URL'], app.config['LLM_API_KEY'],
        app.config['LLM_MODEL'], timeout=app.config['LLM_TIMEOUT'], connect_retries=app.config['LLM_RETRIES'])
    raw = client.complete(extraction_messages(state, sources, last_question))
    state = apply_extraction(state, raw, sources, str(message_key), last_question)
    decision = plan(state)
    reply = reply_for(state, decision)
    state['last_asked_fields'] = decision['next_fields'] if state['intent'] == 'business' else []
    state['last_negotiation_fields'] = decision.get('negotiation_fields', []) if state['intent'] == 'business' else []
    state['history'] = [*actual_history, {'speaker': 'customer', 'text': content},
                        *([{'speaker': 'assistant', 'text': reply}] if reply else [])][-48:]
    state['property_id'] = str(property_id)
    result = {'action': 'send_email' if reply else 'none', 'reply': reply,
              'handoff': False, 'completed': False, 'finance_pending': False,
              'handoff_after_send': decision['status'] in HANDOFF_STATUSES and bool(reply),
              'stop_contact': decision['status'] == 'withdrawn',
              'application_status': decision['status'], 'reason': '；'.join(decision['review_reasons']),
              'requirements': decision, 'workflow_version': VERSION}
    begin_write(db)
    try:
        cached = db.execute('SELECT result_json FROM rentflow_turns WHERE conversation_key=? AND message_key=?',
                            (conversation_key, str(message_key))).fetchone()
        if cached:
            db.commit()
            return json.loads(cached['result_json'])
        current = db.execute('SELECT MAX(version) AS version FROM rentflow_turns WHERE conversation_key=?',
                             (conversation_key,)).fetchone()['version'] or 0
        if current != version:
            raise RuntimeError('租赁会话已更新，请按原消息重试')
        save_projection(db, conversation_key, str(message_key), property_id, version + 1, state, decision)
        db.execute('INSERT INTO rentflow_turns(conversation_key,message_key,version,state_json,result_json) VALUES(?,?,?,?,?)',
                   (conversation_key, str(message_key), version + 1, json.dumps(state, ensure_ascii=False),
                    json.dumps(result, ensure_ascii=False)))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return result


def delivered(db, account_id, thread_key, *, message_key=None, job_id=None):
    """Pause only after the corresponding acknowledgement actually sends."""
    rows = db.execute('SELECT * FROM rental_application_cases WHERE account_id=? AND thread_key=?',
                      (account_id, thread_key)).fetchall()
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
        db.execute("UPDATE auto_reply_threads SET state=CASE WHEN state='paused' THEN state ELSE 'handoff' END,"
                   "updated_at=CURRENT_TIMESTAMP WHERE account_id=? AND thread_key=?", (account_id, thread_key))
        if row['conversation_key'].startswith('case:'):
            db.execute("UPDATE rentflow_cases SET state='handoff',updated_at=? WHERE id=?",
                       (_stamp(), row['conversation_key'][5:]))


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
    data = dict(row)
    state = json.loads(data.pop('state_json'))
    decision = json.loads(data.pop('plan_json'))
    if state.get('workflow_version') == 'rental-application-v1':
        state = upgrade_state(state)
        decision = plan(state)
        if data['status'] != 'application_in_progress':
            data['status'] = decision['status']
    data['plan'] = decision
    data['requirements'] = [
        {'field': field, 'label': label, 'confirmed': field in state.get('facts', {}),
         'value': state.get('facts', {}).get(field, {}).get('value'),
         'display': _display(field, state['facts'][field]['value']) if field in state.get('facts', {}) else '待确认',
         'evidence': state.get('facts', {}).get(field, {}).get('evidence', ''),
         'conflict': field in state.get('conflicts', {})}
        for field, label in LABELS.items() if field != 'rent_negotiable']
    data['missing_labels'] = [LABELS[f] for f in decision['missing']]
    data['review_reasons'] = decision['review_reasons']
    data['next_questions'] = [compensation_question(f) if f in decision.get('negotiation_fields', []) else QUESTIONS[f]
                              for f in decision['next_fields']]
    data['negotiating'] = [LABELS[f] for f in decision.get('negotiation_fields', [])]
    data['budget_usd'] = BUDGET_USD
    data['lease_term_policy'] = '租期不限，记录对方条件'
    return data


def contact_cases(db, account_id, recipient):
    return [view(row) for row in db.execute(
        'SELECT * FROM rental_application_cases WHERE account_id=? AND recipient=? ORDER BY updated_at DESC,id DESC',
        (account_id, recipient.strip().lower())).fetchall()]


def application_queue(db):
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
    # An operator claim is an explicit handoff, even if the final reply failed.
    db.execute("UPDATE auto_reply_threads SET state='handoff',updated_at=CURRENT_TIMESTAMP "
               "WHERE account_id=? AND thread_key=? AND state<>'paused'", (row['account_id'], row['thread_key']))
    if row['conversation_key'].startswith('case:'):
        db.execute("UPDATE rentflow_cases SET state='handoff',updated_at=? WHERE id=?", (_stamp(), row['conversation_key'][5:]))
    return view(db.execute('SELECT * FROM rental_application_cases WHERE id=?', (case_id,)).fetchone())
