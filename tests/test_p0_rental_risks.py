"""P0 adversarial qualification sequences; all identities and quotations are synthetic."""
import pytest
from email.message import EmailMessage
from unittest.mock import Mock

from email_system.rental_dialogue import process_turn, reference_key
from email_system.db import get_db
from test_rental_application import complete_state, extraction, full_extraction, system


def turn(previous, raw, text, key='m2'):
    return process_turn(previous, raw, {'current': text}, key, 'Office A')


@pytest.mark.parametrize('extra', [
    'Plus NNN, amount TBD.', 'Plus CAM fees of USD 900 per month.',
    'Taxes and operating expenses are extra.', 'NNN is not included.',
    'Additional mandatory maintenance charges apply.',
    'The all-in total is USD 4500 per month including all charges. Additional CAM charges are TBD.',
])
def test_narrow_rent_quote_cannot_hide_surcharges_or_reuse_old_total(extra):
    quote='Rent is USD 4500 per month.'
    raw=extraction('monthly_rent', {'amount':4500,'currency':'USD','period':'month'}, quote)
    state, _, output=turn(complete_state(),raw,quote+' '+extra)
    assert 'monthly_rent' not in state['facts']
    assert output['active_plan']['status']=='collecting'
    assert 'monthly_rent' in output['active_plan']['next_fields']
    # The next courtesy message must not resurrect the previous good price.
    later, _, result=turn(state,{'intent':'business','updates':[],'questions':[]},'Thank you.','m3')
    assert 'monthly_rent' not in later['facts']
    assert result['active_plan']['status']!='ready_for_application'


def test_unstructured_surcharge_notice_withholds_previously_confirmed_total():
    state,_,output=turn(complete_state(),{'intent':'business','updates':[],'questions':[]},'NNN charges are extra; amount TBD.')
    assert 'monthly_rent' not in state['facts']
    assert output['active_plan']['status']=='collecting'


@pytest.mark.parametrize('field',['independent_water_bill','independent_electricity_bill'])
def test_new_shared_utilities_information_withholds_previous_independent_bill(field):
    quote='Water and electricity are shared utilities included in the rent.'
    state,_,output=turn(complete_state(),extraction(field,True,quote),quote)
    assert field not in state['facts'] and field in state['unverified_previous']
    assert output['active_plan']['status']=='collecting'
    _,_,later=turn(state,{'intent':'business','updates':[],'questions':[]},'Thank you.','m3')
    assert later['active_plan']['status']!='ready_for_application'


@pytest.mark.parametrize('quote,amount,ready',[
    ('Base rent is USD 4000 per month. The all-in total is USD 4800 per month including all NNN and mandatory charges.',4800,True),
    ('Base rent is USD 4500 per month. The all-in total is USD 5400 per month including all NNN and mandatory charges.',5400,False),
    ('The total gross rent is USD 4800 per month, NNN included.',4800,True),
])
def test_explicit_all_in_quote_is_used_without_adding_or_accepting_fees(quote,amount,ready):
    raw=extraction('monthly_rent',{'amount':amount,'currency':'USD','period':'month'},quote)
    state,_,output=turn(complete_state(),raw,quote)
    assert state['facts']['monthly_rent']['value']['amount']==amount
    assert (output['active_plan']['status']=='ready_for_application') is ready
    assert 'I accept' not in output['reply']


@pytest.mark.parametrize('quote,amount',[
    ('USD 30 per sq ft per year.',30),('USD 60000 annually.',60000),
    ('USD 5000 per week.',5000),('USD 4000 /sqft/month.',4000),
    ('USD 30 per sf per month.',30),('USD 35 /SF/MO.',35),('USD 40 per square foot monthly.',40),
])
def test_non_monthly_or_area_quote_never_retains_old_approved_rent(quote,amount):
    state,_,output=turn(complete_state(),extraction('monthly_rent',{'amount':amount,'currency':'USD','period':'month'},quote),quote)
    assert 'monthly_rent' not in state['facts']
    assert output['active_plan']['status']=='collecting'


@pytest.mark.parametrize('field,noun',[
    ('independent_water_bill','water'),('independent_electricity_bill','electricity'),
])
def test_explicit_bill_prerequisite_survives_missing_model_condition_annotation(field,noun):
    quote=f'Full separate {noun} bills are available only after application approval.'
    state,_,output=turn(complete_state(),extraction(field,True,quote),quote)
    assert field not in state['facts']
    assert field in state['conditions']
    assert output['active_plan']['status']=='review_required'
    assert 'no booking or payment' in output['reply']


@pytest.mark.parametrize('quote',[
    'The additional fee for an indoor video is USD 100 one time.',
    'Outdoor filming costs USD 200 plus additional fees for the company-name sign.',
    'Mail receiving costs USD 30 per month plus extra photo charges.',
])
def test_service_quote_is_not_mistaken_for_a_change_in_monthly_rent(quote):
    state,_,_=turn(complete_state(),{'intent':'business','updates':[],'questions':[]},quote)
    assert state['facts']['monthly_rent']['value']['amount']==5000


def test_condition_on_one_bill_does_not_unconfirm_the_other():
    quote='Full separate water bills are available only after application approval.'
    state,_,_=turn(complete_state(),{'intent':'business','updates':[],'questions':[]},quote)
    assert 'independent_water_bill' not in state['facts']
    assert state['facts']['independent_electricity_bill']['value'] is True


def test_rent_qualifier_on_new_room_keeps_previous_room_intact():
    quote='Suite B rent is USD 4000 per month plus NNN.'
    raw=extraction('monthly_rent',{'amount':4000,'currency':'USD','period':'month'},quote)
    raw['office_reference']={'reference':'Suite B','source_id':'current','evidence':quote}
    state,_,output=turn(complete_state(),raw,quote)
    assert state['office_contexts']['base']['state']['facts']['monthly_rent']['value']['amount']==5000
    assert not state['office_contexts'][reference_key('Suite B')]['state']['facts']
    assert output['active_plan']['status']=='collecting'


def test_offline_generated_question_cannot_make_later_yes_a_confirmation():
    previous=complete_state();previous['facts'].pop('independent_water_bill')
    state,_,_=turn(previous,{'intent':'business','updates':[],'questions':[]},'Please ask your question.')
    state,_,output=process_turn(state,extraction('independent_water_bill',True,'Yes'),{'current':'Yes'},'m3','Office A',actual_question_confirmed=False)
    assert 'independent_water_bill' not in state['facts']
    assert output['active_plan']['status']=='collecting'


@pytest.mark.parametrize('control',[
    'Please have a human contact me.',
    'Do not contact us again.',
    'You reached the wrong person. I have no association with this property.',
])
def test_later_reply_after_handoff_or_stop_cannot_restart_auto_sending(system,monkeypatch,control):
    from email_system import auto_reply
    from email_system.knowledge import replace_knowledge
    runtime=system.state.runtime
    runtime.config.update(AUTO_REPLY_ENABLED=True,LLM_API_KEY='',MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS=0)
    model=Mock(side_effect=AssertionError('Paused conversation must not call model'))
    send=Mock();monkeypatch.setattr(auto_reply,'send_job',send)
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',model)
    with runtime.context():
        db=get_db();replace_knowledge(db,[{'address':'Example office','emails':['agent@example.com']}])
        account=dict(db.execute('SELECT * FROM mail_accounts WHERE id=1').fetchone())
        for number,text in [(1,control),(2,'Yes, thank you.')]:
            mail=EmailMessage();mail['From']='agent@example.com';mail['To']='us@example.com'
            mail['Subject']='Re: Qualification';mail['Message-ID']=f'<p0-{number}@example.com>'
            if number==2:
                mail['In-Reply-To']='<p0-1@example.com>';mail['References']='<p0-1@example.com>'
            mail.set_content(text)
            auto_reply._handle_message(runtime,account,mail.as_bytes(),str(mail['Message-ID']))
        assert db.execute('SELECT COUNT(*) FROM mail_jobs').fetchone()[0]==0
        assert db.execute("SELECT state FROM auto_reply_threads WHERE thread_key='<p0-1@example.com>'").fetchone()[0] in {'handoff','paused'}
    send.assert_not_called();model.assert_not_called()


def test_internal_followup_and_manual_return_ids_do_not_resolve_machine_hostname(system,monkeypatch):
    from email_system.rental_application import run_turn, claim
    from email_system.rental_workflow import after_sent, update_case
    lookup=Mock(side_effect=AssertionError('Internal identifiers must not depend on DNS'))
    monkeypatch.setattr('socket.getfqdn',lookup)
    text,raw=full_extraction()
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',Mock(return_value=raw))
    with system.state.runtime.context():
        db=get_db();runtime=system.state.runtime
        after_sent(runtime,db,1,'thread-1','agent@example.com')
        assert db.execute("SELECT COUNT(*) FROM rental_tasks WHERE kind='no_reply'").fetchone()[0]==1
        run_turn(runtime,db,'mail:1:thread-1','m1','Office A',text,[])
        case=db.execute('SELECT id FROM rental_application_cases').fetchone()
        claim(db,case['id'],'Operator')
        update_case(db,case['id'],'return_questions','Operator','Confirm water bill',['independent_water_bill'])
        assert db.execute("SELECT COUNT(*) FROM rental_tasks WHERE kind='return_question'").fetchone()[0]==1
        assert db.execute("SELECT COUNT(*) FROM rentflow_turns WHERE message_key LIKE 'operator:%'").fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM mail_jobs').fetchone()[0]==0
    lookup.assert_not_called()
