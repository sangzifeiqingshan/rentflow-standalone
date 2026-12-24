"""Exercise automatic board extraction with simulated IMAP and model calls only."""

from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from email_system import create_app
from email_system.db import get_db
from email_system.follow_up import follow_up_contacts
from email_system.inbox_sync import scan_one_account, extract_one_reply
from email_system.knowledge import replace_knowledge


@pytest.mark.parametrize('has_return_date', [False, True])
def test_out_of_office_contacts_are_visible_exported_and_never_auto_replied(app, monkeypatch, has_return_date):
    import json
    from email.message import EmailMessage
    from openpyxl import load_workbook
    from email_system import auto_reply
    from email_system.inbox_summary import summarize_message
    from email_system.inbox_export import workbook_export
    body = ('I am out of the office today.\nFor urgent matters, please call my cell at 408.221.1735 or email:\n'
            'David Aronson: david.aronson@example.com\nLauren Schott: lauren.schott@example.com\n'
            'Jack Mortensen: jack.mortensen@example.com\n')
    pairs = [('邮件发送当天不在办公室', 'I am out of the office today.'),
             ('紧急联系电话为 408.221.1735', 'please call my cell at 408.221.1735'),
             ('备用联系人 David Aronson，邮箱 david.aronson@example.com', 'David Aronson: david.aronson@example.com'),
             ('备用联系人 Lauren Schott，邮箱 lauren.schott@example.com', 'Lauren Schott: lauren.schott@example.com'),
             ('备用联系人 Jack Mortensen，邮箱 jack.mortensen@example.com', 'Jack Mortensen: jack.mortensen@example.com')]
    if has_return_date:
        body += 'I will return on December 28.\n'
        pairs.append(('返岗时间为12月28日，原文未注明年份及时间', 'I will return on December 28.'))
    def complete(_client, messages):
        assert '备用联系人' in messages[0]['content'] and '返岗' in messages[0]['content']
        assert '休假通知、签名、单独的 yes/no 不算' not in messages[0]['content']
        assert body.strip() == json.loads(messages[1]['content'])['sources'][0]['text']
        return {'subject_zh': '离岗通知及备用联系方式', 'questions': [], 'materials': [],
                'information': [{'text': text, 'evidence': evidence, 'evidence_zh': text, 'source_id': 'body'}
                                for text, evidence in pairs]}
    mocked = Mock(side_effect=complete)
    monkeypatch.setattr('email_system.inbox_summary.OpenAICompatibleClient.complete', lambda self, messages: mocked(self, messages))
    no_smtp = Mock(side_effect=AssertionError('No email may be sent'))
    monkeypatch.setattr(auto_reply, 'send_job', no_smtp)
    detail = {'subject': 'Automatic reply', 'body': body, 'attachments': [], 'truncated': False,
              'sender': 'known@example.com', 'date': '2026-12-22 10:00:00'}
    with app.context():
        db = get_db()
        result = summarize_message(app, 1, 44, 100, detail)
        assert result['status'] == 'ready' and len(result['information']) == len(pairs)
        # Old extraction policy caches must not keep contact information hidden.
        old = {**result, 'information': []}
        db.execute("UPDATE inbox_summaries SET content_hash='old-policy-v3',result_json=?", (json.dumps(old),))
        db.commit()
        result = summarize_message(app, 1, 44, 100, detail)
        summarize_message(app, 1, 44, 100, detail)
        assert mocked.call_count == 2
        item = {**result, 'account': 'us@example.com'}
        db.execute("INSERT INTO inbox_exports(id,status,accounts_json) VALUES('ooo','done','[]')")
        db.execute("INSERT INTO inbox_export_items VALUES('ooo',1,44,100,?)", (json.dumps(item),))
        db.commit()
        board = follow_up_contacts(db)[0]
        assert board['information_state'] == 'yes'
        book = load_workbook(workbook_export(db, 'ooo'), read_only=True)
        for sheet in ['客户问题与资料汇总', '来信明细']:
            text = '\n'.join(str(c) for row in book[sheet].iter_rows(values_only=True) for c in row if c)
            assert all(value in text for value, _ in pairs)
        book.close()
        mail = EmailMessage()
        mail['From'], mail['To'] = 'known@example.com', 'us@example.com'
        mail['Auto-Submitted'], mail['Message-ID'] = 'auto-replied', '<ooo-test@example.com>'
        mail.set_content(body)
        account = dict(db.execute('SELECT * FROM mail_accounts WHERE id=1').fetchone())
        app.config['AUTO_REPLY_ENABLED'] = True
        auto_reply._handle_message(app, account, mail.as_bytes(), str(mail['Message-ID']))
        ignored = db.execute("SELECT status,error_message FROM auto_reply_messages WHERE message_id='<ooo-test@example.com>'").fetchone()
        assert ignored['status'] == 'ignored' and ignored['error_message'] == '系统邮箱或自动邮件'
        assert mocked.call_count == 2
        assert db.execute('SELECT COUNT(*) FROM mail_jobs').fetchone()[0] == 0
        assert db.execute('SELECT COUNT(*) FROM mail_accounts').fetchone()[0] == 1
        assert {r['email'] for r in db.execute('SELECT email FROM knowledge_emails')} == {'known@example.com'}
    no_smtp.assert_not_called()
    client = app.test_client()
    with client.session_transaction() as session:
        session['authenticated'] = True
    page = client.get('/inbox/follow-up').text
    assert all(value in page for value, _ in pairs)
    picker = client.get('/inbox').text
    assert 'id="inbox-account-search"' in picker and 'inbox_account_search.js' in picker


@pytest.fixture()
def app(tmp_path):
    app = create_app({"TESTING": True, "START_WORKER": False,
                      "DATABASE": str(tmp_path / "sync.sqlite3"), "DATABASE_URL": "",
                      "LLM_API_KEY": "offline", "LLM_BASE_URL": "https://invalid.example/v1"})
    with app.context():
        db = get_db()
        db.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,
                      username,encrypted_password) VALUES('test','us@example.com','smtp.example.com',
                      465,'ssl','us','unused')""")
        db.commit()
        replace_knowledge(db, [{"address": "Test", "emails": ["known@example.com"]}])
    return app


def _headers(uid=1, sender="known@example.com"):
    """Build one IMAP header row without accessing any real mailbox."""
    return [{"uid": uid, "sender": sender, "subject": "Requirements", "date": "2026-01-01 10:00:00"}]


def test_new_reply_appears_before_extraction_and_finishes_with_attachment_information(app, monkeypatch):
    monkeypatch.setattr("email_system.inbox_sync.read_new_headers", lambda *args: (_headers(), 44, 1, False))
    detail = {"body": "See attachment", "subject": "Requirements", "attachments": [{"filename": "quote.pdf"}]}
    reader = Mock(return_value=detail)
    summary = Mock(return_value={"status": "ready", "sender": "known@example.com", "uid": 1,
        "validity": 44, "date": "2026-01-01 10:00:00", "subject": "Requirements", "questions": [],
        "materials": [{"text": "提供公司资料", "source": "quote.pdf", "evidence_zh": "请发送公司资料"}],
        "information": [{"text": "月租金三千美元", "source": "quote.pdf", "evidence_zh": "每月三千美元"}]})
    monkeypatch.setattr("email_system.inbox_sync.read_message_detail", reader)
    monkeypatch.setattr("email_system.inbox_sync.summarize_message", summary)
    assert scan_one_account(app)
    assert not scan_one_account(app)  # A second worker respects the polling deadline.
    with app.context():
        pending = follow_up_contacts(get_db())[0]
        assert pending["state"] == "replied" and pending["unprocessed"]
    assert extract_one_reply(app)
    assert not extract_one_reply(app)
    reader.assert_called_once()
    assert summary.call_args.args[-1] is detail
    with app.context():
        board = follow_up_contacts(get_db())[0]
        assert board["information_state"] == "yes"
        assert board["materials"][0]["source"] == "quote.pdf"
        assert get_db().execute("SELECT COUNT(*) AS n FROM mail_jobs").fetchone()["n"] == 0


def test_retry_does_not_block_new_mail_and_duplicate_headers_are_idempotent(app, monkeypatch):
    monkeypatch.setattr("email_system.inbox_sync.read_new_headers", lambda *args: (_headers(), 44, 1, False))
    monkeypatch.setattr("email_system.inbox_sync.read_message_detail", Mock(return_value={}))
    monkeypatch.setattr("email_system.inbox_sync.summarize_message", Mock(return_value={"status": "unavailable"}))
    assert scan_one_account(app)
    assert extract_one_reply(app)
    with app.context():
        db = get_db()
        assert db.execute("SELECT status FROM inbox_sync_messages").fetchone()["status"] == "retrying"
        db.execute("UPDATE inbox_sync_state SET next_poll_at=''")
        db.commit()
    # Replaying a UID does not produce another extraction task.
    assert scan_one_account(app)
    with app.context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) AS n FROM inbox_sync_messages").fetchone()["n"] == 1
        db.execute("UPDATE inbox_sync_state SET next_poll_at=''")
        db.commit()
    monkeypatch.setattr("email_system.inbox_sync.read_new_headers", lambda *args: (_headers(2), 44, 2, False))
    assert scan_one_account(app)
    assert extract_one_reply(app)
    with app.context():
        rows = get_db().execute("SELECT message_uid,attempts FROM inbox_sync_messages ORDER BY message_uid").fetchall()
        assert [(r["message_uid"], r["attempts"]) for r in rows] == [(1, 1), (2, 1)]


def test_unknown_senders_and_removed_contacts_never_get_extracted(app, monkeypatch):
    monkeypatch.setattr("email_system.inbox_sync.read_new_headers",
                        lambda *args: (_headers(sender="unknown@example.com"), 44, 1, False))
    assert scan_one_account(app)
    with app.context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) AS n FROM inbox_sync_messages").fetchone()["n"] == 0
        db.execute("UPDATE inbox_sync_state SET next_poll_at=''")
        db.commit()
    monkeypatch.setattr("email_system.inbox_sync.read_new_headers", lambda *args: (_headers(2), 44, 2, False))
    assert scan_one_account(app)
    with app.context():
        db = get_db()
        db.execute("DELETE FROM knowledge_emails")
        db.commit()
    reader = Mock(side_effect=AssertionError("must not read removed contact"))
    monkeypatch.setattr("email_system.inbox_sync.read_message_detail", reader)
    assert extract_one_reply(app)
    reader.assert_not_called()


def test_scan_disconnect_retains_cursor_and_releases_lease(app, monkeypatch):
    monkeypatch.setattr("email_system.inbox_sync.read_new_headers", Mock(side_effect=OSError("offline")))
    assert not scan_one_account(app)
    with app.context():
        row = get_db().execute("SELECT * FROM inbox_sync_state").fetchone()
        assert row["last_uid"] == 0 and not row["claim_token"] and row["error_message"]


def test_active_leases_cannot_be_stolen(app, monkeypatch):
    monkeypatch.setattr("email_system.inbox_sync.read_new_headers", lambda *args: (_headers(), 44, 1, False))
    assert scan_one_account(app)
    with app.context():
        db = get_db()
        db.execute("UPDATE inbox_sync_messages SET status='processing',claimed_until='2999-01-01 00:00:00'")
        db.commit()
    assert not extract_one_reply(app)


def test_incremental_headers_handle_mailbox_reset_and_do_not_skip_pages(monkeypatch):
    from email_system.inbox import read_new_headers

    client = Mock()
    client.uid.return_value = ("OK", [b" ".join(str(n).encode() for n in range(1, 36))])

    @contextmanager
    def opened(*args):
        """Simulate a new UIDVALIDITY generation of the same mailbox."""
        yield client, 55

    monkeypatch.setattr("email_system.inbox._open_inbox", opened)
    monkeypatch.setattr("email_system.inbox._literal_messages", lambda client, sequence, items: {
        int(uid): b"From: known@example.com\r\nSubject: Hello\r\n\r\n" for uid in sequence.split(",")
    })
    # A reset must start from UID 1, regardless of the old cursor.
    rows, validity, cursor, more = read_new_headers(None, {}, after=500, validity=44)
    assert validity == 55 and cursor == 30 and more
    assert [r["uid"] for r in rows] == list(range(1, 31))
    rows, _, cursor, more = read_new_headers(None, {}, after=30, validity=55)
    assert cursor == 35 and not more
    assert [r["uid"] for r in rows] == [31, 32, 33, 34, 35]
    rows, _, cursor, more = read_new_headers(None, {}, after=35, validity=55)
    assert not rows and cursor == 35 and not more


def test_expired_message_lease_is_recovered(app, monkeypatch):
    monkeypatch.setattr("email_system.inbox_sync.read_new_headers", lambda *args: (_headers(), 44, 1, False))
    assert scan_one_account(app)
    with app.context():
        db = get_db()
        db.execute("UPDATE inbox_sync_messages SET status='processing',claimed_until='2000-01-01 00:00:00'")
        db.commit()
    monkeypatch.setattr("email_system.inbox_sync.read_message_detail", Mock(return_value={}))
    monkeypatch.setattr("email_system.inbox_sync.summarize_message", Mock(return_value={"status": "unavailable"}))
    assert extract_one_reply(app)
    with app.context():
        row = get_db().execute("SELECT * FROM inbox_sync_messages").fetchone()
        assert row["status"] == "retrying" and not row["claim_token"]
