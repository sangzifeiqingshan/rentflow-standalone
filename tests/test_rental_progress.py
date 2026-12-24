"""Rental follow-up planning and complete simulated turns, with network blocked."""

import json
import socket
from unittest.mock import Mock

import pytest

from email_system import create_app
from email_system.db import get_db
from email_system.rentflow_agent.progress import progress_context, ensure_rental_followup
from email_system.rentflow_agent.service import run_turn


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError('Real mail and network forbidden')
    monkeypatch.setattr(socket.socket, 'connect', blocked)


@pytest.mark.parametrize(('statuses', 'facts', 'expected'), [
    ({}, {}, 'quote'),
    ({'quote': 'completed'}, {}, 'rental'),
    ({'quote': 'completed', 'rental': 'in_progress'}, {'rental': False}, 'guarantee'),
    ({'quote': 'completed', 'rental': 'in_progress', 'guarantee': 'completed'}, {'rental': False}, 'rental'),
    ({'quote': 'completed', 'rental': 'completed'}, {}, 'bills'),
    ({'quote': 'completed', 'rental': 'completed', 'bills': 'completed'}, {}, 'video'),
    ({'quote': 'completed', 'rental': 'completed', 'tip_video': 'in_progress'}, {}, 'tip_video'),
    ({'quote': 'completed', 'rental': 'completed', 'bills': 'completed', 'video': 'completed'}, {}, 'door_sign_video'),
    ({'quote': 'completed', 'rental': 'completed', 'bills': 'completed', 'video': 'completed', 'door_sign_video': 'completed'}, {}, 'payment'),
    ({'quote': 'completed', 'rental': 'completed', 'bills': 'blocked'}, {}, None),
])
def test_prerequisites_and_completed_items(statuses, facts, expected):
    assert progress_context(statuses, facts)['next_item'] == expected


@pytest.mark.parametrize('content', ['Please wait while I check.', 'I will get back to you.',
                                     'Do not contact me again.', 'The office is no longer available.'])
def test_wait_and_stop_never_trigger_extra_question(content):
    model = Mock()
    state = {'statuses': {}, 'facts': {}, 'last_action': 'ask', 'business_updates': [{'item': 'quote'}]}
    result = {'action': 'send_email', 'reply': 'Understood.'}
    assert ensure_rental_followup(model, result, state, content)['reply'] == 'Understood.'
    model.complete.assert_not_called()


def test_courtesy_clarification_and_finance_are_not_forced_to_advance():
    for action in ('courtesy', 'clarify', 'done'):
        model = Mock()
        result = ensure_rental_followup(model, {'action': 'send_email', 'reply': 'Thank you.'},
                                       {'last_action': action}, 'Thank you!')
        assert result['reply'] == 'Thank you.'
        model.complete.assert_not_called()
    model = Mock()
    ensure_rental_followup(model, {'action': 'send_email', 'reply': 'Noted.', 'finance_pending': True}, {}, 'Confirmed?')
    model.complete.assert_not_called()


def test_repair_failure_keeps_answer_and_only_marks_question_as_asked():
    model = Mock()
    model.complete.side_effect = RuntimeError('Model unavailable')
    state = {'statuses': {'quote': 'completed'}, 'facts': {'quote': 4200}, 'last_action': 'ask',
             'business_updates': [{'item': 'quote'}], 'history': [{'speaker': 'assistant', 'text': 'The rent works for us.'}]}
    result = ensure_rental_followup(model, {'action': 'send_email', 'reply': 'The rent works for us.'}, state, '$4200 monthly')
    assert result['reply'].startswith('The rent works for us.')
    assert 'willing to rent' in result['reply']
    assert state['statuses']['rental'] == 'in_progress'
    assert 'rental' not in state['facts']
    assert len(state['history']) == 1


def test_sequential_simulated_rental_turns_and_idempotence(tmp_path, monkeypatch):
    app = create_app({'TESTING': True, 'START_WORKER': False, 'DATABASE_URL': '',
                      'DATABASE': str(tmp_path / 'flow.sqlite3'), 'LLM_API_KEY': 'simulation'})
    replies = iter([
        ('quote', 4200, '$4200 per month'),
        ('rental', True, 'We are willing to rent to you.'),
        ('bills', True, 'We can provide the utility bills.'),
        ('video', True, 'We can record a video walkthrough.'),
        ('door_sign_video', True, 'We can print your company name, put it on the storefront door, and record a video.'),
    ])
    prompts = []

    def complete(messages):
        prompts.append(messages)
        if 'Revise only' in messages[0]['content']:
            data = json.loads(messages[1]['content'])
            return {'reply': data['draft'] + '\n\n' + data['rental_progress']['next_question']}
        item, value, evidence = next(replies)
        assert 'rental_progress' in str(messages)
        return {'reply': 'Hello,\n\nThank you for confirming.', 'action': 'ask', 'audience': 'customer',
                'updates': [{'item': item, 'value': value, 'status': 'completed', 'evidence': evidence, 'correction': False}],
                'confidence': 1, 'reason': 'simulation'}

    monkeypatch.setattr('email_system.rentflow_agent.llm_client.OpenAICompatibleClient.complete', Mock(side_effect=complete))
    incoming = ['$4200 per month', 'We are willing to rent to you.', 'We can provide the utility bills.',
                'We can record a video walkthrough.',
                'We can print your company name, put it on the storefront door, and record a video.']
    with app.context():
        db = get_db()
        for index, content in enumerate(incoming):
            result = run_turn(app, db, 'flow', str(index), 'p', content, [], require_reply=True)
            assert result['action'] == 'send_email'
            assert '?' in result['reply']
            if index < 4:
                assert 'rent payment link' not in result['reply']
        assert result['rental_progress']['next_item'] == 'payment'
        saved = json.loads(db.execute('SELECT state_json FROM rentflow_turns ORDER BY version DESC LIMIT 1').fetchone()['state_json'])
        assert all(saved['statuses'][item] == 'completed' for item in ('quote', 'rental', 'bills', 'video', 'door_sign_video'))
        assert saved['statuses']['payment'] == 'in_progress'
        assert 'payment' not in saved['facts']
        calls = len(prompts)
        assert run_turn(app, db, 'flow', '4', 'p', incoming[-1], [], require_reply=True) == result
        assert len(prompts) == calls
        assert db.execute('SELECT COUNT(*) AS n FROM mail_jobs').fetchone()['n'] == 0


def test_next_question_varies_by_style_and_keeps_canonical_default():
    from email_system.rentflow_agent.progress import NEXT_QUESTIONS
    assert progress_context({}, {})['next_question'] == NEXT_QUESTIONS['quote'][0]
    assert progress_context({}, {}, None)['next_question'] == NEXT_QUESTIONS['quote'][0]
    seen = {progress_context({}, {}, sample)['next_question'] for sample in (
        'standard', 'formal', 'concise', 'detailed', 'friendly', 'enthusiastic',
        'reserved', 'polite_request', 'direct_question', 'grateful', 'context_first', 'casual_short')}
    assert seen <= set(NEXT_QUESTIONS['quote'])
    assert len(seen) >= 2


def test_next_question_is_stable_for_one_style():
    from email_system.rentflow_agent.progress import NEXT_QUESTIONS
    for sample in ('standard', 'formal', 'casual_short'):
        first = progress_context({'quote': 'completed'}, {}, sample)['next_question']
        assert first == progress_context({'quote': 'completed'}, {}, sample)['next_question']
        assert first in NEXT_QUESTIONS['rental']


def test_tip_bills_and_tip_video_do_not_share_the_same_wording():
    from email_system.rentflow_agent.progress import NEXT_QUESTIONS
    assert set(NEXT_QUESTIONS['tip_bills']) != set(NEXT_QUESTIONS['tip_video'])
    assert all(('video' in question) or ('filming' in question)
               for question in NEXT_QUESTIONS['tip_video'])
