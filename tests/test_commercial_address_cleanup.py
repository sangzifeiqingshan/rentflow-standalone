"""Desensitized regressions: replies no longer require a commercial address."""
import pytest

from email_system import create_app
from email_system.db import get_db
from email_system.rental_location_policy import render_location_policy
from email_system.rental_requirements import (
    EXTRACTION_PROMPT, reply_for, opening, VERSION,
)
from email_system.rentflow_agent.reply_rules import CUSTOMER_WRITING_RULES
from email_system.rentflow_agent.scenario_library import SCENARIO_EXPRESSIONS, scenario_sentence
from email_system.rentflow_agent.styles import canonical_style_ids
from email_system.reply_details import read_detail, detail_page


OLD_SAVED_REPLY = (
    'Hello,\n\n'
    'Company-specific legal details and documents will be confirmed for the application; '
    'we can continue discussing suitable offices and rental conditions meanwhile.\n\n'
    'Can you confirm that the office is available for a separate commercial tenancy?\n\n'
    'Is the office located at a commercial premises address?'
)

COMMERCIAL_MARKERS = ('commercial', 'commercial premises', 'commercial address',
                      'commercial tenancy', 'commercial district')


@pytest.mark.parametrize('question', [
    'Could you confirm that this is a commercial premises/address?',
    'Could you confirm that this is a commercial premises address?',
    'Could you confirm this is a commercial address?',
    'Just to check, is this a commercial address?',
    'Is this a commercial address?',
    'Is the office located at a commercial premises address?',
    'Is the office at a commercial premises address?',
    'Is the space at a commercial premises address?',
    'Is the office in a commercial district?',
])
def test_commercial_address_questions_are_removed_and_other_content_kept(monkeypatch, question):
    monkeypatch.setenv('RENTAL_REQUIRE_COMMERCIAL_ADDRESS', 'false')
    original = 'Hello,\n\n' + question + '\n\nDoes it have independent water bills?'
    rendered = render_location_policy(original)
    assert 'commercial' not in rendered.lower(), rendered
    assert 'Does it have independent water bills?' in rendered
    assert rendered.startswith('Hello,')


def test_saved_reply_cleanup_keeps_valid_content_and_is_idempotent(monkeypatch):
    monkeypatch.setenv('RENTAL_REQUIRE_COMMERCIAL_ADDRESS', 'false')
    rendered = render_location_policy(OLD_SAVED_REPLY)
    assert 'commercial' not in rendered.lower() and 'tenancy' not in rendered.lower()
    assert 'Company-specific legal details and documents will be confirmed' in rendered
    assert 'Can you confirm that the office is available to rent?' in rendered
    assert render_location_policy(rendered) == rendered
    # Legitimate address/suite requests are not commercial-address questions.
    legitimate = 'Could you share the specific available office, including the address or suite, size and total monthly rent?'
    assert render_location_policy(legitimate) == legitimate


def test_new_replies_never_ask_for_commercial_address_or_tenancy(monkeypatch):
    monkeypatch.setenv('RENTAL_REQUIRE_COMMERCIAL_ADDRESS', 'false')
    for style_id in canonical_style_ids():
        state = {'workflow_version': VERSION, 'style_id': style_id, 'facts': {}, 'intent': 'business'}
        first = reply_for(state, {'status': 'collecting',
                                  'next_fields': ['rental_available', 'commercial_address']})
        assert 'available' in first.casefold()
        assert 'commercial' not in first.casefold(), (style_id, first)
        assert 'tenancy' not in first.casefold(), (style_id, first)
        second = reply_for(state, {'status': 'collecting',
                                   'next_fields': ['commercial_address', 'monthly_rent']})
        assert '?' in second and any(word in second.casefold() for word in ('rent', 'cost', 'charges'))
        assert 'commercial' not in second.casefold(), (style_id, second)
        assert 'tenancy' not in second.casefold(), (style_id, second)
    assert 'commercial' not in opening({}).casefold()
    assert 'commercial' not in opening({'address': 'Example Office'}).casefold()


def test_scenario_library_and_prompts_drop_commercial_requirement():
    for item in SCENARIO_EXPRESSIONS:
        text = item['text'].lower()
        assert 'commercial tenancy' not in text, item['id']
        assert 'commercial premises' not in text, item['id']
        assert 'commercial address' not in text, item['id']
    sentence = scenario_sentence('formal', 'rental_terms', intent='availability', stage='rental_terms',
                                 active=('not_explicit_stop_request', 'signing_not_confirmed',
                                         'payment_not_confirmed', 'identity_not_asked'),
                                 values={'address': 'the office'}, salt='availability')
    assert sentence and 'commercial' not in sentence.lower() and 'tenancy' not in sentence.lower()
    assert 'Never require or ask whether the office is at a commercial address' in EXTRACTION_PROMPT
    assert '不再要求商业地址' in CUSTOMER_WRITING_RULES


def test_saved_reply_display_cleans_commercial_questions_without_touching_status(monkeypatch):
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
            "received_at,delivery_stage,outbound_id) VALUES(?,?,?,?,'uncertain',?,?,?,?,?) RETURNING id",
            (aid, '<inbound@test.invalid>', 'broker@test.invalid', 'Office availability',
             'Original incoming body', OLD_SAVED_REPLY, '2026-12-30 01:00:00', 'unknown', '<out@test.invalid>'),
        ).fetchone()['id']
        db.commit()
        detail = read_detail(app, rid, allow_remote=False)
        assert 'commercial' not in detail['reply_body'].lower()
        assert 'tenancy' not in detail['reply_body'].lower()
        assert 'Company-specific legal details and documents will be confirmed' in detail['reply_body']
        assert detail['status'] == 'uncertain'
        assert detail['delivery_stage'] == 'unknown'
        assert detail['received_at'] == '2026-12-30 01:00:00'
        page = detail_page(app, rid)
        history = next(item for item in page['history'] if item['id'] == rid)
        assert 'commercial' not in history['reply_body'].lower()
        assert 'Company-specific legal details and documents will be confirmed' in history['reply_body']
        # Display cleanup does not alter the stored processing state.
        row = db.execute('SELECT status,received_at,outbound_id FROM auto_reply_messages WHERE id=?', (rid,)).fetchone()
        assert row['status'] == 'uncertain' and row['received_at'] == '2026-12-30 01:00:00'
        assert row['outbound_id'] == '<out@test.invalid>'
