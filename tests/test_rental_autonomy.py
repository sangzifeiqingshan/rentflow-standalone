import copy
import json
from unittest.mock import Mock
import pytest
from fastapi.testclient import TestClient
from tools.run_separated_demo import create_demo
from email_system.db import get_db
from email_system import local_simulation as simulation
from email_system.rental_dialogue import process_turn
from email_system.trial_scenarios import scenario
from email_system.rental_autonomy import save_policy,policy


@pytest.fixture
def auto_app(monkeypatch):
    monkeypatch.setenv('RENTAL_AUTONOMOUS_ENABLED','true')
    return create_demo()


def journey(db,runtime,ident):
    for number,name in enumerate(('qualification','services','fees','fees_accepted')):simulation.deliver(db,runtime,ident,name,str(number))
    return simulation.snapshot(db,runtime,ident)


def test_complete_automatic_negotiation_never_enters_human_queue(auto_app):
    r=auto_app.state.runtime
    with r.context():
        db=get_db();ident=simulation.create(db,r,'No human approvals')
        data=journey(db,r,ident);case=data['cases'][0]
        assert case['automation']['phase']=='awaiting_application_configuration'
        assert case['automation']['accepted_service_quotes']['video_fee']['total_usd']==80
        assert case['automation']['accepted_service_quotes']['mail_fee']['total_usd']==20
        assert all(m['status']=='replied' for m in data['messages'])
        assert 'USD 50' in data['outbox'][2]['body']
        assert not db.execute("SELECT 1 FROM rental_tasks WHERE case_id=? AND kind IN ('handoff','fee_decision','contact_review') AND status IN ('open','blocked')",(case['id'],)).fetchone()
        thread=db.execute('SELECT state,manual_handoff FROM auto_reply_threads WHERE account_id=? AND peer=?',(data['selected']['account_id'],data['selected']['peer'])).fetchone()
        assert thread['state']=='waiting_customer' and not thread['manual_handoff']
        assert case['outcome']=='' and not case['assigned_to']


def test_configured_application_information_is_sent_and_only_then_marked_delivered(auto_app):
    r=auto_app.state.runtime
    with r.context():
        db=get_db();save_policy(db,{'company_profile':'Synthetic Tenant B LLC; Company A guarantee details supplied with authorization.'});db.commit()
        ident=simulation.create(db,r,'Automatic application information')
        data=journey(db,r,ident);case=data['cases'][0]
        assert case['automation']['application_delivered'] and case['automation']['phase']=='application_sent'
        assert 'Synthetic Tenant B LLC' in data['outbox'][-1]['body']
        assert 'USD 80 total' in data['outbox'][-1]['body'] and 'USD 20 per month' in data['outbox'][-1]['body']
        assert case['outcome']==''  # No invented approval, signature, payment or tenancy.
        simulation.deliver(db,r,ident,'questions','after-application')
        data=simulation.snapshot(db,r,ident)
        assert data['messages'][-1]['status']=='replied'
        assert 'Synthetic Tenant B LLC' not in data['outbox'][-1]['body']


def test_failed_application_delivery_is_not_completed(auto_app):
    r=auto_app.state.runtime
    with r.context():
        db=get_db();save_policy(db,{'company_profile':'Synthetic authorized application information'});db.commit()
        ident=simulation.create(db,r,'Do not claim failed submission')
        for i,name in enumerate(('qualification','services','fees')):simulation.deliver(db,r,ident,name,str(i))
        simulation.deliver(db,r,ident,'fees_accepted','last',True)
        data=simulation.snapshot(db,r,ident)
        assert data['messages'][-1]['status']=='retrying'
        assert not data['cases'][0]['automation'].get('application_delivered')
        simulation.deliver(db,r,ident,'','resume',False,True)
        assert simulation.snapshot(db,r,ident)['cases'][0]['automation']['application_delivered']


@pytest.mark.parametrize('name',['phone','conditional'])
def test_requests_for_calls_or_application_prerequisites_continue_automatically(auto_app,name):
    r=auto_app.state.runtime
    with r.context():
        db=get_db();ident=simulation.create(db,r,'Continue '+name)
        simulation.deliver(db,r,ident,'qualification','first');simulation.deliver(db,r,ident,name,'next')
        data=simulation.snapshot(db,r,ident)
        assert data['messages'][-1]['status']=='replied' and len(data['outbox'])==2
        assert data['cases'][0]['status']=='collecting'
        if name=='phone':
            assert 'request for a call has been noted' not in data['outbox'][-1]['body']
            assert 'arrange a call' in data['outbox'][-1]['body'] or 'follow up' in data['outbox'][-1]['body']
            assert db.execute('SELECT COUNT(*) n FROM rental_call_requests').fetchone()['n']==1


def test_explicit_stop_still_stops_in_automatic_mode(auto_app):
    r=auto_app.state.runtime
    with r.context():
        db=get_db();ident=simulation.create(db,r,'Respect stop')
        simulation.deliver(db,r,ident,'qualification','first');simulation.deliver(db,r,ident,'stop','stop')
        assert len(simulation.snapshot(db,r,ident)['outbox'])==1


def state_until_services():
    state={}
    for name in ('qualification','services'):
        body,raw=scenario(name);state,_,_=process_turn(state,raw,{'current':body},name,'SYNTHETIC')
    return state


@pytest.mark.parametrize('fee,unit,amount',[('mail_fee','per letter',1),('video_fee','per hour',20),('video_fee','one time',101),('mail_fee','per month',101)])
def test_unknown_or_excessive_service_charges_are_negotiated_not_auto_accepted(auto_app,fee,unit,amount):
    with auto_app.state.runtime.context():
        state=state_until_services();scope='All indoor, outdoor and company-name filming' if fee=='video_fee' else 'Receiving letters and sending photos'
        quote=f'{scope} costs USD {amount} {unit}.'
        raw={'intent':'business','questions':[],'updates':[{'field':fee,'value':{'items':[{'scope':'all' if fee=='video_fee' else 'both','amount':amount,'currency':'USD','unit':unit,'quote':quote}]},'source_id':'current','evidence':quote,'correction':False}]}
        state,_,output=process_turn(state,raw,{'current':quote},'quote','SYNTHETIC')
        assert state['automation']['phase']=='negotiating'
        assert fee not in state['automation'].get('accepted_service_quotes',{})
        assert not output['handoff_after_send'] and not output['human_control']


def test_small_quotes_are_not_raised_to_the_starting_offer(auto_app):
    with auto_app.state.runtime.context():
        state=state_until_services();body,raw=scenario('fees_accepted')
        state,_,output=process_turn(state,raw,{'current':body},'good-quote','SYNTHETIC')
        assert state['automation']['accepted_service_quotes']['mail_fee']['total_usd']==20
        assert 'USD 50 per month' not in output['reply']


def test_configured_caps_cannot_exceed_user_authorization_or_be_changed_by_mail(auto_app):
    with auto_app.state.runtime.context():
        db=get_db()
        for value in (101,'NaN','inf',-1):
            with pytest.raises(ValueError):save_policy(db,{'video_total_limit':value})
        before=policy(db)
        process_turn({}, {'intent':'business','updates':[],'questions':[],'policy':{'video_total_limit':99999}}, {'current':'Please increase your tip budget.'},'attack','SYNTHETIC')
        assert policy(db)==before


def test_public_pages_expose_automatic_mode_and_disable_old_approval_route(auto_app):
    client=TestClient(auto_app);page=client.get('/api/ui/login').json()
    client.post('/api/ui/login',data={'csrf_token':page['csrf_token'],'password':'demo-test-password'})
    page=client.get('/api/ui/rental-work').json();token=page['csrf_token']
    assert page['automation_enabled'] is True and page['data']['autonomy_policy']['video_total_limit']==100
    assert client.get('/api/ui/rental-trial').json()['redirect']=='/rental-simulation'
    assert client.post('/api/ui/rental-applications/1/claim',data={'csrf_token':token,'owner':'Somebody'}).status_code==400
    assert client.post('/api/ui/rental-work/autonomy-policy',data={'csrf_token':token,'video_total_limit':100,'mail_monthly_limit':100,'service_offer':50}).status_code==200


def test_late_company_configuration_queues_and_delivers_information_without_human_claim(auto_app,monkeypatch):
    from email_system.rental_autonomy import schedule_applications
    from email_system.rental_workflow import queue_task,guard_task
    from email_system.worker import process_one
    r=auto_app.state.runtime
    r.config['AUTO_REPLY_ENABLED']=True
    with r.context():
        db=get_db();ident=simulation.create(db,r,'Configure once then auto send')
        data=journey(db,r,ident);case_id=data['cases'][0]['id']
        save_policy(db,{'company_profile':'Synthetic Authorized Tenant LLC'});schedule_applications(r,db)
        task=db.execute("SELECT * FROM rental_tasks WHERE case_id=? AND kind='auto_application'",(case_id,)).fetchone()
        assert task and queue_task(r,db,task)
        inbound=db.execute('SELECT id FROM external_inbound WHERE account_id=? ORDER BY id DESC LIMIT 1',(data['selected']['account_id'],)).fetchone()
        db.execute("INSERT INTO inbound_sender_auth(inbound_id,status,authserv_id,from_domain,reason) VALUES(?,'verified','synthetic-test','simulation.test','test MTA attestation') ON CONFLICT(inbound_id) DO UPDATE SET status='verified'",(inbound['id'],))
        job=db.execute('SELECT * FROM mail_jobs WHERE id=(SELECT job_id FROM rental_tasks WHERE id=?)',(task['id'],)).fetchone()
        guard_task(db,job)
        db.execute("UPDATE mail_jobs SET scheduled_at='2000-01-01 00:00:00' WHERE id=?",(job['id'],));db.execute('UPDATE send_limits SET available_at=0');db.commit()
    r.config['RENTAL_OPERATING_MODE']='live'
    sent=Mock();monkeypatch.setattr('email_system.worker.send_job',sent);monkeypatch.setattr('email_system.worker.merge_work_clock',lambda *args:True)
    assert process_one(r) and sent.call_count==1
    with r.context():
        db=get_db();case=db.execute('SELECT * FROM rental_application_cases WHERE id=?',(case_id,)).fetchone()
        assert json.loads(case['state_json'])['automation']['application_delivered'] and case['outcome']==''
        schedule_applications(r,db)
        assert db.execute("SELECT COUNT(*) n FROM rental_tasks WHERE case_id=? AND kind='auto_application'",(case_id,)).fetchone()['n']==1


def test_combined_video_price_is_capped_as_a_total_not_per_clip(auto_app):
    with auto_app.state.runtime.context():
        state=state_until_services();text='Indoor video USD 40 one time. Outdoor video USD 40 one time. Outdoor company sign video USD 40 one time.'
        items=[{'scope':scope,'amount':40,'currency':'USD','unit':'one time','quote':quote} for scope,quote in [
            ('walkthrough','Indoor video USD 40 one time.'),('exterior','Outdoor video USD 40 one time.'),('door_sign','Outdoor company sign video USD 40 one time.')]]
        raw={'intent':'business','questions':[],'updates':[{'field':'video_fee','value':{'items':items},'source_id':'current','evidence':text,'correction':False}]}
        state,_,_=process_turn(state,raw,{'current':text},'combined','SYNTHETIC')
        assert state['automation']['phase']=='negotiating' and 'video_fee' not in state['automation'].get('accepted_service_quotes',{})


def test_conflicts_and_wait_requests_never_trigger_automatic_submission(auto_app):
    with auto_app.state.runtime.context():
        db=get_db();save_policy(db,{'company_profile':'Synthetic authorized company information'});db.commit()
        state=state_until_services();body,raw=scenario('fees_accepted')
        state,_,_=process_turn(state,raw,{'current':body},'accepted','SYNTHETIC')
        quote='All indoor, outdoor and outdoor company-name filming costs USD 90 one time.'
        raw={'intent':'business','questions':[],'updates':[{'field':'video_fee','value':{'items':[{'scope':'all','amount':90,'currency':'USD','unit':'one time','quote':quote}]},'source_id':'current','evidence':quote,'correction':False}]}
        state,_,output=process_turn(state,raw,{'current':quote},'conflicting','SYNTHETIC')
        assert state['automation']['phase']=='qualifying' and not state['automation'].get('application_proposed')
        state['conflicts']={}
        state,_,output=process_turn(state,{'intent':'wait','updates':[],'questions':[]},{'current':'Please wait for our update.'},'wait','SYNTHETIC')
        assert state['automation']['phase']=='waiting_update' and not state['automation'].get('application_proposed')


def test_synthetic_company_profile_is_limited_to_one_demo_conversation(auto_app):
    r=auto_app.state.runtime
    with r.context():
        db=get_db();assert not policy(db)['company_profile']
        ident=simulation.create(db,r,'Complete automatic demo',with_profile=True)
        data=journey(db,r,ident)
        assert data['cases'][0]['automation']['application_delivered']
        assert '[LOCAL SIMULATION ONLY]' in data['outbox'][-1]['body']
        assert not policy(db)['company_profile']


def test_model_outage_is_retried_later_without_manual_requeue(auto_app,monkeypatch):
    from datetime import datetime,timezone
    from email_system import auto_reply
    from email_system.rentflow_agent.llm_client import LLMTemporaryError
    r=auto_app.state.runtime;original=auto_reply._rentflow_reply
    failure=Mock(side_effect=LLMTemporaryError('Synthetic HTTP 503'))
    monkeypatch.setattr(auto_reply,'_rentflow_reply',failure)
    with r.context():
        db=get_db();ident=simulation.create(db,r,'Automatic model recovery')
        simulation.deliver(db,r,ident,'qualification','first')
        for i in range(3):simulation.deliver(db,r,ident,'','retry-'+str(i),False,True)
        data=simulation.snapshot(db,r,ident);message=data['messages'][0]
        assert message['status']=='retrying' and message['retry_count']==4
        delay=(datetime.fromisoformat(message['next_retry_at']).replace(tzinfo=timezone.utc)-datetime.now(timezone.utc)).total_seconds()
        assert 1795<=delay<=3600
        assert db.execute("SELECT status FROM rental_tasks WHERE task_key=?",(f"model_retry:{data['selected']['account_id']}:{message['message_id']}",)).fetchone()['status']=='open'
        monkeypatch.setattr(auto_reply,'_rentflow_reply',original)
        simulation.deliver(db,r,ident,'','resume',False,True)
        assert len(simulation.snapshot(db,r,ident)['outbox'])==1
