"""Budget boundaries and wording preservation with simulated model responses."""
import json
import socket
from unittest.mock import Mock

import pytest

from email_system import create_app
from email_system.db import get_db
from email_system.rentflow_agent.assistant import create_assistant_graph
from email_system.rentflow_agent.rent_budget import assess_quote, enforce_budget
from email_system.rentflow_agent.prompt_guard import guard_reply
from email_system.rentflow_agent.service import run_turn, opening_for_mail
from email_system.rentflow_agent.styles import STYLES


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError('Real network prohibited')
    monkeypatch.setattr(socket.socket, 'connect', blocked)


@pytest.mark.parametrize('value,text,expected', [
    (4999.99, 'USD 4,999.99 per month', 'acceptable'),
    (5000, '$5,000 per month', 'over_budget'),
    (5000.01, 'US$5,000.01 monthly', 'over_budget'),
    (9500, 'USD 9500 monthly', 'over_budget'),
    (2.70, '$2.70/PSF MG', 'unclear'),
    (4500, 'EUR 4500 per month', 'unclear'),
    (4500, 'CAD $4500 per month', 'unclear'),
    (4500, 'USD 4500 per year', 'unclear'),
    (4500, '4500', 'unclear'),
    (4500, 'USD 4500', 'unclear'),
    (4500, '$4500 to $6000 monthly', 'unclear'),
    (4500, 'starting from $4500 monthly', 'unclear'),
    (4500, '$5500 per month', 'unclear'),
])
def test_quote_boundaries(value, text, expected):
    assert assess_quote(value, text) == expected


def test_bare_number_requires_explicit_prior_context():
    context = [{'speaker': 'assistant', 'text': 'What is the total monthly rent in USD?'}]
    assert assess_quote(4200, '4200', context) == 'acceptable'
    assert assess_quote(5000, '5000', context) == 'over_budget'


@pytest.mark.parametrize('price,expected', [(4999.99, 'completed'), (5000, 'in_progress'), (9000, 'in_progress')])
def test_model_cannot_complete_over_budget_quote(price, expected):
    text = f'USD {price} per month'
    model = Mock()
    model.complete.return_value = {
        'reply': 'Hello, we accept your rent. Can you send the payment link?',
        'audience': 'customer', 'action': 'ask', 'confidence': 1, 'reason': 'simulation',
        'updates': [{'item': 'quote', 'status': 'completed', 'value': price,
                     'evidence': text, 'correction': False}],
    }
    state = create_assistant_graph(model).invoke({
        'property_id': 'test', 'speaker': 'customer', 'incoming_message': text})
    assert state['statuses']['quote'] == expected
    if price >= 5000:
        assert 'we accept' not in state['last_reply'].lower()
        assert 'below US$5,000' in state['last_reply']


def test_final_budget_gate_handles_model_ignoring_new_price_and_legacy_completed_state():
    state = {'facts': {'quote': 4200}, 'statuses': {'quote': 'completed'},
             'last_action': 'ask', 'history': [
                 {'speaker': 'customer', 'text': '$4200 per month'},
                 {'speaker': 'assistant', 'text': 'Could you confirm the current rent?'},
                 {'speaker': 'customer', 'text': 'The monthly rent is now USD 6000.'},
                 {'speaker': 'assistant', 'text': 'We accept, please send the payment link.'}]}
    result = enforce_budget({'action': 'send_email', 'finance_pending': True,
                             'reply': state['history'][-1]['text']}, state,
                            'The monthly rent is now USD 6000.')
    assert result['finance_pending'] is False
    assert result['statuses']['quote'] == 'in_progress'
    assert 'we accept' not in result['reply'].lower()


@pytest.mark.parametrize('candidate', [
    'Hello, We can pay $270 per month. Could you confirm availability?',
    'Hello, We can pay $2.70 per month and $100 extra. Could you confirm availability?',
    'Hello, We can pay $2.70 per month. Could you send the contract?',
    'Hello, We cannot pay $2.70 per month. Could you confirm availability?',
])
def test_guard_rejects_changed_amount_new_fact_question_or_negation(candidate):
    draft = ('Hello,\n\nI hope this helps. We can pay $2.70 per month. '
             'Could you confirm availability?')
    model = Mock()
    model.complete.return_value = {'reply': candidate}
    text, report = guard_reply(model, draft, 'Details?', {}, 'standard')
    assert not report['rewritten']
    assert '$2.70 per month' in text
    assert 'Could you confirm availability?' in text
    assert '$270' not in text and '$100' not in text
    assert 'cannot' not in text


def test_guard_handles_formatted_phone_without_raising():
    model = Mock()
    model.complete.side_effect = RuntimeError('offline')
    draft = 'Hello,\n\nI hope this helps. Please call +1.408.221.1735.'
    text, _ = guard_reply(model, draft, 'Who can we call?', {})
    assert '+1.408.221.1735' in text


def test_stop_request_never_turns_into_budget_negotiation():
    state = {'facts': {'quote': 9500}, 'history': [], 'last_action': 'courtesy'}
    result = enforce_budget({'reply': 'We accept your request to stop.', 'finance_pending': False},
                            state, 'Do not contact me again.')
    assert 'not contact' in result['reply']
    assert '?' not in result['reply'] and not result['finance_pending']


def test_model_cannot_accept_new_foreign_or_unit_price_using_previous_usd_quote():
    for content in ['Monthly rent is EUR 4500.', 'USD 2.70/PSF MG', '6000']:
        state = {'facts': {'quote': 4200}, 'statuses': {'quote': 'completed'},
                 'last_action': 'ask', 'history': [
                     {'speaker': 'customer', 'text': 'USD 4200 per month'},
                     {'speaker': 'assistant', 'text': 'What is the total monthly rent in USD?'},
                     {'speaker': 'customer', 'text': content},
                     {'speaker': 'assistant', 'text': 'We accept your quote.'}]}
        result = enforce_budget({'action': 'send_email', 'reply': 'We accept your quote.'}, state, content)
        assert 'accept' not in result['reply']
        assert state['statuses']['quote'] == 'in_progress'


def test_guard_rejects_url_path_changes():
    draft = 'Hello,\n\nI hope this helps. Please use https://example.test/AbC?'
    model = Mock()
    model.complete.return_value = {'reply': 'Hello,\n\nPlease use https://example.test/abc?'}
    reply, report = guard_reply(model, draft, '', {})
    assert not report['rewritten']
    assert 'https://example.test/AbC?' in reply


def test_all_opening_styles_keep_budget_as_limit_and_no_invented_background():
    for style in STYLES:
        _, body = opening_for_mail({'personalize_opening': True, 'style_id': style['id'],
                                    'email': 'test@example.com', 'records': [{'address': '10 Main St'}]})
        assert '$5,000 USD' in body and 'below' in body
        assert 'can commit' not in body and 'near our staff' not in body and 'long term' not in body


def test_simulated_turn_is_idempotent_without_finance_when_quote_is_too_high(tmp_path, monkeypatch):
    app = create_app({'TESTING': True, 'START_WORKER': False, 'DATABASE_URL': '',
                      'DATABASE': str(tmp_path / 'budget.sqlite3'), 'LLM_API_KEY': 'simulation'})
    model = Mock(return_value={
        'reply': 'We accept your rent. Please send the payment link.', 'action': 'ask',
        'audience': 'customer', 'updates': [{
            'item': 'quote', 'value': 7000, 'status': 'completed',
            'evidence': 'USD 7000 per month', 'correction': False}],
        'confidence': 1, 'reason': 'simulation'})
    monkeypatch.setattr('email_system.rentflow_agent.llm_client.OpenAICompatibleClient.complete', model)
    with app.context():
        db = get_db()
        first = run_turn(app, db, 'budget-case', 'inbound-1', 'p', 'USD 7000 per month', [], True)
        count = model.call_count
        again = run_turn(app, db, 'budget-case', 'inbound-1', 'p', 'USD 7000 per month', [], True)
        assert first == again and model.call_count == count
        assert first['statuses']['quote'] == 'in_progress'
        assert first['finance_pending'] is False
        assert db.execute('SELECT COUNT(*) FROM rentflow_finance_cases').fetchone()[0] == 0
        assert db.execute('SELECT COUNT(*) FROM mail_jobs').fetchone()[0] == 0
        stored = json.loads(db.execute('SELECT state_json FROM rentflow_turns').fetchone()[0])
        assert stored['facts']['quote'] == 7000
