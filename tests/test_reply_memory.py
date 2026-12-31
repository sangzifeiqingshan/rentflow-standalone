"""Historical mistakes must never become answers; all reuse is scoped and sourced."""
import copy
import json
from datetime import datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
from email_system import create_app
from email_system.db import get_db
from email_system import reply_memory as memory
from email_system.rental_preferences import reply_preferences
from email_system.rental_requirements import VERSION


@pytest.fixture
def ctx(tmp_path):
    app=create_app({'TESTING':True,'RENTAL_WORKFLOW':'application','RENTAL_AUTONOMOUS_ENABLED':True,
                    'RENTAL_REQUIRE_COMMERCIAL_ADDRESS':False,'LLM_API_KEY':'fixture-no-network'})
    with app.context():
        db=get_db()
        for n in (1,2):
            db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES(?,?,'invalid',587,'starttls','u','not-a-secret')",(str(n),f'sender{n}@example.test'))
            profile={'legal_name':f'Company {n} LLC','business_activity':'Amazon marketplace e-commerce','website':f'https://company{n}.test'}
            db.execute("INSERT INTO company_profiles(source_key,legal_name,profile_json,source_file,source_row,source_sha256) VALUES(?,?,?,'fixture',1,'digest')",(str(n),profile['legal_name'],json.dumps(profile)))
        ids=[r['id'] for r in db.execute('SELECT id FROM mail_accounts ORDER BY id')]
        companies=[r['id'] for r in db.execute('SELECT id FROM company_profiles ORDER BY id')]
        for aid,cid in zip(ids,companies): db.execute('INSERT INTO company_mailbox_bindings(account_id,company_id) VALUES(?,?)',(aid,cid))
        yield app,db,ids,companies


def root(account,label='root'): return f'mail:{account}:{label}'


def pin(db,r,aid,cid):
    date=memory._stamp(memory._now()-timedelta(days=60))
    db.execute('INSERT INTO company_conversation_bindings(conversation_key,account_id,company_id,created_at) VALUES(?,?,?,?) ON CONFLICT(conversation_key) DO NOTHING',(r,aid,cid,date))


def fact_case(db,aid,cid,*,contact='broker@example.test',prop='123 Main Street, Suite A',amount=2500,days=0,field='monthly_rent',evidence=None):
    label=f'case-{db.execute("SELECT COUNT(*) n FROM rental_application_cases").fetchone()["n"]}'
    r=root(aid,label);pin(db,r,aid,cid)
    body=evidence or f'The total rent for {prop} is USD {amount} per month.'
    timestamp=memory._stamp(memory._now()-timedelta(days=days,hours=1))
    db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,question,received_at,status) VALUES(?,?,?,?,?,?,'replied')",(aid,label,label,contact,body,timestamp))
    value={'amount':amount,'currency':'USD','period':'month'} if field=='monthly_rent' else True
    fact={'value':value,'evidence':body,'source_id':'current','message_key':label}
    state={'workflow_version':VERSION,'facts':{field:fact},'conflicts':{}}
    cidrow=db.execute("INSERT INTO rental_application_cases(conversation_key,root_key,account_id,recipient,property_id,office_reference,state_json,plan_json,version,last_message_key) VALUES(?,?,?,?,?,?,?,'{}',1,?) RETURNING id",(r,r,aid,contact,prop,prop,json.dumps(state),label)).fetchone()['id']
    return cidrow,r,state


def prepared(app,db,aid,cid,*,contact='broker@example.test',question='What is your company website?',state=None,label='next'):
    r=root(aid,label);pin(db,r,aid,cid)
    prefs=reply_preferences(db,r,pin=True)
    return memory.prepare(app,db,r,aid,contact,state or {},question,prefs)


def test_historic_wrong_and_unconfirmed_replies_are_all_quarantined(ctx):
    app,db,ids,companies=ctx
    for n,status in enumerate(('replied','uncertain','failed','processing','ignored','retrying')):
        label=f'history-{n}';pin(db,root(ids[0],label),ids[0],companies[0])
        db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,question,reply_body,status) VALUES(?,?,?,'broker@example.test','What is the business?','WRONG: We run a medical clinic, budget USD 90000.',?)",(ids[0],label,label,status))
    result=memory.backfill(app,db)
    assert result['historic_answers_auto_approved']==0
    with memory.store(app,db) as mem:
        assert mem.execute("SELECT COUNT(*) n FROM reply_memory_records WHERE kind='history' AND status='quarantined'").fetchone()['n']==6
    data=prepared(app,db,ids[0],companies[0],question='What is your business and budget?')
    assert 'medical clinic' not in json.dumps(data)
    assert not any('90000' in r['answer'] for r in data['answers'])


def test_company_context_is_pinned_and_no_other_company_answers_can_leak(ctx):
    app,db,ids,companies=ctx
    a=prepared(app,db,ids[0],companies[0])
    b=prepared(app,db,ids[1],companies[1])
    assert any('company1.test' in row['answer'] for row in a['answers'])
    assert 'company2.test' not in json.dumps(a)
    assert 'company1.test' not in json.dumps(b)
    db.execute('UPDATE company_mailbox_bindings SET company_id=? WHERE account_id=?',(companies[1],ids[0]))
    assert prepared(app,db,ids[0],companies[0])['scope']['company_id']==str(companies[0])


def test_property_and_contact_scopes_are_exact_and_data_is_reused_in_new_thread(ctx):
    app,db,ids,companies=ctx
    fact_case(db,ids[0],companies[0])
    fact_case(db,ids[0],companies[0],contact='other@example.test',amount=9000)
    fact_case(db,ids[0],companies[0],prop='123 Main Street, Suite B',amount=4500)
    fact_case(db,ids[1],companies[1],amount=8888)
    memory.backfill(app,db)
    data=prepared(app,db,ids[0],companies[0])
    assert {json.loads(r['value_json'])['amount'] for r in data['facts']}=={2500,4500}
    restored=memory.restore({},data,'Regarding 123 Main Street, Suite A, could we continue?')
    office=next(iter(restored['office_contexts'].values()))
    assert office['state']['facts']['monthly_rent']['value']['amount']==2500
    assert 'memory:' in office['state']['facts']['monthly_rent']['source_id']
    assert not memory.restore({},data,'Regarding Suite A only, could we continue?')
    assert not memory.restore({},data,'Regarding 123 Main Street, Suite AA, could we continue?')


@pytest.mark.parametrize('change',['source_text','case_value','company_profile','contact','property','condition','conflict','deleted'])
def test_current_source_changes_invalidate_existing_memory(ctx,change):
    app,db,ids,companies=ctx
    ident,r,state=fact_case(db,ids[0],companies[0])
    first=prepared(app,db,ids[0],companies[0]);assert first['facts']
    if change=='source_text': db.execute("UPDATE auto_reply_messages SET question='No quote exists' WHERE thread_key=?",(r.split(':',2)[2],))
    elif change=='case_value':
        state['facts']['monthly_rent']['value']['amount']=9999
        db.execute('UPDATE rental_application_cases SET state_json=? WHERE id=?',(json.dumps(state),ident))
    elif change=='company_profile': db.execute("UPDATE company_profiles SET profile_json='{}' WHERE id=?",(companies[0],))
    elif change=='contact': db.execute("UPDATE rental_application_cases SET recipient='someone@example.test' WHERE id=?",(ident,))
    elif change=='property': db.execute("UPDATE rental_application_cases SET office_reference='999 Other Street, Suite A' WHERE id=?",(ident,))
    elif change in {'condition','conflict'}:
        state['conditions' if change=='condition' else 'conflicts']={'monthly_rent':{'reason':'not confirmed'}}
        db.execute('UPDATE rental_application_cases SET state_json=? WHERE id=?',(json.dumps(state),ident))
    else: db.execute('DELETE FROM rental_application_cases WHERE id=?',(ident,))
    assert not memory.validate_context(app,db,first)
    # Changed source cannot revive the OLD version on next retrieval.
    new=prepared(app,db,ids[0],companies[0])
    assert not set(r['id'] for r in new['facts']) & {r['id'] for r in first['facts']}


def test_expiry_conflict_bare_answers_and_unfixed_identity_do_not_train_memory(ctx):
    app,db,ids,companies=ctx
    fact_case(db,ids[0],companies[0],prop='Expired Office',days=8)
    fact_case(db,ids[0],companies[0],prop='Conflict Office',amount=2500)
    fact_case(db,ids[0],companies[0],prop='Conflict Office',amount=3500)
    fact_case(db,ids[0],companies[0],prop='Bare Office',field='independent_office',evidence='Yes.')
    fact_case(db,ids[0],companies[0],prop='Question Office',field='independent_office',evidence='Does the room have independent office space?')
    ident,r,_=fact_case(db,ids[0],companies[0],prop='Unfixed Identity Office')
    db.execute('DELETE FROM company_conversation_bindings WHERE conversation_key=?',(r,))
    assert not prepared(app,db,ids[0],companies[0])['facts']


def test_cached_pdf_or_link_evidence_is_rechecked_without_fetching(ctx):
    app,db,ids,companies=ctx
    ident,r,state=fact_case(db,ids[0],companies[0])
    label=r.split(':',2)[2]
    quote=state['facts']['monthly_rent']['evidence']
    state['facts']['monthly_rent']['source_id']='link_0'
    db.execute('UPDATE rental_application_cases SET state_json=? WHERE id=?',(json.dumps(state),ident))
    db.execute("UPDATE auto_reply_messages SET question='Please see the attached brochure.' WHERE message_id=?",(label,))
    reply_id=db.execute('SELECT id FROM auto_reply_messages WHERE message_id=?',(label,)).fetchone()['id']
    db.execute("INSERT INTO reply_resources(reply_id,status,result_json) VALUES(?,'done',?)",(reply_id,json.dumps({'sources':[{'label':'https://listing.test/brochure.pdf','text':quote}],'warnings':[]})))
    data=prepared(app,db,ids[0],companies[0]);assert data['facts']
    db.execute("UPDATE reply_resources SET result_json='{}' WHERE reply_id=?",(reply_id,))
    assert not memory.validate_context(app,db,data)
    assert not prepared(app,db,ids[0],companies[0])['facts']


def test_memory_never_overrides_current_facts_conflicts_or_conditional_terms(ctx):
    app,db,ids,companies=ctx
    fact_case(db,ids[0],companies[0]);data=prepared(app,db,ids[0],companies[0])
    base={'workflow_version':VERSION,'office_contexts':{'a':{'reference':'123 Main Street, Suite A','state':{'facts':{'monthly_rent':{'value':{'amount':4200}}}}}}}
    assert memory.restore(base,data,'')==base
    for block in ('conflicts','conditions','unverified_previous'):
        state=copy.deepcopy(base);state['office_contexts']['a']['state']={'facts':{},block:{'monthly_rent':{}}}
        assert not memory.restore(state,data,'')['office_contexts']['a']['state']['facts']


def test_revoked_or_expired_memory_is_evicted_and_cannot_be_laundered(ctx):
    app,db,ids,companies=ctx
    fact_case(db,ids[0],companies[0]);data=prepared(app,db,ids[0],companies[0])
    restored=memory.restore({},data,'123 Main Street, Suite A')
    child=next(iter(restored['office_contexts'].values()))['state']
    assert child['facts']['monthly_rent']
    r=root(ids[0],'derived');pin(db,r,ids[0],companies[0])
    db.execute("INSERT INTO rental_application_cases(conversation_key,root_key,account_id,recipient,property_id,office_reference,state_json,plan_json,version,last_message_key) VALUES(?,?,?,'broker@example.test','123 Main Street, Suite A','123 Main Street, Suite A',?,'{}',1,'m')",(r,r,ids[0],json.dumps(child)))
    memory.remember_turn(app,db,r)
    with memory.store(app,db) as mem:
        assert mem.execute("SELECT COUNT(*) n FROM reply_memory_records WHERE kind='property_fact'").fetchone()['n']==1
        mem.execute("INSERT INTO reply_memory_exclusions(record_id,reason) VALUES(?,'revoked')",(data['facts'][0]['id'],))
    revoked=prepared(app,db,ids[0],companies[0])
    assert not revoked['facts']
    clean=memory.restore(restored,revoked,'')
    assert not next(iter(clean['office_contexts'].values()))['state']['facts']


def test_test_storage_is_physical_and_live_cannot_retrieve_test_even_with_identical_ids(ctx):
    app,db,ids,companies=ctx
    data=prepared(app,db,ids[0],companies[0])
    assert data['environment']=='test' and data['answers']
    assert db.execute('SELECT COUNT(*) n FROM reply_memory_records').fetchone()['n']==0
    with pytest.raises(ValueError):
        with memory.store(app,db,env='live'): pass
    app.config['TESTING']=False;app.config['RENTAL_OPERATING_MODE']='live'
    live=prepared(app,db,ids[1],companies[1])
    assert live['environment']=='live'
    assert all(r['company_id']==str(companies[1]) for r in db.execute('SELECT company_id FROM reply_memory_records'))
    assert 'company1.test' not in json.dumps(live)
    with pytest.raises(ValueError): memory.backfill(app,db,env='test')


def test_test_store_rejects_business_and_archive_paths(ctx):
    app,db,_,_=ctx
    app.config['REPLY_MEMORY_TEST_DATABASE']=app.config['DATABASE']
    with pytest.raises(ValueError):
        with memory.store(app,db): pass


def test_exclusion_and_duplicate_ingestion_are_durable(ctx):
    app,db,ids,companies=ctx
    fact_case(db,ids[0],companies[0])
    data=prepared(app,db,ids[0],companies[0]);row=data['facts'][0]
    with memory.store(app,db) as mem:
        before=mem.execute('SELECT COUNT(*) n FROM reply_memory_records').fetchone()['n']
        mem.execute("INSERT INTO reply_memory_exclusions(record_id,reason) VALUES(?,'wrong')",(row['id'],))
    memory.backfill(app,db)
    with memory.store(app,db) as mem:
        after_first_import=mem.execute('SELECT COUNT(*) n FROM reply_memory_records').fetchone()['n']
    memory.backfill(app,db)
    assert not memory.validate_context(app,db,data)
    assert not prepared(app,db,ids[0],companies[0])['facts']
    with memory.store(app,db) as mem:
        assert after_first_import>before
        assert mem.execute('SELECT COUNT(*) n FROM reply_memory_records').fetchone()['n']==after_first_import


def test_archive_failure_does_not_rollback_an_already_saved_delivery(ctx,monkeypatch):
    app,db,ids,_=ctx
    db.execute("INSERT INTO auto_reply_messages(account_id,message_id,status) VALUES(?,'accepted','replied')",(ids[0],))
    def fail(*args): raise OSError('test disk unavailable')
    monkeypatch.setattr(memory,'remember_reply',fail)
    memory.safe_remember_reply(app,db,1);db.commit()
    assert db.execute("SELECT status FROM auto_reply_messages WHERE message_id='accepted'").fetchone()['status']=='replied'


def test_queued_reply_jobs_are_archived_but_never_promoted(ctx):
    app,db,ids,companies=ctx
    pin(db,root(ids[0],'thread'),ids[0],companies[0])
    ident=db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,external_thread_key) VALUES(?,'broker@example.test','Re: office','Incorrect old reply','2026-12-01 08:00:00','sent','thread') RETURNING id",(ids[0],)).fetchone()['id']
    memory.safe_remember_job(app,db,ident)
    with memory.store(app,db) as mem:
        row=mem.execute('SELECT * FROM reply_memory_records WHERE source_key=?',('job:'+str(ident),)).fetchone()
        assert row['status']=='quarantined' and row['answer']=='Incorrect old reply'


def test_authenticated_page_filters_and_exclusion_and_test_environment(ctx):
    from fastapi.testclient import TestClient
    from asgi import create_app as create_http
    from test_fastapi_frontend import login
    app,db,ids,companies=ctx
    data=prepared(app,db,ids[0],companies[0]);db.commit()
    client=TestClient(create_http(runtime=app))
    assert client.get('/api/ui/reply-memory').json()['redirect']=='/login'
    csrf=login(client)
    response=client.get('/api/ui/reply-memory?company='+str(companies[0]))
    assert response.status_code==200
    assert response.json()['page']=='reply_memory' and response.json()['data']['environment']=='test'
    assert all(r['company_id']==str(companies[0]) for r in response.json()['data']['rows'])
    ident=data['answers'][0]['id']
    assert client.post(f'/api/ui/reply-memory/{ident}/exclude').status_code==400
    assert client.post(f'/api/ui/reply-memory/{ident}/exclude',data={'csrf_token':csrf}).status_code==200
    assert not any(r['id']==ident for r in prepared(app,db,ids[0],companies[0])['answers'])
    assert client.get('/api/ui/reply-memory?environment=live').status_code==400
    assert not client.get('/api/ui/reply-memory?q=%27%20OR%201=1%20--').json()['data']['rows']


def test_current_application_flow_restores_property_memory_and_records_trace(ctx,monkeypatch):
    app,db,ids,companies=ctx
    fact_case(db,ids[0],companies[0])
    r=root(ids[0],'new-thread');pin(db,r,ids[0],companies[0])
    content='Regarding 123 Main Street, Suite A, what is your company website?'
    db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,question,status) VALUES(?,'next','new-thread','broker@example.test',?,'processing')",(ids[0],content))
    db.commit()
    client=Mock();client.complete.return_value={'intent':'business','updates':[],'questions':['what is your company website?'],
        'office_reference':{'reference':'123 Main Street, Suite A','source_id':'current','evidence':content}}
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient',lambda *a,**k:client)
    from email_system.rental_application import run_turn
    result=run_turn(app,db,r,'next','thread-property',content,[])
    assert result['history_memory']['historic_outgoing_answers_reused']==0
    assert result['history_memory']['references']
    assert 'company1.test' in result['reply'] and 'company2.test' not in result['reply']
    saved=json.loads(db.execute('SELECT state_json FROM rental_application_cases WHERE root_key=?',(r,)).fetchone()['state_json'])
    assert saved['facts']['monthly_rent']['value']['amount']==2500
    assert not db.execute('SELECT 1 FROM mail_jobs').fetchone()
