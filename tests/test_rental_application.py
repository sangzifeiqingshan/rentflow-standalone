"""New pre-application rules, evidence validation, persistence and operator handoff."""
import copy
import json
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from asgi import create_app
from email_system.db import get_db
from email_system.rental_requirements import (
    VERSION, RequirementsError, apply_extraction, plan, reply_for, opening, NEGOTIABLE, upgrade_state,
)
from email_system.rental_application import run_turn, delivered, claim, contact_cases, application_queue


def complete_state():
    values = {
        'rental_available': True, 'commercial_address': True, 'shared_office': False, 'independent_office': True,
        'independent_water_bill': True, 'independent_electricity_bill': True,
        'monthly_rent': {'amount': 5000, 'currency': 'USD', 'period': 'month'},
        'deposit_one_pay_one': True, 'rent_payment_methods': 'bank transfer',
        'garbage_bill': True, 'internet_bill': True, 'walkthrough_video': True, 'exterior_video': True,
        'door_sign_video': True, 'mail_receiving': True, 'mail_photo': True,
        'video_fee': {'items': [{'scope': 'all', 'amount': 0, 'currency': '', 'unit': '', 'quote': 'Indoor, outdoor and outdoor company-name filming are all free.'}]},
        'mail_fee': {'items': [{'scope': 'both', 'amount': 20, 'currency': 'USD', 'unit': 'per month', 'quote': 'Receiving and photos cost USD 20 per month.'}]},
        'sublease_allowed': True,
    }
    return {'workflow_version': VERSION, 'facts': {field: {'value': value, 'evidence': 'fixture',
              'source_id': 'current', 'message_key': 'm1'} for field, value in values.items()}, 'conflicts': {}, 'intent': 'business'}


def extraction(field, value, evidence, source='current', correction=False):
    return {'intent': 'business', 'updates': [{'field': field, 'value': value,
        'source_id': source, 'evidence': evidence, 'correction': correction}], 'questions': []}


def full_extraction():
    state = complete_state()
    parts = {
        'rental_available': 'Available to rent now.',
        'commercial_address': 'This is a dedicated commercial premises.',
        'shared_office': 'This is not a shared or coworking office.',
        'independent_office': 'The room provides a separate, independent office environment.',
        'independent_water_bill': 'Full separate water bills are available for this premises.',
        'independent_electricity_bill': 'Full separate electricity bills are available for this premises.',
        'monthly_rent': 'The total rent is USD 5000 per month.',
        'deposit_one_pay_one': 'A one-month deposit and monthly rent payments are acceptable.',
        'rent_payment_methods': 'bank transfer', 'garbage_bill': 'Garbage bills are available.',
        'internet_bill': 'Internet bills are available.', 'walkthrough_video': 'We can film the interior of the room.',
        'exterior_video': 'We can record an outdoor video of the premises and surroundings.',
        'door_sign_video': 'We can print your company name as a sign, place it outside at the entrance and record an outdoor video.',
        'mail_receiving': 'We can receive company letters.', 'mail_photo': 'We can photograph letters and send the photos.',
        'video_fee': 'Indoor, outdoor and outdoor company-name filming are all free.', 'mail_fee': 'Receiving and photos cost USD 20 per month.',
        'sublease_allowed': 'A permitted sublease is available.',
    }
    body = '\n'.join(parts.values())
    updates = [dict(field=f, value=entry['value'], source_id='current', evidence=parts[f], correction=False)
               for f, entry in state['facts'].items()]
    return body, {'intent': 'business', 'updates': updates, 'questions': []}


def test_default_workflow_and_opening_follow_user_requirements(monkeypatch):
    monkeypatch.delenv('RENTAL_WORKFLOW', raising=False)
    app = create_app({'TESTING': True})
    assert app.state.runtime.config['RENTAL_WORKFLOW'] == 'application'
    text = opening({'address': 'Example Office'})
    assert all(word in text for word in ['commercial', 'shared', 'water', 'electricity', 'monthly', 'one-month deposit'])
    assert 'flexible on lease length' in text


@pytest.mark.parametrize('amount,status', [(4999, 'ready_for_application'), (5000, 'ready_for_application'),
                                           (5000.01, 'collecting'), (7000, 'collecting')])
def test_inclusive_monthly_budget(amount, status):
    state = complete_state();state['facts']['monthly_rent']['value']['amount'] = amount
    decision = plan(state)
    assert decision['status'] == status
    if amount > 5000:
        assert 'monthly_rent' in decision['missing']
        assert 'no more than USD 5,000' in reply_for(state, decision)


@pytest.mark.parametrize('field,bad', [('rental_available', False), ('commercial_address', False),
    ('shared_office', True), ('independent_office', False), ('independent_water_bill', False), ('independent_electricity_bill', False)])
def test_hard_requirements_reject_unsuitable_premises(field, bad):
    state = complete_state();state['facts'][field]['value'] = bad
    assert plan(state)['status'] == 'not_suitable'


@pytest.mark.parametrize('field', ['garbage_bill', 'internet_bill', 'walkthrough_video', 'exterior_video',
                                  'door_sign_video', 'mail_receiving', 'mail_photo'])
def test_unsupported_services_are_explicit_manual_exceptions(field):
    state = complete_state();state['facts'][field]['value'] = False
    decision = plan(state)
    if field in NEGOTIABLE:
        assert decision['status'] == 'collecting'
        assert decision['negotiation_fields'] == [field]
        assert 'compensate' in reply_for(state, decision)
        state['negotiation_refusals'] = {field: {'evidence': 'Refused even if paid'}}
        decision = plan(state)
    assert decision['status'] == 'review_required'
    assert decision['review_reasons']


def test_rental_forms_are_alternatives_and_company_roles_are_not_reversed():
    state = complete_state();state['facts'].pop('sublease_allowed')
    state['facts']['b_tenant_a_guarantor'] = {'value': True}
    assert plan(state)['status'] == 'ready_for_application'
    state['facts']['b_tenant_a_guarantor']['value'] = False
    assert 'sublease_allowed' in plan(state)['missing']
    state['facts']['sublease_allowed'] = {'value': False}
    assert plan(state)['status'] == 'not_suitable'
    wrong = 'Company A is the tenant and Company B is the guarantor.'
    merged = apply_extraction({}, extraction('b_tenant_a_guarantor', True, wrong), {'current': wrong}, 'm1')
    assert 'b_tenant_a_guarantor' not in merged['facts']
    correct = 'Company B is the tenant and Company A is the credit guarantor.'
    merged = apply_extraction({}, extraction('b_tenant_a_guarantor', True, correct), {'current': correct}, 'm1')
    assert merged['facts']['b_tenant_a_guarantor']['value'] is True


def test_deposit_alternative_requires_actual_terms_and_human_review():
    state = complete_state();state['facts']['deposit_one_pay_one']['value'] = False
    assert 'payment_terms_detail' in plan(state)['missing']
    state['facts']['payment_terms_detail'] = {'value': 'two-month deposit'}
    assert plan(state)['status'] == 'review_required'


def test_fees_require_billing_basis_and_combined_quotes_are_not_doubled():
    state = complete_state();state['facts']['mail_fee']['value']['items'][0]['unit'] = ''
    assert 'mail_fee' in plan(state)['missing']
    quote = 'All indoor, outdoor and company-name filming costs USD 3000 one time.'
    fee = {'items': [{'scope': 'all', 'amount': 3000, 'currency': 'USD', 'unit': 'one time', 'quote': quote}]}
    merged = apply_extraction({}, extraction('video_fee', fee, quote), {'current': quote}, 'm1')
    assert len(merged['facts']['video_fee']['value']['items']) == 1
    assert merged['facts']['video_fee']['value']['items'][0]['amount'] == 3000  # no inherited CNY 1000 cap
    fee['items'].append(copy.deepcopy(fee['items'][0]))
    with pytest.raises(RequirementsError):
        apply_extraction({}, extraction('video_fee', fee, quote), {'current': quote}, 'm2')


@pytest.mark.parametrize('amount', [-1, float('nan'), True, '0'])
def test_bad_fees_are_rejected(amount):
    quote = 'All filming is free.'
    fee = {'items': [{'scope': 'all', 'amount': amount, 'currency': '', 'unit': '', 'quote': quote}]}
    with pytest.raises(RequirementsError):
        apply_extraction({}, extraction('video_fee', fee, quote), {'current': quote}, 'm1')


def test_bare_yes_does_not_confirm_multiple_or_unasked_fields():
    raw = extraction('commercial_address', True, 'Yes')
    state = apply_extraction({'last_asked_fields': ['commercial_address', 'shared_office']}, raw, {'current': 'Yes'}, 'm1')
    assert not state['facts'] and state['ambiguities']
    state = apply_extraction({'last_asked_fields': ['garbage_bill']}, raw, {'current': 'Yes'}, 'm1')
    assert not state['facts']
    state = apply_extraction({'last_asked_fields': ['commercial_address']}, raw, {'current': 'Yes'}, 'm1')
    assert state['facts']['commercial_address']['value'] is True


def test_normal_video_does_not_confirm_door_sign_or_company_name():
    body = 'We can record a video of the office.'
    merged = apply_extraction({}, extraction('door_sign_video', True, body), {'current': body}, 'm1')
    assert 'door_sign_video' not in merged['facts']


def test_forged_evidence_and_unit_conversion_are_rejected():
    with pytest.raises(RequirementsError):
        apply_extraction({}, extraction('commercial_address', True, 'commercial'), {'current': 'Hello'}, 'm1')
    body = 'USD 1200 per year'
    with pytest.raises(RequirementsError):
        apply_extraction({}, extraction('monthly_rent', {'amount': 1200, 'currency': 'USD', 'period': 'month'}, body), {'current': body}, 'm1')
    body='CAD 4500 per month'
    with pytest.raises(RequirementsError):
        apply_extraction({},extraction('monthly_rent',{'amount':4500,'currency':'USD','period':'month'},body),
                         {'current':body},'m1','What is the total monthly rent in USD?')


@pytest.mark.parametrize('field,old,new', [('lease_term','12 months','6 months'),('rent_negotiable',True,False)])
def test_optional_conditions_can_be_clarified_without_crashing(field,old,new):
    state=complete_state();state['facts'][field]={'value':old}
    body=new if isinstance(new,str) else 'We cannot negotiate the rent.'
    state=apply_extraction(state,extraction(field,new,body),{'current':body},'m2')
    decision=plan(state)
    assert decision['conflict'] and reply_for(state,decision)


def test_a_previous_hard_rejection_does_not_hide_a_new_conflicting_answer():
    state=complete_state();state['facts']['commercial_address']['value']=False
    body='This is a commercial address.'
    state=apply_extraction(state,extraction('commercial_address',True,body),{'current':body},'m2')
    assert plan(state)['status']=='collecting'


def test_conflicting_facts_require_current_confirmation_and_history_cannot_override():
    state = complete_state();body = 'This is a shared office.'
    state = apply_extraction(state, extraction('shared_office', True, body), {'current': body}, 'm2')
    assert state['facts']['shared_office']['value'] is False
    assert plan(state).get('conflict') is True
    state = apply_extraction(state, extraction('shared_office', True, body), {'current': body}, 'm3')
    assert plan(state)['status'] == 'not_suitable'


@pytest.fixture
def system(tmp_path):
    app = create_app({'TESTING': True, 'DATABASE': str(tmp_path/'application.sqlite3'),
                      'RENTAL_WORKFLOW': 'application', 'LLM_API_KEY': 'offline', 'LLM_RETRIES': 0})
    with app.state.runtime.context():
        db = get_db()
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('test','us@example.com','smtp.invalid',587,'starttls','test','unused')")
        db.execute("INSERT INTO auto_reply_threads(account_id,thread_key,state) VALUES(1,'thread-1','waiting_customer')")
        for message in ['m1', 'm2', 'm3']:
            db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,status) VALUES(1,?,'thread-1','agent@example.com','received')", (message,))
        db.commit()
    return app


def test_service_idempotence_handoff_and_no_finance_outbox(system, monkeypatch):
    body, output = full_extraction();model = Mock(return_value=output)
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete', model)
    with system.state.runtime.context():
        db = get_db();config = system.state.runtime
        result = run_turn(config, db, 'mail:1:thread-1', 'm1', 'P1', body, [])
        assert result['application_status'] == 'ready_for_application'
        assert result['handoff_after_send'] is True and result['completed'] is False
        assert result['finance_pending'] is False
        assert run_turn(config, db, 'mail:1:thread-1', 'm1', 'P1', body, []) == result
        assert model.call_count == 1
        case = contact_cases(db, 1, 'agent@example.com')[0]
        assert case['handoff_delivery'] == 'pending'
        assert db.execute('SELECT COUNT(*) FROM rentflow_finance_outbox').fetchone()[0] == 0
        assert db.execute('SELECT state FROM auto_reply_threads').fetchone()[0] == 'waiting_customer'
        delivered(db, 1, 'thread-1', message_key='other')
        assert db.execute('SELECT state FROM auto_reply_threads').fetchone()[0] == 'waiting_customer'
        delivered(db, 1, 'thread-1', message_key='m1');db.commit()
        assert contact_cases(db, 1, 'agent@example.com')[0]['handoff_delivery'] == 'sent'
        assert db.execute('SELECT state FROM auto_reply_threads').fetchone()[0] == 'handoff'
        assert len(application_queue(db)) == 1
        claimed = claim(db, case['id'], '申请负责人', '核对合同及授权资料');db.commit()
        assert claimed['status'] == 'application_in_progress'
        assert claimed['assigned_to'] == '申请负责人'
        later = run_turn(config, db, 'mail:1:thread-1', 'm2', 'P1', 'Any news?', [])
        assert later['action'] == 'handoff'
        assert model.call_count == 1


def test_new_service_is_used_by_actual_rentflow_adapter(system, monkeypatch):
    from email_system.rentflow_agent.service import run_turn as entry
    body, output = full_extraction()
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete', Mock(return_value=output))
    with system.state.runtime.context():
        result = entry(system.state.runtime, get_db(), 'mail:1:thread-1', 'm1', 'P1', body, [], require_reply=True)
        assert result['workflow_version'] == VERSION
        assert result['application_status'] == 'ready_for_application'


def test_unsent_draft_cannot_make_a_bare_yes_confirm_a_condition(system, monkeypatch):
    body,output=full_extraction()
    output['updates']=[item for item in output['updates'] if item['field']!='commercial_address']
    yes=extraction('commercial_address',True,'Yes')
    model=Mock(side_effect=[output,yes,yes])
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',model)
    with system.state.runtime.context():
        db=get_db();runtime=system.state.runtime
        first=run_turn(runtime,db,'mail:1:thread-1','m1','P1',body,[])
        assert first['requirements']['next_fields']==['commercial_address']
        second=run_turn(runtime,db,'mail:1:thread-1','m2','P1','Yes',[])  # prior draft was never submitted
        assert second['application_status']=='collecting'
        assert 'commercial_address' in second['requirements']['missing']
        third=run_turn(runtime,db,'mail:1:thread-1','m3','P1','Yes',
                       [{'speaker':'assistant','text':second['reply']}])
        assert third['application_status']=='ready_for_application'


def test_bad_model_result_is_quarantined_and_clarified(system, monkeypatch):
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',
                        Mock(return_value=extraction('commercial_address', True, 'fabricated')))
    with system.state.runtime.context():
        db = get_db()
        result=run_turn(system.state.runtime,db,'mail:1:thread-1','m1','P1','Hello',[])
        assert result['application_status']=='collecting'
        assert result['requirements']['clarification']
        state=json.loads(db.execute('SELECT state_json FROM rentflow_turns').fetchone()[0])
        assert not state['facts'] and state['validation_issues']


def test_application_page_claim_requires_login_and_csrf(system, monkeypatch):
    body, output = full_extraction()
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete', Mock(return_value=output))
    with system.state.runtime.context():
        db=get_db();run_turn(system.state.runtime,db,'mail:1:thread-1','m1','P1',body,[])
    client=TestClient(system)
    assert client.get('/api/ui/rental-applications').json()['redirect']=='/login'
    token=client.get('/api/ui/setup').json()['csrf_token']
    client.post('/api/ui/setup',data={'csrf_token':token,'password':'test-password','confirm':'test-password'})
    token=client.get('/api/ui/login').json()['csrf_token']
    client.post('/api/ui/login',data={'csrf_token':token,'password':'test-password'})
    page=client.get('/api/ui/rental-applications').json();case=page['data']['applications'][0]
    assert page['page']=='rental_applications'
    assert client.post(f"/api/ui/rental-applications/{case['id']}/claim",data={'owner':'Operator'}).status_code==400
    response=client.post(f"/api/ui/rental-applications/{case['id']}/claim",data={'owner':'Operator','csrf_token':page['csrf_token']})
    assert response.status_code==200,response.text
    assert client.get('/api/ui/rental-applications').json()['data']['applications'][0]['assigned_to']=='Operator'


@pytest.mark.parametrize('failure', [None, 'temporary', 'uncertain'])
def test_real_inbound_handler_pauses_only_after_submission(system, monkeypatch, failure):
    from email.message import EmailMessage
    from email_system import auto_reply
    from email_system.mailer import DeliveryUncertain
    from email_system.knowledge import replace_knowledge
    runtime=system.state.runtime
    runtime.config.update(AUTO_REPLY_ENABLED=True, MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS=0)
    body,output=full_extraction();model=Mock(return_value=output)
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',model)
    send=Mock(side_effect=OSError('temporary SMTP failure') if failure=='temporary' else
              DeliveryUncertain('投递结果待确认') if failure=='uncertain' else None)
    monkeypatch.setattr(auto_reply,'send_job',send)
    with runtime.context():
        db=get_db();replace_knowledge(db,[{'address':'Example commercial premises','emails':['agent@example.com']}])
        account=dict(db.execute('SELECT * FROM mail_accounts WHERE id=1').fetchone())
        mail=EmailMessage();mail['From']='agent@example.com';mail['To']='us@example.com'
        mail['Subject']='Rental qualification';mail['Message-ID']='<real-handler@example.com>';mail.set_content(body)
        assert auto_reply._handle_message(runtime,account,mail.as_bytes(),str(mail['Message-ID']))==1
        case=contact_cases(db,1,'agent@example.com')[0]
        thread=db.execute('SELECT state FROM auto_reply_threads WHERE account_id=1 AND thread_key=?',(case['thread_key'],)).fetchone()
        assert send.call_count==1 and model.call_count==1
        if failure is None:
            assert thread['state']=='handoff' and case['handoff_delivery']=='sent'
        else:
            assert case['handoff_delivery']=='pending'
            if failure=='temporary':assert thread['state']!='handoff'
        assert db.execute('SELECT COUNT(*) FROM rentflow_finance_outbox').fetchone()[0]==0


def test_queued_case_reply_handoffs_only_when_worker_sends(system, monkeypatch):
    from email_system import rentflow,worker
    from email_system.knowledge import replace_knowledge
    runtime=system.state.runtime;body,output=full_extraction()
    model=Mock(return_value=output);send=Mock()
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',model)
    monkeypatch.setattr(rentflow,'deliver_finance_notification',lambda app:False)
    monkeypatch.setattr(worker,'send_job',send)
    with runtime.context():
        db=get_db();replace_knowledge(db,[{'address':'Example commercial premises','emails':['agent@example.com']}])
        first=db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,outbound_id) VALUES(1,'agent@example.com','Rental','Opening','2020-01-01 00:00:00','sent','thread-1') RETURNING id").fetchone()['id']
        db.execute("UPDATE auto_reply_threads SET external_case_id='rentflow:CASE1',peer='agent@example.com' WHERE thread_key='thread-1'")
        db.execute("INSERT INTO rentflow_cases(id,property_id,account_id,recipient,subject,state,first_job_id,last_job_id) VALUES('CASE1','P1',1,'agent@example.com','Rental','active',?,?)",(first,first))
        db.execute("INSERT INTO external_inbound(account_id,thread_key,message_id,sender,subject,body) VALUES(1,'thread-1','<case-in@example.com>','agent@example.com','Re: Rental',?)",(body,))
        db.commit()
    assert rentflow.process_one(runtime)
    with runtime.context():
        db=get_db();case=contact_cases(db,1,'agent@example.com')[0]
        assert case['handoff_delivery']=='pending'
        assert db.execute("SELECT state FROM rentflow_cases WHERE id='CASE1'").fetchone()[0]=='active'
    assert worker.process_one(runtime)
    with runtime.context():
        db=get_db();case=contact_cases(db,1,'agent@example.com')[0]
        assert case['handoff_delivery']=='sent'
        assert db.execute("SELECT state FROM rentflow_cases WHERE id='CASE1'").fetchone()[0]=='handoff'
        assert db.execute("SELECT state FROM auto_reply_threads WHERE thread_key='thread-1'").fetchone()[0]=='handoff'
        assert send.call_count==1 and model.call_count==1
