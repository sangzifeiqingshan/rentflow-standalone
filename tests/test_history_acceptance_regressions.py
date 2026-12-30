"""Synthetic regressions derived from historical failure categories, without real PII."""
from email.message import EmailMessage
from unittest.mock import Mock

import pytest

from email_system.db import get_db
from email_system.mail_content import current_business_text,direct_control
from email_system.rental_dialogue import process_turn
from email_system.rental_requirements import apply_extraction
from test_rental_application import system,extraction


@pytest.mark.parametrize('quote',['The tenant pays a prorata share of utilities.','Utilities are included in the gross rent.','Water and power are shared utilities.'])
def test_shared_or_included_utilities_do_not_confirm_independent_bills(quote):
    for field in ('independent_water_bill','independent_electricity_bill'):
        state=apply_extraction({},extraction(field,True,quote),{'current':quote},'m1')
        assert field not in state['facts']


def test_not_having_bill_on_hand_is_not_refusal_to_provide():
    quote='We do not have the utility bills on hand.'
    state=apply_extraction({},extraction('independent_water_bill',False,quote),{'current':quote},'m1')
    assert 'independent_water_bill' not in state['facts']


def test_signature_suite_cannot_trigger_office_switch():
    body='Please give a better description of the use.\n\nExample Broker\nVice President | Lic. 00000000\n10 Example Street Suite 900'
    previous={'workflow_version':'rental-application-v2','facts':{'commercial_address':{'value':True}},'conflicts':{}}
    _,_,output=process_turn(previous,{'intent':'business','updates':[],'questions':['Please give a better description of the use.']},{'current':body},'m1','Suite 200')
    assert not output.get('scope_ambiguous')
    assert 'office use' in output['reply']


def test_wrapped_quoted_unsubscribe_is_not_current_unsubscribe():
    body='The office is available.\n\nOn Tue, Example Person <\nold@example.com> wrote:\nYou reached the wrong person. I have no association with this listing.'
    assert current_business_text(body)=='The office is available.'
    assert direct_control(body)==('','')


def test_company_role_in_business_sentence_is_not_signature():
    body='Managing Director requires tax returns prior to reviewing a proposal.'
    assert current_business_text(body)==body
    assert direct_control(body)[0]=='human'


@pytest.mark.parametrize('question,patterns',[
    ('What are you looking for?',('independent commercial office','5,000')),
    ('What size are you looking for?',('size','5,000')),
    ('What is your proposed use?',('office use','exact business activity')),
    ('Which suite and what is the use?',('suite','office use')),
    ('Is this AI?',('for our company','continue in writing')),
])
def test_answer_direct_question_before_qualification(question,patterns):
    _,_,result=process_turn({},{'intent':'business','updates':[],'questions':[question]},{'current':question},'m1','P1')
    for pattern in patterns:assert pattern in result['reply']
    assert 'automated' not in result['reply'].casefold() and 'assistant' not in result['reply'].casefold()
    assert 'International Trade LLC' not in result['reply']


@pytest.mark.parametrize('text,expected_status',[
    ('Please have a human contact me.','handoff'),
    ('Please provide articles of incorporation before we provide confidential information.','handoff'),
    ("You reached the wrong person. I have no association with this property.",'ignored'),
    ('We can no longer speak via email, only by telephone.','ignored'),
])
def test_direct_control_stops_delivery_even_without_model_key(system,monkeypatch,text,expected_status):
    from email_system import auto_reply
    from email_system.knowledge import replace_knowledge
    runtime=system.state.runtime;runtime.config.update(AUTO_REPLY_ENABLED=True,LLM_API_KEY='',MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS=0)
    send=Mock();model=Mock(side_effect=AssertionError('Explicit stop/handoff must not require a model'))
    monkeypatch.setattr(auto_reply,'send_job',send)
    monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',model)
    with runtime.context():
        db=get_db();replace_knowledge(db,[{'address':'Example office','emails':['agent@example.com']}])
        account=dict(db.execute('SELECT * FROM mail_accounts WHERE id=1').fetchone())
        mail=EmailMessage();mail['From']='agent@example.com';mail['To']='us@example.com';mail['Subject']='Qualification'
        mail['Message-ID']='<control@example.com>';mail.set_content(text)
        auto_reply._handle_message(runtime,account,mail.as_bytes(),str(mail['Message-ID']))
        row=db.execute("SELECT status FROM auto_reply_messages WHERE message_id='<control@example.com>'").fetchone()
        assert row['status']==expected_status
        assert db.execute('SELECT COUNT(*) FROM mail_jobs').fetchone()[0]==0
        thread=db.execute("SELECT state FROM auto_reply_threads WHERE thread_key='<control@example.com>'").fetchone()
        assert thread['state']=='handoff'
        if expected_status=='ignored':
            assert db.execute("SELECT COUNT(*) FROM rental_tasks WHERE kind='contact_review' AND status='open'").fetchone()[0]==1
    send.assert_not_called();model.assert_not_called()
