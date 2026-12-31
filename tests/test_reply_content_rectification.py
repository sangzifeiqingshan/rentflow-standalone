"""Regression tests for the 2026-12-31 reply-content rectification (synthetic data)."""
import json
import re

import pytest

from email_system import create_app
from email_system.db import get_db
from email_system.mail_content import no_current_options
from email_system.rental_application import run_turn
from email_system.rental_dialogue import process_turn
from email_system.rental_evidence import boolean_contradiction, rent_total_uncertain
from email_system.rental_requirements import reply_for
from email_system.rentflow_agent.prompt_guard import (
    AI_BOILERPLATE_PHRASES, find_ai_phrases, sanitize_live_reply,
)
from email_system.rentflow_agent.reply_rules import CUSTOMER_WRITING_RULES
from email_system.rentflow_agent.styles import canonical_style_ids


PROFILE = {
    'legal_name': 'Sample Tenant LLC', 'entity_type': 'LLC', 'registration_state': 'CA',
    'registration_number': 'B-SAMPLE-001', 'formed_on': '2024-01-02',
    'business_activity': '亚马逊平台电商', 'website': 'https://tenant.sample.invalid',
    'phone': '+1 202 555 0100',
}
PREFERENCES = {
    'search_area': '不限城市；满足其余租赁条件即可',
    'office_size': '面积不限；需要独立办公环境并满足预算及其他条件',
    'tenant_business_activity': '亚马逊平台电商',
    'tenant_contact_name': 'Alex Morgan',
    'tenant_legal_name': 'Sample Tenant LLC',
    'company_profile': PROFILE,
}


@pytest.fixture
def runtime():
    return create_app({'TESTING': True, 'RENTAL_AUTONOMOUS_ENABLED': True,
                       'RENTAL_WORKFLOW': 'application',
                       'RENTAL_REQUIRE_COMMERCIAL_ADDRESS': False,
                       'RENTAL_PROGRESSIVE_DISCOVERY': True})


def turn(body, raw=None, preferences=None, state=None, message_key='m1'):
    raw = raw if raw is not None else {'intent': 'business', 'updates': [], 'questions': []}
    return process_turn(state or {}, raw, {'current': body}, message_key, 'office',
                        preferences=PREFERENCES if preferences is None else preferences)


def test_identity_question_does_not_drop_other_answers_in_same_mail(runtime):
    with runtime.context():
        state, _, out = turn('Where in San Diego? What type of business?')
        reply = out['reply']
        assert 'amazon' in reply.lower()
        assert 'do not restrict the city' in reply
        assert out['active_plan']['next_fields'] == []
        assert 'Is the property currently available' not in reply
        state, _, out = turn('Who are you and what type of business do you run? We need an independent office. '
                             'How many offices do you need and do you need a reception area? '
                             'How much square footage do you need? Does the $5,000 include NNN?')
        reply = out['reply']
        assert 'amazon' in reply.lower()
        assert 'reception' in reply
        assert 'no fixed minimum' in reply
        assert 'NNN' in reply and '5,000' in reply
        assert out['active_plan']['next_fields'] == []
        assert 'Is the property currently available' not in reply


def test_company_keyword_in_unrelated_use_question_does_not_trigger_legal_template(runtime):
    with runtime.context():
        _, _, out = turn('An ecommerce company would need a warehouse, right? Where in San Diego?')
        reply = out['reply']
        assert 'Company-specific legal details' not in reply
        assert 'warehouse' in reply.lower()
        assert 'do not restrict the city' in reply


def test_additional_information_does_not_disclose_registration(runtime):
    with runtime.context():
        for body in ('Maybe give me some additional information.', 'What is your budget information?'):
            _, _, out = turn(body)
            reply = out['reply']
            assert 'B-SAMPLE-001' not in reply
            assert 'registered in CA' not in reply
            assert 'Our registration details on file' not in reply


def test_door_sign_and_parking_questions_do_not_leak_legal_name(runtime):
    with runtime.context():
        _, _, sign = turn('Do you need a sign with your company name on the door?')
        assert 'Sample Tenant LLC' not in sign['reply'] and 'B-SAMPLE-001' not in sign['reply']
        assert 'company-name sign' in sign['reply'].lower()
        _, _, parking = turn('Does your company need parking?')
        assert 'Sample Tenant LLC' not in parking['reply'] and 'B-SAMPLE-001' not in parking['reply']
        assert 'parking' in parking['reply'].lower()


def test_explicit_registration_questions_still_use_bound_company(runtime):
    with runtime.context():
        _, _, out = turn('Are you an LLC?')
        assert 'Sample Tenant LLC' in out['reply'] and 'B-SAMPLE-001' in out['reply']
        _, _, out = turn('What is your company registration number and date of formation?')
        assert 'B-SAMPLE-001' in out['reply']


def test_landlord_phone_question_is_not_answered_as_our_callback(runtime):
    with runtime.context():
        _, _, out = turn("What is the landlord's phone number?")
        assert 'arrange a call' not in out['reply']
        assert 'follow up to' not in out['reply']


@pytest.mark.parametrize('question', [
    'Where in San Diego?', 'Where do you want to be?', 'What part of San Diego?',
    'Are you looking in San Diego?', 'Would you like an office in Yuma, AZ?',
])
def test_location_question_variants_answer_unrestricted_search_area(runtime, question):
    with runtime.context():
        _, _, out = turn(question, preferences={'search_area': '不限城市', 'office_size': '面积不限'})
        assert 'do not restrict the city' in out['reply']


@pytest.mark.parametrize('question,expected', [
    ('Does the rent include NNN?', ('NNN', 'CAM', '5,000')),
    ('Are CAM charges included in the $5,000?', ('CAM', '5,000')),
    ('What are the operating expenses?', ('NNN', 'CAM')),
    ('Do you need the space for an office or a warehouse?', ('warehouse',)),
    ('Is parking included?', ('parking',)),
    ('How many offices do you need?', ('office', 'reception')),
    ('Do you need a reception area?', ('reception',)),
    ('When would you like to move in?', ('move-in',)),
    ('Can we schedule a visit?', ('visit',)),
    ('Can we tour it this week?', ('visit',)),
    ('Would you like to see it?', ('visit',)),
    ('Would you like a walkthrough?', ('visit',)),
    ('Are you open to a 12-month lease?', ('flexible on lease length',)),
    ('Would a one-year lease work?', ('flexible on lease length',)),
    ('Is a 3-year term ok?', ('flexible on lease length',)),
    ('Is the office still available?', ('still',)),
    ('Are you still looking for space?', ('still',)),
    ('Are you still in the market?', ('still',)),
    ('What does your company do?', ('amazon',)),
    ('What industry are you in?', ('amazon',)),
    ('Are you an LLC?', ('LLC',)),
])
def test_common_real_estate_questions_are_answered(question, expected):
    state = {'style_id': 'standard', 'facts': {}, 'intent': 'business', 'questions': [question],
             'reply_preferences': PREFERENCES}
    body = reply_for(state, {'status': 'collecting', 'next_fields': ['monthly_rent']})
    for word in expected:
        assert word.lower() in body.lower(), (question, body)
    assert find_ai_phrases(body) == []


def test_new_policy_answers_are_cliche_free_in_every_style():
    questions = [
        'Does the rent include NNN?', 'Are CAM charges included in the $5,000?',
        'Do you need the space for an office or a warehouse?', 'Is parking included?',
        'How many offices do you need?', 'Do you need a reception area?',
        'When would you like to move in?', 'Can we schedule a visit?',
        'Are you open to a 12-month lease?', 'Is the office still available?',
        'Where in San Diego?', 'What part of San Diego?',
    ]
    for style_id in canonical_style_ids():
        for question in questions:
            state = {'style_id': style_id, 'facts': {}, 'intent': 'business',
                     'questions': [question], 'reply_preferences': PREFERENCES}
            body = reply_for(state, {'status': 'collecting', 'next_fields': ['monthly_rent']})
            assert find_ai_phrases(body) == [], (style_id, question, body)
            assert '\n- ' not in body


@pytest.mark.parametrize('text', [
    'No problem, we have office space available.',
    'No worries, the office is available and ready to show.',
    'Our minimum lease term is 12 months.',
    'The minimum is a one-year lease.',
    'There is no parking available.',
])
def test_normal_sentences_are_not_misread_as_no_current_options(text):
    assert not no_current_options(text)


def test_friendly_reply_or_minimum_lease_still_answers_budget_question(runtime):
    with runtime.context():
        for body in ('No problem, we have office space available. What is your budget?',
                     'Our minimum lease term is 12 months. What is your budget?'):
            _, _, out = turn(body, preferences={'search_area': '不限城市', 'office_size': '面积不限'})
            assert out['active_plan']['status'] != 'waiting_options'
            assert '5,000' in out['reply']


def test_waiting_options_still_answers_other_questions(runtime):
    with runtime.context():
        _, _, out = turn('Sorry, no office that small is available. Where are you located?',
                         preferences={'search_area': '不限城市', 'office_size': '面积不限'})
        assert out['active_plan']['status'] == 'waiting_options'
        assert 'do not restrict the city' in out['reply']


def test_not_suitable_still_answers_other_questions(runtime):
    with runtime.context():
        body = 'It is a shared office. Where are you located?'
        raw = {'intent': 'business', 'updates': [{
            'field': 'shared_office', 'value': True, 'source_id': 'current',
            'evidence': 'It is a shared office.', 'correction': False}], 'questions': []}
        _, _, out = turn(body, raw=raw, preferences={'search_area': '不限城市', 'office_size': '面积不限'})
        assert out['active_plan']['status'] == 'not_suitable'
        assert 'do not restrict the city' in out['reply']


def test_including_nnn_total_monthly_rent_is_accepted():
    assert not rent_total_uncertain('Total monthly rent is $4,800 including NNN.', 4800)
    assert not rent_total_uncertain('$4,800/month total including taxes and CAM.', 4800)
    assert not rent_total_uncertain('The all-in monthly rent is $4,800 including NNN and CAM.', 4800)
    assert rent_total_uncertain('$4,800/month plus NNN of $0.75/SF.', 4800)


def test_independent_office_with_no_shared_space_is_not_a_contradiction():
    assert not boolean_contradiction('independent_office', True,
                                     'Yes, it is an independent office with no shared space.')
    assert not boolean_contradiction('independent_water_bill', True,
                                     'Yes, separate water bill, no shared bill.')
    assert boolean_contradiction('shared_office', True,
                                 'Yes, it is an independent office with no shared space.')


def test_valid_rent_and_independent_wording_are_recorded_without_clarification(runtime):
    with runtime.context():
        body = 'Total monthly rent is USD 4,800 including NNN.'
        raw = {'intent': 'business', 'updates': [{
            'field': 'monthly_rent', 'value': {'amount': 4800, 'currency': 'USD', 'period': 'month'},
            'source_id': 'current', 'evidence': body, 'correction': False}],
            'questions': []}
        state, _, _ = turn(body, raw=raw)
        assert state['facts']['monthly_rent']['value']['amount'] == 4800
        assert not state.get('validation_issues')
        body = 'Yes, it is an independent office with no shared space.'
        raw = {'intent': 'business', 'updates': [{
            'field': 'independent_office', 'value': True, 'source_id': 'current',
            'evidence': body, 'correction': False}], 'questions': []}
        state, _, _ = turn(body, raw=raw)
        assert state['facts']['independent_office']['value'] is True
        assert not state.get('validation_issues')


def test_same_thread_replies_do_not_repeat_the_same_fixed_sentence(runtime):
    with runtime.context():
        state = {}
        replies = []
        for key, body in (
                ('m1', 'Where in San Diego? What type of business?'),
                ('m2', 'An ecommerce company would need a warehouse, right? Where in San Diego?'),
                ('m3', 'Would you like an office in Yuma, AZ? $5,000 will go very far there')):
            state, _, out = turn(body, state=state, message_key=key)
            replies.append(out['reply'])
        assert len(set(replies)) == 3
        assert all('Company-specific legal details' not in reply for reply in replies)
        location = [re.search(r'(We do not restrict the city[^.]*\.)', reply).group(1) for reply in replies]
        assert len(set(location)) == 3


def test_call_request_uses_natural_follow_up_without_inventing_a_time(runtime):
    with runtime.context():
        body = ("I'd be happy to assist. Please give me a call tomorrow to discuss. "
                'Let me know when you are available.')
        _, _, out = turn(body)
        reply = out['reply']
        assert 'request for a call has been noted' not in reply
        assert re.search(r'(arrange a call|set up a call|offering a call|follow up to)', reply, re.I)
        assert re.search(r'(a couple of times|times that (?:work|suit))', reply, re.I)
        assert not re.search(r'\b(?:tomorrow|today|tonight|monday|tuesday|wednesday|thursday|friday|at \d)\b',
                             reply, re.I)
        assert 'no phone' not in reply.casefold() and "don't have" not in reply.casefold()
        assert '+1 202 555 0100' not in reply


def test_live_guard_strips_boilerplate_and_mirrors_new_blacklist_phrases():
    cleaned, report = sanitize_live_reply(
        'Hello,\n\nThanks for reaching out. Could you share the rent?')
    assert 'thanks for reaching out' not in cleaned.lower()
    assert report['hits'] and 'thanks for reaching out' in report['hits']
    assert 'Could you share the rent?' in cleaned
    for phrase in ('your request for a call has been noted', 'keep an eye out for our call',
                   'for preferences we have not yet confirmed',
                   'we have not supplied the exact business activity yet'):
        assert phrase in AI_BOILERPLATE_PHRASES
        assert phrase in CUSTOMER_WRITING_RULES.casefold()
    assert find_ai_phrases('Hello,\n\nYour request for a call has been noted. Could you share the rent?') == [
        'your request for a call has been noted']


def test_run_turn_live_reply_is_guarded_and_answers_location(tmp_path, monkeypatch):
    app = create_app({'TESTING': True, 'DATABASE': str(tmp_path / 'live.sqlite3'),
                      'RENTAL_AUTONOMOUS_ENABLED': True, 'RENTAL_WORKFLOW': 'application',
                      'RENTAL_REQUIRE_COMMERCIAL_ADDRESS': False, 'LLM_API_KEY': 'offline',
                      'LLM_RETRIES': 0})
    with app.context():
        db = get_db()
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) "
                   "VALUES('test','us@example.com','smtp.invalid',587,'starttls','test','unused')")
        db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,subject,question,status) "
                   "VALUES(1,'m1','thread-1','agent@example.com','Rental inquiry','Where in San Diego?','received')")
        db.execute("INSERT INTO settings(key,value) VALUES('rental_company_fields',?)",
                   (json.dumps({'tenant_contact_name': 'Alex Morgan'}),))
        db.execute("INSERT INTO settings(key,value) VALUES('rental_conversation_preferences',?)",
                   (json.dumps({'search_area': '不限城市', 'office_size': '面积不限'}, ensure_ascii=False),))
        db.commit()
        monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',
                            lambda self, messages: {'intent': 'business', 'updates': [], 'questions': []})
        result = run_turn(app, db, 'mail:1:thread-1', 'm1', 'P1', 'Where in San Diego?', [])
        assert 'do not restrict the city' in result['reply']
        assert find_ai_phrases(result['reply']) == []
        assert result['reply'].rstrip().endswith('Best regards,\nAlex Morgan')
