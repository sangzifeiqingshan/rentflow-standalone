"""Read-only history, paging and exact header linkage; no SMTP or model calls."""

import socket
from native_support import deny_external_connect

import pytest

from email_system import create_app
from email_system.db import get_db
from email_system.mail_history import inbound_context


@pytest.fixture()
def system(tmp_path, monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('No real mail/network')
    monkeypatch.setattr(socket.socket, 'connect', deny_external_connect)
    app = create_app({'TESTING': True, 'START_WORKER': False, 'DATABASE_URL': '',
                      'DATABASE': str(tmp_path / 'mail-history.sqlite3')})
    client = app.test_client()
    with client.session_transaction() as s:
        s['authenticated'] = True
    with app.context():
        db = get_db()
        for i in (1, 2):
            db.execute("INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,username,encrypted_password) VALUES(?,?,'invalid.example',465,'ssl','x','unused')", (str(i), f'our{i}@example.com'))
        db.execute("INSERT INTO knowledge_emails(record_id,email) SELECT MIN(id),'agent@example.com' FROM knowledge_records")
        db.commit()
    return app, client


def sent_job(db, number, account_id=1, peer='agent@example.com', status='sent', reply_to=''):
    return db.execute("""INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,sent_at,outbound_id,reply_to_id)
                         VALUES(?,?,?,?,?,?,?,?,?) RETURNING id""",
                      (account_id, peer, f'Job subject {number}', f'Outgoing body {number}', '2026-12-01 08:00:00',
                       status, '2026-12-01 08:01:00' if status == 'sent' else None, f'<out-{number}@example.com>', reply_to)).fetchone()['id']


def test_jobs_success_first_and_pagination(system):
    app, client = system
    with app.context():
        db = get_db()
        for number in range(55):
            sent_job(db, number, status='sent' if number < 52 else 'queued')
        db.commit()
    page = client.get('/jobs').text
    assert 'Job subject 51' in page and 'Job subject 54' not in page
    assert '下一页' in page and '共 55 条' in page
    assert 'data-live-jobs="1"' in page
    second = client.get('/jobs?page=2').text
    assert second.index('Job subject 1') < second.index('Job subject 54')
    assert '第 2 / 2 页' in second
    assert '第 2 / 2 页' in client.get('/jobs?page=999999').text


def test_exact_parent_and_automatic_reply_are_scoped_to_mailbox(system):
    app, client = system
    with app.context():
        db = get_db()
        sent_job(db, 1)
        sent_job(db, 2, account_id=2)
        db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,status,question,reply_body,outbound_id,replied_at) VALUES(1,'<in@example.com>','agent@example.com','Reply','replied','Question','Our automatic answer','<auto@example.com>','2026-12-01 09:00:00')")
        db.commit()
        detail = {'sender': 'Agent <agent@example.com>', 'message_id': '<in@example.com>', 'in_reply_to': '<out-1@example.com>', 'references': ''}
        result = inbound_context(db, 1, detail)
        assert result['match'] == 'direct' and result['parent']['body'] == 'Outgoing body 1'
        assert result['responses'][0]['body'] == 'Our automatic answer'
        assert inbound_context(db, 2, detail)['parent'] is None
        assert inbound_context(db, 2, detail)['responses'] == []
        detail['sender'] = 'other@example.com'
        assert inbound_context(db, 1, detail)['parent'] is None


def test_gateway_mapping_and_reference_ancestor_are_distinguished(system):
    app, _ = system
    with app.context():
        db = get_db()
        sent_job(db, 3)
        db.execute("INSERT INTO mail_gateway_references(account_id,gateway_id,outbound_id) VALUES(1,'<gateway@example.com>','<out-3@example.com>')")
        db.commit()
        direct = inbound_context(db, 1, {'sender': 'agent@example.com', 'in_reply_to': '<gateway@example.com>'})
        assert direct['match'] == 'gateway'
        ancestor = inbound_context(db, 1, {'sender': 'agent@example.com', 'in_reply_to': '<missing@example.com>', 'references': '<out-3@example.com>'})
        assert ancestor['match'] == 'reference'
        assert inbound_context(db, 1, {'sender': 'agent@example.com', 'subject': 'Job subject 3'})['parent'] is None


def test_inbox_shows_parent_and_queued_case_reply_without_fetching_sent_folder(system, monkeypatch):
    app, client = system
    with app.context():
        db = get_db()
        sent_job(db, 4)
        sent_job(db, 5, reply_to='<customer@example.com>')
        sent_job(db, 6, status='queued', reply_to='<customer@example.com>')
        db.commit()
    detail = {'uid': 2, 'subject': 'Incoming', 'sender': 'agent@example.com', 'date': '', 'body': 'Hello',
              'message_id': '<customer@example.com>', 'in_reply_to': '<out-4@example.com>', 'references': '',
              'attachments': [], 'truncated': False}
    monkeypatch.setattr('email_system.routes.read_inbox', lambda *a, **kw: ([], detail, '', 1, None))
    page = client.get('/inbox?account_id=1&uid=2&validity=1').text
    assert 'Outgoing body 4' in page and 'Outgoing body 5' in page
    assert 'Outgoing body 6' not in page
    assert '按In-Reply-To直接关联' in page


def test_reply_history_handles_direct_and_case_replies_and_escapes_html(system):
    app, client = system
    with app.context():
        db = get_db()
        db.execute("INSERT INTO auto_reply_threads(account_id,thread_key,peer) VALUES(1,'<root@example.com>','agent@example.com')")
        db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,question,reply_body,status) VALUES(1,'<direct@example.com>','agent@example.com','Question','<script>bad()</script>Our reply','replied')")
        log_id = db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,status) VALUES(1,'<queued-in@example.com>','agent@example.com','forwarded') RETURNING id").fetchone()['id']
        job_id = sent_job(db, 7, reply_to='<queued-in@example.com>')
        db.execute("INSERT INTO external_inbound(account_id,thread_key,message_id,sender,subject,body,reply_job_id) VALUES(1,'<root@example.com>','<queued-in@example.com>','agent@example.com','Case','Case question',?)", (str(job_id),))
        db.commit()
    page = client.get(f'/auto-reply/logs/{log_id}/history').text
    assert 'Outgoing body 7' in page and 'Our reply' in page
    assert '<script>bad()</script>' not in page and '&lt;script&gt;' in page
    assert client.get('/auto-reply/logs/99999/history').status_code == 404
    assert app.test_client().get(f'/auto-reply/logs/{log_id}/history').status_code == 302


def test_sent_folder_has_normal_and_auto_replies_with_pagination_and_account_isolation(system):
    app, client = system
    with app.context():
        db = get_db()
        for number in range(31):
            sent_job(db, number)
        sent_job(db, 999, account_id=2)
        db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,reply_body,status,replied_at) VALUES(1,'<a@example.com>','agent@example.com','Auto sent answer','replied','2026-12-01 10:00:00')")
        db.commit()
    page = client.get('/inbox/sent?account_id=1').text
    assert 'Auto sent answer' in page and 'Outgoing body 999' not in page
    assert '下一页' in page and 'Outgoing body 0' not in page
    assert 'Outgoing body 0' in client.get('/inbox/sent?account_id=1&page=2').text
    assert client.get('/inbox/sent?account_id=999').status_code == 404
