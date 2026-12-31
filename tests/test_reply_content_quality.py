"""Regression tests for reply-content quality fixes (desensitized synthetic data)."""
import json
import re
from unittest.mock import Mock

import pytest

from email_system import auto_reply, create_app
from email_system.db import get_db
from email_system.mail_content import no_current_options
from email_system.rental_application import run_turn
from email_system.rental_dialogue import process_turn
from email_system.rental_requirements import VERSION, plan


PREFERENCES = {
    'search_area': '不限城市；满足其余租赁条件即可',
    'office_size': '面积不限；需要独立办公环境并满足预算及其他条件',
    'tenant_legal_name': 'Sample Tenant LLC',
    'tenant_business_activity': 'Software consulting',
    'company_profile': {'legal_name': 'Sample Tenant LLC', 'business_activity': 'Software consulting',
                        'website': 'https://tenant.sample.invalid', 'phone': '+1 202 555 0100'},
}


@pytest.fixture
def runtime():
    return create_app({'TESTING': True, 'RENTAL_AUTONOMOUS_ENABLED': True,
                       'RENTAL_WORKFLOW': 'application', 'RENTAL_REQUIRE_COMMERCIAL_ADDRESS': False,
                       'RENTAL_PROGRESSIVE_DISCOVERY': True})


def turn(body, raw=None, preferences=None, state=None):
    raw = raw if raw is not None else {'intent': 'business', 'updates': [], 'questions': []}
    return process_turn(state or {}, raw, {'current': body}, 'm1', 'office',
                        preferences=PREFERENCES if preferences is None else preferences)


def test_phone_request_keeps_property_quotes_questions_and_never_promises_call(runtime):
    with runtime.context():
        body = ('Hi,\n\nWhat type of use do you have? We represent Example Plaza, 100 Sample Road.\n\n'
                'Available:\nSuite S-1 - 2,100 SF\nSuite S-2 - 850 SF\n\n'
                'Asking $1.75/SF/month + nets $0.72.\n\nPlease call me to discuss further.')
        quote = ('Available:\nSuite S-1 - 2,100 SF\nSuite S-2 - 850 SF\n\n'
                 'Asking $1.75/SF/month + nets $0.72.')
        raw = {'intent': 'human', 'updates': [], 'questions': ['What type of use do you have?'],
               'quotes': [{'reference': 'Example Plaza', 'source_id': 'current', 'evidence': quote,
                           'base_rate': 1.75, 'base_basis': 'sf_month', 'nnn_rate': 0.72,
                           'suites': [{'label': 'S-1', 'area_sf': 2100}, {'label': 'S-2', 'area_sf': 850}]}]}
        state, _, out = turn(body, raw)
        reply = out['reply']
        assert state['intent'] == 'business'
        assert 'Software consulting' in reply
        assert 'request for a call has been noted' not in reply
        assert re.search(r"(arrange a call|set up a call|offering a call|follow up to (?:confirm|arrange|set up))", reply, re.I)
        assert re.search(r"(a couple of times|times that (?:work|suit)|follow up to (?:confirm|arrange|set up))", reply, re.I)
        assert "don't have" not in reply.casefold() and 'no phone' not in reply.casefold()
        assert 'Example Plaza' in reply and 'S-2' in reply and '1,487.50' in reply
        assert len(state['quotes'][0]['suites']) == 2
        assert 'monthly_rent' not in state['facts']


def test_contact_name_request_is_not_treated_as_a_call_request(runtime):
    with runtime.context():
        body = ('Yes that is fine and a complete separate commercial space with your own utilities.\n\n'
                'Please provide a contact name and number to discuss further,')
        raw = {'intent': 'business', 'updates': [
            {'field': 'independent_office', 'value': True, 'source_id': 'current',
             'evidence': 'a complete separate commercial space', 'correction': False},
            {'field': 'shared_office', 'value': False, 'source_id': 'current',
             'evidence': 'a complete separate commercial space', 'correction': False}],
            'questions': ['Please provide a contact name and number to discuss further,']}
        state, _, out = turn(body, raw)
        reply = out['reply']
        assert 'request for a call has been noted' not in reply
        assert 'named contact person' in reply and 'pending confirmation' in reply
        # No public phone number is shared; the sender is told we will follow up to arrange a call.
        assert '+1 202 555 0100' not in reply
        assert re.search(r"(arrange a call|set up a call|follow up to (?:confirm|arrange|set up))", reply, re.I)
        assert "don't have" not in reply.casefold() and 'no phone' not in reply.casefold()
        assert 'Thank you for confirming the space is a separate, independent office.' in reply
        assert state['facts']['independent_office']['value'] is True
        # "own utilities" is not a separate water/electricity bill confirmation.
        assert 'independent_water_bill' not in state['facts']
        assert 'independent_electricity_bill' not in state['facts']


@pytest.mark.parametrize('text', [
    "I don't have any office space that small available",
    'We do not have anything that small right now',
    'That size is not available',
    'The smallest suite we have is 3,000 SF',
    'We have no offices available at present.',
])
def test_no_current_options_phrasings_become_alternative_search_not_generic_question(runtime, text):
    with runtime.context():
        assert no_current_options(text)
        _, _, out = turn(text)
        assert out['active_plan']['status'] == 'waiting_options'
        assert 'Is the property currently available' not in out['reply']
        assert 'USD 5,000' in out['reply'] and not out['stop_contact']


def test_no_options_does_not_store_rental_available_false_for_size_only_refusal(runtime):
    with runtime.context():
        text = "I don't have any office space that small available"
        raw = {'intent': 'business', 'updates': [
            {'field': 'rental_available', 'value': False, 'source_id': 'current',
             'evidence': text, 'correction': False}], 'questions': []}
        state, _, out = turn(text, raw)
        assert 'rental_available' not in state['facts']
        assert out['active_plan']['status'] == 'waiting_options'


def test_short_what_explains_purpose_instead_of_unknown_preference_template(runtime):
    with runtime.context():
        for text in ('What', 'What?', 'what do you mean?'):
            _, _, out = turn(text)
            reply = out['reply']
            assert 'independent office' in reply
            assert 'USD 5,000' in reply and 'flexible' in reply
            assert 'handles suitable offices' in reply or 'right contact' in reply
            assert 'preferences we have not yet confirmed' not in reply
            assert 'Is the property currently available' not in reply


def test_locations_of_preference_hits_location_handling(runtime):
    with runtime.context():
        body = 'Got it. Please confirm locations of preference.'
        _, _, out = turn(body, preferences={'search_area': '不限城市', 'office_size': '面积不限'})
        assert 'do not restrict the city' in out['reply']
        _, _, named = turn(body, preferences={'search_area': 'Example City', 'office_size': '面积不限'})
        assert 'Our confirmed search area is: Example City' in named['reply']
        assert 'preferences we have not yet confirmed' not in named['reply']


def test_wait_intent_requires_explicit_wait_evidence(runtime):
    with runtime.context():
        state, _, out = turn("Why not? That's not normal", {'intent': 'wait', 'updates': [], 'questions': []})
        assert state['intent'] == 'business'
        assert 'wait for' not in out['reply']
        state, _, out = turn('Please wait, I will get back to you next week.',
                             {'intent': 'wait', 'updates': [], 'questions': []})
        assert state['intent'] == 'wait'
        assert 'wait' in out['reply'].casefold()


def test_identity_precondition_answered_from_bound_profile_without_interrogating(runtime):
    with runtime.context():
        body = ('Happy to help. Before discussing available properties, can you please confirm your name, '
                'company, website, and the intended use of the space?')
        state, _, out = turn(body)
        reply = out['reply']
        assert 'Sample Tenant LLC' in reply and 'Software consulting' in reply
        assert 'https://tenant.sample.invalid' in reply
        assert 'Is the property currently available' not in reply
        assert out['active_plan']['next_fields'] == []
        # No individual contact person is configured, so it is explicitly pending.
        assert 'named contact person' in reply and 'pending confirmation' in reply
        assert 'Is the property currently available' not in reply
        # Legal representative names are never used as the enquiry contact.
        assert 'representative' not in reply.casefold()


def test_unbound_identity_uses_explicit_pending_branch_without_inventing(runtime):
    with runtime.context():
        body = 'Who are you & your company please?\nThank you'
        state, _, out = turn(body, preferences={'search_area': '不限城市', 'office_size': '面积不限'})
        reply = out['reply']
        assert 'automated' not in reply.casefold() and 'assistant' not in reply.casefold()
        assert 'for our company' in reply or 'rental enquiry' in reply
        assert 'pending confirmation' in reply and 'will not invent' in reply
        assert 'Is the property currently available' not in reply
        assert out['active_plan']['next_fields'] == []
        body = 'Unfortunately, we cannot proceed without knowing the identity of the prospective tenant and the business that would occupy the space.'
        _, _, out = turn(body, preferences={'search_area': '不限城市', 'office_size': '面积不限'})
        assert 'pending confirmation' in out['reply']
        assert 'Is the property currently available' not in out['reply']


def test_reply_order_answers_then_quotes_then_missing_question(runtime):
    with runtime.context():
        body = ('What type of use do you have? We represent Example Plaza.\n\n'
                'Available:\nSuite S-2 - 850 SF\n\nAsking $1.75/SF/month + nets $0.72.')
        quote = 'Available:\nSuite S-2 - 850 SF\n\nAsking $1.75/SF/month + nets $0.72.'
        raw = {'intent': 'business', 'updates': [], 'questions': ['What type of use do you have?'],
               'quotes': [{'reference': 'Example Plaza', 'source_id': 'current', 'evidence': quote,
                           'base_rate': 1.75, 'base_basis': 'sf_month', 'nnn_rate': 0.72,
                           'suites': [{'label': 'S-2', 'area_sf': 850}]}]}
        _, _, out = turn(body, raw)
        reply = out['reply']
        answer_at = reply.index('Software consulting')
        quote_at = reply.index('estimate only')
        ask_at = reply.index('Could you confirm whether')
        assert answer_at < quote_at < ask_at
        assert 'Is the property currently available' not in reply


def test_multi_property_psf_quotes_are_kept_per_reference_and_ask_period(runtime):
    with runtime.context():
        body = ('Plano is $21.00/psf + Electric\nRichardson is $18.50/psf + Electric\n'
                'Lewisville is $21.00/psf + Electric.')
        raw = {'intent': 'business', 'updates': [], 'questions': [], 'quotes': [
            {'reference': 'Plano', 'source_id': 'current', 'evidence': 'Plano is $21.00/psf + Electric',
             'base_rate': 21, 'base_basis': 'sf_month'},
            {'reference': 'Richardson', 'source_id': 'current', 'evidence': 'Richardson is $18.50/psf + Electric',
             'base_rate': 18.5, 'base_basis': 'sf_year'},
            {'reference': 'Lewisville', 'source_id': 'current', 'evidence': 'Lewisville is $21.00/psf + Electric',
             'base_rate': 21, 'base_basis': 'unknown'}]}
        state, _, out = turn(body, raw)
        assert [q['reference'] for q in state['quotes']] == ['Plano', 'Richardson', 'Lewisville']
        # A bare /psf rate must not be treated as a confirmed monthly or annual period.
        assert [q['base_basis'] for q in state['quotes']] == ['unknown', 'unknown', 'unknown']
        assert 'monthly_rent' not in state['facts']
        assert 'monthly_rent' in out['active_plan']['missing']
        for reference in ('Plano', 'Richardson', 'Lewisville'):
            assert reference in out['reply']
        assert 'per square foot per year or per month' in out['reply']
        assert 'total monthly rent' in out['reply']


def test_rate_plus_area_estimate_is_labelled_and_never_drives_hard_budget(runtime):
    with runtime.context():
        body = ('We represent Example Plaza.\n\nAvailable:\nSuite S-1 - 2,100 SF\nSuite S-2 - 850 SF\n\n'
                'Asking $1.75/SF/month + nets $0.72.')
        quote = 'Available:\nSuite S-1 - 2,100 SF\nSuite S-2 - 850 SF\n\nAsking $1.75/SF/month + nets $0.72.'
        raw = {'intent': 'business', 'updates': [], 'questions': [],
               'quotes': [{'reference': 'Example Plaza', 'source_id': 'current', 'evidence': quote,
                           'base_rate': 1.75, 'base_basis': 'sf_month', 'nnn_rate': 0.72,
                           'suites': [{'label': 'S-1', 'area_sf': 2100}, {'label': 'S-2', 'area_sf': 850}]}]}
        state, _, out = turn(body, raw)
        reply = out['reply']
        # S-2: 850*1.75=1487.50 base, 850*0.72=612.00 NNN, total 2099.50
        assert '1,487.50' in reply and '612.00' in reply and '2,099.50' in reply
        assert 'estimate only' in reply and 'assuming the NNN charge' in reply
        assert 'S-2 would be within our USD 5,000 monthly budget' in reply
        assert 'S-1 would be above it' in reply
        assert 'monthly_rent' not in state['facts']
        assert plan(state)['status'] == 'collecting' and 'monthly_rent' in plan(state)['missing']


def test_only_confirmed_total_monthly_rent_satisfies_budget(runtime):
    with runtime.context():
        body = 'The total monthly rent for the whole suite is USD 4,800 per month.'
        raw = {'intent': 'business', 'updates': [
            {'field': 'monthly_rent', 'value': {'amount': 4800, 'currency': 'USD', 'period': 'month'},
             'source_id': 'current', 'evidence': 'USD 4,800 per month', 'correction': False}], 'questions': []}
        state, _, _ = turn(body, raw)
        assert state['facts']['monthly_rent']['value'] == {'amount': 4800, 'currency': 'USD', 'period': 'month'}
        assert 'monthly_rent' not in plan(state)['missing']


def test_attachment_sourced_offices_and_listing_quotes_are_scoped_per_property(runtime):
    with runtime.context():
        a0 = '1010 Sample Road, Richardson. Available 1,324 - 41,185 SF. Base rent $18.50/SF/year.'
        a1 = '555 Example Drive, Plano. 130 - 4,807 SF. Executive suites and coworking.'
        a2 = '401 Test Corporate Drive, Lewisville. Suite 225 = 4,960 SF. Suite 246 = 3,757 SF.'
        sources = {'current': 'See attached.', 'attachment_0': a0, 'attachment_1': a1, 'attachment_2': a2}
        raw = {'intent': 'business', 'updates': [], 'questions': [], 'offices': [
            {'reference': '1010 Sample Road', 'source_id': 'attachment_0', 'evidence': a0,
             'extraction': {'intent': 'business', 'updates': [], 'questions': [], 'quotes': [
                 {'reference': '1010 Sample Road', 'source_id': 'attachment_0', 'evidence': a0,
                  'base_rate': 18.5, 'base_basis': 'sf_year'}]}},
            {'reference': '555 Example Drive', 'source_id': 'attachment_1', 'evidence': a1,
             'extraction': {'intent': 'business', 'updates': [], 'questions': [], 'quotes': [
                 {'reference': '555 Example Drive', 'source_id': 'attachment_1', 'evidence': a1,
                  'area_range': '130 - 4,807 SF'}]}},
            {'reference': '401 Test Corporate Drive', 'source_id': 'attachment_2', 'evidence': a2,
             'extraction': {'intent': 'business', 'updates': [], 'questions': [], 'quotes': [
                 {'reference': '401 Test Corporate Drive', 'source_id': 'attachment_2', 'evidence': a2,
                  'suites': [{'label': '225', 'area_sf': 4960}, {'label': '246', 'area_sf': 3757}]}]}},
        ]}
        state, results, out = process_turn({}, raw, sources, 'm-att', 'office', preferences=PREFERENCES)
        assert not out.get('scope_ambiguous') and len(results) == 3
        reply = out['reply']
        for text in ('1010 Sample Road', '555 Example Drive', '401 Test Corporate Drive',
                     '4,960 SF', '3,757 SF', '130 - 4,807 SF'):
            assert text in reply
        assert 'currently available' in reply and 'total monthly rent' in reply
        assert 'Is the property currently available to rent?' not in reply
        assert 'monthly_rent' not in state['facts']
        assert {office['reference'] for office in state['office_contexts'].values()} >= {
            '1010 Sample Road', '555 Example Drive', '401 Test Corporate Drive'}


def test_delivery_unknown_history_is_context_but_not_delivered(tmp_path, monkeypatch):
    app = create_app({'TESTING': True, 'DATABASE': str(tmp_path / 'history.sqlite3'),
                      'RENTAL_WORKFLOW': 'application', 'LLM_API_KEY': 'offline', 'LLM_RETRIES': 0})
    with app.context():
        db = get_db()
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('test','us@example.com','smtp.invalid',587,'starttls','test','unused')")
        db.execute("INSERT INTO auto_reply_threads(account_id,thread_key,state) VALUES(1,'thread-1','waiting_customer')")
        for message, status, question, reply in [
                ('m1', 'replied', 'First question', 'First delivered reply'),
                ('m2', 'uncertain', 'Second question', 'Uncertain reply'),
                ('m3', 'uncertain', 'Third question', 'Another uncertain reply')]:
            db.execute("""INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,subject,question,reply_body,status)
                VALUES(1,?,'thread-1','agent@example.com','Re: Rental',?,?,?)""", (message, question, reply, status))
        db.commit()
        captured = {}
        monkeypatch.setattr(auto_reply, 'run_turn', lambda *args, **kwargs: captured.setdefault('args', args) and {})
        auto_reply._rentflow_reply(app, db, 1, 'thread-1', 'm4', 'All yes')
        history = captured['args'][6]
        assistant = [item for item in history if item['speaker'] == 'assistant']
        assert [item['text'] for item in assistant] == [
            'First delivered reply', 'Uncertain reply', 'Another uncertain reply']
        assert [item['delivered'] for item in assistant] == [True, False, False]


def test_uncertain_prior_reply_never_becomes_previous_question_for_targeting(tmp_path, monkeypatch):
    app = create_app({'TESTING': True, 'DATABASE': str(tmp_path / 'prev.sqlite3'),
                      'RENTAL_WORKFLOW': 'application', 'LLM_API_KEY': 'offline', 'LLM_RETRIES': 0})
    with app.context():
        db = get_db()
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('test','us@example.com','smtp.invalid',587,'starttls','test','unused')")
        for n in (1, 2):
            db.execute("INSERT INTO auto_reply_threads(account_id,thread_key,state) VALUES(1,?,'waiting_customer')", (f'thread-{n}',))
            db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,status) VALUES(1,? ,?,'agent@example.com','received')", (f'm{n}', f'thread-{n}'))
        db.commit()
        seen = []
        def complete(self, messages):
            seen.append(json.loads(messages[1]['content']))
            return {'intent': 'business', 'updates': [], 'questions': []}
        monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete', complete)
        run_turn(app, db, 'mail:1:thread-1', 'm1', 'P1', 'All yes',
                 [{'speaker': 'assistant', 'text': 'Is the office available?', 'delivered': False}])
        run_turn(app, db, 'mail:1:thread-2', 'm2', 'P1', 'All yes',
                 [{'speaker': 'assistant', 'text': 'Is the office available?', 'delivered': True}])
        assert seen[0]['previous_question'] == ''
        assert seen[0]['prior_assistant_messages'][-1]['delivered'] is False
        assert seen[1]['previous_question'] == 'Is the office available?'
        assert seen[1]['prior_assistant_messages'][-1]['delivered'] is True


def test_aggregate_all_yes_cannot_confirm_multiple_conditions(runtime):
    with runtime.context():
        body = 'All yes...can you tell me what type of business you are conducting?'
        raw = {'intent': 'business', 'updates': [
            {'field': 'rental_available', 'value': True, 'source_id': 'current',
             'evidence': 'All yes', 'correction': False},
            {'field': 'independent_office', 'value': True, 'source_id': 'current',
             'evidence': 'All yes', 'correction': False}], 'questions': []}
        state, _, out = turn(body, raw)
        assert 'rental_available' not in state['facts'] and 'independent_office' not in state['facts']
        assert state.get('validation_issues')
        assert 'Software consulting' in out['reply']
        assert 'Is the property currently available' not in out['reply']


def test_business_activity_is_rendered_as_natural_english_amazon_marketplace(runtime):
    with runtime.context():
        for raw_value in ('亚马逊平台电商', '未登记', 'Cross-border e-commerce', ''):
            preferences = {'company_profile': {'legal_name': 'Sample Tenant LLC',
                                               'business_activity': raw_value}}
            state, _, out = turn('What type of business do you have?', preferences=preferences)
            reply = out['reply']
            assert re.search(r'amazon', reply, re.I)
            assert re.search(r'e-commerce|sell on amazon', reply, re.I)
            assert '未登记' not in reply and '亚马逊平台电商' not in reply
            assert 'Our business activity is' not in reply
        # Wording varies by style instead of repeating one fixed template.
        from email_system.rental_business import business_sentence, callback_sentence
        business = {business_sentence('亚马逊平台电商', style) for style in
                    ('standard', 'formal', 'friendly', 'casual_short', 'concise')}
        assert len(business) > 1
        calls = {callback_sentence(style) for style in
                 ('standard', 'formal', 'friendly', 'casual_short', 'concise')}
        assert len(calls) > 1
        for sentence in calls:
            assert not re.search(r"don't have|do not have|no phone|no direct phone|phone line", sentence, re.I)
            assert not re.search(r'\b(?:tomorrow|today|tonight|monday|tuesday|wednesday|thursday|friday|at \d)', sentence, re.I)


def test_contact_phone_question_never_exposes_number_and_promises_follow_up(runtime):
    preferences = {'company_profile': {'legal_name': 'Sample Tenant LLC',
                                       'business_activity': '亚马逊平台电商',
                                       'phone': '+1 202 555 0100'}}
    with runtime.context():
        for style in ('standard', 'formal', 'friendly', 'casual_short'):
            state, _, out = turn('Can you share your contact number or phone number?',
                                 preferences=preferences, state={'style_id': style})
            reply = out['reply']
            assert '+1 202 555 0100' not in reply and '202 555' not in reply
            assert re.search(r"(arrange a call|set up a call|follow up to (?:confirm|arrange|set up))", reply, re.I)
            assert re.search(r"(a couple of times|times that (?:work|suit)|follow up to (?:confirm|arrange|set up))", reply, re.I)
            assert not re.search(r"don't have|do not have|no phone|no direct phone|phone line|cannot schedule", reply, re.I)
            assert 'named contact person' not in reply


def test_company_library_answers_use_amazon_business_and_callback_for_phone():
    from email_system.company_library import company_answers, conversational_fields
    profile = {'legal_name': 'Sample Tenant LLC', 'business_activity': '未登记',
               'phone': '+1 202 555 0100', 'email': 'hello@tenant.sample.invalid'}
    fields = conversational_fields(profile)
    assert 'phone' not in fields
    preferences = {'company_profile': fields}
    business = company_answers(preferences, 'What is your business activity?')
    assert business and all('未登记' not in item for item in business)
    assert any(re.search(r'amazon', item, re.I) for item in business)
    phone = company_answers(preferences, 'What is your phone number?')
    assert phone and all('202 555 0100' not in item for item in phone)
    assert any(re.search(r"(arrange a call|set up a call|follow up to (?:confirm|arrange|set up))", item, re.I) for item in phone)


def test_identity_pending_precedes_quote_and_only_asks_one_or_two_missing_items(runtime):
    with runtime.context():
        body = ('Who are you, what type of business do you have, and who is your contact person? We represent Example Plaza.\n\n'
                'Available:\nSuite S-2 - 850 SF\n\nAsking $1.75/SF/month + nets $0.72.')
        quote = 'Available:\nSuite S-2 - 850 SF\n\nAsking $1.75/SF/month + nets $0.72.'
        raw = {'intent': 'business', 'updates': [], 'questions': ['Who are you, what type of business do you have, and who is your contact person?'],
               'quotes': [{'reference': 'Example Plaza', 'source_id': 'current', 'evidence': quote,
                           'base_rate': 1.75, 'base_basis': 'sf_month', 'nnn_rate': 0.72,
                           'suites': [{'label': 'S-2', 'area_sf': 850}]}]}
        state, _, out = turn(body, raw, preferences={'search_area': '不限城市', 'office_size': '面积不限'})
        reply = out['reply']
        assert reply.index('pending confirmation') < reply.index('estimate only')
        assert 'S-2' in reply and '1,487.50' in reply
        assert len(out['active_plan']['next_fields']) <= 2


def test_unified_contact_name_answers_instead_of_pending_and_signs(runtime):
    preferences = {'tenant_contact_name': 'Alex Morgan',
                   'company_profile': {'legal_name': 'Sample Tenant LLC',
                                       'business_activity': '亚马逊平台电商'}}
    with runtime.context():
        state, _, out = turn('Who is your contact person?', preferences=preferences)
        reply = out['reply']
        assert 'Alex Morgan' in reply
        assert 'pending confirmation' not in reply and 'named contact person' not in reply
        assert 'representative' not in reply.casefold()
    from email_system.rental_business import with_signature
    signed = with_signature('Hello,\n\nThanks for the details.', 'Alex Morgan')
    assert signed.endswith('Best regards,\nAlex Morgan')
    assert with_signature(signed, 'Alex Morgan') == signed


def test_global_contact_name_preference_and_run_turn_signature(tmp_path, monkeypatch):
    app = create_app({'TESTING': True, 'DATABASE': str(tmp_path / 'contact.sqlite3'),
                      'RENTAL_AUTONOMOUS_ENABLED': True, 'RENTAL_WORKFLOW': 'application',
                      'RENTAL_REQUIRE_COMMERCIAL_ADDRESS': False, 'LLM_API_KEY': 'offline', 'LLM_RETRIES': 0})
    with app.context():
        db = get_db()
        db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES('test','us@example.com','smtp.invalid',587,'starttls','test','unused')")
        db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,subject,question,status) VALUES(1,'m1','thread-1','agent@example.com','Rental inquiry','Who is your contact person?','received')")
        db.execute("INSERT INTO settings(key,value) VALUES('rental_company_fields',?)",
                   (json.dumps({'tenant_contact_name': 'Alex Morgan'}),))
        db.commit()
        from email_system.rental_preferences import reply_preferences
        prefs = reply_preferences(db, 'mail:1:thread-1', pin=True)
        assert prefs['tenant_contact_name'] == 'Alex Morgan'
        monkeypatch.setattr('email_system.rental_application.OpenAICompatibleClient.complete',
                            lambda self, messages: {'intent': 'business', 'updates': [], 'questions': []})
        result = run_turn(app, db, 'mail:1:thread-1', 'm1', 'P1', 'Who is your contact person?', [])
        assert 'Alex Morgan' in result['reply']
        assert result['reply'].rstrip().endswith('Best regards,\nAlex Morgan')
