"""Registered-sender reply policy with simulated mail and model calls only."""

from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from threading import Event
from unittest.mock import Mock

import httpx
import pytest

from email_system import auto_reply, create_app
from email_system.db import get_db
from email_system.knowledge import replace_knowledge
from email_system.mailer import build_message


def decision(action="ask", text="Could you confirm the available floor area?"):
    """Return a valid RentFlow decision for the simulated primary model."""
    return {"action": action, "audience": "none" if action == "none" else "customer",
            "reply": text, "updates": [], "confidence": 1, "reason": "offline"}


def test_reply_crossing_closing_time_waits_without_smtp_and_resumes_once(system,monkeypatch):
    from datetime import datetime,timezone
    app,account,sent,model=system
    due=datetime(2027,1,5,16,tzinfo=timezone.utc)
    monkeypatch.setattr(auto_reply,'reply_window_due',Mock(side_effect=[None,due]))
    receive(app,account,1491)
    assert not sent
    with app.context():
        db=get_db();row=db.execute('SELECT * FROM auto_reply_messages').fetchone()
        assert row['status']=='retrying' and row['next_retry_at']=='2027-01-05 16:00:00'
        assert row['delivery_stage']!='submitting'
        db.execute("UPDATE auto_reply_messages SET next_retry_at=''");db.commit()
        monkeypatch.setattr(auto_reply,'reply_window_due',lambda *args:None)
        auto_reply._retry_due_messages(app,account)
        auto_reply._retry_due_messages(app,account)
    assert len(sent)==1


def test_reply_state_uses_native_boolean_for_postgresql_case(system,monkeypatch):
    app,account,sent,model=system;checked=[]
    class Spy:
        def __init__(self,db):self.db=db
        def __getattr__(self,key):return getattr(self.db,key)
        def execute(self,sql,params=()):
            if 'manual_handoff=CASE WHEN ?'in sql:
                assert isinstance(params[1],bool);checked.append(True)
            return self.db.execute(sql,params)
    monkeypatch.setattr(auto_reply,'get_db',lambda:Spy(get_db()))
    receive(app,account,1492)
    assert checked and len(sent)==1


def retry_client(app):
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(authenticated=True, csrf_token='offline')
    return client


@pytest.mark.parametrize('failure', ['429', '502', 'smtp'])
def test_manual_retry_grants_one_round_and_double_click_does_not_duplicate(system, monkeypatch, failure):
    from email_system.rentflow_agent.llm_client import LLMTemporaryError
    app, account, sent, model = system
    app.config['MAIL_PROBLEM_RETRY_ENABLED']=False  # Test the manual recovery policy.
    app.config['MAIL_MAX_RETRIES'] = 0
    original_send = auto_reply.send_job
    if failure == 'smtp':
        monkeypatch.setattr(auto_reply, 'send_job', Mock(side_effect=OSError('SMTP connection failed')))
    else:
        model.side_effect = LLMTemporaryError(f'模型接口暂时不可用（HTTP {failure}）')
    receive(app, account, 990)
    assert not sent
    with app.context():
        row = dict(get_db().execute('SELECT * FROM auto_reply_messages').fetchone())
        assert row['status'] == 'failed'
    client = retry_client(app)
    page = client.get('/auto-reply/logs').text
    assert '再次重试' in page and 'value="handoff"' not in page and '>人工接管</button>' not in page
    attempts = model.call_count
    for _ in range(2):
        assert client.post(f"/auto-reply/logs/{row['id']}/retry", data={'csrf_token': 'offline'}).status_code == 302
    assert model.call_count == attempts and not sent  # The request only queues work.
    model.side_effect = None
    model.return_value = decision()
    monkeypatch.setattr(auto_reply, 'send_job', original_send)
    with app.context():
        auto_reply._retry_due_messages(app, account)
        auto_reply._retry_due_messages(app, account)
    assert len(sent) == 1
    assert str(sent[0][1]['In-Reply-To']) == '<incoming-990@example.com>'
    client.post(f"/auto-reply/logs/{row['id']}/retry", data={'csrf_token': 'offline'})
    with app.context():
        auto_reply._retry_due_messages(app, account)
    assert len(sent) == 1
    assert '再次重试' not in client.get('/auto-reply/logs').text


def test_manual_retry_keeps_original_retry_limit_and_can_be_requested_again(system):
    from email_system.rentflow_agent.llm_client import LLMTemporaryError
    app, account, sent, model = system
    app.config['MAIL_MAX_RETRIES'] = 1
    model.side_effect = LLMTemporaryError('模型接口暂时不可用（HTTP 429）')
    receive(app, account, 991)
    with app.context():
        db = get_db()
        db.execute("UPDATE auto_reply_messages SET next_retry_at=''")
        db.commit()
        auto_reply._retry_due_messages(app, account)
        row = dict(db.execute('SELECT * FROM auto_reply_messages').fetchone())
        assert row['status'] == 'failed'
    calls = model.call_count
    client = retry_client(app)
    client.post(f"/auto-reply/logs/{row['id']}/retry", data={'csrf_token': 'offline'})
    with app.context():
        db = get_db()
        auto_reply._retry_due_messages(app, account)
        assert db.execute('SELECT status FROM auto_reply_messages').fetchone()['status'] == 'retrying'
        db.execute("UPDATE auto_reply_messages SET next_retry_at=''")
        db.commit()
        auto_reply._retry_due_messages(app, account)
        auto_reply._retry_due_messages(app, account)
        assert db.execute('SELECT status FROM auto_reply_messages').fetchone()['status'] == 'failed'
    assert model.call_count == calls + 2 and not sent
    client.post(f"/auto-reply/logs/{row['id']}/retry", data={'csrf_token': 'offline'})
    with app.context():
        assert get_db().execute('SELECT retry_count FROM auto_reply_messages').fetchone()['retry_count'] == 0


@pytest.mark.parametrize('guard', ['uncertain', 'processing', 'paused', 'submitted', 'not_registered'])
def test_manual_retry_rejects_unsafe_or_ineligible_records(system, guard):
    app, account, sent, model = system
    receive(app, account, 992)
    with app.context():
        db = get_db()
        row = db.execute('SELECT * FROM auto_reply_messages').fetchone()
        if guard == 'paused':
            db.execute("UPDATE auto_reply_messages SET status='failed',outbound_id='',replied_at=NULL")
            db.execute("UPDATE auto_reply_threads SET state='paused'")
        elif guard == 'not_registered':
            db.execute("UPDATE auto_reply_messages SET status='failed',outbound_id='',replied_at=NULL")
            db.execute('DELETE FROM knowledge_emails')
        elif guard == 'submitted':
            db.execute("UPDATE auto_reply_messages SET status='failed',replied_at=NULL,error_message='投递结果待确认'")
        else:
            db.execute('UPDATE auto_reply_messages SET status=?', (guard,))
        db.commit()
        before = dict(db.execute('SELECT * FROM auto_reply_messages').fetchone())
    response = retry_client(app).post(f"/auto-reply/logs/{row['id']}/retry", data={'csrf_token': 'offline'})
    assert response.status_code == 302
    with app.context():
        assert dict(get_db().execute('SELECT * FROM auto_reply_messages').fetchone()) == before
    assert len(sent) == 1


def test_manual_retry_requires_login_and_csrf(system):
    app, _, _, _ = system
    anonymous = app.test_client()
    with anonymous.session_transaction() as session:
        session['csrf_token'] = 'offline'
    assert anonymous.post('/auto-reply/logs/1/retry', data={'csrf_token': 'offline'}).status_code == 302
    client = retry_client(app)
    assert client.post('/auto-reply/logs/1/retry', data={'csrf_token': 'wrong'}).status_code == 400
    assert client.post('/auto-reply/logs/999999/retry', data={'csrf_token': 'offline'}).status_code == 404


@pytest.mark.parametrize('status', [429, 502])
@pytest.mark.parametrize('changed_key', ['LLM_MODEL', 'LLM_BASE_URL', 'LLM_API_KEY'])
def test_model_setting_change_recovers_exhausted_reply_once(system, status, changed_key):
    from email_system.rentflow_agent.llm_client import LLMTemporaryError
    app, account, sent, model = system
    app.config['MAIL_MAX_RETRIES'] = 0
    model.side_effect = LLMTemporaryError(f'模型接口暂时不可用（HTTP {status}）')
    receive(app, account, 980)
    assert model.call_count == 1 and not sent
    with app.context():
        auto_reply._retry_due_messages(app, account)
        assert get_db().execute('SELECT status FROM auto_reply_messages').fetchone()['status'] == 'failed'
    assert model.call_count == 1
    app.config[changed_key] = str(app.config.get(changed_key, '')) + '-changed'
    model.side_effect = None
    model.return_value = decision()
    with app.context():
        auto_reply._retry_due_messages(app, account)
        auto_reply._retry_due_messages(app, account)
    assert len(sent) == 1 and model.call_count == 2
    assert str(sent[0][1]['In-Reply-To']) == '<incoming-980@example.com>'


def test_model_recovery_is_bounded_and_respects_manual_pause(system):
    from email_system.rentflow_agent.llm_client import LLMTemporaryError
    app, account, sent, model = system
    app.config['MAIL_MAX_RETRIES'] = 0
    model.side_effect = LLMTemporaryError('模型接口暂时不可用（HTTP 429）')
    receive(app, account, 981)
    app.config['LLM_MODEL'] = 'changed-model'
    with app.context():
        db = get_db()
        db.execute("UPDATE auto_reply_threads SET state='paused'")
        db.commit()
        auto_reply._retry_due_messages(app, account)
        assert model.call_count == 1
        db.execute("UPDATE auto_reply_threads SET state='waiting_customer'")
        db.commit()
        auto_reply._retry_due_messages(app, account)
        auto_reply._retry_due_messages(app, account)
        assert model.call_count == 2
        assert db.execute('SELECT status FROM auto_reply_messages').fetchone()['status'] == 'failed'
    assert not sent


def test_legacy_model_failure_and_failed_turn_cache_are_recovered(system):
    import json
    from email_system.rentflow_agent.llm_client import LLMConfigurationError
    app, account, sent, model = system
    model.side_effect = LLMConfigurationError('模型接口拒绝访问（HTTP 403）')
    receive(app, account, 982)
    with app.context():
        db = get_db()
        row = db.execute('SELECT * FROM auto_reply_messages').fetchone()
        db.execute("UPDATE auto_reply_messages SET model_config_hash=''")
        db.execute("INSERT INTO rentflow_turns VALUES(?,?,1,?,?)",
                   (f"mail:{account['id']}:{row['thread_key']}", row['message_id'], '{}',
                    json.dumps({'action': 'failed', 'reason': '模型接口拒绝访问（HTTP 403）'})))
        db.commit()
    model.side_effect = None
    model.return_value = decision()
    with app.context():
        auto_reply._retry_due_messages(app, account)
    assert len(sent) == 1


@pytest.mark.parametrize('recovery', ['configuration', 'manual'])
def test_rentflow_queued_model_failure_recovers_after_model_change(system, recovery):
    from email_system import rentflow, worker
    from email_system.rentflow_agent.llm_client import LLMTemporaryError
    app, account, sent, model = system
    app.config['INTEGRATION_API_KEY'] = 'offline'
    response = app.test_client().post('/api/v1/integrations/rentflow/cases', headers={'X-API-Key': 'offline'}, json={
        'case_id': 'recover-model', 'property_id': 'test', 'account_id': account['id'], 'recipient': 'agent@example.com'})
    assert response.status_code == 202
    assert rentflow.process_one(app) and worker.process_one(app)
    receive(app, account, 983, str(sent[0][1]['Message-ID']))
    model.side_effect = LLMTemporaryError('模型接口暂时不可用（HTTP 502）')
    for _ in range(5):
        with app.context():
            db = get_db()
            db.execute("UPDATE rentflow_cases SET ready_at='2000-01-01 00:00:00'")
            db.commit()
        assert rentflow.process_one(app)
    with app.context():
        assert get_db().execute('SELECT status FROM auto_reply_messages').fetchone()['status'] == 'failed'
    if recovery == 'configuration':
        app.config['LLM_MODEL'] = 'new-model'
    else:
        with app.context():
            message_id = get_db().execute('SELECT id FROM auto_reply_messages').fetchone()['id']
        assert retry_client(app).post(f'/auto-reply/logs/{message_id}/retry', data={'csrf_token': 'offline'}).status_code == 302
    model.side_effect = None
    model.return_value = decision()
    with app.context():
        auto_reply._retry_due_messages(app, account)
    assert rentflow.process_one(app) and worker.process_one(app)
    assert len(sent) == 2
    assert str(sent[-1][1]['In-Reply-To']) == '<incoming-983@example.com>'
    assert not worker.process_one(app)


def prime_opening_cooldown(app, account, seconds):
    from email_system.limits import reserve, finish, recipient_key
    with app.context():
        db = get_db()
        assert reserve(db, account['id'], 'opening-test', recipient_key('other@example.com'))
        finish(db, account['id'], 'opening-test', True)
        db.commit()
        return dict(db.execute('SELECT * FROM send_limits WHERE account_id=?', (account['id'],)).fetchone())


@pytest.mark.parametrize('seconds', [600, 1200])
def test_reply_skips_switch_wait_without_resetting_opening_cooldown(system, monkeypatch, seconds):
    from email_system import limits
    app, account, sent, model = system
    app.config.update(MAIL_RECIPIENT_INTERVAL_MIN_SECONDS=seconds, MAIL_RECIPIENT_INTERVAL_MAX_SECONDS=seconds)
    before = prime_opening_cooldown(app, account, seconds)
    assert receive(app, account, 910) == 1
    assert len(sent) == 1
    assert sent[0][1]['In-Reply-To'] == '<incoming-910@example.com>'
    assert receive(app, account, 910) == 0
    assert len(sent) == 1
    with app.context():
        db = get_db()
        after = db.execute('SELECT * FROM send_limits WHERE account_id=?', (account['id'],)).fetchone()
        assert after['last_recipient_key'] == before['last_recipient_key']
        assert after['recipient_available_at'] == before['recipient_available_at']
        assert after['used'] == before['used'] + 1
        assert not limits.reserve(db, account['id'], 'next-opening', limits.recipient_key('third@example.com'))
        db.rollback()


def test_existing_switch_wait_reply_is_retried_without_waiting_for_old_deadline(system):
    app, account, sent, model = system
    app.config.update(MAIL_RECIPIENT_INTERVAL_MIN_SECONDS=1200, MAIL_RECIPIENT_INTERVAL_MAX_SECONDS=1200,
                      MAIL_DAILY_LIMIT=1)
    prime_opening_cooldown(app, account, 1200)
    receive(app, account, 911)  # Daily quota still applies.
    assert not sent
    with app.context():
        db = get_db()
        db.execute("""UPDATE auto_reply_messages SET error_message='等待换收件人的发送间隔',
                      next_retry_at='2099-01-01 00:00:00' WHERE message_id='<incoming-911@example.com>'""")
        db.commit()
    app.config['MAIL_DAILY_LIMIT'] = 500
    with app.context():
        auto_reply._retry_due_messages(app, account)
        auto_reply._retry_due_messages(app, account)
    assert len(sent) == 1


@pytest.mark.parametrize('guard', ['daily_quota', 'active_send', 'basic_interval'])
def test_fast_reply_keeps_shared_account_guards(system, guard):
    from datetime import datetime, timezone
    app, account, sent, _ = system
    app.config.update(MAIL_RECIPIENT_INTERVAL_MIN_SECONDS=1200, MAIL_RECIPIENT_INTERVAL_MAX_SECONDS=1200)
    prime_opening_cooldown(app, account, 1200)
    if guard == 'daily_quota':
        app.config['MAIL_DAILY_LIMIT'] = 1
    else:
        with app.context():
            db = get_db()
            db.execute('UPDATE send_limits SET available_at=?,owner=? WHERE account_id=?',
                       (datetime.now(timezone.utc).timestamp() + 60, 'active-job' if guard == 'active_send' else '', account['id']))
            db.commit()
    receive(app, account, 912)
    assert not sent
    with app.context():
        row = get_db().execute('SELECT status,error_message FROM auto_reply_messages').fetchone()
        assert row['status'] == 'retrying' and row['error_message'] == '等待账号发送额度'


def test_queued_rentflow_reply_skips_switch_wait_and_keeps_thread(system):
    from email_system import rentflow, worker
    app, account, sent, _ = system
    app.config['INTEGRATION_API_KEY'] = 'offline'
    response = app.test_client().post('/api/v1/integrations/rentflow/cases', headers={'X-API-Key': 'offline'}, json={
        'case_id': 'fast-reply', 'property_id': 'test', 'account_id': account['id'], 'recipient': 'agent@example.com'})
    assert response.status_code == 202
    assert rentflow.process_one(app) and worker.process_one(app)
    app.config.update(MAIL_RECIPIENT_INTERVAL_MIN_SECONDS=1200, MAIL_RECIPIENT_INTERVAL_MAX_SECONDS=1200)
    before = prime_opening_cooldown(app, account, 1200)
    receive(app, account, 913, str(sent[0][1]['Message-ID']))
    assert rentflow.process_one(app) and worker.process_one(app)
    assert len(sent) == 2
    assert sent[-1][0] == account['id']
    assert sent[-1][1]['In-Reply-To'] == '<incoming-913@example.com>'
    assert not worker.process_one(app)
    with app.context():
        row = get_db().execute('SELECT * FROM send_limits WHERE account_id=?', (account['id'],)).fetchone()
        assert row['recipient_available_at'] == before['recipient_available_at']


@pytest.fixture()
def system(tmp_path, monkeypatch):
    app = create_app({"TESTING": True, "START_WORKER": False, "DATABASE_URL": "",
                      "DATABASE": str(tmp_path / "registered.sqlite3"), "AUTO_REPLY_ENABLED": True,
                      "LLM_API_KEY": "offline", "MAIL_MIN_INTERVAL_PER_ACCOUNT_SECONDS": 0})
    assert app.config["AUTO_REPLY_ALL_REGISTERED"] is True
    sent = []
    monkeypatch.setattr(auto_reply, "send_job", lambda account, job: sent.append(
        (account["id"], build_message(account, job)[0])))
    monkeypatch.setattr("email_system.worker.send_job", auto_reply.send_job)
    monkeypatch.setattr("smtplib.SMTP.sendmail", Mock(side_effect=AssertionError("No real SMTP allowed")))
    model = Mock(return_value=decision())
    monkeypatch.setattr("email_system.rentflow_agent.llm_client.OpenAICompatibleClient.complete", model)
    with app.context():
        db = get_db()
        for index in range(2):
            db.execute("""INSERT INTO mail_accounts(label,email_address,smtp_host,smtp_port,security,
                          username,encrypted_password) VALUES(?,?,'invalid.example',465,'ssl','test','unused')""",
                       (str(index), f"tenant{index}@example.com"))
        db.commit()
        replace_knowledge(db, [{"address": "Test property", "emails": ["agent@example.com"]}])
        account = dict(db.execute("SELECT * FROM mail_accounts WHERE id=2").fetchone())
    return app, account, sent, model


def receive(app, account, number, parent="", sender="agent@example.com", body="Please clarify the requirements.", automated=False):
    """Deliver a unique simulated message directly to the inbound handler."""
    mail = EmailMessage()
    mail["From"], mail["To"] = sender, account["email_address"]
    mail["Subject"], mail["Message-ID"] = "Re: rental", f"<incoming-{number}@example.com>"
    if parent:
        mail["In-Reply-To"] = parent
    if automated:
        mail["Auto-Submitted"] = "auto-replied"
    mail.set_content(body)
    with app.context():
        return auto_reply._handle_message(app, account, mail.as_bytes(), str(mail["Message-ID"]))


def test_registered_mail_without_old_thread_replies_once_from_receiving_account(system):
    app, account, sent, model = system
    assert receive(app, account, 1) == 1
    assert len(sent) == 1 and sent[0][0] == 2
    assert str(sent[0][1]["From"]) == "tenant1@example.com"
    assert sent[0][1]["In-Reply-To"] == "<incoming-1@example.com>"
    assert receive(app, account, 1) == 0
    assert len(sent) == 1 and model.call_count == 1


@pytest.mark.parametrize('final_state',['success','permanent','uncertain'])
def test_auto_reply_slow_problem_queue_waits_and_recovers_once(system,monkeypatch,final_state):
    from datetime import datetime,timezone
    from email_system.mail_problems import pending
    app,account,sent,model=system
    original=auto_reply.send_job
    transport=Mock(side_effect=ConnectionError('SMTP connection temporarily down'))
    monkeypatch.setattr(auto_reply,'send_job',transport)
    receive(app,account,10001)
    for _ in range(4):
        with app.context():
            db=get_db();db.execute("UPDATE auto_reply_messages SET next_retry_at='2000-01-01 00:00:00'");db.commit()
            auto_reply._retry_due_messages(app,account)
    with app.context():
        db=get_db();row=db.execute('SELECT * FROM auto_reply_messages').fetchone()
        delay=(datetime.fromisoformat(row['next_retry_at']).replace(tzinfo=timezone.utc)-datetime.now(timezone.utc)).total_seconds()
        assert row['status']=='retrying' and 1795<=delay<=3600
        assert pending(db)[0]['slow_attempts']==2
        calls=transport.call_count
        auto_reply._retry_due_messages(app,account)
        assert transport.call_count==calls
        db.execute("UPDATE auto_reply_messages SET next_retry_at='2000-01-01 00:00:00'");db.commit()
    from email_system.mailer import PermanentDeliveryError,DeliveryUncertain
    errors={'permanent':PermanentDeliveryError('550 rejected'),'uncertain':DeliveryUncertain('submission unknown')}
    monkeypatch.setattr(auto_reply,'send_job',original if final_state=='success' else Mock(side_effect=errors[final_state]))
    with app.context():
        auto_reply._retry_due_messages(app,account)
        auto_reply._retry_due_messages(app,account)
        assert not pending(get_db())
    assert len(sent)==(1 if final_state=='success' else 0)


@pytest.mark.parametrize("action", ["none", "handoff", "done"])
def test_model_cannot_silently_skip_registered_customer_reply(system, action):
    app, account, sent, model = system
    model.side_effect = [decision(action, "" if action != "handoff" else "Internal handoff"),
                         {"reply": "Thank you for your update. We have noted your message."}]
    assert receive(app, account, 2) == 1
    assert len(sent) == 1 and "noted your message" in sent[0][1].get_content()
    assert "Internal handoff" not in sent[0][1].get_content()
    with app.context():
        assert get_db().execute("SELECT state FROM auto_reply_threads").fetchone()["state"] == "waiting_customer"


@pytest.mark.parametrize(("sender", "automated"), [("unknown@example.com", False), ("tenant0@example.com", False), ("agent@example.com", True)])
def test_unknown_system_and_automatic_messages_do_not_start_reply_loops(system, sender, automated):
    app, account, sent, model = system
    receive(app, account, 3, sender=sender, automated=automated)
    assert not sent
    model.assert_not_called()


def test_separate_messages_to_an_older_outgoing_email_are_each_answered(system):
    app, account, sent, _ = system
    receive(app, account, 10)
    parent = str(sent[0][1]["Message-ID"])
    receive(app, account, 11, parent)
    receive(app, account, 12, parent)
    assert len(sent) == 3
    assert [str(message["In-Reply-To"]) for _, message in sent] == [
        "<incoming-10@example.com>", "<incoming-11@example.com>", "<incoming-12@example.com>"]


def test_new_message_waits_while_previous_reply_is_generating(system, monkeypatch):
    app, account, sent, _ = system
    receive(app, account, 20)
    parent = str(sent[0][1]["Message-ID"])
    started, release = Event(), Event()

    def generate(*args):
        started.set()
        assert release.wait(10)
        return {"action": "send_email", "reply": "Thank you for the details."}

    monkeypatch.setattr(auto_reply, "_rentflow_reply", generate)
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(receive, app, account, 21, parent)
        try:
            assert started.wait(5)
            assert receive(app, account, 22, parent) == 1
            assert len(sent) == 1
            with app.context():
                queued = get_db().execute("SELECT status FROM auto_reply_messages WHERE message_id='<incoming-22@example.com>'").fetchone()
                assert queued["status"] == "retrying"
        finally:
            release.set()
        assert task.result() == 1
    with app.context():
        db = get_db()
        db.execute("UPDATE auto_reply_messages SET next_retry_at='' WHERE status='retrying'")
        db.commit()
        auto_reply._retry_due_messages(app, account)
    assert len(sent) == 3
    assert sent[-1][1]["In-Reply-To"] == "<incoming-22@example.com>"


def test_reply_generation_error_retries_instead_of_silently_ignoring(system):
    app, account, sent, model = system
    model.side_effect = [decision("none", ""), httpx.ConnectError("offline"),
                         decision("none", ""), {"reply": "Thank you for replying."}]
    receive(app, account, 30)
    assert not sent
    with app.context():
        db = get_db()
        assert db.execute("SELECT status FROM auto_reply_messages").fetchone()["status"] == "retrying"
        db.execute("UPDATE auto_reply_messages SET next_retry_at=''")
        db.commit()
        auto_reply._retry_due_messages(app, account)
    assert len(sent) == 1


@pytest.mark.parametrize("state", ["paused", "handoff"])
def test_explicit_operator_pause_is_still_respected(system, state):
    app, account, sent, _ = system
    receive(app, account, 40)
    parent = str(sent[0][1]["Message-ID"])
    with app.context():
        db = get_db()
        db.execute("UPDATE auto_reply_threads SET state=?,manual_handoff=1", (state,))
        db.commit()
    receive(app, account, 41, parent)
    assert len(sent) == 1


@pytest.mark.parametrize('strict', [False, True])
@pytest.mark.parametrize('legacy_cancelled', [False, True])
def test_resume_processes_unsent_retry_once_and_preserves_success(system, strict, legacy_cancelled):
    app, account, sent, _ = system
    app.config['AUTO_REPLY_ALL_REGISTERED'] = not strict
    # Establish a real successful reply and its original conversation.
    if strict:
        app.config['AUTO_REPLY_ALL_REGISTERED'] = True
    receive(app, account, 940)
    app.config['AUTO_REPLY_ALL_REGISTERED'] = not strict
    parent = str(sent[-1][1]['Message-ID'])
    app.config['MAIL_DAILY_LIMIT'] = 1
    receive(app, account, 941, parent)
    assert len(sent) == 1
    with app.context():
        db = get_db()
        pending = dict(db.execute("SELECT * FROM auto_reply_messages WHERE message_id='<incoming-941@example.com>'").fetchone())
        assert pending['status'] == 'retrying'
        original = dict(db.execute("SELECT * FROM auto_reply_messages WHERE message_id='<incoming-940@example.com>'").fetchone())
        if legacy_cancelled:
            db.execute("UPDATE auto_reply_messages SET status='ignored',error_message='会话状态已人工调整',next_retry_at=NULL WHERE id=?", (pending['id'],))
            db.execute("UPDATE auto_reply_threads SET state='paused',pending_id='' WHERE account_id=?", (account['id'],))
        else:
            db.execute("UPDATE auto_reply_messages SET next_retry_at='2099-01-01 00:00:00' WHERE id=?", (pending['id'],))
        db.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(authenticated=True, csrf_token='offline')
    for _ in range(2):
        assert client.post(f"/auto-reply/logs/{pending['id']}/state", data={
            'csrf_token': 'offline', 'state': 'waiting_customer'}).status_code == 302
    app.config['MAIL_DAILY_LIMIT'] = 500
    with app.context():
        auto_reply._retry_due_messages(app, account)
        auto_reply._retry_due_messages(app, account)
        assert dict(get_db().execute('SELECT * FROM auto_reply_messages WHERE id=?', (original['id'],)).fetchone()) == original
    assert len(sent) == 2
    assert sent[-1][1]['In-Reply-To'] == '<incoming-941@example.com>'
    assert sent[-1][0] == account['id']
    client.post(f"/auto-reply/logs/{pending['id']}/state", data={
        'csrf_token': 'offline', 'state': 'waiting_customer'})
    with app.context():
        auto_reply._retry_due_messages(app, account)
    assert len(sent) == 2


def test_resume_does_not_retry_system_mail_or_uncertain_delivery(system):
    app, account, sent, _ = system
    receive(app, account, 950)
    with app.context():
        db = get_db()
        successful = dict(db.execute('SELECT * FROM auto_reply_messages').fetchone())
        for number, status, reason, outbound in [
            (951, 'ignored', '系统邮箱或自动邮件', ''),
            (952, 'uncertain', '投递结果待确认', '<possibly-sent@example.com>'),
            (953, 'ignored', '会话状态已人工调整', '<possibly-sent-2@example.com>')]:
            db.execute("""INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,status,error_message,outbound_id)
                VALUES(?,?,?,?,?,?,?)""", (account['id'], f'<incoming-{number}@example.com>', successful['thread_key'],
                                          'agent@example.com', status, reason, outbound))
        db.commit()
        before = [dict(r) for r in db.execute('SELECT * FROM auto_reply_messages ORDER BY id')]
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(authenticated=True, csrf_token='offline')
    client.post(f"/auto-reply/logs/{successful['id']}/state", data={'csrf_token': 'offline', 'state': 'waiting_customer'})
    with app.context():
        auto_reply._retry_due_messages(app, account)
        assert [dict(r) for r in get_db().execute('SELECT * FROM auto_reply_messages ORDER BY id')] == before
    assert len(sent) == 1


@pytest.mark.parametrize('strict', [False, True])
def test_resume_drains_multiple_pending_messages_only_in_selected_account(system, strict):
    app, account, sent, _ = system
    receive(app, account, 960)
    with app.context():
        db = get_db()
        first = dict(db.execute('SELECT * FROM auto_reply_messages').fetchone())
        for number, aid in [(961, account['id']), (962, account['id']), (963, 1)]:
            db.execute("""INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,subject,
                parent_id,question,status,error_message) VALUES(?,?,?,?,?,?,?,'ignored','会话状态已人工调整')""",
                (aid, f'<incoming-{number}@example.com>', first['thread_key'], 'agent@example.com',
                 'Re: rental', str(sent[0][1]['Message-ID']), 'Please confirm the rental requirements.'))
        db.commit()
    app.config['AUTO_REPLY_ALL_REGISTERED'] = not strict
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(authenticated=True, csrf_token='offline')
    client.post(f"/auto-reply/logs/{first['id']}/state", data={'csrf_token': 'offline', 'state': 'waiting_customer'})
    with app.context():
        auto_reply._retry_due_messages(app, account)
        auto_reply._retry_due_messages(app, account)
        assert get_db().execute("SELECT status FROM auto_reply_messages WHERE message_id='<incoming-963@example.com>'").fetchone()['status'] == 'ignored'
    with app.context():
        statuses = [dict(r) for r in get_db().execute('SELECT message_id,status,error_message FROM auto_reply_messages')]
    assert len(sent) == 3, statuses
    assert {str(msg['In-Reply-To']) for _, msg in sent[1:]} == {'<incoming-961@example.com>', '<incoming-962@example.com>'}


def test_empty_body_and_full_campaign_quota_do_not_suppress_reply(system):
    app, account, sent, _ = system
    with app.context():
        db = get_db()
        for index in range(10):
            db.execute("INSERT INTO outreach_deliveries(job_id,recipient,state) VALUES(?,'agent@example.com','sent')", (-index - 1,))
        db.commit()
    receive(app, account, 50, body="")
    assert len(sent) == 1


def test_external_rentflow_case_also_acknowledges_a_model_none_decision(system):
    from email_system import rentflow, worker

    app, account, sent, model = system
    app.config["INTEGRATION_API_KEY"] = "offline"
    response = app.test_client().post("/api/v1/integrations/rentflow/cases", headers={"X-API-Key": "offline"}, json={
        "case_id": "must-reply", "property_id": "test", "account_id": account["id"], "recipient": "agent@example.com",
    })
    assert response.status_code == 202
    assert rentflow.process_one(app)
    assert worker.process_one(app)
    model.side_effect = [decision("none", ""), {"reply": "Thank you for the update."}]
    receive(app, account, 60, str(sent[0][1]["Message-ID"]))
    assert rentflow.process_one(app)
    assert worker.process_one(app)
    assert len(sent) == 2 and sent[-1][1]["In-Reply-To"] == "<incoming-60@example.com>"


def test_finance_action_stays_internal_while_customer_receives_an_acknowledgement(system, monkeypatch):
    from email_system.rentflow_agent.service import run_turn

    app, account, sent, model = system
    state = {"property_id": "test", "last_action": "send_payment_reminder", "last_audience": "finance",
             "last_reply": "INTERNAL FINANCE ONLY", "facts": {"quote": 1500, "payment": "https://example.test/pay"},
             "history": [{"speaker": "customer", "text": "USD 1500 per month"}], "statuses": {}}
    graph = Mock()
    graph.invoke.return_value = state
    monkeypatch.setattr("email_system.rentflow_agent.service.create_assistant_graph", lambda **kwargs: graph)
    queued = Mock(return_value="payment-1")
    monkeypatch.setattr("email_system.rentflow_agent.service.queue_payment", queued)
    model.return_value = {"reply": "Thank you for sharing the details."}
    with app.context():
        result = run_turn(app, get_db(), "finance-case", "finance-message", "test", "Here are the details.", [], require_reply=True)
    assert result["action"] == "send_email" and result["finance_pending"]
    assert result["case_id"] == "payment-1" and "INTERNAL" not in result["reply"]
    queued.assert_called_once()


def test_customer_rejects_ai_then_returns_to_business(system, monkeypatch):
    """A model handoff becomes a short reply; the next inbound mail still advances."""
    import socket
    from email_system.rentflow_agent.service import run_turn

    def deny_network(*args, **kwargs):
        raise AssertionError("No real network allowed")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    app, account, sent, model = system
    model.side_effect = [
        decision("handoff", "Please have a human contact this customer"),
        {"reply": "Hello,\n\nUnderstood. Thank you for letting us know.\n\nBest regards,"},
        decision("ask", "Hello,\n\nCould you confirm whether the rent includes utilities?"),
    ]
    complaint = "We do not negotiate with AI bots please have the human contact me thank you goodbye"
    assert receive(app, account, 100, body=complaint) == 1
    assert len(sent) == 1
    assert "Understood" in sent[0][1].get_content()
    assert "human contact" not in sent[0][1].get_content()
    assert "Best regards" not in sent[0][1].get_content()
    with app.context():
        db = get_db()
        thread = db.execute("SELECT * FROM auto_reply_threads").fetchone()
        assert thread["state"] == "waiting_customer"
        assert not thread["manual_handoff"]
    assert receive(app, account, 101, str(sent[0][1]["Message-ID"]),
                   body="Actually, the office is still available.") == 1
    assert len(sent) == 2
    assert sent[1][1]["In-Reply-To"] == "<incoming-101@example.com>"
    assert receive(app, account, 101, str(sent[0][1]["Message-ID"]),
                   body="Actually, the office is still available.") == 0
    assert len(sent) == 2


def test_model_handoff_is_repaired_even_without_registered_reply_policy(system):
    from email_system.rentflow_agent.service import run_turn

    app, account, sent, model = system
    model.side_effect = [decision("handoff", "Internal reason"),
                         {"reply": "Hello,\n\nUnderstood. Thank you for letting us know."}]
    with app.context():
        db = get_db()
        result = run_turn(app, db, "no-model-handoff", "inbound-1", "test",
                          "Please have a human contact me.", [], require_reply=False)
        assert result["action"] == "send_email"
        assert result["handoff"] is False and result["completed"] is False


def test_scanned_pdf_text_reaches_reply_model_and_does_not_leak_to_next_mail(system, monkeypatch):
    import io
    import pymupdf
    from PIL import Image
    from email_system.attachment_parser import parse_document
    from email_system.reply_attachments import attachment_context

    app, account, sent, model = system
    image = io.BytesIO()
    Image.new('RGB', (400, 250), 'white').save(image, format='PNG')
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_image(page.rect, stream=image.getvalue())
    pdf = doc.tobytes()
    doc.close()
    ocr = Mock(return_value='SCANNED_PROPERTY_42: 42 Test Avenue. Monthly rent $4200. Can you provide company details?')
    monkeypatch.setattr('email_system.attachment_parser._ocr', ocr)

    def extract(detail, **kwargs):
        item = detail['attachment_contents'][0]
        parsed = parse_document(item['data'], item['filename'])
        return [{'id': 'attachment-1', 'label': item['filename'], 'text': parsed['text']}], parsed['warnings']

    parser = Mock(side_effect=extract)
    monkeypatch.setattr('email_system.reply_attachments.attachment_sources', parser)
    mail = EmailMessage()
    mail['From'], mail['To'] = 'agent@example.com', account['email_address']
    mail['Subject'], mail['Message-ID'] = 'Property details', '<scan-test@example.com>'
    mail.set_content('Please see the attached property details.')
    mail.add_attachment(pdf, maintype='application', subtype='pdf', filename='office.pdf')
    with app.context():
        assert auto_reply._handle_message(app, account, mail.as_bytes(), str(mail['Message-ID'])) == 1
        assert 'SCANNED_PROPERTY_42' in str(model.call_args)
        db = get_db()
        row = db.execute('SELECT id FROM external_inbound').fetchone()
        context = attachment_context(db, row['id'])
        assert '4200' in context['sources'][0]['text']
        assert parser.call_count == 1
    assert ocr.called and len(sent) == 1
    assert sent[0][1]['In-Reply-To'] == '<scan-test@example.com>'
    model.reset_mock()
    receive(app, account, 200, str(sent[0][1]['Message-ID']), body='Thank you.')
    # The extracted source is not silently reused as this new mail's attachment.
    assert 'SCANNED_PROPERTY_42' not in str(model.call_args)
    assert parser.call_count == 1


def test_attachment_warning_reaches_primary_and_supplementary_reply(system, monkeypatch):
    from email_system import reply_attachments
    app, account, sent, model = system
    model.side_effect = [decision('none', ''), {'reply': 'Hello,\n\nCould you send a readable PDF?'}]
    monkeypatch.setattr(reply_attachments, 'attachment_sources', lambda *a, **kw: ([], ['office.pdf: unreadable scanned pages']))
    mail = EmailMessage()
    mail['From'], mail['To'] = 'agent@example.com', account['email_address']
    mail['Subject'], mail['Message-ID'] = 'Details', '<broken-pdf@example.com>'
    mail.set_content('')
    mail.add_attachment(b'not-a-pdf', maintype='application', subtype='pdf', filename='office.pdf')
    with app.context():
        assert auto_reply._handle_message(app, account, mail.as_bytes(), str(mail['Message-ID'])) == 1
    assert 'unreadable scanned pages' in str(model.call_args_list[0])
    assert 'unreadable scanned pages' in str(model.call_args_list[1])
    assert 'readable PDF' in sent[0][1].get_content()


def test_log_page_has_one_registered_sender_row_and_updates_rounds(system):
    app, account, sent, _ = system
    client = app.test_client()
    with client.session_transaction() as session:
        session['authenticated'] = True
    receive(app, account, 300)
    first = client.get('/auto-reply/logs').text
    assert first.count('data-reply-sender="agent@example.com"') == 1
    assert '（1 轮）' in first
    receive(app, account, 301, str(sent[-1][1]['Message-ID']))
    updated = client.get('/auto-reply/logs').text
    assert updated.count('data-reply-sender="agent@example.com"') == 1
    assert '（2 轮）' in updated
    # A new thread under another bound receiving mailbox is still the same customer row.
    with app.context():
        second_account = dict(get_db().execute('SELECT * FROM mail_accounts WHERE id=1').fetchone())
    receive(app, second_account, 302)
    updated = client.get('/auto-reply/logs').text
    assert updated.count('data-reply-sender="agent@example.com"') == 1
    assert '（3 轮）' in updated
    with app.context():
        db = get_db()
        assert db.execute('SELECT COUNT(*) AS n FROM auto_reply_messages').fetchone()['n'] == 3
        db.execute("DELETE FROM knowledge_emails WHERE email='agent@example.com'")
        db.commit()
    assert 'data-reply-sender="agent@example.com"' not in client.get('/auto-reply/logs').text


def test_unknown_sender_is_not_logged_and_is_deduplicated(system):
    app, account, sent, model = system
    assert receive(app, account, 310, sender='unknown@example.com') == 1
    assert receive(app, account, 310, sender='unknown@example.com') == 0
    with app.context():
        db = get_db()
        assert db.execute('SELECT COUNT(*) AS n FROM auto_reply_messages').fetchone()['n'] == 0
        assert db.execute('SELECT COUNT(*) AS n FROM auto_reply_dedup').fetchone()['n'] == 1
    assert not sent
    model.assert_not_called()


def test_deleting_customer_summary_does_not_resurface_old_rows_or_reset_rounds(system):
    app, account, sent, _ = system
    client = app.test_client()
    with client.session_transaction() as session:
        session['authenticated'] = True
        session['csrf_token'] = 'offline'
    receive(app, account, 320)
    receive(app, account, 321, str(sent[-1][1]['Message-ID']))
    with app.context():
        message_id = get_db().execute('SELECT MAX(id) AS n FROM auto_reply_messages').fetchone()['n']
    assert client.post(f'/auto-reply/logs/{message_id}/delete', data={
        'csrf_token': 'offline', 'grouped': '1'}).status_code == 302
    assert 'data-reply-sender="agent@example.com"' not in client.get('/auto-reply/logs').text
    assert receive(app, account, 321, str(sent[-1][1]['Message-ID'])) == 0
    assert len(sent) == 2
    receive(app, account, 322, str(sent[-1][1]['Message-ID']))
    page = client.get('/auto-reply/logs').text
    assert page.count('data-reply-sender="agent@example.com"') == 1
    assert '（3 轮）' in page


def test_grouped_state_controls_only_affect_displayed_latest_conversation(system):
    app, account, sent, _ = system
    receive(app, account, 330)
    with app.context():
        other = dict(get_db().execute('SELECT * FROM mail_accounts WHERE id=1').fetchone())
    receive(app, other, 331)
    client = app.test_client()
    with client.session_transaction() as session:
        session['authenticated'] = True
        session['csrf_token'] = 'offline'
    with app.context():
        message_id = get_db().execute('SELECT MAX(id) AS n FROM auto_reply_messages').fetchone()['n']
    client.post(f'/auto-reply/logs/{message_id}/state', data={'csrf_token': 'offline', 'state': 'paused'})
    with app.context():
        states = {row['account_id']: row['state'] for row in get_db().execute('SELECT account_id,state FROM auto_reply_threads')}
    assert states[other['id']] == 'paused'
    assert states[account['id']] == 'waiting_customer'


def test_reply_log_paging_counts_customer_groups_and_preserves_filters(system):
    app, account, _, _ = system
    client = app.test_client()
    with client.session_transaction() as session:
        session['authenticated'] = True
    with app.context():
        db = get_db()
        for index in range(101):
            sender = f'customer{index}@example.com'
            db.execute('INSERT INTO knowledge_emails(record_id,email) SELECT MIN(id),? FROM knowledge_records', (sender,))
            db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,status) VALUES(?,?,?,?, 'ignored')",
                       (account['id'], f'<page-{index}@example.com>', sender, f'Message {index}'))
        # More messages for one customer must not inflate the group count.
        db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,subject,status) VALUES(?,'<page-extra@example.com>','customer0@example.com','Updated subject','ignored')", (account['id'],))
        db.execute("INSERT INTO auto_reply_messages(account_id,message_id,sender,status) VALUES(?,'<page-unknown@example.com>','not-registered@example.com','ignored')", (account['id'],))
        db.commit()
    first = client.get('/auto-reply/logs').text
    assert first.count('data-reply-sender=') == 50
    assert '共 101 个客户邮箱' in first and '第 1 / 3 页' in first
    assert first.count('data-reply-sender="customer0@example.com"') == 1
    assert 'Updated subject' in first
    assert 'not-registered@example.com' not in first
    assert client.get('/auto-reply/logs?page=2').text.count('data-reply-sender=') == 50
    assert client.get('/auto-reply/logs?page=3').text.count('data-reply-sender=') == 1
    assert '第 3 / 3 页' in client.get('/auto-reply/logs?page=999999').text
    assert '第 1 / 3 页' in client.get('/auto-reply/logs?page=bad').text
    assert '第 1 / 3 页' in client.get('/auto-reply/logs?page=-3').text
    with app.context():
        db = get_db()
        latest = db.execute("SELECT MAX(id) AS n FROM auto_reply_messages WHERE sender='customer100@example.com'").fetchone()['n']
        db.execute("INSERT INTO auto_reply_log_visibility(sender,hidden_through_id) VALUES('customer100@example.com',?)", (latest,))
        db.commit()
    visible = client.get('/auto-reply/logs').text
    assert '共 100 个客户邮箱' in visible and '第 1 / 2 页' in visible
