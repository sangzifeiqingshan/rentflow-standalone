"""P1 business acceptance, with synthetic correspondents and no real mail/model calls."""
import json
from datetime import datetime,timezone
from email.message import EmailMessage
from unittest.mock import Mock

import pytest

from email_system.db import get_db
from email_system.rental_dialogue import process_turn
from email_system.rental_preferences import load_preferences,save_preferences
from email_system.rental_workflow import parse_due,after_sent,queue_task,update_case
from email_system.rental_application import run_turn,claim
from test_rental_application import system,extraction
from test_rental_deal_flow import login,ready_case,ROOT


@pytest.mark.parametrize('question,expected',[
    ('What city or neighborhood are you looking in?','not confirmed a preferred city'),
    ('Which area do you prefer?','not confirmed a preferred city'),
    ('How many square feet do you need?','not confirmed a precise size'),
    ('Can you visit tomorrow at 10?','not confirmed its availability'),
    ('What is the proposed use?','exact business activity'),
])
def test_direct_unknowns_are_answered_before_qualification(question,expected):
    _,_,result=process_turn({}, {'intent':'business','updates':[],'questions':[question]},{'current':question},'m1','P')
    assert expected in result['reply']
    assert result['reply'].index(expected)<result['reply'].index('Thanks for the details.')
    assert 'appointment has been confirmed' in result['reply'] if 'visit' in question else True
    assert 'International Trade LLC' not in result['reply']


def test_preferences_are_operator_confirmed_and_refresh_in_live_and_lab_paths(system,monkeypatch):
    question='Which city and what size? Can you visit tomorrow?'
    raw={'intent':'business','updates':[],'questions':[question]}
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',Mock(return_value=raw))
    with system.state.runtime.context():
        db=get_db();save_preferences(db,{'search_area':'Example City','office_size':'800 sq ft','viewing_availability':'Fridays 10:00 America/New_York'})
        result=run_turn(system.state.runtime,db,ROOT,'m1','P',question,[])
        assert all(s in result['reply'] for s in ['Example City','800 sq ft','Fridays 10:00','no appointment'])
        from email_system.rental_lab import replay
        output=replay(system.state.runtime,db,'',question,raw)
        assert 'Example City' in output['reply']
        save_preferences(db,{})
        output=replay(system.state.runtime,db,output['session_id'],question,raw)
        assert 'Example City' not in output['reply'] and 'not confirmed a preferred city' in output['reply']
        assert not db.execute('SELECT 1 FROM mail_jobs').fetchone()


def test_preference_edit_requires_login_csrf_and_single_line_values(system):
    from fastapi.testclient import TestClient
    client=TestClient(system)
    assert client.get('/api/ui/rental-work').json()['redirect']=='/login'
    client=login(system);token=client.get('/api/ui/rental-work').json()['csrf_token']
    assert client.post('/api/ui/rental-work/preferences',data={'search_area':'Example City'}).status_code==400
    assert client.post('/api/ui/rental-work/preferences',data={'csrf_token':token,'search_area':'A\nB'}).status_code==400
    response=client.post('/api/ui/rental-work/preferences',data={'csrf_token':token,'search_area':'Example City','office_size':'800 sq ft'})
    assert response.status_code==200,response.text
    assert client.get('/api/ui/rental-work').json()['data']['preferences']['search_area']=='Example City'


def test_office_scope_clarification_still_answers_confirmed_search_preferences():
    from test_rental_application import complete_state
    question='Which city are you looking in?'
    body='Another office is available. '+question
    _,_,result=process_turn(complete_state(),{'intent':'business','updates':[],'questions':[question]},
                            {'current':body},'m2','Suite A',preferences={'search_area':'Example City'})
    assert result['scope_ambiguous']
    assert 'Example City' in result['reply'] and 'Which specific office' in result['reply']


@pytest.mark.parametrize('text,zone,expected',[
    ('Tomorrow at 10:30 AM','America/New_York','2026-12-29T15:30:00+00:00'),
    ('Friday at 3 PM','America/New_York','2027-01-01T20:00:00+00:00'),
    ('2026-12-29 00:00','America/New_York','2026-12-29T05:00:00+00:00'),
    ('2026-12-29T10:00Z','','2026-12-29T10:00:00+00:00'),
    ('2026-12-29T10:00+02:00','America/New_York','2026-12-29T08:00:00+00:00'),
    ('Tomorrow at 10:30 AM ET','America/Los_Angeles','2026-12-29T15:30:00+00:00'),
    ('2026-11-01 01:30','America/New_York',None),
    ('2026-03-08 02:30','America/New_York',None),
    ('Tomorrow morning','America/New_York',None),
    ('Tomorrow at 10 CST','America/New_York',None),
    ('Tomorrow at 10:00','',None),
    ('2026-02-31','America/New_York',None),
])
def test_promise_times_respect_explicit_clock_timezone_and_dst(text,zone,expected):
    result=parse_due(text,zone,datetime(2026,12,28,12,tzinfo=timezone.utc))
    assert (result.isoformat() if result else None)==expected


@pytest.mark.parametrize('phone_request', ['Please call me at +1 202-555-0100.','Could you give us a call?','请给我打电话沟通。'])
def test_phone_request_hands_over_without_model_or_send(system,monkeypatch,phone_request):
    model=Mock(side_effect=AssertionError('No model required for explicit telephone request'))
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',model)
    with system.state.runtime.context():
        db=get_db();system.state.runtime.config['LLM_API_KEY']=''
        result=run_turn(system.state.runtime,db,ROOT,'m1','P',phone_request,[])
        assert result['action']=='handoff' and result['reply']==''
        task=db.execute("SELECT * FROM rental_tasks WHERE kind='contact_review'").fetchone()
        assert '电话' in task['note']
        assert not db.execute('SELECT 1 FROM mail_jobs').fetchone()
    model.assert_not_called()


def test_paused_human_conversation_keeps_later_original_and_owner_reminder(system,monkeypatch):
    from email_system import auto_reply
    from email_system.knowledge import replace_knowledge
    runtime=system.state.runtime;runtime.config.update(AUTO_REPLY_ENABLED=True,LLM_API_KEY='',MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS=0)
    model=Mock(side_effect=AssertionError('Paused human conversation'));send=Mock()
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',model)
    monkeypatch.setattr(auto_reply,'send_job',send)
    with runtime.context():
        db=get_db();replace_knowledge(db,[{'address':'Example office','emails':['agent@example.com']}])
        account=dict(db.execute('SELECT * FROM mail_accounts WHERE id=1').fetchone())
        for n,text in [(1,'Please have a human contact me.'),(2,'Here is the requested document.')]:
            mail=EmailMessage();mail['From']='agent@example.com';mail['To']='us@example.com';mail['Subject']='Re: Example office'
            mail['Message-ID']=f'<human-{n}@example.com>'
            if n==2:mail['References']='<human-1@example.com>';mail['In-Reply-To']='<human-1@example.com>'
            mail.set_content(text)
            auto_reply._handle_message(runtime,account,mail.as_bytes(),str(mail['Message-ID']))
            if n==1:
                case=db.execute('SELECT id FROM rental_application_cases').fetchone();claim(db,case['id'],'Operator');db.commit()
        case=db.execute('SELECT * FROM rental_application_cases').fetchone()
        assert case['needs_attention']=='new_mail'
        reminder=db.execute("SELECT * FROM rental_tasks WHERE kind='human_reply'").fetchone()
        assert reminder['owner']=='Operator' and reminder['status']=='open'
        assert db.execute("SELECT COUNT(*) FROM external_inbound WHERE thread_key='<human-1@example.com>'").fetchone()[0]==2
        assert not db.execute('SELECT 1 FROM mail_jobs').fetchone()
    send.assert_not_called();model.assert_not_called()


def test_followup_has_actual_wire_thread_headers_and_stable_sender(system):
    from email_system.rental_contacts import save_contact
    from email_system.mailer import build_message
    with system.state.runtime.context():
        db=get_db();root='<opening@example.com>'
        db.execute("UPDATE auto_reply_threads SET thread_key=?,peer='agent@example.com' WHERE thread_key='thread-1'",(root,))
        db.execute("INSERT INTO external_inbound(account_id,thread_key,message_id,sender,subject,body,references_header) VALUES(1,?,'<incoming@example.com>','agent@example.com','Re: Suite Z inquiry','Details',?)",(root,root))
        save_contact(db,'agent@example.com',timezone='America/New_York')
        after_sent(system.state.runtime,db,1,root,'agent@example.com')
        item=db.execute("SELECT * FROM rental_tasks WHERE kind='no_reply'").fetchone();queue_task(system.state.runtime,db,item)
        job=db.execute('SELECT * FROM mail_jobs').fetchone();account=db.execute('SELECT * FROM mail_accounts WHERE id=1').fetchone()
        message,targets=build_message(account,job)
        assert message['In-Reply-To']=='<incoming@example.com>'
        assert root in message['References'] and '<incoming@example.com>' in message['References']
        assert message['Subject']=='Re: Suite Z inquiry' and message['Auto-Submitted']=='auto-replied'
        assert str(message['Message-ID']).endswith('@example.com>')
        assert job['account_id']==1 and not job['account_pool'] and targets==['agent@example.com']


@pytest.mark.parametrize('kind',['no_reply','return_question'])
def test_new_original_cancels_queued_followup_before_model_processing(system,monkeypatch,kind):
    from email_system.external_mail import store_inbound
    from email_system.rental_contacts import save_contact
    from email_system.rental_workflow import task
    from email_system import worker
    send=Mock(side_effect=AssertionError('Stale question must not be submitted'))
    monkeypatch.setattr(worker,'send_job',send)
    runtime=system.state.runtime;runtime.config['MAIL_WORK_HOURS_ENABLED']=False
    with runtime.context():
        db=get_db();save_contact(db,'agent@example.com',timezone='America/New_York')
        task(db,'pending',kind,root=ROOT,account=1,recipient='agent@example.com',thread='thread-1',payload={'fields':['independent_water_bill']})
        row=db.execute('SELECT * FROM rental_tasks').fetchone();queue_task(runtime,db,row)
        db.execute("UPDATE mail_jobs SET scheduled_at='2020-01-01'")
        thread=db.execute("SELECT * FROM auto_reply_threads WHERE thread_key='thread-1'").fetchone()
        mail=EmailMessage();mail['From']='agent@example.com';mail.set_content('New information is attached.')
        store_inbound(db,thread,mail,'<new-original@example.com>','agent@example.com','New information','New information is attached.')
        assert db.execute("SELECT status FROM rental_tasks WHERE task_key='pending'").fetchone()[0]=='superseded';db.commit()
    assert not worker.process_one(runtime)
    with runtime.context():assert get_db().execute('SELECT status FROM mail_jobs').fetchone()[0]=='cancelled'
    send.assert_not_called()


def test_fee_decision_is_not_repeated_for_same_price_and_expires_on_new_quote(system,monkeypatch):
    with system.state.runtime.context():
        db=get_db();case=ready_case(system,monkeypatch)
        fee=db.execute("SELECT * FROM rental_tasks WHERE kind='fee_decision' AND task_key LIKE '%:mail_fee:%'").fetchone();db.commit()
    client=login(system);token=client.get('/api/ui/rental-work').json()['csrf_token']
    path=f"/api/ui/rental-work/tasks/{fee['id']}"
    assert client.post(path,data={'csrf_token':token,'action':'done','owner':'Operator','note':'generic completion'}).status_code==400
    assert client.post(path,data={'csrf_token':token,'action':'accepted_for_application','owner':'Operator','note':'For application review only'}).status_code==200
    for key,amount in [('m2',20),('m3',30)]:
        quote=f'Receiving and photos cost USD {amount} per month.'
        raw=extraction('mail_fee',{'items':[{'scope':'both','amount':amount,'currency':'USD','unit':'per month','quote':quote}]},quote,correction=True)
        monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',Mock(return_value=raw))
        with system.state.runtime.context():
            db=get_db();run_turn(system.state.runtime,db,ROOT,key,'A',quote,[])
            fees=db.execute("SELECT * FROM rental_tasks WHERE kind='fee_decision' AND task_key LIKE '%:mail_fee:%' ORDER BY id").fetchall()
            if key=='m2':assert len(fees)==1 and fees[0]['status']=='done'
            else:
                assert len(fees)==2 and fees[0]['status']=='superseded' and fees[1]['status']=='open'
                assert json.loads(fees[1]['payload_json'])['stage']=='awaiting_our_decision'
            assert not db.execute('SELECT 1 FROM mail_jobs').fetchone()
            assert not db.execute('SELECT 1 FROM rentflow_finance_outbox').fetchone()


def test_material_status_separates_receipt_from_verification(system,monkeypatch):
    with system.state.runtime.context():
        db=get_db();case=ready_case(system,monkeypatch)
        incoming=db.execute("INSERT INTO external_inbound(account_id,thread_key,message_id,sender,subject,body) VALUES(1,'thread-1','<doc@example.com>','agent@example.com','Bill','Attached') RETURNING id").fetchone()[0]
        attachment=db.execute("INSERT INTO external_attachments(inbound_id,filename,content_type,size_bytes,data,direction) VALUES(?,'bill.pdf','application/pdf',4,?,'received') RETURNING id",(incoming,b'test')).fetchone()[0];db.commit()
    client=login(system);token=client.get('/api/ui/rental-work').json()['csrf_token'];path='/api/ui/rental-work/materials'
    fields={'csrf_token':token,'case_id':case['id'],'attachment_id':attachment,'material_type':'water_bill','status':'received_unverified','owner':'Operator','note':'Correct suite, pending content review'}
    assert client.post(path,data=fields).status_code==200
    with system.state.runtime.context():
        row=dict(get_db().execute('SELECT * FROM rental_materials WHERE attachment_id=?',(attachment,)).fetchone())
        assert row['verified_by']==''
    fields.update(id=row['id'],status='verified',material_type='unclassified')
    assert client.post(path,data=fields).status_code==400
    fields.update(material_type='water_bill',note='Manually checked premise and bill details')
    assert client.post(path,data=fields).status_code==200
    with system.state.runtime.context():assert get_db().execute('SELECT verified_by FROM rental_materials WHERE id=?',(row['id'],)).fetchone()[0]=='Operator'
    fields.update(status='rejected',note='Corrected manual review: wrong billing period')
    assert client.post(path,data=fields).status_code==200
    with system.state.runtime.context():
        db=get_db();assert db.execute('SELECT verified_by FROM rental_materials WHERE id=?',(row['id'],)).fetchone()[0]==''
        assert not db.execute('SELECT 1 FROM rentflow_finance_outbox').fetchone()


@pytest.mark.parametrize('field',['recipients','cc','bcc','sender','empty_allowlist'])
def test_closed_mailbox_mode_blocks_any_outside_envelope_before_smtp(system,monkeypatch,field):
    from email_system import mailer
    connection=Mock(side_effect=AssertionError('Must reject before SMTP connection'))
    monkeypatch.setattr(mailer,'connect',connection)
    with system.state.runtime.context():
        runtime=system.state.runtime;runtime.config.update(MAIL_TEST_MODE=True,MAIL_TEST_ALLOWLIST=['us@example.com','agent@example.com'])
        account=dict(get_db().execute('SELECT * FROM mail_accounts WHERE id=1').fetchone())
        job={'recipients':'agent@example.com','cc':'','bcc':'','subject':'Test','body':'Synthetic test','is_html':False}
        if field=='sender':account['email_address']='outside@example.com'
        elif field=='empty_allowlist':runtime.config['MAIL_TEST_ALLOWLIST']=[]
        else:job[field]='outside@example.com'
        with pytest.raises(mailer.PermanentDeliveryError,match='白名单'):mailer.send_job(account,job)
    connection.assert_not_called()
