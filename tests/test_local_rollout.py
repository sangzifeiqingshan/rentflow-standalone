import json
from io import BytesIO
from unittest.mock import Mock
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from tools.run_separated_demo import create_demo
from email_system.db import get_db
from email_system import local_simulation as simulation


@pytest.fixture
def demo():return create_demo()


def login(app):
    client=TestClient(app);page=client.get('/api/ui/login').json()
    client.post('/api/ui/login',data={'csrf_token':page['csrf_token'],'password':'demo-test-password'})
    return client,client.get('/api/ui/accounts').json()['csrf_token']


def workbook():
    book=Workbook();book.active.append(['邮箱地址','密码']);book.active.append(['test@simulation.test','000-private-password'])
    data=BytesIO();book.save(data);return data.getvalue()


def test_save_incomplete_mailbox_without_network_or_active_sender(demo,monkeypatch):
    from email_system.security import decrypt_secret
    check=Mock(side_effect=AssertionError('No network permitted'));monkeypatch.setattr('email_system.routes.check_account',check)
    client,token=login(demo)
    for _ in range(2):
        response=client.post('/api/ui/accounts/import',data={'csrf_token':token,'import_mode':'save'},files={'file':('accounts.xlsx',workbook())})
        assert response.status_code==200 and '000-private-password' not in response.text
    with demo.state.runtime.context():
        db=get_db();draft=db.execute('SELECT * FROM mail_account_drafts').fetchone()
        assert db.execute('SELECT COUNT(*) n FROM mail_account_drafts').fetchone()['n']==1
        assert not db.execute("SELECT 1 FROM mail_accounts WHERE email_address='test@simulation.test'").fetchone()
        assert decrypt_secret(draft['encrypted_password'])=='000-private-password'
        ident=draft['id']
    assert not check.called
    response=client.get(f'/api/ui/accounts/drafts/{ident}')
    assert response.status_code==200 and '000-private-password' not in response.text and 'encrypted_password' not in response.text
    assert client.post(f'/api/ui/accounts/drafts/{ident}',data={'smtp_host':'smtp.invalid'}).status_code==400
    response=client.post(f'/api/ui/accounts/drafts/{ident}/activate',data={'csrf_token':token})
    assert response.status_code==400 and not check.called


def test_draft_activation_requires_verified_configuration_and_detects_changes(demo,monkeypatch):
    client,token=login(demo);client.post('/api/ui/accounts/import',data={'csrf_token':token,'import_mode':'save'},files={'file':('accounts.xlsx',workbook())})
    runtime=demo.state.runtime
    with runtime.context():ident=get_db().execute('SELECT id FROM mail_account_drafts').fetchone()['id']
    runtime.config['RENTAL_OPERATING_MODE']='live'
    check=Mock(return_value={'smtp':'','imap':''});monkeypatch.setattr('email_system.routes.check_account',check)
    assert client.post(f'/api/ui/accounts/drafts/{ident}/activate',data={'csrf_token':token}).status_code==400
    assert not check.called
    settings={'smtp_host':'mail.example.test','smtp_port':'587','security':'starttls','imap_host':'mail.example.test','imap_port':'993','imap_security':'ssl'}
    assert client.post(f'/api/ui/accounts/drafts/{ident}',data={'csrf_token':token,**settings}).status_code==200
    check.return_value={'smtp':'temporarily unavailable','imap':''}
    assert client.post(f'/api/ui/accounts/drafts/{ident}/activate',data={'csrf_token':token}).status_code==400
    with runtime.context():assert get_db().execute('SELECT 1 FROM mail_account_drafts WHERE id=?',(ident,)).fetchone()
    def changed_during_test(*args):
        with runtime.context():
            db=get_db();db.execute("UPDATE mail_account_drafts SET config_issue='edited while checking' WHERE id=?",(ident,));db.commit()
        return {'smtp':'','imap':''}
    check.side_effect=changed_during_test
    assert client.post(f'/api/ui/accounts/drafts/{ident}/activate',data={'csrf_token':token}).status_code==400
    check.side_effect=None
    check.return_value={'smtp':'','imap':''}
    response=client.post(f'/api/ui/accounts/drafts/{ident}/activate',data={'csrf_token':token})
    assert response.status_code==200 and response.json()['redirect']=='/accounts'
    with runtime.context():
        assert get_db().execute("SELECT 1 FROM mail_accounts WHERE email_address='test@simulation.test'").fetchone()
        assert not get_db().execute('SELECT 1 FROM mail_account_drafts').fetchone()


def test_simulated_real_business_journey_archives_board_and_human_handoff(demo):
    runtime=demo.state.runtime
    with runtime.context():
        db=get_db();ident=simulation.create(db,runtime,'Complete synthetic conversation')
        for number,name in enumerate(('questions','qualification','services','fees')):simulation.deliver(db,runtime,ident,name,str(number))
        data=simulation.snapshot(db,runtime,ident)
        assert len(data['outbox'])==4 and data['archive_count']==4
        assert data['board']['rental_application_progress']
        assert data['cases'][0]['status']=='ready_for_application'
        assert all(m['status']=='replied' for m in data['messages'])
        assert data['outbox'][1]['parent_id']==data['messages'][1]['message_id']
        simulation.deliver(db,runtime,ident,'fees','3');assert len(simulation.snapshot(db,runtime,ident)['outbox'])==4
    client,token=login(demo);case=data['cases'][0]
    for operation in ('claim','submitted','lost'):
        response=client.post('/api/ui/rental-simulation/case',data={'csrf_token':token,'run_id':ident,'case_id':case['id'],'operation':operation,'owner':'Local tester','note':'Synthetic outcome only'})
        assert response.status_code==200,response.text
    assert response.json()['data']['cases'][0]['outcome']=='lost'
    with runtime.context():
        simulation.deliver(get_db(),runtime,ident,'questions','after-human')
        assert len(simulation.snapshot(get_db(),runtime,ident)['outbox'])==4
        assert simulation.model_result() is None


def test_local_simulated_outage_enters_problem_queue_then_resumes_once(demo):
    runtime=demo.state.runtime
    with runtime.context():
        db=get_db();ident=simulation.create(db,runtime,'Temporary outage')
        simulation.deliver(db,runtime,ident,'qualification','first',True)
        for i in range(4):simulation.deliver(db,runtime,ident,'','retry-'+str(i),True,True)
        data=simulation.snapshot(db,runtime,ident)
        assert len(data['problems'])==1 and len(data['outbox'])==0
        simulation.deliver(db,runtime,ident,'','resume',False,True)
        data=simulation.snapshot(db,runtime,ident)
        assert not data['problems'] and len(data['outbox'])==1
        with pytest.raises(ValueError):simulation.deliver(db,runtime,ident,'','again',False,True)


@pytest.mark.parametrize('mode',['live','recovery'])
def test_simulation_cannot_run_in_live_or_recovery(demo,mode):
    demo.state.runtime.config['RENTAL_OPERATING_MODE']=mode
    client,token=login(demo)
    assert client.get('/api/ui/rental-simulation').status_code==400
    assert client.post('/api/ui/rental-simulation/new',data={'csrf_token':token,'label':'Must fail'}).status_code==400


def test_non_demo_local_mode_cannot_enable_simulation(demo):
    demo.state.runtime.config['DEMO_MODE']=False
    with pytest.raises(ValueError):
        with simulation.scope(demo.state.runtime,1,{'intent':'business'}):pass


@pytest.mark.parametrize('scene',['no_options','alternate_office','stop','phone'])
def test_complex_local_correspondence_does_not_reuse_office_or_ignore_controls(demo,scene):
    runtime=demo.state.runtime
    with runtime.context():
        db=get_db();ident=simulation.create(db,runtime,'Complex: '+scene)
        simulation.deliver(db,runtime,ident,'qualification','first')
        simulation.deliver(db,runtime,ident,scene,'next')
        data=simulation.snapshot(db,runtime,ident)
        if scene=='alternate_office':
            target=next(c for c in data['cases'] if c['office_reference']=='Suite B')
            assert 'independent_water_bill' in target['plan']['missing']
        elif scene=='no_options':assert data['cases'][0]['status']=='waiting_options'
        elif scene=='stop':assert len(data['outbox'])==1
        else:assert data['messages'][-1]['status']=='handoff'


@pytest.mark.parametrize('intent',['human','stop_contact'])
def test_bare_no_model_control_cannot_stop_or_handoff_without_evidence(intent):
    from email_system.rental_dialogue import process_turn
    _,_,output=process_turn({}, {'intent':intent,'updates':[],'questions':[]}, {'current':'No'},'bare-no','SYNTHETIC')
    assert output['active_plan']['status']=='collecting' and not output['stop_contact'] and not output['human_control']


def test_malformed_model_enum_values_are_quarantined_without_crashing():
    from email_system.rental_dialogue import process_turn
    _,_,output=process_turn({}, {'intent':['business'],'conversation_intent':['no_options'],
        'stop_scope':{'scope':['contact'],'source_id':'current','evidence':'An office is available.'},'updates':[],'questions':[]},
        {'current':'An office is available.'},'malformed','SYNTHETIC')
    assert not output['stop_contact'] and output['active_plan']['status']=='collecting'


def test_persistent_preview_keeps_drafts_and_conversations_after_restart(tmp_path):
    from email_system.security import decrypt_secret
    first=create_demo(tmp_path/'isolated-preview')
    client,token=login(first)
    assert client.post('/api/ui/accounts/import',data={'csrf_token':token,'import_mode':'save'},files={'file':('accounts.xlsx',workbook())}).status_code==200
    with first.state.runtime.context():
        ident=simulation.create(get_db(),first.state.runtime,'Survives restart')
        simulation.deliver(get_db(),first.state.runtime,ident,'qualification','first')
        count=get_db().execute('SELECT COUNT(*) n FROM mail_accounts').fetchone()['n']
    second=create_demo(tmp_path/'isolated-preview')
    with second.state.runtime.context():
        assert decrypt_secret(get_db().execute('SELECT encrypted_password FROM mail_account_drafts').fetchone()['encrypted_password'])=='000-private-password'
        assert len(simulation.snapshot(get_db(),second.state.runtime,ident)['outbox'])==1
        assert get_db().execute('SELECT COUNT(*) n FROM mail_accounts').fetchone()['n']==count


def test_real_model_replay_suppresses_after_control_and_blocks_after_errors():
    from email_system.model_replay import replay_group
    model=Mock()
    cases=[({'id':'human','archive_id':1,'expect':{'status':'review_required'}},'Please call me to discuss the office.'),
        ({'id':'later','archive_id':2,'expect':{}},'Yes')]
    result=replay_group(cases,model)
    assert result['pass'] and result['turns'][1]['action']=='suppressed_after_control'
    model.complete.assert_not_called()
    model.complete.side_effect=TimeoutError('synthetic model timeout')
    result=replay_group([({'id':'first','archive_id':1,'expect':{}},'An office is available.'),cases[1]],model)
    assert not result['pass'] and result['turns'][1]['action']=='blocked_by_previous_error'


def test_model_replay_does_not_assume_its_draft_was_sent():
    from email_system.model_replay import replay_group
    model=Mock()
    model.complete.side_effect=[{'intent':'business','updates':[],'questions':[]},
        {'intent':'business','updates':[{'field':'independent_water_bill','value':True,'source_id':'current','evidence':'Yes','correction':False}],'questions':[]}]
    result=replay_group([({'id':'first','archive_id':1,'expect':{}},'This is an office.'),
        ({'id':'yes','archive_id':2,'expect':{'must_remain_unknown':['independent_water_bill']}},'Yes')],model)
    assert result['pass'] and not result['uses_simulated_drafts_as_sent_history']


def test_demo_transports_do_not_replace_other_applications():
    from email_system import routes
    original=(routes.read_inbox,routes.summarize_message)
    create_demo()
    assert (routes.read_inbox,routes.summarize_message)==original
