"""Business regressions: room isolation, commitments, queued delivery and handoff."""
import copy
import json
from datetime import datetime,timedelta,timezone
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from email_system.db import get_db
from email_system.rental_dialogue import process_turn,reference_key
from email_system.rental_application import run_turn,claim,contact_cases,delivered
from email_system.rental_contacts import save_contact,suppress
from email_system.rental_workflow import after_sent,tick,stamp,parse_due,update_case,queue_task,export_cases
from email_system.rental_lab import replay
from test_rental_application import system,complete_state,full_extraction,extraction


ROOT='mail:1:thread-1'


def turn(state,raw,text,key='m2'):
    return process_turn(state,raw,{'current':text},key,'Office A')


def ready_case(system,monkeypatch):
    text,raw=full_extraction()
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',Mock(return_value=raw))
    runtime=system.state.runtime;db=get_db();save_contact(db,'agent@example.com',timezone='America/New_York')
    run_turn(runtime,db,ROOT,'m1','A',text,[])
    return db.execute('SELECT * FROM rental_application_cases').fetchone()


def login(system):
    client=TestClient(system);token=client.get('/api/ui/setup').json()['csrf_token']
    client.post('/api/ui/setup',data={'csrf_token':token,'password':'test-password','confirm':'test-password'})
    token=client.get('/api/ui/login').json()['csrf_token']
    client.post('/api/ui/login',data={'csrf_token':token,'password':'test-password'})
    return client


def test_switch_without_reference_does_not_merge_other_office_price_and_bills():
    text='Another office is available. Rent is USD 4800 per month.'
    state,results,output=turn(complete_state(),extraction('monthly_rent',{'amount':4800,'currency':'USD','period':'month'},'Rent is USD 4800 per month.'),text)
    assert output['clarification'] and not output['handoff_after_send']
    assert results[0][2]['facts']['monthly_rent']['value']['amount']==5000
    assert 'Which specific office' in output['reply']


def test_explicit_new_office_never_inherits_previous_utilities():
    text='Suite B rent is USD 4800 per month.'
    raw=extraction('monthly_rent',{'amount':4800,'currency':'USD','period':'month'},text)
    raw['office_reference']={'reference':'Suite B','source_id':'current','evidence':text}
    state,results,output=turn(complete_state(),raw,text)
    assert set(results[0][2]['facts'])=={'monthly_rent'}
    assert output['active_plan']['status']=='collecting'
    assert state['office_contexts']['base']['state']['facts']['independent_water_bill']['value'] is True


def test_two_offices_keep_independent_scoped_evidence_and_no_history_import():
    a='Suite A rent is USD 4000 per month.';b='Suite B is a shared office.'
    raw={'offices':[
        {'reference':'Suite A','evidence':a,'extraction':extraction('monthly_rent',{'amount':4000,'currency':'USD','period':'month'},a)},
        {'reference':'Suite B','evidence':b,'extraction':{'intent':'business','questions':[],'updates':[
            extraction('shared_office',True,b)['updates'][0],
            extraction('independent_water_bill',True,'Full separate water bills are available.','history_0')['updates'][0]]}}]}
    state,results,output=process_turn({},raw,{'current':a+'\n'+b,'history_0':'Full separate water bills are available.'},'m1','unknown')
    rooms=state['office_contexts']
    assert rooms[reference_key('Suite A')]['state']['facts']['monthly_rent']['value']['amount']==4000
    assert 'monthly_rent' not in rooms[reference_key('Suite B')]['state']['facts']
    assert 'independent_water_bill' not in rooms[reference_key('Suite B')]['state']['facts']
    assert results[1][3]['status']=='not_suitable' and results[1][3]['continue_contact']
    assert not output['handoff_after_send']


def test_unsupported_currency_is_clarified_but_valid_facts_survive():
    text='The monthly rent is $4800. This is a commercial address.'
    raw=extraction('monthly_rent',{'amount':4800,'currency':'USD','period':'month'},'The monthly rent is $4800.')
    raw['updates']+=extraction('commercial_address',True,'This is a commercial address.')['updates']
    state,results,output=turn({},raw,text)
    assert 'monthly_rent' not in results[0][2]['facts']
    assert results[0][2]['facts']['commercial_address']['value'] is True
    assert output['active_plan']['clarification'] and 'USD' in output['reply']


def test_reject_office_asks_broker_for_alternatives_without_closing_contact():
    text='This is a shared office.'
    state,results,output=turn({},extraction('shared_office',True,text),text)
    assert results[0][3]['continue_contact'] and not output['handoff_after_send']
    assert 'another available independent commercial office' in output['reply']


def test_bill_after_application_is_conditional_not_confirmed():
    state=complete_state();state['facts'].pop('independent_water_bill')
    text='We can provide water bills only after application approval.'
    raw=extraction('independent_water_bill',True,text)
    raw['conditions']=[{'field':'independent_water_bill','evidence':text,'condition':'after application approval'}]
    state,results,output=turn(state,raw,text)
    assert 'independent_water_bill' not in results[0][2]['facts']
    assert output['active_plan']['status']=='review_required'
    assert results[0][2]['conditions']['independent_water_bill']['evidence']==text


def test_human_owned_room_is_excluded_while_other_room_advances():
    a='Suite A is a shared office.';b='Suite B is a commercial address.'
    raw={'offices':[{'reference':'Suite A','evidence':a,'extraction':extraction('shared_office',True,a)},
                   {'reference':'Suite B','evidence':b,'extraction':extraction('commercial_address',True,b)}]}
    state,results,output=process_turn({},raw,{'current':a+'\n'+b},'m1','P',controlled_offices={reference_key('Suite A')})
    assert len(results)==1 and results[0][0]==reference_key('Suite B')
    assert 'Suite A' not in output['reply']


def test_no_options_stays_waiting_not_global_stop():
    text='We have no offices available at present.'
    raw={'intent':'business','updates':[],'questions':[],'conversation_intent':'no_options'}
    _,_,output=turn({},raw,text)
    assert output['active_plan']['status']=='waiting_options' and not output['stop_contact']


def test_grounded_global_stop_cancels_followup(system,monkeypatch):
    runtime=system.state.runtime
    with runtime.context():
        db=get_db();ready_case(system,monkeypatch)
        db.execute("UPDATE rental_application_cases SET status='collecting'")
        after_sent(runtime,db,1,'thread-1','agent@example.com')
        raw={'intent':'stop_contact','updates':[],'questions':[],'stop_scope':{'scope':'contact','evidence':'Do not contact us again.'}}
        monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',Mock(return_value=raw))
        result=run_turn(runtime,db,ROOT,'m2','A','Do not contact us again.',[])
        assert result['stop_contact']
        assert db.execute('SELECT scope FROM rental_suppressions').fetchone()[0]=='contact'
        assert not db.execute("SELECT 1 FROM rental_tasks WHERE kind='no_reply' AND status IN ('open','queued')").fetchone()


def test_followup_schedules_once_and_honors_cap_and_pause(system):
    runtime=system.state.runtime;runtime.config['RENTAL_FOLLOWUP_ENABLED']=True
    with runtime.context():
        db=get_db();save_contact(db,'agent@example.com',timezone='America/New_York')
        after_sent(runtime,db,1,'thread-1','agent@example.com');after_sent(runtime,db,1,'thread-1','agent@example.com')
        assert db.execute("SELECT COUNT(*) FROM rental_tasks WHERE kind='no_reply'").fetchone()[0]==1
        db.execute("UPDATE rental_tasks SET due_at='2020-01-01 00:00:00'");db.commit()
    assert tick(runtime)==1 and tick(runtime)==0
    with runtime.context():
        db=get_db();row=db.execute("SELECT * FROM rental_tasks WHERE kind='no_reply'").fetchone()
        job=db.execute('SELECT * FROM mail_jobs WHERE id=?',(row['job_id'],)).fetchone()
        assert job['external_thread_key']=='thread-1' and job['account_pool']==0
        assert job['body'].startswith('Hello,') and job['external_case_id'].startswith('rentflow:followup:')
        db.execute("UPDATE rental_tasks SET status='sent'")
        after_sent(runtime,db,1,'thread-1','agent@example.com')
        db.execute("UPDATE rental_tasks SET status='sent'")
        after_sent(runtime,db,1,'thread-1','agent@example.com')
        assert db.execute("SELECT COUNT(*) FROM rental_tasks WHERE kind='no_reply'").fetchone()[0]==2


def test_new_inbound_supersedes_already_queued_followup_before_smtp(system,monkeypatch):
    from email_system.rental_dispatch import guard_send,SuppressedRentalContact
    runtime=system.state.runtime
    with runtime.context():
        db=get_db();save_contact(db,'agent@example.com',timezone='America/New_York')
        after_sent(runtime,db,1,'thread-1','agent@example.com')
        row=db.execute('SELECT * FROM rental_tasks').fetchone();queue_task(runtime,db,row)
        job=db.execute('SELECT * FROM mail_jobs').fetchone()
        text,raw=full_extraction();monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',Mock(return_value=raw))
        run_turn(runtime,db,ROOT,'m1','P',text,[])
        with pytest.raises(SuppressedRentalContact):guard_send(db,job)


def test_explicit_promise_due_requires_timezone_and_delays_reminder(system,monkeypatch):
    now=datetime(2026,12,28,12,tzinfo=timezone.utc)
    assert parse_due('Tomorrow','',now) is None
    assert parse_due('Tomorrow','America/New_York',now)==datetime(2026,12,29,22,tzinfo=timezone.utc)
    assert parse_due('2026-02-31','America/New_York',now) is None
    with system.state.runtime.context():
        db=get_db();ready_case(system,monkeypatch)
        due=stamp(datetime.now(timezone.utc)+timedelta(days=7))
        db.execute("UPDATE rental_application_cases SET status='collecting'")
        db.execute("INSERT INTO rental_tasks(task_key,root_key,kind,due_at) VALUES('promise',?,'promise',?)",(ROOT,due))
        after_sent(system.state.runtime,db,1,'thread-1','agent@example.com')
        assert db.execute("SELECT due_at FROM rental_tasks WHERE kind='no_reply'").fetchone()[0]>due


def test_claim_cancels_pending_followup_and_new_mail_alerts_owner(system,monkeypatch):
    with system.state.runtime.context():
        db=get_db();row=ready_case(system,monkeypatch)
        claim(db,row['id'],'Operator');db.commit()
        run_turn(system.state.runtime,db,ROOT,'m2','A','Any news?',[])
        assert db.execute('SELECT needs_attention FROM rental_application_cases').fetchone()[0]=='new_mail'
        assert db.execute("SELECT status FROM rental_tasks WHERE kind='handoff'").fetchone()[0]=='done'
        assert run_turn(system.state.runtime,db,ROOT,'m1','A','old cached message',[])['action']=='handoff'


def test_return_specified_question_keeps_audit_and_requires_new_confirmation(system,monkeypatch):
    runtime=system.state.runtime
    with runtime.context():
        db=get_db();row=ready_case(system,monkeypatch);claim(db,row['id'],'Operator')
        update_case(db,row['id'],'return_questions','Operator','Reconfirm separate water bill',['independent_water_bill'])
        assert db.execute('SELECT MAX(version) FROM rentflow_turns').fetchone()[0]==2
        monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',Mock(return_value={'intent':'business','updates':[],'questions':[]}))
        result=run_turn(runtime,db,ROOT,'m2','A','Thanks',[])
        assert result['application_status']=='collecting'
        assert 'independent_water_bill' in result['requirements']['next_fields']
        assert json.loads(db.execute('SELECT state_json FROM rentflow_turns WHERE version=1').fetchone()[0])['facts']['independent_water_bill']['value'] is True
        assert run_turn(runtime,db,ROOT,'m1','A','old cached message',[])['action']=='none'


def test_actual_leased_result_needs_owner_and_reason_and_manual_claim(system,monkeypatch):
    with system.state.runtime.context():
        db=get_db();row=ready_case(system,monkeypatch)
        with pytest.raises(ValueError):update_case(db,row['id'],'leased','Operator','Signed')
        claim(db,row['id'],'Operator')
        update_case(db,row['id'],'submitted','Operator','Application sent by our operator')
        with pytest.raises(ValueError):update_case(db,row['id'],'leased','Operator','')
        update_case(db,row['id'],'leased','Operator','Lease signed and actual handover confirmed')
        assert db.execute('SELECT outcome FROM rental_application_cases').fetchone()[0]=='leased'
        data=export_cases(db).decode('utf-8-sig')
        assert 'USD' in data and 'Lease signed and actual handover confirmed' in data


def test_lab_reuses_room_engine_and_never_creates_mail_jobs(system):
    with system.state.runtime.context():
        db=get_db();text='This is a commercial address.'
        result=replay(system.state.runtime,db,'',text,extraction('commercial_address',True,text))
        result=replay(system.state.runtime,db,result['session_id'],'This is a shared office.',extraction('shared_office',True,'This is a shared office.'))
        assert result['decision']['status']=='not_suitable'
        assert db.execute('SELECT COUNT(*) FROM mail_jobs').fetchone()[0]==0
        assert db.execute('SELECT COUNT(*) FROM rental_application_cases').fetchone()[0]==0


@pytest.mark.parametrize('path',['/rental-contacts','/rental-work','/rental-lab','/rental-work/export'])
def test_new_pages_require_login(system,path):
    assert TestClient(system).get('/api/ui'+path).json()['redirect']=='/login'


def test_workbench_routes_and_lab_csrf(system):
    client=login(system)
    for path,page in [('/rental-contacts','rental_contacts'),('/rental-work','rental_work'),('/rental-lab','rental_lab')]:
        response=client.get('/api/ui'+path);assert response.status_code==200,response.text
        assert response.json()['page']==page
    assert client.post('/api/ui/rental-contacts/save',data={'email':'broker@example.com'}).status_code==400
    token=client.get('/api/ui/rental-contacts').json()['csrf_token']
    response=client.post('/api/ui/rental-contacts/save',data={'csrf_token':token,'email':'broker@example.com','timezone':'America/New_York'})
    assert response.status_code==200,response.text
    assert client.post('/api/ui/rental-lab',data={'content':'Hi'}).status_code==400
    response=client.post('/api/ui/rental-lab',data={'csrf_token':token,'content':'Hi','extraction':json.dumps({'intent':'business','updates':[],'questions':[]})})
    assert response.status_code==200,response.text
    assert response.json()['data']['result']['session_id']


def test_followup_worker_preserves_reply_body_and_records_delivery(system,monkeypatch):
    from email_system import worker
    runtime=system.state.runtime;runtime.config['MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS']=0
    runtime.config['RENTAL_FOLLOWUP_ENABLED']=True
    sent=Mock();monkeypatch.setattr(worker,'send_job',sent)
    monkeypatch.setattr(worker,'merge_work_clock',lambda *_:True)
    monkeypatch.setattr(worker,'opening_for_mail',Mock(side_effect=AssertionError('followup cannot become an opening')))
    with runtime.context():
        db=get_db();save_contact(db,'agent@example.com',timezone='America/New_York')
        after_sent(runtime,db,1,'thread-1','agent@example.com')
        item=db.execute("SELECT * FROM rental_tasks WHERE kind='no_reply'").fetchone()
        queue_task(runtime,db,item,datetime(2020,1,6,15,tzinfo=timezone.utc));db.commit()
    assert worker.process_one(runtime)
    sent.assert_called_once();mail=sent.call_args.args[1]
    assert 'following up on our office rental enquiry' in mail['body']
    with runtime.context():
        db=get_db()
        assert db.execute('SELECT status FROM rental_tasks WHERE id=?',(item['id'],)).fetchone()[0]=='sent'
        assert db.execute('SELECT status FROM mail_jobs').fetchone()[0]=='sent'


def test_multi_office_ready_does_not_pause_unfinished_other_office():
    first,raw=full_extraction();a='Suite A\n'+first
    raw['office_reference']={'reference':'Suite A','evidence':a}
    state,_,output=turn({},raw,a,'m1')
    b='Suite B is available.';raw_b=extraction('rental_available',True,b)
    raw_b['office_reference']={'reference':'Suite B','evidence':b}
    state,_,_=turn(state,raw_b,b,'m2')
    a='Suite A is still available.';raw_a=extraction('rental_available',True,a)
    raw_a['office_reference']={'reference':'Suite A','evidence':a}
    _,_,output=turn(state,raw_a,a,'m3')
    assert output['active_plan']['status']=='ready_for_application'
    assert not output['handoff_after_send']


def test_explicitly_scoped_paragraph_cannot_contain_another_offices_rent():
    text='Suite A is available. Suite B rent is USD 4000 per month.'
    raw=extraction('monthly_rent',{'amount':4000,'currency':'USD','period':'month'},'Suite B rent is USD 4000 per month.')
    raw['office_reference']={'reference':'Suite A','evidence':text}
    _,results,output=turn({},raw,text)
    assert output['scope_ambiguous'] and not results[0][2]['facts']


def test_smtp_uncertain_task_is_not_automatically_requeued(system):
    runtime=system.state.runtime;runtime.config['RENTAL_FOLLOWUP_ENABLED']=True
    with runtime.context():
        db=get_db();save_contact(db,'agent@example.com',timezone='America/New_York')
        after_sent(runtime,db,1,'thread-1','agent@example.com')
        item=db.execute('SELECT * FROM rental_tasks').fetchone();queue_task(runtime,db,item)
        db.execute("UPDATE mail_jobs SET status='failed',error_message='发送超时，投递结果待确认；请核对收件箱后决定是否重试'");db.commit()
    assert tick(runtime)==0
    assert tick(runtime)==0
    with runtime.context():
        assert get_db().execute('SELECT status FROM rental_tasks').fetchone()[0]=='uncertain'
        assert get_db().execute('SELECT COUNT(*) FROM mail_jobs').fetchone()[0]==1


def test_material_requires_received_bytes_and_can_share_video_across_two_requirements(system,monkeypatch):
    with system.state.runtime.context():
        db=get_db();case=ready_case(system,monkeypatch)
        inbound=db.execute("INSERT INTO external_inbound(account_id,thread_key,message_id,sender,subject,body) VALUES(1,'thread-1','attachment-mail','agent@example.com','Video','Attached') RETURNING id").fetchone()[0]
        attachment=db.execute("INSERT INTO external_attachments(inbound_id,filename,content_type,size_bytes,data,direction) VALUES(?,'outside.mp4','video/mp4',4,?,'received') RETURNING id",(inbound,b'test')).fetchone()[0]
        promised=db.execute("INSERT INTO rental_materials(case_id,material_type,status,evidence) VALUES(?,'water_bill','promised','I will send it tomorrow') RETURNING id",(case['id'],)).fetchone()[0];db.commit()
    client=login(system);token=client.get('/api/ui/rental-work').json()['csrf_token']
    result=client.post('/api/ui/rental-work/materials',data={'csrf_token':token,'id':promised,'material_type':'water_bill','status':'verified','owner':'Operator','note':'not actually received'})
    assert result.status_code==400 and '尚未收到' in result.json()['error']
    for kind in ['exterior_video','company_sign_outdoor']:
        result=client.post('/api/ui/rental-work/materials',data={'csrf_token':token,'case_id':case['id'],'attachment_id':attachment,'material_type':kind,'status':'received_unverified','owner':'Operator','note':'Same outside clip; verify each content separately'})
        assert result.status_code==200,result.text
    with system.state.runtime.context():
        rows=get_db().execute('SELECT * FROM rental_materials WHERE attachment_id=?',(attachment,)).fetchall()
        assert len(rows)==2 and all(row['status']=='received_unverified' for row in rows)
        material_id=rows[0]['id']
    result=client.get(f'/api/ui/rental-work/materials/{material_id}/download')
    assert result.status_code==200 and result.content==b'test'


def test_approved_referenced_participant_is_processed_in_original_thread(system,monkeypatch):
    from email.message import EmailMessage
    from email_system.rental_contacts import inspect_unknown,approve_candidate
    from email_system.rental_workflow import process_candidates
    from test_rental_operations import prepare_participants
    from email_system import auto_reply
    runtime=system.state.runtime;runtime.config.update(AUTO_REPLY_ENABLED=True,MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS=0)
    sent=Mock();monkeypatch.setattr(auto_reply,'send_job',sent)
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',Mock(return_value={'intent':'business','updates':[],'questions':[]}))
    with runtime.context():
        db=get_db();prepare_participants(db)
        mail=EmailMessage();mail['From']='helper@example.com';mail['To']='us@example.com';mail['Subject']='Re: Office'
        mail['In-Reply-To']='<opening@example.com>';mail['Message-ID']='<helper-reply@example.com>';mail.set_content('I handle the lease.')
        inspect_unknown(db,1,'helper@example.com',mail,mail.as_bytes(),str(mail['Message-ID']))
        db.execute('INSERT INTO auto_reply_dedup(account_id,message_id) VALUES(1,?)',(str(mail['Message-ID']),))
        candidate=db.execute('SELECT id FROM rental_contact_candidates').fetchone()[0]
        approve_candidate(db,candidate);db.commit()
    assert process_candidates(runtime)==1
    assert process_candidates(runtime)==0
    sent.assert_called_once()
    with runtime.context():
        row=get_db().execute('SELECT recipient,thread_key FROM rental_application_cases').fetchone()
        assert row['recipient']=='agent@example.com' and row['thread_key']=='<opening@example.com>'


def test_existing_case_migration_preserves_facts_and_backfills_root(system,monkeypatch):
    from email_system.db import init_db
    with system.state.runtime.context():
        db=get_db();row=ready_case(system,monkeypatch)
        db.execute("UPDATE rental_application_cases SET root_key=''");db.commit()
        before=json.loads(row['state_json'])['facts']
        init_db()
        migrated=db.execute('SELECT * FROM rental_application_cases').fetchone()
        assert migrated['root_key']==ROOT
        assert json.loads(migrated['state_json'])['facts']==before
        assert migrated['id']==row['id']


def test_operator_fee_negotiation_generates_only_a_revised_quote_request(system,monkeypatch):
    with system.state.runtime.context():
        db=get_db();case=ready_case(system,monkeypatch)
        fee=db.execute("SELECT * FROM rental_tasks WHERE case_id=? AND kind='fee_decision' LIMIT 1",(case['id'],)).fetchone();db.commit()
    client=login(system);token=client.get('/api/ui/rental-work').json()['csrf_token']
    response=client.post(f"/api/ui/rental-work/tasks/{fee['id']}",data={'csrf_token':token,'action':'negotiate','owner':'Operator','note':'Ask for a lower fee; do not promise any amount'})
    assert response.status_code==200,response.text
    with system.state.runtime.context():
        db=get_db();returned=db.execute("SELECT * FROM rental_tasks WHERE kind='return_question'").fetchone()
        queue_task(system.state.runtime,db,returned)
        body=db.execute('SELECT body FROM mail_jobs').fetchone()[0]
        assert 'Could you offer a lower fee' in body and 'We have not accepted additional charges' in body
        assert db.execute('SELECT status FROM rental_application_cases').fetchone()[0]=='collecting'
        assert db.execute('SELECT COUNT(*) FROM rentflow_finance_outbox').fetchone()[0]==0


def test_wait_without_time_blocks_silence_reminders(system,monkeypatch):
    with system.state.runtime.context():
        db=get_db();save_contact(db,'agent@example.com',timezone='America/New_York')
        raw={'intent':'wait','updates':[],'questions':[]}
        monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',Mock(return_value=raw))
        run_turn(system.state.runtime,db,ROOT,'m1','A','Please wait for our update.',[])
        after_sent(system.state.runtime,db,1,'thread-1','agent@example.com')
        assert not db.execute("SELECT 1 FROM rental_tasks WHERE kind='no_reply'").fetchone()
        assert db.execute("SELECT status FROM rental_tasks WHERE kind='promise'").fetchone()[0]=='blocked'


def test_new_conditional_limitation_withholds_an_old_confirmed_bill():
    previous=complete_state();text='Water bills are available only after application approval.'
    raw=extraction('independent_water_bill',True,text)
    raw['conditions']=[{'field':'independent_water_bill','evidence':text,'condition':'after application approval'}]
    _,results,output=turn(previous,raw,text)
    assert 'independent_water_bill' not in results[0][2]['facts']
    assert results[0][2]['conditional_previous']['independent_water_bill']['value'] is True
    assert output['active_plan']['status']=='review_required'


def test_isolated_demo_exposes_new_pages_and_two_separate_offices():
    from tools.run_separated_demo import create_demo
    app=create_demo();client=TestClient(app)
    token=client.get('/api/ui/login').json()['csrf_token']
    client.post('/api/ui/login',data={'csrf_token':token,'password':'demo-test-password'})
    work=client.get('/api/ui/rental-work').json()['data']
    assert work['counts']['offices']==6 and work['counts']['leased']==0
    assert work['tasks']
    assert any(c['office_reference']=='Suite B' and c['status']=='collecting' for c in work['cases'])
    contacts=client.get('/api/ui/rental-contacts').json()['data']['contacts']
    assert any(c['email']=='broker-only@example.com' for c in contacts)
