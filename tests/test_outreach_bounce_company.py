"""Focused tests: cold-outreach suppression, bounce writeback, bound-company disclosure."""
import csv
import json
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import pytest

from email_system import auto_reply, create_app, monitor
from email_system.bounces import (backfill_bounces, classify_bounce, extract_recipients,
                                  is_bounce_notice, record_bounce, status_code)
from email_system.company_library import FIELD_LABELS, import_directory, registration_answer
from email_system.db import get_db
from email_system.launch_campaign import configure as configure_campaign
from email_system.outreach_quota import eligible as outreach_eligible
from email_system.rental_contacts import (COLD_OUTREACH_REPLIED_REASON,
                                           cancel_cold_outreach_for_recipient,
                                           outreach_block_reason, suppress)
from email_system.rental_dispatch import schedule_openings
from email_system.rental_preferences import reply_preferences
from email_system.rental_dialogue import process_turn

BEFORE = datetime(2026, 12, 29, 6, tzinfo=timezone.utc)


def add_account(db, email):
    return db.execute(
        "INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) "
        "VALUES('test',?,'invalid',465,'ssl','test','unused') RETURNING id", (email,)).fetchone()['id']


def add_job(db, account_id, recipient, *, status='queued', scheduled='2026-12-29 16:00:00',
            outbound='', thread='', sent_at=None, scheduled_inquiry=1, campaign_send=0,
            delivery_stage=None):
    if delivery_stage is None:
        delivery_stage = 'accepted' if status == 'sent' else ''
    return db.execute(
        """INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,
               external_thread_key,outbound_id,sent_at,knowledge_required,scheduled_inquiry,
               campaign_send,delivery_stage)
           VALUES(?,?,'s','b',?,?,?,?,?,0,?,?,?) RETURNING id""",
        (account_id, recipient, scheduled, status, thread, outbound, sent_at,
         scheduled_inquiry, campaign_send, delivery_stage)).fetchone()['id']


def test_cold_outreach_eligibility_cancels_replied_and_suppressed_recipients():
    app = create_app({'TESTING': True})
    with app.context():
        db = get_db()
        one, two = add_account(db, 'one@sender.test'), add_account(db, 'two@sender.test')
        replied = [add_job(db, aid, 'replied@broker.test') for aid in (one, two)]
        blocked = [add_job(db, aid, 'blocked@broker.test') for aid in (one, two)]
        allowed = add_job(db, one, 'ok@broker.test')
        db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,subject,status) "
                   "VALUES(?,?,'t','replied@broker.test','Re: office','replied')", (one, '<m1@broker.test>'))
        db.execute("INSERT INTO rental_suppressions(scope,target,reason) VALUES('contact','blocked@broker.test','Stop')")
        db.commit()
        assert outreach_block_reason(db, 'REPLIED@broker.test') == COLD_OUTREACH_REPLIED_REASON
        assert outreach_block_reason(db, 'blocked@broker.test') == '收件人已停止联系：Stop'
        assert outreach_block_reason(db, 'ok@broker.test') == ''
        for ident in replied:
            row = db.execute('SELECT * FROM mail_jobs WHERE id=?', (ident,)).fetchone()
            assert outreach_eligible(db, row) is False
            saved = db.execute('SELECT status,error_message FROM mail_jobs WHERE id=?', (ident,)).fetchone()
            assert saved['status'] == 'cancelled' and saved['error_message'] == COLD_OUTREACH_REPLIED_REASON
        for ident in blocked:
            row = db.execute('SELECT * FROM mail_jobs WHERE id=?', (ident,)).fetchone()
            assert outreach_eligible(db, row) is False
            saved = db.execute('SELECT status,error_message FROM mail_jobs WHERE id=?', (ident,)).fetchone()
            assert saved['status'] == 'cancelled' and 'Stop' in saved['error_message']
        row = db.execute('SELECT * FROM mail_jobs WHERE id=?', (allowed,)).fetchone()
        assert outreach_eligible(db, row) is True
        assert db.execute('SELECT status FROM mail_jobs WHERE id=?', (allowed,)).fetchone()['status'] == 'queued'


def test_suppress_and_reply_cancel_queued_cold_outreach_across_accounts():
    app = create_app({'TESTING': True})
    with app.context():
        db = get_db()
        one, two = add_account(db, 'one@sender.test'), add_account(db, 'two@sender.test')
        cold = [add_job(db, aid, 'alice@broker.test') for aid in (one, two)]
        reply_job = add_job(db, one, 'alice@broker.test', thread='thread-1', scheduled_inquiry=0)
        suppress(db, 'contact', 'alice@broker.test', '硬退信：收件地址永久无法投递')
        rows = db.execute('SELECT id,status,error_message FROM mail_jobs ORDER BY id').fetchall()
        by_id = {row['id']: row for row in rows}
        assert all(by_id[ident]['status'] == 'cancelled' and '已停止联系' in by_id[ident]['error_message']
                   for ident in cold)
        assert by_id[reply_job]['status'] == 'queued'
        assert db.execute("SELECT COUNT(*) n FROM rental_events WHERE kind='outreach.cancelled'").fetchone()['n'] == 1
        # Idempotent: no second cancellation event or duplicate work.
        assert cancel_cold_outreach_for_recipient(db, 'alice@broker.test') == 0
        assert db.execute("SELECT COUNT(*) n FROM rental_events WHERE kind='outreach.cancelled'").fetchone()['n'] == 1


def test_schedule_openings_skips_recipients_who_already_replied():
    app = create_app({'TESTING': True, 'RENTAL_WORKFLOW': 'application', 'RENTAL_AUTONOMOUS_ENABLED': True,
                      'RENTAL_SEND_TIMEZONE': 'America/Los_Angeles', 'RENTAL_PROGRESSIVE_DISCOVERY': True,
                      'RENTAL_OPERATING_MODE': 'live', 'RENTFLOW_MANAGES_MAIL': True})
    with app.context():
        db = get_db()
        db.execute('DELETE FROM knowledge_emails'); db.execute('DELETE FROM knowledge_records')
        for index in range(2):
            add_account(db, f'sender{index}@sender.test')
        for index in range(2):
            db.execute("INSERT INTO rental_contacts(email,timezone) VALUES(?,?)",
                       (f'broker{index:03d}@broker.test', 'America/Los_Angeles'))
        db.execute("INSERT INTO settings(key,value) VALUES('scheduled_inquiry_enabled','1')")
        db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,subject,status) "
                   "VALUES(1,?,'t','broker000@broker.test','Re: office','replied')", ('<reply@broker.test>',))
        configure_campaign(db, '2026-12-29', total=10, per_account=10)
        db.commit()
    assert schedule_openings(app, BEFORE) == 2
    with app.context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) n FROM mail_jobs WHERE recipients='broker000@broker.test'").fetchone()['n'] == 0
        assert db.execute("SELECT COUNT(*) n FROM mail_jobs WHERE recipients='broker001@broker.test'").fetchone()['n'] == 2


SPAMHAUS = """This is the mail system at host relay.astnus.com.

I'm sorry to have to inform you that your message could not
be delivered to one or more recipients. It's attached below.

<alice@broker.test>: host us-smtp-inbound-1.mimecast.com said: 550
    zen.mimecast.org Listed by CSS, see https://check.spamhaus.org/query/ip/192.255.202.61
"""

PROOFPOINT = """<bob@broker.test>: host mx.broker.test said: 550 5.7.1 Service unavailable;
    client [192.255.202.61] blocked using Proofpoint
"""

ADMIN_BLOCK = """<carol@broker.test>: host mx.broker.test said: 550 Administrative prohibition - envelope blocked
"""

DOMAIN_MISSING = """<dave@missing.invalid>: host mx.missing.invalid said: 550 5.1.2
    Host or domain name not found. Name service error for name=missing.invalid type=MX
"""

NULL_MX = """<erin@nomail.invalid>: host mx.nomail.invalid said: 550 5.1.10
    Recipient address has null MX
"""

UNKNOWN_USER = """Delivery to the following recipient failed permanently:

     frank@gmail.invalid

Technical details of permanent failure:
550 5.1.1 The email account that you tried to reach does not exist.
"""

MAILBOX_FULL = """<grace@broker.test>: host mx.broker.test said: 552 5.2.2
    The email account that you tried to reach is over quota (mailbox full)
"""

ZOHO_SPAM = """<heidi@broker.test>: host mx.zoho.invalid said: 554 5.7.1 Email detected as Spam
"""

BAD_REPUTATION = """<ivan@broker.test>: host mx.broker.test said: 554 5.5.4
    Your IP address 192.255.202.61 has a bad reputation
"""

FINAL_RECIPIENT = """Final-Recipient: rfc822; judy@broker.test
Diagnostic-Code: smtp; 550 5.1.1 User unknown
"""


@pytest.mark.parametrize('body,recipient,expected,code', [
    (SPAMHAUS, 'alice@broker.test', 'policy', '550'),
    (PROOFPOINT, 'bob@broker.test', 'policy', '5.7.1'),
    (ADMIN_BLOCK, 'carol@broker.test', 'policy', '550'),
    (DOMAIN_MISSING, 'dave@missing.invalid', 'hard', '5.1.2'),
    (NULL_MX, 'erin@nomail.invalid', 'hard', '5.1.10'),
    (UNKNOWN_USER, 'frank@gmail.invalid', 'hard', '5.1.1'),
    (MAILBOX_FULL, 'grace@broker.test', 'soft', '5.2.2'),
    (ZOHO_SPAM, 'heidi@broker.test', 'policy', '5.7.1'),
    (BAD_REPUTATION, 'ivan@broker.test', 'policy', '5.5.4'),
    (FINAL_RECIPIENT, 'judy@broker.test', 'hard', '5.1.1'),
])
def test_dsn_recipient_extraction_and_bounce_classification(body, recipient, expected, code):
    assert extract_recipients(body, own_addresses={'sender@ours.test'}) == [recipient]
    assert is_bounce_notice('mailer-daemon@relay.astnus.com', 'Undelivered Mail Returned to Sender', body)
    diagnostic = body[body.lower().find(recipient):][:600]
    assert classify_bounce(diagnostic) == expected
    assert status_code(diagnostic) == code


def test_record_bounce_links_job_suppresses_hard_only_and_is_idempotent():
    app = create_app({'TESTING': True})
    with app.context():
        db = get_db()
        one, two = add_account(db, 'one@sender.test'), add_account(db, 'two@sender.test')
        sent = add_job(db, one, 'alice@broker.test', status='sent', outbound='<sent-1@one.sender.test>',
                       sent_at='2026-12-30 16:00:00')
        queued_one = add_job(db, one, 'alice@broker.test')
        queued_two = add_job(db, two, 'alice@broker.test')
        reply_id = db.execute(
            "INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,status,error_message,received_at) "
            "VALUES(?,?,'mailer-daemon@relay.astnus.com','Undelivered Mail Returned to Sender','ignored',"
            "'系统邮箱或自动邮件','2026-12-30 16:01:00') RETURNING id",
            (one, '<bounce-1@relay.astnus.com>')).fetchone()['id']
        body = 'Message-ID: <sent-1@one.sender.test>\n\n' + UNKNOWN_USER.replace(
            'frank@gmail.invalid', 'alice@broker.test')
        results = record_bounce(db, reply_id, one, sender='mailer-daemon@relay.astnus.com',
                                subject='Undelivered Mail Returned to Sender', body=body,
                                received_at='2026-12-30 16:01:00')
        assert len(results) == 1
        item = results[0]
        assert item['recipient'] == 'alice@broker.test' and item['bounce_type'] == 'hard'
        assert item['job_id'] == sent and item['matched_by'] == 'message_id'
        assert item['suppressed'] is True and item['created'] is True
        job = db.execute('SELECT delivery_stage,bounce_type,bounced_at FROM mail_jobs WHERE id=?', (sent,)).fetchone()
        assert job['delivery_stage'] == 'bounced' and job['bounce_type'] == 'hard'
        assert job['bounced_at'] == '2026-12-30 16:01:00'
        assert db.execute("SELECT reason FROM rental_suppressions WHERE scope='contact' AND target='alice@broker.test'").fetchone()['reason'].startswith('硬退信')
        for ident in (queued_one, queued_two):
            saved = db.execute('SELECT status,error_message FROM mail_jobs WHERE id=?', (ident,)).fetchone()
            assert saved['status'] == 'cancelled' and '已停止联系' in saved['error_message']
        assert db.execute('SELECT status FROM auto_reply_messages WHERE id=?', (reply_id,)).fetchone()['status'] == 'ignored'
        # Idempotent replay: no duplicate bounce row, suppression or cancellation.
        again = record_bounce(db, reply_id, one, sender='mailer-daemon@relay.astnus.com',
                              subject='Undelivered Mail Returned to Sender', body=body,
                              received_at='2026-12-30 16:01:00')
        assert again[0]['created'] is False and again[0]['suppressed'] is False
        assert db.execute('SELECT COUNT(*) n FROM mail_bounces WHERE reply_id=?', (reply_id,)).fetchone()['n'] == 1
        assert db.execute("SELECT COUNT(*) n FROM rental_suppressions WHERE target='alice@broker.test'").fetchone()['n'] == 1


def test_policy_and_soft_bounces_are_linked_but_never_suppress():
    app = create_app({'TESTING': True})
    with app.context():
        db = get_db()
        one = add_account(db, 'one@sender.test')
        policy_job = add_job(db, one, 'bob@broker.test', status='sent', outbound='<sent-2@one.sender.test>',
                             sent_at='2026-12-30 16:00:00')
        policy_queue = add_job(db, one, 'bob@broker.test')
        soft_job = add_job(db, one, 'grace@broker.test', status='sent', outbound='<sent-3@one.sender.test>',
                           sent_at='2026-12-30 16:00:00')
        soft_queue = add_job(db, one, 'grace@broker.test')
        policy_reply = db.execute(
            "INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,status,error_message,received_at) "
            "VALUES(?,?,'mailer-daemon@relay.astnus.com','Undelivered Mail Returned to Sender','ignored',"
            "'系统邮箱或自动邮件','2026-12-30 16:01:00') RETURNING id",
            (one, '<bounce-2@relay.astnus.com>')).fetchone()['id']
        soft_reply = db.execute(
            "INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,status,error_message,received_at) "
            "VALUES(?,?,'mailer-daemon@relay.astnus.com','Undelivered Mail Returned to Sender','ignored',"
            "'系统邮箱或自动邮件','2026-12-30 16:02:00') RETURNING id",
            (one, '<bounce-3@relay.astnus.com>')).fetchone()['id']
        policy = record_bounce(db, policy_reply, one, sender='mailer-daemon@relay.astnus.com',
                               subject='Undelivered Mail Returned to Sender',
                               body='Message-ID: <sent-2@one.sender.test>\n\n' + SPAMHAUS.replace('alice@broker.test', 'bob@broker.test'),
                               received_at='2026-12-30 16:01:00')[0]
        soft = record_bounce(db, soft_reply, one, sender='mailer-daemon@relay.astnus.com',
                             subject='Undelivered Mail Returned to Sender',
                             body='Message-ID: <sent-3@one.sender.test>\n\n' + MAILBOX_FULL.replace('grace@broker.test', 'grace@broker.test'),
                             received_at='2026-12-30 16:02:00')[0]
        assert policy['bounce_type'] == 'policy' and policy['job_id'] == policy_job and policy['suppressed'] is False
        assert soft['bounce_type'] == 'soft' and soft['job_id'] == soft_job and soft['suppressed'] is False
        assert db.execute("SELECT COUNT(*) n FROM rental_suppressions").fetchone()['n'] == 0
        assert db.execute('SELECT delivery_stage,bounce_type FROM mail_jobs WHERE id=?', (policy_job,)).fetchone()['bounce_type'] == 'policy'
        assert db.execute('SELECT delivery_stage,bounce_type FROM mail_jobs WHERE id=?', (soft_job,)).fetchone()['bounce_type'] == 'soft'
        assert db.execute('SELECT status FROM mail_jobs WHERE id=?', (policy_queue,)).fetchone()['status'] == 'queued'
        assert db.execute('SELECT status FROM mail_jobs WHERE id=?', (soft_queue,)).fetchone()['status'] == 'queued'


def test_bounce_of_automatic_reply_links_outbound_reply():
    app = create_app({'TESTING': True})
    with app.context():
        db = get_db()
        one = add_account(db, 'one@sender.test')
        add_job(db, one, 'dave@broker.test', status='sent', outbound='<opening-1@one.sender.test>',
                sent_at='2026-12-30 15:00:00')
        replied = db.execute(
            "INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,subject,status,"
            "outbound_id,delivery_stage,replied_at) VALUES(?,?,'t','dave@broker.test','Re: office','replied',?,'accepted',"
            "'2026-12-30 16:01:00') RETURNING id",
            (one, '<inbound-1@broker.test>', '<reply-1@one.sender.test>')).fetchone()['id']
        bounce_id = db.execute(
            "INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,status,error_message,received_at) "
            "VALUES(?,?,'mailer-daemon@relay.astnus.com','Undelivered Mail Returned to Sender','ignored',"
            "'系统邮箱或自动邮件','2026-12-30 16:05:00') RETURNING id",
            (one, '<bounce-4@relay.astnus.com>')).fetchone()['id']
        body = 'Message-ID: <reply-1@one.sender.test>\n\n<dave@broker.test>: host mx.broker.test said: 550 5.1.1 User unknown'
        item = record_bounce(db, bounce_id, one, sender='mailer-daemon@relay.astnus.com',
                             subject='Undelivered Mail Returned to Sender', body=body,
                             received_at='2026-12-30 16:05:00')[0]
        assert item['outbound_reply_id'] == replied and item['job_id'] is None
        assert db.execute('SELECT delivery_stage,status FROM auto_reply_messages WHERE id=?', (replied,)).fetchone()['delivery_stage'] == 'bounced'
        assert db.execute('SELECT status FROM auto_reply_messages WHERE id=?', (replied,)).fetchone()['status'] == 'replied'
        # Without an explicit Message-ID in the DSN, the later automatic reply wins
        # over the older cold-outreach opening from the same account.
        dave2 = db.execute(
            "INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,subject,status,"
            "outbound_id,delivery_stage,replied_at) VALUES(?,?,'t2','erin@broker.test','Re: office','replied',?,'accepted',"
            "'2026-12-30 16:11:00') RETURNING id",
            (one, '<inbound-2@broker.test>', '<reply-2@one.sender.test>')).fetchone()['id']
        add_job(db, one, 'erin@broker.test', status='sent', outbound='<opening-2@one.sender.test>',
                sent_at='2026-12-30 15:00:00')
        bounce2 = db.execute(
            "INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,status,error_message,received_at) "
            "VALUES(?,?,'mailer-daemon@relay.astnus.com','Undelivered Mail Returned to Sender','ignored',"
            "'系统邮箱或自动邮件','2026-12-30 16:12:00') RETURNING id",
            (one, '<bounce-5@relay.astnus.com>')).fetchone()['id']
        body2 = '<erin@broker.test>: host mx.broker.test said: 550 5.1.1 User unknown'
        fallback = record_bounce(db, bounce2, one, sender='mailer-daemon@relay.astnus.com',
                                 subject='Undelivered Mail Returned to Sender', body=body2,
                                 received_at='2026-12-30 16:12:00')[0]
        assert fallback['outbound_reply_id'] == dave2 and fallback['job_id'] is None


def test_inbound_bounce_message_records_writeback_and_stays_ignored():
    app = create_app({'TESTING': True, 'AUTO_REPLY_ENABLED': True})
    with app.context():
        db = get_db()
        one = add_account(db, 'one@sender.test')
        sent = add_job(db, one, 'alice@broker.test', status='sent', outbound='<sent-9@one.sender.test>',
                       sent_at='2026-12-30 16:00:00')
        queued = add_job(db, one, 'alice@broker.test')
        db.commit()
        account = db.execute('SELECT * FROM mail_accounts WHERE id=?', (one,)).fetchone()
    mail = EmailMessage()
    mail['From'] = 'Mail Delivery System <MAILER-DAEMON@relay.astnus.com>'
    mail['To'] = 'one@sender.test'
    mail['Subject'] = 'Undelivered Mail Returned to Sender'
    mail['Message-ID'] = '<inbound-bounce-1@relay.astnus.com>'
    mail['Return-Path'] = '<>'
    mail['Auto-Submitted'] = 'auto-replied'
    mail.set_content('Message-ID: <sent-9@one.sender.test>\n\n' + UNKNOWN_USER.replace('frank@gmail.invalid', 'alice@broker.test'))
    with app.context():
        assert auto_reply._handle_message(app, account, mail.as_bytes(), '<inbound-bounce-1@relay.astnus.com>') == 1
        db = get_db()
        row = db.execute("SELECT id,status,error_message FROM auto_reply_messages WHERE message_id='<inbound-bounce-1@relay.astnus.com>'").fetchone()
        assert row['status'] == 'ignored' and row['error_message'] == '系统邮箱或自动邮件'
        bounce = db.execute('SELECT recipient,bounce_type,job_id FROM mail_bounces WHERE reply_id=?', (row['id'],)).fetchone()
        assert bounce['recipient'] == 'alice@broker.test' and bounce['bounce_type'] == 'hard' and bounce['job_id'] == sent
        assert db.execute('SELECT delivery_stage FROM mail_jobs WHERE id=?', (sent,)).fetchone()['delivery_stage'] == 'bounced'
        assert db.execute("SELECT 1 FROM rental_suppressions WHERE scope='contact' AND target='alice@broker.test'").fetchone()
        assert db.execute('SELECT status FROM mail_jobs WHERE id=?', (queued,)).fetchone()['status'] == 'cancelled'


def test_backfill_bounces_is_idempotent_and_reads_reply_resources():
    app = create_app({'TESTING': True})
    with app.context():
        db = get_db()
        one = add_account(db, 'one@sender.test')
        sent = add_job(db, one, 'alice@broker.test', status='sent', sent_at='2026-12-30 16:00:00')
        bounce_id = db.execute(
            "INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,status,error_message,received_at) "
            "VALUES(?,?,'mailer-daemon@relay.astnus.com','Undelivered Mail Returned to Sender','ignored',"
            "'系统邮箱或自动邮件','2026-12-30 16:01:00') RETURNING id",
            (one, '<hist-bounce@relay.astnus.com>')).fetchone()['id']
        db.execute("INSERT INTO reply_resources(reply_id,source_body,status) VALUES(?,?,'done')",
                   (bounce_id, UNKNOWN_USER.replace('frank@gmail.invalid', 'alice@broker.test')))
        db.commit()
        stats = backfill_bounces(db)
        assert stats['scanned'] == 1 and stats['bounces'] == 1
        assert stats['by_type'] == {'hard': 1} and stats['suppressed'] == 1 and stats['linked_jobs'] == 1
        assert db.execute('SELECT job_id FROM mail_bounces WHERE reply_id=?', (bounce_id,)).fetchone()['job_id'] == sent
        assert db.execute("SELECT 1 FROM rental_suppressions WHERE target='alice@broker.test'").fetchone()
        db.commit()
        again = backfill_bounces(db)
        assert again['scanned'] == 0 and again['bounces'] == 0


def test_monitor_alerts_on_recent_bounce_rate():
    app = create_app({'TESTING': True, 'BOUNCE_RATE_WINDOW_MINUTES': 120,
                      'BOUNCE_RATE_ALERT_THRESHOLD': 0.10, 'BOUNCE_RATE_ALERT_MIN_SENT': 2})
    with app.context():
        db = get_db()
        one = add_account(db, 'one@sender.test')
        now = datetime.now(timezone.utc)
        now_text = now.strftime('%Y-%m-%d %H:%M:%S')
        sent = [add_job(db, one, f'r{i}@broker.test', status='sent', outbound=f'<s{i}@one.sender.test>',
                        sent_at=now_text) for i in range(2)]
        reply = db.execute(
            "INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,status,error_message,received_at) "
            "VALUES(?,?,'mailer-daemon@relay.astnus.com','Undelivered Mail Returned to Sender','ignored',"
            "'系统邮箱或自动邮件',?) RETURNING id", (one, '<mb@relay.astnus.com>', now_text)).fetchone()['id']
        db.execute("INSERT INTO mail_bounces(reply_id,account_id,recipient,bounce_type,status_code,diagnostic,job_id,created_at) "
                   "VALUES(?,?,'r0@broker.test','policy','550','Listed by CSS',?,?)",
                   (reply, one, sent[0], now_text))
        db.commit()
        result = monitor.snapshot()
        assert result['bounce']['sent'] == 2 and result['bounce']['bounced'] == 1
        assert result['bounce']['rate'] == 0.5
        assert any('退信率过高' in alert for alert in result['alerts'])
        # Old bounces outside the window do not alert.
        db.execute("UPDATE mail_bounces SET created_at='2020-01-01 00:00:00'")
        db.commit()
        assert not any('退信率过高' in alert for alert in monitor.snapshot()['alerts'])


def company_archive(root):
    root.mkdir()
    profiles = [
        ('Alpha Holdings LLC', 'LLC', 'CA', 'B-ALPHA-001', '2024-01-02'),
        ('Beta Ventures LLC', 'LLC', 'CA', 'B-BETA-002', '2025-03-04'),
    ]
    rows = []
    for index, (name, entity, state, number, formed) in enumerate(profiles, 1):
        folder = root / str(index)
        folder.mkdir()
        (folder / '注册.pdf').write_bytes(b'%PDF-1.7 example company ' + str(index).encode())
        (folder / '公司资料.txt').write_text('data only', encoding='utf-8')
        row = {label: '' for label in FIELD_LABELS.values()}
        row.update({'委托编号': str(index), '公司名称': name, '资料目录': str(index),
                    '企业类型': entity, '注册州': state, '注册文件号': number, '成立日期': formed,
                    '主营业务': 'Example operations', '官网': f'https://company{index}.invalid'})
        rows.append(row)
    with (root / '公司资料汇总.csv').open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELD_LABELS.values())
        writer.writeheader()
        writer.writerows(rows)
    (root / '资料说明.txt').write_text('not verified', encoding='utf-8')
    return root


def test_registration_disclosure_uses_each_account_bound_company_only(tmp_path):
    assert registration_answer({'legal_name': 'Example LLC', 'entity_type': 'LLC',
                                'registration_state': 'CA', 'registration_number': 'B-1',
                                'formed_on': '2024-01-02'}) == (
        'The tenant company is Example LLC. Our registration details on file are: '
        'LLC, registered in CA, registration number B-1, formed on 2024-01-02.')
    app = create_app({'TESTING': True, 'RENTAL_AUTONOMOUS_ENABLED': True, 'RENTAL_WORKFLOW': 'application',
                      'RENTAL_REQUIRE_COMMERCIAL_ADDRESS': False})
    with app.context():
        db = get_db()
        import_directory(db, company_archive(tmp_path / 'input'), tmp_path / 'storage', apply=True)
        companies = [row['id'] for row in db.execute('SELECT id FROM company_profiles ORDER BY id')]
        account_a = add_account(db, 'a@sender.test')
        account_b = add_account(db, 'b@sender.test')
        account_unbound = add_account(db, 'c@sender.test')
        db.execute('INSERT INTO company_mailbox_bindings(account_id,company_id) VALUES(?,?)', (account_a, companies[0]))
        db.execute('INSERT INTO company_mailbox_bindings(account_id,company_id) VALUES(?,?)', (account_b, companies[1]))
        db.execute("INSERT INTO settings(key,value) VALUES('rental_company_fields',?)",
                   (json.dumps({'tenant_legal_name': 'Global Default LLC',
                                'tenant_business_activity': 'Global Default activity'}),))
        db.commit()
        prefs_a = reply_preferences(db, f'mail:{account_a}:thread-a', pin=True)
        prefs_b = reply_preferences(db, f'mail:{account_b}:thread-b', pin=True)
        prefs_unbound = reply_preferences(db, f'mail:{account_unbound}:thread-c', pin=True)
        assert prefs_a['company_profile']['registration_number'] == 'B-ALPHA-001'
        assert prefs_a['tenant_legal_name'] == 'Alpha Holdings LLC'
        assert prefs_b['company_profile']['registration_number'] == 'B-BETA-002'
        assert prefs_b['tenant_legal_name'] == 'Beta Ventures LLC'
        assert prefs_unbound['company_profile'] == {} and 'tenant_legal_name' not in prefs_unbound
        question = 'What is your company registration number and date of formation?'
        raw = {'intent': 'business', 'updates': [], 'questions': [question]}
        _, _, out_a = process_turn({}, raw, {'current': question}, 'm1', 'office', preferences=prefs_a)
        _, _, out_b = process_turn({}, raw, {'current': question}, 'm1', 'office', preferences=prefs_b)
        _, _, out_unbound = process_turn({}, raw, {'current': question}, 'm1', 'office', preferences=prefs_unbound)
        reply_a, reply_b, reply_unbound = out_a['reply'], out_b['reply'], out_unbound['reply']
        assert 'Our registration details on file are:' in reply_a
        assert 'Alpha Holdings LLC' in reply_a and 'registration number B-ALPHA-001' in reply_a
        assert 'formed on 2024-01-02' in reply_a
        assert 'Beta Ventures' not in reply_a and 'B-BETA-002' not in reply_a
        assert 'Beta Ventures LLC' in reply_b and 'registration number B-BETA-002' in reply_b
        assert 'formed on 2025-03-04' in reply_b
        assert 'Alpha Holdings' not in reply_b and 'B-ALPHA-001' not in reply_b
        assert 'Global Default LLC' not in reply_unbound
        assert 'B-ALPHA-001' not in reply_unbound and 'B-BETA-002' not in reply_unbound
        assert 'pending confirmation' in reply_unbound
        # Combined company-name + registration question keeps both answers.
        combined = 'What is your company name and registration number?'
        _, _, combined_out = process_turn({}, {'intent': 'business', 'updates': [], 'questions': [combined]},
                                          {'current': combined}, 'm2', 'office', preferences=prefs_a)
        assert 'Alpha Holdings LLC' in combined_out['reply']
        assert 'registration number B-ALPHA-001' in combined_out['reply']
