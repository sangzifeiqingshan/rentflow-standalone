"""Desensitized regressions: replies speak as the company, never as an assistant."""
import re

import pytest

from email_system import create_app
from email_system.db import get_db
from email_system.rental_autonomy import outgoing_text
from email_system.rental_identity import answer as identity_answer
from email_system.rental_location_policy import render_handler_identity, render_location_policy
from email_system.rental_requirements import VERSION, reply_for
from email_system.rentflow_agent.reply_rules import CUSTOMER_WRITING_RULES
from email_system.rentflow_agent.scenario_library import SCENARIO_EXPRESSIONS, scenario_reply
from email_system.rentflow_agent.styles import canonical_style_ids, reply_greeting
from email_system.reply_details import read_detail, detail_page

SELF_REFERENCE = re.compile(
    r'\b(?:automated\s+(?:email\s+)?assistant|automated\s+assistant|email\s+assistant|'
    r'(?:ai|virtual)\s+assistant|automated\s+(?:system|service|emails?|reply)|auto[- ]?reply|'
    r'chatbot|bot|robot)\b|自动(?:邮件)?助手|自动回复|机器人', re.I)

OLD_SAVED_REPLY = (
    'Hello,\n\n'
    'We handle rental enquiries through this automated email assistant. '
    'Please send the terms, questions or application instructions here so we can continue in writing.'
)


def _assert_company_voice(text):
    assert not SELF_REFERENCE.search(text), text
    assert 'automated' not in text.casefold() and 'assistant' not in text.casefold()
    assert 'take over' not in text.casefold()


def test_new_replies_never_call_themselves_an_automated_assistant():
    for style_id in canonical_style_ids():
        state = {'workflow_version': VERSION, 'facts': {}, 'conflicts': {}, 'intent': 'business',
                 'style_id': style_id,
                 'current_business_text': 'Is this an AI or a real person?'}
        decision = {'status': 'collecting', 'missing': ['monthly_rent'], 'review_reasons': [],
                    'next_fields': ['monthly_rent'], 'negotiation_fields': []}
        body = reply_for(state, decision)
        _assert_company_voice(body)
        assert body.startswith(reply_greeting(style_id))
        assert 'for our company' in body.casefold() or 'rental enquiry' in body.casefold()
        assert 'continue in writing' in body.casefold() or 'keep going in writing' in body.casefold()
        assert '?' in body and 'rent' in body.casefold()

        identity = identity_answer('Who are you and what are you?', style_id=style_id)
        assert identity and identity['answers']
        _assert_company_voice(' '.join(identity['answers']))

        decision = {'automation': {'questions': [
            'We handle this rental enquiry for our company by email. '
            'Please send the terms, questions or application instructions here so we can continue in writing.']}}
        text = outgoing_text(dict(state, style_id=style_id), decision, 'default')
        _assert_company_voice(text)
        assert text.startswith(reply_greeting(style_id))
        assert 'for our company' in text.casefold()
        assert 'in writing' in text.casefold()

        scenario = scenario_reply(
            style_id, 'hold_refuse_stop', intent='identity_check', stage='inquiry',
            active=('not_explicit_stop_request', 'signing_not_confirmed', 'payment_not_confirmed'),
            values={'address': 'the office'}, salt='identity')
        assert scenario
        _assert_company_voice(scenario)


def test_scenario_library_and_prompts_forbid_machine_self_description():
    for item in SCENARIO_EXPRESSIONS:
        assert not SELF_REFERENCE.search(item['text']), (item['id'], item['text'])
    rules = CUSTOMER_WRITING_RULES.casefold()
    assert '禁止自称自动邮件助手' in CUSTOMER_WRITING_RULES
    assert 'automated email assistant' in rules
    assert '以公司/经办人' in CUSTOMER_WRITING_RULES
    assert '不得以自动邮件助手' in CUSTOMER_WRITING_RULES


@pytest.mark.parametrize('body', [
    OLD_SAVED_REPLY,
    'Hello,\n\nThis mailbox is handled by an automated assistant. '
    'Please send the rental terms and questions here so we can continue in writing.',
    'Hello,\n\nYes, these emails are handled by an automated assistant. '
    'Please send the rental terms and any questions here so we can continue in writing.',
    'Hello,\n\nOur rental enquiries are handled by this automated email assistant. '
    'Please send the terms, questions or application instructions here so we can continue in writing.',
    'Hello,\n\nThis automated email assistant handles our rental enquiries. '
    'Please send the terms, questions or application instructions here so we can continue in writing.',
    'Hello,\n\nThis is our automated email assistant handling rental enquiries. '
    'Send the terms, questions or application instructions here and we can keep going in writing.',
    'Hello,\n\nYes, this is an automated assistant handling our rental enquiries about the office by email. '
    'We can continue discussing the rental terms here.',
    'Hello,\n\nThese emails about the office are handled by an automated assistant. '
    'Please send the rental details here so we can continue in writing.',
    'Hello,\n\nThis is an automated email assistant. Please send the rental details here so we can continue by email.',
])
def test_saved_reply_cleanup_rewrites_assistant_lines_and_keeps_business_content(body):
    cleaned = render_handler_identity(body)
    _assert_company_voice(cleaned)
    assert cleaned.startswith('Hello,')
    assert 'for our company' in cleaned.casefold()
    assert 'continue' in cleaned.casefold() or 'keep going' in cleaned.casefold()
    assert 'rental' in cleaned.casefold()
    assert render_handler_identity(cleaned) == cleaned
    assert render_location_policy(cleaned) == render_location_policy(body)


def test_unknown_machine_sentence_is_dropped_but_other_content_survives():
    body = 'Hello,\n\nAs an automated assistant, I can help. Could you confirm the monthly rent?'
    cleaned = render_handler_identity(body)
    _assert_company_voice(cleaned)
    assert 'Could you confirm the monthly rent?' in cleaned
    only_machine = 'Hello,\n\nThis is an automated assistant.'
    cleaned = render_handler_identity(only_machine)
    _assert_company_voice(cleaned)
    assert 'for our company' in cleaned.casefold()


def test_case_view_cleans_legacy_automation_questions():
    import json
    from email_system.rental_application import view
    old_question = ('We handle rental enquiries through this automated email assistant. '
                    'Please send the terms, questions or application instructions here so we can continue in writing.')
    state = {'workflow_version': VERSION, 'facts': {}, 'conflicts': {},
             'automation': {'questions': [old_question]}, 'questions': [old_question]}
    decision = {'status': 'collecting', 'missing': [], 'review_reasons': [], 'next_fields': [],
                'automation': {'questions': [old_question]}}
    row = {'id': 1, 'status': 'collecting', 'outcome': '', 'state_json': json.dumps(state),
           'plan_json': json.dumps(decision)}
    data = view(row)
    assert data['automation']['questions']
    _assert_company_voice(data['automation']['questions'][0])
    _assert_company_voice(data['plan']['automation']['questions'][0])


def test_saved_reply_display_cleans_assistant_wording_without_touching_status(monkeypatch):
    monkeypatch.setenv('RENTAL_REQUIRE_COMMERCIAL_ADDRESS', 'false')
    app = create_app({'TESTING': True})
    with app.context():
        db = get_db()
        aid = db.execute(
            "INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) "
            "VALUES('test','sender@test.invalid','invalid',993,'ssl','test','unused') RETURNING id"
        ).fetchone()['id']
        rid = db.execute(
            "INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,status,question,reply_body,"
            "received_at,delivery_stage,outbound_id,evidence_json) VALUES(?,?,?,?,'uncertain',?,?,?,?,?,?) RETURNING id",
            (aid, '<inbound@test.invalid>', 'broker@test.invalid', 'Office availability',
             'Original incoming body', OLD_SAVED_REPLY, '2026-12-30 01:00:00', 'submitting',
             '<out@test.invalid>', '{"keep":true}'),
        ).fetchone()['id']
        db.commit()
        detail = read_detail(app, rid, allow_remote=False)
        _assert_company_voice(detail['reply_body'])
        assert 'for our company' in detail['reply_body'].casefold()
        assert detail['status'] == 'uncertain'
        assert detail['delivery_stage'] == 'submitting'
        assert detail['received_at'] == '2026-12-30 01:00:00'
        assert detail['outbound_id'] == '<out@test.invalid>'
        page = detail_page(app, rid)
        history = next(item for item in page['history'] if item['id'] == rid)
        _assert_company_voice(history['reply_body'])
        assert 'for our company' in history['reply_body'].casefold()
        # Display cleanup does not alter stored processing state or evidence.
        row = db.execute(
            'SELECT status,delivery_stage,received_at,outbound_id,evidence_json FROM auto_reply_messages WHERE id=?',
            (rid,)).fetchone()
        assert row['status'] == 'uncertain' and row['delivery_stage'] == 'submitting'
        assert row['received_at'] == '2026-12-30 01:00:00'
        assert row['outbound_id'] == '<out@test.invalid>'
        assert row['evidence_json'] == '{"keep":true}'
