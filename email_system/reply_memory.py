"""Scoped, evidence-checked reply memory. Historic outgoing prose is never an answer.

The live DB contains live memory only. Synthetic runs use a separate SQLite file.
Every reuse rechecks the source, company binding, property, conflicts and expiry.
"""
import copy
import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from email.utils import getaddresses
import re
import sqlite3

SCHEMA = '''
CREATE TABLE IF NOT EXISTS reply_memory_records (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 environment TEXT NOT NULL, company_id TEXT NOT NULL, account_id INTEGER NOT NULL,
 contact_email TEXT NOT NULL DEFAULT '', property_ref TEXT NOT NULL DEFAULT '',
 conversation_key TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL,
 source_key TEXT NOT NULL, source_hash TEXT NOT NULL,
 question TEXT NOT NULL DEFAULT '', answer TEXT NOT NULL DEFAULT '',
 field_name TEXT NOT NULL DEFAULT '', value_json TEXT NOT NULL DEFAULT '',
 evidence TEXT NOT NULL DEFAULT '', metadata_json TEXT NOT NULL DEFAULT '{}',
 status TEXT NOT NULL, reason TEXT NOT NULL, expires_at TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(environment,kind,source_key,source_hash)
);
CREATE INDEX IF NOT EXISTS idx_reply_memory_scope ON reply_memory_records(environment,company_id,contact_email,property_ref,kind);
CREATE TABLE IF NOT EXISTS reply_memory_exclusions (
 record_id INTEGER PRIMARY KEY, reason TEXT NOT NULL,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
'''
QUESTIONS = {
 'business': ('What is your company business activity?', r'amazon|business|e.?commerce|经营|业务'),
 'company': ('What is the tenant company name?', r'company.*name|which company|tenant.*name|公司名'),
 'website': ('What is your company website?', r'website|web site|官网|网址'),
 'budget': ('What is your monthly rental budget?', r'budget|预算'),
 'location': ('What cities or locations are you looking in?', r'cit(?:y|ies)|location|area|城市|地区'),
 'size': ('What office size do you need?', r'size|square|sq\.?\s*ft|面积'),
 'lease': ('What lease length do you need?', r'lease.*(?:length|term)|how long|租期'),
}
TOPICS = {
 'monthly_rent': r'\b(?:rent|rental|price|quote|cost)\b|租金|报价',
 'lease_term': r'lease|term|租期',
 'independent_water_bill': r'water|水费',
 'independent_electricity_bill': r'electric|电费',
 'garbage_bill': r'garbage|trash|垃圾', 'internet_bill': r'internet|wifi|网费',
 'independent_office': r'independent|private|独立', 'shared_office': r'shared|cowork|共享',
 'rental_available': r'available|vacan|可租',
 'rent_payment_methods': r'payment|pay|付款', 'deposit_one_pay_one': r'deposit|押',
 'payment_terms_detail':r'deposit|payment|prepay|押|付',
 'walkthrough_video':r'indoor|interior|inside|室内',
 'exterior_video':r'outdoor|outside|exterior|室外',
 'door_sign_video':r'sign|company.{0,15}name|门牌|公司名',
 'video_fee':r'video|film|record|视频|拍摄',
 'mail_receiving':r'\bmail\b|letter|post|收信|代收',
 'mail_photo':r'photo|picture|scan|照片|拍照',
 'mail_fee':r'\bmail\b|letter|post|收信|代收',
 'sublease_allowed':r'sublease|sublet|转租',
 'b_tenant_a_guarantor':r'guarant|担保',
}


def _json(value): return json.dumps(value, ensure_ascii=False, sort_keys=True)
def _hash(value): return hashlib.sha256(_json(value).encode()).hexdigest()
def _now(): return datetime.now(timezone.utc)
def _stamp(value=None): return (value or _now()).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
def _norm(value): return ' '.join(str(value or '').casefold().split())


def environment(app):
    # TESTING may replay production-shaped fixtures: it must still never use live memory.
    return 'test' if app.config.get('TESTING') or app.config.get('DEMO_MODE') or app.config.get('RENTAL_OPERATING_MODE') != 'live' else 'live'


@contextmanager
def store(app, db, *, env=None):
    selected = env or environment(app)
    if selected == 'live':
        if environment(app) != 'live': raise ValueError('测试或本地环境不能访问正式回复记忆')
        yield db
        return
    if selected != 'test': raise ValueError('知识库环境必须为 live 或 test')
    root = Path(app.instance_path).resolve()
    path = Path(app.config.get('REPLY_MEMORY_TEST_DATABASE') or root/'test-knowledge'/'reply-memory.sqlite3').resolve()
    from .landlord_knowledge import test_store_path
    forbidden = {Path(app.config['DATABASE']).resolve(), test_store_path(app), (root/'local-trial'/'reviews.sqlite3').resolve()}
    if path in forbidden: raise ValueError('回复测试记忆必须使用独立数据库文件')
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        tables = {r['name'] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables - {'reply_memory_records','reply_memory_exclusions','reply_memory_meta','sqlite_sequence'}:
            raise ValueError('指定文件不是隔离的回复测试知识库')
        connection.execute('CREATE TABLE IF NOT EXISTS reply_memory_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
        connection.execute("INSERT INTO reply_memory_meta VALUES('environment','test-only') ON CONFLICT(key) DO NOTHING")
        if connection.execute("SELECT value FROM reply_memory_meta WHERE key='environment'").fetchone()[0] != 'test-only':
            raise ValueError('测试记忆环境标记错误')
        connection.executescript(SCHEMA)
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally: connection.close()


def scope(db, root, account, contact):
    from .company_library import company_for_conversation
    from .rental_contacts import canonical
    profile = company_for_conversation(db, root, pin=False)
    return {'company_id':str(profile['id']) if profile else '', 'account_id':int(account),
            'company_name':str(profile.get('legal_name') or '') if profile else '',
            'contact_email':canonical(db, contact, account, root.split(':',2)[-1]),
            'conversation_key':root, 'profile_hash':_hash(profile or {})}


def _insert(mem, env, ctx, *, kind, source_key, fingerprint, question='', answer='', field='', value=None,
            evidence='', property_ref='', status='quarantined', reason='', metadata=None, expires=''):
    mem.execute('''INSERT INTO reply_memory_records(environment,company_id,account_id,contact_email,property_ref,
        conversation_key,kind,source_key,source_hash,question,answer,field_name,value_json,evidence,metadata_json,status,reason,expires_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(environment,kind,source_key,source_hash) DO NOTHING''',
        (env,ctx['company_id'],ctx['account_id'],ctx['contact_email'] if kind!='company_qa' else '',property_ref,
         ctx['conversation_key'],kind,source_key,fingerprint,question[:16000],answer[:24000],field,_json(value),
         evidence[:12000],_json({**(metadata or {}),'company_name':ctx.get('company_name','')}),status,reason,expires))


def _record_message(mem, db, env, row):
    root = 'mail:'+str(row['account_id'])+':'+(row['thread_key'] or row['message_id'])
    ctx = scope(db,root,row['account_id'],row['sender'])
    if not db.execute('SELECT 1 FROM company_conversation_bindings WHERE conversation_key=?',(root,)).fetchone():
        ctx['company_id']='';ctx['company_name']=''
    reason = '历史回复仅供核对；发送成功也不等于内容正确，禁止直接作为答案'
    if row['status'] != 'replied': reason = '草稿、失败、忽略或投递未确认；禁止作为成功回答复用'
    if not ctx['company_id']: reason = '公司绑定缺失；隔离保存，禁止跨身份复用'
    _insert(mem,env,ctx,kind='history',source_key='reply:'+str(row['id']),
        fingerprint=_hash([row['question'],row['reply_body'],row['status'],ctx['company_id']]),
        question=row['question'] or '',answer=row['reply_body'] or '',reason=reason,
        metadata={'reply_id':row['id'],'delivery_status':row['status'],'message_id':row['message_id']})


def _record_job(mem,db,env,row):
    peers={a.strip().lower() for _,a in getaddresses([row['recipients']]) if a}
    if len(peers)!=1 or not row['external_thread_key']: return
    peer=peers.pop()
    task=db.execute('SELECT root_key FROM rental_tasks WHERE job_id=? ORDER BY id LIMIT 1',(row['id'],)).fetchone()
    root=(task['root_key'] if task else '') or 'mail:'+str(row['account_id'])+':'+row['external_thread_key']
    ctx=scope(db,root,row['account_id'],peer)
    if not db.execute('SELECT 1 FROM company_conversation_bindings WHERE conversation_key=?',(root,)).fetchone():ctx['company_id']='';ctx['company_name']=''
    incoming=db.execute('SELECT body FROM external_inbound WHERE reply_job_id=? AND account_id=? LIMIT 1',(str(row['id']),row['account_id'])).fetchone()
    _insert(mem,env,ctx,kind='history',source_key='job:'+str(row['id']),
        fingerprint=_hash([row['body'],row['status'],ctx['company_id']]),question=incoming['body'] if incoming else '',
        answer=row['body'],reason='队列回复原文仅用于追溯，禁止直接变成标准答案',
        metadata={'job_id':row['id'],'delivery_status':row['status']})


def _evidence_source(db, row, fact):
    """Only original inbound text, never our reply or a generated summary."""
    key = str(fact.get('message_key') or '')
    messages = db.execute('''SELECT question body,received_at,message_id FROM auto_reply_messages
        WHERE account_id=? AND LOWER(sender)=? AND message_id=?
        UNION ALL SELECT body,created_at received_at,message_id FROM external_inbound
        WHERE account_id=? AND LOWER(sender)=? AND (message_id=? OR CAST(id AS TEXT)=?)''',
        (row['account_id'],row['recipient'].lower(),key,row['account_id'],row['recipient'].lower(),key,key)).fetchall()
    for message in messages:
        from .mail_content import current_business_text
        body = current_business_text(message['body'] or '')
        if fact.get('evidence') and fact['evidence'] in body:
            return body, message['received_at'], message['message_id']
    # Reuse ONLY an already stored, readable extraction for the cited source.
    # No URL fetch, IMAP request, OCR or PDF parser runs in memory retrieval.
    match=re.fullmatch(r'(attachment|link)_(\d+)',str(fact.get('source_id','')))
    if match:
        kind,index=match[1],int(match[2])
        if kind=='link':
            cached=db.execute("""SELECT r.result_json,m.received_at,m.message_id FROM reply_resources r
                JOIN auto_reply_messages m ON m.id=r.reply_id WHERE m.account_id=? AND LOWER(m.sender)=?
                AND m.message_id=? AND r.status IN ('done','partial')""",(row['account_id'],row['recipient'].lower(),key)).fetchone()
        else:
            cached=db.execute('''SELECT a.result_json,i.created_at received_at,i.message_id
                FROM inbound_attachment_analysis a JOIN external_inbound i ON i.id=a.inbound_id
                WHERE i.account_id=? AND LOWER(i.sender)=? AND (i.message_id=? OR CAST(i.id AS TEXT)=?)''',
                (row['account_id'],row['recipient'].lower(),key,key)).fetchone()
        if cached:
            try:
                parsed=json.loads(cached['result_json']);sources=parsed.get('sources',[])
                source=sources[index] if index<len(sources) else {}
                text=source.get('text','')
                if not parsed.get('warnings') and fact.get('evidence') and fact['evidence'] in text:
                    return text,cached['received_at'],cached['message_id']
            except (ValueError,TypeError,KeyError,IndexError):pass
    return None


def _usable_property(value):
    return bool(value and len(value)<500 and not re.match(r'(?i)^(?:base|unknown|pending|office|property|mail:|case:|办公室待确认|房源待确认)$',value.strip()))


def _case_fact_records(mem, db, env, case):
    from .rental_requirements import apply_extraction, VERSION, RequirementsError
    state = json.loads(case['state_json'])
    if case['outcome'] in {'lost','leased'} or case['status'] in {'withdrawn','not_suitable'} or state.get('automation',{}).get('phase')=='stopped': return
    ctx = scope(db,case['root_key'] or case['conversation_key'],case['account_id'],case['recipient'])
    root=(case['root_key'] or case['conversation_key']).split('#office:',1)[0]
    pinned=db.execute('SELECT company_id,created_at FROM company_conversation_bindings WHERE conversation_key=?',(root,)).fetchone()
    prop = case['office_reference'] or case['property_id']
    if not ctx['company_id'] or not pinned or str(pinned['company_id'])!=ctx['company_id'] or not _usable_property(prop): return
    for field, fact in state.get('facts',{}).items():
        if field not in TOPICS or not isinstance(fact,dict): continue
        if str(fact.get('source_id','')).startswith('memory:'): continue  # Never launder a reused fact into a fresh source.
        source = _evidence_source(db,case,fact)
        if not source: continue
        body, timestamp, message_id = source
        if timestamp < pinned['created_at']: continue  # Historic identity was not fixed when this evidence arrived.
        if '?' in fact.get('evidence','') or '？' in fact.get('evidence',''): continue
        if not re.search(TOPICS[field],fact.get('evidence',''),re.I):continue
        from .rental_dialogue import REFERENCE
        several=len({_norm(r) for r in REFERENCE.findall(body)})>1
        cached_source=str(fact.get('source_id','')).startswith(('attachment_','link_'))
        if (several or cached_source) and _norm(prop) not in _norm(fact['evidence']): continue
        if field in state.get('conflicts',{}) or field in state.get('conditions',{}): continue
        try:
            # Revalidate with NO previous question: bare Yes/No cannot train memory.
            update = {'field':field,'value':fact['value'],'source_id':'current','evidence':fact['evidence'],'correction':False}
            validated = apply_extraction({'workflow_version':VERSION,'facts':{},'conflicts':{}},
                {'intent':'business','updates':[update],'questions':[]},{'current':body},message_id)
            if validated.get('facts',{}).get(field,{}).get('value') != fact['value']: continue
            moment = datetime.fromisoformat(timestamp).replace(tzinfo=timezone.utc)
        except (ValueError, TypeError, KeyError, RequirementsError): continue
        expires = _stamp(moment+timedelta(days=7 if field in {'monthly_rent','rental_available','video_fee','mail_fee'} else 30))
        key = 'case:'+str(case['id'])+':'+field
        fingerprint = _hash([ctx['company_id'],prop,fact,source])
        _insert(mem,env,ctx,kind='property_fact',source_key=key,fingerprint=fingerprint,field=field,
            value=fact['value'],evidence=fact['evidence'],property_ref=prop,status='active',
            reason='原始来信证据与结构化字段复核通过；每次使用仍校验来源与时效',expires=expires,
            metadata={'case_id':case['id'],'fact':fact,'source_message_id':message_id,'source_hash':_hash(source),
                      'company_hash':ctx['profile_hash'],'reported_at':timestamp})


def _company_qa_records(mem,db,env,ctx,preferences):
    if not ctx['company_id']: return
    from .rental_requirements import _policy_answers
    for topic,(question,_) in QUESTIONS.items():
        state = {'reply_preferences':preferences,'intent':'business','questions':[question], 'facts':{},'style_id':'standard'}
        answers = _policy_answers(state)
        answer = '\n'.join(answers)
        if not answer or '?' in answer: continue
        digest = _hash([ctx['company_id'],ctx['profile_hash'],question,answer])
        _insert(mem,env,ctx,kind='company_qa',source_key=ctx['company_id']+':'+topic,fingerprint=digest,
            question=question,answer=answer,status='active',reason='根据当前绑定公司资料及当前租赁规则重新生成；不是复制历史回复',
            metadata={'topic':topic,'company_hash':ctx['profile_hash']})


def backfill(app, db, *, env=None, limit=2000):
    """Explicit local import. Old outgoing answers remain quarantined, including sent."""
    target=env or environment(app)
    if target != environment(app): raise ValueError('禁止跨正式/测试环境导入业务回复')
    with store(app,db,env=target) as mem:
        messages=db.execute('SELECT id,account_id,sender,thread_key,message_id,question,reply_body,status FROM auto_reply_messages ORDER BY id LIMIT ?', (max(1,min(int(limit),10000)),)).fetchall()
        for row in messages: _record_message(mem,db,target,dict(row))
        jobs=db.execute("SELECT id,account_id,recipients,external_thread_key,body,status FROM mail_jobs WHERE external_thread_key<>'' ORDER BY id LIMIT ?",(max(1,min(int(limit),10000)),)).fetchall()
        for row in jobs:_record_job(mem,db,target,dict(row))
        for row in db.execute('SELECT * FROM rental_application_cases ORDER BY id'): _case_fact_records(mem,db,target,dict(row))
        from .rental_preferences import reply_preferences
        from .company_library import company_for_conversation
        seeded=set()
        for binding in db.execute('SELECT account_id,company_id FROM company_mailbox_bindings ORDER BY account_id'):
            if binding['company_id'] in seeded:continue
            virtual_root='mail:'+str(binding['account_id'])+':memory-company-reference'
            profile=company_for_conversation(db,virtual_root,pin=False)
            if not profile:continue
            ctx={'company_id':str(profile['id']),'company_name':str(profile.get('legal_name') or ''),
                 'profile_hash':_hash(profile),'account_id':binding['account_id'],'contact_email':'',
                 'conversation_key':virtual_root}
            _company_qa_records(mem,db,target,ctx,reply_preferences(db,virtual_root,pin=False))
            seeded.add(binding['company_id'])
        return {'messages_checked':len(messages),'queued_replies_checked':len(jobs),
                'companies_refreshed':len(seeded),'historic_answers_auto_approved':0}


def _valid_fact(db,row,ctx,now):
    if not ctx['company_id'] or row['company_id']!=ctx['company_id'] or row['contact_email']!=ctx['contact_email']: return False
    if row['expires_at']<=_stamp(now): return False
    meta=json.loads(row['metadata_json'])
    source=db.execute('SELECT * FROM rental_application_cases WHERE id=?',(meta.get('case_id'),)).fetchone()
    if not source: return False
    source=dict(source)
    other=scope(db,source['root_key'] or source['conversation_key'],source['account_id'],source['recipient'])
    if other['company_id']!=ctx['company_id'] or other['contact_email']!=ctx['contact_email']: return False
    if other['profile_hash']!=meta.get('company_hash'): return False
    if _norm(source['office_reference'] or source['property_id'])!=_norm(row['property_ref']): return False
    state=json.loads(source['state_json']);field=row['field_name']
    if source['outcome'] in {'lost','leased'} or source['status'] in {'withdrawn','not_suitable'} or state.get('automation',{}).get('phase')=='stopped': return False
    if field in state.get('conflicts',{}) or field in state.get('conditions',{}): return False
    fact=state.get('facts',{}).get(field)
    if fact!=meta.get('fact'): return False
    evidence=_evidence_source(db,source,fact)
    return bool(evidence and _hash(evidence)==meta.get('source_hash'))


def prepare(app,db,root,account,contact,state,current,preferences):
    """Populate and retrieve only this company's currently validated knowledge."""
    ctx=scope(db,root,account,contact);env=environment(app);now=_now()
    result={'scope':ctx,'environment':env,'preferences_hash':_hash(preferences),'facts':[],'answers':[]}
    if not ctx['company_id']: return result
    with store(app,db) as mem:
        _company_qa_records(mem,db,env,ctx,preferences)
        for row in db.execute('SELECT * FROM rental_application_cases WHERE LOWER(recipient)=?',(ctx['contact_email'],)):
            _case_fact_records(mem,db,env,dict(row))
        rows=[dict(r) for r in mem.execute('''SELECT r.* FROM reply_memory_records r
            WHERE environment=? AND company_id=? AND status='active'
            AND (kind='company_qa' OR (kind='property_fact' AND contact_email=?))
            AND NOT EXISTS(SELECT 1 FROM reply_memory_exclusions e WHERE e.record_id=r.id)
            ORDER BY r.id DESC LIMIT 1000''',(env,ctx['company_id'],ctx['contact_email']))]
        seen=set();groups={}
        for row in rows:
            if row['kind']=='company_qa':
                meta=json.loads(row['metadata_json']);topic=meta.get('topic')
                if topic in seen or topic not in QUESTIONS or meta.get('company_hash')!=ctx['profile_hash']: continue
                # Current canonical source must still yield the exact stored answer.
                from .rental_requirements import _policy_answers
                actual='\n'.join(_policy_answers({'reply_preferences':preferences,'intent':'business','questions':[row['question']], 'facts':{},'style_id':'standard'}))
                if actual!=row['answer']: continue
                seen.add(topic)
                if re.search(QUESTIONS[topic][1],current,re.I): result['answers'].append(row)
            elif _valid_fact(db,row,ctx,now):
                groups.setdefault((_norm(row['property_ref']),row['field_name']),[]).append(row)
        for candidates in groups.values():
            # Conflicting still-current sources must be clarified, never picked by recency.
            if len({r['value_json'] for r in candidates})==1: result['facts'].append(candidates[0])
    return result


def restore(state,memory,current):
    """Restore a missing fact only into the EXACT identified office; never guess a room."""
    state=copy.deepcopy(state)
    valid_ids={str(r['id']) for r in memory['facts']}
    def evict(holder):
        for field,fact in list(holder.get('facts',{}).items()):
            source=str(fact.get('source_id',''))
            if source.startswith('memory:') and source.split(':',1)[1] not in valid_ids:
                holder['facts'].pop(field)
    evict(state)
    contexts=state.get('office_contexts',{})
    if not contexts:
        # A new thread may reuse facts only when the FULL known reference occurs
        # in its current message and exactly one property matches.
        matches={r['property_ref'] for r in memory['facts'] if re.search(r'(?<!\w)'+re.escape(_norm(r['property_ref']))+r'(?!\w)',_norm(current))}
        if len(matches)==1:
            from .rental_requirements import VERSION
            from .rental_dialogue import reference_key
            ref=matches.pop()
            state.setdefault('workflow_version',VERSION)
            state.setdefault('facts',{});state.setdefault('conflicts',{})
            office_id=reference_key(ref)
            state['office_contexts']={office_id:{'reference':ref,'property_id':ref,
                'state':{'workflow_version':VERSION,'facts':{},'conflicts':{}}}}
            state['active_office']=office_id;contexts=state['office_contexts']
    for office in contexts.values():
        ref=office.get('reference') or office.get('property_id') or ''
        child=office['state'];child.setdefault('facts',{})
        evict(child)
        for row in memory['facts']:
            field=row['field_name']
            if _norm(ref)!=_norm(row['property_ref']) or field in child['facts'] or field in child.get('conflicts',{}): continue
            if field in child.get('conditions',{}) or field in child.get('unverified_previous',{}): continue
            child['facts'][field]={'value':json.loads(row['value_json']),'evidence':row['evidence'],
                'source_id':'memory:'+str(row['id']),'message_key':json.loads(row['metadata_json'])['source_message_id']}
    return state


def validate_context(app,db,memory):
    """Close the race between retrieval and committing a generated reply."""
    ctx=memory['scope']
    if scope(db,ctx['conversation_key'],ctx['account_id'],ctx['contact_email'])!=ctx: return False
    from .rental_preferences import reply_preferences
    if _hash(reply_preferences(db,ctx['conversation_key'],pin=False))!=memory['preferences_hash']: return False
    with store(app,db) as mem:
        for row in [*memory['facts'],*memory['answers']]:
            if mem.execute('SELECT 1 FROM reply_memory_exclusions WHERE record_id=?',(row['id'],)).fetchone(): return False
            if row['kind']=='property_fact' and not _valid_fact(db,row,ctx,_now()): return False
    return True


def answer_notes(memory,state,current,reply):
    """Supplement unanswered questions with freshly checked company facts only.

    Historic outgoing prose is intentionally absent from both retrieval and generation.
    Property facts feed the existing per-office condition planner instead of free-form QA.
    """
    if not reply or '?' not in current: return reply,[]
    if state.get('intent') in {'stop_contact','wait','human','courtesy'}: return reply,[]
    from .rental_requirements import append_note
    used=[]
    for row in memory['answers'][:3]:
        answer=row['answer']
        # Avoid adding a second formulation when the normal reply already supplied the fact.
        tokens=set(re.findall(r'[a-z0-9]{3,}',answer.casefold()))-{'the','our','company','tenant','are','and','for','with','that','this'}
        overlap=sum(t in reply.casefold() for t in tokens)/max(1,len(tokens))
        if overlap>=.65: continue
        reply=append_note(reply,answer);used.append(row['id'])
    return reply,used


def remember_turn(app,db,root):
    with store(app,db) as mem:
        for row in db.execute('SELECT * FROM rental_application_cases WHERE root_key=? OR conversation_key=?',(root,root)):
            _case_fact_records(mem,db,environment(app),dict(row))


def remember_reply(app,db,reply_id):
    row=db.execute('SELECT id,account_id,sender,thread_key,message_id,question,reply_body,status FROM auto_reply_messages WHERE id=?',(reply_id,)).fetchone()
    if row:
        with store(app,db) as mem: _record_message(mem,db,environment(app),dict(row))


def safe_remember_reply(app,db,reply_id):
    """Archive failure cannot roll back an already accepted SMTP submission."""
    db.execute('SAVEPOINT reply_memory_archive')
    try:
        remember_reply(app,db,reply_id)
        db.execute('RELEASE SAVEPOINT reply_memory_archive')
    except Exception as exc:
        db.execute('ROLLBACK TO SAVEPOINT reply_memory_archive')
        db.execute('RELEASE SAVEPOINT reply_memory_archive')
        app.logger.warning('回复记忆归档失败，保留原投递结果：%s',type(exc).__name__)


def safe_remember_job(app,db,job_id):
    row=db.execute('SELECT id,account_id,recipients,external_thread_key,body,status FROM mail_jobs WHERE id=?',(job_id,)).fetchone()
    if not row or not row['external_thread_key']: return
    db.execute('SAVEPOINT reply_memory_job_archive')
    try:
        with store(app,db) as mem:_record_job(mem,db,environment(app),dict(row))
        db.execute('RELEASE SAVEPOINT reply_memory_job_archive')
    except Exception as exc:
        db.execute('ROLLBACK TO SAVEPOINT reply_memory_job_archive')
        db.execute('RELEASE SAVEPOINT reply_memory_job_archive')
        app.logger.warning('队列回复记忆归档失败，保留原投递结果：%s',type(exc).__name__)


def page(app,db,*,env=None,company='',contact='',property_ref='',status='all',query='',page=1):
    env=env or environment(app)
    where=['environment=?'];args=[env]
    if company: where.append('company_id=?');args.append(company)
    if contact: where.append('contact_email=?');args.append(contact.strip().lower())
    if property_ref: where.append('property_ref=?');args.append(property_ref)
    if status in {'active','quarantined'}: where.append('status=?');args.append(status)
    if query:
        term='%'+query.strip()[:200].lower().replace('!','!!').replace('%','!%').replace('_','!_')+'%'
        where.append("(LOWER(question) LIKE ? ESCAPE '!' OR LOWER(answer) LIKE ? ESCAPE '!' OR LOWER(contact_email) LIKE ? ESCAPE '!')");args += [term]*3
    with store(app,db,env=env) as mem:
        clause=' WHERE '+' AND '.join(where)
        total=mem.execute('SELECT COUNT(*) n FROM reply_memory_records'+clause,args).fetchone()['n']
        pages=max(1,(total+49)//50);page=max(1,min(int(page),pages))
        rows=[dict(r) for r in mem.execute('SELECT * FROM reply_memory_records'+clause+' ORDER BY id DESC LIMIT 50 OFFSET ?',(*args,(page-1)*50))]
        counts={r['status']:r['n'] for r in mem.execute('SELECT status,COUNT(*) n FROM reply_memory_records WHERE environment=? GROUP BY status',(env,))}
        excluded={r['record_id'] for r in mem.execute('SELECT record_id FROM reply_memory_exclusions')}
    for row in rows:
        row['metadata']=json.loads(row.pop('metadata_json'));row['expired']=bool(row['expires_at'] and row['expires_at']<_stamp())
        row['excluded']=row['id'] in excluded
        row['detail_href']='/inbox/replies/'+str(row['metadata']['reply_id']) if row['kind']=='history' and env=='live' else ''
    companies=[dict(r) for r in db.execute('SELECT id,legal_name FROM company_profiles ORDER BY id')]
    return {'rows':rows,'total':total,'page':page,'pages':pages,'counts':counts,'environment':env,'companies':companies,'can_sync':env==environment(app),
        'filters':{'company':company,'contact':contact,'property_ref':property_ref,'status':status,'q':query},
        'note':'历史回复默认隔离，不因发送成功自动变成标准答案；可复用条目每次都校验当前公司、联系人、房源、出处、冲突与时效。'}
